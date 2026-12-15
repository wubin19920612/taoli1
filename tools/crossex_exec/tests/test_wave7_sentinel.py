import json
import threading
import tracemalloc
import unittest
from dataclasses import FrozenInstanceError, replace
from unittest.mock import patch

from tools.fill_sim.core import Market, Spec
from tools.crossex_exec.baseline import pair_key, pair_key_v2
from tools.crossex_exec.policy import Instrument
from tools.crossex_exec.sentinel import (
    OpenGateSnapshot, Sentinel, SentinelPlan, TickerQuote, _gross_modes, parse_sentinel_tickers,
)


WALL = 1_800_000_000.0
MONO = 100.0
VENUES = ('binance', 'bybit', 'okx', 'gate', 'bitget')
GATE_OPEN = OpenGateSnapshot(True, 1, WALL)


def contract(ex, base, *, tick='0.01', multiplier='1', quote='USDT'):
    prefix = ('1000' if multiplier == '1000' else '') + base
    raw = {'gate': f'{prefix}_{quote}', 'okx': f'{prefix}-{quote}-SWAP'}.get(ex, f'{prefix}{quote}')
    return Instrument(Market(ex, 'future', raw), Spec(base, quote, '1', '1', '1', '0'),
                      raw, tick, quantity_multiplier=multiplier)


def make_plan(instruments, **overrides):
    settings = dict(
        plan_gen=7, instruments_by_key={i.market.key: i for i in instruments},
        volumes_by_key={i.market.key: 2_000_000 for i in instruments}, baseline_states={},
        cooldown_keys=frozenset(), ws_covered_edges=frozenset(), ws_covered_keys=frozenset(),
        excluded_exchanges=frozenset(), min_excess_bps=10, min_target_net_bps=5,
        min_quote_volume_usd=1_000_000, max_baseline_bps=50, max_baseline_mad_bps=10,
        max_open_tick_bps=15, fee_bps_by_exchange=dict.fromkeys(VENUES, 0.0),
    )
    settings.update(overrides)
    return SentinelPlan(**settings)


def state(bps=0, **changes):
    return dict(baseline_bps=str(bps), mad_bps='1', ready=True, blocked=False) | changes


def v2(buy, sell):
    return pair_key_v2(buy.base, buy.market.exchange, sell.market.exchange,
                       buy.market.raw_symbol, sell.market.raw_symbol, buy.spec.quote, sell.spec.quote)


def quote_for(bid, ask, mono=MONO, *, wall=WALL, has_exchange_ts=True):
    return TickerQuote(bid, ask, wall, mono, has_exchange_ts)


def row_for(ex, symbol, bid, ask):
    ts = str(int(WALL * 1000))
    if ex == 'binance':
        return dict(symbol=symbol, bidPrice=bid, askPrice=ask, time=int(ts))
    if ex == 'bybit':
        return dict(symbol=symbol, bid1Price=bid, ask1Price=ask)
    if ex == 'okx':
        return dict(instId=symbol, instType='SWAP', bidPx=bid, askPx=ask, ts=ts)
    if ex == 'gate':
        return dict(contract=symbol, highest_bid=bid, lowest_ask=ask, time=42)
    return dict(symbol=symbol, category='USDT-FUTURES', bid1Price=bid, ask1Price=ask, ts=ts)


def batch_for(ex, rows):
    if ex == 'bybit':
        rows = dict(retCode=0, time=int(WALL * 1000), result=dict(category='linear', list=rows))
    elif ex in ('okx', 'bitget'):
        rows = dict(code='0' if ex == 'okx' else '00000', data=rows)
    return json.dumps(rows).encode()


def two_legs(base='BTC', sell_ex='bybit', *, spread=0.2, mono=MONO):
    buy, sell = contract('binance', base), contract(sell_ex, base)
    quotes = {buy.market.key: quote_for(100, 100.1, mono),
              sell.market.key: quote_for(100 + spread, 100.05 + spread, mono)}
    return buy, sell, quotes


def market_round(spreads, mono=MONO):
    instruments, quotes, states = [], {}, {}
    for base, spread in spreads.items():
        buy, sell, books = two_legs(base, spread=spread, mono=mono)
        instruments.extend((buy, sell))
        quotes.update(books)
        states[pair_key(base, 'binance', 'bybit')] = state()
    return make_plan(instruments, baseline_states=states), quotes


