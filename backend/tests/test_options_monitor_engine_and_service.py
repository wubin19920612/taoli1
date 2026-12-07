"""期权雷达二期 M3 纯函数评估引擎与后台监控服务全离线单元测试。"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from app.db.database import connect_database
from app.db.options_monitor_repo import (
    OPTIONS_MONITOR_DB_CACHE_SIZE_KIB,
    OptionsMonitorRateLimitError,
    OptionsMonitorRepository,
)
from app.db.schema import initialize_schema
from app.models.options_arb import PerpLegSummary
from app.models.options_monitor import (
    OptionsAlertRuleCreate,
    OptionsAlertRuleRecord,
    OptionsMonitorSettings,
    OptionsPositionCloseRequest,
    OptionsPositionCreate,
    OptionsPositionRecord,
    OptionsPositionUpdate,
)
from app.models.options_put import ChainSnapshot, D, Instrument, Quote
from app.services.options.monitor_engine import (
    DAY_MS,
    HOUR_MS,
    advance_obs_watermark,
    evaluate_position_market_triggers,
    evaluate_rule,
    parse_obs_timestamps,
    plan_fetch_requirements,
    plan_position_expiry_action,
    valuate_position,
    valuate_position_with_exact,
)
from app.services.options.monitor_service import (
    MONITOR_TASK_NAME,
    OptionsRadarMonitor,
    _is_definitive_non_delivery_error,
)
from app.services.options.providers.volatility import (
    DvolCandle,
    SpotCandle,
    VolatilityBenchmarkSnapshot,
)

UTC8 = timezone(timedelta(hours=8))
# 2026-06-15 10:00:00 UTC+8（非静默时段）
BASE_NOW_MS = int(datetime(2026, 6, 15, 10, 0, tzinfo=UTC8).timestamp() * 1000)
_D_ONE = D(1)
_D_SPOT = D(80000)
_D_STRIKE = D(75000)
_D_BID = D(1500)
_D_ASK = D(1540)
_D_NBID = D("0.039")
_D_NASK = D("0.04")
_D_OKX_UNIT = D("0.01")


def _utc8_ms(year: int, month: int, day: int, hour: int, minute: int = 0) -> int:
    return int(datetime(year, month, day, hour, minute, tzinfo=UTC8).timestamp() * 1000)


async def _open_repo() -> tuple[OptionsMonitorRepository, Any]:
    conn = await connect_database(":memory:", cache_size_kib=OPTIONS_MONITOR_DB_CACHE_SIZE_KIB)
    await initialize_schema(conn)
    return OptionsMonitorRepository(conn), conn


def _make_inst(
    *,
    symbol: str,
    side: str = "PUT",
    expiry_ms: int,
    strike: Decimal,
    unit: Decimal = _D_ONE,
    settlement_type: str = "linear",
    underlying: str = "BTC",
) -> Instrument:
    if settlement_type == "inverse":
        settle_ccy = underlying
        quote_ccy = underlying
        native_tick = D("0.0005")
    else:
        settle_ccy = "USDT"
        quote_ccy = "USDT"
        native_tick = None
    return Instrument(
        symbol=symbol,
        side=side,  # type: ignore[arg-type]
        expiry_ms=expiry_ms,
        strike=strike,
        unit=unit,
        min_qty=D("0.01"),
        max_qty=D(1000),
        step_size=D("0.01"),
        tick_size=D("5"),
        settlement_type=settlement_type,  # type: ignore[arg-type]
        settle_currency=settle_ccy,
        quote_currency=quote_ccy,
        native_tick_size=native_tick,
    )


def _make_bn_put_chain(
    *,
    now_ms: int = BASE_NOW_MS,
    as_of_ms: int | None = None,
    spot: Decimal = _D_SPOT,
    strike: Decimal = _D_STRIKE,
    bid: Decimal = _D_BID,
    ask: Decimal = _D_ASK,
    delta: float = -0.22,
    expiry_ms: int | None = None,
    symbol: str = "BTC-260630-75000-P",
    mark_iv: float = 0.65,
) -> ChainSnapshot:
    exp = expiry_ms if expiry_ms is not None else now_ms + 15 * DAY_MS
    inst = _make_inst(symbol=symbol, side="PUT", expiry_ms=exp, strike=strike, unit=D(1))
    quote = Quote(
        instrument=inst,
        bid=bid,
        ask=ask,
        mark=(bid + ask) / D(2),
        mark_iv=mark_iv,
        bid_iv=mark_iv,
        ask_iv=mark_iv,
        delta=delta,
        volume=120.0,
        open_interest=500.0,
    )
    return ChainSnapshot(
        exchange="binance",
        underlying="BTC",
        as_of_ms=as_of_ms if as_of_ms is not None else now_ms,
        index_price=spot,
        index_time_ms=as_of_ms if as_of_ms is not None else now_ms,
        quotes=(quote,),
    )


def _make_okx_inverse_chain(
    *,
    now_ms: int = BASE_NOW_MS,
    as_of_ms: int | None = None,
    spot: Decimal = _D_SPOT,
    strike: Decimal = _D_STRIKE,
    side: str = "PUT",
    native_bid: Decimal = _D_NBID,
    native_ask: Decimal = _D_NASK,
    usd_bid: Decimal | None = None,
    usd_ask: Decimal | None = None,
    delta: float = -0.25,
    expiry_ms: int | None = None,
    symbol: str = "BTC-USD-260630-75000-P",
    unit: Decimal = _D_OKX_UNIT,
    mark_iv: float = 0.68,
) -> ChainSnapshot:
    exp = expiry_ms if expiry_ms is not None else now_ms + 15 * DAY_MS
    inst = _make_inst(
        symbol=symbol,
        side=side,
        expiry_ms=exp,
        strike=strike,
        unit=unit,
        settlement_type="inverse",
        underlying="BTC",
    )
    quote = Quote(
        instrument=inst,
        bid=usd_bid if usd_bid is not None else native_bid * spot,
        ask=usd_ask if usd_ask is not None else native_ask * spot,
        mark=((native_bid + native_ask) / D(2)) * spot,
        native_bid=native_bid,
        native_ask=native_ask,
        native_mark=(native_bid + native_ask) / D(2),
        mark_iv=mark_iv,
        bid_iv=mark_iv,
        ask_iv=mark_iv,
        delta=delta,
        volume=80.0,
        open_interest=400.0,
    )
    return ChainSnapshot(
        exchange="okx",
        underlying="BTC",
        as_of_ms=as_of_ms if as_of_ms is not None else now_ms,
        index_price=spot,
        index_time_ms=as_of_ms if as_of_ms is not None else now_ms,
        quotes=(quote,),
    )


def _make_regime_inputs(
    *,
    now_ms: int = BASE_NOW_MS,
    spot: Decimal = _D_SPOT,
    yesterday_close: Decimal = _D_SPOT,
    dvol_now: float = 0.85,
    bn_iv_7d: float = 0.80,
    bn_iv_30d: float = 0.82,
    as_of_ms: int | None = None,
) -> tuple[VolatilityBenchmarkSnapshot, ChainSnapshot]:
    """构造完整的波动率基准（连续 35 日低波动现货日 K + 30 日 DVOL 历史）与双期限链快照。"""
    ts = as_of_ms if as_of_ms is not None else now_ms
    today_utc_start = (now_ms // DAY_MS) * DAY_MS
    spot_candles: list[SpotCandle] = []
    # 生成连续 35 天微幅波动日线（RV30 约 15%~20%，远低于 DVOL 85%）
    for i in range(35, 0, -1):
        open_ms = today_utc_start - i * DAY_MS
        close_ms = open_ms + DAY_MS - 1
        if i == 1:
            close_px = yesterday_close
        else:
            factor = D("1.005") if i % 2 == 0 else D("0.995")
            close_px = (yesterday_close * factor).quantize(D("0.01"))
        open_px = close_px
        high_px = close_px * D("1.008")
        low_px = close_px * D("0.992")
        spot_candles.append(
            SpotCandle(
                open_time_ms=open_ms,
                close_time_ms=close_ms,
                open=open_px,
                high=high_px,
                low=low_px,
                close=close_px,
            )
        )

    dvol_daily: list[DvolCandle] = []
    for i in range(30, 0, -1):
        day_ts = today_utc_start - i * DAY_MS
        val = 0.40 + (30 - i) * 0.015  # 范围 0.40 ~ 0.835
        dvol_daily.append(DvolCandle(ts_ms=day_ts, open=val, high=val + 0.01, low=val - 0.01, close=val))

    benchmark = VolatilityBenchmarkSnapshot(
        underlying="BTC",
        as_of_ms=ts,
        spot_candles=tuple(spot_candles),
        dvol_daily=tuple(dvol_daily),
        dvol_latest=dvol_now,
        dvol_latest_ms=ts - 10_000,
        deribit_hv_15d=0.20,
        deribit_summaries=(),
    )

    exp_7d = now_ms + 7 * DAY_MS
    exp_30d = now_ms + 30 * DAY_MS
    q7 = Quote(
        instrument=_make_inst(symbol="BTC-7D-80000-P", side="PUT", expiry_ms=exp_7d, strike=spot),
        bid=D(1200),
        ask=D(1250),
        mark=D(1225),
        mark_iv=bn_iv_7d,
        delta=-0.5,
    )
    q30 = Quote(
        instrument=_make_inst(symbol="BTC-30D-80000-P", side="PUT", expiry_ms=exp_30d, strike=spot),
        bid=D(2400),
        ask=D(2460),
        mark=D(2430),
        mark_iv=bn_iv_30d,
        delta=-0.5,
    )
    bn_chain = ChainSnapshot(
        exchange="binance",
        underlying="BTC",
        as_of_ms=ts,
        index_price=spot,
        index_time_ms=ts,
        quotes=(q7, q30),
    )
    return benchmark, bn_chain


class FakePutService:
    """可控单飞期权链 Mock，记录所有上游外呼次数并支持异步回调/挂起。"""

    def __init__(self) -> None:
        self.calls: list[tuple[str, str, bool]] = []
        self.chains: dict[tuple[str, str], tuple[ChainSnapshot, bool]] = {}
        self.errors: dict[tuple[str, str], Exception] = {}
        self.hook: Any = None

    async def get_chain(
        self, exchange: str, underlying: str, *, force: bool = False
    ) -> tuple[ChainSnapshot, bool]:
        key = (exchange.lower(), underlying.upper())
        self.calls.append((key[0], key[1], force))
        if self.hook is not None:
            res = self.hook(key[0], key[1], force)
            if asyncio.iscoroutine(res):
                await res
        if key in self.errors:
            raise self.errors[key]
        if key not in self.chains:
            raise RuntimeError(f"missing chain {key}")
        return self.chains[key]


class FakeBenchmarkProvider:
    def __init__(self) -> None:
        self.calls: list[str] = []
        self.snapshots: dict[str, tuple[VolatilityBenchmarkSnapshot, bool]] = {}

    async def fetch_benchmark(
        self, underlying: str, *, force: bool = False
    ) -> tuple[VolatilityBenchmarkSnapshot, bool]:
        sym = underlying.upper()
        self.calls.append(sym)
        if sym not in self.snapshots:
            raise RuntimeError(f"missing benchmark {sym}")
        return self.snapshots[sym]


class FakePerpProvider:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str]] = []
        self.perps: dict[tuple[str, str], tuple[PerpLegSummary, bool, tuple[str, ...]]] = {}

    async def fetch_perp(
        self, exchange: str, underlying: str, *, force: bool = False
    ) -> tuple[PerpLegSummary, bool, tuple[str, ...]]:
        key = (exchange.lower(), underlying.upper())
        self.calls.append(key)
        if key not in self.perps:
            raise RuntimeError(f"missing perp {key}")
        return self.perps[key]


class FakeRadarService:
    def __init__(self) -> None:
        self.benchmark_provider = FakeBenchmarkProvider()
        self.perp_provider = FakePerpProvider()


class FakeFeishuNotifier:
    """离线飞书 Mock，精确记录文本、record_mobile、kind、symbol、level 并支持注入异常/延迟。"""

    def __init__(self) -> None:
        self.sent: list[dict[str, Any]] = []
        self.error: Exception | None = None
        self.delay_seconds: float = 0.0

    async def send_text(
        self,
        text: str,
        *,
        record_mobile: bool = True,
        kind: str | None = None,
        symbol: str | None = None,
        level: str = "normal",
    ) -> None:
        if self.delay_seconds > 0:
            await asyncio.sleep(self.delay_seconds)
        if self.error is not None:
            raise self.error
        self.sent.append(
            {
                "text": text,
                "record_mobile": record_mobile,
                "kind": kind,
                "symbol": symbol,
                "level": level,
            }
        )


def _pos_record(**overrides: Any) -> OptionsPositionRecord:
    base: dict[str, Any] = {
        "id": "pos1",
        "status": "open",
        "exchange": "binance",
        "underlying": "BTC",
        "symbol": "BTC-260630-75000-P",
        "side": "PUT",
        "position_side": "short",
        "strike": D(75000),
        "expiry_ms": BASE_NOW_MS + 15 * DAY_MS,
        "unit": D(1),
        "settlement_type": "linear",
        "contract_verified": True,
        "quantity_contracts": D(1),
        "entry_price_usd": D(1500),
        "entry_native_price": None,
        "entry_fee_amount": D(0),
        "entry_fee_currency": "USDT",
        "opened_at_ms": BASE_NOW_MS - DAY_MS,
        "alerts_enabled": True,
        "alerts_config_corrupted": False,
        "cooldown_minutes": 120,
        "remind_dte_hours": [24, 4],
        "dte_notified_hours": [],
        "take_profit_pct": D(50),
        "stop_loss_pct": D(100),
        "itm_alert_buffer_pct": D(3),
        "max_abs_delta_alert": 0.45,
        "revision": 1,
        "created_at_ms": BASE_NOW_MS - DAY_MS,
        "updated_at_ms": BASE_NOW_MS - DAY_MS,
    }
    base.update(overrides)
    return OptionsPositionRecord.model_validate(base)


def _rule_record(
    *,
    rule_id: str = "r1",
    name: str = "测试规则",
    rule_type: str = "sell_put",
    enabled: bool = True,
    exchange: str = "binance",
    underlying: str = "BTC",
    params: dict[str, Any] | None = None,
    confirm_hits: int = 1,
    cooldown_minutes: int = 60,
) -> OptionsAlertRuleRecord:
    return OptionsAlertRuleRecord.model_validate(
        {
            "id": rule_id,
            "name": name,
            "rule_type": rule_type,
            "enabled": enabled,
            "exchange": exchange,
            "underlying": underlying,
            "params": params if params is not None else {},
            "cooldown_minutes": cooldown_minutes,
            "confirm_hits": confirm_hits,
            "revision": 1,
            "created_at_ms": BASE_NOW_MS - DAY_MS,
            "updated_at_ms": BASE_NOW_MS - DAY_MS,
        }
    )


# ======================================================================
# 一、依赖规划与纯函数评估引擎测试
# ======================================================================


def test_plan_fetch_requirements_minimal_and_pure_expiry_zero_fetch() -> None:
    """验证最小依赖规划：纯到期提醒持仓、未核验合约与停用规则均不要求拉链。"""
    rules = [
        _rule_record(
            rule_id="r_disabled",
            rule_type="sell_put",
            enabled=False,
            exchange="okx",
            underlying="ETH",
        ),
        _rule_record(
            rule_id="r_parity",
            rule_type="arb_parity",
            enabled=True,
            exchange="binance",
            underlying="BTC",
            params={"min_basis_net_apr_pct": 5},
        ),
        _rule_record(
            rule_id="r_regime",
            rule_type="regime_shift",
            enabled=True,
            exchange="both",
            underlying="ETH",
            params={"target_regimes": ["rich"]},
        ),
    ]
    positions = [
        # 纯到期提醒持仓（四个行情阈值皆 None）：绝不拉链
        _pos_record(
            id="p_expiry_only",
            exchange="okx",
            underlying="BTC",
            settlement_type="inverse",
            take_profit_pct=None,
            stop_loss_pct=None,
            itm_alert_buffer_pct=None,
            max_abs_delta_alert=None,
        ),
        # 未核验合约（即使设置了止盈止损）：绝不拉链
        _pos_record(
            id="p_unverified",
            exchange="okx",
            underlying="BTC",
            settlement_type="inverse",
            contract_verified=False,
            take_profit_pct=D(50),
            stop_loss_pct=D(80),
        ),
        # 配置损坏或关闭提醒的持仓：绝不拉链
        _pos_record(
            id="p_corrupted",
            exchange="okx",
            underlying="BTC",
            settlement_type="inverse",
            alerts_config_corrupted=True,
        ),
    ]

    reqs = plan_fetch_requirements(rules, positions)
    assert reqs.chains == {("binance", "BTC"), ("binance", "ETH"), ("okx", "ETH")}
    assert reqs.benchmarks == {"ETH"}
    assert reqs.perps == {("binance", "BTC")}
    assert ("okx", "BTC") not in reqs.chains

    # 纯到期持仓单独规划必须完全为空
    pure_reqs = plan_fetch_requirements([], [positions[0], positions[1]])
    assert pure_reqs.is_empty


def test_mandatory_1_okx_inverse_native_profit_vs_historical_usd_loss_no_false_stop_loss() -> None:
    """必测 #1：OKX 反向双口径符号相反时严格以原币盈利核算，绝不误触发止损；缺原币入场价停用价格提醒。"""
    # 卖出 OKX 期权原币 0.05 BTC @ $60,000（entry_price_usd=3000），
    # 现买回 0.04 BTC @ $80,000（ask=3200，历史美元现金流亏 -$200，但原币净赚 +0.01 BTC = +20%）
    pos = _pos_record(
        id="okx_inv_1",
        exchange="okx",
        underlying="BTC",
        symbol="BTC-USD-260630-75000-P",
        side="PUT",
        position_side="short",
        strike=D(75000),
        unit=D(1),
        settlement_type="inverse",
        contract_verified=True,
        quantity_contracts=D(1),
        entry_price_usd=D(3000),
        entry_native_price=D("0.05"),
        entry_fee_amount=D(0),
        entry_fee_currency="BTC",
        take_profit_pct=D(15),
        stop_loss_pct=D(5),  # 若误按美元亏 -$200 (-6.67%) 核算就会误触止损！
        itm_alert_buffer_pct=None,
        max_abs_delta_alert=None,
    )
    chain = _make_okx_inverse_chain(
        spot=D(80000),
        strike=D(75000),
        native_bid=D("0.039"),
        native_ask=D("0.04"),
        unit=D(1),
    )

    val = valuate_position(pos, chain=chain, chain_stale=False, now_ms=BASE_NOW_MS)
    assert val.quote_available is True
    assert val.valuation_basis == "ask_l1_depth_unknown"
    assert val.pnl_basis_currency == "BTC"
    assert val.unrealized_pnl_native == D("0.01")
    assert val.unrealized_pnl_usd == D("800")
    assert val.pnl_pct == pytest.approx(20.0, rel=1e-9)
    assert any("按当前指数折算" in w for w in val.warnings)

    triggers = evaluate_position_market_triggers(pos, val, chain_as_of_ms=chain.as_of_ms)
    kinds = {t.trigger_kind for t in triggers}
    assert "stop_loss" not in kinds
    assert "take_profit" in kinds
    assert "占入场权利金" in triggers[0].message_text

    # 补充：entry_native_price=None 时必须停用价格止盈/止损并输出清晰中文告警
    pos_missing_native = pos.model_copy(update={"entry_native_price": None})
    val_unknown = valuate_position(
        pos_missing_native, chain=chain, chain_stale=False, now_ms=BASE_NOW_MS
    )
    assert val_unknown.pnl_basis_currency == "unknown"
    assert val_unknown.unrealized_pnl_native is None
    assert val_unknown.pnl_pct is None
    assert any("原币成本未知" in w for w in val_unknown.warnings)
    assert (
        evaluate_position_market_triggers(
            pos_missing_native, val_unknown, chain_as_of_ms=chain.as_of_ms
        )
        == []
    )


