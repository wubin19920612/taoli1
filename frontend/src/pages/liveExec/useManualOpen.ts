import { useCallback, useEffect, useRef, useState } from "react";
import {
  generateManualOpenRequestId,
  getManualOpenCandidates,
  getManualOpenRequestStatus,
  isNormalizedDecimalInRange,
  isNormalizedPositiveDecimal,
  isValidManualCloseReason,
  ManualOpenApiError,
  manualOpenErrorText,
  requestManualOpenPreflight,
  submitManualOpenRequest,
  type ManualOpenCandidateItem,
  type ManualOpenCandidatesResponse,
  type ManualOpenSizeKind,
  type ManualOpenStatusResponse,
} from "../../api/liveExec";
import { isPageHidden } from "../../utils/pageVisibility";

const STORAGE_KEY = "crossex_manual_open_inflight_v1";
const BROADCAST_CHANNEL = "crossex-manual-open-sync";
const PREFLIGHT_POLL_DELAYS_MS = [300, 500, 1000, 1200];

export type ManualOpenPhase =
  | "edit"
  | "preflighting"
  | "review"
  | "expired"
  | "submitting"
  | "verifying_timeout"
  | "tracking";

export interface ManualOpenDraft {
  pair_ref: string;
  sizeKind: ManualOpenSizeKind;
  sizeValue: string;
  maxSlippageBps: string;
  minNetSpreadBps: string;
  reason: string;
}

interface StoredInflight {
  client_request_id: string;
  pair_ref: string;
  expires_at_ms: number | null;
  boot_id: string | null;
  saved_at_ms: number;
  estimated_server_offset_ms: number;
}

const DEFAULT_DRAFT: ManualOpenDraft = {
  pair_ref: "",
  sizeKind: "notional_usdt",
  sizeValue: "10",
  maxSlippageBps: "8",
  minNetSpreadBps: "0",
  reason: "前端手动双腿开仓",
};

function readStoredInflight(): StoredInflight | null {
  try {
    const raw = window.sessionStorage.getItem(STORAGE_KEY);
    if (!raw) return null;
    const parsed = JSON.parse(raw) as Partial<StoredInflight>;
    if (!parsed || typeof parsed.client_request_id !== "string" || !/^[0-9a-f]{32}$/.test(parsed.client_request_id)) {
      return null;
    }
    return {
      client_request_id: parsed.client_request_id,
      pair_ref: typeof parsed.pair_ref === "string" ? parsed.pair_ref : "",
      expires_at_ms: typeof parsed.expires_at_ms === "number" ? parsed.expires_at_ms : null,
      boot_id: typeof parsed.boot_id === "string" ? parsed.boot_id : null,
      saved_at_ms: typeof parsed.saved_at_ms === "number" ? parsed.saved_at_ms : Date.now(),
      estimated_server_offset_ms: typeof parsed.estimated_server_offset_ms === "number" ? parsed.estimated_server_offset_ms : 0,
    };
  } catch {
    return null;
  }
}

function writeStoredInflight(value: StoredInflight | null): void {
  try {
    if (value === null) {
      window.sessionStorage.removeItem(STORAGE_KEY);
    } else {
      // 严禁把 preflight_token 写入 sessionStorage，仅保存请求号与过期核实元数据
      window.sessionStorage.setItem(STORAGE_KEY, JSON.stringify(value));
    }
  } catch {
    // 无痕模式或禁用存储时静默降级为纯内存状态
  }
}

function isPersistentSubmittedState(state: ManualOpenStatusResponse["state"]): boolean {
  return state !== "PREFLIGHTING" && state !== "READY";
}

