"""Offline P1-D checks using the production bus, journal and pricing paths."""
import math
import os
from dataclasses import replace
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from tools.crossex_exec import engine, maker, policy
from tools.crossex_exec.__main__ import Phase3Coordinator, next_floor_refresh_delay
from tools.crossex_exec.accounts import Accounts, FeeSnapshot
from tools.crossex_exec.settings import SCHEMA
from tools.crossex_exec.storage import Store
from tools.crossex_exec.trigger_bus import CandidateBus
from tools.fill_sim.core import Book, Market, Spec, dec


NOW = 190800.
MODE = 'CROSSEX_OPTW2_BUS_FLOOR_F1_MODE'


class RefreshTests(unittest.TestCase):
    def test_delay(self):
        for rem, expected in ((None, 10), (math.inf, 10), (math.nan, 10), (15, 10),
                              (5, 4.5), (.4, .25), (.25, .30), (.1, .25)):
            self.assertEqual(next_floor_refresh_delay(rem, 50, 50), expected)
        self.assertEqual(next_floor_refresh_delay(5, 1500, 500), 2)

    def test_schedule_uses_recent_p99(self):
        c = Phase3Coordinator.__new__(Phase3Coordinator)
        c.engine = engine.Engine.__new__(engine.Engine)
        c.engine.clock = lambda: NOW
        c.engine.sync_bus_floors = Mock(return_value=False)
        c.ws = SimpleNamespace(bus=SimpleNamespace(next_floor_wait=lambda now: 5))
        c._timings = dict(refresh_ms=[0] * 98 + [400, 2000], tick_ms=[100])
        with patch('time.monotonic', return_value=100):
            c._refresh_floors()
        self.assertEqual(c._next_floor_refresh, 104)


