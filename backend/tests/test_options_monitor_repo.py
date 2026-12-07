"""期权雷达二期 M3 Schema、数据契约与原子 SQLite 仓储离线单元测试。"""

from __future__ import annotations

import asyncio
import decimal
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

import pytest
from pydantic import ValidationError

from app.db.database import connect_database
from app.db.options_monitor_repo import (
    OPTIONS_MONITOR_DB_CACHE_SIZE_KIB,
    OptionsMonitorConflictError,
    OptionsMonitorNotFoundError,
    OptionsMonitorQuotaError,
    OptionsMonitorRateLimitError,
    OptionsMonitorRepository,
    _decimal_to_str,
    connect_options_monitor_db,
)
from app.db.schema import initialize_schema
from app.models.options_monitor import (
    MAX_ALERT_RULES,
    MAX_EVENT_PAYLOAD_BYTES,
    MAX_LIST_EVENTS_LIMIT,
    MAX_OPEN_POSITIONS,
    MAX_SQLITE_INT64,
    OPTIONS_MONITOR_SETTINGS_KEY,
    ArbCalendarRuleParams,
    ArbCrossRuleParams,
    ArbParityRuleParams,
    OptionsAlertEventCreate,
    OptionsAlertRuleCreate,
    OptionsAlertRuleUpdate,
    OptionsMonitorSettings,
    OptionsMonitorStateRecord,
    OptionsMonitorStatusResponse,
    OptionsPositionCloseRequest,
    OptionsPositionCreate,
    OptionsPositionUpdate,
    OptionsPositionValuation,
    OptionsTestNotifyResponse,
    RegimeShiftRuleParams,
    SellCallRuleParams,
    SellPutRuleParams,
    is_in_quiet_hours_utc8,
    parse_rule_params,
    sanitize_delivery_error,
)
from app.models.options_put import D

NOW_MS = 1_780_000_000_000
EXPIRY_MS = NOW_MS + 7 * 86_400_000
UTC8 = timezone(timedelta(hours=8))


def _utc8_ms(year: int, month: int, day: int, hour: int, minute: int = 0) -> int:
    return int(datetime(year, month, day, hour, minute, tzinfo=UTC8).timestamp() * 1000)


@contextmanager
def _temp_db_file(name: str = "monitor.db") -> Iterator[Path]:
    with tempfile.TemporaryDirectory(prefix="opt_mon_test_") as tmp_dir:
        yield Path(tmp_dir) / name


async def _open_repo(db_path: Path | str = ":memory:") -> tuple[OptionsMonitorRepository, object]:
    if db_path == ":memory:":
        conn = await connect_database(":memory:", cache_size_kib=OPTIONS_MONITOR_DB_CACHE_SIZE_KIB)
    else:
        conn = await connect_options_monitor_db(str(db_path))
    await initialize_schema(conn)
    return OptionsMonitorRepository(conn), conn


def _make_sell_put_rule(name: str = "BTC 卖 Put") -> OptionsAlertRuleCreate:
    return OptionsAlertRuleCreate(
        name=name,
        rule_type="sell_put",
        exchange="binance",
        underlying="BTC",
        params={"min_net_apr_pct": 18, "target_buy_price": 75000},
    )


def _make_position_create(
    *,
    exchange: str = "binance",
    underlying: str = "BTC",
    symbol: str = "BTC-260626-80000-P",
    position_side: str = "short",
    settlement_type: str | None = None,
    entry_native_price: Decimal | None = None,
    entry_fee_currency: str = "USDT",
    alerts_enabled: bool = True,
    expiry_ms: int = EXPIRY_MS,
    opened_at_ms: int | None = None,
    remind_dte_hours: list[int] | None = None,
) -> OptionsPositionCreate:
    payload: dict[str, object] = {
        "exchange": exchange,
        "underlying": underlying,
        "symbol": symbol,
        "side": "PUT",
        "position_side": position_side,
        "strike": D(80000),
        "expiry_ms": expiry_ms,
        "unit": D(1),
        "quantity_contracts": D(2),
        "entry_price_usd": D(1200),
        "entry_native_price": entry_native_price,
        "entry_fee_amount": D("12.5"),
        "entry_fee_currency": entry_fee_currency,
        "alerts_enabled": alerts_enabled,
        "take_profit_pct": D(50),
        "stop_loss_pct": D(150),
        "itm_alert_buffer_pct": D(3),
        "max_abs_delta_alert": 0.45,
    }
    if settlement_type is not None:
        payload["settlement_type"] = settlement_type
    if opened_at_ms is not None:
        payload["opened_at_ms"] = opened_at_ms
    if remind_dte_hours is not None:
        payload["remind_dte_hours"] = remind_dte_hours
    return OptionsPositionCreate.model_validate(payload)


def _make_event(
    *,
    event_key: str,
    source_type: str = "rule",
    source_id: str = "r1",
    trigger_kind: str = "sell_put_hit",
    severity: str = "warn",
    delivery_status: str = "delivery_unknown",
    delivery_error: str | None = None,
    created_at_ms: int = NOW_MS,
    delivered_at_ms: int | None = None,
    payload_json: str = '{"apr":18.5}',
) -> OptionsAlertEventCreate:
    resolved_error = delivery_error
    resolved_delivered = delivered_at_ms
    if resolved_error is None:
        resolved_error = "SendFailed" if delivery_status == "failed" else ""
    if resolved_delivered is None and delivery_status == "sent":
        resolved_delivered = created_at_ms + 100
    return OptionsAlertEventCreate(
        event_key=event_key,
        source_type=source_type,  # type: ignore[arg-type]
        source_id=source_id,
        trigger_kind=trigger_kind,
        severity=severity,  # type: ignore[arg-type]
        exchange="binance",
        underlying="BTC",
        symbol="BTC-260626-80000-P",
        title="期权监控触发",
        message_text="测试告警正文",
        payload_json=payload_json,
        delivery_status=delivery_status,  # type: ignore[arg-type]
        delivery_error=resolved_error,
        created_at_ms=created_at_ms,
        delivered_at_ms=resolved_delivered,
    )


async def test_schema_idempotent_preserves_existing_tables_and_state_version():
    with _temp_db_file("monitor.db") as db_file:
        conn = await connect_options_monitor_db(str(db_file))
        try:
            async with conn.execute("PRAGMA cache_size") as cur:
                row = await cur.fetchone()
            assert row is not None and int(row[0]) == -OPTIONS_MONITOR_DB_CACHE_SIZE_KIB

            await initialize_schema(conn)
            await conn.execute(
                "INSERT INTO app_settings (key, payload) VALUES ('legacy_key', '{\"keep\":1}')"
            )
            await conn.commit()

            # 重复初始化必须幂等且不破坏既有表数据
            await initialize_schema(conn)

            async with conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'") as cur:
                tables = {r["name"] for r in await cur.fetchall()}
            assert {
                "options_alert_rules",
                "options_positions",
                "options_monitor_state",
                "options_alert_events",
                "app_settings",
                "bn_offhours_funding_state",
            }.issubset(tables)

            async with conn.execute("PRAGMA table_info(options_monitor_state)") as cur:
                state_cols = {r["name"] for r in await cur.fetchall()}
            assert "state_version" in state_cols

            # 验证旧表缺少 state_version 时 initialize_schema 能幂等补列
            await conn.execute("DROP TABLE options_monitor_state")
            await conn.execute(
                """
                CREATE TABLE options_monitor_state (
                  state_key TEXT PRIMARY KEY,
                  hit_streak INTEGER NOT NULL DEFAULT 0,
                  last_obs_key TEXT NOT NULL DEFAULT '',
                  last_level TEXT NOT NULL DEFAULT '',
                  last_digest TEXT NOT NULL DEFAULT '',
                  last_live_at_ms INTEGER NOT NULL DEFAULT 0,
                  live_cooldown_until_ms INTEGER NOT NULL DEFAULT 0,
                  last_shadow_at_ms INTEGER NOT NULL DEFAULT 0,
                  shadow_cooldown_until_ms INTEGER NOT NULL DEFAULT 0,
                  updated_at_ms INTEGER NOT NULL
                )
                """
            )
            await conn.commit()
            await initialize_schema(conn)
            async with conn.execute("PRAGMA table_info(options_monitor_state)") as cur:
                migrated_cols = {r["name"] for r in await cur.fetchall()}
            assert "state_version" in migrated_cols

            async with conn.execute("SELECT name FROM sqlite_master WHERE type = 'index'") as cur:
                indexes = {r["name"] for r in await cur.fetchall()}
            assert {
                "idx_options_positions_status_expiry",
                "idx_options_alert_events_created",
                "idx_options_alert_events_source",
                "idx_options_alert_events_status",
            }.issubset(indexes)

            async with conn.execute(
                "SELECT payload FROM app_settings WHERE key = 'legacy_key'"
            ) as cur:
                legacy = await cur.fetchone()
            assert legacy is not None and legacy["payload"] == '{"keep":1}'
        finally:
            await conn.close()


async def test_settings_default_roundtrip_validation_and_corrupt_protective_shutdown(caplog):
    repo, conn = await _open_repo()
    try:
        # 首次无行返回默认 enabled=True 且 corrupted=False
        default_cfg, corrupted_init = await repo.get_settings_with_health()
        assert default_cfg == OptionsMonitorSettings()
        assert corrupted_init is False
        assert await repo.get_settings() == OptionsMonitorSettings()

        custom = OptionsMonitorSettings(
            enabled=False,
            poll_interval_seconds=120,
            default_cooldown_minutes=90,
            quiet_hours_enabled=True,
            quiet_start_hour_utc8=23,
            quiet_end_hour_utc8=7,
            quiet_allow_critical=False,
            max_notifications_per_cycle=8,
            retention_days=45,
            record_mobile=False,
        )
        saved = await repo.save_settings(custom)
        assert saved == custom
        assert await repo.get_settings_with_health() == (custom, False)

        # 静默起止小时相等（启用时）拒绝；关闭时允许
        with pytest.raises(ValidationError, match="静默起止小时不能相同"):
            OptionsMonitorSettings(
                quiet_hours_enabled=True,
                quiet_start_hour_utc8=6,
                quiet_end_hour_utc8=6,
            )
        assert (
            OptionsMonitorSettings(
                quiet_hours_enabled=False,
                quiet_start_hour_utc8=6,
                quiet_end_hour_utc8=6,
            ).quiet_hours_enabled
            is False
        )
        with pytest.raises(ValidationError):
            OptionsMonitorSettings(extra_field=1)  # type: ignore[call-arg]

        # 已有配置损坏时触发保护性停机（enabled=False, corrupted=True），绝不放行实发，也不泄露脏载荷
        rule = await repo.create_rule(_make_sell_put_rule(), now_ms=NOW_MS)
        await conn.execute(
            "UPDATE app_settings SET payload = ? WHERE key = ?",
            ("SECRET_RAW_PAYLOAD_{broken", OPTIONS_MONITOR_SETTINGS_KEY),
        )
        await conn.commit()
        with caplog.at_level("WARNING"):
            recovered, corrupted = await repo.get_settings_with_health()
        assert corrupted is True
        assert recovered == OptionsMonitorSettings(enabled=False)
        assert (await repo.get_settings()).enabled is False
        assert "SECRET_RAW_PAYLOAD" not in caplog.text

        ok_live, eid_live = await repo.claim_rule_event_atomically(
            rule_id=rule.id,
            expected_revision=rule.revision,
            require_monitor_enabled=True,
            state=OptionsMonitorStateRecord(
                state_key=f"rule:{rule.id}",
                hit_streak=2,
                last_obs_key="obs:corrupt",
                last_live_at_ms=NOW_MS,
                live_cooldown_until_ms=NOW_MS + 3_600_000,
                updated_at_ms=NOW_MS,
            ),
            event=_make_event(
                event_key="rule:corrupt:block",
                source_type="rule",
                source_id=rule.id,
                delivery_status="delivery_unknown",
            ),
        )
        assert (ok_live, eid_live) == (False, None)
        assert await repo.list_events() == []
    finally:
        await conn.close()


