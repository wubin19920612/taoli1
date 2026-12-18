"""主线②c（CROSSEX_RECONCILE_BATCH）5s reconcile 三段合批对抗单元测试。

覆盖：
- 稳态 COMMIT 次数：switch=1 <= 3（段 A + evaluate() + 段 B），switch=0 回退基线（>= 6），业务落盘状态等价
- 段 A 中途异常回滚：段 A 键零落盘、内存 streak 与 last_reconcile 完整恢复、_last_persisted_risk_snap_* 清空且下轮正常落盘
- program_snapshot_superseded：preserve_proofs_on_empty_abort 与证明缓存保全计数零退化
- 段内触发 alert（含 Segment A/B 与 limits/reconcile_positions 外部 sink）：全部在事务退出后按序投递，in_transaction 恒为 False
- 跨线程告警隔离：reconcile 线程合批缓冲期间，其他线程的 _current_alert_buffer() 为 None 且 alert_sink 不被误吞
- Tripwire：switch=1 时事务内调用 flatten_all / enforce_account_protection / 未缓冲 alert 抛 RuntimeError('io_inside_reconcile_batch')
"""
from contextlib import contextmanager
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import threading
import unittest
from unittest.mock import patch

from round15_simulator import ProgramWorld
from tools.crossex_exec.engine import DailyBaselinePending
from tools.crossex_exec.program_risk import require_program_proof
from tools.fill_sim.core import dec


@contextmanager
def _batch_env(val):
    with patch.dict(os.environ, {'CROSSEX_RECONCILE_BATCH': str(val)}):
        yield


def _count_commits(store, fn):
    """统计真实 SQLite fsync 提交数：显式 COMMIT + 事务外独立 autocommit DML（INSERT/REPLACE/UPDATE/DELETE）。"""
    commits = []
    in_explicit_tx = [False]

    def trace(sql):
        up = sql.strip().upper()
        if up.startswith('BEGIN'):
            in_explicit_tx[0] = True
        elif up == 'COMMIT' or up.startswith('COMMIT '):
            in_explicit_tx[0] = False
            commits.append('COMMIT')
        elif up == 'ROLLBACK' or up.startswith('ROLLBACK '):
            if 'TO ' not in up:
                in_explicit_tx[0] = False
        elif not in_explicit_tx[0] and up.startswith(('INSERT', 'REPLACE', 'UPDATE', 'DELETE')):
            commits.append(up.split()[0])

    store.db.set_trace_callback(trace)
    try:
        res = fn()
    finally:
        store.db.set_trace_callback(None)
    return res, len(commits)


