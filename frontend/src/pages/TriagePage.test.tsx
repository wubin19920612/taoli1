import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import {
  TriageApiError,
  clearFinishedAstroDrafts,
  confirmWebAstroDraft,
  deleteTriageSentinel,
  getAstroDraft,
  getTriageAmbush,
  getTriageDossier,
  getTriagePricePerformance,
  listAstroDrafts,
  listTriageMutes,
  listTriageSentinels,
  listTriageSignals,
  muteTriageRoute,
  previewWebAstroDraft,
  removeTriageMute,
  submitTriageFeedbackLabel,
  toggleTriagePinnedRoute,
  toggleTriageWatchlist,
  updateTriageSentinelRadarSettings,
  upsertTriageSentinel,
  type ArbSentinelItem,
  type ArbSentinelRadarStatus,
  type AstroDraftRecord,
  type TriageDossierResponse,
  type TriageSignalItem,
  type TriageSignalsResponse
} from "../api/triage";
import {
  createIndexComponentWatchItem,
  deleteIndexComponentWatchItem,
  getAstroStatus,
  getFeatures,
  getFloatingWatchSettings,
  getIndexComponentAutoWatch,
  listIndexComponentChanges,
  listIndexComponentSnapshots,
  listIndexComponentWatchlist
} from "../api/client";
import { AppShell } from "../components/AppShell";
import { formatMuteRemaining, parseCustomMuteHours } from "../utils/triageMutes";
import {
  AstroDraftDrawer,
  buildDossierRouteIdentityKey,
  type AstroDraftPresetOverride
} from "../components/triage/AstroDraftDrawer";
import { resetQuickCreateLocksForTest } from "../components/triage/quickCreatePausedCard";
import { TriagePage } from "./TriagePage";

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

vi.mock("../api/triage", async () => {
  const actual = await vi.importActual<typeof import("../api/triage")>("../api/triage");
  return {
    ...actual,
    listTriageSignals: vi.fn(),
    listTriageMutes: vi.fn(),
    listTriageSentinels: vi.fn(),
    upsertTriageSentinel: vi.fn(),
    deleteTriageSentinel: vi.fn(),
    updateTriageSentinelRadarSettings: vi.fn(),
    getTriageAmbush: vi.fn(),
    getTriageDossier: vi.fn(),
    muteTriageRoute: vi.fn(),
    removeTriageMute: vi.fn(),
    submitTriageFeedbackLabel: vi.fn(),
    toggleTriagePinnedRoute: vi.fn(),
    toggleTriageWatchlist: vi.fn(),
    listAstroDrafts: vi.fn(),
    clearFinishedAstroDrafts: vi.fn(),
    getAstroDraft: vi.fn(),
    getTriagePricePerformance: vi.fn(),
    previewWebAstroDraft: vi.fn(),
    confirmWebAstroDraft: vi.fn()
  };
});

vi.mock("../api/client", async () => {
  const actual = await vi.importActual<typeof import("../api/client")>("../api/client");
  return {
    ...actual,
    getAstroStatus: vi.fn(),
    getFeatures: vi.fn(),
    getFloatingWatchSettings: vi.fn(),
    listIndexComponentWatchlist: vi.fn(),
    getIndexComponentAutoWatch: vi.fn(),
    createIndexComponentWatchItem: vi.fn(),
    deleteIndexComponentWatchItem: vi.fn(),
    listIndexComponentChanges: vi.fn(),
    listIndexComponentSnapshots: vi.fn()
  };
});

const NOW_MS = Date.UTC(2026, 11, 15, 12, 0, 0);

function makeSignalsResp(): TriageSignalsResponse {
  return {
    generated_at_ms: NOW_MS,
    event_intel_health: {
      configured: true,
      available: true,
      stale: false,
      age_seconds: 6.2,
      writer_healthy: true
    },
    actionable: [
      {
        signal_id: "sig-sol-1",
        signal_key: "semi:spread_reversion:SOLUSDT:FF:binance:future:main:bybit:future:main",
        strategy_type: "SPREAD_REVERSION",
        tier: "ACTIONABLE",
        symbol: "SOLUSDT",
        pair_type: "FF",
        route: {
          symbol: "SOLUSDT",
          pair_type: "FF",
          buy_exchange: "binance",
          buy_market_type: "future",
          sell_exchange: "bybit",
          sell_market_type: "future"
        },
        metrics: { executable_open_pct: 1.24, net_edge_pct: 0.88, max_positive_edge_usdt: 1500 },
        red_flags: [],
        score: 86,
        expires_at_ms: NOW_MS + 120_000,
        created_at_ms: NOW_MS - 5_000
      },
      {
        signal_id: "sig-eth-2",
        signal_key: "semi:funding_carry:ETHUSDT:FF:okx:future:main:bybit:future:main:1",
        strategy_type: "FUNDING_CARRY",
        tier: "ACTIONABLE",
        symbol: "ETHUSDT",
        pair_type: "FF",
        route: {
          symbol: "ETHUSDT",
          pair_type: "FF",
          buy_exchange: "okx",
          buy_market_type: "future",
          sell_exchange: "bybit",
          sell_market_type: "future"
        },
        metrics: { open_spread_pct: -0.18, net_edge_pct: 0.42 },
        red_flags: [],
        score: 79,
        expires_at_ms: NOW_MS + 600_000,
        created_at_ms: NOW_MS - 10_000
      }
    ],
    watch: []
  };
}

function makeDossier(overrides: Partial<TriageDossierResponse> = {}): TriageDossierResponse {
  return {
    generated_at_ms: NOW_MS,
    quote_age_ms: 820,
    signal_id: "sig-sol-1",
    draft_id: null,
    route: {
      symbol: "SOLUSDT",
      pair_type: "FR",
      buy_exchange: "binance",
      buy_market_type: "future",
      buy_raw_symbol: "SOLUSDT",
      buy_hl_dex: null,
      sell_exchange: "bybit",
      sell_market_type: "future",
      sell_raw_symbol: "SOLUSDT",
      sell_hl_dex: null,
      open_spread_pct: 1.28,
      close_spread_pct: 0.12,
      fee_adjusted_open_pct: 1.12,
      buy_ask: 180.0,
      sell_bid: 182.3
    },
    verdict: {
      status: "ok",
      fetched_at_ms: NOW_MS,
      strategy_type: "SPREAD_REVERSION",
      level: "GREEN_FOCUS",
      label: "核心门禁通过，可重点评估",
      muted: false,
      hard_flags: [],
      soft_warnings: []
    },
    depth_ladder: {
      status: "ok",
      fetched_at_ms: NOW_MS,
      error: "",
      buy_depth_usdt: 8200,
      sell_depth_usdt: 6400,
      min_depth_usdt: 6400,
      buy_book_age_ms: 210,
      sell_book_age_ms: 280,
      max_positive_edge_usdt: 2000,
      tiers: [
        {
          notional_usdt: 200,
          buy_filled_usdt: 200,
          sell_filled_usdt: 200,
          fully_filled: true,
          buy_vwap: 180.01,
          sell_vwap: 182.29,
          executable_open_pct: 1.26,
          slippage_loss_pct: 0.02,
          cost_pct: 0.16,
          funding_edge_pct: 0.01,
          net_edge_pct: 1.11
        },
        {
          notional_usdt: 500,
          buy_filled_usdt: 500,
          sell_filled_usdt: 500,
          fully_filled: true,
          buy_vwap: 180.03,
          sell_vwap: 182.25,
          executable_open_pct: 1.23,
          slippage_loss_pct: 0.05,
          cost_pct: 0.16,
          funding_edge_pct: 0.01,
          net_edge_pct: 1.08
        }
      ]
    },
    venue_anchor: {
      status: "ok",
      fetched_at_ms: NOW_MS,
      healthy_venue_count: 4,
      reference_median_price: 180.05,
      outlier_leg: "sell",
      buy_dev_bps: -2.5,
      sell_dev_bps: 124.9,
      ladder: [
        {
          exchange: "binance",
          market_type: "future",
          raw_symbol: "SOLUSDT",
          dex: null,
          bid: 179.98,
          ask: 180.02,
          mid: 180.0,
          age_ms: 400,
          is_buy_leg: true,
          is_sell_leg: false,
          excluded_from_anchor: false,
          dev_from_median_bps: -2.8
        },
        {
          exchange: "bybit",
          market_type: "future",
          raw_symbol: "SOLUSDT",
          dex: null,
          bid: 182.28,
          ask: 182.32,
          mid: 182.3,
          age_ms: 420,
          is_buy_leg: false,
          is_sell_leg: true,
          excluded_from_anchor: false,
          dev_from_median_bps: 124.9
        }
      ]
    },
    spread_history: {
      status: "ok",
      fetched_at_ms: NOW_MS,
      source: "opportunity_history",
      hours: 24,
      points: [
        [NOW_MS - 3_600_000, 0.15],
        [NOW_MS - 1_800_000, 0.22],
        [NOW_MS - 60_000, 1.25]
      ],
      stats: { sample_count: 48, p10: 0.05, p50: 0.18, p90: 0.45, current_percentile: 99.0 },
      baseline: {
        sample_count: 48,
        span_minutes: 720,
        p10: 0.05,
        p50: 0.18,
        p90: 0.45,
        min: -0.02,
        max: 1.25,
        current_percentile: 99.0,
        delta_from_p50_pct: 1.1,
        new_listing_no_baseline: false
      }
    },
    funding_and_events: {
      status: "ok",
      fetched_at_ms: NOW_MS,
      buy_funding_rate_pct: 0.01,
      sell_funding_rate_pct: 0.02,
      buy_next_funding_pct: 0.01,
      sell_next_funding_pct: 0.02,
      buy_interval_hours: 8,
      sell_interval_hours: 8,
      current_cycle_edge_pct: 0.01,
      next_cycle_edge_pct: 0.01,
      immediate_settlement: {
        ok: true,
        next_settlement_time: "2026-12-15T16:00:00Z",
        minutes_to_settlement: 45,
        immediate_net_cashflow_pct: 0.01,
        long_settles_next: true,
        short_settles_next: true,
        conservative_expected_pnl_pct: 0.85,
        reason: ""
      },
      event_intel: {
        symbol: "SOL",
        available: true,
        stale: false,
        age_seconds: 5,
        writer_healthy: true,
        downgrade_to_watch: false,
        red_flags: [],
        active_events: []
      },
      recent_announcements: [],
      news_status: "ok",
      news_error: ""
    },
    astro_context: {
      status: "ok",
      fetched_at_ms: NOW_MS,
      error: "",
      same_symbol_cards: [
        {
          id: "card-paused-1",
          name: "SOL-SOL",
          type: "FR",
          buyEx: "binance",
          sellEx: "bybit",
          status: false,
          disableOpen: true,
          disableClose: false,
          openPosition: "0.992032",
          closePosition: "0.999000",
          aExPosition: "0",
          bExPosition: "0"
        }
      ],
      conflict_preview: {
        action: "UPDATE_PAUSED_EMPTY",
        existing_card_id: "card-paused-1",
        existing_card_name: "SOL-SOL",
        reason: "命中同路线空仓暂停卡（SOL-SOL），将走原地更新（免触发 Astro 重载）"
      },
      recommended_params: {
        strategy_type: "SPREAD_REVERSION",
        strategy_intent: "SPREAD_REVERSION",
        pair_type: "FR",
        pair_name: "SOL-SOL",
        card_variant: "non_gc",
        available_variants: ["non_gc", "gc"],
        open_spread_pct: 1.18,
        close_spread_pct: 0.23,
        disable_close: false,
        max_trade_usdt: 500,
        min_notional: 20,
        max_notional: 30,
        leverage: 2,
        regression_value: "1",
        can_create_paused: true,
        rationale: ["开仓线按 500U 实时 VWAP(+1.23%) 留 0.05% 吃单余量设为 +1.18%"],
        warnings: [],
        global_defaults: {
          max_trade_usdt: 3000,
          min_notional: 20,
          max_notional: 30,
          leverage: 5,
          card_variant: "gc"
        }
      }
    },
    ...overrides
  };
}

function makePreviewDraft(overrides: Partial<AstroDraftRecord> = {}): AstroDraftRecord {
  const now = Date.now();
  return {
    draft_id: "draft-1234567890ab",
    source: "web_session",
    signal_id: "sig-sol-1",
    pair_name: "SOL-SOL",
    pair_type: "FR",
    expected_action: "UPDATE_PAUSED_EMPTY",
    expected_card_id: "card-paused-1",
    strategy_intent: "SPREAD_REVERSION",
    open_spread_pct: "1.18",
    close_spread_pct: "0.23",
    authoritative_pair: {
      name: "SOL-SOL",
      type: "FR",
      buyEx: "binance",
      sellEx: "bybit",
      status: false,
      disableOpen: true,
      disableClose: false,
      openPosition: "0.988269",
      closePosition: "0.997703",
      maxTradeUSDT: "500",
      minNotional: "20",
      maxNotional: "30",
      leverage: "2",
      regressionValue: "1",
      rateMultiply: "1"
    },
    diff: [
      { field: "openPosition", label: "开仓阈值", old: "0.992032", new: "0.988269" },
      { field: "closePosition", label: "清仓阈值", old: "0.999000", new: "0.997703" }
    ],
    warnings: [],
    created_at_ms: now,
    expires_at_ms: now + 120_000,
    remaining_sec: 120,
    expired: false,
    status: "pending",
    result_message: "",
    confirmed_at_ms: null,
    in_reload_blackout: false,
    ...overrides
  };
}

