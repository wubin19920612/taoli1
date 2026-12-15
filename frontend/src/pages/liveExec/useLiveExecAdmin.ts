import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { getLiveExecAdmin, hasLiveExecAdminSession, type LiveAdminResource, type LiveAdminResources } from "../../api/liveExec";
import { AUTH_REQUIRED_EVENT } from "../../api/auth";
import { isPageHidden, isWindowBlurred, startAdaptivePoll, subscribeVisibilityAndFocus } from "../../utils/pageVisibility";
import { usePollingHealth } from "./usePollingHealth";
import { REMOTE_SNAPSHOT_MAX_AGE_MS, remoteSnapshotFresh } from "./remotePositionView";

type Data = { [K in LiveAdminResource]: LiveAdminResources[K] | null };
const snapshotResources: LiveAdminResource[] = ["external-positions", "remote-positions", "external-liabilities"];
// 先拉取 3 个 5 秒实时安全快照，避免每 30 秒全量刷新时被慢接口 universe/mappings/audit 拖超 10 秒快照红线
const resources: LiveAdminResource[] = [...snapshotResources, "config", "universe", "mappings", "config/audit"];
const healthKeys = [...resources, "session"] as const;

export function useLiveExecAdmin() {
  const [data, setData] = useState<Data>({ config: null, universe: null, mappings: null, "config/audit": null,
    "external-positions": null, "remote-positions": null, "external-liabilities": null });
  const remoteSnapshotAt = data["remote-positions"]?.available === true && data["remote-positions"]?.stale === false
    ? data["remote-positions"]?.snapshot_at
    : null;
  const extraDeadlines = useMemo(() => {
    if (typeof remoteSnapshotAt !== "string") return undefined;
    const at = Date.parse(remoteSnapshotAt);
    return Number.isFinite(at) ? [at + REMOTE_SNAPSHOT_MAX_AGE_MS + 1] : undefined;
  }, [remoteSnapshotAt]);
  const { health, record, invalidate, writesBlocked } = usePollingHealth(healthKeys, extraDeadlines);
  const [errors, setErrors] = useState<Partial<Record<LiveAdminResource, string>>>({});
  const [hasAdminSession, setHasAdminSession] = useState(false);
  const current = useRef<AbortController | null>(null);
  const queued = useRef(new Set<LiveAdminResource>());
  const mounted = useRef(false);
  const refresh = useCallback(async (force = false, keys = resources): Promise<void> => {
    if (!mounted.current || isPageHidden()) return;
    if (current.current && !force) {
      keys.forEach(key => queued.current.add(key));
      return;
    }
    // Coalesce missed requests; a partial poll must never replace a queued full read.
    const requested = new Set([...keys, ...queued.current]);
    queued.current.clear();
    if (force || snapshotResources.some(key => requested.has(key)))
      snapshotResources.forEach(key => requested.add(key));
    keys = resources.filter(key => requested.has(key));
    current.current?.abort();
    const controller = new AbortController();
    current.current = controller;
    // An explicit post-write/conflict refresh must revoke old action evidence immediately.
    if (force) {
      setData(old => ({ ...old, ...Object.fromEntries(keys.map(key => [key, null])),
        "external-positions": null, "remote-positions": null, "external-liabilities": null }));
      invalidate([...keys, "external-positions", "remote-positions", "external-liabilities"]);
    }
    try {
      const hasSession = await hasLiveExecAdminSession(controller.signal);
      if (controller.signal.aborted || !mounted.current) return;
      if (hasSession !== null) setHasAdminSession(hasSession);
      record("session", hasSession === true ? undefined : "session_unverified");
      let nextData: Partial<Data> = {};
      let nextErrors: Partial<Record<LiveAdminResource, string | undefined>> = {};
      let successes: { resource: LiveAdminResource; at: number }[] = [];
      const flushBatch = () => {
        if (!Object.keys(nextData).length && !Object.keys(nextErrors).length && !successes.length) return;
        const batchData = nextData;
        const batchErrors = nextErrors;
        const batchSuccesses = successes;
        nextData = {};
        nextErrors = {};
        successes = [];
        setData(old => ({ ...old, ...batchData }));
        setErrors(old => ({ ...old, ...batchErrors }));
        batchSuccesses.forEach(({ resource, at }) => record(resource, undefined, at));
      };
      // The upstream has a bounded read slot; serialize the management reads.
      // 三项实时快照完成后立即原子提交，绝不等待后续慢配置/宇宙目录拖过 10s 窗口。
      const lastSnapshot = snapshotResources[snapshotResources.length - 1];
      for (const resource of keys) {
        const result = await getLiveExecAdmin(resource, controller.signal);
        if (controller.signal.aborted || !mounted.current) return;
        if (result.available) Object.assign(nextData, { [resource]: result.data });
        nextErrors[resource] = result.available ? undefined : result.error;
        if (!result.available) record(resource, result.error); // Revoke writes as soon as a read fails.
        else if (resource === "remote-positions"
          && !remoteSnapshotFresh(result.data as LiveAdminResources["remote-positions"], Date.now()))
          record(resource, "remote_snapshot_invalid");
        else successes.push({ resource, at: Date.now() });
        if (!force && resource === lastSnapshot) flushBatch();
      }
      flushBatch();
    } finally {
      if (current.current === controller) {
        current.current = null;
        if (queued.current.size > 0 && mounted.current && !isPageHidden())
          await refresh(false, []);
      }
    }
  }, [record, invalidate]);
  useEffect(() => {
    mounted.current = true;
    const handleHidden = () => {
      current.current?.abort();
      current.current = null;
      queued.current.clear();
      invalidate(healthKeys);
    };
    const expired = () => {
      setHasAdminSession(false);
      invalidate(["session"]);
      current.current?.abort(); current.current = null;
      queued.current.clear();
    };
    window.addEventListener(AUTH_REQUIRED_EVENT, expired);
    let lastFullAt = Date.now();
    let tick = 0;
    if (isPageHidden()) handleHidden();
    else void refresh();
    // Income is bound to the current ten-second snapshot. Refresh position evidence
    // and liability observations every five seconds in the same serial lane (throttled when blurred).
    const stopPoll = startAdaptivePoll(() => {
      const now = Date.now();
      const blurred = isWindowBlurred();
      tick += 1;
      const needFull = blurred
        ? now - lastFullAt >= 120_000
        : tick % 6 === 0 || now - lastFullAt >= 30_000;
      if (needFull) {
        lastFullAt = now;
        void refresh(false, resources);
      } else {
        void refresh(false, snapshotResources);
      }
    }, {
      activeMs: 5000,
      blurredMs: 20_000,
      focusCatchupMinAgeMs: 5000,
      refreshOnVisible: false,
      onHidden: handleHidden,
    });
    const offVisibilityOrFocus = subscribeVisibilityAndFocus((reason) => {
      if (isPageHidden()) return;
      const now = Date.now();
      if (reason === "visibility") {
        lastFullAt = now;
        tick = 0;
        void refresh();
      } else if (reason === "focus" && now - lastFullAt >= 30_000) {
        // 失焦期间若刚完成 5s 快照轮询，30s 慢配置源可能已过期，重新聚焦时独立立即补刷全量。
        lastFullAt = now;
        tick = 0;
        void refresh(false, resources);
      }
    });
    return () => {
      mounted.current = false; current.current?.abort(); current.current = null;
      queued.current.clear();
      stopPoll();
      offVisibilityOrFocus();
      window.removeEventListener(AUTH_REQUIRED_EVENT, expired);
    };
  }, [refresh, invalidate]);
  const snapshotFresh = remoteSnapshotFresh(data["remote-positions"], Date.now());
  const remoteHealth = health["remote-positions"];
  const mergedHealth = useMemo(() => ({
    ...health,
    "remote-positions": {
      ...remoteHealth,
      unsafe: remoteHealth.unsafe || !snapshotFresh,
      stale: remoteHealth.stale || (data["remote-positions"] !== null && !snapshotFresh),
    },
  }), [health, remoteHealth, snapshotFresh, data]);
  const allWritesBlocked = writesBlocked || !hasAdminSession || !snapshotFresh;
  return useMemo(() => ({
    data,
    errors,
    health: mergedHealth,
    writesBlocked: allWritesBlocked,
    refresh,
    hasAdminSession,
  }), [data, errors, mergedHealth, allWritesBlocked, refresh, hasAdminSession]);
}