class FloorTests(unittest.TestCase):
    def setUp(self):
        env = patch.dict(os.environ, {MODE: 'live', 'CROSSEX_OPTW_P4B_FAST_PATH': '1',
                                      'CROSSEX_MAX_LEG_USD': '15'})
        env.start()
        self.addCleanup(env.stop)
        self.legs = [
            policy.Instrument(Market(venue, 'future', 'ETHUSDT'),
                              Spec('ETH', 'USDT', '1', '.0001', '.0001', '10', '1', '10000'),
                              f'{venue.upper()}_FUTURE_ETH_USDT', '.001', category='crypto')
            for venue in ('binance', 'bitget')]
        self.pair = tuple(i.market.key for i in self.legs)
        self.values = {k: rule['default'] for k, rule in SCHEMA.items()}
        self.values.update(min_excess_bps=10, min_target_net_bps=4, convergence_fraction=.7,
                           maker_enabled=1, order_usd_max=15, max_total_open_usd=300,
                           maker_hedge_buffer_bps=3)
        self.store = Store(':memory:')
        self.addCleanup(self.store.close)
        self.cross = dict(exchange_type='BINANCE', future_taker_fee='.00035', future_maker_fee='.00014')
        self.bitget = SimpleNamespace(fee=Mock(return_value='.0006'), maker_fee=Mock(return_value='.0002'))
        self.accounts = Accounts(SimpleNamespace(fees=lambda: [self.cross]), self.bitget, clock=lambda: NOW)
        self.accounts.fees(self.legs, refresh_leverage=False)
        self.e = engine.Engine(self.store, None, self.accounts, clock=lambda: NOW)
        self.addCleanup(self.e.close)
        self.e.settings.read = lambda: dict(values=self.values)
        self.bus = CandidateBus()
        self.bus.compile(self.legs)
        self.e.ws_books = SimpleNamespace(bus=self.bus)
        self.key = self.e._floor_edge_key(self.legs)[0]
        self.entry = SimpleNamespace(
            stats=dict(ready=True, blocked=False, baseline_bps='0', first_at=NOW-300, latest_at=NOW),
            reversed_stats=dict(baseline_bps='0'), since=NOW-engine.WINDOW_SECONDS, no_future=True,
            context=engine.arithmetic_context(), revision=self.store.baseline_revision(self.key))
        self.e.baseline._cache.get = lambda key: self.entry

    def coverage(self, expected):
        metrics = self.bus.floor_metrics(NOW)
        self.assertEqual((metrics['active'], metrics['valid']), (expected, expected))

    def level(self):
        self.e.sync_bus_floors()
        self.coverage(2)
        return self.bus._pair_floors[self.pair][0] * 10000

    def test_real_prune_continuity_and_external_watermark(self):
        # 真实活跃地板必然伴随当前 6h 窗口内的保留样本。
        self.store.db.execute('INSERT INTO baseline_samples VALUES (?,?,?,?)', (self.key, int(NOW // 30), NOW, '0'))
        self.store.db.commit()
        self.entry.revision = self.store.baseline_revision(self.key)
        self.level()
        # A historical import via SQL updates the revision trigger without a new bus publication.
        at = NOW - 36001
        self.store.db.execute('INSERT INTO baseline_samples VALUES (?,?,?,?)', (self.key, 1, at, '0'))
        self.store.db.commit()
        self.entry.revision = self.store.baseline_revision(self.key)
        self.coverage(2)
        self.assertEqual(self.store.prune_expired_baseline_samples(NOW), 1)
        self.assertEqual(self.store.meta('baseline_samples_pruned_before'), NOW - 36000)
        self.assertEqual(self.store.baseline_revision(self.key)[2], at)
        self.coverage(2)
        self.level()
        self.store.set_meta('baseline_samples_pruned_before', NOW - 100)
        self.coverage(0)

    def test_strict_window_boundary(self):
        self.level()
        with patch('tools.crossex_exec.storage.BASELINE_SAMPLE_RETENTION_SECONDS', 21600):
            self.store.add_baseline_samples([('other', 1, NOW-21601, '0')], NOW, prune=False)
            self.coverage(2)
            self.assertEqual(self.store.prune_expired_baseline_samples(NOW), 1)
        self.coverage(0)

    def test_modes_and_shadow(self):
        self.assertAlmostEqual(self.level(), 19 / .7 - 1)
        self.values['maker_enabled'] = 0
        self.assertAlmostEqual(self.level(), 23 / .7 - 1)
        self.values['maker_enabled'] = 1
        del os.environ[MODE]
        self.assertEqual(engine.bus_floor_f1_mode(), 'shadow')
        self.assertAlmostEqual(self.level(), 9)
        for bound, reject in ((.002, True), (.003, False)):
            c = SimpleNamespace(bounds=(-math.inf, bound, .001))
            self.assertEqual(self.e._f1_shadow_reject(c, self.legs, self.entry.stats, self.values), reject)
        diag = self.e.ws_diag_metrics()
        self.assertEqual(diag['bus_floor_f1_mode'], 'shadow')
        self.assertEqual(diag['bus_floor_f1_shadow'], dict(total=2, would_reject=1, false_reject=0))
        os.environ[MODE] = 'off'
        self.assertAlmostEqual(self.level(), 9)
        os.environ[MODE] = 'LIVE'
        with self.assertRaisesRegex(ValueError, '^invalid_bus_floor_f1_mode$'):
            engine.bus_floor_f1_mode()
        self.assertAlmostEqual(self.level(), 9)
        self.assertEqual(self.e.ws_diag_metrics()['bus_floor_f1_error'], 'invalid_bus_floor_f1_mode')

    def test_shadow_detects_forced_review_disagreement(self):
        os.environ.update({MODE: 'shadow', 'CROSSEX_OPTW_REJECT_PREFLIGHT': '0'})
        e = self.e
        e.phase3_mode = 1
        e.ws_markets = dict(zip(self.pair, self.legs))
        e.market = SimpleNamespace(mapping=e.ws_markets)
        e.external = Mock()
        e.opening_limits = Mock()
        e.universe.resolve = lambda legs: legs
        e.ws_covered = lambda legs: True
        e._ws_legs = lambda legs: []
        e._observe_stop_file = Mock()
        e._require_pair_baseline = Mock(return_value=self.entry.stats)
        e._require_current_mapping = Mock()
        e.accounts.check_instruments = Mock()
        e.fees_for = Mock(return_value=['.00035', '.0006'])
        e._phase3_funding = Mock(return_value=[dict(rate='0'), dict(rate='0')])
        e.check_cached_volumes = Mock(return_value=[2000000, 2000000])
        e._review_entry = Mock(return_value=([], {}, {}, False))
        candidate = SimpleNamespace(buy_key=self.pair[0], sell_key=self.pair[1], first_seen_at=NOW,
                                    received_at=(NOW, NOW), bounds=(.002, .001, .001))
        with patch.object(engine, 'validate_resolved_market'):
            e._review_claimed({}, NOW, candidate=candidate)
        e._review_entry.assert_called_once()
        self.assertEqual(e.ws_diag_metrics()['bus_floor_f1_shadow'],
                         dict(total=1, would_reject=1, false_reject=1))

    def test_evidence_and_expiry(self):
        t, m, ver = self.accounts.fee_snapshot_bundle()
        for rates, lower in ((t, '-.0001'), (m, '-.0051')):
            key = self.pair[1]
            snap = rates.pop(key)
            with patch.object(self.accounts, 'fee_snapshot_bundle', return_value=(t, m, ver)):
                self.assertAlmostEqual(self.level(), 9)
                for rate, age in ((snap.rate, 3600), (snap.rate, 3601), (snap.rate, -1),
                                  (lower, 0), ('.02', 0), ('NaN', 0)):
                    rates[key] = FeeSnapshot(rate, NOW-age)
                    self.assertAlmostEqual(self.level(), 9)
                rates[key] = FeeSnapshot(snap.rate, NOW-3598)
                self.assertGreater(self.level(), 26)
                self.assertEqual(self.bus._pair_floors[self.pair][2], NOW+2)
            rates[key] = snap
        other = replace(self.legs[1], spec=replace(self.legs[1].spec, quote='USDC'))
        legs = [self.legs[0], other]
        self.assertEqual(engine._floor_level(legs, self.values, NOW, dec(0), (t, m)),
                         engine._floor_level(legs, self.values, NOW, dec(0), None))
        m[self.pair[1]] = FeeSnapshot('-.005', NOW)
        self.assertEqual(engine._certified_fee_floor_bps(self.legs, self.values, NOW, -200, 10, t, m),
                         (dec('12.886'), NOW + 3600))

    def test_fee_change_and_inflight_publication(self):
        old = self.level()
        version = self.accounts.fee_version
        self.cross.update(future_taker_fee='.0001', future_maker_fee='0')
        self.bitget.fee.return_value = '.0001'
        self.bitget.maker_fee.return_value = '0'
        publish = self.bus.set_pair_floors

        def race(*args, **kwargs):
            self.accounts.fees(self.legs, refresh_leverage=False)
            self.assertGreater(self.accounts.fee_version, version)
            self.coverage(0)
            publish(*args, **kwargs)

        with patch.object(self.bus, 'set_pair_floors', side_effect=race), patch.object(self.bus.hub, 'notify') as wake:
            self.e.sync_bus_floors()
            wake.assert_any_call('floor_refresh')
        self.coverage(0)
        self.assertLess(self.level(), old)

    def test_real_review_grid(self):
        t, m, _ = self.accounts.fee_snapshot_bundle()
        fees = [t[k].rate for k in self.pair]
        funding = [dict(rate='0', history_ok=True, captured_at=NOW, interval=28800,
                        next=NOW+3600, max_abs_24h='0') for _ in self.legs]
        volumes = [2000000, 2000000]
        oi = [dict(usd=30000, at=NOW, unit_verified=True, market_key=k) for k in self.pair]

        def book(bid, ask):
            return Book([[str(bid), '10']], [[str(ask), '10']], NOW, NOW)

        passed = [0, 0, 0]
        rejected = [0, 0, 0]
        for baseline in range(-200, 201, 20):
            bps = dec(baseline)
            for route in range(3):
                values = dict(self.values, maker_enabled=int(route != 0))
                level, expiry = engine._floor_level(self.legs, values, NOW, bps, (t, m))
                self.assertIsNotNone(expiry)
                for offset in (26, 29, 30, 31, 32, 33, 34, 35, 36, 40):
                    sell = 100 + (bps + offset) / 100
                    books = [book('99.999', '100'), book(sell, sell + dec('.001'))]
                    try:
                        if route == 0:
                            result = policy.review(self.legs, books, fees, funding, volumes, NOW,
                                                   baseline_bps=bps, quantity='.12', min_excess_bps=10,
                                                   min_target_net_bps=4, convergence_fraction=.7,
                                                   limit_guard_mode='off')
                            gross = dec(result['gross_bps'])
                        else:
                            key = self.pair[route-1]
                            quote = maker.quote_maker(self.legs, books, fees, {key: m[key].rate},
                                                      funding, volumes, bps, values, 300, 15, oi, NOW)
                            self.assertEqual(quote['maker_leg'], route-1)
                            gross = bps + dec(quote['excess_bps'])
                    except ValueError as error:
                        self.assertEqual(str(error), 'review_rejected')
                        rejected[route] += 1
                        continue
                    passed[route] += 1
                    self.assertGreater(gross, dec(level) * 10000, (baseline, route, offset))
        self.assertTrue(all(passed) and all(rejected), (passed, rejected))
        self.assertGreaterEqual(sum(passed), 200)


if __name__ == '__main__':
    unittest.main()
