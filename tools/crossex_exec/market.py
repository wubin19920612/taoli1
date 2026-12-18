"""Public market data via fill-sim's bounded transport, parsers and send scheduler."""
from collections import deque
from contextlib import contextmanager
from copy import deepcopy
from email.utils import parsedate_to_datetime
import http.client
import json
import math
import ssl
import time
import threading
from urllib.error import HTTPError
from urllib.parse import urlencode, urlsplit
from ._parse import (shared_public_ssl_context,
                     stage3c_perf_fast_path_enabled, stage3d_perf_fast_path_enabled)
from tools.fill_sim.core import Market, dec
from tools.fill_sim.exchanges import endpoint, parse_spec, parse_book, exact, check_response
from tools.fill_sim.funding import funding_urls, parse_funding
from tools.fill_sim.network import (DNS_RESOLVER, DeadlineSocket, Limiter, PublicClient,
                                    connect_addresses, get_json as _fill_sim_get_json,
                                    remaining_timeout)
from tools.fill_sim.scheduler import RequestQueue, DaemonPool
from .policy import mapped_instrument
from .baseline import BATCH_URLS, FRESH_SECONDS, parse_tickers, supported_base
from .liquidity import VOLUME_URLS, parse_batch
from .universe import Universe, category, alias, PRE_IPO_BASES, COMMODITY_BASES
from .open_interest import (OIStaleError, _require_fresh, bybit_ticker_oi_url,
                            decode_json_strict_no_dup, is_oi_routed, oi_urls, parse_oi,
                            record_oi_failure)
from .external_fx import NATIVE_USD, spot_urls, parse_spot_quote, quote_band
from .hl_public import (HL_INFO_URL, hl_catalog_instruments, hl_current_funding_snapshot,
                        hl_funding_history_payload, hl_l2_book_payload, hl_meta_and_ctxs_payload,
                        hl_open_interest_record, hl_ticker_quotes, parse_hl_funding_history,
                        parse_hl_l2_book, parse_hl_meta_and_ctxs)
from .lighter_public import (LIGHTER_FUNDING_RATES_URL, LIGHTER_FUNDINGS_HISTORY_URL,
                             LIGHTER_ORDER_BOOK_DETAILS_URL, LighterWafCircuitBreaker,
                             forbid_lighter_rest_book_for_open, lighter_catalog_instruments,
                             lighter_open_interest_record, lighter_ticker_quotes,
                             parse_lighter_current_funding, parse_lighter_funding_history)

OPENING_OI_TIMEOUT = 3
LIVE_FUNDING_TTL = 60
REST_FUNDING_TTL = 180
OI_DATA_ERRORS = (AttributeError, IndexError, KeyError, TypeError, ValueError, ArithmeticError)
DEX_EXCHANGES = frozenset(('hyperliquid', 'lighter'))
_DEX_MAX_BODY = 8 * 1024 * 1024


class _TrackedCatalogDict(dict):
    """带单调写版本号的普通 dict 子类：完全兼容 isinstance(..., dict) 与原地修改，任何变异立即递增 _gen 失效衍生索引。"""
    __slots__ = ('_gen',)

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._gen = 0

    def __setitem__(self, key, value):
        super().__setitem__(key, value)
        self._gen += 1

    def __delitem__(self, key):
        super().__delitem__(key)
        self._gen += 1

    def pop(self, *args):
        existed = bool(args) and args[0] in self
        result = super().pop(*args)
        if existed:
            self._gen += 1
        return result

    def popitem(self):
        result = super().popitem()
        self._gen += 1
        return result

    def clear(self):
        if self:
            super().clear()
            self._gen += 1

    def update(self, *args, **kwargs):
        super().update(*args, **kwargs)
        self._gen += 1

    def setdefault(self, key, default=None):
        existed = key in self
        result = super().setdefault(key, default)
        if not existed:
            self._gen += 1
        return result

    def __ior__(self, other):
        result = super().__ior__(other)
        self._gen += 1
        return result


def _dex_ssl_context():
    return shared_public_ssl_context()


_STRICT_NO_DUP_TLS = threading.local()


@contextmanager
def strict_no_dup_json_context():
    """仅由 S10 Bitget 批量 OI 拉取线程显式开启严格重复键 JSON 解析，绝不影响其他调用方（如 liquidity.VOLUME_URLS）。"""
    prev = getattr(_STRICT_NO_DUP_TLS, 'enabled', False)
    _STRICT_NO_DUP_TLS.enabled = True
    try:
        yield
    finally:
        _STRICT_NO_DUP_TLS.enabled = prev


def _public_http_json(url, headers=None, timeout=3, total_timeout=8, clock=time.monotonic, resolver=None):
    """零触碰 fill_sim 的公有 HTTP/HTTPS JSON 拉取器：100% 复刻 fill_sim.network.get_json 契约，HTTPS 复用只读共享 SSLContext。"""
    strict_no_dup = bool(getattr(_STRICT_NO_DUP_TLS, 'enabled', False))
    if not stage3d_perf_fast_path_enabled() and not strict_no_dup:
        return _fill_sim_get_json(url, headers=headers, timeout=timeout, total_timeout=total_timeout,
                                  clock=clock, resolver=resolver)
    parsed = urlsplit(url)
    if parsed.scheme not in ('https', 'http') or not parsed.hostname or parsed.username or parsed.password:
        raise ValueError('invalid_http_url')
    deadline = clock() + total_timeout
    addresses = (resolver or DNS_RESOLVER).resolve(parsed.hostname, deadline)
    if parsed.scheme == 'https':
        port = parsed.port if parsed.port is not None else http.client.HTTPSConnection.default_port
        conn = http.client.HTTPSConnection(
            parsed.hostname, port,
            timeout=remaining_timeout(deadline, timeout, clock),
            context=shared_public_ssl_context(),
        )
    else:
        port = parsed.port if parsed.port is not None else http.client.HTTPConnection.default_port
        conn = http.client.HTTPConnection(
            parsed.hostname, port,
            timeout=remaining_timeout(deadline, timeout, clock),
        )
    conn._create_connection = lambda address, *args: connect_addresses(
        addresses, address[1], deadline, timeout, clock)
    response = None
    try:
        conn.connect()
        remaining = deadline - clock()
        if remaining <= 0:
            raise TimeoutError('request_deadline')
        conn.sock.settimeout(min(timeout, remaining))
        conn.request('GET', (parsed.path or '/') + ('?' + parsed.query if parsed.query else ''),
                     headers={'User-Agent': 'taoli1-fill-sim/1', 'Connection': 'close', **(headers or {})})
        response = http.client.HTTPResponse(DeadlineSocket(conn.sock, deadline, timeout, clock), method='GET')
        response.begin()
        if response.status != 200:
            raise HTTPError(url, response.status, 'http_error', response.headers, None)
        body = bytearray()
        while True:
            chunk = response.read1(65536)
            if clock() >= deadline:
                raise TimeoutError('request_deadline')
            if not chunk:
                if response.length not in (None, 0):
                    raise http.client.IncompleteRead(bytes(body), response.length)
                break
            body.extend(chunk)
            if len(body) > 8 * 1024 * 1024:
                raise ValueError('response_too_large')
        result = decode_json_strict_no_dup(body) if strict_no_dup else json.loads(body)
        if clock() >= deadline:
            raise TimeoutError('request_deadline')
        return result
    except TimeoutError:
        raise TimeoutError('request_deadline') from None
    finally:
        if response is not None:
            response.close()
        conn.close()