def test_valuation_itm_three_state_boundaries_and_quote_guards() -> None:
    """校验 Put/Call 实值三态精确边界（S==K 为 at_strike）、缺盘口/倒挂禁用 mark/last 及未核验禁发。"""
    put_pos = _pos_record(
        side="PUT",
        strike=D(80000),
        itm_alert_buffer_pct=D(3),
        take_profit_pct=None,
        stop_loss_pct=None,
        max_abs_delta_alert=None,
    )
    for spot, expected_status, expected_sev in (
        (D(79000), "itm", "critical"),
        (D(80000), "at_strike", "warn"),
        (D(82400), "near_strike", "warn"),  # 正好 +3.0% 边界
        (D(82500), "otm", None),
    ):
        chain = _make_bn_put_chain(spot=spot, strike=D(80000))
        val = valuate_position(put_pos, chain=chain, chain_stale=False, now_ms=BASE_NOW_MS)
        assert val.itm_status == expected_status
        triggers = evaluate_position_market_triggers(put_pos, val, chain_as_of_ms=chain.as_of_ms)
        if expected_sev is None:
            assert triggers == []
        else:
            assert len(triggers) == 1
            assert triggers[0].trigger_kind == "itm_risk"
            assert triggers[0].severity == expected_sev

    call_pos = _pos_record(
        symbol="BTC-260630-80000-C",
        side="CALL",
        strike=D(80000),
        itm_alert_buffer_pct=D(2),
        take_profit_pct=None,
        stop_loss_pct=None,
        max_abs_delta_alert=None,
    )
    for spot, expected_status in (
        (D(81000), "itm"),
        (D(80000), "at_strike"),
        (D(78400), "near_strike"),  # 正好 +2.0% 边界
        (D(78000), "otm"),
    ):
        chain = ChainSnapshot(
            exchange="binance",
            underlying="BTC",
            as_of_ms=BASE_NOW_MS,
            index_price=spot,
            index_time_ms=BASE_NOW_MS,
            quotes=(
                Quote(
                    instrument=_make_inst(
                        symbol="BTC-260630-80000-C",
                        side="CALL",
                        expiry_ms=BASE_NOW_MS + 15 * DAY_MS,
                        strike=D(80000),
                    ),
                    bid=D(1200),
                    ask=D(1250),
                    delta=0.4,
                ),
            ),
        )
        val = valuate_position(call_pos, chain=chain, chain_stale=False, now_ms=BASE_NOW_MS)
        assert val.itm_status == expected_status

    # 盘口倒挂（bid > ask）或仅有 mark/last 绝不能替代可成交价，但新鲜 spot 仍能触发 itm_risk
    crossed_chain = ChainSnapshot(
        exchange="binance",
        underlying="BTC",
        as_of_ms=BASE_NOW_MS,
        index_price=D(79000),
        index_time_ms=BASE_NOW_MS,
        quotes=(
            Quote(
                instrument=_make_inst(
                    symbol="BTC-260630-75000-P",
                    side="PUT",
                    expiry_ms=BASE_NOW_MS + 15 * DAY_MS,
                    strike=D(80000),
                ),
                bid=D(2000),
                ask=D(1800),
                mark=D(1900),
                last=D(1900),
                delta=-0.6,
            ),
        ),
    )
    pos_both = put_pos.model_copy(update={"stop_loss_pct": D(10)})
    val_crossed = valuate_position(
        pos_both, chain=crossed_chain, chain_stale=False, now_ms=BASE_NOW_MS
    )
    assert val_crossed.quote_available is False
    assert val_crossed.valuation_basis == "unavailable"
    assert val_crossed.close_price_usd is None
    assert val_crossed.pnl_pct is None
    triggers_crossed = evaluate_position_market_triggers(
        pos_both, val_crossed, chain_as_of_ms=crossed_chain.as_of_ms
    )
    assert [t.trigger_kind for t in triggers_crossed] == ["itm_risk"]

    # 未核验合约绝不触发价格止损或实值告警
    unverified_pos = pos_both.model_copy(update={"contract_verified": False})
    assert (
        evaluate_position_market_triggers(
            unverified_pos, val_crossed, chain_as_of_ms=crossed_chain.as_of_ms
        )
        == []
    )


def test_valuation_l1_depth_warning_and_okx_usd_deviation_guard() -> None:
    """校验可选一档挂单量不足时的滑点提示，以及 OKX 反向原始 USD 偏差 >5% 拒绝估值。"""
    pos = _pos_record(quantity_contracts=D(5))
    inst = _make_inst(
        symbol=pos.symbol,
        side="PUT",
        expiry_ms=BASE_NOW_MS + 15 * DAY_MS,
        strike=D(75000),
    )
    thin_quote = SimpleNamespace(
        instrument=inst,
        bid=D(1400),
        ask=D(1450),
        delta=-0.2,
        ask_size=D(2),
    )
    chain = SimpleNamespace(
        exchange="binance",
        underlying="BTC",
        as_of_ms=BASE_NOW_MS,
        index_price=D(80000),
        quotes=(thin_quote,),
    )
    val = valuate_position(pos, chain=chain, chain_stale=False, now_ms=BASE_NOW_MS)  # type: ignore[arg-type]
    assert val.quote_available is True
    assert any("滑点" in w for w in val.warnings)

    # OKX USD 报价相对 native * spot 偏差超 5% -> 不可用
    okx_pos = _pos_record(
        exchange="okx",
        symbol="BTC-USD-260630-75000-P",
        settlement_type="inverse",
        entry_native_price=D("0.05"),
        entry_fee_currency="BTC",
    )
    bad_okx_chain = _make_okx_inverse_chain(
        spot=D(80000),
        native_bid=D("0.039"),
        native_ask=D("0.04"),
        usd_ask=D("3800"),  # 理论 3200，偏差 +18.75% > 5%
    )
    val_bad = valuate_position(
        okx_pos, chain=bad_okx_chain, chain_stale=False, now_ms=BASE_NOW_MS
    )
    assert val_bad.quote_available is False
    assert val_bad.valuation_basis == "unavailable"


def test_evaluate_all_six_rule_types_and_guardrails() -> None:
    """全覆盖 6 类监控规则：regime_shift 门禁、sell_put、sell_call、arb_cross、arb_parity、arb_calendar。"""
    # 1. regime_shift：正常偏贵命中 + trigger_on_change_only + 日内暴跌防误导门禁阻断偏卖误发
    bench, bn_chain = _make_regime_inputs(spot=D(80000), yesterday_close=D(80000), dvol_now=0.85)
    regime_rule = _rule_record(
        rule_type="regime_shift",
        exchange="both",
        underlying="BTC",
        params={"target_regimes": ["rich", "extreme_rich"], "trigger_on_change_only": True},
    )
    out_ok = evaluate_rule(
        regime_rule,
        chains={("binance", "BTC"): (bn_chain, False)},
        benchmarks={"BTC": (bench, False)},
        perps={},
        now_ms=BASE_NOW_MS,
    )
    assert out_ok.matched is True
    assert out_ok.obs_key != ""
    # 同 digest 下 trigger_on_change_only 不再命中
    out_same = evaluate_rule(
        regime_rule,
        chains={("binance", "BTC"): (bn_chain, False)},
        benchmarks={"BTC": (bench, False)},
        perps={},
        now_ms=BASE_NOW_MS,
        last_digest=out_ok.digest,
    )
    assert out_same.matched is False

    # 日内暴跌 -8% 触发 intraday_shock -> strategy_bias=="neutral" -> 绝不匹配 rich/extreme_rich！
    bench_shock, bn_shock = _make_regime_inputs(
        spot=D(73600), yesterday_close=D(80000), dvol_now=0.85
    )
    out_shock = evaluate_rule(
        regime_rule,
        chains={("binance", "BTC"): (bn_shock, False)},
        benchmarks={"BTC": (bench_shock, False)},
        perps={},
        now_ms=BASE_NOW_MS,
    )
    assert out_shock.matched is False

    # 2. sell_put：命中高净年化 & 陈旧快照归零跳过
    sp_rule = _rule_record(
        rule_type="sell_put",
        exchange="binance",
        underlying="BTC",
        params={"min_net_apr_pct": 15, "capital_usdt": 100000},
    )
    sp_chain = _make_bn_put_chain(bid=D(2000), ask=D(2050), delta=-0.22)
    out_sp = evaluate_rule(
        sp_rule,
        chains={("binance", "BTC"): (sp_chain, False)},
        benchmarks={},
        perps={},
        now_ms=BASE_NOW_MS,
    )
    assert out_sp.matched is True
    assert out_sp.trigger_kind == "sell_put"
    assert len(out_sp.message_text) <= 1800

    stale_sp_chain = _make_bn_put_chain(as_of_ms=BASE_NOW_MS - 31_000)
    out_sp_stale = evaluate_rule(
        sp_rule,
        chains={("binance", "BTC"): (stale_sp_chain, False)},
        benchmarks={},
        perps={},
        now_ms=BASE_NOW_MS,
    )
    assert out_sp_stale.matched is False
    assert out_sp_stale.obs_key == ""
    assert out_sp_stale.skip_reason is not None

    # 3. sell_call
    call_exp = BASE_NOW_MS + 15 * DAY_MS
    call_chain = ChainSnapshot(
        exchange="binance",
        underlying="BTC",
        as_of_ms=BASE_NOW_MS,
        index_price=D(80000),
        index_time_ms=BASE_NOW_MS,
        quotes=(
            Quote(
                instrument=_make_inst(
                    symbol="BTC-260630-86000-C",
                    side="CALL",
                    expiry_ms=call_exp,
                    strike=D(86000),
                ),
                bid=D(1800),
                ask=D(1840),
                mark=D(1820),
                mark_iv=0.62,
                delta=0.25,
                volume=50.0,
                open_interest=200.0,
            ),
        ),
    )
    sc_rule = _rule_record(
        rule_type="sell_call",
        exchange="binance",
        underlying="BTC",
        params={"min_net_apr_pct": 12, "holding_coin_qty": 1},
    )
    out_sc = evaluate_rule(
        sc_rule,
        chains={("binance", "BTC"): (call_chain, False)},
        benchmarks={},
        perps={},
        now_ms=BASE_NOW_MS,
    )
    assert out_sc.matched is True
    assert out_sc.trigger_kind == "sell_call"

    # 4. arb_cross：同合约跨所套利（卖 Binance Bid 2400 / 买 OKX Ask 2000）
    exp_arb = BASE_NOW_MS + 15 * DAY_MS
    bn_cross = _make_bn_put_chain(
        expiry_ms=exp_arb, strike=D(75000), bid=D(2400), ask=D(2440), delta=-0.25
    )
    okx_cross = _make_okx_inverse_chain(
        expiry_ms=exp_arb,
        strike=D(75000),
        spot=D(80000),
        native_bid=D("0.0245"),
        native_ask=D("0.0250"),  # USD 2000
        delta=-0.25,
    )
    cross_rule = _rule_record(
        rule_type="arb_cross",
        exchange="both",
        underlying="BTC",
        params={"direction": "sell_binance_buy_okx", "min_spot_hedged_edge_usd": 50},
    )
    out_cross = evaluate_rule(
        cross_rule,
        chains={
            ("binance", "BTC"): (bn_cross, False),
            ("okx", "BTC"): (okx_cross, False),
        },
        benchmarks={},
        perps={},
        now_ms=BASE_NOW_MS,
    )
    assert out_cross.matched is True
    assert out_cross.trigger_kind == "arb_cross"

    # 方向不匹配时绝不触发
    cross_wrong_dir = _rule_record(
        rule_type="arb_cross",
        exchange="both",
        underlying="BTC",
        params={"direction": "sell_okx_buy_binance", "min_spot_hedged_edge_usd": 50},
    )
    assert (
        evaluate_rule(
            cross_wrong_dir,
            chains={
                ("binance", "BTC"): (bn_cross, False),
                ("okx", "BTC"): (okx_cross, False),
            },
            benchmarks={},
            perps={},
            now_ms=BASE_NOW_MS,
        ).matched
        is False
    )

    # 5. arb_parity：校验 combined_ref_apr_pct=None 绝不填 0（match_mode='all' 应未满足，'any' 可满足）
    exp_par = BASE_NOW_MS + 20 * DAY_MS
    par_chain = ChainSnapshot(
        exchange="binance",
        underlying="BTC",
        as_of_ms=BASE_NOW_MS,
        index_price=D(80000),
        index_time_ms=BASE_NOW_MS,
        quotes=(
            Quote(
                instrument=_make_inst(
                    symbol="BTC-260705-80000-C",
                    side="CALL",
                    expiry_ms=exp_par,
                    strike=D(80000),
                ),
                bid=D(4200),
                ask=D(4240),
                mark=D(4220),
                mark_iv=0.60,
                delta=0.52,
            ),
            Quote(
                instrument=_make_inst(
                    symbol="BTC-260705-80000-P",
                    side="PUT",
                    expiry_ms=exp_par,
                    strike=D(80000),
                ),
                bid=D(2960),
                ask=D(3000),
                mark=D(2980),
                mark_iv=0.60,
                delta=-0.48,
            ),
        ),
    )
    perp_no_funding = PerpLegSummary(
        exchange="binance",
        underlying="BTC",
        symbol="BTCUSDT",
        bid=D(79990),
        ask=D(80000),
        bbo_as_of_ms=BASE_NOW_MS,
        funding_apr_pct=None,
        funding_as_of_ms=None,
    )
    # 合成远期 sell C(4200) + buy P(3000) -> 80000 + 1200 = 81200 vs perp ask 80000 -> 高基差年化
    par_rule_all = _rule_record(
        rule_type="arb_parity",
        exchange="binance",
        underlying="BTC",
        params={
            "min_basis_net_apr_pct": 5,
            "min_combined_ref_apr_pct": -10,  # 若错误把 None 填成 0 就会误满足 >= -10！
            "match_mode": "all",
        },
    )
    out_par_all = evaluate_rule(
        par_rule_all,
        chains={("binance", "BTC"): (par_chain, False)},
        benchmarks={},
        perps={("binance", "BTC"): (perp_no_funding, False, ())},
        now_ms=BASE_NOW_MS,
    )
    assert out_par_all.matched is False

    par_rule_any = _rule_record(
        rule_type="arb_parity",
        exchange="binance",
        underlying="BTC",
        params={
            "min_basis_net_apr_pct": 5,
            "min_combined_ref_apr_pct": -10,
            "match_mode": "any",
        },
    )
    out_par_any = evaluate_rule(
        par_rule_any,
        chains={("binance", "BTC"): (par_chain, False)},
        benchmarks={},
        perps={("binance", "BTC"): (perp_no_funding, False, ())},
        now_ms=BASE_NOW_MS,
    )
    assert out_par_any.matched is True
    assert "资金费暂缺" in out_par_any.message_text

    # 6. arb_calendar：校验 Vol Crush 风险提示且文案严禁出现“无风险硬套利”
    near_exp = BASE_NOW_MS + 7 * DAY_MS
    far_exp = BASE_NOW_MS + 30 * DAY_MS
    cal_chain = ChainSnapshot(
        exchange="binance",
        underlying="BTC",
        as_of_ms=BASE_NOW_MS,
        index_price=D(80000),
        index_time_ms=BASE_NOW_MS,
        quotes=(
            Quote(
                instrument=_make_inst(
                    symbol="BTC-260622-80000-C",
                    side="CALL",
                    expiry_ms=near_exp,
                    strike=D(80000),
                ),
                bid=D(2600),
                ask=D(2650),
                mark=D(2625),
                bid_iv=0.95,
                ask_iv=0.96,
                mark_iv=0.95,
                delta=0.52,
            ),
            Quote(
                instrument=_make_inst(
                    symbol="BTC-260715-80000-C",
                    side="CALL",
                    expiry_ms=far_exp,
                    strike=D(80000),
                ),
                bid=D(3900),
                ask=D(3950),
                mark=D(3925),
                bid_iv=0.58,
                ask_iv=0.60,
                mark_iv=0.60,
                delta=0.55,
            ),
        ),
    )
    cal_rule = _rule_record(
        rule_type="arb_calendar",
        exchange="binance",
        underlying="BTC",
        params={"side": "CALL", "min_iv_spread_pts": 0.10, "require_entry_credit": False},
    )
    out_cal = evaluate_rule(
        cal_rule,
        chains={("binance", "BTC"): (cal_chain, False)},
        benchmarks={},
        perps={},
        now_ms=BASE_NOW_MS,
    )
    assert out_cal.matched is True
    assert "无风险硬套利" not in out_cal.message_text
    assert "Vol Crush" in out_cal.message_text


