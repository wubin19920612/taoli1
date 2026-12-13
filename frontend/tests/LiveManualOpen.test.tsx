import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  LiveAdminSessionError,
  type LivePosition,
  type LiveSummary,
  type ManualOpenCandidatesResponse,
  type ManualOpenStatusResponse,
  submitManualOpenRequest,
} from "../src/api/liveExec";
import { LiveManualOpenDrawer } from "../src/pages/liveExec/LiveManualOpenDrawer";
import { LiveTradingDesk } from "../src/pages/liveExec/LiveTradingDesk";

const jsonResponse = (body: unknown, status = 200) =>
  new Response(JSON.stringify(body), { status, headers: { "Content-Type": "application/json" } });

const sampleSummary: LiveSummary = {
  generated_at: "2026-12-13T10:00:00Z",
  mode: "live",
  halted: false,
  halt_reason: null,
  stop_file: false,
  opening_paused: false,
  auto_opening_paused: true,
  manual_open_enabled: true,
  manual_open_mode: "live",
  opening_paused_reason: null,
  caps: { leg_max_usd: 150, total_max_usd: 600, total_open_usd: 0, equity_drop_max_usd: 150, max_pairs: 3, open_pairs: 0, manual_max_open_pairs: 1 },
  accounts: {
    crossex: { equity_usd: 500, baseline_usd: 500, drop_usd: 0, margin_multiple: 10, ok: true, error: null },
    bitget: { equity_usd: 300, baseline_usd: 300, drop_usd: 0, margin_multiple: 10, ok: true, error: null },
  },
  today: { net_usd: 1.2, fees_usd: 0.1, funding_usd: 0, trades: 1, wins: 1 },
  total: { net_usd: 5.5, fees_usd: 0.5, funding_usd: 0, trades: 3, wins: 3 },
  fees: { crossex_taker: 0.0005, bitget_taker: 0.0006 },
  last_error: null,
  stop_locks: {},
  liabilities: [],
};

const sampleCandidates: ManualOpenCandidatesResponse = {
  catalog_revision: "cat-v1",
  config_version: 7,
  generated_at_ms: 1797156000000,
  submission_enabled: true,
  auto_opening_paused: true,
  blocking_codes: [],
  caps: {
    effective_leg_cap_usd: "15",
    effective_total_cap_usd: "300",
    remaining_total_usd: "300",
    open_pairs: 0,
    effective_max_pairs: 3,
    manual_max_open_pairs: 1,
  },
  items: [
    {
      pair_ref: "binance|future|BTCUSDT->gate|future|BTC_USDT",
      canonical_base: "BTC",
      category: "crypto",
      mapping_id: null,
      buy_leg: {
        market_key: "binance|future|BTCUSDT", exchange: "binance", route: "crossex", dex: "",
        raw_symbol: "BTCUSDT", execution_symbol: "BINANCE_FUTURE_BTC_USDT", quote: "USDT",
        quantity_multiplier: "1", qty_step: "0.001", min_qty: "0.001", max_qty: "10",
        min_notional: "5", tick_size: "0.1", price_grid_kind: "tick", book_source: "ws",
        ws_ready: true, leverage_status: "verified",
      },
      sell_leg: {
        market_key: "gate|future|BTC_USDT", exchange: "gate", route: "crossex", dex: "",
        raw_symbol: "BTC_USDT", execution_symbol: "GATE_FUTURE_BTC_USDT", quote: "USDT",
        quantity_multiplier: "1", qty_step: "0.001", min_qty: "0.001", max_qty: "10",
        min_notional: "5", tick_size: "0.1", price_grid_kind: "tick", book_source: "ws",
        ws_ready: true, leverage_status: "verified",
      },
      disabled_reason: null,
    },
  ],
  next_cursor: null,
};

