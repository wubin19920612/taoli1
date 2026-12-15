"""P0-1 / P0-2 / P0-3 靶向回归测试（空写回滚证明保护、baseline_quotes 发布前移、Wave 7 真实费率与多模式粗筛）。"""
from concurrent.futures import Future
from contextlib import ExitStack
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
import tempfile
import unittest
from unittest.mock import Mock, patch

from tools.crossex_exec.__main__ import Phase3Coordinator, _DirectoryPlan
from tools.crossex_exec.accounts import FeeSnapshot
from tools.crossex_exec.admission import AdmissionError
from tools.crossex_exec.baseline import Baseline, pair_key
from tools.crossex_exec.engine import Engine, _is_preservable_program_income_unverifiable
from tools.crossex_exec.external import ExternalUnverifiable
from tools.crossex_exec.policy import Instrument
from tools.crossex_exec.sentinel import OpenGateSnapshot, Sentinel, SentinelHint, SentinelPlan, TickerQuote
from tools.crossex_exec.storage import Store, _remember_window_proof
from tools.fill_sim.core import Market, Spec, day, dec


NOW = 1_800_000_000.0
MONO = 100.0
GATE_OPEN = OpenGateSnapshot(True, 1, NOW)


def _inst(ex, base='BTC', *, tick='0.01', quote='USDT'):
    raw = {'gate': f'{base}_{quote}', 'okx': f'{base}-{quote}-SWAP'}.get(ex, f'{base}{quote}')
    return Instrument(Market(ex, 'future', raw), Spec(base, quote, '1', '1', '1', '0'), raw, tick)


def _quote(bid, ask, *, mono=MONO, wall=NOW):
    return TickerQuote(bid, ask, wall, mono, True)