def test_six_rule_param_models_and_strict_validation():
    regime = parse_rule_params(
        "regime_shift",
        {"target_regimes": ["rich", "extreme_rich", "rich"], "min_ivr_pct": 70, "max_ivr_pct": 95},
    )
    assert isinstance(regime, RegimeShiftRuleParams)
    assert regime.target_regimes == ["rich", "extreme_rich"]
    with pytest.raises(ValidationError):
        parse_rule_params("regime_shift", {})
    with pytest.raises(ValidationError):
        parse_rule_params("regime_shift", {"min_ivr_pct": 80, "max_ivr_pct": 50})

    sp = parse_rule_params("sell_put", {"target_buy_price": "72000.5", "min_net_apr_pct": 20})
    assert isinstance(sp, SellPutRuleParams)
    assert sp.target_buy_price == D("72000.5")
    with pytest.raises(ValidationError):
        parse_rule_params("sell_put", {"min_dte_days": 30, "max_dte_days": 10})
    with pytest.raises(ValidationError):
        parse_rule_params("sell_put", {"min_abs_delta": 0.4, "max_abs_delta": 0.2})
    with pytest.raises(ValidationError):
        parse_rule_params("sell_put", {"target_buy_price": 0})
    with pytest.raises(ValidationError):
        parse_rule_params("sell_put", {"holding_cost_usd": 60000})  # 拒绝跨规则无关字段

    sc = parse_rule_params("sell_call", {"holding_cost_usd": 95000, "holding_coin_qty": "2.5"})
    assert isinstance(sc, SellCallRuleParams)
    with pytest.raises(ValidationError):
        parse_rule_params("sell_call", {"holding_coin_qty": 0})

    cross = parse_rule_params("arb_cross", {"side": "put", "min_spot_hedged_edge_usd": "25.5"})
    assert isinstance(cross, ArbCrossRuleParams)
    assert cross.side == "PUT"
    with pytest.raises(ValidationError):
        parse_rule_params("arb_cross", {"min_spot_hedged_edge_usd": 0})

    parity = parse_rule_params(
        "arb_parity",
        {"min_basis_net_apr_pct": None, "min_combined_ref_apr_pct": 12.5, "match_mode": "any"},
    )
    assert isinstance(parity, ArbParityRuleParams)
    with pytest.raises(ValidationError):
        parse_rule_params("arb_parity", {"min_basis_net_apr_pct": None})

    cal = parse_rule_params(
        "arb_calendar",
        {"side": "call", "near_min_dte_days": 5, "far_max_dte_days": 30, "min_dte_gap_days": 10},
    )
    assert isinstance(cal, ArbCalendarRuleParams)
    assert cal.side == "CALL"
    with pytest.raises(ValidationError):
        parse_rule_params(
            "arb_calendar",
            {
                "near_min_dte_days": 20,
                "near_max_dte_days": 21,
                "far_max_dte_days": 25,
                "min_dte_gap_days": 7,
            },
        )

    # 非法 rule_type（list/dict）必须报 ValidationError / ValueError 而非 TypeError
    with pytest.raises(ValueError, match="rule_type 必须为字符串"):
        parse_rule_params(["sell_put"], {})
    with pytest.raises(ValidationError):
        OptionsAlertRuleCreate.model_validate(
            {
                "name": "列表rule_type",
                "rule_type": ["sell_put"],
                "exchange": "binance",
                "underlying": "BTC",
                "params": {},
            }
        )
    with pytest.raises(ValidationError):
        OptionsAlertRuleCreate.model_validate(
            {
                "name": "字典rule_type",
                "rule_type": {"k": "v"},
                "exchange": "binance",
                "underlying": "BTC",
                "params": {},
            }
        )

    # 非法 exchange / underlying / extra / NaN / 类型错配
    with pytest.raises(ValidationError):
        OptionsAlertRuleCreate(
            name="非法单所",
            rule_type="regime_shift",
            exchange="binance",
            underlying="BTC",
            params={"target_regimes": ["rich"]},
        )
    with pytest.raises(ValidationError):
        OptionsAlertRuleCreate(
            name="非法双所",
            rule_type="sell_put",
            exchange="both",
            underlying="BTC",
            params={},
        )
    with pytest.raises(ValidationError):
        OptionsAlertRuleCreate(
            name="非法标的",
            rule_type="sell_put",
            exchange="binance",
            underlying="SOL",  # type: ignore[arg-type]
            params={},
        )
    with pytest.raises(ValidationError):
        OptionsAlertRuleCreate(
            name="含NaN",
            rule_type="regime_shift",
            exchange="both",
            underlying="BTC",
            params={"min_ivr_pct": float("nan")},
        )
    with pytest.raises(ValidationError):
        OptionsAlertRuleCreate(
            name="含DecimalNaN",
            rule_type="sell_put",
            exchange="binance",
            underlying="BTC",
            params={"min_net_apr_pct": Decimal("NaN")},
        )
    with pytest.raises(ValidationError):
        OptionsAlertRuleCreate(
            name="模型错配",
            rule_type="sell_put",
            exchange="binance",
            underlying="BTC",
            params=ArbCrossRuleParams(),
        )
    with pytest.raises(ValidationError):
        OptionsAlertRuleCreate(
            name="多余字段",
            rule_type="sell_put",
            exchange="binance",
            underlying="BTC",
            params={},
            unknown_top=123,  # type: ignore[call-arg]
        )


async def test_rule_quota_40_atomic_update_resets_root_and_descendants_and_delete():
    with _temp_db_file("rules.db") as db_file:
        repo1, conn1 = await _open_repo(db_file)
        conn2 = await connect_options_monitor_db(str(db_file))
        repo2 = OptionsMonitorRepository(conn2)
        try:
            # 创建 39 条规则后，双连接并发创建 5 条，最终总数必须严格等于 40
            for idx in range(MAX_ALERT_RULES - 1):
                await repo1.create_rule(_make_sell_put_rule(f"规则-{idx}"), now_ms=NOW_MS + idx)

            results = await asyncio.gather(
                repo1.create_rule(_make_sell_put_rule("并发-1"), now_ms=NOW_MS + 100),
                repo2.create_rule(_make_sell_put_rule("并发-2"), now_ms=NOW_MS + 101),
                repo1.create_rule(_make_sell_put_rule("并发-3"), now_ms=NOW_MS + 102),
                repo2.create_rule(_make_sell_put_rule("并发-4"), now_ms=NOW_MS + 103),
                repo1.create_rule(_make_sell_put_rule("并发-5"), now_ms=NOW_MS + 104),
                return_exceptions=True,
            )
            succeeded = [r for r in results if not isinstance(r, BaseException)]
            quota_errors = [r for r in results if isinstance(r, OptionsMonitorQuotaError)]
            assert len(succeeded) == 1
            assert len(quota_errors) == 4
            assert await repo1.count_rules() == (MAX_ALERT_RULES, MAX_ALERT_RULES)

            target = succeeded[0]
            root_key = f"rule:{target.id}"
            sub_key = f"rule:{target.id}:sub"

            # 通过真实分通道领用建立 live 与 shadow 双冷却
            ok_sh, _ = await repo1.claim_rule_event_atomically(
                rule_id=target.id,
                expected_revision=target.revision,
                require_monitor_enabled=True,
                state=OptionsMonitorStateRecord(
                    state_key=root_key,
                    hit_streak=3,
                    last_obs_key="obs:100",
                    last_shadow_at_ms=NOW_MS,
                    shadow_cooldown_until_ms=NOW_MS + 1_800_000,
                    updated_at_ms=NOW_MS,
                ),
                event=_make_event(
                    event_key="rule:quota:sh",
                    source_type="rule",
                    source_id=target.id,
                    delivery_status="shadow",
                ),
            )
            assert ok_sh is True
            st_mid = await repo1.get_state(root_key)
            assert st_mid is not None
            ok_lv, _ = await repo1.claim_rule_event_atomically(
                rule_id=target.id,
                expected_revision=target.revision,
                require_monitor_enabled=True,
                state=st_mid.model_copy(
                    update={
                        "hit_streak": 3,
                        "last_obs_key": "obs:100",
                        "last_level": "warn",
                        "last_live_at_ms": NOW_MS + 10,
                        "live_cooldown_until_ms": NOW_MS + 3_600_000,
                        "updated_at_ms": NOW_MS + 10,
                    }
                ),
                event=_make_event(
                    event_key="rule:quota:lv",
                    source_type="rule",
                    source_id=target.id,
                    delivery_status="delivery_unknown",
                    created_at_ms=NOW_MS + 10,
                ),
            )
            assert ok_lv is True

            # 同时建立冒号子键状态，验证 update/delete 统一覆盖根键与冒号子键
            assert (
                await repo1.save_state_if_changed(
                    OptionsMonitorStateRecord(
                        state_key=sub_key,
                        hit_streak=2,
                        last_obs_key="sub:1",
                        updated_at_ms=NOW_MS + 20,
                    )
                )
                is True
            )

            # expected_revision 不匹配抛冲突
            with pytest.raises(OptionsMonitorConflictError):
                await repo1.update_rule(
                    target.id,
                    OptionsAlertRuleUpdate(expected_revision=99, name="冲突改名"),
                    now_ms=NOW_MS + 150,
                )

            # 仅修改名称：revision 自增，但不清零 hit_streak
            renamed = await repo1.update_rule(
                target.id,
                OptionsAlertRuleUpdate(expected_revision=1, name="改名规则"),
                now_ms=NOW_MS + 200,
            )
            assert renamed.revision == 2
            st_after_rename = await repo1.get_state(root_key)
            assert st_after_rename is not None and st_after_rename.hit_streak == 3

            # 修改 params：revision 再次自增，且同事务清零根键与子键 hit_streak/last_obs_key（保留双冷却）
            updated = await repo1.update_rule(
                target.id,
                OptionsAlertRuleUpdate(expected_revision=2, params={"min_net_apr_pct": 25}),
                now_ms=NOW_MS + 300,
            )
            assert updated.revision == 3
            assert isinstance(updated.params, SellPutRuleParams)
            assert updated.params.min_net_apr_pct == D(25)
            st_after_params = await repo1.get_state(root_key)
            sub_after_params = await repo1.get_state(sub_key)
            assert st_after_params is not None
            assert st_after_params.hit_streak == 0
            assert st_after_params.last_obs_key == ""
            assert st_after_params.live_cooldown_until_ms == NOW_MS + 3_600_000
            assert st_after_params.shadow_cooldown_until_ms == NOW_MS + 1_800_000
            assert sub_after_params is not None and sub_after_params.hit_streak == 0

            with pytest.raises(OptionsMonitorNotFoundError):
                await repo1.update_rule(
                    "nonexistent",
                    OptionsAlertRuleUpdate(name="不存在"),
                    now_ms=NOW_MS + 400,
                )

            # 删除规则联动清理根键与冒号子键
            assert await repo1.delete_rule(target.id) is True
            assert await repo1.delete_rule(target.id) is False
            assert await repo1.get_rule(target.id) is None
            assert await repo1.get_state(root_key) is None
            assert await repo1.get_state(sub_key) is None
        finally:
            await conn2.close()
            await conn1.close()


