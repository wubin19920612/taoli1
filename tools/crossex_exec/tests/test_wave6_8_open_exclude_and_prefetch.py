"""Wave 6.8 回归测试：自动开仓交易所排除门禁（6.8-A）、旁观预取冷却可配置化（6.8-B）与 Decimal 快速路径（6.8-D）。"""
from collections import Counter, OrderedDict, deque
from concurrent.futures import Future
from decimal import Decimal
import os
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from tools.fill_sim.core import Book, Market, dec
from tools.crossex_exec import __main__ as main_mod
from tools.crossex_exec import engine as engine_mod
from tools.crossex_exec.admission import (
    AdmissionError,
    OpeningLimits,
    REVIEW_SKIP_REASONS,
    SKIP_REASONS,
    check_open_excluded_exchanges,
    open_excluded_exchanges,
)
from tools.crossex_exec.baseline import BATCH_URLS
from tools.crossex_exec.engine import (
    Candidate,
    Engine,
    RECOVERABLE,
    WatchCandidate,
    _FundingReject,
    _WS_PEER_PREFETCH_COOLDOWN_S,
    _ws_peer_prefetch_cooldown_seconds,
    _ws_reject_limits_key,
)
from tools.crossex_exec.policy import Instrument, Spec


NOW = 1797236500.0


def _inst(ex, base='TRUTH', *, quote='USDT', mult='1'):
    m = Market(ex, 'future', f'{base}{quote}')
    s = Spec(base, quote, '1', '1', '5', '1', str(mult), '1000000')
    return Instrument(m, s, f'{ex.upper()}_FUTURE_{base}_{quote}', '0.0001',
                      category='crypto', canonical_base=base, quantity_multiplier=str(mult))


def _book(bid, ask=None, *, ts=NOW - 0.1):
    b = dec(bid)
    a = dec(ask) if ask is not None else b + dec('0.0001')
    return Book([[str(b), '10000']], [[str(a), '10000']], ts, ts)