class TestP01EmptyAbortProofPreservation(unittest.TestCase):
    def setUp(self):
        self.store = Store(':memory:')
        self.addCleanup(self.store.close)
        inst_a, inst_b = _inst('binance'), _inst('bitget')
        self.insts = (inst_a, inst_b)
        self.market = SimpleNamespace(mapping={i.market.key: i for i in self.insts}, close=lambda: None)
        self.eng = Engine(
            self.store,
            self.market,
            SimpleNamespace(cross=Mock(), bitget=Mock(), close=lambda: None),
            clock=lambda: NOW,
            config={'CROSSEX_RISK_SCOPE': 'program'},
        )
        self.addCleanup(self.eng.close)
        self.proof_key = ('binance|BTC|USDT', 'bitget|BTC|USDT')

    def _seed_proof(self):
        _remember_window_proof(self.store._no_future_after, self.proof_key, (0, 0, None), NOW - 60, NOW)
        self.assertIn(self.proof_key, self.store._no_future_after)

    def _prepare_certify(self):
        self.eng.limits.liabilities = lambda _snap: {'blocking': [], 'external': []}
        self.eng.external.split = lambda _snap: {
            'positions': {}, 'upnl': '0', 'upnl_by_position': {}, 'external_positions': {}, 'captured_at': NOW,
        }
        self.eng._refresh_pending = lambda: True
        self.eng._account_cache_fresh = lambda: True
        self.eng.active_maker_pair = lambda: None
        self.eng._latest_fill_observation = lambda: 0
        self.store.set_meta('account_snapshot_version', 9)
        self.store.set_meta('program_daily_upnl', {'day': day(NOW), 'upnl': '0', 'positions': {}, 'captured_at': NOW})
        snap = {
            'snapshot_version': 9, 'captured_at': NOW, 'accounting_at': NOW,
            'program_contracts': [], 'margins': ['5', '5'],
            'positions': {}, 'notionals': {}, 'raw_positions': {'crossex': [], 'bitget': []},
            'activity': {
                'complete': False, 'from_ms': int((NOW - 60) * 1000), 'to_ms': int(NOW * 1000),
                'crossex_book': [], 'bitget_book': [],
                'crossex_position_history': [], 'bitget_position_history': [],
            },
            'program_origin': NOW - 3600,
        }
        self.eng.account_cache.read = lambda: snap
        return snap

    def test_program_funding_incomplete_preserves_proofs_while_unknown_diagnostic_clears(self):
        self._prepare_certify()
        self._seed_proof()
        # 真实走 ProgramAccounting.evaluate()：activity.complete=False 触发 program_funding_incomplete
        self.assertFalse(self.eng._certify_refresh_pending_locally())
        self.assertIn(self.proof_key, self.store._no_future_after)
        self.assertEqual(self.store._no_future_after._diag.get('rollback_empty', 0), 0)
        self.assertEqual(self.store._no_future_after._diag.get('rollback_empty_preserved', 0), 1)

        # 伪造额外 diagnostic 键或未知 condition 必须被 predicate 拒绝并清空证明
        for bad_diag in (
            None,
            {'stage': 'program_income_verification', 'condition': 'program_evidence_invalid'},
            {'stage': 'program_income_verification', 'condition': 'program_funding_incomplete', 'extra': 1},
            {'stage': 'other_stage', 'condition': 'program_funding_incomplete'},
        ):
            self._seed_proof()
            err = ExternalUnverifiable('program_income_unverifiable')
            if bad_diag is not None:
                err.diagnostic = bad_diag
            self.assertFalse(_is_preservable_program_income_unverifiable(err))
            self.eng.external_accounting = SimpleNamespace(evaluate=lambda _s, _p, e=err: (_ for _ in ()).throw(e))
            self.assertFalse(self.eng._certify_refresh_pending_locally())
            self.assertFalse(self.store._no_future_after)

        # 即便抛白名单异常，只要事务内已有 SQL 写入仍必须清空证明
        self._seed_proof()

        def dirty_then_fail(_s, _p):
            self.store.set_meta('dirty_probe_p01', 1)
            err = ExternalUnverifiable('program_income_unverifiable')
            err.diagnostic = {'stage': 'program_income_verification', 'condition': 'program_funding_incomplete'}
            raise err

        self.eng.external_accounting = SimpleNamespace(evaluate=dirty_then_fail)
        self.assertFalse(self.eng._certify_refresh_pending_locally())
        self.assertFalse(self.store._no_future_after)
        self.assertEqual(self.store._no_future_after._diag.get('rollback_other_dirty', 0), 1)

    def _dummy_taker_pair(self, *, sentinel=False, trigger_id='trig-1'):
        pair = dict(
            id='pair-p01', trigger_id=trigger_id, base='BTC', state='OPENING',
            instruments=[i.dump() for i in self.insts],
            fill=dict(quantity='1', limits=['100', '101'], buy=dict(vwap='100'), sell=dict(vwap='101')),
            funding=[], turnovers=[1_000_000, 1_000_000],
            config_at_open={'version': 1, 'values': {'max_open_pairs': 3}},
            last_books=[{'bids': [['99', '1']], 'asks': [['100', '1']]}, {'bids': [['101', '1']], 'asks': [['102', '1']]}],
        )
        if sentinel:
            pair['w7_source'] = 'sentinel'
        return pair

    def test_execute_taker_open_zero_write_refusals_preserve_proofs_and_unexpected_errors_clear(self):
        # 1) Sentinel 前置 _opening_block 拒绝（零写入）保留证明
        self._seed_proof()
        self.eng._opening_block = lambda: 'opening_paused'
        with self.assertRaisesRegex(AdmissionError, 'opening_paused'):
            self.eng._execute_taker_open(self._dummy_taker_pair(sentinel=True), {}, ExitStack())
        self.assertIn(self.proof_key, self.store._no_future_after)

        # 2) Sentinel _w7_final_gate 拒绝（零写入）保留证明
        self._seed_proof()
        self.eng._opening_block = lambda: None
        self.eng._check_open_config = lambda _c: None
        self.eng._w7_check_capacity = lambda _b, _v: None
        self.eng.can_open = lambda: True
        self.eng._w7_final_gate = lambda *_a, **_kw: (_ for _ in ()).throw(AdmissionError('book_stale'))
        with self.assertRaisesRegex(AdmissionError, 'book_stale'):
            self.eng._execute_taker_open(self._dummy_taker_pair(sentinel=True), {}, ExitStack())
        self.assertIn(self.proof_key, self.store._no_future_after)

        # 3) WS Taker duplicate_trigger（INSERT OR IGNORE 零写入）保留证明
        self.assertTrue(self.store.claim('dup-trig', {'base': 'BTC'}))
        self._seed_proof()
        with self.assertRaisesRegex(AdmissionError, 'duplicate_trigger'):
            self.eng._execute_taker_open(self._dummy_taker_pair(sentinel=False, trigger_id='dup-trig'),
                                         {'base': 'BTC'}, ExitStack(), claim=True)
        self.assertIn(self.proof_key, self.store._no_future_after)

        # 4) 未知 RuntimeError 绝不可走 prewrite_err，必须触发 ROLLBACK 清空证明
        self._seed_proof()
        self.eng._w7_final_gate = lambda *_a, **_kw: (_ for _ in ()).throw(RuntimeError('unexpected_bug'))
        with self.assertRaisesRegex(RuntimeError, 'unexpected_bug'):
            self.eng._execute_taker_open(self._dummy_taker_pair(sentinel=True), {}, ExitStack())
        self.assertFalse(self.store._no_future_after)

        # 5) 写入发生后（如 _claim_ws 写入后）抛出 ValueError 必须真正回滚并清空证明
        self._seed_proof()
        with patch.object(self.store, 'pair', side_effect=ValueError('late_write_boom')):
            with self.assertRaisesRegex(ValueError, 'late_write_boom'):
                self.eng._execute_taker_open(
                    self._dummy_taker_pair(sentinel=False, trigger_id='fresh-trig-rollback'),
                    {'base': 'BTC'}, ExitStack(), claim=True,
                )
        self.assertFalse(self.store._no_future_after)
        self.assertIsNone(self.store.db.execute("SELECT 1 FROM triggers WHERE id='fresh-trig-rollback'").fetchone())


