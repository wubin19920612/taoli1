"""无 I/O 的平价合成永续 / 期现基差套利扫描引擎（128 位 Decimal）。"""

import heapq
from collections.abc import Iterable, Iterator
from decimal import Decimal, localcontext
from math import isfinite
from typing import Literal

from app.models.options_arb import (
    ParityArbCandidate,
    ParityArbParams,
    ParityArbResponse,
    ParityArbSummary,
    PerpLegSummary,
)
from app.models.options_put import ChainSnapshot, Quote
from app.services.options.common import (
    EXCHANGE_FEE_DEFAULTS,
    calc_open_fee,
    classify_expiry,
    resolve_fee_schedule,
)

D = Decimal
DAY_MS = 86_400_000
MAX_AGE_MS = 30_000
MAX_FUNDING_AGE_MS = 180_000
MAX_FUTURE_SKEW_MS = 15_000
MAX_GAP_MS = 30_000
MIN_APR_DTE_DAYS = D("0.25")
MIN_INVERSE_Q = D("0.2")
MAX_INVERSE_Q = D("2.0")
INVERSE_USD_MAX_DEVIATION = D("0.05")
TOP_LIMIT = 40

ParityDirection = Literal["short_syn_long_perp", "long_syn_short_perp"]


class _ParityHeapItem:
    """最小堆包装器：弹出排序键最差的候选项以流式保留 Top N。"""

    __slots__ = ("candidate", "sort_key")

    def __init__(
        self,
        sort_key: tuple[bool, Decimal, int, Decimal, str, str, str],
        candidate: ParityArbCandidate,
    ) -> None:
        self.sort_key = sort_key
        self.candidate = candidate

    def __lt__(self, other: "_ParityHeapItem") -> bool:
        return self.sort_key > other.sort_key


def _positive(value: Decimal | None) -> Decimal | None:
    return (
        value
        if isinstance(value, Decimal) and value.is_finite() and value > 0
        else None
    )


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


def _expected_perp_symbol(exchange: str, underlying: str) -> str | None:
    if exchange == "binance":
        return f"{underlying}USDT"
    if exchange == "okx":
        return f"{underlying}-USDT-SWAP"
    return None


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


def _candidate_sort_key(
    candidate: ParityArbCandidate,
) -> tuple[bool, Decimal, int, Decimal, str, str, str]:
    return (
        not candidate.executable_flag,
        -candidate.basis_net_apr_pct,
        candidate.expiry_ms,
        candidate.strike,
        candidate.direction,
        candidate.call_symbol,
        candidate.put_symbol,
    )


def _push_top(heap: list[_ParityHeapItem], candidate: ParityArbCandidate) -> None:
    item = _ParityHeapItem(_candidate_sort_key(candidate), candidate)
    if len(heap) < TOP_LIMIT:
        heapq.heappush(heap, item)
    elif item.sort_key < heap[0].sort_key:
        heapq.heapreplace(heap, item)


def _calc_score(
    *,
    basis_net_apr_pct: Decimal,
    call_spread_pct: Decimal,
    put_spread_pct: Decimal,
    moneyness_pct: Decimal,
    max_moneyness_pct: Decimal,
) -> float:
    apr_f = float(basis_net_apr_pct)
    apr_term = max(-40.0, min(60.0, apr_f * 1.5)) if isfinite(apr_f) else 0.0
    spread_f = float(call_spread_pct + put_spread_pct)
    spread_penalty = min(20.0, max(0.0, spread_f * 0.6)) if isfinite(spread_f) else 20.0
    moneyness_ratio = (
        float(moneyness_pct / max_moneyness_pct) if max_moneyness_pct > 0 else 0.0
    )
    moneyness_penalty = (
        min(10.0, max(0.0, moneyness_ratio) * 10.0) if isfinite(moneyness_ratio) else 10.0
    )
    raw_score = 40.0 + apr_term - spread_penalty - moneyness_penalty
    if not isfinite(raw_score):
        return 0.0
    return round(max(0.0, min(100.0, raw_score)), 2)


