"""Deployment limits apply only to new exposure, including after review."""
import json
import os
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from tools.crossex_exec.engine import Engine
from tools.crossex_exec.external import route_symbol
from tools.crossex_exec.limits import HardLimits
from tools.crossex_exec.maker import quote_maker
from tools.crossex_exec.program_risk import journal_fingerprint
from tools.crossex_exec.settings import (DEPLOYMENT_CEILING_ENV, SCHEMA, Settings,
                                         deployment_ceiling_breaches, deployment_ceilings)
from tools.crossex_exec.storage import Store
from tools.crossex_exec.tests.test_exec import instrument, intent
from tools.fill_sim.core import Book, day, dec


CAPS = dict(CROSSEX_DEPLOY_MAX_ORDER_USD='15', CROSSEX_DEPLOY_MAX_TOTAL_OPEN_USD='300')
SAFE = dict(order_usd_max=15, max_total_open_usd=300)


class DeploymentParsingTests(unittest.TestCase):
    def test_explicit_mapping_isolated_and_legacy_total_only_tightens(self):
        with patch.dict(os.environ, CAPS, clear=True):
            self.assertEqual(deployment_ceilings(), SAFE)
            self.assertEqual(deployment_ceilings({}), {})
            self.assertEqual(deployment_ceilings(dict(CROSSEX_MAX_TOTAL_USD='50')), {})
            self.assertEqual(deployment_ceilings(dict.fromkeys(DEPLOYMENT_CEILING_ENV.values(), '')), {})
        for legacy in ('250', '400'):
            config = dict(CAPS, CROSSEX_MAX_TOTAL_USD=legacy, CROSSEX_DEPLOY_MAX_OPEN_PAIRS='2',
                          CROSSEX_DEPLOY_MAX_MAKER_ORDER_USD='7.5', CROSSEX_DEPLOY_MAX_DAILY_LOSS_STOP_USD='8',
                          CROSSEX_DEPLOY_MAX_TOTAL_LOSS_STOP_USD='65')
            parsed = deployment_ceilings(config)
            self.assertEqual(parsed, dict(order_usd_max=15, max_total_open_usd=min(int(legacy), 300),
                                          max_open_pairs=2, maker_order_usd_max=7.5,
                                          daily_loss_stop_usd=8, total_loss_stop_usd=65))
            self.assertIs(type(parsed['max_open_pairs']), int)

    def test_invalid_values_fail_fast(self):
        for name, key in DEPLOYMENT_CEILING_ENV.items():
            bounds = SCHEMA[name]
            invalid = [True, False, None, 'bad', 'NaN', float('inf'), '-Inf', '-1',
                       bounds['min'] - 1, bounds['max'] + 1]
            if bounds['integer']:
                invalid += ['1.5', '2.00000000000000000001']
            for raw in invalid:
                with self.subTest(name=name, raw=raw), self.assertRaisesRegex(
                        ValueError, '^deployment_cap_config_invalid$'):
                    deployment_ceilings({**CAPS, key: raw})

    def test_partial_breaches_reject_invalid_runtime_types(self):
        self.assertEqual(deployment_ceiling_breaches({'order_usd_max': 15}, SAFE), {})
        for value in (False, None, '10', float('nan'), float('inf'), -5, 15.1):
            self.assertEqual(deployment_ceiling_breaches({'order_usd_max': value}, SAFE),
                             {'order_usd_max': dict(value=value, ceiling=15)})