function makeReadyStatus(requestId: string, overrides: Partial<ManualOpenStatusResponse> = {}): ManualOpenStatusResponse {
  const now = Date.now();
  return {
    client_request_id: requestId,
    state: "READY",
    state_revision: 1,
    terminal: false,
    server_time_ms: now,
    boot_id: "boot-a",
    expires_at_ms: now + 8000,
    error_code: null,
    warning_codes: ["oi_missing"],
    required_acks: ["oi_missing"],
    pair_id: null,
    preview: {
      quote_hash: "a".repeat(64),
      quoted_at_ms: now,
      common_qty: "0.001",
      common_step: "0.001",
      legs: [
        {
          market_key: "binance|future|BTCUSDT", side: "buy", exchange: "binance", route: "crossex",
          raw_symbol: "BTCUSDT", quantity_multiplier: "1", native_qty: "0.001",
          best_bid: "99999.0", best_ask: "100000.0", vwap: "100000.0", limit_price: "100080.0",
          slippage_bps: "8", notional_usd: "100.0", depth_usd_within_limit: "50000",
          oi_usd: null, turnover_24h_usd: "100000000", taker_fee_rate: "0.0005", fee_usd: "0.05",
          leverage: "3", leverage_status: "verified", est_initial_margin_usd: "33.33",
          funding_rate: "0.0001", funding_interval_s: 28800, next_funding_at_ms: now + 7200_000,
          book_source: "ws", book_age_ms: 80,
        },
        {
          market_key: "gate|future|BTC_USDT", side: "sell", exchange: "gate", route: "crossex",
          raw_symbol: "BTC_USDT", quantity_multiplier: "1", native_qty: "0.001",
          best_bid: "100250.0", best_ask: "100260.0", vwap: "100250.0", limit_price: "100170.0",
          slippage_bps: "8", notional_usd: "100.25", depth_usd_within_limit: "40000",
          oi_usd: "50000000", turnover_24h_usd: "80000000", taker_fee_rate: "0.0005", fee_usd: "0.05",
          leverage: "3", leverage_status: "verified", est_initial_margin_usd: "33.42",
          funding_rate: "0.0001", funding_interval_s: 28800, next_funding_at_ms: now + 7200_000,
          book_source: "ws", book_age_ms: 95,
        },
      ],
      accounts: [
        {
          route: "crossex", available_margin_usd: "420.00", est_incremental_margin_usd: "66.75",
          est_free_after_usd: "353.25", margin_multiple: "10.0", margin_multiple_after_est: "7.4",
          evidence_at_ms: now,
        },
      ],
      pricing: {
        gross_vwap_bps: "25.00", gross_limit_bps: "9.00", roundtrip_fee_bps: "10.00",
        fx_buffer_bps: "0.00", funding_cost_bps: "0.00", net_vwap_bps: "15.00", net_limit_bps: "1.00",
      },
    },
    legs: [],
    unhedged_common_qty: null,
    filled_ratio: null,
    recovery_state: null,
    requires_attention: false,
    exit_profile: "manual_v1",
    poll_after_ms: 500,
    ...overrides,
  };
}

