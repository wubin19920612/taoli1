"""OptW.3 的离线准入边界与原有接口兼容性。"""
from dataclasses import FrozenInstanceError
from decimal import Decimal, localcontext

import pytest

from tools.crossex_exec import optw3_policy as policy
from tools.crossex_exec.admission import AdmissionError, OpeningLimits
from tools.fill_sim.core import Book, dec


NOW = 1700000000
VENUES = ('aster', 'binance')
PEERS = dict(aster=10000, binance=10000, gate=10000, okx=10000, bybit=10017)
CORE = dict(binance=10000, gate=10000, okx=10000)
PROOF = dict(silent_confirmed=True, ref_factor=1)
GRANT = dict(direction='favorable', cap_bps_h='8')
FUNDING_KEY = 'CROSSEX_OPTW3_FAVORABLE_FUNDING'


@pytest.fixture(autouse=True)
def clean_modes(monkeypatch):
    for key in policy.OPTW3_ENV_KEYS.values():
        monkeypatch.delenv(key, raising=False)


@pytest.fixture
def limits():
    return OpeningLimits({'CROSSEX_MAX_FUNDING_DIFF_BPS_H': '6'})


def _rows(buy='-0.0028', sell='0.0028'):
    return [dict(interval=28800, rate=rate, next=NOW + 28800, max_abs_24h='0.004', history_ok=True)
            for rate in (buy, sell)]


def _books(buy=9950, sell=10000):
    return [Book([[buy, 2]], [[buy, 2]], NOW), dict(bids=[[sell, 2]], asks=[[sell, 2]])]


def _peer(mids=PEERS, *, buy=9950, sell=10000, excess=50, limits=None, venues=VENUES, **kwargs):
    return policy.evaluate_peer_consensus_5v(venues, _books(buy, sell), mids, excess, limits or OpeningLimits(),
                                             ref_at=NOW, **kwargs)


def _missing(mids=CORE, *, buy=9950, sell=10000, excess=50, proof=PROOF, limits=None, venues=VENUES):
    return policy.evaluate_missing_leg_3v(venues, _books(buy, sell), mids, excess, limits or OpeningLimits(),
                                          ref_at=NOW, missing_leg_proof=proof)


def test_all_switches_default_off():
    expected = (('ws_peer_refresh', 'off'), ('peer_consensus', 'off'),
                ('missing_leg_ref', 'off'), ('favorable_funding', 'off'))
    assert policy.optw3_modes() == dict(expected)
    assert policy.optw3_policy_fingerprint() == expected
    assert policy.optw3_funding_fingerprint() == expected[-1]


@pytest.mark.parametrize('value,expected', [(' LiVe ', 'live'), ('SHADOW ', 'shadow'), ('on', 'off'),
                                            (None, 'off'), (True, 'off'), ([], 'off')])
def test_mode_parsing(value, expected):
    for name, key in policy.OPTW3_ENV_KEYS.items():
        assert policy.optw3_mode(name, {key: value}) == expected
    assert policy.optw3_mode('unknown', {'unknown': 'live'}) == 'off'


def test_fingerprints_are_scoped_and_follow_environment(monkeypatch):
    before = policy.optw3_policy_fingerprint()
    monkeypatch.setenv('CROSSEX_OPTW3_WS_PEER_REFRESH', 'live')
    assert policy.optw3_policy_fingerprint() != before
    assert policy.optw3_funding_fingerprint() == before[-1]
    monkeypatch.setenv(FUNDING_KEY, 'Shadow')
    assert policy.optw3_funding_fingerprint() == ('favorable_funding', 'shadow')
    assert policy.optw3_policy_fingerprint({}) == before


@pytest.mark.parametrize('mode', ['off', 'shadow', 'live'])
def test_minimal_rows_keep_original_inclusive_ten_bps_cap(monkeypatch, mode):
    monkeypatch.setenv(FUNDING_KEY, mode)
    limits = OpeningLimits()
    rows = ({'rate': '-0.0005', 'interval': 3600}, {'rate': '0.004', 'interval': 28800})
    assert limits.funding(rows) is None
    assert limits.funding(rows, return_decision=True) == policy.FundingDecision(
        True, False, None, None, False, dec(10))
    assert limits.funding(rows[::-1], return_decision=True).favorable_bps_h == -10


