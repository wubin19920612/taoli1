"""OptW.3 的准入纯策略。仅消费调用方传入的快照，不发起行情或交易请求。"""
import os
from dataclasses import dataclass
from decimal import Decimal
from statistics import median

from tools.fill_sim.core import dec, walk
from ._parse import risk_decimal_context
from .admission import book_dict
from .baseline import BATCH_URLS
from .universe import COMMODITY_BASES, PRE_IPO_BASES, alias


OPTW3_ENV_KEYS = {
    'ws_peer_refresh': 'CROSSEX_OPTW3_WS_PEER_REFRESH',
    'peer_consensus': 'CROSSEX_OPTW3_PEER_CONSENSUS',
    'missing_leg_ref': 'CROSSEX_OPTW3_MISSING_LEG_REF',
    'favorable_funding': 'CROSSEX_OPTW3_FAVORABLE_FUNDING',
}
VALID_MODES = frozenset(('off', 'shadow', 'live'))
RESCUE_RULES = frozenset(('peer_consensus_5v', 'missing_leg_3v', 'favorable_funding'))
FAVORABLE_MIN_DIFF_BPS_H = dec('6')
FAVORABLE_MAX_DIFF_BPS_H = dec('8')
FAVORABLE_MAX_LEG_BPS_H = dec('5')
FAVORABLE_MAX_ABS_24H = dec('0.004')
FAVORABLE_MIN_STRESS_SECONDS = 600
FAVORABLE_HOLD_SECONDS = 7200
PEER_MAX_DEV_BPS = dec('20')
PEER_MAX_NOISE_RATIO = dec('0.40')
PEER_MIN_LEAD_BPS = dec('15')
RESCUE_MAX_ANOMALY_BPS = dec('80')
ANCHOR_MAX_DRIFT_BPS = dec('3')
RATIO_GUARD_LOW = dec('0.5')
RATIO_GUARD_HIGH = dec('2.0')
_INVALID = (AttributeError, IndexError, KeyError, TypeError, ValueError, ArithmeticError)


def optw3_mode(name, environ=None) -> str:
    if not isinstance(name, str) or name not in OPTW3_ENV_KEYS:
        return 'off'
    value = (os.environ if environ is None else environ).get(OPTW3_ENV_KEYS[name])
    mode = value.strip().lower() if isinstance(value, str) else 'off'
    return mode if mode in VALID_MODES else 'off'


def optw3_modes(environ=None) -> dict[str, str]:
    return {name: optw3_mode(name, environ) for name in OPTW3_ENV_KEYS}


def optw3_funding_fingerprint(environ=None) -> tuple[str, ...]:
    return 'favorable_funding', optw3_mode('favorable_funding', environ)


def optw3_policy_fingerprint(environ=None) -> tuple[tuple[str, str], ...]:
    return tuple(optw3_modes(environ).items())


@dataclass(frozen=True)
class FundingDecision:
    allowed: bool
    used_favorable: bool
    subreason: str | None
    grant: dict | None
    shadow_eligible: bool
    favorable_bps_h: Decimal | None


def _positive(value):
    number = dec(value)
    if number <= 0:
        raise ValueError('nonpositive')
    return number


def _reject(reason, favorable=None):
    return FundingDecision(False, False, reason, None, False, favorable)


def _grant_cap(grant, rows, favorable, cap_limit):
    # 已成交后的对冲可沿用原授权，但不能扩大授权或忽略已知的黑名单数据。
    if not isinstance(grant, dict) or grant.get('direction') != 'favorable':
        return None
    try:
        cap = dec(grant['cap_bps_h'])
        if favorable <= cap <= cap_limit and all(
                'max_abs_24h' not in row or 0 <= dec(row['max_abs_24h']) <= dec('0.005')
                for row in rows):
            return cap
    except _INVALID:
        pass
    return None


