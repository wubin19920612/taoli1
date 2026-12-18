"""主线③ (replay_eval.py + CROSSEX_SHADOW_REPLAY_DIAG, D8) G1–G6 门禁与零 live 判决影响单测。"""
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from round15_simulator import ProgramWorld
from tools.crossex_exec._parse import shadow_replay_diag_enabled
from tools.crossex_exec.replay_eval import (
    block_bootstrap_mean_lb,
    deduplicate_clusters_60s,
    evaluate_replay_gates,
    main as replay_main,
    wilson_lower_bound,
)


def _synth_passing_dataset(mode='ioc', n=320, n_bases=30, span_hours=80.0, t0=1700000000.0):
    bases = [f'COIN{i}' for i in range(n_bases)]
    pairs = ['binance|bitget', 'okx|gate', 'bybit|okx', 'binance|bybit']
    records = []
    step = (span_hours * 3600.0) / max(1, n - 1)
    for i in range(n):
        ts = t0 + i * step
        base = bases[i % n_bases]
        vp = pairs[i % len(pairs)]
        # 70% 胜率（各币种均摊，避免整除相位导致单币全亏），平均净期望约 +6.5 bps，单笔最差 -4 bps
        win = ((i // n_bases + i) % 10) < 7
        net_bps = 11.0 if win else -4.0
        rec = {
            'ts': ts,
            'base': base,
            'venue_pair': vp,
            'previously_rejected': True,
            'newly_admitted': True,
            'net_bps': net_bps,
            'notional_usd': 15.0,
        }
        if mode == 'ioc':
            rec['adverse_break_5s'] = (i % 20 == 0)  # 5% <= 12%
            rec['single_leg_failure'] = False
        else:
            rec['markout_500ms_bps'] = -1.0  # >= -3.0
            rec['emergency_hedge'] = (i % 100 == 0)  # 1% <= 2.5%
            rec['single_leg_stuck_gt3s'] = False
        records.append(rec)
    return records


class TestMainline3ReplayEvalAndShadowDiag(unittest.TestCase):
    def test_shadow_flag_default_off_and_zero_verdict_impact(self):
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop('CROSSEX_SHADOW_REPLAY_DIAG', None)
            self.assertFalse(shadow_replay_diag_enabled())
        with TemporaryDirectory() as tmp:
            world = ProgramWorld(path=Path(tmp) / 'm3.db')
            try:
                eng = world.engine
                with patch.dict(os.environ, {'CROSSEX_SHADOW_REPLAY_DIAG': '0'}):
                    eng._record_shadow_replay_diag('outlier_near_miss', 'BTC', {'bps': 11.0})
                    snap0 = eng.shadow_replay_diag_snapshot()
                    self.assertFalse(snap0['enabled'])
                    self.assertEqual(snap0['counts'], {})
                with patch.dict(os.environ, {'CROSSEX_SHADOW_REPLAY_DIAG': '1'}):
                    eng._record_shadow_replay_diag('outlier_near_miss', 'BTC', {'bps': 11.0})
                    snap1 = eng.shadow_replay_diag_snapshot()
                    self.assertTrue(snap1['enabled'])
                    self.assertEqual(snap1['counts']['outlier_near_miss'], 1)
                    self.assertEqual(len(snap1['samples']), 1)
            finally:
                world.close()

    def test_delta_only_and_60s_cluster_dedup(self):
        """仅考核原拒新放 Δ，且 60s 滑动窗口内同币多次重试（即使跨分钟边界）去重为 1 个独立簇。"""
        rows = [
            {'ts': 1000.0, 'base': 'BTC', 'previously_rejected': False, 'newly_admitted': True, 'net_bps': 50.0,
             'adverse_break_5s': False, 'single_leg_failure': False},
            {'ts': 1019.0, 'base': 'BTC', 'previously_rejected': True, 'newly_admitted': True, 'net_bps': 8.0,
             'adverse_break_5s': False, 'single_leg_failure': False},
            {'ts': 1021.0, 'base': 'BTC', 'previously_rejected': True, 'newly_admitted': True, 'net_bps': 9.0,
             'adverse_break_5s': False, 'single_leg_failure': False},  # 跨 1020 分钟边界仅差 2s，滑动 60s 归同簇
            {'ts': 1085.0, 'base': 'BTC', 'previously_rejected': True, 'newly_admitted': True, 'net_bps': 7.0,
             'adverse_break_5s': False, 'single_leg_failure': False},  # 距 1019 满 66s -> 新簇
        ]
        rep = evaluate_replay_gates(rows, mode='ioc', bootstrap_iters=200)
        self.assertEqual(rep['delta_records'], 3)
        self.assertEqual(rep['delta_clusters'], 2)

    def test_ioc_and_maker_pass_all_g1_to_g6_and_deterministic_bootstrap(self):
        for mode, n, nb in (('ioc', 320, 30), ('maker', 180, 18)):
            ds = _synth_passing_dataset(mode=mode, n=n, n_bases=nb, span_hours=80.0)
            rep1 = evaluate_replay_gates(
                ds, mode=mode, order_usd_max=15.0, bootstrap_iters=2000, bootstrap_seed=42,
                sensitivity_variants={'minus1': ds, 'plus1': ds},
            )
            rep2 = evaluate_replay_gates(
                ds, mode=mode, order_usd_max=15.0, bootstrap_iters=2000, bootstrap_seed=42,
                sensitivity_variants={'minus1': ds, 'plus1': ds},
            )
            self.assertTrue(rep1['passed'], f'mode={mode} vetoed={rep1["vetoed_by"]} gates={rep1["gates"]}')
            self.assertEqual(rep1, rep2)  # 确定性种子结果严格一致
            self.assertGreater(wilson_lower_bound(224, 320), 0.50)

    def test_individual_veto_gates_g1_through_g6(self):
        base_ds = _synth_passing_dataset(mode='ioc', n=320, n_bases=30, span_hours=80.0)

        # G1 否决：时长不足 72h
        short_ds = _synth_passing_dataset(mode='ioc', n=320, n_bases=30, span_hours=48.0)
        r_g1 = evaluate_replay_gates(short_ds, mode='ioc', bootstrap_iters=500)
        self.assertFalse(r_g1['passed'])
        self.assertIn('G1', r_g1['vetoed_by'])

        # G1 否决：单币占比 > 15%
        conc_ds = [dict(r, base='BTC' if i < 60 else r['base']) for i, r in enumerate(base_ds)]
        r_g1b = evaluate_replay_gates(conc_ds, mode='ioc', bootstrap_iters=500)
        self.assertIn('G1', r_g1b['vetoed_by'])

        # G2/G3 否决：胜率与期望偏低
        low_ds = [dict(r, net_bps=2.0 if i % 2 == 0 else -1.5) for i, r in enumerate(base_ds)]
        r_g23 = evaluate_replay_gates(low_ds, mode='ioc', bootstrap_iters=500)
        self.assertIn('G2', r_g23['vetoed_by'])
        self.assertIn('G3', r_g23['vetoed_by'])

        # G4 否决：哪怕 1 笔单腿失败立即一票否决
        sl_ds = [dict(r) for r in base_ds]
        sl_ds[10]['single_leg_failure'] = True
        r_g4 = evaluate_replay_gates(sl_ds, mode='ioc', bootstrap_iters=500)
        self.assertIn('G4', r_g4['vetoed_by'])

        # G5 否决：P99 尾部跌破 -35 bps
        tail_ds = [dict(r) for r in base_ds]
        for k in range(5):
            tail_ds[k]['net_bps'] = -45.0
        r_g5 = evaluate_replay_gates(tail_ds, mode='ioc', bootstrap_iters=500)
        self.assertIn('G5', r_g5['vetoed_by'])

        # G6 否决：后 30% OOS 崩盘 或 某币分桶净期望 < -1 bps
        bad_bucket = [dict(r, net_bps=-5.0 if r['base'] == 'COIN0' else r['net_bps']) for r in base_ds]
        r_g6 = evaluate_replay_gates(bad_bucket, mode='ioc', bootstrap_iters=500)
        self.assertIn('G6', r_g6['vetoed_by'])

        # Maker G4 否决：单腿滞留 >3s 或 markout < -3 bps
        mk_ds = _synth_passing_dataset(mode='maker', n=180, n_bases=18, span_hours=80.0)
        mk_ds[5]['single_leg_stuck_gt3s'] = True
        r_mk = evaluate_replay_gates(mk_ds, mode='maker', bootstrap_iters=500)
        self.assertIn('G4', r_mk['vetoed_by'])

    def test_redteam_g4_g5_full_raw_and_g6_fail_closed_sensitivity_and_missing_fields(self):
        """红队回归：同簇被去重样本的单腿失败/大亏必触发 G4/G5 否决；缺失 sensitivity_variants 或 G4 布尔字段必 fail-closed。"""
        base_ds = _synth_passing_dataset(mode='ioc', n=320, n_bases=30, span_hours=80.0)
        sens = {'minus1': base_ds, 'plus1': base_ds}

        # 1) 未提供 sensitivity_variants -> G6 必须 fail-closed 否决
        r_no_sens = evaluate_replay_gates(base_ds, mode='ioc', bootstrap_iters=500, sensitivity_variants=None)
        self.assertFalse(r_no_sens['passed'])
        self.assertIn('G6', r_no_sens['vetoed_by'])
        self.assertFalse(r_no_sens['gates']['G6']['sensitivity_passed'])

        # 2) 同簇 60s 内第二条被去重样本发生单腿失败 -> G4 必须抓到并否决（不能被去重藏匿）
        dup_sl = list(base_ds)
        first = dict(base_ds[10])
        dup_sl.append(dict(first, ts=first['ts'] + 5.0, single_leg_failure=True))
        r_dup_sl = evaluate_replay_gates(dup_sl, mode='ioc', bootstrap_iters=500, sensitivity_variants=sens)
        self.assertIn('G4', r_dup_sl['vetoed_by'])
        self.assertEqual(r_dup_sl['gates']['G4']['single_leg_failures'], 1)

        # 3) 同簇 60s 内多条被去重样本产生巨额亏损 -> G5 MaxDD/P99 必须否决
        dup_loss = list(base_ds)
        for k in range(6):
            dup_loss.append(dict(first, ts=first['ts'] + 1.0 + k, net_bps=-2500.0))
        r_dup_dd = evaluate_replay_gates(dup_loss, mode='ioc', order_usd_max=15.0, bootstrap_iters=500, sensitivity_variants=sens)
        self.assertIn('G5', r_dup_dd['vetoed_by'])

        # 4) 缺失 G4 关键布尔字段 -> fail-closed
        missing_f = [dict(r) for r in base_ds]
        missing_f[0].pop('single_leg_failure', None)
        r_miss = evaluate_replay_gates(missing_f, mode='ioc', bootstrap_iters=500, sensitivity_variants=sens)
        self.assertIn('G4', r_miss['vetoed_by'])

    def test_cli_readonly_jsonl(self):
        ds = _synth_passing_dataset(mode='ioc', n=320, n_bases=30, span_hours=80.0)
        with TemporaryDirectory() as tmp:
            p = Path(tmp) / 'delta.jsonl'
            p.write_text('\n'.join(json.dumps(r) for r in ds), encoding='utf-8')
            # 不传 --sensitivity-variants 时 CLI 必须 fail-closed 返回 2
            rc_fail = replay_main(['--input', str(p), '--mode', 'ioc', '--order-usd-max', '15', '--bootstrap-iters', '500'])
            self.assertEqual(rc_fail, 2)
            # 传入合法 --sensitivity-variants 时返回 0
            vp = Path(tmp) / 'sens.json'
            vp.write_text(json.dumps({'minus1': ds, 'plus1': ds}), encoding='utf-8')
            rc_ok = replay_main([
                '--input', str(p), '--mode', 'ioc', '--order-usd-max', '15',
                '--bootstrap-iters', '1000', '--sensitivity-variants', str(vp),
            ])
            self.assertEqual(rc_ok, 0)


if __name__ == '__main__':
    unittest.main()
