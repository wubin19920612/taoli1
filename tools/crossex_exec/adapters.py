"""Documented private routes. These are exercised ONLY against localhost in tests."""
from collections import defaultdict
import json
import re
import time
from urllib.parse import quote
from tools.fill_sim.core import dec
from ._parse import ioc_send_shrink_enabled
from .transport import APIError, REDACTOR
from .history import history, page_rows


def _wrap_shrink_before_send(i, body, before_send):
    if before_send is None:
        return None
    shrink_on = getattr(before_send, 'shrink_enabled', None)
    if shrink_on is None:
        shrink_on = ioc_send_shrink_enabled()
    if not shrink_on:
        return before_send
    q0 = dec(i['quantity'])
    p0 = i['price']
    cid0 = i['cid']

    def _bs():
        before_send()
        q_raw = i.get('quantity')
        try:
            if not isinstance(q_raw, str):
                raise ValueError('bad_qty')
            q_now = dec(q_raw)
        except Exception:
            raise APIError('unknown') from None
        if not q_now.is_finite() or not (0 < q_now <= q0) or i.get('price') != p0 or i.get('cid') != cid0:
            raise APIError('unknown')
        body['qty'] = q_raw

    on_send = getattr(before_send, 'on_send', None)
    if on_send is not None:
        _bs.on_send = on_send
    _bs.shrink_enabled = True
    return _bs


def _extract_venue_rejection(raw_reason):
    """安全提取上游拒单码与脱敏说明；清洗失败仅丢诊断，绝不丢弃终态。"""
    try:
        if raw_reason is None or isinstance(raw_reason, bool):
            return None, None
        code = None
        msg = None
        parsed = None
        root_pairs = None
        if isinstance(raw_reason, dict):
            parsed = raw_reason
        elif isinstance(raw_reason, str):
            text = raw_reason.strip()
            if not text:
                return None, None
            if text.startswith('{') and len(text) <= 4096:
                try:
                    last_pairs = [None]
                    def _keep_pairs(pairs):
                        last_pairs[0] = pairs
                        return dict(pairs)
                    loaded = json.loads(text, object_pairs_hook=_keep_pairs)
                    if isinstance(loaded, dict):
                        parsed = loaded
                        root_pairs = last_pairs[0]
                except Exception:
                    parsed = None
            if parsed is None:
                msg = text
                if re.fullmatch(r'-?[0-9]{1,10}', text) and str(REDACTOR.clean(text)) == text:
                    code = text
        elif type(raw_reason) is int:
            cand = str(raw_reason)
            msg = cand
            if re.fullmatch(r'-?[0-9]{1,10}', cand) and str(REDACTOR.clean(cand)) == cand:
                code = cand
        elif isinstance(raw_reason, float):
            msg = str(raw_reason)
        else:
            return None, None
        if parsed is not None:
            raw_codes = [v for k, v in root_pairs if k == 'code'] if root_pairs is not None else [parsed.get('code')]
            for raw_code in raw_codes:
                if type(raw_code) in (int, str):
                    cleaned_code = str(raw_code).strip()
                    if (cleaned_code and cleaned_code.isascii() and len(cleaned_code) <= 48
                            and re.fullmatch(r'[A-Za-z0-9_.:-]+', cleaned_code)
                            and str(REDACTOR.clean(cleaned_code)) == cleaned_code):
                        if cleaned_code == '-5018':
                            code = '-5018'
                            break
                        code = cleaned_code
            for field in ('msg', 'message', 'label', 'reason'):
                val = parsed.get(field)
                if type(val) in (str, int, float):
                    msg = str(val)
                    break
            if msg is None and code is None:
                return None, None
        if msg is not None:
            msg = str(REDACTOR.clean(msg))
            msg = msg.replace('\u2018', "'").replace('\u2019', "'").replace('\u201c', '"').replace('\u201d', '"')
            msg = ' '.join(msg.split())
            msg = ''.join(ch if 32 <= ord(ch) < 127 else '?' for ch in msg)
            msg = msg[:160].strip() or None
        return code, msg
    except Exception:
        return None, None


