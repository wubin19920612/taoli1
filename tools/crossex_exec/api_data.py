"""Allowlisted projections of execution facts; no engine, adapters or writer Store."""
from collections import defaultdict
from contextlib import contextmanager
from datetime import datetime, timezone
import json
import math
from pathlib import Path
import sqlite3
import time
import threading

from tools.fill_sim.core import Market, dec, walk
from ._parse import decimal_context_key, safe_json_float, strict_object
from .limits import DEFAULT_VAR, MAX_LEG_USD, MAX_TOTAL_USD, MAX_EQUITY_DROP_USD
from .admission import SKIP_REASONS
from .storage import (
    _EXCLUDED_STATE_INDEXES,
    _EXPECTED_AUX_SCHEMA_TRIGGERS,
    _EXPECTED_ORDERS_TRIGGER_SQL,
    _EXPECTED_PAIRS_TRIGGER_SQL,
    _normalize_trigger_sql,
)
from .quote_pricing import native_cashflow_lower_usdt, require_trading_fx, trading_fx_band
from . import settings
from .settings import ENTRY_MODES, SCHEMA, RISK_NAMES


TIERS = ('0.5–1%', '1–2%', '2–5%', '>5%')
CROSSEX_EXCHANGES = ('gate', 'binance', 'bybit', 'okx', 'aster', 'hyperliquid', 'lighter')
EXCHANGES = CROSSEX_EXCHANGES + ('bitget',)
UNFILLED_CANCEL_REASONS = frozenset((
    'maker_adverse_book', 'maker_ttl', 'maker_hedge_book_stale',
    'post_only_rejected', 'maker_rejected', 'maker_risk_gate',
    'maker_stopped', 'funding_near', 'maker_unfilled',
    'maker_status_unavailable', 'manual_close',
))
EXIT_REASONS = {
    'converged': 'converged', 'loss_limit': 'stop_loss', 'adverse_spread': 'stop_loss',
    'max_age': 'max_hold', 'funding_exit': 'pre_funding', 'funding_unknown': 'pre_funding',
    'stale_exit': 'stale', 'one_leg': 'one_leg', 'unhedged_position': 'one_leg',
    'repair_failed': 'one_leg', 'unknown_order': 'one_leg',
    'circuit_breaker': 'halt', 'account_equity_drop': 'halt', 'startup_equity_drop': 'halt',
    'margin_ratio': 'halt', 'shutdown': 'halt', 'manual_close': 'manual',
    **{v: v for v in ('stop_loss', 'max_hold', 'pre_funding', 'stale', 'halt', 'manual')},
}
REASONS = frozenset((
    'actual_fees_unavailable', 'accounting_pending', 'entry_accounting_unknown',
    'position_mismatch', 'account_snapshot_unavailable', 'account_equity_drop',
    'unknown_order', 'negative_local_position', 'funding_settlement_accounting_required',
    'unhedged_position', 'unknown_close', 'close_incomplete', 'funding_refresh_failed',
    'exit_pricing_unavailable', 'fills_pending', 'cycle_failed_closed',
    'account_liability', 'total_loss', 'daily_loss', 'repair_stopped',
    'program_income_unverifiable', 'program_contract_mixed', 'isolated_position',
))


def number(value):
    if isinstance(value, bool) or value is None:
        return None
    try:
        result = float(value)
        return result if math.isfinite(result) else None
    except (TypeError, ValueError, OverflowError):
        return None


def utc(value):
    value = number(value)
    try:
        return datetime.fromtimestamp(value, timezone.utc).isoformat().replace('+00:00', 'Z') if value is not None else None
    except (ValueError, OverflowError, OSError):
        return None


def elapsed(start, end):
    start, end = number(start), number(end)
    return max(0, end-start) if start is not None and end is not None else None


def text_field(value):
    # Only short scalar identifiers may be projected, never arbitrary nested data.
    return value if isinstance(value, str) and len(value) <= 128 else None


def reason(value):
    return value if value in REASONS else ('execution_alert' if value else None)


def complete_sum(values):
    values = list(values)
    return sum(values) if all(v is not None for v in values) else None


class Budget:
    """Fail with 503 instead of unbounded history scans or response allocation."""
    def __init__(self):
        self.deadline = time.monotonic()+2
        self.bytes = 0

    def check(self):
        if time.monotonic() > self.deadline:
            raise TimeoutError('api_read_budget')

    def decode(self, raw):
        self.check()
        self.bytes += len(raw.encode('utf-8'))
        if self.bytes > 8*1024*1024:
            raise ValueError('api_read_budget')
        return json.loads(raw, parse_float=safe_json_float, object_pairs_hook=strict_object)

    def decode_exact(self, raw):
        """保留 JSON 浮点原文字符串并拒绝重复键，避免极小正数（如 1e-400）下溢或同名键覆盖成交证据。"""
        if type(self).decode is not _ORIG_BUDGET_DECODE:
            json.loads(raw, parse_float=str, object_pairs_hook=strict_object)
            return self.decode(raw)
        self.check()
        self.bytes += len(raw.encode('utf-8'))
        if self.bytes > 8*1024*1024:
            raise ValueError('api_read_budget')
        return json.loads(raw, parse_float=str, object_pairs_hook=strict_object)


_ORIG_BUDGET_DECODE = Budget.decode


@contextmanager
def readonly(path, budget=None):
    """mode=ro never creates a DB; authorizer prevents disabling query_only/ATTACH."""
    budget = budget or Budget()
    conn = sqlite3.connect(Path(path).resolve().as_uri()+'?mode=ro', uri=True,
                           timeout=0.3, isolation_level=None)
    try:
        conn.execute('PRAGMA query_only=ON')
        conn.execute('PRAGMA trusted_schema=OFF')
        conn.execute('PRAGMA cache_size=-4096')
        conn.execute('PRAGMA temp_store=MEMORY')
        allowed = (sqlite3.SQLITE_READ, sqlite3.SQLITE_SELECT, sqlite3.SQLITE_TRANSACTION)
        functions = {'json_extract', 'json_type', 'json_valid', 'coalesce', 'count', 'min', 'max', 'abs', 'instr', 'substr', 'typeof'}
        def authorize(action, arg1, arg2, database, source):
            if action == sqlite3.SQLITE_PRAGMA and arg2 is None and arg1 == 'schema_version':
                return sqlite3.SQLITE_OK
            if action in allowed or (action == sqlite3.SQLITE_FUNCTION and arg2 in functions):
                return sqlite3.SQLITE_OK
            return sqlite3.SQLITE_DENY
        conn.set_authorizer(authorize)
        conn.set_progress_handler(lambda: int(time.monotonic() > budget.deadline), 1000)
        yield conn
    finally:
        conn.close()


def query_options(endpoint, query):
    allowed = {'trades': {'limit', 'before'}, 'stats': {'days'}}.get(endpoint, set())
    if set(query)-allowed:
        raise ValueError('invalid_query')
    result = {}
    for key, default in (('limit', 200), ('days', 7)):
        if key not in allowed:
            continue
        raw = str(query.get(key, default))
        if not raw.isascii() or not raw.isdecimal() or len(raw) > 9 or int(raw) < 1:
            raise ValueError('invalid_query')
        value = int(raw)
        if key == 'days' and value > 365:
            raise ValueError('invalid_query')
        result[key] = min(value, 500) if key == 'limit' else value
    if 'before' in query:
        value = datetime.fromisoformat(query['before'].replace('Z', '+00:00'))
        if value.tzinfo is None:
            raise ValueError('invalid_query')
        result['before'] = value.timestamp()
    return result


def _entries(orders, leg, reduce=False):
    return [o for o in orders if o.get('leg') == leg and o.get('reduce_only') is reduce]


def _vwap(orders):
    if not orders:
        return None, None
    quantity = complete_sum(number(o.get('filled')) for o in orders)
    if any(o.get('accounting_pending') is not False for o in orders):
        return quantity, None
    costs = complete_sum((number(o.get('filled')) * number(o.get('vwap')))
                        if number(o.get('filled')) and number(o.get('vwap')) is not None
                        else (0 if number(o.get('filled')) == 0 else None) for o in orders)
    return quantity, costs/quantity if quantity and costs is not None else None


