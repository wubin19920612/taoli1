"""Account validation, risk measures and opening-only contract leverage checks."""
import json
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
import weakref
from tools.fill_sim.core import dec
from .adapters import Bitget
from .background import exception_details
from .history import (HistoryError, error_details, get_history_stats_collector, set_history_stats_collector,
                      set_history_abort_check)
from .policy import MIN_OPENING_LEVERAGE, TARGET_LEVERAGE, Instrument, _crossex_leverage_target
from .transport import get_admit_wait_collector, set_admit_wait_collector


# Keep the real adapter method identifiable even when Bitget.settings itself is replaced.
_BITGET_SETTINGS = Bitget.settings
# Bitget UTA 明确表示合约已下架/移除的官方业务码：
# - 40309: "The contract has been removed"（东京实盘 MOVRUSDT HTTP 400 实测）
# - 25104: "Contract delisted"（Bitget UTA REST 错误码表）
_BITGET_DELISTED_API_CODES = frozenset(('40309', '25104'))


def gate_margin(data,mode):
    if data['position_mode']!=mode or data['account_mode']!='CROSS_EXCHANGE' or data.get('exchange_type','CROSSEX')!='CROSSEX':
        raise ValueError('crossex_account_mode_mismatch')
    balance,mm=dec(data['margin_balance']),dec(data['maintenance_margin'])
    if mm<0:
        raise ValueError('crossex_equity_invalid')
    if not mm:
        return dec('1e30')
    ratio=balance/mm
    if abs(ratio-dec(data['maintenance_margin_rate']))>max(dec('.01'),ratio*dec('.001')):
        raise ValueError('crossex_margin_unit_mismatch')
    return dec(data['maintenance_margin_rate'])


def bitget_margin(data):
    # UTA account mmr is a USD amount (position mmr is a different field/unit).
    equity,maintenance=dec(data['effEquity']),dec(data['mmr'])
    if maintenance<0:
        raise ValueError('bitget_margin_invalid')
    return equity/maintenance if maintenance else dec('1e30')


def bitget_settings(data,mode):
    if data['accountMode']!='unified' or data['holdMode']!=mode or data['assetMode']!='multi_assets':
        raise ValueError('bitget_account_mode_mismatch')


def account_liabilities(cross,bitget):
    """Both official asset debts, in native coin units, never netted by equity."""
    result=[]
    for route,data,field in (('crossex',cross,'liability'),('bitget',bitget,'debt')):
        rows=data['assets']
        if not isinstance(rows,list):
            raise ValueError('account_liability_unknown')
        seen=set()
        for row in rows:
            coin=row['coin']
            exchange=row['exchange_type'] if route=='crossex' else 'BITGET'
            key=(exchange,coin)
            if (not isinstance(coin,str) or not coin or not isinstance(exchange,str) or not exchange
                    or key in seen):
                raise ValueError('account_liability_unknown')
            seen.add(key)
            amount=dec(row[field])
            if amount<0:
                raise ValueError('account_liability_unknown')
            if amount:
                result.append(dict(route=route,coin=coin,exchange_type=exchange,
                                   liability=str(amount),source_field=field))
    return result


def remote_positions(gate_rows,bitget_rows,*,attributes=None):
    result={}
    for venue,rows in (('crossex',gate_rows),('bitget',bitget_rows)):
        if not isinstance(rows,list):
            raise ValueError('positions_unknown')
        for r in rows:
            quantity=dec(r['position_qty' if venue=='crossex' else 'total'])
            if not quantity:
                continue
            if venue=='crossex':
                side=r['position_side']
                if side=='NONE':
                    side='LONG' if quantity>0 else 'SHORT'
                if side not in ('LONG','SHORT'):
                    raise ValueError('position_direction_unknown')
                side=side.lower()
                margin_mode=r.get('margin_mode','CROSS')
                if margin_mode not in ('CROSS','ISOLATED'):
                    raise ValueError('position_margin_mode_unknown')
            else:
                side=r['posSide']
                if side not in ('long','short') or quantity<0 or r['marginMode']!='crossed':
                    raise ValueError('position_direction_unknown')
                margin_mode='CROSS'
            key='|'.join((venue,r['symbol'],side))
            if key in result:
                raise ValueError('duplicate_remote_position')
            result[key]=abs(quantity)
            if attributes is not None:
                attributes[key]=dict(margin_mode=margin_mode)
    return result


def position_attributes(snapshot):
    attributes={}
    raw=snapshot.get('raw_positions',{})
    remote_positions(raw.get('crossex',[]),raw.get('bitget',[]),attributes=attributes)
    return attributes


def isolated_margin_coverage(snapshot,now):
    """Lower bound only: locked collateral/positive PnL cannot back cross risk.

    Keep the entire account maintenance denominator and never refund isolated
    losses. Non-USD reserves require the existing public FX upper bound. Missing
    evidence means UNKNOWN, while a known physical breach remains actionable.
    """
    from .position_values import position_identity, usd_value
    rows=[r for r in snapshot.get('raw_positions',{}).get('crossex',[])
          if dec(r['position_qty']) and r.get('margin_mode')=='ISOLATED']
    if not rows:
        return snapshot
    margins=list(snapshot['margins'])
    raw=snapshot['raw_accounts']['crossex']
    original=gate_margin(raw,raw['position_mode'])
    try:
        reserve=dec(0)
        currencies=set()
        for row in rows:
            collateral=dec(row['isolated_margin'])
            if isinstance(row['isolated_margin'],bool) or collateral<0:
                raise ValueError('isolated_collateral_unknown')
            amount=collateral+max(dec(0),dec(row['upnl']))
            coin=position_identity('crossex',row['symbol'],row)['quote']
            currencies.add(coin)
            reserve+=usd_value(amount,coin,snapshot.get('external_fx',{}),now,upper=True)
        balance=max(dec(0),dec(raw['margin_balance'])-reserve)
        maintenance=dec(raw['maintenance_margin'])
        ratio=balance/maintenance if maintenance else (dec('1e30') if balance else dec(0))
        margins[0]=str(min(original,ratio))
        proof=dict(method='isolated_reserve_upper_bound',reserve_usd=str(reserve),
                   cross_balance_lower_usd=str(balance),maintenance_usd=str(maintenance),
                   currencies=sorted(currencies))
    except (ValueError,KeyError,TypeError,ArithmeticError):
        margins[0]=str(original) if original<2 else None
        proof=dict(method='isolated_reserve_unknown')
    return dict(snapshot,margins=margins,margin_coverage=proof)


def local_positions(pairs):
    result={}
    for p in pairs:
        for idx,raw in enumerate(p['instruments']):
            q=dec(p['remaining'][idx])
            if not q:
                continue
            i=Instrument.load(raw)
            q/=i.multiplier
            venue='bitget' if i.market.exchange=='bitget' else 'crossex'
            key='|'.join((venue,i.symbol,'long' if idx==0 else 'short'))
            result[key]=result.get(key,dec(0))+q
    return result


@dataclass(frozen=True)
class FeeSnapshot:
    rate: str
    captured_at: float


LEVERAGE_TIMEOUT = 5
LEVERAGE_COOLDOWN = 600
LEVERAGE_HOURLY_LIMIT = 30


def _opening_leverage_allowed(leverage):
    return leverage is not None and MIN_OPENING_LEVERAGE <= leverage <= dec(TARGET_LEVERAGE)


class LeverageMismatch(ValueError):
    def __init__(self, contracts):
        self.contracts = contracts
        super().__init__('bitget_symbol_config_mismatch' if contracts[0][0] == 'bitget'
                         else 'crossex_leverage_mismatch')


class BitgetLeverageSkipped(ValueError):
    def __init__(self, symbol, cause):
        super().__init__('leverage_set_skipped')
        self.symbol = symbol
        self.cause = cause if cause in ('settings_read_failed', 'settings_cache_miss', 'settings_invalid', 'not_crossed',
                                       'duplicate_rows', 'invalid_leverage') else 'settings_invalid'


