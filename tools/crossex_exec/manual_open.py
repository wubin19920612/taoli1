"""Local manual admission only. Quotes belong to the worker, execution to the coordinator."""
from collections import defaultdict, OrderedDict
from contextlib import contextmanager
from hashlib import sha256
from itertools import permutations
import json
from pathlib import Path
import re
import sqlite3
import threading
import time
import uuid

from tools.fill_sim.core import dec
from . import settings
from .api_data import Budget, position, readonly
from .limits import DEFAULT_VAR
from .management import ReadStore
from .manual_open_policy import fmt_decimal, make_pair_ref, parse_pair_ref, parse_strict_decimal
from .quote_worker import BusyError, QuoteCache
from .storage import Store, path_lock
from .universe import Universe, validate_resolved_market


class ManualOpenError(ValueError):
    def __init__(self, status: int, code: str, blocking_codes: list[str] | None = None):
        super().__init__(code)
        self.status, self.code, self.blocking_codes = status, code, blocking_codes


def _digest(value):
    raw = json.dumps(value, allow_nan=False, sort_keys=True, separators=(',', ':'))
    return sha256(raw.encode()).hexdigest()


def _request_id(body, key):
    if (not isinstance(key, str) or not re.fullmatch('[0-9a-f]{32}', key)
            or not isinstance(body, dict) or body.get('client_request_id') != key):
        raise ManualOpenError(400, 'invalid_idempotency_key')
    return key


def _binding(actor, session):
    if not all(isinstance(v, str) and v.strip() and v.isprintable() and len(v) <= 256 for v in (actor, session)):
        raise ManualOpenError(403, 'session_binding_invalid')


class _Reader(ReadStore):
    def get_manual_open_request(self, key):
        return Store._manual_request(self.conn.execute(
            'SELECT * FROM manual_open_requests WHERE request_id=?', (key,)).fetchone())

    def active_manual_open_requests(self):
        return self.conn.execute(
            "SELECT 1 FROM manual_open_requests WHERE state IN "
            "('ACCEPTED','DISPATCHING','EXECUTING','VERIFYING','RECOVERING','ATTENTION') LIMIT 1").fetchall()

    def pairs(self, active=True):
        return [self.budget.decode_exact(row[0]) for row in self.conn.execute(
            "SELECT value FROM pairs WHERE coalesce(json_extract(value,'$.state'),'') "
            "NOT IN ('CLOSED','SKIPPED','SHADOW')")]


@contextmanager
def _read(path):
    budget = Budget()
    with readonly(path, budget) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute('BEGIN')
        yield _Reader(conn, budget)


def _leg(inst):
    market, spec = inst.market, inst.spec
    if getattr(market, 'tag', None) or getattr(market, 'dex', None) or ':' in market.raw_symbol:
        raise ValueError('dex_disabled')
    return dict(market_key=market.key, exchange=market.exchange,
                route='bitget' if market.exchange == 'bitget' else 'crossex', dex='',
                raw_symbol=market.raw_symbol, execution_symbol=inst.symbol, quote=spec.quote,
                quantity_multiplier=fmt_decimal(inst.multiplier), qty_step=fmt_decimal(spec.qty_step),
                min_qty=fmt_decimal(spec.min_qty), max_qty=None if spec.max_qty is None else fmt_decimal(spec.max_qty),
                min_notional=fmt_decimal(spec.min_notional), tick_size=fmt_decimal(inst.tick),
                price_grid_kind=inst.price_grid_kind or 'fixed',
                book_source='ws' if market.exchange in ('lighter', 'hyperliquid') else 'ws_or_rest',
                ws_ready=False, leverage_status='unknown')


