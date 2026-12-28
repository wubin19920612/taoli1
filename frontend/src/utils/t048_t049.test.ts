import { describe, expect, it } from "vitest";

import type { TriageMuteItem } from "../api/triage";
import {
  expandAliasSearchTerms,
  formatAliasOriginalBadge,
  matchesWithAliasGroups
} from "./symbolAliases";
import {
  effectiveLegHlDex,
  exchangeRuleMatches,
  formatVenueKey,
  formatVenueShort,
  matchMuteForSpreadRow,
  relevantMutesForSymbol
} from "./triageMutes";

const GROUPS = [
  ["OAIUSDT", "OPENAIUSDT"],
  ["SKHXUSDT", "SKHYNIXUSDT"],
  ["MYCANONUSDT", "MYRAWUSDT"]
];

describe("symbolAliases utils (#T048)", () => {
  it("expands exact alias tokens bidirectionally without collapsing unrelated symbols", () => {
    expect(expandAliasSearchTerms("oai", GROUPS)).toEqual(expect.arrayContaining(["OAI", "OPENAI"]));
    expect(expandAliasSearchTerms("OPENAI", GROUPS)).toEqual(expect.arrayContaining(["OPENAI", "OAI"]));
    expect(expandAliasSearchTerms("myraw", GROUPS)).toEqual(expect.arrayContaining(["MYRAW", "MYCANON"]));
    expect(matchesWithAliasGroups(["OPENAIUSDT", "gate", "hl:io"], "oai", GROUPS)).toBe(true);
    expect(matchesWithAliasGroups(["io:OAI", "hyperliquid:io"], "openai", GROUPS)).toBe(true);
    expect(matchesWithAliasGroups(["XAUUSDT"], "CL", GROUPS)).toBe(false);
    // 半截前缀不得误展开别名
    expect(expandAliasSearchTerms("O", GROUPS)).toEqual(["O"]);
  });

  it("formats compact alias original badge only when ticker differs", () => {
    expect(formatAliasOriginalBadge("OAIUSDT", "OPENAIUSDT")).toBe("别名 OAI");
    expect(formatAliasOriginalBadge("OPENAIUSDT", "OPENAIUSDT")).toBeNull();
    expect(formatAliasOriginalBadge(null, "OPENAIUSDT")).toBeNull();
  });
});

