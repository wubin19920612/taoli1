"""Round 25: sampled flat periods and contract-scoped mixed inventory."""
import tempfile
import unittest
from pathlib import Path

from tools.fill_sim.core import dec
from tools.crossex_exec.program_funding import OWNERSHIP_KEY, allocate_funding, observe_funding_ownership
from round15_simulator import ProgramWorld
from test_exec import setUpModule, tearDownModule


class FundingScopeTests(unittest.TestCase):
    def world(self):
        tmp = tempfile.TemporaryDirectory(); self.addCleanup(tmp.cleanup)
        w = ProgramWorld(path=Path(tmp.name)/'round25.db')
        self.addCleanup(w.close)
        w.advance(); w.open(); w.advance()
        return w

    def assert_income(self, w, amount, can_open=True):
        income = w.store.meta('external_income')
        self.assertTrue(income['verified'], income)
        self.assertEqual(w.engine.totals(), (dec(amount), dec(amount)))
        self.assertEqual(w.engine.can_open(), can_open, w.store.meta('stop_locks'))

    def user_open(self, w, leg):
        venue = w.venues[leg]
        venue.serial += 1
        venue.quantity = dec('.4')
        venue.live_position = dict(created=int(w.now*1000), id=str(venue.serial), funding='0')

    def user_close(self, w, leg):
        venue = w.venues[leg]
        venue.history.append(dict(venue.live_position, closed=int(w.now*1000)))
        venue.live_position = None
        venue.quantity = dec(0)

    def test_normal_flat_user_income_cannot_offset_reopened_program_loss(self):
        for leg in (0, 1):
            with self.subTest(leg=leg):
                w = self.world(); venue = w.venues[leg]
                w.engine.close_pair(w.store.pairs(active=True)[0], 'ordinary_close')
                w.advance()
                self.assertTrue(all(v.quantity == 0 for v in w.venues))
                w.now += 1; self.user_open(w, leg); w.advance()
                w.now += 1; venue.settle('90'); w.advance()
                w.now += 1; self.user_close(w, leg); w.advance()
                w.restart(); w.advance(3601); w.open()
                self.assertTrue(all(v.quantity > 0 for v in w.venues))
                venue.settle('-21'); w.advance()
                self.assert_income(w, '-21', False)
                self.assertIn('daily_loss', w.store.meta('stop_locks'))

    def test_flat_interior_excludes_both_signs_with_delayed_cash_and_restart(self):
        for leg in (0, 1):
            with self.subTest(leg=leg):
                w = self.world(); venue = w.venues[leg]
                w.engine.close_pair(w.store.pairs(active=True)[0], 'ordinary_close'); w.advance()
                w.now += 1; self.user_open(w, leg); w.advance()
                w.hide_cash = True
                w.now += 1; venue.settle('-90'); venue.settle('89'); w.advance()
                self.assertFalse(w.store.meta('external_income')['verified'])
                w.restart(); w.hide_cash = False; w.advance()
                self.assert_income(w, '0')

    def test_flat_sampling_boundaries_are_inclusive_and_adverse(self):
        w = self.world(); venue = w.venues[0]
        last_live = int(w.now*1000)
        w.engine.close_pair(w.store.pairs(active=True)[0], 'ordinary_close'); w.advance()
        first_flat = int(w.now*1000)
        w.advance(3602)
        last_flat = int(w.now*1000)
        w.open(); w.advance()
        self.assertTrue(all(v.quantity > 0 for v in w.venues))
        resumed = int(w.now*1000)
        state = w.store.meta(OWNERSHIP_KEY)
        row = dict(symbol=w.instruments[0].symbol)
        for at in (last_live, first_flat, last_flat, last_flat+1, resumed):
            with self.subTest(at=at):
                self.assertEqual(allocate_funding(state, 'crossex', row, at, dec(90)), (dec(0), True))
                self.assertEqual(allocate_funding(state, 'crossex', row, at, dec(-21)), (dec(-21), True))
        for value in (dec(-90), dec(90)):
            self.assertEqual(allocate_funding(state, 'crossex', row, first_flat+1, value), (dec(0), True))
        self.assertEqual(allocate_funding(state, 'crossex', row, resumed+1, dec(9)), (dec(9), False))

    def test_open_mixing_only_blocks_its_contract_and_keeps_full_expense(self):
        for leg in (0, 1):
            with self.subTest(leg=leg):
                w = self.world(); venue = w.venues[leg]
                own = venue.quantity
                venue.quantity += dec('.4'); venue.settle('90'); venue.settle('-1'); w.advance()
                self.assert_income(w, '-1')
                self.assertFalse(w.store.meta('position_mismatch'))
                entry = next(r for r in w.store.iter_orders(reduce_only=False) if r['leg'] == leg)
                with self.assertRaisesRegex(ValueError, 'external_contract_forbidden'):
                    w.engine.external.check_order(entry)
                other = next(r for r in w.store.iter_orders(reduce_only=False) if r['leg'] != leg)
                w.engine.check_order(other)
                w.engine.close_pair(w.store.pairs(active=True)[0], 'only_own')
                self.assertEqual(venue.quantity, dec('.4'))
                self.assertGreater(own, 0)
                w.advance(); self.assert_income(w, '-1')

    def test_missing_program_leg_still_blocks_globally(self):
        w = self.world()
        own = w.venues[0].quantity
        w.venues[0].quantity -= dec('.1'); w.advance()
        self.assertTrue(w.store.meta('position_mismatch'))
        self.assertFalse(w.engine.can_open())
        self.assertFalse(w.store.meta('external_income')['verified'])
        w.venues[0].quantity = own
        for _ in range(3):
            w.advance()
        self.assert_income(w, '0')

    def test_roundtrip_between_flat_samples_keeps_every_program_expense(self):
        w = self.world(); venue = w.venues[0]
        w.engine.close_pair(w.store.pairs(active=True)[0], 'first_close'); w.advance(3601)
        w.open(); venue.settle('-1')
        w.engine.close_pair(w.store.pairs(active=True)[0], 'second_close'); w.advance()
        self.assert_income(w, '-1')
        w.restart(); w.advance()
        self.assert_income(w, '-1')

    def test_changed_journal_and_stale_samples_cannot_extend_flat_interior(self):
        w = self.world()
        w.engine.close_pair(w.store.pairs(active=True)[0], 'ordinary_close'); w.advance(3601)
        old_orders = list(w.store.iter_orders())
        flat_snapshot = w.accounts.snapshot(); flat_at = w.now
        w.open()
        observe_funding_ownership(w.store, flat_snapshot, w.now+1, old_orders)
        state = w.store.meta(OWNERSHIP_KEY)
        for record in state['contracts'].values():
            self.assertEqual(record['flat_periods'][-1]['last_flat_ms'], int(flat_at*1000))
        w.advance(2)
        state = w.store.meta(OWNERSHIP_KEY)
        observe_funding_ownership(w.store, flat_snapshot, flat_at, list(w.store.iter_orders()))
        self.assertEqual(w.store.meta(OWNERSHIP_KEY), state)

    def test_clean_refresh_defers_ownership_until_publish_without_blackout(self):
        w = self.world()
        w.engine.close_pair(w.store.pairs(active=True)[0], 'ordinary_close')
        w.advance(3)
        w.advance(3)
        before_rev = w.store.meta(OWNERSHIP_KEY)['revision']
        before_income = w.store.meta('external_income')
        self.assertEqual(before_income['funding_ownership_revision'], before_rev)
        self.assertTrue(w.engine.can_open())

        observed_mid_refresh = {}
        orig_activity = w.accounts.program_activity

        def hooked_activity(contracts, start, end):
            observed_mid_refresh['rev'] = w.store.meta(OWNERSHIP_KEY)['revision']
            observed_mid_refresh['can_open'] = w.engine.can_open()
            w.now += 1
            return orig_activity(contracts, start, end)

        w.accounts.program_activity = hooked_activity
        w.now += 2
        w.engine.refresh_accounts()
        # During program_activity HTTP call, clean flat observation must NOT prematurely bump revision!
        self.assertEqual(observed_mid_refresh['rev'], before_rev)
        self.assertTrue(observed_mid_refresh['can_open'])
        # After atomic publish, revision advanced together with external_refresh_pending.
        after_publish_rev = w.store.meta(OWNERSHIP_KEY)['revision']
        self.assertGreater(after_publish_rev, before_rev)
        self.assertEqual(w.store.meta('external_income')['reason'], 'external_refresh_pending')
        self.assertTrue(w.engine._certify_refresh_pending_locally())
        self.assertTrue(w.engine.can_open())
        self.assertEqual(w.store.meta('external_income')['funding_ownership_revision'], after_publish_rev)

    def test_mixed_observation_during_refresh_persists_immediately_fail_closed(self):
        w = self.world()
        w.advance(2)
        before_rev = w.store.meta(OWNERSHIP_KEY)['revision']
        w.venues[0].quantity += dec('.4')  # external mixing on open program contract
        observed_mid_refresh = {}
        orig_activity = w.accounts.program_activity

        def hooked_activity(contracts, start, end):
            observed_mid_refresh['rev'] = w.store.meta(OWNERSHIP_KEY)['revision']
            observed_mid_refresh['can_open'] = w.engine.can_open()
            return orig_activity(contracts, start, end)

        w.accounts.program_activity = hooked_activity
        w.now += 2
        w.engine.refresh_accounts()
        self.assertGreater(observed_mid_refresh['rev'], before_rev)
        self.assertFalse(observed_mid_refresh['can_open'])

    def test_clean_first_then_mixed_second_anchors_interval_at_first_cutoff(self):
        w = self.world()
        w.advance(2)
        orig_activity = w.accounts.program_activity
        first_cutoff = {}

        def hooked_activity(contracts, start, end):
            first_cutoff['ms'] = int(w.now * 1000)
            w.venues[0].quantity += dec('.4')  # mixed appears BEFORE second snapshot
            w.now += 2
            return orig_activity(contracts, start, end)

        w.accounts.program_activity = hooked_activity
        w.now += 2
        w.engine.refresh_accounts()
        name = 'crossex|' + w.instruments[0].symbol
        intervals = w.store.meta(OWNERSHIP_KEY)['contracts'][name]['intervals']
        self.assertEqual(len(intervals), 1)
        self.assertEqual(intervals[0]['from_ms'], first_cutoff['ms'])
        self.assertIsNone(intervals[0]['to_ms'])

    def test_failed_activity_still_flushes_deferred_clean_first_observation(self):
        w = self.world()
        w.engine.close_pair(w.store.pairs(active=True)[0], 'ordinary_close')
        w.advance(3)
        w.advance(3)
        before_rev = w.store.meta(OWNERSHIP_KEY)['revision']
        w.now += 2
        expected_ms = int(w.now * 1000)

        def failing_activity(contracts, start, end):
            raise RuntimeError('activity_unavailable')

        w.accounts.program_activity = failing_activity
        w.engine.refresh_accounts()
        after = w.store.meta(OWNERSHIP_KEY)
        self.assertGreater(after['revision'], before_rev)
        for rec in after['contracts'].values():
            self.assertEqual(rec['last_ms'], expected_ms)

    def test_new_order_while_first_deferred_never_extends_flat_period(self):
        w = self.world()
        w.engine.close_pair(w.store.pairs(active=True)[0], 'ordinary_close')
        w.advance(3)
        w.advance(3)
        orig_last_flat = {k: v['flat_periods'][-1]['last_flat_ms']
                          for k, v in w.store.meta(OWNERSHIP_KEY)['contracts'].items()}
        orig_activity = w.accounts.program_activity

        def hooked_activity(contracts, start, end):
            # New entry arrives while clean first sample is deferred.
            w.open()
            w.now += 1
            return orig_activity(contracts, start, end)

        w.accounts.program_activity = hooked_activity
        w.now += 2
        w.engine.refresh_accounts()
        after = w.store.meta(OWNERSHIP_KEY)['contracts']
        for k, v in after.items():
            self.assertEqual(v['flat_periods'][-1]['last_flat_ms'], orig_last_flat[k])

    def test_normal_close_during_refresh_never_creates_false_mixed_interval(self):
        w = self.world()
        w.advance(2)
        orig_activity = w.accounts.program_activity

        def hooked_activity(contracts, start, end):
            # Normal partial reduction while clean first sample is deferred.
            pair = w.store.pairs(active=True)[0]
            w.engine.reduce(pair, 0, dec('.245'), 3)
            w.now += 1
            return orig_activity(contracts, start, end)

        w.accounts.program_activity = hooked_activity
        w.now += 2
        w.engine.refresh_accounts()
        contracts = w.store.meta(OWNERSHIP_KEY)['contracts']
        for name, rec in contracts.items():
            self.assertEqual(rec['intervals'], [], f'unexpected false mixed interval on {name}: {rec}')

    def test_publish_rollback_preserves_pending_and_flushes_in_finally(self):
        w = self.world()
        w.engine.close_pair(w.store.pairs(active=True)[0], 'ordinary_close')
        w.advance(3)
        w.advance(3)
        before_rev = w.store.meta(OWNERSHIP_KEY)['revision']
        before_cache_version = w.engine.account_cache.version
        w.now += 2
        expected_ms = int(w.now * 1000)

        orig_set_meta = w.store.set_meta
        failed_once = []

        def flaky_set_meta(key, value):
            if key == 'account_snapshot' and not failed_once:
                failed_once.append(True)
                raise RuntimeError('simulated_sqlite_failure')
            return orig_set_meta(key, value)

        w.store.set_meta = flaky_set_meta
        try:
            w.engine.refresh_accounts()
        finally:
            w.store.set_meta = orig_set_meta
        self.assertTrue(failed_once)
        # Failed publish must NOT leak uncommitted cache version, AND finally must still flush pending!
        self.assertIsNone(w.engine.account_cache.value)
        self.assertEqual(w.engine.account_cache.version, before_cache_version)
        after = w.store.meta(OWNERSHIP_KEY)
        self.assertGreater(after['revision'], before_rev)
        for rec in after['contracts'].values():
            self.assertEqual(rec['last_ms'], expected_ms)


if __name__ == '__main__':
    unittest.main()
