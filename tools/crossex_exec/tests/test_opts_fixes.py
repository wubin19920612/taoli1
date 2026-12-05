"""OptS（Phase B P1）回归测试：BTW 假收敛防护、maker_adverse_book 深度/陈旧分离、Prewarmer 优先级与 WS 可观测性、卖对冲+乘数紧急带。"""
from dataclasses import replace
from fractions import Fraction
import json
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

from tools.crossex_exec.external import route_symbol
from tools.crossex_exec.limits import HardLimits
from tools.crossex_exec.maker import authorize_reserved_hedge, quote_maker, select_hedge_price
from tools.crossex_exec.prewarm import Prewarmer
from tools.crossex_exec.trigger_bus import CandidateBus
from tools.crossex_exec.ws_books import BookView
from tools.fill_sim.core import Book, dec

from test_phase2_wp2 import NOW, certificate, inputs, opening, store
from test_phase3_direct_drive import desk, feed, step
import test_round7 as fixtures


@pytest.fixture
def sim():
    case = fixtures.EngineAdmissionTests()
    case.setUp()
    try:
        yield case
    finally:
        case.doCleanups()


def _setup_open_pair(sim, *, open_buy='3.0266', open_sell='3.0415', baseline='22.34', excess='26.89'):
    pair = sim.pair(('4', '4'))
    cfg = sim.engine.settings.read()
    pair.update(
        baseline_at_open=baseline,
        excess_at_open=excess,
        config_at_open=dict(version=cfg['version'], values=dict(
            cfg['values'],
            convergence_fraction='0.7',
            max_book_age_seconds='1',
            max_book_skew_ms='500',
        )),
    )
    pair['fill'].update(
        buy={'vwap': open_buy, 'notional': str(dec('4') * dec(open_buy))},
        sell={'vwap': open_sell, 'notional': str(dec('4') * dec(open_sell))},
        fee_a='.00014',
        fee_b='.00035',
    )
    sim.store.pair(pair)
    for o in sim.store.all_orders():
        o.update(vwap=open_buy if o['leg'] == 0 else open_sell, fee='0.002', accounting_pending=False)
        sim.store.save_order(o)
    from tools.crossex_exec.accounts import FeeSnapshot
    sim.accounts.fee_snapshots = {k: FeeSnapshot('.00035', sim.now[0]) for k in sim.market.mapping}
    return pair


def test_p1_1_track_uses_ws_books_and_blocks_skewed_converged_while_forced_exits_proceed(sim):
    """P1-1：track() 优先走 WS 双腿同步盘口避免假收敛；REST 兜底若超 skew/age 必须拦住自愿 converged，但不拦强制退出。"""
    pair = _setup_open_pair(sim)
    now = sim.now[0]
    instruments = list(sim.market.mapping.values())
    sim.engine.ws_markets = {i.market.key: i for i in instruments}
    # WS 双腿盘口仍高达 +43.27bps（未收敛），而 REST 盘口错误报出 +25bps（假收敛）
    ws_books = [
        Book([['3.0266', '100']], [['3.0267', '100']], now, now),
        Book([['3.0396', '100']], [['3.0397', '100']], now, now),
    ]
    fake_ws = Mock()
    fake_ws.read_books.return_value = (ws_books, SimpleNamespace(epochs=(), revisions=()))
    sim.engine.ws_books = fake_ws
    sim.market.books = lambda insts: [
        Book([['3.0300', '100']], [['3.0301', '100']], now, now),
        Book([['3.0375', '100']], [['3.0376', '100']], now, now),
    ][:len(insts)]

    sim.engine.track(pair)
    assert pair['state'] == 'OPEN' and pair.get('exit_reason') is None
    assert not any(r[0] == 'place' for r in sim.trace)

    # 关闭 WS，改走 REST，但双腿时差 800ms > 500ms skew：自愿 converged 必须被拦
    sim.engine.ws_books = None
    sim.engine.ws_markets = {}
    sim.market.books = lambda insts: [
        Book([['3.0350', '100']], [['3.0351', '100']], now, now),
        Book([['3.0340', '100']], [['3.0341', '100']], now - 0.8, now - 0.8),
    ][:len(insts)]
    sim.engine.track(pair)
    assert pair['state'] == 'OPEN' and pair.get('exit_reason') is None

    # 强制退出（max_age）即便存在 skew 也必须无条件平仓
    pair['opened_at'] = now - 7201
    sim.store.pair(pair)
    sim.engine.track(pair)
    assert pair['state'] == 'CLOSED' and pair['exit_reason'] == 'max_age'


