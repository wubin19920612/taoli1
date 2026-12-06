"""Public market data via fill-sim's bounded transport, parsers and send scheduler."""
import time
import threading
from copy import deepcopy
from urllib.parse import urlencode
from tools.fill_sim.core import Market, dec
from tools.fill_sim.exchanges import endpoint, parse_spec, parse_book, exact, check_response
from tools.fill_sim.funding import funding_urls, parse_funding
from tools.fill_sim.network import PublicClient, Limiter
from tools.fill_sim.scheduler import RequestQueue, DaemonPool
from .policy import mapped_instrument
from .baseline import BATCH_URLS, FRESH_SECONDS, parse_tickers, supported_base
from .liquidity import VOLUME_URLS, parse_batch
from .universe import Universe, category, alias, PRE_IPO_BASES, COMMODITY_BASES
from .open_interest import OIStaleError, bybit_ticker_oi_url, oi_urls, parse_oi, record_oi_failure
from .external_fx import NATIVE_USD, spot_urls, parse_spot_quote, quote_band

OPENING_OI_TIMEOUT = 3
LIVE_FUNDING_TTL = 60
REST_FUNDING_TTL = 180
OI_DATA_ERRORS = (AttributeError, IndexError, KeyError, TypeError, ValueError, ArithmeticError)


class _DeferredBatchErrors(list):
    """OI requests job errors with the responses so it can validate every leg before publishing."""


class _PartialBatch(list):
    """Keep failed job types with the responses until OI has checked every timestamp."""

    def __init__(self, results, failed_jobs):
        super().__init__(results)
        self.failed_jobs = failed_jobs


def _extend_diagnostics(collector, rows):
    if collector is not None and rows:
        try:
            collector.extend(rows)
        except Exception:
            pass


def _publish_job_errors(errors, failed_jobs, count):
    if errors is not None:
        kinds = [None] * count
        for index, error_type in failed_jobs:
            kinds[index] = 'timeout' if issubclass(error_type, TimeoutError) else 'request_failed'
        _extend_diagnostics(errors, kinds)


RULES_URL='https://api.gateio.ws/api/v4/crossex/rule/symbols'
CATALOGS={
    'gate':'https://api.gateio.ws/api/v4/futures/usdt/contracts',
    'binance':'https://fapi.binance.com/fapi/v1/exchangeInfo',
    'aster':'https://fapi.asterdex.com/fapi/v3/exchangeInfo',
    'bybit':'https://api.bybit.com/v5/market/instruments-info?category=linear&limit=1000',
    'okx':'https://www.okx.com/api/v5/public/instruments?instType=SWAP',
    'bitget':'https://api.bitget.com/api/v2/mix/market/contracts?productType=USDT-FUTURES',
}


def parse_execution_book(market,spec,data,received_at):
    """All six documented perpetual depth endpoints supply an exchange clock.

    Do not turn a malformed response into the documented no-clock fallback.
    Keep fill-sim's parser/behaviour unchanged; these are execution requirements.
    """
    ex=market.exchange
    if ex in ('binance','aster'):
        stamp=data.get('T',data.get('E'))
    elif ex=='bybit':
        row=data['result']
        stamp=row.get('cts',row.get('ts'))
    elif ex=='gate':
        stamp=data.get('update',data.get('current'))
    else:
        row=data['data'][0] if ex=='okx' else data['data']
        stamp=row.get('ts')
    if stamp is None or dec(stamp)<=0:
        raise ValueError('book_exchange_time_missing')
    return parse_book(market,spec,data,received_at)


def native_rows(ex,data):
    if ex=='gate':
        return data
    if ex in ('binance','aster'):
        return data['symbols']
    if ex=='bybit':
        return data['result']['list']
    return data['data']


