import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { OptionsOrderBookResponse, OptionsPutScanResponse, PutContract } from "../api/optionsPut";
import { AppShell } from "../components/AppShell";
import { OptionsPutPage } from "./OptionsPutPage";

const storageKey = "taoli1:options-put-filters.v1";
const asOf = Date.UTC(2026, 11, 6, 3, 0);
const expiry = "2026-12-18";
const symbol = "BTC-261218-50000-P";
const fallbackSymbol = "BTC-261218-45000-P";
const hit: PutContract = {
  symbol, expiry_date: expiry, expiry_ms: Date.UTC(2026, 11, 18, 8), expiry_type: "weekly",
  is_major_expiry: true, dte_days: 12, strike: 50_000, unit: 1,
  min_qty: 0.01, max_qty: 100, step_size: 0.01, tick_size: 0.1,
  bid: 310, ask: 320, mid: 315, mark: 316, last: 314, premium: 310,
  mark_iv: 0.63, bid_iv: 0.62, ask_iv: 0.64, atm_iv: 0.58, skew_abs: 0.05,
  bid_skew_abs: 0.04, skew_ratio: 1.0862, term_spread_vs_30d: 0.04,
  abs_delta: 0.25, delta: -0.25, theta: -12, gamma: 0.000045, vega: 14,
  volume: 6, amount: 2000, trade_count: 2, open_interest: 12, open_interest_usd: 3800,
  collateral_per_contract: 50_000, collateral_used_usdt: 50_000, idle_usdt: 0, sell_qty: 1,
  fee_per_contract: 14.4, fee_cap_applied: false, fee_drag_pct: 4.65, net_premium_per_contract: 295.6,
  gross_period_roi_pct: 0.62, net_period_roi_pct: 0.5912, gross_apr_pct: 18.86, net_apr_pct: 17.98,
  daily_yield_per_contract: 24.63, capital_daily_yield_usdt: 24.63, total_net_premium_usdt: 295.6,
  gross_breakeven: 49_690, net_breakeven: 49_704.4, otm_pct: 16.67,
  safety_cushion_pct: 17.16, spread_pct: 3.125, bid_vs_mark_pct: -1.9, suggested_limit_price: 315,
  score: 84, score_components: { yield: 82, safety: 90, vol: 75, liquidity: 85, expiry: 92 },
  flags: [], meets_filter: true, meets_target_price: true, dual_invest_apr_pct: null
};

const fallback: PutContract = {
  ...hit, symbol: fallbackSymbol, strike: 45_000, collateral_per_contract: 45_000, net_breakeven: 44_704.4,
  score: 71, meets_filter: false, meets_target_price: false
};

function scanResponse(query: URLSearchParams): OptionsPutScanResponse {
  const mode = query.get("pyramid_mode") ?? "same_expiry";
  const underlying = query.get("underlying") ?? "BTC";
  const basis = query.get("price_basis");
  return {
    exchange: "binance", underlying, as_of_ms: asOf, index_time_ms: asOf,
    index_price: underlying === "ETH" ? 3000 : 60_000,
    price_basis: basis === "mark" || basis === "mid" ? basis : "bid",
    stale: true, partial_warnings: ["持仓量暂不可用"], anchor_30d_atm_iv: 0.54,
    term_structure: [{
      expiry_date: expiry, expiry_ms: hit.expiry_ms, expiry_type: "weekly", is_major_expiry: true,
      dte_days: 12, atm_iv: 0.58, put_25d_iv: 0.63, term_spread_vs_30d: 0.04, structure_signal: "backwardation"
    }],
    contracts: [fallback, hit],
    recommendations: {
      conservative: { contract: hit, fallback_contract: null, note: "满足该档全部筛选条件" },
      balanced: { contract: null, fallback_contract: fallback, note: "仅供对照，未满足：档位 Delta" },
      aggressive: { contract: null, fallback_contract: null, note: "无有效买盘且可担保的候选合约" }
    },
    matrix: {
      expiries: [expiry], strikes: ["50000", "45000", "40000"],
      cells: {
        [`${expiry}|50000`]: { ...hit, capital_daily_yield_usdt: 29.56 },
        [`${expiry}|45000`]: fallback
      }
    },
    pyramid: {
      mode, layers: [
        { symbol, expiry_date: expiry, strike: 50_000, unit: 1, budget_usdt: 25_000, sell_qty: 0.5,
          collateral_used_usdt: 25_000, total_net_premium_usdt: 147.8, capital_daily_yield_usdt: 12.315 },
        { symbol: fallbackSymbol, expiry_date: expiry, strike: 45_000, unit: 1, budget_usdt: 25_000, sell_qty: 0.5,
          collateral_used_usdt: 22_500, total_net_premium_usdt: 147.8, capital_daily_yield_usdt: 12.315 }
      ],
      collateral_used_usdt: 47_500, idle_usdt: 2500, total_net_premium_usdt: 295.6,
      capital_daily_yield_usdt: 24.63, notes: ["符合条件的到期日或不同行权价不足，已缩减层数"]
    }
  };
}

