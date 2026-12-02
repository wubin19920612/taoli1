"""多单库存、逐笔现金流、适配器及独立费率快照的离线回归。"""
import unittest
from unittest.mock import Mock, call

import pytest

from tools.fill_sim.core import dec
from tools.crossex_exec.accounts import Accounts
from tools.crossex_exec.adapters import Bitget, CrossEx, checked_status, summarize_fills
from tools.crossex_exec.api_data import _gap
from tools.crossex_exec.external_accounting import program_activity
from tools.crossex_exec.execution import Executor
from tools.crossex_exec.funding import funding_continuity
from tools.crossex_exec.inventory import leg_inventory, replay_pair_cashflows
from tools.crossex_exec.policy import close_net_bps
from tools.crossex_exec.program_accounting import program_floating
from tools.crossex_exec.program_risk import journal_fingerprint, journal_pnl
from tools.crossex_exec.storage import Store
from tools.crossex_exec.transport import APIError
from round19_fixtures import BINANCE, ObservedFixture
from test_exec import instrument, intent


MIDNIGHT = 86_400_000
SYMBOL = instrument().symbol


def order(cid, qty, price, fee, at, *, reduce=False, leg=0, **fields):
    return dict(intent(cid, reduce=reduce), leg=leg, filled=str(qty), vwap=str(price),
                fee=str(fee), created_at=0, fill_ms=at, state='TERMINAL',
                accounting_pending=False, position_side='short' if leg else 'long', **fields)


def interleaved():
    return [order('a', 2, 10, '.20', 1000), order('b', 1, 11, '0', 2000, reduce=True),
            order('c', 1, 13, '-.03', 3000), order('d', 2, 12, '.02', 4000, reduce=True)]


def detail(tid, qty, price, fee, at):
    return dict(tid=tid, qty=str(qty), price=str(price), fee=fee, ts_ms=at)


def activity(start=0, end=5000):
    return dict(from_ms=start, to_ms=end, complete=True, crossex_book=[], bitget_book=[],
                crossex_position_history=[], bitget_position_history=[])


def statement(amount, at, uid='cash', kind='TRADING_FEE'):
    return dict(id=uid, symbol=SYMBOL, exchange_type='BINANCE', coin='USDT',
                statement_type=kind, change=str(amount), create_time=at)


@pytest.fixture
def store():
    with Store(':memory:') as journal:
        yield journal


def test_legacy_single_entry_short_sign_and_time_tie():
    entry = order('z', 3, '10.1234', '-.02', None, leg=1)
    entry['created_at'] = 1.25
    close = order('a', 2, '9.1001', '.04', 1250, reduce=True, leg=1)
    events = list(replay_pair_cashflows([close, entry]))
    gross = dec(2) * (dec('10.1234') - dec('9.1001'))
    assert events == [(entry, 1250, dec('.02')), (close, 1250, gross - dec('.04'))]
    remaining = leg_inventory([close, entry], 1)
    assert remaining['avg_entry_native'] == dec(entry['vwap'])
    assert remaining['native_qty'] == 1
    assert remaining['realized_gross_pnl'] == gross


def test_interleaved_realized_floating_and_program_cash(store):
    rows = interleaved()
    inventory = leg_inventory(reversed(rows), 0, cutoff_ms=3000)
    assert inventory['native_qty'] == 2
    assert inventory['cost_basis'] == 23
    assert inventory['total_opened_native'] == 3
    assert inventory['avg_entry_native'] == dec('11.5')
    assert inventory['unamortized_open_fee'] == dec('.07')
    assert inventory['realized_gross_pnl'] == 1
    store.save_orders(reversed(rows[:3]))
    key = 'crossex|' + SYMBOL + '|long'
    snapshot = dict(positions={key: '2'}, notionals={key: '24'})
    assert program_floating(store, snapshot) == {key: 1}
    assert journal_pnl(store, 4) == (dec('.83'), dec('.83'))
    store.save_order(rows[3])
    flat = leg_inventory(reversed(rows), 0)
    assert flat['native_qty'] == flat['unamortized_open_fee'] == 0
    assert flat['avg_entry_native'] == 11
    assert flat['realized_gross_pnl'] == 2
    assert program_floating(store, dict(positions={})) == {}
    assert journal_pnl(store, 4) == (dec('1.81'), dec('1.81'))
    ledger = activity()
    ledger['crossex_book'] = [statement(2, 4000, 'gross', 'TRANSACTION'), statement('-.19', 4000)]
    assert program_activity(store, ledger, 4) == 0
    ledger['crossex_book'][0]['change'] = '1.99'
    with pytest.raises(ValueError, match='program_cash_journal_mismatch'):
        program_activity(store, ledger, 4)