export function useManualOpen({
  open,
  disabled,
  onTerminalRefresh,
}: {
  open: boolean;
  disabled: boolean;
  onTerminalRefresh: (status: ManualOpenStatusResponse) => void;
}) {
  const [candidates, setCandidates] = useState<ManualOpenCandidatesResponse | null>(null);
  const [candidatesLoading, setCandidatesLoading] = useState(false);
  const [candidatesError, setCandidatesError] = useState<string | null>(null);
  const [searchQuery, setSearchQuery] = useState("");
  const [draft, setDraft] = useState<ManualOpenDraft>(DEFAULT_DRAFT);
  const [phase, setPhase] = useState<ManualOpenPhase>("edit");
  const [requestId, setRequestId] = useState<string | null>(null);
  const [status, setStatus] = useState<ManualOpenStatusResponse | null>(null);
  const [acks, setAcks] = useState<{ oi_missing?: boolean; volume_too_low?: boolean }>({});
  const [error, setError] = useState<string | null>(null);
  const [blockingCodes, setBlockingCodes] = useState<string[]>([]);
  const [remainingMs, setRemainingMs] = useState<number>(0);
  const [canResubmitSameKey, setCanResubmitSameKey] = useState(false);
  const [timeoutConfirmedMissing, setTimeoutConfirmedMissing] = useState(false);
  const [otherTabActiveId, setOtherTabActiveId] = useState<string | null>(null);

  // preflight_token 仅驻留内存 Ref，绝不落 sessionStorage / localStorage
  const preflightTokenRef = useRef<string | null>(null);
  const deadlineMonoRef = useRef<number | null>(null);
  const timeoutUnlockMonoRef = useRef<number | null>(null);
  const serverOffsetRef = useRef<number>(0);
  const lastBootIdRef = useRef<string | null>(null);
  const expiresAtMsRef = useRef<number | null>(null);
  const writingRef = useRef(false);
  const mountedRef = useRef(true);
  const generationRef = useRef(0);
  const catalogGenRef = useRef(0);
  const catalogAbortRef = useRef<AbortController | null>(null);
  const phaseRef = useRef<ManualOpenPhase>(phase);
  phaseRef.current = phase;
  const disabledRef = useRef(disabled);
  disabledRef.current = disabled;
  const terminalNotifiedRef = useRef<string | null>(null);
  const pollTimerRef = useRef<number | null>(null);
  const pollAbortRef = useRef<AbortController | null>(null);
  const channelRef = useRef<BroadcastChannel | null>(null);

  const clearPoll = useCallback(() => {
    if (pollTimerRef.current !== null) {
      window.clearTimeout(pollTimerRef.current);
      pollTimerRef.current = null;
    }
    if (pollAbortRef.current) {
      pollAbortRef.current.abort();
      pollAbortRef.current = null;
    }
  }, []);

  const broadcast = useCallback((type: "active" | "cleared", id: string | null) => {
    try {
      channelRef.current?.postMessage({ type, id });
    } catch {
      // 忽略跨标签广播异常
    }
  }, []);

  useEffect(() => {
    mountedRef.current = true;
    if (typeof window !== "undefined" && typeof window.BroadcastChannel === "function") {
      try {
        const ch = new window.BroadcastChannel(BROADCAST_CHANNEL);
        ch.onmessage = (ev: MessageEvent) => {
          const payload = ev.data as { type?: string; id?: string | null } | null;
          if (!payload || !mountedRef.current) return;
          if (payload.type === "active" && typeof payload.id === "string") {
            setOtherTabActiveId(payload.id);
          } else if (payload.type === "cleared") {
            setOtherTabActiveId(prev => (payload.id === null || prev === payload.id ? null : prev));
          }
        };
        channelRef.current = ch;
      } catch {
        channelRef.current = null;
      }
    }
    return () => {
      mountedRef.current = false;
      clearPoll();
      catalogAbortRef.current?.abort();
      catalogAbortRef.current = null;
      channelRef.current?.close();
      channelRef.current = null;
    };
  }, [clearPoll]);

  const loadCandidates = useCallback(async (q = searchQuery) => {
    catalogGenRef.current += 1;
    const cGen = catalogGenRef.current;
    catalogAbortRef.current?.abort();
    const ac = new AbortController();
    catalogAbortRef.current = ac;
    setCandidatesLoading(true);
    setCandidatesError(null);
    try {
      const data = await getManualOpenCandidates({ q, limit: 100 }, ac.signal);
      if (!mountedRef.current || catalogGenRef.current !== cGen) return;
      setCandidates(prevCat => {
        // 若目录版本变更且当前在未提交复核/预检态，立即作废旧预检防止新旧标的/版本错位
        if (prevCat && prevCat.catalog_revision !== data.catalog_revision
            && (phaseRef.current === "review" || phaseRef.current === "preflighting")) {
          generationRef.current += 1;
          clearPoll();
          preflightTokenRef.current = null;
          deadlineMonoRef.current = null;
          setRemainingMs(0);
          setPhase("expired");
          setError("合约目录已更新，旧预检报价已作废，请重新预检");
        }
        return data;
      });
      setDraft(prev => {
        if (prev.pair_ref && data.items.some(it => it.pair_ref === prev.pair_ref)) return prev;
        if (phaseRef.current === "review" || phaseRef.current === "preflighting") {
          generationRef.current += 1;
          clearPoll();
          preflightTokenRef.current = null;
          deadlineMonoRef.current = null;
          setRemainingMs(0);
          setPhase("expired");
          setError("原所选标的已不在候选目录中，请重新选择并预检");
        }
        const firstEnabled = data.items.find(it => !it.disabled_reason) ?? data.items[0];
        return firstEnabled ? { ...prev, pair_ref: firstEnabled.pair_ref } : prev;
      });
    } catch (err) {
      if (!mountedRef.current || catalogGenRef.current !== cGen) return;
      if (err instanceof DOMException && err.name === "AbortError") return;
      setCandidatesError(err instanceof Error ? err.message : "加载候选目录失败");
    } finally {
      if (mountedRef.current && catalogGenRef.current === cGen) setCandidatesLoading(false);
    }
  }, [clearPoll, searchQuery]);

  const anchorDeadline = useCallback((st: ManualOpenStatusResponse) => {
    serverOffsetRef.current = st.server_time_ms - Date.now();
    if (st.boot_id) lastBootIdRef.current = st.boot_id;
    expiresAtMsRef.current = st.expires_at_ms;
    if (st.expires_at_ms != null && Number.isFinite(st.expires_at_ms)) {
      const rem = Math.max(0, st.expires_at_ms - st.server_time_ms);
      deadlineMonoRef.current = performance.now() + rem;
      timeoutUnlockMonoRef.current = performance.now() + rem + 2000;
      setRemainingMs(rem);
    } else {
      deadlineMonoRef.current = null;
      timeoutUnlockMonoRef.current = null;
      setRemainingMs(0);
    }
  }, []);

  const notifyTerminalOnce = useCallback((st: ManualOpenStatusResponse) => {
    if (st.terminal && !st.requires_attention) {
      writeStoredInflight(null);
      broadcast("cleared", st.client_request_id);
    }
    if (st.terminal && terminalNotifiedRef.current !== st.client_request_id) {
      terminalNotifiedRef.current = st.client_request_id;
      onTerminalRefresh(st);
    }
  }, [broadcast, onTerminalRefresh]);

  // 持续只读轮询（用于 tracking 与 verifying_timeout）
  const startStatusPolling = useCallback((targetId: string, mode: "tracking" | "verifying_timeout", gen: number) => {
    clearPoll();
    const run = async () => {
      if (!mountedRef.current || generationRef.current !== gen) return;
      const ac = new AbortController();
      pollAbortRef.current = ac;
      try {
        const res = await getManualOpenRequestStatus(targetId, ac.signal);
        if (!mountedRef.current || generationRef.current !== gen) return;
        if (res.found) {
          const st = res.data;
          setStatus(st);
          anchorDeadline(st);
          if (isPersistentSubmittedState(st.state)) {
            setCanResubmitSameKey(false);
            setTimeoutConfirmedMissing(false);
            setPhase("tracking");
            if (st.terminal && !st.requires_attention) {
              notifyTerminalOnce(st);
              return;
            }
            if (st.requires_attention) {
              notifyTerminalOnce(st);
            }
          } else if (mode === "verifying_timeout") {
            if (st.state === "READY") {
              const unexpired = st.expires_at_ms == null || st.server_time_ms <= st.expires_at_ms;
              if (unexpired && preflightTokenRef.current) {
                setCanResubmitSameKey(true);
                setError("原预检尚未受理且仍在有效期内，可使用原请求号原样重提（服务端幂等保护）");
                return;
              }
              if (unexpired) {
                // 页面刷新后丢失内存令牌但原单仍在有效期内：严禁提前解锁新预检，继续只读查态直至过期或被受理
                setCanResubmitSameKey(false);
                setError("原预检仍在有效期内（本地令牌已因刷新清除），持续只读核实中，过期后才可重新预检...");
                pollTimerRef.current = window.setTimeout(() => void run(), isPageHidden() ? 3000 : 1000);
                return;
              }
              setTimeoutConfirmedMissing(true);
              setError("原预检已超过有效期且未被受理，可安全重新预检");
              writeStoredInflight(null);
              broadcast("cleared", targetId);
              return;
            }
            if (st.state === "EXPIRED" || st.state === "REJECTED") {
              setTimeoutConfirmedMissing(true);
              setError(manualOpenErrorText(st.error_code, "原请求未受理，请重新预检"));
              writeStoredInflight(null);
              broadcast("cleared", targetId);
              return;
            }
          }
          const baseDelay = Math.max(500, Math.min(3000, st.poll_after_ms || 1000));
          const delay = isPageHidden() ? Math.max(baseDelay, 4000) : baseDelay;
          pollTimerRef.current = window.setTimeout(() => void run(), delay);
          return;
        }
        // 404 处理：基于单调时钟锚定的 expires_at + 2000ms（免疫本机墙钟跳变），且 tracking 态不因首次 404 立刻清在途
        if (mode === "verifying_timeout") {
          if (timeoutUnlockMonoRef.current !== null && performance.now() >= timeoutUnlockMonoRef.current) {
            setTimeoutConfirmedMissing(true);
            setCanResubmitSameKey(false);
            setError("已超过原预检有效期 + 2s 且服务端无该单号记录，确认未受理，可安全重新预检");
            writeStoredInflight(null);
            broadcast("cleared", targetId);
            return;
          }
          pollTimerRef.current = window.setTimeout(() => void run(), isPageHidden() ? 3000 : 1200);
          return;
        }
        setError("暂未查到该单号记录，保留原单号继续核实并请对照右侧持仓");
        pollTimerRef.current = window.setTimeout(() => void run(), isPageHidden() ? 4000 : 2000);
      } catch (err) {
        if (!mountedRef.current || generationRef.current !== gen) return;
        if (err instanceof DOMException && err.name === "AbortError") return;
        setError(err instanceof Error ? err.message : "查态失败，将继续按原单号重试");
        pollTimerRef.current = window.setTimeout(() => void run(), isPageHidden() ? 4000 : 1500);
      }
    };
    void run();
  }, [anchorDeadline, broadcast, clearPoll, notifyTerminalOnce]);

  // 抽屉打开时：加载候选列表 + 若 sessionStorage 有未终态请求则恢复查态
  useEffect(() => {
    if (!open) return;
    void loadCandidates();
    const stored = readStoredInflight();
    if (stored && phase === "edit" && !requestId) {
      generationRef.current += 1;
      const gen = generationRef.current;
      serverOffsetRef.current = stored.estimated_server_offset_ms;
      expiresAtMsRef.current = stored.expires_at_ms;
      lastBootIdRef.current = stored.boot_id;
      if (stored.expires_at_ms != null) {
        const rem = Math.max(0, stored.expires_at_ms - (Date.now() + stored.estimated_server_offset_ms));
        timeoutUnlockMonoRef.current = performance.now() + rem + 2000;
      } else {
        timeoutUnlockMonoRef.current = performance.now() + 17000;
      }
      setRequestId(stored.client_request_id);
      if (stored.pair_ref) {
        setDraft(prev => ({ ...prev, pair_ref: stored.pair_ref }));
      }
      setPhase("verifying_timeout");
      setError("检测到本标签页有未核实完结的手动开仓单号，正在只读查态恢复...");
      startStatusPolling(stored.client_request_id, "verifying_timeout", gen);
    }
  }, [open]);

  // 预检期与复核态监听可见性：切后台立即作废未提交预检/报价；复核态单调钟倒计时
  useEffect(() => {
    if (phase !== "review" && phase !== "preflighting") return;
    const onVis = () => {
      if (isPageHidden()) {
        generationRef.current += 1;
        clearPoll();
        preflightTokenRef.current = null;
        deadlineMonoRef.current = null;
        setRemainingMs(0);
        setPhase("expired");
        setError("页面曾切换至后台，为防止陈旧报价误下单已自动作废未提交预检，请重新预检");
      }
    };
    document.addEventListener("visibilitychange", onVis);
    if (phase !== "review") {
      return () => {
        document.removeEventListener("visibilitychange", onVis);
      };
    }
    const tick = () => {
      if (deadlineMonoRef.current == null) return;
      const rem = Math.max(0, Math.round(deadlineMonoRef.current - performance.now()));
      setRemainingMs(rem);
      if (rem <= 0) {
        preflightTokenRef.current = null;
        setPhase("expired");
        setError("预检报价已过期，请点击“重新预检”获取最新盘口");
      }
    };
    tick();
    const timer = window.setInterval(tick, 200);
    return () => {
      window.clearInterval(timer);
      document.removeEventListener("visibilitychange", onVis);
    };
  }, [clearPoll, phase]);

  // 任意参数变更立即销毁旧预检与旧幂等键
  const updateDraft = useCallback((patch: Partial<ManualOpenDraft>) => {
    if (writingRef.current) return;
    generationRef.current += 1;
    clearPoll();
    preflightTokenRef.current = null;
    deadlineMonoRef.current = null;
    setRemainingMs(0);
    setRequestId(null);
    setStatus(null);
    setAcks({});
    setError(null);
    setBlockingCodes([]);
    setCanResubmitSameKey(false);
    setTimeoutConfirmedMissing(false);
    setPhase("edit");
    setDraft(prev => ({ ...prev, ...patch }));
  }, [clearPoll]);

  const resetToEdit = useCallback(() => {
    if (writingRef.current) return;
    generationRef.current += 1;
    clearPoll();
    preflightTokenRef.current = null;
    deadlineMonoRef.current = null;
    setRemainingMs(0);
    setRequestId(null);
    setStatus(null);
    setAcks({});
    setError(null);
    setBlockingCodes([]);
    setCanResubmitSameKey(false);
    setTimeoutConfirmedMissing(false);
    writeStoredInflight(null);
    broadcast("cleared", null);
    setPhase("edit");
  }, [broadcast, clearPoll]);

  const selectedCandidate: ManualOpenCandidateItem | null =
    candidates?.items.find(item => item.pair_ref === draft.pair_ref) ?? null;

  const validateDraft = useCallback((): string | null => {
    if (!candidates || !selectedCandidate) return "请先选择合法的双腿开仓标的";
    if (selectedCandidate.disabled_reason) return manualOpenErrorText(selectedCandidate.disabled_reason);
    if (!isNormalizedPositiveDecimal(draft.sizeValue.trim())) {
      return "开仓规模须为大于 0 的规范十进制数字（不支持科学计数法或负数）";
    }
    if (!isNormalizedDecimalInRange(draft.maxSlippageBps.trim(), 1, 30)) {
      return "最大滑点保护须在 1 至 30 bp 之间";
    }
    if (!isNormalizedDecimalInRange(draft.minNetSpreadBps.trim(), 0, 300)) {
      return "最小净价差保护须在 0 至 300 bp 之间（服务端地板 ≥ 0 bp）";
    }
    if (!isValidManualCloseReason(draft.reason)) {
      return "开仓原因须为 1 至 200 个可见字符且不含控制字符";
    }
    return null;
  }, [candidates, draft, selectedCandidate]);

  const runPreflight = useCallback(async () => {
    if (writingRef.current) return;
    if (disabledRef.current) {
      setError("当前写操作已禁用（请核对管理员会话、服务模式或熔断状态）");
      return;
    }
    const validationError = validateDraft();
    if (validationError || !candidates || !selectedCandidate) {
      setError(validationError ?? "参数不完整");
      return;
    }
    generationRef.current += 1;
    const gen = generationRef.current;
    clearPoll();
    writingRef.current = true;
    const freshId = generateManualOpenRequestId();
    preflightTokenRef.current = null;
    deadlineMonoRef.current = null;
    setRequestId(freshId);
    setStatus(null);
    setAcks({});
    setError(null);
    setBlockingCodes([]);
    setCanResubmitSameKey(false);
    setTimeoutConfirmedMissing(false);
    setPhase("preflighting");

    try {
      const accepted = await requestManualOpenPreflight({
        client_request_id: freshId,
        pair_ref: selectedCandidate.pair_ref,
        catalog_revision: candidates.catalog_revision,
        entry_mode: "taker_taker",
        size: { kind: draft.sizeKind, value: draft.sizeValue.trim() },
        max_slippage_bps: draft.maxSlippageBps.trim(),
        min_net_spread_bps: draft.minNetSpreadBps.trim(),
        reason: draft.reason.trim(),
      });
      if (!mountedRef.current || generationRef.current !== gen) return;
      preflightTokenRef.current = accepted.preflight_token;

      // 300 / 500 / 1000 / 1200ms 退避轮询，最多约 3s，不做后台自动循环重预检
      let latest: ManualOpenStatusResponse | null = null;
      for (const delay of PREFLIGHT_POLL_DELAYS_MS) {
        await new Promise<void>(resolve => {
          pollTimerRef.current = window.setTimeout(resolve, delay);
        });
        if (!mountedRef.current || generationRef.current !== gen) return;
        const ac = new AbortController();
        pollAbortRef.current = ac;
        const res = await getManualOpenRequestStatus(freshId, ac.signal);
        if (!mountedRef.current || generationRef.current !== gen) return;
        if (!res.found) continue;
        latest = res.data;
        setStatus(latest);
        anchorDeadline(latest);
        if (latest.state === "READY") {
          if (isPageHidden()) {
            preflightTokenRef.current = null;
            setPhase("expired");
            setError("页面处于后台，已自动作废未提交预检，请返回前台重新预检");
            return;
          }
          setPhase("review");
          return;
        }
        if (latest.state === "REJECTED" || latest.state === "EXPIRED") {
          preflightTokenRef.current = null;
          setPhase(latest.state === "EXPIRED" ? "expired" : "edit");
          setError(manualOpenErrorText(latest.error_code));
          return;
        }
      }
      preflightTokenRef.current = null;
      setPhase("edit");
      setError("预检计算超时（>3s），请稍后点击“重新预检”");
    } catch (err) {
      if (!mountedRef.current || generationRef.current !== gen) return;
      preflightTokenRef.current = null;
      setPhase("edit");
      if (err instanceof ManualOpenApiError) {
        setError(err.message);
        setBlockingCodes(err.blockingCodes);
      } else {
        setError(err instanceof Error ? err.message : "预检请求失败");
      }
    } finally {
      writingRef.current = false;
    }
  }, [anchorDeadline, candidates, clearPoll, draft, selectedCandidate, validateDraft]);

  const submitConfirmed = useCallback(async () => {
    if (writingRef.current) return;
    if (disabledRef.current) {
      setError("写操作已禁用，无法提交");
      return;
    }
    if (isPageHidden()) {
      preflightTokenRef.current = null;
      setPhase("expired");
      setError("页面处于后台，禁止提交未核实报价，请重新预检");
      return;
    }
    if (otherTabActiveId && otherTabActiveId !== requestId) {
      setError(`另一标签页存在在途开仓单号（${otherTabActiveId.slice(0, 8)}），禁止跨标签并发提交`);
      return;
    }
    const token = preflightTokenRef.current;
    const curStatus = status;
    const preview = curStatus?.preview;
    if (!requestId || !token || !curStatus || !preview?.quote_hash) {
      setError("预检凭证缺失或已失效，请重新预检");
      setPhase("expired");
      return;
    }
    if (deadlineMonoRef.current != null && performance.now() >= deadlineMonoRef.current) {
      preflightTokenRef.current = null;
      setPhase("expired");
      setError("预检报价已过期，请重新预检");
      return;
    }
    const required = curStatus.required_acks ?? [];
    for (const key of required) {
      if ((key === "oi_missing" && acks.oi_missing !== true)
          || (key === "volume_too_low" && acks.volume_too_low !== true)) {
        setError("请先逐项勾选确认预检告警提示");
        return;
      }
    }

    generationRef.current += 1;
    const gen = generationRef.current;
    clearPoll();
    writingRef.current = true;
    setError(null);
    setBlockingCodes([]);
    setCanResubmitSameKey(false);
    setTimeoutConfirmedMissing(false);
    setPhase("submitting");

    // 提交前将单号与过期元数据落 sessionStorage（不含 token）
    writeStoredInflight({
      client_request_id: requestId,
      pair_ref: draft.pair_ref,
      expires_at_ms: expiresAtMsRef.current,
      boot_id: lastBootIdRef.current,
      saved_at_ms: Date.now(),
      estimated_server_offset_ms: serverOffsetRef.current,
    });
    broadcast("active", requestId);

    const payloadAcks: { oi_missing?: boolean; volume_too_low?: boolean } = {};
    if (acks.oi_missing === true) payloadAcks.oi_missing = true;
    if (acks.volume_too_low === true) payloadAcks.volume_too_low = true;

    try {
      const res = await submitManualOpenRequest({
        client_request_id: requestId,
        preflight_token: token,
        quote_hash: preview.quote_hash,
        confirm: true,
        acks: Object.keys(payloadAcks).length ? payloadAcks : undefined,
      });
      if (!mountedRef.current || generationRef.current !== gen) return;
      preflightTokenRef.current = null;
      setStatus(res.data);
      anchorDeadline(res.data);
      setPhase("tracking");
      if (res.data.terminal && !res.data.requires_attention) {
        notifyTerminalOnce(res.data);
      } else {
        startStatusPolling(requestId, "tracking", gen);
      }
    } catch (err) {
      if (!mountedRef.current || generationRef.current !== gen) return;
      if (err instanceof ManualOpenApiError && (err.status === 504 || err.status === 502 || err.status === 0 || err.retryPolicy === "query_only")) {
        // 504 / 网络不确定：严禁换键重开，切入原键只读查态核实
        setPhase("verifying_timeout");
        setError(err.message);
        startStatusPolling(requestId, "verifying_timeout", gen);
        return;
      }
      // 确定性业务/校验拒绝（400/403/409/429 等）：清理在途标记
      writeStoredInflight(null);
      broadcast("cleared", requestId);
      if (err instanceof ManualOpenApiError) {
        setError(err.message);
        setBlockingCodes(err.blockingCodes);
        if (["quote_expired", "quote_hash_mismatch", "preflight_consumed", "session_binding_invalid"].includes(err.code)) {
          preflightTokenRef.current = null;
          setPhase("expired");
        } else {
          setPhase("review");
        }
      } else {
        setError(err instanceof Error ? err.message : "提交失败");
        setPhase("review");
      }
    } finally {
      writingRef.current = false;
    }
  }, [acks, anchorDeadline, broadcast, clearPoll, draft.pair_ref, notifyTerminalOnce, requestId, startStatusPolling, status]);

  const toggleAck = useCallback((key: "oi_missing" | "volume_too_low", checked: boolean) => {
    setAcks(prev => ({ ...prev, [key]: checked }));
  }, []);

  return {
    candidates,
    candidatesLoading,
    candidatesError,
    searchQuery,
    setSearchQuery,
    loadCandidates,
    selectedCandidate,
    draft,
    updateDraft,
    phase,
    requestId,
    status,
    acks,
    toggleAck,
    error,
    blockingCodes,
    remainingMs,
    canResubmitSameKey,
    timeoutConfirmedMissing,
    otherTabActiveId,
    runPreflight,
    submitConfirmed,
    resetToEdit,
  };
}
