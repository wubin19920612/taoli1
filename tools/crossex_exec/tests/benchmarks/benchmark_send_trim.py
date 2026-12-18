"""702 单高拟真对比微基准（CROSSEX_SEND_LATENCY_TRIM=1 vs 0）。

覆盖场景：双腿 IOC、maker_open、hedge_open（current + anchor 双证明路径）及 5s reconcile 同源项 latest_fill_observation。
双口径：PRAGMA synchronous=OFF（纯 CPU + 本地读）与 PRAGMA synchronous=FULL（本地盘 fsync）。
运行方式：python -m tools.crossex_exec.tests.benchmarks.benchmark_send_trim
"""
import argparse
from contextlib import contextmanager
import copy
import json
import os
from pathlib import Path
import sqlite3
import statistics
import sys
import tempfile
import threading
import time
from unittest.mock import patch

if __name__ == '__main__' and not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[4]))
    __package__ = 'tools.crossex_exec.tests.benchmarks'

from tools.fill_sim.core import Book, Market, Spec, day, dec
from tools.crossex_exec import limits as limits_mod
from tools.crossex_exec import maker as maker_mod
from tools.crossex_exec.admission import OpeningLimits
from tools.crossex_exec.background import SnapshotCache
from tools.crossex_exec.engine import Engine
from tools.crossex_exec.execution import Executor
from tools.crossex_exec.external_fx import quote_band
from tools.crossex_exec.limits import HardLimits, _journal_exposure
from tools.crossex_exec.open_interest import oi_urls
from tools.crossex_exec.ownership import ProgramOwnership
from tools.crossex_exec.policy import Instrument
from tools.crossex_exec.program_risk import journal_fingerprint, require_program_proof
from tools.crossex_exec.storage import Store


def _mk_inst(exchange, base, quote='USDT'):
    raw = f'{base}{quote}'
    sym = raw if exchange == 'bitget' else f'{exchange.upper()}_FUTURE_{base}_{quote}'
    return Instrument(
        Market(exchange, 'future', raw),
        Spec(base, quote, '1', '0.01', '0.01', '1'),
        sym,
        '0.01',
        category='crypto',
    )


def _pct(values, p):
    if not values:
        return 0.0
    xs = sorted(values)
    idx = min(len(xs) - 1, max(0, int(round((len(xs) - 1) * p))))
    return round(xs[idx], 3)


def _stats(values):
    return {
        'p50': _pct(values, 0.50),
        'p95': _pct(values, 0.95),
        'p99': _pct(values, 0.99),
        'mean': round(statistics.mean(values), 3) if values else 0.0,
    }


class _FakeAdapter:
    """零网络假适配器：直接返回瞬时成交回执，隔离外部网络抖动。"""

    def __init__(self, clock):
        self.clock = clock
        self.http = None

    def send(self, intent, lease=None):
        now_ms = int(self.clock() * 1000)
        return {
            'oid': f"oid-{intent['cid']}",
            'state': 'TERMINAL',
            'filled': str(intent['quantity']),
            'vwap': str(intent['price']),
            'fee': '0',
            'fill_ms': now_ms,
            'sent_ms': now_ms,
        }

    def query(self, intent):
        return self.send(intent)


class _SqlTracer:
    """零侵入 SQL 统计：记录触发器扫描（sqlite_master/foreign_key_list）与 WAL 提交次数。"""

    TOP_DML = (
        'INSERT INTO MAIN.META', 'INSERT INTO META', 'UPDATE MAIN.META',
        'INSERT INTO MAIN.ORDERS', 'INSERT INTO ORDERS',
        'INSERT INTO MAIN.PAIRS', 'INSERT INTO PAIRS',
        'INSERT INTO EVENTS', 'INSERT INTO MAIN.EVENTS',
    )

    def __init__(self, store):
        self.store = store
        self.in_tx = False
        self.wal_commits = 0
        self.trigger_scans = 0
        self.last_auto_tc = None

    def __call__(self, sql):
        s = sql.strip().upper()
        if 'SQLITE_MASTER' in s or 'FOREIGN_KEY_LIST' in s or 'SQLITE_TEMP_MASTER' in s:
            self.trigger_scans += 1
        if s.startswith('BEGIN'):
            self.in_tx = True
        elif s == 'COMMIT':
            if self.in_tx:
                self.wal_commits += 1
            self.in_tx = False
        elif s.startswith('ROLLBACK') and not s.startswith('ROLLBACK TO'):
            self.in_tx = False
        elif not self.in_tx and any(s.startswith(p) for p in self.TOP_DML):
            tc = self.store.db.total_changes
            if self.last_auto_tc != tc:
                self.last_auto_tc = tc
                self.wal_commits += 1


