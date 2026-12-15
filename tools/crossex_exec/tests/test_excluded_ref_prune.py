"""已排除异常旁观参考所去毒（CROSSEX_EXCLUDED_REF_PRUNE）全边界对抗回归测试。"""
from collections import Counter
from concurrent.futures import Future
from contextlib import nullcontext
from decimal import Decimal
import os
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from tools.fill_sim.core import Book, Market, dec
from tools.crossex_exec import __main__ as main_mod
from tools.crossex_exec.admission import AdmissionError, OpeningLimits
from tools.crossex_exec.baseline import BATCH_URLS
from tools.crossex_exec.engine import (
    Engine,
    _ws_reject_limits_key,
    excluded_ref_prune_enabled,
)
from tools.crossex_exec.policy import Instrument, Spec
from tools.crossex_exec.quote_pricing import trading_fx_band
from tools.crossex_exec.sentinel import SentinelHint, SentinelPlan
from tools.crossex_exec.trigger_bus import Candidate
from tools.crossex_exec.ws_residency import ResidencyPlan


NOW = 1797310000.0


def _inst(ex, base='EDEN', *, quote='USDT', raw=None, tick='0.00001'):
    if raw is None:
        if ex == 'gate':
            raw = f'{base}_{quote}'
        elif ex == 'okx':
            raw = f'{base}-{quote}-SWAP'
        elif ex in ('hyperliquid', 'lighter'):
            raw = base
        else:
            raw = f'{base}{quote}'
    m = Market(ex, 'future', raw)
    s = Spec(base, quote, '1', '1', '1', '5', '1', '1000000')
    return Instrument(m, s, f'{ex.upper()}_FUTURE_{base}_{quote}', str(tick),
                      category='crypto', canonical_base=base)


def _book(bid, ask=None, *, at=NOW - 0.05, exchange_at=None):
    ask = bid if ask is None else ask
    ex_at = at if exchange_at is None else exchange_at
    return Book([(dec(bid), dec('1000'))], [(dec(ask), dec('1000'))], at, ex_at)


def _make_engine(insts):
    eng = object.__new__(Engine)
    eng.clock = lambda: NOW
    eng._ws_optw3_diag = Counter()
    eng._optw3_confirmed_cache = None
    eng._ws_peer_prefetch_lock = None
    eng._ws_peer_prefetch_pool = None
    eng.market = SimpleNamespace(
        mapping={i.market.key: i for i in insts},
        catalog_errors={},
        _last_quote_exchanges=frozenset(BATCH_URLS),
        _last_quote_observations={},
    )
    eng.universe = SimpleNamespace(
        resolve=lambda xs: xs,
        mappings=lambda: [],
        _decisions_ro=lambda: {},
        eligibility=lambda inst: ('crypto', 'ok'),
    )
    eng.baseline = None
    eng.ws_books = None
    eng.ws_markets = {}
    return eng


