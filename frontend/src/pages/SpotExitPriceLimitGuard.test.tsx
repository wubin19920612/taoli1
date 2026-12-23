import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { ConfigProvider } from "antd";
import { beforeEach, describe, expect, it, vi } from "vitest";

import {
  fetchWebAstroCards,
  fetchWebAstroOps,
  fetchWebAstroSwitch,
  type WebAstroCard,
  type WebAstroSwitchStatus,
} from "../api/astroCards";
import { getAstroStatus } from "../api/client";
import {
  fetchLiqRiskOverview,
  type LiqRiskOverviewResponse,
} from "../api/liqRisk";
import {
  confirmWebAstroDraft,
  getTriageDossier,
  listAstroDrafts,
  listTriageMutes,
  listTriageSentinels,
  listTriageSignals,
  previewWebAstroDraft,
  type AstroDraftRecord,
  type TriageDossierResponse,
} from "../api/triage";
import type { MarketTradeAvailability } from "../api/types";
import { LiqRiskDrawer } from "../components/astro/LiqRiskDrawer";
import {
  AstroDraftDrawer,
  evaluateOneClickAutoConfirmBlockers,
} from "../components/triage/AstroDraftDrawer";
import { astroCardsStore } from "../stores/astroCardsStore";
import { AstroCardsPage } from "./AstroCardsPage";
import { MarketDiagnosticDetails } from "./InstrumentLookupPage";
import { TriagePage } from "./TriagePage";

vi.mock("../api/triage", async () => {
  const actual = await vi.importActual<typeof import("../api/triage")>("../api/triage");
  return {
    ...actual,
    listTriageSignals: vi.fn(),
    listTriageMutes: vi.fn(),
    listTriageSentinels: vi.fn(),
    getTriageDossier: vi.fn(),
    listAstroDrafts: vi.fn(),
    previewWebAstroDraft: vi.fn(),
    confirmWebAstroDraft: vi.fn(),
  };
});

vi.mock("../api/client", async () => {
  const actual = await vi.importActual<typeof import("../api/client")>("../api/client");
  return {
    ...actual,
    getAstroStatus: vi.fn(),
  };
});

vi.mock("../api/astroCards", async () => {
  const actual = await vi.importActual<typeof import("../api/astroCards")>("../api/astroCards");
  return {
    ...actual,
    fetchWebAstroCards: vi.fn(),
    fetchWebAstroOps: vi.fn(),
    fetchWebAstroSwitch: vi.fn(),
  };
});

vi.mock("../api/liqRisk", async () => {
  const actual = await vi.importActual<typeof import("../api/liqRisk")>("../api/liqRisk");
  return {
    ...actual,
    fetchLiqRiskOverview: vi.fn(),
  };
});

const NOW_MS = Date.UTC(2026, 11, 23, 2, 0, 0);