def test_position_model_validation_constraints_pricing_fee_and_time_order():
    # OKX BTC 持仓：自动推断 inverse，允许 BTC/USDT 费用，允许 entry_native_price 有值或 None
    okx_pos = OptionsPositionCreate(
        exchange="okx",
        underlying="btc",  # type: ignore[arg-type]
        symbol="BTC-USD-260626-80000-P",
        side="put",  # type: ignore[arg-type]
        position_side="long",
        strike=D(80000),
        expiry_ms=EXPIRY_MS,
        unit=D("0.01"),
        settlement_type="inverse",
        quantity_contracts=D(10),
        entry_price_usd=D(900),
        entry_native_price=D("0.01125"),
        entry_fee_amount=D("0.0003"),
        entry_fee_currency="BTC",
        opened_at_ms=NOW_MS,
        remind_dte_hours=[4, 24, 4, 48],
        take_profit_pct=D(250),
    )
    assert okx_pos.remind_dte_hours == [48, 24, 4]
    assert okx_pos.underlying == "BTC"

    okx_no_native = _make_position_create(
        exchange="okx",
        underlying="BTC",
        settlement_type="inverse",
        entry_native_price=None,
        entry_fee_currency="USDT",
    )
    assert okx_no_native.entry_native_price is None

    # Binance linear 禁止填写 entry_native_price
    with pytest.raises(ValidationError, match="entry_native_price"):
        _make_position_create(exchange="binance", entry_native_price=D("0.01"))

    # 开仓时间晚于到期时间拒绝
    with pytest.raises(ValidationError, match="opened_at_ms"):
        _make_position_create(opened_at_ms=EXPIRY_MS + 1)

    # 平仓费用组合校验
    with pytest.raises(ValidationError, match="close_fee_known"):
        OptionsPositionCloseRequest(
            close_price=D(100),
            close_price_currency="USDT",
            close_fee_known=True,
            close_fee_amount=None,
        )
    with pytest.raises(ValidationError, match="close_fee_known"):
        OptionsPositionCloseRequest(
            close_price=D(100),
            close_price_currency="USDT",
            close_fee_known=False,
            close_fee_amount=D("1.5"),
        )

    with pytest.raises(ValidationError):
        _make_position_create(exchange="binance", settlement_type="inverse")
    with pytest.raises(ValidationError):
        _make_position_create(exchange="okx", settlement_type="linear")
    with pytest.raises(ValidationError):
        _make_position_create(exchange="binance", entry_fee_currency="BTC")
    with pytest.raises(ValidationError):
        _make_position_create(
            exchange="okx",
            underlying="BTC",
            settlement_type="inverse",
            entry_fee_currency="ETH",
        )
    with pytest.raises(ValidationError):
        _make_position_create(symbol="BTC 260626 80000 P")
    with pytest.raises(ValidationError):
        _make_position_create(remind_dte_hours=[1, 2, 3, 4, 5, 6])
    with pytest.raises(ValidationError):
        _make_position_create(remind_dte_hours=[True])  # type: ignore[list-item]
    with pytest.raises(ValidationError):
        OptionsPositionCreate(
            exchange="binance",
            underlying="BTC",
            symbol="BTC-260626-80000-P",
            side="PUT",
            position_side="short",
            strike=D(80000),
            expiry_ms=EXPIRY_MS,
            unit=D(1),
            settlement_type="linear",
            quantity_contracts=D(1),
            entry_price_usd=D(1000),
            take_profit_pct=D("100.1"),
        )


async def test_position_quota_100_close_idempotency_conflict_and_edit_guard():
    with _temp_db_file("positions.db") as db_file:
        repo1, conn1 = await _open_repo(db_file)
        conn2 = await connect_options_monitor_db(str(db_file))
        repo2 = OptionsMonitorRepository(conn2)
        try:
            for idx in range(MAX_OPEN_POSITIONS - 1):
                await repo1.create_position(
                    _make_position_create(symbol=f"BTC-260626-{70000 + idx}-P"),
                    contract_verified=True,
                    now_ms=NOW_MS + idx,
                )

            # 活跃 99 条时双连接并发创建 4 条，严格仅允许 1 条成功
            results = await asyncio.gather(
                repo1.create_position(
                    _make_position_create(symbol="BTC-260626-90001-P"),
                    contract_verified=True,
                    now_ms=NOW_MS + 1000,
                ),
                repo2.create_position(
                    _make_position_create(symbol="BTC-260626-90002-P"),
                    contract_verified=True,
                    now_ms=NOW_MS + 1001,
                ),
                repo1.create_position(
                    _make_position_create(symbol="BTC-260626-90003-P"),
                    contract_verified=True,
                    now_ms=NOW_MS + 1002,
                ),
                repo2.create_position(
                    _make_position_create(symbol="BTC-260626-90004-P"),
                    contract_verified=True,
                    now_ms=NOW_MS + 1003,
                ),
                return_exceptions=True,
            )
            ok_pos = [r for r in results if not isinstance(r, BaseException)]
            quota_err = [r for r in results if isinstance(r, OptionsMonitorQuotaError)]
            assert len(ok_pos) == 1
            assert len(quota_err) == 3
            assert await repo1.count_positions() == (MAX_OPEN_POSITIONS, MAX_OPEN_POSITIONS)

            pos = ok_pos[0]

            # Binance PATCH 试图写入 entry_native_price 被统一校验拦截
            with pytest.raises(ValueError, match="entry_native_price"):
                await repo1.update_position(
                    pos.id,
                    OptionsPositionUpdate(entry_native_price=D("0.02")),
                    now_ms=NOW_MS + 1100,
                )

            # 编辑 expected_revision 不匹配抛冲突
            with pytest.raises(OptionsMonitorConflictError):
                await repo1.update_position(
                    pos.id,
                    OptionsPositionUpdate(expected_revision=99, notes="旧版"),
                    now_ms=NOW_MS + 1200,
                )

            # 活跃持仓可编辑（支持置空可空阈值）
            edited = await repo1.update_position(
                pos.id,
                OptionsPositionUpdate(expected_revision=1, notes="更新备注", stop_loss_pct=None),
                now_ms=NOW_MS + 1500,
            )
            assert edited.revision == 2
            assert edited.notes == "更新备注"
            assert edited.stop_loss_pct is None
            assert edited.take_profit_pct == D(50)

            # open 状态平仓 expected_revision 不匹配抛冲突
            with pytest.raises(OptionsMonitorConflictError):
                await repo1.close_position(
                    pos.id,
                    OptionsPositionCloseRequest(
                        expected_revision=1,
                        close_price=D("0"),
                        close_price_currency="USDT",
                        close_fee_amount=D("0"),
                        close_fee_known=True,
                    ),
                    now_ms=NOW_MS + 1800,
                )

            # 平仓时间早于开仓时间拒绝
            with pytest.raises(ValueError, match="closed_at_ms"):
                await repo1.close_position(
                    pos.id,
                    OptionsPositionCloseRequest(
                        close_price=D("0"),
                        close_price_currency="USDT",
                        closed_at_ms=pos.opened_at_ms - 1,
                    ),
                    now_ms=NOW_MS + 1900,
                )

            # 写入根键与子键状态，验证平仓同时清理两者
            assert (
                await repo1.save_state_if_changed(
                    OptionsMonitorStateRecord(
                        state_key=f"pos:{pos.id}",
                        hit_streak=1,
                        updated_at_ms=NOW_MS + 1950,
                    )
                )
                is True
            )
            assert (
                await repo1.save_state_if_changed(
                    OptionsMonitorStateRecord(
                        state_key=f"pos:{pos.id}:stop_loss",
                        hit_streak=1,
                        updated_at_ms=NOW_MS + 1950,
                    )
                )
                is True
            )

            # 整笔平仓支持 0 归零作废平仓，并释放活跃配额
            close_req = OptionsPositionCloseRequest(
                expected_revision=2,
                close_price=D("0"),
                close_price_currency="USDT",
                close_fee_amount=D("0"),
                close_fee_known=True,
                closed_at_ms=NOW_MS + 2000,
                notes="归零平仓",
            )
            closed = await repo1.close_position(pos.id, close_req, now_ms=NOW_MS + 2000)
            assert closed.status == "closed"
            assert closed.revision == 3
            assert closed.close_price == D(0)
            assert await repo1.get_state(f"pos:{pos.id}") is None
            assert await repo1.get_state(f"pos:{pos.id}:stop_loss") is None

            # 同参数重试（含旧 expected_revision、不同十进制尾零、省略 notes/closed_at_ms）幂等返回原记录
            retry_req = OptionsPositionCloseRequest(
                expected_revision=2,
                close_price=D("0.00"),
                close_price_currency="USDT",
                close_fee_amount=D("0.0"),
                close_fee_known=True,
            )
            retried = await repo1.close_position(pos.id, retry_req, now_ms=NOW_MS + 2500)
            assert retried == closed

            # 显式传入相同 notes 和 closed_at_ms 幂等返回；任一不同则抛冲突
            retried_explicit = await repo1.close_position(
                pos.id,
                OptionsPositionCloseRequest(
                    close_price=D("0"),
                    close_price_currency="USDT",
                    close_fee_amount=D("0"),
                    close_fee_known=True,
                    closed_at_ms=NOW_MS + 2000,
                    notes="归零平仓",
                ),
                now_ms=NOW_MS + 2600,
            )
            assert retried_explicit == closed

            with pytest.raises(OptionsMonitorConflictError):
                await repo1.close_position(
                    pos.id,
                    OptionsPositionCloseRequest(
                        close_price=D("0"),
                        close_price_currency="USDT",
                        close_fee_amount=D("0"),
                        close_fee_known=True,
                        notes="不同备注",
                    ),
                    now_ms=NOW_MS + 2700,
                )
            with pytest.raises(OptionsMonitorConflictError):
                await repo1.close_position(
                    pos.id,
                    OptionsPositionCloseRequest(
                        close_price=D("0"),
                        close_price_currency="USDT",
                        close_fee_amount=D("0"),
                        close_fee_known=True,
                        closed_at_ms=NOW_MS + 2001,
                    ),
                    now_ms=NOW_MS + 2800,
                )

            # 异参平仓冲突抛出 OptionsMonitorConflictError
            with pytest.raises(OptionsMonitorConflictError):
                await repo1.close_position(
                    pos.id,
                    OptionsPositionCloseRequest(
                        close_price=D("10"),
                        close_price_currency="USDT",
                        close_fee_amount=D("0"),
                        close_fee_known=True,
                    ),
                    now_ms=NOW_MS + 3000,
                )

            # 非 open 持仓拒绝编辑
            with pytest.raises(OptionsMonitorConflictError):
                await repo1.update_position(
                    pos.id,
                    OptionsPositionUpdate(notes="不允许"),
                    now_ms=NOW_MS + 3500,
                )

            # 平仓后不再占用 100 条活跃配额，可新增 1 条（且校验默认 now_ms <= expiry_ms）
            with pytest.raises(ValueError, match="opened_at_ms"):
                await repo1.create_position(
                    _make_position_create(symbol="BTC-260626-99998-P", expiry_ms=NOW_MS + 3999),
                    contract_verified=False,
                    now_ms=NOW_MS + 4000,
                )
            new_open = await repo1.create_position(
                _make_position_create(symbol="BTC-260626-99999-P"),
                contract_verified=False,
                now_ms=NOW_MS + 4000,
            )
            assert new_open.contract_verified is False
            assert await repo1.count_positions() == (MAX_OPEN_POSITIONS + 1, MAX_OPEN_POSITIONS)

            # 删除持仓联动清理 pos:{id} 与 pos:{id}:* 状态
            await repo1.save_state_if_changed(
                OptionsMonitorStateRecord(
                    state_key=f"pos:{new_open.id}",
                    hit_streak=1,
                    updated_at_ms=NOW_MS + 4100,
                )
            )
            await repo1.save_state_if_changed(
                OptionsMonitorStateRecord(
                    state_key=f"pos:{new_open.id}:stop_loss",
                    hit_streak=1,
                    updated_at_ms=NOW_MS + 4100,
                )
            )
            assert await repo1.delete_position(new_open.id) is True
            assert await repo1.get_state(f"pos:{new_open.id}") is None
            assert await repo1.get_states_by_prefix(f"pos:{new_open.id}:") == {}
        finally:
            await conn2.close()
            await conn1.close()