class Wave68OpenExcludeAndPrefetchTest(unittest.TestCase):
    def setUp(self):
        self._env = patch.dict(os.environ, {}, clear=True)
        self._env.start()
        self.addCleanup(self._env.stop)

    def test_skip_reason_registered_and_not_recoverable(self):
        self.assertIn('exchange_open_excluded', SKIP_REASONS)
        self.assertIn('exchange_open_excluded', REVIEW_SKIP_REASONS)
        self.assertNotIn('exchange_open_excluded', RECOVERABLE)

    def test_open_excluded_exchanges_parsing_and_fail_closed(self):
        self.assertEqual(open_excluded_exchanges({}), frozenset())
        self.assertEqual(open_excluded_exchanges({'CROSSEX_OPEN_EXCLUDED_EXCHANGES': ''}), frozenset())
        self.assertEqual(open_excluded_exchanges({'CROSSEX_OPEN_EXCLUDED_EXCHANGES': '   '}), frozenset())
        self.assertEqual(open_excluded_exchanges({'CROSSEX_OPEN_EXCLUDED_EXCHANGES': 'aster'}), frozenset(('aster',)))
        self.assertEqual(
            open_excluded_exchanges({'CROSSEX_OPEN_EXCLUDED_EXCHANGES': ' ASTER , HyperLiquid '}),
            frozenset(('aster', 'hyperliquid')),
        )
        for bad in (
            'kraken',
            ',aster',
            'aster,',
            'aster,,gate',
            'aster,aster',
            'as ter',
            123,
            True,
        ):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    open_excluded_exchanges({'CROSSEX_OPEN_EXCLUDED_EXCHANGES': bad})

    def test_main_forwards_wave68_env_keys(self):
        cfg = {
            'CROSSEX_OPEN_EXCLUDED_EXCHANGES': 'aster',
            'CROSSEX_OPTW3_PEER_PREFETCH_COOLDOWN_S': '1.1',
            'CROSSEX_OPTW3_PEER_CONSENSUS': 'live',
            'UNRELATED_SECRET': 'never-copy',
        }
        main_mod._apply_optw_env_overrides(cfg)
        self.assertEqual(os.environ.get('CROSSEX_OPEN_EXCLUDED_EXCHANGES'), 'aster')
        self.assertEqual(os.environ.get('CROSSEX_OPTW3_PEER_PREFETCH_COOLDOWN_S'), '1.1')
        self.assertEqual(os.environ.get('CROSSEX_OPTW3_PEER_CONSENSUS'), 'live')
        self.assertNotIn('UNRELATED_SECRET', os.environ)

    def test_invalid_wave68_env_blocks_auto_open_without_blocking_startup_recovery(self):
        # Codex P1 #1：排除配置或冷却配置非法时，绝不可在 executor.recover() 前中断启动恢复与平仓，但必须告警并 100% 阻断新增自动开仓！
        for bad_env, expected_err in (
            ({'CROSSEX_OPEN_EXCLUDED_EXCHANGES': 'unknown_cex'}, 'invalid_open_excluded_exchanges'),
            ({'CROSSEX_OPTW3_PEER_PREFETCH_COOLDOWN_S': '0.1'}, 'invalid_peer_prefetch_cooldown'),
        ):
            with self.subTest(bad_env=bad_env):
                eng = object.__new__(Engine)
                eng.clock = lambda: NOW
                eng.live = True
                eng.shutdown_requested = False
                eng._runtime_current = lambda: True
                eng._alert_lock = threading.RLock()
                eng._last_wave68_cfg_alert = None
                eng.alert_sink = Mock()
                events = []
                eng.stops = SimpleNamespace(add=Mock(side_effect=AssertionError('must_not_create_stoplock')), reasons={})
                eng.limits = SimpleNamespace(program_scope=True)
                eng.store = SimpleNamespace(
                    recover_watches=Mock(),
                    assert_startable=Mock(),
                    meta=lambda k, d=None: None,
                    set_meta=Mock(),
                    pairs=lambda active=True: [],
                    event=lambda kind, payload: events.append((kind, payload)),
                )
                recover_called = []
                eng.executor = SimpleNamespace(
                    iter_orders=lambda states=(): [],
                    recover=lambda: recover_called.append(True),
                )
                eng.recover_manual_open_on_startup = Mock()
                # 让 validate_startup 抛出哨兵异常，证明 startup 已经完整走过 executor.recover() 与真实 Engine.alert()！
                eng.accounts = SimpleNamespace(
                    validate_startup=Mock(side_effect=RuntimeError('reached_after_recovery')),
                )
                with patch.dict(os.environ, bad_env), patch.object(engine_mod, 'retain_crash_claims'):
                    with self.assertRaisesRegex(RuntimeError, 'reached_after_recovery'):
                        eng.startup()
                    self.assertEqual(recover_called, [True])
                    eng.recover_manual_open_on_startup.assert_called_once()
                    # 使用真实 Engine.alert()：必须记录 ALERT(config_error=...)、通知 alert_sink，且绝不写全局 StopLock！
                    self.assertIn(('ALERT', {'reason': 'wave68_config_invalid', 'config_error': expected_err}), events)
                    eng.alert_sink.assert_called_once_with('wave68_config_invalid')
                    eng.stops.add.assert_not_called()
                    self.assertFalse(eng.can_open())

        # 可信手动开仓（slot origin=='manual' 且 pair 匹配）不得被非法 Wave 6.8 自动开仓配置阻断，但普通自动开仓仍必须被拦！
        eng_m = object.__new__(Engine)
        eng_m.clock = lambda: NOW
        eng_m.shutdown_requested = False
        eng_m._runtime_current = lambda: True
        eng_m._alert_lock = threading.RLock()
        eng_m._last_wave68_cfg_alert = None
        eng_m.alert_sink = None
        eng_m.settings = SimpleNamespace(ceilings=None)
        eng_m.limits = SimpleNamespace(program_scope=False)
        eng_m.account_cache = SimpleNamespace(value=None)
        eng_m.risk = 'RUN'
        eng_m._equity_admin_active = False
        eng_m.stops = []
        eng_m.last_reconcile = NOW - 1.0
        eng_m._observe_stop_file = lambda: False
        eng_m.executor = SimpleNamespace(
            pending_writes=False,
            iter_orders=lambda **kw: [],
            owned=set(),
            order=lambda cid: {'pair_id': 'p-man'} if cid == 'cid-man-1' else None,
        )
        eng_m.store = SimpleNamespace(
            pairs=lambda active=True: [],
            event=lambda *a, **kw: None,
            meta=lambda k, d=None: d,
            cached_meta=lambda k, d=None: d,
            active_manual_open_requests=lambda states=(): [],
            get_open_slot=lambda: {'owner_pair_id': 'p-man', 'origin': 'manual'},
            get_pair=lambda pid: {'id': 'p-man', 'origin': 'manual'} if pid == 'p-man' else None,
        )
        with patch.dict(os.environ, {'CROSSEX_OPEN_EXCLUDED_EXCHANGES': 'unknown_cex'}):
            self.assertFalse(eng_m.can_open())
            self.assertTrue(eng_m._can_open(opening_pair='p-man'))
            self.assertTrue(eng_m.can_open(ignore_cids={'cid-man-1'}))
        # 配置修正后无需手工解锁，自动开仓立即恢复（仅受原有风控/手动槽约束，此处无手动槽则放行）
        eng_m.store.get_open_slot = lambda: None
        self.assertTrue(eng_m.can_open())

    def test_peer_consensus_live_binds_refreshed_b_mids_across_raw_excess_recheck(self):
        # Codex P1 #2：启用 peer_consensus=live 时，Maker 首次通过实时同步价 b_mids 后，二次 raw_excess 复核必须复用绑定 b_mids，绝不可退回旧 references！
        i_bn = _inst('binance', 'TRUTH')
        i_gt = _inst('gate', 'TRUTH')
        i_by = _inst('bybit', 'TRUTH')
        i_ok = _inst('okx', 'TRUTH')
        i_bg = _inst('bitget', 'TRUTH')

        eng = object.__new__(Engine)
        eng.clock = lambda: NOW
        eng._ws_optw3_diag = Counter()
        eng._optw3_confirmed_cache = None
        eng._ws_peer_prefetch_lock = None
        eng._ws_peer_prefetch_pool = None
        eng.market = SimpleNamespace(
            mapping={i.market.key: i for i in (i_bn, i_gt, i_by, i_ok, i_bg)},
            catalog_errors={},
            _last_quote_exchanges=frozenset(BATCH_URLS),
            _last_quote_observations={},
        )
        eng.universe = SimpleNamespace(resolve=lambda xs: xs, mappings=lambda: [], _decisions_ro=lambda: {})

        # 实时盘口：binance=1.0007, gate=1.0040（相对 1.0007 仅 +32.98bp，相对旧快照 1.0000 看似 +40.0bp）
        books = [_book('1.00065', '1.00075', ts=NOW - 0.1), _book('1.00395', '1.00405', ts=NOW - 0.1)]
        # 旧 references 快照：anchor=1.0000，bitget=-12bp（导致 native 失败）
        refs = {
            'at': NOW - 5.0,
            'mids': {
                'binance': '1.0000', 'gate': '1.0040',
                'bybit': '1.0000', 'okx': '1.0000', 'bitget': '0.9988',
            },
        }
        # 实时同步旁观价：bybit=1.0007, okx=1.0007, bitget=0.9995（反向 -11.99bp <= 0.40*32.98bp，触发 A2 拒绝并输出 valid_sync_mids）
        peer_books = {
            i_by.market.key: _book('1.00065', '1.00075', ts=NOW - 0.1),
            i_ok.market.key: _book('1.00065', '1.00075', ts=NOW - 0.1),
            i_bg.market.key: _book('0.99945', '0.99955', ts=NOW - 0.1),
        }
        eng.ws_markets = {i.market.key: i for i in (i_bn, i_gt, i_by, i_ok, i_bg)}
        eng.ws_books = SimpleNamespace(
            read_books=lambda insts, now, **kw: ([peer_books.get(inst.market.key) for inst in insts], None),
        )
        limits = OpeningLimits()
        cache = {}
        env = {'CROSSEX_OPTW3_WS_PEER_REFRESH': 'live', 'CROSSEX_OPTW3_PEER_CONSENSUS': 'live'}
        with patch.dict(os.environ, env):
            # 第 1 次（excess=40bp -> 需 >=28bp）：32.98bp >= 28bp，经 b_peer 通过并绑定 b_mids！
            ev1 = eng._check_outlier(limits, [i_bn, i_gt], books, refs, dec('40'), NOW, _sync_cache=cache)
            self.assertEqual(ev1['optw3_rule'], 'peer_consensus_5v')
            self.assertEqual(ev1['outlier_exchange'], 'gate')
            self.assertEqual(dec(ev1['reference_median']), dec('1.0007'))
            self.assertEqual(cache['chosen_path'], 'b_peer')
            self.assertIn('b_mids', cache)
            self.assertEqual(cache['b_mids']['bybit'], dec('1.0007'))

            # 第 2 次（raw_excess=50bp -> 需 >=35bp）：
            # 若误退回旧 references（anchor=1.0000 -> +40bp >= 35bp）会错误放行；
            # 绑定 b_mids（anchor=1.0007 -> +32.98bp < 35bp）必须严格拒绝！
            with self.assertRaises(AdmissionError) as ctx_raw:
                eng._check_outlier(limits, [i_bn, i_gt], books, refs, dec('50'), NOW,
                                   record_diag=False, _sync_cache=cache)
            self.assertEqual(ctx_raw.exception.reason, 'not_single_venue_outlier')

            # 第 2 次（raw_excess=44bp -> 需 >=30.8bp <= 32.98bp）：必须以绑定 b_mids 通过且锚价保持 1.0007！
            ev2 = eng._check_outlier(limits, [i_bn, i_gt], books, refs, dec('44'), NOW,
                                     record_diag=False, _sync_cache=cache)
            self.assertEqual(dec(ev2['reference_median']), dec('1.0007'))
            self.assertEqual(ev2['outlier_exchange'], 'gate')

            # 缺失 b_mids 的畸形 b_peer 缓存必须 fail-closed 拒绝
            broken_cache = {'chosen_path': 'b_peer', 'outlier_exchange': 'gate'}
            with self.assertRaises(AdmissionError):
                eng._check_outlier(limits, [i_bn, i_gt], books, refs, dec('40'), NOW,
                                   record_diag=False, _sync_cache=broken_cache)

    def test_ws_indep_reject_invalidates_on_open_excluded_change(self):
        # Codex P2 #3：排除集合指纹必须纳入 _ws_indep_reject / _ws_post_gate_funding_reject 约束键，配置变更立即失效！
        lim = OpeningLimits()
        self.assertEqual(_ws_reject_limits_key(lim, ('favorable_funding', 'off'), frozenset()),
                         (lim.funding_rate_8h, lim.funding_diff_bps_h))
        self.assertEqual(_ws_reject_limits_key(lim, ('favorable_funding', 'live'), frozenset()),
                         (lim.funding_rate_8h, lim.funding_diff_bps_h, ('favorable_funding', 'live')))
        k_ast = _ws_reject_limits_key(lim, ('favorable_funding', 'off'), frozenset(('aster',)))
        k_bg = _ws_reject_limits_key(lim, ('favorable_funding', 'off'), frozenset(('bitget',)))
        self.assertEqual(len(k_ast), 4)
        self.assertNotEqual(k_ast, k_bg)

        # 验证 ingest_ws 在 CROSSEX_OPEN_EXCLUDED_EXCHANGES 变更后会立即弹出旧 _ws_indep_reject 并清空 duplicate
        i_bn = _inst('binance', 'TRUTH')
        i_gt = _inst('gate', 'TRUTH')
        key = (i_bn.market.key, i_gt.market.key)
        tok = SimpleNamespace(epochs=((1, 1), (1, 1)), revisions=(1, 1))
        cand = Candidate(
            buy_key=i_bn.market.key, sell_key=i_gt.market.key,
            first_seen_at=NOW - 0.05, received_at=NOW - 0.05, enqueued_at=NOW - 0.04,
            bounds=(dec('0.003'), dec('0.003'), dec('0.003')), token=tok,
        )
        eng = object.__new__(Engine)
        eng._coordinator_lock = threading.RLock()
        eng._ws_retry_lock = threading.Lock()
        eng.phase3_mode = 3
        eng.clock = lambda: NOW
        eng.ws_counts = Counter()
        eng.ws_diag_counts = Counter()
        eng._ws_review_ms = deque(maxlen=16)
        eng._ws_review_by_reason = {}
        eng.ws_latency = {k: deque(maxlen=16) for k in ('local_receipt_to_review', 'rx_to_enqueue',
                                                        'enqueue_to_review', 'first_enqueue_to_review')}
        eng.ws_markets = {i_bn.market.key: i_bn, i_gt.market.key: i_gt}
        eng.ws_covered = lambda legs: True
        eng._prewarmer = SimpleNamespace(prioritize=Mock(), preflight_versions=lambda k: (1, 1))
        eng.ws_books = SimpleNamespace()
        eng.opening_limits = SimpleNamespace(restricted=lambda v: lim)
        eng._ws_snapshot = lambda *a, **kw: (None, None)
        eng._screen_ws_open = lambda *a, **kw: (True, 1, None)
        eng.accounts = SimpleNamespace(_bitget_settings_version=0)
        eng.store = SimpleNamespace()
        eng.stops = []
        eng.limits = SimpleNamespace(program_scope=False)
        eng.can_open = lambda: True
        eng._stop_epoch = 0
        eng._ws_recent = {}
        eng._ws_preflight_retry = {key: (cand, (i_bn, i_gt))}
        eng._ws_retry_ready = set()
        eng._ws_indep_reject = OrderedDict({
            key: _FundingReject(
                eng._prewarmer, eng.ws_books, tok.epochs, (1, 1), 1,
                k_ast, 0, None, None, dec(NOW), dec(NOW + 60), 'funding_diff',
            )
        })
        eng._review_claimed = Mock(return_value=None)
        # 当前环境改为 bitget 排除（原缓存记录为 aster 排除），ingest_ws 必须立刻清除旧 indep_reject 并重新复核！
        with patch.dict(os.environ, {'CROSSEX_OPEN_EXCLUDED_EXCHANGES': 'bitget'}):
            with patch.object(engine_mod, '_reject_matches', return_value=True):
                eng.ingest_ws(cand)
        self.assertNotIn(key, eng._ws_indep_reject)
        eng._review_claimed.assert_called_once()

    def test_early_exclusion_in_cold_prefetch_watch_and_review_claimed(self):
        # Codex P2 #4：冷预取、watch、REST _review_claimed 必须在解析后、预取/账户检查前就拦截被排除交易所！
        i_ast = _inst('aster', 'TRUTH')
        i_bn = _inst('binance', 'TRUTH')
        key = (i_bn.market.key, i_ast.market.key)

        eng = object.__new__(Engine)
        eng._coordinator_lock = threading.RLock()
        eng.clock = lambda: NOW
        eng.phase3_mode = 3
        eng._closed = False
        eng.bases = set()
        eng.ws_covered = lambda legs: False
        eng.market = SimpleNamespace(mapping={i_bn.market.key: i_bn, i_ast.market.key: i_ast})
        eng.universe = SimpleNamespace(resolve=Mock(side_effect=AssertionError('resolve_should_not_run')))
        eng.store = SimpleNamespace(
            lock=threading.Lock(),
            meta=lambda k, d=None: None,
            skip=Mock(),
            _inst_cd_active_cache=None,
            iter_pairs=lambda active=True: [],
        )
        eng._cold_active_bases = frozenset()
        eng._cold_baseline_states = {}
        eng._has_cold_review_dependency = lambda insts, for_prefetch=True: True
        eng._cold_requests = {}
        eng._cold_prefetch_pool = SimpleNamespace(submit=Mock(side_effect=AssertionError('prefetch_should_not_run')))
        eng._last_stop_mtime_ns = None
        eng._stop_epoch = 0
        eng._observe_stop_file = lambda: False
        eng._current_pause_epoch = lambda: 0
        eng.can_open = lambda: True
        eng._watch_prefetch = {}
        eng._review_claimed = Mock(side_effect=AssertionError('watch_review_should_not_run'))
        eng.cold_generation = 1
        eng._cold_invalidate_epoch = 0
        eng._cold_lock = threading.Lock()
        eng._ws_legs = lambda legs: []

        payload = {
            'id': 'trig-ast-1',
            'buy_market_key': {'exchange': 'binance', 'market_type': 'future', 'raw_symbol': 'TRUTHUSDT'},
            'sell_market_key': {'exchange': 'aster', 'market_type': 'future', 'raw_symbol': 'TRUTHUSDT'},
            'opened_at': NOW - 1.0,
            'recorded_at': NOW - 0.5,
            'symbol': 'TRUTHUSDT',
            'gross_bps': '40',
            'strategy_version': 'shadow-v2',
            'variant': 'conv-half',
            'spread_tier': '0.3–0.5%',
            'liquidity': 'gt50k',
            'fake_flag': False,
        }
        # 正向对照：未排除 aster 时，cold_shadow_prefetch_spec 与 prefetch_cold_instruments 均真实命中预取路径（消除假阳性）
        eng.universe = SimpleNamespace(resolve=Mock(side_effect=lambda xs: xs))
        eng._uses_v2_baseline = lambda insts: False
        def _done_future(*a, **kw):
            f = Future()
            f.set_result(True)
            return f

        eng._cold_prefetch_pool = SimpleNamespace(submit=Mock(side_effect=_done_future))
        spec_without_exclude = eng.cold_shadow_prefetch_spec(payload, include_books=True)
        self.assertIsNotNone(spec_without_exclude)
        self.assertEqual(eng.universe.resolve.call_count, 1)
        self.assertTrue(eng.prefetch_cold_instruments([i_bn, i_ast], include_books=False))
        self.assertEqual(eng._cold_prefetch_pool.submit.call_count, 2)

        eng._cold_requests = {}
        eng.universe = SimpleNamespace(resolve=Mock(side_effect=AssertionError('resolve_should_not_run')))
        eng._cold_prefetch_pool = SimpleNamespace(submit=Mock(side_effect=AssertionError('prefetch_should_not_run')))
        with patch.dict(os.environ, {'CROSSEX_OPEN_EXCLUDED_EXCHANGES': 'aster'}):
            # 1) cold_shadow_prefetch_spec 与 prefetch_cold_instruments 均直接返回 None/False，不触发任何网络预取与线程池提交
            self.assertIsNone(eng.cold_shadow_prefetch_spec(payload, include_books=True))
            self.assertFalse(eng.prefetch_cold_instruments([i_bn, i_ast], include_books=False))
            eng.universe.resolve.assert_not_called()
            eng._cold_prefetch_pool.submit.assert_not_called()

            # 2) step_watch 直接完结已排队的 aster watch，不触发冷盘口预取也不进入 _review_claimed
            item = WatchCandidate('trig-ast-1', key, payload, NOW - 10.0, NOW + 30.0, 1, 0, 'review_rejected')
            eng._watch = {key: item}
            self.assertFalse(eng.step_watch())
            self.assertEqual(eng._watch, {})
            eng.store.skip.assert_called_once()
            self.assertEqual(eng.store.skip.call_args[0][1], 'exchange_open_excluded')

            # 2b) step_watch 对非排除候选：universe.resolve() 抛普通 ValueError 时，绝不可提前 return 卡死队首，必须推进 attempts 并进入 _review_claimed！
            i_gt = _inst('gate', 'TRUTH')
            key_ok = (i_bn.market.key, i_gt.market.key)
            eng.market.mapping[i_gt.market.key] = i_gt
            eng.universe = SimpleNamespace(resolve=Mock(side_effect=ValueError('ordinary_resolve_error')))
            eng._review_claimed = Mock()
            item_ok = WatchCandidate('trig-ok-1', key_ok, payload, NOW - 10.0, NOW + 30.0, 1, 0, 'review_rejected')
            eng._watch = {key_ok: item_ok}
            eng.step_watch()
            self.assertEqual(item_ok.attempts, 2)
            eng._review_claimed.assert_called_once()

            # 3) _review_claimed 在 settings.read() / _check_review_risk() 之前就以 exchange_open_excluded 拦截！
            eng2 = object.__new__(Engine)
            eng2.clock = lambda: NOW
            eng2.phase3_mode = 3
            eng2.store = SimpleNamespace(lock=threading.Lock(), skip=Mock(), meta=lambda k, d=None: None)
            eng2._observe_stop_file = lambda: False
            eng2._stop_epoch = 0
            eng2._watch = {}
            eng2._watch_recent_until = {}
            eng2.market = SimpleNamespace(mapping={i_bn.market.key: i_bn, i_ast.market.key: i_ast})
            eng2.external = SimpleNamespace(check_order=lambda *a, **kw: None)
            eng2.settings = SimpleNamespace(read=Mock(side_effect=AssertionError('settings_should_not_be_read')))
            eng2._check_review_risk = Mock(side_effect=AssertionError('account_risk_should_not_run'))
            eng2._last_stop_mtime_ns = None
            eng2._review_claimed(payload, NOW - 0.5)
            eng2.store.skip.assert_called_once()
            self.assertEqual(eng2.store.skip.call_args[0][1], 'exchange_open_excluded')
            eng2.settings.read.assert_not_called()
            eng2._check_review_risk.assert_not_called()

    def test_ingest_ws_fast_drops_excluded_before_prewarmer_and_passes_mainstream(self):
        eng = object.__new__(Engine)
        eng._coordinator_lock = threading.RLock()
        eng.phase3_mode = 3
        eng.clock = lambda: NOW
        eng.ws_counts = Counter()
        eng.ws_diag_counts = Counter()
        eng._prewarmer = Mock()
        eng.ws_covered = lambda legs: True

        i_ast = _inst('aster', 'TRUTH')
        i_bn = _inst('binance', 'TRUTH')
        i_gt = _inst('gate', 'TRUTH')
        eng.ws_markets = {i.market.key: i for i in (i_ast, i_bn, i_gt)}
        tok = SimpleNamespace(epochs=((1, 1), (1, 1)), revisions=(1, 1))
        cand_ast = Candidate(
            buy_key=i_bn.market.key, sell_key=i_ast.market.key,
            first_seen_at=NOW - 0.05, received_at=NOW - 0.05, enqueued_at=NOW - 0.04,
            bounds=(dec('0.003'), dec('0.003'), dec('0.003')), token=tok,
        )
        with patch.dict(os.environ, {'CROSSEX_OPEN_EXCLUDED_EXCHANGES': 'aster'}):
            eng.ingest_ws(cand_ast)
        self.assertEqual(eng.ws_diag_counts['exchange_open_excluded_dropped'], 1)
        eng.prewarmer.prioritize.assert_not_called()

        # 非法配置（排除集合或冷却秒数）在 ingest_ws 必须 fail-closed 丢弃并计 config_invalid_dropped
        with patch.dict(os.environ, {'CROSSEX_OPEN_EXCLUDED_EXCHANGES': 'bad_ex'}):
            eng.ingest_ws(cand_ast)
        with patch.dict(os.environ, {'CROSSEX_OPTW3_PEER_PREFETCH_COOLDOWN_S': '0.1'}):
            eng.ingest_ws(cand_ast)
        self.assertEqual(eng.ws_diag_counts['config_invalid_dropped'], 2)
        eng.prewarmer.prioritize.assert_not_called()

        # 主流所（binance|gate）不被 aster 排除拦下，可正常走到 prewarmer.prioritize
        cand_ok = Candidate(
            buy_key=i_bn.market.key, sell_key=i_gt.market.key,
            first_seen_at=NOW - 0.05, received_at=NOW - 0.05, enqueued_at=NOW - 0.04,
            bounds=(dec('0.003'), dec('0.003'), dec('0.003')), token=tok,
        )
        eng.opening_limits = SimpleNamespace(restricted=lambda v: OpeningLimits())
        eng._ws_snapshot = Mock(side_effect=AdmissionError('book_stale'))
        with patch.dict(os.environ, {'CROSSEX_OPEN_EXCLUDED_EXCHANGES': 'aster'}):
            eng.ingest_ws(cand_ok)
        eng.prewarmer.prioritize.assert_called_once()
        self.assertEqual(eng.ws_diag_counts['snapshot_dropped'], 1)

    def test_opening_gates_block_auto_but_allow_manual_hedge_and_reference(self):
        i_ast = _inst('aster', 'TRUTH')
        i_bn = _inst('binance', 'TRUTH')
        i_gt = _inst('gate', 'TRUTH')
        i_by = _inst('bybit', 'TRUTH')
        i_ok = _inst('okx', 'TRUTH')

        eng = object.__new__(Engine)
        eng.clock = lambda: NOW
        eng.settings = SimpleNamespace(read=lambda: {'version': 1, 'values': {'order_usd_max': 15}})
        eng.opening_limits = SimpleNamespace(restricted=lambda v: OpeningLimits())
        eng._runtime_current = lambda: True
        eng.external = SimpleNamespace(check_order=lambda *a, **kw: None)
        eng.market = SimpleNamespace(
            mapping={i.market.key: i for i in (i_ast, i_bn, i_gt, i_by, i_ok)},
            catalog_errors={},
            _last_quote_exchanges=frozenset(BATCH_URLS),
            _last_quote_observations={},
        )
        eng.universe = SimpleNamespace(resolve=lambda xs: xs, mappings=lambda: [], _decisions_ro=lambda: {})
        eng._ws_optw3_diag = Counter()
        eng._optw3_confirmed_cache = None
        eng._ws_peer_prefetch_lock = None
        eng._ws_peer_prefetch_pool = None
        eng._maker_stopped = lambda pair: False
        eng._check_instrument_cooldowns = Mock()

        with patch.dict(os.environ, {'CROSSEX_OPEN_EXCLUDED_EXCHANGES': 'aster'}):
            # 1) opening_review 立即拒绝 aster 自动开仓
            with self.assertRaises(AdmissionError) as ctx_rev:
                eng.opening_review([i_bn, i_ast], ('0.0003', '0.0003'), [], (dec('1e6'), dec('1e6')), {})
            self.assertEqual(ctx_rev.exception.reason, 'exchange_open_excluded')

            # 2) check_send_config 拦截自动单，但绝不拦截 origin=='manual' 手动开仓！
            with self.assertRaises(AdmissionError) as ctx_auto:
                eng.check_send_config({'id': 'p-auto', 'entry_mode': 'maker_taker'}, [i_bn, i_ast])
            self.assertEqual(ctx_auto.exception.reason, 'exchange_open_excluded')
            # 手动开仓通过 check_send_config 的排除检查（不会抛 exchange_open_excluded）
            eng.check_send_config({'id': 'p-man', 'origin': 'manual', 'entry_mode': 'taker_taker'}, [i_bn, i_ast])

            # 3) _maker_release: posting=True 拦截 aster 开仓，posting=False（已成交 Maker 的对冲腿！）绝不被排除门禁拦截
            pair = {
                'id': 'p-m1', 'base': 'TRUTH', 'baseline_at_open': '0',
                'config_at_open': {'values': {}},
                'maker_reservation': {'maker_leg': 0, 'hedge_leg': 1},
            }
            with self.assertRaises(AdmissionError) as ctx_post:
                eng._maker_release(pair, {'role': 'maker_open', 'leg': 0}, [i_bn, i_ast], [_book('1.0'), _book('1.004')])
            self.assertEqual(ctx_post.exception.reason, 'exchange_open_excluded')

            # posting=False 进入对冲路径（停在 _ws_pair_books 或下游检查，绝不抛 exchange_open_excluded）
            eng._ws_pair_books = Mock(side_effect=RuntimeError('reached_hedge_path'))
            with self.assertRaisesRegex(RuntimeError, 'reached_hedge_path'):
                eng._maker_release(pair, {'role': 'hedge_open', 'leg': 1}, [i_bn, i_ast], [_book('1.0'), _book('1.004')])

            # 4) aster 仍保留在参考价集合中，不影响 binance|gate 纯主流所的异常所共识校验！
            books = [_book('1.0000', '1.0002'), _book('1.0040', '1.0042')]
            refs = {'at': NOW - 5.0, 'mids': {'binance': '1.0001', 'gate': '1.0041', 'aster': '1.0001', 'bybit': '1.0001', 'okx': '1.0001'}}
            ev = eng._check_outlier(OpeningLimits(), [i_bn, i_gt], books, refs, dec('30'), NOW)
            self.assertEqual(ev['outlier_exchange'], 'gate')
            self.assertIn('aster', ev['reference_venues'])

    def test_peer_prefetch_cooldown_env_and_runtime_effect(self):
        self.assertEqual(_ws_peer_prefetch_cooldown_seconds({}), _WS_PEER_PREFETCH_COOLDOWN_S)
        self.assertEqual(_ws_peer_prefetch_cooldown_seconds({'CROSSEX_OPTW3_PEER_PREFETCH_COOLDOWN_S': '  '}), _WS_PEER_PREFETCH_COOLDOWN_S)
        self.assertEqual(_ws_peer_prefetch_cooldown_seconds({'CROSSEX_OPTW3_PEER_PREFETCH_COOLDOWN_S': '1.1'}), 1.1)
        self.assertEqual(_ws_peer_prefetch_cooldown_seconds({'CROSSEX_OPTW3_PEER_PREFETCH_COOLDOWN_S': '0.5'}), 0.5)
        self.assertEqual(_ws_peer_prefetch_cooldown_seconds({'CROSSEX_OPTW3_PEER_PREFETCH_COOLDOWN_S': '30'}), 30.0)
        for bad in ('0.49', '30.1', '-1', '1_1', 'NaN', 'Infinity', 'abc', True):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    _ws_peer_prefetch_cooldown_seconds({'CROSSEX_OPTW3_PEER_PREFETCH_COOLDOWN_S': bad})

        # 实测 _maybe_prefetch_ws_sync_peers 在 +1.2s 时：1.1s 冷却允许再次触发，默认 2.5s 冷却命中 skipped_cooldown
        i_bn = _inst('binance', 'TRUTH')
        i_gt = _inst('gate', 'TRUTH')
        i_by = _inst('bybit', 'TRUTH')
        i_ok = _inst('okx', 'TRUTH')

        def make_eng():
            e = object.__new__(Engine)
            e._ws_peer_prefetch_lock = threading.Lock()
            e._ws_peer_prefetch_closed = False
            e._ws_peer_prefetch_gen = 1
            e._ws_peer_prefetch_seq = 0
            e._ws_peer_prefetch_inflight = {}
            e._ws_peer_prefetch_futures = set()
            e._ws_peer_prefetch_last_at = OrderedDict()
            e._ws_peer_prefetch_ex_last_at = {}
            e._ws_peer_prefetch_diag = Counter()
            e._closed = False
            e.shutdown_requested = False
            e.market = SimpleNamespace(
                mapping={i.market.key: i for i in (i_bn, i_gt, i_by, i_ok)},
                peer_reference_books=lambda *a, **kw: [],
            )

            class ImmediatePool:
                def submit(self, fn, *args):
                    # 模拟立即完成并清空 inflight，让测试纯测冷却时间窗
                    e._ws_peer_prefetch_inflight.clear()
                    f = Future()
                    f.set_result(None)
                    return f

            e._ws_peer_prefetch_pool = ImmediatePool()
            return e

        mids = {'binance': dec('1.0000'), 'gate': dec('1.0040'), 'bybit': dec('1.0025'), 'okx': dec('1.0000')}
        lim = OpeningLimits()

        # (a) cooldown=1.1s：t=100.0 触发，t=101.2（>1.1s 且 >0.5s ex_gap）再次触发成功！
        e_fast = make_eng()
        mono = [100.0]
        with patch.dict(os.environ, {'CROSSEX_OPTW3_WS_SYNC_PEER_PREFETCH': 'live', 'CROSSEX_OPTW3_PEER_PREFETCH_COOLDOWN_S': '1.1'}):
            with patch.object(engine_mod.time, 'monotonic', side_effect=lambda: mono[0]):
                self.assertEqual(e_fast._maybe_prefetch_ws_sync_peers('TRUTH', ('binance', 'gate'), mids, ('okx',), lim, {}), 1)
                mono[0] = 101.2
                self.assertEqual(e_fast._maybe_prefetch_ws_sync_peers('TRUTH', ('binance', 'gate'), mids, ('okx',), lim, {}), 1)
        self.assertEqual(e_fast._ws_peer_prefetch_diag['triggered'], 2)
        self.assertEqual(e_fast._ws_peer_prefetch_diag['skipped_cooldown'], 0)

        # (b) 默认 cooldown=2.5s：t=101.2 被 skipped_cooldown 拦下
        e_def = make_eng()
        mono2 = [100.0]
        with patch.dict(os.environ, {'CROSSEX_OPTW3_WS_SYNC_PEER_PREFETCH': 'live'}):
            with patch.object(engine_mod.time, 'monotonic', side_effect=lambda: mono2[0]):
                self.assertEqual(e_def._maybe_prefetch_ws_sync_peers('TRUTH', ('binance', 'gate'), mids, ('okx',), lim, {}), 1)
                mono2[0] = 101.2
                self.assertEqual(e_def._maybe_prefetch_ws_sync_peers('TRUTH', ('binance', 'gate'), mids, ('okx',), lim, {}), 0)
        self.assertEqual(e_def._ws_peer_prefetch_diag['triggered'], 1)
        self.assertEqual(e_def._ws_peer_prefetch_diag['skipped_cooldown'], 1)

        # (c) 非法冷却配置 fail-closed 返回 0
        with patch.dict(os.environ, {'CROSSEX_OPTW3_WS_SYNC_PEER_PREFETCH': 'live', 'CROSSEX_OPTW3_PEER_PREFETCH_COOLDOWN_S': 'bad'}):
            self.assertEqual(e_def._maybe_prefetch_ws_sync_peers('TRUTH', ('binance', 'gate'), mids, ('okx',), lim, {}), 0)

    def test_valid_mapping_entry_decimal_fast_path_preserves_fail_closed(self):
        ok_inst = _inst('okx', 'TRUTH', mult='1000')
        parsed = Engine._optw3_valid_mapping_entry(
            ok_inst.market.key, ok_inst, {ok_inst.market.key: ('TRUTH', Decimal('1000'))},
        )
        self.assertIsNotNone(parsed)
        self.assertEqual(parsed[6], Decimal('1000'))
        self.assertEqual(parsed[7], Decimal('1000'))

        for bad_mult in (Decimal('0'), Decimal('-1'), Decimal('NaN'), Decimal('Infinity'), True, 'bad'):
            bad_inst = SimpleNamespace(
                market=ok_inst.market, spec=ok_inst.spec, category='crypto',
                trading_blocked=False, multiplier=bad_mult,
            )
            self.assertIsNone(Engine._optw3_valid_mapping_entry(ok_inst.market.key, bad_inst, {}))
            self.assertIsNone(Engine._optw3_valid_mapping_entry(
                ok_inst.market.key, ok_inst, {ok_inst.market.key: ('TRUTH', bad_mult)},
            ))


if __name__ == '__main__':
    unittest.main()