def test_regular_path_ignores_favorable_metadata(limits):
    rows = _rows('-0.0024', '0.0024')
    rows[0].update(history_ok=False, max_abs_24h=None, next=False)
    result = limits.funding(rows, mode='live', return_decision=True)
    assert result == policy.FundingDecision(True, False, None, None, False, dec(6))
    with pytest.raises(FrozenInstanceError):
        result.allowed = False


def test_off_preserves_original_subtraction_order_at_precision_limit(limits):
    rows = [dict(rate='0.0006', interval=3600), dict(rate='-1e-60', interval=3600)]
    with localcontext() as ctx:
        ctx.prec = 50
        with pytest.raises(AdmissionError) as exc:
            limits.funding(rows)
        assert exc.value.subreason == 'adverse_diff_gt_cap'
        assert limits.funding(rows[::-1]) is None


@pytest.mark.parametrize('mode', [None, 'off', 'invalid', [], True])
def test_off_and_bad_mode_preserve_error_contract(limits, mode):
    with pytest.raises(AdmissionError, match='^funding_diff$') as exc:
        limits.funding(_rows(), now=NOW, mode=mode)
    assert exc.value.reason == 'funding_diff'
    assert exc.value.subreason == 'favorable_6_to_8_off'
    assert str(AdmissionError('book_stale', send=True)) == 'send_book_stale'
    assert AdmissionError('book_stale').subreason is None


def test_old_single_argument_call_cannot_use_live_rescue(monkeypatch, limits):
    monkeypatch.setenv(FUNDING_KEY, 'live')
    with pytest.raises(AdmissionError) as exc:
        limits.funding(_rows())
    assert exc.value.subreason == 'favorable_now_missing'


@pytest.mark.parametrize('rows', [None, [], [1, 2], [{}, {}], [None, None], {'a': {}, 'b': {}}])
def test_invalid_row_shapes_are_rejected(limits, rows):
    assert policy.funding_decision(rows, limits) == policy.FundingDecision(
        False, False, 'invalid_funding_rows', None, False, None)


@pytest.mark.parametrize('field,value', [('interval', 0), ('interval', -1), ('rate', True),
                                        ('interval', False), ('rate', 'NaN'), ('rate', '-Inf'),
                                        ('interval', 'Infinity'), ('rate', None), ('interval', None)])
def test_invalid_numeric_rows_cannot_use_grant(limits, field, value):
    rows = _rows()
    rows[1][field] = value
    assert policy.funding_decision(rows, limits, grant=GRANT).subreason == 'invalid_funding_rows'


@pytest.mark.parametrize('rate,diff', [('0.0026', '6.5'), ('0.0032', '8')])
def test_shadow_only_marks_eligibility(limits, rate, diff):
    rows = _rows('-' + rate, rate)
    decision = policy.funding_decision(rows, limits, mode='shadow', now=NOW)
    assert decision == policy.FundingDecision(False, False, 'favorable_6_to_8_ok', None, True, dec(diff))
    with pytest.raises(AdmissionError) as exc:
        limits.funding(rows, mode='shadow', now=NOW)
    assert exc.value.subreason == decision.subreason


@pytest.mark.parametrize('rate,diff', [('0.0026', '6.5'), ('0.0032', '8')])
def test_live_grant_includes_hard_ceiling(monkeypatch, limits, rate, diff):
    monkeypatch.setenv(FUNDING_KEY, 'live')
    result = limits.funding(_rows('-' + rate, rate), now=NOW, return_decision=True)
    assert result == policy.FundingDecision(True, True, 'favorable_6_to_8_ok', GRANT, True, dec(diff))


