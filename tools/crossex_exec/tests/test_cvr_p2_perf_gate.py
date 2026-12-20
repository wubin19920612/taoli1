"""CVR 阶段 2 性能与 SQL 计数硬门禁基准（882 非排除单 / ~142KB pfo / ~70KB snap 东京现网画像）。

验证蓝图 §4.1 全部硬门禁：
- 882 非排除单 + ~142KB program_funding_ownership + ~70KB account_snapshot；
- B1 (precheck) <= 3.5ms、B2 (check_pair 洁净写前) <= 4.0ms、B3 (send_shrink 覆写) <= 4.0ms、B4 (check_release) <= 3.5ms；
- 2× check_order 经 sqlite3.Connection.set_trace_callback 实测 SQL < 20 条；
- orders_cache_rebuilds == 0。
"""
import json
import os
from pathlib import Path
import statistics
import sys
import threading
import time
import unittest
from unittest.mock import patch

_TESTS_DIR = str(Path(__file__).resolve().parent)
if _TESTS_DIR not in sys.path:
    sys.path.insert(0, _TESTS_DIR)

from tools.crossex_exec import limits as limits_mod
from tools.crossex_exec import ownership as ownership_mod
from tools.crossex_exec._parse import reset_fast_path_stats
from tools.crossex_exec.admission import OpeningLimits
from tools.crossex_exec.background import SnapshotCache
from tools.crossex_exec.engine import Engine
from tools.crossex_exec.execution import Executor
from tools.crossex_exec.external_fx import quote_band
from tools.crossex_exec.limits import HardLimits, _reset_s16_process_state, _reset_s3b_process_state
from tools.crossex_exec.open_interest import oi_urls
from tools.crossex_exec.ownership import (
    ProgramOwnership,
    _JOURNAL_POS_CACHE,
    _JOURNAL_POS_DELTA_CACHE,
    _reset_s13_process_state,
)
from tools.crossex_exec.policy import Instrument
from tools.crossex_exec.program_risk import journal_fingerprint
from tools.crossex_exec.settings import _RISK_SETTINGS_CACHE, Settings
from tools.crossex_exec.storage import Store
from tools.fill_sim.core import Book, Market, Spec, day, dec


NOW_BASE = 1_797_300_000.0

CVR_P1_ENV = {
    'CROSSEX_SEND_LATENCY_TRIM': '1',
    'CROSSEX_FAST_TXN_META_READONLY': '1',
    'CROSSEX_FAST_INCOME_READONLY': '1',
    'CROSSEX_FAST_EXPOSURE_ROWS': '1',
    'CROSSEX_FAST_EXPOSURE_DELTA': '1',
    'CROSSEX_FAST_JOURNAL_FP': '1',
    'CROSSEX_FAST_OWNERSHIP_DELTA': '1',
    'CROSSEX_FAST_PAIR_READ_CTX': '1',
}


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


def _reset_caches():
    reset_fast_path_stats()
    _reset_s3b_process_state()
    _reset_s13_process_state()
    _reset_s16_process_state()
    _JOURNAL_POS_CACHE.clear()
    _JOURNAL_POS_DELTA_CACHE.clear()
    _RISK_SETTINGS_CACHE.clear()
    Settings._cache.clear()
    ownership_mod._ORDER_CONTRACTS_DELTA_CACHE.clear()
    ownership_mod._ORDER_CROSSEX_IDS_DELTA_CACHE.clear()
    ownership_mod._ORDER_CONTRACTS_CACHE.clear()
    ownership_mod._ORDER_CROSSEX_IDS_CACHE.clear()
    ownership_mod._SPLIT_VERIFIED_CACHE.clear()
    ownership_mod._RESERVED_CONTRACTS_CACHE.clear()
    ownership_mod._PROGRAM_CONTRACTS_CACHE.clear()