def record_leverage_outcome(store, error, *, exchange, symbol, step, outcome, stage=None, gate_error=None):
    try:
        details = exception_details(error)
        if isinstance(error, BitgetLeverageSkipped):
            details['cause'] = error.cause
        elif (type(error) is ValueError and len(error.args) == 1 and type(error.args[0]) is str
              and re.fullmatch(r'[a-z][a-z0-9_]{0,63}', error.args[0])):
            details['cause'] = error.args[0]
        if gate_error is not None:
            gate = exception_details(gate_error)
            details['gate_error_type'] = gate['error_type']
            details['gate_location'] = gate['location']
            gate_cause = getattr(gate_error, 'reason', None)
            if (gate_cause is None and isinstance(gate_error, ValueError)
                    and len(gate_error.args) == 1 and type(gate_error.args[0]) is str
                    and re.fullmatch(r'[a-z][a-z0-9_]{0,63}', gate_error.args[0])):
                gate_cause = gate_error.args[0]
            if gate_cause:
                details['gate_cause'] = gate_cause
                if details.get('cause') in (None, 'leverage_set_skipped'):
                    details['cause'] = gate_cause
        store.event('LEVERAGE_OUTCOME', dict(exchange=exchange, symbol=symbol, step=step, outcome=outcome,
                                             stage=stage if isinstance(stage, str) else None, **details))
    except Exception:
        pass  # Diagnostics never change the fail-closed outcome.


def _bitget_config_leverage(data, mode, symbol, allow_missing):
    try:
        bitget_settings(data, mode)
        configs = data['symbolConfigList']
        if not isinstance(configs, list):
            raise TypeError
    except (KeyError, TypeError, ValueError):
        raise BitgetLeverageSkipped(symbol, 'settings_invalid') from None

    matches = []
    _Decimal = Decimal
    for row in configs:
        if type(row) is not dict and not isinstance(row, dict):
            raise BitgetLeverageSkipped(symbol, 'settings_invalid')
        name = row.get('symbol')
        category = row.get('category')
        margin_mode = row.get('marginMode')
        if (type(name) is not str or not name or name != name.strip()
                or type(category) is not str or type(margin_mode) is not str):
            if (not isinstance(name, str) or not name or name != name.strip()
                    or not isinstance(category, str) or not isinstance(margin_mode, str)):
                raise BitgetLeverageSkipped(symbol, 'settings_invalid')
        raw_lev = row.get('leverage')
        try:
            if type(raw_lev) is str:
                leverage = _Decimal(raw_lev)
                if not leverage.is_finite():
                    raise ValueError('nonfinite_number')
            else:
                leverage = dec(raw_lev)
        except (ValueError, InvalidOperation):
            raise BitgetLeverageSkipped(symbol, 'invalid_leverage') from None
        if name == symbol and category == 'USDT-FUTURES':
            matches.append((margin_mode, leverage))

    if not matches:
        # A same-symbol row in another category cannot establish absence.
        if allow_missing and all(row['symbol'] != symbol for row in configs):
            return None
        raise BitgetLeverageSkipped(symbol, 'settings_invalid')
    if len(matches) > 1:
        raise BitgetLeverageSkipped(symbol, 'duplicate_rows')
    margin_mode, leverage = matches[0]
    if margin_mode == 'isolated':
        raise BitgetLeverageSkipped(symbol, 'not_crossed')
    if margin_mode != 'crossed':
        raise BitgetLeverageSkipped(symbol, 'settings_invalid')
    if leverage < MIN_OPENING_LEVERAGE:
        raise BitgetLeverageSkipped(symbol, 'invalid_leverage')
    return leverage


def _contract_occupied(rows, symbol, quantity_field=None):
    if not isinstance(rows, list):
        raise ValueError('leverage_set_skipped')
    for row in rows:
        identity = row['symbol']
        if not isinstance(identity, str) or not identity or identity != identity.strip():
            raise ValueError('leverage_set_skipped')
        if identity == symbol and (quantity_field is None or dec(row[quantity_field]) != 0):
            return True
    return False


def _check_leverage_cooldown(store, now):
    if now < store.meta('leverage_set_cooldown_until', 0):
        raise ValueError('leverage_set_skipped')


class _LeverageDeadline:
    """One budget across both contracts, expressed in monotonic time for HTTP."""
    def __init__(self, clock):
        self.clock = clock
        self.wall_end = clock() + LEVERAGE_TIMEOUT
        self.monotonic_end = time.monotonic() + LEVERAGE_TIMEOUT

    def __call__(self):
        now = time.monotonic()
        end = min(self.monotonic_end, now + (self.wall_end - self.clock()))
        if now >= end:
            raise TimeoutError('leverage_deadline')
        return end


class _LeverageAttempt:
    """Transport guard for one contract. A reservation survives an ambiguous exit."""
    def __init__(self, exchange, symbol, venue, store, can_open, clock, deadline, before, target_leverage):
        self.exchange, self.symbol, self.venue = exchange, symbol, venue
        self.store, self.can_open, self.clock = store, can_open, clock
        self.deadline = deadline
        self.reservation = None
        self.sent = False
        self.target_leverage = target_leverage
        target = dict(leverage=target_leverage)
        previous = dict(leverage=str(before) if before is not None else None)
        if exchange == 'bitget':
            target['marginMode'] = 'crossed'
            previous['marginMode'] = 'crossed' if before is not None else None
        self.audit = dict(exchange=exchange, symbol=symbol, before=previous, target=target)

    def require_open(self):
        _check_leverage_cooldown(self.store, self.clock())
        if not self.can_open():
            raise ValueError('leverage_set_skipped')
        self.deadline()

    def window(self, now):
        _check_leverage_cooldown(self.store, now)
        recent = [r for r in self.store.meta('leverage_set_window', []) if now-r['at'] < 3600]
        if len(recent) >= LEVERAGE_HOURLY_LIMIT or any(
                r['exchange'] == self.exchange and r['symbol'] == self.symbol and
                'failed_at' in r and now-r['failed_at'] <= LEVERAGE_COOLDOWN for r in recent):
            raise ValueError('leverage_set_skipped')
        return recent

    def require_no_orders(self):
        if self.exchange == 'bitget':
            strategies = self.venue.open_strategy_orders(deadline=self.deadline())
            if _contract_occupied(strategies, self.symbol):
                raise ValueError('leverage_set_skipped')
        orders = self.venue.open_orders(request_deadline=self.deadline)
        if _contract_occupied(orders, self.symbol):
            raise ValueError('leverage_set_skipped')

    def __call__(self):
        # After write admission, bracket the position read with order reads.
        # A new regular or strategy order may appear while positions are in flight.
        self.stage = 'precheck'
        self.deadline()
        self.require_open()
        self.require_no_orders()
        positions = self.venue.positions(deadline=self.deadline())
        if _contract_occupied(positions, self.symbol, 'total' if self.exchange == 'bitget' else 'position_qty'):
            raise ValueError('leverage_set_skipped')
        self.require_no_orders()
        prewrite_err = None
        with self.store.transaction():
            txn_start = getattr(getattr(self.store, 'db', None), 'total_changes', None)
            try:
                self.deadline()
                now = self.clock()
                recent = self.window(now)
            except Exception as exc:
                if txn_start is not None and self.store.db.total_changes == txn_start:
                    prewrite_err = exc
                else:
                    raise
            if prewrite_err is None:
                entry = dict(exchange=self.exchange, symbol=self.symbol, at=now, failed_at=now)
                self.store.set_meta('leverage_set_window', recent + [entry])
        if prewrite_err is not None:
            raise prewrite_err
        self.reservation = entry
        # A STOP may arrive while persisting the reservation. can_open also
        # reads the executor, so call it after releasing the journal lock.
        self.require_open()
        self.store.event('LEVERAGE_SET_ATTEMPT', self.audit)
        self.require_open()  # The audit commit may also have waited on a writer.

    def on_send(self):
        self.deadline()  # Includes the durable audit commit and request signing.
        self.require_open()
        self.stage = 'write'
        self.sent = True

    def finish(self, error):
        if self.reservation is None:
            return
        with self.store.transaction():
            recent = self.store.meta('leverage_set_window')
            recent.remove(self.reservation)
            if self.sent:
                entry = dict(exchange=self.exchange, symbol=self.symbol, at=self.reservation['at'])
                if error is not None:
                    entry['failed_at'] = self.clock()
                recent.append(entry)
                self.store.event('LEVERAGE_SET', dict(self.audit, result='failed' if error else 'success', error=error))
            self.store.set_meta('leverage_set_window', recent)
            if error is None:
                self.deadline()

    def set_and_confirm(self, read_leverage):
        self.window(self.clock())
        self.stage = 'write'  # A rate-limit refusal at write admission also counts.
        try:
            self.venue.set_leverage(self.symbol, self.target_leverage, before_send=self, deadline=self.deadline())
            self.deadline()
            self.stage = 'readback'
            readback = read_leverage(self.exchange, self.symbol, self.deadline, allow_missing=False)
            if not _opening_leverage_allowed(readback):
                self.stage = 'readback_mismatch'
                raise ValueError
            self.stage = 'audit'
            self.finish(None)
        except Exception as error:
            if (self.stage == 'readback' and isinstance(error, BitgetLeverageSkipped)
                    and error.cause != 'settings_read_failed'):
                self.stage = 'readback_mismatch'
            failure = dict(stage=self.stage, **error_details(error))
            status = failure.get('http_status')
            # A 422 only cools down this contract, even if the response also carries a throttle label.
            limited = status == 429 or (status != 422 and failure['error_kind'] == 'rate_limited')
            try:
                if self.stage == 'write' and limited:
                    # Persist separately so a failure writing the result event cannot undo the pause.
                    with self.store.transaction():
                        until = max(self.store.meta('leverage_set_cooldown_until', 0), self.clock() + LEVERAGE_COOLDOWN)
                        self.store.set_meta('leverage_set_cooldown_until', until)
            finally:
                self.finish(failure)
            raise