def test_tighter_hard_cap_limits_issuance_and_replay(limits):
    result = policy.funding_decision(_rows(), limits, mode='live', now=NOW, hard_max_diff_bps_h=dec(7))
    assert result.grant == dict(GRANT, cap_bps_h='7')
    denied = policy.funding_decision(_rows(), limits, grant=GRANT, hard_max_diff_bps_h=dec('6.9'))
    assert not denied.allowed and denied.subreason == 'favorable_gt_8'


def test_five_bps_leg_is_inclusive_and_live_requires_all_metadata(limits):
    rows = _rows('-0.004', '0.0016')
    assert policy.funding_decision(rows, limits, mode='live', now=NOW).allowed
    for field in ('history_ok', 'max_abs_24h', 'next'):
        incomplete = [rows[0], rows[1].copy()]
        del incomplete[1][field]
        assert policy.funding_decision(incomplete, limits, mode='live', now=NOW).subreason == 'favorable_meta_fail'


@pytest.mark.parametrize('buy,sell,reason', [
    ('0.0028', '-0.0028', 'adverse_diff_gt_cap'),
    ('-0.00324', '0.00324', 'favorable_gt_8'),
    ('-0.00408', '0.00152', 'favorable_leg_rate_gt_5'),
    ('-0.00501', '0.00059', 'abs_rate_gt_cap'),
])
def test_favorable_rejections(limits, buy, sell, reason):
    result = policy.funding_decision(_rows(buy, sell), limits, mode='live', now=NOW)
    assert not result.allowed and not result.shadow_eligible and result.grant is None
    assert result.subreason == reason


def test_low_precision_caller_cannot_round_away_excess(limits):
    with localcontext() as ctx:
        ctx.prec = 2
        rows = _rows('-0.0032', '0.00320000000001')
        assert policy.funding_decision(rows, limits, mode='live', now=NOW).subreason == 'favorable_gt_8'


@pytest.mark.parametrize('field,value', [('history_ok', False), ('history_ok', 1), ('max_abs_24h', '0.0041'),
                                        ('max_abs_24h', '-0.1'), ('max_abs_24h', None), ('max_abs_24h', True),
                                        ('max_abs_24h', 'nan'), ('next', None), ('next', 'Inf'), ('next', False)])
def test_strict_history_and_settlement_metadata(limits, field, value):
    rows = _rows()
    rows[0][field] = value
    assert policy.funding_decision(rows, limits, mode='live', now=NOW).subreason == 'favorable_meta_fail'


@pytest.mark.parametrize('now', [None, False, 'nan', 'inf', 'bad'])
def test_missing_or_invalid_now(limits, now):
    assert policy.funding_decision(_rows(), limits, mode='live', now=now).subreason == 'favorable_now_missing'


@pytest.mark.parametrize('stress', [None, True, -1, 0, 599, '900', 900.5])
def test_pressure_window_has_inclusive_minimum(limits, stress):
    rows = _rows()
    rows[1]['next'] = NOW + 7800
    result = policy.funding_decision(rows, limits, mode='live', now=NOW, stress_seconds=stress)
    assert result.subreason == 'favorable_6_to_8_near_settlement' and not result.shadow_eligible
    rows[1]['next'] += 1
    assert policy.funding_decision(rows, limits, mode='live', now=NOW, stress_seconds=stress).allowed
    assert not policy.funding_decision(rows, limits, mode='live', now=NOW, stress_seconds=601).allowed


def test_one_hour_settlement_blocks_mixed_pair(limits):
    rows = _rows()
    rows[0].update(interval=3600, rate='-0.00035', next=NOW + 3600)
    result = policy.funding_decision(rows, limits, mode='shadow', now=NOW)
    assert result.favorable_bps_h == 7
    assert not result.shadow_eligible and result.subreason == 'favorable_6_to_8_near_settlement'


def test_grant_survives_rollback_without_live_metadata(limits, monkeypatch):
    monkeypatch.setenv(FUNDING_KEY, 'live')
    grant = limits.funding(_rows(), now=NOW, return_decision=True).grant
    monkeypatch.setenv(FUNDING_KEY, 'off')
    rows = [dict(rate='-0.004', interval=28800), dict(rate='0.0016', interval=28800, max_abs_24h='0.005')]
    result = limits.funding(rows, grant=grant, return_decision=True)
    assert result == policy.FundingDecision(True, True, 'favorable_grant_ok', GRANT, False, dec(7))
    assert result.grant is not grant


