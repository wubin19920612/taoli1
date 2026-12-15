"""Durable adverse-only funding intervals on mixed raw contracts.

The original merged ledger/counters are still verified before allocation. Closed
intervals charge every expense and credit no income; no quantity ratio is needed.
Sampled program-flat interiors exclude both signs, with adverse transition gaps.
"""
from collections import defaultdict
from tools.fill_sim.core import dec
from .external import route_symbol
from .ownership import ProgramOwnership, program_contracts, journal_positions
from .storage import readonly_non_excluded_orders


OWNERSHIP_KEY = 'program_funding_ownership'
ADVERSE_POLICY = 'adverse_only_mixed_interval'


def _maximum_program_positions(rows):
    """An observation bound only; never authority to send a reduction."""
    net,unconfirmed={},{}
    for row in rows:
        key='|'.join((*route_symbol(row['instrument']),row['position_side']))
        lifecycle=(row['pair_id'],row.get('leg'),key)
        filled=dec(row.get('filled',0))
        net[lifecycle]=net.get(lifecycle,dec(0))+filled*(-1 if row['reduce_only'] else 1)
        if not row['reduce_only'] and row['state'] in ('SENT','ACK','UNKNOWN'):
            unconfirmed[lifecycle]=unconfirmed.get(lifecycle,dec(0))+max(dec(0),dec(row['quantity'])-filled)
    result={}
    for lifecycle,quantity in net.items():
        # A close reported before its entry already consumes some of that
        # entry's maximum possible fill. Do not hide outside inventory in it.
        key=lifecycle[2]
        result[key]=result.get(key,dec(0))+max(dec(0),quantity+unconfirmed.get(lifecycle,dec(0)))
    return result


def _flat_periods_only_extended(old_periods, new_periods):
    if len(old_periods) != len(new_periods):
        return False
    for old_p, new_p in zip(old_periods, new_periods):
        if old_p == new_p:
            continue
        old_last, new_last = old_p.get('last_flat_ms'), new_p.get('last_flat_ms')
        if (old_p.get('to_ms') is not None or new_p.get('to_ms') is not None
                or type(old_last) is not int or type(new_last) is not int
                or new_last < old_last
                or {k: v for k, v in old_p.items() if k != 'last_flat_ms'}
                != {k: v for k, v in new_p.items() if k != 'last_flat_ms'}):
            return False
    return True


