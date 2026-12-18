"""双方向挂单报价、盘口撤单条件和预留对冲的单笔授权。"""
from contextlib import contextmanager, nullcontext
from copy import deepcopy
from dataclasses import replace
from decimal import Decimal, MAX_EMAX, MIN_EMIN, ROUND_CEILING, ROUND_FLOOR, ROUND_HALF_EVEN, localcontext
import json
import os
from typing import TypedDict
from weakref import WeakKeyDictionary

from tools.fill_sim.core import common_step, day, dec, walk
from ._parse import (MISSING, check_funding_blacklist_row, decimal_context_key,
                     has_fill_evidence, method_unhooked, risk_decimal_context,
                     send_latency_trim_enabled, stage1_perf_fast_path_enabled,
                     strict_json_eq, strict_object)
from . import external as external_module
from . import ownership as ownership_module
from . import program_risk as program_risk_module
from .admission import AdmissionError, OpeningLimits, book_dict, book_time
from .optw3_policy import (check_favorable_reverse_liquidity, is_optw3_cex_usdt_crypto_instruments,
                           valid_favorable_grant)
from .adapters import validate_intent
from .external_accounting import history_index
from .external import route_symbol
from .external_fx import NATIVE_USD, require_fresh_fx
from .inventory import leg_inventory, replay_pair_cashflows
from .policy import (Instrument, UNBOUNDED_MAX_SIZE_VENUES, _convergence_fraction,
                     _review_funding_cost, reduction_limit_price, validate_spec)
from .position_values import key_currency, usd_value
from .quote_pricing import (DEFAULT_FX_DRIFT_BUFFER_BPS, entry_fx_buffer_bps,
                            quote_usdt_bounds, require_trading_fx)
from .ownership import journal_positions, program_contracts
from .program_accounting import funding_view, program_floating
from .program_funding import allocate_funding
from .program_risk import journal_fingerprint, require_program_proof
from .settlement_policy import open_buffer_seconds
from .settings import check_dex_open_switches, risk_settings, volume_floor
from .sizing import size_plan
from .storage import (
    _ORIG_STORE_ITER_ORDERS,
    _ORIG_STORE_JOURNAL_FP_VERSION,
    orders_fast_guard_ok,
)


_OTHER_POS_CACHE = WeakKeyDictionary()
_OTHER_FP_CACHE = WeakKeyDictionary()
_ORIG_EXT_DIGEST = external_module.digest
_ORIG_ROUTE_SYMBOL = route_symbol


def _store_other_pos_cache(store, store_db, key, positions):
    try:
        with store.lock:
            if (getattr(store, '_read_snapshot_depth', 0) == 0
                    and getattr(store, 'db', None) is store_db
                    and store.orders_full_version() == key[0]):
                prev = _OTHER_POS_CACHE.get(store)
                if not (prev is not None and prev[1] is store_db
                        and prev[0][0][1:] == key[0][1:] and prev[0][0][0] > key[0][0]):
                    _OTHER_POS_CACHE[store] = (key, store_db, dict(positions))
    except TypeError:
        pass


def _store_other_fp_cache(store, store_db, key, fp_value):
    try:
        with store.lock:
            if (getattr(store, '_read_snapshot_depth', 0) == 0
                    and getattr(store, 'db', None) is store_db
                    and store.journal_fp_version() == key[0]):
                prev = _OTHER_FP_CACHE.get(store)
                if not (prev is not None and prev[1] is store_db
                        and prev[0][0][1:] == key[0][1:] and prev[0][0][0] > key[0][0]):
                    _OTHER_FP_CACHE[store] = (key, store_db, fp_value)
    except TypeError:
        pass


def _inc_bounded(counter, key, limit=32):
    try:
        if counter is None or limit < 1:
            return
        # Reserve one slot for overflow and bound the size of retained strings.
        if type(key) is not str or len(key) > 128 or (key not in counter and len(counter) >= limit - 1):
            key = 'other'
        counter[key] = counter.get(key, 0) + 1
    except Exception:
        pass


REDUCTION_BPS = (5, 15, 30)
_MISSING = MISSING


@contextmanager
def _maker_decimal_context():
    """防止调用方低 prec（如 prec=3）污染报价与选价，同时保持默认 28 位输出兼容既有精确断言。"""
    with localcontext() as ctx:
        ctx.prec = max(ctx.prec, 28)
        ctx.rounding = ROUND_HALF_EVEN
        ctx.Emax = MAX_EMAX
        ctx.Emin = MIN_EMIN
        ctx.clamp = 0
        yield ctx


class MakerReservation(TypedDict, total=False):
    """价格及数量默认使用共同单位，两组带原生语义的逐腿数组用于敞口核算。"""
    maker_leg: int
    hedge_leg: int
    quantity: str
    maker_price: str
    hedge_limit_price: str
    hedge_depth_limit_price: str
    hedge_emergency_limit_price: str
    hedge_max_usd: str
    hedge_max_native_notional: str
    maker_fee_rate: str
    hedge_fee_rate: str
    reserved_leg_native_qty: list[str]
    reserved_upper_price: list[str]


class _QuoteOptions(TypedDict, total=False):
    hedge_pricing_price: str
    dynamic_hedge_widened: bool
    dynamic_hedge_shadow_price: str
    inside_tick_applied: bool
    inside_tick_shadow_eligible: bool


class MakerQuote(_QuoteOptions):
    maker_leg: int
    hedge_leg: int
    quantity: str
    maker_price: str
    maker_price_bound: str
    hedge_limit_price: str
    limits: list[str]
    baseline_bps: str
    excess_bps: str
    raw_excess_bps: str
    net_bps: str
    target_net_bps: str
    fee_bps: str
    funding_cost_bps: str
    min_hedgeable_qty: str
    min_reduce_qty: str
    hedge_depth_usd: str
    hedge_depth_mult: str
    reservation: MakerReservation
    sizing: dict
    open_interests: list


class _AnchorEvidence(TypedDict, total=False):
    pair_cash_lower: str
    program_upnl: str
    anchor_delta: str


class Permit(_AnchorEvidence):
    cid: str
    pair_id: str
    path: str
    snapshot_version: int
    proof_snapshot_version: int
    unhedged_gap: str
    quantity: str
    price: str
    hedge_pnl_lower: str
    worst_daily: str
    worst_total: str


def _round(value, step, rounding, *, allow_zero=False):
    value, step = dec(value), dec(step)
    if step <= 0 or value < 0 or (not value and not allow_zero):
        raise ValueError('invalid_price_or_step')
    # 用整除及精确余数判定边界，避免先舍入商导致差一个刻度。
    with localcontext() as context:
        context.prec = max(context.prec, len(value.as_tuple().digits), len(step.as_tuple().digits),
                           value.adjusted() - step.as_tuple().exponent + 2)
        units, remainder = divmod(value, step)
        if remainder and rounding == ROUND_CEILING:
            units += 1
        return units * step


def floor_tick(price, tick) -> Decimal:
    return _round(price, tick, ROUND_FLOOR)


def ceil_tick(price, tick) -> Decimal:
    return _round(price, tick, ROUND_CEILING)


def ceil_step(qty, step) -> Decimal:
    return _round(qty, step, ROUND_CEILING, allow_zero=True)


def floor_step(qty, step) -> Decimal:
    return _round(qty, step, ROUND_FLOOR, allow_zero=True)


def _levels(rows, *, bids):
    levels = [(dec(p), dec(q)) for p, q in rows]
    if (not levels or any(min(p, q) <= 0 for p, q in levels)
            or any((a <= b if bids else a >= b) for (a, _), (b, _) in zip(levels, levels[1:]))):
        raise ValueError('invalid_depth')
    return levels


def _project_common_price(inst, raw_common_price, direction):
    """按原生市场价格格点（含 Hyperliquid 5 位有效数字动态格点）向外/内投影并返回共同单位价格。"""
    m = inst.multiplier
    if getattr(inst, 'price_grid_kind', None):
        grid = inst.price_grid()
        return grid.project(dec(raw_common_price) * m, direction) / m
    tick = dec(inst.tick) / m
    return ceil_tick(raw_common_price, tick) if direction == 'up' else floor_tick(raw_common_price, tick)


def _accept_common_price(inst, common_price) -> bool:
    """核验共同单位价格折回原生委托价后满足该市场价格格点可提交性。"""
    try:
        p = dec(common_price)
    except (TypeError, ValueError, ArithmeticError):
        return False
    if not p.is_finite() or p <= 0:
        return False
    native = p * inst.multiplier
    if getattr(inst, 'price_grid_kind', None):
        return inst.price_grid().accept(native)
    return floor_tick(native, inst.tick) == native


def _step_common_price(inst, common_price, direction):
    """在目标市场价格格点上严格向指定方向推进至少 1 个合法格点步长。"""
    p = dec(common_price)
    m = inst.multiplier
    tick_common = dec(inst.tick) / m
    if not getattr(inst, 'price_grid_kind', None):
        stepped = p + tick_common if direction == 'up' else p - tick_common
        if stepped <= 0:
            raise ValueError('invalid_price')
        return stepped
    grid = inst.price_grid()
    native = p * m
    step = grid._joint_step(native.adjusted()) if hasattr(grid, '_joint_step') else dec(inst.tick)
    eps = min(dec(inst.tick), step)
    if direction == 'up':
        cand = grid.project(native + eps, 'up')
        if cand <= native:
            cand = grid.project(native + step, 'up')
        return cand / m
    if native <= eps:
        raise ValueError('invalid_price')
    cand = grid.project(native - eps, 'down')
    if cand >= native:
        if native <= step:
            raise ValueError('invalid_price')
        cand = grid.project(native - step, 'down')
    return cand / m


def _maker_fx_factors(instruments, fx_band, now, values):
    """校验跨币种 Maker 定价与 USD 名义上限折算因子；同币对共享汇率在价格比中严格相消，USD 敞口仍用已核验上界。"""
    quotes = (instruments[0].spec.quote, instruments[1].spec.quote)
    if all(q == 'USDT' for q in quotes):
        return None, ((dec(1), dec(1)), (dec(1), dec(1))), (dec(1), dec(1)), dec(0)
    if fx_band is None:
        raise ValueError('fx_unavailable')
    verified_fx = require_trading_fx(fx_band, now, coin='USDC')
    cross_quote = quotes[0] != quotes[1]
    pricing_bounds, notional_upper = [], []
    for q in quotes:
        if q == 'USDT':
            pricing_bounds.append((dec(1), dec(1)))
            notional_upper.append(dec(1))
        elif q == 'USDC':
            low, high = quote_usdt_bounds('USDC', verified_fx, now=now)
            # 同币对（USDC↔USDC）价格比与挂单边界严格相消，不重复扣除 FX 买卖价差；USD 敞口与预算仍用已核验上界。
            pricing_bounds.append((low, high) if cross_quote else (dec(1), dec(1)))
            notional_upper.append(max(high, dec(verified_fx['upper'])))
        else:
            raise ValueError('unsupported_quote_currency')
    fx_buf = entry_fx_buffer_bps(
        quotes[0], quotes[1], values.get('fx_drift_buffer_bps', DEFAULT_FX_DRIFT_BUFFER_BPS)
    )
    return verified_fx, tuple(pricing_bounds), tuple(notional_upper), fx_buf


def _reserved_edge(m, price, hedge, fees, maker_rate, funding, baseline, values, now, *,
                   pricing_bounds=None, fx_buf=dec(0), cross_quote=False):
    h = 1 - m
    fees = tuple(map(dec, fees))
    minimum = dec(values['min_excess_bps'])
    target = dec(values.get('min_target_net_bps', 5))
    frac = _convergence_fraction(values.get('convergence_fraction', .5))
    (l_0, h_0), (l_1, h_1) = pricing_bounds if pricing_bounds is not None else ((dec(1), dec(1)), (dec(1), dec(1)))
    h_m = h_1 if m else h_0
    h_h = h_0 if m else h_1
    buy, sell = (hedge, price) if m else (price, hedge)
    fee = ((price * h_m * maker_rate + hedge * h_h * fees[h]
            + buy * h_0 * fees[0] + sell * h_1 * fees[1]) * 10000 / (buy * l_0))
    carry = _review_funding_cost(funding, now, values.get('funding_stress_seconds', -1),
                                 [dict(notional=buy), dict(notional=sell)],
                                 pricing_bounds=pricing_bounds if cross_quote else None)
    cost = fee + carry + fx_buf
    excess = (sell * l_1 / (buy * h_0) - 1) * 10000 - baseline
    required = max(minimum + cost, (target + cost) / frac)
    return fee, carry, excess, required


