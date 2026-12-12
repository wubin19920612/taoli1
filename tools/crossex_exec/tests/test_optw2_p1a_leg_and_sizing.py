"""Offline Maker admission and discrete sizing regressions."""
from collections import Counter
from dataclasses import replace
from itertools import product
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from tools.crossex_exec import maker, sizing
from tools.crossex_exec.admission import AdmissionError, OpeningLimits
from tools.crossex_exec.engine import Engine
from tools.crossex_exec.policy import Instrument
from tools.crossex_exec.settings import SCHEMA
from tools.fill_sim.core import Book, Market, Spec, dec


NOW = 190800


def inputs():
    instruments = [
        Instrument(Market(ex, 'future', 'ETHUSDT'),
                   Spec('ETH', 'USDT', '1', '.001', '.001', '10', '1', '10000'),
                   f'{ex.upper()}_FUTURE_ETH_USDT', '.01', category='crypto')
        for ex in ('binance', 'bitget')
    ]
    values = {k: v['default'] for k, v in SCHEMA.items()}
    values.update(maker_enabled=1, min_excess_bps=8)
    return dict(
        instruments=instruments,
        books=[Book([['99.45', '10']], [['100.55', '10']], NOW, NOW),
               Book([['100.99', '10']], [['101.01', '10']], NOW, NOW)],
        taker_fees=['.0002', '.0003'], maker_fees={i.market.key: '0' for i in instruments},
        funding=[dict(rate='0', history_ok=True, captured_at=NOW, interval=28800,
                      next=NOW + 3600, max_abs_24h='0') for _ in instruments],
        turnovers=[2000000, 2000000], baseline_bps=0, values=values, available_usd=300,
        leg_cap_usd=150, open_interests=[
            dict(usd=1000000, unit_verified=True, at=NOW, market_key=i.market.key) for i in instruments],
        now=NOW,
    )


class LegAdmission(unittest.TestCase):
    def setUp(self):
        a = self.args = inputs()
        failure = ValueError('review_rejected')
        failure.maker_context = a['books'], 0, a['open_interests'], a['available_usd']
        e = self.engine = Engine.__new__(Engine)
        e.clock = Mock(return_value=NOW)
        e.opening_review = Mock(side_effect=failure)
        e.maker_fees_for = Mock(return_value=a['maker_fees'])
        e._trading_fx_band = Mock(return_value=None)
        e.limits = SimpleNamespace(leg=150)
        e.opening_limits = OpeningLimits()
        e.reference_snapshot = Mock(return_value=dict(at=NOW, mids=dict(binance=100, bitget=101, okx=100)))
        e._ws_funnel = Counter()
        e._ws_maker_leg_rejects = Counter()
        e._check_outlier = Mock(wraps=e._check_outlier)

    def review(self):
        a = self.args
        return self.engine._review_entry(a['instruments'], a['taker_fees'], a['funding'],
                                         a['turnovers'], 0, dict(values=a['values']))

    def test_alternate_sell_leg_passes_both_checks(self):
        buy, sell = maker.quote_maker_candidates(**self.args)
        self.assertEqual((buy['maker_leg'], sell['maker_leg']), (0, 1))
        self.assertGreater(dec(buy['target_net_bps']), dec(sell['target_net_bps']))
        self.assertEqual(maker.quote_maker(**self.args), buy)
        _, quote, evidence, is_maker = self.review()
        self.assertTrue(is_maker)
        self.assertEqual(quote['maker_leg'], 1)
        self.assertEqual(evidence['outlier_exchange'], 'bitget')
        calls = self.engine._check_outlier.call_args_list
        self.assertEqual([c.args[4] for c in calls],
                         [buy['excess_bps'], sell['excess_bps'], sell['raw_excess_bps']])
        self.assertEqual(calls[0].args[0].outlier_share, dec('.7'))
        self.engine.reference_snapshot.assert_called_once()
        for call in calls:
            self.assertIs(call.args[0], calls[0].args[0])
            self.assertIs(call.args[3], calls[0].args[3])
        self.assertEqual(self.engine._ws_funnel['maker_quoted'], 1)
        self.assertEqual(self.engine._ws_funnel['maker_outlier_alt_leg_rescued'], 1)
        self.assertEqual(self.engine._ws_funnel['maker_outlier_rejected'], 0)

    def test_buffer_cannot_dilute_required_share(self):
        a = self.args
        a['books'][0] = Book([['99.50', '10']], [['100.50', '10']], NOW, NOW)
        a['values']['maker_hedge_buffer_bps'] = 15
        del a['maker_fees'][a['instruments'][1].market.key]
        q = maker.quote_maker(**a)
        self.assertLess(dec(q['excess_bps']) * dec('.7'), 100)
        self.assertGreater(dec(q['raw_excess_bps']) * dec('.7'), 100)
        with self.assertRaisesRegex(AdmissionError, 'not_single_venue_outlier'):
            self.review()
        self.assertEqual([c.args[4] for c in self.engine._check_outlier.call_args_list],
                         [q['excess_bps'], q['raw_excess_bps']])

    def test_hard_failure_stops_on_either_check(self):
        for reason, raw in product(('too_few_venues', 'fx_unavailable'), (False, True)):
            with self.subTest(reason=reason, raw=raw):
                error = AdmissionError(reason)
                checks = self.engine._check_outlier
                checks.reset_mock()
                checks.side_effect = [{}, error] if raw else [error]
                with self.assertRaises(AdmissionError) as caught:
                    self.review()
                self.assertIs(caught.exception, error)
                self.assertEqual(checks.call_count, 2 if raw else 1)

    def test_both_rejected_counted_once(self):
        errors = [AdmissionError('not_single_venue_outlier') for _ in range(2)]
        self.engine._check_outlier.side_effect = errors
        with self.assertRaises(AdmissionError) as caught:
            self.review()
        self.assertIn(caught.exception, errors)
        self.assertEqual(self.engine._check_outlier.call_count, 2)
        self.assertEqual(self.engine._ws_funnel['maker_outlier_rejected'], 1)

    def test_legacy_stub_without_raw_excess(self):
        legacy = maker.quote_maker_candidates(**self.args)[1]
        del legacy['raw_excess_bps']
        with patch.object(maker, 'quote_maker', return_value=legacy) as stub:
            self.assertIs(self.review()[1], legacy)
        stub.assert_called_once()
        self.assertEqual(stub.call_args.kwargs, {})
        self.engine._check_outlier.assert_called_once()

    def test_available_pair_budget_hits_largest_step(self):
        a = self.args
        a['books'][:] = [Book([['100', '10']], [['100.01', '10']], NOW, NOW),
                         Book([['101', '10']], [['102', '10']], NOW, NOW)]
        del a['maker_fees'][a['instruments'][1].market.key]
        a['available_usd'] = '24.2'
        q = maker.quote_maker(**a)
        self.assertEqual(dec(q['sizing']['stepped_down_from']), dec('.120'))
        self.assertEqual(dec(q['quantity']), dec('.119'))
        self.assertLessEqual(dec(q['quantity']) * 202, dec('24.2'))
        self.assertGreater((dec(q['quantity']) + dec('.001')) * 202, dec('24.2'))


