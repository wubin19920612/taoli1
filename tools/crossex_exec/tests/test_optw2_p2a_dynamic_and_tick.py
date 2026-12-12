"""Offline P2-A checks with real maker pricing, sizing and release review."""
from collections import Counter
from dataclasses import replace
import os
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from tools.crossex_exec import maker
from tools.crossex_exec.admission import AdmissionError, OpeningLimits
from tools.crossex_exec.engine import Engine
from tools.crossex_exec.policy import Instrument
from tools.crossex_exec.settings import SCHEMA
from tools.fill_sim.core import Book, Market, Spec, dec


NOW = 190800
DYN = 'CROSSEX_OPTW2_DYNAMIC_HEDGE_'
TICK = 'CROSSEX_OPTW2_INSIDE_TICK_'
PREF = 'CROSSEX_OPTW2_LEG_PREF_'


def book(bid, ask, bq='10', aq='10'):
    return Book([[bid, bq]], [[ask, aq]], NOW, NOW)


def inputs():
    legs = [Instrument(Market(ex, 'future', 'ETHUSDT'),
                       Spec('ETH', 'USDT', '1', '.001', '.001', '5', '1', '10000'),
                       f'{ex.upper()}_FUTURE_ETH_USDT', '.01', category='crypto')
            for ex in ('binance', 'bitget')]
    values = {key: rule['default'] for key, rule in SCHEMA.items()}
    values.update(maker_enabled=1, min_excess_bps=8, min_target_net_bps=4,
                  maker_hedge_buffer_bps=2, order_usd_max=15, max_total_open_usd=300)
    return dict(instruments=legs, books=[book('100', '100.04'), book('101', '101.04')],
                taker_fees=['.0002', '.0003'], maker_fees={i.market.key: '0' for i in legs},
                funding=[dict(rate='0', history_ok=True, captured_at=NOW, interval=28800,
                              next=NOW + 3600, max_abs_24h='0') for _ in legs],
                turnovers=[2000000, 2000000], baseline_bps=0, values=values, available_usd=300,
                leg_cap_usd=15, open_interests=[
                    dict(usd=1000000, unit_verified=True, at=NOW, market_key=i.market.key) for i in legs],
                now=NOW)


