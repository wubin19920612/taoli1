"""Pure Decimal execution policy. All sizes are base units, all rates fractions."""
from dataclasses import dataclass, asdict, replace
from enum import Enum
from decimal import ROUND_CEILING, ROUND_FLOOR, ROUND_HALF_EVEN
import os
from tools.fill_sim.core import Book, Market, Spec, common_step, opening, dec, walk
from ._parse import (
    check_funding_blacklist_row,
    ioc_adaptive_pad_enabled,
    ioc_pad_max_leg_bps,
    ioc_pad_share,
    risk_decimal_context,
    validate_pair_books_sides,
)
from .baseline import supported_base
from .external_fx import NATIVE_USD
from .inventory import leg_inventory
from .native_price_grid import FixedTickGrid, HyperliquidPriceGrid
from .quote_pricing import (DEFAULT_FX_DRIFT_BUFFER_BPS, entry_fx_buffer_bps,
                            entry_gross_bps, quote_usdt_bounds,
                            realized_exit_pnl_lower_bound_usdt,
                            require_trading_fx)
from .settlement_policy import exit_buffer_seconds, open_buffer_seconds
from .settings import checked_volume_floor


TARGET_LEVERAGE = '3'
MIN_OPENING_LEVERAGE = dec('1')


def _crossex_leverage_target(default_leverage):
    try:
        cap = dec(default_leverage)
    except ValueError:
        return TARGET_LEVERAGE
    if MIN_OPENING_LEVERAGE <= cap < dec(TARGET_LEVERAGE) and cap == cap.to_integral_value():
        return str(int(cap))
    return TARGET_LEVERAGE


class BinanceCategory(str, Enum):
    """分类值兼容旧调用，标记非空白名单子类提供的供体证据。"""
    VERIFIED_CRYPTO = 'crypto'
    __str__ = str.__str__


@dataclass
class Instrument:
    market: Market
    spec: Spec
    symbol: str
    tick: str
    category: str = 'unconfirmed'
    canonical_base: str = None
    quantity_multiplier: str = '1'
    mapping_id: str = None
    rule_type: str = None
    default_leverage: str | None = None
    sz_decimals: int | None = None
    price_grid_kind: str | None = None

    @property
    def base(self):
        return self.canonical_base or self.spec.base

    @property
    def multiplier(self):
        value = dec(self.quantity_multiplier)
        if value <= 0:
            raise ValueError('mapping_multiplier_invalid')
        return value

    def price_grid(self):
        if self.price_grid_kind == 'hyperliquid':
            return HyperliquidPriceGrid(self.sz_decimals, self.tick)
        return FixedTickGrid(self.tick)

    def common(self):
        m = self.multiplier
        common_max = None if self.spec.max_qty is None else str(dec(self.spec.max_qty)*m)
        return replace(self, spec=replace(self.spec, base=self.base, qty_step=str(dec(self.spec.qty_step)*m),
                       min_qty=str(dec(self.spec.min_qty)*m), max_qty=common_max),
                       tick=str(dec(self.tick)/m), quantity_multiplier='1')

    def common_book(self, book):
        if book is None:
            return None
        with risk_decimal_context(rounding=ROUND_CEILING):
            m = self.multiplier
            if m == 1:
                return Book(*[[[str(dec(p)), str(dec(q))] for p, q in levels]
                              for levels in (book.bids, book.asks)], book.received_at, book.exchange_at)
            return Book(*[[[str(dec(p)/m), str(dec(q)*m)] for p, q in levels]
                          for levels in (book.bids, book.asks)], book.received_at, book.exchange_at)

    def dump(self):
        row = asdict(self)
        if self.category is BinanceCategory.VERIFIED_CRYPTO:
            row['category'] = 'crypto'
            row['binance_subtypes_verified'] = True
        if self.default_leverage is None:
            del row['default_leverage']  # Preserve legacy fingerprints when the rule does not lower the target.
        if self.sz_decimals is None:
            del row['sz_decimals']
        if self.price_grid_kind is None:
            del row['price_grid_kind']
        return row

    @classmethod
    def load(cls, row):
        category = row.get('category', 'unconfirmed')
        if category == 'crypto' and row.get('binance_subtypes_verified') is True:
            category = BinanceCategory.VERIFIED_CRYPTO
        return cls(Market(**row['market']),Spec(**row['spec']),row['symbol'],row['tick'],
                   category=category, default_leverage=row.get('default_leverage'),
                   sz_decimals=row.get('sz_decimals'), price_grid_kind=row.get('price_grid_kind'),
                   **{k:row[k] for k in ('canonical_base','quantity_multiplier','mapping_id','rule_type') if k in row})

    @property
    def trading_blocked(self):
        return self.market.exchange=='okx' and self.rule_type not in (None,'','normal')


UNBOUNDED_MAX_SIZE_VENUES = frozenset(('hyperliquid', 'lighter'))
ALLOWED_QUOTES_BY_VENUE = {
    'hyperliquid': frozenset(('USDC',)),
    'lighter': frozenset(('USDC',)),
}


def validate_spec(spec, market, *, allow_usdc=False, allow_unbounded_max_qty=False):
    """在不改动 tools/fill_sim/core.py 的前提下校验执行规格（支持 USDC 与 HL/Lighter 合法 null max_qty）。"""
    for x in (spec.contract_size, spec.qty_step, spec.price_multiplier):
        if isinstance(x, bool) or dec(x) <= 0:
            raise ValueError('invalid_spec')
    if spec.max_qty is None:
        if not (allow_unbounded_max_qty and market.exchange in UNBOUNDED_MAX_SIZE_VENUES):
            raise ValueError('invalid_spec')
    elif isinstance(spec.max_qty, bool) or dec(spec.max_qty) <= 0:
        raise ValueError('invalid_spec')
    if min(dec(spec.min_qty), dec(spec.min_notional)) < 0:
        raise ValueError('unsupported_spec')
    allowed_quotes = ALLOWED_QUOTES_BY_VENUE.get(market.exchange, frozenset(('USDT',)))
    if not allow_usdc and spec.quote != 'USDT':
        raise ValueError('unsupported_spec')
    if spec.quote not in allowed_quotes:
        raise ValueError('unsupported_spec')
    if market.exchange in UNBOUNDED_MAX_SIZE_VENUES:
        if (':' in market.raw_symbol or ':' in spec.base
                or not supported_base(spec.base) or market.raw_symbol != spec.base):
            raise ValueError('unsupported_market')
    if dec(market.price_multiplier) != dec(spec.price_multiplier):
        raise ValueError('spec_mismatch')
    if (market.contract_size_multiplier is not None
            and dec(market.contract_size_multiplier) != dec(spec.contract_size)):
        raise ValueError('spec_mismatch')