describe("triageMutes utils (#T049)", () => {
  const symXyzMute: TriageMuteItem = {
    symbol: "OPENAIUSDT",
    exchange: null,
    buy_exchange: "hyperliquid:xyz",
    sell_exchange: "*",
    both_directions: true,
    permanent: true,
    scope: "exchange_symbol",
    until: null,
    note: "",
    created_at: "2026-12-28T00:00:00Z"
  };
  const globalLighter: TriageMuteItem = {
    symbol: "*",
    exchange: "lighter",
    buy_exchange: "lighter",
    sell_exchange: "*",
    both_directions: true,
    permanent: true,
    scope: "exchange",
    until: null,
    note: "",
    created_at: ""
  };

  it("handles HL sub-DEX matching without cross-DEX spillover", () => {
    expect(effectiveLegHlDex("hyperliquid", null, "xyz:OPENAI")).toBe("xyz");
    expect(effectiveLegHlDex("hyperliquid", null, "OPENAI")).toBe("main");
    expect(formatVenueKey("hyperliquid", "xyz")).toBe("hyperliquid:xyz");
    expect(formatVenueShort("hyperliquid:xyz")).toBe("hl:xyz");
    expect(formatVenueShort("hyperliquid")).toBe("hyperliquid");

    expect(exchangeRuleMatches("hyperliquid:xyz", "hyperliquid", "xyz")).toBe(true);
    expect(exchangeRuleMatches("hyperliquid:xyz", "hyperliquid", "io")).toBe(false);
    expect(exchangeRuleMatches("hyperliquid", "hyperliquid", "io")).toBe(true);

    // 针对 OPENAI 屏蔽 hl:xyz：只挡 hl:xyz，保留 hl:io，且不影响 NVDA
    expect(
      matchMuteForSpreadRow({
        symbol: "OAIUSDT",
        buyExchange: "gate",
        sellExchange: "hyperliquid",
        sellDex: "xyz",
        sellRawSymbol: "xyz:OPENAI",
        mutes: [symXyzMute, globalLighter],
        aliasGroups: GROUPS
      })?.label
    ).toBe("本币屏蔽 hl:xyz");
    expect(
      matchMuteForSpreadRow({
        symbol: "OPENAIUSDT",
        buyExchange: "gate",
        sellExchange: "hyperliquid",
        sellDex: "io",
        sellRawSymbol: "io:OAI",
        mutes: [symXyzMute, globalLighter],
        aliasGroups: GROUPS
      })
    ).toBeNull();
    expect(
      matchMuteForSpreadRow({
        symbol: "NVDAUSDT",
        buyExchange: "gate",
        sellExchange: "hyperliquid",
        sellDex: "xyz",
        sellRawSymbol: "xyz:NVDA",
        mutes: [symXyzMute, globalLighter],
        aliasGroups: GROUPS
      })
    ).toBeNull();
    // 全局 lighter 屏蔽所有币
    expect(
      matchMuteForSpreadRow({
        symbol: "NVDAUSDT",
        buyExchange: "gate",
        sellExchange: "lighter",
        mutes: [symXyzMute, globalLighter],
        aliasGroups: GROUPS
      })?.label
    ).toBe("全局屏蔽 lighter");

    const chips = relevantMutesForSymbol("OPENAIUSDT", [symXyzMute, globalLighter], GROUPS);
    expect(chips.symbolMutes).toHaveLength(1);
    expect(chips.globalMutes).toHaveLength(1);
    // 无对应 venue 别名证据时，不应把异名 mute 跨所误挂到另一标的
    const isolatedChips = relevantMutesForSymbol("OAIUSDT", [symXyzMute, globalLighter], GROUPS);
    expect(isolatedChips.symbolMutes).toHaveLength(0);
  });

  it("preserves valid coin names ending in quote tokens and keeps xyz:ANT unstripped plus prevents cross-exchange alias bleed", async () => {
    const { normalizeMuteSymbolClient } = await import("./triageMutes");
    expect(normalizeMuteSymbolClient("WEETH")).toBe("WEETHUSDT");
    expect(normalizeMuteSymbolClient("STETH")).toBe("STETHUSDT");
    expect(normalizeMuteSymbolClient("WBTC")).toBe("WBTCUSDT");
    expect(normalizeMuteSymbolClient("BNSOL")).toBe("BNSOLUSDT");
    expect(normalizeMuteSymbolClient("HYUNDAI")).toBe("HYUNDAIUSDT");
    expect(normalizeMuteSymbolClient("PYUSD")).toBe("PYUSDUSDT");
    expect(normalizeMuteSymbolClient("BTC-USDC")).toBe("");
    expect(normalizeMuteSymbolClient("ETH/USD")).toBe("");
    expect(normalizeMuteSymbolClient("xyz:ANT")).toBe("XYZ:ANT");

    const bybitEdgexMute: TriageMuteItem = {
      symbol: "EDGEXUSDT",
      exchange: null,
      buy_exchange: "bybit",
      sell_exchange: "*",
      both_directions: true,
      permanent: true,
      scope: "exchange_symbol",
      until: null,
      note: "",
      created_at: ""
    };
    expect(
      matchMuteForSpreadRow({
        symbol: "EDGEUSDT",
        buyExchange: "gate",
        buyRawSymbol: "EDGEX_USDT",
        buyAliasOriginalSymbol: "EDGEXUSDT",
        sellExchange: "bybit",
        sellRawSymbol: "EDGEUSDT",
        mutes: [bybitEdgexMute],
        aliasGroups: [["EDGEUSDT", "EDGEXUSDT"]]
      })
    ).toBeNull();
  });
});
