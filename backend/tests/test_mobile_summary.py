import time
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from app.api.routes_instruments import _lookup_instrument
from app.models.market import MarketSnapshot
from app.services.mobile_summary import summary
from app.services.snapshot_store import SnapshotStore


def market(exchange, bid, ask, *, base="ANTHROPIC", dex=None, age=0, **extra):
    return MarketSnapshot(
        symbol=base + "USDT",
        base=base,
        raw_symbol=f"{dex}:{base}" if dex else base,
        market_type="future",
        exchange=exchange,
        bid=bid,
        ask=ask,
        timestamp=datetime.now(UTC) - timedelta(seconds=age),
        **extra,
    )


def request_for(rows, age=0):
    store = SnapshotStore()
    store.set_all_markets(rows)
    store.get_all_markets = Mock(wraps=store.get_all_markets)
    return SimpleNamespace(
        app=SimpleNamespace(
            state=SimpleNamespace(
                snapshot_store=store,
                astro_client=SimpleNamespace(_pairs_cached_at=time.monotonic() - age),
            )
        )
    )


# Same card, thresholds and order books as FloatingWatchPanel.test.tsx.
RATIO = {
    "name": "ANTHROPIC-ANTHROPIC",
    "type": "FR",
    "status": True,
    "buyEx": "bitget",
    "sellEx": "gc-okx",
    "openPosition": 9.706375012316485,
    "closePosition": 9.71900419028839,
    "regressionValue": 10,
    "aExPosition": 40,
    "bExPosition": 400,
    "avgOpenAExPrice": 190,
    "avgOpenBExPrice": 21,
    "profit": -1.3,
    "realizedProfit": 10,
}
FF = {
    "name": "OPENAI",
    "type": "FF",
    "status": True,
    "buyEx": "gc-binance",
    "sellEx": "gc-gate",
    "openPosition": "0.0030",
    "closePosition": "-0.0015",
    "aExPosition": 0,
    "bExPosition": 0,
}


@pytest.mark.parametrize("alias_multiplier", [1, 10])
async def test_ratio_matches_floating_panel(alias_multiplier):
    rows = [
        market("bitget", 199, 201, funding_rate_pct=0.01234, funding_interval_hours=8),
        market(
            "okx",
            19.9 * alias_multiplier,
            20.1 * alias_multiplier,
            symbol_alias_price_multiplier=alias_multiplier,
            funding_rate_pct=-0.00456,
            funding_interval_hours=4,
        ),
    ]
    result = await summary(request_for(rows), [RATIO])
    (card,) = result.cards
    assert result.stale is False
    assert card.id is None
    assert card.open_auto and card.close_auto
    assert card.open_spread_now == pytest.approx(-1)
    assert card.close_spread_now == pytest.approx(1)
    assert card.open_condition == pytest.approx(2.98)
    assert card.close_condition == pytest.approx(2.85)
    assert card.gap_to_open == pytest.approx(-3.98)
    assert card.gap_to_close == pytest.approx(1.85)
    assert card.notional_usdt == 16000
    assert card.unrealized_usdt == pytest.approx(360 + (21 - 20.1 * alias_multiplier) * 400 - 32)
    assert card.astro_profit == -1.3 and card.realized_profit is None
    assert card.funding_diff == pytest.approx(-0.01690)
    assert (card.funding_interval_h_a, card.funding_interval_h_b) == (8, 4)


@pytest.mark.parametrize("unit,scale", [("K", 0.01), ("1/K", 10_000)])
async def test_single_name_fr_scales_live_spreads_and_thresholds(unit, scale):
    pair = dict(RATIO, name="SOL", rateMultiply=unit,
                openPosition=0.98 * scale, closePosition=1.02 * scale)
    rows = [market("bitget", 199, 201, base="SOL"),
            market("okx", 199 / scale, 201 / scale, base="SOL")]
    (card,) = (await summary(request_for(rows), [pair])).cards
    assert (card.symbol_a, card.symbol_b, card.metric_error) == ("SOLUSDT", "SOLUSDT", "")
    assert (card.open_spread_now, card.close_spread_now) == pytest.approx((-1, 1))
    assert (card.open_condition, card.close_condition) == pytest.approx((4 / 1.98, -4 / 2.02))


