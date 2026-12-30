import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import * as clientApi from "../api/client";
import * as triageApi from "../api/triage";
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
  const spies: Array<{ mockRestore: () => void }> = [];
  const spy = <T extends object, K extends keyof T>(target: T, key: K) => {
    const s = vi.spyOn(target, key as never);
    spies.push(s);
    return s;
  };

  beforeEach(() => {
    window.localStorage.clear();
    window.history.replaceState({}, "", "/?page=instrument-lookup&symbol=INIT");
  });

  afterEach(() => {
    while (spies.length > 0) {
      spies.pop()!.mockRestore();
    }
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

    spy(clientApi, "lookupInstrument").mockResolvedValue(
      makeLookupResult([ffSpread, blockedSpread, hlSpread])
    );
    spy(clientApi, "getTradeAvailability").mockResolvedValue({
      query: "INITUSDT",
      observed_at: "2026-12-23T00:24:00Z",
      source: "mock",
      markets: [],
      index_compositions: [],
      coverage: [],
      errors: {},
      limitations: []
    });
    spy(clientApi, "listTradeAvailabilityWatches").mockResolvedValue([]);
    spy(clientApi, "getInstrumentStatistics").mockResolvedValue({
      symbol: "INITUSDT",
      observed_at: "2026-12-23T00:24:00Z",
      markets: {},
      spreads: {}
    });
    spy(clientApi, "getInstrumentMarketCap").mockResolvedValue({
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

  it("merges alias badge (#T048) and supports sub-DEX cloud mute bar, show-muted toggle & quick unmute (#T049)", async () => {
    window.history.replaceState({}, "", "/?page=instrument-lookup&symbol=OPENAI");
    const gateIo = makeSpread({
      id: "ff:gate:future:OPENAI_USDT->hyperliquid:future:io:OAI",
      buy_exchange: "gate",
      buy_raw_symbol: "OPENAI_USDT",
      sell_exchange: "hyperliquid",
      sell_raw_symbol: "io:OAI",
      sell_dex: "io"
    });
    const gateXyz = makeSpread({
      id: "ff:gate:future:OPENAI_USDT->hyperliquid:future:xyz:OPENAI",
      buy_exchange: "gate",
      buy_raw_symbol: "OPENAI_USDT",
      sell_exchange: "hyperliquid",
      sell_raw_symbol: "xyz:OPENAI",
      sell_dex: "xyz"
    });
    const gateLighter = makeSpread({
      id: "ff:gate:future:OPENAI_USDT->lighter:future:OPENAI",
      buy_exchange: "gate",
      buy_raw_symbol: "OPENAI_USDT",
      sell_exchange: "lighter",
      sell_raw_symbol: "OPENAI",
      sell_dex: null
    });
    spy(clientApi, "lookupInstrument").mockResolvedValue({
      ...makeLookupResult([gateIo, gateXyz, gateLighter]),
      query: "OPENAI",
      symbol: "OPENAIUSDT",
      base: "OPENAI",
      symbol_alias_groups: [["OAIUSDT", "OPENAIUSDT"]],
      markets: [
        {
          symbol: "OPENAIUSDT",
          base: "OPENAI",
          quote: "USDT",
          exchange: "hyperliquid",
          market_type: "future",
          bid: 1590,
          ask: 1591,
          timestamp: "2026-12-28T00:00:00Z",
          raw_symbol: "io:OAI",
          dex: "io",
          symbol_alias_original_symbol: "OAIUSDT",
          symbol_alias_price_multiplier: 1,
          data_status: "live",
          age_seconds: 1,
          stale_after_seconds: 30,
          error: null
        }
      ]
    });
    spy(clientApi, "getTradeAvailability").mockResolvedValue({
      query: "OPENAIUSDT",
      observed_at: "2026-12-28T00:00:00Z",
      source: "mock",
      markets: [],
      index_compositions: [],
      coverage: [],
      errors: {},
      limitations: []
    });
    spy(clientApi, "listTradeAvailabilityWatches").mockResolvedValue([]);
    spy(clientApi, "getInstrumentStatistics").mockResolvedValue({
      symbol: "OPENAIUSDT",
      observed_at: "2026-12-28T00:00:00Z",
      markets: {},
      spreads: {}
    });
    spy(clientApi, "getInstrumentMarketCap").mockResolvedValue({
      base: "OPENAI",
      status: "unavailable",
      candidates: [],
      selected_id: null,
      market_cap_usd: null,
      updated_at: null,
      source: "mock"
    });
    const symXyzMute: triageApi.TriageMuteItem = {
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
    const globalLighter: triageApi.TriageMuteItem = {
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
    spy(triageApi, "listTriageMutes").mockResolvedValue({
      items: [symXyzMute, globalLighter],
      muted_exchanges: ["lighter"],
      total: 2,
      permanent_count: 2
    });
    const removeSpy = spy(triageApi, "removeTriageMute").mockResolvedValue({
      ok: true,
      removed: true,
      symbol: "OPENAIUSDT",
      exchange: null,
      buy_exchange: "hyperliquid:xyz",
      sell_exchange: "*",
      items: [globalLighter]
    });
    const muteSpy = spy(triageApi, "muteTriageRoute").mockResolvedValue({
      ok: true,
      symbol: "OPENAIUSDT",
      exchange: null,
      buy_exchange: "hyperliquid:io",
      sell_exchange: "*",
      permanent: true,
      scope: "exchange_symbol",
      expires_at: null,
      dismissed_signals: 1,
      items: [globalLighter, { ...symXyzMute, buy_exchange: "hyperliquid:io" }]
    });

    render(<InstrumentLookupPage />);

    expect((await screen.findByTestId("instrument-alias-strip")).textContent).toContain("hl:io OAI (1:1)");
    expect((await screen.findAllByTestId("instrument-alias-badge")).some((el) => el.textContent?.includes("别名 OAI"))).toBe(true);

    // 默认隐藏已屏蔽的两行（hl:xyz 与 lighter），仅保留 hl:io
    expect(await screen.findByTestId(`instrument-spread-triage-${gateIo.id}`)).toBeTruthy();
    expect(screen.queryByTestId(`instrument-spread-triage-${gateXyz.id}`)).toBeNull();
    expect(screen.queryByTestId(`instrument-spread-triage-${gateLighter.id}`)).toBeNull();
    expect(screen.getByTestId("instrument-show-muted-toggle").closest("label")?.textContent).toContain("临时看已屏蔽 (2)");

    // 勾选「临时看已屏蔽 (2)」→ 灰显虚线展示两行与内联标签
    fireEvent.click(screen.getByTestId("instrument-show-muted-toggle"));
    expect(await screen.findByTestId(`instrument-spread-triage-${gateXyz.id}`)).toBeTruthy();
    expect(screen.getByTestId(`instrument-spread-triage-${gateLighter.id}`)).toBeTruthy();
    expect(document.querySelectorAll(".instrument-spread-row-muted").length).toBe(2);

    // 点胶囊 × 一键解除本币 hl:xyz
    fireEvent.click(screen.getByTestId("instrument-mute-chip-OPENAIUSDT|hyperliquid:xyz|*"));
    await waitFor(() => {
      expect(removeSpy).toHaveBeenCalledWith({
        symbol: "OPENAIUSDT",
        buy_exchange: "hyperliquid:xyz",
        sell_exchange: "*"
      });
    });

    // 点行右侧「屏蔽」→ 选择「仅本币屏蔽 hl:io」
    fireEvent.click(screen.getByTestId(`instrument-spread-mute-${gateIo.id}`));
    fireEvent.click(await screen.findByRole("button", { name: "仅本币屏蔽 hl:io" }));
    await waitFor(() => {
      expect(muteSpy).toHaveBeenCalledWith(
        expect.objectContaining({
          symbol: "OPENAIUSDT",
          exchange: "hyperliquid:io",
          permanent: true,
          duration_hours: null
        })
      );
    });
  });

  it("launches lookup/trade-status/watches/statistics in parallel and unlocks query button before trade-status resolves", async () => {
    window.history.replaceState({}, "", "/?page=instruments&symbol=OPENAIUSDT");
    const callOrder: string[] = [];
    let resolveTrade!: (val: Awaited<ReturnType<typeof clientApi.getTradeAvailability>>) => void;
    let resolveStats!: (val: Awaited<ReturnType<typeof clientApi.getInstrumentStatistics>>) => void;

    const spread = makeSpread({
      id: "ff:binance:future:OPENAIUSDT->bybit:future:OPENAIUSDT",
      buy_raw_symbol: "OPENAIUSDT",
      sell_raw_symbol: "OPENAIUSDT"
    });
    vi.spyOn(clientApi, "lookupInstrument").mockImplementation(async () => {
      callOrder.push("lookup");
      return {
        ...makeLookupResult([spread]),
        query: "OPENAIUSDT",
        symbol: "OPENAIUSDT",
        base: "OPENAI"
      };
    });
    vi.spyOn(clientApi, "getTradeAvailability").mockImplementation(() => {
      callOrder.push("trade-status");
      return new Promise((resolve) => { resolveTrade = resolve; });
    });
    vi.spyOn(clientApi, "listTradeAvailabilityWatches").mockImplementation(async () => {
      callOrder.push("watches");
      return [];
    });
    vi.spyOn(clientApi, "getInstrumentStatistics").mockImplementation(() => {
      callOrder.push("statistics");
      return new Promise((resolve) => { resolveStats = resolve; });
    });
    vi.spyOn(triageApi, "listTriageMutes").mockResolvedValue({
      items: [],
      muted_exchanges: [],
      total: 0,
      permanent_count: 0
    });

    const { unmount } = render(<InstrumentLookupPage />);

    // 表格与 URL 立即可用，查询按钮在 trade-status 仍未返回时已解除 loading 禁用
    expect(await screen.findByTestId(`instrument-spread-triage-${spread.id}`)).toBeTruthy();
    expect(callOrder).toEqual(expect.arrayContaining(["lookup", "trade-status", "watches", "statistics"]));
    const queryBtn = screen.getByText("查询").closest("button") as HTMLButtonElement;
    expect(queryBtn).toBeTruthy();
    expect(queryBtn.disabled).toBe(false);
    expect(queryBtn.className).not.toContain("ant-btn-loading");

    // 释放挂起请求与卸载验证零警告
    resolveTrade({
      query: "OPENAIUSDT",
      observed_at: new Date().toISOString(),
      source: "test",
      markets: [],
      index_compositions: [],
      coverage: [],
      errors: {},
      limitations: []
    });
    resolveStats({
      symbol: "OPENAIUSDT",
      observed_at: new Date().toISOString(),
      markets: {},
      spreads: {},
      pending_count: 0,
      pending_markets: []
    });
    unmount();
  });

  it("progressively displays ready 1m spreads and polls pending_count > 0 until complete (stopping on unmount)", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      window.history.replaceState({}, "", "/?page=instruments&symbol=OPENAIUSDT");
      const fastSpread = makeSpread({
        id: "ff:binance:future:OPENAIUSDT->bybit:future:OPENAIUSDT",
        buy_raw_symbol: "OPENAIUSDT",
        sell_raw_symbol: "OPENAIUSDT"
      });
      const slowSpread = makeSpread({
        id: "ff:binance:future:OPENAIUSDT->okx:future:OPENAI-USDT-SWAP",
        sell_exchange: "okx",
        buy_raw_symbol: "OPENAIUSDT",
        sell_raw_symbol: "OPENAI-USDT-SWAP"
      });
      vi.spyOn(clientApi, "lookupInstrument").mockResolvedValue({
        ...makeLookupResult([fastSpread, slowSpread]),
        query: "OPENAIUSDT",
        symbol: "OPENAIUSDT",
        base: "OPENAI"
      });
      vi.spyOn(clientApi, "getTradeAvailability").mockResolvedValue({
        query: "OPENAIUSDT",
        observed_at: new Date().toISOString(),
        source: "test",
        markets: [],
        index_compositions: [],
        coverage: [],
        errors: {},
        limitations: []
      });
      vi.spyOn(clientApi, "listTradeAvailabilityWatches").mockResolvedValue([]);
      vi.spyOn(triageApi, "listTriageMutes").mockResolvedValue({
        items: [],
        muted_exchanges: [],
        total: 0,
        permanent_count: 0
      });

      const statsSpy = vi.spyOn(clientApi, "getInstrumentStatistics")
        .mockResolvedValueOnce({
          symbol: "OPENAIUSDT",
          observed_at: new Date().toISOString(),
          markets: {},
          pending_count: 1,
          pending_markets: ["okx:future:OPENAI-USDT-SWAP"],
          spreads: {
            [fastSpread.id]: {
              max_spread_pct: 3.45,
              max_at: "2026-12-29T08:00:00Z",
              min_spread_pct: -0.25,
              min_at: "2026-12-29T01:00:00Z",
              point_count: 1440,
              first_seen_at: "2026-12-28T08:01:00Z",
              last_seen_at: "2026-12-29T08:00:00Z",
              complete: true,
              is_estimated: true,
              source: "aligned_1m_close",
              error: null
            }
          }
        })
        .mockResolvedValueOnce({
          symbol: "OPENAIUSDT",
          observed_at: new Date().toISOString(),
          markets: {},
          pending_count: 0,
          pending_markets: [],
          spreads: {
            [fastSpread.id]: {
              max_spread_pct: 3.45,
              max_at: "2026-12-29T08:00:00Z",
              min_spread_pct: -0.25,
              min_at: "2026-12-29T01:00:00Z",
              point_count: 1440,
              first_seen_at: "2026-12-28T08:01:00Z",
              last_seen_at: "2026-12-29T08:00:00Z",
              complete: true,
              is_estimated: true,
              source: "aligned_1m_close",
              error: null
            },
            [slowSpread.id]: {
              max_spread_pct: 5.12,
              max_at: "2026-12-29T07:50:00Z",
              min_spread_pct: -0.1,
              min_at: "2026-12-29T02:00:00Z",
              point_count: 1439,
              first_seen_at: "2026-12-28T08:01:00Z",
              last_seen_at: "2026-12-29T08:00:00Z",
              complete: false,
              is_estimated: true,
              source: "aligned_1m_close",
              error: null
            }
          }
        });

      render(<InstrumentLookupPage />);

      // 首轮先出已完成行 +3.450%，慢所行仍处于「加载中」
      expect(await screen.findByText(/\+3\.450%/)).toBeTruthy();
      expect(screen.getAllByText("加载中").length).toBeGreaterThan(0);
      expect(statsSpy).toHaveBeenCalledTimes(1);

      // 1.5s 后静默补齐慢所 +5.120%，且 pending_count=0 后停止轮询
      await vi.advanceTimersByTimeAsync(1_600);
      expect(await screen.findByText(/\+5\.120%/)).toBeTruthy();
      expect(statsSpy).toHaveBeenCalledTimes(2);

      await vi.advanceTimersByTimeAsync(5_000);
      expect(statsSpy).toHaveBeenCalledTimes(2);
    } finally {
      vi.useRealTimers();
    }
  });

  it("handles alias redirect without double-fetching statistics and aborts child requests on lookup error", async () => {
    window.history.replaceState({}, "", "/?page=instrument&symbol=OAI");
    const spread = makeSpread({
      id: "ff:binance:future:OPENAIUSDT->bybit:future:OPENAIUSDT",
      buy_raw_symbol: "OPENAIUSDT",
      sell_raw_symbol: "OPENAIUSDT"
    });
    vi.spyOn(clientApi, "lookupInstrument").mockResolvedValue({
      ...makeLookupResult([spread]),
      query: "OAIUSDT",
      symbol: "OPENAIUSDT",
      base: "OPENAI"
    });
    vi.spyOn(clientApi, "getTradeAvailability").mockResolvedValue({
      query: "OPENAIUSDT",
      observed_at: new Date().toISOString(),
      source: "test",
      markets: [],
      index_compositions: [],
      coverage: [],
      errors: {},
      limitations: []
    });
    vi.spyOn(clientApi, "listTradeAvailabilityWatches").mockResolvedValue([]);
    vi.spyOn(triageApi, "listTriageMutes").mockResolvedValue({
      items: [],
      muted_exchanges: [],
      total: 0,
      permanent_count: 0
    });
    const statsSpy = vi.spyOn(clientApi, "getInstrumentStatistics").mockResolvedValue({
      symbol: "OPENAIUSDT",
      observed_at: new Date().toISOString(),
      markets: {},
      pending_count: 0,
      pending_markets: [],
      spreads: {
        [spread.id]: {
          max_spread_pct: 2.34,
          max_at: "2026-12-29T08:00:00Z",
          min_spread_pct: -0.5,
          min_at: "2026-12-29T01:00:00Z",
          point_count: 1440,
          first_seen_at: "2026-12-28T08:01:00Z",
          last_seen_at: "2026-12-29T08:00:00Z",
          complete: true,
          is_estimated: true,
          source: "aligned_1m_close",
          error: null
        }
      }
    });

    const { unmount } = render(<InstrumentLookupPage />);
    expect(await screen.findByText(/\+2\.340%/)).toBeTruthy();
    expect(statsSpy).toHaveBeenCalledTimes(1);

    // 切换至会报错的新标的时，主查询失败应立即 abort 抢跑的 trade-status 子请求并展示错误。
    const abortedSignals: boolean[] = [];
    vi.spyOn(clientApi, "lookupInstrument").mockRejectedValueOnce(new Error("后端服务暂时不可用，可能正在重启，请稍后重试。"));
    vi.spyOn(clientApi, "getTradeAvailability").mockImplementation((_sym, signal) => {
      return new Promise((_resolve, reject) => {
        signal?.addEventListener("abort", () => {
          abortedSignals.push(true);
          reject(new DOMException("Aborted", "AbortError"));
        });
      });
    });
    fireEvent.change(screen.getByLabelText("查询标的"), { target: { value: "BADCOIN" } });
    fireEvent.click(screen.getByText("查询").closest("button") as HTMLButtonElement);
    expect(await screen.findByText(/后端服务暂时不可用/)).toBeTruthy();
    await waitFor(() => {
      expect(abortedSignals.length).toBeGreaterThanOrEqual(1);
    });
    unmount();
  });
});

describe("InstrumentLookupPage hiddenSpreadTypes persistence (#T072)", () => {
  const storageKey = "instrument-hidden-spread-types";
  const spies: Array<{ mockRestore: () => void }> = [];

  const mockBasicApis = () => {
    const spreads = [
      makeSpread({ id: "ff-1", opportunity_type: "FF", buy_market_type: "future", sell_market_type: "future" }),
      makeSpread({ id: "sf-1", opportunity_type: "SF", buy_market_type: "spot", sell_market_type: "future" }),
      makeSpread({ id: "ss-1", opportunity_type: "SS", buy_market_type: "spot", sell_market_type: "spot" }),
      makeSpread({ id: "rsf-1", opportunity_type: null, buy_market_type: "future", sell_market_type: "spot" })
    ];
    spies.push(vi.spyOn(clientApi, "lookupInstrument").mockResolvedValue(makeLookupResult(spreads)));
    spies.push(vi.spyOn(clientApi, "getTradeAvailability").mockResolvedValue({
      query: "INITUSDT",
      observed_at: "2026-12-30T01:00:00Z",
      source: "mock",
      markets: [],
      index_compositions: [],
      coverage: [],
      errors: {},
      limitations: []
    }));
    spies.push(vi.spyOn(clientApi, "listTradeAvailabilityWatches").mockResolvedValue([]));
    spies.push(vi.spyOn(clientApi, "getInstrumentStatistics").mockResolvedValue({
      symbol: "INITUSDT",
      observed_at: "2026-12-30T01:00:00Z",
      markets: {},
      pending_count: 0,
      pending_markets: [],
      spreads: {}
    }));
    spies.push(vi.spyOn(triageApi, "listTriageMutes").mockResolvedValue({
      items: [],
      muted_exchanges: [],
      total: 0,
      permanent_count: 0
    }));
  };

  beforeEach(() => {
    window.localStorage.clear();
    window.history.replaceState({}, "", "/?page=instrument-lookup&symbol=INIT");
    mockBasicApis();
  });

  afterEach(() => {
    while (spies.length > 0) {
      spies.pop()!.mockRestore();
    }
  });

  it("defaults to SS and reverse_sf when storage is empty, persists SF toggle and explicit empty array", async () => {
    const first = render(<InstrumentLookupPage />);
    await screen.findByText("跨市场差价");

    const ff = () => screen.getByRole<HTMLInputElement>("checkbox", { name: "FF 合约-合约" });
    const sf = () => screen.getByRole<HTMLInputElement>("checkbox", { name: "SF 现货-合约" });
    const ss = () => screen.getByRole<HTMLInputElement>("checkbox", { name: "SS 现货-现货" });
    const rsf = () => screen.getByRole<HTMLInputElement>("checkbox", { name: "反向 SF 合约-现货" });

    // 首次无缓存：默认屏蔽 SS 与 reverse_sf
    expect(ff().checked).toBe(false);
    expect(sf().checked).toBe(false);
    expect(ss().checked).toBe(true);
    expect(rsf().checked).toBe(true);

    // 勾选 SF 后写入 localStorage，卸载重挂仍保留
    fireEvent.click(sf());
    expect(JSON.parse(window.localStorage.getItem(storageKey) ?? "null")).toEqual(["SS", "reverse_sf", "SF"]);
    first.unmount();

    const second = render(<InstrumentLookupPage />);
    await screen.findByText("跨市场差价");
    expect(ff().checked).toBe(false);
    expect(sf().checked).toBe(true);
    expect(ss().checked).toBe(true);
    expect(rsf().checked).toBe(true);

    // 主动取消全部勾选：必须持久化为 [] 且重挂后保持 []，不得反弹回默认值
    fireEvent.click(sf());
    fireEvent.click(ss());
    fireEvent.click(rsf());
    expect(window.localStorage.getItem(storageKey)).toBe("[]");
    second.unmount();

    const third = render(<InstrumentLookupPage />);
    await screen.findByText("跨市场差价");
    expect(ff().checked).toBe(false);
    expect(sf().checked).toBe(false);
    expect(ss().checked).toBe(false);
    expect(rsf().checked).toBe(false);
    expect(screen.getByText("4 / 4 组")).toBeTruthy();
    third.unmount();
  });

  it("falls back to defaults on corrupt or non-array JSON and filters unknown values strictly", async () => {
    for (const badValue of ["{not-json", "{}", "\"SS\"", "123"]) {
      window.localStorage.setItem(storageKey, badValue);
      const view = render(<InstrumentLookupPage />);
      await screen.findByText("跨市场差价");
      expect(screen.getByRole<HTMLInputElement>("checkbox", { name: "FF 合约-合约" }).checked).toBe(false);
      expect(screen.getByRole<HTMLInputElement>("checkbox", { name: "SF 现货-合约" }).checked).toBe(false);
      expect(screen.getByRole<HTMLInputElement>("checkbox", { name: "SS 现货-现货" }).checked).toBe(true);
      expect(screen.getByRole<HTMLInputElement>("checkbox", { name: "反向 SF 合约-现货" }).checked).toBe(true);
      view.unmount();
    }

    window.localStorage.setItem(storageKey, JSON.stringify(["SF", "BOGUS", 42, "SF"]));
    const filtered = render(<InstrumentLookupPage />);
    await screen.findByText("跨市场差价");
    expect(screen.getByRole<HTMLInputElement>("checkbox", { name: "SF 现货-合约" }).checked).toBe(true);
    expect(screen.getByRole<HTMLInputElement>("checkbox", { name: "SS 现货-现货" }).checked).toBe(false);
    expect(screen.getByRole<HTMLInputElement>("checkbox", { name: "反向 SF 合约-现货" }).checked).toBe(false);
    filtered.unmount();
  });
});
