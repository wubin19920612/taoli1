"""Read plan, snapshot invalidation and HTTP lane regression tests."""
from concurrent.futures import ThreadPoolExecutor
import sqlite3
import threading
from time import perf_counter
import unittest
from unittest.mock import patch

import test_api
from test_exec import intent, setUpModule, tearDownModule
from test_round8_universe import native
from tools.crossex_exec import api_data, remote_view
from tools.crossex_exec.management import Management
from tools.crossex_exec.universe import Universe


class ReadPerformance(test_api.APIFixture, unittest.TestCase):
    start = test_api.HTTPTests.start
    request = test_api.HTTPTests.request

    def snapshot(self):
        self.store.set_meta('account_snapshot', dict(captured_at=test_api.NOW, snapshot_version=1,
            raw_positions=dict(crossex=[], bitget=[]), positions={}))

    def test_actual_plans(self):
        self.snapshot()
        statements = []
        connect = sqlite3.connect

        def traced(*args, **kwargs):
            conn = connect(*args, **kwargs)
            conn.set_trace_callback(statements.append)
            return conn

        with patch.object(sqlite3, 'connect', traced):
            for endpoint in ('positions', 'trades', 'stats', 'remote-positions', 'summary'):
                self.get(endpoint)
            Management(self.path).get('config/audit')
        for needle, index in [('INDEXED BY pairs_open', 'pairs_open'),
                              ('closed_at\') DESC', 'pairs_closed_at'),
                              ("closed_at') >=", 'pairs_closed_at'),
                              ('INDEXED BY orders_non_excluded', 'orders_non_excluded'),
                              ("kind='ALERT'", 'events_alert_id'),
                              ("kind IN ('CONFIG_CHANGED'", 'events_config_audit_id')]:
            sql = next(q for q in statements if needle in q)
            plan = [row[3] for row in self.store.db.execute('EXPLAIN QUERY PLAN '+sql)]
            self.assertIn(index, str(plan), sql)

    def test_summary_revision_and_utc(self):
        pair = self.pair(closed=test_api.NOW)
        with patch.object(api_data, 'trade', wraps=api_data.trade) as trade:
            self.assertEqual(self.get('summary')['today']['trades'], 1)
            # 高频无关写入（events / account_snapshot / baseline_state）绝不应使已平仓汇总缓存失效
            self.store.event('SKIP', dict(at=test_api.NOW, reason='book_stale'))
            self.store.set_meta('account_refresh', dict(captured_at=test_api.NOW, completed_at=test_api.NOW))
            self.view.clock = lambda: test_api.NOW + 86400
            start = perf_counter()
            self.assertEqual(self.get('summary')['today']['trades'], 0)
            print('summary warm ms', round((perf_counter()-start)*1000, 2))
            self.assertEqual(trade.call_count, 1)
            self.store.pair(dict(pair, net_usd='5'))
            self.assertEqual(self.get('summary')['total']['net_usd'], 5)
            self.store.save_order(dict(intent('new'), pair_id='other', state='SHADOW'))
            self.get('summary')
            self.assertEqual(trade.call_count, 3)
            # 触发器被篡改/删除（schema_version 变化）时必须立刻失效并回退实时扫描
            with self.store.db:
                self.store.db.execute('DROP TRIGGER pairs_update')
                self.store.db.execute("UPDATE pairs SET value=json_set(value,'$.net_usd','7')")
            self.assertEqual(self.get('summary')['total']['net_usd'], 7)
            self.assertEqual(trade.call_count, 4)

    def test_unrelated_writes_keep_remote_and_universe_cache_hot(self):
        self.snapshot()
        self.store.save_order(dict(intent('t1'), state='TERMINAL'))
        items = [native(ex, 'ABC'+str(n), 'crypto' if ex == 'bitget' else 'unconfirmed')
                 for n in range(10) for ex in ('bitget', 'bybit')]
        self.store.set_meta('mapping', dict(at=1000, instruments={i.market.key: i.dump() for i in items}))
        mgmt = Management(self.path)
        cat_calls = []
        orig_cat = Universe.description_catalog

        def spy_cat(u):
            cat_calls.append(1)
            return orig_cat(u)

        with patch.object(remote_view, 'route_symbol', wraps=remote_view.route_symbol) as route, \
                patch.object(Universe, 'description_catalog', spy_cat):
            self.get('remote-positions')
            mgmt.get('universe')
            self.assertEqual(route.call_count, 1)
            self.assertEqual(len(cat_calls), 1)
            # 模拟线上每秒高频刷新的事件与账户快照写入，不得击穿 orders / catalog 缓存
            self.store.event('RECONCILE', dict(at=test_api.NOW + 1, risk='RUN'))
            self.store.set_meta('account_snapshot', dict(captured_at=test_api.NOW + 1, snapshot_version=2,
                raw_positions=dict(crossex=[], bitget=[]), positions={}))
            self.get('remote-positions')
            mgmt.get('universe')
            self.assertEqual(route.call_count, 1)
            self.assertEqual(len(cat_calls), 1)
            # 修改 universe_decisions 后必须立刻失效重建
            self.store.set_meta('universe_decisions', {'ABC0': {'excluded': True}})
            mgmt.get('universe')
            self.assertEqual(len(cat_calls), 2)

    def test_summary_does_not_double_charge_closed_budget_and_rejects_rogue_trigger(self):
        # 含嵌套 "state" 的 CLOSED 记录只应由 _closed_rows 严格解码一次，不被 check_excluded 重复扣减预算
        p = self.pair(identity='nested', state='CLOSED', closed=test_api.NOW, net='2.5')
        p['note'] = {'state': 'nested_info'}
        self.store.pair(p)
        decoded = []
        orig_decode = api_data.Budget.decode_exact

        def track(b, raw):
            if '"nested_info"' in raw:
                decoded.append(raw)
            return orig_decode(b, raw)

        with patch.object(api_data.Budget, 'decode_exact', track):
            self.assertEqual(self.get('summary')['total']['trades'], 1)
        self.assertEqual(len(decoded), 1)
        # 在 table_revision 上附加恶意触发器时，缓存必须拒绝启用并实时读出最新数据
        with self.store.db:
            self.store.db.execute(
                "CREATE TRIGGER rogue_rev AFTER UPDATE ON table_revision BEGIN SELECT 1; END"
            )
            self.store.db.execute("UPDATE pairs SET value=json_set(value,'$.net_usd','9')")
        self.assertEqual(self.get('summary')['total']['net_usd'], 9)

    def test_duplicate_and_legacy(self):
        self.store.db.execute("INSERT INTO pairs(id,value) VALUES ('x',?)",
                              ('{"state":"SHADOW","st\\u0061te":"OPEN"}',))
        for endpoint in ('summary', 'positions'):
            with self.assertRaisesRegex(ValueError, 'duplicate_json_key'):
                self.get(endpoint)
        legacy = self.path.with_name('legacy.db')
        with sqlite3.connect(legacy) as db:
            db.executescript('CREATE TABLE pairs(id,value); CREATE TABLE orders(value);'
                             'CREATE TABLE meta(key,value); CREATE TABLE events(id,kind,at,value);')
        db.close()
        self.view.path = legacy
        self.assertEqual(self.get('positions'), [])
        self.assertEqual(self.get('summary')['total']['trades'], 0)
        self.assertIsNone(self.view._closed.entry)

    def test_remote_history(self):
        self.snapshot()
        for state in ('SHADOW','UNSENT','TERMINAL'):
            self.store.save_order(dict(intent(state), state=state))
        with patch.object(remote_view, 'route_symbol', wraps=remote_view.route_symbol) as route:
            self.get('remote-positions')
            start = perf_counter()
            self.get('remote-positions')
            print('remote warm ms', round((perf_counter()-start)*1000, 2))
            self.assertEqual(route.call_count, 1)
            self.assertEqual(self.view._owned.entry[1], frozenset({('crossex','BINANCE_FUTURE_BTC_USDT')}))
        self.store.db.execute("INSERT INTO orders(cid,value) VALUES ('bad',?)",
                              ('{"state":"UNSENT","state":"TERMINAL"}',))
        with self.assertRaisesRegex(ValueError, 'duplicate_json_key'):
            self.get('remote-positions')

    def test_catalog(self):
        items = [native(ex, 'XYZ'+str(n), 'crypto' if ex == 'bitget' else 'unconfirmed')
                 for n in range(300) for ex in ('bitget','bybit','gate')]
        self.store.set_meta('mapping', dict(at=1000, instruments={i.market.key:i.dump() for i in items}))
        universe = Universe(self.store, clock=lambda: 1000)
        details = universe.eligibility_details

        def slow(i, **kw):
            return details(i, **dict(kw, by_base=None))

        with patch.object(universe, 'eligibility_details', slow):
            start = perf_counter()
            expected = universe.describe()
            old = perf_counter()-start
        start = perf_counter()
        result = universe.describe()
        elapsed = perf_counter()-start
        print('900 markets old/new ms', round(old*1000, 2), round(elapsed*1000, 2))
        self.assertLess(elapsed, .5)
        self.assertEqual(result, expected)
        self.assertEqual(len(result), 300)

    def test_history_isolation(self):
        self.logs, self.real_server = [], test_api.api._Server
        service = self.start()
        original = service.view.get
        for name in ('trades', 'stats'):
            entered, release = threading.Event(), threading.Event()

            def slow(endpoint, query):
                if endpoint == name:
                    entered.set()
                    release.wait(5)
                return original(endpoint, query)

            with patch.object(service.view, 'get', slow), ThreadPoolExecutor(1) as pool:
                history = pool.submit(self.request, service, '/api/v1/'+name)
                try:
                    self.assertTrue(entered.wait(2))
                    for endpoint in ('summary', 'positions', 'remote-positions', 'external-positions'):
                        self.assertEqual(self.request(service, '/api/v1/'+endpoint)[0], 200)
                    self.assertFalse(history.done())
                finally:
                    release.set()
                self.assertEqual(history.result()[0], 200)

    def test_trades_and_stats_cache_revision_time_window_and_isolation(self):
        self.view.sim_path = None
        pair = self.pair(identity='p1', closed=test_api.NOW - 100, net='2.5')
        with patch.object(api_data, 'trade', wraps=api_data.trade) as trade_spy:
            t1 = self.get('trades', limit='50')
            s1 = self.get('stats', days='7')
            self.assertEqual(len(t1), 1)
            self.assertEqual(s1['n'], 1)
            self.assertEqual(trade_spy.call_count, 2)
            # 外部修改返回值不得污染缓存。
            t1[0]['symbol'] = 'MUTATED'
            s1['n'] = 999
            # 高频无关写入不得击穿 trades / stats 缓存。
            self.store.event('RECONCILE', dict(at=test_api.NOW + 1, risk='RUN'))
            self.store.set_meta('account_refresh', dict(captured_at=test_api.NOW + 1, completed_at=test_api.NOW + 1))
            t2 = self.get('trades', limit='50')
            s2 = self.get('stats', days='7')
            self.assertEqual(t2[0]['symbol'], 'BTCUSDT')
            self.assertEqual(s2['n'], 1)
            self.assertEqual(trade_spy.call_count, 2)
            # 时间前推但未滑出 7 天窗口：stats 保持命中。
            self.view.clock = lambda: test_api.NOW + 3600
            self.assertEqual(self.get('stats', days='7')['n'], 1)
            self.assertEqual(trade_spy.call_count, 2)
            # 时间前推导致最早成交滑出 7 天窗口：stats 自动失效重算为 0。
            self.view.clock = lambda: test_api.NOW + 7 * 86400
            self.assertEqual(self.get('stats', days='7')['n'], 0)
            self.assertEqual(trade_spy.call_count, 2)
            # 时钟回拨（< t0）也必须失效重算，恢复 n=1。
            self.view.clock = lambda: test_api.NOW
            self.assertEqual(self.get('stats', days='7')['n'], 1)
            self.assertEqual(trade_spy.call_count, 3)
            # 新增一条未来时间戳平仓记录：当前不计入，但推进时钟越过 next_future 时自动失效纳入。
            self.pair(identity='p_future', closed=test_api.NOW + 50, net='1.5')
            self.assertEqual(self.get('stats', days='7')['n'], 1)
            self.view.clock = lambda: test_api.NOW + 50
            self.assertEqual(self.get('stats', days='7')['n'], 2)
            # 修改 pairs 表内容后 trades 立刻失效。
            self.store.pair(dict(pair, net_usd='9.5'))
            t3 = self.get('trades', limit='50')
            self.assertEqual(next(r for r in t3 if r['id'] == 'p1')['net_usd'], 9.5)

    def test_baseline_counts_sql_matches_python_semantics(self):
        now = test_api.NOW
        rows = [
            ('fresh_ready', None, None, 10, now - 10, now - 5, 1, 0, now - 5, now - 5),
            ('stale_latest', None, None, 10, now - 100, now - 91, 1, 0, now - 5, now - 5),
            ('stale_at', None, None, 10, now - 10, now - 5, 1, 0, now - 95, now - 95),
            ('future_at', None, None, 10, now - 5, now + 1, 1, 0, now - 5, now - 5),
            ('blocked_only', None, None, 10, now - 10, now - 5, 0, 1, now - 5, now - 5),
            ('ready_and_blocked', None, None, 10, now - 10, now - 5, 1, 1, now - 5, now - 5),
            ('null_latest', None, None, 10, None, None, 1, 0, now - 5, now - 5),
            ('inf_latest', None, None, 10, now - 10, float('inf'), 1, 0, now - 5, now - 5),
        ]
        with self.store.db:
            self.store.db.executemany('INSERT INTO baseline_state VALUES (?,?,?,?,?,?,?,?,?,?)', rows)
        summary = self.get('summary')
        self.assertEqual(summary['baseline_ready_pairs'], 2)
        self.assertEqual(summary['structural_spread_pairs'], 2)
        # 异常存储类型（下划线数值文本 / 空 BLOB）自动回退 Python 精确判定。
        with self.store.db:
            self.store.db.execute(
                'INSERT INTO baseline_state VALUES (?,?,?,?,?,?,?,?,?,?)',
                ('underscore_str', None, None, 10, now - 10, f'{int(now - 5):_}', 1, b'', now - 5, now - 5),
            )
        summary2 = self.get('summary')
        self.assertEqual(summary2['baseline_ready_pairs'], 3)
        self.assertEqual(summary2['structural_spread_pairs'], 2)

    def test_history_cache_edge_cases_decimal_ctx_budget_and_bool_closed_at(self):
        import decimal
        self.view.sim_path = None
        self.pair(identity='p1', closed=test_api.NOW - 100, net='2.5')
        # 1) Decimal 上下文变化必须隔离缓存键。
        with decimal.localcontext() as ctx:
            ctx.prec = 4
            t_low = self.get('trades', limit='50')
        with decimal.localcontext() as ctx:
            ctx.prec = 28
            t_hi = self.get('trades', limit='50')
        self.assertEqual(len(t_low), 1)
        self.assertEqual(len(t_hi), 1)
        self.assertEqual(len(self.view._trades.entry[1]), 2)
        # 2) 先预热 trades/stats 双缓存，确认缓存命中路径仍严格遵守预算截止时间。
        self.assertEqual(self.get('stats', days='7')['n'], 1)
        self.assertIsNotNone(self.view._trades.entry)
        self.assertIsNotNone(self.view._stats.entry)
        orig_budget = api_data.Budget

        class ExpiredBudget(orig_budget):
            def __init__(self):
                super().__init__()
                self.deadline = 0.0

        with patch.object(api_data, 'Budget', ExpiredBudget):
            for ep, kw in (('trades', {'limit': '50'}), ('stats', {'days': '7'})):
                with self.assertRaisesRegex(TimeoutError, 'api_read_budget'):
                    self.get(ep, **kw)
        # 3) JSON boolean closed_at=true 在时钟推进过 1 时必须被 stats 未来边界捕获并重算。
        self.view.clock = lambda: 0.0
        self.store.db.execute(
            "INSERT INTO pairs(id, value) VALUES ('bool_pair', ?)",
            ('{"id":"bool_pair","state":"CLOSED","closed_at":true,"opened_at":0,"funding_known":true,"accounting_pending":false,"net_usd":"1","instruments":[{"market":{"exchange":"gate","market_type":"future","raw_symbol":"BTC_USDT"},"spec":{"base":"BTC","quote":"USDT","contract_size":"1"}},{"market":{"exchange":"bitget","market_type":"future","raw_symbol":"BTCUSDT"},"spec":{"base":"BTC","quote":"USDT","contract_size":"1"}}]}',),
        )
        self.assertEqual(self.get('stats', days='7')['n'], 0)
        self.view.clock = lambda: 1.0
        self.assertEqual(self.get('stats', days='7')['n'], 1)