async def test_claim_position_event_atomic_guards():
    repo, conn = await _open_repo()
    try:
        pos = await repo.create_position(
            _make_position_create(),
            contract_verified=True,
            now_ms=NOW_MS,
        )
        state = OptionsMonitorStateRecord(
            state_key=f"pos:{pos.id}:stop_loss",
            hit_streak=2,
            last_obs_key="bn:100",
            last_level="critical",
            last_live_at_ms=NOW_MS + 1000,
            live_cooldown_until_ms=NOW_MS + 7_200_000,
            updated_at_ms=NOW_MS + 1000,
        )

        # 1. 全局总开关关闭时原子拒绝落库
        await repo.save_settings(OptionsMonitorSettings(enabled=False))
        ok, eid = await repo.claim_position_event_atomically(
            pos_id=pos.id,
            expected_revision=pos.revision,
            require_monitor_enabled=True,
            state=state,
            event=_make_event(event_key="pos:sl:1", source_type="position", source_id=pos.id),
        )
        assert (ok, eid) == (False, None)
        assert await repo.list_events() == []
        assert await repo.get_state(state.state_key) is None

        # 恢复总开关后，模拟拉链期间用户修改阈值导致 revision 递增
        await repo.save_settings(OptionsMonitorSettings(enabled=True))
        edited = await repo.update_position(
            pos.id,
            OptionsPositionUpdate(stop_loss_pct=D(200)),
            now_ms=NOW_MS + 500,
        )
        assert edited.revision == 2

        # 2. 陈旧 revision 原子拒绝落库
        ok, eid = await repo.claim_position_event_atomically(
            pos_id=pos.id,
            expected_revision=1,
            require_monitor_enabled=True,
            state=state,
            event=_make_event(event_key="pos:sl:stale", source_type="position", source_id=pos.id),
        )
        assert (ok, eid) == (False, None)
        assert await repo.list_events() == []

        # 3. 正确 revision 成功原子落库并写状态
        ok, eid = await repo.claim_position_event_atomically(
            pos_id=pos.id,
            expected_revision=edited.revision,
            require_monitor_enabled=True,
            state=state,
            event=_make_event(event_key="pos:sl:valid", source_type="position", source_id=pos.id),
        )
        assert ok is True and isinstance(eid, int)
        assert await repo.get_state(state.state_key) == state

        # 4. 用户平仓后即使拿新 revision 也绝不落库
        closed = await repo.close_position(
            pos.id,
            OptionsPositionCloseRequest(close_price=D(600), close_price_currency="USDT"),
            now_ms=NOW_MS + 2000,
        )
        ok, eid = await repo.claim_position_event_atomically(
            pos_id=pos.id,
            expected_revision=closed.revision,
            require_monitor_enabled=True,
            state=state,
            event=_make_event(event_key="pos:sl:closed", source_type="position", source_id=pos.id),
        )
        assert (ok, eid) == (False, None)
        assert len(await repo.list_events()) == 1
    finally:
        await conn.close()


async def test_claim_rule_event_idempotent_event_key_and_dual_cooldown():
    repo, conn = await _open_repo()
    try:
        rule = await repo.create_rule(_make_sell_put_rule(), now_ms=NOW_MS)
        state_key = f"rule:{rule.id}"

        # 影子模式 / 静默时段写入 shadow 事件，仅推进 shadow 冷却，live 冷却与 last_level 保持空/0
        shadow_state = OptionsMonitorStateRecord(
            state_key=state_key,
            hit_streak=2,
            last_obs_key="bn:1000",
            last_level="info",
            last_shadow_at_ms=NOW_MS + 1000,
            shadow_cooldown_until_ms=NOW_MS + 3_601_000,
            last_live_at_ms=0,
            live_cooldown_until_ms=0,
            updated_at_ms=NOW_MS + 1000,
        )
        ok, shadow_id = await repo.claim_rule_event_atomically(
            rule_id=rule.id,
            expected_revision=rule.revision,
            require_monitor_enabled=True,
            state=shadow_state,
            event=_make_event(
                event_key="rule:ev:shadow:1",
                source_id=rule.id,
                delivery_status="shadow",
                created_at_ms=NOW_MS + 1000,
            ),
        )
        assert ok is True and isinstance(shadow_id, int)

        # 相同 event_key 幂等防重，且绝不覆盖既有状态
        overwrite_state = shadow_state.model_copy(
            update={"live_cooldown_until_ms": NOW_MS + 9_999_999, "updated_at_ms": NOW_MS + 1500}
        )
        ok_dup, dup_id = await repo.claim_rule_event_atomically(
            rule_id=rule.id,
            expected_revision=rule.revision,
            require_monitor_enabled=True,
            state=overwrite_state,
            event=_make_event(
                event_key="rule:ev:shadow:1",
                source_id=rule.id,
                delivery_status="shadow",
                created_at_ms=NOW_MS + 1500,
            ),
        )
        assert (ok_dup, dup_id) == (False, None)
        persisted = await repo.get_state(state_key)
        assert persisted is not None
        assert persisted.live_cooldown_until_ms == 0
        assert persisted.last_level == ""
        assert persisted.shadow_cooldown_until_ms == NOW_MS + 3_601_000

        # 静默结束后仍在 shadow 冷却内，live 冷却为 0，可正常首次实发并独立推进 live 冷却（且不覆写 shadow 冷却！）
        live_state = persisted.model_copy(
            update={
                "last_live_at_ms": NOW_MS + 2000,
                "live_cooldown_until_ms": NOW_MS + 3_602_000,
                "shadow_cooldown_until_ms": 0,  # 故意传入脏 0，验证 live 通道绝不覆写 shadow 列
                "updated_at_ms": NOW_MS + 2000,
            }
        )
        ok_live, live_id = await repo.claim_rule_event_atomically(
            rule_id=rule.id,
            expected_revision=rule.revision,
            require_monitor_enabled=True,
            state=live_state,
            event=_make_event(
                event_key="rule:ev:live:1",
                source_id=rule.id,
                severity="warn",
                delivery_status="delivery_unknown",
                created_at_ms=NOW_MS + 2000,
            ),
        )
        assert ok_live is True and isinstance(live_id, int)
        after_live = await repo.get_state(state_key)
        assert after_live is not None
        assert after_live.state_version == 2
        assert after_live.live_cooldown_until_ms == NOW_MS + 3_602_000
        assert after_live.shadow_cooldown_until_ms == NOW_MS + 3_601_000
        assert after_live.last_level == "warn"
        assert await repo.count_delivery_unknown() == 1
        assert await repo.get_last_sent_at_ms() is None

        # live 冷却内同级 warn 被拒，升级为 critical 可穿透冷却，且仍不覆写 shadow 列
        ok_same, _ = await repo.claim_rule_event_atomically(
            rule_id=rule.id,
            expected_revision=rule.revision,
            require_monitor_enabled=True,
            state=after_live.model_copy(
                update={
                    "last_obs_key": "bn:2000",
                    "last_live_at_ms": NOW_MS + 3000,
                    "live_cooldown_until_ms": NOW_MS + 3_603_000,
                    "updated_at_ms": NOW_MS + 3000,
                }
            ),
            event=_make_event(
                event_key="rule:ev:live:same_lvl",
                source_id=rule.id,
                severity="warn",
                delivery_status="delivery_unknown",
                created_at_ms=NOW_MS + 3000,
            ),
        )
        assert ok_same is False

        ok_up, _ = await repo.claim_rule_event_atomically(
            rule_id=rule.id,
            expected_revision=rule.revision,
            require_monitor_enabled=True,
            state=after_live.model_copy(
                update={
                    "last_obs_key": "bn:3000",
                    "last_level": "critical",
                    "last_live_at_ms": NOW_MS + 3500,
                    "live_cooldown_until_ms": NOW_MS + 3_603_500,
                    "updated_at_ms": NOW_MS + 3500,
                }
            ),
            event=_make_event(
                event_key="rule:ev:live:upgrade",
                source_id=rule.id,
                severity="critical",
                delivery_status="delivery_unknown",
                created_at_ms=NOW_MS + 3500,
            ),
        )
        assert ok_up is True
        after_up = await repo.get_state(state_key)
        assert after_up is not None and after_up.state_version == 3
        assert after_up.last_level == "critical"

        # shadow 冷却过期后再次写 shadow（故意传错 live 列与 last_level），绝不覆写 live 列与 last_level
        ok_sh2, _ = await repo.claim_rule_event_atomically(
            rule_id=rule.id,
            expected_revision=rule.revision,
            require_monitor_enabled=True,
            state=after_up.model_copy(
                update={
                    "last_obs_key": "bn:4000",
                    "last_level": "info",
                    "live_cooldown_until_ms": 0,
                    "last_live_at_ms": 0,
                    "last_shadow_at_ms": NOW_MS + 4_000_000,
                    "shadow_cooldown_until_ms": NOW_MS + 7_600_000,
                    "updated_at_ms": NOW_MS + 4_000_000,
                }
            ),
            event=_make_event(
                event_key="rule:ev:shadow:2",
                source_id=rule.id,
                severity="info",
                delivery_status="shadow",
                created_at_ms=NOW_MS + 4_000_000,
            ),
        )
        assert ok_sh2 is True
        after_sh2 = await repo.get_state(state_key)
        assert after_sh2 is not None
        assert after_sh2.live_cooldown_until_ms == NOW_MS + 3_603_500
        assert after_sh2.last_level == "critical"
        assert after_sh2.shadow_cooldown_until_ms == NOW_MS + 7_600_000

        # 仅 delivery_unknown 允许推进至 sent / failed，不影响 shadow
        await repo.mark_event_delivered(shadow_id, delivered_at_ms=NOW_MS + 2100)
        shadow_ev = await repo.get_event(shadow_id)
        assert shadow_ev is not None and shadow_ev.delivery_status == "shadow"

        await repo.mark_event_delivered(live_id, delivered_at_ms=NOW_MS + 2200)
        assert await repo.count_delivery_unknown() == 1  # upgrade 那条仍是 unknown
        assert await repo.get_last_sent_at_ms() == NOW_MS + 2200

        # 仅变更 updated_at_ms 时 save_state_if_changed 跳过写库；改观察字段时不覆盖冷却时间
        assert (
            await repo.save_state_if_changed(
                after_sh2.model_copy(update={"updated_at_ms": NOW_MS + 5_000_000})
            )
            is False
        )
        assert (
            await repo.save_state_if_changed(
                after_sh2.model_copy(
                    update={
                        "hit_streak": 0,
                        "live_cooldown_until_ms": 0,
                        "shadow_cooldown_until_ms": 0,
                        "updated_at_ms": NOW_MS + 5_000_000,
                    }
                )
            )
            is True
        )
        after_save = await repo.get_state(state_key)
        assert after_save is not None
        assert after_save.hit_streak == 0
        assert after_save.live_cooldown_until_ms == NOW_MS + 3_603_500
        assert after_save.shadow_cooldown_until_ms == NOW_MS + 7_600_000
    finally:
        await conn.close()


