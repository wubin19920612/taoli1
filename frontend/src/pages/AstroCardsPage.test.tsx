import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { ConfigProvider, theme as antdTheme } from "antd";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import {
  AstroCardApiError,
  commitWebAstroCard,
  fetchWebAstroCardGuardian,
  fetchWebAstroCards,
  fetchWebAstroOps,
  fetchWebAstroTradeJournal,
  previewWebAstroCard,
  reconcileWebAstroOp,
  reconcileWebAstroTradeJournal,
  refreshWebAstroGateHealth,
  updateWebAstroPreferences,
  updateWebAstroSwitch,
  type WebAstroCard,
  type WebAstroCardPreviewResponse,
  type WebAstroGuardianDossier,
  type WebAstroIntervalTransition,
  type WebAstroSwitchStatus,
} from "../api/astroCards";
import {
  getTriageDossier,
  listAstroDrafts,
  listTriageMutes,
  listTriageSignals,
  type TriageDossierResponse,
} from "../api/triage";
import {
  fetchLiqRiskOverview,
  updateLiqRiskConfig,
  type LiqRiskOverviewResponse,
} from "../api/liqRisk";
import { getFeatures, getFloatingWatchSettings } from "../api/client";
import { AppShell } from "../components/AppShell";
import { AstroCardConfirmModal } from "../components/astro/AstroCardConfirmModal";
import { AstroCardOpsDrawer } from "../components/astro/AstroCardOpsDrawer";
import {
  buildPairMonitorUrlForCard,
  buildTriageUrlForCard,
  cardTypeMeta,
  computeRealOpenSpreadPct,
  formatAstroIntervalTransitionCompact,
  formatAstroIntervalTransitionTooltip,
  formatAstroRationalityCompact,
  formatAstroRationalityTooltip,
  formatCardDisplayTitle,
  isSpotBuyLeg,
  isSpotSellLeg,
  resolveDeleteActionState,
} from "../components/astro/AstroCardFormatters";
import { resetSettlementClockForTest } from "../components/astro/settlementClock";
import {
  ASTRO_CARDS_POLL_STORAGE_KEY,
  astroCardsStore,
} from "../stores/astroCardsStore";
import { AstroCardsPage } from "./AstroCardsPage";
import { TriagePage } from "./TriagePage";

vi.mock("../api/triage", async () => {
  const actual = await vi.importActual<typeof import("../api/triage")>("../api/triage");
  return {
    ...actual,
    listTriageSignals: vi.fn(),
    listTriageMutes: vi.fn(),
    getTriageDossier: vi.fn(),
    listAstroDrafts: vi.fn(),
  };
});

vi.mock("../api/astroCards", async () => {
  const actual = await vi.importActual<typeof import("../api/astroCards")>("../api/astroCards");
  return {
    ...actual,
    fetchWebAstroCards: vi.fn(),
    fetchWebAstroCardDetail: vi.fn(),
    fetchWebAstroCardGuardian: vi.fn(),
    previewWebAstroCard: vi.fn(),
    commitWebAstroCard: vi.fn(),
    reconcileWebAstroOp: vi.fn(),
    fetchWebAstroOps: vi.fn(),
    fetchWebAstroTradeJournal: vi.fn(),
    reconcileWebAstroTradeJournal: vi.fn(),
    fetchWebAstroSwitch: vi.fn(),
    updateWebAstroSwitch: vi.fn(),
    updateWebAstroPreferences: vi.fn(),
    fetchWebAstroGateHealth: vi.fn(),
    refreshWebAstroGateHealth: vi.fn(),
  };
});

vi.mock("../api/liqRisk", async () => {
  const actual = await vi.importActual<typeof import("../api/liqRisk")>("../api/liqRisk");
  return {
    ...actual,
    fetchLiqRiskOverview: vi.fn(),
    updateLiqRiskConfig: vi.fn(),
  };
});

vi.mock("../api/client", async () => {
  const actual = await vi.importActual<typeof import("../api/client")>("../api/client");
  return {
    ...actual,
    getFeatures: vi.fn(),
    getFloatingWatchSettings: vi.fn(),
    getAstroStatus: vi.fn().mockResolvedValue({ configured: true, dry_run_only: false }),
    listIndexComponentWatchlist: vi.fn().mockResolvedValue([]),
    listIndexComponentSnapshots: vi.fn().mockResolvedValue([]),
    listIndexComponentChanges: vi.fn().mockResolvedValue([]),
    getIndexComponentAutoWatch: vi.fn().mockResolvedValue({ enabled: false }),
  };
});

function makeSwitch(overrides?: Partial<WebAstroSwitchStatus>): WebAstroSwitchStatus {
  return {
    effective: true,
    env_enabled: true,
    runtime_enabled: true,
    dry_run_only: false,
    single_worker_ok: true,
    allow_enable_live: true,
    allow_delete_card: true,
    delete_effective: true,
    allow_safe_close: true,
    safe_close_effective: true,
    safe_close_max_buffer_pct: 3.0,
    confirm_delete: true,
    confirm_toggle: true,
    max_leverage: 10,
    large_cap_usdt: 5000,
    est_mmr_pct: 1.0,
    changed_at: Date.now() / 1000,
    changed_by: "web:Chrome",
    write_generation: 1,
    reason: "",
    ...overrides,
  };
}

function makeCard(overrides?: Partial<WebAstroCard>): WebAstroCard {
  return {
    id: "card-1",
    name: "BTC",
    type: "FF",
    buy_ex: "binance",
    sell_ex: "bybit",
    venue_a: "Binance",
    venue_b: "Bybit",
    route_variant: "native",
    symbol_a: "BTCUSDT",
    symbol_b: "BTCUSDT",
    raw_symbol_a: "BTCUSDT",
    raw_symbol_b: "BTCUSDT",
    dex_a: null,
    dex_b: null,
    status: false,
    disable_open: true,
    disable_close: false,
    state: "paused",
    holding: false,
    leg_imbalance: false,
    open_condition_pct: 1.0,
    close_condition_pct: 0.2,
    open_auto: true,
    close_auto: true,
    raw_open_position: "0.01",
    raw_close_position: "0.002",
    ratio_mode: false,
    regression_value: null,
    rate_multiply: null,
    effective_ratio_scale: "1",
    open_spread_now: 0.65,
    close_spread_now: 0.45,
    gap_to_open: -0.35,
    gap_to_close: -0.25,
    qty_a: 0,
    qty_b: 0,
    avg_open_a: null,
    avg_open_b: null,
    mark_price_a: 100,
    mark_price_b: 100.6,
    leg_a_notional: null,
    leg_b_notional: null,
    leg_a_mark_notional: null,
    leg_b_mark_notional: null,
    notional_usdt: 0,
    utilization_pct: 0,
    max_trade_usdt: 1000,
    min_notional: 50,
    max_notional: 500,
    leverage: 3,
    unrealized_usdt: null,
    astro_profit: 0,
    realized_profit: null,
    premium_pct_a: 0.02,
    premium_pct_b: -0.01,
    premium_source_a: "native",
    premium_source_b: "mark_index_calc",
    funding_rate_a: 0.01,
    funding_rate_b: 0.04,
    funding_diff_pct: 0.03,
    funding_interval_h_a: 8,
    funding_interval_h_b: 4,
    net_funding_hourly_pct: 0.00875,
    next_funding_at_a: null,
    next_funding_at_b: null,
    next_settlement_in_s: 1200,
    risk: {
      is_estimate: true,
      mmr_assumption_pct: 1.0,
      liq_px_a: null,
      liq_px_b: null,
      liq_dist_pct_a: null,
      liq_dist_pct_b: null,
      est_margin_usage_pct_a: null,
      est_margin_usage_pct_b: null,
      worst_liq_dist_pct: null,
      liq_level: "unknown",
      liq_note: "按单腿逐仓理论估算（假设 MMR≈1%）",
      adl_proxy_scope: "market",
      adl_proxy_score: 22.5,
      adl_proxy_level: "LOW",
      adl_proxy_drivers: [],
      adl_proxy_note: "市场级被减仓风险启发式",
    },
    config_fingerprint: "fp-card-1",
    has_unresolved_op: false,
    unresolved_op_id: null,
    delete_eligible: true,
    delete_block_reason: "",
    snapshot_age_s: 2,
    cache_age_ms: 1500,
    stale: false,
    metric_error: "",
    missing_fields: [],
    ...overrides,
  };
}