@pytest.mark.parametrize("field,value", [
    ("rateMultiply", "bogus"), ("rateMultiply", 0), ("regressionValue", -1),
    ("regressionValue", "Infinity"), ("regressionValue", "invalid"),
])
async def test_invalid_ratio_configuration_has_no_spreads_or_conditions(field, value):
    rows = [market("bitget", 199, 201), market("okx", 19.9, 20.1)]
    (card,) = (await summary(request_for(rows), [dict(RATIO, **{field: value})])).cards
    assert card.metric_error == "卡片数据格式异常"
    assert card.open_spread_now is card.close_spread_now is None
    assert card.open_condition is card.close_condition is None


@pytest.mark.parametrize("ref", [None, ""])
async def test_empty_ratio_reference_displays_as_one(ref):
    pair = dict(RATIO, regressionValue=ref, rateMultiply="K", openPosition="0.001", closePosition="Infinity")
    rows = [market("bitget", 199, 201), market("okx", 199000, 201000)]
    (card,) = (await summary(request_for(rows), [pair])).cards
    assert card.metric_error == ""
    assert card.open_condition == 0 and card.close_condition is None
    assert card.open_spread_now == pytest.approx(-1)


async def test_ff_order_gaps_stale_and_incomplete_positions():
    rows = [market("binance", 99, 100, base="OPENAI"), market("gate", 101, 102, base="OPENAI")]
    pairs = [
        dict(FF, openPosition=".02"),
        dict(FF, name="MISSING"),
        FF,
        dict(FF, aExPosition="-2", avgOpenAExPrice="98"),
        dict(FF, bExPosition="1", sellEx="gc-bitget", status=False),
    ]
    result = await summary(request_for(rows), pairs)
    paused, running, closest, farthest, missing = result.cards
    assert paused.holding and paused.state == "paused"
    assert paused.metric_error == "未找到 Bitget 永续实时行情"
    assert paused.quote_age_s is None and paused.unrealized_usdt is None
    assert result.stale
    assert running.holding and running.state == "running" and running.qty_a == 2
    assert running.unrealized_usdt == pytest.approx(2 - 196 * 0.002)
    assert closest.open_spread_now == pytest.approx(100 / 100.5)
    assert closest.close_spread_now == pytest.approx(300 / 100.5)
    assert closest.open_condition == pytest.approx(0.30)
    assert closest.close_condition == pytest.approx(-0.15)
    assert closest.gap_to_open > 0 > closest.gap_to_close
    assert closest.unrealized_usdt is None
    assert farthest.gap_to_open < closest.gap_to_open
    assert missing.gap_to_open is None
    assert not (await summary(request_for(rows), [FF, dict(FF, name="MISSING")])).stale


@pytest.mark.parametrize("open_value, close_value, conditions, auto", [
    ("10", "-10", (1000, -1000), (False, False)),
    ("1", "-1", (100, -100), (False, False)),
    ("0", "Infinity", (0, None), (True, False)),
    (None, None, (None, None), (False, False)),
])
async def test_ff_auto_flags_and_gaps(open_value, close_value, conditions, auto):
    rows = [market("binance", 99, 100, base="OPENAI"), market("gate", 101, 102, base="OPENAI")]
    pair = dict(FF, openPosition=open_value, closePosition=close_value)
    (card,) = (await summary(request_for(rows), [pair])).cards
    assert card.metric_error == ""
    assert (card.open_condition, card.close_condition) == conditions
    assert (card.open_auto, card.close_auto) == auto
    assert (card.gap_to_open is not None, card.gap_to_close is not None) == auto


@pytest.mark.parametrize("qty_a, qty_b, avg_a, avg_b, expected_notionals, imbalance", [
    (0.059, 0, 100, None, (5.9, None), True),
    (-2, 1.58, 50, 50, (100, 79), True),
    (1.6, 2, 50, 50, (80, 100), False),
    (2, 1, None, 50, (None, 50), False),
    (0, 0, 50, 50, (0, 0), False),
])
async def test_leg_notionals_and_imbalance(qty_a, qty_b, avg_a, avg_b, expected_notionals, imbalance):
    pair = dict(FF, aExPosition=qty_a, bExPosition=qty_b,
                avgOpenAExPrice=avg_a, avgOpenBExPrice=avg_b)
    (card,) = (await summary(request_for([]), [pair])).cards
    assert (card.leg_a_notional, card.leg_b_notional) == pytest.approx(expected_notionals)
    assert card.leg_imbalance is imbalance