describe("LiveManualOpenDrawer & LiveTradingDesk Phase 2", () => {
  beforeEach(() => {
    window.sessionStorage.clear();
    // setupTests 桩化 getComputedStyle 返回 undefined，导致 AntD Drawer 测量滚动条报空
    const origGetComputedStyle = window.getComputedStyle.bind(window);
    vi.spyOn(window, "getComputedStyle").mockImplementation((elt: Element, pseudoElt?: string | null) => {
      const fallback = {
        width: "0px",
        height: "0px",
        scrollbarColor: "",
        scrollbarWidth: "",
        getPropertyValue: () => "",
      } as unknown as CSSStyleDeclaration;
      if (pseudoElt) return fallback;
      const computed = origGetComputedStyle(elt);
      return computed ?? fallback;
    });
  });

  afterEach(() => {
    vi.restoreAllMocks();
    vi.useRealTimers();
    window.sessionStorage.clear();
  });

  it("activates manual open button on desk and keeps close enabled when manual_open_enabled is false", () => {
    const onOpen = vi.fn();
    const pos: LivePosition = {
      id: "1".repeat(32), symbol: "BTC", opened_at: "2026-12-13T10:00:00Z", held_seconds: 120,
      origin: "manual", exit_profile: "manual_v1",
      legs: [{ exchange: "binance", route: "crossex", side: "long", qty: 0.01, entry_price: 100000, notional_usd: 1000, mark_price: 100050 }],
      entry_spread_bps: 20, current_spread_bps: 18, unrealized_usd: 0.5, unrealized_bps: 5,
      next_funding_at: null, stop_distance_bps: 100, max_hold_at: null, status: "open",
    };
    render(
      <LiveTradingDesk
        summary={{ ...sampleSummary, manual_open_enabled: false }}
        positions={[pos]}
        remoteRows={[]}
        remoteFresh
        writesBlocked={false}
        hasAdminSession
        feedback={null}
        onDismissFeedback={vi.fn()}
        onRequestClose={vi.fn()}
        onRequestManualOpen={onOpen}
        onManualRefresh={vi.fn()}
      />,
    );
    expect((screen.getByRole("button", { name: "打开手动开仓抽屉" }) as HTMLButtonElement).disabled).toBe(true);
    expect((screen.getByRole("button", { name: "手动平仓 BTC" }) as HTMLButtonElement).disabled).toBe(false);
    expect(screen.getByText("手")).toBeTruthy();
  });

  it("runs preflight, requires ack checkbox before submit, and tracks to OPENED", async () => {
    let capturedId = "";
    const fetchMock = vi.spyOn(globalThis, "fetch").mockImplementation(async (input, init) => {
      const url = String(input);
      if (url.includes("/manual-open/candidates")) {
        return jsonResponse({ available: true, data: sampleCandidates });
      }
      if (url.includes("/manual-open/preflight") && init?.method === "POST") {
        const body = JSON.parse(String(init.body));
        capturedId = body.client_request_id;
        expect((init.headers as Record<string, string>)["Idempotency-Key"]).toBe(capturedId);
        expect((init.headers as Record<string, string>)["X-Live-Exec-CSRF"]).toBe("1");
        return jsonResponse({ available: true, data: { client_request_id: capturedId, state: "PREFLIGHTING", preflight_token: "tok_valid_1234567890", poll_after_ms: 300 } }, 202);
      }
      if (url.includes(`/manual-open/requests/${capturedId}`) && (!init?.method || init.method === "GET")) {
        return jsonResponse({ available: true, data: makeReadyStatus(capturedId) });
      }
      if (url.endsWith("/manual-open/requests") && init?.method === "POST") {
        const body = JSON.parse(String(init.body));
        expect(Object.keys(body).sort()).toEqual(["acks", "client_request_id", "confirm", "preflight_token", "quote_hash"]);
        expect(body.acks).toEqual({ oi_missing: true });
        return jsonResponse({
          available: true,
          data: makeReadyStatus(capturedId, {
            state: "OPENED", terminal: true, pair_id: "b".repeat(32), filled_ratio: "1.0",
            preview: null, legs: [{ leg: "buy", order_state: "TERMINAL", requested_common_qty: "0.001", filled_common_qty: "0.001", average_fill_price: "100001", fee_usd: "0.05", accounting_pending: false }],
          }),
        }, 202);
      }
      throw new Error(`Unexpected fetch: ${url}`);
    });

    const onTerminal = vi.fn();
    render(
      <LiveManualOpenDrawer
        open
        disabled={false}
        disabledReason=""
        summary={sampleSummary}
        positions={[]}
        onClose={vi.fn()}
        onTerminalRefresh={onTerminal}
      />,
    );

    await screen.findByText("BTC");
    fireEvent.click(screen.getByRole("button", { name: "执行实时预检（Preflight）" }));
    await screen.findByTestId("mo-review-panel");

    // 勾选 required_ack 前，提交按钮必禁用
    const submitBtn = screen.getByRole("button", { name: "确认提交手动双腿开仓" }) as HTMLButtonElement;
    expect(submitBtn.disabled).toBe(true);
    fireEvent.click(screen.getByRole("checkbox"));
    expect(submitBtn.disabled).toBe(false);

    fireEvent.click(submitBtn);
    await screen.findByTestId("mo-tracking-panel");
    expect(await screen.findByText("双腿开仓已核实入账")).toBeTruthy();
    expect(onTerminal).toHaveBeenCalledTimes(1);
    expect(window.sessionStorage.getItem("crossex_manual_open_inflight_v1")).toBeNull();
    expect(fetchMock).toHaveBeenCalled();
  });

  it("handles 504 timeout via query-only recovery with same key and supports same-key resubmit when READY", async () => {
    let capturedId = "";
    let submitCalls = 0;
    let statusCalls = 0;
    vi.spyOn(globalThis, "fetch").mockImplementation(async (input, init) => {
      const url = String(input);
      if (url.includes("/manual-open/candidates")) return jsonResponse({ available: true, data: sampleCandidates });
      if (url.includes("/manual-open/preflight")) {
        capturedId = JSON.parse(String(init?.body)).client_request_id;
        return jsonResponse({ available: true, data: { client_request_id: capturedId, state: "PREFLIGHTING", preflight_token: "tok_timeout_12345678", poll_after_ms: 300 } }, 202);
      }
      if (url.includes(`/manual-open/requests/${capturedId}`) && (!init?.method || init.method === "GET")) {
        statusCalls += 1;
        return jsonResponse({ available: true, data: makeReadyStatus(capturedId, { required_acks: [], warning_codes: [] }) });
      }
      if (url.endsWith("/manual-open/requests") && init?.method === "POST") {
        submitCalls += 1;
        expect(JSON.parse(String(init.body)).client_request_id).toBe(capturedId);
        if (submitCalls === 1) {
          return jsonResponse({ error: "upstream_timeout", detail: "实盘服务受理超时，结果可能已生效，请按原请求号查态核实", retry_policy: "query_only" }, 504);
        }
        return jsonResponse({ available: true, data: makeReadyStatus(capturedId, { state: "OPENED", terminal: true, pair_id: "c".repeat(32), preview: null }) }, 202);
      }
      throw new Error(`Unexpected fetch: ${url}`);
    });

    render(
      <LiveManualOpenDrawer open disabled={false} disabledReason="" summary={sampleSummary} positions={[]} onClose={vi.fn()} onTerminalRefresh={vi.fn()} />,
    );
    await screen.findByText("BTC");
    fireEvent.click(screen.getByRole("button", { name: "执行实时预检（Preflight）" }));
    await screen.findByTestId("mo-review-panel");
    fireEvent.click(screen.getByRole("button", { name: "确认提交手动双腿开仓" }));

    // 504 不得自动重发 POST，只查询原单号并展示“原键原样重提”
    await screen.findByText("原键原样重提");
    expect(submitCalls).toBe(1);
    expect(statusCalls).toBeGreaterThanOrEqual(2);
    // sessionStorage 不得落 preflight_token
    const rawStored = window.sessionStorage.getItem("crossex_manual_open_inflight_v1") ?? "";
    expect(rawStored).toContain(capturedId);
    expect(rawStored).not.toContain("tok_timeout_12345678");

    fireEvent.click(screen.getByRole("button", { name: "原键原样重提" }));
    expect(await screen.findByText("双腿开仓已核实入账")).toBeTruthy();
    expect(submitCalls).toBe(2);
  });

  it("invalidates uncommitted review quote immediately when page goes to background", async () => {
    let capturedId = "";
    vi.spyOn(globalThis, "fetch").mockImplementation(async (input, init) => {
      const url = String(input);
      if (url.includes("/manual-open/candidates")) return jsonResponse({ available: true, data: sampleCandidates });
      if (url.includes("/manual-open/preflight")) {
        capturedId = JSON.parse(String(init?.body)).client_request_id;
        return jsonResponse({ available: true, data: { client_request_id: capturedId, state: "PREFLIGHTING", preflight_token: "tok_vis_1234567890", poll_after_ms: 300 } }, 202);
      }
      if (url.includes(`/manual-open/requests/${capturedId}`)) {
        return jsonResponse({ available: true, data: makeReadyStatus(capturedId, { required_acks: [], warning_codes: [] }) });
      }
      throw new Error(`Unexpected fetch: ${url}`);
    });

    render(
      <LiveManualOpenDrawer open disabled={false} disabledReason="" summary={sampleSummary} positions={[]} onClose={vi.fn()} onTerminalRefresh={vi.fn()} />,
    );
    await screen.findByText("BTC");
    fireEvent.click(screen.getByRole("button", { name: "执行实时预检（Preflight）" }));
    await screen.findByTestId("mo-review-panel");

    Object.defineProperty(document, "visibilityState", { configurable: true, value: "hidden" });
    act(() => {
      document.dispatchEvent(new Event("visibilitychange"));
    });
    expect(await screen.findByText(/页面曾切换至后台/)).toBeTruthy();
    expect(screen.getByRole("button", { name: "重新预检" })).toBeTruthy();
    Object.defineProperty(document, "visibilityState", { configurable: true, value: "visible" });
  });

  it("blocks double-click duplicate submit, Enter submit, and renders ATTENTION as non-success", async () => {
    let capturedId = "";
    let submitCalls = 0;
    let resolveSubmit: ((resp: Response) => void) | null = null;
    vi.spyOn(globalThis, "fetch").mockImplementation((input, init) => {
      const url = String(input);
      if (url.includes("/manual-open/candidates")) return Promise.resolve(jsonResponse({ available: true, data: sampleCandidates }));
      if (url.includes("/manual-open/preflight")) {
        capturedId = JSON.parse(String(init?.body)).client_request_id;
        return Promise.resolve(jsonResponse({ available: true, data: { client_request_id: capturedId, state: "PREFLIGHTING", preflight_token: "tok_dbl_1234567890", poll_after_ms: 300 } }, 202));
      }
      if (url.includes(`/manual-open/requests/${capturedId}`) && (!init?.method || init.method === "GET")) {
        return Promise.resolve(jsonResponse({ available: true, data: makeReadyStatus(capturedId, { required_acks: [], warning_codes: [] }) }));
      }
      if (url.endsWith("/manual-open/requests") && init?.method === "POST") {
        submitCalls += 1;
        return new Promise<Response>(res => { resolveSubmit = res; });
      }
      return Promise.reject(new Error(`Unexpected fetch: ${url}`));
    });

    render(
      <LiveManualOpenDrawer open disabled={false} disabledReason="" summary={sampleSummary} positions={[]} onClose={vi.fn()} onTerminalRefresh={vi.fn()} />,
    );
    await screen.findByText("BTC");
    fireEvent.click(screen.getByRole("button", { name: "执行实时预检（Preflight）" }));
    const reviewPanel = await screen.findByTestId("mo-review-panel");

    // Enter 键禁止触发提交
    fireEvent.keyDown(reviewPanel, { key: "Enter" });
    expect(submitCalls).toBe(0);

    // 快速双击仅允许发起 1 次 POST
    const submitBtn = screen.getByRole("button", { name: "确认提交手动双腿开仓" });
    fireEvent.click(submitBtn);
    fireEvent.click(submitBtn);
    await waitFor(() => expect(submitCalls).toBe(1));

    // 返回 ATTENTION 非终态，必须渲染红色告警而非绿色成功
    act(() => {
      resolveSubmit?.(jsonResponse({
        available: true,
        data: makeReadyStatus(capturedId, {
          state: "ATTENTION", terminal: false, requires_attention: true,
          error_code: "repair_failed", unhedged_common_qty: "0.001", preview: null,
        }),
      }, 202));
    });
    expect(await screen.findByText(/风险尚未完全收敛（ATTENTION）/)).toBeTruthy();
    expect(screen.queryByText("双腿开仓已核实入账")).toBeNull();
  });

  it("isolates upstream 401 from site session logout", async () => {
    vi.spyOn(globalThis, "fetch").mockResolvedValueOnce(
      jsonResponse({ error: "upstream_auth_failed", detail: "实盘服务认证失败" }, 401),
    );
    await expect(submitManualOpenRequest({
      client_request_id: "d".repeat(32),
      preflight_token: "tok_401_1234567890",
      quote_hash: "e".repeat(64),
      confirm: true,
    })).rejects.toMatchObject({ name: "ManualOpenApiError", status: 401, code: "upstream_auth_failed" });

    vi.spyOn(globalThis, "fetch").mockResolvedValueOnce(
      jsonResponse({ detail: "Not authenticated" }, 401),
    );
    await expect(submitManualOpenRequest({
      client_request_id: "d".repeat(32),
      preflight_token: "tok_401_1234567890",
      quote_hash: "e".repeat(64),
      confirm: true,
    })).rejects.toBeInstanceOf(LiveAdminSessionError);
  });

  it("publishes fast 5s safety snapshots first during 30s admin refresh so remote snapshot stays fresh", async () => {
    const order: string[] = [];
    let releaseUniverse!: () => void;
    const universePending = new Promise<void>(resolve => { releaseUniverse = resolve; });
    vi.spyOn(globalThis, "fetch").mockImplementation(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url.endsWith("/api/auth/sessions")) {
        return jsonResponse([{ current: true }]);
      }
      const resource = url.split("/api/live-exec/")[1]?.split("?")[0] ?? "";
      order.push(resource);
      if (resource === "universe") {
        await universePending;
      }
      const data = resource === "remote-positions"
        ? { available: true, stale: false, snapshot_at: new Date().toISOString(), snapshot_version: 10, positions: [] }
        : resource === "external-positions"
          ? { status: "ok", contracts: [], projection: { positions: {} } }
          : resource === "external-liabilities"
            ? { revision: 1, items: [] }
            : {};
      return jsonResponse({ available: true, data });
    });
    const { useLiveExecAdmin } = await import("../src/pages/liveExec/useLiveExecAdmin");
    const { renderHook } = await import("@testing-library/react");
    const { result } = renderHook(useLiveExecAdmin);
    await waitFor(() => {
      expect(result.current.data["remote-positions"]?.snapshot_version).toBe(10);
    });
    expect(order.slice(0, 3)).toEqual(["external-positions", "remote-positions", "external-liabilities"]);
    expect(result.current.health["remote-positions"].unsafe).toBe(false);
    expect(result.current.health["external-positions"].unsafe).toBe(false);
    expect(result.current.health["external-liabilities"].unsafe).toBe(false);
    releaseUniverse();
    await waitFor(() => {
      expect(order).toEqual([
        "external-positions", "remote-positions", "external-liabilities",
        "config", "universe", "mappings", "config/audit",
      ]);
    });
  });
});
