"""Non-overridable ceilings and a single admission check for every opening send."""
from contextlib import contextmanager, nullcontext
from decimal import localcontext, MAX_EMAX, MIN_EMIN
from itertools import chain
from functools import lru_cache
import json
import math
import time
from tools.fill_sim.core import dec
from .stops import StopLocks
from .settings import risk_settings
from .position_values import notional_values, key_currency, usd_value
from .program_risk import (PROGRAM_USDC_LIABILITY_GROUPS,
                           USDC_LIABILITY_ZERO_KEY, debt_attribution,
                           program_notionals, require_program_proof)
from .external import route_symbol
from .ownership import MAKER_RESERVED_PHASES


def _exposure_fields(order):
    venue = 'bitget' if order['instrument']['market']['exchange'] == 'bitget' else 'crossex'
    key = '|'.join((venue, order['instrument']['symbol'], order['position_side']))
    filled = dec(order.get('filled', '0'))
    opening = not order['reduce_only']
    pending = opening and order['state'] in ('INTENT', 'SENT', 'ACK', 'UNKNOWN')
    limit = dec(order['price']) if opening else dec(0)
    upper = max(limit, dec(order.get('vwap') or 0)) if opening else dec(0)
    planned = dec(order['quantity']) if pending else filled
    return key, filled if opening else -filled, upper, pending, planned, filled, limit, order.get('pair_id'), order.get('leg'), opening


@lru_cache(maxsize=512)
def _journal_exposure(raw):
    return _exposure_fields(json.loads(raw))


MAX_LEG_USD = dec('150')
MAX_TOTAL_USD = dec('600')
MAX_EQUITY_DROP_USD = dec('150')
DEFAULT_VAR = '/home/ubuntu/wubin/crossex-exec/var'
DEFAULT_ENV = '/home/ubuntu/wubin/crossex-exec/crossex-exec.env'
_MISSING = object()


@contextmanager
def _commit_on_error(store, stops=None):
    """确保阻断债锁与止损停机写入先提交再重抛下游异常；若提交自身失败则恢复 stops.dirty。"""
    if not hasattr(store, 'transaction'):
        yield
        return
    refusal = None
    try:
        with store.transaction():
            try:
                yield
            except Exception as error:
                refusal = error
    except BaseException:
        if stops is not None:
            stops.dirty = True
        raise
    if refusal is not None:
        raise refusal


def _external_liability_prior(store):
    """Warning history is optional; corrupt history must never stop risk checks."""
    try:
        active=store.meta('external_liability_active',False)
        if type(active) is not bool:
            raise ValueError('invalid_external_liability_active')
        prior=store.meta('external_liability_status',[]) if active else []
        if not isinstance(prior,list):
            raise ValueError('invalid_external_liability_status')
        crossed=set()
        for row in prior:
            if (not isinstance(row,list) or len(row) not in (3,5)
                    or not all(isinstance(v,str) and v for v in row[:3])):
                raise ValueError('invalid_external_liability_status')
            if len(row)==5:
                if not isinstance(row[3],str) or dec(row[3])<=0 or type(row[4]) is not bool:
                    raise ValueError('invalid_external_liability_status')
                if row[4]:
                    crossed.add(tuple(row[:4]))
        return active,crossed
    except Exception:
        return False,set()


