"""Independent public ticker polling and coarse screening for Wave 7."""

from collections import Counter, defaultdict, deque
from collections.abc import Callable, Mapping, Set
from dataclasses import dataclass, field
from itertools import combinations, count
import json
import math
import threading
import time
from types import MappingProxyType

from tools.fill_sim.exchanges import check_response

from ._parse import stage1_perf_fast_path_enabled
from .baseline import BATCH_URLS, pair_key, pair_key_v2
from .policy import Instrument
from .ws_residency import DEX_VENUES, _leg_passes_tick_cap


_VENUES = tuple(ex for ex in BATCH_URLS if ex not in DEX_VENUES)
_FIELDS = {
    'binance': ('symbol', 'bidPrice', 'askPrice', 'time'),
    'bybit': ('symbol', 'bid1Price', 'ask1Price', None),
    'okx': ('instId', 'bidPx', 'askPx', 'ts'),
    'gate': ('contract', 'highest_bid', 'lowest_ask', None),
    'bitget': ('symbol', 'bid1Price', 'ask1Price', 'ts'),
}
_ENVELOPE_FIELDS = ('code', 'retCode', 'label', 'category', 'time', 'data', 'result', 'list')
_MAX_PAYLOAD_BYTES = 1_000_000
_STAGGER_S = 0.020
_DEFAULT_POLL_BUDGET_S = 0.700
_DEFAULT_VENUE_BUDGET_S = 0.250
_HINT_TTL_S = 0.750
_QUEUE_CAP = 8
_ROUND_CAP = 2
_DIRECTION_COOLDOWN_S = 5.0
_REJECT_DELAYS_S = (10.0, 20.0, 40.0, 60.0)
_REJECT_RECOVERY_S = 60.0
_STORM_DIRECTIONS = 20
_STORM_DURATION_S = 60.0
_STORM_MULTIPLIER = 1.5
_DEFAULT_LEG_FEE_BPS = 6.0


@dataclass(frozen=True, slots=True)
class OpenGateSnapshot:
    allowed: bool
    gen: int
    ts: float


@dataclass(frozen=True, slots=True)
class SentinelPlan:
    """Coordinator-owned snapshots. Replace input maps, rows and instruments on update."""

    plan_gen: int
    instruments_by_key: Mapping[str, Instrument]
    volumes_by_key: Mapping[str, float]
    baseline_states: Mapping[str, dict | None]
    cooldown_keys: frozenset[str]
    ws_covered_edges: frozenset[tuple[str, str]]
    ws_covered_keys: frozenset[str]
    excluded_exchanges: frozenset[str]
    min_excess_bps: float
    min_target_net_bps: float
    min_quote_volume_usd: float
    max_baseline_bps: float
    max_baseline_mad_bps: float
    max_open_tick_bps: float | None
    # One-way estimates in bps. The coarse screen accounts for both sides of a round trip.
    fee_bps_by_exchange: Mapping[str, float] = field(default_factory=dict)
    maker_fee_bps_by_exchange: Mapping[str, float] = field(default_factory=dict)
    maker_enabled: bool = True
    convergence_fraction: float = 0.5
    fx_drift_buffer_bps: float = 2.5

    def __post_init__(self):
        for name in ('instruments_by_key', 'volumes_by_key', 'baseline_states',
                     'fee_bps_by_exchange', 'maker_fee_bps_by_exchange'):
            object.__setattr__(self, name, MappingProxyType(getattr(self, name)))


@dataclass(frozen=True, slots=True)
class TickerQuote:
    bid: float
    ask: float
    exch_ts: float
    recv_mono: float
    has_exch_ts: bool


@dataclass(frozen=True, slots=True)
class SentinelHint:
    """Raw contract BBOs with a score computed from common-unit prices."""

    buy_key: str
    sell_key: str
    base: str
    side_mode: str
    buy_bid: float
    buy_ask: float
    sell_bid: float
    sell_ask: float
    score_bps: float
    est_net_bps: float
    exch_ts: float
    recv_mono: float
    plan_gen: int
    hint_id: int


def _number(value) -> float | None:
    if isinstance(value, bool):
        return None
    try:
        value = float(value)
    except (TypeError, ValueError, ArithmeticError):
        return None
    return value if math.isfinite(value) else None


def _valid_bbo(bid: float, ask: float) -> bool:
    return 0 < bid < ask and math.isfinite(ask)


