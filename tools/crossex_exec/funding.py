"""Independent lifetime funding counters checked against contract cash ledgers.

Cash balances only constrain the sum of a venue/coin domain. They cannot prove
that offsetting funding on two different contracts was returned by the ledger.
Current and fully closed position counters supply the second observation.
"""
from collections import defaultdict
from types import MappingProxyType
from weakref import WeakKeyDictionary

from tools.fill_sim.core import dec
from ._parse import decimal_context_key, method_unhooked, stage3d_perf_fast_path_enabled
from .accounts import remote_positions
from .position_values import position_identity
from .external import route_symbol, digest
from .cash_identity import cash_identity
from .storage import (
    Store,
    _ORIG_STORE_CACHED_NON_EXCLUDED_ORDERS,
    _ORIG_STORE_ITER_ORDERS,
    _ORIG_STORE_ITER_ORDERS_IMPL,
    _ORIG_STORE_ITER_ORDERS_READONLY,
    _ORIG_STORE_ORDERS_FULL_VERSION,
    _ORIG_STORE_PAGES,
    _ORIG_STORE_SAVE_ORDER,
    readonly_non_excluded_orders,
)

_FUNDING_CONTINUITY_ORDER_CACHE = WeakKeyDictionary()
_ORIG_FUNDING_ROUTE_SYMBOL = route_symbol


DAILY_PROOF_VERSION = 1
DAILY_PROOF_SOURCES = frozenset(('initial_flat', 'audited_baseline', 'daily_continuity'))
# 2026-12-14 东京现网 UTA 实证：Bitget 撮合与仓位账本异步落库，开仓成交 createdTime 可早于
# position/history-position.createdTime（实测 MOVRUSDT 差 1ms）。仅放行 bitget 非减仓单
# 在同一 UTC 小时内、且未跨越任何平仓/他单开仓/实际资金费结算的 <=50ms 因果建仓滞后。
BITGET_POSITION_CREATE_LAG_MS = 50
# 2026-12-14 东京现网 CrossEx 实证：平仓结算先写 position_history.update_time、1ms 后写成交
# fill_ms（实测 BINANCE_FUTURE_JOE_USDT 差 1ms）。仅放行 crossex 减仓单在同 UTC 小时内、
# 本 pair_id 开仓明确归属目标历史仓位且 [closed_ms, at] 区间无新开仓/他单平仓/新仓位/资金费结算的 <=50ms 因果平仓滞后。
CROSSEX_POSITION_CLOSE_LAG_MS = 50
# 2026-12-15 东京现网 CrossEx 实证：平仓（COMPLETE_CLOSED）后若命中同一整点延迟资费批次，
# CrossEx 会在 account_book 异步补记 FUNDING_FEE（business_id=<position_id>_<settle_sec>，
# 实测 BINANCE/GATE_FUTURE_AIA_USDT 平仓后 254s/269s 入账），但永久不回写 history_positions.funding_fee。
# 严格限定为 CEX 非 DEX USDT 合约、单 UTC 小时内建仓并平仓、history_positions.funding_fee=='0'、
# 零持仓期流水、单仓单笔延迟补记，且触及补偿的合约须通过逐仓完整性校验。
CROSSEX_POST_CLOSE_FUNDING_LAG_MS = 3600_000
_CROSSEX_POST_CLOSE_EXCHANGES = frozenset(('BINANCE', 'GATE', 'BYBIT', 'OKX', 'BITGET'))


def _parse_crossex_funding_business_id(business_id):
    """严格解析 CrossEx FUNDING_FEE 的 business_id='<position_id>_<settle_sec>'。"""
    if not isinstance(business_id, str) or '_' not in business_id:
        return None
    pos_id, sec_raw = business_id.rsplit('_', 1)
    if not pos_id or '|' in pos_id or not (sec_raw.isascii() and sec_raw.isdecimal()):
        return None
    settle_sec = int(sec_raw)
    if settle_sec <= 0 or settle_sec % 3600 != 0:
        return None
    return pos_id, settle_sec


def _is_standard_crossex_usdt_future(identity, raw_row):
    """仅允许已实证的主流 CEX 非 DEX USDT 永续合约，杜绝 Hyperliquid 等 DEX tag 身份混淆。"""
    if raw_row is not None and (raw_row.get('tag') or raw_row.get('dex')):
        return False
    return (identity.get('route') == 'crossex'
            and identity.get('dex') == ''
            and identity.get('exchange_type') in _CROSSEX_POST_CLOSE_EXCHANGES
            and identity.get('quote') == 'USDT'
            and identity.get('business') == 'FUTURE')