def test_midnight_per_fill_journal_cash_window_and_fingerprint(store):
    details = [detail('late', 1, 12, '.03', MIDNIGHT), detail('early', 1, 10, '.02', MIDNIGHT-1)]
    row = order('maker', 2, 11, '.05', MIDNIGHT, fills_detail=details)
    store.save_order(row)
    assert journal_pnl(store, MIDNIGHT/1000) == (dec('-.03'), dec('-.05'))
    assert leg_inventory([row], 0, cutoff_ms=MIDNIGHT-1)['avg_entry_native'] == 10
    ledger = activity(MIDNIGHT, MIDNIGHT)
    ledger['crossex_book'] = [statement('-.03', MIDNIGHT)]
    assert program_activity(store, ledger, MIDNIGHT/1000) == 0
    fingerprint = journal_fingerprint(store)
    details[0]['ts_ms'] -= 1
    store.save_order(row)
    assert journal_fingerprint(store) != fingerprint
    assert journal_pnl(store, MIDNIGHT/1000) == (0, dec('-.05'))


@pytest.mark.parametrize('field,value', [('fee', '.06'), ('filled', '2')])
def test_replay_rejects_detail_totals(field, value):
    row = order('one', 1, 10, '.05', 2000, fills_detail=[detail('t', 1, 10, '.05', 2000)])
    row[field] = value
    with pytest.raises(ValueError, match='program_cash_unverifiable'):
        leg_inventory([row], 0, cutoff_ms=1000)


def test_future_entry_cannot_cover_earlier_close():
    rows = [order('a', 2, 10, 0, 1000, reduce=True), order('b', 2, 8, 0, 2000)]
    with pytest.raises(ValueError, match='program_entry_unverifiable'):
        list(replay_pair_cashflows(rows))


def test_legacy_high_precision_entry_survives_repeated_partial_reductions():
    price = '1.234567890123456789012345678'
    rows = [order('open', 3, price, 0, 1), order('close1', 1, 2, 0, 2, reduce=True),
            order('close2', 1, 2, 0, 3, reduce=True)]
    remaining = leg_inventory(rows, 0)
    assert remaining['avg_entry_native'] == dec(price)
    assert remaining['realized_gross_pnl'] == 2 * (2 - dec(price))


@pytest.mark.parametrize('change,error', [
    ({'state': 'ACK'}, 'program_accounting_pending'), ({'accounting_pending': True}, 'program_accounting_pending'),
    ({'fee': None}, 'program_cash_unverifiable'), ({'fill_ms': None}, 'program_cash_unverifiable'),
    ({'vwap': None}, 'program_cash_unverifiable')])
def test_journal_rejects_incomplete_order(store, change, error):
    store.save_order(dict(interleaved()[0], **change))
    with pytest.raises(ValueError, match=error):
        journal_pnl(store, 1)


@pytest.mark.parametrize('adapter,tif,expected', [
    (CrossEx, None, 'IOC'), (CrossEx, 'IOC', 'IOC'), (CrossEx, 'POC', 'POC'),
    (Bitget, None, 'ioc'), (Bitget, 'IOC', 'ioc'), (Bitget, 'ioc', 'ioc'),
    (Bitget, 'POC', 'post_only'), (Bitget, 'post_only', 'post_only')])
def test_adapter_places_only_explicit_tif(adapter, tif, expected):
    row = intent()
    if tif is not None:
        row['time_in_force'] = tif
    http = Mock()
    http.request.return_value = dict(text=row['cid'], clientOid=row['cid'], order_id='1', orderId='1')
    assert adapter(http).place(row) == '1'
    body = http.request.call_args.kwargs['body']
    assert body['time_in_force' if adapter is CrossEx else 'timeInForce'] == expected


@pytest.mark.parametrize('adapter,tif,reduce', [
    (CrossEx, 'ioc', False), (CrossEx, 'POC', True), (CrossEx, 'post_only', False),
    (Bitget, 'poc', False), (Bitget, 'post_only', True), (Bitget, 'POC', True)])
