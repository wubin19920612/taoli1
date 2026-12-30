import {
  CheckCircleOutlined,
  CopyOutlined,
  ExclamationCircleOutlined,
  ExperimentOutlined,
  LockOutlined,
  SafetyCertificateOutlined,
  SyncOutlined,
  WarningOutlined
} from "@ant-design/icons";
import {
  Alert,
  Button,
  Checkbox,
  Descriptions,
  Divider,
  Drawer,
  Input,
  InputNumber,
  Segmented,
  Space,
  Switch,
  Table,
  Tag,
  Tooltip,
  Typography,
  message,
  theme
} from "antd";
import type { ColumnsType } from "antd/es/table";
import { useEffect, useMemo, useRef, useState, type CSSProperties } from "react";
import { getAstroStatus } from "../../api/client";
import {
  TriageApiError,
  confirmWebAstroDraft,
  previewWebAstroDraft,
  type AmbushStepOpenTier,
  type AstroDraftConfirmResponse,
  type AstroDraftDiffItem,
  type AstroDraftPreviewRequest,
  type AstroDraftRecord,
  type TriageCardVariant,
  type TriageDossierResponse,
  type TriagePairType,
  type TriageStrategyIntent
} from "../../api/triage";
import type { AstroSdkStatus } from "../../api/types";
import { startAdaptivePoll } from "../../utils/pageVisibility";

export interface AstroDraftPresetOverride {
  nonce: number;
  routeIdentityKey: string;
  presetKey: string;
  label: string;
  targetRr: number | null;
  evidenceTsMs: number;
  open_spread_pct: number;
  close_spread_pct: number;
  disable_close: boolean;
  strategy_intent: TriageStrategyIntent;
  requires_manual_close_ack: boolean;
  manual_close_deadline_text: string;
  step_open_tiers?: AmbushStepOpenTier[] | null;
  negative_ticket_warning?: string | null;
}

interface AstroDraftDrawerProps {
  open: boolean;
  dossier: TriageDossierResponse | null;
  initialDraft?: AstroDraftRecord | null;
  deadlineMs?: number | null;
  presetOverride?: AstroDraftPresetOverride | null;
  compact?: boolean;
  onClose: () => void;
  onConfirmed?: (result: AstroDraftConfirmResponse) => void;
}

interface FormState {
  pair_type: TriagePairType;
  pair_name: string;
  card_variant: TriageCardVariant;
  strategy_intent: TriageStrategyIntent;
  open_spread_pct: number | null;
  close_spread_pct: number | null;
  disable_close: boolean;
  max_trade_usdt: number | null;
  min_notional: number | null;
  max_notional: number | null;
  leverage: number | null;
  regression_value: string;
  rate_multiply: string;
  step_open_tiers: AmbushStepOpenTier[] | null;
}

function isFiniteNum(v: number | null | undefined): v is number {
  return typeof v === "number" && Number.isFinite(v);
}

function isPositiveFinite(v: number | null | undefined): v is number {
  return isFiniteNum(v) && v > 0;
}

function buildInitialForm(dossier: TriageDossierResponse | null): FormState {
  const rec = dossier?.astro_context.recommended_params;
  if (rec) {
    return {
      pair_type: rec.pair_type,
      pair_name: rec.pair_name,
      card_variant: rec.card_variant,
      strategy_intent: rec.strategy_intent,
      open_spread_pct: rec.open_spread_pct,
      close_spread_pct: rec.close_spread_pct,
      disable_close: rec.disable_close,
      max_trade_usdt: rec.max_trade_usdt,
      min_notional: rec.min_notional,
      max_notional: rec.max_notional,
      leverage: rec.leverage,
      regression_value: rec.regression_value || "1",
      rate_multiply: "1",
      step_open_tiers: null
    };
  }
  const sym = (dossier?.route.symbol ?? "").toUpperCase().replace(/(USDT|USDC|USD)$/, "") || "BTC";
  const ptype = (dossier?.route.pair_type?.toUpperCase() as TriagePairType) || "FR";
  const safeType: TriagePairType = ptype === "FF" || ptype === "SF" || ptype === "FR" ? ptype : "FR";
  return {
    pair_type: safeType,
    pair_name: safeType === "FR" ? `${sym}-${sym}` : sym,
    card_variant: "non_gc",
    strategy_intent: "SPREAD_REVERSION",
    open_spread_pct: dossier?.route.open_spread_pct ?? 0.8,
    close_spread_pct: 0.1,
    disable_close: false,
    max_trade_usdt: 100,
    min_notional: 10,
    max_notional: 25,
    leverage: 1,
    regression_value: "1",
    rate_multiply: "1",
    step_open_tiers: null
  };
}

function astroSectionLabel(pairType: string | null | undefined): string {
  const pt = (pairType ?? "").toUpperCase();
  if (pt === "FR") return "FR（比率合约）分区";
  if (pt === "FF") return "FF（价差合约）分区";
  if (pt === "SF") return "SF（现货-合约）分区";
  return pt ? `${pt} 分区` : "Astro 卡片列表";
}

function fmtDiffVal(val: string | boolean): string {
  if (typeof val === "boolean") return val ? "开启 (true)" : "关闭 (false)";
  return val;
}

// 后端 routes_astro.py:1368 在干净 CREATE_PAUSED 路径恒写入 classify_route_conflict 的干净文案；
// 仅豁免该条明确的“无现存卡片”说明，其余任何非空 conflict_reason 一律触发一键建卡自动刹停。
const BENIGN_CREATE_CONFLICT_REASONS = new Set<string>([
  "无同路线现存卡片，将新建暂停态卡片"
]);

export function hasRiskyConflictReason(reason: string | null | undefined): boolean {
  const trimmed = (reason ?? "").trim();
  if (!trimmed) return false;
  return !BENIGN_CREATE_CONFLICT_REASONS.has(trimmed);
}

export interface OneClickBrakeEvalInput {
  draft: AstroDraftRecord;
  submittedPairName: string;
  submittedPairType: TriagePairType;
  submittedOpenSpreadPct: number;
  hasPreloadedInitialDraft: boolean;
  requiresManualCloseAck: boolean;
  effectiveDeadlineMs: number | null;
  dryRunOnly: boolean;
  astroStatusUnknown?: boolean;
  nowMs?: number;
}

/**
 * 纯前端安全一键建卡自动刹停评估（零放宽后端硬锁）：
 * 仅当返回空数组时，前端才允许自动衔接 confirmWebAstroDraft；
 * 命中任意一条风险项一律刹停在第二步预览确认态并向用户明示原因。
 */
export function evaluateOneClickAutoConfirmBlockers(input: OneClickBrakeEvalInput): string[] {
  const {
    draft,
    submittedPairName,
    submittedPairType,
    submittedOpenSpreadPct,
    hasPreloadedInitialDraft,
    requiresManualCloseAck,
    effectiveDeadlineMs,
    dryRunOnly,
    astroStatusUnknown = false
  } = input;
  const now = input.nowMs ?? Date.now();
  const reasons: string[] = [];

  if (hasPreloadedInitialDraft || draft.source === "event_intel_hmac" || draft.source !== "web_session") {
    reasons.push("当前为预载或静态草案，保持既有审阅确认流（严禁跳过人工确认）");
  }
  if (dryRunOnly) {
    reasons.push("服务端当前处于 ASTRO_DRY_RUN_ONLY=true 模式，仅允许演练校验");
  } else if (astroStatusUnknown) {
    reasons.push("未能确认服务端 Astro 运行模式（dry_run_only 状态未知），已按安全策略自动刹停退回第二步人工确认");
  }
  if (draft.expected_action !== "CREATE_PAUSED") {
    reasons.push(
      draft.expected_action === "UPDATE_PAUSED_EMPTY"
        ? "命中同路线空仓暂停卡（将走原地更新），请核对旧值→新值差异后人工确认"
        : `服务端返回非新建动作（${String(draft.expected_action)}），请人工核对后确认`
    );
  }
  if (draft.expected_card_id) {
    reasons.push(`预览结果关联了现存卡片（ID: ${draft.expected_card_id}），请人工核对后确认`);
  }
  if (Array.isArray(draft.diff) && draft.diff.length > 0) {
    reasons.push("预览存在参数变更对比（diff 非空），请人工核对后确认");
  }
  if (draft.status !== "pending" || draft.expired || draft.remaining_sec <= 0 || draft.expires_at_ms <= now) {
    reasons.push("草案状态非待确认或已过有效期，已中止自动提交");
  }

  const draftOpenPct = Number(draft.open_spread_pct);
  if (submittedOpenSpreadPct < 0 || !Number.isFinite(draftOpenPct) || draftOpenPct < 0) {
    reasons.push("开仓价差为负值（吃息/负基差），已自动刹停，请核对后人工确认");
  }
  if (requiresManualCloseAck) {
    reasons.push("命中快枪档手动强平确认闸门，请复核截止时间后人工确认");
  }
  if (draft.source === "event_intel_hmac" && !effectiveDeadlineMs) {
    reasons.push("静态草案缺少事件死线，需人工勾选 no_deadline_confirmed");
  }
  if (draft.in_reload_blackout === true) {
    reasons.push("当前处于关键死线重载禁窗，需人工勾选 force_reload_ack 后确认");
  }
  if (draft.spot_exit_blocked === true) {
    reasons.push("当前路线现货平仓退路受限，禁止一键自动建卡，请人工核对并显式勾选风险确认");
  }
  if (hasRiskyConflictReason(draft.conflict_reason)) {
    reasons.push(`服务端返回冲突提示：${draft.conflict_reason?.trim()}`);
  }
  if (Array.isArray(draft.warnings) && draft.warnings.length > 0) {
    reasons.push(`服务端返回 ${draft.warnings.length} 条风险提醒，请人工核对后再确认`);
  }

  const normalizedSubmittedName = submittedPairName.trim().toUpperCase();
  const returnedName = (draft.pair_name ?? "").trim();
  const authPairName = typeof draft.authoritative_pair?.name === "string"
    ? draft.authoritative_pair.name.trim()
    : "";
  if (
    !returnedName
    || returnedName !== normalizedSubmittedName
    || (authPairName && authPairName !== normalizedSubmittedName)
  ) {
    reasons.push(
      `服务端规范化后卡片名发生变更（表单：${normalizedSubmittedName || "空"} → 服务端：${returnedName || "空"}），请人工核对后确认`
    );
  }
  if ((draft.pair_type ?? "").trim().toUpperCase() !== submittedPairType) {
    reasons.push(
      `服务端返回卡片类型不一致（表单：${submittedPairType} → 服务端：${draft.pair_type || "空"}），请人工核对后确认`
    );
  }
  if (draft.authoritative_pair?.status !== false || draft.authoritative_pair?.disableOpen !== true) {
    reasons.push("权威草案安全锁（status=false、disableOpen=true）校验未通过，已中止自动提交");
  }

  return reasons;
}