class TickerParsingTests(unittest.TestCase):
    def test_five_exchanges_and_invalid_rows(self):
        for ex in VENUES:
            with self.subTest(exchange=ex):
                rows = [row_for(ex, symbol, bid, ask) for symbol, bid, ask in (
                    ('GOOD', '100', '101'), ('ZERO', '0', '101'), ('NEGATIVE', '-1', '101'),
                    ('LOCKED', '101', '101'), ('CROSSED', '102', '101'),
                    ('NAN', float('nan'), '101'), ('INF', '100', 'Infinity'), ('IGNORED', '100', '101'),
                )]
                rows.extend([None, 7])
                with patch('tools.crossex_exec.sentinel.json.loads', wraps=json.loads) as loads:
                    quotes = parse_sentinel_tickers(
                        ex, batch_for(ex, rows), recv_wall=WALL + 0.2, recv_mono=MONO,
                        allowed_raw_symbols={'GOOD', 'ZERO', 'NEGATIVE', 'LOCKED', 'CROSSED', 'NAN', 'INF'},
                    )
                loads.assert_called_once()
                expected_ts = WALL + 0.2 if ex == 'gate' else WALL
                self.assertEqual(quotes, {'GOOD': quote_for(100, 101, wall=expected_ts, has_exchange_ts=ex != 'gate')})

    def test_duplicate_symbols_and_non_gate_missing_timestamp(self):
        rows = [row_for('binance', 'DUP', '100', '101'), row_for('binance', 'DUP', '0', '101'),
                dict(symbol='NO_TS', bidPrice='100', askPrice='101')]
        self.assertEqual(parse_sentinel_tickers('binance', batch_for('binance', rows), recv_wall=WALL,
                                                recv_mono=MONO, allowed_raw_symbols={'DUP', 'NO_TS'}), {})

    def test_bitget_alternate_fields_and_exchange_error(self):
        rows = [dict(symbol='BTCUSDT', bidPr='100', askPr='101', ts=str(WALL * 1000))]
        options = dict(recv_wall=WALL, recv_mono=MONO, allowed_raw_symbols={'BTCUSDT'})
        self.assertEqual(parse_sentinel_tickers('bitget', batch_for('bitget', rows), **options),
                         {'BTCUSDT': quote_for(100, 101)})
        with self.assertRaisesRegex(ValueError, 'rate_limited'):
            parse_sentinel_tickers('bybit', b'{"retCode":10006}', **options)

    def test_full_batch_parse_peak_stays_under_three_mb(self):
        rows = [row_for('gate', f'COIN{i}_USDT', '100', '101') | {
            'last': '100.1234567', 'mark_price': '100.1234568', 'index_price': '100.1234569',
            'funding_rate': '0.00001234', 'volume_24h_base': '5123456.45678',
            'volume_24h_quote': '51234567.456789', 'total_size': '171171171.1234',
        } for i in range(1500)]
        raw = batch_for('gate', rows)
        allowed = {row['contract'] for row in rows}
        if tracemalloc.is_tracing():
            self.skipTest('tracemalloc is already enabled by the test runner')
        tracemalloc.start()
        try:
            quotes = parse_sentinel_tickers('gate', raw, recv_wall=WALL, recv_mono=MONO,
                                            allowed_raw_symbols=allowed)
            _, peak = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()
        self.assertEqual(len(quotes), len(allowed))
        self.assertLess(peak + len(raw), 3_000_000)