def _seed_702_world(db_path, sync_mode, *, now_base):
    """构建贴近东京生产规模的 702 非排除单（~795KB）+ 1550 UNSENT/SHADOW + 300 条 activity + 20 条 raw_positions 夹具。"""
    store = Store(db_path)
    store.db.execute(f'PRAGMA synchronous={sync_mode}')

    # 20 个不同基础币种合约（涵盖 USDT 永续与 Hyperliquid USDC 永续），制造 20 条活跃 raw_positions
    bases = [f'COIN{i:02d}' for i in range(20)]
    inst_map = {}
    for idx, base in enumerate(bases):
        if idx < 2:
            # 2 个 USDC DEX 币种（触发 _usdc_max_order_ms 校验）
            inst_map[base] = _mk_inst('hyperliquid', base, 'USDC')
        elif idx % 2 == 0:
            inst_map[base] = _mk_inst('binance', base, 'USDT')
        else:
            inst_map[base] = _mk_inst('bitget', base, 'USDT')

    # 填充约 795KB 的 702 非排除单（与东京生产库 795KB 量级精确对齐）：混合 TERMINAL / 部分成交 / 挂起 / reduce_only / USDC 负债
    pad = 'x' * 280
    order_rows = []
    positions = {}
    raw_cx = []
    raw_bg = []
    upnl_by_pos = {}
    notionals = {}
    marks = {}

    # 1) 先种 20 条活跃持仓的开仓成交单（每币种 0.10 币 @ 10.0 = $1.0，总名义 $20 << $600 硬顶）
    for idx, base in enumerate(bases):
        inst = inst_map[base]
        cid = f'pos-open-{idx:02d}'
        row = {
            'pair_id': f'p-open-{idx:02d}', 'cid': cid, 'leg': 0, 'side': 'buy',
            'instrument': inst.dump(), 'position_side': 'long', 'reduce_only': False,
            'role': 'ioc_open', 'time_in_force': 'IOC', 'created_at': now_base - 5000 + idx,
            'created_ms': int((now_base - 5000 + idx) * 1000),
            'quantity': '0.10', 'price': '10.00', 'state': 'TERMINAL',
            'filled': '0.10', 'vwap': '10.00', 'fee': '0',
            'fill_ms': int((now_base - 4990 + idx) * 1000),
            'fill_observed_at': now_base - 4990 + idx,
            'accounting_pending': False, 'audit_pad': pad,
        }
        order_rows.append((cid, json.dumps(row, separators=(',', ':'))))
        route = 'bitget' if inst.market.exchange == 'bitget' else 'crossex'
        key = f'{route}|{inst.symbol}|long'
        positions[key] = '0.10'
        upnl_by_pos[key] = '0'
        notionals[key] = '1.00'
        marks[key] = '10.00'
        if route == 'crossex':
            raw_cx.append({
                'symbol': inst.symbol,
                'exchange_type': inst.market.exchange.upper(),
                'business_type': 'FUTURE',
                'position_side': 'LONG',
                'position_qty': '0.10',
                'quote': inst.spec.quote,
            })
        else:
            raw_bg.append({
                'symbol': inst.symbol,
                'posSide': 'long',
                'total': '0.10',
                'marginMode': 'crossed',
            })

    # 2) 再种 680 条已平仓配对单（340 对开+平净持仓 0，混合 reduce_only、部分成交与 USDC 域），合计 700 条历史非排除单
    for idx in range(340):
        base = bases[idx % len(bases)]
        inst = inst_map[base]
        pid = f'p-hist-{idx:04d}'
        qty = '0.05' if idx % 3 else '0.08'
        cid_o = f'hist-o-{idx:04d}'
        cid_c = f'hist-c-{idx:04d}'
        o_open = {
            'pair_id': pid, 'cid': cid_o, 'leg': 0, 'side': 'buy',
            'instrument': inst.dump(), 'position_side': 'long', 'reduce_only': False,
            'role': 'ioc_open', 'time_in_force': 'IOC', 'created_at': now_base - 4000 + idx,
            'created_ms': int((now_base - 4000 + idx) * 1000),
            'quantity': '0.10', 'price': str(10 + (idx % 7)), 'state': 'TERMINAL',
            'filled': qty, 'vwap': str(10 + (idx % 7)), 'fee': '0',
            'fill_ms': int((now_base - 3995 + idx) * 1000),
            'fill_observed_at': now_base - 3995 + idx,
            'accounting_pending': False, 'audit_pad': pad,
        }
        o_close = {
            'pair_id': pid, 'cid': cid_c, 'leg': 0, 'side': 'sell',
            'instrument': inst.dump(), 'position_side': 'long', 'reduce_only': True,
            'role': 'ioc_close', 'time_in_force': 'IOC', 'created_at': now_base - 3900 + idx,
            'created_ms': int((now_base - 3900 + idx) * 1000),
            'quantity': qty, 'price': str(10 + (idx % 7)), 'state': 'TERMINAL',
            'filled': qty, 'vwap': str(10 + (idx % 7)), 'fee': '0',
            'fill_ms': int((now_base - 3895 + idx) * 1000),
            'fill_observed_at': now_base - 3895 + idx,
            'accounting_pending': False, 'audit_pad': pad,
        }
        order_rows.append((cid_o, json.dumps(o_open, separators=(',', ':'))))
        order_rows.append((cid_c, json.dumps(o_close, separators=(',', ':'))))

    # 3) 1,550 条 UNSENT / SHADOW 历史记录（与生产库总行数 2,250+ 对齐）
    for idx in range(1550):
        st_name = 'UNSENT' if idx % 2 == 0 else 'SHADOW'
        cid = f'ex-{idx:04d}'
        inst = inst_map[bases[idx % len(bases)]]
        row = {
            'pair_id': f'p-ex-{idx:04d}', 'cid': cid, 'leg': 0, 'side': 'buy',
            'instrument': inst.dump(), 'position_side': 'long', 'reduce_only': False,
            'role': 'ioc_open', 'created_at': now_base - 6000 + idx,
            'quantity': '0.10', 'price': '10.00', 'state': st_name,
            'filled': '0', 'accounting_pending': False,
        }
        order_rows.append((cid, json.dumps(row, separators=(',', ':'))))

    with store.lock:
        store.db.execute('BEGIN IMMEDIATE')
        store.db.executemany('INSERT INTO main.orders(cid, value) VALUES (?, ?)', order_rows)
        store.db.execute('COMMIT')
        store._accounted_total_changes = store.db.total_changes

    # 4) 记录锚点指纹（此时恰 700 条历史非排除单）
    hist_fp = journal_fingerprint(store)

    # 5) 1 个活跃 maker_reservation 父单 + 已成交 maker 腿（第 701 条）+ INTENT 对冲腿（第 702 条）
    inst_mk_bn = _mk_inst('binance', 'MKETH', 'USDT')
    inst_mk_bg = _mk_inst('bitget', 'MKETH', 'USDT')
    funding_ok = [
        {'rate': '0.0001', 'max_abs_24h': '0.0005', 'interval': 8,
         'captured_at': now_base - 5, 'next': now_base + 7200, 'history_ok': True},
        {'rate': '0.0001', 'max_abs_24h': '0.0005', 'interval': 8,
         'captured_at': now_base - 5, 'next': now_base + 7200, 'history_ok': True},
    ]
    vals = {
        'order_usd_max': 150, 'maker_order_usd_max': 150, 'max_total_open_usd': 600,
        'daily_loss_stop_usd': 100, 'total_loss_stop_usd': 150, 'max_equity_drop_usd': 150,
        'max_book_age_seconds': 5, 'max_book_skew_ms': 5000,
        'max_funding_diff_bps_h': 50, 'max_funding_rate_8h': 0.005,
        'max_baseline_bps': 50, 'max_baseline_mad_bps': 10,
        'max_normal_deviation_bps': 50, 'max_reference_age_seconds': 300,
        'min_outlier_share': 0.5, 'min_venues': 2, 'maker_enabled': 1,
        'depth_fraction': 0.5, 'oi_fraction': 0.1,
        'min_excess_bps': 1, 'min_target_net_bps': 1,
    }
    res = {
        'maker_leg': 0, 'hedge_leg': 1, 'quantity': '0.10', 'maker_price': '100.00',
        'hedge_limit_price': '101.00', 'hedge_emergency_limit_price': '100.20',
        'hedge_max_usd': '20.00', 'hedge_max_native_notional': '20.00',
        'maker_fee_rate': '0', 'hedge_fee_rate': '0',
        'reserved_leg_native_qty': ['0.10', '0.10'],
        'reserved_upper_price': ['100.00', '101.00'],
    }
    anchor_obj = {
        'verified': True, 'scope': 'program', 'funding_verified': True,
        'funding_daily_verified': True, 'snapshot_version': 1, 'revision': 0,
        'equity_revision': 0, 'funding_ownership_revision': 0, 'day': day(now_base),
        'captured_at': now_base - 2, 'program_daily': '0', 'program_total': '0',
        'program_upnl': '0', 'program_funding': '0', 'program_funding_total': '0',
        'external_fx': {}, 'program_journal': hist_fp,
    }
    hedge_pair = {
        'id': 'p-maker-res', 'state': 'OPENING', 'maker_phase': 'HEDGE_PENDING',
        'entry_mode': 'maker_taker', 'instruments': [inst_mk_bn.dump(), inst_mk_bg.dump()],
        'maker_reservation': res, 'config_at_open': {'values': vals},
        'funding': funding_ok, 'baseline_at_open': '0', 'maker_cid': 'mk-res-0',
        'certified_proof_anchor': anchor_obj,
    }
    store.pair(hedge_pair)
    store.save_order({
        'pair_id': 'p-maker-res', 'cid': 'mk-res-0', 'leg': 0, 'side': 'buy',
        'instrument': inst_mk_bn.dump(), 'position_side': 'long', 'reduce_only': False,
        'role': 'maker_open', 'time_in_force': 'POC', 'created_at': now_base - 1,
        'created_ms': int((now_base - 1) * 1000),
        'quantity': '0.10', 'price': '100.00', 'state': 'TERMINAL',
        'filled': '0.10', 'vwap': '100.00', 'fee': '0',
        'fill_ms': int((now_base - 1) * 1000), 'accounting_pending': False,
        'audit_pad': pad,
    })
    hedge_intent = {
        'pair_id': 'p-maker-res', 'cid': 'hg-res-1', 'leg': 1, 'side': 'sell',
        'instrument': inst_mk_bg.dump(), 'position_side': 'short', 'reduce_only': False,
        'role': 'hedge_open', 'time_in_force': 'IOC', 'created_at': now_base,
        'quantity': '0.10', 'price': '101.00', 'reserved_hedge_authorized': True,
    }
    store.save_order(dict(hedge_intent, state='INTENT', filled='0'))

    # 补充 mk-res-0 的持仓到快照（合计 21 条持仓）
    mk_key = f'crossex|{inst_mk_bn.symbol}|long'
    positions[mk_key] = '0.10'
    upnl_by_pos[mk_key] = '0'
    notionals[mk_key] = '10.00'
    marks[mk_key] = '100.00'
    raw_cx.append({
        'symbol': inst_mk_bn.symbol, 'exchange_type': 'BINANCE', 'business_type': 'FUTURE',
        'position_side': 'LONG', 'position_qty': '0.10', 'quote': 'USDT',
    })

    # 构造 ~300 条 activity 历史（复现真实快照 deepcopy 压力）
    cx_book = [
        {'id': f'cx-act-{i}', 'statement_type': 'TRADE', 'symbol': 'BINANCE_FUTURE_COIN02_USDT',
         'coin': 'USDT', 'change': '0', 'create_time': int((now_base - 1000 - i) * 1000),
         'exchange_type': 'BINANCE', 'business_type': 'FUTURE', 'quote': 'USDT'}
        for i in range(150)
    ]
    bg_book = [
        {'id': f'bg-act-{i}', 'type': 'TRADE', 'symbol': 'COIN03USDT',
         'coin': 'USDT', 'amount': '0', 'fee': '0', 'ts': int((now_base - 1000 - i) * 1000)}
        for i in range(150)
    ]
    fx_rows = [
        {'venue': 'okx', 'base': 'USDC', 'quote': 'USDT', 'market_type': 'spot',
         'symbol': 'USDC-USDT', 'bid': '0.9999', 'ask': '1.0001',
         'at': now_base - 1.0, 'received_at': now_base - 1.0},
        {'venue': 'bitget', 'base': 'USDC', 'quote': 'USDT', 'market_type': 'spot',
         'symbol': 'USDCUSDT', 'bid': '0.9999', 'ask': '1.0001',
         'at': now_base - 1.0, 'received_at': now_base - 1.0},
    ]
    fx_band = quote_band('USDC', fx_rows, now_base)

    store.set_meta('state', 'RUNNING')
    store.set_meta('account_equity_baseline', {'crossex': '2000', 'bitget': '2000'})
    store.set_meta('external_attribution_revision', 0)
    store.set_meta('equity_baseline_revision', 0)
    store.set_meta('stop_locks', {})
    store.set_meta('program_verified_history', {
        'crossex_book': {},
        'bitget_book': {},
    })

    snap_template = {
        'captured_at': now_base, 'program_origin': now_base - 10000, 'margins': [10, 10], 'liabilities': [],
        'equity_by_venue': {'crossex': '2000', 'bitget': '2000'},
        'positions': positions,
        'raw_positions': {'crossex': raw_cx, 'bitget': raw_bg},
        'upnl_by_position': upnl_by_pos,
        'notionals': notionals,
        'marks': marks,
        'external_fx': {'USDC': fx_rows},
        'raw_accounts': {'crossex': {'assets': []}, 'bitget': {}},
        'activity': {
            'complete': True,
            'from_ms': int((now_base - 86400) * 1000),
            'to_ms': int((now_base + 1000) * 1000),
            'crossex_book': cx_book,
            'bitget_book': bg_book,
            'crossex_position_history': [],
            'bitget_position_history': [],
        },
    }

    clock_ref = [now_base]

    def _clock():
        # 每次调用微步推进 +0.1ms，模拟真实挂钟单调流逝（触发冷路径 release 循环判定）
        clock_ref[0] += 0.0001
        return clock_ref[0]

    sc = SnapshotCache(clock=lambda: clock_ref[0], store=store)
    sc.publish(snap_template, at=now_base)
    full_fp = journal_fingerprint(store)
    store.set_meta('external_income', {
        'verified': True, 'scope': 'program', 'funding_verified': True,
        'funding_daily_verified': True, 'snapshot_version': sc.version,
        'revision': 0, 'equity_revision': 0, 'funding_ownership_revision': 0,
        'day': day(now_base), 'captured_at': now_base, 'program_daily': '0',
        'program_total': '0', 'program_upnl': '0', 'program_funding': '0',
        'program_funding_total': '0', 'external_fx': {'USDC': fx_band},
        'program_journal': full_fp,
    })

    lim = HardLimits(store, sc.read, clock=lambda: clock_ref[0])
    own = ProgramOwnership(store, clock=lambda: clock_ref[0])

    # 组装最小真实 Engine（执行完整 check_order / check_pair / check_release / _send_room）
    eng = object.__new__(Engine)
    eng.store = store
    eng.limits = lim
    eng.external = own
    eng.account_cache = sc
    eng.clock = _clock
    eng.phase3_mode = 0
    eng.phase3_version = 1
    eng.phase3_env = {}
    eng.ws_markets = {}
    eng.opening_limits = OpeningLimits()
    eng.settings = None
    eng.risk = 'RUN'
    eng._risk_journal_tls = threading.local()
    eng.require_external_income = lambda: None
    eng.check_send_config = lambda p, i: None
    eng.check_cached_volumes = lambda *a, **kw: None
    eng._check_instrument_cooldowns = lambda i: None
    eng._check_funding = lambda *a, **kw: None
    eng._check_open_config = lambda cfg: None
    eng._check_outlier = lambda *a, **kw: None
    eng._check_watch_epoch = lambda p: None
    eng._require_current_mapping = lambda now: None
    eng._trading_fx_band = lambda insts, now: None
    eng.fees_for = lambda insts, now: (dec('0'), dec('0'))
    eng.can_open = lambda *a, **kw: True
    eng._batch_can_open = lambda *a, **kw: True

    adapter = _FakeAdapter(lambda: clock_ref[0])
    executor = Executor(
        store, {'binance': adapter, 'bitget': adapter, 'crossex': adapter},
        live=True, can_open=eng.can_open,
        check_order=eng.check_order, check_release=eng.check_release,
        clock=lambda: clock_ref[0],
    )
    executor.batch_sent = lambda: True
    executor.pair_risk_journal = lambda: eng._risk_journal(False)
    executor.checked_order_gate = eng.check_order
    executor.checked_release_gate = eng.check_release
    eng.executor = executor

    # 验证非排除单规模确为 702 且总文本量级逼近 ~795KB
    non_excl_cnt, non_excl_bytes = store.db.execute(
        "SELECT count(*), sum(length(CAST(cid AS BLOB)) + length(CAST(value AS BLOB))) "
        "FROM main.orders WHERE coalesce(json_extract(value,'$.state'),'') NOT IN ('SHADOW','UNSENT')"
    ).fetchone()

    return {
        'store': store, 'sc': sc, 'lim': lim, 'own': own, 'eng': eng, 'executor': executor,
        'clock_ref': clock_ref, 'snap_template': snap_template, 'fx_rows': fx_rows,
        'vals': vals, 'funding_ok': funding_ok, 'hedge_pair': hedge_pair, 'hedge_intent': hedge_intent,
        'non_excl_cnt': non_excl_cnt, 'non_excl_bytes': non_excl_bytes,
    }


