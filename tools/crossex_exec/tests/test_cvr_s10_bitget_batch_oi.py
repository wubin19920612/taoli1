"""S10 (CROSSEX_BITGET_BATCH_OI, D6) 0/shadow/live 模式、畸形校验、时钟夹逼、单位错配熔断与 1000* 哨兵单测。"""
from decimal import Decimal
import json
import os
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from tools.crossex_exec._parse import bitget_batch_oi_mode
from tools.crossex_exec.open_interest import (
    BITGET_BATCH_OI_URL,
    OIStaleError,
    parse_bitget_batch_oi_payload,
    parse_oi,
)
from tools.crossex_exec.prewarm import (
    Prewarmer,
    effective_bitget_batch_oi_mode,
    reset_bitget_batch_oi_state,
)


def _bg_inst(raw_symbol):
    mkt = SimpleNamespace(exchange='bitget', raw_symbol=raw_symbol, key=f'bitget:{raw_symbol}')
    return SimpleNamespace(market=mkt, symbol=raw_symbol)


def _single_oi_payload(symbol, size_str, ts_sec):
    return {
        'code': '00000',
        'data': {
            'ts': str(int(ts_sec * 1000)),
            'openInterestList': [{'symbol': symbol, 'size': size_str}],
        },
    }


def _batch_oi_payload(rows, ts_sec):
    return {
        'code': '00000',
        'requestTime': int(ts_sec * 1000),
        'data': rows,
    }


