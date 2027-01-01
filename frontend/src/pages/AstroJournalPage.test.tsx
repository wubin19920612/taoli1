import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";

import {
  backfillWebAstroTradeJournalCrossEx,
  fetchWebAstroTradeJournal,
  fetchWebAstroTradeJournalAnalytics,
  reconcileWebAstroTradeJournal,
  type AstroTradeJournalAnalyticsResponse,
  type AstroTradeJournalResponse,
  type AstroTradeRoundItem,
} from "../api/astroCards";
import { AstroJournalPage } from "./AstroJournalPage";

vi.mock("../api/astroCards", async () => {
  const actual = await vi.importActual<typeof import("../api/astroCards")>("../api/astroCards");
  return {
    ...actual,
    fetchWebAstroTradeJournal: vi.fn(),
    fetchWebAstroTradeJournalAnalytics: vi.fn(),
    reconcileWebAstroTradeJournal: vi.fn(),
    backfillWebAstroTradeJournalCrossEx: vi.fn(),
  };
});

function makeAnalytics(overrides?: Partial<AstroTradeJournalAnalyticsResponse>): AstroTradeJournalAnalyticsResponse {
  return {
    timezone: "Asia/Shanghai",
    filters: { days: 30, source: "ALL", symbol: null, strategy: null },
    counts: {
      total: 4,
      closed_verified_count: 1,
      closed_shared_count: 1,
      closed_clean_count: 2,
      open_count: 1,
      partial_count: 1,
      estimated_closed_count: 0,
      backfill_count: 1,
      live_count: 3,
    },
    kpi: {
      net_pnl_usdt: 170.31,
      trade_pnl_usdt: 177.67,
      funding_usdt: 12.71,
      fee_usdt: 20.07,
      open_settled_net_pnl_usdt: 45.0,
      open_funding_usdt: 50.0,
      open_fee_usdt: 5.0,
      partial_net_pnl_usdt: -21.41,
      estimated_pnl_usdt: 0.0,
      win_count: 2,
      loss_count: 0,
      flat_count: 0,
      win_rate_pct: 100.0,
      profit_factor: null,
      profit_factor_infinite: true,
      avg_win_usdt: 85.155,
      avg_loss_usdt: null,
      best_trade: { round_id: "bf_anth_1", card_name: "ANTHROPIC", net_pnl_usdt: 108.45 },
      worst_trade: { round_id: "acf3b84d", card_name: "OPENAI-OAI", net_pnl_usdt: 61.86 },
      avg_roi_pct: 0.95,
      fee_drag_pct: 10.54,
      fee_bps_on_notional: 5.4,
      median_duration_h: 17.5,
      net_pnl_per_hour_usdt: 4.86,
      avg_single_leg_notional_usdt: 9225.0,
      net_yield_bps_per_leg_notional: 92.3,
      avg_spread_capture_pct: 1.06,
      max_drawdown_usdt: 0.0,
    },
    daily_series: [
      {
        day: "2026-12-25",
        label: "12-25",
        count: 1,
        trade_pnl_usdt: 109.65,
        funding_usdt: 12.4,
        fee_usdt: 13.6,
        net_pnl_usdt: 108.45,
        cumulative_net_pnl_usdt: 108.45,
      },
      {
        day: "2027-01-01",
        label: "01-01",
        count: 1,
        trade_pnl_usdt: 68.02,
        funding_usdt: 0.31,
        fee_usdt: 6.47,
        net_pnl_usdt: 61.86,
        cumulative_net_pnl_usdt: 170.31,
      },
    ],
    breakdowns: {
      by_strategy: [
        { key: "CROSSEX_BACKFILL", label: "CrossEx 回溯", count: 1, win_count: 1, win_rate_pct: 100, net_pnl_usdt: 108.45, trade_pnl_usdt: 109.65, funding_usdt: 12.4, fee_usdt: 13.6, avg_duration_h: 11.2 },
        { key: "MANUAL", label: "手工单", count: 1, win_count: 1, win_rate_pct: 100, net_pnl_usdt: 61.86, trade_pnl_usdt: 68.02, funding_usdt: 0.31, fee_usdt: 6.47, avg_duration_h: 23.8 },
      ],
      by_route: [
        { key: "gc-binance -> gc-gate", label: "binance -> gate", count: 1, win_count: 1, win_rate_pct: 100, net_pnl_usdt: 108.45, trade_pnl_usdt: 109.65, funding_usdt: 12.4, fee_usdt: 13.6, avg_duration_h: 11.2 },
      ],
      by_symbol: [
        { key: "ANTHROPIC", label: "ANTHROPIC", count: 1, win_count: 1, win_rate_pct: 100, net_pnl_usdt: 108.45, trade_pnl_usdt: 109.65, funding_usdt: 12.4, fee_usdt: 13.6, avg_duration_h: 11.2 },
      ],
      by_duration: [
        { key: "d3_6_24h", label: "6 ~ 24 小时 (隔夜)", count: 2, win_count: 2, win_rate_pct: 100, net_pnl_usdt: 170.31, trade_pnl_usdt: 177.67, funding_usdt: 12.71, fee_usdt: 20.07, avg_duration_h: 17.5 },
      ],
    },
    diagnostics: [
      { key: "duration_efficiency", tone: "success", title: "最优持仓区间：6 ~ 24 小时 (隔夜)", body: "该区间表现稳健。" },
      { key: "fee_drag", tone: "success", title: "手续费摩擦可控（占正向毛利 10.5%）", body: "摩擦成本较低。" },
      { key: "ledger_quality", tone: "info", title: "账本口径隔离保护", body: "已自动隔离 1 轮半真账与 1 轮在途仓。" },
    ],
    ...overrides,
  };
}

