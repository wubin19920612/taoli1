import { vi } from "vitest";
import type { PairSpreadQueryResult, PremiumIndexQueryResult } from "../../api/types";
import type { PremiumCompareInput } from "./data";

export const chartMocks: ReturnType<typeof buildMockChart>[] = [];
export const markerMocks: ReturnType<typeof buildMockSeriesMarkers>[] = [];

function buildMockSeriesMarkers(initial: unknown[] = []) {
  let current = [...initial];
  return {
    setMarkers: vi.fn((next: unknown[]) => { current = [...next]; }),
    markers: vi.fn(() => current),
    detach: vi.fn()
  };
}

export function createMockSeriesMarkers(_series: unknown, initial: unknown[] = []) {
  const plugin = buildMockSeriesMarkers(initial);
  markerMocks.push(plugin);
  return plugin;
}
function buildMockChart() {
  const series: ReturnType<typeof makeSeries>[] = [];
  function makeSeries() {
    return { setData: vi.fn(), applyOptions: vi.fn(), createPriceLine: vi.fn(() => ({ applyOptions: vi.fn() })), removePriceLine: vi.fn() };
  }
  const base = Date.parse("2026-11-03T00:00:00Z") / 1000;
  const scale = {
    fitContent: vi.fn(), width: () => 600,
    coordinateToTime: vi.fn((x: number) => base + Math.round(x)), timeToCoordinate: vi.fn((time: number) => time - base),
    getVisibleRange: vi.fn(() => ({ from: base, to: base + 600 })),
    setVisibleRange: vi.fn(),
    subscribeVisibleLogicalRangeChange: vi.fn(), unsubscribeVisibleLogicalRangeChange: vi.fn(),
    subscribeSizeChange: vi.fn(), unsubscribeSizeChange: vi.fn()
  };
  const panes: Array<{ setHeight: ReturnType<typeof vi.fn>; setStretchFactor: ReturnType<typeof vi.fn>; getHeight: () => number }> = [0, 1].map(() => ({ setHeight: vi.fn(), setStretchFactor: vi.fn(), getHeight: () => 340 }));
  const chart = {
    series, scale,
    addSeries: vi.fn((_definition: unknown, _options: unknown, paneIndex = 0) => {
      while (panes.length <= paneIndex) {
        panes.push({ setHeight: vi.fn(), setStretchFactor: vi.fn(), getHeight: () => 220 });
      }
      const item = makeSeries();
      series.push(item);
      return item;
    }),
    applyOptions: vi.fn(), remove: vi.fn(), timeScale: () => scale, priceScale: () => ({ width: () => 80 }), panes: () => panes,
    subscribeCrosshairMove: vi.fn(), unsubscribeCrosshairMove: vi.fn()
  };
  return chart;
}

export function createMockChart() {
  const chart = buildMockChart();
  chartMocks.push(chart);
  return chart;
}

export function chartFixture(): PairSpreadQueryResult {
  const stats = { min: 0, max: 1, mean: 0.5, current: 1 };
  return {
    leg1: { exchange: "binance", symbol: "BTCUSDT", market_type: "future" },
    leg2: { exchange: "bitget", symbol: "BTCUSDT", market_type: "future" },
    hours: 4, interval_minutes: 1, interval_seconds: 60, leg2_multiplier: 1,
    observed_at: "2026-11-03T00:10:00Z", first_seen_at: "2026-11-03T00:00:00Z", last_seen_at: "2026-11-03T00:10:00Z",
    point_count: 3, spread_abs: stats, spread_pct: stats, current: null, warnings: [],
    points: [0, 300, 600].map((seconds, index) => ({ bucket_at: new Date(Date.parse("2026-11-03T00:00:00Z") + seconds * 1000).toISOString(),
      leg1_close: 100 + index, leg2_close: 101 + index, spread_abs: 1, spread_pct: 1 - index / 100 })),
    funding_history: [
      { exchange: "binance", symbol: "BTCUSDT", funding_time: "2026-11-03T00:00:00Z", funding_rate_pct: 0.01 },
      { exchange: "bitget", symbol: "BTCUSDT", funding_time: "2026-11-03T00:00:00Z", funding_rate_pct: 0.03 }
    ],
    realtime_funding: [{ bucket_at: "2026-11-03T00:05:00Z", left_rate_pct: 0.02, right_rate_pct: 0.04, net_rate_pct: 0.02 }]
  };
}

export function premiumSideFixture(
  exchange: string,
  symbol: string,
  values: Array<{ offsetSec: number; premium_pct: number; index_price?: number | null }>
): PremiumIndexQueryResult {
  const baseMs = Date.parse("2026-11-03T00:00:00Z");
  const points = values.map((row) => ({
    bucket_at: new Date(baseMs + row.offsetSec * 1000).toISOString(),
    premium_pct: row.premium_pct,
    mark_price: row.index_price ? row.index_price * (1 + row.premium_pct / 100) : null,
    index_price: row.index_price ?? null,
    source: `${exchange}_premium`
  }));
  const nums = values.map((row) => row.premium_pct);
  return {
    exchange,
    symbol,
    hours: 4,
    interval_minutes: 1,
    observed_at: points[points.length - 1]?.bucket_at ?? "2026-11-03T00:10:00Z",
    point_count: points.length,
    first_seen_at: points[0]?.bucket_at ?? null,
    last_seen_at: points[points.length - 1]?.bucket_at ?? null,
    premium_pct: {
      min: nums.length ? Math.min(...nums) : null,
      max: nums.length ? Math.max(...nums) : null,
      mean: nums.length ? nums.reduce((a, b) => a + b, 0) / nums.length : null,
      current: nums.length ? nums[nums.length - 1] : null
    },
    current: null,
    points,
    warnings: []
  };
}

export function premiumCompareFixture(): PremiumCompareInput {
  return {
    left: premiumSideFixture("binance", "BTCUSDT", [
      { offsetSec: 0, premium_pct: 0.05, index_price: 100 },
      { offsetSec: 300, premium_pct: 0.1, index_price: 101 },
      { offsetSec: 600, premium_pct: 0.08, index_price: 102 }
    ]),
    right: premiumSideFixture("bitget", "BTCUSDT", [
      { offsetSec: 0, premium_pct: 0.95, index_price: 100.1 },
      { offsetSec: 300, premium_pct: 1.05, index_price: 101.05 },
      { offsetSec: 600, premium_pct: 1.0, index_price: 102.05 }
    ]),
    warnings: []
  };
}

export function binanceBybitFixture(): PairSpreadQueryResult {
  const result = chartFixture();
  result.leg2.exchange = "bybit";
  result.funding_history = [
    { exchange: "binance", symbol: "BTCUSDT", funding_time: "2026-11-02T00:00:00.001000Z", funding_rate_pct: 0.01 },
    { exchange: "bybit", symbol: "BTCUSDT", funding_time: "2026-11-02T00:00:00Z", funding_rate_pct: 0.01 },
    { exchange: "binance", symbol: "BTCUSDT", funding_time: "2026-11-02T08:00:00.001000Z", funding_rate_pct: 0.008758 },
    { exchange: "bybit", symbol: "BTCUSDT", funding_time: "2026-11-02T08:00:00Z", funding_rate_pct: 0.005216 },
    { exchange: "binance", symbol: "BTCUSDT", funding_time: "2026-11-02T16:00:00.001000Z", funding_rate_pct: 0.009118 },
    { exchange: "bybit", symbol: "BTCUSDT", funding_time: "2026-11-02T16:00:00Z", funding_rate_pct: 0.009346 }
  ];
  return result;
}
