import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import * as clientApi from "../api/client";
import type {
  InstrumentLookupResult,
  InstrumentSpreadComparison
} from "../api/types";
import {
  buildInstrumentSpreadTriageQuery,
  InstrumentLookupPage
} from "./InstrumentLookupPage";

function makeSpread(
  overrides: Partial<InstrumentSpreadComparison> = {}
): InstrumentSpreadComparison {
  return {
    id: "ff:binance:future:INITUSDT->bybit:future:INITUSDT",
    buy_exchange: "binance",
    buy_market_type: "future",
    buy_raw_symbol: "INITUSDT",
    buy_dex: null,
    buy_price_multiplier: 1,
    buy_contract_size_multiplier: 1,
    buy_bid: 0.1781,
    buy_ask: 0.1782,
    buy_volume_24h_usdt: 864_000_000,
    buy_funding_rate_pct: 0.005,
    buy_funding_interval_hours: 4,
    buy_timestamp: "2026-12-23T00:24:00Z",
    buy_data_source: "ws",
    buy_is_estimated: false,
    sell_exchange: "bybit",
    sell_market_type: "future",
    sell_raw_symbol: "INITUSDT",
    sell_dex: null,
    sell_price_multiplier: 1,
    sell_contract_size_multiplier: 1,
    sell_bid: 0.19383,
    sell_ask: 0.1939,
    sell_volume_24h_usdt: 234_000_000,
    sell_funding_rate_pct: -0.772454,
    sell_funding_interval_hours: 1,
    sell_timestamp: "2026-12-23T00:24:00Z",
    sell_data_source: "ws",
    sell_is_estimated: false,
    price_difference: 0.01563,
    executable_spread_pct: 8.403,
    close_spread_pct: 8.468,
    mid_spread_pct: 8.435,
    opportunity_type: "FF",
    astro_supported: true,
    astro_blocker: null,
    ...overrides
  };
}

function makeLookupResult(
  spreads: InstrumentSpreadComparison[]
): InstrumentLookupResult {
  return {
    query: "INIT",
    symbol: "INITUSDT",
    base: "INIT",
    quote: "USDT",
    observed_at: "2026-12-23T00:24:00Z",
    exchange_count: 2,
    market_count: 2,
    markets: [],
    astro_routes: [],
    route_errors: {},
    exchanges: [],
    spreads
  };
}

describe("buildInstrumentSpreadTriageQuery", () => {
  it("maps standard FF, SF, SS spreads accurately", () => {
    const ff = buildInstrumentSpreadTriageQuery("INITUSDT", makeSpread());
    expect(ff).toEqual({
      symbol: "INITUSDT",
      pair_type: "FF",
      buy_exchange: "binance",
      buy_market_type: "future",
      sell_exchange: "bybit",
      sell_market_type: "future",
      buy_raw_symbol: "INITUSDT",
      sell_raw_symbol: "INITUSDT",
      buy_hl_dex: null,
      sell_hl_dex: null,
      strategy_type: "SPREAD_REVERSION"
    });

    const sf = buildInstrumentSpreadTriageQuery(
      "INITUSDT",
      makeSpread({
        opportunity_type: "SF",
        buy_market_type: "spot",
        sell_market_type: "future"
      })
    );
    expect(sf.pair_type).toBe("SF");
    expect(sf.buy_market_type).toBe("spot");
    expect(sf.sell_market_type).toBe("future");

    const ss = buildInstrumentSpreadTriageQuery(
      "INITUSDT",
      makeSpread({
        opportunity_type: "SS",
        buy_market_type: "spot",
        sell_market_type: "spot"
      })
    );
    expect(ss.pair_type).toBe("SS");
  });

  it("maps reverse_sf (opportunity_type=null, future->spot) to SF while preserving leg market types", () => {
    const revSf = buildInstrumentSpreadTriageQuery(
      "INITUSDT",
      makeSpread({
        opportunity_type: null,
        buy_market_type: "future",
        sell_market_type: "spot"
      })
    );
    expect(revSf.pair_type).toBe("SF");
    expect(revSf.buy_market_type).toBe("future");
    expect(revSf.sell_market_type).toBe("spot");
  });

  it("preserves Hyperliquid DEX identifiers without leaking across DEXes", () => {
    const hlSpread = makeSpread({
      buy_exchange: "hyperliquid",
      buy_raw_symbol: "xyz:INIT",
      buy_dex: "xyz",
      sell_exchange: "bybit",
      sell_raw_symbol: "INITUSDT",
      sell_dex: null
    });
    const q = buildInstrumentSpreadTriageQuery("INITUSDT", hlSpread);
    expect(q.buy_hl_dex).toBe("xyz");
    expect(q.sell_hl_dex).toBeNull();
    expect(q.buy_raw_symbol).toBe("xyz:INIT");
  });
});