def _catalog(store, clock):
    universe = Universe(store, clock)
    catalog = universe.catalog()
    groups = defaultdict(list)
    for inst in catalog.values():
        groups[inst.spec.base].append(inst)
    keys = {(a.market.key, b.market.key) for group in groups.values() for a, b in permutations(group, 2)}
    for mapping in store.meta('symbol_mappings', {}).values():
        if mapping.get('status') == 'confirmed':
            keys.update(permutations([leg['market_key'] for leg in mapping['legs']], 2))
    for left, right in sorted(keys):
        store.budget.check()
        try:
            a, b = universe.resolve([catalog[left], catalog[right]], catalog=catalog, by_base=groups)
            for inst in (a, b):
                validate_resolved_market(inst.market, inst, store)
            yield dict(pair_ref=make_pair_ref(left, right, a.mapping_id or ''), canonical_base=a.base,
                       mapping_id=a.mapping_id, category=universe.eligibility(a, by_base=groups)[0],
                       buy_leg=_leg(a), sell_leg=_leg(b), disabled_reason=None)
        except (KeyError, ValueError, ArithmeticError):
            continue


class ManualOpenService:
    def __init__(self, path, config, *, stop_file=None, wake_hub=None, quote_worker=None,
                 catalog_provider=None, status_projector=None, boot_id=None, clock=time.time):
        self.path, self.config, self.clock = Path(path), config, clock
        self.stop_file = Path(stop_file or config.get('CROSSEX_STOP_FILE', DEFAULT_VAR+'/STOP'))
        self.wake_hub, self.quote_worker = wake_hub, quote_worker
        self.catalog_provider, self.status_projector = catalog_provider, status_projector
        self.boot_id = boot_id or uuid.uuid4().hex
        # QuoteCache retains only pricing fields. Keep the bounded audit context by
        # preflight identity, never the bearer token or raw HTTP request.
        self._context = OrderedDict()
        self._durable_keys = OrderedDict()
        self._context_lock = threading.Lock()

    def _blocks(self, store, mode, pairs, caps):
        if mode == 'live' and store.meta('live_mode') is not True:
            yield 'live_required'
        state = store.meta('state')
        if state in ('HALTED', 'HALTING'):
            yield 'engine_' + state.lower()
        if store.meta('flatten_requested'):
            yield 'flatten_pending'
        if self.stop_file.exists():
            yield 'opening_paused'
        db = store.conn if isinstance(store, _Reader) else store.db
        row = db.execute("SELECT value FROM events WHERE kind='RECONCILE' ORDER BY id DESC LIMIT 1").fetchone()
        reconcile = json.loads(row[0]) if row else store.meta('reconcile', {})
        if not isinstance(reconcile, dict) or reconcile.get('risk') != 'RUN':
            yield 'risk_stopped'
        if store.meta('stop_locks'):
            yield 'stop_locked'
        if store.active_manual_open_requests():
            yield 'opening_in_progress'
        if len(pairs) >= caps['effective_max_pairs']:
            yield 'position_limit'
        if sum(p.get('origin') == 'manual' for p in pairs) >= caps['manual_max_open_pairs']:
            yield 'manual_position_limit'

    def list_candidates(self, query: dict) -> dict:
        raw = str(query.get('limit', 50))
        cursor = str(query.get('cursor', '') or '0')
        q = query.get('q', '')
        if (set(query) - {'q', 'cursor', 'limit'} or not isinstance(q, str)
                or not re.fullmatch('[0-9]{1,3}', raw) or not 1 <= int(raw) <= 200
                or not re.fullmatch('[0-9]{1,10}', cursor)):
            raise ManualOpenError(400, 'invalid_query')
        offset, limit, needle = int(cursor), int(raw), q.strip().casefold()
        with _read(self.path) as store:
            current = settings.Settings(store, config=self.config).read()
            caps = settings.effective_caps(current['values'], config=self.config)
            mode = settings.manual_open_mode(self.config, store)
            pairs = store.pairs(active=True)
            blocks = list(self._blocks(store, mode, pairs, caps))
            if mode == 'off' or self.quote_worker is None:
                blocks.insert(0, 'manual_open_disabled')
            data = self.catalog_provider(store, query) if self.catalog_provider else {}
            if not isinstance(data, dict):
                data = dict(items=data)
            items = data.get('items', ()) if self.catalog_provider else _catalog(store, self.clock)
            revision = data.get('catalog_revision') or _digest([store.meta('mapping', {}).get('at'),
                store.meta('universe_decisions', {}), store.meta('symbol_mappings', {})])
            filtered = []
            for item in items:
                fields = [item.get('canonical_base'), item.get('pair_ref'),
                          *(item.get(k, {}).get('exchange') for k in ('buy_leg', 'sell_leg'))]
                if not needle or any(needle in str(v or '').casefold() for v in fields):
                    filtered.append(item)
                    if len(filtered) > offset + limit:
                        break
            end = offset + limit
            remaining = data.get('caps', {}).get('remaining_total_usd')
            if remaining is None:
                notionals = [leg['notional_usd'] for pair in pairs
                             for leg in position(pair, [], self.clock())['legs']]
                remaining = (0 if None in notionals else
                             caps['effective_total_cap_usd'] - sum(map(dec, notionals)))
                remaining = max(0, dec(remaining) - dec((store.meta('open_slot') or {}).get('reserved_usd', 0)))
            caps.update(open_pairs=len(pairs), remaining_total_usd=remaining)
            for k in caps:
                if k.endswith('_usd'):
                    caps[k] = fmt_decimal(caps[k])
            blocks = list(dict.fromkeys(blocks + data.get('blocking_codes', [])))
            return dict(catalog_revision=revision, config_version=current['version'],
                        generated_at_ms=int(self.clock()*1000), submission_enabled=not blocks,
                        auto_opening_paused=bool(store.meta('auto_opening_paused', False)),
                        blocking_codes=blocks, caps=caps, items=filtered[offset:end],
                        next_cursor=str(end) if len(filtered) > end else data.get('next_cursor'))

    def start_preflight(self, body, *, idempotency_key, actor_scope_hash, session_binding_hash) -> dict:
        key = _request_id(body, idempotency_key)
        if set(body) != {'client_request_id', 'pair_ref', 'catalog_revision', 'entry_mode', 'size',
                         'max_slippage_bps', 'min_net_spread_bps', 'reason'}:
            raise ManualOpenError(400, 'invalid_body')
        if body['entry_mode'] != 'taker_taker':
            raise ManualOpenError(400, 'unsupported_entry_mode')
        reason, revision, size = body['reason'], body['catalog_revision'], body['size']
        if (not isinstance(reason, str) or not reason.strip() or len(reason) > 200 or not reason.isprintable()
                or not ((isinstance(revision, str) and revision.strip()) or (type(revision) is int and revision >= 0))):
            raise ManualOpenError(400, 'invalid_body')
        try:
            parse_pair_ref(body['pair_ref'])
        except ValueError:
            raise ManualOpenError(400, 'invalid_body') from None
        try:
            if (not isinstance(size, dict) or set(size) != {'kind', 'value'}
                    or size['kind'] not in ('notional_usdt', 'common_base_qty')):
                raise ValueError
            parse_strict_decimal(size['value'], positive=True)
        except (ValueError, ArithmeticError):
            raise ManualOpenError(400, 'invalid_size') from None
        try:
            floor = settings.manual_min_net_spread_floor_bps(self.config)
            parse_strict_decimal(body['max_slippage_bps'], min_val=1, max_val=30)
            parse_strict_decimal(body['min_net_spread_bps'], min_val=floor, max_val=300)
        except (ValueError, ArithmeticError):
            raise ManualOpenError(400, 'invalid_protection') from None
        if not settings.manual_open_enabled(self.config) or self.quote_worker is None:
            raise ManualOpenError(409, 'manual_open_disabled')
        _binding(actor_scope_hash, session_binding_hash)
        with _read(self.path) as store:
            if store.get_manual_open_request(key):
                raise ManualOpenError(409, 'idempotency_conflict')
        try:
            token, row = self.quote_worker.submit(key, body, actor_scope_hash=actor_scope_hash,
                session_binding_hash=session_binding_hash, boot_id=self.boot_id, body_sha256=_digest(body))
        except BusyError:
            raise ManualOpenError(503, 'busy') from None
        except ValueError as exc:
            if str(exc) != 'idempotency_conflict':
                raise
            raise ManualOpenError(409, 'idempotency_conflict') from None
        with self._context_lock:
            self._context[row['token_hash']] = (row['preflight_id'], reason)
            if len(self._context) > self.quote_worker.cache.max_entries:
                self._context.popitem(last=False)
        return dict(client_request_id=key, state='PREFLIGHTING', preflight_token=token, poll_after_ms=300)

    def accept_request(self, body, *, idempotency_key, actor_scope_hash, session_binding_hash) -> tuple[int, dict]:
        key = _request_id(body, idempotency_key)
        acks = body.get('acks', {})
        token = body.get('preflight_token')
        if (set(body) - {'client_request_id', 'preflight_token', 'quote_hash', 'confirm', 'acks'}
                or body.get('confirm') is not True or not isinstance(body.get('quote_hash'), str)
                or not isinstance(acks, dict) or set(acks) - {'oi_missing', 'volume_too_low'}
                or any(type(v) is not bool for v in acks.values())):
            raise ManualOpenError(400, 'invalid_body')
        if not isinstance(token, str) or not token or not token.isascii():
            raise ManualOpenError(403, 'session_binding_invalid')
        digest = _digest(dict(body, acks=acks))
        worker = self.quote_worker
        snap = worker.cache.get_snapshot(key, self.clock()) if worker else None
        with self._context_lock:
            context = self._context.get(sha256(token.encode()).hexdigest())
        if not self.path.is_file():
            raise ManualOpenError(409, 'manual_open_disabled')
        # Store initialization itself uses the shared path lock. Hold the path RLock
        # across Store open + transaction so concurrent requests serialize cleanly
        # without SQLite schema lock errors, then release before cache/hub callbacks.
        lock = path_lock(self.path)
        if not lock.acquire(timeout=.15):
            raise ManualOpenError(503, 'busy')
        accepted_new = False
        replayed = False
        try:
            with self._context_lock:
                known_digest = self._durable_keys.get(key)
            if known_digest is not None:
                if known_digest != digest:
                    raise ManualOpenError(409, 'idempotency_conflict')
                replayed = True
            else:
                # 冷启动/重启后首次查表：命中后记入 _durable_keys，再放锁做 WAL 并发投影
                with _read(self.path) as reader:
                    existing = reader.get_manual_open_request(key)
                    if existing:
                        with self._context_lock:
                            self._durable_keys[key] = existing['body_sha256']
                        if existing['body_sha256'] != digest:
                            raise ManualOpenError(409, 'idempotency_conflict')
                        return 200, self._project_durable(reader, existing, self.clock())
                with Store(self.path) as store:
                    with store.bounded_write_budget(time.monotonic() + .15), store.transaction():
                        row = store.get_manual_open_request(key)
                        now = self.clock()
                        if row:
                            with self._context_lock:
                                self._durable_keys[key] = row['body_sha256']
                            if row['body_sha256'] != digest:
                                raise ManualOpenError(409, 'idempotency_conflict')
                            return 200, self._project_durable(store, row, now)
                        mode = settings.manual_open_mode(self.config, store)
                        if mode == 'off':
                            raise ManualOpenError(409, 'manual_open_disabled')
                        if context and store.db.execute(
                                'SELECT 1 FROM manual_open_requests WHERE preflight_id=?', (context[0],)).fetchone():
                            raise ManualOpenError(409, 'preflight_consumed')
                        state = snap and snap['state']
                        if state != 'READY':
                            raise ManualOpenError(409, {'PREFLIGHTING': 'preflight_not_ready',
                                'CONSUMED': 'preflight_consumed'}.get(state, 'quote_expired'))
                        ms = int(now*1000)
                        if ms > snap['expires_ms']:
                            raise ManualOpenError(409, 'quote_expired')
                        if not QuoteCache.verify_token(snap, token):
                            raise ManualOpenError(403, 'session_binding_invalid')
                        if snap.get('quote_hash') != body['quote_hash']:
                            raise ManualOpenError(409, 'quote_hash_mismatch')
                        _binding(actor_scope_hash, session_binding_hash)
                        if (actor_scope_hash != snap['actor_scope_hash'] or session_binding_hash != snap['session_binding_hash']
                                or self.boot_id != snap['boot_id']):
                            raise ManualOpenError(403, 'session_binding_invalid')
                        if any(acks.get(k) is not True for k in snap.get('required_acks', [])):
                            raise ManualOpenError(409, 'ack_required')
                        values = settings.Settings(store, config=self.config).read()['values']
                        caps = settings.effective_caps(values, config=self.config)
                        block = next(self._blocks(store, mode, store.pairs(active=True), caps), None)
                        if block:
                            raise ManualOpenError(409, block)
                        pair_id = uuid.uuid4().hex
                        plan = snap['plan']
                        row = store.insert_manual_open_request(dict(
                            request_id=key, body_sha256=digest, preflight_id=snap['preflight_id'],
                            quote_hash=snap['quote_hash'], pair_id=pair_id, actor_scope_hash=actor_scope_hash,
                            session_binding_hash=session_binding_hash, boot_id=self.boot_id, state='ACCEPTED',
                            revision=1, plan=plan, reason=context[1] if context else plan.get('reason', ''),
                            created_ms=ms, accepted_ms=ms, updated_ms=ms,
                            start_deadline_ms=min(snap['expires_ms'], ms+10000)))
                        store.event('MANUAL_OPEN_ACCEPTED', dict(request_id=key, pair_id=pair_id, accepted_ms=ms))
                    with self._context_lock:
                        self._durable_keys[key] = digest
                        if len(self._durable_keys) > 256:
                            self._durable_keys.popitem(last=False)
                    projected = self._project_durable(store, row, now)
                    accepted_new = True
        except sqlite3.IntegrityError as exc:
            if 'preflight_id' in str(exc):
                raise ManualOpenError(409, 'preflight_consumed') from None
            raise
        except sqlite3.OperationalError as exc:
            if 'locked' in str(exc).lower() or 'busy' in str(exc).lower():
                raise ManualOpenError(503, 'busy') from None
            raise
        finally:
            lock.release()
        if replayed:
            with _read(self.path) as reader:
                existing = reader.get_manual_open_request(key)
                if existing:
                    return 200, self._project_durable(reader, existing, self.clock())
            raise ManualOpenError(409, 'idempotency_conflict')
        if accepted_new:
            worker.cache.mark_consumed(key)
            if self.wake_hub is not None:
                self.wake_hub.notify('manual_open')
            return 202, projected

    def _project_durable(self, store, row, now):
        if self.status_projector:
            return self.status_projector(store, row, now)
        return self._project(row, now)

    def _project(self, row, now):
        state = row['state']
        terminal = state in ('EXPIRED', 'REJECTED', 'CONSUMED', 'OPENED', 'RECOVERED_FLAT', 'NO_FILL')
        result = row.get('result') or {}
        preview = None
        if state == 'READY':
            preview = dict(row.get('preview') or {}, quote_hash=row['quote_hash'])
        fields = ('leg', 'order_state', 'requested_common_qty', 'filled_common_qty',
                  'average_fill_price', 'fee_usd', 'accounting_pending')
        return dict(client_request_id=row.get('request_id') or row.get('client_request_id'),
                    state=state, state_revision=row.get('revision', int(state != 'PREFLIGHTING')),
                    terminal=terminal, server_time_ms=int(now*1000), boot_id=row.get('boot_id') or self.boot_id,
                    expires_at_ms=row.get('expires_ms', row.get('start_deadline_ms')),
                    error_code=row.get('error_code'), warning_codes=row.get('warning_codes', []),
                    required_acks=row.get('required_acks', []), pair_id=row.get('pair_id'), preview=preview,
                    legs=[{k: leg.get(k) for k in fields} for leg in result.get('legs', [])],
                    unhedged_common_qty=result.get('unhedged_common_qty'), filled_ratio=result.get('filled_ratio'),
                    recovery_state=result.get('recovery_state'), requires_attention=state == 'ATTENTION',
                    exit_profile='manual_v1', poll_after_ms=0 if terminal else 300)

    def get_status(self, request_id) -> dict | None:
        now = self.clock()
        with _read(self.path) as store:
            row = store.get_manual_open_request(request_id)
            if row:
                return self._project_durable(store, row, now)
        if self.quote_worker:
            snap = self.quote_worker.cache.get_snapshot(request_id, now)
            if snap:
                return self._project(snap, now)
        return None