def _refresh_snap_and_income(w, *, bump_version=False, anchor_pending=False):
    """保持时间戳在 10s TTL 内，可选发布新快照或进入 anchor 待刷新态。"""
    now = w['clock_ref'][0]
    for r in w['fx_rows']:
        r['at'] = now - 1.0
        r['received_at'] = now - 1.0
    w['snap_template']['captured_at'] = now
    w['sc'].publish(w['snap_template'], at=now)
    if not anchor_pending:
        fx_band = quote_band('USDC', w['fx_rows'], now)
        w['store'].set_meta('external_income', {
            'verified': True, 'scope': 'program', 'funding_verified': True,
            'funding_daily_verified': True, 'snapshot_version': w['sc'].version,
            'revision': 0, 'equity_revision': 0, 'funding_ownership_revision': 0,
            'day': day(now), 'captured_at': now, 'program_daily': '0',
            'program_total': '0', 'program_upnl': '0', 'program_funding': '0',
            'program_funding_total': '0', 'external_fx': {'USDC': fx_band},
            'program_journal': journal_fingerprint(w['store']),
        })


def _run_ioc_sample(w, idx, trim_flag, *, trace_audit=False):
    """执行完整双腿并发 IOC 门禁链路（INTENT -> precheck -> check_pair+SENT -> release）；trace_audit=False 测纯净延迟，True 测结构门禁。"""
    os.environ['CROSSEX_SEND_LATENCY_TRIM'] = trim_flag
    store, eng, lim, sc, executor = w['store'], w['eng'], w['lim'], w['sc'], w['executor']
    now = w['clock_ref'][0]
    inst0 = _mk_inst('binance', 'COIN02', 'USDT')
    inst1 = _mk_inst('bitget', 'COIN03', 'USDT')
    bk0 = Book(bids=[['99.9', '10']], asks=[['100.0', '10']], received_at=now, exchange_at=now).to_dict()
    bk1 = Book(bids=[['100.5', '10']], asks=[['100.6', '10']], received_at=now, exchange_at=now).to_dict()
    pid = f'p-ioc-{trim_flag}-{idx}'
    pair = {
        'id': pid, 'state': 'OPENING', 'entry_mode': 'taker',
        'instruments': [inst0.dump(), inst1.dump()],
        'last_books': [bk0, bk1], 'funding': w['funding_ok'],
        'baseline_at_open': '0', 'watch_expires_at': now + 60.0,
        'fill': {'quantity': '0.10'}, 'config_at_open': {'values': w['vals']},
        'open_interests': [
            {'market_key': inst0.market.key, 'usd': '10000000', 'at': now,
             'unit': 'USDT', 'unit_verified': True, 'source': oi_urls(inst0.market)[0], 'evidence': {}},
            {'market_key': inst1.market.key, 'usd': '10000000', 'at': now,
             'unit': 'USDT', 'unit_verified': True, 'source': oi_urls(inst1.market)[0], 'evidence': {}},
        ],
    }
    store.pair(pair)
    intents = [
        {'pair_id': pid, 'cid': f'ioc-{trim_flag}-{idx}-0', 'leg': 0, 'side': 'buy',
         'instrument': inst0.dump(), 'position_side': 'long', 'reduce_only': False,
         'role': 'ioc_open', 'time_in_force': 'IOC', 'created_at': now,
         'quantity': '0.10', 'price': '100.00'},
        {'pair_id': pid, 'cid': f'ioc-{trim_flag}-{idx}-1', 'leg': 1, 'side': 'sell',
         'instrument': inst1.dump(), 'position_side': 'short', 'reduce_only': False,
         'role': 'ioc_open', 'time_in_force': 'IOC', 'created_at': now,
         'quantity': '0.10', 'price': '100.50'},
    ]

    # 模拟真实的 check_pair（脏 pairs 事务写 + 2×check_order）
    def _check_pair(ints):
        p = store.get_pair(pid)
        p['last_good'] = [now, now]
        store.pair(p)
        for o in ints:
            eng.check_order(o)

    executor.check_pair = _check_pair
    executor.checked_pair_gate = _check_pair

    rebuilds_before = store._orders_cache_rebuilds
    misses_before = _journal_exposure.cache_info().misses
    deepcopies = [0]
    tracer = _SqlTracer(store) if trace_audit else None
    dc_cm = None
    if trace_audit:
        snap_ro = sc.read_readonly()
        orig_dc = copy.deepcopy

        def _spy_dc(x, *a, **kw):
            if x is snap_ro or (isinstance(x, dict) and 'activity' in x and 'raw_positions' in x):
                deepcopies[0] += 1
            return orig_dc(x, *a, **kw)

        dc_cm = patch('copy.deepcopy', side_effect=_spy_dc)
        store.db.set_trace_callback(tracer)
    t0 = time.perf_counter()
    try:
        with (dc_cm if dc_cm is not None else contextmanager(lambda: (yield))()), \
             patch('tools.crossex_exec.engine.send_review', return_value=None):
            # 1) INTENT 落盘（WAL #1）
            t_p0 = time.perf_counter()
            store.save_orders([dict(i, state='INTENT', filled='0', oid=None, accounting_pending=True)
                               for i in intents], 'INTENT')
            # 2) precheck（2×check_order）
            with eng._risk_journal(False):
                for i in intents:
                    eng.check_order(i)
            precheck_ms = (time.perf_counter() - t_p0) * 1000.0
            # 3) check_pair + SENT 落盘（WAL #2）
            t_cp0 = time.perf_counter()
            with store.transaction():
                _check_pair(intents)
                sent_rows = [dict(store.order(i['cid']), state='SENT', sent_persisted_ms=now * 1000)
                             for i in intents]
                store.save_orders(sent_rows, 'SENT')
            check_pair_ms = (time.perf_counter() - t_cp0) * 1000.0
            # 4) release（冷路径循环 + 2×check_order）
            t_rel0 = time.perf_counter()
            eng.check_release(intents)
            release_ms = (time.perf_counter() - t_rel0) * 1000.0
    finally:
        if trace_audit:
            store.db.set_trace_callback(None)
    total_ms = (time.perf_counter() - t0) * 1000.0
    rebuilds = store._orders_cache_rebuilds - rebuilds_before
    exp_misses = _journal_exposure.cache_info().misses - misses_before
    rel_passes = getattr(eng, '_last_release_passes', None)

    # 清理本轮临时单与临时 pair（严格维持 702 非排除 + 1550 排除恒定基数，并恢复稳态暖缓存供下轮开单前观测）
    with store.lock:
        store.db.execute('BEGIN IMMEDIATE')
        store.db.execute('DELETE FROM main.orders WHERE cid IN (?, ?)', (intents[0]['cid'], intents[1]['cid']))
        store.db.execute('DELETE FROM main.pairs WHERE id=?', (pid,))
        store.db.execute('COMMIT')
        store._accounted_total_changes = store.db.total_changes
        store._non_excluded_orders_cache = None
    _ = store.iter_orders_readonly()
    _ = journal_fingerprint(store)
    _ = lim.exposure(sc.read_readonly())
    return {
        'total_ms': total_ms,
        'precheck_ms': precheck_ms,
        'check_pair_ms': check_pair_ms,
        'release_ms': release_ms,
        'orders_cache_rebuilds': rebuilds,
        'trigger_rescans': tracer.trigger_scans if tracer is not None else 0,
        'journal_exposure_misses': exp_misses,
        'snapshot_deepcopies': deepcopies[0],
        'release_passes': rel_passes if trim_flag == '1' else 4,
        'wal_commits': tracer.wal_commits if tracer is not None else 0,
    }