def test_plan_position_expiry_action_recovery_no_backfill() -> None:
    """停机恢复剩 3h 只选 4h 不补发 24h；过期后只发一次 expired 不补发历史档位。"""
    pos_3h = _pos_record(
        expiry_ms=BASE_NOW_MS + 3 * HOUR_MS,
        remind_dte_hours=[24, 4],
        dte_notified_hours=[],
    )
    act = plan_position_expiry_action(pos_3h, now_ms=BASE_NOW_MS)
    assert act is not None
    assert act.kind == "dte_milestone"
    assert act.milestone_hours == 4
    assert act.severity == "critical"
    assert act.trigger_kind == "dte_4h"

    pos_expired = _pos_record(
        expiry_ms=BASE_NOW_MS - 1000,
        remind_dte_hours=[24, 4],
        dte_notified_hours=[],
    )
    act_exp = plan_position_expiry_action(pos_expired, now_ms=BASE_NOW_MS)
    assert act_exp is not None
    assert act_exp.kind == "expired"
    assert act_exp.notify is True
    assert act_exp.trigger_kind == "expired"


# ======================================================================
# 二、后台服务 OptionsRadarMonitor 必测核心用例与端到端测试
# ======================================================================


async def test_mandatory_2_same_cache_counts_once_for_confirm_hits() -> None:
    """必测 #2：confirm_hits=2 规则连续两轮拿到相同 as_of_ms 缓存不触发，第 3 轮换新缓存才触发。"""
    repo, conn = await _open_repo()
    try:
        clock = [BASE_NOW_MS / 1000.0]
        put_svc = FakePutService()
        radar_svc = FakeRadarService()
        feishu = FakeFeishuNotifier()
        monitor = OptionsRadarMonitor(
            repo,
            put_svc,  # type: ignore[arg-type]
            radar_svc,  # type: ignore[arg-type]
            feishu,  # type: ignore[arg-type]
            env_monitor_enabled=True,
            env_notify_enabled=True,
            feishu_live_send_enabled=True,
            feishu_webhook_configured=True,
            wall=lambda: clock[0],
        )

        rule = await repo.create_rule(
            OptionsAlertRuleCreate(
                name="BTC 卖 Put 防抖",
                rule_type="sell_put",
                exchange="binance",
                underlying="BTC",
                params={"min_net_apr_pct": 15, "capital_usdt": 100000},
                confirm_hits=2,
            ),
            now_ms=BASE_NOW_MS,
        )

        # 第 1 轮：as_of_ms = BASE_NOW_MS -> hit_streak=1，不发飞书
        chain_t1 = _make_bn_put_chain(
            now_ms=BASE_NOW_MS, as_of_ms=BASE_NOW_MS, bid=D(2000), ask=D(2040)
        )
        put_svc.chains[("binance", "BTC")] = (chain_t1, False)
        r1 = await monitor.run_once()
        assert r1["live_sent"] == 0
        assert len(feishu.sent) == 0
        st1 = await repo.get_state(f"rule:{rule.id}")
        assert st1 is not None and st1.hit_streak == 1

        # 第 2 轮（5 秒后）：拿到同一份缓存（相同 as_of_ms）-> hit_streak 仍为 1，绝不触发！
        clock[0] += 5.0
        r2 = await monitor.run_once()
        assert r2["live_sent"] == 0
        assert len(feishu.sent) == 0
        st2 = await repo.get_state(f"rule:{rule.id}")
        assert st2 is not None and st2.hit_streak == 1

        # 第 3 轮（再过 5 秒）：换新 as_of_ms -> hit_streak=2 -> 触发并实发！
        clock[0] += 5.0
        now_t3 = int(clock[0] * 1000)
        put_svc.chains[("binance", "BTC")] = (
            _make_bn_put_chain(now_ms=now_t3, as_of_ms=now_t3, bid=D(2000), ask=D(2040)),
            False,
        )
        r3 = await monitor.run_once()
        assert r3["live_sent"] == 1
        assert len(feishu.sent) == 1
        events = await repo.list_events()
        assert len(events) == 1 and events[0].delivery_status == "sent"
    finally:
        await conn.close()


async def test_mandatory_3_stage1_dte_and_expiry_resilient_to_chain_timeout() -> None:
    """必测 #3：上游拉链挂起超时仍准时发 4h 到期提醒（不补发 24h）；过期后仅发一次 expired 并转终态。"""
    repo, conn = await _open_repo()
    try:
        clock = [BASE_NOW_MS / 1000.0]
        put_svc = FakePutService()

        async def _hang(*_args: Any) -> None:
            await asyncio.sleep(5.0)

        put_svc.hook = _hang
        radar_svc = FakeRadarService()
        feishu = FakeFeishuNotifier()
        monitor = OptionsRadarMonitor(
            repo,
            put_svc,  # type: ignore[arg-type]
            radar_svc,  # type: ignore[arg-type]
            feishu,  # type: ignore[arg-type]
            env_monitor_enabled=True,
            env_notify_enabled=True,
            feishu_live_send_enabled=True,
            feishu_webhook_configured=True,
            wall=lambda: clock[0],
            fetch_timeout_seconds=0.05,
        )

        # 距到期仅剩 3 小时（停机恢复场景），同时带有止损阈值会触发阶段 2 拉链
        pos = await repo.create_position(
            OptionsPositionCreate(
                exchange="binance",
                underlying="BTC",
                symbol="BTC-260615-75000-P",
                side="PUT",
                position_side="short",
                strike=D(75000),
                expiry_ms=BASE_NOW_MS + 3 * HOUR_MS,
                unit=D(1),
                settlement_type="linear",
                quantity_contracts=D(1),
                entry_price_usd=D(1000),
                remind_dte_hours=[24, 4],
                stop_loss_pct=D(100),
            ),
            contract_verified=True,
            now_ms=BASE_NOW_MS - DAY_MS,
        )

        # 阶段 2 拉链会超时，但阶段 1 必须准时发出 4h 提醒且不补发 24h
        res1 = await monitor.run_once()
        assert res1["dte_events_claimed"] == 1
        assert res1["live_sent"] == 1
        assert res1["fetch_errors"] == 1
        assert len(feishu.sent) == 1
        assert feishu.sent[0]["level"] == "urgent"
        updated = await repo.get_position(pos.id)
        assert updated is not None
        assert updated.dte_notified_hours == [4]

        # 时间推进至到期后 1 分钟：仅发一次 expired 并同事务转为 expired
        clock[0] = (BASE_NOW_MS + 3 * HOUR_MS + 60_000) / 1000.0
        res2 = await monitor.run_once()
        assert res2["expired_transitioned"] == 1
        assert res2["live_sent"] == 1
        assert len(feishu.sent) == 2
        updated2 = await repo.get_position(pos.id)
        assert updated2 is not None and updated2.status == "expired"
        assert "expired" in updated2.dte_notified_hours

        # 再跑一轮：已到期持仓零提醒、零外呼
        put_svc.calls.clear()
        res3 = await monitor.run_once()
        assert res3["live_sent"] == 0
        assert res3["upstream_calls"] == 0
        assert len(put_svc.calls) == 0

        # 补充：alerts_enabled=False 到期时仍推进终态但不发飞书
        pos_muted = await repo.create_position(
            OptionsPositionCreate(
                exchange="binance",
                underlying="BTC",
                symbol="BTC-260615-70000-P",
                side="PUT",
                position_side="short",
                strike=D(70000),
                expiry_ms=BASE_NOW_MS + 3 * HOUR_MS,
                unit=D(1),
                settlement_type="linear",
                quantity_contracts=D(1),
                entry_price_usd=D(500),
                alerts_enabled=False,
            ),
            contract_verified=True,
            now_ms=BASE_NOW_MS - DAY_MS,
        )
        res4 = await monitor.run_once()
        assert res4["expired_transitioned"] == 1
        assert res4["live_sent"] == 0
        pos_muted_after = await repo.get_position(pos_muted.id)
        assert pos_muted_after is not None and pos_muted_after.status == "expired"
    finally:
        await conn.close()


async def test_mandatory_4_concurrent_close_or_edit_during_fetch_blocks_stale_stop_loss() -> None:
    """必测 #4：拉链期间手动平仓或改高止损阈值，拉链返回后被 revision 乐观守卫拦截，0 旧止损事件。"""
    repo, conn = await _open_repo()
    try:
        put_svc = FakePutService()
        radar_svc = FakeRadarService()
        feishu = FakeFeishuNotifier()
        monitor = OptionsRadarMonitor(
            repo,
            put_svc,  # type: ignore[arg-type]
            radar_svc,  # type: ignore[arg-type]
            feishu,  # type: ignore[arg-type]
            env_monitor_enabled=True,
            env_notify_enabled=True,
            feishu_live_send_enabled=True,
            feishu_webhook_configured=True,
            wall=lambda: BASE_NOW_MS / 1000.0,
        )

        # 持仓 1：拉链期间被手动平仓；持仓 2：拉链期间被改高止损阈值
        pos_close = await repo.create_position(
            OptionsPositionCreate(
                exchange="binance",
                underlying="BTC",
                symbol="BTC-260630-75000-P",
                side="PUT",
                position_side="short",
                strike=D(75000),
                expiry_ms=BASE_NOW_MS + 15 * DAY_MS,
                unit=D(1),
                settlement_type="linear",
                quantity_contracts=D(1),
                entry_price_usd=D(1000),
                stop_loss_pct=D(50),
            ),
            contract_verified=True,
            now_ms=BASE_NOW_MS - DAY_MS,
        )
        pos_edit = await repo.create_position(
            OptionsPositionCreate(
                exchange="binance",
                underlying="BTC",
                symbol="BTC-260630-75000-P",
                side="PUT",
                position_side="short",
                strike=D(75000),
                expiry_ms=BASE_NOW_MS + 15 * DAY_MS,
                unit=D(1),
                settlement_type="linear",
                quantity_contracts=D(1),
                entry_price_usd=D(1000),
                stop_loss_pct=D(50),
            ),
            contract_verified=True,
            now_ms=BASE_NOW_MS - DAY_MS,
        )

        # 现价 ask=2000 -> 浮亏 -100%，原本会触发两笔止损
        put_svc.chains[("binance", "BTC")] = (
            _make_bn_put_chain(bid=D(1960), ask=D(2000)),
            False,
        )

        async def _mutate_during_fetch(*_args: Any) -> None:
            await repo.close_position(
                pos_close.id,
                OptionsPositionCloseRequest(close_price=D(1200), close_price_currency="USDT"),
                now_ms=BASE_NOW_MS,
            )
            await repo.update_position(
                pos_edit.id,
                OptionsPositionUpdate(stop_loss_pct=D(300)),
                now_ms=BASE_NOW_MS,
            )

        put_svc.hook = _mutate_during_fetch

        res = await monitor.run_once()
        assert res["events_claimed"] == 0
        assert res["live_sent"] == 0
        assert len(feishu.sent) == 0
        assert await repo.list_events() == []
    finally:
        await conn.close()


async def test_mandatory_5_quiet_hours_shadow_does_not_swallow_post_quiet_live_send() -> None:
    """必测 #5：静默时段写 shadow（0 飞书、0 record_mobile），静默结束后下一轮风险仍在立刻实发。"""
    repo, conn = await _open_repo()
    try:
        # 2026-06-15 02:00 UTC+8（在静默时段 [0, 8) 内）
        quiet_ms = _utc8_ms(2026, 6, 15, 2, 0)
        awake_ms = _utc8_ms(2026, 6, 15, 8, 5)
        clock = [quiet_ms / 1000.0]

        await repo.save_settings(
            OptionsMonitorSettings(
                enabled=True,
                quiet_hours_enabled=True,
                quiet_start_hour_utc8=0,
                quiet_end_hour_utc8=8,
                quiet_allow_critical=True,
                record_mobile=True,
            )
        )

        put_svc = FakePutService()
        radar_svc = FakeRadarService()
        feishu = FakeFeishuNotifier()
        monitor = OptionsRadarMonitor(
            repo,
            put_svc,  # type: ignore[arg-type]
            radar_svc,  # type: ignore[arg-type]
            feishu,  # type: ignore[arg-type]
            env_monitor_enabled=True,
            env_notify_enabled=True,
            feishu_live_send_enabled=True,
            feishu_webhook_configured=True,
            wall=lambda: clock[0],
        )

        # 规则（info 级，静默期写 shadow） + 24h 到期持仓（warn 级，静默期写 shadow 且不消耗永久档位）
        await repo.create_rule(
            OptionsAlertRuleCreate(
                name="BTC 卖 Put 静默测试",
                rule_type="sell_put",
                exchange="binance",
                underlying="BTC",
                params={"min_net_apr_pct": 15, "capital_usdt": 100000},
                confirm_hits=1,
                cooldown_minutes=120,
            ),
            now_ms=quiet_ms - HOUR_MS,
        )
        pos_dte = await repo.create_position(
            OptionsPositionCreate(
                exchange="binance",
                underlying="BTC",
                symbol="BTC-260616-75000-P",
                side="PUT",
                position_side="short",
                strike=D(75000),
                expiry_ms=quiet_ms + 20 * HOUR_MS,  # 20h <= 24h，但 > 4h
                unit=D(1),
                settlement_type="linear",
                quantity_contracts=D(1),
                entry_price_usd=D(1000),
                remind_dte_hours=[24, 4],
            ),
            contract_verified=True,
            now_ms=quiet_ms - DAY_MS,
        )

        put_svc.chains[("binance", "BTC")] = (
            _make_bn_put_chain(now_ms=quiet_ms, as_of_ms=quiet_ms, bid=D(2000), ask=D(2040)),
            False,
        )

        # 静默时段第 1 轮：仅写 shadow，0 飞书，0 record_mobile，且 24h 未写入 dte_notified_hours
        res_quiet = await monitor.run_once()
        assert res_quiet["shadow_recorded"] == 2
        assert res_quiet["live_sent"] == 0
        assert len(feishu.sent) == 0
        pos_after_quiet = await repo.get_position(pos_dte.id)
        assert pos_after_quiet is not None and pos_after_quiet.dte_notified_hours == []

        # 静默结束（08:05 UTC+8）：即使仍在 shadow 冷却期内，两项告警必须立刻首次实发！
        clock[0] = awake_ms / 1000.0
        put_svc.chains[("binance", "BTC")] = (
            _make_bn_put_chain(now_ms=awake_ms, as_of_ms=awake_ms, bid=D(2000), ask=D(2040)),
            False,
        )
        res_awake = await monitor.run_once()
        assert res_awake["live_sent"] == 2
        assert len(feishu.sent) == 2
        assert all(item["record_mobile"] is True for item in feishu.sent)
        assert all(item["kind"] == "options_radar" for item in feishu.sent)
        pos_after_awake = await repo.get_position(pos_dte.id)
        assert pos_after_awake is not None and pos_after_awake.dte_notified_hours == [24]
    finally:
        await conn.close()


