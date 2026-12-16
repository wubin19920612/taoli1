"""受审计的 oid=null UNKNOWN 幽灵单收口：仅停服只读多维交易所实证后原子收敛。"""
from copy import deepcopy
import time
from urllib.parse import quote

from tools.fill_sim.core import dec
from ._parse import NONTERMINAL, strict_json_loads, strict_pos_float
from .adapters import identifier
from .external import ExternalRegistry, ExternalUnverifiable
from .ownership import ProgramOwnership, journal_positions
from .policy import Instrument
from .transport import APIError


MIN_RETIRE_AGE_SECONDS = 60.0
MAX_RETIRE_AGE_SECONDS = 89 * 86400.0
VERIFY_WINDOW_START_PAD_MS = 60_000
VERIFY_WINDOW_END_PAD_MS = 1_000
MAX_SNAPSHOT_AGE_SECONDS = 10.0
MAX_VERIFY_DURATION_SECONDS = 25.0

RETIRE_REFUSALS = frozenset((
    'invalid_admin_reason',
    'invalid_order_id',
    'invalid_risk_scope',
    'cid_confirmation',
    'retire_requires_stopped_service',
    'retire_requires_readonly_transport',
    'database_not_found',
    'order_not_found',
    'order_not_unknown',
    'order_has_exchange_oid',
    'order_has_fill_evidence',
    'order_audit_invalid',
    'order_too_recent',
    'order_outside_history_window',
    'close_position_api_unsupported',
    'exchange_verification_unavailable',
    'remote_order_exists',
    'remote_open_orders',
    'remote_unmatched_order',
    'remote_fill_found',
    'remote_positions',
    'account_snapshot_stale',
    'order_changed_during_verification',
    'pair_changed_during_verification',
))


def _has_fill_or_oid_evidence(row):
    if not isinstance(row, dict):
        return True
    if row.get('oid') is not None:
        return True
    try:
        if dec(row.get('filled', 0)) != 0:
            return True
    except (ValueError, TypeError, ArithmeticError):
        return True
    if (row.get('vwap') is not None
            or row.get('fill_ms') is not None
            or bool(row.get('trade_ids'))
            or bool(row.get('fills_detail'))
            or row.get('fill_observed_at') is not None
            or row.get('prior_fill_observations') is not None):
        return True
    fee = row.get('fee')
    if fee is not None:
        try:
            if dec(fee) != 0:
                return True
        except (ValueError, TypeError, ArithmeticError):
            return True
    return False


def _order_route_and_symbol(row):
    try:
        inst = row['instrument']
        symbol = identifier(inst['symbol'])
        exchange = inst['market']['exchange']
        if not isinstance(exchange, str) or not exchange:
            raise ValueError('order_audit_invalid')
        route = 'bitget' if exchange == 'bitget' else 'crossex'
        return route, symbol
    except (KeyError, TypeError, ValueError):
        raise ValueError('order_audit_invalid') from None