class SentinelScanTests(unittest.TestCase):
    def scan(self, plan, quotes):
        return Sentinel(open_gate=GATE_OPEN).scan(plan, quotes, WALL, MONO)

    def test_snapshots_are_frozen_and_slots_based(self):
        plan, quotes = market_round({'BTC': 0.2})
        (hint,), _ = self.scan(plan, quotes)
        for value, attribute in ((plan, 'plan_gen'), (GATE_OPEN, 'allowed'),
                                 (next(iter(quotes.values())), 'bid'), (hint, 'hint_id')):
            with self.subTest(type=type(value)):
                self.assertFalse(hasattr(value, '__dict__'))
                with self.assertRaises(FrozenInstanceError):
                    setattr(value, attribute, None)
        with self.assertRaises(TypeError):
            plan.volumes_by_key['bad'] = 0

    def test_multiplier_normalizes_comparison_but_preserves_raw_bbo_and_tick(self):
        buy = contract('binance', 'PEPE', multiplier='1000', tick='0.001')
        sell = contract('bybit', 'PEPE', tick='0.000001')
        plan = make_plan([buy, sell], baseline_states={pair_key('PEPE', 'binance', 'bybit'): state()})
        quotes = {buy.market.key: quote_for(10, 10.01), sell.market.key: quote_for(0.01002, 0.010025)}
        (hint,), _ = self.scan(plan, quotes)
        self.assertEqual((hint.buy_key, hint.sell_key, hint.buy_bid), (buy.market.key, sell.market.key, 10))
        self.assertAlmostEqual(hint.est_net_bps, 20)
        quotes[sell.market.key] = quote_for(0.009999, 0.01001)
        self.assertEqual(self.scan(plan, quotes)[0], [])

    def test_gate_and_non_gate_timestamp_skew_boundaries(self):
        for ex, limit in (('gate', 0.30), ('okx', 1.50)):
            buy, sell, quotes = two_legs(sell_ex=ex)
            plan = make_plan([buy, sell], baseline_states={pair_key('BTC', 'binance', ex): state()})
            for skew, expected in ((limit, 1), (limit + 0.001, 0)):
                with self.subTest(exchange=ex, skew=skew):
                    quotes[sell.market.key] = replace(quotes[sell.market.key], exch_ts=WALL + skew,
                                                      has_exch_ts=ex != 'gate')
                    self.assertEqual(len(self.scan(plan, quotes)[0]), expected)

    def test_three_gross_modes_and_both_maker_sides(self):
        modes = dict(_gross_modes((100, 100.1), (100.2, 100.5)))
        self.assertAlmostEqual(modes['taker_taker'], (100.2 / 100.1 - 1) * 10_000)
        self.assertAlmostEqual(modes['maker_buy'], 20)
        self.assertAlmostEqual(modes['maker_sell'], (100.5 / 100.1 - 1) * 10_000)
        buy, sell, quotes = two_legs()
        plan = make_plan([buy, sell], baseline_states={v2(buy, sell): state(3)})
        (hint,), _ = self.scan(plan, quotes)
        self.assertEqual(hint.side_mode, 'maker_buy')
        self.assertAlmostEqual(hint.est_net_bps, 17)
        quotes[sell.market.key] = quote_for(100.2, 100.5)
        (hint,), _ = self.scan(plan, quotes)
        self.assertEqual(hint.side_mode, 'maker_sell')
        self.assertAlmostEqual(hint.est_net_bps, modes['maker_sell'] - 3)

    def test_directed_v2_and_reciprocal_v1_baseline(self):
        sell, buy, quotes = two_legs()
        quotes[sell.market.key], quotes[buy.market.key] = quotes[buy.market.key], quotes[sell.market.key]
        canonical = pair_key('BTC', 'binance', 'bybit')
        for baselines, expected_net in (
            ({canonical: state(40)}, 20 + 40 / 1.004),
            ({v2(buy, sell): state(7), v2(sell, buy): state(-22), canonical: state(40)}, 13),
        ):
            plan = make_plan([buy, sell], baseline_states=baselines)
            (hint,), _ = self.scan(plan, quotes)
            self.assertEqual(hint.buy_key, buy.market.key)
            self.assertAlmostEqual(hint.est_net_bps, expected_net)
        usdc_buy, usdc_sell = (contract(ex, 'BTC', quote='USDC') for ex in ('bybit', 'binance'))
        usdc_quotes = {usdc_buy.market.key: quotes[buy.market.key], usdc_sell.market.key: quotes[sell.market.key]}
        usdc_plan = make_plan([usdc_buy, usdc_sell], baseline_states={v2(usdc_sell, usdc_buy): state(), canonical: state()})
        self.assertEqual(self.scan(usdc_plan, usdc_quotes), ([], []))

    def test_dual_thresholds_and_prewarm_band(self):
        plan, quotes = market_round({'BTC': 0.2})
        plan = replace(plan, fee_bps_by_exchange={'binance': 2, 'bybit': 2})
        for excess, target, triggered, warmed in ((11, 1, 1, True), (13, 1, 0, True),
                                                   (11, 3, 0, True), (11, 5, 0, False), (25, 1, 0, False)):
            with self.subTest(excess=excess, target=target):
                hints, prewarm = self.scan(replace(plan, min_excess_bps=excess, min_target_net_bps=target), quotes)
                self.assertEqual(len(hints), triggered)
                self.assertCountEqual(prewarm, list(quotes) if warmed else [])
                if hints:
                    self.assertAlmostEqual(hints[0].est_net_bps, 12)

    def test_partial_convergence_does_not_cover_round_trip_fees(self):
        plan, quotes = market_round({'BTC': .30})
        plan = replace(plan, fee_bps_by_exchange={}, min_excess_bps=5, min_target_net_bps=5)
        # 30 bp excess, 24 bp fees: full net +6 bp, half-convergence net -9 bp.
        self.assertEqual(self.scan(plan, quotes), ([], []))
        (hint,), _ = self.scan(replace(plan, convergence_fraction=1.0), quotes)
        self.assertAlmostEqual(hint.est_net_bps, 6)

    def test_cross_quote_buffer_applies_to_both_thresholds(self):
        buy = contract('binance', 'BTC')
        sell = contract('bybit', 'BTC', quote='USDC')
        quotes = {buy.market.key: quote_for(100, 100.1), sell.market.key: quote_for(100.2, 100.25)}
        plan = make_plan([buy, sell], baseline_states={v2(buy, sell): state()})
        (hint,), _ = self.scan(plan, quotes)
        self.assertAlmostEqual(hint.est_net_bps, 17.5)
        self.assertFalse(self.scan(replace(plan, min_target_net_bps=8), quotes)[0])
        self.assertFalse(self.scan(replace(plan, min_excess_bps=18), quotes)[0])

    def test_tick_cap_has_no_residency_hysteresis(self):
        buy = contract('binance', 'BTC', tick='0.16')  # ~16 bp, between 15 and 16.5
        _, sell, quotes = two_legs()
        plan = make_plan([buy, sell], baseline_states={v2(buy, sell): state()},
                         ws_covered_keys=frozenset(quotes))
        self.assertEqual(self.scan(plan, quotes), ([], []))
        self.assertEqual(len(self.scan(replace(plan, max_open_tick_bps=16), quotes)[0]), 1)

    def test_snapshot_volume_cooldowns_baseline_limits_and_bad_values(self):
        buy, sell, quotes = two_legs()
        plan = make_plan([buy, sell], baseline_states={v2(buy, sell): state()})
        for changes in (dict(ready=False), dict(blocked=True), dict(mad_bps='10.1'), dict(baseline_bps='-51')):
            with self.subTest(changes=changes):
                self.assertEqual(self.scan(replace(plan, baseline_states={v2(buy, sell): state() | changes}), quotes),
                                 ([], []))
        self.assertEqual(self.scan(replace(plan, volumes_by_key={buy.market.key: 3_000_000}), quotes), ([], []))
        self.assertEqual(self.scan(replace(plan, cooldown_keys=frozenset({sell.market.key})), quotes), ([], []))
        quotes[buy.market.key] = quote_for(0, 100)
        self.assertEqual(self.scan(plan, quotes), ([], []))

    def test_ws_edge_dex_and_excluded_exchange_filters(self):
        buy, sell, quotes = two_legs()
        plan = make_plan([buy, sell], baseline_states={v2(buy, sell): state()}, ws_covered_keys=frozenset(quotes))
        self.assertEqual(len(self.scan(plan, quotes)[0]), 1)
        for changes in (dict(ws_covered_edges=frozenset({(sell.market.key, buy.market.key)})),
                        dict(excluded_exchanges=frozenset({'bybit'}))):
            self.assertEqual(self.scan(replace(plan, **changes), quotes), ([], []))
        for exchange in ('aster', 'hyperliquid', 'lighter'):
            with self.subTest(exchange=exchange):
                buy, sell, quotes = two_legs(sell_ex=exchange)
                self.assertEqual(self.scan(make_plan([buy, sell], baseline_states={v2(buy, sell): state()}), quotes),
                                 ([], []))


