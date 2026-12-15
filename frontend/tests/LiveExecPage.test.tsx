import { act, cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { createChart, HistogramSeries } from "lightweight-charts";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { AUTH_REQUIRED_EVENT } from "../src/api/auth";
import { LiveExecPage } from "../src/pages/LiveExecPage";
import { resetWindowFocusForTest } from "../src/utils/pageVisibility";
import {
  isUnfilledCancelTrade,
  mergeDisplayCatalog,
  resetLiveExecDisplayCatalogCacheForTest,
  resolveAlertReasonLabel,
  resolveExitReasonLabel,
} from "../src/pages/liveExec/liveExecDisplay";
import { chartMocks } from "../src/components/pairChartV2/chartTestUtils";
import { liveFixtures, trade } from "./liveExecFixtures";

import { fixtures as adminFixtures } from "./liveExecAdminFixtures";

let requests: URL[];
let fetchMock: ReturnType<typeof vi.fn>;
const flush = async () => { await act(async () => { for (let i = 0; i < 20; i++) await Promise.resolve(); }); };
const count = (path: string) => requests.filter(url => url.pathname.endsWith(`/${path}`)).length;
const adminCounts = () => ["config", "universe", "mappings", "config/audit", "external-positions"].map(count);
function visibility(value: "hidden" | "visible") {
  Object.defineProperty(document, "visibilityState", { configurable: true, value });
  fireEvent(document, new Event("visibilitychange"));
}

const metricTitles = ["开仓基准（bp）", "开仓超额价差（bp）", "预估两小时资金费成本（bp）",
  "开仓盘口时间差（毫秒）", "平仓盘口时间差（毫秒）"];
const snapshotFields = ["baseline_bps", "excess_bps", "funding_cost_bps", "open_book_skew_ms", "close_book_skew_ms"];
const pairCountLabels = ["基准预热完成数", "结构性拉黑数", "冷却数"];
const skipLabels = ["盘口不同步", "盘口陈旧", "资金费率未通过", "基准不平坦", "非单一所异常", "交易所不足"];

function descriptionValue(label: string): string | null | undefined {
  return screen.getByText(label).closest(".ant-descriptions-item")?.querySelector(".ant-descriptions-item-content")?.firstChild?.textContent;
}

function switchToWide(section: string) {
  const card = screen.getByText(section).closest<HTMLElement>(".ant-card")!;
  fireEvent.click(within(card).getByText("完整宽表"));
}

function metricValues(section: string, rowKey: string) {
  const card = screen.getByText(section).closest<HTMLElement>(".ant-card")!;
  const row = card.querySelector<HTMLTableRowElement>(`tr[data-row-key="${rowKey}"]`)!;
  return metricTitles.map(title => {
    const header = within(card).getByRole("columnheader", { name: title }) as HTMLTableCellElement;
    return row.cells[header.cellIndex].textContent;
  });
}

beforeEach(() => {
  resetLiveExecDisplayCatalogCacheForTest();
  resetWindowFocusForTest();
  vi.useFakeTimers();
  vi.setSystemTime(new Date("2026-11-11T08:00:00Z"));
  visibility("visible");
  requests = [];
  chartMocks.length = 0;
  vi.mocked(createChart).mockClear();
  fetchMock = vi.fn(async (input: string) => {
    const url = new URL(input);
    requests.push(url);
    if (url.pathname === "/api/auth/sessions") return { ok: true, status: 200, json: async () => [{ current: true }] };
    const path = url.pathname.replace("/api/live-exec/", "");
    const data = adminFixtures[path as keyof typeof adminFixtures] ?? liveFixtures[path as keyof typeof liveFixtures];
    return { ok: true, status: 200, json: async () => ({ available: true, data }) };
  });
  vi.stubGlobal("fetch", fetchMock);
});

afterEach(() => { cleanup(); resetLiveExecDisplayCatalogCacheForTest(); resetWindowFocusForTest(); vi.useRealTimers(); vi.unstubAllGlobals(); visibility("visible"); });

describe("实盘契约页面", () => {
  it("renders opening snapshots separately from actual PnL and order timing", async () => {
    render(<LiveExecPage />); await flush();
    switchToWide("当前持仓");
    switchToWide("已平仓记录");
    expect(metricValues("当前持仓", "p1")).toEqual(["20.00", "20.10", "1.00", "250", "—"]);
    expect(metricValues("已平仓记录", "t1")).toEqual(["-7.25", "28.35", "0.00", "0", "2300"]);
    expect(screen.getByText("0.15 USD / 15.00 bp")).toBeTruthy();
    expect(screen.getByText("12 / 230")).toBeTruthy();
    expect(screen.getByText(/开仓超额价差尚未扣除费用/)).toBeTruthy();
    expect(screen.getByText(/盘口时间差不代表订单发送或成交时间差/)).toBeTruthy();
  });

  it("renders all pair counts and cumulative skip reasons with Chinese explanations", async () => {
    render(<LiveExecPage />); await flush();
    expect(pairCountLabels.map(descriptionValue)).toEqual(["12", "2", "1"]);
    skipLabels.forEach((label, index) => {
      expect(descriptionValue(label)).toBe(String([2, 1, 3, 4, 5, 6][index]));
    });
    for (const explanation of [
      "两腿盘口的采样时间相差过大",
      "最新盘口已超过有效时间",
      "两腿资金费差或费率未通过开仓条件",
      "历史基准偏移或波动过大",
      "未发现仅一家交易所的价格偏离",
      "可用于比价的有效参考交易所数量不足",
    ]) expect(screen.getByText(explanation)).toBeTruthy();
    expect(screen.getByText(/三项可能重叠，不表示可立即开仓/)).toBeTruthy();
    expect(screen.getByText(/累计放弃机会数（含影子模式），跨日和重启保留/)).toBeTruthy();
  });

  it("uses effective program risk limits after admin changes and shows round eight skip counts", async () => {
    const original = fetchMock.getMockImplementation()!;
    fetchMock.mockImplementation((input: string) => input.endsWith("/summary")
      ? Promise.resolve({ ok: true, status: 200, json: async () => ({ available: true, data: {
        ...liveFixtures.summary, config_version: 8, effective_risk_limits: {
          max_equity_drop_usd: 50, daily_loss_stop_usd: 5, total_loss_stop_usd: 20,
        }, opening_skip_counts: { size_too_small: 1, oi_missing: 2, mapping_ratio_mismatch: 3,
          volume_too_low: 4, volume_unknown: 5, category_unconfirmed: 6 },
      } }) }) : original(input));
    render(<LiveExecPage />); await flush();
    expect(screen.getByTestId("live-program-risk").textContent).toContain("50.00 USD");
    expect(screen.getByTestId("live-account-crossex").textContent).not.toContain("/ 50.00 USD");
    expect(descriptionValue("当前配置版本")).toBe("8");
    ["定量不足", "缺少有效OI", "映射价格比不符", "成交额不足", "成交额未知", "类别未确认"].forEach((label, i) => {
      expect(descriptionValue(label)).toBe(String(i + 1));
    });
  });

  it.each(["missing", "null"])("shows dashes for %s new fields from older services", async variant => {
    fetchMock.mockImplementation(async (input: string) => {
      const path = new URL(input).pathname.split("/").pop() as keyof typeof liveFixtures;
      let data: unknown = liveFixtures[path];
      if (path === "summary") {
        const row: Record<string, unknown> = { ...liveFixtures.summary };
        for (const key of ["baseline_ready_pairs", "structural_spread_pairs", "cooldown_pairs", "opening_skip_counts"]) {
          if (variant === "missing") delete row[key]; else row[key] = null;
        }
        data = row;
      } else if (path === "positions" || path === "trades") {
        data = liveFixtures[path].map(item => {
          const row: Record<string, unknown> = { ...item };
          for (const key of snapshotFields) {
            if (variant === "missing") delete row[key]; else row[key] = null;
          }
          return row;
        });
      }
      return { ok: true, status: 200, json: async () => ({ available: true, data }) };
    });
    render(<LiveExecPage />); await flush();
    switchToWide("当前持仓");
    switchToWide("已平仓记录");
    expect(pairCountLabels.map(descriptionValue)).toEqual(["—", "—", "—"]);
    expect(skipLabels.map(descriptionValue)).toEqual(Array(6).fill("—"));
    expect(metricValues("当前持仓", "p1")).toEqual(Array(5).fill("—"));
    expect(metricValues("已平仓记录", "t1")).toEqual(Array(5).fill("—"));
    expect(screen.queryByText(/实盘服务未连接/)).toBeNull();
    expect(screen.getByText("0.15 USD / 15.00 bp")).toBeTruthy();
  });

  it("keeps zero counts and handles partially missing skip reasons", async () => {
    fetchMock.mockImplementation(async (input: string) => {
      const path = new URL(input).pathname.split("/").pop() as keyof typeof liveFixtures;
      const data = path === "summary" ? { ...liveFixtures.summary, baseline_ready_pairs: 0,
        structural_spread_pairs: 0, cooldown_pairs: 0, opening_skip_counts: { book_skew: 0, book_stale: null } }
        : liveFixtures[path];
      return { ok: true, status: 200, json: async () => ({ available: true, data }) };
    });
    render(<LiveExecPage />); await flush();
    expect(pairCountLabels.map(descriptionValue)).toEqual(["0", "0", "0"]);
    expect(skipLabels.map(descriptionValue)).toEqual(["0", "—", "—", "—", "—", "—"]);
  });

  it("renders risk state, both legs, all statistics and histogram bins from contract data", async () => {
    const { unmount } = render(<LiveExecPage />);
    await flush();
    switchToWide("已平仓记录");
    expect(screen.getByRole("heading", { name: "实盘" })).toBeTruthy();
    for (const text of ["实盘模式", "熔断：权益保护", "开仓：已暂停", "开仓限制：人工暂停", "最后一个错误：最近错误示例",
      "今日净利润", "累计净利润", "已开名义额", "持仓对数", "保证金倍数", "单腿处理中",
      "收敛止盈", "模拟净收益（bp）", "两腿发送 / 成交时间差（毫秒）",
      "按币种", "按交易对", "按平仓原因", "按开仓价差", "实盘与模拟对比", "结算前平仓"]) {
      expect(screen.getAllByText(text).length).toBeGreaterThan(0);
    }
    const account = screen.getByTestId("live-account-crossex");
    expect(account.textContent).toContain("无保证金占用");
    expect(within(account).getByText("140.00").className).not.toContain("danger");
    expect(screen.getByText("单腿处理中").className).toContain("red");
    expect(screen.getByText("200.00 / 600.00 USD")).toBeTruthy();
    expect(screen.getByText("1 / 3")).toBeTruthy();
    expect(screen.getByText("0.0480% / 0.0600%（crossex / bitget）")).toBeTruthy();
    expect(screen.getAllByText(/crossex/).length).toBeGreaterThan(0);
    expect(screen.getAllByText(/多/).length).toBeGreaterThan(0);
    const chart = chartMocks[0];
    expect(chart.addSeries).toHaveBeenCalledWith(HistogramSeries, expect.anything());
    expect(chart.series[0].setData.mock.calls[0][0].map((bar: { value: number }) => bar.value)).toEqual([1, 3]);
    expect(fetchMock.mock.calls.every(call => call[1].credentials === "same-origin")).toBe(true);
    unmount();
    expect(chart.remove).toHaveBeenCalledOnce();
  });

  it("polls at 5/30 seconds, pauses when hidden and cleans up on unmount", async () => {
    const { unmount } = render(<LiveExecPage />); await flush();
    expect(requests).toHaveLength(13);
    expect(count("display-catalog")).toBe(1);
    expect(count("sessions")).toBe(1);
    expect(count("remote-positions")).toBe(1);
    expect(count("external-liabilities")).toBe(1);
    expect(adminCounts()).toEqual([1, 1, 1, 1, 1]);
    await act(async () => { await vi.advanceTimersByTimeAsync(5000); });
    expect([count("summary"), count("positions"), count("trades"), count("stats")]).toEqual([2, 2, 1, 1]);
    expect(adminCounts()).toEqual([1, 1, 1, 1, 2]);
    expect(requests).toHaveLength(19);
    expect(count("display-catalog")).toBe(1);
    expect(count("sessions")).toBe(2);
    expect(count("remote-positions")).toBe(2);
    expect(count("external-liabilities")).toBe(2);
    await act(async () => { await vi.advanceTimersByTimeAsync(25000); });
    expect([count("summary"), count("positions"), count("trades"), count("stats")]).toEqual([7, 7, 2, 2]);
    expect(adminCounts()).toEqual([2, 2, 2, 2, 7]);
    expect(requests).toHaveLength(55);
    expect(count("display-catalog")).toBe(1);
    expect(count("sessions")).toBe(7);
    expect(count("remote-positions")).toBe(7);
    expect(count("external-liabilities")).toBe(7);
    visibility("hidden"); const hiddenCount = requests.length;
    await act(async () => { await vi.advanceTimersByTimeAsync(60000); });
    expect(requests).toHaveLength(hiddenCount);
    visibility("visible"); await flush(); expect(requests.length).toBe(hiddenCount + 12);
    expect(count("remote-positions")).toBe(8);
    expect(count("external-liabilities")).toBe(8);
    expect(adminCounts()).toEqual([3, 3, 3, 3, 8]);
    unmount(); const endCount = requests.length;
    await act(async () => { await vi.advanceTimersByTimeAsync(30000); });
    expect(requests).toHaveLength(endCount);
  });

  it("does not fetch on a hidden initial mount and loads catalog on first visibility", async () => {
    visibility("hidden"); render(<LiveExecPage />); await flush();
    expect(requests).toHaveLength(0);
    visibility("visible"); await flush(); expect(requests).toHaveLength(13);
    expect(count("display-catalog")).toBe(1);
    expect(adminCounts()).toEqual([1, 1, 1, 1, 1]);
  });

  it("shows disconnection after repeated errors and preserves previously displayed data", async () => {
    render(<LiveExecPage />); await flush();
    fetchMock.mockImplementation(async () => ({ ok: true, status: 200,
      json: async () => ({ available: false, error: "not_configured" }) }));
    await act(async () => { await vi.advanceTimersByTimeAsync(30000); });
    expect(screen.getByText(/实盘服务未连接（未配置）/)).toBeTruthy();
    expect(screen.getByText(/最近错误示例/)).toBeTruthy();
    expect(screen.getAllByText("JCTUSDT").length).toBeGreaterThan(0);
    expect(screen.queryByText("暂无当前持仓")).toBeNull();
    expect(screen.queryByText("暂无已平仓记录")).toBeNull();
  });

  it("handles network errors, nullable fields and missing simulation safely", async () => {
    const original = fetchMock.getMockImplementation()!;
    let failed = false;
    fetchMock.mockImplementation((input: string, options: RequestInit) => {
      if (input.endsWith("/summary") && !failed) { failed = true; return Promise.reject(new Error("offline")); }
      return original(input, options);
    });
    render(<LiveExecPage />); await flush();
    expect(screen.queryByText(/实盘服务未连接/)).toBeNull();
    expect(screen.queryByText("offline")).toBeNull();
    await act(async () => { await vi.advanceTimersByTimeAsync(5000); });
    expect(screen.getByText("实盘模式")).toBeTruthy();
  });

  it("appends using before, deduplicates and keeps history during a refresh", async () => {
    fetchMock.mockImplementation(async (input: string) => {
      const url = new URL(input); requests.push(url);
      const path = url.pathname.split("/").pop() as keyof typeof liveFixtures;
      const data = path === "trades"
        ? (url.searchParams.has("before") ? [trade("older", "OLDERUSDT", "2026-11-11T07:00:00Z")] : [trade()])
        : liveFixtures[path];
      return { ok: true, status: 200, json: async () => ({ available: true, data }) };
    });
    render(<LiveExecPage />); await flush();
    fireEvent.click(screen.getByRole("button", { name: "加载更多" })); await flush();
    expect(requests[requests.length - 1]?.searchParams.get("before")).toBe("2026-11-11T07:59:00Z");
    expect(screen.getByText("OLDERUSDT")).toBeTruthy();
    await act(async () => { await vi.advanceTimersByTimeAsync(30000); });
    expect(screen.getByText("OLDERUSDT")).toBeTruthy();
    expect(screen.getAllByText("JCTUSDT").length).toBe(3); // position, closed trade, symbol group
  });

  it("aborts hidden requests and ignores their late responses", async () => {
    let resolveOld: (value: unknown) => void = () => undefined;
    let oldSignal: AbortSignal | undefined;
    const original = fetchMock.getMockImplementation()!;
    fetchMock.mockImplementation((input: string, options: RequestInit) => {
      if (input.endsWith("/summary") && !oldSignal) {
        oldSignal = options.signal as AbortSignal;
        return new Promise(resolve => { resolveOld = resolve; });
      }
      return original(input, options);
    });
    render(<LiveExecPage />); await flush();
    visibility("hidden"); expect(oldSignal?.aborted).toBe(true);
    visibility("visible"); await flush();
    await act(async () => {
      resolveOld({ ok: true, status: 200, json: async () => ({ available: false, error: "timeout" }) });
    });
    expect(screen.getByText("实盘模式")).toBeTruthy();
    expect(screen.queryByText(/实盘服务未连接/)).toBeNull();
  });

  it("serializes pagination with refreshes, then stops on an empty page", async () => {
    render(<LiveExecPage />); await flush();
    let resolvePage: (value: unknown) => void = () => undefined;
    fetchMock.mockImplementationOnce(() => new Promise(resolve => { resolvePage = resolve; }));
    fireEvent.click(screen.getByRole("button", { name: "加载更多" })); await flush();
    const before = count("trades");
    await act(async () => { await vi.advanceTimersByTimeAsync(30000); });
    expect(count("trades")).toBe(before);
    await act(async () => {
      resolvePage({ ok: true, status: 200, json: async () => ({ available: true, data: [] }) });
    });
    expect(screen.getByRole("button", { name: "加载更多" }).hasAttribute("disabled")).toBe(true);
  });

  it("supports new trades after an empty start and nullable contract objects", async () => {
    fetchMock.mockImplementation(async (input: string) => {
      const path = new URL(input).pathname.split("/").pop();
      const data = path === "summary" ? { ...liveFixtures.summary, mode: "shadow", caps: null, accounts: null, today: null, total: null, fees: null }
        : path === "stats" ? { ...liveFixtures.stats, histogram: null, by_symbol: null, by_pair: null, by_exit_reason: null, by_spread_tier: null, vs_sim: null } : [];
      return { ok: true, status: 200, json: async () => ({ available: true, data }) };
    });
    render(<LiveExecPage />); await flush();
    expect(screen.getByText("影子模式")).toBeTruthy();
    expect(screen.getByText("暂无模拟对比数据")).toBeTruthy();
    expect(screen.getByRole("button", { name: "加载更多" }).hasAttribute("disabled")).toBe(true);
    fetchMock.mockImplementation(async (input: string) => {
      const path = new URL(input).pathname.split("/").pop() as keyof typeof liveFixtures;
      return { ok: true, status: 200, json: async () => ({ available: true, data: liveFixtures[path] }) };
    });
    await act(async () => { await vi.advanceTimersByTimeAsync(30000); });
    expect(screen.getByRole("button", { name: "加载更多" }).hasAttribute("disabled")).toBe(false);
  });

  it("retains an upstream halt reason when the halt flag has cleared", async () => {
    fetchMock.mockImplementation(async (input: string) => {
      const path = new URL(input).pathname.split("/").pop() as keyof typeof liveFixtures;
      return { ok: true, status: 200, json: async () => ({ available: true,
        data: path === "summary" ? { ...liveFixtures.summary, halted: false } : liveFixtures[path] }) };
    });
    render(<LiveExecPage />); await flush();
    expect(screen.getByText("未熔断：权益保护")).toBeTruthy();
  });

  it("defaults to compact zero-scroll tables with expandable details, 4 tabs, cancel isolation and accurate partial alert", async () => {
    const unfilledRow = {
      ...trade("u1", "PREDICTUSDT", "2026-11-11T07:58:00Z"),
      filled: false,
      cancel_reason: "maker_adverse_book",
      net_usd: 0,
      net_bps: 0,
    };
    const original = fetchMock.getMockImplementation()!;
    let failTrades = false;
    fetchMock.mockImplementation(async (input: string) => {
      const url = new URL(input);
      if (url.pathname.endsWith("/trades")) {
        if (failTrades) return { ok: true, status: 200, json: async () => ({ available: false, error: "upstream_http_503" }) };
        return { ok: true, status: 200, json: async () => ({ available: true, data: [trade(), unfilledRow] }) };
      }
      return original(input);
    });
    render(<LiveExecPage />); await flush();

    // 1. 默认 4 分段 Tab 导航：仅交易监控可见，切换 Tab 精准切换显示类
    expect(screen.getByTestId("live-tab-monitor").className).not.toContain("live-tab-pane-hidden");
    expect(screen.getByTestId("live-tab-stats").className).toContain("live-tab-pane-hidden");
    fireEvent.click(screen.getByRole("tab", { name: /收益与统计/ }));
    expect(screen.getByTestId("live-tab-stats").className).not.toContain("live-tab-pane-hidden");
    expect(screen.getByTestId("live-tab-monitor").className).toContain("live-tab-pane-hidden");
    fireEvent.click(screen.getByRole("tab", { name: /交易监控/ }));

    // 2. 默认紧凑视图无 2800/3400px 宽表，且已成交默认隔离零成交 Maker 撤单
    const tradesCard = screen.getByText("已平仓记录").closest<HTMLElement>(".ant-card")!;
    expect(within(tradesCard).getByText("JCTUSDT")).toBeTruthy();
    expect(within(tradesCard).queryByText("PREDICTUSDT")).toBeNull();
    fireEvent.click(within(tradesCard).getByText("未成交撤单 (1)"));
    expect(within(tradesCard).getByText("PREDICTUSDT")).toBeTruthy();
    expect(within(tradesCard).getByText("盘口不利撤单")).toBeTruthy();
    fireEvent.click(within(tradesCard).getByText("已成交 (1)"));

    // 3. 点击行首展开按钮显示完整开仓快照明细
    const expandBtn = tradesCard.querySelector<HTMLButtonElement>("button.ant-table-row-expand-icon");
    expect(expandBtn).toBeTruthy();
    fireEvent.click(expandBtn!);
    expect(within(tradesCard).getByTestId("trade-detail-t1").textContent).toContain("2300");

    // 4. 仅 trades 连续 503 时不再误报「实盘服务未连接」，而是精准提示部分历史数据刷新异常
    failTrades = true;
    await act(async () => { await vi.advanceTimersByTimeAsync(60000); });
    expect(screen.queryByText(/实盘服务未连接/)).toBeNull();
    expect(screen.getByText(/部分历史数据刷新异常（已平仓记录：上游响应异常 503）/)).toBeTruthy();
  });

  it("applies server-driven display catalog labels, exchanges, tones and revalidates with ETag/session reset", async () => {
    const serverCatalog = {
      schema_version: 1,
      catalog_version: "wave7demo001",
      exit_reasons: {
        wave7_exit: { label: "波次7止盈", tone: "positive" },
        malformed_string: "应被忽略的旧字符串格式",
      },
      cancel_reasons: { wave7_cancel: "波次7哨兵撤单" },
      alert_reasons: { wave7_alert: "波次7哨兵告警", wave7_pause: "波次7暂停原因" },
      opening_skips: [{ key: "wave7_skip", label: "波次7新跳过", explanation: "全市场哨兵动态拦截" }],
      position_statuses: { open: "持仓中" },
      failure_labels: { timeout: "请求超时" },
      exchanges: { binance: "Binance", newdex: "NewDEX" },
    };
    const seenIfNoneMatch: (string | null)[] = [];
    let catalogMode: "v1" | "v2-no-etag" = "v1";
    const original = fetchMock.getMockImplementation()!;
    fetchMock.mockImplementation(async (input: string, init?: RequestInit) => {
      const url = new URL(input);
      if (url.pathname === "/api/live-exec/display-catalog") {
        const inm = (init?.headers as Record<string, string> | undefined)?.["If-None-Match"] ?? null;
        seenIfNoneMatch.push(inm);
        if (catalogMode === "v2-no-etag") {
          return {
            ok: true,
            status: 200,
            headers: { get: () => null },
            json: async () => ({ schema_version: 1, catalog_version: "wave7demo002", alert_reasons: { wave7_alert: "波次7告警V2" } }),
          };
        }
        if (inm === '"wave7demo001"') {
          return { ok: false, status: 304, headers: { get: () => '"wave7demo001"' }, json: async () => ({}) };
        }
        return { ok: true, status: 200, headers: { get: (k: string) => (k.toLowerCase() === "etag" ? '"wave7demo001"' : null) }, json: async () => serverCatalog };
      }
      if (url.pathname.endsWith("/summary")) {
        return {
          ok: true, status: 200, json: async () => ({
            available: true,
            data: {
              ...liveFixtures.summary,
              halt_reason: "wave7_alert",
              opening_paused_reason: "wave7_pause",
              last_error: "wave7_alert",
              opening_skip_counts: { ...liveFixtures.summary.opening_skip_counts, wave7_skip: 9 },
            },
          }),
        };
      }
      if (url.pathname.endsWith("/trades")) {
        return {
          ok: true, status: 200, json: async () => ({
            available: true,
            data: [
              {
                ...trade("t-w7", "ETHUSDT", "2026-11-11T07:59:00Z"),
                pair: "newdex|binance",
                legs: [
                  { exchange: "newdex", side: "long", entry_vwap: 1, exit_vwap: 1.01, qty: 10 },
                  { exchange: "binance", side: "short", entry_vwap: 1.02, exit_vwap: 1.01, qty: 10 },
                ],
                exit_reason: "wave7_exit",
              },
              { ...trade("u-w7", "BTCUSDT", "2026-11-11T07:58:00Z"), filled: false, cancel_reason: "wave7_cancel", net_usd: 0, net_bps: 0 },
              // 历史缺 filled 字段的零成交撤单（按统一判定逻辑归入未成交撤单）
              {
                ...trade("u-legacy", "SOLUSDT", "2026-11-11T07:57:00Z"),
                filled: undefined,
                one_leg_incident: false,
                legs: [{ exchange: "binance", side: "long", entry_vwap: null, exit_vwap: null, qty: 0 }],
                entry_spread_bps: null,
                fees_usd: 0,
                funding_usd: 0,
                net_usd: 0,
                net_bps: null,
                exit_reason: "wave7_cancel",
                cancel_reason: null,
              },
            ],
          }),
        };
      }
      return original(input);
    });

    const first = render(<LiveExecPage />); await flush();
    expect(screen.getByText("熔断：波次7哨兵告警")).toBeTruthy();
    expect(screen.getByText("开仓限制：波次7暂停原因")).toBeTruthy();
    expect(screen.getByText("最后一个错误：波次7哨兵告警")).toBeTruthy();
    const exitTag = screen.getByText("波次7止盈");
    expect(exitTag.className).toContain("ant-tag-green");

    const tradesCard = screen.getByText("已平仓记录").closest<HTMLElement>(".ant-card")!;
    expect(within(tradesCard).getByText("NewDEX ⇄ Binance")).toBeTruthy();
    expect(within(tradesCard).getByText(/NewDEX · 多/)).toBeTruthy();
    fireEvent.click(within(tradesCard).getByText("未成交撤单 (2)"));
    expect(within(tradesCard).getByText("BTCUSDT")).toBeTruthy();
    expect(within(tradesCard).getByText("SOLUSDT")).toBeTruthy();
    expect(within(tradesCard).getAllByText("波次7哨兵撤单")).toHaveLength(2);

    fireEvent.click(screen.getByRole("tab", { name: /收益与统计/ }));
    expect(screen.getByText("波次7新跳过")).toBeTruthy();
    expect(screen.getByText("全市场哨兵动态拦截")).toBeTruthy();

    // 重新挂载页面时携带 If-None-Match 并平滑接受 304 复用已加载字典
    first.unmount();
    const second = render(<LiveExecPage />); await flush();
    expect(seenIfNoneMatch).toEqual([null, '"wave7demo001"']);
    expect(screen.getByText("熔断：波次7哨兵告警")).toBeTruthy();

    // 收到无 ETag 的有效 200 时原子清除旧 ETag；随后再挂载不携带过期 If-None-Match
    second.unmount();
    catalogMode = "v2-no-etag";
    const third = render(<LiveExecPage />); await flush();
    expect(screen.getByText("熔断：波次7告警V2")).toBeTruthy();
    third.unmount();
    const fourth = render(<LiveExecPage />); await flush();
    expect(seenIfNoneMatch).toEqual([null, '"wave7demo001"', '"wave7demo001"', null]);

    // 会话失效事件必须清空缓存并回退默认字典（不跨会话泄漏）
    act(() => { window.dispatchEvent(new Event(AUTH_REQUIRED_EVENT)); });
    expect(screen.getByText("熔断：wave7_alert")).toBeTruthy();
    fourth.unmount();
  });

  it("enforces schema_version, prototype safety and unified legacy unfilled classification", () => {
    expect(mergeDisplayCatalog({ schema_version: 2, alert_reasons: { a: "新版本" } })).toBeNull();
    expect(mergeDisplayCatalog({ schema_version: "1", alert_reasons: { a: "错误类型" } })).toBeNull();
    expect(mergeDisplayCatalog({ schema_version: 1, exit_reasons: {} })).toBeNull();
    expect(mergeDisplayCatalog({ schema_version: 1, exit_reasons: { bad: "非对象" } })).toBeNull();

    const merged = mergeDisplayCatalog({
      schema_version: 1,
      exit_reasons: {
        valid_exit: { label: "新平仓", tone: "warning" },
        bad_string_exit: "非对象应跳过",
      },
      alert_reasons: { custom_alert: "自定义告警" },
    });
    expect(merged).not.toBeNull();
    expect(resolveExitReasonLabel("valid_exit", merged!)).toBe("新平仓");
    expect(resolveExitReasonLabel("bad_string_exit", merged!)).toBe("未知原因");
    // 原型属性绝不可被误当成字典条目
    expect(resolveExitReasonLabel("toString", merged!)).toBe("未知原因");
    expect(resolveExitReasonLabel("constructor", merged!)).toBe("未知原因");
    expect(resolveAlertReasonLabel("toString", merged!)).toBe("toString");
    expect(resolveAlertReasonLabel("__proto__", merged!)).toBe("__proto__");

    // 缺 filled 时：manual_close 作为 exit_reason 属于已平仓，作为 cancel_reason 属于未成交撤单
    const baseZero = {
      filled: undefined,
      one_leg_incident: false,
      legs: [{ exchange: "binance", side: "long" as const, entry_vwap: null, exit_vwap: null, qty: 0 }],
      entry_spread_bps: null,
      fees_usd: 0,
      funding_usd: 0,
      net_usd: 0,
      net_bps: null,
      cancel_reason: null,
      exit_reason: null,
    };
    expect(isUnfilledCancelTrade({ ...baseZero, cancel_reason: "manual_close" }, merged!)).toBe(true);
    expect(isUnfilledCancelTrade({ ...baseZero, exit_reason: "manual_close" }, merged!)).toBe(false);
    expect(isUnfilledCancelTrade({ ...baseZero, legs: [], net_usd: null, fees_usd: null }, merged!)).toBe(false);
  });

  it("backs off live-exec polling when desktop window loses focus and catches up on focus", async () => {
    render(<LiveExecPage />); await flush();
    expect([count("summary"), count("positions")]).toEqual([1, 1]);

    // 窗口失焦 15 秒内不再按 5 秒高频狂刷（应降频至 20 秒）
    act(() => { window.dispatchEvent(new Event("blur")); });
    await act(async () => { await vi.advanceTimersByTimeAsync(15_000); });
    expect([count("summary"), count("positions")]).toEqual([1, 1]);

    // 满 20 秒触发一次后台低频保活刷新
    await act(async () => { await vi.advanceTimersByTimeAsync(5_000); });
    expect([count("summary"), count("positions")]).toEqual([2, 2]);

    // 失焦 10 秒后重新聚焦窗口：立即补拉一次并恢复 5 秒前台节奏
    await act(async () => { await vi.advanceTimersByTimeAsync(10_000); });
    expect([count("summary"), count("positions")]).toEqual([2, 2]);
    await act(async () => { window.dispatchEvent(new Event("focus")); });
    await flush();
    expect([count("summary"), count("positions")]).toEqual([3, 3]);
    await act(async () => { await vi.advanceTimersByTimeAsync(5_000); });
    expect([count("summary"), count("positions")]).toEqual([4, 4]);
  });
});