def test_bad_tif_never_sends(adapter, tif, reduce):
    http = Mock()
    with pytest.raises(ValueError, match='^invalid_time_in_force$'):
        adapter(http).place(dict(intent(reduce=reduce), time_in_force=tif))
    http.request.assert_not_called()


def gate_status(row, state='CANCELLED'):
    return dict(text=row['cid'], order_id='12', executed_qty='0', state=state, symbol=SYMBOL)


@pytest.mark.parametrize('state,finish,tif,qty,cancelled,rejected', [
    ('CANCELLED', 'CANCELLED', 'POC', '0', True, False), ('REJECT', 'POC', 'POC', '0', True, False),
    ('FAIL', 'POC', 'POC', '0', True, False), ('FAIL', 'IOC', 'POC', '0', False, True),
    ('REJECT', 'POC', 'IOC', '0', False, True), ('CANCELLED', 'POC', 'POC', '.2', False, False)])
def test_gate_post_only_terminal_reason(state, finish, tif, qty, cancelled, rejected):
    row = dict(intent(), time_in_force=tif)
    data = dict(gate_status(row, state), finish_as=finish, executed_qty=qty)
    status = checked_status(data, row, gate=True)
    assert status['terminal'] and status['rejected'] is rejected
    assert status.get('post_only_cancelled', False) is cancelled
    assert status['finish_as'] == finish


def test_bitget_post_only_cancelled():
    row = dict(intent(ex='bitget'), time_in_force='post_only')
    status = checked_status(dict(symbol='BTCUSDT', category='USDT-FUTURES', clientOid=row['cid'],
                                 orderId='12', cumExecQty='0', orderStatus='cancelled'), row, gate=False)
    assert status['post_only_cancelled'] and status['terminal'] and not status['rejected']


@pytest.mark.parametrize('oid', [None, '12'])
def test_gate_detail_history_exact_identity_and_deadline(oid, monkeypatch):
    monkeypatch.setattr('tools.crossex_exec.adapters.time.time', lambda: 100)
    row = dict(intent(), oid=oid, created_at=80)
    match = gate_status(row)
    other = dict(match, text='unrelated')
    if oid:
        other['text'], other['order_id'] = row['cid'], '13'
    http = Mock()
    http.request.side_effect = [APIError('not_found'), [other, match]]
    assert CrossEx(http).detail(row, deadline=42)['oid'] == '12'
    assert http.request.call_args_list == [
        call('GET', '/api/v4/crossex/orders/'+(oid or row['cid']), deadline=42),
        call('GET', '/api/v4/crossex/history_orders',
             {'symbol': SYMBOL, 'text': row['cid'], 'limit': 100, 'page': 1, 'from': 79000, 'to': 101000,
              **({'order_id': oid} if oid else {})}, deadline=42)]
    for rows, error in (([match, match], 'invalid_response'), ([], 'not_found')):
        original = APIError('not_found')
        http.request.side_effect = [original, rows]
        with pytest.raises(APIError, match=error) as failure:
            CrossEx(http).detail(row)
        if not rows:
            assert failure.value is original


def test_history_finds_terminal_on_second_page():
    row = dict(intent(), oid='12')
    match = dict(gate_status(row, 'FILLED'), executed_qty='1')
    http = Mock()
    http.request.side_effect = [APIError('not_found'), [dict(match, text='other')] * 100,
                                [dict(match, order_id='13'), match]]
    status = CrossEx(http).detail(row, deadline=42)
    assert status['terminal'] and status['filled'] == '1'
    first, second = http.request.call_args_list[1:]
    assert second.args[2] == dict(first.args[2], page=2)
    assert first.kwargs == second.kwargs == dict(deadline=42)


@pytest.mark.parametrize('adapter', [Bitget, CrossEx])
@pytest.mark.parametrize('fields', [{}, {'time_in_force': 'IOC'}])
def test_maker_role_requires_post_only(adapter, fields):
    http = Mock()
    with pytest.raises(ValueError, match='^invalid_time_in_force$'):
        adapter(http).place(dict(intent(), role='maker_open', **fields))
    http.request.assert_not_called()


