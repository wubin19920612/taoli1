"""WS 热依赖。公有请求单线程逐次准入，私有只读和温连接维护独立运行。"""
from collections import defaultdict
import threading
import time

from tools.fill_sim.funding import parse_funding
from .market import LIVE_FUNDING_TTL, OI_DATA_ERRORS, _parse_instrument_oi, funding_window, history_url, settled_history
from .open_interest import BATCH_OI_URLS, oi_urls, split_public_batch


FUNDING_URLS = {
    'binance': 'https://fapi.binance.com/fapi/v1/premiumIndex',
    'aster': 'https://fapi.asterdex.com/fapi/v3/premiumIndex',
    'bybit': BATCH_OI_URLS['bybit'],
    'gate': 'https://api.gateio.ws/api/v4/futures/usdt/contracts',
    'okx': 'https://www.okx.com/api/v5/public/funding-rate?instId=ANY',
    'bitget': 'https://api.bitget.com/api/v2/mix/market/current-fund-rate?productType=USDT-FUTURES',
}
INFO_URLS = {
    'binance': 'https://fapi.binance.com/fapi/v1/fundingInfo',
    'aster': 'https://fapi.asterdex.com/fapi/v3/fundingInfo',
}
INFO_URL = INFO_URLS['binance']


def _oi_timestamp(parsed, at):
    stamp = min(float(at), float(parsed['at']))
    mark_at = (parsed.get('evidence') or {}).get('mark_at')
    if mark_at is not None:
        stamp = min(stamp, float(mark_at))
    return stamp


class PublicBudget:
    def __init__(self):
        self.lock = threading.Lock()
        self.in_flight = False
        self.global_due = 0
        self.venue_due = {}

    def due(self, ex):
        with self.lock:
            return max(self.global_due, self.venue_due.get(ex, 0))

    def try_start(self, ex, now):
        with self.lock:
            if self.in_flight or now < max(self.global_due, self.venue_due.get(ex, 0)):
                return False
            self.in_flight = True
            return True

    def finish(self, ex, now, backoff=0):
        with self.lock:
            self.global_due = now + .8
            self.venue_due[ex] = now + max(4 / 3, backoff)
            self.in_flight = False