def identifier(value):
    value = str(value)
    if not re.fullmatch(r'[A-Za-z0-9_-]{1,64}', value):
        raise ValueError('invalid_order_id')
    return value


def validate_intent(i):
    identifier(i['cid'])
    identifier(i['instrument']['symbol'])
    if i['side'] not in ('buy','sell') or i['position_side'] not in ('long','short'):
        raise ValueError('invalid_direction')
    if type(i['reduce_only']) is not bool or min(dec(i['quantity']),dec(i['price'])) <= 0:
        raise ValueError('invalid_order')
    if 'close_position_api' in i:
        if type(i['close_position_api']) is not bool:
            raise ValueError('invalid_close_position_intent')
        if i['close_position_api']:
            if not i['reduce_only']:
                raise ValueError('invalid_close_position_intent')
            market = i.get('instrument', {}).get('market')
            if isinstance(market, dict) and market.get('exchange') == 'bitget':
                raise ValueError('invalid_close_position_intent')
            expected_side = 'sell' if i['position_side'] == 'long' else 'buy'
            if i['side'] != expected_side:
                raise ValueError('invalid_close_position_intent')


def checked_status(data, i, *, gate):
    oid, cid, qty = ('order_id','text','executed_qty') if gate else ('orderId','clientOid','cumExecQty')
    if gate and i.get('close_position_api') is True:
        if (data.get('symbol') != i['instrument']['symbol']
                or not i.get('oid') or str(data.get(oid)) != i['oid']):
            raise APIError('invalid_response')
    elif (data.get('symbol') != i['instrument']['symbol'] or data.get(cid) != i['cid']
            or (i.get('oid') and str(data.get(oid)) != i['oid'])):
        raise APIError('invalid_response')
    if not gate and data.get('category') != 'USDT-FUTURES':
        raise APIError('invalid_response')
    state = data['state' if gate else 'orderStatus']
    terminal = {'FILLED','CANCELLED','FAIL','REJECT'} if gate else {'filled','cancelled'}
    active = {'NEW','OPEN','PARTIALLY_FILLED'} if gate else {'live','new','partially_filled'}
    if state not in terminal | active:
        raise APIError('invalid_response')
    filled = dec(data[qty])
    if filled < 0 or filled > dec(i['quantity']):
        raise APIError('invalid_response')
    average=data.get('executed_avg_price' if gate else 'avgPrice')
    try:
        average=str(dec(average)) if average is not None and dec(average)>0 else None
    except ValueError:
        average=None
    status = dict(oid=identifier(data[oid]), venue_state=state, filled=str(data[qty]), terminal=state in terminal,
                  rejected=state in ('FAIL','REJECT'), average_price=average)
    if gate and 'finish_as' in data:
        status['finish_as'] = data['finish_as']
    if i.get('time_in_force') in ('POC', 'post_only') and not filled and (
            state in ('CANCELLED', 'cancelled') or status['rejected'] and data.get('finish_as') == 'POC'):
        status.update(post_only_cancelled=True, rejected=False)
    if gate and status['rejected'] and status.get('post_only_cancelled') is not True:
        reject_code, reject_reason = _extract_venue_rejection(data.get('reason'))
        if reject_code is not None:
            status['venue_reject_code'] = reject_code
        if reject_reason is not None:
            status['venue_reject_reason'] = reject_reason
    return status


def _expected_fee_coin(i, gate):
    if not gate:
        return 'USDT'
    spec = i.get('instrument', {}).get('spec')
    if not isinstance(spec, dict) or 'quote' not in spec:
        raise APIError('invalid_response')
    quote = spec['quote']
    if quote not in ('USDT', 'USDC'):
        raise APIError('invalid_response')
    return quote