def parse_sentinel_tickers(
    ex: str, raw_bytes: bytes, *, recv_wall: float, recv_mono: float, allowed_raw_symbols: Set[str],
) -> dict[str, TickerQuote]:
    """Decode one batch and retain only compact BBO rows for exact contract names."""
    if len(raw_bytes) > _MAX_PAYLOAD_BYTES:
        raise ValueError('sentinel_ticker_payload_too_large')
    symbol_field, bid_field, ask_field, ts_field = _FIELDS[ex]

    def extract(row):
        if symbol_field not in row:
            return {key: row[key] for key in _ENVELOPE_FIELDS if key in row}
        symbol = row[symbol_field]
        if not isinstance(symbol, str) or symbol not in allowed_raw_symbols:
            return None
        if ex == 'okx' and row.get('instType', 'SWAP') != 'SWAP':
            return None
        if ex == 'bitget' and row.get('category', 'USDT-FUTURES') != 'USDT-FUTURES':
            return None
        bid = _number(row.get(bid_field, row.get('bidPr') if ex == 'bitget' else None))
        ask = _number(row.get(ask_field, row.get('askPr') if ex == 'bitget' else None))
        ts = _number(row.get(ts_field)) if ts_field is not None else None
        return symbol, bid, ask, ts

    # The C decoder calls the hook as it finishes each JSON object. Discard row
    # fields here so the fully decoded list never holds all the original rows.
    rows = json.loads(raw_bytes, object_hook=extract)
    batch_ts = None
    if isinstance(rows, dict):
        check_response(ex, rows)
        if ex == 'bybit':
            batch_ts = _number(rows.get('time'))
            result = rows.get('result')
            if not isinstance(result, dict) or result.get('category', 'linear') != 'linear':
                raise ValueError('sentinel_ticker_category_invalid')
            rows = result.get('list')
        elif ex in ('okx', 'bitget'):
            rows = rows.get('data')
    if not isinstance(rows, list):
        raise ValueError('sentinel_ticker_batch_required')

    quotes = {}
    seen = set()
    has_exch_ts = ex != 'gate'
    for row in rows:
        if not isinstance(row, tuple):
            continue
        symbol, bid, ask, ts = row
        if symbol in seen:
            quotes.pop(symbol, None)
            continue
        seen.add(symbol)
        if bid is None or ask is None or not _valid_bbo(bid, ask):
            continue
        if has_exch_ts:
            ts = batch_ts if ex == 'bybit' else ts
            if ts is None or ts <= 0:
                continue
            exch_ts = ts / 1000.0
        else:
            exch_ts = recv_wall
        quotes[symbol] = TickerQuote(bid, ask, exch_ts, recv_mono, has_exch_ts)
    return quotes


def _baseline(plan, base, buy, sell):
    buy_ex, sell_ex = buy.market.exchange, sell.market.exchange
    buy_quote, sell_quote = buy.spec.quote, sell.spec.quote
    try:
        key = pair_key_v2(base, buy_ex, sell_ex, buy.market.raw_symbol, sell.market.raw_symbol,
                          buy_quote, sell_quote)
        reverse = False
        if key not in plan.baseline_states and buy_quote == sell_quote == 'USDT':
            key = pair_key(base, buy_ex, sell_ex)
            reverse = buy_ex > sell_ex
    except ValueError:
        return None, None
    state = plan.baseline_states.get(key)
    if state is None:
        return None, None
    bps = _number(state.get('baseline_bps'))
    if bps is not None and reverse:
        # Reciprocal of the canonical V1 price ratio, in basis points.
        bps = -bps / (1.0 + bps / 10_000.0) if bps > -10_000.0 else None
    return state, bps


def _common_bbo(inst, quote):
    try:
        multiplier = _number(inst.multiplier)
    except (ValueError, ArithmeticError):
        return None
    if multiplier is None or multiplier <= 0:
        return None
    bid, ask = quote.bid / multiplier, quote.ask / multiplier
    return (bid, ask) if _valid_bbo(bid, ask) else None


def _gross_modes(buy, sell):
    buy_bid, buy_ask = buy
    sell_bid, sell_ask = sell
    return (
        ('taker_taker', (sell_bid / buy_ask - 1.0) * 10_000.0),
        ('maker_buy', (sell_bid / buy_bid - 1.0) * 10_000.0),
        ('maker_sell', (sell_ask / buy_ask - 1.0) * 10_000.0),
    )