def _gap(orders, field):
    times = []
    for leg in (0, 1):
        try:
            values = [number(o.get(field)) for o in _entries(orders, leg) if dec(o.get('filled', 0)) > 0]
        except ValueError:
            return None
        if not values or None in values:
            return None
        times.append(min(values) if field == 'sent_ms' else max(values))
    return abs(times[0] - times[1])


def _instruments(pair):
    rows = pair.get('instruments', [])
    return [rows[n] if n < len(rows) and isinstance(rows[n], dict) else {} for n in (0, 1)]


def _exchange(instrument):
    value = instrument.get('market', {}).get('exchange')
    return value if value in EXCHANGES else None


def _symbol(pair):
    instruments = _instruments(pair)
    if (all(i.get('mapping_id') and i.get('canonical_base') for i in instruments)
            and instruments[0]['mapping_id']==instruments[1]['mapping_id']
            and instruments[0]['canonical_base']==instruments[1]['canonical_base']):
        return text_field(instruments[0]['canonical_base']+'USDT')
    specs = [i.get('spec', {}) for i in _instruments(pair)]
    if (all(s.get('base') and s.get('quote') in ('USDT', 'USDC') for s in specs)
            and specs[0]['base'] == specs[1]['base']):
        return text_field(specs[0]['base']+'USDT')
    return None


_CORRUPT_FX = object()


def _exact_dec(value):
    if value is None or isinstance(value, bool):
        return None
    try:
        d = dec(value)
    except Exception:
        return None
    return d if d.is_finite() else None


def _exact_decimals_equal_sum(values, target) -> bool:
    """精确判断一组有限非负 Decimal 之和是否严格等于 target（不受 28 位默认精度截断，且限制最大精度跨度防 DoS）。"""
    nonzero = [v for v in values if v > 0]
    if not nonzero:
        return target == 0
    if len(nonzero) == 1:
        return nonzero[0] == target
    min_exp = min(v.as_tuple().exponent for v in (*nonzero, target))
    max_adj = max(v.adjusted() for v in (*nonzero, target))
    # N 个正数相加最多产生 ceil(log10(N)) 位进位，而非 N 位；支持数千笔小额明细精确求和且保持跨度防 DoS。
    carry_digits = len(str(len(nonzero)))
    span = max_adj - min_exp + carry_digits + 16
    if span > 4096:
        return False
    from decimal import MAX_EMAX, MIN_EMIN, localcontext
    with localcontext() as ctx:
        ctx.prec = max(ctx.prec, span)
        ctx.Emax = MAX_EMAX
        ctx.Emin = MIN_EMIN
        total = dec(0)
        for v in nonzero:
            total += v
        return total == target


def _order_fills_detail_state(order):
    """核验订单逐笔成交明细，返回 (state, qtys_tuple)；要求每笔均含合法 qty/price/ts_ms，缺字段或坏数值一律判 corrupt。"""
    details = order.get('fills_detail')
    if details is None or details == []:
        return 'empty', ()
    if not isinstance(details, list):
        return 'corrupt', None
    qtys = []
    has_pos = False
    for row in details:
        if not isinstance(row, dict):
            return 'corrupt', None
        dq = _exact_dec(row.get('qty'))
        dp = _exact_dec(row.get('price'))
        dt = _exact_dec(row.get('ts_ms'))
        if dq is None or dq < 0 or dp is None or dp <= 0 or dt is None or dt < 0:
            return 'corrupt', None
        if 'fee' in row and row['fee'] is not None:
            df = _exact_dec(row['fee'])
            if df is None or (dq == 0 and df != 0):
                return 'corrupt', None
        if dq > 0:
            has_pos = True
        qtys.append(dq)
    return ('positive' if has_pos else 'zero'), tuple(qtys)


def _order_has_other_fill_evidence(order):
    """检查零成交订单是否携带与零成交矛盾的其他成交证据（成交 ID、均价、成交时间、历史观测或非零手续费）。"""
    for list_key in ('trade_ids', 'prior_fill_observations'):
        val = order.get(list_key)
        if val is not None and val != []:
            return True
    for scalar_key in ('vwap', 'average_price', 'fill_ms', 'fill_observed_at'):
        if order.get(scalar_key) is not None:
            return True
    raw_fee = order.get('fee')
    if raw_fee is not None and _exact_dec(raw_fee) != 0:
        return True
    return False


def _maker_fill_status(pair, orders):
    """三态判定成交事实：'filled'（确认正成交）、'unfilled_cancel'（确认零成交 Maker 撤单/拒单）、'unknown'（证据不足或冲突）。"""
    has_filled = False
    detail_conflict = False
    for order in orders:
        if order.get('state') in ('SHADOW', 'UNSENT'):
            continue
        raw_filled = order.get('filled')
        qty = _exact_dec(raw_filled)
        dstate, detail_qtys = _order_fills_detail_state(order)
        if dstate == 'corrupt':
            detail_conflict = True
            continue
        if raw_filled is not None and qty is None:
            detail_conflict = True
            continue
        if qty is not None and qty < 0:
            detail_conflict = True
            continue
        if qty is not None and qty > 0:
            if dstate != 'empty' and not _exact_decimals_equal_sum(detail_qtys, qty):
                detail_conflict = True
            else:
                has_filled = True
        elif dstate == 'positive' or _order_has_other_fill_evidence(order):
            detail_conflict = True
    if detail_conflict:
        return 'unknown'
    if has_filled:
        return 'filled'
    if (pair.get('state') != 'CLOSED' or pair.get('entry_mode') != 'maker_taker'
            or pair.get('single_failure') is True or not orders):
        return 'unknown'
    maker_cid = pair.get('maker_cid')
    if not isinstance(maker_cid, str) or not maker_cid:
        return 'unknown'
    maker_matches = [o for o in orders if o.get('cid') == maker_cid]
    if len(maker_matches) != 1:
        return 'unknown'
    maker_order = maker_matches[0]
    if (maker_order.get('role') != 'maker_open'
            or maker_order.get('state') not in ('TERMINAL', 'REJECTED')
            or maker_order.get('accounting_pending') is not False
            or _exact_dec(maker_order.get('filled')) != 0
            or _order_fills_detail_state(maker_order)[0] not in ('empty', 'zero')):
        return 'unknown'
    parent_pending = pair.get('accounting_pending')
    immediate_reject = (
        parent_pending is None
        and maker_order.get('state') == 'REJECTED'
        and pair.get('maker_phase') == 'DONE'
        and pair.get('exit_reason') in ('post_only_rejected', 'maker_rejected')
    )
    if parent_pending is not False and not immediate_reject:
        return 'unknown'
    for field in ('M_final', 'H_filled'):
        raw = pair.get(field)
        if raw is not None and _exact_dec(raw) != 0:
            return 'unknown'
    for field in ('remaining', 'remote_remaining'):
        vec = pair.get(field)
        if vec is not None:
            if not isinstance(vec, (list, tuple)) or any(_exact_dec(v) != 0 for v in vec):
                return 'unknown'
    for order in orders:
        state = order.get('state')
        if _order_fills_detail_state(order)[0] not in ('empty', 'zero') or _order_has_other_fill_evidence(order):
            return 'unknown'
        if state in ('UNSENT', 'SHADOW'):
            if order.get('accounting_pending') is not False:
                return 'unknown'
            raw_fill = order.get('filled')
            if raw_fill is not None and _exact_dec(raw_fill) != 0:
                return 'unknown'
            continue
        if (state not in ('TERMINAL', 'REJECTED')
                or order.get('cid') != maker_cid
                or order.get('role') != 'maker_open'
                or order.get('accounting_pending') is not False
                or _exact_dec(order.get('filled')) != 0):
            return 'unknown'
    return 'unfilled_cancel'


def _is_unfilled_maker_cancel(pair, orders):
    """仅确认零成交 Maker 撤单/拒单返回 True，绝不隐藏真实成交、单腿异常、记账挂起或缺失订单的异常记录。"""
    return _maker_fill_status(pair, orders) == 'unfilled_cancel'


def _cancel_reason(pair):
    for key in ('cancel_reason', 'exit_reason'):
        val = pair.get(key)
        if isinstance(val, str) and val in UNFILLED_CANCEL_REASONS:
            return val
    return None