@pytest.mark.parametrize('cap', [12, '6.99', 0, -1, 'NaN', 'inf', True, None])
def test_invalid_or_insufficient_grant_is_rejected(limits, cap):
    assert not policy.funding_decision(_rows(), limits, grant=dict(GRANT, cap_bps_h=cap)).allowed


def test_grant_never_overrides_direction_or_absolute_cap(limits):
    assert not policy.funding_decision(_rows(), limits, grant=dict(GRANT, direction='adverse')).allowed
    assert policy.funding_decision(_rows()[::-1], limits, grant=GRANT).subreason == 'adverse_diff_gt_cap'
    rows = _rows('-0.00501', '0.00059')
    assert policy.funding_decision(rows, limits, grant=GRANT).subreason == 'abs_rate_gt_cap'


@pytest.mark.parametrize('maximum', ['0.00501', '-0.001', 'NaN', False, None])
def test_grant_respects_known_history(limits, maximum):
    rows = _rows()
    rows[0]['max_abs_24h'] = maximum
    assert not policy.funding_decision(rows, limits, grant=GRANT).allowed


def test_reverse_walk_uses_only_closing_sides():
    books = [Book([[100, 1], [99, 1]], [], NOW), {'asks': [[100, '0.5'], [101, '1.5']]}]
    assert policy.check_favorable_reverse_liquidity(books, '2')
    assert not policy.check_favorable_reverse_liquidity(books[::-1], '2')


@pytest.mark.parametrize('quantity', [0, -1, True, None, 'nan', 'inf', '2.0000000000000000000000001'])
def test_reverse_walk_requires_exact_positive_quantity(quantity):
    assert not policy.check_favorable_reverse_liquidity(_books(), quantity)


@pytest.mark.parametrize('levels', [[], [[100, 1]], [[0, 3]], [['inf', 2]], [[100, 1], [-1, 1]], [[1, -1], [2, 3]]])
def test_either_reverse_side_can_block(levels):
    assert not policy.check_favorable_reverse_liquidity([{'bids': levels}, _books()[1]], 2)
    assert not policy.check_favorable_reverse_liquidity([_books()[0], {'asks': levels}], 2)


def test_refresh_only_abnormal_peers_using_original_anchor():
    mids = dict(PEERS, aster=9950, okx=10010, gate=9980)
    original = mids.copy()
    updated, refreshed = policy.try_ws_peer_refresh_snapshot(VENUES, mids, dict.fromkeys(mids, '10001'), 10)
    assert mids == original
    assert refreshed == ('bybit', 'gate')
    assert all(isinstance(mid, Decimal) for mid in updated.values())
    assert updated == dict(original, bybit=10001, gate=10001)


@pytest.mark.parametrize('mid', [10017000, '10.017', False, None, 'nan', 'Inf', 0, -1])
def test_refresh_blocks_multiplier_errors_and_bad_data(mid):
    updated, refreshed = policy.try_ws_peer_refresh_snapshot(VENUES, PEERS, {'bybit': mid}, 10)
    assert updated == PEERS and not refreshed


@pytest.mark.parametrize('mid', [5010, 20040])
def test_refresh_ratio_endpoints_are_inclusive(mid):
    updated, refreshed = policy.try_ws_peer_refresh_snapshot(VENUES, dict(PEERS, bybit=10020), {'bybit': mid}, 10)
    assert updated['bybit'] == mid and refreshed == ('bybit',)