class TestP02BaselineQuotesPreStatesPublish(unittest.TestCase):
    def test_slow_states_preserves_quotes_and_inactive_aborts_on_published(self):
        with tempfile.TemporaryDirectory() as tmp:
            with Store(Path(tmp) / 'p02.db') as store:
                wall = [NOW]
                bl = Baseline(store, clock=lambda: wall[0])
                mids = {'binance': {'BTC': '100'}, 'bitget': {'BTC': '100.1'}, 'okx': {'BTC': '100.05'}}
                orig_states = bl._record_key_states
                seen_inside = []
                published_events = []

                def slow_states(*args, **kwargs):
                    seen_inside.append(bl.latest('BTC'))
                    wall[0] = NOW + 35.0  # 远超 20s 抓包红线
                    return orig_states(*args, **kwargs)

                with patch.object(bl, '_record_key_states', side_effect=slow_states):
                    bl.record_pipeline(
                        mids, ('BTC',), NOW, (), NOW + 1.0, set(),
                        active=lambda: True,
                        quotes_valid=lambda: NOW <= wall[0] <= NOW + 20.0,
                        on_v2_error=lambda e: self.fail(str(e)),
                        on_published=lambda: published_events.append(1),
                    )
                self.assertEqual(seen_inside[0], dict(at=NOW, mids={'binance': '100', 'bitget': '100.1', 'okx': '100.05'}))
                self.assertEqual(bl.latest('BTC'), dict(at=NOW, mids={'binance': '100', 'bitget': '100.1', 'okx': '100.05'}))
                dm = bl.diag_metrics()
                self.assertEqual(dm.get('quotes_wiped', 0), 0)
                self.assertEqual(dm['rounds'], 1)
                self.assertGreaterEqual(dm['last_quotes_publish_ms'], 0.0)
                self.assertEqual(published_events, [1])

                # states_ms 期间引擎关停（active 变 False）：不得递增 rounds 或触发 on_published
                active_flag = [True]

                def shutdown_during_states(*args, **kwargs):
                    active_flag[0] = False
                    return orig_states(*args, **kwargs)

                wall[0] = NOW + 100.0
                with patch.object(bl, '_record_key_states', side_effect=shutdown_during_states):
                    bl.record_pipeline(
                        mids, ('BTC',), NOW + 100.0, (), NOW + 101.0, set(),
                        active=lambda: active_flag[0],
                        quotes_valid=lambda: True,
                        on_v2_error=lambda e: self.fail(str(e)),
                        on_published=lambda: published_events.append(2),
                    )
                self.assertEqual(bl.diag_metrics()['rounds'], 1)
                self.assertEqual(published_events, [1])