function makeBaseDossier(overrides: Partial<TriageDossierResponse> = {}): TriageDossierResponse {
  return {
    generated_at_ms: NOW_MS,
    quote_age_ms: 200,
    signal_id: "sig-init-1",
    draft_id: null,
    route: {
      symbol: "INITUSDT",
      pair_type: "SF",
      buy_exchange: "bybit",
      buy_market_type: "spot",
      buy_raw_symbol: "INITUSDT",
      buy_hl_dex: null,
      sell_exchange: "bybit",
      sell_market_type: "future",
      sell_raw_symbol: "INITUSDT",
      sell_hl_dex: null,
      open_spread_pct: 8.5,
      close_spread_pct: -8.9,
      fee_adjusted_open_pct: 8.2,
      buy_ask: 0.1400,
      sell_bid: 0.1520,
    },
    verdict: {
      status: "ok",
      fetched_at_ms: NOW_MS,
      strategy_type: "SPREAD_REVERSION",
      level: "RED_BLOCKED",
      label: "存在硬阻断，暂不建议建卡",
      muted: false,
      hard_flags: [
        {
          code: "SPOT_EXIT_PRICE_LIMIT_BLOCKED",
          severity: "hard",
          title: "现货平仓卖出受限",
          detail: "bybit 现货买一 0.1395 低于最低卖价 sellLmt 0.14162",
          venue: "bybit",
        },
      ],
      soft_warnings: [],
    },
    open_gate: {
      status: "ok",
      fetched_at_ms: NOW_MS,
      error: "",
      blocked: true,
      spot_exit_blocked: true,
      buy_leg: {
        exchange: "bybit",
        market_type: "spot",
        raw_symbol: "INITUSDT",
        side: "buy",
        state: "available",
        reason_code: "OK",
        title: "可买入",
        detail: "买腿距上限充裕",
        reference_price: 0.1400,
        limit_price: 0.2200,
        headroom_pct: 57.14,
        oi_ratio_pct: null,
        is_reduce_only_only: false,
        authoritative: true,
        source: "Bybit spot price-limit",
      },
      sell_leg: {
        exchange: "bybit",
        market_type: "future",
        raw_symbol: "INITUSDT",
        side: "sell",
        state: "available",
        reason_code: "OK",
        title: "可开空",
        detail: "合约卖腿正常",
        reference_price: 0.1520,
        limit_price: 0.1400,
        headroom_pct: 7.89,
        oi_ratio_pct: 12.5,
        is_reduce_only_only: false,
        authoritative: true,
        source: "Bybit price-limit",
      },
      buy_exit_leg: {
        exchange: "bybit",
        market_type: "spot",
        raw_symbol: "INITUSDT",
        side: "sell",
        state: "blocked",
        reason_code: "SPOT_EXIT_PRICE_LIMIT_BLOCKED",
        title: "现货平仓卖出受限",
        detail: "现货买一低于 sellLmt，卖出市价单将被交易所拒单",
        reference_price: 0.1395,
        limit_price: 0.14162,
        headroom_pct: -1.5,
        oi_ratio_pct: null,
        is_reduce_only_only: false,
        authoritative: true,
        source: "Bybit spot price-limit",
        compliant_depth_usdt: 0,
        compliant_base_qty: 0,
        near_raw_depth_usdt: 4700,
        near_compliant_depth_usdt: 0,
        blocked_levels_count: 5,
        total_levels_count: 5,
        levels_preview: [
          { price: 0.1395, size: 10000, notional_usdt: 1395, compliant: false },
          { price: 0.1394, size: 8000, notional_usdt: 1115.2, compliant: false },
          { price: 0.1393, size: 6000, notional_usdt: 835.8, compliant: false },
          { price: 0.1392, size: 5000, notional_usdt: 696, compliant: false },
          { price: 0.1391, size: 4000, notional_usdt: 556.4, compliant: false },
        ],
      },
      sell_exit_leg: {
        exchange: "bybit",
        market_type: "future",
        raw_symbol: "INITUSDT",
        side: "buy",
        state: "available",
        reason_code: "OK",
        title: "可平空",
        detail: "合约买回正常",
        reference_price: 0.1525,
        limit_price: 0.1750,
        headroom_pct: 14.75,
        oi_ratio_pct: null,
        is_reduce_only_only: false,
        authoritative: true,
        source: "Bybit price-limit",
      },
    },
    depth_ladder: {
      status: "ok",
      fetched_at_ms: NOW_MS,
      error: "",
      top_open_pct: 8.5,
      buy_depth_usdt: 6000,
      sell_depth_usdt: 8000,
      min_depth_usdt: 6000,
      buy_book_age_ms: 120,
      sell_book_age_ms: 140,
      max_positive_edge_usdt: 2000,
      tiers: [],
    },
    venue_anchor: {
      status: "ok",
      fetched_at_ms: NOW_MS,
      healthy_venue_count: 3,
      reference_median_price: 0.152,
      outlier_leg: "buy",
      buy_dev_bps: -780,
      sell_dev_bps: 0,
      ladder: [],
    },
    spread_history: {
      status: "ok",
      fetched_at_ms: NOW_MS,
      source: "history",
      hours: 24,
      points: [],
    },
    funding_and_events: {
      status: "ok",
      fetched_at_ms: NOW_MS,
      buy_funding_rate_pct: null,
      sell_funding_rate_pct: 0.01,
      buy_next_funding_pct: null,
      sell_next_funding_pct: 0.01,
      buy_interval_hours: null,
      sell_interval_hours: 4,
      current_cycle_edge_pct: 0.01,
      next_cycle_edge_pct: 0.01,
      immediate_settlement: null,
      event_intel: {
        symbol: "INITUSDT",
        available: true,
        stale: false,
        age_seconds: 5,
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
      recommended_params: {
        strategy_type: "SPREAD_REVERSION",
        strategy_intent: "SPREAD_REVERSION",
        pair_type: "SF",
        pair_name: "INIT",
        card_variant: "non_gc",
        available_variants: ["non_gc"],
        open_spread_pct: 5.0,
        close_spread_pct: 0.5,
        disable_close: false,
        max_trade_usdt: 500,
        min_notional: 10,
        max_notional: 100,
        leverage: 2,
        regression_value: "1",
        can_create_paused: true,
        rationale: [],
        warnings: [],
      },
    },
    ...overrides,
  };
}

function makeAstroCard(overrides: Partial<WebAstroCard> = {}): WebAstroCard {
  return {
    id: "card-init-1",
    name: "INIT",
    type: "SF",
    buy_ex: "bybit",
    sell_ex: "bybit",
    venue_a: "bybit",
    venue_b: "bybit",
    route_variant: "native",
    symbol_a: "INITUSDT",
    symbol_b: "INITUSDT",
    raw_symbol_a: "INITUSDT",
    raw_symbol_b: "INITUSDT",
    dex_a: null,
    dex_b: null,
    status: true,
    disable_open: false,
    disable_close: false,
    state: "running",
    holding: true,
    leg_imbalance: false,
    open_condition_pct: 5.0,
    close_condition_pct: 0.5,
    open_auto: true,
    close_auto: true,
    raw_open_position: "0.05",
    raw_close_position: "0.005",
    ratio_mode: false,
    regression_value: null,
    rate_multiply: null,
    effective_ratio_scale: null,
    open_spread_now: 8.5,
    close_spread_now: -8.9,
    gap_to_open: 3.5,
    gap_to_close: -9.4,
    qty_a: 6000,
    qty_b: -6000,
    avg_open_a: 0.1417,
    avg_open_b: 0.16,
    mark_price_a: 0.1395,
    mark_price_b: 0.152,
    leg_a_notional: 850,
    leg_b_notional: 960,
    leg_a_mark_notional: 837,
    leg_b_mark_notional: 912,
    notional_usdt: 850,
    utilization_pct: 85,
    max_trade_usdt: 1000,
    min_notional: 10,
    max_notional: 100,
    leverage: 2,
    unrealized_usdt: 35,
    astro_profit: 0,
    realized_profit: 0,
    premium_pct_a: 0,
    premium_pct_b: -1.5,
    premium_source_a: "spot_zero",
    premium_source_b: "native",
    funding_rate_a: null,
    funding_rate_b: 0.01,
    funding_diff_pct: 0.01,
    funding_interval_h_a: null,
    funding_interval_h_b: 4,
    net_funding_hourly_pct: 0.0025,
    next_funding_at_a: null,
    next_funding_at_b: null,
    next_settlement_in_s: 3600,
    risk: {
      is_estimate: true,
      data_source: "theoretical",
      mmr_assumption_pct: 1.0,
      liq_px_a: null,
      liq_px_b: 0.28,
      liq_dist_pct_a: null,
      liq_dist_pct_b: 84.2,
      est_margin_usage_pct_a: null,
      est_margin_usage_pct_b: 12,
      worst_liq_dist_pct: 84.2,
      liq_level: "safe",
      liq_note: "安全",
      adl_proxy_scope: "market",
      adl_proxy_score: 10,
      adl_proxy_level: "LOW",
      adl_proxy_drivers: [],
      adl_proxy_note: "低风险",
    },
    config_fingerprint: "fp-1",
    has_unresolved_op: false,
    unresolved_op_id: null,
    snapshot_age_s: 2,
    cache_age_ms: 100,
    stale: false,
    metric_error: "",
    missing_fields: [],
    ...overrides,
  };
}

describe("现货平仓限价防护前端 UI 与交互", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    window.history.replaceState({}, "", "/?page=triage&signal_id=sig-init-1");
    vi.mocked(listTriageSignals).mockResolvedValue({
      generated_at_ms: NOW_MS,
      event_intel_health: { configured: true, available: true, stale: false, age_seconds: 3, writer_healthy: true },
      actionable: [],
      watch: [],
    });
    vi.mocked(listTriageMutes).mockResolvedValue({ items: [], total: 0, permanent_count: 0 });
    vi.mocked(listTriageSentinels).mockResolvedValue({
      max_symbols: 10,
      active_count: 0,
      notifier_ready: true,
      items: [],
    });
    vi.mocked(listAstroDrafts).mockResolvedValue([]);
    vi.mocked(getAstroStatus).mockResolvedValue({
      configured: true,
      base_url: "http://astro.local",
      manual_card_create: true,
      dry_run_only: false,
      default_variant: "non_gc",
      gc_supported: true,
      error: null,
    } as never);
  });

  it("TriagePage：现货退路受阻时渲染平仓退路行、红标与五档红斜线预览；健康合约对零额外 DOM", async () => {
    vi.mocked(getTriageDossier).mockResolvedValue(makeBaseDossier());
    const { unmount } = render(
      <ConfigProvider>
        <TriagePage />
      </ConfigProvider>
    );

    const exitGate = await screen.findByTestId("triage-exit-gate-buy_exit");
    expect(exitGate.textContent).toContain("平仓退路（现货卖出）");
    expect(exitGate.textContent).toContain("卖出受限 · 合规买量 0");
    expect(exitGate.textContent).toContain("最低卖价 sellLmt");

    const exitBook = screen.getByTestId("triage-exit-book-buy_exit");
    expect(within(exitBook).getByTestId("triage-exit-book-limit-line").textContent).toContain("最低卖价 sellLmt");
    expect(exitBook.querySelectorAll('[data-compliant="false"]').length).toBe(5);
    expect(screen.queryByTestId("triage-exit-gate-sell_exit")).toBeNull();
    unmount();

    // 健康 FF 合约对：两腿平仓退路均 available 且非 spot -> 零额外退路 DOM
    const healthyFf = makeBaseDossier({
      route: {
        ...makeBaseDossier().route,
        pair_type: "FF",
        buy_market_type: "future",
        sell_market_type: "future",
      },
      verdict: {
        ...makeBaseDossier().verdict,
        level: "GREEN_FOCUS",
        hard_flags: [],
      },
      open_gate: {
        ...makeBaseDossier().open_gate!,
        blocked: false,
        spot_exit_blocked: false,
        buy_exit_leg: {
          ...makeBaseDossier().open_gate!.sell_exit_leg!,
          side: "sell",
          state: "available",
          market_type: "future",
          blocked_levels_count: 0,
          levels_preview: [],
        },
        sell_exit_leg: {
          ...makeBaseDossier().open_gate!.sell_exit_leg!,
          state: "available",
          market_type: "future",
          blocked_levels_count: 0,
          levels_preview: [],
        },
      },
    });
    vi.mocked(getTriageDossier).mockResolvedValue(healthyFf);
    render(
      <ConfigProvider>
        <TriagePage />
      </ConfigProvider>
    );
    await screen.findByTestId("triage-open-gate-strip");
    expect(screen.queryByTestId("triage-exit-gate-buy_exit")).toBeNull();
    expect(screen.queryByTestId("triage-exit-gate-sell_exit")).toBeNull();
    expect(screen.queryByTestId("triage-exit-book-buy_exit")).toBeNull();
  });

  it("AstroDraftDrawer：spot_exit_blocked 时刹停一键建卡，且勾选风险确认前禁点确认，勾选后透传 force_spot_exit_risk_ack=true", async () => {
    const draftNowMs = Date.now();
    const blockedDraft: AstroDraftRecord = {
      draft_id: "draft-init-1",
      source: "web_session",
      pair_name: "INIT",
      pair_type: "SF",
      expected_action: "CREATE_PAUSED",
      open_spread_pct: "5.0",
      close_spread_pct: "0.5",
      authoritative_pair: {
        name: "INIT",
        type: "SF",
        buyEx: "bybit",
        sellEx: "bybit",
        status: false,
        disableOpen: true,
        disableClose: false,
      },
      diff: [],
      warnings: ["⛔ 现货平仓退路受限：买一 0.1395 低于 sellLmt 0.14162"],
      created_at_ms: draftNowMs,
      expires_at_ms: draftNowMs + 180_000,
      remaining_sec: 180,
      expired: false,
      status: "pending",
      result_message: "",
      confirmed_at_ms: null,
      spot_exit_blocked: true,
      spot_exit_block_detail: "bybit 现货买一低于 sellLmt 0.14162，合规买量 $0",
    };

    // 1) 一键自动建卡必须刹停
    const blockers = evaluateOneClickAutoConfirmBlockers({
      draft: { ...blockedDraft, warnings: [] },
      submittedPairName: "INIT",
      submittedPairType: "SF",
      submittedOpenSpreadPct: 5.0,
      hasPreloadedInitialDraft: false,
      requiresManualCloseAck: false,
      effectiveDeadlineMs: null,
      dryRunOnly: false,
      nowMs: draftNowMs,
    });
    expect(blockers.some((b) => b.includes("现货平仓退路受限"))).toBe(true);

    // 2) 抽屉第二步确认需显式勾选风险确认框
    vi.mocked(previewWebAstroDraft).mockResolvedValue(blockedDraft);
    vi.mocked(confirmWebAstroDraft).mockResolvedValue({
      ok: true,
      action: "CREATE_PAUSED",
      card_id: "card-new-1",
      pair_type: "SF",
      pair_name: "INIT",
      message: "已创建暂停态卡片",
      draft: { ...blockedDraft, status: "confirmed" },
    });

    render(
      <ConfigProvider>
        <AstroDraftDrawer
          open={true}
          dossier={makeBaseDossier()}
          initialDraft={blockedDraft}
          onClose={vi.fn()}
        />
      </ConfigProvider>
    );

    const riskAlert = await screen.findByTestId("astro-spot-exit-risk-alert");
    expect(riskAlert.textContent).toContain("现货平仓退路受限");

    const confirmInput = screen.getByLabelText("二次确认卡片名");
    fireEvent.change(confirmInput, { target: { value: "INIT" } });

    const submitBtn = screen.getByRole("button", { name: /确认创建暂停态 Astro 卡/ }) as HTMLButtonElement;
    expect(submitBtn.disabled).toBe(true);

    const ackCheckbox = screen.getByTestId("astro-spot-exit-risk-ack-checkbox");
    fireEvent.click(ackCheckbox);
    expect(submitBtn.disabled).toBe(false);

    fireEvent.click(submitBtn);
    await waitFor(() => {
      expect(confirmWebAstroDraft).toHaveBeenCalledWith(
        "draft-init-1",
        expect.objectContaining({
          confirm_pair_name: "INIT",
          force_spot_exit_risk_ack: true,
          dry_run: false,
        })
      );
    });
  });

  it("InstrumentLookupPage MarketDiagnosticDetails：现货存在受限买盘档位时展示合规买量红标，健康标的零额外 DOM", () => {
    const baseMarket: MarketTradeAvailability = {
      exchange: "bybit",
      market_type: "spot",
      symbol: "INITUSDT",
      raw_symbol: "INITUSDT",
      dex: null,
      coverage_tier: "core",
      observed_at: "2026-12-23T02:00:00Z",
      market_data_updated_at: "2026-12-23T02:00:00Z",
      orderbook_updated_at: "2026-12-23T02:00:00Z",
      orderbook_source: "rest",
      public_status_code: "TRADING",
      public_status_source: "bybit",
      public_restrictions: ["卖出受限：买一 0.1395 低于最低卖价 0.14162"],
      diagnostics: [],
      best_bid: 0.1395,
      best_ask: 0.14,
      bid_depth_01pct_usdt: 1200,
      ask_depth_01pct_usdt: 1500,
      bid_depth_1pct_usdt: 5000,
      ask_depth_1pct_usdt: 6000,
      volume_24h_usdt: 2000000,
      funding_rate_pct: null,
      funding_next_rate_pct: null,
      funding_interval_hours: null,
      funding_next_time: null,
      mark_price: null,
      index_price: 0.1858,
      maker_fee_pct: 0.1,
      taker_fee_pct: 0.1,
      fees_included: true,
      fee_note: "spot",
      market_multiplier: 1,
      contract_size_multiplier: 1,
      spot_transfer: null,
      buy_open: { state: "available", reason_code: "OK", reason: "ok", scope: "public_market", executable_price: 0.14, depth_1pct_usdt: 6000 },
      sell_open: { state: "blocked", reason_code: "SPOT_SELL_BLOCKED", reason: "sellLmt", scope: "public_market", executable_price: 0.1395, depth_1pct_usdt: 5000 },
      buy_reduce_only: { state: "not_applicable", reason_code: "NA", reason: "", scope: "none", executable_price: null, depth_1pct_usdt: null },
      sell_reduce_only: { state: "not_applicable", reason_code: "NA", reason: "", scope: "none", executable_price: null, depth_1pct_usdt: null },
      sell_limit_price: 0.14162,
      sell_limit_headroom_pct: -1.5,
      price_limit_source: "Bybit spot price-limit",
      compliant_sell_depth_usdt: 0,
      blocked_bid_levels_count: 5,
    };

    const { rerender } = render(
      <ConfigProvider>
        <MarketDiagnosticDetails
          market={baseMarket}
          quote={null}
          source="test"
          watch={undefined}
          watchSaving={false}
          refreshFailed={false}
          onToggleWatch={vi.fn()}
        />
      </ConfigProvider>
    );
    const badge = screen.getByTestId("instrument-compliant-sell-depth-tag");
    expect(badge.textContent).toContain("合规买量");
    expect(badge.textContent).toContain("5 档不可成交");

    rerender(
      <ConfigProvider>
        <MarketDiagnosticDetails
          market={{ ...baseMarket, blocked_bid_levels_count: 0, compliant_sell_depth_usdt: 5000 }}
          quote={null}
          source="test"
          watch={undefined}
          watchSaving={false}
          refreshFailed={false}
          onToggleWatch={vi.fn()}
        />
      </ConfigProvider>
    );
    expect(screen.queryByTestId("instrument-compliant-sell-depth-tag")).toBeNull();
  });

  it("LiqRiskDrawer 与 AstroCardsPage：展示现货卖出限价风险分区与异常卡片标红，健康卡片零额外 DOM", async () => {
    const overview: LiqRiskOverviewResponse = {
      enabled: true,
      is_muted: false,
      muted_until: null,
      config: {
        enabled: true,
        muted_until: null,
        theoretical_push_enabled: false,
        mmr_p1_pct: 45,
        mmr_p0_pct: 70,
        mmr_critical_pct: 85,
        liq_dist_p1_pct: 15,
        liq_dist_p0_pct: 8,
        liq_dist_critical_pct: 4,
        gc_scenario_a_p1_pct: 30,
        gc_scenario_a_p0_pct: 15,
        gc_scenario_a_critical_pct: 8,
        gc_spread_p1_pct: 12,
        gc_spread_p0_pct: 6,
      },
      summary: {
        has_configured_accounts: false,
        account_count: 0,
        total_positions: 0,
        stale_count: 0,
        spot_exit_risk_count: 1,
        highest_level: "critical",
        gc_account: null,
        worst_other_account: null,
        worst_position: null,
      },
      accounts: [],
      risky_positions: [],
      spot_exit_risks: [
        {
          key: "bybit:INITUSDT:sell",
          exchange: "bybit",
          raw_symbol: "INITUSDT",
          canonical_base: "INIT",
          close_side: "sell",
          source_kind: "astro_card",
          related_label: "INIT(SF)",
          holding_usd: 850,
          reference_price: 0.1395,
          limit_price: 0.14162,
          headroom_pct: -1.5,
          compliant_depth_usdt: 0,
          min_required_depth_usdt: 200,
          risk_level: "critical",
          reason: "现货买一已跌穿卖出限价下限",
          updated_at: "2026-12-23T02:00:00Z",
        },
      ],
      updated_at: "2026-12-23T02:00:00Z",
    };

    // 1) LiqRiskDrawer 零 Key 下独立渲染现货卖出限价风险分区与说明
    const { rerender, unmount } = render(
      <ConfigProvider>
        <LiqRiskDrawer
          open={true}
          overview={overview}
          onClose={vi.fn()}
          onRefresh={vi.fn()}
          onOverviewUpdated={vi.fn()}
        />
      </ConfigProvider>
    );
    const spotSection = screen.getByTestId("liq-drawer-spot-exit-section");
    expect(spotSection.textContent).toContain("现货卖出限价风险（1）");
    expect(spotSection.textContent).toContain("切勿先平合约空单");
    expect(spotSection.textContent).toContain("实盘扫描覆盖统一/交易账户，不含资金/理财子账户");

    rerender(
      <ConfigProvider>
        <LiqRiskDrawer
          open={true}
          overview={{ ...overview, spot_exit_risks: [] }}
          onClose={vi.fn()}
          onRefresh={vi.fn()}
          onOverviewUpdated={vi.fn()}
        />
      </ConfigProvider>
    );
    expect(screen.queryByTestId("liq-drawer-spot-exit-section")).toBeNull();
    unmount();

    // 2) AstroCardsPage 顶栏风控胶囊 + 仅异常卡片标红标签（健康卡片零额外 DOM）
    const sw: WebAstroSwitchStatus = {
      effective: false,
      env_enabled: false,
      runtime_enabled: false,
      dry_run_only: false,
      single_worker_ok: true,
      allow_enable_live: false,
      max_leverage: 10,
      large_cap_usdt: 5000,
      est_mmr_pct: 1,
      changed_at: null,
      changed_by: "",
      write_generation: 1,
      reason: "readonly",
    };
    const riskyCard = makeAstroCard({
      id: "card-risky",
      name: "INIT",
      risk: {
        ...makeAstroCard().risk,
        spot_exit_limit_severity: "critical",
        spot_exit_limit_brief: "bybit 现货买一低于 sellLmt，合规可吃 $0",
      },
    });
    const healthyCard = makeAstroCard({
      id: "card-healthy",
      name: "BTC",
      symbol_a: "BTCUSDT",
      symbol_b: "BTCUSDT",
      raw_symbol_a: "BTCUSDT",
      raw_symbol_b: "BTCUSDT",
    });
    vi.mocked(fetchWebAstroCards).mockResolvedValue({
      cards: [riskyCard, healthyCard],
      total_count: 2,
      filtered_count: 2,
      fetched_at_ms: NOW_MS,
      cache_age_ms: 50,
      switch: sw,
      unknown_card_ids: [],
    });
    vi.mocked(fetchWebAstroOps).mockResolvedValue({ ops: [], total: 0 } as never);
    vi.mocked(fetchWebAstroSwitch).mockResolvedValue(sw);
    vi.mocked(fetchLiqRiskOverview).mockResolvedValue(overview);
    astroCardsStore.resetForTest();

    render(
      <ConfigProvider>
        <AstroCardsPage />
      </ConfigProvider>
    );

    const pill = await screen.findByTestId("astro-liq-risk-pill");
    expect(pill.textContent).toContain("现货卖出受限 1");
    expect((await screen.findByTestId("astro-card-spot-exit-tag-card-risky")).textContent).toContain("现货卖出受限");
    expect(screen.queryByTestId("astro-card-spot-exit-tag-card-healthy")).toBeNull();
  });

  it("AstroDraftDrawer（红队回归）：预览健康但确认瞬间后端返回现货退路 422 时自动展开风险勾选框，勾选后可正常提交", async () => {
    const draftNowMs = Date.now();
    const cleanDraft: AstroDraftRecord = {
      draft_id: "draft-init-race",
      source: "web_session",
      pair_name: "INIT",
      pair_type: "SF",
      expected_action: "CREATE_PAUSED",
      open_spread_pct: "5.0",
      close_spread_pct: "0.5",
      authoritative_pair: {
        name: "INIT",
        type: "SF",
        buyEx: "bybit",
        sellEx: "bybit",
        status: false,
        disableOpen: true,
        disableClose: false,
      },
      diff: [],
      warnings: [],
      created_at_ms: draftNowMs,
      expires_at_ms: draftNowMs + 180_000,
      remaining_sec: 180,
      expired: false,
      status: "pending",
      result_message: "",
      confirmed_at_ms: null,
      spot_exit_blocked: false,
      spot_exit_block_detail: null,
    };

    const { TriageApiError } = await import("../api/triage");
    vi.mocked(confirmWebAstroDraft)
      .mockRejectedValueOnce(
        new TriageApiError(
          "现货平仓退路受限，已拦截提交暂停卡：bybit INITUSDT 买一跌破 sellLmt",
          422,
          { spot_exit_blocked: true, message: "现货平仓退路受限，已拦截提交暂停卡" }
        )
      )
      .mockResolvedValueOnce({
        ok: true,
        action: "CREATE_PAUSED",
        card_id: "card-race-ok",
        pair_type: "SF",
        pair_name: "INIT",
        message: "已创建暂停态卡片",
        draft: { ...cleanDraft, status: "confirmed", spot_exit_blocked: true },
      });

    render(
      <ConfigProvider>
        <AstroDraftDrawer
          open={true}
          dossier={makeBaseDossier()}
          initialDraft={cleanDraft}
          onClose={vi.fn()}
        />
      </ConfigProvider>
    );

    const confirmInput = screen.getByLabelText("二次确认卡片名");
    fireEvent.change(confirmInput, { target: { value: "INIT" } });
    const submitBtn = screen.getByRole("button", { name: /确认创建暂停态 Astro 卡/ }) as HTMLButtonElement;
    expect(submitBtn.disabled).toBe(false);

    // 首次提交触发后端实时复检 422 -> 自动展开红色警示与风险勾选框并重新锁定提交按钮
    fireEvent.click(submitBtn);
    const ackCheckbox = await screen.findByTestId("astro-spot-exit-risk-ack-checkbox");
    expect(submitBtn.disabled).toBe(true);

    // 勾选后解锁并携带 force_spot_exit_risk_ack=true 二次提交成功
    fireEvent.click(ackCheckbox);
    expect(submitBtn.disabled).toBe(false);
    fireEvent.click(submitBtn);
    await waitFor(() => {
      expect(confirmWebAstroDraft).toHaveBeenLastCalledWith(
        "draft-init-race",
        expect.objectContaining({
          confirm_pair_name: "INIT",
          force_spot_exit_risk_ack: true,
          dry_run: false,
        })
      );
    });
  });
});