def _iter_active_pairs(
    snapshot: ChainSnapshot,
    *,
    expected_exchange: str,
    expected_underlying: str,
    now_ms: int,
    warnings: list[str],
) -> Iterator[tuple[int, Decimal, Quote, Quote]]:
    """建键前校验规格与身份，按 CALL/PUT 双索引消歧并流式产出同 (expiry_ms, strike) 配对。"""
    calls: dict[tuple[int, Decimal], Quote] = {}
    puts: dict[tuple[int, Decimal], Quote] = {}
    dup_calls: set[tuple[int, Decimal]] = set()
    dup_puts: set[tuple[int, Decimal]] = set()
    dup_samples: list[str] = []
    invalid_spec_count = 0
    invalid_identity_count = 0
    invalid_identity_samples: list[str] = []

    for quote in snapshot.quotes:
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

        pair_key = (inst.expiry_ms, inst.strike)
        if inst.side == "CALL":
            target_map = calls
            target_dup = dup_calls
        else:
            target_map = puts
            target_dup = dup_puts

        if pair_key in target_dup:
            continue
        if pair_key in target_map:
            target_dup.add(pair_key)
            del target_map[pair_key]
            if len(dup_samples) < 3:
                dup_samples.append(inst.symbol)
            continue
        target_map[pair_key] = quote

    label = snapshot.exchange.upper()
    if invalid_spec_count:
        warnings.append(f"{label} 期权链存在 {invalid_spec_count} 个执行价或合约单位无效的合约，已跳过")
    if invalid_identity_count:
        sample_text = "、".join(invalid_identity_samples)
        suffix = f"（如 {sample_text}）" if sample_text else ""
        warnings.append(
            f"{label} 期权链存在 {invalid_identity_count} 个标的或结算币身份不匹配的合约{suffix}，已跳过"
        )
    dup_key_count = len(dup_calls) + len(dup_puts)
    if dup_key_count:
        sample_text = "、".join(dup_samples)
        warnings.append(
            f"{label} 期权链存在 {dup_key_count} 个重复合约键"
            f"（如 {sample_text}），已跳过对应合成配对"
        )

    if len(calls) <= len(puts):
        for pair_key, call_q in calls.items():
            if pair_key in dup_puts:
                continue
            put_q = puts.get(pair_key)
            if put_q is not None:
                yield pair_key[0], pair_key[1], call_q, put_q
    else:
        for pair_key, put_q in puts.items():
            if pair_key in dup_calls:
                continue
            call_q = calls.get(pair_key)
            if call_q is not None:
                yield pair_key[0], pair_key[1], call_q, put_q


def _evaluate_freshness(
    *,
    snapshot: ChainSnapshot,
    perp: PerpLegSummary | None,
    perp_bid: Decimal | None,
    perp_ask: Decimal | None,
    now_ms: int,
    stale: bool,
    perp_stale: bool,
) -> tuple[bool, str | None]:
    """双维度新鲜度硬门禁：校验期权链与永续 BBO 的陈旧标志、各自年龄及双腿时间差。"""
    reasons: list[str] = []

    if stale:
        reasons.append("期权链快照来自陈旧缓存")
    if perp_stale:
        reasons.append("永续参考快照来自陈旧缓存")

    opt_age_ms = now_ms - snapshot.as_of_ms
    if opt_age_ms > MAX_AGE_MS:
        reasons.append(f"期权链快照已滞后 {opt_age_ms / 1000:.1f} 秒（上限 30 秒）")
    elif opt_age_ms < 0:
        reasons.append(f"期权链快照时间戳超前当前时间 {-opt_age_ms / 1000:.1f} 秒")

    if perp is None or perp_bid is None or perp_ask is None or perp_bid > perp_ask:
        reasons.append("永续参考买一/卖一盘口缺失或异常")
    elif perp.bbo_as_of_ms is None:
        reasons.append("永续盘口缺少源时间戳")
    else:
        perp_age_ms = now_ms - perp.bbo_as_of_ms
        if perp_age_ms > MAX_AGE_MS:
            reasons.append(f"永续盘口已滞后 {perp_age_ms / 1000:.1f} 秒（上限 30 秒）")
        elif perp_age_ms < -MAX_FUTURE_SKEW_MS:
            reasons.append(f"永续盘口时间戳超前当前时间 {-perp_age_ms / 1000:.1f} 秒")
        gap_ms = abs(snapshot.as_of_ms - perp.bbo_as_of_ms)
        if gap_ms > MAX_GAP_MS:
            reasons.append(f"期权链与永续盘口时间差达 {gap_ms / 1000:.1f} 秒（上限 30 秒）")

    if reasons:
        return False, "；".join(reasons)
    return True, None


