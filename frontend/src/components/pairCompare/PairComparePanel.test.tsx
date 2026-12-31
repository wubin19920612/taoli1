import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { getAstroStatus } from "../../api/client";
import { fetchWebAstroCards } from "../../api/astroCards";
import {
  listPairSpreadCompareGroups,
  queryPairSpread,
  upsertPairSpreadCompareGroup,
} from "../../api/client";
import {
  confirmWebAstroDraft,
  getTriageDossier,
  previewWebAstroDraft,
} from "../../api/triage";
import { resetQuickCreateLocksForTest } from "../triage/quickCreatePausedCard";
import type { PairSpreadQueryResult } from "../../api/types";
import { PairComparePanel } from "./PairComparePanel";
import { buildCompareItemId } from "./math";
import { COMPARE_COLORS, type CompareItem } from "./types";

vi.mock("../../api/client", async () => {
  const actual = await vi.importActual<typeof import("../../api/client")>("../../api/client");
  return {
    ...actual,
    queryPairSpread: vi.fn(),
    listPairSpreadCompareGroups: vi.fn(),
    upsertPairSpreadCompareGroup: vi.fn(),
    deletePairSpreadCompareGroup: vi.fn(),
    getAstroStatus: vi.fn(),
  };
});

vi.mock("../../api/triage", async () => {
  const actual = await vi.importActual<typeof import("../../api/triage")>("../../api/triage");
  return {
    ...actual,
    getTriageDossier: vi.fn(),
    previewWebAstroDraft: vi.fn(),
    confirmWebAstroDraft: vi.fn(),
  };
});

vi.mock("../../api/astroCards", async () => {
  const actual = await vi.importActual<typeof import("../../api/astroCards")>("../../api/astroCards");
  return {
    ...actual,
    fetchWebAstroCards: vi.fn(),
  };
});

function makePairResult(symbol: string, ex1: string, ex2: string, spreads: number[]): PairSpreadQueryResult {
  const baseMs = Date.parse("2026-12-29T00:00:00Z");
  return {
    leg1: { exchange: ex1, symbol, market_type: "future" },
    leg2: { exchange: ex2, symbol, market_type: "future" },
    hours: 24,
    interval_minutes: 60,
    interval_seconds: 3600,
    leg2_multiplier: 1,
    observed_at: "2026-12-29T04:00:00Z",
    point_count: spreads.length,
    first_seen_at: new Date(baseMs).toISOString(),
    last_seen_at: new Date(baseMs + Math.max(0, spreads.length - 1) * 3600_000).toISOString(),
    funding_history: [],
    spread_abs: { min: 0, max: 0, mean: 0, current: 0 },
    spread_pct: { min: 0, max: 0, mean: 0, current: 0 },
    current: {
      observed_at: "2026-12-29T04:00:00Z",
      leg1: {
        exchange: ex1,
        symbol,
        market_type: "future",
        raw_symbol: symbol,
        price_multiplier: 1,
        price: 100,
        price_field: "mid_price",
        funding_rate_pct: 0.01,
        funding_interval_hours: 8,
        timestamp: "2026-12-29T04:00:00Z",
      },
      leg2: {
        exchange: ex2,
        symbol,
        market_type: "future",
        raw_symbol: symbol,
        price_multiplier: 1,
        price: 102,
        price_field: "mid_price",
        funding_rate_pct: 0.03,
        funding_interval_hours: 8,
        timestamp: "2026-12-29T04:00:00Z",
      },
      spread_abs: 2,
      spread_pct: spreads[spreads.length - 1],
    } as PairSpreadQueryResult["current"],
    points: spreads.map((s, idx) => ({
      bucket_at: new Date(baseMs + idx * 3600_000).toISOString(),
      leg1_close: 100,
      leg2_close: 100 + s,
      spread_abs: s,
      spread_pct: s,
    })),
    warnings: [],
  };
}

