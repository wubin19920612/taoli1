import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { fetchWebAstroCards } from "../../api/astroCards";
import {
  listPairSpreadCompareGroups,
  queryPairSpread,
  upsertPairSpreadCompareGroup,
} from "../../api/client";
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
    vi.clearAllMocks();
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
});
