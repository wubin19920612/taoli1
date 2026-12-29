import { afterEach, describe, expect, it, vi } from "vitest";
import {
  ApiError,
  deleteIndexComponentWatchItem,
  getFeatures
} from "./client";
import { sessionFetch } from "./auth";

vi.mock("./auth", () => ({
  sessionFetch: vi.fn()
}));

describe("API client fetchJson 204/205 empty-body handling", () => {
  afterEach(() => {
    vi.mocked(sessionFetch).mockReset();
  });

  it("resolves deleteIndexComponentWatchItem cleanly on HTTP 204 No Content without parsing JSON", async () => {
    vi.mocked(sessionFetch).mockResolvedValueOnce(
      new Response(null, { status: 204, statusText: "No Content" })
    );

    await expect(deleteIndexComponentWatchItem("watch/1")).resolves.toBeUndefined();
    expect(sessionFetch).toHaveBeenCalledWith(
      expect.stringContaining("/api/index-components/watchlist/watch%2F1"),
      expect.objectContaining({ method: "DELETE" })
    );
  });

  it("still throws ApiError with extracted detail on 4xx/5xx responses", async () => {
    vi.mocked(sessionFetch).mockResolvedValueOnce(
      new Response(JSON.stringify({ detail: "订阅项不存在" }), {
        status: 404,
        headers: { "Content-Type": "application/json" }
      })
    );

    await expect(deleteIndexComponentWatchItem("missing-id")).rejects.toMatchObject({
      name: "ApiError",
      status: 404,
      message: "订阅项不存在"
    });
    expect(ApiError).toBeDefined();
  });

  it("parses normal 200 JSON responses as expected", async () => {
    vi.mocked(sessionFetch).mockResolvedValueOnce(
      new Response(JSON.stringify({ live_exec: true }), {
        status: 200,
        headers: { "Content-Type": "application/json" }
      })
    );

    await expect(getFeatures()).resolves.toEqual({ live_exec: true });
  });

  it("cleans 502 HTML + MSIE padding, 504 text, and truncates long unstructured errors", async () => {
    const html502 = "<html><head><title>502</title></head><body>nginx<!-- a padding to disable MSIE --></body></html>";
    vi.mocked(sessionFetch)
      .mockResolvedValueOnce(new Response(html502, { status: 502 }))
      .mockResolvedValueOnce(new Response("Gateway Time-out", { status: 504 }))
      .mockResolvedValueOnce(new Response("X".repeat(220), { status: 500 }))
      .mockResolvedValueOnce(
        new Response(JSON.stringify({ detail: "服务尚未就绪" }), {
          status: 503,
          headers: { "Content-Type": "application/json" }
        })
      );

    await expect(getFeatures()).rejects.toMatchObject({
      status: 502,
      message: "服务重启中或暂不可达（HTTP 502），几秒后将自动恢复"
    });
    await expect(getFeatures()).rejects.toMatchObject({
      status: 504,
      message: "网关响应超时（HTTP 504），请稍候或点击重试"
    });
    await expect(getFeatures()).rejects.toSatisfy((err: unknown) => {
      const apiErr = err as ApiError;
      return apiErr instanceof ApiError && apiErr.message.length === 160 && apiErr.message.endsWith("…");
    });
    await expect(getFeatures()).rejects.toMatchObject({
      status: 503,
      message: "服务尚未就绪"
    });
  });
});