async def test_cards_group_by_imbalance_holding_and_paused_state_before_gap():
    rows = [market("binance", 99, 100, base="OPENAI"), market("gate", 101, 102, base="OPENAI")]
    balanced = dict(FF, aExPosition=1, bExPosition=1, avgOpenAExPrice=100, avgOpenBExPrice=100)
    pairs = [
        dict(FF, id="paused-missing", status=False, name="MISSING"),
        dict(FF, id="paused-low", status=False, openPosition=".02"),
        dict(balanced, id="holding-running"),
        dict(FF, id="active-low", openPosition=".03"),
        dict(FF, id="active-missing", openPosition="10"),
        dict(FF, id="paused-high", status=False, openPosition="0"),
        dict(FF, id="single-leg", aExPosition=0.059),
        dict(FF, id="active-high", openPosition=".01", disableOpen=True),
        dict(balanced, id="holding-paused", status=False),
    ]
    result = await summary(request_for(rows), pairs)
    assert [card.id for card in result.cards] == [
        "single-leg", "holding-paused", "holding-running",
        "active-high", "active-low", "active-missing",
        "paused-high", "paused-low", "paused-missing",
    ]


async def test_exact_hl_dex_and_fee_even_when_raw_tickers_match():
    pair = dict(
        FF,
        buyEx="hl",
        aHlDex="xyz",
        aEffectiveHlDex="io",
        sellEx="hl",
        bHlDex="xyz",
        aExPosition=1,
        avgOpenAExPrice=100,
    )
    rows = [
        market("hyperliquid", 99, 100, base="OPENAI", dex="io"),
        market("hyperliquid", 101, 102, base="OPENAI", dex="xyz"),
        market("hyperliquid", 1, 2, base="OPENAI"),
    ]
    card, wrong = (await summary(request_for(rows), [pair, dict(pair, bHlDex="unused")])).cards
    assert (card.dex_a, card.dex_b) == ("io", "xyz")
    assert (card.raw_symbol_a, card.raw_symbol_b) == ("io:OPENAI", "xyz:OPENAI")
    assert card.open_spread_now == pytest.approx(100 / 100.5)
    assert card.unrealized_usdt == pytest.approx(-1.05)
    assert (
        wrong.close_spread_now is None and wrong.metric_error == "未找到 Hyperliquid 永续实时行情"
    )
    single_hl = dict(pair, sellEx="gate")
    mixed = await summary(
        request_for([*rows, market("gate", 101, 102, base="OPENAI")]), [single_hl]
    )
    assert mixed.cards[0].unrealized_usdt == pytest.approx(-1.13)


async def test_staleness_uses_older_leg_and_astro_cache_and_frontend_errors():
    # #T063: 30s~180s 展示宽限窗内保留价差/盈亏/费率且仅标 quote_stale=True（不误触发顶栏 summary.stale=True）
    rows_grace = [
        market("binance", 99, 100, base="OPENAI", age=45),
        market("gate", 101, 102, base="OPENAI"),
    ]
    held = dict(FF, aExPosition=5, avgOpenAExPrice=98)
    grace_res = await summary(request_for(rows_grace), [held])
    assert not grace_res.stale
    grace_card = grace_res.cards[0]
    assert grace_card.metric_error == ""
    assert grace_card.quote_stale is True
    assert grace_card.quote_stale_age_s is not None and grace_card.quote_stale_age_s >= 44.0
    assert grace_card.open_spread_now is not None and grace_card.close_spread_now is not None
    assert grace_card.unrealized_usdt is not None
    assert grace_card.raw_symbol_a == "OPENAI"
    assert not (await summary(request_for(rows_grace), [FF])).stale

    # 超过 180s 真实断链才清空报 metric_error 并触发 summary.stale=True，且 raw_symbol_a 回退保活
    rows_dead = [
        market("binance", 99, 100, base="OPENAI", age=185),
        market("gate", 101, 102, base="OPENAI"),
    ]
    dead_res = await summary(request_for(rows_dead), [held])
    assert dead_res.stale is True
    dead_card = dead_res.cards[0]
    assert dead_card.metric_error == "未找到 Binance 永续实时行情"
    assert dead_card.quote_stale is False
    assert dead_card.raw_symbol_a == "OPENAI"

    # Astro 缓存超 60s 才判定 summary.stale=True（31s 不再误报）
    assert not (await summary(request_for([], age=31), [])).stale
    assert (await summary(request_for([], age=61), [])).stale
    (invalid,) = (
        await summary(request_for([]), [dict(RATIO, name="SOL-", openPosition="Infinity")])
    ).cards
    assert invalid.metric_error == "无法从卡片名称识别两腿标的" and invalid.open_condition is None


