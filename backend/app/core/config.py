import logging
import math
import os
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from typing import TYPE_CHECKING, Literal

from dotenv import find_dotenv, load_dotenv

from app.models.settings import AstroAutomationSettings, AstroCardSettings, HistorySettings

logger = logging.getLogger(__name__)

if TYPE_CHECKING:
    from app.services.bn_offhours_funding import BnOffhoursFundingConfig

OPTIONAL_FEATURES = frozenset({"gate_twap"})

# Accepted for old deployments, but no longer exposed or effective.
RETIRED_FEATURES = frozenset({
    "squeeze", "negative_basis", "oil_news", "opportunity_radar", "symbol_spread",
    "fat_finger", "second_level_sampling", "funding_research",
})


def _bounded_alert_number(value, default, upper, *, integer=False):
    try:
        number = int(value) if integer else float(value)
        if isinstance(value, bool) or not math.isfinite(number) or not 1 <= number <= upper:
            return default
        if integer and number != float(value):
            return default
        return number
    except (TypeError, ValueError, OverflowError):
        return default


@dataclass(frozen=True)
class Settings:
    app_name: str = "Arbitrage Radar"
    environment: str = "development"
    disabled_features: frozenset[str] = frozenset()
    cors_origins: str = "http://localhost:3000,http://127.0.0.1:3000"
    database_url: str = "sqlite:///./data/radar.db"
    poll_interval_seconds: float = 5.0
    eqn_news_enabled: bool = True
    eqn_news_poll_seconds: float = 10.0
    hl_bbo_enabled: bool = True
    hl_bbo_max_age_seconds: float = 10.0
    hl_bbo_max_coins: int = 800
    gate_bbo_enabled: bool = False
    gate_batch_quotes_executable: bool = False
    gate_bbo_min_volume_usd: float = 5_000_000
    gate_bbo_max_futures: int = 300
    gate_bbo_max_spot: int = 300
    gate_bbo_quote_max_age_seconds: float = 120
    gate_bbo_child_max_rss_mb: float = 120
    alert_match_concurrency: int = 3
    alert_diagnostic_timeout_seconds: float = 20.0
    alert_orderbook_timeout_seconds: float = 15.0
    memory_probe_enabled: bool = False
    memory_probe_interval_seconds: float = 10.0
    memory_census_enabled: bool = False
    memory_census_interval_seconds: float = 300.0
    memory_census_max_objects: int = 600_000
    memory_census_budget_seconds: float = 3.0
    memory_census_target_seconds: float = 0.5
    memory_tracemalloc_seconds: float = 0.0
    market_identity_catalog_startup_delay_seconds: float = 300.0
    collector_post_publish_mode: Literal["background", "inline"] = "background"
    collector_max_due_adapters_per_cycle: int = 6
    collector_risk_settings_timeout_seconds: float = 2.0
    feishu_webhook_url: str = ""
    fcm_service_account_json_b64: str = field(default="", repr=False)
    mobile_app_dir: str = "/data/mobile-app"
    mobile_inbox_dir: str = "/data/mobile-inbox"
    feishu_secret: str = ""
    feishu_app_id: str = ""
    feishu_app_secret: str = ""
    feishu_alert_chat_id: str = ""
    feishu_phone_user_ids: str = ""
    feishu_phone_user_id_type: str = "open_id"
    feishu_phone_enabled: bool = False
    feishu_live_send_enabled: bool = False
    feishu_webhook_enabled: bool = True
    dashboard_password: str = ""
    account_credentials_master_key: str = ""
    history_enabled: bool = True
    history_sample_seconds: int = 120
    history_retention_days: int = 3
    history_keep_top_n: int = 100
    history_min_open_spread_pct: float = 0.5
    history_min_volume_24h_k: float = 100
    history_vacuum_interval_seconds: int = 86_400
    history_auto_vacuum_max_db_bytes: int = 256 * 1024 * 1024
    service_control_enabled: bool = False
    service_control_restart_delay_seconds: float = 1.0
    service_control_docker_socket_path: str = "/var/run/docker.sock"
    compose_project_name: str = ""
    astro_sdk_base_url: str = ""
    arb_paper_url: str = ""
    arb_paper_api_key: str = ""
    arb_live_url: str = ""
    arb_live_api_key: str = ""
    crossex_exec_url: str = ""
    crossex_exec_api_key: str = ""
    crossex_exec_admin_token: str = ""
    astro_admin_prefix: str = ""
    astro_api_key: str = ""
    astro_verify_tls: bool = True
    astro_ca_bundle: str = ""
    astro_dry_run_only: bool = True
    mobile_card_control_enabled: bool = False
    mobile_max_leverage: int = 10
    web_astro_card_control_enabled: bool = False
    web_astro_allow_enable_live: bool = False
    web_astro_allow_delete_card: bool = False
    web_astro_allow_safe_close: bool = True
    safe_close_max_buffer_pct: float = 3.0
    position_guardian_enabled: bool = True
    position_guardian_push_enabled: bool = False
    position_guardian_poll_seconds: float = 15.0
    structural_ambush_enabled: bool = True
    structural_ambush_hydrate_delay_seconds: float = 45.0
    structural_ambush_poll_seconds: float = 60.0
    structural_ambush_min_volume_crypto_usdt: float = 1_000_000.0
    structural_ambush_min_volume_hip3_usdt: float = 500_000.0
    structural_ambush_hip3_max_book_spread_pct: float = 0.35
    web_astro_max_leverage: int = 0
    web_astro_large_cap_usdt: float = 5000.0
    web_astro_est_mmr_pct: float = 2.5
    astro_card_gate_monitor_enabled: bool = True
    astro_card_gate_poll_seconds: float = 20.0
    gate_crossex_readonly_api_key: str = field(default="", repr=False)
    gate_crossex_readonly_api_secret: str = field(default="", repr=False)
    gate_crossex_account_connection_id: str = ""
    huice_v23_strategy_mode: Literal["off", "shadow", "active"] = "shadow"
    huice_v23_account_equity_usdt: float = 30_000.0
    enable_s6_pre_hour_snipe: bool = False
    astro_alert_auto_create: bool = False
    astro_manual_card_create: bool = False
    astro_default_max_trade_usdt: float = 10.0
    astro_default_leverage: int = 1
    astro_default_min_notional: float = 10.0
    astro_default_max_notional: float = 10.0
    astro_default_open_enabled: bool = False
    astro_default_close_position_buffer_pct: float = 0.1
    astro_request_timeout_seconds: float = 10.0
    astro_draft_ingest_token: str = ""
    astro_draft_hmac_secret: str = ""
    mobile_card_create_enabled: bool = False
    semi_auto_push_enabled: bool = False
    semi_signal_supersede_legacy_spread_push: bool = False
    semi_confluence_mode: Literal["off", "watch_only", "active"] = "watch_only"
    semi_interval_transition_mode: Literal["off", "watch_only", "active"] = "watch_only"
    semi_relaxed_trial_enabled: bool = True
    interval_transition_tracker_enabled: bool = True
    event_intel_export_dir: str = ""
    event_intel_stale_seconds: float = 30.0
    pingdeck_base_url: str = ""
    pingdeck_semi_opp_token: str = field(default="", repr=False)
    semi_triage_web_base_url: str = ""
    semi_signal_excluded_exchanges: str = "aster"
    shadow_enabled: bool = False
    shadow_min_open_pct: float = 0.2
    shadow_child_max_rss_mb: float = 250
    shadow_shutdown_timeout_seconds: float = 6
    shadow_min_liquidity_usd: float = 0
    shadow_max_open: int = 1500
    shadow_retention_days: int = 14
    db_retention_enabled: bool = True
    alert_events_retention_days: int = 30
    semi_snapshots_retention_days: int = 7
    shadow_slippage_bps: str = '{"gt50k":2,"5k-50k":5,"500-5k":15,"lt500":30,"unknown":30}'
    native_route_exchanges: str = "hyperliquid,lighter,bitget"
    crossex_catalog_refresh_seconds: int = 1800
    ah_close_anchor_enabled: bool = False
    ah_close_anchor_notify_enabled: bool = False
    ah_close_anchor_poll_seconds: float = 15.0
    ah_close_anchor_sse_extra_holidays: str = ""
    ah_close_anchor_hkex_extra_holidays: str = ""
    ah_close_anchor_hkex_extra_half_days: str = ""
    bn_offhours_funding_enabled: bool = False
    bn_offhours_funding_notify_enabled: bool = False
    bn_offhours_funding_poll_seconds: float = 30.0
    bn_offhours_funding_symbols: str = "SKHYNIX,SAMSUNG,ZHIPU,MINIMAX,ZHONGJI"
    bn_offhours_funding_muted_symbols: str = ""
    bn_offhours_funding_peer_exchanges: str = "okx,bybit,bitget,hyperliquid"
    bn_offhours_funding_min_gross_edge_8h_bps: float = 20.0
    bn_offhours_funding_min_net_edge_bps: float = 8.0
    bn_offhours_funding_maker_hybrid_fee_rt_bps: float = 8.0
    bn_offhours_funding_taker_fee_rt_bps: float = 18.0
    bn_offhours_funding_max_rt_slippage_bps: float = 15.0
    bn_offhours_funding_min_volume_24h_usdt: float = 1_000_000.0
    bn_offhours_funding_confirm_hits: int = 2
    options_radar_monitor_enabled: bool = False
    options_radar_monitor_notify_enabled: bool = False

    dashboard_totp_secret: str = ""
    dashboard_api_token: str = ""
    dashboard_session_days: int = 30
    dashboard_auth_disabled: bool = False
    trusted_proxy_ips: str = "172.18.0.0/24"

    def __repr__(self) -> str:
        # Configuration can contain credentials; never reveal them via exception/debug repr.
        return "Settings(<redacted>)"

    def __post_init__(self) -> None:
        from app.services.execution_routes import validate_shadow_settings

        validate_shadow_settings(self)
        if not math.isfinite(self.eqn_news_poll_seconds):
            raise ValueError("EQN_NEWS_POLL_SECONDS must be finite")
        object.__setattr__(self, "eqn_news_poll_seconds", max(5.0, self.eqn_news_poll_seconds))
        for name in ("gate_bbo_enabled", "gate_batch_quotes_executable"):
            if type(getattr(self, name)) is not bool:
                raise ValueError(f"{name.upper()} must be boolean")
        for name in ("gate_bbo_max_futures", "gate_bbo_max_spot"):
            value = getattr(self, name)
            if type(value) is not int or not 1 <= value <= 1000:
                raise ValueError(f"{name.upper()} must be an integer between 1 and 1000")
        for name in ("gate_bbo_min_volume_usd", "gate_bbo_quote_max_age_seconds", "gate_bbo_child_max_rss_mb"):
            value = getattr(self, name)
            if (isinstance(value, bool) or not isinstance(value, (float, int))
                    or not math.isfinite(value) or value <= 0):
                raise ValueError(f"{name.upper()} must be finite and positive")
        timeout = self.shadow_shutdown_timeout_seconds
        if (isinstance(timeout, bool) or not isinstance(timeout, (int, float))
                or not math.isfinite(timeout) or not 1 <= timeout <= 8):
            raise ValueError("SHADOW_SHUTDOWN_TIMEOUT_SECONDS must be finite and between 1 and 8")
        if type(self.dashboard_session_days) is not int or not 1 <= self.dashboard_session_days <= 30:
            raise ValueError("DASHBOARD_SESSION_DAYS must be between 1 and 30")
        if not math.isfinite(self.hl_bbo_max_age_seconds) or self.hl_bbo_max_age_seconds <= 0:
            raise ValueError("hl_bbo_max_age_seconds must be finite and positive")
        if type(self.hl_bbo_max_coins) is not int or self.hl_bbo_max_coins <= 0:
            raise ValueError("hl_bbo_max_coins must be a positive integer")
        for name, default, upper, integer in (
            ("alert_match_concurrency", 3, 8, True),
            ("alert_diagnostic_timeout_seconds", 20.0, 120, False),
            ("alert_orderbook_timeout_seconds", 15.0, 120, False),
        ):
            object.__setattr__(self, name, _bounded_alert_number(
                getattr(self, name), default, upper, integer=integer,
            ))
        disabled = frozenset(key.strip().lower() for key in self.disabled_features if key.strip())
        unknown = disabled - OPTIONAL_FEATURES - RETIRED_FEATURES
        if unknown:
            raise ValueError(f"Unknown DISABLED_FEATURES: {', '.join(sorted(unknown))}")
        object.__setattr__(self, "disabled_features", disabled & OPTIONAL_FEATURES)
        delay = self.market_identity_catalog_startup_delay_seconds
        if not math.isfinite(delay) or delay < 0:
            raise ValueError("market_identity_catalog_startup_delay_seconds must be finite and nonnegative")
        if not math.isfinite(self.memory_probe_interval_seconds) or self.memory_probe_interval_seconds <= 0:
            raise ValueError("memory_probe_interval_seconds must be finite and positive")
        if not math.isfinite(self.memory_census_interval_seconds) or self.memory_census_interval_seconds <= 0:
            raise ValueError("memory_census_interval_seconds must be finite and positive")
        if type(self.memory_census_max_objects) is not int or self.memory_census_max_objects <= 0:
            raise ValueError("memory_census_max_objects must be a positive integer")
        budget = self.memory_census_budget_seconds
        if not math.isfinite(budget) or not 0 < budget <= 10:
            raise ValueError("memory_census_budget_seconds must be finite and 0 < x <= 10")
        target = self.memory_census_target_seconds
        if not math.isfinite(target) or not 0 < target <= budget:
            raise ValueError("memory_census_target_seconds must be finite and 0 < x <= budget")
        if not math.isfinite(self.memory_tracemalloc_seconds) or self.memory_tracemalloc_seconds < 0:
            raise ValueError("memory_tracemalloc_seconds must be finite and nonnegative")
        if self.collector_post_publish_mode not in {"background", "inline"}:
            raise ValueError("collector_post_publish_mode must be background or inline")
        confluence_mode = str(self.semi_confluence_mode or "").strip().lower()
        if confluence_mode not in {"off", "watch_only", "active"}:
            raise ValueError("SEMI_CONFLUENCE_MODE must be off, watch_only, or active")
        object.__setattr__(self, "semi_confluence_mode", confluence_mode)
        interval_mode = str(self.semi_interval_transition_mode or "").strip().lower()
        if interval_mode not in {"off", "watch_only", "active"}:
            raise ValueError("SEMI_INTERVAL_TRANSITION_MODE must be off, watch_only, or active")
        object.__setattr__(self, "semi_interval_transition_mode", interval_mode)
        if type(self.interval_transition_tracker_enabled) is not bool:
            raise ValueError("INTERVAL_TRANSITION_TRACKER_ENABLED must be boolean")
        limit = self.collector_max_due_adapters_per_cycle
        if type(limit) is not int or limit < 1:
            raise ValueError("collector_max_due_adapters_per_cycle must be a positive integer")
        timeout = self.collector_risk_settings_timeout_seconds
        if not math.isfinite(timeout) or timeout <= 0:
            raise ValueError("collector_risk_settings_timeout_seconds must be finite and positive")
        if not math.isfinite(self.ah_close_anchor_poll_seconds) or self.ah_close_anchor_poll_seconds < 5.0:
            raise ValueError("ah_close_anchor_poll_seconds must be finite and >= 5.0")
        if type(self.db_retention_enabled) is not bool:
            raise ValueError("TAOLI_DB_RETENTION_ENABLED must be boolean")
        for ret_field, env_label in (
            ("alert_events_retention_days", "ALERT_EVENTS_RETENTION_DAYS"),
            ("semi_snapshots_retention_days", "SEMI_SNAPSHOTS_RETENTION_DAYS"),
        ):
            ret_val = getattr(self, ret_field)
            if type(ret_val) is not int or not 1 <= ret_val <= 365:
                raise ValueError(f"{env_label} must be an integer between 1 and 365")

        poll = self.bn_offhours_funding_poll_seconds
        if isinstance(poll, bool) or not isinstance(poll, (int, float)) or not math.isfinite(poll) or poll < 5:
            raise ValueError("bn_offhours_funding_poll_seconds must be finite and >= 5.0")
        for name in (
            "bn_offhours_funding_min_gross_edge_8h_bps",
            "bn_offhours_funding_min_net_edge_bps",
            "bn_offhours_funding_maker_hybrid_fee_rt_bps",
            "bn_offhours_funding_taker_fee_rt_bps",
            "bn_offhours_funding_max_rt_slippage_bps",
            "bn_offhours_funding_min_volume_24h_usdt",
        ):
            value = getattr(self, name)
            if (isinstance(value, bool) or not isinstance(value, (float, int))
                    or not math.isfinite(value) or value < 0):
                raise ValueError(f"{name} must be finite and nonnegative")
        hits = self.bn_offhours_funding_confirm_hits
        if type(hits) is not int or not 1 <= hits <= 10:
            raise ValueError("bn_offhours_funding_confirm_hits must be an integer between 1 and 10")
        if type(self.web_astro_max_leverage) is not int or not 0 <= self.web_astro_max_leverage <= 100:
            raise ValueError("WEB_ASTRO_MAX_LEVERAGE must be an integer between 0 and 100")
        if (
            isinstance(self.web_astro_large_cap_usdt, bool)
            or not isinstance(self.web_astro_large_cap_usdt, (int, float))
            or not math.isfinite(self.web_astro_large_cap_usdt)
            or self.web_astro_large_cap_usdt <= 0
        ):
            raise ValueError("WEB_ASTRO_LARGE_CAP_USDT must be finite and positive")
        if (
            isinstance(self.web_astro_est_mmr_pct, bool)
            or not isinstance(self.web_astro_est_mmr_pct, (int, float))
            or not math.isfinite(self.web_astro_est_mmr_pct)
            or not 0 < self.web_astro_est_mmr_pct < 50
        ):
            raise ValueError("WEB_ASTRO_EST_MMR_PCT must be finite and 0 < x < 50")
        if (
            isinstance(self.safe_close_max_buffer_pct, bool)
            or not isinstance(self.safe_close_max_buffer_pct, (int, float))
            or not math.isfinite(self.safe_close_max_buffer_pct)
            or not 0.05 <= self.safe_close_max_buffer_pct <= 5.0
        ):
            raise ValueError("SAFE_CLOSE_MAX_BUFFER_PCT must be finite and between 0.05 and 5.0")
        if (
            isinstance(self.position_guardian_poll_seconds, bool)
            or not isinstance(self.position_guardian_poll_seconds, (int, float))
            or not math.isfinite(self.position_guardian_poll_seconds)
            or self.position_guardian_poll_seconds < 5.0
        ):
            raise ValueError("POSITION_GUARDIAN_POLL_SECONDS must be finite and >= 5.0")
        if type(self.astro_card_gate_monitor_enabled) is not bool:
            raise ValueError("ASTRO_CARD_GATE_MONITOR_ENABLED must be boolean")
        gate_poll = self.astro_card_gate_poll_seconds
        if (
            isinstance(gate_poll, bool)
            or not isinstance(gate_poll, (int, float))
            or not math.isfinite(gate_poll)
            or not 10.0 <= gate_poll <= 120.0
        ):
            raise ValueError("ASTRO_CARD_GATE_POLL_SECONDS must be finite and between 10 and 120")
        if self.huice_v23_strategy_mode not in ("off", "shadow", "active"):
            raise ValueError("HUICE_V23_STRATEGY_MODE must be one of 'off', 'shadow', 'active'")
        if (
            isinstance(self.huice_v23_account_equity_usdt, bool)
            or not isinstance(self.huice_v23_account_equity_usdt, (int, float))
            or not math.isfinite(self.huice_v23_account_equity_usdt)
            or self.huice_v23_account_equity_usdt <= 0
        ):
            raise ValueError("HUICE_V23_ACCOUNT_EQUITY_USDT must be a positive finite number")

    @property
    def effective_web_astro_max_leverage(self) -> int:
        return self.web_astro_max_leverage if self.web_astro_max_leverage > 0 else self.mobile_max_leverage

    @property
    def bn_offhours_funding_config(self) -> "BnOffhoursFundingConfig":
        from app.services.bn_offhours_funding import BnOffhoursFundingConfig

        def bases(csv: str) -> tuple[str, ...]:
            normalized = (
                item.strip().upper().replace("/", "").removesuffix("USDT").strip()
                for item in csv.split(",")
            )
            return tuple(dict.fromkeys(base for base in normalized if base))

        return BnOffhoursFundingConfig(
            symbols=bases(self.bn_offhours_funding_symbols),
            muted_symbols=bases(self.bn_offhours_funding_muted_symbols),
            peer_exchanges=tuple(
                dict.fromkeys(
                    item.strip().lower()
                    for item in self.bn_offhours_funding_peer_exchanges.split(",")
                    if item.strip()
                )
            ),
            poll_interval_seconds=self.bn_offhours_funding_poll_seconds,
            min_gross_edge_8h_bps=self.bn_offhours_funding_min_gross_edge_8h_bps,
            min_net_edge_bps=self.bn_offhours_funding_min_net_edge_bps,
            maker_hybrid_fee_rt_bps=self.bn_offhours_funding_maker_hybrid_fee_rt_bps,
            taker_fee_rt_bps=self.bn_offhours_funding_taker_fee_rt_bps,
            max_rt_slippage_bps=self.bn_offhours_funding_max_rt_slippage_bps,
            min_volume_24h_usdt=self.bn_offhours_funding_min_volume_24h_usdt,
            confirm_hits=self.bn_offhours_funding_confirm_hits,
        )

    @property
    def semi_signal_excluded_exchange_set(self) -> frozenset[str]:
        return frozenset(
            item.strip().lower()
            for item in self.semi_signal_excluded_exchanges.split(",")
            if item.strip()
        )

    @property
    def cors_origin_list(self) -> list[str]:
        return [item.strip() for item in self.cors_origins.split(",") if item.strip()]

    @property
    def sqlite_path(self) -> str:
        return self.database_url.removeprefix("sqlite:///")

    @property
    def history_settings(self) -> HistorySettings:
        return HistorySettings(
            enabled=self.history_enabled,
            sample_seconds=self.history_sample_seconds,
            retention_days=self.history_retention_days,
            keep_top_n=self.history_keep_top_n,
            min_open_spread_pct=self.history_min_open_spread_pct,
            min_volume_24h_k=self.history_min_volume_24h_k,
            vacuum_interval_seconds=self.history_vacuum_interval_seconds,
        )

    @property
    def astro_card_settings(self) -> AstroCardSettings:
        return AstroCardSettings(
            max_trade_usdt=self.astro_default_max_trade_usdt,
            leverage=self.astro_default_leverage,
            min_notional=self.astro_default_min_notional,
            max_notional=self.astro_default_max_notional,
            open_enabled=self.astro_default_open_enabled,
            close_position_buffer_pct=self.astro_default_close_position_buffer_pct,
        )

    @property
    def astro_automation_settings(self) -> AstroAutomationSettings:
        return AstroAutomationSettings(alert_auto_create=self.astro_alert_auto_create)