async def test_concurrent_workers_same_revision_different_event_keys_only_one_wins():
    with _temp_db_file("race_claim.db") as db_file:
        repo1, conn1 = await _open_repo(db_file)
        conn2 = await connect_options_monitor_db(str(db_file))
        repo2 = OptionsMonitorRepository(conn2)
        try:
            rule = await repo1.create_rule(_make_sell_put_rule(), now_ms=NOW_MS)
            state_key = f"rule:{rule.id}"

            # 先通过观察写入建立 state_version=1
            await repo1.save_state_if_changed(
                OptionsMonitorStateRecord(
                    state_key=state_key,
                    hit_streak=1,
                    last_obs_key="obs:pre",
                    updated_at_ms=NOW_MS + 100,
                )
            )
            snapshot = await repo1.get_state(state_key)
            assert snapshot is not None and snapshot.state_version == 1

            # 两个工作协程基于同一状态快照、同一规则 revision，使用不同 event_key 并发抢领
            claim_state = snapshot.model_copy(
                update={
                    "hit_streak": 2,
                    "last_obs_key": "obs:trigger",
                    "last_level": "warn",
                    "last_live_at_ms": NOW_MS + 1000,
                    "live_cooldown_until_ms": NOW_MS + 3_601_000,
                    "updated_at_ms": NOW_MS + 1000,
                }
            )
            res1, res2 = await asyncio.gather(
                repo1.claim_rule_event_atomically(
                    rule_id=rule.id,
                    expected_revision=rule.revision,
                    require_monitor_enabled=True,
                    state=claim_state,
                    event=_make_event(
                        event_key="rule:race:worker1",
                        source_type="rule",
                        source_id=rule.id,
                        created_at_ms=NOW_MS + 1000,
                    ),
                ),
                repo2.claim_rule_event_atomically(
                    rule_id=rule.id,
                    expected_revision=rule.revision,
                    require_monitor_enabled=True,
                    state=claim_state,
                    event=_make_event(
                        event_key="rule:race:worker2",
                        source_type="rule",
                        source_id=rule.id,
                        created_at_ms=NOW_MS + 1000,
                    ),
                ),
            )
            winners = [r for r in (res1, res2) if r[0] is True]
            losers = [r for r in (res1, res2) if r[0] is False]
            assert len(winners) == 1
            assert losers == [(False, None)]
            assert len(await repo1.list_events()) == 1
            final_state = await repo1.get_state(state_key)
            assert final_state is not None and final_state.state_version == 2

            # 冷却过期后，若 last_obs_key 未推进（同通道上次相同），依然拒绝重复领用
            ok_same_obs, _ = await repo1.claim_rule_event_atomically(
                rule_id=rule.id,
                expected_revision=rule.revision,
                require_monitor_enabled=True,
                state=final_state.model_copy(
                    update={
                        "last_obs_key": "obs:trigger",
                        "last_live_at_ms": NOW_MS + 5_000_000,
                        "live_cooldown_until_ms": NOW_MS + 8_600_000,
                        "updated_at_ms": NOW_MS + 5_000_000,
                    }
                ),
                event=_make_event(
                    event_key="rule:race:same_obs_after_cd",
                    source_type="rule",
                    source_id=rule.id,
                    created_at_ms=NOW_MS + 5_000_000,
                ),
            )
            assert ok_same_obs is False

            # 空状态下的持仓双协程并发抢领（同版本、不同 event_key）同样仅允许 1 个成功
            pos = await repo1.create_position(
                _make_position_create(), contract_verified=True, now_ms=NOW_MS
            )
            pos_state = OptionsMonitorStateRecord(
                state_key=f"pos:{pos.id}:stop_loss",
                hit_streak=2,
                last_obs_key="pos:obs:1",
                last_level="critical",
                last_live_at_ms=NOW_MS + 1000,
                live_cooldown_until_ms=NOW_MS + 7_201_000,
                updated_at_ms=NOW_MS + 1000,
            )
            p_res1, p_res2 = await asyncio.gather(
                repo1.claim_position_event_atomically(
                    pos_id=pos.id,
                    expected_revision=pos.revision,
                    require_monitor_enabled=True,
                    state=pos_state,
                    event=_make_event(
                        event_key="pos:race:w1",
                        source_type="position",
                        source_id=pos.id,
                        severity="critical",
                        created_at_ms=NOW_MS + 1000,
                    ),
                ),
                repo2.claim_position_event_atomically(
                    pos_id=pos.id,
                    expected_revision=pos.revision,
                    require_monitor_enabled=True,
                    state=pos_state,
                    event=_make_event(
                        event_key="pos:race:w2",
                        source_type="position",
                        source_id=pos.id,
                        severity="critical",
                        created_at_ms=NOW_MS + 1000,
                    ),
                ),
            )
            assert sum(1 for ok, _ in (p_res1, p_res2) if ok) == 1
            assert sum(1 for ok, _ in (p_res1, p_res2) if not ok) == 1

            # 显式 channel 与 event.delivery_status 矛盾抛 ValueError
            with pytest.raises(ValueError, match="不匹配"):
                await repo1.claim_rule_event_atomically(
                    rule_id=rule.id,
                    expected_revision=rule.revision,
                    require_monitor_enabled=True,
                    state=final_state,
                    event=_make_event(
                        event_key="rule:chan:mismatch",
                        source_type="rule",
                        source_id=rule.id,
                        delivery_status="delivery_unknown",
                    ),
                    channel="shadow",
                )
        finally:
            await conn2.close()
            await conn1.close()


async def test_save_state_rejects_sys_namespace_and_orphans():
    repo, conn = await _open_repo()
    try:
        # 严禁写 sys: 命名空间
        with pytest.raises(ValueError, match="sys:"):
            await repo.save_state_if_changed(
                OptionsMonitorStateRecord(
                    state_key="sys:test_notify",
                    live_cooldown_until_ms=0,
                    updated_at_ms=NOW_MS,
                )
            )
        with pytest.raises(ValueError, match="命名空间"):
            await repo.save_state_if_changed(
                OptionsMonitorStateRecord(state_key="other:1", updated_at_ms=NOW_MS)
            )

        # 不存在的规则/持仓拒绝写入孤儿状态
        assert (
            await repo.save_state_if_changed(
                OptionsMonitorStateRecord(
                    state_key="rule:missing_rule", hit_streak=1, updated_at_ms=NOW_MS
                )
            )
            is False
        )
        assert await repo.get_state("rule:missing_rule") is None

        # 禁用规则与陈旧 expected_revision 均拒绝写入
        rule = await repo.create_rule(_make_sell_put_rule(), now_ms=NOW_MS)
        assert (
            await repo.save_state_if_changed(
                OptionsMonitorStateRecord(
                    state_key=f"rule:{rule.id}", hit_streak=1, updated_at_ms=NOW_MS
                ),
                expected_revision=rule.revision + 1,
            )
            is False
        )
        await repo.update_rule(rule.id, OptionsAlertRuleUpdate(enabled=False), now_ms=NOW_MS + 10)
        assert (
            await repo.save_state_if_changed(
                OptionsMonitorStateRecord(
                    state_key=f"rule:{rule.id}", hit_streak=2, updated_at_ms=NOW_MS + 20
                )
            )
            is False
        )
        assert await repo.get_state(f"rule:{rule.id}") is None

        # 已平仓持仓拒绝写入孤儿状态
        pos = await repo.create_position(
            _make_position_create(), contract_verified=True, now_ms=NOW_MS
        )
        await repo.close_position(
            pos.id,
            OptionsPositionCloseRequest(close_price=D(500), close_price_currency="USDT"),
            now_ms=NOW_MS + 100,
        )
        assert (
            await repo.save_state_if_changed(
                OptionsMonitorStateRecord(
                    state_key=f"pos:{pos.id}:stop_loss", hit_streak=1, updated_at_ms=NOW_MS + 200
                )
            )
            is False
        )
        assert await repo.get_state(f"pos:{pos.id}:stop_loss") is None
    finally:
        await conn.close()


async def test_transition_expired_zero_half_commit_time_guard_and_silent_expiry():
    repo, conn = await _open_repo()
    try:
        # 用例 A：未到期（now_ms < expiry_ms）拒绝终结（含静默与带事件）
        p_early = await repo.create_position(
            _make_position_create(symbol="BTC-260626-74000-P"),
            contract_verified=True,
            now_ms=NOW_MS,
        )
        ok_early, eid_early = await repo.transition_position_expired_and_record_event(
            pos_id=p_early.id,
            expected_revision=p_early.revision,
            now_ms=EXPIRY_MS - 1,
            event=None,
        )
        assert (ok_early, eid_early) == (False, None)
        assert (await repo.get_position(p_early.id)).status == "open"  # type: ignore[union-attr]

        # 用例 B：重复 event_key 时必须零半提交（持仓保持 open、revision 不变、状态行不被删！）
        dup_key = f"pos:{p_early.id}:expired:dup"
        await repo.record_test_notify_event(
            _make_event(
                event_key=dup_key,
                source_type="test",
                source_id="sys:test_notify",
                trigger_kind="test_notify",
                delivery_status="shadow",
            )
        )
        await repo.save_state_if_changed(
            OptionsMonitorStateRecord(
                state_key=f"pos:{p_early.id}:stop_loss", hit_streak=2, updated_at_ms=NOW_MS + 50
            )
        )
        ok_dup, eid_dup = await repo.transition_position_expired_and_record_event(
            pos_id=p_early.id,
            expected_revision=p_early.revision,
            now_ms=EXPIRY_MS,
            event=_make_event(
                event_key=dup_key,
                source_type="position",
                source_id=p_early.id,
                trigger_kind="expired",
                severity="critical",
                created_at_ms=EXPIRY_MS,
            ),
            require_monitor_enabled=True,
        )
        assert (ok_dup, eid_dup) == (False, None)
        still_open = await repo.get_position(p_early.id)
        assert still_open is not None
        assert still_open.status == "open"
        assert still_open.revision == 1
        assert still_open.dte_notified_hours == []
        assert await repo.get_state(f"pos:{p_early.id}:stop_loss") is not None

        # 用例 C：先手动平仓，随后过期的乐观到期迁移绝不覆写 closed 终态
        p_closed = await repo.create_position(
            _make_position_create(symbol="BTC-260626-75000-P"),
            contract_verified=True,
            now_ms=NOW_MS,
        )
        await repo.close_position(
            p_closed.id,
            OptionsPositionCloseRequest(close_price=D(400), close_price_currency="USDT"),
            now_ms=NOW_MS + 100,
        )
        ok_c, eid_c = await repo.transition_position_expired_and_record_event(
            pos_id=p_closed.id,
            expected_revision=p_closed.revision,
            now_ms=EXPIRY_MS,
            event=_make_event(
                event_key=f"pos:{p_closed.id}:expired",
                source_type="position",
                source_id=p_closed.id,
                trigger_kind="expired",
                created_at_ms=EXPIRY_MS,
            ),
            require_monitor_enabled=True,
        )
        assert (ok_c, eid_c) == (False, None)
        reloaded_closed = await repo.get_position(p_closed.id)
        assert reloaded_closed is not None
        assert reloaded_closed.status == "closed"
        assert reloaded_closed.close_price == D(400)

        # 用例 D：alerts_enabled=False 且全局关闭时，无事件静默到期仍推进 open -> expired 终态
        await repo.save_settings(OptionsMonitorSettings(enabled=False))
        p_silent = await repo.create_position(
            _make_position_create(symbol="BTC-260626-76000-P", alerts_enabled=False),
            contract_verified=True,
            now_ms=NOW_MS,
        )
        ok_s, eid_s = await repo.transition_position_expired_and_record_event(
            pos_id=p_silent.id,
            expected_revision=p_silent.revision,
            now_ms=EXPIRY_MS,
            event=None,
            require_monitor_enabled=True,
        )
        assert (ok_s, eid_s) == (True, None)
        reloaded_silent = await repo.get_position(p_silent.id)
        assert reloaded_silent is not None
        assert reloaded_silent.status == "expired"
        assert reloaded_silent.dte_notified_hours == ["expired"]
        assert reloaded_silent.revision == 2

        # 已到期持仓禁止手动平仓：即便传入非法币种 BTC，也必须先判 expired 抛 ConflictError
        with pytest.raises(OptionsMonitorConflictError):
            await repo.close_position(
                p_silent.id,
                OptionsPositionCloseRequest(close_price=D(0), close_price_currency="BTC"),
                now_ms=EXPIRY_MS + 100,
            )

        # 用例 E：正常到期并落库事件（同时清理根键与冒号子键）
        await repo.save_settings(OptionsMonitorSettings(enabled=True))
        p_exp = await repo.create_position(
            _make_position_create(symbol="BTC-260626-77000-P"),
            contract_verified=True,
            now_ms=NOW_MS,
        )
        await repo.save_state_if_changed(
            OptionsMonitorStateRecord(state_key=f"pos:{p_exp.id}", hit_streak=1, updated_at_ms=NOW_MS)
        )
        await repo.save_state_if_changed(
            OptionsMonitorStateRecord(
                state_key=f"pos:{p_exp.id}:itm", hit_streak=1, updated_at_ms=NOW_MS
            )
        )
        ok_e, eid_e = await repo.transition_position_expired_and_record_event(
            pos_id=p_exp.id,
            expected_revision=p_exp.revision,
            now_ms=EXPIRY_MS,
            event=_make_event(
                event_key=f"pos:{p_exp.id}:expired",
                source_type="position",
                source_id=p_exp.id,
                trigger_kind="expired",
                severity="critical",
                created_at_ms=EXPIRY_MS,
            ),
            require_monitor_enabled=True,
        )
        assert ok_e is True and isinstance(eid_e, int)
        reloaded_exp = await repo.get_position(p_exp.id)
        assert reloaded_exp is not None
        assert reloaded_exp.status == "expired"
        assert reloaded_exp.dte_notified_hours == ["expired"]
        assert reloaded_exp.revision == 2
        assert await repo.get_state(f"pos:{p_exp.id}") is None
        assert await repo.get_state(f"pos:{p_exp.id}:itm") is None
    finally:
        await conn.close()