def mapped_instrument(market, spec, native_tick, rules, *, sz_decimals=None):
    is_usdc_dex = market.exchange in UNBOUNDED_MAX_SIZE_VENUES
    validate_spec(spec, market, allow_usdc=is_usdc_dex, allow_unbounded_max_qty=is_usdc_dex)
    if market.market_type != 'future' or dec(spec.price_multiplier) != 1:
        raise ValueError('unsupported_market')
    if market.exchange == 'bitget':
        return Instrument(market,spec,market.raw_symbol,str(native_tick))
    symbol = f"{market.exchange.upper()}_FUTURE_{spec.base}_{spec.quote}"
    matches = [r for r in rules if r['symbol']==symbol]
    if len(matches)!=1:
        raise ValueError('mapping_missing_or_ambiguous')
    r = matches[0]
    # 显式检查 tag：HL/Lighter 必须严格为 ""（阻断 None 或 HIP-3 子 DEX），普通所保持原 falsy 约束。
    bad_tag = (r.get('tag') != '') if is_usdc_dex else bool(r.get('tag'))
    if (r['state']!='live' or r['business_type']!='FUTURE' or r['exchange_type']!=market.exchange.upper()
            or str(r.get('delist_time'))!='0' or bad_tag or r.get('support_cross')!='true'):
        raise ValueError('mapping_not_live')
    # CrossEx v1.0.8: base quantity uniformly; deprecated contract_size is NOT applied.
    for key in ('lot_size','min_size','tick_size'):
        if key not in r or r[key] is None or isinstance(r[key], bool) or dec(r[key]) <= 0:
            raise ValueError('invalid_crossex_rule')
    # 严格区分 max_limit_size：字段缺失必拒；HL/Lighter 显式 None 保留无原生上限语义；有值必为正数。
    if 'max_limit_size' not in r:
        raise ValueError('invalid_crossex_rule')
    raw_max_limit = r['max_limit_size']
    if raw_max_limit is None:
        if not is_usdc_dex:
            raise ValueError('invalid_crossex_rule')
        rule_max_qty = None
    elif isinstance(raw_max_limit, bool) or dec(raw_max_limit) <= 0:
        raise ValueError('invalid_crossex_rule')
    else:
        rule_max_qty = dec(raw_max_limit)
    native_max_qty = None if spec.max_qty is None else dec(spec.max_qty)
    if native_max_qty is None and rule_max_qty is None:
        final_max_qty = None
    elif native_max_qty is None:
        final_max_qty = str(rule_max_qty)
    elif rule_max_qty is None:
        final_max_qty = str(native_max_qty)
    else:
        final_max_qty = str(min(native_max_qty, rule_max_qty))
    spec = replace(spec,qty_step=str(common_step(spec.qty_step,r['lot_size'])),
                   min_qty=str(max(dec(spec.min_qty),dec(r['min_size']))),
                   min_notional=str(max(dec(spec.min_notional),dec(r['min_notional'] or 0))),
                   max_qty=final_max_qty)
    target = _crossex_leverage_target(r.get('default_leverage'))
    grid_kind = None
    if market.exchange == 'hyperliquid':
        if type(sz_decimals) is not int or not 0 <= sz_decimals <= 6:
            raise ValueError('invalid_sz_decimals')
        grid_kind = 'hyperliquid'
        tick_str = str(dec(r['tick_size']))
    else:
        tick_str = str(common_step(native_tick, r['tick_size']))
    return Instrument(market,spec,symbol,tick_str,
                      default_leverage=None if target == TARGET_LEVERAGE else target,
                      sz_decimals=sz_decimals if grid_kind else None,
                      price_grid_kind=grid_kind)


def limit_price(deepest, side, tick, bps=3, *, grid=None, min_price=None, max_price=None):
    if side not in ('buy', 'sell'):
        raise ValueError('invalid_side')
    value = dec(deepest)*(1+dec(bps)/10000*(1 if side=='buy' else -1))
    if value <= 0:
        raise ValueError('invalid_price')
    if grid is not None:
        direction = 'up' if side == 'buy' else 'down'
        price = grid.project_bounded(value, direction, min_price=min_price, max_price=max_price)
        return grid.format_price(price)
    tick = dec(tick)
    if tick <= 0:
        raise ValueError('invalid_tick')
    # Round outward so the specified worst level remains executable.
    price = (value/tick).to_integral_value(rounding=ROUND_CEILING if side=='buy' else ROUND_FLOOR)*tick
    if price <= 0:
        raise ValueError('invalid_price')
    if min_price is not None and price < dec(min_price):
        raise ValueError('invalid_price')
    if max_price is not None and price > dec(max_price):
        raise ValueError('invalid_price')
    return format(price,'f')


def reduction_limit_price(deepest, side, tick, bps, *, grid=None, min_price=None, max_price=None):
    try:
        return limit_price(deepest, side, tick, bps, grid=grid, min_price=min_price, max_price=max_price)
    except ValueError as error:
        if (str(error) == 'invalid_price' and side == 'sell' and dec(deepest) >= dec(tick) > 0
                and 0 <= dec(bps) < 10000 and min_price is None):
            if grid is not None:
                return grid.format_price(grid.project(tick, 'up'))
            return tick
        raise


