"""Documented public OI; unsupported or unverifiable responses stay missing."""
import json
import math
from urllib.parse import urlencode

from tools.fill_sim.core import dec
from tools.fill_sim.exchanges import check_response, exact


def _no_dup_pairs(pairs):
    """严格 JSON object_pairs_hook：任一层级出现重复键一律抛 ValueError('duplicate_json_key')。"""
    obj = {}
    for k, v in pairs:
        if k in obj:
            raise ValueError('duplicate_json_key')
        obj[k] = v
    return obj


def decode_json_strict_no_dup(raw):
    """若输入为 bytes/bytearray/str，强制使用 _no_dup_pairs 解码；已解析对象原样返回。"""
    if isinstance(raw, (bytes, bytearray)):
        raw = raw.decode('utf-8')
    if isinstance(raw, str):
        return json.loads(raw, object_pairs_hook=_no_dup_pairs)
    return raw


class OIStaleError(ValueError):
    def __init__(self, reason, age_s):
        super().__init__(reason)
        self.age_s = age_s


BATCH_OI_URLS = {
    'gate': 'https://api.gateio.ws/api/v4/futures/usdt/tickers',
    'bybit': 'https://api.bybit.com/v5/market/tickers?category=linear',
    'okx': 'https://www.okx.com/api/v5/public/open-interest?instType=SWAP',
}

# S10 Bitget 批量 OI 路由（由 CROSSEX_BITGET_BATCH_OI 控制，不并入默认 BATCH_OI_URLS 避免影响基线）
BITGET_BATCH_OI_URL = 'https://api.bitget.com/api/v2/mix/market/tickers?productType=USDT-FUTURES'


def _strict_nonneg_decimal_str(raw):
    """仅接受非负有限十进制字符串（拒绝 bool/int/float/下划线/NaN/Inf/负值）。"""
    if type(raw) is not str:
        raise ValueError('oi_unit_unverified')
    text = raw.strip()
    if not text or '_' in text:
        raise ValueError('oi_unit_unverified')
    try:
        val = dec(text)
    except Exception:
        raise ValueError('oi_unit_unverified') from None
    if not val.is_finite() or val < 0:
        raise ValueError('oi_unit_unverified')
    return val


def _clamp_bitget_batch_ts(row, top_data, received_at):
    """双向时钟夹逼：abs(server_at - recv_at) <= 90 且 at = min(server_at, recv_at)。"""
    if received_at is None or isinstance(received_at, bool):
        raise ValueError('oi_missing')
    raw_ts = row.get('ts')
    if raw_ts is None:
        raw_ts = top_data.get('requestTime') if isinstance(top_data, dict) else None
    if raw_ts is None or isinstance(raw_ts, bool):
        raise ValueError('oi_missing')
    try:
        server_at = dec(raw_ts) / 1000
        recv_at = dec(received_at)
    except Exception:
        raise ValueError('oi_missing') from None
    if not server_at.is_finite() or not recv_at.is_finite() or server_at <= 0 or recv_at <= 0:
        raise ValueError('oi_missing')
    skew = abs(server_at - recv_at)
    if skew > 90:
        raise OIStaleError('oi_missing', skew)
    return min(server_at, recv_at)


def parse_bitget_batch_oi_payload(raw_or_data, symbols, received_at):
    """解析并校验 Bitget 批量 tickers OI 响应：
    - 整批异常（重复 JSON 键、code!='00000'、data 非 list 等）直接抛 ValueError 触发全回落；
    - 单符号重复/字段非法/时钟越界仅该符号跳过（由调用方回落逐合约抓取）。
    返回 (valid_map, bad_symbols)，valid_map: {symbol: (wrapped_data, qty_dec, clamped_at_dec)}。
    """
    data = decode_json_strict_no_dup(raw_or_data)
    if not isinstance(data, dict) or str(data.get('code')) != '00000':
        raise ValueError('oi_batch_malformed')
    rows = data.get('data')
    if not isinstance(rows, list):
        raise ValueError('oi_batch_malformed')
    selected = {}
    bad_symbols = set()
    for row in rows:
        if not isinstance(row, dict):
            raise ValueError('oi_batch_malformed')
        sym = row.get('symbol')
        if type(sym) is not str or not sym:
            continue
        if sym in symbols:
            if sym in selected:
                selected[sym] = None
                bad_symbols.add(sym)
            else:
                selected[sym] = row
    valid = {}
    for sym, row in selected.items():
        if row is None:
            continue
        try:
            qty = _strict_nonneg_decimal_str(row.get('holdingAmount'))
            clamped_at = _clamp_bitget_batch_ts(row, data, received_at)
            wrapped = {
                'code': '00000',
                'requestTime': data.get('requestTime'),
                'data': [row],
            }
            valid[sym] = (wrapped, qty, clamped_at)
        except (ValueError, KeyError, TypeError, ArithmeticError, OIStaleError):
            bad_symbols.add(sym)
    return valid, bad_symbols


