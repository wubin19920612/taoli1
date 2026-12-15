"""CrossEx 平仓后同整点异步补记 FUNDING_FEE 对账与归属全覆盖回归测试（含 R1 全部 P0/P1 反例）。"""
import tempfile
import unittest
from pathlib import Path

from tools.fill_sim.core import dec
from tools.crossex_exec.funding import (
    certify_daily,
    crossex_post_close_funding_bindings,
    daily_continuity,
    funding_continuity,
)
from tools.crossex_exec.program_funding import OWNERSHIP_KEY, allocate_funding
from round15_simulator import ProgramWorld
from test_exec import setUpModule, tearDownModule


class _FakeStore:
    def __init__(self, *, orders=(), meta=None):
        self._orders = list(orders)
        self._meta = dict(meta or {})

    def iter_orders(self, exclude_states=()):
        for row in self._orders:
            if row.get('state') not in exclude_states:
                yield row

    def meta(self, key, default=None):
        return self._meta.get(key, default)


def _crossex_closed_pos(pos_id, symbol, side, created_ms, closed_ms, funding_fee='0', **extra):
    row = {
        'position_id': pos_id,
        'symbol': symbol,
        'closed_type': 'COMPLETE_CLOSED',
        'position_side': side,
        'create_time': str(created_ms),
        'update_time': str(closed_ms),
        'funding_fee': funding_fee,
    }
    row.update(extra)
    return row


def _crossex_book_row(row_id, business_id, symbol, change, create_time_ms, coin='USDT', **extra):
    row = {
        'id': row_id,
        'business_id': business_id,
        'coin': coin,
        'statement_type': 'FUNDING_FEE',
        'symbol': symbol,
        'exchange_type': 'CROSSEX',
        'change': change,
        'create_time': str(create_time_ms),
    }
    row.update(extra)
    return row


