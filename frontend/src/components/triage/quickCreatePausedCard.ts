import { Button, notification } from "antd";
import React from "react";
import { getAstroStatus } from "../../api/client";
import {
  TriageApiError,
  confirmWebAstroDraft,
  getTriageDossier,
  previewWebAstroDraft,
  type AmbushStepOpenTier,
  type AstroDraftConfirmResponse,
  type AstroDraftPreviewRequest,
  type AstroDraftRecord,
  type TriageDossierQuery,
  type TriageDossierResponse,
  type TriagePairType,
  type TriageStrategyIntent
} from "../../api/triage";
import type { AstroSdkStatus } from "../../api/types";
import "./quickCreatePausedCard.css";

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

// 后端 routes_astro.py 在干净 CREATE_PAUSED 路径恒写入 classify_route_conflict 的干净文案；
// 仅豁免该条明确的“无现存卡片”说明，其余任何非空 conflict_reason 一律触发自动刹停。
const BENIGN_CREATE_CONFLICT_REASONS = new Set<string>([
  "无同路线现存卡片，将新建暂停态卡片"
]);

export function hasRiskyConflictReason(reason: string | null | undefined): boolean {
  const trimmed = (reason ?? "").trim();
  if (!trimmed) return false;
  return !BENIGN_CREATE_CONFLICT_REASONS.has(trimmed);
}

export function normalizeClientExchange(exchange?: string | null): string {
  const ex = (exchange || "").trim().toLowerCase();
  return ex === "hl" ? "hyperliquid" : ex;
}

export function normalizeClientHlDex(exchange: string, hlDex?: string | null, rawSymbol?: string | null): string {
  const ex = normalizeClientExchange(exchange);
  if (ex !== "hyperliquid") return "";
  const dexClean = (hlDex || "").trim().toLowerCase();
  if (dexClean) return dexClean;
  const raw = (rawSymbol || "").trim();
  const sepIdx = raw.indexOf(":");
  if (sepIdx > 0) {
    return raw.slice(0, sepIdx).trim().toLowerCase() || "main";
  }
  return "main";
}

export function doesDossierRouteMatchQuery(
  query: TriageDossierQuery,
  respRoute: TriageDossierResponse["route"] | null | undefined
): boolean {
  const qBuyEx = normalizeClientExchange(query.buy_exchange);
  const qSellEx = normalizeClientExchange(query.sell_exchange);
  if (!qBuyEx || !qSellEx) return true;
  if (!respRoute) return false;
  const rBuyEx = normalizeClientExchange(respRoute.buy_exchange);
  const rSellEx = normalizeClientExchange(respRoute.sell_exchange);
  if (rBuyEx !== qBuyEx || rSellEx !== qSellEx) return false;
  if (query.symbol && (respRoute.symbol || "").trim().toUpperCase() !== query.symbol.trim().toUpperCase()) {
    return false;
  }
  const qBuyMt = (query.buy_market_type || "future").trim().toLowerCase();
  const qSellMt = (query.sell_market_type || "future").trim().toLowerCase();
  const rBuyMt = (respRoute.buy_market_type || "future").trim().toLowerCase();
  const rSellMt = (respRoute.sell_market_type || "future").trim().toLowerCase();
  if (rBuyMt !== qBuyMt || rSellMt !== qSellMt) return false;
  const qBuyDex = normalizeClientHlDex(qBuyEx, query.buy_hl_dex, query.buy_raw_symbol);
  const qSellDex = normalizeClientHlDex(qSellEx, query.sell_hl_dex, query.sell_raw_symbol);
  const rBuyDex = normalizeClientHlDex(rBuyEx, respRoute.buy_hl_dex, respRoute.buy_raw_symbol);
  const rSellDex = normalizeClientHlDex(rSellEx, respRoute.sell_hl_dex, respRoute.sell_raw_symbol);
  return rBuyDex === qBuyDex && rSellDex === qSellDex;
}

export function formatDossierLegLabel(
  exchange?: string | null,
  marketType?: string | null,
  hlDex?: string | null,
  rawSymbol?: string | null
): string {
  const ex = normalizeClientExchange(exchange) || "?";
  const dex = normalizeClientHlDex(ex, hlDex, rawSymbol);
  const mkt = (marketType || "future").trim().toLowerCase() === "spot" ? "现货" : "";
  return `${ex}${dex ? `(${dex})` : ""}${mkt}`;
}

