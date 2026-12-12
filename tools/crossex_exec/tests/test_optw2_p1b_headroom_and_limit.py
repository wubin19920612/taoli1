import os
import unittest
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import Mock, patch

from tools.crossex_exec import maker, policy
from tools.crossex_exec.admission import OpeningLimits
from tools.crossex_exec.engine import Engine
from tools.crossex_exec.external import route_symbol
from tools.crossex_exec.limits import HardLimits
from tools.crossex_exec.program_risk import journal_fingerprint
from tools.crossex_exec.settings import SCHEMA
from tools.crossex_exec.storage import Store
from tools.fill_sim.core import Book, Market, Spec, day, dec


NOW = 190800
HEADROOM = 'CROSSEX_OPTW2_SELL_HEDGE_EXEC_HEADROOM_BPS'
GUARD = 'CROSSEX_OPTW2_TAKER_LIMIT_GUARD_MODE'
REF = dec('100.381')


def book(bid, ask):
    return Book([[str(bid), '10']], [[str(ask), '10']], NOW, NOW)


class MarketCase(unittest.TestCase):
    def setUp(self):
        env = patch.dict(os.environ, CROSSEX_MAX_LEG_USD='15')
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop(HEADROOM, None)
        os.environ.pop(GUARD, None)
        self.instruments = [
            policy.Instrument(Market(venue, 'future', 'ETHUSDT'),
                              Spec('ETH', 'USDT', '1', '.0001', '.0001', '10', '1', '10000'),
                              f'{venue.upper()}_FUTURE_ETH_USDT', '.001', category='crypto')
            for venue in ('gate', 'bybit')]
        self.values = {key: rule['default'] for key, rule in SCHEMA.items()}
        self.values.update(order_usd_max=15, max_total_open_usd=300, maker_enabled=1,
                           min_excess_bps=5, min_target_net_bps=4, convergence_fraction=.9)
        self.fees = ['.0005', '.000465']
        self.rates = {self.instruments[0].market.key: '0'}
        self.funding = [dict(rate='0', history_ok=True, captured_at=NOW, interval=28800,
                             next=NOW + 3600, max_abs_24h='0') for inst in self.instruments]
        self.volumes = [2000000, 2000000]
        self.interests = [dict(usd=30000, at=NOW, unit_verified=True, market_key=inst.market.key)
                          for inst in self.instruments]
        self.store = Store(':memory:')
        self.addCleanup(self.store.close)