async def test_dte_milestone_validation_shadow_isolation_and_permanent_dedup():
    repo, conn = await _open_repo()
    try:
        pos = await repo.create_position(
            _make_position_create(remind_dte_hours=[24, 4]),
            contract_verified=True,
            now_ms=NOW_MS,
        )

        # 1. 未进入窗口（距到期 7 天）拒绝写入 24h 档位
        ok_early, _ = await repo.record_position_dte_milestone_and_event(
            pos_id=pos.id,
            expected_revision=pos.revision,
            milestone_hours=24,
            event=_make_event(
                event_key=f"pos:{pos.id}:dte:24:early",
                source_type="position",
                source_id=pos.id,
                trigger_kind="dte_24h",
                created_at_ms=NOW_MS + 1000,
            ),
            now_ms=NOW_MS + 1000,
        )
        assert ok_early is False

        # 2. 未配置的档位（如 12h 不在 [24, 4]）即使进入 12h 窗口也拒绝
        t_10h_left = EXPIRY_MS - 10 * 3_600_000
        ok_unconf, _ = await repo.record_position_dte_milestone_and_event(
            pos_id=pos.id,
            expected_revision=pos.revision,
            milestone_hours=12,
            event=_make_event(
                event_key=f"pos:{pos.id}:dte:12:unconf",
                source_type="position",
                source_id=pos.id,
                trigger_kind="dte_12h",
                created_at_ms=t_10h_left,
            ),
            now_ms=t_10h_left,
        )
        assert ok_unconf is False

        # 3. 已到期拒绝写里程碑
        ok_past, _ = await repo.record_position_dte_milestone_and_event(
            pos_id=pos.id,
            expected_revision=pos.revision,
            milestone_hours=4,
            event=_make_event(
                event_key=f"pos:{pos.id}:dte:4:past",
                source_type="position",
                source_id=pos.id,
                trigger_kind="dte_4h",
                created_at_ms=EXPIRY_MS,
            ),
            now_ms=EXPIRY_MS,
        )
        assert ok_past is False

        # 4. 进入 24h 窗口：shadow 不消耗永久 dte_notified_hours_json，改走状态表 shadow 冷却去重
        t_23h_left = EXPIRY_MS - 23 * 3_600_000
        ok_sh1, eid_sh1 = await repo.record_position_dte_milestone_and_event(
            pos_id=pos.id,
            expected_revision=pos.revision,
            milestone_hours=24,
            event=_make_event(
                event_key=f"pos:{pos.id}:dte:24:shadow1",
                source_type="position",
                source_id=pos.id,
                trigger_kind="dte_24h",
                delivery_status="shadow",
                created_at_ms=t_23h_left,
            ),
            now_ms=t_23h_left,
        )
        assert ok_sh1 is True and isinstance(eid_sh1, int)
        after_sh1 = await repo.get_position(pos.id)
        assert after_sh1 is not None and after_sh1.dte_notified_hours == []
        sh_state = await repo.get_state(f"pos:{pos.id}:dte_24h")
        assert sh_state is not None and sh_state.shadow_cooldown_until_ms > t_23h_left

        # shadow 冷却内再次 shadow 触发被去重拦截
        ok_sh2, _ = await repo.record_position_dte_milestone_and_event(
            pos_id=pos.id,
            expected_revision=pos.revision,
            milestone_hours=24,
            event=_make_event(
                event_key=f"pos:{pos.id}:dte:24:shadow2",
                source_type="position",
                source_id=pos.id,
                trigger_kind="dte_24h",
                delivery_status="shadow",
                created_at_ms=t_23h_left + 1000,
            ),
            now_ms=t_23h_left + 1000,
        )
        assert ok_sh2 is False

        # 5. 开启实发后（即使仍在 shadow 冷却内），24h 档位仍可正常 live 领用并永久落盘
        ok_24, eid_24 = await repo.record_position_dte_milestone_and_event(
            pos_id=pos.id,
            expected_revision=pos.revision,
            milestone_hours=24,
            event=_make_event(
                event_key=f"pos:{pos.id}:dte:24:live",
                source_type="position",
                source_id=pos.id,
                trigger_kind="dte_24h",
                delivery_status="delivery_unknown",
                created_at_ms=t_23h_left + 2000,
            ),
            now_ms=t_23h_left + 2000,
        )
        assert ok_24 is True and isinstance(eid_24, int)
        after_24 = await repo.get_position(pos.id)
        assert after_24 is not None
        assert after_24.dte_notified_hours == [24]
        assert after_24.revision == pos.revision

        # 推进为 sent 后清理所有事件，24h 档位仍受持仓表 dte_notified_hours_json 永久去重保护
        await repo.mark_event_delivered(eid_24, delivered_at_ms=t_23h_left + 2500)
        pruned = await repo.prune_old_events(cutoff_ms=t_23h_left + 10_000)
        assert pruned == 2  # shadow1 + live(sent)
        assert await repo.list_events() == []

        ok_24_again, eid_24_again = await repo.record_position_dte_milestone_and_event(
            pos_id=pos.id,
            expected_revision=pos.revision,
            milestone_hours=24,
            event=_make_event(
                event_key=f"pos:{pos.id}:dte:24:brand_new_key",
                source_type="position",
                source_id=pos.id,
                trigger_kind="dte_24h",
                created_at_ms=t_23h_left + 20_000,
            ),
            now_ms=t_23h_left + 20_000,
        )
        assert (ok_24_again, eid_24_again) == (False, None)
        assert await repo.list_events() == []

        # 6. 进入 4h 窗口，4h 档位可正常触发
        t_3h_left = EXPIRY_MS - 3 * 3_600_000
        ok_4, eid_4 = await repo.record_position_dte_milestone_and_event(
            pos_id=pos.id,
            expected_revision=pos.revision,
            milestone_hours=4,
            event=_make_event(
                event_key=f"pos:{pos.id}:dte:4",
                source_type="position",
                source_id=pos.id,
                trigger_kind="dte_4h",
                created_at_ms=t_3h_left,
            ),
            now_ms=t_3h_left,
        )
        assert ok_4 is True and isinstance(eid_4, int)
        after_4 = await repo.get_position(pos.id)
        assert after_4 is not None and after_4.dte_notified_hours == [24, 4]
    finally:
        await conn.close()


async def test_quiet_hours_utc8_cross_midnight_and_transaction_enforcement():
    # 跨午夜 [23, 7) 与常规 [0, 8)
    cross_cfg = OptionsMonitorSettings(
        enabled=True,
        quiet_hours_enabled=True,
        quiet_start_hour_utc8=23,
        quiet_end_hour_utc8=7,
        quiet_allow_critical=True,
    )
    assert is_in_quiet_hours_utc8(cross_cfg, _utc8_ms(2026, 6, 1, 22, 59)) is False
    assert is_in_quiet_hours_utc8(cross_cfg, _utc8_ms(2026, 6, 1, 23, 0)) is True
    assert is_in_quiet_hours_utc8(cross_cfg, _utc8_ms(2026, 6, 2, 0, 0)) is True
    assert is_in_quiet_hours_utc8(cross_cfg, _utc8_ms(2026, 6, 2, 6, 59)) is True
    assert is_in_quiet_hours_utc8(cross_cfg, _utc8_ms(2026, 6, 2, 7, 0)) is False

    day_cfg = OptionsMonitorSettings(
        enabled=True,
        quiet_hours_enabled=True,
        quiet_start_hour_utc8=0,
        quiet_end_hour_utc8=8,
    )
    assert is_in_quiet_hours_utc8(day_cfg, _utc8_ms(2026, 6, 2, 0, 0)) is True
    assert is_in_quiet_hours_utc8(day_cfg, _utc8_ms(2026, 6, 2, 7, 59)) is True
    assert is_in_quiet_hours_utc8(day_cfg, _utc8_ms(2026, 6, 2, 8, 0)) is False

    repo, conn = await _open_repo()
    try:
        quiet_ts = _utc8_ms(2026, 6, 2, 1, 30)  # UTC+8 01:30 落在 [23, 7) 内
        await repo.save_settings(cross_cfg)
        rule = await repo.create_rule(_make_sell_put_rule(), now_ms=quiet_ts - 10_000)

        # 静默时段拦截 warn live 告警
        ok_warn, _ = await repo.claim_rule_event_atomically(
            rule_id=rule.id,
            expected_revision=rule.revision,
            require_monitor_enabled=True,
            state=OptionsMonitorStateRecord(
                state_key=f"rule:{rule.id}",
                hit_streak=2,
                last_obs_key="obs:q1",
                last_live_at_ms=quiet_ts,
                live_cooldown_until_ms=quiet_ts + 3_600_000,
                updated_at_ms=quiet_ts,
            ),
            event=_make_event(
                event_key="rule:quiet:warn",
                source_type="rule",
                source_id=rule.id,
                severity="warn",
                delivery_status="delivery_unknown",
                created_at_ms=quiet_ts,
            ),
        )
        assert ok_warn is False

        # 静默时段允许 shadow 落库
        ok_sh, _ = await repo.claim_rule_event_atomically(
            rule_id=rule.id,
            expected_revision=rule.revision,
            require_monitor_enabled=True,
            state=OptionsMonitorStateRecord(
                state_key=f"rule:{rule.id}",
                hit_streak=2,
                last_obs_key="obs:q1",
                last_shadow_at_ms=quiet_ts,
                shadow_cooldown_until_ms=quiet_ts + 3_600_000,
                updated_at_ms=quiet_ts,
            ),
            event=_make_event(
                event_key="rule:quiet:shadow",
                source_type="rule",
                source_id=rule.id,
                severity="warn",
                delivery_status="shadow",
                created_at_ms=quiet_ts,
            ),
        )
        assert ok_sh is True

        # quiet_allow_critical=True 时放行 critical live
        st = await repo.get_state(f"rule:{rule.id}")
        assert st is not None
        ok_crit, _ = await repo.claim_rule_event_atomically(
            rule_id=rule.id,
            expected_revision=rule.revision,
            require_monitor_enabled=True,
            state=st.model_copy(
                update={
                    "last_obs_key": "obs:q2",
                    "last_level": "critical",
                    "last_live_at_ms": quiet_ts + 1000,
                    "live_cooldown_until_ms": quiet_ts + 3_601_000,
                    "updated_at_ms": quiet_ts + 1000,
                }
            ),
            event=_make_event(
                event_key="rule:quiet:crit",
                source_type="rule",
                source_id=rule.id,
                severity="critical",
                delivery_status="delivery_unknown",
                created_at_ms=quiet_ts + 1000,
            ),
        )
        assert ok_crit is True

        # quiet_allow_critical=False 时连 critical live 也拦截
        await repo.save_settings(cross_cfg.model_copy(update={"quiet_allow_critical": False}))
        pos = await repo.create_position(
            _make_position_create(expiry_ms=quiet_ts + 2000),
            contract_verified=True,
            now_ms=quiet_ts - 10_000,
        )
        ok_exp_crit, _ = await repo.transition_position_expired_and_record_event(
            pos_id=pos.id,
            expected_revision=pos.revision,
            now_ms=quiet_ts + 2000,
            event=_make_event(
                event_key=f"pos:{pos.id}:expired:quiet",
                source_type="position",
                source_id=pos.id,
                trigger_kind="expired",
                severity="critical",
                delivery_status="delivery_unknown",
                created_at_ms=quiet_ts + 2000,
            ),
            require_monitor_enabled=True,
        )
        assert ok_exp_crit is False
    finally:
        await conn.close()