class MakerCase(unittest.TestCase):
    def setUp(self):
        env = patch.dict(os.environ, {}, clear=True)
        env.start()
        self.addCleanup(env.stop)
        self.a = inputs()

    def quotes(self, **kwargs):
        return {q['maker_leg']: q for q in maker.quote_maker_candidates(**self.a, **kwargs)}

    def release(self, q):
        a = self.a
        order = dict(role='maker_open', leg=q['maker_leg'], quantity=q['quantity'], price=q['maker_price'])
        return maker.release_edge(q['reservation'], a['books'], order, a['instruments'], a['taker_fees'],
                                  dec(0), a['funding'], dec(a['baseline_bps']), a['values'], OpeningLimits(), NOW)

    def test_config_and_off(self):
        original = self.quotes()
        for prefix, reader, field, default, maximum in (
                (DYN, maker.dynamic_hedge_config, 'MAX_BPS', 4, 6),
                (TICK, maker.inside_tick_config, 'MAX_COST_BPS', 1, 2),
                (PREF, maker.leg_pref_config, 'TOLERANCE_BPS', 2, 4)):
            self.assertEqual(reader(), ('off', default))
            for bad in ('', 'unknown', 'on'):
                with patch.dict(os.environ, {prefix + 'MODE': bad}), self.assertRaises(ValueError):
                    reader()
            for bad in ('', 'nan', 'inf', '-1', 'oops', str(maximum + 1)):
                with patch.dict(os.environ, {prefix + field: bad}), self.assertRaises(ValueError):
                    reader()
            with patch.dict(os.environ, {prefix + 'MODE': ' LiVe ', prefix + field: f' {maximum} '}):
                self.assertEqual(reader(), ('live', maximum))
            os.environ[prefix + 'MODE'] = 'off'
        self.assertEqual(self.quotes(), original)
        for q in original.values():
            self.assertNotIn('hedge_pricing_price', q)
            self.assertNotIn('hedge_depth_limit_price', q['reservation'])
            self.assertNotIn('inside_tick_applied', q)

    def test_three_prices_both_sides(self):
        original = self.quotes()
        os.environ[DYN + 'MODE'] = 'live'
        for cap in (4, 6):
            os.environ[DYN + 'MAX_BPS'] = str(cap)
            quotes = self.quotes()
            for m, deepest in enumerate((dec(101), dec('100.04'))):
                q, old = quotes[m], original[m]
                r = q['reservation']
                anchor = dec(old['hedge_limit_price'])
                limit = dec(r['hedge_limit_price'])
                self.assertTrue(q['dynamic_hedge_widened'])
                self.assertEqual(dec(q['hedge_pricing_price']), anchor)
                self.assertEqual(dec(r['hedge_depth_limit_price']), anchor)
                self.assertEqual(r['hedge_emergency_limit_price'], old['reservation']['hedge_emergency_limit_price'])
                self.assertTrue(limit > anchor if m else limit < anchor)
                self.assertLessEqual(abs(limit / deepest - 1) * 10000, cap)
                self.assertGreater((abs(limit - deepest) + dec('.01')) / deepest * 10000, cap)
                self.assertEqual(q['raw_excess_bps'], old['raw_excess_bps'])
                self.assertLess(dec(q['target_net_bps']), dec(old['target_net_bps']))
                self.assertEqual(self.release(q), dec(q['excess_bps']))

    def test_depth_at_quote_and_release(self):
        os.environ[DYN + 'MODE'] = 'live'
        a = self.a
        del a['maker_fees'][a['instruments'][1].market.key]
        a['values']['depth_fraction'] = '.5'
        a['instruments'] = [replace(i, spec=replace(i.spec, min_qty='.1')) for i in a['instruments']]
        q = self.quotes()[0]
        a['books'][1] = Book([['101', '.25'], ['100.96', '10']], [['101.04', '10']], NOW, NOW)
        self.assertEqual(dec(q['hedge_limit_price']), dec('100.96'))
        with self.assertRaisesRegex(ValueError, 'review_rejected'):
            self.quotes()
        with self.assertRaisesRegex(ValueError, 'maker_adverse_book'):
            self.release(q)
        # Control case with the legacy single-price depth rule.
        legacy = dict(q['reservation'])
        del legacy['hedge_depth_limit_price']
        self.assertEqual(self.release(dict(q, reservation=legacy)), dec(q['excess_bps']))

    def test_profit_grid_search(self):
        a = self.a
        a['taker_fees'] = ['0', '0']
        a['books'][1] = book('100.115', '100.15')
        os.environ[DYN + 'MODE'] = 'live'
        for tick in ('.001', '.000001'):
            a['instruments'][1] = replace(a['instruments'][1], tick=tick)
            q = self.quotes()[0]
            self.assertEqual(dec(q['hedge_limit_price']), dec('100.080'))
            self.assertEqual(dec(q['target_net_bps']), 4)
            self.assertGreater(dec(q['hedge_pricing_price']), dec(q['hedge_limit_price']))
        os.environ[DYN + 'MAX_BPS'] = '2'
        self.assertNotIn('dynamic_hedge_widened', self.quotes()[0])

    def test_budget_oi_and_stepped_sizing(self):
        a = self.a
        a['available_usd'] = '24.2'
        a['books'][1] = book('101', '102')
        for oi in (22000, 1000000):
            a['open_interests'][0]['usd'] = oi
            with patch.dict(os.environ, {DYN + 'MODE': 'live', TICK + 'MODE': 'live'}):
                quotes = self.quotes()
            for m in (0, 1):
                q = quotes[m]
                qty = dec(q['quantity'])
                r = q['reservation']
                self.assertEqual(dec(q['sizing']['limits'][m]), dec(q['maker_price']))
                self.assertLessEqual(qty * sum(map(dec, r['reserved_upper_price'])), dec('24.2'))
                for usd in (qty * dec(q['maker_price']), dec(r['hedge_exec_max_usd']), dec(r['hedge_max_usd'])):
                    self.assertLessEqual(usd, min(15, oi * dec('.0005')))
                self.assertTrue(q['inside_tick_applied'])
        self.assertIn('stepped_down_from', quotes[0]['sizing'])

    def test_no_profitable_widening_keeps_base_reservation(self):
        self.a['taker_fees'] = ['0', '0']
        self.a['books'][1] = book('100.11', '100.17')
        self.a['available_usd'] = '23'
        old = self.quotes()[0]
        os.environ[DYN + 'MODE'] = 'live'
        q = self.quotes()[0]
        self.assertEqual(q['reservation'], old['reservation'])
        self.assertNotIn('dynamic_hedge_widened', q)

    def test_inside_fixed_and_dynamic_grid(self):
        os.environ[TICK + 'MODE'] = 'live'
        for grid in (None, 'hyperliquid'):
            self.a['instruments'] = [replace(i, price_grid_kind=grid, sz_decimals=3,
                                             tick='.001' if grid else '.01') for i in self.a['instruments']]
            quotes = self.quotes()
            for m, expected in enumerate(('100.01', '101.03')):
                q = quotes[m]
                self.assertTrue(q['inside_tick_applied'])
                self.assertEqual(dec(q['maker_price']), dec(expected))
                self.assertEqual(dec(q['sizing']['limits'][m]), dec(expected))
                self.assertEqual(self.release(q), dec(q['excess_bps']))

    def test_narrow_or_expensive_tick(self):
        os.environ[TICK + 'MODE'] = 'live'
        self.a['books'] = [book('100', '100.01'), book('101', '101.01')]
        for q in self.quotes().values():
            self.assertNotIn('inside_tick_applied', q)
        self.a['books'] = [book('90', '90.05'), book('91', '91.05')]
        for q in self.quotes().values():
            self.assertNotIn('inside_tick_applied', q)

    def test_tick_fallback_and_diag(self):
        self.a['taker_fees'] = ['0', '0']
        self.a['books'][1] = book('100.11', '100.17')
        old = self.quotes()[0]
        self.assertEqual(dec(old['target_net_bps']), 4)
        os.environ[TICK + 'MODE'] = 'live'
        diag, legs = Counter(), Counter()
        self.assertEqual(self.quotes(_diag=diag, _leg_diag=legs)[0], old)
        self.assertEqual(legs, {'quoted': 2})
        self.assertEqual(diag, {'maker_full': 2})

    def test_shadow_preserves_reservation(self):
        old = self.quotes()
        os.environ.update({DYN + 'MODE': 'shadow', TICK + 'MODE': 'shadow'})
        diag, legs = Counter(), Counter()
        for m, q in self.quotes(_diag=diag, _leg_diag=legs).items():
            self.assertTrue(q['inside_tick_shadow_eligible'])
            self.assertNotEqual(q['dynamic_hedge_shadow_price'], q['hedge_limit_price'])
            self.assertEqual(q['reservation'], old[m]['reservation'])
            self.assertEqual(q['sizing'], old[m]['sizing'])
        self.assertEqual(legs, {'quoted': 2})
        self.assertEqual(diag, {'maker_full': 2})


