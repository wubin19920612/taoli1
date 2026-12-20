"""python -m tools.crossex_exec run --env-file /private/path (shadow by default)."""
import argparse
from collections import Counter, OrderedDict, deque
from concurrent.futures import ThreadPoolExecutor
import copy
from dataclasses import dataclass, replace
from contextlib import contextmanager, nullcontext
import hashlib
import http.client
import json
import math
import os
from pathlib import Path
import signal
import sys
import threading
import time
from time import perf_counter
import uuid
from .security import Credentials, REDACTOR, load_env
from ._parse import (
    fast_io_lane_budget_enabled,
    method_unhooked,
    prewarm_binance_gap_seconds,
    prewarm_per_venue_concurrency_enabled,
    record_fast_path,
    stage1_perf_fast_path_enabled,
    stage15_perf_fast_path_enabled,
    stage3_perf_fast_path_enabled,
    stage3c_perf_fast_path_enabled,
    ws_fifth_leg_enabled,
    ws_prune_hopeless_enabled,
)
from .storage import (
    Store,
    _ORIG_STORE_INST_COOLDOWNS,
    _ORIG_STORE_MARKET_TICKERS,
    _ORIG_STORE_META,
    _ORIG_STORE_META_READONLY,
    _ORIG_STORE_META_WITH_REVISION,
    _ORIG_STORE_READ_META_REVISION,
    _ORIG_STORE_REPLACE_PUBLIC_ROWS,
)
from .stops import StopLocks
from .transport import Transport
from .adapters import CrossEx, Bitget
from .accounts import Accounts
from .market import LIVE_FUNDING_TTL, MarketData
from .emergency_lease import BOUND, PINNED, READY, WARMING, LeaseTable
from .fast_io import FastIO, PYTHON_SPLIT_RATES
from .md_books import HybridWsRouter, MdBooks
from .md_link import MdLink
from .md_sentinel import SidecarSentinelProxy
from .md_shadow import ShadowSentinelTee
from .sentinel import Sentinel, SentinelPlan
from .baseline import (
    BATCH_URLS,
    INSTRUMENT_COOLDOWN_MISSING,
    active_instrument_cooldown_keys,
    normalize_stored_instrument_cooldowns,
    supported_base,
)
from .universe import Universe
from .engine import Engine, _p4b_enabled, _shutdown_pool, _supported_options, excluded_ref_prune_enabled
from .background import exception_details
from .limits import DEFAULT_VAR, DEFAULT_ENV
from .reporting import report
from .api import start_api
from .manual_open import ManualOpenService
from .quote_worker import ManualQuoteWorker, QuoteCache
from .settings import manual_quote_ttl_seconds
from .equity import EquityAdmin
from tools.fill_sim.core import dec
from tools.fill_sim.network import ShadowAPI
from .management import phase3_runtime
from .policy import Instrument
from .prewarm import Prewarmer, PublicBudget
from .quote_pricing import require_trading_fx, trading_fx_band
from .settings import md_sidecar_settings, read_w7_env_snapshot, volume_floor, wave7_settings
from .trigger_bus import CandidateBus, WakeHub
from .ws_books import ALL_URLS, LEASE_EXCHANGES, URLS, WsBooks
from . import maker
from .admission import open_excluded_exchanges
from .ws_residency import (
    MAX_SLOTS,
    ResidencyPlan,
    ResidencyPlanner,
    _PlanQuotes,
    _cooldown_active,
    _quote_volume,
    _leg_exchange_excluded,
    _leg_passes_tick_cap,
    _leg_passes_volume,
    _ws_dex_quota_pct,
    build_pair_baseline_keys,
    collect_baseline_keys,
)


FATAL_REASON = 'startup_or_runtime_failed_closed'
_UNSET = object()
_ORIG_STORE_BASELINE_STATES_FOR_PLANNER = Store.baseline_states_for_planner
_ORIG_PHASE3_RUNTIME = phase3_runtime
_ORIG_WAVE7_SETTINGS = wave7_settings
_ORIG_STORE_PLANNER_ROWS = Store._planner_rows
_ORIG_STORE_BASELINE_STATES = Store.baseline_states
_ORIG_ELIGIBILITY = Universe.eligibility_details
_ORIG_PLAN = ResidencyPlanner.plan
_MONOTONIC = time.monotonic


def _apply_optw_env_overrides(config):
    os.environ.update(
        (key, value)
        for key, value in config.items()
        if key.startswith(('CROSSEX_OPTW_', 'CROSSEX_OPTW2_', 'CROSSEX_OPTW3_', 'CROSSEX_BASELINE_'))
        or key in ('CROSSEX_MAX_OPEN_TICK_BPS', 'CROSSEX_OPEN_EXCLUDED_EXCHANGES',
                   'CROSSEX_WS_DEX_QUOTA_PCT', 'CROSSEX_EXCLUDED_REF_PRUNE',
                   'CROSSEX_STAGE1_PERF_FAST_PATH', 'CROSSEX_STAGE3_PERF_FAST_PATH',
                   'CROSSEX_STAGE3C_PERF_FAST_PATH', 'CROSSEX_BUS_SHADOW_DIAG',
                   'CROSSEX_SEND_LATENCY_TRIM', 'CROSSEX_W7_MAX_BOOK_AGE_MS',
                   'CROSSEX_IOC_ADAPTIVE_PAD', 'CROSSEX_IOC_SEND_SHRINK',
                   'CROSSEX_MAKER_PREWAL_RELEASE', 'CROSSEX_RECONCILE_BATCH',
                   'CROSSEX_BOOK_SKEW_DIAG', 'CROSSEX_IOC_PAD_SHARE',
                   'CROSSEX_IOC_PAD_MAX_LEG_BPS', 'CROSSEX_IOC_SHRINK_MAX_FRAC',
                   'CROSSEX_GATE_LAG_MAX_SKEW_MS',
                   'CROSSEX_FAST_TXN_META_READONLY', 'CROSSEX_FAST_INCOME_READONLY',
                   'CROSSEX_FAST_EXPOSURE_ROWS', 'CROSSEX_FAST_EXPOSURE_DELTA',
                   'CROSSEX_FAST_JOURNAL_FP', 'CROSSEX_FAST_OWNERSHIP_DELTA',
                   'CROSSEX_FAST_PAIR_READ_CTX', 'CROSSEX_FAST_IO_LANE_BUDGET',
                   'CROSSEX_FAST_CLEAN_TXN_PROBES', 'CROSSEX_FAST_ORDERS_AUX_DELTA',
                   'CROSSEX_FAST_EXPOSURE_OVERRIDE',
                   'CROSSEX_PREWARM_PER_VENUE_CONCURRENCY',
                   'CROSSEX_PREWARM_BINANCE_GAP_S',
                   'CROSSEX_BITGET_BATCH_OI',
                   'CROSSEX_WS_PRUNE_HOPELESS',
                   'CROSSEX_WS_FIFTH_LEG', 'CROSSEX_WS_5TH_CEX_MAX_EXTRA',
                   'CROSSEX_SHADOW_REPLAY_DIAG')
    )


def _apply_gil_switch_interval(raw):
    """Return the applied CPython switch interval in seconds."""
    if isinstance(raw, bool):
        return None
    try:
        ms = float(raw)
    except (ValueError, TypeError, OverflowError):
        return None
    if 0.5 <= ms <= 5.0:
        seconds = ms / 1000
        sys.setswitchinterval(seconds)
        return seconds
    return None