def summarize_fills(rows, i, gate):
    expected_coin = _expected_fee_coin(i, gate)
    seen_by_tid = {}
    details = []
    cost = quantity = fee = dec(0)
    fees_by_coin = defaultdict(lambda: dec(0))
    unknown_fee_coins = set()
    for r in rows:
        oid = str(r['order_id' if gate else 'orderId'])
        if oid != i['oid']:
            continue
        if r['symbol'] != i['instrument']['symbol']:
            raise APIError('invalid_response')
        tid = identifier(r['transaction_id' if gate else 'execId'])
        q, p = dec(r['qty' if gate else 'execQty']), dec(r['price' if gate else 'execPrice'])
        if q <= 0 or p <= 0:
            raise APIError('invalid_response')
        if gate:
            fc = r.get('fee_coin')
            # 缺失/空/非字符串 fee_coin 不丢弃成交，标记为未知币种并走 accounting_pending=True fail-closed。
            row_coin = fc if isinstance(fc, str) and fc else '<missing>'
            row_fee = dec(r['fee'])
        else:
            if not r['feeDetail']:
                raise APIError('invalid_response')
            row_fee = dec(0)
            for part in r['feeDetail']:
                if part['feeCoin'] != 'USDT' or part.get('deduction','no') != 'no':
                    raise APIError('invalid_response')
                row_fee += dec(part['fee'])
            row_coin = 'USDT'
        at = dec(r['create_time' if gate else 'createdTime'])
        role = r.get('match_role' if gate else 'tradeScope')
        amounts = (q, p, row_fee, row_coin)
        if tid in seen_by_tid:
            if amounts != seen_by_tid[tid]:
                raise APIError('invalid_response')
            continue
        seen_by_tid[tid] = amounts
        quantity += q
        cost += q*p
        fees_by_coin[row_coin] += row_fee
        ts_ms = int(at) if at == at.to_integral_value() else float(at)
        entry = dict(tid=tid, qty=str(q), price=str(p), fee=str(row_fee), ts_ms=ts_ms, role=role)
        if row_coin != expected_coin:
            unknown_fee_coins.add(row_coin)
            entry['fee_coin'] = row_coin
        else:
            fee += row_fee
        details.append(entry)
    if quantity != dec(i['filled']):
        raise APIError('invalid_response')
    details.sort(key=lambda f: (f['ts_ms'], f['tid']))
    if unknown_fee_coins:
        # 未知/异币/缺失手续费币种绝不丢弃成交记录，保留完整明细并 fail-closed 置 accounting_pending=True 阻断新开。
        return dict(vwap=str(cost/quantity) if quantity else None, fee=None,
                    fees_by_coin={k: str(v) for k, v in sorted(fees_by_coin.items())},
                    unknown_fee_coins=sorted(unknown_fee_coins),
                    fill_ms=details[-1]['ts_ms'] if details else None, trade_ids=sorted(seen_by_tid),
                    accounting_pending=True, fills_detail=details)
    return dict(vwap=str(cost/quantity) if quantity else None, fee=str(fee),
                fees_by_coin={k: str(v) for k, v in sorted(fees_by_coin.items())},
                fill_ms=details[-1]['ts_ms'] if details else None, trade_ids=sorted(seen_by_tid),
                accounting_pending=False, fills_detail=details)