def native_instrument(ex,row,rules):
    raw=row['name' if ex=='gate' else 'instId' if ex=='okx' else 'symbol']
    market=Market.from_payload(dict(exchange=ex,market_type='future',raw_symbol=raw))
    if ex=='gate':
        data=row
        tick=row['order_price_round']
    elif ex in ('binance','aster'):
        data={'symbols':[row]}
        tick=exact(row['filters'],'filterType','PRICE_FILTER')['tickSize']
    elif ex=='bybit':
        data={'retCode':0,'result':{'list':[row]}}
        tick=row['priceFilter']['tickSize']
    elif ex=='okx':
        if row['instType']!='SWAP':
            raise ValueError('not_perpetual')
        data={'code':'0','data':[row]}
        tick=row['tickSz']
    else:
        if row.get('symbolType')!='perpetual':
            raise ValueError('not_perpetual')
        data={'code':'00000','data':[row]}
        tick=dec(row['priceEndStep'])*dec(10)**-int(row['pricePlace'])
    spec=parse_spec(market,data)
    # Reject every inferred rename / 1000x alias, preserving exact native identity.
    expected=(spec.base+'_USDT' if ex=='gate' else spec.base+'-USDT-SWAP' if ex=='okx' else spec.base+'USDT')
    if raw!=expected or dec(tick)<=0:
        raise ValueError('native_identity_mismatch')
    instrument = mapped_instrument(market,spec,tick,rules)
    instrument.category = category(ex, row)
    if ex=='okx':
        rule=row.get('ruleType')
        instrument.rule_type=rule if rule is None or isinstance(rule,str) and len(rule)<=64 else 'unknown'
    return instrument


def history_url(m,now):
    raw,ex=m.raw_symbol,m.exchange
    if ex in ('binance','aster'):
        root='https://fapi.binance.com/fapi/v1/' if ex=='binance' else 'https://fapi.asterdex.com/fapi/v3/'
        return root+'fundingRate?'+urlencode(dict(symbol=raw,startTime=int((now-172800)*1000),endTime=int(now*1000),limit=100 if ex=='binance' else 1000))
    if ex=='gate':
        return 'https://api.gateio.ws/api/v4/futures/usdt/funding_rate?'+urlencode(dict(contract=raw,limit=1000,**{'from':int(now-172800),'to':int(now)}))
    if ex=='bybit':
        return 'https://api.bybit.com/v5/market/funding/history?'+urlencode(dict(category='linear',symbol=raw,endTime=int(now*1000),limit=200))
    if ex=='okx':
        return 'https://www.okx.com/api/v5/public/funding-rate-history?'+urlencode(dict(instId=raw,limit=100))
    return 'https://api.bitget.com/api/v2/mix/market/history-fund-rate?'+urlencode(dict(symbol=raw,productType='USDT-FUTURES',pageSize=100,pageNo=1))


def settled_history(m, data, now):
    ex=m.exchange
    if ex not in ('gate','binance','aster'):
        check_response(ex,data)
    rows=data if isinstance(data,list) else data['result']['list'] if ex=='bybit' else data['data']
    entries={}
    for row in rows:
        if ex=='gate':
            ts,rate=dec(row['t']),dec(row['r'])
        else:
            field='fundingRateTimestamp' if ex=='bybit' else 'fundingTime'
            ts,rate=dec(row[field])/1000,dec(row['realizedRate' if ex=='okx' else 'fundingRate'])
            if ex=='okx' and row['instId']!=m.raw_symbol:
                raise ValueError('history_identity_mismatch')
            if ex in ('binance','aster') and row['symbol']!=m.raw_symbol:
                raise ValueError('history_identity_mismatch')
            if 'symbol' in row and row['symbol']!=m.raw_symbol:
                raise ValueError('history_identity_mismatch')
        if ts>dec(now)+5 or (ts in entries and entries[ts]!=rate):
            raise ValueError('history_invalid')
        entries[ts]=rate
    return tuple(sorted(entries.items()))


def funding_window(series, snapshot, now, captured):
    at = dec(now)
    times = [t for t, _ in series if t <= at]
    interval=dec(snapshot['interval'])
    # Need an anchor BEFORE the 24h window; no empty history / truncated-page pass.
    covered=bool(times and times[0]<=at-86400 and at-times[-1]<=interval+90)
    # 包含窗口左端之前最后一次结算，可检测左边界处的缺口。
    anchors = [t for t in times if t <= at-86400]
    relevant = [t for t in times if not anchors or t >= anchors[-1]]
    if any(b-a>interval+90 for a,b in zip(relevant,relevant[1:])):
        covered=False
    maximum=max([abs(v) for t,v in series if at-86400<=t<=at]+[abs(dec(snapshot['rate']))])
    return dict(snapshot,history_ok=covered,max_abs_24h=str(maximum),history_captured_at=captured)


