import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import type { HuiceV23ShadowComparison, TriageDossierResponse } from "../api/triage";
import { HuiceV23ShadowComparePanel } from "../components/triage/HuiceV23ShadowComparePanel";

vi.mock("../api/astroCards", async () => {
  const actual = await vi.importActual<typeof import("../api/astroCards")>("../api/astroCards");
  return {
    ...actual,
    fetchWebAstroCards: vi.fn().mockResolvedValue({
      cards: [],
      total_count: 0,
      filtered_count: 0,
      fetched_at_ms: Date.now(),
      cache_age_ms: 0,
      unknown_card_ids: [],
      switch: {
        effective: false,
        env_enabled: false,
        runtime_enabled: false,
        dry_run_only: false,
        single_worker_ok: true,
        allow_enable_live: false,
        max_leverage: 10,
        large_cap_usdt: 5000,
        est_mmr_pct: 5,
        changed_at: null,
        changed_by: "",
        write_generation: 1,
        reason: ""
      }
    })
  };
});

const listTriageSignalsMock = vi.fn();
const getTriageDossierMock = vi.fn();
const listTriageMutesMock = vi.fn();
const listAstroDraftsMock = vi.fn();
const listTriageSentinelsMock = vi.fn();

vi.mock("../api/triage", async () => {
  const actual = await vi.importActual<typeof import("../api/triage")>("../api/triage");
  return {
    ...actual,
    listTriageSignals: (...args: unknown[]) => listTriageSignalsMock(...args),
    getTriageDossier: (...args: unknown[]) => getTriageDossierMock(...args),
    listTriageMutes: (...args: unknown[]) => listTriageMutesMock(...args),
    listAstroDrafts: (...args: unknown[]) => listAstroDraftsMock(...args),
    listTriageSentinels: (...args: unknown[]) => listTriageSentinelsMock(...args)
  };
});

import { TriagePage } from "./TriagePage";

const nowMs = Date.now();

function buildBaseDossier(): TriageDossierResponse {
  return {
    generated_at_ms: nowMs,
    quote_age_ms: 800,
    signal_id: "sig-samsung",
    draft_id: null,
    route: {
      symbol: "SAMSUNGUSDT",
      pair_type: "FF",
      buy_exchange: "hyperliquid",
      buy_market_type: "future",
      buy_raw_symbol: "xyz:SMSN",
      buy_hl_dex: "xyz",
      sell_exchange: "binance",
      sell_market_type: "future",
      sell_raw_symbol: "SAMSUNGUSDT",
      sell_hl_dex: null,
      open_spread_pct: 2.75,
      close_spread_pct: 2.95,
      fee_adjusted_open_pct: 2.6,
      buy_ask: 100,
      sell_bid: 102.75
    },
    verdict: {
      status: "ok",
      fetched_at_ms: nowMs,
      strategy_type: "SPREAD_REVERSION",
      level: "AMBER_CAUTION",
      label: "派息窗口，谨慎观察",
      muted: false,
      hard_flags: [],
      soft_warnings: [
        {
          code: "DIVIDEND_WINDOW",
          severity: "warning",
          title: "派息窗口",
          detail: "币安 发布派息/公司行动公告（除息 2026-12-29）"
        }
      ]
    },
    depth_ladder: {
      status: "ok",
      fetched_at_ms: nowMs,
      error: "",
      buy_depth_usdt: 5000,
      sell_depth_usdt: 8000,
      min_depth_usdt: 5000,
      buy_book_age_ms: 200,
      sell_book_age_ms: 200,
      max_positive_edge_usdt: 0,
      tiers: []
    },
    venue_anchor: {
      status: "ok",
      fetched_at_ms: nowMs,
      healthy_venue_count: 2,
      reference_median_price: 100.5,
      outlier_leg: "buy",
      buy_dev_bps: -50,
      sell_dev_bps: 220,
      ladder: []
    },
    spread_history: {
      status: "ok",
      fetched_at_ms: nowMs,
      source: "opportunity_history",
      hours: 24,
      points: [
        [nowMs - 3_600_000, 0.2],
        [nowMs - 60_000, 2.75]
      ],
      stats: { sample_count: 24, p10: 0.1, p50: 0.3, p90: 1.0, current_percentile: 99 },
      baseline: {
        sample_count: 24,
        span_minutes: 720,
        p10: 0.1,
        p50: 0.3,
        p90: 1.0,
        min: 0.0,
        max: 2.8,
        current_percentile: 99,
        delta_from_p50_pct: 2.45,
        new_listing_no_baseline: false
      }
    },
    funding_and_events: {
      status: "ok",
      fetched_at_ms: nowMs,
      buy_funding_rate_pct: -0.16,
      sell_funding_rate_pct: 0.01,
      buy_next_funding_pct: -0.16,
      sell_next_funding_pct: 0.01,
      buy_interval_hours: 1,
      sell_interval_hours: 8,
      current_cycle_edge_pct: 0.17,
      next_cycle_edge_pct: 0.17,
      immediate_settlement: null,
      event_intel: {
        symbol: "SAMSUNG",
        configured: true,
        stale: false,
        stale_age_seconds: 5.2,
        writer_healthy: true,
        downgrade_to_watch: false,
        red_flags: [],
        active_events: []
      },
      dividend_guard: {
        triggered: true,
        code: "DIVIDEND_WINDOW",
        label: "派息窗口",
        severity: "warning",
        summary: "币安 发布派息/公司行动公告（除息 2026-12-29）",
        notices: [
          {
            source: "announcement",
            exchange: "binance",
            exchange_label: "币安",
            base_symbol: "SAMSUNG",
            title: "Important Updates on Dividend Adjustment Process of SAMSUNG",
            published_at: new Date(nowMs - 3600_000).toISOString(),
            ex_date: "2026-12-29",
            amount_per_share: 1.5
          }
        ],
        leg_comparison: {
          buy_venue_label: "HL:xyz",
          buy_rule: "不补息",
          buy_note: "不补息",
          sell_venue_label: "币安",
          sell_rule: "补息",
          sell_note: "补息",
          asymmetric: true,
          impact: "HL:xyz 不补息 vs 币安 补息 → 空腿除息将被扣息"
        },
        estimated_yield_pct: 1.5,
        net_spread_after_dividend_pct: 1.25
      },
      recent_announcements: [],
      news_status: "ok",
      news_error: ""
    },
    astro_context: {
      status: "ok",
      fetched_at_ms: nowMs,
      error: "",
      same_symbol_cards: [],
      conflict_preview: {
        action: "CREATE_PAUSED",
        existing_card_id: null,
        existing_card_name: null,
        reason: "无冲突"
      },
      recommended_params: null
    }
  };
}

