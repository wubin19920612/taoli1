"""python -m tools.crossex_exec run --env-file /private/path (shadow by default)."""
import argparse
from collections import OrderedDict, deque
import copy
from dataclasses import replace
from contextlib import contextmanager, nullcontext
import http.client
import json
import os
from pathlib import Path
import signal
import sys
import threading
import time
import uuid
from .security import Credentials, REDACTOR, load_env
from .storage import Store
from .transport import Transport
from .adapters import CrossEx, Bitget
from .accounts import Accounts
from .market import MarketData
from .baseline import supported_base
from .engine import Engine
from .background import exception_details
from .limits import DEFAULT_VAR, DEFAULT_ENV
from .reporting import report
from .api import start_api
from .equity import EquityAdmin
from tools.fill_sim.network import ShadowAPI
from .management import phase3_runtime
from .prewarm import Prewarmer, PublicBudget
from .trigger_bus import CandidateBus, WakeHub
from .ws_books import WsBooks, URLS


FATAL_REASON = 'startup_or_runtime_failed_closed'


def emit(kind,**fields):
    print(json.dumps(REDACTOR.clean(dict(kind=kind,at=time.time(),**fields)),allow_nan=False),flush=True)


@contextmanager
def fatal_events(store):
    """Persist before Store closes; journal failure must not replace the cause."""
    try:
        yield
    except Exception as error:
        try:
            store.event('FATAL',dict(reason=FATAL_REASON,**exception_details(error)))
        except Exception:
            pass
        raise


@contextmanager
def maintenance_lock(path):
    """Use the SAME lifetime flock as run; never bypass a running coordinator."""
    import fcntl
    with open(str(path)+'.lock','a',encoding='utf-8') as lock:
        try:
            fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
            acquired=True
        except BlockingIOError:
            acquired=False
        yield acquired


def running_rebaseline(config,reason):
    from .api import parse_bind
    token=config.get('CROSSEX_EXEC_ADMIN_TOKEN','')
    if not token or token==config.get('CROSSEX_EXEC_API_TOKEN'):
        raise ValueError('running_executor_admin_required')
    addresses=parse_bind(config.get('CROSSEX_EXEC_API_BIND'))
    address=next((a for a in addresses if a[0]=='127.0.0.1'),addresses[0])
    conn=http.client.HTTPConnection(*address,timeout=20)
    try:
        conn.request('POST','/api/v1/equity/rebaseline',body=json.dumps(dict(confirm=True,reason=reason)),
                     headers={'X-Api-Token':token,'Content-Type':'application/json'})
        response=conn.getresponse()
        raw=response.read(131073)
        if len(raw)>131072:
            raise ValueError('admin_response_invalid')
        value=json.loads(raw)
        if response.status!=200:
            from .equity import ADMIN_REFUSALS
            if isinstance(value,dict) and value.get('error') in ADMIN_REFUSALS:
                raise ValueError(value['error'])
            raise ValueError('running_rebaseline_refused')
        return value
    finally:
        conn.close()


def run_maintenance(config,args):
    path=Path(config.get('CROSSEX_DB',DEFAULT_VAR+'/crossex-exec.db'))
    if not path.is_file():
        raise ValueError('database_not_found')
    with maintenance_lock(path) as acquired:
        if not acquired:
            if args.command in ('external-register','external-unregister'):
                result=running_external(config,args)
            elif args.command!='rebaseline':
                raise ValueError('release_requires_stopped_service')
            else:
                result=running_rebaseline(config,args.reason)
        else:
            # Live writes are disabled even when the env is configured for live.
            cross=CrossEx(Transport('gate',Credentials(config.get('CROSSEX_API_KEY',''),config.get('CROSSEX_API_SECRET','')),
                                    live=False),config.get('CROSSEX_POSITION_MODE','DUAL'))
            bitget=Bitget(Transport('bitget',Credentials(config.get('BITGET_API_KEY',''),config.get('BITGET_API_SECRET',''),
                             config.get('BITGET_API_PASSPHRASE','')),live=False),config.get('BITGET_POSITION_MODE','hedge_mode'))
            with Store(path) as store:
                if args.command in ('external-register','external-unregister'):
                    from .external import ExternalAdmin
                    from .market import RULES_URL
                    market=MarketData(store)
                    try:
                        rules=market.fetch('gate',RULES_URL,priority=2)
                        if not isinstance(rules,list):
                            raise ValueError('external_catalog_unavailable')
                        store.set_meta('external_catalog',dict(at=time.time(),rules=rules))
                    finally:
                        market.close()
                    result=ExternalAdmin(store,Accounts(cross,bitget)).apply(**external_body(args),
                        registered=args.command=='external-register',source='cli')
                else:
                    result=EquityAdmin(store,Accounts(cross,bitget)).apply(confirm=args.confirm,reason=args.reason,
                                source='cli',release_halt=args.command=='release-halt')
        emit('maintenance_complete',action=args.command,result=result)
        return 0