def _emergency_cost_model(m, h, p_m, maker_book, qty, fees, baseline, now, max_book_age_seconds, *,
                          pricing_bounds=None, fx_buf=dec(0)):
    """以同一份已核验 FX 边界比较紧急对冲成本与 Maker 腿直接减仓成本。"""
    (l_0, h_0), (l_1, h_1) = pricing_bounds if pricing_bounds is not None else ((dec(1), dec(1)), (dec(1), dec(1)))
    f_h = dec(fees[h]) * 10000
    f_close = (dec(fees[0]) + dec(fees[1])) * 10000
    f_m = dec(fees[m]) * 10000

    def _hedge_loss(px):
        s = ((p_m * l_1 / (px * h_0) - 1) * 10000 if m == 1
             else (px * l_1 / (p_m * h_0) - 1) * 10000)
        return max(dec(0), baseline + f_h + f_close + fx_buf - s)

    loss_reduce = None
    if maker_book is not None:
        try:
            m_book = book_dict(maker_book)
            if all(0 <= dec(now) - t <= dec(max_book_age_seconds)
                   for t in (dec(m_book['received_at']), book_time(m_book))):
                m_levels = _levels(m_book['asks' if m == 1 else 'bids'], bids=(m == 0))
                m_fill = walk(m_levels, quantity=qty)
                if dec(m_fill['qty']) == qty:
                    v_r = dec(m_fill['vwap'])
                    slip = ((v_r / p_m - 1) * 10000 if m == 1 else (1 - v_r / p_m) * 10000)
                    loss_reduce = max(dec(0), slip) + dec(REDUCTION_BPS[0]) + f_m
        except (AttributeError, IndexError, KeyError, TypeError, ValueError):
            loss_reduce = None
    return _hedge_loss, loss_reduce, f_h, f_close


def _hedge_price_allowed(reservation, order_price_common) -> bool:
    h = reservation['hedge_leg']
    limit = dec(reservation['hedge_limit_price'])
    if 'hedge_emergency_limit_price' not in reservation:
        return order_price_common == limit
    emerg = dec(reservation['hedge_emergency_limit_price'])
    if h == 0:
        return limit <= order_price_common <= emerg
    return emerg <= order_price_common <= limit


def _effective_leg_cap_usd(values, max_leg_usd=None, *, reservation=None, notional_upper_h=None,
                           include_reservation=False, include_exec_reservation=False):
    """计算单腿 USD 硬上限：同时受 150 USD、order_usd_max、CROSSEX_MAX_LEG_USD 与预留（限价或可执行）上限约束。"""
    cap = dec(150)
    raw_order_max = values.get('order_usd_max', 150) if isinstance(values, dict) else 150
    if raw_order_max is not None:
        cap = min(cap, dec(raw_order_max))
    if max_leg_usd is not None:
        v = dec(max_leg_usd)
        if not 0 < v <= dec(150):
            raise ValueError('hard_limit_config_invalid')
        cap = min(cap, v)
    else:
        env_leg = os.environ.get('CROSSEX_MAX_LEG_USD')
        if env_leg is not None and str(env_leg).strip() != '':
            v = dec(env_leg)
            if not 0 < v <= dec(150):
                raise ValueError('hard_limit_config_invalid')
            cap = min(cap, v)
    if include_exec_reservation and isinstance(reservation, dict):
        if 'hedge_exec_max_usd' in reservation:
            cap = min(cap, dec(reservation['hedge_exec_max_usd']))
        elif 'hedge_max_usd' in reservation:
            res_cap = dec(reservation['hedge_max_usd'])
            if 'hedge_max_native_notional' not in reservation and notional_upper_h is not None:
                res_cap = res_cap * notional_upper_h
            cap = min(cap, res_cap)
    elif include_reservation and isinstance(reservation, dict) and 'hedge_max_usd' in reservation:
        res_cap = dec(reservation['hedge_max_usd'])
        if 'hedge_max_native_notional' not in reservation and notional_upper_h is not None:
            res_cap = res_cap * notional_upper_h
        cap = min(cap, res_cap)
    return cap


def select_hedge_price(reservation, pair, hedge_book, maker_book, quantity, instruments, fees, now,
                       max_book_age_seconds, *, maker_fill_price=None, fx_band=None, max_leg_usd=None) -> tuple[Decimal | None, str | None]:
    """Maker 成交后选择对冲限价：原限价内优先直走原限价；越过原限价时在预留紧急带内以同一份已核验 FX 比较对冲与强平成本。"""
    with _maker_decimal_context():
        return _select_hedge_price_impl(
            reservation, pair, hedge_book, maker_book, quantity, instruments, fees, now,
            max_book_age_seconds, maker_fill_price=maker_fill_price, fx_band=fx_band, max_leg_usd=max_leg_usd,
        )


def _select_hedge_price_impl(reservation, pair, hedge_book, maker_book, quantity, instruments, fees, now,
                             max_book_age_seconds, *, maker_fill_price=None, fx_band=None, max_leg_usd=None) -> tuple[Decimal | None, str | None]:
    h = reservation['hedge_leg']
    m = reservation['maker_leg']
    limit = dec(reservation['hedge_limit_price'])
    qty = dec(quantity)
    try:
        book = book_dict(hedge_book)
        if not all(0 <= dec(now) - t <= dec(max_book_age_seconds)
                   for t in (dec(book['received_at']), book_time(book))):
            return None, 'maker_hedge_book_stale'
        levels = _levels(book['bids' if h else 'asks'], bids=bool(h))
        fill = walk(levels, quantity=qty)
        if dec(fill['qty']) != qty:
            return None, 'maker_adverse_book'
        deepest = dec(fill['deepest'])
        vwap_h = dec(fill['vwap'])
    except (AttributeError, IndexError, KeyError, TypeError, ValueError):
        return None, 'maker_adverse_book'
    if (deepest >= limit if h else deepest <= limit):
        if not _accept_common_price(instruments[h], limit):
            return None, 'maker_adverse_book'
        cfg_vals_fast = (pair.get('config_at_open') or {}).get('values')
        vals_fast = cfg_vals_fast if isinstance(cfg_vals_fast, dict) else {}
        eff_fx_fast = fx_band if fx_band is not None else (pair.get('fill') or {}).get('fx_band')
        try:
            _, _, nu_fast, _ = _maker_fx_factors(instruments, eff_fx_fast, now, vals_fast)
        except ValueError as error:
            return None, str(error)
        with risk_decimal_context(rounding=ROUND_CEILING):
            usd_cap_fast = _effective_leg_cap_usd(
                vals_fast, max_leg_usd, reservation=reservation, notional_upper_h=nu_fast[h],
                include_exec_reservation=True,
            )
            exec_native_fast = max(dec(fill['notional']), qty * limit) if h == 1 else qty * limit
            if exec_native_fast * nu_fast[h] > usd_cap_fast:
                return None, 'leg_notional_limit'
        return limit, None
    if 'hedge_emergency_limit_price' not in reservation:
        return None, 'maker_adverse_book'
    emerg = dec(reservation['hedge_emergency_limit_price'])
    if (deepest < emerg if h else deepest > emerg):
        return None, 'maker_adverse_book'
    if maker_fill_price is None or isinstance(maker_fill_price, bool):
        return None, 'hedge_worse_than_reduce'
    try:
        p_m = dec(maker_fill_price)
    except (TypeError, ValueError, ArithmeticError):
        return None, 'hedge_worse_than_reduce'
    if not p_m.is_finite() or p_m <= 0:
        return None, 'hedge_worse_than_reduce'
    cfg_vals = (pair.get('config_at_open') or {}).get('values')
    vals = cfg_vals if isinstance(cfg_vals, dict) else {}
    eff_fx_band = fx_band if fx_band is not None else (pair.get('fill') or {}).get('fx_band')
    try:
        _, pricing_bounds, notional_upper, fx_buf = _maker_fx_factors(instruments, eff_fx_band, now, vals)
    except ValueError as error:
        return None, str(error)
    (l_0, h_0), (l_1, _) = pricing_bounds
    n_h = notional_upper[h]
    baseline = dec(pair.get('baseline_at_open', 0))
    _hedge_loss, loss_reduce, f_h, f_close = _emergency_cost_model(
        m, h, p_m, maker_book, qty, fees, baseline, now, max_book_age_seconds,
        pricing_bounds=pricing_bounds, fx_buf=fx_buf,
    )
    if loss_reduce is None:
        return None, 'hedge_worse_than_reduce'
    if loss_reduce <= 0 or _hedge_loss(vwap_h) >= loss_reduce:
        return None, 'hedge_worse_than_reduce'

    common_h = instruments[h].common()
    tick_h = dec(common_h.tick)
    # 原生名义上限与 USD 硬上限分离比较，避免 USDC<1 时被 USD 数值误压低原生上限；同时受预留可执行上限约束。
    native_cap = dec(reservation.get('hedge_max_native_notional', reservation['hedge_max_usd']))
    usd_cap = _effective_leg_cap_usd(
        vals, max_leg_usd, reservation=reservation, notional_upper_h=n_h, include_reservation=True,
    )
    if 'hedge_exec_max_usd' in reservation:
        usd_cap = min(usd_cap, dec(reservation['hedge_exec_max_usd']))
    max_notional = min(native_cap, usd_cap / n_h)
    min_notional = dec(instruments[h].spec.min_notional)
    if max_notional <= 0 or min_notional > max_notional:
        return None, 'maker_adverse_book'
    try:
        notional_ceil = _project_common_price(instruments[h], max_notional / qty, 'down')
        notional_floor = _project_common_price(instruments[h], min_notional / qty, 'up') if min_notional > 0 else dec(0)
    except ValueError:
        return None, 'maker_adverse_book'

    s_min = baseline + f_h + f_close + fx_buf - loss_reduce
    denom = dec(1) + s_min / 10000
    cushion = max(dec(8) / 10000, 2 * tick_h / deepest)
    try:
        if h == 0:
            low = max(limit, _project_common_price(instruments[h], deepest, 'up'))
            if denom > 0:
                p_indiff = p_m * l_1 / (h_0 * denom)
                t_ceil = _project_common_price(instruments[h], p_indiff, 'down')
                if t_ceil >= p_indiff:
                    t_ceil = _step_common_price(instruments[h], t_ceil, 'down')
                indiff_high = min(emerg, t_ceil)
            else:
                indiff_high = emerg
            if low <= 0 or low > indiff_high:
                return None, 'hedge_worse_than_reduce'
            low = max(low, notional_floor)
            high = min(indiff_high, notional_ceil)
            if low > high:
                return None, 'maker_adverse_book'
            cand = _project_common_price(instruments[h], deepest * (1 + cushion), 'up')
            target_px = min(high, max(low, cand))
        else:
            high = min(limit, _project_common_price(instruments[h], deepest, 'down'))
            if denom <= 0:
                t_floor = _project_common_price(instruments[h], tick_h, 'up')
            else:
                p_indiff = p_m * h_0 * denom / l_1
                t_floor = _project_common_price(instruments[h], p_indiff, 'up')
                if t_floor <= p_indiff:
                    t_floor = _step_common_price(instruments[h], t_floor, 'up')
            indiff_low = max(emerg, t_floor)
            if high <= 0 or indiff_low > high:
                return None, 'hedge_worse_than_reduce'
            low = max(indiff_low, notional_floor)
            high = min(high, notional_ceil)
            if low > high:
                return None, 'maker_adverse_book'
            raw_cand = deepest * (1 - cushion)
            cand = _project_common_price(instruments[h], raw_cand, 'down') if raw_cand > 0 else low
            target_px = max(low, min(high, cand))
    except ValueError:
        return None, 'maker_adverse_book'

    if target_px <= 0 or not _hedge_price_allowed(reservation, target_px) or not _accept_common_price(instruments[h], target_px):
        return None, 'maker_adverse_book'
    if (target_px > deepest if h else target_px < deepest):
        return None, 'maker_adverse_book'
    if _hedge_loss(target_px) >= loss_reduce:
        return None, 'hedge_worse_than_reduce'
    native_qty = qty / instruments[h].multiplier
    native_px = target_px * instruments[h].multiplier
    native_notional = native_qty * native_px
    with risk_decimal_context(rounding=ROUND_CEILING):
        hard_cap = _effective_leg_cap_usd(
            vals, max_leg_usd, reservation=reservation, notional_upper_h=n_h,
            include_exec_reservation=True,
        )
        if not (min_notional <= native_notional <= max_notional and native_notional * n_h <= usd_cap):
            return None, 'maker_adverse_book'
        exec_native_em = max(dec(fill['notional']), native_notional) if h == 1 else native_notional
        if exec_native_em * n_h > hard_cap:
            return None, 'leg_notional_limit'
    return target_px, 'emergency_hedge'


def release_edge(reservation, books, order, instruments, fees, maker_rate, funding, baseline, values, limits, now, *,
                 fx_band=None, maker_fill_price=None, max_leg_usd=None, funding_ttl=None,
                 funding_grant=None, allow_favorable=False, verified_crypto=False):
    with _maker_decimal_context():
        return _release_edge_impl(
            reservation, books, order, instruments, fees, maker_rate, funding, baseline, values, limits, now,
            fx_band=fx_band, maker_fill_price=maker_fill_price, max_leg_usd=max_leg_usd, funding_ttl=funding_ttl,
            funding_grant=funding_grant, allow_favorable=allow_favorable, verified_crypto=verified_crypto,
        )