@pytest.mark.parametrize('buy,sell,peer,idx', [('9947.5', 10000, 10017, 0), (10000, '10052.5', 9983, 1)])
def test_peer_opposite_direction_passes_with_original_evidence(buy, sell, peer, idx):
    evidence, reason = _peer(dict(PEERS, bybit=peer), buy=buy, sell=sell)
    assert reason == 'peer_single_outlier_opp_dir'
    assert evidence['outlier_exchange'] == VENUES[idx]
    assert evidence['reference_at'] == NOW and evidence['reference_median'] == '10000'
    assert evidence['reference_venues'] == sorted(PEERS)
    assert evidence['optw3_rule'] == 'peer_consensus_5v' and evidence['optw3_subreason'] == reason
    assert evidence['outlier_peer'] == 'bybit' and dec(evidence['outlier_peer_dev_bps']) == 17
    assert abs(dec(evidence['deviations_bps'][idx])) == dec('52.5')
    assert dec(evidence['deviations_bps'][1 - idx]) == 0


def test_peer_converts_both_leg_units_before_direction_check():
    evidence, _ = _peer(buy=9950000, sell=100000, leg_ref_factors=('1000', 10))
    assert list(map(dec, evidence['deviations_bps'])) == [-50, 0]


def test_same_direction_fresh_crash_is_not_consensus():
    history = dict(active=True, sample_count=20, b10m_bps='0')
    assert _peer(dict(PEERS, bybit=9983), peer_history_fn=lambda *_: history) == (
        None, 'peer_same_dir_fresh_shock')


@pytest.mark.parametrize('offset,count', [('-14', 20), ('-8.5', 16)])
def test_stable_same_direction_peer_requires_normal_leg_history(offset, count):
    calls = []

    def history(peer, normal):
        calls.append((peer, normal))
        return dict(active=True, sample_count=count, b10m_bps=offset)

    evidence, reason = _peer(dict(PEERS, bybit=9983), peer_history_fn=history)
    assert calls == [('bybit', 'binance')]
    assert reason == evidence['optw3_subreason'] == 'peer_single_outlier_same_dir_hist_ok'


def test_stable_positive_peer_uses_buy_leg_as_reference():
    history = {('bybit', 'aster'): dict(active=True, sample_count=16, b10m_bps=dec('8.5'))}
    evidence, reason = _peer(buy=10000, sell=10050, peer_history_fn=lambda *pair: history[pair])
    assert reason == 'peer_single_outlier_same_dir_hist_ok'
    assert evidence['outlier_exchange'] == 'binance'


@pytest.mark.parametrize('changes', [dict(active=1), dict(active=False), dict(sample_count=15), dict(sample_count=True),
                                     dict(sample_count='16'), dict(b10m_bps='nan'), dict(b10m_bps='14'),
                                     dict(b10m_bps='-8.49'), dict(b10m_bps=False)])
def test_untrusted_history_fails_closed(changes):
    history = dict(active=True, sample_count=20, b10m_bps='-14')
    history.update(changes)
    assert _peer(dict(PEERS, bybit=9983), peer_history_fn=lambda *_: history) == (
        None, 'peer_same_dir_fresh_shock')


def test_missing_or_raising_history_does_not_release_same_direction():
    def unavailable(*_):
        raise RuntimeError

    for callback in (None, unavailable):
        assert _peer(dict(PEERS, bybit=9983), peer_history_fn=callback) == (None, 'peer_same_dir_fresh_shock')


def test_peer_count_and_reference_coverage_required():
    for excluded in ('gate', 'aster'):
        mids = {k: v for k, v in PEERS.items() if k != excluded}
        assert _peer(mids)[0] is None
    assert _peer(dict(PEERS, bybit=10010)) == (None, 'no_peer_outlier')
    assert _peer(dict(PEERS, okx=9985)) == (None, 'peer_multi_outlier')


def test_peer_core_cannot_split_into_two_clusters():
    assert _peer(dict(PEERS, gate=9995, okx=10006)) == (None, 'peer_core_range_gt_10')


def test_peer_anchor_must_not_drift():
    mids = dict(PEERS, aster=10002, gate=9995, okx=9996)
    assert _peer(mids) == (None, 'peer_anchor_drift_gt_3')


def test_peer_only_anchor_drift_is_bounded():
    mids = dict(PEERS, aster=9950, gate=9998, okx=10008)
    assert _peer(mids, sell=9995) == (None, 'peer_anchor_drift_gt_3')


