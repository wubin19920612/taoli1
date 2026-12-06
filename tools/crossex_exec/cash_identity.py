"""Account-book cash domains are distinct from the underlying contract venue.

Only cash rows may use the observed CROSSEX/USDT settlement domain. Position,
trade, catalog and registration identities retain their strict venue semantics.
"""
from .position_values import position_identity


# 实盘 account_book 证实 CrossEx 站内 USDT 永续（含 ASTER）现金流水均落 CROSSEX/USDT；
# 持仓、成交、目录与外仓登记身份仍保持严格原始交易所语义，绝不放宽非 USDT 币种。
USDT_CEX = frozenset(('BINANCE', 'OKX', 'GATE', 'BYBIT', 'BITGET', 'ASTER'))
# 二期 USDC 原生 DEX 主市场（严格要求 dex == ""，绝不放行 HIP-3 子 DEX，且现金流水绝不允许走 CROSSEX/USDT）。
USDC_DEX = frozenset(('HYPERLIQUID', 'LIGHTER'))


def cash_identity(row, expected=None):
    identity = position_identity('crossex', row['symbol'])
    exchange = row['exchange_type']
    if exchange == 'CROSSEX':
        if (identity['exchange_type'] not in USDT_CEX or identity['quote'] != 'USDT'
                or row['coin'] != 'USDT'):
            raise ValueError('cash_identity')
        exchange = identity['exchange_type']
    # Check all other explicit identity fields too; never mutate the raw row or
    # change the asset-domain key used by cash balance continuity.
    checked = position_identity('crossex', row['symbol'], dict(row, exchange_type=exchange),expected=expected)
    if row['coin'] != checked['quote'] or (expected is not None and checked != expected):
        raise ValueError('cash_identity')
    return checked


def program_contract_identity(instrument):
    raw_symbol = instrument.get('market', {}).get('raw_symbol', '')
    if not isinstance(raw_symbol, str) or ':' in raw_symbol:
        raise ValueError('program_cash_identity')
    identity = position_identity('crossex', instrument['symbol'], dict(
        exchange_type=instrument['market']['exchange'].upper(),
        business_type=instrument['market']['market_type'].upper(), quote=instrument['spec']['quote']))
    if identity['dex']:
        raise ValueError('program_cash_identity')
    if identity['quote'] == 'USDT':
        return identity
    if identity['quote'] == 'USDC' and identity['exchange_type'] in USDC_DEX:
        return identity
    raise ValueError('program_cash_identity')
