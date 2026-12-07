"""Zero-fill evidence for a definitive placement rejection, never UNKNOWN."""
import json
import math

from tools.fill_sim.core import dec
from .baseline import order_rejection_wall_time
from .external import digest


def rejection_identity(row):
    return dict({k:row[k] for k in ('cid','pair_id','instrument','quantity','price',
                                   'side','position_side','reduce_only','created_at','sent_persisted_ms')},
                leg=row.get('leg'))


def empty_rejection(row):
    try:
        return (row['state']=='REJECTED' and row['reason']=='rejected'
                and dec(row['filled'])==0 and row.get('oid') is None
                and row.get('vwap') is None and row.get('fill_ms') is None
                and not row.get('trade_ids') and not row.get('fill_observed_at')
                and row.get('fee') in (None,'0') and row.get('accounting_pending') is False
                and dec(row['sent_persisted_ms'])>0)
    except (KeyError,ValueError,TypeError):
        return False


def zero_rejection(row, source):
    if not empty_rejection(row):
        raise ValueError('rejection_evidence_invalid')
    return dict(row,filled='0',vwap=None,fee='0',fill_ms=None,trade_ids=[],accounting_pending=False,
                zero_fill_evidence=dict(source=source,identity=digest(rejection_identity(row))))


def _finite_pos_ts(val):
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        return None
    f = float(val)
    return f if math.isfinite(f) and f > 0.0 else None


def _strict_audit_loads(raw):
    """严格解析审计事件 JSON：拒绝重复键，杜绝冲突 state 绕过审计校验。"""
    def _no_dup(pairs):
        out = {}
        for k, v in pairs:
            if k in out:
                raise ValueError('duplicate_json_key')
            out[k] = v
        return out
    return json.loads(raw, object_pairs_hook=_no_dup)


def _intent_identity(row):
    return dict({k: row[k] for k in ('cid', 'pair_id', 'instrument', 'quantity', 'price',
                                     'side', 'position_side', 'reduce_only', 'created_at')},
                leg=row.get('leg'), role=row.get('role'), time_in_force=row.get('time_in_force'))


def _legacy_audit_trail(store, row, *, allow_accounting_recovered=False):
    """校验原始订单行与不可变 INTENT* -> SENT -> REJECTED 审计链（均严格禁重复键），并逐事件校验全链时间戳单调不降。"""
    if not empty_rejection(row):
        return False, None
    try:
        if not hasattr(store, 'raw_order'):
            return False, None
        raw_row = store.raw_order(row['cid'])
        if not isinstance(raw_row, str) or _strict_audit_loads(raw_row) != row:
            return False, None
        identity = rejection_identity(row)
        intent_id = _intent_identity(row)
        expected_role = row.get('role')
        expected_tif = row.get('time_in_force')
        sent = rejected = recovered = False
        rejected_at = None
        prev_at = None
        timestamps_ok = True
        last_value = None
        for event in store.order_events(row['cid']):
            value = _strict_audit_loads(event['value'])
            kind = event['kind']
            ev_at = _finite_pos_ts(event.get('at'))
            if ev_at is None or (prev_at is not None and ev_at < prev_at):
                timestamps_ok = False
            else:
                prev_at = ev_at
            if kind == 'INTENT' and not sent:
                if (_intent_identity(value) != intent_id or value.get('state') != 'INTENT'
                        or dec(value['filled']) != 0 or value.get('oid') is not None):
                    return False, None
                continue
            allowed_kinds = ('SENT', 'REJECTED', 'REJECTION_ACCOUNTING_RECOVERED') if allow_accounting_recovered else ('SENT', 'REJECTED')
            if (kind not in allowed_kinds or rejection_identity(value) != identity
                    or value.get('role') != expected_role or value.get('time_in_force') != expected_tif
                    or dec(value['filled']) != 0 or value.get('oid') is not None):
                return False, None
            if kind == 'SENT':
                if sent or rejected or value['state'] != 'SENT':
                    return False, None
                sent = True
            elif kind == 'REJECTED':
                if not sent or rejected or not empty_rejection(value):
                    return False, None
                rejected = True
                rejected_at = ev_at
                last_value = value
            else:
                if not rejected or recovered or not empty_rejection(value):
                    return False, None
                recovered = True
                last_value = value
        if not (sent and rejected and last_value == row):
            return False, None
        return True, (rejected_at if timestamps_ok else None)
    except (ValueError, KeyError, TypeError, ArithmeticError, RecursionError):
        return False, None


def _verified_audit_terminal_ms(row, verified_rejected_at):
    """仅当整条审计链每个事件时间均有限正数且单调不降、且与订单时间一致时返回 terminal_ms；绝不回退 sent_ms。"""
    if verified_rejected_at is None:
        return None
    cand_ms = verified_rejected_at * 1000.0
    if order_rejection_wall_time(dict(row, terminal_ms=cand_ms)) is None:
        return None
    return cand_ms


def legacy_rejection(store,row):
    """Upgrade only a matching SENT -> explicit REJECTED immutable audit trail.

    A hand-edited state, accepted order, positive fill, unknown response or absent
    audit is insufficient. This function performs no transport calls or writes.
    """
    ok, audit_times = _legacy_audit_trail(store, row, allow_accounting_recovered=False)
    if not ok:
        return None
    try:
        upgraded = zero_rejection(row, 'durable_rejection_audit')
        if upgraded.get('terminal_ms') is None:
            cand_ms = _verified_audit_terminal_ms(upgraded, audit_times)
            if cand_ms is not None:
                upgraded['terminal_ms'] = cand_ms
        return upgraded
    except (ValueError, KeyError, TypeError, ArithmeticError):
        return None


def legacy_rejection_terminal_time(store, row):
    """仅为升级前已核实零成交但缺失 terminal_ms 的存量 REJECTED 行从不可变 REJECTED 审计事件补全确认时间。"""
    if row.get('terminal_ms') is not None:
        return None
    ok, audit_times = _legacy_audit_trail(store, row, allow_accounting_recovered=True)
    if not ok:
        return None
    cand_ms = _verified_audit_terminal_ms(row, audit_times)
    if cand_ms is None:
        return None
    return dict(row, terminal_ms=cand_ms)