def _crossex_post_close_funding(
    after, before, activity, seen_ids, epoch, *, prior_reconciled=None, strict_raise=True, mismatch_error='funding_counter_ledger_mismatch'
):
    """校验并返回 CrossEx 已平仓位后异步补记于 account_book 的单笔延迟 FUNDING_FEE。

    返回 (reconciled, all_reconciled_keys)：
    - reconciled: list[(row_id, contract, at_ms, value, created_ms, closed_ms)]（仅新增行），不修改 after[key]['value']；
    - all_reconciled_keys: dict[f"{pos_id}_{settle_sec}", row_id]（含历史已证与本轮新证），供 checkpoint/anchor 跨午夜防重。

    只要某合约存在任何平仓后延迟候选（at > closed_ms），该合约即进入严格逐仓完整性校验，
    任一冲突或校验失败立即显式抛出 mismatch_error，绝不静默回退到合约净额认证！
    """
    from_ms = activity.get('from_ms')
    to_ms = activity.get('to_ms')
    if type(from_ms) is not int or type(to_ms) is not int:
        return [], {}
    prior_map = dict(prior_reconciled or {})

    raw_hist_by_pos_id = {}
    ambiguous_raw = set()
    for raw_pos in activity.get('crossex_position_history', ()):
        if raw_pos.get('closed_type') != 'COMPLETE_CLOSED':
            continue
        pid = raw_pos.get('position_id')
        if not isinstance(pid, str) or not pid:
            continue
        if pid in raw_hist_by_pos_id:
            ambiguous_raw.add(pid)
        else:
            raw_hist_by_pos_id[pid] = raw_pos
    for pid in ambiguous_raw:
        raw_hist_by_pos_id.pop(pid, None)

    by_pos_id = {}
    all_pos_by_id = defaultdict(list)
    positions_by_contract = defaultdict(list)
    ambiguous_pos_ids = set()
    conflicted_contracts = set()

    for key, pos in after.items():
        if not key.startswith('crossex|'):
            continue
        pos_id = key.rsplit('|', 1)[1]
        all_pos_by_id[pos_id].append(pos)
        if pos_id in by_pos_id:
            ambiguous_pos_ids.add(pos_id)
            conflicted_contracts.add(pos['contract'])
            conflicted_contracts.add(by_pos_id[pos_id]['contract'])
        else:
            by_pos_id[pos_id] = pos
            positions_by_contract[pos['contract']].append((key, pos_id, pos))
    for pos_id in ambiguous_pos_ids:
        by_pos_id.pop(pos_id, None)

    in_life_rows = defaultdict(list)
    post_close_candidates = defaultdict(list)
    all_rows_by_pos_id = defaultdict(list)
    seen_row_ids = {}
    seen_pos_settle = {}
    post_close_touched_contracts = set()

    for row in activity.get('crossex_book', ()):
        if row.get('statement_type') != 'FUNDING_FEE':
            continue
        row_contract = None
        try:
            book_ident = cash_identity(row)
            if row.get('coin') != book_ident['quote']:
                raise ValueError('funding_currency_mismatch')
            row_contract = '|'.join(('crossex', row['symbol'], row['coin']))
            at = milliseconds(row['create_time'])
            value = dec(row['change'])
        except (KeyError, TypeError, ValueError, ArithmeticError):
            if isinstance(row.get('symbol'), str) and isinstance(row.get('coin'), str):
                conflicted_contracts.add('|'.join(('crossex', row['symbol'], row['coin'])))
            continue

        row_id = row.get('id')
        bid_raw = row.get('business_id')

        # P1-01 前置跨滚窗防重：即便原仓位已滚出窗口，历史已证 business_id 换 row_id 立即抛错
        if isinstance(bid_raw, str):
            prior_rid = prior_map.get(bid_raw)
            if prior_rid is not None and prior_rid != row_id:
                if strict_raise:
                    raise ValueError(mismatch_error)
                conflicted_contracts.add(row_contract)
            if '_' in bid_raw:
                raw_pid, raw_sec = bid_raw.rsplit('_', 1)
                if raw_pid and raw_sec.isascii() and raw_sec.isdecimal():
                    norm_bid = f'{raw_pid}_{int(raw_sec)}'
                    prior_norm = prior_map.get(norm_bid)
                    if prior_norm is not None and prior_norm != row_id:
                        if strict_raise:
                            raise ValueError(mismatch_error)
                        conflicted_contracts.add(row_contract)
            else:
                raw_pid = bid_raw
            # P0-01 + P1-02 前置候选触及登记（先于 row_id 去重、非整点与歧义 ID 过滤，杜绝回退净额认证）
            for touched_pos in all_pos_by_id.get(raw_pid, ()):
                if touched_pos['closed_ms'] is not None and at > touched_pos['closed_ms']:
                    post_close_touched_contracts.add(touched_pos['contract'])
                    post_close_touched_contracts.add(row_contract)

        # P1-02：重复 row_id 双向标冲突（候选触及已登记，彻底消除顺序依赖）
        if row_id in seen_row_ids:
            conflicted_contracts.add(row_contract)
            conflicted_contracts.add(seen_row_ids[row_id])
            continue
        seen_row_ids[row_id] = row_contract

        parsed = _parse_crossex_funding_business_id(bid_raw)
        if parsed is None:
            conflicted_contracts.add(row_contract)
            continue
        pos_id, settle_sec = parsed

        # P1-02：跨合约/同合约重复 (pos_id, settle_sec) 双向标记首次与后续合约冲突
        if (pos_id, settle_sec) in seen_pos_settle:
            conflicted_contracts.add(row_contract)
            conflicted_contracts.add(seen_pos_settle[(pos_id, settle_sec)])
            continue
        seen_pos_settle[(pos_id, settle_sec)] = row_contract

        pos = by_pos_id.get(pos_id)
        if pos is None or pos['contract'] != row_contract or at < pos['created_ms']:
            conflicted_contracts.add(row_contract)
            if pos is not None:
                conflicted_contracts.add(pos['contract'])
            continue
        all_rows_by_pos_id[pos_id].append((row_id, settle_sec, at, value, row_contract, book_ident, row))
        if pos['closed_ms'] is not None and at > pos['closed_ms']:
            post_close_candidates[pos_id].append((row_id, settle_sec, at, value, row_contract, book_ident, row))
            post_close_touched_contracts.add(pos['contract'])
        else:
            in_life_rows[pos_id].append((row_id, settle_sec, at, value, row_contract, book_ident, row))

    if not post_close_touched_contracts:
        return [], prior_map

    reconciled = []
    merged_keys = dict(prior_map)

    for contract in post_close_touched_contracts:
        if contract in conflicted_contracts:
            if strict_raise:
                raise ValueError(mismatch_error)
            continue
        contract_reconciled = []
        contract_new_keys = {}
        for key, pos_id, pos in positions_by_contract[contract]:
            created_ms = pos['created_ms']
            closed_ms = pos['closed_ms']
            pos_val = dec(pos['value'])
            cands = post_close_candidates.get(pos_id, ())
            if cands:
                if len(cands) != 1 or in_life_rows.get(pos_id) or pos_val != 0 or closed_ms is None:
                    if strict_raise:
                        raise ValueError(mismatch_error)
                    contract_reconciled = None
                    break
                row_id, settle_sec, at, value, row_contract, book_ident, raw_book = cands[0]
                if not _is_standard_crossex_usdt_future(book_ident, raw_book):
                    if strict_raise:
                        raise ValueError(mismatch_error)
                    contract_reconciled = None
                    break
                if pos_id in ambiguous_raw:
                    if strict_raise:
                        raise ValueError(mismatch_error)
                    contract_reconciled = None
                    break
                raw_pos = raw_hist_by_pos_id.get(pos_id)
                if raw_pos is not None:
                    try:
                        pos_ident = position_identity('crossex', raw_pos['symbol'], raw_pos)
                    except (KeyError, TypeError, ValueError):
                        if strict_raise:
                            raise ValueError(mismatch_error)
                        contract_reconciled = None
                        break
                    if not _is_standard_crossex_usdt_future(pos_ident, raw_pos) or pos_ident != book_ident:
                        if strict_raise:
                            raise ValueError(mismatch_error)
                        contract_reconciled = None
                        break
                # 完整窗口覆盖，或 External 午夜滚窗前已认证封存于 before（含持仓中建锚或平仓后建锚）的零资费单小时仓位
                in_window = from_ms <= created_ms <= closed_ms <= to_ms
                before_row = before.get(key)
                archived_before = (
                    before_row is not None
                    and before_row.get('contract') == row_contract
                    and before_row.get('created_ms') == created_ms
                    and dec(before_row['value']) == 0
                    and (
                        (before_row.get('closed_ms') == closed_ms and closed_ms < from_ms)
                        or (before_row.get('closed_ms') in (None, closed_ms)
                            and created_ms < from_ms <= closed_ms <= to_ms)
                    )
                )
                if not (in_window or archived_before):
                    if strict_raise:
                        raise ValueError(mismatch_error)
                    contract_reconciled = None
                    break
                settle_hour = settle_sec // 3600
                if not (created_ms // 3600000 == settle_hour
                        and closed_ms // 3600000 == settle_hour
                        and at // 3600000 == settle_hour
                        and closed_ms < at <= to_ms
                        and 0 < at - closed_ms < CROSSEX_POST_CLOSE_FUNDING_LAG_MS):
                    if strict_raise:
                        raise ValueError(mismatch_error)
                    contract_reconciled = None
                    break
                # P1-01：跨窗口防重——同一 (pos_id, settle_sec) 绝不允许以不同 row_id 二次补偿
                bid_key = f'{pos_id}_{settle_sec}'
                prior_rid = prior_map.get(bid_key)
                if prior_rid is not None and prior_rid != row_id:
                    if strict_raise:
                        raise ValueError(mismatch_error)
                    contract_reconciled = None
                    break
                contract_new_keys[bid_key] = row_id
                if value and row_id not in seen_ids:
                    if at < epoch:
                        if strict_raise:
                            raise ValueError(mismatch_error)
                        contract_reconciled = None
                        break
                    contract_reconciled.append((row_id, row_contract, at, value, created_ms, closed_ms))
            else:
                # 逐仓核验同合约所有其他仓位（P1-03：结算整点必须落于仓位生命周期小时区间内）
                pos_rows = all_rows_by_pos_id.get(pos_id, ())
                upper_ms = closed_ms if closed_ms is not None else to_ms
                start_hour = created_ms // 3600000
                end_hour = upper_ms // 3600000
                if any(not (start_hour <= r[1] // 3600 <= end_hour
                            and created_ms <= r[2] <= upper_ms
                            and r[2] // 3600000 == r[1] // 3600)
                       for r in pos_rows):
                    if strict_raise:
                        raise ValueError(mismatch_error)
                    contract_reconciled = None
                    break
                if from_ms <= created_ms:
                    if sum((r[3] for r in pos_rows), dec(0)) != pos_val:
                        if strict_raise:
                            raise ValueError(mismatch_error)
                        contract_reconciled = None
                        break
                    if key in before:
                        expected_delta = pos_val - dec(before[key]['value'])
                        actual_delta = sum((r[3] for r in pos_rows if r[0] not in seen_ids), dec(0))
                        if actual_delta != expected_delta:
                            if strict_raise:
                                raise ValueError(mismatch_error)
                            contract_reconciled = None
                            break
                elif key in before:
                    expected_delta = pos_val - dec(before[key]['value'])
                    actual_delta = sum((r[3] for r in pos_rows if r[0] not in seen_ids), dec(0))
                    if actual_delta != expected_delta:
                        if strict_raise:
                            raise ValueError(mismatch_error)
                        contract_reconciled = None
                        break
                else:
                    if strict_raise:
                        raise ValueError(mismatch_error)
                    contract_reconciled = None
                    break
        if contract_reconciled is not None:
            reconciled.extend(contract_reconciled)
            merged_keys.update(contract_new_keys)
    return reconciled, merged_keys


def crossex_post_close_funding_bindings(anchor, snapshot):
    """返回已通过 CrossEx 平仓后延迟资费校验的流水归属映射 {row_id: (created_ms, closed_ms)}。"""
    before = {k: dict(row, settled_ms=row.get('settled_ms'))
              for k, row in anchor['funding_positions'].items()}
    after = funding_positions(snapshot)
    activity = snapshot['activity']
    for key, row in before.items():
        if key not in after and row['closed_ms'] is not None and row['closed_ms'] < activity['from_ms']:
            after[key] = row
    reconciled, _ = _crossex_post_close_funding(
        after, before, activity, frozenset(), 0,
        prior_reconciled=anchor.get('post_close_funding_keys'),
        strict_raise=True,
    )
    return {
        row_id: (created_ms, closed_ms)
        for row_id, _, _, _, created_ms, closed_ms in reconciled
    }


def crossex_post_close_funding_keys(snapshot, *, prior_reconciled=None):
    """为新建立或滚动的 anchor 采集已认证平仓后延迟资费的 {pos_id_settle_sec: row_id} 防重指纹。"""
    after = funding_positions(snapshot)
    activity = snapshot['activity']
    _, merged = _crossex_post_close_funding(
        after, {}, activity, frozenset(), 0,
        prior_reconciled=prior_reconciled,
        strict_raise=False,
    )
    return merged


def certify_daily(value, source, equity_revision):
    """Called only after a new explicit epoch or a proven daily interval.

    Bind all epoch contents, including carried loss and the history index. This
    is a local provenance/integrity marker, not a signature from the exchange.
    Never call this as a legacy database migration.
    """
    if source not in DAILY_PROOF_SOURCES:
        raise ValueError('funding_proof_source_invalid')
    value = {k:v for k,v in value.items() if k != 'funding_daily_proof'}
    proof = dict(version=DAILY_PROOF_VERSION, source=source, equity_revision=equity_revision,
                 payload_hash=digest(value))
    return dict(value, funding_daily_proof=proof)


def require_daily_proof(value, equity_revision):
    proof = value.get('funding_daily_proof', {})
    if (not isinstance(proof, dict) or type(proof.get('version')) is not int
            or proof.get('version') != DAILY_PROOF_VERSION
            or proof.get('source') not in DAILY_PROOF_SOURCES
            or proof.get('equity_revision') != equity_revision
            or proof.get('payload_hash') != digest({k:v for k,v in value.items()
                                                    if k != 'funding_daily_proof'})):
        raise ValueError('funding_utc_boundary_unproven')


def milliseconds(value):
    if isinstance(value,bool):
        raise ValueError('funding_time_invalid')
    value=dec(value)
    if value<0 or value!=value.to_integral_value():
        raise ValueError('funding_time_invalid')
    return int(value)


_ORIG_FUNDING_MILLISECONDS = milliseconds


def _fc_resolve_cache_store(store):
    """解析可用于 funding_continuity 订单缓存的底层原生 Store（支持未 hook 的受控委托如 _FundingStore）。"""
    if (not stage3d_perf_fast_path_enabled()
            or route_symbol is not _ORIG_FUNDING_ROUTE_SYMBOL
            or milliseconds is not _ORIG_FUNDING_MILLISECONDS):
        return None
    target = store
    if not isinstance(target, Store):
        delegate_cls = getattr(type(target), '_readonly_orders_delegate_cls', None)
        if (delegate_cls is type(target)
                and getattr(type(target), 'iter_orders', None) is getattr(delegate_cls, '_orig_iter_orders', None)
                and 'iter_orders' not in vars(target)):
            inner = getattr(target, 'store', None)
            if inner is not None and inner is not target:
                target = inner
    if (isinstance(target, Store)
            and method_unhooked(target, 'iter_orders', _ORIG_STORE_ITER_ORDERS)
            and method_unhooked(target, '_iter_orders_impl', _ORIG_STORE_ITER_ORDERS_IMPL)
            and method_unhooked(target, 'iter_orders_readonly', _ORIG_STORE_ITER_ORDERS_READONLY)
            and method_unhooked(target, '_cached_non_excluded_orders_snapshot', _ORIG_STORE_CACHED_NON_EXCLUDED_ORDERS)
            and method_unhooked(target, '_pages', _ORIG_STORE_PAGES)
            and method_unhooked(target, 'save_order', _ORIG_STORE_SAVE_ORDER)
            and method_unhooked(target, 'orders_full_version', _ORIG_STORE_ORDERS_FULL_VERSION)):
        return target
    return None


def _fc_cached_orders_snapshot(base_store):
    """按 (orders_full_version(), decimal_context_key()) 缓存已成交订单解析结果与 CrossEx 开仓边界；遇遗留畸形单返回 None 回落原路径。"""
    ver = base_store.orders_full_version()
    if ver is None:
        return None
    cache_key = (ver, decimal_context_key())
    with base_store.lock:
        cached = _FUNDING_CONTINUITY_ORDER_CACHE.get(base_store)
    if cached is not None and cached[0] == cache_key:
        return cached[1]
    records = []
    cx_open_bounds_all = {}
    max_fill_ms = None
    for row in readonly_non_excluded_orders(base_store):
        if not dec(row.get('filled', 0)):
            continue
        times = (d['ts_ms'] for d in row['fills_detail']) if row.get('fills_detail') else (row['fill_ms'],)
        all_times = tuple(milliseconds(timestamp) for timestamp in times)
        if not all_times:
            return None
        inst = row.get('instrument')
        side = row.get('position_side')
        if not isinstance(inst, dict) or side not in ('long', 'short'):
            return None
        try:
            route, sym = route_symbol(inst)
        except (KeyError, TypeError, ValueError):
            return None
        key = '|'.join((route, sym, side))
        lo = min(all_times)
        hi = max(all_times)
        if max_fill_ms is None or hi > max_fill_ms:
            max_fill_ms = hi
        reduce_only = row.get('reduce_only')
        pair_id = row.get('pair_id')
        if route == 'crossex' and reduce_only is False and isinstance(pair_id, str) and pair_id:
            prev = cx_open_bounds_all.get((key, pair_id))
            cx_open_bounds_all[(key, pair_id)] = (
                (min(prev[0], lo), max(prev[1], hi)) if prev else (lo, hi)
            )
        records.append((all_times, lo, hi, route, sym, key, reduce_only, pair_id))
    payload = (tuple(records), MappingProxyType(cx_open_bounds_all), max_fill_ms)
    with base_store.lock:
        cur_ver = base_store.orders_full_version()
        if cur_ver == ver:
            prev = _FUNDING_CONTINUITY_ORDER_CACHE.get(base_store)
            if prev is None or prev[0][0][1:] != ver[1:] or ver[0] >= prev[0][0][0]:
                _FUNDING_CONTINUITY_ORDER_CACHE[base_store] = (cache_key, payload)
    return payload


def funding_positions(snapshot):
    """Preserve direction and lifetime; do not sum partial-close history twice."""
    activity=snapshot['activity']
    if activity['complete'] is not True:
        raise ValueError('funding_history_incomplete')
    cutoff=activity['to_ms']
    result={}
    for route in ('crossex','bitget'):
        current=snapshot['raw_positions'][route]
        history=activity[route+'_position_history']
        if not isinstance(current,list) or not isinstance(history,list):
            raise ValueError('funding_history_incomplete')
        for closed,rows in ((False,current),(True,history)):
            for row in rows:
                i=position_identity(route,row['symbol'],row)
                if closed:
                    if route=='crossex':
                        if row['closed_type']=='PARTIAL_CLOSED':
                            continue  # the live counter (or final close) includes it
                        if row['closed_type']!='COMPLETE_CLOSED':
                            raise ValueError('funding_close_unknown')
                    side=row['position_side'].lower() if route=='crossex' else row['posSide']
                    if side not in ('long','short'):
                        raise ValueError('funding_direction_unknown')
                    position_key='|'.join((route,row['symbol'],side))
                else:
                    keys=remote_positions([row],[]) if route=='crossex' else remote_positions([],[row])
                    if not keys:
                        continue
                    position_key=next(iter(keys))
                created=milliseconds(row['create_time' if route=='crossex' else 'createdTime'])
                end=milliseconds(row['update_time' if route=='crossex' else 'updatedTime']) if closed else None
                if created>cutoff or (closed and not created<=end<=cutoff):
                    raise ValueError('funding_lifetime_unknown')
                # CrossEx supplies a stable position ID. UTA current-position
                # supplies createdTime, also present in its historical rows.
                token=row['position_id'] if route=='crossex' else str(created)
                if not isinstance(token,str) or not token or '|' in token:
                    raise ValueError('funding_lifetime_unknown')
                raw=row['funding_fee' if route=='crossex' else 'totalFunding']
                if isinstance(raw,bool):
                    raise ValueError('funding_counter_unknown')
                value=dec(raw)
                settled=None
                if route=='crossex' and not closed and 'funding_time' in row:
                    settled=milliseconds(row['funding_time'])
                    if settled>cutoff or (settled and settled<created) or (settled==0 and value):
                        raise ValueError('funding_collection_time_invalid')
                key=position_key+'|'+token
                if key in result:
                    raise ValueError('funding_lifetime_duplicate')
                result[key]=dict(position_key=position_key,contract='|'.join((route,i['symbol'],i['quote'])),
                                 created_ms=created,closed_ms=end,value=str(value),settled_ms=settled)
    return result


def funding_continuity(store,anchor,snapshot):
    # Missing legacy collection clocks are UNKNOWN, never a synthetic zero.
    # Normalize the optional field for immutable finalized-counter comparison.
    before={k:dict(row,settled_ms=row.get('settled_ms'))
            for k,row in anchor['funding_positions'].items()}
    after=funding_positions(snapshot)
    activity=snapshot['activity']
    # Local wall clocks have sub-millisecond precision; use the same inclusive
    # integer boundary as the fixed-window account-book requests.
    epoch=int(anchor['captured_at']*1000)
    for key,row in before.items():
        if key not in after:
            if row['closed_ms'] is None or row['closed_ms']>=activity['from_ms']:
                raise ValueError('funding_lifetime_missing')
            after[key]=row  # finalized before the requested window
        elif (any(after[key][k]!=row[k] for k in ('position_key','contract','created_ms'))
              or row['closed_ms'] is not None and after[key]!=row):
            raise ValueError('funding_lifetime_revised')
    for key,row in after.items():
        if key not in before and row['created_ms']<epoch:
            raise ValueError('funding_lifetime_unanchored')
    # A position opened and closed between reads must still have a final
    # independent witness. An empty position response is not proof of zero fees.
    # 仅保留 epoch 之后的轻量元组，避免将大量 epoch 前历史订单完整载入内存；
    # 对 CrossEx 已平仓滞后校验，额外仅记录目标 (key, pair_id) 开仓 (min_at, max_at) 及闭区间冲突时间。
    cx_closed_rows = [
        r for r in after.values()
        if r['closed_ms'] is not None and r['position_key'].startswith('crossex|')
    ]
    cx_closed_min_closed = min((r['closed_ms'] for r in cx_closed_rows), default=None)
    cx_closed_max_end = (
        max(r['closed_ms'] for r in cx_closed_rows) + CROSSEX_POSITION_CLOSE_LAG_MS
        if cx_closed_rows else None
    )
    post_epoch_orders = []
    bg_close_times = defaultdict(list)
    bg_open_pairs = defaultdict(list)
    bg_funding_times = defaultdict(list)
    cx_open_times = defaultdict(list)
    cx_open_bounds_by_pair = {}
    cx_close_pairs = defaultdict(list)
    cx_funding_times = defaultdict(list)
    s3d_fast = stage3d_perf_fast_path_enabled()
    cache_store = _fc_resolve_cache_store(store) if s3d_fast else None
    cached_orders = _fc_cached_orders_snapshot(cache_store) if cache_store is not None else None
    if cached_orders is not None:
        records, cx_open_bounds_all, max_fill_ms = cached_orders
        if max_fill_ms is not None and epoch <= max_fill_ms:
            has_cx_close_lag = False
            for all_times, lo, hi, route, sym, key, reduce_only, pair_id in records:
                if hi < epoch:
                    continue
                post_epoch = all_times if lo >= epoch else [at for at in all_times if at >= epoch]
                if route == 'bitget':
                    if reduce_only is True:
                        bg_close_times[key].extend(post_epoch)
                    elif reduce_only is False:
                        for at in post_epoch:
                            bg_open_pairs[key].append((at, pair_id))
                allow_create_lag = route == 'bitget' and reduce_only is False
                allow_close_lag = route == 'crossex' and reduce_only is True
                if allow_close_lag:
                    has_cx_close_lag = True
                post_epoch_orders.append((post_epoch, sym, key, allow_create_lag, allow_close_lag, pair_id))
            if has_cx_close_lag and cx_closed_min_closed is not None:
                cx_open_bounds_by_pair = cx_open_bounds_all
                for all_times, lo, hi, route, _sym, key, reduce_only, pair_id in records:
                    if route != 'crossex' or hi < cx_closed_min_closed or lo > cx_closed_max_end:
                        continue
                    if reduce_only is False:
                        win_opens = [at for at in all_times if cx_closed_min_closed <= at <= cx_closed_max_end]
                        if win_opens:
                            cx_open_times[key].extend(win_opens)
                    elif reduce_only is True:
                        for at in all_times:
                            if cx_closed_min_closed <= at <= cx_closed_max_end:
                                cx_close_pairs[key].append((at, pair_id))
    else:
        for row in readonly_non_excluded_orders(store):
            if not dec(row.get('filled',0)):
                continue
            times = (d['ts_ms'] for d in row['fills_detail']) if row.get('fills_detail') else (row['fill_ms'],)
            all_times = [milliseconds(timestamp) for timestamp in times]
            post_epoch = [at for at in all_times if at >= epoch]
            if not post_epoch:
                # 仅在存在 CrossEx 已平仓候选时安全提取 epoch 前开/平仓锚点，绝不因遗留坏订单缺字段引发回归崩溃。
                if cx_closed_min_closed is None:
                    continue
                inst = row.get('instrument')
                side = row.get('position_side')
                if not isinstance(inst, dict) or side not in ('long', 'short'):
                    continue
                try:
                    route, sym = route_symbol(inst)
                except (KeyError, TypeError, ValueError):
                    continue
                if route != 'crossex':
                    continue
                cx_key = '|'.join((route, sym, side))
                reduce_only = row.get('reduce_only')
                pair_id = row.get('pair_id')
                if reduce_only is False:
                    win_opens = [at for at in all_times if cx_closed_min_closed <= at <= cx_closed_max_end]
                    if win_opens:
                        cx_open_times[cx_key].extend(win_opens)
                    if isinstance(pair_id, str) and pair_id:
                        lo, hi = min(all_times), max(all_times)
                        prev = cx_open_bounds_by_pair.get((cx_key, pair_id))
                        cx_open_bounds_by_pair[(cx_key, pair_id)] = (
                            (min(prev[0], lo), max(prev[1], hi)) if prev else (lo, hi)
                        )
                elif reduce_only is True:
                    for at in all_times:
                        if cx_closed_min_closed <= at <= cx_closed_max_end:
                            cx_close_pairs[cx_key].append((at, pair_id))
                continue
            route, sym = route_symbol(row['instrument'])
            key = '|'.join((route, sym, row['position_side']))
            reduce_only = row.get('reduce_only')
            pair_id = row.get('pair_id')
            if route == 'bitget':
                if reduce_only is True:
                    bg_close_times[key].extend(post_epoch)
                elif reduce_only is False:
                    for at in post_epoch:
                        bg_open_pairs[key].append((at, pair_id))
            elif route == 'crossex':
                if reduce_only is False and cx_closed_min_closed is not None:
                    win_opens = [at for at in all_times if cx_closed_min_closed <= at <= cx_closed_max_end]
                    if win_opens:
                        cx_open_times[key].extend(win_opens)
                    if isinstance(pair_id, str) and pair_id:
                        lo, hi = min(all_times), max(all_times)
                        prev = cx_open_bounds_by_pair.get((key, pair_id))
                        cx_open_bounds_by_pair[(key, pair_id)] = (
                            (min(prev[0], lo), max(prev[1], hi)) if prev else (lo, hi)
                        )
                elif reduce_only is True and cx_closed_min_closed is not None:
                    for at in all_times:
                        if cx_closed_min_closed <= at <= cx_closed_max_end:
                            cx_close_pairs[key].append((at, pair_id))
            allow_create_lag = route == 'bitget' and reduce_only is False
            allow_close_lag = route == 'crossex' and reduce_only is True
            post_epoch_orders.append((post_epoch, sym, key, allow_create_lag, allow_close_lag, pair_id))
    for brow in activity.get('bitget_book', ()):
        if brow.get('type') in ('CONTRACT_MAIN_SETTLE_FEE_USER_IN', 'CONTRACT_MAIN_SETTLE_FEE_USER_OUT'):
            if 'ts' in brow and brow.get('symbol'):
                bg_funding_times[brow['symbol']].append(milliseconds(brow['ts']))
    for crow in activity.get('crossex_book', ()):
        if crow.get('statement_type') == 'FUNDING_FEE':
            if 'create_time' in crow and crow.get('symbol'):
                cx_funding_times[crow['symbol']].append(milliseconds(crow['create_time']))
    act_from_ms = activity['from_ms']
    act_to_ms = activity['to_ms']
    after_by_key = None
    if post_epoch_orders and s3d_fast:
        after_by_key = defaultdict(list)
        for r in after.values():
            after_by_key[r['position_key']].append(r)
    for order_times, sym, key, allow_create_lag, allow_close_lag, pair_id in post_epoch_orders:
        cand_rows = after_by_key.get(key, ()) if after_by_key is not None else after.values()
        def _lag_ok(at, created_ms):
            if not (allow_create_lag and 0 < created_ms - at <= BITGET_POSITION_CREATE_LAG_MS
                    and at // 3600000 == created_ms // 3600000):
                return False
            if any(at <= ct <= created_ms for ct in bg_close_times.get(key, ())):
                return False
            if any(at < ot <= created_ms and (op is None or pair_id is None or op != pair_id)
                   for ot, op in bg_open_pairs.get(key, ())):
                return False
            if any(at <= ft <= created_ms for ft in bg_funding_times.get(sym, ())):
                return False
            return True

        def _close_lag_ok(at, candidate):
            closed_ms = candidate['closed_ms']
            if (not allow_close_lag or closed_ms is None
                    or not isinstance(pair_id, str) or not pair_id
                    or not (act_from_ms <= closed_ms < at <= act_to_ms)
                    or not (0 < at - closed_ms <= CROSSEX_POSITION_CLOSE_LAG_MS)
                    or closed_ms // 3600000 != at // 3600000):
                return False
            # 强锚定：本 pair_id 全部历史开仓成交均须落入目标历史仓位区间内，杜绝借壳旧仓。
            bounds = cx_open_bounds_by_pair.get((key, pair_id))
            if bounds is None or not (candidate['created_ms'] <= bounds[0] and bounds[1] <= closed_ms):
                return False
            if any(closed_ms <= ot <= at for ot in cx_open_times.get(key, ())):
                return False
            if any(closed_ms <= ct <= at and (not isinstance(cp, str) or cp != pair_id)
                   for ct, cp in cx_close_pairs.get(key, ())):
                return False
            if any(other is not candidate and other['position_key'] == key
                   and closed_ms <= other['created_ms'] <= at
                   for other in cand_rows):
                return False
            if any(closed_ms <= ft <= at for ft in cx_funding_times.get(sym, ())):
                return False
            return True

        if allow_close_lag:
            # CrossEx 减仓单的所有分笔成交必须匹配到同一条仓位生命周期，防止拆单中部分超限借新仓通过。
            if not any(
                r['position_key'] == key
                and all(
                    r['created_ms'] <= at
                    and (r['closed_ms'] is None or at <= r['closed_ms'] or _close_lag_ok(at, r))
                    for at in order_times
                )
                for r in cand_rows
            ):
                raise ValueError('program_funding_lifetime_missing')
        else:
            for at in order_times:
                if not any(
                    r['position_key'] == key
                    and (r['created_ms'] <= at or _lag_ok(at, r['created_ms']))
                    and (r['closed_ms'] is None or at <= r['closed_ms'])
                    for r in cand_rows
                ):
                    raise ValueError('program_funding_lifetime_missing')
    expected,actual=defaultdict(lambda:dec(0)),defaultdict(lambda:dec(0))
    for rows,sign in ((after,1),(before,-1)):
        for row in rows.values():
            expected[row['contract']]+=sign*dec(row['value'])
    for route,name in (('crossex','crossex_book'),('bitget','bitget_book')):
        for row in activity[name]:
            if row['id'] in anchor['history_index'][name]:
                continue
            kind=row['statement_type' if route=='crossex' else 'type']
            if kind not in ('FUNDING_FEE','CONTRACT_MAIN_SETTLE_FEE_USER_IN','CONTRACT_MAIN_SETTLE_FEE_USER_OUT'):
                continue
            i=cash_identity(row) if route=='crossex' else position_identity(route,row['symbol'],row)
            if row['coin']!=i['quote']:
                raise ValueError('funding_currency_mismatch')
            key='|'.join((route,row['symbol'],row['coin']))
            value=dec(row['change']) if route=='crossex' else dec(row['amount'])+dec(row['fee'])
            actual[key]+=value
    reconciled_post_close, _ = _crossex_post_close_funding(
        after, before, activity, anchor['history_index']['crossex_book'], epoch,
        prior_reconciled=anchor.get('post_close_funding_keys'),
        strict_raise=True,
        mismatch_error='funding_counter_ledger_mismatch',
    )
    for _, contract, _, value, _, _ in reconciled_post_close:
        expected[contract] += value
    if {k:v for k,v in expected.items() if v}!={k:v for k,v in actual.items() if v}:
        raise ValueError('funding_counter_ledger_mismatch')
    return after


def daily_continuity(store,anchor,snapshot):
    """Independent cumulative increments must fit ONE UTC day, before netting.

    CrossEx's live collection time bounds the last settlement (0 means none).
    A snapshot after midnight with collection time before midnight therefore
    witnesses the boundary counter. A net-zero multi-day gap is NOT evidence.
    UTA and closed histories have no such clock: their lifetime/observation
    bounds must fit one day, otherwise retain the old epoch and stop opening.
    """
    previous=store.meta('funding_checkpoint')
    revision=store.meta('equity_baseline_revision',0)
    require_daily_proof(anchor, revision)
    if (not previous or previous.get('revision')!=anchor['revision']
            or previous.get('equity_revision')!=revision
            or previous['captured_at']<anchor['captured_at']):
        previous=anchor
    require_daily_proof(previous, revision)
    epoch=int(previous['captured_at']*1000)
    activity=snapshot['activity']
    if epoch>activity['to_ms']:
        raise ValueError('funding_checkpoint_future')
    after=funding_continuity(store,previous,snapshot)
    before=previous['funding_positions']
    expected,actual=defaultdict(lambda:dec(0)),defaultdict(lambda:dec(0))
    for key,row in after.items():
        old=before.get(key)
        delta=dec(row['value'])-dec(old['value'] if old else 0)
        if old and old['closed_ms'] is not None:
            continue  # immutable, independently finalized before this checkpoint
        lower=max(epoch,row['created_ms'])
        upper=row['closed_ms'] if row['closed_ms'] is not None else activity['to_ms']
        settled=row.get('settled_ms')
        if settled is not None:
            if old and old.get('settled_ms') is not None and settled<old['settled_ms']:
                raise ValueError('funding_collection_time_revised')
            upper=settled
        if upper<lower or settled==0:
            if delta:
                raise ValueError('funding_collection_counter_conflict')
            continue
        if lower//86400000!=upper//86400000:
            raise ValueError('funding_utc_boundary_unproven')
        expected[(row['contract'],upper//86400000)]+=delta
    for route,name in (('crossex','crossex_book'),('bitget','bitget_book')):
        for row in activity[name]:
            if row['id'] in previous['history_index'][name]:
                continue
            kind=row['statement_type' if route=='crossex' else 'type']
            if kind not in ('FUNDING_FEE','CONTRACT_MAIN_SETTLE_FEE_USER_IN','CONTRACT_MAIN_SETTLE_FEE_USER_OUT'):
                continue
            at=milliseconds(row['create_time' if route=='crossex' else 'ts'])
            if at<epoch:
                raise ValueError('funding_late_checkpoint_history')
            contract='|'.join((route,row['symbol'],row['coin']))
            value=dec(row['change']) if route=='crossex' else dec(row['amount'])+dec(row['fee'])
            actual[(contract,at//86400000)]+=value
    prior_keys = dict(anchor.get('post_close_funding_keys') or {})
    prior_keys.update(previous.get('post_close_funding_keys') or {})
    reconciled_daily, merged_keys = _crossex_post_close_funding(
        after, before, activity, previous['history_index']['crossex_book'], epoch,
        prior_reconciled=prior_keys,
        strict_raise=True,
        mismatch_error='funding_daily_ledger_mismatch',
    )
    for _, contract, at, value, _, _ in reconciled_daily:
        expected[(contract, at // 86400000)] += value
    if {k:v for k,v in expected.items() if v}!={k:v for k,v in actual.items() if v}:
        raise ValueError('funding_daily_ledger_mismatch')
    result = dict(captured_at=snapshot.get('accounting_at',snapshot['captured_at']),
        revision=anchor['revision'],equity_revision=revision,funding_positions=after)
    if merged_keys:
        result['post_close_funding_keys'] = merged_keys
    return result