def funding_cost_bps(funding, *, leg_notionals=None, pricing_bounds=None):
    if len(funding)!=2:
        raise ValueError('funding_unknown_or_near')
    hourly=[]
    for row in funding:
        if (not isinstance(row, dict) or row.get('rate') is None or isinstance(row.get('rate'), bool)
                or row.get('interval') is None or isinstance(row.get('interval'), bool)):
            raise ValueError('funding_unknown_or_near')
        rate,interval=dec(row['rate']),dec(row['interval'])
        if not rate.is_finite() or not interval.is_finite() or interval<=0:
            raise ValueError('funding_unknown_or_near')
        hourly.append(rate*3600/interval)
    if leg_notionals is not None and len(leg_notionals) == 2 and dec(leg_notionals[0]) > 0:
        n0, n1 = dec(leg_notionals[0]), dec(leg_notionals[1])
        (l_0, h_0), (l_1, h_1) = (
            pricing_bounds if pricing_bounds is not None else ((dec(1), dec(1)), (dec(1), dec(1)))
        )
        # 按两腿币种、名义额与保守 FX 边界分别计算应付(+)与应收(-)，再对净成本取下限零。
        pay_0 = hourly[0] * n0 * (h_0 if hourly[0] >= 0 else l_0)
        pay_1 = -hourly[1] * n1 * (h_1 if hourly[1] <= 0 else l_1)
        return max(dec(0), pay_0 + pay_1) * 2 * 10000 / (n0 * l_0)
    # Positive funding: long pays, short receives. Clamp AFTER combining legs;
    # expected income never rescues an otherwise insufficient excess spread.
    return max(dec(0),hourly[0]-hourly[1])*2*10000