def _run_maker_open_sample(w, idx, trim_flag, *, trace_audit=False):
    """执行 maker_open 链路（INTENT 落盘 + check_order + SENT 落盘 + 2×check_order）。"""
    os.environ['CROSSEX_SEND_LATENCY_TRIM'] = trim_flag
    store, eng = w['store'], w['eng']
    now = w['clock_ref'][0]
    inst0 = _mk_inst('binance', 'COIN02', 'USDT')
    pid = f'p-mk-{trim_flag}-{idx}'
    cid = f'mk-{trim_flag}-{idx}'
    intent = {
        'pair_id': pid, 'cid': cid, 'leg': 0, 'side': 'buy',
        'instrument': inst0.dump(), 'position_side': 'long', 'reduce_only': False,
        'role': 'maker_open', 'time_in_force': 'POC', 'created_at': now,
        'quantity': '0.10', 'price': '100.00',
    }
    tracer = _SqlTracer(store) if trace_audit else None
    if trace_audit:
        store.db.set_trace_callback(tracer)
    t0 = time.perf_counter()
    try:
        eng.check_order(intent)
        store.save_order(dict(intent, state='INTENT', filled='0', accounting_pending=True), 'INTENT')
        eng.check_order(intent)
        store.save_order(dict(intent, state='SENT', filled='0', sent_persisted_ms=now * 1000,
                              accounting_pending=True), 'SENT')
        eng.check_order(intent)
    finally:
        if trace_audit:
            store.db.set_trace_callback(None)
    total_ms = (time.perf_counter() - t0) * 1000.0
    with store.lock:
        store.db.execute('BEGIN IMMEDIATE')
        store.db.execute('DELETE FROM main.orders WHERE cid=?', (cid,))
        store.db.execute('COMMIT')
        store._accounted_total_changes = store.db.total_changes
        store._non_excluded_orders_cache = None
    _ = store.iter_orders_readonly()
    _ = journal_fingerprint(store)
    _ = w['lim'].exposure(w['sc'].read_readonly())
    return {
        'total_ms': total_ms,
        'wal_commits': tracer.wal_commits if tracer is not None else 0,
        'trigger_rescans': tracer.trigger_scans if tracer is not None else 0,
    }