def test_p1_1_close_pair_rechecks_execution_books_aborts_btw_false_converged_and_keeps_decision_books(sim):
    """P1-1：BTW 复现——决策盘口报 converged 但 80ms 后执行盘口跳回 +45bps 时，_close_pair 必须中止平仓；真收敛时独立保留 exit_decision_books。"""
    pair = _setup_open_pair(sim)
    now = sim.now[0]
    converged_books = [
        Book([['3.0360', '100']], [['3.0361', '100']], now, now),
        Book([['3.0350', '100']], [['3.0351', '100']], now, now),
    ]
    diverged_books = [
        Book([['3.0266', '100']], [['3.0267', '100']], now, now),
        Book([['3.0402', '100']], [['3.0403', '100']], now, now),
    ]
    calls = {'n': 0}

    def books_seq(insts):
        calls['n'] += 1
        return (converged_books if calls['n'] == 1 else diverged_books)[:len(insts)]

    sim.market.books = books_seq
    sim.engine.track(pair)
    # 必须中止平仓，状态维持 OPEN，0 平仓委托，且记录 CONVERGED_CLOSE_ABORTED
    assert pair['state'] == 'OPEN' and pair.get('exit_reason') is None
    assert pair.get('fill_sim_close') is None
    assert not any(r[0] == 'place' for r in sim.trace)
    aborted = [json.loads(e['value']) for e in sim.store.events() if e['kind'] == 'CONVERGED_CLOSE_ABORTED']
    assert len(aborted) == 1 and aborted[0]['reason'] == 'spread_diverged'

    # 当执行盘口同样确认真收敛且扣费净正时正常平仓，且 exit_decision_books 不被 last_books 覆盖
    exec_converged = [
        Book([['3.0370', '100']], [['3.0371', '100']], now, now),
        Book([['3.0345', '100']], [['3.0346', '100']], now, now),
    ]
    calls['n'] = 0

    def books_pass(insts):
        calls['n'] += 1
        return (converged_books if calls['n'] == 1 else exec_converged)[:len(insts)]

    sim.market.books = books_pass
    sim.engine.track(pair)
    assert pair['state'] == 'CLOSED' and pair['exit_reason'] == 'converged'
    assert pair['exit_decision_books'][0]['bids'][0][0] == '3.0360'
    assert pair['last_books'][0]['bids'][0][0] == '3.0370'


