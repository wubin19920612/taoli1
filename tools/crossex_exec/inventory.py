"""按成交的经济时间重放单个交易对的原生库存和现金流。"""
from dataclasses import dataclass
from decimal import Decimal

from tools.fill_sim.core import dec


def _events(order):
    filled = dec(order.get('filled', 0))
    details = order.get('fills_detail')
    if details:
        try:
            if not isinstance(details, list):
                raise ValueError
            pending_unknown_fee = order.get('fee') is None and order.get('accounting_pending') is True
            events = [(dec(d['ts_ms']), str(d['tid']), dec(d['qty']), dec(d['price']),
                       dec(0) if pending_unknown_fee else dec(d['fee']))
                      for d in details]
            if (any(q <= 0 for _, _, q, _, _ in events)
                    or sum(e[2] for e in events) != filled
                    or (not pending_unknown_fee and sum(e[4] for e in events) != dec(order['fee']))):
                raise ValueError
        except (KeyError, TypeError, ValueError):
            raise ValueError('program_cash_unverifiable') from None
        return events
    at = order.get('fill_ms')
    if at is None:
        at = dec(order['created_at']) * 1000
    return [(dec(at), '', filled, dec(order['vwap']) if filled else None, dec(order.get('fee') or 0))]


@dataclass
class _Inventory:
    native_qty: Decimal = dec(0)
    cost_basis: Decimal = dec(0)
    total_opened_native: Decimal = dec(0)
    total_opened_cost: Decimal = dec(0)
    unamortized_open_fee: Decimal = dec(0)
    realized_gross_pnl: Decimal = dec(0)
    single_entry_price: Decimal | None = None

    @property
    def avg_entry_native(self):
        # 单笔历史订单保留原始均价，避免对已舍入的乘积再除导致末位变化。
        if self.single_entry_price is not None:
            return self.single_entry_price
        if self.native_qty:
            return self.cost_basis / self.native_qty
        if self.total_opened_native:
            return self.total_opened_cost / self.total_opened_native
        return None

    def apply(self, order, qty, price, fee):
        if qty < 0 or price <= 0:
            raise ValueError('program_entry_unverifiable')
        if not order.get('reduce_only'):
            cost = qty * price
            self.cost_basis += cost
            self.single_entry_price = price if not self.total_opened_native else None
            self.native_qty += qty
            self.total_opened_native += qty
            self.total_opened_cost += cost
            self.unamortized_open_fee += fee
            return -fee
        if qty > self.native_qty:
            raise ValueError('program_entry_unverifiable')
        gross = qty * (price - self.avg_entry_native) * (1 if order['leg'] == 0 else -1)
        ratio = (self.native_qty - qty) / self.native_qty
        self.cost_basis *= ratio
        self.unamortized_open_fee *= ratio
        self.native_qty -= qty
        self.realized_gross_pnl += gross
        return gross - fee


def _replay(orders, inventories, cutoff_ms=None):
    events = []
    for order in orders:
        for at, tid, qty, price, fee in _events(order):
            if cutoff_ms is None or at <= cutoff_ms:
                key = (at, bool(order.get('reduce_only')), order.get('cid', ''), tid)
                events.append((key, order, qty, price, fee))
    for key, order, qty, price, fee in sorted(events, key=lambda e: e[0]):
        cash = inventories[order['leg']].apply(order, qty, price, fee) if qty else -fee
        yield order, key[0], cash


def leg_inventory(orders, leg, *, cutoff_ms=None):
    """返回指定腿在截止毫秒（含）时的库存；全平后保留历史加权入场价。"""
    inventory = _Inventory()
    rows = (row for row in orders if row['leg'] == leg)
    for _ in _replay(rows, {leg: inventory}, None if cutoff_ms is None else dec(cutoff_ms)):
        pass
    return dict(native_qty=inventory.native_qty, avg_entry_native=inventory.avg_entry_native,
                cost_basis=inventory.cost_basis, total_opened_native=inventory.total_opened_native,
                unamortized_open_fee=inventory.unamortized_open_fee, realized_gross_pnl=inventory.realized_gross_pnl)


def replay_pair_cashflows(orders):
    """逐笔返回原订单、成交毫秒以及扣除有符号费用后的原生现金变动。"""
    yield from _replay(orders, {0: _Inventory(), 1: _Inventory()})