class CrossEx:
    def __init__(self, http, mode='DUAL'):
        if mode not in ('SINGLE','DUAL'):
            raise ValueError('invalid_position_mode')
        self.http, self.mode = http, mode

    def place(self, i, before_send=None, lease=None):
        validate_intent(i)
        if i.get('close_position_api') is True:
            if not i['reduce_only']:
                raise ValueError('invalid_close_position_intent')
            data = self.http.request(
                'POST', '/api/v4/crossex/position',
                body=dict(
                    symbol=i['instrument']['symbol'],
                    position_side='NONE' if self.mode == 'SINGLE' else i['position_side'].upper(),
                ),
                before_send=before_send, group='write',
                **({'lease': lease} if lease is not None else {}),
            )
            if not isinstance(data, dict) or not data.get('order_id'):
                raise APIError('invalid_response')
            return identifier(data['order_id'])
        tif = i.get('time_in_force', 'IOC')
        if (tif not in ('IOC', 'POC') or i['reduce_only'] and tif != 'IOC'
                or i.get('role') == 'maker_open' and tif != 'POC'):
            raise ValueError('invalid_time_in_force')
        body = dict(
            text=i['cid'], symbol=i['instrument']['symbol'], side=i['side'].upper(), type='LIMIT',
            time_in_force=tif, qty=i['quantity'], price=i['price'],
            reduce_only='true' if i['reduce_only'] else 'false',
            position_side='NONE' if self.mode=='SINGLE' else i['position_side'].upper())
        data = self.http.request('POST','/api/v4/crossex/orders', body=body,
            before_send=_wrap_shrink_before_send(i, body, before_send), group='write',
            **({'lease': lease} if lease is not None else {}))
        if data.get('text') != i['cid']:
            raise APIError('invalid_response')
        return identifier(data['order_id'])

    def detail(self, i, deadline=None):
        close_pos = i.get('close_position_api') is True
        if close_pos and not i.get('oid'):
            # POST /crossex/position 无客户端 text 字段；ACK 丢失时缺少交易所可验证请求关联，
            # 必须 fail-closed 维持 UNKNOWN，禁止通过时间窗启发式绑定外部/手工订单。
            raise APIError('unknown')
        try:
            data = self.http.request('GET','/api/v4/crossex/orders/'+quote(identifier(i.get('oid') or i['cid'])),deadline=deadline)
        except APIError as err:
            symbol = i.get('instrument', {}).get('symbol')
            if err.kind != 'not_found' or not symbol or (not close_pos and not i.get('cid')):
                raise
            path = '/api/v4/crossex/history_orders'
            params = dict(symbol=symbol, limit=100)
            if not close_pos:
                params['text'] = i['cid']
            if i.get('oid'):
                params['order_id'] = i['oid']
            if i.get('created_at') is not None:
                params.update({'from': int(i['created_at'] * 1000) - 1000, 'to': int(time.time() * 1000) + 1000})
            for page in range(1, 21):
                data = self.http.request('GET', path, dict(params, page=page), deadline=deadline)
                try:
                    rows, _ = page_rows(data, path, cursor=False, limit=100)
                    if close_pos:
                        matches = [r for r in rows if str(r.get('order_id')) == i['oid']]
                    else:
                        matches = [r for r in rows if r.get('text') == i['cid']
                                   and (not i.get('oid') or str(r.get('order_id')) == i['oid'])]
                except (ValueError, AttributeError):
                    raise APIError('invalid_response') from None
                if len(matches) == 1:
                    return checked_status(matches[0], i, gate=True)
                if matches:
                    raise APIError('invalid_response')
                if len(rows) < 100:
                    raise
            else:
                raise APIError('invalid_response')
        return checked_status(data,i,gate=True)

    def cancel(self, i, *, deadline=None):
        if i.get('close_position_api') is True and not i.get('oid'):
            raise APIError('unknown')
        return self.http.request('DELETE','/api/v4/crossex/orders/'+quote(identifier(i.get('oid') or i['cid'])),
                                 group='write', deadline=deadline)

    def _order_history(self, i, path, end, **filters):
        rows = []
        params = {'symbol': i['instrument']['symbol'], 'from': int(i['created_at'] * 1000) - 1000,
                  'to': end, 'limit': 1000, **filters}
        for page in range(1,21):
            data = self.http.request('GET', path, dict(params, page=page))
            try:
                batch, _ = page_rows(data, path, cursor=False, limit=1000)
            except ValueError:
                raise APIError('invalid_response') from None
            rows.extend(batch)
            if len(batch) < 1000:
                return rows
        raise APIError('invalid_response')

    def fills(self, i):
        if not i.get('oid'):
            raise APIError('unknown')
        end = int(time.time() * 1000) + 1000
        rows = self._order_history(i, '/api/v4/crossex/history_trades', end)
        summary = summarize_fills(rows, i, True)
        if not summary['accounting_pending'] and any(dec(f['fee']) < 0 for f in summary['fills_detail']):
            try:
                self._verify_rebate(i, summary, end)
            except Exception as err:
                # 返佣查询/核验失败时在异常上附带已验证成交明细，供 execution.account 持久化且置待核不丢成交。
                err.partial_fills = dict(summary, fee=None, accounting_pending=True, rebate_unverified=True)
                raise
        return summary

    def _verify_rebate(self, i, summary, end):
        symbol = i['instrument']['symbol']
        expected_coin = _expected_fee_coin(i, True)
        rows = self._order_history(i, '/api/v4/crossex/account_book', end, statement_type='TRADING_FEE')
        try:
            matched = [r for r in rows if str(r['business_id']) == str(i['oid'])
                       and r['coin'] == expected_coin and r.get('symbol', symbol) == symbol
                       and r.get('statement_type', 'TRADING_FEE') == 'TRADING_FEE']
            ids = [str(r['id']) for r in matched if r.get('id') is not None]
            if (not matched or len(set(ids)) != len(ids)
                    or -sum(dec(r['change']) for r in matched) != dec(summary['fee'])):
                raise ValueError
        except (ValueError, KeyError, TypeError):
            raise APIError('invalid_response') from None

    def account(self):
        return self.http.request('GET','/api/v4/crossex/accounts',group='account')

    def history(self,kind,start_ms,end_ms):
        if kind not in ('account_book','history_trades') or not 0<=start_ms<=end_ms:
            raise ValueError('invalid_history_request')
        key='id' if kind=='account_book' else 'transaction_id'
        return history(self.http,'crossex','/api/v4/crossex/'+kind,start_ms,end_ms,
                       key=lambda r:r[key],limit=1000)

    def positions(self, *, deadline=None):
        return self.http.request('GET','/api/v4/crossex/positions',group='position',deadline=deadline)

    def funding_records(self,start_ms,end_ms):
        return history(self.http,'crossex','/api/v4/crossex/account_book',start_ms,end_ms,
            key=lambda r:r['id'],limit=1000,filters=dict(statement_type='FUNDING_FEE'))

    def position_history(self,start_ms,end_ms,*,symbol=None):
        return history(self.http,'crossex','/api/v4/crossex/history_positions',start_ms,end_ms,
            key=lambda r:(r['position_id'],r['update_time'],r['closed_type']),limit=1000,
            filters=dict(symbol=symbol) if symbol else None)

    def history_orders(self,start_ms,end_ms,*,symbol=None):
        return history(self.http,'crossex','/api/v4/crossex/history_orders',start_ms,end_ms,
            key=lambda r:r['order_id'] if isinstance(r['order_id'],str) else (
                str(r['order_id']) if type(r['order_id']) is int else None),
            limit=100,filters=dict(symbol=symbol) if symbol else None)

    def history_trades(self,start_ms,end_ms,*,symbol=None):
        return history(self.http,'crossex','/api/v4/crossex/history_trades',start_ms,end_ms,
            key=lambda r:r['transaction_id'],limit=1000,
            filters=dict(symbol=symbol) if symbol else None)

    def open_orders(self, *, request_deadline=None):
        # Documented complete current list; no symbol/venue filter may hide debt
        # or foreign orders during an administrative flat-account verification.
        rows=self.http.request('GET','/api/v4/crossex/open_orders',
                               deadline=request_deadline() if request_deadline else None)
        if not isinstance(rows,list):
            raise APIError('invalid_response')
        return rows

    def fees(self):
        return self.http.request('GET','/api/v4/crossex/fee',group='fee')

    def leverage(self, symbols, *, deadline=None):
        return self.http.request('GET','/api/v4/crossex/positions/leverage',{'symbols':','.join(symbols)},
                                 deadline=deadline)

    def set_leverage(self, symbol, leverage, *, before_send, deadline=None):
        data = self.http.request('POST', '/api/v4/crossex/positions/leverage',
                                 body=dict(symbol=symbol, leverage=leverage),
                                 group='write', before_send=before_send, deadline=deadline)
        if not isinstance(data, dict) or data.get('symbol') != symbol or dec(data.get('leverage')) <= 0:
            raise APIError('invalid_response')


