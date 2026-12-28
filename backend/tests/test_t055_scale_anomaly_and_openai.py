from datetime import UTC, datetime

from app.models.alert import AlertRule
from app.models.market import MarketSnapshot, MarketType
from app.models.opportunity import OpportunityType
from app.models.settings import RiskSettings
from app.services.astro_planner import AstroPairPlanner
from app.services.big_spread_alert import big_spread_eligible
from app.services.instrument_spreads import (
    PRICE_SCALE_ANOMALY_RATIO,
    build_instrument_spreads,
    classify_scale_factor,
    detect_outlier_markets,
    is_price_scale_anomaly,
)
from app.services.spread_engine import build_directional_opportunity
from app.services.symbol_aliases import apply_symbol_aliases


def _snap(
    exchange: str,
    symbol: str,
    bid: float,
    ask: float,
    *,
    market_type: MarketType = MarketType.FUTURE,
    raw_symbol: str | None = None,
    bid_size: float = 10.0,
    ask_size: float = 10.0,
    volume_24h_usdt: float = 5_000_000.0,
    dex: str | None = None,
) -> MarketSnapshot:
    now = datetime.now(UTC)
    return MarketSnapshot(
        symbol=symbol,
        base=symbol.removesuffix("USDT"),
        quote="USDT",
        exchange=exchange,
        market_type=market_type,
        bid=bid,
        ask=ask,
        bid_size=bid_size,
        ask_size=ask_size,
        volume_24h_usdt=volume_24h_usdt,
        timestamp=now,
        upstream_timestamp=now,
        raw_symbol=raw_symbol or symbol,
        dex=dex,
    )


def test_okx_openai_10x_builtin_alias_and_fr_ratio_plan() -> None:
    okx = _snap("okx", "OPENAIUSDT", 140.80, 140.88, raw_symbol="OPENAI-USDT-SWAP", bid_size=100.0, ask_size=100.0)
    gate = _snap("gate", "OPENAIUSDT", 1406.00, 1406.18, raw_symbol="OPENAI_USDT")
    aliased = apply_symbol_aliases([okx, gate], RiskSettings().symbol_aliases)
    okx_norm, gate_norm = aliased

    assert abs(okx_norm.bid - 1408.0) < 1e-6
    assert abs(okx_norm.ask - 1408.8) < 1e-6
    assert abs(okx_norm.bid_size - 10.0) < 1e-6
    assert okx_norm.symbol_alias_price_multiplier == 10.0

    spreads = build_instrument_spreads(aliased)
    assert len(spreads) == 1
    assert spreads[0].price_scale_anomaly is False
    assert abs(spreads[0].executable_spread_pct) < 1.0

    # 买 Gate 卖 OKX -> sell_mul/buy_mul = 10/1 = 10，强制 FR 卡防止 1:1 误下单
    opp = build_directional_opportunity(gate_norm, okx_norm, mode="FF")
    assert opp.type == OpportunityType.FF
    plan = AstroPairPlanner().plan(opp)
    assert plan.can_submit is True
    assert plan.pair is not None
    assert plan.pair["type"] == "FR"
    assert plan.pair["regressionValue"] == "10"
    assert plan.pair["rateMultiply"] == "1"

    # 买 OKX 卖 Gate -> sell_mul/buy_mul = 1/10 = 0.1（正向价差场景）
    opp_rev = build_directional_opportunity(okx_norm, gate_norm, mode="FF")
    plan_rev = AstroPairPlanner().plan(opp_rev, allow_negative_open=True)
    assert plan_rev.can_submit is True
    assert plan_rev.pair is not None
    assert plan_rev.pair["type"] == "FR"
    assert plan_rev.pair["regressionValue"] == "0.1"
    assert plan_rev.pair["rateMultiply"] == "1"


def test_huice_v23_rejects_scale_anomaly_but_keeps_normal_squeeze() -> None:
    from app.services.huice_v23_shadow import HuiceV23ShadowEvaluator

    engine = HuiceV23ShadowEvaluator()
    now = datetime.now(UTC)
    ev_bad = engine._evaluate_standard_pair(
        _snap("okx", "BADUSDT", 10.0, 10.01),
        _snap("gate", "BADUSDT", 100.0, 100.1),
        now_utc=now,
        now_s=int(now.timestamp()),
        baseline=None,
        delisting_context=None,
        excluded_exchanges=frozenset(),
    )
    assert ev_bad["passed"] is False
    assert any(r["code"] == "V23_COLLAR_OR_INDEX" and "量级/面值异常" in r["detail"] for r in ev_bad["rejects"])

    ev_ok = engine._evaluate_standard_pair(
        _snap("gate", "SQZUSDT", 99.9, 100.0),
        _snap("bybit", "SQZUSDT", 142.0, 142.1),
        now_utc=now,
        now_s=int(now.timestamp()),
        baseline=None,
        delisting_context=None,
        excluded_exchanges=frozenset(),
    )
    assert not any("量级/面值异常" in r["detail"] for r in ev_ok["rejects"])


