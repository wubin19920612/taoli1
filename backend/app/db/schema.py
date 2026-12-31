import json

import aiosqlite


async def _migrate_alert_rule_excluded_labels(db: aiosqlite.Connection) -> None:
    labels_to_allow = {"MARK_INDEX_DEVIATION", "HUGE_SPREAD_VERIFY", "WIDE_SPREAD"}
    cursor = await db.execute("SELECT id, payload FROM alert_rules")
    rows = await cursor.fetchall()
    for row in rows:
        payload = json.loads(row["payload"])
        labels = payload.get("excluded_risk_labels")
        if not isinstance(labels, list) or not labels_to_allow.intersection(labels):
            continue
        payload["excluded_risk_labels"] = [
            label for label in labels if label not in labels_to_allow
        ]
        await db.execute(
            "UPDATE alert_rules SET payload = ?, updated_at = CURRENT_TIMESTAMP WHERE id = ?",
            (json.dumps(payload), row["id"]),
        )


async def _ensure_opportunity_history_columns(db: aiosqlite.Connection) -> None:
    cursor = await db.execute("PRAGMA table_info(opportunity_history)")
    rows = await cursor.fetchall()
    existing = {row["name"] for row in rows}
    columns: dict[str, str] = {
        "market_identity_json": "TEXT",
        "funding_next_rate_buy_scaled": "INTEGER",
        "funding_next_rate_sell_scaled": "INTEGER",
        "net_funding_next_scaled": "INTEGER",
        "buy_funding_interval_hours": "INTEGER",
        "sell_funding_interval_hours": "INTEGER",
        "net_funding_hourly_scaled": "INTEGER",
        "net_funding_daily_scaled": "INTEGER",
        "net_funding_next_hourly_scaled": "INTEGER",
        "net_funding_next_daily_scaled": "INTEGER",
        "funding_next_time_buy": "TEXT",
        "funding_next_time_sell": "TEXT",
    }
    for name, ddl in columns.items():
        if name in existing:
            continue
        await db.execute(f"ALTER TABLE opportunity_history ADD COLUMN {name} {ddl}")


async def _ensure_exchange_announcement_columns(db: aiosqlite.Connection) -> None:
    cursor = await db.execute("PRAGMA table_info(exchange_announcements)")
    rows = await cursor.fetchall()
    existing = {row["name"] for row in rows}
    columns: dict[str, str] = {
        "title_zh": "TEXT",
        "url_zh": "TEXT",
        "symbols_json": "TEXT NOT NULL DEFAULT '[]'",
        "market_type": "TEXT",
        "event_time": "TEXT",
        "event_schedule_json": "TEXT NOT NULL DEFAULT '[]'",
        "summary": "TEXT",
        "asset_research_json": "TEXT NOT NULL DEFAULT '[]'",
        "event_reminder_status": "TEXT NOT NULL DEFAULT 'not_applicable'",
        "event_reminder_sent_at": "TEXT",
    }
    for name, ddl in columns.items():
        if name in existing:
            continue
        await db.execute(f"ALTER TABLE exchange_announcements ADD COLUMN {name} {ddl}")


async def _ensure_second_level_sample_columns(db: aiosqlite.Connection) -> None:
    cursor = await db.execute("PRAGMA table_info(second_level_market_samples)")
    rows = await cursor.fetchall()
    existing = {row["name"] for row in rows}
    columns: dict[str, str] = {
        "spot_bid_size": "REAL",
        "spot_ask_size": "REAL",
        "future_bid_size": "REAL",
        "future_ask_size": "REAL",
    }
    for name, ddl in columns.items():
        if name in existing:
            continue
        await db.execute(f"ALTER TABLE second_level_market_samples ADD COLUMN {name} {ddl}")


async def _ensure_pair_spread_funding_columns(db: aiosqlite.Connection) -> None:
    cursor = await db.execute("PRAGMA table_info(pair_spread_funding_watchlist)")
    rows = await cursor.fetchall()
    existing = {row["name"] for row in rows}
    columns: dict[str, str] = {
        "leg1_dex": "TEXT",
        "leg2_dex": "TEXT",
    }
    for name, ddl in columns.items():
        if name in existing:
            continue
        await db.execute(f"ALTER TABLE pair_spread_funding_watchlist ADD COLUMN {name} {ddl}")


async def _ensure_oil_news_columns(db: aiosqlite.Connection) -> None:
    cursor = await db.execute("PRAGMA table_info(oil_news_items)")
    rows = await cursor.fetchall()
    existing = {row["name"] for row in rows}
    columns: dict[str, str] = {
        "title_zh": "TEXT",
        "summary_zh": "TEXT",
    }
    for name, ddl in columns.items():
        if name in existing:
            continue
        await db.execute(f"ALTER TABLE oil_news_items ADD COLUMN {name} {ddl}")


async def _ensure_mobile_inbox_session_hash(db: aiosqlite.Connection) -> None:
    async with db.execute("PRAGMA table_info(mobile_inbox_items)") as cursor:
        columns = {row[1] for row in await cursor.fetchall()}
    if "session_hash" not in columns:
        await db.execute("ALTER TABLE mobile_inbox_items ADD COLUMN session_hash TEXT NOT NULL DEFAULT ''")
    await db.execute(
        "CREATE INDEX IF NOT EXISTS idx_mobile_inbox_session_created_at ON mobile_inbox_items(session_hash, created_at)",
    )


async def _ensure_options_monitor_state_columns(db: aiosqlite.Connection) -> None:
    cursor = await db.execute("PRAGMA table_info(options_monitor_state)")
    rows = await cursor.fetchall()
    existing = {row["name"] for row in rows}
    if "state_version" not in existing:
        await db.execute(
            "ALTER TABLE options_monitor_state ADD COLUMN state_version INTEGER NOT NULL DEFAULT 1"
        )


async def _ensure_semi_signals_v2_columns(db: aiosqlite.Connection) -> None:
    """P0-b 无损增量列迁移：semi_signals 全可空新增列，零 rollback、向后兼容 Android 与老测试。"""
    cursor = await db.execute("PRAGMA table_info(semi_signals)")
    rows = await cursor.fetchall()
    existing = {row["name"] for row in rows}
    columns: dict[str, str] = {
        "group_key": "TEXT",
        "wave_id": "TEXT",
        "tier": "TEXT",
        "family": "TEXT",
        "h_star": "TEXT",
        "v_star": "REAL",
        "defects_json": "TEXT",
        "frontier_json": "TEXT",
        "primary_since_ts": "INTEGER",
    }
    for name, ddl in columns.items():
        if name in existing:
            continue
        await db.execute(f"ALTER TABLE semi_signals ADD COLUMN {name} {ddl}")
    await db.execute(
        "CREATE INDEX IF NOT EXISTS idx_semi_signals_group_key ON semi_signals(group_key)"
    )


async def _ensure_astro_trade_rounds_snapshot_column(db: aiosqlite.Connection) -> None:
    """P0-b 交易留档关联 semi_snapshots.id（全可空无损迁移，零 rollback）。"""
    cursor = await db.execute("PRAGMA table_info(astro_trade_rounds)")
    rows = await cursor.fetchall()
    existing = {row["name"] for row in rows}
    if existing and "open_snapshot_id" not in existing:
        await db.execute("ALTER TABLE astro_trade_rounds ADD COLUMN open_snapshot_id INTEGER")


_ASTRO_TRADE_RECONCILE_COLUMNS: tuple[tuple[str, str], ...] = (
    ("reconcile_status", "TEXT"),
    ("reconciled_at_ms", "INTEGER"),
    ("reconcile_error", "TEXT"),
    ("actual_open_avg_a", "REAL"),
    ("actual_open_avg_b", "REAL"),
    ("actual_close_avg_a", "REAL"),
    ("actual_close_avg_b", "REAL"),
    ("actual_open_spread_pct", "REAL"),
    ("actual_close_spread_pct", "REAL"),
    ("actual_spread_capture_pct", "REAL"),
    ("actual_trade_pnl_usdt", "REAL"),
    ("actual_funding_usdt", "REAL"),
    ("actual_fee_usdt", "REAL"),
    ("actual_net_pnl_usdt", "REAL"),
    ("actual_trade_count", "INTEGER"),
    ("actual_funding_count", "INTEGER"),
    ("reconcile_meta_json", "TEXT"),
)


async def _ensure_astro_trade_rounds_reconcile_columns(db: aiosqlite.Connection) -> None:
    """#T080 幂等扩展真账对账可空列（零 rollback、零重建、旧库零数据丢失）。"""
    cursor = await db.execute("PRAGMA table_info(astro_trade_rounds)")
    rows = await cursor.fetchall()
    existing = {row["name"] for row in rows}
    if not existing:
        return
    for col_name, col_type in _ASTRO_TRADE_RECONCILE_COLUMNS:
        if col_name not in existing:
            await db.execute(f"ALTER TABLE astro_trade_rounds ADD COLUMN {col_name} {col_type}")