def test_p1_2_hedge_available_walks_full_depth_and_stale_gap_does_not_latch_adverse_fault():
    """P1-2：_hedge_available 走全深度（不限于前 5 档）；陈旧间隔只唤醒 urgent 不锁死 adverse fault；真实深度击穿仍保持粘性锁死。"""
    inst = inputs()['instruments'][0]
    key = inst.market.key
    views = {}
    bus = CandidateBus()
    bus.compile([inst], hedge_view=lambda k: views.get(k))
    now = 1000.0
    # 7 档盘口：前 5 档合计 0.5 < 0.7，但前 7 档合计 0.9 >= 0.7（均 <= 限价 101）
    asks_7 = tuple((Fraction(100 + n * Fraction(1, 10)), Fraction(1, 10)) for n in range(7))
    bids_1 = ((Fraction(99), Fraction(10)),)
    views[key] = BookView(bids=bids_1, asks=asks_7, received_at=now, exchange_at=now, shard_epoch=1, slot_epoch=1)
    with patch('tools.crossex_exec.trigger_bus.time.time', return_value=now):
        bus.register_hedge(key, 'buy', max_age=1.0, limit_price='101', remaining_qty='0.7')
    assert bus._hedge_valid is True and bus.hedge_fault(key) is False

    # 静默 1.2s 后收到一笔新鲜有效盘口：必须唤醒 urgent 复核，但不得锁死 hedge_fault
    old_view = views[key]
    fresh_view = BookView(bids=bids_1, asks=asks_7, received_at=now + 1.2, exchange_at=now + 1.2, shard_epoch=1, slot_epoch=2)
    views[key] = fresh_view
    bus.check_top(key, old_view, fresh_view, now + 1.2)
    assert bus.take_maker_urgent() is True
    assert bus.hedge_fault(key) is False and bus._hedge_valid is True

    # 真实深度击穿后立刻恢复：hedge_fault 必须保持粘性 True（锁定 test_phase3_direct_drive restored=True 契约）
    thin_view = BookView(bids=bids_1, asks=((Fraction(100), Fraction(1, 10)),), received_at=now + 1.3,
                         exchange_at=now + 1.3, shard_epoch=1, slot_epoch=3)
    views[key] = thin_view
    bus.check_top(key, fresh_view, thin_view, now + 1.3)
    assert bus.take_maker_urgent() is True and bus.hedge_fault(key) is True
    restored_view = BookView(bids=bids_1, asks=asks_7, received_at=now + 1.35, exchange_at=now + 1.35, shard_epoch=1, slot_epoch=4)
    views[key] = restored_view
    bus.check_top(key, thin_view, restored_view, now + 1.35)
    assert bus.hedge_fault(key) is True


def test_p1_3_prewarmer_funding_priority_and_cold_oi_interval():
    """P1-3：Prewarmer 资金费严格优先于同级 OI，冷门逐合约 OI 间隔延长至 180s（热点 120s），不破坏 0.8s 预算契约。"""
    inst_bn, inst_bg = inputs()['instruments']
    inst_cold = replace(inst_bn, market=replace(inst_bn.market, raw_symbol='ETHUSDT'),
                        spec=replace(inst_bn.spec, base='ETH'), symbol='BINANCE_FUTURE_ETH_USDT')
    now = 2000.0
    market = SimpleNamespace(clock=lambda: now, client=Mock())
    warmer = Prewarmer(market, Mock(), [inst_bn, inst_bg, inst_cold])
    warmer.current[inst_bn.market.key] = {'next': now + 3600, 'captured_at': now}
    warmer.current[inst_cold.market.key] = {'next': now + 3600, 'captured_at': now}
    warmer.hot[inst_bn.market.key] = now

    ranks = dict(warmer._jobs(now))
    assert ranks[('binance', 'info', '')] < ranks[('binance', 'funding', '')]
    assert ranks[('binance', 'funding', '')] == -1
    assert ranks[('binance', 'history', inst_cold.market.raw_symbol)] < ranks[('binance', 'oi', inst_cold.market.raw_symbol)]
    # 冷门新鲜 OI 降至 rank=5，严格低于冷门常规历史资金费刷新 (rank=4)
    warmer.history[inst_cold.market.key] = (now - 10, now + 1700, [])
    warmer.oi[inst_cold.market.key] = [{'openInterest': '1000'}]
    warmer.oi_at[inst_cold.market.key] = now - 10
    ranks_fresh = dict(warmer._jobs(now))
    assert ranks_fresh[('binance', 'history', inst_cold.market.raw_symbol)] < ranks_fresh[('binance', 'oi', inst_cold.market.raw_symbol)]

    # 校验逐合约 OI 刷新间隔：热点 120s、冷门 180s
    warmer.marks[inst_bn.market.raw_symbol] = {'symbol': inst_bn.market.raw_symbol, 'markPrice': '100', 'time': int(now * 1000)}
    warmer.marks[inst_cold.market.raw_symbol] = {'symbol': inst_cold.market.raw_symbol, 'markPrice': '100', 'time': int(now * 1000)}
    market.client.fetch.side_effect = lambda ex, url: {
        'symbol': inst_bn.market.raw_symbol if inst_bn.market.raw_symbol in url else inst_cold.market.raw_symbol,
        'openInterest': '1000',
        'time': int(now * 1000),
    }
    assert warmer._fetch(('binance', 'oi', inst_bn.market.raw_symbol)) == 120
    assert warmer._fetch(('binance', 'oi', inst_cold.market.raw_symbol)) == 180


