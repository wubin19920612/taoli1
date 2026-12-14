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
RESCUE_RULES = frozenset(('peer_consensus_5v', 'missing_leg_3v', 'favorable_funding', 'ws_sync_3v'))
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


def evaluate_ws_synchronized_outlier(
    venues, books, mids, live_peer_mids, excess_bps, limits, *, now, ref_at,
    assembled_at=None, sync_skew_ms=None, min_live_peers=2,
    leg_ts=None, peer_ts=None, max_peer_skew_ms=None, peer_sources=None,
    require_full_coverage=False, expected_venues=None, require_ws_only=False,
) -> tuple[dict | None, str, dict[str, Decimal] | None]:
    """用全同步实时 WS 盘口重建参考快照，消除 15-45s 静态 baseline_quotes 时钟错配。

    返回 (evidence_or_None, subreason, valid_sync_mids_or_None)：
    - 仅当同步快照本身通过法定实时所数、旧异常旁观全覆盖、组内偏斜与比例守卫时才返回 valid_sync_mids；
      若该有效同步快照仍被严格单所异常门禁拒绝，调用方可据此锁定不再回退旧混拼快照。
    - 当 require_full_coverage=True（严格 3 所全覆盖模式）：
      1) 必须提供由同轮完整目录与采集覆盖证明的 expected_venues（长度==3、全属 BATCH_URLS 且包含双腿），
         且 set(orig_mids) == expected_venues 与 set(sync_mids) == expected_venues（零缺失旁观所）；
      2) 强制禁止静默窗口扩展（max_peer_skew_ms is None）；
      3) 强制提供完整 peer_sources、leg_ts 与 peer_ts，且逐个校验每个旁观所年龄 0 <= now - ts <= book_age_seconds；
      4) 若 require_ws_only=True，唯一旁观所来源必须为 'ws'（否则返回 'ws_sync_3v_rest_only'）。
    """
    try:
        with risk_decimal_context():
            if not _cex_pair(venues) or not isinstance(live_peer_mids, dict):
                return None, 'ws_sync_invalid', None
            if type(min_live_peers) is not int or min_live_peers < 1:
                return None, 'ws_sync_invalid', None
            if type(require_full_coverage) is not bool or type(require_ws_only) is not bool:
                return None, 'ws_sync_invalid', None
            if require_full_coverage and max_peer_skew_ms is not None:
                return None, 'ws_sync_invalid', None
            max_skew_f = float(limits.book_skew_ms)
            if not (max_skew_f == max_skew_f and max_skew_f >= 0.0 and max_skew_f != float('inf')):
                return None, 'ws_sync_invalid', None
            peer_skew_cap_f = max(max_skew_f, 5000.0)
            if max_peer_skew_ms is None:
                eff_max_skew_f = max_skew_f
            else:
                if isinstance(max_peer_skew_ms, bool):
                    return None, 'ws_sync_invalid', None
                cand_skew_f = float(max_peer_skew_ms)
                if not (cand_skew_f == cand_skew_f and max_skew_f <= cand_skew_f <= peer_skew_cap_f):
                    return None, 'ws_sync_invalid', None
                # 仅当同时提供明细 leg_ts 与 peer_ts 并独立校验交易双腿偏斜后才允许启用旁观组偏斜上限。
                eff_max_skew_f = cand_skew_f if (leg_ts is not None and peer_ts is not None) else max_skew_f
            orig_mids = _snapshot(mids, cex_only=True)
            if not all(v in orig_mids for v in venues):
                return None, 'ws_sync_missing_leg', None
            exp_set = None
            if require_full_coverage:
                if not isinstance(expected_venues, (set, frozenset, list, tuple)):
                    return None, 'ws_sync_3v_unproven_coverage', None
                exp_set = frozenset(expected_venues)
                if (len(exp_set) != 3 or not all(isinstance(ex, str) and ex in BATCH_URLS for ex in exp_set)
                        or not all(v in exp_set for v in venues)
                        or set(orig_mids) != exp_set):
                    return None, 'ws_sync_3v_unproven_coverage', None
            threshold, required = _thresholds(limits, excess_bps)
            old_anchor = median(orig_mids.values())
            old_outlier_peers = {
                ex for ex, v in orig_mids.items()
                if ex not in venues and _distance(v, old_anchor) > threshold
            }
            valid_peers = {}
            for ex, raw_val in live_peer_mids.items():
                if ex in venues or ex not in orig_mids or ex not in BATCH_URLS:
                    continue
                try:
                    cur = _positive(raw_val)
                except _INVALID:
                    continue
                if RATIO_GUARD_LOW <= cur / orig_mids[ex] <= RATIO_GUARD_HIGH:
                    valid_peers[ex] = cur
            # 严禁通过丢弃未订阅的旧异常旁观所来掩盖真实多所异常。
            if not old_outlier_peers.issubset(valid_peers):
                return None, 'ws_sync_unrefreshed_outlier_peer', None
            prices = _book_mids(venues, books, (dec(1), dec(1)))
            for ex, px in zip(venues, prices):
                if not (RATIO_GUARD_LOW <= px / orig_mids[ex] <= RATIO_GUARD_HIGH):
                    return None, 'ws_sync_leg_ratio_guard', None
            sync_mids = {venues[0]: prices[0], venues[1]: prices[1], **valid_peers}
            if require_full_coverage:
                if len(valid_peers) != 1 or set(sync_mids) != exp_set:
                    return None, 'ws_sync_3v_partial_coverage', None
            min_total = max(min_live_peers + 2, int(dec(limits.min_venues)))
            if len(valid_peers) < min_live_peers or len(sync_mids) < min_total:
                return None, 'ws_sync_too_few_live_peers', None
            checked_sources = None
            if require_full_coverage and peer_sources is None:
                return None, 'ws_sync_invalid', None
            if peer_sources is not None:
                if not isinstance(peer_sources, dict):
                    return None, 'ws_sync_invalid', None
                checked_sources = {}
                for ex in sorted(valid_peers):
                    src = peer_sources.get(ex)
                    if src not in ('ws', 'rest'):
                        return None, 'ws_sync_invalid', None
                    checked_sources[ex] = src
                if require_full_coverage and require_ws_only:
                    if not all(src == 'ws' for src in checked_sources.values()):
                        return None, 'ws_sync_3v_rest_only', None
                elif not require_full_coverage:
                    if not any(src == 'ws' for src in checked_sources.values()):
                        return None, 'ws_sync_no_ws_peer', None
            # 基于实际进入 sync_mids 的交易所精确重算整组时间范围与偏斜门禁，避免被比例守卫剔除的所污染 ref_at/skew。
            eff_ref_at = ref_at
            eff_skew_ms = sync_skew_ms
            if require_full_coverage and (leg_ts is None or peer_ts is None):
                return None, 'ws_sync_invalid_ts', None
            if leg_ts is not None or peer_ts is not None:
                if (not isinstance(leg_ts, (list, tuple)) or len(leg_ts) != 2
                        or not isinstance(peer_ts, dict)
                        or not all(ex in peer_ts for ex in valid_peers)):
                    return None, 'ws_sync_invalid_ts', None
                l0, l1 = float(leg_ts[0]), float(leg_ts[1])
                peer_ts_vals = [float(peer_ts[ex]) for ex in valid_peers]
                all_ts = [l0, l1] + peer_ts_vals
                if not all(t == t and t != float('inf') and t != float('-inf') for t in all_ts):
                    return None, 'ws_sync_invalid_ts', None
                # 交易双腿偏斜与鲜度永远严格受 limits.book_skew_ms / book_age_seconds 约束，绝不被旁观参数放宽。
                now_f = float(now)
                max_leg_age_f = float(limits.book_age_seconds)
                if not (now_f == now_f and now_f != float('inf') and now_f != float('-inf')
                        and max_leg_age_f == max_leg_age_f and max_leg_age_f > 0.0
                        and max_leg_age_f != float('inf')):
                    return None, 'ws_sync_invalid_ts', None
                if not (0.0 <= now_f - l0 <= max_leg_age_f and 0.0 <= now_f - l1 <= max_leg_age_f):
                    return None, 'ws_sync_invalid_ts', None
                if require_full_coverage and not all(0.0 <= now_f - pt <= max_leg_age_f for pt in peer_ts_vals):
                    return None, 'ws_sync_invalid_ts', None
                if abs(l0 - l1) * 1000.0 > max_skew_f + 1e-9:
                    return None, 'ws_sync_skew_exceeded', None
                eff_ref_at = min(all_ts)
                eff_skew_ms = (max(all_ts) - min(all_ts)) * 1000.0
            if eff_skew_ms is not None:
                eff_skew_f = float(eff_skew_ms)
                if (eff_skew_f != eff_skew_f or eff_skew_f == float('inf')
                        or eff_skew_f < 0.0 or eff_skew_f > eff_max_skew_f + 1e-9):
                    return None, 'ws_sync_skew_exceeded', None
            elif leg_ts is None and peer_ts is None:
                # 纯策略直调方未传时间戳映射时，仍校验 ref_at 有限；显式传 NaN/Inf/None 均拦截。
                ref_f = float(eff_ref_at)
                if ref_f != ref_f or ref_f == float('inf') or ref_f == float('-inf'):
                    return None, 'ws_sync_invalid_ts', None
            # 第一层：独立旁观所先相互达成 <=10bps 共识（拦截 99.93/100.04 等近阈值 2-vs-2 分裂）。
            peer_vals = list(valid_peers.values())
            peer_anchor = median(peer_vals)
            if (max(peer_vals) - min(peer_vals)) / peer_anchor * 10000 > threshold:
                return None, 'ws_sync_peer_range_gt_10', sync_mids
            if any(_distance(v, peer_anchor) > threshold for v in peer_vals):
                return None, 'ws_sync_peer_outlier', sync_mids
            # 第二层：完全复用原版未放宽的 limits.outlier。
            sync_snap = dict(at=eff_ref_at, mids={ex: str(v) for ex, v in sync_mids.items()})
            try:
                ev = limits.outlier(venues, books, sync_snap, excess_bps, now)
            except Exception:
                sub = classify_outlier_failure(
                    venues, books, sync_mids, excess_bps, limits, reason='not_single_venue_outlier',
                )
                return None, f'ws_sync_{sub}', sync_mids
            # 第三层：剔除候选异常腿后的正常组（非异常腿 + 全部实时旁观所）交叉确认唯一异常归因。
            outlier_ex = ev.get('outlier_exchange')
            if outlier_ex not in venues:
                return None, 'ws_sync_invalid', sync_mids
            idx = 0 if outlier_ex == venues[0] else 1
            normal_ex = venues[1 - idx]
            normal_group = [sync_mids[normal_ex]] + peer_vals
            normal_anchor = median(normal_group)
            if (max(normal_group) - min(normal_group)) / normal_anchor * 10000 > threshold:
                return None, 'ws_sync_normal_range_gt_10', sync_mids
            for other_anchor in (peer_anchor, normal_anchor):
                if _leg_failure([_deviation(p, other_anchor) for p in prices], idx, threshold, required):
                    return None, 'ws_sync_tri_anchor_mismatch', sync_mids
            result = dict(
                ev,
                optw3_rule='ws_sync_3v' if require_full_coverage else 'ws_peer_refresh',
                optw3_subreason='ws_sync_snapshot_3v' if require_full_coverage else 'ws_sync_snapshot',
                optw3_refreshed_peers=sorted(valid_peers),
                optw3_sync_venues=sorted(sync_mids),
                optw3_missing_venues=sorted(set(orig_mids) - set(sync_mids)),
            )
            if exp_set is not None:
                result['optw3_expected_venues'] = sorted(exp_set)
            if assembled_at is not None:
                result['optw3_sync_assembled_at'] = assembled_at
            if eff_skew_ms is not None:
                result['optw3_sync_skew_ms'] = round(float(eff_skew_ms), 2)
            if checked_sources:
                result['optw3_sync_peer_sources'] = checked_sources
            return result, 'ws_sync_ok', sync_mids
    except _INVALID:
        return None, 'ws_sync_invalid', None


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
