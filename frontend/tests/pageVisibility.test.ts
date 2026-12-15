import { afterEach, describe, expect, it, vi } from "vitest";

import {
  isPageHidden,
  isWindowBlurred,
  onPageVisible,
  resetWindowFocusForTest,
  startAdaptivePoll,
} from "../src/utils/pageVisibility";

function setVisibility(state: "visible" | "hidden") {
  Object.defineProperty(document, "visibilityState", { configurable: true, get: () => state });
  document.dispatchEvent(new Event("visibilitychange"));
}

afterEach(() => {
  Reflect.deleteProperty(document, "visibilityState");
  vi.restoreAllMocks();
  resetWindowFocusForTest();
  vi.useRealTimers();
});

describe("pageVisibility", () => {
  it("reports hidden state from document.visibilityState", () => {
    setVisibility("visible");
    expect(isPageHidden()).toBe(false);
    setVisibility("hidden");
    expect(isPageHidden()).toBe(true);
  });

  it("fires the callback only when the page becomes visible", () => {
    const callback = vi.fn();
    setVisibility("visible");
    const off = onPageVisible(callback);
    setVisibility("hidden");
    expect(callback).not.toHaveBeenCalled();
    setVisibility("visible");
    expect(callback).toHaveBeenCalledTimes(1);
    off();
    setVisibility("hidden");
    setVisibility("visible");
    expect(callback).toHaveBeenCalledTimes(1);
  });

  it("throttles on window blur, catches up on focus, and leaves zero timers while hidden", () => {
    vi.useFakeTimers();
    setVisibility("visible");
    const tick = vi.fn();
    const onHidden = vi.fn();
    const stop = startAdaptivePoll(tick, {
      activeMs: 5000,
      blurredMs: 20_000,
      focusCatchupMinAgeMs: 5000,
      onHidden,
    });

    vi.advanceTimersByTime(5000);
    expect(tick).toHaveBeenCalledTimes(1);

    // 失焦后 10 秒内不再按 5 秒触发，直到 20 秒降频周期才触发一次
    window.dispatchEvent(new Event("blur"));
    expect(isWindowBlurred()).toBe(true);
    vi.advanceTimersByTime(10_000);
    expect(tick).toHaveBeenCalledTimes(1);
    vi.advanceTimersByTime(10_000);
    expect(tick).toHaveBeenCalledTimes(2);

    // 失焦经过 8 秒后重新聚焦：超过 5 秒阈值立即补拉一次
    vi.advanceTimersByTime(8000);
    window.dispatchEvent(new Event("focus"));
    expect(isWindowBlurred()).toBe(false);
    expect(tick).toHaveBeenCalledTimes(3);

    // 页面进入隐藏后：彻底清空定时器（零 timer 残留），3 分钟内零唤醒
    setVisibility("hidden");
    expect(onHidden).toHaveBeenCalledTimes(1);
    expect(vi.getTimerCount()).toBe(0);
    vi.advanceTimersByTime(180_000);
    expect(tick).toHaveBeenCalledTimes(3);

    // 恢复可见时立即补刷一次，紧接着重复收到 focus 也不应双倍发请求
    setVisibility("visible");
    expect(tick).toHaveBeenCalledTimes(4);
    window.dispatchEvent(new Event("focus"));
    expect(tick).toHaveBeenCalledTimes(4);

    stop();
    expect(vi.getTimerCount()).toBe(0);
  });

  it("initializes blurred state from document.hasFocus and respects visibleCatchupMinAgeMs", () => {
    vi.useFakeTimers();
    vi.spyOn(document, "hasFocus").mockReturnValue(false);
    resetWindowFocusForTest();
    setVisibility("visible");
    expect(isWindowBlurred()).toBe(true);

    const tick = vi.fn();
    const stop = startAdaptivePoll(tick, {
      activeMs: 5000,
      blurredMs: 20_000,
      refreshOnVisible: false,
      visibleCatchupMinAgeMs: 30_000,
    });

    // 后台失焦启动：10 秒内不按 5 秒满速触发，20 秒才触发一次
    vi.advanceTimersByTime(10_000);
    expect(tick).toHaveBeenCalledTimes(0);
    vi.advanceTimersByTime(10_000);
    expect(tick).toHaveBeenCalledTimes(1);

    // 短暂隐藏 5 秒后切回可见：未达 30 秒补刷阈值，不立即重刷
    setVisibility("hidden");
    expect(vi.getTimerCount()).toBe(0);
    vi.advanceTimersByTime(5000);
    setVisibility("visible");
    expect(tick).toHaveBeenCalledTimes(1);

    // 长时间隐藏 35 秒后切回可见：超过 30 秒补刷阈值，立即补刷一次
    setVisibility("hidden");
    vi.advanceTimersByTime(35_000);
    setVisibility("visible");
    expect(tick).toHaveBeenCalledTimes(2);

    stop();
    expect(vi.getTimerCount()).toBe(0);
  });
});
