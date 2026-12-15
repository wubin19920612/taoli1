let windowBlurred = false;
let focusInitialized = false;
let globalListenersInstalled = false;

function canTrustDocumentHasFocus(): boolean {
  if (typeof document === "undefined" || typeof document.hasFocus !== "function") return false;
  const isJsdom = typeof navigator !== "undefined" && /\bjsdom\b/i.test(navigator.userAgent);
  if (!isJsdom) return true;
  // jsdom 默认 document.hasFocus() 恒为 false；仅在测试显式 spy/mock 时信任其返回值。
  return Object.prototype.hasOwnProperty.call(document, "hasFocus");
}

function syncWindowFocusFromDocument(): void {
  if (canTrustDocumentHasFocus()) {
    windowBlurred = !document.hasFocus();
  }
  focusInitialized = true;
}

function ensureGlobalFocusListeners(): void {
  if (!focusInitialized) {
    syncWindowFocusFromDocument();
  }
  if (globalListenersInstalled || typeof window === "undefined") return;
  globalListenersInstalled = true;
  window.addEventListener("blur", () => {
    windowBlurred = true;
    focusInitialized = true;
  });
  window.addEventListener("focus", () => {
    windowBlurred = false;
    focusInitialized = true;
  });
  if (typeof document !== "undefined") {
    document.addEventListener("visibilitychange", () => {
      if (document.visibilityState === "visible") {
        syncWindowFocusFromDocument();
      }
    });
  }
}

export function isPageHidden(): boolean {
  return typeof document !== "undefined" && document.visibilityState === "hidden";
}

export function isWindowBlurred(): boolean {
  ensureGlobalFocusListeners();
  return windowBlurred;
}

export function isWindowBackgrounded(): boolean {
  return isPageHidden() || isWindowBlurred();
}

export function resetWindowFocusForTest(): void {
  windowBlurred = false;
  focusInitialized = false;
}

/** Registers a callback fired when the page goes from hidden to visible. Returns an unsubscribe function. */
export function onPageVisible(callback: () => void): () => void {
  if (typeof document === "undefined") return () => undefined;
  const handler = () => {
    if (document.visibilityState === "visible") callback();
  };
  document.addEventListener("visibilitychange", handler);
  return () => document.removeEventListener("visibilitychange", handler);
}

export type VisibilityTransitionReason = "visibility" | "focus" | "blur";

/** Subscribes to visibilitychange, window focus, and window blur transitions. */
export function subscribeVisibilityAndFocus(callback: (reason: VisibilityTransitionReason) => void): () => void {
  ensureGlobalFocusListeners();
  if (typeof document === "undefined" || typeof window === "undefined") return () => undefined;
  const onVis = () => {
    if (document.visibilityState === "visible") {
      syncWindowFocusFromDocument();
    }
    callback("visibility");
  };
  const onFocus = () => {
    windowBlurred = false;
    focusInitialized = true;
    callback("focus");
  };
  const onBlur = () => {
    windowBlurred = true;
    focusInitialized = true;
    callback("blur");
  };
  document.addEventListener("visibilitychange", onVis);
  window.addEventListener("focus", onFocus);
  window.addEventListener("blur", onBlur);
  return () => {
    document.removeEventListener("visibilitychange", onVis);
    window.removeEventListener("focus", onFocus);
    window.removeEventListener("blur", onBlur);
  };
}

export interface AdaptivePollOptions {
  /** 前台可见且聚焦时的轮询周期（毫秒）。 */
  activeMs: number;
  /** 可见但窗口失焦/后台遮挡时的降频周期（毫秒），默认 4 倍 activeMs（上限 120s）。 */
  blurredMs?: number;
  /** 窗口重新获得焦点时距上次执行超过该阈值则立即补拉（毫秒），默认等于 activeMs。 */
  focusCatchupMinAgeMs?: number;
  /** 页面从 hidden 切回 visible 时是否立即补拉，默认 true。 */
  refreshOnVisible?: boolean;
  /** 当 refreshOnVisible 为 false 时，切回可见若距上次执行已超过该阈值则按需补拉，否则保留剩余间隔继续计时。 */
  visibleCatchupMinAgeMs?: number;
  /** 页面进入 hidden 时触发的可选清理回调。 */
  onHidden?: () => void;
}

/**
 * 三档可见性自适应调度器：
 * - hidden（托盘隐藏 / 最小化 / 后台标签页）：完全停止定时器，零唤醒；
 * - blurred（桌面窗口可见但失焦/被其他软件遮挡）：平滑降频至 blurredMs；
 * - visible + focused：按 activeMs 满速刷新，聚焦瞬间若已超期立即补拉。
 */
export function startAdaptivePoll(callback: () => void, options: AdaptivePollOptions): () => void {
  ensureGlobalFocusListeners();
  const activeMs = Math.max(50, options.activeMs);
  const blurredMs = Math.max(activeMs, options.blurredMs ?? Math.min(120_000, activeMs * 4));
  const catchupMinAge = options.focusCatchupMinAgeMs ?? activeMs;
  const refreshOnVisible = options.refreshOnVisible ?? true;
  const visibleCatchupMinAge = options.visibleCatchupMinAgeMs;
  let stopped = false;
  let timer: number | null = null;
  let lastRunAt = Date.now();

  const clear = () => {
    if (timer !== null) {
      window.clearTimeout(timer);
      timer = null;
    }
  };

  const currentInterval = () => (isWindowBlurred() ? blurredMs : activeMs);

  const schedule = (delayMs?: number) => {
    clear();
    if (stopped || isPageHidden()) return;
    const wait = Math.max(50, delayMs ?? currentInterval());
    timer = window.setTimeout(() => {
      timer = null;
      if (stopped || isPageHidden()) return;
      lastRunAt = Date.now();
      callback();
      schedule();
    }, wait);
  };

  const runNowAndSchedule = () => {
    if (stopped || isPageHidden()) return;
    lastRunAt = Date.now();
    callback();
    schedule();
  };

  const off = subscribeVisibilityAndFocus((reason) => {
    if (stopped) return;
    if (isPageHidden()) {
      clear();
      if (reason === "visibility") options.onHidden?.();
      return;
    }
    const elapsed = Date.now() - lastRunAt;
    if (reason === "visibility") {
      if (refreshOnVisible) {
        runNowAndSchedule();
      } else if (visibleCatchupMinAge !== undefined) {
        if (elapsed >= visibleCatchupMinAge) {
          runNowAndSchedule();
        } else {
          schedule(Math.max(50, currentInterval() - elapsed));
        }
      } else {
        lastRunAt = Date.now();
        schedule();
      }
      return;
    }
    if (reason === "focus" && elapsed >= catchupMinAge) {
      runNowAndSchedule();
      return;
    }
    const target = currentInterval();
    schedule(Math.max(50, target - elapsed));
  });

  if (!isPageHidden()) {
    schedule();
  }

  return () => {
    stopped = true;
    clear();
    off();
  };
}
