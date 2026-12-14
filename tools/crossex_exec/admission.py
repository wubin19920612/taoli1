"""Additional opening-only ceilings. No orders, I/O, or relaxed fallbacks."""
from copy import copy
import os
from statistics import median

from tools.fill_sim.core import Book, Market, dec, timestamp
from .baseline import BATCH_URLS, FRESH_SECONDS
from .quote_pricing import quote_usdt_bounds


MAX_BOOK_SKEW_MS = dec('500')  # 11-18 user: relaxed from 300 after sim review
MAX_BOOK_AGE_SECONDS = dec('1')
MAX_FUNDING_DIFF_BPS_H = dec('10')
MAX_FUNDING_RATE_8H = dec('0.005')
MAX_BASELINE_BPS = dec('50')  # 11-18 user: relaxed from 10 after sim review
MAX_BASELINE_MAD_BPS = dec('50')
MAX_NORMAL_DEVIATION_BPS = dec('10')
MIN_OUTLIER_SHARE = dec('0.7')
MIN_VENUES = 3
BOOK_RETRIES = 1
# These counters are always present in the public summary, even at zero.
SKIP_REASONS = ('book_skew', 'book_stale', 'funding_diff', 'baseline_not_flat',
                'not_single_venue_outlier', 'too_few_venues', 'size_too_small', 'oi_missing',
                'mapping_ratio_mismatch', 'volume_too_low', 'volume_unknown', 'category_unconfirmed',
                'identity_price_mismatch', 'tick_too_coarse', 'exchange_open_excluded')
REVIEW_SKIP_REASONS = SKIP_REASONS + (
    'baseline_warming', 'structural_spread', 'pair_cooldown', 'instrument_cooldown', 'mapping_unconfirmed',
    'excluded', 'external_contract_forbidden', 'leverage_set_failed', 'leverage_set_skipped',
    'funding_unavailable', 'usdc_live_disabled', 'lighter_live_disabled', 'usdc_maker_disabled',
    'fx_unavailable',
)


OPEN_EXCLUDED_EXCHANGE_ALLOWLIST = frozenset(BATCH_URLS) | frozenset(('hyperliquid', 'lighter'))


def open_excluded_exchanges(environ=None) -> frozenset[str]:
    """解析自动开仓排除交易所白名单（仅作用于自动开仓，绝不影响平仓、对冲、恢复、手动开仓或参考价采集）。"""
    env = os.environ if environ is None else environ
    raw = env.get('CROSSEX_OPEN_EXCLUDED_EXCHANGES', '')
    if raw is None:
        return frozenset()
    if not isinstance(raw, str):
        raise ValueError('invalid_open_excluded_exchanges')
    text = raw.strip()
    if not text:
        return frozenset()
    out = set()
    for part in text.split(','):
        tok = part.strip().lower()
        if not tok or any(ch.isspace() for ch in tok) or tok not in OPEN_EXCLUDED_EXCHANGE_ALLOWLIST or tok in out:
            raise ValueError('invalid_open_excluded_exchanges')
        out.add(tok)
    return frozenset(out)


def check_open_excluded_exchanges(instruments, *, excluded=None) -> None:
    """自动开仓交易所排除门禁：任一腿属于配置排除集合即抛 AdmissionError('exchange_open_excluded')。"""
    ex_set = open_excluded_exchanges() if excluded is None else excluded
    if not ex_set:
        return
    if not isinstance(ex_set, (set, frozenset)):
        raise ValueError('invalid_open_excluded_exchanges')
    for inst in instruments:
        market = getattr(inst, 'market', None)
        ex = getattr(market, 'exchange', None)
        if not isinstance(ex, str) or not ex.strip():
            raise AdmissionError('exchange_open_excluded')
        if ex.lower() in ex_set:
            raise AdmissionError('exchange_open_excluded')


def exec_trigger_reason(payload, now):
    """执行器本地首筛，时间单位为 UTC 秒。"""
    try:
        tier, liquidity = payload.get('spread_tier'), payload.get('liquidity')
        eligible = (tier in ('0.2–0.3%', '0.3–0.5%', '0.5–1%', '1–2%', '2–5%', '>5%')
                    and liquidity in ('gt50k', '5k-50k', '500-5k'))
        if (payload.get('strategy_version') != 'shadow-v2' or payload.get('variant') != 'conv-half'
                or not eligible or payload.get('fake_flag') is not False):
            return 'skipped_filter'
        if not isinstance(payload.get('symbol'), str) or not payload['symbol'].strip():
            return 'invalid_trigger'
        buy, sell = (Market.from_payload(payload[key]) for key in ('buy_market_key', 'sell_market_key'))
        if buy.market_type != 'future' or sell.market_type != 'future':
            return 'unsupported_spot'
        if buy.exchange == sell.exchange:
            return 'same_exchange'
        opened = dec(timestamp(payload['opened_at']))
        now = dec(now)
    except (KeyError, TypeError, ValueError, AttributeError, OverflowError, OSError):
        return 'invalid_trigger'
    if now - opened > 120:
        return 'skipped_stale_trigger'
    if opened > now + 5:
        return 'skipped_future_trigger'
    return None