def lighter_funding_history_url(market_id: int, now: float) -> str:
    """构造已实盘验证的 Lighter 48h 1h 资金费历史查询 URL。"""
    if type(market_id) is not int or market_id < 0:
        raise ValueError('lighter_market_id_invalid')
    now_f = float(now)
    if not math.isfinite(now_f) or now_f <= 48 * 3600:
        raise ValueError('lighter_time_invalid')
    end_ts = int(now_f)
    start_ts = end_ts - 48 * 3600
    return f"{LIGHTER_FUNDINGS_HISTORY_URL}?" + urlencode(
        dict(market_id=market_id, resolution='1h', start_timestamp=start_ts, end_timestamp=end_ts, count_back=48)
    )


def _parse_retry_after_seconds(headers, now: float):
    if headers is None:
        return None
    raw = headers.get('Retry-After') if hasattr(headers, 'get') else None
    if raw is None:
        return None
    text = str(raw).strip()
    if not text:
        return None
    try:
        secs = float(text)
        return secs if math.isfinite(secs) and secs > 0 else None
    except ValueError:
        pass
    try:
        dt = parsedate_to_datetime(text)
        secs = dt.timestamp() - float(now)
        return secs if math.isfinite(secs) and secs > 0 else None
    except Exception:
        return None


def _dex_http_json(method: str, url: str, *, payload=None, timeout: float = 10.0):
    """独立有界 DEX 公有 HTTPS 请求（复用只读 fill_sim DNS/DeadlineSocket，全阶段严守绝对 deadline）。"""
    parsed = urlsplit(url)
    if parsed.scheme != 'https' or not parsed.hostname or parsed.username or parsed.password:
        raise ValueError('dex_url_invalid')
    timeout_s = min(10.0, float(timeout))
    if not math.isfinite(timeout_s) or timeout_s <= 0:
        raise TimeoutError('request_deadline')
    clock = time.monotonic
    deadline = clock() + timeout_s
    addresses = DNS_RESOLVER.resolve(parsed.hostname, deadline)
    port = parsed.port or 443
    path = (parsed.path or '/') + ('?' + parsed.query if parsed.query else '')
    headers = {'User-Agent': 'crossex-exec/2.5', 'Connection': 'close'}
    body = None
    if payload is not None:
        body = json.dumps(payload, separators=(',', ':'), allow_nan=False).encode('utf-8')
        headers['Content-Type'] = 'application/json'
    if stage3c_perf_fast_path_enabled():
        conn = http.client.HTTPSConnection(
            parsed.hostname, port,
            timeout=remaining_timeout(deadline, timeout_s, clock),
            context=_dex_ssl_context(),
        )
    else:
        conn = http.client.HTTPSConnection(parsed.hostname, port, timeout=remaining_timeout(deadline, timeout_s, clock))
    conn._create_connection = lambda address, *args: connect_addresses(
        addresses, address[1], deadline, timeout_s, clock
    )
    resp = None
    try:
        conn.connect()
        rem = remaining_timeout(deadline, timeout_s, clock)
        conn.sock.settimeout(rem)
        conn.request(method, path, body=body, headers=headers)
        # 响应头与正文读取全部经由 DeadlineSocket 受同一绝对 deadline 约束，防慢速响应头阻塞。
        resp = http.client.HTTPResponse(DeadlineSocket(conn.sock, deadline, timeout_s, clock), method=method)
        resp.begin()
        if resp.status != 200:
            raise HTTPError(url, resp.status, resp.reason or 'http_error', resp.headers, None)
        buf = bytearray()
        while True:
            chunk = resp.read1(65536)
            if clock() >= deadline:
                raise TimeoutError('request_deadline')
            if not chunk:
                break
            buf.extend(chunk)
            if len(buf) > _DEX_MAX_BODY:
                raise ValueError('dex_response_too_large')
        if clock() >= deadline:
            raise TimeoutError('request_deadline')
        return json.loads(buf.decode('utf-8'))
    finally:
        if resp is not None:
            resp.close()
        conn.close()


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
    def __init__(self,store,clock=time.time,client=None,*,dex_post=None,dex_get=None):
        self.store,self.clock=store,clock
        self.client=client or PublicClient(
            Limiter(state=store.meta('public_limiter'),opening_book_reserve=True),
            transport=_public_http_json,
        )
        self.queue=RequestQueue(self.client,clock)
        self.pool=DaemonPool(max_workers=4,thread_name_prefix='exec-public')
        # Only opening depth uses these workers. Both queues admit through the same limiter.
        self.opening_queue=RequestQueue(self.client,clock,record_timing=True)
        self.opening_pool=DaemonPool(max_workers=2,thread_name_prefix='exec-opening-book')
        self.mapping=_TrackedCatalogDict()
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
        self._dex_post = dex_post or (lambda url, payload, timeout=10.0: _dex_http_json('POST', url, payload=payload, timeout=timeout))
        self._dex_get = dex_get or (lambda url, timeout=10.0: _dex_http_json('GET', url, timeout=timeout))
        self._dex_rate_lock = threading.Lock()
        self._dex_history = {'hyperliquid': deque(), 'lighter': deque()}
        self._dex_rate_limits = {'hyperliquid': 2, 'lighter': 1}
        self.lighter_breaker = LighterWafCircuitBreaker()
        self._lighter_fail_gen = 0
        self.lighter_market_ids = {}
        self._last_ticker_rows = {}
        self._last_quote_observations = {}
        self._last_quote_exchanges = frozenset()
        self._last_refresh_result = None
        self.closed=False

    def _dex_data_enabled(self):
        try:
            cfg = self.store.meta('runtime_config', {}) or {}
            vals = cfg.get('values') if isinstance(cfg, dict) else None
            if not isinstance(vals, dict):
                return False, False
            return vals.get('hl_data_enabled', 0) == 1, vals.get('lighter_data_enabled', 0) == 1
        except Exception:
            return False, False

    def lighter_routing(self):
        with self._mapping_lock:
            return dict(self.lighter_market_ids)

    def last_ticker_rows(self):
        with self._mapping_lock:
            return dict(self._last_ticker_rows)

    def last_quote_observations(self):
        with self._mapping_lock:
            return dict(self._last_quote_observations), frozenset(self._last_quote_exchanges)

    def ticker_snapshot(self):
        """单锁原子快照：返回同轮次 (ticker_rows, quote_obs, quote_exchanges, mapping)，杜绝跨轮混拼。"""
        with self._mapping_lock:
            return (dict(self._last_ticker_rows), dict(self._last_quote_observations),
                    frozenset(self._last_quote_exchanges), dict(self.mapping))

    def _admit_dex(self, ex: str, deadline: float):
        cap = self._dex_rate_limits[ex]
        wait_cap = min(deadline, time.monotonic() + 2.0)
        while True:
            with self._dex_rate_lock:
                now = time.monotonic()
                hist = self._dex_history[ex]
                while hist and hist[0] <= now - 1.0:
                    hist.popleft()
                if len(hist) < cap:
                    hist.append(now)
                    return
                wait = hist[0] + 1.0 - now
            if now >= deadline or now + wait > wait_cap:
                raise ValueError('dex_rate_limited')
            time.sleep(min(wait, 0.05))

    def fetch_hl_info(self, payload: dict, *, timeout: float = 10.0, allow_when_disabled: bool = False):
        timeout_s = min(10.0, float(timeout))
        if not math.isfinite(timeout_s) or timeout_s <= 0:
            raise TimeoutError('request_deadline')
        deadline = time.monotonic() + timeout_s
        if not allow_when_disabled and not self._dex_data_enabled()[0]:
            raise ValueError('dex_data_disabled')
        self._admit_dex('hyperliquid', deadline)
        if not allow_when_disabled and not self._dex_data_enabled()[0]:
            raise ValueError('dex_data_disabled')
        rem = deadline - time.monotonic()
        if rem <= 0:
            raise TimeoutError('request_deadline')
        return self._dex_post(HL_INFO_URL, payload, rem)

    def fetch_lighter(self, url: str, *, timeout: float = 10.0, allow_when_disabled: bool = False):
        timeout_s = min(10.0, float(timeout))
        if not math.isfinite(timeout_s) or timeout_s <= 0:
            raise TimeoutError('request_deadline')
        deadline = time.monotonic() + timeout_s
        if not allow_when_disabled and not self._dex_data_enabled()[1]:
            raise ValueError('dex_data_disabled')
        with self._dex_rate_lock:
            if self.lighter_breaker.is_open(self.clock()):
                raise ValueError('lighter_waf_circuit_open')
        self._admit_dex('lighter', deadline)
        if not allow_when_disabled and not self._dex_data_enabled()[1]:
            raise ValueError('dex_data_disabled')
        rem = deadline - time.monotonic()
        if rem <= 0:
            raise TimeoutError('request_deadline')
        with self._dex_rate_lock:
            if self.lighter_breaker.is_open(self.clock()):
                raise ValueError('lighter_waf_circuit_open')
            fail_gen = self._lighter_fail_gen
        try:
            data = self._dex_get(url, rem)
        except HTTPError as exc:
            code = getattr(exc, 'code', None)
            if code in (403, 429):
                retry_after = _parse_retry_after_seconds(getattr(exc, 'headers', None), self.clock())
                with self._dex_rate_lock:
                    self._lighter_fail_gen += 1
                    self.lighter_breaker.record_failure(
                        self.clock(), status_code=code, retry_after_s=retry_after, reason=f'http_{code}'
                    )
            raise ValueError(f'lighter_http_{code}') from None
        except Exception as exc:
            code = getattr(exc, 'code', None)
            if code in (403, 429):
                retry_after = _parse_retry_after_seconds(getattr(exc, 'headers', None), self.clock())
                with self._dex_rate_lock:
                    self._lighter_fail_gen += 1
                    self.lighter_breaker.record_failure(
                        self.clock(), status_code=code, retry_after_s=retry_after, reason=f'http_{code}'
                    )
                raise ValueError(f'lighter_http_{code}') from None
            raise
        with self._dex_rate_lock:
            # 防止更早发出的在途成功响应冲掉更新发生的 403/429 熔断。
            if self._lighter_fail_gen == fail_gen:
                self.lighter_breaker.record_success()
        return data

    def close(self):
        with self.store.lock, self._mapping_lock:
            self.closed=True
            self.store.set_meta('public_limiter',self.client.limiter.snapshot())
        with self._pump_lock:
            self.queue.close()
            self.opening_queue.close()
            self.pool.shutdown(wait=False)
            self.opening_pool.shutdown(wait=False)

    def batch(self,items,priority=1,partial=False,*,opening_books=False,timings=None,deadline=None,errors=None,error_types=None):
        """Optional errors follow job order, with None for a successful result."""
        failed_jobs = []
        failed_details = [] if error_types is not None else None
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
                if failed_details is not None:
                    failed_details.append((len(results), type(error), str(error)[:48]))
                if not partial:
                    _publish_job_errors(errors, failed_jobs, len(results)+1)
                    if failed_details is not None:
                        kinds = [None] * (len(results) + 1)
                        for idx, etype, emsg in failed_details:
                            kinds[idx] = (etype, emsg)
                        _extend_diagnostics(error_types, kinds)
                    raise ValueError('public_data_unavailable') from None
                results.append(None)
            if opening_books and timings is not None:
                # A running send can complete while the batch is returning at its deadline.
                returned,sent=j.returned_at,j.sent_at
                timings.append(dict(queue_wait_ms=None if sent is None else round((sent-j.queued_at)*1000,1),
                                    wire_ms=None if returned is None else round((returned-sent)*1000,1),
                                    limiter_blocked=j.limiter_blocked))
        if failed_details is not None:
            kinds = [None] * len(results)
            for idx, etype, emsg in failed_details:
                kinds[idx] = (etype, emsg)
            _extend_diagnostics(error_types, kinds)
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
        if not self.closed:
            hl_enabled, _ = self._dex_data_enabled()
            if hl_enabled:
                venue = {}
                try:
                    if rules is None:
                        raise ValueError('crossex_rules_unavailable')
                    meta_data = self.fetch_hl_info(hl_meta_and_ctxs_payload())
                    venue = hl_catalog_instruments(meta_data, rules, self.clock())
                except Exception:
                    venue = {}
                    errors['hyperliquid'] = 'catalog_unavailable'
                mapped = {k: i for k, i in mapped.items() if i.market.exchange != 'hyperliquid'}
                mapped.update(venue)
                self.publish_mapping(mapped, errors)
            elif any(i.market.exchange == 'hyperliquid' for i in mapped.values()):
                mapped = {k: i for k, i in mapped.items() if i.market.exchange != 'hyperliquid'}
                self.publish_mapping(mapped, errors)
        if not self.closed:
            # 在实际发起 Lighter 目录请求前再次读取开关，避免 HL 耗时期间已关闭开关后仍外发请求。
            _, lighter_enabled = self._dex_data_enabled()
            if lighter_enabled:
                venue = {}
                routing = None
                try:
                    if rules is None:
                        raise ValueError('crossex_rules_unavailable')
                    details_data = self.fetch_lighter(LIGHTER_ORDER_BOOK_DETAILS_URL)
                    venue, routing_bundle = lighter_catalog_instruments(details_data, rules, self.clock())
                    routing = dict(routing_bundle['by_symbol'])
                except Exception:
                    venue = {}
                    routing = None
                    errors['lighter'] = 'catalog_unavailable'
                # 仅在成功拉取新目录时覆盖路由，并对变更 symbol 同步失效资金费缓存；瞬时 WAF 失败时保留旧路由护盘。
                if routing is not None:
                    with self._mapping_lock:
                        old_routing = dict(self.lighter_market_ids)
                        self.lighter_market_ids = routing
                    changed_syms = {
                        sym for sym in (set(old_routing) | set(routing))
                        if old_routing.get(sym) != routing.get(sym)
                    }
                    if changed_syms:
                        with self._funding_lock:
                            for sym in changed_syms:
                                k = f'lighter|future|{sym}'
                                self._current_rates.pop(k, None)
                                self._settlements.pop(k, None)
                mapped = {k: i for k, i in mapped.items() if i.market.exchange != 'lighter'}
                mapped.update(venue)
                self.publish_mapping(mapped, errors)
            elif any(i.market.exchange == 'lighter' for i in mapped.values()) or self.lighter_routing():
                with self._mapping_lock:
                    old_routing = dict(self.lighter_market_ids)
                    self.lighter_market_ids = {}
                if old_routing:
                    with self._funding_lock:
                        for sym in old_routing:
                            k = f'lighter|future|{sym}'
                            self._current_rates.pop(k, None)
                            self._settlements.pop(k, None)
                mapped = {k: i for k, i in mapped.items() if i.market.exchange != 'lighter'}
                self.publish_mapping(mapped, errors)
        return mapped

    def publish_mapping(self,mapped,errors):
        with self.store.lock, self._mapping_lock:
            if not self.closed:
                self.mapping=_TrackedCatalogDict(mapped)
                self.catalog_errors=dict(errors)
                self.store.set_meta('mapping',dict(at=self.clock(),errors=errors,
                                                   instruments={k:v.dump() for k,v in self.mapping.items()}))

    def books(self,instruments):
        return self._books(instruments,parse_book)

    def opening_books(self,instruments,*,timings=None,deadline=None,errors=None,error_types=None):
        options = {}
        if deadline is not None:
            options['deadline'] = deadline
        if errors is not None:
            options['errors'] = errors
        if error_types is not None:
            options['error_types'] = error_types
        return self._books(instruments,parse_execution_book,opening_books=True,timings=timings,**options)

    def peer_reference_books(self, instruments, *, deadline=None, errors=None, mono_out=None):
        """非开仓旁观参考盘口拉取：走普通 public queue (priority=1)，绝不抢占 opening_queue/opening_pool，仍强制解析交易所时钟并在解析入口成对采集接收单调钟。"""
        instruments = tuple(instruments)
        if not instruments:
            return []
        stamps = [None] * len(instruments)
        items = []
        for idx, inst in enumerate(instruments):
            ex = inst.market.exchange
            if ex not in BATCH_URLS:
                raise ValueError('unsupported_peer_exchange')
            url = (endpoint(inst.market, 'depth').replace('/fapi/v1/', '/fapi/v3/')
                   if ex == 'aster' else endpoint(inst.market, 'depth'))

            def _parse(data, i=inst, pos=idx):
                recv_wall = self.clock()
                recv_mono = time.monotonic()
                book = parse_execution_book(i.market, i.spec, data, recv_wall)
                stamps[pos] = recv_mono
                return book

            items.append((ex, url, _parse))
        rows = self.batch(items, priority=1, partial=True, opening_books=False, deadline=deadline, errors=errors)
        if mono_out is not None:
            mono_out.extend(stamps)
        return rows

    def _books(self,instruments,parser,**batch_options):
        instruments = tuple(instruments)
        if not any(i.market.exchange in DEX_EXCHANGES for i in instruments):
            return self.batch([(i.market.exchange,endpoint(i.market,'depth').replace('/fapi/v1/','/fapi/v3/')
                                if i.market.exchange=='aster' else endpoint(i.market,'depth'),
                                lambda d,i=i:parser(i.market,i.spec,d,self.clock())) for i in instruments],
                              priority=0,partial=True,**batch_options)
        timings_out = batch_options.get('timings')
        errors_out = batch_options.get('errors')
        error_types_out = batch_options.get('error_types')
        cex_items = []
        cex_indices = []
        cex_timings = [] if timings_out is not None else None
        cex_errors = [] if errors_out is not None else None
        cex_error_types = [] if error_types_out is not None else None
        for idx, i in enumerate(instruments):
            if i.market.exchange not in DEX_EXCHANGES:
                cex_indices.append(idx)
                cex_items.append((i.market.exchange, endpoint(i.market, 'depth').replace('/fapi/v1/', '/fapi/v3/')
                                  if i.market.exchange == 'aster' else endpoint(i.market, 'depth'),
                                  lambda d, i=i: parser(i.market, i.spec, d, self.clock())))
        cex_opts = dict(batch_options)
        if cex_timings is not None:
            cex_opts['timings'] = cex_timings
        if cex_errors is not None:
            cex_opts['errors'] = cex_errors
        if cex_error_types is not None:
            cex_opts['error_types'] = cex_error_types
        cex_results = self.batch(cex_items, priority=0, partial=True, **cex_opts) if cex_items else []
        results = [None] * len(instruments)
        per_timing = [None] * len(instruments)
        per_error = [None] * len(instruments)
        per_error_type = [None] * len(instruments)
        for pos, idx in enumerate(cex_indices):
            results[idx] = cex_results[pos]
            if cex_timings is not None and pos < len(cex_timings):
                per_timing[idx] = cex_timings[pos]
            if cex_errors is not None and pos < len(cex_errors):
                per_error[idx] = cex_errors[pos]
            if cex_error_types is not None and pos < len(cex_error_types):
                per_error_type[idx] = cex_error_types[pos]
        deadline = batch_options.get('deadline')
        for idx, i in enumerate(instruments):
            ex = i.market.exchange
            if ex not in DEX_EXCHANGES:
                continue
            t0 = time.monotonic()
            try:
                if ex == 'lighter':
                    forbid_lighter_rest_book_for_open()
                if deadline is not None:
                    timeout = deadline - time.monotonic()
                    if timeout <= 0:
                        raise TimeoutError('public_deadline')
                else:
                    timeout = 10.0
                raw_data = self.fetch_hl_info(hl_l2_book_payload(i.market.raw_symbol), timeout=timeout)
                results[idx] = parse_hl_l2_book(i.market.raw_symbol, raw_data, self.clock())
            except Exception as exc:
                results[idx] = None
                per_error[idx] = 'timeout' if isinstance(exc, TimeoutError) else 'request_failed'
                per_error_type[idx] = (type(exc), str(exc)[:48])
            per_timing[idx] = dict(queue_wait_ms=0.0, wire_ms=round((time.monotonic() - t0) * 1000, 1), limiter_blocked=False)
        if timings_out is not None:
            timings_out.extend(per_timing)
        if errors_out is not None:
            errors_out.extend(per_error)
        if error_types_out is not None:
            error_types_out.extend(per_error_type)
        return results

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

    def _fetch_dex_funding_leg(self, m, *, include_history, now, hl_parsed, lighter_rates, lighter_rates_at=None):
        if m.exchange == 'hyperliquid':
            ctx = hl_parsed.get(m.raw_symbol)
            if ctx is None:
                raise ValueError('funding_unavailable')
            primary_at = ctx['captured_at']
            snapshot = hl_current_funding_snapshot(ctx, primary_at)
            with self._funding_lock:
                if primary_at >= self._current_rates.get(m.key, {}).get('captured_at', 0):
                    self._current_rates[m.key] = snapshot
                    self._funding_versions[m.key] = self._funding_versions.get(m.key, 0) + 1
            if not include_history:
                return snapshot
            hist_data = self.fetch_hl_info(hl_funding_history_payload(m.raw_symbol, now))
            hist_at = self.clock()
            series = parse_hl_funding_history(m.raw_symbol, hist_data, hist_at)
            self._publish_settlements(m.key, hist_at, snapshot['next'], series)
            return funding_window(series, snapshot, hist_at, hist_at)
        if m.exchange == 'lighter':
            routing = self.lighter_routing()
            mid = routing.get(m.raw_symbol)
            if type(mid) is not int or mid < 0:
                raise ValueError('lighter_market_id_missing')
            primary_at = self.clock() if lighter_rates_at is None else lighter_rates_at
            snapshot = parse_lighter_current_funding(
                lighter_rates, m.raw_symbol, primary_at, expected_market_id=mid
            )
            with self._funding_lock:
                # 写缓存与无历史分支返回前复核当前路由，防止 bootstrap 换 ID 后被旧费率回填。
                if self.lighter_routing().get(m.raw_symbol) != mid:
                    raise ValueError('funding_unavailable')
                if primary_at >= self._current_rates.get(m.key, {}).get('captured_at', 0):
                    self._current_rates[m.key] = snapshot
                    self._funding_versions[m.key] = self._funding_versions.get(m.key, 0) + 1
            if not include_history:
                if self.lighter_routing().get(m.raw_symbol) != mid:
                    raise ValueError('funding_unavailable')
                return snapshot
            hist_data = self.fetch_lighter(lighter_funding_history_url(mid, now))
            hist_at = self.clock()
            parsed = parse_lighter_funding_history(hist_data, hist_at)
            series = tuple((dec(ts), dec(r)) for ts, r in parsed['samples'])
            window = funding_window(series, snapshot, hist_at, hist_at)
            same_route = self.lighter_routing().get(m.raw_symbol) == mid
            ok = bool(same_route and parsed['history_ok'] and window['history_ok'])
            with self._funding_lock:
                latest_cur = self._current_rates.get(m.key)
                cur_matches = latest_cur is not None and latest_cur.get('market_id') == mid
                if ok and cur_matches:
                    if hist_at >= self._settlements.get(m.key, (0,))[0]:
                        self._settlements[m.key] = (hist_at, min(hist_at + 1800, snapshot['next'] - 5), series, mid)
                        self._funding_versions[m.key] = self._funding_versions.get(m.key, 0) + 1
                else:
                    ok = False
                    # 缺口或路由漂移时撤销同 market_id 的旧历史缓存，绝不沿用过期历史。
                    old_entry = self._settlements.get(m.key)
                    if old_entry is not None and (len(old_entry) < 4 or old_entry[3] == mid):
                        self._settlements.pop(m.key, None)
            return dict(window, history_ok=ok)
        raise ValueError('funding_unavailable')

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
        need_hl = False
        need_lighter = False
        for i in instruments:
            m = i.market
            if m.exchange == 'hyperliquid':
                need_hl = True
                plans.append((m, 'dex', None, None, None))
                continue
            if m.exchange == 'lighter':
                need_lighter = True
                plans.append((m, 'dex', None, None, None))
                continue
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
        hl_parsed = None
        hl_error = None
        if need_hl:
            try:
                hl_meta = self.fetch_hl_info(hl_meta_and_ctxs_payload())
                hl_parsed = parse_hl_meta_and_ctxs(hl_meta, self.clock())
            except Exception as exc:
                hl_error = exc
        lighter_rates = None
        lighter_rates_at = None
        lighter_error = None
        if need_lighter:
            try:
                lighter_rates = self.fetch_lighter(LIGHTER_FUNDING_RATES_URL)
                lighter_rates_at = self.clock()
            except Exception as exc:
                lighter_error = exc
        results = [None] * len(plans)
        first_error = None
        stored_binance_info = False
        for idx, (m, primary_slot, info_slot, cached_info, hist_slot) in enumerate(plans):
            if primary_slot == 'dex':
                if m.exchange == 'hyperliquid' and hl_error is not None:
                    first_error = first_error or hl_error
                    continue
                if m.exchange == 'lighter' and lighter_error is not None:
                    first_error = first_error or lighter_error
                    continue
                try:
                    results[idx] = self._fetch_dex_funding_leg(
                        m, include_history=include_history, now=now,
                        hl_parsed=hl_parsed, lighter_rates=lighter_rates,
                        lighter_rates_at=lighter_rates_at,
                    )
                except Exception as exc:
                    first_error = first_error or exc
                continue
            if primary_slot is None:
                results[idx] = parse_funding(m, None, self.clock(), None)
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
                results[idx] = funding_window(series, snapshot, hist_at, hist_at)
            else:
                results[idx] = snapshot
        if first_error is not None:
            raise first_error
        return results

    def _publish_settlements(self, key, at, next_funding, series, *, market_id=None):
        with self._funding_lock:
            if at >= self._settlements.get(key, (0,))[0]:
                self._settlements[key] = (
                    (at, min(at + 1800, next_funding - 5), series) if market_id is None
                    else (at, min(at + 1800, next_funding - 5), series, market_id)
                )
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
            if inst.market.exchange == 'hyperliquid':
                data = self.fetch_hl_info(hl_funding_history_payload(inst.market.raw_symbol, now))
                at = self.clock()
                series = parse_hl_funding_history(inst.market.raw_symbol, data, at)
                self._publish_settlements(key, at, current[key]['next'], series)
            elif inst.market.exchange == 'lighter':
                mid = self.lighter_routing().get(inst.market.raw_symbol)
                if type(mid) is not int or mid < 0 or current[key].get('market_id') != mid:
                    raise ValueError('funding_unavailable')
                data = self.fetch_lighter(lighter_funding_history_url(mid, now))
                at = self.clock()
                parsed = parse_lighter_funding_history(data, at)
                if not parsed['history_ok'] or self.lighter_routing().get(inst.market.raw_symbol) != mid:
                    with self._funding_lock:
                        old_entry = self._settlements.get(key)
                        if old_entry is not None and (len(old_entry) < 4 or old_entry[3] == mid):
                            self._settlements.pop(key, None)
                    raise ValueError('funding_unavailable')
                series = tuple((dec(ts), dec(r)) for ts, r in parsed['samples'])
                with self._funding_lock:
                    latest_cur = self._current_rates.get(key)
                    if latest_cur is None or latest_cur.get('market_id') != mid:
                        raise ValueError('funding_unavailable')
                self._publish_settlements(key, at, current[key]['next'], series, market_id=mid)
            else:
                data = self.fetch(inst.market.exchange, history_url(inst.market, now))
                at = self.clock()
                self._publish_settlements(key, at, current[key]['next'], settled_history(inst.market, data, at))
        if not cache_only:
            now = self.clock()
        lighter_routing = self.lighter_routing() if any(i.market.exchange == 'lighter' for i in instruments) else {}
        with self._funding_lock:
            rows = []
            for inst in instruments:
                key = inst.market.key
                snap = self._current_rates.get(key)
                entry = self._settlements.get(key)
                if (not snap or not entry or not 0 <= now - snap['captured_at'] < current_ttl
                        or not entry[0] <= now < min(entry[1], snap['next'] - 5)):
                    raise ValueError('funding_unavailable')
                if inst.market.exchange == 'lighter':
                    cur_mid = lighter_routing.get(inst.market.raw_symbol)
                    entry_mid = entry[3] if len(entry) >= 4 else None
                    if type(cur_mid) is not int or snap.get('market_id') != cur_mid or entry_mid != cur_mid:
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
        quote_obs={}
        quote_exchanges=set()
        for ex,data in volumes.items():
            if data is None:
                continue
            try:
                rows.update(parse_batch(ex,data,tuple(self.mapping.values()),received,quotes.get(ex),
                                        observations=quote_obs))
                if (f'__batch_invalid__:{ex}' not in quote_obs
                        and (ex not in ('binance','aster') or isinstance(quotes.get(ex), (list, tuple)))):
                    quote_exchanges.add(ex)
            except (ValueError,KeyError,TypeError):
                continue
        if not 0<=self.clock()-started<=20:
            rows={}
            quote_obs={}
            quote_exchanges=set()
        hl_enabled, _ = self._dex_data_enabled()
        with self._mapping_lock:
            snapshot_mapping = dict(self.mapping)
        # 严格按开关拉取 DEX ticker，按剩余总预算裁剪单次超时，确保 DEX 慢响应绝不拖垮 CEX 20s 窗口。
        if hl_enabled:
            rem = min(4.0, 15.0 - max(0.0, self.clock() - started))
            if rem >= 0.5:
                hl_started = self.clock()
                try:
                    meta_data = self.fetch_hl_info(hl_meta_and_ctxs_payload(), timeout=rem)
                    hl_at = self.clock()
                    if 0 <= hl_at - hl_started <= 20:
                        rows.update(hl_ticker_quotes(tuple(snapshot_mapping.values()), meta_data, hl_at))
                except Exception:
                    pass
        # 在实际发起 Lighter 请求前再次读取开关，防止 HL 等待期间关闭开关后仍发出 Lighter GET。
        _, lighter_enabled = self._dex_data_enabled()
        if lighter_enabled:
            rem = min(4.0, 15.0 - max(0.0, self.clock() - started))
            if rem >= 0.5:
                lt_started = self.clock()
                try:
                    details_data = self.fetch_lighter(LIGHTER_ORDER_BOOK_DETAILS_URL, timeout=rem)
                    lt_at = self.clock()
                    if 0 <= lt_at - lt_started <= 20:
                        lt_rows = lighter_ticker_quotes(details_data, lt_at)
                        for key, q in lt_rows.items():
                            if key in snapshot_mapping:
                                rows[key] = dict(
                                    mid=q['last_trade_price'], volume=q['volume'],
                                    at=q['received_at'], received_at=q['received_at'],
                                    volume_basis='quote_volume', quote='USDC',
                                    price_basis='last_trade_price', market_key=key,
                                )
                except Exception:
                    pass
        with self._mapping_lock:
            self._last_ticker_rows = dict(rows)
            self._last_quote_observations = dict(quote_obs)
            self._last_quote_exchanges = frozenset(quote_exchanges)
            self._last_refresh_result = rows
        self.store.set_meta('market_tickers',rows)
        Universe(self.store,self.clock).discover()
        return rows

    def sample_quotes(self,minimum):
        rows=self.refresh_tickers()
        # 仅当本次返回值与 _last_refresh_result 为同一对象时，在单次 _mapping_lock 内配对取出同轮次观测与映射。
        with self._mapping_lock:
            mapping_snapshot = dict(self.mapping)
            if getattr(self, '_last_refresh_result', None) is rows:
                quote_obs = dict(self._last_quote_observations)
                quote_exchanges = frozenset(self._last_quote_exchanges)
            else:
                quote_obs = {}
                quote_exchanges = frozenset()
        universe=Universe(self.store,self.clock)
        confirmed={}
        for mapping in universe.mappings():
            if mapping['status']=='confirmed':
                for leg in mapping['legs']:
                    confirmed[leg['market_key']]=(mapping['base'],dec(leg['quantity_multiplier']))
        candidates={}
        decisions=universe._decisions()
        sample_now = self.clock()
        for key,row in rows.items():
            i=mapping_snapshot.get(key)
            at_val = row.get('at')
            q_at = row.get('quote_at', at_val)
            if (i is None or i.market.exchange not in BATCH_URLS
                    or i.trading_blocked or i.category in ('pre_ipo','commodity')
                    or alias(i.spec.base)[0] in PRE_IPO_BASES|COMMODITY_BASES
                    or isinstance(q_at, bool) or not isinstance(q_at, (int, float)) or not math.isfinite(q_at)
                    or not 0<=sample_now-q_at<=FRESH_SECONDS
                    or decisions.get(i.spec.base,{}).get('category') in ('pre_ipo','commodity')):
                continue
            base,multiplier=confirmed.get(key,(i.spec.base,dec(1)))
            if not supported_base(base):
                continue
            # 成交额准入严格沿用 row['at']（<=300s）并配合独立 volume_eligible 标记，绝不让新鲜 BBO 为陈旧成交额续命。
            vol_eligible = (not isinstance(at_val, bool) and isinstance(at_val, (int, float))
                            and math.isfinite(at_val) and 0 <= sample_now - at_val <= 300)
            candidates.setdefault(base,[]).append((i.market.exchange,row,multiplier,vol_eligible))
        # 对 binance/aster 因 closeTime>300s 落选 market_tickers 但 bookTicker 实时鲜活（<=90s）的合约，
        # 仅在内存内补充 BBO 参考价与基线样本（volume_eligible=False，即使 minimum<=0 也绝不参与成交额准入）。
        if quote_obs and quote_exchanges:
            for key, obs in quote_obs.items():
                if key in rows or not isinstance(obs, dict) or obs.get('status') != 'fresh_quote':
                    continue
                i = mapping_snapshot.get(key)
                if (i is None or i.market.exchange not in ('binance', 'aster')
                        or i.market.exchange not in quote_exchanges
                        or i.trading_blocked or i.category in ('pre_ipo', 'commodity')
                        or alias(i.spec.base)[0] in PRE_IPO_BASES | COMMODITY_BASES
                        or decisions.get(i.spec.base, {}).get('category') in ('pre_ipo', 'commodity')):
                    continue
                q_at = obs.get('quote_at')
                obs_mid = obs.get('mid')
                if (obs_mid is None or isinstance(q_at, bool)
                        or not isinstance(q_at, (int, float)) or not math.isfinite(q_at)
                        or not 0 <= sample_now - q_at <= FRESH_SECONDS):
                    continue
                try:
                    if dec(obs_mid) <= 0:
                        continue
                except (ValueError, TypeError, ArithmeticError):
                    continue
                base, multiplier = confirmed.get(key, (i.spec.base, dec(1)))
                if not supported_base(base):
                    continue
                candidates.setdefault(base, []).append(
                    (i.market.exchange, dict(mid=obs_mid, volume='0', at=q_at, quote_at=q_at), multiplier, False)
                )
        bases=tuple(sorted(base for base,values in candidates.items()
                           if any(vol_ok and dec(row['volume'])>=dec(minimum) for _,row,_,vol_ok in values)))
        mids={}
        for base in bases:
            seen=set()
            for ex,row,multiplier,_ in candidates[base]:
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
        hl_legs=[]
        lighter_legs=[]
        for n,i in enumerate(instruments):
            results.append([])
            if i.market.exchange == 'hyperliquid':
                hl_legs.append((n, i))
                continue
            if i.market.exchange == 'lighter':
                lighter_legs.append((n, i))
                continue
            urls=oi_urls(i.market)
            if urls:
                start=len(items)
                convert=gate_received if i.market.exchange=='gate' else received
                items.extend((i.market.exchange,url,convert) for url in urls)
                routed_legs.append((n,i,slice(start,len(items))))
        # 并发提交 DEX 与 CEX OI 请求，避免慢 DEX 耗尽整个 deadline 连累正常 CEX 腿。
        hl_fut = None
        lt_fut = None

        def _fetch_hl_oi():
            rem = deadline - time.monotonic()
            if rem <= 0:
                raise TimeoutError('public_deadline')
            meta_data = self.fetch_hl_info(hl_meta_and_ctxs_payload(), timeout=rem)
            at = self.clock()
            return parse_hl_meta_and_ctxs(meta_data, at), at

        def _fetch_lt_oi():
            rem = deadline - time.monotonic()
            if rem <= 0:
                raise TimeoutError('public_deadline')
            details_data = self.fetch_lighter(LIGHTER_ORDER_BOOK_DETAILS_URL, timeout=rem)
            return details_data, self.clock()

        if hl_legs:
            hl_fut = self.pool.submit(_fetch_hl_oi)
        if lighter_legs:
            lt_fut = self.pool.submit(_fetch_lt_oi)

        def _collect_dex_oi():
            if hl_fut is not None:
                try:
                    rem = max(0.0, deadline - time.monotonic())
                    parsed_hl, at = hl_fut.result(timeout=rem)
                except Exception as exc:
                    if failures is not None:
                        kind = 'timeout' if isinstance(exc, TimeoutError) else 'request_failed'
                        rows = []
                        for n, inst in hl_legs:
                            record_oi_failure(rows, n, inst.market, 'payload', kind)
                        _extend_diagnostics(failures, rows)
                    parsed_hl = None
                if parsed_hl is not None:
                    for n, inst in hl_legs:
                        try:
                            ctx = parsed_hl.get(inst.market.raw_symbol)
                            if ctx is None:
                                raise ValueError('hl_oi_missing')
                            raw = [hl_open_interest_record(inst, ctx, at)]
                            _parse_instrument_oi(inst, raw, None, self.clock())
                            results[n] = raw
                        except OI_DATA_ERRORS as err:
                            if failures is not None:
                                rows = []
                                record_oi_failure(rows, n, inst.market, 'payload', 'parse_invalid', err)
                                _extend_diagnostics(failures, rows)
            if lt_fut is not None:
                try:
                    rem = max(0.0, deadline - time.monotonic())
                    details_data, at = lt_fut.result(timeout=rem)
                except Exception as exc:
                    if failures is not None:
                        kind = 'timeout' if isinstance(exc, TimeoutError) else 'request_failed'
                        rows = []
                        for n, inst in lighter_legs:
                            record_oi_failure(rows, n, inst.market, 'payload', kind)
                        _extend_diagnostics(failures, rows)
                    details_data = None
                if details_data is not None:
                    routing = self.lighter_routing()
                    for n, inst in lighter_legs:
                        try:
                            rec = lighter_open_interest_record(details_data, inst, at)
                            expected_mid = routing.get(inst.market.raw_symbol)
                            if expected_mid is None or rec.get('market_id') != expected_mid:
                                raise ValueError('lighter_oi_market_id_mismatch')
                            raw = [rec]
                            _parse_instrument_oi(inst, raw, None, self.clock(), expected_market_id=expected_mid)
                            results[n] = raw
                        except OI_DATA_ERRORS as err:
                            if failures is not None:
                                rows = []
                                record_oi_failure(rows, n, inst.market, 'payload', 'parse_invalid', err)
                                _extend_diagnostics(failures, rows)

        if not items:
            _collect_dex_oi()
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
        _collect_dex_oi()
        return results

    def open_interests(self,instruments,books):
        payloads=self.open_interest_payloads(instruments,timeout=10)
        return value_open_interests(instruments,books,payloads,self.clock())