class DeploymentAdmissionTests(unittest.TestCase):
    def setUp(self):
        self.now = 172800 + 18000
        self.store = Store(':memory:')
        self.addCleanup(self.store.close)

    def engine(self, config):
        engine = Engine(self.store, SimpleNamespace(mapping={}), SimpleNamespace(cross=None, bitget=None),
                        config=dict(config, CROSSEX_RISK_SCOPE='dedicated_account'),
                        stop_file=Path(__file__).with_suffix('.STOP'), clock=lambda: self.now)
        self.addCleanup(engine.close)
        engine.risk = 'RUN'
        engine.last_reconcile = self.now
        return engine

    def test_update_rejects_partial_repair_and_preserves_record_and_audit(self):
        settings = Settings(self.store, config=CAPS)
        with self.assertRaisesRegex(ValueError, 'deployment_cap_exceeded'):
            settings.update({'order_usd_max': 15}, source='admin_api')
        self.assertIsNone(self.store.meta('runtime_config'))
        before = settings.update(SAFE, source='admin_api')
        audit = settings.audit()
        settings.describe()['deployment_ceilings'].clear()
        self.assertEqual(settings.ceilings, SAFE)
        with self.assertRaisesRegex(ValueError, 'deployment_cap_exceeded'):
            settings.update(dict(order_usd_max=16, maker_enabled=1), source='admin_api')
        self.assertEqual(settings.read(), before)
        self.assertEqual(settings.audit(), audit)

    def test_missing_and_unreadable_config_alerts_are_bounded_without_stops(self):
        engine = self.engine(CAPS)
        self.assertEqual(engine.settings.ceiling_breaches(), {
            'order_usd_max': dict(value=50, ceiling=15),
            'max_total_open_usd': dict(value=600, ceiling=300)})
        with patch.object(engine, 'alert', wraps=engine.alert) as alert:
            for _ in range(5):
                self.assertFalse(engine.can_open())
            alert.assert_called_once_with('deployment_cap_exceeded', details=engine.settings.ceiling_breaches())
            self.store.set_meta('runtime_config', dict(version=1, values=dict(order_usd_max=10)))
            self.assertFalse(engine.can_open())
            self.assertEqual(alert.call_count, 2)
            self.now += 61
            self.assertFalse(engine.can_open())
            self.assertEqual(alert.call_count, 3)
            self.store.set_meta('runtime_config', dict(version=1, values=SAFE))
            engine.last_reconcile = self.now
            self.assertTrue(engine.can_open())
            self.store.set_meta('runtime_config', dict(version='broken'))
            for _ in range(5):
                self.assertFalse(engine.can_open())
            self.assertEqual(alert.call_count, 4)
        self.assertFalse(engine.stops)
        events = self.store.events()
        self.assertEqual(sum(e['kind'] == 'CONFIG_DEFAULTS_ALERT' for e in events), 1)
        alerts = [json.loads(e['value'])['reason'] for e in events if e['kind'] == 'ALERT']
        self.assertEqual(alerts, ['deployment_cap_exceeded'] * 4)

    def test_corrupt_config_blocks_even_when_defaults_fit(self):
        engine = self.engine(dict(CROSSEX_DEPLOY_MAX_OPEN_PAIRS='3'))
        self.store.set_meta('runtime_config', dict(version=1, values=dict(max_open_pairs=True)))
        self.assertFalse(engine.can_open())
        with self.assertRaisesRegex(ValueError, 'config_unreadable'):
            engine.check_send_config({}, [])

    def test_failed_alert_write_cannot_interrupt_position_management(self):
        engine = self.engine(CAPS)
        with patch.object(self.store, 'defer_event', side_effect=OSError('unavailable')) as emit:
            self.assertFalse(engine.can_open())
            self.assertFalse(engine.can_open())
            emit.assert_called_once()
        self.assertFalse(engine.stops)
        engine.check_order(intent(reduce=True))

    def test_send_revalidates_current_and_frozen_config(self):
        engine = self.engine(CAPS)
        instruments = [instrument(), instrument('bitget')]
        engine.market.mapping = {i.market.key: i for i in instruments}
        frozen = engine.settings.update(SAFE, source='admin_api')
        engine.check_send_config(dict(config_at_open=frozen), instruments)
        wrong = dict(frozen, values=dict(frozen['values'], order_usd_max=50))
        with self.assertRaisesRegex(ValueError, 'deployment_cap_exceeded'):
            engine.check_send_config(dict(config_at_open=wrong), instruments)
        self.store.set_meta('runtime_config', dict(version='bad'))
        for pair in ({}, dict(config_at_open=frozen)):
            with self.assertRaisesRegex(ValueError, 'deployment_cap_exceeded'):
                engine.check_send_config(pair, instruments)

    def test_notional_limits_even_without_frozen_config(self):
        config = dict(CAPS, CROSSEX_DEPLOY_MAX_MAKER_ORDER_USD='10', CROSSEX_RISK_SCOPE='dedicated_account')
        limits = HardLimits(self.store, lambda: dict(margins=[4, 4], liabilities=[]), config)
        order = intent(quantity='.15')
        with patch.object(limits, 'check_equity', return_value=False), patch.object(
                limits, 'exposure', return_value=dec(300)) as exposure:
            limits.check_order(order)
            for change in (dict(price='100.01'), dict(role='maker_open')):
                with self.assertRaisesRegex(ValueError, 'leg_notional_limit'):
                    limits.check_order(dict(order, **change))
            exposure.return_value = dec('300.01')
            with self.assertRaisesRegex(ValueError, 'total_notional_limit'):
                limits.check_order(order)
            # 非 reduce_only 且未经冻结预留授权的任意角色均不得绕过部署硬顶。
            for fake_role in ('maker_hedge', 'hedge_open', 'close', 'repair', 'maker_reduce'):
                with self.assertRaisesRegex(ValueError, 'leg_notional_limit'):
                    limits.check_order(dict(order, role=fake_role, quantity='.2'))
        with patch.object(limits, 'snapshot', side_effect=AssertionError('closing needs no snapshot')):
            for role in ('close', 'repair', 'maker_reduce'):
                limits.check_order(dict(order, role=role, reduce_only=True, quantity='10'))

    def test_reserved_hedge_survives_corruption_between_authorization_and_release(self):
        instruments = [instrument(), instrument('bitget')]
        values = {k: v['default'] for k, v in SCHEMA.items()}
        funding = [dict(rate='0', history_ok=True, captured_at=self.now, interval=28800,
                        next=self.now + 3600, max_abs_24h='0') for _ in instruments]
        quote = quote_maker(
            instruments=instruments,
            books=[Book([['100', 10]], [['100.01', 10]], self.now), Book([['101', 10]], [['101.01', 10]], self.now)],
            taker_fees=['.0002', '.0003'], maker_fees={instruments[0].market.key: '0'},
            funding=funding, turnovers=[2000000, 2000000], baseline_bps=0, values=values,
            available_usd=300, leg_cap_usd=150,
            open_interests=[dict(usd=1000000, unit_verified=True, at=self.now, market_key=i.market.key) for i in instruments],
            now=self.now,
        )
        r = quote['reservation']
        cert = lambda at: dict(verified=True, scope='program', funding_verified=True, funding_daily_verified=True,
                               snapshot_version=1, revision=0, equity_revision=0, day=day(at), captured_at=at,
                               program_daily='0', program_total='0', program_upnl='0',
                               program_journal=journal_fingerprint(self.store), program_funding='0', program_funding_total='0')
        pair = dict(id='p', state='OPENING', maker_phase='HEDGE_PENDING', entry_mode='maker_taker',
                    instruments=[i.dump() for i in instruments], maker_reservation=r,
                    config_at_open=dict(values=values), funding=funding, certified_proof_anchor=cert(self.now - 6))
        self.store.pair(pair)
        maker_ord = dict(pair_id='p', cid='maker', leg=0, side='buy', instrument=pair['instruments'][0],
                         position_side='long', reduce_only=False, role='maker_open', created_at=self.now - 2,
                         quantity='.12', price=r['maker_price'], state='TERMINAL', time_in_force='POC',
                         filled='.1', average_price=r['maker_price'], vwap=r['maker_price'], fee='.001')
        self.store.save_order(maker_ord)
        key = '|'.join((*route_symbol(maker_ord['instrument']), 'long'))
        snapshot = dict(equity_by_venue=dict(crossex='200', bitget='200'), margins=[4, 4], liabilities=[],
                        positions={key: '.1'}, notionals={key: str(dec(r['maker_price']) * dec('.1'))},
                        captured_at=self.now, snapshot_version=1)
        self.store.set_meta('account_equity_baseline', snapshot['equity_by_venue'])
        self.store.set_meta('account_snapshot_version', 1)
        self.store.set_meta('external_income', cert(self.now))
        hedge = dict(pair_id='p', cid='hedge', leg=1, side='sell', instrument=pair['instruments'][1],
                     position_side='short', reduce_only=False, role='hedge_open', created_at=self.now - 2,
                     quantity='.1', price=r['hedge_limit_price'], reserved_hedge_authorized=True)
        limits = HardLimits(self.store, lambda: snapshot, dict(CROSSEX_DEPLOY_MAX_ORDER_USD='5',
                            CROSSEX_DEPLOY_MAX_TOTAL_OPEN_USD='5'), clock=lambda: self.now)
        self.store.save_order(dict(hedge, state='INTENT', filled='0'))
        limits.check_order(hedge)
        self.store.save_order(dict(hedge, state='SENT', filled='0'))
        self.store.set_meta('runtime_config', dict(version='corrupt'))
        self.assertIsNotNone(limits.recheck_reserved_release(hedge['cid'], snapshot))

    def test_no_deployment_limits_preserves_legacy_fallback(self):
        engine = self.engine(dict(CROSSEX_MAX_TOTAL_USD='300'))
        self.assertEqual(engine.limits.total, 300)
        self.assertEqual(engine.limits.deploy_ceilings, {})
        self.assertNotIn('deployment_ceilings', engine.settings.describe())
        engine.settings.update(dict(order_usd_max=50), source='admin_api')
        self.store.set_meta('runtime_config', dict(version='broken'))
        self.assertTrue(engine.settings.read()['fallback'])
        with patch.object(engine, 'alert') as alert:
            self.assertTrue(engine.can_open())
            engine.check_send_config({}, [])
            alert.assert_not_called()

    def test_management_and_api_service_enforce_file_config_ceilings_without_process_env(self):
        import tempfile
        from tools.crossex_exec.api import APIService
        from tools.crossex_exec.management import Management

        file_cfg = dict(
            CAPS,
            CROSSEX_EXEC_API_TOKEN='read-tok',
            CROSSEX_EXEC_ADMIN_TOKEN='admin-tok',
            CROSSEX_EXEC_API_BIND='127.0.0.1:8795',
        )
        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / 'caps.db'
            with Store(db_path):
                pass
            with patch.dict(os.environ, {}, clear=True):
                svc = APIService(file_cfg, db_path, lambda *a, **kw: None)
                try:
                    described = svc.management.get('config')
                    self.assertEqual(described['deployment_ceilings'], SAFE)
                    version = described['version']
                    with self.assertRaisesRegex(ValueError, '^deployment_cap_exceeded$'):
                        svc.management.write(('config',), dict(expected_version=version, order_usd_max=16,
                                                               max_total_open_usd=300))
                    updated = svc.management.write(('config',), dict(expected_version=version, order_usd_max=15,
                                                                     max_total_open_usd=300))
                    self.assertEqual(updated['values']['order_usd_max'], 15)
                    self.assertEqual(updated['values']['max_total_open_usd'], 300)
                finally:
                    svc.close()
                # Backward-compatible Management(path) without config keeps os.environ fallback.
                mgmt_default = Management(db_path)
                self.assertNotIn('deployment_ceilings', mgmt_default.get('config'))