async def test_event_identity_binding_and_initial_status_guards():
    repo, conn = await _open_repo()
    try:
        rule = await repo.create_rule(_make_sell_put_rule(), now_ms=NOW_MS)
        pos = await repo.create_position(
            _make_position_create(), contract_verified=True, now_ms=NOW_MS
        )

        # 规则事件绑定校验 & 初态守卫
        with pytest.raises(ValueError, match="规则事件必须严格绑定"):
            await repo.claim_rule_event_atomically(
                rule_id=rule.id,
                expected_revision=rule.revision,
                require_monitor_enabled=True,
                state=OptionsMonitorStateRecord(state_key=f"rule:{rule.id}", updated_at_ms=NOW_MS),
                event=_make_event(event_key="bad:bind:1", source_type="rule", source_id="other"),
            )
        with pytest.raises(ValueError, match="仅允许 shadow 或 delivery_unknown"):
            await repo.claim_rule_event_atomically(
                rule_id=rule.id,
                expected_revision=rule.revision,
                require_monitor_enabled=True,
                state=OptionsMonitorStateRecord(state_key=f"rule:{rule.id}", updated_at_ms=NOW_MS),
                event=_make_event(
                    event_key="bad:init:sent",
                    source_type="rule",
                    source_id=rule.id,
                    delivery_status="sent",
                ),
            )

        # 持仓到期与里程碑 trigger_kind 绑定校验
        with pytest.raises(ValueError, match="trigger_kind='expired'"):
            await repo.transition_position_expired_and_record_event(
                pos_id=pos.id,
                expected_revision=pos.revision,
                now_ms=EXPIRY_MS,
                event=_make_event(
                    event_key="bad:exp:kind",
                    source_type="position",
                    source_id=pos.id,
                    trigger_kind="dte_expired",
                ),
            )
        with pytest.raises(ValueError, match="trigger_kind='dte_24h'"):
            await repo.record_position_dte_milestone_and_event(
                pos_id=pos.id,
                expected_revision=pos.revision,
                milestone_hours=24,
                event=_make_event(
                    event_key="bad:dte:kind",
                    source_type="position",
                    source_id=pos.id,
                    trigger_kind="dte_reminder",
                ),
                now_ms=EXPIRY_MS - 10_000,
            )

        # record_test_notify_event 拒绝非 test 来源及跨来源同 event_key 复用
        with pytest.raises(ValueError, match="source_type='test'"):
            await repo.record_test_notify_event(
                _make_event(event_key="bad:test:src", source_type="rule", source_id=rule.id)
            )
        ok_r, _ = await repo.claim_rule_event_atomically(
            rule_id=rule.id,
            expected_revision=rule.revision,
            require_monitor_enabled=True,
            state=OptionsMonitorStateRecord(state_key=f"rule:{rule.id}", updated_at_ms=NOW_MS),
            event=_make_event(
                event_key="shared:key:collision",
                source_type="rule",
                source_id=rule.id,
                delivery_status="shadow",
            ),
        )
        assert ok_r is True
        with pytest.raises(OptionsMonitorConflictError):
            await repo.record_test_notify_event(
                _make_event(
                    event_key="shared:key:collision",
                    source_type="test",
                    source_id="sys:test_notify",
                    trigger_kind="test_notify",
                    delivery_status="shadow",
                )
            )
    finally:
        await conn.close()


async def test_corrupted_rule_isolation_and_repair_and_corrupted_position_preservation(caplog):
    repo, conn = await _open_repo()
    try:
        r_good = await repo.create_rule(_make_sell_put_rule("正常规则"), now_ms=NOW_MS)
        r_bad = await repo.create_rule(_make_sell_put_rule("待损坏规则"), now_ms=NOW_MS + 10)
        await conn.execute(
            "UPDATE options_alert_rules SET params_json = ? WHERE id = ?",
            ("SECRET_CORRUPT_PARAMS_{broken", r_bad.id),
        )
        await conn.commit()

        # list_rules 隔离坏规则不崩溃且日志不泄露原始内容
        with caplog.at_level("WARNING"):
            valid_rules, corrupted_ids = await repo.list_rules_with_diagnostics()
        assert [r.id for r in valid_rules] == [r_good.id]
        assert corrupted_ids == [r_bad.id]
        assert [r.id for r in await repo.list_rules()] == [r_good.id]
        assert await repo.count_corrupted_rules() == 1
        assert "SECRET_CORRUPT_PARAMS" not in caplog.text

        # 不传 params 更新坏规则报冲突提示需完整 params
        with pytest.raises(OptionsMonitorConflictError, match="params"):
            await repo.update_rule(
                r_bad.id, OptionsAlertRuleUpdate(name="仅改名"), now_ms=NOW_MS + 20
            )

        # 传入完整合法新 params 允许直接覆盖修复
        repaired = await repo.update_rule(
            r_bad.id,
            OptionsAlertRuleUpdate(name="已修复规则", params={"min_net_apr_pct": 22}),
            now_ms=NOW_MS + 30,
        )
        assert repaired.revision == 2
        assert isinstance(repaired.params, SellPutRuleParams)
        assert repaired.params.min_net_apr_pct == D(22)
        assert await repo.count_corrupted_rules() == 0

        # 持仓坏 remind_dte_hours_json / dte_notified_hours_json 隔离且绝不被静默覆写
        pos = await repo.create_position(
            _make_position_create(), contract_verified=True, now_ms=NOW_MS
        )
        raw_bad_remind = "CORRUPT_REMIND_JSON"
        raw_bad_notified = "[99999]"
        await conn.execute(
            """
            UPDATE options_positions
            SET remind_dte_hours_json = ?, dte_notified_hours_json = ?
            WHERE id = ?
            """,
            (raw_bad_remind, raw_bad_notified, pos.id),
        )
        await conn.commit()

        loaded = await repo.get_position(pos.id)
        assert loaded is not None
        assert loaded.alerts_config_corrupted is True
        assert loaded.remind_dte_hours == []
        assert loaded.dte_notified_hours == []

        # 损坏状态下禁止里程碑写入并保留原始坏 JSON
        ok_m, _ = await repo.record_position_dte_milestone_and_event(
            pos_id=pos.id,
            expected_revision=loaded.revision,
            milestone_hours=24,
            event=_make_event(
                event_key="pos:corrupt:dte24",
                source_type="position",
                source_id=pos.id,
                trigger_kind="dte_24h",
                created_at_ms=EXPIRY_MS - 10_000,
            ),
            now_ms=EXPIRY_MS - 10_000,
        )
        assert ok_m is False

        # 仅改备注时也绝不把坏 remind_dte_hours_json 静默覆写成 []
        await repo.update_position(pos.id, OptionsPositionUpdate(notes="改备注"), now_ms=NOW_MS + 50)
        async with conn.execute(
            "SELECT remind_dte_hours_json, dte_notified_hours_json FROM options_positions WHERE id = ?",
            (pos.id,),
        ) as cur:
            raw_row = await cur.fetchone()
        assert raw_row is not None
        assert raw_row["remind_dte_hours_json"] == raw_bad_remind
        assert raw_row["dte_notified_hours_json"] == raw_bad_notified
    finally:
        await conn.close()


async def test_claim_test_notify_slot_concurrency_persistence_and_sanitized_error():
    with _temp_db_file("test_notify.db") as db_file:
        repo1, conn1 = await _open_repo(db_file)
        conn2 = await connect_options_monitor_db(str(db_file))
        repo2 = OptionsMonitorRepository(conn2)
        try:
            # 双连接并发 8 次占窗，仅 1 次成功，其余返回 60s 剩余冷却
            attempts = await asyncio.gather(
                *[
                    (repo1 if idx % 2 == 0 else repo2).claim_test_notify_slot(
                        now_ms=NOW_MS,
                        cooldown_ms=60_000,
                    )
                    for idx in range(8)
                ]
            )
            winners = [res for res in attempts if res[0] is True]
            blocked = [res for res in attempts if res[0] is False]
            assert winners == [(True, 0)]
            assert len(blocked) == 7
            assert all(rem == 60 for _, rem in blocked)

            ev = _make_event(
                event_key="test:notify:1",
                source_type="test",
                source_id="sys:test_notify",
                trigger_kind="test_notify",
                severity="info",
                delivery_status="delivery_unknown",
                created_at_ms=NOW_MS,
            )
            ev_id = await repo1.record_test_notify_event(ev)
            assert await repo1.record_test_notify_event(ev) == ev_id

            # 同键但 trigger_kind 不同抛冲突
            with pytest.raises(OptionsMonitorConflictError):
                await repo1.record_test_notify_event(
                    _make_event(
                        event_key="test:notify:1",
                        source_type="test",
                        source_id="sys:test_notify",
                        trigger_kind="other_kind",
                        severity="info",
                        delivery_status="delivery_unknown",
                        created_at_ms=NOW_MS,
                    )
                )

            # 含敏感 webhook URL 的错误文本必须被受控错误码映射收敛为 sanitized_error
            await repo1.mark_event_failed(
                ev_id,
                error_name="https://open.feishu.cn/open-apis/bot/v2/hook/secret-token-xyz 403",
            )
            failed_ev = await repo1.get_event(ev_id)
            assert failed_ev is not None
            assert failed_ev.delivery_status == "failed"
            assert failed_ev.delivery_error == "sanitized_error"
            assert "secret-token" not in failed_ev.delivery_error
        finally:
            await conn2.close()
            await conn1.close()

        # 模拟进程重启后重新建连：60s 冷却持久化依然生效
        conn3 = await connect_options_monitor_db(str(db_file))
        repo3 = OptionsMonitorRepository(conn3)
        try:
            ok_mid, rem_mid = await repo3.claim_test_notify_slot(now_ms=NOW_MS + 25_100)
            assert (ok_mid, rem_mid) == (False, 35)
            assert (
                await repo3.get_test_notify_cooldown_remaining_seconds(now_ms=NOW_MS + 25_100) == 35
            )

            # 冷却结束后恢复允许占窗
            ok_after, rem_after = await repo3.claim_test_notify_slot(now_ms=NOW_MS + 60_000)
            assert (ok_after, rem_after) == (True, 0)
        finally:
            await conn3.close()