def funding_decision(rows, opening_limits, *, mode: str | None = None, now=None,
                     stress_seconds: int | None = None, grant: dict | None = None,
                     hard_max_diff_bps_h: Decimal = dec('10')) -> FundingDecision:
    with risk_decimal_context():
        try:
            if (not isinstance(rows, (list, tuple)) or len(rows) != 2
                    or not all(isinstance(row, dict) for row in rows)):
                return _reject('invalid_funding_rows')
            # dec 拒绝布尔值、空值和非有限数。周期单位为秒，两腿统一折算为每小时费率。
            hourly = [dec(row['rate']) * 3600 / _positive(row['interval']) for row in rows]
            absolute_cap = dec(opening_limits.funding_rate_8h)
            if any(abs(h) * 8 > absolute_cap for h in hourly):
                return _reject('abs_rate_gt_cap')
            # 向上舍入时交换减数可能改变临界值，常规比较保持原有运算顺序。
            diff_bps_h = abs(hourly[0] - hourly[1]) * 10000
            favorable = (hourly[1] - hourly[0]) * 10000
            diff_cap = dec(opening_limits.funding_diff_bps_h)
            if diff_cap < 0:
                return _reject('invalid_funding_rows')
            # 保留原准入路径，只有超限的顺风差值才需要额外元数据。
            if diff_bps_h <= diff_cap:
                return FundingDecision(True, False, None, None, False, favorable)
            if favorable <= 0:
                return _reject('adverse_diff_gt_cap', favorable)
            cap_limit = min(FAVORABLE_MAX_DIFF_BPS_H, dec(hard_max_diff_bps_h))
        except _INVALID:
            return _reject('invalid_funding_rows')

        cap = _grant_cap(grant, rows, favorable, cap_limit)
        if cap is not None:
            return FundingDecision(True, True, 'favorable_grant_ok',
                                   dict(direction='favorable', cap_bps_h=str(cap)), False, favorable)
        if mode is None:
            mode = optw3_mode('favorable_funding')
        if favorable > cap_limit:
            return _reject('favorable_gt_8', favorable)
        # F 级窄窗严格限定于 (6, 8] 且不得突破运维主动收紧的 <6 配置上限。
        if diff_cap < FAVORABLE_MIN_DIFF_BPS_H or favorable <= FAVORABLE_MIN_DIFF_BPS_H:
            return _reject('favorable_below_window', favorable)
        if not isinstance(mode, str) or mode not in ('shadow', 'live'):
            return _reject('favorable_6_to_8_off', favorable)
        if any(abs(h) * 10000 > FAVORABLE_MAX_LEG_BPS_H for h in hourly):
            return _reject('favorable_leg_rate_gt_5', favorable)
        try:
            if any(row.get('history_ok') is not True
                   or not 0 <= dec(row['max_abs_24h']) <= FAVORABLE_MAX_ABS_24H for row in rows):
                return _reject('favorable_meta_fail', favorable)
            settlements = [dec(row['next']) for row in rows]
        except _INVALID:
            return _reject('favorable_meta_fail', favorable)
        try:
            stress = stress_seconds if type(stress_seconds) is int else 0
            horizon = dec(now) + dec(FAVORABLE_HOLD_SECONDS) + dec(max(FAVORABLE_MIN_STRESS_SECONDS, stress))
        except _INVALID:
            return _reject('favorable_now_missing', favorable)
        if any(at <= horizon for at in settlements):
            return _reject('favorable_6_to_8_near_settlement', favorable)
        live = mode == 'live'
        issued = dict(direction='favorable', cap_bps_h=str(cap_limit)) if live else None
        return FundingDecision(live, live, 'favorable_6_to_8_ok', issued, True, favorable)


def favorable_settlement_horizon_ok(rows, now, stress_seconds: int | None = None) -> bool:
    """复核最终时钟下双腿均不落入 2h 持仓 + >=600s 压力结算窗。"""
    try:
        with risk_decimal_context():
            if not isinstance(rows, (list, tuple)) or len(rows) != 2 or not all(isinstance(r, dict) for r in rows):
                return False
            stress = stress_seconds if type(stress_seconds) is int else 0
            horizon = dec(now) + dec(FAVORABLE_HOLD_SECONDS) + dec(max(FAVORABLE_MIN_STRESS_SECONDS, stress))
            return all(dec(row['next']) > horizon for row in rows)
    except _INVALID:
        return False


