"""Bounded, in-memory manual quote work. No trading or journal writes."""
from collections import OrderedDict
from copy import deepcopy
from hashlib import sha256
import hmac
import math
import queue
import secrets
import threading
import time


_ERRORS = frozenset("""
invalid_body invalid_size invalid_protection unsupported_entry_mode catalog_changed
config_version_changed opening_in_progress manual_open_disabled live_required opening_paused
engine_halted engine_halting engine_shutting_down risk_stopped stop_locked flatten_pending
position_mismatch base_occupied position_limit manual_position_limit leg_notional_limit
total_notional_limit margin_insufficient margin_unverified market_unavailable mapping_unconfirmed
mapping_ratio_mismatch category_forbidden external_contract_forbidden dex_disabled
instrument_cooldown oi_fraction_exceeded book_stale book_skew lighter_ws_unavailable
depth_insufficient price_grid_invalid spread_below_min fees_unavailable fx_unavailable
funding_unknown_or_near funding_blacklist snapshot_pending release_rejected busy
""".split())


class BusyError(RuntimeError):
    pass


class QuoteCache:
    def __init__(self, max_entries=32, ttl_seconds=15.0):
        if max_entries < 1 or not math.isfinite(ttl_seconds) or ttl_seconds <= 0:
            raise ValueError('invalid_cache_limits')
        self.lock = threading.Lock()
        self.max_entries = max_entries
        self.ttl_seconds = ttl_seconds
        self._records = OrderedDict()

    def _lookup(self, request_id, now):
        row = self._records.get(request_id)
        if (row and row['state'] in ('READY', 'PREFLIGHTING')
                and int(now * 1000) >= row['expires_ms']):
            row.update(state='EXPIRED', error_code='quote_expired', plan=None, preview=None)
        return row

    def reserve_preflight(self, request_id, now, *, actor_scope_hash=None, session_binding_hash=None,
                          boot_id=None, body_sha256=None):
        token = secrets.token_urlsafe(32)
        row = dict(client_request_id=request_id, preflight_id=secrets.token_hex(16),
                   token_hash=sha256(token.encode()).hexdigest(), actor_scope_hash=actor_scope_hash,
                   session_binding_hash=session_binding_hash, boot_id=boot_id, body_sha256=body_sha256,
                   state='PREFLIGHTING', consumed=False, expires_ms=int((now+self.ttl_seconds)*1000))
        with self.lock:
            if request_id in self._records:
                raise ValueError('idempotency_conflict')
            if len(self._records) >= self.max_entries:
                victim = next((k for k in self._records
                               if self._lookup(k, now)['state'] != 'PREFLIGHTING'), None)
                if victim is None:
                    raise BusyError('busy')
                del self._records[victim]
            self._records[request_id] = row
            return token, deepcopy(row)

    def get_snapshot(self, request_id, now):
        with self.lock:
            row = self._lookup(request_id, now)
            if row:
                self._records.move_to_end(request_id)
            return deepcopy(row)

    def _finish(self, request_id, now, preflight_id, **changes):
        with self.lock:
            row = self._lookup(request_id, now)
            if not row or row['state'] != 'PREFLIGHTING':
                return False
            if preflight_id is not None and row['preflight_id'] != preflight_id:
                return False
            row.update(changes)
            return True

    def complete_preflight(self, request_id, result, now, *, preflight_id=None, expires_ms=None):
        fields = {k: deepcopy(result[k]) for k in
                  ('plan', 'quote_hash', 'preview', 'required_acks', 'warning_codes') if k in result}
        if expires_ms is None and isinstance(result, dict) and result.get('expires_ms') is not None:
            expires_ms = result['expires_ms']
        with self.lock:
            row = self._lookup(request_id, now)
            if not row or row['state'] != 'PREFLIGHTING':
                return False
            if preflight_id is not None and row['preflight_id'] != preflight_id:
                return False
            if expires_ms is not None:
                row['expires_ms'] = min(row['expires_ms'], int(expires_ms))
            row.update(state='READY', **fields)
            return True

    def fail_preflight(self, request_id, error_code, now, *, preflight_id=None):
        code = error_code if error_code in _ERRORS else 'temporarily_unavailable'
        return self._finish(request_id, now, preflight_id, state='REJECTED', error_code=code)

    def mark_consumed(self, request_id):
        # The durable UNIQUE(preflight_id) transaction checks expiration first.
        with self.lock:
            row = self._records.get(request_id)
            if not row or row['state'] != 'READY' or row['consumed']:
                return False
            row.update(consumed=True, state='CONSUMED')
            return True

    @staticmethod
    def verify_token(record, raw_token):
        return (isinstance(raw_token, str) and isinstance(record, dict)
                and hmac.compare_digest(record['token_hash'], sha256(raw_token.encode()).hexdigest())
                and not record['consumed'] and record['state'] not in ('EXPIRED', 'REJECTED'))


class ManualQuoteWorker:
    def __init__(self, cache, compute_fn, *, max_queue=2, clock=time.time):
        if max_queue < 1:
            raise ValueError('invalid_queue_size')
        self.cache, self.compute_fn, self.clock = cache, compute_fn, clock
        self._queue = queue.Queue(maxsize=max_queue)
        self._submit_lock = threading.Lock()
        self._closing = threading.Event()
        self._thread = threading.Thread(target=self._run, name='manual-quote', daemon=True)
        self._thread.start()

    def submit(self, request_id, payload, **bindings):
        with self._submit_lock:
            if self._closing.is_set() or self._queue.full():
                raise BusyError('busy')
            job = deepcopy(payload)
            token, row = self.cache.reserve_preflight(request_id, self.clock(), **bindings)
            self._queue.put_nowait((request_id, row['preflight_id'], job))
            return token, row

    def _run(self):
        while not self._closing.is_set() or not self._queue.empty():
            try:
                key, pid, payload = self._queue.get(timeout=.05)
            except queue.Empty:
                continue
            try:
                row = self.cache.get_snapshot(key, self.clock())
                if row and row['preflight_id'] == pid and row['state'] == 'PREFLIGHTING':
                    result = self.compute_fn(payload)
                    self.cache.complete_preflight(key, result, self.clock(), preflight_id=pid)
            except Exception as exc:
                code = str(exc) if isinstance(exc, ValueError) else None
                self.cache.fail_preflight(key, code, self.clock(), preflight_id=pid)
            finally:
                self._queue.task_done()

    def stop(self, timeout=2.0):
        with self._submit_lock:
            self._closing.set()
        self._thread.join(timeout)
