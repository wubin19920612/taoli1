import { describe, expect, it } from "vitest";
import type { HuiceV23AddedRow, HuiceV23BlockedRow, HuiceV23MatchedRow, HuiceV23ShadowComparison, TriageSignalItem } from "../api/triage";
import { buildUnifiedActionableEntries } from "./triageUnifiedQueue";

function makeSignal(id: string, symbol: string, buyEx: string, sellEx: string, score: number, openPct: number): TriageSignalItem {
  return {
    signal_id: id,
    signal_key: `${symbol}:${buyEx}->${sellEx}`,
    route_key: `${symbol}|${buyEx}|future||${sellEx}|future|`,
    strategy_type: "SPREAD_REVERSION",
    symbol,
    pair_type: "FF",
    route: {
      symbol,
      pair_type: "FF",
      buy_exchange: buyEx,
      buy_market_type: "future",
      sell_exchange: sellEx,
      sell_market_type: "future"
    },
    metrics: { open_spread_pct: openPct, close_spread_pct: openPct + 0.1 },
    red_flags: [],
    score,
    expires_at_ms: 0,
    created_at_ms: 1000
  };
}

describe("triageUnifiedQueue (#T056)", () => {
  it("deduplicates both_matched, includes only S/J from v23_only_added, excludes O, and sorts 3 tiers", () => {
    const sigBoth = makeSignal("sig-both", "BTWUSDT", "gate", "bybit", 70, 1.42);
    const sigLegacy = makeSignal("sig-old", "RUNEUSDT", "binance", "hyperliquid", 60, 1.16);
    const matchedRow: HuiceV23MatchedRow = {
      comparison_type: "both_matched",
      route_key: sigBoth.route_key!,
      symbol: "BTWUSDT",
      pair_type: "FF",
      route: { ...sigBoth.route },
      legacy: {
        engine_version: "legacy",
        params_hash: "h1",
        legacy_queue: "actionable",
        tier: "S",
        strategy_type: "SPREAD_REVERSION",
        trigger_mode: "MODE1",
        v_star: 1.0,
        h_star: "4h",
        open_spread_pct: 1.42,
        score: 70,
        exec_mode: "MT_BUY",
        leverage: 2,
        tranches: 1
      },
      v23: {
        engine_version: "v2.3",
        params_hash: "v23h",
        tier: "S",
        v_star: 1.31,
        rejects: []
      },
      deltas: {
        v_star_delta_pct: 0.31,
        exec_mode_changed: false,
        horizon_changed: false,
        leverage_changed: false
      }
    };
    const blockedRow: HuiceV23BlockedRow = {
      comparison_type: "legacy_only_blocked",
      route_key: sigLegacy.route_key!,
      symbol: "RUNEUSDT",
      pair_type: "FF",
      route: { ...sigLegacy.route },
      legacy: {
        engine_version: "legacy",
        params_hash: "h1",
        legacy_queue: "actionable",
        tier: "J",
        strategy_type: "SPREAD_REVERSION",
        trigger_mode: "MODE1",
        v_star: 0.55,
        h_star: "4h",
        open_spread_pct: 1.16,
        score: 60,
        exec_mode: "MT_BUY",
        leverage: 2,
        tranches: 1
      },
      v23: {
        engine_version: "v2.3",
        params_hash: "v23h",
        tier: "O",
        v_star: 0.2,
        rejects: [{ code: "V23_VSTAR_LOW", label: "V*不足", detail: "低" }]
      },
      reject_codes: ["V23_VSTAR_LOW"],
      reject_badges: ["V*不足"]
    };
    const addedDup: HuiceV23AddedRow = {
      comparison_type: "v23_only_added",
      shadow_badge: "[v2.3 新增]",
      route_key: sigBoth.route_key!,
      symbol: "BTWUSDT",
      pair_type: "FF",
      route: { ...sigBoth.route },
      v23: { engine_version: "v2.3", params_hash: "v23h", tier: "S", v_star: 1.31, rejects: [] }
    };
    const addedS: HuiceV23AddedRow = {
      comparison_type: "v23_only_added",
      shadow_badge: "[v2.3 新增]",
      route_key: "RESOLVUSDT|binance|future||bybit|future|",
      symbol: "RESOLVUSDT",
      pair_type: "FF",
      route: {
        symbol: "RESOLVUSDT",
        pair_type: "FF",
        buy_exchange: "binance",
        buy_market_type: "future",
        sell_exchange: "bybit",
        sell_market_type: "future"
      },
      v23: {
        engine_version: "v2.3",
        params_hash: "v23h",
        tier: "S",
        sub_track: "CROSS_USDC_ZERO_FX",
        v_star: 1.08,
        open_spread_pct: 1.18,
        close_spread_pct: 1.22,
        buy_premium_pct: -0.1,
        sell_premium_pct: 0.2,
        buy_funding_rate_pct: 0.01,
        sell_funding_rate_pct: 0.09,
        buy_funding_interval_hours: 4,
        sell_funding_interval_hours: 1,
        rejects: []
      }
    };
    const addedJ: HuiceV23AddedRow = {
      comparison_type: "v23_only_added",
      shadow_badge: "[v2.3 新增]",
      route_key: "IPUSDT|lighter|future||okx|future|",
      symbol: "IPUSDT",
      pair_type: "FF",
      route: {
        symbol: "IPUSDT",
        pair_type: "FF",
        buy_exchange: "lighter",
        buy_market_type: "future",
        sell_exchange: "okx",
        sell_market_type: "future"
      },
      v23: {
        engine_version: "v2.3",
        params_hash: "v23h",
        tier: "J",
        sub_track: "DEX_ZERO_FEE_PULSE",
        v_star: 0.86,
        rejects: []
      }
    };
    const addedO: HuiceV23AddedRow = {
      comparison_type: "v23_only_added",
      shadow_badge: "[v2.3 新增]",
      route_key: "THINUSDT|gate|future||bybit|future|",
      symbol: "THINUSDT",
      pair_type: "FF",
      route: {
        symbol: "THINUSDT",
        pair_type: "FF",
        buy_exchange: "gate",
        buy_market_type: "future",
        sell_exchange: "bybit",
        sell_market_type: "future"
      },
      v23: { engine_version: "v2.3", params_hash: "v23h", tier: "O", v_star: 0.6, rejects: [] }
    };

    const shadow: HuiceV23ShadowComparison = {
      enabled: true,
      mode: "shadow",
      summary: {} as HuiceV23ShadowComparison["summary"],
      legacy_only_blocked: [blockedRow],
      both_matched: [matchedRow],
      v23_only_added: [addedDup, addedO, addedJ, addedS]
    };

    const res = buildUnifiedActionableEntries({
      actionable: [sigLegacy, sigBoth],
      huiceShadow: shadow,
      resolveShadow: (p) => ({
        matched: p.exactKey === matchedRow.route_key ? matchedRow : null,
        blocked: p.exactKey === blockedRow.route_key ? blockedRow : null,
        added: null
      }),
      getRouteKey: (s) => s.route_key!,
      pinnedKeys: new Set([addedS.route_key]),
      hideLegacyOnly: true,
      generatedAtMs: 5000
    });

    expect(res.entries.map((e) => `${e.source}:${e.signal.symbol}`)).toEqual([
      "both:BTWUSDT",
      "v23_added:RESOLVUSDT",
      "v23_added:IPUSDT",
      "legacy_only:RUNEUSDT"
    ]);
    expect(res.counts).toEqual({
      all: 4,
      allVisible: 3,
      both: 1,
      v23Added: 2,
      legacyOnly: 1,
      legacyPlain: 0
    });
    const synth = res.entries[1].signal;
    expect(synth.signal_id.startsWith("v23:")).toBe(true);
    expect(synth.pinned).toBe(true);
    expect(synth.metrics.buy_funding_interval_hours).toBe(4);
    expect(synth.metrics.sell_funding_interval_hours).toBe(1);
    expect(synth.metrics.funding_diff_pct).toBeCloseTo(0.08, 6);
  });

  it("deduplicates legacy signal matched via added fallback so no duplicate cards render", () => {
    const legacy = makeSignal("sig-old-no-raw", "FOOUSDT", "gate", "bybit", 65, 1.2);
    const addedFallback: HuiceV23AddedRow = {
      comparison_type: "v23_only_added",
      shadow_badge: "[v2.3 新增]",
      route_key: "FOOUSDT|gate|future|FOO_USDT|bybit|future|FOOUSDT",
      symbol: "FOOUSDT",
      pair_type: "FF",
      route: { ...legacy.route, buy_raw_symbol: "FOO_USDT", sell_raw_symbol: "FOOUSDT" },
      v23: { engine_version: "v2.3", params_hash: "v23h", tier: "S", v_star: 1.0, rejects: [] }
    };
    const res = buildUnifiedActionableEntries({
      actionable: [legacy],
      huiceShadow: {
        enabled: true,
        mode: "shadow",
        summary: {} as HuiceV23ShadowComparison["summary"],
        legacy_only_blocked: [],
        both_matched: [],
        v23_only_added: [addedFallback]
      },
      resolveShadow: () => ({ matched: null, blocked: null, added: addedFallback }),
      getRouteKey: (s) => s.route_key!,
      pinnedKeys: new Set(),
      hideLegacyOnly: false,
      generatedAtMs: 5000
    });
    expect(res.entries).toHaveLength(1);
    expect(res.entries[0].source).toBe("both");
    expect(res.counts.v23Added).toBe(0);
    expect(res.counts.both).toBe(1);
  });
});