class UnknownOrderAdmin:
    """停服独占锁下对 oid=null 且多维实证不存在的 UNKNOWN 订单执行受审计零成交收口。"""

    def __init__(self, store, accounts, *, clock=time.time, scope='program'):
        if scope not in ('program', 'dedicated_account'):
            raise ValueError('invalid_risk_scope')
        self.store = store
        self.accounts = accounts
        self.clock = clock
        self.program_scope = scope == 'program' or bool(store.meta('external_contracts', {}))

    def _order_events_excluding_cancel_noise(self, cid):
        if not hasattr(self.store, 'order_events'):
            raise ValueError('order_audit_invalid')
        try:
            return self.store.order_events(cid, exclude_kinds=('CANCEL_UNKNOWN',))
        except TypeError:
            return [e for e in self.store.order_events(cid) if e.get('kind') != 'CANCEL_UNKNOWN']

    def _validate_local_order(self, cid, now):
        row = self.store.order(cid)
        if row is None:
            raise ValueError('order_not_found')
        if hasattr(self.store, 'raw_order'):
            raw = self.store.raw_order(cid)
            try:
                if not isinstance(raw, str) or strict_json_loads(raw) != row:
                    raise ValueError('order_audit_invalid')
            except (ValueError, TypeError, RecursionError):
                raise ValueError('order_audit_invalid') from None
        if row.get('state') != 'UNKNOWN':
            raise ValueError('order_not_unknown')
        if row.get('oid') is not None:
            raise ValueError('order_has_exchange_oid')
        if row.get('close_position_api') is True:
            raise ValueError('close_position_api_unsupported')
        if _has_fill_or_oid_evidence(row):
            raise ValueError('order_has_fill_evidence')
        route, symbol = _order_route_and_symbol(row)

        events = self._order_events_excluding_cancel_noise(cid)
        saw_sent = False
        saw_unknown = False
        for ev in events:
            if not isinstance(ev, dict):
                raise ValueError('order_audit_invalid')
            kind = ev.get('kind')
            if kind in ('ACK', 'TERMINAL', 'FILLS', 'FILLS_PENDING'):
                raise ValueError('order_has_fill_evidence')
            if kind not in ('INTENT', 'SENT', 'UNKNOWN'):
                raise ValueError('order_audit_invalid')
            try:
                val = strict_json_loads(ev['value'])
            except (KeyError, ValueError, TypeError, RecursionError):
                raise ValueError('order_audit_invalid') from None
            if (not isinstance(val, dict)
                    or val.get('cid') != cid
                    or val.get('pair_id') != row.get('pair_id')
                    or val.get('instrument') != row.get('instrument')):
                raise ValueError('order_audit_invalid')
            if _has_fill_or_oid_evidence(val):
                raise ValueError('order_has_fill_evidence')
            if kind == 'SENT':
                saw_sent = True
            elif kind == 'UNKNOWN':
                saw_unknown = True
        if not (saw_sent and saw_unknown):
            raise ValueError('order_audit_invalid')

        created_s = strict_pos_float(row.get('created_at'))
        if created_s is None:
            raise ValueError('order_audit_invalid')
        created_ms = created_s * 1000.0
        sent_raw = row.get('sent_ms') if row.get('sent_ms') is not None else row.get('sent_persisted_ms')
        if sent_raw is not None:
            sent_ms = strict_pos_float(sent_raw)
            if sent_ms is None:
                raise ValueError('order_audit_invalid')
        else:
            sent_ms = created_ms
        earliest_s = min(created_ms, sent_ms) / 1000.0
        latest_send_s = max(created_ms, sent_ms) / 1000.0
        if now < latest_send_s + MIN_RETIRE_AGE_SECONDS:
            raise ValueError('order_too_recent')
        if now - earliest_s > MAX_RETIRE_AGE_SECONDS:
            raise ValueError('order_outside_history_window')

        known_oids = set()
        for existing in self.store.iter_orders(exclude_states=('SHADOW', 'UNSENT')):
            oid = existing.get('oid')
            if not oid:
                continue
            try:
                ex_route, ex_sym = _order_route_and_symbol(existing)
            except ValueError:
                continue
            if ex_route == route and ex_sym == symbol:
                known_oids.add(str(oid))

        pair = self.store.get_pair(row['pair_id']) if row.get('pair_id') else None
        return row, pair, route, symbol, int(min(created_ms, sent_ms)), known_oids

    def _require_readonly_transports(self):
        for adapter in (self.accounts.cross, self.accounts.bitget):
            http = getattr(adapter, 'http', None)
            if getattr(http, 'live', False):
                raise ValueError('retire_requires_readonly_transport')

    def _verify_exchange_absence(self, cid, route, symbol, window_start_ms, window_end_ms, known_oids):
        # 维度 1：精确单笔查单必须返回明确的 not_found（如 Bitget UTA v3 25204）
        if route == 'bitget':
            try:
                self.accounts.bitget.http.request('GET', '/api/v3/trade/order-info', {'clientOid': cid})
            except APIError as err:
                if err.kind != 'not_found':
                    raise ValueError('exchange_verification_unavailable') from None
                not_found_code, not_found_status = err.api_code, err.http_status
            except Exception:
                raise ValueError('exchange_verification_unavailable') from None
            else:
                raise ValueError('remote_order_exists')
        else:
            try:
                self.accounts.cross.http.request('GET', '/api/v4/crossex/orders/' + quote(identifier(cid)))
            except APIError as err:
                if err.kind != 'not_found':
                    raise ValueError('exchange_verification_unavailable') from None
                not_found_code, not_found_status = err.api_code, err.http_status
            except Exception:
                raise ValueError('exchange_verification_unavailable') from None
            else:
                raise ValueError('remote_order_exists')

        # 维度 2：全量活动挂单不得存在同 cid 或同 symbol 挂单
        try:
            open_orders = (
                self.accounts.bitget.open_orders() if route == 'bitget'
                else self.accounts.cross.open_orders()
            )
        except Exception:
            raise ValueError('exchange_verification_unavailable') from None
        if not isinstance(open_orders, list):
            raise ValueError('exchange_verification_unavailable')
        cid_field = 'clientOid' if route == 'bitget' else 'text'
        for r in open_orders:
            if not isinstance(r, dict) or not isinstance(r.get('symbol'), str):
                raise ValueError('exchange_verification_unavailable')
            if r.get(cid_field) == cid or r.get('symbol') == symbol:
                raise ValueError('remote_open_orders')

        # 维度 3：全量时间窗历史订单不得匹配 cid，亦不得存在未知 orderId 的非零成交单
        try:
            hist_orders = (
                self.accounts.bitget.history_orders(window_start_ms, window_end_ms, symbol=symbol)
                if route == 'bitget'
                else self.accounts.cross.history_orders(window_start_ms, window_end_ms, symbol=symbol)
            )
        except Exception:
            raise ValueError('exchange_verification_unavailable') from None
        if not isinstance(hist_orders, list):
            raise ValueError('exchange_verification_unavailable')
        oid_field = 'orderId' if route == 'bitget' else 'order_id'
        qty_field = 'cumExecQty' if route == 'bitget' else 'executed_qty'
        for r in hist_orders:
            if not isinstance(r, dict) or r.get('symbol') != symbol:
                raise ValueError('exchange_verification_unavailable')
            raw_oid = r.get(oid_field)
            if not (isinstance(raw_oid, str) and raw_oid) and type(raw_oid) is not int:
                raise ValueError('exchange_verification_unavailable')
            if r.get(cid_field) == cid:
                raise ValueError('remote_order_exists')
            if qty_field not in r or r[qty_field] is None or isinstance(r[qty_field], bool):
                raise ValueError('exchange_verification_unavailable')
            try:
                filled_q = dec(r[qty_field])
            except (ValueError, TypeError, ArithmeticError):
                raise ValueError('exchange_verification_unavailable') from None
            if filled_q < 0:
                raise ValueError('exchange_verification_unavailable')
            if filled_q > 0 and str(raw_oid) not in known_oids:
                raise ValueError('remote_unmatched_order')

        # 维度 4：90 天留存成交明细（fills / history_trades）不得存在任何未知 orderId 成交
        try:
            fills = (
                self.accounts.bitget.symbol_fills(window_start_ms, window_end_ms, symbol=symbol)
                if route == 'bitget'
                else self.accounts.cross.history_trades(window_start_ms, window_end_ms, symbol=symbol)
            )
        except Exception:
            raise ValueError('exchange_verification_unavailable') from None
        if not isinstance(fills, list):
            raise ValueError('exchange_verification_unavailable')
        for r in fills:
            if not isinstance(r, dict) or r.get('symbol') != symbol:
                raise ValueError('exchange_verification_unavailable')
            raw_oid = r.get(oid_field)
            if not (isinstance(raw_oid, str) and raw_oid) and type(raw_oid) is not int:
                raise ValueError('exchange_verification_unavailable')
            if str(raw_oid) not in known_oids:
                raise ValueError('remote_fill_found')

        # 维度 5：新鲜双所实时持仓快照核对（同合约多空双侧均须与本地账本精确相等）
        try:
            snapshot = self.accounts.position_snapshot()
        except Exception:
            raise ValueError('exchange_verification_unavailable') from None
        if not isinstance(snapshot, dict) or not isinstance(snapshot.get('positions'), dict):
            raise ValueError('exchange_verification_unavailable')
        captured = strict_pos_float(snapshot.get('captured_at'))
        if captured is None or not 0 <= self.clock() - captured <= MAX_SNAPSHOT_AGE_SECONDS:
            raise ValueError('account_snapshot_stale')
        try:
            if self.program_scope:
                projection = ProgramOwnership(self.store, self.clock).split(snapshot, pnl=False)
            elif ExternalRegistry(self.store, self.clock).records():
                projection = ExternalRegistry(self.store, self.clock).split(snapshot, pnl=False)
            else:
                projection = snapshot
            local_pos = journal_positions(self.store)
        except (ExternalUnverifiable, ValueError, KeyError, TypeError, ArithmeticError):
            raise ValueError('exchange_verification_unavailable') from None
        if not isinstance(projection.get('positions'), dict):
            raise ValueError('exchange_verification_unavailable')
        for side_name in ('long', 'short'):
            pkey = f'{route}|{symbol}|{side_name}'
            try:
                obs_q = dec(projection['positions'].get(pkey, 0))
            except (ValueError, TypeError, ArithmeticError):
                raise ValueError('exchange_verification_unavailable') from None
            if obs_q != local_pos.get(pkey, dec(0)):
                raise ValueError('remote_positions')

        return dict(
            captured_at=captured,
            projection=projection,
            not_found_code=not_found_code,
            not_found_status=not_found_status,
            open_orders_checked=len(open_orders),
            history_orders_checked=len(hist_orders),
            fills_checked=len(fills),
        )

    def retire(self, *, cid, confirm, reason, source='cli'):
        if (source != 'cli'
                or not isinstance(reason, str) or not reason.strip()
                or len(reason) > 200 or not reason.isprintable()
                or any(ord(c) < 32 for c in reason)):
            raise ValueError('invalid_admin_reason')
        try:
            cid = identifier(cid)
        except ValueError:
            raise ValueError('invalid_order_id') from None
        if not isinstance(confirm, str) or confirm != cid:
            raise ValueError('cid_confirmation')
        self._require_readonly_transports()

        started = self.clock()
        with self.store.lock:
            row, pair, route, symbol, earliest_ms, known_oids = self._validate_local_order(cid, started)
            before_row = deepcopy(row)
            before_pair = deepcopy(pair)

        window_start_ms = max(0, earliest_ms - VERIFY_WINDOW_START_PAD_MS)
        window_end_ms = int(self.clock() * 1000) + VERIFY_WINDOW_END_PAD_MS
        if window_end_ms < window_start_ms:
            raise ValueError('order_audit_invalid')
        verified = self._verify_exchange_absence(
            cid, route, symbol, window_start_ms, window_end_ms, known_oids,
        )

        with self.store.lock:
            now = self.clock()
            captured = verified['captured_at']
            if (not 0 <= now - started <= MAX_VERIFY_DURATION_SECONDS
                    or not 0 <= now - captured <= MAX_SNAPSHOT_AGE_SECONDS):
                raise ValueError('account_snapshot_stale')
            current_row = self.store.order(cid)
            if current_row != before_row:
                raise ValueError('order_changed_during_verification')
            current_pair = self.store.get_pair(row['pair_id']) if row.get('pair_id') else None
            if current_pair != before_pair:
                raise ValueError('pair_changed_during_verification')

            proof = dict(
                source=source,
                reason=reason.strip(),
                verified_at=now,
                captured_at=captured,
                route=route,
                symbol=symbol,
                window_start_ms=window_start_ms,
                window_end_ms=window_end_ms,
                order_info_kind='not_found',
                order_info_api_code=verified['not_found_code'],
                order_info_http_status=verified['not_found_status'],
                open_orders_checked=verified['open_orders_checked'],
                history_orders_checked=verified['history_orders_checked'],
                fills_checked=verified['fills_checked'],
                known_oids_count=len(known_oids),
            )
            retired = dict(
                current_row,
                state='TERMINAL',
                filled='0',
                rejected=False,
                venue_state='VERIFIED_ABSENT',
                reason='verified_absent',
                vwap=None,
                fee='0',
                fill_ms=None,
                trade_ids=[],
                accounting_pending=False,
                terminal_ms=now * 1000.0,
                absence_proof=proof,
            )

            pair_closed = False
            unknown_order_lock_cleared = False
            projection = verified['projection']
            with self.store.transaction():
                if self.store.order(cid) != before_row:
                    raise ValueError('order_changed_during_verification')
                self.store.save_order(retired, 'UNKNOWN_ORDER_RETIRED')
                if current_pair is not None:
                    pair_orders = list(self.store.iter_orders(pair_id=current_pair['id']))
                    all_settled = all(
                        o.get('state') in ('TERMINAL', 'REJECTED', 'SHADOW', 'UNSENT')
                        and not o.get('accounting_pending')
                        for o in pair_orders
                    )
                    all_zero = all(dec(o.get('filled', 0)) == 0 for o in pair_orders)
                    pair_remote = []
                    for n, raw_inst in enumerate(current_pair.get('instruments', ())):
                        inst_n = Instrument.load(raw_inst)
                        r_n = 'bitget' if inst_n.market.exchange == 'bitget' else 'crossex'
                        k_n = f"{r_n}|{inst_n.symbol}|{'long' if n == 0 else 'short'}"
                        pair_remote.append(dec(projection['positions'].get(k_n, 0)) * inst_n.multiplier)
                    if all_settled and all_zero and len(pair_remote) == 2 and not any(pair_remote):
                        current_pair.update(
                            state='CLOSED',
                            remaining=['0', '0'],
                            remote_remaining=['0', '0'],
                            remote_captured_at=captured,
                            remote_pending=False,
                            accounting_pending=False,
                            net_usd='0',
                            funding_known=True,
                            closed_at=current_pair.get('closed_at', now),
                        )
                        if current_pair.get('entry_mode') == 'maker_taker':
                            current_pair['maker_phase'] = 'DONE'
                            current_pair['M_final'] = '0'
                            current_pair['H_filled'] = current_pair.get('H_filled', '0')
                            current_pair['exit_reason'] = (
                                current_pair.get('exit_reason')
                                or current_pair.get('cancel_reason')
                                or 'maker_unfilled'
                            )
                        else:
                            current_pair['exit_reason'] = current_pair.get('exit_reason') or 'unknown_order'
                        for field in (
                            'pending_hedge_cid', 'pending_hedge_deadline',
                            'pending_reduce_cid', 'pending_reduce_deadline',
                            'maker_position_deadline', 'maker_position_wait',
                        ):
                            current_pair.pop(field, None)
                        self.store.pair(current_pair)
                        pair_closed = True
                    else:
                        changed_pair = False
                        if current_pair.get('pending_hedge_cid') == cid:
                            current_pair.pop('pending_hedge_cid', None)
                            current_pair.pop('pending_hedge_deadline', None)
                            changed_pair = True
                        if current_pair.get('pending_reduce_cid') == cid:
                            current_pair.pop('pending_reduce_cid', None)
                            current_pair.pop('pending_reduce_deadline', None)
                            changed_pair = True
                        if changed_pair:
                            self.store.pair(current_pair)

                # 仅当全库再无任何未决订单且程序范围远端持仓与本地账本精确吻合时，才随审计事件一并清除 global unknown_order 锁。
                remaining_unresolved = next(
                    self.store.iter_orders(states=(*NONTERMINAL, 'INTENT')), None,
                )
                if remaining_unresolved is None:
                    local_all = journal_positions(self.store)
                    obs_all = {
                        k: dec(v) for k, v in projection['positions'].items() if dec(v)
                    }
                    locks = {
                        k: set(v) for k, v in (self.store.meta('stop_locks') or {}).items()
                    }
                    if obs_all == local_all and locks.get('unknown_order') == {'global'}:
                        locks.pop('unknown_order', None)
                        self.store.set_meta('stop_locks', {k: sorted(v) for k, v in locks.items()})
                        preferred = self.store.meta('stop_reason')
                        self.store.set_meta(
                            'stop_reason',
                            preferred if preferred in locks else next(iter(locks), None),
                        )
                        self.store.event(
                            'UNKNOWN_ORDER_LOCK_RECOVERED',
                            dict(
                                cid=cid,
                                pair_id=row.get('pair_id'),
                                captured_at=captured,
                                source=source,
                                reason=reason.strip(),
                            ),
                        )
                        unknown_order_lock_cleared = True

                if not 0 <= self.clock() - captured <= MAX_SNAPSHOT_AGE_SECONDS:
                    raise ValueError('account_snapshot_stale')

        return dict(
            cid=cid,
            pair_id=row.get('pair_id'),
            pair_closed=pair_closed,
            unknown_order_lock_cleared=unknown_order_lock_cleared,
            proof=proof,
        )