class TestS10BitgetBatchOI(unittest.TestCase):
    def setUp(self):
        reset_bitget_batch_oi_state()

    def tearDown(self):
        reset_bitget_batch_oi_state()

    def test_default_disabled_and_invalid_values(self):
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop('CROSSEX_BITGET_BATCH_OI', None)
            self.assertEqual(bitget_batch_oi_mode(), '0')
        for raw, expected in (('0', '0'), ('shadow', 'shadow'), ('LIVE', 'live'), ('1', '0'), ('bogus', '0')):
            with patch.dict(os.environ, {'CROSSEX_BITGET_BATCH_OI': raw}):
                self.assertEqual(bitget_batch_oi_mode(), expected)

    def test_strict_validation_dup_keys_clock_clamp_and_single_symbol_fallback(self):
        """重复 JSON 键/坏 code 全批拒；重复 symbol/非 str/负值/时钟偏移 >90s 单符号拒且双向夹逼 min(server, recv)。"""
        now = 1700000000.0
        # 1) 重复 JSON 键整批拒
        dup_json = '{"code":"00000","code":"00000","data":[]}'
        with self.assertRaises(ValueError):
            parse_bitget_batch_oi_payload(dup_json, {'BTCUSDT'}, now)

        # 2) 非 00000 整批拒
        with self.assertRaises(ValueError):
            parse_bitget_batch_oi_payload({'code': '40001', 'data': []}, {'BTCUSDT'}, now)

        # 3) 混合合法 + 各种畸形单符号
        rows = [
            {'symbol': 'BTCUSDT', 'holdingAmount': '123.5', 'ts': str(int((now + 30) * 1000))},   # server 略超前 -> min=recv
            {'symbol': 'ETHUSDT', 'holdingAmount': '50.0', 'ts': str(int((now - 20) * 1000))},    # server 略滞后 -> min=server
            {'symbol': 'DUPUSDT', 'holdingAmount': '10', 'ts': str(int(now * 1000))},
            {'symbol': 'DUPUSDT', 'holdingAmount': '11', 'ts': str(int(now * 1000))},             # 重复 symbol -> 拒
            {'symbol': 'NEGUSDT', 'holdingAmount': '-5', 'ts': str(int(now * 1000))},             # 负值 -> 拒
            {'symbol': 'NUMUSDT', 'holdingAmount': 100.0, 'ts': str(int(now * 1000))},            # 非 str -> 拒
            {'symbol': 'USUSDT', 'holdingAmount': '1_000', 'ts': str(int(now * 1000))},           # 下划线 -> 拒
            {'symbol': 'SKEWUSDT', 'holdingAmount': '10', 'ts': str(int((now + 120) * 1000))},    # >90s -> 拒
        ]
        syms = {'BTCUSDT', 'ETHUSDT', 'DUPUSDT', 'NEGUSDT', 'NUMUSDT', 'USUSDT', 'SKEWUSDT'}
        valid, bad = parse_bitget_batch_oi_payload(_batch_oi_payload(rows, now), syms, now)
        self.assertEqual(set(valid.keys()), {'BTCUSDT', 'ETHUSDT'})
        self.assertEqual(bad, {'DUPUSDT', 'NEGUSDT', 'NUMUSDT', 'USUSDT', 'SKEWUSDT'})
        # 双向时钟夹逼精确验证
        self.assertEqual(valid['BTCUSDT'][2], Decimal(str(now)))
        self.assertEqual(valid['ETHUSDT'][2], Decimal(str(now - 20)))

        # parse_oi 对批量与单合约结果一致（unit='base', usd=qty*price）
        btc_mkt = _bg_inst('BTCUSDT').market
        p_batch = parse_oi(btc_mkt, [valid['BTCUSDT'][0]], '50000', now, received_at=now)
        p_single = parse_oi(btc_mkt, [_single_oi_payload('BTCUSDT', '123.5', now)], '50000', now)
        self.assertEqual(p_batch['usd'], p_single['usd'])
        self.assertEqual(p_batch['unit'], 'base')
        self.assertEqual(p_batch['source'], BITGET_BATCH_OI_URL)

        # 时钟偏差 >90s 在 parse_oi 直接抛 OIStaleError
        bad_skew_wrap = {'code': '00000', 'data': [{'symbol': 'BTCUSDT', 'holdingAmount': '10', 'ts': str(int((now - 95) * 1000))}]}
        with self.assertRaises(OIStaleError):
            parse_oi(btc_mkt, [bad_skew_wrap], '50000', now, received_at=now)

    def test_shadow_mode_keeps_single_source_and_locks_off_on_unit_mismatch(self):
        """shadow 模式绝不改写 live OI；正常一致 24h 后通过，遇到疑似标记价单位错配立即进程级锁回 '0'。"""
        now = [1700000000.0]
        insts = [_bg_inst('BTCUSDT'), _bg_inst('ETHUSDT'), _bg_inst('SOLUSDT')]
        batch_resp = [None]

        class _Client:
            def fetch(self, ex, url):
                if url == BITGET_BATCH_OI_URL:
                    return batch_resp[0]
                raise AssertionError(f'unexpected url {url}')

        market = SimpleNamespace(clock=lambda: now[0], client=_Client())
        warmer = Prewarmer(market, SimpleNamespace(), insts)
        # 预先写入单合约 live OI 缓存
        for sym, sz in (('BTCUSDT', '100'), ('ETHUSDT', '200'), ('SOLUSDT', '300')):
            inst = warmer.groups['bitget'][sym]
            warmer.oi[inst.market.key] = [_single_oi_payload(sym, sz, now[0])]
            warmer.oi_at[inst.market.key] = now[0]

        with patch.dict(os.environ, {'CROSSEX_BITGET_BATCH_OI': 'shadow'}):
            jobs = [j for j, _ in warmer._jobs(now[0])]
            self.assertIn(('bitget', 'oi', ''), jobs)
            # 仍然保留全部逐合约任务（shadow 不替换 live 数据源）
            self.assertIn(('bitget', 'oi', 'BTCUSDT'), jobs)

            # 第 1 次比对：与单合约一致（偏差 < 1%）
            batch_resp[0] = _batch_oi_payload([
                {'symbol': 'BTCUSDT', 'holdingAmount': '100.5', 'ts': str(int(now[0] * 1000))},
                {'symbol': 'ETHUSDT', 'holdingAmount': '199.0', 'ts': str(int(now[0] * 1000))},
                {'symbol': 'SOLUSDT', 'holdingAmount': '301.0', 'ts': str(int(now[0] * 1000))},
            ], now[0])
            warmer._fetch(('bitget', 'oi', ''))
            # live OI 仍保持单合约原结构（不是 tuple）
            self.assertIsInstance(warmer.oi['bitget:BTCUSDT'][0], dict)
            s1 = warmer.bitget_batch_shadow_summary(now=now[0] + 86500.0)
            self.assertTrue(s1['passed_24h'])
            self.assertFalse(s1['locked_off'])

            # 第 2 次比对：模拟单位错配（holdingAmount 变成美元计价，是 base 的 50 倍）-> 立即锁回 '0'！
            now[0] += 100.0
            batch_resp[0] = _batch_oi_payload([
                {'symbol': 'BTCUSDT', 'holdingAmount': '5000000', 'ts': str(int(now[0] * 1000))},
                {'symbol': 'ETHUSDT', 'holdingAmount': '400000', 'ts': str(int(now[0] * 1000))},
                {'symbol': 'SOLUSDT', 'holdingAmount': '30000', 'ts': str(int(now[0] * 1000))},
            ], now[0])
            warmer._fetch(('bitget', 'oi', ''))
            self.assertEqual(effective_bitget_batch_oi_mode(), '0')
            jobs_after_lock = [j for j, _ in warmer._jobs(now[0])]
            self.assertNotIn(('bitget', 'oi', ''), jobs_after_lock)

    def test_live_mode_supplies_oi_and_sentinel_blacklists_1000_contract_on_drift(self):
        """live 模式批量供数，首轮 3 哨兵必含 1000* 合约；偏差 >3% 自动拉黑回落逐合约。"""
        now = [1700000000.0]
        syms = ['BTCUSDT', 'ETHUSDT', 'SOLUSDT', '1000PEPEUSDT']
        insts = [_bg_inst(s) for s in syms]
        single_sizes = {'BTCUSDT': '100', 'ETHUSDT': '200', 'SOLUSDT': '300', '1000PEPEUSDT': '1000'}

        class _Client:
            def fetch(self, ex, url):
                if url == BITGET_BATCH_OI_URL:
                    return _batch_oi_payload([
                        {'symbol': 'BTCUSDT', 'holdingAmount': '100', 'ts': str(int(now[0] * 1000))},
                        {'symbol': 'ETHUSDT', 'holdingAmount': '200', 'ts': str(int(now[0] * 1000))},
                        {'symbol': 'SOLUSDT', 'holdingAmount': '300', 'ts': str(int(now[0] * 1000))},
                        # 1000PEPEUSDT 批量偏差 10%（1100 vs 1000）-> 哨兵抽检应拉黑
                        {'symbol': '1000PEPEUSDT', 'holdingAmount': '1100', 'ts': str(int(now[0] * 1000))},
                    ], now[0])
                for s in syms:
                    if f'symbol={s}' in url:
                        return _single_oi_payload(s, single_sizes[s], now[0])
                raise AssertionError(f'unexpected url {url}')

        market = SimpleNamespace(clock=lambda: now[0], client=_Client())
        warmer = Prewarmer(market, SimpleNamespace(), insts)

        with patch.dict(os.environ, {'CROSSEX_BITGET_BATCH_OI': 'live'}):
            warmer._fetch(('bitget', 'oi', ''))
            # 全部 4 个合约均已通过批量填充，interests() 校验通过
            out = warmer.interests(insts, now[0])
            self.assertEqual(len(out), 4)
            # 首轮 3 个哨兵必含 1000PEPEUSDT
            self.assertEqual(len(warmer._bitget_sentinel_due), 3)
            self.assertIn('1000PEPEUSDT', warmer._bitget_sentinel_due)

            # 执行 1000PEPEUSDT 哨兵单合约校验 -> 偏差 >3% 自动入黑名单，并用单合约值覆盖
            warmer._fetch(('bitget', 'oi', '1000PEPEUSDT'))
            self.assertIn('1000PEPEUSDT', warmer._bitget_batch_blacklist)
            self.assertIsInstance(warmer.oi['bitget:1000PEPEUSDT'][0], dict)  # 单合约 dict

            # 执行 BTCUSDT 哨兵 -> 一致不入黑名单
            warmer._fetch(('bitget', 'oi', 'BTCUSDT'))
            self.assertNotIn('BTCUSDT', warmer._bitget_batch_blacklist)

            # 第二轮批量拉取：绝不覆写黑名单 1000PEPEUSDT，且本轮仅抽检 1 个哨兵
            now[0] += 95.0
            warmer._bitget_sentinel_due.clear()
            warmer._fetch(('bitget', 'oi', ''))
            self.assertEqual(len(warmer._bitget_sentinel_due), 1)
            self.assertIsInstance(warmer.oi['bitget:1000PEPEUSDT'][0], dict)
            # live 模式下，未缺失非黑名单非哨兵的合约不再派发逐合约 OI 任务，而黑名单合约继续派发
            jobs = [j for j, _ in warmer._jobs(now[0])]
            self.assertIn(('bitget', 'oi', '1000PEPEUSDT'), jobs)

    def test_live_sentinel_unit_mismatch_locks_off_entire_batch(self):
        """红队 P2：live 哨兵检出 >10x 量级错配（如计价单位漂移）时立即整批锁回 '0'，而非仅拉黑单个合约。"""
        now = [1700000000.0]
        insts = [_bg_inst('BTCUSDT'), _bg_inst('ETHUSDT')]

        class _Client:
            def fetch(self, ex, url):
                if url == BITGET_BATCH_OI_URL:
                    return _batch_oi_payload([
                        {'symbol': 'BTCUSDT', 'holdingAmount': '5000000', 'ts': str(int(now[0] * 1000))},
                        {'symbol': 'ETHUSDT', 'holdingAmount': '400000', 'ts': str(int(now[0] * 1000))},
                    ], now[0])
                return _single_oi_payload('BTCUSDT', '100', now[0])

        market = SimpleNamespace(clock=lambda: now[0], client=_Client())
        warmer = Prewarmer(market, SimpleNamespace(), insts)
        with patch.dict(os.environ, {'CROSSEX_BITGET_BATCH_OI': 'live'}):
            warmer._fetch(('bitget', 'oi', ''))
            self.assertIn('bitget:ETHUSDT', warmer.oi)
            warmer._bitget_sentinel_due.add('BTCUSDT')
            warmer._fetch(('bitget', 'oi', 'BTCUSDT'))
            self.assertEqual(effective_bitget_batch_oi_mode(), '0')
            # 错单位锁死后，未抽检到的其他批量来源 Bitget OI 必须立即清除并触发单合约重拉
            self.assertNotIn('bitget:ETHUSDT', warmer.oi)
            self.assertEqual(warmer.due.get(('bitget', 'oi', 'ETHUSDT')), 0)


if __name__ == '__main__':
    unittest.main()