def _spread(a, b):
    return (b/a-1)*10000 if a and b is not None else None


def _leg_quote(instrument):
    raw = instrument.get('spec', {}).get('quote')
    if raw in ('USDT', 'USDC'):
        return raw
    if raw is None:
        ex = _exchange(instrument)
        if ex in ('hyperliquid', 'lighter'):
            return 'USDC'
        return 'USDT'
    return None


def _raw_pair_fx(pair):
    for candidate in (pair.get('fx_band'), (pair.get('fill') or {}).get('fx_band'), pair.get('fx_at_open')):
        if isinstance(candidate, dict):
            return candidate
    return None


def _verified_fx_band(raw_fx, ref_now, *, require_sources=False):
    """核验指定时点下的 USDC→USDT 汇率证据（先验显式时间字段，再验来源与新鲜度）；缺失、损坏或过期返回 None。"""
    if raw_fx is None:
        return None
    try:
        if isinstance(raw_fx, list):
            if ref_now is None:
                return None
            return trading_fx_band('USDC', raw_fx, ref_now)
        if isinstance(raw_fx, dict):
            at_val = None
            for ts_key in ('at', 'captured_at'):
                if ts_key in raw_fx:
                    parsed_ts = number(raw_fx[ts_key])
                    if parsed_ts is None:
                        return None
                    if ref_now is not None and not (0 <= ref_now - parsed_ts <= 60):
                        return None
                    if at_val is None:
                        at_val = parsed_ts
            if 'sources' in raw_fx:
                if ref_now is None:
                    return None
                return require_trading_fx(raw_fx, ref_now, coin='USDC')
            if require_sources:
                return None
            low = _exact_dec(raw_fx.get('bid_min'))
            high = _exact_dec(raw_fx.get('ask_max'))
            if low is None or high is None or not (0 < low <= high):
                mid = _exact_dec(raw_fx.get('mid') if raw_fx.get('mid') is not None else raw_fx.get('rate'))
                if mid is None or mid <= 0:
                    return None
                low = high = mid
            return dict(bid_min=str(low), ask_max=str(high), at=at_val)
    except Exception:
        return None
    return None


def _fx_bounds_from_band(band):
    if not isinstance(band, dict):
        return None
    low = _exact_dec(band.get('bid_min'))
    high = _exact_dec(band.get('ask_max'))
    if low is not None and high is not None and 0 < low <= high:
        return low, high
    return None


def _pair_spread(quotes, buy_price, sell_price, fx_bounds):
    """按项目跨币定价口径计算双腿价差：同币对相消，异币对按 sell*L_s/(buy*H_b)-1 折算，无有效汇率证据返回 None。"""
    if (quotes[0] is None or quotes[1] is None
            or buy_price is None or sell_price is None or buy_price <= 0 or sell_price <= 0):
        return None
    if quotes[0] == quotes[1]:
        return _spread(buy_price, sell_price)
    if fx_bounds is None:
        return None
    low_usdc, high_usdc = fx_bounds
    h_buy = dec(1) if quotes[0] == 'USDT' else high_usdc
    l_sell = dec(1) if quotes[1] == 'USDT' else low_usdc
    return float((dec(sell_price) * l_sell / (dec(buy_price) * h_buy) - 1) * 10000)


def _upper_usdt_rate(quote, fx_bounds):
    """名义额按项目保守上界折算（USDT=1，USDC=ask_max）；缺失汇率返回 None。"""
    if quote == 'USDT':
        return dec(1)
    if quote == 'USDC' and fx_bounds is not None:
        return fx_bounds[1]
    return None


def _lower_usdt_pnl(pnl_by_quote, fx_band, fx_bounds, now):
    """按币种汇总原生 PnL 后按项目保守下界折算（USDC 正盈乘 L、负亏乘 H），绝不把亏损美化为盈利。"""
    if fx_band is not None and 'sources' in fx_band:
        return float(native_cashflow_lower_usdt(pnl_by_quote, fx_band=fx_band, now=now))
    total = dec(0)
    for coin, amt in pnl_by_quote.items():
        if not amt:
            continue
        if coin == 'USDT':
            total += amt
        elif coin == 'USDC' and fx_bounds is not None:
            total += amt * (fx_bounds[0] if amt >= 0 else fx_bounds[1])
        else:
            return None
    return float(total)


def observations(pair):
    return dict(baseline_bps=number(pair.get('baseline_at_open')),
                excess_bps=number(pair.get('excess_at_open')),
                funding_cost_bps=number(pair.get('fill', {}).get('funding_cost_bps')),
                open_book_skew_ms=number(pair.get('open_book_skew_ms')),
                close_book_skew_ms=number(pair.get('close_book_skew_ms')), **opening_details(pair))


def opening_details(pair):
    config=pair.get('config_at_open') or {}
    version=config.get('version')
    size=pair.get('sizing') or {}
    def pair_numbers(value):
        return [number(v) for v in value] if isinstance(value,list) and len(value)==2 else [None,None]
    sizing=None
    if size:
        sizing=dict(quantity=number(size.get('quantity')),depth_usd=pair_numbers(size.get('depth_usd')),
            oi_usd=pair_numbers(size.get('oi_usd')),remaining_total_usd=number(size.get('remaining_total_usd')),
            budget_usd=number(size.get('budget_usd')),
            constraints={k:number(size.get('constraints',{}).get(k)) for k in ('order_usd_max','depth','oi','remaining_total')},
            limiting=size.get('limiting') if size.get('limiting') in ('order_usd_max','depth','oi','remaining_total') else None)
    return dict(config_version=version if type(version) is int else None,
                config_at_open={k:number(v) for k,v in config.get('values',{}).items() if k in SCHEMA} or None,
                sizing=sizing,turnovers_usd=pair_numbers(pair.get('turnovers')))


def denomination(instrument):
    value=number(instrument.get('quantity_multiplier','1'))
    return value if value is not None and value>0 else None


def native_fields(instrument, qty, price):
    m=denomination(instrument)
    market=instrument.get('market',{})
    return dict(raw_symbol=text_field(market.get('raw_symbol')),native_base=text_field(instrument.get('spec',{}).get('base')),
                quantity_multiplier=m,mapping_id=text_field(instrument.get('mapping_id')),
                native_qty=qty/m if qty is not None and m else None,
                native_entry_price=price*m if price is not None and m else None)