def _release_edge_impl(reservation, books, order, instruments, fees, maker_rate, funding, baseline, values, limits, now, *,
                       fx_band=None, maker_fill_price=None, max_leg_usd=None, funding_ttl=None,
                       funding_grant=None, allow_favorable=False, verified_crypto=False):
    m, h = reservation['maker_leg'], reservation['hedge_leg']
    _, pricing_bounds, notional_upper, fx_buf = _maker_fx_factors(instruments, fx_band, now, values)
    cross_quote = instruments[0].spec.quote != instruments[1].spec.quote
    price, hedge = dec(reservation['maker_price']), dec(reservation['hedge_limit_price'])
    leg = order['leg']
    quantity = dec(order['quantity']) * instruments[leg].multiplier
    posting = order['role'] == 'maker_open'
    order_price_common = dec(order['price']) / instruments[leg].multiplier
    price_ok = (order_price_common == price) if posting else _hedge_price_allowed(reservation, order_price_common)
    if (leg != (m if posting else h) or not price_ok or not _accept_common_price(instruments[leg], order_price_common)
            or not 0 < quantity <= dec(reservation['quantity']) or posting and quantity != dec(reservation['quantity'])):
        raise ValueError('maker_reservation_changed')
    book_reservation = reservation if posting else dict(reservation, hedge_limit_price=str(order_price_common))
    require_reserved_book(book_reservation, books[h], quantity, now, limits.book_age_seconds, check_exec_cap=False)
    if not posting or h == 1:
        # 无论挂单放行（卖对冲）还是对冲发单，均复核可执行名义额不突破单腿硬上限（150 USD / order_usd_max / CROSSEX_MAX_LEG_USD / 预留上限）。
        if h == 1:
            h_book_cap = book_dict(books[h])
            h_levels_cap = _levels(h_book_cap['bids'], bids=True)
            h_fill_cap = walk(h_levels_cap, quantity=quantity)
            ref_limit_px = hedge if posting else order_price_common
            exec_native_cap = max(dec(h_fill_cap['notional']), quantity * ref_limit_px)
        else:
            exec_native_cap = quantity * order_price_common
        with risk_decimal_context(rounding=ROUND_CEILING):
            exec_usd = exec_native_cap * notional_upper[h]
            leg_cap_usd = _effective_leg_cap_usd(
                values, max_leg_usd, reservation=reservation, notional_upper_h=notional_upper[h],
                include_exec_reservation=True,
            )
            if exec_usd > leg_cap_usd:
                raise ValueError('leg_notional_limit')
    if posting:
        if (price <= dec(books[m].bids[0][0]) if m else price >= dec(books[m].asks[0][0])):
            raise ValueError('maker_would_cross')
        levels = _levels(books[h].bids if h else books[h].asks, bids=bool(h))
        depth_limit = dec(reservation.get('hedge_depth_limit_price', reservation['hedge_limit_price']))
        depth = sum(p * q for p, q in levels if (p >= depth_limit if h else p <= depth_limit))
        if depth < dec(values.get('maker_min_hedge_depth_mult', 3)) * quantity * levels[0][0]:
            raise ValueError('maker_adverse_book')
    def _funding_age_ok(row):
        age = dec(now) - dec(row['captured_at'])
        if funding_ttl is not None:
            return 0 <= age < dec(funding_ttl)
        return 0 <= age <= 300
    if (any(not 0 <= dec(f) < dec('.02') for f in fees) or not 0 <= maker_rate < dec('.02')
            or any(row.get('history_ok') is not True or not _funding_age_ok(row)
                   or dec(row['next'])-dec(now) < open_buffer_seconds(row) for row in funding)):
        raise ValueError('open_gate_changed')
    try:
        for row in funding:
            check_funding_blacklist_row(row)
    except ValueError:
        raise ValueError('open_gate_changed') from None
    crypto_f_ok = is_optw3_cex_usdt_crypto_instruments(instruments, verified_crypto=(verified_crypto is True))
    raw_res_grant = reservation.get('optw3_funding_grant')
    has_res_grant = valid_favorable_grant(raw_res_grant)
    eff_grant = None if posting else (funding_grant if funding_grant is not None else raw_res_grant)
    if not crypto_f_ok or not valid_favorable_grant(eff_grant):
        eff_grant = None
    if isinstance(limits, OpeningLimits) and method_unhooked(limits, 'funding', OpeningLimits.funding):
        # 挂单放行默认关闭 F 级升级；仅在显式布尔 True 授权且原预留携带合法 grant 时才允许按 live 规则复核 F。
        f_mode = None if (crypto_f_ok and (not posting or (allow_favorable is True and has_res_grant))) else 'off'
        f_decision = limits.funding(
            funding, mode=f_mode, now=now, stress_seconds=values.get('funding_stress_seconds'),
            grant=eff_grant, return_decision=True,
        )
        if posting and (has_res_grant or f_decision.used_favorable) and not check_favorable_reverse_liquidity(books, quantity):
            raise AdmissionError('funding_diff', subreason='favorable_6_to_8_reverse_depth_fail')
    else:
        limits.funding(funding)
    hedge_eval = hedge if posting else order_price_common
    _, _, excess, required = _reserved_edge(
        m, price, hedge_eval, fees, maker_rate, funding, baseline, values, now,
        pricing_bounds=pricing_bounds, fx_buf=fx_buf, cross_quote=cross_quote,
    )
    if posting or order_price_common == hedge:
        if excess < required:
            raise ValueError('review_rejected')
    else:
        # 任何越过原预留价的紧急对冲委托，一律必须在放行时刻基于同一份已核验 FX 与新鲜双腿盘口复核：
        # 紧急对冲损失严格小于直接减仓成本（绝不因 excess >= required 跳过 Maker 盘口校验）。
        p_m = price if maker_fill_price is None else dec(maker_fill_price)
        if not p_m.is_finite() or p_m <= 0:
            raise ValueError('review_rejected')
        _hedge_loss, loss_reduce, _, _ = _emergency_cost_model(
            m, h, p_m, books[m], quantity, fees, baseline, now, limits.book_age_seconds,
            pricing_bounds=pricing_bounds, fx_buf=fx_buf,
        )
        if loss_reduce is None or loss_reduce <= 0:
            raise ValueError('review_rejected')
        h_book = book_dict(books[h])
        h_levels = _levels(h_book['bids' if h else 'asks'], bids=bool(h))
        h_fill = walk(h_levels, quantity=quantity)
        if dec(h_fill['qty']) != quantity:
            raise ValueError('maker_adverse_book')
        if _hedge_loss(order_price_common) >= loss_reduce or _hedge_loss(dec(h_fill['vwap'])) >= loss_reduce:
            raise ValueError('review_rejected')
    return excess


def _sell_hedge_headroom_bps(values=None) -> Decimal:
    raw = os.getenv('CROSSEX_OPTW2_SELL_HEDGE_EXEC_HEADROOM_BPS', '')
    if raw == '':
        return dec(0)
    try:
        bps = dec(raw)
    except (ValueError, TypeError, ArithmeticError):
        raise ValueError('invalid_hedge_headroom_bps') from None
    if isinstance(raw, bool) or not 0 <= bps <= 50:
        raise ValueError('invalid_hedge_headroom_bps')
    return bps


def _strategy_config(name, field, default, maximum):
    prefix = 'CROSSEX_OPTW2_' + name
    mode = os.getenv(prefix + '_MODE', 'off').strip().lower()
    if mode not in ('off', 'shadow', 'live'):
        raise ValueError('invalid_' + name.lower() + '_mode')
    raw = os.getenv(prefix + '_' + field, default).strip()
    try:
        bps = dec(raw)
    except (ValueError, TypeError, ArithmeticError):
        raise ValueError('invalid_' + name.lower() + '_' + field.lower()) from None
    if '_' in raw or not bps.is_finite() or not 0 <= bps <= maximum:
        raise ValueError('invalid_' + name.lower() + '_' + field.lower())
    return mode, bps


def dynamic_hedge_config() -> tuple[str, Decimal]:
    return _strategy_config('DYNAMIC_HEDGE', 'MAX_BPS', '4', 6)


def inside_tick_config() -> tuple[str, Decimal]:
    return _strategy_config('INSIDE_TICK', 'MAX_COST_BPS', '1', 2)


def leg_pref_config() -> tuple[str, Decimal]:
    return _strategy_config('LEG_PREF', 'TOLERANCE_BPS', '2', 4)


def max_open_tick_bps(environ=None) -> Decimal:
    """读取自动开仓单跳粗细上限（bps）。未设置或空字符串为 0（关闭），非法值一律 fail-closed。"""
    raw = (os.environ if environ is None else environ).get('CROSSEX_MAX_OPEN_TICK_BPS', '')
    if raw is None or (isinstance(raw, str) and raw.strip() == ''):
        return dec(0)
    if isinstance(raw, bool) or not isinstance(raw, str):
        raise ValueError('invalid_max_open_tick_bps')
    text = raw.strip()
    if '_' in text:
        raise ValueError('invalid_max_open_tick_bps')
    try:
        bps = dec(text)
    except (ValueError, TypeError, ArithmeticError):
        raise ValueError('invalid_max_open_tick_bps') from None
    if not bps.is_finite() or not 0 <= bps <= 500:
        raise ValueError('invalid_max_open_tick_bps')
    return bps


def _leg_tick_step_common(inst, ref_px: Decimal) -> Decimal:
    """计算合约在 common 价格 ref_px 处的保守单跳步长（覆盖固定 tick 与 HL 联合格点）。"""
    m = dec(inst.multiplier)
    if not m.is_finite() or m <= 0:
        raise ValueError('invalid_tick_spec')
    if getattr(inst, 'price_grid_kind', None):
        # 动态联合格点（如 Hyperliquid）：先投影到相邻合法联合格点，再取相邻合法格点最大步长，避免未对齐盘口低估单跳。
        lo = _project_common_price(inst, ref_px, 'down')
        hi = _project_common_price(inst, ref_px, 'up')
        if not (lo.is_finite() and hi.is_finite() and lo > 0 and hi >= lo):
            raise ValueError('invalid_tick_spec')
        steps = []
        lo_up = _step_common_price(inst, lo, 'up')
        if lo_up <= lo:
            raise ValueError('invalid_tick_spec')
        steps.append(lo_up - lo)
        if hi != lo:
            hi_up = _step_common_price(inst, hi, 'up')
            if hi_up <= hi:
                raise ValueError('invalid_tick_spec')
            steps.append(hi_up - hi)
        try:
            lo_down = _step_common_price(inst, lo, 'down')
            if 0 < lo_down < lo:
                steps.append(lo - lo_down)
        except ValueError:
            pass
        step_common = max(steps)
    else:
        raw_tick = dec(inst.tick)
        if not raw_tick.is_finite() or raw_tick <= 0:
            raise ValueError('invalid_tick_spec')
        step_common = raw_tick / m
    if not step_common.is_finite() or step_common <= 0:
        raise ValueError('invalid_tick_spec')
    return step_common


def check_open_tick_bps(instruments, books, *, max_bps=None) -> None:
    """自动开仓粗 Tick 毒币门禁：任一腿保守单跳（相对 bid）严格大于上限时抛 AdmissionError('tick_too_coarse')。"""
    if max_bps is None:
        cap = max_open_tick_bps()
    else:
        if isinstance(max_bps, bool):
            raise ValueError('invalid_max_open_tick_bps')
        try:
            cap = dec(max_bps)
        except (ValueError, TypeError, ArithmeticError):
            raise ValueError('invalid_max_open_tick_bps') from None
        if not cap.is_finite() or not 0 <= cap <= 500:
            raise ValueError('invalid_max_open_tick_bps')
    if cap <= 0:
        return
    if not isinstance(instruments, (list, tuple)) or not isinstance(books, (list, tuple)) or len(instruments) != len(books) or not instruments:
        raise AdmissionError('tick_too_coarse')
    with localcontext() as ctx:
        ctx.Emax = MAX_EMAX
        ctx.Emin = MIN_EMIN
        for inst, book in zip(instruments, books):
            try:
                row = book_dict(book)
                bids = row.get('bids') or ()
                asks = row.get('asks') or ()
                if not bids or not asks:
                    raise ValueError('empty_book')
                bid = dec(bids[0][0])
                ask = dec(asks[0][0])
                if not (bid.is_finite() and ask.is_finite() and 0 < bid <= ask):
                    raise ValueError('invalid_book')
                if getattr(inst, 'price_grid_kind', None):
                    m = dec(inst.multiplier)
                    raw_tick = dec(inst.tick)
                    if not (m.is_finite() and m > 0 and raw_tick.is_finite() and raw_tick > 0):
                        raise ValueError('invalid_tick_spec')
                    ctx.prec = max(
                        34,
                        len(raw_tick.as_tuple().digits)
                        + len(m.as_tuple().digits)
                        + len(cap.as_tuple().digits)
                        + len(bid.as_tuple().digits)
                        + 24,
                    )
                    step_common = _leg_tick_step_common(inst, bid)
                    lhs = step_common * 10000
                    rhs = cap * bid
                else:
                    # 固定 tick 完全零除法比较：raw_tick * 10000 > cap * bid * multiplier，消除任意位数小数舍入误差。
                    m = dec(inst.multiplier)
                    raw_tick = dec(inst.tick)
                    if not (m.is_finite() and m > 0 and raw_tick.is_finite() and raw_tick > 0):
                        raise ValueError('invalid_tick_spec')
                    ctx.prec = max(
                        34,
                        len(raw_tick.as_tuple().digits)
                        + len(m.as_tuple().digits)
                        + len(cap.as_tuple().digits)
                        + len(bid.as_tuple().digits)
                        + 16,
                    )
                    lhs = raw_tick * 10000
                    rhs = cap * bid * m
                if not (lhs.is_finite() and rhs.is_finite()):
                    raise ValueError('nonfinite_tick_compare')
                too_coarse = lhs > rhs
            except Exception:
                raise AdmissionError('tick_too_coarse') from None
            if too_coarse:
                raise AdmissionError('tick_too_coarse')


