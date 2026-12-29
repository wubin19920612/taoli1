import { describe, expect, it } from "vitest";
import type { TriageMuteItem } from "../api/triage";
import { matchMuteForSpreadRow } from "./triageMutes";

function makeRouteMute(overrides: Partial<TriageMuteItem>): TriageMuteItem {
  return {
    symbol: "BTWUSDT",
    exchange: null,
    buy_exchange: "gate",
    sell_exchange: "bybit",
    both_directions: false,
    permanent: false,
    scope: "route",
    until: "2026-12-30T10:00:00Z",
    note: "",
    created_at: "2026-12-29T10:00:00Z",
    ...overrides
  };
}

describe("triageMutes unidirectional route matching and arrow label (#T064)", () => {
  it("matches forward direction only and renders single-direction arrow -> with label", () => {
    const mute = makeRouteMute({ both_directions: false });
    const hitFwd = matchMuteForSpreadRow({
      symbol: "BTWUSDT",
      buyExchange: "gate",
      sellExchange: "bybit",
      mutes: [mute]
    });
    expect(hitFwd).not.toBeNull();
    expect(hitFwd?.label).toBe("路线屏蔽 gate→bybit（单向）");

    const hitRev = matchMuteForSpreadRow({
      symbol: "BTWUSDT",
      buyExchange: "bybit",
      sellExchange: "gate",
      mutes: [mute]
    });
    expect(hitRev).toBeNull();

    const hitOther = matchMuteForSpreadRow({
      symbol: "BTWUSDT",
      buyExchange: "gate",
      sellExchange: "okx",
      mutes: [mute]
    });
    expect(hitOther).toBeNull();
  });

  it("renders bidirectional arrow <-> for legacy both_directions=true route mutes", () => {
    const mute = makeRouteMute({ both_directions: true });
    const hitRev = matchMuteForSpreadRow({
      symbol: "BTWUSDT",
      buyExchange: "bybit",
      sellExchange: "gate",
      mutes: [mute]
    });
    expect(hitRev).not.toBeNull();
    expect(hitRev?.label).toBe("路线屏蔽 gate↔bybit");
  });

  it("isolates Hyperliquid sub-DEX unidirectional mutes", () => {
    const mute = makeRouteMute({
      symbol: "OAIUSDT",
      buy_exchange: "gate",
      sell_exchange: "hyperliquid:io",
      both_directions: false
    });
    expect(
      matchMuteForSpreadRow({
        symbol: "OAIUSDT",
        buyExchange: "gate",
        sellExchange: "hyperliquid",
        sellDex: "io",
        mutes: [mute]
      })?.label
    ).toBe("路线屏蔽 gate→hl:io（单向）");
    expect(
      matchMuteForSpreadRow({
        symbol: "OAIUSDT",
        buyExchange: "gate",
        sellExchange: "hyperliquid",
        sellDex: "xyz",
        mutes: [mute]
      })
    ).toBeNull();
    expect(
      matchMuteForSpreadRow({
        symbol: "OAIUSDT",
        buyExchange: "hyperliquid",
        buyDex: "io",
        sellExchange: "gate",
        mutes: [mute]
      })
    ).toBeNull();
  });
});