def parse_history(m,data,snapshot,now):
    return funding_window(settled_history(m, data, now), snapshot, now, now)


def ticker_url(m):
    ex,raw=m.exchange,m.raw_symbol
    if ex in ('binance','aster'):
        root='https://fapi.binance.com/fapi/v1/' if ex=='binance' else 'https://fapi.asterdex.com/fapi/v3/'
        return root+'ticker/24hr?'+urlencode(dict(symbol=raw))
    if ex=='gate':
        return 'https://api.gateio.ws/api/v4/futures/usdt/tickers?'+urlencode(dict(contract=raw))
    if ex=='bybit':
        return 'https://api.bybit.com/v5/market/tickers?'+urlencode(dict(category='linear',symbol=raw))
    if ex=='okx':
        return 'https://www.okx.com/api/v5/market/ticker?'+urlencode(dict(instId=raw))
    return 'https://api.bitget.com/api/v2/mix/market/ticker?'+urlencode(dict(symbol=raw,productType='USDT-FUTURES'))


def turnover(m,data):
    ex=m.exchange
    if ex=='gate':
        return str(dec(exact(data,'contract',m.raw_symbol)['volume_24h_quote']))
    check_response(ex,data)
    if ex in ('binance','aster'):
        return str(dec(exact([data],'symbol',m.raw_symbol)['quoteVolume']))
    if ex=='bybit':
        return str(dec(exact(data['result']['list'],'symbol',m.raw_symbol)['turnover24h']))
    if ex=='bitget':
        return str(dec(exact(data['data'],'symbol',m.raw_symbol)['usdtVolume']))
    row=exact(data['data'],'instId',m.raw_symbol)
    # OKX reports base volume: daily low gives a conservative USD lower bound.
    low=dec(row['low24h'])
    if low<=0:
        raise ValueError('turnover_unknown')
    return str(dec(row['volCcy24h'])*low)


