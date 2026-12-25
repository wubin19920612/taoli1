import { describe, expect, it } from "vitest";
import type { WebAstroCard } from "../../api/astroCards";
import {
  buildAstroSymbolGroups,
  extractCardBaseTokens,
  normalizeSymbolBaseToken,
} from "./astroSymbolGroups";

function mkCard(overrides: Partial<WebAstroCard>): WebAstroCard {
  return {
    id: overrides.id ?? "c1",
    name: overrides.name ?? "BTC",
    type: overrides.type ?? "FR",
    route_variant: "gc",
    buy_ex: "gc-okx",
    sell_ex: "bitget",
    venue_a: "gc-okx",
    venue_b: "bitget",
    symbol_a: null,
    symbol_b: null,
    raw_symbol_a: null,
    raw_symbol_b: null,
    dex_a: null,
    dex_b: null,
    status: false,
    disable_open: true,
    disable_close: false,
    state: "paused",
    holding: false,
    leg_imbalance: false,
    notional_usdt: 0,
    upstream_order: overrides.upstream_order ?? 0,
    created_at_ms: overrides.created_at_ms ?? null,
    last_touched_at_ms: overrides.last_touched_at_ms ?? null,
    last_touch_kind: overrides.last_touch_kind ?? null,
    sort_created_key_ms: overrides.sort_created_key_ms ?? null,
    ...overrides,
  } as WebAstroCard;
}

describe("astroSymbolGroups (#T034 Union-Find 异名自动归并)", () => {
  it("规范化剥离计价后缀、HL DEX 前缀与 1000x 倍率前缀，保留 1INCH", () => {
    expect(normalizeSymbolBaseToken("xyz:BTC-USDT-SWAP")).toBe("BTC");
    expect(normalizeSymbolBaseToken("1000PEPEUSDT")).toBe("PEPE");
    expect(normalizeSymbolBaseToken("1INCHUSDT")).toBe("1INCH");
    expect(normalizeSymbolBaseToken("CRVUSD-USDT-SWAP")).toBe("CRVUSD");
    expect(normalizeSymbolBaseToken("PYUSDUSDT")).toBe("PYUSD");
    expect(normalizeSymbolBaseToken("USDT")).toBe("");
    expect(extractCardBaseTokens(mkCard({ name: "SMSN-SAMSUNG" }))).toEqual(["SMSN", "SAMSUNG"]);
  });

  it("自动将 SMSN-SAMSUNG + SAMSUNG-SAMSUNG 与 OAI-OPENAI + OPENAI-OAI + OPENAI 归并", () => {
    const cards = [
      mkCard({ id: "s1", name: "SMSN-SAMSUNG", last_touched_at_ms: 1000, upstream_order: 2 }),
      mkCard({ id: "s2", name: "SMSN-SAMSUNG", last_touched_at_ms: 2000, upstream_order: 1 }),
      mkCard({ id: "s3", name: "SAMSUNG-SAMSUNG", last_touched_at_ms: 3000, upstream_order: 0 }),
      mkCard({ id: "s4", name: "SAMSUNG", last_touched_at_ms: 500, upstream_order: 3 }),
      mkCard({ id: "o1", name: "OAI-OPENAI", last_touched_at_ms: 100, upstream_order: 4 }),
      mkCard({ id: "o2", name: "OPENAI-OAI", last_touched_at_ms: 150, upstream_order: 5 }),
      mkCard({ id: "o3", name: "OPENAI", last_touched_at_ms: 90, upstream_order: 6, holding: true, status: true }),
      mkCard({ id: "b1", name: "BTW", last_touched_at_ms: 9000, upstream_order: 7, status: true }),
    ];

    const res = buildAstroSymbolGroups(cards);
    expect(res.groups.map((g) => g.label)).toEqual(["BTW", "SAMSUNG", "OPENAI"]);
    const samsung = res.groups[1];
    expect(samsung.totalCount).toBe(4);
    expect(samsung.aliasSummary).toContain("SMSN-SAMSUNG(2)");
    expect(samsung.aliasSummary).toContain("SAMSUNG(2)");
    expect(samsung.holdingCount).toBe(0);
    expect(samsung.liveCount).toBe(0);

    const openai = res.groups[2];
    expect(openai.totalCount).toBe(3);
    expect(openai.holdingCount).toBe(1);
    expect(res.groups[0].liveCount).toBe(1);

    // SMSN-SAMSUNG 与 SAMSUNG 共享同一 group key
    expect(res.cardGroupKeyByIndex[0]).toBe(res.cardGroupKeyByIndex[2]);
    expect(res.cardGroupKeyByIndex[4]).toBe(res.cardGroupKeyByIndex[6]);
  });

  it("按 last_touched_at_ms 降序 + upstream_order 升序排最左，并统计动态 visibleCount", () => {
    const cards = [
      mkCard({ id: "1", name: "OLD", last_touched_at_ms: 1000, upstream_order: 0 }),
      mkCard({ id: "2", name: "HOT", last_touched_at_ms: 5000, upstream_order: 5 }),
      mkCard({ id: "3", name: "TIE_B", last_touched_at_ms: null, upstream_order: 3 }),
      mkCard({ id: "4", name: "TIE_A", last_touched_at_ms: null, upstream_order: 1 }),
    ];
    const res = buildAstroSymbolGroups(cards, [true, false, true, true]);
    expect(res.groups.map((g) => g.label)).toEqual(["HOT", "OLD", "TIE_A", "TIE_B"]);
    expect(res.groups[0].visibleCount).toBe(0);
    expect(res.groups[1].visibleCount).toBe(1);
  });
});