def split_public_batch(ex, data, field, symbols):
    """限于订阅集合，重复身份整项丢弃，保留交易所状态和原始时钟。"""
    check_response(ex, data)
    rows = (data if isinstance(data, list) else data['result']['list'] if ex == 'bybit' else data['data'])
    selected = {}
    for row in rows:
        raw = row[field]
        if raw in symbols:
            selected[raw] = None if raw in selected else row
    for raw, row in selected.items():
        if row is None:
            continue
        if ex == 'bybit':
            yield raw, dict(data, result=dict(data['result'], list=[row]))
        elif ex in ('okx', 'bitget'):
            yield raw, dict(data, data=[row])
        else:
            yield raw, row


def record_oi_failure(failures, leg, market, stage, kind, error=None):
    """Append diagnostics without letting formatting or a collector affect admission."""
    if failures is None:
        return
    try:
        row = dict(leg=leg, exchange=market.exchange, raw_symbol=market.raw_symbol, stage=stage, kind=kind)
        if isinstance(error, OIStaleError):
            row['kind'] = 'stale'
            try:
                age = float(round(error.age_s, 1))
                if math.isfinite(age):
                    row['age_s'] = age
            except Exception:
                pass  # The parser already established staleness. The age is optional.
        elif error is not None:
            row['error'] = str(error)[:80]
        failures.append(row)
    except Exception:
        pass


def oi_urls(market):
    raw, ex = market.raw_symbol, market.exchange
    if ex == 'binance':
        return ['https://fapi.binance.com/fapi/v1/openInterest?'+urlencode(dict(symbol=raw)),
                'https://fapi.binance.com/fapi/v1/premiumIndex?'+urlencode(dict(symbol=raw))]
    if ex == 'bitget':
        return ['https://api.bitget.com/api/v2/mix/market/open-interest?'+urlencode(dict(symbol=raw, productType='USDT-FUTURES'))]
    if ex == 'bybit':
        return ['https://api.bybit.com/v5/market/open-interest?'+urlencode(dict(category='linear', symbol=raw, intervalTime='5min', limit=1))]
    if ex == 'okx':
        return ['https://www.okx.com/api/v5/public/open-interest?'+urlencode(dict(instType='SWAP', instId=raw))]
    if ex == 'gate':
        return ['https://api.gateio.ws/api/v4/futures/usdt/tickers?'+urlencode(dict(contract=raw))]
    return []  # No verified public Aster OI route or unit; do not guess one.


def is_oi_routed(market):
    return bool(oi_urls(market)) or market.exchange in ('hyperliquid', 'lighter')


def bybit_ticker_oi_url(market):
    return 'https://api.bybit.com/v5/market/tickers?'+urlencode(dict(category='linear', symbol=market.raw_symbol))


def _require_fresh(at, now):
    age = dec(now)-at
    if not 0 <= age <= 300:
        raise OIStaleError('oi_missing', age)


def check_gate_send_oi(instruments, interests, now, stage, bound_failures):
    """A fresh peer can satisfy size_plan on its own. Gate still needs its own fresh receipt."""
    for leg, instrument in enumerate(instruments):
        if instrument.market.exchange != 'gate':
            continue
        try:
            at = dec(interests[leg]['at'])
        except (IndexError, KeyError, TypeError, ValueError):
            raise ValueError('oi_missing') from None
        try:
            _require_fresh(at, now)
        except OIStaleError as error:
            try:
                failures = []
                record_oi_failure(failures, leg, instrument.market, stage, 'stale', error)
                if failures:
                    error.gate_oi_details = {'oi_failures': bound_failures(failures)}
            except Exception:
                pass  # Diagnostics cannot replace the send rejection.
            raise


