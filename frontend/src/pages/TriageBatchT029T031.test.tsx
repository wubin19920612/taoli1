import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import {
  fetchTriageLiveIndexComponents,
  getTriageDossier,
  listAstroDrafts,
  listTriageMutes,
  listTriageSignals,
  type TriageDossierResponse,
  type TriageSignalItem,
} from "../api/triage";
import { TriagePage } from "./TriagePage";

vi.mock("../api/triage", async () => {
  const actual = await vi.importActual<typeof import("../api/triage")>("../api/triage");
  return {
    ...actual,
    listTriageSignals: vi.fn(),
    listTriageMutes: vi.fn(),
    getTriageDossier: vi.fn(),
    listAstroDrafts: vi.fn(),
    fetchTriageLiveIndexComponents: vi.fn(),
    listTriageSentinels: vi.fn().mockResolvedValue({ items: [], max_symbols: 20, notifier_ready: true }),
  };
});

vi.mock("../api/client", async () => {
  const actual = await vi.importActual<typeof import("../api/client")>("../api/client");
  return {
    ...actual,
    listIndexComponentWatchlist: vi.fn().mockResolvedValue([]),
    listIndexComponentSnapshots: vi.fn().mockResolvedValue([]),
    listIndexComponentChanges: vi.fn().mockResolvedValue([]),
    getIndexComponentAutoWatch: vi.fn().mockResolvedValue({ enabled: false }),
  };
});

const NOW_MS = Date.now();

function makeSignal(overrides: Partial<TriageSignalItem>): TriageSignalItem {
  const sym = overrides.symbol ?? "BTCUSDT";
  return {
    signal_id: overrides.signal_id ?? `sig-${sym}`,
    signal_key: overrides.signal_key ?? `key-${sym}`,
    strategy_type: "SPREAD_REVERSION",
    symbol: sym,
    pair_type: "FF",
    route: {
      symbol: sym,
      pair_type: "FF",
      buy_exchange: "gate",
      buy_market_type: "future",
      sell_exchange: "binance",
      sell_market_type: "future",
    },
    metrics: {
      open_spread_pct: 2.18,
      close_spread_pct: 2.29,
      net_edge_pct: 1.94,
    },
    red_flags: [],
    score: 74,
    expires_at_ms: NOW_MS + 180_000,
    created_at_ms: NOW_MS,
    ...overrides,
  };
}

function makeMinimalDossier(): TriageDossierResponse {
  return {
    generated_at_ms: NOW_MS,
    route: {
      symbol: "BTWUSDT",
      pair_type: "FF",
      buy_exchange: "gate",
      buy_market_type: "future",
      sell_exchange: "binance",
      sell_market_type: "future",
      open_spread_pct: 2.1,
      close_spread_pct: 2.2,
      buy_ask: 0.8762,
      sell_bid: 0.9215,
    },
    verdict: {
      status: "ok",
      fetched_at_ms: NOW_MS,
      strategy_type: "SPREAD_REVERSION",
      level: "AMBER_CAUTION",
      label: "需留意指数劈叉",
      muted: false,
      hard_flags: [],
      soft_warnings: [],
    },
    depth_ladder: {
      status: "ok",
      fetched_at_ms: NOW_MS,
      error: "",
      buy_depth_usdt: 5000,
      sell_depth_usdt: 5000,
      min_depth_usdt: 5000,
      buy_book_age_ms: 100,
      sell_book_age_ms: 100,
      max_positive_edge_usdt: 5000,
      tiers: [],
    },
    regime_analysis: {
      code: "MANUAL_REVIEW",
      label: "人工研判",
      direction_advice: "MANUAL_REVIEW",
      confidence: "medium",
      headline: "",
      reasons: [],
      rule_change_active: false,
      funding_rule_changes: [],
      buy_leg: {
        exchange: "gate",
        market_type: "future",
        premium_pct: -0.5,
        premium_source: "exchange_premium",
        premium_peak_60m_pct: null,
        raw_funding_rate_pct: -0.05,
        effective_funding_rate_pct: -0.05,
        interval_hours: 4,
        minutes_to_settlement: 60,
        cap_pct: 2,
        floor_pct: -2,
        is_capped: false,
        cap_source: "exchange",
        reset_suspected: false,
      },
      sell_leg: {
        exchange: "binance",
        market_type: "future",
        premium_pct: 0.8,
        premium_source: "exchange_premium",
        premium_peak_60m_pct: null,
        raw_funding_rate_pct: 0.05,
        effective_funding_rate_pct: 0.05,
        interval_hours: 4,
        minutes_to_settlement: 60,
        cap_pct: 2,
        floor_pct: -2,
        is_capped: false,
        cap_source: "exchange",
        reset_suspected: false,
      },
      premium_gap_pct: 1.3,
      premium_trend: "flat",
      spot_spread_pct: null,
      futures_minus_spot_basis_pct: null,
      interval_mismatch: null,
      hourly_net_funding_pct: 0.02,
      expected_1h_net_funding_pct: 0.02,
      expected_4h_net_funding_pct: 0.08,
      expected_8h_net_funding_pct: 0.16,
      ladder_funding_override_pct: null,
      ladder_funding_label: "",
      below_baseline_p50: false,
      structural_high_p50: false,
    },
    venue_anchor: {
      status: "ok",
      fetched_at_ms: NOW_MS,
      healthy_venue_count: 2,
      reference_median_price: 0.9,
      outlier_leg: "none",
      buy_dev_bps: 0,
      sell_dev_bps: 0,
      ladder: [],
    },
    spread_history: {
      status: "ok",
      fetched_at_ms: NOW_MS,
      source: "local",
      hours: 24,
      points: [],
    },
    funding_and_events: {
      status: "ok",
      fetched_at_ms: NOW_MS,
      buy_funding_rate_pct: -0.05,
      sell_funding_rate_pct: 0.05,
      buy_next_funding_pct: null,
      sell_next_funding_pct: null,
      buy_interval_hours: 4,
      sell_interval_hours: 4,
      current_cycle_edge_pct: 0.1,
      next_cycle_edge_pct: null,
      immediate_settlement: null,
      event_intel: {
        symbol: "BTWUSDT",
        available: true,
        stale: false,
        age_seconds: 10,
        writer_healthy: true,
        downgrade_to_watch: false,
        red_flags: [],
        active_events: [],
      },
      recent_announcements: [],
      news_status: "ok",
      news_error: "",
    },
    astro_context: {
      status: "ok",
      fetched_at_ms: NOW_MS,
      error: "",
      same_symbol_cards: [],
      conflict_preview: null,
      recommended_params: null,
    },
  } as unknown as TriageDossierResponse;
}