function buildPreviewRequestPayload(
  dossier: TriageDossierResponse,
  form: FormState,
  effectiveDeadlineMs: number | null
): AstroDraftPreviewRequest | null {
  if (
    !form.pair_name.trim()
    || !isFiniteNum(form.open_spread_pct)
    || !isFiniteNum(form.close_spread_pct)
    || !isPositiveFinite(form.max_trade_usdt)
    || !isPositiveFinite(form.min_notional)
    || !isPositiveFinite(form.max_notional)
    || !isPositiveFinite(form.leverage)
  ) {
    return null;
  }
  const route = dossier.route;
  const buyMt = route.buy_market_type === "spot" || route.buy_market_type === "future"
    ? route.buy_market_type
    : undefined;
  const sellMt = route.sell_market_type === "spot" || route.sell_market_type === "future"
    ? route.sell_market_type
    : undefined;
  return {
    symbol: route.symbol,
    pair_type: form.pair_type,
    pair_name: form.pair_name.trim().toUpperCase(),
    buy_exchange: route.buy_exchange,
    sell_exchange: route.sell_exchange,
    card_variant: form.card_variant,
    open_spread_pct: form.open_spread_pct,
    close_spread_pct: form.close_spread_pct,
    max_trade_usdt: form.max_trade_usdt,
    min_notional: form.min_notional,
    max_notional: form.max_notional,
    leverage: form.leverage,
    disable_close: form.disable_close || form.open_spread_pct < 0,
    strategy_intent: form.strategy_intent,
    buy_raw_symbol: route.buy_raw_symbol,
    sell_raw_symbol: route.sell_raw_symbol,
    buy_market_type: buyMt,
    sell_market_type: sellMt,
    buy_hl_dex: route.buy_hl_dex,
    sell_hl_dex: route.sell_hl_dex,
    regression_value: form.pair_type === "FR" ? form.regression_value : undefined,
    rate_multiply: form.pair_type === "FR" ? form.rate_multiply : undefined,
    signal_id: dossier.signal_id,
    deadline_ms: effectiveDeadlineMs,
    step_open_tiers: form.step_open_tiers && form.step_open_tiers.length >= 2 ? form.step_open_tiers : undefined
  };
}

export function buildDossierRouteIdentityKey(
  dossier: TriageDossierResponse | null,
  initialDraft: AstroDraftRecord | null
): string {
  const r = dossier?.route;
  const routeKey = r
    ? [
        r.symbol,
        r.pair_type,
        r.buy_exchange,
        r.buy_market_type,
        r.buy_raw_symbol ?? "",
        r.buy_hl_dex ?? "",
        r.sell_exchange,
        r.sell_market_type,
        r.sell_raw_symbol ?? "",
        r.sell_hl_dex ?? "",
        dossier?.signal_id ?? "",
        dossier?.draft_id ?? ""
      ].join("|")
    : "no-dossier";
  return `${routeKey}::${initialDraft?.draft_id ?? ""}`;
}

interface RouteLiveWriteState {
  status: "submitting" | "confirmed" | "unknown";
  draft: AstroDraftRecord;
  confirmResult: AstroDraftConfirmResponse | null;
  confirmError: string | null;
}