def _inside_tick_price(inst, m, bid, ask, base_price, max_cost_bps) -> Decimal | None:
    if base_price <= 0:
        return None
    try:
        improved = _step_common_price(inst, base_price, 'down' if m else 'up')
    except ValueError:
        return None
    if ((improved > bid > 0 if m else 0 < improved < ask)
            and _accept_common_price(inst, improved)
            and abs(improved - base_price) / base_price * 10000 <= max_cost_bps):
        return improved
    return None


def _candidate(m, instruments, common, books, fees, maker_rate, funding, baseline,
               values, available, leg_cap, interests, now, gaps, *, parsed_books=None,
               pricing_bounds=None, notional_upper=None, fx_buf=dec(0), _diag=None, _leg_diag=None,
               maker_price_override=None, dynamic_config=None):
    def rejected(stage, reason):
        if _leg_diag is not None:
            try:
                if stage >= _leg_diag[0]:
                    _leg_diag[:] = stage, reason
            except Exception:
                pass

    h = 1 - m
    (l_0, h_0), (l_1, h_1) = pricing_bounds if pricing_bounds is not None else ((dec(1), dec(1)), (dec(1), dec(1)))
    n_0, n_1 = notional_upper if notional_upper is not None else (dec(1), dec(1))
    n_m, n_h = (n_1, n_0) if m else (n_0, n_1)
    cross_quote = instruments[0].spec.quote != instruments[1].spec.quote
    same_quote_usdt = all(i.spec.quote == 'USDT' for i in instruments)
    steps = [i.spec.qty_step for i in common]
    step = common_step(*steps)
    if parsed_books is not None:
        m_bids, m_asks = parsed_books[m]
        bid, ask = m_bids[0][0], m_asks[0][0]
    else:
        bid, ask = dec(books[m].bids[0][0]), dec(books[m].asks[0][0])
    dyn_mode, dyn_max = dynamic_config or dynamic_hedge_config()
    price = maker_price_override
    if price is None:
        price = _project_common_price(instruments[m], ask, 'up') if m else _project_common_price(instruments[m], bid, 'down')
    if not (price > bid > 0 if m else 0 < price < ask) or not _accept_common_price(instruments[m], price):
        rejected(5, 'invalid_price')
        return None
    if parsed_books is not None:
        levels = parsed_books[h][0] if h else parsed_books[h][1]
    else:
        levels = books[h].bids if h else books[h].asks
        levels = [(dec(p), dec(q)) for p, q in levels]
    ref = levels[0][0]
    headroom_bps = _sell_hedge_headroom_bps(values) if h else dec(0)
    ref_headroom = ref * (1 + headroom_bps / 10000) if headroom_bps else ref
    buffer = dec(values.get('maker_hedge_buffer_bps', 3))
    exit_levels = books[0].bids if m == 0 else books[1].asks
    exit_bps = max(buffer, dec(max(REDUCTION_BPS)))
    depth_mult = dec(values.get('maker_min_hedge_depth_mult', 3))
    cap = min(dec(values['order_usd_max']), dec(leg_cap), dec(150))
    maker_cap = min(cap, dec(values.get('maker_order_usd_max', 15)))
    frac = _convergence_fraction(values.get('convergence_fraction', .5))
    minimum, target = dec(values['min_excess_bps']), dec(values.get('min_target_net_bps', 5))
    if not 1 <= buffer <= 15 or not 2 <= depth_mult <= 10:
        raise ValueError('invalid_config')

    valid_ois = []
    for inst_leg, oi in zip(common, interests):
        try:
            if (oi['unit_verified'] is True and oi['market_key'] == inst_leg.market.key
                    and 0 <= dec(now) - dec(oi['at']) <= 300 and dec(oi['usd']) >= 0):
                valid_ois.append(dec(oi['usd']))
        except (KeyError, TypeError, ValueError):
            pass
    oi_budget = min(valid_ois) * dec(values['oi_fraction']) if valid_ois else None

    pricing_memo = {}

    def pricing(deepest):
        key = deepest.as_tuple()
        cached = pricing_memo.get(key)
        if cached is not None:
            return cached
        hedge = (_project_common_price(instruments[h], deepest * (1 - buffer / 10000), 'down') if h else
                 _project_common_price(instruments[h], deepest * (1 + buffer / 10000), 'up'))
        if hedge <= 0 or not _accept_common_price(instruments[h], hedge):
            raise ValueError('invalid_price')
        result = price_edge(hedge)
        pricing_memo[key] = result
        return result

    def price_edge(hedge):
        fee, carry, excess, required = _reserved_edge(
            m, price, hedge, fees, maker_rate, funding, baseline, values, now,
            pricing_bounds=pricing_bounds, fx_buf=fx_buf, cross_quote=cross_quote,
        )
        rho = 1 + (baseline + required) / 10000
        bound = (_project_common_price(instruments[m], hedge * rho * h_0 / l_1, 'up') if m
                 else _project_common_price(instruments[m], hedge * l_1 / (rho * h_0), 'down'))
        return hedge, fee, carry, excess, required - excess, bound

    def widened_edge(deepest, base, emergency):
        inst = instruments[h]
        anchor = base[0]
        if h:
            cap_px = max(emergency, _project_common_price(inst, deepest * (1 - dyn_max / 10000), 'up'))
        else:
            cap_px = min(emergency, _project_common_price(inst, deepest * (1 + dyn_max / 10000), 'down'))
        if (cap_px >= anchor if h else cap_px <= anchor):
            return base

        def _valid_normal(px):
            ordered = emergency <= px <= anchor if h else anchor <= px <= emergency
            actual = (1 - px / deepest if h else px / deepest - 1) * 10000
            if not ordered or actual > dyn_max or not _accept_common_price(inst, px):
                return None, None
            edge = price_edge(px)
            _, fee, carry, excess, gap, bound = edge
            if (gap <= 0 and excess - fee - carry - fx_buf >= minimum
                    and excess * frac - fee - carry - fx_buf >= target
                    and (price >= bound if m else price <= bound)):
                return edge, gap
            return None, gap

        best, outside_gap = _valid_normal(cap_px)
        if best is not None:
            return best
        best, outside = base, cap_px
        for _ in range(6):
            inside = best[0]
            # Estimate the break-even grid point from the gap in quote currency.
            # The estimate only selects the next probe. Every price is rechecked.
            probe = (inside + outside) / 2
            if outside_gap is not None and outside_gap > 0:
                slack = -best[4] * (inside if m else price)
                deficit = outside_gap * (outside if m else price)
                probe = inside + (outside - inside) * slack / (slack + deficit)
            try:
                mid = _project_common_price(inst, probe, 'up' if h else 'down')
                if mid == inside:
                    mid = _step_common_price(inst, inside, 'down' if h else 'up')
            except ValueError:
                break
            if mid == outside:
                break
            edge, gap = _valid_normal(mid)
            if edge is None:
                outside, outside_gap = mid, gap
            else:
                best = edge
        return best

    hedge0, fee0, carry0, excess0, gap0, _ = pricing(ref)
    gaps.append(gap0)
    buy0, sell0 = (hedge0, price) if m else (price, hedge0)
    var_fee = (maker_rate + fees[1]) if m else (2 * fees[1])
    fast = os.environ.get('CROSSEX_OPTW_P4A_FAST_PATH', '1') != '0'
    if fast and (not same_quote_usdt or valid_ois):
        # Isolate the sell schedule before clamping the combined carry. A small
        # net carry at the top says nothing about its slope at deeper prices.
        stress = values.get('funding_stress_seconds', -1)
        try:
            sell_fund_abs = dec(0)
            sell_rate = abs(dec(funding[1]['rate']))
            if sell_rate and (cross_quote or (stress is not None and int(stress) >= 0)):
                schedules = [dict(funding[0], rate=0), dict(funding[1], rate=-sell_rate)]
                unit = [dict(notional=1), dict(notional=1)]
                sell_fund_abs = _review_funding_cost(schedules, now, stress, unit) / 10000
            cost_slope = h_1 * (var_fee + sell_fund_abs) / l_0
            monotone = (maker_cap >= 0 and abs(baseline) <= 100000
                        and frac * l_1 / h_0 - cost_slope > 0 and l_1 / h_0 - cost_slope > 0)
        except (ArithmeticError, KeyError, TypeError, ValueError):
            monotone = False
        drift = fx_buf
    else:
        monotone = (same_quote_usdt and maker_cap >= 0
                    and abs(baseline) <= 100000 and carry0 * buy0 < (frac - var_fee) * 9999 * sell0)
        drift = 0
    eps = dec('1e-9')
    if (monotone and (same_quote_usdt or valid_ois)
            and (gap0 > eps or excess0 - fee0 - carry0 - drift < minimum - eps
                 or excess0 * frac - fee0 - carry0 - drift < target - eps)):
        # 顶档零滑点下仍无盈利空间时跳过 size_plan，同时保留相同的 OI 与参数校验异常语义。
        if not valid_ois:
            raise ValueError('oi_missing')
        dec(available)
        dec(values['depth_fraction'])
        dec(values['oi_fraction'])
        if fast and _diag is not None:
            _diag['maker_top_skip'] = _diag.get('maker_top_skip', 0) + 1
        if _leg_diag is not None:
            try:
                with localcontext():
                    if (carry0 > 0 and excess0 - fee0 - drift >= minimum - eps
                            and excess0 * frac - fee0 - drift >= target - eps):
                        rejected(0, 'top_skip_funding')
                    elif excess0 * frac - fee0 - carry0 - drift < target - eps:
                        rejected(0, 'top_skip_target')
                    elif excess0 - fee0 - carry0 - drift < minimum - eps:
                        rejected(0, 'top_skip_net')
                    else:
                        rejected(0, 'top_skip_gap')
            except Exception:
                pass
        return None

    def evaluate(q, fills, _limits):
        if dec(fills[h]['qty']) != q:
            rejected(1, 'qty_unfilled')
            return None
        deepest_raw = dec(fills[h]['deepest'])
        base = pricing(deepest_raw)
        hedge_base, fee, carry, excess, gap, bound = base
        net = excess - fee - carry - fx_buf
        target_net = excess * frac - fee - carry - fx_buf
        if gap > 0 or net < minimum or target_net < target or (price < bound if m else price > bound):
            if _leg_diag is not None:
                try:
                    with localcontext():
                        if carry > 0 and net + carry >= minimum and target_net + carry >= target and gap <= 0:
                            rejected(2, 'funding_cost')
                        elif target_net < target:
                            rejected(2, 'target_net_below_min')
                        elif net < minimum:
                            rejected(2, 'net_below_min')
                        else:
                            rejected(2, 'gap_or_bound')
                except Exception:
                    pass
            return None
        depth = sum((p * qty for p, qty in levels if (p >= hedge_base if h else p <= hedge_base)), dec(0))
        if depth < depth_mult * q * ref:
            rejected(3, 'hedge_depth')
            return None
        # 买入减空取对齐 tick 后的卖挂限价作名义额下界，卖出减多取吃满数量后的保护卖价。
        deepest = walk(exit_levels, quantity=q)['deepest']
        m_grid = common[m].price_grid() if getattr(common[m], 'price_grid_kind', None) else None
        exit_price = price if m else dec(reduction_limit_price(deepest, 'sell', common[m].tick, exit_bps, grid=m_grid))
        emerg_bps = dec(max(REDUCTION_BPS))
        if h == 0:
            raw_emerg = _project_common_price(instruments[h], hedge_base * (1 + emerg_bps / 10000), 'up')
            stepped = _step_common_price(instruments[h], hedge_base, 'up')
            emerg_hedge = max(raw_emerg, stepped)
        else:
            try:
                raw_emerg = _project_common_price(instruments[h], hedge_base * (1 - emerg_bps / 10000), 'down')
            except ValueError:
                raw_emerg = dec(0)
            try:
                stepped = _step_common_price(instruments[h], hedge_base, 'down')
            except ValueError:
                stepped = dec(0)
            if raw_emerg > 0 and stepped > 0:
                emerg_hedge = min(raw_emerg, stepped)
            elif raw_emerg > 0:
                emerg_hedge = raw_emerg
            elif stepped > 0:
                emerg_hedge = stepped
            else:
                emerg_hedge = hedge_base
        if not (_accept_common_price(instruments[m], price)
                and _accept_common_price(instruments[h], hedge_base)
                and _accept_common_price(instruments[h], emerg_hedge)):
            rejected(5, 'invalid_price')
            return None

        widened = base
        if dyn_mode != 'off' and dyn_max > buffer:
            widened = widened_edge(deepest_raw, base, emerg_hedge)
        if dyn_mode == 'live' and widened != base:
            quote = reserve(q, deepest_raw, depth, exit_price, hedge_base, emerg_hedge, widened)
            if quote is not None:
                quote['reservation']['hedge_depth_limit_price'] = str(hedge_base)
                quote.update(hedge_pricing_price=str(hedge_base), dynamic_hedge_widened=True)
                return quote
        quote = reserve(q, deepest_raw, depth, exit_price, hedge_base, emerg_hedge, base)
        if quote is not None and dyn_mode != 'off':
            quote['hedge_pricing_price'] = str(hedge_base)
            if dyn_mode == 'shadow' and widened != base:
                quote['dynamic_hedge_shadow_price'] = str(widened[0])
        return quote

    def reserve(q, deepest_raw, depth, exit_price, hedge_base, emerg_hedge, edge):
        hedge, fee, carry, excess, _, bound = edge
        net = excess - fee - carry - fx_buf
        target_net = excess * frac - fee - carry - fx_buf

        def min_quantity(leg, at_price, increment):
            spec = common[leg].spec
            return ceil_step(max(dec(spec.min_qty), dec(spec.min_notional) / at_price), increment)

        hedge_upper = hedge if h else emerg_hedge
        min_hedge = min_quantity(h, emerg_hedge if h else min(hedge_base, hedge), step)
        min_reduce = min_quantity(m, exit_price, steps[m])
        buy_limit, sell_limit = (hedge, price) if m else (price, hedge)
        buy_upper = hedge_upper if m else buy_limit
        sell_exec_ref = max(hedge_upper, ref_headroom) if h else sell_limit
        upper = [buy_upper, max(sell_limit, ask1_top, sell_exec_ref)]
        with risk_decimal_context(rounding=ROUND_CEILING):
            hedge_max_native = q * hedge_upper
            hedge_max_usd = hedge_max_native * n_h
            # 卖出对冲腿实际逐档成交价最高可达买一 ref，单腿硬上限与 OI 预算均须覆盖实际可成交上界。
            hedge_exec_usd = q * (sell_exec_ref if h else hedge_upper) * n_h
            maker_usd = q * price * n_m
            pair_usd = q * (upper[0] * n_0 + upper[1] * n_1)
            oi_leg0_usd = q * (hedge_upper if m else price) * n_0
            oi_leg1_usd = q * sell_exec_ref * n_1
            min_maker = min_quantity(m, price, steps[m])
            if (q < max(min_hedge, min_reduce, min_maker)
                    or maker_usd > maker_cap or hedge_max_usd > cap or hedge_exec_usd > cap or pair_usd > available):
                if _leg_diag is not None:
                    try:
                        if q < min_reduce:
                            rejected(6, 'min_reduce_qty')
                        elif q < min_hedge:
                            rejected(6, 'min_hedge_qty')
                        elif q < min_maker:
                            rejected(6, 'min_maker_qty')
                        elif pair_usd > available:
                            rejected(7, 'available_budget')
                        else:
                            rejected(7, 'notional_cap')
                    except Exception:
                        pass
                return None
            if oi_budget is not None and (oi_leg0_usd > oi_budget or oi_leg1_usd > oi_budget):
                rejected(8, 'oi_budget')
                return None
        reservation = dict(maker_leg=m, hedge_leg=h, quantity=str(q), maker_price=str(price),
                           hedge_limit_price=str(hedge), hedge_emergency_limit_price=str(emerg_hedge),
                           hedge_max_usd=str(hedge_max_usd),
                           hedge_exec_max_usd=str(hedge_exec_usd),
                           hedge_max_native_notional=str(hedge_max_native),
                           maker_fee_rate=str(maker_rate), hedge_fee_rate=str(fees[h]),
                           reserved_leg_native_qty=[str(q / i.multiplier) for i in instruments],
                           reserved_upper_price=[str(p * i.multiplier) for p, i in zip(upper, instruments)])
        buy_raw, sell_raw = (deepest_raw, price) if m else (price, deepest_raw)
        raw_excess = (sell_raw * l_1 / (buy_raw * h_0) - 1) * 10000 - baseline
        return dict(maker_leg=m, hedge_leg=h, quantity=str(q), maker_price=str(price),
                    limits=[str(buy_limit), str(sell_limit)],
                    hedge_limit_price=str(hedge), maker_price_bound=str(bound), excess_bps=str(excess),
                    raw_excess_bps=str(raw_excess),
                    net_bps=str(net), target_net_bps=str(target_net), fee_bps=str(fee),
                    funding_cost_bps=str(carry), baseline_bps=str(baseline), min_hedgeable_qty=str(min_hedge),
                    min_reduce_qty=str(min_reduce), hedge_depth_usd=str(depth),
                    hedge_depth_mult=str(depth / (q * ref)), reservation=reservation)

    accepted = {}
    def edge_check(q, fills, limits):
        try:
            result = evaluate(q, fills, limits)
        except ValueError as error:
            if str(error) != 'too_thin':
                raise
            rejected(4, 'exit_too_thin')
            result = None
        if result is not None:
            accepted[q] = result
        return result is not None

    # 先按挂单价折汇上限限制最大合法数量，并把对冲腿折汇上限与 OI 预算候选量纳入 extra_q，确保 size_plan 必覆盖最大可对冲量。
    sizing_instruments = list(common)
    maker_spec = common[m].spec
    maker_eff_cap = min(maker_cap, oi_budget) if oi_budget is not None else maker_cap
    maker_cap_qty = floor_step(maker_eff_cap / (price * n_m), step)
    max_qty = maker_cap_qty if maker_spec.max_qty is None else min(dec(maker_spec.max_qty), maker_cap_qty)
    sizing_instruments[m] = replace(common[m], spec=replace(maker_spec, max_qty=str(max_qty)))
    extra_q = []
    if oi_budget is not None and price * n_m > 0:
        extra_q.append(floor_step(oi_budget / (price * n_m), step))
    hedge_cum = dec(0)
    emerg_bps = dec(max(REDUCTION_BPS))
    hedge_eff_cap = min(cap, oi_budget) if oi_budget is not None else cap
    ask1_top = dec(books[1].asks[0][0])
    for p_lvl, q_lvl in levels:
        hedge_cum += p_lvl * q_lvl
        extra_q.append(floor_step(hedge_cum / (depth_mult * ref), step))
        try:
            if h:
                h_est = _project_common_price(instruments[h], p_lvl * (1 - buffer / 10000), 'down')
            else:
                h_base = _project_common_price(instruments[h], p_lvl * (1 + buffer / 10000), 'up')
                h_est = max(_project_common_price(instruments[h], h_base * (1 + emerg_bps / 10000), 'up'),
                            _step_common_price(instruments[h], h_base, 'up'))
        except ValueError:
            continue
        buy_upper_est = h_est if m else price
        h_exec_est = max(h_est, ref_headroom) if h else h_est
        sell_upper_est = max(price if m else h_exec_est, ask1_top)
        pair_unit_usd = buy_upper_est * n_0 + sell_upper_est * n_1
        if pair_unit_usd > 0:
            extra_q.append(floor_step(available / pair_unit_usd, step))
        if h_est > 0 and (n_h > 1 or oi_budget is not None or h):
            extra_q.append(floor_step(cap / (h_exec_est * n_h), step))
            if oi_budget is not None:
                extra_q.append(floor_step(oi_budget / (h_exec_est * n_h), step))
    m_grid = common[m].price_grid() if getattr(common[m], 'price_grid_kind', None) else None
    for ex_p, _ in exit_levels:
        ex_price = price if m else dec(reduction_limit_price(ex_p, 'sell', common[m].tick, exit_bps, grid=m_grid))
        min_red = ceil_step(max(dec(maker_spec.min_qty), dec(maker_spec.min_notional) / ex_price), steps[m])
        extra_q.append(ceil_step(min_red, step))
    config = dict(values, order_usd_max=maker_cap)
    if fast and _diag is not None:
        _diag['maker_full'] = _diag.get('maker_full', 0) + 1
    plan = size_plan(sizing_instruments, books, interests, config, available, now,
                     hard_leg_usd=leg_cap, edge_check=edge_check,
                     depth_band_bps=max(dec(3), buffer), active_depth_legs=(h,),
                     extra_step_levels=(exit_levels,), extra_quantities=extra_q,
                     search_all_segments=True, passive_prices={m: price})
    # 首版估量器在所有阶梯都不合格时仍可能返回原计划，只接受回调已验证的数量。
    quote = accepted.get(dec(plan['quantity']))
    if quote:
        quote.update(sizing=plan, open_interests=deepcopy(interests))
    return quote