async def test_t063_ws_freshness_layer2_bbo_overlay_and_holding_keepalive():
    """#T063: 验证 45s 增量 WS 鲜活、45s 底表+2s Layer 2 BBO 续命以及持仓卡 pin_coins/touch 保活。"""
    now = datetime.now(UTC)
    # 1) HL 增量 WS：received_age=2s 但盘口 45s 无跳价（upstream_timestamp），应正常实时且 quote_stale=False
    ws_pair = {
        "id": "ws-1",
        "name": "OPENAI-OAI",
        "type": "FR",
        "status": True,
        "buyEx": "gc-gate",
        "sellEx": "gc-hl",
        "bHlDex": "io",
        "regressionValue": "1",
        "rateMultiply": "1",
        "aExPosition": 1,
        "avgOpenAExPrice": 100,
        "bExPosition": 1,
        "avgOpenBExPrice": 106,
        "openPosition": "0.94",
        "closePosition": "0.96",
    }
    ws_rows = [
        market(
            "gate", 100.0, 100.1, base="OPENAI", age=2,
            quote_kind="book", funding_rate_pct=0.01, funding_interval_hours=8,
        ),
        MarketSnapshot(
            symbol="OAIUSDT",
            base="OAI",
            raw_symbol="io:OAI",
            dex="io",
            market_type="future",
            exchange="hyperliquid",
            bid=106.5,
            ask=106.6,
            quote_kind="book",
            funding_rate_pct=-0.004,
            funding_interval_hours=1,
            timestamp=now - timedelta(seconds=2),
            upstream_timestamp=now - timedelta(seconds=45),
        ),
    ]
    hl_pins_seen = []
    gate_pins_seen = []
    cex_touches_seen = []
    req_ws = request_for(ws_rows)
    req_ws.app.state.hyperliquid_bbo_stream = SimpleNamespace(
        pin_coins=lambda coins, replace=True, source="default": hl_pins_seen.append((list(coins), replace, source))
    )
    req_ws.app.state.gate_bbo_runtime = SimpleNamespace(
        pin_subscriptions=lambda pins, replace=True: gate_pins_seen.append((dict(pins), replace))
    )
    req_ws.app.state.astro_card_live_bbo = SimpleNamespace(
        touch=lambda targets, replace=True: cex_touches_seen.append((list(targets), replace))
    )
    ws_res = await summary(req_ws, [ws_pair])
    assert ws_res.stale is False
    (ws_card,) = ws_res.cards
    assert ws_card.metric_error == ""
    assert ws_card.quote_stale is False
    assert ws_card.quote_stale_age_s is None
    assert ws_card.dex_b == "io"
    assert ws_card.raw_symbol_b == "io:OAI"
    assert ws_card.open_spread_now is not None and ws_card.funding_diff is not None
    # 验证持仓保活：replace=False 不冲掉 Web 置顶
    assert hl_pins_seen == [(["io:OAI"], False, "astro")]
    assert gate_pins_seen == [({"spot": [], "future": []}, False)] or len(gate_pins_seen) == 1

    # 2) 底表 45s 陈旧，但 Layer 2 astro_card_live_bbo 提供 2s 鲜活报价 -> 正常实时投影且 quote_stale=False
    from app.services.astro_card_live_bbo import LiveBboQuote

    stale_base_rows = [
        market("binance", 99.0, 99.2, base="OPENAI", age=45, funding_rate_pct=0.005, funding_interval_hours=8),
        market("gate", 101.0, 101.2, base="OPENAI", age=1, quote_kind="book", funding_rate_pct=0.01, funding_interval_hours=8),
    ]
    req_l2 = request_for(stale_base_rows)
    live_quote = LiveBboQuote(
        bid=100.0,
        ask=100.1,
        bid_size=10.0,
        ask_size=10.0,
        upstream_timestamp=now - timedelta(seconds=2),
        fetched_at=now - timedelta(seconds=2),
        received_mono=time.monotonic() - 2.0,
    )
    req_l2.app.state.astro_card_live_bbo = SimpleNamespace(
        get_fresh=lambda ex, mt, raw: live_quote if (ex, mt, raw) == ("binance", "future", "OPENAI") else None,
        touch=lambda targets, replace=True: cex_touches_seen.append((list(targets), replace)),
    )
    l2_res = await summary(req_l2, [dict(FF, aExPosition=1, avgOpenAExPrice=99)])
    assert l2_res.stale is False
    (l2_card,) = l2_res.cards
    assert l2_card.metric_error == ""
    assert l2_card.quote_stale is False
    assert l2_card.open_spread_now == pytest.approx((101.0 - 100.1) / ((101.0 + 100.1) / 2) * 100, rel=1e-4)
    assert any(("binance", "future", "OPENAI") in t[0] and t[1] is False for t in cex_touches_seen)