describe("AstroCardsStore & AstroCardsPage", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    vi.mocked(commitWebAstroCard).mockReset();
    vi.mocked(previewWebAstroCard).mockReset();
    vi.mocked(reconcileWebAstroOp).mockReset();
    vi.mocked(fetchWebAstroCardGuardian).mockReset();
    astroCardsStore.resetForTest();
    window.localStorage.clear();
    vi.mocked(getFeatures).mockResolvedValue({ disabled: [] });
    vi.mocked(getFloatingWatchSettings).mockResolvedValue({
      enabled: false,
      pinned_symbols: [],
    } as never);
    vi.mocked(fetchWebAstroOps).mockResolvedValue({ ops: [], total_returned: 0 });
    vi.mocked(fetchLiqRiskOverview).mockResolvedValue({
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
        gc_scenario_a_p1_pct: 80,
        gc_scenario_a_p0_pct: 35,
        gc_scenario_a_critical_pct: 15,
        gc_spread_p1_pct: 15,
        gc_spread_p0_pct: 8,
      },
      summary: {
        has_configured_accounts: false,
        account_count: 0,
        total_positions: 0,
        stale_count: 0,
        highest_level: "safe",
        gc_account: null,
        worst_other_account: null,
        worst_position: null,
      },
      accounts: [],
      risky_positions: [],
      updated_at: new Date().toISOString(),
    });
  });

  afterEach(() => {
    astroCardsStore.resetForTest();
    resetSettlementClockForTest();
    vi.useRealTimers();
  });

  it("store 单飞合并并发 refresh，且 replaceCard 原位替换并同步 unknownCardIds", async () => {
    let resolveFetch!: (val: Awaited<ReturnType<typeof fetchWebAstroCards>>) => void;
    vi.mocked(fetchWebAstroCards).mockImplementation(
      () =>
        new Promise((resolve) => {
          resolveFetch = resolve;
        })
    );

    const p1 = astroCardsStore.refresh({ force: true });
    const p2 = astroCardsStore.refresh({ force: true });
    expect(fetchWebAstroCards).toHaveBeenCalledTimes(1);

    resolveFetch({
      cards: [makeCard({ id: "c1", name: "BTC" })],
      total_count: 1,
      filtered_count: 1,
      fetched_at_ms: Date.now(),
      cache_age_ms: 500,
      switch: makeSwitch(),
      unknown_card_ids: [],
    });
    await Promise.all([p1, p2]);
    expect(astroCardsStore.getSnapshot().cards[0].max_trade_usdt).toBe(1000);

    astroCardsStore.replaceCard(
      makeCard({ id: "c1", name: "BTC", max_trade_usdt: 800, has_unresolved_op: true, unresolved_op_id: "op_u1" })
    );
    expect(astroCardsStore.getSnapshot().cards[0].max_trade_usdt).toBe(800);
    expect(astroCardsStore.getSnapshot().unknownCardIds).toEqual(["c1"]);
  });

  it("渲染卡片核心字段、诚实估算标识，并在只读态禁用写控件", async () => {
    vi.mocked(fetchWebAstroCards).mockResolvedValue({
      cards: [
        makeCard({
          id: "c-hold",
          name: "ETH",
          holding: true,
          notional_usdt: 600,
          qty_a: 0.1,
          qty_b: 0.1,
          avg_open_a: 3000,
          avg_open_b: 3010,
          risk: {
            ...makeCard().risk,
            worst_liq_dist_pct: 12.4,
            liq_level: "warn",
          },
        }),
      ],
      total_count: 1,
      filtered_count: 1,
      fetched_at_ms: Date.now(),
      cache_age_ms: 1000,
      switch: makeSwitch({ effective: false, runtime_enabled: false, reason: "运行时只读" }),
      unknown_card_ids: [],
    });

    render(<AstroCardsPage />);
    expect(await screen.findByText("ETH")).toBeTruthy();
    expect(screen.getByText(/12\.4% \(理论估\)/)).toBeTruthy();
    expect(screen.getByText("ADL代理")).toBeTruthy();
    expect(screen.getByText("运行时只读")).toBeTruthy();

    const editBtn = screen.getByRole("button", { name: /改参数/ }) as HTMLButtonElement;
    expect(editBtn.disabled).toBe(true);
  });

  it("点击非 L0 开关绝不裸写，必须先 preview 再走分级确认", async () => {
    const pausedCard = makeCard({ id: "c-1", name: "SOL", status: false, disable_open: true });
    vi.mocked(fetchWebAstroCards).mockResolvedValue({
      cards: [pausedCard],
      total_count: 1,
      filtered_count: 1,
      fetched_at_ms: Date.now(),
      cache_age_ms: 0,
      switch: makeSwitch(),
      unknown_card_ids: [],
    });
    vi.mocked(previewWebAstroCard).mockResolvedValue({
      card_id: "c-1",
      card_name: "SOL",
      kind: "control",
      changed: true,
      diff: [
        {
          field: "status",
          astro_key: "status",
          label: "总开关(启用卡片)",
          before: "关闭",
          after: "开启",
          raw_before: "false",
          raw_after: "true",
          ratio_multiplier: null,
          unit: "",
          direction: "enable",
        },
      ],
      warnings: [],
      risk_level: "L1",
      risk_flag_codes: [],
      risk_reasons: [],
      summary_bullets: ["将启用卡片（当前仍禁止开仓）"],
      immediate_exec_warning: null,
      cooldown_seconds: 0,
      requires_ack: false,
      requires_card_name: false,
      requires_immediate_exec_ack: false,
      allow_enable_live_blocked: false,
      is_l0_brake: false,
      preview_token: "tok.sig",
      token_issued_at_ms: Date.now(),
      token_expires_at_ms: Date.now() + 120_000,
      card: pausedCard,
    });

    render(<AstroCardsPage />);
    await screen.findByText("SOL");
    const statusSwitch = screen.getByRole("switch", { name: "SOL-启用" });
    fireEvent.click(statusSwitch);

    await waitFor(() => expect(previewWebAstroCard).toHaveBeenCalledTimes(1));
    expect(commitWebAstroCard).not.toHaveBeenCalled();
    expect(await screen.findByText(/变更确认 · SOL/)).toBeTruthy();
  });

  it("L3 确认弹窗校验卡名、禁粘贴、显示冷却，并处理 409 冲突合并视图", async () => {
    const card = makeCard({ id: "c-l3", name: "DOGE", status: true, disable_open: true });
    const preview: WebAstroCardPreviewResponse = {
      card_id: "c-l3",
      card_name: "DOGE",
      kind: "control",
      changed: true,
      diff: [
        {
          field: "disableOpen",
          astro_key: "disableOpen",
          label: "禁止开仓",
          before: "开启",
          after: "关闭",
          raw_before: "true",
          raw_after: "false",
          ratio_multiplier: null,
          unit: "",
          direction: "loosen",
        },
      ],
      warnings: [],
      risk_level: "L3",
      risk_flag_codes: ["ENTER_LIVE_OPEN"],
      risk_reasons: ["进入可开仓实盘态"],
      summary_bullets: ["▶ 将允许自动新开仓"],
      immediate_exec_warning: null,
      cooldown_seconds: 0,
      requires_ack: false,
      requires_card_name: true,
      requires_immediate_exec_ack: false,
      allow_enable_live_blocked: false,
      is_l0_brake: false,
      preview_token: "tok-l3.sig",
      token_issued_at_ms: Date.now(),
      token_expires_at_ms: Date.now() + 120_000,
      card,
    };

    const syncedCard = makeCard({ id: "c-l3", name: "DOGE", max_trade_usdt: 2000, config_fingerprint: "fp-new" });
    vi.mocked(commitWebAstroCard).mockRejectedValueOnce(
      new AstroCardApiError("远端参数已变化", 409, {
        code: "CONFIG_CONFLICT",
        conflictCard: syncedCard,
      })
    );

    const onSynced = vi.fn();
    render(
      <AstroCardConfirmModal
        open
        preview={preview}
        toggle={{ field: "disableOpen", value: false }}
        onCancel={vi.fn()}
        onSuccess={vi.fn()}
        onCardSynced={onSynced}
      />
    );

    const submitBtn = screen.getByRole("button", { name: "确认写入实盘" }) as HTMLButtonElement;
    expect(submitBtn.disabled).toBe(true);

    const input = screen.getByLabelText("L3确认卡片名称");
    const pasteEvent = new Event("paste", { bubbles: true, cancelable: true });
    input.dispatchEvent(pasteEvent);
    expect(pasteEvent.defaultPrevented).toBe(true);

    fireEvent.change(input, { target: { value: "DOGE" } });
    expect(submitBtn.disabled).toBe(false);

    fireEvent.click(submitBtn);
    expect(await screen.findByText(/远端状态已变化（409 乐观锁保护）/)).toBeTruthy();
    expect(screen.getByRole("button", { name: "基于最新远端重新预览" })).toBeTruthy();
    expect(onSynced).toHaveBeenCalledWith(syncedCard);
  });

  it("未决 unknown 卡片显示横幅与同步对账，且可点击一键降级只读", async () => {
    const unkCard = makeCard({
      id: "c-unk",
      name: "AVAX",
      has_unresolved_op: true,
      unresolved_op_id: "op_unk_1",
    });
    vi.mocked(fetchWebAstroCards).mockResolvedValue({
      cards: [unkCard],
      total_count: 1,
      filtered_count: 1,
      fetched_at_ms: Date.now(),
      cache_age_ms: 0,
      switch: makeSwitch(),
      unknown_card_ids: ["c-unk"],
    });
    vi.mocked(reconcileWebAstroOp).mockResolvedValue({
      op_id: "op_unk_1",
      card_id: "c-unk",
      status: "not_applied",
      message: "远端未变更，已解除阻塞",
      card: makeCard({ id: "c-unk", name: "AVAX", has_unresolved_op: false, unresolved_op_id: null }),
    });
    vi.mocked(updateWebAstroSwitch).mockResolvedValue(
      makeSwitch({ effective: false, runtime_enabled: false, reason: "运行时只读" })
    );

    render(<AstroCardsPage />);
    expect(await screen.findByText(/存在结果未明写操作/)).toBeTruthy();
    const recBtn = screen.getByRole("button", { name: /同步对账/ });
    fireEvent.click(recBtn);
    await waitFor(() => expect(reconcileWebAstroOp).toHaveBeenCalledWith("op_unk_1"));

    const roBtn = screen.getByRole("button", { name: /一键降级只读/ });
    fireEvent.click(roBtn);
    await waitFor(() => expect(updateWebAstroSwitch).toHaveBeenCalledWith(false, false));
  });

  it("AppShell 兼容旧 localStorage 导航顺序并插入 astro-cards，低调模式显示「卡片配置」", async () => {
    window.localStorage.setItem("taoli1:navigation-order.v1", JSON.stringify(["dashboard", "triage", "settings"]));
    window.localStorage.setItem("taoli1:appearance-mode", "quiet");
    window.localStorage.setItem("taoli1:appearance-mode-explicit.v1", "1");

    await act(async () => {
      render(<AppShell />);
    });

    expect(await screen.findByText("卡片配置")).toBeTruthy();
    const saved = JSON.parse(window.localStorage.getItem("taoli1:navigation-order.v1") || "[]") as string[];
    expect(saved.indexOf("astro-cards")).toBe(saved.indexOf("triage") + 1);
  });

  it("TriagePage 底部现存卡原地联动：BLOCKED 冲突导流打开编辑弹窗并展示推荐对比，且无额外全量卡片轮询", async () => {
    const existingWebCard = makeCard({
      id: "card-triage-1",
      name: "BTC",
      status: true,
      disable_open: false,
      state: "running",
      holding: true,
      notional_usdt: 400,
    });
    vi.mocked(listTriageSignals).mockResolvedValue({
      generated_at_ms: Date.now(),
      event_intel_health: { configured: true, available: true, stale: false, age_seconds: 5 },
      actionable: [
        {
          signal_id: "sig-btc-1",
          signal_key: "btc-ff-bn-bybit",
          strategy_type: "SPREAD_REVERSION",
          tier: "ACTIONABLE",
          symbol: "BTCUSDT",
          pair_type: "FF",
          route: {
            symbol: "BTCUSDT",
            pair_type: "FF",
            buy_exchange: "binance",
            buy_market_type: "future",
            sell_exchange: "bybit",
            sell_market_type: "future",
          },
          metrics: { open_spread_pct: 1.2 },
          red_flags: [],
          score: 85,
          expires_at_ms: Date.now() + 600_000,
          created_at_ms: Date.now(),
        },
      ],
      watch: [],
    });
    vi.mocked(listAstroDrafts).mockResolvedValue([]);
    vi.mocked(listTriageMutes).mockResolvedValue({ items: [], default_excluded_exchanges: [] } as never);
    const mockDossier: TriageDossierResponse = {
      generated_at_ms: Date.now(),
      quote_age_ms: 500,
      signal_id: "sig-btc-1",
      draft_id: null,
      route: {
        symbol: "BTCUSDT",
        pair_type: "FF",
        buy_exchange: "binance",
        buy_market_type: "future",
        buy_raw_symbol: "BTCUSDT",
        buy_hl_dex: null,
        sell_exchange: "bybit",
        sell_market_type: "future",
        sell_raw_symbol: "BTCUSDT",
        sell_hl_dex: null,
        open_spread_pct: 1.2,
        close_spread_pct: 0.4,
        fee_adjusted_open_pct: 1.1,
        buy_ask: 100,
        sell_bid: 101.2,
      },
      verdict: {
        status: "ok",
        fetched_at_ms: Date.now(),
        strategy_type: "SPREAD_REVERSION",
        level: "GREEN_FOCUS",
        label: "重点关注",
        muted: false,
        hard_flags: [],
        soft_warnings: [],
      },
      depth_ladder: {
        status: "ok",
        fetched_at_ms: Date.now(),
        error: "",
        top_open_pct: 1.2,
        buy_depth_usdt: 10000,
        sell_depth_usdt: 10000,
        min_depth_usdt: 10000,
        buy_book_age_ms: 100,
        sell_book_age_ms: 100,
        max_positive_edge_usdt: 5000,
        tiers: [],
      },
      venue_anchor: {
        status: "ok",
        fetched_at_ms: Date.now(),
        healthy_venue_count: 2,
        reference_median_price: 100.5,
        buy_dev_bps: -20,
        sell_dev_bps: 20,
        outlier_leg: "both",
        ladder: [],
      },
      spread_history: {
        status: "ok",
        fetched_at_ms: Date.now(),
        source: "local",
        hours: 24,
        points: [],
        baseline: {
          sample_count: 10,
          span_minutes: 60,
          p10: 0.1,
          p50: 0.3,
          p90: 0.9,
          min: 0.0,
          max: 1.2,
          current_percentile: 95,
          delta_from_p50_pct: 0.9,
          new_listing_no_baseline: false,
        },
      },
      funding_and_events: {
        status: "ok",
        fetched_at_ms: Date.now(),
        buy_funding_rate_pct: 0.01,
        sell_funding_rate_pct: 0.04,
        buy_next_funding_pct: 0.01,
        sell_next_funding_pct: 0.04,
        buy_interval_hours: 8,
        sell_interval_hours: 4,
        current_cycle_edge_pct: 0.03,
        next_cycle_edge_pct: 0.03,
        immediate_settlement: null,
        news_status: "ok",
        news_error: "",
        recent_announcements: [],
        event_intel: {
          symbol: "BTCUSDT",
          available: true,
          stale: false,
          age_seconds: 5,
          writer_healthy: true,
          downgrade_to_watch: false,
          red_flags: [],
          active_events: [],
        },
      },
      astro_context: {
        status: "ok",
        fetched_at_ms: Date.now(),
        error: "",
        same_symbol_cards: [
          {
            id: "card-triage-1",
            name: "BTC",
            type: "FF",
            buyEx: "binance",
            sellEx: "bybit",
            status: true,
            disableOpen: false,
            disableClose: false,
            openPosition: "0.01",
            closePosition: "0.002",
            aExPosition: "2",
            bExPosition: "2",
            web_card: existingWebCard,
          },
        ],
        conflict_preview: {
          action: "BLOCKED_ACTIVE_OR_HOLDING",
          existing_card_id: "card-triage-1",
          existing_card_name: "BTC",
          reason: "已存在运行中或有持仓卡片",
        },
        recommended_params: {
          strategy_type: "SPREAD_REVERSION",
          pair_name: "BTC",
          pair_type: "FF",
          card_variant: "non_gc",
          available_variants: ["non_gc", "gc"],
          strategy_intent: "SPREAD_REVERSION",
          open_spread_pct: 1.5,
          close_spread_pct: 0.25,
          disable_close: false,
          max_trade_usdt: 500,
          min_notional: 50,
          max_notional: 200,
          leverage: 2,
          regression_value: "",
          can_create_paused: false,
          rationale: [],
          warnings: [],
        },
        web_control_switch: makeSwitch(),
      },
    };
    vi.mocked(getTriageDossier).mockResolvedValue(mockDossier);

    render(<TriagePage />);
    const funnelBtn = await screen.findByRole("button", { name: "原地编辑该现存卡" });
    expect(funnelBtn).toBeTruthy();
    // Triage 页面内嵌现存卡不得额外调用 /api/astro/cards 全量轮询
    expect(fetchWebAstroCards).not.toHaveBeenCalled();

    fireEvent.click(funnelBtn);
    expect(await screen.findByText(/一屏研判推荐参数只读对比/)).toBeTruthy();
    expect(screen.getByText(/编辑参数 · BTC/)).toBeTruthy();
  });

  it("默认仿 Astro 卡片网格完整渲染 13 行结构、支持置顶排序、有持仓胶囊筛选与卡片/表格双视图切换", async () => {
    const cardA = makeCard({
      id: "c-xlu",
      name: "XLU",
      buy_ex: "bitget",
      sell_ex: "gc-bybit",
      holding: false,
      open_auto: false,
      close_auto: false,
      open_condition_pct: null,
      close_condition_pct: null,
      funding_rate_a: 0,
      funding_rate_b: -0.002,
      funding_diff_pct: -0.002,
      funding_interval_h_a: 8,
      funding_interval_h_b: 1,
      max_trade_usdt: 1500,
      min_notional: 20,
      max_notional: 30,
    });
    const cardB = makeCard({
      id: "c-xle",
      name: "XLE",
      buy_ex: "gc-binance",
      sell_ex: "gc-hl",
      holding: true,
      qty_a: 10,
      qty_b: 10,
      avg_open_a: 50,
      avg_open_b: 50.25,
      leg_a_notional: 500,
      leg_b_notional: 502.5,
      notional_usdt: 1002.5,
      max_trade_usdt: 3000,
      min_notional: 20,
      max_notional: 50,
      unrealized_usdt: 1.85,
    });

    vi.mocked(fetchWebAstroCards).mockResolvedValue({
      cards: [cardA, cardB],
      total_count: 2,
      filtered_count: 2,
      fetched_at_ms: Date.now(),
      cache_age_ms: 500,
      switch: makeSwitch(),
      unknown_card_ids: [],
    });

    render(<AstroCardsPage />);
    expect(await screen.findByTestId("astro-card-c-xlu")).toBeTruthy();
    expect(screen.getByTestId("astro-card-c-xle")).toBeTruthy();

    // 校验 Astro 13 行关键中文标签与 1h 周期展示
    for (const label of [
      "交易所:",
      "仓位价值(U):",
      "开清条件:",
      "实开实清:",
      "开仓均价:",
      "仓位数量:",
      "仓位限额(U):",
      "下单范围(U):",
      "溢价指数:",
      "实时费率:",
      "费率结算:",
      "实时MMR:",
      "爆率/ADL:",
    ]) {
      expect(screen.getAllByText(label).length).toBeGreaterThanOrEqual(2);
    }
    expect(screen.getByText("1h")).toBeTruthy();
    expect(screen.getByText("+1.85 U")).toBeTruthy();

    // 置顶 XLE 后应排在第一位并持久化至 localStorage
    fireEvent.click(screen.getByRole("button", { name: "置顶 XLE" }));
    const cardsAfterPin = screen.getAllByTestId(/^astro-card-/);
    expect(cardsAfterPin[0].getAttribute("data-testid")).toBe("astro-card-c-xle");
    expect(JSON.parse(window.localStorage.getItem("taoli1:astro-cards-pinned.v1") || "[]")).toEqual(["c-xle"]);

    // 点击「有持仓 (1)」快捷胶囊仅保留持仓卡
    fireEvent.click(screen.getByRole("button", { name: /有持仓 \(1\)/ }));
    expect(screen.queryByTestId("astro-card-c-xlu")).toBeNull();
    expect(screen.getByTestId("astro-card-c-xle")).toBeTruthy();

    // 切换至表格视图并校验偏好持久化
    fireEvent.click(screen.getByText("表格"));
    expect(window.localStorage.getItem("taoli1:astro-cards-view.v1")).toBe("table");
    expect(screen.queryByTestId("astro-card-c-xle")).toBeNull();
  });

  it("卡片悬停快捷加减按钮仅打开预填后的编辑弹窗，绝不绕过预览确认直接裸写", async () => {
    const card = makeCard({ id: "c-step", name: "GDX", max_trade_usdt: 3000 });
    vi.mocked(fetchWebAstroCards).mockResolvedValue({
      cards: [card],
      total_count: 1,
      filtered_count: 1,
      fetched_at_ms: Date.now(),
      cache_age_ms: 0,
      switch: makeSwitch(),
      unknown_card_ids: [],
    });

    render(<AstroCardsPage />);
    await screen.findByTestId("astro-card-c-step");

    fireEvent.click(screen.getByRole("button", { name: "调大仓位限额 GDX" }));
    expect(await screen.findByText(/编辑参数 · GDX/)).toBeTruthy();
    expect(commitWebAstroCard).not.toHaveBeenCalled();
    expect(previewWebAstroCard).not.toHaveBeenCalled();
  });

  it("红队回归：开关并发点击严格互斥防弹窗目标偷换；实开价差对齐中点口径且比值卡缺倍率返回 null；bitgetr 别名正确映射", async () => {
    // 1. 对称中点实开价差 & ratio_mode 缺倍率返回 null
    const normalHolding = makeCard({
      holding: true,
      avg_open_a: 100,
      avg_open_b: 102,
      ratio_mode: false,
    });
    expect(computeRealOpenSpreadPct(normalHolding)).toBeCloseTo((2 / 101) * 100, 6);

    const brokenRatio = makeCard({
      holding: true,
      avg_open_a: 100,
      avg_open_b: 0.1,
      ratio_mode: true,
      effective_ratio_scale: null,
    });
    expect(computeRealOpenSpreadPct(brokenRatio)).toBeNull();

    // 2. bitgetr -> bitget 映射
    const bitgetrCard = makeCard({ buy_ex: "gc-bitgetr", sell_ex: "gc-hl", type: "SF" });
    const url = buildTriageUrlForCard(bitgetrCard);
    expect(url).toContain("buy_exchange=bitget");
    expect(url).toContain("sell_exchange=hyperliquid");
    expect(url).toContain("buy_market_type=spot");

    // 3. 并发点击卡 A 与卡 B 开关时，第二笔在第一笔预览在途期间必须被互斥拦截
    const cardA = makeCard({ id: "c-race-a", name: "AAA", status: false, disable_open: true });
    const cardB = makeCard({ id: "c-race-b", name: "BBB", status: false, disable_open: true });
    vi.mocked(fetchWebAstroCards).mockResolvedValue({
      cards: [cardA, cardB],
      total_count: 2,
      filtered_count: 2,
      fetched_at_ms: Date.now(),
      cache_age_ms: 0,
      switch: makeSwitch(),
      unknown_card_ids: [],
    });

    let resolvePreviewA!: (v: WebAstroCardPreviewResponse) => void;
    vi.mocked(previewWebAstroCard).mockImplementationOnce(
      () =>
        new Promise((resolve) => {
          resolvePreviewA = resolve;
        })
    );

    render(<AstroCardsPage />);
    await screen.findByTestId("astro-card-c-race-a");

    fireEvent.click(screen.getByRole("switch", { name: "AAA-启用" }));
    fireEvent.click(screen.getByRole("switch", { name: "BBB-启用" }));
    expect(previewWebAstroCard).toHaveBeenCalledTimes(1);

    resolvePreviewA({
      card_id: "c-race-a",
      card_name: "AAA",
      kind: "control",
      changed: true,
      diff: [],
      warnings: [],
      risk_level: "L1",
      risk_flag_codes: [],
      risk_reasons: [],
      summary_bullets: ["启用 AAA"],
      immediate_exec_warning: null,
      cooldown_seconds: 0,
      requires_ack: false,
      requires_card_name: false,
      requires_immediate_exec_ack: false,
      allow_enable_live_blocked: false,
      is_l0_brake: false,
      preview_token: "tok-a.sig",
      token_issued_at_ms: Date.now(),
      token_expires_at_ms: Date.now() + 120_000,
      card: cardA,
    });
    expect(await screen.findByText(/变更确认 · AAA/)).toBeTruthy();
  });

  it("resolveDeleteActionState 全分支优先级校验", () => {
    const base = makeCard({ id: "c-1", delete_eligible: true, delete_block_reason: "" });
    const swOk = makeSwitch({ allow_delete_card: true, delete_effective: true, effective: true, dry_run_only: false });

    expect(resolveDeleteActionState(makeCard({ id: null }), swOk, false).enabled).toBe(false);
    expect(resolveDeleteActionState(base, swOk, true).enabled).toBe(false);
    expect(resolveDeleteActionState(makeCard({ has_unresolved_op: true }), swOk, false).tooltip).toContain("对账");
    expect(
      resolveDeleteActionState(
        makeCard({ delete_eligible: false, delete_block_reason: "卡片当前存在持仓，严禁删除" }),
        swOk,
        false
      )
    ).toMatchObject({ enabled: false, tooltip: "卡片当前存在持仓，严禁删除" });
    expect(resolveDeleteActionState(base, null, false).enabled).toBe(false);
    expect(
      resolveDeleteActionState(base, makeSwitch({ single_worker_ok: false, effective: false }), false).enabled
    ).toBe(false);
    expect(
      resolveDeleteActionState(base, makeSwitch({ allow_delete_card: false, delete_effective: false }), false)
    ).toMatchObject({ enabled: false, tooltip: "服务端未开启 WEB_ASTRO_ALLOW_DELETE_CARD" });
    expect(
      resolveDeleteActionState(
        base,
        makeSwitch({ effective: false, dry_run_only: true, allow_delete_card: true, delete_effective: false }),
        false
      )
    ).toMatchObject({ enabled: true, isDryRun: true, tooltip: "演练删除 (Dry-Run)" });
    expect(
      resolveDeleteActionState(
        base,
        makeSwitch({ effective: false, dry_run_only: false, allow_delete_card: true, reason: "运行时只读" }),
        false
      )
    ).toMatchObject({ enabled: false, tooltip: "运行时只读" });
    expect(resolveDeleteActionState(base, swOk, false)).toMatchObject({ enabled: true, isDryRun: false });
  });

  it("删卡确认弹窗：禁粘贴/禁拖放/5s 冷却/ack+卡名/阻断横幅与黄色警告", async () => {
    vi.useFakeTimers({ toFake: ["setInterval", "clearInterval", "performance", "Date"] });
    const card = makeCard({ id: "c-del", name: "SOL", status: false, disable_open: false });
    const deletePreview: WebAstroCardPreviewResponse = {
      card_id: "c-del",
      card_name: "SOL",
      kind: "delete",
      changed: true,
      diff: [
        {
          field: "card_lifecycle",
          astro_key: "id",
          label: "卡片生命周期",
          before: "已暂停 · 空仓（FF · binance→bybit）",
          after: "永久删除（不可逆）",
          raw_before: "c-del",
          raw_after: "__DELETED__",
          ratio_multiplier: null,
          unit: "",
          direction: "delete",
        },
      ],
      warnings: ["该卡总开关已关但「禁止开仓」未单独开启，请确认不再重新启用"],
      risk_level: "L3",
      risk_flag_codes: ["DELETE_PAUSED_EMPTY_CARD"],
      risk_reasons: ["永久删除 Astro 卡片属于 L3 不可逆操作"],
      summary_bullets: ["永久删除卡片「SOL」（ID: c-del）"],
      immediate_exec_warning: null,
      cooldown_seconds: 5,
      requires_ack: true,
      requires_card_name: true,
      requires_immediate_exec_ack: false,
      allow_enable_live_blocked: false,
      allow_delete_card_blocked: false,
      is_l0_brake: false,
      preview_token: "tok-del.sig",
      token_issued_at_ms: Date.now(),
      token_expires_at_ms: Date.now() + 120_000,
      card,
    };

    const { rerender } = render(
      <AstroCardConfirmModal open preview={deletePreview} onCancel={vi.fn()} onSuccess={vi.fn()} />
    );

    expect(screen.getByText(/永久删除卡片 · SOL/)).toBeTruthy();
    expect(screen.getByText("L3 不可逆")).toBeTruthy();
    expect(screen.getByText(/禁止开仓/)).toBeTruthy();
    expect(screen.getByRole("button", { name: /等待冷却/ })).toBeTruthy();

    const input = screen.getByLabelText("L3确认卡片名称") as HTMLInputElement;
    expect(input.getAttribute("autocomplete")).toBe("off");
    const pasteEv = new Event("paste", { bubbles: true, cancelable: true });
    input.dispatchEvent(pasteEv);
    expect(pasteEv.defaultPrevented).toBe(true);
    const dropEv = new Event("drop", { bubbles: true, cancelable: true });
    input.dispatchEvent(dropEv);
    expect(dropEv.defaultPrevented).toBe(true);

    // 走完 5s 冷却但缺 ack 与卡名，按钮仍禁用
    await act(async () => {
      vi.advanceTimersByTime(5500);
    });
    const submitBtn = screen.getByRole("button", { name: "永久删除卡片" }) as HTMLButtonElement;
    expect(submitBtn.disabled).toBe(true);

    fireEvent.click(screen.getByRole("checkbox"));
    expect(submitBtn.disabled).toBe(true);
    fireEvent.change(input, { target: { value: "SOL" } });
    expect(submitBtn.disabled).toBe(false);

    // 切换为 allow_delete_card_blocked=true 时展示阻断横幅且隐藏输入框、禁用提交
    rerender(
      <AstroCardConfirmModal
        open
        preview={{ ...deletePreview, allow_delete_card_blocked: true, preview_token: null, cooldown_seconds: 0 }}
        onCancel={vi.fn()}
        onSuccess={vi.fn()}
      />
    );
    expect(screen.getByText(/当前服务端策略阻断删卡提交/)).toBeTruthy();
    expect(screen.queryByLabelText("L3确认卡片名称")).toBeNull();
    expect((screen.getByRole("button", { name: "永久删除卡片" }) as HTMLButtonElement).disabled).toBe(true);
  });

  it("删卡端到端联动：网格右上角删卡清除 Store/置顶/详情抽屉，unknown 不乐观移除且对账确认后移除", async () => {
    const cardA = makeCard({ id: "c-del-a", name: "APT", status: false, disable_open: true, delete_eligible: true });
    const cardB = makeCard({ id: "c-keep-b", name: "ARB", status: true, disable_open: false, delete_eligible: false, delete_block_reason: "卡片尚未暂停" });
    window.localStorage.setItem("taoli1:astro-cards-pinned.v1", JSON.stringify(["c-del-a"]));

    vi.mocked(fetchWebAstroCards).mockResolvedValue({
      cards: [cardA, cardB],
      total_count: 2,
      filtered_count: 2,
      fetched_at_ms: Date.now(),
      cache_age_ms: 0,
      switch: makeSwitch({ allow_delete_card: true, delete_effective: true }),
      unknown_card_ids: [],
    });

    const delPreview: WebAstroCardPreviewResponse = {
      card_id: "c-del-a",
      card_name: "APT",
      kind: "delete",
      changed: true,
      diff: [
        {
          field: "card_lifecycle",
          astro_key: "id",
          label: "卡片生命周期",
          before: "已暂停 · 空仓（FF · binance→bybit）",
          after: "永久删除（不可逆）",
          raw_before: "c-del-a",
          raw_after: "__DELETED__",
          ratio_multiplier: null,
          unit: "",
          direction: "delete",
        },
      ],
      warnings: [],
      risk_level: "L3",
      risk_flag_codes: ["DELETE_PAUSED_EMPTY_CARD"],
      risk_reasons: ["永久删除不可逆"],
      summary_bullets: ["永久删除 APT"],
      immediate_exec_warning: null,
      cooldown_seconds: 0,
      requires_ack: true,
      requires_card_name: true,
      requires_immediate_exec_ack: false,
      allow_enable_live_blocked: false,
      allow_delete_card_blocked: false,
      is_l0_brake: false,
      preview_token: "tok-apt.sig",
      token_issued_at_ms: Date.now(),
      token_expires_at_ms: Date.now() + 120_000,
      card: cardA,
    };
    vi.mocked(previewWebAstroCard).mockResolvedValue(delPreview);

    // 首次提交遇 409 WRITE_OUTCOME_UNKNOWN → 绝不乐观移除，原地标未决
    vi.mocked(commitWebAstroCard).mockRejectedValueOnce(
      new AstroCardApiError("删卡结果未明", 409, { code: "WRITE_OUTCOME_UNKNOWN", opId: "op_del_unk" })
    );
    // 弹窗内点击对账 → confirmed, deleted=True → 移除卡片、清置顶
    vi.mocked(reconcileWebAstroOp).mockResolvedValueOnce({
      op_id: "op_del_unk",
      card_id: "c-del-a",
      status: "confirmed",
      message: "远端已删除",
      card: null,
      deleted: true,
    });

    render(<AstroCardsPage />);
    await screen.findByTestId("astro-card-c-del-a");

    // 不可删卡按钮置灰但不隐藏
    const disabledDelBtn = screen.getByRole("button", { name: "删除卡片 ARB" }) as HTMLButtonElement;
    expect(disabledDelBtn.disabled).toBe(true);

    // 打开详情抽屉验证危险区存在
    fireEvent.click(screen.getByRole("button", { name: "查看详情 APT" }));
    expect(await screen.findByTestId("astro-detail-danger-zone")).toBeTruthy();

    // 点击删除触发 preview
    fireEvent.click(screen.getByRole("button", { name: "删除卡片 APT" }));
    expect(await screen.findByText(/永久删除卡片 · APT/)).toBeTruthy();

    fireEvent.click(screen.getByRole("checkbox"));
    fireEvent.change(screen.getByLabelText("L3确认卡片名称"), { target: { value: "APT" } });
    const delConfirmBtns = screen.getAllByRole("button", { name: "永久删除卡片" });
    fireEvent.click(delConfirmBtns[delConfirmBtns.length - 1]);

    // 遇 409 WRITE_OUTCOME_UNKNOWN：卡片仍在 store 中，但被标记未决
    expect(await screen.findByRole("button", { name: "立即只读同步对账" })).toBeTruthy();
    expect(astroCardsStore.getSnapshot().cards.some((c) => c.id === "c-del-a")).toBe(true);
    expect(astroCardsStore.getSnapshot().unknownCardIds).toContain("c-del-a");

    // 刷新列表时后端返回仅剩 cardB
    vi.mocked(fetchWebAstroCards).mockResolvedValue({
      cards: [cardB],
      total_count: 1,
      filtered_count: 1,
      fetched_at_ms: Date.now(),
      cache_age_ms: 0,
      switch: makeSwitch({ allow_delete_card: true, delete_effective: true }),
      unknown_card_ids: [],
    });

    // 弹窗内点击同步对账 → 确认删除，联动移除卡片、清置顶、关闭详情抽屉
    fireEvent.click(screen.getByRole("button", { name: "立即只读同步对账" }));
    await waitFor(() => expect(astroCardsStore.getSnapshot().cards.some((c) => c.id === "c-del-a")).toBe(false));
    expect(JSON.parse(window.localStorage.getItem("taoli1:astro-cards-pinned.v1") || "[]")).toEqual([]);
    expect(screen.queryByTestId("astro-detail-danger-zone")).toBeNull();
  });

  it("AstroCardOpsDrawer 红标「删卡」、RECONCILE_INCONCLUSIVE 提示与未决列表空时引导", async () => {
    vi.mocked(fetchWebAstroOps).mockResolvedValue({
      ops: [
        {
          id: "op_del_1",
          idempotency_key: "idem_del_1",
          created_at_ms: Date.now(),
          updated_at_ms: Date.now(),
          source: "web",
          session_hash_prefix: "abcd1234",
          client_ip: "127.0.0.1",
          browser_label: "Chrome",
          card_id: "c-gone",
          card_name: "GONE",
          pair_type: "FF",
          kind: "delete",
          risk_level: "L3",
          risk_flag_codes: ["DELETE_PAUSED_EMPTY_CARD"],
          holding_at_write: false,
          diff: [{ label: "卡片生命周期", before: "已暂停", after: "永久删除" }],
          before_fp: "fp1",
          after_fp: "__DELETED__",
          status: "unknown",
          error_code: "WRITE_OUTCOME_UNKNOWN",
          message: "结果未明",
        },
      ],
      total_returned: 1,
    });
    vi.mocked(reconcileWebAstroOp).mockRejectedValueOnce(
      new AstroCardApiError("空列表", 409, { code: "RECONCILE_INCONCLUSIVE", opId: "op_del_1" })
    );

    const onDeleted = vi.fn();
    render(<AstroCardOpsDrawer open onClose={vi.fn()} onCardDeleted={onDeleted} />);
    expect(await screen.findByText("删卡")).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "同步对账" }));
    expect(await screen.findByText(/远端返回异常空列表/)).toBeTruthy();
    expect(onDeleted).not.toHaveBeenCalled();

    // 测试页面「未决」筛选为空但 unknownCardIds 非空时的引导横幅
    vi.mocked(fetchWebAstroCards).mockResolvedValue({
      cards: [makeCard({ id: "c-ok", name: "BTC", has_unresolved_op: false })],
      total_count: 1,
      filtered_count: 1,
      fetched_at_ms: Date.now(),
      cache_age_ms: 0,
      switch: makeSwitch(),
      unknown_card_ids: ["c-gone"],
    });
    render(<AstroCardsPage />);
    const unkPill = await screen.findByRole("button", { name: /未决 \(1\)/ });
    fireEvent.click(unkPill);
    expect(await screen.findByRole("button", { name: "打开审计抽屉对账" })).toBeTruthy();
  });

  it("列数/缩放联动持久化、独立覆写、脏 localStorage 容错与切表格隐藏控件", async () => {
    // 预写脏值验证回退默认
    window.localStorage.setItem("taoli1:astro-cards-cols.v1", "99");
    window.localStorage.setItem("taoli1:astro-cards-density.v1", "huge");
    Object.defineProperty(window, "innerWidth", { value: 1440, writable: true, configurable: true });

    vi.mocked(fetchWebAstroCards).mockResolvedValue({
      cards: [makeCard({ id: "c-1", name: "BTC" })],
      total_count: 1,
      filtered_count: 1,
      fetched_at_ms: Date.now(),
      cache_age_ms: 0,
      switch: makeSwitch(),
      unknown_card_ids: [],
    });

    render(<AstroCardsPage />);
    const grid = await screen.findByTestId("astro-cards-grid");
    expect(grid.getAttribute("data-cols")).toBe("auto");
    expect(grid.getAttribute("data-density")).toBe("normal");

    // 切 5 列 → 默认联动 compact
    fireEvent.click(screen.getByText("5列"));
    expect(grid.getAttribute("data-cols")).toBe("5");
    expect(grid.getAttribute("data-density")).toBe("compact");
    expect(window.localStorage.getItem("taoli1:astro-cards-cols.v1")).toBe("5");
    expect(window.localStorage.getItem("taoli1:astro-cards-density.v1")).toBe("compact");

    // 切 6 列 → 默认联动 dense
    fireEvent.click(screen.getByText("6列"));
    expect(grid.getAttribute("data-cols")).toBe("6");
    expect(grid.getAttribute("data-density")).toBe("dense");

    // 切 4 列 → 回退 normal
    fireEvent.click(screen.getByText("4列"));
    expect(grid.getAttribute("data-cols")).toBe("4");
    expect(grid.getAttribute("data-density")).toBe("normal");

    // 独立覆写缩放为 80% 超密（列数仍保持 4）
    const densitySelect = screen.getByRole("combobox", { name: "卡片缩放" });
    fireEvent.mouseDown(densitySelect);
    fireEvent.click(await screen.findByText("80% 超密"));
    expect(grid.getAttribute("data-cols")).toBe("4");
    expect(grid.getAttribute("data-density")).toBe("dense");
    expect(window.localStorage.getItem("taoli1:astro-cards-density.v1")).toBe("dense");

    // 切表格视图后隐藏列数/缩放控件，且主管控表格不放删卡按钮
    fireEvent.click(screen.getByText("表格"));
    expect(screen.queryByText("5列")).toBeNull();
    expect(screen.queryByRole("button", { name: /删除卡片/ })).toBeNull();
  });

  it("费率结算 <15m 单腿独立标橙 5 场景（FF 单腿 / SF 现货腿 / 单腿缺失 / 异周期双缺失 / 分隔符不着色）", async () => {
    const now = Date.now();
    const soonIso = new Date(now + 600_000).toISOString(); // 10m (<15m)
    const farIso = new Date(now + 7200_000).toISOString(); // 2h (>15m)

    const cards: WebAstroCard[] = [
      // 1. FF 仅 A 腿 <15m，B 腿 >15m
      makeCard({
        id: "f-ff",
        name: "FF1",
        type: "FF",
        next_funding_at_a: soonIso,
        next_funding_at_b: farIso,
        funding_interval_h_a: 1,
        funding_interval_h_b: 8,
        next_settlement_in_s: 600,
      }),
      // 2. SF 现货腿（A 腿永显 --，B 腿 <15m 标橙）
      makeCard({
        id: "f-sf",
        name: "SF1",
        type: "SF",
        next_funding_at_a: soonIso,
        next_funding_at_b: soonIso,
        funding_interval_h_a: null,
        funding_interval_h_b: 4,
        next_settlement_in_s: 600,
      }),
      // 3. 单腿 ISO 缺失（A 缺，B <15m）
      makeCard({
        id: "f-one-miss",
        name: "MISS1",
        type: "FF",
        next_funding_at_a: null,
        next_funding_at_b: soonIso,
        funding_interval_h_a: 8,
        funding_interval_h_b: 8,
        next_settlement_in_s: 600,
      }),
      // 4. 异周期双 ISO 缺失（1h vs 8h，禁止误用 next_settlement_in_s）
      makeCard({
        id: "f-diff-miss",
        name: "DIFF1",
        type: "FF",
        next_funding_at_a: null,
        next_funding_at_b: null,
        funding_interval_h_a: 1,
        funding_interval_h_b: 8,
        next_settlement_in_s: 300,
      }),
    ];

    vi.mocked(fetchWebAstroCards).mockResolvedValue({
      cards,
      total_count: cards.length,
      filtered_count: cards.length,
      fetched_at_ms: now,
      cache_age_ms: 0,
      switch: makeSwitch(),
      unknown_card_ids: [],
    });

    render(<AstroCardsPage />);
    await screen.findByTestId("astro-card-f-ff");

    const getLegSpans = (testId: string) => {
      const cardEl = screen.getByTestId(testId);
      const a = cardEl.querySelector('[data-testid="funding-countdown-a"]') as HTMLElement;
      const b = cardEl.querySelector('[data-testid="funding-countdown-b"]') as HTMLElement;
      const sep = a.nextElementSibling as HTMLElement;
      return { a, b, sep };
    };

    // 场景 1 & 5：FF 仅 A 腿标橙、B 腿无橙、分隔符常规色不加粗
    const s1 = getLegSpans("astro-card-f-ff");
    expect(s1.a.style.fontWeight).toBe("600");
    expect(s1.b.style.fontWeight).toBe("");
    expect(s1.sep.textContent).toBe(" / ");
    expect(s1.sep.style.fontWeight).toBe("");

    // 场景 2：SF A 腿显示 -- 不着色，B 腿标橙
    const s2 = getLegSpans("astro-card-f-sf");
    expect(s2.a.textContent).toBe("--");
    expect(s2.a.style.fontWeight).toBe("");
    expect(s2.b.style.fontWeight).toBe("600");

    // 场景 3：单腿缺失 A 显 -- 不着色，B 标橙
    const s3 = getLegSpans("astro-card-f-one-miss");
    expect(s3.a.textContent).toBe("--");
    expect(s3.a.style.fontWeight).toBe("");
    expect(s3.b.style.fontWeight).toBe("600");

    // 场景 4：异周期双缺失均显 -- 且都不标橙
    const s4 = getLegSpans("astro-card-f-diff-miss");
    expect(s4.a.textContent).toBe("--");
    expect(s4.b.textContent).toBe("--");
    expect(s4.a.style.fontWeight).toBe("");
    expect(s4.b.style.fontWeight).toBe("");
  });

  it("顶栏操作设置 Popover 同步服务端偏好，并支持删卡与三开关（网格+表格）免确认一键直切与安全阻断", async () => {
    const pausedCard = makeCard({
      id: "c-fast-del",
      name: "AEON-AEON",
      status: false,
      disable_open: true,
      disable_close: false,
      holding: false,
      delete_eligible: true,
    });
    const holdingCard = makeCard({
      id: "c-fast-tog",
      name: "SOL-SOL",
      status: true,
      disable_open: false,
      disable_close: false,
      holding: true,
      delete_eligible: false,
      delete_block_reason: "卡片尚未暂停",
    });

    const swDefault = makeSwitch({ confirm_delete: true, confirm_toggle: true });
    vi.mocked(fetchWebAstroCards).mockResolvedValue({
      cards: [pausedCard, holdingCard],
      total_count: 2,
      filtered_count: 2,
      fetched_at_ms: Date.now(),
      cache_age_ms: 0,
      switch: swDefault,
      unknown_card_ids: [],
    });

    vi.mocked(updateWebAstroPreferences)
      .mockResolvedValueOnce(makeSwitch({ confirm_delete: false, confirm_toggle: true }))
      .mockResolvedValueOnce(makeSwitch({ confirm_delete: false, confirm_toggle: false }));

    render(<AstroCardsPage />);
    await screen.findByTestId("astro-card-c-fast-del");

    // 1. 打开顶栏「操作设置」Popover 并依次关闭「删卡确认」与「三开关确认」
    fireEvent.click(screen.getByRole("button", { name: /操作设置/ }));
    const delPrefSwitch = await screen.findByRole("switch", { name: "删除卡片前需确认" });
    const togPrefSwitch = screen.getByRole("switch", { name: "启用/禁开/禁平前需确认" });
    expect(delPrefSwitch.getAttribute("aria-checked")).toBe("true");
    expect(togPrefSwitch.getAttribute("aria-checked")).toBe("true");

    fireEvent.click(delPrefSwitch);
    await waitFor(() =>
      expect(updateWebAstroPreferences).toHaveBeenCalledWith({ confirm_delete: false })
    );
    expect(await screen.findByRole("button", { name: /操作设置 · 删卡免确认/ })).toBeTruthy();

    fireEvent.click(togPrefSwitch);
    await waitFor(() =>
      expect(updateWebAstroPreferences).toHaveBeenCalledWith({ confirm_toggle: false })
    );
    expect(await screen.findByRole("button", { name: /操作设置 · 删卡\/三开关免确认/ })).toBeTruthy();

    // 2. 免确认直删：点 🗑️ 不弹确认框，直接 preview → commit 删除卡片
    const delPreviewNoConfirm: WebAstroCardPreviewResponse = {
      card_id: "c-fast-del",
      card_name: "AEON-AEON",
      kind: "delete",
      changed: true,
      diff: [
        {
          field: "card_lifecycle",
          astro_key: "id",
          label: "卡片生命周期",
          before: "已暂停 · 空仓",
          after: "永久删除（不可逆）",
          raw_before: "c-fast-del",
          raw_after: "__DELETED__",
          ratio_multiplier: null,
          unit: "",
          direction: "delete",
        },
      ],
      warnings: [],
      risk_level: "L3",
      risk_flag_codes: ["DELETE_PAUSED_EMPTY_CARD"],
      risk_reasons: [],
      summary_bullets: [],
      immediate_exec_warning: null,
      cooldown_seconds: 0,
      requires_ack: false,
      requires_card_name: false,
      requires_immediate_exec_ack: false,
      allow_enable_live_blocked: false,
      allow_delete_card_blocked: false,
      is_l0_brake: false,
      preview_token: "tok-fast-del.sig",
      token_issued_at_ms: Date.now(),
      token_expires_at_ms: Date.now() + 120_000,
      card: pausedCard,
    };
    vi.mocked(previewWebAstroCard).mockResolvedValueOnce(delPreviewNoConfirm);
    vi.mocked(commitWebAstroCard).mockResolvedValueOnce({
      ok: true,
      replayed: false,
      op_id: "op_fast_del_1",
      status: "confirmed",
      warning: null,
      card: null,
      deleted: true,
      deleted_card_id: "c-fast-del",
    });
    vi.mocked(fetchWebAstroCards).mockResolvedValue({
      cards: [holdingCard],
      total_count: 1,
      filtered_count: 1,
      fetched_at_ms: Date.now(),
      cache_age_ms: 0,
      switch: makeSwitch({ confirm_delete: false, confirm_toggle: false }),
      unknown_card_ids: [],
    });

    fireEvent.click(screen.getByRole("button", { name: "删除卡片 AEON-AEON" }));
    await waitFor(() =>
      expect(commitWebAstroCard).toHaveBeenCalledWith(
        "c-fast-del",
        expect.objectContaining({
          kind: "delete",
          preview_token: "tok-fast-del.sig",
        })
      )
    );
    expect(screen.queryByText(/永久删除卡片 · AEON-AEON/)).toBeNull();
    await waitFor(() =>
      expect(astroCardsStore.getSnapshot().cards.some((c) => c.id === "c-fast-del")).toBe(false)
    );

    // 3. 网格视图免确认直切：L0 禁开直接 commit（无 Popconfirm 气泡）
    const holdingDisabledOpen = { ...holdingCard, disable_open: true, state: "open_disabled" as const };
    vi.mocked(commitWebAstroCard).mockResolvedValueOnce({
      ok: true,
      replayed: false,
      op_id: "op_l0_fast_1",
      status: "confirmed",
      warning: null,
      card: holdingDisabledOpen,
    });
    fireEvent.click(screen.getByRole("switch", { name: "SOL-SOL-禁开" }));
    await waitFor(() =>
      expect(commitWebAstroCard).toHaveBeenCalledWith(
        "c-fast-tog",
        expect.objectContaining({
          kind: "control",
          toggle: { field: "disableOpen", value: true },
          expected_value: false,
        })
      )
    );

    // 4. 网格视图免确认直切：非 L0（开启禁平）直接 preview → commit（无确认弹窗）
    const holdingDisabledClose = { ...holdingDisabledOpen, disable_close: true };
    vi.mocked(previewWebAstroCard).mockResolvedValueOnce({
      card_id: "c-fast-tog",
      card_name: "SOL-SOL",
      kind: "control",
      changed: true,
      diff: [
        {
          field: "disableClose",
          astro_key: "disableClose",
          label: "禁止平仓",
          before: "关闭",
          after: "开启",
          raw_before: "false",
          raw_after: "true",
          ratio_multiplier: null,
          unit: "",
          direction: "loosen",
        },
      ],
      warnings: [],
      risk_level: "L3",
      risk_flag_codes: ["HOLDING_DISABLE_CLOSE"],
      risk_reasons: [],
      summary_bullets: [],
      immediate_exec_warning: null,
      cooldown_seconds: 0,
      requires_ack: false,
      requires_card_name: false,
      requires_immediate_exec_ack: false,
      allow_enable_live_blocked: false,
      is_l0_brake: false,
      preview_token: "tok-ctrl-fast.sig",
      token_issued_at_ms: Date.now(),
      token_expires_at_ms: Date.now() + 120_000,
      card: holdingDisabledOpen,
    });
    vi.mocked(commitWebAstroCard).mockResolvedValueOnce({
      ok: true,
      replayed: false,
      op_id: "op_ctrl_fast_2",
      status: "confirmed",
      warning: null,
      card: holdingDisabledClose,
    });

    fireEvent.click(screen.getByRole("switch", { name: "SOL-SOL-禁平" }));
    await waitFor(() =>
      expect(commitWebAstroCard).toHaveBeenCalledWith(
        "c-fast-tog",
        expect.objectContaining({
          kind: "control",
          preview_token: "tok-ctrl-fast.sig",
          toggle: { field: "disableClose", value: true },
        })
      )
    );
    expect(screen.queryByText(/变更确认 · SOL-SOL/)).toBeNull();

    // 5. 切到表格视图，验证 allow_enable_live_blocked 时绝不调 commit，且 WRITE_OUTCOME_UNKNOWN 原地标未决
    fireEvent.click(screen.getByText("表格"));
    const commitCallsBefore = vi.mocked(commitWebAstroCard).mock.calls.length;
    vi.mocked(previewWebAstroCard).mockResolvedValueOnce({
      card_id: "c-fast-tog",
      card_name: "SOL-SOL",
      kind: "control",
      changed: true,
      diff: [
        {
          field: "disableOpen",
          astro_key: "disableOpen",
          label: "禁止开仓",
          before: "开启",
          after: "关闭",
          raw_before: "true",
          raw_after: "false",
          ratio_multiplier: null,
          unit: "",
          direction: "loosen",
        },
      ],
      warnings: [],
      risk_level: "L3",
      risk_flag_codes: ["ENTER_LIVE_OPEN", "ENABLE_LIVE_BLOCKED"],
      risk_reasons: ["未开启 WEB_ASTRO_ALLOW_ENABLE_LIVE"],
      summary_bullets: [],
      immediate_exec_warning: null,
      cooldown_seconds: 0,
      requires_ack: false,
      requires_card_name: false,
      requires_immediate_exec_ack: false,
      allow_enable_live_blocked: true,
      is_l0_brake: false,
      preview_token: "tok-blocked.sig",
      token_issued_at_ms: Date.now(),
      token_expires_at_ms: Date.now() + 120_000,
      card: holdingDisabledClose,
    });
    fireEvent.click(screen.getByRole("switch", { name: "SOL-SOL-禁开" }));
    await waitFor(() => expect(previewWebAstroCard).toHaveBeenCalledTimes(3));
    expect(vi.mocked(commitWebAstroCard).mock.calls.length).toBe(commitCallsBefore);

    // 表格视图直切遇 WRITE_OUTCOME_UNKNOWN → 同步标未决
    vi.mocked(previewWebAstroCard).mockResolvedValueOnce({
      card_id: "c-fast-tog",
      card_name: "SOL-SOL",
      kind: "control",
      changed: true,
      diff: [
        {
          field: "disableClose",
          astro_key: "disableClose",
          label: "禁止平仓",
          before: "开启",
          after: "关闭",
          raw_before: "true",
          raw_after: "false",
          ratio_multiplier: null,
          unit: "",
          direction: "tighten",
        },
      ],
      warnings: [],
      risk_level: "L1",
      risk_flag_codes: [],
      risk_reasons: [],
      summary_bullets: [],
      immediate_exec_warning: null,
      cooldown_seconds: 0,
      requires_ack: false,
      requires_card_name: false,
      requires_immediate_exec_ack: false,
      allow_enable_live_blocked: false,
      is_l0_brake: false,
      preview_token: "tok-tbl-unk.sig",
      token_issued_at_ms: Date.now(),
      token_expires_at_ms: Date.now() + 120_000,
      card: holdingDisabledClose,
    });
    vi.mocked(commitWebAstroCard).mockRejectedValueOnce(
      new AstroCardApiError("写结果未明", 409, { code: "WRITE_OUTCOME_UNKNOWN", opId: "op_tbl_unk_1" })
    );
    fireEvent.click(screen.getByRole("switch", { name: "SOL-SOL-禁平" }));
    await waitFor(() =>
      expect(astroCardsStore.getSnapshot().unknownCardIds).toContain("c-fast-tog")
    );
  });

  it("需确认模式下删卡弹窗无冷却、无勾选、无卡名输入框，可直接点击提交", async () => {
    const card = makeCard({ id: "c-del-lite", name: "AEON-AEON", status: false, disable_open: true, delete_eligible: true });
    const delPreviewLite: WebAstroCardPreviewResponse = {
      card_id: "c-del-lite",
      card_name: "AEON-AEON",
      kind: "delete",
      changed: true,
      diff: [
        {
          field: "card_lifecycle",
          astro_key: "id",
          label: "卡片生命周期",
          before: "已暂停 · 空仓",
          after: "永久删除（不可逆）",
          raw_before: "c-del-lite",
          raw_after: "__DELETED__",
          ratio_multiplier: null,
          unit: "",
          direction: "delete",
        },
      ],
      warnings: [],
      risk_level: "L3",
      risk_flag_codes: ["DELETE_PAUSED_EMPTY_CARD"],
      risk_reasons: ["永久删除 Astro 卡片属于 L3 不可逆操作"],
      summary_bullets: ["永久删除卡片「AEON-AEON」"],
      immediate_exec_warning: null,
      cooldown_seconds: 0,
      requires_ack: false,
      requires_card_name: false,
      requires_immediate_exec_ack: false,
      allow_enable_live_blocked: false,
      allow_delete_card_blocked: false,
      is_l0_brake: false,
      preview_token: "tok-lite.sig",
      token_issued_at_ms: Date.now(),
      token_expires_at_ms: Date.now() + 120_000,
      card,
    };

    const onSuccess = vi.fn();
    vi.mocked(commitWebAstroCard).mockResolvedValueOnce({
      ok: true,
      replayed: false,
      op_id: "op_lite_del",
      status: "confirmed",
      warning: null,
      card: null,
      deleted: true,
      deleted_card_id: "c-del-lite",
    });

    render(<AstroCardConfirmModal open preview={delPreviewLite} onCancel={vi.fn()} onSuccess={onSuccess} />);
    expect(screen.queryByRole("button", { name: /等待冷却/ })).toBeNull();
    expect(screen.queryByRole("checkbox")).toBeNull();
    expect(screen.queryByLabelText("L3确认卡片名称")).toBeNull();

    const btn = screen.getByRole("button", { name: "永久删除卡片" }) as HTMLButtonElement;
    expect(btn.disabled).toBe(false);
    fireEvent.click(btn);

    await waitFor(() =>
      expect(commitWebAstroCard).toHaveBeenCalledWith(
        "c-del-lite",
        expect.objectContaining({
          kind: "delete",
          preview_token: "tok-lite.sig",
          confirm_ack: false,
        })
      )
    );
    expect(onSuccess).toHaveBeenCalledTimes(1);
  });

  it("store 在途轮询乱序回包不得覆写刚修改的操作确认偏好（switchMutationSeq 保护）", async () => {
    let resolveFetch!: (val: Awaited<ReturnType<typeof fetchWebAstroCards>>) => void;
    vi.mocked(fetchWebAstroCards).mockImplementationOnce(
      () =>
        new Promise((resolve) => {
          resolveFetch = resolve;
        })
    );

    const refreshPromise = astroCardsStore.refresh({ force: true });
    // 在旧轮询尚未回包前，用户更新了操作偏好并写入新 switchStatus
    const updatedSw = makeSwitch({ confirm_delete: false, confirm_toggle: false });
    astroCardsStore.setSwitchStatus(updatedSw);

    // 先发后至的旧轮询携带旧偏好（confirm_delete=true, confirm_toggle=true）回包
    resolveFetch({
      cards: [makeCard({ id: "c-seq-1", name: "BTC" })],
      total_count: 1,
      filtered_count: 1,
      fetched_at_ms: Date.now(),
      cache_age_ms: 0,
      switch: makeSwitch({ confirm_delete: true, confirm_toggle: true }),
      unknown_card_ids: [],
    });
    await refreshPromise;

    const snap = astroCardsStore.getSnapshot();
    expect(snap.cards.length).toBe(1);
    expect(snap.switchStatus?.confirm_delete).toBe(false);
    expect(snap.switchStatus?.confirm_toggle).toBe(false);
  });

  it("卡名同名折叠与异名双列、四类徽章（FF/SF/FR/SR）与现货腿识别边界校验", () => {
    expect(formatCardDisplayTitle({ name: "XDP-XDP" })).toBe("XDP");
    expect(formatCardDisplayTitle({ name: "AEON-AEON" })).toBe("AEON");
    expect(formatCardDisplayTitle({ name: "aeon - AEON" })).toBe("aeon");
    expect(formatCardDisplayTitle({ name: "USD-C-USD-C" })).toBe("USD-C");
    expect(formatCardDisplayTitle({ name: "OAI-OPENAI" })).toBe("OAI-OPENAI");
    expect(formatCardDisplayTitle({ name: "1000PEPE-PEPE" })).toBe("1000PEPE-PEPE");
    expect(formatCardDisplayTitle({ name: "BTC" })).toBe("BTC");
    expect(formatCardDisplayTitle({ name: "" })).toBe("(未命名)");

    expect(cardTypeMeta("FF")).toMatchObject({ code: "FF", cssMod: "ff" });
    expect(cardTypeMeta("SF")).toMatchObject({ code: "SF", cssMod: "sf" });
    expect(cardTypeMeta("FR")).toMatchObject({ code: "FR", cssMod: "fr" });
    expect(cardTypeMeta("SR")).toMatchObject({ code: "SR", cssMod: "sr" });

    expect(isSpotBuyLeg("SF")).toBe(true);
    expect(isSpotBuyLeg("SR")).toBe(true);
    expect(isSpotBuyLeg("FF")).toBe(false);
    expect(isSpotBuyLeg("FR")).toBe(false);
    expect(isSpotSellLeg("FS")).toBe(true);
    expect(isSpotSellLeg("SR")).toBe(false);

    // SR 跳一屏研判时买腿必须识别为 spot
    const srUrl = buildTriageUrlForCard(makeCard({ type: "SR", buy_ex: "binance", sell_ex: "gc-bybit" }));
    expect(srUrl).toContain("pair_type=SR");
    expect(srUrl).toContain("buy_market_type=spot");
    expect(srUrl).toContain("sell_market_type=future");
  });

  it("默认最新新增优先不按字母排、置顶高亮与轻分组线、FF/SF/FR/SR 徽章及 SR 现货腿与同名折叠展示", async () => {
    const now = Date.now();
    const soonIso = new Date(now + 600_000).toISOString();
    const cards: WebAstroCard[] = [
      makeCard({ id: "c-zro", name: "ZRO-ZRO", type: "FF", upstream_order: 0 }),
      makeCard({
        id: "c-sr",
        name: "SPCX-SPCX",
        type: "SR",
        buy_ex: "binance",
        sell_ex: "gc-bybit",
        upstream_order: 1,
        next_funding_at_a: soonIso,
        next_funding_at_b: soonIso,
      }),
      makeCard({ id: "c-diff", name: "OAI-OPENAI", type: "FR", upstream_order: 2 }),
      makeCard({ id: "c-aeon", name: "AEON-AEON", type: "SF", upstream_order: 3 }),
    ];

    vi.mocked(fetchWebAstroCards).mockResolvedValue({
      cards,
      total_count: cards.length,
      filtered_count: cards.length,
      fetched_at_ms: now,
      cache_age_ms: 0,
      switch: makeSwitch(),
      unknown_card_ids: [],
    });

    render(<AstroCardsPage />);
    await screen.findByTestId("astro-card-c-zro");

    // 1. 默认顺序严格保持最新新增在前（ZRO 在 AEON 之前，绝不按字母排）
    const initialOrder = screen.getAllByTestId(/^astro-card-/).map((el) => el.getAttribute("data-testid"));
    expect(initialOrder).toEqual([
      "astro-card-c-zro",
      "astro-card-c-sr",
      "astro-card-c-diff",
      "astro-card-c-aeon",
    ]);
    expect(screen.queryByTestId("astro-section-pinned")).toBeNull();

    // 2. 同名折叠与异名双列验证，且标的名与类型徽章位于独立全宽标题行（不与状态/操作按钮同排抢宽）
    expect(screen.getByRole("button", { name: "ZRO" })).toBeTruthy();
    expect(screen.getByRole("button", { name: "SPCX" })).toBeTruthy();
    expect(screen.getByRole("button", { name: "OAI-OPENAI" })).toBeTruthy();
    expect(screen.getByRole("button", { name: "AEON" })).toBeTruthy();
    expect(screen.queryByText("ZRO-ZRO")).toBeNull();
    expect(screen.queryByText("AEON-AEON")).toBeNull();
    const zroTitleRow = screen.getByTestId("astro-title-row-c-zro");
    expect(zroTitleRow.textContent).toContain("FF");
    expect(zroTitleRow.textContent).toContain("ZRO");
    expect(zroTitleRow.querySelector('[aria-label^="置顶 "]')).toBeNull();

    // 3. 四类实心文字徽章与 SR 现货买腿倒计时校验
    expect(screen.getByTestId("astro-type-badge-c-zro").textContent).toBe("FF");
    expect(screen.getByTestId("astro-type-badge-c-sr").textContent).toBe("SR");
    expect(screen.getByTestId("astro-type-badge-c-diff").textContent).toBe("FR");
    expect(screen.getByTestId("astro-type-badge-c-aeon").textContent).toBe("SF");
    const srCardEl = screen.getByTestId("astro-card-c-sr");
    expect(srCardEl.querySelector('[data-testid="funding-countdown-a"]')?.textContent).toBe("--");
    expect(srCardEl.querySelector(".astro-ex-pill--spot")?.textContent).toBe("binance");

    // 4. 置顶 AEON 后出现置顶卡样式、置顶徽标与轻分组线，且 ZRO 紧跟在置顶下第一位
    fireEvent.click(screen.getByRole("button", { name: "置顶 AEON-AEON" }));
    expect(screen.getByTestId("astro-section-pinned").textContent).toContain("已置顶 (1)");
    expect(screen.getByTestId("astro-section-rest").textContent).toContain("全部卡片 (3)");
    const pinnedCardEl = screen.getByTestId("astro-card-c-aeon");
    expect(pinnedCardEl.className).toContain("astro-native-card--pinned");
    expect(pinnedCardEl.getAttribute("data-pinned")).toBe("true");
    const afterPinOrder = screen.getAllByTestId(/^astro-card-/).map((el) => el.getAttribute("data-testid"));
    expect(afterPinOrder).toEqual([
      "astro-card-c-aeon",
      "astro-card-c-zro",
      "astro-card-c-sr",
      "astro-card-c-diff",
    ]);

    // 5. 单卡更新不含 upstream_order 时保留原顺位，不会导致卡片乱跳
    act(() => {
      astroCardsStore.replaceCard({ ...cards[0], upstream_order: null, max_trade_usdt: 2500 });
    });
    const afterReplaceOrder = screen.getAllByTestId(/^astro-card-/).map((el) => el.getAttribute("data-testid"));
    expect(afterReplaceOrder).toEqual(afterPinOrder);
    expect(astroCardsStore.getSnapshot().cards.find((c) => c.id === "c-zro")?.upstream_order).toBe(0);

    // 6. 顶栏类型筛选支持 SR
    const typeSelect = screen.getByRole("combobox", { name: "卡片类型筛选" });
    fireEvent.mouseDown(typeSelect);
    fireEvent.click(await screen.findByTitle("SR"));
    expect(screen.getAllByTestId(/^astro-card-/).map((el) => el.getAttribute("data-testid"))).toEqual([
      "astro-card-c-sr",
    ]);
  });

  it("红队回归：三主题由 AntD token 同步推导无 DOM 滞后，置顶危险卡同时保留危险态类且不被置顶覆盖", async () => {
    const dangerPinnedCard = makeCard({
      id: "c-pin-danger",
      name: "XDP-XDP",
      type: "FR",
      leg_imbalance: true,
      holding: true,
    });
    window.localStorage.setItem("taoli1:astro-cards-pinned.v1", JSON.stringify(["c-pin-danger"]));
    vi.mocked(fetchWebAstroCards).mockResolvedValue({
      cards: [dangerPinnedCard],
      total_count: 1,
      filtered_count: 1,
      fetched_at_ms: Date.now(),
      cache_age_ms: 0,
      switch: makeSwitch(),
      unknown_card_ids: [],
    });

    // 即使 document.documentElement 残留旧 taoli-theme-dark，切回 quiet/standard 时仍应立即同步生效
    document.documentElement.classList.add("taoli-theme-dark");
    try {
      const { rerender } = render(
        <ConfigProvider
          theme={{
            algorithm: antdTheme.darkAlgorithm,
            token: { colorBgContainer: "#111a2e", colorPrimary: "#10b981" },
          }}
        >
          <AstroCardsPage />
        </ConfigProvider>
      );
      const grid = await screen.findByTestId("astro-cards-grid");
      expect(grid.getAttribute("data-theme")).toBe("dark");
      const cardEl = screen.getByTestId("astro-card-c-pin-danger");
      expect(cardEl.className).toContain("astro-native-card--pinned");
      expect(cardEl.className).toContain("astro-native-card--danger");

      // 同步切换为 quiet 主题（此时 DOM 仍残留旧 dark class）
      rerender(
        <ConfigProvider
          theme={{
            token: { colorBgContainer: "#f7f8f7", colorPrimary: "#586b66" },
          }}
        >
          <AstroCardsPage />
        </ConfigProvider>
      );
      expect(screen.getByTestId("astro-cards-grid").getAttribute("data-theme")).toBe("quiet");

      // 同步切换回 standard 晴空鲜亮主题
      rerender(
        <ConfigProvider
          theme={{
            token: { colorBgContainer: "#ffffff", colorPrimary: "#0f766e" },
          }}
        >
          <AstroCardsPage />
        </ConfigProvider>
      );
      expect(screen.getByTestId("astro-cards-grid").getAttribute("data-theme")).toBe("light");
    } finally {
      document.documentElement.classList.remove("taoli-theme-dark");
    }
  });

  it("轮询提速至默认 2s/5s/2s，支持顶栏一键切换 1s/2s 并持久化，静默轮询不闪烁刷新按钮", async () => {
    vi.useFakeTimers();
    const makeResp = (spread: number) => ({
      cards: [makeCard({ id: "c-fast", name: "BTC", open_spread_now: spread })],
      total_count: 1,
      filtered_count: 1,
      fetched_at_ms: Date.now(),
      cache_age_ms: 2000,
      switch: makeSwitch(),
      unknown_card_ids: [],
    });

    vi.mocked(fetchWebAstroCards).mockResolvedValue(makeResp(0.5));

    const { unmount } = render(<AstroCardsPage />);
    await act(async () => {
      await Promise.resolve();
    });
    expect(fetchWebAstroCards).toHaveBeenCalledTimes(1);
    expect(astroCardsStore.getSnapshot().pollMode).toBe("2s");

    // 1.5s 时未到达 2s 轮询周期
    await act(async () => {
      await vi.advanceTimersByTimeAsync(1_500);
    });
    expect(fetchWebAstroCards).toHaveBeenCalledTimes(1);

    // 2s 到点触发静默轮询，且在途期间不触发 refreshing（避免刷新按钮每 2s 闪烁）
    let resolveSilent!: (val: ReturnType<typeof makeResp>) => void;
    vi.mocked(fetchWebAstroCards).mockImplementationOnce(
      () =>
        new Promise((resolve) => {
          resolveSilent = resolve;
        })
    );
    await act(async () => {
      await vi.advanceTimersByTimeAsync(500);
    });
    expect(fetchWebAstroCards).toHaveBeenCalledTimes(2);
    expect(astroCardsStore.getSnapshot().refreshing).toBe(false);

    await act(async () => {
      resolveSilent(makeResp(0.8));
      await Promise.resolve();
    });
    expect(astroCardsStore.getSnapshot().cards[0].open_spread_now).toBe(0.8);

    // 窗口失焦后平滑降频至 5s（2s 不触发，5s 触发）
    vi.mocked(fetchWebAstroCards).mockResolvedValue(makeResp(0.9));
    fireEvent(window, new Event("blur"));
    await act(async () => {
      await vi.advanceTimersByTimeAsync(2_500);
    });
    expect(fetchWebAstroCards).toHaveBeenCalledTimes(2);
    await act(async () => {
      await vi.advanceTimersByTimeAsync(2_500);
    });
    expect(fetchWebAstroCards).toHaveBeenCalledTimes(3);

    // 切回聚焦并超过 2s 立刻触发 focus catch-up
    await act(async () => {
      await vi.advanceTimersByTimeAsync(2_100);
    });
    expect(fetchWebAstroCards).toHaveBeenCalledTimes(3);
    await act(async () => {
      fireEvent(window, new Event("focus"));
      await Promise.resolve();
    });
    expect(fetchWebAstroCards).toHaveBeenCalledTimes(4);

    // 顶栏切换至 1s 档位并写入 localStorage，按 1s 周期轮询
    const oneSecOption = screen.getByText("1s");
    fireEvent.click(oneSecOption);
    expect(astroCardsStore.getSnapshot().pollMode).toBe("1s");
    expect(window.localStorage.getItem(ASTRO_CARDS_POLL_STORAGE_KEY)).toBe("1s");

    await act(async () => {
      await vi.advanceTimersByTimeAsync(1_000);
    });
    expect(fetchWebAstroCards).toHaveBeenCalledTimes(5);
    await act(async () => {
      await vi.advanceTimersByTimeAsync(1_000);
    });
    expect(fetchWebAstroCards).toHaveBeenCalledTimes(6);

    // 卸载重挂应从 localStorage 自动恢复 1s 档位
    unmount();
    astroCardsStore.resetForTest();
    render(<AstroCardsPage />);
    await act(async () => {
      await Promise.resolve();
    });
    expect(astroCardsStore.getSnapshot().pollMode).toBe("1s");
    expect(fetchWebAstroCards).toHaveBeenCalledTimes(7);
    await act(async () => {
      await vi.advanceTimersByTimeAsync(1_000);
    });
    expect(fetchWebAstroCards).toHaveBeenCalledTimes(8);
  });

  it("网格卡片与表格合并单行展示实时费率/周期/上限（4h蓝/1h红/逼近上限红），详情抽屉保留完整上下限", async () => {
    vi.mocked(fetchWebAstroCards).mockResolvedValue({
      cards: [
        makeCard({
          id: "c-ff-cap",
          name: "INIT",
          type: "FF",
          funding_diff_pct: -1.005,
          funding_rate_a: 0.005,
          funding_rate_b: -1,
          funding_interval_h_a: 4,
          funding_interval_h_b: 1,
          funding_cap_pct_a: 0.005,
          funding_floor_pct_a: -0.005,
          funding_cap_pct_b: 1,
          funding_floor_pct_b: -1,
        }),
        makeCard({
          id: "c-sf-cap",
          name: "ETH",
          type: "SF",
          funding_diff_pct: 0.05,
          funding_rate_a: 0,
          funding_rate_b: -0.47,
          funding_interval_h_a: null,
          funding_interval_h_b: 4,
          funding_cap_pct_a: null,
          funding_floor_pct_a: null,
          funding_cap_pct_b: 0.75,
          funding_floor_pct_b: -0.5,
        }),
      ],
      total_count: 2,
      filtered_count: 2,
      fetched_at_ms: Date.now(),
      cache_age_ms: 500,
      switch: makeSwitch(),
      unknown_card_ids: [],
    });

    render(<AstroCardsPage />);
    const ffCard = await screen.findByTestId("astro-card-c-ff-cap");
    // 原独立「费率上限:」行已合并入「实时费率:」
    expect(within(ffCard).queryByText("费率上限:")).toBeNull();
    const capA = within(ffCard).getByTestId("funding-cap-a");
    const capB = within(ffCard).getByTestId("funding-cap-b");
    expect(capA.textContent).toBe("0.005");
    expect(capB.textContent).toBe("1");
    expect(capA.style.fontWeight).toBe("600");
    expect(capB.style.fontWeight).toBe("600");
    expect(within(ffCard).getByText("4h").style.fontWeight).toBe("700");
    expect(within(ffCard).getByText("1h").style.fontWeight).toBe("700");
    expect(within(ffCard).getByText("-1.005").parentElement?.textContent).toContain("0.005/4h/0.005|-1/1h/1");
    expect(within(ffCard).getByText("-1.005").parentElement?.getAttribute("title")).toContain("±0.005%");

    const sfCard = screen.getByTestId("astro-card-c-sf-cap");
    expect(within(sfCard).getByTestId("funding-cap-a").textContent).toBe("--");
    // 非对称上下限（-0.5% ~ +0.75%），当前费率 -0.47% <= -0.5% * 0.92，取负侧 0.5 并高亮
    const sfCapB = within(sfCard).getByTestId("funding-cap-b");
    expect(sfCapB.textContent).toBe("0.5");
    expect(sfCapB.style.fontWeight).toBe("600");

    // 打开详情抽屉确认保留完整双腿上限与逼近上限红标
    fireEvent.click(screen.getByRole("button", { name: "查看详情 INIT" }));
    expect(await screen.findByText("费率上限 (A / B)")).toBeTruthy();
    expect(screen.getByText("逼近上限")).toBeTruthy();

    // 切换表格视图确认展示合并单行格式且无独立「上限：」行
    fireEvent.click(screen.getByText("表格"));
    expect(await screen.findByText("-1.005")).toBeTruthy();
    expect(screen.queryByText(/^上限：/)).toBeNull();
  });

  it("Astro 卡片网格、表格与详情抽屉渲染 2m 去噪上标与稳态/缓冲单行（严格 <=16 字符）", async () => {
    const baseRat = {
      status: "ok" as const,
      basis: "open_entry" as const,
      funding_regime: "HEADWIND",
      projected_funding_rate_a: -0.25,
      projected_funding_rate_b: -0.1,
      steady_funding_rate_a: -0.24,
      steady_funding_rate_b: -0.1,
      projected_net_hourly_pct: -0.22,
      steady_net_hourly_pct: -0.24,
      funding_drift_warning: true,
      next_settlement_net_cf_pct: -0.24,
      next_settlement_minutes: 25,
      open_spread_pct: 2.2,
      close_spread_pct: 2.6,
      target_close_pct: null,
      book_width_pct: 0.4,
      round_trip_fee_pct: 0.2,
      net_tradable_spread_pct: 1.8,
      holding_unrealized_loss: false,
      locked_open_net_spread_pct: null,
      index_diff_pct: 0.1,
      index_divergence_dir: "none",
      pure_contract_net_spread_pct: null,
      runway_hours: 11.0,
      runway_capped: false,
      runway_settlements: 11,
      runway_pure_hours: null,
      runway_pure_capped: false,
      includes_interval_switch: false,
      interval_switch_note: "",
      verdict_code: "BUFFER_MODERATE",
      verdict_label: "缓冲一般",
      verdict_tone: "orange",
    };

    // 验证全场景紧凑文案均 <= 16 字符（含两位数小时、小数小时、72h+ 封顶与极端 -10.00%/h）
    const variants = [
      makeCard({ rationality: { ...baseRat, verdict_code: "DOUBLE_POSITIVE", verdict_tone: "green", steady_net_hourly_pct: 0.08 } }),
      makeCard({ rationality: { ...baseRat, verdict_code: "BUFFER_MODERATE", verdict_tone: "orange", runway_hours: 11 } }),
      makeCard({ rationality: { ...baseRat, funding_regime: "TURNING_HEADWIND", steady_net_hourly_pct: -0.18, runway_hours: 5 } }),
      makeCard({ rationality: { ...baseRat, funding_regime: "TURNING_HEADWIND", steady_net_hourly_pct: -10.0, runway_hours: 72, runway_capped: true } }),
      makeCard({ rationality: { ...baseRat, verdict_code: "BREAKEVEN_FIRST_SETTLE", verdict_tone: "red", steady_net_hourly_pct: -0.35 } }),
      makeCard({ rationality: { ...baseRat, index_divergence_dir: "positive", pure_contract_net_spread_pct: -0.2, runway_hours: 8, steady_net_hourly_pct: -0.2 } }),
      makeCard({ rationality: { ...baseRat, index_divergence_dir: "positive", pure_contract_net_spread_pct: -0.2, runway_hours: 12, steady_net_hourly_pct: -0.2 } }),
      makeCard({ rationality: { ...baseRat, index_divergence_dir: "positive", pure_contract_net_spread_pct: -0.2, runway_hours: 0.5, steady_net_hourly_pct: -0.2 } }),
      makeCard({ rationality: { ...baseRat, index_divergence_dir: "positive", pure_contract_net_spread_pct: -0.2, runway_hours: 72, runway_capped: true, steady_net_hourly_pct: -0.2 } }),
      makeCard({ rationality: { ...baseRat, index_divergence_dir: "positive", pure_contract_net_spread_pct: -0.2, runway_hours: 72, runway_capped: true, steady_net_hourly_pct: -10.0 } }),
      makeCard({ holding: true, rationality: { ...baseRat, basis: "holding_close", runway_hours: 6, holding_unrealized_loss: true } }),
      makeCard({ holding: true, rationality: { ...baseRat, basis: "holding_close", runway_hours: 72, runway_capped: true, steady_net_hourly_pct: -10.0, holding_unrealized_loss: true } }),
      makeCard({ holding: true, rationality: { ...baseRat, basis: "holding_close", verdict_code: "TARGET_CLOSE_REACHED", verdict_tone: "red" } }),
      makeCard({ holding: true, leg_imbalance: true, rationality: { ...baseRat, status: "unavailable", verdict_code: "UNAVAILABLE", verdict_tone: "red" } }),
    ];
    for (const c of variants) {
      const compact = formatAstroRationalityCompact(c);
      expect(compact).not.toBeNull();
      expect(compact!.text.length).toBeLessThanOrEqual(16);
    }

    const cardLive = makeCard({
      id: "c-hl-rat",
      name: "INIT",
      buy_ex: "hl",
      sell_ex: "binance",
      holding: true,
      qty_a: 100,
      qty_b: 100,
      avg_open_a: 1.0,
      avg_open_b: 1.03,
      premium_pct_a: -1.97,
      premium_raw_pct_a: -2.71,
      premium_pct_b: -0.1,
      premium_raw_pct_b: null,
      rationality: {
        ...baseRat,
        basis: "holding_close",
        target_close_pct: 0.2,
        runway_hours: 6.0,
        runway_settlements: 6,
        holding_unrealized_loss: true,
        locked_open_net_spread_pct: 2.55,
        index_diff_pct: 1.2,
        index_divergence_dir: "positive",
        pure_contract_net_spread_pct: null,
        runway_pure_hours: null,
        runway_pure_capped: false,
      },
    });
    // 红队回归：持仓正指数劈叉（pure_contract_net_spread_pct/runway_pure_hours 均为 null）严禁静默 ?? 0 输出虚假「仅扛 0.0h」
    const holdingTip = formatAstroRationalityTooltip(cardLive);
    expect(holdingTip).toContain("两所指数差 +1.20%（正指数劈叉）");
    expect(holdingTip).not.toContain("仅扛 0.0h");

    vi.mocked(fetchWebAstroCards).mockResolvedValue({
      cards: [cardLive],
      total_count: 1,
      filtered_count: 1,
      fetched_at_ms: Date.now(),
      cache_age_ms: 200,
      switch: makeSwitch(),
      unknown_card_ids: [],
    });

    render(<AstroCardsPage />);
    const cardEl = await screen.findByTestId("astro-card-c-hl-rat");
    expect(within(cardEl).getByTestId("astro-prem-denoised-a").textContent).toBe("稳");
    expect(within(cardEl).queryByTestId("astro-prem-denoised-b")).toBeNull();
    const ratVal = within(cardEl).getByTestId("astro-rationality-val");
    expect(ratVal.textContent).toBe("-0.24%/h · 距清扛6h");
    expect(ratVal.textContent!.length).toBeLessThanOrEqual(16);

    // 打开详情抽屉验证「稳态费率与价差缓冲」、持仓「已锁实开净空间」及正指数劈叉不误报 0.0h
    fireEvent.click(screen.getByRole("button", { name: "查看详情 INIT" }));
    const drawerRat = await screen.findByTestId("astro-drawer-rationality");
    expect(drawerRat.textContent).toContain("稳态变脸提醒");
    expect(drawerRat.textContent).toContain("已锁实开净空间 +2.55%");
    expect(drawerRat.textContent).toContain("两所指数差 +1.20%（正指数劈叉）");
    expect(drawerRat.textContent).not.toContain("仅扛 0.0h");

    // 切换表格视图验证「稳态：」次行
    fireEvent.click(screen.getByText("表格"));
    expect((await screen.findByTestId("astro-table-rationality")).textContent).toContain("-0.24%/h · 距清扛6h");
  });

  it("爆仓风控顶栏药丸、抽屉一键静音 2h 及卡片实盘/全仓共享强平徽章", async () => {
    const gcOverview: LiqRiskOverviewResponse = {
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
        gc_scenario_a_p1_pct: 80,
        gc_scenario_a_p0_pct: 35,
        gc_scenario_a_critical_pct: 15,
        gc_spread_p1_pct: 15,
        gc_spread_p0_pct: 8,
      },
      summary: {
        has_configured_accounts: true,
        account_count: 1,
        total_positions: 1,
        stale_count: 0,
        highest_level: "safe",
        gc_account: {
          connection_id: "gc-1",
          exchange: "gate_crossex",
          account_label: "GC主户",
          dex: null,
          account_mode: "CROSS_EXCHANGE",
          equity_usd: 1000,
          cross_equity_usd: 1000,
          maintenance_margin_usd: 350,
          cross_mm_usd: 350,
          mmr_usage_pct: 35,
          isolated_reserve_usd: 0,
          non_stable_net_usd: 0,
          has_unpriced_non_stable: false,
          has_liabilities: false,
          status: "ok",
          stale: false,
          age_seconds: 5,
          error_message: "",
          position_count: 1,
          risk_level: "safe",
          stress: {
            cross_equity_usd: 1000,
            cross_mm_usd: 350,
            isolated_reserve_usd: 0,
            long_notional_usd: 2500,
            short_notional_usd: 2500,
            non_stable_net_usd: 0,
            net_exposure_usd: 0,
            exposure_direction: "balanced_or_short",
            scenario_a_up_pct: 186,
            scenario_a_up_label: "+186%",
            scenario_a_down_pct: null,
            scenario_b_account_spread_pct: 22,
            weighted_short_mmr_pct: 18,
            effective_one_side_notional_usd: 2500,
            has_unpriced_non_stable: false,
            has_liabilities: false,
            caveat_note: "线性下界，未含风险限额阶梯跳档",
          },
          fetched_at: new Date().toISOString(),
        },
        worst_other_account: null,
        worst_position: null,
      },
      accounts: [
        {
          connection_id: "gc-1",
          exchange: "gate_crossex",
          account_label: "GC主户",
          dex: null,
          account_mode: "CROSS_EXCHANGE",
          equity_usd: 1000,
          cross_equity_usd: 1000,
          maintenance_margin_usd: 350,
          cross_mm_usd: 350,
          mmr_usage_pct: 35,
          isolated_reserve_usd: 0,
          non_stable_net_usd: 0,
          has_unpriced_non_stable: false,
          has_liabilities: false,
          status: "ok",
          stale: false,
          age_seconds: 5,
          error_message: "",
          position_count: 1,
          risk_level: "safe",
          stress: {
            cross_equity_usd: 1000,
            cross_mm_usd: 350,
            isolated_reserve_usd: 0,
            long_notional_usd: 2500,
            short_notional_usd: 2500,
            non_stable_net_usd: 0,
            net_exposure_usd: 0,
            exposure_direction: "balanced_or_short",
            scenario_a_up_pct: 186,
            scenario_a_up_label: "+186%",
            scenario_a_down_pct: null,
            scenario_b_account_spread_pct: 22,
            weighted_short_mmr_pct: 18,
            effective_one_side_notional_usd: 2500,
            has_unpriced_non_stable: false,
            has_liabilities: false,
            caveat_note: "线性下界，未含风险限额阶梯跳档",
          },
          fetched_at: new Date().toISOString(),
        },
      ],
      risky_positions: [],
      updated_at: new Date().toISOString(),
    };
    vi.mocked(fetchLiqRiskOverview).mockResolvedValue(gcOverview);
    vi.mocked(updateLiqRiskConfig).mockResolvedValue({
      ...gcOverview,
      is_muted: true,
      muted_until: new Date(Date.now() + 7200_000).toISOString(),
    });

    const liveCard = makeCard({
      id: "c-live-gc",
      name: "PEPE",
      buy_ex: "binance",
      sell_ex: "gc-okx",
      route_variant: "gc",
      holding: true,
      qty_a: 100,
      qty_b: 100,
      risk: {
        is_estimate: false,
        data_source: "live",
        mmr_assumption_pct: 1.0,
        liq_px_a: 0.0085,
        liq_px_b: null,
        liq_dist_pct_a: 12.5,
        liq_dist_pct_b: null,
        liq_source_a: "live",
        liq_source_b: "live_cross_shared",
        live_mmr_pct_a: 5.0,
        live_mmr_pct_b: 22.0,
        account_mmr_pct_a: 18.0,
        account_mmr_pct_b: 35.0,
        account_label_a: "BN主户",
        account_label_b: "GC主户",
        gc_stress_up_pct: 186,
        gc_stress_up_label: "+186%",
        gc_stress_down_pct: null,
        gc_stress_account_spread_pct: 22,
        gc_stress_card_spread_pct: 48,
        est_margin_usage_pct_a: 18.0,
        est_margin_usage_pct_b: 35.0,
        worst_liq_dist_pct: 12.5,
        liq_level: "warn",
        liq_note: "已接入交易所实盘强平价与整户 MMR",
        adl_proxy_scope: "market",
        adl_proxy_score: 20,
        adl_proxy_level: "LOW",
        adl_proxy_drivers: [],
        adl_proxy_note: "市场级",
      },
    });
    vi.mocked(fetchWebAstroCards).mockResolvedValue({
      cards: [liveCard],
      total_count: 1,
      filtered_count: 1,
      fetched_at_ms: Date.now(),
      cache_age_ms: 100,
      switch: makeSwitch(),
      unknown_card_ids: [],
    });

    render(<AstroCardsPage />);
    const pill = await screen.findByTestId("astro-liq-risk-pill");
    expect(pill.textContent).toContain("GC MMR 35%");
    expect(pill.textContent).toContain("抗涨 +186%");
    expect(pill.textContent).toContain("抗扩 22%");

    const cardEl = await screen.findByTestId("astro-card-c-live-gc");
    expect(within(cardEl).getByTestId("astro-card-liq-source-badge").textContent).toBe("实盘");
    expect(cardEl.textContent).toContain("全仓 35%");

    // 点击顶栏药丸打开爆仓风控抽屉，并点击「静音 2h」
    fireEvent.click(pill);
    const muteBtn = await screen.findByRole("button", { name: "静音 2h" });
    fireEvent.click(muteBtn);
    await waitFor(() => {
      expect(updateLiqRiskConfig).toHaveBeenCalledWith({ mute_hours: 2 });
    });
  });

  it("周期进度格式化覆盖全部 7 态、4 类边界与窄卡长度防线", () => {
    const mkTr = (patch: Partial<WebAstroIntervalTransition>): WebAstroIntervalTransition => ({
      phase: "REVERTING",
      urgency: "progress",
      rule_family: "bybit_16h_025",
      current_interval_hours: 1,
      target_interval_hours: 4,
      settled_streak: 0,
      required_streak: 16,
      current_bar_qualifies: true,
      window_qualified_hours: null,
      window_required_hours: null,
      earliest_switch_cst: null,
      switch_overdue: false,
      anchor_exchange: null,
      history_ready: true,
      badge_text: "待回4h · 0/16h",
      badge_tone: "blue",
      detail_text: "测试明细",
      ...patch,
    });

    const countCjk = (s: string) => (s.match(/[\u4e00-\u9fff]/g) ?? []).length;

    // 稳态 STABLE 返回 null
    expect(formatAstroIntervalTransitionCompact(makeCard({ interval_transition_a: null, interval_transition_b: null }))).toBeNull();
    expect(
      formatAstroIntervalTransitionCompact(makeCard({ interval_transition_b: mkTr({ phase: "STABLE", badge_text: "" }) }))
    ).toBeNull();

    const cases: Array<[string, WebAstroCard, string, string]> = [
      [
        "Bybit 0/16 超阈阻断",
        makeCard({
          interval_transition_b: mkTr({
            settled_streak: 0,
            current_bar_qualifies: false,
            badge_text: "待回4h · 0/16h（本期超0.025%）",
            badge_tone: "default",
          }),
        }),
        "卖 0/16·超阈",
        "default",
      ],
      [
        "Bybit 14/16 临近切回 8h",
        makeCard({
          interval_transition_b: mkTr({
            settled_streak: 14,
            target_interval_hours: 8,
            urgency: "imminent",
            earliest_switch_cst: "15:04",
            badge_text: "将回8h · 14/16h（最快15:04）",
            badge_tone: "orange",
          }),
        }),
        "卖 14/16·15:04",
        "orange",
      ],
      [
        "Bybit 常规回 8h 进度",
        makeCard({
          interval_transition_b: mkTr({
            settled_streak: 5,
            target_interval_hours: 8,
            badge_text: "待回8h · 5/16h",
            badge_tone: "blue",
          }),
        }),
        "卖 回8h 5/16",
        "blue",
      ],
      [
        "延后未切 switch_overdue",
        makeCard({
          interval_transition_b: mkTr({
            settled_streak: 16,
            switch_overdue: true,
            badge_text: "待回4h · 16/16h（延后未切）",
            badge_tone: "default",
          }),
        }),
        "卖 16/16·延后",
        "default",
      ],
      [
        "未水合但当期超阈阻断",
        makeCard({
          interval_transition_b: mkTr({
            history_ready: false,
            settled_streak: null,
            current_bar_qualifies: false,
            target_interval_hours: 4,
            badge_text: "待回4h · 本期超0.025%",
            badge_tone: "default",
          }),
        }),
        "卖 回4h·超阈",
        "default",
      ],
      [
        "Bitget 跟 BN 已回待补切（settled_streak=null）",
        makeCard({
          interval_transition_b: mkTr({
            rule_family: "bitget_follow_bn_pending",
            settled_streak: null,
            required_streak: null,
            anchor_exchange: "binance",
            badge_text: "待跟BN补切4h（BN已回）",
            badge_tone: "orange",
          }),
        }),
        "卖 跟BN·BN已回",
        "orange",
      ],
      [
        "Aster 滞留 1h（purple）",
        makeCard({
          interval_transition_a: mkTr({
            phase: "STUCK_1H_LAG_BN",
            rule_family: "aster_lag_bn",
            badge_text: "滞留1h · 等Aster批次拉齐",
            badge_tone: "purple",
          }),
        }),
        "买 滞留1h·BN回",
        "purple",
      ],
      [
        "扩限 CAP_EXPANDED（purple）",
        makeCard({
          interval_transition_b: mkTr({
            phase: "CAP_EXPANDED",
            badge_text: "费率上限扩限",
            badge_tone: "purple",
          }),
        }),
        "卖 费率扩限",
        "purple",
      ],
      [
        "OKX 刚切 2h（不硬编码 1h）",
        makeCard({
          funding_interval_h_a: 2,
          interval_transition_a: mkTr({
            phase: "JUST_ESCALATED",
            current_interval_hours: 2,
            badge_text: "刚升频至2h",
            badge_tone: "red",
          }),
        }),
        "买 刚切2h",
        "red",
      ],
      [
        "Bybit 刚回 8h（不硬编码 4h）",
        makeCard({
          funding_interval_h_b: 8,
          interval_transition_b: mkTr({
            phase: "JUST_REVERTED",
            current_interval_hours: 8,
            target_interval_hours: 8,
            badge_text: "刚恢复至8h",
            badge_tone: "green",
          }),
        }),
        "卖 刚回8h",
        "green",
      ],
    ];

    for (const [label, card, expectedText, expectedTone] of cases) {
      const res = formatAstroIntervalTransitionCompact(card);
      expect(res, label).toEqual({ text: expectedText, tone: expectedTone });
      expect(res!.text.length, `${label} 字符数`).toBeLessThanOrEqual(13);
      expect(countCjk(res!.text), `${label} 汉字数`).toBeLessThanOrEqual(6);
    }

    // 双腿同时非 STABLE：取最高严重度色（purple > blue），窄卡不超限
    const dual = formatAstroIntervalTransitionCompact(
      makeCard({
        interval_transition_a: mkTr({
          phase: "REVERTING",
          settled_streak: 8,
          required_streak: 12,
          badge_text: "待回4h · 8/12h",
          badge_tone: "blue",
        }),
        interval_transition_b: mkTr({
          phase: "STUCK_1H_LAG_BN",
          badge_text: "滞留1h · 等Aster批次拉齐",
          badge_tone: "purple",
        }),
      })
    );
    expect(dual).toEqual({ text: "买8/12|卖滞留1h", tone: "purple" });
    expect(dual!.text.length).toBeLessThanOrEqual(14);
    expect(countCjk(dual!.text)).toBeLessThanOrEqual(6);

    const tip = formatAstroIntervalTransitionTooltip(
      makeCard({
        venue_a: "OKX",
        venue_b: "Bybit",
        interval_transition_b: mkTr({
          badge_text: "待回4h · 0/16h（本期超0.025%）",
          detail_text: "BYBIT 当前 1h 已连续达标 0/16h",
        }),
      })
    );
    expect(tip).toContain("卖腿(Bybit)：待回4h · 0/16h（本期超0.025%）");
  });

  it("网格卡片按需渲染周期进度、表格视图展示、详情抽屉显示完整明细且点「一屏研判」先关抽屉再导航", async () => {
    const btwCard = makeCard({
      id: "c-btw",
      name: "BTW-BTW",
      type: "FF",
      buy_ex: "gc-gate",
      sell_ex: "gc-bybit",
      venue_a: "Gate",
      venue_b: "Bybit",
      symbol_a: "BTWUSDT",
      symbol_b: "BTWUSDT",
      funding_interval_h_a: 4,
      funding_interval_h_b: 1,
      interval_transition_a: null,
      interval_transition_b: {
        phase: "REVERTING",
        urgency: "blocked",
        rule_family: "bybit_16h_025",
        current_interval_hours: 1,
        target_interval_hours: 4,
        settled_streak: 0,
        required_streak: 16,
        current_bar_qualifies: false,
        window_qualified_hours: null,
        window_required_hours: null,
        earliest_switch_cst: null,
        switch_overdue: false,
        anchor_exchange: null,
        history_ready: true,
        badge_text: "待回4h · 0/16h（本期超0.025%）",
        badge_tone: "default",
        detail_text: "BYBIT 当前 1h 已连续达标 0/16h，但本期终值预计超 ±0.025%，进度暂阻断",
      },
      rationality: {
        status: "ok",
        basis: "open_entry",
        funding_regime: "TAILWIND",
        projected_funding_rate_a: -0.7,
        projected_funding_rate_b: -0.04,
        steady_funding_rate_a: -0.7,
        steady_funding_rate_b: -0.04,
        projected_net_hourly_pct: 0.135,
        steady_net_hourly_pct: 0.135,
        funding_drift_warning: false,
        next_settlement_net_cf_pct: 0.04,
        next_settlement_minutes: 5,
        open_spread_pct: 1.22,
        close_spread_pct: 1.47,
        target_close_pct: 5.4,
        book_width_pct: 0.25,
        round_trip_fee_pct: 0.1,
        net_tradable_spread_pct: 1.0,
        holding_unrealized_loss: false,
        locked_open_net_spread_pct: null,
        index_diff_pct: 0.1,
        index_divergence_dir: "none",
        pure_contract_net_spread_pct: null,
        runway_hours: 72,
        runway_capped: true,
        runway_settlements: 72,
        runway_pure_hours: null,
        runway_pure_capped: false,
        includes_interval_switch: true,
        interval_switch_note: "含 bybit 1h→4h",
        verdict_code: "TAILWIND",
        verdict_label: "顺风吃息",
        verdict_tone: "green",
      },
    });
    const stableCard = makeCard({
      id: "c-stable",
      name: "BTC-BTC",
      type: "FF",
      funding_interval_h_a: 8,
      funding_interval_h_b: 8,
      interval_transition_a: null,
      interval_transition_b: null,
    });
    vi.mocked(fetchWebAstroCards).mockResolvedValue({
      cards: [btwCard, stableCard],
      total_count: 2,
      filtered_count: 2,
      fetched_at_ms: Date.now(),
      cache_age_ms: 50,
      switch: makeSwitch(),
      unknown_card_ids: [],
    });

    render(<AstroCardsPage />);
    const btwEl = await screen.findByTestId("astro-card-c-btw");
    const stableEl = await screen.findByTestId("astro-card-c-stable");

    // 1. 网格视图：非 STABLE 卡展示周期进度，稳定卡零额外 DOM
    expect(within(btwEl).getByTestId("astro-interval-progress-val").textContent).toBe("卖 0/16·超阈");
    expect(within(stableEl).queryByTestId("astro-interval-progress-row")).toBeNull();

    // 2. 切表格视图：展示周期进度文本
    fireEvent.click(screen.getByText("表格"));
    const tableIv = await screen.findByTestId("astro-table-interval-progress");
    expect(tableIv.textContent).toContain("周期：卖 0/16·超阈");

    // 3. 切回网格视图打开详情抽屉：展示完整进度行、切频联动注记与「一屏研判」按钮
    fireEvent.click(screen.getByText("卡片"));
    fireEvent.click(await screen.findByRole("button", { name: "BTW" }));
    const drawerIv = await screen.findByTestId("astro-drawer-interval-transition");
    expect(drawerIv.textContent).toContain("卖腿 (Bybit)");
    expect(drawerIv.textContent).toContain("待回4h · 0/16h（本期超0.025%）");
    expect(screen.getByTestId("astro-drawer-interval-switch-note").textContent).toContain("含 bybit 1h→4h");

    // 4. 点击抽屉顶栏「一屏研判」：必须先关闭抽屉再派发 taoli1:navigate（P1-4 防研判页内假死）
    let navigated = false;
    const onNav = () => {
      navigated = true;
    };
    window.addEventListener("taoli1:navigate", onNav);
    fireEvent.click(screen.getByTestId("astro-drawer-open-triage"));
    window.removeEventListener("taoli1:navigate", onNav);
    expect(navigated).toBe(true);
    expect(window.location.search).toContain("page=triage");
    expect(window.location.search).toContain("symbol=BTWUSDT");
    await waitFor(() => {
      expect(screen.queryByTestId("astro-drawer-interval-transition")).toBeNull();
    });
  });

  it("renders direct native triage links on grid cards and table actions (#T010)", async () => {
    const gcCard = makeCard({
      id: "c-gc-init",
      name: "INIT-GC",
      type: "FR",
      route_variant: "gc",
      buy_ex: "gc-binance",
      sell_ex: "gc-gate",
      venue_a: "gc-binance",
      venue_b: "gc-gate",
      symbol_a: "INITUSDT",
      symbol_b: "INITUSDT",
      raw_symbol_a: "INITUSDT",
      raw_symbol_b: "INITUSDT",
    });
    vi.mocked(fetchWebAstroCards).mockResolvedValue({
      cards: [gcCard],
      total_count: 1,
      filtered_count: 1,
      fetched_at_ms: Date.now(),
      cache_age_ms: 10,
      switch: makeSwitch(),
      unknown_card_ids: [],
    });

    render(<AstroCardsPage />);
    const gridLink = (await screen.findByTestId("astro-triage-link-c-gc-init")) as HTMLAnchorElement;
    expect(gridLink.tagName).toBe("A");
    expect(gridLink.getAttribute("href")).toContain("page=triage");
    expect(gridLink.getAttribute("href")).toContain("symbol=INITUSDT");
    expect(gridLink.getAttribute("href")).toContain("buy_exchange=binance");
    expect(gridLink.getAttribute("href")).toContain("sell_exchange=gate");
    expect(gridLink.getAttribute("href")).not.toContain("gc-binance");
    expect(gridLink.getAttribute("href")).not.toContain("gc-gate");

    // 普通左键走 SPA 导航（拦截默认跳转 + 派发 taoli1:navigate）
    let navigated = 0;
    const onNav = () => {
      navigated += 1;
    };
    window.addEventListener("taoli1:navigate", onNav);
    const leftClick = new MouseEvent("click", { bubbles: true, cancelable: true, button: 0 });
    gridLink.dispatchEvent(leftClick);
    expect(leftClick.defaultPrevented).toBe(true);
    expect(navigated).toBe(1);

    // Ctrl+左键不拦截默认新标签页打开
    const ctrlClick = new MouseEvent("click", { bubbles: true, cancelable: true, button: 0, ctrlKey: true });
    gridLink.dispatchEvent(ctrlClick);
    expect(ctrlClick.defaultPrevented).toBe(false);
    expect(navigated).toBe(1);

    // 表格视图操作列同样直出研判链接
    fireEvent.click(screen.getByText("表格"));
    const tableLink = (await screen.findByTestId("astro-table-triage-link-c-gc-init")) as HTMLAnchorElement;
    expect(tableLink.tagName).toBe("A");
    expect(tableLink.getAttribute("href")).toContain("buy_exchange=binance");
    expect(tableLink.getAttribute("href")).toContain("sell_exchange=gate");
    window.removeEventListener("taoli1:navigate", onNav);
  });

  it("持仓保镖胶囊（网格/表格去噪 + 日流血 + 降级角标）与体检 Tab 懒加载（0%红亮 + 底部一键安全平仓/一键停卡）", async () => {
    const initCard = makeCard({
      id: "c-init",
      name: "INIT",
      type: "FF",
      buy_ex: "gc-binance",
      sell_ex: "gc-gate",
      venue_a: "gc-binance",
      venue_b: "gc-gate",
      route_variant: "gc",
      status: true,
      disable_open: true,
      disable_close: false,
      state: "open_disabled",
      holding: true,
      qty_a: 6000,
      qty_b: 6000,
      notional_usdt: 6000,
      close_spread_now: 11.6,
      guardian: {
        verdict: "EXIT_NOW",
        severity: "red",
        label: "建议平仓",
        primary_rule: "R1-A",
        primary_reason: "Gate 剔除 BinanceFutures 权重为 0 且日流血 -198U",
        bleed_24h_usdt: -198.0,
        f24_pct: -3.3,
        adverse_dev_pct: 10.6,
        data_degraded: true,
        evidence_count: 2,
        post_close_hygiene: false,
        hygiene_message: "",
        evaluated_at_ms: Date.now(),
      },
    });
    const neutralCard = makeCard({
      id: "c-neutral",
      name: "ADA",
      holding: true,
      qty_a: 100,
      qty_b: 100,
      notional_usdt: 100,
      guardian: {
        verdict: "NEUTRAL_HOLD",
        severity: "neutral",
        label: "正常持仓",
        primary_rule: "",
        primary_reason: "",
        bleed_24h_usdt: 0,
        f24_pct: 0.05,
        adverse_dev_pct: 0.1,
        data_degraded: false,
        evidence_count: 0,
        post_close_hygiene: false,
        hygiene_message: "",
        evaluated_at_ms: Date.now(),
      },
    });
    const hygieneCard = makeCard({
      id: "c-hyg",
      name: "XRP",
      status: true,
      disable_open: true,
      state: "open_disabled",
      holding: false,
      qty_a: 0,
      qty_b: 0,
      notional_usdt: 0,
      guardian: {
        verdict: "NEUTRAL_HOLD",
        severity: "green",
        label: "已平清",
        primary_rule: "SAFE_CLOSE_DONE",
        primary_reason: "",
        bleed_24h_usdt: null,
        f24_pct: null,
        adverse_dev_pct: null,
        data_degraded: false,
        evidence_count: 0,
        post_close_hygiene: true,
        hygiene_message: "安全平仓已双腿归零，请点击一键停卡保持卫生",
        evaluated_at_ms: Date.now(),
      },
    });

    const initDossier: WebAstroGuardianDossier = {
      card_id: "c-init",
      card_name: "INIT",
      holding: true,
      verdict: "EXIT_NOW",
      severity: "red",
      action_headline: "🔴 建议立即平仓：跨所指数断锚 + 日流血 -198U",
      action_detail: "Binance 开启 LPP 切 100% binance_future；Gate 剔除 BinanceFutures/BitgetFutures 权重为 0。",
      primary_rule: "R1-A",
      primary_reason: "指数断锚且逆向偏离 +10.6%",
      data_degraded: true,
      degraded_reasons: ["event_intel 快照 >30s"],
      leg_a_constituents: {
        leg: "A",
        side: "long",
        raw_exchange: "gc-binance",
        canonical_exchange: "binance",
        is_gc_route: true,
        symbol: "INITUSDT",
        status: "ok",
        source_origin: "arb_sentinel",
        active_weights: { binance_future: 100.0 },
        zeroed_sources: [],
        self_future_weight_pct: 100.0,
        total_deriv_weight_pct: 100.0,
        dominant_source: "binance_future",
        observed_age_s: 12,
      },
      leg_b_constituents: {
        leg: "B",
        side: "short",
        raw_exchange: "gc-gate",
        canonical_exchange: "gate",
        is_gc_route: true,
        symbol: "INITUSDT",
        status: "ok",
        source_origin: "shared_sampler",
        active_weights: { gate_future: 60.0, okx_future: 40.0 },
        zeroed_sources: ["binance_future", "bitget_future"],
        self_future_weight_pct: 60.0,
        total_deriv_weight_pct: 100.0,
        dominant_source: "gate_future",
        observed_age_s: 8,
      },
      anchor_severed: true,
      anchor_severed_reasons: ["A腿 LPP 自引 100%", "B腿显式归零 binance_future"],
      accounting: {
        close_spread_now: 11.6,
        real_open_spread: 1.0,
        adverse_dev_pct: 10.6,
        target_close_pct: 0.2,
        f24_pct: -3.3,
        bleed_24h_usdt: -198.0,
        remaining_gross_usdt: 684.0,
        runway_h: 82.9,
        runway_infinite: false,
        notional_a_usdt: 6000,
        notional_b_usdt: 6000,
        notional_imbalance_pct: 0.0,
        anchor_overlap_pct: 0.0,
        book_width_pct: 0.4,
        recommended_slippage_buffer_pct: 0.45,
      },
      evidences: [
        {
          rule_code: "R1-A",
          category: "anchor_severed",
          severity: "red",
          title: "跨所指数断锚且逆向偏离 +10.6%",
          detail: "Gate 已将 binance_future 与 bitget_future 权重打为 0",
          source: "shared_sampler",
          hit_scope: "BOTH_LEGS",
          match_quality: "EXACT_SYMBOL",
          venue: "gate",
          url: "https://www.gate.io/announcements/init-index",
        },
        {
          rule_code: "R2-A",
          category: "funding_bleed",
          severity: "red",
          title: "恶意 XSS 链接过滤测试",
          detail: "24h 资费流血 -198U",
          source: "projection",
          url: "javascript:alert(1)",
        },
      ],
      source_health: [
        { source: "projection", critical: true, status: "ok", age_s: 1.2, detail: "实时" },
        { source: "event_intel", critical: false, status: "stale", age_s: 45, detail: "超过 30s" },
      ],
      safe_close: {
        eligible: true,
        block_code: "",
        block_reason: "",
        recommended_buffer_pct: 0.45,
        max_buffer_pct: 3.0,
        active_safe_close_status: "none",
        hygiene_message: "",
      },
      evaluated_at_ms: Date.now(),
    };

    vi.mocked(fetchWebAstroCards).mockResolvedValue({
      cards: [initCard, neutralCard, hygieneCard],
      total_count: 3,
      filtered_count: 3,
      fetched_at_ms: Date.now(),
      cache_age_ms: 200,
      switch: makeSwitch(),
      unknown_card_ids: [],
    });
    vi.mocked(fetchWebAstroCardGuardian).mockResolvedValue(initDossier);

    render(<AstroCardsPage />);
    // 1. INIT 卡片显示红胶囊 + 日流血 -198U + 数据降级；中性卡 ADA 零胶囊减噪；XRP 显示卫生胶囊
    const initPill = await screen.findByTestId("astro-guardian-pill-c-init");
    expect(initPill.textContent).toContain("🔴 建议平仓");
    expect(screen.getByTestId("astro-guardian-bleed-c-init").textContent).toContain("日流血 -198U");
    expect(screen.getByTestId("astro-guardian-degraded-c-init").textContent).toContain("数据降级");
    expect(screen.queryByTestId("astro-guardian-pill-c-neutral")).toBeNull();
    expect(screen.getByTestId("astro-guardian-pill-c-hyg").textContent).toContain("已平清");

    // 2. 点击常规查看详情（默认 overview Tab）：严禁提前触发 guardian 体检请求（懒加载）
    fireEvent.click(screen.getByRole("button", { name: "查看详情 INIT" }));
    expect(await screen.findByTestId("astro-safe-close-btn")).toBeTruthy();
    expect(fetchWebAstroCardGuardian).not.toHaveBeenCalled();

    // 3. 切换到「持仓体检」Tab：懒加载体检接口，展示 0% 红亮来源、安全外链（过滤 javascript:）、算账明细
    fireEvent.click(screen.getByTestId("astro-drawer-guardian-tab-label"));
    await waitFor(() => expect(fetchWebAstroCardGuardian).toHaveBeenCalledWith("c-init"));
    expect(await screen.findByTestId("guardian-zeroed-source-binance_future")).toBeTruthy();
    expect(screen.getByTestId("guardian-zeroed-source-bitget_future").textContent).toContain("0%（已剔除）");
    const links = screen.getAllByRole("link", { name: /查看原始公告/ });
    expect(links).toHaveLength(1);
    expect(links[0].getAttribute("href")).toBe("https://www.gate.io/announcements/init-index");

    // 4. 切到表格视图验证表格同样展示红胶囊
    fireEvent.click(screen.getByRole("button", { name: "Close" }));
    fireEvent.click(screen.getByText("表格"));
    expect((await screen.findByTestId("astro-table-guardian-pill-c-init")).textContent).toContain("🔴 建议平仓");

    // 5. 打开卫生态卡片 XRP 体检抽屉：底部自动切换为「⏸ 一键停卡」并走 L0 刹车提交
    vi.mocked(commitWebAstroCard).mockResolvedValueOnce({
      ok: true,
      replayed: false,
      op_id: "op_hyg_1",
      status: "confirmed",
      warning: null,
      card: { ...hygieneCard, status: false, state: "paused" },
    });
    fireEvent.click(screen.getByTestId("astro-table-guardian-pill-c-hyg"));
    const pauseBtn = await screen.findByTestId("astro-hygiene-pause-btn");
    fireEvent.click(pauseBtn);
    await waitFor(() =>
      expect(commitWebAstroCard).toHaveBeenCalledWith(
        "c-hyg",
        expect.objectContaining({
          kind: "control",
          toggle: { field: "status", value: false },
          expected_value: true,
        })
      )
    );
  });

  it("Safe Close 确认弹窗：5项原子横幅、滑点快选自动重预览升 L3、最坏滑点 vs 日流血、45s TTL 过期锁死与 409/unknown 闭环", async () => {
    const initCard = makeCard({
      id: "c-sc",
      name: "INIT",
      type: "FF",
      holding: true,
      qty_a: 6000,
      qty_b: 6000,
      notional_usdt: 6000,
      close_spread_now: 11.6,
    });
    const makeSafeClosePreview = (overrides?: Partial<WebAstroCardPreviewResponse>): WebAstroCardPreviewResponse => ({
      card_id: "c-sc",
      card_name: "INIT",
      kind: "safe_close",
      changed: true,
      diff: [
        { field: "disableOpen", astro_key: "disableOpen", label: "禁止开仓", before: "关闭", after: "开启", raw_before: "false", raw_after: "true", ratio_multiplier: null, unit: "", direction: "tighten" },
        { field: "openPosition", astro_key: "openPosition", label: "开仓条件", before: "1.0%", after: "不自动 (Infinity)", raw_before: "0.01", raw_after: "Infinity", ratio_multiplier: null, unit: "", direction: "tighten" },
        { field: "disableClose", astro_key: "disableClose", label: "禁止平仓", before: "关闭", after: "关闭", raw_before: "false", raw_after: "false", ratio_multiplier: null, unit: "", direction: "neutral" },
        { field: "status", astro_key: "status", label: "总开关(启用卡片)", before: "关闭", after: "开启", raw_before: "false", raw_after: "true", ratio_multiplier: null, unit: "", direction: "enable" },
        { field: "closePosition", astro_key: "closePosition", label: "清仓条件", before: "0.2%", after: "12.05%", raw_before: "0.002", raw_after: "0.1205", ratio_multiplier: null, unit: "%", direction: "loosen" },
      ],
      warnings: [],
      risk_level: "L2",
      risk_flag_codes: ["SAFE_CLOSE_EXECUTE"],
      risk_reasons: ["一键安全平仓（L2 仅清仓保护带）"],
      summary_bullets: ["5 项单次原子提交，仅平仓不新开"],
      immediate_exec_warning: null,
      cooldown_seconds: 0,
      requires_ack: true,
      requires_card_name: false,
      requires_immediate_exec_ack: false,
      allow_enable_live_blocked: false,
      allow_safe_close_blocked: false,
      is_l0_brake: false,
      preview_token: "tok-sc-1.sig",
      token_issued_at_ms: Date.now(),
      token_expires_at_ms: Date.now() + 45_000,
      safe_close_meta: {
        close_spread_now: 11.6,
        target_close_pct: 12.05,
        slippage_buffer_pct: 0.45,
        recommended_buffer_pct: 0.45,
        max_buffer_pct: 3.0,
        book_width_pct: 0.4,
        worst_extra_slippage_usdt: 27.0,
        bleed_24h_usdt: -198.0,
        notional_usdt: 6000,
        leg_imbalance: false,
        spot_exit_probe_unknown: false,
        ratio_mode: false,
        raw_close_target: "0.1205",
        ttl_seconds: 45,
      },
      card: initCard,
      ...overrides,
    });

    const onPreviewReplaced = vi.fn();
    const onUnknownOp = vi.fn();
    const firstPrev = makeSafeClosePreview();
    const l3Prev = makeSafeClosePreview({
      preview_token: "tok-sc-l3.sig",
      risk_level: "L3",
      requires_card_name: true,
      risk_flag_codes: ["SAFE_CLOSE_EXECUTE", "SAFE_CLOSE_WIDE_SLIPPAGE"],
      risk_reasons: ["滑点保护带 1.0% 已升级测试为 L3"],
      safe_close_meta: {
        ...firstPrev.safe_close_meta!,
        slippage_buffer_pct: 1.0,
        target_close_pct: 12.6,
        worst_extra_slippage_usdt: 60.0,
      },
    });
    vi.mocked(previewWebAstroCard).mockResolvedValueOnce(l3Prev);

    const { rerender } = render(
      <AstroCardConfirmModal
        open
        preview={firstPrev}
        onCancel={vi.fn()}
        onSuccess={vi.fn()}
        onPreviewReplaced={onPreviewReplaced}
        onUnknownOp={onUnknownOp}
      />
    );

    expect(screen.getByTestId("safe-close-top-banner").textContent).toContain("仅清仓模式·5 项单次原子提交·已双重锁禁开");
    expect(screen.getByTestId("safe-close-cost-compare").textContent).toContain("27.00 U");
    expect(screen.getByTestId("safe-close-cost-compare").textContent).toContain("-198.00 U");
    expect(screen.getByTestId("safe-close-ttl-countdown").textContent).toContain("凭证有效");

    // 点击 1.0% 滑点快选 -> 自动触发重新预览
    fireEvent.click(screen.getByRole("button", { name: "1.0%" }));
    await waitFor(() =>
      expect(previewWebAstroCard).toHaveBeenCalledWith("c-sc", {
        kind: "safe_close",
        safe_close: { slippage_buffer_pct: 1.0 },
      })
    );
    expect(onPreviewReplaced).toHaveBeenCalledWith(l3Prev);

    // 切到 L3 预览：需勾选 ack + 禁粘贴手输卡名；提交遇 409 价差漂移切换一键重预览
    rerender(
      <AstroCardConfirmModal
        open
        preview={l3Prev}
        onCancel={vi.fn()}
        onSuccess={vi.fn()}
        onPreviewReplaced={onPreviewReplaced}
        onUnknownOp={onUnknownOp}
      />
    );
    const submitBtn = screen.getByTestId("astro-confirm-submit-btn") as HTMLButtonElement;
    expect(submitBtn.disabled).toBe(true);
    fireEvent.click(screen.getByRole("checkbox"));
    fireEvent.change(screen.getByLabelText("L3确认卡片名称"), { target: { value: "INIT" } });
    expect(submitBtn.disabled).toBe(false);

    vi.mocked(commitWebAstroCard).mockRejectedValueOnce(
      new AstroCardApiError("盘口平仓价差已漂移，请重新预览", 409, {
        code: "SPREAD_DRIFTED_REPREVIEW",
        conflictCard: { ...initCard, close_spread_now: 13.0 },
      })
    );
    fireEvent.click(submitBtn);
    expect(await screen.findByTestId("safe-close-repreview-btn")).toBeTruthy();

    // 模拟 45s TTL 已过期：立即锁死提交并展示过期横幅 + 重预览按钮
    const expiredPrev = makeSafeClosePreview({
      preview_token: "tok-sc-exp.sig",
      token_issued_at_ms: Date.now() - 50_000,
      token_expires_at_ms: Date.now() - 5_000,
    });
    rerender(
      <AstroCardConfirmModal
        open
        preview={expiredPrev}
        onCancel={vi.fn()}
        onSuccess={vi.fn()}
        onPreviewReplaced={onPreviewReplaced}
        onUnknownOp={onUnknownOp}
      />
    );
    expect(await screen.findByTestId("safe-close-ttl-expired-alert")).toBeTruthy();
    expect(screen.getByTestId("safe-close-repreview-btn").textContent).toContain("重新预览最新盘口");

    // 模拟 WRITE_OUTCOME_UNKNOWN -> 内嵌「立即只读同步对账」按钮
    const freshPrev = makeSafeClosePreview({ preview_token: "tok-sc-unk.sig" });
    rerender(
      <AstroCardConfirmModal
        open
        preview={freshPrev}
        onCancel={vi.fn()}
        onSuccess={vi.fn()}
        onPreviewReplaced={onPreviewReplaced}
        onUnknownOp={onUnknownOp}
      />
    );
    fireEvent.click(screen.getByRole("checkbox"));
    vi.mocked(commitWebAstroCard).mockRejectedValueOnce(
      new AstroCardApiError("写结果未明", 409, {
        code: "WRITE_OUTCOME_UNKNOWN",
        opId: "op_sc_unk_99",
      })
    );
    fireEvent.click(screen.getByTestId("astro-confirm-submit-btn"));
    expect(await screen.findByRole("button", { name: "立即只读同步对账" })).toBeTruthy();
    expect(onUnknownOp).toHaveBeenCalledWith("c-sc", "op_sc_unk_99");
  });

  it("mounts AstroTradeJournalDrawer only when opened, filters by status/symbol/strategy, and expands events on demand (#T015)", async () => {
    vi.mocked(fetchWebAstroCards).mockResolvedValue({
      cards: [makeCard({ id: "c-j1", name: "INIT" })],
      total_count: 1,
      filtered_count: 1,
      fetched_at_ms: Date.now(),
      cache_age_ms: 100,
      switch: makeSwitch(),
      unknown_card_ids: [],
    });
    vi.mocked(fetchLiqRiskOverview).mockResolvedValue({
      is_muted: false,
      muted_until_ms: null,
      accounts: [],
      summary: {
        account_count: 0,
        stale_count: 0,
        highest_level: "safe",
        gc_account: null,
        worst_other_account: null,
        spot_exit_risk_count: 0,
      },
    } as unknown as LiqRiskOverviewResponse);

    const openMs = Date.UTC(2026, 11, 24, 2, 0, 0);
    const closeMs = Date.UTC(2026, 11, 24, 3, 30, 0);
    const roundRow = {
      round_id: "r-init-1",
      card_id: "c-j1",
      card_name: "INIT",
      pair_type: "FF",
      buy_ex: "binance",
      sell_ex: "gate",
      symbol_a: "INITUSDT",
      symbol_b: "INIT_USDT",
      status: "CLOSED",
      open_source: "LIVE_OPEN",
      opened_at_ms: openMs,
      closed_at_ms: closeMs,
      close_reason: "FLAT",
      duration_s: 5400,
      fill_count: 2,
      add_count: 0,
      reduce_count: 0,
      open_signal_id: "sig-1",
      open_snapshot_id: 88,
      open_signal_strategy: "SPREAD_REVERSION",
      open_signal_trigger_mode: "track_1_standard",
      open_avg_a: 0.171,
      open_avg_b: 0.185,
      peak_notional_usdt: 200,
      last_qty_a: 0,
      last_qty_b: 0,
      last_avg_open_a: 0.171,
      last_avg_open_b: 0.185,
      last_notional_usdt: 0,
      last_unrealized_usdt: 0,
      max_unrealized_usdt: 12.5,
      min_unrealized_usdt: -1.2,
      open_spread_pct: 8.18,
      close_spread_pct: 1.05,
      close_realized_profit: 11.4,
      est_pnl_usdt: 11.4,
      est_spread_capture_pct: 7.13,
      open_snapshot: {
        pair_metrics: { index_diff_pct: 8.69, book_width_pct: 0.25, net_funding_hourly_pct: -0.22 },
        leg_a: { exchange: "binance", premium_pct: -0.2, premium_source: "native", funding_rate_pct: -0.02, funding_interval_hours: 4 },
        leg_b: { exchange: "gate", premium_pct: -2.6, premium_source: "native", funding_rate_pct: -1.01, funding_interval_hours: 4 },
      },
      close_snapshot: {
        pair_metrics: { index_diff_pct: 0.42 },
        leg_a: { exchange: "binance", premium_pct: -0.1, premium_source: "native", funding_rate_pct: -0.01, funding_interval_hours: 4 },
        leg_b: { exchange: "gate", premium_pct: -0.3, premium_source: "native", funding_rate_pct: -0.05, funding_interval_hours: 4 },
      },
      updated_at_ms: closeMs,
      events: [],
    };
    const roundEvents = [
      {
        event_id: "ev-1",
        round_id: "r-init-1",
        card_id: "c-j1",
        event_type: "OPEN",
        observed_at_ms: openMs,
        qty_a_before: 0,
        qty_b_before: 0,
        qty_a_after: 1000,
        qty_b_after: 1000,
        delta_a: 1000,
        delta_b: 1000,
        avg_open_a: 0.171,
        avg_open_b: 0.185,
        notional_after: 171,
        unrealized_usdt: 0,
        open_spread_pct: 8.18,
        close_spread_pct: null,
        leg_imbalance: false,
        card_state: "running",
        snapshot: roundRow.open_snapshot,
      },
      {
        event_id: "ev-2",
        round_id: "r-init-1",
        card_id: "c-j1",
        event_type: "CLOSE",
        observed_at_ms: closeMs,
        qty_a_before: 1000,
        qty_b_before: 1000,
        qty_a_after: 0,
        qty_b_after: 0,
        delta_a: -1000,
        delta_b: -1000,
        avg_open_a: 0.171,
        avg_open_b: 0.185,
        notional_after: 0,
        unrealized_usdt: 11.4,
        open_spread_pct: null,
        close_spread_pct: 1.05,
        leg_imbalance: false,
        card_state: "paused",
        snapshot: roundRow.close_snapshot,
      },
    ];

    vi.mocked(fetchWebAstroTradeJournal).mockImplementation(async (params) => {
      if (params?.include_events) {
        return {
          total: 1,
          open_count: 1,
          closed_count: 2,
          disappeared_count: 0,
          items: [{ ...roundRow, events: roundEvents }],
        };
      }
      if (params?.symbol === "NONE") {
        return { total: 0, open_count: 1, closed_count: 2, disappeared_count: 0, items: [] };
      }
      const openRow = {
        ...roundRow,
        round_id: "r-init-open",
        open_snapshot_id: null,
        status: "OPEN",
        closed_at_ms: null,
        close_reason: null,
        close_spread_pct: null,
        close_realized_profit: null,
        est_pnl_usdt: null,
        last_unrealized_usdt: 3.45,
        close_snapshot: null,
      };
      return { total: 2, open_count: 1, closed_count: 1, disappeared_count: 0, items: [openRow, roundRow] };
    });

    render(<AstroCardsPage />);
    await screen.findByText("Astro 卡片管控");
    // 1) 守住 65 卡性能红线：抽屉关闭态条件不挂载、零请求
    expect(fetchWebAstroTradeJournal).not.toHaveBeenCalled();

    // 2) 点击顶栏「实盘留档」按需打开并拉取，验证 LIVE_OPEN 无误标且 OPEN 轮次展示 last_unrealized_usdt
    fireEvent.click(screen.getByRole("button", { name: /实盘留档/ }));
    expect(await screen.findByText("Astro 实盘留档（只读）")).toBeTruthy();
    expect(await screen.findByText("在途 1")).toBeTruthy();
    expect(screen.getByText("已平 1")).toBeTruthy();
    expect(screen.getByText("realized 差值")).toBeTruthy();
    expect(screen.getByText("快照 #88")).toBeTruthy();
    expect(screen.getByText("+3.45 U")).toBeTruthy();
    expect(screen.getByText("实时 unrealized")).toBeTruthy();
    expect(screen.queryByText("断档恢复")).toBeNull();
    expect(screen.queryByText("启动恢复")).toBeNull();
    expect(fetchWebAstroTradeJournal).toHaveBeenCalledWith(
      expect.objectContaining({ status: "ALL", limit: 50, offset: 0, include_events: false })
    );

    // 3) 展开第 2 行（CLOSED 轮次）按需请求 include_events=true 并渲染快照与 fill_events 时间轴
    const expandBtns = document.querySelectorAll(".ant-table-row-expand-icon");
    expect(expandBtns.length).toBeGreaterThanOrEqual(2);
    fireEvent.click(expandBtns[1] as HTMLElement);
    await waitFor(() =>
      expect(fetchWebAstroTradeJournal).toHaveBeenCalledWith(
        expect.objectContaining({ round_id: "r-init-1", limit: 1, offset: 0, include_events: true })
      )
    );
    expect(await screen.findByText("开仓快照")).toBeTruthy();
    expect(screen.getByText("平仓快照")).toBeTruthy();
    expect(screen.getByText("开仓")).toBeTruthy();
    expect(screen.getByText("平仓")).toBeTruthy();

    // 4) 状态切换与币种空态筛选传参（限定在留档状态 Segmented 内避免与表格行内 Tag「在途」重名）
    const statusSeg = document.querySelector('[aria-label="留档状态筛选"]') as HTMLElement;
    expect(statusSeg).toBeTruthy();
    fireEvent.click(within(statusSeg).getByText("在途"));
    await waitFor(() =>
      expect(fetchWebAstroTradeJournal).toHaveBeenCalledWith(
        expect.objectContaining({ status: "OPEN", offset: 0, include_events: false })
      )
    );
    const searchInput = screen.getByLabelText("留档币种搜索");
    fireEvent.change(searchInput, { target: { value: "NONE" } });
    fireEvent.keyDown(searchInput, { key: "Enter", code: "Enter", keyCode: 13 });
    expect(await screen.findByText("暂无符合条件的实盘留档记录")).toBeTruthy();
    expect(fetchWebAstroTradeJournal).toHaveBeenCalledWith(
      expect.objectContaining({ status: "OPEN", symbol: "NONE", offset: 0, include_events: false })
    );
  });

  it("#T080: renders reconcile summary bar, 4-state badges, unconfigured key guide, expanded 4-item breakdown and reconcile buttons", async () => {
    vi.mocked(fetchWebAstroCards).mockResolvedValue({
      cards: [makeCard({ id: "c-r1", name: "ACU" })],
      total_count: 1,
      filtered_count: 1,
      fetched_at_ms: Date.now(),
      cache_age_ms: 50,
      switch: makeSwitch(),
      unknown_card_ids: [],
    });
    vi.mocked(fetchLiqRiskOverview).mockResolvedValue({
      is_muted: false,
      muted_until_ms: null,
      accounts: [],
      summary: {
        account_count: 0,
        stale_count: 0,
        highest_level: "safe",
        gc_account: null,
        worst_other_account: null,
        spot_exit_risk_count: 0,
      },
    } as unknown as LiqRiskOverviewResponse);

    const t0 = Date.UTC(2026, 11, 30, 8, 0, 0);
    const baseRound = {
      round_id: "r-ver",
      card_id: "c-r1",
      card_name: "ACU-ACU",
      pair_type: "FF",
      buy_ex: "gc-okx",
      sell_ex: "gc-binance",
      symbol_a: "ACUUSDT",
      symbol_b: "ACUUSDT",
      status: "CLOSED",
      open_source: "LIVE_OPEN",
      opened_at_ms: t0,
      closed_at_ms: t0 + 3_600_000,
      close_reason: "FLAT",
      duration_s: 3600,
      fill_count: 4,
      add_count: 1,
      reduce_count: 1,
      open_signal_id: null,
      open_snapshot_id: null,
      open_signal_strategy: "SPREAD_REVERSION",
      open_signal_trigger_mode: null,
      open_avg_a: 1.0,
      open_avg_b: 1.02,
      peak_notional_usdt: 1000,
      last_qty_a: 0,
      last_qty_b: 0,
      last_avg_open_a: 1.0,
      last_avg_open_b: 1.02,
      last_notional_usdt: 0,
      last_unrealized_usdt: 0,
      max_unrealized_usdt: 18,
      min_unrealized_usdt: -2,
      open_spread_pct: 2.0,
      close_spread_pct: 0.5,
      close_realized_profit: null,
      est_pnl_usdt: 14.0,
      est_spread_capture_pct: 1.5,
      reconcile_status: "VERIFIED",
      reconciled_at_ms: t0 + 3_700_000,
      reconcile_error: null,
      actual_open_avg_a: 1.0,
      actual_open_avg_b: 1.02,
      actual_close_avg_a: 1.01,
      actual_close_avg_b: 1.015,
      actual_open_spread_pct: 2.0,
      actual_close_spread_pct: 0.5,
      actual_spread_capture_pct: 1.5,
      actual_trade_pnl_usdt: 15.0,
      actual_funding_usdt: 1.7,
      actual_fee_usdt: 1.2,
      actual_net_pnl_usdt: 15.5,
      actual_trade_count: 4,
      actual_funding_count: 2,
      reconcile_meta: { verified_legs: ["A", "B"], estimated_legs: [], shared_legs: [] },
      open_snapshot: {},
      close_snapshot: null,
      updated_at_ms: t0 + 3_600_000,
      events: [],
    };
    const sharedRound = {
      ...baseRound,
      round_id: "r-sh",
      card_name: "OPENAI-OAI",
      reconcile_status: "SHARED_LEG",
      actual_net_pnl_usdt: 9.5,
      reconcile_meta: {
        verified_legs: ["A", "B"],
        estimated_legs: [],
        shared_legs: ["B"],
        shared_leg_peers: [{ round_id: "r-sh2", card_name: "OPENAI-OAI-2", leg: "B", share_pct: 62.5 }],
      },
    };
    const partialRound = {
      ...baseRound,
      round_id: "r-pt",
      card_name: "PROVE-PROVE",
      sell_ex: "bitget",
      reconcile_status: "PARTIAL",
      actual_net_pnl_usdt: 4.2,
      reconcile_meta: { verified_legs: ["A"], estimated_legs: ["B"], shared_legs: [] },
    };
    const estRound = {
      ...baseRound,
      round_id: "r-est",
      card_name: "ENJ-ENJ",
      reconcile_status: "ESTIMATED",
      actual_net_pnl_usdt: null,
      actual_open_spread_pct: null,
      actual_close_spread_pct: null,
      actual_spread_capture_pct: null,
      est_pnl_usdt: 11.2,
      reconcile_meta: { est_pnl_source: "reduce_events_spread_sum" },
    };

    vi.mocked(fetchWebAstroTradeJournal).mockResolvedValue({
      total: 4,
      open_count: 0,
      closed_count: 4,
      disappeared_count: 0,
      summary: {
        key_configured: false,
        verified_count: 1,
        shared_count: 1,
        partial_count: 1,
        estimated_count: 1,
        verified_net_pnl_usdt: 29.2,
        verified_trade_pnl_usdt: 30.0,
        verified_funding_usdt: 1.7,
        verified_fee_usdt: 2.5,
        total_est_pnl_usdt: 11.2,
        combined_pnl_usdt: 40.4,
        last_reconciled_at_ms: t0 + 3_700_000,
      },
      items: [baseRound, sharedRound, partialRound, estRound],
    });
    vi.mocked(reconcileWebAstroTradeJournal).mockResolvedValue({
      ok: false,
      key_configured: false,
      account_label: "",
      status: "unconfigured",
      message: "未配置已启用的 Gate CrossEx 纯只读 API Key",
      checked_count: 4,
      verified_count: 0,
      shared_count: 0,
      partial_count: 0,
      estimated_count: 1,
      failed_count: 0,
      updated_round_ids: ["r-est"],
      errors: [],
    });

    render(<AstroCardsPage />);
    await screen.findByText("Astro 卡片管控");
    fireEvent.click(screen.getByRole("button", { name: /实盘留档/ }));

    expect(await screen.findByLabelText("真账汇总条")).toBeTruthy();
    expect(screen.getByText("真账 1")).toBeTruthy();
    expect(screen.getByText("共享分摊 1")).toBeTruthy();
    expect(screen.getByText("半真账 1")).toBeTruthy();
    expect(screen.getByText("估算 1")).toBeTruthy();
    expect(screen.getByText("+15.50 U")).toBeTruthy();
    expect(screen.getByText("累加估算·未含费息")).toBeTruthy();

    // 点击「同步交易所真账」
    fireEvent.click(screen.getByRole("button", { name: /同步交易所真账/ }));
    await waitFor(() =>
      expect(reconcileWebAstroTradeJournal).toHaveBeenCalledWith({ mode: "unreconciled", force: false })
    );
    expect(await screen.findByText(/未配置已启用的 Gate CrossEx 纯只读 API Key/)).toBeTruthy();

    // 展开第 2 行（SHARED_LEG）验证 4 项拆解与共享腿提示 + 单轮重算
    const expandBtns = document.querySelectorAll(".ant-table-row-expand-icon");
    fireEvent.click(expandBtns[1] as HTMLElement);
    expect(await screen.findByText(/OPENAI-OAI-2（B腿 占比 62.5%）/)).toBeTruthy();
    expect(screen.getByText("价差盈亏")).toBeTruthy();
    expect(screen.getByText("资金费净额（收+/付-）")).toBeTruthy();
    expect(screen.getByText("手续费（支出+/返佣-）")).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: /重算此轮/ }));
    await waitFor(() =>
      expect(reconcileWebAstroTradeJournal).toHaveBeenCalledWith({ round_id: "r-sh", force: true })
    );

    // 验证直达「账户连接」跳转事件
    const onNav = vi.fn();
    window.addEventListener("taoli1:navigate", onNav);
    fireEvent.click(screen.getByRole("button", { name: /去「账户连接」配置/ }));
    window.removeEventListener("taoli1:navigate", onNav);
    expect(window.location.search).toContain("page=account-connections");
    expect(onNav).toHaveBeenCalled();
  });

  it("#T034: 标的快捷筛选栏按 Union-Find 归并异名、按活跃度排序并支持与状态筛选正交叠加和清空", async () => {
    const cards = [
      makeCard({
        id: "c-smsn",
        name: "SMSN-SAMSUNG",
        symbol_a: "SMSNUSDT",
        symbol_b: "SAMSUNGUSDT",
        status: false,
        disable_open: true,
        state: "paused",
        last_touched_at_ms: 2_000,
        upstream_order: 2,
      }),
      makeCard({
        id: "c-samsung",
        name: "SAMSUNG-SAMSUNG",
        symbol_a: "SAMSUNGUSDT",
        symbol_b: "SAMSUNGUSDT",
        status: true,
        disable_open: false,
        state: "running",
        holding: true,
        last_touched_at_ms: 3_000,
        upstream_order: 1,
      }),
      makeCard({
        id: "c-btw",
        name: "BTW",
        symbol_a: "BTWUSDT",
        symbol_b: "BTWUSDT",
        status: true,
        disable_open: false,
        state: "running",
        last_touched_at_ms: 9_000,
        upstream_order: 0,
      }),
    ];
    vi.mocked(fetchWebAstroCards).mockResolvedValue({
      switch: makeSwitch(),
      total_count: cards.length,
      filtered_count: cards.length,
      fetched_at_ms: Date.now(),
      cache_age_ms: 0,
      unknown_card_ids: [],
      cards,
    });

    render(<AstroCardsPage />);
    const bar = await screen.findByTestId("astro-symbol-filter-bar");
    const chips = within(bar).getAllByRole("button");
    // 全部 + BTW(最新活跃 9000) + SAMSUNG(归并 SMSN-SAMSUNG 与 SAMSUNG-SAMSUNG)
    expect(chips.map((el) => el.getAttribute("data-testid"))).toEqual([
      "astro-symbol-chip-all",
      "astro-symbol-chip-BTW",
      "astro-symbol-chip-SAMSUNG",
    ]);

    // 点击 SAMSUNG：只剩归并的 2 张异名卡
    fireEvent.click(within(bar).getByTestId("astro-symbol-chip-SAMSUNG"));
    expect(await screen.findByText(/已筛：SAMSUNG（2 张）/)).toBeTruthy();

    // 再点一次 SAMSUNG：取消筛选恢复全部
    fireEvent.click(within(bar).getByTestId("astro-symbol-chip-SAMSUNG"));
    await waitFor(() => {
      expect(screen.queryByText(/已筛：SAMSUNG/)).toBeNull();
    });

    // 与状态「已暂停」正交叠加：先选 BTW（只有运行中），再切「已暂停」触发空态提示并可一键清除
    fireEvent.click(within(bar).getByTestId("astro-symbol-chip-BTW"));
    fireEvent.click(screen.getByRole("button", { name: /已暂停/ }));
    expect(await screen.findByText("当前「状态 + 标的(BTW)」组合下无匹配卡片")).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "清除标的筛选" }));
    await waitFor(() => {
      expect(screen.queryByText("当前「状态 + 标的(BTW)」组合下无匹配卡片")).toBeNull();
    });
  });

  it("#T042 & #T043: renders stepOpen/stepClose badges, locks step editing, and exposes pair-spread jump links across views", async () => {
    const frStepCard = makeCard({
      id: "jbfybcxBYY",
      name: "OPENAI-OAI",
      type: "FR",
      buy_ex: "gc-gate",
      sell_ex: "gc-hl",
      venue_a: "gate",
      venue_b: "hyperliquid",
      symbol_a: "OPENAIUSDT",
      symbol_b: "OAIUSDT",
      raw_symbol_a: "OPENAI_USDT",
      raw_symbol_b: "io:OAI",
      dex_b: "io",
      ratio_mode: true,
      effective_ratio_scale: "0.5",
      open_condition_pct: 6.44,
      close_condition_pct: 5.05,
      open_auto: true,
      close_auto: true,
      raw_open_position: "0",
      raw_close_position: "Infinity",
      max_trade_usdt: 25000,
      has_step_open: true,
      has_step_close: true,
      step_open_limit_usdt: 5000,
      step_open_capped: false,
      step_open_tiers: [
        { position_raw: "0.937608990506", pct: 6.44, limit_usdt: 5000, is_active: true },
        { position_raw: "0.92", pct: 8.33, limit_usdt: 10000, is_active: false },
      ],
      step_close_tiers: [
        { position_raw: "0.950743721044", pct: 5.05, limit_usdt: 0, is_active: true },
      ],
      status: true,
      disable_open: false,
      state: "running",
    });

    // 1) URL 构造器纯函数全边界校验
    const frUrl = buildPairMonitorUrlForCard(frStepCard);
    expect(frUrl).toBeTruthy();
    const sp = new URL(frUrl!, "https://example.com").searchParams;
    expect(sp.get("page")).toBe("pair-monitor");
    expect(sp.get("leg1_exchange")).toBe("gate");
    expect(sp.get("leg1_symbol")).toBe("OPENAI_USDT");
    expect(sp.get("leg1_market_type")).toBe("future");
    expect(sp.get("leg2_exchange")).toBe("hyperliquid");
    expect(sp.get("leg2_symbol")).toBe("OAI");
    expect(sp.get("leg2_dex")).toBe("io");
    expect(sp.get("leg2_multiplier")).toBe("2");

    const ssCard = makeCard({
      id: "ss-1",
      name: "BTC",
      type: "SS",
      buy_ex: "binance_alpha",
      sell_ex: "gate",
      symbol_a: "ALPHA_1USDT",
      symbol_b: "BTCUSDT",
      ratio_mode: false,
    });
    expect(buildPairMonitorUrlForCard(ssCard)).toBeTruthy();
    expect(buildPairMonitorUrlForCard(makeCard({ type: "FF", buy_ex: "binance_alpha", sell_ex: "gate" }))).toBeNull();
    expect(buildPairMonitorUrlForCard(makeCard({ type: "SF", buy_ex: "arcus", sell_ex: "gate" }))).toBeNull();
    expect(buildPairMonitorUrlForCard(makeCard({ type: "SF", buy_ex: "hyperliquid", sell_ex: "gate" }))).toBeNull();
    expect(buildPairMonitorUrlForCard(makeCard({ type: "SF", buy_ex: "aster", sell_ex: "gate" }))).toBeNull();
    expect(buildPairMonitorUrlForCard(makeCard({ type: "FF", buy_ex: "unknown_ex", sell_ex: "gate" }))).toBeNull();
    expect(buildPairMonitorUrlForCard(makeCard({ type: "FR", ratio_mode: true, effective_ratio_scale: "0" }))).toBeNull();
    const lighterSpotUrl = buildPairMonitorUrlForCard(makeCard({
      type: "SF",
      buy_ex: "lighter",
      sell_ex: "rh-lighter",
      raw_symbol_a: "ETH/USDC",
      raw_symbol_b: "ETHUSDT",
    }));
    const rhLighterSpotUrl = buildPairMonitorUrlForCard(makeCard({
      type: "SS",
      buy_ex: "lighter",
      sell_ex: "rh-lighter",
      raw_symbol_a: "ETH/USDC",
      raw_symbol_b: "ETH/USDG",
    }));
    expect(new URL(lighterSpotUrl!, "https://example.com").searchParams.get("leg1_symbol")).toBe("ETHUSDT");
    expect(new URL(rhLighterSpotUrl!, "https://example.com").searchParams.get("leg2_symbol")).toBe("ETHUSDT");

    // 2) 页面渲染校验：[梯] 标、5000 / 25000、禁用快捷 (-)(+)、[📈 价差] 胶囊、抽屉梯档表与编辑弹窗提示
    vi.mocked(fetchWebAstroCards).mockResolvedValue({
      switch: makeSwitch({ effective: true }),
      total_count: 1,
      filtered_count: 1,
      fetched_at_ms: Date.now(),
      cache_age_ms: 0,
      unknown_card_ids: [],
      cards: [frStepCard],
    });
    vi.mocked(fetchWebAstroOps).mockResolvedValue({ ops: [], total_returned: 0 });

    render(<AstroCardsPage />);
    const spreadLink = await screen.findByTestId("astro-spread-link-jbfybcxBYY");
    expect(spreadLink.getAttribute("href")).toBe(frUrl);
    expect(await screen.findByTestId("astro-step-open-badge-jbfybcxBYY")).toBeTruthy();
    expect(await screen.findByTestId("astro-step-limit-badge-jbfybcxBYY")).toBeTruthy();
    expect(screen.getByText(/5000 \/ 25000/)).toBeTruthy();
    expect((screen.getByLabelText("下调开清条件 OPENAI-OAI") as HTMLButtonElement).disabled).toBe(true);
    expect((screen.getByLabelText("调小仓位限额 OPENAI-OAI") as HTMLButtonElement).disabled).toBe(true);

    // 打开编辑弹窗：展示梯度接管警告
    fireEvent.click(screen.getByLabelText("改参数 OPENAI-OAI"));
    expect(await screen.findByTestId("astro-edit-step-warning")).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: /关\s*闭/ }));

    // 打开详情抽屉：展示梯档表 + 价差图按钮点击后先关抽屉再导航
    fireEvent.click(screen.getByLabelText("查看详情 OPENAI-OAI"));
    expect(await screen.findByTestId("astro-drawer-step-tiers")).toBeTruthy();
    fireEvent.click(await screen.findByTestId("astro-drawer-open-spread"));
    await waitFor(() => {
      expect(window.location.search).toContain("page=pair-monitor");
    });
    window.history.pushState({}, "", "/");
  });

  it("渲染门禁异常角标、L2 实盘体检胶囊、gate_issue 筛选、实盘复检按钮与抽屉诊断", async () => {
    const blockedCard = makeCard({
      id: "c-init-gate",
      name: "INIT",
      buy_ex: "gc-okx",
      sell_ex: "gc-bybit",
      venue_a: "OKX",
      venue_b: "Bybit",
      route_variant: "gc",
      status: true,
      disable_open: false,
      state: "running",
      leverage: 1,
      open_gate: {
        overall_state: "blocked",
        open_blocked: true,
        close_blocked: false,
        wants_auto_open: true,
        summary: "A腿账户杠杆 5x 超 CrossEx 上限 2x 等 2 项",
        action_hint: "请到 Gate CrossEx 将 OKX_FUTURE_INIT_USDT 杠杆重设为 <= 2x",
        checked_at: "2026-12-22T07:15:00Z",
        leg_a: {
          leg: "A",
          exchange: "okx",
          route_exchange: "gc-okx",
          market_type: "future",
          raw_symbol: "INIT-USDT-SWAP",
          is_gc: true,
          open_side: "buy",
          open_state: "ok",
          open_reason_code: "PUBLIC_AVAILABLE",
          open_title: "正常",
          open_headroom_pct: 12.5,
          open_limit_price: 0.12,
          close_side: "sell",
          close_state: "warning",
          close_reason_code: "PRICE_LIMIT_TIGHT",
          close_headroom_pct: 1.82,
          close_limit_price: 0.1055,
          oi_ratio_pct: 9.6,
          native_max_leverage: 10,
          gc_lookup_status: "matched",
          gc_symbol: "OKX_FUTURE_INIT_USDT",
          gc_state: "live",
          gc_support_cross: true,
          gc_delist_time_ms: null,
          gc_default_leverage: 2,
          gc_tier1_leverage_max: 2,
          gc_effective_tier: 1,
          gc_effective_leverage_max: 2,
          gc_effective_mmr_pct: 28.5,
          gc_max_risk_limit_usdt: 252877,
          gc_target_notional_usdt: 3000,
          gc_account_leverage: 5,
          gc_account_leverage_source: "explicit",
          gc_margin_mode: "CROSS",
          gc_position_qty: null,
          gc_position_notional_usdt: null,
          gc_position_liq_price: null,
          issues: [],
        },
        leg_b: null,
        issues: [
          {
            code: "GC_ACCOUNT_LEVERAGE_EXCEEDS_CAP",
            severity: "blocked",
            layer: "L2_CROSSEX_LIVE",
            scope: "open",
            leg: "A",
            title: "A腿账户杠杆 5x 超 CrossEx 上限 2x",
            detail: "实盘账户 OKX_FUTURE_INIT_USDT 当前杠杆 5x 高于平台首档上限 2x",
            action_hint: "请到 Gate CrossEx 将 OKX_FUTURE_INIT_USDT 杠杆重设为 <= 2x",
          },
          {
            code: "GC_MMR_SPIKE",
            severity: "warning",
            layer: "L1_CROSSEX",
            scope: "open",
            leg: "A",
            title: "A腿 CrossEx MMR 极危(28.5%)",
            detail: "OKX_FUTURE_INIT_USDT 第 1 档维持保证金率已达 28.50%",
            action_hint: "留意强平缓冲与 CrossEx 动态压杠风险",
          },
        ],
      },
    });
    const okCard = makeCard({
      id: "c-ok",
      name: "SOL",
      open_gate: {
        overall_state: "ok",
        open_blocked: false,
        close_blocked: false,
        wants_auto_open: false,
        summary: "双腿门禁与杠杆正常",
        action_hint: "",
        checked_at: "2026-12-22T07:15:00Z",
        leg_a: null,
        leg_b: null,
        issues: [],
      },
    });
    const monitorStatus = {
      enabled: true,
      last_checked_at: "2026-12-22T07:15:00Z",
      poll_seconds: 20,
      layer2_configured: true,
      layer2_source: "env" as const,
      layer2_state: "ok" as const,
      layer2_message: "使用环境变量专属 CrossEx 只读 Key",
      layer2_account_label: "环境变量专属 Key",
      layer2_credential_hint: "****1234",
      total_cards: 2,
      blocked_cards: 1,
      warning_cards: 0,
      ok_cards: 1,
      gc_cards: 1,
      crossex_account: {
        account_mode: "CROSS_EXCHANGE",
        position_mode: "DUAL",
        margin_balance_usdt: 2500,
        maintenance_margin_usdt: 500,
        maintenance_margin_rate: 5.0,
        available_margin_usdt: 2000,
        active_positions_count: 1,
        checked_at: "2026-12-22T07:15:00Z",
      },
      account_issues: [],
    };
    vi.mocked(fetchWebAstroCards).mockResolvedValue({
      cards: [blockedCard, okCard],
      total_count: 2,
      filtered_count: 2,
      fetched_at_ms: Date.now(),
      cache_age_ms: 200,
      switch: makeSwitch(),
      unknown_card_ids: [],
      gate_monitor_status: monitorStatus,
    });
    vi.mocked(refreshWebAstroGateHealth).mockResolvedValue({
      fetched_at_ms: Date.now(),
      refreshed: true,
      monitor_status: monitorStatus,
      cards: [],
    });

    render(<AstroCardsPage />);
    expect(await screen.findByTestId("astro-gate-monitor-capsule")).toBeTruthy();
    expect(screen.getByTestId("astro-gate-monitor-capsule").textContent).toContain("GC 实盘体检: 已连");
    expect(screen.getByTestId("astro-gate-tag-c-init-gate").textContent).toContain("禁开/限杠(2)");
    expect(screen.queryByTestId("astro-gate-tag-c-ok")).toBeNull();

    // 快捷筛选仅看门禁异常
    fireEvent.click(screen.getByTestId("astro-pill-gate-issue"));
    await waitFor(() => {
      expect(screen.queryByTestId("astro-card-c-ok")).toBeNull();
    });
    expect(screen.getByTestId("astro-card-c-init-gate")).toBeTruthy();

    // 点击详情抽屉验证 CrossEx 实盘杠杆与 MMR 诊断
    fireEvent.click(screen.getByRole("button", { name: "查看详情 INIT" }));
    const drawerGate = await screen.findByTestId("astro-drawer-open-gate");
    expect(drawerGate.textContent).toContain("OKX_FUTURE_INIT_USDT");
    expect(drawerGate.textContent).toContain("实盘杠杆 5x(实盘已设)");
    expect(drawerGate.textContent).toContain("MMR 28.5%");
    expect(drawerGate.textContent).toContain("模式 CROSS");

    // 点击「实盘复检」按钮触发 POST /gate-refresh
    fireEvent.click(screen.getByTestId("astro-gate-refresh-btn"));
    await waitFor(() => {
      expect(refreshWebAstroGateHealth).toHaveBeenCalledTimes(1);
    });
  });

  it("P2-2/P1-1 回归：afterInflight 强刷等待旧轮询落地后再补发拉取，巡检关闭时隐藏实盘复检按钮", async () => {
    let resolveFirst!: (val: Awaited<ReturnType<typeof fetchWebAstroCards>>) => void;
    vi.mocked(fetchWebAstroCards)
      .mockImplementationOnce(
        () =>
          new Promise((resolve) => {
            resolveFirst = resolve;
          })
      )
      .mockResolvedValueOnce({
        cards: [makeCard({ id: "c-fresh", name: "ETH" })],
        total_count: 1,
        filtered_count: 1,
        fetched_at_ms: Date.now() + 1000,
        cache_age_ms: 0,
        switch: makeSwitch(),
        unknown_card_ids: [],
        gate_monitor_status: {
          enabled: false,
          last_checked_at: null,
          poll_seconds: 20,
          layer2_configured: false,
          layer2_source: "none",
          layer2_state: "unconfigured",
          layer2_message: "卡片门禁巡检已关闭",
          layer2_account_label: "",
          layer2_credential_hint: "",
          total_cards: 0,
          blocked_cards: 0,
          warning_cards: 0,
          ok_cards: 0,
          gc_cards: 0,
          crossex_account: null,
          account_issues: [],
        },
      });

    const pOld = astroCardsStore.refresh({ silent: true });
    const pAfter = astroCardsStore.refresh({ silent: true, force: true, afterInflight: true });
    resolveFirst({
      cards: [makeCard({ id: "c-old", name: "BTC" })],
      total_count: 1,
      filtered_count: 1,
      fetched_at_ms: Date.now(),
      cache_age_ms: 500,
      switch: makeSwitch(),
      unknown_card_ids: [],
    });
    await Promise.all([pOld, pAfter]);
    expect(fetchWebAstroCards).toHaveBeenCalledTimes(2);
    expect(astroCardsStore.getSnapshot().cards[0].id).toBe("c-fresh");

    // 巡检禁用态渲染页面，实盘复检按钮必须隐藏
    vi.mocked(fetchWebAstroCards).mockResolvedValue({
      cards: [makeCard({ id: "c-fresh", name: "ETH" })],
      total_count: 1,
      filtered_count: 1,
      fetched_at_ms: Date.now(),
      cache_age_ms: 0,
      switch: makeSwitch(),
      unknown_card_ids: [],
      gate_monitor_status: astroCardsStore.getSnapshot().gateMonitorStatus,
    });
    render(<AstroCardsPage />);
    expect(await screen.findByText("ETH")).toBeTruthy();
    expect(screen.queryByTestId("astro-gate-refresh-btn")).toBeNull();
  });

  it("#T069 空仓运行中埋伏卡防接飞刀：网格/表格徽章与详情抽屉切为防飞刀体检且严禁露出平仓/Safe Close", async () => {
    const nowMs = Date.now();
    const ambushCard = makeCard({
      id: "c-ambush-red",
      name: "NVDA",
      type: "FF",
      buy_ex: "hyperliquid",
      sell_ex: "bybit",
      status: true,
      disable_open: false,
      state: "running",
      holding: false,
      open_condition_pct: 0.8,
      close_condition_pct: 0.1,
      guardian: {
        verdict: "WATCH_REDUCE",
        severity: "red",
        label: "🚨 埋伏有雷",
        primary_rule: "A2_DIVIDEND",
        primary_reason: "除息非对称派息风险，建议手动暂停开仓",
        bleed_24h_usdt: null,
        f24_pct: null,
        adverse_dev_pct: null,
        data_degraded: false,
        evidence_count: 1,
        post_close_hygiene: false,
        hygiene_message: "",
        evaluated_at_ms: nowMs,
        watch_role: "ambush_open",
        ambush_rule: "A2_DIVIDEND",
      },
    });
    const ambushDossier: WebAstroGuardianDossier = {
      card_id: "c-ambush-red",
      card_name: "NVDA",
      holding: false,
      verdict: "WATCH_REDUCE",
      severity: "red",
      action_headline: "空仓埋伏有雷：建议手动暂停开仓",
      action_detail: "检测到除息非对称派息风险，开仓即接除息跳空飞刀",
      primary_rule: "A2_DIVIDEND",
      primary_reason: "美股/ETF 除息非对称派息",
      data_degraded: false,
      degraded_reasons: [],
      leg_a_constituents: null,
      leg_b_constituents: null,
      anchor_severed: false,
      anchor_severed_reasons: [],
      accounting: {
        close_spread_now: null,
        real_open_spread: null,
        adverse_dev_pct: null,
        target_close_pct: null,
        f24_pct: null,
        bleed_24h_usdt: null,
        remaining_gross_usdt: null,
        runway_h: null,
        runway_infinite: false,
        notional_a_usdt: null,
        notional_b_usdt: null,
        notional_imbalance_pct: null,
        anchor_overlap_pct: null,
        book_width_pct: null,
        recommended_slippage_buffer_pct: 0,
      },
      evidences: [
        {
          rule_code: "A2_DIVIDEND",
          category: "dividend",
          severity: "red",
          title: "美股/ETF 除息非对称派息",
          detail: "买腿与卖腿派息补偿机制不一致，开仓即接除息跳空飞刀",
          source: "dividend_context",
        },
      ],
      source_health: [
        {
          source: "dividend_context",
          critical: true,
          status: "ok",
          age_s: 5,
          detail: "ok",
        },
      ],
      safe_close: {
        eligible: false,
        block_code: "AMBUSH_EMPTY_POSITION",
        block_reason: "空仓埋伏卡无需平仓",
        recommended_buffer_pct: 0,
        max_buffer_pct: 0,
        active_safe_close_status: "none",
        hygiene_message: "",
      },
      evaluated_at_ms: nowMs,
      watch_role: "ambush_open",
      ambush_rule: "A2_DIVIDEND",
    };
    vi.mocked(fetchWebAstroCards).mockResolvedValue({
      cards: [ambushCard],
      total_count: 1,
      filtered_count: 1,
      fetched_at_ms: nowMs,
      cache_age_ms: 100,
      switch: makeSwitch(),
      unknown_card_ids: [],
    });
    vi.mocked(fetchWebAstroCardGuardian).mockResolvedValue(ambushDossier);

    render(<AstroCardsPage />);
    // 卡片视图命中“🚨 埋伏有雷”徽章
    expect(await screen.findByText("🚨 埋伏有雷")).toBeTruthy();

    // 切到详情抽屉，核对 Tab 标题为“防飞刀体检”，且严禁露出 Safe Close / 24h 失血文案
    fireEvent.click(screen.getByRole("button", { name: "查看详情 NVDA" }));
    const ambushTab = await screen.findByRole("tab", { name: /防飞刀体检/ });
    expect(ambushTab).toBeTruthy();
    fireEvent.click(ambushTab);
    expect(await screen.findByText(/美股\/ETF 除息非对称派息/)).toBeTruthy();
    expect(screen.queryByText(/Safe Close/i)).toBeNull();
    expect(screen.queryByText(/24h.*失血/)).toBeNull();
    expect(screen.queryByText(/持仓保镖/)).toBeNull();
  });
});