class SentinelLifecycleTests(unittest.TestCase):
    def test_gate_silent_generation_invalidation_and_memory_controls(self):
        plan, quotes = market_round({'BTC': 0.2})
        sentinel = Sentinel(plan=plan)
        self.assertEqual(sentinel.scan(plan, quotes, WALL, MONO), ([], []))
        sentinel.publish_open_gate(GATE_OPEN)
        self.assertEqual(len(sentinel.scan(plan, quotes, WALL, MONO)[0]), 1)
        sentinel.publish_open_gate(OpenGateSnapshot(False, 2, WALL + 1))
        self.assertIsNone(sentinel.pop_ready(MONO))
        sentinel.publish_open_gate(GATE_OPEN)
        self.assertEqual(sentinel.scan(plan, quotes, WALL, MONO), ([], []))
        sentinel.publish_open_gate(OpenGateSnapshot(True, 2, WALL + 2))
        sentinel.configure_polling(interval_s=3.0, prewarm_enabled=False)
        self.assertEqual(sentinel.snapshot_metrics()['poll_interval_s'], 3.0)
        self.assertEqual(sentinel.scan(plan, quotes, WALL, MONO)[1], [])
        sentinel.publish_plan(replace(plan, plan_gen=8))
        self.assertEqual(sentinel.scan(plan, quotes, WALL, MONO), ([], []))
        sentinel.configure_polling(paused=True)
        self.assertTrue(sentinel.snapshot_metrics()['paused'])
        self.assertEqual(sentinel.poll_once(), ([], []))

    def test_top_one_per_base_and_two_per_round(self):
        plan, quotes = market_round({'AAA': 0.22, 'BBB': 0.21, 'CCC': 0.20})
        third = contract('okx', 'AAA')
        quotes[third.market.key] = quote_for(100.4, 100.45)
        buy_key = contract('binance', 'AAA').market.key
        plan = replace(plan, instruments_by_key=dict(plan.instruments_by_key) | {third.market.key: third},
                       volumes_by_key=dict(plan.volumes_by_key) | {third.market.key: 2_000_000},
                       baseline_states=dict(plan.baseline_states) | {pair_key('AAA', 'binance', 'okx'): state()})
        sentinel = Sentinel(open_gate=GATE_OPEN)
        hints, _ = sentinel.scan(plan, quotes, WALL, MONO)
        self.assertEqual([(h.base, h.sell_key) for h in hints], [('AAA', third.market.key), ('BBB', 'bybit|future|BBBUSDT')])
        self.assertEqual(hints[0].buy_key, buy_key)
        self.assertIsNone(sentinel.pop_ready(MONO, max_inflight=99, current_inflight=2))
        self.assertEqual(sentinel.pop_ready(MONO, current_inflight=1), hints[0])

    def test_token_refill_one_per_second_and_direction_cooldown(self):
        sentinel = Sentinel(open_gate=GATE_OPEN)
        for elapsed, spreads, expected in (
            (0, {'AAA': 0.2, 'BBB': 0.2}, 2), (0.5, {'CCC': 0.2}, 0), (1, {'CCC': 0.2}, 1),
            (4.99, {'AAA': 0.2}, 0), (5.0, {'AAA': 0.2}, 1),
        ):
            with self.subTest(elapsed=elapsed):
                plan, quotes = market_round(spreads, MONO + elapsed)
                self.assertEqual(len(sentinel.scan(plan, quotes, WALL, MONO + elapsed)[0]), expected)

    def test_bounded_queue_replaces_lowest_and_expires_at_750ms(self):
        sentinel = Sentinel(open_gate=GATE_OPEN, trigger_rpm=1200)
        for i in range(4):
            now = MONO + i * 0.11
            plan, quotes = market_round({f'LOW{i}': 0.20, f'HIGH{i}': 0.30}, now)
            self.assertEqual(len(sentinel.scan(plan, quotes, WALL, now)[0]), 2)
        self.assertEqual(sentinel.snapshot_metrics()['queue_size'], 8)
        now = MONO + 0.45
        plan, quotes = market_round({'BEST': 0.50, 'WEAK': 0.15}, now)
        hints, _ = sentinel.scan(plan, quotes, WALL, now)
        self.assertEqual([h.base for h in hints], ['BEST'])
        self.assertEqual(sentinel.snapshot_metrics()['queue_replaced'], 1)
        self.assertEqual(sentinel.snapshot_metrics()['queue_dropped'], 1)
        self.assertEqual(sentinel.pop_ready(now), hints[0])
        self.assertIsNotNone(sentinel.pop_ready(MONO + .75))
        self.assertIsNone(sentinel.pop_ready(MONO + 0.751 + 0.33))
        self.assertEqual(sentinel.snapshot_metrics()['queue_expired'], 6)

    def test_rejection_backoff_is_directional_and_caps_at_60s(self):
        plan, quotes = market_round({'BTC': 0.2})
        sentinel = Sentinel(open_gate=GATE_OPEN)
        buy, sell = quotes
        now = MONO
        for delay in (10, 20, 40, 60, 60):
            sentinel.record_reject(buy, sell, now)
            early = now + delay - 0.01
            fresh = {k: replace(q, recv_mono=early) for k, q in quotes.items()}
            self.assertEqual(sentinel.scan(plan, fresh, WALL, early)[0], [])
            now += delay
            fresh = {k: replace(q, recv_mono=now) for k, q in quotes.items()}
            self.assertEqual(len(sentinel.scan(plan, fresh, WALL, now)[0]), 1)
        sentinel.record_reject(buy, sell, now)
        reverse = {buy: replace(quotes[sell], recv_mono=now), sell: replace(quotes[buy], recv_mono=now)}
        (hint,), _ = sentinel.scan(plan, reverse, WALL, now)
        self.assertEqual((hint.buy_key, hint.sell_key), (sell, buy))

    def test_storm_requires_more_than_twenty_and_expires_after_60s(self):
        now = [MONO]
        sentinel = Sentinel(open_gate=GATE_OPEN, mono_clock=lambda: now[0])
        for elapsed, spreads, expected in (
            (0, {f'COIN{i}': .20 for i in range(20)}, 2),
            (1, {f'COIN{i}': .20 for i in range(21)}, 0),
            (2, {'STRONG': .30}, 1), (60.99, {'OTHER': .20}, 0), (61.0, {'OTHER': .20}, 1),
        ):
            with self.subTest(elapsed=elapsed):
                now[0] = MONO + elapsed
                plan, quotes = market_round(spreads, now[0])
                plan = replace(plan, min_excess_bps=15, min_target_net_bps=7.5)
                self.assertEqual(len(sentinel.scan(plan, quotes, WALL, now[0])[0]), expected)
                self.assertEqual(sentinel.snapshot_metrics()['storm_active'], 1 <= elapsed < 61)
        self.assertEqual(sentinel.snapshot_metrics()['storm_activations'], 1)

    def test_poll_staggers_five_venues_and_survives_a_venue_failure(self):
        plan, _ = market_round({'BTC': .20})
        calls = []
        now = [MONO]

        def wait(seconds):
            now[0] += seconds
            return False

        def fetch(ex, deadline):
            calls.append((ex, now[0], deadline))
            if ex == 'okx':
                raise TimeoutError('fake timeout')
            rows = {'binance': [row_for(ex, 'BTCUSDT', '100', '100.1')],
                    'bybit': [row_for(ex, 'BTCUSDT', '100.2', '100.25')]}
            return batch_for(ex, rows.get(ex, []))

        sentinel = Sentinel(fetch, plan=plan, open_gate=GATE_OPEN, mono_clock=lambda: now[0], wall_clock=lambda: WALL)
        with patch.object(sentinel._stop_event, 'wait', side_effect=wait):
            (hint,), prewarm = sentinel.poll_once()
        self.assertEqual(hint.base, 'BTC')
        self.assertEqual([call[0] for call in calls], list(VENUES))
        for i, (_, started, deadline) in enumerate(calls):
            self.assertAlmostEqual(started, MONO + i * .020)
            self.assertLess(started, deadline)
            self.assertLessEqual(deadline - started, .250 + 1e-9)
            self.assertLessEqual(deadline, MONO + .700)
        self.assertCountEqual(prewarm, plan.instruments_by_key)
        self.assertEqual(sentinel.snapshot_metrics()['ticker_errors'], 1)

    def test_poll_caps_slow_venue_so_remaining_venues_are_not_starved(self):
        plan, _ = market_round({'BTC': .20})
        calls = []
        now = [MONO]

        def wait(seconds):
            now[0] += seconds
            return False

        def fetch(ex, deadline):
            started = now[0]
            calls.append((ex, started, deadline))
            if ex == 'binance':
                # Simulate a venue burning its full per-venue budget and timing out.
                now[0] = deadline
                return None
            # Remaining venues finish within realistic Tokyo warm RTT (25-65ms).
            now[0] += 0.065 if ex == 'bitget' else 0.025
            rows = {'bybit': [row_for('bybit', 'BTCUSDT', '100', '100.1')],
                    'okx': [row_for('okx', 'BTC-USDT-SWAP', '100.2', '100.25')]}
            return batch_for(ex, rows.get(ex, []))

        okx = contract('okx', 'BTC')
        plan = replace(
            plan,
            instruments_by_key=dict(plan.instruments_by_key) | {okx.market.key: okx},
            volumes_by_key=dict(plan.volumes_by_key) | {okx.market.key: 2_000_000},
            baseline_states=dict(plan.baseline_states) | {pair_key('BTC', 'bybit', 'okx'): state()},
        )
        sentinel = Sentinel(fetch, plan=plan, open_gate=GATE_OPEN, mono_clock=lambda: now[0], wall_clock=lambda: WALL)
        with patch.object(sentinel._stop_event, 'wait', side_effect=wait):
            (hint,), _ = sentinel.poll_once()
        self.assertEqual([c[0] for c in calls], list(VENUES))
        self.assertAlmostEqual(calls[0][2] - calls[0][1], 0.250)
        for ex, started, deadline in calls[1:]:
            self.assertGreaterEqual(deadline - started, 0.200, ex)
        self.assertEqual((hint.buy_key, hint.sell_key), ('bybit|future|BTCUSDT', okx.market.key))
        self.assertEqual(sentinel.snapshot_metrics()['ticker_unavailable'], 1)

        with self.assertRaisesRegex(ValueError, 'invalid_sentinel_venue_budget'):
            Sentinel(venue_budget_s=0)
        with self.assertRaisesRegex(ValueError, 'invalid_sentinel_venue_budget'):
            Sentinel(venue_budget_s=float('nan'))

    def test_daemon_recovers_from_a_round_exception_and_stops(self):
        sentinel = Sentinel(interval_s=.01)
        ran = threading.Event()
        thread_names = []

        def poll():
            thread = threading.current_thread()
            thread_names.append((thread.name, thread.daemon))
            if len(thread_names) == 1:
                raise RuntimeError('fake round failure')
            ran.set()
            return [], []

        with patch.object(sentinel, 'poll_once', side_effect=poll):
            sentinel.start()
            sentinel.start()
            try:
                self.assertTrue(ran.wait(1.0))
            finally:
                self.assertTrue(sentinel.stop(timeout=1.0))
        self.assertEqual(set(thread_names), {('exec-sentinel', True)})
        self.assertEqual(sentinel.snapshot_metrics()['round_errors'], 1)

    def test_poll_cannot_publish_across_a_gate_closure(self):
        plan, _ = market_round({'BTC': .20})
        calls = []

        def fetch(ex, _deadline):
            calls.append(ex)
            sentinel.publish_open_gate(OpenGateSnapshot(False, GATE_OPEN.gen, WALL + 1))
            sentinel.publish_open_gate(OpenGateSnapshot(True, GATE_OPEN.gen, WALL + 2))
            return batch_for(ex, [row_for(ex, 'BTCUSDT', '100', '100.1')])

        sentinel = Sentinel(fetch, plan=plan, open_gate=GATE_OPEN, mono_clock=lambda: MONO, wall_clock=lambda: WALL)
        with patch.object(sentinel._stop_event, 'wait', return_value=False):
            self.assertEqual(sentinel.poll_once(), ([], []))
        self.assertEqual(calls, ['binance'])
        self.assertIsNone(sentinel.pop_ready(MONO))


if __name__ == '__main__':
    unittest.main()