class TestP03Wave7FeesAndModeSelection(unittest.TestCase):
    def _plan(self, insts, **overrides):
        base_kwargs = dict(
            plan_gen=1,
            instruments_by_key={i.market.key: i for i in insts},
            volumes_by_key={i.market.key: 2_000_000.0 for i in insts},
            baseline_states={},
            cooldown_keys=frozenset(),
            ws_covered_edges=frozenset(),
            ws_covered_keys=frozenset(),
            excluded_exchanges=frozenset(),
            min_excess_bps=10.0,
            min_target_net_bps=4.0,
            min_quote_volume_usd=1_000_000.0,
            max_baseline_bps=50.0,
            max_baseline_mad_bps=10.0,
            max_open_tick_bps=15.0,
            convergence_fraction=0.7,
        )
        base_kwargs.update(overrides)
        return SentinelPlan(**base_kwargs)

    def test_real_crossex_fees_unblock_25bp_maker_and_respect_maker_disabled(self):
        bn, by = _inst('binance'), _inst('bybit')
        # buy bid=100.00 ask=100.02, sell bid=100.25 ask=100.26 -> maker_buy gross=25.0bp, taker_taker gross=22.99bp
        quotes = {bn.market.key: _quote(100.00, 100.02), by.market.key: _quote(100.25, 100.26)}
        states = {pair_key('BTC', 'binance', 'bybit'): dict(baseline_bps='0', mad_bps='1', ready=True, blocked=False)}
        plan = self._plan(
            (bn, by),
            baseline_states=states,
            fee_bps_by_exchange={'binance': 3.5, 'bybit': 3.5},
            maker_fee_bps_by_exchange={'binance': 1.4, 'bybit': 1.4},
            maker_enabled=True,
        )
        # 旧默认 6+6 -> 24bp 往返费必拒；传入真实费率后 maker_buy 仅 11.9bp -> target_net=25*0.7-11.9=5.6 >= 4 -> 放行！
        hints, _ = Sentinel(open_gate=GATE_OPEN).scan(plan, quotes, NOW, MONO)
        self.assertEqual(len(hints), 1)
        self.assertEqual(hints[0].side_mode, 'maker_buy')
        self.assertAlmostEqual(hints[0].est_net_bps, 25.0 - 11.9, places=4)

        # 关闭 maker_enabled 时仅评估 taker_taker（14bp 费用，22.99*0.7 - 14 = 2.09 < 4 -> 拦截）
        hints_no_maker, _ = Sentinel(open_gate=GATE_OPEN).scan(replace(plan, maker_enabled=False), quotes, NOW, MONO)
        self.assertEqual(hints_no_maker, [])

    def test_asymmetric_maker_fees_pick_passing_mode_over_higher_net_failing_target_net(self):
        # Carbon 反例：buy=binance (3.5/1.4, spread 3.0bp), sell=bitget (6.0/2.0, spread 0.5bp)
        # taker_taker gross = 26.7bp -> buy_ask=100.03, buy_bid=100.00, sell_bid=100.29708, sell_ask=100.30208
        bn, bg = _inst('binance'), _inst('bitget')
        buy_bid, buy_ask = 100.0, 100.03
        sell_bid = buy_ask * (1.0 + 26.7 / 10000.0)
        sell_ask = sell_bid * (1.0 + 0.5 / 10000.0)
        quotes = {bn.market.key: _quote(buy_bid, buy_ask), bg.market.key: _quote(sell_bid, sell_ask)}
        states = {pair_key('BTC', 'binance', 'bitget'): dict(baseline_bps='0', mad_bps='1', ready=True, blocked=False)}
        plan = self._plan(
            (bn, bg),
            baseline_states=states,
            fee_bps_by_exchange={'binance': 3.5, 'bitget': 6.0},
            maker_fee_bps_by_exchange={'binance': 1.4, 'bitget': 2.0},
            maker_enabled=True,
        )
        hints, _ = Sentinel(open_gate=GATE_OPEN).scan(plan, quotes, NOW, MONO)
        self.assertEqual(len(hints), 1)
        # maker_buy target_net ≈ 3.89 < 4.0（不过线），maker_sell target_net ≈ 4.04 >= 4.0（过线），必选 maker_sell！
        self.assertEqual(hints[0].side_mode, 'maker_sell')

    def test_coordinator_fee_extraction_rebate_clamp_fallback_and_live_sync(self):
        store = Store(':memory:')
        self.addCleanup(store.close)
        bn, by, bg = _inst('binance'), _inst('bybit'), _inst('bitget')
        bn_eth = _inst('binance', 'ETH')

        class _Accounts:
            def __init__(self):
                self.fee_version = 1
                self.fee_snapshots = {
                    bn.market.key: FeeSnapshot(dec('0.00035'), NOW - 10),
                    bn_eth.market.key: FeeSnapshot(dec('0.00030'), NOW - 10),  # min 应选 3.0bp
                    by.market.key: FeeSnapshot(dec('0.00035'), NOW - 4000),  # 过期应忽略
                    'binance|spot|BTCUSDT': FeeSnapshot(dec('0.0001'), NOW - 10),  # 非 future 应忽略
                }
                self.maker_fee_snapshots = {
                    bn.market.key: FeeSnapshot(dec('-0.0001'), NOW - 10),  # 合法负返佣 -> 夹紧为 0.0bp
                }

            def fee_snapshot_bundle(self):
                return dict(self.fee_snapshots), dict(self.maker_fee_snapshots), self.fee_version

        accounts = _Accounts()
        store.set_meta('actual_fees', {
            'at': NOW - 20,
            'rates': {by.market.key: '0.00035', bg.market.key: '0.00060'},
            'maker_rates': {by.market.key: '0.00014', bg.market.key: '0.00020'},
            'times': {by.market.key: NOW - 20, bg.market.key: NOW - 20},
        })
        engine = SimpleNamespace(
            accounts=accounts,
            clock=lambda: NOW,
            market=SimpleNamespace(mapping={i.market.key: i for i in (bn, bn_eth, by, bg)}),
            settings=SimpleNamespace(read=lambda: {'values': {'maker_enabled': 1}}),
            ws_session='s1',
            bump_w7_generation=lambda: None,
            set_w7_runtime=lambda **_kw: None,
        )
        coord = Phase3Coordinator(engine, store, {'CROSSEX_W7_SENTINEL_MODE': 'live'}, ())
        valid_keys = {i.market.key for i in (bn, bn_eth, by, bg)}
        t_fees, m_fees, fv = coord._w7_fee_tables(NOW, valid_keys=valid_keys, allow_store_fallback=True)
        self.assertEqual(fv, 1)
        # binance 内存取 min=3.0bp；bybit/bitget 由 actual_fees 冷启兜底补全
        self.assertAlmostEqual(t_fees['binance'], 3.0)
        self.assertAlmostEqual(t_fees['bybit'], 3.5)
        self.assertAlmostEqual(t_fees['bitget'], 6.0)
        # binance 负返佣 -1bp 必须夹紧至 0.0bp 而非被丢弃！
        self.assertAlmostEqual(m_fees['binance'], 0.0)
        self.assertAlmostEqual(m_fees['bybit'], 1.4)
        self.assertAlmostEqual(m_fees['bitget'], 2.0)

        # Mock accounts（无冷启缓存时）不应抛异常且安全退回空表
        coord._w7_store_fee_fallback = ({}, {})
        coord.engine = SimpleNamespace(accounts=Mock(), clock=lambda: NOW)
        t_mock, m_mock, fv_mock = coord._w7_fee_tables(NOW, valid_keys=valid_keys, allow_store_fallback=False)
        self.assertEqual((t_mock, m_mock, fv_mock), ({}, {}, None))

        # 内存 fee_version 与 runtime_config 参数轻量同步无需重跑 planner
        coord.engine = engine
        coord._w7_plan = self._plan(
            (bn, by),
            fee_bps_by_exchange={'binance': 3.5, 'bybit': 3.5},
            maker_fee_bps_by_exchange={'binance': 1.4, 'bybit': 1.4},
            maker_enabled=False,
        )
        coord._w7_plan_fee_ver = 1
        coord._w7_plan_param_sig = (False, 10.0, 4.0, 0.7, 2.5)
        coord.sentinel = Mock()
        coord._publish_w7_plan = Mock()

        # 1) 内存 fee_version 推进（模拟 _refresh_projection 短路下由 _step_wave7 感知）
        accounts.fee_snapshots[by.market.key] = FeeSnapshot(dec('0.00025'), NOW - 1)
        accounts.maker_fee_snapshots[by.market.key] = FeeSnapshot(dec('0.00010'), NOW - 1)
        accounts.fee_version = 2
        self.assertTrue(coord._sync_w7_plan_params())
        self.assertAlmostEqual(coord._w7_plan.fee_bps_by_exchange['bybit'], 2.5)
        self.assertAlmostEqual(coord._w7_plan.maker_fee_bps_by_exchange['bybit'], 1.0)
        self.assertEqual(coord._publish_w7_plan.call_count, 1)

        # 2) runtime_config 切开 maker_enabled / 改 min_excess_bps（由 refresh not plan_due 轻量感知）
        self.assertTrue(coord._sync_w7_plan_params({
            'maker_enabled': 1, 'min_excess_bps': 12, 'min_target_net_bps': 5,
            'convergence_fraction': 0.6, 'fx_drift_buffer_bps': 2.0,
        }))
        self.assertTrue(coord._w7_plan.maker_enabled)
        self.assertAlmostEqual(coord._w7_plan.min_excess_bps, 12.0)
        self.assertAlmostEqual(coord._w7_plan.convergence_fraction, 0.6)
        self.assertEqual(coord._publish_w7_plan.call_count, 2)

        # 无变更时幂等跳过
        self.assertFalse(coord._sync_w7_plan_params({
            'maker_enabled': 1, 'min_excess_bps': 12, 'min_target_net_bps': 5,
            'convergence_fraction': 0.6, 'fx_drift_buffer_bps': 2.0,
        }))
        self.assertEqual(coord._publish_w7_plan.call_count, 2)

    def test_redteam_same_fee_cold_refresh_and_fallback_retention_and_inflight_survival(self):
        """覆盖红队 P0-1/P0-2/P1-1：同费率冷刷不推进 plan_gen/不清队列、兜底费率不被抹除、在途包存活与 fallback 保护。"""
        store = Store(':memory:')
        self.addCleanup(store.close)
        bn, by, bg = _inst('binance'), _inst('bybit'), _inst('bitget')
        bn_eth = _inst('binance', 'ETH')

        class _Accounts:
            def __init__(self):
                self.fee_version = 1
                self.fee_snapshots = {bn.market.key: FeeSnapshot(dec('0.00035'), NOW - 10)}
                self.maker_fee_snapshots = {bn.market.key: FeeSnapshot(dec('0.00014'), NOW - 10)}

            def fee_snapshot_bundle(self):
                return dict(self.fee_snapshots), dict(self.maker_fee_snapshots), self.fee_version

        accounts = _Accounts()
        store.set_meta('actual_fees', {
            'at': NOW - 20,
            'rates': {by.market.key: '0.00035', bg.market.key: '0.00060'},
            'maker_rates': {by.market.key: '0.00014', bg.market.key: '0.00020'},
            'times': {by.market.key: NOW - 20, bg.market.key: NOW - 20},
        })
        ingested = []
        engine = SimpleNamespace(
            accounts=accounts,
            clock=lambda: NOW,
            market=SimpleNamespace(mapping={i.market.key: i for i in (bn, bn_eth, by, bg)}),
            ws_session='s1',
            ws_markets={},
            bump_w7_generation=lambda: None,
            set_w7_runtime=lambda **_kw: None,
            publish_open_gate=lambda: GATE_OPEN,
            ingest_sentinel=lambda hint, bundle, **kw: (ingested.append((hint.hint_id, bundle)), {'status': 'opened'})[1],
            recover_wave7_routes_on_startup=lambda: None,
        )
        coord = Phase3Coordinator(engine, store, {'CROSSEX_W7_SENTINEL_MODE': 'live'}, ())
        coord.ws = SimpleNamespace(topology_version=lambda: 1)
        coord.fast_io = SimpleNamespace(tickers=lambda *_a: None, prune_oi=lambda **_kw: None)
        coord._w7_session = 's1'
        coord.sentinel = Sentinel(open_gate=GATE_OPEN, wall_clock=lambda: NOW, mono_clock=lambda: MONO)
        valid_keys = {i.market.key: i for i in (bn, bn_eth, by, bg)}
        t_fees, m_fees, fv = coord._w7_fee_tables(NOW, valid_keys=valid_keys, allow_store_fallback=True)
        coord._w7_plan = _DirectoryPlan(
            plan_gen=0, topology_gen=0,
            instruments_by_key=valid_keys,
            volumes_by_key={k: 2_000_000.0 for k in valid_keys},
            baseline_states={}, cooldown_keys=frozenset(),
            ws_covered_edges=frozenset(), ws_covered_keys=frozenset(),
            excluded_exchanges=frozenset(),
            min_excess_bps=30.0, min_target_net_bps=10.0, min_quote_volume_usd=1_000_000.0,
            max_baseline_bps=50.0, max_baseline_mad_bps=10.0, max_open_tick_bps=15.0,
            fee_bps_by_exchange=t_fees, maker_fee_bps_by_exchange=m_fees,
            maker_enabled=False, convergence_fraction=0.7, fx_drift_buffer_bps=2.5,
        )
        coord._w7_plan_fee_ver = fv
        coord._w7_plan_param_sig = (False, 30.0, 10.0, 0.7, 2.5)
        coord._publish_w7_plan(bump_topology=True)
        plan_gen_before = coord._w7_plan.plan_gen
        topo_gen_before = coord._w7_plan.topology_gen

        # 队列中放入一个待消费 hint
        queued_hint = SentinelHint(bn.market.key, by.market.key, 'BTC', 'maker_buy', 100, 100.1, 100.3, 100.4, 20, 20, NOW, MONO, plan_gen_before, 77)
        coord.sentinel._queue.append(queued_hint)

        # 1) 同费率冷合约刷费递增 fee_version：不得抹除 bybit/bitget 兜底费率，不得推进 plan_gen，不得清空队列！
        accounts.fee_snapshots[bn_eth.market.key] = FeeSnapshot(dec('0.00035'), NOW - 1)
        accounts.fee_version = 2
        with patch.object(store, 'meta_readonly', side_effect=AssertionError('steady sync must not hit SQL')):
            self.assertFalse(coord._sync_w7_plan_params())
        self.assertEqual(coord._w7_plan.plan_gen, plan_gen_before)
        self.assertEqual(coord._w7_plan.topology_gen, topo_gen_before)
        self.assertEqual(len(coord.sentinel._queue), 1)
        self.assertAlmostEqual(coord._w7_plan.fee_bps_by_exchange['bybit'], 3.5)
        self.assertAlmostEqual(coord._w7_plan.fee_bps_by_exchange['bitget'], 6.0)
        self.assertAlmostEqual(coord._w7_plan.maker_fee_bps_by_exchange['bitget'], 2.0)

        # 2) 真实费率下调期间，已在途 _w7_pending（同 topology_gen）必须存活并被消费，绝不自杀丢包！
        inflight_f = Future()
        inflight_hint = SentinelHint(bn.market.key, bg.market.key, 'BTC', 'maker_buy', 100, 100.1, 100.4, 100.5, 25, 25, NOW, MONO, plan_gen_before, 88)
        coord._w7_pending[inflight_f] = (inflight_hint, GATE_OPEN.gen, {})
        coord._w7_pending_topo[inflight_f] = topo_gen_before
        accounts.fee_snapshots[bn.market.key] = FeeSnapshot(dec('0.00020'), NOW - 1)
        accounts.fee_version = 3
        self.assertTrue(coord._sync_w7_plan_params())
        self.assertEqual(coord._w7_plan.plan_gen, plan_gen_before + 1)
        self.assertEqual(coord._w7_plan.topology_gen, topo_gen_before)  # 未推进拓扑代际
        self.assertAlmostEqual(coord._w7_plan.fee_bps_by_exchange['binance'], 2.0)
        self.assertAlmostEqual(coord._w7_plan.fee_bps_by_exchange['bybit'], 3.5)  # 兜底仍在
        inflight_f.set_result('bundle_ok')
        coord._step_wave7()
        self.assertEqual(ingested, [(88, 'bundle_ok')])

        # 3) 当发生真正的目录/WS 拓扑变更（bump_topology=True）时，旧 topology_gen 的在途包仍严格丢弃！
        stale_f = Future()
        stale_f.set_result('bundle_stale')
        coord._w7_pending[stale_f] = (inflight_hint, GATE_OPEN.gen, {})
        coord._w7_pending_topo[stale_f] = topo_gen_before
        coord._publish_w7_plan(bump_topology=True)
        self.assertEqual(coord._w7_plan.topology_gen, topo_gen_before + 1)
        coord._step_wave7()
        self.assertEqual(ingested, [(88, 'bundle_ok')])  # 未消费过期包
        self.assertFalse(coord._w7_pending)

        # 4) P1-1: _projection_read_failed（settings fallback=True）时绝不用默认宽松参数覆盖已收紧阈值
        coord._projection_read_failed = True
        self.assertFalse(coord._sync_w7_plan_params({
            'maker_enabled': 1, 'min_excess_bps': 15, 'min_target_net_bps': 5,
            'convergence_fraction': 0.5, 'fx_drift_buffer_bps': 2.5,
        }))
        self.assertFalse(coord._w7_plan.maker_enabled)
        self.assertAlmostEqual(coord._w7_plan.min_excess_bps, 30.0)

    def test_calm_market_prefers_higher_net_mode_over_storm_line_tiebreak(self):
        """覆盖红队 P2-1：非风暴期两模式均过 1.0x 门槛时，必选 c.net 更高的模式而非偏向 1.5x。"""
        bn, bg = _inst('binance'), _inst('bitget')
        # 构造：maker_buy excess=38, fee=21 -> net=17.0, target_net=5.6 (1.0x过, 1.5x不过)
        #       maker_sell excess=29, fee=13.5 -> net=15.5, target_net=6.8 (1.0x过, 1.5x也过)
        # 用 bn taker=6.0 maker=3.0 (fee_buy=3+6+12=21? 对：sell_taker=6.0 -> buy_maker=3+6+12=21；sell_maker=0 -> 12+0+6=18；调整为 bn taker=4.5 maker=3.0, bg taker=6.75 maker=0)
        # 精确设定：buy_taker=4.5, buy_maker=3.0, sell_taker=6.75, sell_maker=0.0
        # maker_buy fee = 3.0 + 4.5 + 13.5 = 21.0bp；maker_sell fee = 9.0 + 0.0 + 6.75 = 15.75bp
        # buy_bid=100.0, buy_ask=100.12 (12bp), sell_bid=100.38, sell_ask=100.431 (sell_ask/buy_ask-1=31.06bp, sell_bid/buy_bid-1=38.0bp)
        # maker_buy: excess=38.0 -> net=17.0 (>=10), target_net=38*0.7-21=5.6 (>=4, <6.0)
        # maker_sell: excess=31.06 -> net=15.31 (>=10), target_net=31.06*0.7-15.75=5.99 (~6.0 -> 稍微调高到 31.5bp -> target_net=6.30 >= 6.0!)
        buy_bid, buy_ask = 100.0, 100.12
        sell_bid = 100.38
        sell_ask = buy_ask * (1.0 + 31.5 / 10000.0)
        quotes = {bn.market.key: _quote(buy_bid, buy_ask), bg.market.key: _quote(sell_bid, sell_ask)}
        states = {pair_key('BTC', 'binance', 'bitget'): dict(baseline_bps='0', mad_bps='1', ready=True, blocked=False)}
        plan = self._plan(
            (bn, bg),
            baseline_states=states,
            fee_bps_by_exchange={'binance': 4.5, 'bitget': 6.75},
            maker_fee_bps_by_exchange={'binance': 3.0, 'bitget': 0.0},
            maker_enabled=True,
        )
        hints, _ = Sentinel(open_gate=GATE_OPEN).scan(plan, quotes, NOW, MONO)
        self.assertEqual(len(hints), 1)
        self.assertEqual(hints[0].side_mode, 'maker_buy')
        self.assertAlmostEqual(hints[0].est_net_bps, 17.0, places=3)


if __name__ == '__main__':
    unittest.main()