async def test_fifty_cards_time_and_single_snapshot_read():
    # Distinct symbols and two routes per symbol exercise both lookup and reuse.
    pairs = [dict(FF, name=f"S{i // 2}", disableOpen=bool(i % 2)) for i in range(50)]
    rows = [market(ex, 99, 101, base=f"S{i}") for i in range(25) for ex in ("binance", "gate")]
    request = request_for(rows)
    started = time.perf_counter()
    result = await summary(request, pairs)
    duration = time.perf_counter() - started
    assert len(result.cards) == 50 and all(card.metric_error == "" for card in result.cards)
    request.app.state.snapshot_store.get_all_markets.assert_called_once()
    print(f"50 cards: {duration * 1000:.1f} ms")
    assert duration < 1


@pytest.mark.parametrize(("card_dex", "age", "expected_raw"), [
    ("", 0, None), (" MAIN ", 0, "ANTHROPIC"), ("io", 0, "xyz:ANTH"),
    ("io", 3600, None),
])
async def test_hl_matches_floating_panel_instrument_candidates(card_dex, age, expected_raw):
    # ANTHROPIC resolves to io on an unscoped instrument query. The main book
    # exists in the store but is absent from the page's returned candidates.
    pair = dict(FF, name="ANTHROPIC", buyEx="hl", aHlDex=card_dex)
    io = market("hyperliquid", 101, 102, age=age).model_copy(
        update={"dex": "io", "raw_symbol": "xyz:ANTH"}
    )
    request = request_for([market("hyperliquid", 90, 91), io, market("gate", 110, 111)])
    result = await _lookup_instrument(
        "ANTHROPICUSDT", request, card_dex.strip().lower() or None, include_astro_routes=False
    )
    candidates = [row for row in result.markets if row.exchange == "hyperliquid"]
    assert candidates
    requested = card_dex.strip().lower() or "main"
    # FloatingWatchPanel.astroMarket searches result.markets before exchanges.
    web_match = next((
        row for row in candidates
        if row.market_type == "future" and row.data_status == "live"
        and (row.dex or (row.raw_symbol.split(":", 1)[0] if ":" in row.raw_symbol else "main")).lower() == requested
    ), None)
    assert (web_match.raw_symbol if web_match else None) == expected_raw
    (card,) = (await summary(request, [pair])).cards
    expected_card_raw = "xyz:ANTH" if (card_dex == "io" and web_match is None) else expected_raw
    assert card.raw_symbol_a == expected_card_raw and card.dex_a == requested
    if web_match is None:
        assert card.open_spread_now is None and card.metric_error == "未找到 Hyperliquid 永续实时行情"
    else:
        assert card.open_spread_now is not None and card.metric_error == ""