def external_body(args):
    from .external import checked_identity
    return dict(identity=checked_identity(dict(route=args.route,exchange_type=args.exchange_type,
        business=args.business,symbol=args.symbol,quote=args.quote,dex=args.dex)),
        expected_status=args.expected_status,reason=args.reason)


def running_external(config,args):
    from .api import parse_bind
    token=config.get('CROSSEX_EXEC_ADMIN_TOKEN','')
    if not token or token==config.get('CROSSEX_EXEC_API_TOKEN'):
        raise ValueError('running_executor_admin_required')
    addresses=parse_bind(config.get('CROSSEX_EXEC_API_BIND'))
    address=next((a for a in addresses if a[0]=='127.0.0.1'),addresses[0])
    conn=http.client.HTTPConnection(*address,timeout=20)
    try:
        action='register' if args.command=='external-register' else 'unregister'
        conn.request('POST','/api/v1/external-positions/'+action,body=json.dumps(external_body(args)),
            headers={'X-Api-Token':token,'Content-Type':'application/json'})
        response=conn.getresponse()
        raw=response.read(131073)
        if len(raw)>131072:
            raise ValueError('admin_response_invalid')
        value=json.loads(raw)
        if response.status!=200:
            # Preserve the conflict status, never auto-fetch and retry a write.
            from .external import REFUSALS
            reason=value.get('error') if isinstance(value,dict) else None
            raise ValueError(reason if reason in REFUSALS|{'external_conflict'} else 'external_write_refused')
        return value
    finally:
        conn.close()


def finish_shutdown(engine):
    """Only this invocation's explicit verification can authorize exit 0."""
    try:
        status=engine.flatten_all('shutdown')
    except Exception:
        status=None
    if isinstance(status,dict):
        emit('shutdown_positions',**status)
    if (not isinstance(status,dict) or status.get('verified') is not True
            or status.get('program_flat') is not True or engine.store.pairs(active=True)):
        emit('alert',reason='shutdown_residual_exposure')
        return 1
    return 0


def emit_engine_alert(store,reason):
    details={}
    if reason=='external_income_unverifiable':
        value=store.meta('external_income',{})
        details={k:value[k] for k in ('activity_failure','income_failure') if k in value}
    emit('alert',reason=reason,**details)


def _trigger_priority(row):
    if not isinstance(row, dict):
        return 0.0
    spread = row.get('open_spread_pct')
    if isinstance(spread, (int, float)) and not isinstance(spread, bool):
        import math
        try:
            if math.isfinite(spread):
                return float(spread)
        except OverflowError:
            return 0.0
    return 0.0


class _SeenTriggers:
    """Share DB-confirmed trigger IDs between the coordinator and shadow poller."""
    def __init__(self, limit=4096):
        self._limit = limit
        self._ids = OrderedDict()
        self._lock = threading.Lock()

    def contains(self, key):
        with self._lock:
            if key not in self._ids:
                return False
            self._ids.move_to_end(key)
            return True

    def add(self, key):
        with self._lock:
            self._ids[key] = None
            self._ids.move_to_end(key)
            if len(self._ids) > self._limit:
                self._ids.popitem(last=False)