function makeRound(overrides?: Partial<AstroTradeRoundItem>): AstroTradeRoundItem {
  return {
    round_id: "acf3b84d",
    card_id: "card-55860",
    card_name: "OPENAI-OAI",
    pair_type: "FR",
    buy_ex: "gc-binance",
    sell_ex: "gc-hl",
    symbol_a: "OPENAIUSDT",
    symbol_b: "io:OAI",
    status: "CLOSED",
    open_source: "LIVE_OPEN",
    opened_at_ms: 1_767_160_800_000,
    closed_at_ms: 1_767_246_480_000,
    close_reason: "FLAT",
    duration_s: 85_680,
    fill_count: 22,
    add_count: 8,
    reduce_count: 12,
    open_signal_id: null,
    open_snapshot_id: 55860,
    open_signal_strategy: null,
    open_signal_trigger_mode: null,
    open_avg_a: 1402.69,
    open_avg_b: 1503.58,
    peak_notional_usdt: 19898.7,
    last_qty_a: 0,
    last_qty_b: 0,
    last_avg_open_a: 1402.69,
    last_avg_open_b: 1503.58,
    last_notional_usdt: 0,
    last_unrealized_usdt: null,
    max_unrealized_usdt: null,
    min_unrealized_usdt: null,
    open_spread_pct: 7.29,
    close_spread_pct: 6.45,
    close_realized_profit: null,
    est_pnl_usdt: 61.0,
    est_spread_capture_pct: 0.84,
    reconcile_status: "SHARED_LEG",
    reconciled_at_ms: 1_767_250_000_000,
    reconcile_error: null,
    actual_open_avg_a: 1402.69,
    actual_open_avg_b: 1503.58,
    actual_close_avg_a: 1385.88,
    actual_close_avg_b: 1475.3,
    actual_open_spread_pct: 7.29,
    actual_close_spread_pct: 6.45,
    actual_spread_capture_pct: 0.84,
    actual_trade_pnl_usdt: 68.02,
    actual_funding_usdt: 0.31,
    actual_fee_usdt: 6.47,
    actual_net_pnl_usdt: 61.86,
    actual_trade_count: 22,
    actual_funding_count: 2,
    reconcile_meta: {
      shared_legs: ["B"],
      shared_leg_peers: [{ round_id: "4edd7039", card_name: "OPENAI-OLD", leg: "B", share_pct: 40 }],
      leg_breakdown: {
        A: {
          exchange: "gc-binance",
          symbol: "OPENAIUSDT",
          position_side: "LONG",
          verified: true,
          open_avg: 1402.69,
          close_avg: 1385.88,
          open_qty: 7.09,
          close_qty: 7.09,
          trade_pnl: -119.16,
          funding: 0.0,
          fee: 3.2,
          net_pnl: -122.36,
        },
        B: {
          exchange: "gc-hl",
          symbol: "io:OAI",
          position_side: "SHORT",
          verified: true,
          open_avg: 1503.58,
          close_avg: 1475.3,
          open_qty: 6.62,
          close_qty: 6.62,
          trade_pnl: 187.18,
          funding: 0.31,
          fee: 3.27,
          net_pnl: 184.22,
        },
      },
    },
    open_snapshot: {},
    close_snapshot: null,
    updated_at_ms: 1_767_246_480_000,
    events: [],
    ...overrides,
  };
}