class Preference(unittest.TestCase):
    def setUp(self):
        env = patch.dict(os.environ, {}, clear=True)
        env.start()
        self.addCleanup(env.stop)
        a = self.a = inputs()
        failure = ValueError('review_rejected')
        failure.maker_context = a['books'], 0, a['open_interests'], a['available_usd']
        e = self.engine = Engine.__new__(Engine)
        e.clock = lambda: NOW
        e.opening_review = Mock(side_effect=failure)
        e.maker_fees_for = Mock(return_value=a['maker_fees'])
        e._trading_fx_band = Mock(return_value=None)
        e.limits = SimpleNamespace(leg=15)
        e.opening_limits = OpeningLimits()
        e.reference_snapshot = Mock(return_value={})
        e._ws_funnel = Counter()
        e._check_outlier = Mock(return_value={'outlier_exchange': 'binance'})
        quotes = {q['maker_leg']: q for q in maker.quote_maker_candidates(**a)}
        self.primary, self.alt = quotes[0], quotes[1]
        self.primary.update(target_net_bps='12', hedge_depth_mult='7', hedge_depth_usd='100')
        self.alt.update(target_net_bps='10', hedge_depth_mult='7', hedge_depth_usd='100')

    def review(self):
        a = self.a
        return self.engine._review_entry(a['instruments'], a['taker_fees'], a['funding'],
                                         a['turnovers'], 0, dict(values=a['values']))

    def select(self, mode):
        os.environ[PREF + 'MODE'] = mode
        with patch.object(maker, '_quote_maker_candidates_impl', return_value=(self.primary, self.alt)):
            return self.review()[1]

    def test_off_first_only_and_live_double_checks(self):
        e = self.engine
        self.assertIs(self.select('off'), self.primary)
        self.assertEqual(e._check_outlier.call_count, 2)
        e._check_outlier.reset_mock()
        self.assertIs(self.select('live'), self.alt)
        self.assertEqual([c.args[4] for c in e._check_outlier.call_args_list],
                         [q[field] for q in (self.primary, self.alt) for field in ('excess_bps', 'raw_excess_bps')])
        self.assertEqual(e._check_outlier.call_args.args[0].outlier_share, dec('.7'))
        self.assertEqual(e._ws_funnel['leg_pref_live_flipped'], 1)
        self.assertEqual(e._ws_funnel['maker_outlier_alt_leg_rescued'], 0)

    def test_shadow_and_outside_tolerance(self):
        self.assertIs(self.select('shadow'), self.primary)
        self.assertEqual(self.engine._ws_funnel['leg_pref_shadow_flipped'], 1)
        self.primary['target_net_bps'] = '12.5'
        self.assertIs(self.select('live'), self.primary)
        self.assertEqual(self.engine._ws_funnel['leg_pref_live_flipped'], 0)

    def test_preference_priority(self):
        e = self.engine
        e._check_outlier.return_value = {'outlier_exchange': 'bitget'}
        self.primary['hedge_depth_mult'] = '5.99'
        self.assertIs(self.select('live'), self.alt)
        self.primary['hedge_depth_mult'] = '6'
        self.assertIs(self.select('live'), self.primary)
        e._check_outlier.return_value = {'outlier_exchange': 'okx'}
        # Leg 1 has the tighter relative spread.
        self.assertIs(self.select('live'), self.alt)
        self.a['books'][:] = [book('100', '100.04'), book('100', '100.04', aq='1')]
        self.assertIs(self.select('live'), self.alt)
        self.primary['hedge_depth_usd'] = '101'
        self.assertIs(self.select('live'), self.primary)
        self.primary['hedge_depth_usd'] = '100'
        self.a['books'][:] = [book('100', '100'), book('100', '100')]
        self.assertIs(self.select('live'), self.primary)
        self.a['turnovers'][1] += 1
        self.assertIs(self.select('live'), self.alt)

    def test_rescue_and_hard_failure(self):
        checks = self.engine._check_outlier
        checks.side_effect = [{}, AdmissionError('not_single_venue_outlier'), {}, {}]
        self.assertIs(self.select('live'), self.alt)
        self.assertEqual(self.engine._ws_funnel['maker_outlier_alt_leg_rescued'], 1)
        checks.side_effect = [{}, {}, {}, AdmissionError('too_few_venues')]
        with self.assertRaises(AdmissionError):
            self.select('live')

    def test_combined_hits_only_for_winner(self):
        for mode in ('shadow', 'live'):
            os.environ.update({DYN + 'MODE': mode, TICK + 'MODE': mode, PREF + 'MODE': mode})
            self.engine._check_outlier.reset_mock()
            self.review()
            self.assertEqual(self.engine._check_outlier.call_count, 4)
            self.assertEqual(self.engine._ws_funnel[f'dynamic_hedge_{mode}_widened'], 1)
            metric = 'inside_tick_live_applied' if mode == 'live' else 'inside_tick_shadow_eligible'
            self.assertEqual(self.engine._ws_funnel[metric], 1)


if __name__ == '__main__':
    unittest.main()