async def test_mandatory_6_feishu_timeout_and_writeback_failure_stay_unknown_no_blind_resend() -> (
    None
):
    """必测 #6：飞书超时与成功返回后回写失败均保持 delivery_unknown 且绝不盲重发；明确错标 failed。"""
    # 子场景 A：飞书超时
    repo, conn = await _open_repo()
    try:
        clock = [BASE_NOW_MS / 1000.0]
        put_svc = FakePutService()
        radar_svc = FakeRadarService()
        feishu = FakeFeishuNotifier()
        feishu.delay_seconds = 0.5  # 超出 notify_timeout_seconds=0.05

        monitor = OptionsRadarMonitor(
            repo,
            put_svc,  # type: ignore[arg-type]
            radar_svc,  # type: ignore[arg-type]
            feishu,  # type: ignore[arg-type]
            env_monitor_enabled=True,
            env_notify_enabled=True,
            feishu_live_send_enabled=True,
            feishu_webhook_configured=True,
            wall=lambda: clock[0],
            notify_timeout_seconds=0.05,
        )
        await repo.create_rule(
            OptionsAlertRuleCreate(
                name="BTC 卖 Put 超时测试",
                rule_type="sell_put",
                exchange="binance",
                underlying="BTC",
                params={"min_net_apr_pct": 15, "capital_usdt": 100000},
                confirm_hits=1,
            ),
            now_ms=BASE_NOW_MS - HOUR_MS,
        )
        put_svc.chains[("binance", "BTC")] = (
            _make_bn_put_chain(now_ms=BASE_NOW_MS, as_of_ms=BASE_NOW_MS, bid=D(2000), ask=D(2040)),
            False,
        )

        res1 = await monitor.run_once()
        assert res1["live_unknown"] == 1
        assert res1["live_sent"] == 0
        status1 = await monitor.get_status()
        assert status1.delivery_unknown_count == 1

        # 下一轮（60 秒后，仍在冷却期内）：换新行情且恢复飞书，绝不盲重发！
        feishu.delay_seconds = 0.0
        clock[0] += 60.0
        t2 = int(clock[0] * 1000)
        put_svc.chains[("binance", "BTC")] = (
            _make_bn_put_chain(now_ms=t2, as_of_ms=t2, bid=D(2000), ask=D(2040)),
            False,
        )
        res2 = await monitor.run_once()
        assert res2["events_claimed"] == 0
        assert res2["live_sent"] == 0
        assert len(feishu.sent) == 0
    finally:
        await conn.close()

    # 子场景 B：飞书返回成功但回写 mark_event_delivered 失败 -> 留 delivery_unknown 且下轮绝不盲重发
    repo2, conn2 = await _open_repo()
    try:
        clock2 = [BASE_NOW_MS / 1000.0]
        put_svc2 = FakePutService()
        radar_svc2 = FakeRadarService()
        feishu2 = FakeFeishuNotifier()
        orig_mark = repo2.mark_event_delivered

        async def _broken_mark(*_args: Any, **_kwargs: Any) -> None:
            raise RuntimeError("sqlite write failed")

        repo2.mark_event_delivered = _broken_mark  # type: ignore[method-assign]

        monitor2 = OptionsRadarMonitor(
            repo2,
            put_svc2,  # type: ignore[arg-type]
            radar_svc2,  # type: ignore[arg-type]
            feishu2,  # type: ignore[arg-type]
            env_monitor_enabled=True,
            env_notify_enabled=True,
            feishu_live_send_enabled=True,
            feishu_webhook_configured=True,
            wall=lambda: clock2[0],
        )
        await repo2.create_rule(
            OptionsAlertRuleCreate(
                name="BTC 卖 Put 回写失败测试",
                rule_type="sell_put",
                exchange="binance",
                underlying="BTC",
                params={"min_net_apr_pct": 15, "capital_usdt": 100000},
                confirm_hits=1,
            ),
            now_ms=BASE_NOW_MS - HOUR_MS,
        )
        put_svc2.chains[("binance", "BTC")] = (
            _make_bn_put_chain(now_ms=BASE_NOW_MS, as_of_ms=BASE_NOW_MS, bid=D(2000), ask=D(2040)),
            False,
        )
        r_wb = await monitor2.run_once()
        assert r_wb["live_unknown"] == 1
        assert len(feishu2.sent) == 1
        assert (await monitor2.get_status()).delivery_unknown_count == 1

        # 恢复写回后再跑一轮：绝不盲重发！
        repo2.mark_event_delivered = orig_mark  # type: ignore[method-assign]
        clock2[0] += 60.0
        t2 = int(clock2[0] * 1000)
        put_svc2.chains[("binance", "BTC")] = (
            _make_bn_put_chain(now_ms=t2, as_of_ms=t2, bid=D(2000), ask=D(2040)),
            False,
        )
        r_wb2 = await monitor2.run_once()
        assert r_wb2["events_claimed"] == 0
        assert len(feishu2.sent) == 1
    finally:
        await conn2.close()

    # 子场景 C：明确非超时业务错误 -> 标记 failed 且记录受控错误码
    repo3, conn3 = await _open_repo()
    try:
        put_svc3 = FakePutService()
        radar_svc3 = FakeRadarService()
        feishu3 = FakeFeishuNotifier()
        feishu3.error = RuntimeError("Feishu webhook send text failed: code=19024, message=bad sign")
        monitor3 = OptionsRadarMonitor(
            repo3,
            put_svc3,  # type: ignore[arg-type]
            radar_svc3,  # type: ignore[arg-type]
            feishu3,  # type: ignore[arg-type]
            env_monitor_enabled=True,
            env_notify_enabled=True,
            feishu_live_send_enabled=True,
            feishu_webhook_configured=True,
            wall=lambda: BASE_NOW_MS / 1000.0,
        )
        await repo3.create_rule(
            OptionsAlertRuleCreate(
                name="BTC 卖 Put 签名错测试",
                rule_type="sell_put",
                exchange="binance",
                underlying="BTC",
                params={"min_net_apr_pct": 15, "capital_usdt": 100000},
                confirm_hits=1,
            ),
            now_ms=BASE_NOW_MS - HOUR_MS,
        )
        put_svc3.chains[("binance", "BTC")] = (
            _make_bn_put_chain(now_ms=BASE_NOW_MS, as_of_ms=BASE_NOW_MS, bid=D(2000), ask=D(2040)),
            False,
        )
        r_fail = await monitor3.run_once()
        assert r_fail["live_failed"] == 1
        events3 = await repo3.list_events()
        assert len(events3) == 1
        assert events3[0].delivery_status == "failed"
        assert events3[0].delivery_error == "RuntimeError"
    finally:
        await conn3.close()


async def test_zero_upstream_calls_cycle_throttle_critical_first_and_itm_upgrade() -> None:
    """校验零规则/纯到期零外呼、每轮限流 critical 优先及实值 warn->critical 冷却穿透升级。"""
    repo, conn = await _open_repo()
    try:
        clock = [BASE_NOW_MS / 1000.0]
        put_svc = FakePutService()
        radar_svc = FakeRadarService()
        feishu = FakeFeishuNotifier()
        monitor = OptionsRadarMonitor(
            repo,
            put_svc,  # type: ignore[arg-type]
            radar_svc,  # type: ignore[arg-type]
            feishu,  # type: ignore[arg-type]
            env_monitor_enabled=True,
            env_notify_enabled=True,
            feishu_live_send_enabled=True,
            feishu_webhook_configured=True,
            wall=lambda: clock[0],
        )

        # 1. 零规则零持仓：0 上游外呼
        r_empty = await monitor.run_once()
        assert r_empty["upstream_calls"] == 0
        assert put_svc.calls == []

        # 2. 纯到期提醒持仓 + 未核验持仓：0 上游外呼
        await repo.create_position(
            OptionsPositionCreate(
                exchange="binance",
                underlying="BTC",
                symbol="BTC-260630-60000-P",
                side="PUT",
                position_side="short",
                strike=D(60000),
                expiry_ms=BASE_NOW_MS + 10 * DAY_MS,
                unit=D(1),
                settlement_type="linear",
                quantity_contracts=D(1),
                entry_price_usd=D(500),
                remind_dte_hours=[24, 4],
            ),
            contract_verified=True,
            now_ms=BASE_NOW_MS - DAY_MS,
        )
        await repo.create_position(
            OptionsPositionCreate(
                exchange="binance",
                underlying="BTC",
                symbol="BTC-260630-65000-P",
                side="PUT",
                position_side="short",
                strike=D(65000),
                expiry_ms=BASE_NOW_MS + 10 * DAY_MS,
                unit=D(1),
                settlement_type="linear",
                quantity_contracts=D(1),
                entry_price_usd=D(500),
                stop_loss_pct=D(10),
            ),
            contract_verified=False,
            now_ms=BASE_NOW_MS - DAY_MS,
        )
        r_zero_fetch = await monitor.run_once()
        assert r_zero_fetch["upstream_calls"] == 0
        assert put_svc.calls == []

        # 3. 每轮限流 max_notifications_per_cycle=2：critical 必须优先于 warn 与 info
        await repo.save_settings(OptionsMonitorSettings(enabled=True, max_notifications_per_cycle=2))
        await repo.create_rule(
            OptionsAlertRuleCreate(
                name="Info 规则",
                rule_type="sell_put",
                exchange="binance",
                underlying="BTC",
                params={"min_net_apr_pct": 15, "capital_usdt": 100000},
                confirm_hits=1,
            ),
            now_ms=BASE_NOW_MS - HOUR_MS,
        )
        # 持仓同时触发 stop_loss(critical)、itm_risk(critical)、high_delta(warn)
        await repo.create_position(
            OptionsPositionCreate(
                exchange="binance",
                underlying="BTC",
                symbol="BTC-260630-75000-P",
                side="PUT",
                position_side="short",
                strike=D(75000),
                expiry_ms=BASE_NOW_MS + 15 * DAY_MS,
                unit=D(1),
                settlement_type="linear",
                quantity_contracts=D(1),
                entry_price_usd=D(1000),
                stop_loss_pct=D(50),
                itm_alert_buffer_pct=D(3),
                max_abs_delta_alert=0.30,
            ),
            contract_verified=True,
            now_ms=BASE_NOW_MS - DAY_MS,
        )
        put_svc.chains[("binance", "BTC")] = (
            _make_bn_put_chain(
                now_ms=BASE_NOW_MS,
                as_of_ms=BASE_NOW_MS,
                spot=D(74000),  # 穿破行权价 75000 -> itm (critical)
                strike=D(75000),
                bid=D(2400),
                ask=D(2450),  # 浮亏 -145% -> stop_loss (critical)
                delta=-0.55,  # high_delta (warn)
            ),
            False,
        )
        r_cap = await monitor.run_once()
        assert r_cap["live_sent"] == 2
        assert r_cap["live_unknown"] == 0
        events_cap = await repo.list_events()
        assert len(events_cap) == 2
        assert all(ev.severity == "critical" for ev in events_cap)
        assert {ev.trigger_kind for ev in events_cap} == {"stop_loss", "itm_risk"}
        assert (await monitor.get_status()).delivery_unknown_count == 0

        # 4. 实值 warn -> critical 冷却穿透升级
        await repo.save_settings(OptionsMonitorSettings(enabled=True, max_notifications_per_cycle=5))
        pos_upg = await repo.create_position(
            OptionsPositionCreate(
                exchange="binance",
                underlying="BTC",
                symbol="BTC-260630-80000-P",
                side="PUT",
                position_side="short",
                strike=D(80000),
                expiry_ms=BASE_NOW_MS + 15 * DAY_MS,
                unit=D(1),
                settlement_type="linear",
                quantity_contracts=D(1),
                entry_price_usd=D(1000),
                cooldown_minutes=120,
                itm_alert_buffer_pct=D(3),
            ),
            contract_verified=True,
            now_ms=BASE_NOW_MS - DAY_MS,
        )
        clock[0] += 60.0
        t_warn = int(clock[0] * 1000)
        put_svc.chains[("binance", "BTC")] = (
            _make_bn_put_chain(
                now_ms=t_warn,
                as_of_ms=t_warn,
                spot=D(81000),  # 距 80000 仅 +1.25% <= 3% -> near_strike (warn)
                strike=D(80000),
                symbol="BTC-260630-80000-P",
                bid=D(900),
                ask=D(920),
                delta=-0.20,
            ),
            False,
        )
        await monitor.run_once()
        ev_pos_1 = [e for e in await repo.list_events() if e.source_id == pos_upg.id]
        assert len(ev_pos_1) == 1 and ev_pos_1[0].severity == "warn"

        # 仅过 5 分钟（仍在 120 分钟冷却内），价格跌破 80000 -> itm (critical) 立即穿透冷却升级！
        clock[0] += 300.0
        t_crit = int(clock[0] * 1000)
        put_svc.chains[("binance", "BTC")] = (
            _make_bn_put_chain(
                now_ms=t_crit,
                as_of_ms=t_crit,
                spot=D(79000),
                strike=D(80000),
                symbol="BTC-260630-80000-P",
                bid=D(1500),
                ask=D(1520),
                delta=-0.60,
            ),
            False,
        )
        await monitor.run_once()
        ev_pos_2 = [e for e in await repo.list_events() if e.source_id == pos_upg.id]
        assert len(ev_pos_2) == 2
        assert ev_pos_2[0].severity == "critical"
    finally:
        await conn.close()


async def test_test_notify_cooldown_resolve_contract_valuate_and_run_loop() -> None:
    """覆盖 test-notify 门禁与 60s 冷却、合约核验、分页持仓估值及 run_loop 心跳停机。"""
    repo, conn = await _open_repo()
    try:
        clock = [BASE_NOW_MS / 1000.0]
        put_svc = FakePutService()
        radar_svc = FakeRadarService()
        feishu = FakeFeishuNotifier()
        beats: list[tuple[str, bool]] = []

        # 1. 未启用实发时 test-notify 安全拦截且不发请求
        monitor_disabled = OptionsRadarMonitor(
            repo,
            put_svc,  # type: ignore[arg-type]
            radar_svc,  # type: ignore[arg-type]
            feishu,  # type: ignore[arg-type]
            env_monitor_enabled=False,
            env_notify_enabled=False,
            feishu_live_send_enabled=False,
            feishu_webhook_configured=False,
            wall=lambda: clock[0],
        )
        resp_blocked = await monitor_disabled.send_test_notify()
        assert resp_blocked.ok is False
        assert resp_blocked.event_id is None
        assert len(feishu.sent) == 0

        # 2. 启用实发后 test-notify 成功，且 record_mobile=False；60s 内再次调用抛限流异常
        monitor = OptionsRadarMonitor(
            repo,
            put_svc,  # type: ignore[arg-type]
            radar_svc,  # type: ignore[arg-type]
            feishu,  # type: ignore[arg-type]
            env_monitor_enabled=True,
            env_notify_enabled=True,
            feishu_live_send_enabled=True,
            feishu_webhook_configured=True,
            wall=lambda: clock[0],
            beat_fn=lambda name, ok: beats.append((name, ok)),
        )
        resp_ok = await monitor.send_test_notify()
        assert resp_ok.ok is True
        assert resp_ok.delivery_status == "sent"
        assert resp_ok.event_id is not None
        assert len(feishu.sent) == 1
        assert feishu.sent[0]["record_mobile"] is False
        assert feishu.sent[0]["kind"] == "options_radar"

        with pytest.raises(OptionsMonitorRateLimitError) as exc_info:
            await monitor.send_test_notify()
        assert exc_info.value.retry_after_seconds > 0

        st = await monitor.get_status()
        assert st.test_notify_cooldown_remaining_seconds > 0
        assert st.last_sent_at_ms is not None

        # 3. resolve_position_contract：命中实时链固化规格；未命中降级为未核验
        real_exp = BASE_NOW_MS + 15 * DAY_MS
        put_svc.chains[("binance", "BTC")] = (
            _make_bn_put_chain(
                now_ms=BASE_NOW_MS,
                as_of_ms=BASE_NOW_MS,
                expiry_ms=real_exp,
                strike=D(75000),
                symbol="BTC-260630-75000-P",
            ),
            False,
        )
        draft = OptionsPositionCreate(
            exchange="binance",
            underlying="BTC",
            symbol="BTC-260630-75000-P",
            side="CALL",  # 故意填错，核验后应被链上真实 PUT + strike + expiry 覆盖
            position_side="short",
            strike=D(70000),
            expiry_ms=BASE_NOW_MS + 30 * DAY_MS,
            unit=D("0.5"),
            settlement_type="linear",
            quantity_contracts=D(2),
            entry_price_usd=D(1500),
        )
        verified_data, verified = await monitor.resolve_position_contract(draft)
        assert verified is True
        assert verified_data.side == "PUT"
        assert verified_data.strike == D(75000)
        assert verified_data.expiry_ms == real_exp
        assert verified_data.unit == D(1)

        missing_draft = draft.model_copy(update={"symbol": "BTC-NONEXISTENT-P"})
        _, verified_miss = await monitor.resolve_position_contract(missing_draft)
        assert verified_miss is False

        # 4. valuate_positions：仅对 open 持仓拉链，closed 持仓不拉链
        p_open = await repo.create_position(verified_data, contract_verified=True, now_ms=BASE_NOW_MS)
        p_closed = await repo.create_position(
            OptionsPositionCreate(
                exchange="okx",
                underlying="ETH",
                symbol="ETH-USD-260630-2500-P",
                side="PUT",
                position_side="short",
                strike=D(2500),
                expiry_ms=BASE_NOW_MS + 15 * DAY_MS,
                unit=D("0.1"),
                settlement_type="inverse",
                quantity_contracts=D(1),
                entry_price_usd=D(100),
                entry_native_price=D("0.04"),
                entry_fee_currency="ETH",
            ),
            contract_verified=True,
            now_ms=BASE_NOW_MS,
        )
        p_closed = await repo.close_position(
            p_closed.id,
            OptionsPositionCloseRequest(close_price=D("0.02"), close_price_currency="ETH"),
            now_ms=BASE_NOW_MS,
        )
        put_svc.calls.clear()
        valuated = await monitor.valuate_positions([p_open, p_closed])
        assert put_svc.calls == [("binance", "BTC", False)]
        assert valuated[0].valuation is not None and valuated[0].valuation.quote_available is True
        assert valuated[1].valuation is None

        # 5. run_loop 心跳上报与 stop_event 优雅停机
        stop_event = asyncio.Event()
        task = asyncio.create_task(monitor.run_loop(stop_event))
        for _ in range(50):
            if beats:
                break
            await asyncio.sleep(0.01)
        stop_event.set()
        await asyncio.wait_for(task, timeout=2.0)
        assert beats and beats[0] == (MONITOR_TASK_NAME, True)
        assert (await monitor.get_status()).running is False
    finally:
        await conn.close()