def position(pair, orders, now, *, current_fx=None):
    instruments = _instruments(pair)
    quotes = [_leg_quote(inst) for inst in instruments]
    opened_at = number(pair.get('opened_at'))
    raw_entry_fx = _raw_pair_fx(pair)
    entry_fx_band = _verified_fx_band(raw_entry_fx, opened_at)
    entry_fx_bounds = _fx_bounds_from_band(entry_fx_band)
    # 当前估值（含名义敞口、当前价差与未实现盈亏）必须严格使用对 now 有效的已核验来源汇率，
    # 绝不接受无来源/坏时间戳字典，也绝不回退到过期入场汇率。
    if current_fx is not None:
        cur_fx_band = _verified_fx_band(current_fx, now, require_sources=True)
    elif raw_entry_fx is not None:
        cur_fx_band = _verified_fx_band(raw_entry_fx, now, require_sources=True)
    else:
        cur_fx_band = None
    cur_fx_bounds = _fx_bounds_from_band(cur_fx_band)
    notional_fx_bounds = cur_fx_bounds
    quantities = pair.get('remaining', [None, None])
    books = pair.get('last_books')
    books_valid = isinstance(books, list) and len(books) == 2
    exits = [None, None]
    both_books_fresh = False
    if books_valid:
        fresh_flags = []
        now_d = _exact_dec(now)
        for n in (0, 1):
            try:
                b = books[n]
                rec_at = _exact_dec(b['received_at'])
                ex_raw = b.get('exchange_at')
                bt_at = rec_at if ex_raw is None else _exact_dec(ex_raw)
                # 同时校验本地收包时间与交易所有效时间（复用 book_time 语义）。
                is_fresh = (
                    now_d is not None
                    and rec_at is not None and 0 <= now_d - rec_at < 60
                    and bt_at is not None and 0 <= now_d - bt_at < 60
                )
                fresh_flags.append(is_fresh)
                q_n = number(quantities[n]) if len(quantities) > n else None
                if is_fresh and q_n is not None and q_n > 0:
                    exits[n] = float(walk(b['bids' if n == 0 else 'asks'], quantity=q_n)['vwap'])
            except (KeyError, TypeError, ValueError, ArithmeticError):
                fresh_flags.append(False)
        both_books_fresh = len(fresh_flags) == 2 and all(fresh_flags)
    legs, prices = [], []
    for n, instrument in enumerate(instruments):
        _, price = _vwap(_entries(orders, n))
        multiplier=denomination(instrument)
        price=price/multiplier if price is not None and multiplier else None
        qty = number(quantities[n]) if len(quantities) > n else None
        exchange = _exchange(instrument)
        rate_upper = _upper_usdt_rate(quotes[n], notional_fx_bounds)
        # 当前敞口按新鲜可成交退出价与当前有效 FX 上界估值，盘口缺失/过期或 FX 无效时返回 None。
        if qty == 0 and rate_upper is not None:
            notional = 0.0
        elif qty is not None and qty > 0 and exits[n] is not None and rate_upper is not None:
            notional = float(dec(qty) * dec(exits[n]) * rate_upper)
        else:
            notional = None
        legs.append(dict(exchange=exchange, route=('bitget' if exchange == 'bitget' else 'crossex') if exchange else None,
                         side='long' if n == 0 else 'short', qty=qty, entry_price=price,
                         notional_usd=notional,
                         mark_price=None, **native_fields(instrument,qty,price)))  # Journal books are common units.
        prices.append(price)
    entry, spread, pnl, pnl_bps = _pair_spread(quotes, prices[0], prices[1], entry_fx_bounds), None, None, None
    try:
        if both_books_fresh and exits[0] is not None and exits[1] is not None:
            spread = _pair_spread(quotes, exits[0], exits[1], cur_fx_bounds)
            if all(p is not None for p in prices) and all(q is not None for q in quotes):
                if quotes[0] == quotes[1] == 'USDT':
                    pnl = sum(legs[n]['qty']*(exits[n]-prices[n])*(1 if n == 0 else -1) for n in (0, 1))
                elif cur_fx_bounds is not None:
                    by_quote = defaultdict(lambda: dec(0))
                    for n in (0, 1):
                        by_quote[quotes[n]] += dec(legs[n]['qty']) * (dec(exits[n]) - dec(prices[n])) * (1 if n == 0 else -1)
                    pnl = _lower_usdt_pnl(by_quote, cur_fx_band, cur_fx_bounds, now)
                if pnl is not None:
                    leg0_rate = _upper_usdt_rate(quotes[0], entry_fx_bounds)
                    entry_notional0 = (float(dec(legs[0]['qty']) * dec(prices[0]) * leg0_rate)
                                       if legs[0]['qty'] and prices[0] and leg0_rate is not None else None)
                    pnl_bps = pnl/entry_notional0*10000 if entry_notional0 else None
    except (KeyError, TypeError, ValueError, ArithmeticError):
        pass
    state = pair.get('state')
    status = {'OPENING': 'opening', 'OPEN': 'open', 'CLOSING': 'closing', 'UNKNOWN': 'one_leg'}.get(state)
    if state == 'OPEN' and legs[0]['qty'] != legs[1]['qty']:
        status = 'one_leg'
    funding = [number(f.get('next')) for f in pair.get('funding', [])]
    next_funding = min(funding) if len(funding) == 2 and all(v is not None for v in funding) else None
    opened = number(pair.get('opened_at'))
    return dict(id=text_field(pair.get('id')), symbol=_symbol(pair), opened_at=utc(opened),
                origin=pair.get('origin') or 'auto', exit_profile=pair.get('exit_profile') or 'auto',
                held_seconds=elapsed(opened, now), legs=legs, entry_spread_bps=entry,
                current_spread_bps=spread, unrealized_usd=pnl, unrealized_bps=pnl_bps,
                next_funding_at=utc(next_funding),
                stop_distance_bps=entry+50-spread if entry is not None and spread is not None else None,
                max_hold_at=utc(opened+7200) if opened is not None and pair.get('exit_profile') != 'manual_v1' else None,
                status=status, **observations(pair))


def trade(pair, orders, simulation=None):
    instruments = _instruments(pair)
    quotes = [_leg_quote(inst) for inst in instruments]
    entry_fx_band = _verified_fx_band(_raw_pair_fx(pair), number(pair.get('opened_at')))
    fx_bounds = _fx_bounds_from_band(entry_fx_band)
    legs = []
    for n, instrument in enumerate(instruments):
        qty, entry = _vwap(_entries(orders, n))
        _, exit_price = _vwap(_entries(orders, n, True))
        multiplier=denomination(instrument)
        qty=qty*multiplier if qty is not None and multiplier else None
        entry=entry/multiplier if entry is not None and multiplier else None
        exit_price=exit_price/multiplier if exit_price is not None and multiplier else None
        legs.append(dict(exchange=_exchange(instrument), side='long' if n == 0 else 'short',
                         entry_vwap=entry, exit_vwap=exit_price, qty=qty,
                         native_exit_vwap=exit_price*multiplier if exit_price is not None and multiplier else None,
                         **native_fields(instrument,qty,entry)))
    costs = []
    for order in orders:
        qty = number(order.get('filled'))
        costs.append(number(order.get('fee')) if order.get('accounting_pending') is False
                     and qty is not None and qty > 0 else (0 if qty == 0 and order.get('accounting_pending') is False else None))
    fees = complete_sum(costs) if orders else None
    funding = 0 if pair.get('funding_known') is True else None
    net = number(pair.get('net_usd')) if pair.get('accounting_pending') is False and funding is not None and fees is not None else None
    leg0_rate = _upper_usdt_rate(quotes[0], fx_bounds)
    notional = (float(dec(legs[0]['qty']) * dec(legs[0]['entry_vwap']) * leg0_rate)
                if legs[0]['qty'] and legs[0]['entry_vwap'] and leg0_rate is not None else None)
    bps = net/notional*10000 if net is not None and notional else None
    exchanges = [l['exchange'] for l in legs]
    sim = simulation['result'] if simulation else None
    fill_status = _maker_fill_status(pair, orders)
    unfilled_cancel = fill_status == 'unfilled_cancel'
    filled = True if fill_status == 'filled' else (False if unfilled_cancel else None)
    entry_mode = pair.get('entry_mode')
    if not isinstance(entry_mode, str) or entry_mode not in ENTRY_MODES:
        entry_mode = None
    raw_exit = pair.get('exit_reason')
    exit_reason = EXIT_REASONS.get(raw_exit) if isinstance(raw_exit, str) else None
    return dict(id=text_field(pair.get('id')), symbol=_symbol(pair),
                origin=pair.get('origin') or 'auto', exit_profile=pair.get('exit_profile') or 'auto',
                pair='|'.join(sorted(exchanges)) if all(exchanges) else None,
                opened_at=utc(pair.get('opened_at')), closed_at=utc(pair.get('closed_at')),
                held_seconds=elapsed(pair.get('opened_at'), pair.get('closed_at')), legs=legs,
                entry_spread_bps=_pair_spread(quotes, legs[0]['entry_vwap'], legs[1]['entry_vwap'], fx_bounds),
                fees_usd=fees, funding_usd=funding, net_usd=net, net_bps=bps,
                exit_reason=exit_reason,
                sim=sim, slippage_bps=bps-sim['net_bps'] if bps is not None and sim and sim['net_bps'] is not None else None,
                leg_send_gap_ms=_gap(orders, 'sent_ms'), leg_fill_gap_ms=_gap(orders, 'fill_ms'),
                one_leg_incident=pair.get('single_failure') if isinstance(pair.get('single_failure'), bool) else None,
                filled=filled,
                cancel_reason=_cancel_reason(pair) if unfilled_cancel else None,
                entry_mode=entry_mode,
                **observations(pair))


