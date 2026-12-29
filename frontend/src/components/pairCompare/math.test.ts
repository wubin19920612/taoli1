import { describe, expect, it } from "vitest";
import type { WebAstroCard } from "../../api/astroCards";
import type { PairSpreadPreset, PairSpreadQueryResult } from "../../api/types";
import {
  applyDisplayScale,
  astroCardToCompareItem,
  buildCompareItemId,
  buildDiffABSeries,
  buildSinglePairUrlFromCompareItem,
  buildTriageUrlFromCompareItem,
  computeNetFundingSummary,
  computeSeriesStats,
  decodeCompareConfigFromSearchParams,
  encodeCompareConfigToSearchParams,
  extractEffectiveSeries,
  formatCompareItemTitle,
  pearsonCorrelationByTime,
  presetToCompareItem,
} from "./math";
import { COMPARE_COLORS, COMPARE_RANGES, MAX_COMPARE_HOURS, type CompareItem } from "./types";

function makeResult(
  points: Array<{ t: string; s: number }>,
  overrides?: Partial<PairSpreadQueryResult>
): PairSpreadQueryResult {
  return {
    leg1: { exchange: "gate", symbol: "OPENAIUSDT", market_type: "future" },
    leg2: { exchange: "hyperliquid", symbol: "OAIUSDT", market_type: "future", dex: "io" },
    hours: 24,
    interval_minutes: 60,
    interval_seconds: 3600,
    leg2_multiplier: 1,
    observed_at: "2026-12-29T12:00:00Z",
    point_count: points.length,
    first_seen_at: points[0]?.t ?? null,
    last_seen_at: points[points.length - 1]?.t ?? null,
    funding_history: [],
    spread_abs: { min: 0, max: 0, mean: 0, current: 0 },
    spread_pct: { min: 0, max: 0, mean: 0, current: 0 },
    current: {
      observed_at: "2026-12-29T12:00:00Z",
      leg1: {
        exchange: "gate",
        symbol: "OPENAIUSDT",
        market_type: "future",
        raw_symbol: "OPENAI_USDT",
        price_multiplier: 1,
        price: 100,
        price_field: "mid_price",
        funding_rate_pct: 0.04,
        funding_interval_hours: 4,
        timestamp: "2026-12-29T12:00:00Z",
      },
      leg2: {
        exchange: "hyperliquid",
        symbol: "OAIUSDT",
        market_type: "future",
        dex: "io",
        raw_symbol: "io:OAI",
        price_multiplier: 1,
        price: 102,
        price_field: "mid_price",
        funding_rate_pct: 0.02,
        funding_interval_hours: 1,
        timestamp: "2026-12-29T12:00:00Z",
      },
      spread_abs: 2,
      spread_pct: 2,
    } as PairSpreadQueryResult["current"],
    points: points.map((p) => ({
      bucket_at: p.t,
      leg1_close: 100,
      leg2_close: 100 + p.s,
      spread_abs: p.s,
      spread_pct: p.s,
    })),
    warnings: [],
    ...overrides,
  } as PairSpreadQueryResult;
}

