import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import {
  AstroCardApiError,
  commitWebAstroCard,
  fetchWebAstroCards,
  fetchWebAstroOps,
  previewWebAstroCard,
  reconcileWebAstroOp,
  updateWebAstroSwitch,
  type WebAstroCard,
  type WebAstroCardPreviewResponse,
  type WebAstroSwitchStatus,
} from "../api/astroCards";
import {
  getTriageDossier,
  listAstroDrafts,
  listTriageMutes,
  listTriageSignals,
  type TriageDossierResponse,
} from "../api/triage";
import { getFeatures, getFloatingWatchSettings } from "../api/client";
import { AppShell } from "../components/AppShell";
import { AstroCardConfirmModal } from "../components/astro/AstroCardConfirmModal";
import { astroCardsStore } from "../stores/astroCardsStore";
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
    previewWebAstroCard: vi.fn(),
    commitWebAstroCard: vi.fn(),
    reconcileWebAstroOp: vi.fn(),
    fetchWebAstroOps: vi.fn(),
    fetchWebAstroSwitch: vi.fn(),
    updateWebAstroSwitch: vi.fn(),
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
    astroCardsStore.resetForTest();
    window.localStorage.clear();
    vi.mocked(getFeatures).mockResolvedValue({ disabled: [] });
    vi.mocked(getFloatingWatchSettings).mockResolvedValue({
      enabled: false,
      pinned_symbols: [],
    } as never);
    vi.mocked(fetchWebAstroOps).mockResolvedValue({ ops: [], total_returned: 0 });
  });

  afterEach(() => {
    astroCardsStore.resetForTest();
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
});