class SellHeadroom(MarketCase):
    def reserve(self, ask='100.461', available=300):
        self.books = [book('100.000', '100.180'), book(REF, ask)]
        return maker.quote_maker(self.instruments, self.books, self.fees, self.rates, self.funding,
                                 self.volumes, 0, self.values, available, 15, self.interests, NOW)['reservation']

    def select(self, reservation, bid):
        self.books[1] = book(bid, '100.500')
        return maker.select_hedge_price(reservation, dict(config_at_open=dict(values=self.values)),
                                        self.books[1], self.books[0], reservation['quantity'],
                                        self.instruments, self.fees, NOW, 1)

    def test_frozen_and_one_step_down(self):
        old = self.reserve()
        frozen = deepcopy(old)
        os.environ[HEADROOM] = '5'
        self.assertEqual(self.select(old, '100.382'), (None, 'leg_notional_limit'))
        self.assertEqual(old, frozen)
        fresh = self.reserve()
        for key in ('hedge_limit_price', 'hedge_emergency_limit_price'):
            self.assertEqual(old[key], fresh[key])
        previous, quantity = dec(old['quantity']), dec(fresh['quantity'])
        upper = REF * dec('1.0005')
        self.assertLessEqual(previous * REF, 15)
        self.assertGreater(previous * upper, 15)
        self.assertEqual(previous - quantity, dec('.0001'))
        self.assertEqual(dec(fresh['hedge_exec_max_usd']), quantity * upper)
        self.assertLessEqual(quantity * upper, 15)
        self.assertLessEqual(quantity * upper, dec(self.interests[1]['usd']) * dec(self.values['oi_fraction']))
        self.assertEqual(dec(fresh['hedge_max_usd']), quantity * dec(fresh['hedge_limit_price']))
        self.assertEqual(self.select(fresh, '100.482'), (None, 'leg_notional_limit'))

    def test_pair_budget_includes_improvement_above_ask(self):
        os.environ[HEADROOM] = '5'
        available = dec('29.90')
        reservation = self.reserve('100.390', available)
        quantity = dec(reservation['quantity'])
        buy, sell = map(dec, reservation['reserved_upper_price'])
        self.assertEqual(sell, REF * dec('1.0005') * self.instruments[1].multiplier)
        self.assertLessEqual(quantity * (buy + sell), available)
        self.assertGreater((quantity + dec('.0001')) * (buy + sell), available)

    def test_configuration(self):
        for raw in ('-1', '51', 'abc', 'NaN', 'Inf', 'True'):
            with self.subTest(raw=raw), patch.dict(os.environ, {HEADROOM: raw}), self.assertRaisesRegex(
                    ValueError, '^invalid_hedge_headroom_bps$'):
                self.reserve()
        for raw, expected in (('', 0), ('50', 50)):
            with patch.dict(os.environ, {HEADROOM: raw}):
                self.assertEqual(maker._sell_hedge_headroom_bps(), expected)

    def proof(self, at):
        return dict(verified=True, scope='program', funding_verified=True, funding_daily_verified=True,
                    snapshot_version=1, revision=0, equity_revision=0, day=day(at), captured_at=at,
                    program_daily='0', program_total='0', program_upnl='0', program_funding='0',
                    program_funding_total='0', program_journal=journal_fingerprint(self.store))

    def check_release(self, bid):
        os.environ[HEADROOM] = '5'
        reservation = self.reserve()
        price, reason = self.select(reservation, bid)
        self.assertIsNone(reason)
        self.assertEqual(price, dec(reservation['hedge_limit_price']))
        quantity = reservation['quantity']
        pair = dict(id='p', state='OPENING', maker_phase='HEDGE_PENDING', entry_mode='maker_taker',
                    instruments=[inst.dump() for inst in self.instruments], maker_reservation=reservation,
                    config_at_open=dict(values=self.values), funding=self.funding,
                    certified_proof_anchor=self.proof(NOW - 6))
        self.store.pair(pair)
        posted = reservation['maker_price']
        self.store.save_order(dict(pair_id='p', cid='maker', leg=0, side='buy', instrument=pair['instruments'][0],
                                   position_side='long', reduce_only=False, role='maker_open', created_at=NOW - 2,
                                   quantity=quantity, price=posted, state='TERMINAL', time_in_force='POC',
                                   filled=quantity, average_price=posted, vwap=posted, fee='.001'))
        key = '|'.join((*route_symbol(pair['instruments'][0]), 'long'))
        snapshot = dict(equity_by_venue=dict(crossex='200', bitget='200'), margins=[4, 4], liabilities=[],
                        positions={key: quantity}, notionals={key: str(dec(posted) * dec(quantity))},
                        captured_at=NOW, snapshot_version=1)
        self.store.set_meta('account_equity_baseline', snapshot['equity_by_venue'])
        self.store.set_meta('account_snapshot_version', 1)
        self.store.set_meta('external_income', self.proof(NOW))
        hedge = dict(pair_id='p', cid='hedge', leg=1, side='sell', instrument=pair['instruments'][1],
                     position_side='short', reduce_only=False, role='hedge_open', created_at=NOW - 2,
                     quantity=quantity, price=str(price), reserved_hedge_authorized=True)
        maker.release_edge(reservation, self.books, hedge, self.instruments, self.fees, dec(0), self.funding,
                           0, self.values, OpeningLimits(), NOW)
        limits = HardLimits(self.store, lambda: snapshot, dict(CROSSEX_MAX_LEG_USD='15',
                            CROSSEX_MAX_TOTAL_USD='300'), clock=lambda: NOW)
        self.store.save_order(dict(hedge, state='INTENT', filled='0'))
        limits.check_order(hedge, books=self.books)
        self.assertLessEqual(limits.exposure(snapshot, hedge), 300)
        self.store.save_order(dict(hedge, state='SENT', filled='0'))
        self.assertIsNotNone(limits.recheck_reserved_release('hedge', snapshot, hedge_exec_price=bid))

    def test_release_one_tick(self):
        self.check_release('100.382')

    def test_release_near_five_bps(self):
        self.check_release('100.431')