const depth: OptionsOrderBookResponse = {
  exchange: "binance", underlying: "BTC", symbol, as_of_ms: asOf,
  bids: [[310, 0.4], [300, 0.3]], asks: [[320, 0.5]],
  sell_qty: 1, fillable_at_bid1: false, filled_qty: 0.7, estimated_fill_vwap: 305.714, depth_coverage_ratio: 0.7
};

let scanCalls: URL[];
let depthCalls: URL[];

beforeEach(() => {
  window.history.replaceState(null, "", "/");
  window.localStorage.clear();
  scanCalls = [];
  depthCalls = [];
  vi.stubGlobal("fetch", vi.fn(async (input: string) => {
    const url = new URL(input);
    if (url.pathname === "/api/options/put/scan") {
      scanCalls.push(url);
      return Response.json(scanResponse(url.searchParams));
    }
    if (url.pathname === "/api/options/put/depth") {
      depthCalls.push(url);
      return Response.json(depth);
    }
    if (url.pathname === "/api/features") return Response.json({ disabled: [] });
    throw new Error(`意外请求 ${url.pathname}`);
  }));
});

afterEach(() => {
  vi.useRealTimers();
  vi.unstubAllGlobals();
});

function lastScan() {
  return Object.fromEntries(scanCalls[scanCalls.length - 1].searchParams);
}

