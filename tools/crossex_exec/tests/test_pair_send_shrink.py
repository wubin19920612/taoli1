"""主线①b（CROSSEX_IOC_SEND_SHRINK）原子发单缩量对抗单元测试。

覆盖（全部 switch ∈ {'1', '0'} 参数化）：
- 真实 CrossEx + Bitget + 假 HTTPConnection 捕获发包字节流与独立 HMAC 签名核验（gate_sign / bitget_sign），
  校验 qty == SENT DB == Q_new、price 未变、on_send 写入 sent_ms；以及价格/向上篡改 qty 报 APIError('unknown') 且零发包
- Mock adapter 在 before_send() 后读 i['quantity'] 天然一致
- 异倍率合约（m=1000 vs m=1）缩量：q0*m0 == q1*m1 == Q_new，且 orders_cache_rebuilds == 0、HardLimits._exposure 读到 Q_new
- 拒缩边界：超 CROSSEX_IOC_SHRINK_MAX_FRAC / < min_qty / < min_notional / 步长不整除 / batch_sent()==False 均原样抛 send_size_changed
- 失败回滚：_check_outlier 失败 / batch_can_open 失败（含 StopLocks 提交）/ save_orders SQLite 异常 → pair 无 Q_new 残留、orders 退 UNSENT（原量）
- 紧贴 available 边界（available 260→210：缩到 200 通过；缩后 220 仍报 total_notional_limit）+ HardLimits.override_intents 单元与跨线程隔离
- 幂等重入：缩量落盘后以 Q_new / Q_orig / Q_bad 重入
"""
from contextlib import contextmanager
from dataclasses import replace
from email.message import Message
import io
import json
import os
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import threading
import time
import unittest
from unittest.mock import patch

from round15_simulator import ProgramWorld
from test_invariants import trigger as _sim_trigger
from tools.crossex_exec import engine as engine_mod
from tools.crossex_exec.adapters import Bitget, CrossEx
from tools.crossex_exec.admission import AdmissionError
from tools.crossex_exec.policy import Instrument
from tools.crossex_exec.security import Credentials
from tools.crossex_exec.transport import APIError, Transport, _Slot, bitget_sign, gate_sign
from tools.fill_sim.core import Book, Market, Spec, dec


@contextmanager
def _shrink_env(flag, **extra):
    env = {
        'CROSSEX_IOC_SEND_SHRINK': str(flag),
        'CROSSEX_IOC_ADAPTIVE_PAD': '0',
    }
    env.update({k: str(v) for k, v in extra.items()})
    with patch.dict(os.environ, env):
        yield


class _FakeHTTPResponse:
    def __init__(self, payload_obj, status=200):
        self._raw = json.dumps(payload_obj, separators=(',', ':')).encode('utf-8')
        self._stream = io.BytesIO(self._raw)
        self.status = status
        self.headers = Message()
        self.headers['Content-Length'] = str(len(self._raw))
        self.length = len(self._raw)
        self.chunked = False
        self.will_close = False
        self.trailing_bytes = False

    def read(self, amt=None):
        chunk = self._stream.read(amt)
        self.length = max(0, self.length - len(chunk))
        return chunk

    def close(self):
        self._stream.close()


class _FakeHTTPConnection:
    """零真实 socket 的假 HTTPConnection，记录裸字节报文和签名请求头。"""

    def __init__(self, venue, captured, response_fn):
        self.venue = venue
        self.captured = captured
        self.response_fn = response_fn
        self.sock = object()
        self.deadline = None
        self.response_bytes = 0
        self._next_response = None

    def request(self, method, target, body=b'', headers=None):
        raw_bytes = body if isinstance(body, (bytes, bytearray)) else str(body).encode('utf-8')
        raw_text = raw_bytes.decode('utf-8')
        hdrs = dict(headers or {})
        self.captured.append(dict(
            venue=self.venue,
            method=method,
            target=target,
            raw_text=raw_text,
            body=json.loads(raw_text) if raw_text else {},
            headers=hdrs,
        ))
        self.response_bytes = 1
        self._next_response = _FakeHTTPResponse(self.response_fn(method, target, raw_text, hdrs))

    def getresponse(self):
        return self._next_response

    def close(self):
        self.sock = None


def _make_transport(venue, captured, response_fn):
    creds = Credentials(key='k-test', secret='s-test-secret', passphrase='p-test' if venue == 'bitget' else '')
    base = 'http://127.0.0.1:19999'
    tr = Transport(venue, creds, live=True, base=base, local_test=True, timeout=5.0, keepalive=False)
    tr._connect = lambda deadline: _Slot(_FakeHTTPConnection(venue, captured, response_fn), time.monotonic(), time.monotonic())
    return tr


def _enable_phase3(world):
    world.engine.phase3_mode = 2
    world.engine.phase3_version = 1
    world.store.set_meta('phase3_runtime', dict(mode=2, version=1, source='admin_api', updated_at=world.now))
    world.engine._phase3_funding = lambda insts, **kw: world.market.funding(insts)


