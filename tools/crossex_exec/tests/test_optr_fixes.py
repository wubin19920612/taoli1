"""OptR（Phase A P0）回归测试：对冲紧急带、事务内只读缓存、在途发单推迟 publish、拒因保真。"""
from dataclasses import replace
from unittest.mock import Mock, patch

import pytest

from tools.crossex_exec.background import SnapshotCache
from tools.crossex_exec.baseline import Baseline, pair_key
from tools.crossex_exec.engine import Engine
from tools.crossex_exec.execution import Executor
from tools.crossex_exec.maker import (
    authorize_reserved_hedge,
    quote_maker,
    release_edge,
    select_hedge_price,
)
from tools.crossex_exec.settings import SCHEMA
from tools.crossex_exec.storage import Store
from tools.fill_sim.core import Book, dec

from test_phase2_wp2 import NOW, certificate, hedge_case, inputs, opening, scenario, store
from test_phase2_wp3 import desk, finish, reserve, step


def test_p0_1_clo_emergency_hedge_rescues_within_reserved_band(store):
    """CLO 场景：Maker 成交后对冲盘口越过原 2bps 限价但在 30bps 紧急带内且对冲优于强平，应放行对冲。"""
    args = inputs()
    inst0, inst1 = args['instruments']
    # 模拟 CLO：tick=0.00001 (~3.9bps), Bybit Maker 卖 0.02557, Binance 买对冲原 ask=0.02544
    inst0 = replace(inst0, tick='0.00001', spec=replace(inst0.spec, qty_step='1', min_qty='1', min_notional='5', max_qty='100000'))
    inst1 = replace(inst1, tick='0.00001', spec=replace(inst1.spec, qty_step='1', min_qty='1', min_notional='5', max_qty='100000'))
    args['instruments'] = [inst0, inst1]
    args['books'] = [
        Book([['0.02543', '5000'], ['0.02542', '5000']], [['0.02544', '5000'], ['0.02545', '5000']], NOW, NOW),
        Book([['0.02556', '5000'], ['0.02555', '5000']], [['0.02557', '5000'], ['0.02558', '5000']], NOW, NOW),
    ]
    args['taker_fees'] = ['0.00035', '0.00035']
    args['maker_fees'] = {inst1.market.key: '0.00014'}
    args['values'] = dict(args['values'], maker_enabled=1, maker_hedge_buffer_bps=2,
                          min_excess_bps=8, min_target_net_bps=2, convergence_fraction=0.7)
    args['baseline_bps'] = '22.0'
    quote = quote_maker(**args)
    res = quote['reservation']
    assert res['maker_leg'] == 1 and res['hedge_leg'] == 0
    assert dec(res['hedge_limit_price']) == dec('0.02545')
    # 30bps 紧急上界应为 ceil_tick(0.02545 * 1.003, 0.00001) = 0.02553
    assert dec(res['hedge_emergency_limit_price']) == dec('0.02553')
    assert dec(res['hedge_max_usd']) == dec(res['quantity']) * dec('0.02553')
    assert dec(res['reserved_upper_price'][0]) == dec('0.02553')

    pair = dict(id='clo1', state='OPENING', maker_phase='HEDGE_PENDING', entry_mode='maker_taker',
                baseline_at_open='22.0', instruments=[i.dump() for i in args['instruments']],
                maker_reservation=res, config_at_open=dict(values=args['values']), funding=args['funding'],
                certified_proof_anchor=certificate(store, NOW - 4, 1))
    store.pair(pair)
    qty = res['quantity']
    maker_ord = opening(pair, 1, qty, res['maker_price'], 'maker-clo', state='TERMINAL',
                        time_in_force='POC', filled=qty, vwap=res['maker_price'], fee='0.0021',
                        accounting_pending=False)
    store.save_order(maker_ord)
    # 对冲盘口跳到 0.02552（+27.5bps），同时 Maker 强平买回盘口已到 0.02574（+66.5bps）
    adverse_hedge = Book([['0.02551', '5000']], [['0.02552', '5000']], NOW, NOW)
    adverse_maker = Book([['0.02572', '5000']], [['0.02574', '5000']], NOW, NOW)
    chosen, note = select_hedge_price(
        res, pair, adverse_hedge, adverse_maker, qty, args['instruments'],
        args['taker_fees'], NOW, 1, maker_fill_price=res['maker_price'])
    assert note == 'emergency_hedge'
    assert dec('0.02552') <= chosen <= dec('0.02553')

    # authorize_reserved_hedge 与 release_edge 均放行该紧急价，同时超界价格必被拒
    from tools.crossex_exec.external import route_symbol
    pos_key = '|'.join((*route_symbol(maker_ord['instrument']), 'short'))
    snap = dict(equity_by_venue=dict(crossex='200', bitget='200'), margins=[4, 4],
                liabilities=[], positions={pos_key: qty},
                notionals={pos_key: str(dec(qty) * dec('0.02574'))},
                captured_at=NOW, snapshot_version=1)
    store.set_meta('account_equity_baseline', snap['equity_by_venue'])
    store.set_meta('account_snapshot_version', 1)
    store.set_meta('external_income', certificate(store, NOW, 1))
    from tools.crossex_exec.limits import HardLimits
    limits = HardLimits(store, lambda: snap, clock=lambda: NOW)
    hedge_intent = opening(pair, 0, qty, str(chosen), 'hedge-clo', time_in_force='IOC',
                           reserved_hedge_authorized=True)
    permit = authorize_reserved_hedge(store, limits, snap, pair, hedge_intent, NOW)
    assert dec(permit['price']) == chosen
    limits.check_order(hedge_intent)

    # 超过紧急带的价格必须被硬拒
    over_intent = dict(hedge_intent, cid='hedge-over', price='0.02554')
    with pytest.raises(ValueError, match='reserved_hedge_limit'):
        authorize_reserved_hedge(store, limits, snap, pair, over_intent, NOW)

    # 若强平成本比对冲更低，必须选择放弃对冲转 REDUCING
    cheap_reduce_maker = Book([['0.02556', '5000']], [['0.02557', '5000']], NOW, NOW)
    very_bad_hedge = Book([['0.02552', '5000']], [['0.02553', '5000']], NOW, NOW)
    chosen2, note2 = select_hedge_price(
        res, pair, very_bad_hedge, cheap_reduce_maker, qty, args['instruments'],
        args['taker_fees'], NOW, 1, maker_fill_price=res['maker_price'])
    assert chosen2 is None and note2 == 'hedge_worse_than_reduce'