function twoItems(): CompareItem[] {
  const l1 = { exchange: "gate", symbol: "OPENAIUSDT", market_type: "future" as const };
  const l2 = { exchange: "bybit", symbol: "OPENAIUSDT", market_type: "future" as const };
  const l3 = { exchange: "binance", symbol: "OPENAIUSDT", market_type: "future" as const };
  return [
    { id: buildCompareItemId(l1, l2, 1), leg1: l1, leg2: l2, leg2_multiplier: 1, reversed: false, visible: true, color: COMPARE_COLORS[0] },
    { id: buildCompareItemId(l3, l2, 1), leg1: l3, leg2: l2, leg2_multiplier: 1, reversed: false, visible: true, color: COMPARE_COLORS[1] },
  ];
}

describe("PairComparePanel (#T067)", () => {
  beforeEach(() => {
    resetQuickCreateLocksForTest();
    vi.clearAllMocks();
    vi.mocked(getAstroStatus).mockResolvedValue({ enabled: true, dry_run_only: false } as never);
    vi.mocked(listPairSpreadCompareGroups).mockResolvedValue([]);
    vi.mocked(upsertPairSpreadCompareGroup).mockImplementation(async (g) => g);
    vi.mocked(fetchWebAstroCards).mockResolvedValue({
      cards: [],
      total_count: 0,
      filtered_count: 0,
      fetched_at_ms: Date.now(),
      cache_age_ms: 0,
      unknown_card_ids: [],
      switch: {} as never,
    });
  });

  it("queries with slim flags, renders overlay/grid/diff A-B, and switches to 90d (4h interval)", async () => {
    vi.mocked(queryPairSpread).mockImplementation(async (q) => {
      if (q.leg1_exchange === "gate") return makePairResult("OPENAIUSDT", "gate", "bybit", [1.0, 2.0, 3.0]);
      return makePairResult("OPENAIUSDT", "binance", "bybit", [0.5, 1.5, 2.0]);
    });

    const onItemsChange = vi.fn();
    render(
      <PairComparePanel
        items={twoItems()}
        onItemsChange={onItemsChange}
        savedPresets={[]}
        hyperliquidMarkets={[]}
      />
    );

    await screen.findByTestId("pair-compare-overlay-svg");
    expect(queryPairSpread).toHaveBeenCalledWith(
      expect.objectContaining({
        include_open_interest: false,
        include_funding: false,
        include_hourly_volume: false,
      }),
      expect.any(Object)
    );

    // Toggle independent A-B diff sub-chart
    fireEvent.click(screen.getByTestId("pair-compare-diff-ab-toggle"));
    expect(screen.getByTestId("pair-compare-diff-panel")).toBeTruthy();

    // Switch to grid layout
    fireEvent.click(screen.getByText("分格联动"));
    expect(screen.getByTestId("pair-compare-grid")).toBeTruthy();

    // Click 90d preset -> hours=2160, interval_seconds=14400
    vi.mocked(queryPairSpread).mockClear();
    fireEvent.click(screen.getByTestId("pair-compare-range-90d"));
    await waitFor(() =>
      expect(queryPairSpread).toHaveBeenCalledWith(
        expect.objectContaining({ hours: 2160, interval_seconds: 14_400 }),
        expect.any(Object)
      )
    );
  });

  it("isolates single-pair query failure and allows independent retry", async () => {
    let binanceAttempts = 0;
    vi.mocked(queryPairSpread).mockImplementation(async (q) => {
      if (q.leg1_exchange === "gate") return makePairResult("OPENAIUSDT", "gate", "bybit", [1.0, 2.0, 3.0]);
      binanceAttempts += 1;
      if (binanceAttempts === 1) throw new Error("timeout");
      return makePairResult("OPENAIUSDT", "binance", "bybit", [0.8, 1.8, 2.8]);
    });

    render(
      <PairComparePanel
        items={twoItems()}
        onItemsChange={vi.fn()}
        savedPresets={[]}
        hyperliquidMarkets={[]}
      />
    );

    await screen.findByTestId("pair-compare-overlay-svg");
    const statsTable = screen.getByTestId("pair-compare-stats-table");
    const retryBtn = await within(statsTable).findByRole("button", { name: /重\s*试/ });
    fireEvent.click(retryBtn);
    await waitFor(() => expect(binanceAttempts).toBe(2));
    await waitFor(() => expect(within(statsTable).queryByRole("button", { name: /重\s*试/ })).toBeNull());
  });

  it("creates paused card in place from compare table without window.open and blocks silent UPDATE_PAUSED_EMPTY (#T075)", async () => {
    const openSpy = vi.spyOn(window, "open").mockImplementation(() => null);
    vi.mocked(queryPairSpread).mockImplementation(async (q) => {
      if (q.leg1_exchange === "gate") return makePairResult("OPENAIUSDT", "gate", "bybit", [1.0, 2.0, 3.0]);
      return makePairResult("OPENAIUSDT", "binance", "bybit", [0.5, 1.5, 2.0]);
    });
    const list = twoItems();
    const makeDossierFor = (buyEx: string) => ({
      generated_at_ms: Date.now(),
      quote_age_ms: 100,
      signal_id: null,
      draft_id: null,
      route: {
        symbol: "OPENAIUSDT",
        pair_type: "FF",
        buy_exchange: buyEx,
        buy_market_type: "future",
        buy_raw_symbol: null,
        buy_hl_dex: null,
        sell_exchange: "bybit",
        sell_market_type: "future",
        sell_raw_symbol: null,
        sell_hl_dex: null,
        open_spread_pct: 2.0,
        close_spread_pct: 0.2,
      },
      verdict: { status: "ok", fetched_at_ms: Date.now(), strategy_type: "SPREAD_REVERSION", level: "GREEN_FOCUS", label: "ok", muted: false, hard_flags: [], soft_warnings: [] },
      depth_ladder: { status: "ok", fetched_at_ms: Date.now(), error: "", buy_depth_usdt: 5000, sell_depth_usdt: 5000, min_depth_usdt: 5000, buy_book_age_ms: 100, sell_book_age_ms: 100, max_positive_edge_usdt: 1000, tiers: [] },
      venue_anchor: { status: "ok", fetched_at_ms: Date.now(), healthy_venue_count: 3, reference_median_price: 100, outlier_leg: null, buy_dev_bps: 0, sell_dev_bps: 0, ladder: [] },
      spread_history: { status: "ok", fetched_at_ms: Date.now(), source: "history", hours: 24, points: [] },
      funding_and_events: { status: "ok", fetched_at_ms: Date.now(), buy_funding_rate_pct: 0, sell_funding_rate_pct: 0, buy_next_funding_pct: 0, sell_next_funding_pct: 0, buy_interval_hours: 8, sell_interval_hours: 8, current_cycle_edge_pct: 0, next_cycle_edge_pct: 0, immediate_settlement: null, event_intel: { symbol: "OPENAI", available: true, stale: false, age_seconds: 1, writer_healthy: true, downgrade_to_watch: false, red_flags: [], active_events: [] }, recent_announcements: [], news_status: "ok", news_error: "" },
      astro_context: {
        status: "ok",
        fetched_at_ms: Date.now(),
        error: "",
        same_symbol_cards: [],
        conflict_preview: { action: "CREATE_PAUSED", existing_card_id: null, existing_card_name: null, reason: "无同路线现存卡片，将新建暂停态卡片" },
        recommended_params: {
          strategy_type: "SPREAD_REVERSION",
          strategy_intent: "SPREAD_REVERSION",
          pair_type: "FR",
          pair_name: "OPENAI-OPENAI",
          card_variant: "non_gc",
          available_variants: ["non_gc", "gc"],
          open_spread_pct: 2.0,
          close_spread_pct: 0.2,
          disable_close: false,
          max_trade_usdt: 200,
          min_notional: 20,
          max_notional: 50,
          leverage: 2,
          regression_value: "1",
          can_create_paused: true,
          rationale: [],
          warnings: [],
        },
      },
    });

    vi.mocked(getTriageDossier)
      .mockResolvedValueOnce(makeDossierFor("gate") as never)
      .mockResolvedValueOnce(makeDossierFor("binance") as never);
    vi.mocked(previewWebAstroDraft)
      .mockResolvedValueOnce({
        draft_id: "cmp-draft-1",
        source: "web_session",
        pair_name: "OPENAI-OPENAI",
        pair_type: "FR",
        expected_action: "CREATE_PAUSED",
        expected_card_id: null,
        open_spread_pct: "2.0",
        close_spread_pct: "0.2",
        authoritative_pair: { name: "OPENAI-OPENAI", type: "FR", buyEx: "gate", sellEx: "bybit", status: false, disableOpen: true },
        diff: [],
        warnings: ["软提醒示例"],
        created_at_ms: Date.now(),
        expires_at_ms: Date.now() + 120_000,
        remaining_sec: 120,
        expired: false,
        status: "pending",
        result_message: "",
        confirmed_at_ms: null,
        conflict_reason: "无同路线现存卡片，将新建暂停态卡片",
      })
      .mockResolvedValueOnce({
        draft_id: "cmp-draft-2",
        source: "web_session",
        pair_name: "OPENAI-OPENAI",
        pair_type: "FR",
        expected_action: "UPDATE_PAUSED_EMPTY",
        expected_card_id: "CMP_EXIST_88",
        open_spread_pct: "2.0",
        close_spread_pct: "0.2",
        authoritative_pair: { name: "OPENAI-OPENAI", type: "FR", buyEx: "binance", sellEx: "bybit", status: false, disableOpen: true },
        diff: [{ field: "openPosition", label: "开仓阈值", old: "0.99", new: "0.98" }],
        warnings: [],
        created_at_ms: Date.now(),
        expires_at_ms: Date.now() + 120_000,
        remaining_sec: 120,
        expired: false,
        status: "pending",
        result_message: "",
        confirmed_at_ms: null,
        conflict_reason: "命中同路线空仓暂停卡",
      });
    vi.mocked(confirmWebAstroDraft).mockResolvedValueOnce({
      ok: true,
      dry_run: false,
      action: "CREATE_PAUSED",
      card_id: "CMP_CARD_01",
      pair_type: "FR",
      pair_name: "OPENAI-OPENAI",
      buy_ex: "gate",
      sell_ex: "bybit",
      message: "ok",
      draft: {
        draft_id: "cmp-draft-1",
        source: "web_session",
        pair_name: "OPENAI-OPENAI",
        pair_type: "FR",
        expected_action: "CREATE_PAUSED",
        expected_card_id: "CMP_CARD_01",
        open_spread_pct: "2.0",
        close_spread_pct: "0.2",
        authoritative_pair: { status: false, disableOpen: true },
        diff: [],
        warnings: ["软提醒示例"],
        created_at_ms: Date.now(),
        expires_at_ms: Date.now() + 120_000,
        remaining_sec: 120,
        expired: false,
        status: "confirmed",
        result_message: "ok",
        confirmed_at_ms: Date.now(),
      },
    });

    render(
      <PairComparePanel
        items={list}
        onItemsChange={vi.fn()}
        savedPresets={[]}
        hyperliquidMarkets={[]}
      />
    );

    await screen.findByTestId("pair-compare-overlay-svg");
    fireEvent.click(screen.getByTestId(`pair-compare-create-${list[0].id}`));
    expect(await screen.findByText("已建暂停卡 OPENAI-OPENAI")).toBeTruthy();
    expect(screen.getByText(/软提醒示例/)).toBeTruthy();
    expect(openSpy).not.toHaveBeenCalled();
    expect(confirmWebAstroDraft).toHaveBeenCalledTimes(1);

    fireEvent.click(screen.getByTestId(`pair-compare-create-${list[1].id}`));
    expect(await screen.findByText(/已有同路线空仓暂停卡.*CMP_EXIST_88/)).toBeTruthy();
    expect(confirmWebAstroDraft).toHaveBeenCalledTimes(1);
    openSpy.mockRestore();
  });
});