class ExcludedRefPruneTest(unittest.TestCase):
    def test_switch_strict_parsing_and_env_forwarding(self):
        self.assertTrue(excluded_ref_prune_enabled({}))
        self.assertTrue(excluded_ref_prune_enabled({'CROSSEX_EXCLUDED_REF_PRUNE': '1'}))
        self.assertFalse(excluded_ref_prune_enabled({'CROSSEX_EXCLUDED_REF_PRUNE': '0'}))
        for bad in ('', ' ', ' 1 ', 'true', 'false', '2', '-1', 'yes', True):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError) as ctx:
                    excluded_ref_prune_enabled({'CROSSEX_EXCLUDED_REF_PRUNE': bad})
                self.assertEqual(str(ctx.exception), 'invalid_excluded_ref_prune')

        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop('CROSSEX_EXCLUDED_REF_PRUNE', None)
            main_mod._apply_optw_env_overrides({'CROSSEX_EXCLUDED_REF_PRUNE': '0', 'OTHER': 'x'})
            self.assertEqual(os.environ.get('CROSSEX_EXCLUDED_REF_PRUNE'), '0')
            self.assertNotIn('OTHER', os.environ)

    def test_invalid_switch_or_excluded_fails_closed_in_check_outlier_and_ingest_ws(self):
        i_bn, i_gt, i_by, i_ok, i_ast = (_inst(ex) for ex in ('binance', 'gate', 'bybit', 'okx', 'aster'))
        eng = _make_engine((i_bn, i_gt, i_by, i_ok, i_ast))
        books = [_book('1.0000', '1.0000'), _book('1.0150', '1.0150')]
        refs = {
            'at': NOW - 5.0,
            'mids': {'binance': '1.0000', 'bybit': '1.0000', 'okx': '1.0000', 'gate': '1.0150', 'aster': '0.9934'},
        }
        with patch.dict(os.environ, {'CROSSEX_OPEN_EXCLUDED_EXCHANGES': 'aster', 'CROSSEX_EXCLUDED_REF_PRUNE': 'bad'}):
            with self.assertRaises(ValueError):
                eng._check_outlier(OpeningLimits(), [i_bn, i_gt], books, refs, dec('140'), NOW)
        with patch.dict(os.environ, {'CROSSEX_OPEN_EXCLUDED_EXCHANGES': 'bad_ex', 'CROSSEX_EXCLUDED_REF_PRUNE': '1'}):
            with self.assertRaises(ValueError):
                eng._check_outlier(OpeningLimits(), [i_bn, i_gt], books, refs, dec('140'), NOW)

        # ingest_ws 遇非法 CROSSEX_EXCLUDED_REF_PRUNE 必须计入 config_invalid_dropped 拒绝处理
        eng._coordinator_lock = threading.RLock()
        eng.phase3_mode = 3
        eng.ws_counts = Counter()
        eng.ws_diag_counts = Counter()
        eng._prewarmer = Mock()
        eng.ws_covered = lambda legs: True
        eng.ws_markets = {i_bn.market.key: i_bn, i_gt.market.key: i_gt}
        tok = SimpleNamespace(epochs=((1, 1), (1, 1)), revisions=(1, 1))
        cand = Candidate(
            buy_key=i_bn.market.key, sell_key=i_gt.market.key,
            first_seen_at=NOW - 0.05, received_at=NOW - 0.05, enqueued_at=NOW - 0.04,
            bounds=(dec('0.003'), dec('0.003'), dec('0.003')), token=tok,
        )
        with patch.dict(os.environ, {'CROSSEX_OPEN_EXCLUDED_EXCHANGES': 'aster', 'CROSSEX_EXCLUDED_REF_PRUNE': 'bad'}):
            eng.ingest_ws(cand)
        self.assertEqual(eng.ws_diag_counts['config_invalid_dropped'], 1)
        eng.prewarmer.prioritize.assert_not_called()

    def test_ws_reject_limits_key_changes_when_prune_switch_toggles(self):
        lim = OpeningLimits()
        k_on = _ws_reject_limits_key(lim, ('favorable_funding', 'off'), frozenset(('aster',)), True)
        k_off = _ws_reject_limits_key(lim, ('favorable_funding', 'off'), frozenset(('aster',)), False)
        self.assertEqual(len(k_on), 4)
        self.assertEqual(len(k_off), 5)
        self.assertNotEqual(k_on, k_off)

    def test_eden_5v_depegged_aster_clean_native_rescues_even_with_optw3_off(self):
        i_bn, i_gt, i_by, i_ok, i_ast = (_inst(ex, 'EDEN') for ex in ('binance', 'gate', 'bybit', 'okx', 'aster'))
        eng = _make_engine((i_bn, i_gt, i_by, i_ok, i_ast))
        books = [_book('1.0000', '1.0000'), _book('1.0152', '1.0152')]
        refs = {
            'at': NOW - 5.0,
            'mids': {
                'binance': '1.0000', 'bybit': '1.0002', 'okx': '0.9999',
                'gate': '1.0152', 'aster': '0.9934',  # aster 脱锚 -66 bps
            },
        }
        # OptW.3 开关全关仍生效
        env_on = {
            'CROSSEX_OPEN_EXCLUDED_EXCHANGES': 'aster',
            'CROSSEX_EXCLUDED_REF_PRUNE': '1',
            'CROSSEX_OPTW3_WS_PEER_REFRESH': 'off',
            'CROSSEX_OPTW3_PEER_CONSENSUS': 'off',
            'CROSSEX_OPTW3_MISSING_LEG_REF': 'off',
        }
        with patch.dict(os.environ, env_on):
            ev = eng._check_outlier(OpeningLimits(), [i_bn, i_gt], books, refs, dec('145'), NOW)
        self.assertEqual(ev['outlier_exchange'], 'gate')
        self.assertEqual(ev['excluded_ref_pruned'], ['aster'])
        self.assertEqual(ev['optw3_rule'], 'excluded_ref_prune')
        self.assertNotIn('aster', ev['reference_venues'])
        self.assertEqual(eng._ws_optw3_diag['live_rescued:excluded_ref_prune'], 1)

        # 回滚开关设为 '0' 立即恢复旧行为（拒绝）
        with patch.dict(os.environ, {**env_on, 'CROSSEX_EXCLUDED_REF_PRUNE': '0'}):
            with self.assertRaises(AdmissionError) as ctx:
                eng._check_outlier(OpeningLimits(), [i_bn, i_gt], books, refs, dec('145'), NOW)
            self.assertEqual(ctx.exception.reason, 'not_single_venue_outlier')

    def test_healthy_aster_stays_in_reference_venues_and_non_anomalous_aster_not_pruned(self):
        i_bn, i_gt, i_by, i_ok, i_ast = (_inst(ex, 'EDEN') for ex in ('binance', 'gate', 'bybit', 'okx', 'aster'))
        eng = _make_engine((i_bn, i_gt, i_by, i_ok, i_ast))
        books = [_book('1.0000', '1.0000'), _book('1.0040', '1.0040')]
        env = {'CROSSEX_OPEN_EXCLUDED_EXCHANGES': 'aster', 'CROSSEX_EXCLUDED_REF_PRUNE': '1'}

        # 1) 健康 aster：原生通过，保留 aster 且不带 excluded_ref_pruned
        refs_ok = {
            'at': NOW - 5.0,
            'mids': {'binance': '1.0000', 'bybit': '1.0000', 'okx': '1.0000', 'gate': '1.0040', 'aster': '1.0000'},
        }
        with patch.dict(os.environ, env):
            ev = eng._check_outlier(OpeningLimits(), [i_bn, i_gt], books, refs_ok, dec('30'), NOW)
        self.assertEqual(ev['outlier_exchange'], 'gate')
        self.assertIn('aster', ev['reference_venues'])
        self.assertNotIn('excluded_ref_pruned', ev)

        # 2) 真实第二异常所是 bybit（aster 本身正常 0 bps）：严禁剔除健康 aster，必须拒绝！
        refs_by_bad = {
            'at': NOW - 5.0,
            'mids': {'binance': '1.0000', 'bybit': '1.0035', 'okx': '1.0000', 'gate': '1.0040', 'aster': '1.0000'},
        }
        with patch.dict(os.environ, {**env, 'CROSSEX_OPTW3_WS_PEER_REFRESH': 'off', 'CROSSEX_OPTW3_PEER_CONSENSUS': 'off'}):
            with self.assertRaises(AdmissionError) as ctx:
                eng._check_outlier(OpeningLimits(), [i_bn, i_gt], books, refs_by_bad, dec('30'), NOW)
            self.assertEqual(ctx.exception.reason, 'not_single_venue_outlier')

    def test_3v_aia_preserved_and_4v_2v2_conservatively_rejected(self):
        i_bn, i_gt, i_by, i_ast = (_inst(ex, 'AIA') for ex in ('binance', 'gate', 'bybit', 'aster'))
        eng = _make_engine((i_bn, i_gt, i_by, i_ast))
        env = {
            'CROSSEX_OPEN_EXCLUDED_EXCHANGES': 'aster',
            'CROSSEX_EXCLUDED_REF_PRUNE': '1',
            'CROSSEX_OPTW3_WS_PEER_REFRESH': 'off',
            'CROSSEX_OPTW3_PEER_CONSENSUS': 'off',
        }
        books = [_book('1.0000', '1.0000'), _book('1.0040', '1.0040')]

        # 1) 3 所健康 AIA：原生照常通过
        refs_aia = {'at': NOW - 5.0, 'mids': {'binance': '1.0000', 'gate': '1.0040', 'aster': '1.0000'}}
        with patch.dict(os.environ, env):
            ev = eng._check_outlier(OpeningLimits(), [i_bn, i_gt], books, refs_aia, dec('30'), NOW)
        self.assertEqual(ev['outlier_exchange'], 'gate')
        self.assertIn('aster', ev['reference_venues'])

        # 2) 3 所脱锚 UP/XNY：剔除后仅剩 2 所 < 4，严格拒绝
        refs_up = {'at': NOW - 5.0, 'mids': {'binance': '1.0000', 'gate': '1.0040', 'aster': '0.9920'}}
        with patch.dict(os.environ, env):
            with self.assertRaises(AdmissionError):
                eng._check_outlier(OpeningLimits(), [i_bn, i_gt], books, refs_up, dec('30'), NOW)

        # 3) 4 所币（3 主流 + aster，例如 2-vs-2 同涨）：剔除后仅剩 3 所 < 4，保守拒绝防误判！
        refs_4v = {
            'at': NOW - 5.0,
            'mids': {'binance': '1.0000', 'bybit': '1.0000', 'gate': '1.0040', 'aster': '1.0040'},
        }
        with patch.dict(os.environ, env):
            with self.assertRaises(AdmissionError):
                eng._check_outlier(OpeningLimits(), [i_bn, i_gt], books, refs_4v, dec('30'), NOW)

    def test_manual_aster_leg_never_pruned(self):
        i_bn, i_gt, i_by, i_ok, i_ast = (_inst(ex, 'EDEN') for ex in ('binance', 'gate', 'bybit', 'okx', 'aster'))
        eng = _make_engine((i_bn, i_gt, i_by, i_ok, i_ast))
        # 手动单交易腿本身含 aster（gate vs aster），aster 脱锚也不得把交易腿剔出参考集
        books = [_book('1.0000', '1.0000'), _book('1.0060', '1.0060')]
        refs = {
            'at': NOW - 5.0,
            'mids': {'binance': '1.0000', 'bybit': '1.0030', 'okx': '1.0000', 'gate': '1.0000', 'aster': '1.0060'},
        }
        env = {
            'CROSSEX_OPEN_EXCLUDED_EXCHANGES': 'aster',
            'CROSSEX_EXCLUDED_REF_PRUNE': '1',
            'CROSSEX_OPTW3_WS_PEER_REFRESH': 'off',
            'CROSSEX_OPTW3_PEER_CONSENSUS': 'off',
        }
        with patch.dict(os.environ, env):
            with self.assertRaises(AdmissionError):
                eng._check_outlier(OpeningLimits(), [i_gt, i_ast], books, refs, dec('50'), NOW)

    def test_clean_ws_only_sync_rescues_stale_mainstream_peer_and_rejects_partial_or_rest(self):
        i_bn, i_gt, i_by, i_ok, i_ast = (_inst(ex, 'EDEN') for ex in ('binance', 'gate', 'bybit', 'okx', 'aster'))
        eng = _make_engine((i_bn, i_gt, i_by, i_ok, i_ast))
        books = [_book('1.0000', '1.0000'), _book('1.0152', '1.0152')]
        # 静态 REST：aster 脱锚 -66bp 且 bybit 滞后 +25bp（导致 clean native 也未过）
        refs = {
            'at': NOW - 5.0,
            'mids': {'binance': '1.0000', 'bybit': '1.0025', 'okx': '1.0000', 'gate': '1.0152', 'aster': '0.9934'},
        }
        env = {
            'CROSSEX_OPEN_EXCLUDED_EXCHANGES': 'aster',
            'CROSSEX_EXCLUDED_REF_PRUNE': '1',
            'CROSSEX_OPTW3_WS_PEER_REFRESH': 'live',
            'CROSSEX_OPTW3_PEER_CONSENSUS': 'live',
        }
        # 1) 两个清洁主流旁观所（bybit/okx）全部 WS-only 实时同步且一致 -> 放行
        ws_ctx_ok = {
            'peer_mids': {'bybit': dec('1.0001'), 'okx': dec('1.0000')},
            'ref_at': NOW - 0.05, 'assembled_at': NOW, 'skew_ms': 40.0,
            'leg_ts': (NOW - 0.05, NOW - 0.04),
            'peer_ts': {'bybit': NOW - 0.03, 'okx': NOW - 0.04},
            'peer_sources': {'bybit': 'ws', 'okx': 'ws'},
        }
        with patch.dict(os.environ, env):
            with patch.object(eng, '_optw3_ws_sync_peer_snapshot', return_value=ws_ctx_ok) as m_sync:
                ev = eng._check_outlier(OpeningLimits(), [i_bn, i_gt], books, refs, dec('145'), NOW)
                self.assertFalse(m_sync.call_args.kwargs['allow_rest_cache'])
        self.assertEqual(ev['outlier_exchange'], 'gate')
        self.assertEqual(ev['optw3_rule'], 'excluded_ref_prune_ws_sync')
        self.assertEqual(ev['excluded_ref_pruned'], ['aster'])
        self.assertEqual(eng._ws_optw3_diag['live_rescued:excluded_ref_prune_ws_sync'], 1)

        # 2) 若其中一所为 rest 来源或仅 1 所覆盖 -> 不放行（且不走 A1/B 绕过）
        ws_ctx_rest = dict(ws_ctx_ok, peer_sources={'bybit': 'rest', 'okx': 'ws'})
        with patch.dict(os.environ, env):
            with patch.object(eng, '_optw3_ws_sync_peer_snapshot', return_value=ws_ctx_rest):
                with patch.object(eng, '_optw3_ws_peer_mids', return_value={}):
                    with self.assertRaises(AdmissionError):
                        eng._check_outlier(OpeningLimits(), [i_bn, i_gt], books, refs, dec('145'), NOW)

        # 3) 若全覆盖 WS-only 同步集本身证明主流所双异常（bybit=+30bp）-> 权威拒绝，绝不回退 A1/B！
        ws_ctx_multi = dict(ws_ctx_ok, peer_mids={'bybit': dec('1.0030'), 'okx': dec('1.0000')})
        with patch.dict(os.environ, env):
            with patch.object(eng, '_optw3_ws_sync_peer_snapshot', return_value=ws_ctx_multi):
                with self.assertRaises(AdmissionError):
                    eng._check_outlier(OpeningLimits(), [i_bn, i_gt], books, refs, dec('145'), NOW)

    def test_dex_cex_path_prunes_anomalous_aster_and_preserves_cex_floor(self):
        i_hl = _inst('hyperliquid', 'EDEN', quote='USDC')
        i_bn, i_gt, i_by, i_ok, i_ast = (_inst(ex, 'EDEN') for ex in ('binance', 'gate', 'bybit', 'okx', 'aster'))
        eng = _make_engine((i_hl, i_bn, i_gt, i_by, i_ok, i_ast))
        # buy binance @ 1.0000, sell hyperliquid @ 1.0040 -> hyperliquid 为卖腿正向异常所
        books = [_book('1.0000', '1.0000'), _book('1.0040', '1.0040')]
        fx = trading_fx_band('USDC', [
            {'venue': 'bybit', 'base': 'USDC', 'quote': 'USDT', 'market_type': 'spot',
             'symbol': 'USDCUSDT', 'bid': '1.0000', 'ask': '1.0000', 'at': NOW - 1.0, 'received_at': NOW - 1.0},
            {'venue': 'okx', 'base': 'USDC', 'quote': 'USDT', 'market_type': 'spot',
             'symbol': 'USDC-USDT', 'bid': '1.0000', 'ask': '1.0000', 'at': NOW - 1.0, 'received_at': NOW - 1.0},
        ], NOW)
        refs_5 = {
            'at': NOW - 5.0,
            'mids': {'binance': '1.0000', 'bybit': '1.0000', 'okx': '1.0000', 'gate': '1.0000', 'aster': '0.9930'},
        }
        env = {'CROSSEX_OPEN_EXCLUDED_EXCHANGES': 'aster', 'CROSSEX_EXCLUDED_REF_PRUNE': '1'}
        with patch.dict(os.environ, env):
            ev = eng._check_outlier(OpeningLimits(), [i_bn, i_hl], books, refs_5, dec('30'), NOW, fx_band=fx)
        self.assertEqual(ev['outlier_exchange'], 'hyperliquid')
        self.assertEqual(ev['excluded_ref_pruned'], ['aster'])
        self.assertNotIn('aster', ev['reference_venues'])

        # 仅剩 3 家 CEX（<4）时保守拒绝
        refs_4 = {
            'at': NOW - 5.0,
            'mids': {'binance': '1.0000', 'bybit': '1.0000', 'gate': '1.0000', 'aster': '0.9930'},
        }
        with patch.dict(os.environ, env):
            with self.assertRaises(AdmissionError):
                eng._check_outlier(OpeningLimits(), [i_bn, i_hl], books, refs_4, dec('30'), NOW, fx_band=fx)

        # fx_unavailable 绝不可被去毒吞掉
        with patch.dict(os.environ, env):
            with self.assertRaises(AdmissionError) as ctx_fx:
                eng._check_outlier(OpeningLimits(), [i_bn, i_hl], books, refs_5, dec('30'), NOW, fx_band={})
            self.assertEqual(ctx_fx.exception.reason, 'fx_unavailable')

        # 开关关闭（'0'）时 DEX 原生路径 100% 回归基线：不额外解析排除列表，不注入 _sync_cache 变体绑定
        refs_5_healthy = {
            'at': NOW - 5.0,
            'mids': {'binance': '1.0000', 'bybit': '1.0000', 'okx': '1.0000', 'gate': '1.0000', 'aster': '1.0000'},
        }
        dex_cache_off = {}
        with patch.dict(os.environ, {'CROSSEX_EXCLUDED_REF_PRUNE': '0', 'CROSSEX_OPEN_EXCLUDED_EXCHANGES': 'bad_ex'}):
            ev_off = eng._check_outlier(
                OpeningLimits(), [i_bn, i_hl], books, refs_5_healthy, dec('30'), NOW,
                fx_band=fx, _sync_cache=dex_cache_off,
            )
        self.assertEqual(ev_off['outlier_exchange'], 'hyperliquid')
        self.assertEqual(dex_cache_off, {})

    def test_favorable_funding_stacking_mutex_and_sync_cache_and_release_binding(self):
        i_bn, i_gt, i_by, i_ok, i_ast = (_inst(ex, 'EDEN') for ex in ('binance', 'gate', 'bybit', 'okx', 'aster'))
        eng = _make_engine((i_bn, i_gt, i_by, i_ok, i_ast))
        books = [_book('1.0000', '1.0000'), _book('1.0152', '1.0152')]
        refs_depeg = {
            'at': NOW - 5.0,
            'mids': {'binance': '1.0000', 'bybit': '1.0000', 'okx': '1.0000', 'gate': '1.0152', 'aster': '0.9934'},
        }
        env = {
            'CROSSEX_OPEN_EXCLUDED_EXCHANGES': 'aster',
            'CROSSEX_EXCLUDED_REF_PRUNE': '1',
            'CROSSEX_OPTW3_WS_PEER_REFRESH': 'off',
            'CROSSEX_OPTW3_PEER_CONSENSUS': 'off',
        }
        # 1) allow_optw3_rescue=False（favorable_funding 互斥）严禁叠加去毒
        with patch.dict(os.environ, env):
            with self.assertRaises(AdmissionError):
                eng._check_outlier(OpeningLimits(), [i_bn, i_gt], books, refs_depeg, dec('145'), NOW,
                                   allow_optw3_rescue=False)
        self.assertEqual(eng._ws_optw3_diag['optw3_stacking_blocked:excluded_ref_prune'], 1)

        # 2) _sync_cache：首检 native(full) 通过，二次 raw_excess 复核遇到 aster 脱锚不得切到 pruned！
        cache_full = {}
        refs_ok = {
            'at': NOW - 5.0,
            'mids': {'binance': '1.0000', 'bybit': '1.0000', 'okx': '1.0000', 'gate': '1.0152', 'aster': '1.0000'},
        }
        with patch.dict(os.environ, env):
            ev1 = eng._check_outlier(OpeningLimits(), [i_bn, i_gt], books, refs_ok, dec('145'), NOW,
                                     _sync_cache=cache_full)
            self.assertEqual(cache_full['reference_variant'], 'full')
            with self.assertRaises(AdmissionError):
                eng._check_outlier(OpeningLimits(), [i_bn, i_gt], books, refs_depeg, dec('150'), NOW,
                                   _sync_cache=cache_full)

        # 3) _sync_cache：首检 pruned 通过，二次 raw_excess 复用同一清洁集合，且异常腿不可翻转
        cache_pruned = {}
        with patch.dict(os.environ, env):
            ev_p1 = eng._check_outlier(OpeningLimits(), [i_bn, i_gt], books, refs_depeg, dec('140'), NOW,
                                       _sync_cache=cache_pruned)
            self.assertEqual(cache_pruned['reference_variant'], 'excluded_ref_pruned')
            ev_p2 = eng._check_outlier(OpeningLimits(), [i_bn, i_gt], books, refs_depeg, dec('148'), NOW,
                                       _sync_cache=cache_pruned)
            self.assertEqual(ev_p2['outlier_exchange'], ev_p1['outlier_exchange'])
            # 异常腿反转必须拒单
            books_flip = [_book('0.9850', '0.9850'), _book('1.0000', '1.0000')]
            with self.assertRaises(AdmissionError):
                eng._check_outlier(OpeningLimits(), [i_bn, i_gt], books_flip, refs_depeg, dec('148'), NOW,
                                   _sync_cache=cache_pruned)

        # 4) open→release 绑定：open 走 full native 时，release 不得临时切换为 pruned
        pair_native = {'outlier_at_open': ev1}
        rel_opts_native = eng._outlier_release_opts(pair_native)
        self.assertFalse(rel_opts_native['allow_excluded_ref_prune'])
        with patch.dict(os.environ, env):
            with self.assertRaises(AdmissionError):
                eng._check_outlier(OpeningLimits(), [i_bn, i_gt], books, refs_depeg, dec('145'), NOW,
                                   **rel_opts_native)

        # open 走 pruned(['aster']) 时，release 必须保持同异常腿且不得切换不同 pruned 集合
        pair_pruned = {'outlier_at_open': ev_p1}
        rel_opts_p = eng._outlier_release_opts(pair_pruned)
        self.assertTrue(rel_opts_p['allow_excluded_ref_prune'])
        self.assertEqual(rel_opts_p['bound_excluded_ref_pruned'], ('aster',))
        with self.assertRaises(AdmissionError):
            eng._check_outlier_release_binding(pair_pruned, {'outlier_exchange': 'binance', 'excluded_ref_pruned': ['aster']})
        eng._check_outlier_release_binding(pair_pruned, {'outlier_exchange': 'gate', 'excluded_ref_pruned': ['aster']})

    def test_prepare_w7_preserves_full_peers_for_a2_and_fails_closed_on_invalid(self):
        i_bn, i_gt, i_by, i_ok, i_ast = (_inst(ex, 'EDEN') for ex in ('binance', 'gate', 'bybit', 'okx', 'aster'))
        submitted = []

        class FakePool:
            def submit(self, fn):
                f = Future()
                submitted.append((f, fn))
                return f

        coord = object.__new__(main_mod.Phase3Coordinator)
        coord.engine = SimpleNamespace(clock=lambda: NOW, ws_markets={}, accounts=None)
        coord.ws = None
        coord.hub = SimpleNamespace(notify=lambda *a: None)
        coord._w7_plan = SentinelPlan(
            plan_gen=1,
            instruments_by_key={i.market.key: i for i in (i_bn, i_gt, i_by, i_ok, i_ast)},
            volumes_by_key={}, baseline_states={}, cooldown_keys=frozenset(),
            ws_covered_edges=frozenset(), ws_covered_keys=frozenset(),
            excluded_exchanges=frozenset(('aster',)),
            min_excess_bps=10.0, min_target_net_bps=4.0, min_quote_volume_usd=0.0,
            max_baseline_bps=50.0, max_baseline_mad_bps=50.0, max_open_tick_bps=None,
        )
        coord._w7_plan_mapping_at = NOW
        coord._w7_pool = FakePool()
        coord._w7_pending = {}
        coord._w7_done_stamps = {}
        coord._w7_needs_cold = lambda inst: False
        captured_peers = []
        coord.fast_io = SimpleNamespace(
            prepare=lambda legs, peers, **kw: captured_peers.append([p.market.exchange for p in peers])
        )
        hint = SentinelHint(
            buy_key=i_bn.market.key, sell_key=i_gt.market.key, base='EDEN', side_mode='taker',
            buy_bid=1.0, buy_ask=1.0, sell_bid=1.01, sell_ask=1.01, score_bps=100.0, est_net_bps=90.0,
            exch_ts=NOW, recv_mono=1.0, plan_gen=1, hint_id=1,
        )

        # 5 所币：_prepare_w7 必须完整保留全部旁观 peer（含 aster），严禁破坏 W7 A2 全量同池语义
        with patch.dict(os.environ, {'CROSSEX_OPEN_EXCLUDED_EXCHANGES': 'aster', 'CROSSEX_EXCLUDED_REF_PRUNE': '1'}):
            coord._prepare_w7(hint, 1)
        self.assertEqual(len(submitted), 1)
        _, fn = submitted.pop()
        fn()
        self.assertEqual(sorted(captured_peers.pop()), ['aster', 'bybit', 'okx'])

        # 回归：W7 A2 下若 bybit 滞后过期但 okx+aster 均在线且 aster 健康（okx 实时偏离 +25bp 证明双所异常），
        # 完整保留 aster 后 A2 保持 >=2 个 live peer 权威拒绝，绝不退化成 too_few_live_peers 误走兜底！
        eng = _make_engine((i_bn, i_gt, i_by, i_ok, i_ast))
        eng._w7_peer_current = lambda bundle, ex, now, max_age: True
        books = [_book('1.0000', '1.0000'), _book('1.0152', '1.0152')]
        refs_rest = {
            'at': NOW - 5.0,
            'mids': {'binance': '1.0000', 'bybit': '1.0025', 'okx': '1.0025', 'gate': '1.0152', 'aster': '1.0000'},
        }
        mono_now = time.monotonic()
        w7_bundle = SimpleNamespace(
            peer_instruments={'okx': i_ok, 'aster': i_ast},
            peer_monos={'okx': mono_now, 'aster': mono_now},
            peer_books={
                'okx': _book('1.0024', '1.0026', at=NOW - 0.05),
                'aster': _book('0.9999', '1.0001', at=NOW - 0.05),
            },
            peer_sources={'okx': 'ws', 'aster': 'ws'},
            assembled_at=NOW,
            is_expired=lambda now_m: False,
        )
        env_w7 = {
            'CROSSEX_OPEN_EXCLUDED_EXCHANGES': 'aster',
            'CROSSEX_EXCLUDED_REF_PRUNE': '1',
            'CROSSEX_OPTW3_WS_PEER_REFRESH': 'live',
            'CROSSEX_OPTW3_PEER_CONSENSUS': 'live',
            'CROSSEX_OPTW3_MISSING_LEG_REF': 'live',
        }
        with patch.dict(os.environ, env_w7):
            with self.assertRaises(AdmissionError) as ctx_w7:
                eng._check_outlier(
                    OpeningLimits(), [i_bn, i_gt], books, refs_rest, dec('145'), NOW,
                    sentinel_bundle=w7_bundle,
                )
            self.assertEqual(ctx_w7.exception.reason, 'not_single_venue_outlier')
        self.assertEqual(eng._ws_optw3_diag.get('ws_sync_rejected:too_few_live_peers', 0), 0)

        # 非法开关：fail-closed 不提交
        with patch.dict(os.environ, {'CROSSEX_OPEN_EXCLUDED_EXCHANGES': 'aster', 'CROSSEX_EXCLUDED_REF_PRUNE': 'bad'}):
            coord._prepare_w7(hint, 1)
        self.assertEqual(len(submitted), 0)

    def test_maker_release_real_integration_enforces_open_release_binding(self):
        i_bn, i_gt, i_by, i_ok, i_ast = (_inst(ex, 'EDEN') for ex in ('binance', 'gate', 'bybit', 'okx', 'aster'))
        eng = _make_engine((i_bn, i_gt, i_by, i_ok, i_ast))
        eng.config = {}
        eng.shutdown_requested = False
        eng.risk = 'RUN'
        eng.opening_limits = OpeningLimits()
        eng.limits = SimpleNamespace(leg=dec('200'))
        eng._maker_stopped = lambda pair: False
        eng._check_instrument_cooldowns = lambda insts, **kw: None
        eng._require_pair_baseline = lambda base, insts, **kw: SimpleNamespace(
            status='flat', median_bps=dec('0'), mad_bps=dec('1'),
        )
        eng._optw3_cex_crypto_eligible = lambda insts: True
        eng._trading_fx_band = lambda insts, now: None
        eng._top_pricing = lambda insts, bks, st, vals, lim, now, **kw: (dec('0'), dec('0'), dec('0'))
        eng.fees_for = lambda insts, now: (dec('0.0005'), dec('0.0005'))
        eng.maker_fees_for = lambda insts, now: {i_bn.market.key: dec('0.0002')}
        eng._release_funding = lambda pair, insts, lim, **kw: pair['funding']
        eng._w7_peer_options = lambda pair: {}
        eng.opening_limits.flat = lambda st: None

        # buy binance @ 1.0000 (maker_leg=0), sell gate @ 1.0152 (hedge_leg=1) -> raw_excess ≈ 152bp > excess(140bp)
        books = [_book('1.0000', '1.0000'), _book('1.0152', '1.0152')]
        eng._ws_pair_books = lambda pair, insts, lim, **kw: books
        refs_depeg = {
            'at': NOW - 5.0,
            'mids': {'binance': '1.0000', 'bybit': '1.0000', 'okx': '1.0000', 'gate': '1.0152', 'aster': '0.9934'},
        }
        eng.reference_snapshot = lambda insts: refs_depeg

        lim_vals = {
            'max_book_skew_ms': str(eng.opening_limits.book_skew_ms),
            'max_book_age_seconds': str(eng.opening_limits.book_age_seconds),
            'max_funding_diff_bps_h': str(eng.opening_limits.funding_diff_bps_h),
            'max_funding_rate_8h': str(eng.opening_limits.funding_rate_8h),
            'max_baseline_bps': str(eng.opening_limits.baseline_bps),
            'max_baseline_mad_bps': str(eng.opening_limits.baseline_mad_bps),
            'max_normal_deviation_bps': str(eng.opening_limits.normal_deviation_bps),
            'max_reference_age_seconds': str(eng.opening_limits.reference_age_seconds),
            'min_outlier_share': str(eng.opening_limits.outlier_share),
            'min_venues': str(eng.opening_limits.min_venues),
        }

        def _make_pair(open_ev):
            return {
                'id': 'p-rel-1',
                'base': 'EDEN',
                'baseline_at_open': '0',
                'config_at_open': {'values': dict(lim_vals)},
                'funding': [
                    {'rate': '0', 'next': NOW + 14400, 'at': NOW - 5.0},
                    {'rate': '0', 'next': NOW + 14400, 'at': NOW - 5.0},
                ],
                'fill': {'taker_fees': (dec('0.0005'), dec('0.0005'))},
                'maker_reservation': {
                    'maker_leg': 0, 'hedge_leg': 1,
                    'maker_price': '1.0000', 'maker_fee_rate': '0.0002',
                    'hedge_fee_rate': '0.0005', 'hedge_limit_price': '1.0150',
                },
                'outlier_at_open': open_ev,
            }

        order = {'role': 'maker_open', 'leg': 0, 'quantity': '10', 'price': '1.0000'}
        env = {
            'CROSSEX_OPEN_EXCLUDED_EXCHANGES': 'aster',
            'CROSSEX_EXCLUDED_REF_PRUNE': '1',
            'CROSSEX_OPTW3_WS_PEER_REFRESH': 'off',
            'CROSSEX_OPTW3_PEER_CONSENSUS': 'off',
        }

        with patch.dict(os.environ, env), patch('tools.crossex_exec.maker.release_edge', return_value=dec('140')):
            # 1) open 走 full native -> 真实 _maker_release 入口遇 aster 脱锚必须拒单，严禁静默切锚到 pruned！
            pair_full = _make_pair({'outlier_exchange': 'gate', 'reference_venues': ['aster', 'binance', 'bybit', 'gate', 'okx']})
            with self.assertRaises(AdmissionError) as ctx_full:
                eng._maker_release(pair_full, order, [i_bn, i_gt], books)
            self.assertEqual(ctx_full.exception.reason, 'not_single_venue_outlier')

            # 2) open 走 pruned(['aster'], outlier='gate') -> 真实 _maker_release 经 excess + raw_excess 双检通过并写回 outlier_at_release
            pair_pruned = _make_pair({
                'outlier_exchange': 'gate',
                'optw3_rule': 'excluded_ref_prune',
                'excluded_ref_pruned': ['aster'],
                'reference_venues': ['binance', 'bybit', 'gate', 'okx'],
            })
            eng._maker_release(pair_pruned, order, [i_bn, i_gt], books)
            self.assertEqual(pair_pruned['outlier_at_release']['outlier_exchange'], 'gate')
            self.assertEqual(pair_pruned['outlier_at_release']['excluded_ref_pruned'], ['aster'])

            # 3) open 走 pruned(['aster'], outlier='binance') -> 放行时刻异常腿翻为 gate，经真实绑定检查必须拒单！
            pair_flip = _make_pair({
                'outlier_exchange': 'binance',
                'optw3_rule': 'excluded_ref_prune',
                'excluded_ref_pruned': ['aster'],
                'reference_venues': ['binance', 'bybit', 'gate', 'okx'],
            })
            with self.assertRaises(AdmissionError) as ctx_flip:
                eng._maker_release(pair_flip, order, [i_bn, i_gt], books)
            self.assertEqual(ctx_flip.exception.reason, 'not_single_venue_outlier')


if __name__ == '__main__':
    unittest.main()