def test_peer_only_anchor_can_veto():
    mids = dict(PEERS, aster=9950, gate=9999, okx=10002)
    assert _peer(mids, sell=9991) == (None, 'peer_tri_anchor_mismatch')


@pytest.mark.parametrize('buy,peer', [(9940, 10021), (9960, 10017)])
def test_peer_noise_has_absolute_and_relative_caps(buy, peer):
    assert _peer(dict(PEERS, bybit=peer), buy=buy) == (None, 'peer_noise_ratio_fail')


def test_peer_lead_is_independently_required_at_tighter_threshold():
    limits = OpeningLimits({'CROSSEX_MAX_NORMAL_DEVIATION_BPS': '8'})
    assert _peer(dict(PEERS, bybit=10009), buy=9977, excess=25, limits=limits) == (None, 'peer_margin_lt_15')


def test_peer_anomaly_and_noise_inclusive_boundary():
    assert _peer(dict(PEERS, bybit=10020), buy=9920)[0] is not None
    assert _peer(buy=9915) == (None, 'peer_anom_gt_80')


def test_peer_requires_single_directional_contribution():
    assert _peer(sell=10011) == (None, 'both_legs_gt_10bps')
    assert _peer(excess=72) == (None, 'share_lt_0_7')
    assert _peer(buy=10000) == (None, 'not_directional_single_outlier')
    assert _peer(buy=10050)[0] is None


@pytest.mark.parametrize('venues', [('aster', 'aster'), ('hyperliquid', 'binance'), ('lighter', 'binance'),
                                    ('aster',), ('aster', 'binance', 'okx')])
def test_rescues_require_two_distinct_cex_legs(venues):
    assert _peer(venues=venues)[0] is None
    assert _missing(venues=venues)[0] is None


@pytest.mark.parametrize('bad', [None, True, 'NaN', '-Infinity', 0, -1])
def test_rescues_reject_invalid_mids_books_factors_and_excess(bad):
    assert _peer(dict(PEERS, gate=bad))[0] is None
    assert _peer(buy=bad)[0] is None
    assert _peer(leg_ref_factors=(bad, 1))[0] is None
    assert _peer(excess=bad)[0] is None
    assert _missing(dict(CORE, gate=bad))[0] is None
    assert _missing(sell=bad)[0] is None
    assert _missing(proof=dict(PROOF, ref_factor=bad)) == (None, 'missing_leg_unproven')
    assert _missing(proof=dict(PROOF, norm_ref_factor=bad)) == (None, 'missing_leg_unproven')
    assert _missing(excess=bad)[0] is None


@pytest.mark.parametrize('changes', [dict(quote='USDC'), dict(exchange='okx'), dict(asks=[[9999, 1]])])
def test_explicit_wrong_market_or_crossed_book_rejected(changes):
    books = _books()
    books[1].update(changes)
    limits = OpeningLimits()
    assert policy.evaluate_peer_consensus_5v(VENUES, books, PEERS, 50, limits, ref_at=NOW)[0] is None
    assert policy.evaluate_missing_leg_3v(VENUES, books, CORE, 50, limits, ref_at=NOW, missing_leg_proof=PROOF)[0] is None


def test_missing_aster_uses_independent_evidence_only():
    evidence, reason = _missing()
    assert reason == evidence['optw3_subreason'] == 'too_few_venues_single_missing_ok'
    assert evidence['outlier_exchange'] == evidence['missing_leg_exchange'] == 'aster'
    assert evidence['reference_venues'] == sorted(CORE)
    assert evidence['reference_median'] == '10000' and evidence['reference_at'] == NOW
    assert evidence['optw3_rule'] == 'missing_leg_3v'
    assert list(map(dec, evidence['deviations_bps'])) == [-50, 0]


def test_missing_sell_leg_preserves_order_and_normal_factor():
    evidence, _ = _missing(venues=VENUES[::-1], buy=100000, sell=10050000,
                           proof=dict(PROOF, ref_factor='1000', norm_ref_factor=10))
    assert evidence['missing_leg_exchange'] == 'aster'
    assert list(map(dec, evidence['deviations_bps'])) == [0, 50]


