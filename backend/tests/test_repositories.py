import pytest

from app.db.database import connect_database
from app.db.repositories import AlertRuleRepository, SettingsRepository
from app.db.schema import initialize_schema
from app.models.alert import AlertRule, AlertSeverity
from app.models.settings import AstroCardSettings


@pytest.mark.asyncio
async def test_alert_rule_crud_roundtrip() -> None:
    db = await connect_database(":memory:")
    await initialize_schema(db)
    repo = AlertRuleRepository(db)

    rule = AlertRule(
        name="large FF spread",
        enabled=True,
        types=["FF"],
        min_open_spread_pct=0.5,
        min_fee_adjusted_open_pct=0.25,
        min_volume_24h_usdt=1_000_000,
        consecutive_hits=3,
        cooldown_seconds=300,
        severity=AlertSeverity.WARNING,
    )

    created = await repo.create(rule)
    loaded = await repo.get(created.id)

    assert loaded is not None
    assert loaded.name == "large FF spread"
    assert loaded.types == ["FF"]


@pytest.mark.asyncio
async def test_schema_migrates_legacy_mark_index_alert_exclusions() -> None:
    db = await connect_database(":memory:")
    await initialize_schema(db)
    repo = AlertRuleRepository(db)

    legacy_rule = AlertRule(
        name="legacy rule",
        excluded_risk_labels=["LOW_VOLUME", "MARK_INDEX_DEVIATION"],
    )
    await repo.create(legacy_rule)

    await initialize_schema(db)
    loaded = await repo.get(legacy_rule.id)

    assert loaded is not None
    assert loaded.excluded_risk_labels == ["LOW_VOLUME"]


@pytest.mark.asyncio
async def test_settings_repository_defaults() -> None:
    db = await connect_database(":memory:")
    await initialize_schema(db)
    repo = SettingsRepository(db)

    settings = await repo.get_risk_settings()

    assert settings.min_volume_24h_usdt == 1_000_000
    assert settings.symbol_aliases[0].exchange == "gate"
    assert settings.symbol_aliases[0].symbol == "EDGEXUSDT"
    assert settings.symbol_aliases[0].canonical_symbol == "EDGEUSDT"
    assert settings.symbol_aliases[0].price_multiplier == 1