describe("期权卖 Put 工作台", () => {
  it("加载默认扫描，展示期限结构、新鲜度、命中与回退，并可显示未通过合约", async () => {
    const user = userEvent.setup();
    render(<OptionsPutPage />);
    expect(screen.getAllByText("正在扫描行情…").length).toBeGreaterThan(0);
    expect(await screen.findByText("60,000 USDT")).toBeTruthy();
    expect(lastScan()).toMatchObject({
      underlying: "BTC", price_basis: "bid", capital_usdt: "50000", min_dte_days: "5",
      max_dte_days: "30", max_spread_pct: "5", min_premium_usdt: "200", min_abs_delta: "0.15",
      max_abs_delta: "0.35", fee_rate: "0.00024", fee_cap_ratio: "0.1", otm_only: "true",
      only_major_expiries: "false", pyramid_mode: "same_expiry", pyramid_weights: "20,30,50"
    });
    expect(lastScan()).not.toHaveProperty("target_buy_price");
    expect(screen.getByText("行情陈旧")).toBeTruthy();
    expect(screen.getByText("周五周度")).toBeTruthy();
    expect(screen.getByText("近月倒挂红利")).toBeTruthy();
    expect(screen.getByText("30D ATM IV 锚点 54%")).toBeTruthy();
    await user.click(screen.getByRole("button", { name: /部分行情缺失/ }));
    expect(screen.getByText("持仓量暂不可用")).toBeTruthy();

    const recommendations = within(screen.getByRole("region", { name: "三档推荐" }));
    expect(recommendations.getByText("稳健收租")).toBeTruthy();
    expect(recommendations.getByText("均衡接货")).toBeTruthy();
    expect(recommendations.getByText("积极高息")).toBeTruthy();
    expect(recommendations.getByText("命中", { exact: true })).toBeTruthy();
    expect(recommendations.getAllByText("1.00").length).toBeGreaterThan(0);
    expect(recommendations.getAllByText("实得日薪（USDT）")).toHaveLength(2);
    expect(recommendations.getByText("仅供对照，未满足：档位 Delta")).toBeTruthy();
    expect(recommendations.getByRole("button", { name: `回退 · ${fallbackSymbol}` })).toBeTruthy();
    expect(recommendations.getByText("无有效买盘且可担保的候选合约")).toBeTruthy();
    await user.hover(recommendations.getByRole("button", { name: "稳健收租评分拆解" }));
    for (const score of ["收益 82 / 100", "安全 90 / 100", "波动率溢价 75 / 100", "流动性 85 / 100", "到期日 92 / 100"]) {
      expect(await screen.findByText(score)).toBeTruthy();
    }

    const list = within(screen.getByRole("region", { name: "优选合约" }));
    expect(list.getByRole("button", { name: symbol })).toBeTruthy();
    expect(list.queryByRole("button", { name: fallbackSymbol })).toBeNull();
    await user.click(list.getByRole("checkbox", { name: "同时查看未通过筛选的合约" }));
    expect(list.getAllByRole("row")[1].textContent).toContain(symbol);
    expect(list.getByRole("button", { name: fallbackSymbol })).toBeTruthy();
  });

  it("提交核心和高级筛选后请求，清空目标价后省略该参数，手动刷新带 force", async () => {
    const user = userEvent.setup();
    render(<OptionsPutPage />);
    await screen.findByText("60,000 USDT");
    await user.click(screen.getByRole("radio", { name: "ETH" }));
    await screen.findByText("3,000 USDT");
    await user.click(screen.getByRole("radio", { name: "标记价 Mark" }));
    await screen.findByText("收益按所选价格估算 · 可成交报价见买盘");

    const target = screen.getByRole("spinbutton", { name: "心理目标接货价（USDT）" });
    const capital = screen.getByRole("spinbutton", { name: "抄底资金（USDT）" });
    const count = scanCalls.length;
    fireEvent.change(target, { target: { value: "2700" } });
    fireEvent.change(capital, { target: { value: "80000" } });
    await user.click(screen.getByRole("button", { name: /高级筛选/ }));
    fireEvent.change(screen.getByRole("spinbutton", { name: "交易费率（%）" }), { target: { value: "0.03" } });
    await user.click(screen.getByRole("checkbox", { name: "仅看周五/月底/季度主力到期日" }));
    expect(scanCalls).toHaveLength(count);
    await user.click(screen.getByRole("button", { name: "应用筛选" }));
    await waitFor(() => expect(lastScan()).toMatchObject({
      underlying: "ETH", price_basis: "mark", target_buy_price: "2700", capital_usdt: "80000",
      fee_rate: "0.0003", only_major_expiries: "true"
    }));
    fireEvent.change(target, { target: { value: "" } });
    await user.click(screen.getByRole("button", { name: "应用筛选" }));
    await waitFor(() => expect(lastScan()).not.toHaveProperty("target_buy_price"));
    await user.click(screen.getByRole("button", { name: "立即刷新" }));
    await waitFor(() => expect(lastScan().force).toBe("true"));

    fireEvent.change(screen.getByRole("spinbutton", { name: "最短到期天数" }), { target: { value: "31" } });
    await user.click(screen.getByRole("button", { name: "应用筛选" }));
    expect(await screen.findByText("到期天数与 |Delta| 的下限须小于或等于上限。")).toBeTruthy();
    expect(lastScan().min_dte_days).toBe("5");
    await user.click(screen.getByRole("button", { name: "恢复默认" }));
    await waitFor(() => expect(lastScan()).toMatchObject({ underlying: "BTC", fee_rate: "0.00024", capital_usdt: "50000", price_basis: "bid" }));
  });

  it("切换矩阵五项指标，点击单元格进入抽屉，仅在请求时获取盘口", async () => {
    const user = userEvent.setup();
    render(<OptionsPutPage />);
    await screen.findByText("60,000 USDT");
    await user.click(screen.getByRole("tab", { name: "跨到期日矩阵" }));
    const matrix = within(screen.getByRole("region", { name: "跨到期日热力矩阵" }));
    expect(matrix.getByRole("columnheader", { name: "50,000" })).toBeTruthy();
    expect(matrix.getByRole("rowheader", { name: expiry })).toBeTruthy();
    expect(matrix.getByRole("button", { name: /50000 .*净年化 APR 17.98%/ })).toBeTruthy();
    for (const [metric, cell] of [
      ["单张日薪", /50000 .*单张日薪 24.63/],
      ["资金日薪", /50000 .*资金日薪 29.56/],
      ["IV & Skew", /50000 .*IV & Skew 63% Skew \+5 个百分点/],
      ["净接货成本", /50000 .*净接货成本 49,704.4/]
    ] as const) {
      await user.click(matrix.getByRole("radio", { name: metric }));
      expect(matrix.getByRole("button", { name: cell })).toBeTruthy();
    }
    await user.click(matrix.getByRole("button", { name: /50000 .*净接货成本/ }));
    const dialog = within(await screen.findByRole("dialog", { name: symbol }));
    expect(dialog.getByText("Gamma")).toBeTruthy();
    expect(dialog.getByText("权利金的 10% 上限（USDT）")).toBeTruthy();
    expect(dialog.getByText(/15:30.*0.015%/)).toBeTruthy();
    expect(depthCalls).toHaveLength(0);
    await user.click(dialog.getByRole("button", { name: "查看 10 档盘口" }));
    expect(await dialog.findByText("40% · 买一不足")).toBeTruthy();
    expect(dialog.getByText("70%")).toBeTruthy();
    expect(dialog.getByText("305.714")).toBeTruthy();
    expect(dialog.getByRole("table", { name: "买盘" })).toBeTruthy();
    expect(dialog.getByRole("table", { name: "卖盘" })).toBeTruthy();
    expect(depthCalls).toHaveLength(1);
    expect(Object.fromEntries(depthCalls[0].searchParams)).toEqual({
      symbol, exchange: "binance", underlying: "BTC", limit: "10", sell_qty: "1"
    });
  });

  it("更新阶梯模式、预设与自定义权重，并展示组合结果和分层提示", async () => {
    const user = userEvent.setup();
    render(<OptionsPutPage />);
    await screen.findByText("60,000 USDT");
    await user.click(screen.getByRole("tab", { name: "金字塔阶梯" }));
    const ladder = within(screen.getByRole("region", { name: "金字塔分批阶梯" }));
    expect(ladder.getByText("47,500")).toBeTruthy();
    expect(ladder.getByText("2,500")).toBeTruthy();
    expect(ladder.getByText("47,204.4")).toBeTruthy();
    expect(ladder.getByText("18.93%")).toBeTruthy();
    expect(ladder.getByText("符合条件的到期日或不同行权价不足，已缩减层数")).toBeTruthy();
    await user.click(ladder.getByRole("radio", { name: "跨到期日" }));
    await waitFor(() => expect(lastScan().pyramid_mode).toBe("staggered_expiry"));
    await user.click(ladder.getByRole("button", { name: "15,25,30,30" }));
    await waitFor(() => expect(lastScan().pyramid_weights).toBe("15,25,30,30"));

    const custom = ladder.getByRole("textbox", { name: "自定义比例" });
    const count = scanCalls.length;
    fireEvent.change(custom, { target: { value: "0,100" } });
    await user.click(ladder.getByRole("button", { name: "应用比例" }));
    expect(ladder.getByText(/请输入 2 至 5 个/)).toBeTruthy();
    expect(scanCalls).toHaveLength(count);
    fireEvent.change(custom, { target: { value: "25, 75" } });
    await user.click(ladder.getByRole("button", { name: "应用比例" }));
    await waitFor(() => expect(lastScan()).toMatchObject({ pyramid_mode: "staggered_expiry", pyramid_weights: "25,75" }));
  });

  it("保存已应用的筛选与刷新偏好，重新打开后恢复", async () => {
    const user = userEvent.setup();
    const { unmount } = render(<OptionsPutPage />);
    await screen.findByText("60,000 USDT");
    await user.click(screen.getByRole("radio", { name: "ETH" }));
    await screen.findByText("3,000 USDT");
    await user.click(screen.getByRole("switch", { name: "自动刷新（20 秒）" }));
    fireEvent.change(screen.getByRole("spinbutton", { name: "心理目标接货价（USDT）" }), { target: { value: "2600" } });
    await user.click(screen.getByRole("button", { name: "应用筛选" }));
    await waitFor(() => expect(JSON.parse(window.localStorage.getItem(storageKey) ?? "{}")).toMatchObject({
      underlying: "ETH", target_buy_price: 2600, autoRefresh: false
    }));
    unmount();
    scanCalls.length = 0;
    render(<OptionsPutPage />);
    await screen.findByText("3,000 USDT");
    expect(lastScan()).toMatchObject({ underlying: "ETH", target_buy_price: "2600" });
    expect(screen.getByRole("switch", { name: "自动刷新（20 秒）" }).getAttribute("aria-checked")).toBe("false");
    expect((screen.getByRole("spinbutton", { name: "心理目标接货价（USDT）" }) as HTMLInputElement).value).toBe("2600");
  });

  it("损坏的偏好 JSON 回退到默认设置", async () => {
    window.localStorage.setItem(storageKey, "{broken");
    render(<OptionsPutPage />);
    await screen.findByText("60,000 USDT");
    expect(lastScan()).toMatchObject({ underlying: "BTC", price_basis: "bid", capital_usdt: "50000" });
  });

  it("在旧版自定义菜单的资金费率入口后插入页面，并使用低调主题", async () => {
    window.history.replaceState(null, "", "/?page=options-put");
    window.localStorage.setItem("taoli1:navigation-order.v1", JSON.stringify(["instrument", "funding", "dashboard"]));
    window.localStorage.setItem("taoli1:appearance-mode", "quiet");
    window.localStorage.setItem("taoli1:floating-watch-visible.v1", "0");
    render(<AppShell />);
    expect(await screen.findByText("60,000 USDT")).toBeTruthy();
    expect(screen.getAllByRole("menuitem").slice(0, 4).map((item) => item.textContent)).toEqual([
      "标的查询", "资金费率套利", "期权卖 Put", "实时机会"
    ]);
    const page = screen.getByRole("heading", { name: "期权卖 Put" }).closest<HTMLElement>(".options-put-page");
    expect(page?.style.getPropertyValue("--options-put-primary")).toBe("#586b66");
  });

  it("后台静默暂停，回到前台恢复扫描与 20 秒间隔", async () => {
    vi.useFakeTimers({ toFake: ["setInterval", "clearInterval"] });
    const visibility = vi.spyOn(document, "visibilityState", "get").mockReturnValue("visible");
    await act(async () => { render(<OptionsPutPage />); });
    expect(scanCalls).toHaveLength(1);
    visibility.mockReturnValue("hidden");
    await act(async () => { await vi.advanceTimersByTimeAsync(40_000); });
    expect(scanCalls).toHaveLength(1);
    visibility.mockReturnValue("visible");
    await act(async () => { document.dispatchEvent(new Event("visibilitychange")); });
    expect(scanCalls).toHaveLength(2);
    await act(async () => { await vi.advanceTimersByTimeAsync(20_000); });
    expect(scanCalls).toHaveLength(3);
    expect(lastScan()).not.toHaveProperty("force");
    visibility.mockRestore();
  });
});
