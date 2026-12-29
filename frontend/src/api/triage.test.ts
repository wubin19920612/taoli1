import { afterEach, describe, expect, it, vi } from "vitest";
import {
  DEFAULT_TRIAGE_DOSSIER_TIMEOUT_MS,
  TriageApiError,
  getTriageDossier,
  listTriageSignals
} from "./triage";
import { sessionFetch } from "./auth";

vi.mock("./auth", () => ({
  sessionFetch: vi.fn()
}));

describe("triage API client timeout guard", () => {
  afterEach(() => {
    vi.useRealTimers();
    vi.mocked(sessionFetch).mockReset();
  });

  it("aborts stalled getTriageDossier after client timeout and throws 504 TriageApiError", async () => {
    vi.useFakeTimers();
    vi.mocked(sessionFetch).mockImplementation(
      (_url, init) =>
        new Promise((_resolve, reject) => {
          init?.signal?.addEventListener("abort", () => {
            reject(new DOMException("Aborted", "AbortError"));
          });
        })
    );

    const promise = getTriageDossier({
      signal_id: "w_init1234567890",
      symbol: "INITUSDT",
      buy_exchange: "bybit",
      sell_exchange: "okx"
    });
    const assertion = expect(promise).rejects.toMatchObject({
      name: "TriageApiError",
      status: 504
    });

    await vi.advanceTimersByTimeAsync(DEFAULT_TRIAGE_DOSSIER_TIMEOUT_MS + 50);
    await assertion;
  });

  it("propagates caller AbortSignal cancellation without turning it into a 504 timeout", async () => {
    vi.useFakeTimers();
    vi.mocked(sessionFetch).mockImplementation(
      (_url, init) =>
        new Promise((_resolve, reject) => {
          init?.signal?.addEventListener("abort", () => {
            reject(new DOMException("Caller aborted", "AbortError"));
          });
        })
    );

    const caller = new AbortController();
    const promise = getTriageDossier({ signal_id: "w_init1234567890" }, caller.signal);
    const assertion = expect(promise).rejects.toSatisfy(
      (err: unknown) => !(err instanceof TriageApiError) && (err as Error)?.name === "AbortError"
    );

    caller.abort();
    await assertion;
  });

  it("cleans Nginx 502 HTML with MSIE padding comments into a concise Chinese message", async () => {
    const nginx502 = [
      "<html>",
      "<head><title>502 Bad Gateway</title></head>",
      "<body>",
      "<center><h1>502 Bad Gateway</h1></center>",
      "<hr><center>nginx/1.27.5</center>",
      "</body>",
      "</html>",
      "<!-- a padding to disable MSIE and Chrome friendly error page -->"
    ].join("\r\n");
    vi.mocked(sessionFetch).mockResolvedValueOnce(
      new Response(nginx502, { status: 502, headers: { "Content-Type": "text/html" } })
    );

    await expect(listTriageSignals()).rejects.toMatchObject({
      name: "TriageApiError",
      status: 502,
      message: "服务重启中或暂不可达（HTTP 502），几秒后将自动恢复"
    });
  });

  it("cleans 503/504 non-JSON responses, generic HTML, and truncates long unstructured text <= 160 chars", async () => {
    vi.mocked(sessionFetch)
      .mockResolvedValueOnce(new Response("Service Unavailable", { status: 503 }))
      .mockResolvedValueOnce(new Response("", { status: 504 }))
      .mockResolvedValueOnce(new Response("<!doctype html><html><body>oops</body></html>", { status: 500 }))
      .mockResolvedValueOnce(new Response("E".repeat(260), { status: 500 }));

    await expect(listTriageSignals()).rejects.toMatchObject({
      status: 503,
      message: "服务重启中或暂不可达（HTTP 503），几秒后将自动恢复"
    });
    await expect(listTriageSignals()).rejects.toMatchObject({
      status: 504,
      message: "网关响应超时（HTTP 504），请稍候或点击重试"
    });
    await expect(listTriageSignals()).rejects.toMatchObject({
      status: 500,
      message: "服务端返回异常响应（HTTP 500），请稍后重试"
    });
    await expect(listTriageSignals()).rejects.toSatisfy((err: unknown) => {
      const apiErr = err as TriageApiError;
      return apiErr instanceof TriageApiError && apiErr.message.length === 160 && apiErr.message.endsWith("…");
    });
  });

  it("preserves regular JSON detail strings without regression (including 503 JSON detail)", async () => {
    vi.mocked(sessionFetch)
      .mockResolvedValueOnce(
        new Response(JSON.stringify({ detail: "交易可用性诊断服务尚未就绪" }), {
          status: 503,
          headers: { "Content-Type": "application/json" }
        })
      )
      .mockResolvedValueOnce(
        new Response(JSON.stringify({ detail: { message: "路线已存在", action: "UPDATE_PAUSED_EMPTY" } }), {
          status: 409,
          headers: { "Content-Type": "application/json" }
        })
      );

    await expect(listTriageSignals()).rejects.toMatchObject({
      status: 503,
      message: "交易可用性诊断服务尚未就绪"
    });
    await expect(listTriageSignals()).rejects.toMatchObject({
      status: 409,
      message: "路线已存在"
    });
  });
});