describe("InstrumentLookupPage triage jump", () => {
  beforeEach(() => {
    window.localStorage.clear();
    window.history.replaceState({}, "", "/?page=instrument-lookup&symbol=INIT");
  });

  afterEach(() => {
    vi.restoreAllMocks();
  });

  it("jumps from a spread row to TriagePage with exact URL params and taoli1:navigate event", async () => {
    const ffSpread = makeSpread();
    const blockedSpread = makeSpread({
      id: "ff:aster:future:INITUSDT->bybit:future:INITUSDT",
      buy_exchange: "aster",
      buy_raw_symbol: "INITUSDT",
      astro_supported: false,
      astro_blocker: "Aster 仅支持 GC 建卡"
    });
    const hlSpread = makeSpread({
      id: "ff:hyperliquid:future:xyz:INIT->bybit:future:INITUSDT",
      buy_exchange: "hyperliquid",
      buy_raw_symbol: "xyz:INIT",
      buy_dex: "xyz"
    });

    vi.spyOn(clientApi, "lookupInstrument").mockResolvedValue(
      makeLookupResult([ffSpread, blockedSpread, hlSpread])
    );
    vi.spyOn(clientApi, "getTradeAvailability").mockResolvedValue({
      query: "INITUSDT",
      observed_at: "2026-12-23T00:24:00Z",
      source: "mock",
      markets: [],
      index_compositions: [],
      coverage: [],
      errors: {},
      limitations: []
    });
    vi.spyOn(clientApi, "listTradeAvailabilityWatches").mockResolvedValue([]);
    vi.spyOn(clientApi, "getInstrumentStatistics").mockResolvedValue({
      symbol: "INITUSDT",
      observed_at: "2026-12-23T00:24:00Z",
      markets: {},
      spreads: {}
    });
    vi.spyOn(clientApi, "getInstrumentMarketCap").mockResolvedValue({
      base: "INIT",
      status: "unavailable",
      candidates: [],
      selected_id: null,
      market_cap_usd: null,
      updated_at: null,
      source: "mock"
    });

    const navigateSpy = vi.fn();
    window.addEventListener("taoli1:navigate", navigateSpy);

    try {
      render(<InstrumentLookupPage />);

      const bnTriageBtn = await screen.findByTestId(
        `instrument-spread-triage-${ffSpread.id}`
      );
      expect((bnTriageBtn as HTMLButtonElement).disabled).toBe(false);
      fireEvent.click(bnTriageBtn);

      await waitFor(() => {
        expect(navigateSpy).toHaveBeenCalledTimes(1);
      });
      const params = new URLSearchParams(window.location.search);
      expect(params.get("page")).toBe("triage");
      expect(params.get("symbol")).toBe("INITUSDT");
      expect(params.get("pair_type")).toBe("FF");
      expect(params.get("buy_exchange")).toBe("binance");
      expect(params.get("buy_market_type")).toBe("future");
      expect(params.get("sell_exchange")).toBe("bybit");
      expect(params.get("sell_market_type")).toBe("future");
      expect(params.get("buy_raw_symbol")).toBe("INITUSDT");
      expect(params.get("sell_raw_symbol")).toBe("INITUSDT");
      expect(params.get("strategy_type")).toBe("SPREAD_REVERSION");
      expect(params.get("buy_hl_dex")).toBeNull();

      // Even when astro_blocker is present, jumping to TriagePage remains enabled
      const asterTriageBtn = screen.getByTestId(
        `instrument-spread-triage-${blockedSpread.id}`
      );
      expect((asterTriageBtn as HTMLButtonElement).disabled).toBe(false);

      // Hyperliquid HIP-3 DEX row forwards buy_hl_dex
      const hlTriageBtn = screen.getByTestId(
        `instrument-spread-triage-${hlSpread.id}`
      );
      fireEvent.click(hlTriageBtn);
      await waitFor(() => {
        expect(navigateSpy).toHaveBeenCalledTimes(2);
      });
      const hlParams = new URLSearchParams(window.location.search);
      expect(hlParams.get("buy_exchange")).toBe("hyperliquid");
      expect(hlParams.get("buy_raw_symbol")).toBe("xyz:INIT");
      expect(hlParams.get("buy_hl_dex")).toBe("xyz");
    } finally {
      window.removeEventListener("taoli1:navigate", navigateSpy);
    }
  });
});
