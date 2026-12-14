"""Wave 6.9 回归测试：192 槽 WS 驻留换血（排除所 + 粗 Tick 死币过滤 + 非法配置零边冻结 + DEX 软配额与同币 CEX 候补）。"""
from decimal import Decimal
import os
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from tools.fill_sim.core import Market
from tools.crossex_exec import __main__ as main_mod
from tools.crossex_exec.policy import Instrument, Spec
from tools.crossex_exec.ws_residency import (
    DEFAULT_DEX_QUOTA_PCT,
    ResidencyPlan,
    ResidencyPlanner,
    _leg_passes_tick_cap,
    _ws_dex_quota_pct,
)


NOW = 1797243000.0


def _inst(ex, base='SOL', *, quote='USDT', tick='0.001', mult='1', grid=None):
    raw_sym = f'{base}{quote}' if mult == '1' else f'{mult}{base}{quote}'
    m = Market(ex, 'future', raw_sym, price_multiplier=str(mult))
    s = Spec(base, quote, '1', '1', '5', '1', str(mult), '1000000')
    return Instrument(
        m, s, f'{ex.upper()}_FUTURE_{raw_sym}', str(tick),
        category='crypto', canonical_base=base, quantity_multiplier=str(mult),
        price_grid_kind=grid,
    )


def _quotes(insts, *, mid=100.0, vol=5_000_000.0, overrides=None):
    ov = overrides or {}
    out = {}
    for inst in insts:
        m, v = ov.get(inst.market.key, (mid, vol))
        out[inst.market.key] = {'mid': m, 'volume': v}
    return out