_ORIG_CANDIDATE = _candidate


def quote_maker(instruments, books, taker_fees, maker_fees, funding, turnovers,
                baseline_bps, values, available_usd, leg_cap_usd, open_interests, now, *, fx_band=None, _diag=None,
                _leg_diag=None) -> MakerQuote:
    """在同一份共同单位盘口上按目标净收益、对冲深度倍数依次选腿（隔离调用方 Decimal 精度）。"""
    with _maker_decimal_context():
        diag_kw = ({'_diag': _diag} if _diag is not None and _quote_maker_impl is _ORIG_QUOTE_MAKER_IMPL
                   and os.environ.get('CROSSEX_OPTW_P4A_FAST_PATH', '1') != '0' else {})
        if _leg_diag is not None and _quote_maker_impl is _ORIG_QUOTE_MAKER_IMPL and _candidate is _ORIG_CANDIDATE:
            diag_kw['_leg_diag'] = _leg_diag
        return _quote_maker_impl(
            instruments, books, taker_fees, maker_fees, funding, turnovers,
            baseline_bps, values, available_usd, leg_cap_usd, open_interests, now, fx_band=fx_band, **diag_kw,
        )


def _quote_maker_impl(instruments, books, taker_fees, maker_fees, funding, turnovers,
                      baseline_bps, values, available_usd, leg_cap_usd, open_interests, now, *, fx_band=None, _diag=None,
                      _leg_diag=None) -> MakerQuote:
    return _quote_maker_candidates_impl(
        instruments, books, taker_fees, maker_fees, funding, turnovers,
        baseline_bps, values, available_usd, leg_cap_usd, open_interests, now,
        fx_band=fx_band, _diag=_diag, _leg_diag=_leg_diag,
    )[0]


def quote_maker_candidates(instruments, books, taker_fees, maker_fees, funding, turnovers,
                           baseline_bps, values, available_usd, leg_cap_usd, open_interests, now, *,
                           fx_band=None, _diag=None, _leg_diag=None) -> tuple[MakerQuote, ...]:
    """按目标净收益、对冲深度倍数降序返回可逐腿复核的报价。"""
    with _maker_decimal_context():
        diag_kw = {}
        if _quote_maker_candidates_impl is _ORIG_QUOTE_MAKER_CANDIDATES_IMPL:
            if _diag is not None and os.environ.get('CROSSEX_OPTW_P4A_FAST_PATH', '1') != '0':
                diag_kw['_diag'] = _diag
            if _leg_diag is not None and _candidate is _ORIG_CANDIDATE:
                diag_kw['_leg_diag'] = _leg_diag
        return _quote_maker_candidates_impl(
            instruments, books, taker_fees, maker_fees, funding, turnovers,
            baseline_bps, values, available_usd, leg_cap_usd, open_interests, now, fx_band=fx_band, **diag_kw,
        )


def _quote_maker_candidates_impl(instruments, books, taker_fees, maker_fees, funding, turnovers,
                                 baseline_bps, values, available_usd, leg_cap_usd, open_interests, now, *,
                                 fx_band=None, _diag=None, _leg_diag=None) -> tuple[MakerQuote, ...]:
    if any(len(rows) != 2 for rows in (instruments, books, taker_fees, funding, turnovers, open_interests)):
        raise ValueError('two_legs_required')
    common = [i.common() for i in instruments]
    fees = list(map(dec, taker_fees))
    if common[0].base != common[1].base or instruments[0].market.exchange == instruments[1].market.exchange:
        raise ValueError('identity_mismatch')
    check_dex_open_switches(instruments, values, maker_open=True)
    verified_fx, pricing_bounds, notional_upper, fx_buf = _maker_fx_factors(instruments, fx_band, now, values)
    parsed_books = []
    for i, book, volume, rate, schedule in zip(instruments, books, turnovers, fees, funding):
        is_dex = i.market.exchange in UNBOUNDED_MAX_SIZE_VENUES
        validate_spec(i.spec, i.market, allow_usdc=is_dex, allow_unbounded_max_qty=is_dex)
        if i.market.market_type != 'future' or not 0 <= rate < dec('.02'):
            raise ValueError('fee_or_market_invalid')
        try:
            floor = volume_floor(i.market.exchange, values)
        except (KeyError, ValueError, TypeError, ArithmeticError):
            raise ValueError('volume_too_low') from None
        if isinstance(volume, bool) or not dec(volume).is_finite() or dec(volume) < floor:
            raise ValueError('volume_too_low')
        if not all(0 <= dec(now) - at <= dec(values.get('max_book_age_seconds', 1))
                   for at in (dec(book.received_at), book_time(book))):
            raise ValueError('stale_book')
        if (not schedule or not schedule.get('history_ok') or not 0 <= dec(now)-dec(schedule['captured_at']) <= 300
                or dec(schedule['next']) - dec(now) < open_buffer_seconds(schedule) or dec(schedule['interval']) <= 0):
            raise ValueError('funding_unknown_or_near')
        check_funding_blacklist_row(schedule)
        bids, asks = _levels(book.bids, bids=True), _levels(book.asks, bids=False)
        if bids[0][0] > asks[0][0]:
            raise ValueError('invalid_depth')
        parsed_books.append((bids, asks))
    check_open_tick_bps(instruments, books)
    quotes, gaps = [], []
    diag_kw = ({'_diag': _diag} if _diag is not None and _candidate is _ORIG_CANDIDATE
               and os.environ.get('CROSSEX_OPTW_P4A_FAST_PATH', '1') != '0' else {})
    tick_mode, tick_cost = inside_tick_config()
    dynamic = dynamic_hedge_config()
    if _candidate is not _ORIG_CANDIDATE:
        _leg_diag = None
    common_kwargs = dict(parsed_books=parsed_books, pricing_bounds=pricing_bounds,
                         notional_upper=notional_upper, fx_buf=fx_buf)
    if _candidate is _ORIG_CANDIDATE:
        common_kwargs['dynamic_config'] = dynamic
    soft_errors = ('size_too_small', 'too_thin', 'invalid_price')

    def try_inside(args, leg, inst, diagnostics=None):
        bids, asks = parsed_books[leg]
        bid, ask = bids[0][0], asks[0][0]
        try:
            base = _project_common_price(inst, ask if leg else bid, 'up' if leg else 'down')
            improved = _inside_tick_price(inst, leg, bid, ask, base, tick_cost)
            if improved is not None:
                return _candidate(*args, [], maker_price_override=improved, **common_kwargs,
                                  **({'_diag': diagnostics} if diagnostics is not None else {}))
        except ValueError as error:
            if str(error) not in soft_errors:
                raise
        return None

    for leg, inst in enumerate(instruments):
        if inst.market.key not in maker_fees:
            if _leg_diag is not None:
                _inc_bounded(_leg_diag, 'fee_missing')
            continue
        rate = dec(maker_fees[inst.market.key])
        leg_reject = [0, 'sizing_no_eval'] if _leg_diag is not None else None
        if leg_reject is not None:
            diag_kw['_leg_diag'] = leg_reject
        args = (leg, instruments, common, books, fees, max(dec(0), rate), funding,
                dec(baseline_bps), values, dec(available_usd), dec(leg_cap_usd), open_interests, now)
        quote = None
        if tick_mode == 'live':
            trial_diag = {} if '_diag' in diag_kw else None
            quote = try_inside(args, leg, inst, trial_diag)
            if quote:
                quote['inside_tick_applied'] = True
                if trial_diag:
                    for key, count in trial_diag.items():
                        _diag[key] = _diag.get(key, 0) + count
        try:
            if not quote:
                quote = _candidate(*args, gaps, **common_kwargs, **diag_kw)
        except ValueError as error:
            reason = str(error)
            if reason not in soft_errors:
                raise
            if _leg_diag is not None:
                _inc_bounded(_leg_diag, reason)
            continue
        if leg_reject is not None:
            _inc_bounded(_leg_diag, 'quoted' if quote else leg_reject[1])
        if quote:
            if tick_mode == 'shadow' and try_inside(args, leg, inst):
                quote['inside_tick_shadow_eligible'] = True
            quotes.append(quote)
    if not quotes:
        error = ValueError('review_rejected')
        error.top_gap_bps = min(gaps, default=Decimal('Infinity'))
        raise error
    quotes.sort(key=lambda q: (dec(q['target_net_bps']), dec(q['hedge_depth_mult'])), reverse=True)
    if verified_fx is not None:
        for quote in quotes:
            quote['fx_band'] = deepcopy(verified_fx)
    return tuple(quotes)