def _sim_projection(row, pair):
    if (row.get('event_id') != pair.get('trigger_id') or row.get('variant') != 'measured'
            or row.get('amount') != 100 or number(row.get('closed_at')) is None):
        return None
    try:
        if [Market.from_payload(m) for m in row['markets']] != [Market.from_payload(i['market']) for i in _instruments(pair)]:
            return None
        entry = row['fill']
        a, b, c, d = (number(v) for v in (entry['buy']['notional'], entry['sell']['notional'],
                                         row.get('close_buy', {}).get('notional'), row.get('close_sell', {}).get('notional')))
        gross = (c-a+b-d)/a*10000 if a and all(v is not None for v in (b, c, d)) else None
    except (KeyError, TypeError, ValueError, ArithmeticError):
        return None
    return dict(result=dict(net_bps=number(row.get('net_bps')) if row.get('funding_known') is True else None,
                            gross_bps=gross),
                tier=row.get('spread_tier') if row.get('spread_tier') in TIERS else None)


def simulations(path, pairs, budget):
    if not path or not pairs:
        return {}
    # fill-sim rotates whole event families into adjacent daily archives.
    path = Path(path)
    wanted = {p['trigger_id']+':measured:100': p for p in pairs if isinstance(p.get('trigger_id'), str)}
    result, seen = {}, set()
    try:
        paths = [path] + sorted(path.parent.glob(path.stem+'-????-??-??.db'))
        for source in paths:
            budget.check()
            try:
                with readonly(source, budget) as conn:
                    ids = list(wanted)
                    for start in range(0, len(ids), 500):
                        chunk = ids[start:start+500]
                        sql = 'SELECT id,event_id,data FROM positions WHERE closed_at IS NOT NULL AND id IN ('+','.join('?' for _ in chunk)+')'
                        for identity, event_id, raw in conn.execute(sql, chunk):
                            pair = wanted[identity]
                            if event_id != pair['trigger_id']:
                                continue
                            projection = _sim_projection(budget.decode(raw), pair)
                            key = pair['id']
                            if key in seen:
                                result[key] = None  # Ambiguous duplicates never select a convenient result.
                            else:
                                seen.add(key)
                                result[key] = projection
            except (OSError, sqlite3.Error, ValueError, TypeError):
                continue
    except (OSError, TimeoutError):
        return {}  # Optional data cannot make the execution endpoints unavailable.
    return result


def _totals(rows):
    return dict(net_usd=complete_sum(r['net_usd'] for r in rows),
                fees_usd=complete_sum(r['fees_usd'] for r in rows),
                funding_usd=complete_sum(r['funding_usd'] for r in rows), trades=len(rows),
                wins=sum(r['net_usd'] > 0 for r in rows) if all(r['net_usd'] is not None for r in rows) else None)


def percentile(values, fraction):
    values = sorted(v for v in values if v is not None)
    if not values:
        return None
    index = (len(values)-1)*fraction
    lo, hi = math.floor(index), math.ceil(index)
    return values[lo]+(values[hi]-values[lo])*(index-lo)


def statistics(rows, tiers, days):
    histogram = [dict(lo=lo, hi=lo+25, count=0) for lo in range(-200, 200, 25)]
    for row in rows:
        if row['net_bps'] is not None:
            histogram[max(0, min(15, math.floor((row['net_bps']+200)/25)))]['count'] += 1
    def groups(field):
        grouped = defaultdict(list)
        for row in rows:
            grouped[tiers.get(row['id']) if field == 'tier' else row[field]].append(row)
        result = []
        for key, items in sorted(grouped.items(), key=lambda item: item[0] or ''):
            known = [r['net_bps'] for r in items if r['net_bps'] is not None]
            result.append(dict(key=key, n=len(items), net_usd=complete_sum(r['net_usd'] for r in items),
                               mean_bps=sum(known)/len(known) if len(known) == len(items) else None,
                               win_rate=sum(v > 0 for v in known)/len(known) if len(known) == len(items) else None))
        return result
    slips = [r['slippage_bps'] for r in rows]
    gaps = [r['leg_fill_gap_ms'] for r in rows]
    incidents = [r['one_leg_incident'] for r in rows]
    return dict(days=days, n=len(rows), histogram=histogram,
                by_symbol=groups('symbol'), by_pair=groups('pair'), by_exit_reason=groups('exit_reason'),
                by_spread_tier=groups('tier'), vs_sim=dict(
                    n=sum(v is not None for v in slips), slippage_bps_p50=percentile(slips, .5),
                    # Signed live-minus-sim: the adverse 90% tail is the lower decile.
                    slippage_bps_p90=percentile(slips, .1), leg_fill_gap_ms_p50=percentile(gaps, .5),
                    leg_fill_gap_ms_p90=percentile(gaps, .9),
                    one_leg_rate=sum(incidents)/len(incidents) if incidents and all(v is not None for v in incidents) else None))


OPEN_PAIRS = "coalesce(json_extract(value,'$.state'),'') NOT IN ('CLOSED','SHADOW','SKIPPED')"
CLOSED_PAIRS = "json_extract(value,'$.state')='CLOSED'"


_INDEX_EXPECTED_PREDICATES = {
    ('pairs', 'pairs_open'): _normalize_trigger_sql("WHERE coalesce(json_extract(value,'$.state'),'') NOT IN ('CLOSED','SHADOW','SKIPPED')"),
    ('pairs', 'pairs_closed_at'): _normalize_trigger_sql("WHERE json_extract(value,'$.state')='CLOSED'"),
    ('pairs', 'pairs_state'): _normalize_trigger_sql("ON pairs(json_extract(value,'$.state'))"),
    ('orders', 'orders_non_excluded'): _normalize_trigger_sql("WHERE coalesce(json_extract(value,'$.state'),'') NOT IN ('SHADOW','UNSENT')"),
    ('pairs', 'pairs_excluded_dup_state'): _normalize_trigger_sql("WHERE json_extract(value,'$.state') IN ('CLOSED','SHADOW','SKIPPED')"),
    ('orders', 'orders_excluded_dup_state'): _normalize_trigger_sql("WHERE json_extract(value,'$.state') IN ('SHADOW','UNSENT')"),
}


def indexed_source(conn, table, index):
    row = conn.execute("SELECT sql FROM sqlite_master WHERE type='index' AND tbl_name=? AND name=?",
                       (table, index)).fetchone()
    if not row or not isinstance(row[0], str):
        return table
    expected = _INDEX_EXPECTED_PREDICATES.get((table, index))
    if expected is not None and expected not in _normalize_trigger_sql(row[0]):
        return table
    return table + ' INDEXED BY ' + index


def check_excluded(conn, budget, table, states, *, skip_closed=False):
    # SQLite extracts the first key. Strictly decode candidates including escaped keys.
    index, where = _EXCLUDED_STATE_INDEXES[table, states]
    source = indexed_source(conn, table, index)
    if skip_closed:
        where = f"({where}) AND json_extract(value,'$.state') != 'CLOSED'"
    for raw, in conn.execute('SELECT value FROM '+source+' WHERE '+where):
        budget.decode_exact(raw)


_EXPECTED_CACHE_TRIGGERS = {
    'pairs': _EXPECTED_PAIRS_TRIGGER_SQL,
    'orders': _EXPECTED_ORDERS_TRIGGER_SQL,
    'meta': _EXPECTED_AUX_SCHEMA_TRIGGERS['meta'],
}
_ALLOWED_EXTRA_TRIGGERS = {
    'pairs': _EXPECTED_AUX_SCHEMA_TRIGGERS.get('pairs', {}),
    'orders': {},
    'meta': {},
}


def _triggers_intact(conn, tables, *, meta=False):
    """确认目标表对应的 revision 触发器完好，且无额外篡改触发器或版本表触发器。"""
    rev_table = 'meta_revision' if meta else 'table_revision'
    rows = conn.execute("SELECT name, tbl_name, sql FROM sqlite_master WHERE type='trigger'").fetchall()
    watched = set(tables)
    known_rev_tables = {'meta'} if meta else {'pairs', 'orders'}
    found_by_table = {t: {} for t in watched}
    for name, tbl_name, sql in rows:
        if not isinstance(tbl_name, str) or not isinstance(sql, str):
            return False
        tbl_low = tbl_name.lower()
        norm = _normalize_trigger_sql(sql)
        if tbl_low == rev_table:
            return False
        if tbl_low in known_rev_tables:
            expected = _EXPECTED_CACHE_TRIGGERS.get(tbl_low, {})
            allowed_extra = _ALLOWED_EXTRA_TRIGGERS.get(tbl_low, {})
            if name in expected:
                if norm != expected[name]:
                    return False
                if tbl_low in found_by_table:
                    if name in found_by_table[tbl_low]:
                        return False
                    found_by_table[tbl_low][name] = norm
            elif name in allowed_extra:
                if norm != allowed_extra[name]:
                    return False
            else:
                return False
        else:
            # 无关表上的触发器严禁修改版本表
            if rev_table in norm:
                return False
    return all(found_by_table[t] == _EXPECTED_CACHE_TRIGGERS[t] for t in watched)