@pytest.mark.parametrize('field,value', [('pair_id', 'other'), ('leg', 1), ('instrument', instrument('bitget').dump()),
                         ('side', 'sell'), ('position_side', 'short'), ('quantity', '2'), ('price', '99'),
                         ('reduce_only', True), ('role', 'hedge_open'), ('time_in_force', 'POC')])
def test_cid_immutable_before_send(store, field, value):
    venue = Mock()
    executor = Executor(store, {'crossex': venue}, live=True)
    row = dict(intent(), leg=0, role='maker_open')
    existing = executor.prepare(row)
    assert executor.prepare(dict(row, time_in_force='IOC')) == existing
    with pytest.raises(ValueError, match='^cid_intent_mismatch$'):
        if field == 'time_in_force':
            executor.execute_maker_open(row, authorize_send=lambda order: None)
        else:
            executor.prepare(dict(row, **{field: value}))
    assert store.order(row['cid']) == existing
    venue.place.assert_not_called()


def trade(tid='b', fee='-.02', at=1001, *, gate=True):
    if gate:
        return dict(order_id='12', transaction_id=tid, symbol=SYMBOL, qty='1', price='10',
                    fee_coin='USDT', fee=fee, create_time=at, match_role='maker')
    return dict(orderId='12', execId=tid, symbol='BTCUSDT', execQty='1', execPrice='10',
                feeDetail=[dict(feeCoin='USDT', fee=fee)], createdTime=at, tradeScope='maker')


@pytest.mark.parametrize('gate', [True, False])
def test_normalized_trade_id_and_sorted_detail(gate):
    row = dict(intent(ex='binance' if gate else 'bitget'), oid='12', filled='2')
    first = trade(gate=gate)
    second = trade('a', '0', 1000, gate=gate)
    qty, price = ('qty', 'price') if gate else ('execQty', 'execPrice')
    result = summarize_fills([first, second, dict(first, **{qty: '1.0'})], row, gate)
    assert result['fills_detail'] == [dict(detail('a', 1, 10, '0', 1000), role='maker'),
                                      dict(detail('b', 1, 10, '-0.02', 1001), role='maker')]
    assert result['trade_ids'] == ['a', 'b'] and result['fill_ms'] == 1001
    assert dec(result['fee']) == dec('-.02') and dec(result['vwap']) == 10
    coin = {'fee_coin': 'BTC'} if gate else {'feeDetail': [dict(feeCoin='BTC', fee='-.02')]}
    for conflict in (dict(first, **{qty: '2'}), dict(first, **{price: '11'}),
                     trade(fee='-.01', gate=gate), dict(first, **coin)):
        with pytest.raises(APIError, match='invalid_response'):
            summarize_fills([first, second, conflict], row, gate)


@pytest.mark.parametrize('credit', ['.02', '0', None])
def test_gate_negative_fee_needs_matching_book(credit):
    row = dict(intent(), oid='12', filled='1', created_at=1)
    http = Mock()
    book = [dict(business_id='other', coin='USDT', change='.02'),
            dict(business_id='12', coin='BTC', change='.02')]
    if credit is not None:
        book.append(dict(business_id='12', coin='USDT', change=credit))
    http.request.side_effect = [[trade()], book]
    if credit == '.02':
        assert dec(CrossEx(http).fills(row)['fee']) == dec('-.02')
    else:
        with pytest.raises(APIError, match='invalid_response'):
            CrossEx(http).fills(row)
    params = http.request.call_args_list[0].args[2]
    assert http.request.call_args == call('GET', '/api/v4/crossex/account_book',
                                          dict(params, statement_type='TRADING_FEE'))


@pytest.mark.parametrize('fee', ['0', '.02'])
def test_gate_nonnegative_fee_skips_book_unless_a_fill_is_negative(fee):
    row = dict(intent(), oid='12', filled='1')
    http = Mock()
    http.request.return_value = [trade(fee=fee)]
    assert dec(CrossEx(http).fills(row)['fee']) == dec(fee)
    assert http.request.call_count == 1
    http.request.side_effect = [[trade('x', '-.02'), trade('y', '.02')], []]
    with pytest.raises(APIError, match='invalid_response'):
        CrossEx(http).fills(dict(row, filled='2'))