_ORIG_QUOTE_MAKER_IMPL = _quote_maker_impl
_ORIG_QUOTE_MAKER_CANDIDATES = quote_maker_candidates
_ORIG_QUOTE_MAKER_CANDIDATES_IMPL = _quote_maker_candidates_impl


def check_resting_hedge_book(pair_reservation, hedge_book, remaining_qty, now, max_book_age_seconds, *,
                             notional_upper_h=None, check_exec_cap=True) -> tuple[bool, str | None]:
    """同时验证本地收包、交易所时间、剩余量最深成交档与卖出对冲预留执行额上限。"""
    try:
        book = book_dict(hedge_book)
        if not all(0 <= dec(now) - t <= dec(max_book_age_seconds)
                   for t in (dec(book['received_at']), book_time(book))):
            raise ValueError
    except (AttributeError, KeyError, TypeError, ValueError):
        return False, 'maker_hedge_book_stale'
    try:
        h, limit = pair_reservation['hedge_leg'], dec(pair_reservation['hedge_limit_price'])
        if type(h) is not int or h not in (0, 1) or limit <= 0:
            raise ValueError
        levels = _levels(book['bids' if h else 'asks'], bids=bool(h))
        fill = walk(levels, quantity=remaining_qty)
        deepest = dec(fill['deepest'])
        qty = dec(remaining_qty)
        if dec(fill['qty']) != qty or (deepest < limit if h else deepest > limit):
            raise ValueError
        if check_exec_cap and h == 1 and 'hedge_exec_max_usd' in pair_reservation:
            nu = dec(1) if notional_upper_h is None else dec(notional_upper_h)
            with risk_decimal_context(rounding=ROUND_CEILING):
                exec_usd = max(dec(fill['notional']), qty * limit) * nu
                if exec_usd > dec(pair_reservation['hedge_exec_max_usd']):
                    raise ValueError
    except (IndexError, KeyError, TypeError, ValueError):
        return False, 'maker_adverse_book'
    return True, None


def diagnose_resting_hedge_adverse(pair_reservation, hedge_book, remaining_qty, *, notional_upper_h=None) -> str:
    """Bucket the deepest fill price relative to the resting hedge limit."""
    try:
        with _maker_decimal_context():
            book = book_dict(hedge_book)
            h, limit = pair_reservation['hedge_leg'], dec(pair_reservation['hedge_limit_price'])
            if type(h) is not int or h not in (0, 1) or limit <= 0:
                return 'book_invalid'
            levels = _levels(book['bids' if h else 'asks'], bids=bool(h))
            qty = dec(remaining_qty)
            try:
                fill = walk(levels, quantity=qty)
            except ValueError as error:
                return 'insufficient_qty' if str(error) == 'too_thin' else 'book_invalid'
            if dec(fill['qty']) != qty:
                return 'insufficient_qty'
            deepest = dec(fill['deepest'])
            breach_bps = ((limit - deepest) if h else (deepest - limit)) / limit * 10000
            if breach_bps <= 0 and h == 1 and 'hedge_exec_max_usd' in pair_reservation:
                nu = dec(1) if notional_upper_h is None else dec(notional_upper_h)
                with risk_decimal_context(rounding=ROUND_CEILING):
                    if max(dec(fill['notional']), qty * limit) * nu > dec(pair_reservation['hedge_exec_max_usd']):
                        return 'sell_exec_cap_exceeded'
            for ceiling, reason in ((0, 'within_limit'), (2, 'breach_le_2bps'), (4, 'breach_2_4bps'),
                                    (6, 'breach_4_6bps'), (10, 'breach_6_10bps')):
                if breach_bps <= ceiling:
                    return reason
            return 'breach_gt_10bps'
    except Exception:
        return 'book_invalid'



def require_reserved_book(reservation, book, quantity, now, age, *,
                          notional_upper_h=None, check_exec_cap=True):
    ok, reason = check_resting_hedge_book(
        reservation, book, quantity, now, age,
        notional_upper_h=notional_upper_h, check_exec_cap=check_exec_cap,
    )
    if not ok:
        raise ValueError(reason)


def _terminal_entries(store, pair, intent, reservation):
    """以权威终态数量锁定缺口，成交明细未归集时预扣冻结费率上界。"""
    db = getattr(store, 'db', None)
    unhooked_iter = db is not None and method_unhooked(store, 'iter_orders', _ORIG_STORE_ITER_ORDERS)
    rows = []
    for order in store.iter_orders(pair_id=pair['id'], exclude_states=('SHADOW', 'UNSENT')):
        if order['cid'] == intent['cid']:
            exact_order = order
            if unhooked_iter:
                raw_row = db.execute("SELECT value FROM orders WHERE cid=?", (intent['cid'],)).fetchone()
                if raw_row is None:
                    raise ValueError('reserved_hedge_cid_conflict')
                try:
                    exact_order = json.loads(raw_row[0], object_pairs_hook=strict_object, parse_float=str)
                except (TypeError, ValueError):
                    raise ValueError('reserved_hedge_cid_conflict') from None
            fields = ('pair_id', 'leg', 'instrument', 'side', 'position_side', 'quantity', 'price', 'role',
                      'reduce_only', 'time_in_force')
            raw_filled = exact_order.get('filled', 0)
            if (exact_order.get('state') != 'INTENT' or isinstance(raw_filled, bool) or raw_filled is None
                    or dec(raw_filled) != 0 or has_fill_evidence(exact_order)
                    or any((k in order) != (k in intent) or not strict_json_eq(order.get(k), intent.get(k))
                           for k in fields)):
                raise ValueError('reserved_hedge_cid_conflict')
            continue
        leg = order['leg']
        if (type(leg) is not int or leg not in (0, 1) or order.get('reduce_only') is not False
                or order['instrument'] != pair['instruments'][leg]
                or order['position_side'] != ('long', 'short')[leg] or order['side'] != ('buy', 'sell')[leg]
                or order['state'] not in ('REJECTED', 'TERMINAL')):
            raise ValueError('reserved_hedge_unconfirmed')
        qty = dec(order['filled'])
        if not 0 <= qty <= dec(order['quantity']):
            raise ValueError('reserved_hedge_unconfirmed')
        if qty:
            price = dec(order.get('vwap') or order.get('average_price'))
            if price <= 0:
                raise ValueError('program_entry_unverifiable')
            order = dict(order, vwap=str(price))
        if order.get('accounting_pending'):
            rate = dec(reservation['hedge_fee_rate' if leg == reservation['hedge_leg'] else 'maker_fee_rate'])
            if rate < 0:
                raise ValueError('invalid_open_fee')
            fee = qty * dec(order['vwap']) * rate if qty else dec(0)
            order = dict(order, fee=str(max(fee, dec(order.get('fee') or 0))), fills_detail=None)
        else:
            dec(order['fee'])
        rows.append(order)
    return rows