def is_optw3_cex_usdt_crypto_instruments(instruments, *, verified_crypto: bool = False) -> bool:
    """仅允许纯 USDT 永续 CEX 加密合约进入 OptW.3：默认要求原始 category=='crypto'，
    仅当调用方传入严格布尔 verified_crypto=True（已由 universe.eligibility 双腿确证为 crypto）时，
    才允许 Binance/Bybit/Gate/Aster 等原始 category=='unconfirmed' 的继承加密合约通过；
    始终严格隔离股票/商品/Pre-IPO/DEX/USDC。"""
    try:
        if not isinstance(instruments, (list, tuple)) or len(instruments) != 2:
            return False
        if instruments[0].market.exchange == instruments[1].market.exchange:
            return False
        allow_inherited = verified_crypto is True
        for inst in instruments:
            cat = getattr(inst, 'category', None)
            if (inst.market.exchange not in BATCH_URLS
                    or inst.spec.quote != 'USDT'
                    or getattr(inst, 'trading_blocked', False)):
                return False
            if allow_inherited:
                if cat not in ('crypto', 'unconfirmed'):
                    return False
            elif cat != 'crypto':
                return False
            if (alias(inst.spec.base)[0] in PRE_IPO_BASES | COMMODITY_BASES
                    or alias(inst.base)[0] in PRE_IPO_BASES | COMMODITY_BASES):
                return False
        return True
    except Exception:
        return False


def valid_favorable_grant(grant, *, hard_max_diff_bps_h: Decimal = dec('10')) -> bool:
    """校验顺风资费授权凭证合法且不超过窄窗封顶。"""
    if not isinstance(grant, dict) or grant.get('direction') != 'favorable':
        return False
    try:
        with risk_decimal_context():
            cap = dec(grant['cap_bps_h'])
            cap_limit = min(FAVORABLE_MAX_DIFF_BPS_H, dec(hard_max_diff_bps_h))
            return dec(0) < cap <= cap_limit
    except _INVALID:
        return False


def check_favorable_reverse_liquidity(books, quantity) -> bool:
    try:
        with risk_decimal_context():
            target = _positive(quantity)
            if len(books) != 2:
                return False
            for book, side in zip(books, ('bids', 'asks')):
                levels = book_dict(book)[side]
                result = walk(levels, quantity=target)
                if dec(result['qty']) != target or dec(result['vwap']) <= 0:
                    return False
                # 均价为正也不能掩盖参与成交的坏档位。
                if any(dec(p) <= 0 or dec(q) <= 0 for p, q in levels[:result['levels']]):
                    return False
            return True
    except Exception:
        return False


def _deviation(value, anchor):
    return (value - anchor) / anchor * 10000


def _distance(value, anchor):
    return abs(value - anchor) / anchor * 10000


def _snapshot(mids, *, cex_only=False):
    if any(not isinstance(ex, str) or not ex for ex in mids):
        raise ValueError('invalid_venue')
    if cex_only:
        return {ex: _positive(mid) for ex, mid in mids.items() if ex in BATCH_URLS}
    return {ex: _positive(mid) for ex, mid in mids.items()}


def try_ws_peer_refresh_snapshot(
    venues, mids, peer_ws_mids, normal_deviation_bps,
) -> tuple[dict[str, Decimal], tuple[str, ...]]:
    with risk_decimal_context():
        try:
            updated = _snapshot(mids)
            threshold = dec(normal_deviation_bps)
            if not updated or threshold < 0 or not isinstance(venues, (list, tuple)) or len(venues) != 2:
                return updated, ()
            anchor = median(updated.values())
        except _INVALID:
            return {}, ()
        refreshed = []
        # 所有旁观所均以原始快照的中位数判定，结果不依赖遍历顺序。
        for ex, original in updated.items():
            try:
                if ex in venues or _distance(original, anchor) <= threshold or ex not in peer_ws_mids:
                    continue
                current = _positive(peer_ws_mids[ex])
                if RATIO_GUARD_LOW <= current / original <= RATIO_GUARD_HIGH:
                    updated[ex] = current
                    refreshed.append(ex)
            except _INVALID:
                continue
        return updated, tuple(sorted(refreshed))


def _cex_pair(venues):
    return (isinstance(venues, (list, tuple)) and len(venues) == 2 and venues[0] != venues[1]
            and all(v in BATCH_URLS for v in venues))


def _book_mids(venues, books, factors):
    if (not isinstance(books, (list, tuple)) or len(books) != 2
            or not isinstance(factors, (list, tuple)) or len(factors) != 2):
        raise ValueError('invalid_pair')
    values = []
    for venue, book, factor in zip(venues, books, factors):
        row = book_dict(book)
        if row.get('exchange', venue) != venue or row.get('quote', 'USDT') != 'USDT':
            raise ValueError('invalid_book_identity')
        bid, ask = dec(row['bids'][0][0]), dec(row['asks'][0][0])
        if not 0 < bid <= ask:
            raise ValueError('invalid_book')
        values.append((bid + ask) / 2 / _positive(factor))
    return values