def test_p1_3_ingest_ws_counts_maker_exclusive_dropped_and_sanitizes_review_failure(desk):
    """P1-3：Maker 独占导致的候选丢弃计入 ws_counts['maker_exclusive_dropped']；WS review_failed_closed 有界脱敏落盘。"""
    world, _ = desk
    engine = world.engine
    with patch('time.time', side_effect=engine.clock):
        books = world.market.books(world.instruments)
        ws = feed(engine, books)
        cand = ws.bus.pop()
        pair = engine.ingest_ws(cand)
        assert pair and pair['maker_phase'] == 'RESTING'

        # 活跃 Maker 存在期间再收到合法 WS 候选：计入 maker_exclusive_dropped
        before = engine.ws_counts['maker_exclusive_dropped']
        assert engine.ingest_ws(cand) is None
        assert engine.ws_counts['maker_exclusive_dropped'] == before + 1

    # 模拟未 claim 的 WS 候选在 _review_claimed 抛出携带敏感串的意外异常
    engine._ws_recent.clear()
    with patch('time.time', side_effect=engine.clock), \
         patch.object(engine, 'can_open', return_value=True), \
         patch.object(engine.settings, 'read', side_effect=RuntimeError('Bearer secret_jwt_xyz')):
        for idx in range(7):
            cand_i = replace(cand, token=replace(cand.token, revisions=(100 + idx, 100 + idx)))
            engine.ingest_ws(cand_i, now=cand.received_at)
    events = [json.loads(e['value']) for e in world.store.events() if e['kind'] == 'WS_REVIEW_FAILED_CLOSED']
    assert len(events) == 5  # 前 5 条立即落盘，之后 10s 限频
    for ev in events:
        assert ev['error_type'] == 'RuntimeError'
        assert 'secret_jwt_xyz' not in json.dumps(ev)