function makeJournal(items: AstroTradeRoundItem[]): AstroTradeJournalResponse {
  return {
    total: items.length,
    open_count: items.filter((i) => i.status === "OPEN").length,
    closed_count: items.filter((i) => i.status === "CLOSED").length,
    disappeared_count: 0,
    summary: {
      key_configured: true,
      verified_count: 1,
      shared_count: 1,
      partial_count: 0,
      estimated_count: 0,
      backfill_count: 1,
      verified_net_pnl_usdt: 170.31,
      verified_trade_pnl_usdt: 177.67,
      verified_funding_usdt: 12.71,
      verified_fee_usdt: 20.07,
      open_settled_net_pnl_usdt: 45.0,
      total_est_pnl_usdt: 0,
      combined_pnl_usdt: 170.31,
      last_reconciled_at_ms: 1_767_250_000_000,
    },
    items,
  };
}

describe("AstroJournalPage", () => {
  const liveItem = makeRound();
  const backfillItem = makeRound({
    round_id: "bf_anth_1",
    card_id: "crossex_bf:binance:gate:ANTHROPIC",
    card_name: "ANTHROPIC",
    pair_type: "FF",
    buy_ex: "gc-binance",
    sell_ex: "gc-gate",
    close_reason: "CROSSEX_BACKFILL",
    fill_count: 0,
    add_count: 0,
    reduce_count: 0,
    open_snapshot_id: null,
    reconcile_status: "VERIFIED",
    actual_trade_pnl_usdt: 109.65,
    actual_funding_usdt: 12.4,
    actual_fee_usdt: -0.3,
    actual_net_pnl_usdt: 122.35,
    reconcile_meta: {
      source: "CROSSEX_BACKFILL",
      open_diff_s: 0.4,
      close_diff_s: 1.1,
    },
  });

  beforeEach(() => {
    vi.clearAllMocks();
    vi.mocked(fetchWebAstroTradeJournalAnalytics).mockResolvedValue(makeAnalytics());
    vi.mocked(fetchWebAstroTradeJournal).mockImplementation(async (params) => {
      if (params?.include_events && params.round_id === "acf3b84d") {
        return makeJournal([
          makeRound({
            events: [
              {
                event_id: "ev-1",
                round_id: "acf3b84d",
                card_id: "card-55860",
                event_type: "OPEN",
                observed_at_ms: 1_767_160_805_000,
                qty_a_before: 0,
                qty_b_before: 0,
                qty_a_after: 7.09,
                qty_b_after: 6.62,
                delta_a: 7.09,
                delta_b: 6.62,
                avg_open_a: 1402.69,
                avg_open_b: 1503.58,
                notional_after: 19898.7,
                unrealized_usdt: 10.0,
                open_spread_pct: 7.29,
                close_spread_pct: 6.9,
                leg_imbalance: false,
                card_state: "running",
                snapshot: {},
              },
            ],
          }),
        ]);
      }
      return makeJournal([liveItem, backfillItem]);
    });
    vi.mocked(backfillWebAstroTradeJournalCrossEx).mockResolvedValue({
      ok: true,
      key_configured: true,
      account_label: "GC只读",
      status: "ok",
      message: "回溯完成（近 90 天）：扫描 18 条仓位，配对 2 轮（新增 1 / 已存在 1）",
      effective_days: 90,
      scanned_count: 18,
      excluded_live_overlap_count: 4,
      matched_pairs_count: 2,
      inserted_count: 1,
      already_existed_count: 1,
      unmatched_count: 2,
    });
    vi.mocked(reconcileWebAstroTradeJournal).mockResolvedValue({
      ok: true,
      key_configured: true,
      account_label: "GC只读",
      status: "ok",
      message: "核对完成：真账 1 / 共享分摊 1",
      checked_count: 2,
      verified_count: 1,
      shared_count: 1,
      partial_count: 0,
      estimated_count: 0,
      failed_count: 0,
      updated_round_ids: ["acf3b84d"],
      errors: [],
    });
  });

  it("渲染 4 张 KPI、SVG 走势图、4 维归因与 3 条诊断卡，并正确展示全胜 ∞ 与每万U净收益", async () => {
    render(<AstroJournalPage />);

    expect(await screen.findByText("+170.31 U")).toBeTruthy();
    expect(screen.getByText("100.0%")).toBeTruthy();
    expect(screen.getByText("∞")).toBeTruthy();
    expect(screen.getByText("+4.86 U/h")).toBeTruthy();
    expect(screen.getByText("+92.3 bps")).toBeTruthy();
    expect(screen.getByRole("img", { name: "收益走势与每日三元拆解图" })).toBeTruthy();
    expect(screen.getByText("最优持仓区间：6 ~ 24 小时 (隔夜)")).toBeTruthy();

    // 切换归因维度到「按通道」与图表模式到「每日三元拆解」
    fireEvent.click(screen.getByText("按通道"));
    expect(await screen.findByText("binance -> gate")).toBeTruthy();
    fireEvent.click(screen.getByText("每日三元拆解"));
    expect(screen.getByRole("img", { name: "收益走势与每日三元拆解图" })).toBeTruthy();
  });

  it("点击实盘行展开多绿/空红双腿复盘卡并按需加载成交时间轴；点击回溯行优雅降级且隐藏空时间轴与重算按钮", async () => {
    render(<AstroJournalPage />);
    const table = await screen.findByRole("table");
    const liveRow = within(table).getByText("OPENAI-OAI").closest("tr")!;
    fireEvent.click(liveRow);

    expect(await screen.findByText("双腿成交均价与盈亏瀑布")).toBeTruthy();
    expect(screen.getByText("A 腿 · 多 BN")).toBeTruthy();
    expect(screen.getByText("B 腿 · 空 HL")).toBeTruthy();
    expect(screen.getByText("价差 -119.16 U")).toBeTruthy();
    expect(screen.getByText("价差 +187.18 U")).toBeTruthy();
    await waitFor(() => {
      expect(fetchWebAstroTradeJournal).toHaveBeenCalledWith(
        expect.objectContaining({ round_id: "acf3b84d", include_events: true })
      );
    });
    expect(await screen.findByText("成交时间轴（fill_events）")).toBeTruthy();
    expect(screen.getByRole("button", { name: /重算此轮/ })).toBeTruthy();

    // 点击历史回溯行（无 leg_breakdown 字段时优雅降级，且不渲染空时间轴与重算按钮）
    const bfRow = within(table).getByText("ANTHROPIC").closest("tr")!;
    fireEvent.click(bfRow);
    expect(await screen.findByText(/来源：Gate CrossEx 90 天历史仓位只读回溯/)).toBeTruthy();
    expect(screen.queryByText("成交时间轴（fill_events）")).toBeNull();
    expect(screen.queryByRole("button", { name: /重算此轮/ })).toBeNull();
    // Maker 返佣 -0.30 显示为正号 +0.30 U
    expect(screen.getByText("手续费 +0.30 U")).toBeTruthy();
  });

  it("点击「回溯 CrossEx 历史」触发 POST 并自动切到 90 天视图展示透明审计反馈", async () => {
    render(<AstroJournalPage />);
    await screen.findByText("+170.31 U");

    fireEvent.click(screen.getByRole("button", { name: /回溯 CrossEx 历史/ }));
    await waitFor(() => {
      expect(backfillWebAstroTradeJournalCrossEx).toHaveBeenCalledWith({ days: 90 });
    });
    expect(await screen.findByText(/回溯完成（近 90 天）/)).toBeTruthy();
    await waitFor(() => {
      expect(fetchWebAstroTradeJournalAnalytics).toHaveBeenCalledWith(
        expect.objectContaining({ days: 90 })
      );
    });
  });
});
