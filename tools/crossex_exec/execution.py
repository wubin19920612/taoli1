"""Durable IOC lifecycle. Unknown outcomes are never automatically re-submitted."""
import threading
import time
from copy import deepcopy
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager, nullcontext
from itertools import chain
from tools.fill_sim.core import dec
from ._parse import NONTERMINAL, fast_clean_txn_probes_enabled, ioc_send_shrink_enabled, send_latency_trim_enabled
from .adapters import _extract_venue_rejection, validate_intent
from .transport import APIError, Transport, try_reserve_batch
from .stops import StopLocks
from .storage import matches_order
from .external import ExternalRegistry
from .rejection import zero_rejection, legacy_rejection, legacy_rejection_terminal_time


def _safe_order_reason(error, default='unknown'):
    text = getattr(error, 'reason', None)
    if text is None and isinstance(error, ValueError) and len(error.args) == 1 and type(error.args[0]) is str:
        text = error.args[0]
    if isinstance(text, str) and 1 <= len(text) <= 64 and text.isascii() and all(c.isalnum() or c == '_' for c in text):
        return text
    return default


CANCEL_UNKNOWN_THROTTLE_SECONDS = 300.0


class Executor:
    def __init__(self, store, adapters, *, live=False, poll_interval=.2, confirm_timeout=10, can_open=lambda: True, check_order=None, check_pair=None, check_release=None, alert=None, clock=time.time):
        self.store,self.adapters,self.live=store,adapters,live
        self.external=ExternalRegistry(store,clock)
        self.poll_interval,self.confirm_timeout=poll_interval,confirm_timeout
        self.can_open=can_open
        self.batch_can_open = None
        self.check_order=check_order
        self.check_pair,self.clock=check_pair,clock
        self.check_release=check_release
        self.alert=alert or StopLocks(store).add
        self.locks,self.lock= {},threading.RLock()
        self.checked_pair_gate = self.checked_release_gate = self.checked_order_gate = None
        self.batch_sent = lambda: False
        self.pair_risk_journal = None
        self.pair_read_ctx = None
        self.pair_pool = None
        self.pending_writes={}
        self.owned={}
        self.last_pair_timing = None
        self._active_pair_timing = None
        self._cancel_unknown_state = {}
        self._pending_pair_resize = None
        self._active_pair_shrink = None
        self._pending_pair_update = None
        self._defer_pair_write = False

    def order(self,cid):
        with self.lock:
            return deepcopy(self.pending_writes[cid][0]) if cid in self.pending_writes else self.store.order(cid)

    def iter_orders(self, **filters):
        with self.lock:
            pending={cid:deepcopy(row) for cid,(row,_) in self.pending_writes.items()}
        for row in self.store.iter_orders(**filters):
            if row['cid'] not in pending:
                yield row
        for row in pending.values():
            if matches_order(row, **filters):
                yield row

    def orders(self, **filters):
        return list(self.iter_orders(**filters))

    @contextmanager
    def ownership(self, intents):
        with self.lock:
            for i in intents:
                self.owned[i['cid']]=self.owned.get(i['cid'],0)+1
        try:
            yield
        finally:
            with self.lock:
                for i in intents:
                    cid=i['cid']
                    self.owned[cid]-=1
                    if not self.owned[cid]:
                        del self.owned[cid]
                        self.locks.pop(cid,None)

    def save(self,order,kind=None):
        """Retain observations before attempting I/O; retries never resend orders."""
        with self.lock:
            self.pending_writes[order['cid']]=(deepcopy(order),kind)
            try:
                self.store.save_order(order,kind)
            except Exception:
                return False
            self.pending_writes.pop(order['cid'],None)
            if order.get('state') not in NONTERMINAL:
                self._cancel_unknown_state.pop(order['cid'], None)
            return True

    def flush(self):
        with self.lock:
            for order,kind in list(self.pending_writes.values()):
                self.save(order,kind)

    def adapter(self,i):
        return self.adapters['bitget' if i['instrument']['market']['exchange']=='bitget' else 'crossex']

    def execute_pair(self, intents):
        with self.ownership(intents):
            return self._execute_pair(intents)

    @staticmethod
    def _assert_same_intent(existing, i):
        fields = ('pair_id', 'leg', 'instrument', 'side', 'position_side', 'price',
                  'reduce_only', 'role')
        qty_ok = existing.get('quantity') == i.get('quantity')
        if not qty_ok and ioc_send_shrink_enabled():
            try:
                if (existing.get('state') not in (None, 'INTENT')
                        and existing.get('intent_quantity') == i.get('quantity')
                        and 0 < dec(existing['quantity']) < dec(i['quantity'])):
                    qty_ok = True
            except (KeyError, TypeError, ValueError, ArithmeticError):
                qty_ok = False
        if (not qty_ok
                or any(existing.get(k) != i.get(k) for k in fields)
                or existing.get('time_in_force', 'IOC') != i.get('time_in_force', 'IOC')
                or bool(existing.get('close_position_api')) != bool(i.get('close_position_api'))):
            raise ValueError('cid_intent_mismatch')

    def _execute_pair(self, intents):
        t0 = time.monotonic()
        timing = {}
        rebuilds_start = getattr(self.store, '_orders_cache_rebuilds', 0)
        # Validation, CID idempotency check, and BOTH intent records/events are one atomic preparation.
        with self.lock:
            fresh=[]
            seen={}
            for i in intents:
                cid = i['cid']
                if cid in seen:
                    self._assert_same_intent(seen[cid], i)
                existing = self.order(cid)
                if existing is not None:
                    self._assert_same_intent(existing, i)
                self.external.check_order(i)
                validate_intent(i)
                seen[cid] = i
                if existing is None:
                    fresh.append(dict(i,state='INTENT',filled='0',oid=None,accounting_pending=True))
            if fresh:
                self.store.save_orders(fresh,'INTENT')
        if self.live and self.check_order and all(self.order(i['cid'])['state']=='INTENT' for i in intents):
            try:
                with (self.lock,
                      self.pair_risk_journal() if self.pair_risk_journal else nullcontext(),
                      self.pair_read_ctx() if self.pair_read_ctx else nullcontext()):
                    co_owner = getattr(self.check_order, '__self__', None)
                    if (self.checked_order_gate == self.check_order
                            and co_owner is not None
                            and hasattr(co_owner, '_check_orders_in_ro_snapshot')):
                        co_owner._check_orders_in_ro_snapshot(intents)
                    else:
                        for i in intents:
                            self.check_order(i)
            except Exception:
                results=[]
                for i in intents:
                    row=self.order(i['cid'])
                    row.update(state='UNSENT',accounting_pending=False,reason='pair_risk_admission')
                    self.save(row,'UNSENT')
                    results.append(row)
                return results
        timing['precheck_ms'] = round((time.monotonic() - t0) * 1000, 2)
        gate=None
        if self.live and intents and all(not i['reduce_only'] for i in intents):
            approved=threading.Event()
            pair_shrink_enabled = ioc_send_shrink_enabled()
            # Both transports first finish rate limiting and connection setup.
            # The barrier action makes ONE shared decision; neither sender may
            # independently invalidate only its own leg after this decision.
            def authorize():
                # One configuration decision spans review, durable SENT and release.
                # Management writers cannot split this batch between versions.
                # Match save/flush/recover: executor lock precedes journal lock.
                t_auth_enter = time.monotonic()
                timing['authorize_enter_ms'] = round((t_auth_enter - t0) * 1000, 2)
                with (self.lock, self.store.lock,
                      self.pair_read_ctx() if self.pair_read_ctx else nullcontext()):
                    t_auth_lock = time.monotonic()
                    timing['lock_wait_ms'] = round((t_auth_lock - t_auth_enter) * 1000, 2)
                    failure = None
                    self._pending_pair_resize = None
                    prev_pair_shrink = getattr(self, '_active_pair_shrink', None)
                    self._active_pair_shrink = pair_shrink_enabled
                    prev_pending_pair_update = getattr(self, '_pending_pair_update', None)
                    prev_defer_pair_write = getattr(self, '_defer_pair_write', False)
                    self._pending_pair_update = None
                    self._defer_pair_write = fast_clean_txn_probes_enabled() and bool(self.batch_sent())
                    pending_resize = None
                    pending_pair_update = None
                    eff = intents
                    try:
                        with self.store.transaction() if self.batch_sent() else nullcontext():
                            try:
                                for i in intents:
                                    self.external.check_order(i)
                                if self.check_order and (self.checked_order_gate != self.check_order
                                        or self.checked_pair_gate is None or self.check_pair != self.checked_pair_gate):
                                    for i in intents:
                                        self.check_order(i)
                                if self.check_pair:
                                    self.check_pair(intents)
                                cand_resize = self._pending_pair_resize
                                self._pending_pair_resize = None
                                cand_pair_update = self._pending_pair_update
                                self._pending_pair_update = None
                                if cand_resize is not None:
                                    valid_resize = (
                                        pair_shrink_enabled
                                        and bool(self.batch_sent())
                                        and isinstance(cand_resize, dict)
                                        and cand_resize.get('pair_id') == intents[0]['pair_id']
                                        and isinstance(cand_resize.get('pair'), dict)
                                        and isinstance(cand_resize.get('qty'), dict)
                                        and set(cand_resize['qty']) == {i['cid'] for i in intents}
                                    )
                                    if valid_resize:
                                        try:
                                            valid_resize = all(
                                                isinstance(cand_resize['qty'][i['cid']], str)
                                                and dec(cand_resize['qty'][i['cid']]).is_finite()
                                                and 0 < dec(cand_resize['qty'][i['cid']]) < dec(i['quantity'])
                                                for i in intents
                                            )
                                        except (KeyError, TypeError, ValueError, ArithmeticError):
                                            valid_resize = False
                                    if not valid_resize:
                                        raise ValueError('invalid_pair_resize')
                                    pending_resize = cand_resize
                                    eff = [
                                        dict(i, quantity=pending_resize['qty'][i['cid']],
                                             intent_quantity=i['quantity'])
                                        for i in intents
                                    ]
                                elif cand_pair_update is not None:
                                    if not (self._defer_pair_write
                                            and isinstance(cand_pair_update, dict)
                                            and cand_pair_update.get('id') == intents[0]['pair_id']):
                                        raise ValueError('invalid_pair_update')
                                    pending_pair_update = cand_pair_update
                                if not (self.batch_can_open(eff) if self.batch_can_open else self.can_open()):
                                    raise APIError('rejected')
                            except Exception as error:
                                # Commit preflight stop locks. A failed SENT insert always rolls back both legs.
                                pending_resize = None
                                pending_pair_update = None
                                eff = intents
                                failure = error
                            timing['check_pair_ms'] = round((time.monotonic() - t_auth_lock) * 1000, 2)
                            if failure is None:
                                sent_at = self.clock() * 1000
                                if pending_resize is not None:
                                    self.store.pair(pending_resize['pair'])
                                    sent_rows = [
                                        dict(self.order(i['cid']),
                                             quantity=pending_resize['qty'][i['cid']],
                                             intent_quantity=i['quantity'],
                                             state='SENT', sent_persisted_ms=sent_at)
                                        for i in intents
                                    ]
                                else:
                                    if pending_pair_update is not None:
                                        self.store.pair(pending_pair_update)
                                    sent_rows = [dict(self.order(i['cid']), state='SENT', sent_persisted_ms=sent_at)
                                                 for i in intents]
                                self.store.save_orders(sent_rows, 'SENT')
                        if failure is None and pending_resize is not None:
                            timing['send_shrink'] = {
                                'from': pending_resize['orig_qty'],
                                'to': pending_resize['new_qty'],
                            }
                        timing['sent_commit_ms'] = round((time.monotonic() - t_auth_lock) * 1000, 2)
                        if failure is not None:
                            raise failure
                        committed_ms = self.clock() * 1000
                        t_rel_start = time.monotonic()
                        # FULL commits may take longer than the entire book-age budget.
                        # No sender is released until BOTH durable writes and the final
                        # shared hard-risk/age checks succeed. No retry after this point.
                        fallback_order = bool(
                            self.check_order and (
                                self.checked_order_gate != self.check_order
                                or self.checked_release_gate is None
                                or self.check_release != self.checked_release_gate
                            )
                        )
                        if self.check_release:
                            prev_timing = getattr(self, '_active_pair_timing', None)
                            self._active_pair_timing = timing
                            try:
                                self.check_release(eff)
                                if fallback_order:
                                    t_before = self.clock()
                                    for i in eff:
                                        self.check_order(i)
                                    # 无论时钟是否推进，fallback check_order 都可能写入停机/平仓状态或拉长发单窗口，
                                    # 放行前必须复检最终放行门禁（若 check_release 被观测包装且时钟未动则直调原门禁避免重复计数）。
                                    if (self.checked_release_gate is not None
                                            and self.check_release != self.checked_release_gate):
                                        self.checked_release_gate(eff)
                                        if self.clock() != t_before:
                                            self.check_release(eff)
                                    else:
                                        self.check_release(eff)
                            finally:
                                self._active_pair_timing = prev_timing
                        else:
                            if fallback_order:
                                for i in eff:
                                    self.check_order(i)
                            if not self.can_open():
                                raise APIError('rejected')
                        timing['release_ms'] = round((time.monotonic() - t_rel_start) * 1000, 2)
                        released_ms = self.clock() * 1000
                        gate.sent_rows = {row['cid']: dict(row, sent_committed_ms=committed_ms, released_ms=released_ms)
                                          for row in sent_rows}
                        approved.set()
                    finally:
                        self._pending_pair_resize = None
                        self._active_pair_shrink = prev_pair_shrink
                        self._pending_pair_update = prev_pending_pair_update
                        self._defer_pair_write = prev_defer_pair_write
            gate=threading.Barrier(len(intents),action=authorize,timeout=max(3,self.confirm_timeout))
            gate.approved=approved
            gate.shrink_enabled=pair_shrink_enabled
        with ExitStack() as cleanup:
            pool = self.pair_pool if gate else None
            if pool is None:
                pool = cleanup.enter_context(ThreadPoolExecutor(max_workers=2, thread_name_prefix='ioc'))
            if gate and len(intents) == 2 and all(self.order(i['cid'])['state'] == 'INTENT' for i in intents):
                routes = [(getattr(self.adapter(i), 'http', None), 'write') for i in intents]
                if all(issubclass(type(http), Transport) for http, _ in routes):
                    try:
                        leases = try_reserve_batch(routes, cleanup=cleanup)
                    except APIError:
                        # 各腿仍由原有的 CID 锁和状态机处理，预留失败不能进入发单路径。
                        gate.abort()
                    else:
                        gate.leases = {i['cid']: lease for i, lease in zip(intents, leases)}
                        timing['leases_reused'] = [bool(getattr(l, 'reused', False)) for l in leases]
            if gate:
                timing['leases_ms'] = round((time.monotonic() - t0) * 1000, 2)
            if gate and hasattr(self.store, 'is_instrument_cooldown_blocked'):
                # 锁外预热/刷新冷却缓存（命中为 O(1)），避免双腿屏障事务内复查触发全量重放或冷启动误拒。
                self.store.is_instrument_cooldown_blocked((), 0.0, allow_replay=True)
            # Keep both peers adjacent on the reusable two-worker pool.
            with self.lock:
                jobs=[pool.submit(self.execute,i,send_gate=gate,defer_confirm=True) for i in intents]
            dispatched=[f.result() for f in jobs]
            if gate:
                timing['dispatch_ms'] = round((time.monotonic() - t0) * 1000, 2)
                if send_latency_trim_enabled():
                    timing['orders_cache_rebuilds'] = max(
                        0, getattr(self.store, '_orders_cache_rebuilds', 0) - rebuilds_start
                    )
                self.last_pair_timing = dict(pair_id=intents[0]['pair_id'], **timing)
            # Both admitted sends finish before a confirmation failure can latch
            # unknown_order. A slow dispatch must not race its peer's recovery.
            jobs=[pool.submit(self.confirm,i) if i['state'] in NONTERMINAL else None for i in dispatched]
            final = [job.result() if job else i for i,job in zip(dispatched,jobs)]
            if gate:
                try:
                    self.store.event('PAIR_SEND_TIMING', self.last_pair_timing)
                except Exception:
                    pass
            return final

    def prepare(self,i):
        with self.lock:
            existing=self.order(i['cid'])
            if existing is not None:
                self._assert_same_intent(existing, i)
            self.external.check_order(i)
            validate_intent(i)
            if existing is None:
                i=dict(i,state='INTENT',filled='0',oid=None,accounting_pending=True)
                self.store.save_order(i,'INTENT')
                return i
            return existing

    def execute(self,intent,*,send_gate=None,defer_confirm=False):
        with self.ownership([intent]):
            return self._execute(intent,send_gate=send_gate,defer_confirm=defer_confirm)

    def execute_maker_open(self, intent, *, authorize_send):
        with self.ownership([intent]):
            return self._execute(dict(intent, time_in_force='POC'), authorize_send=authorize_send, defer_confirm=True)

    def execute_reserved_hedge(self, intent, *, authorize_send):
        with self.ownership([intent]):
            return self._execute(dict(intent, time_in_force='IOC'), authorize_send=authorize_send, defer_confirm=True)

    def _execute(self,intent,*,send_gate=None,defer_confirm=False,authorize_send=None):
        with self.lock:
            mutex=self.locks.setdefault(intent['cid'],threading.Lock())
        with mutex:
            i=self.prepare(intent)
            if i['state'] in ('TERMINAL','REJECTED','SHADOW','UNSENT'):
                if send_gate and not send_gate.approved.is_set():
                    send_gate.abort()
                return i
            if not self.live:
                if i['state']!='INTENT':
                    # A prior live attempt cannot become a shadow success after restart.
                    return i if defer_confirm else self.confirm(i)
                i.update(state='SHADOW',accounting_pending=False)
                self.save(i,'SHADOW')
                return i
            if i['state']!='INTENT':
                if send_gate and not send_gate.approved.is_set():
                    send_gate.abort()
                return i if defer_confirm else self.confirm(i)
            adapter=self.adapter(i)
            def sent():
                if authorize_send is not None:
                    with self.lock, self.store.lock:
                        self.external.check_order(i)
                        release = authorize_send(i)
                        row = dict(i, state='SENT', sent_persisted_ms=self.clock()*1000)
                        self.store.save_order(row, 'SENT')
                        if release is not None:
                            release()
                        i.update(row)
                    return
                if send_gate:
                    send_gate.wait()
                    # The barrier action already committed both records. Only
                    # in-memory work is allowed between release and transport.
                    i.update(send_gate.sent_rows[i['cid']])
                    return
                else:
                    self.external.check_order(i)
                    if self.check_order:
                        self.check_order(i)
                    if not i['reduce_only']:
                        if self.check_pair:
                            self.check_pair([i])
                        if not self.can_open():
                            raise APIError('rejected')
                sent_row=dict(i,state='SENT',sent_persisted_ms=self.clock()*1000)
                # Write-ahead is mandatory BEFORE transport may send. If it fails,
                # i remains INTENT and is safely retired as UNSENT by the handler.
                self.store.save_order(sent_row,'SENT')
                i.update(sent_row)
            def on_send():
                # Memory only, immediately before writing the signed request.
                # Missing observations (including a crash) remain unknown.
                i['sent_ms']=self.clock()*1000
            sent.on_send=on_send
            sent.shrink_enabled = bool(getattr(send_gate, 'shrink_enabled', False)) if send_gate is not None else False
            try:
                if self.check_order and not send_gate and authorize_send is None:
                    self.check_order(i)  # known breaches never reach adapter.place
                if send_gate and send_gate.broken:
                    raise APIError('unknown')
                lease = getattr(send_gate, 'leases', {}).get(i['cid'])
                oid=adapter.place(i,before_send=sent, **({'lease': lease} if lease is not None else {}))
                i.update(oid=oid,state='ACK',ack_ms=self.clock()*1000)
                self.save(i,'ACK')
            except Exception as error:
                if send_gate and not send_gate.approved.is_set():
                    send_gate.abort()
                kind=error.kind if isinstance(error,APIError) else 'unknown'
                if i['state']=='INTENT':
                    reason = kind if isinstance(error, APIError) else (
                        _safe_order_reason(error, kind) if authorize_send is not None else kind)
                    i.update(state='UNSENT',accounting_pending=False,reason=reason)
                    self.save(i,'UNSENT')
                    return i
                if kind=='rejected':
                    i.update(state='REJECTED',terminal_ms=self.clock()*1000,accounting_pending=False,reason=kind)
                    i=zero_rejection(i,'placement_rejection')
                    if i.get('time_in_force') in ('POC', 'post_only') and (getattr(error, 'post_only_cancelled', False)
                            or getattr(error, 'api_code', None) == 'POC'):
                        i['post_only_cancelled'] = True
                    else:
                        raw_code = getattr(error, 'venue_reject_code', None) or getattr(error, 'api_code', None)
                        if isinstance(raw_code, str) and raw_code.strip():
                            cleaned_code, _ = _extract_venue_rejection({'code': raw_code})
                            if cleaned_code is not None:
                                i['venue_reject_code'] = cleaned_code
                    self.save(i,'REJECTED')
                    return i
                raw_code = getattr(error, 'venue_reject_code', None) or getattr(error, 'api_code', None)
                if isinstance(raw_code, str) and raw_code.strip():
                    cleaned_code, _ = _extract_venue_rejection({'code': raw_code})
                    if cleaned_code is not None:
                        i['venue_reject_code'] = cleaned_code
                i.update(state='UNKNOWN',reason=kind)
                self.save(i,'UNKNOWN')
            return i if defer_confirm else self.confirm(i)

    def poll_order_once(self, order_or_cid, *, deadline_seconds=1.2):
        cid = order_or_cid['cid'] if isinstance(order_or_cid, dict) else order_or_cid
        with self.ownership([{'cid': cid}]):
            with self.lock:
                mutex = self.locks.setdefault(cid, threading.Lock())
            with mutex:
                row = self.order(cid)
                if row['state'] not in NONTERMINAL:
                    return row
                status = self.adapter(row).detail(row, deadline=time.monotonic()+deadline_seconds)
                previous, filled = dec(row.get('filled', 0)), dec(status['filled'])
                if filled < previous:
                    row.update(state='UNKNOWN', reason='invalid_response')
                    self.save(row, 'UNKNOWN')
                    raise APIError('invalid_response')
                if filled > previous:
                    if previous and row.get('fill_observed_at') is not None and row.get('role') in ('maker_open', 'hedge_open'):
                        row.setdefault('prior_fill_observations', []).append([row['fill_observed_at'], str(previous)])
                    row['fill_observed_at'] = self.clock()
                    row['average_price'] = status.get('average_price')
                row.update({key: status[key] for key in ('oid', 'venue_state', 'filled', 'rejected',
                           'post_only_cancelled', 'average_price', 'venue_reject_code', 'venue_reject_reason')
                           if status.get(key) is not None})
                if status['terminal']:
                    row.update(state='TERMINAL', terminal_ms=self.clock()*1000, accounting_pending=True)
                    self.save(row, 'TERMINAL')
                    return row if filled else self.account(row)
                self.save(row)
                return row

    def confirm(self,i,*,defer_account=False):
        adapter=self.adapter(i)
        deadline=time.monotonic()+self.confirm_timeout
        while time.monotonic()<deadline:
            try:
                status=adapter.detail(i,deadline=deadline)
                managed = defer_account or i.get('role') in ('maker_open','hedge_open')
                if managed and dec(status['filled']) < dec(i.get('filled',0)):
                    raise APIError('invalid_response')
                if not i.get('oid'):
                    i.update(oid=status['oid'],state='ACK',ack_ms=self.clock()*1000)
                    self.save(i,'ACK')
                if dec(status['filled'])>dec(i.get('filled',0)):
                    i['fill_observed_at']=self.clock()
                    if managed:
                        i['average_price'] = status.get('average_price')
                i.update(venue_state=status['venue_state'],filled=status['filled'],rejected=status['rejected'])
                if status.get('post_only_cancelled'):
                    i['post_only_cancelled'] = True
                for diag_key in ('venue_reject_code', 'venue_reject_reason'):
                    if status.get(diag_key) is not None:
                        i[diag_key] = status[diag_key]
                # Persist partial/late fill observation even if confirmation times out.
                self.save(i)
                if status.get('average_price') is not None:
                    i['average_price']=status['average_price']
                if status['terminal']:
                    i.update(state='TERMINAL',terminal_ms=self.clock()*1000)
                    self.save(i,'TERMINAL')
                    return i if defer_account and dec(i['filled']) else self.account(i)
            except Exception:
                pass
            time.sleep(min(self.poll_interval,max(0,deadline-time.monotonic())))
        i.update(state='UNKNOWN',reason='confirmation_deadline')
        self.save(i,'UNKNOWN')
        self.alert('unknown_order')
        return i

    def account(self,i):
        if dec(i['filled'])==0:
            i.update(vwap=None,fee='0',fill_ms=None,trade_ids=[],accounting_pending=False)
        else:
            try:
                i.update(self.adapter(i).fills(i))
                if i.get('accounting_pending'):
                    self.alert('fills_pending')
            except Exception as err:
                partial = getattr(err, 'partial_fills', None)
                if isinstance(partial, dict):
                    i.update(partial)
                i['accounting_pending']=True
                self.alert('fills_pending')
        self.save(i,'FILLS' if not i['accounting_pending'] else 'FILLS_PENDING')
        return i

    def clear_cancel_unknown(self, cid):
        with self.lock:
            self._cancel_unknown_state.pop(cid, None)

    def record_cancel_unknown(self, cid, error=None, *, throttle_seconds=CANCEL_UNKNOWN_THROTTLE_SECONDS):
        """按 (cid, kind, api_code, http_status) 节流去重 CANCEL_UNKNOWN 事件，避免 RECOVERY 死循环刷爆 SQLite。"""
        kind = error.kind if isinstance(error, APIError) else 'unknown'
        api_code = error.api_code if isinstance(error, APIError) else None
        http_status = error.http_status if isinstance(error, APIError) else None
        sig = (kind, api_code, http_status)
        with self.lock:
            now = self.clock()
            prev = self._cancel_unknown_state.get(cid)
            should_emit = (
                prev is None
                or throttle_seconds <= 0
                or prev['sig'] != sig
                or now < prev['last_logged_at']
                or now - prev['last_logged_at'] >= throttle_seconds
            )
            if not should_emit:
                prev['suppressed'] += 1
                return False
            suppressed = prev['suppressed'] if prev is not None else 0
            payload = dict(kind=kind)
            if api_code is not None:
                payload['api_code'] = api_code
            if http_status is not None:
                payload['http_status'] = http_status
            if suppressed:
                payload['suppressed'] = suppressed
            self.store.event('CANCEL_UNKNOWN', payload, cid=cid)
            if cid not in self._cancel_unknown_state and len(self._cancel_unknown_state) >= 256:
                self._cancel_unknown_state.pop(next(iter(self._cancel_unknown_state)), None)
            self._cancel_unknown_state[cid] = dict(sig=sig, last_logged_at=now, suppressed=0)
            return True

    def cancel(self,i,*,defer_account=False):
        if not self.live:
            return
        try:
            self.adapter(i).cancel(i)
        except Exception as error:
            self.record_cancel_unknown(i['cid'], error)
        # Cancellation ACK is not a terminal fill confirmation.
        return self.confirm(i,defer_account=defer_account)

    def recover(self,*,startup=True,pair_id=None,skip_cids=frozenset(),managed_pair_id=None,retry_accounting=True):
        self.flush()
        for row in self.iter_orders(pair_id=pair_id,states=('REJECTED',)):
            needs_fee = row.get('fee') is None
            needs_terminal_ms = row.get('terminal_ms') is None
            if not needs_fee and not needs_terminal_ms:
                continue
            with self.lock, self.store.transaction():
                if row['cid'] in self.owned or self.order(row['cid'])!=row:
                    continue
                if needs_fee:
                    repaired = legacy_rejection(self.store, row)
                    event_kind = 'REJECTION_ACCOUNTING_RECOVERED'
                else:
                    repaired = legacy_rejection_terminal_time(self.store, row)
                    event_kind = 'REJECTION_TERMINAL_TIME_RECOVERED'
                if repaired is not None:
                    # Keep the original rejection event. Repair and audit commit
                    # atomically and a failed commit leaves the old proof invalid.
                    self.store.save_order(repaired, event_kind)
        for i in chain(self.iter_orders(pair_id=pair_id, states=(*NONTERMINAL,'INTENT')),
                       self.iter_orders(pair_id=pair_id, states=('TERMINAL',), accounting_pending=True) if retry_accounting else ()):
            with self.lock:
                if managed_pair_id is not None and i['pair_id'] == managed_pair_id:
                    continue
                if (not startup and pair_id is None and i['cid'] in skip_cids
                        and self.store.meta('state') not in ('HALTING','HALTED') and not self.store.meta('flatten_requested')):
                    continue
                # Do not retire a legitimate INTENT waiting at transport/barrier.
                # A durable SENT/UNKNOWN without an owner is ALWAYS reconciled.
                if i['cid'] in self.owned:
                    continue
                i=self.order(i['cid'])
                if i['state']=='INTENT':
                    i.update(state='UNSENT',accounting_pending=False,
                             reason='restart_before_send' if startup else 'orphan_before_send')
                    self.save(i,'UNSENT')
                    continue
            if i['state'] in NONTERMINAL:
                if self.live and i.get('time_in_force') == 'POC':
                    self.cancel(i,defer_account=not retry_accounting)
                    continue
                i=self.confirm(i,defer_account=not retry_accounting)
                if i['state'] in NONTERMINAL and self.live:
                    self.cancel(i,defer_account=not retry_accounting)
            elif i['state']=='TERMINAL' and i.get('accounting_pending'):
                self.account(i)
        self.flush()