def test_regime_backwardation_gate_and_obs_key_stability() -> None:
    """验证近月期限倒挂门禁拦截方向误发，且 benchmark.as_of_ms 抖动不影响真实 obs_key。"""
    bench_ok, bn_ok = _make_regime_inputs(bn_iv_7d=0.80, bn_iv_30d=0.82)
    # 模拟 VolatilityBenchmarkProvider 每次刷新封装 as_of_ms 不同但底层源时间戳相同
    bench_same_sources = VolatilityBenchmarkSnapshot(
        underlying=bench_ok.underlying,
        as_of_ms=bench_ok.as_of_ms + 5000,
        spot_candles=bench_ok.spot_candles,
        dvol_daily=bench_ok.dvol_daily,
        dvol_latest=bench_ok.dvol_latest,
        dvol_latest_ms=bench_ok.dvol_latest_ms,
        deribit_hv_15d=bench_ok.deribit_hv_15d,
        deribit_summaries=bench_ok.deribit_summaries,
    )
    rule = _rule_record(
        rule_type="regime_shift",
        exchange="both",
        underlying="BTC",
        params={"target_regimes": ["rich", "extreme_rich"]},
    )
    o1 = evaluate_rule(
        rule,
        chains={("binance", "BTC"): (bn_ok, False)},
        benchmarks={"BTC": (bench_ok, False)},
        perps={},
        now_ms=BASE_NOW_MS,
    )
    o2 = evaluate_rule(
        rule,
        chains={("binance", "BTC"): (bn_ok, False)},
        benchmarks={"BTC": (bench_same_sources, False)},
        perps={},
        now_ms=BASE_NOW_MS,
    )
    assert o1.matched is True and o2.matched is True
    assert o1.obs_key == o2.obs_key

    # 7D IV 高出 30D IV +8pp (>= 6pp) -> term_backwardation 门禁暂停方向偏向 -> 绝不命中 rich
    bench_back, bn_back = _make_regime_inputs(bn_iv_7d=0.90, bn_iv_30d=0.82)
    o_back = evaluate_rule(
        rule,
        chains={("binance", "BTC"): (bn_back, False)},
        benchmarks={"BTC": (bench_back, False)},
        perps={},
        now_ms=BASE_NOW_MS,
    )
    assert o_back.matched is False


def test_linear_long_position_valuation_with_fee_and_triggers() -> None:
    """校验 Binance 线性买方持仓按一档买价（bid）扣入场费核算盈亏并触发止盈/止损。"""
    pos = _pos_record(
        position_side="long",
        quantity_contracts=D(2),
        unit=D(1),
        entry_price_usd=D(1000),
        entry_fee_amount=D(100),  # 总成本 = 2000 + 100 = 2100
        take_profit_pct=D(40),
        stop_loss_pct=D(30),
        itm_alert_buffer_pct=None,
        max_abs_delta_alert=None,
    )
    # 现 bid=1500 -> 卖出价值 3000 -> 浮盈 +900 -> +900/2100*100 = +42.857% >= 40%
    chain_profit = _make_bn_put_chain(bid=D(1500), ask=D(1550))
    val_tp = valuate_position(pos, chain=chain_profit, chain_stale=False, now_ms=BASE_NOW_MS)
    assert val_tp.quote_available is True
    assert val_tp.valuation_basis == "bid_l1_depth_unknown"
    assert val_tp.close_price_usd == D(1500)
    assert val_tp.unrealized_pnl_usd == D(900)
    assert val_tp.pnl_pct == pytest.approx(900 / 2100 * 100, rel=1e-9)
    tr_tp = evaluate_position_market_triggers(pos, val_tp, chain_as_of_ms=chain_profit.as_of_ms)
    assert [t.trigger_kind for t in tr_tp] == ["take_profit"]

    # 现 bid=700 -> 卖出价值 1400 -> 浮亏 -700 -> -700/2100*100 = -33.33% <= -30%
    chain_loss = _make_bn_put_chain(bid=D(700), ask=D(740))
    val_sl = valuate_position(pos, chain=chain_loss, chain_stale=False, now_ms=BASE_NOW_MS)
    assert val_sl.unrealized_pnl_usd == D(-700)
    tr_sl = evaluate_position_market_triggers(pos, val_sl, chain_as_of_ms=chain_loss.as_of_ms)
    assert [t.trigger_kind for t in tr_sl] == ["stop_loss"]
    assert tr_sl[0].severity == "critical"


async def test_stale_resets_hit_streak_and_corrupted_settings_zero_fetch() -> None:
    """校验中途失鲜归零 hit_streak、effective_mode 三态矩阵以及配置损坏时零外呼仍推到期终态。"""
    repo, conn = await _open_repo()
    try:
        clock = [BASE_NOW_MS / 1000.0]
        put_svc = FakePutService()
        radar_svc = FakeRadarService()
        feishu = FakeFeishuNotifier()
        monitor = OptionsRadarMonitor(
            repo,
            put_svc,  # type: ignore[arg-type]
            radar_svc,  # type: ignore[arg-type]
            feishu,  # type: ignore[arg-type]
            env_monitor_enabled=True,
            env_notify_enabled=True,
            feishu_live_send_enabled=True,
            feishu_webhook_configured=True,
            wall=lambda: clock[0],
        )

        # effective_mode 矩阵校验
        s_on = OptionsMonitorSettings(enabled=True)
        s_off = OptionsMonitorSettings(enabled=False)
        assert monitor.effective_mode(s_on, settings_corrupted=False) == "live"
        assert monitor.effective_mode(s_off, settings_corrupted=False) == "disabled"
        assert monitor.effective_mode(s_on, settings_corrupted=True) == "disabled"

        shadow_monitor = OptionsRadarMonitor(
            repo,
            put_svc,  # type: ignore[arg-type]
            radar_svc,  # type: ignore[arg-type]
            feishu,  # type: ignore[arg-type]
            env_monitor_enabled=True,
            env_notify_enabled=False,
            feishu_live_send_enabled=True,
            feishu_webhook_configured=True,
        )
        assert shadow_monitor.effective_mode(s_on, settings_corrupted=False) == "shadow"

        # confirm_hits=2：第 1 轮命中 -> 第 2 轮陈旧归零 -> 第 3 轮重新计 1（不发）-> 第 4 轮计 2（实发）
        rule = await repo.create_rule(
            OptionsAlertRuleCreate(
                name="失鲜归零测试",
                rule_type="sell_put",
                exchange="binance",
                underlying="BTC",
                params={"min_net_apr_pct": 15, "capital_usdt": 100000},
                confirm_hits=2,
            ),
            now_ms=BASE_NOW_MS - HOUR_MS,
        )
        put_svc.chains[("binance", "BTC")] = (
            _make_bn_put_chain(now_ms=BASE_NOW_MS, as_of_ms=BASE_NOW_MS, bid=D(2000), ask=D(2040)),
            False,
        )
        await monitor.run_once()
        st = await repo.get_state(f"rule:{rule.id}")
        assert st is not None and st.hit_streak == 1

        # 第 2 轮陈旧 -> hit_streak 归零
        clock[0] += 5.0
        t2 = int(clock[0] * 1000)
        put_svc.chains[("binance", "BTC")] = (
            _make_bn_put_chain(now_ms=t2, as_of_ms=t2, bid=D(2000), ask=D(2040)),
            True,
        )
        await monitor.run_once()
        st = await repo.get_state(f"rule:{rule.id}")
        assert st is not None and st.hit_streak == 0

        # 第 3 轮新鲜 -> hit_streak=1，不发飞书
        clock[0] += 5.0
        t3 = int(clock[0] * 1000)
        put_svc.chains[("binance", "BTC")] = (
            _make_bn_put_chain(now_ms=t3, as_of_ms=t3, bid=D(2000), ask=D(2040)),
            False,
        )
        await monitor.run_once()
        assert len(feishu.sent) == 0

        # 第 4 轮新时间戳 -> hit_streak=2，实发！
        clock[0] += 5.0
        t4 = int(clock[0] * 1000)
        put_svc.chains[("binance", "BTC")] = (
            _make_bn_put_chain(now_ms=t4, as_of_ms=t4, bid=D(2000), ask=D(2040)),
            False,
        )
        await monitor.run_once()
        assert len(feishu.sent) == 1

        # 配置损坏时：保护性停机（0 上游外呼），但已过期持仓仍推进至 expired（无事件）
        pos_exp = await repo.create_position(
            OptionsPositionCreate(
                exchange="binance",
                underlying="BTC",
                symbol="BTC-EXPIRED-P",
                side="PUT",
                position_side="short",
                strike=D(70000),
                expiry_ms=t4 - 1000,
                unit=D(1),
                settlement_type="linear",
                quantity_contracts=D(1),
                entry_price_usd=D(500),
                opened_at_ms=t4 - DAY_MS,
            ),
            contract_verified=True,
            now_ms=t4,
        )
        await conn.execute(
            "INSERT OR REPLACE INTO app_settings (key, payload) VALUES (?, ?)",
            ("options_radar_monitor", "{broken-json"),
        )
        await conn.commit()
        put_svc.calls.clear()
        r_corrupt = await monitor.run_once()
        assert r_corrupt["ok"] is False
        assert r_corrupt["mode"] == "disabled"
        assert r_corrupt["upstream_calls"] == 0
        assert r_corrupt["expired_transitioned"] == 1
        assert put_svc.calls == []
        p_after = await repo.get_position(pos_exp.id)
        assert p_after is not None and p_after.status == "expired"
        status_corrupt = await monitor.get_status()
        assert status_corrupt.last_cycle_error == "settings_corrupted"
    finally:
        await conn.close()


async def test_run_loop_propagates_cancelled_error() -> None:
    """run_loop 必须原样透传 asyncio.CancelledError 并重置 running 状态。"""
    repo, conn = await _open_repo()
    try:
        put_svc = FakePutService()
        radar_svc = FakeRadarService()
        feishu = FakeFeishuNotifier()
        monitor = OptionsRadarMonitor(
            repo,
            put_svc,  # type: ignore[arg-type]
            radar_svc,  # type: ignore[arg-type]
            feishu,  # type: ignore[arg-type]
            env_monitor_enabled=True,
            wall=lambda: BASE_NOW_MS / 1000.0,
            beat_fn=lambda _name, _ok: None,
        )
        stop_event = asyncio.Event()
        task = asyncio.create_task(monitor.run_loop(stop_event))
        await asyncio.sleep(0.05)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert (await monitor.get_status()).running is False
    finally:
        await conn.close()


# ======================================================================
# 三、WP-M3B 审查闭环专项回归测试
# ======================================================================


def test_regression_1_okx_inverse_usdt_fee_implied_spot_conversion_and_fallback() -> None:
    """回归 #1：OKX 反向持仓 USDT 手续费按入场隐含汇率精确换算原币费；无法换算时停用价格触发。"""
    # 入场价 0.05 BTC = $3000 -> 入场隐含汇率 60,000 USD/BTC
    # 手续费 60 USDT -> 换算原币费 = 60 / 60000 = 0.001 BTC
    # 现平仓 ask = 0.04 BTC -> 原币净盈亏 = 0.05 - 0.04 - 0.001 = 0.009 BTC (+18.0%)
    pos = _pos_record(
        id="okx_usdt_fee_1",
        exchange="okx",
        underlying="BTC",
        symbol="BTC-USD-260630-75000-P",
        side="PUT",
        position_side="short",
        strike=D(75000),
        unit=D(1),
        settlement_type="inverse",
        contract_verified=True,
        quantity_contracts=D(1),
        entry_price_usd=D(3000),
        entry_native_price=D("0.05"),
        entry_fee_amount=D(60),
        entry_fee_currency="USDT",
        take_profit_pct=D(19),  # 若旧代码把 USDT 手续费静默置零，算成 +20% 就会误触发止盈！
        stop_loss_pct=D(50),
        itm_alert_buffer_pct=None,
        max_abs_delta_alert=None,
    )
    chain = _make_okx_inverse_chain(
        spot=D(80000),
        strike=D(75000),
        native_bid=D("0.039"),
        native_ask=D("0.04"),
        unit=D(1),
    )

    val, exact_pct = valuate_position_with_exact(
        pos, chain=chain, chain_stale=False, now_ms=BASE_NOW_MS
    )
    assert val.quote_available is True
    assert val.pnl_basis_currency == "BTC"
    assert val.unrealized_pnl_native == D("0.009")
    assert val.unrealized_pnl_usd == D("720")  # 0.009 * 80000
    assert val.pnl_pct == pytest.approx(18.0, abs=1e-12)
    assert exact_pct == D("18")
    assert any("入场隐含汇率" in w and "60,000" in w for w in val.warnings)

    # 18.0% < 19% -> 绝不误触发止盈！
    assert (
        evaluate_position_market_triggers(
            pos, val, chain_as_of_ms=chain.as_of_ms, exact_pnl_pct=exact_pct
        )
        == []
    )
    # 调低阈值至 18% -> 精准触发止盈
    pos_tp18 = pos.model_copy(update={"take_profit_pct": D(18)})
    triggers_tp18 = evaluate_position_market_triggers(
        pos_tp18, val, chain_as_of_ms=chain.as_of_ms, exact_pnl_pct=exact_pct
    )
    assert [t.trigger_kind for t in triggers_tp18] == ["take_profit"]

    # entry_price_usd <= 0 导致无法计算合法入场隐含汇率 -> pnl_basis_currency='unknown'，停用价格触发
    pos_bad_usd = pos.model_copy(update={"entry_price_usd": D(0), "take_profit_pct": D(1)})
    val_bad, exact_bad = valuate_position_with_exact(
        pos_bad_usd, chain=chain, chain_stale=False, now_ms=BASE_NOW_MS
    )
    assert val_bad.quote_available is True
    assert val_bad.pnl_basis_currency == "unknown"
    assert val_bad.pnl_pct is None
    assert val_bad.unrealized_pnl_native is None
    assert exact_bad is None
    assert any("无法按入场隐含汇率换算" in w for w in val_bad.warnings)
    assert (
        evaluate_position_market_triggers(
            pos_bad_usd, val_bad, chain_as_of_ms=chain.as_of_ms, exact_pnl_pct=exact_bad
        )
        == []
    )


async def test_regression_2_expired_transitions_unconditionally_when_budget_exhausted() -> None:
    """回归 #2：实发预算耗尽时，所有已到期持仓仍必须在本轮内无条件完成 open -> expired。"""
    repo, conn = await _open_repo()
    try:
        clock = [BASE_NOW_MS / 1000.0]
        put_svc = FakePutService()
        radar_svc = FakeRadarService()
        feishu = FakeFeishuNotifier()
        await repo.save_settings(OptionsMonitorSettings(enabled=True, max_notifications_per_cycle=1))

        monitor = OptionsRadarMonitor(
            repo,
            put_svc,  # type: ignore[arg-type]
            radar_svc,  # type: ignore[arg-type]
            feishu,  # type: ignore[arg-type]
            env_monitor_enabled=True,
            env_notify_enabled=True,
            feishu_live_send_enabled=True,
            feishu_webhook_configured=True,
            wall=lambda: clock[0],
        )

        # 创建 2 笔均已到期且开启提醒的持仓，预算仅有 1 个名额
        p1 = await repo.create_position(
            OptionsPositionCreate(
                exchange="binance",
                underlying="BTC",
                symbol="BTC-EXP-1-P",
                side="PUT",
                position_side="short",
                strike=D(70000),
                expiry_ms=BASE_NOW_MS - 120_000,
                unit=D(1),
                settlement_type="linear",
                quantity_contracts=D(1),
                entry_price_usd=D(500),
                opened_at_ms=BASE_NOW_MS - DAY_MS,
            ),
            contract_verified=True,
            now_ms=BASE_NOW_MS - DAY_MS,
        )
        p2 = await repo.create_position(
            OptionsPositionCreate(
                exchange="binance",
                underlying="BTC",
                symbol="BTC-EXP-2-P",
                side="PUT",
                position_side="short",
                strike=D(71000),
                expiry_ms=BASE_NOW_MS - 60_000,
                unit=D(1),
                settlement_type="linear",
                quantity_contracts=D(1),
                entry_price_usd=D(500),
                opened_at_ms=BASE_NOW_MS - DAY_MS,
            ),
            contract_verified=True,
            now_ms=BASE_NOW_MS - DAY_MS,
        )

        res = await monitor.run_once()
        assert res["expired_transitioned"] == 2
        assert res["live_sent"] == 1
        assert len(feishu.sent) == 1

        p1_after = await repo.get_position(p1.id)
        p2_after = await repo.get_position(p2.id)
        assert p1_after is not None and p1_after.status == "expired"
        assert p2_after is not None and p2_after.status == "expired"
    finally:
        await conn.close()


async def test_regression_3_unified_priority_stop_loss_beats_24h_warn_without_consuming_dte() -> (
    None
):
    """回归 #3：阶段 1 的 24h warn 与阶段 2 的 stop_loss critical 抢唯一 1 名额时 critical 胜出且 24h 不被消耗。"""
    repo, conn = await _open_repo()
    try:
        clock = [BASE_NOW_MS / 1000.0]
        put_svc = FakePutService()
        radar_svc = FakeRadarService()
        feishu = FakeFeishuNotifier()
        await repo.save_settings(OptionsMonitorSettings(enabled=True, max_notifications_per_cycle=1))

        monitor = OptionsRadarMonitor(
            repo,
            put_svc,  # type: ignore[arg-type]
            radar_svc,  # type: ignore[arg-type]
            feishu,  # type: ignore[arg-type]
            env_monitor_enabled=True,
            env_notify_enabled=True,
            feishu_live_send_enabled=True,
            feishu_webhook_configured=True,
            wall=lambda: clock[0],
        )

        # 持仓 A：距到期 20h -> 阶段 1 触发 24h warn
        pos_24h = await repo.create_position(
            OptionsPositionCreate(
                exchange="binance",
                underlying="BTC",
                symbol="BTC-260616-70000-P",
                side="PUT",
                position_side="short",
                strike=D(70000),
                expiry_ms=BASE_NOW_MS + 20 * HOUR_MS,
                unit=D(1),
                settlement_type="linear",
                quantity_contracts=D(1),
                entry_price_usd=D(500),
                remind_dte_hours=[24, 4],
            ),
            contract_verified=True,
            now_ms=BASE_NOW_MS - DAY_MS,
        )
        # 持仓 B：阶段 2 触发 stop_loss critical
        pos_sl = await repo.create_position(
            OptionsPositionCreate(
                exchange="binance",
                underlying="BTC",
                symbol="BTC-260630-75000-P",
                side="PUT",
                position_side="short",
                strike=D(75000),
                expiry_ms=BASE_NOW_MS + 15 * DAY_MS,
                unit=D(1),
                settlement_type="linear",
                quantity_contracts=D(1),
                entry_price_usd=D(1000),
                stop_loss_pct=D(50),
                remind_dte_hours=[],
            ),
            contract_verified=True,
            now_ms=BASE_NOW_MS - DAY_MS,
        )

        put_svc.chains[("binance", "BTC")] = (
            _make_bn_put_chain(
                now_ms=BASE_NOW_MS,
                as_of_ms=BASE_NOW_MS,
                spot=D(80000),
                strike=D(75000),
                bid=D(2400),
                ask=D(2500),  # 浮亏 -150% -> stop_loss critical
            ),
            False,
        )

        r1 = await monitor.run_once()
        assert r1["live_sent"] == 1
        assert len(feishu.sent) == 1
        events1 = await repo.list_events()
        assert len(events1) == 1
        assert events1[0].source_id == pos_sl.id
        assert events1[0].trigger_kind == "stop_loss"
        assert events1[0].severity == "critical"

        # 未入选预算的 24h 里程碑绝未被消耗！
        pos_24h_after_r1 = await repo.get_position(pos_24h.id)
        assert pos_24h_after_r1 is not None
        assert pos_24h_after_r1.dte_notified_hours == []

        # 下一轮（stop_loss 在冷却中）：预算释放给 24h warn，顺利发出并记录 24h 里程碑
        clock[0] += 60.0
        t2 = int(clock[0] * 1000)
        put_svc.chains[("binance", "BTC")] = (
            _make_bn_put_chain(now_ms=t2, as_of_ms=t2, bid=D(2400), ask=D(2500)),
            False,
        )
        r2 = await monitor.run_once()
        assert r2["live_sent"] == 1
        pos_24h_after_r2 = await repo.get_position(pos_24h.id)
        assert pos_24h_after_r2 is not None
        assert pos_24h_after_r2.dte_notified_hours == [24]
    finally:
        await conn.close()