def _is_running_in_container() -> bool:
    return Path("/.dockerenv").exists()


def _resolve_sqlite_database_url(database_url: str, dotenv_path: str | None) -> str:
    if not database_url.startswith("sqlite:///"):
        return database_url

    sqlite_path = database_url.removeprefix("sqlite:///")
    if not sqlite_path.startswith("/data/"):
        return database_url

    if _is_running_in_container():
        return database_url

    base_dir = (
        Path(dotenv_path).resolve().parent
        if dotenv_path
        else Path(__file__).resolve().parents[3]
    )
    candidates = [
        base_dir / "backend" / sqlite_path.lstrip("/"),
        base_dir / sqlite_path.lstrip("/"),
    ]
    existing_candidates = [candidate for candidate in candidates if candidate.exists()]
    if not existing_candidates:
        return database_url

    best_candidate = max(
        existing_candidates,
        key=lambda candidate: (candidate.stat().st_size, candidate.stat().st_mtime),
    )
    return f"sqlite:///{best_candidate.as_posix()}"


def _non_negative_int_env(name: str, default: int) -> int:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    try:
        value = int(raw.strip())
    except ValueError:
        logger.warning("Invalid %s=%r; falling back to default %d", name, raw, default)
        return default
    if value < 0:
        logger.warning("Negative %s=%d is not allowed; falling back to default %d", name, value, default)
        return default
    return value


