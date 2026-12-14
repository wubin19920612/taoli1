"""Wave 6.6 回归测试：粗 Tick 毒币自动拦截（6.6-A）与严格全覆盖 3 所实时同步（6.6-B）。"""
from collections import Counter
from contextlib import nullcontext
from decimal import Decimal
import os
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from tools.fill_sim.core import Book, Market, dec
from tools.crossex_exec import admission, maker, optw3_policy
from tools.crossex_exec.admission import AdmissionError, OpeningLimits, REVIEW_SKIP_REASONS, SKIP_REASONS
from tools.crossex_exec.baseline import BATCH_URLS
from tools.crossex_exec.engine import Candidate, Engine, _ws_sync_3v_mode
from tools.crossex_exec.policy import Instrument, Spec
from tools.crossex_exec.settings import SCHEMA


NOW = 1797230000.0


def _inst(exchange, base='JOE', *, tick='0.00001', multiplier='1', quote='USDT',
          category='crypto', raw_symbol=None, price_grid_kind=None, sz_decimals=None):
    sym = raw_symbol or f'{base}{quote}'
    m = Market(exchange, 'future', sym)
    spec = Spec(base, quote, '1', '1', '5', '1', str(multiplier), '1000000')
    kw = dict(category=category, canonical_base=base, quantity_multiplier=str(multiplier))
    if price_grid_kind is not None:
        kw['price_grid_kind'] = price_grid_kind
    if sz_decimals is not None:
        kw['sz_decimals'] = sz_decimals
    return Instrument(m, spec, f'{exchange.upper()}_FUTURE_{base}_{quote}', str(tick), **kw)


def _book(exchange, bid, ask=None, *, ts=NOW - 0.1, quote='USDT'):
    b = dec(bid)
    a = dec(ask) if ask is not None else b * dec('1.0001')
    return Book([[str(b), '10000']], [[str(a), '10000']], ts, ts)


def _mid_book(exchange, mid, *, ts=NOW - 0.1):
    m = dec(mid)
    return Book([[str(m), '10000']], [[str(m), '10000']], ts, ts)