def _trigger_exists(store, row_id):
    with getattr(store, 'lock', nullcontext()):
        exists = bool(store.db.execute('SELECT 1 FROM triggers WHERE id=?', (row_id,)).fetchone())
        committed = exists and not getattr(store.db, 'in_transaction', False)
    return exists, committed


def consume_triggers(engine, store, source, pending_rows, *, monotonic=None, budget_seconds=1.0, seen_ids=None):
    """单线程页内快扫：纯本地跳过在预算内连续推进，进入重度阶段立即让权回 tick。"""
    if not engine.can_open():
        return
    polled = source.poll()
    can_open_ok = False
    if polled and seen_ids is not None:
        polled = [r for r in polled if not (isinstance(r, dict) and seen_ids.contains(r.get('id')))]
    if polled:
        polled_ids = {r.get('id') for r in polled if isinstance(r, dict) and r.get('id') is not None}
        tail = [r for r in pending_rows if not (isinstance(r, dict) and r.get('id') in polled_ids)]
        merged = list(polled) + tail[:max(0, 600 - len(polled))]
        merged.sort(key=_trigger_priority, reverse=True)
        pending_rows.clear()
        pending_rows.extend(merged)
    if not pending_rows:
        return
    mono = monotonic or getattr(time, 'monotonic', time.time)
    batch_started = mono()
    checked = False
    while pending_rows:
        if checked and mono() - batch_started >= budget_seconds:
            break
        row = pending_rows.popleft()
        checked = True
        row_id = row.get('id') if isinstance(row, dict) else None
        if seen_ids is not None and seen_ids.contains(row_id):
            continue
        if row_id is not None:
            exists, committed = _trigger_exists(store, row_id)
            if exists:
                if seen_ids is not None and committed:
                    seen_ids.add(row_id)
                continue
        if not can_open_ok:
            try:
                can_open_ok = bool(engine.can_open())
            except Exception:
                pending_rows.appendleft(row)
                raise
            if not can_open_ok:
                pending_rows.appendleft(row)
                break
        try:
            engine.ingest(row)
        except Exception:
            try:
                claimed = row_id is not None and _trigger_exists(store, row_id)[0]
            except Exception:
                claimed = False
            if not claimed:
                pending_rows.appendleft(row)
            raise
        can_open_ok = False
        if bool(getattr(engine, 'last_ingest_yielded', True)) or mono() - batch_started >= budget_seconds:
            break


class ShadowPoller:
    """后台拉取最新开放页，合并尚未被协调器取走的记录。"""
    def __init__(self, source, hub, *, is_seen=None, interval_fn=None):
        self.source, self.hub = source, hub
        self.is_seen, self.interval_fn = is_seen, interval_fn
        self.lock = threading.Lock()
        self.rows = {}
        self.done = threading.Event()
        self.thread = threading.Thread(target=self._run, name='exec-shadow-poll', daemon=True)

    def _run(self):
        while not self.done.is_set():
            try:
                rows = []
                for row in self.source.poll() or ():
                    identity = row.get('id')
                    if isinstance(identity, str) and (self.is_seen is None or not self.is_seen(identity)):
                        rows.append((identity, row))
                if rows:
                    with self.lock:
                        for identity, row in rows:
                            self.rows.pop(identity, None)
                            self.rows[identity] = row
                        while len(self.rows) > 600:
                            del self.rows[next(iter(self.rows))]
                    self.hub.notify('shadow')
                delay = max(0.05, float(self.interval_fn())) if self.interval_fn else 0.25
            except Exception:
                delay = 1.25
            self.done.wait(delay)

    def poll(self):
        with self.lock:
            rows, self.rows = self.rows, {}
        return list(rows.values())

    def stop(self):
        self.done.set()
        if self.thread.ident is not None:
            self.thread.join()