describe("T052 dividend guard and Event-Intel health compat", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    window.history.replaceState({}, "", "/?page=triage");
    listTriageMutesMock.mockResolvedValue([]);
    listAstroDraftsMock.mockResolvedValue([]);
    listTriageSentinelsMock.mockResolvedValue({ items: [], radar_enabled: false, radar_items: [] });
    getTriageDossierMock.mockResolvedValue(buildBaseDossier());
    listTriageSignalsMock.mockResolvedValue({
      generated_at_ms: nowMs,
      event_intel_health: {
        configured: true,
        stale: false,
        stale_age_seconds: 5.2
      },
      actionable: [],
      watch: [
        {
          signal_id: "sig-samsung",
          signal_key: "samsung-key",
          strategy_type: "SPREAD_REVERSION",
          tier: "WATCH",
          queue_tier: "O",
          symbol: "SAMSUNGUSDT",
          pair_type: "FF",
          route: {
            symbol: "SAMSUNGUSDT",
            pair_type: "FF",
            buy_exchange: "hyperliquid",
            buy_market_type: "future",
            buy_raw_symbol: "xyz:SMSN",
            buy_hl_dex: "xyz",
            sell_exchange: "binance",
            sell_market_type: "future",
            sell_raw_symbol: "SAMSUNGUSDT"
          },
          metrics: { open_spread_pct: 2.75, close_spread_pct: 2.95, buy_premium_pct: -2.76, sell_premium_pct: 0.05 },
          red_flags: [
            { code: "DIVIDEND_WINDOW", severity: "warning", title: "派息窗口", detail: "币安发布派息公告" }
          ],
          score: 68,
          expires_at_ms: nowMs + 300_000,
          created_at_ms: nowMs - 10_000
        },
        {
          signal_id: "sig-nvd",
          signal_key: "nvd-key",
          strategy_type: "SPREAD_REVERSION",
          tier: "WATCH",
          queue_tier: "O",
          symbol: "NVDUSDT",
          pair_type: "FF",
          route: {
            symbol: "NVDUSDT",
            pair_type: "FF",
            buy_exchange: "bybit",
            buy_market_type: "future",
            buy_raw_symbol: "NVDUSDT",
            sell_exchange: "bitget",
            sell_market_type: "future",
            sell_raw_symbol: "NVDUSDT"
          },
          metrics: { open_spread_pct: 4.8, close_spread_pct: 4.93, buy_premium_pct: -3.97, sell_premium_pct: 0.2 },
          red_flags: [
            { code: "DIVIDEND_PREPRICE_SUSPECT", severity: "warning", title: "疑似派息抢跑", detail: "Bybit 深贴水 -3.97%" }
          ],
          score: 69,
          expires_at_ms: nowMs + 300_000,
          created_at_ms: nowMs - 10_000
        }
      ],
      pinned: [],
      watched_symbols: [],
      disfavored_exchanges: [],
      alias_groups: []
    });
  });

  it("renders green Event-Intel health badge with stale_age_seconds fallback, queue dividend badges and dossier details", async () => {
    render(<TriagePage />);
    await waitFor(() => {
      expect(screen.getAllByText(/Event-Intel 正常 \(5s\)/).length).toBeGreaterThanOrEqual(1);
    });
    expect(screen.queryByText(/防雷源失联/)).toBeNull();

    // 切到观察 tab 查看派息窗口红标与疑似派息抢跑橙标
    fireEvent.click(screen.getByText(/观察/));
    await waitFor(() => {
      expect(screen.getByTestId("triage-card-dividend-badge").textContent).toContain("派息窗口");
      expect(screen.getByTestId("triage-card-dividend-suspect-badge").textContent).toContain("疑似派息抢跑");
    });

    // 点开 SAMSUNG 研判详情，透出原始公告、双腿补息规则对照与派息率测算
    fireEvent.click(screen.getByTestId("triage-card-dividend-badge"));
    await waitFor(() => {
      const alert = screen.getByTestId("triage-dossier-dividend-alert");
      expect(alert.textContent).toContain("HL:xyz（不补息）vs 币安（补息）");
      expect(alert.textContent).toContain("1.50%");
      expect(alert.textContent).toContain("+1.25%");
      expect(alert.textContent).toContain("Important Updates on Dividend Adjustment Process of SAMSUNG");
    });
  });

  it("shows dividend reject badges in HuiceV23ShadowComparePanel", () => {
    const shadow: HuiceV23ShadowComparison = {
      enabled: true,
      mode: "shadow",
      summary: {
        mode: "shadow",
        legacy_engine_version: "legacy",
        legacy_params_hash: "legacy",
        v23_engine_version: "v2.3",
        v23_params_hash: "v23",
        evaluated_at_ms: nowMs,
        tick_count: 1,
        session: "ASIA",
        settle_tier: "S1",
        blackout_active: false,
        blackout_reason: null,
        legacy_actionable_count: 0,
        legacy_watch_count: 2,
        v23_total_count: 0,
        legacy_only_blocked_count: 2,
        both_matched_count: 0,
        v23_only_added_count: 0,
        by_sub_track: {},
        by_reject_code: { V23_DIVIDEND_WINDOW: 1, V23_DIVIDEND_PREPRICE_SUSPECT: 1 },
        markets_seen: 120,
        opps_seen: 20,
        bybit_perp_count: 1,
        binance_usdc_count: 1,
        lighter_count: 0
      },
      legacy_only_blocked: [
        {
          comparison_type: "legacy_only_blocked",
          route_key: "samsung-k",
          symbol: "SAMSUNGUSDT",
          pair_type: "FF",
          route: { symbol: "SAMSUNGUSDT", pair_type: "FF", buy_exchange: "hyperliquid", buy_market_type: "future", buy_hl_dex: "xyz", sell_exchange: "binance", sell_market_type: "future" },
          legacy: { engine_version: "legacy", params_hash: "legacy", legacy_queue: "watch", tier: "O", strategy_type: "SPREAD_REVERSION", trigger_mode: "SPREAD_REVERSION", v_star: 1.5, h_star: "1h", open_spread_pct: 2.75, score: 68, exec_mode: "TT", leverage: 2, tranches: 1 },
          v23: { engine_version: "v2.3", params_hash: "v23", passed: false, tier: "BLOCKED", v_star: 1.1, rejects: [{ code: "V23_DIVIDEND_WINDOW", label: "派息窗口", detail: "除息 2026-12-29" }] },
          reject_codes: ["V23_DIVIDEND_WINDOW"],
          reject_badges: ["派息窗口"]
        },
        {
          comparison_type: "legacy_only_blocked",
          route_key: "nvd-k",
          symbol: "NVDUSDT",
          pair_type: "FF",
          route: { symbol: "NVDUSDT", pair_type: "FF", buy_exchange: "bybit", buy_market_type: "future", sell_exchange: "bitget", sell_market_type: "future" },
          legacy: { engine_version: "legacy", params_hash: "legacy", legacy_queue: "watch", tier: "O", strategy_type: "SPREAD_REVERSION", trigger_mode: "SPREAD_REVERSION", v_star: 2.1, h_star: "1h", open_spread_pct: 4.8, score: 69, exec_mode: "TT", leverage: 2, tranches: 1 },
          v23: { engine_version: "v2.3", params_hash: "v23", passed: false, tier: "BLOCKED", v_star: 1.4, rejects: [{ code: "V23_DIVIDEND_PREPRICE_SUSPECT", label: "疑似派息抢跑", detail: "Bybit 深贴水" }] },
          reject_codes: ["V23_DIVIDEND_PREPRICE_SUSPECT"],
          reject_badges: ["疑似派息抢跑"]
        }
      ],
      both_matched: [],
      v23_only_added: []
    };

    render(<HuiceV23ShadowComparePanel shadow={shadow} variant="sidebar" onSelectRoute={vi.fn()} />);
    expect(screen.getByText("派息窗口")).toBeTruthy();
    expect(screen.getByText("疑似派息抢跑")).toBeTruthy();
  });
});