def test_missing_multiplier_must_be_proven():
    assert _missing(buy=9950000, proof=dict(PROOF, ref_factor=1000))[0] is not None
    assert _missing(buy=9950000) == (None, 'missing_leg_ratio_guard')
    assert _missing(buy='9.95') == (None, 'missing_leg_ratio_guard')


@pytest.mark.parametrize('proof', [None, {}, {'silent_confirmed': True}, dict(PROOF, silent_confirmed=False),
                                   dict(PROOF, silent_confirmed=1)])
def test_missing_requires_positive_silence_proof(proof):
    assert _missing(proof=proof) == (None, 'missing_leg_unproven')


def test_missing_exactly_one_leg_and_two_independent_peers():
    assert _missing(PEERS) == (None, 'not_single_missing_leg')
    assert _missing(dict(bybit=10000, gate=10000, okx=10000)) == (None, 'not_single_missing_leg')
    assert _missing(dict(binance=10000, okx=10000)) == (None, 'too_few_venues_other')
    assert _missing(limits=OpeningLimits({'CROSSEX_MIN_VENUES': 4})) == (None, 'too_few_venues_other')


@pytest.mark.parametrize('mids', [dict(CORE, gate=9995, okx=10006), dict(CORE, okx=10020)])
def test_missing_reference_range_and_peer_disagreement(mids):
    assert _missing(mids) == (None, 'missing_leg_core_range_gt_10')


def test_missing_augmented_anchor_drift_or_wrong_normal_leg():
    assert _missing(dict(CORE, gate=9992)) == (None, 'missing_leg_anchor_drift_gt_3')
    assert _missing(dict(CORE, gate=9996), sell=10009) == (None, 'missing_leg_not_sole_outlier')
    assert _missing(buy=10000, sell=10050) == (None, 'missing_leg_not_sole_outlier')
    assert _missing(buy=10050) == (None, 'missing_leg_not_sole_outlier')
    assert _missing(excess=72) == (None, 'missing_leg_not_sole_outlier')


def test_missing_anomaly_capped():
    assert _missing(buy=9920)[0] is not None
    assert _missing(buy=9915) == (None, 'missing_leg_anom_gt_80')


def test_missing_allows_exact_core_range_and_three_bps_drift():
    mids = dict(CORE, gate=9994, okx=10004)
    evidence, _ = _missing(mids)
    assert evidence['reference_median'] == '10000'
    assert mids == dict(CORE, gate=9994, okx=10004)


@pytest.mark.parametrize('mids,books,reason,expected', [
    (CORE, None, 'too_few_venues', 'too_few_venues_single_missing'),
    ({}, None, 'too_few_venues', 'too_few_venues_other'),
    (PEERS, _books(), 'not_single_venue_outlier', 'peer_single_outlier'),
    (dict(PEERS, okx=9980), _books(), 'not_single_venue_outlier', 'peer_multi_outlier'),
    (dict(CORE, aster=10000), _books(sell=10020), 'not_single_venue_outlier', 'both_legs_gt_10bps'),
    (dict(CORE, aster=10000), _books(buy=9970), 'not_single_venue_outlier', 'share_lt_0_7'),
    (None, None, 'not_single_venue_outlier', 'not_directional_single_outlier'),
])
def test_classification_is_diagnostic_only(mids, books, reason, expected):
    assert policy.classify_outlier_failure(VENUES, books, mids, 50, OpeningLimits(), reason=reason) == expected


def test_only_distinct_rescues_conflict():
    rules = ('peer_consensus_5v', 'missing_leg_3v', 'favorable_funding')
    for rule in rules:
        assert policy.evidence_uses_optw3_rescue({'optw3_rule': rule})
        assert not policy.optw3_stacking_violation('ws_peer_refresh', rule, rule, None)
        for other in rules:
            assert policy.optw3_stacking_violation(rule, other) == (other != rule)
    for evidence in (None, {}, {'optw3_rule': []}, {'optw3_rule': 'ws_peer_refresh'}):
        assert not policy.evidence_uses_optw3_rescue(evidence)
