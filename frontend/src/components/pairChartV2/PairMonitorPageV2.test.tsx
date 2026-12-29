import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { PairMonitorPage } from "../../pages/PairMonitorPage";
import { chartFixture, premiumSideFixture } from "./chartTestUtils";
import type { RangeBacktestRequest } from "../../api/rangeBacktest";
import { rangeBacktestFixture } from "../../../tests/fixtures/rangeBacktest";

const requests: URL[] = [];
const backtests: RangeBacktestRequest[] = [];
beforeEach(() => {
  localStorage.clear(); sessionStorage.clear(); requests.length = 0; backtests.length = 0;
  window.history.replaceState({}, "", "/?page=pair-monitor&leg1_exchange=binance&leg1_market_type=future&leg1_symbol=BTCUSDT&leg2_exchange=bitget&leg2_market_type=future&leg2_symbol=BTCUSDT&hours=4&interval_seconds=60");
  vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = new URL(String(input), "http://localhost"); requests.push(url);
    if (url.pathname.endsWith("/pair-spread/presets")) return Response.json([]);
    if (url.pathname.endsWith("/pair-spread/funding-records/status")) return Response.json({ watched: false, item: null, samples: [], warnings: [] });
    if (url.pathname.endsWith("/pair-spread/query")) {
      const result = chartFixture();
      result.hours = Number(url.searchParams.get("hours"));
      const requestedInterval = Number(url.searchParams.get("interval_seconds"));
      result.interval_seconds = result.hours > 168 ? Math.max(3600, requestedInterval) : requestedInterval;
      result.interval_minutes = result.interval_seconds / 60;
      result.leg1.exchange = url.searchParams.get("leg1_exchange")!;
      result.leg2.exchange = url.searchParams.get("leg2_exchange")!;
      return Response.json(result);
    }
    if (url.pathname.endsWith("/pair-spread/range-backtest")) {
      const req = JSON.parse(String(init?.body)) as RangeBacktestRequest;
      backtests.push(req); return Response.json(rangeBacktestFixture(req.leg1, req.leg2, req));
    }
    if (url.pathname.endsWith("/premium-index/query")) {
      const exchange = url.searchParams.get("exchange") ?? "binance";
      const symbol = url.searchParams.get("symbol") ?? "BTCUSDT";
      return Response.json(premiumSideFixture(exchange, symbol, [
        { offsetSec: 0, premium_pct: exchange === "binance" ? 0.05 : 0.95, index_price: 100 },
        { offsetSec: 300, premium_pct: exchange === "binance" ? 0.1 : 1.05, index_price: 101 },
        { offsetSec: 600, premium_pct: exchange === "binance" ? 0.08 : 1.0, index_price: 102 }
      ]));
    }
    return Response.json({});
  }));
});
afterEach(() => { vi.unstubAllGlobals(); localStorage.clear(); sessionStorage.clear(); window.history.replaceState({}, "", "/"); });
const latestQuery = () => requests.filter((r) => r.pathname.endsWith("/pair-spread/query")).slice(-1)[0];