def parse_oi(market, payloads, price, now, *, contract_size=None, received_at=None):
    """Gate uses the original receipt time and has no midpoint until a book is available."""
    ex, raw = market.exchange, market.raw_symbol
    data = payloads if ex == 'binance' else payloads[0]
    if ex != 'gate' or price is not None:
        price = dec(price)
        if price <= 0:
            raise ValueError('oi_price_invalid')
    evidence = {}
    source = None
    if ex == 'binance':
        try:
            live, mark = data
            live = exact([live], 'symbol', raw)
            mark = exact([mark], 'symbol', raw)
            quantity, at = dec(live['openInterest']), dec(live['time'])/1000
            mark_price, mark_at = dec(mark['markPrice']), dec(mark['time'])/1000
            value = quantity*mark_price
        except (ArithmeticError, AttributeError, KeyError, TypeError, ValueError):
            raise ValueError('oi_unit_unverified') from None
        if min(quantity, mark_price, value) <= 0:
            raise ValueError('oi_unit_unverified')
        mark_age = dec(now)-mark_at
        if not 0 <= mark_age <= 300:
            raise OIStaleError('oi_unit_unverified', mark_age)
        unit = 'native_base'
        evidence = dict(quantity=str(quantity), mark_price=str(mark_price), mark_at=str(mark_at), quote='USDT')
    elif ex == 'bitget':
        check_response(ex, data)
        if isinstance(data.get('data'), dict):
            row = exact(data['data']['openInterestList'], 'symbol', raw)
            value = dec(row['size'])*price
            at, unit = dec(data['data']['ts'])/1000, 'base'
            evidence = dict(quantity=row['size'], price=str(price), quote='USDT')
        elif isinstance(data.get('data'), list):
            # S10 Bitget 批量 tickers OI：严格校验唯一 symbol、非负十进制字符串 holdingAmount 与双向 ±90s 时钟夹逼
            rows = data['data']
            if len(rows) != 1 or not isinstance(rows[0], dict):
                raise ValueError('oi_v2_shape_required')
            row = exact(rows, 'symbol', raw)
            qty = _strict_nonneg_decimal_str(row.get('holdingAmount'))
            at = _clamp_bitget_batch_ts(row, data, received_at)
            value, unit = qty * price, 'base'
            source = BITGET_BATCH_OI_URL
            evidence = dict(quantity=row['holdingAmount'], price=str(price), quote='USDT', batch='tickers')
        else:
            raise ValueError('oi_v2_shape_required')
    elif ex == 'bybit':
        check_response(ex, data)
        result = data['result']
        if not isinstance(result, dict) or result.get('category') != 'linear':
            raise ValueError('oi_identity_mismatch')
        rows = result['list']
        if not isinstance(rows, list):
            raise ValueError('oi_ambiguous')
        if 'symbol' in result:
            if result['symbol'] != raw:
                raise ValueError('oi_identity_mismatch')
            if len(rows) != 1:
                raise ValueError('oi_ambiguous')
            row = rows[0]
            if not isinstance(row, dict) or 'timestamp' not in row:
                raise ValueError('oi_unit_unverified')
            value, at, unit = dec(row['openInterest'])*price, dec(row['timestamp'])/1000, 'base_both_sides'
            evidence = dict(quantity=row['openInterest'], price=str(price), quote='USDT')
        else:
            # 回退源：Bybit V5 linear tickers（元素含 symbol 且无 timestamp）
            if not rows or any(not isinstance(r, dict) or 'symbol' not in r or 'timestamp' in r for r in rows):
                raise ValueError('oi_identity_mismatch')
            row = exact(rows, 'symbol', raw)
            if received_at is None or data.get('time') is None or isinstance(data.get('time'), bool):
                raise ValueError('oi_missing')
            server_at = dec(data['time']) / 1000
            recv_at = dec(received_at)
            if server_at <= 0 or recv_at <= 0:
                raise ValueError('oi_missing')
            skew = abs(server_at - recv_at)
            if skew > 90:
                raise OIStaleError('oi_missing', skew)
            at = min(server_at, recv_at)
            try:
                if isinstance(row.get('openInterest'), bool):
                    raise ValueError
                qty = dec(row['openInterest'])
            except (KeyError, TypeError, ValueError):
                raise ValueError('oi_unit_unverified') from None
            if qty < 0:
                raise ValueError('oi_unit_unverified')
            value, unit = qty * price, 'base_both_sides'
            source = bybit_ticker_oi_url(market)
            evidence = dict(quantity=row['openInterest'], price=str(price), quote='USDT', fallback='tickers')
    elif ex == 'okx':
        check_response(ex, data)
        row = exact(data['data'], 'instId', raw)
        value, at, unit = dec(row['oiUsd']), dec(row['ts'])/1000, 'USD'
    elif ex == 'gate':
        if not isinstance(data, list) or len(data) != 1:
            raise ValueError('oi_ambiguous')
        row = data[0]
        if not isinstance(row, dict) or row.get('contract') != raw:
            raise ValueError('oi_identity_mismatch')
        try:
            total_size = dec(row['total_size'])
            multiplier = dec(row['quanto_multiplier'])
            mark_price = dec(row['mark_price'])
            catalog_size = dec(contract_size)
        except (KeyError, ValueError):
            raise ValueError('oi_unit_unverified') from None
        if total_size < 0 or multiplier <= 0 or mark_price <= 0 or multiplier != catalog_size:
            raise ValueError('oi_unit_unverified')
        if received_at is None:
            raise ValueError('oi_missing')
        value, at, unit = total_size*multiplier*mark_price, dec(received_at), 'USDT'
        evidence = dict(total_size=str(total_size), quanto_multiplier=str(multiplier), mark_price=str(mark_price))
        if price is not None:
            evidence['mark_vs_mid_bps'] = str(round((mark_price/price-1)*10000, 2))
    else:
        raise ValueError('oi_unit_unverified')
    if value < 0:
        raise ValueError('oi_missing')
    _require_fresh(at, now)
    return dict(market_key=market.key, usd=str(value), at=float(at), unit=unit, unit_verified=True,
                source=source or oi_urls(market)[0], evidence=evidence)