describe("TriagePage & AstroDraftDrawer (Phase 2)", () => {
  beforeEach(() => {
    resetQuickCreateLocksForTest();
    vi.mocked(listTriageSignals).mockReset().mockResolvedValue(makeSignalsResp());
    vi.mocked(listTriageMutes).mockReset().mockResolvedValue({ items: [], total: 0, permanent_count: 0 });
    vi.mocked(listTriageSentinels).mockReset().mockResolvedValue({
      max_symbols: 20,
      active_count: 0,
      notifier_ready: true,
      items: []
    });
    vi.mocked(upsertTriageSentinel).mockReset();
    vi.mocked(deleteTriageSentinel).mockReset();
    vi.mocked(listAstroDrafts).mockReset().mockResolvedValue([]);
    vi.mocked(getTriageDossier).mockReset().mockResolvedValue(makeDossier());
    vi.mocked(muteTriageRoute).mockReset();
    vi.mocked(removeTriageMute).mockReset();
    vi.mocked(getAstroDraft).mockReset();
    vi.mocked(previewWebAstroDraft).mockReset();
    vi.mocked(confirmWebAstroDraft).mockReset();
    vi.mocked(getAstroStatus).mockReset().mockResolvedValue({
      enabled: true,
      dry_run_only: false,
      base_url: "http://astro.local",
      connected: true
    } as never);
    vi.mocked(getFeatures).mockReset().mockResolvedValue({ disabled: [] } as never);
    vi.mocked(getFloatingWatchSettings).mockReset().mockResolvedValue({ symbols: [], pair_ids: [] } as never);
    vi.mocked(listIndexComponentWatchlist).mockReset().mockResolvedValue([]);
    vi.mocked(getIndexComponentAutoWatch).mockReset().mockResolvedValue({
      enabled: false,
      items: [],
      error: null
    });
    vi.mocked(listIndexComponentChanges).mockReset().mockResolvedValue([]);
    vi.mocked(listIndexComponentSnapshots).mockReset().mockResolvedValue([]);
    vi.mocked(createIndexComponentWatchItem).mockReset().mockImplementation(async (item) => ({
      id: `watch-${item.symbol}`,
      symbol: item.symbol,
      note: item.note ?? null,
      created_at: new Date(NOW_MS).toISOString()
    }));
    vi.mocked(deleteIndexComponentWatchItem).mockReset().mockResolvedValue(undefined);
    window.history.replaceState({}, "", "/");
  });

  it("renders 6-block dossier, handles partial degradation cleanly, and supports 2h mute", async () => {
    const degradedDossier = makeDossier({
      depth_ladder: {
        status: "degraded",
        fetched_at_ms: NOW_MS,
        error: "bybit 盘口超时(2s)",
        buy_depth_usdt: null,
        sell_depth_usdt: null,
        min_depth_usdt: null,
        buy_book_age_ms: null,
        sell_book_age_ms: null,
        max_positive_edge_usdt: 0,
        tiers: []
      },
      astro_context: {
        ...makeDossier().astro_context,
        status: "degraded",
        error: "Astro 卡片列表超时(1.5s)"
      },
      funding_and_events: {
        ...makeDossier().funding_and_events,
        event_intel: {
          ...makeDossier().funding_and_events.event_intel,
          stale: true,
          age_seconds: 48
        }
      }
    });
    vi.mocked(getTriageDossier).mockResolvedValueOnce(degradedDossier);
    vi.mocked(muteTriageRoute).mockResolvedValueOnce({
      ok: true,
      symbol: "SOLUSDT",
      buy_exchange: "binance",
      sell_exchange: "bybit",
      expires_at: "2026-12-15T14:00:00Z",
      dismissed_signals: 1
    });

    render(<TriagePage />);

    // 1) 自动选中首条信号并渲染 6 区块及三处局部降级横幅（无白屏）
    expect(await screen.findByText("半自动套利 · 一屏研判台")).toBeTruthy();
    expect(await screen.findByText(/bybit 盘口超时/)).toBeTruthy();
    expect(screen.getByText(/Astro 卡片列表超时/)).toBeTruthy();
    expect(screen.getByText(/Event-Intel 事件防雷源失联（48s）/)).toBeTruthy();
    expect(screen.getByLabelText("历史价差分布曲线")).toBeTruthy();

    // 2) 通过「静音 / 拉黑」下拉菜单一键静音 2h 调用后端并刷新
    fireEvent.click(screen.getByRole("button", { name: /静音 \/ 拉黑/ }));
    fireEvent.click(await screen.findByText("静音 2h"));
    await waitFor(() => {
      expect(muteTriageRoute).toHaveBeenCalledWith(
        expect.objectContaining({
          symbol: "SOLUSDT",
          buy_exchange: "binance",
          sell_exchange: "bybit",
          duration_hours: 2
        })
      );
    });
  });

  it("walks UPDATE_PAUSED_EMPTY preview -> diff -> invalidation on edit -> dry_run & live confirm", async () => {
    const draft = makePreviewDraft();
    vi.mocked(previewWebAstroDraft).mockResolvedValue(draft);
    vi.mocked(confirmWebAstroDraft)
      .mockResolvedValueOnce({
        ok: true,
        dry_run: true,
        action: "UPDATE_PAUSED_EMPTY",
        message: "dry-run 权威重算通过，未写入 Astro",
        draft
      })
      .mockResolvedValueOnce({
        ok: true,
        dry_run: false,
        action: "UPDATE_PAUSED_EMPTY",
        card_id: "card-paused-1",
        pair_type: "FR",
        pair_name: "SOL-SOL",
        buy_ex: "binance",
        sell_ex: "bybit",
        astro_section_hint: "位于 Astro 后台「FR（比率合约）」分区 · 暂停态",
        message: "已原地更新空仓暂停卡 SOL-SOL（id=card-paused-1，未触发重载）",
        draft: { ...draft, status: "confirmed", result_message: "已原地更新" }
      });

    render(<TriagePage />);
    const openBtn = await screen.findByTestId("triage-hero-open-drawer-btn");
    fireEvent.click(openBtn);

    // 点击仅预览 / 演练
    const previewBtn = await screen.findByRole("button", { name: /仅预览 \/ 演练/ });
    fireEvent.click(previewBtn);

    // 校验原地更新免重载横幅与旧值 -> 新值 Diff 表
    expect(await screen.findByText(/命中同路线空仓暂停卡（id=card-paused-1）/)).toBeTruthy();
    expect(screen.getAllByText("0.992032").length).toBeGreaterThanOrEqual(1);
    expect(screen.getAllByText("0.988269").length).toBeGreaterThanOrEqual(2);

    // 修改任意参数（如卡片名）必须立即作废旧预览，防提交过期参数
    const nameInput = screen.getByLabelText("Astro 卡片名");
    fireEvent.change(nameInput, { target: { value: "SOL-SOL2" } });
    await waitFor(() => {
      expect(screen.queryByText(/第二步：核对权威草案并二次确认/)).toBeNull();
    });

    // 重新生成预览 -> 演练校验 dry_run -> 填入确认名 -> 确认原地更新
    fireEvent.change(nameInput, { target: { value: "SOL-SOL" } });
    fireEvent.click(screen.getByRole("button", { name: /仅预览 \/ 演练/ }));
    expect(await screen.findByText(/第二步：核对权威草案并二次确认/)).toBeTruthy();

    fireEvent.click(screen.getByRole("button", { name: /演练校验/ }));
    expect(await screen.findByText(/演练校验通过（未写入 Astro）/)).toBeTruthy();

    const liveBtn = screen.getByRole("button", { name: /确认原地更新暂停卡/ }) as HTMLButtonElement;
    expect(liveBtn.disabled).toBe(true);

    fireEvent.click(screen.getByRole("button", { name: /填入 SOL-SOL/ }));
    expect(liveBtn.disabled).toBe(false);
    fireEvent.click(liveBtn);

    await waitFor(() => {
      expect(confirmWebAstroDraft).toHaveBeenLastCalledWith(
        draft.draft_id,
        expect.objectContaining({
          confirm_pair_name: "SOL-SOL",
          expected_action: "UPDATE_PAUSED_EMPTY",
          dry_run: false
        })
      );
    });
    expect(await screen.findByText(/已原地更新空仓暂停卡 SOL-SOL/)).toBeTruthy();
  });

  it("handles 409 conflict, reload blackout ack, and unknown fail-closed lockout", async () => {
    vi.mocked(previewWebAstroDraft)
      .mockRejectedValueOnce(
        new TriageApiError("已存在同路线运行中卡片", 409, {
          action: "BLOCKED_ACTIVE_OR_HOLDING",
          existing_card_id: "run-99",
          existing_card_name: "SOL-SOL"
        })
      )
      .mockResolvedValueOnce(
        makePreviewDraft({
          draft_id: "draft-blackout-01",
          expected_action: "CREATE_PAUSED",
          expected_card_id: null,
          diff: [],
          in_reload_blackout: true
        })
      );
    vi.mocked(confirmWebAstroDraft).mockRejectedValueOnce(
      new TriageApiError("add_pair 异常且回查未见匹配卡，已标记 unknown 严禁盲重试", 409)
    );

    render(<TriagePage />);
    fireEvent.click(await screen.findByTestId("triage-hero-open-drawer-btn"));

    // 1) 409 冲突展示卡片 ID 并阻断
    fireEvent.click(await screen.findByRole("button", { name: /仅预览 \/ 演练/ }));
    expect(await screen.findByText(/已阻断：Astro 存在同路线冲突卡片/)).toBeTruthy();
    expect(screen.getByText(/run-99/)).toBeTruthy();

    // 2) 死线重载禁窗必须显式勾选 force_reload_ack 才解锁，且遇 unknown 后永久锁死重试
    fireEvent.click(screen.getByRole("button", { name: /仅预览 \/ 演练/ }));
    expect(await screen.findByText(/force_reload_ack/)).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: /填入 SOL-SOL/ }));
    const createBtn = screen.getByRole("button", { name: /确认创建暂停态 Astro 卡/ }) as HTMLButtonElement;
    expect(createBtn.disabled).toBe(true);

    fireEvent.click(screen.getByRole("checkbox"));
    expect(createBtn.disabled).toBe(false);
    fireEvent.click(createBtn);

    expect(await screen.findByText(/上笔提交状态未明 \(unknown\) — 已锁死防盲重试/)).toBeTruthy();
    expect(createBtn.disabled).toBe(true);
  });

  it("routes /triage?signal_id=... via AppShell and loads static event_intel_hmac draft via draft_id", async () => {
    const staticDraft = makePreviewDraft({
      draft_id: "evt-draft-00112233",
      source: "event_intel_hmac",
      pair_name: "URNM-URNMSTOCK",
      expected_action: "CREATE_PAUSED",
      diff: []
    });
    vi.mocked(getAstroDraft).mockResolvedValueOnce(staticDraft);
    window.history.replaceState({}, "", "/triage?draft_id=evt-draft-00112233");

    render(<AppShell />);

    // AppShell 识别 /triage 路径并加载 TriagePage + 自动打开静态草案确认抽屉
    expect(await screen.findByText("静态暂停卡草案确认", {}, { timeout: 5000 })).toBeTruthy();
    const drawer = screen.getByRole("dialog");
    expect(within(drawer).getAllByText(/URNM-URNMSTOCK/).length).toBeGreaterThanOrEqual(2);
    expect(within(drawer).getByText(/no_deadline_confirmed/)).toBeTruthy();
  });

  it("blocks live confirm under dry_run_only and disables CTA when can_create_paused is false", async () => {
    // 1) 反向 SF 推荐端标记 can_create_paused=false -> 主按钮禁用
    const revSfDossier = makeDossier({
      astro_context: {
        ...makeDossier().astro_context,
        conflict_preview: {
          action: "CREATE_PAUSED",
          existing_card_id: null,
          existing_card_name: null,
          reason: "反向 SF 不可建"
        },
        recommended_params: {
          ...makeDossier().astro_context.recommended_params!,
          pair_type: "SF",
          can_create_paused: false,
          warnings: ["反向 SF（买合约卖现货）暂不支持半自动建暂停卡"]
        }
      }
    });
    vi.mocked(getTriageDossier).mockResolvedValueOnce(revSfDossier);
    const { unmount } = render(<TriagePage />);
    const ctaBtn = (await screen.findByTestId("triage-hero-create-btn")) as HTMLButtonElement;
    expect(ctaBtn.disabled).toBe(true);
    unmount();

    // 2) dry_run_only=true -> 真实提交禁用，演练校验 dry_run 保持可用
    vi.mocked(getTriageDossier).mockResolvedValueOnce(makeDossier());
    vi.mocked(getAstroStatus).mockResolvedValueOnce({
      enabled: true,
      dry_run_only: true,
      base_url: "http://astro.local",
      connected: true
    } as never);
    const draft = makePreviewDraft();
    vi.mocked(previewWebAstroDraft).mockResolvedValueOnce(draft);
    vi.mocked(confirmWebAstroDraft).mockResolvedValueOnce({
      ok: true,
      dry_run: true,
      action: "UPDATE_PAUSED_EMPTY",
      message: "dry-run OK",
      draft
    });

    render(<TriagePage />);
    fireEvent.click(await screen.findByTestId("triage-hero-open-drawer-btn"));
    expect(await screen.findByText(/ASTRO_DRY_RUN_ONLY=true/)).toBeTruthy();
    expect((screen.getByRole("button", { name: /一键创建暂停卡/ }) as HTMLButtonElement).disabled).toBe(true);
    fireEvent.click(screen.getByRole("button", { name: /仅预览 \/ 演练/ }));
    await screen.findByText(/第二步：核对权威草案并二次确认/);
    fireEvent.click(screen.getByRole("button", { name: /填入 SOL-SOL/ }));

    const liveBtn = screen.getByRole("button", { name: /确认原地更新暂停卡/ }) as HTMLButtonElement;
    const dryBtn = screen.getByRole("button", { name: /演练校验/ }) as HTMLButtonElement;
    expect(liveBtn.disabled).toBe(true);
    expect(dryBtn.disabled).toBe(false);
    fireEvent.click(dryBtn);
    expect(await screen.findByText(/演练校验通过（未写入 Astro）/)).toBeTruthy();
  });

  it("ignores stale out-of-order dossier responses on rapid signal switching", async () => {
    let resolveFirst!: (val: TriageDossierResponse) => void;
    const firstPromise = new Promise<TriageDossierResponse>((resolve) => {
      resolveFirst = resolve;
    });
    const ethDossier = makeDossier({
      signal_id: "sig-eth-2",
      route: {
        ...makeDossier().route,
        symbol: "ETHUSDT",
        buy_exchange: "okx",
        sell_exchange: "bybit"
      }
    });

    vi.mocked(getTriageDossier)
      .mockReturnValueOnce(firstPromise)
      .mockResolvedValueOnce(ethDossier);

    render(<TriagePage />);
    // 等待左侧列表渲染后迅速切到第二条 ETHUSDT
    const ethBtn = await screen.findByRole("button", { name: /ETHUSDT/ });
    fireEvent.click(ethBtn);

    // ETHUSDT 研判单先落地
    expect(await screen.findByRole("heading", { name: "ETHUSDT" })).toBeTruthy();

    // 迟到的第一条 SOLUSDT 响应返回，必须被序列号守卫丢弃，绝不回滚覆盖当前 ETHUSDT
    resolveFirst(makeDossier());
    await waitFor(() => {
      expect(screen.getByRole("heading", { name: "ETHUSDT" })).toBeTruthy();
    });
    expect(screen.queryByRole("heading", { name: "SOLUSDT" })).toBeNull();
  });

  it("redteam: propagates deadline_ms, aborts in-flight preview on edit/null, locks unknown on 502, preserves receipt on same-route refresh, and clears stale dossier on switch error", async () => {
    const deadlineMs = NOW_MS + 60_000;
    window.history.replaceState({}, "", `/triage?signal_id=sig-sol-1&deadline_ms=${deadlineMs}`);

    // 1) 在途 preview 竞态 + InputNumber 清空为 null 作废旧草案
    let resolveLatePreview!: (d: AstroDraftRecord) => void;
    const latePreviewPromise = new Promise<AstroDraftRecord>((resolve) => {
      resolveLatePreview = resolve;
    });
    const pepeDossier = makeDossier({
      spread_history: {
        ...makeDossier().spread_history,
        source: "local_opportunity_history"
      },
      astro_context: {
        ...makeDossier().astro_context,
        recommended_params: {
          ...makeDossier().astro_context.recommended_params!,
          pair_type: "FR",
          pair_name: "1000PEPE-PEPE",
          regression_value: "0.001"
        }
      }
    });
    vi.mocked(getTriageDossier)
      .mockResolvedValueOnce(pepeDossier)
      .mockRejectedValueOnce(new TriageApiError("未找到对应的半自动信号", 404));

    const draft502 = makePreviewDraft({
      draft_id: "draft-502-lock",
      pair_name: "1000PEPE-PEPE",
      expected_action: "UPDATE_PAUSED_EMPTY"
    });
    vi.mocked(previewWebAstroDraft)
      .mockReturnValueOnce(latePreviewPromise)
      .mockResolvedValueOnce(draft502);
    vi.mocked(confirmWebAstroDraft).mockRejectedValueOnce(
      new TriageApiError("原地更新异常（502）", 502)
    );

    render(<TriagePage />);
    expect(await screen.findByText("本地历史库")).toBeTruthy();

    fireEvent.click(await screen.findByTestId("triage-hero-open-drawer-btn"));

    // 跨倍率 1000PEPE-PEPE 禁用 FF 选项
    const ffRadio = screen.getByRole("radio", { name: /FF/ }) as HTMLInputElement;
    expect(ffRadio.disabled).toBe(true);

    // 触发预览后，在响应返回前清空开仓价差 -> 必立即作废且阻断按钮，迟到响应被丢弃
    const previewBtn = screen.getByRole("button", { name: /仅预览 \/ 演练/ }) as HTMLButtonElement;
    fireEvent.click(previewBtn);
    const openSpreadInput = screen.getByLabelText("开仓价差");
    fireEvent.change(openSpreadInput, { target: { value: "" } });
    expect(previewBtn.disabled).toBe(true);

    resolveLatePreview(draft502);
    await waitFor(() => {
      expect(screen.queryByText(/第二步：核对权威草案并二次确认/)).toBeNull();
    });

    // 重新填入有效价差 -> 生成预览透传 deadline_ms -> 真实提交遇 502 必须锁死 unknown 且禁用重刷预览
    fireEvent.change(openSpreadInput, { target: { value: "1.18" } });
    fireEvent.click(previewBtn);
    expect(await screen.findByText(/第二步：核对权威草案并二次确认/)).toBeTruthy();
    expect(previewWebAstroDraft).toHaveBeenLastCalledWith(
      expect.objectContaining({ deadline_ms: deadlineMs }),
      expect.any(AbortSignal)
    );

    fireEvent.click(screen.getByRole("button", { name: /填入 1000PEPE-PEPE/ }));
    fireEvent.click(screen.getByRole("button", { name: /确认原地更新暂停卡/ }));
    expect(await screen.findByText(/上笔提交状态未明 \(unknown\) — 已锁死防盲重试/)).toBeTruthy();
    expect((screen.getByRole("button", { name: /仅预览 \/ 演练/ }) as HTMLButtonElement).disabled).toBe(true);
    expect((screen.getByRole("button", { name: /一键创建暂停卡/ }) as HTMLButtonElement).disabled).toBe(true);

    // 切换到另一信号且后端返回 404：立即清空旧 SOLUSDT 研判单，防止对旧标的误操作
    fireEvent.click(screen.getByRole("button", { name: /关闭/ }));
    const ethBtn = screen.getByRole("button", { name: /ETHUSDT/ });
    fireEvent.click(ethBtn);
    expect(await screen.findByText(/加载研判单失败/)).toBeTruthy();
    expect(screen.queryByRole("heading", { name: "SOLUSDT" })).toBeNull();
  });

  it("opt-v1: validates max_notional <= max_trade_usdt, supports global preset switch, alt_routes switching, and highlights card_id + FR section in receipt", async () => {
    const sigWithAlts = makeSignalsResp();
    sigWithAlts.actionable[0].metrics = {
      ...sigWithAlts.actionable[0].metrics,
      conservative_net_edge_pct: 0.92,
      max_positive_edge_usdt: 4200,
      volume_24h_usdt: 5_400_000,
      alt_routes: [
        {
          symbol: "SOLUSDT",
          pair_type: "FF",
          strategy_type: "SPREAD_REVERSION",
          buy_exchange: "okx",
          buy_market_type: "future",
          buy_raw_symbol: "SOL-USDT-SWAP",
          buy_hl_dex: null,
          sell_exchange: "hyperliquid",
          sell_market_type: "future",
          sell_raw_symbol: "xyz:SOL",
          sell_hl_dex: "xyz",
          executable_open_pct: 1.05,
          net_edge_pct: 0.78,
          max_positive_edge_usdt: 2100,
          score: 72
        }
      ]
    };
    vi.mocked(listTriageSignals).mockResolvedValue(sigWithAlts);
    const createdDraft = makePreviewDraft({
      draft_id: "draft-created-99",
      expected_action: "CREATE_PAUSED",
      expected_card_id: null,
      diff: []
    });
    vi.mocked(previewWebAstroDraft).mockResolvedValue(createdDraft);
    vi.mocked(confirmWebAstroDraft).mockResolvedValue({
      ok: true,
      dry_run: false,
      action: "CREATE_PAUSED",
      card_id: "GRoy9NFovQ",
      pair_type: "FR",
      pair_name: "SOL-SOL",
      buy_ex: "binance",
      sell_ex: "gc-bybit",
      astro_section_hint: "位于 Astro 后台「FR（比率合约）」分区 · 暂停态（status=false, disableOpen=true）",
      message: "已安全创建暂停态 Astro 卡 SOL-SOL（分区 FR · binance → gc-bybit · ID: GRoy9NFovQ）",
      draft: { ...createdDraft, status: "confirmed", expected_card_id: "GRoy9NFovQ" }
    });

    render(<TriagePage />);
    expect(await screen.findByText("+1 备选路线")).toBeTruthy();

    // 1) 点击备选路线按钮应透传 raw_symbol 与 hl_dex 请求对应研判单
    fireEvent.click(screen.getByRole("button", { name: /切至 okx→hyperliquid/ }));
    await waitFor(() => {
      expect(getTriageDossier).toHaveBeenLastCalledWith(
        expect.objectContaining({
          symbol: "SOLUSDT",
          buy_exchange: "okx",
          buy_raw_symbol: "SOL-USDT-SWAP",
          sell_exchange: "hyperliquid",
          sell_raw_symbol: "xyz:SOL",
          sell_hl_dex: "xyz"
        }),
        expect.any(AbortSignal)
      );
    });

    // 2) 打开抽屉 -> 验证 单笔最大额 > 总仓位上限 被拦 -> 套用全局配置(3000U / 5x) -> 确认建卡展示 ID 与 FR 分区提示
    fireEvent.click(await screen.findByTestId("triage-hero-open-drawer-btn"));
    const maxTradeInput = await screen.findByLabelText("总仓位上限");
    const maxNotionalInput = screen.getByLabelText("单笔最大额");
    const previewBtn = screen.getByRole("button", { name: /仅预览 \/ 演练/ }) as HTMLButtonElement;

    fireEvent.change(maxNotionalInput, { target: { value: "800" } });
    expect(await screen.findByText("单笔最大额不能大于总仓位上限")).toBeTruthy();
    expect(previewBtn.disabled).toBe(true);

    // 点一键「套用全局」应自动填为合法的 3000U / 20~30U / 5x
    fireEvent.click(screen.getByRole("button", { name: /套用全局/ }));
    await waitFor(() => {
      expect((maxTradeInput as HTMLInputElement).value).toBe("3000");
      expect((maxNotionalInput as HTMLInputElement).value).toBe("30");
    });
    expect(previewBtn.disabled).toBe(false);

    fireEvent.click(previewBtn);
    await screen.findByText(/第二步：核对权威草案并二次确认/);
    fireEvent.click(screen.getByRole("button", { name: /填入 SOL-SOL/ }));
    fireEvent.click(screen.getByRole("button", { name: /确认创建暂停态 Astro 卡/ }));

    expect(await screen.findByText("暂停态 Astro 卡已创建")).toBeTruthy();
    expect(screen.getByText("FR（比率合约）分区 · 暂停态")).toBeTruthy();
    expect(screen.getByText("GRoy9NFovQ")).toBeTruthy();
    expect(screen.getByRole("button", { name: /复制 ID/ })).toBeTruthy();
  });

  it("supports permanent route/symbol blacklist and removing entries from blacklist drawer", async () => {
    const permItem = {
      symbol: "SOLUSDT",
      buy_exchange: "*",
      sell_exchange: "*",
      both_directions: true,
      permanent: true,
      scope: "symbol" as const,
      until: null,
      note: "研判台整币永久黑名单",
      created_at: new Date(NOW_MS).toISOString()
    };
    vi.mocked(muteTriageRoute).mockResolvedValueOnce({
      ok: true,
      symbol: "SOLUSDT",
      buy_exchange: "*",
      sell_exchange: "*",
      permanent: true,
      scope: "symbol",
      expires_at: null,
      dismissed_signals: 1,
      items: [permItem]
    });
    vi.mocked(removeTriageMute).mockResolvedValueOnce({
      ok: true,
      removed: true,
      symbol: "SOLUSDT",
      buy_exchange: "*",
      sell_exchange: "*",
      items: []
    });

    render(<TriagePage />);
    fireEvent.click(await screen.findByRole("button", { name: /静音 \/ 拉黑/ }));
    fireEvent.click(await screen.findByText(/拉黑整币 \(SOLUSDT\)/));

    await waitFor(() => {
      expect(muteTriageRoute).toHaveBeenCalledWith(
        expect.objectContaining({
          symbol: "SOLUSDT",
          buy_exchange: "*",
          sell_exchange: "*",
          permanent: true,
          duration_hours: null
        })
      );
    });

    // 顶栏按钮更新计数并打开黑名单管理抽屉 -> 移除
    fireEvent.click(await screen.findByRole("button", { name: /黑名单\/屏蔽 \(1\)/ }));
    const drawer = await screen.findByRole("dialog");
    expect(within(drawer).getByText("永久黑名单")).toBeTruthy();
    expect(within(drawer).getByText("整币全部路线")).toBeTruthy();

    fireEvent.click(within(drawer).getByRole("button", { name: /移\s*除/ }));
    await waitFor(() => {
      expect(removeTriageMute).toHaveBeenCalledWith({
        symbol: "SOLUSDT",
        buy_exchange: "*",
        sell_exchange: "*"
      });
    });
    expect(await within(drawer).findByText(/暂无永久黑名单或临时静音项/)).toBeTruthy();

    // 2) 在抽屉内一键按交易所永久拉黑 hyperliquid -> 显示「交易所黑名单」标签 -> 移除恢复
    const exItem = {
      symbol: "*",
      exchange: "hyperliquid",
      buy_exchange: "hyperliquid",
      sell_exchange: "*",
      both_directions: true,
      permanent: true,
      scope: "exchange" as const,
      until: null,
      note: "永久屏蔽该交易所全部半自动提醒",
      created_at: ""
    };
    vi.mocked(muteTriageRoute).mockResolvedValueOnce({
      ok: true,
      symbol: "*",
      exchange: "hyperliquid",
      buy_exchange: "hyperliquid",
      sell_exchange: "*",
      permanent: true,
      scope: "exchange",
      expires_at: null,
      dismissed_signals: 2,
      muted_exchanges: ["hyperliquid"],
      items: [exItem]
    });
    vi.mocked(removeTriageMute).mockResolvedValueOnce({
      ok: true,
      removed: true,
      symbol: "*",
      exchange: "hyperliquid",
      buy_exchange: "hyperliquid",
      sell_exchange: "*",
      muted_exchanges: [],
      items: []
    });

    fireEvent.click(within(drawer).getByRole("button", { name: /\+ 拉黑 hyperliquid/ }));
    await waitFor(() => {
      expect(muteTriageRoute).toHaveBeenLastCalledWith(
        expect.objectContaining({
          exchange: "hyperliquid",
          permanent: true,
          duration_hours: null
        })
      );
    });
    expect(await within(drawer).findByText("交易所黑名单")).toBeTruthy();
    fireEvent.click(within(drawer).getByRole("button", { name: /移\s*除/ }));
    await waitFor(() => {
      expect(removeTriageMute).toHaveBeenLastCalledWith({
        symbol: "*",
        exchange: "hyperliquid",
        buy_exchange: "hyperliquid",
        sell_exchange: "*"
      });
    });

    // 3) 抽屉内按「交易所 + 标的」快速拉黑 gate 的 GIGADEVUSDT -> 显示「所+币黑名单」并支持移除
    const exSymItem = {
      symbol: "GIGADEVUSDT",
      exchange: null,
      buy_exchange: "gate",
      sell_exchange: "*",
      both_directions: true,
      permanent: true,
      scope: "exchange_symbol" as const,
      until: null,
      note: "研判台单所单币永久黑名单",
      created_at: new Date(NOW_MS).toISOString()
    };
    vi.mocked(muteTriageRoute).mockResolvedValueOnce({
      ok: true,
      symbol: "GIGADEVUSDT",
      exchange: null,
      buy_exchange: "gate",
      sell_exchange: "*",
      both_directions: true,
      permanent: true,
      scope: "exchange_symbol",
      expires_at: null,
      dismissed_signals: 1,
      items: [exSymItem]
    });
    vi.mocked(removeTriageMute).mockResolvedValueOnce({
      ok: true,
      removed: true,
      symbol: "GIGADEVUSDT",
      exchange: null,
      buy_exchange: "gate",
      sell_exchange: "*",
      items: []
    });

    const symInput = within(drawer).getByLabelText("输入要屏蔽的标的");
    fireEvent.change(symInput, { target: { value: "GIGADEV-USDT" } });
    fireEvent.click(within(drawer).getByRole("button", { name: /\+ 拉黑所\+币/ }));
    await waitFor(() => {
      expect(muteTriageRoute).toHaveBeenLastCalledWith(
        expect.objectContaining({
          symbol: "GIGADEVUSDT",
          buy_exchange: "gate",
          sell_exchange: "*",
          permanent: true,
          duration_hours: null,
          both_directions: true
        })
      );
    });
    expect(await within(drawer).findByText("所+币黑名单")).toBeTruthy();
    expect(within(drawer).getByText("仅屏蔽 gate（双方向）")).toBeTruthy();
    expect((symInput as HTMLInputElement).value).toBe("");

    fireEvent.click(within(drawer).getByRole("button", { name: /移\s*除/ }));
    await waitFor(() => {
      expect(removeTriageMute).toHaveBeenLastCalledWith({
        symbol: "GIGADEVUSDT",
        buy_exchange: "gate",
        sell_exchange: "*"
      });
    });

    // 4) 临时/单向所+币静音不得误禁用永久拉黑按钮；升级为永久双方向后按钮才禁用显示「bybit·本币已屏蔽」
    const tempBybitSolItem = {
      symbol: "SOLUSDT",
      exchange: null,
      buy_exchange: "*",
      sell_exchange: "bybit",
      both_directions: false,
      permanent: false,
      scope: "exchange_symbol" as const,
      until: new Date(NOW_MS + 7_200_000).toISOString(),
      note: "单向临时静音",
      created_at: new Date(NOW_MS).toISOString()
    };
    const bybitSolItem = {
      symbol: "SOLUSDT",
      exchange: null,
      buy_exchange: "bybit",
      sell_exchange: "*",
      both_directions: true,
      permanent: true,
      scope: "exchange_symbol" as const,
      until: null,
      note: "研判台单所单币永久黑名单",
      created_at: new Date(NOW_MS).toISOString()
    };
    vi.mocked(muteTriageRoute).mockResolvedValueOnce({
      ok: true,
      symbol: "SOLUSDT",
      exchange: null,
      buy_exchange: "*",
      sell_exchange: "bybit",
      both_directions: false,
      permanent: false,
      scope: "exchange_symbol",
      expires_at: tempBybitSolItem.until,
      dismissed_signals: 0,
      items: [tempBybitSolItem]
    });
    vi.mocked(muteTriageRoute).mockResolvedValueOnce({
      ok: true,
      symbol: "SOLUSDT",
      exchange: null,
      buy_exchange: "bybit",
      sell_exchange: "*",
      both_directions: true,
      permanent: true,
      scope: "exchange_symbol",
      expires_at: null,
      dismissed_signals: 1,
      items: [bybitSolItem]
    });
    fireEvent.click(screen.getByRole("button", { name: /静音 \/ 拉黑/ }));
    fireEvent.click(await screen.findByText(/仅拉黑 bybit 本币/));
    await waitFor(() => {
      expect(muteTriageRoute).toHaveBeenCalledTimes(4);
    });
    // 仍处于临时单向状态：菜单项继续可用以支持升级为永久双方向黑名单
    fireEvent.click(screen.getByRole("button", { name: /静音 \/ 拉黑/ }));
    const upgradeItem = await screen.findByText(/仅拉黑 bybit 本币/);
    expect(upgradeItem.closest("li")?.getAttribute("aria-disabled")).not.toBe("true");
    fireEvent.click(upgradeItem);
    await waitFor(() => {
      expect(muteTriageRoute).toHaveBeenLastCalledWith(
        expect.objectContaining({
          symbol: "SOLUSDT",
          buy_exchange: "bybit",
          sell_exchange: "*",
          permanent: true,
          both_directions: true
        })
      );
    });
    fireEvent.click(screen.getByRole("button", { name: /静音 \/ 拉黑/ }));
    const blockedItem = await screen.findByText(/bybit·本币已屏蔽/);
    expect(blockedItem.closest("li")?.getAttribute("aria-disabled")).toBe("true");
  });

  it("highlights DELISTING_ANNOUNCED warning in both signal queue card and dossier verdict banner", async () => {
    const delistFlag = {
      code: "DELISTING_ANNOUNCED",
      severity: "warning" as const,
      title: "下架币：Gate(合约 12-16 16:00)、币安(合约 12-17 16:30)",
      detail: "本路线含下架所：Gate(合约 12-16 16:00)；币安(合约 12-17 16:30) | 公告：Gate将下架GUA永续合约"
    };
    const sigResp = makeSignalsResp();
    sigResp.actionable[0].red_flags = [delistFlag];
    vi.mocked(listTriageSignals).mockResolvedValueOnce(sigResp);
    vi.mocked(getTriageDossier).mockResolvedValueOnce(
      makeDossier({
        verdict: {
          ...makeDossier().verdict,
          level: "AMBER_CAUTION",
          label: "需人工复核提醒项",
          soft_warnings: [delistFlag]
        }
      })
    );

    render(<TriagePage />);
    expect(await screen.findByText("下架币")).toBeTruthy();
    expect(screen.getAllByText(/⚠️ 下架币：Gate\(合约 12-16 16:00\)/).length).toBeGreaterThanOrEqual(2);
    expect(screen.getByText(/本路线含下架所：Gate/)).toBeTruthy();
  });

  it("renders slim funding & premium card without BE/S*/R:R, expands peer/timeline collapsibles, and switches reverse pure route without signal_id hijack", async () => {
    const eqDossier = makeDossier({
      equilibrium_analysis: {
        status: "ok",
        target_rr: 2.0,
        allowed_target_rr: [1.5, 2.0, 2.5, 3.0],
        action_zone: "UNATTRACTIVE",
        direction_verdict: "REVERSE_BETTER",
        live_open_spread_pct: 1.82,
        live_close_spread_pct: 1.93,
        expected_exit_pct: 0.91,
        reversion_anchor_open_pct: 0.81,
        exit_book_width_pct: 0.1,
        breakeven_open_pct: 3.22,
        recommended_open_pct: 8.5,
        current_reward_pct: -1.4,
        current_risk_pct: 4.5,
        current_rr: null,
        recommended_reward_pct: 5.28,
        recommended_risk_pct: 2.64,
        recommended_rr: 2.0,
        block_card_creation: false,
        history_reliable: true,
        history_confidence: "high",
        coverage_span_minutes: 1440,
        bucket_count: 96,
        censored_below_pct: null,
        historical_exceed_ratio_pct: 1.2,
        regime_shift: "NONE",
        expected_hold_minutes: 60,
        worst_hold_minutes: 180,
        cost_breakdown: {
          round_trip_fee_pct: 0.2,
          open_slippage_pct: 0.04,
          close_slippage_pct: 0.05,
          total_trade_cost_pct: 0.29,
          expected_funding_cost_pct: 2.02,
          overrun_funding_risk_pct: 4.04,
          tail_risk_pct: 0.25
        },
        buy_leg_funding: {
          exchange: "okx",
          market_type: "future",
          side: "long",
          interval_hours: 4,
          next_settlement_ms: NOW_MS + 14_000_000,
          minutes_to_settlement: 233,
          progress_ratio: 0.03,
          reported_rate_pct: -0.622,
          projected_current_rate_pct: -1.0,
          steady_rate_pct: -1.0,
          premium_index_pct: -14.38,
          premium_source: "exchange_premium",
          cap_pct: 1.0,
          floor_pct: -1.0,
          cap_source: "exchange",
          formula_family: "with_rate_variable_interval",
          current_locked: false,
          twap_ramping_warning: false,
          offhours_half_premium: false,
          near_cap_squeeze: true,
          interval_rebound_warning: false,
          notional_weight: 0.99,
          index_price: 180.02,
          mark_price: 154.13
        },
        sell_leg_funding: {
          exchange: "binance",
          market_type: "future",
          side: "short",
          interval_hours: 1,
          next_settlement_ms: NOW_MS + 3_200_000,
          minutes_to_settlement: 53,
          progress_ratio: 0.11,
          reported_rate_pct: -0.233,
          projected_current_rate_pct: -2.0,
          steady_rate_pct: -2.0,
          premium_index_pct: -12.74,
          premium_source: "approx_mark_index",
          cap_pct: 2.0,
          floor_pct: -2.0,
          cap_source: "exchange",
          formula_family: "with_rate_clamp",
          current_locked: false,
          twap_ramping_warning: true,
          offhours_half_premium: false,
          near_cap_squeeze: true,
          interval_rebound_warning: false,
          notional_weight: 1.01,
          index_price: 180.05,
          mark_price: 157.11
        },
        funding_timeline: [
          {
            offset_minutes: 53,
            at_ms: NOW_MS + 3_180_000,
            buy_leg_settled: false,
            sell_leg_settled: true,
            buy_leg_rate_pct: null,
            sell_leg_rate_pct: -2.0,
            buy_leg_cf_pct: 0,
            sell_leg_cf_pct: -2.0,
            net_cf_pct: -2.0,
            cumulative_net_cf_pct: -2.0
          }
        ],
        presets: [],
        reverse_evaluation: {
          status: "ok",
          can_recommend: true,
          label: "反手：多 binance / 空 okx",
          live_reverse_open_pct: -1.93,
          hold_minutes: 240,
          projected_1h_cf_pct: 2.0,
          projected_funding_cf_pct: 4.8,
          reward_pct: 2.1,
          risk_pct: 1.4,
          rr_ratio: 1.5,
          reverse_target_query: {
            symbol: "SOLUSDT",
            pair_type: "FR",
            buy_exchange: "bybit",
            buy_market_type: "future",
            sell_exchange: "binance",
            sell_market_type: "future",
            strategy_type: "FUNDING_CARRY"
          },
          warnings: []
        },
        peer_comparison: [
          {
            is_current: true,
            symbol: "SOLUSDT",
            buy_exchange: "okx",
            buy_market_type: "future",
            sell_exchange: "binance",
            sell_market_type: "future",
            buy_interval_hours: 4,
            sell_interval_hours: 1,
            live_open_pct: 1.82,
            next_1h_funding_pct: -2.0,
            aligned_funding_pct: -7.0,
            aligned_hours: 4,
            breakeven_pct: 3.22,
            recommended_open_pct: 8.5,
            current_rr: null,
            action_zone: "UNATTRACTIVE",
            twap_ramping_warning: true
          },
          {
            is_current: false,
            symbol: "SOLUSDT",
            buy_exchange: "okx",
            buy_market_type: "future",
            sell_exchange: "bybit",
            sell_market_type: "future",
            buy_interval_hours: 4,
            sell_interval_hours: 4,
            live_open_pct: 1.55,
            next_1h_funding_pct: 0.0,
            aligned_funding_pct: -0.05,
            aligned_hours: 4,
            breakeven_pct: 0.4,
            recommended_open_pct: 0.9,
            current_rr: 2.4,
            action_zone: "ENTER_NOW",
            twap_ramping_warning: false
          }
        ]
      }
    });
    vi.mocked(getTriageDossier).mockResolvedValue(eqDossier);

    render(<TriagePage />);
    expect(await screen.findByText("双腿资费与溢价变化")).toBeTruthy();
    expect(screen.getByText(/周期初提醒：交易所刚过整点/)).toBeTruthy();
    expect(screen.getByTestId("triage-decomp-strip")).toBeTruthy();
    // 确认已彻底移除黑盒 BE / S* / 目标 R:R / 扣费开仓
    expect(screen.queryByText(/终值保本底线/)).toBeNull();
    expect(screen.queryByText(/推荐平衡开仓位/)).toBeNull();
    expect(screen.queryByText(/目标 R:R/)).toBeNull();
    expect(screen.queryByText(/扣费开仓/)).toBeNull();

    // 展开双折叠表并核对大白话列（无 BE/S*/R:R）
    fireEvent.click(screen.getByRole("button", { name: /同币多所路线对比 \(2 条\)/ }));
    expect(await screen.findByText("4h / 1h")).toBeTruthy();
    expect(screen.getByText("4h / 4h")).toBeTruthy();

    fireEvent.click(screen.getByRole("button", { name: /未来 .*h 逐整点结算表/ }));
    expect(await screen.findByText(/\(\+53m\)/)).toBeTruthy();

    // 点击「切反手研判」→ 必须发出纯路由查询（signal_id=null, strategy_type=FUNDING_CARRY）
    fireEvent.click(screen.getByRole("button", { name: /切反手研判/ }));
    await waitFor(() => {
      const calls = vi.mocked(getTriageDossier).mock.calls;
      const lastCall = calls[calls.length - 1]?.[0];
      expect(lastCall?.signal_id).toBeNull();
      expect(lastCall?.buy_exchange).toBe("bybit");
      expect(lastCall?.sell_exchange).toBe("binance");
      expect(lastCall?.strategy_type).toBe("FUNDING_CARRY");
    });
  });

  it("preserves preloaded unknown draft lock when presetOverride arrives in same commit as drawer open (L3 P1 regression)", async () => {
    const dossier = makeDossier();
    const unknownDraft: AstroDraftRecord = {
      draft_id: "draft-unk-race-1",
      source: "web_session",
      status: "unknown",
      expected_action: "CREATE_PAUSED",
      pair_type: "FR",
      pair_name: "SOL-SOL",
      strategy_intent: "SPREAD_REVERSION",
      open_spread_pct: "1.4",
      close_spread_pct: "0.2",
      authoritative_pair: {
        type: "FR",
        name: "SOL-SOL",
        buyEx: "binance",
        sellEx: "bybit",
        status: false,
        disableOpen: true
      },
      diff: [],
      warnings: [],
      created_at_ms: NOW_MS - 30_000,
      expires_at_ms: NOW_MS + 120_000,
      remaining_sec: 120,
      expired: false,
      result_message: "网络抖动导致回执未明，禁止盲重试",
      confirmed_at_ms: null
    };
    const identity = buildDossierRouteIdentityKey(dossier, unknownDraft);
    const override: AstroDraftPresetOverride = {
      nonce: 1,
      routeIdentityKey: identity,
      presetKey: "BALANCED",
      label: "平衡推荐 (2.0x)",
      targetRr: 2.0,
      evidenceTsMs: dossier.generated_at_ms,
      open_spread_pct: 2.1,
      close_spread_pct: 0.3,
      disable_close: false,
      strategy_intent: "SPREAD_REVERSION",
      requires_manual_close_ack: false,
      manual_close_deadline_text: ""
    };

    // 先以 open=false & initialDraft=null 挂载，再在同一次提交里同时打开抽屉 + 注入 unknown initialDraft + 注入 presetOverride
    const { rerender } = render(
      <AstroDraftDrawer
        open={false}
        dossier={dossier}
        initialDraft={null}
        presetOverride={null}
        onClose={() => {}}
      />
    );

    rerender(
      <AstroDraftDrawer
        open={true}
        dossier={dossier}
        initialDraft={unknownDraft}
        presetOverride={override}
        onClose={() => {}}
      />
    );

    // unknown 锁必须保持完整，绝不能被同帧 preset effect 清空 previewDraft
    expect(await screen.findByText(/上笔提交状态未明 \(unknown\) — 已锁死防盲重试/)).toBeTruthy();
    expect(screen.queryByText(/已套用平衡点预设/)).toBeNull();
    const previewBtn = screen.getByRole("button", { name: /仅预览 \/ 演练/ }) as HTMLButtonElement;
    expect(previewBtn.disabled).toBe(true);
    expect((screen.getByRole("button", { name: /一键创建暂停卡/ }) as HTMLButtonElement).disabled).toBe(true);
  });

  it("rejects one-click equilibrium preset on TriagePage when deep-link unknown draft is preloaded", async () => {
    window.history.replaceState({}, "", "/?page=triage&draft_id=draft-unk-page-1");
    const unknownDraft: AstroDraftRecord = {
      draft_id: "draft-unk-page-1",
      source: "web_session",
      status: "unknown",
      expected_action: "CREATE_PAUSED",
      pair_type: "FR",
      pair_name: "SOL-SOL",
      strategy_intent: "SPREAD_REVERSION",
      open_spread_pct: "1.4",
      close_spread_pct: "0.2",
      authoritative_pair: {
        type: "FR",
        name: "SOL-SOL",
        buyEx: "binance",
        sellEx: "bybit",
        status: false,
        disableOpen: true
      },
      diff: [],
      warnings: [],
      created_at_ms: NOW_MS - 30_000,
      expires_at_ms: NOW_MS + 120_000,
      remaining_sec: 120,
      expired: false,
      result_message: "请核查 Astro 卡片列表",
      confirmed_at_ms: null
    };
    const eqDossier = makeDossier({
      equilibrium_analysis: {
        status: "ok",
        target_rr: 2.0,
        allowed_target_rr: [1.5, 2.0, 2.5, 3.0],
        action_zone: "ENTER_NOW",
        direction_verdict: "CURRENT_BETTER",
        live_open_spread_pct: 2.1,
        live_close_spread_pct: 2.2,
        expected_exit_pct: 0.4,
        reversion_anchor_open_pct: 0.3,
        exit_book_width_pct: 0.1,
        breakeven_open_pct: 0.8,
        recommended_open_pct: 1.9,
        current_reward_pct: 1.3,
        current_risk_pct: 0.6,
        current_rr: 2.17,
        recommended_reward_pct: 1.1,
        recommended_risk_pct: 0.55,
        recommended_rr: 2.0,
        block_card_creation: false,
        history_reliable: true,
        history_confidence: "high",
        coverage_span_minutes: 1440,
        bucket_count: 96,
        censored_below_pct: null,
        historical_exceed_ratio_pct: 4.5,
        regime_shift: "NONE",
        expected_hold_minutes: 90,
        worst_hold_minutes: 240,
        cost_breakdown: {
          round_trip_fee_pct: 0.2,
          open_slippage_pct: 0.04,
          close_slippage_pct: 0.05,
          total_trade_cost_pct: 0.29,
          expected_funding_cost_pct: 0.11,
          overrun_funding_risk_pct: 0.2,
          tail_risk_pct: 0.15
        },
        buy_leg_funding: undefined,
        sell_leg_funding: undefined,
        presets: [
          {
            key: "BALANCED",
            label: "平衡推荐 (2.0x)",
            target_rr: 2.0,
            open_spread_pct: 1.9,
            close_spread_pct: 0.4,
            disable_close: false,
            strategy_intent: "SPREAD_REVERSION",
            breakeven_open_pct: 0.8,
            cross_settlement_breakeven_pct: 1.0,
            expected_reward_pct: 1.1,
            risk_budget_pct: 0.55,
            rr_ratio: 2.0,
            allow_one_click: true,
            disabled_reason: "",
            requires_manual_close_ack: false,
            manual_close_deadline_ms: null,
            manual_close_deadline_text: "",
            note: "正常达标预设"
          }
        ],
        reverse_evaluation: undefined,
        peer_comparison: []
      }
    });
    vi.mocked(getAstroDraft).mockResolvedValue(unknownDraft);
    vi.mocked(getTriageDossier).mockResolvedValue(eqDossier);

    render(<TriagePage />);
    // 瘦身后首屏不再提供黑盒一键预设卡，预载 unknown 草案保持原锁死状态
    const openDraftBtn = await screen.findByRole("button", { name: /查看\/确认选中草案/ });
    expect(screen.queryByRole("button", { name: /带入建暂停卡/ })).toBeNull();
    fireEvent.click(openDraftBtn);
    expect(await screen.findByText(/上笔提交状态未明 \(unknown\) — 已锁死防盲重试/)).toBeTruthy();
  });

  it("renders PRICED_IN_FUNDING_TRAP regime analysis, 4h/1h mismatch factors, top_open_pct and non-negative slippage", async () => {
    vi.mocked(getTriageDossier).mockResolvedValueOnce(
      makeDossier({
        verdict: {
          ...makeDossier().verdict,
          level: "RED_BLOCKED",
          label: "高溢价资费错配僵局 · 正反皆不宜",
          hard_flags: [
            {
              code: "PRICED_IN_FUNDING_TRAP",
              severity: "hard",
              title: "高溢价错配僵局 · 正反皆不宜",
              detail: "正反皆不宜：高溢价与资费错配已被价差充分折现"
            }
          ]
        },
        depth_ladder: {
          ...makeDossier().depth_ladder,
          top_open_pct: 3.08,
          funding_label: "4h错配保守",
          tiers: [
            {
              ...makeDossier().depth_ladder.tiers[0],
              slippage_loss_pct: 0,
              net_edge_pct: -4.07
            }
          ]
        },
        regime_analysis: {
          code: "PRICED_IN_FUNDING_TRAP",
          label: "高溢价错配僵局",
          direction_advice: "AVOID_BOTH",
          confidence: "high",
          headline: "正反皆不宜：高溢价与资费错配已被价差充分折现",
          reasons: ["溢价指数：买腿 -16.77% / 卖腿 -12.61%", "结算周期错配：4h vs 1h"],
          rule_change_active: false,
          funding_rule_changes: [],
          buy_leg: {
            exchange: "okx",
            market_type: "future",
            premium_pct: -16.77,
            premium_source: "exchange_premium",
            premium_peak_60m_pct: -16.77,
            raw_funding_rate_pct: -1.0,
            effective_funding_rate_pct: -1.0,
            interval_hours: 4,
            minutes_to_settlement: 180,
            cap_pct: 1.0,
            floor_pct: -1.0,
            is_capped: true,
            cap_source: "exchange",
            reset_suspected: false
          },
          sell_leg: {
            exchange: "bybit",
            market_type: "future",
            premium_pct: -12.61,
            premium_source: "mark_index",
            premium_peak_60m_pct: -12.61,
            raw_funding_rate_pct: 0.0012,
            effective_funding_rate_pct: -1.56,
            interval_hours: 1,
            minutes_to_settlement: 59,
            cap_pct: 2.0,
            floor_pct: -2.0,
            is_capped: true,
            cap_source: "exchange",
            reset_suspected: true
          },
          premium_gap_pct: 4.16,
          premium_trend: "sustained_extreme",
          spot_spread_pct: 1.06,
          futures_minus_spot_basis_pct: 3.14,
          interval_mismatch: "4h vs 1h",
          hourly_net_funding_pct: -1.31,
          expected_1h_net_funding_pct: -1.56,
          expected_4h_net_funding_pct: -5.24,
          expected_8h_net_funding_pct: -10.48,
          ladder_funding_override_pct: -5.24,
          ladder_funding_label: "4h错配保守",
          below_baseline_p50: true,
          structural_high_p50: true
        }
      })
    );

    render(<TriagePage />);
    expect(await screen.findByText("高溢价错配僵局")).toBeTruthy();
    expect(screen.getByText(/周期不同 \(4h \/ 1h\)/)).toBeTruthy();
    expect(screen.getByText(/刚过整点 · 费率防抖生效/)).toBeTruthy();
    expect(screen.getByText("0.00%")).toBeTruthy();
    expect(screen.getByText("打满 · 收息")).toBeTruthy();
    expect(screen.getByText("打满 · 付息")).toBeTruthy();
    expect(screen.queryByText(/VWAP 开仓/)).toBeNull();
    expect(screen.queryByText(/偏离中位 \(bp\)/)).toBeNull();
  });

  it("defaults dossier 10s auto-refresh to OFF, polls silently when ON, and pauses while draft drawer is open", async () => {
    render(<TriagePage />);
    const toggle = (await screen.findByRole("switch", { name: "详情自动刷新10s" })) as HTMLButtonElement;
    expect(toggle.getAttribute("aria-checked")).toBe("false");

    // 开启 10s 自动刷新
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      const beforeCalls = vi.mocked(getTriageDossier).mock.calls.length;
      fireEvent.click(toggle);
      expect(toggle.getAttribute("aria-checked")).toBe("true");

      await vi.advanceTimersByTimeAsync(10_500);
      await waitFor(() => {
        expect(vi.mocked(getTriageDossier).mock.calls.length).toBeGreaterThan(beforeCalls);
      });

      // 打开建卡抽屉后自动暂停，推进 15s 不应再发自动刷新
      fireEvent.click(screen.getByTestId("triage-hero-open-drawer-btn"));
      expect(await screen.findByText(/自动刷新 10s（暂停）/)).toBeTruthy();
      const pausedCalls = vi.mocked(getTriageDossier).mock.calls.length;
      await vi.advanceTimersByTimeAsync(15_000);
      expect(vi.mocked(getTriageDossier).mock.calls.length).toBe(pausedCalls);
    } finally {
      vi.useRealTimers();
    }
  });

  it("explicitly labels close spread as non-triggering placeholder when disable_close is true", async () => {
    const base = makeDossier();
    vi.mocked(getTriageDossier).mockResolvedValueOnce(
      makeDossier({
        astro_context: {
          ...base.astro_context,
          recommended_params: {
            ...base.astro_context.recommended_params!,
            strategy_type: "FUNDING_CARRY",
            strategy_intent: "REVERSE_FUNDING_CAPTURE",
            open_spread_pct: 0.27,
            close_spread_pct: 0.08,
            disable_close: true
          }
        }
      })
    );

    render(<TriagePage />);
    expect(await screen.findByText(/已禁清（占位值，不触发自动平仓）/)).toBeTruthy();

    fireEvent.click(screen.getByTestId("triage-hero-open-drawer-btn"));
    await waitFor(() => {
      expect(screen.getAllByText(/已禁清（占位值，不触发自动平仓）/).length).toBeGreaterThanOrEqual(2);
    });
  });

  it("renders open_gate directional protection strip with blocked/tight badges and price limits", async () => {
    vi.mocked(getTriageDossier).mockResolvedValueOnce(
      makeDossier({
        verdict: {
          ...makeDossier().verdict,
          level: "RED_BLOCKED",
          label: "命中 2 条硬红灯（不建议盲开）",
          hard_flags: [
            {
              code: "DIRECTIONAL_REDUCE_ONLY",
              severity: "hard",
              title: "买腿 binance 禁开多(仅减仓)",
              detail: "Binance POSITION_RISK_CONTROL(LONG)：禁止开多，仅允许减仓"
            },
            {
              code: "PRICE_LIMIT_BLOCKED",
              severity: "hard",
              title: "卖腿 bybit 卖价触及跌停限价墙",
              detail: "卖一价 0.0003910 已贴近/突破卖价下限 0.0003918（余量 -0.20%）"
            }
          ]
        },
        open_gate: {
          status: "ok",
          fetched_at_ms: NOW_MS,
          error: "",
          blocked: true,
          buy_leg: {
            exchange: "binance",
            market_type: "future",
            raw_symbol: "NOTUSDT",
            side: "buy",
            state: "blocked",
            reason_code: "DIRECTIONAL_REDUCE_ONLY",
            title: "禁开多(仅减仓)",
            detail: "Binance POSITION_RISK_CONTROL(LONG)：禁止开多，仅允许减仓",
            reference_price: 0.000405,
            limit_price: null,
            headroom_pct: null,
            oi_ratio_pct: null,
            is_reduce_only_only: true,
            authoritative: false,
            source: "Binance futures exchangeInfo"
          },
          sell_leg: {
            exchange: "bybit",
            market_type: "future",
            raw_symbol: "NOTUSDT",
            side: "sell",
            state: "blocked",
            reason_code: "PRICE_LIMIT_BLOCKED",
            title: "卖价触及跌停限价墙",
            detail: "卖一价 0.0003910 触及 sellLmt 0.0003918",
            reference_price: 0.000391,
            limit_price: 0.0003918,
            headroom_pct: -0.205,
            oi_ratio_pct: null,
            is_reduce_only_only: false,
            authoritative: true,
            source: "Bybit price-limit"
          }
        }
      })
    );

    render(<TriagePage />);
    const strip = await screen.findByTestId("triage-open-gate-strip");
    expect(within(strip).getByText("距交易所限价墙 & 开仓检查")).toBeTruthy();
    expect(within(strip).getByText("存在禁开阻断")).toBeTruthy();
    expect(within(strip).getByText("禁开多(仅减仓)")).toBeTruthy();
    expect(within(strip).getByText("0.0003918")).toBeTruthy();
    expect(within(strip).getByText("-0.20%")).toBeTruthy();
    expect(within(strip).getByText("实时查询")).toBeTruthy();
  });

  it("renders 60m co-axial premium & spread dual charts and switches to 24h full quantile distribution without BE/S*", async () => {
    vi.mocked(getTriageDossier).mockResolvedValueOnce(
      makeDossier({
        spread_history: {
          ...makeDossier().spread_history,
          stats: {
            sample_count: 96,
            min: -0.12,
            p10: 0.10,
            p25: 0.32,
            p50: 0.53,
            p75: 0.78,
            p90: 1.25,
            p95: 1.80,
            max: 2.72,
            current_percentile: 96.0
          }
        },
        premium_series_60m: {
          points: [
            { ts_ms: NOW_MS - 30 * 60_000, buy_premium_pct: -12.0, sell_premium_pct: -12.4, index_diff_pct: 0.01, open_spread_pct: 0.45 },
            { ts_ms: NOW_MS - 15 * 60_000, buy_premium_pct: -11.5, sell_premium_pct: -12.0, index_diff_pct: 0.02, open_spread_pct: 0.52 },
            { ts_ms: NOW_MS - 5 * 60_000, buy_premium_pct: -5.2, sell_premium_pct: -2.5, index_diff_pct: 0.02, open_spread_pct: 2.65 },
            { ts_ms: NOW_MS, buy_premium_pct: -3.2, sell_premium_pct: -1.1, index_diff_pct: 0.02, open_spread_pct: 2.15 }
          ],
          buy_peak_60m_pct: -12.1,
          sell_peak_60m_pct: -12.6,
          buy_delta_15m_pct: 8.9,
          sell_delta_15m_pct: 11.5,
          buy_delta_span_min: 15,
          sell_delta_span_min: 15,
          max_abs_index_diff_60m_pct: 0.02
        }
      })
    );

    render(<TriagePage />);
    // 默认展示 60m 同轴双图与 15m 急收徽标
    expect(await screen.findByLabelText("近 60 分钟两所溢价与指数差曲线")).toBeTruthy();
    expect(screen.getByLabelText("同期两所合约价差曲线")).toBeTruthy();
    expect(screen.getByText(/15m 溢价急收 \+11\.5%/)).toBeTruthy();
    expect(screen.getByText(/全程 < 0\.05%/)).toBeTruthy();

    // 切换至 24h 价差分布 Tab -> 核对全套大白话分位条且无 BE/S* 干扰
    fireEvent.click(screen.getByText("24h 价差分布"));
    const qBar = await screen.findByTestId("triage-hist-quantiles");
    expect(within(qBar).getByText("-0.12%")).toBeTruthy();
    expect(within(qBar).getByText("+0.32%")).toBeTruthy();
    expect(within(qBar).getByText("+0.53%")).toBeTruthy();
    expect(within(qBar).getByText("+0.78%")).toBeTruthy();
    expect(within(qBar).getByText("+1.25%")).toBeTruthy();
    expect(within(qBar).getByText("+1.80%")).toBeTruthy();
    expect(within(qBar).getByText("+2.72%")).toBeTruthy();
    expect(screen.getByLabelText("历史价差分布曲线")).toBeTruthy();
    expect(screen.queryByText(/超出历史视窗/)).toBeNull();
  });

  it("supports one-click 5-exchange index component subscription, displays recent change alert and expandable weights", async () => {
    vi.mocked(getTriageDossier).mockResolvedValueOnce(
      makeDossier({
        route: {
          ...makeDossier().route,
          symbol: "POWERUSDT",
          buy_exchange: "gate",
          sell_exchange: "bybit",
          open_spread_pct: 0.36,
          close_spread_pct: 0.44
        },
        venue_anchor: {
          status: "ok",
          fetched_at_ms: NOW_MS,
          healthy_venue_count: 5,
          reference_median_price: 0.4008,
          outlier_leg: "buy",
          buy_dev_bps: -28.0,
          sell_dev_bps: 9.0,
          index_median_price: 0.40001,
          index_max_gap_pct: 3.0,
          buy_index_price: 0.412,
          sell_index_price: 0.4,
          buy_sell_index_diff_pct: -2.96,
          ladder: [
            {
              exchange: "gate",
              market_type: "future",
              raw_symbol: "POWER_USDT",
              dex: null,
              bid: 0.3996,
              ask: 0.3998,
              mid: 0.3997,
              index_price: 0.412,
              premium_pct: -3.01,
              age_ms: 200,
              is_buy_leg: true,
              is_sell_leg: false,
              excluded_from_anchor: false,
              dev_from_median_bps: -28.0,
              dev_from_median_pct: -0.28,
              index_dev_from_median_pct: 3.0
            },
            {
              exchange: "bybit",
              market_type: "future",
              raw_symbol: "POWERUSDT",
              dex: null,
              bid: 0.4011,
              ask: 0.4012,
              mid: 0.40115,
              index_price: 0.4,
              premium_pct: 0.3,
              age_ms: 210,
              is_buy_leg: false,
              is_sell_leg: true,
              excluded_from_anchor: false,
              dev_from_median_bps: 9.0,
              dev_from_median_pct: 0.09,
              index_dev_from_median_pct: 0.0
            }
          ]
        }
      })
    );
    vi.mocked(listIndexComponentSnapshots).mockResolvedValue([
      {
        exchange: "gate",
        symbol: "POWERUSDT",
        components: [
          { source: "mexc", symbol: "POWERUSDT", weight: 0.35 },
          { source: "binance", symbol: "POWERUSDT", weight: 0.30 }
        ],
        component_hash: "h1",
        source: "gate-index-constituents",
        observed_at: new Date(NOW_MS).toISOString()
      },
      {
        exchange: "bybit",
        symbol: "POWERUSDT",
        components: [
          { source: "binance", symbol: "POWERUSDT", weight: 0.50 },
          { source: "okx", symbol: "POWERUSDT", weight: 0.50 }
        ],
        component_hash: "h2",
        source: "bybit-index-price-components",
        observed_at: new Date(NOW_MS).toISOString()
      }
    ]);
    vi.mocked(listIndexComponentChanges).mockResolvedValue([
      {
        id: "chg-1",
        exchange: "gate",
        symbol: "POWERUSDT",
        old_hash: "h0",
        new_hash: "h1",
        old_components: [{ source: "binance", symbol: "POWERUSDT", weight: 0.50 }],
        new_components: [
          { source: "mexc", symbol: "POWERUSDT", weight: 0.35 },
          { source: "binance", symbol: "POWERUSDT", weight: 0.30 }
        ],
        added_components: [{ source: "mexc", symbol: "POWERUSDT", weight: 0.35 }],
        removed_components: [],
        changed_components: [{ source: "binance", symbol: "POWERUSDT", weight: 0.30 }],
        source: "gate-index-constituents",
        alert_status: "sent",
        created_at: new Date(NOW_MS - 9 * 60_000).toISOString()
      }
    ]);

    const watchItem = {
      id: "watch-power-1",
      symbol: "POWERUSDT",
      note: "研判台一键订阅",
      created_at: new Date(NOW_MS).toISOString()
    };
    vi.mocked(listIndexComponentWatchlist)
      .mockResolvedValueOnce([])
      .mockResolvedValueOnce([watchItem])
      .mockResolvedValueOnce([]);

    render(<TriagePage />);
    // 验证大白话 % 跨所报价与指数分化高亮
    expect(await screen.findByText("gate 指数偏高 3.00%")).toBeTruthy();
    expect(screen.getByText(/出现分化！（最大差 3\.00%）/)).toBeTruthy();
    expect(screen.getByText("便宜 0.28%")).toBeTruthy();
    expect(screen.getByText("贴水 -3.01%")).toBeTruthy();

    // 验证近期成分变更提醒与折叠权重展示
    const alertBox = await screen.findByTestId("index-comp-change-alert");
    expect(within(alertBox).getByText(/Mexc 权重 0% → 35%/)).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: /查看实时指数成分与单位影响 \(2所\)/ }));
    const snapBox = await screen.findByTestId("index-comp-snapshot-box");
    expect(within(snapBox).getByText(/Mexc 35% · Binance 30%/)).toBeTruthy();

    // 一键订阅 -> 变更为「已订阅」 -> 再次点击取消订阅
    const subBtn = screen.getByTestId("index-sub-btn");
    expect(subBtn.textContent).toContain("订阅指数成分变动 (5所)");
    fireEvent.click(subBtn);
    await waitFor(() => {
      expect(createIndexComponentWatchItem).toHaveBeenCalledWith({
        symbol: "POWERUSDT",
        note: "研判台一键订阅"
      });
    });
    await waitFor(() => {
      expect(screen.getByTestId("index-sub-btn").textContent).toContain("已订阅指数成分 (5所)");
    });

    fireEvent.click(screen.getByTestId("index-sub-btn"));
    await waitFor(() => {
      expect(deleteIndexComponentWatchItem).toHaveBeenCalledWith("watch-power-1");
    });
    await waitFor(() => {
      expect(screen.getByTestId("index-sub-btn").textContent).toContain("订阅指数成分变动 (5所)");
    });
  });

  it("excludes spot and excluded_from_anchor rows from anchorBadge and renders badge inside card body (#T006)", async () => {
    vi.mocked(getTriageDossier).mockResolvedValueOnce(
      makeDossier({
        venue_anchor: {
          status: "ok",
          fetched_at_ms: NOW_MS,
          healthy_venue_count: 3,
          reference_median_price: 0.185,
          outlier_leg: "buy",
          buy_dev_bps: -32.0,
          sell_dev_bps: 18.0,
          index_median_price: 0.1865,
          index_max_gap_pct: 7.8,
          buy_index_price: 0.17192,
          sell_index_price: 0.1865,
          buy_sell_index_diff_pct: 8.13,
          ladder: [
            {
              exchange: "binance",
              market_type: "spot",
              raw_symbol: "TESTUSDT",
              dex: null,
              bid: 0.258,
              ask: 0.26,
              mid: 0.259,
              index_price: 0.259,
              premium_pct: 0.0,
              age_ms: 100,
              is_buy_leg: false,
              is_sell_leg: false,
              excluded_from_anchor: false,
              dev_from_median_bps: 4000.0,
              dev_from_median_pct: 40.0,
              index_dev_from_median_pct: 39.2
            },
            {
              exchange: "mexc",
              market_type: "future",
              raw_symbol: "TEST_USDT",
              dex: null,
              bid: 0.23,
              ask: 0.232,
              mid: 0.231,
              index_price: 0.233,
              premium_pct: -0.8,
              age_ms: 120,
              is_buy_leg: false,
              is_sell_leg: false,
              excluded_from_anchor: true,
              dev_from_median_bps: 2500.0,
              dev_from_median_pct: 25.0,
              index_dev_from_median_pct: 25.1
            },
            {
              exchange: "binance",
              market_type: "future",
              raw_symbol: "TESTUSDT",
              dex: null,
              bid: 0.17,
              ask: 0.1705,
              mid: 0.17025,
              index_price: 0.17192,
              premium_pct: -0.97,
              age_ms: 110,
              is_buy_leg: true,
              is_sell_leg: false,
              excluded_from_anchor: false,
              dev_from_median_bps: -790.0,
              dev_from_median_pct: -7.9,
              index_dev_from_median_pct: -7.8
            },
            {
              exchange: "bybit",
              market_type: "future",
              raw_symbol: "TESTUSDT",
              dex: null,
              bid: 0.186,
              ask: 0.1866,
              mid: 0.1863,
              index_price: 0.1865,
              premium_pct: -0.1,
              age_ms: 110,
              is_buy_leg: false,
              is_sell_leg: true,
              excluded_from_anchor: false,
              dev_from_median_bps: 70.0,
              dev_from_median_pct: 0.7,
              index_dev_from_median_pct: 0.0
            }
          ]
        }
      })
    );

    const { container } = render(<TriagePage />);
    const badge = await screen.findByText("binance 指数偏低 7.80%");
    expect(badge).toBeTruthy();
    expect(screen.queryByText(/指数偏高 39\.20%/)).toBeNull();
    expect(screen.queryByText(/mexc 指数偏高 25\.10%/)).toBeNull();

    // 确认状态徽章已移出拥挤的 Card title，渲染在卡片正文首行 KPI 区
    const anchorCard = container.querySelector(".triage-anchor-card");
    expect(anchorCard).toBeTruthy();
    const headTitle = anchorCard?.querySelector(".ant-card-head-title");
    expect(headTitle?.textContent?.trim()).toBe("各交易所报价与指数对比");
    expect(anchorCard?.querySelector(".triage-block-kpis")?.textContent).toContain("binance 指数偏低 7.80%");
  });

  it("redteam: handles positive-premium surge/collapse signs & leg span, suppresses blocked reverse strip, matches 1000PEPE alias snapshots, and prevents subscription switch race", async () => {
    // 1) 正溢价暴涨 (+0.5% -> +8.5%，delta=+8.0%，span=11m) 必须标「11m 溢价骤扩 +8.0%」而非「急收」，且不取另一腿 18m span
    //    反手被门禁阻断 (can_recommend=false) 时不得展示反手推荐条
    //    别名路线 (PEPEUSDT / 1000PEPEUSDT) 必须保留 1000PEPEUSDT 指数快照
    vi.mocked(getTriageDossier).mockResolvedValueOnce(
      makeDossier({
        route: {
          ...makeDossier().route,
          symbol: "PEPEUSDT",
          buy_raw_symbol: "1000PEPEUSDT",
          sell_raw_symbol: "PEPEUSDT"
        },
        regime_analysis: {
          code: "PREMIUM_SURGE_LAG",
          label: "溢价初起放大",
          direction_advice: "WAIT",
          confidence: "high",
          headline: "正溢价快速扩大",
          reasons: [],
          rule_change_active: false,
          funding_rule_changes: [],
          buy_leg: {
            exchange: "binance",
            market_type: "future",
            premium_pct: 8.5,
            premium_source: "exchange_premium",
            premium_peak_60m_pct: 8.5,
            premium_delta_15m_pct: 8.0,
            premium_delta_span_min: 11,
            raw_funding_rate_pct: 0.5,
            effective_funding_rate_pct: 0.5,
            interval_hours: 1,
            minutes_to_settlement: 40,
            cap_pct: 2.0,
            floor_pct: -2.0,
            is_capped: false,
            cap_source: "exchange",
            reset_suspected: false
          },
          sell_leg: {
            exchange: "bybit",
            market_type: "future",
            premium_pct: 0.6,
            premium_source: "exchange_premium",
            premium_peak_60m_pct: 0.6,
            premium_delta_15m_pct: 0.2,
            premium_delta_span_min: 18,
            raw_funding_rate_pct: 0.01,
            effective_funding_rate_pct: 0.01,
            interval_hours: 4,
            minutes_to_settlement: 160,
            cap_pct: 2.0,
            floor_pct: -2.0,
            is_capped: false,
            cap_source: "exchange",
            reset_suspected: false
          },
          premium_gap_pct: -7.9,
          premium_trend: "surging",
          spot_spread_pct: 0.01,
          futures_minus_spot_basis_pct: 0.5,
          interval_mismatch: null,
          hourly_net_funding_pct: -0.49,
          expected_1h_net_funding_pct: -0.49,
          expected_4h_net_funding_pct: -1.96,
          expected_8h_net_funding_pct: -3.92,
          ladder_funding_override_pct: null,
          ladder_funding_label: "",
          below_baseline_p50: false,
          structural_high_p50: false
        },
        equilibrium_analysis: {
          status: "ok",
          target_rr: 2.0,
          direction_verdict: "REVERSE_BETTER",
          reverse_evaluation: {
            status: "ok",
            can_recommend: false,
            label: "反手被门禁阻断",
            live_reverse_open_pct: -1.2,
            hold_minutes: 60,
            projected_funding_cf_pct: 1.5,
            reward_pct: 0.2,
            risk_pct: 0.5,
            rr_ratio: 0.4,
            reverse_target_query: {
              symbol: "PEPEUSDT",
              pair_type: "FR",
              buy_exchange: "bybit",
              buy_market_type: "future",
              sell_exchange: "binance",
              sell_market_type: "future",
              strategy_type: "FUNDING_CARRY"
            },
            warnings: ["反手撞限价墙"]
          }
        },
        premium_series_60m: {
          points: [
            { ts_ms: NOW_MS - 11 * 60_000, buy_premium_pct: 0.5, sell_premium_pct: 0.4, index_diff_pct: 0.01, open_spread_pct: 0.2 },
            { ts_ms: NOW_MS, buy_premium_pct: 8.5, sell_premium_pct: 0.6, index_diff_pct: 0.01, open_spread_pct: 0.8 }
          ],
          buy_peak_60m_pct: 8.5,
          sell_peak_60m_pct: 0.6,
          buy_delta_15m_pct: 8.0,
          sell_delta_15m_pct: 0.2,
          buy_delta_span_min: 11,
          sell_delta_span_min: 18,
          max_abs_index_diff_60m_pct: 0.01
        }
      })
    );
    vi.mocked(listIndexComponentSnapshots).mockImplementation(async (filters) => {
      if (filters?.symbol === "1000PEPEUSDT") {
        return [
          {
            exchange: "binance",
            symbol: "1000PEPEUSDT",
            components: [{ source: "binance", symbol: "PEPEUSDT", weight: 1.0 }],
            component_hash: "h-pepe",
            source: "binance-fapi-constituents",
            observed_at: new Date(NOW_MS).toISOString()
          }
        ];
      }
      return [];
    });

    const { unmount } = render(<TriagePage />);
    expect(await screen.findByText("11m 溢价骤扩 +8.0%")).toBeTruthy();
    expect(screen.queryByText(/溢价急收/)).toBeNull();
    expect(screen.queryByTestId("triage-reverse-strip")).toBeNull();
    // 1000PEPEUSDT 别名成分快照必须成功匹配展示
    const compBtn = await screen.findByRole("button", { name: /查看实时指数成分与单位影响 \(1所\)/ });
    fireEvent.click(compBtn);
    expect(await screen.findByText(/Binance 100%/)).toBeTruthy();
    unmount();

    // 2) 订阅在途时切换到 ETHUSDT，SOLUSDT 迟到的订阅成功回调绝不能把 SOLUSDT 快照脏写到 ETHUSDT 面板
    let resolveSub!: (item: { id: string; symbol: string; note: string | null; created_at: string }) => void;
    const pendingSub = new Promise<{ id: string; symbol: string; note: string | null; created_at: string }>((r) => {
      resolveSub = r;
    });
    vi.mocked(createIndexComponentWatchItem).mockReturnValueOnce(pendingSub);
    vi.mocked(listIndexComponentSnapshots).mockImplementation(async (filters) => {
      if (filters?.symbol === "SOLUSDT") {
        return [
          {
            exchange: "gate",
            symbol: "SOLUSDT",
            components: [{ source: "mexc", symbol: "SOLUSDT", weight: 0.99 }],
            component_hash: "h-sol",
            source: "gate-index-constituents",
            observed_at: new Date(NOW_MS).toISOString()
          }
        ];
      }
      return [];
    });
    vi.mocked(getTriageDossier)
      .mockResolvedValueOnce(makeDossier())
      .mockResolvedValueOnce(
        makeDossier({
          signal_id: "sig-eth-2",
          route: {
            ...makeDossier().route,
            symbol: "ETHUSDT",
            buy_exchange: "okx",
            sell_exchange: "bybit",
            buy_raw_symbol: "ETH-USDT-SWAP",
            sell_raw_symbol: "ETHUSDT"
          },
          venue_anchor: {
            ...makeDossier().venue_anchor,
            ladder: []
          }
        })
      );

    render(<TriagePage />);
    const subBtn = await screen.findByTestId("index-sub-btn");
    fireEvent.click(subBtn);
    // 订阅请求尚未返回前，切换至 ETHUSDT
    fireEvent.click(screen.getByRole("button", { name: /ETHUSDT/ }));
    expect(await screen.findByRole("heading", { name: "ETHUSDT" })).toBeTruthy();

    resolveSub({
      id: "watch-SOLUSDT",
      symbol: "SOLUSDT",
      note: "研判台一键订阅",
      created_at: new Date(NOW_MS).toISOString()
    });
    // 展开 ETHUSDT 成分抽屉：严禁出现 SOLUSDT 的 Mexc 99% 快照
    fireEvent.click(screen.getByRole("button", { name: /查看实时指数成分与单位影响/ }));
    await waitFor(() => {
      expect(screen.queryByText(/Mexc 99%/)).toBeNull();
    });
  });

  it("ux-polish #1: disambiguates top-bar depth KPI for FUNDING_CARRY vs SPREAD_REVERSION with fallback", async () => {
    // 1) FUNDING_CARRY: 主显盘口实深 (min_depth_usdt) + 次级灰标纯价差扣费 (max_positive_edge_usdt)
    vi.mocked(getTriageDossier).mockResolvedValueOnce(
      makeDossier({
        verdict: {
          ...makeDossier().verdict,
          strategy_type: "FUNDING_CARRY"
        },
        depth_ladder: {
          ...makeDossier().depth_ladder,
          buy_depth_usdt: 9200,
          sell_depth_usdt: 6400,
          min_depth_usdt: 6400,
          max_positive_edge_usdt: 0
        }
      })
    );
    const first = render(<TriagePage />);
    const fcKpi = await screen.findByTestId("triage-topbar-depth-kpi");
    expect(fcKpi.textContent).toContain("盘口实深");
    expect(fcKpi.textContent).toContain("6.4k U");
    expect(fcKpi.textContent).toContain("纯价差扣费 0 U");
    expect(fcKpi.textContent).not.toContain("正收益可做深度");
    first.unmount();

    // 2) FUNDING_CARRY 缺失 min_depth_usdt 时回退到 min(buy_depth_usdt, sell_depth_usdt)
    vi.mocked(getTriageDossier).mockResolvedValueOnce(
      makeDossier({
        verdict: {
          ...makeDossier().verdict,
          strategy_type: "FUNDING_CARRY"
        },
        depth_ladder: {
          ...makeDossier().depth_ladder,
          buy_depth_usdt: 8200,
          sell_depth_usdt: 5100,
          min_depth_usdt: null,
          max_positive_edge_usdt: 300
        }
      })
    );
    const second = render(<TriagePage />);
    const fbKpi = await screen.findByTestId("triage-topbar-depth-kpi");
    expect(fbKpi.textContent).toContain("盘口实深");
    expect(fbKpi.textContent).toContain("5.1k U");
    expect(fbKpi.textContent).toContain("纯价差扣费 300 U");
    second.unmount();

    // 3) SPREAD_REVERSION: 维持主显「正收益可做深度」+ 次级灰标「实深」
    vi.mocked(getTriageDossier).mockResolvedValueOnce(
      makeDossier({
        verdict: {
          ...makeDossier().verdict,
          strategy_type: "SPREAD_REVERSION"
        },
        depth_ladder: {
          ...makeDossier().depth_ladder,
          min_depth_usdt: 6400,
          max_positive_edge_usdt: 2000
        }
      })
    );
    render(<TriagePage />);
    const srKpi = await screen.findByTestId("triage-topbar-depth-kpi");
    expect(srKpi.textContent).toContain("正收益可做深度");
    expect(srKpi.textContent).toContain("2.0k U");
    expect(srKpi.textContent).toContain("实深 6.4k U");
  });

  it("ux-polish #2 & #3: aligns projected funding cashflow signs/sub-rates, restores 溢价指数 header & 原生/估 badges, and keeps spot leg clean", async () => {
    // 1) 双合约：买(多) leg projected=-1.0% => 实收 +1.000%(绿) + 次行「费率 -1.000%」，exchange_premium => 原生；
    //           卖(空) leg projected=-2.0% => 实付 -2.000%(红) + 次行「费率 -2.000%」，mark_index => 估
    vi.mocked(getTriageDossier).mockResolvedValueOnce(
      makeDossier({
        equilibrium_analysis: {
          status: "ok",
          target_rr: 2.0,
          buy_leg_funding: {
            exchange: "okx",
            market_type: "future",
            side: "long",
            interval_hours: 4,
            next_settlement_ms: NOW_MS + 14_000_000,
            minutes_to_settlement: 233,
            progress_ratio: 0.1,
            reported_rate_pct: -0.622,
            projected_current_rate_pct: -1.0,
            steady_rate_pct: -1.0,
            premium_index_pct: -14.38,
            premium_source: "exchange_premium",
            cap_pct: 1.0,
            floor_pct: -1.0,
            cap_source: "exchange",
            formula_family: "with_rate_variable_interval",
            current_locked: false,
            twap_ramping_warning: false,
            offhours_half_premium: false,
            near_cap_squeeze: true,
            interval_rebound_warning: false,
            notional_weight: 1.0
          },
          sell_leg_funding: {
            exchange: "binance",
            market_type: "future",
            side: "short",
            interval_hours: 1,
            next_settlement_ms: NOW_MS + 3_200_000,
            minutes_to_settlement: 53,
            progress_ratio: 0.1,
            reported_rate_pct: -0.233,
            projected_current_rate_pct: -2.0,
            steady_rate_pct: -2.0,
            premium_index_pct: -12.74,
            premium_source: "approx_mark_index",
            cap_pct: 2.0,
            floor_pct: -2.0,
            cap_source: "exchange",
            formula_family: "with_rate_clamp",
            current_locked: false,
            twap_ramping_warning: true,
            offhours_half_premium: false,
            near_cap_squeeze: true,
            interval_rebound_warning: false,
            notional_weight: 1.0
          }
        },
        regime_analysis: {
          code: "PRICED_IN_FUNDING_TRAP",
          label: "高溢价错配僵局",
          direction_advice: "AVOID_BOTH",
          confidence: "high",
          headline: "测试双腿口径对齐",
          reasons: [],
          rule_change_active: false,
          funding_rule_changes: [],
          buy_leg: {
            exchange: "okx",
            market_type: "future",
            premium_pct: -14.38,
            premium_source: "exchange_premium",
            premium_peak_60m_pct: -14.38,
            raw_funding_rate_pct: -0.622,
            effective_funding_rate_pct: -1.0,
            interval_hours: 4,
            minutes_to_settlement: 233,
            cap_pct: 1.0,
            floor_pct: -1.0,
            is_capped: true,
            cap_source: "exchange",
            reset_suspected: false
          },
          sell_leg: {
            exchange: "binance",
            market_type: "future",
            premium_pct: -12.74,
            premium_source: "mark_index",
            premium_peak_60m_pct: -12.74,
            raw_funding_rate_pct: -0.233,
            effective_funding_rate_pct: -2.0,
            interval_hours: 1,
            minutes_to_settlement: 53,
            cap_pct: 2.0,
            floor_pct: -2.0,
            is_capped: true,
            cap_source: "exchange",
            reset_suspected: false
          },
          premium_gap_pct: 1.64,
          premium_trend: "sustained_extreme",
          spot_spread_pct: 0.1,
          futures_minus_spot_basis_pct: 1.5,
          interval_mismatch: "4h vs 1h",
          hourly_net_funding_pct: -1.75,
          expected_1h_net_funding_pct: -2.0,
          expected_4h_net_funding_pct: -7.0,
          expected_8h_net_funding_pct: -14.0,
          ladder_funding_override_pct: null,
          ladder_funding_label: "",
          below_baseline_p50: false,
          structural_high_p50: false
        }
      })
    );

    const first = render(<TriagePage />);
    expect((await screen.findAllByText("当前费率（收支）")).length).toBeGreaterThanOrEqual(1);
    expect(screen.getAllByText("溢价指数 · 15m变化").length).toBeGreaterThanOrEqual(1);
    expect(screen.queryByText("较现货溢价 · 15m变化")).toBeNull();
    expect(screen.getByTestId("triage-cur-rate-buy").textContent).toBe("-0.622%");
    expect(screen.getByTestId("triage-cur-rate-sell").textContent).toBe("-0.233%");

    const buyProj = screen.getByTestId("triage-proj-cell-buy");
    const buyMainNum = within(buyProj).getByText("+1.000%");
    expect(buyMainNum.style.color).toBe("rgb(16, 185, 129)");
    expect(within(buyProj).getByText("打满 · 收息")).toBeTruthy();
    expect(within(buyProj).getByText("费率 -1.000%")).toBeTruthy();

    const sellProj = screen.getByTestId("triage-proj-cell-sell");
    const sellMainNum = within(sellProj).getByText("-2.000%");
    expect(sellMainNum.style.color).toBe("rgb(239, 68, 68)");
    expect(within(sellProj).getByText("爬升 · 付息")).toBeTruthy();
    expect(within(sellProj).getByText("费率 -2.000%")).toBeTruthy();

    const buyPrem = screen.getByTestId("triage-prem-cell-buy");
    expect(within(buyPrem).getByText("原生")).toBeTruthy();
    const sellPrem = screen.getByTestId("triage-prem-cell-sell");
    expect(within(sellPrem).getByText("估")).toBeTruthy();
    first.unmount();

    // 2) 现货腿保持「—」且不显示原生/估；合约平息（|cf|<=0.005）中性色；regLeg.premium_pct 缺失时来源跟随 eqLeg (peer_index_fallback => 估)
    vi.mocked(getTriageDossier).mockResolvedValueOnce(
      makeDossier({
        route: {
          ...makeDossier().route,
          pair_type: "SF",
          buy_market_type: "spot",
          sell_market_type: "future"
        },
        equilibrium_analysis: {
          status: "ok",
          target_rr: 2.0,
          buy_leg_funding: {
            exchange: "binance",
            market_type: "spot",
            side: "long",
            interval_hours: null,
            next_settlement_ms: null,
            minutes_to_settlement: null,
            progress_ratio: 0,
            reported_rate_pct: 0,
            projected_current_rate_pct: 0,
            steady_rate_pct: 0,
            premium_index_pct: 0,
            premium_source: "spot",
            cap_pct: 0,
            floor_pct: 0,
            cap_source: "spot",
            formula_family: "spot",
            current_locked: true,
            twap_ramping_warning: false,
            offhours_half_premium: false,
            near_cap_squeeze: false,
            interval_rebound_warning: false,
            notional_weight: 1
          },
          sell_leg_funding: {
            exchange: "bybit",
            market_type: "future",
            side: "short",
            interval_hours: 8,
            next_settlement_ms: NOW_MS + 7_200_000,
            minutes_to_settlement: 120,
            progress_ratio: 0.5,
            reported_rate_pct: 0.002,
            projected_current_rate_pct: 0.002,
            steady_rate_pct: 0.002,
            premium_index_pct: 0.15,
            premium_source: "peer_index_fallback",
            cap_pct: 0.75,
            floor_pct: -0.75,
            cap_source: "exchange",
            formula_family: "default",
            current_locked: false,
            twap_ramping_warning: false,
            offhours_half_premium: false,
            near_cap_squeeze: false,
            interval_rebound_warning: false,
            notional_weight: 1
          }
        },
        regime_analysis: {
          code: "NORMAL",
          label: "走势平稳",
          direction_advice: "CURRENT",
          confidence: "medium",
          headline: "现合测试",
          reasons: [],
          rule_change_active: false,
          funding_rule_changes: [],
          buy_leg: {
            exchange: "binance",
            market_type: "spot",
            premium_pct: 0,
            premium_source: "spot",
            premium_peak_60m_pct: null,
            raw_funding_rate_pct: 0,
            effective_funding_rate_pct: 0,
            interval_hours: null,
            minutes_to_settlement: null,
            cap_pct: null,
            floor_pct: null,
            is_capped: false,
            cap_source: "none",
            reset_suspected: false
          },
          sell_leg: {
            exchange: "bybit",
            market_type: "future",
            premium_pct: null,
            premium_source: "unavailable",
            premium_peak_60m_pct: null,
            raw_funding_rate_pct: 0.002,
            effective_funding_rate_pct: 0.002,
            interval_hours: 8,
            minutes_to_settlement: 120,
            cap_pct: 0.75,
            floor_pct: -0.75,
            is_capped: false,
            cap_source: "exchange",
            reset_suspected: false
          },
          premium_gap_pct: null,
          premium_trend: "normal",
          spot_spread_pct: 0,
          futures_minus_spot_basis_pct: 0.15,
          interval_mismatch: null,
          hourly_net_funding_pct: 0,
          expected_1h_net_funding_pct: 0,
          expected_4h_net_funding_pct: 0,
          expected_8h_net_funding_pct: 0.002,
          ladder_funding_override_pct: null,
          ladder_funding_label: "",
          below_baseline_p50: false,
          structural_high_p50: false
        }
      })
    );

    render(<TriagePage />);
    expect(await screen.findByText("现货（无资费）")).toBeTruthy();
    expect(screen.queryByTestId("triage-proj-cell-buy")).toBeNull();
    const flatSellProj = screen.getByTestId("triage-proj-cell-sell");
    expect(within(flatSellProj).getByTestId("triage-cur-rate-sell").textContent).toBe("+0.002%");
    const flatNum = within(flatSellProj).getByTestId("triage-proj-cf-sell");
    expect(flatNum.textContent).toBe("+0.002%");
    expect(flatNum.style.color).toBe("");
    expect(within(flatSellProj).getByText("平息")).toBeTruthy();
    expect(within(flatSellProj).getByText("费率 +0.002%")).toBeTruthy();
    const fallbackPrem = screen.getByTestId("triage-prem-cell-sell");
    expect(within(fallbackPrem).getByText("估")).toBeTruthy();
  });

  it("ux-polish #4: creates paused card in one click on clean CREATE_PAUSED from TriagePage", async () => {
    const cleanDossier = makeDossier({
      astro_context: {
        ...makeDossier().astro_context,
        same_symbol_cards: [],
        conflict_preview: {
          action: "CREATE_PAUSED",
          existing_card_id: null,
          existing_card_name: null,
          reason: "无同路线现存卡片，将新建暂停态卡片"
        }
      }
    });
    const cleanDraft = makePreviewDraft({
      draft_id: "draft-oneclick-clean",
      expected_action: "CREATE_PAUSED",
      expected_card_id: null,
      diff: [],
      warnings: [],
      in_reload_blackout: false,
      conflict_reason: "无同路线现存卡片，将新建暂停态卡片"
    });
    vi.mocked(getTriageDossier).mockResolvedValue(cleanDossier);
    vi.mocked(previewWebAstroDraft).mockResolvedValueOnce(cleanDraft);
    vi.mocked(confirmWebAstroDraft).mockResolvedValueOnce({
      ok: true,
      dry_run: false,
      action: "CREATE_PAUSED",
      card_id: "ONECLICK88",
      pair_type: "FR",
      pair_name: "SOL-SOL",
      buy_ex: "binance",
      sell_ex: "bybit",
      astro_section_hint: "位于 Astro 后台「FR（比率合约）」分区 · 暂停态",
      message: "已安全创建暂停态 Astro 卡 SOL-SOL（ID: ONECLICK88）",
      draft: { ...cleanDraft, status: "confirmed", expected_card_id: "ONECLICK88" }
    });

    render(<TriagePage />);
    fireEvent.click(await screen.findByTestId("triage-hero-open-drawer-btn"));
    fireEvent.click(await screen.findByRole("button", { name: /一键创建暂停卡/ }));

    expect(await screen.findByText("暂停态 Astro 卡已创建")).toBeTruthy();
    expect(screen.getByText("ONECLICK88")).toBeTruthy();
    expect(previewWebAstroDraft).toHaveBeenCalledTimes(1);
    expect(confirmWebAstroDraft).toHaveBeenCalledTimes(1);
    expect(confirmWebAstroDraft).toHaveBeenCalledWith(
      "draft-oneclick-clean",
      expect.objectContaining({
        confirm_pair_name: "SOL-SOL",
        expected_action: "CREATE_PAUSED",
        dry_run: false,
        force_reload_ack: false,
        no_deadline_confirmed: false
      })
    );
  });

  it("renders 5-CEX spot transfer matrix with independent red-beats-partial styling, notice badge, and chain drawer", async () => {
    const dossierWithTransfers = makeDossier({
      funding_and_events: {
        ...makeDossier().funding_and_events,
        recent_announcements: [
          {
            source: "announcement",
            exchange: "okx",
            title: "OKX 关于暂停 SOL 充值与提币服务的公告",
            published_at: "2026-12-18T05:00:00Z"
          }
        ]
      },
      spot_transfers: {
        status: "ok",
        asset: "SOL",
        fetched_at_ms: 1_797_572_800_000,
        error: "",
        any_suspended: true,
        suspended_exchanges: ["gate"],
        venues: [
          {
            exchange: "binance",
            asset: "SOL",
            has_spot_market: true,
            query_status: "ok",
            deposit_state: "enabled",
            withdraw_state: "enabled",
            enabled_deposit_chains: 2,
            enabled_withdraw_chains: 2,
            total_chains: 2,
            networks: [
              { network: "SOL", deposit_enabled: true, withdraw_enabled: true },
              { network: "BSC", deposit_enabled: true, withdraw_enabled: true }
            ],
            source: "Binance public asset service",
            note: "正常",
            observed_at: "2026-12-18T05:40:00Z"
          },
          {
            exchange: "okx",
            asset: "SOL",
            has_spot_market: true,
            query_status: "needs_key",
            deposit_state: "unknown",
            withdraw_state: "unknown",
            enabled_deposit_chains: 0,
            enabled_withdraw_chains: 0,
            total_chains: 0,
            networks: [],
            source: "OKX asset currencies（需 API Key）",
            note: "未配只读 Key",
            observed_at: null
          },
          {
            exchange: "bybit",
            asset: "SOL",
            has_spot_market: false,
            query_status: "no_spot",
            deposit_state: "unknown",
            withdraw_state: "unknown",
            enabled_deposit_chains: 0,
            enabled_withdraw_chains: 0,
            total_chains: 0,
            networks: [],
            source: "Bybit coin info（只读 API）",
            note: "未上线现货",
            observed_at: null
          },
          {
            exchange: "bitget",
            asset: "SOL",
            has_spot_market: true,
            query_status: "ok",
            deposit_state: "enabled",
            withdraw_state: "partial",
            enabled_deposit_chains: 2,
            enabled_withdraw_chains: 1,
            total_chains: 2,
            networks: [
              { network: "SOL", deposit_enabled: true, withdraw_enabled: true },
              { network: "ERC20", deposit_enabled: true, withdraw_enabled: false }
            ],
            source: "Bitget spot public coins",
            note: "部分链开",
            observed_at: "2026-12-18T05:40:00Z"
          },
          {
            exchange: "gate",
            asset: "SOL",
            has_spot_market: true,
            query_status: "ok",
            deposit_state: "disabled",
            withdraw_state: "partial",
            enabled_deposit_chains: 0,
            enabled_withdraw_chains: 1,
            total_chains: 2,
            networks: [
              { network: "SOL", deposit_enabled: false, withdraw_enabled: true },
              { network: "ERC20", deposit_enabled: false, withdraw_enabled: false }
            ],
            source: "Gate spot currencies",
            note: "全链停充",
            observed_at: "2026-12-18T05:40:00Z"
          }
        ]
      }
    });
    vi.mocked(getTriageDossier).mockResolvedValue(dossierWithTransfers);

    render(<TriagePage />);
    const box = await screen.findByTestId("triage-spot-transfers-box");
    expect(within(box).getByText("各所现货充提（SOL）")).toBeTruthy();
    expect(within(box).getByText("存在全链暂停")).toBeTruthy();

    // BN 绿开（买腿）
    const bnChip = screen.getByTestId("spot-transfer-venue-binance");
    expect(bnChip.className).toContain("is-ok");
    expect(bnChip.className).toContain("is-route-leg");
    expect(within(bnChip).getByText("充开 · 提开")).toBeTruthy();

    // OKX 需只读Key + 命中近24h公告参考徽标
    const okxChip = screen.getByTestId("spot-transfer-venue-okx");
    expect(within(okxChip).getByText("需只读Key")).toBeTruthy();
    expect(within(okxChip).getByText("公告")).toBeTruthy();

    // Bybit 未上现货
    const bybitChip = screen.getByTestId("spot-transfer-venue-bybit");
    expect(within(bybitChip).getByText("未上现货")).toBeTruthy();

    // Bitget 部分链开（橙）
    const bgChip = screen.getByTestId("spot-transfer-venue-bitget");
    expect(bgChip.className).toContain("is-partial");
    expect(within(bgChip).getByText("充开 · 提部分")).toBeTruthy();

    // P2-1：Gate 充停 + 提部分 必须走红底 is-suspended（绝不被橙色 partial 盖掉）
    const gateChip = screen.getByTestId("spot-transfer-venue-gate");
    expect(gateChip.className).toContain("is-suspended");
    expect(within(gateChip).getByText("充停 · 提部分")).toBeTruthy();

    // 展开逐链明细
    expect(screen.queryByTestId("spot-transfer-details-panel")).toBeNull();
    fireEvent.click(screen.getByTestId("spot-transfer-details-btn"));
    const details = screen.getByTestId("spot-transfer-details-panel");
    expect(within(details).getAllByText("ERC20").length).toBeGreaterThanOrEqual(2);
    expect(within(details).getAllByText("充停").length).toBeGreaterThanOrEqual(2);
  });

  it("omits spot transfer box cleanly when legacy dossier omits spot_transfers", async () => {
    vi.mocked(getTriageDossier).mockResolvedValue(makeDossier({ spot_transfers: null }));
    render(<TriagePage />);
    expect(await screen.findByTestId("index-sub-btn")).toBeTruthy();
    expect(screen.queryByTestId("triage-spot-transfers-box")).toBeNull();
  });

  it("redteam P2-2: does not highlight disabled non-spot shell venue in red when has_spot_market is false", async () => {
    const dossierShell = makeDossier({
      spot_transfers: {
        status: "ok",
        asset: "SOL",
        fetched_at_ms: 1_797_572_800_000,
        error: "",
        any_suspended: false,
        suspended_exchanges: [],
        venues: [
          {
            exchange: "binance",
            asset: "SOL",
            has_spot_market: true,
            query_status: "ok",
            deposit_state: "enabled",
            withdraw_state: "enabled",
            enabled_deposit_chains: 1,
            enabled_withdraw_chains: 1,
            total_chains: 1,
            networks: [{ network: "SOL", deposit_enabled: true, withdraw_enabled: true }],
            source: "Binance",
            note: "",
            observed_at: "2026-12-18T06:00:00Z"
          },
          {
            exchange: "gate",
            asset: "SOL",
            has_spot_market: false,
            query_status: "ok",
            deposit_state: "disabled",
            withdraw_state: "disabled",
            enabled_deposit_chains: 0,
            enabled_withdraw_chains: 0,
            total_chains: 1,
            networks: [{ network: "SOL", deposit_enabled: false, withdraw_enabled: false }],
            source: "Gate",
            note: "残壳",
            observed_at: "2026-12-18T06:00:00Z"
          }
        ]
      }
    });
    vi.mocked(getTriageDossier).mockResolvedValue(dossierShell);
    render(<TriagePage />);
    const box = await screen.findByTestId("triage-spot-transfers-box");
    expect(within(box).getByText("已核验所正常")).toBeTruthy();
    const gateChip = screen.getByTestId("spot-transfer-venue-gate");
    expect(gateChip.className).not.toContain("is-suspended");
    expect(gateChip.className).toContain("is-muted");
  });

  it("passes full route fallback params when selecting a watch card and exposes one-click retry on error", async () => {
    const signalsWithWatch = makeSignalsResp();
    signalsWithWatch.watch = [
      {
        signal_id: "w_init0011223344",
        signal_key: "semi:spread_reversion:INITUSDT:SF:bybit:spot:main:okx:future:main",
        strategy_type: "SPREAD_REVERSION",
        tier: "WATCH",
        symbol: "INITUSDT",
        pair_type: "SF",
        route: {
          symbol: "INITUSDT",
          pair_type: "SF",
          buy_exchange: "bybit",
          buy_market_type: "spot",
          buy_raw_symbol: "INITUSDT",
          sell_exchange: "okx",
          sell_market_type: "future",
          sell_raw_symbol: "INIT-USDT-SWAP"
        },
        metrics: {
          executable_open_pct: 7.53,
          conservative_net_edge_pct: 7.26,
          max_positive_edge_usdt: 51
        },
        red_flags: [],
        score: 73,
        status: "WATCH",
        delivery_state: "watch",
        source_version: 1,
        expires_at_ms: Date.now() + 170_000,
        created_at_ms: Date.now() - 10_000,
        updated_at_ms: Date.now() - 10_000
      }
    ];
    vi.mocked(listTriageSignals).mockResolvedValue(signalsWithWatch);
    vi.mocked(getTriageDossier)
      .mockResolvedValueOnce(makeDossier())
      .mockRejectedValueOnce(new TriageApiError("请求超时（>12s），服务端或网络较慢，请点击重试", 504))
      .mockResolvedValueOnce(makeDossier({ route: { ...makeDossier().route, symbol: "INITUSDT" } }));

    render(<TriagePage />);
    expect(await screen.findByText("本地历史库")).toBeTruthy();

    fireEvent.click(screen.getByText(/观察/));
    const watchBtn = await screen.findByRole("button", { name: /INITUSDT/ });
    fireEvent.click(watchBtn);

    await waitFor(() => {
      expect(getTriageDossier).toHaveBeenCalledWith(
        expect.objectContaining({
          signal_id: "w_init0011223344",
          symbol: "INITUSDT",
          pair_type: "SF",
          buy_exchange: "bybit",
          buy_market_type: "spot",
          sell_exchange: "okx",
          sell_market_type: "future",
          buy_raw_symbol: "INITUSDT",
          sell_raw_symbol: "INIT-USDT-SWAP",
          strategy_type: "SPREAD_REVERSION"
        }),
        expect.any(AbortSignal)
      );
    });

    expect(await screen.findByText(/加载研判单失败/)).toBeTruthy();
    const retryBtn = screen.getByRole("button", { name: /重\s*试/ });
    fireEvent.click(retryBtn);

    await waitFor(() => {
      expect(getTriageDossier).toHaveBeenLastCalledWith(
        expect.objectContaining({
          signal_id: "w_init0011223344",
          symbol: "INITUSDT",
          buy_exchange: "bybit",
          sell_exchange: "okx",
          force_refresh: true
        }),
        expect.any(AbortSignal)
      );
    });
  });

  it("does not abort an in-flight slow listTriageSignals request on the 5s background poll tick", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    let firstAborted = false;
    let resolveFirst!: (val: ReturnType<typeof makeSignalsResp>) => void;
    vi.mocked(listTriageSignals).mockImplementationOnce(
      (_params, signal) =>
        new Promise((resolve) => {
          resolveFirst = resolve;
          signal?.addEventListener("abort", () => {
            firstAborted = true;
          });
        })
    );

    try {
      render(<TriagePage />);
      expect(vi.mocked(listTriageSignals)).toHaveBeenCalledTimes(1);

      // 推进 6 秒跨过 5s 静默轮询节拍：上一请求仍在途(<10s)，不得被中止且不重复发第二拍
      await vi.advanceTimersByTimeAsync(6_000);
      expect(firstAborted).toBe(false);
      expect(vi.mocked(listTriageSignals)).toHaveBeenCalledTimes(1);

      resolveFirst(makeSignalsResp());
      await waitFor(() => {
        expect(screen.getByText("SOLUSDT")).toBeTruthy();
      });
    } finally {
      vi.useRealTimers();
    }
  });

  it("keeps zero extra interval-transition DOM on stable coins", async () => {
    vi.mocked(listTriageSignals).mockResolvedValue(makeSignalsResp());
    vi.mocked(getTriageDossier).mockResolvedValue(makeDossier());

    render(<TriagePage />);
    expect(await screen.findByText("双腿资费与溢价变化")).toBeTruthy();
    expect(screen.queryByTestId("triage-interval-capsule-buy")).toBeNull();
    expect(screen.queryByTestId("triage-interval-capsule-sell")).toBeNull();
    expect(screen.queryByTestId("triage-transition-comparison")).toBeNull();
  });

  it("renders interval transition badges, leg progress capsules, and comparison strip when active", async () => {
    const accelSig = {
      ...makeSignalsResp().actionable[0],
      signal_id: "sig-ivacc-1",
      signal_key: "semi:funding_carry:BTWUSDT:FF:okx:future:main:bybit:future:main:ivacc",
      strategy_type: "FUNDING_CARRY",
      symbol: "BTWUSDT",
      route: {
        ...makeSignalsResp().actionable[0].route,
        symbol: "BTWUSDT",
        buy_exchange: "bybit",
        sell_exchange: "okx"
      },
      metrics: {
        trigger_mode: "INTERVAL_ACCEL_ARB",
        transition_event_label: "OKX 当期锁死触顶·100% 切 4h→2h",
        executable_open_pct: 0.65,
        conservative_net_edge_pct: 1.12,
        volume_24h_usdt: 8_500_000
      }
    };
    const revertSig = {
      ...makeSignalsResp().actionable[0],
      signal_id: "sig-ivrev-1",
      signal_key: "semi:funding_carry:IOTXUSDT:FF:binance:future:main:bybit:future:main:ivrev",
      strategy_type: "FUNDING_CARRY",
      symbol: "IOTXUSDT",
      route: {
        ...makeSignalsResp().actionable[0].route,
        symbol: "IOTXUSDT",
        buy_exchange: "bybit",
        sell_exchange: "binance"
      },
      metrics: {
        trigger_mode: "INTERVAL_REVERT_ARB",
        transition_event_label: "BYBIT 刚由 1h 恢复 8h 催化回归",
        executable_open_pct: 1.15,
        conservative_net_edge_pct: 0.78,
        volume_24h_usdt: 4_200_000
      }
    };

    const baseDossier = makeDossier({
      route: {
        ...makeDossier().route,
        symbol: "BTWUSDT",
        buy_exchange: "bybit",
        sell_exchange: "okx"
      },
      verdict: {
        ...makeDossier().verdict,
        strategy_type: "FUNDING_CARRY"
      },
      regime_analysis: {
        code: "STRUCTURAL_PREMIUM_CARRY",
        label: "资费周期切换中",
        direction_advice: "FOLLOW_CURRENT",
        confidence: "high",
        headline: "Bybit 临回 4h，OKX 临切 2h",
        reasons: [],
        rule_change_active: true,
        funding_rule_changes: [],
        buy_leg: {
          exchange: "bybit",
          market_type: "future",
          premium_pct: -0.12,
          premium_source: "exchange_premium",
          premium_peak_60m_pct: -0.25,
          raw_funding_rate_pct: -0.015,
          effective_funding_rate_pct: -0.015,
          interval_hours: 1,
          minutes_to_settlement: 24,
          cap_pct: 2.0,
          floor_pct: -2.0,
          is_capped: false,
          cap_source: "exchange",
          reset_suspected: false,
          interval_transition: {
            exchange: "bybit",
            symbol: "BTWUSDT",
            raw_symbol: "BTWUSDT",
            current_interval_hours: 1,
            phase: "REVERTING",
            urgency: "imminent",
            confidence: "high",
            rule_family: "bybit_16h_025_direct",
            target_interval_hours: 4,
            settled_streak: 14,
            required_streak: 16,
            current_bar_qualifies: true,
            badge_text: "将回4h · 14/16h（最快00:04）",
            badge_tone: "orange",
            detail_text: "BYBIT 预计 00:04 CST 达标切回 4h（14/16h）"
          }
        },
        sell_leg: {
          exchange: "okx",
          market_type: "future",
          premium_pct: 2.1,
          premium_source: "exchange_premium",
          premium_peak_60m_pct: 2.4,
          raw_funding_rate_pct: 1.5,
          effective_funding_rate_pct: 1.5,
          interval_hours: 4,
          minutes_to_settlement: 24,
          cap_pct: 1.5,
          floor_pct: -1.5,
          is_capped: true,
          cap_source: "exchange",
          reset_suspected: false,
          interval_transition: {
            exchange: "okx",
            symbol: "BTWUSDT",
            raw_symbol: "BTW-USDT-SWAP",
            current_interval_hours: 4,
            phase: "ESCALATING",
            urgency: "locked_imminent",
            confidence: "locked",
            rule_family: "okx_step_escalate",
            target_interval_hours: 2,
            badge_text: "临切2h · 锁死触顶",
            badge_tone: "red",
            detail_text: "OKX 当期锁死触顶，结算后 100% 切 2h"
          }
        },
        premium_gap_pct: 2.22,
        premium_trend: "stable",
        spot_spread_pct: null,
        futures_minus_spot_basis_pct: null,
        interval_mismatch: "1h vs 4h",
        hourly_net_funding_pct: 0.39,
        expected_1h_net_funding_pct: 0.015,
        expected_4h_net_funding_pct: 1.56,
        expected_8h_net_funding_pct: 3.12,
        ladder_funding_override_pct: null,
        ladder_funding_label: "",
        below_baseline_p50: false,
        structural_high_p50: false,
        interval_transition_signal: "INTERVAL_ACCEL_TAILWIND"
      },
      equilibrium_analysis: {
        status: "ok",
        target_rr: 2.0,
        live_open_spread_pct: 0.65,
        breakeven_open_pct: 0.42,
        buy_leg_funding: {
          exchange: "bybit",
          market_type: "future",
          side: "long",
          interval_hours: 1,
          next_settlement_ms: NOW_MS + 24 * 60_000,
          minutes_to_settlement: 24,
          progress_ratio: 0.6,
          reported_rate_pct: -0.015,
          projected_current_rate_pct: -0.015,
          steady_rate_pct: -0.015,
          premium_index_pct: -0.12,
          premium_source: "exchange_premium",
          cap_pct: 2.0,
          floor_pct: -2.0,
          cap_source: "exchange",
          formula_family: "bybit",
          current_locked: false,
          twap_ramping_warning: false,
          offhours_half_premium: false,
          near_cap_squeeze: false,
          interval_rebound_warning: false,
          notional_weight: 1.0
        },
        sell_leg_funding: {
          exchange: "okx",
          market_type: "future",
          side: "short",
          interval_hours: 4,
          next_settlement_ms: NOW_MS + 24 * 60_000,
          minutes_to_settlement: 24,
          progress_ratio: 0.9,
          reported_rate_pct: 1.5,
          projected_current_rate_pct: 1.5,
          steady_rate_pct: 1.5,
          premium_index_pct: 2.1,
          premium_source: "exchange_premium",
          cap_pct: 1.5,
          floor_pct: -1.5,
          cap_source: "exchange",
          formula_family: "okx",
          current_locked: true,
          twap_ramping_warning: false,
          offhours_half_premium: false,
          near_cap_squeeze: true,
          interval_rebound_warning: false,
          notional_weight: 1.0
        },
        funding_timeline: [
          {
            offset_minutes: 24,
            at_ms: NOW_MS + 24 * 60_000,
            buy_leg_settled: true,
            sell_leg_settled: true,
            buy_leg_rate_pct: -0.015,
            sell_leg_rate_pct: 1.5,
            buy_leg_cf_pct: 0.015,
            sell_leg_cf_pct: 1.5,
            net_cf_pct: 1.515,
            cumulative_net_cf_pct: 1.515
          }
        ],
        transition_comparison: {
          has_material_change: true,
          impact: "favorable",
          summary_zh: "切换落地后 8h 净资费有望改善（+2.10% → +3.60%）；主保本线仍按现状静态审慎计提",
          switch_events: [
            {
              leg: "sell",
              exchange: "okx",
              from_hours: 4,
              to_hours: 2,
              switch_at_ms: NOW_MS + 24 * 60_000,
              phase: "ESCALATING"
            }
          ],
          static_4h_cf_pct: 1.2,
          dynamic_4h_cf_pct: 2.1,
          static_8h_cf_pct: 2.1,
          dynamic_8h_cf_pct: 3.6,
          static_be_pct: 0.42,
          dynamic_be_pct: 0.18,
          static_rr: 1.8,
          dynamic_rr: 2.9
        }
      }
    });

    vi.mocked(listTriageSignals).mockResolvedValue({
      ...makeSignalsResp(),
      actionable: [accelSig, revertSig]
    });
    vi.mocked(getTriageDossier).mockResolvedValue(baseDossier);

    render(<TriagePage />);

    // 左侧信号列表展示「周期加速」与「周期恢复」徽章，并且透传 trigger_mode
    expect((await screen.findAllByText("周期加速")).length).toBeGreaterThanOrEqual(1);
    expect(screen.getByText("周期恢复")).toBeTruthy();
    await waitFor(() => {
      expect(getTriageDossier).toHaveBeenCalledWith(
        expect.objectContaining({
          signal_id: "sig-ivacc-1",
          trigger_mode: "INTERVAL_ACCEL_ARB"
        }),
        expect.any(AbortSignal)
      );
    });

    // 双腿周期列渲染紧凑进度胶囊 + 8h 时间轴上方展示周期切换影响对比条
    expect(await screen.findByTestId("triage-interval-capsule-buy")).toBeTruthy();
    expect(screen.getByTestId("triage-interval-capsule-buy").textContent).toContain("将回4h · 14/16h");
    expect(screen.getByTestId("triage-interval-capsule-sell").textContent).toContain("临切2h · 锁死触顶");
    const cmpStrip = screen.getByTestId("triage-transition-comparison");
    expect(cmpStrip.textContent).toContain("周期切换·顺风");
    expect(cmpStrip.textContent).toContain("+2.10%");
    expect(cmpStrip.textContent).toContain("+3.60%");
  });

  it("redteam P2: restores verdict trigger_mode badge from dossier on PingDeck deep-link without URL trigger_mode and syncs URL on selectSignal", async () => {
    window.history.replaceState({}, "", "/?page=triage&signal_id=sig-deep-accel");
    const deepDossier = makeDossier({
      signal_id: "sig-deep-accel",
      verdict: {
        ...makeDossier().verdict,
        strategy_type: "FUNDING_CARRY",
        trigger_mode: "INTERVAL_ACCEL_ARB"
      }
    });
    const revSig = {
      ...makeSignalsResp().actionable[0],
      signal_id: "sig-rev-click",
      symbol: "KATUSDT",
      strategy_type: "FUNDING_CARRY",
      route: {
        ...makeSignalsResp().actionable[0].route,
        symbol: "KATUSDT"
      },
      metrics: { open_spread_pct: 1.0, trigger_mode: "INTERVAL_REVERT_ARB" }
    };
    vi.mocked(listTriageSignals).mockResolvedValue({
      ...makeSignalsResp(),
      actionable: [revSig]
    });
    vi.mocked(getTriageDossier).mockResolvedValue(deepDossier);

    render(<TriagePage />);
    // 深链 URL 未带 trigger_mode 时，顶栏仍按后端 dossier.verdict.trigger_mode 展示「周期加速」而非退化为普通「资费套利」
    expect(await screen.findByText("周期加速")).toBeTruthy();

    // 点击左侧周期恢复信号时，URL 参数同步写入 trigger_mode=INTERVAL_REVERT_ARB
    const revCardBtn = screen.getByText("KATUSDT").closest("button");
    expect(revCardBtn).toBeTruthy();
    fireEvent.click(revCardBtn!);
    await waitFor(() => {
      expect(window.location.search).toContain("trigger_mode=INTERVAL_REVERT_ARB");
    });
  });

  it("renders HL 2m denoised badge, steady rate diff, approx decomp strip and spread rationality ledger", async () => {
    const ratDossier = makeDossier({
      route: {
        ...makeDossier().route,
        symbol: "INITUSDT",
        buy_exchange: "hyperliquid",
        buy_market_type: "future",
        sell_exchange: "bybit",
        sell_market_type: "future",
        open_spread_pct: 2.2,
        close_spread_pct: 2.6
      },
      regime_analysis: {
        code: "MANUAL_REVIEW",
        label: "指标复杂·人工研判",
        direction_advice: "MANUAL_REVIEW",
        confidence: "low",
        headline: "人工复核",
        reasons: [],
        rule_change_active: false,
        funding_rule_changes: [],
        buy_leg: {
          exchange: "hyperliquid",
          market_type: "future",
          premium_pct: -1.97,
          raw_premium_pct: -2.71,
          premium_source: "exchange_premium",
          premium_peak_60m_pct: -2.1,
          raw_funding_rate_pct: -0.25,
          effective_funding_rate_pct: -0.25,
          interval_hours: 1,
          minutes_to_settlement: 25,
          cap_pct: 4.0,
          floor_pct: -4.0,
          is_capped: false,
          cap_source: "exchange",
          reset_suspected: false,
          index_price: 1.0
        },
        sell_leg: {
          exchange: "bybit",
          market_type: "future",
          premium_pct: -0.3,
          raw_premium_pct: null,
          premium_source: "exchange_premium",
          premium_peak_60m_pct: -0.4,
          raw_funding_rate_pct: -0.1,
          effective_funding_rate_pct: -0.1,
          interval_hours: 4,
          minutes_to_settlement: 85,
          cap_pct: 0.75,
          floor_pct: -0.75,
          is_capped: false,
          cap_source: "exchange",
          reset_suspected: false,
          index_price: 1.008
        },
        premium_gap_pct: 1.67,
        premium_trend: "normal",
        spot_spread_pct: null,
        futures_minus_spot_basis_pct: null,
        interval_mismatch: "1h vs 4h",
        hourly_net_funding_pct: -0.25,
        expected_1h_net_funding_pct: -0.25,
        expected_4h_net_funding_pct: -1.0,
        expected_8h_net_funding_pct: -2.0,
        ladder_funding_override_pct: -1.0,
        ladder_funding_label: "4h错配保守",
        below_baseline_p50: false,
        structural_high_p50: false
      },
      equilibrium_analysis: {
        status: "ok",
        target_rr: 2.0,
        action_zone: "WAIT_FOR_EQUILIBRIUM",
        direction_verdict: "CURRENT_BETTER",
        live_open_spread_pct: 2.2,
        live_close_spread_pct: 2.6,
        buy_leg_funding: {
          exchange: "hyperliquid",
          market_type: "future",
          side: "long",
          interval_hours: 1,
          next_settlement_ms: NOW_MS + 25 * 60_000,
          minutes_to_settlement: 25,
          progress_ratio: 0.58,
          reported_rate_pct: -0.25,
          projected_current_rate_pct: -0.24,
          steady_rate_pct: -0.12,
          premium_index_pct: -1.97,
          premium_source: "exchange_premium",
          cap_pct: 4.0,
          floor_pct: -4.0,
          cap_source: "protocol_default",
          formula_family: "hl",
          current_locked: false,
          twap_ramping_warning: false,
          offhours_half_premium: false,
          near_cap_squeeze: false,
          interval_rebound_warning: false,
          notional_weight: 1.0,
          index_price: 1.0
        },
        sell_leg_funding: {
          exchange: "bybit",
          market_type: "future",
          side: "short",
          interval_hours: 4,
          next_settlement_ms: NOW_MS + 85 * 60_000,
          minutes_to_settlement: 85,
          progress_ratio: 0.65,
          reported_rate_pct: -0.1,
          projected_current_rate_pct: -0.15,
          steady_rate_pct: -0.16,
          premium_index_pct: -0.3,
          premium_source: "exchange_premium",
          cap_pct: 0.75,
          floor_pct: -0.75,
          cap_source: "exchange",
          formula_family: "cex",
          current_locked: false,
          twap_ramping_warning: false,
          offhours_half_premium: false,
          near_cap_squeeze: false,
          interval_rebound_warning: false,
          notional_weight: 1.0,
          index_price: 1.008
        },
        funding_timeline: [
          {
            offset_minutes: 25,
            at_ms: NOW_MS + 25 * 60_000,
            buy_leg_settled: true,
            sell_leg_settled: false,
            buy_leg_rate_pct: -0.24,
            sell_leg_rate_pct: null,
            buy_leg_cf_pct: 0.24,
            sell_leg_cf_pct: 0,
            net_cf_pct: 0.24,
            cumulative_net_cf_pct: 0.24
          }
        ],
        spread_rationality: {
          status: "ok",
          basis: "open_entry",
          funding_regime: "HEADWIND",
          projected_funding_rate_a: -0.24,
          projected_funding_rate_b: -0.15,
          steady_funding_rate_a: -0.12,
          steady_funding_rate_b: -0.16,
          projected_net_hourly_pct: -0.2,
          steady_net_hourly_pct: -0.25,
          funding_drift_warning: true,
          next_settlement_net_cf_pct: -0.25,
          next_settlement_minutes: 25,
          open_spread_pct: 2.2,
          close_spread_pct: 2.6,
          target_close_pct: null,
          book_width_pct: 0.4,
          round_trip_fee_pct: 0.2,
          net_tradable_spread_pct: 1.8,
          holding_unrealized_loss: false,
          index_diff_pct: 2.1,
          index_divergence_dir: "positive",
          pure_contract_net_spread_pct: -0.3,
          runway_hours: 7.0,
          runway_capped: false,
          runway_settlements: 7,
          runway_pure_hours: 0.0,
          runway_pure_capped: false,
          includes_interval_switch: true,
          interval_switch_note: "含 bybit 4h→1h",
          verdict_code: "BUFFER_MODERATE",
          verdict_label: "缓冲一般",
          verdict_tone: "orange"
        }
      }
    });
    vi.mocked(listTriageSignals).mockResolvedValue(makeSignalsResp());
    vi.mocked(getTriageDossier).mockResolvedValue(ratDossier);

    render(<TriagePage />);
    expect(await screen.findByTestId("triage-prem-denoised-buy")).toBeTruthy();
    expect(screen.getByTestId("triage-prem-denoised-buy").textContent).toBe("2m稳");
    expect(screen.queryByTestId("triage-prem-denoised-sell")).toBeNull();
    expect(screen.getByTestId("triage-proj-steady-buy").textContent).toContain("下期稳态 -0.120%");

    const decompStrip = screen.getByTestId("triage-decomp-strip");
    expect(decompStrip.textContent).toContain("≈");
    expect(decompStrip.textContent).toContain("指数劈叉 · 属成分博弈");
    // 右上角 quickSummary 不再重复输出「两所指数差」
    expect(screen.queryByText(/两所指数差 \+0\.80%/)).toBeNull();

    const ratStrip = screen.getByTestId("triage-rationality-strip");
    expect(ratStrip.textContent).toContain("价差合理性");
    expect(ratStrip.textContent).toContain("-0.25%/h");
    expect(ratStrip.textContent).toContain("+1.80%");
    expect(ratStrip.textContent).toContain("可扛 7.0h（7次结算）");
    expect(ratStrip.textContent).toContain("含 bybit 4h→1h");
    expect(ratStrip.textContent).toContain("纯合约倒挂·赌指数回归");
    expect(ratStrip.textContent).toContain("缓冲一般");
  });

  function makeSentinelItem(symbol: string, overrides: Partial<ArbSentinelItem> = {}): ArbSentinelItem {
    return {
      symbol,
      enabled: true,
      config: {
        weight_drop_pct: 5.0,
        spot_warn_drop_pct: 10.0,
        spot_crash_drop_pct: 17.0,
        spot_5m_crash_pct: 10.0,
        spot_squeeze_pct: 15.0,
        snipe_max_spread_pct: 4.0,
        spread_rush_3m_pct: 2.5
      },
      persisted_isolated_spots: { gate: 0.25 },
      baseline_epoch: 0,
      created_at: new Date(NOW_MS).toISOString(),
      updated_at: new Date(NOW_MS).toISOString(),
      runtime: {
        initialized: true,
        pending_startup_alert: false,
        last_tick_at: new Date(NOW_MS).toISOString(),
        perp_count: 6,
        perp_median_price: 0.16,
        perps: [],
        isolated_spots: [
          {
            exchange: "gate",
            price: 0.24,
            baseline: 0.25,
            from_base_pct: -4.0,
            dev_from_perp_pct: 50.0
          }
        ],
        top_regression_pairs: [
          {
            long_exchange: "hyperliquid",
            short_exchange: "gate",
            open_spread_pct: 26.4,
            net_fr_per_h_pct: -0.4
          }
        ],
        snipe_pair: null,
        constituents: { binance: { gate: 40, okx: 60 } },
        dw_status: {
          binance: {
            query_status: "ok",
            deposit_state: "disabled",
            withdraw_state: "disabled",
            has_spot_market: true,
            enabled_deposit_chains: 0,
            enabled_withdraw_chains: 0,
            total_chains: 1
          },
          gate: {
            query_status: "ok",
            deposit_state: "disabled",
            withdraw_state: "disabled",
            has_spot_market: true,
            enabled_deposit_chains: 0,
            enabled_withdraw_chains: 0,
            total_chains: 1
          }
        },
        recent_alerts: [
          {
            code: "STARTUP",
            level: "normal",
            title: `✅ [${symbol}] 跨所变盘哨兵已上线`,
            sent_at: new Date(NOW_MS).toISOString(),
            delivered: true
          }
        ]
      },
      ...overrides
    };
  }

  it("supports one-click Arb Sentinel toggle in Block 3, 1000PEPE alignment, console Drawer, draft isolation and auto-refresh pause", async () => {
    const solItem = makeSentinelItem("SOL");
    vi.mocked(upsertTriageSentinel).mockResolvedValueOnce({
      ok: true,
      item: solItem,
      max_symbols: 20,
      active_count: 1,
      notifier_ready: true,
      items: [solItem]
    });

    render(<TriagePage />);
    const toggleBtn = await screen.findByTestId("arb-sentinel-toggle-btn");
    expect(toggleBtn.textContent).toContain("开启变盘哨兵");
    expect(screen.queryByTestId("topbar-sentinel-badge")).toBeNull();

    // 开启详情 10s 自动刷新
    fireEvent.click(screen.getByLabelText("详情自动刷新10s"));

    // 1) 一键开启 SOL 变盘哨兵
    fireEvent.click(toggleBtn);
    await waitFor(() => {
      expect(upsertTriageSentinel).toHaveBeenCalledWith({ symbol: "SOL", enabled: true });
    });
    await waitFor(() => {
      expect(screen.getByTestId("arb-sentinel-toggle-btn").textContent).toContain("变盘哨兵中 (6路)");
    });
    const topBadge = screen.getByTestId("topbar-sentinel-badge");
    expect(topBadge.textContent).toContain("哨兵中: SOL");

    // 2) 点击顶栏徽章直开「变盘哨兵控制台」Drawer，同时暂停 10s 自动刷新
    vi.mocked(listTriageSentinels).mockResolvedValue({
      max_symbols: 20,
      active_count: 1,
      notifier_ready: true,
      items: [solItem]
    });
    fireEvent.click(topBadge);
    expect(await screen.findByText(/自动刷新 10s（暂停）/)).toBeTruthy();
    const card = await screen.findByTestId("sentinel-card-SOL");
    expect(card.textContent).toContain("Gate 0.2400");
    expect(card.textContent).toContain("多HL/空Gate +26.40%");
    expect(card.textContent).toContain("BN 充停/提停");

    // 3) 默认折叠的高级阈值展开后编辑草稿，在背景轮询刷新 items 后绝不被覆写
    expect(screen.queryByTestId("sentinel-adv-panel-SOL")).toBeNull();
    fireEvent.click(screen.getByTestId("sentinel-adv-toggle-SOL"));
    const advPanel = await screen.findByTestId("sentinel-adv-panel-SOL");
    const weightInput = within(advPanel).getByLabelText("SOL 指数权重变动阈值") as HTMLInputElement;
    fireEvent.change(weightInput, { target: { value: "8" } });
    expect(Number(weightInput.value)).toBe(8);

    // 点击 Drawer 刷新（模拟轮询更新只读运行态）：草稿值仍保持 8 不被覆盖
    vi.mocked(listTriageSentinels).mockResolvedValueOnce({
      max_symbols: 20,
      active_count: 1,
      notifier_ready: true,
      items: [makeSentinelItem("SOL", { runtime: { ...solItem.runtime, perp_count: 5 } })]
    });
    fireEvent.click(screen.getByTestId("sentinel-drawer-refresh-btn"));
    await waitFor(() => {
      expect(screen.getByTestId("sentinel-card-SOL").textContent).toContain("运行中 (5所)");
    });
    expect(Number(weightInput.value)).toBe(8);

    // 保存高级阈值后应携带修改后的 weight_drop_pct=8 提交
    vi.mocked(upsertTriageSentinel).mockResolvedValueOnce({
      ok: true,
      item: { ...solItem, config: { ...solItem.config, weight_drop_pct: 8 } },
      max_symbols: 20,
      active_count: 1,
      notifier_ready: true,
      items: [{ ...solItem, config: { ...solItem.config, weight_drop_pct: 8 } }]
    });
    fireEvent.click(screen.getByTestId("sentinel-save-adv-SOL"));
    await waitFor(() => {
      expect(upsertTriageSentinel).toHaveBeenCalledWith(
        expect.objectContaining({ symbol: "SOL", enabled: true, weight_drop_pct: 8 })
      );
    });

    // 4) 重置基线与关闭操作
    vi.mocked(upsertTriageSentinel).mockResolvedValueOnce({
      ok: true,
      item: { ...solItem, baseline_epoch: 1 },
      max_symbols: 20,
      active_count: 1,
      notifier_ready: true,
      items: [{ ...solItem, baseline_epoch: 1 }]
    });
    fireEvent.click(screen.getByTestId("sentinel-reset-SOL"));
    await waitFor(() => {
      expect(upsertTriageSentinel).toHaveBeenCalledWith({
        symbol: "SOL",
        enabled: true,
        reset_baseline: true
      });
    });

    vi.mocked(deleteTriageSentinel).mockResolvedValueOnce({
      ok: true,
      removed: true,
      symbol: "SOL",
      max_symbols: 20,
      active_count: 0,
      notifier_ready: true,
      items: []
    });
    fireEvent.click(screen.getByTestId("sentinel-delete-SOL"));
    await waitFor(() => {
      expect(deleteTriageSentinel).toHaveBeenCalledWith("SOL");
    });
    await waitFor(() => {
      expect(screen.queryByTestId("sentinel-card-SOL")).toBeNull();
    });
  });

  it("matches 1000PEPEUSDT dossier with PEPE sentinel without colliding KAVA with AVA", async () => {
    const pepeItem = makeSentinelItem("PEPE");
    const avaItem = makeSentinelItem("AVA");
    vi.mocked(listTriageSentinels).mockResolvedValue({
      max_symbols: 20,
      active_count: 2,
      notifier_ready: true,
      items: [pepeItem, avaItem]
    });
    vi.mocked(getTriageDossier).mockResolvedValue(
      makeDossier({
        route: {
          ...makeDossier().route,
          symbol: "1000PEPEUSDT"
        }
      })
    );

    const { unmount } = render(<TriagePage />);
    await waitFor(() => {
      expect(screen.getByTestId("arb-sentinel-toggle-btn").textContent).toContain("变盘哨兵中 (6路)");
    });
    unmount();

    // KAVAUSDT 绝不误命中 AVA 哨兵
    vi.mocked(getTriageDossier).mockResolvedValue(
      makeDossier({
        route: {
          ...makeDossier().route,
          symbol: "KAVAUSDT"
        }
      })
    );
    render(<TriagePage />);
    await waitFor(() => {
      expect(screen.getByTestId("arb-sentinel-toggle-btn").textContent).toContain("开启变盘哨兵");
    });
  });

  it("renders Arb Sentinel v2 Auto-Hotlist in Drawer with radar toggle, promote-to-manual and unified 24h mute", async () => {
    const initialRadar: ArbSentinelRadarStatus = {
      enabled: true,
      tracked_symbol_count: 386,
      hotlist_max: 10,
      last_scan_at: new Date(NOW_MS).toISOString(),
      storm_paused_exchanges: [],
      hotlist: [
        {
          symbol: "INIT",
          reasons: ["雷达实锤晋升", "现货+18.2%(BN)", "指数差14.4%"],
          score: 157.6,
          entered_at: new Date(NOW_MS).toISOString(),
          promoted_by_radar: true,
          perp_count: 5,
          max_index_gap_pct: 14.4,
          max_abs_prem_pct: 12.1,
          max_spot_dev_pct: 18.2,
          constituents_ready_count: 5,
          constituents: { binance: { binance: 50, binance_future: 50 } },
          last_event: null
        }
      ],
      recent_alerts: [
        {
          symbol: "INIT",
          exchange: "binance",
          regime: "IGNITION_UP",
          code: "RADAR_STEP_BINANCE",
          level: "urgent",
          title: "🚀 起爆型·前半场【P0 改表雷达】[INIT] Binance 指数骤变 +14.4%",
          sent_at: new Date(NOW_MS).toISOString(),
          delivered: true
        }
      ]
    };

    vi.mocked(listTriageSentinels).mockResolvedValue({
      max_symbols: 20,
      active_count: 0,
      notifier_ready: true,
      items: [],
      radar: initialRadar
    });

    render(<TriagePage />);
    const openBtn = await screen.findByTestId("topbar-sentinel-btn");
    fireEvent.click(openBtn);

    const radarCard = await screen.findByTestId("sentinel-radar-card");
    expect(radarCard.textContent).toContain("扫描 386 币");
    expect(screen.getByTestId("sentinel-drawer-hotlist-tag").textContent).toContain("热池 1/10");
    const hotRow = await screen.findByTestId("sentinel-hotlist-row-INIT");
    expect(hotRow.textContent).toContain("INIT");
    expect(hotRow.textContent).toContain("现货+18.2%(BN)");
    expect(hotRow.textContent).toContain("留底 5所");
    expect(screen.getByTestId("sentinel-radar-last-alert").textContent).toContain("起爆型·前半场");

    // 1) 一键 [转固定] -> 复用 upsertTriageSentinel 并把 INIT 从热池移出
    const initManual = makeSentinelItem("INIT");
    vi.mocked(upsertTriageSentinel).mockResolvedValueOnce({
      ok: true,
      item: initManual,
      max_symbols: 20,
      active_count: 1,
      notifier_ready: true,
      items: [initManual],
      radar: { ...initialRadar, hotlist: [] }
    });
    fireEvent.click(screen.getByTestId("sentinel-hotlist-promote-INIT"));
    await waitFor(() => {
      expect(upsertTriageSentinel).toHaveBeenCalledWith({ symbol: "INIT", enabled: true });
    });
    await waitFor(() => {
      expect(screen.queryByTestId("sentinel-hotlist-row-INIT")).toBeNull();
    });

    // 2) 放回热池后点击 [静音24h] -> 复用 muteTriageRoute 统一静音并刷新哨兵列表
    vi.mocked(listTriageSentinels).mockResolvedValueOnce({
      max_symbols: 20,
      active_count: 0,
      notifier_ready: true,
      items: [],
      radar: initialRadar
    });
    fireEvent.click(screen.getByTestId("sentinel-drawer-refresh-btn"));
    await screen.findByTestId("sentinel-hotlist-row-INIT");

    vi.mocked(muteTriageRoute).mockResolvedValueOnce({
      ok: true,
      symbol: "INITUSDT",
      buy_exchange: "*",
      sell_exchange: "*",
      both_directions: true,
      permanent: false,
      expires_at: new Date(NOW_MS + 24 * 3600 * 1000).toISOString(),
      dismissed_signals: 0,
      pruned_watch: 0,
      items: []
    });
    vi.mocked(listTriageSentinels).mockResolvedValueOnce({
      max_symbols: 20,
      active_count: 0,
      notifier_ready: true,
      items: [],
      radar: { ...initialRadar, hotlist: [] }
    });
    fireEvent.click(screen.getByTestId("sentinel-hotlist-mute-INIT"));
    await waitFor(() => {
      expect(muteTriageRoute).toHaveBeenCalledWith({
        symbol: "INITUSDT",
        buy_exchange: "*",
        sell_exchange: "*",
        duration_hours: 24,
        both_directions: true,
        reason: "改表雷达一键静音"
      });
    });
    await waitFor(() => {
      expect(screen.queryByTestId("sentinel-hotlist-row-INIT")).toBeNull();
    });

    // 2.5) 切换全市场改表雷达 P0 范围档位 -> 调用 updateTriageSentinelRadarSettings({ p0_mode: "p1_only" })
    expect(screen.getByTestId("sentinel-radar-p0-mode-bar")).toBeTruthy();
    vi.mocked(updateTriageSentinelRadarSettings).mockResolvedValueOnce({
      ok: true,
      max_symbols: 20,
      active_count: 0,
      notifier_ready: true,
      items: [],
      radar: { ...initialRadar, p0_mode: "p1_only" }
    });
    fireEvent.click(within(screen.getByTestId("sentinel-radar-p0-mode-segmented")).getByText("全降P1观察"));
    await waitFor(() => {
      expect(updateTriageSentinelRadarSettings).toHaveBeenCalledWith({ p0_mode: "p1_only" });
    });
    await waitFor(() => {
      expect(screen.getByTestId("sentinel-radar-p0-mode-bar").textContent).toContain("全部降为 P1 留档观察");
    });

    // 3) 关闭全市场改表雷达总开关 -> 调用 updateTriageSentinelRadarSettings(false)
    vi.mocked(updateTriageSentinelRadarSettings).mockResolvedValueOnce({
      ok: true,
      max_symbols: 20,
      active_count: 0,
      notifier_ready: true,
      items: [],
      radar: { ...initialRadar, enabled: false, tracked_symbol_count: 0, hotlist: [] }
    });
    fireEvent.click(screen.getByTestId("sentinel-radar-switch"));
    await waitFor(() => {
      expect(updateTriageSentinelRadarSettings).toHaveBeenCalledWith(false);
    });
    await waitFor(() => {
      expect(screen.getByTestId("sentinel-radar-card").textContent).toContain("已关闭");
    });
  });

  it("renders hero funding/cycle/premium summary table at top, deduplicates regime+rule warnings into collapsible review bar, and toggles caps details drawer", async () => {
    const heroDossier = makeDossier({
      route: {
        ...makeDossier().route,
        symbol: "INITUSDT",
        buy_exchange: "hyperliquid",
        buy_market_type: "future",
        buy_hl_dex: "main",
        buy_ask: 0.19378,
        sell_exchange: "bybit",
        sell_market_type: "future",
        sell_bid: 0.20612,
        open_spread_pct: 6.17,
        close_spread_pct: 6.28
      },
      verdict: {
        ...makeDossier().verdict,
        level: "AMBER_CAUTION",
        label: "需人工复核提醒项",
        hard_flags: [],
        soft_warnings: [
          {
            code: "HL_DEEP_PREMIUM",
            severity: "warning",
            title: "买腿 hyperliquid 深溢价易触发动态风控(-1.4%)",
            detail: "买腿溢价已深跌至 -1.36%"
          },
          {
            code: "FUNDING_RULE_CHANGE_NOTICE",
            severity: "warning",
            title: "资费周期/费率上限切换窗口",
            detail: "Bybit 近期存在结算周期调整公告"
          },
          {
            code: "HIGH_P50",
            severity: "warning",
            title: "高 P50 结构性贴水（24h 中位 +3.66%）",
            detail: "24h 中位贴水偏高"
          }
        ]
      },
      regime_analysis: {
        code: "FUNDING_INTERVAL_CHANGE",
        label: "资费周期/上限切换",
        direction_advice: "WATCH_RULE_CHANGE",
        confidence: "medium",
        headline: "资费规则切换窗口：近期有结算周期或费率上限变化，均衡价差易阶跃重定价，请人工重点盯盘",
        reasons: [],
        rule_change_active: true,
        funding_rule_changes: [],
        buy_leg: {
          exchange: "hyperliquid",
          market_type: "future",
          premium_pct: -1.36,
          raw_premium_pct: -1.42,
          premium_source: "exchange_premium",
          premium_peak_60m_pct: -1.5,
          premium_delta_15m_pct: 0.4,
          premium_delta_span_min: 15,
          raw_funding_rate_pct: -0.165,
          effective_funding_rate_pct: -0.164,
          interval_hours: 1,
          minutes_to_settlement: 57,
          cap_pct: 4.0,
          floor_pct: -4.0,
          is_capped: false,
          cap_source: "exchange",
          reset_suspected: false,
          index_price: 0.1965
        },
        sell_leg: {
          exchange: "bybit",
          market_type: "future",
          premium_pct: -2.23,
          raw_premium_pct: null,
          premium_source: "exchange_premium",
          premium_peak_60m_pct: -2.5,
          premium_delta_15m_pct: 0.6,
          premium_delta_span_min: 15,
          raw_funding_rate_pct: -0.282,
          effective_funding_rate_pct: -0.273,
          interval_hours: 1,
          minutes_to_settlement: 57,
          cap_pct: 2.0,
          floor_pct: -2.0,
          is_capped: false,
          cap_source: "exchange",
          reset_suspected: false,
          index_price: 0.2116,
          interval_transition: {
            exchange: "bybit",
            symbol: "INITUSDT",
            raw_symbol: "INITUSDT",
            current_interval_hours: 1,
            phase: "REVERTING",
            urgency: "watch",
            confidence: "medium",
            rule_family: "bybit_16h_025_direct",
            target_interval_hours: 4,
            settled_streak: 0,
            required_streak: 16,
            earliest_switch_cst: "04:00",
            badge_text: "待回4h · 0/16h (本期超0.025%)",
            badge_tone: "orange",
            detail_text: "连续 16h 费率 ≤ 0.025% 后切回 4h"
          }
        },
        premium_gap_pct: -0.87,
        premium_trend: "normal",
        spot_spread_pct: null,
        futures_minus_spot_basis_pct: null,
        interval_mismatch: null,
        hourly_net_funding_pct: -0.12,
        expected_1h_net_funding_pct: -0.12,
        expected_4h_net_funding_pct: -0.66,
        expected_8h_net_funding_pct: -1.32,
        ladder_funding_override_pct: null,
        ladder_funding_label: "",
        below_baseline_p50: false,
        structural_high_p50: true
      },
      equilibrium_analysis: {
        status: "ok",
        target_rr: 2.0,
        live_open_spread_pct: 6.17,
        buy_leg_funding: {
          exchange: "hyperliquid",
          market_type: "future",
          side: "long",
          interval_hours: 1,
          next_settlement_ms: NOW_MS + 57 * 60_000,
          minutes_to_settlement: 57,
          progress_ratio: 0.05,
          reported_rate_pct: -0.165,
          projected_current_rate_pct: -0.164,
          steady_rate_pct: -0.164,
          premium_index_pct: -1.36,
          premium_source: "exchange_premium",
          cap_pct: 4.0,
          floor_pct: -4.0,
          cap_source: "exchange",
          formula_family: "hl",
          current_locked: false,
          twap_ramping_warning: false,
          offhours_half_premium: false,
          near_cap_squeeze: false,
          interval_rebound_warning: false,
          notional_weight: 1.0,
          index_price: 0.1965
        },
        sell_leg_funding: {
          exchange: "bybit",
          market_type: "future",
          side: "short",
          interval_hours: 1,
          next_settlement_ms: NOW_MS + 57 * 60_000,
          minutes_to_settlement: 57,
          progress_ratio: 0.05,
          reported_rate_pct: -0.282,
          projected_current_rate_pct: -0.273,
          steady_rate_pct: -0.273,
          premium_index_pct: -2.23,
          premium_source: "exchange_premium",
          cap_pct: 2.0,
          floor_pct: -2.0,
          cap_source: "exchange",
          formula_family: "bybit",
          current_locked: false,
          twap_ramping_warning: false,
          offhours_half_premium: false,
          near_cap_squeeze: false,
          interval_rebound_warning: false,
          notional_weight: 1.0,
          index_price: 0.2116
        },
        funding_timeline: [
          {
            offset_minutes: 57,
            at_ms: NOW_MS + 57 * 60_000,
            buy_leg_settled: true,
            sell_leg_settled: true,
            buy_leg_rate_pct: -0.164,
            sell_leg_rate_pct: -0.273,
            buy_leg_cf_pct: 0.164,
            sell_leg_cf_pct: -0.273,
            net_cf_pct: -0.12,
            cumulative_net_cf_pct: -0.12
          },
          {
            offset_minutes: 237,
            at_ms: NOW_MS + 237 * 60_000,
            buy_leg_settled: true,
            sell_leg_settled: true,
            buy_leg_rate_pct: -0.164,
            sell_leg_rate_pct: -0.273,
            buy_leg_cf_pct: 0.164,
            sell_leg_cf_pct: -0.273,
            net_cf_pct: -0.18,
            cumulative_net_cf_pct: -0.66
          }
        ]
      }
    });
    const ethDossier = makeDossier({
      signal_id: "sig-eth-2",
      route: {
        ...makeDossier().route,
        symbol: "ETHUSDT",
        buy_exchange: "okx",
        sell_exchange: "bybit"
      }
    });
    vi.mocked(getTriageDossier)
      .mockResolvedValueOnce(heroDossier)
      .mockResolvedValueOnce(ethDossier);

    render(<TriagePage />);

    // 1) 首屏顶部直接展示当前费率主数字、变周期时机胶囊（含最快切换时间补全）、溢价指数与净资费/溢价差 KPI
    const heroTable = await screen.findByTestId("triage-hero-funding-table");
    expect(within(heroTable).getByTestId("triage-cur-rate-buy").textContent).toBe("-0.165%");
    expect(within(heroTable).getByTestId("triage-cur-rate-sell").textContent).toBe("-0.282%");
    expect(within(heroTable).getByTestId("triage-interval-capsule-sell").textContent).toContain("待回4h · 0/16h (本期超0.025%)");
    expect(within(heroTable).getByTestId("triage-interval-capsule-sell").textContent).toContain("最快 04:00");
    expect(within(heroTable).getByTestId("triage-prem-cell-buy").textContent).toContain("-1.36%");
    expect(within(heroTable).getByTestId("triage-prem-cell-sell").textContent).toContain("-2.23%");
    expect(screen.getByTestId("triage-topbar-net-funding-kpi").textContent).toContain("-0.12%");
    expect(screen.getByTestId("triage-topbar-net-funding-kpi").textContent).toContain("4h 累计 -0.66%");
    expect(screen.getByTestId("triage-topbar-prem-diff-kpi").textContent).toContain("-0.87%");

    // 2) FUNDING_INTERVAL_CHANGE 与 FUNDING_RULE_CHANGE_NOTICE 合并去重：3 条 soft + 1 条 regime 合并为 3 项复核，默认收起
    expect(screen.getByTestId("triage-hero-review-pill").textContent).toContain("3 项复核");
    expect(screen.queryByTestId("triage-review-list")).toBeNull();
    fireEvent.click(screen.getByTestId("triage-hero-review-pill"));
    const reviewList = await screen.findByTestId("triage-review-list");
    expect(reviewList.textContent).toContain("Bybit 近期存在结算周期调整公告");
    expect(reviewList.textContent).toContain("买腿 hyperliquid 深溢价易触发动态风控(-1.4%)");
    expect(reviewList.textContent).toContain("高 P50 结构性贴水");

    // 3) 下方明细卡的「资费上下限与预计明细」默认收起，点击展开展示 ±4.00% / ±2.00%
    const capsToggle = screen.getByTestId("triage-funding-caps-toggle");
    expect(capsToggle.textContent).toContain("±4.00% / ±2.00%");
    fireEvent.click(capsToggle);
    expect(await screen.findByText("±4.00%")).toBeTruthy();
    expect(screen.getByText("±2.00%")).toBeTruthy();

    // 4) 切换其他标的时自动重置展开态，避免跨标的残留
    fireEvent.click(screen.getByRole("button", { name: /ETHUSDT/ }));
    expect(await screen.findByRole("heading", { name: "ETHUSDT" })).toBeTruthy();
    expect(screen.queryByTestId("triage-review-list")).toBeNull();
  });

  it("redteam fixes: keeps route venues/prices visible when funding degrades, preserves multi-venue delist alerts, and prioritizes danger tone over amber warning count", async () => {
    const degradedFundingDossier = makeDossier({
      route: {
        ...makeDossier().route,
        symbol: "INITUSDT",
        buy_exchange: "hyperliquid",
        buy_market_type: "future",
        buy_hl_dex: "xyz",
        buy_ask: 0.19378,
        sell_exchange: "bybit",
        sell_market_type: "future",
        sell_bid: 0.20612
      },
      verdict: {
        ...makeDossier().verdict,
        level: "AMBER_CAUTION",
        label: "高溢价错配僵局",
        hard_flags: [
          {
            code: "DELISTING_ANNOUNCED",
            severity: "hard",
            title: "下架币：Gate(合约 12-25 16:00)",
            detail: "Gate 下架公告详情"
          }
        ],
        soft_warnings: [
          {
            code: "DELISTING_ANNOUNCED",
            severity: "warning",
            title: "下架币：Bybit(合约 12-26 16:00)",
            detail: "Bybit 下架公告详情"
          },
          {
            code: "HIGH_P50",
            severity: "warning",
            title: "高 P50 结构性贴水",
            detail: "24h 中位贴水偏高"
          }
        ]
      },
      funding_and_events: {
        ...makeDossier().funding_and_events,
        buy_funding_rate_pct: null,
        sell_funding_rate_pct: null,
        current_cycle_edge_pct: null,
        immediate_settlement: {
          ok: false,
          next_settlement_time: null,
          minutes_to_settlement: null,
          immediate_net_cashflow_pct: -9.99,
          long_settles_next: false,
          short_settles_next: false,
          conservative_expected_pnl_pct: null,
          reason: "unavailable"
        }
      },
      regime_analysis: {
        code: "PRICED_IN_FUNDING_TRAP",
        label: "高溢价错配僵局",
        direction_advice: "AVOID_BOTH",
        confidence: "high",
        headline: "正反皆不宜：高溢价已被价差折现",
        reasons: [],
        rule_change_active: false,
        funding_rule_changes: [],
        buy_leg: {
          exchange: "hyperliquid",
          market_type: "future",
          premium_pct: null,
          premium_source: "unavailable",
          premium_peak_60m_pct: null,
          raw_funding_rate_pct: null,
          effective_funding_rate_pct: null,
          interval_hours: null,
          minutes_to_settlement: null,
          cap_pct: null,
          floor_pct: null,
          is_capped: false,
          cap_source: "none",
          reset_suspected: false
        },
        sell_leg: {
          exchange: "bybit",
          market_type: "future",
          premium_pct: null,
          premium_source: "unavailable",
          premium_peak_60m_pct: null,
          raw_funding_rate_pct: null,
          effective_funding_rate_pct: null,
          interval_hours: null,
          minutes_to_settlement: null,
          cap_pct: null,
          floor_pct: null,
          is_capped: false,
          cap_source: "none",
          reset_suspected: false
        },
        premium_gap_pct: null,
        premium_trend: "normal",
        spot_spread_pct: null,
        futures_minus_spot_basis_pct: null,
        interval_mismatch: null,
        hourly_net_funding_pct: null,
        expected_1h_net_funding_pct: null,
        expected_4h_net_funding_pct: null,
        expected_8h_net_funding_pct: null,
        ladder_funding_override_pct: null,
        ladder_funding_label: "",
        below_baseline_p50: false,
        structural_high_p50: false
      },
      equilibrium_analysis: {
        status: "unavailable",
        target_rr: 2.0,
        error: "双腿快照缺失"
      }
    });
    vi.mocked(getTriageDossier).mockResolvedValueOnce(degradedFundingDossier);

    render(<TriagePage />);
    const heroTable = await screen.findByTestId("triage-hero-funding-table");
    // 1) 资费/溢价缺失时仍保留双腿交易所、Hyperliquid DEX 与买卖价
    expect(heroTable.textContent).toContain("hyperliquid");
    expect(heroTable.textContent).toContain("xyz");
    expect(heroTable.textContent).toContain("@ 0.19378");
    expect(heroTable.textContent).toContain("bybit");
    expect(heroTable.textContent).toContain("@ 0.20612");

    // 2) immediate_settlement.ok=false 时不得把失效值 -9.99% 泄露进净资费 KPI
    expect(screen.getByTestId("triage-topbar-net-funding-kpi").textContent).not.toContain("-9.99%");

    // 3) 多所下架公告全部独立展示，不被单条 find() 丢弃
    expect(screen.getByText(/⚠️ 下架币：Gate\(合约 12-25 16:00\)/)).toBeTruthy();
    expect(screen.getByText(/⚠️ 下架币：Bybit\(合约 12-26 16:00\)/)).toBeTruthy();

    // 4) PRICED_IN_FUNDING_TRAP (error 态势) 优先呈现红色 is-danger，不被 soft warning 盖成黄色 is-warn
    expect(screen.getByTestId("triage-review-box").className).toContain("is-danger");
    expect(screen.getByTestId("triage-hero-review-pill").className).toContain("is-danger");
  });

  it("supports hiding right detail (pausing dossier fetches), shortcut guards, stealth mode, and standalone queue mode (#T011)", async () => {
    window.history.replaceState({}, "", "/?page=triage");
    localStorage.removeItem("taoli1:triage-detail-hidden.v1");
    localStorage.removeItem("taoli1:triage-stealth-mode.v1");

    vi.mocked(listTriageSignals).mockResolvedValue(makeSignalsResp());
    vi.mocked(getTriageDossier).mockResolvedValue(makeDossier());

    const { unmount } = render(<TriagePage />);
    await screen.findByTestId("triage-toggle-detail-btn");
    await waitFor(() => expect(vi.mocked(getTriageDossier).mock.calls.length).toBeGreaterThanOrEqual(1));

    // 点击「隐藏详情」：卸载右侧、持久化并暂停 dossier 请求
    const beforeHideCalls = vi.mocked(getTriageDossier).mock.calls.length;
    fireEvent.click(screen.getByTestId("triage-toggle-detail-btn"));
    expect(localStorage.getItem("taoli1:triage-detail-hidden.v1")).toBe("1");
    expect(document.querySelector(".triage-dossier-col")).toBeNull();

    // 搜索框聚焦时按 ] 不误触展开
    const searchInput = screen.getByPlaceholderText("搜币种 / 交易所");
    fireEvent.keyDown(searchInput, { key: "]" });
    expect(document.querySelector(".triage-dossier-col")).toBeNull();

    // 点击素色低调开关：缩写币名并转单色等宽模式
    fireEvent.click(screen.getByTestId("triage-stealth-toggle"));
    expect(localStorage.getItem("taoli1:triage-stealth-mode.v1")).toBe("1");
    expect(document.querySelector(".triage-page.is-stealth")).toBeTruthy();
    expect(document.querySelector(".triage-stealth-sym")?.textContent).toBe("SOL");
    expect(vi.mocked(getTriageDossier).mock.calls.length).toBe(beforeHideCalls);

    // 非输入态按 ] 重新展开详情并恢复拉取 dossier
    fireEvent.keyDown(window, { key: "]" });
    await waitFor(() => expect(document.querySelector(".triage-dossier-col")).toBeTruthy());
    await waitFor(() => expect(vi.mocked(getTriageDossier).mock.calls.length).toBeGreaterThan(beforeHideCalls));
    unmount();

    // 独立纯队列小窗 mode=queue：不拉 dossier，点击卡片通过 window.opener.postMessage 联动主窗
    vi.mocked(getTriageDossier).mockClear();
    window.history.replaceState({}, "", "/?page=triage&mode=queue");
    const openerPostMessage = vi.fn();
    const openerFocus = vi.fn();
    const origOpener = window.opener;
    Object.defineProperty(window, "opener", {
      configurable: true,
      value: { closed: false, postMessage: openerPostMessage, focus: openerFocus },
    });
    try {
      render(<TriagePage />);
      const openFullBtn = await screen.findByTestId("triage-open-full-btn");
      expect(openFullBtn).toBeTruthy();
      expect(document.querySelector(".triage-topbar")).toBeNull();
      expect(document.querySelector(".triage-dossier-col")).toBeNull();
      await waitFor(() => expect(document.querySelector(".triage-signal-item")).toBeTruthy());
      expect(vi.mocked(getTriageDossier)).not.toHaveBeenCalled();

      fireEvent.click(document.querySelector(".triage-signal-item")!);
      expect(openerPostMessage).toHaveBeenCalledWith(
        expect.objectContaining({
          type: "taoli1:floating-watch-navigate",
          destination: expect.stringContaining("page=triage"),
        }),
        window.location.origin
      );
      expect(openerPostMessage.mock.calls[0][0].destination).not.toContain("mode=queue");
      expect(openerFocus).toHaveBeenCalled();
    } finally {
      Object.defineProperty(window, "opener", { configurable: true, value: origOpener });
      localStorage.removeItem("taoli1:triage-detail-hidden.v1");
      localStorage.removeItem("taoli1:triage-stealth-mode.v1");
    }
  });

  it("renders 2A compact shared-grid queue cards in colored and stealth modes with spot -- and near-cap highlights (#T024)", async () => {
    window.history.replaceState({}, "", "/?page=triage&mode=queue");
    localStorage.setItem("taoli1:triage-stealth-mode.v1", "0");
    const baseResp = makeSignalsResp();
    const now = Date.now();
    vi.mocked(listTriageSignals).mockResolvedValue({
      ...baseResp,
      actionable: [
        {
          ...baseResp.actionable[0],
          signal_id: "sig-init-2a",
          symbol: "INITUSDT",
          score: 86,
          expires_at_ms: now + 174_000,
          route: {
            symbol: "INITUSDT",
            pair_type: "FF",
            buy_exchange: "binance",
            buy_market_type: "future",
            sell_exchange: "okx",
            sell_market_type: "future",
          },
          metrics: {
            open_spread_pct: 24.46,
            close_spread_pct: 24.48,
            executable_open_pct: 10.0,
            buy_premium_pct: 0,
            sell_premium_pct: -11.6699,
            premium_diff_pct: -11.6699,
            buy_funding_rate_pct: 0.005,
            sell_funding_rate_pct: -1,
            funding_diff_pct: -1.005,
            buy_funding_interval_hours: 4,
            sell_funding_interval_hours: 1,
            buy_funding_cap_pct: 0.005,
            buy_funding_floor_pct: -0.005,
            sell_funding_cap_pct: 1,
            sell_funding_floor_pct: -1,
            conservative_net_edge_pct: 8.53,
            max_positive_edge_usdt: 13200,
            volume_24h_usdt: 13900000,
          },
          red_flags: [],
        },
        {
          ...baseResp.actionable[0],
          signal_id: "sig-sf-2a",
          symbol: "ETHUSDT",
          score: 72,
          expires_at_ms: now + 90_000,
          route: {
            symbol: "ETHUSDT",
            pair_type: "SF",
            buy_exchange: "bybit",
            buy_market_type: "spot",
            sell_exchange: "bybit",
            sell_market_type: "future",
          },
          metrics: {
            open_spread_pct: 0.85,
            close_spread_pct: 0.9,
            sell_premium_pct: 0.25,
            sell_funding_rate_pct: 0.05,
            sell_funding_interval_hours: 8,
            sell_funding_cap_pct: 0.75,
            sell_funding_floor_pct: -0.5,
            conservative_net_edge_pct: 0.2,
          },
          red_flags: [],
        },
      ],
      watch: [],
    });

    try {
      render(<TriagePage />);
      const cards = await waitFor(() => {
        const els = document.querySelectorAll(".triage-signal-2a");
        expect(els.length).toBe(2);
        return els;
      });
      const initCard = cards[0];
      expect(initCard.textContent).toContain("INIT");
      expect(initCard.textContent).toContain("+24.46% / +24.48%");
      expect(initCard.textContent).toContain("-11.67");
      expect(initCard.textContent).toContain("-11.6699");
      expect(initCard.textContent).toContain("-1.005");
      expect(initCard.textContent).toContain("0.005/4h/0.005");
      expect(initCard.textContent).toContain("-1/1h/1");
      expect(initCard.textContent).toContain("净 +8.53% · 容 13.2k · 额 13.9M");
      expect(initCard.querySelector(".triage-2a-iv-4h")?.textContent).toBe("4h");
      expect(initCard.querySelector(".triage-2a-iv-1h")?.textContent).toBe("1h");
      expect(initCard.querySelectorAll(".triage-2a-cap-hit").length).toBe(2);

      // 现货腿显 Bybit现 → Bybit永 与 --
      const sfCard = cards[1];
      expect(sfCard.textContent).toContain("Bybit现");
      expect(sfCard.textContent).toContain("Bybit永");
      expect(sfCard.textContent).toContain("+0.05");
      expect(sfCard.textContent).toContain("0.05/8h/0.75");

      // 素色低调模式保留全部 2A 数字，以点下划线区分 1h 与逼近上限
      fireEvent.click(screen.getByTestId("triage-stealth-toggle"));
      expect(document.querySelector(".triage-page.is-stealth")).toBeTruthy();
      expect(initCard.textContent).toContain("0.005/4h/0.005");
      expect(initCard.textContent).toContain("-1/1h/1");
      expect(initCard.querySelector(".triage-2a-iv-1h")).toBeNull();
      expect(initCard.querySelectorAll(".triage-2a-stealth-mark").length).toBeGreaterThanOrEqual(3);
    } finally {
      localStorage.removeItem("taoli1:triage-stealth-mode.v1");
    }
  });

  it("supports scoped Arb Sentinel launch in Block 3, live 0% constituent chips, draft poll isolation and atomic scope save", async () => {
    window.history.replaceState({}, "", "/?page=triage");
    localStorage.removeItem("taoli1:triage-detail-hidden.v1");
    localStorage.removeItem("taoli1:triage-stealth-mode.v1");

    const baseSignals = makeSignalsResp();
    vi.mocked(listTriageSignals).mockResolvedValue({
      ...baseSignals,
      actionable: [
        {
          ...baseSignals.actionable[0],
          symbol: "INITUSDT",
          route: {
            ...baseSignals.actionable[0].route,
            symbol: "INITUSDT",
            buy_exchange: "binance",
            sell_exchange: "gate"
          }
        }
      ]
    });
    vi.mocked(getTriageDossier).mockResolvedValue(
      makeDossier({
        route: {
          ...makeDossier().route,
          symbol: "INITUSDT",
          buy_exchange: "binance",
          sell_exchange: "gate"
        }
      })
    );
    vi.mocked(listIndexComponentSnapshots).mockResolvedValue([
      {
        exchange: "gate",
        symbol: "INITUSDT",
        component_hash: "h-gate-init",
        source: "gate-index-constituents",
        observed_at: new Date(NOW_MS).toISOString(),
        components: [
          { source: "OKXFutures", symbol: "INIT-USDT-SWAP", weight: 0.5, price: 0.218 },
          { source: "BybitFutures", symbol: "INITUSDT", weight: 0.25, price: 0.218 },
          { source: "GateFutures", symbol: "INIT_USDT", weight: 0.25, price: 0.218 },
          { source: "BinanceFutures", symbol: "INITUSDT", weight: 0, price: 0.201 },
          { source: "BitgetFutures", symbol: "INITUSDT", weight: 0, price: 0.202 },
          { source: "bitfinex", symbol: "INITUSDT", weight: 0, price: 0.203, extra: { marketType: "futures" } }
        ]
      }
    ]);
    vi.mocked(listTriageSentinels).mockResolvedValue({
      max_symbols: 20,
      active_count: 0,
      notifier_ready: true,
      items: []
    });

    const scopedInitItem = makeSentinelItem("INIT", {
      config: {
        weight_drop_pct: 5.0,
        spot_warn_drop_pct: 10.0,
        spot_crash_drop_pct: 17.0,
        spot_5m_crash_pct: 10.0,
        spot_squeeze_pct: 15.0,
        snipe_max_spread_pct: 4.0,
        spread_rush_3m_pct: 2.5,
        watch_exchanges: ["gate"],
        watch_signals: ["S1"],
        watch_constituents: ["binance_future", "bitget_future"]
      },
      runtime: {
        ...makeSentinelItem("INIT").runtime,
        constituents: {
          gate: {
            okx_future: 50,
            bybit_future: 25,
            gate_future: 25,
            binance_future: 0,
            bitget_future: 0
          }
        }
      }
    });

    render(<TriagePage />);
    const toggleBtn = await screen.findByTestId("arb-sentinel-toggle-btn");
    const scopedBtn = await screen.findByTestId("arb-sentinel-scoped-btn");
    expect(toggleBtn.textContent).toContain("开启变盘哨兵");
    expect(scopedBtn.textContent).toContain("定所开启");

    await waitFor(() => {
      expect(vi.mocked(listIndexComponentSnapshots)).toHaveBeenCalled();
    });
    const snapshotCallsBeforeClick = vi.mocked(listIndexComponentSnapshots).mock.calls.length;

    // 1) 点击「定所开启」：打开抽屉、自动预填 INIT 并展开精准范围区，且零额外快照请求
    fireEvent.click(scopedBtn);
    const quickInput = (await screen.findByTestId("sentinel-quick-input")) as HTMLInputElement;
    await waitFor(() => {
      expect(quickInput.value).toBe("INIT");
    });
    expect(screen.getByTestId("sentinel-quick-scope-panel")).toBeTruthy();
    expect(vi.mocked(listIndexComponentSnapshots).mock.calls.length).toBe(snapshotCallsBeforeClick);

    // 2) 点选 Gate + 仅 S1 指数改表 + 实时 0% 成分 chip (binance_future / bitget_future)
    fireEvent.click(screen.getByTestId("sentinel-quick-ex-gate"));
    fireEvent.click(screen.getByTestId("sentinel-quick-sig-s1only"));
    const bnChip = await screen.findByTestId("sentinel-quick-chip-binance_future");
    const bgChip = await screen.findByTestId("sentinel-quick-chip-bitget_future");
    const bfChip = await screen.findByTestId("sentinel-quick-chip-bitfinex_future");
    expect(bnChip.textContent).toContain("binance_future 0%");
    expect(bgChip.textContent).toContain("bitget_future 0%");
    expect(bfChip.textContent).toContain("bitfinex_future 0%");
    fireEvent.click(bnChip);
    fireEvent.click(bgChip);

    vi.mocked(upsertTriageSentinel).mockResolvedValueOnce({
      ok: true,
      item: scopedInitItem,
      max_symbols: 20,
      active_count: 1,
      notifier_ready: true,
      items: [scopedInitItem]
    });
    fireEvent.click(screen.getByTestId("sentinel-quick-start-btn"));

    await waitFor(() => {
      expect(upsertTriageSentinel).toHaveBeenCalledWith({
        symbol: "INIT",
        enabled: true,
        watch_exchanges: ["gate"],
        watch_signals: ["S1"],
        watch_constituents: ["binance_future", "bitget_future"]
      });
    });

    // 3) 区块 3 按钮显示紧凑范围，抽屉卡片头部展示范围徽章且权重行露出全部 5 个成分含 0%
    await waitFor(() => {
      expect(screen.getByTestId("arb-sentinel-toggle-btn").textContent).toContain("变盘哨兵中 (Gate·S1");
    });
    const initCard = await screen.findByTestId("sentinel-card-INIT");
    const badges = within(initCard).getByTestId("sentinel-scope-badges-INIT");
    expect(badges.textContent).toContain("仅 Gate");
    expect(badges.textContent).toContain("仅 S1");
    expect(badges.textContent).toContain("关注: binance_future, bitget_future");
    expect(initCard.textContent).toContain("binance_future:0%");
    expect(initCard.textContent).toContain("bitget_future:0%");
    expect(initCard.textContent).toContain("okx_future:50%");

    // 4) 展开「范围与高级阈值」，编辑范围草稿并在轮询刷新 items 后不被覆写，保存时原子提交
    fireEvent.click(screen.getByTestId("sentinel-adv-toggle-INIT"));
    const advPanel = await screen.findByTestId("sentinel-adv-panel-INIT");
    fireEvent.click(within(advPanel).getByTestId("sentinel-draft-ex-INIT-okx"));
    fireEvent.click(within(advPanel).getByTestId("sentinel-draft-sig-all-INIT"));
    fireEvent.click(within(advPanel).getByTestId("sentinel-draft-chip-INIT-bitget_future"));

    // 模拟 8s 后台轮询刷新运行态（perp_count: 6 -> 5）
    vi.mocked(listTriageSentinels).mockResolvedValueOnce({
      max_symbols: 20,
      active_count: 1,
      notifier_ready: true,
      items: [
        makeSentinelItem("INIT", {
          config: scopedInitItem.config,
          runtime: { ...scopedInitItem.runtime, perp_count: 5 }
        })
      ]
    });
    fireEvent.click(screen.getByTestId("sentinel-drawer-refresh-btn"));
    await waitFor(() => {
      expect(screen.getByTestId("sentinel-card-INIT").textContent).toContain("运行中 (5所)");
    });

    // 保存后验证草稿未被轮询覆写，且显式提交 watch_signals=[] 清空信号筛选
    const updatedItem = makeSentinelItem("INIT", {
      config: {
        ...scopedInitItem.config,
        watch_exchanges: ["okx", "gate"],
        watch_signals: [],
        watch_constituents: ["binance_future"]
      }
    });
    vi.mocked(upsertTriageSentinel).mockResolvedValueOnce({
      ok: true,
      item: updatedItem,
      max_symbols: 20,
      active_count: 1,
      notifier_ready: true,
      items: [updatedItem]
    });
    fireEvent.click(screen.getByTestId("sentinel-save-adv-INIT"));

    await waitFor(() => {
      expect(upsertTriageSentinel).toHaveBeenCalledWith(
        expect.objectContaining({
          symbol: "INIT",
          enabled: true,
          watch_exchanges: ["okx", "gate"],
          watch_signals: [],
          watch_constituents: ["binance_future"]
        })
      );
    });

    // 5) 红队 P2-2：展开顶部「精准范围」且全部不选提交时，须显式传空数组 [] 恢复全量而非留空沿用旧范围
    fireEvent.click(screen.getByTestId("sentinel-quick-scope-toggle"));
    fireEvent.change(screen.getByTestId("sentinel-quick-input"), { target: { value: "INIT" } });
    const fullInitItem = makeSentinelItem("INIT");
    vi.mocked(upsertTriageSentinel).mockResolvedValueOnce({
      ok: true,
      item: fullInitItem,
      max_symbols: 20,
      active_count: 1,
      notifier_ready: true,
      items: [fullInitItem]
    });
    fireEvent.click(screen.getByTestId("sentinel-quick-start-btn"));
    await waitFor(() => {
      expect(upsertTriageSentinel).toHaveBeenCalledWith({
        symbol: "INIT",
        enabled: true,
        watch_exchanges: [],
        watch_signals: [],
        watch_constituents: []
      });
    });
  });

  it("folds finished/expired drafts, counts only active in badge, and clears finished safely (#T017)", async () => {
    window.history.replaceState({}, "", "/?page=triage&mode=queue");
    localStorage.removeItem("taoli1:triage-stealth-mode.v1");

    const now = Date.now();
    const mkDraft = (id: string, status: string, expiresOffsetMs: number, expired = false): AstroDraftRecord => ({
      draft_id: id,
      source: "web_session",
      pair_name: `${id.toUpperCase()}-TEST`,
      pair_type: "FR",
      expected_action: "CREATE_PAUSED",
      open_spread_pct: "1.2",
      close_spread_pct: "0.3",
      authoritative_pair: { buyEx: "okx", sellEx: "bybit" },
      diff: [],
      warnings: [],
      created_at_ms: now - 10_000,
      expires_at_ms: now + expiresOffsetMs,
      remaining_sec: Math.max(0, Math.floor(expiresOffsetMs / 1000)),
      expired,
      status,
      result_message: "",
      confirmed_at_ms: status === "confirmed" ? now - 5_000 : null
    });

    const finishedOnly: AstroDraftRecord[] = Array.from({ length: 15 }, (_, i) =>
      mkDraft(`d${i}`, i % 2 === 0 ? "confirmed" : "expired", -5_000, i % 2 === 1)
    );
    vi.mocked(listTriageSignals).mockResolvedValue(makeSignalsResp());
    vi.mocked(listAstroDrafts).mockResolvedValue(finishedOnly);
    vi.mocked(clearFinishedAstroDrafts).mockResolvedValue({ ok: true, deleted: 15, remaining: 0 });

    const { unmount } = render(<TriagePage />);
    // 15 条已完结/已过期草案下「草案」角标必须为 0
    await waitFor(() => {
      const draftsOption = screen.getByText("草案").closest(".ant-segmented-item") as HTMLElement;
      expect(draftsOption?.textContent).toContain("0");
    });

    fireEvent.click(screen.getByText("草案"));
    const toggle = await screen.findByTestId("triage-drafts-finished-toggle");
    expect(toggle.textContent).toContain("已完结 / 已过期 · 15 条");
    expect(toggle.getAttribute("aria-expanded")).toBe("false");
    expect(screen.getByText("当前暂无待处理草案")).toBeTruthy();
    expect(screen.queryByText("D0-TEST")).toBeNull();

    // 点击展开：mode=queue 默认素色低调态，expired 以弱化 is-muted 展示
    fireEvent.click(toggle);
    expect(await screen.findByText("D0-TEST")).toBeTruthy();
    expect(document.querySelector(".triage-page.is-stealth")).toBeTruthy();
    const mutedExpired = screen.getAllByText("expired")[0];
    expect(mutedExpired.className).toContain("is-muted");

    // 切换至彩标态：expired 使用灰态 default Tag（非蓝标 ant-tag-blue）
    fireEvent.click(screen.getByTestId("triage-stealth-toggle"));
    expect(document.querySelector(".triage-page.is-stealth")).toBeNull();
    const expiredBadge = screen.getAllByText("expired").find((el) => el.closest(".ant-tag") || el.classList.contains("ant-tag"));
    expect(expiredBadge).toBeTruthy();
    const expiredTag = (expiredBadge?.closest(".ant-tag") ?? expiredBadge) as HTMLElement;
    expect(expiredTag.className).not.toContain("ant-tag-blue");

    vi.mocked(listAstroDrafts).mockResolvedValueOnce([]);
    fireEvent.click(screen.getByTestId("triage-drafts-clear-btn"));
    await waitFor(() => expect(clearFinishedAstroDrafts).toHaveBeenCalledTimes(1));
    await waitFor(() => expect(screen.getByText("暂无近期 Astro 暂停卡草案")).toBeTruthy());
    unmount();

    // 验证活跃待处理草案（pending 未过期 + unknown）置顶并准确计入角标
    vi.mocked(listAstroDrafts).mockResolvedValue([
      mkDraft("act_p", "pending", 120_000, false),
      mkDraft("act_u", "unknown", -5_000, true),
      mkDraft("old_f", "failed", -5_000, true)
    ]);
    render(<TriagePage />);
    await waitFor(() => {
      const draftsOption = screen.getByText("草案").closest(".ant-segmented-item") as HTMLElement;
      expect(draftsOption?.textContent).toContain("2");
    });
    localStorage.removeItem("taoli1:triage-stealth-mode.v1");
  });

  it("polls queue-only mode every 3s even when blurred, pauses when hidden, and renders heartbeat clock (#T018)", async () => {
    vi.useFakeTimers();
    const origHidden = Object.getOwnPropertyDescriptor(document, "visibilityState");
    const origHasFocus = document.hasFocus;
    let visState: DocumentVisibilityState = "visible";
    Object.defineProperty(document, "visibilityState", {
      configurable: true,
      get: () => visState
    });
    document.hasFocus = () => false; // 贴边失焦态

    window.history.replaceState({}, "", "/?page=triage&mode=queue");
    vi.mocked(listTriageSignals).mockClear();
    vi.mocked(listTriageSignals).mockResolvedValue(makeSignalsResp());
    vi.mocked(listAstroDrafts).mockResolvedValue([]);

    try {
      render(<TriagePage />);
      await vi.waitFor(() => {
        expect(listTriageSignals).toHaveBeenCalledTimes(1);
      });
      const heartbeat = await vi.waitFor(() => screen.getByTestId("triage-queue-heartbeat"));
      expect(heartbeat.textContent).toMatch(/^\d{2}:\d{2}:\d{2}$/);
      expect(heartbeat.getAttribute("title")).toContain("3s");

      // 失焦态推进 3s -> 自动触发第 2 次刷新
      await vi.advanceTimersByTimeAsync(3_050);
      await vi.waitFor(() => {
        expect(listTriageSignals).toHaveBeenCalledTimes(2);
      });

      // 模拟最小化 hidden -> 推进 10s 零唤醒
      visState = "hidden";
      document.dispatchEvent(new Event("visibilitychange"));
      await vi.advanceTimersByTimeAsync(10_000);
      expect(listTriageSignals).toHaveBeenCalledTimes(2);

      // 恢复 visible -> 立即补拉并等待第 3 拍成功心跳 flush
      visState = "visible";
      document.dispatchEvent(new Event("visibilitychange"));
      await vi.waitFor(() => {
        expect(listTriageSignals).toHaveBeenCalledTimes(3);
      });
      await vi.advanceTimersByTimeAsync(50);

      // 请求失败时绝不假更新心跳时钟（再推进一个 3s，验证第 4 拍失败后心跳保持第 3 拍值不变）
      const prevHeartbeat = screen.getByTestId("triage-queue-heartbeat").textContent;
      vi.mocked(listTriageSignals).mockRejectedValueOnce(new Error("network boom"));
      await vi.advanceTimersByTimeAsync(3_050);
      await vi.waitFor(() => {
        expect(listTriageSignals).toHaveBeenCalledTimes(4);
      });
      await vi.advanceTimersByTimeAsync(50);
      expect(screen.getByTestId("triage-queue-heartbeat").textContent).toBe(prevHeartbeat);
    } finally {
      document.hasFocus = origHasFocus;
      if (origHidden) {
        Object.defineProperty(document, "visibilityState", origHidden);
      }
      vi.useRealTimers();
    }
  });

  it("renders pareto style companion alt-route button with style tag, open spread and 4h funding (P0-a)", async () => {
    window.history.replaceState({}, "", "/?page=triage");
    const resp = makeSignalsResp();
    resp.actionable[0] = {
      ...resp.actionable[0],
      metrics: {
        ...resp.actionable[0].metrics,
        has_pareto_companion: true,
        pareto_style_tag: "高价差",
        alt_routes: [
          {
            buy_exchange: "gate",
            buy_market_type: "future",
            sell_exchange: "binance",
            sell_market_type: "future",
            executable_open_pct: 1.93,
            net_edge_pct: 1.78,
            expected_4h_net_funding_pct: 0.0,
            score: 58.2,
            pareto_uncertain: true,
            style_tag: "稳健低息",
            cap_summary: "1h±2%/1h±2%"
          }
        ]
      }
    };
    vi.mocked(listTriageSignals).mockResolvedValue(resp);
    vi.mocked(listAstroDrafts).mockResolvedValue([]);

    render(<TriagePage />);
    await waitFor(() => {
      expect(screen.getByText(/稳健低息 · gate→binance · 开\+1\.93% · 4h\+0\.00%/)).toBeTruthy();
    });
  });

  it("renders S/J tier badges, defect chips, and submits APPROVE / REJECT / PREFER / watchlist actions (P0-b)", async () => {
    window.history.replaceState({}, "", "/?page=triage");
    vi.mocked(submitTriageFeedbackLabel).mockResolvedValue({
      ok: true,
      snapshot_id: 101,
      label_id: 201,
      symbol: "SOLUSDT",
      label: "APPROVE",
      reason: ""
    });
    vi.mocked(toggleTriageWatchlist).mockResolvedValue({
      ok: true,
      symbol: "SOLUSDT",
      watched: true,
      watched_symbols: ["SOLUSDT"]
    });
    const resp = makeSignalsResp();
    resp.watched_symbols = [];
    resp.actionable[0] = {
      ...resp.actionable[0],
      queue_tier: "J",
      v_star: 0.72,
      defects: [
        { code: "LOW_VOL", severity: "major", label: "量偏薄" },
        { code: "THIN_BASIS", severity: "minor", label: "基差薄" }
      ],
      metrics: {
        ...resp.actionable[0].metrics,
        queue_tier: "J",
        v_star: 0.72,
        alt_routes: [
          {
            signal_key: "alt-route-key-1",
            buy_exchange: "gate",
            buy_market_type: "future",
            sell_exchange: "bybit",
            sell_market_type: "future",
            executable_open_pct: 1.45,
            net_edge_pct: 1.2,
            expected_4h_net_funding_pct: 0.1,
            pareto_uncertain: true,
            style_tag: "顺息"
          }
        ]
      }
    };
    vi.mocked(listTriageSignals).mockResolvedValue(resp);
    vi.mocked(listAstroDrafts).mockResolvedValue([]);

    render(<TriagePage />);
    expect(await screen.findByTestId("triage-tier-badge-j")).toBeTruthy();
    expect(screen.getByText("量偏薄")).toBeTruthy();
    expect(screen.getByText("基差薄")).toBeTruthy();

    // 1) ✅ 会做
    fireEvent.click(screen.getAllByRole("button", { name: "✅ 会做" })[0]);
    await waitFor(() => {
      expect(submitTriageFeedbackLabel).toHaveBeenCalledWith(
        expect.objectContaining({
          signal_id: resp.actionable[0].signal_id,
          symbol: "SOLUSDT",
          label: "APPROVE"
        })
      );
    });

    // 2) ❌ 不做 + Popover 5 选 1 拒因
    fireEvent.click(screen.getAllByRole("button", { name: "❌ 不做" })[0]);
    fireEvent.click(await screen.findByRole("button", { name: "滑点/深度虚" }));
    await waitFor(() => {
      expect(submitTriageFeedbackLabel).toHaveBeenCalledWith(
        expect.objectContaining({
          symbol: "SOLUSDT",
          label: "REJECT",
          reason: "SLIPPAGE_DEPTH"
        })
      );
    });

    // 3) ⭐ 选这条（备选路线 pairwise PREFER）
    fireEvent.click(screen.getAllByRole("button", { name: "⭐ 选这条" })[0]);
    await waitFor(() => {
      expect(submitTriageFeedbackLabel).toHaveBeenCalledWith(
        expect.objectContaining({
          symbol: "SOLUSDT",
          label: "PREFER",
          preferred_route_key: "alt-route-key-1",
          preferred_over: [resp.actionable[0].signal_key]
        })
      );
    });

    // 4) ⭐ 关注单币切换
    fireEvent.click(screen.getAllByRole("button", { name: "⭐ 关注" })[0]);
    await waitFor(() => {
      expect(toggleTriageWatchlist).toHaveBeenCalledWith("SOLUSDT", true);
    });
  });

  it("#T025: 5 格 KPI 涨跌幅、位置 A 折线图折叠持久化与 1h/4h/24h 本地切片 + 72h 按需拉取", async () => {
    window.localStorage.removeItem("taoli1:triage-price-chart-collapsed.v1");
    const t0 = NOW_MS - 24 * 3_600_000;
    const series24: Array<[number, number, number, number, number]> = Array.from({ length: 25 }, (_, i) => {
      const bp = 100 + i;
      const sp = 101 + i * 1.2;
      return [t0 + i * 3_600_000, ((bp - 100) / 100) * 100, ((sp - 101) / 101) * 100, bp, sp];
    });
    const dossierWithPerf = makeDossier({
      price_performance: {
        status: "ok",
        fetched_at_ms: NOW_MS,
        hours: 24,
        source: "exchange_light_kline",
        error: "",
        buy_exchange: "binance",
        sell_exchange: "bybit",
        changes: {
          buy: { h1: 0.8, h4: 3.3, h24: 24.0 },
          sell: { h1: 0.9, h4: 3.8, h24: 28.5 }
        },
        series: series24,
        amplitude_pct: 28.5,
        diff_pct: 4.5,
        buy_total_pct: 24.0,
        sell_total_pct: 28.5,
        series_span_hours: 24.0,
        is_new_listing: false
      }
    });
    vi.mocked(getTriageDossier).mockResolvedValue(dossierWithPerf);
    vi.mocked(getTriagePricePerformance).mockResolvedValue({
      ...dossierWithPerf.price_performance!,
      hours: 72,
      series: [
        [NOW_MS - 72 * 3_600_000, 0, 0, 80, 81],
        [NOW_MS, 55, 60, 124, 129.6]
      ]
    });

    render(<TriagePage />);
    const kpi5 = await screen.findByTestId("triage-topbar-price-change-kpi");
    expect(kpi5.textContent).toContain("+24.0%");
    expect(kpi5.textContent).toContain("1h");
    expect(kpi5.textContent).toContain("+0.8%");
    expect(kpi5.textContent).toContain("+3.3%");
    expect(kpi5.getAttribute("title")).toContain("+28.5%");

    // 本地切 1h / 4h 不触发 72h 后端接口
    fireEvent.click(screen.getByTestId("triage-price-range-4h"));
    expect(getTriagePricePerformance).not.toHaveBeenCalled();

    // 切 72h 触发一次轻量查询
    fireEvent.click(screen.getByTestId("triage-price-range-72h"));
    await waitFor(() => {
      expect(getTriagePricePerformance).toHaveBeenCalledTimes(1);
    });

    // 折叠态持久化至 localStorage
    const collapseBtn = screen.getByTestId("triage-price-collapse-btn");
    fireEvent.click(collapseBtn);
    expect(window.localStorage.getItem("taoli1:triage-price-chart-collapsed.v1")).toBe("1");
    expect(collapseBtn.getAttribute("aria-expanded")).toBe("false");
    window.localStorage.removeItem("taoli1:triage-price-chart-collapsed.v1");
  });

  it("#T026: 队列小窗图钉按钮仅在 desktop + queueOnly 模式下渲染并响应置顶事件", async () => {
    window.history.pushState({}, "", "/?page=triage&mode=queue");
    const winAny = window as unknown as { __TAOLI1_DESKTOP__?: boolean; __TAOLI1_QUEUE_ON_TOP__?: boolean };
    delete winAny.__TAOLI1_DESKTOP__;
    delete winAny.__TAOLI1_QUEUE_ON_TOP__;

    const { unmount } = render(<TriagePage />);
    await screen.findByTestId("triage-stealth-toggle");
    // 普通浏览器访问 ?page=triage&mode=queue 自动隐藏图钉按钮
    expect(screen.queryByTestId("triage-queue-pin-btn")).toBeNull();
    unmount();

    // 桌面壳层 + 队列小窗模式下显示并响应 Rust 回推的置顶状态事件
    winAny.__TAOLI1_DESKTOP__ = true;
    winAny.__TAOLI1_QUEUE_ON_TOP__ = false;
    render(<TriagePage />);
    const pinBtn = await screen.findByTestId("triage-queue-pin-btn");
    expect(pinBtn.getAttribute("aria-pressed")).toBe("false");

    window.dispatchEvent(new CustomEvent("taoli1:queue-pin-changed", { detail: true }));
    await waitFor(() => {
      expect(screen.getByTestId("triage-queue-pin-btn").getAttribute("aria-pressed")).toBe("true");
    });
    delete winAny.__TAOLI1_DESKTOP__;
    delete winAny.__TAOLI1_QUEUE_ON_TOP__;
    window.history.pushState({}, "", "/");
  });

  it("#T027: 方案 B 四 Tab、卡片右上角一键图钉乐观切换/422 回滚与离队实时盯盘卡纯路由研判", async () => {
    window.history.pushState({}, "", "/?page=triage");
    const baseResp = makeSignalsResp();
    const liveSig = baseResp.actionable[0];
    const offlinePinned = {
      signal_id: "pin:NVDUSDT:binance:future::NVDUSDT->bitget:future::NVDUSDT",
      signal_key: "NVDUSDT:binance:future::NVDUSDT->bitget:future::NVDUSDT",
      route_key: "NVDUSDT:binance:future::NVDUSDT->bitget:future::NVDUSDT",
      strategy_type: "PINNED_OFFLINE",
      tier: "PINNED",
      pinned: true,
      pinned_source: "offline",
      symbol: "NVDUSDT",
      pair_type: "FF",
      route: {
        symbol: "NVDUSDT",
        pair_type: "FF",
        buy_exchange: "binance",
        buy_market_type: "future",
        buy_raw_symbol: "NVDUSDT",
        sell_exchange: "bitget",
        sell_market_type: "future",
        sell_raw_symbol: "NVDUSDT"
      },
      metrics: {
        open_spread_pct: 0.68,
        close_spread_pct: 0.79,
        buy_premium_pct: -0.072,
        sell_premium_pct: 0.0542,
        premium_diff_pct: 0.1262,
        buy_funding_rate_pct: -0.5786,
        sell_funding_rate_pct: 0,
        funding_diff_pct: 0.5786,
        buy_funding_interval_hours: 8,
        sell_funding_interval_hours: 8,
        buy_funding_cap_pct: 2,
        sell_funding_cap_pct: 1,
        volume_24h_usdt: 4_700_000
      },
      red_flags: [],
      score: 0,
      expires_at_ms: 0,
      created_at_ms: NOW_MS
    };
    let livePinned = false;
    vi.mocked(listTriageSignals).mockImplementation(async () => ({
      ...baseResp,
      actionable: baseResp.actionable.map((item, idx) => (idx === 0 ? { ...item, pinned: livePinned } : item)),
      pinned: livePinned
        ? [{ ...liveSig, pinned: true, pinned_source: "actionable" }, offlinePinned]
        : [offlinePinned]
    }));
    vi.mocked(toggleTriagePinnedRoute).mockImplementationOnce(async (_route, pinned) => {
      livePinned = pinned;
      return {
        ok: true,
        route_key: `${liveSig.symbol}:${liveSig.route.buy_exchange}:future::->${liveSig.route.sell_exchange}:future::`,
        pinned,
        changed: true,
        pinned_routes: [],
        count: pinned ? 2 : 1,
        max_count: 50
      };
    });

    render(<TriagePage />);
    // 四 Tab 标签均渲染
    await screen.findByTestId("triage-card-pin-btn").catch(() => null);
    const tabsEl = document.querySelector(".triage-queue-tabs") as HTMLElement;
    expect(within(tabsEl).getByText("待判")).toBeTruthy();
    expect(within(tabsEl).getByText("观察")).toBeTruthy();
    expect(within(tabsEl).getByText("固定")).toBeTruthy();
    expect(within(tabsEl).getByText("草案")).toBeTruthy();

    // 点击待判卡右上角图钉：不误触进 dossier，且乐观更新为已固定
    const dossierCallsBeforePin = vi.mocked(getTriageDossier).mock.calls.length;
    const cardPinBtns = await screen.findAllByTestId("triage-card-pin-btn");
    fireEvent.click(cardPinBtns[0]);
    await waitFor(() => {
      expect(toggleTriagePinnedRoute).toHaveBeenCalledTimes(1);
    });
    expect(vi.mocked(getTriageDossier).mock.calls.length).toBe(dossierCallsBeforePin);
    expect(vi.mocked(toggleTriagePinnedRoute).mock.calls[0][1]).toBe(true);

    // 切到「固定」Tab，验证离队卡显示「暂离队」「实时盯盘」「3s 同步中」无假倒计时
    fireEvent.click(within(tabsEl).getByText("固定"));
    expect(await screen.findByText("暂离队")).toBeTruthy();
    expect(screen.getByText("实时盯盘")).toBeTruthy();
    expect(screen.getByText("3s 同步中")).toBeTruthy();

    // 点击离队卡：以纯路由查询（无 signal_id）加载研判单
    fireEvent.click(screen.getByText("NVD").closest("button")!);
    await waitFor(() => {
      const calls = vi.mocked(getTriageDossier).mock.calls;
      const lastCall = calls[calls.length - 1]?.[0];
      expect(lastCall?.symbol).toBe("NVDUSDT");
      expect(lastCall?.signal_id).toBeNull();
    });

    // 模拟 422 超过上限失败回滚
    vi.mocked(toggleTriagePinnedRoute).mockRejectedValueOnce(new TriageApiError("固定交易对最多 50 条", 422));
    fireEvent.click(within(tabsEl).getByText("待判"));
    const btnInActionable = (await screen.findAllByTestId("triage-card-pin-btn"))[0];
    expect(btnInActionable.getAttribute("aria-pressed")).toBe("true");
    fireEvent.click(btnInActionable);
    await waitFor(() => {
      expect(toggleTriagePinnedRoute).toHaveBeenCalledTimes(2);
    });
    // 回滚后仍保持已固定状态
    await waitFor(() => {
      expect(screen.getAllByTestId("triage-card-pin-btn")[0].getAttribute("aria-pressed")).toBe("true");
    });

    // 搜索框过滤固定 Tab
    fireEvent.click(within(tabsEl).getByText("固定"));
    const searchInput = screen.getByPlaceholderText("搜币种 / 交易所");
    fireEvent.change(searchInput, { target: { value: "NO_SUCH_COIN" } });
    expect(await screen.findByText("暂无固定交易对，可在待判/观察点右上角图钉固定")).toBeTruthy();
  });

  it("#T035 + #T037: 360px 队列直建暂停卡（含离队固定卡、备选路线、素色模式、连点防串卡与行情滞后提示）", async () => {
    localStorage.removeItem("taoli1:triage-stealth-mode.v1");
    window.history.pushState({}, "", "/?page=triage&mode=queue");
    const baseResp = makeSignalsResp();
    const sigA = {
      ...baseResp.actionable[0],
      alt_routes: [
        {
          symbol: baseResp.actionable[0].symbol,
          pair_type: "FF",
          buy_exchange: "okx",
          buy_market_type: "future",
          sell_exchange: "gate",
          sell_market_type: "future",
          open_spread_pct: 1.4,
          score: 0.7,
        },
      ],
    };
    const sigB = baseResp.actionable[1] ?? {
      ...baseResp.actionable[0],
      signal_id: "sig-b-t035",
      symbol: "ETHUSDT",
      route: { ...baseResp.actionable[0].route, symbol: "ETHUSDT" },
    };
    const staleOfflinePinned = {
      signal_id: "pin:RUNEUSDT:binance:spot::->hyperliquid:future::",
      signal_key: "RUNEUSDT:binance:spot::->hyperliquid:future::",
      route_key: "RUNEUSDT:binance:spot::->hyperliquid:future::",
      strategy_type: "PINNED_OFFLINE",
      tier: "PINNED",
      pinned: true,
      pinned_source: "offline",
      symbol: "RUNEUSDT",
      pair_type: "SF",
      route: {
        symbol: "RUNEUSDT",
        pair_type: "SF",
        buy_exchange: "binance",
        buy_market_type: "spot",
        sell_exchange: "hyperliquid",
        sell_market_type: "future",
      },
      metrics: {
        open_spread_pct: 0.55,
        close_spread_pct: 0.12,
        quote_stale: true,
        quote_stale_age_s: 45,
      },
      red_flags: [],
      score: 0,
      expires_at_ms: 0,
      created_at_ms: NOW_MS,
    };
    vi.mocked(listTriageSignals).mockResolvedValue({
      ...baseResp,
      actionable: [sigA, sigB],
      pinned: [staleOfflinePinned],
    });

    let resolveFirst!: (val: TriageDossierResponse) => void;
    const baseDossier = makeDossier();
    vi.mocked(getTriageDossier).mockImplementation((q) => {
      if (q.symbol === sigA.symbol && q.buy_exchange === sigA.route.buy_exchange) {
        return new Promise<TriageDossierResponse>((resolve) => {
          resolveFirst = resolve;
        });
      }
      return Promise.resolve({
        ...baseDossier,
        route: {
          ...baseDossier.route,
          symbol: q.symbol || "ETHUSDT",
          buy_exchange: q.buy_exchange || "okx",
          sell_exchange: q.sell_exchange || "gate",
        },
        astro_context: {
          ...baseDossier.astro_context,
          recommended_params: baseDossier.astro_context.recommended_params
            ? {
                ...baseDossier.astro_context.recommended_params,
                pair_name: q.symbol === "ETHUSDT" ? "ETH-ETH" : "ALT-ALT",
              }
            : null,
        },
      });
    });

    render(<TriagePage />);
    const createBtns = await screen.findAllByTestId("triage-card-create-btn");
    expect(createBtns.length).toBeGreaterThanOrEqual(2);
    expect(createBtns[0].textContent).toContain("建卡");

    // 队列小窗默认素色低调模式：保留极简灰框「建卡」
    expect(createBtns[0].className).toContain("is-stealth");
    expect(createBtns[0].textContent?.trim()).toBe("建卡");
    // 切换至彩标模式再切回素色模式
    fireEvent.click(screen.getByTestId("triage-stealth-toggle"));
    await waitFor(() => {
      const btn = screen.getAllByTestId("triage-card-create-btn")[0];
      expect(btn.className).not.toContain("is-stealth");
      expect(btn.textContent?.trim()).toContain("建卡");
    });
    fireEvent.click(screen.getByTestId("triage-stealth-toggle"));
    await waitFor(() => {
      expect(screen.getAllByTestId("triage-card-create-btn")[0].className).toContain("is-stealth");
    });

    // #T075：连点第 1 颗与第 2 颗不同路线卡片「建卡」：原地直建不弹抽屉、互不阻塞，且双击同路线仅发 1 次请求
    vi.mocked(previewWebAstroDraft).mockImplementation(async (p) => ({
      draft_id: `draft-${p.symbol}`,
      source: "web_session",
      signal_id: p.signal_id ?? null,
      pair_name: p.pair_name,
      pair_type: p.pair_type,
      expected_action: "CREATE_PAUSED",
      expected_card_id: null,
      strategy_intent: p.strategy_intent,
      open_spread_pct: String(p.open_spread_pct),
      close_spread_pct: String(p.close_spread_pct),
      authoritative_pair: {
        name: p.pair_name,
        type: p.pair_type,
        buyEx: p.buy_exchange,
        sellEx: p.sell_exchange,
        status: false,
        disableOpen: true,
        disableClose: Boolean(p.disable_close),
      },
      diff: [],
      warnings: [],
      created_at_ms: Date.now(),
      expires_at_ms: Date.now() + 120_000,
      remaining_sec: 120,
      expired: false,
      status: "pending",
      result_message: "",
      confirmed_at_ms: null,
      in_reload_blackout: false,
      conflict_reason: "无同路线现存卡片，将新建暂停态卡片",
    }));
    vi.mocked(confirmWebAstroDraft).mockImplementation(async (draftId, body) => ({
      ok: true,
      dry_run: false,
      action: "CREATE_PAUSED",
      card_id: draftId === "draft-SOLUSDT" ? "SOL_QC_1" : "ETH_QC_2",
      pair_type: "FR",
      pair_name: body.confirm_pair_name,
      buy_ex: "binance",
      sell_ex: "bybit",
      message: "ok",
      draft: {
        draft_id: draftId,
        source: "web_session",
        pair_name: body.confirm_pair_name,
        pair_type: "FR",
        expected_action: "CREATE_PAUSED",
        expected_card_id: draftId === "draft-SOLUSDT" ? "SOL_QC_1" : "ETH_QC_2",
        open_spread_pct: "1.0",
        close_spread_pct: "0.2",
        authoritative_pair: { status: false, disableOpen: true },
        diff: [],
        warnings: [],
        created_at_ms: Date.now(),
        expires_at_ms: Date.now() + 120_000,
        remaining_sec: 120,
        expired: false,
        status: "confirmed",
        result_message: "ok",
        confirmed_at_ms: Date.now(),
      },
    }));

    const btnA = screen.getAllByTestId("triage-card-create-btn")[0];
    const btnB = screen.getAllByTestId("triage-card-create-btn")[1];
    fireEvent.click(btnA);
    fireEvent.click(btnA); // 双击防重入
    fireEvent.click(btnB); // 不同路线并发不阻塞

    expect((screen.getAllByTestId("triage-card-create-btn")[0] as HTMLButtonElement).disabled).toBe(true);
    expect(await screen.findByText("已建暂停卡 ETH-ETH")).toBeTruthy();

    resolveFirst({
      ...baseDossier,
      route: { ...baseDossier.route, symbol: sigA.symbol },
      astro_context: {
        ...baseDossier.astro_context,
        recommended_params: baseDossier.astro_context.recommended_params
          ? { ...baseDossier.astro_context.recommended_params, pair_name: "SOL-SOL" }
          : null,
      },
    });
    expect(await screen.findByText("已建暂停卡 SOL-SOL")).toBeTruthy();
    expect(screen.queryByLabelText("Astro 卡片名")).toBeNull();
    expect(confirmWebAstroDraft).toHaveBeenCalledTimes(2);
    expect(screen.getAllByRole("button", { name: /去卡片配置改参数/ }).length).toBeGreaterThanOrEqual(2);

    // 切到「固定」Tab 检查 #T037 行情滞后 45s 提示及离队固定卡「建卡」
    const tabsEl = document.querySelector(".triage-queue-tabs") as HTMLElement;
    fireEvent.click(within(tabsEl).getByText("固定"));
    expect(await screen.findByText("行情滞后 45s")).toBeTruthy();
    expect(await screen.findByTestId("triage-card-create-btn")).toBeTruthy();
    window.history.pushState({}, "", "/");
  });

  it("#T041: encloses main feedback row, create button, and alt-route drawer inside .triage-signal-card-wrap", async () => {
    localStorage.setItem("taoli1:triage-stealth-mode.v1", "0");
    window.history.pushState({}, "", "/?page=triage&mode=queue");
    const baseResp = makeSignalsResp();
    const baseSig = baseResp.actionable[0];
    const sigWithAlt = {
      ...baseSig,
      signal_id: "sig-t041",
      symbol: "NVDUSDT",
      metrics: {
        ...baseSig.metrics,
        alt_routes: [
          {
            signal_key: "SPREAD_REVERSION:FF:NVDUSDT:binance:future->bitget:future",
            buy_exchange: "binance",
            buy_market_type: "future",
            sell_exchange: "bitget",
            sell_market_type: "future",
            executable_open_pct: 4.98,
            expected_4h_net_funding_pct: 0.04,
            net_edge_pct: 4.5,
            pareto_uncertain: true,
            style_tag: "顺风吃息",
          },
        ],
      },
    };
    vi.mocked(listTriageSignals).mockResolvedValue({
      ...baseResp,
      actionable: [sigWithAlt],
      watch: [],
      pinned: [],
    });
    render(<TriagePage />);
    const mainBtn = await screen.findByTestId("triage-card-create-btn");
    const wrap = mainBtn.closest(".triage-signal-card-wrap");
    expect(wrap).toBeTruthy();
    expect(wrap!.querySelector(".triage-signal-main-zone")).toBeTruthy();
    expect(wrap!.querySelector(".triage-2a-feedback-row")).toBeTruthy();
    // 备选路线在方案 B 下位于同一个外框容器内且以通栏底仓展示
    const altBtn = wrap!.querySelector('[data-testid="triage-alt-create-btn"]');
    expect(altBtn).toBeTruthy();
    expect(altBtn!.textContent?.trim()).toBe("＋ 建备选卡");
    expect(wrap!.querySelector(".triage-alt-route-prefix")?.textContent).toContain("↳ 备选");
    // 主卡与备选路线之间不得再出现旧版 AntD 虚线按钮嵌套双框
    expect(wrap!.querySelector(".ant-btn-dashed")).toBeNull();
    localStorage.removeItem("taoli1:triage-stealth-mode.v1");
    window.history.pushState({}, "", "/");
  });

  it("#T048 + #T049: supports bidirectional alias_groups search and queue card sub-DEX quick mute", async () => {
    localStorage.setItem("taoli1:triage-stealth-mode.v1", "0");
    window.history.pushState({}, "", "/?page=triage&mode=queue");
    const baseResp = makeSignalsResp();
    const baseSig = baseResp.actionable[0];
    const openaiXyz = {
      ...baseSig,
      signal_id: "sig-openai-xyz",
      symbol: "OPENAIUSDT",
      route: {
        ...baseSig.route,
        symbol: "OPENAIUSDT",
        buy_exchange: "gate",
        sell_exchange: "hyperliquid",
        sell_raw_symbol: "xyz:OPENAI",
        sell_hl_dex: "xyz"
      }
    };
    const otherSig = {
      ...baseSig,
      signal_id: "sig-xau",
      symbol: "XAUUSDT",
      route: {
        ...baseSig.route,
        symbol: "XAUUSDT",
        buy_exchange: "gate",
        sell_exchange: "bybit",
        sell_raw_symbol: "XAUUSDT",
        sell_hl_dex: null
      }
    };
    vi.mocked(listTriageSignals).mockResolvedValue({
      ...baseResp,
      alias_groups: [["OAIUSDT", "OPENAIUSDT"]],
      actionable: [openaiXyz, otherSig],
      watch: [],
      pinned: []
    });
    vi.mocked(muteTriageRoute).mockResolvedValueOnce({
      ok: true,
      symbol: "OPENAIUSDT",
      exchange: null,
      buy_exchange: "hyperliquid:xyz",
      sell_exchange: "*",
      both_directions: true,
      permanent: true,
      scope: "exchange_symbol",
      expires_at: null,
      dismissed_signals: 1,
      items: []
    });
    render(<TriagePage />);
    expect(await screen.findByText("OPENAI")).toBeTruthy();

    // 搜 oai 双向命中 OPENAIUSDT，且不误并 XAUUSDT
    const searchInput = screen.getByPlaceholderText("搜币种 / 交易所");
    fireEvent.change(searchInput, { target: { value: "oai" } });
    await waitFor(() => {
      expect(screen.getByText("OPENAI")).toBeTruthy();
      expect(screen.queryByText("XAU")).toBeNull();
    });

    // 点卡片快速屏蔽 ⊘ → 选「本币屏蔽 hl:xyz」精确传递 hyperliquid:xyz
    fireEvent.click(screen.getByTestId("triage-card-mute-btn"));
    fireEvent.click(await screen.findByText("本币屏蔽 hl:xyz"));
    await waitFor(() => {
      expect(muteTriageRoute).toHaveBeenLastCalledWith(
        expect.objectContaining({
          symbol: "OPENAIUSDT",
          buy_exchange: "hyperliquid:xyz",
          sell_exchange: "*",
          permanent: true
        })
      );
    });
    localStorage.removeItem("taoli1:triage-stealth-mode.v1");
    window.history.pushState({}, "", "/");
  });

  it("supports whole-symbol timed mute (24h/72h/custom 1-8760h) in queue card menu, modal, and mutes drawer (#T050)", async () => {
    // 1) 纯函数严格边界校验
    expect(parseCustomMuteHours("1")).toBe(1);
    expect(parseCustomMuteHours("24")).toBe(24);
    expect(parseCustomMuteHours("36")).toBe(36);
    expect(parseCustomMuteHours("8760")).toBe(8760);
    expect(parseCustomMuteHours("0")).toBeNull();
    expect(parseCustomMuteHours("-5")).toBeNull();
    expect(parseCustomMuteHours("1.5")).toBeNull();
    expect(parseCustomMuteHours("8761")).toBeNull();
    expect(parseCustomMuteHours("1e2")).toBeNull();
    expect(parseCustomMuteHours("")).toBeNull();
    expect(formatMuteRemaining(new Date(Date.now() + 90 * 60_000).toISOString())).toBe("剩 1h 30m");
    expect(formatMuteRemaining(new Date(Date.now() + 27 * 3600_000).toISOString())).toBe("剩 1d 3h");
    expect(formatMuteRemaining(new Date(Date.now() - 10_000).toISOString())).toBe("已到期");

    // 2) 360px 独立小窗 mode=queue：卡片右下角 ⊘ → 整币定时静音... 打开自定义弹窗并拦截非法输入，合法 36h 正常提交 + 挂载持仓坞
    window.history.pushState({}, "", "/?page=triage&mode=queue");
    localStorage.setItem("taoli1:triage-stealth-mode.v1", "0");
    const sigResp: TriageSignalsResponse = {
      generated_at_ms: Date.now(),
      event_intel_health: { configured: true, available: true, stale: false, age_seconds: 1 },
      actionable: [
        {
          signal_id: "sig-koru-1",
          signal_key: "SPREAD_REVERSION:FF:KORUUSDT:gate:future->bybit:future",
          strategy_type: "SPREAD_REVERSION",
          tier: "ACTIONABLE",
          queue_tier: "S",
          symbol: "KORUUSDT",
          pair_type: "FF",
          route: {
            symbol: "KORUUSDT",
            pair_type: "FF",
            buy_exchange: "gate",
            buy_market_type: "future",
            sell_exchange: "bybit",
            sell_market_type: "future"
          },
          metrics: { open_spread_pct: 2.1, close_spread_pct: 2.2 },
          red_flags: [],
          score: 82,
          expires_at_ms: Date.now() + 120_000,
          created_at_ms: Date.now() - 10_000
        }
      ],
      watch: [],
      pinned: []
    };
    vi.mocked(listTriageSignals).mockResolvedValue(sigResp);
    vi.mocked(listTriageMutes).mockResolvedValue({
      items: [
        {
          symbol: "INITUSDT",
          buy_exchange: "*",
          sell_exchange: "*",
          both_directions: true,
          permanent: false,
          scope: "symbol",
          until: new Date(Date.now() + 2 * 3600_000 + 30 * 60_000).toISOString(),
          note: "研判台整币定时静音（2h）",
          created_at: new Date().toISOString()
        }
      ],
      total: 1,
      permanent_count: 0
    });
    vi.mocked(listAstroDrafts).mockResolvedValue([]);
    vi.mocked(muteTriageRoute).mockResolvedValue({
      ok: true,
      symbol: "KORUUSDT",
      buy_exchange: "*",
      sell_exchange: "*",
      both_directions: true,
      permanent: false,
      scope: "symbol",
      expires_at: new Date(Date.now() + 36 * 3600_000).toISOString(),
      dismissed_signals: 1,
      items: []
    });

    const { unmount } = render(<TriagePage />);
    expect(await screen.findByText("KORU")).toBeTruthy();
    expect(await screen.findByTestId("queue-holding-dock")).toBeTruthy();

    fireEvent.click(screen.getByTestId("triage-card-mute-btn"));
    fireEvent.click(await screen.findByText("整币定时静音..."));

    const hoursInput = await screen.findByTestId("custom-mute-hours-input");
    fireEvent.change(hoursInput, { target: { value: "0" } });
    expect(await screen.findByText(/请输入 1–8760 之间的正整数小时/)).toBeTruthy();
    expect(muteTriageRoute).not.toHaveBeenCalled();

    fireEvent.change(hoursInput, { target: { value: "99999" } });
    const confirmBtn = screen.getByRole("button", { name: "确认静音" });
    expect((confirmBtn as HTMLButtonElement).disabled).toBe(true);

    fireEvent.click(screen.getByTestId("custom-mute-preset-72"));
    expect((hoursInput as HTMLInputElement).value).toBe("72");
    fireEvent.change(hoursInput, { target: { value: "36" } });
    fireEvent.click(screen.getByRole("button", { name: "静音整币 36h" }));

    await waitFor(() => {
      expect(muteTriageRoute).toHaveBeenCalledWith(
        expect.objectContaining({
          symbol: "KORUUSDT",
          buy_exchange: "*",
          sell_exchange: "*",
          duration_hours: 36,
          permanent: false,
          both_directions: true
        })
      );
    });
    unmount();

    // 3) 完整页黑名单/屏蔽抽屉：显示剩余时长 + 按标的定时静音快捷卡片
    window.history.pushState({}, "", "/?page=triage");
    vi.mocked(muteTriageRoute).mockClear();
    render(<TriagePage />);
    expect(await screen.findByText("KORU")).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: /黑名单\/屏蔽/ }));
    expect(await screen.findByText("按标的定时静音 / 拉黑（整币全部路线）")).toBeTruthy();
    expect(await screen.findByText(/剩 2h/)).toBeTruthy();

    const symInput = screen.getByLabelText("输入要整币静音或拉黑的标的");
    fireEvent.change(symInput, { target: { value: "KORU" } });
    fireEvent.click(screen.getByRole("button", { name: "自定义" }));
    const drawerHours = screen.getByLabelText("自定义整币静音小时数");
    fireEvent.change(drawerHours, { target: { value: "168" } });
    fireEvent.click(screen.getByRole("button", { name: /\+ 静音整币 168h/ }));

    await waitFor(() => {
      expect(muteTriageRoute).toHaveBeenCalledWith(
        expect.objectContaining({
          symbol: "KORUUSDT",
          buy_exchange: "*",
          sell_exchange: "*",
          duration_hours: 168,
          permanent: false
        })
      );
    });
    localStorage.removeItem("taoli1:triage-stealth-mode.v1");
    window.history.pushState({}, "", "/");
  });

  it("swallows 1st silent queue timeout, alerts with Retry on 2nd consecutive failure, resets on success/Retry, alerts immediately on empty screen, and skips drafts within 30s in queueOnlyMode (#T060)", async () => {
    const baseSignal: TriageSignalItem = {
      signal_id: "sig-t060-1",
      signal_key: "SPREAD_REVERSION:OPENAI:FF:gate:future:hyperliquid:future:io",
      route_key: "OPENAI:FF:gate:future:hyperliquid:future:io",
      strategy_type: "SPREAD_REVERSION",
      symbol: "OPENAIUSDT",
      pair_type: "FF",
      route: {
        symbol: "OPENAIUSDT",
        pair_type: "FF",
        buy_exchange: "gate",
        buy_market_type: "future",
        buy_raw_symbol: "OPENAI_USDT",
        sell_exchange: "hyperliquid",
        sell_market_type: "future",
        sell_raw_symbol: "io:OAI",
        sell_hl_dex: "io"
      },
      metrics: { open_spread_pct: 2.1, close_spread_pct: 2.3 },
      red_flags: [],
      score: 70,
      expires_at_ms: Date.now() + 60_000,
      created_at_ms: Date.now()
    };
    const okResp: TriageSignalsResponse = {
      actionable: [baseSignal],
      watch: [],
      pinned: [],
      event_intel_health: { configured: true, available: true, stale: false, age_seconds: 1 },
      generated_at_ms: Date.now()
    };

    // 1) 首屏空数据超时：立即弹带「重试」按钮的 Alert，点击重试成功即消失
    window.history.replaceState({}, "", "/?page=triage&mode=queue");
    vi.mocked(listTriageSignals)
      .mockReset()
      .mockRejectedValueOnce(new TriageApiError("请求超时（>15s），服务端或网络较慢，请点击重试", 504))
      .mockResolvedValue(okResp);
    vi.mocked(listAstroDrafts).mockReset().mockResolvedValue([]);

    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      const { unmount } = render(<TriagePage />);
      expect(await screen.findByText(/信号队列刷新异常：请求超时（>15s）/)).toBeTruthy();
      const firstRetryBtn = screen.getByRole("button", { name: /重\s*试/ });
      fireEvent.click(firstRetryBtn);
      await waitFor(() => expect(screen.queryByText(/信号队列刷新异常/)).toBeNull());
      expect(await screen.findByText("OPENAI")).toBeTruthy();
      const initialDraftCalls = vi.mocked(listAstroDrafts).mock.calls.length;
      // 首屏非静默失败 + 手动点击「重试」非静默拉取，共调用 2 次
      expect(initialDraftCalls).toBe(2);

      // 2) 已有数据后第 1 次静默轮询超时：静默吞掉不弹 Alert，且 30s 内不重复拉 listAstroDrafts
      vi.mocked(listTriageSignals).mockRejectedValueOnce(
        new TriageApiError("请求超时（>15s），服务端或网络较慢，请点击重试", 504)
      );
      await act(async () => {
        await vi.advanceTimersByTimeAsync(3_100);
      });
      expect(screen.queryByText(/信号队列刷新异常/)).toBeNull();
      expect(vi.mocked(listAstroDrafts).mock.calls.length).toBe(initialDraftCalls);

      // 3) 连续第 2 次静默轮询超时：弹出带「重试」按钮的 Alert
      vi.mocked(listTriageSignals).mockRejectedValueOnce(
        new TriageApiError("请求超时（>15s），服务端或网络较慢，请点击重试", 504)
      );
      await act(async () => {
        await vi.advanceTimersByTimeAsync(3_100);
      });
      expect(screen.getByText(/信号队列刷新异常：请求超时（>15s）/)).toBeTruthy();
      expect(screen.getByRole("button", { name: /重\s*试/ })).toBeTruthy();

      // 4) 后续静默轮询成功：自动清零计数并隐藏 Alert；此后单次超时再次被静默吞掉
      vi.mocked(listTriageSignals).mockResolvedValueOnce(okResp);
      await act(async () => {
        await vi.advanceTimersByTimeAsync(3_100);
      });
      expect(screen.queryByText(/信号队列刷新异常/)).toBeNull();

      vi.mocked(listTriageSignals).mockRejectedValueOnce(
        new TriageApiError("请求超时（>15s），服务端或网络较慢，请点击重试", 504)
      );
      await act(async () => {
        await vi.advanceTimersByTimeAsync(3_100);
      });
      expect(screen.queryByText(/信号队列刷新异常/)).toBeNull();

      // 5) 超过 30s 后再次静默轮询：恢复拉取一次 listAstroDrafts(50)
      vi.mocked(listTriageSignals).mockResolvedValue(okResp);
      await act(async () => {
        await vi.advanceTimersByTimeAsync(21_000);
      });
      expect(vi.mocked(listAstroDrafts).mock.calls.length).toBeGreaterThan(initialDraftCalls);
      unmount();
    } finally {
      vi.useRealTimers();
      window.history.replaceState({}, "", "/");
    }
  });

  it("#T074: blocks drifted quick-create routes, normalizes HL dex null/main, and clears stale ambush presetOverride", async () => {
    window.history.replaceState({}, "", "/?page=triage");
    const baseResp = makeSignalsResp();
    const superSig: TriageSignalItem = {
      ...baseResp.actionable[0],
      signal_id: "32d5581df94f41eb",
      symbol: "SUPERUSDT",
      pair_type: "FF",
      strategy_type: "SPREAD_REVERSION",
      route: {
        ...baseResp.actionable[0].route,
        symbol: "SUPERUSDT",
        pair_type: "FF",
        buy_exchange: "hyperliquid",
        buy_market_type: "future",
        buy_raw_symbol: "SUPER",
        buy_hl_dex: null,
        sell_exchange: "bybit",
        sell_market_type: "future",
        sell_raw_symbol: "SUPERUSDT",
        sell_hl_dex: null
      },
      metrics: {
        ...baseResp.actionable[0].metrics,
        queue_tier: "J",
        trigger_mode: "SPREAD_PULSE"
      }
    };
    vi.mocked(listTriageSignals).mockResolvedValue({
      ...baseResp,
      actionable: [superSig],
      watch: [],
      pinned: []
    });
    const baseDossier = makeDossier();
    const makeSuperDossier = (buyEx: string, buyDex: string | null, pairName = "SUPER-SUPER"): TriageDossierResponse => ({
      ...baseDossier,
      route: {
        ...baseDossier.route,
        symbol: "SUPERUSDT",
        pair_type: "FF",
        buy_exchange: buyEx,
        buy_market_type: "future",
        buy_raw_symbol: buyEx === "hyperliquid" ? (buyDex === "xyz" ? "xyz:SUPER" : "SUPER") : "SUPERUSDT",
        buy_hl_dex: buyDex,
        sell_exchange: "bybit",
        sell_market_type: "future",
        sell_raw_symbol: "SUPERUSDT",
        sell_hl_dex: null
      },
      astro_context: {
        ...baseDossier.astro_context,
        recommended_params: baseDossier.astro_context.recommended_params
          ? {
              ...baseDossier.astro_context.recommended_params,
              pair_name: pairName
            }
          : null
      }
    });
    vi.mocked(getTriageAmbush).mockResolvedValue({
      items: [
        {
          pair_key: "SUPERUSDT:hyperliquid:bybit",
          symbol: "SUPERUSDT",
          legs: {
            x: { exchange: "hyperliquid", hl_dex: "main", raw_symbol: "SUPER", cap_source: "AUTHORITATIVE", phase: "flat" },
            y: { exchange: "bybit", hl_dex: null, raw_symbol: "SUPERUSDT", cap_source: "AUTHORITATIVE", phase: "flat" }
          },
          cracks: [],
          volcano: { peak72_pct: 3.2, waves_72h: 2, rev_ratio: 0.7, alpha: 0.8, sparkline_96: [0.1, 0.2] },
          index: { split_pct: 0.05, prem_source: "native" },
          plan_a: {
            route_key: "SUPERUSDT:hyperliquid:future:main:SUPER->bybit:future::SUPERUSDT",
            buy_token: "hl:",
            sell_token: "bybit",
            status: "READY",
            executable: true,
            score_prem: 0.6,
            tiers: [{ label: "A", open_pct: 1.0, close_pct: 0.1, close_basis: "live" }],
            toxic: { flag: false, n: 0, prefill_blocked: false },
            invalidation: { state: "valid", reasons: [] },
            draft_prefill: {
              symbol: "SUPERUSDT",
              pair_type: "FF",
              pair_name: "SUPER-AMBUSH",
              buy_exchange: "hyperliquid",
              sell_exchange: "bybit",
              card_variant: "non_gc",
              open_spread_pct: 1.0,
              close_spread_pct: 0.1,
              max_trade_usdt: 500,
              min_notional: 50,
              max_notional: 1000,
              leverage: 3,
              disable_close: false,
              strategy_intent: "SPREAD_REVERSION",
              buy_raw_symbol: "SUPER",
              sell_raw_symbol: "SUPERUSDT",
              buy_market_type: "future",
              sell_market_type: "future",
              buy_hl_dex: "main",
              sell_hl_dex: null
            }
          },
          plan_b: {
            route_key: "SUPERUSDT:bybit:future::SUPERUSDT->hyperliquid:future:main:SUPER",
            buy_token: "bybit",
            sell_token: "hl:",
            status: "WAIT_FLAT",
            executable: false,
            score_prem: 0.1,
            tiers: [],
            toxic: { flag: false, n: 0, prefill_blocked: false },
            invalidation: { state: "valid", reasons: [] }
          },
          score: 80,
          stage: "flat",
          data_degraded: false,
          degraded_reasons: [],
          updated_at_ms: Date.now()
        }
      ],
      summary: { count: 1, a_ready: 1, b_ready: 0, muted_hidden: 0 },
      warming_up: false,
      generated_at_ms: Date.now(),
      schema_version: 1
    });

    try {
      vi.mocked(getTriageDossier).mockResolvedValue(makeSuperDossier("hyperliquid", "main", "SUPER-INIT"));
      const { unmount } = render(<TriagePage />);
      const createBtn = await screen.findByTestId("triage-card-create-btn");
      await waitFor(() => expect(vi.mocked(getTriageDossier).mock.calls.length).toBeGreaterThanOrEqual(1));

      // 1) 1:1 复现 SUPER 事故：点击 hyperliquid→bybit，返回 bitget→bybit -> 报错拦截且不弹抽屉
      vi.mocked(getTriageDossier).mockResolvedValueOnce(makeSuperDossier("bitget", null, "HIJACK-PAIR"));
      fireEvent.click(createBtn);
      expect(await screen.findByText(/建卡路线校验失败.*hyperliquid\(main\)→bybit.*bitget→bybit/)).toBeTruthy();
      expect(screen.queryByDisplayValue("HIJACK-PAIR")).toBeNull();

      // 2) HL dex 漂移：点击 hyperliquid(null→main)，返回 hyperliquid(xyz) -> 同样拦截
      vi.mocked(getTriageDossier).mockResolvedValueOnce(makeSuperDossier("hyperliquid", "xyz", "XYZ-DRIFT"));
      fireEvent.click(createBtn);
      expect(await screen.findByText(/建卡路线校验失败.*hyperliquid\(main\)→bybit.*hyperliquid\(xyz\)→bybit/)).toBeTruthy();
      expect(screen.queryByDisplayValue("XYZ-DRIFT")).toBeNull();

      // 3) #T075：埋伏池命中 UPDATE_PAUSED_EMPTY 不自动覆盖 -> 弹出双按钮通知 -> 展开抽屉核对预设 -> 再点队列普通卡直建不携带旧预设
      vi.mocked(getTriageDossier).mockResolvedValue(makeSuperDossier("hyperliquid", "main", "SUPER-OK"));
      vi.mocked(previewWebAstroDraft).mockResolvedValueOnce({
        draft_id: "draft-ambush-upd",
        source: "web_session",
        pair_name: "SUPER-OK",
        pair_type: "FR",
        expected_action: "UPDATE_PAUSED_EMPTY",
        expected_card_id: "SUPER_OLD_1",
        open_spread_pct: "1.2",
        close_spread_pct: "0.2",
        authoritative_pair: { name: "SUPER-OK", type: "FR", status: false, disableOpen: true },
        diff: [{ field: "openPosition", label: "开仓阈值", old: "0.99", new: "0.988" }],
        warnings: [],
        created_at_ms: Date.now(),
        expires_at_ms: Date.now() + 120_000,
        remaining_sec: 120,
        expired: false,
        status: "pending",
        result_message: "",
        confirmed_at_ms: null,
        conflict_reason: "命中同路线空仓暂停卡"
      });
      fireEvent.click(await screen.findByTestId("topbar-ambush-btn"));
      fireEvent.click(await screen.findByTestId("ambush-create-a-SUPERUSDT"));
      expect(await screen.findByText(/已有同路线空仓暂停卡.*SUPER_OLD_1/)).toBeTruthy();
      expect(confirmWebAstroDraft).not.toHaveBeenCalled();
      fireEvent.click(await screen.findByRole("button", { name: /展开抽屉覆盖更新/ }));
      expect(await screen.findByDisplayValue("SUPER-OK")).toBeTruthy();
      expect(await screen.findByText(/已套用预设「结构埋伏 · 剧本A」/)).toBeTruthy();

      // 再直接点普通队列卡片：一键直建干净 CREATE_PAUSED 且未沿用埋伏 preset
      vi.mocked(previewWebAstroDraft).mockResolvedValueOnce({
        draft_id: "draft-super-clean",
        source: "web_session",
        pair_name: "SUPER-OK",
        pair_type: "FR",
        expected_action: "CREATE_PAUSED",
        expected_card_id: null,
        open_spread_pct: "1.1",
        close_spread_pct: "0.2",
        authoritative_pair: { name: "SUPER-OK", type: "FR", status: false, disableOpen: true },
        diff: [],
        warnings: [],
        created_at_ms: Date.now(),
        expires_at_ms: Date.now() + 120_000,
        remaining_sec: 120,
        expired: false,
        status: "pending",
        result_message: "",
        confirmed_at_ms: null,
        conflict_reason: "无同路线现存卡片，将新建暂停态卡片"
      });
      vi.mocked(confirmWebAstroDraft).mockResolvedValueOnce({
        ok: true,
        dry_run: false,
        action: "CREATE_PAUSED",
        card_id: "SUPER_NEW_2",
        pair_type: "FR",
        pair_name: "SUPER-OK",
        buy_ex: "hyperliquid",
        sell_ex: "bybit",
        message: "ok",
        draft: {
          draft_id: "draft-super-clean",
          source: "web_session",
          pair_name: "SUPER-OK",
          pair_type: "FR",
          expected_action: "CREATE_PAUSED",
          expected_card_id: "SUPER_NEW_2",
          open_spread_pct: "1.1",
          close_spread_pct: "0.2",
          authoritative_pair: { name: "SUPER-OK", type: "FR", status: false, disableOpen: true },
          diff: [],
          warnings: [],
          created_at_ms: Date.now(),
          expires_at_ms: Date.now() + 120_000,
          remaining_sec: 120,
          expired: false,
          status: "confirmed",
          result_message: "ok",
          confirmed_at_ms: Date.now()
        }
      });
      fireEvent.click(createBtn);
      expect(await screen.findByText(/SUPER_NEW_2/)).toBeTruthy();
      expect(confirmWebAstroDraft).toHaveBeenCalledTimes(1);
      unmount();
    } finally {
      window.history.replaceState({}, "", "/");
    }
  });
});