class ColdReads:
    """Single-leg CEX snapshot. Only the injected JSON reader can perform I/O."""
    current_funding = MarketData.current_funding
    _fetch_funding = MarketData._fetch_funding
    phase3_funding = MarketData.phase3_funding
    open_interest_payloads = MarketData.open_interest_payloads
    _publish_settlements = MarketData._publish_settlements
    _store_binance_funding_info = MarketData._store_binance_funding_info
    _store_funding_info = MarketData._store_funding_info
    _cached_binance_funding_info = MarketData._cached_binance_funding_info
    _cached_funding_info = MarketData._cached_funding_info

    def __init__(self, market, key, fetch, *, force_refresh=False):
        self.market, self.key, self.fetch = market, key, fetch
        self.clock = market.clock
        self._funding_lock = threading.Lock()
        now = self.clock()
        with market._funding_lock:
            self.version = market._funding_versions.get(key, 0)
            self._funding_versions = {key: self.version}
            self._funding_info_cache = dict(market._funding_info_cache)
            if force_refresh:
                self._current_rates = {}
                self._settlements = {}
                return
            self._current_rates = {key: market._current_rates[key]} if key in market._current_rates else {}
            history = market._settlements.get(key)
            # The normal settlement cache may live longer than the W7 admission window.
            self._settlements = ({key: history} if history and 0 <= now - history[0] < LIVE_FUNDING_TTL
                                 else {})

    def batch(self, items, **options):
        rows = []
        for ex, url, convert in items:
            data = self.fetch(ex, url)
            rows.append(convert(data) if convert else data)
        return rows

    def publish(self, inst, deadline_mono):
        market, key = self.market, self.key
        if inst.market.key != key:
            return False
        row, = self.phase3_funding([inst], self.clock(), cache_only=True)
        with market._funding_lock:
            now = self.clock()
            if (time.monotonic() >= deadline_mono or market._funding_versions.get(key, 0) != self.version
                    or not row['history_ok'] or not 0 <= now - row['captured_at'] < LIVE_FUNDING_TTL
                    or not 0 <= now - row['history_captured_at'] < LIVE_FUNDING_TTL
                    or now >= min(self._settlements[key][1], row['next'] - 5)):
                return False
            if self._funding_versions[key] != self.version:
                market._current_rates[key] = self._current_rates[key]
                market._settlements[key] = self._settlements[key]
                market._funding_versions[key] = self._funding_versions[key]
            ex = inst.market.exchange
            info = self._funding_info_cache.get(ex)
            if info and info['at'] > market._funding_info_cache.get(ex, {}).get('at', -1):
                market._funding_info_cache[ex] = info
            return True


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