def _compute_funding_ownership(store, snapshot, at, orders, *, current=None):
    """Caller holds store.lock; computes next ownership state and clean-timestamp-only flag."""
    projection=ProgramOwnership(store,lambda:at).split(snapshot,pnl=False)
    owned=journal_positions(store)
    if current is None:
        current=list(readonly_non_excluded_orders(store))
    orders_list=orders if isinstance(orders,list) else list(orders)
    stable=orders_list==current
    previous=store.meta(OWNERSHIP_KEY,{})
    prev_contracts=previous.get('contracts',{})
    state=dict(previous,version=4,contracts=dict(prev_contracts))
    now=int(at*1000)
    clean_only=(previous.get('version')==4 and stable)
    orders_by_contract=defaultdict(list)
    for row in current:
        orders_by_contract[route_symbol(row['instrument'])].append(row)
    local_by_contract=defaultdict(dict)
    for k,q in owned.items():
        local_by_contract[tuple(k.split('|')[:2])][k]=q
    remote_by_contract=defaultdict(dict)
    for k,q in projection['positions'].items():
        remote_by_contract[tuple(k.split('|')[:2])][k]=dec(q)
    for contract in sorted(program_contracts(store)):
        name='|'.join(contract)
        old=state['contracts'].get(name,{})
        if now<old.get('last_ms',0):
            continue  # an older in-flight read cannot erase newer evidence
        local=local_by_contract.get(contract,{})
        remote=remote_by_contract.get(contract,{})
        rows=orders_by_contract.get(contract,[])
        origin=min((int(float(r['created_at'])*1000) for r in rows),default=now)
        maximum=_maximum_program_positions(rows)
        mixed=any(q>maximum.get(k,dec(0)) for k,q in remote.items())
        pending=any(r['state'] in ('INTENT','SENT','ACK','UNKNOWN') or r.get('accounting_pending') for r in rows)
        flat=not local and not pending
        flat_periods=[dict(v) for v in old.get('flat_periods',[])]
        entries=sorted(r['cid'] for r in rows if not r['reduce_only'])
        if stable:
            period=next((v for v in reversed(flat_periods) if v['to_ms'] is None),None)
            # Even an entry/exit entirely between samples invalidates the
            # flat gap. Durable new intents count, never just current qty.
            changed=entries!=old.get('entry_cids',entries)
            if period is not None and (not flat or changed):
                period['to_ms']=now
                period=None
            if flat:
                if period is None:
                    period=dict(from_ms=old.get('last_ms',origin),first_flat_ms=now,
                                last_flat_ms=now,to_ms=None)
                    flat_periods.append(period)
                else:
                    period['last_flat_ms']=now
        intervals=[]
        for prior in old.get('intervals',[]):
            interval=dict(prior,policy=ADVERSE_POLICY)
            first,last=interval.get('first_mixed_ms'),interval.get('observed_ms')
            start,end=interval.get('from_ms'),interval.get('to_ms')
            if ('to_ms' not in interval or type(start) is not int or type(first) is not int or type(last) is not int
                    or not start<=first<=last
                    or end is not None and (type(end) is not int or last>end)):
                # Missing old sampling evidence cannot justify any credit.
                # Retain the old evidence, but broaden the adverse boundary
                # to the first durable order instead of refusing forever.
                interval['from_ms']=origin
                interval['legacy_from_order']=True
                if type(end) is not int or end<origin:
                    interval['to_ms']=None
            intervals.append(interval)
        active=next((v for v in reversed(intervals) if v['to_ms'] is None),None)
        if mixed and not flat:
            if active is None:
                start=old.get('last_clean_ms',old.get('last_ms',origin))
                active=dict(from_ms=start,first_mixed_ms=now,to_ms=None,
                            policy=ADVERSE_POLICY)
                intervals.append(active)
            active['observed_ms']=now
        elif stable:
            # The remaining remote quantity may be entirely external after
            # the program flattens. Also close older migrated open intervals,
            # not just the last record, so no legacy gap can strand proof.
            for interval in intervals:
                if interval['to_ms'] is None:
                    interval['to_ms']=now
                    interval['closed_by']='program_flat' if flat else 'clean_sample'
        for interval in intervals:
            if interval.get('closed_by')=='program_flat' and interval['to_ms'] is not None:
                # Beyond the clean flat sample, remaining cash is external
                # until the next program entry. Include its opening ms in
                # program attribution even if the entry is still pending.
                end=interval['to_ms']
                interval['flat_until_ms']=min((int(float(r['created_at'])*1000) for r in rows
                    if not r['reduce_only'] and int(float(r['created_at'])*1000)>=end),default=None)
        record=dict(old,last_ms=now,intervals=intervals,flat_periods=flat_periods)
        if stable:
            record['entry_cids']=entries
        if stable and (not mixed or flat):
            record['last_clean_ms']=now
        state['contracts'][name]=record
        if clean_only:
            prev_rec=prev_contracts.get(name)
            if (prev_rec is None or mixed or intervals!=prev_rec.get('intervals',[])
                    or record.get('entry_cids')!=prev_rec.get('entry_cids')
                    or set(record)!=set(prev_rec)
                    or not _flat_periods_only_extended(prev_rec.get('flat_periods',[]),flat_periods)):
                clean_only=False
    if clean_only and set(state['contracts'])!=set(prev_contracts):
        clean_only=False
    return previous, state, clean_only