class CrossExPostCloseFundingTests(unittest.TestCase):
    def _base_fixture(self):
        # 复现 2026-12-14 16:00 UTC 东京 AIA_USDT 真实场景
        anchor_at = 1794555468.567
        from_ms = int(anchor_at * 1000)
        created_b = 1797264991554
        closed_b = 1797265496792
        created_g = 1797264990843
        closed_g = 1797265496767
        cp_at = 1797265750.61822
        fee_g_ms = 1797265750763
        fee_b_ms = 1797265765677
        to_ms = 1797293245000

        anchor = certify_daily(
            dict(
                captured_at=anchor_at,
                revision=0,
                equity_revision=1,
                funding_positions={},
                history_index=dict(crossex_book={}, bitget_book={}),
            ),
            'initial_flat',
            1,
        )
        cp_positions = {
            'crossex|BINANCE_FUTURE_AIA_USDT|long|20258187534014720': dict(
                position_key='crossex|BINANCE_FUTURE_AIA_USDT|long',
                contract='crossex|BINANCE_FUTURE_AIA_USDT|USDT',
                created_ms=created_b,
                closed_ms=closed_b,
                value='0',
                settled_ms=None,
            ),
            'crossex|GATE_FUTURE_AIA_USDT|short|20258187097796096': dict(
                position_key='crossex|GATE_FUTURE_AIA_USDT|short',
                contract='crossex|GATE_FUTURE_AIA_USDT|USDT',
                created_ms=created_g,
                closed_ms=closed_g,
                value='0',
                settled_ms=None,
            ),
        }
        checkpoint = certify_daily(
            dict(
                captured_at=cp_at,
                revision=0,
                equity_revision=1,
                funding_positions=cp_positions,
                history_index=dict(crossex_book={}, bitget_book={}),
            ),
            'daily_continuity',
            1,
        )
        snapshot = dict(
            captured_at=to_ms / 1000,
            raw_positions=dict(crossex=[], bitget=[]),
            activity=dict(
                complete=True,
                from_ms=from_ms,
                to_ms=to_ms,
                crossex_position_history=[
                    _crossex_closed_pos('20258187534014720', 'BINANCE_FUTURE_AIA_USDT', 'LONG', created_b, closed_b),
                    _crossex_closed_pos('20258187097796096', 'GATE_FUTURE_AIA_USDT', 'SHORT', created_g, closed_g),
                ],
                bitget_position_history=[],
                crossex_book=[
                    _crossex_book_row(
                        '2243792271288832',
                        '20258187534014720_1797264000',
                        'BINANCE_FUTURE_AIA_USDT',
                        '0.00238424',
                        fee_b_ms,
                    ),
                    _crossex_book_row(
                        '2243792208679168',
                        '20258187097796096_1797264000',
                        'GATE_FUTURE_AIA_USDT',
                        '0.00076386',
                        fee_g_ms,
                    ),
                ],
                bitget_book=[],
            ),
        )
        store = _FakeStore(meta=dict(equity_baseline_revision=1, funding_checkpoint=checkpoint))
        return store, anchor, checkpoint, snapshot

    def test_tokyo_aia_post_close_funding_reconciles_and_advances_checkpoint(self):
        store, anchor, _, snapshot = self._base_fixture()
        after = funding_continuity(store, anchor, snapshot)
        self.assertEqual(after['crossex|BINANCE_FUTURE_AIA_USDT|long|20258187534014720']['value'], '0')
        self.assertEqual(after['crossex|GATE_FUTURE_AIA_USDT|short|20258187097796096']['value'], '0')

        bindings = crossex_post_close_funding_bindings(anchor, snapshot)
        self.assertEqual(bindings['2243792271288832'], (1797264991554, 1797265496792))
        self.assertEqual(bindings['2243792208679168'], (1797264990843, 1797265496767))

        next_cp = daily_continuity(store, anchor, snapshot)
        next_cp['history_index'] = dict(
            crossex_book={
                '2243792271288832': {'at': 1797265765677},
                '2243792208679168': {'at': 1797265750763},
            },
            bitget_book={},
        )
        next_cp = certify_daily(next_cp, 'daily_continuity', 1)

        store2 = _FakeStore(meta=dict(equity_baseline_revision=1, funding_checkpoint=next_cp))
        snapshot2 = dict(snapshot, captured_at=snapshot['captured_at'] + 10)
        snapshot2['activity'] = dict(snapshot['activity'], to_ms=snapshot['activity']['to_ms'] + 10_000)
        funding_continuity(store2, anchor, snapshot2)
        daily_continuity(store2, anchor, snapshot2)

    def test_p0_1_post_close_negative_funding_not_swallowed_by_flat_period_triggers_daily_loss(self):
        """P0-1 回归：平仓并确认空仓后延迟入账的 -21 USDT 必须记入程序亏损并触发 daily_loss 停开。"""
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        w = ProgramWorld(path=Path(tmp.name) / 'p0_1.db')
        self.addCleanup(w.close)
        # 相对 ProgramWorld 初始时钟推进至当前小时安全中段，确保建仓/平仓/补记同 UTC 小时
        rem = int(w.now) % 3600
        if rem > 2400:
            w.advance(3600 - rem + 60)
        else:
            w.advance()
        w.open()
        w.advance(60)
        w.engine.close_pair(w.store.pairs(active=True)[0], 'ordinary_close')
        # 连续空仓采样，把入账时间夹在 flat_period 内部
        w.advance(10)
        self.assertTrue(all(v.quantity == 0 for v in w.venues))
        venue = w.venues[0]
        closed_pos = venue.history[-1]
        self.assertEqual(dec(closed_pos['funding']), dec(0))
        w.advance(120)
        at_ms = int(w.now * 1000)
        settle_sec = (at_ms // 3600000) * 3600
        venue.book.append(
            dict(
                id=f'post-close-{venue.serial}',
                business_id=f"{closed_pos['id']}_{settle_sec}",
                coin='USDT',
                statement_type='FUNDING_FEE',
                symbol=w.instruments[0].symbol,
                exchange_type='CROSSEX',
                change='-21',
                create_time=str(at_ms),
            )
        )
        # 再次空仓采样，确保 at_ms 严格位于 first_flat_ms < at_ms < last_flat_ms 内部
        w.advance(120)
        income = w.store.meta('external_income')
        self.assertTrue(income['verified'], income)
        daily, total = w.engine.totals()
        self.assertLessEqual(daily, dec('-21'))
        self.assertLessEqual(total, dec('-21'))
        self.assertIn('daily_loss', w.store.meta('stop_locks'))
        self.assertFalse(w.engine.can_open())

    def test_p0_1_allocate_funding_excludes_external_position_strictly_inside_flat_interior(self):
        ownership = dict(
            contracts={
                'crossex|BINANCE_FUTURE_AIA_USDT': dict(
                    intervals=[],
                    flat_periods=[
                        dict(from_ms=1000, first_flat_ms=2000, last_flat_ms=9000, to_ms=None),
                    ],
                )
            }
        )
        row = dict(symbol='BINANCE_FUTURE_AIA_USDT')
        # 程序全空仓内部（first_flat_ms < created <= closed < last_flat_ms）的外部交易支出不归咎程序
        self.assertEqual(
            allocate_funding(ownership, 'crossex', row, 8500, dec('-21'), position_window=(3000, 4000)),
            (dec(0), True),
        )
        # 与非空仓区间重叠的程序交易：负支出必全额计入，正收益保守归零
        self.assertEqual(
            allocate_funding(ownership, 'crossex', row, 8500, dec('-21'), position_window=(1500, 2500)),
            (dec('-21'), True),
        )
        self.assertEqual(
            allocate_funding(ownership, 'crossex', row, 8500, dec('5'), position_window=(1500, 2500)),
            (dec(0), True),
        )

    def test_p1_1_contract_netting_cannot_mask_missing_ledger_or_stray_or_multi_post_close(self):
        # 场景 A：A 仓合法补记 +1，B 仓计数器 -1 缺流水，另有一条无法归属的 -1 异常流水（合约净额凑 0）
        store, anchor, _, snapshot = self._base_fixture()
        snapshot['activity']['crossex_book'][0]['change'] = '1'
        snapshot['activity']['crossex_position_history'].append(
            _crossex_closed_pos('posB', 'BINANCE_FUTURE_AIA_USDT', 'SHORT', 1797264100000, 1797264200000, funding_fee='-1')
        )
        snapshot['activity']['crossex_book'].append(
            _crossex_book_row('stray-1', 'unknown_1797264000', 'BINANCE_FUTURE_AIA_USDT', '-1', 1797264300000)
        )
        with self.assertRaisesRegex(ValueError, 'funding_counter_ledger_mismatch'):
            funding_continuity(store, anchor, snapshot)

        # 场景 B：将异常流水替换为第三仓 C 的两笔 -0.5 平仓后流水
        store, anchor, _, snapshot = self._base_fixture()
        snapshot['activity']['crossex_book'][0]['change'] = '1'
        snapshot['activity']['crossex_position_history'].extend([
            _crossex_closed_pos('posB', 'BINANCE_FUTURE_AIA_USDT', 'SHORT', 1797264100000, 1797264200000, funding_fee='-1'),
            _crossex_closed_pos('posC', 'BINANCE_FUTURE_AIA_USDT', 'LONG', 1797264300000, 1797264400000, funding_fee='0'),
        ])
        snapshot['activity']['crossex_book'].extend([
            _crossex_book_row('c-1', 'posC_1797264000', 'BINANCE_FUTURE_AIA_USDT', '-0.5', 1797264500000),
            _crossex_book_row('c-2', 'posC_1797264000', 'BINANCE_FUTURE_AIA_USDT', '-0.5', 1797264600000),
        ])
        with self.assertRaisesRegex(ValueError, 'funding_counter_ledger_mismatch'):
            funding_continuity(store, anchor, snapshot)

    def test_p1_2_and_p1_3_rejects_duplicate_business_id_and_nonzero_inlife_missing_ledger(self):
        # P1-2：持仓期与平仓后出现相同 business_id（不同 row id）必须拒绝
        store, anchor, _, snapshot = self._base_fixture()
        pos_b = snapshot['activity']['crossex_position_history'][0]
        pos_b['funding_fee'] = '4'
        snapshot['activity']['crossex_book'][0]['change'] = '4'
        snapshot['activity']['crossex_book'].append(
            _crossex_book_row(
                'dup-inlife-1',
                '20258187534014720_1797264000',
                'BINANCE_FUTURE_AIA_USDT',
                '4',
                1797265200000,
            )
        )
        with self.assertRaisesRegex(ValueError, 'funding_counter_ledger_mismatch'):
            funding_continuity(store, anchor, snapshot)

        # P1-3：+4, -4(漏返), +4(平仓后已写入计数器=4) 绝不允许二次补偿成 +8
        store, anchor, _, snapshot = self._base_fixture()
        pos_b = snapshot['activity']['crossex_position_history'][0]
        pos_b['create_time'] = str(1797255000000)
        pos_b['funding_fee'] = '4'
        snapshot['activity']['crossex_book'][0]['change'] = '4'
        snapshot['activity']['crossex_book'].append(
            _crossex_book_row(
                'inlife-first',
                '20258187534014720_1797256800',
                'BINANCE_FUTURE_AIA_USDT',
                '4',
                1797256900000,
            )
        )
        with self.assertRaisesRegex(ValueError, 'funding_counter_ledger_mismatch'):
            funding_continuity(store, anchor, snapshot)

    def test_p1_4_external_midnight_rolling_window_preserves_archived_zero_position_proof(self):
        # 00:01 建仓，00:05 平仓，00:07 午夜滚窗建立新 anchor，00:15 补记 -2，
        # 次日 from_ms 收缩至前日 00:07（> created_ms 00:01）仍能连续验证并推进 anchor。
        day1_0000 = 1797206400000  # 2026-12-14 00:00:00 UTC
        created_ms = day1_0000 + 60_000
        closed_ms = day1_0000 + 300_000
        anchor_ms = day1_0000 + 420_000
        fee_ms = day1_0000 + 900_000
        day2_0005 = day1_0000 + 86400_000 + 300_000

        pos_key = 'crossex|BINANCE_FUTURE_AIA_USDT|long|pos_mid_1'
        archived = {
            pos_key: dict(
                position_key='crossex|BINANCE_FUTURE_AIA_USDT|long',
                contract='crossex|BINANCE_FUTURE_AIA_USDT|USDT',
                created_ms=created_ms,
                closed_ms=closed_ms,
                value='0',
                settled_ms=None,
            )
        }
        anchor = certify_daily(
            dict(
                captured_at=anchor_ms / 1000,
                revision=1,
                equity_revision=1,
                funding_positions=archived,
                history_index=dict(crossex_book={}, bitget_book={}),
            ),
            'daily_continuity',
            1,
        )
        # 次日窗口 from_ms=anchor_ms > closed_ms，history 不再返回 pos_mid_1，由 before 恢复进 after
        snapshot_day2 = dict(
            captured_at=day2_0005 / 1000,
            raw_positions=dict(crossex=[], bitget=[]),
            activity=dict(
                complete=True,
                from_ms=anchor_ms,
                to_ms=day2_0005,
                crossex_position_history=[],
                bitget_position_history=[],
                crossex_book=[
                    _crossex_book_row(
                        'mid-fee-1',
                        f'pos_mid_1_{day1_0000 // 1000}',
                        'BINANCE_FUTURE_AIA_USDT',
                        '-2',
                        fee_ms,
                    )
                ],
                bitget_book=[],
            ),
        )
        store = _FakeStore(meta=dict(equity_baseline_revision=1, funding_checkpoint=anchor))
        funding_continuity(store, anchor, snapshot_day2)
        cp2 = daily_continuity(store, anchor, snapshot_day2)
        cp2['history_index'] = dict(crossex_book={'mid-fee-1': {'at': fee_ms}}, bitget_book={})
        cp2 = certify_daily(cp2, 'daily_continuity', 1)

        # 第 3 次刷新：anchor/checkpoint 已推进并收录 mid-fee-1，不再重复匹配
        store3 = _FakeStore(meta=dict(equity_baseline_revision=1, funding_checkpoint=cp2))
        funding_continuity(store3, cp2, snapshot_day2)
        daily_continuity(store3, cp2, snapshot_day2)

    def test_p1_5_rejects_hyperliquid_dex_tag_mismatch(self):
        store, anchor, _, snapshot = self._base_fixture()
        created_ms = 1797264991554
        closed_ms = 1797265496792
        fee_ms = 1797265765677
        snapshot['activity']['crossex_position_history'] = [
            _crossex_closed_pos(
                'hl_pos_1',
                'HYPERLIQUID_FUTURE_XYZ_USDC',
                'LONG',
                created_ms,
                closed_ms,
                funding_fee='0',
                tag='xyz',
            )
        ]
        snapshot['activity']['crossex_book'] = [
            _crossex_book_row(
                'hl-fee-1',
                'hl_pos_1_1797264000',
                'HYPERLIQUID_FUTURE_XYZ_USDC',
                '9',
                fee_ms,
                coin='USDC',
                exchange_type='HYPERLIQUID',
                tag='',
            )
        ]
        with self.assertRaisesRegex(ValueError, 'funding_counter_ledger_mismatch'):
            funding_continuity(store, anchor, snapshot)

    def test_rejects_cross_hour_unmatched_late_checkpoint_and_duplicate_id(self):
        # 跨小时拒绝
        store, anchor, _, snapshot = self._base_fixture()
        snapshot['activity']['crossex_book'][0]['create_time'] = str(1797267660000)
        with self.assertRaisesRegex(ValueError, 'funding_counter_ledger_mismatch'):
            funding_continuity(store, anchor, snapshot)

        # 建仓跨小时拒绝（仅允许单 UTC 小时全生命周期）
        store, anchor, _, snapshot = self._base_fixture()
        snapshot['activity']['crossex_position_history'][0]['create_time'] = str(1797263999000)
        with self.assertRaisesRegex(ValueError, 'funding_counter_ledger_mismatch'):
            funding_continuity(store, anchor, snapshot)

        # checkpoint 前迟到流水拒绝
        store, anchor, cp, snapshot = self._base_fixture()
        snapshot['activity']['crossex_book'][1]['create_time'] = str(int(cp['captured_at'] * 1000) - 10)
        with self.assertRaisesRegex(ValueError, 'funding_counter_ledger_mismatch'):
            daily_continuity(store, anchor, snapshot)

        # 重复行 ID 拒绝
        store, anchor, _, snapshot = self._base_fixture()
        snapshot['activity']['crossex_book'].append(dict(snapshot['activity']['crossex_book'][0]))
        with self.assertRaisesRegex(ValueError, 'funding_counter_ledger_mismatch'):
            funding_continuity(store, anchor, snapshot)

    def test_r2_p0_01_rejects_netting_fallback_on_conflicted_contract_and_hyperliquid_net_zero(self):
        # 1. 合法 -21 延迟流水 + 未归属 +21 流水（合约净额凑 0）必须直接抛错，严禁回退净额认证
        store, anchor, _, snapshot = self._base_fixture()
        snapshot['activity']['crossex_book'][0]['change'] = '-21'
        snapshot['activity']['crossex_book'].append(
            _crossex_book_row('stray-plus21', 'unknown_1797264000', 'BINANCE_FUTURE_AIA_USDT', '21', 1797265770000)
        )
        with self.assertRaisesRegex(ValueError, 'funding_counter_ledger_mismatch'):
            funding_continuity(store, anchor, snapshot)

        # 2. 合法 -21 延迟流水 + 同 business_id 不同 row_id 的 +21（净额凑 0）必须直接抛错
        store, anchor, _, snapshot = self._base_fixture()
        snapshot['activity']['crossex_book'][0]['change'] = '-21'
        snapshot['activity']['crossex_book'].append(
            _crossex_book_row(
                'dup-bid-plus21',
                '20258187534014720_1797264000',
                'BINANCE_FUTURE_AIA_USDT',
                '21',
                1797265770000,
            )
        )
        with self.assertRaisesRegex(ValueError, 'funding_counter_ledger_mismatch'):
            funding_continuity(store, anchor, snapshot)

        # 3. 合法 -21 延迟流水 + 他仓计数器 -21 缺失流水（净额相等 -21 == -21）必须直接抛错
        store, anchor, _, snapshot = self._base_fixture()
        snapshot['activity']['crossex_book'][0]['change'] = '-21'
        snapshot['activity']['crossex_position_history'].append(
            _crossex_closed_pos('other_missing', 'BINANCE_FUTURE_AIA_USDT', 'SHORT', 1797264100000, 1797264200000, funding_fee='-21')
        )
        with self.assertRaisesRegex(ValueError, 'funding_counter_ledger_mismatch'):
            funding_continuity(store, anchor, snapshot)

        # 4. Hyperliquid tag='xyz' vs tag='' 且 +9/-9 净零必须直接抛错
        store, anchor, _, snapshot = self._base_fixture()
        created_ms = 1797264991554
        closed_ms = 1797265496792
        snapshot['activity']['crossex_position_history'] = [
            _crossex_closed_pos('hl_pos_1', 'HYPERLIQUID_FUTURE_XYZ_USDC', 'LONG', created_ms, closed_ms, funding_fee='0', tag='xyz')
        ]
        snapshot['activity']['crossex_book'] = [
            _crossex_book_row('hl-1', 'hl_pos_1_1797264000', 'HYPERLIQUID_FUTURE_XYZ_USDC', '9', 1797265765677, coin='USDC', exchange_type='HYPERLIQUID', tag=''),
            _crossex_book_row('hl-2', 'hl_pos_1_1797264000', 'HYPERLIQUID_FUTURE_XYZ_USDC', '-9', 1797265770000, coin='USDC', exchange_type='HYPERLIQUID', tag=''),
        ]
        with self.assertRaisesRegex(ValueError, 'funding_counter_ledger_mismatch'):
            funding_continuity(store, anchor, snapshot)

    def test_r2_p0_02_external_short_positive_post_close_funding_cannot_offset_program_loss(self):
        # 即使无混仓/空仓重叠采样，延迟补记正收益也必须保守归零，绝不抵消程序 -21 USDT 亏损
        ownership = dict(contracts={'crossex|BINANCE_FUTURE_AIA_USDT': dict(intervals=[], flat_periods=[])})
        row = dict(symbol='BINANCE_FUTURE_AIA_USDT')
        self.assertEqual(allocate_funding(ownership, 'crossex', row, 5000, dec('21'), position_window=(1000, 2000)), (dec(0), True))
        self.assertEqual(allocate_funding(ownership, 'crossex', row, 5000, dec('-21'), position_window=(1000, 2000)), (dec('-21'), True))

    def test_r2_p1_01_rejects_duplicate_business_id_across_midnight_rollover(self):
        day1_0000 = 1797206400000
        created_ms = day1_0000 + 60_000
        closed_ms = day1_0000 + 300_000
        anchor_ms = day1_0000 + 420_000
        fee2_ms = day1_0000 + 900_000
        day2_0005 = day1_0000 + 86400_000 + 300_000
        pos_key = 'crossex|BINANCE_FUTURE_AIA_USDT|long|pos_mid_dup'
        archived = {
            pos_key: dict(
                position_key='crossex|BINANCE_FUTURE_AIA_USDT|long',
                contract='crossex|BINANCE_FUTURE_AIA_USDT|USDT',
                created_ms=created_ms,
                closed_ms=closed_ms,
                value='0',
                settled_ms=None,
            )
        }
        # D1 00:07 滚窗时已将 00:06 的首笔 r1 记录在 post_close_funding_keys 中
        anchor = certify_daily(
            dict(
                captured_at=anchor_ms / 1000,
                revision=1,
                equity_revision=1,
                funding_positions=archived,
                history_index=dict(crossex_book={'r1': {'at': day1_0000 + 360_000}}, bitget_book={}),
                post_close_funding_keys={f'pos_mid_dup_{day1_0000 // 1000}': 'r1'},
            ),
            'daily_continuity',
            1,
        )
        # D1 00:15 再次出现同 business_id 但不同 row_id='r2'，次日滚窗必须拒绝！
        snapshot_day2 = dict(
            captured_at=day2_0005 / 1000,
            raw_positions=dict(crossex=[], bitget=[]),
            activity=dict(
                complete=True,
                from_ms=anchor_ms,
                to_ms=day2_0005,
                crossex_position_history=[],
                bitget_position_history=[],
                crossex_book=[
                    _crossex_book_row(
                        'r2',
                        f'pos_mid_dup_{day1_0000 // 1000}',
                        'BINANCE_FUTURE_AIA_USDT',
                        '-2',
                        fee2_ms,
                    )
                ],
                bitget_book=[],
            ),
        )
        store = _FakeStore(meta=dict(equity_baseline_revision=1, funding_checkpoint=anchor))
        with self.assertRaisesRegex(ValueError, 'funding_counter_ledger_mismatch'):
            funding_continuity(store, anchor, snapshot_day2)

    def test_r2_p1_02_cross_contract_duplicate_business_id_is_order_independent(self):
        # BINANCE 延迟流水与 GATE 持仓期流水复用同一 business_id，无论先后顺序都必须拒绝
        for reverse_order in (False, True):
            with self.subTest(reverse_order=reverse_order):
                store, anchor, _, snapshot = self._base_fixture()
                snapshot['activity']['crossex_position_history'][1]['funding_fee'] = '0.5'
                gate_dup = _crossex_book_row(
                    'gate-dup-bid',
                    '20258187534014720_1797264000',
                    'GATE_FUTURE_AIA_USDT',
                    '0.5',
                    1797265200000,
                )
                rows = [snapshot['activity']['crossex_book'][0], gate_dup]
                if reverse_order:
                    rows.reverse()
                snapshot['activity']['crossex_book'] = rows
                with self.assertRaisesRegex(ValueError, 'funding_counter_ledger_mismatch'):
                    funding_continuity(store, anchor, snapshot)

    def test_r2_p1_03_rejects_other_position_prior_hour_settlement_on_reconciled_contract(self):
        store, anchor, _, snapshot = self._base_fixture()
        # 同合约他仓在 16:10~16:12 建平仓，却挂了一个建仓前一小时 15:00 的结算批次
        snapshot['activity']['crossex_position_history'].append(
            _crossex_closed_pos('other_prior_hr', 'BINANCE_FUTURE_AIA_USDT', 'SHORT', 1797264600000, 1797264720000, funding_fee='3')
        )
        snapshot['activity']['crossex_book'].append(
            _crossex_book_row(
                'other-prior-fee',
                'other_prior_hr_1797260400',  # 15:00 UTC < created_ms 16:10 UTC
                'BINANCE_FUTURE_AIA_USDT',
                '3',
                1797264650000,
            )
        )
        with self.assertRaisesRegex(ValueError, 'funding_counter_ledger_mismatch'):
            funding_continuity(store, anchor, snapshot)

    def test_r3_p0_01_rejects_non_hour_settle_and_ambiguous_position_id_net_zero(self):
        # 1. 已平仓位延迟 -21 使用非整点结算秒 1797264001 + 未归属 +21（净零）必须拒绝
        store, anchor, _, snapshot = self._base_fixture()
        snapshot['activity']['crossex_book'][0]['business_id'] = '20258187534014720_1797264001'
        snapshot['activity']['crossex_book'][0]['change'] = '-21'
        snapshot['activity']['crossex_book'].append(
            _crossex_book_row('stray-21', 'other_1797264000', 'BINANCE_FUTURE_AIA_USDT', '21', 1797265770000)
        )
        with self.assertRaisesRegex(ValueError, 'funding_counter_ledger_mismatch'):
            funding_continuity(store, anchor, snapshot)

        # 2. 两反向已平仓位共享同一 position_id，延迟 -21 + 未归属 +21（净零）必须拒绝
        store, anchor, _, snapshot = self._base_fixture()
        snapshot['activity']['crossex_position_history'].append(
            _crossex_closed_pos(
                '20258187534014720', 'BINANCE_FUTURE_AIA_USDT', 'SHORT', 1797264991554, 1797265496792, funding_fee='0'
            )
        )
        snapshot['activity']['crossex_book'][0]['change'] = '-21'
        snapshot['activity']['crossex_book'].append(
            _crossex_book_row('stray-21-b', 'other_1797264000', 'BINANCE_FUTURE_AIA_USDT', '21', 1797265770000)
        )
        with self.assertRaisesRegex(ValueError, 'funding_counter_ledger_mismatch'):
            funding_continuity(store, anchor, snapshot)

    def test_r3_p0_02_legacy_program_flat_cannot_override_subsequent_mixed_interval(self):
        # 缺失 flat_periods 且首段以 program_flat 结束于 1000、后续混仓 [1500, None]，[2000, 3000] 支出 -21 必计入
        ownership = dict(
            contracts={
                'crossex|BINANCE_FUTURE_AIA_USDT': dict(
                    last_ms=5000,
                    intervals=[
                        dict(from_ms=0, first_mixed_ms=100, observed_ms=900, to_ms=1000, closed_by='program_flat'),
                        dict(from_ms=1500, first_mixed_ms=1600, observed_ms=4000, to_ms=None),
                    ],
                )
            }
        )
        row = dict(symbol='BINANCE_FUTURE_AIA_USDT')
        self.assertEqual(
            allocate_funding(ownership, 'crossex', row, 4500, dec('-21'), position_window=(2000, 3000)),
            (dec('-21'), True),
        )

    def test_r3_p1_01_prior_map_rejects_duplicate_even_after_position_rolls_out_of_anchor(self):
        # 连续滚窗后原仓位已不在 anchor.funding_positions，仍用历史 post_close_funding_keys 拒绝 r2 净零重放
        day1_0000 = 1797206400000
        day3_0005 = day1_0000 + 2 * 86400_000 + 300_000
        anchor = certify_daily(
            dict(
                captured_at=day3_0005 / 1000 - 10,
                revision=1,
                equity_revision=1,
                funding_positions={},  # 原仓位已彻底退出窗口
                history_index=dict(crossex_book={}, bitget_book={}),
                post_close_funding_keys={f'pos_gone_{day1_0000 // 1000}': 'r1'},
            ),
            'daily_continuity',
            1,
        )
        snapshot = dict(
            captured_at=day3_0005 / 1000,
            raw_positions=dict(crossex=[], bitget=[]),
            activity=dict(
                complete=True,
                from_ms=day3_0005 - 60_000,
                to_ms=day3_0005,
                crossex_position_history=[],
                bitget_position_history=[],
                crossex_book=[
                    _crossex_book_row('r2', f'pos_gone_{day1_0000 // 1000}', 'BINANCE_FUTURE_AIA_USDT', '-2', day3_0005 - 5000),
                    _crossex_book_row('stray-off', 'stray_1797206400', 'BINANCE_FUTURE_AIA_USDT', '2', day3_0005 - 4000),
                ],
                bitget_book=[],
            ),
        )
        store = _FakeStore(meta=dict(equity_baseline_revision=1, funding_checkpoint=anchor))
        with self.assertRaisesRegex(ValueError, 'funding_counter_ledger_mismatch'):
            funding_continuity(store, anchor, snapshot)

    def test_r3_p1_02_duplicate_row_id_across_inlife_and_post_close_is_order_independent(self):
        for reverse_order in (False, True):
            with self.subTest(reverse_order=reverse_order):
                store, anchor, _, snapshot = self._base_fixture()
                snapshot['activity']['crossex_position_history'][1]['funding_fee'] = '0.5'
                inlife_same_id = _crossex_book_row(
                    '2243792271288832',  # 与 BINANCE 延迟行相同 row_id
                    '20258187097796096_1797264000',
                    'GATE_FUTURE_AIA_USDT',
                    '0.5',
                    1797265200000,
                )
                rows = [inlife_same_id, snapshot['activity']['crossex_book'][0]]
                if reverse_order:
                    rows.reverse()
                snapshot['activity']['crossex_book'] = rows
                with self.assertRaisesRegex(ValueError, 'funding_counter_ledger_mismatch'):
                    funding_continuity(store, anchor, snapshot)

    def test_r3_p1_03_external_accounting_initial_flat_anchor_no_unbound_checkpoint(self):
        from tools.crossex_exec.external import ExternalRegistry
        from tools.crossex_exec.external_accounting import ExternalAccounting
        from tools.crossex_exec.storage import Store

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        store = Store(Path(tmp.name) / 'init_ext.db')
        self.addCleanup(store.close)
        now = 1797264900.0
        snap = dict(
            captured_at=now,
            accounting_at=now,
            snapshot_version=1,
            equity='100',
            positions={},
            raw_positions=dict(crossex=[], bitget=[]),
            raw_accounts=dict(
                crossex=dict(assets=[dict(exchange_type='CROSSEX', coin='USDT', balance='100')]),
                bitget=dict(assets=[]),
            ),
            external_fx={},
            activity=dict(
                complete=True,
                from_ms=int(now // 86400 * 86400 * 1000),
                to_ms=int(now * 1000),
                crossex_book=[],
                bitget_book=[],
                crossex_trades=[],
                crossex_position_history=[],
                bitget_position_history=[],
            ),
        )
        store.set_meta('account_snapshot_version', 1)
        store.set_meta('equity_baseline_revision', 1)
        proj = dict(
            positions={},
            upnl='0',
            upnl_by_position={},
            external_upnl='0',
            external_positions={},
            external_upnl_by_position={},
        )
        ea = ExternalAccounting(store, ExternalRegistry(store), clock=lambda: now)
        res = ea.evaluate(snap, proj)
        self.assertTrue(res['verified'], res)

    def test_r4_p1_01_straddling_anchor_post_close_survives_next_day_rollover(self):
        # D1 00:01 建仓 -> 00:03 持仓中建锚（或 00:05 平仓同刻建锚）-> 00:05 平仓 -> 00:15 延迟 -2 -> D2 00:05 滚窗复核
        day1_0000 = 1797206400000
        created_ms = day1_0000 + 60_000
        closed_ms = day1_0000 + 300_000
        fee_ms = day1_0000 + 900_000
        day2_0005 = day1_0000 + 86400_000 + 300_000
        pos_key = 'crossex|BINANCE_FUTURE_AIA_USDT|long|pos_straddle_1'

        for label, anchor_ms, anchor_closed in (
            ('anchor_while_open', day1_0000 + 180_000, None),
            ('anchor_at_exact_close', closed_ms, closed_ms),
        ):
            with self.subTest(label=label):
                before_pos = {
                    pos_key: dict(
                        position_key='crossex|BINANCE_FUTURE_AIA_USDT|long',
                        contract='crossex|BINANCE_FUTURE_AIA_USDT|USDT',
                        created_ms=created_ms,
                        closed_ms=anchor_closed,
                        value='0',
                        settled_ms=None,
                    )
                }
                anchor = certify_daily(
                    dict(
                        captured_at=anchor_ms / 1000,
                        revision=1,
                        equity_revision=1,
                        funding_positions=before_pos,
                        history_index=dict(crossex_book={}, bitget_book={}),
                    ),
                    'daily_continuity',
                    1,
                )
                snap_day2 = dict(
                    captured_at=day2_0005 / 1000,
                    raw_positions=dict(crossex=[], bitget=[]),
                    activity=dict(
                        complete=True,
                        from_ms=anchor_ms,
                        to_ms=day2_0005,
                        crossex_position_history=[
                            _crossex_closed_pos(
                                'pos_straddle_1',
                                'BINANCE_FUTURE_AIA_USDT',
                                'LONG',
                                created_ms,
                                closed_ms,
                                funding_fee='0',
                            )
                        ],
                        bitget_position_history=[],
                        crossex_book=[
                            _crossex_book_row(
                                'straddle-fee-1',
                                f'pos_straddle_1_{day1_0000 // 1000}',
                                'BINANCE_FUTURE_AIA_USDT',
                                '-2',
                                fee_ms,
                            )
                        ],
                        bitget_book=[],
                    ),
                )
                store = _FakeStore(meta=dict(equity_baseline_revision=1, funding_checkpoint=anchor))
                funding_continuity(store, anchor, snap_day2)
                cp = daily_continuity(store, anchor, snap_day2)
                self.assertEqual(
                    cp.get('post_close_funding_keys'),
                    {f'pos_straddle_1_{day1_0000 // 1000}': 'straddle-fee-1'},
                )


if __name__ == '__main__':
    unittest.main()