export function AstroDraftDrawer({
  open,
  dossier,
  initialDraft = null,
  deadlineMs = null,
  presetOverride = null,
  compact = false,
  onClose,
  onConfirmed
}: AstroDraftDrawerProps) {
  const { token } = theme.useToken();
  const [form, setForm] = useState<FormState>(() => buildInitialForm(dossier));
  const [astroStatus, setAstroStatus] = useState<AstroSdkStatus | null>(null);
  const [previewDraft, setPreviewDraft] = useState<AstroDraftRecord | null>(initialDraft);
  const [previewLoading, setPreviewLoading] = useState(false);
  const [previewError, setPreviewError] = useState<string | null>(null);
  const [conflictDetail, setConflictDetail] = useState<{
    message: string;
    existing_card_id?: string | null;
    existing_card_name?: string | null;
  } | null>(null);

  const [confirmPairInput, setConfirmPairInput] = useState("");
  const [forceReloadAck, setForceReloadAck] = useState(false);
  const [forceSpotExitRiskAck, setForceSpotExitRiskAck] = useState(false);
  const [noDeadlineConfirmed, setNoDeadlineConfirmed] = useState(false);
  const [appliedPresetNotice, setAppliedPresetNotice] = useState<string | null>(null);
  const [negativeTicketWarning, setNegativeTicketWarning] = useState<string | null>(null);
  const [requiresManualCloseAck, setRequiresManualCloseAck] = useState(false);
  const [manualCloseDeadlineText, setManualCloseDeadlineText] = useState("");
  const [manualCloseAck, setManualCloseAck] = useState(false);
  const [oneClickPhase, setOneClickPhase] = useState<"previewing" | "confirming" | null>(null);
  const [oneClickBrakeReasons, setOneClickBrakeReasons] = useState<string[]>([]);
  const [confirmLoading, setConfirmLoading] = useState<"dry_run" | "live" | null>(null);
  const [confirmError, setConfirmError] = useState<string | null>(null);
  const [confirmResult, setConfirmResult] = useState<AstroDraftConfirmResponse | null>(null);
  const [routeWriteTick, setRouteWriteTick] = useState(0);
  const [nowMs, setNowMs] = useState(() => Date.now());

  const previewSeqRef = useRef(0);
  const previewAbortRef = useRef<AbortController | null>(null);
  const prevOpenRef = useRef(false);
  const prevIdentityRef = useRef<string>("");
  const lastPresetNonceRef = useRef<number>(0);
  const prevPresetActiveRef = useRef(false);
  const mountedRef = useRef(true);
  const openRef = useRef(open);
  openRef.current = open;
  const astroStatusRef = useRef<AstroSdkStatus | null>(astroStatus);
  astroStatusRef.current = astroStatus;
  const astroStatusSeqRef = useRef(0);
  const astroStatusPromiseRef = useRef<Promise<AstroSdkStatus | null> | null>(null);
  const inFlightPreviewSeqRef = useRef<number | null>(null);
  const routeWriteMapRef = useRef<Map<string, RouteLiveWriteState>>(new Map());

  const routeIdentityKey = useMemo(
    () => buildDossierRouteIdentityKey(dossier, initialDraft),
    [dossier, initialDraft]
  );
  const routeIdentityRef = useRef(routeIdentityKey);
  routeIdentityRef.current = routeIdentityKey;

  const currentRouteWriteState = useMemo(
    () => routeWriteMapRef.current.get(routeIdentityKey) ?? null,
    [routeIdentityKey, routeWriteTick]
  );

  const setRouteWriteState = (identity: string, next: RouteLiveWriteState | null) => {
    if (next === null) {
      routeWriteMapRef.current.delete(identity);
    } else {
      routeWriteMapRef.current.set(identity, next);
    }
    if (mountedRef.current) {
      setRouteWriteTick((v) => v + 1);
    }
  };

  const hasPreloadedInitialDraft = Boolean(initialDraft);
  const isStaticHmacDraft = Boolean(initialDraft && initialDraft.source === "event_intel_hmac");
  const recommended = dossier?.astro_context.recommended_params ?? null;
  const availableVariants: TriageCardVariant[] = recommended?.available_variants?.length
    ? recommended.available_variants
    : ["non_gc", "gc"];

  // 跨名或跨倍率合约对强制锁定 FR，禁止前端切回 FF 篡改右腿名
  const requiresFr = useMemo(() => {
    if (!recommended) return false;
    if (recommended.regression_value && recommended.regression_value !== "1") return true;
    if (recommended.pair_type === "FR" && recommended.pair_name.includes("-")) {
      const [left, right] = recommended.pair_name.split("-", 2);
      if (left && right && left !== right) return true;
    }
    return false;
  }, [recommended]);

  // 仅中止只读 preview / dry_run，绝不抹除已进入不可取消真实 confirm 的按路线写状态
  const cancelPendingPreview = () => {
    previewSeqRef.current += 1;
    previewAbortRef.current?.abort();
    previewAbortRef.current = null;
    inFlightPreviewSeqRef.current = null;
    setPreviewLoading(false);
    setOneClickPhase((prev) => (prev === "confirming" ? prev : null));
    setConfirmLoading((prev) => (prev === "dry_run" ? null : prev));
  };

  // 仅在抽屉从关闭打开边沿或切换完整路线/草案身份时重置状态；同路线研判刷新（generated_at_ms 变化）绝不抹除已确认回执或微调表单；
  // 若该路线存在在途提交、已确认回执或 unknown Fail-Closed 锁，关抽屉重开/切回时一律原样恢复，严禁洗掉锁或丢失回执。
  useEffect(() => {
    const justOpened = open && !prevOpenRef.current;
    const identityChanged = routeIdentityKey !== prevIdentityRef.current;
    prevOpenRef.current = open;
    if (!open) {
      prevPresetActiveRef.current = false;
      cancelPendingPreview();
      return;
    }
    if (justOpened || identityChanged) {
      prevIdentityRef.current = routeIdentityKey;
      prevPresetActiveRef.current = false;
      cancelPendingPreview();
      const savedWrite = routeWriteMapRef.current.get(routeIdentityKey) ?? null;
      setForm(buildInitialForm(dossier));
      setPreviewDraft(savedWrite ? savedWrite.draft : initialDraft);
      setPreviewError(null);
      setConflictDetail(null);
      setConfirmPairInput("");
      setForceReloadAck(false);
      setForceSpotExitRiskAck(false);
      setNoDeadlineConfirmed(false);
      setAppliedPresetNotice(null);
      setNegativeTicketWarning(null);
      setRequiresManualCloseAck(false);
      setManualCloseDeadlineText("");
      setManualCloseAck(false);
      setOneClickPhase(null);
      setOneClickBrakeReasons([]);
      setConfirmLoading(savedWrite?.status === "submitting" ? "live" : null);
      setConfirmError(savedWrite?.confirmError ?? null);
      setConfirmResult(savedWrite?.confirmResult ?? null);
      setNowMs(Date.now());
    }
  }, [open, routeIdentityKey, dossier, initialDraft]);

  // P1-5 / P1-10 安全预设覆写：保持 routeIdentityKey 不可变，严格校验路线与证据时间戳一致、未预载旧草案/未锁定、无在途提交，并立即作废旧预览
  useEffect(() => {
    if (!open) {
      prevPresetActiveRef.current = false;
      return;
    }
    if (!presetOverride) {
      if (!prevPresetActiveRef.current) return;
      const savedWrite = routeWriteMapRef.current.get(routeIdentityKey) ?? null;
      const lockedUnknown = Boolean(
        savedWrite?.status === "unknown" ||
        savedWrite?.status === "submitting" ||
        (previewDraft && (previewDraft.status === "unknown" || previewDraft.status === "submitting")) ||
        (initialDraft && (initialDraft.status === "unknown" || initialDraft.status === "submitting"))
      );
      const alreadyConfirmed = Boolean(
        savedWrite?.status === "confirmed" ||
        (previewDraft && previewDraft.status === "confirmed") ||
        (initialDraft && initialDraft.status === "confirmed")
      );
      const liveConfirmed = Boolean(confirmResult !== null && !confirmResult.dry_run);
      // 仅真实写锁/已落单确认阻断清理；dry_run 演练与只读 previewing 不得阻止同路线切回普通建卡时清除埋伏预设
      if (
        hasPreloadedInitialDraft ||
        isStaticHmacDraft ||
        lockedUnknown ||
        alreadyConfirmed ||
        oneClickPhase === "confirming" ||
        confirmLoading === "live" ||
        liveConfirmed
      ) {
        return;
      }
      prevPresetActiveRef.current = false;
      cancelPendingPreview();
      setForm(buildInitialForm(dossier));
      setPreviewDraft(null);
      setPreviewError(null);
      setConflictDetail(null);
      setConfirmPairInput("");
      setForceReloadAck(false);
      setForceSpotExitRiskAck(false);
      setNoDeadlineConfirmed(false);
      setAppliedPresetNotice(null);
      setNegativeTicketWarning(null);
      setRequiresManualCloseAck(false);
      setManualCloseDeadlineText("");
      setManualCloseAck(false);
      setOneClickBrakeReasons([]);
      setConfirmError(null);
      setConfirmResult(null);
      return;
    }
    if (presetOverride.nonce === lastPresetNonceRef.current) return;
    if (presetOverride.routeIdentityKey !== routeIdentityKey) return;
    if (dossier && presetOverride.evidenceTsMs !== dossier.generated_at_ms) return;
    const savedWrite = routeWriteMapRef.current.get(routeIdentityKey) ?? null;
    const lockedUnknown = Boolean(
      savedWrite?.status === "unknown" ||
      savedWrite?.status === "submitting" ||
      (previewDraft && (previewDraft.status === "unknown" || previewDraft.status === "submitting")) ||
      (initialDraft && (initialDraft.status === "unknown" || initialDraft.status === "submitting"))
    );
    const alreadyConfirmed = Boolean(
      savedWrite?.status === "confirmed" ||
      (previewDraft && previewDraft.status === "confirmed") ||
      (initialDraft && initialDraft.status === "confirmed")
    );
    if (
      hasPreloadedInitialDraft ||
      isStaticHmacDraft ||
      lockedUnknown ||
      alreadyConfirmed ||
      oneClickPhase !== null ||
      confirmLoading !== null ||
      confirmResult !== null
    ) {
      return;
    }
    lastPresetNonceRef.current = presetOverride.nonce;
    cancelPendingPreview();
    setForm((prev) => ({
      ...prev,
      open_spread_pct: presetOverride.open_spread_pct,
      close_spread_pct: presetOverride.close_spread_pct,
      disable_close: presetOverride.disable_close || presetOverride.open_spread_pct < 0,
      strategy_intent: presetOverride.strategy_intent,
      step_open_tiers: presetOverride.step_open_tiers ?? null
    }));
    setPreviewDraft(null);
    setPreviewError(null);
    setConflictDetail(null);
    setConfirmPairInput("");
    setForceReloadAck(false);
    setForceSpotExitRiskAck(false);
    setOneClickBrakeReasons([]);
    setConfirmError(null);
    setNegativeTicketWarning(presetOverride.negative_ticket_warning ?? null);
    prevPresetActiveRef.current = true;
    setAppliedPresetNotice(
      presetOverride.step_open_tiers && presetOverride.step_open_tiers.length >= 2
        ? `已套用「${presetOverride.label}」3 档 stepOpen：${presetOverride.step_open_tiers.map((t) => `${t.label} ${t.open_pct.toFixed(2)}%(${t.weight_pct}%)`).join(" / ")} · 清 ${presetOverride.close_spread_pct.toFixed(2)}%（不启 stepClose）`
        : `已套用预设「${presetOverride.label}」：开 ${presetOverride.open_spread_pct.toFixed(2)}% / 清 ${presetOverride.close_spread_pct.toFixed(2)}%`
    );
    setRequiresManualCloseAck(presetOverride.requires_manual_close_ack);
    setManualCloseDeadlineText(presetOverride.manual_close_deadline_text);
    setManualCloseAck(false);
  }, [open, presetOverride, routeIdentityKey, dossier, initialDraft, hasPreloadedInitialDraft, isStaticHmacDraft, previewDraft, oneClickPhase, confirmLoading, confirmResult, routeWriteTick]);

  // 卸载时中止在途预览请求并标记已卸载
  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
      previewSeqRef.current += 1;
      astroStatusSeqRef.current += 1;
      previewAbortRef.current?.abort();
    };
  }, []);

  // 抽屉打开时拉取 Astro 运行态（判断是否处于 dry_run_only 模式），保留当次 Promise 供一键建卡 Fail-Closed 等待
  useEffect(() => {
    if (!open) {
      astroStatusSeqRef.current += 1;
      astroStatusPromiseRef.current = null;
      return;
    }
    const seq = ++astroStatusSeqRef.current;
    const statusPromise = getAstroStatus()
      .then((st) => {
        if (mountedRef.current && seq === astroStatusSeqRef.current) {
          astroStatusRef.current = st;
          setAstroStatus(st);
        }
        return st;
      })
      .catch(() => {
        if (mountedRef.current && seq === astroStatusSeqRef.current) {
          astroStatusRef.current = null;
          setAstroStatus(null);
        }
        return null;
      });
    astroStatusPromiseRef.current = statusPromise;
    return () => {
      astroStatusSeqRef.current += 1;
    };
  }, [open]);

  const remainingSec = useMemo(() => {
    if (!previewDraft) return 0;
    return Math.max(0, Math.ceil((previewDraft.expires_at_ms - nowMs) / 1000));
  }, [previewDraft, nowMs]);

  const isRouteConfirmSubmitting = currentRouteWriteState?.status === "submitting";
  const isRouteWriteUnknown = currentRouteWriteState?.status === "unknown";
  const isDraftExpired = Boolean(
    previewDraft && (previewDraft.status === "expired" || previewDraft.expired || remainingSec <= 0)
  );
  const isDraftUnknown = Boolean(
    isRouteWriteUnknown
    || (previewDraft && previewDraft.status === "unknown")
    || (!isRouteConfirmSubmitting && previewDraft?.status === "submitting")
  );
  const isDraftConfirmed = Boolean(
    currentRouteWriteState?.status === "confirmed"
    || (previewDraft && previewDraft.status === "confirmed")
  );
  const isLiveConfirmInFlight = Boolean(
    isRouteConfirmSubmitting || confirmLoading === "live" || oneClickPhase === "confirming"
  );
  const isAnyActionBusy = Boolean(
    previewLoading || oneClickPhase !== null || confirmLoading !== null || isRouteConfirmSubmitting
  );
  const formInputsDisabled = isDraftUnknown || isLiveConfirmInFlight;

  // 仅当抽屉打开且存在未过期 pending 草案时启用倒计时，到期立即停表零重渲染，隐藏态零唤醒
  useEffect(() => {
    if (!open || !previewDraft || previewDraft.status !== "pending" || isDraftExpired) return undefined;
    return startAdaptivePoll(
      () => setNowMs(Date.now()),
      { activeMs: 1_000, blurredMs: 5_000, refreshOnVisible: true }
    );
  }, [open, previewDraft?.draft_id, previewDraft?.status, isDraftExpired]);

  // 任意参数改动（含 InputNumber 清空为 null）立即中止在途预览并作废旧预览，杜绝提交陈旧参数
  const updateField = <K extends keyof FormState>(key: K, value: FormState[K]) => {
    if (formInputsDisabled) return;
    setForm((prev) => {
      const next = { ...prev, [key]: value };
      if (key === "open_spread_pct" && isFiniteNum(value as number | null) && (value as number) < 0) {
        next.disable_close = true;
        next.strategy_intent = "REVERSE_FUNDING_CAPTURE";
      }
      if (key === "pair_type") {
        if (value === "FR") {
          if (recommended?.pair_type === "FR" && recommended.pair_name) {
            next.pair_name = recommended.pair_name;
          } else if (!prev.pair_name.includes("-")) {
            next.pair_name = `${prev.pair_name}-${prev.pair_name}`;
          }
        } else if (prev.pair_name.includes("-")) {
          next.pair_name = prev.pair_name.split("-")[0];
        }
      }
      return next;
    });
    if (!isStaticHmacDraft) {
      cancelPendingPreview();
      if (routeWriteMapRef.current.get(routeIdentityKey)?.status === "confirmed") {
        setRouteWriteState(routeIdentityKey, null);
      }
      setPreviewDraft(null);
      setPreviewError(null);
      setConflictDetail(null);
      setConfirmPairInput("");
      setForceReloadAck(false);
      setOneClickBrakeReasons([]);
      setConfirmError(null);
      setConfirmResult(null);
    }
  };

  const spreadOrderInvalid =
    isFiniteNum(form.open_spread_pct)
    && isFiniteNum(form.close_spread_pct)
    && form.open_spread_pct <= form.close_spread_pct;

  const notionalOrderInvalid =
    isPositiveFinite(form.min_notional)
    && isPositiveFinite(form.max_notional)
    && form.min_notional > form.max_notional;

  const notionalExceedsMaxTrade =
    isPositiveFinite(form.max_notional)
    && isPositiveFinite(form.max_trade_usdt)
    && form.max_notional > form.max_trade_usdt;

  const canBuildPreview = Boolean(
    dossier
    && recommended?.can_create_paused === true
    && !isStaticHmacDraft
    && !isDraftUnknown
    && form.pair_name.trim().length > 0
    && isFiniteNum(form.open_spread_pct)
    && isFiniteNum(form.close_spread_pct)
    && form.open_spread_pct > form.close_spread_pct
    && isPositiveFinite(form.max_trade_usdt)
    && isPositiveFinite(form.min_notional)
    && isPositiveFinite(form.max_notional)
    && form.min_notional <= form.max_notional
    && form.max_notional <= form.max_trade_usdt
    && isPositiveFinite(form.leverage)
    && (!requiresManualCloseAck || manualCloseAck)
  );

  const applySizingPreset = (preset: "conservative" | "global") => {
    if (!recommended || formInputsDisabled) return;
    const target = preset === "global" && recommended.global_defaults ? recommended.global_defaults : recommended;
    const nextVariant = availableVariants.includes(target.card_variant) ? target.card_variant : form.card_variant;
    setForm((prev) => ({
      ...prev,
      max_trade_usdt: target.max_trade_usdt,
      min_notional: target.min_notional,
      max_notional: target.max_notional,
      leverage: target.leverage,
      card_variant: nextVariant
    }));
    if (!isStaticHmacDraft) {
      cancelPendingPreview();
      if (routeWriteMapRef.current.get(routeIdentityKey)?.status === "confirmed") {
        setRouteWriteState(routeIdentityKey, null);
      }
      setPreviewDraft(null);
      setPreviewError(null);
      setConflictDetail(null);
      setConfirmPairInput("");
      setForceReloadAck(false);
      setOneClickBrakeReasons([]);
      setConfirmError(null);
      setConfirmResult(null);
    }
  };

  const handleCopyCardId = async (cardId: string) => {
    try {
      await navigator.clipboard.writeText(cardId);
      message.success(`已复制卡片 ID：${cardId}`);
    } catch {
      message.info(`卡片 ID：${cardId}`);
    }
  };

  const effectiveDeadlineMs = typeof deadlineMs === "number" && deadlineMs > 0 ? deadlineMs : null;

  // 真实写入 confirm（dry_run=false）独立于预览取消信号：
  // 无论期间关抽屉或切标的，均按 startIdentity 持久化回执或 unknown Fail-Closed 锁，杜绝洗锁与重复建卡。
  const executeLiveConfirm = async (
    draft: AstroDraftRecord,
    startIdentity: string,
    confirmPayload: {
      confirm_pair_name: string;
      expected_action: "CREATE_PAUSED" | "UPDATE_PAUSED_EMPTY";
      deadline_ms: number | null;
      no_deadline_confirmed: boolean;
      force_reload_ack: boolean;
      force_spot_exit_risk_ack?: boolean;
    }
  ) => {
    const existingWrite = routeWriteMapRef.current.get(startIdentity);
    if (existingWrite?.status === "submitting" || existingWrite?.status === "unknown") {
      return;
    }
    const submittingDraft: AstroDraftRecord = { ...draft, status: "submitting" };
    setRouteWriteState(startIdentity, {
      status: "submitting",
      draft: submittingDraft,
      confirmResult: null,
      confirmError: null
    });
    if (mountedRef.current && routeIdentityRef.current === startIdentity) {
      setConfirmLoading("live");
      setConfirmError(null);
      setConfirmResult(null);
    }
    try {
      const resp = await confirmWebAstroDraft(draft.draft_id, {
        ...confirmPayload,
        dry_run: false
      });
      const persistedStatus: RouteLiveWriteState["status"] =
        resp.draft.status === "unknown" ? "unknown" : "confirmed";
      setRouteWriteState(startIdentity, {
        status: persistedStatus,
        draft: resp.draft,
        confirmResult: resp,
        confirmError: null
      });
      if (!mountedRef.current) return;
      if (routeIdentityRef.current === startIdentity) {
        setPreviewDraft(resp.draft);
        setConfirmResult(resp);
        setConfirmError(null);
        if (resp.ok && onConfirmed) {
          onConfirmed(resp);
        }
      }
    } catch (err) {
      const msg = err instanceof Error ? err.message : String(err);
      const is410 = err instanceof TriageApiError && err.status === 410;
      // 真实提交遇 502/504/500、网络超时断连或 409 unknown 一律按 Fail-Closed 锁死 unknown，禁止换新 draft 盲重试
      const uncertainWrite =
        !is410
        && (
          !(err instanceof TriageApiError)
          || err.status >= 500
          || (err.status === 409 && /unknown|未明|盲重试/i.test(msg))
        );
      if (uncertainWrite) {
        const lockedDraft: AstroDraftRecord = {
          ...draft,
          status: "unknown",
          result_message: msg || "提交结果未明（网关/网络异常），严禁盲重试，请先只读核查 Astro 卡片列表"
        };
        setRouteWriteState(startIdentity, {
          status: "unknown",
          draft: lockedDraft,
          confirmResult: null,
          confirmError: msg
        });
        if (mountedRef.current && routeIdentityRef.current === startIdentity) {
          setPreviewDraft(lockedDraft);
          setConfirmError(msg);
        }
      } else {
        setRouteWriteState(startIdentity, null);
        if (mountedRef.current && routeIdentityRef.current === startIdentity) {
          setConfirmError(msg);
          if (is410) {
            setPreviewDraft({
              ...draft,
              status: "expired",
              expired: true,
              remaining_sec: 0,
              result_message: msg
            });
          } else if (
            err instanceof TriageApiError
            && err.status === 422
            && (err.detail?.spot_exit_blocked === true || msg.includes("现货平仓退路受限"))
          ) {
            setPreviewDraft({
              ...draft,
              spot_exit_blocked: true,
              spot_exit_block_detail: msg
            });
            setForceSpotExitRiskAck(false);
          }
        }
      }
    } finally {
      if (mountedRef.current && routeIdentityRef.current === startIdentity) {
        setOneClickPhase(null);
        setConfirmLoading(null);
      }
    }
  };

  const handleGeneratePreview = async () => {
    const startIdentity = routeIdentityRef.current;
    const existingWrite = routeWriteMapRef.current.get(startIdentity);
    if (
      !dossier
      || !canBuildPreview
      || inFlightPreviewSeqRef.current !== null
      || existingWrite?.status === "submitting"
      || existingWrite?.status === "unknown"
    ) {
      return;
    }
    const payload = buildPreviewRequestPayload(dossier, form, effectiveDeadlineMs);
    if (!payload) return;

    const seq = ++previewSeqRef.current;
    inFlightPreviewSeqRef.current = seq;
    previewAbortRef.current?.abort();
    const controller = new AbortController();
    previewAbortRef.current = controller;

    if (existingWrite?.status === "confirmed") {
      setRouteWriteState(startIdentity, null);
    }
    setPreviewLoading(true);
    setPreviewError(null);
    setConflictDetail(null);
    setOneClickBrakeReasons([]);
    setConfirmError(null);
    setConfirmResult(null);
    setConfirmPairInput("");
    setForceReloadAck(false);
    setForceSpotExitRiskAck(false);
    try {
      const draft = await previewWebAstroDraft(payload, controller.signal);
      if (
        !mountedRef.current
        || controller.signal.aborted
        || seq !== previewSeqRef.current
        || routeIdentityRef.current !== startIdentity
      ) {
        return;
      }
      setPreviewDraft(draft);
      setNowMs(Date.now());
    } catch (err) {
      if (
        !mountedRef.current
        || controller.signal.aborted
        || seq !== previewSeqRef.current
        || routeIdentityRef.current !== startIdentity
      ) {
        return;
      }
      if (err instanceof TriageApiError && err.status === 409 && err.detail?.action === "BLOCKED_ACTIVE_OR_HOLDING") {
        setConflictDetail({
          message: err.message,
          existing_card_id: err.detail.existing_card_id,
          existing_card_name: err.detail.existing_card_name
        });
      } else {
        setPreviewError(err instanceof Error ? err.message : String(err));
      }
      setPreviewDraft(null);
    } finally {
      if (inFlightPreviewSeqRef.current === seq) {
        inFlightPreviewSeqRef.current = null;
      }
      if (mountedRef.current && seq === previewSeqRef.current) {
        setPreviewLoading(false);
      }
    }
  };

  const handleOneClickCreate = async () => {
    const startIdentity = routeIdentityRef.current;
    const existingWrite = routeWriteMapRef.current.get(startIdentity);
    if (
      !dossier
      || !canBuildPreview
      || hasPreloadedInitialDraft
      || isDraftConfirmed
      || astroStatusRef.current?.dry_run_only === true
      || inFlightPreviewSeqRef.current !== null
      || existingWrite?.status === "submitting"
      || existingWrite?.status === "unknown"
      || existingWrite?.status === "confirmed"
    ) {
      return;
    }
    const payload = buildPreviewRequestPayload(dossier, form, effectiveDeadlineMs);
    if (!payload) return;

    const seq = ++previewSeqRef.current;
    inFlightPreviewSeqRef.current = seq;
    previewAbortRef.current?.abort();
    const controller = new AbortController();
    previewAbortRef.current = controller;

    const submittedPairName = payload.pair_name;
    const submittedPairType = payload.pair_type;
    const submittedOpenSpreadPct = payload.open_spread_pct;
    const snapshotRequiresManualCloseAck = requiresManualCloseAck;
    const snapshotHasPreloadedDraft = hasPreloadedInitialDraft;

    setPreviewLoading(true);
    setOneClickPhase("previewing");
    setOneClickBrakeReasons([]);
    setPreviewError(null);
    setConflictDetail(null);
    setConfirmError(null);
    setConfirmResult(null);
    setConfirmPairInput("");
    setForceReloadAck(false);
    setForceSpotExitRiskAck(false);

    let draftToConfirm: AstroDraftRecord | null = null;
    try {
      const draft = await previewWebAstroDraft(payload, controller.signal);
      if (
        !mountedRef.current
        || controller.signal.aborted
        || seq !== previewSeqRef.current
        || !openRef.current
        || routeIdentityRef.current !== startIdentity
      ) {
        return;
      }

      setPreviewDraft(draft);
      setNowMs(Date.now());
      setPreviewLoading(false);

      // Fail-Closed：等待本次抽屉打开触发的 getAstroStatus() 落地；状态拉取失败(null)或 dry_run_only=true 一律刹停
      const statusPromise = astroStatusPromiseRef.current;
      const resolvedAstroStatus = statusPromise
        ? await statusPromise
        : astroStatusRef.current;
      if (
        !mountedRef.current
        || controller.signal.aborted
        || seq !== previewSeqRef.current
        || !openRef.current
        || routeIdentityRef.current !== startIdentity
      ) {
        return;
      }

      const brakeReasons = evaluateOneClickAutoConfirmBlockers({
        draft,
        submittedPairName,
        submittedPairType,
        submittedOpenSpreadPct,
        hasPreloadedInitialDraft: snapshotHasPreloadedDraft,
        requiresManualCloseAck: snapshotRequiresManualCloseAck,
        effectiveDeadlineMs,
        dryRunOnly: resolvedAstroStatus?.dry_run_only === true,
        astroStatusUnknown: resolvedAstroStatus === null
      });
      if (brakeReasons.length > 0) {
        // 命中任意风险项：自动刹停在第二步预览确认态，严禁自动 confirm，且绝不自动代填确认卡片名
        setOneClickBrakeReasons(brakeReasons);
        setOneClickPhase(null);
        return;
      }

      // 再次校验切标的/关抽屉/同路线写锁后再进入不可取消的真实 confirm
      const latestWrite = routeWriteMapRef.current.get(startIdentity);
      if (
        !mountedRef.current
        || controller.signal.aborted
        || seq !== previewSeqRef.current
        || !openRef.current
        || routeIdentityRef.current !== startIdentity
        || latestWrite?.status === "submitting"
        || latestWrite?.status === "unknown"
        || latestWrite?.status === "confirmed"
      ) {
        return;
      }
      draftToConfirm = draft;
    } catch (err) {
      if (
        !mountedRef.current
        || controller.signal.aborted
        || seq !== previewSeqRef.current
        || routeIdentityRef.current !== startIdentity
      ) {
        return;
      }
      if (err instanceof TriageApiError && err.status === 409 && err.detail?.action === "BLOCKED_ACTIVE_OR_HOLDING") {
        setConflictDetail({
          message: err.message,
          existing_card_id: err.detail.existing_card_id,
          existing_card_name: err.detail.existing_card_name
        });
      } else {
        setPreviewError(err instanceof Error ? err.message : String(err));
      }
      setPreviewDraft(null);
    } finally {
      if (inFlightPreviewSeqRef.current === seq) {
        inFlightPreviewSeqRef.current = null;
      }
      if (!draftToConfirm && mountedRef.current && seq === previewSeqRef.current) {
        setPreviewLoading(false);
        setOneClickPhase(null);
      }
    }

    if (draftToConfirm) {
      setOneClickPhase("confirming");
      await executeLiveConfirm(draftToConfirm, startIdentity, {
        confirm_pair_name: draftToConfirm.pair_name,
        expected_action: "CREATE_PAUSED",
        deadline_ms: effectiveDeadlineMs,
        no_deadline_confirmed: false,
        force_reload_ack: false
      });
    }
  };

  const handleConfirm = async (dryRun: boolean) => {
    if (!previewDraft) return;
    const startIdentity = routeIdentityRef.current;
    const existingWrite = routeWriteMapRef.current.get(startIdentity);
    if (
      inFlightPreviewSeqRef.current !== null
      || existingWrite?.status === "submitting"
      || existingWrite?.status === "unknown"
    ) {
      return;
    }

    if (!dryRun) {
      await executeLiveConfirm(previewDraft, startIdentity, {
        confirm_pair_name: confirmPairInput.trim(),
        expected_action: previewDraft.expected_action,
        deadline_ms: effectiveDeadlineMs,
        no_deadline_confirmed:
          previewDraft.source === "event_intel_hmac" && !effectiveDeadlineMs ? noDeadlineConfirmed : false,
        force_reload_ack: forceReloadAck,
        force_spot_exit_risk_ack: previewDraft.spot_exit_blocked ? forceSpotExitRiskAck : false
      });
      return;
    }

    const seq = ++previewSeqRef.current;
    inFlightPreviewSeqRef.current = seq;
    setConfirmLoading("dry_run");
    setConfirmError(null);
    setConfirmResult(null);
    try {
      const resp = await confirmWebAstroDraft(previewDraft.draft_id, {
        confirm_pair_name: previewDraft.pair_name,
        expected_action: previewDraft.expected_action,
        deadline_ms: effectiveDeadlineMs,
        no_deadline_confirmed:
          previewDraft.source === "event_intel_hmac" && !effectiveDeadlineMs ? noDeadlineConfirmed : false,
        force_reload_ack: forceReloadAck,
        force_spot_exit_risk_ack: previewDraft.spot_exit_blocked ? forceSpotExitRiskAck : false,
        dry_run: true
      });
      if (!mountedRef.current) return;
      if (seq === previewSeqRef.current && routeIdentityRef.current === startIdentity) {
        setConfirmResult(resp);
        setPreviewDraft(resp.draft);
      }
    } catch (err) {
      if (!mountedRef.current) return;
      if (seq === previewSeqRef.current && routeIdentityRef.current === startIdentity) {
        const msg = err instanceof Error ? err.message : String(err);
        setConfirmError(msg);
        if (err instanceof TriageApiError && err.status === 410) {
          setPreviewDraft((prev) =>
            prev ? { ...prev, status: "expired", expired: true, remaining_sec: 0, result_message: msg } : prev
          );
        }
      }
    } finally {
      if (inFlightPreviewSeqRef.current === seq) {
        inFlightPreviewSeqRef.current = null;
      }
      if (mountedRef.current && seq === previewSeqRef.current) {
        setConfirmLoading(null);
      }
    }
  };

  const diffColumns: ColumnsType<AstroDraftDiffItem> = [
    { title: "字段", dataIndex: "label", key: "label", width: "36%" },
    {
      title: "现存空仓卡旧值",
      dataIndex: "old",
      key: "old",
      render: (v: string | boolean) => <Typography.Text type="secondary">{fmtDiffVal(v)}</Typography.Text>
    },
    {
      title: "本次拟更新新值",
      dataIndex: "new",
      key: "new",
      render: (v: string | boolean) => <Typography.Text strong>{fmtDiffVal(v)}</Typography.Text>
    }
  ];

  const needBlackoutAck = Boolean(
    previewDraft && previewDraft.expected_action === "CREATE_PAUSED" && previewDraft.in_reload_blackout
  );
  const needSpotExitRiskAck = Boolean(previewDraft && previewDraft.spot_exit_blocked === true);
  const needEventNoDeadlineAck = Boolean(
    previewDraft
    && previewDraft.source === "event_intel_hmac"
    && previewDraft.expected_action === "CREATE_PAUSED"
    && !effectiveDeadlineMs
  );
  const confirmNameMatched = Boolean(
    previewDraft && confirmPairInput.trim() === previewDraft.pair_name
  );
  const oneClickDisabled = Boolean(
    !canBuildPreview
    || hasPreloadedInitialDraft
    || isDraftConfirmed
    || astroStatus?.dry_run_only === true
    || isAnyActionBusy
  );
  const liveSubmitDisabled = Boolean(
    !previewDraft
    || isDraftExpired
    || isDraftUnknown
    || isDraftConfirmed
    || !confirmNameMatched
    || (needBlackoutAck && !forceReloadAck)
    || (needSpotExitRiskAck && !forceSpotExitRiskAck)
    || (needEventNoDeadlineAck && !noDeadlineConfirmed)
    || (requiresManualCloseAck && !manualCloseAck)
    || astroStatus?.dry_run_only === true
    || isAnyActionBusy
  );

  const drawerThemeStyle = {
    "--triage-drawer-subtle": token.colorFillAlter,
    "--triage-drawer-border": token.colorBorderSecondary,
    "--triage-drawer-text": token.colorText
  } as CSSProperties;

  return (
    <Drawer
      title={
        <Space size={compact ? 6 : 8}>
          <SafetyCertificateOutlined />
          <span>
            {isStaticHmacDraft ? "静态暂停卡草案确认" : compact ? "建暂停卡" : "Astro 安全暂停卡 · 预览与确认"}
          </span>
          <Tag color="blue" icon={<LockOutlined />}>{compact ? "仅暂停态" : "仅暂停态 · 禁自动开仓"}</Tag>
        </Space>
      }
      width={compact ? "min(520px, 100vw)" : "min(620px, 100vw)"}
      open={open}
      onClose={onClose}
      destroyOnClose={false}
    >
      <div className={`triage-drawer-body${compact ? " is-compact" : ""}`} style={drawerThemeStyle}>
        <Alert
          type="info"
          showIcon
          icon={<LockOutlined />}
          message="安全底线已锁定：status=false、disableOpen=true"
          description="本抽屉绝不自动开启开仓。创建或更新完成后，请前往 Astro 卡片页核对后再人工启用。"
        />

        {astroStatus?.dry_run_only ? (
          <Alert
            type="warning"
            showIcon
            message="当前服务端处于 ASTRO_DRY_RUN_ONLY=true 模式"
            description="真实写入已由服务端拦截，仅可使用「演练校验 (dry_run)」验证权威参数换算。"
          />
        ) : null}

        {!isStaticHmacDraft && dossier && (!recommended || !recommended.can_create_paused) ? (
          <Alert
            type="error"
            showIcon
            message="当前路线不可半自动建暂停卡"
            description={
              recommended?.warnings?.join("；")
              || "缺少实时行情快照或未通过半自动安全建卡前置门禁，禁止盲建"
            }
          />
        ) : null}

        {!isStaticHmacDraft && dossier ? (
          <section className="triage-drawer-section">
            <div className="triage-drawer-section-head">
              <Typography.Text strong>第一步：核对并微调推荐参数</Typography.Text>
              <Space size={6}>
                <Tag>{dossier.route.symbol}</Tag>
                <Tag color="cyan">
                  买 {dossier.route.buy_exchange} → 卖 {dossier.route.sell_exchange}
                </Tag>
              </Space>
            </div>

            {recommended?.rationale?.length ? (
              <div className="triage-rationale-box">
                {recommended.rationale.map((item, i) => (
                  <div key={i}>• {item}</div>
                ))}
              </div>
            ) : null}

            {recommended?.warnings?.length ? (
              <Alert
                type="warning"
                showIcon
                message={recommended.warnings.join("；")}
              />
            ) : null}

            {recommended?.global_defaults && (
              recommended.global_defaults.max_trade_usdt !== recommended.max_trade_usdt
              || recommended.global_defaults.leverage !== recommended.leverage
              || recommended.global_defaults.max_notional !== recommended.max_notional
            ) ? (
              <div className="triage-preset-bar">
                <Typography.Text type="secondary" style={{ fontSize: 12 }}>
                  额度预设：
                </Typography.Text>
                <Space size={6} wrap>
                  <Button
                    size="small"
                    disabled={formInputsDisabled}
                    onClick={() => applySizingPreset("conservative")}
                  >
                    保守推荐 ({recommended.max_trade_usdt}U / {recommended.leverage}x)
                  </Button>
                  <Button
                    size="small"
                    disabled={formInputsDisabled}
                    onClick={() => applySizingPreset("global")}
                  >
                    套用全局 ({recommended.global_defaults.max_trade_usdt}U · {recommended.global_defaults.min_notional}~{recommended.global_defaults.max_notional}U · {recommended.global_defaults.leverage}x)
                  </Button>
                </Space>
              </div>
            ) : null}

            <div className="triage-form-grid">
              <label className="triage-field">
                <span>卡片类型</span>
                <Segmented
                  block
                  value={form.pair_type}
                  disabled={formInputsDisabled || dossier.route.buy_market_type === "spot"}
                  options={
                    dossier.route.buy_market_type === "spot"
                      ? [{ label: "SF (现-合)", value: "SF" }]
                      : [
                          { label: "FR (比率)", value: "FR" },
                          { label: "FF (价差)", value: "FF", disabled: requiresFr }
                        ]
                  }
                  onChange={(v) => updateField("pair_type", v as TriagePairType)}
                />
              </label>

              <label className="triage-field">
                <span>执行路线变体（严禁 both 双建）</span>
                <Segmented
                  block
                  value={form.card_variant}
                  disabled={formInputsDisabled}
                  options={[
                    { label: "常规路线 (non_gc)", value: "non_gc", disabled: !availableVariants.includes("non_gc") },
                    { label: "Gate CrossEx (gc)", value: "gc", disabled: !availableVariants.includes("gc") }
                  ]}
                  onChange={(v) => updateField("card_variant", v as TriageCardVariant)}
                />
              </label>

              <label className="triage-field">
                <span>Astro 卡片名</span>
                <Input
                  value={form.pair_name}
                  disabled={formInputsDisabled}
                  aria-label="Astro 卡片名"
                  onChange={(e) => updateField("pair_name", e.target.value)}
                />
              </label>

              <label className="triage-field">
                <span>策略意图</span>
                <Segmented
                  block
                  value={form.strategy_intent}
                  disabled={formInputsDisabled}
                  options={[
                    { label: "价差回归", value: "SPREAD_REVERSION" },
                    { label: "吃息/负基差", value: "REVERSE_FUNDING_CAPTURE" }
                  ]}
                  onChange={(v) => {
                    const nextIntent = v as TriageStrategyIntent;
                    updateField("strategy_intent", nextIntent);
                    if (nextIntent === "REVERSE_FUNDING_CAPTURE") {
                      updateField("disable_close", true);
                    }
                  }}
                />
              </label>

              <label className="triage-field">
                <span>开仓价差 (%)</span>
                <InputNumber
                  style={{ width: "100%" }}
                  step={0.05}
                  min={-50}
                  max={50}
                  disabled={formInputsDisabled}
                  aria-label="开仓价差"
                  value={form.open_spread_pct}
                  onChange={(v) => updateField("open_spread_pct", typeof v === "number" && Number.isFinite(v) ? v : null)}
                />
              </label>

              <label className="triage-field">
                <span>
                  清仓价差 (%)
                  {form.disable_close || (isFiniteNum(form.open_spread_pct) && form.open_spread_pct < 0) ? (
                    <Tag color="orange" style={{ marginLeft: 6 }}>
                      已禁清（占位值，不触发自动平仓）
                    </Tag>
                  ) : null}
                </span>
                <InputNumber
                  style={{ width: "100%" }}
                  step={0.05}
                  min={-50}
                  max={50}
                  disabled={formInputsDisabled}
                  aria-label="清仓价差"
                  value={form.close_spread_pct}
                  onChange={(v) => updateField("close_spread_pct", typeof v === "number" && Number.isFinite(v) ? v : null)}
                />
              </label>

              <label className="triage-field">
                <span>总仓位上限 (USDT)</span>
                <InputNumber
                  style={{ width: "100%" }}
                  min={1}
                  step={10}
                  disabled={formInputsDisabled}
                  aria-label="总仓位上限"
                  value={form.max_trade_usdt}
                  onChange={(v) => updateField("max_trade_usdt", typeof v === "number" && Number.isFinite(v) ? v : null)}
                />
              </label>

              <label className="triage-field">
                <span>杠杆倍数</span>
                <InputNumber
                  style={{ width: "100%" }}
                  min={1}
                  max={10}
                  precision={0}
                  disabled={formInputsDisabled}
                  aria-label="杠杆倍数"
                  value={form.leverage}
                  onChange={(v) => updateField("leverage", typeof v === "number" && Number.isFinite(v) ? v : null)}
                />
              </label>

              <label className="triage-field">
                <span>单笔最小额 (USDT)</span>
                <InputNumber
                  style={{ width: "100%" }}
                  min={1}
                  step={5}
                  disabled={formInputsDisabled}
                  aria-label="单笔最小额"
                  value={form.min_notional}
                  onChange={(v) => updateField("min_notional", typeof v === "number" && Number.isFinite(v) ? v : null)}
                />
              </label>

              <label className="triage-field">
                <span>单笔最大额 (USDT)</span>
                <InputNumber
                  style={{ width: "100%" }}
                  min={1}
                  step={5}
                  disabled={formInputsDisabled}
                  aria-label="单笔最大额"
                  value={form.max_notional}
                  onChange={(v) => updateField("max_notional", typeof v === "number" && Number.isFinite(v) ? v : null)}
                />
              </label>
            </div>

            <div className="triage-drawer-switches">
              <Space>
                <Switch
                  checked={form.disable_close || (isFiniteNum(form.open_spread_pct) && form.open_spread_pct < 0)}
                  disabled={formInputsDisabled || (isFiniteNum(form.open_spread_pct) && form.open_spread_pct < 0)}
                  onChange={(checked) => updateField("disable_close", checked)}
                />
                <Typography.Text>
                  禁止自动清仓 (disableClose)
                  {isFiniteNum(form.open_spread_pct) && form.open_spread_pct < 0 ? "（负开仓价差已强制锁定）" : ""}
                </Typography.Text>
              </Space>
              {form.pair_type === "FR" && form.regression_value !== "1" ? (
                <Tag color="purple">已锁 FR 倍率基准 regressionValue={form.regression_value}</Tag>
              ) : null}
            </div>

            {spreadOrderInvalid ? (
              <Alert type="error" showIcon message="开仓价差必须严格大于清仓价差" />
            ) : null}
            {notionalOrderInvalid ? (
              <Alert type="error" showIcon message="单笔最小额不能大于单笔最大额" />
            ) : null}
            {notionalExceedsMaxTrade ? (
              <Alert type="error" showIcon message="单笔最大额不能大于总仓位上限" />
            ) : null}

            {appliedPresetNotice ? (
              <Alert type="info" showIcon message={appliedPresetNotice} />
            ) : null}
            {negativeTicketWarning || (isFiniteNum(form.open_spread_pct) && form.open_spread_pct < 0) ? (
              <Alert
                type="warning"
                showIcon
                data-testid="astro-draft-negative-ticket-warning"
                message={negativeTicketWarning || "⚠️ 负门票建卡：自动禁自动平仓，拉阔后需手动平仓/解禁"}
              />
            ) : null}
            {form.step_open_tiers && form.step_open_tiers.length >= 2 ? (
              <Alert
                type="info"
                showIcon
                data-testid="astro-draft-step-open-banner"
                message={`将启用 Astro 原生 stepOpen（${form.step_open_tiers.length} 档梯度开仓，严格不启 stepClose 以保留 Safe Close）`}
                description={form.step_open_tiers.map((t) => `${t.label}: +${t.open_pct.toFixed(2)}% (${t.weight_pct}%)`).join(" ｜ ")}
                action={
                  <Button
                    size="small"
                    onClick={() => setForm((prev) => ({ ...prev, step_open_tiers: null }))}
                  >
                    改为单档
                  </Button>
                }
              />
            ) : null}
            {requiresManualCloseAck ? (
              <Alert
                type="warning"
                showIcon
                message="快枪档手动强平确认（必填）"
                description={
                  <Checkbox
                    checked={manualCloseAck}
                    disabled={formInputsDisabled}
                    onChange={(e) => setManualCloseAck(e.target.checked)}
                  >
                    我已知悉 Astro 无按时间自动平仓功能，必须在{" "}
                    <strong>{manualCloseDeadlineText || "下次整点结算前"}</strong>{" "}
                    手动平仓，否则将承担跨整点逆风资费。
                  </Checkbox>
                }
              />
            ) : null}

            <Space wrap>
              <Tooltip
                title={
                  astroStatus?.dry_run_only
                    ? "当前服务端处于 ASTRO_DRY_RUN_ONLY=true 模式，请先点击「仅预览 / 演练」进行演练校验"
                    : hasPreloadedInitialDraft
                      ? "当前为预载草案，请在下方人工核对确认或点击「仅预览 / 演练」重新校验"
                      : isDraftConfirmed
                        ? "当前参数已创建完成；如需重新建卡请调整参数后再试"
                        : "常规干净的新建暂停卡（CREATE_PAUSED）将自动完成预览查重并一步落库；命中更新旧卡、负开仓价差、重载禁窗、409 冲突、警告或卡片名变更将自动刹停退回第二步人工确认"
                }
              >
                <Button
                  type="primary"
                  icon={<SafetyCertificateOutlined />}
                  loading={oneClickPhase !== null}
                  disabled={oneClickDisabled}
                  onClick={() => void handleOneClickCreate()}
                >
                  {oneClickPhase === "previewing"
                    ? "正在校验并查重..."
                    : oneClickPhase === "confirming"
                      ? "正在创建暂停卡..."
                      : "一键创建暂停卡"}
                </Button>
              </Tooltip>
              <Button
                icon={<SyncOutlined />}
                loading={previewLoading && oneClickPhase === null}
                disabled={!canBuildPreview || isAnyActionBusy}
                onClick={() => void handleGeneratePreview()}
              >
                仅预览 / 演练
              </Button>
              <Button onClick={onClose}>关闭</Button>
            </Space>
          </section>
        ) : null}

        {conflictDetail ? (
          <Alert
            type="error"
            showIcon
            icon={<ExclamationCircleOutlined />}
            message="已阻断：Astro 存在同路线冲突卡片 (409)"
            description={
              <Space direction="vertical" size={4}>
                <div>{conflictDetail.message}</div>
                {conflictDetail.existing_card_name || conflictDetail.existing_card_id ? (
                  <Typography.Text type="secondary">
                    冲突卡片：{conflictDetail.existing_card_name || "未知"}（ID: {conflictDetail.existing_card_id || "—"}）
                  </Typography.Text>
                ) : null}
              </Space>
            }
          />
        ) : null}

        {previewError ? <Alert type="error" showIcon message="权威预览失败" description={previewError} /> : null}

        {previewDraft ? (
          <>
            <Divider style={{ margin: "8px 0" }} />
            <section className="triage-drawer-section">
              <div className="triage-drawer-section-head">
                <Typography.Text strong>第二步：核对权威草案并二次确认</Typography.Text>
                <Space size={6}>
                  <Tag color={previewDraft.expected_action === "UPDATE_PAUSED_EMPTY" ? "geekblue" : "green"}>
                    {previewDraft.expected_action === "UPDATE_PAUSED_EMPTY"
                      ? "原地更新空仓暂停卡（免重载）"
                      : "新建暂停态卡片"}
                  </Tag>
                  <Tag color={isDraftExpired ? "red" : remainingSec <= 30 ? "orange" : "default"}>
                    {isDraftExpired ? "已过期" : `剩余 ${remainingSec}s`}
                  </Tag>
                </Space>
              </div>

              {oneClickBrakeReasons.length > 0 ? (
                <Alert
                  type="warning"
                  showIcon
                  icon={<WarningOutlined />}
                  data-testid="astro-one-click-brake-alert"
                  message="一键建卡已自动刹停，请人工核对以下项后再确认提交"
                  description={
                    <ul className="triage-brake-reasons-list">
                      {oneClickBrakeReasons.map((reason, idx) => (
                        <li key={idx}>{reason}</li>
                      ))}
                    </ul>
                  }
                />
              ) : null}

              {previewDraft.expected_action === "UPDATE_PAUSED_EMPTY" ? (
                <Alert
                  type="info"
                  showIcon
                  message={`命中同路线空仓暂停卡（id=${previewDraft.expected_card_id || "—"}），将走 update_pair 原地更新`}
                  description="不触发 astro-core 全局重载；提交时将严格校验全状态指纹（含开关与持仓），若期间卡片被开启或产生持仓会自动中止。"
                />
              ) : null}

              {previewDraft.warnings?.length ? (
                <Alert
                  type="warning"
                  showIcon
                  icon={<WarningOutlined />}
                  message={previewDraft.warnings.join("；")}
                />
              ) : null}

              <Descriptions size="small" bordered column={compact ? 1 : 2}>
                <Descriptions.Item label="卡片名 / 类型">
                  <strong>{previewDraft.pair_name}</strong> ({previewDraft.pair_type})
                </Descriptions.Item>
                <Descriptions.Item label="路线">
                  {String(previewDraft.authoritative_pair.buyEx ?? "")} → {String(previewDraft.authoritative_pair.sellEx ?? "")}
                </Descriptions.Item>
                <Descriptions.Item label="开仓阈值 (openPosition)">
                  <strong>{String(previewDraft.authoritative_pair.openPosition ?? "—")}</strong>
                  <Typography.Text type="secondary"> ({previewDraft.open_spread_pct}%)</Typography.Text>
                </Descriptions.Item>
                <Descriptions.Item label="清仓阈值 (closePosition)">
                  <strong>{String(previewDraft.authoritative_pair.closePosition ?? "—")}</strong>
                  <Typography.Text type="secondary"> ({previewDraft.close_spread_pct}%)</Typography.Text>
                  {previewDraft.authoritative_pair.disableClose ? (
                    <Tag color="orange" style={{ marginLeft: 6 }}>
                      已禁清（占位值，不触发自动平仓）
                    </Tag>
                  ) : null}
                </Descriptions.Item>
                <Descriptions.Item label="安全状态锁">
                  <Tag color="blue">status=false</Tag>
                  <Tag color="blue">disableOpen=true</Tag>
                  <Tag color={previewDraft.authoritative_pair.disableClose ? "orange" : "default"}>
                    disableClose={String(Boolean(previewDraft.authoritative_pair.disableClose))}
                  </Tag>
                </Descriptions.Item>
                <Descriptions.Item label="总仓位 / 单笔 / 杠杆">
                  总仓位 {String(previewDraft.authoritative_pair.maxTradeUSDT ?? "—")}U · 单笔{" "}
                  [{String(previewDraft.authoritative_pair.minNotional ?? "—")} ~ {String(previewDraft.authoritative_pair.maxNotional ?? "—")}U] ·{" "}
                  {String(previewDraft.authoritative_pair.leverage ?? "1")}x
                </Descriptions.Item>
                {previewDraft.pair_type === "FR" ? (
                  <Descriptions.Item label="FR 倍率基准" span={2}>
                    regressionValue={String(previewDraft.authoritative_pair.regressionValue ?? "1")} ·
                    rateMultiply={String(previewDraft.authoritative_pair.rateMultiply ?? "1")}
                  </Descriptions.Item>
                ) : null}
              </Descriptions>

              {previewDraft.expected_action === "UPDATE_PAUSED_EMPTY" ? (
                <div className="triage-diff-wrap">
                  <Typography.Text strong>旧值 → 新值参数差异</Typography.Text>
                  {previewDraft.diff.length > 0 ? (
                    <Table
                      size="small"
                      pagination={false}
                      rowKey="field"
                      columns={diffColumns}
                      dataSource={previewDraft.diff}
                    />
                  ) : (
                    <Typography.Text type="secondary">本次参数与现有空仓暂停卡完全一致。</Typography.Text>
                  )}
                </div>
              ) : null}

              {isRouteConfirmSubmitting ? (
                <Alert
                  type="info"
                  showIcon
                  data-testid="astro-confirm-submitting-alert"
                  message="正在向 Astro 提交暂停卡，请稍候"
                  description="真实提交结果返回前已锁定当前路线的表单与操作按钮，防止重复创建。"
                />
              ) : null}

              {isDraftUnknown ? (
                <Alert
                  type="error"
                  showIcon
                  message="上笔提交状态未明 (unknown) — 已锁死防盲重试"
                  description={previewDraft.result_message || "请先前往 Astro 只读核查卡片列表确认是否已落库。"}
                />
              ) : null}

              {isDraftExpired && !isDraftConfirmed && !isRouteConfirmSubmitting ? (
                <Alert
                  type="warning"
                  showIcon
                  message="当前草案已过有效期，请重新点击「仅预览 / 演练」或「一键创建暂停卡」获取最新快照。"
                />
              ) : null}

              {needSpotExitRiskAck ? (
                <Alert
                  type="error"
                  showIcon
                  data-testid="astro-spot-exit-risk-alert"
                  message="现货平仓退路受限 — 仅允许在知晓风险后建立暂停埋伏卡"
                  description={
                    previewDraft.spot_exit_block_detail
                    || previewDraft.warnings?.[0]
                    || "当前现货买一低于交易所卖出限价下限或近 2% 合规流动性不足，开启后可能陷入买得进卖不出。"
                  }
                />
              ) : null}

              {needBlackoutAck ? (
                <Checkbox checked={forceReloadAck} onChange={(e) => setForceReloadAck(e.target.checked)}>
                  我已确认处于关键死线重载禁窗，仍需新建卡片并触发 astro-core 重载（force_reload_ack）
                </Checkbox>
              ) : null}

              {needSpotExitRiskAck ? (
                <Checkbox
                  checked={forceSpotExitRiskAck}
                  data-testid="astro-spot-exit-risk-ack-checkbox"
                  onChange={(e) => setForceSpotExitRiskAck(e.target.checked)}
                >
                  已知晓现货平仓受限风险，仍建立暂停埋伏卡
                </Checkbox>
              ) : null}

              {needEventNoDeadlineAck ? (
                <Checkbox checked={noDeadlineConfirmed} onChange={(e) => setNoDeadlineConfirmed(e.target.checked)}>
                  我已确认当前静态草案无事件死线限制（no_deadline_confirmed）
                </Checkbox>
              ) : null}

              <div className="triage-confirm-bar">
                <Space.Compact style={{ width: "100%" }}>
                  <Input
                    value={confirmPairInput}
                    disabled={isDraftUnknown || isDraftConfirmed || isLiveConfirmInFlight}
                    aria-label="二次确认卡片名"
                    placeholder={`请输入或填入「${previewDraft.pair_name}」以解锁提交`}
                    onChange={(e) => setConfirmPairInput(e.target.value)}
                  />
                  <Button
                    disabled={isDraftUnknown || isDraftConfirmed || isLiveConfirmInFlight}
                    onClick={() => setConfirmPairInput(previewDraft.pair_name)}
                  >
                    填入 {previewDraft.pair_name}
                  </Button>
                </Space.Compact>

                <Space wrap>
                  <Button
                    icon={<ExperimentOutlined />}
                    loading={confirmLoading === "dry_run"}
                    disabled={isDraftExpired || isDraftUnknown || isAnyActionBusy}
                    onClick={() => void handleConfirm(true)}
                  >
                    演练校验 (dry_run)
                  </Button>
                  <Button
                    type="primary"
                    icon={<CheckCircleOutlined />}
                    loading={confirmLoading === "live"}
                    disabled={liveSubmitDisabled}
                    onClick={() => void handleConfirm(false)}
                  >
                    {previewDraft.expected_action === "UPDATE_PAUSED_EMPTY"
                      ? "确认原地更新暂停卡"
                      : "确认创建暂停态 Astro 卡"}
                  </Button>
                  {previewDraft.expected_action === "UPDATE_PAUSED_EMPTY" ? (
                    <Button onClick={onClose}>不覆盖，关闭返回</Button>
                  ) : null}
                </Space>
              </div>

              {confirmError ? (
                <Alert type="error" showIcon message="提交失败" description={confirmError} />
              ) : null}

              {confirmResult ? (
                confirmResult.dry_run ? (
                  <Alert
                    type="success"
                    showIcon
                    message="演练校验通过（未写入 Astro）"
                    description={confirmResult.message}
                  />
                ) : (
                  <Alert
                    type="success"
                    showIcon
                    message={
                      <Space wrap size={6}>
                        <span>
                          {confirmResult.action === "UPDATE_PAUSED_EMPTY"
                            ? "已原地更新暂停卡（免重载）"
                            : "暂停态 Astro 卡已创建"}
                        </span>
                        <Tag color="blue">
                          {astroSectionLabel(confirmResult.pair_type ?? confirmResult.draft.pair_type)} · 暂停态
                        </Tag>
                      </Space>
                    }
                    description={
                      <Space direction="vertical" size={6} style={{ width: "100%" }}>
                        <div>{confirmResult.message}</div>
                        <div className="triage-receipt-meta">
                          <span>
                            卡片：<strong>{confirmResult.pair_name ?? confirmResult.draft.pair_name}</strong>
                          </span>
                          <span>
                            路线：
                            <strong>
                              {confirmResult.buy_ex ?? String(confirmResult.draft.authoritative_pair.buyEx ?? "—")} →{" "}
                              {confirmResult.sell_ex ?? String(confirmResult.draft.authoritative_pair.sellEx ?? "—")}
                            </strong>
                          </span>
                          {(confirmResult.card_id ?? confirmResult.draft.expected_card_id) ? (
                            <Space size={4}>
                              <span>
                                ID：<strong className="triage-mono">{confirmResult.card_id ?? confirmResult.draft.expected_card_id}</strong>
                              </span>
                              <Button
                                size="small"
                                type="link"
                                icon={<CopyOutlined />}
                                style={{ padding: 0, height: "auto" }}
                                onClick={() => void handleCopyCardId(String(confirmResult.card_id ?? confirmResult.draft.expected_card_id))}
                              >
                                复制 ID
                              </Button>
                            </Space>
                          ) : null}
                        </div>
                        <Typography.Text type="secondary" style={{ fontSize: 12 }}>
                          定位指引：{confirmResult.astro_section_hint
                            || `请前往 Astro 后台切换至「${astroSectionLabel(confirmResult.pair_type ?? confirmResult.draft.pair_type)}」并关闭“仅运行”筛选，核对无误后再手动开启。`}
                        </Typography.Text>
                      </Space>
                    }
                  />
                )
              ) : null}
            </section>
          </>
        ) : null}
      </div>
    </Drawer>
  );
}