class HardLimits:
    def __init__(self,store,snapshot,config=None,alert=None,clock=time.time):
        self.store,self.snapshot=store,snapshot
        self.clock=clock
        self.alert=alert
        self.stops=None if alert else StopLocks(store)
        self.lock=store.lock
        self._last_equity_halt=None
        config=config or {}
        self.scope=config.get('CROSSEX_RISK_SCOPE','program')
        if self.scope not in ('program','dedicated_account'):
            raise ValueError('risk_scope_invalid')
        def lowered(name,ceiling):
            value=dec(config.get(name,ceiling))
            if not 0<value<=ceiling:
                raise ValueError('hard_limit_config_invalid')
            return value
        self.leg=lowered('CROSSEX_MAX_LEG_USD',MAX_LEG_USD)
        self.total=lowered('CROSSEX_MAX_TOTAL_USD',MAX_TOTAL_USD)
        self.drop=lowered('CROSSEX_MAX_EQUITY_DROP_USD',MAX_EQUITY_DROP_USD)

    @property
    def program_scope(self):
        # Explicit legacy dedicated-account mode is stricter and only applicable
        # without an external registry. It cannot disable shared-account proof.
        return self.scope=='program' or bool(self.store.meta('external_contracts',{}))

    def liabilities(self,snapshot):
        return (debt_attribution(self.store,snapshot,self.clock()) if self.program_scope
                else dict(external=[],blocking=snapshot['liabilities']))

    def equities(self,snapshot):
        return {v:str(dec(snapshot['equity_by_venue'][v])) for v in ('crossex','bitget')}

    def initialize(self,snapshot):
        equities=self.equities(snapshot)
        if self.store.meta('account_equity_baseline') is None:
            if next(self.store.iter_orders(exclude_states=('SHADOW','UNSENT','INTENT')),None) is not None:
                raise ValueError('account_baseline_missing_with_history')
            self.store.set_meta('account_equity_baseline',equities)
        self.store.event('STARTUP_EQUITY',dict(current=equities,baseline=self.store.meta('account_equity_baseline')))
        self.check_equity(snapshot)

    def _record_zero_usdc_liabilities(self, snapshot):
        """当白名单 USDC 域被明确观测到零负债时，推进其零负债锚点时间戳，防已还清的历史亏损被后续无关借款复用。"""
        if not self.program_scope:
            return
        try:
            assets = snapshot.get('raw_accounts', {}).get('crossex', {}).get('assets')
            if not isinstance(assets, list):
                return
            captured = snapshot.get('captured_at')
            stamp = float(captured) if type(captured) in (int, float) and math.isfinite(captured) else float(self.clock())
            liab_groups = {
                (d.get('exchange_type'), d.get('coin'))
                for d in snapshot.get('liabilities', ())
                if d.get('route') == 'crossex'
            }
            anchors = dict(self.store.meta(USDC_LIABILITY_ZERO_KEY, {}) or {})
            changed = False
            for grp in PROGRAM_USDC_LIABILITY_GROUPS:
                if grp in liab_groups:
                    continue
                matched = [a for a in assets if (a.get('exchange_type'), a.get('coin')) == grp]
                if len(matched) == 1 and dec(matched[0].get('liability', 0)) == 0:
                    key = f"{grp[0]}|{grp[1]}"
                    prev = anchors.get(key)
                    if prev is None or prev < stamp:
                        has_newer_order = any(
                            o['instrument']['market']['exchange'].upper() == grp[0]
                            and o['instrument'].get('spec', {}).get('quote') == grp[1]
                            and (prev is None or float(o.get('fill_ms') or (o.get('created_at', 0) * 1000)) > prev * 1000)
                            for o in self.store.iter_orders(exclude_states=('SHADOW', 'UNSENT'))
                        )
                        if prev is None or has_newer_order:
                            anchors[key] = stamp
                            changed = True
            if changed:
                self.store.set_meta(USDC_LIABILITY_ZERO_KEY, anchors)
        except Exception:
            pass

    def _stops_owner(self):
        return (self.stops if self.stops is not None
                else getattr(getattr(self.alert, '__self__', None), 'stops', None))

    def check_equity(self,snapshot,*,persist_unchanged=True):
        with self.lock:
            return self._check_equity(snapshot,persist_unchanged=persist_unchanged)

    def _check_equity(self,snapshot,*,persist_unchanged=True):
        equities=self.equities(snapshot)
        baseline=self.store.meta('account_equity_baseline')
        if baseline is None:
            raise ValueError('account_baseline_missing')
        snap_liabs=snapshot['liabilities']
        snap_ver=snapshot.get('snapshot_version')
        if persist_unchanged:
            self.store.set_meta('account_equity_current',equities)
            self.store.set_meta('liabilities',snap_liabs)
            self._record_zero_usdc_liabilities(snapshot)
            debts=self.liabilities(snapshot)
            self.store.set_meta('liability_attribution',dict(debts,snapshot_version=snap_ver,at=self.clock()))
        else:
            self._record_zero_usdc_liabilities(snapshot)
            cur_eq=self.store.meta('account_equity_current',_MISSING)
            cur_liab=self.store.meta('liabilities',_MISSING)
            eq_changed=cur_eq!=equities
            liab_changed=cur_liab!=snap_liabs
            try:
                debts=self.liabilities(snapshot)
            except BaseException:
                if eq_changed or liab_changed:
                    with _commit_on_error(self.store):
                        if eq_changed:
                            self.store.set_meta('account_equity_current',equities)
                        if liab_changed:
                            self.store.set_meta('liabilities',snap_liabs)
                raise
            cur_attr=self.store.meta('liability_attribution',_MISSING)
            expected_attr=dict(debts,snapshot_version=snap_ver)
            attr_same=(isinstance(cur_attr,dict)
                       and set(cur_attr.keys())==set(expected_attr.keys())|{'at'}
                       and type(cur_attr.get('at')) in (int,float)
                       and math.isfinite(cur_attr['at'])
                       and all(cur_attr.get(k)==v for k,v in expected_attr.items()))
            if eq_changed or liab_changed or not attr_same:
                tx=self.store.transaction() if hasattr(self.store,'transaction') else nullcontext()
                with tx:
                    if eq_changed:
                        self.store.set_meta('account_equity_current',equities)
                    if liab_changed:
                        self.store.set_meta('liabilities',snap_liabs)
                    if not attr_same:
                        self.store.set_meta('liability_attribution',dict(expected_attr,at=self.clock()))
        try:
            previous,crossed=_external_liability_prior(self.store)
            if debts['external']:
                from .alerts import emit
                try:
                    status=[]
                    for row in debts['external']:
                        state=[row['route'],row['exchange_type'],row['coin']]
                        if 'allowance_cap' in row:
                            cap,amount=dec(row['allowance_cap']),dec(row['liability'])
                            state.append(row['allowance_cap'])
                            # Multiplication by a one-digit integer needs at most
                            # one extra digit, regardless of the ambient context.
                            with localcontext() as context:
                                context.prec=max(len(cap.as_tuple().digits),len(amount.as_tuple().digits))+1
                                context.Emax,context.Emin,context.clamp=MAX_EMAX,MIN_EMIN,0
                                above=amount*5>cap*4
                            # Warn once on the first >80% crossing for this active cap;
                            # small oscillations around the threshold do not re-arm it.
                            state.append(tuple(state) in crossed or above)
                        status.append(state)
                    status.sort()
                    allowance_only=all('allowance_cap' in row for row in debts['external'])
                except Exception:
                    # A failed noise-reduction calculation means warn again, never
                    # skip the blocking, equity or subsequent margin protections.
                    previous,status,allowance_only=False,None,False
                emit(self.store,self.clock,'external_liability',{'assets':debts['external']},
                     event_kind='EXTERNAL_LIABILITY',status=status,new_incident=not previous,
                     active_key='external_liability_active',
                     repeat_after=None if allowance_only else 3600,status_key='external_liability_status',
                     retry_on_failure=True,
                     sink=getattr(getattr(self.alert,'__self__',None),'alert_sink',None))
            elif previous:
                with self.store.transaction():
                    self.store.set_meta('external_liability_active',False)
                    self.store.set_meta('external_liability_status',[])
                    self.store.event('EXTERNAL_LIABILITY_CLEARED')
        except Exception as error:
            # Warning persistence and delivery are never prerequisites for debt
            # locks, equity halts or the caller's subsequent margin protection.
            try:
                self.store.event('ALERT_INTERNAL_ERROR',dict(reason='external_liability',
                                                           error_kind=type(error).__name__))
            except Exception:
                pass
        if debts['blocking']:
            tx=_commit_on_error(self.store,self._stops_owner()) if not persist_unchanged else nullcontext()
            with tx:
                if self.alert:
                    self.alert('account_liability',details={'assets':debts['blocking']},event_kind='ACCOUNT_LIABILITY')
                else:
                    if 'account_liability' not in self.stops.reasons:
                        self.store.event('ACCOUNT_LIABILITY',{'assets':snapshot['liabilities']})
                    self.stops.add('account_liability')
        threshold=min(self.drop,MAX_EQUITY_DROP_USD,dec(risk_settings(self.store)['max_equity_drop_usd']))
        loss=None
        if self.program_scope:
            try:
                loss=require_program_proof(self.store,snapshot,self.clock())
            except (KeyError,TypeError,ValueError,ArithmeticError):
                # Unknown is not zero. Opening checks require the proof; this
                # observation may still enforce liability and margin protection.
                return False
            breached=['program'] if dec(loss['program_total'])<=-threshold else []
        else:
            breached=[v for v in equities if dec(baseline[v])-dec(equities[v])>=threshold]
        if breached:
            # The coordinator flattens AFTER concurrent IOC workers join. Never
            # close an in-flight pair recursively from inside a send callback.
            tx=_commit_on_error(self.store,self._stops_owner()) if not persist_unchanged else nullcontext()
            new_halt=None
            with tx:
                if self.store.meta('state')!='HALTED':
                    self.store.set_meta('state','HALTING')
                    self.store.set_meta('halt_reason','account_equity_drop')
                values=dict(venues=breached,current=equities,baseline=baseline)
                if loss:
                    values.update(scope='program',program_total=loss['program_total'],snapshot_version=loss['snapshot_version'])
                if self.alert:
                    self.alert('account_equity_drop',details=values,event_kind='EQUITY_HALT')
                else:
                    if values!=self._last_equity_halt:
                        self.store.event('EQUITY_HALT',values)
                        new_halt=values
                    self.stops.add('account_equity_drop')
            if new_halt is not None:
                self._last_equity_halt=new_halt
        return bool(breached)

    def exposure(self,snapshot,intent=None):
        # 父单预留与订单覆盖必须属于同一账本时点。
        with self.lock:
            return self._exposure(snapshot, intent)

    def _exposure(self,snapshot,intent):
        orders = (self.store.exposure_rows(_journal_exposure) if hasattr(self.store, 'exposure_rows')
                  else map(_exposure_fields, self.store.iter_orders(exclude_states=('SHADOW', 'UNSENT'))))
        if intent is not None and self.store.order(intent['cid']) is None:
            orders = chain(orders, [_exposure_fields(dict(intent, state='INTENT', filled='0'))])
        positions,pending={},dec(0)
        reservations = {p['id']: p for p in self.store.iter_pairs(active=True)
                        if p.get('entry_mode') == 'maker_taker' and p.get('maker_phase') in MAKER_RESERVED_PHASES
                        and p.get('maker_reservation') is not None}
        covered = {}
        now=self.clock()
        def converted(key,amount):
            return usd_value(amount,key_currency(key),snapshot.get('external_fx',{}),now,upper=True)
        zero = dec(0)
        for key, delta, upper, is_pending, planned, filled, limit, pair_id, leg, opening in orders:
            qty, price = positions.get(key, (zero, zero))
            positions[key] = (qty + delta, max(price, upper))
            if opening and pair_id in reservations:
                allocation = (pair_id, leg)
                covered[allocation] = covered.get(allocation, zero) + planned
            if is_pending:
                pending += converted(key, max(zero, planned-filled) * limit)
        for pair_id, pair in reservations.items():
            reservation = pair['maker_reservation']
            for leg, side in enumerate(('long', 'short')):
                quantity = dec(reservation['reserved_leg_native_qty'][leg])
                upper = dec(reservation['reserved_upper_price'][leg])
                if min(quantity, upper) <= 0:
                    raise ValueError('invalid_maker_reservation')
                key = '|'.join((*route_symbol(pair['instruments'][leg]), side))
                remainder = max(dec(0), quantity - covered.get((pair_id, leg), dec(0)))
                pending += converted(key, remainder * upper)
        view=program_notionals(self.store,snapshot,now) if self.program_scope else snapshot
        notionals={k:dec(v) for k,v in notional_values(view,now).items()}
        if any(v<0 for v in notionals.values()):
            raise ValueError('negative_notional')
        for key,(qty,price) in positions.items():
            notionals[key]=max(notionals.get(key,dec(0)),converted(key,max(qty,dec(0))*price))
        return sum(notionals.values(),dec(0))+pending

    def check_order(self,intent):
        # Closing intents do not require risk-read availability or notional room.
        if intent['reduce_only']:
            return
        with self.lock:
            snapshot=self.snapshot()  # Engine supplies a <=10s cache; never private I/O here.
            reserved = intent.get('role') == 'hedge_open' and intent.get('reserved_hedge_authorized') is True
            pair=self.store.get_pair(intent['pair_id']) or {}
            if reserved:
                from .maker import authorize_reserved_hedge
                # 每次发送前绑定当前快照与原始委托，布尔标记本身不授予权限。
                authorize_reserved_hedge(self.store, self, snapshot, pair, intent, self.clock())
            breached=False if reserved else self.check_equity(snapshot)
            venue='bitget' if intent['instrument']['market']['exchange']=='bitget' else 'crossex'
            key='|'.join((venue,intent['instrument']['symbol'],intent['position_side']))
            notional=usd_value(dec(intent['quantity'])*dec(intent['price']),key_currency(key),
                               snapshot.get('external_fx',{}),self.clock(),upper=True)
            total=self.exposure(snapshot,intent)
            values=pair.get('config_at_open',{}).get('values',{})
            if breached or self.store.meta('state') in ('HALTING','HALTED'):
                raise ValueError('account_equity_halt')
            if self.liabilities(snapshot)['blocking']:
                raise ValueError('account_liability')
            cap = min(self.leg, MAX_LEG_USD, dec(values.get('order_usd_max', MAX_LEG_USD)))
            maker = pair.get('entry_mode') == 'maker_taker' or intent.get('role') in ('maker_open', 'hedge_open')
            if intent.get('role') == 'hedge_open':
                cap = min(cap, dec((pair.get('maker_reservation') or {}).get('hedge_max_usd', 0)))
            elif maker:
                cap = min(cap, dec(values.get('maker_order_usd_max', 15)))
            if notional>cap:
                raise ValueError('leg_notional_limit')
            if total>min(self.total,MAX_TOTAL_USD,dec(values.get('max_total_open_usd',MAX_TOTAL_USD))):
                raise ValueError('total_notional_limit')
            if any(m is not None and dec(m)<2 for m in snapshot['margins']):
                self.store.set_meta('flatten_requested',True)
            if len(snapshot['margins'])!=2 or any(m is None or dec(m)<3 for m in snapshot['margins']):
                raise ValueError('margin_open_limit')
            if (self.program_scope or maker) and not reserved:
                proof=require_program_proof(self.store,snapshot,self.clock())
                settings=risk_settings(self.store)
                if (dec(proof['program_daily'])<=-dec(settings['daily_loss_stop_usd'])
                        or dec(proof['program_total'])<=-dec(settings['total_loss_stop_usd'])):
                    raise ValueError('runtime_loss_limit')
