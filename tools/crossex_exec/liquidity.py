"""Batch 24h turnover, separate from best-bid/ask observations when required."""
from tools.fill_sim.core import dec
from tools.fill_sim.exchanges import check_response


VOLUME_URLS = {
    'binance': 'https://fapi.binance.com/fapi/v1/ticker/24hr',
    'aster': 'https://fapi.asterdex.com/fapi/v3/ticker/24hr',
    'bitget': 'https://api.bitget.com/api/v2/mix/market/tickers?productType=USDT-FUTURES',
    'bybit': 'https://api.bybit.com/v5/market/tickers?category=linear',
    'okx': 'https://www.okx.com/api/v5/market/tickers?instType=SWAP',
    'gate': 'https://api.gateio.ws/api/v4/futures/usdt/tickers',
}


def batch_rows(ex, data):
    check_response(ex, data)
    if ex == 'bybit':
        if data['result']['category'] != 'linear':
            raise ValueError('volume_category_invalid')
        return data['result']['list']
    return data if ex in ('binance', 'aster', 'gate') else data['data']


def _record_quote_obs(observations, identity, bid, ask, quote_ts, now):
    if observations is None:
        return
    try:
        now_d = dec(now)
        if not (0 < bid <= ask and quote_ts.is_finite() and now_d.is_finite() and 0 < quote_ts <= now_d):
            observations[identity] = dict(status='invalid')
            return
        if now_d - quote_ts <= dec(90):
            observations[identity] = dict(status='fresh_quote', quote_at=float(quote_ts), mid=str((bid + ask) / 2))
        else:
            observations[identity] = dict(status='stale_quote', quote_at=float(quote_ts))
    except (ValueError, KeyError, TypeError, ArithmeticError):
        observations[identity] = dict(status='invalid')


def parse_batch(ex, data, instruments, now, bbo=None, *, observations=None):
    rows = batch_rows(ex, data)
    if not isinstance(rows, (list, tuple)):
        if observations is not None:
            observations[f'__batch_invalid__:{ex}'] = dict(status='invalid')
        return {}
    names = {i.market.raw_symbol: i for i in instruments if i.market.exchange == ex}
    key = 'contract' if ex == 'gate' else 'instId' if ex == 'okx' else 'symbol'
    seen, result = set(), {}
    quotes = {}
    ambiguous = set()
    bbo_batch_valid = isinstance(bbo, (list, tuple)) if ex in ('binance', 'aster') else True
    if ex in ('binance', 'aster') and bbo_batch_valid:
        for row in bbo:
            if not isinstance(row, dict) or not isinstance(row.get('symbol'), str) or not row['symbol']:
                bbo_batch_valid = False
                continue
            raw = row['symbol']
            if raw in quotes:
                ambiguous.add(raw)
            quotes[raw] = row
    if observations is not None:
        if ex in ('binance', 'aster') and not bbo_batch_valid:
            # 畸形 BBO 批次禁止向任何合约提供“缺行即静默”证明。
            observations[f'__batch_invalid__:{ex}'] = dict(status='invalid')
        for raw in ambiguous:
            if raw in names:
                observations[names[raw].market.key] = dict(status='invalid')
    rows_batch_valid = True
    for row in rows:
        if not isinstance(row, dict) or not isinstance(row.get(key), str) or not row[key]:
            rows_batch_valid = False
            continue
        raw = row[key]
        if raw not in names:
            continue
        identity = names[raw].market.key
        if raw in ambiguous:
            if observations is not None:
                observations[identity] = dict(status='invalid')
            continue
        if raw in seen:
            result.pop(identity, None)
            if observations is not None:
                observations[identity] = dict(status='invalid')
            continue
        seen.add(raw)
        try:
            if ex in ('binance', 'aster'):
                quote = quotes.get(raw)
                if quote is None:
                    if observations is not None:
                        observations[identity] = dict(
                            status='missing_quote' if (bbo_batch_valid and rows_batch_valid) else 'invalid'
                        )
                    continue
                bid, ask = dec(quote['bidPrice']), dec(quote['askPrice'])
                quote_ts = dec(quote['time'])/1000
                _record_quote_obs(observations, identity, bid, ask, quote_ts, now)
                volume = dec(row['quoteVolume'])
                times = [dec(row['closeTime'])/1000, quote_ts]
            elif ex == 'bitget':
                bid, ask = dec(row['bidPr']), dec(row['askPr'])
                quote_ts = dec(row['ts'])/1000
                _record_quote_obs(observations, identity, bid, ask, quote_ts, now)
                volume = dec(row['usdtVolume'])
                times = [quote_ts]
            elif ex == 'bybit':
                bid, ask = dec(row['bid1Price']), dec(row['ask1Price'])
                quote_ts = dec(data['time'])/1000
                _record_quote_obs(observations, identity, bid, ask, quote_ts, now)
                volume = dec(row['turnover24h'])
                times = [quote_ts]
            elif ex == 'okx':
                if row['instType'] != 'SWAP' or dec(row['low24h']) <= 0:
                    if observations is not None:
                        observations[identity] = dict(status='invalid')
                    continue
                bid, ask = dec(row['bidPx']), dec(row['askPx'])
                quote_ts = dec(row['ts'])/1000
                _record_quote_obs(observations, identity, bid, ask, quote_ts, now)
                volume = dec(row['volCcy24h'])*dec(row['low24h'])
                times = [quote_ts]
            else:
                bid, ask = dec(row['highest_bid']), dec(row['lowest_ask'])
                quote_ts = dec(now)
                _record_quote_obs(observations, identity, bid, ask, quote_ts, now)
                volume = dec(row['volume_24h_quote'])
                times = [quote_ts]  # Gate batch ticker has no per-row server clock.
            if volume < 0 or not 0 < bid <= ask or any(not 0 <= dec(now)-t <= 300 for t in times):
                continue
            result[identity] = dict(mid=str((bid+ask)/2), volume=str(volume), at=float(min([dec(now)]+times)),
                quote_at=float(min(dec(now), quote_ts)),
                received_at=now, volume_basis='base_times_low24h_lower_bound' if ex == 'okx' else 'quote_volume',
                quote='USDT', market_key=identity)
        except (ValueError, KeyError, TypeError, ArithmeticError):
            if observations is not None and identity not in observations:
                observations[identity] = dict(status='invalid')
            continue
    if observations is not None and not rows_batch_valid:
        observations[f'__batch_invalid__:{ex}'] = dict(status='invalid')
    if observations is not None and ex in ('binance', 'aster') and bbo_batch_valid:
        for raw, quote in quotes.items():
            if raw not in names or raw in ambiguous:
                continue
            identity = names[raw].market.key
            if identity in observations:
                continue
            try:
                bid, ask = dec(quote['bidPrice']), dec(quote['askPrice'])
                quote_ts = dec(quote['time'])/1000
                _record_quote_obs(observations, identity, bid, ask, quote_ts, now)
            except (ValueError, KeyError, TypeError, ArithmeticError):
                observations[identity] = dict(status='invalid')
    return result
