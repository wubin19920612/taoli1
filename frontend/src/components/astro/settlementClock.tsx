import { memo, useSyncExternalStore } from "react";

import { isPageHidden } from "../../utils/pageVisibility";
import { formatCountdown, formatHmsCountdown } from "./AstroCardFormatters";

type ClockListener = () => void;

const listeners = new Set<ClockListener>();
let timerId: number | null = null;
let visibilityCleanup: (() => void) | null = null;
let cachedSecMs = Math.floor(Date.now() / 1000) * 1000;

function nowSecMs(): number {
  return Math.floor(Date.now() / 1000) * 1000;
}

function notifyAll(): void {
  for (const listener of listeners) {
    listener();
  }
}

function clearClockTimer(): void {
  if (timerId !== null && typeof window !== "undefined") {
    window.clearInterval(timerId);
    timerId = null;
  }
}

function startClockTimer(): void {
  if (timerId !== null || typeof window === "undefined") return;
  if (isPageHidden() || listeners.size === 0) return;
  timerId = window.setInterval(() => {
    if (isPageHidden()) {
      clearClockTimer();
      return;
    }
    const next = nowSecMs();
    if (next !== cachedSecMs) {
      cachedSecMs = next;
      notifyAll();
    }
  }, 1000);
}

function attachVisibilityListener(): void {
  if (visibilityCleanup !== null || typeof document === "undefined") return;
  const onVisibilityChange = () => {
    if (isPageHidden()) {
      clearClockTimer();
      return;
    }
    const next = nowSecMs();
    if (next !== cachedSecMs) {
      cachedSecMs = next;
      notifyAll();
    }
    startClockTimer();
  };
  document.addEventListener("visibilitychange", onVisibilityChange);
  visibilityCleanup = () => {
    document.removeEventListener("visibilitychange", onVisibilityChange);
  };
}

function detachVisibilityListener(): void {
  if (visibilityCleanup !== null) {
    visibilityCleanup();
    visibilityCleanup = null;
  }
}

function subscribeSettlementClock(listener: ClockListener): () => void {
  const wasEmpty = listeners.size === 0;
  listeners.add(listener);
  if (wasEmpty) {
    cachedSecMs = nowSecMs();
    attachVisibilityListener();
    startClockTimer();
  }
  return () => {
    listeners.delete(listener);
    if (listeners.size === 0) {
      clearClockTimer();
      detachVisibilityListener();
    }
  };
}

function getSettlementClockSnapshot(): number {
  if (listeners.size === 0) {
    // 无活跃订阅时按秒对齐惰性刷新：同一秒内恒定不撕裂，跨单测/切页重挂首帧零陈旧
    const cur = nowSecMs();
    if (cur !== cachedSecMs) {
      cachedSecMs = cur;
    }
  }
  return cachedSecMs;
}

export function useSettlementClockMs(): number {
  return useSyncExternalStore(
    subscribeSettlementClock,
    getSettlementClockSnapshot,
    getSettlementClockSnapshot
  );
}

export function resetSettlementClockForTest(): void {
  clearClockTimer();
  detachVisibilityListener();
  listeners.clear();
  cachedSecMs = nowSecMs();
}

export function getSettlementClockSubscriberCountForTest(): number {
  return listeners.size;
}

function remainingSecondsFromTarget(
  iso: string | null | undefined,
  fallbackTargetMs: number | null | undefined,
  nowMs: number
): number | null {
  if (iso) {
    const targetMs = Date.parse(iso);
    if (Number.isFinite(targetMs)) {
      return Math.max(0, Math.floor((targetMs - nowMs) / 1000));
    }
  }
  if (fallbackTargetMs !== null && fallbackTargetMs !== undefined && Number.isFinite(fallbackTargetMs)) {
    return Math.max(0, Math.floor((fallbackTargetMs - nowMs) / 1000));
  }
  return null;
}

export interface SettlementCountdownPairProps {
  nextFundingAtA: string | null;
  nextFundingAtB: string | null;
  fallbackTargetMsA: number | null;
  fallbackTargetMsB: number | null;
  fallbackSecondsA?: number | null;
  fallbackSecondsB?: number | null;
  isSpotA: boolean;
  isSpotB: boolean;
  warningColor: string;
  textColor: string;
}

export const SettlementCountdownPair = memo(function SettlementCountdownPair({
  nextFundingAtA,
  nextFundingAtB,
  fallbackTargetMsA,
  fallbackTargetMsB,
  fallbackSecondsA = null,
  fallbackSecondsB = null,
  isSpotA,
  isSpotB,
  warningColor,
  textColor,
}: SettlementCountdownPairProps) {
  const tickNowMs = useSettlementClockMs();
  const secA = isSpotA
    ? null
    : remainingSecondsFromTarget(nextFundingAtA, fallbackTargetMsA, tickNowMs) ??
      (fallbackSecondsA !== null && Number.isFinite(fallbackSecondsA)
        ? Math.max(0, Math.floor(fallbackSecondsA))
        : null);
  const secB = isSpotB
    ? null
    : remainingSecondsFromTarget(nextFundingAtB, fallbackTargetMsB, tickNowMs) ??
      (fallbackSecondsB !== null && Number.isFinite(fallbackSecondsB)
        ? Math.max(0, Math.floor(fallbackSecondsB))
        : null);
  const settleSoonA = secA !== null && secA <= 900;
  const settleSoonB = secB !== null && secB <= 900;

  return (
    <span className="astro-row-value">
      <span
        data-testid="funding-countdown-a"
        style={settleSoonA ? { color: warningColor, fontWeight: 600 } : undefined}
      >
        {formatHmsCountdown(secA)}
      </span>
      <span style={{ color: textColor }}> / </span>
      <span
        data-testid="funding-countdown-b"
        style={settleSoonB ? { color: warningColor, fontWeight: 600 } : undefined}
      >
        {formatHmsCountdown(secB)}
      </span>
    </span>
  );
});

export interface SettlementCountdownSingleProps {
  nextFundingAtA?: string | null;
  nextFundingAtB?: string | null;
  fallbackTargetMs?: number | null;
  fallbackSeconds?: number | null;
}

export const SettlementCountdownSingle = memo(function SettlementCountdownSingle({
  nextFundingAtA,
  nextFundingAtB,
  fallbackTargetMs,
  fallbackSeconds,
}: SettlementCountdownSingleProps) {
  const tickNowMs = useSettlementClockMs();
  const candidates: number[] = [];
  for (const iso of [nextFundingAtA, nextFundingAtB]) {
    if (iso) {
      const targetMs = Date.parse(iso);
      if (Number.isFinite(targetMs)) {
        candidates.push(Math.max(0, Math.floor((targetMs - tickNowMs) / 1000)));
      }
    }
  }
  let sec: number | null = null;
  if (candidates.length > 0) {
    sec = Math.min(...candidates);
  } else if (
    fallbackTargetMs !== null &&
    fallbackTargetMs !== undefined &&
    Number.isFinite(fallbackTargetMs)
  ) {
    sec = Math.max(0, Math.floor((fallbackTargetMs - tickNowMs) / 1000));
  } else if (
    fallbackSeconds !== null &&
    fallbackSeconds !== undefined &&
    Number.isFinite(fallbackSeconds)
  ) {
    sec = Math.max(0, Math.floor(fallbackSeconds));
  }

  return <>{formatCountdown(sec)}</>;
});