def _parse_instrument_oi(instrument, payloads, price, now, *, expected_market_id=None):
    market = instrument.market
    if market.exchange == 'hyperliquid':
        if not isinstance(payloads, (list, tuple)) or len(payloads) != 1 or not isinstance(payloads[0], dict):
            raise ValueError('oi_missing')
        rec = payloads[0]
        if (rec.get('unit_verified') is not True or rec.get('market_key') != market.key
                or rec.get('quote') != 'USDC'):
            raise ValueError('oi_identity_mismatch')
        usd = dec(rec['usd'])
        at = dec(rec['at'])
        if usd < 0:
            raise ValueError('oi_missing')
        _require_fresh(at, now)
        return dict(market_key=market.key, usd=str(usd), at=float(at), unit='USDC', unit_verified=True,
                    source=rec.get('source', 'hl_meta_and_asset_ctxs'), evidence=dict(rec))
    if market.exchange == 'lighter':
        if not isinstance(payloads, (list, tuple)) or len(payloads) != 1 or not isinstance(payloads[0], dict):
            raise ValueError('oi_missing')
        rec = payloads[0]
        mid = rec.get('market_id')
        if (rec.get('quote') != 'USDC' or type(mid) is not int or mid < 0
                or rec.get('market_key') != market.key or rec.get('symbol') != market.raw_symbol):
            raise ValueError('oi_identity_mismatch')
        if expected_market_id is not None and mid != expected_market_id:
            raise ValueError('oi_identity_mismatch')
        usd = dec(rec['oi_usd'])
        at = dec(rec['received_at'])
        if usd <= 0:
            raise ValueError('oi_missing')
        _require_fresh(at, now)
        return dict(market_key=market.key, usd=str(usd), at=float(at), unit='USDC', unit_verified=True,
                    source=LIGHTER_ORDER_BOOK_DETAILS_URL, evidence=dict(rec))
    if market.exchange == 'gate':
        tickers, received_at = payloads[0]
        spec = getattr(instrument, 'spec', None)
        return parse_oi(market, [tickers], price, now, received_at=received_at,
                        contract_size=getattr(spec, 'contract_size', None))
    if market.exchange in ('bybit', 'bitget') and isinstance(payloads[0], tuple):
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
                routed = is_oi_routed(market) if routed_legs is None else n in routed_legs
                if routed:
                    record_oi_failure(rows, n, market, 'value', 'parse_invalid', error)
            except Exception:
                pass
        _extend_diagnostics(failures, rows)
    return results