@dataclass(frozen=True, slots=True)
class _Candidate:
    buy_key: str
    sell_key: str
    base: str
    side_mode: str
    buy: TickerQuote
    sell: TickerQuote
    net: float
    target_net: float

    def passes(self, plan, mult):
        return (self.net >= plan.min_excess_bps * mult
                and self.target_net >= plan.min_target_net_bps * mult)


class Sentinel:
    """Standalone producer. The coordinator supplies published data and in-flight counts."""

    def __init__(
        self, tickers_fn: Callable[[str, float], bytes | None] | None = None, *,
        plan: SentinelPlan | None = None, open_gate: OpenGateSnapshot | None = None,
        trigger_rpm: float = 60, interval_s: float = 1.0, poll_budget_s: float = _DEFAULT_POLL_BUDGET_S,
        venue_budget_s: float = _DEFAULT_VENUE_BUDGET_S,
        wall_clock: Callable[[], float] = time.time, mono_clock: Callable[[], float] = time.monotonic,
        prewarm_fn: Callable[[list[str]], None] | None = None,
        round_observer=None,
    ):
        if not (math.isfinite(trigger_rpm) and trigger_rpm > 0):
            raise ValueError('invalid_sentinel_trigger_rpm')
        if not (math.isfinite(interval_s) and interval_s > 0):
            raise ValueError('invalid_sentinel_interval')
        if not (math.isfinite(poll_budget_s) and poll_budget_s > _STAGGER_S * (len(_VENUES) - 1)):
            raise ValueError('invalid_sentinel_poll_budget')
        if not (math.isfinite(venue_budget_s) and venue_budget_s > 0):
            raise ValueError('invalid_sentinel_venue_budget')
        self._tickers_fn = tickers_fn
        self._wall_clock = wall_clock
        self._mono_clock = mono_clock
        self._prewarm_fn = prewarm_fn
        self._round_observer = round_observer
        self._plan = plan
        self._gate = open_gate if open_gate is not None else OpenGateSnapshot(False, -1, 0.0)
        self._interval_s = interval_s
        self._poll_budget_s = poll_budget_s
        self._venue_budget_s = venue_budget_s
        self._paused = False
        self._prewarm_enabled = True
        self._control_revision = 0
        self._lock = threading.Lock()
        self._poll_lock = threading.Lock()
        self._stop_event = threading.Event()
        self._wake = threading.Event()
        self._thread = None
        self._queue = deque(maxlen=_QUEUE_CAP)
        self._metrics = Counter()
        self._hint_ids = count(1)
        self._tokens = float(_ROUND_CAP)
        self._token_at = None
        self._rate = trigger_rpm / 60.0
        self._cooldown_until = {}
        self._reject_streaks = {}
        self._storm_until = -math.inf

    def publish_plan(self, plan: SentinelPlan) -> None:
        with self._lock:
            if self._plan is not None and plan.plan_gen <= self._plan.plan_gen:
                return
            self._plan = plan
            self._queue.clear()

    def publish_open_gate(self, gate: OpenGateSnapshot) -> None:
        with self._lock:
            if (gate.gen, gate.ts) < (self._gate.gen, self._gate.ts):
                return
            if gate.gen != self._gate.gen or not gate.allowed:
                self._queue.clear()
                self._control_revision += 1
            self._gate = gate

    def configure_polling(self, *, interval_s=None, paused=None, prewarm_enabled=None) -> None:
        """Apply coordinator polling and prewarm controls at runtime."""
        if interval_s is not None and not (math.isfinite(interval_s) and interval_s > 0):
            raise ValueError('invalid_sentinel_interval')
        with self._lock:
            if interval_s is not None:
                self._interval_s = interval_s
            if paused is not None:
                self._paused = paused
                if paused:
                    self._queue.clear()
                    self._control_revision += 1
            if prewarm_enabled is not None:
                self._prewarm_enabled = prewarm_enabled
            self._wake.set()

    def _can_scan(self, plan):
        return (not self._paused and not self._stop_event.is_set() and self._gate.allowed
                and (self._plan is None or self._plan is plan))

    def _candidates(self, plan, quotes_by_key, factor):
        if stage1_perf_fast_path_enabled():
            excluded = plan.excluded_exchanges | DEX_VENUES
            cooldown_keys = plan.cooldown_keys
            ws_covered = plan.ws_covered_edges
            taker_fees = {}
            maker_fees = {}
            fee_map = plan.fee_bps_by_exchange
            maker_fee_map = plan.maker_fee_bps_by_exchange
            for ex in _FIELDS:
                if ex in excluded:
                    continue
                tf = _number(fee_map.get(ex, _DEFAULT_LEG_FEE_BPS))
                if tf is None or tf < 0.0:
                    continue
                taker_fees[ex] = tf
                if ex in maker_fee_map:
                    raw_m = _number(maker_fee_map[ex])
                    maker_fees[ex] = max(0.0, raw_m) if raw_m is not None else None
                else:
                    maker_fees[ex] = tf

            inst_by_key = plan.instruments_by_key
            by_base = defaultdict(list)
            for key, quote in quotes_by_key.items():
                if key in cooldown_keys:
                    continue
                inst = inst_by_key.get(key)
                if (inst is not None and inst.market.market_type == 'future'
                        and inst.market.exchange in taker_fees
                        and _valid_bbo(quote.bid, quote.ask) and math.isfinite(quote.recv_mono)):
                    by_base[inst.base].append((key, inst, quote))

            mids, tick_ok, common, vol_cache = {}, {}, {}, {}
            half_mult = factor * 0.5
            half_min_excess = plan.min_excess_bps * half_mult
            half_min_target = plan.min_target_net_bps * half_mult
            full_min_excess = plan.min_excess_bps * factor
            full_min_target = plan.min_target_net_bps * factor
            maker_enabled = plan.maker_enabled
            conv_frac = plan.convergence_fraction
            fx_drift = plan.fx_drift_buffer_bps
            max_tick_bps = plan.max_open_tick_bps
            volumes_by_key = plan.volumes_by_key
            min_vol = plan.min_quote_volume_usd
            max_bl = plan.max_baseline_bps
            max_mad = plan.max_baseline_mad_bps
            isfinite = math.isfinite

            for base, legs in by_base.items():
                if len(legs) < 2:
                    continue
                for first, second in combinations(legs, 2):
                    a, ai, aq = first
                    b, bi, bq = second
                    if (a, b) in ws_covered or (b, a) in ws_covered:
                        continue
                    ae, be = ai.market.exchange, bi.market.exchange
                    if ae == be:
                        continue
                    fx_buf = 0.0 if ai.spec.quote == bi.spec.quote else fx_drift
                    skew_s = 0.30 if (ae == 'gate' or be == 'gate') else 1.5
                    ta, tb = aq.exch_ts, bq.exch_ts
                    if not (isfinite(ta) and isfinite(tb) and min(ta, tb) > 0
                            and max(ta, tb) <= min(ta, tb) + skew_s):
                        continue
                    ca = common.get(a)
                    if ca is None and a not in common:
                        ca = common[a] = _common_bbo(ai, aq)
                    cb = common.get(b)
                    if cb is None and b not in common:
                        cb = common[b] = _common_bbo(bi, bq)
                    if ca is None or cb is None:
                        continue
                    fee_a, fee_b = taker_fees[ae], taker_fees[be]
                    maker_a, maker_b = maker_fees[ae], maker_fees[be]
                    for (buy_key, buy, buy_quote, buy_bbo, buy_taker, buy_maker), (
                        sell_key, sell, sell_quote, sell_bbo, sell_taker, sell_maker
                    ) in (
                        ((a, ai, aq, ca, fee_a, maker_a), (b, bi, bq, cb, fee_b, maker_b)),
                        ((b, bi, bq, cb, fee_b, maker_b), (a, ai, aq, ca, fee_a, maker_a)),
                    ):
                        state, baseline_bps = _baseline(plan, base, buy, sell)
                        if baseline_bps is None:
                            continue
                        buy_bid, buy_ask = buy_bbo
                        sell_bid, sell_ask = sell_bbo
                        best = None
                        best_key = None
                        # 1) taker_taker
                        gross = (sell_bid / buy_ask - 1.0) * 10_000.0
                        rt = 2.0 * (buy_taker + sell_taker)
                        excess = gross - baseline_bps
                        net = excess - rt - fx_buf
                        target_net = excess * conv_frac - rt - fx_buf
                        if (isfinite(net) and isfinite(target_net)
                                and net >= half_min_excess and target_net >= half_min_target):
                            best = _Candidate(buy_key, sell_key, base, 'taker_taker', buy_quote, sell_quote, net, target_net)
                            best_key = (net >= full_min_excess and target_net >= full_min_target, net, target_net)
                        if maker_enabled:
                            if buy_maker is not None:
                                gross = (sell_bid / buy_bid - 1.0) * 10_000.0
                                rt = buy_maker + buy_taker + 2.0 * sell_taker
                                excess = gross - baseline_bps
                                net = excess - rt - fx_buf
                                target_net = excess * conv_frac - rt - fx_buf
                                if (isfinite(net) and isfinite(target_net)
                                        and net >= half_min_excess and target_net >= half_min_target):
                                    ck = (net >= full_min_excess and target_net >= full_min_target, net, target_net)
                                    if best_key is None or ck > best_key:
                                        best = _Candidate(buy_key, sell_key, base, 'maker_buy', buy_quote, sell_quote, net, target_net)
                                        best_key = ck
                            if sell_maker is not None:
                                gross = (sell_ask / buy_ask - 1.0) * 10_000.0
                                rt = 2.0 * buy_taker + sell_maker + sell_taker
                                excess = gross - baseline_bps
                                net = excess - rt - fx_buf
                                target_net = excess * conv_frac - rt - fx_buf
                                if (isfinite(net) and isfinite(target_net)
                                        and net >= half_min_excess and target_net >= half_min_target):
                                    ck = (net >= full_min_excess and target_net >= full_min_target, net, target_net)
                                    if best_key is None or ck > best_key:
                                        best = _Candidate(buy_key, sell_key, base, 'maker_sell', buy_quote, sell_quote, net, target_net)
                                        best_key = ck
                        if best is None:
                            continue
                        for key, inst, quote in (first, second):
                            if key not in tick_ok:
                                mids[key] = {'mid': quote.bid + (quote.ask - quote.bid) / 2.0}
                                tick_ok[key] = _leg_passes_tick_cap(inst, mids, max_tick_bps, is_resident=False)
                        if not (tick_ok[a] and tick_ok[b]):
                            continue
                        va = vol_cache.get(a)
                        if va is None and a not in vol_cache:
                            va = vol_cache[a] = _number(volumes_by_key.get(a))
                        vb = vol_cache.get(b)
                        if vb is None and b not in vol_cache:
                            vb = vol_cache[b] = _number(volumes_by_key.get(b))
                        if va is None or vb is None or min(va, vb) < min_vol:
                            continue
                        mad = _number(state.get('mad_bps'))
                        if (state.get('ready') is not True or state.get('blocked') is not False
                                or abs(baseline_bps) > max_bl
                                or mad is None or not 0 <= mad <= max_mad):
                            continue
                        yield best
            return

        by_base = defaultdict(list)
        for key, quote in quotes_by_key.items():
            inst = plan.instruments_by_key.get(key)
            if (inst is not None and inst.market.market_type == 'future'
                    and _valid_bbo(quote.bid, quote.ask) and math.isfinite(quote.recv_mono)):
                by_base[inst.base].append((key, inst, quote))

        excluded = plan.excluded_exchanges | DEX_VENUES
        mids, tick_ok = {}, {}
        common = {}
        for base, legs in by_base.items():
            for first, second in combinations(legs, 2):
                a, ai, aq = first
                b, bi, bq = second
                if (a, b) in plan.ws_covered_edges or (b, a) in plan.ws_covered_edges:
                    continue
                ae, be = ai.market.exchange, bi.market.exchange
                if ae == be or ae in excluded or be in excluded or ae not in _FIELDS or be not in _FIELDS:
                    continue
                if a in plan.cooldown_keys or b in plan.cooldown_keys:
                    continue
                fx_buf = 0.0 if ai.spec.quote == bi.spec.quote else plan.fx_drift_buffer_bps
                skew_s = 0.30 if 'gate' in (ae, be) else 1.5
                ta, tb = aq.exch_ts, bq.exch_ts
                if not (math.isfinite(ta) and math.isfinite(tb) and min(ta, tb) > 0
                        and max(ta, tb) <= min(ta, tb) + skew_s):
                    continue
                for key, inst, quote in (first, second):
                    if key not in common:
                        common[key] = _common_bbo(inst, quote)
                if common[a] is None or common[b] is None:
                    continue
                fee_a = _number(plan.fee_bps_by_exchange.get(ae, _DEFAULT_LEG_FEE_BPS))
                fee_b = _number(plan.fee_bps_by_exchange.get(be, _DEFAULT_LEG_FEE_BPS))
                if fee_a is None or fee_b is None or min(fee_a, fee_b) < 0:
                    continue
                if ae in plan.maker_fee_bps_by_exchange:
                    raw_ma = _number(plan.maker_fee_bps_by_exchange[ae])
                    maker_a = max(0.0, raw_ma) if raw_ma is not None else None
                else:
                    maker_a = fee_a
                if be in plan.maker_fee_bps_by_exchange:
                    raw_mb = _number(plan.maker_fee_bps_by_exchange[be])
                    maker_b = max(0.0, raw_mb) if raw_mb is not None else None
                else:
                    maker_b = fee_b
                for (buy_key, buy, buy_quote), (sell_key, sell, sell_quote) in ((first, second), (second, first)):
                    state, baseline_bps = _baseline(plan, base, buy, sell)
                    if baseline_bps is None:
                        continue
                    buy_taker, sell_taker = (fee_a, fee_b) if buy_key == a else (fee_b, fee_a)
                    buy_maker, sell_maker = (maker_a, maker_b) if buy_key == a else (maker_b, maker_a)
                    passing_modes = []
                    for mode, gross in _gross_modes(common[buy_key], common[sell_key]):
                        if mode == 'taker_taker':
                            round_trip_fee = 2.0 * (buy_taker + sell_taker)
                        elif not plan.maker_enabled:
                            continue
                        elif mode == 'maker_buy':
                            if buy_maker is None:
                                continue
                            round_trip_fee = buy_maker + buy_taker + 2.0 * sell_taker
                        else:
                            if sell_maker is None:
                                continue
                            round_trip_fee = 2.0 * buy_taker + sell_maker + sell_taker
                        excess = gross - baseline_bps
                        net = excess - round_trip_fee - fx_buf
                        target_net = excess * plan.convergence_fraction - round_trip_fee - fx_buf
                        if not (math.isfinite(net) and math.isfinite(target_net)):
                            continue
                        cand = _Candidate(buy_key, sell_key, base, mode, buy_quote, sell_quote, net, target_net)
                        if cand.passes(plan, factor * 0.5):
                            passing_modes.append(cand)
                    if not passing_modes:
                        continue
                    candidate = max(
                        passing_modes,
                        key=lambda c: (c.passes(plan, factor), c.net, c.target_net),
                    )
                    for key, inst, quote in (first, second):
                        if key not in tick_ok:
                            mids[key] = {'mid': quote.bid + (quote.ask - quote.bid) / 2.0}
                            tick_ok[key] = _leg_passes_tick_cap(inst, mids, plan.max_open_tick_bps, is_resident=False)
                    if not (tick_ok[a] and tick_ok[b]):
                        continue
                    volume_a = _number(plan.volumes_by_key.get(a))
                    volume_b = _number(plan.volumes_by_key.get(b))
                    if volume_a is None or volume_b is None or min(volume_a, volume_b) < plan.min_quote_volume_usd:
                        continue
                    mad = _number(state.get('mad_bps'))
                    if (state.get('ready') is not True or state.get('blocked') is not False
                            or abs(baseline_bps) > plan.max_baseline_bps
                            or mad is None or not 0 <= mad <= plan.max_baseline_mad_bps):
                        continue
                    yield candidate

    def scan(self, plan, quotes_by_key, now_wall, now_mono) -> tuple[list[SentinelHint], list[str]]:
        """Screen and enqueue new hints. Prewarm keys are deduplicated per round."""
        return self._scan(plan, quotes_by_key, now_wall, now_mono)

    def _scan(self, plan, quotes_by_key, now_wall, now_mono, *, poll_revision=None):
        with self._lock:
            revision = self._control_revision
            if not self._can_scan(plan) or (poll_revision is not None and revision != poll_revision):
                return [], []
            factor = _STORM_MULTIPLIER if now_mono < self._storm_until else 1.0
        candidates = list(self._candidates(plan, quotes_by_key, factor))
        hits = sum(c.passes(plan, factor) for c in candidates)

        with self._lock:
            if not self._can_scan(plan) or revision != self._control_revision:
                return [], []
            self._metrics['scan_rounds'] += 1
            self._metrics['matched_directions'] += hits
            if hits > _STORM_DIRECTIONS and now_mono >= self._storm_until:
                self._storm_until = now_mono + _STORM_DURATION_S
                self._metrics['storm_activations'] += 1
            if now_mono < self._storm_until:
                factor = _STORM_MULTIPLIER

            best_by_base = {}
            prewarm = {}
            self._prune(now_mono)
            for c in candidates:
                if self._prewarm_enabled and c.passes(plan, factor * 0.5):
                    prewarm[c.buy_key] = prewarm[c.sell_key] = None
                if (not c.passes(plan, factor)
                        or self._cooldown_until.get((c.buy_key, c.sell_key), -math.inf) > now_mono
                        or now_mono - min(c.buy.recv_mono, c.sell.recv_mono) > _HINT_TTL_S):
                    continue
                best = best_by_base.get(c.base)
                if best is None or c.net > best.net:
                    best_by_base[c.base] = c
            hints = self._emit(best_by_base.values(), plan.plan_gen, now_wall, now_mono)
            return hints, list(prewarm)

    def _prune(self, now_mono):
        # Called under the sentinel lock.
        for edge, until in tuple(self._cooldown_until.items()):
            if until <= now_mono:
                del self._cooldown_until[edge]
        for edge, (_, recovery_at) in tuple(self._reject_streaks.items()):
            if recovery_at <= now_mono:
                del self._reject_streaks[edge]
        self._discard_expired(now_mono)

    def _discard_expired(self, now_mono):
        for hint in tuple(self._queue):
            if now_mono - hint.recv_mono > _HINT_TTL_S:
                self._queue.remove(hint)
                self._metrics['queue_expired'] += 1

    def _emit(self, candidates, plan_gen, now_wall, now_mono):
        if self._token_at is None or now_mono > self._token_at:
            if self._token_at is not None:
                self._tokens = min(_ROUND_CAP, self._tokens + (now_mono - self._token_at) * self._rate)
            self._token_at = now_mono
        emitted = []
        for c in sorted(candidates, key=lambda candidate: (-candidate.net, candidate.buy_key, candidate.sell_key)):
            if self._tokens < 1 or len(emitted) == _ROUND_CAP:
                break
            if len(self._queue) == _QUEUE_CAP:
                lowest = min(self._queue, key=lambda hint: hint.score_bps)
                if c.net <= lowest.score_bps:
                    self._metrics['queue_dropped'] += 1
                    break
                self._queue.remove(lowest)
                self._metrics['queue_replaced'] += 1
            hint = SentinelHint(
                c.buy_key, c.sell_key, c.base, c.side_mode, c.buy.bid, c.buy.ask, c.sell.bid, c.sell.ask,
                c.net, c.net, min(now_wall, c.buy.exch_ts, c.sell.exch_ts),
                min(c.buy.recv_mono, c.sell.recv_mono), plan_gen, next(self._hint_ids),
            )
            self._queue.append(hint)
            self._tokens -= 1
            self._cooldown_until[c.buy_key, c.sell_key] = now_mono + _DIRECTION_COOLDOWN_S
            self._metrics['hints_emitted'] += 1
            emitted.append(hint)
        return emitted

    def record_reject(self, buy_key: str, sell_key: str, now_mono: float) -> None:
        edge = buy_key, sell_key
        with self._lock:
            streak, recovery_at = self._reject_streaks.get(edge, (-1, -math.inf))
            index = min(streak + 1, len(_REJECT_DELAYS_S) - 1) if now_mono < recovery_at else 0
            until = now_mono + _REJECT_DELAYS_S[index]
            self._reject_streaks[edge] = index, until + _REJECT_RECOVERY_S
            self._cooldown_until[edge] = max(until, self._cooldown_until.get(edge, -math.inf))
            for hint in tuple(self._queue):
                if (hint.buy_key, hint.sell_key) == edge:
                    self._queue.remove(hint)
            self._metrics['rejections'] += 1
        observer = self._round_observer
        if observer is not None and callable(getattr(observer, 'record_reject', None)):
            try:
                observer.record_reject(buy_key, sell_key, now_mono)
            except Exception:
                pass

    def pop_ready(self, now_mono, *, max_inflight=2, current_inflight=0) -> SentinelHint | None:
        """Pop one highest-score live hint when the supplied review count permits."""
        with self._lock:
            self._discard_expired(now_mono)
            if (self._paused or not self._gate.allowed or not self._queue
                    or current_inflight >= min(max_inflight, _ROUND_CAP)):
                return None
            hint = max(self._queue, key=lambda item: item.score_bps)
            self._queue.remove(hint)
            self._metrics['hints_popped'] += 1
            return hint

    def snapshot_metrics(self) -> dict:
        with self._lock:
            storm_until = self._storm_until if math.isfinite(self._storm_until) else None
            return dict(self._metrics, queue_size=len(self._queue), storm_until=storm_until,
                        storm_active=self._mono_clock() < self._storm_until, paused=self._paused,
                        poll_interval_s=self._interval_s)

    def poll_once(self) -> tuple[list[SentinelHint], list[str]]:
        """Run one round using the injected transport's monotonic deadlines."""
        if not self._poll_lock.acquire(blocking=False):
            return [], []
        try:
            return self._poll_once()
        finally:
            self._poll_lock.release()

    def _poll_once(self):
        with self._lock:
            plan = self._plan
            if plan is None or not self._can_scan(plan) or self._tickers_fn is None:
                return [], []
            revision = self._control_revision
            self._metrics['poll_rounds'] += 1
        names = defaultdict(dict)
        for key, inst in plan.instruments_by_key.items():
            ex = inst.market.exchange
            if ex in _FIELDS and ex not in plan.excluded_exchanges and inst.market.market_type == 'future':
                names[ex][inst.market.raw_symbol] = key
        quotes = {}
        observer = self._round_observer
        tee_records = [] if observer is not None else None
        started = self._mono_clock()
        deadline = started + self._poll_budget_s
        next_start = started
        venues = [ex for ex in _VENUES if ex not in plan.excluded_exchanges]
        for i, ex in enumerate(venues):
            if self._stop_event.wait(max(0.0, next_start - self._mono_clock())):
                return [], []
            with self._lock:
                if not self._can_scan(plan) or revision != self._control_revision:
                    return [], []
            request_at = self._mono_clock()
            if request_at >= deadline:
                break
            next_start = request_at + _STAGGER_S
            venue_deadline = min(
                deadline - _STAGGER_S * (len(venues) - i - 1),
                request_at + self._venue_budget_s,
            )
            if request_at >= venue_deadline:
                continue
            try:
                raw = self._tickers_fn(ex, venue_deadline)
                if raw is None:
                    with self._lock:
                        self._metrics['ticker_unavailable'] += 1
                    if tee_records is not None:
                        tee_records.append((ex, None, self._wall_clock(), self._mono_clock()))
                    continue
                recv_wall = self._wall_clock()
                recv_mono = self._mono_clock()
                if tee_records is not None:
                    tee_records.append((ex, raw, recv_wall, recv_mono))
                try:
                    parsed = parse_sentinel_tickers(ex, raw, recv_wall=recv_wall,
                                                    recv_mono=recv_mono, allowed_raw_symbols=names[ex].keys())
                finally:
                    del raw
                quotes.update((names[ex][symbol], quote) for symbol, quote in parsed.items())
            except Exception:
                with self._lock:
                    self._metrics['ticker_errors'] += 1
        scan_wall = self._wall_clock()
        scan_mono = self._mono_clock()
        hints, prewarm = self._scan(plan, quotes, scan_wall, scan_mono, poll_revision=revision)
        if observer is not None and callable(getattr(observer, 'on_poll_round', None)):
            try:
                observer.on_poll_round(plan, tee_records, scan_wall, scan_mono, hints, prewarm)
            except Exception:
                pass
        return hints, prewarm

    def start(self) -> None:
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._stop_event.clear()
            self._wake.clear()
            self._thread = threading.Thread(target=self._run, name='exec-sentinel', daemon=True)
            self._thread.start()

    def stop(self, timeout: float = 1.0) -> bool:
        with self._lock:
            thread = self._thread
            self._stop_event.set()
            self._wake.set()
            self._control_revision += 1
            self._queue.clear()
        if thread is None:
            return True
        if thread is threading.current_thread():
            return False
        thread.join(timeout)
        return not thread.is_alive()

    def _run(self):
        while not self._stop_event.is_set():
            self._wake.clear()
            started = self._mono_clock()
            try:
                _, prewarm_keys = self.poll_once()
                if prewarm_keys and self._prewarm_fn is not None:
                    self._prewarm_fn(prewarm_keys)
            except Exception:
                with self._lock:
                    self._metrics['round_errors'] += 1
            with self._lock:
                wait_s = None if self._paused else max(0.0, self._interval_s - (self._mono_clock() - started))
            self._wake.wait(wait_s)