class Bitget:
    def __init__(self, http, mode='hedge_mode'):
        if mode not in ('one_way_mode','hedge_mode'):
            raise ValueError('invalid_position_mode')
        self.http, self.mode = http, mode

    def place(self, i, before_send=None, lease=None):
        validate_intent(i)
        if i.get('close_position_api'):
            raise ValueError('invalid_close_position_intent')
        raw_tif = i.get('time_in_force', 'ioc')
        if raw_tif in ('IOC', 'ioc'):
            tif = 'ioc'
        elif raw_tif in ('POC', 'post_only') and not i['reduce_only']:
            tif = 'post_only'
        else:
            raise ValueError('invalid_time_in_force')
        if i.get('role') == 'maker_open' and tif != 'post_only':
            raise ValueError('invalid_time_in_force')
        if len(i['cid']) > 32:
            raise ValueError('bitget_client_id_too_long')
        expected = ('sell' if i['position_side']=='long' else 'buy') if i['reduce_only'] else ('buy' if i['position_side']=='long' else 'sell')
        if i['side'] != expected:
            raise ValueError('inconsistent_position_direction')
        data = dict(symbol=i['instrument']['symbol'], category='USDT-FUTURES', marginMode='crossed',
                    qty=i['quantity'], price=i['price'], side=i['side'], orderType='limit',
                    timeInForce=tif,clientOid=i['cid'])
        if self.mode == 'hedge_mode':
            # UTA closes by opposite side + the existing position side.
            # reduceOnly is documented ONLY for one-way mode.
            data['posSide']=i['position_side']
        else:
            data['reduceOnly']='yes' if i['reduce_only'] else 'no'
        response = self.http.request('POST','/api/v3/trade/place-order',body=data,
                                     before_send=_wrap_shrink_before_send(i, data, before_send),group='write',
                                     **({'lease': lease} if lease is not None else {}))
        if response.get('clientOid') != i['cid']:
            raise APIError('invalid_response')
        return identifier(response['orderId']) if response.get('orderId') else None

    def detail(self, i, deadline=None):
        params = {'orderId':i['oid']} if i.get('oid') else {'clientOid':i['cid']}
        try:
            data = self.http.request('GET','/api/v3/trade/order-info',params,deadline=deadline)
        except APIError as err:
            symbol = i.get('instrument', {}).get('symbol')
            if err.kind != 'not_found' or not symbol or not i.get('cid'):
                raise
            path = '/api/v3/trade/history-orders'
            hparams = dict(category='USDT-FUTURES', symbol=symbol, limit=100)
            if i.get('created_at') is not None:
                start_ms = max(0, int(i['created_at'] * 1000) - 1000)
                end_ms = int(time.time() * 1000) + 1000
                if end_ms < start_ms or end_ms - start_ms > 30 * 86400000:
                    raise
                hparams.update(startTime=str(start_ms), endTime=str(end_ms))
            seen = set()
            for _ in range(20):
                page = self.http.request('GET', path, dict(hparams), deadline=deadline)
                try:
                    rows, cursor = page_rows(page, path, cursor=True, limit=100)
                    matches = [
                        r for r in rows
                        if isinstance(r, dict)
                        and r.get('clientOid') == i['cid']
                        and (not i.get('oid') or str(r.get('orderId')) == i['oid'])
                    ]
                except (ValueError, AttributeError):
                    raise APIError('invalid_response') from None
                if len(matches) == 1:
                    return checked_status(matches[0], i, gate=False)
                if matches:
                    raise APIError('invalid_response')
                if not cursor:
                    raise
                if cursor in seen:
                    raise APIError('invalid_response')
                seen.add(cursor)
                hparams['cursor'] = cursor
            raise APIError('invalid_response')
        return checked_status(data,i,gate=False)

    def cancel(self, i, *, deadline=None):
        body = dict(category='USDT-FUTURES')
        body.update({'orderId':i['oid']} if i.get('oid') else {'clientOid':i['cid']})
        return self.http.request('POST','/api/v3/trade/cancel-order',body=body,group='write',deadline=deadline)

    def paged(self, path, params, *, request_deadline=None):
        rows, seen = [], set()
        params=dict(params,limit=100)
        for _ in range(20):
            data=self.http.request('GET',path,params,deadline=request_deadline() if request_deadline else None)
            try:
                batch,cursor=page_rows(data,path,cursor=True,limit=100)
            except ValueError:
                raise APIError('invalid_response') from None
            rows.extend(batch)
            if not cursor:
                return rows
            if cursor in seen:
                raise APIError('invalid_response')
            seen.add(cursor)
            params['cursor']=cursor
        raise APIError('invalid_response')

    def fills(self, i):
        rows=self.paged('/api/v3/trade/fills',dict(category='USDT-FUTURES',orderId=i['oid']))
        return summarize_fills(rows,i,False)

    def history_orders(self,start_ms,end_ms,*,symbol=None):
        return history(self.http,'bitget','/api/v3/trade/history-orders',start_ms,end_ms,
                       key=lambda r:r['orderId'],limit=100,cursor=True,
                       filters=dict(symbol=symbol) if symbol else None)

    def symbol_fills(self,start_ms,end_ms,*,symbol):
        return history(self.http,'bitget','/api/v3/trade/fills',start_ms,end_ms,
                       key=lambda r:r['execId'],limit=100,cursor=True,
                       filters=dict(symbol=symbol))

    def account(self):
        return self.http.request('GET','/api/v3/account/assets',group='account')

    def financial_records(self,start_ms,end_ms):
        # Do not filter funding only: unknown cash flows must remain visible.
        return history(self.http,'bitget','/api/v3/account/financial-records',start_ms,end_ms,
                       key=lambda r:r['id'],limit=100,cursor=True)

    def funding_records(self,start_ms,end_ms):
        rows=[]
        for kind in ('CONTRACT_MAIN_SETTLE_FEE_USER_IN','CONTRACT_MAIN_SETTLE_FEE_USER_OUT'):
            rows.extend(history(self.http,'bitget','/api/v3/account/financial-records',start_ms,end_ms,
                key=lambda r:r['id'],limit=100,cursor=True,filters=dict(type=kind)))
        return rows

    def position_history(self,start_ms,end_ms,*,symbol=None):
        return history(self.http,'bitget','/api/v3/position/history-position',start_ms,end_ms,
                         key=lambda r:r['positionId'],limit=100,cursor=True,
                         filters=dict(symbol=symbol) if symbol else None)

    def settings(self, *, deadline=None):
        return self.http.request('GET','/api/v3/account/settings',group='account',deadline=deadline)

    def set_leverage(self, symbol, leverage, *, before_send, deadline=None):
        # UTA cross leverage applies to both sides of a hedge-mode contract.
        result = self.http.request('POST', '/api/v3/account/set-leverage',
                                   body=dict(category='USDT-FUTURES', symbol=symbol,
                                             marginMode='crossed', leverage=leverage),
                                   group='write', before_send=before_send, deadline=deadline)
        if result != 'success':
            raise APIError('invalid_response')

    def positions(self, *, deadline=None):
        data=self.http.request('GET','/api/v3/position/current-position',
                               dict(category='USDT-FUTURES'),group='position',deadline=deadline)
        rows=data['list']  # C1 observed null specifically for an empty current-position list.
        if rows is None:
            return []
        if not isinstance(rows,list):
            raise ValueError('positions_unknown')
        return rows

    def open_orders(self, *, request_deadline=None):
        return self.paged('/api/v3/trade/unfilled-orders',dict(category='USDT-FUTURES'),
                          request_deadline=request_deadline)

    def open_strategy_orders(self, *, deadline=None):
        return self.http.request('GET', '/api/v3/trade/unfilled-strategy-orders',
                                 dict(category='USDT-FUTURES'), deadline=deadline)

    def fee(self, symbol):
        return self.http.request('GET','/api/v3/account/fee-rate',
                                 dict(symbol=symbol,category='USDT-FUTURES'),group='fee')['takerFeeRate']

    def fee_rates(self, symbol):
        data = self.http.request('GET', '/api/v3/account/fee-rate',
                                 dict(symbol=symbol, category='USDT-FUTURES'), group='fee')
        return data['takerFeeRate'], data.get('makerFeeRate')
