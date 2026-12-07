"""OptU 实盘稳定性与止损三合一专项回归测试（纯 unittest，兼容 Windows 3.12 与 Ubuntu 3.10）。"""
import json
import sqlite3
import tempfile
import threading
import time
import unittest
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from tools.crossex_exec.__main__ import Phase3Coordinator
from tools.crossex_exec.adapters import checked_status
from tools.crossex_exec.baseline import (
    INSTRUMENT_COOLDOWN_ESCALATION_SECONDS,
    INSTRUMENT_COOLDOWN_HARD_CAP_SECONDS,
    INSTRUMENT_COOLDOWN_HISTORY_SECONDS,
    INSTRUMENT_COOLDOWN_MISSING,
    active_instrument_cooldown_keys,
    classify_opening_rejection_order,
    derive_instrument_cooldowns,
    instrument_cooldown_active,
    is_opening_rejection_order,
    normalize_stored_instrument_cooldowns,
)
from tools.crossex_exec.engine import Engine
from tools.crossex_exec.execution import Executor
from tools.crossex_exec.maker import quote_maker, select_hedge_price
from tools.crossex_exec.policy import Instrument
from tools.crossex_exec.rejection import zero_rejection
from tools.crossex_exec.storage import Store
from tools.crossex_exec.transport import APIError, Transport
from tools.crossex_exec.ws_residency import ResidencyPlanner
from tools.fill_sim.core import Book, Market, Spec, dec

from round15_simulator import ProgramWorld
from test_exec import intent as base_intent, setUpModule, tearDownModule

WP2_NOW = 172800 + 18000


class _VenueTape:
    def __init__(self, world):
        self.world = world
        self.order = None
        self.cancelled = self.bounce = self.reject = False
        self.venue = world.venues[0]
        self.place_original = self.venue.place
        self.venue.place = self.place
        self.detail_original = self.venue.detail
        self.venue.detail = self.detail
        self.venue.cancel = self.cancel

    def place(self, order, before_send):
        if order.get('role') != 'maker_open':
            return self.place_original(order, before_send)
        before_send()
        before_send.on_send()
        self.order = order.copy()
        if self.reject:
            error = APIError('rejected')
            error.post_only_cancelled = self.bounce
            raise error
        return order['cid']

    def match(self, quantity):
        row = dict(self.order, quantity=str(quantity))
        if row['cid'] not in self.venue.orders:
            self.place_original(row, lambda: None)
        else:
            data = self.venue.orders[row['cid']]
            self.venue.quantity += dec(quantity)
            data.update(filled=str(dec(data['filled']) + dec(quantity)), at=self.world.now)

    def detail(self, order, deadline=None):
        if order.get('role') != 'maker_open':
            return self.detail_original(order, deadline)
        filled = self.venue.orders.get(order['cid'], {}).get('filled', '0')
        return dict(oid=order['cid'], filled=filled, average_price='100', rejected=False,
                    venue_state='CANCELLED' if self.cancelled or self.bounce else 'OPEN',
                    terminal=self.cancelled or self.bounce, post_only_cancelled=self.bounce)

    def cancel(self, order):
        self.cancelled = True


def _make_desk(tmp_dir):
    world = ProgramWorld(path=Path(tmp_dir) / 'desk.db')
    world.prices = world.entry_prices = [dec(100), dec('100.31')]
    world.instruments[1].spec = replace(world.instruments[1].spec, min_notional='3')
    world.market.books = lambda instruments: [
        Book([[str(world.prices[n]), '20']], [[str(world.prices[n] + dec('.08')), '20']], world.now, world.now)
        for inst in instruments for n in [int(inst.market.exchange == 'bitget')]
    ]
    world.engine.settings.update(dict(maker_enabled=1, convergence_fraction=.7), source='admin_api')
    world.advance()
    world.accounts.maker_fee_snapshots = {
        world.instruments[0].market.key: SimpleNamespace(rate='0', captured_at=world.now)
    }
    world.engine.executor.confirm_timeout = 2
    world.tape = _VenueTape(world)
    return world


def _reserve(world):
    world.open()
    pairs = list(world.store.iter_pairs())
    assert pairs
    return pairs[-1]


def _step(world, pair, dt=0.3):
    world.now += dt
    world.engine.step_maker()
    return world.store.get_pair(pair['id'])


def _inst(exchange, base, raw_symbol=None, quote='USDT', tick='0.0001', qty_step='1', min_qty='1', min_notional='5'):
    raw = raw_symbol or f'{base}{quote}'
    symbol = f'{exchange.upper()}_FUTURE_{base}_{quote}'
    return Instrument(
        market=Market(exchange, 'future', raw),
        spec=Spec(base=base, quote=quote, contract_size='1', qty_step=qty_step,
                  min_qty=min_qty, min_notional=min_notional, max_qty='100000'),
        symbol=symbol,
        tick=tick,
    )


def _rejected_order(cid, exchange='aster', base='BTW', raw='BTWUSDT', *,
                    state='TERMINAL', rejected=True, reduce_only=False, role='maker_open',
                    post_only_cancelled=None, filled='0', code='-5018', reason='max notional',
                    at=1796649335.0):
    inst = _inst(exchange, base, raw)
    row = dict(
        cid=cid,
        pair_id='pair-' + cid,
        leg=0,
        instrument=inst.dump(),
        side='buy',
        position_side='long',
        quantity='7',
        price='1.91',
        reduce_only=reduce_only,
        role=role,
        time_in_force='POC' if role == 'maker_open' else 'IOC',
        created_at=at - 0.2,
        sent_persisted_ms=(at - 0.1) * 1000.0,
        sent_ms=(at - 0.05) * 1000.0,
        terminal_ms=at * 1000.0,
        state=state,
        filled=filled,
        oid='2241206775988480' if state == 'TERMINAL' else None,
        accounting_pending=False,
        rejected=rejected,
    )
    if post_only_cancelled is not None:
        row['post_only_cancelled'] = post_only_cancelled
    if code is not None:
        row['venue_reject_code'] = code
    if reason is not None:
        row['venue_reject_reason'] = reason
    return row


