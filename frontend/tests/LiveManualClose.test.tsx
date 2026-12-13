import { act, cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { AUTH_REQUIRED_EVENT } from "../src/api/auth";
import { LiveExecPage } from "../src/pages/LiveExecPage";
import { fixtures, freshAdminSnapshot } from "./liveExecAdminFixtures";
import { liveFixtures } from "./liveExecFixtures";

const PAIR_ID = "9e0322a9a6764c89afa08d8297a04918";
let summary: Record<string, unknown>;
let positionsData: Record<string, unknown>[];
let sessionStatus: number;
let writeResult: { status: number; body: unknown } | null;
let writeGate: Promise<void> | null;
let writes: { path: string; method: string; headers: HeadersInit | undefined; body: Record<string, unknown> }[];

const response = (status: number, body: unknown) => ({ ok: status < 400, status, json: async () => body });
const flush = async () => { await act(async () => { for (let i = 0; i < 40; i++) await Promise.resolve(); }); };
const dialog = () => within(screen.getByRole("dialog"));

beforeEach(() => {
  vi.useFakeTimers();
  vi.setSystemTime(new Date("2026-11-16T00:00:00Z"));
  Object.defineProperty(document, "visibilityState", { configurable: true, value: "visible" });
  summary = {
    ...structuredClone(liveFixtures.summary),
    mode: "live",
    halted: false,
    opening_paused: false,
    stop_file: false,
    liabilities: [{ exchange_type: "HYPERLIQUID", coin: "USDC", liability: "12.5" }],
  };
  positionsData = structuredClone(liveFixtures.positions).map(p => ({
    ...p,
    id: PAIR_ID,
    legs: p.legs?.map((leg, i) => i === 0
      ? { ...leg, raw_symbol: "xyz:JCT", quantity_multiplier: 1000, native_qty: 1 }
      : { ...leg, raw_symbol: "JCTUSDT", quantity_multiplier: 1, native_qty: 1000 }),
  }));
  sessionStatus = 200;
  writeResult = null;
  writeGate = null;
  writes = [];

  vi.stubGlobal("fetch", vi.fn(async (input: string, options: RequestInit = {}) => {
    const url = new URL(input);
    if (url.pathname === "/api/auth/sessions") {
      return response(sessionStatus, sessionStatus === 200 ? [{ current: true }] : []);
    }
    const path = url.pathname.replace("/api/live-exec/", "");
    if (options.method && options.method !== "GET") {
      const parsed = JSON.parse(String(options.body ?? "{}")) as Record<string, unknown>;
      writes.push({ path, method: options.method, headers: options.headers, body: parsed });
      if (writeGate) await writeGate;
      if (writeResult) return response(writeResult.status, writeResult.body);
      return response(202, {
        available: true,
        data: {
          pair_id: PAIR_ID,
          request_id: "87b45d8abbe24f1e",
          accepted: true,
          idempotent: false,
          state: "CLOSING",
          exit_reason: "manual_close",
          execution_status: "pending",
          allow_close_position_api: Boolean(parsed.allow_close_position_api),
        },
      });
    }
    const remote = {
      ...freshAdminSnapshot(),
      positions: [
        ...freshAdminSnapshot().positions,
        {
          position_key: "crossex|BINANCE_FUTURE_OPENAI_USDT|long",
          route: "crossex",
          exchange_type: "BINANCE",
          business: "FUTURE",
          symbol: "BINANCE_FUTURE_OPENAI_USDT",
          quote: "USDT",
          dex: "",
          side: "long",
          quantity: "5",
          unrealized_pnl_usd: "1.25",
          valuation_verified: true,
          identity_verified: true,
          ownership: "external_registered",
          snapshot_at: new Date().toISOString(),
          snapshot_version: 1,
          stale: false,
        },
      ],
    };
    const data = structuredClone(
      path === "remote-positions" ? remote
        : path === "summary" ? summary
          : path === "positions" ? positionsData
            : fixtures[path as keyof typeof fixtures] ?? liveFixtures[path as keyof typeof liveFixtures],
    );
    return response(200, { available: true, data });
  }));
});

afterEach(() => {
  cleanup();
  vi.useRealTimers();
  vi.unstubAllGlobals();
});

describe("CrossEx 快捷操控台与手动平仓", () => {
  it("renders desk with unified margin, real external_registered row, DEX raw_symbol in modal and submits standard close", async () => {
    render(<LiveExecPage />);
    await flush();

    const desk = within(screen.getByTestId("live-trading-desk"));
    expect(desk.getByText("Gate CrossEx")).toBeTruthy();
    expect(desk.getByText("612.7000")).toBeTruthy();
    expect(desk.getByText("BINANCE:OPENAI_USDT")).toBeTruthy();
    expect(desk.getByText("外仓隔离")).toBeTruthy();
    expect(desk.getByText("负债")).toBeTruthy();
    expect(desk.getByText("HYPERLIQUID:USDC")).toBeTruthy();

    fireEvent.click(desk.getByRole("button", { name: "手动平仓 JCTUSDT" }));
    await flush();

    const modal = dialog();
    expect(modal.getByText("整对手动平仓确认")).toBeTruthy();
    expect(modal.getByText("xyz:JCT")).toBeTruthy();
    expect(modal.getByText(/原生 1 ×1000/)).toBeTruthy();
    const dustCheckbox = modal.getByRole("checkbox") as HTMLInputElement;
    expect(dustCheckbox.checked).toBe(false);

    fireEvent.click(modal.getByRole("button", { name: "确认手动平仓" }));
    await flush();

    expect(writes).toHaveLength(1);
    expect(writes[0].method).toBe("POST");
    expect(writes[0].path).toBe(`positions/${PAIR_ID}/close`);
    expect(writes[0].body).toEqual({ confirm: true, reason: "前端手动平仓" });
    expect((writes[0].headers as Record<string, string>)["X-Live-Exec-CSRF"]).toBe("1");
    expect(desk.getByText(/已受理 JCTUSDT 整对手动平仓（单号 87b45d8a），待协调器执行/)).toBeTruthy();
  });

  it("opens dust-authorized close mode with clear pair-wide copy and sends allow_close_position_api=true without double submit", async () => {
    let release!: () => void;
    writeGate = new Promise<void>(resolve => { release = resolve; });

    render(<LiveExecPage />);
    await flush();

    const desk = within(screen.getByTestId("live-trading-desk"));
    fireEvent.click(desk.getByRole("button", { name: "整对含清残 JCTUSDT" }));
    await flush();

    const modal = dialog();
    expect(modal.getByText("整对手动平仓（含 CrossEx 残仓授权）")).toBeTruthy();
    expect((modal.getByRole("checkbox") as HTMLInputElement).checked).toBe(true);
    expect(modal.getByText("整对平仓与 CrossEx 残仓全平说明")).toBeTruthy();

    const confirmBtn = modal.getByRole("button", { name: "确认整对平仓（含残仓授权）" });
    fireEvent.click(confirmBtn);
    fireEvent.click(confirmBtn);
    await flush();
    expect(writes).toHaveLength(1);
    expect(writes[0].body).toEqual({
      confirm: true,
      reason: "前端整对手动平仓（含 CrossEx 残仓授权）",
      allow_close_position_api: true,
    });

    release();
    await flush();
    expect(desk.getByText(/含 CrossEx 残仓授权/)).toBeTruthy();
  });

  it("aborts submit if live position quantity changed during modal review, and rejects non-202 or accepted=false", async () => {
    render(<LiveExecPage />);
    await flush();

    fireEvent.click(within(screen.getByTestId("live-trading-desk")).getByRole("button", { name: "手动平仓 JCTUSDT" }));
    await flush();

    // 模拟弹窗打开期间持仓数量发生变化
    (positionsData[0].legs as Record<string, unknown>[])[0].qty = 500;
    fireEvent.click(dialog().getByRole("button", { name: "确认手动平仓" }));
    await flush();

    expect(writes).toHaveLength(0);
    expect(dialog().getByText(/持仓腿数量、合约或状态已更新/)).toBeTruthy();

    // 重新确认后若上游返回 200 或 accepted=false 必须报错而不是显示成功
    writeResult = { status: 200, body: { available: true, data: { pair_id: PAIR_ID, accepted: false, execution_status: "pending" } } };
    fireEvent.click(dialog().getByRole("button", { name: "确认手动平仓" }));
    await flush();
    expect(writes).toHaveLength(1);
    expect(dialog().getByText("实盘服务返回异常受理状态，请刷新持仓核实结果")).toBeTruthy();
  });

  it("blocks close when shadow/halted, handles 409, and does not trigger login redirect on upstream 401", async () => {
    const authEvents = vi.fn();
    window.addEventListener(AUTH_REQUIRED_EVENT, authEvents);
    try {
      summary.mode = "shadow";
      render(<LiveExecPage />);
      await flush();
      expect((within(screen.getByTestId("live-trading-desk")).getByRole("button", { name: "手动平仓 JCTUSDT" }) as HTMLButtonElement).disabled).toBe(true);
      cleanup();

      summary.mode = "live";
      writeResult = { status: 401, body: { detail: "实盘服务认证失败" } };
      render(<LiveExecPage />);
      await flush();
      fireEvent.click(within(screen.getByTestId("live-trading-desk")).getByRole("button", { name: "手动平仓 JCTUSDT" }));
      await flush();
      fireEvent.click(dialog().getByRole("button", { name: "确认手动平仓" }));
      await flush();
      expect(dialog().getByText("实盘服务认证失败")).toBeTruthy();
      expect(authEvents).not.toHaveBeenCalled();

      writeResult = { status: 409, body: { error: "pair_not_active" } };
      fireEvent.click(dialog().getByRole("button", { name: "确认手动平仓" }));
      await flush();
      expect(dialog().getByText("该持仓对已平仓或不再活跃，已为您刷新最新持仓")).toBeTruthy();
    } finally {
      window.removeEventListener(AUTH_REQUIRED_EVENT, authEvents);
    }
  });
});