def _hedge_terms(store, pair, intent, snapshot, now, *, used_fx_coins=None, _pending_cache=None):
    validate_intent(intent)
    reservation = pair['maker_reservation']
    h = reservation['hedge_leg']
    if (type(h) is not int or h not in (0, 1) or reservation['maker_leg'] != 1-h
            or type(intent.get('leg')) is not int or intent['leg'] != h or intent.get('pair_id') != pair['id']
            or intent['instrument'] != pair['instruments'][h] or intent.get('role') != 'hedge_open'
            or intent['reduce_only'] is not False or intent['side'] != ('buy', 'sell')[h]
            or intent['position_side'] != ('long', 'short')[h]
            or intent.get('time_in_force', 'IOC') not in ('IOC', 'ioc')):
        raise ValueError('reserved_hedge_identity')
    instruments = [Instrument.load(i) for i in pair['instruments']]
    inst = instruments[h]
    qty, price = dec(intent['quantity']), dec(intent['price'])
    effective_limit = price / inst.multiplier
    price_ok = (inst.price_grid().accept(price) if getattr(inst, 'price_grid_kind', None)
                else floor_tick(price, inst.tick) == price)
    qty_in_max = inst.spec.max_qty is None or qty <= dec(inst.spec.max_qty)
    hedge_cap_native = dec(reservation.get('hedge_max_native_notional', reservation['hedge_max_usd']))
    if (not _hedge_price_allowed(reservation, effective_limit) or not price_ok
            or floor_step(qty, inst.spec.qty_step) != qty or qty < dec(inst.spec.min_qty) or not qty_in_max
            or not dec(inst.spec.min_notional) <= qty * price <= hedge_cap_native):
        raise ValueError('reserved_hedge_limit')
    existing = store.order(intent['cid'])
    if existing and (existing['pair_id'] != pair['id'] or existing['state'] != 'INTENT'):
        raise ValueError('reserved_hedge_cid_conflict')
    rows = _terminal_entries(store, pair, intent, reservation)
    maker = leg_inventory(rows, 1-h)
    hedged = leg_inventory(rows, h)['native_qty']
    gap = maker['native_qty'] * instruments[1-h].multiplier - hedged * inst.multiplier
    if qty * inst.multiplier > gap or qty + hedged > dec(reservation['reserved_leg_native_qty'][h]):
        raise ValueError('reserved_hedge_gap')
    entry = maker['avg_entry_native'] / instruments[1-h].multiplier
    rate = dec(reservation['hedge_fee_rate'])
    if not 0 <= rate < dec('.02'):
        raise ValueError('invalid_open_fee')
    # 盈利价差不增加停损空间，手续费使用冻结的卖盘估值上界或保护买价。
    fee = qty * max(price, dec(reservation['reserved_upper_price'][h])) * rate
    ord_fast = (
        send_latency_trim_enabled()
        and stage1_perf_fast_path_enabled()
        and orders_fast_guard_ok(store)
    )
    if ord_fast:
        others = [o for o in store.iter_orders_readonly(exclude_states=('SHADOW', 'UNSENT'))
                  if o['pair_id'] != pair['id']]
    else:
        others = [o for o in store.iter_orders(exclude_states=('SHADOW', 'UNSENT'))
                  if o['pair_id'] != pair['id']]
    pos_memo_ok = (
        ord_fast
        and journal_positions is ownership_module._ORIG_JOURNAL_POSITIONS
        and ownership_module.journal_positions is ownership_module._ORIG_JOURNAL_POSITIONS
        and _OrderView is _ORIG_ORDER_VIEW
        and route_symbol is _ORIG_ROUTE_SYMBOL
        and ownership_module.route_symbol is _ORIG_ROUTE_SYMBOL
        and external_module.digest is _ORIG_EXT_DIGEST
    )
    other_positions = None
    pos_key = None
    pos_store_db = None
    if pos_memo_ok:
        pos_store_db = getattr(store, 'db', None)
        ord_ver = store.orders_full_version()
        if ord_ver is not None:
            pos_key = (ord_ver, pair['id'], decimal_context_key())
            try:
                cached = _OTHER_POS_CACHE.get(store)
            except TypeError:
                cached = None
            if cached is not None and cached[0] == pos_key and cached[1] is pos_store_db:
                other_positions = dict(cached[2])
    if other_positions is None:
        other_positions = journal_positions(_OrderView(others))
        if pos_key is not None:
            if getattr(store, '_read_snapshot_depth', 0) == 0:
                _store_other_pos_cache(store, pos_store_db, pos_key, other_positions)
            elif _pending_cache is not None:
                _pending_cache.append(('pos', pos_store_db, pos_key, dict(other_positions)))
    if any(dec(snapshot['positions'].get(k, 0)) < q for k, q in other_positions.items()):
        raise ValueError('program_position_mismatch')
    marks = _pair_marks(rows, snapshot, other_positions)
    key, seen, mark, seen_pnl = marks[1-h]
    multiplier = instruments[1-h].multiplier
    locked = qty * inst.multiplier
    if gap > locked and mark is None:
        raise ValueError('program_position_mark_unknown')
    seen_gap = max(dec(0), seen * multiplier - hedged * inst.multiplier)
    fx = snapshot.get('external_fx', {})
    maker_coin = key_currency(key)
    hedge_coin = key_currency('|'.join((*route_symbol(intent['instrument']), intent['position_side'])))
    if used_fx_coins is not None:
        if maker_coin not in NATIVE_USD:
            used_fx_coins.add(maker_coin)
        if hedge_coin not in NATIVE_USD:
            used_fx_coins.add(hedge_coin)
    direction = 1 if h else -1
    if maker_coin == hedge_coin:
        spread = (effective_limit - entry) * direction
        mark_spread = (mark / multiplier - entry) * direction if mark is not None else dec(0)
        adverse = min(dec(0), mark_spread)
        # 已对冲数量优先分配快照已见量。缺口只补提尚未入账的浮亏和保护价更差的差额。
        loss = (gap - seen_gap) * adverse + locked * (min(adverse, spread) - adverse)
        if 0 < seen < maker['native_qty']:
            # 快照内成本改善时，后续分笔可能更差。未见缺口仍须覆盖它自己的浮亏。
            blended_pnl = (mark - maker['avg_entry_native']) * direction
            if seen_pnl > seen * blended_pnl:
                unseen = (maker['native_qty'] - seen) * multiplier
                unseen_mark = (maker['native_qty'] * blended_pnl - seen_pnl) / unseen
                price_drop = (effective_limit - mark / multiplier) * direction
                loss = min(loss, (gap - seen_gap) * min(dec(0), unseen_mark) + locked * min(dec(0), price_drop))
        worst = usd_value(loss, maker_coin, fx, now, upper=False)
    else:
        # 异币对先按币种对买入支出（取上界）与卖出收入（取下界）分别保守折汇，杜绝原币直接相减漏算汇差损失。
        entry_usd = usd_value(entry, maker_coin, fx, now, upper=(h == 1))
        hedge_usd = usd_value(effective_limit, hedge_coin, fx, now, upper=(h == 0))
        spread_usd = (hedge_usd - entry_usd) if h == 1 else (entry_usd - hedge_usd)
        mark_spread_native = (mark / multiplier - entry) * direction if mark is not None else dec(0)
        adverse_usd = usd_value(min(dec(0), mark_spread_native), maker_coin, fx, now, upper=False)
        worst = (gap - seen_gap) * adverse_usd + locked * (min(adverse_usd, spread_usd) - adverse_usd)
        if 0 < seen < maker['native_qty']:
            blended_pnl = (mark - maker['avg_entry_native']) * direction
            if seen_pnl > seen * blended_pnl:
                unseen = (maker['native_qty'] - seen) * multiplier
                unseen_mark_native = (maker['native_qty'] * blended_pnl - seen_pnl) / unseen
                unseen_mark_usd = usd_value(min(dec(0), unseen_mark_native), maker_coin, fx, now, upper=False)
                mark_usd = usd_value(mark / multiplier, maker_coin, fx, now, upper=(h == 1))
                price_drop_usd = (hedge_usd - mark_usd) if h == 1 else (mark_usd - hedge_usd)
                worst = min(worst, (gap - seen_gap) * unseen_mark_usd + locked * min(dec(0), price_drop_usd))
    worst += usd_value(-fee, hedge_coin, fx, now, upper=False)
    return rows, gap, worst, others, marks


def _filled_by(row, captured):
    """取快照前已确认的累计成交和逐笔成交下界，兼容只有末次观测的旧订单。"""
    details = row.get('fills_detail') or []
    known = sum((dec(d['qty']) for d in details if dec(d['ts_ms']) <= captured * 1000), dec(0))
    for at, qty in row.get('prior_fill_observations', []):
        if dec(at) <= captured:
            known = max(known, dec(qty))
    observed = row.get('fill_observed_at')
    if ((observed is not None and dec(observed) <= captured)
            or row.get('fill_ms') is not None and dec(row['fill_ms']) <= captured * 1000
            or observed is None and not details and row.get('fill_ms') is None):
        return dec(row['filled'])
    return known


def _pair_marks(rows, snapshot, other_positions):
    marks = {}
    for leg in (0, 1):
        entries = [o for o in rows if o['leg'] == leg and dec(o['filled'])]
        if not entries:
            continue
        inventory = leg_inventory(entries, leg)
        key = '|'.join((*route_symbol(entries[0]['instrument']), entries[0]['position_side']))
        remote = dec(snapshot['positions'].get(key, 0))
        seen = min(inventory['native_qty'], max(dec(0), remote - other_positions.get(key, dec(0))))
        if seen < sum(_filled_by(o, dec(snapshot['captured_at'])) for o in entries):
            raise ValueError('program_position_mismatch')
        mark = None
        if remote:
            mark = dec(snapshot['notionals'].get(key, 0)) / remote
            if mark <= 0:
                raise ValueError('program_position_mark_unknown')
        entry = inventory['avg_entry_native']
        if 0 < seen < inventory['native_qty']:
            if all(o.get('fills_detail') and not o.get('accounting_pending') for o in entries):
                before = leg_inventory(entries, leg, cutoff_ms=dec(snapshot['captured_at']) * 1000)
                if before['native_qty'] != seen:
                    raise ValueError('reserved_hedge_unverifiable')
                entry = before['avg_entry_native']
            else:
                # 无分笔时，只有同一挂单限价且均按限价成交，才能确定快照内的成本。
                if not all(o.get('time_in_force') == 'POC' and
                           dec(o.get('vwap') or o.get('average_price')) == dec(o['price']) == entry
                           for o in entries):
                    raise ValueError('reserved_hedge_unverifiable')
        pnl = seen * (mark - entry) * (1 if leg == 0 else -1) if seen else dec(0)
        marks[leg] = (key, seen, mark, pnl)
    return marks


class _OrderView:
    """为已有指纹和浮盈算法提供同一把锁下读取的订单切片。"""
    def __init__(self, orders):
        self.orders = orders

    def iter_orders(self, *, exclude_states):
        return (o for o in self.orders if o['state'] not in exclude_states)


_ORIG_ORDER_VIEW = _OrderView


def _check_anchor_funding(store, snapshot, anchor, orders, now, *, used_fx_coins=None):
    """刷新会推进归属观测版本；逐项核对已认证资费是否仍可沿用。"""
    raw_ownership = store.meta('program_funding_ownership', _MISSING)
    if raw_ownership is _MISSING:
        ownership = {}
        own_rev = 0
    elif not isinstance(raw_ownership, dict):
        raise ValueError('reserved_hedge_funding_unverifiable')
    else:
        ownership = raw_ownership
        own_rev = raw_ownership['revision'] if 'revision' in raw_ownership else (0 if not raw_ownership else None)
    anc_rev = anchor.get('funding_ownership_revision', 0)
    if type(own_rev) is not int or type(anc_rev) is not int:
        raise ValueError('reserved_hedge_funding_unverifiable')
    if 'activity' not in snapshot:
        if own_rev != anc_rev:
            raise ValueError('reserved_hedge_funding_unverifiable')
        return
    activity = funding_view(snapshot, program_contracts(store), orders)['activity']
    if activity['complete'] is not True:
        raise ValueError('reserved_hedge_funding_unverifiable')
    index = history_index(activity)
    previous = store.meta('program_verified_history', _MISSING)
    if previous is _MISSING:
        previous = {}
    elif not isinstance(previous, dict):
        raise ValueError('reserved_hedge_funding_unverifiable')
    total = daily = dec(0)
    for route in ('bitget', 'crossex'):
        name = route + '_book'
        if index[name] != previous.get(name, {}):
            raise ValueError('reserved_hedge_funding_unverifiable')
        for row in activity[name]:
            if route == 'bitget':
                value, at = dec(row['amount']) + dec(row['fee']), int(row['ts'])
            else:
                value, at = dec(row['change']), int(row['create_time'])
            value, _ = allocate_funding(ownership, route, row, at, value)
            if used_fx_coins is not None and row['coin'] not in NATIVE_USD:
                used_fx_coins.add(row['coin'])
            value = usd_value(value, row['coin'], snapshot.get('external_fx', {}), now, upper=False)
            total += value
            if day(at / 1000) == anchor['day']:
                daily += value
    offset = store.meta('program_funding_baseline', _MISSING)
    if offset is _MISSING:
        offset = {}
    elif not isinstance(offset, dict):
        raise ValueError('reserved_hedge_funding_unverifiable')
    total -= dec(offset.get('total', 0))
    if offset.get('day') == anchor['day']:
        daily -= dec(offset.get('daily', 0))
    if total != dec(anchor['program_funding_total']) or daily != dec(anchor['program_funding']):
        raise ValueError('reserved_hedge_funding_unverifiable')


def _active_pairs_min_next_funding(store, now):
    """统一校验全部活跃仓位恰有两条有效、有限且晚于 now 的资费结算时间，返回最早结算时刻。"""
    now_d = dec(now)
    min_next = None
    for active in store.iter_pairs(active=True):
        schedules = active.get('funding')
        if not isinstance(schedules, list) or len(schedules) != 2:
            raise ValueError('reserved_hedge_funding_unverifiable')
        for s in schedules:
            if not isinstance(s, dict):
                raise ValueError('reserved_hedge_funding_unverifiable')
            raw_next = s.get('next')
            if raw_next is None or isinstance(raw_next, bool):
                raise ValueError('reserved_hedge_funding_unverifiable')
            try:
                nxt = dec(raw_next)
            except (TypeError, ValueError, ArithmeticError):
                raise ValueError('reserved_hedge_funding_unverifiable') from None
            if not nxt.is_finite() or nxt <= now_d:
                raise ValueError('reserved_hedge_funding_unverifiable')
            if min_next is None or nxt < min_next:
                min_next = nxt
    return min_next