class OptURejectionAndCooldownTests(unittest.TestCase):
    def test_checked_status_extracts_sanitized_aster_5018_and_preserves_poc_cancel(self):
        order = _rejected_order('ce-btw-1', code=None, reason=None)
        order.pop('oid', None)
        # 实盘真实返回：Aster -5018 含非 ASCII 弯引号，必须保留 rejected=True 且绝不伪造 post_only_cancelled
        raw = {
            'order_id': '2241206775988480',
            'text': 'ce-btw-1',
            'symbol': 'ASTER_FUTURE_BTW_USDT',
            'state': 'REJECT',
            'executed_qty': '0',
            'reason': '{"code":-5018,"msg":"You\u2019ve reached the maximum notional value limit for this symbol. You can still reduce or close your position."}',
        }
        status = checked_status(raw, order, gate=True)
        self.assertTrue(status['terminal'])
        self.assertTrue(status['rejected'])
        self.assertIsNone(status.get('post_only_cancelled'))
        self.assertEqual(status['venue_reject_code'], '-5018')
        self.assertIn("You've reached the maximum notional", status['venue_reject_reason'])
        self.assertTrue(status['venue_reject_reason'].isascii())
        self.assertLessEqual(len(status['venue_reject_reason']), 160)

        # 脏 reason / 不可 JSON 化对象：仅丢弃诊断，绝不丢弃终态 REJECT
        dirty = dict(raw, reason=['unhandled', object()])
        status_dirty = checked_status(dirty, order, gate=True)
        self.assertTrue(status_dirty['terminal'])
        self.assertTrue(status_dirty['rejected'])
        self.assertNotIn('venue_reject_code', status_dirty)
        self.assertNotIn('venue_reject_reason', status_dirty)

        # code 字段命中脱敏敏感词时必须丢弃 venue_reject_code，但保留终态 REJECT
        from tools.crossex_exec.transport import REDACTOR
        REDACTOR.register('tok_secret_999')
        sec_raw = dict(raw, reason='{"code":"tok_secret_999","msg":"err tok_secret_999"}')
        st_sec = checked_status(sec_raw, order, gate=True)
        self.assertTrue(st_sec['terminal'])
        self.assertTrue(st_sec['rejected'])
        self.assertNotIn('venue_reject_code', st_sec)
        self.assertNotIn('tok_secret_999', st_sec.get('venue_reject_reason', ''))

        # 重复 JSON code 键（-5018 在前、其他码在后）：绝不被后值覆盖而降级为 1h 冷却
        dup_code_raw = dict(raw, reason='{"code":"-5018","code":"0","msg":"max notional"}')
        st_dup = checked_status(dup_code_raw, order, gate=True)
        self.assertEqual(st_dup['venue_reject_code'], '-5018')

        # 正常 POC 撤单（CANCELLED 或 finish_as=POC）：必须判 post_only_cancelled=True 且无拒因
        poc_cancel = dict(raw, state='CANCELLED', reason='')
        st_poc = checked_status(poc_cancel, order, gate=True)
        self.assertTrue(st_poc['post_only_cancelled'])
        self.assertFalse(st_poc['rejected'])
        self.assertNotIn('venue_reject_code', st_poc)

        # 标量 reason="-5018" 与整数 reason=-5018 也必须提取出 venue_reject_code='-5018'
        for scalar_reason in ('-5018', -5018):
            st_sc = checked_status(dict(raw, reason=scalar_reason), order, gate=True)
            self.assertTrue(st_sc['terminal'])
            self.assertTrue(st_sc['rejected'])
            self.assertEqual(st_sc.get('venue_reject_code'), '-5018')
            self.assertEqual(st_sc.get('venue_reject_reason'), '-5018')

    def test_store_save_order_atomic_idempotent_cooldown_escalation_and_allowlist(self):
        with tempfile.TemporaryDirectory() as tmp:
            with Store(Path(tmp) / 'cd.db') as store:
                t0 = 1796649335.0
                # 1) Aster + -5018 落盘后直接从 orders 派生 6h 冷却（save_order 本身零冷却副作用）
                o1 = _rejected_order('ce-a1', at=t0, code='-5018')
                store.save_order(o1, 'TERMINAL')
                cds = store.instrument_cooldowns()
                entry = cds['aster|future|BTWUSDT']
                self.assertEqual(entry['hits'], 1)
                self.assertEqual(entry['code'], '-5018')
                self.assertAlmostEqual(entry['until'], t0 + INSTRUMENT_COOLDOWN_HARD_CAP_SECONDS[0], places=3)

                # 2) 同一 cid 重复落盘（如 FILLS 或恢复重放）严格幂等（orders.cid 主键去重），不升档
                store.save_order(dict(o1, fee='0', trade_ids=[]), 'FILLS')
                entry_again = store.instrument_cooldowns()['aster|future|BTWUSDT']
                self.assertEqual(entry_again['hits'], 1)
                self.assertAlmostEqual(entry_again['until'], t0 + INSTRUMENT_COOLDOWN_HARD_CAP_SECONDS[0], places=3)

                # 3) 24h 内另一独立 cid 再次命中 Aster -5018 升档至 24h
                t1 = t0 + 300.0
                store.save_order(_rejected_order('ce-a2', at=t1, code='-5018'), 'TERMINAL')
                entry2 = store.instrument_cooldowns()['aster|future|BTWUSDT']
                self.assertEqual(entry2['hits'], 2)
                self.assertAlmostEqual(entry2['until'], t1 + INSTRUMENT_COOLDOWN_HARD_CAP_SECONDS[1], places=3)

                # 4) 两套阶梯独立累计：Aster 先普通拒单，随后首次 -5018 必须走 6h（绝不跳 24h）
                store.save_order(_rejected_order('ce-sep1', exchange='aster', base='SEP', raw='SEPUSDT', at=t0, code='-2019'), 'TERMINAL')
                sep1 = store.instrument_cooldowns()['aster|future|SEPUSDT']
                self.assertEqual(sep1['default_hits'], 1)
                self.assertEqual(sep1['hard_hits'], 0)
                self.assertAlmostEqual(sep1['until'], t0 + INSTRUMENT_COOLDOWN_ESCALATION_SECONDS[0], places=3)
                store.save_order(_rejected_order('ce-sep2', exchange='aster', base='SEP', raw='SEPUSDT', at=t0 + 10.0, code='-5018'), 'TERMINAL')
                sep2 = store.instrument_cooldowns()['aster|future|SEPUSDT']
                self.assertEqual(sep2['default_hits'], 1)
                self.assertEqual(sep2['hard_hits'], 1)
                self.assertAlmostEqual(sep2['until'], t0 + 10.0 + INSTRUMENT_COOLDOWN_HARD_CAP_SECONDS[0], places=3)

                # 4b) 超过 8 个不同 cid 后重存首单仍严格去重
                for n in range(10):
                    store.save_order(_rejected_order(f'ce-many-{n}', exchange='binance', base='DEDUP', raw='DEDUPUSDT', at=t0 + n, code='-2019'), 'TERMINAL')
                before_replay = store.instrument_cooldowns()['binance|future|DEDUPUSDT']
                self.assertEqual(before_replay['default_hits'], 10)
                store.save_order(_rejected_order('ce-many-0', exchange='binance', base='DEDUP', raw='DEDUPUSDT', at=t0 + 20, code='-2019'), 'FILLS')
                after_replay = store.instrument_cooldowns()['binance|future|DEDUPUSDT']
                self.assertEqual(after_replay['default_hits'], 10)

                # 4c) 非 Aster 即使带 -5018 也仅走默认 1h -> 4h -> 12h（严格仅认实证 Aster + -5018）
                store.save_order(_rejected_order('ce-b1', exchange='binance', at=t0, code='-5018'), 'TERMINAL')
                bn1 = store.instrument_cooldowns()['binance|future|BTWUSDT']
                self.assertAlmostEqual(bn1['until'], t0 + INSTRUMENT_COOLDOWN_ESCALATION_SECONDS[0], places=3)
                t_after_1h = t0 + 3700.0
                self.assertFalse(instrument_cooldown_active(store.instrument_cooldowns(), 'binance|future|BTWUSDT', t_after_1h))
                store.save_order(_rejected_order('ce-b2', exchange='binance', at=t_after_1h, code='-5018'), 'TERMINAL')
                bn2 = store.instrument_cooldowns()['binance|future|BTWUSDT']
                self.assertEqual(bn2['default_hits'], 2)
                self.assertAlmostEqual(bn2['until'], t_after_1h + INSTRUMENT_COOLDOWN_ESCALATION_SECONDS[1], places=3)

                # 5) 白名单排除：减仓单 / hedge_open / 异步及同步 POC 撤单 / 有成交 / UNKNOWN 均不得触发冷却也不触发 fail-closed
                sync_poc = _rejected_order(
                    'ce-ex3-sync', base='SUI', raw='SUIUSDT', state='REJECTED',
                    post_only_cancelled=True, rejected=False, at=t0,
                )
                sync_poc.pop('rejected', None)  # 与 execution.py 同步 placement POC 撤单落盘形态一致
                for bad in (
                    _rejected_order('ce-ex1', base='ETH', raw='ETHUSDT', reduce_only=True, role=None, at=t0),
                    _rejected_order('ce-ex2', base='SOL', raw='SOLUSDT', reduce_only=False, role='hedge_open', at=t0),
                    _rejected_order('ce-ex3', base='DOGE', raw='DOGEUSDT', post_only_cancelled=True, rejected=False, at=t0),
                    sync_poc,
                    _rejected_order('ce-ex4', base='XRP', raw='XRPUSDT', filled='1', at=t0),
                    _rejected_order('ce-ex5', base='ADA', raw='ADAUSDT', state='UNKNOWN', rejected=False, at=t0),
                ):
                    store.save_order(bad, 'TERMINAL')
                cds_after = store.instrument_cooldowns()
                self.assertIsInstance(cds_after, dict)
                for k in ('aster|future|ETHUSDT', 'aster|future|SOLUSDT',
                          'aster|future|DOGEUSDT', 'aster|future|SUIUSDT',
                          'aster|future|XRPUSDT', 'aster|future|ADAUSDT'):
                    self.assertNotIn(k, cds_after)
                # 矛盾标记（IOC 却带 post_only_cancelled，或 TERMINAL+POC 缺 rejected，或 rejected=True/1 同时 post_only_cancelled=True）绝不被误排除
                self.assertEqual(
                    classify_opening_rejection_order(dict(sync_poc, time_in_force='IOC')),
                    'confirmed_reject',
                )
                self.assertEqual(
                    classify_opening_rejection_order(dict(sync_poc, rejected=True)),
                    'confirmed_reject',
                )
                self.assertEqual(
                    classify_opening_rejection_order(dict(sync_poc, state='TERMINAL', rejected=1)),
                    'insufficient',
                )
                self.assertEqual(
                    classify_opening_rejection_order(dict(sync_poc, state='TERMINAL')),
                    'insufficient',
                )
                self.assertEqual(
                    classify_opening_rejection_order({
                        k: v for k, v in _rejected_order('ce-miss-rej-filled', base='BAD', raw='BADUSDT', at=t0, filled='1').items()
                        if k != 'rejected'
                    }),
                    'insufficient',
                )

                # 6) 乱序排列严格等价（0/12/25h 与 0/25/12h 双轨结果完全一致）及每 18h 跨 45 天持续拒单保持最高档
                for track_label, exch, code_val, expected_dur in (
                    ('default', 'binance', '-2019', INSTRUMENT_COOLDOWN_ESCALATION_SECONDS[2]),
                    ('hard', 'aster', '-5018', INSTRUMENT_COOLDOWN_HARD_CAP_SECONDS[1]),
                ):
                    results = {}
                    for perm_name, hours in (('ordered_0_12_25', (0, 12, 25)), ('ooo_0_25_12', (0, 25, 12))):
                        rows = [
                            (f'ce-p-{track_label}-{perm_name}-{i}', _rejected_order(
                                f'ce-p-{track_label}-{perm_name}-{i}',
                                exchange=exch, base='PERM', raw='PERMUSDT',
                                at=t0 + hr * 3600.0, code=code_val,
                            ))
                            for i, hr in enumerate(hours)
                        ]
                        results[perm_name] = derive_instrument_cooldowns(rows)[f'{exch}|future|PERMUSDT']
                    self.assertAlmostEqual(results['ordered_0_12_25']['until'], t0 + 25 * 3600.0 + expected_dur, places=3)
                    self.assertAlmostEqual(results['ooo_0_25_12']['until'], results['ordered_0_12_25']['until'], places=3)
                    self.assertEqual(results['ooo_0_25_12']['hits'], results['ordered_0_12_25']['hits'])
                rows_18h = [
                    (f'ce-18h-{step}', _rejected_order(
                        f'ce-18h-{step}', exchange='binance', base='CAD', raw='CADUSDT',
                        at=t0 + step * 18 * 3600.0, code='-2019',
                    ))
                    for step in range(60)
                ]
                cad_entry = derive_instrument_cooldowns(rows_18h)['binance|future|CADUSDT']
                self.assertAlmostEqual(cad_entry['until'], t0 + 59 * 18 * 3600.0 + INSTRUMENT_COOLDOWN_ESCALATION_SECONDS[2], places=3)

                # 7) 异常/不可核实拒单（缺失 filled / 未知或非哈希 role / 纯空格 raw_symbol / 非 dict instrument / 缺时间 / CID 不一致）：
                #    save_order 永不因冷却逻辑崩溃或回滚终态，但派生冷却表立即 fail-closed 返回 False，直至原单核实纠正
                missing_filled = _rejected_order('ce-bad-case', base='BAD', raw='BADUSDT', at=t0, state='REJECTED')
                missing_filled.pop('filled')
                self.assertEqual(classify_opening_rejection_order(missing_filled), 'insufficient')
                self.assertFalse(is_opening_rejection_order(missing_filled))
                for variant in (
                    missing_filled,
                    dict(_rejected_order('ce-bad-case', base='BAD', raw='BADUSDT', at=t0), role=''),
                    dict(_rejected_order('ce-bad-case', base='BAD', raw='BADUSDT', at=t0), role='maker_opne'),
                    dict(_rejected_order('ce-bad-case', base='BAD', raw='BADUSDT', at=t0), role=['maker_open']),
                    dict(_rejected_order('ce-bad-case', base='BAD', raw='BADUSDT', at=t0), instrument='not-a-dict'),
                    _rejected_order('ce-bad-case', base='BAD', raw='   ', at=t0),
                    # 仅缺失 terminal_ms（即使保留 sent_ms/created_at）也绝不回退发送时间，必须 fail-closed
                    {k: v for k, v in _rejected_order('ce-bad-case', base='BAD', raw='BADUSDT', at=t0).items()
                     if k != 'terminal_ms'},
                    # terminal_ms 误存为秒值（< sent_ms / sent_persisted_ms / created_at*1000）绝不当作 1970 失效，必须 fail-closed
                    dict(_rejected_order('ce-bad-case', base='BAD', raw='BADUSDT', at=t0), terminal_ms=t0),
                    # sent_ms 损坏时也必须 fail-closed，绝不盲信
                    dict(_rejected_order('ce-bad-case', base='BAD', raw='BADUSDT', at=t0), sent_ms='corrupt'),
                    # TERMINAL 且零成交开仓单缺失 rejected / rejected=None / rejected=0，或 rejected=False 却 filled=-1 / 'bad' 均必须 fail-closed
                    {k: v for k, v in _rejected_order('ce-bad-case', base='BAD', raw='BADUSDT', at=t0).items()
                     if k != 'rejected'},
                    dict(_rejected_order('ce-bad-case', base='BAD', raw='BADUSDT', at=t0), rejected=None),
                    dict(_rejected_order('ce-bad-case', base='BAD', raw='BADUSDT', at=t0), rejected=0),
                    dict(_rejected_order('ce-bad-case', base='BAD', raw='BADUSDT', at=t0), rejected=False, filled=-1),
                    dict(_rejected_order('ce-bad-case', base='BAD', raw='BADUSDT', at=t0), rejected=False, filled='-1'),
                    dict(_rejected_order('ce-bad-case', base='BAD', raw='BADUSDT', at=t0), rejected=False, filled='bad'),
                    # TERMINAL + rejected=False 却缺失 filled 键（SQL 三值逻辑 NULL 保护）必须被命中并 fail-closed
                    {k: v for k, v in _rejected_order('ce-bad-case', base='BAD', raw='BADUSDT', at=t0, rejected=False).items()
                     if k != 'filled'},
                    # POC 撤单携带显式 rejected=None 或 rejected=1 必须 fail-closed
                    dict(_rejected_order('ce-bad-case', base='BAD', raw='BADUSDT', at=t0), post_only_cancelled=True, rejected=1),
                    dict(_rejected_order('ce-bad-case', base='BAD', raw='BADUSDT', at=t0, state='REJECTED'), post_only_cancelled=True, rejected=None),
                    # 损坏 state + 非布尔 rejected 即使 filled='1' 也必须 fail-closed
                    dict(_rejected_order('ce-bad-case', base='BAD', raw='BADUSDT', at=t0, state='BROKEN', filled='1'), rejected=1),
                    # 含 NUL 字节的损坏 filled 字符串（SQLite GLOB 截断绕过防御）必须被捕获并 fail-closed
                    dict(_rejected_order('ce-bad-case', base='BAD', raw='BADUSDT', at=t0, rejected=False), filled='0\x00bad'),
                    # 缺本地时间戳和 rejected，但已有 ack_ms / venue_state='REJECTED' 的 TERMINAL 零成交开仓单必须 fail-closed
                    {k: v for k, v in _rejected_order('ce-bad-case', base='BAD', raw='BADUSDT', at=t0).items()
                     if k not in ('rejected', 'sent_persisted_ms', 'sent_ms', 'terminal_ms')} | {'ack_ms': t0 * 1000.0, 'venue_state': 'REJECTED'},
                    # 仅有 oid 与 vwap='0' 且缺 rejected 的零成交 TERMINAL 单也必须 fail-closed（零豁免后门）
                    {k: v for k, v in _rejected_order('ce-bad-case', base='BAD', raw='BADUSDT', at=t0).items()
                     if k not in ('rejected', 'sent_persisted_ms', 'sent_ms', 'terminal_ms')} | {'vwap': '0'},
                ):
                    store.save_order(variant, 'TERMINAL')
                    self.assertIsNotNone(store.order('ce-bad-case'))
                    self.assertIs(store.instrument_cooldowns(), False)
                # 重复 JSON 键（"state":"SENT","state":"REJECTED"）必须触发严格 JSON 解析报错并 fail-closed，且结果按当前版本缓存绝不反复全表重扫
                dup_json = '{"cid":"ce-bad-case","state":"SENT","state":"REJECTED","filled":"0","reduce_only":false}'
                store.db.execute("INSERT OR REPLACE INTO orders(cid,value) VALUES (?,?)", ('ce-bad-case', dup_json))
                self.assertIs(store.instrument_cooldowns(), False)
                with patch.object(store, '_inst_cd_fetch_raw', side_effect=AssertionError('must hit cached False on unchanged corrupt DB')):
                    self.assertIs(store.instrument_cooldowns(), False)
                    self.assertIsNone(store.active_instrument_cooldown_keys(t0))
                # 行键 CID 与订单 JSON 内 CID 不一致时也必须 fail-closed
                store.db.execute(
                    "INSERT OR REPLACE INTO orders(cid,value) VALUES (?,?)",
                    ('ce-bad-case', json.dumps(_rejected_order('ce-other-cid', base='BAD', raw='BADUSDT', at=t0))),
                )
                self.assertIs(store.instrument_cooldowns(), False)
                # 核实纠正为已成交非拒单后，立即自动恢复健康字典
                store.save_order(_rejected_order('ce-bad-case', base='BAD', raw='BADUSDT', at=t0, filled='1', rejected=False), 'FILLS')
                self.assertIsInstance(store.instrument_cooldowns(), dict)

                # 8) 手动 meta 覆盖与损坏保护：单条 until 损坏/10**400 永久禁开；原始 JSON 损坏 / 显式 null / 非 dict 全表 fail-closed 且不阻断 save_order
                store.set_meta('instrument_cooldowns', {
                    'aster|future|BADUUSDT': {'until': 'not-a-number', 'hits': 1},
                    'aster|future|HUGEUSDT': {'until': 10 ** 400, 'hits': 1},
                })
                cds_manual = store.instrument_cooldowns()
                self.assertIsInstance(cds_manual, dict)
                self.assertTrue(instrument_cooldown_active(cds_manual, 'aster|future|BADUUSDT', t0 + 999999))
                self.assertTrue(instrument_cooldown_active(cds_manual, 'aster|future|HUGEUSDT', t0))
                # 原始 meta JSON 损坏时 save_order 绝不回滚终态，冷却表返回 False
                store.db.execute("INSERT OR REPLACE INTO meta(key,value) VALUES ('instrument_cooldowns', '{invalid_json')")
                store.save_order(_rejected_order('ce-jsonerr-1', base='JERR', raw='JERRUSDT', at=t0, code='-5018'), 'TERMINAL')
                self.assertIsNotNone(store.order('ce-jsonerr-1'))
                self.assertIs(store.instrument_cooldowns(), False)
                # 修复 meta 后之前落盘的 ce-jsonerr-1 自动出现在派生冷却表中（无需人工补记）
                store.set_meta('instrument_cooldowns', {})
                cds_recovered = store.instrument_cooldowns()
                self.assertIsInstance(cds_recovered, dict)
                self.assertAlmostEqual(
                    cds_recovered['aster|future|JERRUSDT']['until'],
                    t0 + INSTRUMENT_COOLDOWN_HARD_CAP_SECONDS[0], places=3,
                )
                store.set_meta('instrument_cooldowns', None)
                self.assertIs(normalize_stored_instrument_cooldowns(None), False)
                self.assertIs(store.instrument_cooldowns(), False)
                # 人工覆盖键拼错（如 futures 而非 future）必须整表 fail-closed 返回 False，绝不静默失效
                bad_key_table = {'aster|futures|BTCUSDT': {'until': t0 + 3600}}
                self.assertIs(normalize_stored_instrument_cooldowns(bad_key_table), False)
                store.set_meta('instrument_cooldowns', bad_key_table)
                self.assertIs(store.instrument_cooldowns(), False)
                self.assertIsNone(active_instrument_cooldown_keys(bad_key_table, t0))
                store.set_meta('instrument_cooldowns', 'corrupted-meta')
                self.assertIs(store.instrument_cooldowns(), False)
                self.assertIsNone(active_instrument_cooldown_keys('corrupted-meta', t0))

    def test_store_instrument_cooldowns_cache_offlock_and_cross_conn_invalidation(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / 'cache_cd.db'
            t0 = 1796649335.0
            with Store(db_path) as store:
                store.save_order(_rejected_order('ce-c1', at=t0, code='-5018'), 'TERMINAL')
                # 1) 首次读取后缓存命中；高频读取与无关表写入（event / meta / baseline_samples）绝不重复解码或重放
                with patch('tools.crossex_exec.storage.derive_instrument_cooldowns', wraps=derive_instrument_cooldowns) as spied:
                    r1 = store.instrument_cooldowns()
                    self.assertEqual(spied.call_count, 1)
                    self.assertIn('aster|future|BTWUSDT', r1)
                    r2 = store.instrument_cooldowns()
                    self.assertEqual(spied.call_count, 1)
                    self.assertEqual(r2, r1)
                    # 背景事件 / 非冷却 meta / baseline_samples 写入均不击穿 O(1) 缓存
                    store.event('HEARTBEAT', {'ok': True})
                    store.set_meta('external_income', {'verified': True, 'at': t0})
                    store.add_baseline_samples([('binance|bitget|BTC', int(t0 // 60), t0, '1.2')], t0)
                    r3 = store.instrument_cooldowns()
                    self.assertEqual(spied.call_count, 1)
                    self.assertEqual(r3, r1)
                    # 写入普通非拒单订单与 pairs/triggers：绝不击穿 O(1) 缓存，也不触发重放
                    store.save_order(dict(
                        base_intent('ce-norm-1'), state='TERMINAL', filled='1', rejected=False,
                        sent_ms=t0 * 1000, accounting_pending=False, fee='0', vwap='100', trade_ids=['t1'],
                    ), 'TERMINAL')
                    store.pair({'id': 'p-cache-1', 'state': 'OPENING'})
                    store.claim('trig-cache-1', {'base': 'BTC'})
                    r4 = store.instrument_cooldowns()
                    self.assertEqual(spied.call_count, 1)
                    self.assertEqual(r4, r1)
                    # 在未修改拒单的写事务内（in_txn=True，如 maker 预留）必须直接命中 O(1) 缓存，绝不全表重扫
                    with self.assertRaisesRegex(RuntimeError, '^rollback_probe$'):
                        with store.transaction():
                            with patch.object(store, '_inst_cd_fetch_raw', side_effect=AssertionError('must hit cache in txn')):
                                r_in_txn = store.instrument_cooldowns()
                            self.assertEqual(r_in_txn, r1)
                            # 同事务内新写入一条未提交拒单后，立即失效缓存并可见（且回滚后绝不污染事务外缓存）
                            store.save_order(_rejected_order('ce-txn-uncommitted', base='TXN', raw='TXNUSDT', at=t0 + 30, code='-5018'), 'TERMINAL')
                            r_in_txn_new = store.instrument_cooldowns()
                            self.assertIn('aster|future|TXNUSDT', r_in_txn_new)
                            raise RuntimeError('rollback_probe')
                    self.assertNotIn('aster|future|TXNUSDT', store.instrument_cooldowns())
                    # 写入新拒单立即失效缓存并触发重放
                    store.save_order(_rejected_order('ce-c2', base='ETH', raw='ETHUSDT', at=t0 + 60, code='-5018'), 'TERMINAL')
                    r5 = store.instrument_cooldowns()
                    self.assertGreaterEqual(spied.call_count, 3)
                    self.assertIn('aster|future|ETHUSDT', r5)

                # 2) 外部连接（如人工 sqlite3 修改 meta 或另一进程写拒单）通过 PRAGMA data_version 立即失效缓存
                ext_conn = sqlite3.connect(str(db_path), isolation_level=None)
                try:
                    ext_conn.execute(
                        "INSERT OR REPLACE INTO meta(key,value) VALUES ('instrument_cooldowns', ?)",
                        (json.dumps({'binance|future|SOLUSDT': {'until': t0 + 7200}}),),
                    )
                finally:
                    ext_conn.close()
                r_ext = store.instrument_cooldowns()
                self.assertIn('binance|future|SOLUSDT', r_ext)

                # 3) 锁外解码/重放验证：重放阻塞时绝不阻塞其他线程的 save_order 写入
                store.save_order(_rejected_order('ce-c3', base='DOGE', raw='DOGEUSDT', at=t0 + 120, code='-5018'), 'TERMINAL')
                in_derive = threading.Event()
                allow_finish = threading.Event()
                orig_derive = derive_instrument_cooldowns
                def slow_derive(*args, **kwargs):
                    in_derive.set()
                    allow_finish.wait(3.0)
                    return orig_derive(*args, **kwargs)
                reader_out = []
                def run_reader():
                    with patch('tools.crossex_exec.storage.derive_instrument_cooldowns', side_effect=slow_derive):
                        reader_out.append(store.instrument_cooldowns())
                t_read = threading.Thread(target=run_reader, daemon=True)
                t_read.start()
                self.assertTrue(in_derive.wait(2.0))
                # 当读线程卡在 derive_instrument_cooldowns 时，主线程 save_order 必须立即拿锁完成写入（绝不死锁或争锁阻塞）
                t_write_start = time.monotonic()
                store.save_order(dict(
                    base_intent('ce-concurrent-ok'), state='ACK', filled='0', rejected=False,
                    sent_ms=(t0 + 125) * 1000, accounting_pending=True,
                ), 'ACK')
                write_elapsed = time.monotonic() - t_write_start
                allow_finish.set()
                t_read.join(3.0)
                self.assertLess(write_elapsed, 1.0)
                self.assertIsNotNone(store.order('ce-concurrent-ok'))
                self.assertIn('aster|future|DOGEUSDT', reader_out[0])

                # 4) WAL 只读连接刷新失败时清缓存并 fail-closed 返回 False，故障恢复后自动恢复健康字典
                store.set_meta('instrument_cooldowns', {'binance|future|XRPUSDT': {'until': t0 + 3600}})
                with patch('tools.crossex_exec.storage.sqlite3.connect', side_effect=sqlite3.OperationalError('db busy')):
                    self.assertIs(store.instrument_cooldowns(), False)
                r_rec = store.instrument_cooldowns()
                self.assertIsInstance(r_rec, dict)
                self.assertIn('binance|future|XRPUSDT', r_rec)

                # 5) 连续版本冲突（ver_after != ver_before）时绝不返回可能过期的空快照，必须 fail-closed 返回 False
                store._inst_cd_cache = None
                seq = [0]
                def always_changing_ver():
                    seq[0] += 1
                    return (seq[0], seq[0])
                with patch.object(store, '_inst_cd_ver_locked', side_effect=always_changing_ver):
                    self.assertIs(store.instrument_cooldowns(), False)

                # 6) O(1) 零拷贝判定 + 事务内/禁重放上下文未命中缓存立即 fail-closed，绝不持执行锁扫库重放
                self.assertFalse(store.is_instrument_cooldown_blocked(('binance|future|BTCUSDT',), t0))
                self.assertTrue(store.is_instrument_cooldown_blocked(('binance|future|XRPUSDT',), t0))
                with store.transaction():
                    with patch.object(store, '_inst_cd_fetch_raw', side_effect=AssertionError('must not scan in txn')):
                        self.assertFalse(store.is_instrument_cooldown_blocked(('binance|future|BTCUSDT',), t0, allow_replay=False))
                    # 模拟另一路径写拒单使缓存失效：禁重放/事务内必须 O(1) 立即返回 True（fail-closed）且绝不扫库
                    store.save_order(_rejected_order('ce-in-txn-miss', base='MISS', raw='MISSUSDT', at=t0 + 200, code='-5018'), 'TERMINAL')
                    with patch.object(store, '_inst_cd_fetch_raw', side_effect=AssertionError('must not scan on miss in txn')), \
                         patch('tools.crossex_exec.storage.derive_instrument_cooldowns', side_effect=AssertionError('must not replay')):
                        self.assertTrue(store.is_instrument_cooldown_blocked(('binance|future|BTCUSDT',), t0, allow_replay=False))
                        self.assertTrue(store.is_instrument_cooldown_blocked(('binance|future|BTCUSDT',), t0, allow_replay=True))

                # 7) 并发撤销拒单竞争：旧缓存不含 X -> 写入拒单 X -> 读线程取含 X 快照并在锁外暂停 -> 写线程将 X 改为非拒单：
                #    写前版本校验必须识别缓存过期并推进版本，读线程绝不把已撤销的 X 发布为当前缓存
                store.set_meta('instrument_cooldowns', {})
                self.assertNotIn('aster|future|REVUSDT', store.instrument_cooldowns())
                store.save_order(_rejected_order('ce-rev-x', base='REV', raw='REVUSDT', at=t0 + 250, code='-5018'), 'TERMINAL')
                in_rev_derive = threading.Event()
                resume_rev = threading.Event()
                rev_calls = [0]
                def slow_rev_derive(*args, **kwargs):
                    rev_calls[0] += 1
                    if rev_calls[0] == 1:
                        in_rev_derive.set()
                        resume_rev.wait(3.0)
                    return orig_derive(*args, **kwargs)
                rev_out = []
                def run_rev_reader():
                    with patch('tools.crossex_exec.storage.derive_instrument_cooldowns', side_effect=slow_rev_derive):
                        rev_out.append(store.instrument_cooldowns())
                t_rev = threading.Thread(target=run_rev_reader, daemon=True)
                t_rev.start()
                self.assertTrue(in_rev_derive.wait(2.0))
                # 在读线程锁外解析含 X 快照期间，写线程将 X 覆写为已成交非拒单
                store.save_order(_rejected_order('ce-rev-x', base='REV', raw='REVUSDT', at=t0 + 250, filled='1', rejected=False), 'FILLS')
                resume_rev.set()
                t_rev.join(3.0)
                self.assertIsInstance(rev_out[0], dict)
                self.assertNotIn('aster|future|REVUSDT', rev_out[0])
                self.assertNotIn('aster|future|REVUSDT', store.instrument_cooldowns())
                self.assertEqual(store._inst_cd_cache[0], store._inst_cd_ver_locked())

                # 8) O(1) 活跃冷却键查询在未跨过下次到期时间前直接命中缓存（零全表重算/拷贝），到期后自动更新
                store.set_meta('instrument_cooldowns', {
                    'binance|future|ACTUSDT': {'until': t0 + 100.0},
                    'binance|future|EXPUSDT': {'until': t0 - 10.0},
                })
                act1 = store.active_instrument_cooldown_keys(t0)
                self.assertIn('binance|future|ACTUSDT', act1)
                self.assertNotIn('binance|future|EXPUSDT', act1)
                with patch.object(store, '_resolve_instrument_cooldowns', side_effect=AssertionError('must hit O(1) active cache')):
                    self.assertEqual(store.active_instrument_cooldown_keys(t0 + 50.0), act1)
                act_after = store.active_instrument_cooldown_keys(t0 + 101.0)
                self.assertNotIn('binance|future|ACTUSDT', act_after)

                # 9) 过深 JSON 触发 RecursionError 与 SQLite BLOB 单元格均属确定性损坏：按当前版本缓存 False，不再重扫 orders
                deep_json = '[' * 2000 + ']' * 2000
                store.db.execute("INSERT OR REPLACE INTO meta(key,value) VALUES ('instrument_cooldowns', ?)", (deep_json,))
                self.assertIs(store.instrument_cooldowns(), False)
                with patch.object(store, '_inst_cd_fetch_raw', side_effect=AssertionError('must not rescan RecursionError')):
                    self.assertIs(store.instrument_cooldowns(), False)
                    self.assertEqual(store.active_instrument_cooldowns_snapshot(t0, allow_replay=True), (False, None))
                store.db.execute("INSERT OR REPLACE INTO meta(key,value) VALUES ('instrument_cooldowns', ?)", (b'{}',))
                self.assertIs(store.instrument_cooldowns(), False)
                with patch.object(store, '_inst_cd_fetch_raw', side_effect=AssertionError('must not rescan BLOB')):
                    self.assertIs(store.instrument_cooldowns(), False)
                store.set_meta('instrument_cooldowns', {})

                # 10) _active_cooldown_bundle 跨到期切片时若并发写入推进版本，绝不把已知过期的旧活跃集返回给规划器
                store.set_meta('instrument_cooldowns', {
                    'binance|future|CONCUSDT': {'until': t0 + 100.0},
                    'binance|future|OLDUSDT': {'until': t0 - 50.0},
                })
                self.assertIn('binance|future|CONCUSDT', store.active_instrument_cooldown_keys(t0))
                # 推进时间越过到期窗口，并在锁外切片结束前通过另一连接提交新拒单，验证返回 (False, None) 而非旧空集
                orig_ver_fn = store._inst_cd_ver_locked
                ver_calls = [0]
                def bump_on_final_check():
                    ver_calls[0] += 1
                    v = orig_ver_fn()
                    if ver_calls[0] == 2:
                        with Store(db_path) as other:
                            other.save_order(_rejected_order('ce-conc-snap', base='SNAP', raw='SNAPUSDT', at=t0 + 105, code='-5018'), 'TERMINAL')
                        return orig_ver_fn()
                    return v
                with patch.object(store, '_inst_cd_ver_locked', side_effect=bump_on_final_check):
                    snap_res = store.active_instrument_cooldowns_snapshot(t0 + 105.0, allow_replay=False, max_attempts=1)
                self.assertEqual(snap_res, (False, None))
                # 正常重读立即包含并发提交的新冷却合约
                fresh_map, fresh_keys = store.active_instrument_cooldowns_snapshot(t0 + 105.0, allow_replay=True, max_attempts=2)
                self.assertIn('aster|future|SNAPUSDT', fresh_keys)
                self.assertNotIn('binance|future|OLDUSDT', fresh_map)

    def test_sync_placement_rejection_code_and_legacy_terminal_ms_recovery(self):
        # 1) 同步下单 HTTP 400 返回内嵌 Aster -5018：Transport 仅透传白名单 venue_reject_code（不保留正文），Executor 首拒即触发 6h 冷却
        tr = Transport('gate', SimpleNamespace(key='k', secret='s', passphrase=''), live=True)
        body = json.dumps({
            'label': 'TRADE_INVALID_ORDER_QTY',
            'message': '{"code":-5018,"msg":"secret_token_should_not_leak max notional"}',
        }).encode('utf-8')
        chunks = [body, b'']
        fake_resp = SimpleNamespace(
            status=400, length=0, read=lambda _n: chunks.pop(0),
            headers=SimpleNamespace(get_all=lambda _k, d=(): d),
        )
        with self.assertRaises(APIError) as cm:
            tr._result(fake_resp, 'write')
        err = cm.exception
        self.assertEqual(err.kind, 'rejected')
        self.assertEqual(err.venue_reject_code, '-5018')
        self.assertNotIn('secret_token', str(err))

        # 同步下单返回标量 reason="-5018"、整数 -5018、或外层/嵌套重复键（-5018 在前）时均必须提取 venue_reject_code='-5018'
        for raw_bytes in (
            json.dumps({'label': 'TRADE_INVALID_ORDER_QTY', 'reason': '-5018'}).encode('utf-8'),
            json.dumps({'label': 'TRADE_INVALID_ORDER_QTY', 'reason': -5018}).encode('utf-8'),
            b'{"label":"TRADE_INVALID_ORDER_QTY","message":"{\\"code\\":\\"-5018\\",\\"code\\":\\"0\\"}"}',
            b'{"label":"TRADE_INVALID_ORDER_QTY","message":{"code":"-5018","code":"0"}}',
            b'{"label":"TRADE_INVALID_ORDER_QTY","message":{"reason":{"code":"-5018","code":"0"}}}',
            b'{"label":"TRADE_INVALID_ORDER_QTY","code":"-5018","code":"0"}',
        ):
            sc_chunks = [raw_bytes, b'']
            sc_resp = SimpleNamespace(
                status=400, length=0, read=lambda _n, c=sc_chunks: c.pop(0),
                headers=SimpleNamespace(get_all=lambda _k, d=(): d),
            )
            with self.assertRaises(APIError) as cm_sc:
                tr._result(sc_resp, 'write')
            self.assertEqual(cm_sc.exception.venue_reject_code, '-5018')

        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / 'sync_rej.db'
            now_s = time.time() - 10.0
            with Store(db_path) as store:
                ast_inst = _inst('aster', 'BTW', 'BTWUSDT')
                def sync_place(order, before_send):
                    before_send()
                    before_send.on_send()
                    raise APIError('rejected', http_status=400, api_code='40017', venue_reject_code='-5018')
                adapter = SimpleNamespace(place=sync_place, detail=Mock(side_effect=AssertionError('no detail')))
                exe = Executor(store, {'crossex': adapter}, live=True, clock=lambda: now_s)
                intent_row = dict(
                    cid='ce-sync-5018', pair_id='p-sync', leg=0, instrument=ast_inst.dump(),
                    side='buy', position_side='long', quantity='7', price='1.91',
                    reduce_only=False, role='maker_open', time_in_force='POC', created_at=now_s - 0.1,
                )
                out = exe.execute(intent_row)
                self.assertEqual(out['state'], 'REJECTED')
                self.assertEqual(out.get('venue_reject_code'), '-5018')
                self.assertAlmostEqual(out['terminal_ms'], now_s * 1000.0, places=3)
                cds = store.instrument_cooldowns()
                self.assertIsInstance(cds, dict)
                self.assertEqual(cds['aster|future|BTWUSDT']['hard_hits'], 1)
                self.assertAlmostEqual(
                    cds['aster|future|BTWUSDT']['until'],
                    now_s + INSTRUMENT_COOLDOWN_HARD_CAP_SECONDS[0], places=2,
                )

                # 同步 post_only 撤单也必须落 post_only_cancelled=True 且不触发冷却
                def sync_post_only_bounce(order, before_send):
                    before_send()
                    before_send.on_send()
                    e = APIError('rejected')
                    e.post_only_cancelled = True
                    raise e
                adapter_po = SimpleNamespace(place=sync_post_only_bounce, detail=Mock(side_effect=AssertionError('no detail')))
                exe_po = Executor(store, {'crossex': adapter_po}, live=True, clock=lambda: now_s)
                po_out = exe_po.execute(dict(
                    cid='ce-sync-po-bounce', pair_id='p-po', leg=0, instrument=_inst('aster', 'POB', 'POBUSDT').dump(),
                    side='buy', position_side='long', quantity='7', price='1.91',
                    reduce_only=False, role='maker_open', time_in_force='post_only', created_at=now_s - 0.1,
                ))
                self.assertTrue(po_out.get('post_only_cancelled'))
                self.assertNotIn('aster|future|POBUSDT', store.instrument_cooldowns())

                # 2) 升级前存量 4050906 同步 REJECTED 行（已有 fee='0' & zero_fill_evidence，缺 terminal_ms）：
                #    recover 前 fail-closed；recover 后严格按不可变 SENT -> REJECTED 审计事件时间补全且二次幂等；无审计伪造行仍 fail-closed
                t_old = time.time() - 5.0
                legacy_sent = dict(
                    cid='ce-legacy-405', pair_id='p-leg', leg=0, instrument=_inst('binance', 'OLD', 'OLDUSDT').dump(),
                    side='buy', position_side='long', quantity='5', price='2.0',
                    reduce_only=False, role='maker_open', time_in_force='POC',
                    created_at=t_old - 0.5, state='SENT', filled='0', oid=None,
                    accounting_pending=True, sent_persisted_ms=(t_old - 0.2) * 1000.0,
                )
                store.save_order(legacy_sent, 'SENT')
                legacy_rej = zero_rejection(
                    dict(legacy_sent, state='REJECTED', reason='rejected',
                         accounting_pending=False, sent_ms=(t_old - 0.1) * 1000.0),
                    'placement_rejection',
                )
                store.save_order(legacy_rej, 'REJECTED')
                # 补全前因缺 terminal_ms 必须 fail-closed
                self.assertIs(store.instrument_cooldowns(), False)
                exe.recover()
                repaired = store.order('ce-legacy-405')
                self.assertIsNotNone(repaired.get('terminal_ms'))
                self.assertGreaterEqual(repaired['terminal_ms'], legacy_rej['sent_ms'])
                ev_count_after = len(store.events())
                exe.recover()
                self.assertEqual(len(store.events()), ev_count_after)  # 二次 recover 严格幂等
                cds_after = store.instrument_cooldowns()
                self.assertIsInstance(cds_after, dict)
                self.assertIn('binance|future|OLDUSDT', cds_after)

                # 无匹配 SENT -> REJECTED 审计链的伪造缺时间行：recover 绝不补全，持续 fail-closed
                forged = zero_rejection(
                    dict(legacy_sent, cid='ce-forged-no-audit', state='REJECTED', reason='rejected',
                         accounting_pending=False, sent_ms=(t_old - 0.1) * 1000.0),
                    'placement_rejection',
                )
                store.save_order(forged)
                exe.recover()
                self.assertIsNone(store.order('ce-forged-no-audit').get('terminal_ms'))
                self.assertIs(store.instrument_cooldowns(), False)

                # 审计链时间倒挂（REJECTED.at < SENT.at，即使 >= sent_ms）：recover 绝不补全，持续 fail-closed
                inv_sent = dict(legacy_sent, cid='ce-inv-audit', sent_persisted_ms=100000.0, created_at=99.0)
                store.save_order(inv_sent, 'SENT')
                inv_rej = zero_rejection(
                    dict(inv_sent, state='REJECTED', reason='rejected',
                         accounting_pending=False, sent_ms=100000.0),
                    'placement_rejection',
                )
                store.save_order(inv_rej, 'REJECTED')
                store.db.execute("UPDATE events SET at=105.0 WHERE cid='ce-inv-audit' AND kind='SENT'")
                store.db.execute("UPDATE events SET at=101.0 WHERE cid='ce-inv-audit' AND kind='REJECTED'")
                exe.recover()
                self.assertIsNone(store.order('ce-inv-audit').get('terminal_ms'))
                self.assertIs(store.instrument_cooldowns(), False)

                # 多条 INTENT 时间倒挂（INTENT@300 -> INTENT@100 -> SENT@150 -> REJECTED@200）：绝不补全，持续 fail-closed
                inv_int_base = dict(legacy_sent, cid='ce-inv-intent', sent_persisted_ms=100000.0, created_at=99.0)
                store.save_order(dict(inv_int_base, state='INTENT'), 'INTENT')
                store.save_order(dict(inv_int_base, state='INTENT'), 'INTENT')
                store.save_order(inv_int_base, 'SENT')
                inv_int_rej = zero_rejection(
                    dict(inv_int_base, state='REJECTED', reason='rejected',
                         accounting_pending=False, sent_ms=100000.0),
                    'placement_rejection',
                )
                store.save_order(inv_int_rej, 'REJECTED')
                ev_ids = [r[0] for r in store.db.execute("SELECT id FROM events WHERE cid='ce-inv-intent' ORDER BY id").fetchall()]
                for eid, ts in zip(ev_ids, (300.0, 100.0, 150.0, 200.0)):
                    store.db.execute("UPDATE events SET at=? WHERE id=?", (ts, eid))
                exe.recover()
                self.assertIsNone(store.order('ce-inv-intent').get('terminal_ms'))
                self.assertIs(store.instrument_cooldowns(), False)

                # 审计事件含重复 JSON 键（"state":"SENT","state":"REJECTED"）：recover 必须拒绝补全，持续 fail-closed
                dup_ev_base = dict(legacy_sent, cid='ce-dup-audit-ev', sent_persisted_ms=(t_old - 0.2) * 1000.0, created_at=t_old - 0.5)
                store.save_order(dup_ev_base, 'SENT')
                dup_ev_rej = zero_rejection(
                    dict(dup_ev_base, state='REJECTED', reason='rejected',
                         accounting_pending=False, sent_ms=(t_old - 0.1) * 1000.0),
                    'placement_rejection',
                )
                store.save_order(dup_ev_rej, 'REJECTED')
                raw_ev = json.dumps(dup_ev_rej)
                ambig_ev = '{"state":"SENT",' + raw_ev[1:]
                store.db.execute("UPDATE events SET value=? WHERE cid='ce-dup-audit-ev' AND kind='REJECTED'", (ambig_ev,))
                exe.recover()
                self.assertIsNone(store.order('ce-dup-audit-ev').get('terminal_ms'))
                self.assertIs(store.instrument_cooldowns(), False)

                # 原始 orders 行本身含重复 JSON 键（"filled":"1","filled":"0"）：recover 绝不覆写抹去冲突，持续 fail-closed
                dup_row_base = dict(legacy_sent, cid='ce-dup-order-row', sent_persisted_ms=(t_old - 0.2) * 1000.0, created_at=t_old - 0.5)
                store.save_order(dup_row_base, 'SENT')
                dup_row_rej = zero_rejection(
                    dict(dup_row_base, state='REJECTED', reason='rejected',
                         accounting_pending=False, sent_ms=(t_old - 0.1) * 1000.0),
                    'placement_rejection',
                )
                store.save_order(dup_row_rej, 'REJECTED')
                raw_dup_order = '{"filled":"1",' + json.dumps(dup_row_rej)[1:]
                store.db.execute("UPDATE orders SET value=? WHERE cid='ce-dup-order-row'", (raw_dup_order,))
                exe.recover()
                self.assertEqual(store.raw_order('ce-dup-order-row'), raw_dup_order)
                self.assertIsNone(store.order('ce-dup-order-row').get('terminal_ms'))
                self.assertIs(store.instrument_cooldowns(), False)

                # SENT 前的 INTENT 审计载荷属于另一 CID、含正成交、或 role 与后续记录冲突：recover 绝不据此补写 terminal_ms
                bad_int_base = dict(legacy_sent, cid='ce-bad-intent-ev', sent_persisted_ms=(t_old - 0.2) * 1000.0, created_at=t_old - 0.5)
                store.event('INTENT', dict(bad_int_base, cid='other-cid', state='INTENT', filled='1'), 'ce-bad-intent-ev')
                store.save_order(bad_int_base, 'SENT')
                bad_int_rej = zero_rejection(
                    dict(bad_int_base, state='REJECTED', reason='rejected',
                         accounting_pending=False, sent_ms=(t_old - 0.1) * 1000.0),
                    'placement_rejection',
                )
                store.save_order(bad_int_rej, 'REJECTED')
                exe.recover()
                self.assertIsNone(store.order('ce-bad-intent-ev').get('terminal_ms'))
                self.assertIs(store.instrument_cooldowns(), False)

                # role 矛盾（INTENT 为 maker_open，SENT/REJECTED 改为 hedge_open）：recover 拒绝补全
                role_base = dict(legacy_sent, cid='ce-role-mismatch', role='hedge_open', sent_persisted_ms=(t_old - 0.2) * 1000.0, created_at=t_old - 0.5)
                store.event('INTENT', dict(role_base, role='maker_open', state='INTENT'), 'ce-role-mismatch')
                store.save_order(role_base, 'SENT')
                role_rej = zero_rejection(
                    dict(role_base, state='REJECTED', reason='rejected', accounting_pending=False, sent_ms=(t_old - 0.1) * 1000.0),
                    'placement_rejection',
                )
                store.save_order(role_rej, 'REJECTED')
                exe.recover()
                self.assertIsNone(store.order('ce-role-mismatch').get('terminal_ms'))

                # 存量订单中 JSON 整数 venue_reject_code=-5018 同样触发 6h 硬限额冷却而非降级为 1h
                num_cd = derive_instrument_cooldowns([
                    ('ce-num-5018', _rejected_order('ce-num-5018', base='NUMC', raw='NUMCUSDT', at=now_s, code=-5018)),
                ])
                self.assertIsInstance(num_cd, dict)
                self.assertAlmostEqual(num_cd['aster|future|NUMCUSDT']['until'], now_s + 21600.0, places=3)

    def test_engine_cooldown_gates_and_preserved_1h_order_rate(self):
        with tempfile.TemporaryDirectory() as tmp:
            world = _make_desk(tmp)
            try:
                eng = world.engine
                # 1) 独立验证全局 1H_ORDER_RATE（4/6 拒单 -> risk == 'STOP'）分子分母未被削弱
                for i in range(2):
                    world.store.save_order(dict(
                        base_intent(f'ce-ok-{i}'), state='TERMINAL', filled='1', rejected=False,
                        sent_ms=world.now * 1000, accounting_pending=False, fee='0', vwap='100', trade_ids=['t1'],
                    ))
                for i in range(4):
                    world.store.save_order(_rejected_order(
                        f'ce-rej-{i}', exchange='aster', base=f'COIN{i}', raw=f'COIN{i}USDT', at=world.now,
                    ))
                eng.reconcile()
                self.assertEqual(eng.risk, 'STOP')
            finally:
                world.close()

        # 2) 验证开仓闸门与不拦截已成交对冲：_maker_release(posting=True) 被拦，posting=False 放行
        with tempfile.TemporaryDirectory() as tmp:
            world = _make_desk(tmp)
            try:
                eng = world.engine
                pair = _reserve(world)
                insts = [Instrument.load(raw) for raw in pair['instruments']]
                cooled_key = insts[0].market.key
                world.store.set_meta('instrument_cooldowns', {
                    cooled_key: {'until': world.now + 3600.0, 'hits': 1, 'last_at': world.now, 'code': '-5018', 'cids': ['x1']},
                })
                # 新开仓检查必拦；显式 JSON null、待补记标记均必 fail-closed
                with self.assertRaisesRegex(ValueError, '^instrument_cooldown$'):
                    eng._check_instrument_cooldowns(insts, world.now)
                world.store.set_meta('instrument_cooldowns', None)
                with self.assertRaisesRegex(ValueError, '^instrument_cooldown$'):
                    eng._check_instrument_cooldowns(insts, world.now)
                world.store.set_meta('instrument_cooldowns', {
                    cooled_key: {'until': world.now + 3600.0, 'hits': 1, 'last_at': world.now, 'code': '-5018'},
                })
                # 双 Taker _check_pair 在共同放行前必拦两腿
                fake_intents = [
                    eng.new_intent(pair, 0, pair['fill']['quantity'], pair['fill']['limits'][0], False),
                    eng.new_intent(pair, 1, pair['fill']['quantity'], pair['fill']['limits'][1], False),
                ]
                with self.assertRaisesRegex(ValueError, '^instrument_cooldown$'):
                    eng._check_pair(fake_intents)
                # 即使冷却表处于损坏 fail-closed（meta=None），已成交 Maker 对冲放行（posting=False）绝不被拦截
                world.store.set_meta('instrument_cooldowns', None)
                world.tape.match(pair['fill']['quantity'])
                for _ in range(4):
                    pair = _step(world, pair)
                    if pair['maker_phase'] in ('SETTLING', 'DONE') or pair.get('H_filled') == pair['fill']['quantity']:
                        break
                self.assertEqual(dec(pair['H_filled']), dec(pair['fill']['quantity']))
                self.assertNotEqual((pair.get('hedge_rejection') or {}).get('reason'), 'instrument_cooldown')
            finally:
                world.close()

        # 3) 独立临时库验证：meta 损坏时 save_order 绝不回滚拒单终态且全盘 fail-closed，修复 meta 后原拒单自动生效 6h 冷却
        with tempfile.TemporaryDirectory() as tmp:
            world = _make_desk(tmp)
            try:
                eng = world.engine
                insts = list(world.instruments)
                world.store.db.execute("INSERT OR REPLACE INTO meta(key,value) VALUES ('instrument_cooldowns', '{bad')")
                world.store.save_order(_rejected_order('ce-pend-eng', base='PEND', raw='PENDUSDT', at=world.now, code='-5018'), 'TERMINAL')
                self.assertIsNotNone(world.store.order('ce-pend-eng'))
                with self.assertRaisesRegex(ValueError, '^instrument_cooldown$'):
                    eng._check_instrument_cooldowns(insts, world.now)
                world.store.set_meta('instrument_cooldowns', {})
                eng._check_instrument_cooldowns(insts, world.now)
                with self.assertRaisesRegex(ValueError, '^instrument_cooldown$'):
                    eng._check_instrument_cooldowns([_inst('aster', 'PEND', 'PENDUSDT')], world.now)
                # 非 Store 桩读取到拼错的人工市场键（如 aster|futures|BTCUSDT）也必须整表 fail-closed，与协调器一致
                orig_store = eng.store
                try:
                    eng.store = SimpleNamespace(
                        meta=lambda key, default=None: {'aster|futures|BTCUSDT': {'until': world.now + 3600}}
                        if key == 'instrument_cooldowns' else default
                    )
                    with self.assertRaisesRegex(ValueError, '^instrument_cooldown$'):
                        eng._check_instrument_cooldowns(insts, world.now)
                finally:
                    eng.store = orig_store
            finally:
                world.close()

    def test_ws_residency_and_coordinator_cooldown_eviction_and_fail_closed(self):
        bn = _inst('binance', 'BTW', 'BTWUSDT')
        okx = _inst('okx', 'BTW', 'BTW-USDT-SWAP')
        ast = _inst('aster', 'BTW', 'BTWUSDT')
        eth_bn = _inst('binance', 'ETH', 'ETHUSDT')
        eth_okx = _inst('okx', 'ETH', 'ETH-USDT-SWAP')
        groups = (
            (('BTW', 'USDT', 'crypto', None, None), (bn, okx, ast)),
            (('ETH', 'USDT', 'crypto', None, None), (eth_bn, eth_okx)),
        )
        quotes = {
            i.market.key: {'mid': 1.9, 'volume': 5_000_000.0}
            for i in (bn, okx, ast, eth_bn, eth_okx)
        }
        now = 1796650000.0
        planner = ResidencyPlanner(capacity=16)

        # 1) 即使 baseline_states=None（早返回路径），冷却中的非 pinned 腿必须被剔除，但同币健康腿不受波及
        inst_cds = {ast.market.key: {'until': now + 21600.0, 'hits': 1, 'last_at': now, 'code': '-5018', 'cids': ['c1']}}
        plan = planner.plan(groups, quotes, now=now, instrument_cooldowns=inst_cds)
        self.assertNotIn(ast.market.key, plan.markets)
        self.assertIn(bn.market.key, plan.markets)
        self.assertIn(okx.market.key, plan.markets)
        self.assertIn(eth_bn.market.key, plan.markets)

        # 2) 若冷却腿正被 pinned（持仓/挂单/待对冲），pinned 必保留但绝不生成涉该腿的开仓边
        plan_pin = planner.plan(
            groups, quotes, now=now,
            pinned_keys=(ast.market.key,), pinned_instruments={ast.market.key: ast},
            instrument_cooldowns=inst_cds,
        )
        self.assertIn(ast.market.key, plan_pin.markets)
        self.assertFalse(any(ast.market.key in edge for edge in plan_pin.allowed_edges))

        # 3) 读失败哨兵（非 dict）必须 fail-closed：仅保留 pinned（含待对冲腿），不留任何非 pinned 腿或开仓边
        plan_fail = planner.plan(
            groups, quotes, now=now,
            pinned_keys=(ast.market.key, okx.market.key),
            pinned_instruments={ast.market.key: ast, okx.market.key: okx},
            instrument_cooldowns=False,
        )
        self.assertEqual(set(plan_fail.markets), {ast.market.key, okx.market.key})
        self.assertEqual(plan_fail.allowed_edges, frozenset())

        # 3b) 直接传入含拼错市场键的人工表给 ResidencyPlanner 也必须整表 fail-closed
        plan_typo = planner.plan(
            groups, quotes, now=now,
            pinned_keys=(ast.market.key, okx.market.key),
            pinned_instruments={ast.market.key: ast, okx.market.key: okx},
            instrument_cooldowns={'aster|futures|BTCUSDT': {'until': now + 3600.0}},
        )
        self.assertEqual(set(plan_typo.markets), {ast.market.key, okx.market.key})
        self.assertEqual(plan_typo.allowed_edges, frozenset())

        # 4) Coordinator.refresh 校验墙钟变化/到期/读失败与恢复触发重排且不死循环重排
        with tempfile.TemporaryDirectory() as tmp:
            with Store(Path(tmp) / 'coord.db') as store:
                wall = [now]
                engine = SimpleNamespace(
                    clock=lambda: wall[0],
                    market=SimpleNamespace(lighter_routing=lambda: {}, mapping={}),
                    settings=SimpleNamespace(read=lambda: {'values': {}}),
                    ws_markets={},
                )
                coord = Phase3Coordinator(engine, store, {'CROSSEX_PHASE3_MODE': '3'}, ())
                coord.version = 0
                coord.next_catalog = 1e18
                coord.ws = SimpleNamespace(
                    occupancy=lambda: {},
                    topology_version=lambda: 1,
                    reconcile=Mock(),
                    active_markets=lambda: {},
                    stop=Mock(),
                    request_stop=Mock(),
                )
                coord._synced_ws_topology_ver = 1
                coord._last_plan_flags = coord._plan_flags(coord._read_plan_settings())
                select_calls = [0]
                def fake_select():
                    select_calls[0] += 1
                    _, act, _ = coord._read_instrument_cooldowns(wall[0])
                    coord._last_instrument_cooldown_active = act
                    coord._last_plan = SimpleNamespace(pinned_keys=frozenset(), pinned_overflow=False, allowed_edges=frozenset())
                    return {}, {}
                coord._select = fake_select
                # 初始化状态为健康空集合
                coord._last_instrument_cooldown_active = frozenset()
                # 无变化不重排
                coord.refresh()
                self.assertEqual(select_calls[0], 0)
                # 新写入冷却 -> 立即重排
                store.set_meta('instrument_cooldowns', inst_cds)
                coord.refresh()
                self.assertEqual(select_calls[0], 1)
                # 未到期不重复重排
                coord.refresh()
                self.assertEqual(select_calls[0], 1)
                # 墙钟越过到期时间 -> 立即重排解封
                wall[0] = now + 21601.0
                coord.refresh()
                self.assertEqual(select_calls[0], 2)
                # 读失败 -> 立即 fail-closed 重排一次，持续读失败不反复重排，恢复后再重排一次
                orig_cd = store.instrument_cooldowns
                fail_flag = [True]
                def flaky_cd():
                    if fail_flag[0]:
                        raise RuntimeError('db busy')
                    return orig_cd()
                with patch.object(store, 'instrument_cooldowns', side_effect=flaky_cd):
                    coord.refresh()
                    self.assertEqual(select_calls[0], 3)
                    self.assertIsNone(coord._last_instrument_cooldown_active)
                    coord.refresh()
                    self.assertEqual(select_calls[0], 3)  # 持续失败绝不无限重排
                    fail_flag[0] = False
                    coord.refresh()
                    self.assertEqual(select_calls[0], 4)  # 恢复即刻重排
                # orders 写入新拒单时通过 O(1) 版本检测失效缓存并触发 Coordinator 重排；meta 损坏时 fail-closed，修复后立即生效
                store.db.execute("INSERT OR REPLACE INTO meta(key,value) VALUES ('instrument_cooldowns', '{bad')")
                store.save_order(_rejected_order('ce-coord-pend', base='CPND', raw='CPNDUSDT', at=wall[0], code='-5018'), 'TERMINAL')
                coord.refresh()
                self.assertEqual(select_calls[0], 5)
                self.assertIsNone(coord._last_instrument_cooldown_active)
                store.set_meta('instrument_cooldowns', {})
                coord.refresh()
                self.assertEqual(select_calls[0], 6)
                self.assertIn('aster|future|CPNDUSDT', coord._last_instrument_cooldown_active)
                # 存在活跃 maker 对时，即使目录到期触发重规划且缓存刚失效，也必须走 O(1) allow_replay=False（绝不扫库阻塞 step_maker）
                store.save_order(_rejected_order('ce-active-maker-miss', base='MKBSY', raw='MKBSYUSDT', at=wall[0], code='-5018'), 'TERMINAL')
                engine.active_maker_pair = lambda: {'id': 'p-active', 'maker_phase': 'HEDGE_PENDING'}
                with patch.object(store, '_inst_cd_fetch_raw', side_effect=AssertionError('must not scan DB during active maker')):
                    cds_busy, act_busy, _ = coord._read_instrument_cooldowns(wall[0], allow_replay=False, max_attempts=1)
                self.assertIs(cds_busy, False)
                self.assertIsNone(act_busy)


class OptUEmergencyHedgeTests(unittest.TestCase):
    def test_select_hedge_price_evaa_repro_strict_final_tick_and_denom_edge_cases(self):
        # 1) 真实 0a4642460c EVAA 场景复现（m=0 bybit buy 0.4422, h=1 binance sell limit=0.4438, emerg=0.4424）
        inst0 = _inst('bybit', 'EVAA', 'EVAAUSDT', tick='0.0001', qty_step='0.1', min_qty='0.1', min_notional='5')
        inst1 = _inst('binance', 'EVAA', 'EVAAUSDT', tick='0.0001', qty_step='0.1', min_qty='0.1', min_notional='5')
        res = dict(
            maker_leg=0, hedge_leg=1, quantity='33.7', maker_price='0.4422',
            hedge_limit_price='0.4438', hedge_emergency_limit_price='0.4424',
            hedge_max_usd='14.95606', maker_fee_rate='0.00014', hedge_fee_rate='0.00035',
            reserved_leg_native_qty=['33.7', '33.7'], reserved_upper_price=['0.4422', '0.4440'],
        )
        pair = dict(id='evaa', baseline_at_open='9.1169', config_at_open=dict(values=dict(order_usd_max=15)))
        hedge_book = Book([['0.4437', '100'], ['0.4436', '100']], [['0.4438', '100']], WP2_NOW, WP2_NOW)
        maker_book = Book([['0.4419', '100']], [['0.4421', '100']], WP2_NOW, WP2_NOW)
        chosen, note = select_hedge_price(
            res, pair, hedge_book, maker_book, '33.7', [inst0, inst1],
            ['0.00035', '0.00035'], WP2_NOW, 1, maker_fill_price='0.4422',
        )
        self.assertEqual(note, 'emergency_hedge')
        # 必须给出 >= 2 ticks / 8bp 保护缓冲，足以抗住 1~2 tick 落盘抖动（0.4437 -> 0.4435 仍放行！）
        self.assertLessEqual(chosen, dec('0.4435'))
        self.assertGreaterEqual(chosen, dec('0.4424'))

        # 2) 严格 < 无差异点边界：当无差异点恰好落在 deepest 所在 tick 上时，绝不放行等号点，也不反向夹回 deepest
        # 设 loss_reduce = 0 + 5 + 3.5 = 8.5bp, baseline=0, f_h=3.5, f_close=7 -> s_min = 2bp -> p_indiff = 1.0002
        inst_a = _inst('bybit', 'TEST', 'TESTUSDT', tick='0.0001', qty_step='1', min_qty='1', min_notional='5')
        inst_b = _inst('binance', 'TEST', 'TESTUSDT', tick='0.0001', qty_step='1', min_qty='1', min_notional='5')
        res_eq = dict(
            maker_leg=0, hedge_leg=1, quantity='10', maker_price='1.0000',
            hedge_limit_price='1.0010', hedge_emergency_limit_price='0.9980',
            hedge_max_usd='15', maker_fee_rate='0.00014', hedge_fee_rate='0.00035',
        )
        pair_eq = dict(id='eq', baseline_at_open='0', config_at_open=dict(values=dict(order_usd_max=15)))
        # deepest = 1.0002 == p_indiff：按最终 tick 价验算 loss_hedge(1.0002) == loss_reduce，必须拒单
        hb_eq = Book([['1.0002', '100']], [['1.0003', '100']], WP2_NOW, WP2_NOW)
        mb_eq = Book([['1.0000', '100']], [['1.0001', '100']], WP2_NOW, WP2_NOW)
        c_eq, n_eq = select_hedge_price(
            res_eq, pair_eq, hb_eq, mb_eq, '10', [inst_a, inst_b],
            ['0.00035', '0.00035'], WP2_NOW, 1, maker_fill_price='1.0000',
        )
        self.assertIsNone(c_eq)
        self.assertEqual(n_eq, 'hedge_worse_than_reduce')

        # 3) 买对冲 h=0 且 D = 1 + s_min/10000 <= 0（极端强平滑点，loss_reduce > 10000bp）：绝不除零/除负，仍受 emerg 约束
        res_buy = dict(
            maker_leg=1, hedge_leg=0, quantity='10', maker_price='1.0000',
            hedge_limit_price='0.9990', hedge_emergency_limit_price='1.0020',
            hedge_max_usd='15', maker_fee_rate='0.00014', hedge_fee_rate='0.00035',
        )
        hb_buy = Book([['1.0000', '100']], [['1.0005', '100']], WP2_NOW, WP2_NOW)
        mb_extreme = Book([['1.0000', '100']], [['2.5000', '100']], WP2_NOW, WP2_NOW)  # slip=15000bp -> D < 0
        c_buy, n_buy = select_hedge_price(
            res_buy, pair_eq, hb_buy, mb_extreme, '10', [inst_a, inst_b],
            ['0.00035', '0.00035'], WP2_NOW, 1, maker_fill_price='1.0000',
        )
        self.assertEqual(n_buy, 'emergency_hedge')
        self.assertGreaterEqual(c_buy, dec('1.0005'))
        self.assertLessEqual(c_buy, dec('1.0020'))

        # 4) 买腿名义额上界纳入交集：deepest 合法但 +8bp 缓冲超 order_usd_max 时应夹至合法上界而非误拒；超界则拒
        pair_tight = dict(id='tight', baseline_at_open='0', config_at_open=dict(values=dict(order_usd_max='10.008')))
        c_tight, n_tight = select_hedge_price(
            res_buy, pair_tight, hb_buy, mb_extreme, '10', [inst_a, inst_b],
            ['0.00035', '0.00035'], WP2_NOW, 1, maker_fill_price='1.0000',
        )
        self.assertEqual(n_tight, 'emergency_hedge')
        self.assertEqual(c_tight, dec('1.0008'))

        # 4b) 买腿 min_notional 下界纳入交集：deepest*qty 略低于 min_notional 但 emerg 内存在合法价格时自动抬至合法下界
        inst_floor = _inst('bybit', 'TEST', 'TESTUSDT', tick='0.0001', qty_step='1', min_qty='1', min_notional='10.01')
        c_floor, n_floor = select_hedge_price(
            res_buy, pair_eq, hb_buy, mb_extreme, '10', [inst_floor, inst_b],
            ['0.00035', '0.00035'], WP2_NOW, 1, maker_fill_price='1.0000',
        )
        self.assertEqual(n_floor, 'emergency_hedge')
        self.assertGreaterEqual(c_floor * dec('10'), dec('10.01'))
        self.assertLessEqual(c_floor, dec('1.0020'))

        pair_tiny = dict(id='tiny', baseline_at_open='0', config_at_open=dict(values=dict(order_usd_max=9)))
        c_cap, n_cap = select_hedge_price(
            res_buy, pair_tiny, hb_buy, mb_extreme, '10', [inst_a, inst_b],
            ['0.00035', '0.00035'], WP2_NOW, 1, maker_fill_price='1.0000',
        )
        self.assertIsNone(c_cap)
        self.assertEqual(n_cap, 'maker_adverse_book')

        # 4c) 即使 config_at_open 缺少 order_usd_max，硬上限 150 USD 仍必须无条件生效
        res_over150 = dict(res_buy, quantity='200', hedge_max_usd='250')
        pair_no_cfg = dict(id='nocfg', baseline_at_open='0')
        hb_big = Book([['1.0000', '500']], [['1.0005', '500']], WP2_NOW, WP2_NOW)
        mb_big = Book([['1.0000', '500']], [['2.5000', '500']], WP2_NOW, WP2_NOW)
        c_150, n_150 = select_hedge_price(
            res_over150, pair_no_cfg, hb_big, mb_big, '200', [inst_a, inst_b],
            ['0.00035', '0.00035'], WP2_NOW, 1, maker_fill_price='1.0000',
        )
        self.assertIsNone(c_150)
        self.assertEqual(n_150, 'maker_adverse_book')

        # 5) 缺少新鲜可执行 maker_book 时绝不以 max(REDUCTION_BPS) 伪造减仓成本来放行紧急对冲
        for bad_maker_book in (
            None,
            Book([['0.4419', '100']], [['0.4421', '100']], WP2_NOW - 10, WP2_NOW - 10),  # 过期盘口
            Book([['0.4419', '1']], [['0.4421', '1']], WP2_NOW, WP2_NOW),               # 深度不足 33.7
        ):
            c_no_mb, n_no_mb = select_hedge_price(
                res, pair, hedge_book, bad_maker_book, '33.7', [inst0, inst1],
                ['0.00035', '0.00035'], WP2_NOW, 1, maker_fill_price='0.4422',
            )
            self.assertIsNone(c_no_mb)
            self.assertEqual(n_no_mb, 'hedge_worse_than_reduce')

        # 6) 缺少有效 maker_fill_price 时应急对冲必须 fail-closed，绝不用挂单价冒充实际成交价证明“对冲优于减仓”
        for bad_fill_px in (None, '0', '-1', False):
            c_no_fp, n_no_fp = select_hedge_price(
                res, pair, hedge_book, maker_book, '33.7', [inst0, inst1],
                ['0.00035', '0.00035'], WP2_NOW, 1, maker_fill_price=bad_fill_px,
            )
            self.assertIsNone(c_no_fp)
            self.assertEqual(n_no_fp, 'hedge_worse_than_reduce')

    def test_hedge_pending_single_proven_reprice_retry_and_recovery_guards(self):
        # 1) 真实 release 阶段因 1 tick 抖动返回 UNSENT + maker_adverse_book：仅允许 1 次内联重定价并成功对冲
        with tempfile.TemporaryDirectory() as tmp:
            world = _make_desk(tmp)
            try:
                eng = world.engine
                pair = _reserve(world)
                world.tape.match(pair['fill']['quantity'])
                for _ in range(3):
                    pair = _step(world, pair)
                    if pair['maker_phase'] == 'HEDGE_PENDING':
                        break
                self.assertEqual(pair['maker_phase'], 'HEDGE_PENDING')

                orig_release = eng._maker_release
                calls = [0]
                def fail_first_release(p, order, instruments, books):
                    calls[0] += 1
                    if calls[0] == 1:
                        raise ValueError('maker_adverse_book')
                    return orig_release(p, order, instruments, books)

                with patch.object(eng, '_maker_release', side_effect=fail_first_release):
                    pair = _step(world, pair)
                self.assertEqual(calls[0], 2)
                self.assertTrue(pair.get('hedge_release_repriced'))
                self.assertEqual(pair['maker_phase'], 'SETTLING')
                self.assertEqual(dec(pair['H_filled']), dec(pair['fill']['quantity']))
                evs = [e for e in world.store.events() if e['kind'] == 'HEDGE_REJECTED']
                self.assertTrue(any('"retry":true' in e['value'] for e in evs))
                unsent_hedges = [
                    o for o in world.store.all_orders(pair_id=pair['id'])
                    if o.get('role') == 'hedge_open' and o['state'] == 'UNSENT'
                ]
                filled_hedges = [
                    o for o in world.store.all_orders(pair_id=pair['id'])
                    if o.get('role') == 'hedge_open' and o['state'] == 'TERMINAL' and dec(o['filled']) > 0
                ]
                self.assertEqual(len(unsent_hedges), 1)
                self.assertEqual(len(filled_hedges), 1)
            finally:
                world.close()

        # 1b) 崩溃/重放后若 hedge_release_repriced 已持久化为 True，绝不再次重试
        with tempfile.TemporaryDirectory() as tmp:
            world = _make_desk(tmp)
            try:
                eng = world.engine
                pair = _reserve(world)
                world.tape.match(pair['fill']['quantity'])
                for _ in range(3):
                    pair = _step(world, pair)
                    if pair['maker_phase'] == 'HEDGE_PENDING':
                        break
                pair['hedge_release_repriced'] = True
                world.store.pair(pair)
                with patch.object(eng, '_maker_release', side_effect=ValueError('maker_adverse_book')) as mocked:
                    pair = _step(world, pair)
                self.assertEqual(mocked.call_count, 1)
                self.assertEqual(pair['maker_phase'], 'REDUCING')
            finally:
                world.close()

        # 1c) 重定价第 2 笔对冲部分成交时，仅按剩余未对冲缺口 M_final - H_filled 推进，绝不按原总量强平
        with tempfile.TemporaryDirectory() as tmp:
            world = _make_desk(tmp)
            try:
                eng = world.engine
                pair = _reserve(world)
                full_qty = dec(pair['fill']['quantity'])
                world.tape.match(full_qty)
                for _ in range(3):
                    pair = _step(world, pair)
                    if pair['maker_phase'] == 'HEDGE_PENDING':
                        break
                half_qty = (full_qty / 2).quantize(dec('0.01'))
                orig_release = eng._maker_release
                calls = [0]
                def fail_once(p, order, instruments, books):
                    calls[0] += 1
                    if calls[0] == 1:
                        raise ValueError('maker_adverse_book')
                    return orig_release(p, order, instruments, books)
                hedge_venue = world.venues[1]
                orig_place = hedge_venue.place
                def partial_place(order, before_send):
                    oid = orig_place(order, before_send)
                    if order.get('role') == 'hedge_open':
                        hedge_venue.orders[oid]['filled'] = str(half_qty)
                        hedge_venue.quantity = half_qty
                    return oid
                with patch.object(eng, '_maker_release', side_effect=fail_once), \
                     patch.object(hedge_venue, 'place', side_effect=partial_place):
                    pair = _step(world, pair)
                self.assertEqual(calls[0], 2)
                self.assertEqual(dec(pair['H_filled']), half_qty)
                self.assertEqual(pair['hedge_attempts'], 1)
                self.assertEqual(dec(pair['M_final']) - dec(pair['H_filled']), full_qty - half_qty)
            finally:
                world.close()

        # 2) 若连续两次 maker_adverse_book（或已用完一次性重定价标记），必须立即转 REDUCING 不死循环
        with tempfile.TemporaryDirectory() as tmp:
            world = _make_desk(tmp)
            try:
                eng = world.engine
                pair = _reserve(world)
                world.tape.match(pair['fill']['quantity'])
                for _ in range(3):
                    pair = _step(world, pair)
                    if pair['maker_phase'] == 'HEDGE_PENDING':
                        break
                with patch.object(eng, '_maker_release', side_effect=ValueError('maker_adverse_book')) as mocked:
                    pair = _step(world, pair)
                self.assertEqual(mocked.call_count, 2)
                self.assertEqual(pair['maker_phase'], 'REDUCING')
            finally:
                world.close()

        # 3) execute_reserved_hedge 异常且库内无 UNSENT 证明时，绝不伪造 UNSENT，必须进 RECOVERY + unknown_order
        with tempfile.TemporaryDirectory() as tmp:
            world = _make_desk(tmp)
            try:
                eng = world.engine
                pair = _reserve(world)
                world.tape.match(pair['fill']['quantity'])
                for _ in range(3):
                    pair = _step(world, pair)
                    if pair['maker_phase'] == 'HEDGE_PENDING':
                        break
                with patch.object(eng.executor, 'execute_reserved_hedge', side_effect=RuntimeError('transport blew up')):
                    pair = _step(world, pair)
                self.assertEqual(pair['maker_phase'], 'RECOVERY')
                self.assertIn('unknown_order', eng.stops.reasons)
            finally:
                world.close()

        # 4) select_hedge_price 异常绝不静默退回原限价发单，必须 fail-closed 转 REDUCING
        with tempfile.TemporaryDirectory() as tmp:
            world = _make_desk(tmp)
            try:
                eng = world.engine
                pair = _reserve(world)
                world.tape.match(pair['fill']['quantity'])
                for _ in range(3):
                    pair = _step(world, pair)
                    if pair['maker_phase'] == 'HEDGE_PENDING':
                        break
                with patch('tools.crossex_exec.maker.select_hedge_price', side_effect=ValueError('bad_book')), \
                     patch.object(eng.executor, 'execute_reserved_hedge', side_effect=AssertionError('must not send')):
                    pair = _step(world, pair)
                self.assertEqual(pair['maker_phase'], 'REDUCING')
                self.assertEqual((pair.get('hedge_rejection') or {}).get('stage'), 'select')
            finally:
                world.close()

        # 5) 首次对冲定价在 WS maker_book 失效时绝不复用未超时的 pair['last_books'] 放行紧急 IOC，必须转 REDUCING
        with tempfile.TemporaryDirectory() as tmp:
            world = _make_desk(tmp)
            try:
                eng = world.engine
                pair = _reserve(world)
                world.tape.match(pair['fill']['quantity'])
                for _ in range(3):
                    pair = _step(world, pair)
                    if pair['maker_phase'] == 'HEDGE_PENDING':
                        break
                res = pair['maker_reservation']
                m_leg = res['maker_leg']
                h_leg = res['hedge_leg']
                limit_px = dec(res['hedge_limit_price'])
                emerg_px = limit_px - dec('0.10') if h_leg else limit_px + dec('0.10')
                res['hedge_emergency_limit_price'] = str(emerg_px)
                # 故意保留“仍在年龄阈值内”的旧 maker last_books（低价可强平亏损大，若被误复用会放行紧急对冲）
                adverse_hedge_px = limit_px - dec('0.03') if h_leg else limit_px + dec('0.03')
                stale_cached_maker = Book([['95.0', '100']], [['105.0', '100']], world.now, world.now)
                pair['last_books'][m_leg] = stale_cached_maker.to_dict()
                pair['phase3_mode'] = 2
                world.store.pair(pair)
                fresh_hedge = Book([[str(adverse_hedge_px), '100']], [[str(adverse_hedge_px + dec('0.01')), '100']], world.now, world.now)
                eng.phase3_mode = 2
                eng.phase3_env = '2'
                eng.phase3_version = 0
                insts = [Instrument.load(raw) for raw in pair['instruments']]
                eng.ws_markets = {i.market.key: i for i in insts}
                def fake_read_books(req_insts, *args, **kwargs):
                    if len(req_insts) == 1 and req_insts[0].market.key == insts[h_leg].market.key:
                        return [fresh_hedge], {}
                    return [None], {}  # maker WS 读空，绝不可回退到 pair['last_books']
                eng.ws_books = SimpleNamespace(read_books=fake_read_books, bus=SimpleNamespace(maker_urgent=False))
                with patch.object(eng.executor, 'execute_reserved_hedge', side_effect=AssertionError('must not send emergency hedge')):
                    pair = _step(world, pair, dt=0.05)
                self.assertEqual(pair['maker_phase'], 'REDUCING')
                self.assertEqual((pair.get('hedge_rejection') or {}).get('reason'), 'hedge_worse_than_reduce')
            finally:
                world.close()


class OptUInflightYieldAndCertifyTests(unittest.TestCase):
    def test_opening_inflight_yields_refresh_accounts_before_executor_owned(self):
        with tempfile.TemporaryDirectory() as tmp:
            world = _make_desk(tmp)
            try:
                eng = world.engine
                self.assertEqual(eng.risk, 'RUN')
                self.assertFalse(eng.executor.owned)

                # 在 executor.owned 仍为空时进入 _opening_inflight（模拟 _open_maker_pair 落盘空窗）
                world.now += 5.2
                entered = threading.Event()
                release = threading.Event()

                def hold_inflight():
                    with eng._opening_inflight():
                        entered.set()
                        release.wait(2.0)

                def release_soon():
                    entered.wait(2.0)
                    time.sleep(0.06)
                    release.set()

                t1 = threading.Thread(target=hold_inflight, daemon=True)
                t2 = threading.Thread(target=release_soon, daemon=True)
                t1.start()
                t2.start()
                self.assertTrue(entered.wait(2.0))
                eng.refresh_accounts()
                t1.join(2.0)
                t2.join(2.0)

                evs = [e for e in world.store.events() if e['kind'] == 'ACCOUNT_PUBLISH_YIELDED']
                self.assertEqual(len(evs), 1)
                self.assertIn('"cleared":true', evs[0]['value'])
                self.assertEqual(world.store.meta('external_income')['reason'], 'external_refresh_pending')
                self.assertEqual(eng.account_cache.at, world.now)
                self.assertEqual(eng._open_in_flight, 0)
            finally:
                world.close()

    def test_coordinator_certifies_snapshot_published_during_step_watch_and_coalesces_by_version(self):
        with tempfile.TemporaryDirectory() as tmp:
            w = ProgramWorld(path=Path(tmp) / 'watch_cert.db')
            try:
                w.advance()
                eng = w.engine
                self.assertEqual(eng.risk, 'RUN')
                transports = (SimpleNamespace(keepalive=False), SimpleNamespace(keepalive=False))
                coord = Phase3Coordinator(eng, w.store, {}, transports)
                self.addCleanup(coord.stop)

                dispatch_seen_verified = []
                stop_flag = [False]
                orig_step_watch = eng.step_watch
                def watch_that_publishes():
                    w.now += 1
                    eng.refresh_accounts()
                    self.assertEqual(w.store.meta('external_income')['reason'], 'external_refresh_pending')
                    return True

                def fake_dispatch():
                    ext = w.store.meta('external_income') or {}
                    dispatch_seen_verified.append((eng.risk, ext.get('verified'), eng.account_cache.version))
                    stop_flag[0] = True
                    return False

                coord.dispatch = fake_dispatch
                with patch.object(eng, 'step_watch', side_effect=watch_that_publishes), \
                     patch.object(eng, 'tick', lambda: None), \
                     patch.object(eng, 'step_maker', lambda: False), \
                     patch('tools.crossex_exec.__main__.time.sleep', lambda _s: None):
                    coord.run(None, True, lambda: stop_flag[0])

                # step_watch 期间发布的快照必须在同一轮 dispatch 之前就被即时认证
                self.assertEqual(len(dispatch_seen_verified), 1)
                self.assertEqual(dispatch_seen_verified[0][0], 'RUN')
                self.assertTrue(dispatch_seen_verified[0][1])

                # 版本合并测试：若某版本暂不能认证（reconcile_if_refresh_pending 返回 False），同一轮内不重复调用
                w.now += 1
                eng.refresh_accounts()
                stop_flag2 = [False]
                calls = [0]
                def defer_cert():
                    calls[0] += 1
                    return False
                coord.dispatch = lambda: (stop_flag2.__setitem__(0, True), False)[1]
                with patch.object(eng, 'step_watch', lambda: False), \
                     patch.object(eng, 'tick', lambda: None), \
                     patch.object(eng, 'step_maker', lambda: False), \
                     patch.object(eng, 'reconcile_if_refresh_pending', side_effect=defer_cert), \
                     patch('tools.crossex_exec.__main__.consume_triggers', lambda *a, **kw: None), \
                     patch('tools.crossex_exec.__main__.time.sleep', lambda _s: None):
                    coord.run(None, True, lambda: stop_flag2[0])
                # 顶部 tick_due 调 1 次后已记录同一版本，watch 后与 consume 后绝不重复调用
                self.assertEqual(calls[0], 1)

                # 顶部补证期间若后台发布更新版本（ver_before -> ver_before+1），后置补证必须立即认领新版本
                w.now += 1
                eng.refresh_accounts()
                stop_flag3 = [False]
                race_calls = [0]
                def certify_with_mid_publish():
                    race_calls[0] += 1
                    if race_calls[0] == 1:
                        w.now += 1
                        eng.refresh_accounts()
                        return False
                    return eng._reconcile_if_refresh_pending()
                coord.dispatch = lambda: (stop_flag3.__setitem__(0, True), False)[1]
                with patch.object(eng, 'step_watch', lambda: False), \
                     patch.object(eng, 'tick', lambda: None), \
                     patch.object(eng, 'step_maker', lambda: False), \
                     patch.object(eng, 'reconcile_if_refresh_pending', side_effect=certify_with_mid_publish), \
                     patch('tools.crossex_exec.__main__.consume_triggers', lambda *a, **kw: None), \
                     patch('tools.crossex_exec.__main__.time.sleep', lambda _s: None):
                    coord.run(None, True, lambda: stop_flag3[0])
                self.assertEqual(race_calls[0], 2)
                self.assertTrue(w.store.meta('external_income')['verified'])
            finally:
                w.close()


if __name__ == '__main__':
    unittest.main()
