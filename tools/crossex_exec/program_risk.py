"""Program-only risk evidence and exact native-coin external debt attribution."""
from collections import defaultdict
from tools.fill_sim.core import dec, day
from .external import digest, route_symbol
from .inventory import replay_pair_cashflows
from .external_fx import require_fresh_fx
from .position_values import key_currency, usd_value


# Independent account/position reads may straddle a mark-price update. Use the
# smaller native margin as both the relative-error base and the debt ceiling.
EXTERNAL_MARGIN_RELATIVE_TOLERANCE = dec('0.01')
# 二期无存 USDC 统一保证金模式：仅白名单 DEX 原生 USDC 域支持有界程序负债归属，绝不放宽 USDT 或 Bitget。
PROGRAM_USDC_LIABILITY_GROUPS = frozenset((('HYPERLIQUID', 'USDC'), ('LIGHTER', 'USDC')))
PROGRAM_USDC_ROUNDING_EPS_RATE = dec('0.01')
PROGRAM_USDC_ROUNDING_EPS_MAX = dec('0.50')
PROGRAM_USDC_DEFICIT_MAX = dec('100')
USDC_LIABILITY_ZERO_KEY = 'usdc_liability_zero_at'


def journal_fingerprint(store):
    # New unfilled INTENT/SENT rows are admitted by the existing shared barrier.
    # Any subsequent fill/accounting change revokes the old income proof.
    return digest([r for r in store.iter_orders(exclude_states=('SHADOW','UNSENT'))
                   if dec(r.get('filled',0)) or r['state'] in ('TERMINAL','REJECTED')])