class MarketData:
    def __init__(self,store,clock=time.time,client=None):
        self.store,self.clock=store,clock
        self.client=client or PublicClient(Limiter(state=store.meta('public_limiter'),opening_book_reserve=True))
        self.queue=RequestQueue(self.client,clock)
        self.pool=DaemonPool(max_workers=4,thread_name_prefix='exec-public')
        # Only opening depth uses these workers. Both queues admit through the same limiter.
        self.opening_queue=RequestQueue(self.client,clock,record_timing=True)
        self.opening_pool=DaemonPool(max_workers=2,thread_name_prefix='exec-opening-book')
        self.mapping={}
        self.catalog_errors={}
        self._pump_lock=threading.Lock()
        self._mapping_lock=threading.Lock()
        self._fx_lock=threading.Lock()
        self._fx_cache={}
        self._funding_lock=threading.Lock()
        self._funding_info_cache={}
        self._current_rates = {}
        self._settlements = {}
        self._funding_versions = {}
        self.closed=False

    def close(self):
        with self.store.lock, self._mapping_lock:
            self.closed=True
            self.store.set_meta('public_limiter',self.client.limiter.snapshot())
        with self._pump_lock:
            self.queue.close()
            self.opening_queue.close()
            self.pool.shutdown(wait=False)
            self.opening_pool.shutdown(wait=False)

    def batch(self,items,priority=1,partial=False,*,opening_books=False,timings=None,deadline=None,errors=None):
        """Optional errors follow job order, with None for a successful result."""
        failed_jobs = []
        queue,pool=(self.opening_queue,self.opening_pool) if opening_books else (self.queue,self.pool)
        with queue.lock:
            jobs=[queue.submit(ex,url,priority,convert,opening_book=opening_books) for ex,url,convert in items]
        if deadline is None:
            deadline=time.monotonic()+10
        while not all(j.done() for j in jobs) and time.monotonic()<deadline:
            with self._pump_lock:
                queue.pump(pool)
            time.sleep(.01)
        results=[]
        for j in jobs:
            try:
                if not j.done():
                    j.cancel()
                    raise TimeoutError('public_deadline')
                results.append(j.result())
            except Exception as error:
                if errors is not None:
                    failed_jobs.append((len(results), type(error)))
                if not partial:
                    _publish_job_errors(errors, failed_jobs, len(results)+1)
                    raise ValueError('public_data_unavailable') from None
                results.append(None)
            if opening_books and timings is not None:
                # A running send can complete while the batch is returning at its deadline.
                returned,sent=j.returned_at,j.sent_at
                timings.append(dict(queue_wait_ms=None if sent is None else round((sent-j.queued_at)*1000,1),
                                    wire_ms=None if returned is None else round((returned-sent)*1000,1),
                                    limiter_blocked=j.limiter_blocked))
        if type(errors) is _DeferredBatchErrors:
            return _PartialBatch(results, failed_jobs) if failed_jobs else results
        _publish_job_errors(errors, failed_jobs, len(results))
        return results

    def fetch(self,ex,url,priority=1):
        return self.batch([(ex,url,None)],priority=priority)[0]

    def spot_fx(self,currencies):
        """Account worker only; same public GET queue, pool and venue quotas.

        Cache at most 30s and never past the oldest exchange timestamp + 60s.
        Failed refreshes replace cached evidence, never renew its timestamps.
        No I/O happens at the final send barrier.
        """
        result={}
        with self._fx_lock:
            for coin in sorted(set(currencies)-NATIVE_USD):
                cached=self._fx_cache.get(coin)
                if cached and 0<=self.clock()-cached['at']<30:
                    try:
                        quote_band(coin,cached['rows'],self.clock())
                        result[coin]=deepcopy(cached['rows'])
                        continue
                    except (ValueError,KeyError,TypeError,ArithmeticError):
                        pass
                items=[(ex,url,lambda data,ex=ex,coin=coin:parse_spot_quote(ex,coin,data,self.clock()))
                       for ex,url in spot_urls(coin)]
                rows=[row for row in self.batch(items,priority=0,partial=True) if row is not None]
                self._fx_cache[coin]=dict(at=self.clock(),rows=rows)
                result[coin]=deepcopy(rows)
        return result

    def bootstrap(self,bases=()):
        try:
            rules=self.fetch('gate',RULES_URL,priority=2)
        except Exception:
            rules=None
        if isinstance(rules,list):
            # Preserve the full raw CrossEx directory, including non-tradable
            # Hyperliquid DEX contracts used only for external ownership.
            with self.store.lock:
                if not self.closed:
                    self.store.set_meta('external_catalog',dict(at=self.clock(),rules=rules))
        mapped=dict(self.mapping)
        errors={}
        for ex,url in CATALOGS.items():
            if self.closed:
                return self.mapping
            venue={}
            ambiguous=set()
            try:
                if rules is None and ex!='bitget':
                    raise ValueError('crossex_rules_unavailable')
                data=self.fetch(ex,url,priority=2)
                pages=0
                while True:
                    for row in native_rows(ex,data):
                        try:
                            i=native_instrument(ex,row,rules)
                            if i.market.market_type == 'future':
                                if i.market.key in venue or i.market.key in ambiguous:
                                    ambiguous.add(i.market.key)
                                    venue.pop(i.market.key,None)
                                    continue
                                venue[i.market.key]=i
                        except (ValueError,KeyError,TypeError):
                            continue
                    cursor=data.get('result',{}).get('nextPageCursor') if ex=='bybit' else None
                    if not cursor:
                        break
                    pages+=1
                    if pages>=10:
                        raise ValueError('catalog_pagination_incomplete')
                    data=self.fetch(ex,url+'&'+urlencode(dict(cursor=cursor)),priority=2)
            except Exception:
                venue={}
                errors[ex]='catalog_unavailable'
            mapped={k:i for k,i in mapped.items() if i.market.exchange!=ex}
            mapped.update(venue)
            self.publish_mapping(mapped,errors)
        return mapped

    def publish_mapping(self,mapped,errors):
        with self.store.lock, self._mapping_lock:
            if not self.closed:
                self.mapping=dict(mapped)
                self.catalog_errors=dict(errors)
                self.store.set_meta('mapping',dict(at=self.clock(),errors=errors,
                                                   instruments={k:v.dump() for k,v in self.mapping.items()}))

    def books(self,instruments):
        return self._books(instruments,parse_book)

    def opening_books(self,instruments,*,timings=None,deadline=None):
        options = {} if deadline is None else {'deadline': deadline}
        return self._books(instruments,parse_execution_book,opening_books=True,timings=timings,**options)

    def _books(self,instruments,parser,**batch_options):
        return self.batch([(i.market.exchange,endpoint(i.market,'depth').replace('/fapi/v1/','/fapi/v3/')
                            if i.market.exchange=='aster' else endpoint(i.market,'depth'),
                            lambda d,i=i:parser(i.market,i.spec,d,self.clock())) for i in instruments],
                          priority=0,partial=True,**batch_options)

    def baseline_quotes(self,bases):
        if not bases:
            return {}
        results=self.batch([(ex,url,lambda data,ex=ex:parse_tickers(ex,data,bases,self.clock()))
                            for ex,url in BATCH_URLS.items()],priority=2,partial=True)
        return {ex:rows for ex,rows in zip(BATCH_URLS,results) if rows is not None}

    def _cached_funding_info(self, ex, now):
        with self._funding_lock:
            entry = self._funding_info_cache.get(ex)
            if entry is not None and 0 <= now - entry['at'] < 60:
                return deepcopy(entry['data'])
            return None

    def _store_funding_info(self, ex, info, captured_at):
        _validate_funding_info(ex, info)
        with self._funding_lock:
            existing = self._funding_info_cache.get(ex)
            if (0 <= self.clock() - captured_at < 60
                    and (existing is None or captured_at >= existing['at'])):
                self._funding_info_cache[ex] = dict(at=captured_at, data=deepcopy(info))

    def _cached_binance_funding_info(self, now):
        return self._cached_funding_info('binance', now)

    def _store_binance_funding_info(self, info, captured_at):
        self._store_funding_info('binance', info, captured_at)

    def _fetch_funding(self, instruments, *, include_history, priority):
        instruments = tuple(instruments)
        if not instruments:
            return []
        now = self.clock()
        cached_binance = (self._cached_binance_funding_info(now)
                          if any(i.market.exchange == 'binance' and i.market.market_type != 'spot'
                                 for i in instruments) else None)

        def stamped(data):
            return data, self.clock()

        items = []
        plans = []
        binance_info_slot = None
        for i in instruments:
            m = i.market
            urls = funding_urls(m)
            if not urls:
                plans.append((m, None, None, None, None))
                continue
            primary_slot = len(items)
            items.append((m.exchange, urls[0], stamped))
            info_slot = None
            cached_info = None
            if len(urls) > 1:
                if m.exchange == 'binance':
                    if cached_binance is not None:
                        cached_info = cached_binance
                    else:
                        if binance_info_slot is None:
                            binance_info_slot = len(items)
                            items.append((m.exchange, urls[1], stamped))
                        info_slot = binance_info_slot
                else:
                    info_slot = len(items)
                    items.append((m.exchange, urls[1], stamped))
            hist_slot = None
            if include_history:
                hist_slot = len(items)
                items.append((m.exchange, history_url(m, now), stamped))
            plans.append((m, primary_slot, info_slot, cached_info, hist_slot))
        responses = self.batch(items, priority=priority) if items else []
        results = []
        stored_binance_info = False
        for m, primary_slot, info_slot, cached_info, hist_slot in plans:
            if primary_slot is None:
                results.append(parse_funding(m, None, self.clock(), None))
                continue
            primary_data, primary_at = _unpack_stamped(responses[primary_slot], self.clock())
            info_data = cached_info
            info_at = None
            if info_slot is not None:
                info_data, info_at = _unpack_stamped(responses[info_slot], self.clock())
                if m.exchange == 'binance':
                    _validate_binance_funding_info(info_data)
            snapshot = parse_funding(m, primary_data, primary_at, info_data)
            if m.exchange == 'binance' and info_slot is not None and not stored_binance_info:
                self._store_binance_funding_info(info_data, info_at)
                stored_binance_info = True
            with self._funding_lock:
                if primary_at >= self._current_rates.get(m.key, {}).get('captured_at', 0):
                    self._current_rates[m.key] = snapshot
                    self._funding_versions[m.key] = self._funding_versions.get(m.key, 0) + 1
            if include_history:
                hist_data, hist_at = _unpack_stamped(responses[hist_slot], self.clock())
                series = settled_history(m, hist_data, hist_at)
                self._publish_settlements(m.key, hist_at, snapshot['next'], series)
                results.append(funding_window(series, snapshot, hist_at, hist_at))
            else:
                results.append(snapshot)
        return results

    def _publish_settlements(self, key, at, next_funding, series):
        with self._funding_lock:
            if at >= self._settlements.get(key, (0,))[0]:
                self._settlements[key] = at, min(at + 1800, next_funding - 5), series
                self._funding_versions[key] = self._funding_versions.get(key, 0) + 1

    def phase3_funding(self, instruments, now, *, cache_only=False, current_ttl=LIVE_FUNDING_TTL):
        """Keep raw settlements independent of the shorter-lived current quote."""
        with self._funding_lock:
            current = dict(self._current_rates)
            history = dict(self._settlements)
        missing = [i for i in instruments if i.market.key not in current or
                   not 0 <= now - current[i.market.key]['captured_at'] < current_ttl or
                   current[i.market.key]['next'] <= now + 5]
        if missing and not cache_only:
            self.current_funding(missing)
            with self._funding_lock:
                current = dict(self._current_rates)
        for inst in instruments:
            key = inst.market.key
            entry = history.get(key)
            if entry and entry[0] <= now < entry[1]:
                continue
            if cache_only or key not in current:
                raise ValueError('funding_unavailable')
            data = self.fetch(inst.market.exchange, history_url(inst.market, now))
            at = self.clock()
            self._publish_settlements(key, at, current[key]['next'], settled_history(inst.market, data, at))
        if not cache_only:
            now = self.clock()
        with self._funding_lock:
            rows = []
            for inst in instruments:
                key = inst.market.key
                snap = self._current_rates.get(key)
                entry = self._settlements.get(key)
                if (not snap or not entry or not 0 <= now - snap['captured_at'] < current_ttl
                        or not entry[0] <= now < min(entry[1], snap['next'] - 5)):
                    raise ValueError('funding_unavailable')
                rows.append(dict(funding_window(entry[2], snap, now, entry[0]),
                                 funding_generation=self._funding_versions[key]))
            return rows

    def funding(self,instruments):
        return self._fetch_funding(instruments, include_history=True, priority=1)

    def current_funding(self,instruments):
        return self._fetch_funding(instruments, include_history=False, priority=0)

    def _ticker_rows(self, instruments):
        lookup = getattr(self.store, 'market_tickers', None)
        if lookup is not None:
            return lookup([i.market.key for i in instruments])
        return self.store.meta('market_tickers', {}) or {}

    def turnovers(self,instruments):
        rows=self._ticker_rows(instruments)
        if any(i.market.key not in rows or not 0<=self.clock()-rows[i.market.key]['at']<=300 for i in instruments):
            try:
                rows=self.refresh_tickers()
            except Exception:
                raise ValueError('volume_unknown') from None
        return self.cached_turnovers(instruments)

    def cached_turnovers(self,instruments):
        """Final release may only inspect already-published public observations."""
        rows=self._ticker_rows(instruments)
        try:
            if any(not 0<=self.clock()-rows[i.market.key]['at']<=300 for i in instruments):
                raise ValueError('volume_unknown')
            return [rows[i.market.key]['volume'] for i in instruments]
        except (KeyError,TypeError,ValueError):
            raise ValueError('volume_unknown') from None

    def refresh_tickers(self):
        started=self.clock()
        items=[(ex,url,None) for ex,url in VOLUME_URLS.items()]
        items += [(ex,BATCH_URLS[ex],None) for ex in ('binance','aster')]
        results=self.batch(items,priority=2,partial=True)
        received=self.clock()
        volumes=dict(zip(VOLUME_URLS,results[:6]))
        quotes=dict(zip(('binance','aster'),results[6:]))
        rows={}
        for ex,data in volumes.items():
            if data is None:
                continue
            try:
                rows.update(parse_batch(ex,data,tuple(self.mapping.values()),received,quotes.get(ex)))
            except (ValueError,KeyError,TypeError):
                continue
        if not 0<=self.clock()-started<=20:
            rows={}
        self.store.set_meta('market_tickers',rows)
        Universe(self.store,self.clock).discover()
        return rows

    def sample_quotes(self,minimum):
        rows=self.refresh_tickers()
        universe=Universe(self.store,self.clock)
        confirmed={}
        for mapping in universe.mappings():
            if mapping['status']=='confirmed':
                for leg in mapping['legs']:
                    confirmed[leg['market_key']]=(mapping['base'],dec(leg['quantity_multiplier']))
        candidates={}
        decisions=universe._decisions()
        for key,row in rows.items():
            i=self.mapping.get(key)
            if (i is None or i.trading_blocked or i.category in ('pre_ipo','commodity')
                    or alias(i.spec.base)[0] in PRE_IPO_BASES|COMMODITY_BASES
                    or not 0<=self.clock()-row['at']<=FRESH_SECONDS
                    or decisions.get(i.spec.base,{}).get('category') in ('pre_ipo','commodity')):
                continue
            base,multiplier=confirmed.get(key,(i.spec.base,dec(1)))
            if not supported_base(base):
                continue
            candidates.setdefault(base,[]).append((i.market.exchange,row,multiplier))
        bases=tuple(sorted(base for base,values in candidates.items()
                           if any(dec(row['volume'])>=dec(minimum) for _,row,_ in values)))
        mids={}
        for base in bases:
            seen=set()
            for ex,row,multiplier in candidates[base]:
                # Multiple native contracts for one base/venue are ambiguous.
                if ex in seen:
                    mids.get(ex,{}).pop(base,None)
                    continue
                seen.add(ex)
                mids.setdefault(ex,{})[base]=str(dec(row['mid'])/multiplier)
        return mids,bases

    def open_interest_payloads(self,instruments,*,timeout=OPENING_OI_TIMEOUT,failures=None):
        """Fetch OI in leg order. Each Gate ticker carries its own local receipt time."""
        deadline=time.monotonic()+timeout

        def received(data):
            # A running transport can return just after the batch deadline.
            if time.monotonic() >= deadline:
                raise TimeoutError('public_deadline')
            return data

        def gate_received(data):
            return received(data), self.clock()

        results=[]
        items=[]
        routed_legs=[]
        for n,i in enumerate(instruments):
            results.append([])
            urls=oi_urls(i.market)
            if urls:
                start=len(items)
                convert=gate_received if i.market.exchange=='gate' else received
                items.extend((i.market.exchange,url,convert) for url in urls)
                routed_legs.append((n,i,slice(start,len(items))))
        if not items:
            return results
        errors = _DeferredBatchErrors() if failures is not None else None
        pending = []
        bybit_fallbacks = []
        try:
            responses=self.batch(items,priority=1,partial=True,deadline=deadline,errors=errors)
        except Exception:
            if failures is not None:
                rows = []
                for n, instrument, _ in routed_legs:
                    record_oi_failure(rows, n, instrument.market, 'payload', 'request_failed')
                _extend_diagnostics(failures, rows)
            return results
        for n,instrument,span in routed_legs:
            market=instrument.market
            raw=responses[span]
            if len(raw) != span.stop-span.start or any(row is None for row in raw):
                if failures is not None:
                    pending.append((n, market, errors, span, None))
                continue
            try:
                _parse_instrument_oi(instrument,raw,None,self.clock())
            except OI_DATA_ERRORS as error:
                if isinstance(error, OIStaleError) and market.exchange == 'bybit' and time.monotonic() < deadline:
                    bybit_fallbacks.append((n, instrument))
                    continue
                if failures is not None:
                    pending.append((n, market, errors, span, error))
                continue
            results[n]=raw
        fb_responses = None
        fb_errors = None
        if bybit_fallbacks:
            # Bybit 5m 换桶过期时在剩余 deadline 内并发回退 V5 linear tickers，保留原始接收时刻
            fb_items = [(inst.market.exchange, bybit_ticker_oi_url(inst.market), gate_received)
                        for _, inst in bybit_fallbacks]
            fb_errors = _DeferredBatchErrors() if failures is not None else None
            try:
                fb_responses = self.batch(fb_items, priority=1, partial=True, deadline=deadline, errors=fb_errors)
            except Exception as exc:
                if failures is not None:
                    kind_err = TimeoutError('public_deadline') if isinstance(exc, TimeoutError) else None
                    for n, inst in bybit_fallbacks:
                        pending.append((n, inst.market, None, slice(0, 0), kind_err))
            else:
                for idx, (n, inst) in enumerate(bybit_fallbacks):
                    fb_span = slice(idx, idx + 1)
                    fb_raw = fb_responses[fb_span]
                    if len(fb_raw) != 1 or fb_raw[0] is None:
                        if failures is not None:
                            pending.append((n, inst.market, fb_errors, fb_span, None))
                        continue
                    try:
                        _parse_instrument_oi(inst, fb_raw, None, self.clock())
                    except OI_DATA_ERRORS as fb_error:
                        if failures is not None:
                            pending.append((n, inst.market, fb_errors, fb_span, fb_error))
                        continue
                    results[n] = fb_raw
        if pending:
            if isinstance(responses, _PartialBatch):
                _publish_job_errors(errors, responses.failed_jobs, len(responses))
            if isinstance(fb_responses, _PartialBatch):
                _publish_job_errors(fb_errors, fb_responses.failed_jobs, len(fb_responses))
            pending.sort(key=lambda item: item[0])
            rows = []
            for n, market, batch_errors, span, error in pending:
                kind = 'parse_invalid'
                if error is None:
                    kind = ('timeout' if batch_errors is not None and 'timeout' in batch_errors[span]
                            else 'request_failed')
                elif batch_errors is None and isinstance(error, TimeoutError):
                    kind, error = 'timeout', None
                record_oi_failure(rows, n, market, 'payload', kind, error)
            _extend_diagnostics(failures, rows)
        return results

    def open_interests(self,instruments,books):
        payloads=self.open_interest_payloads(instruments,timeout=10)
        return value_open_interests(instruments,books,payloads,self.clock())