@pytest.mark.asyncio
async def test_alert_message_template_repository_defaults_and_roundtrip() -> None:
    db = await connect_database(":memory:")
    try:
        await initialize_schema(db)
        repo = SettingsRepository(db)

        template = await repo.get_alert_message_template()
        assert template.format == "compact"

        assert template.include_trigger_summary is True
        assert template.include_observations is True

        saved = await repo.set_alert_message_template(
            template.model_copy(
                update={
                    "include_rule_details": False,
                    "include_observations": False,
                    "suppress_when_card_conditions_fail": True,
                    "observation_limit": 2,
                }
            )
        )
        await initialize_schema(db)
        loaded = await repo.get_alert_message_template()

        assert saved.include_rule_details is False
        assert loaded.include_observations is False
        assert loaded.suppress_when_card_conditions_fail is True
        assert loaded.observation_limit == 2
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_astro_card_settings_round_trip() -> None:
    db = await connect_database(":memory:")
    try:
        await initialize_schema(db)
        repo = SettingsRepository(db)

        defaults = await repo.get_astro_card_settings()

        assert defaults.max_trade_usdt == 10
        assert defaults.leverage == 1
        assert defaults.close_position_buffer_pct == 0.1
        assert defaults.unfavorable_funding_weight == 1
        assert defaults.close_position_floor_pct == 0

        saved = await repo.set_astro_card_settings(
            AstroCardSettings(
                max_trade_usdt=50,
                leverage=3,
                min_notional=10,
                max_notional=50,
                close_position_buffer_pct=0.2,
                unfavorable_funding_weight=1.5,
                close_position_floor_pct=0.01,
            )
        )
        loaded = await repo.get_astro_card_settings()

        assert saved.max_trade_usdt == 50
        assert loaded.max_trade_usdt == 50
        assert loaded.leverage == 3
        assert loaded.max_notional == 50
        assert loaded.close_position_buffer_pct == 0.2
        assert loaded.unfavorable_funding_weight == 1.5
        assert loaded.close_position_floor_pct == 0.01
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_retired_new_listing_tables_are_not_created_or_dropped() -> None:
    db = await connect_database(":memory:")
    try:
        await initialize_schema(db)
        tables = await db.execute_fetchall(
            "SELECT name FROM sqlite_master WHERE type = 'table' AND name LIKE 'new_listing_%'"
        )
        assert tables == []

        await db.execute("CREATE TABLE new_listing_watchlist (id TEXT PRIMARY KEY, payload TEXT)")
        await db.execute(
            "INSERT INTO new_listing_watchlist (id, payload) VALUES (?, ?)",
            ("legacy-watch", "{}"),
        )
        await db.commit()
        await initialize_schema(db)
        rows = await db.execute_fetchall("SELECT id, payload FROM new_listing_watchlist")
        assert [(row["id"], row["payload"]) for row in rows] == [("legacy-watch", "{}")]
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_alert_events_and_funding_samples_secondary_indexes_avoid_temp_btree() -> None:
    from datetime import UTC, datetime
    from app.db.repositories import AlertEventRepository
    from app.models.alert import AlertEvent

    db = await connect_database(":memory:")
    try:
        await initialize_schema(db)
        indexes = {
            row["name"]
            for row in await db.execute_fetchall(
                "SELECT name FROM sqlite_master WHERE type = 'index'"
            )
        }
        assert "idx_alert_events_created_at" in indexes
        assert "idx_alert_events_rule_symbol_time" in indexes
        assert "idx_pair_spread_funding_samples_time" in indexes

        repo = AlertEventRepository(db)
        await repo.create(
            AlertEvent(
                id="evt-1",
                rule_id="rule-1",
                opportunity_id="opp-1",
                symbol="BTCUSDT",
                status="sent",
                message="msg",
                created_at=datetime(2026, 6, 1, 10, 0, tzinfo=UTC),
            )
        )

        plan_rows = await db.execute_fetchall(
            "EXPLAIN QUERY PLAN SELECT * FROM alert_events ORDER BY created_at DESC LIMIT ?",
            (100,),
        )
        plan_detail = " | ".join(str(row["detail"]) for row in plan_rows)
        assert "idx_alert_events_created_at" in plan_detail
        assert "USE TEMP B-TREE" not in plan_detail

        funding_plan_rows = await db.execute_fetchall(
            "EXPLAIN QUERY PLAN DELETE FROM pair_spread_funding_samples WHERE bucket_at < ?",
            ("2026-06-01T00:00:00+00:00",),
        )
        funding_plan = " | ".join(str(row["detail"]) for row in funding_plan_rows)
        assert "idx_pair_spread_funding_samples_time" in funding_plan
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_alert_and_phone_event_repositories_prune_strictly_before_cutoff() -> None:
    from datetime import UTC, datetime, timedelta
    from app.db.repositories import AlertEventRepository, PhonePriceAlertEventRepository
    from app.models.alert import AlertEvent
    from app.models.market import MarketType
    from app.models.phone_alert import PhonePriceAlertCondition, PhonePriceAlertEvent

    db = await connect_database(":memory:")
    try:
        await initialize_schema(db)
        alert_repo = AlertEventRepository(db)
        phone_repo = PhonePriceAlertEventRepository(db)
        cutoff = datetime(2026, 6, 10, 12, 0, tzinfo=UTC)

        for idx, ts in enumerate((
            cutoff - timedelta(seconds=1),
            cutoff,
            cutoff + timedelta(seconds=1),
        )):
            await alert_repo.create(
                AlertEvent(
                    id=f"ae-{idx}",
                    rule_id="r1",
                    opportunity_id="o1",
                    symbol="BTCUSDT",
                    status="sent",
                    message="m",
                    created_at=ts,
                )
            )
            await phone_repo.create(
                PhonePriceAlertEvent(
                    id=f"pe-{idx}",
                    rule_id="pr1",
                    symbol="BTCUSDT",
                    exchange="binance",
                    market_type=MarketType.FUTURE,
                    price_field="mark_price",
                    condition=PhonePriceAlertCondition.ABOVE,
                    target_price=100000,
                    observed_price=100100,
                    status="sent",
                    message="pm",
                    created_at=ts,
                )
            )

        assert await alert_repo.prune(cutoff) == 1
        assert [e.id for e in await alert_repo.list()] == ["ae-2", "ae-1"]
        assert await alert_repo.prune(cutoff) == 0

        assert await phone_repo.prune(cutoff) == 1
        assert [e.id for e in await phone_repo.list()] == ["pe-2", "pe-1"]
        assert await phone_repo.prune(cutoff) == 0
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_settings_repository_raw_json_cache_skips_revalidation_and_tracks_updates(monkeypatch) -> None:
    import json
    from app.models.settings import AlertMessageTemplateSettings, RiskSettings

    db = await connect_database(":memory:")
    try:
        await initialize_schema(db)
        repo = SettingsRepository(db)
        await repo.set_risk_settings(RiskSettings(min_volume_24h_usdt=2_500_000))
        await repo.set_alert_message_template(AlertMessageTemplateSettings(observation_limit=4))

        risk_validate_calls = 0
        orig_risk_validate = RiskSettings.model_validate

        def counting_risk_validate(value, *args, **kwargs):
            nonlocal risk_validate_calls
            risk_validate_calls += 1
            return orig_risk_validate(value, *args, **kwargs)

        template_validate_calls = 0
        orig_template_validate = AlertMessageTemplateSettings.model_validate

        def counting_template_validate(value, *args, **kwargs):
            nonlocal template_validate_calls
            template_validate_calls += 1
            return orig_template_validate(value, *args, **kwargs)

        monkeypatch.setattr(RiskSettings, "model_validate", counting_risk_validate)
        monkeypatch.setattr(AlertMessageTemplateSettings, "model_validate", counting_template_validate)

        first_risk = await repo.get_risk_settings()
        first_risk.excluded_symbols.append("MUTATEDUSDT")
        second_risk = await repo.get_risk_settings()
        assert risk_validate_calls == 0
        assert second_risk.min_volume_24h_usdt == 2_500_000
        assert "MUTATEDUSDT" not in second_risk.excluded_symbols

        first_tpl = await repo.get_alert_message_template()
        second_tpl = await repo.get_alert_message_template()
        assert template_validate_calls == 0
        assert first_tpl.observation_limit == second_tpl.observation_limit == 4

        # External raw SQL update must be picked up immediately with zero stale read.
        await db.execute(
            "UPDATE app_settings SET payload = ? WHERE key = 'risk'",
            (json.dumps({"min_volume_24h_usdt": 3_000_000}),),
        )
        await db.commit()
        updated_risk = await repo.get_risk_settings()
        assert updated_risk.min_volume_24h_usdt == 3_000_000
        assert risk_validate_calls == 1
        assert (await repo.get_risk_settings()).min_volume_24h_usdt == 3_000_000
        assert risk_validate_calls == 1
    finally:
        await db.close()
