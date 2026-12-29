import { describe, expect, it } from "vitest";
import type { UTCTimestamp } from "lightweight-charts";
import {
  chartData, compactLegLabel, exactAt, formatAxisPct, historyRates, indexPrices, inferFundingIntervalHours, latestAt, latestWithin,
  legPremiumPlainText, MAX_CHART_HOURS, netSettlements, priceFormatFor, readoutVerdict, sameUnderlyingSymbol, sortedTimed,
  spreadTurningPoints, thresholdMetric, utcSeconds
} from "./data";
import { binanceBybitFixture, chartFixture, premiumCompareFixture, premiumSideFixture } from "./chartTestUtils";

describe("v2 chart data", () => {
  it("converts UTC including naive dates, rejects invalid dates, sorts and deduplicates seconds", () => {
    const rows = [{ at: "2026-11-03T09:00:02+09:00", v: 2 }, { at: "2026-11-03T00:00:00", v: 0 },
      { at: "bad", v: 3 }, { at: "2026-11-03T00:00:02.900Z", v: 4 }];
    const points = sortedTimed(rows, (row) => row.at);
    expect(points.map((row) => row.v)).toEqual([0, 4]);
    expect(points[1].time - points[0].time).toBe(2);
    expect(utcSeconds(rows[0].at)).toBe(Date.parse("2026-11-03T00:00:02Z") / 1000);
    expect(utcSeconds("bad")).toBeNull();
  });

  it("nets both legs and single-leg settlements with the requested direction; duplicates do not double count", () => {
    const r = chartFixture();
    const history = [...r.funding_history, r.funding_history[0],
      { ...r.funding_history[0], funding_time: "2026-11-03T08:00:00Z", funding_rate_pct: 0.05 },
      { ...r.funding_history[1], funding_time: "2026-11-03T16:00:00Z", funding_rate_pct: -0.02 }];
    const net = netSettlements(history, r.leg1, r.leg2);
    expect(net[0].value).toBeCloseTo(0.02);
    expect(net.slice(1).map((row) => row.value)).toEqual([-0.05, -0.02]);
    expect(net.map((row) => row.color)).toEqual(["#639922", "#E24B4A", "#E24B4A"]);
    netSettlements(history, r.leg1, r.leg2, "short1_long2").forEach((row, index) => expect(row.value).toBeCloseTo(-net[index].value));
  });

  it.each([[78750, 2], [1000, 2], [999.99, 4], [1, 4], [0.999, 6], [0.000123, 6]])(
    "uses magnitude-based axis and last-value precision for %s", (value, precision) => {
      expect(priceFormatFor(value)).toEqual({ type: "price", precision, minMove: 10 ** -precision });
    }
  );

  it("pairs real Binance microsecond timestamps with Bybit settlements and uses aligned times for lookup", () => {
    const r = binanceBybitFixture();
    const net = netSettlements([...r.funding_history].reverse(), r.leg1, r.leg2);
    expect(net.map((row) => row.time)).toEqual([0, 8, 16].map((hour) =>
      Date.parse(`2026-11-02T${String(hour).padStart(2, "0")}:00:00Z`) / 1000));
    expect(net[0].value).toBe(0);
    expect(net[1].value).toBeCloseTo(0.005216 - 0.008758, 10);
    expect(net[2].value).toBeCloseTo(0.009346 - 0.009118, 10);
    expect(latestAt(net, net[2].time - 1)).toBe(net[1]);
    expect(latestAt(net, net[2].time)).toBe(net[2]);
  });

  it("rounds each leg to the nearest minute, merges duplicates and never pairs different minutes", () => {
    const r = chartFixture();
    const history = [
      { ...r.funding_history[0], funding_time: "2026-11-03T07:59:30.000Z", funding_rate_pct: 0.01 },
      { ...r.funding_history[0], funding_time: "2026-11-03T08:00:00.001000Z", funding_rate_pct: 0.02 },
      { ...r.funding_history[1], funding_time: "2026-11-03T08:00:29.999Z", funding_rate_pct: 0.03 },
      { ...r.funding_history[1], funding_time: "2026-11-03T08:00:30Z", funding_rate_pct: 0.04 }
    ];
    const net = netSettlements(history, r.leg1, r.leg2);
    expect(net.map((row) => row.time)).toEqual(["08:00", "08:01"].map((time) => Date.parse(`2026-11-03T${time}:00Z`) / 1000));
    expect(net[0].value).toBeCloseTo(0.01);
    expect(net[1].value).toBe(0.04);
  });

  it("keeps same-exchange symbols and Hyperliquid DEX identities distinct", () => {
    const leg = { exchange: "hyperliquid", symbol: "ANTHUSDT", dex: "xyz", market_type: "future" as const };
    const history = ["xyz", "io", undefined].map((dex, i) => ({ exchange: "hyperliquid", dex, symbol: "ANTHUSDT",
      funding_time: "2026-11-03T00:00:00Z", funding_rate_pct: i + 1 }));
    expect(netSettlements(history, leg, { ...leg, dex: "io" })[0].value).toBe(1);
    expect(historyRates(history, { ...leg, symbol: "BTCUSDT" })).toEqual([]);
    expect(historyRates(history, { ...leg, market_type: "spot" })).toEqual([]);
    expect(historyRates([{ ...history[0], dex: undefined, symbol: "xyz:ANTHUSDT" }], leg)[0].value).toBe(1);
    expect(historyRates([{ ...history[0], symbol: "io:ANTHUSDT" }], leg)).toEqual([]);
    expect(netSettlements(history, leg, leg)[0].value).toBe(0);
  });

  it("indexes each leg to its first valid positive price without mutating input", () => {
    const rows = [NaN, 0, 50, 75].map((value, i) => ({ time: i as UTCTimestamp, value }));
    expect(indexPrices(rows).map((p) => p.value)).toEqual([100, 150]);
    expect(rows[3].value).toBe(75);
    expect(indexPrices([{ time: 0 as UTCTimestamp, value: 0 }])).toEqual([]);
  });

  it("uses existing price ratio and indexes the price legs; real-time rates fall back per leg", () => {
    const r = chartFixture();
    r.points = r.points.map((p) => ({ ...p, leg1_close: p.leg1_close * 40 }));
    r.realtime_funding![0].right_rate_pct = null;
    const data = chartData(r, r.points);
    expect(data.ratioMode).toBe(true);
    expect(data.spread[0].value).toBeCloseTo(4000 / 101);
    expect(data.left[0].value).toBe(100);
    expect(data.right[0].value).toBe(100);
    expect(data.leftFunding.map((row) => row.value)).toEqual([0.01, 0.02]);
    expect(data.rightFunding[0].value).toBe(0.03);
    expect(r.points[0].spread_pct).toBe(1);
    expect(chartData(null, []).spread).toEqual([]);
  });

  it("falls back to each leg's history with zero or one realtime sample, but prefers two valid realtime samples", () => {
    const r = binanceBybitFixture();
    r.realtime_funding = [];
    expect(chartData(r, r.points).leftFunding.map((row) => row.value)).toEqual([0.01, 0.008758, 0.009118]);
    r.realtime_funding = [{ bucket_at: "2026-11-02T16:00:00Z", left_rate_pct: 0.02, right_rate_pct: null, net_rate_pct: null }];
    const sparse = chartData(r, r.points);
    expect(sparse.leftFunding.map((row) => row.value)).toEqual([0.01, 0.008758, 0.02]);
    expect(sparse.rightFunding.map((row) => row.value)).toEqual([0.01, 0.005216, 0.009346]);
    expect(new Set(sparse.leftFunding.map((row) => row.time)).size).toBe(3);
    r.realtime_funding.push({ bucket_at: "2026-11-02T16:05:00Z", left_rate_pct: 0.03, right_rate_pct: 0.04, net_rate_pct: 0.01 });
    const sampled = chartData(r, r.points);
    expect(sampled.leftFunding.map((row) => row.value)).toEqual([0.02, 0.03]);
    expect(sampled.rightFunding.map((row) => row.value)).toEqual([0.01, 0.005216, 0.009346, 0.04]);
    r.realtime_funding[0].right_rate_pct = 0.02;
    expect(chartData(r, r.points).rightFunding.map((row) => row.value)).toEqual([0.02, 0.04]);
  });

  it("maps percentage thresholds to the existing ratio convention and never looks ahead for settlement", () => {
    expect(thresholdMetric(10, false)).toBe(10);
    expect(thresholdMetric(0, true)).toBe(1);
    expect(thresholdMetric(10, true)).toBeCloseTo(190 / 210);
    expect(thresholdMetric(-200, true)).toBeNull();
    expect(thresholdMetric(200, true)).toBeNull();
    const rows = [{ time: 10, value: 1 }, { time: 20, value: 2 }];
    expect(latestAt(rows, 9)).toBeUndefined();
    expect(latestAt(rows, 19)?.value).toBe(1);
    expect(latestAt(rows, 20)?.value).toBe(2);
  });

  it("normalizes mixed funding intervals to %/h even when current is null and never reuses raw net_rate_pct", () => {
    const r = chartFixture();
    r.current = null;
    r.funding_history = [
      { exchange: "binance", symbol: "BTCUSDT", funding_time: "2026-11-02T00:00:00Z", funding_rate_pct: 0.2 },
      { exchange: "binance", symbol: "BTCUSDT", funding_time: "2026-11-02T08:00:00Z", funding_rate_pct: 0.2 },
      { exchange: "bitget", symbol: "BTCUSDT", funding_time: "2026-11-02T07:00:00Z", funding_rate_pct: 0.1 },
      { exchange: "bitget", symbol: "BTCUSDT", funding_time: "2026-11-02T08:00:00Z", funding_rate_pct: 0.1 }
    ];
    // Raw net_rate_pct = 0.1 - 0.2 = -0.1 (wrong red!), hourly = 0.1/1 - 0.2/8 = +0.075%/h (green!)
    r.realtime_funding = [
      { bucket_at: "2026-11-02T08:05:00Z", left_rate_pct: 0.2, right_rate_pct: 0.1, net_rate_pct: -0.1 }
    ];
    expect(inferFundingIntervalHours(r.leg1, null, r.funding_history)).toBe(8);
    expect(inferFundingIntervalHours(r.leg2, null, r.funding_history)).toBe(1);
    const data = chartData(r, r.points);
    expect(data.mixedFundingIntervals).toBe(true);
    expect(data.netFundingUnit).toBe("%/h");
    const last = data.netFunding[data.netFunding.length - 1];
    expect(last.value).toBeCloseTo(0.075, 6);
    expect(last.source).toBe("realtime");
  });

  it("treats spot leg funding and premium as 0% and prioritizes minute-record samples over volatile cache", () => {
    const r = chartFixture();
    r.leg1.market_type = "spot";
    r.funding_history = [
      { exchange: "bitget", symbol: "BTCUSDT", funding_time: "2026-11-03T00:00:00Z", funding_rate_pct: 0.06 }
    ];
    r.realtime_funding = [
      { bucket_at: "2026-11-03T00:05:00Z", left_rate_pct: null, right_rate_pct: 0.08, net_rate_pct: 0.08 }
    ];
    const recordSamples = [
      { bucket_at: "2026-11-03T00:05:00Z", left_rate_pct: null, right_rate_pct: 0.09, net_rate_pct: 0.09 }
    ];
    const prem = { left: null, right: premiumCompareFixture().right };
    const data = chartData(r, r.points, { premiumCompare: prem, fundingRecordSamples: recordSamples });
    expect(data.leftIsSpot).toBe(true);
    expect(data.mixedFundingIntervals).toBe(false);
    expect(data.netFundingUnit).toBe("%");
    expect(data.netFunding[data.netFunding.length - 1]).toMatchObject({
      value: 0.09,
      leftRate: 0,
      rightRate: 0.09,
      source: "minute_record"
    });
    expect(data.leftPremium).toEqual([]);
    expect(data.rightPremium).toHaveLength(3);
    expect(data.premiumDiff.map((p) => p.value)).toEqual([0.95, 1.05, 1.0]);
  });

  it("bucket-aligns premiumDiff strictly, computes exact index diff, guards malformed responses and blocks cross-asset overlay", () => {
    const r = chartFixture();
    const prem = {
      left: premiumSideFixture("binance", "BTCUSDT", [
        { offsetSec: 12, premium_pct: 0.1, index_price: 100 },
        { offsetSec: 300, premium_pct: 0.2, index_price: 100 }
      ]),
      right: premiumSideFixture("bitget", "BTCUSDT", [
        { offsetSec: 45, premium_pct: 1.1, index_price: 102 },
        // Missing 300s bucket -> must NOT loosely pair with 600s!
        { offsetSec: 600, premium_pct: 1.3, index_price: 102 }
      ])
    };
    const data = chartData(r, r.points, { premiumCompare: prem });
    expect(data.canOverlayPremiumDiff).toBe(true);
    expect(data.premiumDiff).toHaveLength(1);
    expect(data.premiumDiff[0].value).toBeCloseTo(1.0, 6);
    expect(data.premiumDiff[0].exactIndexDiffPct).toBeCloseTo(200 * 2 / 202, 6);

    // Malformed `{}` mock response should not throw
    const emptyData = chartData(r, r.points, {
      premiumCompare: { left: {} as never, right: {} as never }
    });
    expect(emptyData.leftPremium).toEqual([]);
    expect(emptyData.premiumDiff).toEqual([]);

    // Non-matching underlying or leg2_multiplier !== 1 blocks premiumDiff overlay
    expect(sameUnderlyingSymbol(r.leg1, { ...r.leg2, symbol: "BTCUSDC" })).toBe(true);
    expect(sameUnderlyingSymbol(r.leg1, { ...r.leg2, symbol: "STETHUSDT" })).toBe(false);
    const diffUnderlying = chartData({ ...r, leg2: { ...r.leg2, symbol: "ETHUSDT" } }, r.points, { premiumCompare: prem });
    expect(diffUnderlying.canOverlayPremiumDiff).toBe(false);
    expect(diffUnderlying.premiumDiff).toEqual([]);
    const scaled = chartData({ ...r, leg2_multiplier: 10 }, r.points, { premiumCompare: prem });
    expect(scaled.canOverlayPremiumDiff).toBe(false);
    expect(scaled.premiumDiff).toEqual([]);

    // Non-60s-multiple custom interval (e.g. 90s) uses 60s premium bucket matching intervalMinutesParam
    const prem90 = {
      left: premiumSideFixture("binance", "BTCUSDT", [
        { offsetSec: 60, premium_pct: 0.1, index_price: 100 },
        { offsetSec: 120, premium_pct: 0.2, index_price: 100 }
      ]),
      right: premiumSideFixture("bitget", "BTCUSDT", [
        { offsetSec: 60, premium_pct: 0.6, index_price: 100 },
        { offsetSec: 120, premium_pct: 0.8, index_price: 100 }
      ])
    };
    const data90 = chartData({ ...r, interval_seconds: 90, interval_minutes: 1 }, r.points, { premiumCompare: prem90 });
    expect(data90.premiumBucketSec).toBe(60);
    expect(data90.leftPremium).toHaveLength(2);
    expect(data90.premiumDiff.map((p) => Number(p.value.toFixed(2)))).toEqual([0.5, 0.6]);
  });

  it("identifies prominent spread peaks and troughs in ascending time order and skips flat series", () => {
    expect(spreadTurningPoints([], 10)).toEqual([]);
    expect(spreadTurningPoints([1, 1, 1, 1].map((v, i) => ({ time: (i * 60) as UTCTimestamp, value: v })), 10)).toEqual([]);
    const wave = [1.2, 1.4, 1.6, 1.72, 1.55, 1.35, 1.45, 1.7, 1.92, 1.6, 1.4, 1.28, 1.5, 1.7, 1.84, 1.5, 1.23, 1.4, 1.05, 0.92, 1.2, 1.51, 1.35];
    const pts = wave.map((value, i) => ({ time: (1_700_000_000 + i * 300) as UTCTimestamp, value }));
    const turns = spreadTurningPoints(pts, 10);
    expect(turns.length).toBeGreaterThanOrEqual(4);
    expect(turns.some((t) => t.kind === "peak" && t.point.value === 1.92)).toBe(true);
    expect(turns.some((t) => t.kind === "trough" && t.point.value === 0.92)).toBe(true);
    for (let i = 1; i < turns.length; i++) {
      expect(turns[i].point.time).toBeGreaterThan(turns[i - 1].point.time);
    }
    // Small ratioMode values (< 0.006 span) still retain intermediate turning points, and unsorted/duplicate input stays strictly ascending
    const smallRatio = [
      0.001, 0.0011, 0.00125, 0.00118, 0.0011, 0.00103, 0.00112, 0.00122,
      0.00116, 0.00108, 0.00101, 0.00109, 0.00115, 0.00121, 0.00114, 0.00105, 0.00111
    ].map((value, i) => ({ time: (1_700_000_000 + i * 60) as UTCTimestamp, value }));
    const unsorted = [smallRatio[2], ...smallRatio].reverse();
    const ratioTurns = spreadTurningPoints(unsorted, 10, true);
    const pctTurns = spreadTurningPoints(unsorted, 10, false);
    expect(ratioTurns.length).toBeGreaterThanOrEqual(3);
    expect(ratioTurns.length).toBeGreaterThan(pctTurns.length);
    for (let i = 1; i < ratioTurns.length; i++) {
      expect(ratioTurns[i].point.time).toBeGreaterThan(ratioTurns[i - 1].point.time);
    }
  });

  it("finds exact timestamps via binary search without linear scans", () => {
    const rows = [
      { time: 100 as UTCTimestamp, value: 1 },
      { time: 200 as UTCTimestamp, value: 2 },
      { time: 500 as UTCTimestamp, value: 5 }
    ];
    expect(exactAt([], 100)).toBeUndefined();
    expect(exactAt(rows, 100)?.value).toBe(1);
    expect(exactAt(rows, 200)?.value).toBe(2);
    expect(exactAt(rows, 500)?.value).toBe(5);
    expect(exactAt(rows, 150)).toBeUndefined();
    expect(exactAt(rows, 600)).toBeUndefined();
  });

  it("builds indexBaseline (exact and estimated), normalizes -0 axis labels, and produces plain-Chinese verdicts", () => {
    const result = chartFixture();
    const withIndex = chartData(result, result.points, { premiumCompare: premiumCompareFixture() });
    expect(withIndex.hasExactBaseline).toBe(true);
    expect(withIndex.indexBaseline).toHaveLength(3);
    expect(withIndex.indexBaseline[0].exact).toBe(true);
    expect(withIndex.indexBaseline[0].value).toBeCloseTo((200 * 0.1) / 200.1, 6);

    const noIndexCompare = {
      left: premiumSideFixture("binance", "BTCUSDT", [{ offsetSec: 0, premium_pct: -0.2 }]),
      right: premiumSideFixture("bitget", "BTCUSDT", [{ offsetSec: 0, premium_pct: 0.7 }])
    };
    const est = chartData(result, result.points, { premiumCompare: noIndexCompare });
    expect(est.hasExactBaseline).toBe(false);
    expect(est.indexBaseline).toHaveLength(1);
    expect(est.indexBaseline[0].exact).toBe(false);
    // spread=1.0, premDiff=0.7-(-0.2)=0.9 -> estimated baseline=0.1
    expect(est.indexBaseline[0].value).toBeCloseTo(0.1, 6);

    expect(formatAxisPct(-0.0001, 2)).toBe("0.00%");
    expect(formatAxisPct(-0, 0)).toBe("0%");
    expect(legPremiumPlainText(-3.21, false)).toContain("比自家现货便宜 3.21%（贴水）");
    expect(legPremiumPlainText(1.5, false)).toContain("比自家现货贵 1.50%（溢价）");
    expect(legPremiumPlainText(null, true)).toContain("现货基准");

    expect(readoutVerdict(false, 3.09, 3.73, -0.36)?.text).toContain("假价差");
    expect(readoutVerdict(false, 7.03, 2.4, -0.18)?.text).toContain("有真实偏离 +4.63%");
    expect(readoutVerdict(false, 2.24, 0.04, 0.043)?.text).toContain("真定价偏离 +2.20%");
    // 负价差高于负底线时与绿阴影保持一致；反向大幅偏离不误报贴近底线；latestWithin 拦截陈旧值
    expect(readoutVerdict(false, -3.0, -4.0, 0.01)?.text).toContain("真定价偏离 +1.00%");
    expect(readoutVerdict(false, -2.5, 0, 0.01)?.text).toContain("反向偏离 -2.50%");
    expect(readoutVerdict(false, 0.2, 0.05, 0.01)?.text).toContain("贴近回归底线");
    const timed = [{ time: 100 as UTCTimestamp, value: 1 }, { time: 400 as UTCTimestamp, value: 4 }];
    expect(latestWithin(timed, 150, 60)?.value).toBe(1);
    expect(latestWithin(timed, 250, 60)).toBeUndefined();
  });

  it("blocks lagged Hyperliquid TWAP anchors from fabricating baseline across all intervals, aligns cross-bucket current, and avoids single-point hasExactBaseline mislabeling", () => {
    const baseMs = Date.parse("2026-12-22T01:00:00Z");
    const r = chartFixture();
    r.leg1 = { exchange: "bitget", market_type: "future", symbol: "INITUSDT" };
    r.leg2 = { exchange: "hyperliquid", market_type: "future", dex: "main", symbol: "INITUSDT" };
    r.interval_minutes = 60;
    r.interval_seconds = 3600;
    r.points = [0, 1, 2, 3].map((h) => ({
      bucket_at: new Date(baseMs + h * 3600_000).toISOString(),
      leg1_close: 0.1812,
      leg2_close: 0.1837,
      spread_abs: 0.0025,
      spread_pct: 1.37
    }));
    const hlCompare = {
      left: {
        ...premiumSideFixture("bitget", "INITUSDT", []),
        interval_minutes: 60,
        points: [0, 1, 2, 3].map((h) => ({
          bucket_at: new Date(baseMs + h * 3600_000).toISOString(),
          premium_pct: 0.39,
          mark_price: 0.1812,
          index_price: 0.1805,
          source: "bitget_mark_index"
        })),
        // 跨整小时/整分边界偏斜（04:04:59 vs 04:05:01）
        current: {
          observed_at: "2026-12-22T04:59:59Z",
          exchange: "bitget",
          symbol: "INITUSDT",
          raw_symbol: "INITUSDT",
          mark_price: 0.1812,
          index_price: 0.1805,
          mid_price: 0.1812,
          last_price: 0.1812,
          premium_pct: 0.39,
          mid_premium_pct: 0.39,
          funding_rate_pct: -0.4551,
          funding_next_rate_pct: null,
          funding_next_time: null,
          funding_interval_hours: 8,
          funding_rate_upper_pct: 2,
          funding_rate_lower_pct: -2,
          source: "mark_index"
        }
      },
      right: {
        ...premiumSideFixture("hyperliquid", "INITUSDT", []),
        interval_minutes: 60,
        points: [0, 1, 2, 3].map((h) => ({
          bucket_at: new Date(baseMs + h * 3600_000).toISOString(),
          premium_pct: -0.5,
          mark_price: null,
          index_price: null,
          source: "hyperliquid_funding_premium"
        })),
        current: {
          observed_at: "2026-12-22T05:00:01Z",
          exchange: "hyperliquid",
          symbol: "INITUSDT",
          raw_symbol: "INIT",
          mark_price: 0.1837,
          index_price: 0.1959,
          mid_price: 0.1837,
          last_price: null,
          premium_pct: -6.21,
          mid_premium_pct: -6.21,
          funding_rate_pct: -0.5,
          funding_next_rate_pct: null,
          funding_next_time: null,
          funding_interval_hours: 1,
          funding_rate_upper_pct: 4,
          funding_rate_lower_pct: -4,
          source: "mark_index"
        }
      }
    };
    const hlData = chartData(r, r.points, { premiumCompare: hlCompare });
    // 即使在 1h 周期下，也不得拿滞后 1h TWAP 伪造历史底线；仅保留向前对齐到最新桶的双腿实时精确点，且不篡改 04:00 历史桶
    expect(hlData.indexBaseline).toHaveLength(1);
    expect(hlData.indexBaseline[0].exact).toBe(true);
    expect(hlData.indexBaseline[0].time).toBe(Date.parse("2026-12-22T05:00:00Z") / 1000);
    expect(hlData.indexBaseline[0].value).toBeCloseTo((200 * (0.1959 - 0.1805)) / (0.1959 + 0.1805), 4);
    expect(hlData.baselineKind).toBe("sparse");
    expect(hlData.hasExactBaseline).toBe(false);
    expect(hlData.hasExactLatestBaseline).toBe(true);
    expect(hlData.rightPremiumSparse).toBe(true);
    // 历史 04:00 整点 TWAP 锚点保持原值 -0.5，未被倒退写入的 current 篡改
    expect(hlData.rightPremium.find((p) => p.time === Date.parse("2026-12-22T04:00:00Z") / 1000)?.value).toBeCloseTo(-0.5, 6);

    // 现货 vs Hyperliquid 永续：实时推算底线（exact=false, sparse）仍须产出真实回归结论，不被误报成整点均值锚点
    const spotHlPoints = [
      ...r.points,
      { bucket_at: "2026-12-22T05:00:00Z", leg1_close: 0.1812, leg2_close: 0.1837, spread_abs: 0.0025, spread_pct: 1.37 }
    ];
    const spotHl = { ...r, leg1: { ...r.leg1, market_type: "spot" as const }, points: spotHlPoints };
    const spotHlData = chartData(spotHl, spotHlPoints, { premiumCompare: { left: null, right: hlCompare.right } });
    expect(spotHlData.baselineKind).toBe("sparse");
    expect(spotHlData.indexBaseline).toHaveLength(1);
    expect(spotHlData.indexBaseline[0].exact).toBe(false);
    expect(readoutVerdict(false, 2.0, 0.2, 0.01)?.text).toContain("真定价偏离 +1.80%");

    // 常规 CEX 对：3 条历史估算点 + 1 条带 index_price 的实时点，不能把整条线误标成 hasExactBaseline=true
    const cexResult = chartFixture();
    cexResult.interval_minutes = 5;
    cexResult.interval_seconds = 300;
    const cexCompare = {
      left: {
        ...premiumSideFixture("binance", "BTCUSDT", [
          { offsetSec: 0, premium_pct: 0.1 },
          { offsetSec: 300, premium_pct: 0.15 },
          { offsetSec: 600, premium_pct: 0.2 }
        ]),
        interval_minutes: 5,
        current: {
          observed_at: "2026-11-03T00:10:05Z",
          exchange: "binance",
          symbol: "BTCUSDT",
          raw_symbol: "BTCUSDT",
          mark_price: 100.2,
          index_price: 100,
          mid_price: 100.2,
          last_price: 100.2,
          premium_pct: 0.2,
          mid_premium_pct: 0.2,
          funding_rate_pct: 0.01,
          funding_next_rate_pct: null,
          funding_next_time: null,
          funding_interval_hours: 8,
          funding_rate_upper_pct: 2,
          funding_rate_lower_pct: -2,
          source: "binance_premium_index"
        }
      },
      right: {
        ...premiumSideFixture("bybit", "BTCUSDT", [
          { offsetSec: 0, premium_pct: 0.9 },
          { offsetSec: 300, premium_pct: 0.95 },
          { offsetSec: 600, premium_pct: 1.0 }
        ]),
        interval_minutes: 5,
        current: {
          observed_at: "2026-11-03T00:10:06Z",
          exchange: "bybit",
          symbol: "BTCUSDT",
          raw_symbol: "BTCUSDT",
          mark_price: 101.0,
          index_price: 100.1,
          mid_price: 101.0,
          last_price: 101.0,
          premium_pct: 1.0,
          mid_premium_pct: 0.9,
          funding_rate_pct: 0.01,
          funding_next_rate_pct: null,
          funding_next_time: null,
          funding_interval_hours: 8,
          funding_rate_upper_pct: 2,
          funding_rate_lower_pct: -2,
          source: "bybit_premium_index"
        }
      }
    };
    const cexData = chartData(cexResult, cexResult.points, { premiumCompare: cexCompare });
    expect(cexData.baselineKind).toBe("estimated");
    expect(cexData.hasExactBaseline).toBe(false);
    expect(cexData.hasExactLatestBaseline).toBe(true);
    expect(cexData.baselineUnstable).toBe(false);
  });

  it("flags baselineUnstable under dual thresholds and overrides readoutVerdict cleanly", () => {
    const r = chartFixture();
    r.interval_minutes = 5;
    r.interval_seconds = 300;
    // 即使盘面价差也同步跳动 4%，底线自身跨度达 5% (>=3.5% 硬顶) 仍须判定为不稳
    r.points = [
      { bucket_at: "2026-11-03T00:00:00Z", leg1_close: 100, leg2_close: 101, spread_abs: 1, spread_pct: 1.0 },
      { bucket_at: "2026-11-03T00:05:00Z", leg1_close: 100, leg2_close: 105, spread_abs: 5, spread_pct: 5.0 },
      { bucket_at: "2026-11-03T00:10:00Z", leg1_close: 100, leg2_close: 102, spread_abs: 2, spread_pct: 2.0 }
    ];
    const unstablePrem = {
      left: {
        ...premiumSideFixture("bitget", "BTCUSDT", [
          { offsetSec: 0, premium_pct: 0, index_price: 100 },
          { offsetSec: 300, premium_pct: 0, index_price: 100 },
          { offsetSec: 600, premium_pct: 0, index_price: 100 }
        ]),
        interval_minutes: 5
      },
      right: {
        ...premiumSideFixture("okx", "BTCUSDT", [
          { offsetSec: 0, premium_pct: 0, index_price: 100 },
          { offsetSec: 300, premium_pct: 0, index_price: 105.13 },
          { offsetSec: 600, premium_pct: 0, index_price: 101 }
        ]),
        interval_minutes: 5
      }
    };
    const data = chartData(r, r.points, { premiumCompare: unstablePrem });
    expect(data.baselineKind).toBe("exact");
    expect(data.baselineUnstable).toBe(true);
    expect(readoutVerdict(false, 5.0, 0.0, 0.02, { baselineUnstable: true })?.text).toContain("勿按底线做回归");
    expect(readoutVerdict(false, 5.0, 0.0, -0.02, { baselineUnstable: true })?.tone).toBe("neg");
  });

  it("normalizes Bitget-vs-Hyperliquid mixed intervals even with missing Bitget interval, supports rh-lighter and per-segment history transitions", () => {
    expect(inferFundingIntervalHours({ exchange: "rh-lighter", market_type: "future", symbol: "BTCUSDT" }, null, [])).toBe(1);
    expect(inferFundingIntervalHours(
      { exchange: "bitget", market_type: "future", symbol: "INITUSDT" },
      { funding_next_time: "2026-12-22T08:00:00Z" } as never,
      [{ exchange: "bitget", symbol: "INITUSDT", funding_time: "2026-12-22T04:00:00Z", funding_rate_pct: -0.4 }]
    )).toBe(4);

    // 复现 INITUSDT 实盘：Bitget current 缺 funding_interval_hours 且 4h 窗口仅 1 条结算，对手腿 HL 为 1h
    const r = chartFixture();
    r.leg1 = { exchange: "bitget", market_type: "future", symbol: "INITUSDT" };
    r.leg2 = { exchange: "hyperliquid", market_type: "future", dex: "main", symbol: "INITUSDT" };
    r.hours = 4;
    r.current = {
      observed_at: "2026-12-22T04:22:55Z",
      leg1: { price: 0.1812, funding_rate_pct: -0.4551, funding_interval_hours: null },
      leg2: { price: 0.1837, funding_rate_pct: -0.5, funding_interval_hours: 1 },
      spread_abs: 0.0025,
      spread_pct: 1.37
    } as never;
    r.funding_history = [
      { exchange: "bitget", symbol: "INITUSDT", funding_time: "2026-12-22T04:00:00Z", funding_rate_pct: -0.4551 },
      { exchange: "hyperliquid", dex: "main", symbol: "INITUSDT", funding_time: "2026-12-22T03:00:00Z", funding_rate_pct: -0.4 },
      { exchange: "hyperliquid", dex: "main", symbol: "INITUSDT", funding_time: "2026-12-22T04:00:00Z", funding_rate_pct: -0.5 }
    ];
    r.realtime_funding = [];
    const data = chartData(r, r.points);
    expect(data.leftIntervalHours).toBe(8);
    expect(data.rightIntervalHours).toBe(1);
    expect(data.mixedFundingIntervals).toBe(true);
    expect(data.netFundingUnit).toBe("%/h");
    const last = data.netFunding[data.netFunding.length - 1];
    // (-0.50 / 1) - (-0.4551 / 8) = -0.4431125%/h（严重付息，绝非 -0.0449%）
    expect(last.value).toBeCloseTo(-0.5 - (-0.4551 / 8), 6);

    // 7天中途切周期（Bitget 从 8h 切 1h）：旧 8h 段按 8h 折算，新 1h 段按 1h 折算
    const switched = chartFixture();
    switched.leg1 = { exchange: "bitget", market_type: "future", symbol: "INITUSDT" };
    switched.leg2 = { exchange: "hyperliquid", market_type: "future", dex: "main", symbol: "INITUSDT" };
    switched.current = {
      observed_at: "2026-12-22T10:05:00Z",
      leg1: { price: 1, funding_rate_pct: -0.2, funding_interval_hours: 1 },
      leg2: { price: 1, funding_rate_pct: -0.1, funding_interval_hours: 1 },
      spread_abs: 0,
      spread_pct: 0
    } as never;
    switched.funding_history = [
      { exchange: "bitget", symbol: "INITUSDT", funding_time: "2026-12-22T00:00:00Z", funding_rate_pct: -0.8 },
      { exchange: "bitget", symbol: "INITUSDT", funding_time: "2026-12-22T08:00:00Z", funding_rate_pct: -0.8 },
      { exchange: "bitget", symbol: "INITUSDT", funding_time: "2026-12-22T09:00:00Z", funding_rate_pct: -0.2 },
      { exchange: "hyperliquid", dex: "main", symbol: "INITUSDT", funding_time: "2026-12-22T08:00:00Z", funding_rate_pct: -0.2 },
      { exchange: "hyperliquid", dex: "main", symbol: "INITUSDT", funding_time: "2026-12-22T09:00:00Z", funding_rate_pct: -0.1 }
    ];
    switched.realtime_funding = [];
    const switchedData = chartData(switched, switched.points);
    expect(switchedData.mixedFundingIntervals).toBe(true);
    expect(switchedData.netFundingUnit).toBe("%/h");
    const at08 = switchedData.netFunding.find((p) => p.time === Date.parse("2026-12-22T08:00:00Z") / 1000);
    // 08:00 仍是 8h 结算：(-0.2/1) - (-0.8/8) = -0.1%/h（而非被按 1h 错算成 +0.6%/h！）
    expect(at08?.value).toBeCloseTo(-0.1, 6);
  });

  it("formats compactLegLabel cleanly for regular pairs, HL sub-DEX legs, and aliased symbols (#T044)", () => {
    expect(MAX_CHART_HOURS).toBe(2160);
    const gateOpenAi = { exchange: "gate", market_type: "future" as const, symbol: "OPENAIUSDT" };
    const hlXyzOpenAi = { exchange: "hyperliquid", market_type: "future" as const, dex: "xyz", symbol: "OPENAIUSDT" };
    const hlIoOai = { exchange: "hyperliquid", market_type: "future" as const, dex: "io", symbol: "OAIUSDT" };
    const hlMainOpenAi = { exchange: "hyperliquid", market_type: "future" as const, dex: "main", symbol: "OPENAIUSDT" };
    const bnBtc = { exchange: "binance", market_type: "future" as const, symbol: "BTCUSDT" };
    const okxBtc = { exchange: "okx", market_type: "future" as const, symbol: "BTCUSDT" };
    const hlMainBtc = { exchange: "hyperliquid", market_type: "future" as const, dex: "main", symbol: "BTCUSDT" };

    expect(compactLegLabel(bnBtc, okxBtc)).toBe("binance");
    expect(compactLegLabel(okxBtc, bnBtc)).toBe("okx");
    expect(compactLegLabel(hlMainBtc, gateOpenAi)).toBe("hl:main BTC");
    expect(compactLegLabel(hlMainBtc, bnBtc)).toBe("hyperliquid");
    expect(compactLegLabel(gateOpenAi, hlXyzOpenAi)).toBe("gate OPENAI");
    expect(compactLegLabel(hlXyzOpenAi, gateOpenAi)).toBe("hl:xyz OPENAI");
    expect(compactLegLabel(gateOpenAi, hlIoOai)).toBe("gate OPENAI");
    expect(compactLegLabel(hlIoOai, gateOpenAi)).toBe("hl:io OAI");
    expect(compactLegLabel(hlXyzOpenAi, hlIoOai)).toBe("hl:xyz OPENAI");
    expect(compactLegLabel(hlIoOai, hlXyzOpenAi)).toBe("hl:io OAI");
    expect(compactLegLabel(hlXyzOpenAi, hlMainOpenAi)).toBe("hl:xyz OPENAI");
    expect(compactLegLabel(hlMainOpenAi, hlXyzOpenAi)).toBe("hl:main OPENAI");
  });

  it("fills left-edge funding steps from funding_anchors without polluting settlements or stretching window start (#T045)", () => {
    // 复现 12h 窗口 2026-12-25 19:30 ~ 2026-12-26 07:25 CST（11:30 ~ 23:25 UTC）
    const r = chartFixture();
    r.leg1 = { exchange: "gate", market_type: "future", symbol: "OPENAIUSDT" };
    r.leg2 = { exchange: "hyperliquid", market_type: "future", dex: "io", symbol: "OAIUSDT" };
    r.hours = 12;
    r.interval_minutes = 5;
    r.interval_seconds = 300;
    r.current = null;
    r.realtime_funding = [];
    r.points = [
      { bucket_at: "2026-12-25T11:30:00Z", leg1_close: 100, leg2_close: 101, spread_abs: 1, spread_pct: 1 },
      { bucket_at: "2026-12-25T16:00:00Z", leg1_close: 100, leg2_close: 101, spread_abs: 1, spread_pct: 1 },
      { bucket_at: "2026-12-25T23:25:00Z", leg1_close: 100, leg2_close: 101, spread_abs: 1, spread_pct: 1 }
    ];
    r.funding_history = [
      { exchange: "gate", symbol: "OPENAIUSDT", funding_time: "2026-12-25T16:00:00Z", funding_rate_pct: -0.08 },
      ...Array.from({ length: 12 }, (_, idx) => ({
        exchange: "hyperliquid",
        dex: "io",
        symbol: "OAIUSDT",
        funding_time: new Date(Date.parse("2026-12-25T12:00:00Z") + idx * 3600_000).toISOString(),
        funding_rate_pct: 0.02
      }))
    ];
    r.funding_anchors = [
      { exchange: "gate", symbol: "OPENAIUSDT", funding_time: "2026-12-25T08:00:00Z", funding_rate_pct: -0.16 },
      { exchange: "hyperliquid", dex: "io", symbol: "OAIUSDT", funding_time: "2026-12-25T11:00:00Z", funding_rate_pct: 0.01 }
    ];

    const data = chartData(r, r.points);
    const startSec = Date.parse("2026-12-25T11:30:00Z") / 1000;
    const at16Sec = Date.parse("2026-12-25T16:00:00Z") / 1000;
    expect(data.leftIntervalHours).toBe(8);
    expect(data.rightIntervalHours).toBe(1);
    expect(data.mixedFundingIntervals).toBe(true);
    expect(data.netFundingUnit).toBe("%/h");
    // 左端必须精确补齐在 spread[0].time，绝不把时间轴拉回 08:00
    expect(data.netFunding[0].time).toBe(startSec);
    expect(data.netFunding[0].value).toBeCloseTo(0.01 / 1 - (-0.16) / 8, 6);
    expect(data.netFunding[0].source).toBe("history");
    expect(data.leftFunding[0]).toEqual({ time: startSec, value: -0.16 });
    expect(data.rightFunding[0]).toEqual({ time: startSec, value: 0.01 });
    expect(data.netFunding.find((pt) => pt.time === at16Sec)?.value).toBeCloseTo(0.02 / 1 - (-0.08) / 8, 6);
    // 严格隔离：回测 settlements 不含 08:00 / 11:00 锚点
    expect(data.settlements[0].time).toBe(Date.parse("2026-12-25T12:00:00Z") / 1000);
    expect(data.settlements).toHaveLength(12);

    // 短窗 4h（左腿窗内 0 条、仅靠锚点 + funding_next_time 或锚点 + 首条推断 4h 周期）
    const short4h = chartFixture();
    short4h.leg1 = { exchange: "gate", market_type: "future", symbol: "TESTUSDT" };
    short4h.leg2 = { exchange: "hyperliquid", market_type: "future", dex: "main", symbol: "TESTUSDT" };
    short4h.hours = 4;
    short4h.current = null;
    short4h.realtime_funding = [];
    short4h.points = [
      { bucket_at: "2026-12-26T01:00:00Z", leg1_close: 100, leg2_close: 101, spread_abs: 1, spread_pct: 1 },
      { bucket_at: "2026-12-26T05:00:00Z", leg1_close: 100, leg2_close: 101, spread_abs: 1, spread_pct: 1 }
    ];
    short4h.funding_history = [
      { exchange: "gate", symbol: "TESTUSDT", funding_time: "2026-12-26T04:00:00Z", funding_rate_pct: 0.04 },
      { exchange: "hyperliquid", dex: "main", symbol: "TESTUSDT", funding_time: "2026-12-26T01:00:00Z", funding_rate_pct: 0.01 },
      { exchange: "hyperliquid", dex: "main", symbol: "TESTUSDT", funding_time: "2026-12-26T02:00:00Z", funding_rate_pct: 0.02 }
    ];
    short4h.funding_anchors = [
      { exchange: "gate", symbol: "TESTUSDT", funding_time: "2026-12-26T00:00:00Z", funding_rate_pct: 0.08 },
      { exchange: "hyperliquid", dex: "main", symbol: "TESTUSDT", funding_time: "2026-12-26T00:00:00Z", funding_rate_pct: 0.01 }
    ];
    const shortData = chartData(short4h, short4h.points);
    expect(shortData.leftIntervalHours).toBe(4);
    expect(shortData.netFunding[0].time).toBe(Date.parse("2026-12-26T01:00:00Z") / 1000);
    expect(shortData.netFunding[0].value).toBeCloseTo(0.01 / 1 - 0.08 / 4, 6);

    // 现货腿 SF + 合约锚点
    const spotFuture = { ...short4h, leg1: { ...short4h.leg1, market_type: "spot" as const }, funding_history: [], funding_anchors: [
      { exchange: "hyperliquid", dex: "main", symbol: "TESTUSDT", funding_time: "2026-12-26T00:00:00Z", funding_rate_pct: 0.03 }
    ] };
    const sfData = chartData(spotFuture, spotFuture.points);
    expect(sfData.netFunding).toEqual([
      { time: Date.parse("2026-12-26T01:00:00Z") / 1000, value: 0.03, leftRate: 0, rightRate: 0.03, source: "history" }
    ]);

    // 新上线无锚点合约：诚实留空，不造假点
    const newListing = { ...short4h, funding_anchors: [] };
    const newData = chartData(newListing, newListing.points);
    expect(newData.netFunding[0].time).toBe(Date.parse("2026-12-26T04:00:00Z") / 1000);

    // 恒 1h 协议（Hyperliquid）锚点与首条结算间存在缺口（2h 间距）时不得误判为 2h 周期
    const hlGap = {
      ...short4h,
      funding_history: [
        { exchange: "gate", symbol: "TESTUSDT", funding_time: "2026-12-26T04:00:00Z", funding_rate_pct: 0.04 },
        { exchange: "hyperliquid", dex: "main", symbol: "TESTUSDT", funding_time: "2026-12-26T02:00:00Z", funding_rate_pct: 0.02 }
      ],
      funding_anchors: [
        { exchange: "gate", symbol: "TESTUSDT", funding_time: "2026-12-26T00:00:00Z", funding_rate_pct: 0.08 },
        { exchange: "hyperliquid", dex: "main", symbol: "TESTUSDT", funding_time: "2026-12-26T00:00:00Z", funding_rate_pct: 0.01 }
      ]
    };
    const hlGapData = chartData(hlGap, hlGap.points);
    expect(hlGapData.rightIntervalHours).toBe(1);
    expect(hlGapData.netFunding[0].value).toBeCloseTo(0.01 / 1 - 0.08 / 4, 6);
    expect(inferFundingIntervalHours(hlGap.leg2, null, [...hlGap.funding_anchors, ...hlGap.funding_history])).toBe(1);
  });
});
