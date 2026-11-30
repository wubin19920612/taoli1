"""Public opening funding snapshots. Ratios and UTC seconds, never account data."""
from concurrent.futures import Future
from threading import Lock
from urllib.parse import urlencode
from .core import dec
from .exchanges import check_response, exact

TTL = 300
INFO_TTL = 60


def funding_urls(m):
    if m.market_type == "spot":
        return []
    raw, ex = m.raw_symbol, m.exchange
    if ex in ("binance", "aster"):
        # Binance 返回全市场调整表，Aster 按原生合约查询。
        root = ("https://fapi.binance.com/fapi/v1/" if ex == "binance"
                else "https://fapi.asterdex.com/fapi/v3/")
        return [root + "premiumIndex?" + urlencode({"symbol": raw}),
                root + "fundingInfo" + ("?" + urlencode({"symbol": raw}) if ex == "aster" else "")]
    if ex == "gate":
        return ["https://api.gateio.ws/api/v4/futures/usdt/contracts/" + raw]
    if ex == "bybit":
        return ["https://api.bybit.com/v5/market/tickers?" + urlencode({"category": "linear", "symbol": raw})]
    if ex == "okx":
        return ["https://www.okx.com/api/v5/public/funding-rate?" + urlencode({"instId": raw})]
    if ex == "bitget":
        return ["https://api.bitget.com/api/v2/mix/market/current-fund-rate?" + urlencode({"symbol": raw, "productType": "USDT-FUTURES"})]
    raise ValueError("unsupported_market")


def _intervals(m, info):
    check_response(m.exchange, info)
    if not isinstance(info, list):
        raise ValueError("funding_interval_unavailable")
    intervals = {}
    for row in info:
        if not isinstance(row, dict):
            raise ValueError("funding_interval_unavailable")
        symbol = row.get("symbol")
        hours = dec(row.get("fundingIntervalHours"))
        if not isinstance(symbol, str) or not symbol or symbol != symbol.strip() or symbol in intervals or hours <= 0:
            raise ValueError("funding_interval_unavailable")
        intervals[symbol] = hours * 3600
    if m.exchange == "aster" and m.raw_symbol not in intervals:
        raise ValueError("funding_interval_unavailable")
    return intervals


def parse_funding(m, data, received_at, info=None):
    intervals = (_intervals(m, info) if m.market_type != "spot"
                 and m.exchange in ("binance", "aster") else None)
    return _parse_funding(m, data, received_at, intervals)


def _parse_funding(m, data, received_at, intervals):
    if m.market_type == "spot":
        return {"spot": True}
    ex = m.exchange
    check_response(ex, data)
    if ex == "gate":
        r = exact([data], "name", m.raw_symbol)
        rate, nxt, interval = r["funding_rate"], dec(r["funding_next_apply"]), dec(r["funding_interval"])
    elif ex in ("binance", "aster"):
        r = exact(data if isinstance(data, list) else [data], "symbol", m.raw_symbol)
        rate, nxt = r["lastFundingRate"], dec(r["nextFundingTime"]) / 1000
        interval = intervals.get(m.raw_symbol, dec(28800))
    elif ex == "bybit":
        if data["result"]["category"] != "linear":
            raise ValueError("funding_market_mismatch")
        r = exact(data["result"]["list"], "symbol", m.raw_symbol)
        rate, nxt = r["fundingRate"], dec(r["nextFundingTime"]) / 1000
        interval = dec(r["fundingIntervalHour"]) * 3600
    elif ex == "bitget":
        r = exact(data["data"], "symbol", m.raw_symbol)
        rate, nxt = r["fundingRate"], dec(r["nextUpdate"]) / 1000
        interval = dec(r["fundingRateInterval"]) * 3600
    elif ex == "okx":
        r = exact(data["data"], "instId", m.raw_symbol)
        rate, nxt = r["fundingRate"], dec(r["fundingTime"]) / 1000
        # fundingTime is the upcoming settlement; nextFundingTime is the one AFTER it.
        interval = dec(r["nextFundingTime"]) / 1000 - nxt
    else:
        raise ValueError("unsupported_market")
    server_time = (data.get("time") if isinstance(data, dict) and ex in ("binance", "aster", "bybit") else
                   data.get("requestTime") if ex == "bitget" else r.get("ts") if ex == "okx" else None)
    if server_time is not None and abs(dec(server_time)/1000-dec(received_at)) > 90:
        raise ValueError("stale_funding_response")
    rate = dec(rate)
    if interval <= 0 or nxt <= dec(received_at) or nxt - dec(received_at) > interval + 90:
        raise ValueError("invalid_funding_schedule")
    result = dict(rate=str(rate), next=float(nxt), interval=float(interval),
                  captured_at=received_at, market_key=m.key, estimated=True)
    if ex == "binance":
        result["interval_source"] = "override" if m.raw_symbol in intervals else "default_8h"
    return result