def build_parity_perp_arb(
    *,
    snapshot: ChainSnapshot,
    perp: PerpLegSummary | None,
    params: ParityArbParams,
    now_ms: int,
    stale: bool = False,
    perp_stale: bool = False,
    extra_warnings: Iterable[str] = (),
) -> ParityArbResponse:
    """按同所同 (expiry_ms, strike) 配对 Call+Put 并与线性永续测算精确合成基差。"""
    with localcontext() as ctx:
        ctx.prec = 128

        expected_exchange = params.exchange.strip().lower()
        expected_underlying = params.underlying.strip().upper()
        warnings: list[str] = list(extra_warnings)
        warnings.extend(snapshot.partial_warnings)

        snap_exchange = snapshot.exchange.strip().lower()
        snap_underlying = snapshot.underlying.strip().upper()
        identity_errors: list[str] = []
        if snap_exchange != expected_exchange or snap_underlying != expected_underlying:
            identity_errors.append(
                f"期权链快照身份不匹配（收到 {snapshot.exchange}/{snapshot.underlying}，"
                f"期望 {expected_exchange}/{expected_underlying}）"
            )
        if expected_exchange not in EXCHANGE_FEE_DEFAULTS:
            identity_errors.append(f"不支持的交易所：{expected_exchange}")

        spot = _positive(snapshot.index_price)
        if spot is None:
            identity_errors.append("期权链现货指数无效")

        perp_valid: PerpLegSummary | None = perp
        expected_perp_symbol = _expected_perp_symbol(expected_exchange, expected_underlying)
        if perp is not None:
            p_ex = perp.exchange.strip().lower()
            p_und = perp.underlying.strip().upper()
            p_sym = perp.symbol.strip().upper()
            if (
                p_ex != expected_exchange
                or p_und != expected_underlying
                or expected_perp_symbol is None
                or p_sym != expected_perp_symbol
            ):
                warnings.append(
                    f"永续参考快照身份或线性合约不匹配"
                    f"（收到 {perp.exchange}/{perp.underlying}/{perp.symbol}，"
                    f"期望 {expected_exchange}/{expected_underlying}/{expected_perp_symbol or 'N/A'}），"
                    "已忽略该永续行情"
                )
                perp_valid = None

        perp_bid = _positive(perp_valid.bid) if perp_valid is not None else None
        perp_ask = _positive(perp_valid.ask) if perp_valid is not None else None
        perp_bbo_valid = (
            perp_valid is not None
            and perp_bid is not None
            and perp_ask is not None
            and perp_bid <= perp_ask
        )

        as_of_ms = (
            max(snapshot.as_of_ms, perp_valid.bbo_as_of_ms)
            if perp_valid is not None and perp_valid.bbo_as_of_ms is not None
            else snapshot.as_of_ms
        )
        effective_stale = stale or perp_stale

        if identity_errors:
            reason = "；".join(identity_errors)
            warnings.extend(identity_errors)
            return ParityArbResponse(
                exchange=expected_exchange,
                underlying=expected_underlying,
                as_of_ms=as_of_ms,
                index_price=spot if spot is not None else D(0),
                stale=effective_stale,
                partial_warnings=_dedup(warnings),
                perp=perp_valid,
                summary=ParityArbSummary(
                    option_as_of_ms=snapshot.as_of_ms,
                    perp_bbo_as_of_ms=perp_valid.bbo_as_of_ms if perp_valid else None,
                    perp_funding_as_of_ms=perp_valid.funding_as_of_ms if perp_valid else None,
                    freshness_ok=False,
                    freshness_reason=reason,
                ),
                opportunities=[],
            )

        assert spot is not None
        freshness_ok, freshness_reason = _evaluate_freshness(
            snapshot=snapshot,
            perp=perp_valid,
            perp_bid=perp_bid,
            perp_ask=perp_ask,
            now_ms=now_ms,
            stale=stale,
            perp_stale=perp_stale,
        )
        if not freshness_ok and freshness_reason:
            warnings.append(f"平价套利新鲜度门禁未通过：{freshness_reason}")

        if not perp_bbo_valid:
            return ParityArbResponse(
                exchange=expected_exchange,
                underlying=expected_underlying,
                as_of_ms=as_of_ms,
                index_price=spot,
                stale=effective_stale,
                partial_warnings=_dedup(warnings),
                perp=perp_valid,
                summary=ParityArbSummary(
                    option_as_of_ms=snapshot.as_of_ms,
                    perp_bbo_as_of_ms=perp_valid.bbo_as_of_ms if perp_valid else None,
                    perp_funding_as_of_ms=perp_valid.funding_as_of_ms if perp_valid else None,
                    freshness_ok=False,
                    freshness_reason=freshness_reason,
                ),
                opportunities=[],
            )

        assert perp_valid is not None and perp_bid is not None and perp_ask is not None
        fee_rate, fee_cap = resolve_fee_schedule(
            expected_exchange,
            params.fee_rate,
            params.fee_cap_ratio,
        )

        funding_note: str | None = None
        raw_funding_apr: float | None = None
        if perp_valid.funding_apr_pct is None or not isfinite(perp_valid.funding_apr_pct):
            funding_note = "永续资金费率暂缺，仅展示基差年化"
        elif perp_valid.funding_as_of_ms is None:
            funding_note = "永续资金费率时间戳缺失，已屏蔽资金费贡献，仅展示基差年化"
            warnings.append("永续资金费率时间戳缺失，已屏蔽合并参考年化")
        else:
            funding_age_ms = now_ms - perp_valid.funding_as_of_ms
            if funding_age_ms > MAX_FUNDING_AGE_MS:
                funding_note = (
                    f"永续资金费率已过期（滞后 {funding_age_ms / 1000:.1f} 秒，"
                    f"上限 {MAX_FUNDING_AGE_MS // 1000} 秒），已屏蔽资金费贡献，仅展示基差年化"
                )
                warnings.append(
                    f"永续资金费率已过期（滞后 {funding_age_ms / 1000:.1f} 秒），已屏蔽合并参考年化"
                )
            elif perp_valid.funding_as_of_ms - now_ms > MAX_FUTURE_SKEW_MS:
                funding_note = (
                    f"永续资金费率时间戳超前当前时间 "
                    f"{(perp_valid.funding_as_of_ms - now_ms) / 1000:.1f} 秒，"
                    "已屏蔽资金费贡献，仅展示基差年化"
                )
                warnings.append("永续资金费率时间戳超前异常，已屏蔽合并参考年化")
            else:
                raw_funding_apr = perp_valid.funding_apr_pct

        min_dte_ms = D(str(params.min_dte_days)) * D(DAY_MS)
        max_dte_ms = D(str(params.max_dte_days)) * D(DAY_MS)
        evaluated_pairs = 0
        positive_basis_count = 0
        best_basis_net_apr_pct: Decimal | None = None
        best_combined_ref_apr_pct: float | None = None
        top_heap: list[_ParityHeapItem] = []

        for expiry_ms, strike, call_q, put_q in _iter_active_pairs(
            snapshot,
            expected_exchange=expected_exchange,
            expected_underlying=expected_underlying,
            now_ms=now_ms,
            warnings=warnings,
        ):
            rem_ms = D(expiry_ms - now_ms)
            if not (min_dte_ms <= rem_ms <= max_dte_ms):
                continue
            days = rem_ms / D(DAY_MS)
            if days < MIN_APR_DTE_DAYS:
                continue
            dte_days = float(days)
            if not isfinite(dte_days):
                continue

            expiry_date, expiry_type, is_major_expiry = classify_expiry(expiry_ms)
            if params.only_major_expiries and not is_major_expiry:
                continue

            moneyness_pct = abs(strike - spot) / spot * D(100)
            if moneyness_pct > params.max_moneyness_pct:
                continue

            c_inst = call_q.instrument
            p_inst = put_q.instrument
            if c_inst.settlement_type != p_inst.settlement_type or c_inst.unit != p_inst.unit:
                continue

            c_prices = _resolve_quote_prices(
                call_q,
                spot=spot,
                max_spread_pct=params.max_spread_pct,
            )
            p_prices = _resolve_quote_prices(
                put_q,
                spot=spot,
                max_spread_pct=params.max_spread_pct,
            )
            if c_prices is None or p_prices is None:
                continue
            c_bid, c_ask, c_spread, c_nbid, c_nask = c_prices
            p_bid, p_ask, p_spread, p_nbid, p_nask = p_prices

            is_inverse = c_inst.settlement_type == "inverse"
            c_ntick = _positive(c_inst.native_tick_size)
            p_ntick = _positive(p_inst.native_tick_size)
            valid_nticks = [tick for tick in (c_ntick, p_ntick) if tick is not None]
            ntick = max(valid_nticks) if valid_nticks else None
            official_fwd = _positive(call_q.forward_price) or _positive(put_q.forward_price)

            pair_produced = False
            directions: tuple[
                tuple[
                    ParityDirection,
                    Literal["sell", "buy"],
                    Literal["sell", "buy"],
                    Literal["buy", "sell"],
                    Decimal,
                    Decimal,
                    Decimal | None,
                    Decimal | None,
                    Decimal,
                    float | None,
                ],
                ...,
            ] = (
                (
                    "short_syn_long_perp",
                    "sell",
                    "buy",
                    "buy",
                    c_bid,
                    p_ask,
                    c_nbid,
                    p_nask,
                    perp_ask,
                    -raw_funding_apr if raw_funding_apr is not None else None,
                ),
                (
                    "long_syn_short_perp",
                    "buy",
                    "sell",
                    "sell",
                    c_ask,
                    p_bid,
                    c_nask,
                    p_nbid,
                    perp_bid,
                    raw_funding_apr if raw_funding_apr is not None else None,
                ),
            )

            for (
                direction,
                call_action,
                put_action,
                perp_action,
                call_px_usd,
                put_px_usd,
                call_native,
                put_native,
                perp_px,
                funding_effect_apr,
            ) in directions:
                if is_inverse:
                    if call_native is None or put_native is None:
                        continue
                    d_coin = call_native - put_native
                    q_scale = D(1) - d_coin
                    if not (MIN_INVERSE_Q <= q_scale <= MAX_INVERSE_Q):
                        continue
                    syn_fwd = strike / q_scale
                    if not (syn_fwd.is_finite() and syn_fwd > 0):
                        continue
                    if direction == "short_syn_long_perp":
                        gross_basis_usd = q_scale * (syn_fwd - perp_px)
                    else:
                        gross_basis_usd = q_scale * (perp_px - syn_fwd)
                    tick_sens: Decimal | None = None
                    if ntick is not None:
                        deltas: list[Decimal] = []
                        for q_alt in (q_scale - ntick, q_scale + ntick):
                            if q_alt > 0:
                                alt_fwd = strike / q_alt
                                if alt_fwd.is_finite():
                                    deltas.append(abs(alt_fwd - syn_fwd))
                        if deltas:
                            tick_sens = max(deltas)
                else:
                    q_scale = D(1)
                    syn_fwd = strike + call_px_usd - put_px_usd
                    if not (syn_fwd.is_finite() and syn_fwd > 0):
                        continue
                    if direction == "short_syn_long_perp":
                        gross_basis_usd = syn_fwd - perp_px
                    else:
                        gross_basis_usd = perp_px - syn_fwd
                    tick_sens = None

                call_open_fee_usd, _, _, _ = calc_open_fee(
                    spot=spot,
                    unit=D(1),
                    price_usd=call_px_usd,
                    fee_rate=fee_rate,
                    fee_cap_ratio=fee_cap,
                    settlement_type=c_inst.settlement_type,
                    native_price=call_native if is_inverse else None,
                )
                put_open_fee_usd, _, _, _ = calc_open_fee(
                    spot=spot,
                    unit=D(1),
                    price_usd=put_px_usd,
                    fee_rate=fee_rate,
                    fee_cap_ratio=fee_cap,
                    settlement_type=p_inst.settlement_type,
                    native_price=put_native if is_inverse else None,
                )
                perp_roundtrip_fee_usd = D(2) * q_scale * perp_px * params.perp_fee_rate
                total_est_fee_usd = call_open_fee_usd + put_open_fee_usd + perp_roundtrip_fee_usd
                net_basis_usd = gross_basis_usd - total_est_fee_usd

                notional = q_scale * perp_px
                if not (notional.is_finite() and notional > 0 and net_basis_usd.is_finite()):
                    continue
                basis_net_apr_pct = (net_basis_usd / notional) * D(100) * (D(365) / days)
                if not basis_net_apr_pct.is_finite():
                    continue

                combined_ref_apr_pct: float | None = None
                if funding_effect_apr is not None and isfinite(funding_effect_apr):
                    basis_apr_f = float(basis_net_apr_pct)
                    if isfinite(basis_apr_f):
                        combined_val = basis_apr_f + funding_effect_apr
                        if isfinite(combined_val):
                            combined_ref_apr_pct = combined_val

                pair_produced = True
                if net_basis_usd > 0:
                    positive_basis_count += 1
                if (
                    best_basis_net_apr_pct is None
                    or basis_net_apr_pct > best_basis_net_apr_pct
                ):
                    best_basis_net_apr_pct = basis_net_apr_pct
                if combined_ref_apr_pct is not None and (
                    best_combined_ref_apr_pct is None
                    or combined_ref_apr_pct > best_combined_ref_apr_pct
                ):
                    best_combined_ref_apr_pct = combined_ref_apr_pct

                risk_notes: list[str] = []
                if not freshness_ok and freshness_reason:
                    risk_notes.append(f"行情新鲜度未通过，仅观察不可执行：{freshness_reason}")
                if is_inverse:
                    risk_notes.append(
                        f"每 1 币期权名义配对 {q_scale:.4f} 币线性永续，盘中币本位保证金路径非对称"
                    )
                if funding_effect_apr is None:
                    risk_notes.append(funding_note or "永续资金费率暂缺，仅展示基差年化")
                else:
                    risk_notes.append("永续资金费率按当前单期外推，后续浮动且不锁定")
                risk_notes.append("未含实值到期行权费与退出滑点")

                score = _calc_score(
                    basis_net_apr_pct=basis_net_apr_pct,
                    call_spread_pct=c_spread,
                    put_spread_pct=p_spread,
                    moneyness_pct=moneyness_pct,
                    max_moneyness_pct=params.max_moneyness_pct,
                )

                candidate = ParityArbCandidate(
                    exchange=expected_exchange,
                    settlement_type=c_inst.settlement_type,
                    quote_currency=c_inst.quote_currency,
                    expiry_date=expiry_date,
                    expiry_ms=expiry_ms,
                    expiry_type=expiry_type,
                    is_major_expiry=is_major_expiry,
                    dte_days=dte_days,
                    strike=strike,
                    moneyness_pct=moneyness_pct,
                    direction=direction,
                    call_symbol=c_inst.symbol,
                    put_symbol=p_inst.symbol,
                    option_unit=c_inst.unit,
                    call_action=call_action,
                    put_action=put_action,
                    perp_action=perp_action,
                    call_price_usd=call_px_usd,
                    put_price_usd=put_px_usd,
                    call_native_price=call_native if is_inverse else None,
                    put_native_price=put_native if is_inverse else None,
                    perp_price_used=perp_px,
                    hedge_perp_qty_per_coin=q_scale,
                    synthetic_forward_usd=syn_fwd,
                    official_forward_usd=official_fwd,
                    tick_sensitivity_usd=tick_sens,
                    gross_basis_usd=gross_basis_usd,
                    call_open_fee_usd=call_open_fee_usd,
                    put_open_fee_usd=put_open_fee_usd,
                    perp_roundtrip_fee_usd=perp_roundtrip_fee_usd,
                    total_est_fee_usd=total_est_fee_usd,
                    net_basis_usd=net_basis_usd,
                    basis_net_apr_pct=basis_net_apr_pct,
                    perp_funding_effect_apr_pct=funding_effect_apr,
                    combined_ref_apr_pct=combined_ref_apr_pct,
                    call_spread_pct=c_spread,
                    put_spread_pct=p_spread,
                    score=score,
                    executable_flag=freshness_ok,
                    risk_notes=risk_notes,
                )
                _push_top(top_heap, candidate)

            if pair_produced:
                evaluated_pairs += 1

        opportunities = [
            item.candidate
            for item in sorted(top_heap, key=lambda item: item.sort_key)
        ]
        summary = ParityArbSummary(
            evaluated_pairs=evaluated_pairs,
            positive_basis_count=positive_basis_count,
            best_basis_net_apr_pct=best_basis_net_apr_pct,
            best_combined_ref_apr_pct=best_combined_ref_apr_pct,
            option_as_of_ms=snapshot.as_of_ms,
            perp_bbo_as_of_ms=perp_valid.bbo_as_of_ms,
            perp_funding_as_of_ms=perp_valid.funding_as_of_ms,
            freshness_ok=freshness_ok,
            freshness_reason=freshness_reason,
        )
        return ParityArbResponse(
            exchange=expected_exchange,
            underlying=expected_underlying,
            as_of_ms=as_of_ms,
            index_price=spot,
            stale=effective_stale,
            partial_warnings=_dedup(warnings),
            perp=perp_valid,
            summary=summary,
            opportunities=opportunities,
        )