async def test_regression_4_per_item_exception_isolation_preserves_other_stop_loss(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """回归 #4：单条规则或单笔持仓算术/数据异常被隔离，不影响同轮其他止损告警与页面估值。"""
    repo, conn = await _open_repo()
    try:
        clock = [BASE_NOW_MS / 1000.0]
        put_svc = FakePutService()
        radar_svc = FakeRadarService()
        feishu = FakeFeishuNotifier()
        monitor = OptionsRadarMonitor(
            repo,
            put_svc,  # type: ignore[arg-type]
            radar_svc,  # type: ignore[arg-type]
            feishu,  # type: ignore[arg-type]
            env_monitor_enabled=True,
            env_notify_enabled=True,
            feishu_live_send_enabled=True,
            feishu_webhook_configured=True,
            wall=lambda: clock[0],
        )

        bad_rule = await repo.create_rule(
            OptionsAlertRuleCreate(
                name="会抛算术异常的规则",
                rule_type="sell_put",
                exchange="binance",
                underlying="BTC",
                params={"min_net_apr_pct": 15, "capital_usdt": 100000},
                confirm_hits=1,
            ),
            now_ms=BASE_NOW_MS - HOUR_MS,
        )
        bad_pos = await repo.create_position(
            OptionsPositionCreate(
                exchange="binance",
                underlying="BTC",
                symbol="BTC-260630-75000-P",
                side="PUT",
                position_side="short",
                strike=D(75000),
                expiry_ms=BASE_NOW_MS + 15 * DAY_MS,
                unit=D(1),
                settlement_type="linear",
                quantity_contracts=D(1),
                entry_price_usd=D(1000),
                stop_loss_pct=D(50),
            ),
            contract_verified=True,
            now_ms=BASE_NOW_MS - DAY_MS,
        )
        good_pos = await repo.create_position(
            OptionsPositionCreate(
                exchange="binance",
                underlying="BTC",
                symbol="BTC-260630-75000-P",
                side="PUT",
                position_side="short",
                strike=D(75000),
                expiry_ms=BASE_NOW_MS + 15 * DAY_MS,
                unit=D(1),
                settlement_type="linear",
                quantity_contracts=D(1),
                entry_price_usd=D(1000),
                stop_loss_pct=D(50),
            ),
            contract_verified=True,
            now_ms=BASE_NOW_MS - DAY_MS,
        )

        put_svc.chains[("binance", "BTC")] = (
            _make_bn_put_chain(
                now_ms=BASE_NOW_MS,
                as_of_ms=BASE_NOW_MS,
                bid=D(2400),
                ask=D(2500),
            ),
            False,
        )

        import app.services.options.monitor_service as ms_mod

        orig_eval_rule = ms_mod.evaluate_rule
        orig_val_exact = ms_mod.valuate_position_with_exact
        orig_val = ms_mod.valuate_position

        def _boom_rule(rule: OptionsAlertRuleRecord, **kwargs: Any) -> Any:
            if rule.id == bad_rule.id:
                raise ZeroDivisionError("simulated bad rule")
            return orig_eval_rule(rule, **kwargs)

        def _boom_val_exact(pos: OptionsPositionRecord, **kwargs: Any) -> Any:
            if pos.id == bad_pos.id:
                raise ValueError("simulated bad pos")
            return orig_val_exact(pos, **kwargs)

        def _boom_val(pos: OptionsPositionRecord, **kwargs: Any) -> Any:
            if pos.id == bad_pos.id:
                raise ValueError("simulated bad pos page")
            return orig_val(pos, **kwargs)

        monkeypatch.setattr(ms_mod, "evaluate_rule", _boom_rule)
        monkeypatch.setattr(ms_mod, "valuate_position_with_exact", _boom_val_exact)
        monkeypatch.setattr(ms_mod, "valuate_position", _boom_val)

        res = await monitor.run_once()
        assert res["ok"] is True
        assert res["live_sent"] == 1
        events = await repo.list_events()
        assert len(events) == 1
        assert events[0].source_id == good_pos.id
        assert events[0].trigger_kind == "stop_loss"

        # valuate_positions 单笔异常也不应拖垮整页
        page = await monitor.valuate_positions([bad_pos, good_pos])
        assert len(page) == 2
        assert page[0].valuation is not None and page[0].valuation.quote_available is False
        assert page[1].valuation is not None and page[1].valuation.quote_available is True
    finally:
        await conn.close()


async def test_regression_5_obs_watermark_rollback_a_b_a_does_not_forge_confirm_hits() -> None:
    """回归 #5：单源 A->B->A 与多源任一源回退绝不伪递增 hit_streak，仅单调前进时计数。"""
    # 纯函数多源解析与单调校验（兼容 : 与 =）
    assert parse_obs_timestamps("bn=2000|okx=1500") == {"bn": 2000, "okx": 1500}
    ok1, wm1 = advance_obs_watermark({}, "bn:1000|okx:1000")
    assert ok1 is True and wm1 == {"bn": 1000, "okx": 1000}
    # bn 前进但 okx 回退 -> 拒绝递增
    ok_back, wm_back = advance_obs_watermark(wm1, "bn:2000|okx:900")
    assert ok_back is False and wm_back == {"bn": 1000, "okx": 1000}
    # bn 前进且 okx 持平 -> 允许递增
    ok_fwd, wm_fwd = advance_obs_watermark(wm1, "bn:2000|okx:1000")
    assert ok_fwd is True and wm_fwd == {"bn": 2000, "okx": 1000}
    # 回退回 1000 -> 拒绝递增
    ok_aba, wm_aba = advance_obs_watermark(wm_fwd, "bn:1000|okx:1000")
    assert ok_aba is False and wm_aba == {"bn": 2000, "okx": 1000}

    # 端到端服务测试：confirm_hits=3，A(1000) -> B(2000) -> A(1000) 绝不触发，C(3000) 才触发
    repo, conn = await _open_repo()
    try:
        clock = [BASE_NOW_MS / 1000.0]
        put_svc = FakePutService()
        radar_svc = FakeRadarService()
        feishu = FakeFeishuNotifier()
        monitor = OptionsRadarMonitor(
            repo,
            put_svc,  # type: ignore[arg-type]
            radar_svc,  # type: ignore[arg-type]
            feishu,  # type: ignore[arg-type]
            env_monitor_enabled=True,
            env_notify_enabled=True,
            feishu_live_send_enabled=True,
            feishu_webhook_configured=True,
            wall=lambda: clock[0],
        )
        rule = await repo.create_rule(
            OptionsAlertRuleCreate(
                name="防回退防抖规则",
                rule_type="sell_put",
                exchange="binance",
                underlying="BTC",
                params={"min_net_apr_pct": 15, "capital_usdt": 100000},
                confirm_hits=3,
            ),
            now_ms=BASE_NOW_MS - HOUR_MS,
        )

        ts_a = BASE_NOW_MS - 10_000
        ts_b = BASE_NOW_MS - 5_000
        ts_c = BASE_NOW_MS

        # 第 1 轮：A -> hit_streak=1
        put_svc.chains[("binance", "BTC")] = (
            _make_bn_put_chain(now_ms=BASE_NOW_MS, as_of_ms=ts_a, bid=D(2000), ask=D(2040)),
            False,
        )
        await monitor.run_once()
        st1 = await repo.get_state(f"rule:{rule.id}")
        assert st1 is not None and st1.hit_streak == 1

        # 第 2 轮：B (> A) -> hit_streak=2
        put_svc.chains[("binance", "BTC")] = (
            _make_bn_put_chain(now_ms=BASE_NOW_MS, as_of_ms=ts_b, bid=D(2000), ask=D(2040)),
            False,
        )
        await monitor.run_once()
        st2 = await repo.get_state(f"rule:{rule.id}")
        assert st2 is not None and st2.hit_streak == 2

        # 第 3 轮：回退回 A (< B) -> hit_streak 保持 2，绝不触发！
        put_svc.chains[("binance", "BTC")] = (
            _make_bn_put_chain(now_ms=BASE_NOW_MS, as_of_ms=ts_a, bid=D(2000), ask=D(2040)),
            False,
        )
        r3 = await monitor.run_once()
        assert r3["live_sent"] == 0
        assert len(feishu.sent) == 0
        st3 = await repo.get_state(f"rule:{rule.id}")
        assert st3 is not None and st3.hit_streak == 2

        # 第 4 轮：真正新快照 C (> B) -> hit_streak=3 -> 实发！
        put_svc.chains[("binance", "BTC")] = (
            _make_bn_put_chain(now_ms=BASE_NOW_MS, as_of_ms=ts_c, bid=D(2000), ask=D(2040)),
            False,
        )
        r4 = await monitor.run_once()
        assert r4["live_sent"] == 1
        assert len(feishu.sent) == 1
    finally:
        await conn.close()


async def test_regression_6_delivery_error_classification_conservative_defaults() -> None:
    """回归 #6：HTTP 5xx/429/网络/未知异常一律保留 delivery_unknown；仅明确 4xx 拒收/无效 URL 标 failed。"""
    req = httpx.Request("POST", "https://open.feishu.cn/open-apis/bot/v2/hook/test")
    err_500 = httpx.HTTPStatusError("500", request=req, response=httpx.Response(500, request=req))
    err_502 = httpx.HTTPStatusError("502", request=req, response=httpx.Response(502, request=req))
    err_429 = httpx.HTTPStatusError("429", request=req, response=httpx.Response(429, request=req))
    err_400 = httpx.HTTPStatusError("400", request=req, response=httpx.Response(400, request=req))
    err_403 = httpx.HTTPStatusError("403", request=req, response=httpx.Response(403, request=req))

    assert _is_definitive_non_delivery_error(err_500) is False
    assert _is_definitive_non_delivery_error(err_502) is False
    assert _is_definitive_non_delivery_error(err_429) is False
    assert _is_definitive_non_delivery_error(TimeoutError()) is False
    assert _is_definitive_non_delivery_error(httpx.ReadTimeout("timeout", request=req)) is False
    assert _is_definitive_non_delivery_error(httpx.ConnectError("net", request=req)) is False
    assert _is_definitive_non_delivery_error(httpx.RemoteProtocolError("eof", request=req)) is False
    assert _is_definitive_non_delivery_error(RuntimeError("unexpected unknown failure")) is False
    assert (
        _is_definitive_non_delivery_error(
            RuntimeError("Feishu webhook send text failed: HTTP 503")
        )
        is False
    )
    assert (
        _is_definitive_non_delivery_error(
            RuntimeError("Feishu webhook send text failed: HTTP 429")
        )
        is False
    )

    assert _is_definitive_non_delivery_error(err_400) is True
    assert _is_definitive_non_delivery_error(err_403) is True
    assert _is_definitive_non_delivery_error(ValueError("bad url")) is True
    assert _is_definitive_non_delivery_error(httpx.InvalidURL("bad")) is True
    assert _is_definitive_non_delivery_error(httpx.UnsupportedProtocol("ftp://x")) is True
    assert (
        _is_definitive_non_delivery_error(
            RuntimeError("Feishu webhook send text request failed: UnsupportedProtocol")
        )
        is True
    )
    assert (
        _is_definitive_non_delivery_error(
            RuntimeError("Feishu webhook send text failed: code=19024, message=bad sign")
        )
        is True
    )

    # 端到端验证：HTTP 500 -> delivery_unknown；HTTP 400 -> failed
    for injected_err, expected_status in (
        (err_500, "delivery_unknown"),
        (err_400, "failed"),
    ):
        repo, conn = await _open_repo()
        try:
            put_svc = FakePutService()
            radar_svc = FakeRadarService()
            feishu = FakeFeishuNotifier()
            feishu.error = injected_err
            monitor = OptionsRadarMonitor(
                repo,
                put_svc,  # type: ignore[arg-type]
                radar_svc,  # type: ignore[arg-type]
                feishu,  # type: ignore[arg-type]
                env_monitor_enabled=True,
                env_notify_enabled=True,
                feishu_live_send_enabled=True,
                feishu_webhook_configured=True,
                wall=lambda: BASE_NOW_MS / 1000.0,
            )
            await repo.create_rule(
                OptionsAlertRuleCreate(
                    name="投递错误分类测试",
                    rule_type="sell_put",
                    exchange="binance",
                    underlying="BTC",
                    params={"min_net_apr_pct": 15, "capital_usdt": 100000},
                    confirm_hits=1,
                ),
                now_ms=BASE_NOW_MS - HOUR_MS,
            )
            put_svc.chains[("binance", "BTC")] = (
                _make_bn_put_chain(
                    now_ms=BASE_NOW_MS, as_of_ms=BASE_NOW_MS, bid=D(2000), ask=D(2040)
                ),
                False,
            )
            res = await monitor.run_once()
            assert res["ok"] is False
            assert res["delivery_ok"] is False
            events = await repo.list_events()
            assert len(events) == 1
            assert events[0].delivery_status == expected_status
        finally:
            await conn.close()


async def test_regression_7_resolve_position_contract_freshness_and_expiry_guards() -> None:
    """回归 #7：resolve_position_contract 严格拒绝陈旧链、超前>15s、身份不匹配及已到期合约。"""
    repo, conn = await _open_repo()
    try:
        put_svc = FakePutService()
        radar_svc = FakeRadarService()
        feishu = FakeFeishuNotifier()
        monitor = OptionsRadarMonitor(
            repo,
            put_svc,  # type: ignore[arg-type]
            radar_svc,  # type: ignore[arg-type]
            feishu,  # type: ignore[arg-type]
            wall=lambda: BASE_NOW_MS / 1000.0,
        )
        draft = OptionsPositionCreate(
            exchange="binance",
            underlying="BTC",
            symbol="BTC-260630-75000-P",
            side="PUT",
            position_side="short",
            strike=D(75000),
            expiry_ms=BASE_NOW_MS + 15 * DAY_MS,
            unit=D(1),
            settlement_type="linear",
            quantity_contracts=D(1),
            entry_price_usd=D(1000),
        )

        # 1. stale=True -> False
        put_svc.chains[("binance", "BTC")] = (
            _make_bn_put_chain(now_ms=BASE_NOW_MS, as_of_ms=BASE_NOW_MS),
            True,
        )
        _, ok_stale = await monitor.resolve_position_contract(draft)
        assert ok_stale is False

        # 2. 快照年龄 30_001ms (> 30s) -> False
        put_svc.chains[("binance", "BTC")] = (
            _make_bn_put_chain(now_ms=BASE_NOW_MS, as_of_ms=BASE_NOW_MS - 30_001),
            False,
        )
        _, ok_old = await monitor.resolve_position_contract(draft)
        assert ok_old is False

        # 3. 快照超前 15_001ms (> 15s) -> False；超前 10_000ms (<= 15s) -> True
        put_svc.chains[("binance", "BTC")] = (
            _make_bn_put_chain(now_ms=BASE_NOW_MS, as_of_ms=BASE_NOW_MS + 15_001),
            False,
        )
        _, ok_too_future = await monitor.resolve_position_contract(draft)
        assert ok_too_future is False

        put_svc.chains[("binance", "BTC")] = (
            _make_bn_put_chain(now_ms=BASE_NOW_MS, as_of_ms=BASE_NOW_MS + 10_000),
            False,
        )
        _, ok_mild_future = await monitor.resolve_position_contract(draft)
        assert ok_mild_future is True

        # 4. 合约已到期（expiry_ms <= now_ms） -> False
        put_svc.chains[("binance", "BTC")] = (
            _make_bn_put_chain(
                now_ms=BASE_NOW_MS,
                as_of_ms=BASE_NOW_MS,
                expiry_ms=BASE_NOW_MS,
            ),
            False,
        )
        _, ok_expired = await monitor.resolve_position_contract(draft)
        assert ok_expired is False
    finally:
        await conn.close()


def test_regression_8_arb_rules_freshness_boundaries_via_m3_entry() -> None:
    """回归 #8：通过 M3 evaluate_rule 入口验证三类套利规则 30s/180s/超限 1ms/超前/stale 边界拦截。"""
    # 1. arb_cross：恰到 30_000ms 通过，30_001ms / 未来超前 / stale=True 拦截
    exp_arb = BASE_NOW_MS + 15 * DAY_MS
    cross_rule = _rule_record(
        rule_type="arb_cross",
        exchange="both",
        underlying="BTC",
        params={"direction": "sell_binance_buy_okx", "min_spot_hedged_edge_usd": 50},
    )
    bn_30s = _make_bn_put_chain(
        now_ms=BASE_NOW_MS,
        as_of_ms=BASE_NOW_MS - 30_000,
        expiry_ms=exp_arb,
        strike=D(75000),
        bid=D(2400),
        ask=D(2440),
        delta=-0.25,
    )
    okx_30s = _make_okx_inverse_chain(
        now_ms=BASE_NOW_MS,
        as_of_ms=BASE_NOW_MS - 30_000,
        expiry_ms=exp_arb,
        strike=D(75000),
        spot=D(80000),
        native_bid=D("0.0245"),
        native_ask=D("0.0250"),
        delta=-0.25,
    )
    out_cross_exact = evaluate_rule(
        cross_rule,
        chains={("binance", "BTC"): (bn_30s, False), ("okx", "BTC"): (okx_30s, False)},
        benchmarks={},
        perps={},
        now_ms=BASE_NOW_MS,
    )
    assert out_cross_exact.matched is True and out_cross_exact.skip_reason is None

    # 超限 1ms (30_001ms)
    bn_30s_1 = _make_bn_put_chain(
        now_ms=BASE_NOW_MS,
        as_of_ms=BASE_NOW_MS - 30_001,
        expiry_ms=exp_arb,
        strike=D(75000),
        bid=D(2400),
        ask=D(2440),
        delta=-0.25,
    )
    out_cross_over = evaluate_rule(
        cross_rule,
        chains={("binance", "BTC"): (bn_30s_1, False), ("okx", "BTC"): (okx_30s, False)},
        benchmarks={},
        perps={},
        now_ms=BASE_NOW_MS,
    )
    assert out_cross_over.matched is False and out_cross_over.skip_reason is not None

    # 未来时间戳超前 1ms 与 stale=True
    bn_future = _make_bn_put_chain(
        now_ms=BASE_NOW_MS,
        as_of_ms=BASE_NOW_MS + 1,
        expiry_ms=exp_arb,
        strike=D(75000),
        bid=D(2400),
        ask=D(2440),
        delta=-0.25,
    )
    assert (
        evaluate_rule(
            cross_rule,
            chains={("binance", "BTC"): (bn_future, False), ("okx", "BTC"): (okx_30s, False)},
            benchmarks={},
            perps={},
            now_ms=BASE_NOW_MS,
        ).skip_reason
        is not None
    )
    assert (
        evaluate_rule(
            cross_rule,
            chains={("binance", "BTC"): (bn_30s, True), ("okx", "BTC"): (okx_30s, False)},
            benchmarks={},
            perps={},
            now_ms=BASE_NOW_MS,
        ).skip_reason
        is not None
    )

    # 2. arb_parity：BBO 30s/30_001ms、stale=True 及 funding 180_000ms vs 180_001ms 边界
    exp_par = BASE_NOW_MS + 20 * DAY_MS

    def _par_chain(as_of: int) -> ChainSnapshot:
        return ChainSnapshot(
            exchange="binance",
            underlying="BTC",
            as_of_ms=as_of,
            index_price=D(80000),
            index_time_ms=as_of,
            quotes=(
                Quote(
                    instrument=_make_inst(
                        symbol="BTC-260705-80000-C",
                        side="CALL",
                        expiry_ms=exp_par,
                        strike=D(80000),
                    ),
                    bid=D(4200),
                    ask=D(4240),
                    mark=D(4220),
                    mark_iv=0.60,
                    delta=0.52,
                ),
                Quote(
                    instrument=_make_inst(
                        symbol="BTC-260705-80000-P",
                        side="PUT",
                        expiry_ms=exp_par,
                        strike=D(80000),
                    ),
                    bid=D(2960),
                    ask=D(3000),
                    mark=D(2980),
                    mark_iv=0.60,
                    delta=-0.48,
                ),
            ),
        )

    par_rule = _rule_record(
        rule_type="arb_parity",
        exchange="binance",
        underlying="BTC",
        params={
            "min_basis_net_apr_pct": 5,
            "min_combined_ref_apr_pct": 5,
            "match_mode": "all",
        },
    )
    perp_ok = PerpLegSummary(
        exchange="binance",
        underlying="BTC",
        symbol="BTCUSDT",
        bid=D(79990),
        ask=D(80000),
        bbo_as_of_ms=BASE_NOW_MS - 30_000,
        funding_apr_pct=-10.0,
        funding_as_of_ms=BASE_NOW_MS - 180_000,  # 恰到 180s 上限
    )
    out_par_exact = evaluate_rule(
        par_rule,
        chains={("binance", "BTC"): (_par_chain(BASE_NOW_MS - 30_000), False)},
        benchmarks={},
        perps={("binance", "BTC"): (perp_ok, False, ())},
        now_ms=BASE_NOW_MS,
    )
    assert out_par_exact.matched is True

    # funding 超限 1ms (180_001ms) -> 屏蔽 funding -> match_mode='all' 拦截
    perp_fund_stale = perp_ok.model_copy(update={"funding_as_of_ms": BASE_NOW_MS - 180_001})
    out_par_fund_stale = evaluate_rule(
        par_rule,
        chains={("binance", "BTC"): (_par_chain(BASE_NOW_MS - 30_000), False)},
        benchmarks={},
        perps={("binance", "BTC"): (perp_fund_stale, False, ())},
        now_ms=BASE_NOW_MS,
    )
    assert out_par_fund_stale.matched is False

    # 永续 BBO 超限 1ms (30_001ms) 或 perp_stale=True -> skip
    perp_bbo_stale = perp_ok.model_copy(update={"bbo_as_of_ms": BASE_NOW_MS - 30_001})
    assert (
        evaluate_rule(
            par_rule,
            chains={("binance", "BTC"): (_par_chain(BASE_NOW_MS - 30_000), False)},
            benchmarks={},
            perps={("binance", "BTC"): (perp_bbo_stale, False, ())},
            now_ms=BASE_NOW_MS,
        ).skip_reason
        is not None
    )
    assert (
        evaluate_rule(
            par_rule,
            chains={("binance", "BTC"): (_par_chain(BASE_NOW_MS), False)},
            benchmarks={},
            perps={("binance", "BTC"): (perp_ok, True, ())},
            now_ms=BASE_NOW_MS,
        ).skip_reason
        is not None
    )

    # 3. arb_calendar：30_000ms 通过，30_001ms 与 stale=True 拦截
    near_exp = BASE_NOW_MS + 7 * DAY_MS
    far_exp = BASE_NOW_MS + 30 * DAY_MS

    def _cal_chain(as_of: int) -> ChainSnapshot:
        return ChainSnapshot(
            exchange="binance",
            underlying="BTC",
            as_of_ms=as_of,
            index_price=D(80000),
            index_time_ms=as_of,
            quotes=(
                Quote(
                    instrument=_make_inst(
                        symbol="BTC-260622-80000-C",
                        side="CALL",
                        expiry_ms=near_exp,
                        strike=D(80000),
                    ),
                    bid=D(2600),
                    ask=D(2650),
                    mark=D(2625),
                    bid_iv=0.95,
                    ask_iv=0.96,
                    mark_iv=0.95,
                    delta=0.52,
                ),
                Quote(
                    instrument=_make_inst(
                        symbol="BTC-260715-80000-C",
                        side="CALL",
                        expiry_ms=far_exp,
                        strike=D(80000),
                    ),
                    bid=D(3900),
                    ask=D(3950),
                    mark=D(3925),
                    bid_iv=0.58,
                    ask_iv=0.60,
                    mark_iv=0.60,
                    delta=0.55,
                ),
            ),
        )

    cal_rule = _rule_record(
        rule_type="arb_calendar",
        exchange="binance",
        underlying="BTC",
        params={"side": "CALL", "min_iv_spread_pts": 0.10, "require_entry_credit": False},
    )
    assert (
        evaluate_rule(
            cal_rule,
            chains={("binance", "BTC"): (_cal_chain(BASE_NOW_MS - 30_000), False)},
            benchmarks={},
            perps={},
            now_ms=BASE_NOW_MS,
        ).matched
        is True
    )
    assert (
        evaluate_rule(
            cal_rule,
            chains={("binance", "BTC"): (_cal_chain(BASE_NOW_MS - 30_001), False)},
            benchmarks={},
            perps={},
            now_ms=BASE_NOW_MS,
        ).skip_reason
        is not None
    )
    assert (
        evaluate_rule(
            cal_rule,
            chains={("binance", "BTC"): (_cal_chain(BASE_NOW_MS), True)},
            benchmarks={},
            perps={},
            now_ms=BASE_NOW_MS,
        ).skip_reason
        is not None
    )


async def test_regression_9_all_sources_failed_reports_unhealthy_beat_and_status() -> None:
    """回归 #9：全源拉取失败时 last_cycle_ok=False，经 beat(MONITOR_TASK_NAME, False) 上报监督器。"""
    repo, conn = await _open_repo()
    try:
        put_svc = FakePutService()
        put_svc.errors[("binance", "BTC")] = RuntimeError("exchange down")
        radar_svc = FakeRadarService()
        feishu = FakeFeishuNotifier()
        beats: list[tuple[str, bool]] = []

        monitor = OptionsRadarMonitor(
            repo,
            put_svc,  # type: ignore[arg-type]
            radar_svc,  # type: ignore[arg-type]
            feishu,  # type: ignore[arg-type]
            env_monitor_enabled=True,
            env_notify_enabled=True,
            feishu_live_send_enabled=True,
            feishu_webhook_configured=True,
            wall=lambda: BASE_NOW_MS / 1000.0,
            beat_fn=lambda name, ok: beats.append((name, ok)),
        )
        await repo.create_rule(
            OptionsAlertRuleCreate(
                name="全源故障检测规则",
                rule_type="sell_put",
                exchange="binance",
                underlying="BTC",
                params={"min_net_apr_pct": 15, "capital_usdt": 100000},
                confirm_hits=1,
            ),
            now_ms=BASE_NOW_MS - HOUR_MS,
        )

        stop_event = asyncio.Event()
        task = asyncio.create_task(monitor.run_loop(stop_event))
        for _ in range(50):
            if beats:
                break
            await asyncio.sleep(0.01)
        stop_event.set()
        await asyncio.wait_for(task, timeout=2.0)

        assert beats and beats[0] == (MONITOR_TASK_NAME, False)
        status = await monitor.get_status()
        assert status.last_cycle_ok is False
        assert status.last_cycle_error == "all_sources_failed"
    finally:
        await conn.close()


def test_regression_10_unrounded_decimal_pnl_pct_and_zero_strike_overflow_guards() -> None:
    """回归 #10：未舍入精确 Decimal 盈亏率防临界 float 舍入误触 + 零行权价/超大数安全降级。"""
    # 1. 临界舍入场景：entry = 3000, close = 1500.00000000000001
    #    精确盈亏率 = 49.999999999999999666...% < 50%，但 float(...) 会舍入成 50.0！
    pos = _pos_record(
        entry_price_usd=D("3000"),
        quantity_contracts=D(1),
        unit=D(1),
        take_profit_pct=D(50),
        stop_loss_pct=None,
        itm_alert_buffer_pct=None,
        max_abs_delta_alert=None,
    )
    chain_edge = _make_bn_put_chain(
        bid=D("1499"),
        ask=D("1500.00000000000001"),
    )
    val = valuate_position(pos, chain=chain_edge, chain_stale=False, now_ms=BASE_NOW_MS)
    assert val.pnl_pct == 50.0  # IEEE 754 float 展示确实舍入到 50.0
    # 但内部精确 Decimal < 50，绝不能误触发止盈！
    assert evaluate_position_market_triggers(pos, val, chain_as_of_ms=chain_edge.as_of_ms) == []

    # 2. 零行权价与极大数：绝不抛 ZeroDivisionError 或 InvalidOperation，安全返回不可用
    pos_zero_k = pos.model_copy(update={"strike": D(0)})
    val_zero_k = valuate_position(pos_zero_k, chain=chain_edge, chain_stale=False, now_ms=BASE_NOW_MS)
    assert val_zero_k.quote_available is False
    assert val_zero_k.itm_status == "unknown"

    pos_huge = pos.model_copy(update={"quantity_contracts": D("1e25")})
    val_huge = valuate_position(pos_huge, chain=chain_edge, chain_stale=False, now_ms=BASE_NOW_MS)
    assert val_huge.pnl_pct is None
    assert val_huge.pnl_basis_currency == "unknown"


async def test_regression_11_regime_degraded_ivr_only_and_change_only_channel_isolation() -> None:
    """回归 #11：degraded_data 阻断仅配 IVR 规则；trigger_on_change_only 按复合摘要与通道分离判定。"""
    # 1. 仅配置 min_ivr_pct（无 target_regimes）在 degraded_data 下也必须跳过
    bench, bn_chain = _make_regime_inputs(spot=D(80000), yesterday_close=D(80000), dvol_now=0.85)
    bench_degraded = VolatilityBenchmarkSnapshot(
        underlying=bench.underlying,
        as_of_ms=bench.as_of_ms,
        spot_candles=bench.spot_candles,
        dvol_daily=bench.dvol_daily,
        dvol_latest=bench.dvol_latest,
        dvol_latest_ms=bench.dvol_latest_ms,
        deribit_hv_15d=bench.deribit_hv_15d,
        deribit_summaries=bench.deribit_summaries,
        partial_warnings=("deribit_summaries_failed",),
    )
    ivr_only_rule = _rule_record(
        rule_type="regime_shift",
        exchange="both",
        underlying="BTC",
        params={"min_ivr_pct": 50},
    )
    out_deg = evaluate_rule(
        ivr_only_rule,
        chains={("binance", "BTC"): (bn_chain, False)},
        benchmarks={"BTC": (bench_degraded, False)},
        perps={},
        now_ms=BASE_NOW_MS,
    )
    assert out_deg.matched is False and out_deg.skip_reason is not None

    # 2. 同档位内 IVR 从未达标 (ivr_ok=0) 变为达标 (ivr_ok=1)，trigger_on_change_only 不被旧摘要压住；
    #    且 shadow 通道命中不会吞掉静默结束后的 live 首次触发，也不会在静默期重复刷 shadow。
    repo, conn = await _open_repo()
    try:
        quiet_ms = _utc8_ms(2026, 6, 15, 2, 0)
        quiet_ms_2 = _utc8_ms(2026, 6, 15, 4, 0)  # 静默期内且已过冷却
        awake_ms = _utc8_ms(2026, 6, 15, 9, 0)
        clock = [quiet_ms / 1000.0]

        await repo.save_settings(
            OptionsMonitorSettings(
                enabled=True,
                quiet_hours_enabled=True,
                quiet_start_hour_utc8=0,
                quiet_end_hour_utc8=8,
                quiet_allow_critical=True,
            )
        )
        put_svc = FakePutService()
        radar_svc = FakeRadarService()
        feishu = FakeFeishuNotifier()
        monitor = OptionsRadarMonitor(
            repo,
            put_svc,  # type: ignore[arg-type]
            radar_svc,  # type: ignore[arg-type]
            feishu,  # type: ignore[arg-type]
            env_monitor_enabled=True,
            env_notify_enabled=True,
            feishu_live_send_enabled=True,
            feishu_webhook_configured=True,
            wall=lambda: clock[0],
        )
        await repo.create_rule(
            OptionsAlertRuleCreate(
                name="波动率变化检测",
                rule_type="regime_shift",
                exchange="both",
                underlying="BTC",
                params={
                    "target_regimes": ["rich", "extreme_rich"],
                    "min_ivr_pct": 90.0,
                    "trigger_on_change_only": True,
                },
                confirm_hits=1,
                cooldown_minutes=30,
            ),
            now_ms=quiet_ms - HOUR_MS,
        )

        # 轮 1（静默期）：rich 档位但 IVR < 90（dvol=0.72 -> IVR 约 73%）-> 未达标 (ivr_ok=0)
        b_low, c_low = _make_regime_inputs(now_ms=quiet_ms, dvol_now=0.72)
        radar_svc.benchmark_provider.snapshots["BTC"] = (b_low, False)
        put_svc.chains[("binance", "BTC")] = (c_low, False)
        put_svc.chains[("okx", "BTC")] = (
            _make_okx_inverse_chain(now_ms=quiet_ms, as_of_ms=quiet_ms),
            False,
        )
        r_low = await monitor.run_once()
        assert r_low["shadow_recorded"] == 0

        # 轮 2（静默期）：同档位内 IVR 跃升至 100% (>= 90%, ivr_ok=1) -> 必须命中写 shadow！
        clock[0] += 5.0
        t2 = int(clock[0] * 1000)
        b_hi, c_hi = _make_regime_inputs(now_ms=t2, dvol_now=0.85)
        radar_svc.benchmark_provider.snapshots["BTC"] = (b_hi, False)
        put_svc.chains[("binance", "BTC")] = (c_hi, False)
        put_svc.chains[("okx", "BTC")] = (
            _make_okx_inverse_chain(now_ms=t2, as_of_ms=t2),
            False,
        )
        r_hi_shadow = await monitor.run_once()
        assert r_hi_shadow["shadow_recorded"] == 1
        assert len(feishu.sent) == 0

        # 轮 3（静默期，冷却已过，仍是同一档位+ivr_ok=1）-> shadow 摘要拦截，不重复刷 shadow！
        clock[0] = quiet_ms_2 / 1000.0
        b_hi2, c_hi2 = _make_regime_inputs(now_ms=quiet_ms_2, dvol_now=0.85)
        radar_svc.benchmark_provider.snapshots["BTC"] = (b_hi2, False)
        put_svc.chains[("binance", "BTC")] = (c_hi2, False)
        put_svc.chains[("okx", "BTC")] = (
            _make_okx_inverse_chain(now_ms=quiet_ms_2, as_of_ms=quiet_ms_2),
            False,
        )
        r_hi_shadow2 = await monitor.run_once()
        assert r_hi_shadow2["shadow_recorded"] == 0

        # 轮 4（静默结束，仍是同一档位+ivr_ok=1）-> live 摘要为空 -> 立刻实发！
        clock[0] = awake_ms / 1000.0
        b_hi3, c_hi3 = _make_regime_inputs(now_ms=awake_ms, dvol_now=0.85)
        radar_svc.benchmark_provider.snapshots["BTC"] = (b_hi3, False)
        put_svc.chains[("binance", "BTC")] = (c_hi3, False)
        put_svc.chains[("okx", "BTC")] = (
            _make_okx_inverse_chain(now_ms=awake_ms, as_of_ms=awake_ms),
            False,
        )
        r_live = await monitor.run_once()
        assert r_live["live_sent"] == 1
        assert len(feishu.sent) == 1
    finally:
        await conn.close()


async def test_regression_12_itm_recovery_resets_level_and_claim_time_freshness_recheck() -> None:
    """回归 #12：itm_risk 回 otm 重置 last_level 恢复升级能力；领用前超时失鲜与实时时钟复核。"""
    repo, conn = await _open_repo()
    try:
        clock = [BASE_NOW_MS / 1000.0]
        put_svc = FakePutService()
        radar_svc = FakeRadarService()
        feishu = FakeFeishuNotifier()
        monitor = OptionsRadarMonitor(
            repo,
            put_svc,  # type: ignore[arg-type]
            radar_svc,  # type: ignore[arg-type]
            feishu,  # type: ignore[arg-type]
            env_monitor_enabled=True,
            env_notify_enabled=True,
            feishu_live_send_enabled=True,
            feishu_webhook_configured=True,
            wall=lambda: clock[0],
        )

        # 1. itm (critical) -> 回到 otm (重置 last_level='') -> 冷却后 near_strike (warn) -> 冷却内 itm (critical 升级!)
        pos = await repo.create_position(
            OptionsPositionCreate(
                exchange="binance",
                underlying="BTC",
                symbol="BTC-260630-80000-P",
                side="PUT",
                position_side="short",
                strike=D(80000),
                expiry_ms=BASE_NOW_MS + 15 * DAY_MS,
                unit=D(1),
                settlement_type="linear",
                quantity_contracts=D(1),
                entry_price_usd=D(1000),
                cooldown_minutes=60,
                itm_alert_buffer_pct=D(3),
            ),
            contract_verified=True,
            now_ms=BASE_NOW_MS - DAY_MS,
        )

        # 轮 1：直接穿破实值 critical
        put_svc.chains[("binance", "BTC")] = (
            _make_bn_put_chain(
                now_ms=BASE_NOW_MS,
                as_of_ms=BASE_NOW_MS,
                spot=D(79000),
                strike=D(80000),
                symbol="BTC-260630-80000-P",
            ),
            False,
        )
        assert (await monitor.run_once())["live_sent"] == 1

        # 轮 2：反弹至 86000（otm，风险解除）-> 重置 last_level=""
        clock[0] += 60.0
        t2 = int(clock[0] * 1000)
        put_svc.chains[("binance", "BTC")] = (
            _make_bn_put_chain(
                now_ms=t2,
                as_of_ms=t2,
                spot=D(86000),
                strike=D(80000),
                symbol="BTC-260630-80000-P",
            ),
            False,
        )
        await monitor.run_once()
        st_otm = await repo.get_state(f"pos:{pos.id}:itm_risk")
        assert st_otm is not None and st_otm.last_level == "" and st_otm.hit_streak == 0

        # 轮 3（冷却过后）：跌回 near_strike (warn)
        clock[0] += 3700.0
        t3 = int(clock[0] * 1000)
        put_svc.chains[("binance", "BTC")] = (
            _make_bn_put_chain(
                now_ms=t3,
                as_of_ms=t3,
                spot=D(81000),
                strike=D(80000),
                symbol="BTC-260630-80000-P",
            ),
            False,
        )
        assert (await monitor.run_once())["live_sent"] == 1

        # 轮 4（仍在 60 分钟冷却期内）：再次穿破实值 itm -> critical 立即穿透冷却升级！
        clock[0] += 120.0
        t4 = int(clock[0] * 1000)
        put_svc.chains[("binance", "BTC")] = (
            _make_bn_put_chain(
                now_ms=t4,
                as_of_ms=t4,
                spot=D(79000),
                strike=D(80000),
                symbol="BTC-260630-80000-P",
            ),
            False,
        )
        assert (await monitor.run_once())["live_sent"] == 1
        assert len(feishu.sent) == 3

        # 2. valuate_positions 在拉链期间推进时钟并产出新快照，不应被误判为“未来”
        async def _advance_clock_on_fetch(*_args: Any) -> None:
            clock[0] += 5.0
            fresh_ts = int(clock[0] * 1000)
            put_svc.chains[("binance", "BTC")] = (
                _make_bn_put_chain(
                    now_ms=fresh_ts,
                    as_of_ms=fresh_ts,
                    spot=D(85000),
                    strike=D(80000),
                    symbol="BTC-260630-80000-P",
                ),
                False,
            )

        put_svc.hook = _advance_clock_on_fetch
        valuated = await monitor.valuate_positions([pos])
        assert valuated[0].valuation is not None
        assert valuated[0].valuation.quote_available is True
        assert valuated[0].valuation.stale is False
    finally:
        await conn.close()


async def test_regression_13_claim_recheck_blocks_stale_after_slow_send_and_stable_shadow_dte() -> (
    None
):
    """回归 #13：前序发送推进时钟超 30s 拦截后续失鲜候选；静默期 shadow DTE 冷却桶防刷屏。"""
    repo, conn = await _open_repo()
    try:
        # 1. 前序发送耗费 35 秒，导致排在后面的候选数据相对领用时刻已超 30s -> 领用前拦截不实发
        clock = [BASE_NOW_MS / 1000.0]
        put_svc = FakePutService()
        radar_svc = FakeRadarService()
        feishu = FakeFeishuNotifier()
        orig_send = feishu.send_text

        async def _slow_clock_send(text: str, **kwargs: Any) -> None:
            await orig_send(text, **kwargs)
            # 模拟第一条飞书发完后墙钟过了 35 秒
            clock[0] += 35.0

        feishu.send_text = _slow_clock_send  # type: ignore[method-assign]
        monitor = OptionsRadarMonitor(
            repo,
            put_svc,  # type: ignore[arg-type]
            radar_svc,  # type: ignore[arg-type]
            feishu,  # type: ignore[arg-type]
            env_monitor_enabled=True,
            env_notify_enabled=True,
            feishu_live_send_enabled=True,
            feishu_webhook_configured=True,
            wall=lambda: clock[0],
        )

        # 一笔 4h 到期 (critical) + 一条卖 Put 规则 (info)
        await repo.create_position(
            OptionsPositionCreate(
                exchange="binance",
                underlying="BTC",
                symbol="BTC-DTE-4H-P",
                side="PUT",
                position_side="short",
                strike=D(70000),
                expiry_ms=BASE_NOW_MS + 3 * HOUR_MS,
                unit=D(1),
                settlement_type="linear",
                quantity_contracts=D(1),
                entry_price_usd=D(500),
                remind_dte_hours=[24, 4],
            ),
            contract_verified=True,
            now_ms=BASE_NOW_MS - DAY_MS,
        )
        await repo.create_rule(
            OptionsAlertRuleCreate(
                name="会被前序发送拖老的规则",
                rule_type="sell_put",
                exchange="binance",
                underlying="BTC",
                params={"min_net_apr_pct": 15, "capital_usdt": 100000},
                confirm_hits=1,
            ),
            now_ms=BASE_NOW_MS - HOUR_MS,
        )
        put_svc.chains[("binance", "BTC")] = (
            _make_bn_put_chain(now_ms=BASE_NOW_MS, as_of_ms=BASE_NOW_MS, bid=D(2000), ask=D(2040)),
            False,
        )

        res = await monitor.run_once()
        # critical 4h 正常发出；但随后轮到 info 规则时时钟已 +35s (>30s)，被领用前复核拦截！
        assert res["live_sent"] == 1
        assert len(feishu.sent) == 1
        events = await repo.list_events()
        assert len(events) == 1 and events[0].trigger_kind == "dte_4h"
    finally:
        await conn.close()

    # 2. 静默期连续两轮执行 shadow DTE：稳定冷却桶键 + shadow_cooldown 去重，仅记 1 次且不消耗 live 永久档位
    repo2, conn2 = await _open_repo()
    try:
        quiet_ms = _utc8_ms(2026, 6, 15, 2, 0)
        clock2 = [quiet_ms / 1000.0]
        put_svc2 = FakePutService()
        radar_svc2 = FakeRadarService()
        feishu2 = FakeFeishuNotifier()
        await repo2.save_settings(
            OptionsMonitorSettings(
                enabled=True,
                quiet_hours_enabled=True,
                quiet_start_hour_utc8=0,
                quiet_end_hour_utc8=8,
                quiet_allow_critical=True,
            )
        )
        monitor2 = OptionsRadarMonitor(
            repo2,
            put_svc2,  # type: ignore[arg-type]
            radar_svc2,  # type: ignore[arg-type]
            feishu2,  # type: ignore[arg-type]
            env_monitor_enabled=True,
            env_notify_enabled=True,
            feishu_live_send_enabled=True,
            feishu_webhook_configured=True,
            wall=lambda: clock2[0],
        )
        pos_q = await repo2.create_position(
            OptionsPositionCreate(
                exchange="binance",
                underlying="BTC",
                symbol="BTC-SHADOW-DTE-P",
                side="PUT",
                position_side="short",
                strike=D(70000),
                expiry_ms=quiet_ms + 20 * HOUR_MS,
                unit=D(1),
                settlement_type="linear",
                quantity_contracts=D(1),
                entry_price_usd=D(500),
                cooldown_minutes=60,
                remind_dte_hours=[24, 4],
            ),
            contract_verified=True,
            now_ms=quiet_ms - DAY_MS,
        )
        rq1 = await monitor2.run_once()
        clock2[0] += 60.0
        rq2 = await monitor2.run_once()
        assert rq1["shadow_recorded"] == 1
        assert rq2["shadow_recorded"] == 0
        pos_q_after = await repo2.get_position(pos_q.id)
        assert pos_q_after is not None and pos_q_after.dte_notified_hours == []
        ev_shadow = await repo2.list_events()
        assert len(ev_shadow) == 1
        assert ":shadow:dte_24h:b" in ev_shadow[0].event_key
    finally:
        await conn2.close()


async def test_regression_14_claim_recheck_quiet_transition_expiry_and_bounded_concurrency() -> (
    None
):
    """回归 #14：领用前跨入静默实时降级 shadow、持仓到期拦截价格触发及受限并发防慢源阻塞。"""
    # 1. 领用前跨入静默时段 + 领用前持仓到期拦截
    repo, conn = await _open_repo()
    try:
        # 2026-06-15 23:59:55 UTC+8，静默时段 [0, 8)；5 秒后跨入 00:00 静默时段
        before_quiet_ms = _utc8_ms(2026, 6, 15, 23, 59) + 55_000
        clock = [before_quiet_ms / 1000.0]
        await repo.save_settings(
            OptionsMonitorSettings(
                enabled=True,
                quiet_hours_enabled=True,
                quiet_start_hour_utc8=0,
                quiet_end_hour_utc8=8,
                quiet_allow_critical=True,
            )
        )
        put_svc = FakePutService()
        radar_svc = FakeRadarService()
        feishu = FakeFeishuNotifier()
        orig_send = feishu.send_text

        async def _cross_midnight_on_first_send(text: str, **kwargs: Any) -> None:
            await orig_send(text, **kwargs)
            # 第一条 critical 发出后墙钟前进 10 秒 -> 进入 00:00:05 静默时段，且持仓 B 已到期
            clock[0] += 10.0

        feishu.send_text = _cross_midnight_on_first_send  # type: ignore[method-assign]
        monitor = OptionsRadarMonitor(
            repo,
            put_svc,  # type: ignore[arg-type]
            radar_svc,  # type: ignore[arg-type]
            feishu,  # type: ignore[arg-type]
            env_monitor_enabled=True,
            env_notify_enabled=True,
            feishu_live_send_enabled=True,
            feishu_webhook_configured=True,
            wall=lambda: clock[0],
        )

        # 持仓 A：4h 到期 critical（先发，发出后推进 10s 跨入静默）
        await repo.create_position(
            OptionsPositionCreate(
                exchange="binance",
                underlying="BTC",
                symbol="BTC-CRIT-4H-P",
                side="PUT",
                position_side="short",
                strike=D(70000),
                expiry_ms=before_quiet_ms + 3 * HOUR_MS,
                unit=D(1),
                settlement_type="linear",
                quantity_contracts=D(1),
                entry_price_usd=D(500),
                remind_dte_hours=[4],
            ),
            contract_verified=True,
            now_ms=before_quiet_ms - DAY_MS,
        )
        # 持仓 B：8 秒后即到期（在第一条发送推进 10s 后已过期）-> 领用前拦截其止损
        await repo.create_position(
            OptionsPositionCreate(
                exchange="binance",
                underlying="BTC",
                symbol="BTC-260630-75000-P",
                side="PUT",
                position_side="short",
                strike=D(75000),
                expiry_ms=before_quiet_ms + 8_000,
                unit=D(1),
                settlement_type="linear",
                quantity_contracts=D(1),
                entry_price_usd=D(1000),
                stop_loss_pct=D(50),
                remind_dte_hours=[],
            ),
            contract_verified=True,
            now_ms=before_quiet_ms - DAY_MS,
        )
        # 规则 C（info 级）：领用前已进入静默时段 -> 实时降级为 shadow，绝不实发飞书！
        await repo.create_rule(
            OptionsAlertRuleCreate(
                name="静默切换规则",
                rule_type="sell_put",
                exchange="binance",
                underlying="BTC",
                params={"min_net_apr_pct": 15, "capital_usdt": 100000},
                confirm_hits=1,
            ),
            now_ms=before_quiet_ms - HOUR_MS,
        )
        put_svc.chains[("binance", "BTC")] = (
            _make_bn_put_chain(
                now_ms=before_quiet_ms,
                as_of_ms=before_quiet_ms,
                bid=D(2400),
                ask=D(2500),
            ),
            False,
        )

        res = await monitor.run_once()
        assert res["live_sent"] == 1
        assert res["shadow_recorded"] == 1
        assert len(feishu.sent) == 1
        all_evs = await repo.list_events()
        by_kind = {e.trigger_kind: e.delivery_status for e in all_evs}
        assert by_kind == {"dte_4h": "sent", "sell_put": "shadow"}
        assert "stop_loss" not in by_kind
    finally:
        await conn.close()

    # 2. 受限并发拉取：最多同时 2 路在途，且无关慢源超时不阻断其他有效源完成
    repo2, conn2 = await _open_repo()
    try:
        put_svc2 = FakePutService()
        radar_svc2 = FakeRadarService()
        feishu2 = FakeFeishuNotifier()
        active_now = 0
        max_seen = 0

        async def _concurrency_hook(ex: str, und: str, _force: bool) -> None:
            nonlocal active_now, max_seen
            active_now += 1
            max_seen = max(max_seen, active_now)
            try:
                if (ex, und) == ("okx", "ETH"):
                    await asyncio.sleep(5.0)  # 慢源超时
                else:
                    await asyncio.sleep(0.02)
            finally:
                active_now -= 1

        put_svc2.hook = _concurrency_hook
        put_svc2.chains[("binance", "BTC")] = (
            _make_bn_put_chain(now_ms=BASE_NOW_MS, as_of_ms=BASE_NOW_MS, bid=D(2000), ask=D(2040)),
            False,
        )
        put_svc2.chains[("binance", "ETH")] = (
            ChainSnapshot(
                exchange="binance",
                underlying="ETH",
                as_of_ms=BASE_NOW_MS,
                index_price=D(3000),
                index_time_ms=BASE_NOW_MS,
                quotes=(),
            ),
            False,
        )

        monitor2 = OptionsRadarMonitor(
            repo2,
            put_svc2,  # type: ignore[arg-type]
            radar_svc2,  # type: ignore[arg-type]
            feishu2,  # type: ignore[arg-type]
            env_monitor_enabled=True,
            env_notify_enabled=True,
            feishu_live_send_enabled=True,
            feishu_webhook_configured=True,
            wall=lambda: BASE_NOW_MS / 1000.0,
            fetch_timeout_seconds=0.10,
        )
        for name, ex, und in (
            ("r_bn_btc", "binance", "BTC"),
            ("r_bn_eth", "binance", "ETH"),
            ("r_okx_eth", "okx", "ETH"),
        ):
            await repo2.create_rule(
                OptionsAlertRuleCreate(
                    name=name,
                    rule_type="sell_put",
                    exchange=ex,
                    underlying=und,
                    params={"min_net_apr_pct": 15, "capital_usdt": 100000},
                    confirm_hits=1,
                ),
                now_ms=BASE_NOW_MS - HOUR_MS,
            )

        res2 = await monitor2.run_once()
        assert max_seen <= 2
        assert res2["upstream_calls"] == 3
        assert res2["fetch_errors"] == 1
        assert res2["sources_ok"] is True
        assert res2["live_sent"] == 1
    finally:
        await conn2.close()