@lru_cache
def get_settings() -> Settings:
    dotenv_path = find_dotenv(usecwd=True)
    if dotenv_path:
        load_dotenv(dotenv_path, override=False)

    def bool_env(name: str, default: bool) -> bool:
        value = os.getenv(name)
        if value is None or not value.strip():
            return default
        return value.strip().lower() in {"1", "true", "yes", "on"}

    environment = os.getenv("ENVIRONMENT", "development")
    def gate_bool_env(name: str) -> bool:
        value = os.getenv(name, "0").strip().lower()
        if value not in {"0", "1", "true", "false", "yes", "no", "on", "off"}:
            raise ValueError(f"{name} must be a boolean (0/1)")
        return value in {"1", "true", "yes", "on"}
    database_url = _resolve_sqlite_database_url(
        os.getenv("DATABASE_URL", "sqlite:///./data/radar.db"),
        dotenv_path or None,
    )
    feishu_live_send_enabled = bool_env("FEISHU_LIVE_SEND_ENABLED", False)

    return Settings(
        dashboard_totp_secret=os.getenv("DASHBOARD_TOTP_SECRET", "").strip(),
        dashboard_api_token=os.getenv("DASHBOARD_API_TOKEN", ""),
        dashboard_session_days=int(os.getenv("DASHBOARD_SESSION_DAYS", "30")),
        dashboard_auth_disabled=bool_env("DASHBOARD_AUTH_DISABLED", False),
        trusted_proxy_ips=os.getenv("TRUSTED_PROXY_IPS", "172.18.0.0/24"),
        disabled_features=frozenset(os.getenv("DISABLED_FEATURES", "").split(",")),
        app_name=os.getenv("APP_NAME", "Arbitrage Radar"),
        environment=environment,
        cors_origins=os.getenv("CORS_ORIGINS", "http://localhost:3000,http://127.0.0.1:3000"),
        database_url=database_url,
        poll_interval_seconds=float(os.getenv("POLL_INTERVAL_SECONDS", "5")),
        eqn_news_enabled=bool_env("EQN_NEWS_ENABLED", True),
        eqn_news_poll_seconds=float(os.getenv("EQN_NEWS_POLL_SECONDS", "10")),
        hl_bbo_enabled=bool_env("HL_BBO_ENABLED", True),
        hl_bbo_max_age_seconds=float(os.getenv("HL_BBO_MAX_AGE_SECONDS", "10")),
        hl_bbo_max_coins=int(os.getenv("HL_BBO_MAX_COINS", "800")),
        gate_bbo_enabled=gate_bool_env("GATE_BBO_ENABLED"),
        gate_batch_quotes_executable=gate_bool_env("GATE_BATCH_QUOTES_EXECUTABLE"),
        gate_bbo_min_volume_usd=float(os.getenv("GATE_BBO_MIN_VOLUME_USD", "5000000")),
        gate_bbo_max_futures=int(os.getenv("GATE_BBO_MAX_FUTURES", "300")),
        gate_bbo_max_spot=int(os.getenv("GATE_BBO_MAX_SPOT", "300")),
        gate_bbo_quote_max_age_seconds=float(os.getenv("GATE_BBO_QUOTE_MAX_AGE_SECONDS", "120")),
        gate_bbo_child_max_rss_mb=float(os.getenv("GATE_BBO_CHILD_MAX_RSS_MB", "120")),
        alert_match_concurrency=_bounded_alert_number(
            os.getenv("ALERT_MATCH_CONCURRENCY", "3"), 3, 8, integer=True,
        ),
        alert_diagnostic_timeout_seconds=_bounded_alert_number(
            os.getenv("ALERT_DIAGNOSTIC_TIMEOUT_SECONDS", "20"), 20.0, 120,
        ),
        alert_orderbook_timeout_seconds=_bounded_alert_number(
            os.getenv("ALERT_ORDERBOOK_TIMEOUT_SECONDS", "15"), 15.0, 120,
        ),
        memory_probe_enabled=bool_env("MEMORY_PROBE_ENABLED", False),
        memory_probe_interval_seconds=float(os.getenv("MEMORY_PROBE_INTERVAL_SECONDS", "10")),
        memory_census_enabled=bool_env("MEMORY_CENSUS_ENABLED", False),
        memory_census_interval_seconds=float(os.getenv("MEMORY_CENSUS_INTERVAL_SECONDS", "300")),
        memory_census_max_objects=int(os.getenv("MEMORY_CENSUS_MAX_OBJECTS", "600000")),
        memory_census_budget_seconds=float(os.getenv("MEMORY_CENSUS_BUDGET_SECONDS", "3.0")),
        memory_census_target_seconds=float(os.getenv("MEMORY_CENSUS_TARGET_SECONDS", "0.5")),
        memory_tracemalloc_seconds=float(os.getenv("MEMORY_TRACEMALLOC_SECONDS", "0")),
        market_identity_catalog_startup_delay_seconds=float(
            os.getenv("MARKET_IDENTITY_CATALOG_STARTUP_DELAY_SECONDS", "300")
        ),
        collector_post_publish_mode=os.getenv("COLLECTOR_POST_PUBLISH_MODE", "background"),
        collector_max_due_adapters_per_cycle=int(os.getenv("COLLECTOR_MAX_DUE_ADAPTERS_PER_CYCLE", "6")),
        collector_risk_settings_timeout_seconds=float(os.getenv("COLLECTOR_RISK_SETTINGS_TIMEOUT_SECONDS", "2")),
        feishu_webhook_url=os.getenv("FEISHU_WEBHOOK_URL", ""),
        fcm_service_account_json_b64=os.getenv("FCM_SERVICE_ACCOUNT_JSON_B64", "").strip(),
        mobile_app_dir=os.getenv("MOBILE_APP_DIR", Settings.mobile_app_dir),
        mobile_inbox_dir=os.getenv("MOBILE_INBOX_DIR", Settings.mobile_inbox_dir),
        feishu_secret=os.getenv("FEISHU_SECRET", ""),
        feishu_app_id=os.getenv("FEISHU_APP_ID", "").strip(),
        feishu_app_secret=os.getenv("FEISHU_APP_SECRET", "").strip(),
        feishu_alert_chat_id=os.getenv("FEISHU_ALERT_CHAT_ID", "").strip(),
        feishu_phone_user_ids=os.getenv("FEISHU_PHONE_USER_IDS", "").strip(),
        feishu_phone_user_id_type=os.getenv("FEISHU_PHONE_USER_ID_TYPE", "open_id").strip() or "open_id",
        feishu_phone_enabled=bool_env("FEISHU_PHONE_ENABLED", False),
        feishu_live_send_enabled=feishu_live_send_enabled,
        feishu_webhook_enabled=bool_env("FEISHU_WEBHOOK_ENABLED", True),
        dashboard_password=os.getenv("DASHBOARD_PASSWORD", ""),
        account_credentials_master_key=os.getenv("ACCOUNT_CREDENTIALS_MASTER_KEY", "").strip(),
        history_enabled=bool_env("HISTORY_ENABLED", True),
        history_sample_seconds=int(os.getenv("HISTORY_SAMPLE_SECONDS", "120")),
        history_retention_days=int(os.getenv("HISTORY_RETENTION_DAYS", "3")),
        history_keep_top_n=int(os.getenv("HISTORY_KEEP_TOP_N", "100")),
        history_min_open_spread_pct=float(os.getenv("HISTORY_MIN_OPEN_SPREAD_PCT", "0.5")),
        history_min_volume_24h_k=float(os.getenv("HISTORY_MIN_VOLUME_24H_K", "100")),
        history_vacuum_interval_seconds=int(os.getenv("HISTORY_VACUUM_INTERVAL_SECONDS", "86400")),
        history_auto_vacuum_max_db_bytes=_non_negative_int_env(
            "HISTORY_AUTO_VACUUM_MAX_DB_BYTES",
            256 * 1024 * 1024,
        ),
        service_control_enabled=bool_env(
            "SERVICE_CONTROL_ENABLED",
            environment.strip().lower() in {"development", "local", "test"},
        ),
        service_control_restart_delay_seconds=float(
            os.getenv("SERVICE_CONTROL_RESTART_DELAY_SECONDS", "1")
        ),
        service_control_docker_socket_path=os.getenv(
            "SERVICE_CONTROL_DOCKER_SOCKET_PATH",
            "/var/run/docker.sock",
        ),
        compose_project_name=os.getenv("COMPOSE_PROJECT_NAME", "").strip(),
        astro_sdk_base_url=os.getenv("ASTRO_SDK_BASE_URL", "").strip(),
        arb_paper_url=os.getenv("ARB_PAPER_URL", "").strip(),
        arb_paper_api_key=os.getenv("ARB_PAPER_API_KEY", "").strip(),
        arb_live_url=os.getenv("ARB_LIVE_URL", "").strip(),
        arb_live_api_key=os.getenv("ARB_LIVE_API_KEY", "").strip(),
        crossex_exec_url=os.getenv("CROSSEX_EXEC_URL", "").strip(),
        crossex_exec_api_key=os.getenv("CROSSEX_EXEC_API_KEY", "").strip(),
        crossex_exec_admin_token=os.getenv("CROSSEX_EXEC_ADMIN_TOKEN", "").strip(),
        astro_admin_prefix=os.getenv("ASTRO_ADMIN_PREFIX", "").strip(),
        astro_api_key=os.getenv("ASTRO_API_KEY", "").strip(),
        astro_verify_tls=bool_env("ASTRO_VERIFY_TLS", True),
        astro_ca_bundle=os.getenv("ASTRO_CA_BUNDLE", "").strip(),
        astro_dry_run_only=bool_env("ASTRO_DRY_RUN_ONLY", True),
        mobile_card_control_enabled=bool_env("MOBILE_CARD_CONTROL_ENABLED", False),
        mobile_max_leverage=int(os.getenv("MOBILE_MAX_LEVERAGE", "10")),
        web_astro_card_control_enabled=bool_env("WEB_ASTRO_CARD_CONTROL_ENABLED", False),
        web_astro_allow_enable_live=bool_env("WEB_ASTRO_ALLOW_ENABLE_LIVE", False),
        web_astro_allow_delete_card=bool_env("WEB_ASTRO_ALLOW_DELETE_CARD", False),
        web_astro_allow_safe_close=bool_env("WEB_ASTRO_ALLOW_SAFE_CLOSE", True),
        safe_close_max_buffer_pct=float(os.getenv("SAFE_CLOSE_MAX_BUFFER_PCT", "3.0")),
        position_guardian_enabled=bool_env("POSITION_GUARDIAN_ENABLED", True),
        position_guardian_push_enabled=bool_env("POSITION_GUARDIAN_PUSH_ENABLED", False),
        position_guardian_poll_seconds=float(os.getenv("POSITION_GUARDIAN_POLL_SECONDS", "15")),
        structural_ambush_enabled=bool_env("STRUCTURAL_AMBUSH_ENABLED", True),
        structural_ambush_hydrate_delay_seconds=float(os.getenv("STRUCTURAL_AMBUSH_HYDRATE_DELAY_SECONDS", "45")),
        structural_ambush_poll_seconds=float(os.getenv("STRUCTURAL_AMBUSH_POLL_SECONDS", "60")),
        structural_ambush_min_volume_crypto_usdt=float(os.getenv("STRUCTURAL_AMBUSH_MIN_VOLUME_CRYPTO_USDT", "1000000")),
        structural_ambush_min_volume_hip3_usdt=float(os.getenv("STRUCTURAL_AMBUSH_MIN_VOLUME_HIP3_USDT", "500000")),
        structural_ambush_hip3_max_book_spread_pct=float(os.getenv("STRUCTURAL_AMBUSH_HIP3_MAX_BOOK_SPREAD_PCT", "0.35")),
        web_astro_max_leverage=int(os.getenv("WEB_ASTRO_MAX_LEVERAGE", "0")),
        web_astro_large_cap_usdt=float(os.getenv("WEB_ASTRO_LARGE_CAP_USDT", "5000")),
        web_astro_est_mmr_pct=float(os.getenv("WEB_ASTRO_EST_MMR_PCT", "2.5")),
        astro_card_gate_monitor_enabled=bool_env("ASTRO_CARD_GATE_MONITOR_ENABLED", True),
        astro_card_gate_poll_seconds=float(os.getenv("ASTRO_CARD_GATE_POLL_SECONDS", "20")),
        gate_crossex_readonly_api_key=os.getenv("GATE_CROSSEX_READONLY_API_KEY", "").strip(),
        gate_crossex_readonly_api_secret=os.getenv("GATE_CROSSEX_READONLY_API_SECRET", "").strip(),
        gate_crossex_account_connection_id=os.getenv("GATE_CROSSEX_ACCOUNT_CONNECTION_ID", "").strip(),
        huice_v23_strategy_mode=(os.getenv("HUICE_V23_STRATEGY_MODE") or "shadow").strip().lower(),  # type: ignore[arg-type]
        huice_v23_account_equity_usdt=float(os.getenv("HUICE_V23_ACCOUNT_EQUITY_USDT", "30000")),
        enable_s6_pre_hour_snipe=bool_env("ENABLE_S6_PRE_HOUR_SNIPE", False),
        astro_alert_auto_create=bool_env("ASTRO_ALERT_AUTO_CREATE", False),
        astro_manual_card_create=bool_env("ASTRO_MANUAL_CARD_CREATE", False),
        astro_default_max_trade_usdt=float(os.getenv("ASTRO_DEFAULT_MAX_TRADE_USDT", "10")),
        astro_default_leverage=int(os.getenv("ASTRO_DEFAULT_LEVERAGE", "1")),
        astro_default_min_notional=float(os.getenv("ASTRO_DEFAULT_MIN_NOTIONAL", "10")),
        astro_default_max_notional=float(os.getenv("ASTRO_DEFAULT_MAX_NOTIONAL", "10")),
        astro_default_open_enabled=bool_env("ASTRO_DEFAULT_OPEN_ENABLED", False),
        astro_default_close_position_buffer_pct=float(
            os.getenv("ASTRO_DEFAULT_CLOSE_POSITION_BUFFER_PCT", "0.1")
        ),
        astro_request_timeout_seconds=float(os.getenv("ASTRO_REQUEST_TIMEOUT_SECONDS", "10")),
        astro_draft_ingest_token=os.getenv("ASTRO_DRAFT_INGEST_TOKEN", "").strip(),
        astro_draft_hmac_secret=os.getenv("ASTRO_DRAFT_HMAC_SECRET", "").strip(),
        mobile_card_create_enabled=bool_env("MOBILE_CARD_CREATE_ENABLED", False),
        semi_auto_push_enabled=bool_env("SEMI_AUTO_PUSH_ENABLED", False),
        semi_signal_supersede_legacy_spread_push=bool_env(
            "SEMI_SIGNAL_SUPERSEDE_LEGACY_SPREAD_PUSH", False
        ),
        semi_confluence_mode=(os.getenv("SEMI_CONFLUENCE_MODE") or "watch_only").strip().lower(),
        semi_interval_transition_mode=(os.getenv("SEMI_INTERVAL_TRANSITION_MODE") or "watch_only").strip().lower(),
        semi_relaxed_trial_enabled=bool_env("SEMI_RELAXED_TRIAL_ENABLED", True),
        interval_transition_tracker_enabled=bool_env("INTERVAL_TRANSITION_TRACKER_ENABLED", True),
        event_intel_export_dir=os.getenv("EVENT_INTEL_EXPORT_DIR", "").strip(),
        event_intel_stale_seconds=float(os.getenv("EVENT_INTEL_STALE_SECONDS", "30")),
        pingdeck_base_url=os.getenv("PINGDECK_BASE_URL", "").strip(),
        pingdeck_semi_opp_token=os.getenv("PINGDECK_SEMI_OPP_TOKEN", "").strip(),
        semi_triage_web_base_url=os.getenv("SEMI_TRIAGE_WEB_BASE_URL", "").strip(),
        semi_signal_excluded_exchanges=os.getenv("SEMI_SIGNAL_EXCLUDED_EXCHANGES", "aster").strip(),
        shadow_enabled=bool_env("SHADOW_ENABLED", False),
        shadow_min_open_pct=float(os.getenv("SHADOW_MIN_OPEN_PCT", "0.2")),
        shadow_max_open=int(os.getenv("SHADOW_MAX_OPEN", "1500")),
        shadow_retention_days=int(
            os.getenv("SHADOW_TRADES_RETENTION_DAYS")
            or os.getenv("SHADOW_RETENTION_DAYS")
            or "14"
        ),
        db_retention_enabled=bool_env("TAOLI_DB_RETENTION_ENABLED", True),
        alert_events_retention_days=int(os.getenv("ALERT_EVENTS_RETENTION_DAYS", "30")),
        semi_snapshots_retention_days=int(os.getenv("SEMI_SNAPSHOTS_RETENTION_DAYS", "7")),
        shadow_child_max_rss_mb=float(os.getenv("SHADOW_CHILD_MAX_RSS_MB", "250")),
        shadow_shutdown_timeout_seconds=float(os.getenv("SHADOW_SHUTDOWN_TIMEOUT_SECONDS", "6")),
        shadow_min_liquidity_usd=float(os.getenv("SHADOW_MIN_LIQUIDITY_USD", "0")),
        shadow_slippage_bps=os.getenv("SHADOW_SLIPPAGE_BPS", Settings.shadow_slippage_bps),
        native_route_exchanges=os.getenv("NATIVE_ROUTE_EXCHANGES", "hyperliquid,lighter,bitget"),
        crossex_catalog_refresh_seconds=int(os.getenv("CROSSEX_CATALOG_REFRESH_SECONDS", "1800")),
        ah_close_anchor_enabled=bool_env("AH_CLOSE_ANCHOR_ENABLED", False),
        ah_close_anchor_notify_enabled=bool_env("AH_CLOSE_ANCHOR_NOTIFY_ENABLED", False),
        ah_close_anchor_poll_seconds=float(os.getenv("AH_CLOSE_ANCHOR_POLL_SECONDS", "15")),
        ah_close_anchor_sse_extra_holidays=os.getenv("AH_CLOSE_ANCHOR_SSE_EXTRA_HOLIDAYS", "").strip(),
        ah_close_anchor_hkex_extra_holidays=os.getenv("AH_CLOSE_ANCHOR_HKEX_EXTRA_HOLIDAYS", "").strip(),
        ah_close_anchor_hkex_extra_half_days=os.getenv("AH_CLOSE_ANCHOR_HKEX_EXTRA_HALF_DAYS", "").strip(),
        bn_offhours_funding_enabled=bool_env("BN_OFFHOURS_FUNDING_ENABLED", False),
        bn_offhours_funding_notify_enabled=bool_env("BN_OFFHOURS_FUNDING_NOTIFY_ENABLED", False),
        bn_offhours_funding_poll_seconds=float(
            os.getenv("BN_OFFHOURS_FUNDING_POLL_SECONDS", str(Settings.bn_offhours_funding_poll_seconds))
        ),
        bn_offhours_funding_symbols=os.getenv(
            "BN_OFFHOURS_FUNDING_SYMBOLS", Settings.bn_offhours_funding_symbols,
        ),
        bn_offhours_funding_muted_symbols=os.getenv(
            "BN_OFFHOURS_FUNDING_MUTED_SYMBOLS", Settings.bn_offhours_funding_muted_symbols,
        ),
        bn_offhours_funding_peer_exchanges=os.getenv(
            "BN_OFFHOURS_FUNDING_PEER_EXCHANGES", Settings.bn_offhours_funding_peer_exchanges,
        ),
        bn_offhours_funding_min_gross_edge_8h_bps=float(
            os.getenv(
                "BN_OFFHOURS_FUNDING_MIN_GROSS_EDGE_8H_BPS",
                str(Settings.bn_offhours_funding_min_gross_edge_8h_bps),
            )
        ),
        bn_offhours_funding_min_net_edge_bps=float(
            os.getenv(
                "BN_OFFHOURS_FUNDING_MIN_NET_EDGE_BPS",
                str(Settings.bn_offhours_funding_min_net_edge_bps),
            )
        ),
        bn_offhours_funding_maker_hybrid_fee_rt_bps=float(
            os.getenv(
                "BN_OFFHOURS_FUNDING_MAKER_HYBRID_FEE_RT_BPS",
                str(Settings.bn_offhours_funding_maker_hybrid_fee_rt_bps),
            )
        ),
        bn_offhours_funding_taker_fee_rt_bps=float(
            os.getenv(
                "BN_OFFHOURS_FUNDING_TAKER_FEE_RT_BPS",
                str(Settings.bn_offhours_funding_taker_fee_rt_bps),
            )
        ),
        bn_offhours_funding_max_rt_slippage_bps=float(
            os.getenv(
                "BN_OFFHOURS_FUNDING_MAX_RT_SLIPPAGE_BPS",
                str(Settings.bn_offhours_funding_max_rt_slippage_bps),
            )
        ),
        bn_offhours_funding_min_volume_24h_usdt=float(
            os.getenv(
                "BN_OFFHOURS_FUNDING_MIN_VOLUME_24H_USDT",
                str(Settings.bn_offhours_funding_min_volume_24h_usdt),
            )
        ),
        bn_offhours_funding_confirm_hits=int(
            os.getenv(
                "BN_OFFHOURS_FUNDING_CONFIRM_HITS",
                str(Settings.bn_offhours_funding_confirm_hits),
            )
        ),
        options_radar_monitor_enabled=bool_env("OPTIONS_RADAR_MONITOR_ENABLED", False),
        options_radar_monitor_notify_enabled=bool_env(
            "OPTIONS_RADAR_MONITOR_NOTIFY_ENABLED", False
        ),
    )
