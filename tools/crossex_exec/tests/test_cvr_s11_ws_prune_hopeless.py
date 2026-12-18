"""S11 (CROSSEX_WS_PRUNE_HOPELESS) 2-CEX/2-CEX+aster 必败剪枝、理论可开单不变量与 active_pinned 豁免单测。"""
import os
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from tools.crossex_exec._parse import ws_prune_hopeless_enabled
from tools.crossex_exec.ws_residency import DEX_VENUES, ResidencyPlanner


def _mk_inst(base, ex, raw_symbol=None, quote='USDT', tick='0.001'):
    raw = raw_symbol or f'{base}{quote}'
    mkt = SimpleNamespace(exchange=ex, raw_symbol=raw, key=f'{ex}|{raw}')
    spec = SimpleNamespace(quote=quote, contract_size='1')
    return SimpleNamespace(base=base, market=mkt, spec=spec, tick=tick, price_grid_kind=None)


def _mk_quotes(groups, mid=10.0, volume=5_000_000.0):
    q = {}
    for _, grp in groups:
        for i in grp:
            q[i.market.key] = {'mid': str(mid), 'volume': str(volume)}
    return q


def _theoretical_openable_identities(groups, *, min_venues=3, excluded_exchanges=frozenset(), dex_live=frozenset()):
    """按扫描端 min_venues / cex_only 口径计算理论可开单币组集合。"""
    openable = set()
    for ident, grp in groups:
        cex_venues = {i.market.exchange for i in grp if i.market.exchange not in DEX_VENUES}
        live_dex = {
            i.market.exchange for i in grp
            if i.market.exchange in DEX_VENUES
            and i.market.exchange not in excluded_exchanges
            and i.market.exchange in dex_live
        }
        non_excl_cex = {ex for ex in cex_venues if ex not in excluded_exchanges}
        # 1) 纯 CEX 可开单：cex 交易所数 >= min_venues 且至少 2 个非排除 CEX
        if len(cex_venues) >= min_venues and len(non_excl_cex) >= 2:
            openable.add(ident)
        # 2) DEX + CEX 可开单：至少 1 个 live DEX 且总非排除所数 >= min_venues（含至少 1 个 CEX）
        if live_dex and non_excl_cex and (len(live_dex) + len(cex_venues)) >= min_venues:
            openable.add(ident)
    return openable


class TestS11WsPruneHopeless(unittest.TestCase):
    def test_default_disabled(self):
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop('CROSSEX_WS_PRUNE_HOPELESS', None)
            self.assertFalse(ws_prune_hopeless_enabled())

    def test_prunes_2cex_and_2cex_excluded_aster_while_preserving_openable_set_invariant(self):
        """S11='1' 禁止 2-CEX 及 2-CEX+excluded-aster 进入候选桶；理论可开单集合剔除前后完全相等。"""
        groups = [
            ('TAKE', (_mk_inst('TAKE', 'binance'), _mk_inst('TAKE', 'bitget'))),
            ('MNT', (_mk_inst('MNT', 'binance'), _mk_inst('MNT', 'bybit'), _mk_inst('MNT', 'aster'))),
            ('HYPE', (_mk_inst('HYPE', 'binance'), _mk_inst('HYPE', 'okx'), _mk_inst('HYPE', 'hyperliquid'))),
            ('BTC', (_mk_inst('BTC', 'binance'), _mk_inst('BTC', 'okx'), _mk_inst('BTC', 'bybit'))),
            ('ETH', (_mk_inst('ETH', 'binance'), _mk_inst('ETH', 'okx'), _mk_inst('ETH', 'bybit'), _mk_inst('ETH', 'gate'))),
        ]
        quotes = _mk_quotes(groups)
        excluded = frozenset(('aster',))
        dex_live = frozenset(('hyperliquid',))

        # 开关 '0'（基线）：2-CEX 和 2-CEX+aster 均会占槽
        with patch.dict(os.environ, {'CROSSEX_WS_PRUNE_HOPELESS': '0'}):
            p0 = ResidencyPlanner(capacity=64).plan(
                groups, quotes, now=1000.0, excluded_exchanges=excluded, dex_live_exchanges=dex_live
            )
            ids0 = set(p0.classes.values())
            self.assertIn('TAKE', ids0)
            self.assertIn('MNT', ids0)

        # 开关 '1'（S11）：TAKE/MNT 必败包被彻底剔除，HYPE(live DEX)/BTC/ETH 全部保留
        with patch.dict(os.environ, {'CROSSEX_WS_PRUNE_HOPELESS': '1'}):
            p1 = ResidencyPlanner(capacity=64).plan(
                groups, quotes, now=1000.0, excluded_exchanges=excluded, dex_live_exchanges=dex_live
            )
            ids1 = set(p1.classes.values())
            self.assertNotIn('TAKE', ids1)
            self.assertNotIn('MNT', ids1)
            self.assertEqual(ids1, {'HYPE', 'BTC', 'ETH'})

        # 不变量校验：在充足容量下，剔除前后与理论可开单集合的交集 100% 严格相等
        openable = _theoretical_openable_identities(groups, min_venues=3, excluded_exchanges=excluded, dex_live=dex_live)
        self.assertEqual(ids0 & openable, openable)
        self.assertEqual(ids1 & openable, openable)
        self.assertEqual(ids1, openable)

    def test_active_pinned_step0_unconditionally_exempt_and_resident_retires_on_enable(self):
        """active_pinned 腿在 Step 0 无条件豁免；非 pinned 的原驻留 2-CEX 必败组在开 S11 后立即退役释槽。"""
        take_bn = _mk_inst('TAKE', 'binance')
        take_bg = _mk_inst('TAKE', 'bitget')
        mnt_bn = _mk_inst('MNT', 'binance')
        mnt_bb = _mk_inst('MNT', 'bybit')
        btc_grp = (_mk_inst('BTC', 'binance'), _mk_inst('BTC', 'okx'), _mk_inst('BTC', 'bybit'))
        groups = [
            ('TAKE', (take_bn, take_bg)),
            ('MNT', (mnt_bn, mnt_bb)),
            ('BTC', btc_grp),
        ]
        quotes = _mk_quotes(groups)
        planner = ResidencyPlanner(capacity=32)

        # 第 1 轮（S11='0'）：TAKE 与 MNT 成为驻留组
        with patch.dict(os.environ, {'CROSSEX_WS_PRUNE_HOPELESS': '0'}):
            plan0 = planner.plan(groups, quotes, now=1000.0)
            self.assertIn('TAKE', set(plan0.classes.values()))
            self.assertIn('MNT', set(plan0.classes.values()))

        # 第 2 轮（S11='1'，仅过了 10s < 15m 锁包期）：
        # TAKE 有持仓被 pin -> Step 0 必须无条件豁免保留；MNT 无 pin -> 立即退役释槽
        with patch.dict(os.environ, {'CROSSEX_WS_PRUNE_HOPELESS': '1'}):
            plan1 = planner.plan(
                groups, quotes,
                pinned_keys=(take_bn.market.key, take_bg.market.key),
                pinned_instruments={take_bn.market.key: take_bn, take_bg.market.key: take_bg},
                now=1010.0,
            )
            self.assertIn(take_bn.market.key, plan1.markets)
            self.assertIn(take_bg.market.key, plan1.markets)
            self.assertIn(take_bn.market.key, plan1.pinned_keys)
            self.assertNotIn('MNT', set(plan1.classes.values()))
            self.assertIn('BTC', set(plan1.classes.values()))


if __name__ == '__main__':
    unittest.main()