def test_optr_sell_hedge_emergency_band_and_1000_multiplier(store):
    """补齐 OptR 审查建议 ③：卖对冲（h=1）向下紧急带 + 1000 乘数（如 1000PEPE）方向与原生换算锁定。"""
    args = inputs()
    inst0, inst1 = args['instruments']
    # 模拟 1000PEPE：买 Maker 腿 0（multiplier=1），卖对冲腿 1（multiplier=1000，原生价格 = 共同价 * 1000）
    inst0 = replace(inst0, tick='0.00001', quantity_multiplier='1',
                    spec=replace(inst0.spec, qty_step='100', min_qty='100', min_notional='5', max_qty='10000000'))
    inst1 = replace(inst1, tick='0.01', quantity_multiplier='1000',
                    spec=replace(inst1.spec, qty_step='0.1', min_qty='0.1', min_notional='5', max_qty='10000'))
    args['instruments'] = [inst0, inst1]
    # 共同单位下：腿 0 bid=0.01000 / ask=0.01001；腿 1 bid=0.01006 / ask=0.01007（+60bps 价差）
    args['books'] = [
        Book([['0.01000', '500000']], [['0.01001', '500000']], NOW, NOW),
        Book([['0.01006', '500000']], [['0.01007', '500000']], NOW, NOW),
    ]
    args['taker_fees'] = ['0.00035', '0.00035']
    args['maker_fees'] = {inst0.market.key: '0.00014'}
    args['values'] = dict(args['values'], maker_enabled=1, maker_hedge_buffer_bps=2,
                          min_excess_bps=8, min_target_net_bps=2, convergence_fraction=0.7)
    args['baseline_bps'] = '15.0'
    quote = quote_maker(**args)
    res = quote['reservation']
    assert res['maker_leg'] == 0 and res['hedge_leg'] == 1
    limit = dec(res['hedge_limit_price'])
    emerg = dec(res['hedge_emergency_limit_price'])
    assert emerg < limit  # 卖对冲紧急带向下
    # 原生最小名义额按 emerg 计算也满足，且 hedge_max_usd 按原 limit（上界）计提
    assert dec(res['hedge_max_usd']) == dec(res['quantity']) * limit

    pair = dict(id='pepe1', state='OPENING', maker_phase='HEDGE_PENDING', entry_mode='maker_taker',
                baseline_at_open='15.0', instruments=[i.dump() for i in args['instruments']],
                maker_reservation=res, config_at_open=dict(values=args['values']), funding=args['funding'],
                certified_proof_anchor=certificate(store, NOW - 4, 1))
    store.pair(pair)
    qty = dec(res['quantity'])
    maker_ord = opening(pair, 0, str(qty), res['maker_price'], 'maker-pepe', state='TERMINAL',
                        time_in_force='POC', filled=str(qty), vwap=res['maker_price'], fee='0.0021',
                        accounting_pending=False)
    store.save_order(maker_ord)

    # 卖对冲盘口向下跌 20bps（落在 [emerg, limit) 内），同时 Maker 腿买多强平卖出跌了 60bps
    mid_px = limit - dec('0.00002')
    assert emerg <= mid_px < limit
    adverse_hedge = Book([[str(mid_px), '500000']], [[str(mid_px + dec('0.00001')), '500000']], NOW, NOW)
    adverse_maker = Book([['0.00994', '500000']], [['0.00995', '500000']], NOW, NOW)
    chosen, note = select_hedge_price(
        res, pair, adverse_hedge, adverse_maker, qty, args['instruments'],
        args['taker_fees'], NOW, 1, maker_fill_price=res['maker_price'])
    assert note == 'emergency_hedge' and emerg <= chosen <= mid_px

    # 验证原生 1000 乘数下 authorize_reserved_hedge 放行该价格、拒绝低于 emerg 的价格
    pos_key = '|'.join((*route_symbol(maker_ord['instrument']), 'long'))
    snap = dict(equity_by_venue=dict(crossex='200', bitget='200'), margins=[4, 4],
                liabilities=[], positions={pos_key: str(qty)},
                notionals={pos_key: str(qty * dec('0.00994'))},
                captured_at=NOW, snapshot_version=1)
    store.set_meta('account_equity_baseline', snap['equity_by_venue'])
    store.set_meta('account_snapshot_version', 1)
    store.set_meta('external_income', certificate(store, NOW, 1))
    limits = HardLimits(store, lambda: snap, clock=lambda: NOW)
    native_qty = str(qty / inst1.multiplier)
    native_px = str(chosen * inst1.multiplier)
    hedge_intent = opening(pair, 1, native_qty, native_px, 'hedge-pepe', time_in_force='IOC',
                           reserved_hedge_authorized=True)
    permit = authorize_reserved_hedge(store, limits, snap, pair, hedge_intent, NOW)
    assert dec(permit['price']) == dec(native_px)

    below_emerg_native = str((emerg - dec('0.00001')) * inst1.multiplier)
    over_intent = dict(hedge_intent, cid='hedge-pepe-over', price=below_emerg_native)
    with pytest.raises(ValueError, match='reserved_hedge_limit'):
        authorize_reserved_hedge(store, limits, snap, pair, over_intent, NOW)


def test_p1_1_voluntary_converged_upgrades_to_forced_loss_limit_immediately(sim):
    """OptS R1 [高]：决策盘口报 converged 但执行盘口已命中强制止损 loss_limit 时，必须当轮直接以 loss_limit 平仓，绝不推迟。"""
    pair = _setup_open_pair(sim)
    now = sim.now[0]
    converged_books = [
        Book([['3.0360', '100']], [['3.0361', '100']], now, now),
        Book([['3.0350', '100']], [['3.0351', '100']], now, now),
    ]
    # 执行盘口暴跌至买腿 2.90 / 卖腿 3.10（未实现亏损远超 1% 名义额，触发 loss_limit）
    loss_limit_books = [
        Book([['2.9000', '100']], [['2.9001', '100']], now, now),
        Book([['3.0999', '100']], [['3.1000', '100']], now, now),
    ]
    calls = {'n': 0}

    def books_seq(insts):
        calls['n'] += 1
        return (converged_books if calls['n'] == 1 else loss_limit_books)[:len(insts)]

    sim.market.books = books_seq
    sim.engine.track(pair)
    assert calls['n'] == 2  # 复用 prefetched，无多余盘口读取
    assert pair['state'] == 'CLOSED'
    assert pair['exit_reason'] == 'loss_limit'
    assert not [e for e in sim.store.events() if e['kind'] == 'CONVERGED_CLOSE_ABORTED']