class Phase3Coordinator:
    def __init__(self, engine, store, config, transports):
        self.engine, self.store, self.config = engine, store, config
        self.transports = transports
        self.hub = WakeHub()
        self._on_account_publish = lambda: self.hub.notify('account_refresh')
        self.engine.on_account_publish = self._on_account_publish
        self.seen_triggers = _SeenTriggers(4096)
        self.budget = PublicBudget()
        self.ws = self.warmer = None
        self.retired = []
        self.version = -1
        self.next_catalog = 0
        self.markets = {}
        self.eligible_count = 0
        self._select_cache = None

    def _select(self):
        engine = self.engine
        catalog = engine.market.mapping
        raw_mappings = self.store.meta('symbol_mappings', {}) or {}
        decisions = self.store.meta('universe_decisions', {}) or {}
        bases_key = tuple(engine.bases or ())
        universe_sig = (engine.universe, getattr(engine.universe, 'eligibility_details', None))
        catalog_sig = tuple(
            (k, inst.market, inst.spec, inst.symbol, inst.tick, inst.category, type(inst.category),
             inst.canonical_base, inst.quantity_multiplier, inst.mapping_id, inst.rule_type, inst.default_leverage)
            for k, inst in catalog.items()
        )
        cached = self._select_cache
        if (cached is not None and cached[0] == catalog_sig and cached[1] == raw_mappings
                and cached[2] == decisions and cached[3] == bases_key and cached[4] == universe_sig):
            eligible_groups, eligible_keys, self.eligible_count = cached[5], cached[6], cached[7]
        else:
            families, groups, mappings = {}, {}, {}
            for key, inst in catalog.items():
                families.setdefault(inst.spec.base, {})[key] = inst
            for row in raw_mappings.values():
                if row.get('available', True) and row.get('status') == 'confirmed':
                    for leg in row['legs']:
                        key = leg['market_key']
                        # 同一订阅只能有一套共同单位。多重映射仍交给 Shadow 逐对解析。
                        mappings[key] = None if key in mappings else (row['id'], row['base'], leg['quantity_multiplier'])
            for key, inst in catalog.items():
                if inst.market.exchange not in URLS or inst.market.market_type != 'future':
                    continue
                if key in mappings:
                    if mappings[key] is None:
                        continue
                    identity, base, multiplier = mappings[key]
                    inst = replace(inst, mapping_id=identity, canonical_base=base, quantity_multiplier=multiplier)
                if not supported_base(inst.base):
                    continue
                if engine.bases and inst.base not in engine.bases:
                    continue
                try:
                    kind = engine.universe.eligibility_details(inst, catalog=families[inst.spec.base], decisions=decisions)
                except ValueError:
                    continue
                group = inst.base, inst.spec.quote, kind['category'], kind['underlying_market'], inst.mapping_id
                groups.setdefault(group, []).append(inst)
            eligible_groups = tuple((identity, tuple(replace(i) for i in group))
                                    for identity, group in groups.items() if len(group) >= 2)
            eligible_keys = tuple(i.market.key for _, group in eligible_groups for i in group)
            self.eligible_count = len(eligible_keys)
            self._select_cache = (catalog_sig, copy.deepcopy(raw_mappings), copy.deepcopy(decisions),
                                  bases_key, universe_sig, eligible_groups, eligible_keys, self.eligible_count)
        lookup = getattr(self.store, 'market_tickers', None)
        quotes = lookup(eligible_keys) if lookup is not None else (self.store.meta('market_tickers', {}) or {})
        def priority(group):
            return (all(i.market.key in self.markets for i in group),
                    max((float(quotes.get(i.market.key, {}).get('volume') or 0) for i in group), default=0))
        # 以完整币组计入驻留上限。未订阅的币组仍可走 Shadow。
        markets = {}
        classes = {}
        for identity, group in sorted(eligible_groups, key=lambda item: priority(item[1]), reverse=True):
            if len(markets) + len(group) <= 192:
                markets.update((i.market.key, replace(i)) for i in group)
                classes.update((i.market.key, identity) for i in group)
        return markets, classes

    def refresh(self):
        row = phase3_runtime(self.store, self.config.get('CROSSEX_PHASE3_MODE'))
        invalid = row.get('source') == 'invalid'
        if invalid and not getattr(self, 'invalid', False):
            self.store.event('ALERT', dict(reason='invalid_phase3_runtime'))
            if self.engine.alert_sink:
                self.engine.alert_sink('invalid_phase3_runtime')
        recovered = getattr(self, 'invalid', False) != invalid
        self.invalid = invalid
        mode = row['mode']
        now = getattr(time, 'monotonic', time.time)()
        if not recovered and row['version'] == self.version and (not mode or now < self.next_catalog):
            return
        markets, classes = self._select() if mode else ({}, {})
        changed = markets != self.markets or classes != getattr(self, 'classes', {})
        if changed or not mode:
            self._retire()
        enabled = mode > 0 and os.environ.get('CROSSEX_KEEPALIVE_ENABLED', '1') != '0'
        for transport in self.transports:
            transport.keepalive = enabled
            if not enabled and hasattr(transport, 'close_idle'):
                transport.close_idle()
        if mode and self.ws is None:
            def compatible(buy, sell):
                return buy.market.exchange != sell.market.exchange and classes[buy.market.key] == classes[sell.market.key]
            self.ws = WsBooks(markets.values(), bus=CandidateBus(hub=self.hub, compatible=compatible))
            self.warmer = Prewarmer(self.engine.market, self.engine.accounts, markets.values(), budget=self.budget)
            self.ws.start()
            self.warmer.start()
            self.engine.ws_session = uuid.uuid4().hex
        self.engine.ws_books, self.engine.prewarmer = self.ws, self.warmer
        self.engine.ws_markets = self.markets = markets
        self.classes = classes
        self.engine.phase3_mode = mode
        self.engine.phase3_version = self.version = row['version']
        self.next_catalog = now + (30 if markets else 1)
        if mode >= 2:
            pair = self.engine.active_maker_pair()
            if pair and pair['maker_phase'] == 'RESTING':
                previous = pair.copy()
                self.engine._register_resting(pair)
                if previous != pair:
                    self.store.pair(pair)

    def urgent(self):
        if self.ws and self.ws.bus.take_maker_urgent():
            self.engine.step_maker(urgent=True)
            return True
        return False

    def dispatch(self):
        if self.ws:
            candidate = self.ws.bus.pop()
            if candidate:
                if self.engine.phase3_mode in (1, 3):
                    self.engine.ingest_ws(candidate)
                # 同一轮可能合并多个通知；下一轮继续取，给定时风控让权。
                return True
        return False

    def run(self, poller, live, stopped):
        engine, store = self.engine, self.store
        last_status=0
        pending_rows=deque()
        mono = getattr(time, 'monotonic', time.time)
        seq = next_tick = 0
        more = shadow_due = account_refresh_due = False
        while not stopped() and store.meta('state')!='HALTED':
            try:
                self.urgent()
                self.refresh()
                tick_due = mono() >= next_tick
                shadow_due |= tick_due
                if tick_due:
                    engine.tick()
                    self.urgent()
                    next_tick = mono() + .1
                maker_busy = tick_due and engine.step_maker() is True
                if (tick_due or account_refresh_due) and not maker_busy:
                    account_refresh_due = False
                    engine.reconcile_if_refresh_pending()
                now=time.time()
                watched=tick_due and not maker_busy and engine.step_watch()
                more = self.dispatch()
                if (not more or shadow_due) and not maker_busy and not watched and self.ws:
                    consume_triggers(engine,store,poller,pending_rows,budget_seconds=.001,seen_ids=self.seen_triggers)
                    shadow_due = False
                elif not maker_busy and not watched and not self.ws:
                    consume_triggers(engine,store,poller,pending_rows,seen_ids=self.seen_triggers)
                    shadow_due = False
                if now-last_status>=300:
                    metrics_fn = getattr(engine, 'account_refresh_metrics', None)
                    try:
                        account_refresh = metrics_fn() if callable(metrics_fn) else {}
                    except Exception:
                        account_refresh = {}
                    emit('status',live=live,state=store.meta('state','RUNNING'),risk=engine.risk,
                         phase3=self.metrics(),
                         account_refresh=account_refresh,
                         stop_reason=store.meta('stop_reason'),active_pairs=len(store.pairs(active=True)),
                         liabilities=store.meta('liabilities',[]),
                         equity_baseline=store.meta('account_equity_baseline'),
                         equity_current=store.meta('account_equity_current'))
                    last_status=now
            except Exception:
                engine.alert('cycle_failed_closed')
                more = False
                next_tick = mono() + .2
            if self.ws is None:
                time.sleep(.1)
            else:
                seq, wake_kinds = self.hub.wait_next(seq, 0 if more else max(0, next_tick-mono()))
                if 'account_refresh' in wake_kinds:
                    account_refresh_due = True

    def metrics(self):
        if not self.ws:
            return {}
        now = time.time()
        checker = getattr(self.ws, 'check_books', self.ws.read_books)
        valid = sum(checker([inst], now)[0] is not None for inst in self.markets.values())
        result = dict(mode=self.engine.phase3_mode, eligible=self.eligible_count, subscribed=len(self.markets),
                      valid_books=valid, candidates=dict(self.engine.ws_counts))
        for name, samples in self.engine.ws_latency.items():
            values = sorted(samples)
            if values:
                result[name] = dict(count=len(values), p50_ms=values[(len(values)-1)//2],
                                    p95_ms=values[(95*len(values)+99)//100-1])
        return result

    def _retire(self):
        resources = [r for r in (self.ws, self.warmer) if r is not None]
        for resource in resources:
            resource.request_stop()
        self.retired = [worker for worker in self.retired if worker.is_alive()]
        if resources:
            def join_workers():
                for resource in resources:
                    resource.stop()
            worker = threading.Thread(target=join_workers, name='exec-phase3-retire', daemon=True)
            worker.start()
            self.retired.append(worker)
        self.ws = self.warmer = None
        self.engine.ws_books = self.engine.prewarmer = None
        self.engine.ws_session = None
        self.engine.ws_markets = self.markets = {}
        self.engine._ws_recent = {}

    def stop(self):
        if getattr(self.engine, 'on_account_publish', None) is self._on_account_publish:
            self.engine.on_account_publish = None
        self._retire()
        for worker in self.retired:
            worker.join()
        self.retired.clear()


def main(argv=None):
    parser=argparse.ArgumentParser(description='CrossEx/Bitget execution; no keys in CLI or process environment')
    sub=parser.add_subparsers(dest='command',required=True)
    run=sub.add_parser('run')
    run.add_argument('--env-file',default=DEFAULT_ENV)
    for command in ('release-halt','rebaseline'):
        admin=sub.add_parser(command)
        admin.add_argument('--env-file',default=DEFAULT_ENV)
        admin.add_argument('--reason',default='manual_'+command.replace('-','_'))
        if command=='release-halt':
            admin.add_argument('--confirm',required=True,help='Exact current halt reason')
        else:
            admin.add_argument('--confirm',required=True,action='store_true')
    for command in ('external-register','external-unregister'):
        admin=sub.add_parser(command)
        admin.add_argument('--env-file',default=DEFAULT_ENV)
        admin.add_argument('--route',default='crossex',choices=('crossex',))
        for flag in ('exchange-type','business','symbol','quote','dex','expected-status'):
            admin.add_argument('--'+flag,required=True)
        admin.add_argument('--reason',default='manual_external_ownership')
    external_list=sub.add_parser('external-list')
    external_list.add_argument('--db',default=DEFAULT_VAR+'/crossex-exec.db')
    reporting=sub.add_parser('report')
    reporting.add_argument('--db',default=DEFAULT_VAR+'/crossex-exec.db')
    args=parser.parse_args(argv)
    if args.command=='external-list':
        from .management import Management
        print(json.dumps(Management(args.db).get('external-positions'),allow_nan=False,indent=2))
        return 0
    if args.command=='report':
        if not Path(args.db).is_file():
            parser.error('database_not_found')
        with Store(args.db) as store:
            print(json.dumps(report(store),allow_nan=False,indent=2))
        return 0
    # A local development machine cannot satisfy POSIX ownership/mode guarantees.
    config=load_env(args.env_file)
    if args.command in ('release-halt','rebaseline','external-register','external-unregister'):
        try:
            return run_maintenance(config,args)
        except ValueError as error:
            # All known refusal messages are local constants; never echo an
            # exchange response, file content, credential or arbitrary exception.
            from .equity import ADMIN_REFUSALS
            from .external import REFUSALS
            reason=str(error) if str(error) in ADMIN_REFUSALS|REFUSALS|{'external_conflict'} else 'maintenance_failed_closed'
            emit('maintenance_refused',action=args.command,reason=reason)
            return 1
    if config.get('CROSSEX_LIVE_ENABLED','0') not in ('0','1'):
        raise ValueError('invalid_live_switch')
    live=config.get('CROSSEX_LIVE_ENABLED','0')=='1'
    risk_confirmed=config.get('BITGET_RISK_RATE_CONFIRMED','0')=='1'
    if live and not risk_confirmed:
        raise ValueError('bitget_risk_convention_unconfirmed')
    path=Path(config.get('CROSSEX_DB',DEFAULT_VAR+'/crossex-exec.db'))
    path.parent.mkdir(parents=True,exist_ok=True)
    # flock held for full process lifetime prevents two services sharing a journal.
    import fcntl
    with open(str(path)+'.lock','a',encoding='utf-8') as process_lock:
        fcntl.flock(process_lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        with Store(path) as store, fatal_events(store):
            if hasattr(store, 'recover_watches'):
                store.recover_watches()
            store.assert_startable()
            cross=CrossEx(Transport('gate',Credentials(config.get('CROSSEX_API_KEY',''),config.get('CROSSEX_API_SECRET','')),live=live,keepalive=False),
                          config.get('CROSSEX_POSITION_MODE','DUAL'))
            bitget=Bitget(Transport('bitget',Credentials(config.get('BITGET_API_KEY',''),config.get('BITGET_API_SECRET',''),
                                                       config.get('BITGET_API_PASSPHRASE','')),live=live,keepalive=False),
                          config.get('BITGET_POSITION_MODE','hedge_mode'))
            market=MarketData(store)
            accounts=Accounts(cross,bitget,risk_confirmed=risk_confirmed)
            engine=Engine(store,market,accounts,live=live,stop_file=config.get('CROSSEX_STOP_FILE',DEFAULT_VAR+'/STOP'),
                          alert_sink=lambda reason:emit_engine_alert(store,reason),config=config)
            shutdown=False
            coordinator = Phase3Coordinator(engine, store, config, (cross.http, bitget.http))
            def stop(signum,frame):
                nonlocal shutdown
                shutdown=True
                engine.shutdown_requested = True
                engine.risk='STOP'
                coordinator.hub.notify('shutdown')
            signal.signal(signal.SIGTERM,stop)
            signal.signal(signal.SIGINT,stop)
            source=ShadowAPI(config.get('TAOLI_BASE_URL','http://127.0.0.1:8000'),
                             config.get('TAOLI_API_TOKEN',''),limit=200,status='open',poll_interval=0.25)
            api_service=None
            poller = ShadowPoller(source, coordinator.hub, is_seen=coordinator.seen_triggers.contains,
                                  interval_fn=lambda: 1.0 if engine.phase3_mode > 0 else 0.25)
            try:
                engine.startup(tuple(filter(None,config.get('CROSSEX_BASES','').split(','))))
                api_service=start_api(config,path,logger=emit,equity_admin=engine.rebaseline,external_admin=engine.external_admin,
                                      wake_hub=coordinator.hub)
                poller.thread.start()
                coordinator.run(poller, live, lambda: shutdown)
                if shutdown:
                    return finish_shutdown(engine)
                return 0
            finally:
                poller.stop()
                coordinator.stop()
                if api_service is not None:
                    api_service.close()
                engine.close()
                market.close()


def entrypoint(argv=None):
    try:
        return main(argv)
    except Exception as error:
        # No traceback with credentials, exchange text, headers or env content.
        emit('fatal',reason=FATAL_REASON,**exception_details(error))
        return 1


if __name__=='__main__':
    sys.exit(entrypoint())