def _thresholds(limits, excess_bps):
    threshold, share = dec(limits.normal_deviation_bps), dec(limits.outlier_share)
    if threshold < 0 or not 0 < share <= 1:
        raise ValueError('invalid_limits')
    return threshold, _positive(excess_bps) * share


def _leg_failure(dev, idx, threshold, required):
    if abs(dev[1 - idx]) > threshold:
        if abs(dev[idx]) > threshold:
            return 'both_legs_gt_10bps'
        return 'not_directional_single_outlier'
    if abs(dev[idx]) <= threshold:
        return 'not_directional_single_outlier'
    if dev[idx] * (-1 if idx == 0 else 1) < required:
        return 'share_lt_0_7'
    return None


def _evidence(venue, anchor, ref_at, mids, dev, rule, reason, **extra):
    dec(ref_at)
    return dict(outlier_exchange=venue, reference_median=str(anchor), reference_at=ref_at,
                reference_venues=sorted(mids), deviations_bps=list(map(str, dev)),
                optw3_rule=rule, optw3_subreason=reason, **extra)


def _stable_peer(history_fn, peer, normal, peer_positive, noise):
    if history_fn is None:
        return False
    try:
        history = history_fn(peer, normal)
        if not isinstance(history, dict) or history.get('active') is not True:
            return False
        count = history.get('sample_count')
        offset = dec(history['b10m_bps'])
        return (type(count) is int and count >= 16 and offset != 0 and (offset > 0) == peer_positive
                and abs(offset) >= dec('0.5') * noise)
    except Exception:
        return False


def evaluate_peer_consensus_5v(venues, books, mids, excess_bps, limits, *, ref_at,
                               peer_history_fn=None, leg_ref_factors=(dec(1), dec(1))) -> tuple[dict | None, str]:
    try:
        with risk_decimal_context():
            if not _cex_pair(venues):
                return None, 'unsupported_venues'
            mids = _snapshot(mids, cex_only=True)
            peers = [ex for ex in mids if ex not in venues]
            if len(mids) < 5 or len(peers) < 3 or not all(v in mids for v in venues):
                return None, 'too_few_venues_other'
            prices = _book_mids(venues, books, leg_ref_factors)
            anchor = median(mids.values())
            threshold, required = _thresholds(limits, excess_bps)
            outliers = [ex for ex in peers if _distance(mids[ex], anchor) > threshold]
            if not outliers:
                return None, 'no_peer_outlier'
            if len(outliers) > 1:
                return None, 'peer_multi_outlier'
            peer = outliers[0]
            peer_positive = mids[peer] > anchor
            noise = _distance(mids[peer], anchor)
            dev = [_deviation(p, anchor) for p in prices]
            idx = 0 if abs(dev[0]) > threshold else 1
            failure = _leg_failure(dev, idx, threshold, required)
            if failure:
                return None, failure

            # 固定原锚识别出的异常腿，换锚后不允许另一腿接替。
            normal = venues[1 - idx]
            core = [mids[normal]] + [mids[ex] for ex in peers if ex != peer]
            core_anchor = median(core)
            peer_anchor = median(mids[ex] for ex in peers)
            if (max(core) - min(core)) / core_anchor * 10000 > threshold:
                return None, 'peer_core_range_gt_10'
            if (_distance(core_anchor, anchor) > ANCHOR_MAX_DRIFT_BPS
                    or _distance(peer_anchor, anchor) > ANCHOR_MAX_DRIFT_BPS):
                return None, 'peer_anchor_drift_gt_3'
            for other in (core_anchor, peer_anchor):
                if _leg_failure([_deviation(p, other) for p in prices], idx, threshold, required):
                    return None, 'peer_tri_anchor_mismatch'

            anomaly = abs(dev[idx])
            if anomaly > RESCUE_MAX_ANOMALY_BPS:
                return None, 'peer_anom_gt_80'
            if noise > min(PEER_MAX_DEV_BPS, PEER_MAX_NOISE_RATIO * anomaly):
                return None, 'peer_noise_ratio_fail'
            if anomaly - noise < PEER_MIN_LEAD_BPS:
                return None, 'peer_margin_lt_15'
            if peer_positive != (dev[idx] > 0):
                reason = 'peer_single_outlier_opp_dir'
            elif _stable_peer(peer_history_fn, peer, normal, peer_positive, noise):
                reason = 'peer_single_outlier_same_dir_hist_ok'
            else:
                return None, 'peer_same_dir_fresh_shock'
            return _evidence(venues[idx], anchor, ref_at, mids, dev, 'peer_consensus_5v', reason,
                             outlier_peer=peer, outlier_peer_dev_bps=str(noise)), reason
    except _INVALID:
        return None, 'invalid_reference'


