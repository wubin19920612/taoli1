import { afterEach, describe, expect, it, vi } from "vitest";
import {
  DEFAULT_TRIAGE_DOSSIER_TIMEOUT_MS,
  TriageApiError,
  getTriageDossier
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
});