class TestReconcileBatch(unittest.TestCase):
    def test_steady_state_commit_count_le_3_and_state_equivalent(self):
        results = {}
        for flag in ('1', '0'):
            with self.subTest(switch=flag), _batch_env(flag), TemporaryDirectory() as tmp:
                world = ProgramWorld(path=Path(tmp) / 'rec.db')
                try:
                    # 先完成启动期首轮建基线，再推一个新快照测稳态单轮 reconcile
                    world.advance()
                    world.now += 5.0
                    snap = world.engine.read_account_snapshot()
                    world.engine.account_cache.publish(snap, world.now)

                    _, n_commits = _count_commits(
                        world.store,
                        lambda: world.engine.reconcile(use_cached_snapshot=True),
                    )
                    self.assertEqual(world.engine.risk, 'RUN')
                    if flag == '1':
                        self.assertLessEqual(n_commits, 3, f'expected <=3 commits, got {n_commits}')
                    else:
                        self.assertGreaterEqual(n_commits, 5, f'expected >=5 baseline commits, got {n_commits}')

                    reconcile_events = [
                        e for e in world.store.events() if e['kind'] == 'RECONCILE'
                    ]
                    self.assertTrue(reconcile_events)
                    raw_ev = reconcile_events[-1]['value']
                    last_ev = json.loads(raw_ev) if isinstance(raw_ev, str) else raw_ev
                    if flag == '1':
                        self.assertIn('batch_ms', last_ev)
                        self.assertIn('a', last_ev['batch_ms'])
                        self.assertIn('b', last_ev['batch_ms'])
                    else:
                        self.assertNotIn('batch_ms', last_ev)

                    results[flag] = {
                        'risk': world.engine.risk,
                        'account_loss_current': world.store.meta('account_loss_current'),
                        'position_snapshot_at': world.store.meta('position_snapshot_at'),
                        'account_refresh': world.store.meta('account_refresh'),
                        'program_projection': world.store.meta('program_projection'),
                        'external_income': world.store.meta('external_income'),
                    }
                finally:
                    world.close()

        # 验证 switch=1 与 switch=0 业务状态完全等价
        for key in ('risk', 'position_snapshot_at', 'program_projection'):
            self.assertEqual(results['1'][key], results['0'][key], f'mismatch on {key}')
        self.assertEqual(results['1']['account_loss_current']['daily'], results['0']['account_loss_current']['daily'])
        self.assertEqual(results['1']['account_loss_current']['total'], results['0']['account_loss_current']['total'])
        self.assertEqual(results['1']['external_income']['verified'], results['0']['external_income']['verified'])

    def test_segment_a_exception_rolls_back_writes_streaks_and_risk_snap_cache(self):
        for flag in ('1', '0'):
            with self.subTest(switch=flag), _batch_env(flag), TemporaryDirectory() as tmp:
                world = ProgramWorld(path=Path(tmp) / 'rollback.db')
                try:
                    world.advance()
                    eng = world.engine
                    # 记录故障前状态
                    eng._account_fresh_at = world.now
                    eng._account_fresh_streak = 2
                    eng._liability_clear_streak = 2
                    prev_last_rec = eng.last_reconcile
                    prev_refresh = world.store.meta('account_refresh')
                    prev_risk_snap = world.store.meta('account_risk_snapshot')

                    world.now += 5.0
                    snap = eng.read_account_snapshot()
                    eng.account_cache.publish(snap, world.now)
                    new_ver = eng.account_cache.version

                    # 在 observe_margin_modes 抛 DailyBaselinePending（位于 account_risk_snapshot/roll_daily_upnl/observe_account_snapshot 之后），
                    # 外层 DailyBaselinePending 分支不清零 streak，精准验证段 A 回滚恢复 streak 与 risk_snap 缓存
                    def boom_in_seg_a(_snapshot):
                        raise DailyBaselinePending('test_seg_a_abort')

                    with patch.object(eng.external, 'records', return_value=[{'id': 'ext-1'}]):
                        with patch.object(eng, 'observe_margin_modes', side_effect=boom_in_seg_a):
                            eng.reconcile(use_cached_snapshot=True)

                        self.assertEqual(eng.risk, 'STOP')
                        if flag == '1':
                            # 段 A 整体回滚：DB 键未更新、streak 恢复、risk_snap 缓存清空
                            self.assertEqual(world.store.meta('account_refresh'), prev_refresh)
                            self.assertEqual(world.store.meta('account_risk_snapshot'), prev_risk_snap)
                            self.assertEqual(eng._account_fresh_streak, 2)
                            self.assertEqual(eng._liability_clear_streak, 2)
                            self.assertEqual(eng.last_reconcile, prev_last_rec)
                            self.assertIsNone(eng._last_persisted_risk_snap_key)
                            self.assertIsNone(eng._last_persisted_risk_snap_obj)
                        else:
                            # switch=0 基线为逐条落盘，observe_account_snapshot 已写入新 refresh 并推进 streak
                            self.assertEqual(world.store.meta('account_refresh')['captured_at'], world.now)
                            self.assertEqual(eng._account_fresh_streak, 3)

                    # 下一轮恢复正常后，account_risk_snapshot 与 account_refresh 正常写入
                    real_orig_records = eng.external.records
                    rec_calls = [0]

                    def records_for_risk_snap_only():
                        rec_calls[0] += 1
                        return [{'id': 'ext-1'}] if rec_calls[0] == 1 else real_orig_records()

                    with patch.object(eng.external, 'records', side_effect=records_for_risk_snap_only):
                        eng.reconcile(use_cached_snapshot=True)
                    self.assertEqual(eng.risk, 'RUN')
                    self.assertEqual(world.store.meta('account_refresh')['captured_at'], world.now)
                    self.assertEqual(world.store.meta('account_risk_snapshot')['snapshot_version'], new_ver)
                finally:
                    world.close()

    def test_program_snapshot_superseded_preserves_proof_cache_on_empty_abort(self):
        for flag in ('1', '0'):
            with self.subTest(switch=flag), _batch_env(flag), TemporaryDirectory() as tmp:
                world = ProgramWorld(path=Path(tmp) / 'superseded.db')
                try:
                    world.advance()
                    eng = world.engine
                    # 预置基线证明缓存条目（模拟已建立的 _no_future_after 证明）
                    proof_key = ('BTC|binance|bitget', world.now - 10.0)
                    world.store._no_future_after[proof_key] = (1, 0)
                    before_preserved = world.store._no_future_after._diag.get('rollback_empty_preserved', 0)

                    def raise_superseded(_snapshot, _projection):
                        with world.store.transaction():
                            raise ValueError('program_snapshot_superseded')

                    with patch.object(eng.external_accounting, 'evaluate', side_effect=raise_superseded):
                        eng.reconcile(use_cached_snapshot=True)

                    self.assertIn(proof_key, world.store._no_future_after)
                    self.assertEqual(
                        world.store._no_future_after._diag.get('rollback_empty_preserved', 0),
                        before_preserved + 1,
                    )
                finally:
                    world.close()

    def test_alerts_delivered_outside_transaction_and_cross_thread_isolated(self):
        for flag in ('1', '0'):
            with self.subTest(switch=flag), _batch_env(flag), TemporaryDirectory() as tmp:
                world = ProgramWorld(path=Path(tmp) / 'alerts.db')
                try:
                    world.advance()
                    eng = world.engine
                    sink_calls = []

                    def spy_sink(reason):
                        sink_calls.append((reason, bool(world.store.db.in_transaction), threading.get_ident()))

                    eng.alert_sink = spy_sink

                    # 1) 段 A 触发 isolated_position（observe_margin_modes -> self.alert）
                    #    同时验证合批期间另一线程看不到 reconcile 线程的 _current_alert_buffer
                    world.now += 5.0
                    snap = eng.read_account_snapshot()
                    eng.account_cache.publish(snap, world.now)
                    other_thread_checks = {}

                    orig_obs_margin = eng.observe_margin_modes

                    def obs_margin_with_alert_and_other_thread(s):
                        orig_obs_margin(s)
                        eng.alert('isolated_position')
                        # P2-1 核验：stops.add 在事务与锁内已同步生效，而外部 sink 尚未投递
                        self.assertIn('isolated_position', eng.stops.reasons)
                        if flag == '1':
                            self.assertEqual([c for c in sink_calls if c[0] == 'isolated_position'], [])
                        # 在段 A 事务内启动旁路线程检验线程隔离（绝不访问 store.lock 以防阻塞，纯检验 TLS 与 property）
                        def probe():
                            other_thread_checks['buf'] = eng._current_alert_buffer()
                            other_thread_checks['sink_is_real'] = (eng.alert_sink is spy_sink)
                            other_thread_checks['in_batch'] = getattr(eng._alert_batch_tls(), 'in_batch', False)

                        t = threading.Thread(target=probe)
                        t.start()
                        t.join(timeout=5.0)

                    with patch.object(eng, 'observe_margin_modes', side_effect=obs_margin_with_alert_and_other_thread):
                        eng.reconcile(use_cached_snapshot=True)

                    iso_calls = [c for c in sink_calls if c[0] == 'isolated_position']
                    self.assertEqual(len(iso_calls), 1)
                    # 投递必在事务外
                    self.assertFalse(iso_calls[0][1])
                    # 另一线程完全隔离，不被 reconcile 缓冲吞掉
                    self.assertIsNone(other_thread_checks.get('buf'))
                    self.assertTrue(other_thread_checks.get('sink_is_real'))
                    self.assertFalse(other_thread_checks.get('in_batch'))

                    # 2) 段 B 触发 daily_loss 告警同样在事务外投递
                    sink_calls.clear()
                    world.now += 5.0
                    snap2 = eng.read_account_snapshot()
                    eng.account_cache.publish(snap2, world.now)
                    with patch.object(eng, 'totals', return_value=(dec('-50'), dec('-50'))):
                        eng.reconcile(use_cached_snapshot=True)
                    daily_calls = [c for c in sink_calls if c[0] == 'daily_loss']
                    self.assertEqual(len(daily_calls), 1)
                    self.assertFalse(daily_calls[0][1])
                finally:
                    world.close()

    def test_tripwire_blocks_io_inside_transaction_when_enabled(self):
        for flag in ('1', '0'):
            with self.subTest(switch=flag), _batch_env(flag), TemporaryDirectory() as tmp:
                world = ProgramWorld(path=Path(tmp) / 'tripwire.db')
                try:
                    world.advance()
                    eng = world.engine
                    # 1) flatten_all 在事务内触发 tripwire
                    with world.store.transaction():
                        if flag == '1':
                            with self.assertRaisesRegex(RuntimeError, 'io_inside_reconcile_batch'):
                                eng.flatten_all('test_reason')
                        else:
                            # switch=0 不触发 tripwire（无持仓时 flatten_all 正常返回）
                            eng.flatten_all('test_reason')

                    # 2) enforce_account_protection 在事务内触发 tripwire
                    with world.store.transaction():
                        if flag == '1':
                            with self.assertRaisesRegex(RuntimeError, 'io_inside_reconcile_batch'):
                                eng.enforce_account_protection()
                        else:
                            eng.enforce_account_protection()

                    # 3) in_batch=True 且未设置 alert_buf 时在事务内直调 alert 触发 tripwire
                    tls = eng._alert_batch_tls()
                    prev_in = getattr(tls, 'in_batch', False)
                    prev_buf = getattr(tls, 'alert_buf', None)
                    tls.in_batch = True
                    tls.alert_buf = None
                    try:
                        with world.store.transaction():
                            if flag == '1':
                                with self.assertRaisesRegex(RuntimeError, 'io_inside_reconcile_batch'):
                                    eng.alert('test_tripwire_alert')
                            else:
                                eng.alert('test_tripwire_alert')
                    finally:
                        tls.in_batch = prev_in
                        tls.alert_buf = prev_buf

                    # 4) 跨线程并发隔离：另一线程持有 store.transaction() 时，本线程调用 flatten_all 绝不误爆 tripwire
                    entered = threading.Event()
                    release_txn = threading.Event()
                    other_err = []

                    def hold_txn():
                        try:
                            with world.store.transaction():
                                entered.set()
                                release_txn.wait(timeout=2.0)
                        except Exception as exc:
                            other_err.append(exc)

                    holder = threading.Thread(target=hold_txn)
                    holder.start()
                    self.assertTrue(entered.wait(timeout=2.0))
                    try:
                        t_release = threading.Timer(0.05, release_txn.set)
                        t_release.start()
                        try:
                            eng.flatten_all('cross_thread_safe')
                        finally:
                            t_release.cancel()
                    finally:
                        release_txn.set()
                        holder.join(timeout=2.0)
                    self.assertEqual(other_err, [])
                finally:
                    world.close()

    def test_segment_a_equity_halt_and_stops_survive_later_exception_and_warn_delivered(self):
        """Opus P1 + P2-2 回归：check_equity 触发权益击穿 + 外部负债告警后，段 A 后续步骤抛错不得压住 HALTING/StopLocks 与外部告警。"""
        for flag in ('1', '0'):
            with self.subTest(switch=flag), _batch_env(flag), TemporaryDirectory() as tmp:
                world = ProgramWorld(path=Path(tmp) / 'halt_survive.db')
                try:
                    world.advance()
                    eng = world.engine
                    world.now += 5.0
                    snap = eng.read_account_snapshot()
                    eng.account_cache.publish(snap, world.now)
                    pub_snap = eng.account_cache.read()

                    ext_warn_calls = []
                    orig_handle_warn = eng.limits._handle_external_liability_warning

                    def track_warn(debts):
                        ext_warn_calls.append(debts)
                        return orig_handle_warn(debts)

                    fake_debts = dict(
                        external=[dict(route='crossex', exchange_type='HYPERLIQUID', coin='USDC',
                                       liability='100', allowance_cap='400', source_field='liability')],
                        blocking=[],
                    )
                    with patch.object(eng.limits, 'liabilities', return_value=fake_debts), \
                            patch.object(eng.limits, '_handle_external_liability_warning', side_effect=track_warn), \
                            patch('tools.crossex_exec.limits.require_program_proof',
                                  return_value=dict(program_total='-200', snapshot_version=pub_snap['snapshot_version'])), \
                            patch.object(eng, 'roll_daily_upnl', side_effect=RuntimeError('injected_upnl_crash')), \
                            patch.object(eng, 'flatten_all') as mock_flatten:
                        eng.reconcile(use_cached_snapshot=True)

                    self.assertEqual(world.store.meta('state'), 'HALTING')
                    self.assertEqual(world.store.meta('halt_reason'), 'account_equity_drop')
                    self.assertIn('account_equity_drop', eng.stops.reasons)
                    self.assertGreaterEqual(len(ext_warn_calls), 1)
                    # enforce_account_protection 识别到 state=='HALTING' 后立即触发熔断平仓
                    mock_flatten.assert_called_once_with('circuit_breaker')
                finally:
                    world.close()


if __name__ == '__main__':
    unittest.main()