class _InfoCache:
    def __init__(self):
        self.lock = Lock()
        self.entries = {}
        self.pending = {}

    def release(self, url, waiter):
        source = None
        with self.lock:
            inflight = self.pending.get(url)
            if inflight is not None:
                inflight[1].discard(waiter)
                if not inflight[1]:
                    source = inflight[2]
                    if source is not None:
                        del self.pending[url]
        if source is not None:
            source.cancel()

    def get(self, url, m, clock, start, waiter=None):
        with self.lock:
            now = clock()
            self.entries = {key: entry for key, entry in self.entries.items()
                            if 0 <= now - entry[0] < INFO_TTL}
            if url in self.entries:
                return self.entries[url][1]
            if url in self.pending:
                if waiter is not None:
                    self.pending[url][1].add(waiter)
                return self.pending[url][0]
            waiters = {waiter} if waiter is not None else {object()}
            inflight = self.pending[url] = [Future(), waiters, None]
            shared = inflight[0]

        def finish(source):
            try:
                intervals = _intervals(m, source.result())
                received = clock()
            except BaseException as exc:
                with self.lock:
                    self.pending.pop(url, None)
                if not shared.done():
                    shared.set_exception(exc)
            else:
                with self.lock:
                    self.entries[url] = (received, shared)
                    self.pending.pop(url, None)
                if not shared.done():
                    shared.set_result(intervals)

        # 不持缓存锁进入请求队列，避免与队列关闭时触发的回调互锁。
        try:
            source = start()
        except BaseException as exc:
            source = Future()
            source.set_exception(exc)
        cancel_now = False
        with self.lock:
            if self.pending.get(url) is inflight:
                inflight[2] = source
                if not inflight[1]:
                    del self.pending[url]
                    cancel_now = True
        if cancel_now:
            source.cancel()
            shared.cancel()
            return shared
        source.add_done_callback(finish)
        return shared


def _info_cache(owner):
    cache = vars(owner).get("_funding_info_cache")
    if cache is None:
        cache = vars(owner).setdefault("_funding_info_cache", _InfoCache())
    return cache


def fetch_funding(client, m, clock, reserved=False, record=None):
    urls = funding_urls(m)
    if not urls:
        return {"spot": True}
    data = client.fetch(m.exchange, urls[0], reserved=reserved)
    captured = clock()
    if record is not None:
        record.append(dict(url=urls[0], received_at=captured, response=data))
    intervals = None
    if len(urls) == 2:
        if record is not None:
            info = client.fetch(m.exchange, urls[1])
            record.append(dict(url=urls[1], received_at=clock(), response=info))
            intervals = _intervals(m, info)
        else:
            def fetch_info():
                source = Future()
                source.set_result(client.fetch(m.exchange, urls[1]))
                return source
            intervals = _info_cache(client).get(urls[1], m, clock, fetch_info).result()
    result = _parse_funding(m, data, captured, intervals)
    result["source_urls"] = urls
    return result


def queue_funding(requests, m, clock):
    """即时费率逐次排队，只有同一配置 URL 的请求共享在途结果。"""
    result = Future()
    urls = funding_urls(m)
    if not urls:
        result.set_result({"spot": True})
        return result

    def complete(data, captured, info=None):
        if not result.set_running_or_notify_cancel():
            return
        try:
            snapshot = _parse_funding(m, data, captured, info.result() if info is not None else None)
            snapshot["source_urls"] = urls
            result.set_result(snapshot)
        except Exception as exc:
            result.set_exception(exc)

    def premium_done(source):
        if result.cancelled():
            return
        try:
            data, captured = source.result(), clock()
            if len(urls) == 2:
                info = _info_cache(requests).get(urls[1], m, clock,
                                                lambda: requests.submit(m.exchange, urls[1], 1),
                                                waiter=result)
                if result.cancelled():
                    _info_cache(requests).release(urls[1], result)
                    return
                info.add_done_callback(lambda done: complete(data, captured, done))
            else:
                complete(data, captured)
        except Exception as exc:
            if result.set_running_or_notify_cancel():
                result.set_exception(exc)

    primary = requests.submit(m.exchange, urls[0], 1)
    def on_cancel(done):
        if done.cancelled():
            primary.cancel()
            if len(urls) == 2:
                _info_cache(requests).release(urls[1], result)
    result.add_done_callback(on_cancel)
    primary.add_done_callback(premium_done)
    return result