async def _ensure_semi_feedback_tables(db: aiosqlite.Connection) -> None:
    """P0-b 不可变三表（semi_snapshots / semi_labels / semi_outcomes）与单语句原子标注视图触发器。"""
    await db.executescript(
        """
        CREATE TABLE IF NOT EXISTS semi_snapshots (
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          ts_ms INTEGER NOT NULL,
          event TEXT NOT NULL CHECK(event IN ('ENTER','TIER_CHANGE','PRIMARY_SWITCH','CLOSE','USER_ACTION','MATERIAL','SETTLE','NEG_SAMPLE')),
          group_key TEXT NOT NULL,
          wave_id TEXT NOT NULL,
          signal_id TEXT,
          symbol TEXT NOT NULL,
          tier TEXT NOT NULL CHECK(tier IN ('S','J','O','DROPPED')),
          family TEXT NOT NULL,
          h_star TEXT NOT NULL,
          v_star REAL NOT NULL,
          score REAL NOT NULL,
          primary_route_key TEXT NOT NULL,
          params_hash TEXT NOT NULL,
          features_json TEXT NOT NULL,
          client_event_id TEXT
        );

        CREATE INDEX IF NOT EXISTS idx_semi_snapshots_group_ts
          ON semi_snapshots(group_key, ts_ms DESC);
        CREATE INDEX IF NOT EXISTS idx_semi_snapshots_symbol_ts
          ON semi_snapshots(symbol, ts_ms DESC);
        CREATE INDEX IF NOT EXISTS idx_semi_snapshots_event_ts
          ON semi_snapshots(event, ts_ms DESC);
        CREATE UNIQUE INDEX IF NOT EXISTS idx_semi_snapshots_client_event_id
          ON semi_snapshots(client_event_id) WHERE client_event_id IS NOT NULL;

        CREATE TABLE IF NOT EXISTS semi_labels (
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          snapshot_id INTEGER NOT NULL REFERENCES semi_snapshots(id),
          ts_ms INTEGER NOT NULL,
          group_key TEXT NOT NULL,
          symbol TEXT NOT NULL,
          source TEXT NOT NULL,
          label TEXT NOT NULL,
          weight REAL NOT NULL DEFAULT 1.0,
          reason TEXT NOT NULL DEFAULT '',
          preferred_route_key TEXT,
          preferred_over_json TEXT,
          journal_id TEXT,
          label_lag_s REAL
        );

        CREATE INDEX IF NOT EXISTS idx_semi_labels_snapshot
          ON semi_labels(snapshot_id);
        CREATE INDEX IF NOT EXISTS idx_semi_labels_group_ts
          ON semi_labels(group_key, ts_ms DESC);
        CREATE INDEX IF NOT EXISTS idx_semi_labels_journal
          ON semi_labels(journal_id) WHERE journal_id IS NOT NULL;

        CREATE TABLE IF NOT EXISTS semi_outcomes (
          snapshot_id INTEGER NOT NULL REFERENCES semi_snapshots(id),
          horizon_m INTEGER NOT NULL CHECK(horizon_m IN (15, 60, 240, 480)),
          recorded_at_ms INTEGER NOT NULL,
          pnl_end REAL,
          funding_realized REAL NOT NULL DEFAULT 0.0,
          settled_n INTEGER NOT NULL DEFAULT 0,
          mfe_pct REAL,
          mfe_ts INTEGER,
          mae_pct REAL,
          mae_ts INTEGER,
          approx INTEGER NOT NULL DEFAULT 0,
          late_s REAL NOT NULL DEFAULT 0.0,
          PRIMARY KEY (snapshot_id, horizon_m)
        );

        -- 单语句原子视图触发器：打标同步先插 USER_ACTION 快照再用 last_insert_rowid() 插 semi_labels，彻底杜绝外键断裂与跨 await 事务撕裂
        CREATE VIEW IF NOT EXISTS semi_user_label_tx AS
          SELECT
            CAST(NULL AS INTEGER) AS ts_ms,
            CAST(NULL AS TEXT) AS group_key,
            CAST(NULL AS TEXT) AS wave_id,
            CAST(NULL AS TEXT) AS signal_id,
            CAST(NULL AS TEXT) AS symbol,
            CAST(NULL AS TEXT) AS tier,
            CAST(NULL AS TEXT) AS family,
            CAST(NULL AS TEXT) AS h_star,
            CAST(NULL AS REAL) AS v_star,
            CAST(NULL AS REAL) AS score,
            CAST(NULL AS TEXT) AS primary_route_key,
            CAST(NULL AS TEXT) AS params_hash,
            CAST(NULL AS TEXT) AS features_json,
            CAST(NULL AS TEXT) AS client_event_id,
            CAST(NULL AS TEXT) AS source,
            CAST(NULL AS TEXT) AS label,
            CAST(NULL AS REAL) AS weight,
            CAST(NULL AS TEXT) AS reason,
            CAST(NULL AS TEXT) AS preferred_route_key,
            CAST(NULL AS TEXT) AS preferred_over_json,
            CAST(NULL AS TEXT) AS journal_id,
            CAST(NULL AS REAL) AS label_lag_s;

        CREATE TRIGGER IF NOT EXISTS apply_semi_user_label_tx
        INSTEAD OF INSERT ON semi_user_label_tx BEGIN
          INSERT INTO semi_snapshots (
            ts_ms, event, group_key, wave_id, signal_id, symbol, tier, family,
            h_star, v_star, score, primary_route_key, params_hash, features_json, client_event_id
          ) VALUES (
            NEW.ts_ms, 'USER_ACTION', NEW.group_key, NEW.wave_id, NEW.signal_id, NEW.symbol,
            NEW.tier, NEW.family, NEW.h_star, NEW.v_star, NEW.score, NEW.primary_route_key,
            NEW.params_hash, NEW.features_json, NEW.client_event_id
          );
          INSERT INTO semi_labels (
            snapshot_id, ts_ms, group_key, symbol, source, label, weight,
            reason, preferred_route_key, preferred_over_json, journal_id, label_lag_s
          ) VALUES (
            last_insert_rowid(), NEW.ts_ms, NEW.group_key, NEW.symbol, NEW.source, NEW.label,
            COALESCE(NEW.weight, 1.0), COALESCE(NEW.reason, ''),
            NEW.preferred_route_key, NEW.preferred_over_json, NEW.journal_id, NEW.label_lag_s
          );
        END;
        """
    )


_ASTRO_CARD_OPS_COLS: tuple[str, ...] = (
    "id",
    "idempotency_key",
    "created_at_ms",
    "updated_at_ms",
    "source",
    "session_hash_prefix",
    "client_ip",
    "browser_label",
    "card_id",
    "card_name",
    "pair_type",
    "kind",
    "risk_level",
    "risk_flag_codes",
    "holding_at_write",
    "diff_json",
    "diff_hash",
    "before_fp",
    "after_fp",
    "status",
    "error_code",
    "message",
)

_ASTRO_CARD_OPS_DEFAULT_EMPTY_TEXT_COLS: frozenset[str] = frozenset(
    {
        "session_hash_prefix",
        "client_ip",
        "browser_label",
        "card_id",
        "card_name",
        "pair_type",
        "diff_hash",
        "before_fp",
        "after_fp",
        "error_code",
        "message",
    }
)


_ASTRO_CARD_OPS_KINDS: tuple[str, ...] = (
    "control",
    "params",
    "switch",
    "reconcile",
    "delete",
    "safe_close",
)


def _astro_card_ops_ddl(table: str, kinds: tuple[str, ...] = _ASTRO_CARD_OPS_KINDS) -> str:
    kinds_sql = ",".join(f"'{k}'" for k in kinds)
    return f"""
        CREATE TABLE IF NOT EXISTS {table} (
          id TEXT PRIMARY KEY,
          idempotency_key TEXT NOT NULL UNIQUE,
          created_at_ms INTEGER NOT NULL,
          updated_at_ms INTEGER NOT NULL,
          source TEXT NOT NULL CHECK(source IN ('web','web_l0','mobile_kill')),
          session_hash_prefix TEXT NOT NULL DEFAULT '',
          client_ip TEXT NOT NULL DEFAULT '',
          browser_label TEXT NOT NULL DEFAULT '',
          card_id TEXT NOT NULL DEFAULT '',
          card_name TEXT NOT NULL DEFAULT '',
          pair_type TEXT NOT NULL DEFAULT '',
          kind TEXT NOT NULL CHECK(kind IN ({kinds_sql})),
          risk_level TEXT NOT NULL DEFAULT 'L0',
          risk_flag_codes TEXT NOT NULL DEFAULT '[]',
          holding_at_write INTEGER NOT NULL DEFAULT 0,
          diff_json TEXT NOT NULL DEFAULT '[]',
          diff_hash TEXT NOT NULL DEFAULT '',
          before_fp TEXT NOT NULL DEFAULT '',
          after_fp TEXT NOT NULL DEFAULT '',
          status TEXT NOT NULL CHECK(status IN ('submitting','confirmed','confirmed_by_recheck','failed','unknown','not_applied','diverged')),
          error_code TEXT NOT NULL DEFAULT '',
          message TEXT NOT NULL DEFAULT ''
        );
    """


async def _migrate_astro_card_ops_kind_constraints(
    db: aiosqlite.Connection,
    required: tuple[str, ...] = _ASTRO_CARD_OPS_KINDS,
) -> None:
    """无损幂等迁移 astro_card_ops：扩展 kind CHECK 以覆盖 required 全集（零 rollback、零新连接、兼容 4/5/6-kind 及残留 __mig 自愈）。"""
    async with db.execute(
        "SELECT sql FROM sqlite_master WHERE type='table' AND name='astro_card_ops'"
    ) as cursor:
        row = await cursor.fetchone()
    if row is None:
        return
    table_sql = str(row["sql"] or "")
    if all(f"'{k}'" in table_sql for k in required):
        await db.execute("DROP TABLE IF EXISTS astro_card_ops__mig")
        await db.execute(
            "CREATE INDEX IF NOT EXISTS idx_astro_card_ops_card_status ON astro_card_ops(card_id, status)"
        )
        await db.execute(
            "CREATE INDEX IF NOT EXISTS idx_astro_card_ops_created ON astro_card_ops(created_at_ms DESC)"
        )
        return

    async with db.execute("PRAGMA table_info(astro_card_ops)") as cursor:
        existing_cols = {str(r["name"]) for r in await cursor.fetchall()}

    select_exprs: list[str] = []
    for col in _ASTRO_CARD_OPS_COLS:
        if col in existing_cols:
            select_exprs.append(col)
        elif col in _ASTRO_CARD_OPS_DEFAULT_EMPTY_TEXT_COLS:
            select_exprs.append(f"'' AS {col}")
        else:
            raise RuntimeError(f"astro_card_ops 缺少必需列 {col}，无法安全迁移 kind CHECK 约束")

    cols_csv = ", ".join(_ASTRO_CARD_OPS_COLS)
    select_csv = ", ".join(select_exprs)
    mig_ddl = _astro_card_ops_ddl("astro_card_ops__mig", kinds=required)
    await db.commit()
    await db.executescript(
        f"""
        BEGIN IMMEDIATE;
        DROP TABLE IF EXISTS astro_card_ops__mig;
        {mig_ddl}
        INSERT INTO astro_card_ops__mig ({cols_csv})
        SELECT {select_csv} FROM astro_card_ops;
        DROP TABLE astro_card_ops;
        ALTER TABLE astro_card_ops__mig RENAME TO astro_card_ops;
        CREATE INDEX IF NOT EXISTS idx_astro_card_ops_card_status
          ON astro_card_ops(card_id, status);
        CREATE INDEX IF NOT EXISTS idx_astro_card_ops_created
          ON astro_card_ops(created_at_ms DESC);
        COMMIT;
        """
    )