def _setup_taker_world(tmp_dir, *, multiplier0='1', qty_step0='.01', qty_step1='.01',
                       min_qty0='.01', min_qty1='.01', min_notional='5',
                       prices=('100', '100.5'), init_depth='50', max_total_usd=600,
                       order_usd_max=150, depth_fraction=0.5):
    world = ProgramWorld(path=Path(tmp_dir) / 'shrink.db')
    try:
        m0 = dec(multiplier0)
        if m0 != 1:
            world.multipliers = [m0, dec(1)]
            inst0 = Instrument(
                Market('binance', 'future', '1000BTCUSDT'),
                Spec('1000BTC', 'USDT', '1', qty_step0, min_qty0, min_notional),
                'BINANCE_FUTURE_1000BTC_USDT',
                '.001',
                category='crypto',
                quantity_multiplier=str(m0),
                canonical_base='BTC',
            )
            inst1 = Instrument(
                Market('bitget', 'future', 'BTCUSDT'),
                Spec('BTC', 'USDT', '1', qty_step1, min_qty1, min_notional),
                'BTCUSDT',
                '.000001',
                category='crypto',
                quantity_multiplier='1',
                canonical_base='BTC',
            )
            world.instruments = [inst0, inst1]
            world.market.mapping = {i.market.key: i for i in world.instruments}
            world.engine.universe.resolve = lambda items: list(world.instruments)
            world.engine.market = world.market
        else:
            world.instruments[0].spec = replace(
                world.instruments[0].spec, qty_step=qty_step0, min_qty=min_qty0, min_notional=min_notional
            )
            world.instruments[1].spec = replace(
                world.instruments[1].spec, qty_step=qty_step1, min_qty=min_qty1, min_notional=min_notional
            )
        world.prices = world.entry_prices = [dec(prices[0]), dec(prices[1])]
        depth_box = [dec(init_depth)]

        def make_books(_instruments=None):
            # world.market.books 返回原生单位盘口（价格 * multiplier，数量 / multiplier）
            out = []
            for leg_idx, inst in enumerate(world.instruments):
                f = inst.multiplier
                p = world.prices[leg_idx]
                d = depth_box[0] / f
                tick_c = dec(inst.tick) / f
                if leg_idx == 0:
                    out.append(Book([[str((p - tick_c) * f), str(d)]], [[str(p * f), str(d)]], world.now, world.now))
                else:
                    out.append(Book([[str(p * f), str(d)]], [[str((p + tick_c) * f), str(d)]], world.now, world.now))
            return out

        def make_common_books():
            out = []
            for leg_idx, inst in enumerate(world.instruments):
                p = world.prices[leg_idx]
                d = depth_box[0]
                tick_c = dec(inst.tick) / inst.multiplier
                if leg_idx == 0:
                    out.append(Book([[str(p - tick_c), str(d)]], [[str(p), str(d)]], world.now, world.now))
                else:
                    out.append(Book([[str(p), str(d)]], [[str(p + tick_c), str(d)]], world.now, world.now))
            return out

        world.market.books = make_books
        world.make_common_books = make_common_books
        world.engine.settings.update(
            dict(
                maker_enabled=0,
                order_usd_max=order_usd_max,
                max_total_open_usd=max_total_usd,
                depth_fraction=depth_fraction,
                oi_fraction=0.005,
                min_excess_bps=10,
                min_target_net_bps=5,
                convergence_fraction=0.7,
            ),
            source='admin_api',
        )
        _enable_phase3(world)
        world.advance()
        world.engine._check_outlier = lambda *a, **kw: dict(outlier_exchange='binance', ok=True)
        world.engine.executor.confirm_timeout = 2
        return world, depth_box
    except Exception:
        world.close()
        raise


def _trigger_for(world, tid='t-shrink-1'):
    payload = _sim_trigger(tid)
    payload['base'] = world.instruments[1].spec.base
    payload['opened_at'] = world.now
    payload['buy_market_key'] = world.instruments[0].dump()['market']
    payload['sell_market_key'] = world.instruments[1].dump()['market']
    return payload


def _open_one(world, tid='t-shrink-1'):
    world.engine.ingest(_trigger_for(world, tid))
    pairs = list(world.store.iter_pairs())
    assert pairs, list(world.store.events())
    return pairs[-1]