def _validate_funding_info(ex, info):
    check_response(ex, info)
    if not isinstance(info, list) or any(not isinstance(row, dict) for row in info):
        raise ValueError('funding_interval_unavailable')


def _validate_binance_funding_info(info):
    _validate_funding_info('binance', info)


def _unpack_stamped(item, fallback_now):
    if isinstance(item, tuple) and len(item) == 2:
        return item
    return item, fallback_now


def _parse_instrument_oi(instrument, payloads, price, now):
    market = instrument.market
    if market.exchange == 'gate':
        tickers, received_at = payloads[0]
        spec = getattr(instrument, 'spec', None)
        return parse_oi(market, [tickers], price, now, received_at=received_at,
                        contract_size=getattr(spec, 'contract_size', None))
    if market.exchange == 'bybit' and isinstance(payloads[0], tuple):
        if len(payloads) != 1:
            raise ValueError('oi_ambiguous')
        ticker_data, received_at = payloads[0]
        return parse_oi(market, [ticker_data], 1 if price is None else price, now, received_at=received_at)
    # A unit price validates base quantities before a book is available.
    return parse_oi(market, payloads, 1 if price is None else price, now)


def value_open_interests(instruments,books,payloads,now,*,failures=None,routed_legs=None):
    """Value already-fetched OI against this attempt's common-unit books."""
    results=[]
    pending = []
    for n,(i,book,leg) in enumerate(zip(instruments,books,payloads)):
        try:
            # Convert the common midpoint back to the venue's native denomination.
            price=(dec(book.bids[0][0])+dec(book.asks[0][0]))/2*i.multiplier
            results.append(_parse_instrument_oi(i,leg,price,now))
        except OI_DATA_ERRORS as error:
            results.append(None)
            if failures is not None:
                pending.append((n, i, error))
    if pending:
        rows = []
        for n, i, error in pending:
            try:
                market = i.market
                routed = oi_urls(market) if routed_legs is None else n in routed_legs
                if routed:
                    record_oi_failure(rows, n, market, 'value', 'parse_invalid', error)
            except Exception:
                pass
        _extend_diagnostics(failures, rows)
    return results