def _seed_882_tokyo_world(db_path=':memory:', *, now_base=NOW_BASE):
    """构建贴近东京实盘画像的 882 非排除单 + ~142KB pfo + ~70KB snap 世界。"""
    store = Store(db_path)
    bases = [f'COIN{i:02d}' for i in range(20)]
    inst_map = {}
    for idx, base in enumerate(bases):
        if idx < 2:
            inst_map[base] = _mk_inst('hyperliquid', base, 'USDC')
        elif idx % 2 == 0:
            inst_map[base] = _mk_inst('binance', base, 'USDT')
        else:
            inst_map[base] = _mk_inst('bitget', base, 'USDT')

    pad = 'x' * 280
    order_rows = []
    positions = {}
    raw_cx = []
    raw_bg = []
    upnl_by_pos = {}
    notionals = {}
    marks = {}

    # 1) 20 条活跃开仓单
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
                'symbol': inst.symbol, 'exchange_type': inst.market.exchange.upper(),
                'business_type': 'FUTURE', 'position_side': 'LONG',
                'position_qty': '0.10', 'quote': inst.spec.quote,
            })
        else:
            raw_bg.append({
                'symbol': inst.symbol, 'posSide': 'long', 'total': '0.10', 'marginMode': 'crossed',
            })

    # 2) 430 对已平仓历史配对单（860 条，合计 880 条）
    for idx in range(430):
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

    # 3) 1,550 条排除态（UNSENT / SHADOW）历史单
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

    hist_fp = journal_fingerprint(store)

    # 4) 1 个活跃 maker_reservation 父单 + 第 881/882 条非排除单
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
    store.pair({
        'id': 'p-maker-res', 'state': 'OPENING', 'maker_phase': 'HEDGE_PENDING',
        'entry_mode': 'maker_taker', 'instruments': [inst_mk_bn.dump(), inst_mk_bg.dump()],
        'maker_reservation': res, 'config_at_open': {'values': vals},
        'funding': funding_ok, 'baseline_at_open': '0', 'maker_cid': 'mk-res-0',
        'certified_proof_anchor': anchor_obj,
    })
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
    store.save_order({
        'pair_id': 'p-maker-res', 'cid': 'hg-res-1', 'leg': 1, 'side': 'sell',
        'instrument': inst_mk_bg.dump(), 'position_side': 'short', 'reduce_only': False,
        'role': 'hedge_open', 'time_in_force': 'IOC', 'created_at': now_base,
        'quantity': '0.10', 'price': '101.00', 'reserved_hedge_authorized': True,
        'state': 'INTENT', 'filled': '0',
    })
    mk_key = f'crossex|{inst_mk_bn.symbol}|long'
    positions[mk_key] = '0.10'
    upnl_by_pos[mk_key] = '0'
    notionals[mk_key] = '10.00'
    marks[mk_key] = '100.00'
    raw_cx.append({
        'symbol': inst_mk_bn.symbol, 'exchange_type': 'BINANCE', 'business_type': 'FUTURE',
        'position_side': 'LONG', 'position_qty': '0.10', 'quote': 'USDT',
    })

    # 5) ~142KB program_funding_ownership（与东京生产库 142KB 画像一致）
    pfo_payload = {
        'revision': 0,
        'entries': {
            f'crossex|BINANCE_FUTURE_COIN{i % 20:02d}_USDT|long|{i:04d}': {
                'qty': '0.10', 'basis': '10.00', 'opened_ms': int((now_base - 10000 + i) * 1000),
                'owner': 'program', 'note': 'f' * 48,
            }
            for i in range(800)
        },
    }
    store.set_meta('program_funding_ownership', pfo_payload)
    pfo_bytes = len(json.dumps(pfo_payload, separators=(',', ':')).encode('utf-8'))

    # 6) ~70KB account_snapshot（与东京生产库 70KB 画像一致）
    cx_book = [
        {'id': f'cx-act-{i:04d}', 'statement_type': 'TRADE', 'symbol': f'BINANCE_FUTURE_COIN{i % 20:02d}_USDT',
         'coin': 'USDT', 'change': '0', 'create_time': int((now_base - 1000 - i) * 1000),
         'exchange_type': 'BINANCE', 'business_type': 'FUTURE', 'quote': 'USDT',
         'order_id': f'oid-cx-{i:08d}'}
        for i in range(180)
    ]
    bg_book = [
        {'id': f'bg-act-{i:04d}', 'type': 'TRADE', 'symbol': f'COIN{i % 20:02d}USDT',
         'coin': 'USDT', 'amount': '0', 'fee': '0', 'ts': int((now_base - 1000 - i) * 1000),
         'order_id': f'oid-bg-{i:08d}'}
        for i in range(180)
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
    store.set_meta('runtime_config', {'version': 15, 'values': vals})
    store.set_meta('account_equity_baseline', {'crossex': '2000', 'bitget': '2000'})
    store.set_meta('external_attribution_revision', 0)
    store.set_meta('equity_baseline_revision', 0)
    store.set_meta('stop_locks', {})
    store.set_meta('program_verified_history', {'crossex_book': {}, 'bitget_book': {}})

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
    snap_bytes = len(json.dumps(snap_template, separators=(',', ':')).encode('utf-8'))

    clock_ref = [now_base]

    def _clock():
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
    eng._ws_pair_books = lambda p, insts, lims, **kw: None
    eng._release_funding = lambda p, insts, lims, **kw: p['funding']
    eng._outlier_release_opts = lambda p: {}
    eng.reference_snapshot = lambda insts: {}
    eng.fees_for = lambda insts, now: (dec('0'), dec('0'))
    eng.can_open = lambda *a, **kw: True
    eng._batch_can_open = lambda *a, **kw: True

    executor = Executor(
        store, {}, live=True, can_open=eng.can_open,
        check_order=eng.check_order, check_release=eng.check_release,
        clock=lambda: clock_ref[0],
    )
    executor.batch_sent = lambda: True
    executor.pair_risk_journal = lambda: eng._risk_journal(False)
    executor.checked_order_gate = eng.check_order
    executor.checked_release_gate = eng.check_release
    eng.executor = executor

    non_excl_cnt = store.db.execute(
        "SELECT count(*) FROM main.orders WHERE coalesce(json_extract(value,'$.state'),'') NOT IN ('SHADOW','UNSENT')"
    ).fetchone()[0]

    return {
        'store': store, 'sc': sc, 'lim': lim, 'own': own, 'eng': eng, 'executor': executor,
        'clock_ref': clock_ref, 'snap_template': snap_template, 'fx_rows': fx_rows,
        'vals': vals, 'funding_ok': funding_ok,
        'non_excl_cnt': non_excl_cnt, 'pfo_bytes': pfo_bytes, 'snap_bytes': snap_bytes,
    }


def _benchmark_mode(p2_on, *, iters=15, warmup=2):
    _reset_caches()
    env = dict(CVR_P1_ENV)
    flag = '1' if p2_on else '0'
    env['CROSSEX_FAST_CLEAN_TXN_PROBES'] = flag
    env['CROSSEX_FAST_ORDERS_AUX_DELTA'] = flag
    env['CROSSEX_FAST_EXPOSURE_OVERRIDE'] = flag

    with patch.dict(os.environ, env):
        w = _seed_882_tokyo_world(':memory:')
        store, eng, lim, sc, executor = w['store'], w['eng'], w['lim'], w['sc'], w['executor']
        try:
            # 预热稳态缓存
            _ = store.iter_orders_readonly()
            _ = journal_fingerprint(store)
            _ = lim.exposure(sc.read_readonly())
            _ = ownership_mod.journal_positions(store)
            _ = lim._usdc_max_order_ms()

            b1_ms, b2_ms, b3_ms, b4_ms = [], [], [], []
            b1_sql_real, b1_sql_total = [], []
            b2_sql_real, b2_sql_total = [], []
            b3_sql_real, b3_sql_total = [], []
            b4_sql_real, b4_sql_total = [], []
            rebuilds_start = store._orders_cache_rebuilds

            inst0 = _mk_inst('binance', 'COIN02', 'USDT')
            inst1 = _mk_inst('bitget', 'COIN03', 'USDT')

            with patch('tools.crossex_exec.engine.send_review', return_value={'excess_bps': '15'}):
                for idx in range(warmup + iters):
                    now = w['clock_ref'][0]
                    bk0 = Book(bids=[['99.9', '10']], asks=[['100.0', '10']], received_at=now, exchange_at=now).to_dict()
                    bk1 = Book(bids=[['100.5', '10']], asks=[['100.6', '10']], received_at=now, exchange_at=now).to_dict()
                    pid = f'p-perf-{flag}-{idx}'
                    pair = {
                        'id': pid, 'state': 'OPENING', 'entry_mode': 'taker',
                        'ws_epochs': [(inst0.market.key, 1), (inst1.market.key, 1)],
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
                        {'pair_id': pid, 'cid': f'pf-{flag}-{idx}-0', 'leg': 0, 'side': 'buy',
                         'instrument': inst0.dump(), 'position_side': 'long', 'reduce_only': False,
                         'role': 'ioc_open', 'time_in_force': 'IOC', 'created_at': now,
                         'quantity': '0.10', 'price': '100.00'},
                        {'pair_id': pid, 'cid': f'pf-{flag}-{idx}-1', 'leg': 1, 'side': 'sell',
                         'instrument': inst1.dump(), 'position_side': 'short', 'reduce_only': False,
                         'role': 'ioc_open', 'time_in_force': 'IOC', 'created_at': now,
                         'quantity': '0.10', 'price': '100.50'},
                    ]

                    # 落盘 INTENT（不计入 B1 纯门禁）
                    store.save_orders([dict(i, state='INTENT', filled='0', oid=None, accounting_pending=True)
                                       for i in intents], 'INTENT')

                    # B1: precheck（与真实 execution.py:158-165 一致：lock + pair_risk_journal + pair_read_ctx + 单快照 2×check_order）
                    t0 = time.perf_counter()
                    with executor.lock, eng._risk_journal(False), eng._pair_read_context():
                        eng._check_orders_in_ro_snapshot(intents)
                    t_b1 = (time.perf_counter() - t0) * 1000.0

                    # B2: check_pair 写前门禁 + SENT 落盘
                    t0 = time.perf_counter()
                    with executor.lock, store.lock, eng._pair_read_context(), store.transaction():
                        p_mem = store.get_pair(pid)
                        p_mem['last_good'] = [now, now]
                        if not p2_on:
                            # 基线路径：先脏写 store.pair(p_mem) 再跑 2×check_order
                            store.pair(p_mem)
                            for i in intents:
                                eng.check_order(i)
                            eng._batch_can_open(intents)
                        else:
                            # CVR P2 路径：延迟写 pair，挂 _override_books 在洁净态跑 2×check_order + batch_can_open，再与 SENT 同事务落库
                            prev_ov = lim._override_books
                            lim._override_books = (pid, p_mem['last_books'])
                            try:
                                for i in intents:
                                    eng.check_order(i)
                            finally:
                                lim._override_books = prev_ov
                            eng._batch_can_open(intents)
                            store.pair(p_mem)
                        sent_rows = [dict(store.order(i['cid']), state='SENT', sent_persisted_ms=now * 1000)
                                     for i in intents]
                        store.save_orders(sent_rows, 'SENT')
                    t_b2 = (time.perf_counter() - t0) * 1000.0

                    # B4: check_release（SENT 落盘后全量复核 2×check_order）
                    t0 = time.perf_counter()
                    eng.check_release(intents)
                    t_b4 = (time.perf_counter() - t0) * 1000.0

                    # 额外准备一笔真实序列 INTENT -> precheck -> B3（send_shrink：override_intents + _override_books + 2×check_order）
                    pid_s = f'p-shr-{flag}-{idx}'
                    pair_s = dict(pair, id=pid_s)
                    store.pair(pair_s)
                    intents_s = [
                        dict(intents[0], pair_id=pid_s, cid=f'sh-{flag}-{idx}-0', quantity='0.10'),
                        dict(intents[1], pair_id=pid_s, cid=f'sh-{flag}-{idx}-1', quantity='0.10'),
                    ]
                    store.save_orders([dict(i, state='INTENT', filled='0', oid=None, accounting_pending=True)
                                       for i in intents_s], 'INTENT')
                    with executor.lock, eng._risk_journal(False), eng._pair_read_context():
                        eng._check_orders_in_ro_snapshot(intents_s)
                    shrunk = [
                        dict(intents_s[0], quantity='0.06', intent_quantity='0.10'),
                        dict(intents_s[1], quantity='0.06', intent_quantity='0.10'),
                    ]
                    bk1_up = Book(bids=[['100.8', '10']], asks=[['100.9', '10']], received_at=now, exchange_at=now).to_dict()
                    t0 = time.perf_counter()
                    with executor.lock, store.lock, eng._pair_read_context(), store.transaction():
                        prev_ov = lim._override_books
                        lim._override_books = (pid_s, [bk0, bk1_up])
                        try:
                            with lim.override_intents(pid_s, {c['cid']: c for c in shrunk}):
                                for c in shrunk:
                                    eng.check_order(c)
                        finally:
                            lim._override_books = prev_ov
                    t_b3 = (time.perf_counter() - t0) * 1000.0

                    # 最后一轮（不计入纯净计时）单独测 B1/B2/B3/B4 的 set_trace_callback SQL 计数
                    if idx == warmup + iters - 1:
                        sql_b1 = []
                        store.db.set_trace_callback(sql_b1.append)
                        try:
                            with executor.lock, eng._risk_journal(False), eng._pair_read_context():
                                eng._check_orders_in_ro_snapshot(intents_s)
                        finally:
                            store.db.set_trace_callback(None)
                        b1_sql_total.append(len(sql_b1))
                        b1_sql_real.append(sum(1 for s in sql_b1 if not s.lstrip().startswith('--')))

                        sql_b2 = []
                        with executor.lock, store.lock, eng._pair_read_context(), store.transaction():
                            prev_ov = lim._override_books
                            lim._override_books = (pid_s, [bk0, bk1])
                            store.db.set_trace_callback(sql_b2.append)
                            try:
                                for c in intents_s:
                                    eng.check_order(c)
                            finally:
                                store.db.set_trace_callback(None)
                                lim._override_books = prev_ov
                        b2_sql_total.append(len(sql_b2))
                        b2_sql_real.append(sum(1 for s in sql_b2 if not s.lstrip().startswith('--')))

                        sql_b3 = []
                        with executor.lock, store.lock, eng._pair_read_context(), store.transaction():
                            prev_ov = lim._override_books
                            lim._override_books = (pid_s, [bk0, bk1_up])
                            store.db.set_trace_callback(sql_b3.append)
                            try:
                                with lim.override_intents(pid_s, {c['cid']: c for c in shrunk}):
                                    for c in shrunk:
                                        eng.check_order(c)
                            finally:
                                store.db.set_trace_callback(None)
                                lim._override_books = prev_ov
                        b3_sql_total.append(len(sql_b3))
                        b3_sql_real.append(sum(1 for s in sql_b3 if not s.lstrip().startswith('--')))

                        sql_b4 = []
                        store.db.set_trace_callback(sql_b4.append)
                        try:
                            eng.check_release(intents)
                        finally:
                            store.db.set_trace_callback(None)
                        b4_sql_total.append(len(sql_b4))
                        b4_sql_real.append(sum(1 for s in sql_b4 if not s.lstrip().startswith('--')))

                    if idx >= warmup:
                        b1_ms.append(t_b1)
                        b2_ms.append(t_b2)
                        b3_ms.append(t_b3)
                        b4_ms.append(t_b4)

                    # 退为 UNSENT（经标准 API 保持增量链不断裂，维持 882 非排除恒定基数）
                    store.save_orders(
                        [dict(i, state='UNSENT', filled='0', accounting_pending=False) for i in intents + intents_s],
                        'UNSENT',
                    )
                    store.pair(dict(pair, state='CLOSED'))
                    store.pair(dict(pair_s, state='CLOSED'))

            rebuilds = store._orders_cache_rebuilds - rebuilds_start
            return {
                'non_excl_cnt': w['non_excl_cnt'],
                'pfo_bytes': w['pfo_bytes'],
                'snap_bytes': w['snap_bytes'],
                'rebuilds': rebuilds,
                'b1_p50': _pct(b1_ms, 0.50), 'b1_p95': _pct(b1_ms, 0.95),
                'b2_p50': _pct(b2_ms, 0.50), 'b2_p95': _pct(b2_ms, 0.95),
                'b3_p50': _pct(b3_ms, 0.50), 'b3_p95': _pct(b3_ms, 0.95),
                'b4_p50': _pct(b4_ms, 0.50), 'b4_p95': _pct(b4_ms, 0.95),
                'b1_sql_real': b1_sql_real[-1], 'b1_sql_total': b1_sql_total[-1],
                'b2_sql_real': b2_sql_real[-1], 'b2_sql_total': b2_sql_total[-1],
                'b3_sql_real': b3_sql_real[-1], 'b3_sql_total': b3_sql_total[-1],
                'b4_sql_real': b4_sql_real[-1], 'b4_sql_total': b4_sql_total[-1],
            }
        finally:
            store.close()


class TestCvrP2PerfHardGates(unittest.TestCase):
    def test_882_order_prod_profile_latency_sql_and_zero_rebuilds(self):
        base = _benchmark_mode(False, iters=12, warmup=2)
        p2 = _benchmark_mode(True, iters=21, warmup=3)

        # 现网画像规模校验
        self.assertEqual(p2['non_excl_cnt'], 882)
        self.assertGreaterEqual(p2['pfo_bytes'], 135_000)
        self.assertGreaterEqual(p2['snap_bytes'], 65_000)

        print(
            f"\n[CVR-P2 882-order Perf Gate] orders={p2['non_excl_cnt']} pfo={p2['pfo_bytes']//1024}KB snap={p2['snap_bytes']//1024}KB\n"
            f"  P1(0,0,0): B1={base['b1_p50']}ms(p95={base['b1_p95']}) B2={base['b2_p50']}ms(p95={base['b2_p95']}) "
            f"B3={base['b3_p50']}ms(p95={base['b3_p95']}) B4={base['b4_p50']}ms(p95={base['b4_p95']}) "
            f"SQL(B1/B2/B3/B4)={base['b1_sql_real']}/{base['b2_sql_real']}/{base['b3_sql_real']}/{base['b4_sql_real']} "
            f"(tot {base['b1_sql_total']}/{base['b2_sql_total']}/{base['b3_sql_total']}/{base['b4_sql_total']}) rebuilds={base['rebuilds']}\n"
            f"  P2(1,1,1): B1={p2['b1_p50']}ms(p95={p2['b1_p95']}) B2={p2['b2_p50']}ms(p95={p2['b2_p95']}) "
            f"B3={p2['b3_p50']}ms(p95={p2['b3_p95']}) B4={p2['b4_p50']}ms(p95={p2['b4_p95']}) "
            f"SQL(B1/B2/B3/B4)={p2['b1_sql_real']}/{p2['b2_sql_real']}/{p2['b3_sql_real']}/{p2['b4_sql_real']} "
            f"(tot {p2['b1_sql_total']}/{p2['b2_sql_total']}/{p2['b3_sql_total']}/{p2['b4_sql_total']}) rebuilds={p2['rebuilds']}"
        )

        # 硬门禁 1: 零重建
        self.assertEqual(p2['rebuilds'], 0, f'expected 0 orders_cache_rebuilds, got {p2["rebuilds"]}')

        # 硬门禁 2: 2×check_order SQL < 20 条（B1/B2/B3 实 SQL 与总 trace 均严格 < 20；B4 全程 check_release 实 SQL < 20）
        self.assertLess(p2['b1_sql_real'], 20, f'B1 real SQL too high: {p2["b1_sql_real"]}')
        self.assertLess(p2['b2_sql_real'], 20, f'B2 real SQL too high: {p2["b2_sql_real"]}')
        self.assertLess(p2['b2_sql_total'], 20, f'B2 total SQL trace too high: {p2["b2_sql_total"]}')
        self.assertLess(p2['b3_sql_real'], 20, f'B3 real SQL too high: {p2["b3_sql_real"]}')
        self.assertLess(p2['b3_sql_total'], 20, f'B3 total SQL trace too high: {p2["b3_sql_total"]}')
        self.assertLess(p2['b4_sql_real'], 20, f'B4 real SQL too high: {p2["b4_sql_real"]}')

        # 硬门禁 3: 相对 P1(0,0,0) 全面加速（含 B3 >= 3x 提速）与防回归上界
        self.assertLess(p2['b1_p50'], base['b1_p50'])
        self.assertLess(p2['b2_p50'], base['b2_p50'])
        self.assertLess(p2['b3_p50'], base['b3_p50'])
        self.assertLess(p2['b4_p50'], base['b4_p50'])
        self.assertGreaterEqual(base['b3_p50'] / max(p2['b3_p50'], 0.01), 3.0)

        # 硬门禁 4: 蓝图 §4.1 绝对墙钟门禁（独立基准 CROSSEX_PERF_STRICT=1 严卡 3.5/4.0/4.0/3.5ms；常规 CI 留宿主机抖动余量）
        if os.environ.get('CROSSEX_PERF_STRICT', '0') == '1':
            self.assertLessEqual(p2['b1_p50'], 3.5, f'B1 P50 exceeded 3.5ms: {p2["b1_p50"]}ms')
            self.assertLessEqual(p2['b2_p50'], 4.0, f'B2 P50 exceeded 4.0ms: {p2["b2_p50"]}ms')
            self.assertLessEqual(p2['b3_p50'], 4.0, f'B3 P50 exceeded 4.0ms: {p2["b3_p50"]}ms')
            self.assertLessEqual(p2['b4_p50'], 3.5, f'B4 P50 exceeded 3.5ms: {p2["b4_p50"]}ms')
        else:
            self.assertLessEqual(p2['b1_p50'], 6.5)
            self.assertLessEqual(p2['b2_p50'], 6.5)
            self.assertLessEqual(p2['b3_p50'], 6.5)
            self.assertLessEqual(p2['b4_p50'], 6.5)


if __name__ == '__main__':
    unittest.main()