async def test_decimal_lossless_payload_guards_frozen_models_and_int64_bounds():
    # Decimal 无损格式化（不受上下文精度影响，绝不产生科学计数法）
    assert _decimal_to_str(Decimal("100.00")) == "100"
    assert _decimal_to_str(Decimal("0.00000001")) == "0.00000001"
    assert _decimal_to_str(Decimal("-0.00")) == "0"
    with decimal.localcontext() as ctx:
        ctx.prec = 4
        assert _decimal_to_str(Decimal("123456.789012")) == "123456.789012"
    with pytest.raises(ValueError, match="超出允许"):
        _decimal_to_str(Decimal("1E+1000"))

    # 估值与规则 JSON 序列化采用无损十进制字符串
    val = OptionsPositionValuation(
        quote_available=True,
        valuation_basis="ask_l1_depth_unknown",
        pnl_basis_currency="BTC",
        close_price_usd=D("950.50"),
        close_native_price=D("0.00000001"),
        index_price_usd=D("86000"),
        unrealized_pnl_usd=D("250"),
        unrealized_pnl_native=D("0.0029"),
        pnl_pct=20.8,
        dte_hours=48.5,
        distance_to_strike_pct=6.9,
        itm_status="otm",
        abs_delta=0.22,
        quote_as_of_ms=NOW_MS,
    )
    dumped = val.model_dump(mode="json")
    assert dumped["close_price_usd"] == "950.5"
    assert dumped["close_native_price"] == "0.00000001"

    status = OptionsMonitorStatusResponse(effective_mode="shadow", delivery_unknown_count=1)
    assert status.settings.enabled is True
    test_resp = OptionsTestNotifyResponse(ok=True, delivery_status="sent", event_id=7)
    assert test_resp.event_id == 7
    assert OptionsMonitorRateLimitError("冷却中", retry_after_seconds=42).retry_after_seconds == 42

    # 受控错误码与事件初态组合校验
    assert sanitize_delivery_error("FeishuHttp400") == "FeishuHttp400"
    assert sanitize_delivery_error("token=abc123") == "sanitized_error"
    ev_failed = _make_event(
        event_key="ev:sanitized",
        source_type="test",
        source_id="sys:test_notify",
        delivery_status="failed",
        delivery_error="https://secret.webhook/key=123",
    )
    assert ev_failed.delivery_error == "sanitized_error"

    with pytest.raises(ValidationError):
        OptionsAlertEventCreate(
            event_key="bad:sent:nodeliv",
            source_type="test",
            source_id="sys:test_notify",
            trigger_kind="test",
            severity="info",
            title="t",
            message_text="m",
            delivery_status="sent",
            created_at_ms=NOW_MS,
        )
    with pytest.raises(ValidationError):
        OptionsAlertEventCreate(
            event_key="bad:failed:noerr",
            source_type="test",
            source_id="sys:test_notify",
            trigger_kind="test",
            severity="info",
            title="t",
            message_text="m",
            delivery_status="failed",
            delivery_error="",
            created_at_ms=NOW_MS,
        )
    with pytest.raises(ValidationError):
        OptionsAlertEventCreate(
            event_key="bad:shadow:err",
            source_type="test",
            source_id="sys:test_notify",
            trigger_kind="test",
            severity="info",
            title="t",
            message_text="m",
            delivery_status="shadow",
            delivery_error="SomeErr",
            created_at_ms=NOW_MS,
        )
    with pytest.raises(ValidationError):
        OptionsAlertEventCreate(
            event_key="bad:unknown:deliv",
            source_type="test",
            source_id="sys:test_notify",
            trigger_kind="test",
            severity="info",
            title="t",
            message_text="m",
            delivery_status="delivery_unknown",
            created_at_ms=NOW_MS,
            delivered_at_ms=NOW_MS + 1,
        )

    # payload_json 拦截 NaN / 非对象 / 1e999 / 超长 / 超深度
    for bad_payload in (
        '{"x": NaN}',
        "[1, 2, 3]",
        '{"x": 1e999}',
        '{"a":{"b":{"c":{"d":{"e":1}}}}}',
        '{"blob":"' + ("x" * MAX_EVENT_PAYLOAD_BYTES) + '"}',
    ):
        with pytest.raises(ValidationError):
            _make_event(
                event_key="bad:payload",
                source_type="test",
                source_id="sys:test_notify",
                delivery_status="shadow",
                payload_json=bad_payload,
            )

    # 4 层嵌套允许通过
    ok_depth4 = _make_event(
        event_key="ok:depth4",
        source_type="test",
        source_id="sys:test_notify",
        delivery_status="shadow",
        payload_json='{"a":{"b":{"c":{"d":1}}}}',
    )
    assert ok_depth4.payload_json == '{"a":{"b":{"c":{"d":1}}}}'

    # 仓储读取也彻底拦截数据库里被注入的 1e999 载荷；并验证规则/持仓无损十进制字符串持久化与 JSON 响应
    repo, conn = await _open_repo()
    try:
        rule_rec = await repo.create_rule(
            OptionsAlertRuleCreate(
                name="无损规则",
                rule_type="sell_put",
                exchange="binance",
                underlying="BTC",
                params={"min_net_apr_pct": Decimal("18.50"), "target_buy_price": Decimal("75000.00")},
            ),
            now_ms=NOW_MS,
        )
        rule_json = rule_rec.model_dump(mode="json")
        assert rule_json["params"]["min_net_apr_pct"] == "18.5"
        assert rule_json["params"]["target_buy_price"] == "75000"

        okx_rec = await repo.create_position(
            _make_position_create(
                exchange="okx",
                settlement_type="inverse",
                entry_native_price=Decimal("0.00000001"),
                entry_fee_currency="BTC",
            ),
            contract_verified=True,
            now_ms=NOW_MS,
        )
        pos_json = okx_rec.model_dump(mode="json")
        assert pos_json["entry_native_price"] == "0.00000001"
        assert pos_json["strike"] == "80000"
        async with conn.execute(
            "SELECT strike, entry_native_price FROM options_positions WHERE id = ?",
            (okx_rec.id,),
        ) as cur:
            pos_raw = await cur.fetchone()
        assert pos_raw is not None
        assert pos_raw["strike"] == "80000"
        assert pos_raw["entry_native_price"] == "0.00000001"

        # 仓储入口 now_ms 超出 SQLite int64 抛 ValueError
        with pytest.raises(ValueError, match="now_ms"):
            await repo.create_rule(_make_sell_put_rule("超界时间戳"), now_ms=MAX_SQLITE_INT64 + 1)

        eid = await repo.record_test_notify_event(ok_depth4)
        await conn.execute(
            "UPDATE options_alert_events SET payload_json = ? WHERE id = ?",
            ('{"x": 1e999}', eid),
        )
        await conn.commit()
        with pytest.raises(ValidationError):
            await repo.get_event(eid)
    finally:
        await conn.close()

    # 入参模型全部 frozen=True
    with pytest.raises(ValidationError):
        OptionsMonitorSettings().enabled = False  # type: ignore[misc]
    with pytest.raises(ValidationError):
        _make_sell_put_rule().name = "改名"  # type: ignore[misc]
    with pytest.raises(ValidationError):
        _make_position_create().notes = "篡改"  # type: ignore[misc]

    # SQLite int64 时间戳上限拦截
    with pytest.raises(ValidationError):
        _make_position_create(expiry_ms=MAX_SQLITE_INT64 + 1)
    with pytest.raises(ValidationError):
        _make_event(
            event_key="bad:ts",
            source_type="test",
            source_id="sys:test_notify",
            delivery_status="shadow",
            created_at_ms=MAX_SQLITE_INT64 + 1,
        )


async def test_prune_old_events_protects_unknown_respects_budget_and_list_limit_100():
    repo, conn = await _open_repo()
    try:
        rule = await repo.create_rule(_make_sell_put_rule(), now_ms=NOW_MS)
        cutoff = NOW_MS + 100_000

        # 写入 25 条历史终态测试事件 + 3 条过期但仍处于 delivery_unknown 的事件
        for idx in range(25):
            await repo.record_test_notify_event(
                _make_event(
                    event_key=f"old:{idx}",
                    source_type="test",
                    source_id="sys:test_notify",
                    delivery_status="sent" if idx % 2 == 0 else "failed",
                    created_at_ms=NOW_MS + idx * 1000,
                )
            )
        for idx in range(3):
            await repo.record_test_notify_event(
                _make_event(
                    event_key=f"old_unknown:{idx}",
                    source_type="test",
                    source_id="sys:test_notify",
                    delivery_status="delivery_unknown",
                    created_at_ms=NOW_MS + idx * 1000,
                )
            )

        # 写入 5 条新事件（3 条 rule + 2 条 test）
        for idx in range(3):
            st = await repo.get_state(f"rule:{rule.id}")
            state_ver = 1 if st is None else st.state_version
            is_shadow = idx < 2
            ev_ts = cutoff + idx * 10_000_000
            ok, eid = await repo.claim_rule_event_atomically(
                rule_id=rule.id,
                expected_revision=rule.revision,
                require_monitor_enabled=True,
                state=OptionsMonitorStateRecord(
                    state_key=f"rule:{rule.id}",
                    hit_streak=2,
                    last_obs_key=f"fresh:obs:{idx}",
                    last_shadow_at_ms=ev_ts if is_shadow else 0,
                    shadow_cooldown_until_ms=(ev_ts + 1000) if is_shadow else 0,
                    last_live_at_ms=0 if is_shadow else ev_ts,
                    live_cooldown_until_ms=0 if is_shadow else (ev_ts + 1000),
                    state_version=state_ver,
                    updated_at_ms=ev_ts,
                ),
                event=_make_event(
                    event_key=f"fresh:rule:{idx}",
                    source_type="rule",
                    source_id=rule.id,
                    delivery_status="shadow" if is_shadow else "delivery_unknown",
                    created_at_ms=ev_ts,
                ),
            )
            assert ok is True and isinstance(eid, int)
            if not is_shadow:
                await repo.mark_event_delivered(eid, delivered_at_ms=ev_ts + 50)
        for idx in range(2):
            await repo.record_test_notify_event(
                _make_event(
                    event_key=f"fresh:test:{idx}",
                    source_type="test",
                    source_id="sys:test_notify",
                    delivery_status="sent",
                    created_at_ms=cutoff + idx * 1000,
                )
            )

        # 单次批次预算（batch_size=5, max_batches=2 -> 最多删 10 条）
        deleted_part = await repo.prune_old_events(cutoff_ms=cutoff, batch_size=5, max_batches=2)
        assert deleted_part == 10

        # 剩余 15 条旧终态被清理，但 3 条 delivery_unknown 必须被默认保护保留！
        deleted_rest = await repo.prune_old_events(cutoff_ms=cutoff, batch_size=7)
        assert deleted_rest == 15
        assert await repo.count_delivery_unknown() == 3

        # 显式传入 unknown_cutoff_ms 可清理远超处置期限的 delivery_unknown
        deleted_unknown = await repo.prune_old_events(
            cutoff_ms=cutoff,
            unknown_cutoff_ms=NOW_MS + 2000,
            batch_size=10,
        )
        assert deleted_unknown == 2  # idx=0 (NOW_MS) 与 idx=1 (NOW_MS+1000)
        assert await repo.count_delivery_unknown() == 1

        remaining = await repo.list_events(limit=50)
        assert len(remaining) == 6  # 5 fresh + 1 old_unknown
        assert len(await repo.list_events(source_type="rule")) == 3
        assert len(await repo.list_events(delivery_status="shadow")) == 2
        assert len(await repo.list_events(source_type="rule", delivery_status="sent")) == 1

        # list_events 上限强制截断为 100
        for idx in range(110):
            await repo.record_test_notify_event(
                _make_event(
                    event_key=f"bulk:limit:{idx}",
                    source_type="test",
                    source_id="sys:test_notify",
                    delivery_status="shadow",
                    created_at_ms=cutoff + 50_000_000 + idx,
                )
            )
        capped = await repo.list_events(limit=500)
        assert len(capped) == MAX_LIST_EVENTS_LIMIT
    finally:
        await conn.close()