class TakerGuard(MarketCase):
    def review(self, bid='100.265', **kwargs):
        return policy.review(self.instruments, [book('99.900', '100.000'), book(bid, '100.500')],
                             self.fees, self.funding, self.volumes, NOW, baseline_bps=0, quantity='.1',
                             min_excess_bps=5, min_target_net_bps=4, convergence_fraction='.9', **kwargs)

    def test_guard_modes(self):
        for bid, expected in (('100.265', '4.55'), ('100.260', '4.1')):
            with self.subTest(bid=bid):
                off = self.review(bid, limit_guard_mode='off')
                self.assertEqual(dec(off['target_net_bps']), dec(expected))
                self.assertLess(dec(off['limit_target_net_bps']), 0)
                self.assertNotIn('limit_guard_shadow_reject', off)
                self.assertEqual(self.review(bid), dict(off, limit_guard_shadow_reject=True))
                with self.assertRaisesRegex(ValueError, '^review_rejected$') as caught:
                    self.review(bid, limit_guard_mode='live')
                self.assertTrue(caught.exception.limit_guard_rejected)

    def test_positive_and_exact_threshold(self):
        os.environ[GUARD] = ' LIVE '
        healthy = self.review('100.400')
        self.assertGreater(dec(healthy['limit_target_net_bps']), 0)
        with self.assertRaisesRegex(ValueError, '^review_rejected$'):
            self.review('100.400', min_limit_target_net_bps=healthy['limit_target_net_bps'])

    def test_invalid_mode(self):
        for raw in ('', 'observe', 'true'):
            with patch.dict(os.environ, {GUARD: raw}), self.assertRaisesRegex(
                    ValueError, '^invalid_taker_limit_guard_mode$'):
                self.review()

    def test_engine_counters_and_maker_fallback(self):
        universe = SimpleNamespace(mapping={inst.market.key: inst for inst in self.instruments},
                                   check_identity_prices=Mock())
        engine = Engine(self.store, universe, Mock(cross=None, bitget=None),
                        config=dict(CROSSEX_RISK_SCOPE='dedicated_account'), clock=lambda: NOW)
        self.addCleanup(engine.close)
        engine._cached_or_fetch_oi_payloads = Mock(return_value=self.interests)
        engine.account_cache.read = Mock(return_value={})
        engine.limits.exposure = Mock(return_value=dec(0))
        engine.reference_snapshot = Mock(return_value={})
        engine._check_outlier = Mock(return_value={})
        engine.maker_fees_for = Mock(return_value=self.rates)
        engine.baseline.short_window_assessment = Mock(return_value=dict(persistent=False, effective_baseline_bps=0))
        books = [book('99.900', '100.000'), book('100.265', '100.500')]
        args = self.instruments, self.fees, self.funding, self.volumes, dict(baseline_bps=0), dict(values=self.values)
        with patch('tools.crossex_exec.engine.value_open_interests', return_value=self.interests):
            options = dict(prefetched_book_attempt=(books, [], NOW, NOW))
            shadow = engine.opening_review(*args, **options)[1]
            self.assertTrue(shadow['limit_guard_shadow_reject'])
            self.assertEqual(engine._ws_funnel['taker_limit_guard_shadow_reject'], 1)
            os.environ[GUARD] = 'live'
            with self.assertRaisesRegex(ValueError, '^review_rejected$') as caught:
                engine.opening_review(*args, **options)
            self.assertTrue(caught.exception.limit_guard_rejected)
            self.assertEqual(engine._ws_funnel['taker_limit_guard_live_reject'], 1)
            _, quote, _, fallback = engine._review_entry(*args, **options)
            self.assertTrue(fallback)
            self.assertEqual(quote['reservation']['hedge_leg'], 1)
            self.assertEqual(engine._ws_funnel['maker_quoted'], 1)