def journal_pnl(store, now, *, fx=None):
    pairs = defaultdict(list)
    for r in store.iter_orders(exclude_states=('SHADOW','UNSENT')):
        if r['state'] not in ('TERMINAL','REJECTED') or r.get('accounting_pending'):
            raise ValueError('program_accounting_pending')
        qty=dec(r.get('filled',0))
        if r.get('fee') is None or (qty and (r.get('vwap') is None or r.get('fill_ms') is None)):
            raise ValueError('program_cash_unverifiable')
        pairs[r['pair_id']].append(r)
    total = daily = dec(0)
    today = day(now)
    for orders in pairs.values():
        for r, at, value in replay_pair_cashflows(orders):
            if fx is not None and value:
                coin = key_currency('|'.join((*route_symbol(r['instrument']), r['position_side'])))
                value = usd_value(value, coin, fx, now, upper=False)
            total += value
            if day(int(at // 1000)) == today:
                daily += value
    offset=store.meta('risk_pnl_baseline',{})
    total-=dec(offset.get('total',0))
    if offset.get('day')==today:
        daily-=dec(offset.get('daily',0))
    return daily,total


def require_program_proof(store,snapshot,now):
    value=store.meta('external_income',{})
    if (value.get('verified') is not True or value.get('scope')!='program' or value.get('funding_verified') is not True
            or value.get('funding_daily_verified') is not True
            or value.get('snapshot_version')!=snapshot.get('snapshot_version')
            or value.get('snapshot_version')!=store.meta('account_snapshot_version')
            or store.meta('account_snapshot_error')
            or value.get('revision')!=store.meta('external_attribution_revision',0)
            or value.get('equity_revision')!=store.meta('equity_baseline_revision',0)
            or value.get('funding_ownership_revision',0)!=store.meta('program_funding_ownership',{}).get('revision',0)
            or value.get('day')!=day(now) or not 0<=now-value.get('captured_at',0)<=10
            or value.get('program_journal')!=journal_fingerprint(store)):
        raise ValueError('external_income_unverifiable')
    require_fresh_fx(value.get('external_fx',{}),now)
    # Decimal rejects missing, NaN and infinities. Never default a loss to zero.
    dec(value['program_daily']); dec(value['program_total'])
    return value


def program_notionals(store,snapshot,now):
    from .ownership import ProgramOwnership, journal_positions
    projection=ProgramOwnership(store,lambda:now).split(snapshot,pnl=False)
    owned=journal_positions(store)
    notionals={k:str(dec(v)*min(owned.get(k,dec(0)),dec(snapshot['positions'][k]))/dec(snapshot['positions'][k]))
               for k,v in snapshot['notionals'].items() if k in projection['positions'] and k in owned}
    return dict(snapshot,notionals=notionals)


def debt_attribution(store,snapshot,now):
    """Keep margin attribution first; bounded program USDC unified-margin second; explicit caps last."""
    from .external_liabilities import ExternalLiabilityAllowances, matching_liability
    result = _margin_debt_attribution(store, snapshot, now)
    if not result['blocking']:
        return result
    result = _program_usdc_debt_attribution(store, snapshot, now, result)
    if not result['blocking']:
        return result
    caps = ExternalLiabilityAllowances(store).caps()
    if not caps:
        return result
    allowed, blocked = list(result['external']), []
    for debt in result['blocking']:
        try:
            group = (debt['exchange_type'], debt['coin'])
            cap = caps[group]
            amount = dec(debt['liability'])
            if (debt.get('route') != 'crossex' or debt.get('source_field') != 'liability'
                    or not 0 < amount <= cap or matching_liability(snapshot, group) != amount):
                raise ValueError('external_debt_unverifiable')
            allowed.append(dict(debt, allowance_cap=str(cap)))
        except (KeyError, TypeError, ValueError, ArithmeticError):
            blocked.append(debt)
    return dict(external=allowed, blocking=blocked)


def _program_usdc_debt_attribution(store, snapshot, now, prior):
    """在无需单独存入 USDC 的 CrossEx 统一保证金模式下，对 HL/Lighter 有界程序 USDC 负债进行严格核验归属。

    硬约束：
    - 绝不给无证据的常驻免审额度，绝不给未确认本地在途单（INTENT/SENT/ACK/UNKNOWN）授信；
    - 统一调用完整 remote_positions 检查跨行重复键，且保证金核验统一按较小值的 1% 容忍读偏；
    - 已实现程序赤字严格从最近一次已证实的零负债锚点 usdc_liability_zero_at 之后重放，
      若同组存在任一 accounting_pending 或不可核对订单，赤字额度立即降为 0；
    - 仅在实际可核对保证金或已证实赤字 > 0 时，附加 min(0.50, 1%) 的微小精度缓冲。
    """
    candidates = [
        d for d in prior['blocking']
        if (d.get('route') == 'crossex' and d.get('source_field') == 'liability'
            and (d.get('exchange_type'), d.get('coin')) in PROGRAM_USDC_LIABILITY_GROUPS)
    ]
    if not candidates:
        return prior
    from .ownership import ProgramOwnership, journal_positions, program_contracts
    from .accounts import remote_positions
    try:
        contracts = program_contracts(store)
        active_groups = set()
        for route, symbol in contracts:
            if route == 'crossex':
                grp = (symbol.split('_', 1)[0], key_currency('crossex|' + symbol + '|long'))
                if grp in PROGRAM_USDC_LIABILITY_GROUPS:
                    active_groups.add(grp)
        if not active_groups:
            return prior
        registry = ProgramOwnership(store, lambda: now)
        projection = registry.split(snapshot, pnl=False)
        external_pos = projection.get('external_positions', {})
        program_pos = projection.get('positions', {})
        owned_qty = journal_positions(store)
        raw_pos = snapshot['raw_positions']['crossex']
        assets = snapshot['raw_accounts']['crossex']['assets']
        if not isinstance(raw_pos, list) or not isinstance(assets, list):
            return prior
        # 一次性全表校验唯一持仓身份与数量，阻断跨行重复键绕过。
        all_remote = remote_positions(raw_pos, [])

        ext_margins = defaultdict(lambda: dec(0))
        prog_margins = defaultdict(lambda: dec(0))
        bad_groups = set()
        seen_keys = set()
        for row in raw_pos:
            row_pos = remote_positions([row], [])
            for key, qty in row_pos.items():
                if key in seen_keys or all_remote.get(key) != qty:
                    raise ValueError('duplicate_remote_position')
                seen_keys.add(key)
                _, symbol, _ = key.split('|')
                grp = (symbol.split('_', 1)[0], key_currency(key))
                if grp not in active_groups:
                    continue
                raw_im = row.get('initial_margin')
                if raw_im is None or isinstance(raw_im, bool):
                    bad_groups.add(grp)
                    continue
                im = dec(raw_im)
                if not im.is_finite() or im < 0:
                    bad_groups.add(grp)
                    continue
                if key in external_pos:
                    ext_margins[grp] += im
                elif key in program_pos:
                    if dec(program_pos[key]) > owned_qty.get(key, dec(0)):
                        bad_groups.add(grp)
                        continue
                    prog_margins[grp] += im
                else:
                    bad_groups.add(grp)

        zero_anchors = store.meta(USDC_LIABILITY_ZERO_KEY, {})
        if not isinstance(zero_anchors, dict):
            zero_anchors = {}

        # 同组存在任意待核实/在途订单时，绝不跳过单笔继续累算赤字（防止漏算正现金流），赤字额度严格归零。
        deficit_blocked_groups = set()
        completed_pairs = defaultdict(list)
        for order in store.iter_orders(exclude_states=('SHADOW', 'UNSENT')):
            inst = order['instrument']
            if inst['market']['exchange'] == 'bitget':
                continue
            sym = inst['symbol']
            grp = (sym.split('_', 1)[0], key_currency('crossex|' + sym + '|long'))
            if grp not in active_groups:
                continue
            if order['state'] not in ('TERMINAL', 'REJECTED') or order.get('accounting_pending'):
                deficit_blocked_groups.add(grp)
                continue
            completed_pairs[order['pair_id']].append(order)

        realized_cash = defaultdict(lambda: dec(0))
        for orders in completed_pairs.values():
            try:
                for order, at_ms, value in replay_pair_cashflows(orders):
                    inst = order['instrument']
                    if inst['market']['exchange'] == 'bitget':
                        continue
                    sym = inst['symbol']
                    grp = (sym.split('_', 1)[0], key_currency('crossex|' + sym + '|long'))
                    if grp not in active_groups or grp in deficit_blocked_groups:
                        continue
                    anchor_s = zero_anchors.get(f"{grp[0]}|{grp[1]}")
                    if anchor_s is not None and at_ms <= dec(anchor_s) * 1000:
                        continue
                    realized_cash[grp] += value
            except (KeyError, TypeError, ValueError, ArithmeticError):
                for order in orders:
                    inst = order['instrument']
                    if inst['market']['exchange'] != 'bitget':
                        sym = inst['symbol']
                        deficit_blocked_groups.add((sym.split('_', 1)[0], key_currency('crossex|' + sym + '|long')))

        allowed, blocked = list(prior['external']), []
        for debt in prior['blocking']:
            try:
                grp = (debt['exchange_type'], debt['coin'])
                if (debt.get('route') != 'crossex' or debt.get('source_field') != 'liability'
                        or grp not in active_groups or grp in bad_groups):
                    raise ValueError('program_usdc_ineligible')
                amount = dec(debt['liability'])
                matched = [a for a in assets if (a['exchange_type'], a['coin']) == grp]
                if amount <= 0 or len(matched) != 1 or dec(matched[0]['liability']) != amount:
                    raise ValueError('program_usdc_asset_mismatch')
                raw_am = matched[0].get('futures_initial_margin')
                if raw_am is None or isinstance(raw_am, bool):
                    raise ValueError('program_usdc_margin_unknown')
                asset_margin = dec(raw_am)
                if not asset_margin.is_finite() or asset_margin < 0:
                    raise ValueError('program_usdc_margin_unknown')
                total_pos_margin = ext_margins[grp] + prog_margins[grp]
                # 严格复用较小值 1% 读偏约束，绝不给未确认在途单背书。
                if total_pos_margin > 0 or asset_margin > 0:
                    min_m = min(asset_margin, total_pos_margin)
                    if (min_m <= 0
                            or abs(asset_margin - total_pos_margin) > min_m * EXTERNAL_MARGIN_RELATIVE_TOLERANCE):
                        raise ValueError('program_usdc_margin_skew')
                    verified_margin = min_m
                else:
                    verified_margin = dec(0)
                realized_deficit = (
                    dec(0) if grp in deficit_blocked_groups
                    else min(PROGRAM_USDC_DEFICIT_MAX, max(dec(0), -realized_cash[grp]))
                )
                evidence_base = verified_margin + realized_deficit
                if evidence_base <= 0:
                    raise ValueError('program_usdc_no_evidence')
                rounding_eps = min(PROGRAM_USDC_ROUNDING_EPS_MAX, evidence_base * PROGRAM_USDC_ROUNDING_EPS_RATE)
                total_cap = evidence_base + rounding_eps
                if amount > total_cap:
                    raise ValueError('program_usdc_cap_exceeded')
                allowed.append(dict(
                    debt,
                    verified_initial_margin=str(verified_margin),
                    program_usdc_deficit=str(realized_deficit),
                    program_usdc_cap=str(total_cap),
                ))
            except (KeyError, TypeError, ValueError, ArithmeticError):
                blocked.append(debt)
        return dict(external=allowed, blocking=blocked)
    except (KeyError, TypeError, ValueError, ArithmeticError):
        return prior


def _margin_debt_attribution(store,snapshot,now):
    """Exemption requires one exact exchange/coin domain used only by externals.

    Compare native liability with native external initial margin, cross-checked
    against the asset's futures_initial_margin with bounded relative read skew.
    Debt must fit BOTH margins. Missing/ambiguous evidence still blocks.
    No cross-coin conversion, equity netting or ticker matching is permitted.
    """
    debts=snapshot['liabilities']
    if not isinstance(debts,list):
        raise ValueError('account_liability_unknown')
    allowed,blocked=[],[]
    if not debts:
        return dict(external=allowed,blocking=blocked)
    from .ownership import ProgramOwnership
    registry=ProgramOwnership(store,lambda:now)
    try:
        projection=registry.split(snapshot,pnl=False)
        external=projection.get('external_positions',{})
        raw=snapshot['raw_positions']['crossex']
        assets=snapshot['raw_accounts']['crossex']['assets']
        from .accounts import remote_positions
        budgets={}
        mixed=set()
        for row in raw:
            positions=remote_positions([row],[])
            for key in positions:
                _,symbol,_=key.split('|')
                group=(symbol.split('_',1)[0],key_currency(key))
                if key not in external:
                    mixed.add(group)
                else:
                    amount=dec(row['initial_margin'])
                    if amount<0:
                        raise ValueError('external_margin_unknown')
                    budgets[group]=budgets.get(group,dec(0))+amount
        for row in store.iter_orders(states=('INTENT','SENT','ACK','UNKNOWN')):
            i=row['instrument']
            if i['market']['exchange']!='bitget':
                symbol=i['symbol']
                mixed.add((symbol.split('_',1)[0],key_currency('crossex|'+symbol+'|long')))
        for debt in debts:
            try:
                group=(debt['exchange_type'],debt['coin'])
                amount=dec(debt['liability'])
                matched=[a for a in assets if (a['exchange_type'],a['coin'])==group]
                if (debt.get('route')!='crossex' or debt.get('source_field')!='liability'
                        or group in mixed or amount<=0 or amount>budgets.get(group,dec(0))
                        or len(matched)!=1 or dec(matched[0]['liability'])!=amount):
                    raise ValueError('external_debt_unverifiable')
                asset_margin=dec(matched[0]['futures_initial_margin'])
                external_margin=min(asset_margin,budgets[group])
                if (amount>external_margin or abs(asset_margin-budgets[group])>
                        external_margin*EXTERNAL_MARGIN_RELATIVE_TOLERANCE):
                    raise ValueError('external_debt_unverifiable')
                allowed.append(dict(debt,external_initial_margin=str(external_margin)))
            except (KeyError,TypeError,ValueError,ArithmeticError):
                blocked.append(debt)
    except (KeyError,TypeError,ValueError,ArithmeticError):
        return dict(external=[],blocking=debts)
    return dict(external=allowed,blocking=blocked)