export function buildCanonicalRouteKey(params: {
  symbol?: string | null;
  buy_exchange?: string | null;
  buy_market_type?: string | null;
  buy_raw_symbol?: string | null;
  buy_hl_dex?: string | null;
  sell_exchange?: string | null;
  sell_market_type?: string | null;
  sell_raw_symbol?: string | null;
  sell_hl_dex?: string | null;
}): string {
  const sym = (params.symbol || "").trim().toUpperCase();
  const bEx = normalizeClientExchange(params.buy_exchange);
  const sEx = normalizeClientExchange(params.sell_exchange);
  const bMt = (params.buy_market_type || "future").trim().toLowerCase();
  const sMt = (params.sell_market_type || "future").trim().toLowerCase();
  const bRaw = (params.buy_raw_symbol || "").trim().toUpperCase();
  const sRaw = (params.sell_raw_symbol || "").trim().toUpperCase();
  const bDex = normalizeClientHlDex(bEx, params.buy_hl_dex, params.buy_raw_symbol);
  const sDex = normalizeClientHlDex(sEx, params.sell_hl_dex, params.sell_raw_symbol);
  return `${sym}:${bEx}:${bMt}:${bDex}:${bRaw}->${sEx}:${sMt}:${sDex}:${sRaw}`;
}