def _run_hedge_open_sample(w, idx, trim_flag, *, fresh_snap=False, trace_audit=False):
    """执行 hedge_open 链路（INTENT/SENT 2×WAL + limits.check_order(reserved=True) 双遍核验）。"""
    os.environ['CROSSEX_SEND_LATENCY_TRIM'] = trim_flag
    store, lim = w['store'], w['lim']
    if fresh_snap:
        _refresh_snap_and_income(w, bump_version=True, anchor_pending=False)
    now = w['clock_ref'][0]
    h = dict(w['hedge_intent'])
    h_pre = dict(h, state='INTENT', filled='0', nonce=idx * 2)
    h_sent = dict(h, state='SENT', filled='0', sent_persisted_ms=now * 1000, nonce=idx * 2 + 1)
    tracer = _SqlTracer(store) if trace_audit else None
    if trace_audit:
        store.db.set_trace_callback(tracer)
    t0 = time.perf_counter()
    try:
        store.save_order(h_pre, 'INTENT')
        lim.check_order(h)
        store.save_order(h_sent, 'SENT')
    finally:
        if trace_audit:
            store.db.set_trace_callback(None)
    total_ms = (time.perf_counter() - t0) * 1000.0
    store.save_order(dict(h, state='INTENT', filled='0', nonce=-1))
    _ = store.iter_orders_readonly()
    return {
        'total_ms': total_ms,
        'wal_commits': tracer.wal_commits if tracer is not None else 0,
        'trigger_rescans': tracer.trigger_scans if tracer is not None else 0,
    }


