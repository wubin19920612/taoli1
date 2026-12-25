import { vi } from "vitest";

export function setupSettingsPageFetchMock() {
  window.localStorage.clear();
  window.history.replaceState({}, "", "/?page=settings");
  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (url.includes("/settings/announcements")) {
        return Response.json({
          enabled: true, listing_delisting_alerts_enabled: true, launchpool_alerts_enabled: true,
          other_alerts_enabled: false, bootstrap_alerts_enabled: false, event_reminders_enabled: true,
          poll_interval_seconds: 30, alert_max_age_minutes: 30, record_exchanges: ["binance"],
          alert_exchanges: [], other_alerts_filter: "arbitrage_relevant", event_reminder_minutes_before: 30
        });
      }
      if (url.includes("/settings/risk") && init?.method === "PUT") {
        return Response.json(JSON.parse(String(init.body)));
      }
      if (url.includes("/settings/risk")) {
        return Response.json({
          min_volume_24h_usdt: 1000000,
          stale_after_seconds: 30,
          huge_spread_pct: 10,
          wide_spread_pct: 3,
          mark_index_deviation_pct: 1,
          funding_against_pct: 0.01,
          ticker_collision_symbols: ["AIUSDT"],
          excluded_symbols: [],
          ignored_exchanges: [],
          symbol_aliases: [
            {
              exchange: "gate",
              symbol: "EDGEXUSDT",
              canonical_symbol: "EDGEUSDT",
              market_type: null,
              dex: null
            },
            {
              exchange: "hyperliquid",
              symbol: "ANTHUSDT",
              canonical_symbol: "ANTHROPICUSDT",
              market_type: "future",
              dex: "io"
            }
          ]
        });
      }
      if (url.includes("/settings/alert-message-template") && init?.method === "PUT") {
        return Response.json(JSON.parse(String(init.body)));
      }
      if (url.includes("/settings/alert-message-template")) {
        return Response.json({
          include_trigger_summary: true,
          include_rule_details: true,
          include_pair: true,
          include_spread: true,
          include_funding: true,
          include_volume: true,
          include_risk: true,
          include_observations: true,
          include_dashboard_link: true,
          suppress_when_card_conditions_fail: true,
          observation_limit: 5
        });
      }
      if (url.includes("/settings/astro-automation") && init?.method === "PUT") {
        return Response.json(JSON.parse(String(init.body)));
      }
      if (url.includes("/settings/astro-automation")) {
        return Response.json({
          alert_auto_create: false,
          allow_same_name_variants: false
        });
      }
      if (url.includes("/settings/astro-card") && init?.method === "PUT") {
        return Response.json(JSON.parse(String(init.body)));
      }
      if (url.includes("/settings/astro-card")) {
        return Response.json({
          max_trade_usdt: 25,
          leverage: 2,
          min_notional: 10,
          max_notional: 25,
          open_enabled: false,
          card_variant: "both",
          close_position_buffer_pct: 0.1,
          unfavorable_funding_weight: 1,
          close_position_floor_pct: 0
        });
      }
      if (url.includes("/astro/status")) {
        return Response.json({
          configured: true,
          dry_run_only: true,
          base_url: "http://astro.local",
          admin_prefix: "",
          api_key_configured: true,
          list_path: "/pairs",
          pair_path: "/pairs",
          message_path: "/message",
          message: null
        });
      }
      if (url.includes("/phone-alerts/rules")) {
        return Response.json([]);
      }
      if (url.includes("/alerts/rules") && init?.method === "POST") {
        return Response.json(JSON.parse(String(init.body)));
      }
      if (url.includes("/alerts/rules/rule-existing") && init?.method === "PUT") {
        return Response.json({
          ...JSON.parse(String(init.body)),
          id: "rule-existing"
        });
      }
      if (url.includes("/alerts/rules")) {
        return Response.json([
          {
            id: "rule-existing",
            name: "Existing FF",
            enabled: true,
            types: ["FF"],
            include_exchanges: ["binance"],
            exclude_exchanges: [],
            include_symbols: ["BTCUSDT"],
            exclude_symbols: ["LEGACYUSDT"],
            min_open_spread_pct: 0.8,
            min_fee_adjusted_open_pct: 0.4,
            min_volume_24h_usdt: 2500000,
            max_data_age_seconds: 600,
            excluded_risk_labels: ["LOW_VOLUME"],
            consecutive_hits: 4,
            cooldown_seconds: 900,
            severity: "critical"
          }
        ]);
      }
      if (url.includes("/admin/service-control")) {
        return Response.json({
          enabled: true,
          environment: "development",
          message: null,
          services: ["frontend", "backend"],
          details: [
            { name: "frontend", available: true, container_name: "taoli1-frontend-1", state: "running" },
            { name: "backend", available: true, container_name: "taoli1-backend-1", state: "running" }
          ]
        });
      }
      return Response.json([]);
    })
  );
}
