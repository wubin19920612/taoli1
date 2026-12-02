import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it, vi } from "vitest";

import { listOpportunities } from "../src/api/client";
import { DashboardPage } from "../src/pages/DashboardPage";
import type { Opportunity } from "../src/api/types";

const baseOpportunity: Opportunity = {
  id: "opp-1",
  type: "FF",
  symbol: "BTCUSDT",
  buy_exchange: "binance",
  buy_market_type: "future",
  sell_exchange: "okx",
  sell_market_type: "future",
  open_spread_pct: 0.78,
  close_spread_pct: 0.42,
  fee_adjusted_open_pct: 0.62,
  spread_width_pct: 0.36,
  buy_bid: 99900,
  buy_ask: 100000,
  sell_bid: 100780,
  sell_ask: 100850,
  buy_volume_24h_usdt: 10000000,
  sell_volume_24h_usdt: 12000000,
  funding_rate_buy_pct: 0.01,
  funding_rate_sell_pct: -0.02,
  funding_next_rate_buy_pct: 0.015,
  funding_next_rate_sell_pct: 0.025,
  funding_next_time_buy: "2026-05-15T08:00:00Z",
  funding_next_time_sell: "2026-05-15T08:00:00Z",
  net_funding_pct: -0.03,
  net_funding_next_pct: 0.01,
  buy_funding_interval_hours: 8,
  sell_funding_interval_hours: 8,
  net_funding_hourly_pct: -0.00375,
  net_funding_daily_pct: -0.09,
  net_funding_next_hourly_pct: 0.00125,
  net_funding_next_daily_pct: 0.03,
  mark_index_diff_buy_pct: 0.01,
  mark_index_diff_sell_pct: 0.02,
  risk_labels: [],
  last_seen_at: "2026-05-15T02:00:00Z"
};

