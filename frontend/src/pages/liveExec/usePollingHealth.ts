import { useCallback, useEffect, useRef, useState } from "react";
import { isPageHidden, isWindowBlurred, subscribeVisibilityAndFocus } from "../../utils/pageVisibility";

type Observation = { updatedAt: number | null; since: number; failures: number; error?: string };
export type PollingHealth = { unsafe: boolean; stale: boolean; ageSeconds: number; failures: number; error?: string };

const STALE_AGE_MS = 30_000;

function sameHealthRecord<K extends string>(
  prev: Record<K, PollingHealth> | null,
  next: Record<K, PollingHealth>,
  keys: readonly K[],
): boolean {
  if (!prev) return false;
  for (const key of keys) {
    const a = prev[key];
    const b = next[key];
    if (
      !a
      || a.unsafe !== b.unsafe
      || a.stale !== b.stale
      || a.ageSeconds !== b.ageSeconds
      || a.failures !== b.failures
      || a.error !== b.error
    ) {
      return false;
    }
  }
  return true;
}

export function usePollingHealth<K extends string>(keys: readonly K[], extraDeadlines?: readonly number[]) {
  const [observations, setObservations] = useState(() => Object.fromEntries(keys.map(key =>
    [key, { updatedAt: null, since: Date.now(), failures: 0 }])) as Record<K, Observation>);
  const [now, setNow] = useState(Date.now);
  const renderNow = Math.max(now, Date.now());
  const lastRenderNowRef = useRef(renderNow);
  lastRenderNowRef.current = renderNow;
  const prevHealthRef = useRef<Record<K, PollingHealth> | null>(null);

  useEffect(() => {
    let timer: number | null = null;
    const clear = () => {
      if (timer !== null) {
        window.clearTimeout(timer);
        timer = null;
      }
    };
    const schedule = () => {
      clear();
      if (isPageHidden()) return;
      const current = Date.now();
      let staleAnchor = Infinity;
      let earliestExpiry = Infinity;
      let missedDeadline = false;
      for (const obs of Object.values(observations) as Observation[]) {
        const base = obs.updatedAt ?? obs.since;
        const age = Math.max(0, current - base);
        if (obs.failures >= 2 || age > STALE_AGE_MS) {
          // 多个过期资源共享同一基准时钟（取最早过期源），避免毫秒偏移不同导致每秒触发多次重渲染。
          staleAnchor = Math.min(staleAnchor, base);
          const expiryAt = base + STALE_AGE_MS + 1;
          if (obs.failures < 2 && expiryAt > lastRenderNowRef.current && expiryAt <= current) {
            missedDeadline = true;
          }
        } else {
          earliestExpiry = Math.min(earliestExpiry, base + STALE_AGE_MS + 1);
        }
      }
      if (extraDeadlines) {
        for (const ts of extraDeadlines) {
          if (!Number.isFinite(ts)) continue;
          if (ts <= current) {
            // 渲染与 effect 重建之间已跨过外部安全红线（如 20s 远端快照），立刻同步一次状态，绝不延迟拦截。
            if (ts > lastRenderNowRef.current) {
              missedDeadline = true;
            }
          } else {
            earliestExpiry = Math.min(earliestExpiry, ts);
          }
        }
      }
      if (missedDeadline) {
        setNow(current);
      }
      // 数据全部新鲜时 PollingStatus 不显示秒数，仅按最早过期红线（30s / 外部 20s 快照）定点唤醒；
      // 一旦出现过期或连续失败，切回统一 1s（失焦 4s）刷新过期秒数，绝不延迟安全拦截。
      const expiryWait = Number.isFinite(earliestExpiry) ? Math.max(1, earliestExpiry - current) : Infinity;
      let staleWait = Infinity;
      if (Number.isFinite(staleAnchor)) {
        const step = isWindowBlurred() ? 4000 : 1000;
        const anchorAge = Math.max(0, current - staleAnchor);
        const rem = step - (anchorAge % step);
        staleWait = Math.max(1, rem > 0 ? rem : step);
      }
      const delay = Math.min(expiryWait, staleWait);
      if (!Number.isFinite(delay)) return;
      timer = window.setTimeout(() => {
        timer = null;
        if (isPageHidden()) return;
        setNow(Date.now());
        schedule();
      }, delay);
    };

    const handleVisibilityOrFocus = () => {
      if (isPageHidden()) {
        clear();
      } else {
        setNow(Date.now());
        schedule();
      }
    };

    schedule();
    const off = subscribeVisibilityAndFocus(handleVisibilityOrFocus);
    return () => {
      clear();
      off();
    };
  }, [observations, extraDeadlines]);

  const record = useCallback((key: K, error?: string, at = Date.now()) => {
    setObservations(old => ({ ...old, [key]: error !== undefined
      ? { ...old[key], failures: old[key].failures + 1, error: error || "request_failed" }
      : { updatedAt: at, since: at, failures: 0 } }));
    setNow(Date.now());
  }, []);
  const invalidate = useCallback((invalid: readonly K[]) => {
    setObservations(old => {
      const next = { ...old };
      for (const key of invalid) next[key] = { ...old[key], updatedAt: null };
      return next;
    });
  }, []);

  const computedHealth = Object.fromEntries(keys.map(key => {
    const observation = observations[key];
    const age = Math.max(0, renderNow - (observation.updatedAt ?? observation.since));
    return [key, { unsafe: observation.updatedAt === null || observation.failures > 0 || age > STALE_AGE_MS,
      stale: observation.failures >= 2 || age > STALE_AGE_MS, ageSeconds: Math.floor(age / 1000),
      failures: observation.failures, error: observation.error }];
  })) as Record<K, PollingHealth>;

  const health = sameHealthRecord(prevHealthRef.current, computedHealth, keys)
    ? prevHealthRef.current!
    : (prevHealthRef.current = computedHealth);

  return { health, record, invalidate, writesBlocked: keys.some(key => health[key].unsafe) };
}
