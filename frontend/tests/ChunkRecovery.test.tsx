import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { PageErrorBoundary } from "../src/components/PageErrorBoundary";
import {
  CHUNK_RELOAD_COOLDOWN_MS,
  CHUNK_RELOAD_STORAGE_KEY,
  installVitePreloadErrorRecovery,
  isChunkLoadError,
  resetChunkRecoveryStateForTests,
  tryReloadOnceForChunkError,
} from "../src/utils/chunkRecovery";

function Boom({ error }: { error: Error }): null {
  throw error;
}

describe("chunkRecovery & PageErrorBoundary", () => {
  const spies: Array<{ mockRestore: () => void }> = [];
  const trackSpy = <T extends { mockRestore: () => void }>(spy: T): T => {
    spies.push(spy);
    return spy;
  };

  beforeEach(() => {
    window.sessionStorage.clear();
    resetChunkRecoveryStateForTests();
  });

  afterEach(() => {
    cleanup();
    while (spies.length) {
      spies.pop()?.mockRestore();
    }
  });

  it("recognizes Vite and browser dynamic chunk load errors without false positives", () => {
    expect(isChunkLoadError(new TypeError("Failed to fetch dynamically imported module: https://host/assets/LiveExecPage-abc.js"))).toBe(true);
    expect(isChunkLoadError(new Error("Unable to preload CSS for /assets/LiveExecPage-abc.css"))).toBe(true);
    expect(isChunkLoadError(new Error("Importing a module script failed."))).toBe(true);
    expect(isChunkLoadError(new Error("Unexpected undefined property"))).toBe(false);
    expect(isChunkLoadError(null)).toBe(false);
  });

  it("reloads once on vite:preloadError, deduplicates same-tick JS+CSS failures, and respects cooldown", () => {
    const reload = vi.fn();
    const dispose = installVitePreloadErrorRecovery(window, reload);

    const jsEvent = new Event("vite:preloadError", { cancelable: true });
    const cssEvent = new Event("vite:preloadError", { cancelable: true });
    window.dispatchEvent(jsEvent);
    window.dispatchEvent(cssEvent);

    expect(reload).toHaveBeenCalledTimes(1);
    expect(jsEvent.defaultPrevented).toBe(true);
    expect(cssEvent.defaultPrevented).toBe(true);

    // Simulate the reloaded page hitting another chunk error immediately within cooldown
    resetChunkRecoveryStateForTests();
    const secondLoadEvent = new Event("vite:preloadError", { cancelable: true });
    window.dispatchEvent(secondLoadEvent);
    expect(reload).toHaveBeenCalledTimes(1);
    expect(secondLoadEvent.defaultPrevented).toBe(false);

    // After cooldown expires, reload is allowed again
    const pastTs = Date.now() - CHUNK_RELOAD_COOLDOWN_MS - 500;
    window.sessionStorage.setItem(CHUNK_RELOAD_STORAGE_KEY, String(pastTs));
    const afterCooldownEvent = new Event("vite:preloadError", { cancelable: true });
    window.dispatchEvent(afterCooldownEvent);
    expect(reload).toHaveBeenCalledTimes(2);
    expect(afterCooldownEvent.defaultPrevented).toBe(true);

    dispose();
  });

  it("does not loop auto-reload when sessionStorage throws SecurityError", () => {
    trackSpy(vi.spyOn(Storage.prototype, "getItem")).mockImplementation(() => {
      throw new DOMException("blocked", "SecurityError");
    });
    const reload = vi.fn();
    expect(tryReloadOnceForChunkError(reload)).toBe(false);
    expect(reload).not.toHaveBeenCalled();
  });

  it("auto-reloads once on chunk error inside PageErrorBoundary and shows manual fallback during cooldown", () => {
    trackSpy(vi.spyOn(console, "error")).mockImplementation(() => undefined);
    const reload = vi.fn();
    const chunkErr = new TypeError("Failed to fetch dynamically imported module: /assets/LiveExecPage-old.js");

    const { unmount } = render(
      <PageErrorBoundary scope="page" resetKey="live-exec" reloadFn={reload}>
        <Boom error={chunkErr} />
      </PageErrorBoundary>,
    );
    expect(reload).toHaveBeenCalledTimes(1);
    expect(screen.getByText("检测到新版本，正在自动刷新页面…")).toBeTruthy();
    unmount();

    // After reload, if chunk still fails inside cooldown, render manual recovery card instead of white screen
    resetChunkRecoveryStateForTests();
    render(
      <PageErrorBoundary scope="page" resetKey="live-exec" reloadFn={reload}>
        <Boom error={chunkErr} />
      </PageErrorBoundary>,
    );
    expect(reload).toHaveBeenCalledTimes(1);
    expect(screen.getByText("页面资源已更新或加载失败")).toBeTruthy();
    expect(screen.queryByRole("button", { name: "重试当前页" })).toBeNull();

    fireEvent.click(screen.getByRole("button", { name: "立即刷新页面" }));
    expect(reload).toHaveBeenCalledTimes(2);
    expect(window.sessionStorage.getItem(CHUNK_RELOAD_STORAGE_KEY)).toBeNull();
  });

  it("recovers from a single-page runtime error when resetKey changes or retry is clicked", () => {
    trackSpy(vi.spyOn(console, "error")).mockImplementation(() => undefined);
    let shouldThrow = true;
    function FlakyPage() {
      if (shouldThrow) throw new Error("transient render crash");
      return <div>healthy page</div>;
    }

    const { rerender } = render(
      <PageErrorBoundary scope="page" resetKey="live-exec">
        <FlakyPage />
      </PageErrorBoundary>,
    );
    expect(screen.getByText("当前页面加载异常")).toBeTruthy();

    shouldThrow = false;
    fireEvent.click(screen.getByRole("button", { name: "重试当前页" }));
    expect(screen.getByText("healthy page")).toBeTruthy();

    shouldThrow = true;
    rerender(
      <PageErrorBoundary scope="page" resetKey="live-exec">
        <FlakyPage />
      </PageErrorBoundary>,
    );
    expect(screen.getByText("当前页面加载异常")).toBeTruthy();

    shouldThrow = false;
    rerender(
      <PageErrorBoundary scope="page" resetKey="dashboard">
        <FlakyPage />
      </PageErrorBoundary>,
    );
    expect(screen.getByText("healthy page")).toBeTruthy();
  });
});