class ProjectionCache:
    """基于打开前后双检 inode + schema_version + 目标表/键 revision 的只读缓存，不受无关高频写失效影响。"""

    def __init__(self):
        self.lock = threading.Lock()
        self.entry = None
        self._verified_schema = None

    @staticmethod
    def stat_id(path):
        try:
            stat = path.stat()
            return (stat.st_dev, stat.st_ino)
        except OSError:
            return None

    def begin(self, conn, path, keys, *, meta=False, pre_id=None):
        conn.execute('BEGIN')
        post_id = self.stat_id(path)
        if pre_id is None or post_id is None or pre_id != post_id:
            return None
        identity = post_id
        schema = conn.execute('PRAGMA schema_version').fetchone()[0]
        table, column = ('meta_revision', 'key') if meta else ('table_revision', 'name')
        if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone():
            return None
        watched_tables = ('meta',) if meta else tuple(keys)
        schema_key = (identity, schema, watched_tables, meta)
        with self.lock:
            verified = self._verified_schema == schema_key
        if not verified:
            if not _triggers_intact(conn, watched_tables, meta=meta):
                with self.lock:
                    self.entry = None
                    self._verified_schema = None
                return None
            with self.lock:
                self._verified_schema = schema_key
        revisions = []
        for key in keys:
            rows = conn.execute(f'SELECT rev FROM {table} WHERE {column}=? LIMIT 2', (key,)).fetchall()
            if len(rows) > 1 or (rows and (type(rows[0][0]) is not int or rows[0][0] < 0)):
                return None
            revisions.append(rows[0][0] if rows else 0)
        return (identity, schema, tuple(revisions))

    def resolve(self, version, build):
        if version is None:
            return build()
        with self.lock:
            if self.entry is not None and self.entry[0] == version:
                return self.entry[1]
        result = build()
        with self.lock:
            self.entry = version, result
        return result

    def get_keyed(self, version, subkey):
        if version is None:
            return None
        with self.lock:
            if self.entry is None or self.entry[0] != version:
                return None
            bucket = self.entry[1]
            if subkey not in bucket:
                return None
            value = bucket.pop(subkey)
            bucket[subkey] = value
            return value

    def put_keyed(self, version, subkey, value, *, max_entries=8):
        if version is None:
            return
        with self.lock:
            if self.entry is None or self.entry[0] != version:
                self.entry = version, {subkey: value}
                return
            bucket = self.entry[1]
            bucket.pop(subkey, None)
            bucket[subkey] = value
            while len(bucket) > max_entries:
                bucket.pop(next(iter(bucket)))


def _pair_rows(conn, budget, source, where, params=()):
    for raw, in conn.execute('SELECT value FROM '+source+' WHERE '+where, params):
        pair = budget.decode_exact(raw)
        orders = [budget.decode_exact(value) for value, in conn.execute(
            "SELECT value FROM orders WHERE json_extract(value,'$.pair_id')=? ORDER BY rowid", (pair['id'],))]
        yield pair, orders


def _closed_rows(conn, budget):
    rows = []
    for pair, orders in _pair_rows(conn, budget, indexed_source(conn, 'pairs', 'pairs_state'), CLOSED_PAIRS):
        if not _is_unfilled_maker_cancel(pair, orders):
            row = trade(pair, orders)
            rows.append({k: row[k] for k in ('closed_at','net_usd','fees_usd','funding_usd')})
    return rows


def _pair_rows_with_closed_at(conn, budget, source, where, params=()):
    for raw, closed_sql in conn.execute(
            "SELECT value, json_extract(value,'$.closed_at') FROM "+source+' WHERE '+where, params):
        pair = budget.decode_exact(raw)
        orders = [budget.decode_exact(value) for value, in conn.execute(
            "SELECT value FROM orders WHERE json_extract(value,'$.pair_id')=? ORDER BY rowid", (pair['id'],))]
        yield pair, orders, closed_sql


def _baseline_counts_python(conn, budget, now):
    ready = blocked = 0
    for flag, block, latest, at in conn.execute('SELECT ready, blocked, latest_at, at FROM baseline_state'):
        budget.check()
        latest_num = number(latest)
        at_num = number(at)
        ready += (
            bool(flag) and latest_num is not None and at_num is not None
            and 0 <= now-latest_num <= 90 and 0 <= now-at_num <= 90
        )
        blocked += bool(block)
    return ready, blocked


def _baseline_counts(conn, budget, now):
    budget.check()
    # 单遍 SQLite C 层聚合替代 13,000+ 行 Python 循环；聚合期间调高 progress_handler 步长避免数百次重抢 GIL。
    check_deadline = lambda: int(time.monotonic() > budget.deadline)
    conn.set_progress_handler(check_deadline, 100000)
    try:
        row = conn.execute(
            "SELECT "
            "count(CASE WHEN ready != 0 AND ready != '' AND ready != X'' "
            "AND typeof(latest_at) IN ('integer','real') AND typeof(at) IN ('integer','real') "
            "AND latest_at BETWEEN ? AND ? AND at BETWEEN ? AND ? THEN 1 END), "
            "count(CASE WHEN blocked != 0 AND blocked != '' AND blocked != X'' THEN 1 END), "
            "count(CASE WHEN (ready != 0 AND ready != '' AND ready != X'' "
            "AND (typeof(latest_at) IN ('text','blob') OR typeof(at) IN ('text','blob'))) "
            "OR typeof(ready) IN ('text','blob') OR typeof(blocked) IN ('text','blob') THEN 1 END) "
            "FROM baseline_state",
            (now - 90, now, now - 90, now),
        ).fetchone()
    finally:
        conn.set_progress_handler(check_deadline, 1000)
    budget.check()
    if not row:
        return 0, 0
    if row[2]:
        return _baseline_counts_python(conn, budget, now)
    return int(row[0] or 0), int(row[1] or 0)