async def _migrate_astro_card_ops_kind_delete(db: aiosqlite.Connection) -> None:
    """向后兼容别名：转发至通用 kind CHECK 迁移。"""
    await _migrate_astro_card_ops_kind_constraints(db)


async def initialize_schema(db: aiosqlite.Connection) -> None:
    await db.executescript(
        """
        CREATE TABLE IF NOT EXISTS alert_rules (
          id TEXT PRIMARY KEY,
          payload TEXT NOT NULL,
          created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
          updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        );

        CREATE TABLE IF NOT EXISTS alert_delivery_state (
          key TEXT PRIMARY KEY,
          last_sent_at TEXT,
          retry_after TEXT,
          retry_attempts INTEGER NOT NULL DEFAULT 0,
          pending_since TEXT,
          updated_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS astro_card_attempts (
          route_key TEXT PRIMARY KEY,
          pair_name TEXT NOT NULL,
          source TEXT NOT NULL CHECK(source IN ('alert','live_pilot','manual','preadd')),
          state TEXT NOT NULL CHECK(state IN ('pending','created','failed','unknown','reconciled')),
          open_enabled INTEGER NOT NULL CHECK(open_enabled IN (0,1)),
          request_json TEXT NOT NULL,
          result_message TEXT NOT NULL,
          created_at TEXT NOT NULL,
          updated_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS mobile_card_pins (
            card_id TEXT PRIMARY KEY NOT NULL,
            pinned_at REAL NOT NULL
        );
        CREATE TABLE IF NOT EXISTS mobile_inbox_items (
            id TEXT PRIMARY KEY NOT NULL,
            client_id TEXT UNIQUE NOT NULL,
            session_hash TEXT NOT NULL,
            created_at INTEGER UNIQUE NOT NULL,
            text TEXT,
            note TEXT,
            source_app TEXT,
            images TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'new' CHECK (status IN ('new', 'researched', 'dropped')),
            result TEXT,
            synced_at INTEGER,
            files_purged_at INTEGER
        );
        CREATE TABLE IF NOT EXISTS mobile_ops_devices (
            device_id TEXT PRIMARY KEY, public_key TEXT NOT NULL, label TEXT NOT NULL,
            created_at REAL NOT NULL, revoked_at REAL
        );
        CREATE TABLE IF NOT EXISTS mobile_ops_settings (
            singleton INTEGER PRIMARY KEY CHECK(singleton = 1),
            unlock_minutes INTEGER NOT NULL CHECK(unlock_minutes BETWEEN 1 AND 30)
        );
        INSERT OR IGNORE INTO mobile_ops_settings (singleton, unlock_minutes) VALUES (1, 5);
        CREATE TABLE IF NOT EXISTS mobile_ops_switch (
            singleton INTEGER PRIMARY KEY CHECK(singleton = 1),
            enabled INTEGER NOT NULL CHECK(enabled IN (0, 1)),
            changed_at REAL, changed_by TEXT
        );
        CREATE TABLE IF NOT EXISTS mobile_push_devices (
            token TEXT PRIMARY KEY NOT NULL, session_hash TEXT NOT NULL, kinds TEXT NOT NULL,
            threshold_pp REAL NOT NULL, created_at REAL NOT NULL, updated_at REAL NOT NULL,
            last_error TEXT
        );
        CREATE TABLE IF NOT EXISTS mobile_alert_events (
          id INTEGER PRIMARY KEY, created_at REAL NOT NULL, kind TEXT NOT NULL, title TEXT NOT NULL,
          body TEXT NOT NULL, level TEXT NOT NULL, symbol TEXT, card_name TEXT
        );
        CREATE INDEX IF NOT EXISTS idx_mobile_alert_events_created_at ON mobile_alert_events(created_at);

        -- A transition and its audit event commit together on the shared autocommit connection.
        CREATE VIEW IF NOT EXISTS mobile_ops_switch_change AS
            SELECT enabled, changed_at, changed_by, NULL AS title, NULL AS body FROM mobile_ops_switch;
        CREATE TRIGGER IF NOT EXISTS apply_mobile_ops_switch_change
        INSTEAD OF INSERT ON mobile_ops_switch_change BEGIN
            INSERT OR REPLACE INTO mobile_ops_switch(singleton, enabled, changed_at, changed_by)
                VALUES (1, NEW.enabled, NEW.changed_at, NEW.changed_by);
            INSERT INTO mobile_alert_events(created_at, kind, title, body, level)
                VALUES (NEW.changed_at, 'card_control', NEW.title, NEW.body, 'urgent');
        END;

        CREATE TABLE IF NOT EXISTS alert_events (
          id TEXT PRIMARY KEY,
          rule_id TEXT NOT NULL,
          opportunity_id TEXT NOT NULL,
          symbol TEXT NOT NULL,
          status TEXT NOT NULL,
          message TEXT NOT NULL,
          created_at TEXT NOT NULL
        );

        CREATE INDEX IF NOT EXISTS idx_alert_events_created_at
          ON alert_events(created_at DESC);
        CREATE INDEX IF NOT EXISTS idx_alert_events_rule_symbol_time
          ON alert_events(rule_id, symbol, created_at DESC);

        CREATE TABLE IF NOT EXISTS phone_price_alert_rules (
          id TEXT PRIMARY KEY,
          payload TEXT NOT NULL,
          created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
          updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        );

        CREATE TABLE IF NOT EXISTS phone_price_alert_events (
          id TEXT PRIMARY KEY,
          rule_id TEXT NOT NULL,
          symbol TEXT NOT NULL,
          exchange TEXT NOT NULL,
          market_type TEXT NOT NULL,
          price_field TEXT NOT NULL,
          condition TEXT NOT NULL,
          target_price REAL NOT NULL,
          observed_price REAL NOT NULL,
          status TEXT NOT NULL,
          message TEXT NOT NULL,
          created_at TEXT NOT NULL
        );

        CREATE INDEX IF NOT EXISTS idx_phone_price_alert_events_time
          ON phone_price_alert_events(created_at DESC);
        CREATE INDEX IF NOT EXISTS idx_phone_price_alert_events_rule_time
          ON phone_price_alert_events(rule_id, created_at DESC);

        CREATE TABLE IF NOT EXISTS app_settings (
          key TEXT PRIMARY KEY,
          payload TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS account_connections (
          id TEXT PRIMARY KEY,
          exchange TEXT NOT NULL,
          account_label TEXT NOT NULL,
          enabled INTEGER NOT NULL DEFAULT 1,
          include_spot INTEGER NOT NULL DEFAULT 1,
          include_futures INTEGER NOT NULL DEFAULT 1,
          dex TEXT,
          credential_hint TEXT NOT NULL,
          encrypted_credentials TEXT NOT NULL,
          last_test_state TEXT,
          last_test_message TEXT,
          last_tested_at TEXT,
          created_at TEXT NOT NULL,
          updated_at TEXT NOT NULL
        );

        CREATE INDEX IF NOT EXISTS idx_account_connections_exchange
          ON account_connections(exchange, updated_at DESC);

        CREATE TABLE IF NOT EXISTS opportunity_history (
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          observed_at TEXT NOT NULL,
          opportunity_id TEXT NOT NULL,
          type TEXT NOT NULL,
          symbol TEXT NOT NULL,
          buy_exchange TEXT NOT NULL,
          buy_market_type TEXT NOT NULL,
          sell_exchange TEXT NOT NULL,
          sell_market_type TEXT NOT NULL,
          open_spread_scaled INTEGER NOT NULL,
          close_spread_scaled INTEGER NOT NULL,
          fee_adjusted_open_scaled INTEGER NOT NULL,
          spread_width_scaled INTEGER NOT NULL,
          funding_rate_buy_scaled INTEGER,
          funding_rate_sell_scaled INTEGER,
          funding_next_rate_buy_scaled INTEGER,
          funding_next_rate_sell_scaled INTEGER,
          net_funding_scaled INTEGER,
          net_funding_next_scaled INTEGER,
          buy_funding_interval_hours INTEGER,
          sell_funding_interval_hours INTEGER,
          net_funding_hourly_scaled INTEGER,
          net_funding_daily_scaled INTEGER,
          net_funding_next_hourly_scaled INTEGER,
          net_funding_next_daily_scaled INTEGER,
          funding_next_time_buy TEXT,
          funding_next_time_sell TEXT,
          buy_volume_24h_usdt REAL,
          sell_volume_24h_usdt REAL,
          risk_label_mask INTEGER NOT NULL DEFAULT 0
        );

        CREATE INDEX IF NOT EXISTS idx_opportunity_history_symbol_time
          ON opportunity_history(symbol, observed_at DESC);
        CREATE INDEX IF NOT EXISTS idx_opportunity_history_opp_time
          ON opportunity_history(opportunity_id, observed_at DESC);
        CREATE INDEX IF NOT EXISTS idx_opportunity_history_type_time
          ON opportunity_history(type, observed_at DESC);
        CREATE INDEX IF NOT EXISTS idx_opportunity_history_time
          ON opportunity_history(observed_at DESC);

        CREATE TABLE IF NOT EXISTS index_component_snapshots (
          exchange TEXT NOT NULL,
          symbol TEXT NOT NULL,
          component_hash TEXT NOT NULL,
          components_json TEXT NOT NULL,
          source TEXT NOT NULL,
          observed_at TEXT NOT NULL,
          updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
          PRIMARY KEY (exchange, symbol)
        );

        CREATE TABLE IF NOT EXISTS index_component_changes (
          id TEXT PRIMARY KEY,
          exchange TEXT NOT NULL,
          symbol TEXT NOT NULL,
          old_hash TEXT NOT NULL,
          new_hash TEXT NOT NULL,
          old_components_json TEXT NOT NULL,
          new_components_json TEXT NOT NULL,
          added_components_json TEXT NOT NULL,
          removed_components_json TEXT NOT NULL,
          changed_components_json TEXT NOT NULL,
          source TEXT NOT NULL,
          alert_status TEXT NOT NULL,
          created_at TEXT NOT NULL
        );

        CREATE INDEX IF NOT EXISTS idx_index_component_changes_symbol_time
          ON index_component_changes(symbol, created_at DESC);
        CREATE INDEX IF NOT EXISTS idx_index_component_changes_exchange_time
          ON index_component_changes(exchange, created_at DESC);
        CREATE INDEX IF NOT EXISTS idx_index_component_changes_time
          ON index_component_changes(created_at DESC);

        CREATE TABLE IF NOT EXISTS index_component_price_samples (
          exchange TEXT NOT NULL,
          symbol TEXT NOT NULL,
          bucket_at TEXT NOT NULL,
          observed_at TEXT NOT NULL,
          index_price REAL NOT NULL,
          PRIMARY KEY (exchange, symbol, bucket_at)
        );

        CREATE INDEX IF NOT EXISTS idx_index_component_price_samples_time
          ON index_component_price_samples(observed_at);

        CREATE TABLE IF NOT EXISTS index_component_trend_followups (
          change_id TEXT PRIMARY KEY,
          exchange TEXT NOT NULL,
          symbol TEXT NOT NULL,
          detected_at TEXT NOT NULL,
          due_at TEXT NOT NULL,
          baseline_price REAL NOT NULL,
          status TEXT NOT NULL DEFAULT 'pending'
        );

        CREATE INDEX IF NOT EXISTS idx_index_component_trend_followups_due
          ON index_component_trend_followups(status, due_at);

        CREATE TABLE IF NOT EXISTS index_component_watchlist (
          id TEXT PRIMARY KEY,
          symbol TEXT NOT NULL UNIQUE,
          note TEXT,
          created_at TEXT NOT NULL
        );

        CREATE INDEX IF NOT EXISTS idx_index_component_watchlist_symbol
          ON index_component_watchlist(symbol);

        CREATE TABLE IF NOT EXISTS index_component_auto_watchlist (
          source TEXT NOT NULL,
          symbol TEXT NOT NULL,
          updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
          PRIMARY KEY (source, symbol)
        );

        CREATE TABLE IF NOT EXISTS exchange_announcements (
          id TEXT PRIMARY KEY,
          exchange TEXT NOT NULL,
          announcement_id TEXT NOT NULL,
          kind TEXT NOT NULL,
          title TEXT NOT NULL,
          url TEXT NOT NULL,
          source TEXT NOT NULL,
          title_zh TEXT,
          url_zh TEXT,
          category TEXT,
          symbols_json TEXT NOT NULL DEFAULT '[]',
          market_type TEXT,
          event_time TEXT,
          event_schedule_json TEXT NOT NULL DEFAULT '[]',
          summary TEXT,
          asset_research_json TEXT NOT NULL DEFAULT '[]',
          published_at TEXT NOT NULL,
          fetched_at TEXT NOT NULL,
          alert_status TEXT NOT NULL,
          event_reminder_status TEXT NOT NULL DEFAULT 'not_applicable',
          event_reminder_sent_at TEXT,
          UNIQUE(exchange, source, announcement_id)
        );

        CREATE INDEX IF NOT EXISTS idx_exchange_announcements_time
          ON exchange_announcements(published_at DESC);
        CREATE INDEX IF NOT EXISTS idx_exchange_announcements_exchange_time
          ON exchange_announcements(exchange, published_at DESC);
        CREATE INDEX IF NOT EXISTS idx_exchange_announcements_cross_source_time
          ON exchange_announcements(exchange, julianday(published_at));
        CREATE INDEX IF NOT EXISTS idx_exchange_announcements_kind_time
          ON exchange_announcements(kind, published_at DESC);

        CREATE TABLE IF NOT EXISTS announcement_provider_state (
          key TEXT PRIMARY KEY,
          payload TEXT NOT NULL,
          updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        );

        CREATE TABLE IF NOT EXISTS oil_news_items (
          id TEXT PRIMARY KEY,
          fingerprint TEXT NOT NULL UNIQUE,
          external_id TEXT NOT NULL,
          source TEXT NOT NULL,
          source_feed TEXT NOT NULL,
          title TEXT NOT NULL,
          title_zh TEXT,
          url TEXT NOT NULL,
          summary TEXT,
          summary_zh TEXT,
          published_at TEXT NOT NULL,
          fetched_at TEXT NOT NULL,
          categories_json TEXT NOT NULL DEFAULT '[]',
          severity TEXT NOT NULL,
          impact_score INTEGER NOT NULL,
          direction TEXT NOT NULL,
          confidence REAL NOT NULL,
          horizon TEXT NOT NULL,
          rationale_json TEXT NOT NULL DEFAULT '[]',
          risk_note TEXT NOT NULL,
          market_symbol TEXT,
          market_price REAL,
          market_change_1h_pct REAL,
          market_observed_at TEXT,
          alert_status TEXT NOT NULL,
          alerted_at TEXT,
          UNIQUE(source_feed, external_id)
        );

        CREATE INDEX IF NOT EXISTS idx_oil_news_items_time
          ON oil_news_items(published_at DESC);
        CREATE INDEX IF NOT EXISTS idx_oil_news_items_severity_time
          ON oil_news_items(severity, published_at DESC);
        CREATE INDEX IF NOT EXISTS idx_oil_news_items_direction_time
          ON oil_news_items(direction, published_at DESC);

        CREATE TABLE IF NOT EXISTS funding_research_market_snapshots (
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          observed_at TEXT NOT NULL,
          exchange TEXT NOT NULL,
          symbol TEXT NOT NULL,
          market_type TEXT NOT NULL,
          bid REAL NOT NULL,
          ask REAL NOT NULL,
          bid_size REAL,
          ask_size REAL,
          volume_24h_usdt REAL,
          funding_rate_pct REAL,
          funding_next_rate_pct REAL,
          funding_interval_hours REAL,
          funding_next_time TEXT,
          mark_price REAL,
          index_price REAL,
          raw_symbol TEXT NOT NULL,
          payload TEXT NOT NULL
        );

        CREATE INDEX IF NOT EXISTS idx_funding_research_market_symbol_time
          ON funding_research_market_snapshots(symbol, observed_at DESC);
        CREATE INDEX IF NOT EXISTS idx_funding_research_market_exchange_time
          ON funding_research_market_snapshots(exchange, observed_at DESC);
        CREATE INDEX IF NOT EXISTS idx_funding_research_market_time
          ON funding_research_market_snapshots(observed_at DESC);

        CREATE TABLE IF NOT EXISTS funding_research_opportunity_snapshots (
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          observed_at TEXT NOT NULL,
          symbol TEXT NOT NULL,
          long_exchange TEXT NOT NULL,
          short_exchange TEXT NOT NULL,
          expected_net_funding_pct REAL,
          expected_basis_change_pct REAL NOT NULL,
          estimated_cost_pct REAL NOT NULL,
          risk_buffer_pct REAL NOT NULL,
          ev_pct REAL,
          score REAL NOT NULL,
          decision TEXT NOT NULL,
          basis_alignment TEXT NOT NULL,
          basis_diff_pct REAL,
          long_basis_pct REAL,
          short_basis_pct REAL,
          funding_window_hours REAL NOT NULL,
          next_settlement_time TEXT,
          minutes_to_settlement REAL,
          funding_source TEXT NOT NULL,
          risk_labels_json TEXT NOT NULL,
          reasons_json TEXT NOT NULL,
          payload TEXT NOT NULL
        );

        CREATE INDEX IF NOT EXISTS idx_funding_research_opp_symbol_time
          ON funding_research_opportunity_snapshots(symbol, observed_at DESC);
        CREATE INDEX IF NOT EXISTS idx_funding_research_opp_decision_time
          ON funding_research_opportunity_snapshots(decision, observed_at DESC);
        CREATE INDEX IF NOT EXISTS idx_funding_research_opp_pair_time
          ON funding_research_opportunity_snapshots(
            symbol, long_exchange, short_exchange, observed_at DESC
          );
        CREATE INDEX IF NOT EXISTS idx_funding_research_opp_time
          ON funding_research_opportunity_snapshots(observed_at DESC);

        CREATE TABLE IF NOT EXISTS funding_research_paper_trades (
          id TEXT PRIMARY KEY,
          status TEXT NOT NULL,
          symbol TEXT NOT NULL,
          long_exchange TEXT NOT NULL,
          short_exchange TEXT NOT NULL,
          opened_at TEXT NOT NULL,
          closed_at TEXT,
          open_long_basis_pct REAL,
          open_short_basis_pct REAL,
          open_basis_diff_pct REAL,
          close_long_basis_pct REAL,
          close_short_basis_pct REAL,
          close_basis_diff_pct REAL,
          expected_net_funding_pct REAL,
          expected_basis_change_pct REAL NOT NULL,
          expected_ev_pct REAL,
          score REAL NOT NULL,
          decision TEXT NOT NULL,
          realized_funding_pct REAL NOT NULL,
          realized_basis_change_pct REAL NOT NULL,
          estimated_cost_pct REAL NOT NULL,
          realized_pnl_pct REAL,
          max_adverse_ev_pct REAL,
          exit_reason TEXT,
          payload TEXT NOT NULL,
          created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
          updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        );

        CREATE INDEX IF NOT EXISTS idx_funding_research_paper_status_time
          ON funding_research_paper_trades(status, opened_at DESC);
        CREATE INDEX IF NOT EXISTS idx_funding_research_paper_symbol_time
          ON funding_research_paper_trades(symbol, opened_at DESC);
        CREATE INDEX IF NOT EXISTS idx_funding_research_paper_pair_status
          ON funding_research_paper_trades(symbol, long_exchange, short_exchange, status);

        CREATE TABLE IF NOT EXISTS second_level_market_samples (
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          observed_at TEXT NOT NULL,
          exchange TEXT NOT NULL,
          symbol TEXT NOT NULL,
          status TEXT NOT NULL,
          spot_bid REAL,
          spot_ask REAL,
          spot_bid_size REAL,
          spot_ask_size REAL,
          spot_mid REAL,
          spot_last REAL,
          future_bid REAL,
          future_ask REAL,
          future_bid_size REAL,
          future_ask_size REAL,
          future_mid REAL,
          future_last REAL,
          mark_price REAL,
          index_price REAL,
          mark_premium_pct REAL,
          mid_premium_pct REAL,
          funding_rate_pct REAL,
          raw_spot_symbol TEXT,
          raw_future_symbol TEXT,
          latency_ms REAL,
          error TEXT
        );

        CREATE INDEX IF NOT EXISTS idx_second_level_samples_symbol_time
          ON second_level_market_samples(symbol, observed_at DESC);
        CREATE INDEX IF NOT EXISTS idx_second_level_samples_exchange_time
          ON second_level_market_samples(exchange, observed_at DESC);
        CREATE INDEX IF NOT EXISTS idx_second_level_samples_pair_time
          ON second_level_market_samples(symbol, exchange, observed_at DESC);
        CREATE INDEX IF NOT EXISTS idx_second_level_samples_time
          ON second_level_market_samples(observed_at DESC);

        CREATE TABLE IF NOT EXISTS second_level_index_component_samples (
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          observed_at TEXT NOT NULL,
          target_exchange TEXT NOT NULL,
          symbol TEXT NOT NULL,
          component_source TEXT NOT NULL,
          component_symbol TEXT NOT NULL,
          weight_pct REAL,
          component_price REAL,
          contribution_price REAL,
          official_index_price REAL,
          reconstructed_index_price REAL,
          mark_price REAL,
          future_mid REAL,
          mark_premium_pct REAL,
          funding_rate_pct REAL,
          latency_ms REAL,
          error TEXT
        );

        CREATE INDEX IF NOT EXISTS idx_second_level_component_samples_symbol_time
          ON second_level_index_component_samples(symbol, observed_at DESC);
        CREATE INDEX IF NOT EXISTS idx_second_level_component_samples_target_time
          ON second_level_index_component_samples(target_exchange, observed_at DESC);
        CREATE INDEX IF NOT EXISTS idx_second_level_component_samples_component_time
          ON second_level_index_component_samples(
            target_exchange, symbol, component_source, component_symbol, observed_at DESC
          );
        CREATE INDEX IF NOT EXISTS idx_second_level_component_samples_time
          ON second_level_index_component_samples(observed_at DESC);

        CREATE TABLE IF NOT EXISTS negative_basis_watchlist (
          id TEXT PRIMARY KEY,
          payload TEXT NOT NULL,
          created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
          updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        );

        CREATE TABLE IF NOT EXISTS negative_basis_signal_samples (
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          watch_id TEXT NOT NULL,
          observed_at TEXT NOT NULL,
          symbol TEXT NOT NULL,
          spot_exchange TEXT NOT NULL,
          future_exchange TEXT NOT NULL,
          signal_level TEXT NOT NULL,
          score REAL NOT NULL,
          spot_premium_pct REAL,
          spot_price REAL,
          future_price REAL,
          spot_volume_24h_usdt REAL,
          future_volume_24h_usdt REAL,
          open_interest_usdt REAL,
          open_interest_change_pct REAL,
          long_account_pct REAL,
          short_account_pct REAL,
          long_short_ratio REAL,
          funding_rate_pct REAL,
          reasons_json TEXT NOT NULL DEFAULT '[]',
          created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
          FOREIGN KEY (watch_id) REFERENCES negative_basis_watchlist(id) ON DELETE CASCADE
        );

        CREATE INDEX IF NOT EXISTS idx_negative_basis_samples_symbol_time
          ON negative_basis_signal_samples(symbol, observed_at DESC);
        CREATE INDEX IF NOT EXISTS idx_negative_basis_samples_watch_time
          ON negative_basis_signal_samples(watch_id, observed_at DESC);
        CREATE INDEX IF NOT EXISTS idx_negative_basis_samples_level_time
          ON negative_basis_signal_samples(signal_level, observed_at DESC);
        CREATE INDEX IF NOT EXISTS idx_negative_basis_samples_time
          ON negative_basis_signal_samples(observed_at DESC);

        CREATE TABLE IF NOT EXISTS negative_basis_alert_events (
          id TEXT PRIMARY KEY,
          watch_id TEXT NOT NULL,
          symbol TEXT NOT NULL,
          spot_exchange TEXT NOT NULL,
          future_exchange TEXT NOT NULL,
          signal_level TEXT NOT NULL,
          score REAL NOT NULL,
          spot_premium_pct REAL,
          message TEXT NOT NULL,
          created_at TEXT NOT NULL,
          FOREIGN KEY (watch_id) REFERENCES negative_basis_watchlist(id) ON DELETE CASCADE
        );

        CREATE INDEX IF NOT EXISTS idx_negative_basis_events_symbol_time
          ON negative_basis_alert_events(symbol, created_at DESC);
        CREATE INDEX IF NOT EXISTS idx_negative_basis_events_watch_time
          ON negative_basis_alert_events(watch_id, created_at DESC);
        CREATE INDEX IF NOT EXISTS idx_negative_basis_events_time
          ON negative_basis_alert_events(created_at DESC);

        CREATE TABLE IF NOT EXISTS pair_spread_funding_watchlist (
          pair_key TEXT PRIMARY KEY,
          leg1_exchange TEXT NOT NULL,
          leg1_market_type TEXT NOT NULL,
          leg1_symbol TEXT NOT NULL,
          leg1_dex TEXT,
          leg2_exchange TEXT NOT NULL,
          leg2_market_type TEXT NOT NULL,
          leg2_symbol TEXT NOT NULL,
          leg2_dex TEXT,
          leg2_multiplier REAL NOT NULL,
          interval_seconds INTEGER NOT NULL DEFAULT 60,
          created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
          updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        );

        CREATE TABLE IF NOT EXISTS pair_spread_funding_samples (
          pair_key TEXT NOT NULL,
          bucket_at TEXT NOT NULL,
          left_rate_pct REAL,
          right_rate_pct REAL,
          net_rate_pct REAL,
          source TEXT NOT NULL DEFAULT 'minute_record',
          created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
          updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
          PRIMARY KEY (pair_key, bucket_at),
          FOREIGN KEY (pair_key) REFERENCES pair_spread_funding_watchlist(pair_key) ON DELETE CASCADE
        );

        CREATE INDEX IF NOT EXISTS idx_pair_spread_funding_samples_pair_time
          ON pair_spread_funding_samples(pair_key, bucket_at DESC);
        CREATE INDEX IF NOT EXISTS idx_pair_spread_funding_samples_time
          ON pair_spread_funding_samples(bucket_at);

        CREATE TABLE IF NOT EXISTS pair_spread_presets (
          id TEXT PRIMARY KEY,
          payload TEXT NOT NULL,
          saved_at TEXT NOT NULL,
          created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
          updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        );

        CREATE INDEX IF NOT EXISTS idx_pair_spread_presets_saved_at
          ON pair_spread_presets(saved_at DESC);

        CREATE TABLE IF NOT EXISTS hyperliquid_trade_status_watchlist (
          id TEXT PRIMARY KEY,
          raw_symbol TEXT NOT NULL,
          dex TEXT NOT NULL,
          payload TEXT NOT NULL,
          created_at TEXT NOT NULL,
          updated_at TEXT NOT NULL,
          UNIQUE(raw_symbol, dex)
        );

        CREATE INDEX IF NOT EXISTS idx_hl_trade_status_watch_updated
          ON hyperliquid_trade_status_watchlist(updated_at DESC);

        CREATE TABLE IF NOT EXISTS trade_availability_watchlist (
          id TEXT PRIMARY KEY,
          exchange TEXT NOT NULL,
          market_type TEXT NOT NULL,
          raw_symbol TEXT NOT NULL,
          dex TEXT NOT NULL DEFAULT '',
          payload TEXT NOT NULL,
          created_at TEXT NOT NULL,
          updated_at TEXT NOT NULL,
          UNIQUE(exchange, market_type, raw_symbol, dex)
        );

        CREATE INDEX IF NOT EXISTS idx_trade_availability_watch_updated
          ON trade_availability_watchlist(updated_at DESC);

        CREATE TABLE IF NOT EXISTS ah_close_anchor_state (
          pair_id TEXT PRIMARY KEY,
          anchor_date TEXT,
          anchor_target_at TEXT,
          anchor_captured_at TEXT,
          anchor_spread_pct REAL,
          anchor_leg_a_mid REAL,
          anchor_leg_b_mid REAL,
          anchor_source TEXT,
          state TEXT NOT NULL DEFAULT 'IDLE',
          episode_id TEXT,
          episode_anchor_date TEXT,
          episode_anchor_spread_pct REAL,
          episode_anchor_source TEXT,
          signal_dir INTEGER,
          entry_diff_pct REAL,
          entry_spread_pct REAL,
          entry_leg_a_mid REAL,
          entry_leg_b_mid REAL,
          entry_leg_a_vwap REAL,
          entry_leg_b_vwap REAL,
          entry_sim_qty_a REAL,
          entry_sim_qty_b REAL,
          entry_opened_at TEXT,
          exit_deadline_at TEXT,
          hard_deadline_at TEXT,
          escalated INTEGER NOT NULL DEFAULT 0,
          cooldown_until TEXT,
          updated_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS ah_close_anchor_events (
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          event_key TEXT NOT NULL UNIQUE,
          pair_id TEXT NOT NULL,
          episode_id TEXT,
          event_type TEXT NOT NULL,
          direction INTEGER,
          diff_pct REAL,
          spread_pct REAL,
          anchor_spread_pct REAL,
          anchor_source TEXT,
          payload_json TEXT NOT NULL,
          notify_required INTEGER NOT NULL DEFAULT 0,
          delivery_status TEXT NOT NULL DEFAULT 'skipped',
          delivery_attempts INTEGER NOT NULL DEFAULT 0,
          delivery_error TEXT,
          created_at TEXT NOT NULL,
          delivered_at TEXT
        );

        CREATE INDEX IF NOT EXISTS idx_ah_close_anchor_events_pair_time
          ON ah_close_anchor_events(pair_id, created_at DESC);
        CREATE INDEX IF NOT EXISTS idx_ah_close_anchor_events_delivery
          ON ah_close_anchor_events(delivery_status, created_at ASC);

        CREATE TABLE IF NOT EXISTS bn_offhours_funding_state (
          pair_id TEXT PRIMARY KEY,
          armed INTEGER NOT NULL DEFAULT 1,
          last_direction TEXT,
          last_session_start_utc TEXT,
          last_bn_funding_next_time TEXT,
          last_alert_gross_edge_8h_bps REAL,
          last_alert_net_edge_bps REAL,
          last_alert_at TEXT,
          cooldown_until TEXT,
          escalation_tier INTEGER NOT NULL DEFAULT 0,
          updated_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS bn_offhours_funding_events (
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          event_key TEXT NOT NULL UNIQUE,
          pair_id TEXT NOT NULL,
          symbol TEXT NOT NULL,
          event_type TEXT NOT NULL,
          direction TEXT,
          gross_edge_8h_bps REAL,
          hold_funding_bps REAL,
          net_edge_maker_bps REAL,
          net_edge_taker_bps REAL,
          rt_slippage_3k_bps REAL,
          session_start_utc TEXT,
          next_reopen_utc TEXT,
          bn_funding_next_time TEXT,
          payload_json TEXT NOT NULL,
          notify_required INTEGER NOT NULL DEFAULT 0,
          delivery_status TEXT NOT NULL DEFAULT 'skipped',
          delivery_attempts INTEGER NOT NULL DEFAULT 0,
          delivery_error TEXT,
          created_at TEXT NOT NULL,
          delivered_at TEXT
        );
        CREATE INDEX IF NOT EXISTS idx_bn_offhours_funding_events_pair_time
          ON bn_offhours_funding_events(pair_id, created_at DESC);
        CREATE INDEX IF NOT EXISTS idx_bn_offhours_funding_events_type_time
          ON bn_offhours_funding_events(event_type, created_at DESC);

        CREATE TABLE IF NOT EXISTS options_alert_rules (
          id TEXT PRIMARY KEY,
          name TEXT NOT NULL,
          rule_type TEXT NOT NULL,
          enabled INTEGER NOT NULL DEFAULT 1,
          exchange TEXT NOT NULL,
          underlying TEXT NOT NULL,
          params_json TEXT NOT NULL,
          cooldown_minutes INTEGER NOT NULL DEFAULT 60,
          confirm_hits INTEGER NOT NULL DEFAULT 2,
          revision INTEGER NOT NULL DEFAULT 1,
          created_at_ms INTEGER NOT NULL,
          updated_at_ms INTEGER NOT NULL
        );

        CREATE TABLE IF NOT EXISTS options_positions (
          id TEXT PRIMARY KEY,
          status TEXT NOT NULL,
          exchange TEXT NOT NULL,
          underlying TEXT NOT NULL,
          symbol TEXT NOT NULL,
          side TEXT NOT NULL,
          position_side TEXT NOT NULL,
          strike TEXT NOT NULL,
          expiry_ms INTEGER NOT NULL,
          unit TEXT NOT NULL,
          settlement_type TEXT NOT NULL,
          contract_verified INTEGER NOT NULL DEFAULT 0,
          quantity_contracts TEXT NOT NULL,
          entry_price_usd TEXT NOT NULL,
          entry_native_price TEXT,
          entry_fee_amount TEXT NOT NULL DEFAULT '0',
          entry_fee_currency TEXT NOT NULL DEFAULT 'USDT',
          opened_at_ms INTEGER NOT NULL,
          notes TEXT NOT NULL DEFAULT '',
          alerts_enabled INTEGER NOT NULL DEFAULT 1,
          cooldown_minutes INTEGER NOT NULL DEFAULT 120,
          remind_dte_hours_json TEXT NOT NULL DEFAULT '[24, 4]',
          dte_notified_hours_json TEXT NOT NULL DEFAULT '[]',
          take_profit_pct TEXT,
          stop_loss_pct TEXT,
          itm_alert_buffer_pct TEXT,
          max_abs_delta_alert REAL,
          closed_at_ms INTEGER,
          close_price TEXT,
          close_price_currency TEXT,
          close_fee_amount TEXT,
          close_fee_known INTEGER NOT NULL DEFAULT 0,
          revision INTEGER NOT NULL DEFAULT 1,
          created_at_ms INTEGER NOT NULL,
          updated_at_ms INTEGER NOT NULL
        );

        CREATE TABLE IF NOT EXISTS options_monitor_state (
          state_key TEXT PRIMARY KEY,
          hit_streak INTEGER NOT NULL DEFAULT 0,
          last_obs_key TEXT NOT NULL DEFAULT '',
          last_level TEXT NOT NULL DEFAULT '',
          last_digest TEXT NOT NULL DEFAULT '',
          last_live_at_ms INTEGER NOT NULL DEFAULT 0,
          live_cooldown_until_ms INTEGER NOT NULL DEFAULT 0,
          last_shadow_at_ms INTEGER NOT NULL DEFAULT 0,
          shadow_cooldown_until_ms INTEGER NOT NULL DEFAULT 0,
          state_version INTEGER NOT NULL DEFAULT 1,
          updated_at_ms INTEGER NOT NULL
        );

        CREATE TABLE IF NOT EXISTS options_alert_events (
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          event_key TEXT NOT NULL UNIQUE,
          source_type TEXT NOT NULL,
          source_id TEXT NOT NULL,
          trigger_kind TEXT NOT NULL,
          severity TEXT NOT NULL,
          exchange TEXT NOT NULL DEFAULT '',
          underlying TEXT NOT NULL DEFAULT '',
          symbol TEXT NOT NULL DEFAULT '',
          title TEXT NOT NULL,
          message_text TEXT NOT NULL,
          payload_json TEXT NOT NULL DEFAULT '{}',
          delivery_status TEXT NOT NULL,
          delivery_error TEXT NOT NULL DEFAULT '',
          created_at_ms INTEGER NOT NULL,
          delivered_at_ms INTEGER
        );

        CREATE INDEX IF NOT EXISTS idx_options_positions_status_expiry
          ON options_positions(status, expiry_ms);
        CREATE INDEX IF NOT EXISTS idx_options_alert_events_created
          ON options_alert_events(created_at_ms DESC);
        CREATE INDEX IF NOT EXISTS idx_options_alert_events_source
          ON options_alert_events(source_type, source_id, created_at_ms DESC);
        CREATE INDEX IF NOT EXISTS idx_options_alert_events_status
          ON options_alert_events(delivery_status, created_at_ms DESC);

        CREATE TABLE IF NOT EXISTS semi_signals (
          signal_id TEXT PRIMARY KEY,
          signal_key TEXT NOT NULL UNIQUE,
          strategy_type TEXT NOT NULL CHECK(strategy_type IN ('SPREAD_REVERSION','FUNDING_CARRY','EVENT_DRIVEN')),
          symbol TEXT NOT NULL,
          pair_type TEXT NOT NULL,
          route_json TEXT NOT NULL,
          metrics_json TEXT NOT NULL,
          red_flags_json TEXT NOT NULL DEFAULT '[]',
          score REAL NOT NULL DEFAULT 0,
          status TEXT NOT NULL CHECK(status IN ('ACTIVE','EXPIRED','INVALIDATED','DISMISSED')),
          delivery_state TEXT NOT NULL CHECK(delivery_state IN ('pending_push','active_pushed','pending_dismiss','dismissed','push_failed')),
          source_version INTEGER NOT NULL DEFAULT 1,
          expires_at_ms INTEGER NOT NULL,
          dismiss_reason TEXT NOT NULL DEFAULT '',
          retry_after_ms INTEGER NOT NULL DEFAULT 0,
          retry_count INTEGER NOT NULL DEFAULT 0,
          created_at_ms INTEGER NOT NULL,
          updated_at_ms INTEGER NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_semi_signals_status_updated
          ON semi_signals(status, updated_at_ms DESC);
        CREATE INDEX IF NOT EXISTS idx_semi_signals_delivery_retry
          ON semi_signals(delivery_state, retry_after_ms);

        CREATE TABLE IF NOT EXISTS astro_drafts (
          draft_id TEXT PRIMARY KEY,
          source TEXT NOT NULL CHECK(source IN ('event_intel_hmac','web_session','mobile_p256')),
          route_key TEXT NOT NULL,
          pair_name TEXT NOT NULL,
          pair_type TEXT NOT NULL,
          expected_action TEXT NOT NULL CHECK(expected_action IN ('CREATE_PAUSED','UPDATE_PAUSED_EMPTY')),
          expected_card_id TEXT,
          expected_state_fingerprint TEXT,
          plan_json TEXT NOT NULL,
          authoritative_pair_json TEXT NOT NULL,
          diff_json TEXT NOT NULL DEFAULT '[]',
          warnings_json TEXT NOT NULL DEFAULT '[]',
          status TEXT NOT NULL CHECK(status IN ('pending','submitting','confirmed','failed','unknown','expired')),
          result_message TEXT NOT NULL DEFAULT '',
          created_at_ms INTEGER NOT NULL,
          expires_at_ms INTEGER NOT NULL,
          confirmed_at_ms INTEGER,
          updated_at_ms INTEGER NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_astro_drafts_created
          ON astro_drafts(created_at_ms DESC);
        CREATE INDEX IF NOT EXISTS idx_astro_drafts_status_updated
          ON astro_drafts(status, updated_at_ms DESC);

        CREATE TABLE IF NOT EXISTS astro_card_seen_times (
          card_id TEXT PRIMARY KEY,
          first_seen_at_ms INTEGER NOT NULL,
          is_bootstrap INTEGER NOT NULL CHECK(is_bootstrap IN (0, 1))
        );

        CREATE TABLE IF NOT EXISTS web_astro_control_switch (
          singleton INTEGER PRIMARY KEY CHECK(singleton = 1),
          enabled INTEGER NOT NULL DEFAULT 0 CHECK(enabled IN (0, 1)),
          changed_at REAL NOT NULL DEFAULT 0,
          changed_by TEXT NOT NULL DEFAULT ''
        );
        INSERT OR IGNORE INTO web_astro_control_switch(singleton, enabled, changed_at, changed_by)
          VALUES (1, 0, 0, 'init');

        CREATE TABLE IF NOT EXISTS web_astro_control_preferences (
          singleton INTEGER PRIMARY KEY CHECK(singleton = 1),
          confirm_delete INTEGER NOT NULL DEFAULT 1 CHECK(confirm_delete IN (0, 1)),
          confirm_toggle INTEGER NOT NULL DEFAULT 1 CHECK(confirm_toggle IN (0, 1)),
          updated_at REAL NOT NULL DEFAULT 0,
          updated_by TEXT NOT NULL DEFAULT ''
        );
        INSERT OR IGNORE INTO web_astro_control_preferences(
          singleton, confirm_delete, confirm_toggle, updated_at, updated_by
        ) VALUES (1, 1, 1, 0, 'init');

        CREATE TABLE IF NOT EXISTS astro_trade_rounds (
          round_id TEXT PRIMARY KEY,
          card_id TEXT NOT NULL,
          card_name TEXT NOT NULL,
          pair_type TEXT NOT NULL,
          buy_ex TEXT NOT NULL,
          sell_ex TEXT NOT NULL,
          symbol_a TEXT,
          symbol_b TEXT,
          status TEXT NOT NULL CHECK(status IN ('OPEN','CLOSED','CLOSED_DISAPPEARED')),
          open_source TEXT NOT NULL DEFAULT 'LIVE_OPEN' CHECK(open_source IN ('LIVE_OPEN','RECOVERED_ON_STARTUP')),
          opened_at_ms INTEGER NOT NULL,
          closed_at_ms INTEGER,
          close_reason TEXT,
          fill_count INTEGER NOT NULL DEFAULT 1,
          add_count INTEGER NOT NULL DEFAULT 0,
          reduce_count INTEGER NOT NULL DEFAULT 0,
          open_signal_id TEXT,
          open_signal_strategy TEXT,
          open_signal_trigger_mode TEXT,
          open_avg_a REAL,
          open_avg_b REAL,
          peak_notional_usdt REAL NOT NULL DEFAULT 0,
          last_qty_a REAL NOT NULL DEFAULT 0,
          last_qty_b REAL NOT NULL DEFAULT 0,
          last_avg_open_a REAL,
          last_avg_open_b REAL,
          last_notional_usdt REAL NOT NULL DEFAULT 0,
          last_unrealized_usdt REAL,
          max_unrealized_usdt REAL,
          min_unrealized_usdt REAL,
          open_spread_pct REAL,
          close_spread_pct REAL,
          close_realized_profit REAL,
          est_pnl_usdt REAL,
          est_spread_capture_pct REAL,
          open_snapshot_json TEXT NOT NULL DEFAULT '{}',
          close_snapshot_json TEXT,
          updated_at_ms INTEGER NOT NULL
        );
        CREATE UNIQUE INDEX IF NOT EXISTS idx_astro_trade_rounds_card_open
          ON astro_trade_rounds(card_id) WHERE status = 'OPEN';
        CREATE INDEX IF NOT EXISTS idx_astro_trade_rounds_opened
          ON astro_trade_rounds(opened_at_ms DESC);
        CREATE INDEX IF NOT EXISTS idx_astro_trade_rounds_status_updated
          ON astro_trade_rounds(status, updated_at_ms DESC);
        CREATE INDEX IF NOT EXISTS idx_astro_trade_rounds_card_opened
          ON astro_trade_rounds(card_id, opened_at_ms DESC);

        CREATE TABLE IF NOT EXISTS astro_fill_events (
          event_id TEXT PRIMARY KEY,
          round_id TEXT NOT NULL,
          card_id TEXT NOT NULL,
          event_type TEXT NOT NULL CHECK(event_type IN ('OPEN','ADD','REDUCE','CLOSE','REBALANCE','RECOVERED_OPEN','CLOSE_DISAPPEARED')),
          observed_at_ms INTEGER NOT NULL,
          qty_a_before REAL NOT NULL DEFAULT 0,
          qty_b_before REAL NOT NULL DEFAULT 0,
          qty_a_after REAL NOT NULL DEFAULT 0,
          qty_b_after REAL NOT NULL DEFAULT 0,
          delta_a REAL NOT NULL DEFAULT 0,
          delta_b REAL NOT NULL DEFAULT 0,
          avg_open_a REAL,
          avg_open_b REAL,
          notional_after REAL NOT NULL DEFAULT 0,
          unrealized_usdt REAL,
          open_spread_pct REAL,
          close_spread_pct REAL,
          leg_imbalance INTEGER NOT NULL DEFAULT 0,
          card_state TEXT NOT NULL DEFAULT '',
          snapshot_json TEXT NOT NULL DEFAULT '{}'
        );
        CREATE INDEX IF NOT EXISTS idx_astro_fill_events_round_time
          ON astro_fill_events(round_id, observed_at_ms ASC);
        CREATE INDEX IF NOT EXISTS idx_astro_fill_events_time
          ON astro_fill_events(observed_at_ms DESC);

        -- 复用 mobile_db autocommit 连接：用单语句 INSTEAD OF INSERT 视图触发器保证双表原子提交与行级幂等，
        -- 避免跨 await 的 SAVEPOINT 被兄弟仓库并发 commit() 击穿或取消残留事务。
        CREATE VIEW IF NOT EXISTS astro_trade_round_open_tx AS
          SELECT
            NULL AS round_id, NULL AS card_id, NULL AS card_name, NULL AS pair_type,
            NULL AS buy_ex, NULL AS sell_ex, NULL AS symbol_a, NULL AS symbol_b,
            NULL AS open_source, NULL AS opened_at_ms,
            NULL AS open_signal_id, NULL AS open_signal_strategy, NULL AS open_signal_trigger_mode,
            NULL AS open_avg_a, NULL AS open_avg_b, NULL AS peak_notional_usdt,
            NULL AS last_qty_a, NULL AS last_qty_b, NULL AS last_avg_open_a, NULL AS last_avg_open_b,
            NULL AS last_notional_usdt, NULL AS last_unrealized_usdt,
            NULL AS max_unrealized_usdt, NULL AS min_unrealized_usdt,
            NULL AS open_spread_pct, NULL AS open_snapshot_json, NULL AS updated_at_ms,
            NULL AS event_id, NULL AS event_type, NULL AS close_spread_pct,
            NULL AS leg_imbalance, NULL AS card_state;

        CREATE TRIGGER IF NOT EXISTS apply_astro_trade_round_open_tx
        INSTEAD OF INSERT ON astro_trade_round_open_tx BEGIN
          INSERT OR IGNORE INTO astro_trade_rounds (
            round_id, card_id, card_name, pair_type, buy_ex, sell_ex,
            symbol_a, symbol_b, status, open_source, opened_at_ms,
            fill_count, add_count, reduce_count,
            open_signal_id, open_signal_strategy, open_signal_trigger_mode,
            open_avg_a, open_avg_b, peak_notional_usdt,
            last_qty_a, last_qty_b, last_avg_open_a, last_avg_open_b,
            last_notional_usdt, last_unrealized_usdt,
            max_unrealized_usdt, min_unrealized_usdt,
            open_spread_pct, open_snapshot_json, updated_at_ms
          ) VALUES (
            NEW.round_id, NEW.card_id, NEW.card_name, NEW.pair_type, NEW.buy_ex, NEW.sell_ex,
            NEW.symbol_a, NEW.symbol_b, 'OPEN', NEW.open_source, NEW.opened_at_ms,
            1, 0, 0,
            NEW.open_signal_id, NEW.open_signal_strategy, NEW.open_signal_trigger_mode,
            NEW.open_avg_a, NEW.open_avg_b, NEW.peak_notional_usdt,
            NEW.last_qty_a, NEW.last_qty_b, NEW.last_avg_open_a, NEW.last_avg_open_b,
            NEW.last_notional_usdt, NEW.last_unrealized_usdt,
            NEW.max_unrealized_usdt, NEW.min_unrealized_usdt,
            NEW.open_spread_pct, NEW.open_snapshot_json, NEW.updated_at_ms
          );
          INSERT INTO astro_fill_events (
            event_id, round_id, card_id, event_type, observed_at_ms,
            qty_a_before, qty_b_before, qty_a_after, qty_b_after,
            delta_a, delta_b, avg_open_a, avg_open_b,
            notional_after, unrealized_usdt,
            open_spread_pct, close_spread_pct,
            leg_imbalance, card_state, snapshot_json
          )
          SELECT
            NEW.event_id, NEW.round_id, NEW.card_id, NEW.event_type, NEW.opened_at_ms,
            0.0, 0.0, NEW.last_qty_a, NEW.last_qty_b,
            NEW.last_qty_a, NEW.last_qty_b, NEW.last_avg_open_a, NEW.last_avg_open_b,
            NEW.last_notional_usdt, NEW.last_unrealized_usdt,
            NEW.open_spread_pct, NEW.close_spread_pct,
            NEW.leg_imbalance, NEW.card_state, NEW.open_snapshot_json
          WHERE EXISTS (
            SELECT 1 FROM astro_trade_rounds
            WHERE round_id = NEW.round_id AND status = 'OPEN'
          );
        END;

        CREATE VIEW IF NOT EXISTS astro_trade_round_mid_tx AS
          SELECT
            NULL AS round_id, NULL AS card_id, NULL AS card_name,
            NULL AS add_inc, NULL AS reduce_inc,
            NULL AS qty_a_before, NULL AS qty_b_before,
            NULL AS qty_a_after, NULL AS qty_b_after,
            NULL AS delta_a, NULL AS delta_b,
            NULL AS avg_open_a, NULL AS avg_open_b,
            NULL AS notional_after, NULL AS peak_notional_usdt,
            NULL AS last_unrealized_usdt, NULL AS max_unrealized_usdt, NULL AS min_unrealized_usdt,
            NULL AS updated_at_ms,
            NULL AS event_id, NULL AS event_type,
            NULL AS open_spread_pct, NULL AS close_spread_pct,
            NULL AS leg_imbalance, NULL AS card_state, NULL AS snapshot_json;

        CREATE TRIGGER IF NOT EXISTS apply_astro_trade_round_mid_tx
        INSTEAD OF INSERT ON astro_trade_round_mid_tx BEGIN
          INSERT INTO astro_fill_events (
            event_id, round_id, card_id, event_type, observed_at_ms,
            qty_a_before, qty_b_before, qty_a_after, qty_b_after,
            delta_a, delta_b, avg_open_a, avg_open_b,
            notional_after, unrealized_usdt,
            open_spread_pct, close_spread_pct,
            leg_imbalance, card_state, snapshot_json
          )
          SELECT
            NEW.event_id, NEW.round_id, NEW.card_id, NEW.event_type, NEW.updated_at_ms,
            NEW.qty_a_before, NEW.qty_b_before, NEW.qty_a_after, NEW.qty_b_after,
            NEW.delta_a, NEW.delta_b, NEW.avg_open_a, NEW.avg_open_b,
            NEW.notional_after, NEW.last_unrealized_usdt,
            NEW.open_spread_pct, NEW.close_spread_pct,
            NEW.leg_imbalance, NEW.card_state, NEW.snapshot_json
          WHERE EXISTS (
            SELECT 1 FROM astro_trade_rounds
            WHERE round_id = NEW.round_id AND status = 'OPEN'
          );
          UPDATE astro_trade_rounds
          SET card_name = NEW.card_name,
              fill_count = fill_count + 1,
              add_count = add_count + NEW.add_inc,
              reduce_count = reduce_count + NEW.reduce_inc,
              open_avg_a = COALESCE(open_avg_a, NEW.avg_open_a),
              open_avg_b = COALESCE(open_avg_b, NEW.avg_open_b),
              peak_notional_usdt = MAX(peak_notional_usdt, NEW.peak_notional_usdt),
              last_qty_a = NEW.qty_a_after,
              last_qty_b = NEW.qty_b_after,
              last_avg_open_a = COALESCE(NEW.avg_open_a, last_avg_open_a),
              last_avg_open_b = COALESCE(NEW.avg_open_b, last_avg_open_b),
              last_notional_usdt = NEW.notional_after,
              last_unrealized_usdt = COALESCE(NEW.last_unrealized_usdt, last_unrealized_usdt),
              max_unrealized_usdt = CASE
                WHEN NEW.max_unrealized_usdt IS NULL THEN max_unrealized_usdt
                WHEN max_unrealized_usdt IS NULL THEN NEW.max_unrealized_usdt
                ELSE MAX(max_unrealized_usdt, NEW.max_unrealized_usdt)
              END,
              min_unrealized_usdt = CASE
                WHEN NEW.min_unrealized_usdt IS NULL THEN min_unrealized_usdt
                WHEN min_unrealized_usdt IS NULL THEN NEW.min_unrealized_usdt
                ELSE MIN(min_unrealized_usdt, NEW.min_unrealized_usdt)
              END,
              updated_at_ms = NEW.updated_at_ms
          WHERE round_id = NEW.round_id AND status = 'OPEN';
        END;

        CREATE VIEW IF NOT EXISTS astro_trade_round_close_tx AS
          SELECT
            NULL AS round_id, NULL AS card_id, NULL AS status,
            NULL AS closed_at_ms, NULL AS close_reason,
            NULL AS peak_notional_usdt, NULL AS last_unrealized_usdt,
            NULL AS max_unrealized_usdt, NULL AS min_unrealized_usdt,
            NULL AS close_spread_pct, NULL AS close_realized_profit,
            NULL AS est_pnl_usdt, NULL AS est_spread_capture_pct,
            NULL AS close_snapshot_json,
            NULL AS event_id, NULL AS event_type,
            NULL AS qty_a_before, NULL AS qty_b_before,
            NULL AS avg_open_a, NULL AS avg_open_b,
            NULL AS open_spread_pct, NULL AS card_state;

        CREATE TRIGGER IF NOT EXISTS apply_astro_trade_round_close_tx
        INSTEAD OF INSERT ON astro_trade_round_close_tx BEGIN
          INSERT INTO astro_fill_events (
            event_id, round_id, card_id, event_type, observed_at_ms,
            qty_a_before, qty_b_before, qty_a_after, qty_b_after,
            delta_a, delta_b, avg_open_a, avg_open_b,
            notional_after, unrealized_usdt,
            open_spread_pct, close_spread_pct,
            leg_imbalance, card_state, snapshot_json
          )
          SELECT
            NEW.event_id, NEW.round_id, NEW.card_id, NEW.event_type, NEW.closed_at_ms,
            NEW.qty_a_before, NEW.qty_b_before, 0.0, 0.0,
            -NEW.qty_a_before, -NEW.qty_b_before, NEW.avg_open_a, NEW.avg_open_b,
            0.0, NEW.last_unrealized_usdt,
            NEW.open_spread_pct, NEW.close_spread_pct,
            0, NEW.card_state, NEW.close_snapshot_json
          WHERE EXISTS (
            SELECT 1 FROM astro_trade_rounds
            WHERE round_id = NEW.round_id AND status = 'OPEN'
          );
          UPDATE astro_trade_rounds
          SET status = NEW.status,
              closed_at_ms = NEW.closed_at_ms,
              close_reason = NEW.close_reason,
              fill_count = fill_count + 1,
              peak_notional_usdt = MAX(peak_notional_usdt, NEW.peak_notional_usdt),
              last_unrealized_usdt = COALESCE(NEW.last_unrealized_usdt, last_unrealized_usdt),
              max_unrealized_usdt = CASE
                WHEN NEW.max_unrealized_usdt IS NULL THEN max_unrealized_usdt
                WHEN max_unrealized_usdt IS NULL THEN NEW.max_unrealized_usdt
                ELSE MAX(max_unrealized_usdt, NEW.max_unrealized_usdt)
              END,
              min_unrealized_usdt = CASE
                WHEN NEW.min_unrealized_usdt IS NULL THEN min_unrealized_usdt
                WHEN min_unrealized_usdt IS NULL THEN NEW.min_unrealized_usdt
                ELSE MIN(min_unrealized_usdt, NEW.min_unrealized_usdt)
              END,
              close_spread_pct = NEW.close_spread_pct,
              close_realized_profit = NEW.close_realized_profit,
              est_pnl_usdt = NEW.est_pnl_usdt,
              est_spread_capture_pct = NEW.est_spread_capture_pct,
              close_snapshot_json = NEW.close_snapshot_json,
              updated_at_ms = NEW.closed_at_ms
          WHERE round_id = NEW.round_id AND status = 'OPEN';
        END;

        """
        + _astro_card_ops_ddl("astro_card_ops")
        + """
        """
    )
    await _migrate_astro_card_ops_kind_constraints(db)
    await _ensure_opportunity_history_columns(db)
    await _ensure_exchange_announcement_columns(db)
    await _ensure_second_level_sample_columns(db)
    await _ensure_pair_spread_funding_columns(db)
    await _ensure_oil_news_columns(db)
    await _ensure_mobile_inbox_session_hash(db)
    await _ensure_options_monitor_state_columns(db)
    await _ensure_semi_signals_v2_columns(db)
    await _ensure_astro_trade_rounds_snapshot_column(db)
    await _ensure_astro_trade_rounds_reconcile_columns(db)
    await _ensure_semi_feedback_tables(db)
    await _migrate_alert_rule_excluded_labels(db)
    from app.db.retired_squeeze_schema import initialize_squeeze_schema

    await initialize_squeeze_schema(db)
    from app.db.market_identity_repository import initialize_market_identity_schema

    await initialize_market_identity_schema(db)
    await initialize_auth_schema(db)
    await db.commit()


async def initialize_auth_schema(db: aiosqlite.Connection) -> None:
    from app.db.auth import initialize_sessions

    await initialize_sessions(db)


async def initialize_shadow_schema(db: aiosqlite.Connection) -> None:
    await db.executescript("""
        CREATE TABLE IF NOT EXISTS shadow_trades (
            id TEXT PRIMARY KEY,
            opportunity_id TEXT NOT NULL,
            variant TEXT NOT NULL,
            symbol TEXT NOT NULL,
            opened_at TEXT NOT NULL,
            closed_at TEXT,
            fake_flag INTEGER NOT NULL,
            payload TEXT NOT NULL
        );
        CREATE UNIQUE INDEX IF NOT EXISTS idx_shadow_open_variant
            ON shadow_trades(opportunity_id, variant) WHERE closed_at IS NULL;
        CREATE INDEX IF NOT EXISTS idx_shadow_closed ON shadow_trades(closed_at);
        CREATE INDEX IF NOT EXISTS idx_shadow_opened ON shadow_trades(opened_at DESC);
    """)