describe("DashboardPage", () => {
  beforeEach(() => {
    window.localStorage.clear();
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL) => {
        const url = String(input);
        if (url.includes("/health")) {
          return Response.json({
            status: "ok",
            markets: 0,
            opportunities: 0,
            exchange_errors: {}
          });
        }
        if (url.includes("/settings/risk")) {
          return Response.json({
            min_volume_24h_usdt: 100000,
            stale_after_seconds: 30,
            huge_spread_pct: 10,
            wide_spread_pct: 3,
            mark_index_deviation_pct: 1,
            funding_against_pct: 0.01,
            ticker_collision_symbols: ["AIUSDT"],
            excluded_symbols: [],
            ignored_exchanges: []
          });
        }
        if (url.includes("/opportunities")) {
          return Response.json([]);
        }
        return Response.json({});
      })
    );
  });

  it("requests metadata and shows excluded quotes above an empty list", async () => {
    const fallback = vi.mocked(fetch).getMockImplementation()!;
    let empty = false;
    vi.mocked(fetch).mockImplementation(async (input, init) => {
      if (String(input).includes("/opportunities")) {
        return Response.json({
          opportunities: empty ? [] : [{ ...baseOpportunity, buy_age_ms: 1200, sell_age_ms: 5000 }],
          excluded_stale: 4
        });
      }
      return fallback(input, init);
    });
    render(<DashboardPage />);
    expect(await screen.findByText("已剔除过期 4")).toBeTruthy();
    expect(screen.getByLabelText("报价年龄 1.2s")).toBeTruthy();
    expect(screen.getByLabelText("报价年龄 5.0s")).toBeTruthy();
    const request = vi.mocked(fetch).mock.calls.find(([url]) => String(url).includes("/opportunities"));
    expect(new URL(String(request?.[0])).searchParams.get("include_metadata")).toBe("true");

    empty = true;
    await userEvent.click(await screen.findByRole("button", { name: "reload" }));
    await waitFor(() => expect(screen.queryByText("BTCUSDT")).toBeNull());
    expect(screen.getByText("已剔除过期 4")).toBeTruthy();
  });

  it.each([undefined, null, 0])("hides absent or zero excluded counts (%s)", async (excludedStale) => {
    const fallback = vi.mocked(fetch).getMockImplementation()!;
    vi.mocked(fetch).mockImplementation(async (input, init) => {
      if (String(input).includes("/opportunities")) {
        return Response.json({ opportunities: [baseOpportunity], excluded_stale: excludedStale });
      }
      return fallback(input, init);
    });
    render(<DashboardPage />);
    await screen.findByText("BTCUSDT");
    expect(screen.queryByText(/已剔除/)).toBeNull();
    expect(screen.queryByLabelText(/^报价年龄/)).toBeNull();
  });

  it("accepts legacy arrays and clears an earlier excluded count on refresh", async () => {
    const fallback = vi.mocked(fetch).getMockImplementation()!;
    let legacy = false;
    vi.mocked(fetch).mockImplementation(async (input, init) => {
      if (String(input).includes("/opportunities")) {
        return Response.json(legacy ? [baseOpportunity] : { opportunities: [], excluded_stale: 2 });
      }
      return fallback(input, init);
    });
    render(<DashboardPage />);
    await screen.findByText("已剔除过期 2");
    legacy = true;
    await userEvent.click(await screen.findByRole("button", { name: "reload" }));
    await screen.findByText("BTCUSDT");
    expect(screen.queryByText(/已剔除/)).toBeNull();
  });

  it("keeps exchange health pending until the response arrives without loading card targets", async () => {
    const fallback = vi.mocked(fetch).getMockImplementation()!;
    let resolveHealth!: (response: Response) => void;
    const pendingHealth = new Promise<Response>((resolve) => { resolveHealth = resolve; });
    vi.mocked(fetch).mockImplementation((input, init) => (
      String(input).includes("/health") ? pendingHealth : fallback(input, init)
    ));

    render(<DashboardPage />);
    await waitFor(() => expect(vi.mocked(fetch).mock.calls.some(([url]) => String(url).includes("/health"))).toBe(true));
    const pendingIndicator = screen.getByRole("button", { name: "链路状态加载中" });
    expect(pendingIndicator.textContent).toBe("链路状态加载中");
    expect(screen.queryByText(/^链路异常/)).toBeNull();
    expect(vi.mocked(fetch).mock.calls.some(([url]) => String(url).includes("/arb-mvp/status"))).toBe(false);

    resolveHealth(Response.json({
      status: "ok", markets: 1, opportunities: 0,
      exchange_errors: { "lighter:future": "ConnectTimeout" }
    }));
    const loadedIndicator = await screen.findByRole("button", { name: "链路异常 1" });
    expect(loadedIndicator.textContent).toBe("链路异常 1");
    await userEvent.click(loadedIndicator);
    expect(screen.getByText("交易所外部 API 链路异常")).toBeTruthy();
    expect(screen.getByText("lighter:future")).toBeTruthy();
    expect(screen.queryByText("链路状态加载中")).toBeNull();
  });

  it("submits the previewed futures type and resets paused-card consent when the type changes", async () => {
    const fallback = vi.mocked(fetch).getMockImplementation()!;
    const cards: Array<{ futures_card_type?: string; confirm_paused_ff_override?: boolean }> = [];
    const previews: Array<string | undefined> = [];
    vi.mocked(fetch).mockImplementation(async (input, init) => {
      const url = String(input);
      if (url.includes("/astro/preview/opp-1")) {
        const requested = new URL(url, "http://localhost").searchParams.get("futures_card_type") ?? undefined;
        previews.push(requested);
        if (requested === "FF" && previews.length === 2) throw new Error("FF 预览暂时失败");
        const type = requested ?? "FR";
        return Response.json({
          can_submit: true, source_open_spread_pct: 0.8, warnings: [], blockers: [], assumptions: [],
          futures_card_type: type, can_use_ff: true, card_variant: "non_gc",
          pair: { maxTradeUSDT: 10, leverage: 1, minNotional: 10, maxNotional: 10,
            name: type === "FR" ? "BTC-BTC" : "BTC", type, regressionValue: type === "FR" ? "1" : null,
            openPosition: type === "FR" ? "0.000974821" : "0.0255", closePosition: type === "FR" ? "0.001" : "0",
            rateMultiply: type === "FR" ? "k" : null }
        });
      }
      if (url.includes("/astro/opportunities/opp-1/card")) {
        const card = JSON.parse(String(init?.body));
        cards.push(card);
        return Response.json(card.confirm_paused_ff_override
          ? { status: "created", action: "add", message: "已创建暂停卡片" }
          : { status: "skipped", action: "confirm_paused_ff_override", message: "同路线旧卡 BTC binance → okx 已暂停且空仓" });
      }
      if (url.includes("/opportunities")) return Response.json([baseOpportunity]);
      return fallback(input, init);
    });
    render(<DashboardPage />);
    await userEvent.click(await screen.findByRole("button", { name: "Astro BTCUSDT" }));
    const dialog = within(await screen.findByRole("dialog"));
    const consent = { name: /确认在同路线/ };
    expect((await dialog.findByRole("radio", { name: "FR（推荐）" }) as HTMLInputElement).checked).toBe(true);
    expect(dialog.getByText("0.000974821（≈ +2.55%）")).toBeTruthy();
    expect(dialog.getByText("0.001（≈ +0.00%）")).toBeTruthy();
    expect(dialog.getByText(/FR 满足 开仓比率 < 平仓比率/)).toBeTruthy();
    await userEvent.click(dialog.getByRole("button", { name: "创建卡片" }));
    await userEvent.click(await dialog.findByRole("checkbox", consent));
    await userEvent.click(dialog.getByRole("radio", { name: "FF" }));
    await dialog.findByText(/FF 预览暂时失败/);
    expect(dialog.getByRole<HTMLInputElement>("radio", { name: "FR（推荐）" }).disabled).toBe(false);
    expect(dialog.getByRole<HTMLInputElement>("radio", { name: "FF" }).checked).toBe(true);
    expect(dialog.getByRole<HTMLButtonElement>("button", { name: "创建卡片" }).disabled).toBe(true);
    await userEvent.click(dialog.getByRole("button", { name: "重试预览" }));
    await dialog.findByText("0.0255");
    expect(previews).toEqual([undefined, "FF", "FF"]);
    expect(dialog.queryByRole("checkbox", consent)).toBeNull();
    expect(dialog.queryByText("回归参考值")).toBeNull();
    await userEvent.click(dialog.getByRole("button", { name: "创建卡片" }));
    const checkbox = await dialog.findByRole("checkbox", consent) as HTMLInputElement;
    expect(checkbox.checked).toBe(false);
    expect((dialog.getByRole("button", { name: "确认创建" }) as HTMLButtonElement).disabled).toBe(true);
    expect(dialog.getByText(/同路线旧卡 BTC binance/)).toBeTruthy();
    await userEvent.click(checkbox);
    await userEvent.click(dialog.getByRole("button", { name: "确认创建" }));
    await dialog.findByText("已创建暂停卡片");
    expect(cards.map(card => [card.futures_card_type, card.confirm_paused_ff_override])).toEqual([
      ["FR", undefined], ["FF", undefined], ["FF", true]
    ]);
  }, 20000);

  it("keeps Astro sizing through pending Astro then live then Astro previews", async () => {
    const fallback = vi.mocked(fetch).getMockImplementation()!;
    const originalPlan = { opportunity_id: "opp-1", symbol: "BTCUSDT", source_open_spread_pct: 0.8, can_submit: true,
      pair: {name: "BTC", maxTradeUSDT: "10", leverage: "1", minNotional: "10", maxNotional: "10", disableOpen: true},
      route_variants: [{card_variant: "non_gc", buy_exchange: "binance", sell_exchange: "okx"}],
      card_variant: "non_gc", warnings: [], blockers: [], assumptions: [] };
    const pendingAstro: Array<(response: Response) => void> = [];
    let astroRequests = 0;
    vi.mocked(fetch).mockImplementation(async (input, init) => {
      const url = String(input);
      if (url.includes("/arb-mvp/status")) return Response.json({paper: {configured: true}, live: {configured: true}, default_max_position_usd: 150});
      if (url.includes("/astro/preview/opp-1")) {
        if (url.includes("target=arb_")) return Response.json({...originalPlan, route_variants: [],
          pair: {name: "BTC", type: "FF", maxPositionUsd: "150", minOrderUsd: "10", maxOrderUsd: "10", legA: {leverage: 1}, disableOpen: true}});
        if (++astroRequests === 1) return Response.json(originalPlan);
        return new Promise<Response>((resolve) => pendingAstro.push(resolve));
      }
      if (url.includes("/astro/opportunities/opp-1/card")) return Response.json({enabled: true, status: "created", message: "created", warnings: []});
      if (url.includes("/opportunities")) return Response.json([baseOpportunity]);
      return fallback(input, init);
    });
    render(<DashboardPage />);
    await userEvent.click(await screen.findByRole("button", {name: "Astro BTCUSDT"}));
    await waitFor(() => expect((screen.getByLabelText("单笔金额 USDT") as HTMLInputElement).value).toBe("10"));
    await userEvent.click(screen.getByRole("radio", {name: "arb-mvp 模拟盘"}));
    await waitFor(() => expect((screen.getByLabelText("最大持仓 (USD)") as HTMLInputElement).value).toBe("150"));
    await userEvent.click(screen.getByRole("radio", {name: "Astro"}));
    await waitFor(() => expect(pendingAstro).toHaveLength(1));
    expect((screen.getByRole("button", {name: "创建卡片"}) as HTMLButtonElement).disabled).toBe(true);
    await userEvent.click(screen.getByRole("button", {name: "创建卡片"}));
    expect(vi.mocked(fetch).mock.calls.filter(([url]) => String(url).includes("/astro/opportunities/opp-1/card"))).toHaveLength(0);
    await userEvent.click(screen.getByRole("radio", {name: "arb-mvp live"}));
    await waitFor(() => expect((screen.getByLabelText("最大持仓 (USD)") as HTMLInputElement).value).toBe("150"));
    await userEvent.click(screen.getByRole("radio", {name: "Astro"}));
    await waitFor(() => expect(pendingAstro).toHaveLength(2));
    // An obsolete Astro response must not make the current preview submittable.
    await act(async () => { pendingAstro[0](Response.json({...originalPlan, pair: {...originalPlan.pair, maxTradeUSDT: "999"}})); });
    expect((screen.getByRole("button", {name: "创建卡片"}) as HTMLButtonElement).disabled).toBe(true);
    expect(vi.mocked(fetch).mock.calls.filter(([url]) => String(url).includes("/astro/opportunities/opp-1/card"))).toHaveLength(0);
    await act(async () => { pendingAstro[1](Response.json(originalPlan)); });
    await waitFor(() => expect((screen.getByRole("button", {name: "创建卡片"}) as HTMLButtonElement).disabled).toBe(false));
    await userEvent.click(screen.getByRole("button", {name: "创建卡片"}));
    await waitFor(() => expect(vi.mocked(fetch).mock.calls.filter(([url]) => String(url).includes("/astro/opportunities/opp-1/card"))).toHaveLength(1));
    const call = vi.mocked(fetch).mock.calls.find(([url]) => String(url).includes("/astro/opportunities/opp-1/card"))!;
    const payload = JSON.parse(String(call[1]?.body));
    expect(payload.target).toBe("astro");
    expect(payload.max_trade_usdt).toBe(10);
    expect((screen.getByLabelText("单笔金额 USDT") as HTMLInputElement).value).toBe("10");
  }, 20000);

  it("arb-mvp switches preview, isolates sizing, confirms live, and sends target", async () => {
    const fallback = vi.mocked(fetch).getMockImplementation()!;
    const originalPlan = { opportunity_id: "opp-1", symbol: "BTCUSDT", source_open_spread_pct: 0.8, can_submit: true,
      pair: {name: "BTC", maxTradeUSDT: "10", leverage: "1", minNotional: "10", maxNotional: "10", disableOpen: true},
      route_variants: [{card_variant: "non_gc", buy_exchange: "binance", sell_exchange: "okx"}],
      card_variant: "non_gc", warnings: [], blockers: [], assumptions: [] };
    vi.mocked(fetch).mockImplementation(async (input, init) => {
      const url = String(input);
      if (url.includes("/arb-mvp/status")) return Response.json({ paper: {configured: true}, live: {configured: true}, default_max_position_usd: 150 });
      if (url.includes("/astro/preview/opp-1")) return Response.json(url.includes("target=arb_") ? {
        ...originalPlan, route_variants: [], pair: {name: "BTC", type: "FF", maxPositionUsd: 150, minOrderUsd: 10, maxOrderUsd: 10, legA: {leverage: 1}, disableOpen: true}
      } : originalPlan);
      if (url.includes("/astro/opportunities/opp-1/card")) return Response.json({ enabled: true, status: "created", message: "arb-created", warnings: [] });
      if (url.includes("/opportunities")) return Response.json([baseOpportunity]);
      return fallback(input, init);
    });
    render(<DashboardPage />);
    await userEvent.click(await screen.findByRole("button", { name: "Astro BTCUSDT" }));
    await userEvent.click(await screen.findByRole("radio", {name: "arb-mvp 模拟盘"}));
    await waitFor(() => expect((screen.getByLabelText("最大持仓 (USD)") as HTMLInputElement).value).toBe("150"));
    expect(screen.queryByLabelText("创建后允许开仓")).toBeNull();
    expect(screen.queryByText("建卡路线")).toBeNull();
    expect(screen.queryByRole("radio", { name: "FR（推荐）" })).toBeNull();
    expect(screen.getByText(/STOPPED、禁止开仓/)).not.toBeNull();
    expect(vi.mocked(fetch).mock.calls.some(([url]) => String(url).includes("target=arb_paper"))).toBe(true);
    await userEvent.click(screen.getByRole("radio", {name: "Astro"}));
    await waitFor(() => expect((screen.getByLabelText("单笔金额 USDT") as HTMLInputElement).value).toBe("10"));
    await userEvent.click(screen.getByRole("radio", {name: "arb-mvp live"}));
    await screen.findByLabelText("最大持仓 (USD)");
    await userEvent.click(screen.getByRole("button", {name: "创建卡片"}));
    expect((await screen.findAllByText("将在 arb-mvp live（主网）上架卡片 BTC，不会下单")).length).toBeGreaterThan(0);
    expect(vi.mocked(fetch).mock.calls.filter(([url]) => String(url).includes("/astro/opportunities/opp-1/card"))).toHaveLength(0);
    await userEvent.click(screen.getByRole("button", {name: "确认上架"}));
    await waitFor(() => expect(vi.mocked(fetch).mock.calls.filter(([url]) => String(url).includes("/astro/opportunities/opp-1/card"))).toHaveLength(1));
    const createCalls = vi.mocked(fetch).mock.calls.filter(([url]) => String(url).includes("/astro/opportunities/opp-1/card"));
    expect(JSON.parse(String(createCalls[0][1]?.body)).target).toBe("arb_live");
    expect(JSON.parse(String(createCalls[0][1]?.body)).open_enabled).toBe(false);
    expect(JSON.parse(String(createCalls[0][1]?.body)).futures_card_type).toBeUndefined();
  }, 20000);

  it("arb-mvp unconfigured targets are disabled", async () => {
    const fallback = vi.mocked(fetch).getMockImplementation()!;
    vi.mocked(fetch).mockImplementation(async (input, init) => {
      const url = String(input);
      if (url.includes("/arb-mvp/status")) return Response.json({paper: {configured: false}, live: {configured: false}, default_max_position_usd: 100});
      if (url.includes("/astro/preview/opp-1")) return Response.json({ opportunity_id: "opp-1", symbol: "BTCUSDT", source_open_spread_pct: 0.8, can_submit: true,
      pair: {name: "BTC", maxTradeUSDT: "10", leverage: "1", minNotional: "10", maxNotional: "10", disableOpen: true},
      route_variants: [{card_variant: "non_gc", buy_exchange: "binance", sell_exchange: "okx"}],
      card_variant: "non_gc", warnings: [], blockers: [], assumptions: [] });
      if (url.includes("/opportunities")) return Response.json([baseOpportunity]);
      return fallback(input, init);
    });
    render(<DashboardPage />);
    await userEvent.click(await screen.findByRole("button", { name: "Astro BTCUSDT" }));
    expect((await screen.findByRole("radio", {name: "arb-mvp 模拟盘"}) as HTMLInputElement).disabled).toBe(true);
    expect((screen.getByRole("radio", {name: "arb-mvp live"}) as HTMLInputElement).disabled).toBe(true);
  });
  it("shows the maximum spread independently of row ordering", async () => {
    const originalFetch = vi.mocked(fetch).getMockImplementation()!;
    vi.mocked(fetch).mockImplementation(async (input, init) => {
      if (String(input).includes("/opportunities")) {
        return Response.json([
          { ...baseOpportunity, id: "low", open_spread_pct: 0.1 },
          { ...baseOpportunity, id: "high", open_spread_pct: 9 }
        ]);
      }
      return originalFetch(input, init);
    });
    render(<DashboardPage />);
    await waitFor(() => expect(screen.getByText("列表最大开仓价差").closest(".dashboard-status-metric")?.textContent).toContain("9.000"));
  });

  it.each([["rh-lighter", "RH Lighter"], ["arcus", "Arcus"]])("requests %s and global sorting together", async (exchange, label) => {
    const user = userEvent.setup();
    render(<DashboardPage />);
    await user.click(screen.getByRole("combobox", { name: "交易所（任一侧）" }));
    await user.type(screen.getByRole("combobox", { name: "交易所（任一侧）" }), label);
    await user.click(screen.getByText(label));
    await user.click(screen.getByRole("combobox", { name: "排序指标" }));
    await user.click(screen.getByText("买方 24h 成交额"));
    await user.click(screen.getByRole("combobox", { name: "排序方向" }));
    await user.click(screen.getByText("升序"));
    await waitFor(() => {
      const urls = vi.mocked(fetch).mock.calls.map(([input]) => new URL(String(input), "http://localhost"));
      expect(urls.some((url) => url.pathname.endsWith("/opportunities")
        && url.searchParams.get("exchange") === exchange
        && url.searchParams.get("sort_by") === "buy_volume_24h_usdt"
        && url.searchParams.get("sort_order") === "asc")).toBe(true);
    });
  });

  it("hides non-actionable risk rows by default", async () => {
    render(<DashboardPage />);

    await waitFor(() => {
      expect(fetch).toHaveBeenCalledWith(
        expect.stringContaining("include_risky=false"),
        expect.anything()
      );
    });
  });

  it("sends adjustable hidden risk labels and risk-settings min volume in K", async () => {
    render(<DashboardPage />);

    await waitFor(() => {
      expect(fetch).toHaveBeenCalledWith(
        expect.stringContaining("hidden_risk_labels=LOW_VOLUME%2CSTALE_DATA%2CSAME_TICKER_RISK"),
        expect.anything()
      );
      expect(fetch).toHaveBeenCalledWith(
        expect.stringContaining("min_volume_24h_k=100"),
        expect.anything()
      );
    });
  });

  it("sends excluded opportunity types to the opportunities query", async () => {
    const calls: string[] = [];
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL) => {
        calls.push(String(input));
        return Response.json([]);
      })
    );

    await listOpportunities({ exclude_types: ["SF", "SS"] });

    expect(calls).toHaveLength(1);
    expect(calls[0]).toContain("exclude_types=SF%2CSS");
  });

  it("keeps excluded opportunity types after the dashboard remounts", async () => {
    const calls: string[] = [];
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL) => {
        const url = String(input);
        calls.push(url);
        if (url.includes("/settings/risk")) {
          return Response.json({
            min_volume_24h_usdt: 100000,
            stale_after_seconds: 30,
            huge_spread_pct: 10,
            wide_spread_pct: 3,
            mark_index_deviation_pct: 1,
            funding_against_pct: 0.01,
            ticker_collision_symbols: [],
            excluded_symbols: [],
            ignored_exchanges: []
          });
        }
        if (url.includes("/health")) {
          return Response.json({
            status: "ok",
            markets: 0,
            opportunities: 0,
            exchange_errors: {}
          });
        }
        if (url.includes("/opportunities")) {
          return Response.json([]);
        }
        return Response.json({});
      })
    );

    const firstRender = render(<DashboardPage />);

    const typeExcludeSelector = document.querySelector(".type-exclude-select .ant-select-selector");
    expect(typeExcludeSelector).not.toBeNull();
    fireEvent.mouseDown(typeExcludeSelector as Element);
    const ssOptions = await screen.findAllByText("SS");
    await userEvent.click(ssOptions[ssOptions.length - 1]);
    await waitFor(() => {
      expect(calls.some((url) => url.includes("exclude_types=SS"))).toBe(true);
    });

    firstRender.unmount();
    calls.length = 0;

    render(<DashboardPage />);

    await waitFor(() => {
      expect(calls.some((url) => url.includes("exclude_types=SS"))).toBe(true);
    });
  });

  it("waits for risk settings before requesting opportunities", async () => {
    const calls: string[] = [];
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL) => {
        const url = String(input);
        calls.push(url);
        if (url.includes("/settings/risk")) {
          return Response.json({
            min_volume_24h_usdt: 100000,
            stale_after_seconds: 30,
            huge_spread_pct: 10,
            wide_spread_pct: 3,
            mark_index_deviation_pct: 1,
            funding_against_pct: 0.01,
            ticker_collision_symbols: [],
            excluded_symbols: [],
            ignored_exchanges: []
          });
        }
        if (url.includes("/health")) {
          return Response.json({
            status: "ok",
            markets: 0,
            opportunities: 0,
            exchange_errors: {}
          });
        }
        if (url.includes("/opportunities")) {
          return Response.json([]);
        }
        return Response.json({});
      })
    );

    render(<DashboardPage />);

    await waitFor(() => {
      expect(calls.some((url) => url.includes("/opportunities"))).toBe(true);
    });
    expect(calls.find((url) => url.includes("/opportunities"))).toContain("min_volume_24h_k=100");
  });

  it("does not inject a priority symbol into the default ranked query", async () => {
    render(<DashboardPage />);

    await waitFor(() => {
      expect(fetch).toHaveBeenCalledWith(
        expect.stringContaining("/opportunities"),
        expect.anything()
      );
    });

    const opportunityCalls = vi.mocked(fetch).mock.calls
      .map(([input]) => String(input))
      .filter((url) => url.includes("/opportunities"));
    expect(opportunityCalls).toHaveLength(1);
    const params = new URL(opportunityCalls[0]).searchParams;
    expect(params.get("symbol")).toBeNull();
    expect(params.get("exchange")).toBeNull();
    expect(params.get("limit")).toBe("120");
  });

  it("adds a row symbol to the global blacklist from the table action", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
        const url = String(input);
        if (url.includes("/settings/risk") && init?.method === "PUT") {
          return Response.json(JSON.parse(String(init.body)));
        }
        if (url.includes("/settings/risk")) {
          return Response.json({
            min_volume_24h_usdt: 100000,
            stale_after_seconds: 30,
            huge_spread_pct: 10,
            wide_spread_pct: 3,
            mark_index_deviation_pct: 1,
            funding_against_pct: 0.01,
            ticker_collision_symbols: [],
            excluded_symbols: ["OLDUSDT"],
            ignored_exchanges: []
          });
        }
        if (url.includes("/health")) {
          return Response.json({
            status: "ok",
            markets: 0,
            opportunities: 1,
            exchange_errors: {}
          });
        }
        if (url.includes("/opportunities")) {
          return Response.json([baseOpportunity]);
        }
        return Response.json({});
      })
    );

    render(<DashboardPage />);

    await userEvent.click(await screen.findByRole("button", { name: "屏蔽 BTCUSDT" }));

    await waitFor(() => {
      expect(fetch).toHaveBeenCalledWith(
        expect.stringContaining("/settings/risk"),
        expect.objectContaining({
          method: "PUT",
          body: expect.stringContaining('"excluded_symbols":["OLDUSDT","BTCUSDT"]')
        })
      );
    });
  });

  it("adds a manually entered symbol when it is absent from opportunities", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
        const url = String(input);
        if (url.includes("/settings/risk") && init?.method === "PUT") {
          return Response.json(JSON.parse(String(init.body)));
        }
        if (url.includes("/settings/risk")) {
          return Response.json({
            min_volume_24h_usdt: 100000,
            stale_after_seconds: 30,
            huge_spread_pct: 10,
            wide_spread_pct: 3,
            mark_index_deviation_pct: 1,
            funding_against_pct: 0.01,
            ticker_collision_symbols: [],
            excluded_symbols: [],
            ignored_exchanges: []
          });
        }
        if (url.includes("/health")) {
          return Response.json({ status: "ok", markets: 0, opportunities: 0, exchange_errors: {} });
        }
        if (url.includes("/opportunities")) {
          return Response.json([]);
        }
        return Response.json({});
      })
    );

    render(<DashboardPage />);

    await userEvent.click(screen.getByRole("button", { name: "屏蔽 0" }));
    await userEvent.type(await screen.findByRole("textbox", { name: "输入要屏蔽的标的" }), "purr");
    await userEvent.click(screen.getByRole("button", { name: "屏蔽输入标的" }));

    await waitFor(() => {
      expect(fetch).toHaveBeenCalledWith(
        expect.stringContaining("/settings/risk"),
        expect.objectContaining({
          method: "PUT",
          body: expect.stringContaining('"excluded_symbols":["PURRUSDT"]')
        })
      );
    });
    expect(await screen.findByRole("button", { name: "取消屏蔽 PURRUSDT" })).toBeTruthy();
  });

  it("removes a symbol from the global blacklist from the dashboard", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
        const url = String(input);
        if (url.includes("/settings/risk") && init?.method === "PUT") {
          return Response.json(JSON.parse(String(init.body)));
        }
        if (url.includes("/settings/risk")) {
          return Response.json({
            min_volume_24h_usdt: 100000,
            stale_after_seconds: 30,
            huge_spread_pct: 10,
            wide_spread_pct: 3,
            mark_index_deviation_pct: 1,
            funding_against_pct: 0.01,
            ticker_collision_symbols: [],
            excluded_symbols: ["BADUSDT"],
            ignored_exchanges: []
          });
        }
        if (url.includes("/health")) {
          return Response.json({
            status: "ok",
            markets: 0,
            opportunities: 0,
            exchange_errors: {}
          });
        }
        if (url.includes("/opportunities")) {
          return Response.json([]);
        }
        return Response.json({});
      })
    );

    render(<DashboardPage />);

    await userEvent.click(await screen.findByRole("button", { name: "屏蔽 1" }));
    await userEvent.click(await screen.findByRole("button", { name: "取消屏蔽 BADUSDT" }));

    await waitFor(() => {
      expect(fetch).toHaveBeenCalledWith(
        expect.stringContaining("/settings/risk"),
        expect.objectContaining({
          method: "PUT",
          body: expect.stringContaining('"excluded_symbols":[]')
        })
      );
    });
  });

  it("opens an Astro dry-run preview for a selected opportunity", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL) => {
        const url = String(input);
        if (url.includes("/settings/risk")) {
          return Response.json({
            min_volume_24h_usdt: 100000,
            stale_after_seconds: 30,
            huge_spread_pct: 10,
            wide_spread_pct: 3,
            mark_index_deviation_pct: 1,
            funding_against_pct: 0.01,
            ticker_collision_symbols: [],
            excluded_symbols: [],
            ignored_exchanges: []
          });
        }
        if (url.includes("/health")) {
          return Response.json({
            status: "ok",
            markets: 0,
            opportunities: 1,
            exchange_errors: {}
          });
        }
        if (url.includes("/astro/preview/opp-1")) {
          return Response.json({
            opportunity_id: "opp-1",
            symbol: "BTCUSDT",
            mode: "dry_run",
            can_submit: true,
            pair: {
              name: "BTC",
              type: "FF",
              status: false,
              disableOpen: true,
              disableClose: false,
              openPosition: "0.007800",
              closePosition: "0.004200",
              maxTradeUSDT: "10",
              leverage: "1",
              buyEx: "binance",
              sellEx: "okx"
            },
            sdk_payload: {
              action: "add",
              pair: {
                name: "BTC",
                type: "FF",
                openPosition: "0.007800"
              }
            },
            blockers: [],
            warnings: ["Dry-run only"],
            assumptions: [
              {
                field: "openPosition",
                source: "open_spread_pct=0.78",
                assumed_value: "0.007800",
                note: "percent / 100",
                needs_verification: true
              }
            ]
          });
        }
        if (url.includes("/opportunities")) {
          return Response.json([baseOpportunity]);
        }
        return Response.json({});
      })
    );

    render(<DashboardPage />);

    await userEvent.click(await screen.findByRole("button", { name: "Astro BTCUSDT" }));

    expect((await screen.findAllByText("Astro 建卡预览")).length).toBeGreaterThan(0);
    await userEvent.click(await screen.findByText("技术细节"));
    expect(screen.getAllByText(/openPosition/).length).toBeGreaterThan(0);
    expect(screen.getAllByText(/0.007800/).length).toBeGreaterThan(0);
    expect(screen.getByText(/Dry-run only/)).toBeTruthy();
  }, 15000);

  it("opens spread history stats for a selected opportunity", async () => {
    const calls: string[] = [];
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL) => {
        const url = String(input);
        calls.push(url);
        if (url.includes("/settings/risk")) {
          return Response.json({
            min_volume_24h_usdt: 100000,
            stale_after_seconds: 30,
            huge_spread_pct: 10,
            wide_spread_pct: 3,
            mark_index_deviation_pct: 1,
            funding_against_pct: 0.01,
            ticker_collision_symbols: [],
            excluded_symbols: [],
            ignored_exchanges: []
          });
        }
        if (url.includes("/health")) {
          return Response.json({
            status: "ok",
            markets: 0,
            opportunities: 1,
            exchange_errors: {}
          });
        }
        if (url.includes("/history/opportunities/stats")) {
          return Response.json({
            symbol: "BTCUSDT",
            opportunity_id: "opp-1",
            type: "FF",
            count: 4,
            first_seen_at: "2026-05-19T01:00:00Z",
            last_seen_at: "2026-05-19T01:03:00Z",
            latest: {
              ...baseOpportunity,
              observed_at: "2026-05-19T01:03:00Z"
            },
            open_spread_pct: {
              min: 0.1,
              max: 0.9,
              mean: 0.4,
              median: 0.3,
              p05: 0.115,
              p95: 0.825,
              current: 0.9,
              z_score: 1.51
            },
            close_spread_pct: {
              min: -0.1,
              max: 0.7,
              mean: 0.2,
              median: 0.1,
              p05: -0.085,
              p95: 0.625,
              current: 0.7,
              z_score: 1.51
            },
            fee_adjusted_open_pct: {
              min: 0,
              max: 0.8,
              mean: 0.3,
              median: 0.2,
              p05: 0.015,
              p95: 0.725,
              current: 0.8,
              z_score: 1.51
            },
            net_funding_pct: {
              min: 0.01,
              max: 0.01,
              mean: 0.01,
              median: 0.01,
              p05: 0.01,
              p95: 0.01,
              current: 0.01,
              z_score: null
            },
            net_funding_next_pct: {
              min: 0.01,
              max: 0.04,
              mean: 0.023333,
              median: 0.02,
              p05: 0.011,
              p95: 0.038,
              current: 0.04,
              z_score: 1.34
            },
            points: [
              {
                observed_at: "2026-05-19T01:00:00Z",
                open_spread_pct: 0.1,
                close_spread_pct: -0.1,
                fee_adjusted_open_pct: 0,
                net_funding_pct: 0.01,
                net_funding_next_pct: null
              },
              {
                observed_at: "2026-05-19T01:03:00Z",
                open_spread_pct: 0.9,
                close_spread_pct: 0.7,
                fee_adjusted_open_pct: 0.8,
                net_funding_pct: 0.01,
                net_funding_next_pct: 0.04
              }
            ]
          });
        }
        if (url.includes("/opportunities")) {
          return Response.json([baseOpportunity]);
        }
        return Response.json({});
      })
    );

    render(<DashboardPage />);

    await userEvent.click(await screen.findByRole("button", { name: "价差历史 BTCUSDT" }));

    expect((await screen.findAllByText("价差历史统计")).length).toBeGreaterThan(0);
    expect(screen.getAllByText("BTCUSDT").length).toBeGreaterThan(0);
    expect(screen.getByText("样本数")).toBeTruthy();
    expect(screen.getByText("4")).toBeTruthy();
    expect(screen.getByText("当前开仓差")).toBeTruthy();
    expect(screen.getByText("0.900%")).toBeTruthy();
    expect(screen.getAllByText("p95上边界").length).toBeGreaterThan(0);
    expect(screen.getAllByText("0.825%").length).toBeGreaterThan(0);
    expect(screen.getByTestId("spread-history-chart")).toBeTruthy();
    expect(calls.some((url) => url.includes("opportunity_id=opp-1"))).toBe(true);
    expect(calls.some((url) => url.includes("type=FF"))).toBe(true);
  }, 15000);

  it("creates a paused Astro card from the preview modal", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
        const url = String(input);
        if (url.includes("/settings/risk")) {
          return Response.json({
            min_volume_24h_usdt: 100000,
            stale_after_seconds: 30,
            huge_spread_pct: 10,
            wide_spread_pct: 3,
            mark_index_deviation_pct: 1,
            funding_against_pct: 0.01,
            ticker_collision_symbols: [],
            excluded_symbols: [],
            ignored_exchanges: []
          });
        }
        if (url.includes("/health")) {
          return Response.json({
            status: "ok",
            markets: 0,
            opportunities: 1,
            exchange_errors: {}
          });
        }
        if (url.includes("/astro/opportunities/opp-1/card") && init?.method === "POST") {
          return Response.json({
            enabled: true,
            status: "created",
            action: "add",
            message: "已创建暂停卡片 BTC FF binance->okx，禁开=true",
            pair_name: "BTC",
            pair_type: "FF",
            warnings: ["订单簿深度不足；本次为人工建卡，仅作风险提示，未拦截创建"]
          });
        }
        if (url.includes("/astro/preview/opp-1")) {
          return Response.json({
            opportunity_id: "opp-1",
            symbol: "BTCUSDT",
            mode: "dry_run",
            can_submit: true,
            pair: {
              name: "BTC",
              type: "FF",
              status: false,
              disableOpen: true,
              openPosition: "0.007800",
              closePosition: "0.004200",
              buyEx: "binance",
              sellEx: "okx"
            },
            card_variant: "both",
            route_variants: [
              { card_variant: "non_gc", buy_exchange: "binance", sell_exchange: "okx" },
              { card_variant: "gc", buy_exchange: "gc-binance", sell_exchange: "gc-okx" }
            ],
            sdk_payload: { action: "add", pair: { name: "BTC" } },
            blockers: [],
            warnings: [],
            assumptions: []
          });
        }
        if (url.includes("/opportunities")) {
          return Response.json([baseOpportunity]);
        }
        return Response.json({});
      })
    );

    render(<DashboardPage />);

    await userEvent.click(await screen.findByRole("button", { name: "Astro BTCUSDT" }));
    await userEvent.click(await screen.findByRole("button", { name: "创建卡片" }));

    await waitFor(() => {
      expect(fetch).toHaveBeenCalledWith(
        expect.stringContaining("/astro/opportunities/opp-1/card"),
        expect.objectContaining({ method: "POST" })
      );
    });
    expect((await screen.findAllByText(/已创建暂停卡片 BTC FF/)).length).toBeGreaterThan(0);
    expect(screen.getByText(/人工建卡，仅作风险提示，未拦截创建/)).toBeTruthy();
  }, 15000);

  it("sends edited Astro sizing values and can save them as defaults", async () => {
    const createBodies: string[] = [];
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
        const url = String(input);
        if (url.includes("/settings/risk")) {
          return Response.json({
            min_volume_24h_usdt: 100000,
            stale_after_seconds: 30,
            huge_spread_pct: 10,
            wide_spread_pct: 3,
            mark_index_deviation_pct: 1,
            funding_against_pct: 0.01,
            ticker_collision_symbols: [],
            excluded_symbols: [],
            ignored_exchanges: []
          });
        }
        if (url.includes("/health")) {
          return Response.json({
            status: "ok",
            markets: 0,
            opportunities: 1,
            exchange_errors: {}
          });
        }
        if (url.includes("/astro/opportunities/opp-1/card") && init?.method === "POST") {
          createBodies.push(String(init.body));
          return Response.json({
            enabled: true,
            status: "created",
            action: "add",
            message: "created paused card",
            pair_name: "BTC",
            pair_type: "FF"
          });
        }
        if (url.includes("/astro/preview/opp-1")) {
          return Response.json({
            opportunity_id: "opp-1",
            symbol: "BTCUSDT",
            mode: "dry_run",
            can_submit: true,
            pair: {
              name: "BTC",
              type: "FF",
              status: false,
              disableOpen: true,
              openPosition: "0.007800",
              closePosition: "0.000000",
              maxTradeUSDT: "25",
              leverage: "2",
              minNotional: "10",
              maxNotional: "25",
              buyEx: "binance",
              sellEx: "okx"
            },
            card_variant: "both",
            route_variants: [
              { card_variant: "non_gc", buy_exchange: "binance", sell_exchange: "okx" },
              { card_variant: "gc", buy_exchange: "gc-binance", sell_exchange: "gc-okx" }
            ],
            sdk_payload: { action: "add", pair: { name: "BTC" } },
            blockers: [],
            warnings: [],
            assumptions: []
          });
        }
        if (url.includes("/opportunities")) {
          return Response.json([baseOpportunity]);
        }
        return Response.json({});
      })
    );

    render(<DashboardPage />);

    await userEvent.click(await screen.findByRole("button", { name: "Astro BTCUSDT" }));
    const positionInput = await screen.findByLabelText("单笔金额 USDT");
    expect((positionInput as HTMLInputElement).value).toBe("25");
    await userEvent.click(screen.getByText("技术细节"));
    expect(screen.getByText("Generated openPosition").closest("th")?.nextElementSibling?.textContent).toBe("0.007800");
    expect(screen.getByText("Generated closePosition").closest("th")?.nextElementSibling?.textContent).toBe("0.000000");

    await userEvent.clear(positionInput);
    await userEvent.type(positionInput, "80");
    await userEvent.click(screen.getByLabelText("创建后允许开仓"));
    await userEvent.click(screen.getByText("仅 GC"));
    expect(screen.getByText("gc-binance → gc-okx")).toBeTruthy();
    await userEvent.click(screen.getByLabelText("保存为全局建卡默认值"));
    await userEvent.click(screen.getByRole("button", { name: "创建卡片" }));

    await waitFor(() => {
      expect(createBodies).toHaveLength(1);
    });
    expect(createBodies[0]).toContain('"max_trade_usdt":80');
    expect(createBodies[0]).toContain('"leverage":2');
    expect(createBodies[0]).toContain('"min_notional":10');
    expect(createBodies[0]).toContain('"max_notional":25');
    expect(createBodies[0]).toContain('"open_enabled":true');
    expect(createBodies[0]).toContain('"card_variant":"gc"');
    expect(createBodies[0]).toContain('"save_as_default":true');
  }, 15000);

  it("renders exchange states from the health payload", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL) => {
        const url = String(input);
        if (url.includes("/settings/risk")) {
          return Response.json({
            min_volume_24h_usdt: 100000,
            stale_after_seconds: 30,
            huge_spread_pct: 10,
            wide_spread_pct: 3,
            mark_index_deviation_pct: 1,
            funding_against_pct: 0.01,
            ticker_collision_symbols: [],
            excluded_symbols: [],
            ignored_exchanges: []
          });
        }
        if (url.includes("/health")) {
          return Response.json({
            status: "ok",
            markets: 2,
            opportunities: 1,
            exchange_errors: {},
            exchange_states: {
              binance: {
                status: "healthy",
                last_success_at: "2026-05-21T04:00:00Z",
                last_error_at: null,
                consecutive_failures: 0,
                cooldown_until: null,
                next_due_at: "2026-05-21T04:00:08Z",
                in_flight: false
              },
              gate: {
                status: "cooling_down",
                last_success_at: "2026-05-21T03:59:00Z",
                last_error_at: "2026-05-21T04:00:00Z",
                consecutive_failures: 2,
                cooldown_until: "2026-05-21T04:01:00Z",
                next_due_at: "2026-05-21T04:01:00Z",
                in_flight: false
              }
            }
          });
        }
        if (url.includes("/opportunities")) {
          return Response.json([baseOpportunity]);
        }
        return Response.json({});
      })
    );

    render(<DashboardPage />);

    await userEvent.click(await screen.findByRole("button", { name: "链路正常" }));
    expect(await screen.findByText("交易所状态")).toBeTruthy();
    expect(screen.getByText("binance")).toBeTruthy();
    expect(screen.getByText("gate")).toBeTruthy();
    expect(screen.getByText("cooling_down")).toBeTruthy();
    expect(screen.getAllByText("05-21 04:00:00 UTC").length).toBeGreaterThan(0);
    expect(screen.getAllByText("05-21 04:01:00 UTC").length).toBeGreaterThan(0);
  });

  it("labels exchange errors as external exchange API link failures", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL) => {
        const url = String(input);
        if (url.includes("/settings/risk")) {
          return Response.json({
            min_volume_24h_usdt: 100000,
            stale_after_seconds: 30,
            huge_spread_pct: 10,
            wide_spread_pct: 3,
            mark_index_deviation_pct: 1,
            funding_against_pct: 0.01,
            ticker_collision_symbols: [],
            excluded_symbols: [],
            ignored_exchanges: []
          });
        }
        if (url.includes("/health")) {
          return Response.json({
            status: "ok",
            markets: 1200,
            opportunities: 12,
            exchange_errors: {
              "binance:future":
                "ExchangeRequestError: GET https://fapi.binance.com/fapi/v1/ticker/bookTicker failed: ConnectTimeout"
            },
            exchange_states: {}
          });
        }
        if (url.includes("/opportunities")) {
          return Response.json([]);
        }
        return Response.json({});
      })
    );

    render(<DashboardPage />);

    expect(await screen.findByText("链路异常 1")).toBeTruthy();
    await userEvent.click(screen.getByRole("button", { name: "链路异常 1" }));
    expect(screen.getByText("交易所外部 API 链路异常")).toBeTruthy();
    expect(screen.getByText("binance:future")).toBeTruthy();
    expect(screen.getByText(/fapi\.binance\.com/)).toBeTruthy();
    expect(screen.queryByText("Exchange errors")).toBeNull();
  });

  it("does not turn partial exchange states into healthy-looking values", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL) => {
        const url = String(input);
        if (url.includes("/settings/risk")) {
          return Response.json({
            min_volume_24h_usdt: 100000,
            stale_after_seconds: 30,
            huge_spread_pct: 10,
            wide_spread_pct: 3,
            mark_index_deviation_pct: 1,
            funding_against_pct: 0.01,
            ticker_collision_symbols: [],
            excluded_symbols: [],
            ignored_exchanges: []
          });
        }
        if (url.includes("/health")) {
          return Response.json({
            status: "ok",
            markets: 0,
            opportunities: 0,
            exchange_errors: {},
            exchange_states: {
              stale: {
                last_success_at: null,
                last_error_at: null,
                consecutive_failures: null,
                cooldown_until: null,
                next_due_at: null
              }
            }
          });
        }
        if (url.includes("/opportunities")) {
          return Response.json([]);
        }
        return Response.json({});
      })
    );

    render(<DashboardPage />);

    await userEvent.click(await screen.findByRole("button", { name: "链路正常" }));
    expect(await screen.findByText("stale")).toBeTruthy();
    expect(screen.getAllByText("unknown").length).toBeGreaterThan(0);
    expect(screen.getByText("n/a")).toBeTruthy();
    expect(screen.queryByText("no")).toBeNull();
  });
});