export function getRouteKeyFromDossier(dossier: TriageDossierResponse): string {
  return buildCanonicalRouteKey(dossier.route);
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
 * 纯前端安全一键建卡自动刹停评估（零放宽后端硬锁，#T075 统一口径）：
 * - 普通软 warnings、负开仓价差（已由后端锁定 disableClose=true）、埋伏预设/负门票不再刹停，改为在回执提示；
 * - 命中以下任一硬阻断项一律刹停，绝不自动 confirmWebAstroDraft。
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
    reasons.push("未能确认服务端 Astro 运行模式（dry_run_only 状态未知），已按安全策略自动刹停退回人工确认");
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
  if (!Number.isFinite(draftOpenPct) || !Number.isFinite(submittedOpenSpreadPct)) {
    reasons.push("开仓价差数值异常，已中止自动提交");
  } else if (
    (submittedOpenSpreadPct < 0 || draftOpenPct < 0)
    && draft.authoritative_pair?.disableClose !== true
  ) {
    reasons.push("负开仓价差未锁定禁止自动清仓（disableClose=true），已按安全策略刹停");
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

function isFiniteNum(v: number | null | undefined): v is number {
  return typeof v === "number" && Number.isFinite(v);
}

function isPositiveFinite(v: number | null | undefined): v is number {
  return isFiniteNum(v) && v > 0;
}

export function buildRecommendedPreviewPayload(
  dossier: TriageDossierResponse,
  presetOverride?: Pick<
    AstroDraftPresetOverride,
    "open_spread_pct" | "close_spread_pct" | "disable_close" | "strategy_intent" | "step_open_tiers"
  > | null
): { payload: AstroDraftPreviewRequest | null; error: string | null } {
  const rec = dossier.astro_context?.recommended_params;
  if (!rec) {
    return { payload: null, error: "缺少推荐建卡参数" };
  }
  if (rec.can_create_paused !== true) {
    return {
      payload: null,
      error: rec.warnings?.join("；") || "当前路线不支持半自动建暂停卡"
    };
  }
  const pairName = (rec.pair_name ?? "").trim().toUpperCase();
  const openSpreadPct = presetOverride ? presetOverride.open_spread_pct : rec.open_spread_pct;
  const closeSpreadPct = presetOverride ? presetOverride.close_spread_pct : rec.close_spread_pct;
  const disableClose = (presetOverride ? presetOverride.disable_close : rec.disable_close) || openSpreadPct < 0;
  const strategyIntent: TriageStrategyIntent = presetOverride
    ? presetOverride.strategy_intent
    : openSpreadPct < 0
      ? "REVERSE_FUNDING_CAPTURE"
      : rec.strategy_intent;
  const stepTiers = presetOverride?.step_open_tiers && presetOverride.step_open_tiers.length >= 2
    ? presetOverride.step_open_tiers
    : undefined;

  if (!pairName) return { payload: null, error: "卡片名为空" };
  if (!isFiniteNum(openSpreadPct) || !isFiniteNum(closeSpreadPct)) {
    return { payload: null, error: "开平仓价差数值缺失或非法" };
  }
  if (openSpreadPct <= closeSpreadPct) {
    return { payload: null, error: "开仓价差必须严格大于清仓价差" };
  }
  if (!isPositiveFinite(rec.max_trade_usdt) || !isPositiveFinite(rec.min_notional) || !isPositiveFinite(rec.max_notional)) {
    return { payload: null, error: "仓位额度参数必须为正数" };
  }
  if (rec.min_notional > rec.max_notional) {
    return { payload: null, error: "单笔最小额不能大于单笔最大额" };
  }
  if (rec.max_notional > rec.max_trade_usdt) {
    return { payload: null, error: "单笔最大额不能大于总仓位上限" };
  }
  if (!isPositiveFinite(rec.leverage)) {
    return { payload: null, error: "杠杆倍数必须为正数" };
  }

  const route = dossier.route;
  const buyMt = route.buy_market_type === "spot" || route.buy_market_type === "future"
    ? route.buy_market_type
    : undefined;
  const sellMt = route.sell_market_type === "spot" || route.sell_market_type === "future"
    ? route.sell_market_type
    : undefined;

  return {
    error: null,
    payload: {
      symbol: route.symbol,
      pair_type: rec.pair_type,
      pair_name: pairName,
      buy_exchange: route.buy_exchange,
      sell_exchange: route.sell_exchange,
      card_variant: rec.card_variant,
      open_spread_pct: openSpreadPct,
      close_spread_pct: closeSpreadPct,
      max_trade_usdt: rec.max_trade_usdt,
      min_notional: rec.min_notional,
      max_notional: rec.max_notional,
      leverage: rec.leverage,
      disable_close: disableClose,
      strategy_intent: strategyIntent,
      buy_raw_symbol: route.buy_raw_symbol,
      sell_raw_symbol: route.sell_raw_symbol,
      buy_market_type: buyMt,
      sell_market_type: sellMt,
      buy_hl_dex: route.buy_hl_dex,
      sell_hl_dex: route.sell_hl_dex,
      regression_value: rec.pair_type === "FR" ? (rec.regression_value || "1") : undefined,
      rate_multiply: rec.pair_type === "FR" ? "1" : undefined,
      signal_id: dossier.signal_id,
      deadline_ms: null,
      step_open_tiers: stepTiers
    }
  };
}

export function extractQuickCreateSoftSummary(args: {
  draft: AstroDraftRecord;
  submittedOpenSpreadPct: number;
  presetOverride?: Pick<AstroDraftPresetOverride, "negative_ticket_warning" | "step_open_tiers"> | null;
}): string[] {
  const { draft, submittedOpenSpreadPct, presetOverride } = args;
  const items: string[] = [];
  const pushUnique = (text: string) => {
    const clean = text.trim();
    if (!clean) return;
    const truncated = clean.length > 56 ? `${clean.slice(0, 55)}…` : clean;
    if (!items.includes(truncated)) items.push(truncated);
  };

  const draftOpenPct = Number(draft.open_spread_pct);
  const isNegOpen = submittedOpenSpreadPct < 0 || (Number.isFinite(draftOpenPct) && draftOpenPct < 0);
  if (isNegOpen && draft.authoritative_pair?.disableClose === true) {
    pushUnique("开仓为负已禁清");
  }
  if (presetOverride?.step_open_tiers && presetOverride.step_open_tiers.length >= 2) {
    pushUnique(`${presetOverride.step_open_tiers.length}档 stepOpen`);
  }
  if (presetOverride?.negative_ticket_warning && !isNegOpen) {
    pushUnique("负门票已禁清");
  }
  if (Array.isArray(draft.warnings)) {
    for (const w of draft.warnings) {
      if (typeof w === "string" && w.trim()) {
        pushUnique(w);
      }
      if (items.length >= 4) break;
    }
  }
  return items.slice(0, 4);
}

// ---------------------------------------------------------------------------
// 跨入口共享的响应式并发防连点幂等锁与 unknown Fail-Closed 锁（与 AstroDraftDrawer 共用）
// ---------------------------------------------------------------------------
type RouteLockState = "in_flight" | "unknown";
const routeLocks = new Map<string, RouteLockState>();
const routeLockListeners = new Set<() => void>();
let routeLockVersion = 0;

function notifyRouteLocks(): void {
  routeLockVersion += 1;
  routeLockListeners.forEach((fn) => fn());
}

export function subscribeRouteLocks(listener: () => void): () => void {
  routeLockListeners.add(listener);
  return () => {
    routeLockListeners.delete(listener);
  };
}

export function getRouteLockVersion(): number {
  return routeLockVersion;
}

export function isRouteInFlight(routeKey: string): boolean {
  return Boolean(routeKey) && routeLocks.get(routeKey) === "in_flight";
}

export function isRouteLockedUnknown(routeKey: string): boolean {
  return Boolean(routeKey) && routeLocks.get(routeKey) === "unknown";
}

export function acquireRouteInFlight(routeKey: string): boolean {
  if (!routeKey) return true;
  if (routeLocks.has(routeKey)) return false;
  routeLocks.set(routeKey, "in_flight");
  notifyRouteLocks();
  return true;
}

export function releaseRouteInFlight(routeKey: string): void {
  if (!routeKey) return;
  if (routeLocks.get(routeKey) === "in_flight") {
    routeLocks.delete(routeKey);
    notifyRouteLocks();
  }
}

export function markRouteUnknown(routeKey: string): void {
  if (!routeKey) return;
  if (routeLocks.get(routeKey) === "unknown") return;
  routeLocks.set(routeKey, "unknown");
  notifyRouteLocks();
}

export function resetQuickCreateLocksForTest(): void {
  routeLocks.clear();
  notifyRouteLocks();
}

function initialLockKeyForQuery(query: TriageDossierQuery): string {
  if (query.symbol && query.buy_exchange && query.sell_exchange) {
    return buildCanonicalRouteKey(query);
  }
  if (query.signal_id) return `signal:${query.signal_id}`;
  if (query.draft_id) return `draft:${query.draft_id}`;
  return "";
}

function isUncertainWriteError(err: unknown): boolean {
  if (err instanceof TriageApiError && err.status === 410) return false;
  if (!(err instanceof TriageApiError)) return true;
  if (err.status >= 500) return true;
  if (err.status === 409 && /unknown|未明|盲重试/i.test(err.message)) return true;
  return false;
}

export function buildAstroCardsUrl(cardId?: string | null): string {
  const origin = typeof window !== "undefined" ? window.location.origin : "http://localhost";
  const url = new URL("/", origin);
  url.searchParams.set("page", "astro-cards");
  if (cardId) url.searchParams.set("card_id", cardId);
  return `${url.pathname}${url.search}`;
}

export function navigateToAstroCards(
  cardId?: string | null,
  options?: { onOpenExternal?: (destination: string) => void }
): void {
  const destination = buildAstroCardsUrl(cardId);
  if (options?.onOpenExternal) {
    options.onOpenExternal(destination);
    return;
  }
  if (typeof window === "undefined") return;
  window.history.pushState({}, "", destination);
  window.dispatchEvent(new Event("taoli1:navigate"));
}

export type QuickCreateOutcome =
  | {
      status: "created";
      routeKey: string;
      cardId: string | null;
      pairName: string;
      pairType: string;
      buyEx: string;
      sellEx: string;
      softSummary: string[];
      confirmResp: AstroDraftConfirmResponse;
      dossier: TriageDossierResponse;
      draft: AstroDraftRecord;
    }
  | {
      status: "update_existing_paused";
      routeKey: string;
      existingCardId: string | null;
      pairName: string;
      reason: string;
      blockers: string[];
      dossier: TriageDossierResponse;
      draft: AstroDraftRecord;
      presetOverride?: AstroDraftPresetOverride | null;
    }
  | {
      status: "blocked_active_or_holding";
      routeKey: string;
      existingCardId: string | null;
      existingCardName: string | null;
      message: string;
      dossier: TriageDossierResponse;
    }
  | {
      status: "needs_drawer";
      routeKey: string;
      reason: string;
      blockers: string[];
      dossier: TriageDossierResponse;
      draft?: AstroDraftRecord | null;
      presetOverride?: AstroDraftPresetOverride | null;
    }
  | {
      status: "route_drift";
      routeKey: string;
      expectedText: string;
      gotText: string;
      message: string;
    }
  | {
      status: "dry_run_only";
      routeKey: string;
      message: string;
      dossier: TriageDossierResponse;
    }
  | {
      status: "status_unknown";
      routeKey: string;
      message: string;
      dossier: TriageDossierResponse;
    }
  | {
      status: "unknown_locked";
      routeKey: string;
      message: string;
      dossier?: TriageDossierResponse | null;
      draft?: AstroDraftRecord | null;
    }
  | {
      status: "locked_in_flight";
      routeKey: string;
    }
  | {
      status: "aborted";
      routeKey: string;
    }
  | {
      status: "error";
      routeKey: string;
      message: string;
      dossier?: TriageDossierResponse | null;
      draft?: AstroDraftRecord | null;
    };

export interface QuickCreateOptions {
  signal?: AbortSignal;
  /** 可选：根据最新拉回的 dossier 构造预设覆写（例如结构埋伏池剧本 A/B 与 3 档 stepOpen） */
  buildPresetOverride?: (dossier: TriageDossierResponse) => AstroDraftPresetOverride | null;
  /** 内部测试/高级用途：显式传入已构造的 presetOverride */
  presetOverride?: AstroDraftPresetOverride | null;
}

const UNKNOWN_LOCK_MSG = "提交结果未明，请先去卡片配置核对，切勿盲目连点重提";

/**
 * 全站 Web 统一「一键直建暂停卡」串行编排（零后端改动、零放宽后端硬锁）：
 * 1) getTriageDossier（保留 #T074 路线一致性校验）
 * 2) getAstroStatus（Fail-Closed，dry_run_only=true 或未知一律刹停）
 * 3) previewWebAstroDraft（强制 status=false, disableOpen=true，负开仓价差强制 disable_close=true）
 * 4) 硬阻断/冲突判定（UPDATE_PAUSED_EMPTY 不覆盖；软提醒/负价差自动禁清放行）
 * 5) confirmWebAstroDraft(..., expected_action="CREATE_PAUSED")
 */
export async function quickCreatePausedCard(
  query: TriageDossierQuery,
  options: QuickCreateOptions = {}
): Promise<QuickCreateOutcome> {
  const initialKey = initialLockKeyForQuery(query);
  const acquiredKeys: string[] = [];
  let enterUnknown = false;

  if (initialKey) {
    const existing = routeLocks.get(initialKey);
    if (existing === "unknown") {
      return { status: "unknown_locked", routeKey: initialKey, message: UNKNOWN_LOCK_MSG };
    }
    if (existing === "in_flight") {
      return { status: "locked_in_flight", routeKey: initialKey };
    }
    acquireRouteInFlight(initialKey);
    acquiredKeys.push(initialKey);
  }

  let activeRouteKey = initialKey;

  try {
    // Step 1: 拉取研判档案并严格执行 #T074 路线一致性校验
    let dossier: TriageDossierResponse;
    try {
      dossier = await getTriageDossier(query, options.signal);
    } catch (err) {
      if (options.signal?.aborted) {
        return { status: "aborted", routeKey: activeRouteKey };
      }
      return {
        status: "error",
        routeKey: activeRouteKey,
        message: err instanceof Error ? `拉取建卡参数失败：${err.message}` : "拉取建卡参数失败"
      };
    }

    if (options.signal?.aborted) {
      return { status: "aborted", routeKey: activeRouteKey };
    }

    if (!doesDossierRouteMatchQuery(query, dossier.route)) {
      const expectedText = `${formatDossierLegLabel(query.buy_exchange, query.buy_market_type, query.buy_hl_dex, query.buy_raw_symbol)}→${formatDossierLegLabel(query.sell_exchange, query.sell_market_type, query.sell_hl_dex, query.sell_raw_symbol)}`;
      const gotText = `${formatDossierLegLabel(dossier.route?.buy_exchange, dossier.route?.buy_market_type, dossier.route?.buy_hl_dex, dossier.route?.buy_raw_symbol)}→${formatDossierLegLabel(dossier.route?.sell_exchange, dossier.route?.sell_market_type, dossier.route?.sell_hl_dex, dossier.route?.sell_raw_symbol)}`;
      return {
        status: "route_drift",
        routeKey: activeRouteKey,
        expectedText,
        gotText,
        message: `建卡路线校验失败：期望 ${expectedText}，实际返回 ${gotText}，已拦截以防误建卡`
      };
    }

    const canonicalKey = getRouteKeyFromDossier(dossier);
    if (canonicalKey && canonicalKey !== initialKey) {
      const existingCanon = routeLocks.get(canonicalKey);
      if (existingCanon === "unknown") {
        return { status: "unknown_locked", routeKey: canonicalKey, message: UNKNOWN_LOCK_MSG, dossier };
      }
      if (existingCanon === "in_flight") {
        return { status: "locked_in_flight", routeKey: canonicalKey };
      }
      routeLocks.set(canonicalKey, "in_flight");
      notifyRouteLocks();
      acquiredKeys.push(canonicalKey);
      activeRouteKey = canonicalKey;
    }

    // Step 2: 实时查询 Astro 运行态（Fail-Closed）
    let astroStatus: AstroSdkStatus | null = null;
    try {
      const res = await getAstroStatus();
      astroStatus = res && typeof res.dry_run_only === "boolean" ? res : null;
    } catch {
      astroStatus = null;
    }
    if (options.signal?.aborted) {
      return { status: "aborted", routeKey: activeRouteKey };
    }
    if (astroStatus === null) {
      return {
        status: "status_unknown",
        routeKey: activeRouteKey,
        message: "未能确认服务端 Astro 运行模式（dry_run_only 未知），已按安全策略刹停",
        dossier
      };
    }
    if (astroStatus.dry_run_only === true) {
      return {
        status: "dry_run_only",
        routeKey: activeRouteKey,
        message: "服务端当前处于 ASTRO_DRY_RUN_ONLY=true 模式，仅允许演练校验，已刹停自动建卡",
        dossier
      };
    }

    const presetOverride = options.buildPresetOverride
      ? options.buildPresetOverride(dossier)
      : (options.presetOverride ?? null);

    // 校验推荐参数与 can_create_paused
    const { payload, error: payloadError } = buildRecommendedPreviewPayload(dossier, presetOverride);
    if (!payload) {
      const msg = payloadError || "当前路线不可半自动建暂停卡";
      return {
        status: "needs_drawer",
        routeKey: activeRouteKey,
        reason: msg,
        blockers: [msg],
        dossier,
        draft: null,
        presetOverride
      };
    }

    // Step 3: 权威预览（强制暂停态锁由后端保证，此处再做响应双核）
    let draft: AstroDraftRecord;
    try {
      draft = await previewWebAstroDraft(payload, options.signal);
    } catch (err) {
      if (options.signal?.aborted) {
        return { status: "aborted", routeKey: activeRouteKey };
      }
      if (err instanceof TriageApiError && err.status === 409 && err.detail?.action === "BLOCKED_ACTIVE_OR_HOLDING") {
        return {
          status: "blocked_active_or_holding",
          routeKey: activeRouteKey,
          existingCardId: err.detail.existing_card_id ?? null,
          existingCardName: err.detail.existing_card_name ?? null,
          message: err.message,
          dossier
        };
      }
      return {
        status: "error",
        routeKey: activeRouteKey,
        message: err instanceof Error ? `权威预览失败：${err.message}` : "权威预览失败",
        dossier
      };
    }

    if (options.signal?.aborted) {
      return { status: "aborted", routeKey: activeRouteKey };
    }

    // Step 4: 硬阻断与同路空仓暂停卡冲突判定
    const blockers = evaluateOneClickAutoConfirmBlockers({
      draft,
      submittedPairName: payload.pair_name,
      submittedPairType: payload.pair_type,
      submittedOpenSpreadPct: payload.open_spread_pct,
      hasPreloadedInitialDraft: false,
      requiresManualCloseAck: Boolean(presetOverride?.requires_manual_close_ack),
      effectiveDeadlineMs: null,
      dryRunOnly: false,
      astroStatusUnknown: false
    });

    const isExistingPausedMatch =
      draft.source === "web_session"
      && (
        draft.expected_action === "UPDATE_PAUSED_EMPTY"
        || Boolean(draft.expected_card_id)
        || (Array.isArray(draft.diff) && draft.diff.length > 0)
      );
    const hasSafetyLockViolation =
      draft.authoritative_pair?.status !== false
      || draft.authoritative_pair?.disableOpen !== true;

    if (isExistingPausedMatch && !hasSafetyLockViolation) {
      return {
        status: "update_existing_paused",
        routeKey: activeRouteKey,
        existingCardId: draft.expected_card_id ?? null,
        pairName: draft.pair_name,
        reason: draft.conflict_reason?.trim() || "命中同路线空仓暂停卡，未自动覆盖",
        blockers,
        dossier,
        draft,
        presetOverride
      };
    }

    if (blockers.length > 0) {
      return {
        status: "needs_drawer",
        routeKey: activeRouteKey,
        reason: blockers[0],
        blockers,
        dossier,
        draft,
        presetOverride
      };
    }

    // Step 5: 再次确认未切入 unknown 锁后，执行不可逆真实 confirm
    if (acquiredKeys.some((k) => routeLocks.get(k) === "unknown")) {
      enterUnknown = true;
      return { status: "unknown_locked", routeKey: activeRouteKey, message: UNKNOWN_LOCK_MSG, dossier, draft };
    }

    let confirmResp: AstroDraftConfirmResponse;
    try {
      confirmResp = await confirmWebAstroDraft(draft.draft_id, {
        confirm_pair_name: draft.pair_name,
        expected_action: "CREATE_PAUSED",
        deadline_ms: null,
        no_deadline_confirmed: false,
        force_reload_ack: false,
        force_spot_exit_risk_ack: false,
        dry_run: false
      });
    } catch (err) {
      const msg = err instanceof Error ? err.message : String(err);
      if (isUncertainWriteError(err)) {
        enterUnknown = true;
        for (const k of acquiredKeys) {
          routeLocks.set(k, "unknown");
        }
        notifyRouteLocks();
        return {
          status: "unknown_locked",
          routeKey: activeRouteKey,
          message: msg ? `${UNKNOWN_LOCK_MSG}（${msg}）` : UNKNOWN_LOCK_MSG,
          dossier,
          draft: { ...draft, status: "unknown", result_message: msg || UNKNOWN_LOCK_MSG }
        };
      }
      if (err instanceof TriageApiError && err.status === 409 && err.detail?.action === "BLOCKED_ACTIVE_OR_HOLDING") {
        return {
          status: "blocked_active_or_holding",
          routeKey: activeRouteKey,
          existingCardId: err.detail.existing_card_id ?? null,
          existingCardName: err.detail.existing_card_name ?? null,
          message: msg,
          dossier
        };
      }
      if (
        err instanceof TriageApiError
        && err.status === 422
        && (err.detail?.spot_exit_blocked === true || msg.includes("现货平仓退路受限"))
      ) {
        return {
          status: "needs_drawer",
          routeKey: activeRouteKey,
          reason: msg,
          blockers: [msg],
          dossier,
          draft: { ...draft, spot_exit_blocked: true, spot_exit_block_detail: msg },
          presetOverride
        };
      }
      return {
        status: "error",
        routeKey: activeRouteKey,
        message: msg || "提交暂停卡失败",
        dossier,
        draft
      };
    }

    if (confirmResp.draft?.status === "unknown") {
      enterUnknown = true;
      for (const k of acquiredKeys) {
        routeLocks.set(k, "unknown");
      }
      notifyRouteLocks();
      return {
        status: "unknown_locked",
        routeKey: activeRouteKey,
        message: confirmResp.message || UNKNOWN_LOCK_MSG,
        dossier,
        draft: confirmResp.draft
      };
    }

    if (!confirmResp.ok) {
      return {
        status: "error",
        routeKey: activeRouteKey,
        message: confirmResp.message || "创建暂停卡未成功",
        dossier,
        draft: confirmResp.draft ?? draft
      };
    }

    const softSummary = extractQuickCreateSoftSummary({
      draft: confirmResp.draft ?? draft,
      submittedOpenSpreadPct: payload.open_spread_pct,
      presetOverride
    });

    return {
      status: "created",
      routeKey: activeRouteKey,
      cardId: confirmResp.card_id ?? confirmResp.draft?.expected_card_id ?? null,
      pairName: confirmResp.pair_name ?? confirmResp.draft?.pair_name ?? draft.pair_name,
      pairType: confirmResp.pair_type ?? confirmResp.draft?.pair_type ?? draft.pair_type,
      buyEx: confirmResp.buy_ex ?? String(draft.authoritative_pair?.buyEx ?? dossier.route.buy_exchange),
      sellEx: confirmResp.sell_ex ?? String(draft.authoritative_pair?.sellEx ?? dossier.route.sell_exchange),
      softSummary,
      confirmResp,
      dossier,
      draft: confirmResp.draft ?? draft
    };
  } finally {
    if (!enterUnknown) {
      let changed = false;
      for (const k of acquiredKeys) {
        if (routeLocks.get(k) === "in_flight") {
          routeLocks.delete(k);
          changed = true;
        }
      }
      if (changed) notifyRouteLocks();
    }
  }
}

export interface NotifyQuickCreateOptions {
  stealthMode?: boolean;
  onOpenCard?: (cardId: string | null) => void;
  onExpandDrawer?: (
    dossier: TriageDossierResponse,
    draft: AstroDraftRecord | null,
    brakeReasons: string[],
    presetOverride?: AstroDraftPresetOverride | null
  ) => void;
}

/**
 * 统一展示轻量紧凑、适配 360px 独立小窗且兼容素色低调模式的非阻塞回执通知。
 */
export function notifyQuickCreateOutcome(
  outcome: QuickCreateOutcome,
  options: NotifyQuickCreateOptions = {}
): void {
  const stealth = Boolean(options.stealthMode);
  const className = stealth ? "triage-quick-create-notice is-stealth" : "triage-quick-create-notice";
  const openCard = (cid: string | null) => {
    if (options.onOpenCard) {
      options.onOpenCard(cid);
    } else {
      navigateToAstroCards(cid);
    }
  };
  const h = React.createElement;

  switch (outcome.status) {
    case "created": {
      const key = `qc-ok-${outcome.cardId || outcome.pairName}-${Date.now()}`;
      const descNodes: React.ReactNode[] = [
        h(
          "div",
          { key: "route", className: "triage-qc-notice-line" },
          `${outcome.buyEx} → ${outcome.sellEx}${outcome.cardId ? ` · ID: ${outcome.cardId}` : ""}`
        )
      ];
      if (outcome.softSummary.length > 0) {
        descNodes.push(
          h(
            "div",
            { key: "soft", className: "triage-qc-notice-sub" },
            `提醒：${outcome.softSummary.join(" · ")}`
          )
        );
      }
      descNodes.push(
        h(
          "div",
          { key: "act", className: "triage-qc-notice-actions" },
          h(
            Button,
            {
              size: "small",
              type: "primary",
              onClick: () => {
                notification.destroy(key);
                openCard(outcome.cardId);
              }
            },
            "去卡片配置改参数 ↗"
          )
        )
      );
      notification.success({
        key,
        className,
        placement: "topRight",
        duration: 8,
        message: `已建暂停卡 ${outcome.pairName}`,
        description: h("div", { className: "triage-qc-notice-body" }, descNodes)
      });
      return;
    }

    case "update_existing_paused": {
      const key = `qc-upd-${outcome.existingCardId || outcome.pairName}`;
      const idLabel = outcome.existingCardId ? `（ID: ${outcome.existingCardId}）` : "";
      notification.warning({
        key,
        className,
        placement: "topRight",
        duration: 0,
        message: `已有同路线空仓暂停卡${idLabel}`,
        description: h(
          "div",
          { className: "triage-qc-notice-body" },
          h(
            "div",
            { className: "triage-qc-notice-line" },
            `${outcome.pairName} · 未静默覆盖现存参数`
          ),
          h(
            "div",
            { className: "triage-qc-notice-actions" },
            h(
              Button,
              {
                size: "small",
                onClick: () => {
                  notification.destroy(key);
                  openCard(outcome.existingCardId);
                }
              },
              "去卡片配置查看 ↗"
            ),
            options.onExpandDrawer
              ? h(
                  Button,
                  {
                    size: "small",
                    type: "primary",
                    onClick: () => {
                      notification.destroy(key);
                      options.onExpandDrawer?.(
                        outcome.dossier,
                        outcome.draft,
                        outcome.blockers,
                        outcome.presetOverride ?? null
                      );
                    }
                  },
                  "展开抽屉覆盖更新"
                )
              : null
          )
        )
      });
      return;
    }

    case "blocked_active_or_holding": {
      const key = `qc-blk-${outcome.existingCardId || outcome.routeKey}`;
      const idTxt = outcome.existingCardId ? `（ID: ${outcome.existingCardId}）` : "";
      notification.error({
        key,
        className,
        placement: "topRight",
        duration: 10,
        message: `已拦截：存在运行/持仓卡${idTxt}`,
        description: h(
          "div",
          { className: "triage-qc-notice-body" },
          h("div", { className: "triage-qc-notice-line" }, outcome.message),
          outcome.existingCardId
            ? h(
                "div",
                { className: "triage-qc-notice-actions" },
                h(
                  Button,
                  {
                    size: "small",
                    onClick: () => {
                      notification.destroy(key);
                      openCard(outcome.existingCardId);
                    }
                  },
                  "去查看 ↗"
                )
              )
            : null
        )
      });
      return;
    }

    case "needs_drawer": {
      if (options.onExpandDrawer) {
        options.onExpandDrawer(
          outcome.dossier,
          outcome.draft ?? null,
          outcome.blockers,
          outcome.presetOverride ?? null
        );
      }
      const key = `qc-nd-${outcome.routeKey}`;
      notification.warning({
        key,
        className,
        placement: "topRight",
        duration: 6,
        message: "已刹停，需人工确认后建卡",
        description: h("div", { className: "triage-qc-notice-line" }, outcome.reason)
      });
      return;
    }

    case "unknown_locked": {
      const key = `qc-unk-${outcome.routeKey}`;
      notification.error({
        key,
        className,
        placement: "topRight",
        duration: 0,
        message: "提交结果未明，已锁死防重发",
        description: h(
          "div",
          { className: "triage-qc-notice-body" },
          h("div", { className: "triage-qc-notice-line" }, outcome.message),
          h(
            "div",
            { className: "triage-qc-notice-actions" },
            h(
              Button,
              {
                size: "small",
                danger: !stealth,
                onClick: () => {
                  notification.destroy(key);
                  openCard(null);
                }
              },
              "去卡片配置核对 ↗"
            )
          )
        )
      });
      return;
    }

    case "dry_run_only":
    case "status_unknown": {
      notification.warning({
        key: `qc-st-${outcome.routeKey}`,
        className,
        placement: "topRight",
        duration: 8,
        message: outcome.status === "dry_run_only" ? "服务端处于演练模式" : "Astro 状态未知，已刹停",
        description: h("div", { className: "triage-qc-notice-line" }, outcome.message)
      });
      return;
    }

    case "route_drift":
    case "error": {
      notification.error({
        key: `qc-err-${outcome.routeKey || Date.now()}`,
        className,
        placement: "topRight",
        duration: 8,
        message: outcome.status === "route_drift" ? "建卡路线校验失败" : "一键建卡失败",
        description: h("div", { className: "triage-qc-notice-line" }, outcome.message)
      });
      return;
    }

    case "locked_in_flight":
    case "aborted":
      return;
  }
}