class StepSearch(unittest.TestCase):
    def setUp(self):
        a = inputs()
        self.oi = a['open_interests']
        self.legs = [replace(i, spec=replace(i.spec, qty_step='1', min_qty='1', min_notional='15'))
                     for i in a['instruments']]
        self.books = [Book([['9.99', '40']], [['10', '4'], ['10.01', '40']], NOW, NOW),
                      Book([['10.20', '50']], [['10.21', '50']], NOW, NOW)]

    def smaller(self, cap, edge, *, search_all_segments=True):
        high = dec(12)
        fills, limits = sizing._quote(self.legs, self.books, high)
        return sizing._smaller_plan(self.legs, self.books, dec(1), high, fills, limits, dec(cap), edge,
                                    search_all_segments=search_all_segments)

    def test_first_not_overwritten_by_lower_interval(self):
        self.assertEqual(self.smaller(130, lambda q, *_: q == 5)[0], 5)

    def test_upper_clipped_by_cap_or_max_qty(self):
        self.assertEqual(self.smaller(85, lambda *_: True)[0], 8)
        self.legs[1] = replace(self.legs[1], spec=replace(self.legs[1].spec, max_qty='7.5'))
        self.assertEqual(self.smaller(130, lambda *_: True)[0], 7)

    def test_grid_against_exhaustive_feasible_quantities(self):
        # Within a price interval, the edge holds up to a quantity ceiling.
        for step, minimum, cap, ceiling in product(('1', '.5'), (15, 35, 55), (85, 130), (2, 5, 7, 12)):
            with self.subTest(step=step, minimum=minimum, cap=cap, ceiling=ceiling):
                legs = [replace(i, spec=replace(i.spec, qty_step=step, min_notional=str(minimum),
                                                max_qty='11')) for i in self.legs]
                config = dict(order_usd_max=cap, depth_fraction='.5', oi_fraction='.0005')

                def edge(q, fills, limits):
                    return q <= ceiling and dec(fills[0]['deepest']) >= dec('10.01')

                feasible = {}
                for unit in range(1, int(11 / dec(step)) + 1):
                    q = unit * dec(step)
                    fills, limits = sizing._quote(legs, self.books, q)
                    if q >= 1 and all(minimum <= q * dec(p) <= cap for p in limits) and edge(q, fills, limits):
                        feasible[q] = limits
                plan = sizing.size_plan(legs, self.books, self.oi, config, 300, NOW,
                                        depth_band_bps=20, edge_check=edge, search_all_segments=True)
                actual = dec(plan['quantity'])
                self.assertLessEqual(actual, 11)
                self.assertEqual(actual % dec(step), 0)
                for p in plan['limits']:
                    self.assertTrue(minimum <= actual * dec(p) <= cap)
                if feasible:
                    self.assertIn(actual, feasible)
                    self.assertEqual(plan['limits'], feasible[actual])
                else:
                    self.assertNotIn('stepped_down_from', plan)


if __name__ == '__main__':
    unittest.main()