class Accounts:
    def __init__(self,cross,bitget,*,risk_confirmed=False,clock=time.time):
        self.cross,self.bitget,self.risk_confirmed=cross,bitget,risk_confirmed
        self.clock=clock
        self.fee_snapshots={}
        self.maker_fee_snapshots = {}
        self._fee_refresh_times = {}
        self._fee_lock = threading.Lock()
        self.fee_version = 0
        self._fee_change_callbacks = []
        self._fee_delta_callbacks = []
        self._fee_rate_ver_by_key = {}
        self._fee_presence_ver_by_key = {}
        self._fee_presence_ver_snap = {}
        self._fee_refresh_stats = dict(last_at=0.0, requested=0, taker_ok=0, maker_ok=0,
                                       taker_missing=0, maker_missing=0, targeted_bitget_fallbacks=0)
        self.leverages={}
        self._leverage_lock = threading.Lock()
        self.bitget_symbol_configs = {}
        self._bitget_settings_lock = threading.Lock()
        self._bitget_settings_cache = None
        self._bitget_settings_cache_mono = None
        self._bitget_settings_cache_owner = None
        self._bitget_settings_cache_source = None
        self._bitget_settings_epoch = 0
        self._bitget_settings_seq = 0
        self._bitget_settings_cache_seq = 0
        self._bitget_leverage_writes_inflight = 0
        self._bitget_settings_version = 0
        self._bitget_settings_callbacks = []
        self._bitget_settings_diag = dict(
            snapshot_publish=0, snapshot_skip_write=0, snapshot_skip_stale=0, snapshot_skip_hook=0,
            snapshot_invalidate=0, prewarm_publish=0, prewarm_skip_write=0, confirm_publish=0,
            cache_hit=0, cache_miss=0, cache_miss_write_inflight=0, cache_miss_stale=0,
            cache_miss_owner=0, stale_response_rejected=0,
        )
        self.last_ensure_wrote = False
        self._bitget_delisted_pos_symbols = set()
        self._dual_lock = threading.Lock()
        self._dual_pool = None
        self._closing_dual_pool = None
        self._dual_closed = False
        self._dual_finalizer = None

    def mark_closing(self, *, deadline=None):
        """禁止新阶段或新账户读取，允许已在途的单次请求返回后立即中止。"""
        timeout = -1 if deadline is None else max(0., deadline - time.monotonic())
        if not self._dual_lock.acquire(timeout=timeout):
            return False
        try:
            self._dual_closed = True
            return True
        finally:
            self._dual_lock.release()

    def _check_open(self):
        with self._dual_lock:
            if self._dual_closed:
                raise RuntimeError('accounts_closed')

    def close(self, wait=True, *, deadline=None):
        timeout = -1 if deadline is None else max(0., deadline - time.monotonic())
        if not self._dual_lock.acquire(timeout=timeout):
            return False
        try:
            self._dual_closed = True
            pool = self._dual_pool or self._closing_dual_pool
            self._dual_pool = None
            self._closing_dual_pool = pool
            finalizer, self._dual_finalizer = self._dual_finalizer, None
            if finalizer is not None:
                finalizer.detach()
        finally:
            self._dual_lock.release()
        if deadline is None:
            if pool is not None:
                pool.shutdown(wait=wait)
            self._closing_dual_pool = None
            return
        if pool is not None:
            pool.shutdown(wait=False, cancel_futures=True)
            if wait:
                threads = tuple(pool._threads)
                for thread in threads:
                    thread.join(max(0., deadline - time.monotonic()))
                if any(thread.is_alive() for thread in threads):
                    return False
                self._closing_dual_pool = None
        return True

    def _run_dual(self, cross_fn, bitget_fn):
        """同阶段内并发读取 CrossEx（调用线程）与 Bitget（单线程工作池），主线程汇总并确保排空。"""
        hist_collector = get_history_stats_collector()
        wait_collector = get_admit_wait_collector()

        def run_bitget():
            prev_hist = set_history_stats_collector(hist_collector)
            prev_wait = set_admit_wait_collector(wait_collector)
            prev_abort = set_history_abort_check(self._check_open)
            try:
                self._check_open()
                return True, bitget_fn()
            except BaseException as exc:
                return False, exc
            finally:
                set_history_abort_check(prev_abort)
                set_history_stats_collector(prev_hist)
                set_admit_wait_collector(prev_wait)

        with self._dual_lock:
            if self._dual_closed:
                raise RuntimeError('accounts_closed')
            if self._dual_pool is None:
                pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix='acct-bg')
                self._dual_pool = pool
                self._dual_finalizer = weakref.finalize(self, pool.shutdown, False)
            try:
                future = self._dual_pool.submit(run_bitget)
            except RuntimeError:
                raise RuntimeError('accounts_closed') from None
        prev_abort = set_history_abort_check(self._check_open)
        try:
            self._check_open()
            cross_res = (True, cross_fn())
        except BaseException as exc:
            cross_res = (False, exc)
        finally:
            set_history_abort_check(prev_abort)
        bg_res = future.result()
        return cross_res, bg_res

    @property
    def fees_by_market(self):
        with self._fee_lock:
            snapshots = dict(self.fee_snapshots)
        return {k: v.rate for k, v in snapshots.items()}

    @property
    def fee_times_by_market(self):
        with self._fee_lock:
            snapshots = dict(self.fee_snapshots)
        return {k: v.captured_at for k, v in snapshots.items()}

    @property
    def maker_fees_by_market(self):
        with self._fee_lock:
            return {k: v.rate for k, v in self.maker_fee_snapshots.items()}

    @property
    def maker_fee_times_by_market(self):
        with self._fee_lock:
            return {k: v.captured_at for k, v in self.maker_fee_snapshots.items()}

    def register_fee_change_callback(self, cb):
        """Register a no-argument callback invoked after fee publication."""
        with self._fee_lock:
            self._fee_change_callbacks.append(cb)

    def register_fee_delta_callback(self, cb):
        """注册细粒度费率变更回调，签名 cb(rate_changed_or_revoked_keys, newly_valid_keys)。"""
        with self._fee_lock:
            self._fee_delta_callbacks.append(cb)

    def fee_rate_ver(self, key) -> int:
        with self._fee_lock:
            return self._fee_rate_ver_by_key.get(key, 0)

    def fee_presence_ver(self, key) -> int:
        with self._fee_lock:
            return self._fee_presence_ver_by_key.get(key, 0)

    def fee_rate_versions(self, keys) -> dict[str, int]:
        with self._fee_lock:
            vers = self._fee_rate_ver_by_key
            return {k: vers.get(k, 0) for k in keys}

    def fee_presence_versions(self, keys) -> tuple[int, ...]:
        with self._fee_lock:
            vers = self._fee_presence_ver_by_key
            return tuple(vers.get(k, 0) for k in keys)

    def fee_snapshot_bundle_with_vers(self, keys):
        with self._fee_lock:
            vers = self._fee_rate_ver_by_key
            return (
                dict(self.fee_snapshots),
                dict(self.maker_fee_snapshots),
                self.fee_version,
                {k: vers.get(k, 0) for k in keys},
            )

    @staticmethod
    def _fee_rate_equal(old_snap, new_snap) -> bool:
        if old_snap is new_snap:
            return True
        if old_snap is None or new_snap is None:
            return False
        if old_snap.rate == new_snap.rate:
            return True
        try:
            return dec(old_snap.rate) == dec(new_snap.rate)
        except ValueError:
            return False

    def _publish_fee_snapshots_locked(self, taker, maker, *, pruned_refresh_times=False):
        if not pruned_refresh_times and taker == self.fee_snapshots and maker == self.maker_fee_snapshots:
            return (), (), frozenset(), frozenset()
        old_taker, old_maker = self.fee_snapshots, self.maker_fee_snapshots
        try:
            now = self.clock()
        except Exception:
            now = None
        rate_changed = set()
        newly_valid = set()
        presence_dirty = False
        all_keys = old_taker.keys() | taker.keys() | old_maker.keys() | maker.keys()
        for key in all_keys:
            ot, nt = old_taker.get(key), taker.get(key)
            om, nm = old_maker.get(key), maker.get(key)
            if ot == nt and om == nm:
                continue
            t_revoked = ot is not None and nt is None
            m_revoked = om is not None and nm is None
            t_changed = ot is not None and nt is not None and not self._fee_rate_equal(ot, nt)
            m_changed = om is not None and nm is not None and not self._fee_rate_equal(om, nm)
            if t_revoked or m_revoked or t_changed or m_changed:
                self._fee_rate_ver_by_key[key] = self._fee_rate_ver_by_key.get(key, 0) + 1
                rate_changed.add(key)
            if now is not None:
                ot_fresh = ot is not None and 0 <= now - ot.captured_at < 3600
                nt_valid = nt is not None and 0 <= now - nt.captured_at <= 3600
                om_fresh = om is not None and 0 <= now - om.captured_at < 3600
                nm_valid = nm is not None and 0 <= now - nm.captured_at <= 3600
            else:
                ot_fresh = ot is not None
                nt_valid = nt is not None
                om_fresh = om is not None
                nm_valid = nm is not None
            t_recovered = (not ot_fresh) and nt_valid
            m_recovered = (not om_fresh) and nm_valid
            if t_recovered or m_recovered:
                newly_valid.add(key)
            if t_revoked or m_revoked or t_recovered or m_recovered:
                self._fee_presence_ver_by_key[key] = self._fee_presence_ver_by_key.get(key, 0) + 1
                presence_dirty = True
        if presence_dirty:
            self._fee_presence_ver_snap = dict(self._fee_presence_ver_by_key)
        self.fee_snapshots, self.maker_fee_snapshots = taker, maker
        self.fee_version += 1
        return (
            tuple(self._fee_change_callbacks),
            tuple(self._fee_delta_callbacks),
            frozenset(rate_changed),
            frozenset(newly_valid),
        )

    @staticmethod
    def _notify_fee_change(callbacks):
        for callback in callbacks:
            try:
                callback()
            except Exception:
                pass

    @staticmethod
    def _notify_fee_delta(callbacks, rate_changed, newly_valid):
        if not callbacks or (not rate_changed and not newly_valid):
            return
        for callback in callbacks:
            try:
                callback(rate_changed, newly_valid)
            except Exception:
                pass

    def fee_snapshot_bundle(self):
        with self._fee_lock:
            return dict(self.fee_snapshots), dict(self.maker_fee_snapshots), self.fee_version

    def fee_coverage_for(self, instruments, now=None, *, ttl=3600):
        keys = {i.market.key for i in instruments}
        with self._fee_lock:
            now = self.clock() if now is None else now
            taker, maker = (
                sum(0 <= now - snap.captured_at <= ttl
                    for key in keys if (snap := snapshots.get(key)) is not None)
                for snapshots in (self.fee_snapshots, self.maker_fee_snapshots)
            )
            return dict(total=len(keys), taker_covered=taker, maker_covered=maker,
                        taker_missing=len(keys) - taker, maker_missing=len(keys) - maker,
                        fee_version=self.fee_version)

    def fees(self, instruments, *, prune=False, max_age_seconds=None, bulk_bitget=False, refresh_leverage=True):
        # A failed refresh must revoke stale rates, even if the caller catches it.
        instruments = tuple(instruments)
        allowed = {i.market.key for i in instruments}
        if prune:
            with self._fee_lock:
                refresh_times = self._fee_refresh_times
                self._fee_refresh_times = {k: t for k, t in refresh_times.items() if k in allowed}
                callbacks, delta_cbs, rate_changed, newly_valid = self._publish_fee_snapshots_locked(
                    {k: v for k, v in self.fee_snapshots.items() if k in allowed},
                    {k: v for k, v in self.maker_fee_snapshots.items() if k in allowed},
                    pruned_refresh_times=len(self._fee_refresh_times) != len(refresh_times),
                )
            self._notify_fee_change(callbacks)
            self._notify_fee_delta(delta_cbs, rate_changed, newly_valid)
        if not instruments:
            return {}
        cross_at = self.clock()
        try:
            cross = self.cross.fees() if any(i.market.exchange != 'bitget' for i in instruments) else []
        except Exception:
            cross = []
        batch = {}
        if bulk_bitget and any(i.market.exchange == 'bitget' for i in instruments):
            batch_at = self.clock()
            try:
                rows = self.bitget.http.request('GET', '/api/v3/account/all-fee-rate',
                                               {'category': 'USDT-FUTURES'}, group='fee')
                for row in rows:
                    symbol = row['symbol']
                    batch[symbol] = None if symbol in batch else row
            except Exception:
                batch.clear()

        has_fee_rates = hasattr(self.bitget, 'fee_rates')
        native_fee_rates = (has_fee_rates and getattr(type(self.bitget), 'fee', None) is Bitget.fee
                            and 'fee' not in getattr(self.bitget, '__dict__', {}))
        targeted_budget = 8 if batch and native_fee_rates else 0
        targeted_fallbacks = 0
        cached_taker, cached_maker = {}, {}
        if max_age_seconds is not None and not bulk_bitget and any(
                i.market.exchange == 'bitget' for i in instruments):
            # Publishers replace both dictionaries and leave existing readers' views intact.
            with self._fee_lock:
                cached_taker, cached_maker = self.fee_snapshots, self.maker_fee_snapshots

        mapped = {}
        updates = []
        for i in instruments:
            key = i.market.key
            if i.market.exchange == 'bitget' and max_age_seconds is not None and not bulk_bitget:
                now_ts = self.clock()
                snap = cached_taker.get(key)
                if (snap is not None and 0 <= now_ts - snap.captured_at < max_age_seconds
                        and (key in cached_maker or not has_fee_rates)):
                    mapped[key] = snap.rate
                    continue
            captured_at = (batch_at if bulk_bitget else self.clock()) if i.market.exchange == 'bitget' else cross_at
            rate = maker = None
            try:
                if i.market.exchange == 'bitget':
                    if bulk_bitget:
                        row = batch.get(i.symbol)
                        if targeted_fallbacks < targeted_budget and (
                                row is None or row.get('takerFeeRate') in (None, '')
                                or row.get('makerFeeRate') in (None, '')):
                            targeted_fallbacks += 1
                            rate, maker = self.bitget.fee_rates(i.symbol)
                        elif row is not None:
                            rate, maker = row['takerFeeRate'], row.get('makerFeeRate')
                    elif native_fee_rates:
                        rate, maker = self.bitget.fee_rates(i.symbol)
                    else:
                        rate = self.bitget.fee(i.symbol)
                        if hasattr(self.bitget, 'maker_fee'):
                            maker = self.bitget.maker_fee(i.symbol)
                else:
                    rows = [r for r in cross if r['exchange_type'] == i.market.exchange.upper()]
                    if len(rows) != 1:
                        raise ValueError('fee_market_missing')
                    specials = [r for r in rows[0].get('special_fee_list', []) if r['symbol'] == i.symbol]
                    if len(specials) > 1:
                        raise ValueError('fee_market_ambiguous')
                    rate = specials[0]['taker_fee_rate'] if specials else rows[0]['future_taker_fee']
                    maker = (specials[0].get('maker_fee_rate', rows[0].get('future_maker_fee'))
                             if specials else rows[0].get('future_maker_fee'))
            except Exception:
                pass
            taker = self._fee_snapshot(rate, dec(0), captured_at)
            maker = self._fee_snapshot(maker, dec('-.005'), captured_at)
            if taker is not None:
                mapped[key] = taker.rate
            updates.append((key, captured_at, taker, maker))

        last_at = self.clock()
        with self._fee_lock:
            new_fees = dict(self.fee_snapshots)
            new_maker = dict(self.maker_fee_snapshots)
            for key, captured_at, taker, maker in updates:
                # Record failures too, so an older request cannot restore a revoked rate.
                if key in self._fee_refresh_times and self._fee_refresh_times[key] > captured_at:
                    continue
                self._fee_refresh_times[key] = captured_at
                self._update_fee_snapshot(new_fees, key, taker, captured_at)
                self._update_fee_snapshot(new_maker, key, maker, captured_at)
            callbacks, delta_cbs, rate_changed, newly_valid = self._publish_fee_snapshots_locked(new_fees, new_maker)
            taker_ok, maker_ok = len(allowed & new_fees.keys()), len(allowed & new_maker.keys())
            self._fee_refresh_stats = dict(
                last_at=last_at, requested=len(allowed), taker_ok=taker_ok, maker_ok=maker_ok,
                taker_missing=len(allowed) - taker_ok, maker_missing=len(allowed) - maker_ok,
                targeted_bitget_fallbacks=targeted_fallbacks,
            )
        self._notify_fee_change(callbacks)
        self._notify_fee_delta(delta_cbs, rate_changed, newly_valid)
        if refresh_leverage:
            self.refresh_cross_leverage(prune=prune)
        return mapped

    def refresh_cross_leverage(self, *, prune=False):
        with self._leverage_lock:
            try:
                data = self.cross.leverage([])
                if isinstance(data, dict):
                    self.leverages = dict(data)
                elif prune:
                    self.leverages = {}
            except Exception:
                if prune:
                    self.leverages = {}

    @staticmethod
    def _fee_snapshot(rate, minimum, captured_at):
        try:
            if minimum <= dec(rate) < dec('.02'):
                return FeeSnapshot(str(rate), captured_at)
        except ValueError:
            pass
        return None

    @staticmethod
    def _update_fee_snapshot(snapshots, key, value, captured_at):
        if key in snapshots and snapshots[key].captured_at > captured_at:
            return
        if value is None:
            snapshots.pop(key, None)
        else:
            snapshots[key] = value

    def validate_startup(self, *, include_crossex_orders=False):
        # Empty positions never imply a mode. Failure propagates to abort startup.
        snapshot=self.snapshot()
        snapshot['open_orders']=self.bitget.open_orders()
        if include_crossex_orders and hasattr(self.cross, 'open_orders'):
            snapshot['crossex_open_orders'] = self.cross.open_orders()
        return snapshot

    def position_snapshot(self):
        # Recovery must not depend on balances, margin units, settings or fees.
        started=self.clock()
        gate,bitget=self.cross.positions(),self.bitget.positions()
        attributes={}
        result=dict(positions=remote_positions(gate,bitget,attributes=attributes),captured_at=started,
                    position_attributes=attributes,
                    raw_positions=dict(crossex=gate,bitget=bitget))
        floating={}
        try:
            for rows,is_gate in ((gate,True),(bitget,False)):
                for row in rows:
                    keys=remote_positions([row],[]) if is_gate else remote_positions([],[row])
                    for key in keys:
                        floating[key]=str(dec(row['upnl' if is_gate else 'unrealisedPnl']))
        except (KeyError,ValueError,TypeError):
            return result  # Unknown PnL must not obstruct known-quantity reduction.
        return dict(result,upnl=str(sum(map(dec,floating.values()),dec(0))),upnl_by_position=floating)

    def snapshot(self):
        evidence=dict(captured_at=self.clock())
        try:
            return self._snapshot(evidence)
        except Exception as error:
            # Preserve what the venue actually returned, including missing or
            # invalid fields, without changing the original exception type.
            error.account_snapshot=evidence
            raise

    def _snapshot(self,evidence):
        cross_acct, bg_acct = {}, {}

        def read_cross_account():
            self._check_open()
            a = self.cross.account()
            cross_acct['account'] = a
            return a

        def read_bitget_account():
            self._check_open()
            b = self.bitget.account()
            bg_acct['account'] = b
            self._check_open()
            bg = self.bitget
            bg_mode = getattr(bg, 'mode', None)
            can_cache = self._native_bitget_settings(bg)
            read_epoch = req_seq = start_wall = start_mono = None
            if can_cache:
                with self._bitget_settings_lock:
                    if self._bitget_leverage_writes_inflight == 0:
                        read_epoch = self._bitget_settings_epoch
                        self._bitget_settings_seq += 1
                        req_seq = self._bitget_settings_seq
                        start_wall = self.clock()
                        start_mono = time.monotonic()
                    else:
                        self._bitget_settings_diag['snapshot_skip_write'] += 1
            else:
                with self._bitget_settings_lock:
                    self._bitget_settings_diag['snapshot_skip_hook'] += 1
            try:
                settings_data = bg.settings()
                bitget_settings(settings_data, bg_mode)
            except Exception:
                if req_seq is not None:
                    with self._bitget_settings_lock:
                        if (self._bitget_leverage_writes_inflight == 0
                                and self._bitget_settings_epoch == read_epoch
                                and self._bitget_settings_cache_seq <= req_seq):
                            self._invalidate_bitget_settings_locked()
                            self._bitget_settings_diag['snapshot_invalidate'] += 1
                raise
            callbacks = ()
            if req_seq is not None:
                end_wall = self.clock()
                end_mono = time.monotonic()
                if (0 <= end_wall - start_wall < 60
                        and 0 <= end_mono - start_mono < 60
                        and isinstance(settings_data, dict)):
                    cached_copy = deepcopy(settings_data)
                    with self._bitget_settings_lock:
                        if (self._bitget_leverage_writes_inflight == 0
                                and self.bitget is bg
                                and getattr(self.bitget, 'mode', None) == bg_mode
                                and self._bitget_settings_epoch == read_epoch
                                and self._bitget_settings_cache_seq < req_seq):
                            self._bitget_settings_cache = (start_wall, cached_copy)
                            self._bitget_settings_cache_mono = start_mono
                            self._bitget_settings_cache_owner = (bg, bg_mode)
                            self._bitget_settings_cache_source = 'snapshot'
                            self._bitget_settings_cache_seq = req_seq
                            self._bitget_settings_version += 1
                            self._bitget_settings_diag['snapshot_publish'] += 1
                            callbacks = tuple(self._bitget_settings_callbacks)
                        elif self._bitget_leverage_writes_inflight > 0:
                            self._bitget_settings_diag['snapshot_skip_write'] += 1
                else:
                    with self._bitget_settings_lock:
                        self._bitget_settings_diag['snapshot_skip_stale'] += 1
                        self._bitget_settings_diag['stale_response_rejected'] += 1
            if callbacks:
                self._notify_bitget_settings_ready(callbacks)
            return b

        cross_res, bg_res = self._run_dual(read_cross_account, read_bitget_account)
        raw_accounts = evidence['raw_accounts'] = {}
        if 'account' in cross_acct:
            raw_accounts['crossex'] = cross_acct['account']
        if 'account' in bg_acct:
            raw_accounts['bitget'] = bg_acct['account']
        if not cross_res[0]:
            raise cross_res[1]
        if not bg_res[0]:
            raise bg_res[1]
        a = cross_res[1]
        b = bg_res[1]
        margins=[gate_margin(a,self.cross.mode),bitget_margin(b)]

        cross_pos, bg_pos = {}, {}

        def read_cross_positions():
            self._check_open()
            ga = self.cross.positions()
            cross_pos['positions'] = ga
            return ga

        def read_bitget_positions():
            self._check_open()
            ba = self.bitget.positions()
            bg_pos['positions'] = ba
            return ba

        pos_cross_res, pos_bg_res = self._run_dual(read_cross_positions, read_bitget_positions)
        raw_positions = evidence['raw_positions'] = {}
        if 'positions' in cross_pos:
            raw_positions['crossex'] = cross_pos['positions']
        if 'positions' in bg_pos:
            raw_positions['bitget'] = bg_pos['positions']
        if not pos_cross_res[0]:
            raise pos_cross_res[1]
        if not pos_bg_res[0]:
            raise pos_bg_res[1]
        ga = pos_cross_res[1]
        ba = pos_bg_res[1]
        attributes={}
        positions=remote_positions(ga,ba,attributes=attributes)
        upnl=sum((dec(r['upnl']) for r in ga),dec(0))+sum((dec(r['unrealisedPnl']) for r in ba),dec(0))
        notionals,upnl_by_position={},{}
        for venue,rows in (('crossex',ga),('bitget',ba)):
            for row in rows:
                normalized=remote_positions([row],[]) if venue=='crossex' else remote_positions([],[row])
                for key,qty in normalized.items():
                    price=dec(row['mark_price' if venue=='crossex' else 'markPrice'])
                    if price<=0:
                        raise ValueError('position_mark_missing')
                    notionals[key]=str(qty*price)
                    upnl_by_position[key]=str(dec(row['upnl' if venue=='crossex' else 'unrealisedPnl']))
        equities=dict(crossex=str(dec(a['margin_balance'])),bitget=str(dec(b['usdtEquity'])))
        liabilities=account_liabilities(a,b)
        snapshot=dict(margins=[str(m) if m is not None else None for m in margins],positions=positions,upnl=str(upnl),
                    position_attributes=attributes,
                    equity=str(sum(map(dec,equities.values()))),equity_by_venue=equities,
                    notionals=notionals,liabilities=liabilities,upnl_by_position=upnl_by_position,
                    raw_positions=dict(crossex=ga,bitget=ba),raw_accounts=dict(crossex=a,bitget=b))
        return isolated_margin_coverage(snapshot,self.clock())

    def activity(self,start_ms,end_ms):
        # No filters by ticker or active positions: closed external trades and
        # unassigned cash movements are essential to completeness.
        from .history import HistoryError, error_details
        result=dict(from_ms=start_ms,to_ms=end_ms,complete=False)
        reads=(('crossex_book','crossex','/api/v4/crossex/account_book',
                lambda:self.cross.history('account_book',start_ms,end_ms)),
               ('crossex_trades','crossex','/api/v4/crossex/history_trades',
                lambda:self.cross.history('history_trades',start_ms,end_ms)),
               ('bitget_book','bitget','/api/v3/account/financial-records',
                lambda:self.bitget.financial_records(start_ms,end_ms)),
               ('crossex_position_history','crossex','/api/v4/crossex/history_positions',
                lambda:self.cross.position_history(start_ms,end_ms)),
               ('bitget_position_history','bitget','/api/v3/position/history-position',
                lambda:self.bitget.position_history(start_ms,end_ms)))
        for name,route,endpoint,read in reads:
            try:
                result[name]=read()
            except Exception as error:
                diagnostic=(error.diagnostic if isinstance(error,HistoryError) else
                    dict(route=route,endpoint=endpoint,from_ms=start_ms,to_ms=end_ms,page=None,
                         condition='request_failed',**error_details(error)))
                result['failure']=diagnostic
                failure=HistoryError(diagnostic)
                failure.activity=result
                raise failure from None
        return dict(result,complete=True)

    def register_bitget_settings_callback(self, cb):
        """注册 Bitget 设置缓存成功发布后的无参回调（锁外通知）。"""
        with self._bitget_settings_lock:
            self._bitget_settings_callbacks.append(cb)

    @staticmethod
    def _notify_bitget_settings_ready(callbacks):
        for callback in callbacks:
            try:
                callback()
            except Exception:
                pass

    def _native_bitget_settings(self, bitget=None):
        bg = self.bitget if bitget is None else bitget
        return (getattr(type(bg), 'settings', None) is _BITGET_SETTINGS
                and 'settings' not in getattr(bg, '__dict__', {}))

    def bitget_settings_diag(self):
        with self._bitget_settings_lock:
            out = dict(self._bitget_settings_diag)
            out['cache_present'] = self._bitget_settings_cache is not None
            out['writes_inflight'] = self._bitget_leverage_writes_inflight
            out['version'] = self._bitget_settings_version
            return out

    def prewarm_bitget_settings(self, symbol):
        return self._bitget_leverage(symbol, allow_missing=True, publish=True)

    def _bitget_leverage(self, symbol, deadline=None, *, allow_missing=False, use_cached_settings=False,
                         cache_only=False, publish=False, for_write_confirm=False, allow_snapshot_cache=True):
        cached = None
        cached_mono = None
        bg = self.bitget
        bg_mode = getattr(bg, 'mode', None)
        can_cache = publish or self._native_bitget_settings(bg)
        start_wall = start_mono = None
        skip_publish = False
        with self._bitget_settings_lock:
            write_active = self._bitget_leverage_writes_inflight > 0
            if for_write_confirm or not write_active:
                self.bitget_symbol_configs.pop(symbol, None)
            read_epoch = self._bitget_settings_epoch
            entry = self._bitget_settings_cache
            now_wall = self.clock()
            now_mono = time.monotonic()
            if use_cached_settings and deadline is None and (can_cache or cache_only):
                if write_active:
                    self._bitget_settings_diag['cache_miss_write_inflight'] += 1
                elif entry is not None:
                    owner = self._bitget_settings_cache_owner
                    owner_ok = owner is None or (owner[0] is bg and owner[1] == bg_mode)
                    src = self._bitget_settings_cache_source
                    # cache_only 热路径按 allow_snapshot_cache 决定是否复用 snapshot 缓存；写后复核显式禁用 snapshot 源。
                    source_ok = (cache_only and allow_snapshot_cache) or src != 'snapshot'
                    mono = self._bitget_settings_cache_mono
                    wall_ok = 0 <= now_wall - entry[0] < 60
                    mono_ok = mono is None or (0 <= now_mono - mono < 60)
                    if owner_ok and source_ok and wall_ok and mono_ok:
                        cached = entry
                        cached_mono = mono
                        req_seq = self._bitget_settings_cache_seq
                        self._bitget_settings_diag['cache_hit'] += 1
                    elif not owner_ok:
                        self._bitget_settings_diag['cache_miss_owner'] += 1
                    elif source_ok:
                        self._bitget_settings_diag['cache_miss_stale'] += 1
            if cached is None:
                if write_active and not for_write_confirm:
                    # 杠杆写入期间禁止非确认读取争抢发布序号或失效缓存。
                    skip_publish = True
                    req_seq = self._bitget_settings_cache_seq
                    if publish:
                        self._bitget_settings_diag['prewarm_skip_write'] += 1
                else:
                    self._bitget_settings_seq += 1
                    req_seq = self._bitget_settings_seq
                start_wall = now_wall
                start_mono = now_mono
        if cache_only and cached is None:
            with self._bitget_settings_lock:
                self._bitget_settings_diag['cache_miss'] += 1
            raise BitgetLeverageSkipped(symbol, 'settings_cache_miss')
        try:
            try:
                if cached is not None:
                    # cached[1] is already an isolated deepcopy published under lock;
                    # _bitget_config_leverage reads it without mutating it.
                    data = cached[1]
                else:
                    data = bg.settings() if deadline is None else bg.settings(deadline=deadline())
            except Exception:
                raise BitgetLeverageSkipped(symbol, 'settings_read_failed') from None
            leverage = _bitget_config_leverage(data, bg_mode, symbol, allow_missing)
            if deadline is not None:
                deadline()
        except Exception:
            if cached is None and can_cache and not skip_publish:
                with self._bitget_settings_lock:
                    if ((for_write_confirm or self._bitget_leverage_writes_inflight == 0)
                            and self._bitget_settings_epoch == read_epoch
                            and self._bitget_settings_cache_seq <= req_seq):
                        self._invalidate_bitget_settings_locked()
            raise
        confirmed = (for_write_confirm or (deadline is not None and not allow_missing)) and _opening_leverage_allowed(leverage)
        end_wall = self.clock()
        end_mono = time.monotonic()
        if cached is None:
            fresh_response = 0 <= end_wall - start_wall < 60 and 0 <= end_mono - start_mono < 60
        else:
            # 缓存命中在解析后也必须再次复核 60s 双时钟上限，防止解析跨越到期边界后仍放行。
            fresh_response = (0 <= end_wall - cached[0] < 60
                              and (cached_mono is None or 0 <= end_mono - cached_mono < 60))
        cached_copy = deepcopy(data) if (cached is None and can_cache and not skip_publish and fresh_response) else None
        callbacks = ()
        with self._bitget_settings_lock:
            write_ok = for_write_confirm or self._bitget_leverage_writes_inflight == 0
            owner_ok = self.bitget is bg and getattr(self.bitget, 'mode', None) == bg_mode
            if skip_publish:
                # 杠杆写入屏障生效期间：后台 prewarm 直接放弃发布且不动 bitget_symbol_configs；业务读一律 fail-closed。
                if not publish:
                    raise BitgetLeverageSkipped(symbol, 'settings_cache_miss' if cache_only else 'settings_read_failed')
                return leverage
            if not fresh_response:
                if cached is None:
                    self._bitget_settings_diag['stale_response_rejected'] += 1
                    if write_ok and self._bitget_settings_epoch == read_epoch and self._bitget_settings_cache_seq <= req_seq:
                        self._invalidate_bitget_settings_locked()
                    raise BitgetLeverageSkipped(symbol, 'settings_read_failed')
                self._bitget_settings_diag['cache_miss_stale'] += 1
                raise BitgetLeverageSkipped(symbol, 'settings_cache_miss' if cache_only else 'settings_read_failed')
            if not owner_ok:
                raise BitgetLeverageSkipped(symbol, 'settings_read_failed')
            if not write_ok:
                if publish:
                    self._bitget_settings_diag['prewarm_skip_write'] += 1
                    return leverage
                raise BitgetLeverageSkipped(symbol, 'settings_cache_miss' if cache_only else 'settings_read_failed')
            if self._bitget_settings_epoch != read_epoch or self._bitget_settings_cache_seq > req_seq:
                raise BitgetLeverageSkipped(symbol, 'settings_cache_miss' if cache_only else 'settings_read_failed')
            if cached is None and can_cache:
                if confirmed:
                    self._bitget_settings_epoch += 1
                    self._bitget_settings_diag['confirm_publish'] += 1
                elif publish:
                    self._bitget_settings_diag['prewarm_publish'] += 1
                self._bitget_settings_cache = (start_wall, cached_copy)
                self._bitget_settings_cache_mono = start_mono
                self._bitget_settings_cache_owner = (bg, bg_mode)
                self._bitget_settings_cache_source = 'leverage'
                self._bitget_settings_cache_seq = req_seq
                self._bitget_settings_version += 1
                if self._bitget_leverage_writes_inflight == 0:
                    callbacks = tuple(self._bitget_settings_callbacks)
            if leverage is not None:
                self.bitget_symbol_configs[symbol] = dict(marginMode='crossed', leverage=str(leverage))
        if callbacks:
            self._notify_bitget_settings_ready(callbacks)
        return leverage

    def _invalidate_bitget_settings_locked(self):
        had_cache = self._bitget_settings_cache is not None
        self._bitget_settings_epoch += 1
        self._bitget_settings_cache = None
        self._bitget_settings_cache_mono = None
        self._bitget_settings_cache_owner = None
        self._bitget_settings_cache_source = None
        self._bitget_settings_cache_seq = self._bitget_settings_seq
        if had_cache:
            self._bitget_settings_version += 1

    def _read_leverage(self, exchange, symbol, deadline, *, allow_missing=False, for_write_confirm=False):
        if exchange == 'bitget':
            return self._bitget_leverage(symbol, deadline, allow_missing=allow_missing,
                                         for_write_confirm=for_write_confirm)
        # Serialize bulk fee refreshes with exact-symbol observations, so an
        # older in-flight leverage response cannot overwrite a confirmed value.
        if not self._leverage_lock.acquire(timeout=max(0, deadline() - time.monotonic())):
            raise TimeoutError('leverage_deadline')
        try:
            self.leverages.pop(symbol, None)
            data = self.cross.leverage([symbol], deadline=deadline())
            deadline()
            if data == {}:
                # No setting reported for this mapped contract. The same empty
                # response after a write can never confirm the target.
                return None
            leverage = dec(data[symbol])
            if leverage < MIN_OPENING_LEVERAGE:
                raise ValueError('leverage_unknown')
            self.leverages[symbol] = str(leverage)
            return leverage
        finally:
            self._leverage_lock.release()

    def check_instruments(self,instruments,*,use_cached_settings=False,cache_only=False,allow_snapshot_cache=True):
        mismatches = []
        for i in instruments:
            if i.market.key not in self.fees_by_market:
                raise ValueError('actual_fee_missing')
            if i.market.exchange=='bitget':
                leverage = self._bitget_leverage(i.symbol, allow_missing=True,
                                                 use_cached_settings=use_cached_settings, cache_only=cache_only,
                                                 allow_snapshot_cache=allow_snapshot_cache)
                if not self.risk_confirmed:
                    raise ValueError('bitget_risk_units_unconfirmed')
                exchange = 'bitget'
            else:
                exchange = 'crossex'
                try:
                    leverage = dec(self.leverages.get(i.symbol, 0))
                except ValueError:
                    leverage = None  # The bulk cache cannot establish the value.
            if not _opening_leverage_allowed(leverage):
                mismatches.append((exchange, i.symbol))
        if mismatches:
            if cache_only and any(ex == 'crossex' and symbol not in self.leverages for ex,symbol in mismatches):
                # A watch retry needs an observed value to diagnose a mismatch.
                raise ValueError('leverage_set_skipped')
            raise LeverageMismatch(mismatches)

    def ensure_opening_leverage(self, contracts, store, can_open, *, instruments=()):
        any_sent = False
        self.last_ensure_wrote = False
        current = dict(exchange=None, symbol=None, step='start')
        attempt = None
        try:
            deadline = _LeverageDeadline(self.clock)
            targets = {('crossex', i.symbol): _crossex_leverage_target(i.default_leverage)
                       for i in instruments if i.market.exchange != 'bitget'}
            for exchange, symbol in contracts:
                current.update(exchange=exchange, symbol=symbol, step='read_leverage')
                attempt = None
                if exchange == 'bitget':
                    with self._bitget_settings_lock:
                        self.bitget_symbol_configs.pop(symbol, None)
                deadline()
                _check_leverage_cooldown(store, self.clock())
                if not can_open():
                    raise ValueError('leverage_set_skipped')
                before = self._read_leverage(exchange, symbol, deadline, allow_missing=True)
                if _opening_leverage_allowed(before):
                    continue
                venue = self.bitget if exchange == 'bitget' else self.cross
                current['step'] = 'set_and_confirm'
                target = targets.get((exchange, symbol), TARGET_LEVERAGE)
                attempt = _LeverageAttempt(exchange, symbol, venue, store, can_open, self.clock, deadline, before, target)
                notify_callbacks = ()
                try:
                    if exchange == 'bitget':
                        with self._bitget_settings_lock:
                            self._bitget_leverage_writes_inflight += 1
                            self.bitget_symbol_configs.pop(symbol, None)
                            self._invalidate_bitget_settings_locked()
                        if (getattr(type(self), '_read_leverage', None) is Accounts._read_leverage
                                and '_read_leverage' not in self.__dict__):
                            read_fn = lambda ex, sym, dl, *, allow_missing=False: self._read_leverage(
                                ex, sym, dl, allow_missing=allow_missing, for_write_confirm=True)
                        else:
                            read_fn = self._read_leverage
                    else:
                        read_fn = self._read_leverage
                    attempt.set_and_confirm(read_fn)
                except Exception:
                    if exchange == 'bitget':
                        with self._bitget_settings_lock:
                            self.bitget_symbol_configs.pop(symbol, None)
                            self._invalidate_bitget_settings_locked()
                    raise
                finally:
                    if exchange == 'bitget':
                        with self._bitget_settings_lock:
                            self._bitget_leverage_writes_inflight = max(0, self._bitget_leverage_writes_inflight - 1)
                            if (self._bitget_leverage_writes_inflight == 0
                                    and self._bitget_settings_cache is not None):
                                notify_callbacks = tuple(self._bitget_settings_callbacks)
                    any_sent = any_sent or attempt.sent
                if notify_callbacks:
                    self._notify_bitget_settings_ready(notify_callbacks)
            current.update(exchange=None, symbol=None, step='finish')
            deadline()
        except Exception as error:
            outcome = 'leverage_set_failed' if any_sent else 'leverage_set_skipped'
            stage = getattr(attempt, 'stage', None) if current['step'] == 'set_and_confirm' else None
            record_leverage_outcome(store, error, **current, outcome=outcome, stage=stage,
                                    gate_error=getattr(can_open, 'last_error', None))
            raise ValueError(outcome) from None
        finally:
            self.last_ensure_wrote = any_sent

    @staticmethod
    def _validate_position_history_symbols(rows, route, endpoint, start_ms, end_ms):
        if not isinstance(rows, list):
            raise HistoryError(dict(route=route, endpoint=endpoint, from_ms=start_ms,
                                    to_ms=end_ms, condition='response_list_invalid'))
        for row in rows:
            sym = row.get('symbol') if isinstance(row, dict) else None
            if not isinstance(sym, str) or not sym or any(ch.isspace() for ch in sym):
                raise HistoryError(dict(route=route, endpoint=endpoint, from_ms=start_ms,
                                        to_ms=end_ms, condition='row_symbol_missing'))

    def program_activity(self,contracts,start_ms,end_ms):
        """Only funding and independent counters for exact program symbols.

        Bill endpoints document type filters, not symbol filters. Filter exact
        symbols locally as well; never infer that a requested symbol was honored.
        CrossEx multi-contract position history uses one bulk full-pagination read
        plus strict symbol presence validation and local exact filtering; Bitget
        and single-contract reads remain per-symbol.
        """
        cross_symbols = {symbol for r, symbol in contracts if r == 'crossex'}
        bg_symbols = {symbol for r, symbol in contracts if r == 'bitget'}

        def read_cross():
            if not cross_symbols:
                return [], []
            self._check_open()
            book = [r for r in self.cross.funding_records(start_ms, end_ms) if r.get('symbol') in cross_symbols]
            self._check_open()
            if len(cross_symbols) == 1:
                sym = next(iter(cross_symbols))
                raw_rows = self.cross.position_history(start_ms, end_ms, symbol=sym)
                self._validate_position_history_symbols(
                    raw_rows, 'crossex', '/api/v4/crossex/history_positions', start_ms, end_ms)
                rows = [r for r in raw_rows if r['symbol'] == sym]
            else:
                raw_rows = self.cross.position_history(start_ms, end_ms)
                self._validate_position_history_symbols(
                    raw_rows, 'crossex', '/api/v4/crossex/history_positions', start_ms, end_ms)
                rows = [r for r in raw_rows if r['symbol'] in cross_symbols]
            return book, rows

        def _read_bitget_bulk_pos():
            self._check_open()
            raw_rows = self.bitget.position_history(start_ms, end_ms)
            self._validate_position_history_symbols(
                raw_rows, 'bitget', '/api/v3/position/history-position', start_ms, end_ms)
            return [r for r in raw_rows if r['symbol'] in bg_symbols]

        def read_bitget():
            if not bg_symbols:
                return [], []
            self._check_open()
            book = [r for r in self.bitget.funding_records(start_ms, end_ms) if r.get('symbol') in bg_symbols]
            with self._bitget_settings_lock:
                use_bulk = bool(bg_symbols & self._bitget_delisted_pos_symbols)
            if use_bulk:
                return book, _read_bitget_bulk_pos()
            rows = []
            for symbol in sorted(bg_symbols):
                self._check_open()
                try:
                    raw_rows = self.bitget.position_history(start_ms, end_ms, symbol=symbol)
                except HistoryError as err:
                    diag = getattr(err, 'diagnostic', None) or {}
                    if (diag.get('condition') == 'request_failed'
                            and diag.get('error_kind') == 'rejected'
                            and diag.get('api_code') in _BITGET_DELISTED_API_CODES
                            and diag.get('page') == 1
                            and diag.get('from_ms') == start_ms
                            and diag.get('rows_read', 0) == 0):
                        # 已下架历史合约按 symbol 过滤查询必在首窗首页零读取时返回官方下架码（40309/25104）；
                        # 回退无 symbol 全量完整分页 + 严格字段校验 + 本地精确过滤，并对此前已成功拉取的逐币记录做类型严格逐条核对。
                        bulk_rows = _read_bitget_bulk_pos()
                        if rows:
                            bulk_by_id = {r['positionId']: json.dumps(r, sort_keys=True) for r in bulk_rows}
                            if any(bulk_by_id.get(r['positionId']) != json.dumps(r, sort_keys=True) for r in rows):
                                raise HistoryError(dict(
                                    route='bitget',
                                    endpoint='/api/v3/position/history-position',
                                    from_ms=start_ms,
                                    to_ms=end_ms,
                                    condition='bulk_per_symbol_mismatch',
                                )) from None
                        with self._bitget_settings_lock:
                            if len(self._bitget_delisted_pos_symbols) < 256:
                                self._bitget_delisted_pos_symbols.add(symbol)
                        return book, bulk_rows
                    raise
                self._validate_position_history_symbols(
                    raw_rows, 'bitget', '/api/v3/position/history-position', start_ms, end_ms)
                rows.extend(r for r in raw_rows if r['symbol'] == symbol)
            return book, rows

        cross_res, bg_res = self._run_dual(read_cross, read_bitget)
        if not cross_res[0]:
            raise cross_res[1]
        if not bg_res[0]:
            raise bg_res[1]
        cross_book, cross_pos = cross_res[1]
        bg_book, bg_pos = bg_res[1]
        collector = get_history_stats_collector()
        if collector is not None:
            try:
                collector.set_filtered('crossex_book', len(cross_book))
                collector.set_filtered('crossex_position_history', len(cross_pos))
                collector.set_filtered('bitget_book', len(bg_book))
                collector.set_filtered('bitget_position_history', len(bg_pos))
            except Exception:
                pass
        return dict(
            from_ms=start_ms,
            to_ms=end_ms,
            complete=True,
            crossex_trades=[],
            crossex_book=cross_book,
            crossex_position_history=cross_pos,
            bitget_book=bg_book,
            bitget_position_history=bg_pos,
        )
