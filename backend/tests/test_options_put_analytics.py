"""固定 UTC 时钟验证收益、推荐、矩阵与担保边界。"""

from datetime import UTC, datetime
from decimal import Decimal

import pytest

from app.models.options_put import ChainSnapshot, Instrument, Quote, ScanParams
from app.services.options.analytics import build_scan

D = Decimal
DAY = 86_400_000
NOW = int(datetime(2026, 12, 4, 8, tzinfo=UTC).timestamp() * 1000)


def quote(strike="80", days=7, side="PUT", delta=-0.24, iv=0.5, **kwargs):
    expiry = NOW + int(days * DAY)
    attrs = {
        k: D(kwargs.pop(k, v))
        for k, v in (
            ("unit", "1"),
            ("min_qty", "0.01"),
            ("max_qty", "10000"),
            ("step_size", "0.01"),
            ("tick_size", "0.1"),
        )
    }
    i = Instrument(f"{expiry}-{strike}-{side}", side, expiry, D(strike), **attrs)
    values = {"bid": D(4), "ask": D("4.1"), "mark": D("4.077"), "bid_iv": 0.49, "volume": 200}
    return Quote(i, mark_iv=iv, delta=delta, **(values | kwargs))


def scan(*quotes, spot="100", **kwargs):
    snap = ChainSnapshot("binance", "BTC", NOW, D(spot), NOW, quotes)
    params = ScanParams(**({"min_premium_usdt": 0} | kwargs))
    return build_scan(snap, params, now_ms=NOW)


@pytest.mark.parametrize(("basis", "expected"), [("bid", "4"), ("mid", "4.05"), ("mark", "4.077")])
def test_money_and_price_basis(basis, expected):
    r = scan(quote(unit="0.25"), capital_usdt="59.999999999999", price_basis=basis).contracts[0]
    assert r.premium == D(expected)
    assert r.fee_per_contract == D("0.006")
    assert not r.fee_cap_applied
    net = D(expected) * D("0.25") - D("0.006")
    assert r.net_premium_per_contract == net
    assert r.net_breakeven == 80 - net / D("0.25")
    assert r.sell_qty == D("2.99") and r.collateral_used_usdt == D("59.8")
    assert r.idle_usdt == D("0.199999999999")
    assert r.gross_period_roi_pct == D(expected) / 80 * 100
    assert float(r.net_apr_pct) == pytest.approx(float(net / 20 * 100 * 365 / 7))
    assert float(r.capital_daily_yield_usdt) == pytest.approx(float(net * D("2.99") / 7))
    assert r.suggested_limit_price == D("4.0")
    assert isinstance(r.model_dump(mode="json")["net_breakeven"], float)


def test_fee_cap_minimum_and_maximum():
    q = quote(bid=D("0.01"), ask=D("0.011"), min_qty="1", step_size="0.1", max_qty="1.25")
    r = scan(q, capital_usdt="79.999").contracts[0]
    assert r.fee_cap_applied and r.fee_per_contract == D("0.001")
    assert r.fee_drag_pct == 10 and r.sell_qty == 0 and r.idle_usdt == D("79.999")
    assert scan(q).contracts[0].sell_qty == D("1.2")


def test_atm_uses_both_sides_then_interpolates_and_classifies_terms():
    result = scan(
        quote("90", 7, iv=0.4, delta=-0.2),
        quote("90", 7, side="CALL", iv=0.6),
        quote("110", 7, iv=0.7, delta=-0.3),
        quote("99", 7, iv=None),
        quote("70", 21, iv=0.5),
        quote("70", 29, iv=0.3),
        quote("70", 56, iv=0.55),
        quote("70", 91, iv=None),
    )
    weekly, quarterly, daily, monthly, empty = result.term_structure
    assert [t.expiry_type for t in (weekly, quarterly, daily, monthly)] == [
        "weekly",
        "quarterly",
        "daily",
        "monthly",
    ]
    assert weekly.atm_iv == pytest.approx(0.6) and weekly.put_25d_iv == pytest.approx(0.55)
    assert quarterly.atm_iv == 0.5 and empty.atm_iv is None
    assert result.anchor_30d_atm_iv == 0.5
    assert weekly.structure_signal == "backwardation" and daily.structure_signal == "contango"
    assert quarterly.structure_signal == "flat" and empty.structure_signal is None
    row = next(r for r in result.contracts if r.strike == 90)
    assert row.skew_abs == pytest.approx(-0.2) and row.bid_skew_abs == pytest.approx(-0.11)
    assert all("CALL" not in r.symbol for r in result.contracts)


def test_expired_near_expiry_and_no_bid_are_never_recommended():
    result = scan(
        quote(days=0),
        quote(days=-1),
        quote(days=0.249),
        quote("70", bid=None),
        min_dte_days=0,
        price_basis="mark",
    )
    assert len(result.contracts) == 2
    assert {flag for r in result.contracts for flag in r.flags} == {"NEAR_EXPIRY", "NO_BID"}
    assert all(
        not rec.contract and not rec.fallback_contract for rec in result.recommendations.values()
    )
    assert not result.pyramid.layers
    assert scan(quote(days=0.25), min_dte_days=0).recommendations["balanced"].contract


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("min_dte_days", 8),
        ("max_dte_days", 6),
        ("max_spread_pct", 1),
        ("min_premium_usdt", 5),
        ("target_buy_price", 75),
    ],
)
def test_recommendation_never_silently_relaxes_filter(field, value):
    result = scan(quote(), **{field: value})
    rec = result.recommendations["balanced"]
    assert rec.contract is None and rec.fallback_contract and "未满足" in rec.note
    assert not result.contracts[0].meets_filter and not result.pyramid.layers