class TestWave66ATickCoarseGuard(unittest.TestCase):
    def setUp(self):
        self._env = patch.dict(os.environ, {}, clear=True)
        self._env.start()
        self.addCleanup(self._env.stop)

    def test_skip_reasons_registered_and_not_recoverable(self):
        self.assertIn('tick_too_coarse', SKIP_REASONS)
        self.assertIn('tick_too_coarse', REVIEW_SKIP_REASONS)

    def test_max_open_tick_bps_env_validation(self):
        self.assertEqual(maker.max_open_tick_bps({}), dec('0'))
        self.assertEqual(maker.max_open_tick_bps({'CROSSEX_MAX_OPEN_TICK_BPS': '  '}), dec('0'))
        self.assertEqual(maker.max_open_tick_bps({'CROSSEX_MAX_OPEN_TICK_BPS': '15'}), dec('15'))
        self.assertEqual(maker.max_open_tick_bps({'CROSSEX_MAX_OPEN_TICK_BPS': '0'}), dec('0'))
        for bad in ('-1', '501', 'abc', '1_5', 'NaN', 'Infinity', True):
            with self.assertRaises(ValueError):
                maker.max_open_tick_bps({'CROSSEX_MAX_OPEN_TICK_BPS': bad})

    def test_fixed_tick_boundaries_and_movr_vs_joe(self):
        # MOVR Gate tick=0.001 @ bid=0.273 => 36.63 bps > 15 => reject
        movr_gate = _inst('gate', 'MOVR', tick='0.001')
        movr_bg = _inst('bitget', 'MOVR', tick='0.0001')
        with self.assertRaises(AdmissionError) as ctx:
            maker.check_open_tick_bps(
                (movr_gate, movr_bg),
                [_book('gate', '0.273', '0.274'), _book('bitget', '0.2744', '0.2745')],
                max_bps=dec('15'),
            )
        self.assertEqual(ctx.exception.reason, 'tick_too_coarse')

        # JOE Gate/Binance tick=0.00001 @ bid=0.02308 => 4.33 bps <= 15 => pass
        joe_gate = _inst('gate', 'JOE', tick='0.00001')
        joe_bn = _inst('binance', 'JOE', tick='0.00001')
        maker.check_open_tick_bps(
            (joe_gate, joe_bn),
            [_book('gate', '0.02308', '0.02309'), _book('binance', '0.02314', '0.02315')],
            max_bps=dec('15'),
        )

        # Exact ceiling equality (15.00 bps == 15) passes; strictly greater rejects
        exact_i = _inst('gate', 'EXACT', tick='0.0015')
        fine_i = _inst('binance', 'EXACT', tick='0.0001')
        maker.check_open_tick_bps(
            (exact_i, fine_i),
            [_book('gate', '1.0', '1.0015'), _book('binance', '1.0', '1.0001')],
            max_bps=dec('15'),
        )
        over_i = _inst('gate', 'EXACT', tick='0.0015001')
        with self.assertRaises(AdmissionError) as ctx2:
            maker.check_open_tick_bps(
                (over_i, fine_i),
                [_book('gate', '1.0', '1.002'), _book('binance', '1.0', '1.0001')],
                max_bps=dec('15'),
            )
        self.assertEqual(ctx2.exception.reason, 'tick_too_coarse')

        # Multiplier invariance: 1000PEPE raw_tick=0.001, mult=1000 => common_tick=1e-6 @ common_bid=0.001 => 10bps <= 15
        m_ok = _inst('gate', 'PEPE', tick='0.001', multiplier='1000')
        fine_pepe = _inst('binance', 'PEPE', tick='0.000001')
        maker.check_open_tick_bps(
            (m_ok, fine_pepe),
            [_book('gate', '0.001', '0.001001'), _book('binance', '0.001', '0.0010001')],
            max_bps=dec('15'),
        )
        m_bad = _inst('gate', 'PEPE', tick='0.002', multiplier='1000')
        with self.assertRaises(AdmissionError):
            maker.check_open_tick_bps(
                (m_bad, fine_pepe),
                [_book('gate', '0.001', '0.001002'), _book('binance', '0.001', '0.0010001')],
                max_bps=dec('15'),
            )

    def test_hyperliquid_joint_grid_counterexample_not_underestimated(self):
        # Codex P1 #7 counterexample: sz_decimals=3, CrossEx tick=0.0015, native bid=1.501.
        # Naive upward step from 1.501 -> 1.503 gives 13.32bps (<15), but projecting to legal joint
        # grid 1.500 -> next legal 1.503 has true step 0.003 = 20bps (>15) and MUST reject!
        hl_inst = _inst(
            'hyperliquid', 'TST', tick='0.0015', quote='USDC',
            price_grid_kind='hyperliquid', sz_decimals=3,
        )
        grid = hl_inst.price_grid()
        self.assertEqual(grid.project(dec('1.501'), 'down'), dec('1.500'))
        self.assertEqual(grid.project(dec('1.501'), 'up'), dec('1.503'))
        other_inst = _inst('binance', 'TST', tick='0.0001')
        with self.assertRaises(AdmissionError) as ctx:
            maker.check_open_tick_bps(
                (hl_inst, other_inst),
                [_book('hyperliquid', '1.501', '1.503', quote='USDC'), _book('binance', '1.501', '1.502')],
                max_bps=dec('15'),
            )
        self.assertEqual(ctx.exception.reason, 'tick_too_coarse')

    def test_quote_maker_candidates_rejects_coarse_tick(self):
        movr_gate = _inst('gate', 'MOVR', tick='0.001')
        movr_bn = _inst('binance', 'MOVR', tick='0.0001')
        books = [_book('gate', '0.273', '0.274'), _book('binance', '0.275', '0.2751')]
        funding = [
            {'rate': '0', 'interval': 28800, 'next': NOW + 3600, 'captured_at': NOW - 5, 'history_ok': True, 'max_abs_24h': '0'},
            {'rate': '0', 'interval': 28800, 'next': NOW + 3600, 'captured_at': NOW - 5, 'history_ok': True, 'max_abs_24h': '0'},
        ]
        values = {
            'min_quote_volume_usd': 100000, 'order_usd_max': 15, 'maker_order_usd_max': 15,
            'min_excess_bps': 10, 'min_target_net_bps': 4, 'convergence_fraction': 0.7,
            'max_book_age_seconds': 1, 'depth_fraction': 0.2, 'oi_fraction': 0.0005,
        }
        with patch.dict(os.environ, {'CROSSEX_MAX_OPEN_TICK_BPS': '15'}):
            with self.assertRaises(AdmissionError) as ctx:
                maker.quote_maker_candidates(
                    (movr_gate, movr_bn), books,
                    (dec('0.00035'), dec('0.00035')),
                    {movr_gate.market.key: dec('0.00014'), movr_bn.market.key: dec('0.00014')},
                    funding, (dec('1000000'), dec('1000000')),
                    dec('0'), values, dec('100'), dec('15'),
                    [{'unit_verified': True, 'market_key': movr_gate.market.key, 'at': NOW - 5, 'usd': '5000000'},
                     {'unit_verified': True, 'market_key': movr_bn.market.key, 'at': NOW - 5, 'usd': '5000000'}],
                    NOW,
                )
            self.assertEqual(ctx.exception.reason, 'tick_too_coarse')

    def test_taker_check_pair_and_check_release_enforce_tick_but_manual_bypasses(self):
        eng = Engine.__new__(Engine)
        eng.clock = lambda: NOW
        eng.opening_limits = OpeningLimits()
        eng.phase3_mode = 0
        eng.check_send_config = lambda pair, insts: None
        eng._check_instrument_cooldowns = lambda insts, **kw: None
        eng._check_watch_epoch = lambda pair: None
        eng._require_pair_baseline = lambda base, insts, **kw: {'baseline_bps': '0', 'mad_bps': '0', 'samples': 50, 'active': True}
        eng._ws_pair_books = lambda pair, insts, limits, **kw: None
        eng._ws_legs = lambda insts: []
        eng.check_cached_volumes = lambda insts, values: None
        eng.check_volumes = lambda insts, values: None
        eng.can_open = lambda **kw: True
        eng.check_order = lambda o: None
        eng._risk_journal = lambda *a, **kw: nullcontext()
        eng.check_send_size = lambda *a, **kw: dec('100')
        eng.executor = SimpleNamespace(lock=nullcontext())
        skips = []
        eng.store = SimpleNamespace(
            lock=nullcontext(),
            get_pair=lambda pid: current_pair,
            skip=lambda tid, reason, **kw: skips.append((reason, kw.get('stage'))),
        )
        manual_called = []
        eng._manual_gate = lambda pair, orders, insts: manual_called.append(pair['id'])

        i0 = _inst('gate', 'MOVR', tick='0.001')
        i1 = _inst('binance', 'MOVR', tick='0.0001')
        b0 = _book('gate', '0.273', '0.274').to_dict()
        b1 = _book('binance', '0.275', '0.2751').to_dict()
        intents = [{'cid': 'c0', 'pair_id': 'p1', 'leg': 0}, {'cid': 'c1', 'pair_id': 'p1', 'leg': 1}]

        # Auto check_pair rejects tick_too_coarse
        current_pair = {
            'id': 'p1', 'base': 'MOVR', 'state': 'OPENING', 'trigger_id': 't1',
            'instruments': [i0.dump(), i1.dump()],
            'last_books': [b0, b1],
            'funding': [],
            'baseline_at_open': '0',
        }
        with patch.dict(os.environ, {'CROSSEX_MAX_OPEN_TICK_BPS': '15'}):
            with self.assertRaises(AdmissionError) as ctx:
                eng.check_pair(intents)
            self.assertEqual(ctx.exception.reason, 'tick_too_coarse')
            self.assertEqual(skips[-1], ('tick_too_coarse', 'send'))

            # Auto check_release rejects tick_too_coarse
            with self.assertRaises(AdmissionError) as ctx2:
                eng.check_release(intents)
            self.assertEqual(ctx2.exception.reason, 'tick_too_coarse')

            # Manual pair bypasses auto tick gate in both check_pair and check_release
            current_pair['origin'] = 'manual'
            eng.check_pair(intents)
            eng.check_release(intents)
            self.assertEqual(manual_called, ['p1', 'p1'])

    def test_startup_fails_fast_and_ingest_ws_drops_on_invalid_tick_env(self):
        eng = Engine.__new__(Engine)
        with patch.dict(os.environ, {'CROSSEX_MAX_OPEN_TICK_BPS': 'not_a_number'}):
            with self.assertRaises(ValueError):
                eng.startup()

        # ingest_ws must NOT let invalid env crash WS scheduler loop
        eng2 = Engine.__new__(Engine)
        eng2._coordinator_lock = nullcontext()
        eng2.phase3_mode = 3
        eng2.clock = lambda: NOW
        eng2.ws_counts = Counter()
        eng2.ws_diag_counts = Counter()
        i0 = _inst('gate', 'JOE')
        i1 = _inst('binance', 'JOE')
        eng2.ws_markets = {i0.market.key: i0, i1.market.key: i1}
        eng2.ws_covered = lambda legs: True
        eng2.opening_limits = OpeningLimits()
        eng2._ws_snapshot = lambda *a, **kw: (None, None)
        eng2._certify_refresh_pending_locally = lambda: False
        eng2._ws_retry_lock = nullcontext()
        eng2._ws_recent = {}
        eng2._ws_indep_reject = None
        eng2._prewarmer = SimpleNamespace(prioritize=lambda legs: None, preflight_versions=lambda k: (1, 1))
        eng2.stops = SimpleNamespace(flush=lambda: None)
        eng2.can_open = lambda: True
        eng2.settings = SimpleNamespace(read=lambda: {'version': 1, 'values': {}})
        eng2.store = SimpleNamespace()
        eng2.accounts = SimpleNamespace()
        eng2.limits = SimpleNamespace(program_scope=False)
        tok = SimpleNamespace(epochs=(1, 1), revisions=(1, 1))
        cand = Candidate(
            buy_key=i0.market.key, sell_key=i1.market.key, received_at=NOW - 0.05,
            enqueued_at=NOW - 0.04, updated_at=NOW - 0.04, first_seen_at=NOW - 0.05,
            token=tok, bounds=(0.01, 0.01, 0.01),
        )
        with patch.dict(os.environ, {'CROSSEX_MAX_OPEN_TICK_BPS': 'bad_val'}):
            res = eng2.ingest_ws(cand, now=NOW)
        self.assertIsNone(res)
        self.assertEqual(eng2.ws_diag_counts['config_invalid_dropped'], 1)