def _anchor_basis(store, snapshot, pair, rows, others, marks, now, *, used_fx_coins=None, _pending_cache=None):
    pending = store.meta('external_income', {})
    anchor = pair.get('certified_proof_anchor')
    if not isinstance(pending, dict) or not isinstance(anchor, dict):
        raise ValueError('reserved_hedge_anchor_invalid')
    version = snapshot.get('snapshot_version')
    pending_sv = pending.get('snapshot_version')
    anchor_sv = anchor.get('snapshot_version')
    store_eq_rev = store.meta('equity_baseline_revision', 0)
    store_attr_rev = store.meta('external_attribution_revision', 0)
    anc_eq_rev = anchor.get('equity_revision')
    anc_attr_rev = anchor.get('revision')
    anc_cap = anchor.get('captured_at')
    snap_cap = snapshot.get('captured_at')
    unchanged = (type(version) is int and type(anchor_sv) is int
                 and strict_json_eq(pending, anchor) and version == anchor_sv)
    if (not unchanged and (pending.get('reason') != 'external_refresh_pending' or pending.get('verified') is not False)
            or type(version) is not int or type(pending_sv) is not int or pending_sv != version
            or store.meta('account_snapshot_error')
            or anchor.get('verified') is not True or anchor.get('scope') != 'program'
            or not (anchor.get('funding_verified') is True and anchor.get('funding_daily_verified') is True)
            or anc_cap is None or isinstance(anc_cap, bool) or snap_cap is None or isinstance(snap_cap, bool)
            or anchor.get('day') != day(now) or anchor.get('day') != day(float(anc_cap))
            or not 0 <= dec(now) - dec(anc_cap) <= 15
            or not dec(anc_cap) <= dec(snap_cap)
            or type(anchor_sv) is not int or (not unchanged and anchor_sv >= version)
            or type(anc_eq_rev) is not int or type(store_eq_rev) is not int or anc_eq_rev != store_eq_rev
            or type(anc_attr_rev) is not int or type(store_attr_rev) is not int or anc_attr_rev != store_attr_rev):
        raise ValueError('reserved_hedge_anchor_invalid')

    # 锚点所用 FX 证据亦须在当前时点保持新鲜。
    require_fresh_fx(anchor.get('external_fx', {}), now)
    # 锚点是新父单预留前的完整证书。其他交易对出现成交或未决委托就不能沿用该证书。
    fp_memo_ok = (
        send_latency_trim_enabled()
        and stage1_perf_fast_path_enabled()
        and orders_fast_guard_ok(store)
        and method_unhooked(store, 'journal_fp_version', _ORIG_STORE_JOURNAL_FP_VERSION)
        and journal_fingerprint is program_risk_module._ORIG_JOURNAL_FINGERPRINT
        and program_risk_module.journal_fingerprint is program_risk_module._ORIG_JOURNAL_FINGERPRINT
        and external_module.digest is _ORIG_EXT_DIGEST
        and _OrderView is _ORIG_ORDER_VIEW
        and route_symbol is _ORIG_ROUTE_SYMBOL
    )
    others_fp = None
    fp_key = None
    fp_store_db = None
    if fp_memo_ok:
        fp_store_db = getattr(store, 'db', None)
        fp_ver = store.journal_fp_version()
        if fp_ver is not None:
            fp_key = (fp_ver, pair['id'])
            try:
                cached_fp = _OTHER_FP_CACHE.get(store)
            except TypeError:
                cached_fp = None
            if cached_fp is not None and cached_fp[0] == fp_key and cached_fp[1] is fp_store_db:
                others_fp = cached_fp[2]
    if others_fp is None:
        others_fp = journal_fingerprint(_OrderView(others))
        if fp_key is not None:
            if getattr(store, '_read_snapshot_depth', 0) == 0:
                _store_other_fp_cache(store, fp_store_db, fp_key, others_fp)
            elif _pending_cache is not None:
                _pending_cache.append(('fp', fp_store_db, fp_key, others_fp))
    if (others_fp != anchor['program_journal']
            or any(o['state'] not in ('TERMINAL', 'REJECTED') or o.get('accounting_pending') for o in others)
            or any(dec(o['created_at']) < dec(anchor['captured_at']) for o in rows)):
        raise ValueError('reserved_hedge_anchor_invalid')

    # 快照间若可能发生资费结算，必须等待完整账单证明。
    min_next_funding = _active_pairs_min_next_funding(store, now)
    orders = others + rows
    _check_anchor_funding(store, snapshot, anchor, orders, now, used_fx_coins=used_fx_coins)
    totals = program_floating(_OrderView(others), snapshot)
    def _conv_lower(key, val):
        coin = key_currency(key)
        if used_fx_coins is not None and coin not in NATIVE_USD:
            used_fx_coins.add(coin)
        return usd_value(val, coin, snapshot.get('external_fx', {}), now, upper=False)
    # 逐笔回放现金流（含 USDC 手续费）须按订单币种保守折汇，绝不把原生 USDC 费用直接并入 USD 损益。
    cash = sum(
        (_conv_lower('|'.join((*route_symbol(order['instrument']), order['position_side'])), min(dec(0), value))
         for order, _, value in replay_pair_cashflows(rows)),
        dec(0),
    )
    floating = sum((_conv_lower(key, value) for key, value in totals.items()), dec(0))
    pair_loss = sum((_conv_lower(key, min(dec(0), pnl)) for key, _, _, pnl in marks.values()), dec(0))
    delta = cash + min(dec(0), floating - dec(anchor['program_upnl'])) + pair_loss
    floating += sum((_conv_lower(key, pnl) for key, _, _, pnl in marks.values()), dec(0))
    return anchor, delta, dict(pair_cash_lower=str(cash), program_upnl=str(floating), anchor_delta=str(delta)), min_next_funding


def _verify_reserved_hedge_in_snapshot(store, limits, snapshot, pair, hedge_intent, now, *,
                                       stop_active=False, debts=None, used_fx_coins=None, _pending_cache=None):
    """在调用方已持有的 store.lock 与只读 MVCC 快照内完成预留对冲的全部只读风控核验（零写库）。"""
    meta = getattr(store, 'cached_meta', store.meta)
    if stop_active or meta('state') in ('HALTING', 'HALTED') or meta('flatten_requested'):
        raise ValueError('reserved_hedge_stopped')
    try:
        current = store.get_pair(pair['id'])
        if (not current or current['state'] in ('CLOSED', 'SKIPPED', 'SHADOW')
                or current.get('entry_mode') != 'maker_taker' or current.get('maker_phase') != 'HEDGE_PENDING'):
            raise ValueError('reserved_hedge_inactive')
        version = snapshot.get('snapshot_version')
        if (type(version) is not int or version != meta('account_snapshot_version')
                or meta('account_snapshot_error') or not 0 <= dec(now) - dec(snapshot['captured_at']) <= 10):
            raise ValueError('account_snapshot_stale')
        margins = snapshot['margins']
        if len(margins) != 2 or any(m is None or dec(m) < 3 for m in margins):
            raise ValueError('margin_open_limit')
        if (limits.liabilities(snapshot) if debts is None else debts)['blocking']:
            raise ValueError('account_liability')
        if (meta('position_mismatch') or 'position_mismatch' in meta('stop_locks', {})
                or meta('stop_reason') == 'position_mismatch'):
            raise ValueError('position_mismatch')
        if any(o['pair_id'] != current['id'] for o in store.iter_orders(states=('UNKNOWN',))):
            raise ValueError('unknown_order')
        cur_funding = current.get('funding')
        if (not isinstance(cur_funding, list) or len(cur_funding) != 2
                or any(not isinstance(row, dict) or row.get('history_ok') is not True for row in cur_funding)):
            raise ValueError('reserved_hedge_funding_unverifiable')
        rows, gap, worst, others, marks = _hedge_terms(
            store, current, hedge_intent, snapshot, now,
            used_fx_coins=used_fx_coins, _pending_cache=_pending_cache)
        min_next_funding = None
        try:
            proof = require_program_proof(store, snapshot, now)
        except ValueError as error:
            if str(error) != 'external_income_unverifiable':
                raise
            proof, delta, evidence, min_next_funding = _anchor_basis(
                store, snapshot, current, rows, others, marks, now,
                used_fx_coins=used_fx_coins, _pending_cache=_pending_cache)
            path = 'anchor'
        else:
            path, delta, evidence = 'current', dec(0), {}
            # 当前证明路径共用活跃仓位资费时间严格校验，绝不跳过缺失/空/过期 next。
            min_next_funding = _active_pairs_min_next_funding(store, now)
            # 当前证书已包含浮盈，对本次锁定的数量撤回有利标记估值。
            leg = current['maker_reservation']['maker_leg']
            key, seen, _, pnl = marks[leg]
            if pnl > 0:
                locked = dec(hedge_intent['quantity']) * Instrument.load(hedge_intent['instrument']).multiplier
                share = min(dec(1), locked / (seen * Instrument.load(current['instruments'][leg]).multiplier))
                coin = key_currency(key)
                if used_fx_coins is not None and coin not in NATIVE_USD:
                    used_fx_coins.add(coin)
                delta = -usd_value(pnl * share, coin, snapshot.get('external_fx', {}), now, upper=False)
        daily = dec(proof['program_daily']) + delta + worst
        total = dec(proof['program_total']) + delta + worst
        settings = risk_settings(store)
        if daily <= -dec(settings['daily_loss_stop_usd']) or total <= -dec(settings['total_loss_stop_usd']):
            raise ValueError('runtime_loss_limit')
        if total <= -min(limits.drop, dec('150'), dec(settings['max_equity_drop_usd'])):
            raise ValueError('account_equity_halt')
        permit = dict(evidence, cid=hedge_intent['cid'], pair_id=current['id'], path=path, snapshot_version=version,
                      quantity=str(hedge_intent['quantity']), price=str(hedge_intent['price']),
                      proof_snapshot_version=proof['snapshot_version'], unhedged_gap=str(gap),
                      hedge_pnl_lower=str(worst), worst_daily=str(daily), worst_total=str(total))
        return permit, path, proof, min_next_funding
    except (KeyError, TypeError, IndexError, ArithmeticError) as error:
        raise ValueError('reserved_hedge_unverifiable') from error


def _recheck_reserved_hedge_ttl(check_result, snapshot, now_after, *, pair_funding=None, funding_ttl=None):
    """在所有账本读取结束后按统一时钟 now_after 复核快照、双路径证明/锚点 FX、活跃仓位资费及本对开仓避让窗口。"""
    _, path, proof, min_next_funding = check_result
    if not 0 <= dec(now_after) - dec(snapshot['captured_at']) <= 10:
        raise ValueError('account_snapshot_stale')
    if path == 'current':
        if proof.get('day') != day(now_after) or not 0 <= now_after - proof.get('captured_at', 0) <= 10:
            raise ValueError('external_income_unverifiable')
    else:
        if (proof.get('day') != day(now_after)
                or not 0 <= dec(now_after) - dec(proof['captured_at']) <= 15):
            raise ValueError('reserved_hedge_anchor_invalid')
    require_fresh_fx(proof.get('external_fx', {}), now_after)
    if min_next_funding is not None and dec(now_after) >= min_next_funding:
        raise ValueError('reserved_hedge_funding_unverifiable')
    if pair_funding is not None:
        if not isinstance(pair_funding, list) or len(pair_funding) != 2:
            raise ValueError('open_gate_changed')
        now_d = dec(now_after)
        for row in pair_funding:
            if (not isinstance(row, dict) or row.get('history_ok') is not True
                    or row.get('captured_at') is None or isinstance(row.get('captured_at'), bool)
                    or row.get('next') is None or isinstance(row.get('next'), bool)):
                raise ValueError('open_gate_changed')
            try:
                cap_at = dec(row['captured_at'])
                nxt = dec(row['next'])
            except (TypeError, ValueError, ArithmeticError):
                raise ValueError('open_gate_changed') from None
            if not cap_at.is_finite() or not nxt.is_finite():
                raise ValueError('open_gate_changed')
            age = now_d - cap_at
            age_ok = (0 <= age < dec(funding_ttl)) if funding_ttl is not None else (0 <= age <= 300)
            if not age_ok or nxt - now_d < open_buffer_seconds(row):
                raise ValueError('open_gate_changed')


def authorize_reserved_hedge(store, limits, snapshot, pair, hedge_intent, now, *, stop_active=False) -> Permit:
    """核准当前快照中指定父单、指定委托号的一次对冲，不重签全局证书。"""
    with store.lock:
        if stop_active or store.meta('state') in ('HALTING', 'HALTED') or store.meta('flatten_requested'):
            raise ValueError('reserved_hedge_stopped')
        try:
            current = store.get_pair(pair['id'])
            if (not current or current['state'] in ('CLOSED', 'SKIPPED', 'SHADOW')
                    or current.get('entry_mode') != 'maker_taker' or current.get('maker_phase') != 'HEDGE_PENDING'):
                raise ValueError('reserved_hedge_inactive')
            version = snapshot.get('snapshot_version')
            if (type(version) is not int or version != store.meta('account_snapshot_version')
                    or store.meta('account_snapshot_error') or not 0 <= dec(now) - dec(snapshot['captured_at']) <= 10):
                raise ValueError('account_snapshot_stale')
            from . import limits as limits_module
            if (send_latency_trim_enabled()
                    and method_unhooked(limits, 'check_equity', limits_module._ORIG_CHECK_EQUITY)):
                equity_breached = limits.check_equity(snapshot, persist_unchanged=False)
            else:
                equity_breached = limits.check_equity(snapshot)
            if equity_breached:
                raise ValueError('account_equity_halt')
            margins = snapshot['margins']
            if any(m is not None and dec(m) < 2 for m in margins):
                store.set_meta('flatten_requested', True)
            if len(margins) != 2 or any(m is None or dec(m) < 3 for m in margins):
                raise ValueError('margin_open_limit')
            snap_ctx = store.read_snapshot() if hasattr(store, 'read_snapshot') else nullcontext()
            use_pending = (
                send_latency_trim_enabled()
                and _verify_reserved_hedge_in_snapshot is _ORIG_VERIFY_RESERVED_HEDGE_IN_SNAPSHOT
            )
            if (use_pending
                    and stage1_perf_fast_path_enabled()
                    and orders_fast_guard_ok(store)
                    and getattr(store, '_read_snapshot_depth', 0) == 0):
                # 进入只读快照前同步一次 HWM/temp_schema_version（避免 StopLocks 建临时表后快照内失缓）。
                store.orders_full_version()
            pending_cache = [] if use_pending else None
            with risk_decimal_context(rounding=ROUND_CEILING), snap_ctx:
                if use_pending:
                    permit, _, _, _ = _verify_reserved_hedge_in_snapshot(
                        store, limits, snapshot, current, hedge_intent, now,
                        stop_active=stop_active, _pending_cache=pending_cache)
                else:
                    permit, _, _, _ = _verify_reserved_hedge_in_snapshot(
                        store, limits, snapshot, current, hedge_intent, now, stop_active=stop_active)
            if pending_cache:
                for kind, p_db, p_key, p_val in pending_cache:
                    if kind == 'pos':
                        _store_other_pos_cache(store, p_db, p_key, p_val)
                    else:
                        _store_other_fp_cache(store, p_db, p_key, p_val)
            return permit
        except (KeyError, TypeError, IndexError, ArithmeticError) as error:
            raise ValueError('reserved_hedge_unverifiable') from error


_ORIG_QUOTE_MAKER = quote_maker
_ORIG_CHECK_OPEN_TICK_BPS = check_open_tick_bps
_ORIG_MAX_OPEN_TICK_BPS = max_open_tick_bps
_ORIG_AUTHORIZE_RESERVED_HEDGE = authorize_reserved_hedge
_ORIG_VERIFY_RESERVED_HEDGE_IN_SNAPSHOT = _verify_reserved_hedge_in_snapshot