def test_profiles_rescore_without_changing_main_table_and_respect_major_and_otm():
    result = scan(
        quote("70", delta=-0.12),
        quote("80"),
        quote("90", delta=-0.38),
        quote("98", days=6),
        quote("110"),
        only_major_expiries=True,
    )
    assert [rec.contract.strike for rec in result.recommendations.values()] == [70, 80, 90]
    assert [r.strike for r in result.contracts if r.meets_filter] == [80]
    for rec in result.recommendations.values():
        assert rec.contract.is_major_expiry and rec.contract.otm_pct > 0
        assert all(0 <= value <= 100 for value in rec.contract.score_components.values())
    for r in [quote("110"), quote("80", days=6)]:
        rec = scan(r, only_major_expiries=True).recommendations["balanced"]
        assert rec.contract is None and rec.fallback_contract


def test_matrix_keys_and_candidate_priority():
    result = scan(
        *(quote(str(k), delta=-0.7) for k in range(65, 101)), quote("51.2500"), quote("80", days=14)
    )
    matrix = result.matrix
    assert len(matrix.strikes) == 24 and "51.25" in matrix.strikes
    assert list(map(D, matrix.strikes)) == sorted(map(D, matrix.strikes), reverse=True)
    for key, cell in matrix.cells.items():
        day, strike = key.split("|")
        assert day in matrix.expiries and strike in matrix.strikes
        assert set(cell.model_dump()).issuperset(
            {
                "net_apr_pct",
                "daily_yield_per_contract",
                "capital_daily_yield_usdt",
                "mark_iv",
                "skew_abs",
                "net_breakeven",
                "safety_cushion_pct",
                "spread_pct",
                "abs_delta",
                "score",
                "meets_filter",
                "meets_target_price",
                "symbol",
            }
        )


@pytest.mark.parametrize("mode", ["same_expiry", "staggered_expiry"])
def test_pyramid_exact_budget_and_order(mode):
    rows = [
        quote(k, days, unit="0.7", step_size="0.03", min_qty="0.03")
        for k in ("94.50", "90.00", "86.10")
        for days in (7, 14, 21)
    ]
    capital = D("99.999999999999")
    result = scan(*rows, capital_usdt=capital, pyramid_mode=mode)
    plan = result.pyramid
    assert [x.strike for x in plan.layers] == [D("94.5"), D("90"), D("86.1")]
    used = sum(x.strike * x.unit * x.sell_qty for x in plan.layers)
    assert used == plan.collateral_used_usdt <= capital and used + plan.idle_usdt == capital
    assert all(x.sell_qty % D("0.03") == 0 for x in plan.layers)
    dates = [x.expiry_date for x in plan.layers]
    assert dates == sorted(dates)
    assert len(set(dates)) == (3 if mode == "staggered_expiry" else 1)


def test_pyramid_shrinks_layers_and_reallocates():
    plan = scan(
        *(quote(str(k), min_qty="1", step_size="1") for k in (90, 85, 80)), capital_usdt=100
    ).pyramid
    assert len(plan.layers) == 1 and plan.notes
    assert plan.layers[0].sell_qty == 1 and plan.collateral_used_usdt <= 100
    assert scan(quote(), pyramid_enabled=False).pyramid is None


def test_review_edge_cases_daily_ladder_zero_limit_and_25d_bracketing():
    # 日度到期日（周四，days=6）下 same_expiry 回退到非主力到期日而非返回空
    daily_rows = [quote(str(k), days=6) for k in (94, 90, 86)]
    daily_plan = scan(*daily_rows, min_dte_days=1, max_dte_days=10, pyramid_mode="same_expiry").pyramid
    assert len(daily_plan.layers) == 3
    assert any("回退至日度到期日" in note for note in daily_plan.notes)

    # tick_size=5 且 0 < mark < 5 时 suggested_limit_price 不得产出 0
    low_mark = quote("90", bid=None, ask=None, mark=D("3"), tick_size="5")
    assert scan(low_mark).contracts[0].suggested_limit_price is None

    # put_25d_iv 两侧夹值：0.20 与 0.22 位于同侧、0.30 位于另一侧，需在 0.22 与 0.30 之间线性插值
    bracket_rows = [
        quote("92", delta=-0.20, iv=0.50),
        quote("91", delta=-0.22, iv=0.52),
        quote("88", delta=-0.30, iv=0.60),
    ]
    term = scan(*bracket_rows).term_structure[0]
    expected_25d = 0.52 + (0.60 - 0.52) * ((0.25 - 0.22) / (0.30 - 0.22))
    assert term.put_25d_iv == pytest.approx(expected_25d)