class Prewarmer:
    def __init__(self, market, accounts, instruments, *, budget=None):
        self.market, self.accounts = market, accounts
        self.instruments = tuple(instruments)
        self.groups = defaultdict(dict)
        for inst in self.instruments:
            self.groups[inst.market.exchange][inst.market.raw_symbol] = inst
        self.budget = budget or PublicBudget()
        self.lock = threading.Lock()
        self.current, self.history, self.oi, self.oi_at, self.marks = {}, {}, {}, {}, {}
        self.funding_versions = defaultdict(int)
        self.hot = {}
        self.due, self.errors = {}, {}
        self.stop_event = threading.Event()
        self.threads = []

    def prioritize(self, instruments):
        with self.lock:
            for inst in instruments:
                if inst.market.raw_symbol in self.groups.get(inst.market.exchange, {}):
                    self.hot[inst.market.key] = self.market.clock()

    def funding(self, instruments, now):
        result = []
        with self.lock:
            for inst in instruments:
                key = inst.market.key
                snap = self.current.get(key)
                history = self.history.get(key)
                if (not snap or not history or not 0 <= now - snap['captured_at'] < LIVE_FUNDING_TTL
                        or not history[0] <= now < min(history[1], snap['next'] - 5)):
                    raise ValueError('funding_unavailable')
                result.append(dict(funding_window(history[2], snap, now, history[0]),
                                   funding_generation=self.funding_versions[key]))
        return result

    def interests(self, instruments, now):
        with self.lock:
            rows = [self.oi.get(i.market.key) for i in instruments]
        routed = 0
        result = []
        for inst, raw in zip(instruments, rows):
            if not oi_urls(inst.market):
                result.append(None)
                continue
            routed += 1
            if not raw:
                raise ValueError('oi_missing')
            _parse_instrument_oi(inst, raw, None, now)
            result.append(raw)
        if not routed:
            raise ValueError('oi_missing')
        return result

    def _jobs(self, now):
        with self.lock:
            hot = dict(self.hot)
            current_keys = set(self.current)
            history_keys = {k for k, h in self.history.items()
                            if k in self.current and h[0] <= now < min(h[1], self.current[k]['next'] - 5)}
            oi_keys = {k for k in self.oi
                       if k not in self.oi_at or 0 <= now - self.oi_at[k] < 240}
        for ex, members in self.groups.items():
            if ex in INFO_URLS:
                yield (ex, 'info', ''), -2
            yield (ex, 'funding', ''), -1
            if ex in BATCH_OI_URLS and ex != 'bybit':
                yield (ex, 'oi', ''), 0
            for raw, inst in members.items():
                key = inst.market.key
                is_hot = now - hot.get(key, -1e20) < 120
                if key in current_keys:
                    # 缺失资金费历史优先于周期性 OI 刷新（热点缺失 1 / 冷门缺失 2 / 热点刷新 3 / 冷门刷新 4）。
                    hist_rank = (1 if is_hot else 2) if key not in history_keys else (3 if is_hot else 4)
                    yield (ex, 'history', raw), hist_rank
                if ex in ('binance', 'bitget'):
                    # 热点缺失或临期 OI 保持 rank=1（高于冷门历史 2）；冷门常规 OI 降至 rank=5，为资金费历史腾出预算。
                    oi_rank = (1 if is_hot else 3) if key not in oi_keys else (3 if is_hot else 5)
                    yield (ex, 'oi', raw), oi_rank

    def _fetch(self, job):
        ex, kind, symbol = job
        members = self.groups[ex]
        inst = members.get(symbol)
        clock = self.market.clock
        if kind == 'history':
            url = history_url(inst.market, clock())
        elif kind == 'info':
            url = INFO_URLS[ex]
        elif kind == 'funding':
            url = FUNDING_URLS[ex]
        else:
            url = oi_urls(inst.market)[0] if symbol else BATCH_OI_URLS[ex]
        # 每次恰好一次 GET，共享既有交易所 limiter，保留开仓盘口的预留额度。
        # Synchronous on the prewarm worker. Completion includes the actual
        # wire send, even across retirement. Never claim an opening-book slot.
        data = self.market.client.fetch(ex, url)
        at = clock()
        if kind == 'info':
            store_info = getattr(self.market, '_store_funding_info', None)
            if callable(store_info):
                store_info(ex, data, at)
            elif ex == 'binance':
                self.market._store_binance_funding_info(data, at)
            else:
                raise ValueError('funding_info_cache_unavailable')
            return 40
        if kind == 'history':
            series = settled_history(inst.market, data, at)[-128:]
            with self.lock:
                ttl = max(0, min(1800, self.current[inst.market.key]['next'] - at - 5))
                self.history[inst.market.key] = (at, at + ttl, series)
                self.funding_versions[inst.market.key] += 1
            return max(5, ttl)
        if symbol:
            raw = [data, self.marks.get(symbol)] if ex == 'binance' else [data]
            parsed = _parse_instrument_oi(inst, raw, None, at)
            oi_stamp = _oi_timestamp(parsed, at)
            with self.lock:
                self.oi[inst.market.key] = raw
                self.oi_at[inst.market.key] = oi_stamp
                is_hot = at - self.hot.get(inst.market.key, -1e20) < 120
            # OI 有效 TTL 为 300s，冷门合约拉长至 180s（热点 120s），为资金费历史腾出公有预算。
            return 120 if is_hot else 180
        field = {'gate': 'contract' if kind == 'oi' else 'name', 'okx':'instId'}.get(ex, 'symbol')
        cached_info = getattr(self.market, '_cached_funding_info', None)
        if ex in INFO_URLS:
            info = cached_info(ex, at) if callable(cached_info) else (
                self.market._cached_binance_funding_info(at) if ex == 'binance' else None)
        else:
            info = None
        current, interests, interest_stamps, marks = {}, {}, {}, {}
        for raw, row in split_public_batch(ex, data, field, members):
            inst = members[raw]
            key = inst.market.key
            if ex == 'binance':
                marks[raw] = row
            if kind == 'funding':
                try:
                    current[key] = parse_funding(inst.market, row, at, info)
                except OI_DATA_ERRORS:
                    pass
            if kind == 'oi' or ex == 'bybit':
                payload = [([row], at)] if ex == 'gate' else [(row, at)] if ex == 'bybit' else [row]
                try:
                    parsed = _parse_instrument_oi(inst, payload, None, at)
                    interests[key] = payload
                    interest_stamps[key] = _oi_timestamp(parsed, at)
                except OI_DATA_ERRORS:
                    pass
        with self.lock:
            for inst in members.values():
                key = inst.market.key
                if kind == 'funding':
                    self.funding_versions[key] += 1
                    self.current.pop(key, None)
                if kind == 'oi' or ex == 'bybit':
                    self.oi.pop(key, None)
                    self.oi_at.pop(key, None)
            self.current.update(current)
            self.oi.update(interests)
            if kind == 'oi' or ex == 'bybit':
                self.oi_at.update(interest_stamps)
            if ex == 'binance':
                self.marks = marks
        return 30 if kind == 'funding' else 90

    def _public_loop(self):
        while not self.stop_event.is_set():
            now = time.monotonic()
            ready = [(rank, self.due.get(job, 0), job) for job, rank in self._jobs(self.market.clock())
                     if now >= max(self.due.get(job, 0), self.budget.due(job[0]))]
            if not ready:
                self.stop_event.wait(.1)
                continue
            _, _, job = min(ready)
            ex = job[0]
            if not self.budget.try_start(ex, now):
                self.stop_event.wait(.1)
                continue
            backoff = 0
            try:
                delay = self._fetch(job)
                self.errors[ex] = 0
            except Exception:
                self.errors[ex] = min(6, self.errors.get(ex, 0) + 1)
                delay = 2 ** self.errors[ex]
                backoff = delay
            finally:
                self.budget.finish(ex, time.monotonic(), backoff)
            self.due[job] = time.monotonic() + delay

    def _private_loop(self):
        due = {}
        warmed = set()
        bitget = next(iter(self.groups.get('bitget', {}).values()), None)
        while not self.stop_event.is_set():
            now = time.monotonic()
            for venue, count in ((self.accounts.cross, 2), (self.accounts.bitget, 1)):
                try:
                    if venue not in warmed:
                        venue.http.warm_pool(write_slots=count, query_slots=0)
                        warmed.add(venue)
                    else:
                        venue.http.maintain_pool()
                except Exception:
                    continue
            for name, interval, action in (
                    ('fees', 2700, lambda: self.accounts.fees(self.instruments, bulk_bitget=True, refresh_leverage=False)),
                    ('cross', 45, lambda: self.accounts.refresh_cross_leverage(prune=True)),
                    ('bitget', 45, lambda: self.accounts.prewarm_bitget_settings(bitget.symbol)
                     if bitget else None)):
                if now >= due.get(name, 0) and not self.stop_event.is_set():
                    try:
                        value = action()
                        failed = name == 'fees' and len(value) < len(self.instruments)
                        due[name] = now + (30 if failed else interval)
                    except Exception:
                        due[name] = now + 30
            self.stop_event.wait(2)

    def start(self):
        for target, name in ((self._public_loop, 'exec-prewarm'), (self._private_loop, 'exec-prewarm-private')):
            thread = threading.Thread(target=target, name=name, daemon=True)
            thread.start()
            self.threads.append(thread)

    def request_stop(self):
        self.stop_event.set()

    def stop(self):
        self.request_stop()
        for thread in self.threads:
            thread.join()