class _ColdPrefetch:
    """The coordinator owns both indexes. Workers warm the caches and notify."""
    def __init__(self, engine, hub):
        self.engine, self.hub = engine, hub
        self.pool = ThreadPoolExecutor(2, thread_name_prefix='cold-prefetch')
        self.jobs = {}
        self.rows = {}
        self.busy_since = {}
        self.started_at = {}
        self._job_claimed = set()
        self.counts = Counter()
        self.e2e_ms = deque(maxlen=256)
        raw_mode = getattr(engine, 'phase3_mode', 0)
        raw_gen = getattr(engine, 'cold_generation', 0)
        self.runtime = (raw_mode if type(raw_mode) is int else 0, False)
        self.generation = raw_gen if type(raw_gen) is int else 0

    def invalidate(self, deadline=None):
        self.generation += 1
        result = True
        if hasattr(self.engine, 'invalidate_cold_prefetch'):
            invalidate = self.engine.invalidate_cold_prefetch
            result = invalidate(**_supported_options(invalidate, deadline=deadline))
            eng_gen = getattr(self.engine, 'cold_generation', None)
            if type(eng_gen) is int:
                self.generation = eng_gen
        for _, future in self.jobs.values():
            future.cancel()
        self.jobs.clear()
        self.rows.clear()
        self.busy_since.clear()
        self.started_at.clear()
        self._job_claimed.clear()
        return result is not False

    def set_runtime(self, mode, stopping):
        if (mode, stopping) != self.runtime:
            self.invalidate()
            self.runtime = (mode, stopping)

    def defer(self, row, mono):
        return self.defer_action(row, mono) == 'defer'

    def defer_action(self, row, mono, *, nonblocking=False):
        identity = row.get('id') if isinstance(row, dict) else None
        if not isinstance(identity, str) or self.runtime != (3, False):
            return 'ingest'
        now = mono()
        previous = self.rows.get(identity)
        if previous is not None:
            if not nonblocking:
                return 'defer' if self.waiting(previous, now) else 'ingest'
            if previous[1].done():
                if previous[1] not in self._job_claimed:
                    self._job_claimed.add(previous[1])
                    if len(self._job_claimed) > 256:
                        self._job_claimed.intersection_update(j[1] for j in self.rows.values())
                    self.counts['ready'] += 1
                    return 'ingest'
                # Another waiter already consumed the single-use book from this job.
                # Re-prefetch for this row within its bounded 3s overall budget.
                self.rows.pop(identity, None)
                if now - self.started_at.get(identity, now) >= 3.:
                    self.counts['timeout_fallback'] += 1
                    return 'ingest'
            elif now >= previous[0]:
                previous[1].cancel()
                self.counts['timeout_fallback'] += 1
                return 'ingest'
            else:
                return 'defer'
        try:
            describe = self.engine.cold_shadow_prefetch_spec
            options = _supported_options(describe, include_books=True) if nonblocking else {}
            spec = describe(row, **options)
            deadline = now + .75
            if (spec is None or mono() >= deadline
                    or (identity not in self.started_at and max(len(self.rows), len(self.started_at)) >= 600)):
                self.busy_since.pop(identity, None)
                return 'ingest'
            key, instruments = spec
            self.jobs = {k: job for k, job in self.jobs.items() if not job[1].done()}
            job = self.jobs.get(key)
            if job is None:
                if len(self.jobs) >= 8:
                    if not nonblocking:
                        return 'ingest'
                    first_busy = self.busy_since.setdefault(identity, now)
                    self.started_at.setdefault(identity, first_busy)
                    if now - first_busy < 3.:
                        self.counts['busy_deferred'] += 1
                        return 'busy'
                    self.counts['busy_timeout'] += 1
                    del self.busy_since[identity]
                    return 'ingest'
                prefetch = self.engine.prefetch_cold_instruments
                options = dict(deadline=deadline, generation=self.generation, monotonic=mono)
                if nonblocking:
                    options = _supported_options(prefetch, **options, include_books=True)
                future = self.pool.submit(prefetch, instruments, **options)
                job = self.jobs[key] = (deadline, future)
                future.add_done_callback(lambda _: self.hub.notify('shadow'))
            if mono() >= job[0]:
                job[1].cancel()
                if nonblocking:
                    self.counts['timeout_fallback'] += 1
                return 'ingest'
            self.rows[identity] = job
            if nonblocking:
                self.busy_since.pop(identity, None)
                self.started_at.setdefault(identity, now)
                self.counts['deferred'] += 1
            return 'defer'
        except Exception:
            if nonblocking:
                self.counts['submit_failed'] += 1
                self.busy_since.pop(identity, None)
            return 'ingest'

    def record_done(self, identity, mono):
        self.rows.pop(identity, None)
        self.busy_since.pop(identity, None)
        started = self.started_at.pop(identity, None)
        if started is not None:
            self.e2e_ms.append((mono - started) * 1000)

    def metrics(self):
        if not self.counts and not self.e2e_ms:
            return None
        ms = sorted(self.e2e_ms)
        return dict(counts=dict(self.counts), e2e_ms=dict(count=len(ms),
                    p50=ms[(len(ms)-1)//2] if ms else 0, p95=ms[(95*len(ms)-1)//100] if ms else 0,
                    max=ms[-1] if ms else 0))

    @staticmethod
    def waiting(previous, now):
        deadline, future = previous
        if now >= deadline:
            future.cancel()
            return False
        return not future.done()

    def merge_deferred(self, pending, polled, merged, now):
        # The ordinary page cap may evict an unclaimed cold row. Retain rows
        # already in service, including newer payloads for the same identity.
        deferred = {r['id']: r for r in pending if isinstance(r, dict)
                    and (r.get('id') in self.rows or r.get('id') in self.started_at)}
        deferred.update((r['id'], r) for r in polled if isinstance(r, dict) and r.get('id') in deferred)
        ready, expired_busy, busy, waiting = [], [], {}, []
        for identity, row in deferred.items():
            if identity not in self.rows:
                first_busy = self.busy_since.get(identity)
                if first_busy is not None and now - first_busy >= 3.:
                    expired_busy.append(row)
                else:
                    busy[identity] = row
            else:
                deadline, future = self.rows[identity]
                if identity in self.started_at:
                    still_waiting = now < deadline and not future.done()
                else:
                    still_waiting = self.waiting(self.rows[identity], now)
                (waiting if still_waiting else ready).append(row)
        # Preserve the queue rotation after a busy slice. Expired busy rows go
        # ahead of new pages so a continuous flood cannot starve busy_timeout.
        ordinary = []
        for row in merged:
            identity = row.get('id') if isinstance(row, dict) else None
            if identity not in deferred or identity in busy:
                ordinary.append(row)
                busy.pop(identity, None)
        return ready + expired_busy + list(busy.values()) + ordinary + waiting

    def stop(self, deadline):
        self.runtime = (self.runtime[0], True)
        invalidated = self.invalidate(deadline=deadline)
        drained = _shutdown_pool(self.pool, deadline, cancel=True)
        return invalidated and drained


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
            elif args.command=='retire-unknown-order':
                raise ValueError('retire_requires_stopped_service')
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
                elif args.command=='retire-unknown-order':
                    from .unknown_order_admin import UnknownOrderAdmin
                    result=UnknownOrderAdmin(
                        store,Accounts(cross,bitget),scope=config.get('CROSSEX_RISK_SCOPE','program'),
                    ).retire(cid=args.cid,confirm=args.confirm,reason=args.reason,source='cli')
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


def consume_triggers(engine, store, source, pending_rows, *, monotonic=None, budget_seconds=1.0, seen_ids=None,
                     cold_prefetch=None, nonblocking_shadow=False):
    """单线程页内快扫：纯本地跳过在预算内连续推进，进入重度阶段立即让权回 tick。"""
    if not pending_rows and hasattr(source, 'has_pending') and not source.has_pending():
        return
    if not engine.can_open():
        return
    mono = monotonic or getattr(time, 'monotonic', time.time)
    polled = source.poll()
    can_open_ok = False
    if polled and seen_ids is not None:
        polled = [r for r in polled if not (isinstance(r, dict) and seen_ids.contains(r.get('id')))]
    if polled:
        polled_ids = {r.get('id') for r in polled if isinstance(r, dict) and r.get('id') is not None}
        tail = [r for r in pending_rows if not (isinstance(r, dict) and r.get('id') in polled_ids)]
        merged = list(polled) + tail[:max(0, 600 - len(polled))]
        merged.sort(key=_trigger_priority, reverse=True)
    else:
        merged = pending_rows
    if cold_prefetch is not None and (cold_prefetch.rows or cold_prefetch.started_at):
        merged = cold_prefetch.merge_deferred(pending_rows, polled or (), merged, mono())
    if merged is not pending_rows:
        pending_rows.clear()
        pending_rows.extend(merged)
    if not pending_rows:
        return
    batch_started = mono()
    checked = False

    def done(row_id):
        if cold_prefetch is not None:
            if nonblocking_shadow or row_id in cold_prefetch.started_at:
                cold_prefetch.record_done(row_id, mono())
            else:
                cold_prefetch.rows.pop(row_id, None)

    for _ in range(len(pending_rows)):
        if checked and mono() - batch_started >= budget_seconds:
            break
        row = pending_rows.popleft()
        checked = True
        row_id = row.get('id') if isinstance(row, dict) else None
        if seen_ids is not None and seen_ids.contains(row_id):
            done(row_id)
            continue
        if row_id is not None:
            try:
                exists, committed = _trigger_exists(store, row_id)
            except Exception:
                pending_rows.appendleft(row)
                raise
            if exists:
                done(row_id)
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
        options = {}
        if cold_prefetch is not None and engine.phase3_mode == 3:
            if nonblocking_shadow:
                action = cold_prefetch.defer_action(row, mono, nonblocking=True)
                if action == 'busy':
                    pending_rows.append(row)
                    break
                defer = action == 'defer'
                if not defer:
                    options = _supported_options(engine.ingest, nonblocking_shadow=True)
            else:
                defer = cold_prefetch.defer(row, mono)
            if defer:
                pending_rows.append(row)
                continue
        try:
            engine.ingest(row, **options)
        except Exception:
            try:
                claimed = row_id is not None and _trigger_exists(store, row_id)[0]
            except Exception:
                claimed = False
            if not claimed:
                pending_rows.appendleft(row)
            else:
                done(row_id)
            raise
        done(row_id)
        can_open_ok = False
        if bool(getattr(engine, 'last_ingest_yielded', True)) or mono() - batch_started >= budget_seconds:
            break


_ORIG_CONSUME_TRIGGERS = consume_triggers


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

    def has_pending(self):
        with self.lock:
            return bool(self.rows)

    def poll(self):
        with self.lock:
            rows, self.rows = self.rows, {}
        return list(rows.values())

    def stop(self):
        self.done.set()
        if self.thread.ident is not None:
            self.thread.join()


def next_floor_refresh_delay(remaining_seconds, refresh_p99_ms=0.0, loop_p99_ms=0.0) -> float:
    if remaining_seconds is None or not math.isfinite(remaining_seconds):
        return 10.0
    jitter = max(0.5, min(3.0, 2.0 * (max(0.0, refresh_p99_ms) + max(0.0, loop_p99_ms)) / 1000.0))
    if remaining_seconds > jitter:
        return max(0.25, min(10.0, remaining_seconds - jitter))
    if remaining_seconds > 0.25:
        return 0.25
    return max(0.25, remaining_seconds + 0.05)


def read_process_memory_mb():
    used = 0
    try:
        used = int(Path('/sys/fs/cgroup/memory.current').read_text(encoding='ascii'))
    except (OSError, ValueError):
        pass
    try:
        with open('/proc/self/status', encoding='ascii', errors='replace') as status:
            for line in status:
                if line.startswith('VmRSS:'):
                    used = max(used, int(line.split()[1]) * 1024)
                    break
    except (OSError, ValueError, IndexError):
        pass
    return max(0, used) / (1024 * 1024)


@dataclass(frozen=True, slots=True)
class _DirectoryPlan(SentinelPlan):
    mapping_at: float | None = None
    mapping_rev: tuple | None = None
    topology_gen: int = 0


def _w7_settings(config):
    w7 = wave7_settings(config)
    if w7['sentinel_mode'] == w7['adopt_mode'] == 'off' and not w7['emergency_slots']:
        w7['capacity_total'] = MAX_SLOTS
    return w7


class Phase3Coordinator:
    def __init__(self, engine, store, config, transports, *, mem_reader=read_process_memory_mb, env_file=None):
        self.engine, self.store, self.config = engine, store, config
        self.transports = transports
        self.hub = WakeHub()
        self._manual_warm = (0, ())
        def warm(instruments):
            self._manual_warm = (time.monotonic()+15, tuple(instruments))
            self.next_catalog = 0
            self.hub.notify('opening')
        engine.manual_prewarm = warm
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
        self._env_file = Path(env_file) if env_file is not None else None
        self._w7, self._w7_config_sig = self._read_w7_settings()
        self._w7_applied_sig = self._w7_config_sig
        self._publish_w7_runtime(self._w7)
        if hasattr(engine, 'set_w7_runtime_checker'):
            engine.set_w7_runtime_checker(self._check_w7_runtime_live)
        self._w7_plan_mapping_at = None
        self._w7_maintenance_pool = None
        self._w7_renewal = None
        self._w7_next_renew = 0.
        self.capacity_total = self._w7['capacity_total']
        self.regular_cap = self.capacity_total - self._w7['emergency_slots']
        self.planner = ResidencyPlanner(capacity=self.regular_cap)
        self.mem_reader = mem_reader
        self.mem_mb, self.mem_gate = 0., 'normal'
        self.sentinel = self.fast_io = self.lease_table = None
        self._md_cfg = md_sidecar_settings(config)
        self._md_link = None
        self._md_shadow = None
        if not self._md_cfg['valid']:
            self._safe_alert('md_sidecar_config_invalid', errors=list(self._md_cfg['errors']))
        self._w7_session = None
        self._w7_pool = self._w7_plan = None
        self._w7_plan_gen = 0
        self._w7_topology_gen = 0
        self._w7_plan_fee_ver = None
        self._w7_plan_param_sig = None
        self._w7_store_fee_fallback = ({}, {})
        self._w7_pending = {}
        self._w7_done_stamps = {}
        self._w7_pending_topo = {}
        self._w7_handoff_ms = deque(maxlen=64)
        self._w7_warm = deque(maxlen=1)
        self._w7_warming = None
        self._w7_next_warm = 0.
        self._w7_polling = None
        self._w7_capacity_changed = False
        self._last_plan = None
        self._pinned_overflow_alerted = False
        self._pinned_read_failed_alerted = False
        self._known_pinned_keys = frozenset()
        self._last_maker_pair = None
        self._last_maker_pair_ok = False
        self._last_target_markets = {}
        self._last_target_classes = {}
        self._last_allowed_edges = frozenset()
        self._last_priority_keys = frozenset()
        self._last_freeze_evictions = False
        self._next_pending_drain = 0
        self._synced_ws_topology_ver = -1
        self._resting_register_retry = False
        self._reconcile_count = 0
        self._retire_count = 0
        self._last_baseline_states = None
        self._last_bs_ro_epoch = None
        self._last_bs_needed_keys = None
        self._last_bs_published = None
        self._last_cooldowns = None
        self._last_instrument_cooldowns = None
        self._last_instrument_cooldown_active = _UNSET
        self._inst_cooldown_degraded = False
        self._last_plan_vals = None
        self._settings_read_failed = False
        self._projection_read_failed = False
        def option(name, default):
            return config.get(name, os.environ.get(name, default))

        self._projection = None
        self._projection_wall = None
        self._projection_cd_bounds = None
        self._refresh_fast_token = None
        self._mem_probe_cache = (0.0, 0.0)
        self._catalog_stamp = None
        try:
            self._burst_max = max(1, int(option('CROSSEX_OPTW_WS_BURST_MAX', '4')))
            self._burst_seconds = float(option('CROSSEX_OPTW_WS_BURST_MS', '4')) / 1000
            if not math.isfinite(self._burst_seconds):
                self._burst_seconds = 0
        except (TypeError, ValueError, OverflowError):
            self._burst_max, self._burst_seconds = 1, 0
        self._cold_prefetch = None
        if (callable(getattr(engine, 'cold_shadow_prefetch_spec', None))
                and callable(getattr(engine, 'prefetch_cold_instruments', None))):
            self._cold_prefetch = _ColdPrefetch(engine, self.hub)
        self._timings = {name: deque(maxlen=256) for name in
                         ('pre_dispatch_ms', 'refresh_ms', 'tick_ms', 'shadow_ms', 'dispatch_burst')}
        self._slow_loops = deque(maxlen=16)
        self._last_refresh_detail = [0.0, 0.0]  # select_ms, reconcile_ms

    def _w7_enabled(self):
        return (self._w7['sentinel_mode'] != 'off' or self._w7['adopt_mode'] != 'off'
                or self._w7['emergency_slots'] > 0)

    def _release_w7_unbound(self, reason):
        table = self.lease_table
        if table is None:
            return
        table.release_unbound(reason)
        # request(owner_pair_id=...) reserves an owner before bind(). Such
        # reservations are excluded from Lease.unbound even while warming.
        for lease in tuple(table._leases.values()):
            if lease.state in (WARMING, READY):
                table.release(lease.lease_id, reason)

    def _invalidate_w7(self, *, bump=True):
        if bump:
            self.engine.bump_w7_generation()
        for future in tuple(self._w7_pending):
            if future.cancel() or future.done():
                del self._w7_pending[future]
                self._w7_done_stamps.pop(future, None)
                pending_topo = getattr(self, '_w7_pending_topo', None)
                if pending_topo is not None:
                    pending_topo.pop(future, None)
        if self._w7_warming is not None:
            self._w7_warming.cancel()
        self._w7_warm.clear()
        if self.fast_io is not None:
            cancel_warm = getattr(self.fast_io, 'cancel_background_warm', None)
            if callable(cancel_warm):
                cancel_warm()
            self.fast_io.prune_oi(valid_keys=set() if self._w7['sentinel_mode'] == 'off' else None)
        if self.sentinel is not None:
            self.sentinel.configure_polling(paused=True, prewarm_enabled=False)
        if self._md_shadow is not None:
            self._md_shadow.configure_polling(paused=True, prewarm_enabled=False)
        self._w7_polling = None

    def _read_w7_settings(self):
        if self._env_file is None:
            env = {k: v for k, v in self.config.items() if k.startswith('CROSSEX_W7_')}
            digest = hashlib.sha256(json.dumps(env, sort_keys=True, default=str).encode()).hexdigest()
        else:
            env, digest = read_w7_env_snapshot(self._env_file)
        read = getattr(self.store, 'meta_with_revision', None)
        if callable(read):
            rev, runtime = read('w7_runtime')
            if rev is None and isinstance(self.store, Store):
                # SQLite triggers increment even on identical writes. Transactions and hooks bypass the cache.
                row = self.store.db.execute(
                    "SELECT rev FROM meta_revision WHERE key='w7_runtime'").fetchone()
                rev = (row[0] if row else 0, runtime is not None)
        else:
            rev = None
            runtime = self.store.meta('w7_runtime') if hasattr(self.store, 'meta') else None
        if rev is None:
            rev = json.dumps(runtime, sort_keys=True, default=str)
        if isinstance(runtime, dict):
            for name, value in runtime.items():
                key = name if name.startswith('CROSSEX_W7_') else 'CROSSEX_W7_' + name.upper()
                env[key] = str(value) if type(value) is int else value
        w7 = _w7_settings({} if digest in ('missing', 'error') else env)
        return w7, (digest, rev, tuple(sorted(w7.items())))

    def _publish_w7_runtime(self, w7):
        if hasattr(self.engine, 'set_w7_runtime'):
            self.engine.set_w7_runtime(sentinel_mode=w7['sentinel_mode'], adopt_mode=w7['adopt_mode'],
                                       runtime_sig=self._w7_config_sig)

    def _sample_w7_runtime(self):
        # Called inside the store CAS too. Defer WS and queue operations to the coordinator.
        with getattr(self.store, 'lock', nullcontext()):
            w7, sig = self._read_w7_settings()
            if sig != self._w7_config_sig:
                self.engine.bump_w7_generation()
                self._w7_config_sig = sig
                self._publish_w7_runtime(w7)
            return w7, sig, getattr(self.engine, '_w7_gate_gen', None)

    def _check_w7_runtime_live(self):
        w7, _, gen = self._sample_w7_runtime()
        return w7['sentinel_mode'], w7['adopt_mode'], gen

    def _sync_w7_settings(self):
        w7, sig, _ = self._sample_w7_runtime()
        old = self._w7
        if sig == self._w7_applied_sig:
            return
        if self.lease_table is not None:
            self.lease_table.release_unbound('w7_config_changed')
        self._invalidate_w7(bump=False)
        if self.sentinel is not None and old['trigger_rpm'] != w7['trigger_rpm']:
            self.sentinel.stop(timeout=0)
            self.sentinel = None
            if self._md_shadow is not None:
                self._md_shadow.close()
                self._md_shadow = None
        self._w7 = w7
        self._w7_applied_sig = sig
        self._w7_capacity_changed |= self.capacity_total != w7['capacity_total']
        self.capacity_total = w7['capacity_total']
        self.regular_cap = self.capacity_total - w7['emergency_slots']
        self.planner.capacity = self.regular_cap
        if self.lease_table is not None:
            self.lease_table.capacity_total = self.capacity_total
            self.lease_table.max_emergency_slots = w7['emergency_slots']
        self._w7_plan = None
        self._w7_plan_fee_ver = None
        self._w7_plan_param_sig = None
        self._w7_store_fee_fallback = ({}, {})
        self.next_catalog = 0

    def _apply_w7_mem_gate(self, w7):
        if stage3c_perf_fast_path_enabled() and self.mem_reader is read_process_memory_mb:
            now_m = getattr(time, 'monotonic', time.time)()
            cached_ts, cached_val = getattr(self, '_mem_probe_cache', (0.0, 0.0))
            if cached_ts > 0.0 and 0.0 <= now_m - cached_ts < 1.0:
                self.mem_mb = cached_val
            else:
                self.mem_mb = self.mem_reader()
                self._mem_probe_cache = (now_m, self.mem_mb)
        else:
            self.mem_mb = self.mem_reader()
        if self.mem_mb >= w7['mem_hard_mb']:
            self.mem_gate = 'hard'
        elif self.mem_mb >= w7['mem_soft_mb']:
            self.mem_gate = 'soft'
        elif self.mem_mb < w7['mem_soft_mb'] - 4:
            self.mem_gate = 'normal'
        if self.mem_gate == 'hard':
            self._release_w7_unbound('mem_hard')
        paused = (self.mem_gate == 'hard' or w7['sentinel_mode'] == 'off'
                  or self.ws is None or self._last_freeze_evictions or self._inst_cooldown_degraded)
        polling = (self.mem_gate, paused)
        # configure_polling wakes the producer. Repeating it every beat would
        # bypass the 1s/3s polling interval.
        if self.sentinel is not None and polling != self._w7_polling:
            interval = 3. if self.mem_gate == 'soft' else 1.
            prewarm_on = self.mem_gate == 'normal' and not paused
            self.sentinel.configure_polling(interval_s=interval, paused=paused, prewarm_enabled=prewarm_on)
            if self._md_shadow is not None:
                self._md_shadow.configure_polling(interval_s=interval, paused=paused, prewarm_enabled=prewarm_on)
            self._w7_polling = polling
        if paused or self.mem_gate != 'normal':
            self._w7_warm.clear()
            if self._w7_warming is not None:
                self._w7_warming.cancel()
            if self.fast_io is not None:
                cancel_warm = getattr(self.fast_io, 'cancel_background_warm', None)
                if callable(cancel_warm):
                    cancel_warm()

    def _ensure_w7_session(self):
        if self.ws is None:
            return
        session = getattr(self.engine, 'ws_session', None)
        if self.lease_table is None or self.lease_table.ws_books is not self.ws:
            self.lease_table = LeaseTable(self.ws, capacity_total=self.capacity_total,
                                          max_emergency_slots=self._w7['emergency_slots'],
                                          clock=getattr(self.engine, 'clock', time.time))
        if session != self._w7_session:
            if self._w7_session is not None and self._w7_enabled():
                self._invalidate_w7()
            recover = getattr(self.engine, 'recover_wave7_routes_on_startup', None)
            if callable(recover):
                recover()
            self._w7_session = session

    @staticmethod
    def _w7_plan_params(vals):
        v = vals if isinstance(vals, dict) else {}
        return (
            bool(isinstance(vals, dict) and vals.get('maker_enabled', 0) == 1),
            float(v.get('min_excess_bps', 15)),
            float(v.get('min_target_net_bps', 5)),
            float(v.get('convergence_fraction', .5)),
            float(v.get('fx_drift_buffer_bps', 2.5)),
        )

    def _w7_fee_tables(self, now, valid_keys=None, *, allow_store_fallback=False):
        """提取按交易所聚合的 Taker/Maker 单边费率（bps），不破坏单测 Mock 兼容性。"""
        taker_bps, maker_bps = {}, {}
        fee_ver = None

        def _accept_rate(raw, *, is_maker):
            if raw is None or isinstance(raw, bool):
                return None
            try:
                rate = dec(raw)
            except Exception:
                return None
            low = dec('-0.005') if is_maker else dec(0)
            if not low <= rate < dec('0.02'):
                return None
            eff = max(dec(0), rate) if is_maker else rate
            bps = float(eff * 10000)
            return bps if math.isfinite(bps) and bps >= 0.0 else None

        def _collect_snaps(snaps, target, *, is_maker):
            if not isinstance(snaps, dict):
                return
            for key, snap in snaps.items():
                if not isinstance(key, str):
                    continue
                if valid_keys is not None:
                    if key not in valid_keys:
                        continue
                    ex = key.split('|', 1)[0]
                else:
                    parts = key.split('|')
                    if len(parts) < 3 or parts[1] != 'future' or parts[0] not in LEASE_EXCHANGES:
                        continue
                    ex = parts[0]
                captured_at = getattr(snap, 'captured_at', None)
                if type(captured_at) not in (int, float) or not math.isfinite(captured_at) or not 0 <= now - captured_at <= 3600:
                    continue
                bps = _accept_rate(getattr(snap, 'rate', None), is_maker=is_maker)
                if bps is not None and (ex not in target or bps < target[ex]):
                    target[ex] = bps

        try:
            accounts = getattr(self.engine, 'accounts', None)
            if accounts is not None:
                bundle_fn = getattr(accounts, 'fee_snapshot_bundle', None)
                taker_snaps = maker_snaps = None
                if callable(bundle_fn):
                    res = bundle_fn()
                    if isinstance(res, tuple) and len(res) == 3:
                        t_s, m_s, fv = res
                        if isinstance(t_s, dict):
                            taker_snaps = t_s
                        if isinstance(m_s, dict):
                            maker_snaps = m_s
                        if type(fv) is int:
                            fee_ver = fv
                if taker_snaps is None:
                    raw_t = getattr(accounts, 'fee_snapshots', None)
                    if isinstance(raw_t, dict):
                        taker_snaps = raw_t
                if maker_snaps is None:
                    raw_m = getattr(accounts, 'maker_fee_snapshots', None)
                    if isinstance(raw_m, dict):
                        maker_snaps = raw_m
                if fee_ver is None:
                    raw_fv = getattr(accounts, 'fee_version', None)
                    if type(raw_fv) is int:
                        fee_ver = raw_fv
                _collect_snaps(taker_snaps, taker_bps, is_maker=False)
                _collect_snaps(maker_snaps, maker_bps, is_maker=True)
        except Exception:
            pass

        needed_ex = (
            {k.split('|', 1)[0] for k in valid_keys if isinstance(k, str)} & LEASE_EXCHANGES
            if valid_keys is not None else set(LEASE_EXCHANGES)
        )
        missing_t = needed_ex - set(taker_bps)
        missing_m = needed_ex - set(maker_bps)
        if allow_store_fallback:
            if missing_t or missing_m:
                try:
                    meta_fn = getattr(self.store, 'meta_readonly', getattr(self.store, 'meta', None))
                    meta = meta_fn('actual_fees') if callable(meta_fn) else None
                    if isinstance(meta, dict):
                        at = meta.get('at')
                        if type(at) in (int, float) and math.isfinite(at) and 0 <= now - at <= 3600:
                            times = meta.get('times') if isinstance(meta.get('times'), dict) else {}
                            fb_t, fb_m = {}, {}
                            for field_name, target, fb_target, missing, is_maker in (
                                ('rates', taker_bps, fb_t, missing_t, False),
                                ('maker_rates', maker_bps, fb_m, missing_m, True),
                            ):
                                if not missing:
                                    continue
                                rows = meta.get(field_name)
                                if not isinstance(rows, dict):
                                    continue
                                for key, raw_rate in rows.items():
                                    if not isinstance(key, str):
                                        continue
                                    if valid_keys is not None and key not in valid_keys:
                                        continue
                                    parts = key.split('|')
                                    if len(parts) < 3 or parts[1] != 'future':
                                        continue
                                    ex = parts[0]
                                    if ex not in missing:
                                        continue
                                    stamp = times.get(key, at)
                                    if type(stamp) not in (int, float) or not math.isfinite(stamp) or not 0 <= now - stamp <= 3600:
                                        continue
                                    bps = _accept_rate(raw_rate, is_maker=is_maker)
                                    if bps is not None:
                                        if ex not in target or bps < target[ex]:
                                            target[ex] = bps
                                            fb_target[ex] = (bps, stamp)
                                        elif bps == target[ex] and ex in fb_target and stamp > fb_target[ex][1]:
                                            fb_target[ex] = (bps, stamp)
                            self._w7_store_fee_fallback = (fb_t, fb_m)
                        else:
                            self._w7_store_fee_fallback = ({}, {})
                    else:
                        self._w7_store_fee_fallback = ({}, {})
                except Exception:
                    pass
            else:
                self._w7_store_fee_fallback = ({}, {})
        elif missing_t or missing_m:
            # 稳态零 SQL 路径：对内存快照尚未覆盖的交易所复用冷启 actual_fees 内存缓存（严守 3600s 新鲜度）。
            fb_t, fb_m = getattr(self, '_w7_store_fee_fallback', ({}, {}))
            for fb_src, target, missing in ((fb_t, taker_bps, missing_t), (fb_m, maker_bps, missing_m)):
                for ex in missing:
                    entry = fb_src.get(ex)
                    if entry is None:
                        continue
                    bps, stamp = entry
                    if type(stamp) in (int, float) and math.isfinite(stamp) and 0 <= now - stamp <= 3600:
                        target[ex] = bps
        return taker_bps, maker_bps, fee_ver

    def _sync_w7_plan_params(self, vals=None, *, publish=True):
        """零 SQL 轻量同步内存费率版本与 W7 粗筛配置参数，仅在实际生效值变更时发布且不推进拓扑代际。"""
        plan = self._w7_plan
        if plan is None or self._w7.get('sentinel_mode', 'off') == 'off' or self._inst_cooldown_degraded:
            return False
        if getattr(self, '_settings_read_failed', False) or getattr(self, '_projection_read_failed', False):
            vals = None
        accounts = getattr(self.engine, 'accounts', None)
        raw_fv = getattr(accounts, 'fee_version', None) if accounts is not None else None
        cur_fv = raw_fv if type(raw_fv) is int else None
        fee_ver_changed = cur_fv is not None and cur_fv != getattr(self, '_w7_plan_fee_ver', None)
        param_sig_changed = False
        new_sig = None
        if isinstance(vals, dict):
            try:
                new_sig = self._w7_plan_params(vals)
                param_sig_changed = new_sig != getattr(self, '_w7_plan_param_sig', None)
            except Exception:
                param_sig_changed = False
        if not fee_ver_changed and not param_sig_changed:
            return False
        updates = {}
        if fee_ver_changed:
            now = getattr(self.engine, 'clock', time.time)()
            taker_fees, maker_fees, fee_ver = self._w7_fee_tables(
                now, valid_keys=plan.instruments_by_key, allow_store_fallback=False,
            )
            self._w7_plan_fee_ver = fee_ver
            if (taker_fees != dict(plan.fee_bps_by_exchange)
                    or maker_fees != dict(plan.maker_fee_bps_by_exchange)):
                updates['fee_bps_by_exchange'] = taker_fees
                updates['maker_fee_bps_by_exchange'] = maker_fees
        if param_sig_changed and new_sig is not None:
            maker_on, min_ex, min_tnet, conv_frac, fx_buf = new_sig
            self._w7_plan_param_sig = new_sig
            if (plan.maker_enabled != maker_on
                    or plan.min_excess_bps != min_ex
                    or plan.min_target_net_bps != min_tnet
                    or plan.convergence_fraction != conv_frac
                    or plan.fx_drift_buffer_bps != fx_buf):
                updates.update(
                    maker_enabled=maker_on,
                    min_excess_bps=min_ex,
                    min_target_net_bps=min_tnet,
                    convergence_fraction=conv_frac,
                    fx_drift_buffer_bps=fx_buf,
                )
        if not updates:
            return False
        self._w7_plan = replace(plan, **updates)
        if publish:
            self._publish_w7_plan(bump_topology=False)
        return True

    def _md_uses_sidecar_sentinel(self):
        return self._md_cfg['mode'] in ('sentinel', 'full')

    def _md_uses_split_rates(self):
        mode = self._md_cfg['mode']
        return mode in ('sentinel', 'full') or (mode == 'shadow' and not self._md_cfg['sentinel_tee'])

    def _notify_prewarm_rate_limit(self, venue, retry_after_s, *, until_mono=None):
        """S9B/S8 429/418 联锁：仅在 S9B 或 S8 开关启用时生效，关开关 100% 保持 2d7d2f5 原节奏。"""
        if prewarm_binance_gap_seconds() is None and not prewarm_per_venue_concurrency_enabled():
            return
        if not isinstance(venue, str) or not venue:
            return
        warmer = getattr(self, 'warmer', None) or getattr(getattr(self, 'engine', None), 'prewarmer', None)
        budget = getattr(warmer, 'budget', None) if warmer is not None else None
        on_rl = getattr(budget, 'on_venue_rate_limit', None) if budget is not None else None
        if callable(on_rl):
            try:
                on_rl(venue, retry_after_s, until_mono=until_mono)
                return
            except Exception:
                pass
        if venue == 'binance':
            from .prewarm import notify_binance_rate_limit
            notify_binance_rate_limit(retry_after_s=retry_after_s)

    def _on_md_venue_rate_limit(self, msg):
        fio = self.fast_io
        s9b_or_s8 = (prewarm_binance_gap_seconds() is not None or prewarm_per_venue_concurrency_enabled())
        if (fio is None and not s9b_or_s8) or not isinstance(msg, dict):
            return
        venue = msg.get('venue')
        retry_s = msg.get('retry_after_s')
        until_ns = msg.get('until_mono_ns')
        until_mono = (until_ns * 1e-9) if type(until_ns) is int and until_ns > 0 else None
        if s9b_or_s8 and isinstance(venue, str):
            self._notify_prewarm_rate_limit(venue, retry_s, until_mono=until_mono)
        if fio is None:
            return
        apply_fn = getattr(fio, 'apply_external_rate_limit', None)
        if callable(apply_fn) and isinstance(venue, str):
            apply_fn(venue, retry_s, until_mono=until_mono)

    def _on_py_venue_rate_limit(self, venue, retry_after_s, http_status):
        if prewarm_binance_gap_seconds() is not None or prewarm_per_venue_concurrency_enabled():
            self._notify_prewarm_rate_limit(venue, retry_after_s)
        link = self._md_link
        if link is not None and link.connected:
            link.send_venue_rate_limit(venue, retry_after_s, http_status)

    def _ensure_md_link(self):
        mode = self._md_cfg['mode']
        if mode == 'off':
            return None
        if self._md_link is None:
            self._md_link = MdLink(
                self._md_cfg['socket_path'],
                mode=mode,
                on_venue_rate_limit=self._on_md_venue_rate_limit,
            )
            self._md_link.start()
        return self._md_link

    def _build_ws_books(self, instruments, ws_kwargs):
        mode = self._md_cfg['mode']
        ws_venues = self._md_cfg['ws_venues']
        ws_shadow = self._md_cfg['ws_shadow_venues']
        if mode == 'off' or (not ws_venues and not ws_shadow):
            return WsBooks(instruments, **ws_kwargs)
        link = self._ensure_md_link()
        if mode == 'full' and ws_venues == frozenset(ALL_URLS) and not ws_shadow:
            return MdBooks(instruments, link=link, **ws_kwargs)
        return HybridWsRouter(
            instruments,
            link=link,
            ws_venues=ws_venues,
            ws_shadow_venues=ws_shadow,
            **ws_kwargs,
        )

    def _publish_w7_plan(self, *, bump_topology=True):
        if self._w7_plan is None or self._w7['sentinel_mode'] == 'off':
            return
        covered = frozenset(self.markets)
        edges = frozenset((a, b) for a, b in self._last_allowed_edges if a in covered and b in covered)
        self._w7_plan_gen += 1
        if bump_topology:
            self._w7_topology_gen = getattr(self, '_w7_topology_gen', 0) + 1
        extra = ({'topology_gen': getattr(self, '_w7_topology_gen', 0)}
                 if isinstance(self._w7_plan, _DirectoryPlan) else {})
        self._w7_plan = replace(self._w7_plan, plan_gen=self._w7_plan_gen,
                                ws_covered_keys=covered, ws_covered_edges=edges, **extra)
        self._ensure_w7_io()
        if self.sentinel is None:
            md_mode = self._md_cfg['mode']
            if md_mode in ('sentinel', 'full'):
                link = self._ensure_md_link()
                self.sentinel = SidecarSentinelProxy(
                    link, trigger_rpm=self._w7['trigger_rpm'],
                    wall_clock=self.engine.clock, prewarm_fn=self._w7_warm.append,
                )
            elif md_mode == 'shadow':
                link = self._ensure_md_link()
                self._md_shadow = ShadowSentinelTee(
                    link, trigger_rpm=self._w7['trigger_rpm'],
                    tee_enabled=self._md_cfg['sentinel_tee'],
                )
                self.sentinel = Sentinel(
                    self.fast_io.tickers, trigger_rpm=self._w7['trigger_rpm'],
                    wall_clock=self.engine.clock, prewarm_fn=self._w7_warm.append,
                    round_observer=self._md_shadow,
                )
            else:
                self.sentinel = Sentinel(self.fast_io.tickers, trigger_rpm=self._w7['trigger_rpm'],
                                         wall_clock=self.engine.clock, prewarm_fn=self._w7_warm.append)
            self.sentinel.configure_polling(paused=True)
            if self._md_shadow is not None:
                self._md_shadow.configure_polling(paused=True)
            self._w7_polling = None
            self.sentinel.start()
        self.sentinel.publish_plan(self._w7_plan)
        if self._md_shadow is not None:
            self._md_shadow.publish_plan(self._w7_plan)

    def _tick_w7_leases(self, w7):
        table = self.lease_table
        if table is None:
            return
        table.tick(self.engine.clock())
        for lease in tuple(table._leases.values()):
            pid = lease.owner_pair_id
            if not pid:
                continue
            pair = self.store.get_pair(pid)
            if not pair or pair.get('state') in ('CLOSED', 'SKIPPED', 'FAILED', 'SHADOW'):
                table.release(lease.lease_id, 'pair_terminal')
                continue
            if (lease.state == READY and len(lease.ready_keys) == len(lease.keys)
                    and w7['adopt_mode'] in ('shadow', 'live')):
                res = self.engine.adopt_emergency_lease(pid, lease, mode=w7['adopt_mode'],
                                                        w7_gen=lease.w7_gen)
                if res['status'] == 'adopted':
                    bound = table.bind(lease.lease_id, pid, now=self.engine.clock(), mono=time.monotonic())
                    if not bound:
                        self.engine.revert_emergency_lease(pid, lease, prev=res.get('prev'))
                        table.release(lease.lease_id, 'lease_expired')
                        continue
                    self.engine.emergency_lease_bound(pid, lease, res['adopted'])
                elif res.get('reason') == 'lease_expired':
                    table.release(lease.lease_id, 'lease_expired')
                    continue
            if pair.get('state') == 'OPEN' and lease.state == BOUND:
                table.pin(lease.lease_id, pid)

    _W7_FAST_IO_WORKERS = 6
    _W7_FAST_IO_PENDING = 24
    _W7_PREPARE_HOT_BUDGET_S = .50
    _W7_PREPARE_COLD_BUDGET_S = 1.20

    def _new_w7_fast_io(self):
        has_fg = lambda: bool(self._w7_pending)
        if self._md_cfg['mode'] == 'off':
            return FastIO(self.engine.market,
                          max_workers=self._W7_FAST_IO_WORKERS,
                          max_pending=self._W7_FAST_IO_PENDING,
                          has_pending_fg=has_fg)
        self._ensure_md_link()
        return FastIO(
            self.engine.market,
            max_workers=self._W7_FAST_IO_WORKERS,
            max_pending=self._W7_FAST_IO_PENDING,
            enable_ticker_pool=not self._md_uses_sidecar_sentinel(),
            rate_overrides=PYTHON_SPLIT_RATES if self._md_uses_split_rates() else None,
            on_rate_limit=self._on_py_venue_rate_limit,
            has_pending_fg=has_fg,
        )

    def _ensure_w7_io(self):
        if self.fast_io is None:
            self.fast_io = self._new_w7_fast_io()
        if self._w7_pool is None:
            # Keep waits separate from FastIO's workers.
            self._w7_pool = ThreadPoolExecutor(max_workers=4, thread_name_prefix='exec-prepare')

    def _w7_needs_cold(self, inst, *, ttl=LIVE_FUNDING_TTL):
        try:
            now = self.engine.clock()
            if self.fast_io.fee_missing(inst, self.engine.accounts, now) or self.fast_io.cached_oi(inst) is None:
                return True
            row, = self.engine._w7_funding([inst], now)
            return not self.engine._w7_funding_fresh(row, now, ttl)
        except (ValueError, TypeError, KeyError, AttributeError):
            return True

    def _prepare_w7(self, hint, gen, *, reprepare=None, expected_topo_gen=None):
        plan = self._w7_plan
        if plan is None:
            return
        if reprepare is not None and expected_topo_gen is not None and isinstance(plan, _DirectoryPlan):
            if expected_topo_gen != plan.topology_gen:
                return
        elif hint.plan_gen != plan.plan_gen:
            return
        mapping = plan.instruments_by_key
        legs = (mapping[hint.buy_key], mapping[hint.sell_key])
        if reprepare is not None and legs != tuple(reprepare['instruments']):
            return
        venues = {i.market.exchange for i in legs}
        try:
            open_excluded_exchanges()
            excluded_ref_prune_enabled()
        except ValueError:
            return
        peers, ws_books = [], {}
        now = self.engine.clock()
        for key, inst in mapping.items():
            ex = inst.market.exchange
            if (inst.base != hint.base or ex in venues or inst.spec.quote != legs[0].spec.quote
                    or inst.mapping_id != legs[0].mapping_id):
                continue
            if self.engine.ws_markets.get(key) == inst:
                books, token = self.ws.read_books(
                    [inst], now, max_age=1., max_skew_ms=500.,
                    **_supported_options(self.ws.read_books, require_mono=True))
                if not books or not getattr(token, 'received_mono', None):
                    continue
                stamp = token.received_mono[0]
                if type(stamp) not in (int, float) or not math.isfinite(stamp) or stamp <= 0:
                    continue
                ws_books[ex] = (books[0], stamp, dict(inst=inst, session=self.engine.ws_session,
                                                     epoch=token.epochs[0], received_at=token.received_at[0],
                                                     received_mono=stamp))
            peers.append(inst)
        cold = tuple(i for i in legs if self._w7_needs_cold(i))
        budget_s = self._W7_PREPARE_COLD_BUDGET_S if cold else self._W7_PREPARE_HOT_BUDGET_S
        done_stamp = [None]
        prepare_kwargs = dict(
            ws_peer_books=ws_books,
            need_cold_insts=cold,
            accounts=self.engine.accounts,
            mapping_at=getattr(plan, 'mapping_at', self._w7_plan_mapping_at),
            mapping_rev=getattr(plan, 'mapping_rev', None),
            deadline_mono=time.monotonic() + budget_s,
        )

        def _run_prepare():
            # 在 Future 变为 done 前先写入完成时间戳，彻底消除主线程读 done_stamp 与回调竞态。
            bundle = self.fast_io.prepare(legs, peers, **prepare_kwargs)
            done_stamp[0] = time.monotonic()
            return bundle

        future = self._w7_pool.submit(_run_prepare)
        options = (dict(post_leverage=True, expected_stop_epoch=reprepare['stop_epoch'])
                   if reprepare is not None else {})
        self._w7_pending[future] = (hint, gen, options)
        self._w7_done_stamps[future] = done_stamp
        pending_topo_map = getattr(self, '_w7_pending_topo', None)
        if pending_topo_map is not None:
            pending_topo_map[future] = plan.topology_gen if isinstance(plan, _DirectoryPlan) else None
        future.add_done_callback(lambda _: self.hub.notify('sentinel'))

    def _warm_w7(self, allow_candidates):
        if fast_io_lane_budget_enabled() and self._w7_pending:
            record_fast_path('s7_fast_io_lane', 'warm_w7_yield')
            return
        now = time.monotonic()
        if (self.mem_gate != 'normal' or self._w7_pool is None or now < self._w7_next_warm
                or self._w7_warming is not None and not self._w7_warming.done()):
            return
        warm = []
        if allow_candidates and self._w7_warm and self._w7_plan is not None:
            mapping = self._w7_plan.instruments_by_key
            warm = [mapping[k] for k in self._w7_warm.pop()[:2] if k in mapping]
        if warm:
            self._w7_next_warm = now + 1.
            extra = dict(background=True)
            get_gen = getattr(self.fast_io, 'current_warm_gen', None)
            if callable(get_gen):
                gen = get_gen()
                if type(gen) is int:
                    extra['warm_gen'] = gen
            warm_opts = _supported_options(self.fast_io.refresh_cold, **extra)
            self._w7_warming = self._w7_pool.submit(
                self.fast_io.refresh_cold, warm, accounts=self.engine.accounts, **warm_opts)

    def _renew_w7_funding(self):
        now = time.monotonic()
        if now < self._w7_next_renew or self._w7_renewal is not None and not self._w7_renewal.done():
            return
        self._w7_next_renew = now + 1.
        active = {}
        if self.lease_table is not None:
            for lease in self.lease_table._leases.values():
                if lease.state in (BOUND, PINNED):
                    active.update((i.market.key, i) for i in lease.insts)
        if hasattr(self.store, 'pairs'):
            for pair in self.store.pairs(active=True):
                if pair.get('w7_source') == 'sentinel' or 'lease_generation' in pair:
                    for raw in pair['instruments']:
                        inst = Instrument.load(raw)
                        active[inst.market.key] = inst
        due = []
        for inst in active.values():
            try:
                row, = self.engine._w7_funding([inst])
                if self.engine._w7_funding_fresh(row, self.engine.clock(), 45):
                    continue
            except (ValueError, TypeError, KeyError, AttributeError):
                pass
            due.append(inst)
        if due:
            if self.fast_io is None:
                self.fast_io = self._new_w7_fast_io()
            if self._w7_maintenance_pool is None:
                self._w7_maintenance_pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix='exec-renew')
            self._w7_renewal = self._w7_maintenance_pool.submit(
                self.fast_io.refresh_funding_only, due, force_refresh=True)

    def _w7_ws_topology_synced(self):
        if self.ws is None:
            return False
        topo_fn = getattr(self.ws, 'topology_version', None)
        if not callable(topo_fn):
            return False
        try:
            return topo_fn() == self._synced_ws_topology_ver
        except Exception:
            return False

    def _drain_ready_w7_pending(self, *, should_yield=None):
        """在重型 refresh/tick 之前优先消费已完成的 FastBundle，降低盘口交接老化。"""
        if not self._w7_pending or not any(f.done() for f in self._w7_pending):
            return False
        if (self._last_freeze_evictions or self._inst_cooldown_degraded
                or self._has_active_maker() or not self._w7_ws_topology_synced()):
            return False
        if should_yield is not None and should_yield():
            return False
        self._step_wave7(maker_busy=False, drain_only=True, should_yield=should_yield)
        return True

    def _step_wave7(self, *, maker_busy=False, drain_only=False, should_yield=None):
        self._sync_w7_settings()
        if not drain_only:
            self._renew_w7_funding()
        w7 = self._w7
        # Running futures cannot be cancelled. Count them against the limit
        # until they finish, including across an off -> live transition.
        if w7['sentinel_mode'] == 'off':
            if self.fast_io is not None:
                self.fast_io.prune_oi(valid_keys=set())
            pending_topo_map = getattr(self, '_w7_pending_topo', None)
            for future in tuple(self._w7_pending):
                if future.done():
                    del self._w7_pending[future]
                    self._w7_done_stamps.pop(future, None)
                    if pending_topo_map is not None:
                        pending_topo_map.pop(future, None)
        if not self._w7_enabled() and not (self.lease_table and self.lease_table._leases):
            return
        self._ensure_w7_session()
        if self.ws is None:
            return
        self._apply_w7_mem_gate(w7)
        if not drain_only:
            self._tick_w7_leases(w7)
        if self.sentinel is None or w7['sentinel_mode'] == 'off':
            return
        gate = self.engine.publish_open_gate()
        self.sentinel.publish_open_gate(gate)
        if self._md_shadow is not None:
            self._md_shadow.publish_open_gate(gate)
        if maker_busy or self._last_freeze_evictions or self._inst_cooldown_degraded:
            return
        pending_topo_map = getattr(self, '_w7_pending_topo', None)
        for future, (hint, gen, *options) in tuple(self._w7_pending.items()):
            if not future.done():
                continue
            if should_yield is not None and should_yield():
                break
            pending_topo = pending_topo_map.get(future) if pending_topo_map is not None else None
            if self._w7_plan is None:
                plan_mismatch = False
            elif isinstance(self._w7_plan, _DirectoryPlan) and pending_topo is not None:
                plan_mismatch = pending_topo != self._w7_plan.topology_gen
            else:
                plan_mismatch = hint.plan_gen != self._w7_plan.plan_gen
            if future.cancelled() or gen != gate.gen or self.mem_gate == 'hard' or plan_mismatch:
                del self._w7_pending[future]
                self._w7_done_stamps.pop(future, None)
                if pending_topo_map is not None:
                    pending_topo_map.pop(future, None)
                continue
            if drain_only and (self._w7_plan is None or not self._w7_ws_topology_synced()):
                # 目录计划尚未刷新或 WS 拓扑已变化时，保留 pending 待本轮 refresh() 同步后再核验。
                break
            if not gate.allowed:
                if drain_only:
                    # 临时门禁关闭（如账户刷新/对账在途）时保留已完成包，交由本轮常规 _step_wave7 复核。
                    continue
                del self._w7_pending[future]
                self._w7_done_stamps.pop(future, None)
                if pending_topo_map is not None:
                    pending_topo_map.pop(future, None)
                continue
            del self._w7_pending[future]
            done_stamp = self._w7_done_stamps.pop(future, None)
            if pending_topo_map is not None:
                pending_topo_map.pop(future, None)
            if future.exception() is not None:
                self.sentinel.record_reject(hint.buy_key, hint.sell_key, time.monotonic())
                continue
            if done_stamp is not None and done_stamp[0] is not None:
                self._w7_handoff_ms.append(max(0.0, (time.monotonic() - done_stamp[0]) * 1000.0))
            res = self.engine.ingest_sentinel(hint, future.result(), w7_mode=w7['sentinel_mode'],
                                              w7_gen=gen, fast_io=self.fast_io, **(options[0] if options else {}))
            if res['status'] == 'needs_reprepare':
                self._prepare_w7(hint, gen, reprepare=res, expected_topo_gen=pending_topo)
                continue
            if res['status'] == 'rejected':
                self.sentinel.record_reject(hint.buy_key, hint.sell_key, time.monotonic())
                continue
            if (res['status'] == 'opened' and res.get('pair_id') and w7['emergency_slots'] > 0
                    and self.mem_gate == 'normal' and self.lease_table is not None):
                pair = self.store.get_pair(res['pair_id'])
                if pair and pair.get('state') and pair['state'] not in ('CLOSED', 'SKIPPED', 'FAILED', 'SHADOW'):
                    self.lease_table.request(res['instruments'], owner_pair_id=res['pair_id'], w7_gen=gen)
        if drain_only:
            return
        self._sync_w7_plan_params()
        if self.mem_gate != 'hard' and gate.allowed and self._w7_plan is not None:
            for _ in range(2 - len(self._w7_pending)):
                hint = self.sentinel.pop_ready(time.monotonic(), current_inflight=len(self._w7_pending))
                if hint is None:
                    break
                self._prepare_w7(hint, gate.gen)
        self._warm_w7(gate.allowed)

    def close(self, timeout=1.):
        if (self.sentinel is None and self.fast_io is None and self._md_link is None
                and self._w7_pool is None and self._w7_maintenance_pool is None):
            return True
        deadline = _MONOTONIC() + max(0., timeout)
        self._invalidate_w7()
        # 两阶段关闭：先并行发出 sentinel/外层池/fast_io 关闭信号，再按统一 deadline 等待退出。
        if self.sentinel is not None:
            self.sentinel.stop(timeout=0)
        if self._w7_pool is not None:
            self._w7_pool.shutdown(wait=False, cancel_futures=True)
        if self._w7_maintenance_pool is not None:
            self._w7_maintenance_pool.shutdown(wait=False, cancel_futures=True)
        if self.fast_io is not None:
            begin_close = getattr(self.fast_io, 'begin_close', None)
            if callable(begin_close):
                begin_close()
        sentinel_stopped = self.sentinel is None or self.sentinel.stop(timeout=max(0., deadline - _MONOTONIC()))
        if sentinel_stopped:
            self.sentinel = None
            if self._md_shadow is not None:
                self._md_shadow.close()
                self._md_shadow = None
        md_stopped = True
        if self._md_link is not None:
            md_stopped = self._md_link.stop(release=True, timeout=max(0., deadline - _MONOTONIC()))
            if md_stopped:
                self._md_link = None
        fast_stopped = True
        if self.fast_io is not None:
            close_opts = _supported_options(self.fast_io.close, timeout=max(0., deadline - _MONOTONIC()))
            res = self.fast_io.close(**close_opts)
            fast_stopped = res is not False
            if fast_stopped:
                self.fast_io = None
        w7_pool_stopped = True
        if self._w7_pool is not None:
            w7_pool_stopped = _shutdown_pool(self._w7_pool, deadline, cancel=True)
            if w7_pool_stopped:
                self._w7_pool = None
        maint_pool_stopped = True
        if self._w7_maintenance_pool is not None:
            maint_pool_stopped = _shutdown_pool(self._w7_maintenance_pool, deadline, cancel=True)
            if maint_pool_stopped:
                self._w7_maintenance_pool = None
        self._w7_pending.clear()
        self._w7_done_stamps.clear()
        return sentinel_stopped and md_stopped and fast_stopped and w7_pool_stopped and maint_pool_stopped

    def _has_active_maker(self):
        active_maker_fn = getattr(self.engine, 'active_maker_pair', None)
        if not callable(active_maker_fn):
            return False
        try:
            return active_maker_fn() is not None
        except Exception:
            self._projection_read_failed = True
            return True

    def _read_instrument_cooldowns(self, wall_now, *, allow_replay=True, max_attempts=1):
        """独立读取单合约开仓冷却表（默认走仅含活跃项的 O(活跃数) 缓存快照）；表损坏/不可核实拒单或读失败一律 fail-closed。"""
        if isinstance(self.store, Store):
            try:
                if method_unhooked(self.store, 'instrument_cooldowns', _ORIG_STORE_INST_COOLDOWNS):
                    active_map, active = self.store.active_instrument_cooldowns_snapshot(
                        wall_now, allow_replay=allow_replay, max_attempts=max_attempts,
                    )
                    if active_map is False or active is None:
                        self._inst_cooldown_degraded = True
                        return False, None, True
                    self._last_instrument_cooldowns = active_map
                    self._inst_cooldown_degraded = False
                    return active_map, active, False
                normalized = self.store.instrument_cooldowns()
            except Exception:
                self._inst_cooldown_degraded = True
                return False, None, True
        elif hasattr(self.store, 'meta'):
            try:
                raw = self.store.meta('instrument_cooldowns', INSTRUMENT_COOLDOWN_MISSING)
            except Exception:
                self._inst_cooldown_degraded = True
                return False, None, True
            normalized = normalize_stored_instrument_cooldowns(raw)
        else:
            return {}, frozenset(), False
        if normalized is False:
            self._inst_cooldown_degraded = True
            return False, None, True
        active = active_instrument_cooldown_keys(normalized, wall_now)
        if active is None:
            self._inst_cooldown_degraded = True
            return False, None, True
        self._last_instrument_cooldowns = dict(normalized)
        self._inst_cooldown_degraded = False
        return normalized, active, False

    def _safe_alert(self, reason, **details):
        """隔离告警存储/回调异常，绝不因告警失败中断安全腿维护。"""
        ok = True
        try:
            self.store.event('ALERT', dict(reason=reason, **details))
        except Exception:
            ok = False
        sink = getattr(self.engine, 'alert_sink', None)
        if sink:
            try:
                sink(reason)
            except Exception:
                ok = False
        return ok

    def _effective_lighter_routing(self, pinned=None, *, complete=True):
        """合并目录最新 Lighter 路由与持久化活跃固定腿路由；冲突即停用并告警，写盘失败标记脏态持续重试。"""
        current = (self.engine.market.lighter_routing()
                   if hasattr(self.engine.market, 'lighter_routing') else {})
        if not isinstance(current, dict):
            current = {}
        cache = getattr(self, '_pinned_lighter_routing', None)
        if cache is None:
            meta = getattr(self.store, 'cached_meta', getattr(self.store, 'meta', None))
            raw_saved = meta('pinned_lighter_routing', {}) if callable(meta) else {}
            cache = self._pinned_lighter_routing = (
                {k: v for k, v in raw_saved.items() if isinstance(k, str) and type(v) is int and v >= 0}
                if isinstance(raw_saved, dict) else {}
            )
            self._pinned_lighter_routing_dirty = False
        if not current and not cache and not getattr(self, '_pinned_lighter_routing_dirty', False):
            return {}
        if pinned is None:
            pinned_map, complete = self._pinned_instruments()
            if not complete:
                self._projection_read_failed = True
        else:
            pinned_map = pinned
        pinned_lighter_raws = {
            inst.market.raw_symbol for inst in pinned_map.values()
            if inst.market.exchange == 'lighter'
        }
        before = dict(cache)
        # 活跃固定腿只要目录出现过已验证 market_id 即持久化保留；仅在固定腿清单完整时清理已解除 pin 的旧路由。
        for raw in pinned_lighter_raws:
            if raw in current:
                cache[raw] = current[raw]
        if complete:
            for raw in list(cache):
                if raw not in pinned_lighter_raws:
                    del cache[raw]
        # 反查最新目录是否已将旧 market_id 分配给其他符号：若冲突则停用旧固定腿路由并告警，杜绝双符号共 ID。
        id_to_current_sym = {mid: sym for sym, mid in current.items()}
        merged = dict(current)
        for raw, mid in list(cache.items()):
            if raw in current:
                continue
            owner = id_to_current_sym.get(mid)
            if owner is not None and owner != raw:
                del cache[raw]
                self._safe_alert('lighter_pinned_routing_conflict', symbol=raw, market_id=mid, conflict_symbol=owner)
                continue
            merged[raw] = mid
        if cache != before:
            self._pinned_lighter_routing_dirty = True
        if getattr(self, '_pinned_lighter_routing_dirty', False) and hasattr(self.store, 'set_meta'):
            try:
                self.store.set_meta('pinned_lighter_routing', dict(cache))
                self._pinned_lighter_routing_dirty = False
            except Exception:
                self._safe_alert('lighter_pinned_routing_persist_failed')
        return merged

    def _pinned_instruments(self):
        """收集所有安全固定腿（活跃持仓、resting maker、在途/未知订单）。任一来源读取不完整返回 complete=False。"""
        pinned = {}
        complete = True
        catalog = self.engine.market.mapping

        def add_inst(raw_inst):
            nonlocal complete
            if not raw_inst:
                complete = False
                return
            try:
                inst = raw_inst if hasattr(raw_inst, 'market') else Instrument.load(raw_inst)
                key = inst.market.key
                cat_inst = catalog.get(key)
                chosen = cat_inst if cat_inst is not None else inst
                if chosen.market.exchange in ALL_URLS and chosen.market.market_type == 'future':
                    pinned[key] = replace(chosen)
            except Exception:
                complete = False

        until, warm = self._manual_warm
        if time.monotonic() < until:
            for inst in warm:
                add_inst(inst)
        try:
            for pair in self.store.pairs(active=True):
                raw_insts = pair.get('instruments') if isinstance(pair, dict) else None
                if not isinstance(raw_insts, (list, tuple)) or len(raw_insts) != 2:
                    complete = False
                if isinstance(raw_insts, (list, tuple)):
                    for raw_inst in raw_insts:
                        add_inst(raw_inst)
        except Exception:
            complete = False

        try:
            maker_pair = self.engine.active_maker_pair()
            self._last_maker_pair_ok = True
        except Exception:
            maker_pair = None
            self._last_maker_pair_ok = False
            complete = False
        self._last_maker_pair = maker_pair
        if maker_pair is not None:
            raw_insts = maker_pair.get('instruments') if isinstance(maker_pair, dict) else None
            if not isinstance(raw_insts, (list, tuple)) or len(raw_insts) != 2:
                complete = False
            if isinstance(raw_insts, (list, tuple)):
                for raw_inst in raw_insts:
                    add_inst(raw_inst)

        try:
            for order in self.store.iter_orders(exclude_states=('SHADOW', 'UNSENT', 'TERMINAL', 'REJECTED')):
                if not isinstance(order, dict):
                    complete = False
                    continue
                add_inst(order.get('instrument'))
        except Exception:
            complete = False

        return pinned, complete

    @staticmethod
    def _edges_from_classes(markets, classes):
        edges = set()
        items = list(markets.items())
        for idx, (ka, ia) in enumerate(items):
            ca = classes.get(ka)
            if ca is None:
                continue
            for kb, ib in items[idx + 1:]:
                if ia.market.exchange != ib.market.exchange and ca == classes.get(kb):
                    edges.add((ka, kb))
                    edges.add((kb, ka))
        return frozenset(edges)

    def _read_plan_settings(self):
        settings = getattr(self.engine, 'settings', None)
        if settings is None or not hasattr(settings, 'read'):
            self._settings_read_failed = False
            return None
        try:
            config = settings.read()
            vals = config.get('values')
            version = config.get('version')
            if self.ws is not None and version != getattr(self, '_floor_config_version', None):
                self._refresh_floors()
            self._floor_config_version = version
            if config.get('fallback') is True:
                self._projection_read_failed = True
            if isinstance(vals, dict):
                self._last_plan_vals = dict(vals)
                self._settings_read_failed = False
                return vals
        except Exception:
            pass
        self._settings_read_failed = True
        return dict(self._last_plan_vals) if isinstance(self._last_plan_vals, dict) else None

    @staticmethod
    def _plan_flags(vals):
        if not isinstance(vals, dict):
            return (False, False, False, False, None, None, None, None)
        return (
            vals.get('hl_data_enabled', 0) == 1,
            vals.get('lighter_data_enabled', 0) == 1,
            vals.get('usdc_live_enabled', 0) == 1,
            vals.get('lighter_live_enabled', 0) == 1,
            vals.get('min_quote_volume_usd'),
            vals.get('aster_min_quote_volume_usd'),
            vals.get('max_baseline_bps'),
            vals.get('max_baseline_mad_bps'),
        )

    def _current_fx_rates(self, now):
        snap = None
        cache = getattr(self.engine, 'account_cache', None)
        if cache is not None and getattr(cache, 'value', None) is not None:
            snap = cache.value
        elif getattr(self.engine, 'snapshot', None) is not None:
            snap = self.engine.snapshot
        ext_fx = snap.get('external_fx') if isinstance(snap, dict) else None
        raw_usdc = ext_fx.get('USDC') if isinstance(ext_fx, dict) else None
        if not raw_usdc:
            return {}
        try:
            band = (trading_fx_band('USDC', raw_usdc, now)
                    if isinstance(raw_usdc, list)
                    else require_trading_fx(raw_usdc, now, coin='USDC'))
            mid = (float(band['bid_min']) + float(band['ask_max'])) * 0.5
            return {'USDC': mid} if mid > 0 else {}
        except Exception:
            return {}

    def _refresh_floors(self, *, slide_budget_seconds=None, should_yield=None):
        if self.ws is not None and isinstance(Engine, type) and isinstance(self.engine, Engine):
            more = bool(self.engine.sync_bus_floors(
                slide_budget_seconds=slide_budget_seconds, should_yield=should_yield))
            if more:
                self._next_floor_refresh = 0.0
                self._floor_empty_backoff_idx = 0
            else:
                bus = getattr(self.ws, 'bus', None)
                now = self.engine.clock()
                rem = bus.next_floor_wait(now) if hasattr(bus, 'next_floor_wait') else None
                if stage3_perf_fast_path_enabled():
                    sync_meta = getattr(self.engine, '_last_floor_sync_meta', None)
                    if isinstance(sync_meta, tuple) and len(sync_meta) == 3:
                        committed, has_edges, disabled = sync_meta
                    else:
                        committed, has_edges, disabled = True, False, False
                    if (not committed) or (has_edges and not disabled and rem is None):
                        backoff = (0.25, 0.5, 1.0, 2.0)
                        idx = getattr(self, '_floor_empty_backoff_idx', 0)
                        wait_s = backoff[min(idx, len(backoff) - 1)]
                        self._floor_empty_backoff_idx = min(idx + 1, len(backoff) - 1)
                        self._next_floor_refresh = time.monotonic() + wait_s
                        return False
                    self._floor_empty_backoff_idx = 0
                def p99(name):
                    samples = sorted(getattr(self, '_timings', {}).get(name, ()))
                    return samples[(99 * len(samples) - 1) // 100] if samples else 0.0

                wait_s = next_floor_refresh_delay(rem, p99('refresh_ms'), p99('tick_ms'))
                self._next_floor_refresh = time.monotonic() + wait_s
            return more
        return False

    def _build_catalog_ref_venues(self, catalog, eligible_groups):
        """S11 权威参考场所视图：聚合完整 catalog + baseline_quotes 的 BATCH_URLS 场所（listed_equity 按 compatible_markets 过滤）；异常或目录不全一律返回 None（fail-closed 不剪枝）。"""
        engine = self.engine
        cat_errors = getattr(getattr(engine, 'market', None), 'catalog_errors', None)
        if isinstance(cat_errors, dict) and any(ex in BATCH_URLS for ex in cat_errors):
            return None
        cat_cex_by_base = {}
        if isinstance(catalog, dict):
            for inst in catalog.values():
                ex = inst.market.exchange
                if ex not in BATCH_URLS:
                    continue
                b1 = getattr(inst, 'base', None)
                if b1:
                    cat_cex_by_base.setdefault(b1, set()).add(ex)
                b2 = getattr(getattr(inst, 'spec', None), 'base', None)
                if b2 and b2 != b1:
                    cat_cex_by_base.setdefault(b2, set()).add(ex)
        bl_venues_by_base = {}
        bl = getattr(engine, 'baseline', None)
        if bl is not None:
            bl_store = getattr(bl, 'store', None)
            try:
                if bl_store is not None and hasattr(bl_store, 'lock') and hasattr(bl_store, 'db'):
                    with bl_store.lock:
                        rows = bl_store.db.execute(
                            'SELECT DISTINCT base, exchange FROM baseline_quotes'
                        ).fetchall()
                    for b_base, b_ex in rows:
                        if b_ex in BATCH_URLS:
                            bl_venues_by_base.setdefault(b_base, set()).add(b_ex)
                elif callable(getattr(bl, 'latest', None)):
                    seen_bases = {group[0].base for _, group in eligible_groups if group}
                    for b_base in seen_bases:
                        snap = bl.latest(b_base)
                        mids = snap.get('mids') if isinstance(snap, dict) else None
                        if isinstance(mids, dict):
                            for b_ex in mids:
                                if b_ex in BATCH_URLS:
                                    bl_venues_by_base.setdefault(b_base, set()).add(b_ex)
            except Exception:
                return None
        universe = getattr(engine, 'universe', None)
        ref_map = {}
        for identity, group in eligible_groups:
            if not group:
                continue
            is_listed_eq = False
            if universe is not None and callable(getattr(universe, 'eligibility', None)):
                try:
                    is_listed_eq = (universe.eligibility(group[0])[0] == 'listed_equity')
                except Exception:
                    return None
            if is_listed_eq:
                try:
                    compat = universe.compatible_markets(group)
                    ref_map[identity] = frozenset(
                        i.market.exchange for i in compat if i.market.exchange in BATCH_URLS
                    )
                except Exception:
                    return None
            else:
                base = group[0].base
                venues = set(cat_cex_by_base.get(base, ()))
                venues.update(bl_venues_by_base.get(base, ()))
                for i in group:
                    if i.market.exchange in BATCH_URLS:
                        venues.add(i.market.exchange)
                ref_map[identity] = frozenset(venues)
        return ref_map

    def _select(self):
        engine = self.engine
        self._w7_plan = None
        if getattr(self, '_w7', {}).get('sentinel_mode', 'off') != 'off':
            with self.store.lock:
                catalog = engine.market.mapping
                self._w7_plan_mapping_at = self.store.meta_at('mapping')
                if (stage1_perf_fast_path_enabled() and isinstance(self.store, Store)
                        and method_unhooked(self.store, 'meta_with_revision', _ORIG_STORE_META_WITH_REVISION)
                        and method_unhooked(self.store, '_read_meta_revision', _ORIG_STORE_READ_META_REVISION)
                        and method_unhooked(self.store, 'meta', _ORIG_STORE_META)):
                    mapping_rev = self.store.meta_revision_only('mapping')
                else:
                    mapping_rev = self.store.meta_with_revision('mapping')[0]
        else:
            catalog = engine.market.mapping
        fast = _p4b_enabled() and isinstance(self.store, Store)
        readonly = (fast and method_unhooked(self.store, 'meta', _ORIG_STORE_META)
                    and method_unhooked(self.store, 'meta_readonly', _ORIG_STORE_META_READONLY))
        meta = self.store.meta_readonly if readonly else self.store.meta
        raw_mappings = meta('symbol_mappings', {}) or {}
        decisions = meta('universe_decisions', {}) or {}
        if readonly and not method_unhooked(engine.universe, 'eligibility_details', _ORIG_ELIGIBILITY):
            decisions = copy.deepcopy(decisions)
        bases_key = tuple(engine.bases or ())
        vals = getattr(self, '_round_plan_vals', None)
        if vals is None:
            vals = self._read_plan_settings()
        hl_data = isinstance(vals, dict) and vals.get('hl_data_enabled', 0) == 1
        lighter_data = isinstance(vals, dict) and vals.get('lighter_data_enabled', 0) == 1
        dex_flags = (hl_data, lighter_data)
        allowed_exchanges = set(URLS)
        if hl_data:
            allowed_exchanges.add('hyperliquid')
        if lighter_data:
            allowed_exchanges.add('lighter')
        universe_sig = (engine.universe, getattr(engine.universe, 'eligibility_details', None))
        cached = self._select_cache
        # MarketData.publish_mapping replaces the dict under lock. Other providers
        # (including mutable test catalogs) retain the structural comparison.
        stamp = None
        if (type(engine.market) is MarketData and type(catalog) is dict
                and type(self.store) is Store):
            try:
                with self.store.lock:
                    if not self.store.db.in_transaction:
                        rev = self.store.db.execute("SELECT rev FROM meta_revision WHERE key='mapping'").fetchone()
                        stamp = rev[0] if rev else None
            except Exception:
                pass
        previous = self._catalog_stamp
        if (stamp is not None and cached is not None and previous is not None
                and previous[0] is catalog and previous[1:] == (len(catalog), stamp)):
            catalog_sig = cached[0]
        else:
            catalog_sig = tuple(
                (k, inst.market, inst.spec, inst.symbol, inst.tick, inst.category, type(inst.category),
                 inst.canonical_base, inst.quantity_multiplier, inst.mapping_id, inst.rule_type,
                 inst.default_leverage, inst.sz_decimals, inst.price_grid_kind)
                for k, inst in catalog.items()
            )
        if (cached is not None and (cached[0] is catalog_sig or cached[0] == catalog_sig) and cached[1] == raw_mappings
                and cached[2] == decisions and cached[3] == bases_key and cached[4] == universe_sig
                and cached[5] == dex_flags):
            eligible_groups, eligible_keys, self.eligible_count = cached[6], cached[7], cached[8]
            inst_key_map = cached[9] if len(cached) > 9 else None
            pair_bkeys_map = cached[10] if len(cached) > 10 else None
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
                if inst.market.exchange not in allowed_exchanges or inst.market.market_type != 'future':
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
                quote_group = ('USD_STABLE' if (hl_data or lighter_data) and inst.spec.quote in ('USDT', 'USDC')
                               else inst.spec.quote)
                group = inst.base, quote_group, kind['category'], kind['underlying_market'], inst.mapping_id
                groups.setdefault(group, []).append(inst)
            eligible_groups = tuple((identity, tuple(replace(i) for i in group))
                                    for identity, group in groups.items() if len(group) >= 2)
            if stage15_perf_fast_path_enabled():
                inst_key_map = {id(i): i.market.key for _, group in eligible_groups for i in group}
                eligible_keys = tuple(inst_key_map[id(i)] for _, group in eligible_groups for i in group)
                pair_bkeys_map = build_pair_baseline_keys(eligible_groups)
            else:
                inst_key_map = None
                eligible_keys = tuple(i.market.key for _, group in eligible_groups for i in group)
                pair_bkeys_map = None
            self.eligible_count = len(eligible_keys)
            self._select_cache = (catalog_sig, copy.deepcopy(raw_mappings), copy.deepcopy(decisions),
                                  bases_key, universe_sig, dex_flags, eligible_groups, eligible_keys,
                                  self.eligible_count, inst_key_map, pair_bkeys_map)
        self._catalog_stamp = (catalog, len(catalog), stamp) if stamp is not None else None
        s3c_fast = stage3c_perf_fast_path_enabled()
        quotes_preparsed = None
        if (s3c_fast and isinstance(self.store, Store)
                and method_unhooked(self.store, 'market_tickers', _ORIG_STORE_MARKET_TICKERS)
                and method_unhooked(self.store, '_planner_rows', _ORIG_STORE_PLANNER_ROWS)
                and method_unhooked(self.store, 'replace_public_rows', _ORIG_STORE_REPLACE_PUBLIC_ROWS)):
            _, quotes, quotes_preparsed = self.store.market_tickers_ro(eligible_keys)
        else:
            lookup = getattr(self.store, 'market_tickers', None)
            quotes = lookup(eligible_keys) if lookup is not None else (self.store.meta('market_tickers', {}) or {})
        pinned, complete = self._pinned_instruments()
        if getattr(self, 'lease_table', None) is not None:
            for key in self.lease_table._active_keys():
                pinned.pop(key, None)
        now = getattr(self.engine, 'clock', time.time)()
        cfg_err_code = None
        excluded_ex = frozenset()
        max_tick_bps = None
        try:
            excluded_ex = open_excluded_exchanges()
            excluded_ref_prune_enabled()
            raw_tick_cap = maker.max_open_tick_bps()
            max_tick_bps = raw_tick_cap if raw_tick_cap > 0 else None
        except ValueError as cfg_err:
            cfg_err_code = str(cfg_err)

        if not complete or cfg_err_code is not None:
            if not complete and not self._pinned_read_failed_alerted and self._safe_alert('ws_pinned_read_failed'):
                self._pinned_read_failed_alerted = True
            if cfg_err_code is not None:
                last_cfg = getattr(self, '_last_ws_cfg_alert', None)
                if last_cfg is None or last_cfg[0] != cfg_err_code or not 0 <= now - last_cfg[1] < 60:
                    self._last_ws_cfg_alert = (cfg_err_code, now)
                    self._safe_alert('wave68_config_invalid', config_error=cfg_err_code)
            # 安全腿采集不完整或配置非法时统一冻结驱逐，保留既有订阅与全部已知/新确认 pinned；
            # 显式下发 allowed_edges=frozenset()（绝不设 _last_plan=None），防止 refresh() 经 _edges_from_classes() 放出开仓边！
            frozen_markets = dict(self.markets)
            if self.ws is not None and hasattr(self.ws, 'snapshot_markets'):
                frozen_markets.update(self.ws.snapshot_markets())
            frozen_classes = dict(getattr(self, 'classes', {}))
            for k, inst in pinned.items():
                frozen_markets[k] = inst
            all_pinned_keys = self._known_pinned_keys | frozenset(pinned)
            self._known_pinned_keys = all_pinned_keys
            self._last_freeze_evictions = True
            self._last_plan = ResidencyPlan(
                markets=frozen_markets,
                classes=frozen_classes,
                allowed_edges=frozenset(),
                pinned_keys=all_pinned_keys,
                pinned_overflow=len(all_pinned_keys) > self.planner.capacity,
                buckets={'pinned': len(all_pinned_keys), 'dex': 0, 'cex': 0, 'explore': 0},
            )
            return frozen_markets, frozen_classes
        self._pinned_read_failed_alerted = False
        self._last_freeze_evictions = False
        dex_quota_pct, dex_quota_ok = _ws_dex_quota_pct()
        if not dex_quota_ok:
            last_q = getattr(self, '_last_ws_quota_alert', None)
            if last_q is None or not 0 <= now - last_q < 60:
                self._last_ws_quota_alert = now
                self._safe_alert('wave68_config_invalid', config_error='invalid_ws_dex_quota_pct')
        else:
            self._last_ws_quota_alert = None
        self._last_ws_cfg_alert = None
        volume_floors = None
        baseline_limits = (50.0, 50.0)
        dex_live_exchanges = None
        if isinstance(vals, dict):
            try:
                raw_ast = volume_floor('aster', vals)
                raw_def = volume_floor('binance', vals)
                if isinstance(raw_ast, bool) or isinstance(raw_def, bool):
                    raise ValueError('volume_floor_invalid')
                volume_floors = {
                    'aster': float(raw_ast),
                    'default': float(raw_def),
                }
            except Exception:
                volume_floors = {'default': float('inf')}
            raw_mb, raw_mm = vals.get('max_baseline_bps', 50), vals.get('max_baseline_mad_bps', 50)
            try:
                mb = float(raw_mb) if not isinstance(raw_mb, bool) else float('nan')
                mm = float(raw_mm) if not isinstance(raw_mm, bool) else float('nan')
                import math
                baseline_limits = (
                    mb if math.isfinite(mb) and mb >= 0 else float('nan'),
                    mm if math.isfinite(mm) and mm >= 0 else float('nan'),
                )
            except Exception:
                baseline_limits = (float('nan'), float('nan'))
            live_dex = {'aster'}
            if vals.get('usdc_live_enabled', 0) == 1:
                live_dex.add('hyperliquid')
                if vals.get('lighter_live_enabled', 0) == 1:
                    live_dex.add('lighter')
            if excluded_ex:
                live_dex -= excluded_ex
            dex_live_exchanges = frozenset(live_dex)
        elif self._settings_read_failed:
            # 配置存在但读取持续失败且无历史快照时，成交额与基线上限一律 fail-closed 拦截开仓候选边。
            volume_floors = {'default': float('inf')}
            baseline_limits = (float('nan'), float('nan'))

        # 优先收集安全腿(pinned)与原驻留组及成交额合格组的基线键；冷启动 quotes={} 截断未查组时，
        # 全程启用 unknown_baseline_ineligible=True（仅已查证无行的键标 None 进 warming，未查键一律 fail-closed），
        # 且按键增量合并缓存（绝不因窄/空批次擦除已有有效裁决）。
        stage15_fast = stage15_perf_fast_path_enabled() and _p4b_enabled()
        plan_quotes = (_PlanQuotes(quotes, volume_floors, preparsed=quotes_preparsed)
                       if stage15_fast else None)
        filter_quotes = plan_quotes if plan_quotes is not None else quotes
        baseline_states = None
        unknown_baseline_ineligible = False
        bs_lookup = getattr(self.store, 'baseline_states', None)
        native_planner_bs = False
        if fast and method_unhooked(self.store, 'baseline_states', _ORIG_STORE_BASELINE_STATES):
            planner_bs = getattr(self.store, 'baseline_states_for_planner', None)
            if planner_bs is not None:
                bs_lookup = planner_bs
                native_planner_bs = (
                    type(self.store) is Store
                    and method_unhooked(self.store, 'baseline_states_for_planner', _ORIG_STORE_BASELINE_STATES_FOR_PLANNER)
                    and method_unhooked(self.store, '_planner_rows', _ORIG_STORE_PLANNER_ROWS)
                )
        if bs_lookup is not None:
            unknown_baseline_ineligible = True
            pinned_set = frozenset(pinned)
            res_groups = getattr(self.planner, '_resident_groups', {})
            priority_groups = []
            normal_groups = []
            ik_get = inst_key_map.get if inst_key_map is not None else None
            tick_cap_sel = None
            tick_cache_sel = None
            if s3c_fast and stage15_fast and max_tick_bps is not None:
                from ._parse import coerce_nonneg_float as _sel_nonneg_f
                tick_cap_sel = _sel_nonneg_f(max_tick_bps)
                tick_cache_sel = {}
            for ident, group in eligible_groups:
                prev_res = res_groups.get(ident)
                prev_keys = set(prev_res['keys']) if prev_res is not None else set()
                if ik_get is not None and stage15_fast:
                    kept_list = []
                    has_pinned = False
                    for inst in group:
                        ik = ik_get(id(inst))
                        if ik is None:
                            ik = inst.market.key
                        if ik in pinned_set:
                            kept_list.append(inst)
                            has_pinned = True
                        elif (not _leg_exchange_excluded(inst, excluded_ex)
                                and _leg_passes_volume(inst, filter_quotes, volume_floors, is_resident=(ik in prev_keys), inst_key=ik)
                                and _leg_passes_tick_cap(
                                    inst, filter_quotes, max_tick_bps, is_resident=(ik in prev_keys),
                                    inst_key=ik, cap_parsed=tick_cap_sel, tick_cache=tick_cache_sel)):
                            kept_list.append(inst)
                    if len(kept_list) < 2:
                        continue
                    kept = tuple(kept_list)
                    if prev_res is not None or has_pinned:
                        priority_groups.append((ident, kept))
                    else:
                        normal_groups.append((ident, kept))
                else:
                    kept = tuple(
                        inst for inst in group
                        if (inst.market.key in pinned_set
                            or (not _leg_exchange_excluded(inst, excluded_ex)
                                and _leg_passes_volume(inst, quotes, volume_floors, is_resident=(inst.market.key in prev_keys))
                                and _leg_passes_tick_cap(inst, quotes, max_tick_bps, is_resident=(inst.market.key in prev_keys))))
                    )
                    if len(kept) < 2:
                        continue
                    if prev_res is not None or any(inst.market.key in pinned_set for inst in kept):
                        priority_groups.append((ident, kept))
                    else:
                        normal_groups.append((ident, kept))
            if not quotes:
                rem = max(0, 120 - len(priority_groups))
                vol_groups = priority_groups + normal_groups[:rem]
            else:
                vol_groups = priority_groups + normal_groups
            if stage15_fast and pair_bkeys_map is not None:
                needed_keys = collect_baseline_keys(vol_groups, pair_bkeys_map=pair_bkeys_map)
                priority_keys = collect_baseline_keys(priority_groups, pair_bkeys_map=pair_bkeys_map) if priority_groups else ()
            else:
                needed_keys = collect_baseline_keys(vol_groups)
                priority_keys = collect_baseline_keys(priority_groups) if priority_groups else ()
            if stage15_fast and s3c_fast and native_planner_bs and hasattr(self.store, 'baseline_states_for_planner_ro'):
                od = (self._last_baseline_states
                      if isinstance(self._last_baseline_states, OrderedDict)
                      else OrderedDict(self._last_baseline_states) if isinstance(self._last_baseline_states, dict)
                      else OrderedDict())
                try:
                    if needed_keys:
                        prev_needed = getattr(self, '_last_bs_needed_keys', None)
                        prev_pub = getattr(self, '_last_bs_published', None)
                        prev_ep = getattr(self, '_last_bs_ro_epoch', None)
                        same_keys = (
                            prev_needed == needed_keys
                            and prev_pub is not None
                            and len(od) == len(prev_pub)
                            and len(od) <= max(12000, len(needed_keys))
                        )
                        ro_ep, ro_cache = self.store.baseline_states_for_planner(
                            None, _ro_epoch=(prev_ep if same_keys else None),
                        )
                        if ro_ep is not None and ro_cache is None and same_keys:
                            published_bs = prev_pub
                            self.engine._cold_baseline_states = published_bs
                            baseline_states = published_bs
                        elif ro_ep is not None and ro_cache is not None:
                            lru_cap = max(12000, len(needed_keys))
                            if len(od) + len(needed_keys) <= lru_cap:
                                for k in needed_keys:
                                    v = ro_cache.get(k)
                                    if v is None:
                                        od[k] = None
                                    elif isinstance(v.get('ready'), bool) and isinstance(v.get('blocked'), bool):
                                        od[k] = v
                                    else:
                                        od[k] = {'ready': False, 'blocked': True, 'baseline_bps': None, 'mad_bps': None}
                            else:
                                od_move = od.move_to_end
                                for k in needed_keys:
                                    v = ro_cache.get(k)
                                    if v is None:
                                        od[k] = None
                                    elif isinstance(v.get('ready'), bool) and isinstance(v.get('blocked'), bool):
                                        od[k] = v
                                    else:
                                        od[k] = {'ready': False, 'blocked': True, 'baseline_bps': None, 'mad_bps': None}
                                    od_move(k)
                                for k in priority_keys:
                                    if k in od:
                                        od_move(k)
                                while len(od) > lru_cap:
                                    od.popitem(last=False)
                            self._last_baseline_states = od
                            published_bs = dict(od)
                            self._last_bs_ro_epoch = ro_ep
                            self._last_bs_needed_keys = needed_keys
                            self._last_bs_published = published_bs
                            self.engine._cold_baseline_states = published_bs
                            baseline_states = published_bs
                        else:
                            fetched = bs_lookup(needed_keys)
                            if not isinstance(fetched, dict):
                                raise ValueError('baseline_states_invalid')
                            updates = []
                            for k in needed_keys:
                                if k not in fetched:
                                    updates.append((k, None))
                                else:
                                    v = fetched[k]
                                    if isinstance(v, dict) and isinstance(v.get('ready'), bool) and isinstance(v.get('blocked'), bool):
                                        updates.append((k, v))
                                    else:
                                        updates.append((k, {'ready': False, 'blocked': True, 'baseline_bps': None, 'mad_bps': None}))
                            od_move = od.move_to_end
                            for k, val in updates:
                                od[k] = val
                                od_move(k)
                            for k in priority_keys:
                                if k in od:
                                    od_move(k)
                            lru_cap = max(12000, len(needed_keys))
                            while len(od) > lru_cap:
                                od.popitem(last=False)
                            self._last_baseline_states = od
                            published_bs = dict(od)
                            self._last_bs_ro_epoch = None
                            self._last_bs_needed_keys = None
                            self._last_bs_published = None
                            self.engine._cold_baseline_states = published_bs
                            baseline_states = published_bs
                    else:
                        baseline_states = dict(od)
                except Exception:
                    baseline_states = dict(od)
            elif stage15_fast:
                # self._last_baseline_states 仅由协调器主线程私有维护；
                # 校验 fetched 成功后才原地更新，末尾以普通 dict 浅拷贝原子发布给并发读者 engine._cold_baseline_states。
                od = (self._last_baseline_states
                      if isinstance(self._last_baseline_states, OrderedDict)
                      else OrderedDict(self._last_baseline_states) if isinstance(self._last_baseline_states, dict)
                      else OrderedDict())
                try:
                    if needed_keys:
                        fetched = bs_lookup(needed_keys)
                        if not isinstance(fetched, dict):
                            raise ValueError('baseline_states_invalid')
                        # 先在局部列表校验组装全部本轮更新，防止异常中途半污染跨轮私有 OrderedDict。
                        updates = []
                        for k in needed_keys:
                            if k not in fetched:
                                updates.append((k, None))
                            else:
                                v = fetched[k]
                                if (isinstance(v, dict)
                                        and isinstance(v.get('ready'), bool)
                                        and isinstance(v.get('blocked'), bool)):
                                    updates.append((k, v if native_planner_bs else {
                                        'ready': v['ready'],
                                        'blocked': v['blocked'],
                                        'baseline_bps': v.get('baseline_bps'),
                                        'mad_bps': v.get('mad_bps'),
                                    }))
                                else:
                                    updates.append((k, {'ready': False, 'blocked': True, 'baseline_bps': None, 'mad_bps': None}))
                        od_move = od.move_to_end
                        for k, val in updates:
                            od[k] = val
                            od_move(k)
                        for k in priority_keys:
                            if k in od:
                                od_move(k)
                        lru_cap = max(12000, len(needed_keys))
                        while len(od) > lru_cap:
                            od.popitem(last=False)
                        self._last_baseline_states = od
                        published_bs = dict(od)
                        self.engine._cold_baseline_states = published_bs
                        baseline_states = published_bs
                    else:
                        baseline_states = dict(od)
                except Exception:
                    baseline_states = dict(od)
            else:
                merged_bs = OrderedDict(self._last_baseline_states) if isinstance(self._last_baseline_states, dict) else OrderedDict()
                try:
                    if needed_keys:
                        fetched = bs_lookup(needed_keys)
                        if not isinstance(fetched, dict):
                            raise ValueError('baseline_states_invalid')
                        for k in needed_keys:
                            if k not in fetched:
                                merged_bs[k] = None
                            else:
                                v = fetched[k]
                                if (isinstance(v, dict)
                                        and isinstance(v.get('ready'), bool)
                                        and isinstance(v.get('blocked'), bool)):
                                    merged_bs[k] = {
                                        'ready': v['ready'],
                                        'blocked': v['blocked'],
                                        'baseline_bps': v.get('baseline_bps'),
                                        'mad_bps': v.get('mad_bps'),
                                    }
                                else:
                                    # 库中返回已存在但缺失布尔 ready/blocked 或形状损坏的记录一律 fail-closed 封禁。
                                    merged_bs[k] = {'ready': False, 'blocked': True, 'baseline_bps': None, 'mad_bps': None}
                            merged_bs.move_to_end(k)
                        # 将本轮 pinned/原驻留组键移至 LRU 最尾，且缓存容量至少覆盖本轮全量 needed_keys，绝不淘汰刚查到的键。
                        for k in priority_keys:
                            if k in merged_bs:
                                merged_bs.move_to_end(k)
                        lru_cap = max(12000, len(needed_keys))
                        while len(merged_bs) > lru_cap:
                            merged_bs.popitem(last=False)
                        self._last_baseline_states = merged_bs
                        self.engine._cold_baseline_states = merged_bs
                    baseline_states = merged_bs
                except Exception:
                    baseline_states = merged_bs

        cooldowns = self._last_cooldowns
        cooldown_read_failed = False
        if hasattr(self.store, 'meta'):
            try:
                raw_cooldowns = meta('pair_cooldowns', {})
                if readonly and not method_unhooked(self.planner, 'plan', _ORIG_PLAN):
                    raw_cooldowns = copy.deepcopy(raw_cooldowns)
                if isinstance(raw_cooldowns, dict):
                    cooldowns = raw_cooldowns
                    self._last_cooldowns = dict(raw_cooldowns)
                else:
                    cooldown_read_failed = True
            except Exception:
                cooldown_read_failed = True
        if cooldown_read_failed and cooldowns is None:
            # 首次读取冷却表即失败且无历史快照时，一律 fail-closed 拦截新开候选边，绝不误放行冷却对。
            baseline_limits = (float('nan'), float('nan'))
            cooldowns = {}
        elif cooldowns is None:
            cooldowns = {}
        allow_cd_replay = getattr(self, '_round_allow_cd_replay', True)
        inst_cooldowns, active_inst_cd, _ = self._read_instrument_cooldowns(
            now, allow_replay=allow_cd_replay, max_attempts=1,
        )
        fx_rates = self._current_fx_rates(now) if (hl_data or lighter_data) else {}
        plan_extra = _supported_options(
            self.planner.plan,
            excluded_exchanges=excluded_ex,
            max_open_tick_bps=max_tick_bps,
            dex_quota_pct=dex_quota_pct,
            inst_keys_hint=inst_key_map if s3c_fast else None,
        )
        plan_quotes_arg = (
            plan_quotes
            if (plan_quotes is not None and method_unhooked(self.planner, 'plan', _ORIG_PLAN))
            else quotes
        )
        if ws_fifth_leg_enabled():
            get_prio = getattr(self.engine, 'ws_fifth_leg_priority_ids', None)
            if callable(get_prio):
                plan_extra.update(_supported_options(self.planner.plan, fifth_leg_priority_ids=get_prio(now)))
        if ws_prune_hopeless_enabled():
            cat_ref_map = self._build_catalog_ref_venues(catalog, eligible_groups)
            if cat_ref_map is not None:
                plan_extra.update(_supported_options(self.planner.plan, catalog_ref_venues=cat_ref_map))
        plan = self.planner.plan(
            eligible_groups,
            plan_quotes_arg,
            pinned_keys=pinned.keys(),
            pinned_instruments=pinned,
            now=now,
            volume_floors=volume_floors,
            baseline_states=baseline_states,
            baseline_limits=baseline_limits,
            fx_rates=fx_rates,
            cooldowns=cooldowns,
            instrument_cooldowns=inst_cooldowns,
            dex_live_exchanges=dex_live_exchanges,
            unknown_baseline_ineligible=unknown_baseline_ineligible,
            **plan_extra,
        )
        self._last_instrument_cooldown_active = active_inst_cd
        self._known_pinned_keys = plan.pinned_keys
        self._last_plan = plan
        if getattr(self, '_w7', {}).get('sentinel_mode', 'off') != 'off' and not self._inst_cooldown_degraded:
            # Reuse the selector's resolved instruments and detached rows. Neither
            # publishing a plan nor scanning it should perform another store read.
            if stage15_fast and inst_key_map is not None:
                ik_get = inst_key_map.get
                insts = {(ik_get(id(i)) or i.market.key): i for _, group in eligible_groups for i in group
                         if i.market.exchange in LEASE_EXCHANGES}
                active_pair_cds = (
                    {k for k in cooldowns if _cooldown_active(cooldowns, k, now)}
                    if isinstance(cooldowns, dict) and cooldowns else ()
                )
                if not active_pair_cds:
                    states = (baseline_states if (s3c_fast and baseline_states is getattr(self, '_last_bs_published', None))
                              else (dict(baseline_states) if baseline_states else {}))
                else:
                    states = {k: (None if k in active_pair_cds else state)
                              for k, state in (baseline_states or {}).items()}
                vol_src = plan_quotes if plan_quotes is not None else quotes
                vols_by_key = {k: _quote_volume(vol_src, k) for k in insts}
            else:
                insts = {i.market.key: i for _, group in eligible_groups for i in group
                         if i.market.exchange in LEASE_EXCHANGES}
                # Keep the V2 key present when blocked, preventing a V1 fallback.
                states = {k: None if _cooldown_active(cooldowns, k, now) else state
                          for k, state in (baseline_states or {}).items()}
                vols_by_key = {k: _quote_volume(quotes, k) for k in insts}
            taker_fees, maker_fees, fee_ver = self._w7_fee_tables(now, valid_keys=insts, allow_store_fallback=True)
            maker_on, min_ex, min_tnet, conv_frac, fx_buf = self._w7_plan_params(vals)
            self._w7_plan = _DirectoryPlan(
                mapping_at=self._w7_plan_mapping_at, mapping_rev=mapping_rev,
                plan_gen=0, instruments_by_key=insts,
                volumes_by_key=vols_by_key,
                baseline_states=states, cooldown_keys=frozenset(active_inst_cd or ()),
                ws_covered_keys=frozenset(), ws_covered_edges=frozenset(), excluded_exchanges=excluded_ex,
                min_excess_bps=min_ex,
                min_target_net_bps=min_tnet,
                min_quote_volume_usd=(volume_floors or {}).get('default', 0.),
                max_baseline_bps=baseline_limits[0], max_baseline_mad_bps=baseline_limits[1],
                max_open_tick_bps=max_tick_bps,
                fee_bps_by_exchange=taker_fees,
                maker_fee_bps_by_exchange=maker_fees,
                maker_enabled=maker_on,
                convergence_fraction=conv_frac,
                fx_drift_buffer_bps=fx_buf)
            self._w7_plan_fee_ver = fee_ver
            self._w7_plan_param_sig = (maker_on, min_ex, min_tnet, conv_frac, fx_buf)
            if self.fast_io is not None:
                self.fast_io.prune_oi(valid_keys=insts)
        return plan.markets, plan.classes

    def _refresh_projection(self, mode):
        store, engine = self.store, self.engine
        if type(store) is not Store:
            return None
        try:
            market = engine.market
            if (hasattr(market, 'lighter_routing') and
                    (type(market) is not MarketData or 'lighter_routing' in vars(market))):
                return None
            route = getattr(market, 'lighter_market_ids', None)
            # Keep the previous dict alive to exclude identity reuse between calls.
            self._projection_route = route
            if (not method_unhooked(store, 'instrument_cooldowns', _ORIG_STORE_INST_COOLDOWNS)
                    or 'orders_pairs_version' in vars(store) or not method_unhooked(store, 'meta', _ORIG_STORE_META)):
                return None
            with store.lock:
                if store.db.in_transaction:
                    return None
                stops = getattr(engine, 'stops', None)
                if type(stops) is StopLocks:
                    if stops.dirty or stops._pending_adds or stops._uncommitted_adds or stops._reasons:
                        return None
                elif stops:
                    return None
                # One SQLite snapshot for every remaining dependency. phase3_runtime
                # was already validated by refresh(); never probe it again here.
                values = store.db.execute(
                    "SELECT (SELECT value FROM meta WHERE key='state'),"
                    " (SELECT value FROM meta WHERE key='stop_locks'),"
                    " coalesce((SELECT rev FROM meta_revision WHERE key='instrument_cooldowns'),0),"
                    " coalesce((SELECT rev FROM table_revision WHERE name='orders'),0),"
                    " coalesce((SELECT rev FROM table_revision WHERE name='orders_harmless'),0),"
                    " coalesce((SELECT rev FROM table_revision WHERE name='pairs'),0),"
                    " (SELECT rev FROM meta_revision WHERE key='runtime_config'),"
                    " (SELECT rev FROM meta_revision WHERE key='pinned_lighter_routing'),"
                    " (SELECT rev FROM meta_revision WHERE key='mapping')"
                ).fetchone()
                state, stop_locks, cooldown_rev, orders, harmless = values[:5]
                if (state is not None and json.loads(state) in ('STOP', 'HALTING', 'HALTED')
                        or stop_locks is not None and json.loads(stop_locks) != {}):
                    return None
                now = getattr(engine, 'clock', time.time)()
                previous, self._projection_wall = self._projection_wall, now
                active = store._inst_cd_active_cache
                if (active is None or active[0] != (cooldown_rev, orders - harmless)
                        or not active[1] <= now < active[2] or previous is not None and now < previous):
                    return None
                self._projection_cd_bounds = (active[1], active[2])
                return mode, tuple(values), active[4], id(route)
        except Exception:
            pass
        return None

    def _w7_env_fingerprint(self):
        env_file = getattr(self, '_env_file', None)
        if env_file is None:
            return ('cfg', tuple(sorted((k, v) for k, v in self.config.items() if k.startswith('CROSSEX_W7_'))))
        try:
            st = os.stat(env_file)
            return ('file', st.st_mtime_ns, st.st_size, st.st_ino)
        except OSError:
            return ('file_missing',)

    def _record_refresh_fast_token(self, mode, row_version):
        if (not stage3c_perf_fast_path_enabled() or mode <= 0 or getattr(self, 'invalid', False)
                or self.ws is None or not hasattr(self.ws, 'status_snapshot')
                or type(self.store) is not Store
                or not hasattr(self.store, 'quick_change_token')
                or getattr(self, '_projection_cd_bounds', None) is None):
            self._refresh_fast_token = None
            return
        db_tok = self.store.quick_change_token()
        if db_tok is None:
            self._refresh_fast_token = None
            return
        cd_lo, cd_hi = self._projection_cd_bounds
        wall_now = getattr(self, '_projection_wall', None)
        if wall_now is None:
            self._refresh_fast_token = None
            return
        route = getattr(self.engine.market, 'lighter_market_ids', None)
        self._projection_route = route
        self._refresh_fast_token = (
            db_tok,
            mode,
            row_version,
            self.ws,
            getattr(self, '_w7_session', None),
            self.config.get('CROSSEX_PHASE3_MODE'),
            self._w7_env_fingerprint(),
            id(route),
            cd_lo,
            cd_hi,
            wall_now,
        )

    def _try_fast_skip_refresh(self):
        """阶段 3C WP-8A（P0-7）refresh() 零延迟安全快跳：DB/WS/冷却/配置任一变动 0ms 退回完整路径。"""
        if not stage3c_perf_fast_path_enabled():
            self._refresh_fast_token = None
            return False
        tok = getattr(self, '_refresh_fast_token', None)
        if tok is None:
            return False
        if (phase3_runtime is not _ORIG_PHASE3_RUNTIME or wave7_settings is not _ORIG_WAVE7_SETTINGS
                or type(self.store) is not Store
                or not method_unhooked(self.store, 'meta', _ORIG_STORE_META)
                or not method_unhooked(self.store, 'instrument_cooldowns', _ORIG_STORE_INST_COOLDOWNS)
                or 'orders_pairs_version' in vars(self.store)):
            self._refresh_fast_token = None
            return False
        (db_tok, last_mode, last_ver, last_ws, last_w7_sess,
         last_cfg_mode, last_w7_env, last_route_id, cd_lo, cd_hi, last_wall) = tok
        if (self.ws is not last_ws or last_ws is None or getattr(self, 'invalid', False)
                or getattr(self.engine, 'phase3_mode', None) != last_mode
                or self.version != last_ver
                or getattr(self, '_w7_session', None) != last_w7_sess
                or last_w7_sess != getattr(self.engine, 'ws_session', None)
                or getattr(self, '_w7_config_sig', None) != getattr(self, '_w7_applied_sig', None)
                or getattr(self, '_resting_register_retry', False)
                or getattr(self, '_w7_capacity_changed', False)
                or self.config.get('CROSSEX_PHASE3_MODE') != last_cfg_mode):
            self._refresh_fast_token = None
            return False
        now_m = getattr(time, 'monotonic', time.time)()
        if now_m >= self.next_catalog:
            self._refresh_fast_token = None
            return False
        stop_file = getattr(self.engine, 'stop_file', None)
        if (getattr(self.engine, 'shutdown_requested', False)
                or getattr(self.engine, 'risk', None) == 'STOP'
                or (stop_file is not None and stop_file.exists())):
            self._refresh_fast_token = None
            return False
        try:
            ws_snap = last_ws.status_snapshot()
        except Exception:
            self._refresh_fast_token = None
            return False
        if ws_snap != (self._synced_ws_topology_ver, False):
            self._refresh_fast_token = None
            return False
        stops = getattr(self.engine, 'stops', None)
        if type(stops) is StopLocks:
            if stops.dirty or stops._pending_adds or stops._uncommitted_adds or stops._reasons:
                self._refresh_fast_token = None
                return False
        elif stops:
            self._refresh_fast_token = None
            return False
        market = self.engine.market
        if (hasattr(market, 'lighter_routing')
                and (type(market) is not MarketData or 'lighter_routing' in vars(market))):
            self._refresh_fast_token = None
            return False
        route = getattr(market, 'lighter_market_ids', None)
        if id(route) != last_route_id:
            self._refresh_fast_token = None
            return False
        if self._w7_env_fingerprint() != last_w7_env:
            self._refresh_fast_token = None
            return False
        wall_now = getattr(self.engine, 'clock', time.time)()
        if not (cd_lo <= wall_now < cd_hi and wall_now >= last_wall):
            self._refresh_fast_token = None
            return False
        if not self.store.quick_unchanged_since(db_tok):
            self._refresh_fast_token = None
            return False
        self._projection_wall = wall_now
        self._refresh_fast_token = (
            db_tok, last_mode, last_ver, last_ws, last_w7_sess,
            last_cfg_mode, last_w7_env, last_route_id, cd_lo, cd_hi, wall_now,
        )
        return True

    def refresh(self):
        diagnose = os.environ.get('CROSSEX_OPTW_P4A_FAST_PATH', '1') != '0'
        if diagnose:
            self._last_refresh_detail[0] = self._last_refresh_detail[1] = 0.0
        if self._try_fast_skip_refresh():
            return
        self._refresh_fast_token = None
        self._sync_w7_settings()
        if self.ws is not None and self._w7_session != getattr(self.engine, 'ws_session', None):
            self._ensure_w7_session()
        row = phase3_runtime(self.store, self.config.get('CROSSEX_PHASE3_MODE'))
        invalid = row.get('source') == 'invalid'
        if invalid and not getattr(self, 'invalid', False):
            self._safe_alert('invalid_phase3_runtime')
        recovered = getattr(self, 'invalid', False) != invalid
        self.invalid = invalid
        mode = row['mode']
        now = getattr(time, 'monotonic', time.time)()
        snapshot_ok = False
        if self.ws is not None and hasattr(self.ws, 'status_snapshot'):
            try:
                ws_topo_ver, has_pending = self.ws.status_snapshot()
                snapshot_ok = True
            except Exception:
                ws_topo_ver, has_pending = -1, True
        else:
            has_pending = bool(self.ws and getattr(self.ws, 'occupancy', lambda: {})().get('pending_adds'))
            ws_topo_ver = self.ws.topology_version() if (self.ws and hasattr(self.ws, 'topology_version')) else -1
        topo_changed = bool(self.ws and ws_topo_ver != self._synced_ws_topology_ver)
        disable_needed = not mode and (self.ws is not None or bool(self.markets) or row['version'] != self.version or recovered)
        mode_changed = mode != getattr(self.engine, 'phase3_mode', mode)
        stop_file = getattr(self.engine, 'stop_file', None)
        stopping = (getattr(self.engine, 'shutdown_requested', False) or getattr(self.engine, 'risk', None) == 'STOP'
                    or stop_file is not None and stop_file.exists())
        if self._cold_prefetch is not None:
            self._cold_prefetch.set_runtime(mode, bool(stopping))
        steady = (not stopping and snapshot_ok and mode > 0 and not mode_changed and not invalid and not recovered
                  and row['version'] == self.version and now < self.next_catalog and not topo_changed
                  and not (has_pending and now >= self._next_pending_drain) and not self._resting_register_retry)
        projection = self._refresh_projection(mode) if steady else None
        if projection is not None and projection == self._projection:
            self._record_refresh_fast_token(mode, row['version'])
            return
        self._projection = None
        self._projection_read_failed = False
        round_vals = self._read_plan_settings()
        plan_flags = self._plan_flags(round_vals)
        plan_flags_changed = getattr(self, '_last_plan_flags', None) is not None and plan_flags != self._last_plan_flags
        self._last_plan_flags = plan_flags
        lighter_routing = self._effective_lighter_routing()
        if (mode and self.ws is not None and hasattr(self.ws, 'set_lighter_market_ids')
                and lighter_routing != getattr(self, '_last_lighter_routing', {})):
            self.ws.set_lighter_market_ids(lighter_routing)
            self._last_lighter_routing = dict(lighter_routing)
        inst_cd_changed = False
        has_active_maker = self._has_active_maker() if mode > 0 else False
        if mode > 0:
            wall_now = getattr(self.engine, 'clock', time.time)()
            if (isinstance(self.store, Store)
                    and method_unhooked(self.store, 'instrument_cooldowns', _ORIG_STORE_INST_COOLDOWNS)):
                # 高频轮询走 O(1) 活跃集合缓存（零整表复制/零遍历过期历史）；存在活跃 maker 对时禁同步重放，绝不延迟后续 step_maker()。
                if not has_active_maker:
                    active_inst_cd = self.store.active_instrument_cooldown_keys(
                        wall_now, allow_replay=True, max_attempts=1,
                    )
                    if active_inst_cd is None:
                        self._projection_read_failed = True
                    if (self._last_instrument_cooldown_active is not _UNSET
                            and active_inst_cd != self._last_instrument_cooldown_active):
                        inst_cd_changed = True
            else:
                _, active_inst_cd, _ = self._read_instrument_cooldowns(wall_now)
                if (self._last_instrument_cooldown_active is not _UNSET
                        and active_inst_cd != self._last_instrument_cooldown_active):
                    inst_cd_changed = True
        plan_due = (recovered or mode_changed or row['version'] != self.version or disable_needed or plan_flags_changed
                    or inst_cd_changed or (mode > 0 and (now >= self.next_catalog or self.ws is None)))
        if not plan_due:
            # 1) 若 WS 线程刚因退订 ACK 自动接纳了新腿（拓扑版本推进）或仍有待排空队列，立即同步引擎与预热器而不重跑 planner。
            if mode and self.ws is not None:
                if diagnose:
                    reconcile_started = perf_counter()
                if has_pending and now >= self._next_pending_drain and hasattr(self.ws, 'reconcile'):
                    self.ws.reconcile(
                        self._last_target_markets,
                        capacity=self.capacity_total,
                        allowed_edges=self._last_allowed_edges,
                        priority_keys=self._last_priority_keys,
                        freeze_evictions=self._last_freeze_evictions,
                    )
                    self._reconcile_count += 1
                    self._next_pending_drain = now + 1
                    topo_changed = True
                if topo_changed:
                    if hasattr(self.ws, 'active_markets_with_version'):
                        active_markets, synced_ver = self.ws.active_markets_with_version()
                    else:
                        active_markets = self.ws.active_markets()
                        synced_ver = self.ws.topology_version() if hasattr(self.ws, 'topology_version') else -1
                    if self.warmer is not None and hasattr(self.warmer, 'reconcile'):
                        self.warmer.reconcile(active_markets.values())
                    self.engine.ws_markets = self.markets = active_markets
                    self._sync_w7_plan_params(round_vals, publish=False)
                    self._publish_w7_plan()
                    self.classes = {k: v for k, v in self._last_target_classes.items() if k in active_markets}
                    self._synced_ws_topology_ver = synced_ver
                    self._refresh_floors(slide_budget_seconds=0.008)
                    if diagnose:
                        self._last_refresh_detail[1] = (perf_counter() - reconcile_started) * 1000
                else:
                    self._sync_w7_plan_params(round_vals)
                if mode >= 2 and self._resting_register_retry:
                    self._register_resting_maker()
                if (not self._settings_read_failed and not self._projection_read_failed
                        and not self._inst_cooldown_degraded and not self._last_freeze_evictions
                        and not getattr(self, '_pinned_lighter_routing_dirty', False)):
                    self._projection = projection
                    if projection is not None and steady:
                        self._record_refresh_fast_token(mode, row['version'])
            return
        self._last_plan = None
        self._last_maker_pair = None
        self._last_maker_pair_ok = False
        self._round_plan_vals = round_vals
        self._round_allow_cd_replay = not has_active_maker
        try:
            if diagnose and mode:
                select_started = perf_counter()
            markets, classes = self._select() if mode else ({}, {})
            if diagnose and mode:
                self._last_refresh_detail[0] = (perf_counter() - select_started) * 1000
        finally:
            self._round_plan_vals = None
            self._round_allow_cd_replay = True
        plan = self._last_plan
        pinned_overflow = bool(plan and plan.pinned_overflow)
        if pinned_overflow and not self._pinned_overflow_alerted:
            if self._safe_alert('ws_pinned_overflow', pinned=len(plan.pinned_keys), capacity=self.regular_cap):
                self._pinned_overflow_alerted = True
        elif not pinned_overflow:
            self._pinned_overflow_alerted = False
        allowed_edges = (plan.allowed_edges if plan is not None
                         else self._edges_from_classes(markets, classes))
        priority_keys = frozenset(plan.pinned_keys if plan is not None else self._known_pinned_keys)
        if self.lease_table is not None:
            priority_keys = priority_keys.difference(self.lease_table._active_keys())
        freeze_evictions = self._last_freeze_evictions if mode else False
        changed = (markets != self.markets or classes != getattr(self, 'classes', {})
                   or priority_keys != self._last_priority_keys or allowed_edges != self._last_allowed_edges)
        self._last_target_markets = dict(markets)
        self._last_target_classes = dict(classes)
        self._last_allowed_edges = allowed_edges
        self._last_priority_keys = priority_keys
        if not mode:
            self._retire()
            self.planner.reset()
            self._known_pinned_keys = frozenset()
            self._last_freeze_evictions = False
            self._synced_ws_topology_ver = -1
            self._resting_register_retry = False
            self._last_baseline_states = None
            self.engine._cold_baseline_states = {}
            self._last_cooldowns = None
            self._last_instrument_cooldowns = None
            self._last_instrument_cooldown_active = _UNSET
            self._inst_cooldown_degraded = False
            self._last_plan_vals = None
            self._settings_read_failed = False
            self._w7_plan_fee_ver = None
            self._w7_plan_param_sig = None
            self._w7_store_fee_fallback = ({}, {})
        enabled = mode > 0 and os.environ.get('CROSSEX_KEEPALIVE_ENABLED', '1') != '0'
        for transport in self.transports:
            transport.keepalive = enabled
            if not enabled and hasattr(transport, 'close_idle'):
                transport.close_idle()
        active_markets = markets
        synced_ver = self._synced_ws_topology_ver
        if mode and self.ws is None:
            bus = CandidateBus(hub=self.hub)
            bus.set_allowed_edges(allowed_edges)
            if hasattr(self.engine, 'sync_bus_fx'):
                if type(self.engine).sync_bus_fx is Engine.sync_bus_fx:
                    self.engine.sync_bus_fx(bus, notify=False)
                else:
                    self.engine.sync_bus_fx(bus)
            self._last_lighter_routing = dict(lighter_routing)
            ws_kwargs = dict(bus=bus, capacity=self.capacity_total, priority_keys=priority_keys)
            if lighter_routing:
                ws_kwargs['lighter_market_ids'] = lighter_routing
            self.ws = self._build_ws_books(markets.values(), ws_kwargs)
            if hasattr(self.ws, 'active_markets_with_version'):
                active_markets, synced_ver = self.ws.active_markets_with_version()
            else:
                active_markets = self.ws.active_markets() if hasattr(self.ws, 'active_markets') else markets
            self.warmer = Prewarmer(self.engine.market, self.engine.accounts, active_markets.values(), budget=self.budget)
            self.ws.start()
            self.warmer.start()
            self.engine.ws_session = uuid.uuid4().hex
        elif mode and hasattr(self.ws, 'reconcile') and (
                changed or has_pending or freeze_evictions or topo_changed or self._w7_capacity_changed):
            # 只有真实 pinned 安全腿可以超额接纳，租约由 WsBooks 自行并入目标。
            if diagnose:
                reconcile_started = perf_counter()
            self.ws.reconcile(markets, capacity=self.capacity_total, allowed_edges=allowed_edges,
                              priority_keys=priority_keys, freeze_evictions=freeze_evictions)
            if hasattr(self.ws, 'active_markets_with_version'):
                active_markets, synced_ver = self.ws.active_markets_with_version()
            else:
                active_markets = self.ws.active_markets()
                synced_ver = self.ws.topology_version() if hasattr(self.ws, 'topology_version') else synced_ver
            if self.warmer is not None and hasattr(self.warmer, 'reconcile'):
                self.warmer.reconcile(active_markets.values())
            self._reconcile_count += 1
            if diagnose:
                self._last_refresh_detail[1] = (perf_counter() - reconcile_started) * 1000
            with getattr(self.engine, '_ws_retry_lock', nullcontext()):
                for attr in ('_ws_recent', '_ws_indep_reject', '_ws_post_gate_funding_reject'):
                    entries = getattr(self.engine, attr, {})
                    for k in list(entries):
                        if isinstance(k, tuple) and any(leg not in active_markets for leg in k[:2]):
                            del entries[k]
        if (hasattr(self.engine, '_ws_indep_reject')
                and (self.engine.ws_books is not self.ws or self.engine.prewarmer is not self.warmer)):
            with self.engine._ws_retry_lock:
                self.engine._ws_indep_reject.clear()
        self.engine.ws_books, self.engine.prewarmer = self.ws, self.warmer
        self.engine.ws_markets = self.markets = active_markets
        self._refresh_floors(slide_budget_seconds=0.008)
        self.classes = {k: v for k, v in classes.items() if k in active_markets}
        if self.ws is not None:
            self._synced_ws_topology_ver = synced_ver
        self.engine.phase3_mode = mode
        self.engine.phase3_version = self.version = row['version']
        self._w7_capacity_changed = False
        if self.ws is not None:
            self._ensure_w7_session()
            self._publish_w7_plan()
        # 目录规划周期按规划目标是否为空决定，避免满槽等慢 ACK 时把同一份报价反复推入规划器。
        self.next_catalog = now + (1 if (mode and not markets) else 30)
        self._next_pending_drain = now + 1
        if mode >= 2:
            if self._last_maker_pair_ok:
                self._register_resting_maker(pair=self._last_maker_pair, fetched=True)
            else:
                self._resting_register_retry = True
                self._safe_alert('maker_resting_register_failed')

    def _register_resting_maker(self, pair=None, *, fetched=False):
        """登记 resting maker 保护；若读取或落库失败则告警并标记下轮重试，绝不静默吞错。"""
        try:
            lock = getattr(self.engine, '_coordinator_lock', None)
            with (lock if lock is not None else nullcontext()):
                if not fetched:
                    pair = self.engine.active_maker_pair()
                elif isinstance(pair, dict) and pair.get('id') and hasattr(self.store, 'get_pair'):
                    # 在协调器锁内重读最新快照，避免锁外缓存覆盖已受理的 manual_close_requested。
                    latest = self.store.get_pair(pair['id'])
                    if latest is not None:
                        pair = latest
                if isinstance(pair, dict) and pair.get('maker_phase') == 'RESTING':
                    previous = pair.copy()
                    self.engine._register_resting(pair)
                    if previous != pair:
                        self.store.pair(pair)
            self._resting_register_retry = False
        except Exception:
            self._resting_register_retry = True
            self._safe_alert('maker_resting_register_failed')

    def urgent(self):
        if self.ws and self.ws.bus.take_maker_urgent():
            self.engine.step_maker(urgent=True)
            return True
        return False

    def dispatch(self):
        if self.ws:
            candidate = self.ws.bus.pop()
            drain = getattr(self.engine, '_drain_ws_preflight_retries', None)
            if callable(drain) and getattr(self.engine, '_ws_retry_ready', None):
                drain()
                if candidate is None:
                    candidate = self.ws.bus.pop()
            if candidate:
                if self.engine.phase3_mode in (1, 3):
                    self.engine.ingest_ws(candidate)
                # 同一轮可能合并多个通知；下一轮继续取，给定时风控让权。
                return True
        return False

    def run(self, poller, live, stopped):
        try:
            self._run(poller, live, stopped)
        finally:
            self.close()

    def _run(self, poller, live, stopped):
        engine, store = self.engine, self.store
        meta = getattr(store, 'cached_meta', store.meta)
        last_status=0
        pending_rows=deque()
        mono = getattr(time, 'monotonic', time.time)
        burst_clock = getattr(time, 'perf_counter', mono)
        seq = next_tick = 0
        more = shadow_due = account_refresh_due = maker_step_due = floor_refresh_due = manual_close_due = False
        sentinel_due = runtime_refresh_due = False
        shadow_before_burst = False
        last_pending_reconcile_ver = None

        def service_shadow():
            started = burst_clock()
            if diagnose:
                pending_before = len(pending_rows)
            options = {'budget_seconds': .001} if self.ws else {}
            if consume_triggers is _ORIG_CONSUME_TRIGGERS:
                options.update(seen_ids=self.seen_triggers, cold_prefetch=self._cold_prefetch)
                if self.ws and self._cold_prefetch is not None:
                    options['nonblocking_shadow'] = True
            consume_triggers(engine, store, poller, pending_rows, **options)
            ms = (burst_clock() - started) * 1000
            self._timings['shadow_ms'].append(ms)
            if diagnose and ms > 50.0:
                self._slow_loops.append(dict(kind='shadow', total_ms=round(ms, 2), at=round(time.time(), 3),
                                             pending_before=pending_before, pending_after=len(pending_rows)))

        def safety_pending():
            if self.urgent() or stopped() or meta('state') == 'HALTED':
                return True
            if self.hub.wake_seq != seq:
                _, kinds = self.hub.wait_next(seq, 0)
                if kinds.intersection(('account_refresh', 'maker_step', 'phase3_runtime', 'manual_close')):
                    return True
            return False

        def _certify_new_pending():
            nonlocal last_pending_reconcile_ver
            ext = meta('external_income')
            if not isinstance(ext, dict) or ext.get('reason') != 'external_refresh_pending':
                return
            ver = meta('account_snapshot_version')
            if ver is None or ver == last_pending_reconcile_ver:
                return
            last_pending_reconcile_ver = ver
            engine.reconcile_if_refresh_pending()
            return True
        while True:
            loop_started = mono()
            diagnose = os.environ.get('CROSSEX_OPTW_P4A_FAST_PATH', '1') != '0'
            if stopped() or meta('state') == 'HALTED':
                if self._cold_prefetch is not None:
                    self._cold_prefetch.set_runtime(engine.phase3_mode, True)
                break
            try:
                self.urgent()
                if (not manual_close_due and not account_refresh_due and not maker_step_due
                        and not safety_pending() and meta('state') not in ('HALTING', 'HALTED')):
                    self._drain_ready_w7_pending(should_yield=safety_pending)
                tick_due = mono() >= next_tick
                w7_topo_stale = bool(self._w7_pending and not self._w7_ws_topology_synced())
                had_runtime_refresh = runtime_refresh_due
                had_account_refresh = account_refresh_due
                had_manual_close = manual_close_due
                if tick_due or runtime_refresh_due or not more or self.ws is None or w7_topo_stale:
                    started = mono()
                    self.refresh()
                    runtime_refresh_due = False
                    ms = (mono() - started) * 1000
                    self._timings['refresh_ms'].append(ms)
                    if diagnose and ms > 50.0:
                        select_ms, reconcile_ms = self._last_refresh_detail
                        self._slow_loops.append(dict(kind='refresh', total_ms=round(ms, 2), at=round(time.time(), 3),
                                                     select_ms=round(select_ms, 2), reconcile_ms=round(reconcile_ms, 2)))
                shadow_due |= tick_due
                if tick_due:
                    if (not manual_close_due and not account_refresh_due and not maker_step_due
                            and not safety_pending() and meta('state') not in ('HALTING', 'HALTED')):
                        self._drain_ready_w7_pending(should_yield=safety_pending)
                    started = mono()
                    engine.tick()
                    manual_close_due = False
                    ms = (mono() - started) * 1000
                    self._timings['tick_ms'].append(ms)
                    if diagnose and ms > 50.0:
                        detail = getattr(engine, '_last_tick_detail', None)
                        record = dict(detail) if isinstance(detail, dict) else {}
                        record.update(kind='tick', total_ms=round(ms, 2), at=round(time.time(), 3))
                        self._slow_loops.append(record)
                    self.urgent()
                    next_tick = mono() + .1
                maker_due = tick_due or maker_step_due
                maker_step_due = False
                maker_busy = maker_due and engine.step_maker() is True
                if (tick_due or account_refresh_due) and not maker_busy:
                    account_refresh_due = False
                    ext_before = meta('external_income')
                    ver_before = (
                        meta('account_snapshot_version')
                        if isinstance(ext_before, dict) and ext_before.get('reason') == 'external_refresh_pending'
                        else None
                    )
                    engine.reconcile_if_refresh_pending()
                    ext_after = meta('external_income')
                    last_pending_reconcile_ver = (
                        ver_before
                        if (ver_before is not None
                            and isinstance(ext_after, dict)
                            and ext_after.get('reason') == 'external_refresh_pending')
                        else None
                    )
                now=time.time()
                watched=tick_due and not maker_busy and engine.step_watch()
                if not maker_busy:
                    _certify_new_pending()
                    if self.ws is not None and (
                            floor_refresh_due
                            or (_p4b_enabled() and mono() >= getattr(self, '_next_floor_refresh', 0.0))):
                        floor_refresh_due = bool(self._refresh_floors(
                            slide_budget_seconds=0.008, should_yield=safety_pending))
                w7_step_due = (
                    not stage3c_perf_fast_path_enabled()
                    or self.ws is None
                    or tick_due
                    or sentinel_due
                    or had_runtime_refresh
                    or had_account_refresh
                    or had_manual_close
                    or bool(self._w7_pending)
                )
                if w7_step_due:
                    self._step_wave7(maker_busy=maker_busy)
                    sentinel_due = False
                serviced = False
                if (shadow_before_burst and not maker_busy and not watched and not safety_pending()):
                    service_shadow()
                    serviced = True
                    shadow_before_burst = shadow_due = False
                started = mono()
                burst_started = burst_clock()
                count = 0
                preempted = serviced and safety_pending()
                while not preempted:
                    if serviced and mono() >= next_tick:
                        more = True
                        break
                    more = self.dispatch()
                    if not more:
                        break
                    count += 1
                    if count == 1:
                        self._timings['pre_dispatch_ms'].append((started - loop_started) * 1000)
                    if safety_pending():
                        preempted = True
                        break
                    if mono() >= next_tick:
                        shadow_before_burst = True
                        break
                    if maker_busy or count >= self._burst_max or burst_clock() - burst_started >= self._burst_seconds:
                        break
                    if _certify_new_pending():
                        preempted = True
                        break
                    if mono() >= next_tick:
                        shadow_before_burst = True
                        break
                    if burst_clock() - burst_started >= self._burst_seconds:
                        break
                if preempted and more:
                    shadow_before_burst = True
                if count:
                    self._timings['dispatch_burst'].append(count)
                if (not serviced and not preempted and not shadow_before_burst and not maker_busy and not watched
                        and (not more or shadow_due or not self.ws)
                        and not _certify_new_pending() and (not self.ws or not safety_pending())):
                    service_shadow()
                    shadow_due = False
                if not maker_busy:
                    _certify_new_pending()
                if now-last_status>=300:
                    metrics_fn = getattr(engine, 'account_refresh_metrics', None)
                    try:
                        account_refresh = metrics_fn() if callable(metrics_fn) else {}
                    except Exception:
                        account_refresh = {}
                    emit('status',live=live,state=meta('state','RUNNING'),risk=engine.risk,
                         phase3=self.metrics(),
                         account_refresh=account_refresh,
                         stop_reason=meta('stop_reason'),active_pairs=len(store.pairs(active=True)),
                         liabilities=meta('liabilities',[]),
                         equity_baseline=meta('account_equity_baseline'),
                         equity_current=meta('account_equity_current'))
                    last_status=now
            except Exception:
                engine.alert('cycle_failed_closed')
                more = False
                next_tick = mono() + .2
            if self.ws is None:
                seq, wake_kinds = self.hub.wait_next(seq, max(0, next_tick - mono()) if next_tick > mono() else .1)
                if wake_kinds.intersection(('manual_close', 'manual_open', 'opening')):
                    next_tick = 0
                    maker_step_due = True
                    more = False
                if 'manual_close' in wake_kinds:
                    manual_close_due = True
            else:
                wait_due = next_tick
                if _p4b_enabled():
                    # A coordinator without a floor publisher has no earlier deadline.
                    floor_due = getattr(self, '_next_floor_refresh', next_tick)
                    if floor_due < wait_due:
                        wait_due = floor_due
                seq, wake_kinds = self.hub.wait_next(seq, 0 if (more or floor_refresh_due) else max(0, wait_due - mono()))
                if wake_kinds.intersection(('manual_close', 'manual_open', 'opening')):
                    next_tick = 0
                    maker_step_due = True
                    more = False
                if 'manual_close' in wake_kinds:
                    manual_close_due = True
                if 'account_refresh' in wake_kinds:
                    account_refresh_due = True
                    if _p4b_enabled():
                        floor_refresh_due = True
                if 'floor_refresh' in wake_kinds and _p4b_enabled():
                    floor_refresh_due = True
                if 'maker_step' in wake_kinds:
                    maker_step_due = True
                if wake_kinds.intersection(('phase3_runtime', 'runtime_config')):
                    floor_refresh_due = True
                    runtime_refresh_due = True
                if 'sentinel' in wake_kinds:
                    sentinel_due = True
                if 'phase3_runtime' in wake_kinds:
                    more = False
                if 'shadow' in wake_kinds:
                    shadow_due = True

    def metrics(self):
        timing = {}
        for name, samples in self._timings.items():
            values = sorted(samples)
            timing[name] = dict(count=len(values),
                                p50=values[(len(values)-1)//2] if values else 0,
                                p95=values[(95*len(values)-1)//100] if values else 0,
                                max=values[-1] if values else 0)
        result = dict(loop_timing=timing)
        if hasattr(self, '_w7') and (self._w7_enabled() or (self.lease_table and self.lease_table._leases)):
            handoffs = sorted(self._w7_handoff_ms)
            handoff_stat = dict(
                count=len(handoffs),
                p50=round(handoffs[(len(handoffs) - 1) // 2], 2) if handoffs else 0,
                p95=round(handoffs[(95 * len(handoffs) - 1) // 100], 2) if handoffs else 0,
                max=round(handoffs[-1], 2) if handoffs else 0,
            )
            result['wave7'] = dict(
                settings=dict(self._w7), mem_gate=self.mem_gate, mem_mb=self.mem_mb,
                sentinel=self.sentinel.snapshot_metrics() if self.sentinel else {},
                fast_io=self.fast_io.snapshot_metrics() if self.fast_io else {},
                leases=self.lease_table.snapshot_metrics() if self.lease_table else {},
                handoff_ms=handoff_stat,
                engine_diag=self.engine.w7_diag_snapshot())
        if os.environ.get('CROSSEX_OPTW_P4A_FAST_PATH', '1') != '0' and self._slow_loops:
            result['loop_slow_diag'] = list(self._slow_loops)
        if self._cold_prefetch is not None:
            prefetch = self._cold_prefetch.metrics()
            if prefetch is not None:
                result['shadow_prefetch'] = prefetch
        if hasattr(self, '_md_cfg') and (self._md_cfg['mode'] != 'off' or not self._md_cfg['valid']):
            md_stat = dict(
                mode=self._md_cfg['mode'],
                valid=self._md_cfg['valid'],
                ws_venues=sorted(self._md_cfg['ws_venues']),
                ws_shadow_venues=sorted(self._md_cfg['ws_shadow_venues']),
                sentinel_tee=self._md_cfg['sentinel_tee'],
            )
            if self._md_link is not None:
                md_stat['link'] = self._md_link.snapshot_metrics()
            if self._md_shadow is not None:
                md_stat['shadow_sentinel'] = self._md_shadow.snapshot_metrics()
            if self.ws is not None and callable(getattr(self.ws, 'md_metrics', None)):
                md_stat['ws'] = self.ws.md_metrics()
            result['md_sidecar'] = md_stat
        if callable(getattr(self.engine, 'ws_diag_metrics', None)):
            wdiag = self.engine.ws_diag_metrics()
            if isinstance(wdiag, dict):
                result['ws_diag'] = wdiag
        if callable(getattr(self.store, 'lock_metrics', None)):
            result['store_lock'] = self.store.lock_metrics()
        if not self.ws:
            return result
        now = time.time()
        checker = getattr(self.ws, 'check_books', self.ws.read_books)
        valid = sum(checker([inst], now)[0] is not None for inst in self.markets.values())
        result.update(mode=self.engine.phase3_mode, eligible=self.eligible_count, subscribed=len(self.markets),
                      valid_books=valid, candidates=dict(self.engine.ws_counts),
                      reconciles=self._reconcile_count, retires=self._retire_count)
        if hasattr(self.ws, 'occupancy'):
            result['occupancy'] = self.ws.occupancy()
        if callable(getattr(self.ws, 'stage_timing_metrics', None)):
            stage_timing = self.ws.stage_timing_metrics()
            if isinstance(stage_timing, dict) and stage_timing.get('batches', 0) > 0:
                result['ws_stage_timing'] = stage_timing
        if (_p4b_enabled() and hasattr(self, '_next_floor_refresh')
                and hasattr(getattr(self.ws, 'bus', None), 'floor_metrics')):
            result['bus_floors'] = self.ws.bus.floor_metrics(now)
        if self._last_plan is not None:
            res_info = dict(pinned=len(self._last_plan.pinned_keys),
                            pinned_overflow=self._last_plan.pinned_overflow,
                            buckets=dict(self._last_plan.buckets))
            if self.markets:
                res_info['active_exchanges'] = dict(sorted(Counter(i.market.exchange for i in self.markets.values()).items()))
            result['residency'] = res_info
        for name, samples in self.engine.ws_latency.items():
            values = sorted(samples)
            if values:
                result[name] = dict(count=len(values), p50_ms=values[(len(values)-1)//2],
                                    p95_ms=values[(95*len(values)+99)//100-1])
        return result

    def _retire(self):
        if self.sentinel is not None:
            self._invalidate_w7()
        self.lease_table = self._w7_session = self._w7_plan = None
        resources = [r for r in (self.ws, self.warmer) if r is not None]
        for resource in resources:
            resource.request_stop()
        self.retired = [worker for worker in self.retired if worker.is_alive()]
        if resources:
            self._retire_count += 1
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

    def stop(self, *, worker_timeout=1.):
        deadline = _MONOTONIC() + max(0., float(worker_timeout))
        w7_stopped = self.close(timeout=worker_timeout)
        cold_stopped = self._cold_prefetch is None or self._cold_prefetch.stop(deadline)
        if getattr(self.engine, 'on_account_publish', None) is self._on_account_publish:
            self.engine.on_account_publish = None
        self._retire()
        for worker in self.retired:
            worker.join(max(0., deadline - _MONOTONIC()))
        self.retired = [worker for worker in self.retired if worker.is_alive()]
        return w7_stopped and cold_stopped and not self.retired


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
    retire_unknown=sub.add_parser('retire-unknown-order')
    retire_unknown.add_argument('--env-file',default=DEFAULT_ENV)
    retire_unknown.add_argument('--cid',required=True,help='Exact UNKNOWN client order ID (oid must be null)')
    retire_unknown.add_argument('--confirm',required=True,help='Exact client order ID confirmation')
    retire_unknown.add_argument('--reason',required=True,help='Audited operator reason')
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
    _apply_optw_env_overrides(config)
    if args.command in ('release-halt','rebaseline','external-register','external-unregister','retire-unknown-order'):
        try:
            return run_maintenance(config,args)
        except ValueError as error:
            # All known refusal messages are local constants; never echo an
            # exchange response, file content, credential or arbitrary exception.
            from .equity import ADMIN_REFUSALS
            from .external import REFUSALS
            from .unknown_order_admin import RETIRE_REFUSALS
            reason=str(error) if str(error) in ADMIN_REFUSALS|REFUSALS|RETIRE_REFUSALS|{'external_conflict'} else 'maintenance_failed_closed'
            emit('maintenance_refused',action=args.command,reason=reason)
            return 1
    if config.get('CROSSEX_LIVE_ENABLED','0') not in ('0','1'):
        raise ValueError('invalid_live_switch')
    _apply_gil_switch_interval(config.get('CROSSEX_GIL_SWITCH_MS', os.environ.get('CROSSEX_GIL_SWITCH_MS')))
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
            coordinator = Phase3Coordinator(engine, store, config, (cross.http, bitget.http), env_file=args.env_file)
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
            api_service=quote_worker=None
            refresh_job = None
            def request_refresh():
                nonlocal refresh_job
                if refresh_job is None or refresh_job.done():
                    refresh_job = engine._cold_prefetch_pool.submit(engine.refresh_accounts)
            engine.request_account_refresh = request_refresh
            poller = ShadowPoller(source, coordinator.hub, is_seen=coordinator.seen_triggers.contains,
                                  interval_fn=lambda: 1.0 if engine.phase3_mode > 0 else 0.25)
            try:
                engine.startup(tuple(filter(None,config.get('CROSSEX_BASES','').split(','))))
                cache = QuoteCache(ttl_seconds=manual_quote_ttl_seconds(config))
                quote_worker = ManualQuoteWorker(cache, engine.compute_manual_preflight)
                manual = ManualOpenService(path, config, wake_hub=coordinator.hub, quote_worker=quote_worker,
                    catalog_provider=engine.manual_open_catalog, status_projector=engine.project_manual_open_status)
                api_service=start_api(config,path,manual_open_service=manual,logger=emit,equity_admin=engine.rebaseline,external_admin=engine.external_admin,
                                      wake_hub=coordinator.hub,close_admin=engine.manual_close_admin)
                poller.thread.start()
                coordinator.run(poller, live, lambda: shutdown)
                if shutdown:
                    return finish_shutdown(engine)
                return 0
            finally:
                if quote_worker is not None:
                    quote_worker.stop()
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