describe("#T029 new symbol alert & #T031 index impact drawer", () => {
  beforeEach(() => {
    window.localStorage.clear();
    window.history.replaceState({}, "", "/?page=triage&mode=queue");
    vi.mocked(listAstroDrafts).mockResolvedValue([]);
    vi.mocked(listTriageMutes).mockResolvedValue({ items: [], total: 0, permanent_count: 0, default_excluded_exchanges: [] });
    vi.mocked(getTriageDossier).mockResolvedValue(makeMinimalDossier());
    vi.mocked(fetchTriageLiveIndexComponents).mockResolvedValue({
      symbol: "BTWUSDT",
      fetched_at: new Date(NOW_MS).toISOString(),
      source_mode: "live",
      supported_exchanges: ["binance", "gate"],
      missing_exchanges: [],
      recent_changes: [],
      divergence_summary: {
        buy_exchange: "gate",
        sell_exchange: "binance",
        buy_index_price: 0.8762,
        sell_index_price: 0.9215,
        diff_pct: 5.17,
        buy_spot_pct: 20,
        sell_spot_pct: 70,
        headline: "BN 卖 0.9215 vs Gate 买 0.8762（差 +5.17%）",
        note: "两所现货/永续配方明显失衡，Gate 的 gate 报价 0.9023（实 0.9320·被压低）。",
      },
      snapshots: [
        {
          exchange: "gate",
          symbol: "BTWUSDT",
          raw_symbol: "BTWUSDT",
          observed_at: new Date(NOW_MS).toISOString(),
          index_price: 0.8762,
          spot_weight_pct: 20,
          perp_weight_pct: 80,
          source: "gate-index-constituents",
          from_cache: false,
          components: [
            {
              source: "gate",
              symbol: "BTWUSDT",
              weight_pct: 10,
              price: 0.9023,
              price_1x: 0.9023,
              market_price_1x: 0.932,
              kind: "spot",
              dev_pct: 2.98,
              contrib_pct: 0.3,
              drop_impact_pct: -0.33,
              clamped_direction: "capped",
              clamped_label: "被压低",
            },
          ],
        },
        {
          exchange: "binance",
          symbol: "BTWUSDT",
          raw_symbol: "BTWUSDT",
          observed_at: new Date(NOW_MS).toISOString(),
          index_price: 0.9215,
          spot_weight_pct: 70,
          perp_weight_pct: 30,
          source: "binance-fapi-constituents",
          from_cache: false,
          components: [
            {
              source: "binance_futures",
              symbol: "BTWUSDT",
              weight_pct: 30,
              price: 0.8829,
              price_1x: 0.8829,
              kind: "perp",
              dev_pct: -4.19,
              contrib_pct: -1.26,
              drop_impact_pct: 1.8,
            },
          ],
        },
      ],
    });
  });

  afterEach(() => {
    vi.clearAllMocks();
  });

  it("#T029: silent baseline on first load, bell defaults to 静 and persists cycle, cross-tab banner appears on new symbol", async () => {
    const firstResp = {
      generated_at_ms: NOW_MS,
      event_intel_health: { configured: true, available: true, stale: false },
      actionable: [makeSignal({ signal_id: "s1", symbol: "NVDUSDT" })],
      watch: [makeSignal({ signal_id: "w1", symbol: "ETHUSDT" })],
      pinned: [makeSignal({ signal_id: "p1", symbol: "INITUSDT", pinned: true })],
    };
    const secondResp = {
      ...firstResp,
      generated_at_ms: NOW_MS + 4000,
      actionable: [
        makeSignal({ signal_id: "s1", symbol: "NVDUSDT" }),
        makeSignal({ signal_id: "s2", symbol: "KORUUSDT" }),
      ],
    };
    vi.mocked(listTriageSignals).mockResolvedValue(firstResp);

    render(<TriagePage />);
    // 等待首轮静默建基线完成：0 误报
    await screen.findByText("NVD");
    expect(screen.queryByTestId("triage-new-alert-banner")).toBeNull();
    const bell = screen.getByTestId("triage-new-symbol-bell");
    expect(bell.textContent).toContain("静");

    // 切换铃铛模式并持久化 localStorage
    fireEvent.click(bell);
    expect(bell.textContent).toContain("音");
    expect(window.localStorage.getItem("taoli1:triage-new-symbol-mode.v1")).toBe("visual_sound");
    fireEvent.click(bell);
    expect(bell.textContent).toContain("弹");
    fireEvent.click(bell);
    expect(bell.textContent).toContain("静");

    // 切到「固定」Tab 后触发刷新模拟 KORU 新进待判 -> 跨 Tab 顶条出现且带「去查看」
    vi.mocked(listTriageSignals).mockResolvedValue(secondResp);
    fireEvent.click(screen.getByText("固定"));
    fireEvent.click(screen.getByRole("button", { name: "刷新队列" }));

    const banner = await screen.findByTestId("triage-new-alert-banner");
    expect(banner.textContent).toContain("KORUUSDT");
    expect(screen.getByTestId("triage-tab-dot-actionable")).toBeTruthy();
    expect(document.title).toContain("[新·KORUUSDT]");

    fireEvent.click(within(banner).getByTestId("triage-new-alert-goto"));
    expect(await screen.findByTestId("triage-card-new-badge")).toBeTruthy();

    fireEvent.click(screen.getByTestId("triage-new-alert-ack"));
    await waitFor(() => expect(screen.queryByTestId("triage-new-alert-banner")).toBeNull());

    // 待判老币降级落入观察池（actionable → watch）不得误报「观察来新标的」
    const callsBeforeDowngrade = vi.mocked(listTriageSignals).mock.calls.length;
    vi.mocked(listTriageSignals).mockResolvedValue({
      ...firstResp,
      generated_at_ms: NOW_MS + 8000,
      actionable: [makeSignal({ signal_id: "s1", symbol: "NVDUSDT" })],
      watch: [
        makeSignal({ signal_id: "w1", symbol: "ETHUSDT" }),
        makeSignal({ signal_id: "w-down", symbol: "KORUUSDT" }),
      ],
    });
    fireEvent.click(screen.getByRole("button", { name: "刷新队列" }));
    await waitFor(() =>
      expect(vi.mocked(listTriageSignals).mock.calls.length).toBeGreaterThan(callsBeforeDowngrade)
    );
    await waitFor(() => expect(screen.getByText("观察").parentElement?.textContent).toContain("2"));
    expect(screen.queryByTestId("triage-new-alert-banner")).toBeNull();
    expect(screen.queryByTestId("triage-tab-dot-watch")).toBeNull();
  });

  it("#T031: KPI #4 查成分 ↗ opens live drawer with 被压低 and zero 钳位", async () => {
    window.history.replaceState({}, "", "/?page=triage&symbol=BTWUSDT&buy_exchange=gate&sell_exchange=binance");
    vi.mocked(listTriageSignals).mockResolvedValue({
      generated_at_ms: NOW_MS,
      event_intel_health: { configured: true, available: true, stale: false },
      actionable: [],
      watch: [],
      pinned: [],
    });

    render(<TriagePage />);
    const inspectBtn = await screen.findByTestId("triage-kpi-inspect-components-btn");
    fireEvent.click(inspectBtn);

    await waitFor(() => expect(fetchTriageLiveIndexComponents).toHaveBeenCalledTimes(1));
    const divBanner = await screen.findByTestId("triage-index-divergence-banner");
    expect(divBanner.textContent).toContain("5.17%");
    expect(divBanner.textContent).toContain("被压低");
    expect(divBanner.textContent).not.toContain("钳位");
    expect(screen.getByTestId("triage-index-ratio-strip")).toBeTruthy();
  });
});
