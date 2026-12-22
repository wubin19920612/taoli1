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
});