def test_p1_1_voluntary_precheck_rest_error_keeps_pair_open_without_exit_reason(sim):
    """OptS R1 [中]：自愿 converged 预检读盘口抛错时必须维持 OPEN 且不写 exit_reason，确保下轮仍执行盘口复核。"""
    pair = _setup_open_pair(sim)
    now = sim.now[0]
    converged_books = [
        Book([['3.0360', '100']], [['3.0361', '100']], now, now),
        Book([['3.0350', '100']], [['3.0351', '100']], now, now),
    ]
    diverged_books = [
        Book([['3.0266', '100']], [['3.0267', '100']], now + 4, now + 4),
        Book([['3.0402', '100']], [['3.0403', '100']], now + 4, now + 4),
    ]
    calls = {'n': 0}

    def books_fail_on_exec(insts):
        calls['n'] += 1
        if calls['n'] == 1:
            return converged_books[:len(insts)]
        raise RuntimeError('rest_timeout')

    sim.market.books = books_fail_on_exec
    with pytest.raises(RuntimeError, match='rest_timeout'):
        sim.engine.track(pair)
    assert pair['state'] == 'OPEN'
    assert pair.get('exit_reason') is None
    assert pair.get('fill_sim_close') is None
    assert pair.get('close_attempts', 0) == 0
    assert pair['next_close'] == now + 3
    aborted = [json.loads(e['value']) for e in sim.store.events() if e['kind'] == 'CONVERGED_CLOSE_ABORTED']
    assert len(aborted) == 1 and aborted[0]['reason'] == 'RuntimeError'

    # 4s 后再次进入 converged 但执行盘口发散：因为未写入 exit_reason，仍走自愿复核并安全中止
    sim.now[0] = now + 4
    conv2 = [
        Book([['3.0360', '100']], [['3.0361', '100']], now + 4, now + 4),
        Book([['3.0350', '100']], [['3.0351', '100']], now + 4, now + 4),
    ]
    calls['n'] = 0
    sim.market.books = lambda insts: (conv2 if (calls.update(n=calls['n'] + 1) or calls['n'] == 1) else diverged_books)[:len(insts)]
    sim.engine.track(pair)
    assert pair['state'] == 'OPEN' and pair.get('exit_reason') is None
    assert not any(r[0] == 'place' for r in sim.trace)


def test_p1_1_voluntary_precheck_partial_none_book_aborts_cleanly_without_stop_lock(sim):
    """OptS R2 [中]：REST partial=True 返回 [book, None] 时不得抛 AttributeError 触发 cycle_failed_closed 停止锁。"""
    pair = _setup_open_pair(sim)
    now = sim.now[0]
    converged_books = [
        Book([['3.0360', '100']], [['3.0361', '100']], now, now),
        Book([['3.0350', '100']], [['3.0351', '100']], now, now),
    ]
    calls = {'n': 0}

    def books_partial_none(insts):
        calls['n'] += 1
        if calls['n'] == 1:
            return converged_books[:len(insts)]
        return [converged_books[0], None][:len(insts)]

    sim.market.books = books_partial_none
    sim.engine.track(pair)
    assert pair['state'] == 'OPEN' and pair.get('exit_reason') is None
    assert not sim.engine.stops
    assert not any(r[0] == 'place' for r in sim.trace)
    aborted = [json.loads(e['value']) for e in sim.store.events() if e['kind'] == 'CONVERGED_CLOSE_ABORTED']
    assert len(aborted) == 1 and aborted[0]['reason'] == 'close_book_stale_or_skew'


