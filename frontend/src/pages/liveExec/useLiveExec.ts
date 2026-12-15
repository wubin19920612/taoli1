import { useCallback, useEffect, useRef, useState } from "react";
import { flushSync } from "react-dom";
import { getLiveExec, type LiveExecResult, type LivePosition, type LiveResource, type LiveResources, type LiveSummary, type LiveTrade } from "../../api/liveExec";
import { isPageHidden, startAdaptivePoll } from "../../utils/pageVisibility";
import { usePollingHealth } from "./usePollingHealth";

type Results = { [K in LiveResource]?: LiveExecResult<LiveResources[K]> };
const resources: LiveResource[] = ["summary", "positions", "trades", "stats"];

function mergeTrades(previous: LiveTrade[], next: LiveTrade[]): LiveTrade[] {
  const rows = new Map(previous.map(row => [row.id, row]));
  next.forEach(row => rows.set(row.id, row));
  return [...rows.values()].sort((a, b) => (b.closed_at ?? "").localeCompare(a.closed_at ?? ""));
}

export function useLiveExec() {
  const { health, record, invalidate, writesBlocked } = usePollingHealth(resources);
  const [results, setResults] = useState<Results>({});
  const [loadingMore, setLoadingMore] = useState(false);
  const [hasMore, setHasMore] = useState(true);
  const loadMoreRef = useRef<(before: string) => void>(() => undefined);
  const refreshSummaryRef = useRef<() => Promise<LiveSummary | null>>(async () => null);
  const refreshPositionsRef = useRef<() => Promise<{ summary: LiveSummary | null; positions: LivePosition[] | null }>>(async () => ({ summary: null, positions: null }));
  const refreshSummary = useCallback(() => refreshSummaryRef.current(), []);
  const refreshPositions = useCallback(() => refreshPositionsRef.current(), []);

  useEffect(() => {
    let active = true;
    let paginated = false;
    const pending = new Map<LiveResource, AbortController>();
    const load = async <K extends LiveResource>(resource: K, before?: string, force = false): Promise<LiveResources[K] | null> => {
      if (!active || isPageHidden() || (pending.has(resource) && !force)) return null;
      pending.get(resource)?.abort();
      const controller = new AbortController();
      pending.set(resource, controller);
      if (force) {
        setResults(previous => ({ ...previous, [resource]: undefined }));
        invalidate([resource]);
      }
      if (before) { paginated = true; setLoadingMore(true); }
      const result = await getLiveExec(resource, controller.signal, before);
      const accepted = active && !controller.signal.aborted && !isPageHidden();
      if (accepted) {
        const publish = () => {
          record(resource, result.available ? undefined : result.error);
          setResults(previous => {
            if (!result.available) return previous;
            if (resource !== "trades") return { ...previous, [resource]: result };
            const incoming = (result.data ?? []) as LiveTrade[];
            const old = previous.trades?.available ? previous.trades.data ?? [] : [];
            return { ...previous, trades: { available: true, data: mergeTrades(old, incoming) } };
          });
        };
        // A write preflight reads the latest disabled ref after this promise resolves.
        // Commit the forced result and its health before returning that evidence.
        if (force) flushSync(publish);
        else publish();
        if (resource === "trades" && result.available) {
          const rows = (result.data ?? []) as LiveTrade[];
          // A cursor must move backwards; an empty/repeated page ends pagination.
          if (before) setHasMore(rows.some(row => row.closed_at && row.closed_at < before));
          else if (!paginated) setHasMore(rows.length > 0);
        }
      }
      if (pending.get(resource) === controller) {
        pending.delete(resource);
        if (active && before) setLoadingMore(false);
      }
      return accepted && result.available ? result.data : null;
    };
    const refresh = (keys: LiveResource[]) => keys.forEach(key => { void load(key); });
    loadMoreRef.current = before => { void load("trades", before); };
    refreshSummaryRef.current = () => load("summary", undefined, true);
    refreshPositionsRef.current = async () => {
      const [nextSummary, nextPositions] = await Promise.all([
        load("summary", undefined, true),
        load("positions", undefined, true),
        load("trades", undefined, false),
      ]);
      return { summary: nextSummary, positions: nextPositions };
    };
    refresh(resources);
    const stopFast = startAdaptivePoll(() => refresh(["summary", "positions"]), {
      activeMs: 5000,
      blurredMs: 20_000,
      focusCatchupMinAgeMs: 5000,
      refreshOnVisible: true,
      onHidden: () => {
        pending.forEach(controller => controller.abort());
        pending.clear();
        setLoadingMore(false);
      },
    });
    const stopSlow = startAdaptivePoll(() => refresh(["trades", "stats"]), {
      activeMs: 30_000,
      blurredMs: 90_000,
      focusCatchupMinAgeMs: 30_000,
      refreshOnVisible: true,
    });
    return () => {
      active = false;
      refreshSummaryRef.current = async () => null;
      refreshPositionsRef.current = async () => ({ summary: null, positions: null });
      stopFast();
      stopSlow();
      pending.forEach(controller => controller.abort());
    };
  }, [record, invalidate]);

  const error = resources.map(key => health[key]).find(state => state.failures >= 2)?.error ?? null;
  const coreError = (["summary", "positions"] as const)
    .map(key => health[key])
    .find(state => state.failures >= 2)?.error ?? null;
  const partialErrors = (["trades", "stats"] as const)
    .filter(key => health[key].failures >= 2 && Boolean(health[key].error))
    .map(key => ({ key, error: health[key].error! }));
  const data = <K extends LiveResource>(key: K): LiveResources[K] | null => {
    const result = results[key];
    return result?.available ? result.data : null;
  };
  const trades = data("trades") ?? [];
  const cursor = trades[trades.length - 1]?.closed_at;
  return { summary: data("summary"), positions: data("positions") ?? [], trades, stats: data("stats"),
    error, coreError, partialErrors, health, writesBlocked, loadingMore, refreshSummary, refreshPositions, canLoadMore: hasMore && Boolean(cursor) && !health.trades.unsafe,
    loadMore: () => { if (cursor) loadMoreRef.current(cursor); } };
}