def test_even_split_no_consensus_and_semi_recommender_arb_planner_guards() -> None:
    from app.services.arb_mvp_planner import ArbMvpPlanner
    from app.services.semi_param_recommender import recommend_astro_params

    # 偶数对半分裂（2 家 $10 vs 2 家 $100）：无严格过半共识，不误判单边离群、不输出污染区间
    split_markets = [
        _snap("gate", "SPLUSDT", 10.0, 10.01),
        _snap("okx", "SPLUSDT", 10.0, 10.02),
        _snap("binance", "SPLUSDT", 100.0, 100.1),
        _snap("bybit", "SPLUSDT", 100.0, 100.2),
    ]
    _, outliers, _, cmin, cmax = detect_outlier_markets(split_markets)
    assert outliers == []
    assert cmin is None and cmax is None

    # recommend_astro_params 与 ArbMvpPlanner 对 >= 2.0× 异常均硬拦截
    opp_bad = build_directional_opportunity(
        _snap("okx", "BADUSDT", 10.0, 10.01),
        _snap("gate", "BADUSDT", 100.0, 100.1),
        mode="FF",
    )
    rec = recommend_astro_params(opp_bad)
    assert rec.can_create_paused is False
    assert any("阻断半自动建暂停卡" in w for w in rec.warnings)

    from app.models.settings import AstroCardSettings

    arb_plan = ArbMvpPlanner(AstroCardSettings()).plan(opp_bad, "arb_paper")
    assert arb_plan.can_submit is False
    assert any("阻断建卡" in b for b in arb_plan.blockers)


def test_detect_outlier_markets_and_classify_factors() -> None:
    markets = [
        _snap("binance", "FOOUSDT", 1480, 1481),
        _snap("gate", "FOOUSDT", 1479, 1480),
        _snap("bybit", "FOOUSDT", 1481, 1482),
        _snap("bitget", "FOOUSDT", 1480, 1482),
        _snap("okx", "FOOUSDT", 140.8, 140.9),
    ]
    med, outliers, outlier_ids, cmin, cmax = detect_outlier_markets(markets)
    assert med is not None and 1470 < med < 1490
    assert len(outliers) == 1
    assert outliers[0].exchange == "okx"
    assert outliers[0].expected_factor == 10
    assert outliers[0].direction == "low"
    assert "1/10×" in outliers[0].diagnosis
    assert len(outlier_ids) == 1
    assert cmin is not None and cmin > 1470
    assert cmax is not None and cmax < 1490

    spreads = build_instrument_spreads(markets)
    anom = [s for s in spreads if s.price_scale_anomaly]
    normal = [s for s in spreads if not s.price_scale_anomaly]
    assert len(anom) == 4
    assert len(normal) == 6
    for s in anom:
        assert s.astro_supported is False
        assert s.price_scale_reason and "1/10×" in s.price_scale_reason

    factor, diag = classify_scale_factor(3.6, direction="high")
    assert factor is None
    assert "同名不同资产" in diag
    assert "3.60×" in diag


def test_two_market_conflict_and_normal_squeeze_boundary() -> None:
    # 仅 2 家市场量级冲突：无法定单一离群所，但差价仍标记异常并禁建卡
    pair = [_snap("gate", "DUPUSDT", 0.05, 0.0501), _snap("okx", "DUPUSDT", 0.18, 0.1802)]
    _, outliers, _, _, _ = detect_outlier_markets(pair)
    assert outliers == []
    [sp] = build_instrument_spreads(pair)
    assert sp.price_scale_anomaly is True
    assert sp.astro_supported is False
    assert sp.price_scale_ratio is not None and sp.price_scale_ratio >= PRICE_SCALE_ANOMALY_RATIO

    # 正常极端挤仓（价差约 +34.7%，比值 1.42× < 2.0×）：零误伤
    squeeze_buy = _snap("gate", "SQZUSDT", 99.9, 100.0)
    squeeze_sell = _snap("bybit", "SQZUSDT", 142.0, 142.1)
    bad, ratio = is_price_scale_anomaly(squeeze_buy.bid, squeeze_buy.ask, squeeze_sell.bid, squeeze_sell.ask)
    assert bad is False
    assert ratio is not None and 1.4 < ratio < 1.5
    [sp_sqz] = build_instrument_spreads([squeeze_buy, squeeze_sell])
    assert sp_sqz.price_scale_anomaly is False
    assert sp_sqz.astro_supported is True


def test_big_spread_and_astro_planner_block_scale_anomaly_only() -> None:
    now = datetime.now(UTC)
    rule = AlertRule(
        id="big_spread",
        name="大价差",
        types=["FF"],
        min_open_spread_pct=5.0,
        min_volume_24h_usdt=100_000,
        max_data_age_seconds=600,
    )
    settings = RiskSettings(big_spread_alert_enabled=True, big_spread_alert_pct=5.0)

    # 异常 10× 价差：大价差提醒与 Astro 建卡均硬拦
    opp_bad = build_directional_opportunity(
        _snap("okx", "BADUSDT", 10.0, 10.01),
        _snap("gate", "BADUSDT", 100.0, 100.1),
        mode="FF",
    )
    assert big_spread_eligible(opp_bad, rule, settings, now) is False
    plan_bad = AstroPairPlanner().plan(opp_bad)
    assert plan_bad.can_submit is False
    assert any("阻断建卡" in b for b in plan_bad.blockers)

    # 正常极端挤仓 +34.7%（1.42×）：均放行
    opp_ok = build_directional_opportunity(
        _snap("gate", "SQZUSDT", 99.9, 100.0),
        _snap("bybit", "SQZUSDT", 142.0, 142.1),
        mode="FF",
    )
    assert big_spread_eligible(opp_ok, rule, settings, now) is True
    plan_ok = AstroPairPlanner().plan(opp_ok)
    assert plan_ok.can_submit is True