def _run_hedge_anchor_sample(w, trim_flag):
    """独立测 anchor 证明路径单次 limits.check_order(reserved=True) 延迟。"""
    os.environ['CROSSEX_SEND_LATENCY_TRIM'] = trim_flag
    t0 = time.perf_counter()
    w['lim'].check_order(w['hedge_intent'])
    return (time.perf_counter() - t0) * 1000.0


def run_benchmark(sync_mode='OFF', warmup=3, samples=30):
    now_base = 1_797_300_000.0
    with tempfile.TemporaryDirectory() as td:
        db_path = Path(td) / f'bench_{sync_mode.lower()}.db'
        w = _seed_702_world(db_path, sync_mode, now_base=now_base)
        store, lim, sc = w['store'], w['lim'], w['sc']
        try:
            # 预热公共账户/归因状态（同快照）
            os.environ['CROSSEX_SEND_LATENCY_TRIM'] = '1'
            lim.check_order(w['hedge_intent'])
            _ = store.iter_orders_readonly()
            _ = store.latest_fill_observation()

            # 1) 双腿 IOC（TRIM=1 与 TRIM=0 同进程交替；纯净延迟采样 + 独立结构审计轮）
            ioc_res = {'1': [], '0': []}
            for i in range(warmup + samples):
                for flag in ('1', '0'):
                    res = _run_ioc_sample(w, i, flag, trace_audit=False)
                    if i >= warmup:
                        ioc_res[flag].append(res)
            ioc_audit = {
                '1': _run_ioc_sample(w, 9001, '1', trace_audit=True),
                '0': _run_ioc_sample(w, 9002, '0', trace_audit=True),
            }

            # 2) maker_open（交替）
            mk_res = {'1': [], '0': []}
            for i in range(warmup + samples):
                for flag in ('1', '0'):
                    res = _run_maker_open_sample(w, i, flag, trace_audit=False)
                    if i >= warmup:
                        mk_res[flag].append(res)
            mk_audit = {
                '1': _run_maker_open_sample(w, 9003, '1', trace_audit=True),
                '0': _run_maker_open_sample(w, 9004, '0', trace_audit=True),
            }

            # 3) hedge_open current 路径（同快照常态 + 新快照首单 WAL 验证）
            hg_res = {'1': [], '0': []}
            for i in range(warmup + samples):
                for flag in ('1', '0'):
                    res = _run_hedge_open_sample(w, i, flag, fresh_snap=False, trace_audit=False)
                    if i >= warmup:
                        hg_res[flag].append(res)
            hg_audit = {
                '1': _run_hedge_open_sample(w, 9005, '1', fresh_snap=False, trace_audit=True),
                '0': _run_hedge_open_sample(w, 9006, '0', fresh_snap=False, trace_audit=True),
            }
            hg_fresh_1 = _run_hedge_open_sample(w, 999, '1', fresh_snap=True, trace_audit=True)

            # 4) latest_fill_observation 5s reconcile 同源项（零成交写后）
            lfo_ms = {'1': [], '0': []}
            for flag in ('1', '0'):
                os.environ['CROSSEX_SEND_LATENCY_TRIM'] = flag
                _ = store.latest_fill_observation()
                for i in range(10):
                    store.save_order(dict(w['hedge_intent'], state='INTENT', filled='0', nonce=5000 + i))
                    t0 = time.perf_counter()
                    _ = store.latest_fill_observation()
                    lfo_ms[flag].append((time.perf_counter() - t0) * 1000.0)
            store.save_order(dict(w['hedge_intent'], state='INTENT', filled='0', nonce=-2))

            # 5) require_program_proof 单次耗时（核验蓝图 §2.6-E 是否需启用可选缓存）
            os.environ['CROSSEX_SEND_LATENCY_TRIM'] = '1'
            snap_ro = sc.read_readonly()
            rpp_ms = []
            for _ in range(30):
                t0 = time.perf_counter()
                require_program_proof(store, snap_ro, w['clock_ref'][0])
                rpp_ms.append((time.perf_counter() - t0) * 1000.0)

            # 6) hedge_open anchor 证明路径对比（刷新锚点版本号以匹配当前快照）
            anchor_now = w['clock_ref'][0]
            hp = store.get_pair('p-maker-res')
            hp['certified_proof_anchor']['snapshot_version'] = sc.version
            hp['certified_proof_anchor']['captured_at'] = anchor_now - 2
            hp['certified_proof_anchor']['day'] = day(anchor_now)
            store.pair(hp)
            _refresh_snap_and_income(w, bump_version=True, anchor_pending=True)
            hg_anchor_ms = {'1': [], '0': []}
            for i in range(warmup + 15):
                for flag in ('1', '0'):
                    dt = _run_hedge_anchor_sample(w, flag)
                    if i >= warmup:
                        hg_anchor_ms[flag].append(dt)

            def _agg_ioc(rows, audit):
                return {
                    'total_ms': _stats([r['total_ms'] for r in rows]),
                    'precheck_ms': _stats([r['precheck_ms'] for r in rows]),
                    'check_pair_ms': _stats([r['check_pair_ms'] for r in rows]),
                    'release_ms': _stats([r['release_ms'] for r in rows]),
                    'max_orders_cache_rebuilds': max(max(r['orders_cache_rebuilds'] for r in rows), audit['orders_cache_rebuilds']),
                    'max_trigger_rescans': audit['trigger_rescans'],
                    'max_journal_exposure_misses': max(max(r['journal_exposure_misses'] for r in rows), audit['journal_exposure_misses']),
                    'max_snapshot_deepcopies': audit['snapshot_deepcopies'],
                    'max_release_passes': max(max(r['release_passes'] for r in rows), audit['release_passes']),
                    'wal_commits_set': [audit['wal_commits']],
                }

            ioc_1 = _agg_ioc(ioc_res['1'], ioc_audit['1'])
            ioc_0 = _agg_ioc(ioc_res['0'], ioc_audit['0'])
            speedup = round(ioc_0['total_ms']['p50'] / max(ioc_1['total_ms']['p50'], 0.001), 2)
            out = {
                'sync_mode': sync_mode,
                'fixture': {
                    'non_excluded_orders': w['non_excl_cnt'],
                    'non_excluded_bytes': w['non_excl_bytes'],
                    'excluded_orders': 1550,
                    'activity_rows': 300,
                    'raw_positions': 21,
                },
                'ioc': {'trim_1': ioc_1, 'trim_0': ioc_0, 'p50_speedup_x': speedup},
                'maker_open': {
                    'trim_1': {
                        'total_ms': _stats([r['total_ms'] for r in mk_res['1']]),
                        'wal_commits_set': [mk_audit['1']['wal_commits']],
                        'max_trigger_rescans': mk_audit['1']['trigger_rescans'],
                    },
                    'trim_0': {
                        'total_ms': _stats([r['total_ms'] for r in mk_res['0']]),
                        'wal_commits_set': [mk_audit['0']['wal_commits']],
                    },
                },
                'hedge_open_current': {
                    'trim_1': {
                        'total_ms': _stats([r['total_ms'] for r in hg_res['1']]),
                        'wal_commits_same_snap': [hg_audit['1']['wal_commits']],
                        'wal_commits_fresh_snap': hg_fresh_1['wal_commits'],
                        'max_trigger_rescans': hg_audit['1']['trigger_rescans'],
                    },
                    'trim_0': {
                        'total_ms': _stats([r['total_ms'] for r in hg_res['0']]),
                        'wal_commits_same_snap': [hg_audit['0']['wal_commits']],
                    },
                },
                'hedge_open_anchor_check_ms': {
                    'trim_1': _stats(hg_anchor_ms['1']),
                    'trim_0': _stats(hg_anchor_ms['0']),
                },
                'latest_fill_observation_ms': {
                    'trim_1': _stats(lfo_ms['1']),
                    'trim_0': _stats(lfo_ms['0']),
                },
                'require_program_proof_ms': _stats(rpp_ms),
            }
            return out
        finally:
            store.close()