class JournalView:
    def __init__(self, path, config, *, clock=time.time):
        self.path, self.clock = Path(path), clock
        self.config = config
        self._closed = ProjectionCache()
        self._owned = ProjectionCache()
        self._trades = ProjectionCache()
        self._stats = ProjectionCache()
        self.sim_path = config.get('FILL_SIM_DB')
        self.stop_file = Path(config.get('CROSSEX_STOP_FILE', DEFAULT_VAR+'/STOP'))
        self.mode = 'live' if config.get('CROSSEX_LIVE_ENABLED', '0') == '1' else 'shadow'
        self.caps = {}
        for name, env, ceiling in (('leg_max_usd', 'CROSSEX_MAX_LEG_USD', MAX_LEG_USD),
                                  ('total_max_usd', 'CROSSEX_MAX_TOTAL_USD', MAX_TOTAL_USD),
                                  ('equity_drop_max_usd', 'CROSSEX_MAX_EQUITY_DROP_USD', MAX_EQUITY_DROP_USD)):
            value = number(config.get(env, ceiling))
            if value is None or not 0 < value <= float(ceiling):
                raise ValueError('invalid_api_caps')
            self.caps[name] = value

    def get(self, endpoint, query):
        options, now, budget = query_options(endpoint, query), self.clock(), Budget()
        where, params, suffix = '1', [], ''
        if endpoint in ('summary', 'positions'):
            where = OPEN_PAIRS
        elif endpoint in ('trades', 'stats'):
            where = CLOSED_PAIRS
            if endpoint == 'trades':
                if 'before' in options:
                    where += " AND json_extract(value,'$.closed_at') < ?"
                    params.append(options['before'])
                suffix = " ORDER BY json_extract(value,'$.closed_at') DESC,id DESC LIMIT ?"
                params.append(options['limit'])
            else:
                where += " AND json_extract(value,'$.closed_at') >= ? AND json_extract(value,'$.closed_at') <= ?"
                params.extend([now-options['days']*86400, now])
        rows, active, closed, sim_pairs = [], [], [], []
        use_history_cache = endpoint in ('trades', 'stats') and not self.sim_path
        pre_id = (ProjectionCache.stat_id(self.path)
                  if endpoint in ('summary', 'remote-positions') or use_history_cache else None)
        version = None
        earliest_included = math.inf
        next_future = math.inf
        with readonly(self.path, budget) as conn:
            if endpoint == 'summary':
                version = self._closed.begin(conn, self.path, ('pairs', 'orders'), pre_id=pre_id)
            elif endpoint == 'remote-positions':
                version = self._owned.begin(conn, self.path, ('orders',), pre_id=pre_id)
            elif endpoint == 'trades' and use_history_cache:
                version = self._trades.begin(conn, self.path, ('pairs', 'orders'), pre_id=pre_id)
            elif endpoint == 'stats' and use_history_cache:
                version = self._stats.begin(conn, self.path, ('pairs', 'orders'), pre_id=pre_id)
            else:
                conn.execute('BEGIN')
            # Keep the exact v1 schema for pre-manual installations.
            manual_fields = any(k.startswith('CROSSEX_MANUAL_') for k in self.config) or bool(
                conn.execute("SELECT 1 FROM meta WHERE key IN ('manual_open_mode','auto_opening_paused')").fetchone())
            if endpoint=='remote-positions':
                from .remote_view import remote_view
                return remote_view(conn,budget,now, self._owned, version)
            dec_ctx = decimal_context_key() if endpoint in ('trades', 'stats') and version is not None else None
            if endpoint == 'trades' and version is not None:
                trades_key = (options['limit'], options.get('before'), manual_fields, dec_ctx)
                cached_trades = self._trades.get_keyed(version, trades_key)
                if cached_trades is not None:
                    budget.check()
                    decoded = json.loads(cached_trades)
                    budget.check()
                    return decoded
            if endpoint == 'stats' and version is not None:
                stats_key = (options['days'], dec_ctx)
                cached_stats = self._stats.get_keyed(version, stats_key)
                if (cached_stats is not None
                        and cached_stats['t0'] <= now
                        and now - options['days'] * 86400 <= cached_stats['earliest_included']
                        and now < cached_stats['next_future']):
                    budget.check()
                    decoded = json.loads(cached_stats['payload'])
                    budget.check()
                    return decoded
            current_fx = None
            if endpoint in ('positions', 'summary'):
                # 仅在 SQLite 内精准投影 $.external_fx.USDC，先检查 JSON 类型避免标量字符串触发 JSONDecodeError，
                # 同时保留读取预算超时/超限异常透传。
                try:
                    fx_row = conn.execute(
                        "SELECT json_type(value, '$.external_fx.USDC'), json_extract(value, '$.external_fx.USDC') "
                        "FROM meta WHERE key='account_snapshot'"
                    ).fetchone()
                    if fx_row and fx_row[0] is not None:
                        if fx_row[0] in ('object', 'array') and isinstance(fx_row[1], str):
                            try:
                                current_fx = budget.decode_exact(fx_row[1])
                            except json.JSONDecodeError:
                                current_fx = _CORRUPT_FX
                        else:
                            # 快照中 external_fx.USDC 为非法标量/null 时显式标记损坏，绝不回退到入场 FX。
                            current_fx = _CORRUPT_FX
                except sqlite3.OperationalError:
                    current_fx = _CORRUPT_FX
            if endpoint in ('summary', 'positions'):
                # summary 的 CLOSED 行由 _closed_rows 严格解码一次，避免含嵌套 state/\u 的平仓记录双倍占用 8 MiB 预算
                check_excluded(conn, budget, 'pairs', ('CLOSED','SHADOW','SKIPPED'), skip_closed=(endpoint == 'summary'))
                source = indexed_source(conn, 'pairs', 'pairs_open')
                for pair, orders in _pair_rows(conn, budget, source, where+' ORDER BY rowid'):
                    active.append(position(pair, orders, now, current_fx=current_fx))
                if endpoint == 'positions':
                    rows = active
            else:
                source = indexed_source(conn, 'pairs', 'pairs_closed_at')
                if endpoint == 'stats' and version is not None:
                    for pair, orders, closed_sql in _pair_rows_with_closed_at(conn, budget, source, where+suffix, params):
                        if _is_unfilled_maker_cancel(pair, orders):
                            continue
                        if isinstance(closed_sql, (int, float)) and not isinstance(closed_sql, bool) and math.isfinite(closed_sql):
                            earliest_included = min(earliest_included, float(closed_sql))
                        else:
                            earliest_included = -math.inf
                        rows.append(trade(pair, orders))
                        sim_pairs.append({k: pair.get(k) for k in ('id','trigger_id','instruments')})
                    fut_row = conn.execute(
                        "SELECT min(json_extract(value,'$.closed_at')) FROM " + source
                        + " WHERE " + CLOSED_PAIRS
                        + " AND json_extract(value,'$.closed_at') > ?"
                        + " AND json_type(value,'$.closed_at') IN ('integer','real','true','false')",
                        (now,),
                    ).fetchone()
                    if fut_row and fut_row[0] is not None:
                        fut_val = fut_row[0]
                        next_future = (float(fut_val)
                                       if isinstance(fut_val, (int, float)) and not isinstance(fut_val, bool) and math.isfinite(fut_val)
                                       else now)
                else:
                    for pair, orders in _pair_rows(conn, budget, source, where+suffix, params):
                        if endpoint == 'stats' and _is_unfilled_maker_cancel(pair, orders):
                            continue
                        rows.append(trade(pair, orders))
                        sim_pairs.append({k: pair.get(k) for k in ('id','trigger_id','instruments')})
            if endpoint == 'summary':
                closed = self._closed.resolve(version, lambda: _closed_rows(conn, budget))
                meta = {
                    key: (budget.decode_exact(raw) if key == 'actual_fees' else budget.decode(raw))
                    for key, raw in conn.execute(
                        "SELECT key,value FROM meta WHERE key IN ('state','stop_reason','live_mode','account_equity_baseline',"
                        "'account_equity_current','actual_fees','flatten_requested','baseline_status','pair_cooldowns','opening_skip_counts','runtime_config',"
                        "'halt_reason','account_refresh','equity_baseline_revision','liabilities','stop_locks',"
                        "'external_income','account_snapshot_version','account_snapshot_error','auto_opening_paused')"
                    )
                }
                from .management import ReadStore
                meta['manual_open_mode'] = settings.manual_open_mode(self.config, ReadStore(conn, budget))
                if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='baseline_state'").fetchone():
                    meta['baseline_counts'] = _baseline_counts(conn, budget, now)
                if conn.execute("SELECT 1 FROM sqlite_master WHERE type='index' AND name='triggers_watching'").fetchone():
                    meta['watch_active_count'] = conn.execute(
                        "SELECT count(*) FROM triggers WHERE json_extract(value,'$.watching')=1").fetchone()[0]
                events = {}
                for kind in ('RECONCILE', 'ALERT'):
                    row = conn.execute('SELECT at,value FROM events WHERE kind=? ORDER BY id DESC LIMIT 1', (kind,)).fetchone()
                    events[kind] = (row[0], budget.decode(row[1])) if row else (None, {})
        # Release the execution DB snapshot before optional simulation reads / JSON work.
        if not manual_fields:
            for row in rows:
                if row['origin'] == row['exit_profile'] == 'auto':
                    row.pop('origin')
                    row.pop('exit_profile')
        if endpoint == 'positions':
            return rows
        if endpoint == 'summary':
            summary = self.summary(active, closed, meta, events, now)
            if not manual_fields and not any(p['origin'] == 'manual' for p in active):
                for key in ('manual_open_mode', 'manual_open_enabled', 'auto_opening_paused', 'risk_stop_reasons'):
                    summary.pop(key)
                summary['caps'].pop('manual_max_open_pairs')
            return summary
        sim = simulations(self.sim_path, sim_pairs, budget)
        for row in rows:
            result = sim.get(row['id'])
            row['sim'] = result['result'] if result else None
            if row['net_bps'] is not None and row['sim'] and row['sim']['net_bps'] is not None:
                row['slippage_bps'] = row['net_bps']-row['sim']['net_bps']
        if endpoint == 'trades':
            if version is not None:
                budget.check()
                encoded_trades = json.dumps(rows, allow_nan=False)
                budget.check()
                self._trades.put_keyed(version, trades_key, encoded_trades)
            return rows
        if endpoint == 'stats':
            result = statistics(rows, {key: value['tier'] for key, value in sim.items() if value}, options['days'])
            if version is not None:
                budget.check()
                encoded_stats = json.dumps(result, allow_nan=False)
                budget.check()
                self._stats.put_keyed(version, stats_key, dict(
                    t0=now,
                    earliest_included=earliest_included,
                    next_future=next_future,
                    payload=encoded_stats,
                ))
            return result
        raise ValueError('unknown_endpoint')

    def summary(self, active, closed, meta, events, now):
        day = utc(now)[:10]
        today = [r for r in closed if r['closed_at'] and r['closed_at'][:10] == day]
        at, reconcile = events['RECONCILE']
        fresh = at is not None and 0 <= now-at < 60
        stopped = reason(meta.get('stop_reason'))
        accounts = {}
        for n, venue in enumerate(('crossex', 'bitget')):
            current = number((meta.get('account_equity_current') or {}).get(venue))
            baseline = number((meta.get('account_equity_baseline') or {}).get(venue))
            margins = reconcile.get('margins', [])
            margin = number(margins[n]) if len(margins) > n else None
            ok = fresh and current is not None and margin is not None and stopped != 'account_snapshot_unavailable'
            accounts[venue] = dict(equity_usd=current, baseline_usd=baseline,
                drop_usd=max(0, baseline-current) if current is not None and baseline is not None else None,
                margin_multiple=margin if fresh and margin is not None and margin < 1e30 else None,
                ok=ok if at is not None or current is not None else None,
                error=None if ok else ('account_snapshot_stale' if at is not None and not fresh else 'account_snapshot_unavailable'))
        rates = meta.get('actual_fees') or {}
        fees = dict(crossex_taker=None, bitget_taker=None)
        fee_at = number(rates.get('at'))
        if fee_at is not None and 0 <= now-fee_at <= 3600:
            for venue in ('crossex', 'bitget'):
                values = [_exact_dec(v) for k, v in rates.get('rates', {}).items()
                          if k.split('|')[0] in (('bitget',) if venue == 'bitget' else CROSSEX_EXCHANGES)]
                if values and None not in values and len(set(values)) == 1 and 0 <= values[0] < dec('0.02'):
                    fees[venue+'_taker'] = float(values[0])
        state, stop = meta.get('state'), self.stop_file.exists()
        halted = state in ('HALTING', 'HALTED')
        halt_reason = (reason(meta.get('halt_reason')) or stopped or state.lower()) if halted else None
        paused = halt_reason or ('STOP' if stop else stopped)
        if not paused and (not fresh or reconcile.get('risk') != 'RUN' or meta.get('flatten_requested')):
            paused = 'account_snapshot_stale' if not fresh else 'risk_stopped'
        if 'baseline_counts' in meta:
            ready, blacklisted = meta['baseline_counts']
        else:
            baselines = list((meta.get('baseline_status') or {}).values())
            ready = sum(s.get('ready') is True and number(s.get('latest_at')) is not None
                        and 0 <= now-number(s['latest_at']) <= 90 and 0 <= now-s['at'] <= 90 for s in baselines)
            blacklisted = sum(s.get('blocked') is True for s in baselines)
        cooling = sum(number(until) is not None and number(until) > now
                      for until in (meta.get('pair_cooldowns') or {}).values())
        current={k:r['default'] for k,r in SCHEMA.items()} | (meta.get('runtime_config') or {}).get('values',{})
        frozen=[p.get('config_at_open') or {} for p in active]
        risk={k:min(v.get(k,SCHEMA[k]['default']) for v in (frozen or [current])) for k in RISK_NAMES}
        refresh=meta.get('account_refresh') or {}
        captured=number(refresh.get('captured_at'))
        snapshot_age=now-captured if captured is not None else None
        snapshot_fresh=snapshot_age is not None and 0<=snapshot_age<=10
        income=meta.get('external_income') or {}
        caps = settings.effective_caps(current, config=self.config)
        reasons = [code for code, blocked in (
            ('account_snapshot_stale', not snapshot_fresh or not fresh),
            ('external_refresh_pending', income.get('reason') == 'external_refresh_pending'),
            ('risk_stopped', reconcile.get('risk') != 'RUN'),
            ('flatten_pending', meta.get('flatten_requested')),
            ('stop_locked', meta.get('stop_locks')),
            ('engine_halting', state == 'HALTING'), ('engine_halted', state == 'HALTED'),
        ) if blocked]
        if stopped and stopped not in reasons:
            reasons.append(stopped)
        proof_at=number(income.get('captured_at'))
        program_verified=(income.get('verified') is True and income.get('scope')=='program'
            and income.get('accounting_basis')=='own_fills_funding_marks'
            and proof_at is not None and 0<=now-proof_at<=10
            and income.get('snapshot_version')==meta.get('account_snapshot_version')
            and not meta.get('account_snapshot_error'))
        program_risk=dict(verified=program_verified,accounting_basis=income.get('accounting_basis'),
            ownership_mode='local_order_history',margin_scope='whole_account_cross_lower_bound',
            snapshot_version=income.get('snapshot_version'),captured_at=utc(proof_at),
            **{target:number(income.get(source)) if program_verified else None for target,source in
               (('daily_usd','program_daily'),('total_usd','program_total'),('upnl_usd','program_upnl'),
                ('funding_daily_usd','program_funding'),('funding_total_usd','program_funding_total'))})
        return dict(generated_at=utc(now), mode=('live' if meta['live_mode'] else 'shadow')
                    if isinstance(meta.get('live_mode'), bool) else self.mode,
                    halted=halted, halt_reason=halt_reason, stop_file=stop, opening_paused=stop, opening_paused_reason=paused,
                    auto_opening_paused=bool(meta.get('auto_opening_paused', False)),
                    manual_open_enabled=settings.manual_open_enabled(self.config),
                    manual_open_mode=settings.manual_open_mode(self.config, type('_MetaView', (), {'meta': staticmethod(meta.get)})()),
                    risk_stop_reasons=reasons,
                    caps=dict(self.caps, max_pairs=caps['effective_max_pairs'], open_pairs=len(active),
                              manual_max_open_pairs=caps['manual_max_open_pairs'],
                              total_open_usd=complete_sum(l['notional_usd'] for p in active for l in p['legs'])),
                    config_version=(meta.get('runtime_config') or {}).get('version',0),
                    program_risk=program_risk,
                    **({'watch_active_count': meta.get('watch_active_count', 0)}
                       if current.get('watch_window_seconds', 0) or meta.get('watch_active_count') else {}),
                    effective_risk_limits=risk,
                    equity_baseline_revision=meta.get('equity_baseline_revision',0),
                    account_snapshot=dict(captured_at=utc(captured),completed_at=utc(refresh.get('completed_at')),
                        age_seconds=snapshot_age,refresh_seconds=number(refresh.get('age_seconds')),fresh=snapshot_fresh),
                    liabilities=[dict(coin=text_field(r.get('coin')),exchange_type=text_field(r.get('exchange_type')),
                                      liability=number(r.get('liability'))) for r in meta.get('liabilities',[])],
                    stop_locks={reason(k):[text_field(v) for v in owners] for k,owners in meta.get('stop_locks',{}).items()},
                    accounts=accounts, today=dict(_totals(today), daily_loss_limit_usd=risk['daily_loss_stop_usd']),
                    total=dict(_totals(closed), total_loss_limit_usd=risk['total_loss_stop_usd']), fees=fees,
                    baseline_ready_pairs=ready,structural_spread_pairs=blacklisted,cooldown_pairs=cooling,
                    opening_skip_counts={r:meta.get('opening_skip_counts',{}).get(r,0) for r in SKIP_REASONS},
                    last_error=reason(events['ALERT'][1].get('reason')))
