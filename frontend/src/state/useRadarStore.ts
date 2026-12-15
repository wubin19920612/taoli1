import { useCallback, useEffect, useMemo, useRef, useState } from "react";

import { getHealth, listOpportunities } from "../api/client";
import type { HealthStatus, Opportunity, OpportunityFilters } from "../api/types";
import { isPageHidden, onPageVisible, startAdaptivePoll } from "../utils/pageVisibility";

interface RadarState {
  opportunities: Opportunity[];
  health: HealthStatus | null;
  loading: boolean;
  error: string;
  refresh: (options?: RefreshOptions) => Promise<void>;
}

interface RefreshOptions {
  force?: boolean;
  showLoading?: boolean;
}

interface RadarStoreOptions {
  autoRefresh?: boolean;
  refreshIntervalMs?: number;
}

export function useRadarStore(
  filters: OpportunityFilters,
  enabled = true,
  options: RadarStoreOptions = {}
): RadarState {
  const [opportunities, setOpportunities] = useState<Opportunity[]>([]);
  const [health, setHealth] = useState<HealthStatus | null>(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState("");
  const hasLoadedRef = useRef(false);
  const inFlightRef = useRef(false);
  const requestIdRef = useRef(0);
  const autoRefresh = options.autoRefresh ?? true;
  const refreshIntervalMs = Math.max(options.refreshIntervalMs ?? 8000, 5000);
  const filterKey = useMemo(() => JSON.stringify(filters), [filters]);
  const stableFilters = useMemo(() => filters, [filterKey]);

  const refresh = useCallback(async (refreshOptions: RefreshOptions = {}) => {
    if (!enabled) {
      return;
    }
    if (inFlightRef.current && !refreshOptions.force) {
      return;
    }
    const requestId = requestIdRef.current + 1;
    requestIdRef.current = requestId;
    inFlightRef.current = true;
    const showLoading = refreshOptions.showLoading ?? !hasLoadedRef.current;
    if (showLoading) {
      setLoading(true);
    }
    setError("");
    try {
      const [nextHealth, rows] = await Promise.all([
        getHealth(),
        listOpportunities(stableFilters)
      ]);
      if (requestId !== requestIdRef.current) {
        return;
      }
      setHealth(nextHealth);
      setOpportunities(rows);
      hasLoadedRef.current = true;
    } catch (exc) {
      if (requestId !== requestIdRef.current) {
        return;
      }
      setError(exc instanceof Error ? exc.message : String(exc));
    } finally {
      if (requestId === requestIdRef.current) {
        inFlightRef.current = false;
        setLoading(false);
      }
    }
  }, [enabled, stableFilters]);

  useEffect(() => {
    // Do not label rows from the previous exchange/sort as the new result.
    setOpportunities([]);
    hasLoadedRef.current = false;
  }, [stableFilters]);

  useEffect(() => {
    if (!enabled) {
      requestIdRef.current += 1;
      setLoading(false);
      return undefined;
    }
    if (!isPageHidden()) {
      void refresh({ force: true, showLoading: !hasLoadedRef.current });
    }
    if (!autoRefresh) {
      let offVisible: (() => void) | null = null;
      if (!hasLoadedRef.current) {
        offVisible = onPageVisible(() => {
          if (!hasLoadedRef.current && !isPageHidden()) {
            void refresh({ force: true, showLoading: true });
            offVisible?.();
            offVisible = null;
          }
        });
      }
      return () => {
        offVisible?.();
        requestIdRef.current += 1;
        inFlightRef.current = false;
      };
    }
    const stopPoll = startAdaptivePoll(() => {
      void refresh({ showLoading: false });
    }, {
      activeMs: refreshIntervalMs,
      blurredMs: Math.min(120_000, refreshIntervalMs * 4),
      focusCatchupMinAgeMs: refreshIntervalMs,
      refreshOnVisible: true,
    });
    return () => {
      requestIdRef.current += 1;
      inFlightRef.current = false;
      stopPoll();
    };
  }, [autoRefresh, enabled, refresh, refreshIntervalMs]);

  return { opportunities, health, loading, error, refresh };
}
