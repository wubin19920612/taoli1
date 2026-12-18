"""S12 (CROSSEX_WS_FIFTH_LEG + CROSSEX_WS_5TH_CEX_MAX_EXTRA, D7) Stage B 补第 5 腿单测。"""
import os
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from tools.crossex_exec._parse import ws_fifth_cex_max_extra, ws_fifth_leg_enabled
from tools.crossex_exec.ws_residency import MAX_CEX_LEGS, MAX_SLOTS, ResidencyPlanner


CEX5 = ('binance', 'okx', 'bybit', 'gate', 'bitget')


def _mk_inst(base, ex, raw_symbol=None, quote='USDT', tick='0.001'):
    raw = raw_symbol or f'{base}{quote}'
    mkt = SimpleNamespace(exchange=ex, raw_symbol=raw, key=f'{ex}|{raw}')
    spec = SimpleNamespace(quote=quote, contract_size='1')
    return SimpleNamespace(base=base, market=mkt, spec=spec, tick=tick, price_grid_kind=None)


def _mk_5cex_group(base):
    return (base, tuple(_mk_inst(base, ex) for ex in CEX5))


class TestS12WsFifthLeg(unittest.TestCase):
    def test_defaults_and_max_extra_clamp(self):
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop('CROSSEX_WS_FIFTH_LEG', None)
            os.environ.pop('CROSSEX_WS_5TH_CEX_MAX_EXTRA', None)
            self.assertFalse(ws_fifth_leg_enabled())
            self.assertEqual(ws_fifth_cex_max_extra(), 36)
        for raw, expected in (('0', 0), ('12', 12), ('36', 36), ('50', 36), ('bad', 36)):
            with patch.dict(os.environ, {'CROSSEX_WS_5TH_CEX_MAX_EXTRA': raw}):
                self.assertEqual(ws_fifth_cex_max_extra(), expected)

    def test_per_round_cap_5_total_cap_and_priority_ordering(self):
        """单轮新增 <=5、总新增 <= max_extra、优先 ws_sync 缺腿组 > pack_score 降序，且 Stage A 核心维持 4 腿。"""
        # 构造 12 个 5-CEX 币：SYM0..SYM11，SYM11 成交量最低但放入 fifth_leg_priority_ids
        groups = [_mk_5cex_group(f'SYM{i}') for i in range(12)]
        quotes = {}
        for i, (ident, grp) in enumerate(groups):
            vol = 50_000_000.0 - i * 3_000_000.0  # SYM0 最高，SYM11 最低
            for inst in grp:
                quotes[inst.market.key] = {'mid': '10.0', 'volume': str(vol)}

        # 开关 '0'：12 组每组严格 4 腿（48 槽），绝不补第 5 腿
        with patch.dict(os.environ, {'CROSSEX_WS_FIFTH_LEG': '0'}):
            p0 = ResidencyPlanner(capacity=184).plan(groups, quotes, now=1000.0)
            self.assertEqual(len(p0.markets), 12 * MAX_CEX_LEGS)

        # 开关 '1' + max_extra=8：
        # 第 1 轮：新增恰好 5 条（含低分优先组 SYM11 + 最高分 4 组 SYM0..SYM3）
        # 第 2 轮：续保 5 条 + 再新增 3 条（达到总上限 8）
        # 第 3 轮：维持 8 条不超限
        with patch.dict(os.environ, {'CROSSEX_WS_FIFTH_LEG': '1', 'CROSSEX_WS_5TH_CEX_MAX_EXTRA': '8'}):
            planner = ResidencyPlanner(capacity=184)
            p1 = planner.plan(groups, quotes, now=1000.0, fifth_leg_priority_ids={'SYM11'})
            counts1 = {}
            for ident in p1.classes.values():
                counts1[ident] = counts1.get(ident, 0) + 1
            five_ids_1 = {k for k, c in counts1.items() if c == 5}
            self.assertEqual(len(five_ids_1), 5)
            self.assertIn('SYM11', five_ids_1)  # 优先组必须抢先补第 5 腿
            self.assertIn('SYM0', five_ids_1)   # 其余按 pack_score 降序
            self.assertEqual(len(p1.markets), 12 * 4 + 5)
            # Stage A 驻留核心 keys 仍严格为 4 腿
            for meta in planner._resident_groups.values():
                self.assertEqual(len(meta['keys']), MAX_CEX_LEGS)
            # 第 5 腿与核心腿之间有合法 allowed_edges
            sym11_keys = {k for k, v in p1.classes.items() if v == 'SYM11'}
            self.assertEqual(len(sym11_keys), 5)
            self.assertTrue(any(u in sym11_keys and v in sym11_keys for u, v in p1.allowed_edges))

            # 第 2 轮：续保 5 + 新增 3 -> 总计 8（触发 max_extra=8 上限）
            p2 = planner.plan(groups, quotes, now=1030.0, fifth_leg_priority_ids={'SYM11'})
            counts2 = {}
            for ident in p2.classes.values():
                counts2[ident] = counts2.get(ident, 0) + 1
            five_ids_2 = {k for k, c in counts2.items() if c == 5}
            self.assertEqual(len(five_ids_2), 8)
            self.assertTrue(five_ids_1.issubset(five_ids_2))

            # 第 3 轮：维持 8 条，绝不超过 max_extra=8
            p3 = planner.plan(groups, quotes, now=1060.0, fifth_leg_priority_ids={'SYM11'})
            self.assertEqual(len(p3.markets), 12 * 4 + 8)

    def test_no_free_slots_is_noop_and_runs_before_shadow_dex_respecting_capacity_and_max_slots(self):
        """无空槽时严格 no-op；有空槽时先于 shadow_dex 占用，且绝不超过 capacity 与 MAX_SLOTS (192)。"""
        # 1) 刚好占满 capacity=16（4 个 5-CEX 币 × 4 腿 = 16）-> 无空槽 no-op
        groups4 = [_mk_5cex_group(f'C{i}') for i in range(4)]
        quotes4 = {i.market.key: {'mid': '10.0', 'volume': '10000000'} for _, g in groups4 for i in g}
        with patch.dict(os.environ, {'CROSSEX_WS_FIFTH_LEG': '1'}):
            p_full = ResidencyPlanner(capacity=16).plan(groups4, quotes4, now=1000.0)
            self.assertEqual(len(p_full.markets), 16)

        # 2) capacity=17（仅 1 个空槽），同时给一个 shadow_dex 腿（aster 不在 dex_live_exchanges）-> Stage B 先吃这 1 槽
        c0_with_shadow = ('C0', groups4[0][1] + (_mk_inst('C0', 'aster'),))
        groups_sh = [c0_with_shadow] + groups4[1:]
        quotes_sh = dict(quotes4)
        quotes_sh['aster|C0USDT'] = {'mid': '10.0', 'volume': '10000000'}
        with patch.dict(os.environ, {'CROSSEX_WS_FIFTH_LEG': '1'}):
            p_17 = ResidencyPlanner(capacity=17).plan(
                groups_sh, quotes_sh, now=1000.0, dex_live_exchanges=frozenset()
            )
            self.assertEqual(len(p_17.markets), 17)
            # Stage B 第 5 条 CEX 腿优先于 shadow_dex aster 占用空槽
            self.assertNotIn('aster|C0USDT', p_17.markets)
            cnts_17 = {cid: sum(1 for v in p_17.classes.values() if v == cid) for cid in ('C0', 'C1', 'C2', 'C3')}
            self.assertEqual(sorted(cnts_17.values()), [4, 4, 4, 5])

        # 3) 40 个 5-CEX 币（40×4=160），capacity=184 -> 最多补 24 槽，严格 <= 184 <= MAX_SLOTS(192)
        groups40 = [_mk_5cex_group(f'BIG{i}') for i in range(40)]
        quotes40 = {i.market.key: {'mid': '10.0', 'volume': '10000000'} for _, g in groups40 for i in g}
        with patch.dict(os.environ, {'CROSSEX_WS_FIFTH_LEG': '1', 'CROSSEX_WS_5TH_CEX_MAX_EXTRA': '36'}):
            planner = ResidencyPlanner(capacity=184)
            for r in range(8):
                pr = planner.plan(groups40, quotes40, now=1000.0 + r * 30.0)
                self.assertLessEqual(len(pr.markets), 184)
                self.assertLessEqual(len(pr.markets), MAX_SLOTS)
            self.assertEqual(len(pr.markets), 184)


if __name__ == '__main__':
    unittest.main()