class Wave69WsResidencyDetoxTest(unittest.TestCase):
    def setUp(self):
        self._env = patch.dict(os.environ, {}, clear=True)
        self._env.start()
        self.addCleanup(self._env.stop)

    def test_dex_quota_env_parsing_and_main_forwarding(self):
        self.assertEqual(_ws_dex_quota_pct({}), (DEFAULT_DEX_QUOTA_PCT, True))
        self.assertEqual(_ws_dex_quota_pct({'CROSSEX_WS_DEX_QUOTA_PCT': '  '}), (DEFAULT_DEX_QUOTA_PCT, True))
        self.assertEqual(_ws_dex_quota_pct({'CROSSEX_WS_DEX_QUOTA_PCT': '0'}), (0, True))
        self.assertEqual(_ws_dex_quota_pct({'CROSSEX_WS_DEX_QUOTA_PCT': '10'}), (10, True))
        self.assertEqual(_ws_dex_quota_pct({'CROSSEX_WS_DEX_QUOTA_PCT': '50'}), (50, True))
        for bad in ('-1', '51', '10.5', '+10', '1_0', 'abc', True, 10, '9' * 5000):
            with self.subTest(bad=bad):
                self.assertEqual(_ws_dex_quota_pct({'CROSSEX_WS_DEX_QUOTA_PCT': bad}), (DEFAULT_DEX_QUOTA_PCT, False))

        main_mod._apply_optw_env_overrides({'CROSSEX_WS_DEX_QUOTA_PCT': '10', 'SECRET_X': 'no'})
        self.assertEqual(os.environ.get('CROSSEX_WS_DEX_QUOTA_PCT'), '10')
        self.assertNotIn('SECRET_X', os.environ)

    def test_excluded_exchange_evicted_from_plan_while_pinned_kept_with_zero_open_edges(self):
        # 1) 未排除 aster 时，aster 进 live DEX 包；排除 aster 后，退回纯主流 4-CEX 包，aster 不占槽
        ast = _inst('aster', 'TRUTH', tick='0.00001')
        bn = _inst('binance', 'TRUTH', tick='0.00001')
        by = _inst('bybit', 'TRUTH', tick='0.00001')
        ok = _inst('okx', 'TRUTH', tick='0.00001')
        gt = _inst('gate', 'TRUTH', tick='0.00001')
        grp = (ast, bn, by, ok, gt)
        q = _quotes(grp, mid=0.01, vol=5_000_000.0)
        floors = {'aster': 100_000.0, 'default': 500_000.0}

        p_open = ResidencyPlanner(capacity=16)
        plan1 = p_open.plan([('TRUTH', grp)], q, now=NOW, volume_floors=floors, dex_live_exchanges=frozenset(('aster',)))
        self.assertIn(ast.market.key, plan1.markets)

        # 排除 aster：旧 aster 驻留包立即失效（不继承 entered_at），改为纯主流 CEX 包且零 aster 占槽！
        plan2 = p_open.plan(
            [('TRUTH', grp)], q, now=NOW + 10.0, volume_floors=floors,
            dex_live_exchanges=frozenset(), excluded_exchanges=frozenset(('aster',)),
        )
        self.assertNotIn(ast.market.key, plan2.markets)
        self.assertEqual(set(i.market.exchange for i in plan2.markets.values()), {'binance', 'bybit', 'okx', 'gate'})
        self.assertTrue(all('aster|' not in a and 'aster|' not in b for a, b in plan2.allowed_edges))

        # 2) 若 aster 有在途持仓被 pinned：绝不驱逐其订阅，但 allowed_edges 绝不放出任何涉及 aster 的自动开仓边！
        p_pin = ResidencyPlanner(capacity=16)
        plan_pin = p_pin.plan(
            [('TRUTH', grp)], q,
            pinned_keys=(ast.market.key,), pinned_instruments={ast.market.key: ast},
            now=NOW, volume_floors=floors, excluded_exchanges=frozenset(('aster',)),
        )
        self.assertIn(ast.market.key, plan_pin.markets)
        self.assertIn(ast.market.key, plan_pin.pinned_keys)
        self.assertTrue(all(ast.market.key not in edge for edge in plan_pin.allowed_edges))

        # 3) 显式传入非法 excluded_exchanges 形态或未知/含逗号交易所：fail-closed 保留 pinned，清零非 pinned 与 allowed_edges
        for bad_ex in (['aster'], frozenset(('unknown_cex',)), frozenset(('binance,bybit',))):
            with self.subTest(bad_ex=bad_ex):
                plan_bad = p_pin.plan(
                    [('TRUTH', grp)], q,
                    pinned_keys=(ast.market.key,), pinned_instruments={ast.market.key: ast},
                    now=NOW, volume_floors=floors, excluded_exchanges=bad_ex,
                )
                self.assertEqual(set(plan_bad.markets), {ast.market.key})
                self.assertEqual(plan_bad.allowed_edges, frozenset())

    def test_coarse_tick_filter_1000x_formula_hysteresis_and_both_fast_modes(self):
        # Codex #7：验证原始合约单位公式 raw_tick * 10000 / raw_mid（1000x 合约绝不误除 multiplier 致低估 1000 倍）
        # 1000x 粗 tick：raw_tick=0.00002, raw_mid=0.01 -> 20bp > 15bp（若误除 1000 会算成 0.02bp 误放行！）
        coarse_1000x = _inst('binance', 'MOG', tick='0.00002', mult='1000')
        fine_1000x = _inst('bybit', 'MOG', tick='0.000001', mult='1000')  # 1bp <= 15bp
        hl_dyn = _inst('hyperliquid', 'MOVR', tick='0.01', grid='hyperliquid_perp')  # 动态格点跳过静态粗筛
        q_unit = {
            coarse_1000x.market.key: {'mid': 0.01, 'volume': 5e6},
            fine_1000x.market.key: {'mid': 0.01, 'volume': 5e6},
            hl_dyn.market.key: {'mid': 0.25, 'volume': 5e6},
        }
        self.assertFalse(_leg_passes_tick_cap(coarse_1000x, q_unit, 15.0, is_resident=False))
        self.assertTrue(_leg_passes_tick_cap(fine_1000x, q_unit, 15.0, is_resident=False))
        self.assertTrue(_leg_passes_tick_cap(hl_dyn, q_unit, 15.0, is_resident=False))
        # Codex R2/R3（精确整数交叉乘法边界比较）：
        # 1) tick=1e-8, mid=4e-6, cap=25 精确等于 25bp 放行；cap=Decimal('24.999999999999999') 绝不误放行；
        # 2) tick=0.01, mid='4.00000000000000016', cap=Decimal('24.999999999999999') 需 34 位乘积（超 28 位 Decimal 上下文），仍严判 False；
        # 3) cap=Decimal('1e-400') / '1e-400' 极小正值绝不可 float 下溢误当作 0（关闭过滤）放行！
        exact_inst = _inst('gate', 'EXACT', tick='0.00000001')
        q_exact = {exact_inst.market.key: {'mid': '0.000004', 'volume': 5e6}}
        self.assertTrue(_leg_passes_tick_cap(exact_inst, q_exact, Decimal('25'), is_resident=False))
        self.assertFalse(_leg_passes_tick_cap(exact_inst, q_exact, Decimal('24.999999999999999'), is_resident=False))
        self.assertFalse(_leg_passes_tick_cap(exact_inst, {exact_inst.market.key: {'mid': '0.00000399', 'volume': 5e6}}, Decimal('25'), is_resident=False))
        hi_inst = _inst('gate', 'HI', tick='0.01')
        self.assertFalse(_leg_passes_tick_cap(hi_inst, {hi_inst.market.key: {'mid': '4.00000000000000016', 'volume': 5e6}}, Decimal('24.999999999999999'), is_resident=False))
        self.assertFalse(_leg_passes_tick_cap(hi_inst, {hi_inst.market.key: {'mid': '4', 'volume': 5e6}}, Decimal('1e-400'), is_resident=False))
        self.assertFalse(_leg_passes_tick_cap(hi_inst, {hi_inst.market.key: {'mid': '4', 'volume': 5e6}}, '1e-400', is_resident=False))
        self.assertTrue(_leg_passes_tick_cap(hi_inst, {hi_inst.market.key: {'mid': '4', 'volume': 5e6}}, Decimal('0'), is_resident=False))
        # Codex R5 P2 #1：驻留 1.10x 滞回恰好等于上限（9.9 * 9.9 * 11 = 1078.11 -> rhs_hi 需 +4）必须放行！
        res_eq = _inst('gate', 'RESEQ', tick='0.0107811')
        self.assertTrue(_leg_passes_tick_cap(res_eq, {res_eq.market.key: {'mid': '9.9', 'volume': 5e6}}, Decimal('9.9'), is_resident=True))
        # 验证 plan() 在 P4B=0 与 P4B=1 两条路径下对上述两个极端用例一致拦截
        hi_bn = _inst('binance', 'HI', tick='0.01')
        for p4b in ('0', '1'):
            with self.subTest(exact_p4b=p4b), patch.dict(os.environ, {'CROSSEX_OPTW_P4B_FAST_PATH': p4b}):
                pl_mul = ResidencyPlanner(capacity=16).plan(
                    [('HI', (hi_inst, hi_bn))],
                    {hi_inst.market.key: {'mid': '4.00000000000000016', 'volume': 5e6},
                     hi_bn.market.key: {'mid': '4.00000000000000016', 'volume': 5e6}},
                    now=NOW, max_open_tick_bps=Decimal('24.999999999999999'),
                )
                self.assertEqual(pl_mul.allowed_edges, frozenset())
                pl_tiny = ResidencyPlanner(capacity=16).plan(
                    [('HI', (hi_inst, hi_bn))],
                    {hi_inst.market.key: {'mid': '4', 'volume': 5e6},
                     hi_bn.market.key: {'mid': '4', 'volume': 5e6}},
                    now=NOW, max_open_tick_bps=Decimal('1e-400'),
                )
                self.assertEqual(pl_tiny.allowed_edges, frozenset())
                # Codex R4 P2 #2：mid='1e-400' 浮点下溢绝不可误当缺失报价放行！
                pl_tiny_mid = ResidencyPlanner(capacity=16).plan(
                    [('HI', (hi_inst, hi_bn))],
                    {hi_inst.market.key: {'mid': '1e-400', 'volume': 5e6},
                     hi_bn.market.key: {'mid': '1e-400', 'volume': 5e6}},
                    now=NOW, max_open_tick_bps=Decimal('25'),
                )
                self.assertEqual(pl_tiny_mid.allowed_edges, frozenset())
                # Codex R4 P2 #3：超过 4300 位合法 Decimal 系数绝不可触发 int/str 位数限制抛 ValueError！
                long_mid = '4.' + ('0' * 5000) + '1'
                long_cap = Decimal('24.' + ('9' * 4500))
                pl_long = ResidencyPlanner(capacity=16).plan(
                    [('HI', (hi_inst, hi_bn))],
                    {hi_inst.market.key: {'mid': long_mid, 'volume': 5e6},
                     hi_bn.market.key: {'mid': long_mid, 'volume': 5e6}},
                    now=NOW, max_open_tick_bps=long_cap,
                )
                self.assertEqual(pl_long.allowed_edges, frozenset())
        # 缺失报价时不批量误踢；cap=0 关闭过滤；非法 cap fail-closed
        self.assertTrue(_leg_passes_tick_cap(coarse_1000x, {}, 15.0, is_resident=False))
        self.assertTrue(_leg_passes_tick_cap(coarse_1000x, q_unit, 0.0, is_resident=False))
        self.assertFalse(_leg_passes_tick_cap(fine_1000x, q_unit, -1.0, is_resident=False))
        self.assertFalse(_leg_passes_tick_cap(fine_1000x, q_unit, float('nan'), is_resident=False))

        # 验证 P4B=1（_PlanQuotes 快路径）与 P4B=0（原 dict 路径）行为一致 + 1.10x 驻留滞回防抖
        for p4b in ('1', '0'):
            with self.subTest(p4b=p4b), patch.dict(os.environ, {'CROSSEX_OPTW_P4B_FAST_PATH': p4b}):
                movr_gt = _inst('gate', 'MOVR', tick='0.001')    # mid=0.25 -> 40bp > 15bp
                movr_bn = _inst('binance', 'MOVR', tick='0.0001')  # 4bp
                movr_by = _inst('bybit', 'MOVR', tick='0.0001')    # 4bp
                # 边界币：初始 mid=0.068 -> tick 0.0001 = 14.7bp <= 15bp（合法入驻），后跌至 0.064 -> 15.6bp <= 16.5bp（滞回保活），
                # 再跌至 0.059 -> 16.95bp > 16.5bp（驱逐）！
                edge_bn = _inst('binance', 'EDGE', tick='0.0001')
                edge_by = _inst('bybit', 'EDGE', tick='0.0001')
                groups = [('MOVR', (movr_gt, movr_bn, movr_by)), ('EDGE', (edge_bn, edge_by))]
                floors = {'default': 500_000.0}
                q1 = _quotes(
                    (movr_gt, movr_bn, movr_by, edge_bn, edge_by),
                    overrides={
                        movr_gt.market.key: (0.25, 2e6),
                        movr_bn.market.key: (0.25, 2e6),
                        movr_by.market.key: (0.25, 2e6),
                        edge_bn.market.key: (0.068, 2e6),
                        edge_by.market.key: (0.068, 2e6),
                    },
                )
                planner = ResidencyPlanner(capacity=16)
                pl1 = planner.plan(groups, q1, now=NOW, volume_floors=floors, max_open_tick_bps=15.0)
                self.assertNotIn(movr_gt.market.key, pl1.markets)
                self.assertIn(movr_bn.market.key, pl1.markets)
                self.assertIn(movr_by.market.key, pl1.markets)
                self.assertIn(edge_bn.market.key, pl1.markets)

                # EDGE 跌至 15.6bp（15.0 < 15.6 <= 16.5）：驻留腿因 1.10x 滞回保留订阅，但 _leg_open_ok 严格 15.0bp 拦截开仓边
                q2 = dict(q1)
                q2[edge_bn.market.key] = {'mid': 0.064, 'volume': 2e6}
                q2[edge_by.market.key] = {'mid': 0.064, 'volume': 2e6}
                pl2 = planner.plan(groups, q2, now=NOW + 30.0, volume_floors=floors, max_open_tick_bps=15.0)
                self.assertIn(edge_bn.market.key, pl2.markets)
                self.assertNotIn((edge_bn.market.key, edge_by.market.key), pl2.allowed_edges)

                # EDGE 跌至 16.95bp (> 16.5bp)：正式驱逐腾出槽位
                q3 = dict(q1)
                q3[edge_bn.market.key] = {'mid': 0.059, 'volume': 2e6}
                q3[edge_by.market.key] = {'mid': 0.059, 'volume': 2e6}
                pl3 = planner.plan(groups, q3, now=NOW + 60.0, volume_floors=floors, max_open_tick_bps=15.0)
                self.assertNotIn(edge_bn.market.key, pl3.markets)

    def test_dex_quota_pct_10_expands_cex_and_falls_back_multi_venue_coins_to_cex(self):
        # Codex #8：验证 10% DEX 配额将主流 CEX 扩容，且超出 10% 配额的 HL+4CEX 大币回落进 CEX 池而非被丢弃，且无重复 identity！
        groups = []
        all_insts = []
        overrides = {}
        # 10 个同时在 HL + 4 主流 CEX 上市的大币（每个 4 槽）
        for idx in range(10):
            base = f'MAJ{idx}'
            hl = _inst('hyperliquid', base, quote='USDC', tick='0.001', grid='hyperliquid_perp')
            bn = _inst('binance', base, tick='0.001')
            by = _inst('bybit', base, tick='0.001')
            ok = _inst('okx', base, tick='0.001')
            gt = _inst('gate', base, tick='0.001')
            grp = (hl, bn, by, ok, gt)
            groups.append((base, grp))
            all_insts.extend(grp)
            # 按序号递减成交额，保证确定性排序
            vol = (100 - idx * 5) * 1_000_000.0
            for inst in grp:
                overrides[inst.market.key] = (10.0, vol)
        q = _quotes(all_insts, overrides=overrides)
        floors = {'default': 500_000.0}

        # 容量 40 槽，dex_quota_pct=10 + CROSSEX_WS_DEX_PEERS=3 -> target_dex=4（1 个 4 腿 HL 包），其余 9 个大币全部以 4 腿纯 CEX 包填满（4+9*4=40）
        with patch.dict(os.environ, {'CROSSEX_WS_DEX_PEERS': '3'}):
            planner = ResidencyPlanner(capacity=40)
            plan = planner.plan(
                groups, q, now=NOW, volume_floors=floors,
                dex_live_exchanges=frozenset(('hyperliquid',)),
                dex_quota_pct=10,
            )
        hl_count = sum(1 for i in plan.markets.values() if i.market.exchange == 'hyperliquid')
        cex_only_bases = {
            ident for ident in {plan.classes[k] for k in plan.markets}
            if not any(plan.markets[k].market.exchange == 'hyperliquid' for k in plan.markets if plan.classes[k] == ident)
        }
        self.assertEqual(hl_count, 1)  # 严格遵守 10% DEX 目标（4 槽 = 1 个 HL 币），未借 explore/overflow 偷跑！
        self.assertEqual(len(cex_only_bases), 9)  # 其余 9 个 HL+4CEX 大币全部回落为纯 4-CEX 包占满主流槽！
        self.assertEqual(len(plan.markets), 40)

        # pct=0 取消 DEX 保底：纯 CEX 包填满全部 40 槽
        planner0 = ResidencyPlanner(capacity=40)
        plan0 = planner0.plan(
            groups, q, now=NOW, volume_floors=floors,
            dex_live_exchanges=frozenset(('hyperliquid',)),
            dex_quota_pct=0,
        )
        self.assertEqual(sum(1 for i in plan0.markets.values() if i.market.exchange == 'hyperliquid'), 0)
        self.assertEqual(len(plan0.markets), 40)

        # Codex P1 #2：无 CEX 候补的纯 DEX 币（仅 HL + 1 CEX）在 20 槽、10% 配额（target_dex=2）下，
        # 绝不可借 explore/overflow 突破已降配额（CEX 候选充足时 DEX 包占槽 <= 2）！
        pure_groups = []
        pure_insts = []
        pure_ov = {}
        for idx in range(4):
            base = f'DEXONLY{idx}'
            hl = _inst('hyperliquid', base, quote='USDC', tick='0.001', grid='hyperliquid_perp')
            bn = _inst('binance', base, tick='0.001')
            pure_groups.append((base, (hl, bn)))
            pure_insts.extend((hl, bn))
            pure_ov[hl.market.key] = (10.0, 90_000_000.0)
            pure_ov[bn.market.key] = (10.0, 90_000_000.0)
        for idx in range(6):
            base = f'CEXONLY{idx}'
            bn = _inst('binance', base, tick='0.001')
            by = _inst('bybit', base, tick='0.001')
            ok = _inst('okx', base, tick='0.001')
            gt = _inst('gate', base, tick='0.001')
            pure_groups.append((base, (bn, by, ok, gt)))
            pure_insts.extend((bn, by, ok, gt))
            for inst in (bn, by, ok, gt):
                pure_ov[inst.market.key] = (10.0, 20_000_000.0)
        planner_cap = ResidencyPlanner(capacity=20)
        plan_cap = planner_cap.plan(
            pure_groups, _quotes(pure_insts, overrides=pure_ov),
            now=NOW, volume_floors=floors,
            dex_live_exchanges=frozenset(('hyperliquid',)),
            dex_quota_pct=10,
        )
        hl_in_cap = sum(1 for i in plan_cap.markets.values() if i.market.exchange == 'hyperliquid')
        self.assertLessEqual(hl_in_cap, 1)  # 20*10//=2 槽 -> 最多 1 个 2 腿纯 DEX 包，绝不溢出到 3 个（6 槽）！

        # Shadow 余槽挂载场景（CEX 仅占 8/20，实有 12 空槽，且无任何独立 DEX 包，仅有 group_shadow_dex 旁路候选）：
        # - dex_quota_pct=10（dex_cap=2）：绝不可被 has_dex=False 误归零，精确挂载 2 条影子 DEX 旁路腿！
        # - dex_quota_pct=0（dex_cap=0）：即使有 12 空槽也严控为 0 条！
        sh_extra_groups = []
        sh_extra_insts = []
        sh_extra_ov = {}
        for idx in range(4):
            base = f'SHEX{idx}'
            bn = _inst('binance', base, tick='0.001')
            by = _inst('bybit', base, tick='0.001')
            legs = [bn, by]
            if idx < 3:
                lt = _inst('hyperliquid', base, quote='USDC', tick='0.001', grid='hyperliquid_perp')
                legs.append(lt)
                sh_extra_ov[lt.market.key] = (10.2, 10_000_000.0)
            sh_extra_groups.append((base, tuple(legs)))
            sh_extra_insts.extend(legs)
            sh_extra_ov[bn.market.key] = (10.0, 10_000_000.0)
            sh_extra_ov[by.market.key] = (10.0, 10_000_000.0)
        q_sh_extra = _quotes(sh_extra_insts, overrides=sh_extra_ov)
        pl_sh_pos = ResidencyPlanner(capacity=20, shadow_dex_slot_cap=4).plan(
            sh_extra_groups, q_sh_extra, now=NOW, volume_floors=floors,
            dex_live_exchanges=frozenset(), dex_quota_pct=10,
        )
        self.assertEqual(sum(1 for i in pl_sh_pos.markets.values() if i.market.exchange == 'hyperliquid'), 2)
        pl_sh_zero = ResidencyPlanner(capacity=20, shadow_dex_slot_cap=4).plan(
            sh_extra_groups, q_sh_extra, now=NOW, volume_floors=floors,
            dex_live_exchanges=frozenset(), dex_quota_pct=0,
        )
        self.assertEqual(sum(1 for i in pl_sh_zero.markets.values() if i.market.exchange == 'hyperliquid'), 0)

        # Codex R3 P1 #1a：跨轮解除 pinned 场景（20 槽、9% 配额 -> dex_cap=1）：
        # Round 1 pinned 占 0 非 pin 槽，2 腿 DEX 包仅耗 1 非 pin 槽（<=1）入驻；
        # Round 2 解除 pinned 后非 pin 成本升至 2 > 1，驻留预留必须拒绝保留，避免 DEX 占槽超额！
        unpin_hl = _inst('hyperliquid', 'UNPIN', quote='USDC', tick='0.001', grid='hyperliquid_perp')
        unpin_bn = _inst('binance', 'UNPIN', tick='0.001')
        unpin_cex_bn = _inst('binance', 'CEXA', tick='0.001')
        unpin_cex_by = _inst('bybit', 'CEXA', tick='0.001')
        unpin_groups = [('UNPIN', (unpin_hl, unpin_bn)), ('CEXA', (unpin_cex_bn, unpin_cex_by))]
        q_unpin = _quotes((unpin_hl, unpin_bn, unpin_cex_bn, unpin_cex_by), overrides={
            unpin_hl.market.key: (10.0, 50_000_000.0),
            unpin_bn.market.key: (10.0, 50_000_000.0),
            unpin_cex_bn.market.key: (10.0, 10_000_000.0),
            unpin_cex_by.market.key: (10.0, 10_000_000.0),
        })
        planner_unpin = ResidencyPlanner(capacity=20)
        pl_u1 = planner_unpin.plan(
            unpin_groups, q_unpin, now=NOW, volume_floors=floors,
            pinned_keys={unpin_hl.market.key},
            dex_live_exchanges=frozenset(('hyperliquid',)), dex_quota_pct=9,
        )
        self.assertIn(unpin_bn.market.key, pl_u1.markets)
        pl_u2 = planner_unpin.plan(
            unpin_groups, q_unpin, now=NOW + 10.0, volume_floors=floors,
            pinned_keys=set(),
            dex_live_exchanges=frozenset(('hyperliquid',)), dex_quota_pct=9,
        )
        self.assertNotIn(unpin_hl.market.key, pl_u2.markets)
        self.assertNotIn(unpin_bn.market.key, pl_u2.markets)

        # Codex R3 P1 #1b：原驻留 locked_shadow 在次轮将 dex_quota_pct 降至 0（且仍有空槽）时必须被立即清退，不可借锁包绕过！
        planner_sh_res = ResidencyPlanner(capacity=20, shadow_dex_slot_cap=4)
        sh_res_groups = [('UNPIN', (unpin_hl, unpin_bn)), ('CEXA', (unpin_cex_bn, unpin_cex_by))]
        pl_sr1 = planner_sh_res.plan(
            sh_res_groups, q_unpin, now=NOW, volume_floors=floors,
            dex_live_exchanges=frozenset(), dex_quota_pct=35,
        )
        self.assertIn(unpin_hl.market.key, pl_sr1.markets)
        pl_sr2 = planner_sh_res.plan(
            sh_res_groups, q_unpin, now=NOW + 10.0, volume_floors=floors,
            dex_live_exchanges=frozenset(), dex_quota_pct=0,
        )
        self.assertNotIn(unpin_hl.market.key, pl_sr2.markets)

        # Codex R3 P1 #2：已晋升 _live_extras 占 1 非 pin DEX 槽时，DEX 换 DEX 轮换试算必须计入该旁路槽！
        # 20 槽、10% 配额（dex_cap=2）：Round 1 让 CEX 组 ETH 挂载 shadow 旁路 ETH-HL（1 槽）+ 成熟 DEX 组 SOL（HL pinned，占 1 非 pin 槽）+ 填满其余 CEX 槽；
        # Round 2 开放 HL 为 live（ETH-HL 晋升为 _live_extras 占 1 非 pin DEX 槽），超高分 2 槽 DEX 挑战者 DOGE 试图换出仅释 1 非 pin 槽的 SOL：
        # 若漏计 ETH-HL 会误算 2<=2 导致实际占 3 槽，修复后必须拒换并保持非 pin DEX 总槽数 <= 2！
        eth_bn = _inst('binance', 'ETHX', tick='0.001')
        eth_by = _inst('bybit', 'ETHX', tick='0.001')
        eth_hl = _inst('hyperliquid', 'ETHX', quote='USDC', tick='0.001', grid='hyperliquid_perp')
        sol_hl = _inst('hyperliquid', 'SOLX', quote='USDC', tick='0.001', grid='hyperliquid_perp')
        sol_bn = _inst('binance', 'SOLX', tick='0.001')
        doge_hl = _inst('hyperliquid', 'DOGEX', quote='USDC', tick='0.001', grid='hyperliquid_perp')
        doge_bn = _inst('binance', 'DOGEX', tick='0.001')
        fill_groups = []
        fill_insts = [eth_bn, eth_by, eth_hl, sol_hl, sol_bn]
        fill_ov = {
            eth_bn.market.key: (10.0, 20_000_000.0),
            eth_by.market.key: (10.0, 20_000_000.0),
            eth_hl.market.key: (10.2, 20_000_000.0),
            sol_hl.market.key: (10.0, 1_000_000.0),
            sol_bn.market.key: (10.0, 1_000_000.0),
            doge_hl.market.key: (11.0, 500_000_000.0),
            doge_bn.market.key: (10.0, 500_000_000.0),
        }
        # 填满剩余 20 - 1(pinned sol_hl) - 1(sol_bn) - 3(eth_bn,eth_by,eth_hl) = 15 槽中的 14 槽（7 个 2 腿 CEX 包，总 19/20 槽）
        for idx in range(7):
            b = f'FIL{idx}'
            l1 = _inst('binance', b, tick='0.001')
            l2 = _inst('bybit', b, tick='0.001')
            fill_groups.append((b, (l1, l2)))
            fill_insts.extend((l1, l2))
            fill_ov[l1.market.key] = (10.0, 30_000_000.0)
            fill_ov[l2.market.key] = (10.0, 30_000_000.0)
        planner_le = ResidencyPlanner(
            capacity=20, min_residency_seconds=10.0, challenger_streak=1,
            challenger_margin=1.01, max_rotations_per_window=4, shadow_dex_slot_cap=4,
        )
        # Round 1: HL 暂为 shadow，SOL-HL 被 pin，ETH 挂载 ETH-HL 为 shadow extra（共占 19 槽，含 2 非 pin DEX 槽：sol_bn + eth_hl）
        g_le1 = [('ETHX', (eth_bn, eth_by, eth_hl)), ('SOLX', (sol_hl, sol_bn))] + fill_groups
        pl_le1 = planner_le.plan(
            g_le1, _quotes(fill_insts, overrides=fill_ov), now=NOW, volume_floors=floors,
            pinned_keys={sol_hl.market.key}, dex_live_exchanges=frozenset(), dex_quota_pct=15,
        )
        self.assertIn(eth_hl.market.key, pl_le1.markets)
        self.assertIn(sol_bn.market.key, pl_le1.markets)
        # Round 2: HL 切换为 live（ETH-HL 晋升 _live_extras），SOL 成熟且仍 pin sol_hl，加入超高分 2 槽 DEX 挑战者 DOGEX（dex_cap = 19*10//100 -> 用 11% 使 dex_cap=2）
        g_le2 = g_le1 + [('DOGEX', (doge_hl, doge_bn))]
        pl_le2 = planner_le.plan(
            g_le2, _quotes(fill_insts + [doge_hl, doge_bn], overrides=fill_ov), now=NOW + 100.0,
            volume_floors=floors, pinned_keys={sol_hl.market.key},
            dex_live_exchanges=frozenset(('hyperliquid',)), dex_quota_pct=11,
        )
        self.assertIn(eth_hl.market.key, pl_le2.markets)
        self.assertNotIn(doge_hl.market.key, pl_le2.markets)  # 若换入 DOGEX 会达 3 非 pin DEX 槽 > 2，必须拦截！

        # 精确轮换次数断言（max_rotations_per_window=2，16 槽，15% -> dex_cap=2）：
        # 初始 4 个低分 4 腿 CEX 填满 16 槽；次轮加入 2 个超高分 2 腿纯 DEX 挑战者，必须**恰好换入 1 个**（rotations==1，绝不零换通不过，也绝不连换 2 个占 4 槽）！
        planner_rot = ResidencyPlanner(
            capacity=16, min_residency_seconds=10.0, challenger_streak=1,
            challenger_margin=1.01, max_rotations_per_window=2,
        )
        rot_groups = []
        rot_insts = []
        rot_ov = {}
        for idx in range(4):
            base = f'LOW{idx}'
            legs = tuple(_inst(ex, base, tick='0.001') for ex in ('binance', 'bybit', 'okx', 'gate'))
            rot_groups.append((base, legs))
            rot_insts.extend(legs)
            for leg in legs:
                rot_ov[leg.market.key] = (10.0, 1_000_000.0)
        planner_rot.plan(
            rot_groups, _quotes(rot_insts, overrides=rot_ov),
            now=NOW, volume_floors=floors, dex_live_exchanges=frozenset(('hyperliquid',)), dex_quota_pct=15,
        )
        for idx in range(2):
            base = f'HIDEX{idx}'
            hl = _inst('hyperliquid', base, quote='USDC', tick='0.001', grid='hyperliquid_perp')
            bn = _inst('binance', base, tick='0.001')
            rot_groups.append((base, (hl, bn)))
            rot_insts.extend((hl, bn))
            rot_ov[hl.market.key] = (10.5, 500_000_000.0)
            rot_ov[bn.market.key] = (10.0, 500_000_000.0)
        plan_rot = planner_rot.plan(
            rot_groups, _quotes(rot_insts, overrides=rot_ov),
            now=NOW + 100.0, volume_floors=floors, dex_live_exchanges=frozenset(('hyperliquid',)), dex_quota_pct=15,
        )
        self.assertEqual(len(planner_rot._rotations), 1)
        self.assertEqual(sum(1 for i in plan_rot.markets.values() if i.market.exchange == 'hyperliquid'), 1)

        # Codex R4 P1 #1：固定输入连续 5 轮稳定性（容量 20、配额 15% -> dex_cap=3）：
        # 多所大币已作为 DEX 驻留组保留时，Step 1 后绝不可丢弃 has_cex_pre 解除 dex_cap 致 3->5->3->5->3 震荡！
        osc_groups = []
        osc_insts = []
        osc_ov = {}
        # 1 个 HL+2CEX（3 槽）+ 2 个纯 HL+1CEX（各 2 槽）
        m_hl = _inst('hyperliquid', 'OSCM', quote='USDC', tick='0.001', grid='hyperliquid_perp')
        m_bn = _inst('binance', 'OSCM', tick='0.001')
        m_by = _inst('bybit', 'OSCM', tick='0.001')
        osc_groups.append(('OSCM', (m_hl, m_bn, m_by)))
        osc_insts.extend((m_hl, m_by, m_bn))
        for inst in (m_hl, m_bn, m_by):
            osc_ov[inst.market.key] = (10.0, 80_000_000.0)
        for idx in range(2):
            b = f'OSCD{idx}'
            dh = _inst('hyperliquid', b, quote='USDC', tick='0.001', grid='hyperliquid_perp')
            db = _inst('binance', b, tick='0.001')
            osc_groups.append((b, (dh, db)))
            osc_insts.extend((dh, db))
            osc_ov[dh.market.key] = (10.0, 20_000_000.0)
            osc_ov[db.market.key] = (10.0, 20_000_000.0)
        q_osc = _quotes(osc_insts, overrides=osc_ov)
        for p4b in ('0', '1'):
            with self.subTest(osc_p4b=p4b), patch.dict(os.environ, {'CROSSEX_OPTW_P4B_FAST_PATH': p4b}):
                planner_osc = ResidencyPlanner(capacity=20)
                counts = []
                for step in range(5):
                    pl = planner_osc.plan(
                        osc_groups, q_osc, now=NOW + step * 30.0, volume_floors=floors,
                        dex_live_exchanges=frozenset(('hyperliquid',)), dex_quota_pct=15,
                    )
                    counts.append(len(pl.markets))
                self.assertEqual(counts, [3, 3, 3, 3, 3])

        # Codex R4 P2 #4：零配额下 96 成熟 CEX × 150 高分 DEX 挑战者性能护栏（增量试算 + 预剪枝必须 < 0.2s，杜绝 685ms 退化！）
        import time as _time
        perf_groups = []
        perf_insts = []
        perf_ov = {}
        for idx in range(96):
            b = f'PCEX{idx}'
            l1 = _inst('binance', b, tick='0.001')
            l2 = _inst('bybit', b, tick='0.001')
            perf_groups.append((b, (l1, l2)))
            perf_insts.extend((l1, l2))
            perf_ov[l1.market.key] = (10.0, 2_000_000.0)
            perf_ov[l2.market.key] = (10.0, 2_000_000.0)
        planner_perf = ResidencyPlanner(
            capacity=192, min_residency_seconds=10.0, challenger_streak=1,
            challenger_margin=1.01, max_rotations_per_window=4,
        )
        planner_perf.plan(
            perf_groups, _quotes(perf_insts, overrides=perf_ov),
            now=NOW, volume_floors=floors, dex_live_exchanges=frozenset(('hyperliquid',)), dex_quota_pct=0,
        )
        for idx in range(150):
            b = f'PDEX{idx}'
            dh = _inst('hyperliquid', b, quote='USDC', tick='0.001', grid='hyperliquid_perp')
            db = _inst('binance', b, tick='0.001')
            perf_groups.append((b, (dh, db)))
            perf_insts.extend((dh, db))
            perf_ov[dh.market.key] = (11.0, 500_000_000.0)
            perf_ov[db.market.key] = (10.0, 500_000_000.0)
        q_perf = _quotes(perf_insts, overrides=perf_ov)
        t0 = _time.perf_counter()
        pl_perf = planner_perf.plan(
            perf_groups, q_perf, now=NOW + 100.0, volume_floors=floors,
            dex_live_exchanges=frozenset(('hyperliquid',)), dex_quota_pct=0,
        )
        dt_ms = (_time.perf_counter() - t0) * 1000.0
        self.assertEqual(sum(1 for i in pl_perf.markets.values() if i.market.exchange == 'hyperliquid'), 0)
        self.assertLess(dt_ms, 250.0)

        # Codex R5 P2 #2：降额轮换时若同币 4 腿 CEX 候补放不下（如容量 19、成熟受害者仅 3 槽），合法同币 3 腿 DEX 挑战者仍应参选并换入！
        cex4 = ('binance', 'bybit', 'okx', 'gate')
        g_fb_rot = [('LOWR', tuple(_inst(ex, 'LOWR') for ex in ('hyperliquid', 'binance', 'bybit')))]
        for i in range(4):
            g_fb_rot.append((f'FULLR{i}', tuple(_inst(ex, f'FULLR{i}') for ex in cex4)))
        g_fb_rot.append(('HIGHR', tuple(_inst(ex, 'HIGHR') for ex in ('hyperliquid',) + cex4)))
        q_fb_rot = {
            inst.market.key: {
                'volume': 1e6 if b == 'LOWR' else 5e8,
                'mid': 11.0 if (b == 'HIGHR' and inst.market.exchange == 'hyperliquid') else 10.0,
            }
            for b, grp in g_fb_rot for inst in grp
        }
        for p4b in ('0', '1'):
            with self.subTest(fb_rot_p4b=p4b), patch.dict(os.environ, {'CROSSEX_OPTW_P4B_FAST_PATH': p4b}):
                pr = ResidencyPlanner(capacity=19, min_residency_seconds=10.0, challenger_streak=1, challenger_margin=1.01)
                pr.plan(g_fb_rot[:-1], q_fb_rot, now=NOW, dex_quota_pct=16)
                pl_fbr = pr.plan(g_fb_rot, q_fb_rot, now=NOW + 100.0, dex_quota_pct=16)
                self.assertIn('HIGHR', set(pl_fbr.classes.values()))
                self.assertEqual(len(pr._rotations), 1)

    def test_coordinator_invalid_config_freezes_evictions_with_empty_allowed_edges_not_none_plan(self):
        # Codex #5：__main__.py 遇非法 CROSSEX_OPEN_EXCLUDED_EXCHANGES / CROSSEX_MAX_OPEN_TICK_BPS 时，
        # 绝不可设 _last_plan=None（否则 refresh() 会调 _edges_from_classes() 重新放出开仓边），
        # 必须冻结驱逐、保留既有/pinned 订阅，并显式下发 allowed_edges=frozenset() + 非 StopLock 告警！
        bn = _inst('binance', 'TRUTH', tick='0.00001')
        gt = _inst('gate', 'TRUTH', tick='0.00001')
        ast = _inst('aster', 'TRUTH', tick='0.00001')

        coord = object.__new__(main_mod.Phase3Coordinator)
        coord.markets = {bn.market.key: bn, gt.market.key: gt}
        coord.classes = {bn.market.key: 'TRUTH', gt.market.key: 'TRUTH'}
        coord.ws = SimpleNamespace(snapshot_markets=lambda: {})
        coord._known_pinned_keys = frozenset()
        coord._pinned_read_failed_alerted = False
        coord._last_freeze_evictions = False
        coord._last_plan = None
        coord._last_ws_cfg_alert = None
        coord._select_cache = None
        coord._catalog_stamp = None
        coord._round_plan_vals = {}
        coord._settings_read_failed = False
        coord.planner = ResidencyPlanner(capacity=16)
        events = []
        coord.store = SimpleNamespace(
            meta=lambda k, d=None: d,
            event=lambda kind, payload: events.append((kind, payload)),
        )
        coord.engine = SimpleNamespace(
            clock=lambda: NOW,
            alert_sink=Mock(),
            bases=(),
            market=SimpleNamespace(mapping={i.market.key: i for i in (bn, gt, ast)}),
            universe=SimpleNamespace(eligibility_details=lambda inst, **kw: {'category': 'crypto', 'underlying_market': None}),
        )
        coord._pinned_instruments = lambda: ({ast.market.key: ast}, True)

        with patch.dict(os.environ, {'CROSSEX_OPEN_EXCLUDED_EXCHANGES': 'unknown_cex'}):
            mkts, clss = coord._select()
        self.assertIsInstance(coord._last_plan, ResidencyPlan)
        self.assertEqual(coord._last_plan.allowed_edges, frozenset())
        self.assertTrue(coord._last_freeze_evictions)
        self.assertIn(bn.market.key, mkts)
        self.assertIn(ast.market.key, mkts)
        self.assertIn(ast.market.key, coord._last_plan.pinned_keys)
        self.assertIn(('ALERT', {'reason': 'wave68_config_invalid', 'config_error': 'invalid_open_excluded_exchanges'}), events)
        coord.engine.alert_sink.assert_called_once_with('wave68_config_invalid')

        # 非法 CROSSEX_MAX_OPEN_TICK_BPS 同样走零边冻结，不抛未捕获异常
        coord._last_ws_cfg_alert = None
        with patch.dict(os.environ, {'CROSSEX_MAX_OPEN_TICK_BPS': 'bad_tick'}):
            mkts2, _ = coord._select()
        self.assertIsInstance(coord._last_plan, ResidencyPlan)
        self.assertEqual(coord._last_plan.allowed_edges, frozenset())
        self.assertIn(ast.market.key, mkts2)

        # Codex P1 #1：pinned 读取不完整（complete=False）叠加非法配置时，绝不可设 _last_plan=None 放边，必须统一零边冻结并保留已知 pinned！
        coord._known_pinned_keys = frozenset((bn.market.key,))
        coord._pinned_read_failed_alerted = False
        coord._last_ws_cfg_alert = None
        coord._pinned_instruments = lambda: ({}, False)
        with patch.dict(os.environ, {'CROSSEX_OPEN_EXCLUDED_EXCHANGES': 'unknown_cex'}):
            mkts3, _ = coord._select()
        self.assertIsInstance(coord._last_plan, ResidencyPlan)
        self.assertEqual(coord._last_plan.allowed_edges, frozenset())
        self.assertIn(bn.market.key, coord._last_plan.pinned_keys)
        self.assertIn(bn.market.key, mkts3)

    def test_coordinator_metrics_reports_per_exchange_slots_when_subscribed(self):
        bn = _inst('binance', 'TRUTH')
        by = _inst('bybit', 'TRUTH')
        coord = object.__new__(main_mod.Phase3Coordinator)
        coord.store = SimpleNamespace()
        coord._timings = {}
        coord._slow_loops = []
        coord._cold_prefetch = None
        coord.ws = SimpleNamespace(
            check_books=lambda insts, now: [object()],
            read_books=lambda insts, now: [object()],
            occupancy=lambda: {'occupied': 2},
        )
        coord.markets = {bn.market.key: bn, by.market.key: by}
        coord.eligible_count = 10
        coord._reconcile_count = 1
        coord._retire_count = 0
        coord.engine = SimpleNamespace(
            phase3_mode=3, ws_counts={}, ws_latency={},
            ws_diag_metrics=lambda: {},
        )
        coord._last_plan = ResidencyPlan(
            markets=coord.markets, classes={}, allowed_edges=frozenset(),
            pinned_keys=frozenset(), pinned_overflow=False,
            buckets={'pinned': 0, 'dex': 0, 'cex': 2, 'explore': 0},
        )
        m = coord.metrics()
        self.assertEqual(m['residency']['active_exchanges'], {'binance': 1, 'bybit': 1})


if __name__ == '__main__':
    unittest.main()