describe("PairMonitorPage v2 integration", () => {
  it("defaults to v2, switches to the original SVG charts and persists across a remount", async () => {
    const first = render(<PairMonitorPage />);
    await waitFor(() => expect(screen.getByRole("button", { name: "再加载 1 天" }).hasAttribute("disabled")).toBe(false));
    expect(screen.getByTestId("pair-chart-v2")).toBeTruthy();
    expect(document.querySelector(".pair-spread-chart")).toBeNull();
    expect(document.querySelector(".pair-price-card")).toBeNull();
    fireEvent.click(screen.getByText("原版", { exact: true }));
    await waitFor(() => expect(document.querySelector(".pair-spread-chart")).toBeTruthy());
    expect(document.querySelector(".pair-price-card")).toBeTruthy();
    expect(screen.queryByTestId("pair-chart-v2")).toBeNull();
    expect(localStorage.getItem("pair-chart-version")).toBe("v1");
    first.unmount();
    const second = render(<PairMonitorPage />);
    await waitFor(() => expect(document.querySelector(".pair-spread-chart")).toBeTruthy());
    expect(screen.queryByTestId("pair-chart-v2")).toBeNull();
    fireEvent.click(screen.getByText("新版图表", { exact: true }));
    expect(screen.getByTestId("pair-chart-v2")).toBeTruthy();
    expect(localStorage.getItem("pair-chart-version")).toBe("v2");
    second.unmount();
  });

  it("reuses query and swap callbacks, preserving identity and interval while limiting history requests to 90 days", async () => {
    render(<PairMonitorPage />);
    await waitFor(() => expect(screen.getByRole("button", { name: "再加载 1 天" }).hasAttribute("disabled")).toBe(false));
    const original = latestQuery().searchParams;
    fireEvent.click(screen.getByRole("button", { name: "再加载 1 天" }));
    await waitFor(() => expect(latestQuery().searchParams.get("hours")).toBe("28"));
    for (const key of ["leg1_exchange", "leg2_exchange", "leg1_symbol", "leg2_symbol", "interval_seconds"]) {
      expect(latestQuery().searchParams.get(key)).toBe(original.get(key));
    }
    await waitFor(() => expect(screen.getByRole("button", { name: "加载至 90 天" }).className).not.toContain("loading"));
    fireEvent.click(screen.getByRole("button", { name: "加载至 90 天" }));
    await waitFor(() => expect(latestQuery().searchParams.get("hours")).toBe("2160"));
    await waitFor(() => expect(screen.getByRole("button", { name: "再加载 1 天" }).className).not.toContain("loading"));
    const queries = requests.filter((r) => r.pathname.endsWith("/pair-spread/query")).length;
    expect(screen.getByRole("button", { name: "再加载 1 天" }).hasAttribute("disabled")).toBe(true);
    expect(screen.getByRole("button", { name: "加载至 90 天" }).hasAttribute("disabled")).toBe(true);
    fireEvent.click(screen.getByRole("button", { name: "再加载 1 天" }));
    fireEvent.click(screen.getByRole("button", { name: "加载至 90 天" }));
    expect(requests.filter((r) => r.pathname.endsWith("/pair-spread/query"))).toHaveLength(queries);
    expect(latestQuery().searchParams.get("interval_seconds")).toBe("60");
    await waitFor(() => expect(screen.getByRole("button", { name: "⇆ 切换" }).hasAttribute("disabled")).toBe(false));
    fireEvent.click(screen.getByRole("button", { name: "⇆ 切换" }));
    await waitFor(() => expect(latestQuery().searchParams.get("leg1_exchange")).toBe("bitget"));
    expect(latestQuery().searchParams.get("leg2_exchange")).toBe("binance");
    for (const request of requests.filter((r) => r.pathname.endsWith("/pair-spread/query"))) {
      expect(Number(request.searchParams.get("hours"))).toBeLessThanOrEqual(2160);
    }
  });

  it("requests only the remaining hours when one more day would exceed 90 days", async () => {
    window.history.replaceState({}, "", window.location.href.replace("hours=4", "hours=2152"));
    render(<PairMonitorPage />);
    await waitFor(() => expect(screen.getByRole("button", { name: "再加载 1 天" }).hasAttribute("disabled")).toBe(false));
    fireEvent.click(screen.getByRole("button", { name: "再加载 1 天" }));
    await waitFor(() => expect(latestQuery().searchParams.get("hours")).toBe("2160"));
    expect(latestQuery().searchParams.get("interval_seconds")).toBe("3600");
    await waitFor(() => expect(screen.getByRole("button", { name: "再加载 1 天" }).hasAttribute("disabled")).toBe(true));
    for (const request of requests.filter((r) => r.pathname.endsWith("/pair-spread/query"))) {
      expect(Number(request.searchParams.get("hours"))).toBeLessThanOrEqual(2160);
    }
  });

  it("keeps the original RangeBacktestPanel connected to v2 range selection and clearing", async () => {
    render(<PairMonitorPage />);
    await waitFor(() => expect(screen.getByRole("button", { name: "再加载 1 天" }).hasAttribute("disabled")).toBe(false));
    fireEvent.mouseDown(screen.getByTestId("pair-chart-v2-canvas"), { button: 0, shiftKey: true, clientX: 180, clientY: 50 });
    fireEvent.mouseMove(window, { clientX: 480, clientY: 50 });
    expect(backtests).toHaveLength(0);
    fireEvent.mouseUp(window, { button: 0, clientX: 480, clientY: 50 });
    await screen.findByRole("region", { name: "区间回测结果" });
    await waitFor(() => expect(backtests).toHaveLength(1));
    expect(backtests[0]).toMatchObject({ direction: "long1_short2", start_at: "2026-11-03T00:01:40.000Z", end_at: "2026-11-03T00:06:40.000Z" });
    fireEvent.keyDown(window, { key: "Escape" });
    expect(screen.queryByRole("region", { name: "区间回测结果" })).toBeNull();
  });

  it("defaults to simplified 2-pane baseline overlay in both v2 and v1, expands leg premiums to 3-pane on demand, suppresses duplicate legacy card, and persists toggle", async () => {
    render(<PairMonitorPage />);
    await waitFor(() => expect(requests.filter((r) => r.pathname.endsWith("/premium-index/query"))).toHaveLength(2));
    // Default v2 stays clean 2-pane (spread vs gray baseline + net funding) with optional 两腿溢价 collapsed
    expect(screen.getByTestId("pair-chart-v2").getAttribute("data-pane-mode")).toBe("2pane");
    expect(screen.getByRole("button", { name: "回归底线" })).toBeTruthy();
    expect(screen.getByRole("button", { name: "两腿溢价" })).toBeTruthy();
    // In non-ratio mode, legacy standalone PairPremiumCompareChart is suppressed for both v2 and v1
    expect(document.querySelector(".pair-premium-card")).toBeNull();

    // Switching to v1 renders the clean 2-pane SVG chart (spread vs baseline + mispricing band + funding pane), leg premiums collapsed by default
    fireEvent.click(screen.getByText("原版", { exact: true }));
    await waitFor(() => expect(document.querySelector('.pair-spread-chart[data-v1-panes="2pane"]')).toBeTruthy());
    expect(screen.getByTestId("pair-v1-funding-pane")).toBeTruthy();
    expect(document.querySelector(".pair-v1-baseline-line")).toBeTruthy();
    expect(screen.queryByTestId("pair-v1-premium-pane")).toBeNull();
    expect(document.querySelector(".pair-premium-card")).toBeNull();

    // Expanding 两腿溢价 in v1 opens the 3rd pane and persists across version switch to v2
    fireEvent.click(screen.getByRole("button", { name: "两腿溢价" }));
    await waitFor(() => expect(document.querySelector('.pair-spread-chart[data-v1-panes="3pane"]')).toBeTruthy());
    expect(screen.getByTestId("pair-v1-premium-pane")).toBeTruthy();

    fireEvent.click(screen.getByText("新版图表", { exact: true }));
    await waitFor(() => expect(screen.getByTestId("pair-chart-v2").getAttribute("data-pane-mode")).toBe("3pane"));
    fireEvent.click(screen.getByRole("button", { name: "溢价指数" }));
    await waitFor(() => expect(screen.getByTestId("pair-chart-v2").getAttribute("data-pane-mode")).toBe("2pane"));
    expect(localStorage.getItem("pair-chart-premium-compare")).toBe("false");
  });

  it("respects persisted disabled premium preference across remount with URL query params", async () => {
    localStorage.setItem("pair-chart-premium-compare", "false");
    render(<PairMonitorPage />);
    await waitFor(() => expect(screen.getByRole("button", { name: "再加载 1 天" }).hasAttribute("disabled")).toBe(false));
    expect(screen.getByTestId("pair-chart-v2").getAttribute("data-pane-mode")).toBe("2pane");
    expect(requests.filter((r) => r.pathname.endsWith("/premium-index/query"))).toHaveLength(0);
    expect(localStorage.getItem("pair-chart-premium-compare")).toBe("false");
  });

  it("switches quick range presets (12h/24h/72h/7d) in both v2 and v1 with adaptive interval and URL/form sync (#T013)", async () => {
    render(<PairMonitorPage />);
    await waitFor(() => expect(screen.getByTestId("chart-range-12h").hasAttribute("disabled")).toBe(false));

    // V2 点击 12h -> 300s 粒度
    fireEvent.click(screen.getByTestId("chart-range-12h"));
    await waitFor(() => expect(latestQuery().searchParams.get("hours")).toBe("12"));
    expect(latestQuery().searchParams.get("interval_seconds")).toBe("300");
    await waitFor(() => expect(window.location.search).toContain("hours=12"));

    // 切至 72h -> 900s 粒度
    await waitFor(() => expect(screen.getByTestId("chart-range-72h").hasAttribute("disabled")).toBe(false));
    fireEvent.click(screen.getByTestId("chart-range-72h"));
    await waitFor(() => expect(latestQuery().searchParams.get("hours")).toBe("72"));
    expect(latestQuery().searchParams.get("interval_seconds")).toBe("900");

    // 切回原版 V1 点击 24h -> 300s 粒度，再点 7d -> 3600s 粒度
    fireEvent.click(screen.getByText("原版", { exact: true }));
    await waitFor(() => expect(document.querySelector(".pair-spread-chart")).toBeTruthy());
    await waitFor(() => expect(screen.getByTestId("chart-range-24h").hasAttribute("disabled")).toBe(false));
    fireEvent.click(screen.getByTestId("chart-range-24h"));
    await waitFor(() => expect(latestQuery().searchParams.get("hours")).toBe("24"));
    expect(latestQuery().searchParams.get("interval_seconds")).toBe("300");

    await waitFor(() => expect(screen.getByTestId("chart-range-7d").hasAttribute("disabled")).toBe(false));
    fireEvent.click(screen.getByTestId("chart-range-7d"));
    await waitFor(() => expect(latestQuery().searchParams.get("hours")).toBe("168"));
    expect(latestQuery().searchParams.get("interval_seconds")).toBe("3600");
    expect((screen.getByRole("spinbutton", { name: "查询小时" }) as HTMLInputElement).value).toBe("168");

    // 30d & 90d 快捷范围 (#T046 / #T067)
    await waitFor(() => expect(screen.getByTestId("chart-range-30d").hasAttribute("disabled")).toBe(false));
    fireEvent.click(screen.getByTestId("chart-range-30d"));
    await waitFor(() => expect(latestQuery().searchParams.get("hours")).toBe("720"));
    expect(latestQuery().searchParams.get("interval_seconds")).toBe("3600");
    expect((screen.getByRole("spinbutton", { name: "查询小时" }) as HTMLInputElement).value).toBe("720");

    await waitFor(() => expect(screen.getByTestId("chart-range-90d").hasAttribute("disabled")).toBe(false));
    fireEvent.click(screen.getByTestId("chart-range-90d"));
    await waitFor(() => expect(latestQuery().searchParams.get("hours")).toBe("2160"));
    expect(latestQuery().searchParams.get("interval_seconds")).toBe("14400");
    expect((screen.getByRole("spinbutton", { name: "查询小时" }) as HTMLInputElement).value).toBe("2160");
  });

  it("shows shortfall tag in context row for truncated history, hides it on full window, and fills V1 left funding edge without hatch (#T044/#T045)", async () => {
    localStorage.setItem("pair-chart-version", "v1");
    window.history.replaceState({}, "", "/?page=pair-monitor&leg1_exchange=gate&leg1_market_type=future&leg1_symbol=OPENAIUSDT&leg2_exchange=hyperliquid&leg2_market_type=future&leg2_dex=xyz&leg2_symbol=OPENAIUSDT&hours=72&interval_seconds=900");
    let returnFull = false;
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL) => {
      const url = new URL(String(input), "http://localhost");
      requests.push(url);
      if (url.pathname.endsWith("/pair-spread/presets")) return Response.json([]);
      if (url.pathname.endsWith("/pair-spread/hyperliquid-markets")) {
        return Response.json([
          { dex: "xyz", full_name: "XYZ DEX", assets: [{ raw_symbol: "xyz:OPENAI", symbol: "OPENAIUSDT", base: "OPENAI", delisted: false }] }
        ]);
      }
      if (url.pathname.endsWith("/pair-spread/funding-records/status")) return Response.json({ watched: false, item: null, samples: [], warnings: [] });
      if (url.pathname.endsWith("/pair-spread/query")) {
        const result = chartFixture();
        result.leg1 = { exchange: "gate", market_type: "future", symbol: "OPENAIUSDT" };
        result.leg2 = { exchange: "hyperliquid", market_type: "future", dex: "xyz", symbol: "OPENAIUSDT" };
        result.hours = 72;
        result.interval_seconds = 900;
        result.interval_minutes = 15;
        result.realtime_funding = [];
        if (returnFull) {
          result.first_seen_at = "2026-12-22T19:00:00Z";
          result.last_seen_at = "2026-12-25T19:00:00Z";
          result.points = [
            { bucket_at: result.first_seen_at, leg1_close: 100, leg2_close: 101, spread_abs: 1, spread_pct: 1 },
            { bucket_at: result.last_seen_at, leg1_close: 100, leg2_close: 101, spread_abs: 1, spread_pct: 1 }
          ];
          result.warnings = [];
        } else {
          result.first_seen_at = "2026-12-24T14:30:00Z";
          result.last_seen_at = "2026-12-25T11:18:00Z";
          result.points = [
            { bucket_at: "2026-12-24T14:30:00Z", leg1_close: 100, leg2_close: 101, spread_abs: 1, spread_pct: 1 },
            { bucket_at: "2026-12-25T00:00:00Z", leg1_close: 100, leg2_close: 101, spread_abs: 1, spread_pct: 1 },
            { bucket_at: "2026-12-25T11:18:00Z", leg1_close: 100, leg2_close: 101, spread_abs: 1, spread_pct: 1 }
          ];
          result.funding_history = [
            { exchange: "gate", symbol: "OPENAIUSDT", funding_time: "2026-12-25T00:00:00Z", funding_rate_pct: -0.05 },
            { exchange: "hyperliquid", dex: "xyz", symbol: "OPENAIUSDT", funding_time: "2026-12-25T00:00:00Z", funding_rate_pct: 0.02 }
          ];
          result.funding_anchors = [
            { exchange: "gate", symbol: "OPENAIUSDT", funding_time: "2026-12-24T08:00:00Z", funding_rate_pct: -0.04 },
            { exchange: "hyperliquid", dex: "xyz", symbol: "OPENAIUSDT", funding_time: "2026-12-24T14:00:00Z", funding_rate_pct: 0.01 }
          ];
          result.warnings = ["请求3天，最早可对齐K线为2026-12-24 22:30（右腿 hyperliquid(xyz) 最早 2026-12-24 22:30），已按可获取数据展示。"];
        }
        return Response.json(result);
      }
      if (url.pathname.endsWith("/premium-index/query")) {
        const exchange = url.searchParams.get("exchange") ?? "gate";
        return Response.json(premiumSideFixture(exchange, "OPENAIUSDT", []));
      }
      return Response.json({});
    }));

    render(<PairMonitorPage />);
    const tag = await screen.findByTestId("pair-history-shortfall-tag");
    expect(tag.textContent).toContain("实际仅 20.8h（右腿 hl:xyz 最早 12-24 22:30）");
    expect(screen.getByTestId("pair-v1-funding-pane")).toBeTruthy();
    expect(document.querySelector(".pair-v1-no-funding-gap")).toBeNull();
    // 切换满窗后不应再误报
    returnFull = true;
    fireEvent.click(screen.getByTestId("chart-range-72h"));
    await waitFor(() => expect(screen.queryByTestId("pair-history-shortfall-tag")).toBeNull());
  });

  it("does not falsely flag full-window coarse-interval queries (e.g. 6h with 4h buckets) as shortfall", async () => {
    window.history.replaceState({}, "", "/?page=pair-monitor&leg1_exchange=binance&leg1_market_type=future&leg1_symbol=BTCUSDT&leg2_exchange=bitget&leg2_market_type=future&leg2_symbol=BTCUSDT&hours=6&interval_seconds=14400");
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL) => {
      const url = new URL(String(input), "http://localhost");
      if (url.pathname.endsWith("/pair-spread/presets")) return Response.json([]);
      if (url.pathname.endsWith("/pair-spread/funding-records/status")) return Response.json({ watched: false, item: null, samples: [], warnings: [] });
      if (url.pathname.endsWith("/pair-spread/query")) {
        const result = chartFixture();
        result.hours = 6;
        result.interval_seconds = 14400;
        result.interval_minutes = 240;
        result.first_seen_at = "2026-12-25T12:00:00Z";
        result.last_seen_at = "2026-12-25T12:00:00Z";
        result.points = [{ bucket_at: "2026-12-25T12:00:00Z", leg1_close: 100, leg2_close: 101, spread_abs: 1, spread_pct: 1 }];
        result.warnings = [];
        return Response.json(result);
      }
      if (url.pathname.endsWith("/premium-index/query")) {
        return Response.json(premiumSideFixture(url.searchParams.get("exchange") ?? "binance", "BTCUSDT", []));
      }
      return Response.json({});
    }));

    render(<PairMonitorPage />);
    await waitFor(() => expect(screen.getByTestId("pair-chart-v2")).toBeTruthy());
    expect(screen.queryByTestId("pair-history-shortfall-tag")).toBeNull();
  });

  it("preserves explicit Hyperliquid dex=io when canonical OPENAIUSDT only matches raw xyz:OPENAI (#T048)", async () => {
    window.history.replaceState(
      {},
      "",
      "/?page=pair-monitor&leg1_exchange=gate&leg1_market_type=future&leg1_symbol=OPENAIUSDT&leg2_exchange=hyperliquid&leg2_market_type=future&leg2_dex=io&leg2_symbol=OPENAIUSDT&hours=4&interval_seconds=60"
    );
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL) => {
      const url = new URL(String(input), "http://localhost");
      requests.push(url);
      if (url.pathname.endsWith("/pair-spread/presets")) return Response.json([]);
      if (url.pathname.endsWith("/pair-spread/funding-records/status")) return Response.json({ watched: false, item: null, samples: [], warnings: [] });
      if (url.pathname.endsWith("/pair-spread/hyperliquid-markets")) {
        return Response.json([
          { dex: "io", full_name: "IO DEX", assets: [{ raw_symbol: "io:OAI", symbol: "OAIUSDT", base: "OAI", delisted: false }] },
          { dex: "xyz", full_name: "XYZ DEX", assets: [{ raw_symbol: "xyz:OPENAI", symbol: "OPENAIUSDT", base: "OPENAI", delisted: false }] }
        ]);
      }
      if (url.pathname.endsWith("/pair-spread/query")) {
        const result = chartFixture();
        result.leg1 = { exchange: "gate", market_type: "future", symbol: "OPENAIUSDT" };
        result.leg2 = { exchange: "hyperliquid", market_type: "future", dex: url.searchParams.get("leg2_dex") ?? "io", symbol: "OPENAIUSDT" };
        result.hours = Number(url.searchParams.get("hours"));
        result.interval_seconds = Number(url.searchParams.get("interval_seconds"));
        result.interval_minutes = result.interval_seconds / 60;
        return Response.json(result);
      }
      if (url.pathname.endsWith("/premium-index/query")) {
        return Response.json(premiumSideFixture(url.searchParams.get("exchange") ?? "gate", "OPENAIUSDT", []));
      }
      return Response.json({});
    }));

    render(<PairMonitorPage />);
    await waitFor(() => expect(latestQuery().searchParams.get("leg2_dex")).toBe("io"));
    fireEvent.click(screen.getByTestId("chart-range-72h"));
    await waitFor(() => expect(latestQuery().searchParams.get("hours")).toBe("72"));
    expect(latestQuery().searchParams.get("leg2_dex")).toBe("io");
    fireEvent.click(screen.getByTestId("chart-range-30d"));
    await waitFor(() => expect(latestQuery().searchParams.get("hours")).toBe("720"));
    expect(latestQuery().searchParams.get("leg2_dex")).toBe("io");
  });
});