class TestWave66BStrictFullCoverage3V(unittest.TestCase):
    def setUp(self):
        self._env = patch.dict(os.environ, {}, clear=True)
        self._env.start()
        self.addCleanup(self._env.stop)

    def _build_3v_engine(self, *, mapping_insts, quote_exchanges=None, quote_obs=None,
                         peer_books=None, rest_cache=None, baseline_latest_mids=None,
                         catalog_errors=None, include_all_cex_anchors=True):
        eng = Engine.__new__(Engine)
        eng.clock = lambda: NOW
        eng._ws_optw3_diag = Counter()
        eng._ws_peer_prefetch_diag = Counter()
        eng._ws_peer_prefetch_lock = None
        eng._ws_peer_prefetch_cache = rest_cache if rest_cache is not None else {}
        eng.universe = SimpleNamespace(
            eligibility=lambda inst: ('crypto', 'test'),
            mappings=lambda: [],
            _decisions_ro=lambda: {},
        )
        all_cex = frozenset(BATCH_URLS) if quote_exchanges is None else frozenset(quote_exchanges)
        full_mapping = {i.market.key: i for i in mapping_insts}
        if include_all_cex_anchors:
            for ex in BATCH_URLS:
                anchor = _inst(ex, 'BTC')
                full_mapping.setdefault(anchor.market.key, anchor)
        eng.market = SimpleNamespace(
            _mapping_lock=nullcontext(),
            mapping=full_mapping,
            catalog_errors={} if catalog_errors is None else dict(catalog_errors),
            _last_quote_exchanges=all_cex,
            _last_quote_observations=quote_obs or {},
        )
        eng.ws_markets = {i.market.key: i for i in mapping_insts if (peer_books is None or i.market.key in peer_books or i.market.exchange in ('binance', 'gate'))}
        pbooks = peer_books or {}
        eng.ws_books = SimpleNamespace(
            read_books=lambda insts, now, **kw: ([pbooks[insts[0].market.key]], None) if insts[0].market.key in pbooks else (None, 'stale'),
        )
        if baseline_latest_mids is not None:
            eng.baseline = SimpleNamespace(latest=lambda base: {'at': NOW - 15, 'mids': baseline_latest_mids})
        else:
            eng.baseline = None
        return eng

    def test_optw3_modes_keys_unchanged_and_rescue_rules_include_ws_sync_3v(self):
        self.assertEqual(
            set(optw3_policy.OPTW3_ENV_KEYS),
            {'ws_peer_refresh', 'peer_consensus', 'missing_leg_ref', 'favorable_funding'},
        )
        self.assertIn('ws_sync_3v', optw3_policy.RESCUE_RULES)
        self.assertTrue(optw3_policy.evidence_uses_optw3_rescue({'optw3_rule': 'ws_sync_3v'}))
        self.assertTrue(optw3_policy.optw3_stacking_violation('favorable_funding', 'ws_sync_3v'))
        with patch.dict(os.environ, {}, clear=True):
            self.assertEqual(_ws_sync_3v_mode(), 'off')

    def test_policy_strict_3v_peer_sources_future_ts_and_quiet_skew_guards(self):
        # Codex P1 #6: policy itself MUST reject peer_sources=None, rest-only, future peer ts, stale peer ts, max_peer_skew_ms
        limits = OpeningLimits()
        venues = ('binance', 'gate')
        books = [_mid_book('binance', '100.20'), _mid_book('gate', '100.55')]
        mids = {'binance': '100.00', 'gate': '100.00', 'bitget': '100.00'}
        exp = frozenset(('binance', 'gate', 'bitget'))
        common_kw = dict(
            now=NOW, ref_at=NOW - 0.1, leg_ts=[NOW - 0.1, NOW - 0.1],
            peer_ts={'bitget': NOW - 0.1}, min_live_peers=1,
            require_full_coverage=True, expected_venues=exp, require_ws_only=True,
        )

        # Valid WS full coverage -> PASS
        ev, sub, vmids = optw3_policy.evaluate_ws_synchronized_outlier(
            venues, books, mids, {'bitget': '100.20'}, dec('32'), limits,
            peer_sources={'bitget': 'ws'}, **common_kw,
        )
        self.assertIsNotNone(ev)
        self.assertEqual(sub, 'ws_sync_ok')
        self.assertEqual(ev['optw3_rule'], 'ws_sync_3v')
        self.assertEqual(ev['optw3_subreason'], 'ws_sync_snapshot_3v')
        self.assertEqual(ev['outlier_exchange'], 'gate')

        # peer_sources=None -> REJECT
        ev_none, sub_none, _ = optw3_policy.evaluate_ws_synchronized_outlier(
            venues, books, mids, {'bitget': '100.20'}, dec('32'), limits,
            peer_sources=None, **common_kw,
        )
        self.assertIsNone(ev_none)
        self.assertEqual(sub_none, 'ws_sync_invalid')

        # peer_sources={'bitget': 'rest'} -> REJECT with ws_sync_3v_rest_only
        ev_rest, sub_rest, _ = optw3_policy.evaluate_ws_synchronized_outlier(
            venues, books, mids, {'bitget': '100.20'}, dec('32'), limits,
            peer_sources={'bitget': 'rest'}, **common_kw,
        )
        self.assertIsNone(ev_rest)
        self.assertEqual(sub_rest, 'ws_sync_3v_rest_only')

        # Future peer timestamp (+200ms ahead of NOW) -> REJECT
        kw_future = dict(common_kw, peer_ts={'bitget': NOW + 0.2})
        ev_fut, sub_fut, _ = optw3_policy.evaluate_ws_synchronized_outlier(
            venues, books, mids, {'bitget': '100.20'}, dec('32'), limits,
            peer_sources={'bitget': 'ws'}, **kw_future,
        )
        self.assertIsNone(ev_fut)
        self.assertEqual(sub_fut, 'ws_sync_invalid_ts')

        # Stale peer timestamp (1.2s old > 1s book_age_seconds) -> REJECT
        kw_stale = dict(common_kw, peer_ts={'bitget': NOW - 1.2})
        ev_st, sub_st, _ = optw3_policy.evaluate_ws_synchronized_outlier(
            venues, books, mids, {'bitget': '100.20'}, dec('32'), limits,
            peer_sources={'bitget': 'ws'}, **kw_stale,
        )
        self.assertIsNone(ev_st)
        self.assertEqual(sub_st, 'ws_sync_invalid_ts')

        # max_peer_skew_ms non-None (quiet window) -> REJECT
        ev_q, sub_q, _ = optw3_policy.evaluate_ws_synchronized_outlier(
            venues, books, mids, {'bitget': '100.20'}, dec('32'), limits,
            peer_sources={'bitget': 'ws'}, max_peer_skew_ms=2000.0, **common_kw,
        )
        self.assertIsNone(ev_q)
        self.assertEqual(sub_q, 'ws_sync_invalid')

    def test_engine_strict_3v_live_pass_and_raw_excess_dual_check(self):
        # Standard 3-venue coin (JOE: binance, bitget, gate) with complete 6-venue batch coverage
        bn = _inst('binance', 'JOE')
        gt = _inst('gate', 'JOE')
        bg = _inst('bitget', 'JOE')
        pbooks = {bg.market.key: _mid_book('bitget', '100.20', ts=NOW - 0.1)}
        eng = self._build_3v_engine(
            mapping_insts=[bn, gt, bg],
            peer_books=pbooks,
            baseline_latest_mids={'binance': '100.00', 'gate': '100.00', 'bitget': '100.00'},
        )
        limits = OpeningLimits()
        refs = {'at': NOW - 20, 'mids': {'binance': '100.00', 'gate': '100.00', 'bitget': '100.00'}}
        books = [_mid_book('binance', '100.20', ts=NOW - 0.1), _mid_book('gate', '100.55', ts=NOW - 0.1)]
        env = {'CROSSEX_OPTW3_WS_PEER_REFRESH': 'live', 'CROSSEX_OPTW3_WS_SYNC_3V': 'live'}

        with patch.dict(os.environ, env):
            cache = {}
            ev1 = eng._check_outlier(limits, (bn, gt), books, refs, dec('30'), NOW, _sync_cache=cache)
            self.assertEqual(ev1['optw3_rule'], 'ws_sync_3v')
            self.assertEqual(ev1['outlier_exchange'], 'gate')
            self.assertEqual(cache['chosen_path'], 'a2_sync_3v')
            self.assertEqual(eng._ws_optw3_diag['live_rescued:ws_sync_snapshot_3v'], 1)

            # Codex P1 #4: raw_excess_bps second check with record_diag=False MUST succeed using locked cache!
            pbooks[bg.market.key] = _mid_book('bitget', '100.55', ts=NOW - 0.1)  # mutated after cache lock
            ev2 = eng._check_outlier(
                limits, (bn, gt), books, refs, dec('34'), NOW, record_diag=False, _sync_cache=cache,
            )
            self.assertEqual(ev2['optw3_rule'], 'ws_sync_3v')
            self.assertEqual(ev2['reference_median'], ev1['reference_median'])

            # Stacking block: allow_optw3_rescue=False MUST block 3V!
            with self.assertRaises(AdmissionError):
                eng._check_outlier(limits, (bn, gt), books, refs, dec('30'), NOW, allow_optw3_rescue=False)
            self.assertEqual(eng._ws_optw3_diag['optw3_stacking_blocked:ws_sync_3v'], 1)

    def test_engine_blocks_vanished_fourth_venue_and_incomplete_batch(self):
        # Codex P0 #1: 4th venue exists in mapping (okx) even though stale_quote omitted it from orig_mids!
        bn = _inst('binance', 'JOE')
        gt = _inst('gate', 'JOE')
        bg = _inst('bitget', 'JOE')
        okx = _inst('okx', 'JOE')
        pbooks = {bg.market.key: _mid_book('bitget', '100.20', ts=NOW - 0.1)}
        refs = {'at': NOW - 20, 'mids': {'binance': '100.00', 'gate': '100.00', 'bitget': '100.00'}}
        books = [_mid_book('binance', '100.20', ts=NOW - 0.1), _mid_book('gate', '100.55', ts=NOW - 0.1)]
        limits = OpeningLimits()
        env = {'CROSSEX_OPTW3_WS_PEER_REFRESH': 'live', 'CROSSEX_OPTW3_WS_SYNC_3V': 'live'}

        # Case A: 4th venue in mapping -> expected_cex_venues is None -> REJECT!
        eng_4v = self._build_3v_engine(mapping_insts=[bn, gt, bg, okx], peer_books=pbooks)
        with patch.dict(os.environ, env):
            with self.assertRaises(AdmissionError):
                eng_4v._check_outlier(limits, (bn, gt), books, refs, dec('30'), NOW)
            self.assertEqual(eng_4v._ws_optw3_diag['live_rescued:ws_sync_snapshot_3v'], 0)
            self.assertEqual(eng_4v._ws_optw3_diag['ws_sync:ws_sync_3v_unproven_coverage'], 1)

        # Case B: Missing 1 venue from _last_quote_exchanges (batch failure on okx) -> REJECT!
        eng_inc = self._build_3v_engine(
            mapping_insts=[bn, gt, bg],
            quote_exchanges=set(BATCH_URLS) - {'okx'},
            peer_books=pbooks,
        )
        with patch.dict(os.environ, env):
            with self.assertRaises(AdmissionError):
                eng_inc._check_outlier(limits, (bn, gt), books, refs, dec('30'), NOW)
            self.assertEqual(eng_inc._ws_optw3_diag['live_rescued:ws_sync_snapshot_3v'], 0)

        # Case C: Unconfirmed 1000JOE alias on 4th venue -> REJECT!
        okx_alias = _inst('okx', '1000JOE', raw_symbol='1000JOEUSDT')
        eng_alias = self._build_3v_engine(mapping_insts=[bn, gt, bg, okx_alias], peer_books=pbooks)
        with patch.dict(os.environ, env):
            with self.assertRaises(AdmissionError):
                eng_alias._check_outlier(limits, (bn, gt), books, refs, dec('30'), NOW)
            self.assertEqual(eng_alias._ws_optw3_diag['live_rescued:ws_sync_snapshot_3v'], 0)

    def test_engine_strict_3v_authoritative_reject_blocks_a1_bypass(self):
        # Codex P1 #5 exact counterexample:
        # old=[binance:100, bybit:100, okx:100.25], live legs=[100.09, 100.36], live peer okx=100, excess=40bps
        # Strict 3V sync rejects ws_sync_share_lt_0_7 -> MUST raise immediately and NOT allow A1 refresh to pass!
        bn = _inst('binance', 'SOL3')
        bb = _inst('bybit', 'SOL3')
        okx = _inst('okx', 'SOL3')
        pbooks = {okx.market.key: _mid_book('okx', '100.00', ts=NOW - 0.1)}
        eng = self._build_3v_engine(
            mapping_insts=[bn, bb, okx],
            peer_books=pbooks,
            baseline_latest_mids={'binance': '100.00', 'bybit': '100.00', 'okx': '100.25'},
        )
        eng.ws_markets = {i.market.key: i for i in (bn, bb, okx)}
        limits = OpeningLimits()
        refs = {'at': NOW - 15, 'mids': {'binance': '100.00', 'bybit': '100.00', 'okx': '100.25'}}
        books = [_mid_book('binance', '100.09', ts=NOW - 0.1), _mid_book('bybit', '100.36', ts=NOW - 0.1)]
        env = {'CROSSEX_OPTW3_WS_PEER_REFRESH': 'live', 'CROSSEX_OPTW3_WS_SYNC_3V': 'live'}

        with patch.dict(os.environ, env):
            with self.assertRaises(AdmissionError):
                eng._check_outlier(limits, (bn, bb), books, refs, dec('40'), NOW)
            self.assertEqual(eng._ws_optw3_diag['live_rescued:ws_sync_snapshot_3v'], 0)
            self.assertEqual(eng._ws_optw3_diag['live_rescued:ws_peer_refresh'], 0)
            self.assertEqual(eng._ws_optw3_diag['ws_sync:ws_sync_share_lt_0_7'], 1)

    def test_engine_strict_3v_rest_only_records_shadow_without_live_rescue(self):
        # Peer available ONLY via REST cache (not WS) -> strict 3V rejects with ws_sync_3v_rest_only
        # and records shadow_rescued:ws_sync_snapshot_3v_rest without granting live rescue.
        bn = _inst('binance', 'JOE')
        gt = _inst('gate', 'JOE')
        bg = _inst('bitget', 'JOE')
        eng = self._build_3v_engine(
            mapping_insts=[bn, gt, bg],
            peer_books={},  # bitget not in WS
            baseline_latest_mids={'binance': '100.00', 'gate': '100.00', 'bitget': '100.00'},
        )
        eng._read_ws_peer_rest_cache = lambda base, ex, inst, k, rm, now, age: (
            (dec('100.20'), NOW - 0.1) if ex == 'bitget' else None
        )
        limits = OpeningLimits()
        refs = {'at': NOW - 20, 'mids': {'binance': '100.00', 'gate': '100.00', 'bitget': '100.00'}}
        books = [_mid_book('binance', '100.20', ts=NOW - 0.1), _mid_book('gate', '100.55', ts=NOW - 0.1)]
        env = {
            'CROSSEX_OPTW3_WS_PEER_REFRESH': 'live',
            'CROSSEX_OPTW3_WS_SYNC_3V': 'live',
            'CROSSEX_OPTW3_WS_SYNC_PEER_PREFETCH': 'live',
        }
        with patch.dict(os.environ, env):
            with self.assertRaises(AdmissionError):
                eng._check_outlier(limits, (bn, gt), books, refs, dec('30'), NOW)
            self.assertEqual(eng._ws_optw3_diag['live_rescued:ws_sync_snapshot_3v'], 0)
            self.assertEqual(eng._ws_optw3_diag['ws_sync:ws_sync_3v_rest_only'], 1)
            self.assertEqual(eng._ws_optw3_diag['shadow_rescued:ws_sync_snapshot_3v_rest'], 1)

    def test_maker_release_blocks_coarse_tick_on_posting_and_binds_3v_outlier(self):
        # Verify posting=True blocks coarse tick, while posting=False (hedge) NEVER blocks coarse tick;
        # and posting=True 3V release rejects outlier exchange drift & persists outlier_at_release.
        eng = Engine.__new__(Engine)
        eng.clock = lambda: NOW
        eng.opening_limits = OpeningLimits()
        eng._maker_stopped = lambda pair: False
        eng._check_instrument_cooldowns = lambda insts, **kw: None
        eng._require_pair_baseline = lambda base, insts, **kw: {'baseline_bps': '0', 'mad_bps': '0', 'samples': 50, 'active': True}
        eng._optw3_cex_crypto_eligible = lambda insts: True
        eng._ws_pair_books = lambda pair, insts, limits, **kw: None
        eng._release_funding = lambda pair, insts, limits, **kw: pair['funding']
        eng._trading_fx_band = lambda insts, now: None
        eng._top_pricing = lambda insts, books, state, values, limits, now, **kw: (dec('0'), dec('40'), None)
        eng.fees_for = lambda insts, now: (dec('0.00035'), dec('0.00035'))
        eng.maker_fees_for = lambda insts, now: {i.market.key: dec('0.00014') for i in insts}
        eng.reference_snapshot = lambda insts: {'at': NOW - 20, 'mids': {'binance': '100', 'gate': '100', 'bitget': '100'}}
        eng.limits = SimpleNamespace(leg=dec('15'))
        eng.phase3_mode = 0
        eng.shutdown_requested = False
        eng.risk = 'RUN'

        i0 = _inst('gate', 'MOVR', tick='0.001')
        i1 = _inst('binance', 'MOVR', tick='0.0001')
        books = [_book('gate', '0.273', '0.274'), _book('binance', '0.275', '0.2751')]
        funding = [
            {'rate': '0', 'interval': 28800, 'next': NOW + 3600, 'captured_at': NOW - 5, 'history_ok': True, 'max_abs_24h': '0'},
            {'rate': '0', 'interval': 28800, 'next': NOW + 3600, 'captured_at': NOW - 5, 'history_ok': True, 'max_abs_24h': '0'},
        ]
        defaults = {k: v['default'] for k, v in SCHEMA.items()}
        defaults.update(min_excess_bps=10, min_target_net_bps=4, convergence_fraction=0.7)
        pair = {
            'id': 'p_rel', 'base': 'MOVR', 'baseline_at_open': '0',
            'config_at_open': {'values': defaults},
            'maker_reservation': {
                'maker_leg': 0, 'hedge_leg': 1, 'maker_price': '0.273', 'hedge_limit_price': '0.2745',
                'maker_fee_rate': '0.00014', 'hedge_fee_rate': '0.00035',
            },
            'fill': {'taker_fees': (dec('0.00035'), dec('0.00035'))},
            'funding': funding,
            'outlier_at_open': {'outlier_exchange': 'binance'},
        }
        order_post = {'role': 'maker_open', 'leg': 0, 'price': '0.273', 'quantity': '50'}
        order_hedge = {'role': 'hedge_open', 'leg': 1, 'price': '0.2745', 'quantity': '50'}

        with patch.dict(os.environ, {'CROSSEX_MAX_OPEN_TICK_BPS': '15'}):
            with self.assertRaises(AdmissionError) as ctx:
                eng._maker_release(pair, order_post, (i0, i1), books)
            self.assertEqual(ctx.exception.reason, 'tick_too_coarse')

            # posting=False (hedge leg) MUST NOT fail on tick_too_coarse
            with patch.object(maker, 'release_edge', return_value=dec('30')):
                used = eng._maker_release(pair, order_hedge, (i0, i1), books)
            self.assertEqual(used, books)

        # Verify 3V release outlier drift check + outlier_at_release persistence on fine-tick pair
        j0 = _inst('gate', 'JOE', tick='0.00001')
        j1 = _inst('binance', 'JOE', tick='0.00001')
        jbooks = [_book('gate', '0.02308', '0.02309'), _book('binance', '0.02315', '0.02316')]
        jpair = dict(pair, base='JOE', maker_reservation=dict(pair['maker_reservation'], maker_price='0.02308', hedge_limit_price='0.02315'))
        jorder = {'role': 'maker_open', 'leg': 0, 'price': '0.02308', 'quantity': '100'}

        # Drift: opened with outlier=binance, release 3V says outlier=gate -> MUST reject
        with patch.object(maker, 'release_edge', return_value=dec('30')), \
             patch.object(eng, '_check_outlier', return_value={'optw3_rule': 'ws_sync_3v', 'outlier_exchange': 'gate'}):
            with self.assertRaises(AdmissionError) as ctx_drift:
                eng._maker_release(jpair, jorder, (j0, j1), jbooks)
            self.assertEqual(ctx_drift.exception.reason, 'not_single_venue_outlier')

        # Match: opened with outlier=binance, release 3V says outlier=binance -> PASS & persist outlier_at_release
        ev_match = {'optw3_rule': 'ws_sync_3v', 'optw3_subreason': 'ws_sync_snapshot_3v', 'outlier_exchange': 'binance'}
        with patch.object(maker, 'release_edge', return_value=dec('30')), \
             patch.object(eng, '_check_outlier', return_value=ev_match):
            eng._maker_release(jpair, jorder, (j0, j1), jbooks)
        self.assertEqual(jpair.get('outlier_at_release'), ev_match)

        # Codex P1 #4: Bidirectional binding — opened with 3V(gate), release native(binance) MUST reject!
        jpair_3v_open = dict(jpair, outlier_at_open={'optw3_rule': 'ws_sync_3v', 'outlier_exchange': 'gate'})
        with patch.object(maker, 'release_edge', return_value=dec('30')), \
             patch.object(eng, '_check_outlier', return_value={'outlier_exchange': 'binance'}):
            with self.assertRaises(AdmissionError):
                eng._maker_release(jpair_3v_open, jorder, (j0, j1), jbooks)

        # Missing outlier_exchange when release is 3V MUST reject!
        jpair_no_open = dict(jpair, outlier_at_open={})
        with patch.object(maker, 'release_edge', return_value=dec('30')), \
             patch.object(eng, '_check_outlier', return_value=ev_match):
            with self.assertRaises(AdmissionError):
                eng._maker_release(jpair_no_open, jorder, (j0, j1), jbooks)

    def test_codex_audit_p0_p1_p2_regressions(self):
        # 1) P0: catalog_errors on okx or missing okx from mapping MUST block 3V even with 6-venue quote_exchanges
        bn = _inst('binance', 'JOE')
        gt = _inst('gate', 'JOE')
        bg = _inst('bitget', 'JOE')
        pbooks = {bg.market.key: _mid_book('bitget', '100.20', ts=NOW - 0.1)}
        refs = {'at': NOW - 20, 'mids': {'binance': '100.00', 'gate': '100.00', 'bitget': '100.00'}}
        books = [_mid_book('binance', '100.20', ts=NOW - 0.1), _mid_book('gate', '100.55', ts=NOW - 0.1)]
        limits = OpeningLimits()
        env = {'CROSSEX_OPTW3_WS_PEER_REFRESH': 'live', 'CROSSEX_OPTW3_WS_SYNC_3V': 'live'}

        eng_cat_err = self._build_3v_engine(
            mapping_insts=[bn, gt, bg], peer_books=pbooks,
            catalog_errors={'okx': 'catalog_unavailable'},
        )
        with patch.dict(os.environ, env):
            with self.assertRaises(AdmissionError):
                eng_cat_err._check_outlier(limits, (bn, gt), books, refs, dec('30'), NOW)
            self.assertEqual(eng_cat_err._ws_optw3_diag['live_rescued:ws_sync_snapshot_3v'], 0)

        eng_missing_cex = self._build_3v_engine(
            mapping_insts=[bn, gt, bg], peer_books=pbooks, include_all_cex_anchors=False,
        )
        with patch.dict(os.environ, env):
            with self.assertRaises(AdmissionError):
                eng_missing_cex._check_outlier(limits, (bn, gt), books, refs, dec('30'), NOW)
            self.assertEqual(eng_missing_cex._ws_optw3_diag['live_rescued:ws_sync_snapshot_3v'], 0)

        # 2) P1: __main__._apply_optw_env_overrides forwards CROSSEX_MAX_OPEN_TICK_BPS
        from tools.crossex_exec.__main__ import _apply_optw_env_overrides
        with patch.dict(os.environ, {}, clear=True):
            _apply_optw_env_overrides({'CROSSEX_MAX_OPEN_TICK_BPS': '15', 'OTHER_KEY': 'ignored'})
            self.assertEqual(os.environ.get('CROSSEX_MAX_OPEN_TICK_BPS'), '15')
            self.assertIsNone(os.environ.get('OTHER_KEY'))

        # 3) P1: allow_optw3_rescue=False MUST NOT skip strict 3V authoritative reject and let A1 pass!
        # Counterexample: old=[100,100,100.25], live legs=[100.09,100.55], peer=99.91, excess=45bps
        bn2 = _inst('binance', 'FOO')
        bb2 = _inst('bybit', 'FOO')
        okx2 = _inst('okx', 'FOO')
        pbooks2 = {okx2.market.key: _mid_book('okx', '99.91', ts=NOW - 0.1)}
        eng_ff = self._build_3v_engine(
            mapping_insts=[bn2, bb2, okx2], peer_books=pbooks2,
            baseline_latest_mids={'binance': '100.00', 'bybit': '100.00', 'okx': '100.25'},
        )
        eng_ff.ws_markets = {i.market.key: i for i in (bn2, bb2, okx2)}
        refs_ff = {'at': NOW - 15, 'mids': {'binance': '100.00', 'bybit': '100.00', 'okx': '100.25'}}
        books_ff = [_mid_book('binance', '100.09', ts=NOW - 0.1), _mid_book('bybit', '100.55', ts=NOW - 0.1)]
        with patch.dict(os.environ, env):
            with self.assertRaises(AdmissionError):
                eng_ff._check_outlier(limits, (bn2, bb2), books_ff, refs_ff, dec('45'), NOW, allow_optw3_rescue=False)
            self.assertEqual(eng_ff._ws_optw3_diag['live_rescued:ws_peer_refresh'], 0)
            self.assertEqual(eng_ff._ws_optw3_diag['live_rescued:ws_sync_snapshot_3v'], 0)

        # 4) P2: Explicit shadow mode uses strict directory coverage (4th venue in mapping -> NO false shadow_rescued!)
        okx_4th = _inst('okx', 'JOE')
        eng_sh = self._build_3v_engine(mapping_insts=[bn, gt, bg, okx_4th], peer_books=pbooks)
        with patch.dict(os.environ, {'CROSSEX_OPTW3_WS_PEER_REFRESH': 'live', 'CROSSEX_OPTW3_WS_SYNC_3V': 'shadow'}):
            with self.assertRaises(AdmissionError):
                eng_sh._check_outlier(limits, (bn, gt), books, refs, dec('30'), NOW)
            self.assertEqual(eng_sh._ws_optw3_diag['shadow_rescued:ws_sync_snapshot_3v'], 0)
            self.assertEqual(eng_sh._ws_optw3_diag['ws_sync:ws_sync_3v_unproven_coverage'], 1)

        # 5) P2: 50-digit cap 14.999...9 MUST reject 15bps step (no rounding-to-15 bypass); extreme tick no Overflow leak
        exact_i = _inst('gate', 'EXACT', tick='0.0015')
        fine_i = _inst('binance', 'EXACT', tick='0.0001')
        cap_50 = '14.' + '9' * 50
        with self.assertRaises(AdmissionError) as ctx_50:
            maker.check_open_tick_bps(
                (exact_i, fine_i),
                [_book('gate', '1.0', '1.0015'), _book('binance', '1.0', '1.0001')],
                max_bps=cap_50,
            )
        self.assertEqual(ctx_50.exception.reason, 'tick_too_coarse')

        huge_i = _inst('gate', 'HUGE', tick='1e99999999')
        with self.assertRaises(AdmissionError) as ctx_ovf:
            maker.check_open_tick_bps(
                (huge_i, fine_i),
                [_book('gate', '1.0', '2.0'), _book('binance', '1.0', '1.0001')],
                max_bps=dec('15'),
            )
        self.assertEqual(ctx_ovf.exception.reason, 'tick_too_coarse')

        # 6) P2: Malformed None entry in market.mapping returns None cleanly (no AttributeError)
        # even through full _check_outlier -> _optw3_unique_peer_inst path!
        eng_bad_map = self._build_3v_engine(mapping_insts=[bn, gt, bg], peer_books=pbooks)
        eng_bad_map.market.mapping['broken|key'] = None
        self.assertIsNone(eng_bad_map._optw3_expected_cex_venues('JOE', (bn, gt), {}))
        with patch.dict(os.environ, env):
            with self.assertRaises(AdmissionError):
                eng_bad_map._check_outlier(limits, (bn, gt), books, refs, dec('30'), NOW)

        # 7) R2 P0: Venue with ONLY trading_blocked contracts in mapping MUST NOT satisfy 6-venue active catalog!
        eng_blk = self._build_3v_engine(mapping_insts=[bn, gt, bg], peer_books=pbooks, include_all_cex_anchors=False)
        for ex in BATCH_URLS:
            if ex == 'okx':
                okx_blk = _inst('okx', 'BTC', raw_symbol='BTCUSDT')
                okx_blk = Instrument(
                    okx_blk.market, okx_blk.spec, okx_blk.symbol, okx_blk.tick,
                    category='crypto', canonical_base='BTC', rule_type='pre_market',
                )
                self.assertTrue(okx_blk.trading_blocked)
                eng_blk.market.mapping[okx_blk.market.key] = okx_blk
            else:
                anc = _inst(ex, 'BTC')
                eng_blk.market.mapping.setdefault(anc.market.key, anc)
        with patch.dict(os.environ, env):
            with self.assertRaises(AdmissionError):
                eng_blk._check_outlier(limits, (bn, gt), books, refs, dec('30'), NOW)
            self.assertEqual(eng_blk._ws_optw3_diag['live_rescued:ws_sync_snapshot_3v'], 0)

        # 8) R2 P2: Zero-division exact fixed tick comparison catches ultra-long tick just above 15 bps!
        long_tick_i = _inst('gate', 'LONG', tick='0.0015' + '0' * 35 + '1', multiplier='1')
        with self.assertRaises(AdmissionError) as ctx_long:
            maker.check_open_tick_bps(
                (long_tick_i, fine_i),
                [_book('gate', '1.0', '1.002'), _book('binance', '1.0', '1.0001')],
                max_bps=dec('15'),
            )
        self.assertEqual(ctx_long.exception.reason, 'tick_too_coarse')

        # 9) R2 P1: Taker check_pair rejects 3V outlier drift before overwriting outlier_at_open!
        eng_tk = Engine.__new__(Engine)
        eng_tk.clock = lambda: NOW
        eng_tk.opening_limits = OpeningLimits()
        eng_tk.phase3_mode = 0
        eng_tk.check_send_config = lambda p, ins: None
        eng_tk._check_instrument_cooldowns = lambda ins, **kw: None
        eng_tk._check_watch_epoch = lambda p: None
        eng_tk._require_pair_baseline = lambda b, ins, **kw: {'baseline_bps': '0', 'mad_bps': '0', 'samples': 50, 'active': True}
        eng_tk._ws_pair_books = lambda p, ins, lim, **kw: None
        eng_tk._ws_legs = lambda ins: []
        eng_tk.fees_for = lambda ins, now: (dec('0.00035'), dec('0.00035'))
        eng_tk._check_funding = lambda *a, **kw: None
        eng_tk.check_send_size = lambda *a, **kw: None
        eng_tk._trading_fx_band = lambda ins, now: None
        eng_tk.reference_snapshot = lambda ins: refs
        eng_tk.limits = SimpleNamespace(leg=dec('15'))
        eng_tk.executor = SimpleNamespace(lock=nullcontext())
        eng_tk._risk_journal = lambda *a, **kw: nullcontext()
        eng_tk._check_outlier = lambda *a, **kw: {'optw3_rule': 'ws_sync_3v', 'outlier_exchange': 'binance'}
        tk_pair = {
            'id': 'tk1', 'base': 'JOE', 'state': 'OPENING', 'trigger_id': 't1',
            'instruments': [bn.dump(), gt.dump()],
            'last_books': [_mid_book('binance', '100.20').to_dict(), _mid_book('gate', '100.55').to_dict()],
            'funding': [], 'baseline_at_open': '0', 'fill': {'quantity': '1'},
            'outlier_at_open': {'optw3_rule': 'ws_sync_3v', 'outlier_exchange': 'gate'},
        }
        eng_tk.store = SimpleNamespace(
            get_pair=lambda pid: tk_pair,
            skip=lambda *a, **kw: None,
            pair=lambda p: None,
        )
        with patch('tools.crossex_exec.engine.send_review', return_value={'excess_bps': dec('30')}):
            with self.assertRaises(AdmissionError) as ctx_tk:
                eng_tk.check_pair([{'cid': 'c0', 'pair_id': 'tk1', 'leg': 0}, {'cid': 'c1', 'pair_id': 'tk1', 'leg': 1}])
            self.assertEqual(ctx_tk.exception.reason, 'not_single_venue_outlier')
            self.assertEqual(tk_pair['outlier_at_open']['outlier_exchange'], 'gate')

        # 10) R3 P1: Cross-stage drift 3V(gate) -> check_pair native(gate) -> check_release native(binance) MUST reject!
        # And check_release persists outlier_at_release when bound/matching!
        persisted = []
        eng_tk.check_order = lambda o: None
        eng_tk._check_open_config = lambda cfg: None
        eng_tk.can_open = lambda **kw: True
        eng_tk.check_cached_volumes = lambda ins, v: None
        eng_tk._send_room = lambda cfg, ords: dec('100')
        eng_tk._release_funding = lambda *a, **kw: []
        eng_tk.store = SimpleNamespace(
            lock=nullcontext(),
            get_pair=lambda pid: tk_pair2,
            skip=lambda *a, **kw: None,
            pair=lambda p: persisted.append(dict(p)),
        )
        tk_pair2 = {
            'id': 'tk2', 'base': 'JOE', 'state': 'OPENING', 'trigger_id': 't2',
            'ws_epochs': ((1, 1),),
            'instruments': [bn.dump(), gt.dump()],
            'last_books': [_mid_book('binance', '100.20').to_dict(), _mid_book('gate', '100.55').to_dict()],
            'funding': [
                {'rate': '0', 'interval': 28800, 'next': NOW + 3600, 'captured_at': NOW - 5, 'history_ok': True, 'max_abs_24h': '0'},
                {'rate': '0', 'interval': 28800, 'next': NOW + 3600, 'captured_at': NOW - 5, 'history_ok': True, 'max_abs_24h': '0'},
            ],
            'baseline_at_open': '0', 'fill': {'quantity': '1'},
            'outlier_at_open': {'optw3_rule': 'ws_sync_3v', 'outlier_exchange': 'gate'},
        }
        # Step A: check_pair switches from 3V(gate) to native(gate) -> allowed, MUST preserve ws_sync_3v_bound_outlier='gate'!
        eng_tk._check_outlier = lambda *a, **kw: {'outlier_exchange': 'gate'}
        with patch('tools.crossex_exec.engine.send_review', return_value={'excess_bps': dec('30')}):
            eng_tk.check_pair([{'cid': 'c0', 'pair_id': 'tk2', 'leg': 0}, {'cid': 'c1', 'pair_id': 'tk2', 'leg': 1}])
        self.assertEqual(tk_pair2.get('ws_sync_3v_bound_outlier'), 'gate')
        self.assertIsNone(tk_pair2['outlier_at_open'].get('optw3_rule'))

        # Step B: check_release sees native(binance) -> MUST reject because ws_sync_3v_bound_outlier=='gate'!
        eng_tk._check_outlier = lambda *a, **kw: {'outlier_exchange': 'binance'}
        with patch('tools.crossex_exec.engine.send_review', return_value={'excess_bps': dec('30')}):
            with self.assertRaises(AdmissionError) as ctx_drift2:
                eng_tk.check_release([{'cid': 'c0', 'pair_id': 'tk2', 'leg': 0}, {'cid': 'c1', 'pair_id': 'tk2', 'leg': 1}])
            self.assertEqual(ctx_drift2.exception.reason, 'not_single_venue_outlier')

        # Step C: check_release sees native(gate) -> passes & persists outlier_at_release!
        persisted.clear()
        eng_tk._check_outlier = lambda *a, **kw: {'outlier_exchange': 'gate'}
        with patch('tools.crossex_exec.engine.send_review', return_value={'excess_bps': dec('30')}):
            eng_tk.check_release([{'cid': 'c0', 'pair_id': 'tk2', 'leg': 0}, {'cid': 'c1', 'pair_id': 'tk2', 'leg': 1}])
        self.assertEqual(tk_pair2.get('outlier_at_release'), {'outlier_exchange': 'gate'})
        self.assertEqual(len(persisted), 1)
        self.assertEqual(persisted[0].get('outlier_at_release'), {'outlier_exchange': 'gate'})


if __name__ == '__main__':
    unittest.main()