def evaluate_missing_leg_3v(venues, books, mids, excess_bps, limits, *, ref_at,
                            missing_leg_proof=None) -> tuple[dict | None, str]:
    try:
        with risk_decimal_context():
            if not _cex_pair(venues):
                return None, 'unsupported_venues'
            mids = _snapshot(mids, cex_only=True)
            missing = [i for i, v in enumerate(venues) if v not in mids]
            if len(missing) != 1:
                return None, 'not_single_missing_leg'
            idx = missing[0]
            venue = venues[idx]
            peers = [ex for ex in mids if ex not in venues]
            if len(mids) < max(3, int(dec(limits.min_venues))) or len(peers) < 2:
                return None, 'too_few_venues_other'
            proof = missing_leg_proof
            if not isinstance(proof, dict) or proof.get('silent_confirmed') is not True:
                return None, 'missing_leg_unproven'
            try:
                factors = [_positive(proof.get('norm_ref_factor', 1))] * 2
                factors[idx] = _positive(proof['ref_factor'])
            except _INVALID:
                return None, 'missing_leg_unproven'
            prices = _book_mids(venues, books, factors)
            values = list(mids.values())
            anchor = median(values)
            threshold, required = _thresholds(limits, excess_bps)
            if not RATIO_GUARD_LOW <= prices[idx] / anchor <= RATIO_GUARD_HIGH:
                return None, 'missing_leg_ratio_guard'
            if (max(values) - min(values)) / anchor * 10000 > threshold:
                return None, 'missing_leg_core_range_gt_10'
            if any(_distance(v, anchor) > threshold for v in values):
                return None, 'missing_leg_peer_outlier'

            # 补入盘口仅用于交叉验证，最终证据仍以独立参考群为准。
            augmented = median(values + [prices[idx]])
            if _distance(augmented, anchor) > ANCHOR_MAX_DRIFT_BPS:
                return None, 'missing_leg_anchor_drift_gt_3'
            original = [_deviation(p, anchor) for p in prices]
            for dev in (original, [_deviation(p, augmented) for p in prices]):
                if _leg_failure(dev, idx, threshold, required):
                    return None, 'missing_leg_not_sole_outlier'
                if abs(dev[idx]) > RESCUE_MAX_ANOMALY_BPS:
                    return None, 'missing_leg_anom_gt_80'
            reason = 'too_few_venues_single_missing_ok'
            return _evidence(venue, anchor, ref_at, mids, original, 'missing_leg_3v', reason,
                             missing_leg_exchange=venue), reason
    except _INVALID:
        return None, 'invalid_reference'


def classify_outlier_failure(venues, books, mids, excess_bps, limits, *, reason) -> str:
    fallback = 'not_directional_single_outlier'
    try:
        with risk_decimal_context():
            if reason == 'too_few_venues':
                fallback = 'too_few_venues_other'
                if _cex_pair(venues) and isinstance(mids, dict) and sum(v not in mids for v in venues) == 1:
                    return 'too_few_venues_single_missing'
                return fallback
            mids = _snapshot(mids)
            anchor = median(mids.values())
            threshold, required = _thresholds(limits, excess_bps)
            count = sum(_distance(mid, anchor) > threshold for ex, mid in mids.items() if ex not in venues)
            if count:
                return 'peer_single_outlier' if count == 1 else 'peer_multi_outlier'
            dev = [_deviation(p, anchor) for p in _book_mids(venues, books, (1, 1))]
            idx = 0 if abs(dev[0]) > threshold else 1
            return _leg_failure(dev, idx, threshold, required) or fallback
    except Exception:
        return fallback


def evidence_uses_optw3_rescue(evidence) -> bool:
    rule = evidence.get('optw3_rule') if isinstance(evidence, dict) else None
    return isinstance(rule, str) and rule in RESCUE_RULES


def optw3_stacking_violation(*rules) -> bool:
    return len({rule for rule in rules if isinstance(rule, str) and rule in RESCUE_RULES}) > 1