class AdmissionError(ValueError):
    def __init__(self, reason, *, send=False, subreason=None):
        self.reason = reason
        self.subreason = subreason
        # Retain the old diagnostic substring for existing send-age regressions.
        super().__init__('send_book_stale' if send and reason == 'book_stale' else reason)


def book_dict(book):
    return book if isinstance(book, dict) else book.to_dict()


def book_time(book):
    if isinstance(book, Book):
        return dec(book.received_at if book.exchange_at is None else book.exchange_at)
    row = book_dict(book)
    return dec(row['received_at'] if row.get('exchange_at') is None else row['exchange_at'])


def book_skew_ms(books):
    """Observation only: bad/missing timestamps never block a reduction."""
    try:
        if len(books) == 2:
            return abs(book_time(books[0])-book_time(books[1]))*1000
    except (AttributeError, KeyError, TypeError, ValueError, ArithmeticError):
        pass
    return None


class OpeningLimits:
    def restricted(self, values):
        result = copy(self)
        for name in ('book_skew_ms','book_age_seconds','funding_diff_bps_h','funding_rate_8h',
                     'baseline_bps','baseline_mad_bps','normal_deviation_bps','reference_age_seconds'):
            setattr(result, name, min(getattr(self, name), dec(values['max_'+name])))
        result.outlier_share = max(self.outlier_share, dec(values['min_outlier_share']))
        result.min_venues = max(self.min_venues, dec(values['min_venues']))
        return result

    def __init__(self, config=None):
        config = config or {}
        ceilings = dict(book_skew_ms=MAX_BOOK_SKEW_MS, book_age_seconds=MAX_BOOK_AGE_SECONDS,
                        funding_diff_bps_h=MAX_FUNDING_DIFF_BPS_H, funding_rate_8h=MAX_FUNDING_RATE_8H,
                        baseline_bps=MAX_BASELINE_BPS, baseline_mad_bps=MAX_BASELINE_MAD_BPS,
                        normal_deviation_bps=MAX_NORMAL_DEVIATION_BPS, reference_age_seconds=dec(FRESH_SECONDS))
        for name, ceiling in ceilings.items():
            value = dec(config.get('CROSSEX_MAX_'+name.upper(), ceiling))
            if not 0 <= value <= ceiling:
                raise ValueError('opening_limit_config_invalid')
            setattr(self, name, value)
        self.outlier_share = dec(config.get('CROSSEX_MIN_OUTLIER_SHARE', MIN_OUTLIER_SHARE))
        self.min_venues = dec(config.get('CROSSEX_MIN_VENUES', MIN_VENUES))
        if (not MIN_OUTLIER_SHARE <= self.outlier_share <= 1
                or not MIN_VENUES <= self.min_venues <= len(BATCH_URLS)
                or self.min_venues != self.min_venues.to_integral_value()):
            raise ValueError('opening_limit_config_invalid')

    def books(self, books, now, *, send=False):
        times = []
        try:
            if len(books) != 2:
                raise ValueError('missing_book')
            now = dec(now)
            for book in books:
                if isinstance(book, Book):
                    recv, ex = book.received_at, book.exchange_at
                else:
                    row = book_dict(book)
                    recv, ex = row['received_at'], row.get('exchange_at')
                recv_d = dec(recv)
                bt_d = recv_d if ex is None else dec(ex)
                # A recent server clock cannot make an old local receipt fresh.
                if (not 0 <= now-recv_d <= self.book_age_seconds
                        or not 0 <= now-bt_d <= self.book_age_seconds):
                    raise ValueError('invalid_book_time')
                times.append(bt_d)
        except (AttributeError, KeyError, TypeError, ValueError, ArithmeticError):
            raise AdmissionError('book_stale', send=send) from None
        skew = abs(times[0] - times[1]) * 1000
        if skew > self.book_skew_ms:
            raise AdmissionError('book_skew', send=send)
        return skew

    def funding(self, rows, *, mode=None, now=None, stress_seconds=None, grant=None, return_decision=False):
        from .optw3_policy import funding_decision

        decision = funding_decision(rows, self, mode=mode, now=now, stress_seconds=stress_seconds,
                                    grant=grant, hard_max_diff_bps_h=MAX_FUNDING_DIFF_BPS_H)
        if not decision.allowed:
            raise AdmissionError('funding_diff', subreason=decision.subreason)
        return decision if return_decision else None

    def flat(self, state):
        try:
            if (abs(dec(state['baseline_bps'])) > self.baseline_bps
                    or not 0 <= dec(state['mad_bps']) <= self.baseline_mad_bps):
                raise ValueError('not_flat')
        except (KeyError, TypeError, ValueError, ArithmeticError):
            raise AdmissionError('baseline_not_flat') from None

    def outlier(self, venues, books, snapshot, excess_bps, now, *, quotes=None, fx_band=None, expected_keys=None):
        dex_or_usdc = (
            any(v not in BATCH_URLS for v in venues)
            or (quotes is not None and any(q != 'USDT' for q in quotes))
        )
        try:
            if not 0 <= dec(now)-dec(snapshot['at']) <= self.reference_age_seconds:
                raise ValueError('old_reference')
            mids = {}
            for ex, value in snapshot['mids'].items():
                try:
                    value = dec(value)
                    if ex in BATCH_URLS and value > 0:
                        mids[ex] = value
                except (TypeError, ValueError, ArithmeticError):
                    continue
            if len(venues) != 2 or len(set(venues)) != 2:
                raise ValueError('missing_reference')
            if dex_or_usdc:
                cex_legs = [v for v in venues if v in BATCH_URLS]
                # 严守法定 CEX 共识下限：绝不以未参与中位数计算的 DEX 腿冲抵 CEX 数量，杜绝 2 所 CEX 分歧绕过。
                if (not all(v in mids for v in cex_legs)
                        or len(mids) < self.min_venues
                        or not (set(mids) - set(venues))):
                    raise ValueError('missing_reference')
                if quotes is not None:
                    leg_quotes = tuple(quotes)
                else:
                    if any(v not in BATCH_URLS and v not in ('hyperliquid', 'lighter') for v in venues):
                        raise ValueError('unsupported_venue')
                    leg_quotes = tuple('USDC' if v in ('hyperliquid', 'lighter') else 'USDT' for v in venues)
                if len(leg_quotes) != 2:
                    raise ValueError('missing_reference')
                fx_mids = []
                for q in leg_quotes:
                    try:
                        low, high = quote_usdt_bounds(q, fx_band, now=now)
                    except (AttributeError, KeyError, TypeError, ValueError, ArithmeticError):
                        raise AdmissionError('fx_unavailable') from None
                    fx_mids.append((low + high) / 2)
            else:
                if (not all(v in mids for v in venues)
                        or len(mids) < self.min_venues or not set(mids)-set(venues)):
                    raise ValueError('missing_reference')
                fx_mids = [dec(1), dec(1)]
        except AdmissionError:
            raise
        except (AttributeError, KeyError, TypeError, ValueError, ArithmeticError):
            raise AdmissionError('too_few_venues') from None
        try:
            if not isinstance(books, (list, tuple)) or len(books) != 2:
                raise ValueError('invalid_books')
            if expected_keys is not None:
                if not isinstance(expected_keys, (list, tuple)) or len(expected_keys) != 2:
                    raise ValueError('invalid_expected_keys')
            center = median(mids.values())
            current = []
            for idx, (book, fx_mid) in enumerate(zip(books, fx_mids)):
                row = book_dict(book)
                # 若盘口携带显式来源身份（market_key 或 exchange），必须与目标腿精确一致；只读 fill_sim.Book 本身不含该字段。
                if isinstance(row, dict):
                    row_mk = row.get('market_key')
                    if row_mk is not None and expected_keys is not None and row_mk != expected_keys[idx]:
                        raise ValueError('book_identity_mismatch')
                    row_ex = row.get('exchange')
                    if row_ex is not None and row_ex != venues[idx]:
                        raise ValueError('book_identity_mismatch')
                bid, ask = dec(row['bids'][0][0]), dec(row['asks'][0][0])
                if not 0 < bid <= ask:
                    raise ValueError('invalid_mid')
                mid_usdt = (bid + ask) / 2 * fx_mid
                current.append((mid_usdt - center) / center * 10000)
            excess = dec(excess_bps)
            if len(current) != 2 or excess <= 0:
                raise ValueError('invalid_excess')
            # All independent references must agree with the median. A second
            # anomalous reference cannot be hidden by a majority of normal rows.
            peers = [abs(value-center)/center*10000 for ex,value in mids.items() if ex not in venues]
            if any(v > self.normal_deviation_bps for v in peers):
                raise ValueError('multiple_outliers')
            candidates = [n for n in (0,1)
                          if current[n]*(-1 if n == 0 else 1) >= excess*self.outlier_share
                          and abs(current[n]) > self.normal_deviation_bps
                          and abs(current[1-n]) <= self.normal_deviation_bps]
            if len(candidates) != 1:
                raise ValueError('not_directional_single_outlier')
            return dict(outlier_exchange=venues[candidates[0]], reference_median=str(center),
                        reference_at=snapshot['at'], reference_venues=sorted(mids),
                        deviations_bps=list(map(str,current)))
        except (AttributeError, IndexError, KeyError, TypeError, ValueError, ArithmeticError):
            raise AdmissionError('not_single_venue_outlier') from None