describe("pairCompare math (#T067)", () => {
  it("supports 90d range with 4h default interval", () => {
    expect(MAX_COMPARE_HOURS).toBe(2160);
    expect(COMPARE_RANGES.map((r) => r.label)).toEqual(["6h", "24h", "72h", "7d", "30d", "90d"]);
    const r90 = COMPARE_RANGES.find((r) => r.label === "90d");
    expect(r90).toEqual({ label: "90d", hours: 2160, intervalSeconds: 14_400 });
  });

  it("flips spread series, stats, diff A-B, net funding, and pearson r symmetrically on reversal", () => {
    const resA = makeResult([
      { t: "2026-12-29T00:00:00Z", s: 1.0 },
      { t: "2026-12-29T01:00:00Z", s: 2.0 },
      { t: "2026-12-29T02:00:00Z", s: 4.0 },
      { t: "2026-12-29T03:00:00Z", s: 3.0 },
    ]);
    const resB = makeResult([
      { t: "2026-12-29T00:00:00Z", s: 0.5 },
      { t: "2026-12-29T01:00:00Z", s: 1.5 },
      // Missing 02:00 -> must NOT interpolate
      { t: "2026-12-29T03:00:00Z", s: 2.5 },
    ]);
    const effA = extractEffectiveSeries(resA, false);
    const effB = extractEffectiveSeries(resB, false);
    const effBRev = extractEffectiveSeries(resB, true);

    // Exact intersection only has 3 timestamps: 00:00, 01:00, 03:00
    const diff = buildDiffABSeries(effA, effB);
    expect(diff).toHaveLength(3);
    expect(diff.map((d) => Number(d.value.toFixed(2)))).toEqual([0.5, 0.5, 0.5]);

    const rPos = pearsonCorrelationByTime(effA, effB);
    const rNeg = pearsonCorrelationByTime(effA, effBRev);
    expect(rPos).toBeCloseTo(1, 6);
    expect(rNeg).toBeCloseTo(-1, 6);

    const statsFwd = computeSeriesStats(effA, resA, false, 4, effA, true, true);
    const statsRev = computeSeriesStats(extractEffectiveSeries(resA, true), resA, true, 4, effA, false, true);
    expect(statsFwd.min).toBe(1);
    expect(statsFwd.max).toBe(4);
    expect(statsFwd.mean).toBeCloseTo(2.5, 6);
    expect(statsFwd.amplitude).toBeCloseTo(3.0, 6);
    expect(statsFwd.percentile).toBe(67); // (3-1)/3 = 66.7%
    expect(statsRev.min).toBe(-4);
    expect(statsRev.max).toBe(-1);
    expect(statsRev.mean).toBeCloseTo(-2.5, 6);
    expect(statsRev.percentile).toBe(33); // (-3 - (-4))/3 = 33.3%
    expect(statsRev.pearsonR).toBeCloseTo(-1, 6);

    // Mixed interval funding summary: HL 1h (0.02%/h) - Gate 4h (0.04%/4 = 0.01%/h) = +0.010%/h
    expect(computeNetFundingSummary(resA, false)).toEqual({ text: "+0.010%/h", tone: "pos" });
    expect(computeNetFundingSummary(resA, true)).toEqual({ text: "-0.010%/h", tone: "neg" });
  });

  it("computes delta and demean display scales accurately", () => {
    const pts = [
      { timeSec: 1, value: 6 },
      { timeSec: 2, value: 8 },
      { timeSec: 3, value: 10 },
    ];
    expect(applyDisplayScale(pts, "delta").map((p) => p.value)).toEqual([0, 2, 4]);
    expect(applyDisplayScale(pts, "demean").map((p) => p.value)).toEqual([-2, 0, 2]);
  });

  it("round-trips URL config preserving HL sub-DEX, spot/perp, multipliers, and reversal", () => {
    const item1: CompareItem = {
      id: buildCompareItemId(
        { exchange: "gate", market_type: "future", symbol: "OPENAIUSDT" },
        { exchange: "hyperliquid", market_type: "future", symbol: "OAIUSDT", dex: "io" },
        1
      ),
      leg1: { exchange: "gate", market_type: "future", symbol: "OPENAIUSDT" },
      leg2: { exchange: "hyperliquid", market_type: "future", symbol: "OAIUSDT", dex: "io" },
      leg2_multiplier: 1,
      leg1_raw_symbol: "OPENAI_USDT",
      leg2_raw_symbol: "io:OAI",
      leg1_price_multiplier: 10,
      leg2_price_multiplier: 1,
      reversed: true,
      visible: true,
      color: COMPARE_COLORS[0],
    };
    const item2: CompareItem = {
      id: buildCompareItemId(
        { exchange: "binance", market_type: "spot", symbol: "PEPEUSDT" },
        { exchange: "okx", market_type: "future", symbol: "PEPEUSDT" },
        1000
      ),
      leg1: { exchange: "binance", market_type: "spot", symbol: "PEPEUSDT" },
      leg2: { exchange: "okx", market_type: "future", symbol: "PEPEUSDT" },
      leg2_multiplier: 1000,
      reversed: false,
      visible: true,
      color: COMPARE_COLORS[1],
    };

    const params = new URLSearchParams();
    encodeCompareConfigToSearchParams(params, {
      items: [item1, item2],
      hours: 2160,
      intervalSeconds: 14_400,
      layout: "grid",
      scale: "delta",
      showDiffAB: true,
    });
    const decoded = decodeCompareConfigFromSearchParams(params);
    expect(decoded).not.toBeNull();
    expect(decoded?.hours).toBe(2160);
    expect(decoded?.intervalSeconds).toBe(14_400);
    expect(decoded?.layout).toBe("grid");
    expect(decoded?.scale).toBe("delta");
    expect(decoded?.showDiffAB).toBe(true);
    expect(decoded?.items).toHaveLength(2);
    expect(decoded?.items[0].leg2.dex).toBe("io");
    expect(decoded?.items[0].leg1_price_multiplier).toBe(10);
    expect(decoded?.items[0].reversed).toBe(true);
    expect(decoded?.items[1].leg1.market_type).toBe("spot");
    expect(decoded?.items[1].leg2_multiplier).toBe(1000);

    expect(formatCompareItemTitle(item1)).toContain("HL:io OAI→Gate OPENAI");
    expect(buildSinglePairUrlFromCompareItem(item1, 2160, 14_400)).toContain("leg1_dex=io");
    expect(buildTriageUrlFromCompareItem(item1)).toContain("buy_hl_dex=io");
  });

  it("converts saved presets and holding Astro cards cleanly", () => {
    const preset: PairSpreadPreset = {
      id: "p1",
      leg1_exchange: "okx",
      leg1_market_type: "future",
      leg1_dex: "",
      leg1_symbol: "PEPEUSDT",
      leg2_exchange: "hyperliquid",
      leg2_market_type: "future",
      leg2_dex: "xyz",
      leg2_symbol: "PEPEUSDT",
      leg2_multiplier: 1000,
      hours: 24,
      intervalSeconds: 60,
      showDayCompare: false,
      dayCompareDays: 3,
      dayCompareMode: "query",
      dayCompareStartTime: "",
      dayCompareEndTime: "",
      savedAt: "2026-12-29T00:00:00Z",
    };
    const pItem = presetToCompareItem(preset, 0);
    expect(pItem?.leg2.dex).toBe("xyz");
    expect(pItem?.leg2_multiplier).toBe(1000);

    const card = {
      id: "c1",
      name: "OAI-OPENAI",
      type: "SF",
      buy_ex: "gc-gate",
      sell_ex: "gc-hl",
      venue_a: "Gate",
      venue_b: "HL",
      symbol_a: "OPENAIUSDT",
      symbol_b: "OAIUSDT",
      raw_symbol_a: "OPENAI_USDT",
      raw_symbol_b: "io:OAI",
      dex_a: null,
      dex_b: "io",
      holding: true,
    } as unknown as WebAstroCard;
    const cItem = astroCardToCompareItem(card, 1);
    expect(cItem?.leg1.exchange).toBe("gate");
    expect(cItem?.leg1.market_type).toBe("spot");
    expect(cItem?.leg2.exchange).toBe("hyperliquid");
    expect(cItem?.leg2.dex).toBe("io");
    expect(cItem?.leg2_multiplier).toBe(1);

    // FR 比值卡须取 1 / effective_ratio_scale，非 ratio_mode 不得误读 rate_multiply
    const ratioCard = {
      ...card,
      id: "c-ratio",
      type: "FR",
      buy_ex: "binance",
      sell_ex: "okx",
      dex_a: null,
      dex_b: null,
      raw_symbol_a: "1000PEPEUSDT",
      raw_symbol_b: "PEPE-USDT-SWAP",
      ratio_mode: true,
      effective_ratio_scale: "1000",
      rate_multiply: "1000",
    } as unknown as WebAstroCard;
    expect(astroCardToCompareItem(ratioCard, 0)?.leg2_multiplier).toBeCloseTo(0.001, 10);

    const nonRatioWithRateMultiply = {
      ...ratioCard,
      type: "FF",
      ratio_mode: false,
      effective_ratio_scale: null,
      rate_multiply: "10",
    } as unknown as WebAstroCard;
    expect(astroCardToCompareItem(nonRatioWithRateMultiply, 0)?.leg2_multiplier).toBe(1);

    // 不支持的市场组合必须被拦截
    const badCard = { ...card, type: "SF", buy_ex: "hyperliquid" } as unknown as WebAstroCard;
    expect(astroCardToCompareItem(badCard, 0)).toBeNull();
    const badAlpha = { ...card, type: "FF", buy_ex: "binance_alpha" } as unknown as WebAstroCard;
    expect(astroCardToCompareItem(badAlpha, 0)).toBeNull();

    // 非 USDT 计价标的（USDC / USDG / `/` 现货）在预设与 URL 解码中不得被篡改追加 USDT
    const usdcPreset: PairSpreadPreset = {
      ...preset,
      id: "p-usdc",
      leg1_exchange: "lighter",
      leg1_market_type: "spot",
      leg1_dex: "",
      leg1_symbol: "ETH/USDC",
      leg2_exchange: "bybit",
      leg2_market_type: "future",
      leg2_dex: "",
      leg2_symbol: "BTCUSDC",
      leg2_multiplier: 1,
    };
    const usdcItem = presetToCompareItem(usdcPreset, 0)!;
    expect(usdcItem.leg1.symbol).toBe("ETH/USDC");
    expect(usdcItem.leg2.symbol).toBe("BTCUSDC");
    const sp = new URLSearchParams();
    encodeCompareConfigToSearchParams(sp, {
      items: [usdcItem],
      hours: 24,
      intervalSeconds: 60,
      layout: "overlay",
      scale: "abs",
      showDiffAB: false,
    });
    const decodedUsdc = decodeCompareConfigFromSearchParams(sp)!;
    expect(decodedUsdc.items[0].leg1.symbol).toBe("ETH/USDC");
    expect(decodedUsdc.items[0].leg2.symbol).toBe("BTCUSDC");
  });
});