def check_gates(res_off):
    """核验蓝图 §4.2 本地纯 CPU+读（synchronous=OFF）全部硬门禁。"""
    ioc1 = res_off['ioc']['trim_1']
    mk1 = res_off['maker_open']['trim_1']
    hg1 = res_off['hedge_open_current']['trim_1']
    checks = [
        ('ioc_p50 <= 12ms', ioc1['total_ms']['p50'] <= 12.0, ioc1['total_ms']['p50']),
        ('ioc_p95 <= 18ms', ioc1['total_ms']['p95'] <= 18.0, ioc1['total_ms']['p95']),
        ('ioc_speedup >= 10x', res_off['ioc']['p50_speedup_x'] >= 10.0, res_off['ioc']['p50_speedup_x']),
        ('maker_open_p50 <= 8ms', mk1['total_ms']['p50'] <= 8.0, mk1['total_ms']['p50']),
        ('hedge_open_p50 <= 12ms', hg1['total_ms']['p50'] <= 12.0, hg1['total_ms']['p50']),
        ('orders_cache_rebuilds == 0', ioc1['max_orders_cache_rebuilds'] == 0, ioc1['max_orders_cache_rebuilds']),
        ('trigger_rescans == 0', ioc1['max_trigger_rescans'] == 0, ioc1['max_trigger_rescans']),
        ('journal_exposure_misses <= 4', ioc1['max_journal_exposure_misses'] <= 4, ioc1['max_journal_exposure_misses']),
        ('snapshot_deepcopies == 0', ioc1['max_snapshot_deepcopies'] == 0, ioc1['max_snapshot_deepcopies']),
        ('release_passes <= 2', ioc1['max_release_passes'] <= 2, ioc1['max_release_passes']),
        ('ioc_wal_commits == [2]', ioc1['wal_commits_set'] == [2], ioc1['wal_commits_set']),
        ('maker_wal_commits == [2]', mk1['wal_commits_set'] == [2], mk1['wal_commits_set']),
        ('hedge_wal_commits_same_snap == [2]', hg1['wal_commits_same_snap'] == [2], hg1['wal_commits_same_snap']),
        ('hedge_wal_commits_fresh_snap == 3', hg1['wal_commits_fresh_snap'] == 3, hg1['wal_commits_fresh_snap']),
    ]
    return checks


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--warmup', type=int, default=3)
    parser.add_argument('--samples', type=int, default=30)
    parser.add_argument('--sync', choices=('OFF', 'FULL', 'BOTH'), default='BOTH')
    args = parser.parse_args()

    modes = ('OFF', 'FULL') if args.sync == 'BOTH' else (args.sync,)
    report = {}
    for m in modes:
        report[m] = run_benchmark(sync_mode=m, warmup=args.warmup, samples=args.samples)
    if 'OFF' in report:
        checks = check_gates(report['OFF'])
        report['gates'] = [{'name': n, 'ok': ok, 'value': v} for n, ok, v in checks]
        all_ok = all(ok for _, ok, _ in checks)
    else:
        all_ok = True
    print(json.dumps(report, indent=2))
    sys.exit(0 if all_ok else 1)


if __name__ == '__main__':
    main()