def test_gate_rebate_on_next_book_page_and_duplicate_credit():
    row = dict(intent(), oid='12', filled='1')
    credit = dict(business_id='12', coin='USDT', change='.02', id='credit')
    http = Mock()
    http.request.side_effect = [[trade()], [dict(credit, business_id='other')] * 1000, [credit]]
    assert dec(CrossEx(http).fills(row)['fee']) == dec('-.02')
    assert http.request.call_args.args[2]['page'] == 2
    http.request.side_effect = [[trade()], [dict(credit, change='.01')] * 2]
    with pytest.raises(APIError, match='invalid_response'):
        CrossEx(http).fills(row)


def test_close_fills_across_midnight_from_adapter_to_ledgers(store):
    opened = order('open', 2, 10, 0, MIDNIGHT-4)
    late_open = order('refill', 1, 16, '-.06', MIDNIGHT)
    closed = dict(order('close', 2, 0, 0, None, reduce=True), oid='12')
    trades = [dict(trade('b', '.03', MIDNIGHT+1), price='15'),
              dict(trade('a', '.02', MIDNIGHT-1), price='11')]
    http = Mock()
    http.request.return_value = trades
    closed.update(CrossEx(http).fills(closed))
    store.save_orders([closed, late_open, opened])
    assert journal_pnl(store, 86401) == (dec('2.03'), dec('3.01'))
    key = 'crossex|' + SYMBOL + '|long'
    assert program_floating(store, dict(positions={key: 1}, notionals={key: 14})) == {key: 1}
    ledger = activity(MIDNIGHT, MIDNIGHT+1000)
    ledger['crossex_book'] = [statement(2, MIDNIGHT+1, 'pnl', 'TRANSACTION'),
                              statement('.06', MIDNIGHT, 'rebate'), statement('-.03', MIDNIGHT+1)]
    assert program_activity(store, ledger, 86401) == 0


@pytest.mark.parametrize('invalid', [None, '-.005001', '.02', 'NaN'])
def test_rates_are_independent_and_pruned(invalid):
    gate, bg = instrument(), instrument('bitget')
    cross, http = Mock(), Mock()
    cross.fees.return_value = [dict(exchange_type='BINANCE', future_maker_fee='-.005',
                                    special_fee_list=[dict(symbol=SYMBOL, taker_fee_rate='.0004')])]
    http.request.return_value = dict(takerFeeRate='.0006', makerFeeRate='-0.0001')
    accounts = Accounts(cross, Bitget(http), clock=lambda: 15)
    rates = {gate.market.key: '.0004', bg.market.key: '.0006'}
    assert accounts.fees([gate, bg]) == rates
    http.request.assert_called_once_with('GET', '/api/v3/account/fee-rate',
                                         dict(symbol=bg.symbol, category='USDT-FUTURES'), group='fee')
    assert accounts.maker_fees_by_market == {gate.market.key: '-.005', bg.market.key: '-0.0001'}
    assert accounts.maker_fee_times_by_market == {key: 15 for key in rates}
    cross.fees.return_value[0]['special_fee_list'][0]['maker_fee_rate'] = invalid
    http.request.return_value['makerFeeRate'] = invalid
    assert accounts.fees([gate, bg]) == accounts.fees_by_market == rates
    assert accounts.maker_fees_by_market == {}
    http.request.return_value['makerFeeRate'] = '0'
    accounts.fees([bg])
    accounts.fees([gate], prune=True)
    assert accounts.fees_by_market == {gate.market.key: '.0004'} and not accounts.maker_fees_by_market


def test_fee_instance_override_precedes_native_fee_rates(monkeypatch):
    http = Mock()
    bg, market = Bitget(http), instrument('bitget')
    accounts = Accounts(Mock(), bg)
    monkeypatch.setattr(bg, 'fee', lambda symbol: '.0007')
    assert accounts.fees([market]) == {market.market.key: '.0007'}
    assert not accounts.maker_fees_by_market
    monkeypatch.setattr(bg, 'maker_fee', lambda symbol: '-.0001', raising=False)
    accounts.fees([market])
    assert accounts.maker_fees_by_market == {market.market.key: '-.0001'}
    http.request.assert_not_called()