async def test_card_lookup_exception_preserves_other_quotes():
    rows = [market(ex, 99, 101, base=base) for ex in ("gate", "binance") for base in ("BTC", "ETH")]
    request = request_for(rows)

    def annotate(row):
        if row.base == "BTC":
            raise ValueError("unreadable snapshot")
        return row

    request.app.state.market_validation = SimpleNamespace(annotate=annotate)
    result = await summary(request, [dict(FF, name="BTC", aExPosition=1), dict(FF, name="ETH")])
    bad, good = result.cards
    assert bad.name == "BTC" and bad.qty_a == 1 and bad.metric_error == "卡片数据格式异常"
    assert good.name == "ETH" and good.open_spread_now is not None and good.metric_error == ""


def test_infinity_close_sentinel_is_not_malformed():
    from app.services.mobile_summary import malformed
    assert malformed("Infinity") is False
    assert malformed(float("inf")) is False
    assert malformed("-Infinity") is False
    assert malformed("0.5") is False
    assert malformed(None) is False
    assert malformed("") is False
    assert malformed("abc") is True
    assert malformed("NaN") is True
    assert malformed(True) is True


async def test_t042_step_open_and_step_close_fr_and_sf_projection_and_safety():
    """#T042: 精确解析 FR/SF 梯度开清档位、推进仓位切换生效档位、保留原始字段与 fingerprint，并拦截 stepClose 安全平仓。"""
    from app.services.astro_card_core import check_safe_close_eligibility, config_fingerprint, normalize_astro_update_payload
    from app.services.astro_card_projection import project_web_astro_card
    from app.services.mobile_summary import market_lookup

    now = datetime.now(UTC)
    fr_step_pair = {
        "id": "jbfybcxBYY",
        "name": "OPENAI-OAI",
        "type": "FR",
        "status": True,
        "buyEx": "gc-gate",
        "sellEx": "hl",
        "openPosition": "0",
        "closePosition": "Infinity",
        "regressionValue": "1",
        "rateMultiply": "1",
        "maxTradeUSDT": 25000,
        "leverage": 3,
        "stepOpen": [
            {"position": 0.937608990506, "limit": 5000},
            {"position": 0.92, "limit": 10000},
            {"position": 0.90, "limit": 15000},
            {"position": 0.88, "limit": 25000},
        ],
        "stepClose": [
            {"position": 0.950743721044, "limit": 0},
        ],
        "aExPosition": 0,
        "bExPosition": 0,
    }
    rows = [
        market("gate", 100, 100.1, base="OPENAI"),
        market("hyperliquid", 94, 94.1, base="OAI"),
    ]
    req = request_for(rows)
    res_empty = await summary(req, [fr_step_pair])
    (mob_card,) = res_empty.cards
    assert mob_card.has_step_open is True and mob_card.has_step_close is True
    assert mob_card.open_condition == pytest.approx(6.44, abs=0.01)
    assert mob_card.close_condition == pytest.approx(5.05, abs=0.01)
    assert mob_card.step_open_limit_usdt == 5000.0
    assert mob_card.step_open_capped is False
    assert mob_card.open_auto is True and mob_card.close_auto is True
    assert mob_card.ratio_mode is True

    # Web 投影同步验证：保留原始占位值且不破坏 fingerprint / payload
    from app.models.settings import RiskSettings
    lookup = market_lookup(req, RiskSettings())
    web_card = project_web_astro_card(fr_step_pair, lookup, now=now, stale_after=120.0)
    assert web_card.has_step_open is True and web_card.has_step_close is True
    assert web_card.open_condition_pct == pytest.approx(6.44, abs=0.01)
    assert web_card.close_condition_pct == pytest.approx(5.05, abs=0.01)
    assert web_card.step_open_limit_usdt == 5000.0
    assert web_card.raw_open_position == "0"
    assert web_card.raw_close_position == "Infinity"
    assert web_card.config_fingerprint == config_fingerprint(fr_step_pair)
    normalized = normalize_astro_update_payload(fr_step_pair)
    assert normalized["stepOpen"] == fr_step_pair["stepOpen"]
    assert normalized["stepClose"] == fr_step_pair["stepClose"]

    # 持仓 7500U 单腿时自动推进到第 2 档 10000U
    holding_pair = dict(fr_step_pair, aExPosition=75, avgOpenAExPrice=100, bExPosition=75, avgOpenBExPrice=100)
    web_holding = project_web_astro_card(holding_pair, lookup, now=now, stale_after=120.0)
    assert web_holding.step_open_limit_usdt == 10000.0
    assert web_holding.step_open_tiers[1].is_active is True

    # safe_close 遇 stepClose 必须硬拦截，遇仅 stepOpen 允许继续
    ok_sc, code_sc, _msg, _imb = check_safe_close_eligibility(holding_pair)
    assert ok_sc is False and code_sc == "STEP_CLOSE_UNSUPPORTED"
    only_step_open = dict(holding_pair, stepClose=[])
    ok_so, _code_so, _msg_so, _imb_so = check_safe_close_eligibility(only_step_open)
    assert ok_so is True

    # SF/FF 梯度卡占位 "10" / "-10" 严禁误显 1000% / -1000%
    sf_step_pair = {
        "id": "nQPXmS6KVw",
        "name": "OPENAI",
        "type": "SF",
        "status": True,
        "buyEx": "bitget",
        "sellEx": "rh-lighter",
        "openPosition": "10",
        "closePosition": "-10",
        "maxTradeUSDT": 40000,
        "stepOpen": [{"position": 0.076, "limit": 20000}, {"position": 0.088, "limit": 40000}],
        "stepClose": [{"position": 0.0596, "limit": 0}],
        "aExPosition": 0,
        "bExPosition": 0,
    }
    web_sf = project_web_astro_card(sf_step_pair, lookup, now=now, stale_after=120.0)
    assert web_sf.open_condition_pct == pytest.approx(7.60, abs=0.01)
    assert web_sf.close_condition_pct == pytest.approx(5.96, abs=0.01)
    assert web_sf.step_open_limit_usdt == 20000.0
    assert web_sf.raw_open_position == "10"
    assert web_sf.raw_close_position == "-10"

    # 非梯度普通卡保持 100% 不变
    web_ff = project_web_astro_card(FF, lookup, now=now, stale_after=120.0)
    assert web_ff.has_step_open is False and web_ff.has_step_close is False
    assert web_ff.open_condition_pct == pytest.approx(0.30)
    assert web_ff.close_condition_pct == pytest.approx(-0.15)
    assert web_ff.step_open_limit_usdt is None

    # 红队复核修复：梯度卡 is_live_openable、L3 风险评估、IMMEDIATE_EXEC 与服务端 422 拦截
    from fastapi import HTTPException
    from app.models.mobile import CardParamsUpdate
    from app.models.web_astro_cards import WebAstroCardParamChangesInput
    from app.services.astro_card_core import evaluate_web_risk, is_live_openable, prepare_web_mutation
    from app.services.mobile_card_control import _prepare_params

    # 1) 空仓运行态 FR stepOpen 卡（占位 openPosition="0"）应判为可开仓，放大额度升 L3 且触发 IMMEDIATE_EXEC
    assert is_live_openable(fr_step_pair) is True
    assert is_live_openable(dict(fr_step_pair, disableOpen=True)) is False
    updated_scale, diff_scale, _w = prepare_web_mutation(
        fr_step_pair,
        "params",
        changes=WebAstroCardParamChangesInput(max_trade_usdt=30000),
        max_leverage=10,
    )
    proj_scale = web_card.model_copy(update={"open_spread_now": 7.0})
    risk_scale = evaluate_web_risk(
        fr_step_pair, updated_scale, proj_scale, "params", diff_scale, large_cap_usdt=50000.0
    )
    assert risk_scale.risk_level == "L3"
    assert "RUNNING_LOOSEN_OR_SCALE" in risk_scale.risk_flag_codes
    assert "IMMEDIATE_EXEC" in risk_scale.risk_flag_codes

    # 2) Web 与手机服务端写入口硬拒梯度侧阈值修改（422），但允许改杠杆/额度且不受占位 "0"/"0" 误拦
    with pytest.raises(HTTPException) as exc_open:
        prepare_web_mutation(fr_step_pair, "params", changes=WebAstroCardParamChangesInput(open_condition_pct=7.0), max_leverage=10)
    assert exc_open.value.status_code == 422
    with pytest.raises(HTTPException) as exc_close:
        prepare_web_mutation(fr_step_pair, "params", changes=WebAstroCardParamChangesInput(close_condition_pct=4.0), max_leverage=10)
    assert exc_close.value.status_code == 422

    # 仅启用 stepOpen 时，修改 close_condition_pct >= 生效梯档开仓值（6.44%）必须拦截（422）
    only_step_open_empty = dict(fr_step_pair, stepClose=[], closePosition="0.04")
    with pytest.raises(HTTPException) as exc_inv:
        prepare_web_mutation(only_step_open_empty, "params", changes=WebAstroCardParamChangesInput(close_condition_pct=6.5), max_leverage=10)
    assert exc_inv.value.status_code == 422

    # 手机端 _prepare_params 同步拦截梯度侧阈值修改并放行非占位字段（如杠杆）
    mob_cur = {"open_condition_pct": 0.0, "close_condition_pct": 0.0, "leverage": 3}
    with pytest.raises(HTTPException) as exc_mob_open:
        _prepare_params(
            fr_step_pair,
            mob_cur,
            CardParamsUpdate(card_id="jbfybcxBYY", changes={"open_condition_pct": 7.0}, expected={"open_condition_pct": 0.0}),
            10,
        )
    assert exc_mob_open.value.status_code == 422
    with pytest.raises(HTTPException) as exc_mob_close:
        _prepare_params(
            fr_step_pair,
            mob_cur,
            CardParamsUpdate(card_id="jbfybcxBYY", changes={"close_condition_pct": 4.0}, expected={"close_condition_pct": 0.0}),
            10,
        )
    assert exc_mob_close.value.status_code == 422
    updated_mob, changed_mob = _prepare_params(
        dict(fr_step_pair, leverage=2),
        {"open_condition_pct": 0.0, "close_condition_pct": 0.0, "leverage": 2},
        CardParamsUpdate(card_id="jbfybcxBYY", changes={"leverage": 3}, expected={"leverage": 2}),
        10,
    )
    assert changed_mob == ["leverage"] and updated_mob["leverage"] == "3"

    # 3) 仅启用 stepOpen 卡执行 safe_close（逆向止损 target_close_pct >= stepOpen）不应被 422 误拦；
    #    但平仓后经开关重新解除 disableOpen 进入可开仓态时，若 stepOpen <= closePosition 必须抛 422 防开平循环
    from app.models.web_astro_cards import WebAstroCardToggleInput
    sc_updated, _sc_diff, _sc_w = prepare_web_mutation(
        only_step_open_empty,
        "safe_close",
        target_close_pct=8.0,
        max_leverage=10,
    )
    assert sc_updated["disableOpen"] is True
    with pytest.raises(HTTPException) as exc_reopen:
        prepare_web_mutation(
            sc_updated,
            "control",
            toggle=WebAstroCardToggleInput(field="disableOpen", value=False),
            max_leverage=10,
        )
    assert exc_reopen.value.status_code == 422

    # 4) 旧版 APP 携带投影后的 expected=6.44 提交 update_params 时，必须前置返回 422（绝不能先撞 409 CAS 死循环）
    from contextlib import asynccontextmanager
    from types import SimpleNamespace
    from app.models.mobile import CardControlUpdate
    from app.services.mobile_card_control import MobileCardControl

    ctrl = MobileCardControl(None, SimpleNamespace(settings=SimpleNamespace(mobile_max_leverage=10)))
    fake_client = SimpleNamespace(update_pair=None)

    @asynccontextmanager
    async def _fake_lock(_session, _change, active_pair):
        yield fake_client, active_pair, "stub"

    ctrl._locked_card = lambda s, c: _fake_lock(s, c, fr_step_pair)
    with pytest.raises(HTTPException) as exc_old_app:
        await ctrl.update_params(
            req,
            "sess",
            CardParamsUpdate(card_id="jbfybcxBYY", changes={"open_condition_pct": 7.0}, expected={"open_condition_pct": 6.44}),
        )
    assert exc_old_app.value.status_code == 422

    ctrl._locked_card = lambda s, c: _fake_lock(s, c, sc_updated)
    with pytest.raises(HTTPException) as exc_mob_reopen:
        await ctrl.control(
            "sess",
            CardControlUpdate(card_id="jbfybcxBYY", field="disable_open", value=False, expected=True),
        )
    assert exc_mob_reopen.value.status_code == 422
