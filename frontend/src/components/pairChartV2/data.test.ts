import { describe, expect, it } from "vitest";
import type { UTCTimestamp } from "lightweight-charts";
import {
  chartData, exactAt, formatAxisPct, historyRates, indexPrices, inferFundingIntervalHours, latestAt, latestWithin,
  legPremiumPlainText, netSettlements, priceFormatFor, readoutVerdict, sameUnderlyingSymbol, sortedTimed,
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
});