def test_missing_maker_fields_only_revoke_the_maker_snapshot():
    gate, bg = instrument(), instrument('bitget')
    cross, http = Mock(), Mock()
    special = dict(symbol=SYMBOL, taker_fee_rate='0', maker_fee_rate='-.0001')
    cross.fees.return_value = [dict(exchange_type='BINANCE', special_fee_list=[special])]
    http.request.return_value = dict(takerFeeRate='0', makerFeeRate='-.0001')
    accounts = Accounts(cross, Bitget(http))
    expected = {gate.market.key: '0', bg.market.key: '0'}
    assert accounts.fees([gate, bg]) == expected
    assert accounts.maker_fees_by_market == dict.fromkeys(expected, '-.0001')
    del special['maker_fee_rate']
    del http.request.return_value['makerFeeRate']
    assert accounts.fees([gate, bg]) == accounts.fees_by_market == expected
    assert not accounts.maker_fee_times_by_market


def test_older_fee_observation_cannot_restore_revoked_maker():
    bg = instrument('bitget')
    http = Mock()
    http.request.side_effect = [dict(takerFeeRate='.001', makerFeeRate='-.001'),
                                dict(takerFeeRate='.002'), dict(takerFeeRate='.001', makerFeeRate='-.001')]
    clock = Mock(side_effect=[10, 10, 30, 30, 20, 20])
    accounts = Accounts(Mock(), Bitget(http), clock=clock)
    for _ in range(3):
        accounts.fees([bg])
    assert accounts.fees_by_market == {bg.market.key: '.002'}
    assert not accounts.maker_fees_by_market


def test_funding_requires_lifetime_for_every_fill_after_epoch(store):
    ledger = activity()
    ledger['crossex_position_history'] = [dict(symbol=SYMBOL, position_side='LONG', position_id='p',
        closed_type='COMPLETE_CLOSED', create_time=1200, update_time=1500, funding_fee='0')]
    snapshot = dict(raw_positions=dict(crossex=[], bitget=[]), activity=ledger)
    anchor = dict(captured_at=1, funding_positions={}, history_index={})
    row = order('a', 2, 10, 0, 1500, fills_detail=[detail('1', 1, 10, '0', 1199),
                                                   detail('2', 1, 10, '0', 1500)])
    store.save_order(row)
    with pytest.raises(ValueError, match='program_funding_lifetime_missing'):
        funding_continuity(store, anchor, snapshot)
    for valid in (999, 1200):
        row['fills_detail'][0]['ts_ms'] = valid
        store.save_order(row)
        assert funding_continuity(store, anchor, snapshot)


def test_close_and_gap_weighted_entries_ignore_unfilled_cancellations():
    rows = [order('short', 4, 15, 0, 22, leg=1, sent_ms=13),
            order('long2', 3, 14, '-.06', 45, sent_ms=11),
            order('long1', 1, 10, '-.02', 20, sent_ms=10),
            dict(leg=0, reduce_only=False, filled='0')]
    books = [dict(bids=[['14', '4']]), dict(asks=[['15', '4']])]
    pair = dict(open_orders=rows)
    assert close_net_bps(pair, books, [0, 0], 2) == (2 + dec('.04')) * 10000 / 26
    assert _gap(rows, 'sent_ms') == 3 and _gap(rows, 'fill_ms') == 23
    rows[1]['sent_ms'] = None
    assert _gap(rows, 'sent_ms') is None
    with pytest.raises(ValueError, match='invalid_close_inputs'):
        close_net_bps(pair, books, ['-.01', 0], 2)
    with pytest.raises(ValueError, match='invalid_open_orders'):
        close_net_bps(dict(open_orders=rows+[dict(rows[1], reduce_only=True)]), books, [0, 0], 2)
    with pytest.raises(ValueError, match='invalid_open_quantity'):
        close_net_bps(dict(open_orders=[rows[0], rows[2]]), books, [0, 0], 2)


class ExternalRebateTests(ObservedFixture, unittest.TestCase):
    def test_external_rebate_requires_same_order_book_credit(self):
        self.trade(BINANCE, fee='-.01')
        self.book[-1]['business_id'] = 'other'
        with self.assertRaises(ValueError):
            self.prove()
        self.book[-1]['business_id'] = self.trades[0]['order_id']
        result = self.prove()
        self.assertEqual(dec(result['external_cash_by_currency']['USDT']), dec('.01'))

    def test_external_rebate_above_one_percent_is_invalid(self):
        self.trade(BINANCE, fee='-1.001')
        with self.assertRaises(ValueError):
            self.prove()