def test_p0_2_in_transaction_reads_use_committed_cache_and_preserve_rollback_safety(tmp_path):
    """P0-2：未写 baseline/meta 的 BEGIN IMMEDIATE 事务应零全扫复用已提交缓存；有写入/回滚时必须退回精确读且不污染缓存。"""
    with Store(tmp_path / 'optr.db') as store:
        base = Baseline(store, clock=lambda: NOW)
        key = pair_key('BTC', 'binance', 'bitget')
        samples = [(key, int((NOW - n * 30) // 30), NOW - n * 30, '10') for n in range(361)]
        store.add_baseline_samples(samples, NOW)
        # 预热 WindowCache 与 baseline_state
        warm = base.status('BTC', 'binance', 'bitget', NOW, persist_unchanged=True)
        assert warm['ready'] is True
        # 预热 _ro_cache
        store.set_meta('universe_decisions', {'BTC': {'category': 'crypto', 'markets': []}})
        first_dec = store.universe_decisions_snapshot()
        assert 'BTC' in first_dec

        # 在未写 baseline/meta 的 BEGIN IMMEDIATE 事务内，baseline_window 应命中缓存零 SQL 扫样（含 until 超过 previous.until 且无新插入），status 不落盘
        with store.transaction():
            rev, inc, added = store.baseline_window(key, NOW - 21600, NOW, base._cache.get(key))
            assert rev is not None and inc is True and added == []
            rev_fwd, inc_fwd, added_fwd = store.baseline_window(key, NOW - 21580, NOW + 20, base._cache.get(key))
            assert rev_fwd == rev and inc_fwd is True and added_fwd == []
            with patch.object(store, 'save_baseline_state', side_effect=AssertionError('should not write')):
                st_in_txn = base.status('BTC', 'binance', 'bitget', NOW, persist_unchanged=False)
            assert st_in_txn['baseline_bps'] == warm['baseline_bps']
            # _read_projection 在未写该 key 时命中 _ro_cache
            assert store.universe_decisions_snapshot() is first_dec

        # 回滚保护：事务内插入样本并回滚，绝不可污染 WindowCache 或 _ro_cache
        with pytest.raises(RuntimeError, match='abort'):
            with store.transaction():
                store.add_baseline_samples([(key, int((NOW + 30) // 30), NOW + 30, '999')], NOW + 30)
                rev2, inc2, rows2 = store.baseline_window(key, NOW - 21600, NOW + 30, base._cache.get(key))
                assert rev2 is None and inc2 is False and any(bps == '999' for _, bps in rows2)
                store.set_meta('universe_decisions', {'ETH': {'category': 'crypto', 'markets': []}})
                assert 'ETH' in store.universe_decisions_snapshot()
                raise RuntimeError('abort')
        # 回滚后旧值完好
        assert 'BTC' in store.universe_decisions_snapshot() and 'ETH' not in store.universe_decisions_snapshot()
        st_after = base.status('BTC', 'binance', 'bitget', NOW + 30, persist_unchanged=False)
        assert st_after['baseline_bps'] == '10'


def test_p0_3_refresh_accounts_yields_bounded_at_5s_cadence_and_never_skips_publish(desk):
    """P0-3：稳态 5s 节拍遇到在途发单应有界礼让（≤0.5s），从不跳过 publish 以严守 10s TTL；接近 TTL 时预算归零立即发布。"""
    import threading
    import time
    world, _ = desk
    eng = world.engine
    assert eng.risk == 'RUN'
    assert world.store.meta('external_income')['verified'] is True

    # 1) 稳态 5s 节拍：old_age = 5.3s，有界礼让等待在途发单在 60ms 后结束，随后正常 publish
    world.now += 5.3
    eng.executor.owned['cid-inflight'] = 1
    def release_soon():
        time.sleep(0.06)
        eng.executor.owned.pop('cid-inflight', None)
    t = threading.Thread(target=release_soon, daemon=True)
    t.start()
    try:
        eng.refresh_accounts()
        t.join(2)
        events = [e for e in world.store.events() if e['kind'] == 'ACCOUNT_PUBLISH_YIELDED']
        assert len(events) == 1
        assert '"cleared":true' in events[0]['value']
        # 从不跳过 publish：发布完成后快照已更新，绝不拖过 10s TTL
        assert world.store.meta('external_income')['reason'] == 'external_refresh_pending'
        assert eng.account_cache.at == world.now
    finally:
        eng.executor.owned.pop('cid-inflight', None)

    # 2) 接近 10s TTL（old_age = 9.2s）时礼让预算必须归零，立即 publish 不额外等待
    eng.risk = 'RUN'
    world.now += 9.2
    eng.executor.owned['cid-late'] = 1
    try:
        assert eng._yield_budget_for_publish(world.now) == 0.0
        eng.refresh_accounts()
        events = [e for e in world.store.events() if e['kind'] == 'ACCOUNT_PUBLISH_YIELDED']
        assert len(events) == 1  # 未再次等待
        assert eng.account_cache.at == world.now
    finally:
        eng.executor.owned.pop('cid-late', None)


def test_p0_4_hedge_rejection_and_sanitize_recorded(desk):
    """P0-4：对冲在 release 失败时保留脱敏原因到 pair.hedge_rejection 和 HEDGE_REJECTED 事件。"""
    world, tape = desk
    eng = world.engine
    pair = reserve(world)
    tape.match(pair['fill']['quantity'])
    for _ in range(3):
        pair = step(world, pair)
        if pair['maker_phase'] == 'HEDGE_PENDING':
            break
    assert pair['maker_phase'] == 'HEDGE_PENDING'
    with patch.object(eng, '_maker_release', side_effect=ValueError('secret api key leaked!')):
        step(world, pair)
    updated = world.store.get_pair(pair['id'])
    assert updated['maker_phase'] == 'REDUCING'
    assert updated['hedge_rejection'] == dict(stage='release', reason='ValueError')
    evs = [e for e in world.store.events() if e['kind'] == 'HEDGE_REJECTED']
    assert evs and 'secret' not in evs[-1]['value']


def test_p0_1_maker_release_skips_new_entry_baseline_gate_for_hedge_open(desk):
    """P0-1：已成交后的 hedge_open 不应被 baseline_changed/outlier 开仓级门禁拦死，但停止锁仍立即生效。"""
    world, tape = desk
    eng = world.engine
    pair = reserve(world)
    tape.match(pair['fill']['quantity'])
    for _ in range(3):
        pair = step(world, pair)
        if pair['maker_phase'] == 'HEDGE_PENDING':
            break
    assert pair['maker_phase'] == 'HEDGE_PENDING'
    eng.phase3_mode = 3
    with patch.object(eng, '_runtime_current', return_value=True), \
         patch.object(eng, '_top_pricing', side_effect=AssertionError('new-entry _top_pricing must not run on hedge_open')), \
         patch.object(eng.opening_limits, 'outlier', side_effect=AssertionError('new-entry outlier must not run on hedge_open')):
        pair = step(world, pair)
    assert pair['maker_phase'] == 'SETTLING'