def discrete_funding_cost_bps(funding, now, *, stress_seconds=600, leg_notionals=None, pricing_bounds=None):
    """将压力窗口内两腿应付的结算费用折算为买腿开仓名义额的基点数。"""
    try:
        if len(funding) != 2:
            raise ValueError
        schedules = []
        for s in funding:
            if (not isinstance(s, dict)
                    or any(s.get(k) is None or isinstance(s.get(k), bool) for k in ('rate', 'interval', 'next'))):
                raise ValueError
            r, iv, nx = dec(s['rate']), dec(s['interval']), dec(s['next'])
            if not (r.is_finite() and iv.is_finite() and nx.is_finite()) or iv <= 0:
                raise ValueError
            schedules.append((r, iv, nx))
    except (KeyError, TypeError, ValueError, ArithmeticError):
        raise ValueError('funding_unknown_or_near') from None
    now = dec(now)
    exit_at = min(now + 7200, min(dec(s['next']) - exit_buffer_seconds(s) for s in funding))
    horizon = exit_at + dec(stress_seconds)
    cost = dec(0)
    if horizon <= now:
        return cost
    if pricing_bounds is not None and leg_notionals and dec(leg_notionals[0]) > 0:
        (l_0, h_0), (_, h_1) = pricing_bounds
        denom = dec(leg_notionals[0]) * l_0
        buy_weight = (dec(leg_notionals[0]) * h_0) / denom
        sell_weight = (dec(leg_notionals[1]) * h_1) / denom
    else:
        buy_weight = dec(1)
        sell_weight = (dec(leg_notionals[1]) / dec(leg_notionals[0])
                       if leg_notionals and dec(leg_notionals[0]) > 0 else dec(1))
    for (rate, interval, first), sign, weight in zip(schedules, (1, -1), (buy_weight, sell_weight)):
        if first <= now:
            first += ((now - first) // interval + 1) * interval
        if first <= horizon:
            # 左开右闭，直接计算场次，避免按间隔逐次循环。
            count = (horizon - first) // interval + 1
            cost += count * 10000 * weight * max(dec(0), sign * rate)
    return cost


def _review_funding_cost(funding, now, stress, fills, *, pricing_bounds=None):
    if stress is None or int(stress) < 0:
        if pricing_bounds is not None and fills:
            return funding_cost_bps(funding, leg_notionals=(fills[0]['notional'], fills[1]['notional']),
                                    pricing_bounds=pricing_bounds)
        return funding_cost_bps(funding)
    return discrete_funding_cost_bps(funding, now, stress_seconds=int(stress),
                                     leg_notionals=(fills[0]['notional'], fills[1]['notional']),
                                     pricing_bounds=pricing_bounds)


def _convergence_fraction(value):
    frac = dec(value)
    if not dec('0.5') <= frac <= dec('0.9'):
        raise ValueError('invalid_convergence_fraction')
    return frac


def _book_timestamps_fresh(book, now, max_age):
    """在高安全精度下校验盘口时间戳（拒绝 None/bool/非有限值/损坏结构），防低 prec 舍入或非 ValueError 逃逸。"""
    if now is None or isinstance(now, bool):
        return False
    is_dict = isinstance(book, dict)
    if not is_dict and not (hasattr(book, 'received_at') and hasattr(book, 'exchange_at')):
        return False
    rec = book.get('received_at') if is_dict else book.received_at
    ex_at = book.get('exchange_at') if is_dict else book.exchange_at
    if rec is None or isinstance(rec, bool) or isinstance(ex_at, bool):
        return False
    try:
        d_now = dec(now)
        d_rec = dec(rec)
        if not (d_now.is_finite() and d_rec.is_finite()):
            return False
        if not (0 <= d_now - d_rec <= dec(max_age)):
            return False
        if ex_at is not None:
            d_ex = dec(ex_at)
            if not d_ex.is_finite() or not (dec(-5) <= d_now - d_ex <= dec(max_age)):
                return False
    except (TypeError, ValueError, ArithmeticError):
        return False
    return True


def _checked_limit_guard_mode(mode):
    normalized = mode.strip().lower() if isinstance(mode, str) else ''
    if normalized not in ('off', 'shadow', 'live'):
        raise ValueError('invalid_taker_limit_guard_mode')
    return normalized


def taker_limit_guard_mode() -> str:
    return _checked_limit_guard_mode(os.getenv('CROSSEX_OPTW2_TAKER_LIMIT_GUARD_MODE', 'shadow'))


def _adaptive_grid_bounds(deepest, side, bps=3, max_slippage_bps=50):
    d = dec(deepest)
    cap_bps = max(dec(bps), dec(max_slippage_bps))
    if side == 'buy':
        return dict(min_price=d, max_price=d * (1 + cap_bps / 10000))
    return dict(min_price=max(dec('1e-18'), d * (1 - cap_bps / 10000)), max_price=d)


def adaptive_taker_limits(
    instruments, fills, quantity, *,
    baseline, frac, fee_bps, funding, now, funding_stress_seconds,
    fx_band, fx_buf, cross_bounds, usdt_uppers, sell_walk_hi,
    net, target_net, min_excess_bps, min_target_net_bps,
    min_limit_target_net_bps,
    max_leg_usd=None, max_total_usd=None,
    pad_share=None, max_leg_bps=None,
):
    """纯 Decimal 计算主线①a INTENT 阶段双腿自适应保护限价垫及 λ 阶梯投影。

    输入均为 review() 共同单位量（无倍率换算）。返回 (prices, [b0_eff, b1_eff])。
    """
    with risk_decimal_context(rounding=ROUND_HALF_EVEN):
        share = ioc_pad_share() if pad_share is None else max(dec(0), min(dec('0.5'), dec(pad_share)))
        lmax = ioc_pad_max_leg_bps() if max_leg_bps is None else max(dec(3), min(dec(25), dec(max_leg_bps)))
        bq, sq = instruments[0].spec.quote, instruments[1].spec.quote
        d0, d1 = fills[0]['deepest'], fills[1]['deepest']
        e_surplus = max(
            dec(0),
            min(net - dec(min_excess_bps), (target_net - dec(min_target_net_bps)) / frac),
        )
        excess_deep = entry_gross_bps(bq, sq, d0, d1, fx_band=fx_band, now=now) - baseline
        fc_deep = _review_funding_cost(
            funding, now, funding_stress_seconds,
            [dict(notional=str(quantity * dec(d0))), dict(notional=str(quantity * dec(d1)))],
            pricing_bounds=cross_bounds,
        )
        floor = dec(min_limit_target_net_bps) + dec(2)
        s_guard = max(dec(0), (excess_deep * frac - fee_bps - fc_deep - fx_buf - floor) / frac)
        total_pad = min(dec(2) * lmax, max(dec(6), min(dec(6) + share * e_surplus, s_guard)))
        b_target = total_pad / dec(2)

        eff_leg_cap = dec(150)
        if max_leg_usd is not None and not isinstance(max_leg_usd, bool):
            d_leg = dec(max_leg_usd)
            if d_leg.is_finite() and d_leg > 0:
                eff_leg_cap = min(eff_leg_cap, d_leg)
        eff_total_cap = None
        if max_total_usd is not None and not isinstance(max_total_usd, bool):
            d_tot = dec(max_total_usd)
            if d_tot.is_finite() and d_tot >= 0:
                eff_total_cap = d_tot

        lambdas = (dec('1'), dec('0.5'), dec('0.25'), dec('0')) if b_target > dec(3) else (dec('0'),)
        for lam in lambdas:
            if lam == 0:
                with risk_decimal_context(rounding=ROUND_CEILING):
                    base_prices = [
                        limit_price(
                            f['deepest'], side, i.tick,
                            grid=i.price_grid() if getattr(i, 'price_grid_kind', None) else None,
                        )
                        for f, side, i in zip(fills, ('buy', 'sell'), instruments)
                    ]
                return base_prices, [dec(3), dec(3)]

            b_eff = dec(3) + lam * (b_target - dec(3))
            with risk_decimal_context(rounding=ROUND_CEILING):
                try:
                    cand_prices = []
                    for f, side, inst in zip(fills, ('buy', 'sell'), instruments):
                        grid = inst.price_grid() if getattr(inst, 'price_grid_kind', None) else None
                        bounds = _adaptive_grid_bounds(f['deepest'], side, bps=b_eff) if grid is not None else {}
                        cand_prices.append(
                            limit_price(f['deepest'], side, inst.tick, bps=b_eff, grid=grid, **bounds)
                        )
                except (ValueError, ArithmeticError):
                    continue
                if any(inst.spec.max_qty is not None and quantity > dec(inst.spec.max_qty) for inst in instruments):
                    continue
                buy_usd = quantity * dec(cand_prices[0]) * usdt_uppers[0]
                sell_notional_lim = quantity * dec(cand_prices[1])
                sell_usd_lim = sell_notional_lim * usdt_uppers[1]
                sell_exec_usd = max(dec(sell_walk_hi['notional']), sell_notional_lim) * usdt_uppers[1]
                if buy_usd > eff_leg_cap or sell_usd_lim > eff_leg_cap or sell_exec_usd > eff_leg_cap:
                    continue
                if eff_total_cap is not None and buy_usd + sell_exec_usd > eff_total_cap:
                    continue
                if any(quantity < dec(inst.spec.min_qty) or quantity * dec(p) < dec(inst.spec.min_notional)
                       for inst, p in zip(instruments, cand_prices)):
                    continue
            gross_lim = entry_gross_bps(bq, sq, cand_prices[0], cand_prices[1], fx_band=fx_band, now=now)
            excess_lim = gross_lim - baseline
            lim_fills = [dict(notional=str(quantity * dec(p))) for p in cand_prices]
            fc_lim = _review_funding_cost(
                funding, now, funding_stress_seconds, lim_fills, pricing_bounds=cross_bounds,
            )
            target_net_lim = excess_lim * frac - fee_bps - fc_lim - fx_buf
            if target_net_lim > floor:
                return cand_prices, [b_eff, b_eff]
        # 理论不可达（λ=0 必返回）；兜底退回基线 3bps
        with risk_decimal_context(rounding=ROUND_CEILING):
            base_prices = [
                limit_price(
                    f['deepest'], side, i.tick,
                    grid=i.price_grid() if getattr(i, 'price_grid_kind', None) else None,
                )
                for f, side, i in zip(fills, ('buy', 'sell'), instruments)
            ]
        return base_prices, [dec(3), dec(3)]


def review(instruments, books, fees, funding, turnovers, now, *, baseline_bps=None,
           quantity=None, min_turnover=1000000, min_excess_bps=15, min_target_net_bps=5,
           convergence_fraction='0.5', funding_stress_seconds=None,
           fx_band=None, fx_drift_buffer_bps=DEFAULT_FX_DRIFT_BUFFER_BPS,
           limit_guard_mode=None, min_limit_target_net_bps=0,
           max_leg_usd=None, max_total_usd=None):
    mode = taker_limit_guard_mode() if limit_guard_mode is None else _checked_limit_guard_mode(limit_guard_mode)
    if len(instruments)!=2 or len(books)!=2 or len(funding)!=2 or len(fees)!=2:
        raise ValueError('two_legs_required')
    if instruments[0].spec.base!=instruments[1].spec.base or instruments[0].market.exchange==instruments[1].market.exchange:
        raise ValueError('identity_mismatch')
    if len(turnovers) != 2:
        raise ValueError('volume_too_low')
    if isinstance(min_turnover, (tuple, list)):
        if len(min_turnover) != 2:
            raise ValueError('volume_too_low')
        try:
            floors = tuple(checked_volume_floor(x) for x in min_turnover)
        except ValueError:
            raise ValueError('volume_too_low') from None
    else:
        try:
            floor = checked_volume_floor(min_turnover)
        except ValueError:
            raise ValueError('volume_too_low') from None
        floors = (floor, floor)
    try:
        if any(isinstance(v, bool) or not dec(v).is_finite() or dec(v) < floor
               for v, floor in zip(turnovers, floors)):
            raise ValueError('volume_too_low')
    except (ValueError, TypeError, ArithmeticError):
        raise ValueError('volume_too_low') from None
    if baseline_bps is None:
        raise ValueError('baseline_warming')
    with risk_decimal_context(rounding=ROUND_HALF_EVEN):
        baseline=dec(baseline_bps)
        frac = _convergence_fraction(convergence_fraction)
        for i,b,f,s in zip(instruments,books,fees,funding):
            is_dex = i.market.exchange in UNBOUNDED_MAX_SIZE_VENUES
            validate_spec(i.spec, i.market, allow_usdc=is_dex, allow_unbounded_max_qty=is_dex)
            if i.market.market_type!='future' or f is None or isinstance(f, bool) or not 0<=dec(f)<dec('.02'):
                raise ValueError('fee_or_market_invalid')
            if not _book_timestamps_fresh(b, now, 3):
                raise ValueError('stale_book')
            if (not s or not s.get('history_ok')
                    or s.get('captured_at') is None or isinstance(s.get('captured_at'), bool)
                    or s.get('next') is None or isinstance(s.get('next'), bool)
                    or not 0<=dec(now)-dec(s['captured_at'])<=300
                    or dec(s['next'])-dec(now)<open_buffer_seconds(s)):
                raise ValueError('funding_unknown_or_near')
            check_funding_blacklist_row(s)
        validate_pair_books_sides(books, require_both_sides=False)
        # Minimums apply to the final rounded LIMIT, not the preliminary VWAP.
        specs=[replace(i.spec,min_qty='0',min_notional='0') for i in instruments]
        fee_bps = 2 * sum(map(dec, fees)) * 10000
        if quantity is None:
            # 复用开仓估量和逐档成交；净利门槛在取得两腿实际名义额后统一判断。
            result=opening(*books,*specs,100,*fees)
            if result['status'] not in ('opened', 'thin', 'gone'):
                raise ValueError('review_rejected')
            fills = [result['buy'], result['sell']]
        else:
            result=dict(status='opened',fee_a=fees[0],fee_b=fees[1])
            fills=[walk(books[0].asks,quantity=quantity),walk(books[1].bids,quantity=quantity)]
        bq, sq = instruments[0].spec.quote, instruments[1].spec.quote
        gross = entry_gross_bps(bq, sq, fills[0]['vwap'], fills[1]['vwap'], fx_band=fx_band, now=now)
        cross_bounds = (
            (quote_usdt_bounds(bq, fx_band, now=now), quote_usdt_bounds(sq, fx_band, now=now))
            if bq != sq else None
        )
        funding_cost = _review_funding_cost(funding, now, funding_stress_seconds, fills, pricing_bounds=cross_bounds)
        fx_buf = entry_fx_buffer_bps(bq, sq, fx_drift_buffer_bps)
        excess = gross - baseline
        net = excess - fee_bps - funding_cost - fx_buf
        target_net = excess * frac - fee_bps - funding_cost - fx_buf
        rejected = net < dec(min_excess_bps) or target_net < dec(min_target_net_bps)
        if quantity is None:
            if rejected:
                raise ValueError('review_rejected')
            quantity = result['quantity']
        quantity = dec(quantity)
        taker_pads = None
        adaptive_on = ioc_adaptive_pad_enabled()
        with risk_decimal_context(rounding=ROUND_CEILING):
            if not adaptive_on:
                prices=[limit_price(f['deepest'],side,i.tick,
                                    grid=i.price_grid() if getattr(i,'price_grid_kind',None) else None)
                        for f,side,i in zip(fills,('buy','sell'),instruments)]
            # 异币腿按含 FX 不确定度缓冲的保守 USD 上界核算单腿 150 USD 硬上限（与 send_review / HardLimits 一致）；min_notional 按原生币种核验。
            usdt_uppers = []
            for i in instruments:
                q = i.spec.quote
                if q in NATIVE_USD:
                    usdt_uppers.append(dec(1))
                else:
                    vfx = require_trading_fx(fx_band, now, coin=q)
                    usdt_uppers.append(max(dec(vfx['ask_max']), dec(vfx['upper'])))
            sell_walk_hi = walk(books[1].bids, quantity=quantity)
            if adaptive_on:
                prices, taker_pads = adaptive_taker_limits(
                    instruments, fills, quantity,
                    baseline=baseline, frac=frac, fee_bps=fee_bps,
                    funding=funding, now=now, funding_stress_seconds=funding_stress_seconds,
                    fx_band=fx_band, fx_buf=fx_buf, cross_bounds=cross_bounds,
                    usdt_uppers=usdt_uppers, sell_walk_hi=sell_walk_hi,
                    net=net, target_net=target_net,
                    min_excess_bps=min_excess_bps, min_target_net_bps=min_target_net_bps,
                    min_limit_target_net_bps=min_limit_target_net_bps,
                    max_leg_usd=max_leg_usd, max_total_usd=max_total_usd,
                )
            sell_exec_usd = max(dec(sell_walk_hi['notional']), quantity * dec(prices[1])) * usdt_uppers[1]
            if (any((i.spec.max_qty is not None and quantity>dec(i.spec.max_qty)) or quantity*dec(p)*u>150
                    for i,p,u in zip(instruments,prices,usdt_uppers))
                    or sell_exec_usd > 150):
                raise ValueError('final_size_above_max')
            if any(quantity<dec(i.spec.min_qty) or quantity*dec(p)<dec(i.spec.min_notional)
                   for i,p in zip(instruments,prices)):
                raise ValueError('size_too_small')
        gross_limit = entry_gross_bps(bq, sq, prices[0], prices[1], fx_band=fx_band, now=now)
        excess_limit = gross_limit - baseline
        limit_fills = [dict(notional=str(quantity * dec(price))) for price in prices]
        funding_cost_limit = _review_funding_cost(funding, now, funding_stress_seconds, limit_fills,
                                                  pricing_bounds=cross_bounds)
        target_net_limit = excess_limit * frac - fee_bps - funding_cost_limit - fx_buf
        limit_guard_breached = mode != 'off' and target_net_limit <= dec(min_limit_target_net_bps)
        if rejected or (mode == 'live' and limit_guard_breached):
            error = ValueError('review_rejected')
            if mode == 'live' and limit_guard_breached:
                error.limit_guard_rejected = True
            raise error
        result['limit_target_net_bps'] = str(target_net_limit)
        if mode == 'shadow' and limit_guard_breached:
            result['limit_guard_shadow_reject'] = True
        result.update(status='opened',quantity=str(quantity),buy=fills[0],sell=fills[1],gross_bps=float(gross),net_bps=float(net),
                      target_net_bps=str(target_net), target_spread_bps=str(baseline + excess * (1-frac)),
                      convergence_fraction=str(frac),
                      baseline_bps=str(baseline),excess_bps=str(excess),funding_cost_bps=str(funding_cost),limits=prices)
        if taker_pads is not None:
            result['taker_pad_bps'] = [str(taker_pads[0]), str(taker_pads[1])]
        if fx_buf > 0:
            result['fx_drift_buffer_bps'] = str(fx_buf)
        if fx_band is not None and instruments[0].spec.quote != instruments[1].spec.quote:
            result['fx_band'] = dict(fx_band)
        return result


def _check_common_send_inputs(pair, orders, fees, now, fx_band, funding_ttl):
    if len(orders)!=2 or len(fees)!=2:
        raise ValueError('opening_pair_missing')
    books=pair.get('last_books')
    if not isinstance(books, (list, tuple)) or len(books) != 2:
        raise ValueError('send_book_stale')
    for b in books:
        if not _book_timestamps_fresh(b, now, 2):
            raise ValueError('send_book_stale')
    if any(f is None or isinstance(f, bool) or not 0<=dec(f)<dec('.02') for f in fees):
        raise ValueError('send_fees_missing')
    validate_pair_books_sides(books, require_both_sides=False)
    insts = [Instrument.load(i) for i in pair['instruments']]
    multipliers=[i.multiplier for i in insts]
    quantities=[dec(o['quantity'])*m for o,m in zip(orders,multipliers)]
    fills=[walk(books[0]['asks'],quantity=quantities[0]),walk(books[1]['bids'],quantity=quantities[1])]
    if quantities[0]!=quantities[1]:
        raise ValueError('opening_quantity_mismatch')
    funding=pair['funding']
    def _funding_fresh(s):
        age = dec(now) - dec(s['captured_at'])
        return (0 <= age < dec(funding_ttl)) if funding_ttl is not None else (0 <= age <= 300)
    if any(not isinstance(s, dict) or s.get('history_ok') is not True
           or s.get('captured_at') is None or isinstance(s.get('captured_at'), bool)
           or s.get('next') is None or isinstance(s.get('next'), bool)
           or not _funding_fresh(s)
           or dec(s['next'])-dec(now)<open_buffer_seconds(s) for s in funding):
        raise ValueError('send_funding_stale')
    bq, sq = insts[0].spec.quote, insts[1].spec.quote
    gross = entry_gross_bps(bq, sq, fills[0]['vwap'], fills[1]['vwap'], fx_band=fx_band, now=now)
    cross_bounds = (
        (quote_usdt_bounds(bq, fx_band, now=now), quote_usdt_bounds(sq, fx_band, now=now))
        if bq != sq else None
    )
    return books, dict(insts=insts, multipliers=multipliers, quantities=quantities, fills=fills,
                       funding=funding, bq=bq, sq=sq, gross=gross, cross_bounds=cross_bounds)


def _send_config(pair, bq, sq):
    values = pair.get('config_at_open', {}).get('values', {})
    fx_buf = entry_fx_buffer_bps(bq, sq, values.get('fx_drift_buffer_bps', DEFAULT_FX_DRIFT_BUFFER_BPS))
    return values, fx_buf


def _send_funding_cost(ctx, now, values):
    return _review_funding_cost(ctx['funding'], now, values.get('funding_stress_seconds', -1),
                                ctx['fills'], pricing_bounds=ctx['cross_bounds'])


def _check_send_leg_notional_cap(books, orders, ctx, values, now, fx_band, max_leg_usd):
    insts = ctx['insts']
    bq, sq = ctx['bq'], ctx['sq']
    # 卖出腿在高安全精度上下文内独立重算盘口买档可执行名义额，杜绝调用方低 prec（如 prec=3）截断绕过 150 USD / CROSSEX_MAX_LEG_USD。
    with risk_decimal_context(rounding=ROUND_CEILING):
        raw_cap = values.get('order_usd_max', 150)
        leg_cap = min(dec(150), dec(150 if raw_cap is None else raw_cap))
        if max_leg_usd is not None:
            leg_cap = min(leg_cap, dec(max_leg_usd))
        else:
            env_leg = os.environ.get('CROSSEX_MAX_LEG_USD')
            if env_leg is not None and str(env_leg).strip() != '':
                leg_cap = min(leg_cap, dec(env_leg))
        def _cap_upper(coin):
            if coin in NATIVE_USD:
                return dec(1)
            vfx = require_trading_fx(fx_band, now, coin=coin)
            return max(dec(vfx['ask_max']), dec(vfx['upper']))
        bu, su = _cap_upper(bq), _cap_upper(sq)
        q1_hi = dec(orders[1]['quantity']) * dec(insts[1].quantity_multiplier)
        sell_walk_hi = walk(books[1]['bids'], quantity=q1_hi)
        if dec(sell_walk_hi['qty']) != q1_hi:
            raise ValueError('send_size_changed')
        buy_usd = (dec(orders[0]['quantity']) * dec(orders[0]['price'])) * bu
        sell_usd = max(dec(sell_walk_hi['notional']), dec(orders[1]['quantity']) * dec(orders[1]['price'])) * su
        if buy_usd > leg_cap or sell_usd > leg_cap:
            raise ValueError('leg_notional_limit')
        return leg_cap


def validate_common_send_safety(pair, orders, fees, now, *, fx_band=None, funding_ttl=None, max_leg_usd=None):
    """Validate executable size, costs and caps independently of the entry strategy."""
    with risk_decimal_context(rounding=ROUND_HALF_EVEN):
        books, ctx = _check_common_send_inputs(pair, orders, fees, now, fx_band, funding_ttl)
        values, fx_buf = _send_config(pair, ctx['bq'], ctx['sq'])
        ctx.update(values=values, fx_buf=fx_buf, cost=_send_funding_cost(ctx, now, values),
                   fee_bps=2 * sum(map(dec, fees)) * 10000)
        ctx['leg_cap'] = _check_send_leg_notional_cap(books, orders, ctx, values, now, fx_band, max_leg_usd)
        return ctx


def evaluate_auto_send_review(pair, orders, fees, now, *, fx_band=None, funding_ttl=None, max_leg_usd=None):
    """Interleave strategy checks with common safety checks in legacy rejection order."""
    with risk_decimal_context(rounding=ROUND_HALF_EVEN):
        books, ctx = _check_common_send_inputs(pair, orders, fees, now, fx_band, funding_ttl)
        fills, multipliers, quantities = ctx['fills'], ctx['multipliers'], ctx['quantities']
        bq, sq, gross = ctx['bq'], ctx['sq'], ctx['gross']
        funding, cross_bounds = ctx['funding'], ctx['cross_bounds']
        excess=gross-dec(pair['baseline_at_open'])
        values, fx_buf = _send_config(pair, bq, sq)
        frac = _convergence_fraction(values.get('convergence_fraction', pair.get('fill', {}).get('convergence_fraction', '0.5')))
        cost = _send_funding_cost(ctx, now, values)
        minimum = dec(values.get('min_excess_bps', 15))
        min_target = dec(values.get('min_target_net_bps', 5))
        fee_bps = 2 * sum(map(dec, fees)) * 10000
        net = excess - fee_bps - cost - fx_buf
        target_net = excess * frac - fee_bps - cost - fx_buf
        if (net < minimum or target_net < min_target
                or dec(fills[0]['deepest']) > dec(orders[0]['price'])/multipliers[0]
                or dec(fills[1]['deepest']) < dec(orders[1]['price'])/multipliers[1]):
            raise ValueError('send_spread_or_limit_changed')
        if taker_limit_guard_mode() == 'live':
            limit_pxs = [dec(orders[0]['price']) / multipliers[0], dec(orders[1]['price']) / multipliers[1]]
            gross_limit = entry_gross_bps(bq, sq, limit_pxs[0], limit_pxs[1], fx_band=fx_band, now=now)
            excess_limit = gross_limit - dec(pair['baseline_at_open'])
            limit_fills = [dict(notional=str(quantities[n] * limit_pxs[n])) for n in (0, 1)]
            cost_limit = _review_funding_cost(funding, now, values.get('funding_stress_seconds', -1),
                                              limit_fills, pricing_bounds=cross_bounds)
            if excess_limit * frac - fee_bps - cost_limit - fx_buf <= 0:
                raise ValueError('send_spread_or_limit_changed')
        _check_send_leg_notional_cap(books, orders, ctx, values, now, fx_band, max_leg_usd)
        return dict(buy=fills[0],sell=fills[1],gross_bps=float(gross),net_bps=float(net),
                    excess_bps=str(excess),funding_cost_bps=str(cost),target_net_bps=str(target_net),
                    target_spread_bps=str(dec(pair['baseline_at_open']) + excess * (1 - frac)))


def send_review(pair, orders, fees, now, *, fx_band=None, funding_ttl=None, max_leg_usd=None):
    """Manual orders require the dedicated guard planned for P2."""
    if pair.get('origin') == 'manual':
        raise ValueError('manual_guard_required')
    return evaluate_auto_send_review(pair, orders, fees, now, fx_band=fx_band,
                                     funding_ttl=funding_ttl, max_leg_usd=max_leg_usd)


def _opening_cost(orders, leg, quantity, fill, side, fee_key, rate):
    if orders is None:
        value = quantity * dec(fill[side]['vwap'])
        opening_rate = dec(fill.get(fee_key, rate))
        if opening_rate < 0:
            raise ValueError('invalid_open_fee')
        return value, value * opening_rate

    rows = []
    multiplier = None
    estimated_fee = dec(0)
    for order in orders:
        if order['leg'] != leg:
            continue
        qty = dec(order['filled'])
        if not qty:
            continue
        unit = dec(order.get('instrument', {}).get('quantity_multiplier', '1'))
        if unit <= 0 or multiplier is not None and multiplier != unit:
            raise ValueError('invalid_close_inputs')
        multiplier = unit
        price = order.get('vwap') or order.get('average_price')
        if price is None:
            price = dec(fill[side]['vwap']) * unit
        row = dict(order, vwap=price, created_at=order.get('created_at', 0))
        if row.get('fee') is None or row.get('accounting_pending'):
            opening_rate = dec(fill.get(fee_key, rate))
            if opening_rate < 0:
                raise ValueError('invalid_open_fee')
            estimated_fee += qty * dec(price) * opening_rate - dec(row.get('fee') or 0)
        rows.append(row)
    if not rows:
        raise ValueError('invalid_open_orders')
    inventory = leg_inventory(rows, leg)
    filled = inventory['native_qty'] * multiplier
    if filled < quantity:
        raise ValueError('invalid_open_quantity')
    value = quantity * (inventory['avg_entry_native'] / multiplier)
    fee = (inventory['unamortized_open_fee'] + estimated_fee) * quantity / filled
    return value, fee


def close_net_bps(pair, books, fees, quantity, now=None, accrued_funding_usd=dec(0), *,
                  funding_settled_ok=False, fx_band=None, accrued_funding_by_currency=None):
    """按多头开仓名义额计算净收益。盘口、数量及传入的资金费现金流均对应本次平仓。

    可用 open_orders 传入两腿原生成交订单；按平仓占比分摊实际开仓手续费。
    对含 USDC 腿的交易对，逐币汇总原生 PnL 后按 (L=min bid, H=max ask) 计算 USDT 保守下界，
    杜绝仅因汇差漂移造成的假收敛平仓。
    """
    quantity = dec(quantity)
    if len(books) != 2 or len(fees) != 2 or quantity <= 0:
        raise ValueError('invalid_close_inputs')
    if accrued_funding_usd is None and accrued_funding_by_currency is None:
        raise ValueError('close_funding_unknown')
    if (accrued_funding_by_currency is not None and accrued_funding_usd is not None
            and dec(accrued_funding_usd) != 0):
        raise ValueError('close_funding_conflict')
    if now is not None and not funding_settled_ok:
        for s in pair.get('funding') or ():
            if s and not s.get('spot') and (s.get('next') is None or dec(now) >= dec(s['next'])):
                raise ValueError('close_funding_unsettled')
    fill = pair.get('fill', {})
    orders = pair.get('open_orders')
    if orders is not None:
        orders = tuple(orders)
        if {o['leg'] for o in orders} != {0, 1} or any(o.get('reduce_only') for o in orders):
            raise ValueError('invalid_open_orders')
    raw_insts = pair.get('instruments') or ()
    quotes = [
        (inst.get('spec', {}).get('quote', 'USDT') if isinstance(inst, dict) else inst.spec.quote)
        for inst in raw_insts
    ] if len(raw_insts) == 2 else ['USDT', 'USDT']
    if quotes == ['USDT', 'USDT'] and accrued_funding_by_currency is None:
        funding = dec(accrued_funding_usd)
        pnl = funding
        for leg, (side, levels_key, fee_key) in enumerate((('buy', 'bids', 'fee_a'), ('sell', 'asks', 'fee_b'))):
            book = books[leg]
            levels = book[levels_key] if isinstance(book, dict) else getattr(book, levels_key)
            close_value = dec(walk(levels, quantity=quantity)['notional'])
            rate = dec(fees[leg])
            if rate < 0 or close_value <= 0:
                raise ValueError('invalid_close_inputs')
            open_value, open_fee = _opening_cost(orders, leg, quantity, fill, side, fee_key, rate)
            if open_value <= 0:
                raise ValueError('invalid_entry_price')
            if leg == 0:
                long_notional = open_value
                pnl += close_value - open_value
            else:
                pnl += open_value - close_value
            pnl -= open_fee + close_value * rate
        return pnl * 10000 / long_notional

    # 含 USDC 腿路径：逐币汇总原生开/平仓价差、手续费与资金费，再折算 USDT 保守下界。
    leg_walks = []
    open_vals = []
    open_fees = []
    for leg, (side, levels_key, fee_key) in enumerate((('buy', 'bids', 'fee_a'), ('sell', 'asks', 'fee_b'))):
        book = books[leg]
        levels = book[levels_key] if isinstance(book, dict) else getattr(book, levels_key)
        walked = walk(levels, quantity=quantity)
        rate = dec(fees[leg])
        if rate < 0 or dec(walked['notional']) <= 0:
            raise ValueError('invalid_close_inputs')
        open_value, open_fee = _opening_cost(orders, leg, quantity, fill, side, fee_key, rate)
        if open_value <= 0:
            raise ValueError('invalid_entry_price')
        leg_walks.append(walked)
        open_vals.append(open_value)
        open_fees.append(open_fee)
    funding_map = (dict(accrued_funding_by_currency) if accrued_funding_by_currency is not None
                   else ({'USDT': dec(accrued_funding_usd)} if dec(accrued_funding_usd) else {}))
    details = realized_exit_pnl_lower_bound_usdt(
        quantity=quantity,
        buy_quote=quotes[0],
        sell_quote=quotes[1],
        open_buy_price=open_vals[0] / quantity,
        open_sell_price=open_vals[1] / quantity,
        exit_bid_vwap=dec(leg_walks[0]['notional']) / quantity,
        exit_ask_vwap=dec(leg_walks[1]['notional']) / quantity,
        buy_fee_native=open_fees[0],
        sell_fee_native=open_fees[1],
        buy_exit_fee_rate=fees[0],
        sell_exit_fee_rate=fees[1],
        funding_by_currency=funding_map,
        fx_band=fx_band,
        now=now,
    )
    return dec(details['net_bps_lower'])


def exit_reason(*, age, spread, entry_spread, pnl, notional, next_funding, stale_age,
                baseline_at_open=None, excess_at_open=None, convergence_fraction=None,
                converged_pnl_ok=True, funding_exit_due=None, exit_profile='auto'):
    if exit_profile not in ('auto', 'manual_v1'):
        raise ValueError('invalid_exit_profile')
    if stale_age>=60:
        return 'stale_exit'
    if exit_profile == 'auto' and age>=7200:
        return 'max_age'
    if funding_exit_due is not None and type(funding_exit_due) is not bool:
        raise ValueError('invalid_funding_exit_due')
    if (next_funding<300 if funding_exit_due is None else funding_exit_due):
        return 'funding_exit'
    if dec(pnl)<=-dec(notional)*dec('.01'):
        return 'loss_limit'
    if dec(spread)>=dec(entry_spread)+50:
        return 'adverse_spread'
    if exit_profile == 'manual_v1':
        return None
    if baseline_at_open is not None and excess_at_open is not None:
        frac = dec('0.5') if convergence_fraction is None else dec(convergence_fraction)
        target = dec(baseline_at_open) + dec(excess_at_open) * (1-frac)
    else:
        target = dec(entry_spread)/2
    if dec(spread)<=target and converged_pnl_ok:
        return 'converged'
    return None


def risk_decision(*, daily, total, margins, single_failures, rejected, attempted, reconciled,
                  daily_limit=20, total_limit=100):
    if dec(total)<=-min(dec(total_limit),dec(100)):
        return 'HALTED'
    if any(v is not None and dec(v)<2 for v in margins):
        return 'FLATTEN'
    if (dec(daily)<=-min(dec(daily_limit),dec(20)) or not reconciled or single_failures>=3
            or any(v is None or dec(v)<3 for v in margins) or len(margins)!=2
            or (attempted and dec(rejected)/dec(attempted)>dec('.3'))):
        return 'STOP'
    return 'RUN'