class TestPairSendShrink(unittest.TestCase):
    def test_real_crossex_bitget_wire_body_hmac_and_tamper_guard(self):
        for flag in ('1', '0'):
            with self.subTest(switch=flag), _shrink_env(flag), TemporaryDirectory() as tmp:
                world, depth_box = _setup_taker_world(
                    tmp, prices=('10', '10.05'), init_depth='20', order_usd_max=100, depth_fraction=0.5,
                )
                try:
                    captured = []

                    def gate_resp(method, target, raw_text, hdrs):
                        if method == 'POST' and target == '/api/v4/crossex/orders':
                            body = json.loads(raw_text)
                            return dict(order_id='g-oid-1', text=body['text'])
                        if method == 'GET' and target.startswith('/api/v4/crossex/orders/'):
                            last_post = next(c for c in reversed(captured) if c['venue'] == 'gate' and c['method'] == 'POST')
                            q = last_post['body']['qty']
                            return dict(order_id='g-oid-1', text=last_post['body']['text'],
                                        symbol=last_post['body']['symbol'], state='FILLED',
                                        executed_qty=q, executed_avg_price=last_post['body']['price'])
                        if method == 'GET' and '/trades' in target:
                            last_post = next(c for c in reversed(captured) if c['venue'] == 'gate' and c['method'] == 'POST')
                            q = last_post['body']['qty']
                            return [dict(order_id='g-oid-1', symbol=last_post['body']['symbol'],
                                         transaction_id='gt-1', qty=q, price=last_post['body']['price'],
                                         fee='0', fee_coin='USDT', create_time=int(world.now * 1000))]
                        raise AssertionError(f'unexpected gate {method} {target}')

                    def bitget_resp(method, target, raw_text, hdrs):
                        if method == 'POST' and target == '/api/v3/trade/place-order':
                            body = json.loads(raw_text)
                            return dict(code='00000', data=dict(orderId='b-oid-1', clientOid=body['clientOid']))
                        if method == 'GET' and target.startswith('/api/v3/trade/order-info'):
                            last_post = next(c for c in reversed(captured) if c['venue'] == 'bitget' and c['method'] == 'POST')
                            q = last_post['body']['qty']
                            return dict(code='00000', data=dict(
                                orderId='b-oid-1', clientOid=last_post['body']['clientOid'],
                                symbol=last_post['body']['symbol'], category='USDT-FUTURES',
                                orderStatus='filled', cumExecQty=q, avgPrice=last_post['body']['price'],
                            ))
                        if method == 'GET' and target.startswith('/api/v3/trade/fills'):
                            last_post = next(c for c in reversed(captured) if c['venue'] == 'bitget' and c['method'] == 'POST')
                            q = last_post['body']['qty']
                            return dict(code='00000', data=dict(list=[dict(
                                orderId='b-oid-1', symbol=last_post['body']['symbol'],
                                execId='bt-1', execQty=q, execPrice=last_post['body']['price'],
                                feeDetail=[dict(feeCoin='USDT', fee='0', deduction='no')],
                                createdTime=int(world.now * 1000),
                            )]))
                        raise AssertionError(f'unexpected bitget {method} {target}')

                    tr_gate = _make_transport('gate', captured, gate_resp)
                    tr_bitget = _make_transport('bitget', captured, bitget_resp)
                    cross = CrossEx(tr_gate)
                    bg = Bitget(tr_bitget)
                    world.engine.executor.adapters = {'crossex': cross, 'bitget': bg}

                    # INTENT 阶段深度=20（depth_fraction=0.5 → 计划量 ~9.99），
                    # 进入 _check_pair 时深度坍塌为 14（depth_fraction=0.5 → 新计划量 ~6.99，缩幅约 30% ≤ 50%）。
                    orig_check_pair = world.engine._check_pair
                    shrunk_books_applied = [False]

                    def inject_shallow(intents):
                        if not shrunk_books_applied[0]:
                            shrunk_books_applied[0] = True
                            depth_box[0] = dec('14')
                            p = world.store.get_pair(intents[0]['pair_id'])
                            p['last_books'] = [b.to_dict() for b in world.market.books(world.instruments)]
                            world.store.pair(p)
                        return orig_check_pair(intents)

                    with patch.object(world.engine, '_check_pair', side_effect=inject_shallow):
                        pair = _open_one(world, f't-wire-{flag}')

                    posts = [c for c in captured if c['method'] == 'POST']
                    if flag == '1':
                        self.assertEqual(len(posts), 2)
                        db_pair = world.store.get_pair(pair['id'])
                        q_new = dec(db_pair['fill']['quantity'])
                        q_orig = dec(db_pair['sizing']['send_resized_from'])
                        self.assertLess(q_new, q_orig)
                        self.assertEqual(world.engine.executor.last_pair_timing['send_shrink'],
                                         {'from': str(q_orig), 'to': str(q_new)})
                        db_orders = {o['cid']: o for o in world.store.all_orders() if o['pair_id'] == pair['id']}
                        self.assertEqual(len(db_orders), 2)
                        for post in posts:
                            # 独立核验 HMAC 签名必须精确覆盖缩量后的裸字节 payload
                            if post['venue'] == 'gate':
                                path, _, query = post['target'].partition('?')
                                expected_sig = gate_sign(
                                    's-test-secret', post['method'], path, query,
                                    post['raw_text'], post['headers']['Timestamp'],
                                )
                                self.assertEqual(post['headers']['SIGN'], expected_sig)
                                cid = post['body']['text']
                            else:
                                path, _, query = post['target'].partition('?')
                                expected_sig = bitget_sign(
                                    's-test-secret', post['method'], path, query,
                                    post['raw_text'], post['headers']['ACCESS-TIMESTAMP'],
                                )
                                self.assertEqual(post['headers']['ACCESS-SIGN'], expected_sig)
                                cid = post['body']['clientOid']
                            row = db_orders[cid]
                            self.assertEqual(post['body']['qty'], row['quantity'])
                            self.assertEqual(dec(post['body']['qty']), q_new)
                            self.assertEqual(post['body']['price'], row['price'])
                            self.assertEqual(dec(row['intent_quantity']), q_orig)
                            self.assertIsNotNone(row.get('sent_ms'))
                    else:
                        self.assertEqual(len(posts), 0)
                        db_orders = [o for o in world.store.all_orders() if o['pair_id'] == pair['id']]
                        self.assertTrue(all(o['state'] == 'UNSENT' for o in db_orders))

                    # 额外核验：adapters 防篡改硬断言（价格篡改 / 向上放大数量）
                    for venue_name, adapter, inst, side, pos_side in (
                        ('gate', cross, world.instruments[0], 'buy', 'long'),
                        ('bitget', bg, world.instruments[1], 'sell', 'short'),
                    ):
                        for mode in ('enlarge', 'price_tamper'):
                            cap_t = []
                            tr_t = _make_transport(
                                venue_name, cap_t,
                                lambda m, t, r, h, vn=venue_name: (
                                    dict(order_id='x', text='cid-tamper-1') if vn == 'gate'
                                    else dict(code='00000', data=dict(orderId='x', clientOid='cid-tamper-1'))
                                ),
                            )
                            ad_t = CrossEx(tr_t) if venue_name == 'gate' else Bitget(tr_t)
                            order_i = dict(
                                cid='cid-tamper-1',
                                instrument=inst.dump(),
                                side=side,
                                position_side=pos_side,
                                quantity='5',
                                price='10.00',
                                reduce_only=False,
                                time_in_force='IOC',
                            )

                            def bad_bs(oi=order_i, m=mode):
                                if m == 'enlarge':
                                    oi['quantity'] = '6'
                                else:
                                    oi['price'] = '10.05'

                            if flag == '1':
                                with self.assertRaises(APIError) as ctx:
                                    ad_t.place(order_i, before_send=bad_bs)
                                self.assertEqual(ctx.exception.kind, 'unknown')
                                self.assertEqual(len(cap_t), 0)
                            else:
                                # switch='0' 保持即时序列化：wire 仍为原报文（qty='5', price='10.00'）
                                ad_t.place(order_i, before_send=bad_bs)
                                self.assertEqual(len(cap_t), 1)
                                self.assertEqual(cap_t[0]['body']['qty'], '5')
                                self.assertEqual(cap_t[0]['body']['price'], '10.00')
                finally:
                    world.close()

    def test_mock_adapter_heterogeneous_multiplier_and_cache_invariants(self):
        for flag in ('1', '0'):
            with self.subTest(switch=flag), _shrink_env(flag), TemporaryDirectory() as tmp:
                # m0=1000（1000BTC，原生价 ~1000），m1=1（BTC，原生价 ~1.005），共同单位价 ~1 / 1.005
                world, depth_box = _setup_taker_world(
                    tmp,
                    multiplier0='1000',
                    qty_step0='0.001',
                    qty_step1='1',
                    min_qty0='0.001',
                    min_qty1='1',
                    min_notional='5',
                    prices=('1', '1.005'),
                    init_depth='200',
                    order_usd_max=100,
                    depth_fraction=0.5,
                )
                try:
                    sent_log = {}

                    def make_mock_place(leg_idx):
                        orig_venue = world.venues[leg_idx]
                        orig_place = orig_venue.place

                        def _place(order, before_send=None, lease=None):
                            if before_send is not None:
                                before_send()
                                on_send = getattr(before_send, 'on_send', None)
                                if on_send:
                                    on_send()
                            sent_log[leg_idx] = dict(quantity=order['quantity'], price=order['price'])
                            return orig_place(order, lambda: None)

                        return _place

                    world.venues[0].place = make_mock_place(0)
                    world.venues[1].place = make_mock_place(1)

                    # 预热一次 store cache，记录缩量前 rebuilds 基线
                    rebuilds_before = world.store._orders_cache_rebuilds
                    orig_check_pair = world.engine._check_pair
                    injected = [False]
                    sent_exposure_seen = []
                    orig_check_release = world.engine.check_release

                    def inject_shallow(intents):
                        if not injected[0]:
                            injected[0] = True
                            # 初始深度 200*0.5=100 → 原计划 ~99 共同单位（leg0=0.099, leg1=99）
                            # 缩为 140*0.5=70 → 共同单位 ~69（leg0=0.069, leg1=69）
                            depth_box[0] = dec('140')
                            p = world.store.get_pair(intents[0]['pair_id'])
                            p['last_books'] = [b.to_dict() for b in world.make_common_books()]
                            world.store.pair(p)
                        return orig_check_pair(intents)

                    def spy_release(intents):
                        # SENT 落盘瞬间检测 HardLimits.exposure 读到的敞口已按 Q_new 计算
                        sent_exposure_seen.append(world.engine.limits.exposure(world.engine.account_cache.read()))
                        return orig_check_release(intents)

                    world.engine.executor.check_release = spy_release
                    world.engine.executor.checked_release_gate = spy_release
                    with patch.object(world.engine, '_check_pair', side_effect=inject_shallow):
                        pair = _open_one(world, f't-het-{flag}')

                    if flag == '1':
                        self.assertEqual(set(sent_log), {0, 1})
                        q0_native = dec(sent_log[0]['quantity'])
                        q1_native = dec(sent_log[1]['quantity'])
                        self.assertEqual(q0_native * dec('1000'), q1_native)
                        db_pair = world.store.get_pair(pair['id'])
                        q_new = dec(db_pair['fill']['quantity'])
                        q_orig = dec(db_pair['sizing']['send_resized_from'])
                        self.assertEqual(q_new, q1_native)
                        self.assertLess(q_new, q_orig)
                        self.assertEqual(world.store._orders_cache_rebuilds - rebuilds_before, 0)
                        self.assertEqual(world.engine.executor.last_pair_timing.get('orders_cache_rebuilds', 0), 0)
                        # 验证 SENT 瞬间的敞口等于两腿 Q_new * price 之和（严格低于 Q_orig 敞口）
                        expected_new_exp = (
                            q0_native * dec(sent_log[0]['price']) + q1_native * dec(sent_log[1]['price'])
                        )
                        orig_exp = (
                            (q_orig / dec('1000')) * dec(sent_log[0]['price'])
                            + q_orig * dec(sent_log[1]['price'])
                        )
                        self.assertEqual(len(sent_exposure_seen), 1)
                        self.assertLess(sent_exposure_seen[0], orig_exp)
                        self.assertGreaterEqual(sent_exposure_seen[0], expected_new_exp)
                    else:
                        self.assertEqual(sent_log, {})
                finally:
                    world.close()

    def test_shrink_rejection_boundaries_preserve_send_size_changed(self):
        cases = (
            'exceed_max_frac',
            'below_min_qty',
            'below_min_notional',
            'non_divisible_native_step',
            'batch_sent_false',
        )
        for flag in ('1', '0'):
            for case in cases:
                with self.subTest(switch=flag, case=case), _shrink_env(
                    flag, CROSSEX_IOC_SHRINK_MAX_FRAC='0.2' if case == 'exceed_max_frac' else '0.5'
                ), TemporaryDirectory() as tmp:
                    if case == 'non_divisible_native_step':
                        world, depth_box = _setup_taker_world(
                            tmp, multiplier0='1000', qty_step0='0.01', qty_step1='1',
                            min_qty0='0.01', min_qty1='10', min_notional='5',
                            prices=('1', '1.005'), init_depth='200', order_usd_max=100, depth_fraction=0.5,
                        )
                    else:
                        world, depth_box = _setup_taker_world(
                            tmp, prices=('10', '10.05'), init_depth='20',
                            min_qty0='8' if case == 'below_min_qty' else '.01',
                            min_qty1='8' if case == 'below_min_qty' else '.01',
                            min_notional='80' if case == 'below_min_notional' else '5',
                            order_usd_max=100, depth_fraction=0.5,
                        )
                    try:
                        if case == 'batch_sent_false':
                            world.engine.phase3_mode = 1
                            world.store.set_meta(
                                'phase3_runtime', dict(mode=1, version=1, source='admin_api', updated_at=world.now)
                            )
                        sent_count = [0]
                        for leg_idx in (0, 1):
                            orig_place = world.venues[leg_idx].place

                            def _count_place(order, before_send=None, _op=orig_place):
                                if before_send:
                                    before_send()
                                sent_count[0] += 1
                                return _op(order, lambda: None)

                            world.venues[leg_idx].place = _count_place

                        orig_send_plan = world.engine._send_plan
                        orig_check_pair = world.engine._check_pair
                        seen_errors = []

                        def wrap_check_pair(intents):
                            try:
                                return orig_check_pair(intents)
                            except Exception as err:
                                seen_errors.append(str(err))
                                raise

                        def fake_send_plan(pair, insts, books, avail, now, **kw):
                            plan = orig_send_plan(pair, insts, books, avail, now, **kw)
                            if case == 'exceed_max_frac':
                                # 原量 ~9.99，缩 30% 到 7.00 > max_frac(0.2)
                                return dict(plan, quantity='7.00')
                            if case in ('below_min_qty', 'below_min_notional'):
                                # 原量 ~9.99，缩到 7.50（< min_qty=8 或 7.5*10=75 < min_notional=80）
                                return dict(plan, quantity='7.50')
                            if case == 'non_divisible_native_step':
                                # 强制 plan 给出无法对齐原生步长的量（m0=1000, step0=0.01 → 75/1000=0.075 不整除 0.01）
                                return dict(plan, quantity='75')
                            if case == 'batch_sent_false':
                                return dict(plan, quantity='7.50')
                            return plan

                        # non_divisible_native_step 需伪造 common_step='5' 触发原生 step 拒绝分支
                        cm_step_patch = (
                            patch.object(engine_mod, 'common_step', return_value=dec('5'))
                            if case == 'non_divisible_native_step'
                            else _shrink_env(flag)
                        )
                        with patch.object(world.engine, '_send_plan', side_effect=fake_send_plan), \
                                patch.object(world.engine, '_check_pair', side_effect=wrap_check_pair), \
                                cm_step_patch:
                            pair = _open_one(world, f't-rej-{case}-{flag}')

                        self.assertEqual(sent_count[0], 0)
                        self.assertIn('send_size_changed', seen_errors)
                        db_pair = world.store.get_pair(pair['id'])
                        self.assertNotIn('send_resized_from', db_pair.get('sizing', {}))
                        db_orders = [o for o in world.store.all_orders() if o['pair_id'] == pair['id']]
                        self.assertTrue(all(o['state'] == 'UNSENT' and 'intent_quantity' not in o for o in db_orders))
                    finally:
                        world.close()

    def test_failure_rollback_leaves_pair_and_orders_clean(self):
        for flag in ('1', '0'):
            for fail_point in ('outlier', 'batch_can_open_with_stop', 'save_orders_sqlite'):
                with self.subTest(switch=flag, fail_point=fail_point), _shrink_env(flag), TemporaryDirectory() as tmp:
                    world, depth_box = _setup_taker_world(
                        tmp, prices=('10', '10.05'), init_depth='20', order_usd_max=100, depth_fraction=0.5,
                    )
                    try:
                        orig_check_pair = world.engine._check_pair
                        orig_save_orders = world.store.save_orders
                        orig_batch_can_open = world.engine.executor.batch_can_open
                        injected = [False]
                        orig_qty_seen = {}

                        def inject_shallow(intents):
                            if not injected[0]:
                                injected[0] = True
                                for i in intents:
                                    orig_qty_seen[i['cid']] = i['quantity']
                                depth_box[0] = dec('14')
                                p = world.store.get_pair(intents[0]['pair_id'])
                                p['last_books'] = [b.to_dict() for b in world.make_common_books()]
                                world.store.pair(p)
                                if fail_point == 'outlier':
                                    world.engine._check_outlier = lambda *a, **kw: (_ for _ in ()).throw(
                                        AdmissionError('not_single_venue_outlier')
                                    )
                            return orig_check_pair(intents)

                        if fail_point == 'batch_can_open_with_stop':
                            def fail_can_open(intents):
                                world.engine.stops.add('test_stop', 'forced_preflight_stop')
                                return False
                            world.engine.executor.batch_can_open = fail_can_open
                        elif fail_point == 'save_orders_sqlite':
                            def fail_sent(rows, kind=None):
                                if kind == 'SENT':
                                    raise sqlite3.OperationalError('forced_sent_write_fail')
                                return orig_save_orders(rows, kind)
                            world.store.save_orders = fail_sent

                        with patch.object(world.engine, '_check_pair', side_effect=inject_shallow):
                            pair = _open_one(world, f't-rb-{fail_point}-{flag}')

                        db_pair = world.store.get_pair(pair['id'])
                        self.assertNotIn('send_resized_from', db_pair.get('sizing', {}))
                        db_orders = {o['cid']: o for o in world.store.all_orders() if o['pair_id'] == pair['id']}
                        self.assertEqual(len(db_orders), 2)
                        for cid, row in db_orders.items():
                            self.assertEqual(row['state'], 'UNSENT')
                            self.assertNotIn('intent_quantity', row)
                            self.assertEqual(row['quantity'], orig_qty_seen[cid])
                        self.assertIsNone(world.engine.executor._pending_pair_resize)
                        if fail_point == 'outlier' and flag == '1':
                            skips = [
                                (json.loads(e['value']) if isinstance(e.get('value'), str) else (e.get('value') or {}))
                                for e in world.store.events() if e['kind'] == 'SKIP'
                            ]
                            self.assertTrue(any(s.get('reason') == 'not_single_venue_outlier' for s in skips))
                        if fail_point == 'batch_can_open_with_stop' and flag == '1':
                            self.assertIn('test_stop', world.store.meta('stop_locks', {}))
                    finally:
                        world.close()

    def test_tight_available_boundary_and_override_intents_unit(self):
        # Part A: HardLimits.override_intents 单元测试（仅同 pair_id + INTENT + 严格向下生效，不污染缓存，跨线程隔离）
        with TemporaryDirectory() as tmp:
            world, _ = _setup_taker_world(tmp, prices=('10', '10.05'), init_depth='50', max_total_usd=300)
            try:
                snap = world.engine.account_cache.read()
                o_a = dict(
                    cid='ov-a', pair_id='p-ov', leg=0, instrument=world.instruments[0].dump(),
                    side='buy', position_side='long', quantity='10', price='10',
                    reduce_only=False, state='INTENT', filled='0', oid=None, accounting_pending=True,
                )
                o_b = dict(
                    cid='ov-b', pair_id='p-ov', leg=1, instrument=world.instruments[1].dump(),
                    side='sell', position_side='short', quantity='10', price='10',
                    reduce_only=False, state='INTENT', filled='0', oid=None, accounting_pending=True,
                )
                o_sent = dict(
                    cid='ov-sent', pair_id='p-ov', leg=0, instrument=world.instruments[0].dump(),
                    side='buy', position_side='long', quantity='5', price='10',
                    reduce_only=False, state='SENT', filled='0', oid=None, accounting_pending=True,
                )
                o_other = dict(
                    cid='ov-other', pair_id='p-other', leg=0, instrument=world.instruments[0].dump(),
                    side='buy', position_side='long', quantity='4', price='10',
                    reduce_only=False, state='INTENT', filled='0', oid=None, accounting_pending=True,
                )
                world.store.save_orders([o_a, o_b, o_sent, o_other], 'INTENT')
                base_exp = world.engine.limits.exposure(snap)
                self.assertEqual(base_exp, dec('290'))  # 100 + 100 + 50 + 40

                # 正常向下覆盖（10→7）有效；放大（10→12）、非 INTENT（ov-sent→1）、跨 pair_id（ov-other→1）、非法值均被忽略
                other_thread_exp = []
                with world.engine.limits.override_intents('p-ov', {
                    'ov-a': dict(o_a, quantity='7'),
                    'ov-b': dict(o_b, quantity='12'),        # 放大 → 忽略，仍 10
                    'ov-sent': dict(o_sent, quantity='1'),   # 非 INTENT → 忽略，仍 5
                    'ov-other': dict(o_other, quantity='1'), # 不同 pair_id → 忽略，仍 4
                }):
                    ov_exp = world.engine.limits.exposure(snap)
                    self.assertEqual(ov_exp, dec('260'))  # 70 + 100 + 50 + 40
                    t = threading.Thread(target=lambda: other_thread_exp.append(world.engine.limits.exposure(snap)))
                    t.start()
                    t.join()
                self.assertEqual(other_thread_exp, [dec('290')])
                # 退出上下文后立即可见原敞口（未污染缓存）
                self.assertEqual(world.engine.limits.exposure(snap), dec('290'))
                with world.engine.limits.override_intents('p-ov', {'ov-a': dict(o_a, quantity='bad')}):
                    self.assertEqual(world.engine.limits.exposure(snap), dec('290'))
                with world.engine.limits.override_intents('p-ov', {'ov-a': dict(o_a, quantity='-2')}):
                    self.assertEqual(world.engine.limits.exposure(snap), dec('290'))
            finally:
                world.close()

        # Part B: 端到端紧贴 available 边界（260 → 210：缩到 ~200 通过，缩到 ~220 仍报 total_notional_limit）
        for flag in ('1', '0'):
            for mode in ('shrink_to_200_passes', 'shrink_to_220_still_rejects'):
                with self.subTest(switch=flag, mode=mode), _shrink_env(flag), TemporaryDirectory() as tmp:
                    # 初始 max_total_open_usd=260，order_usd_max=130，每腿 ~125（双腿合计 ~250）
                    world, _ = _setup_taker_world(
                        tmp, prices=('10', '10.05'), init_depth='100',
                        order_usd_max=130, max_total_usd=260, depth_fraction=0.5,
                    )
                    try:
                        orig_check_pair = world.engine._check_pair
                        orig_send_plan = world.engine._send_plan
                        injected = [False]
                        seen_errors = []

                        def wrap_tight_check(intents):
                            # 进入 _check_pair 时可用总额度从 260 压到 210：
                            # DB 中原 INTENT 合计 ~250 > 210，必须依赖缩量 + override_intents 才能过 check_order
                            if not injected[0]:
                                injected[0] = True
                                world.engine.limits.total = dec('210')
                            try:
                                return orig_check_pair(intents)
                            except Exception as err:
                                seen_errors.append(str(err))
                                raise

                        def fake_plan_220(pair, insts, books, avail, now, **kw):
                            plan = orig_send_plan(pair, insts, books, avail, now, **kw)
                            # 强行返回 10.95（两腿共 ~220 > available=210），验证硬上限不被放宽
                            return dict(plan, quantity='10.95')

                        plan_cm = (
                            patch.object(world.engine, '_send_plan', side_effect=fake_plan_220)
                            if mode == 'shrink_to_220_still_rejects'
                            else _shrink_env(flag)
                        )
                        with patch.object(world.engine, '_check_pair', side_effect=wrap_tight_check), \
                                plan_cm:
                            pair = _open_one(world, f't-avail-{mode}-{flag}')

                        db_orders = [o for o in world.store.all_orders() if o['pair_id'] == pair['id']]
                        if flag == '1' and mode == 'shrink_to_200_passes':
                            self.assertTrue(all(o['state'] == 'TERMINAL' for o in db_orders))
                            db_pair = world.store.get_pair(pair['id'])
                            self.assertIn('send_resized_from', db_pair['sizing'])
                            self.assertLessEqual(
                                sum(dec(o['quantity']) * dec(o['price']) for o in db_orders),
                                dec('210'),
                            )
                        else:
                            self.assertTrue(all(o['state'] == 'UNSENT' for o in db_orders))
                            if flag == '1' and mode == 'shrink_to_220_still_rejects':
                                self.assertIn('total_notional_limit', seen_errors)
                    finally:
                        world.close()

    def test_idempotent_reentry_after_shrink(self):
        for flag in ('1', '0'):
            with self.subTest(switch=flag), _shrink_env('1'), TemporaryDirectory() as tmp:
                # 先在 switch='1' 下完成一次缩量发单落盘，再按 flag 测试重入语义
                world, depth_box = _setup_taker_world(
                    tmp, prices=('10', '10.05'), init_depth='20', order_usd_max=100, depth_fraction=0.5,
                )
                try:
                    place_calls = [0]
                    for leg_idx in (0, 1):
                        orig_place = world.venues[leg_idx].place

                        def _track_place(order, before_send=None, _op=orig_place):
                            if before_send:
                                before_send()
                            place_calls[0] += 1
                            return _op(order, lambda: None)

                        world.venues[leg_idx].place = _track_place

                    orig_check_pair = world.engine._check_pair
                    injected = [False]

                    def inject_shallow(intents):
                        if not injected[0]:
                            injected[0] = True
                            depth_box[0] = dec('14')
                            p = world.store.get_pair(intents[0]['pair_id'])
                            p['last_books'] = [b.to_dict() for b in world.market.books(world.instruments)]
                            world.store.pair(p)
                        return orig_check_pair(intents)

                    with patch.object(world.engine, '_check_pair', side_effect=inject_shallow):
                        pair = _open_one(world, f't-idem-{flag}')

                    self.assertEqual(place_calls[0], 2)
                    db_orders = sorted(
                        (o for o in world.store.all_orders() if o['pair_id'] == pair['id']),
                        key=lambda o: o['leg'],
                    )
                    self.assertTrue(all(o['state'] == 'TERMINAL' for o in db_orders))
                    q_new = db_orders[0]['quantity']
                    q_orig = db_orders[0]['intent_quantity']
                    self.assertLess(dec(q_new), dec(q_orig))

                    def make_reentry(qty_val):
                        return [
                            dict(
                                cid=o['cid'], pair_id=o['pair_id'], leg=o['leg'],
                                instrument=o['instrument'], side=o['side'],
                                position_side=o['position_side'], quantity=qty_val,
                                price=o['price'], reduce_only=o['reduce_only'],
                                role=o.get('role'), time_in_force=o.get('time_in_force', 'IOC'),
                            )
                            for o in db_orders
                        ]

                    with _shrink_env(flag):
                        # 1) 以 Q_new 重入：双开关均确认不重发
                        res_new = world.engine.executor.execute_pair(make_reentry(q_new))
                        self.assertEqual(place_calls[0], 2)
                        self.assertTrue(all(r['state'] == 'TERMINAL' and r['quantity'] == q_new for r in res_new))

                        # 2) 以 Q_orig 重入：switch='1' 确认不重发；switch='0' 抛 cid_intent_mismatch
                        if flag == '1':
                            res_orig = world.engine.executor.execute_pair(make_reentry(q_orig))
                            self.assertEqual(place_calls[0], 2)
                            self.assertTrue(all(r['state'] == 'TERMINAL' and r['quantity'] == q_new for r in res_orig))
                        else:
                            with self.assertRaisesRegex(ValueError, '^cid_intent_mismatch$'):
                                world.engine.executor.execute_pair(make_reentry(q_orig))

                        # 3) 以第三值 Q_bad 重入：双开关均抛 cid_intent_mismatch
                        q_bad = str(dec(q_new) + dec('0.11'))
                        with self.assertRaisesRegex(ValueError, '^cid_intent_mismatch$'):
                            world.engine.executor.execute_pair(make_reentry(q_bad))
                        self.assertEqual(place_calls[0], 2)
                finally:
                    world.close()

    def test_mid_pair_env_flip_keeps_wire_and_ledger_consistent(self):
        """Opus P2-3 回归：pair 执行中途翻转 CROSSEX_IOC_SEND_SHRINK，全链路锁定入口快照，绝不出现报文与账本量不一致。"""
        for start_flag, flip_to in (('0', '1'), ('1', '0')):
            with self.subTest(start_flag=start_flag, flip_to=flip_to), _shrink_env(start_flag), TemporaryDirectory() as tmp:
                world, depth_box = _setup_taker_world(
                    tmp, prices=('10', '10.05'), init_depth='20', order_usd_max=100, depth_fraction=0.5,
                )
                try:
                    captured = []

                    def gate_resp(method, target, raw_text, hdrs):
                        if method == 'POST' and target == '/api/v4/crossex/orders':
                            body = json.loads(raw_text)
                            return dict(order_id='g-flip-1', text=body['text'])
                        if method == 'GET' and target.startswith('/api/v4/crossex/orders/'):
                            last_post = next(c for c in reversed(captured) if c['venue'] == 'gate' and c['method'] == 'POST')
                            q = last_post['body']['qty']
                            return dict(order_id='g-flip-1', text=last_post['body']['text'],
                                        symbol=last_post['body']['symbol'], state='FILLED',
                                        executed_qty=q, executed_avg_price=last_post['body']['price'])
                        if method == 'GET' and '/trades' in target:
                            last_post = next(c for c in reversed(captured) if c['venue'] == 'gate' and c['method'] == 'POST')
                            q = last_post['body']['qty']
                            return [dict(order_id='g-flip-1', symbol=last_post['body']['symbol'],
                                         transaction_id='gt-flip-1', qty=q, price=last_post['body']['price'],
                                         fee='0', fee_coin='USDT', create_time=int(world.now * 1000))]
                        raise AssertionError(f'unexpected gate {method} {target}')

                    def bitget_resp(method, target, raw_text, hdrs):
                        if method == 'POST' and target == '/api/v3/trade/place-order':
                            body = json.loads(raw_text)
                            return dict(code='00000', data=dict(orderId='b-flip-1', clientOid=body['clientOid']))
                        if method == 'GET' and target.startswith('/api/v3/trade/order-info'):
                            last_post = next(c for c in reversed(captured) if c['venue'] == 'bitget' and c['method'] == 'POST')
                            q = last_post['body']['qty']
                            return dict(code='00000', data=dict(
                                orderId='b-flip-1', clientOid=last_post['body']['clientOid'],
                                symbol=last_post['body']['symbol'], category='USDT-FUTURES',
                                orderStatus='filled', cumExecQty=q, avgPrice=last_post['body']['price'],
                            ))
                        if method == 'GET' and target.startswith('/api/v3/trade/fills'):
                            last_post = next(c for c in reversed(captured) if c['venue'] == 'bitget' and c['method'] == 'POST')
                            q = last_post['body']['qty']
                            return dict(code='00000', data=dict(list=[dict(
                                orderId='b-flip-1', symbol=last_post['body']['symbol'],
                                execId='bt-flip-1', execQty=q, execPrice=last_post['body']['price'],
                                feeDetail=[dict(feeCoin='USDT', fee='0', deduction='no')],
                                createdTime=int(world.now * 1000),
                            )]))
                        raise AssertionError(f'unexpected bitget {method} {target}')

                    world.engine.executor.adapters = {
                        'crossex': CrossEx(_make_transport('gate', captured, gate_resp)),
                        'bitget': Bitget(_make_transport('bitget', captured, bitget_resp)),
                    }
                    orig_check_pair = world.engine._check_pair
                    flipped = [False]

                    def flip_inside_check_pair(intents):
                        if not flipped[0]:
                            flipped[0] = True
                            os.environ['CROSSEX_IOC_SEND_SHRINK'] = flip_to
                            depth_box[0] = dec('14')
                            p = world.store.get_pair(intents[0]['pair_id'])
                            p['last_books'] = [b.to_dict() for b in world.make_common_books()]
                            world.store.pair(p)
                        return orig_check_pair(intents)

                    with patch.object(world.engine, '_check_pair', side_effect=flip_inside_check_pair):
                        pair = _open_one(world, f't-flip-{start_flag}-{flip_to}')

                    posts = [c for c in captured if c['method'] == 'POST']
                    db_orders = {o['cid']: o for o in world.store.all_orders() if o['pair_id'] == pair['id']}
                    if start_flag == '0':
                        # 入口为 0，即使中途翻到 1 也全程按 0 拒单，零报文与账本分叉
                        self.assertEqual(len(posts), 0)
                        self.assertTrue(all(o['state'] == 'UNSENT' for o in db_orders.values()))
                    else:
                        # 入口为 1，即使中途翻到 0 也全程按 1 完成缩量，报文 qty 严格等于 DB SENT/TERMINAL quantity
                        self.assertEqual(len(posts), 2)
                        for post in posts:
                            cid = post['body'].get('text') or post['body'].get('clientOid')
                            self.assertEqual(post['body']['qty'], db_orders[cid]['quantity'])
                            self.assertLess(dec(post['body']['qty']), dec(db_orders[cid]['intent_quantity']))
                finally:
                    world.close()


if __name__ == '__main__':
    unittest.main()