def observe_funding_ownership(store,snapshot,at,orders,*,only_if_stable=False):
    """Persist even when history is unavailable or income certification fails."""
    with store.transaction():
        current=list(readonly_non_excluded_orders(store))
        orders_list=orders if isinstance(orders,list) else list(orders)
        if only_if_stable and current != orders_list:
            return
        previous, state, _ = _compute_funding_ownership(store, snapshot, at, orders_list, current=current)
        if state['contracts'] and state!=previous:
            state['revision']=previous.get('revision',0)+1
            store.set_meta(OWNERSHIP_KEY,state)


def flush_funding_ownership(store, observations, *, clear=True):
    """Persist deferred clean ownership samples in order; only clear after COMMIT."""
    if not observations:
        return
    with store.transaction():
        for snap, at, orders in tuple(observations):
            # Deferred entries were proven clean_only at capture time. If the order
            # journal changed in flight (e.g. a normal close reduced maximum qty),
            # skip replaying the stale snapshot to avoid false mixed intervals while
            # keeping last_clean_ms conservatively anchored at the earlier sample.
            observe_funding_ownership(store, snap, at, orders, only_if_stable=True)
    if clear and not getattr(getattr(store, 'db', None), 'in_transaction', False):
        observations.clear()


def record_funding_ownership(store, snapshot, at, orders, pending=None):
    """Defer clean-timestamp-only observations until publish; fail closed on any other change."""
    if pending is None:
        observe_funding_ownership(store, snapshot, at, orders)
        return
    with store.lock:
        previous, state, clean_only = _compute_funding_ownership(store, snapshot, at, orders)
        if not state['contracts'] or state==previous:
            return
        if clean_only:
            pending.append((snapshot, at, orders))
            return
        # Any mixed position, new/closed interval, or structural change flushes
        # earlier clean samples first so last_clean_ms anchors the adverse bound.
        # Only clear pending AFTER the transaction commits cleanly.
        with store.transaction():
            flush_funding_ownership(store, pending, clear=False)
            observe_funding_ownership(store, snapshot, at, orders)
        if not getattr(getattr(store, 'db', None), 'in_transaction', False):
            pending.clear()


def allocate_funding(ownership,route,row,at,value,*,position_window=None):
    """Attribute each bill adversely wherever sample ordering is uncertain."""
    record=ownership.get('contracts',{}).get(route+'|'+row['symbol'],{})
    intervals=record.get('intervals',[])
    if position_window is not None:
        # CrossEx 平仓后延迟补记资费：按绑定的原仓位生命周期 [created_ms, closed_ms] 归属。
        # 仅当原仓位严格位于已证空仓内部且与混仓区间零重叠时归零（绝不启用无界旧版空仓豁免）；
        # 其余一律按不利原则核算：全额计入负支出、永不计入未经逐单归属证明的正收益。
        created_ms, closed_ms = position_window
        mixed_overlap = any(
            v['from_ms'] <= closed_ms and (v['to_ms'] is None or created_ms <= v['to_ms'])
            for v in intervals
        )
        flat_periods = record.get('flat_periods', [])
        if not mixed_overlap and any(
                v['first_flat_ms'] < created_ms and closed_ms < v['last_flat_ms']
                for v in flat_periods):
            return dec(0), True
        return min(value, dec(0)), True
    matches=[v for v in intervals if v['from_ms']<=at and (v['to_ms'] is None or at<=v['to_ms'])]
    if matches:
        # An ongoing mix limits this contract, not the whole account. Complete
        # raw ledger/counter proof still precedes allocation in the caller.
        return min(value,dec(0)),True
    flat=[v for v in record.get('flat_periods',[])
          if v['from_ms']<=at and (v['to_ms'] is None or at<=v['to_ms'])]
    if flat:
        # Both sampled boundaries, and the gaps to the first occupied/flat
        # sample, remain adverse. Only the proved zero-position interior is 0.
        boundary=any(not v['first_flat_ms']<at<v['last_flat_ms'] for v in flat)
        return min(value,dec(0)) if boundary else dec(0),True
    if not matches:
        if not record.get('flat_periods') and any(v.get('closed_by')=='program_flat' and v['to_ms']<at
               and (v.get('flat_until_ms') is None or at<v['flat_until_ms']) for v in intervals):
            return dec(0),True
        return value,False
