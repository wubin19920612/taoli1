import {
  AlertOutlined,
  AudioMutedOutlined,
  BellOutlined,
  CaretDownOutlined,
  CaretRightOutlined,
  CheckCircleOutlined,
  CheckOutlined,
  ClockCircleOutlined,
  DownOutlined,
  ExclamationCircleOutlined,
  ExportOutlined,
  EyeInvisibleOutlined,
  EyeOutlined,
  HistoryOutlined,
  LineChartOutlined,
  PlusOutlined,
  PushpinFilled,
  PushpinOutlined,
  QuestionCircleOutlined,
  RadarChartOutlined,
  ReloadOutlined,
  SafetyCertificateOutlined,
  StopOutlined,
  SyncOutlined,
  WarningOutlined
} from "@ant-design/icons";
import {
  Alert,
  Badge,
  Button,
  Card,
  Drawer,
  Dropdown,
  Empty,
  Input,
  Modal,
  Popover,
  Segmented,
  Select,
  Space,
  Spin,
  Switch,
  Table,
  Tag,
  Tooltip,
  Typography,
  message
} from "antd";
import type { MenuProps } from "antd";
import type { ColumnsType } from "antd/es/table";
import { useCallback, useEffect, useMemo, useRef, useState, useSyncExternalStore } from "react";
import {
  createIndexComponentWatchItem,
  deleteIndexComponentWatchItem,
  getIndexComponentAutoWatch,
  listIndexComponentChanges,
  listIndexComponentSnapshots,
  listIndexComponentWatchlist
} from "../api/client";
import {
  clearFinishedAstroDrafts,
  deleteTriageSentinel,
  fetchTriageLiveIndexComponents,
  getAstroDraft,
  getTriageDossier,
  getTriagePricePerformance,
  listAstroDrafts,
  listTriageMutes,
  listTriageSentinels,
  listTriageSignals,
  muteTriageRoute,
  removeTriageMute,
  submitTriageFeedbackLabel,
  toggleTriagePinnedRoute,
  toggleTriageWatchlist,
  updateTriageSentinelRadarSettings,
  upsertTriageSentinel,
  type ArbSentinelItem,
  type ArbSentinelRadarStatus,
  type ArbSentinelUpsertRequest,
  type AstroDraftConfirmResponse,
  type AstroDraftRecord,
  type AstroExistingCardBrief,
  type EventIntelHealth,
  type HuiceV23AddedRow,
  type HuiceV23BlockedRow,
  type HuiceV23MatchedRow,
  type HuiceV23ShadowComparison,
  type TriageAltRoute,
  type TriageDepthTier,
  type TriageDossierQuery,
  type TriageDossierResponse,
  type TriageEquilibriumReverseTarget,
  type TriageFeedbackLabelKind,
  type TriageLiveIndexComponentsResponse,
  type TriageMuteItem,
  type TriageOpenGateLeg,
  type TriagePinnedRoutePayload,
  type TriageRejectReason,
  type TriageSignalItem,
  type TriageSignalRoute,
  type TriageSnapshotOccurrence,
  type TriageSoftDefect,
  type TriageSpotTransferVenue,
  type VenueAnchorEntry
} from "../api/triage";
import { QueueHoldingDock } from "../components/triage/QueueHoldingDock";
import { TriageIndexImpactDrawer } from "../components/triage/TriageIndexImpactDrawer";
import { TriageSnapshotReplayPanel } from "../components/triage/TriageSnapshotReplayPanel";
import { matchesWithAliasGroups } from "../utils/symbolAliases";
import {
  CUSTOM_MUTE_DURATION_PRESETS,
  MAX_CUSTOM_MUTE_HOURS,
  MIN_CUSTOM_MUTE_HOURS,
  exchangeRuleMatches,
  exchangeSymbolMuteVenue,
  formatMuteRemaining,
  formatVenueKey,
  formatVenueShort,
  isExchangeMuteItem,
  isExchangeSymbolMuteItem,
  matchMuteForSpreadRow,
  muteItemKey,
  normalizeMuteSymbolClient,
  parseCustomMuteHours
} from "../utils/triageMutes";
import {
  buildUnifiedActionableEntries,
  getV23SubTrackShortLabel,
  type UnifiedActionableEntry,
  type UnifiedSourceFilter
} from "./triageUnifiedQueue";
import {
  HuiceV23DossierCompareStrip,
  HuiceV23ShadowComparePanel
} from "../components/triage/HuiceV23ShadowComparePanel";
import type {
  IndexComponent,
  IndexComponentAutoWatchStatus,
  IndexComponentChange,
  IndexComponentSnapshot,
  IndexComponentWatchItem
} from "../api/types";
import type {
  WebAstroCard,
  WebAstroCardCommitResponse,
} from "../api/astroCards";
import { AstroCardDetailDrawer } from "../components/astro/AstroCardDetailDrawer";
import { AstroCardEditModal } from "../components/astro/AstroCardEditModal";
import {
  cardConflictBucket,
  formatAstroFunding,
  formatAstroFundingCapDetail,
  formatAstroFundingCapInline,
  formatAstroPremium,
  formatFundingIntervalLabel,
  isNearFundingCap
} from "../components/astro/AstroCardFormatters";
import { AstroCardsTable } from "../components/astro/AstroCardsTable";
import {
  AstroDraftDrawer,
  type AstroDraftPresetOverride
} from "../components/triage/AstroDraftDrawer";
import {
  buildAstroCardsUrl,
  buildCanonicalRouteKey,
  buildDossierRouteIdentityKey,
  getRouteLockVersion,
  isRouteInFlight,
  isRouteLockedUnknown,
  notifyQuickCreateOutcome,
  quickCreatePausedCard,
  subscribeRouteLocks
} from "../components/triage/quickCreatePausedCard";
import {
  TriageAmbushPanel,
  type TriageAmbushDraftSelection
} from "../components/triage/TriageAmbushPanel";
import {
  ArbSentinelDrawer,
  normalizeConstituentSourceClient,
  type SentinelLiveConstituentChip
} from "../components/triage/ArbSentinelDrawer";
import {
  buildTriageFundingModel,
  fmtFundingPct,
  TriageEquilibriumCard,
  TriageHeroFundingTable
} from "../components/triage/TriageEquilibriumCard";
import { TriagePriceChangeChart } from "../components/triage/TriagePriceChangeChart";
import { TriageSpreadChart } from "../components/triage/TriageSpreadChart";
import { marketTypeText } from "../constants/marketLabels";
import { astroCardsStore } from "../stores/astroCardsStore";
import { FLOATING_WATCH_NAVIGATE_MESSAGE } from "../utils/floatingWatch";
import { startAdaptivePoll } from "../utils/pageVisibility";
import "./TriagePage.css";

const TRIAGE_DETAIL_HIDDEN_STORAGE_KEY = "taoli1:triage-detail-hidden.v1";
const TRIAGE_STEALTH_MODE_STORAGE_KEY = "taoli1:triage-stealth-mode.v1";

function isDesktopShellHost(): boolean {
  if (typeof window === "undefined") return false;
  return Boolean((window as unknown as { __TAOLI1_DESKTOP__?: boolean }).__TAOLI1_DESKTOP__);
}

function readInitialQueuePinned(): boolean {
  if (typeof window === "undefined") return false;
  return Boolean((window as unknown as { __TAOLI1_QUEUE_ON_TOP__?: boolean }).__TAOLI1_QUEUE_ON_TOP__);
}

function triggerDesktopQueuePinToggle(): void {
  if (typeof window === "undefined") return;
  try {
    // 通过无害自定义协议交由 Rust SourceRole::TriageQueue on_navigation 拦截（始终返回 false，零 IPC 零刷新）
    window.location.assign("taoli1-ui://toggle-triage-queue-top");
  } catch {
    // 忽略测试环境 jsdom 不支持自定义协议导航
  }
}

function fmtChangeCompact(v: number | null | undefined, digits = 1): string {
  if (!isFiniteNum(v)) return "—";
  const rounded = Object.is(Number(v.toFixed(digits)), -0) ? 0 : v;
  return `${rounded >= 0 ? "+" : ""}${rounded.toFixed(digits)}%`;
}

function changeColorOf(v: number | null | undefined): string | undefined {
  if (!isFiniteNum(v)) return undefined;
  if (v > 0.04) return "#10b981";
  if (v < -0.04) return "#ef4444";
  return undefined;
}

function shortVenueForKpi(exchange: string): string {
  const key = exchange.trim().toLowerCase();
  return SENTINEL_COMPACT_EX_SHORT[key] ?? (key ? key.slice(0, 6).toUpperCase() : "买所");
}

function isQueueOnlyModeFromUrl(): boolean {
  if (typeof window === "undefined") return false;
  return new URLSearchParams(window.location.search).get("mode") === "queue";
}

function readBoolStorage(key: string, fallback: boolean): boolean {
  if (typeof window === "undefined") return fallback;
  try {
    const raw = window.localStorage.getItem(key);
    if (raw === "1") return true;
    if (raw === "0") return false;
  } catch {
    // 忽略存储不可用
  }
  return fallback;
}

function writeBoolStorage(key: string, value: boolean): void {
  if (typeof window === "undefined") return;
  try {
    window.localStorage.setItem(key, value ? "1" : "0");
  } catch {
    // 忽略存储不可用
  }
}

function formatStealthSymbol(symbol: string): string {
  const cleaned = symbol.trim().toUpperCase().replace(/[-_/]?(USDT|USDC|USD)$/, "");
  return cleaned || symbol.trim();
}

function formatClockHms(ms: number): string {
  const d = new Date(ms);
  const hh = String(d.getHours()).padStart(2, "0");
  const mm = String(d.getMinutes()).padStart(2, "0");
  const ss = String(d.getSeconds()).padStart(2, "0");
  return `${hh}:${mm}:${ss}`;
}

function isDraftActive(draft: AstroDraftRecord, nowMs: number): boolean {
  if (draft.status === "submitting" || draft.status === "unknown") return true;
  if (draft.status !== "pending") return false;
  if (draft.expired) return false;
  return !(typeof draft.expires_at_ms === "number" && draft.expires_at_ms > 0 && draft.expires_at_ms <= nowMs);
}

function getEffectiveDraftStatus(draft: AstroDraftRecord, nowMs: number): string {
  if (draft.status === "pending" && !isDraftActive(draft, nowMs)) return "expired";
  return draft.status;
}

function getDraftStatusTagColor(status: string): string {
  if (status === "confirmed") return "green";
  if (status === "unknown") return "red";
  if (status === "submitting") return "processing";
  if (status === "failed") return "orange";
  if (status === "expired") return "default";
  return "blue";
}

function buildFullTriageUrlForQuery(q: TriageDossierQuery | null): string {
  const url = new URL("/", window.location.origin);
  url.searchParams.set("page", "triage");
  if (!q) return `${url.pathname}${url.search}`;
  if (q.signal_id) url.searchParams.set("signal_id", q.signal_id);
  if (q.draft_id) url.searchParams.set("draft_id", q.draft_id);
  if (q.symbol) url.searchParams.set("symbol", q.symbol);
  if (q.pair_type) url.searchParams.set("pair_type", q.pair_type);
  if (q.buy_exchange) url.searchParams.set("buy_exchange", q.buy_exchange);
  if (q.buy_market_type) url.searchParams.set("buy_market_type", q.buy_market_type);
  if (q.sell_exchange) url.searchParams.set("sell_exchange", q.sell_exchange);
  if (q.sell_market_type) url.searchParams.set("sell_market_type", q.sell_market_type);
  if (q.buy_raw_symbol) url.searchParams.set("buy_raw_symbol", q.buy_raw_symbol);
  if (q.sell_raw_symbol) url.searchParams.set("sell_raw_symbol", q.sell_raw_symbol);
  if (q.buy_hl_dex) url.searchParams.set("buy_hl_dex", q.buy_hl_dex);
  if (q.sell_hl_dex) url.searchParams.set("sell_hl_dex", q.sell_hl_dex);
  if (q.strategy_type) url.searchParams.set("strategy_type", q.strategy_type);
  if (q.trigger_mode) url.searchParams.set("trigger_mode", q.trigger_mode);
  return `${url.pathname}${url.search}`;
}

function openFullTriageFromQueue(destination: string): void {
  if (typeof window === "undefined") return;
  try {
    if (window.opener && !window.opener.closed) {
      window.opener.postMessage(
        { type: FLOATING_WATCH_NAVIGATE_MESSAGE, destination },
        window.location.origin
      );
      window.opener.focus?.();
      return;
    }
  } catch {
    // 跨域或 opener 失效时回退新标签页打开
  }
  window.open(destination, "_blank", "noopener,noreferrer");
}

function popOutTriageQueueWindow(): void {
  if (typeof window === "undefined") return;
  const width = 360;
  const availH = window.screen?.availHeight || 760;
  const availW = window.screen?.availWidth || 1280;
  const height = Math.max(460, Math.min(680, availH - 80));
  const left = Math.max(0, availW - width - 20);
  const top = Math.max(0, Math.min(48, availH - height));
  const popup = window.open(
    "/?page=triage&mode=queue",
    "taoli1_triage_queue",
    `popup=yes,width=${width},height=${height},left=${left},top=${top},resizable=yes,scrollbars=yes`
  );
  if (!popup) {
    const isDesktopShell = Boolean((window as unknown as { __TAOLI1_DESKTOP__?: boolean }).__TAOLI1_DESKTOP__);
    if (!isDesktopShell) {
      message.warning("独立小窗被浏览器拦截，请允许弹窗后重试");
    }
    return;
  }
  popup.focus?.();
}

function isEditableKeyboardTarget(target: EventTarget | null): boolean {
  if (!(target instanceof HTMLElement)) return false;
  const tag = target.tagName;
  if (tag === "INPUT" || tag === "TEXTAREA" || tag === "SELECT") return true;
  if (target.isContentEditable) return true;
  return Boolean(target.closest("[contenteditable='true']"));
}

type QueueTab = "actionable" | "watch" | "v23" | "pinned" | "drafts";
type StrategyFilter = "ALL" | "SPREAD_REVERSION" | "FUNDING_CARRY" | "EVENT_DRIVEN";

const STRATEGY_LABEL: Record<string, string> = {
  SPREAD_REVERSION: "价差脉冲",
  FUNDING_CARRY: "资费套利",
  EVENT_DRIVEN: "事件驱动",
  PINNED_OFFLINE: "暂离队"
};

const STRATEGY_COLOR: Record<string, string> = {
  SPREAD_REVERSION: "orange",
  FUNDING_CARRY: "blue",
  EVENT_DRIVEN: "purple",
  PINNED_OFFLINE: "default"
};

function isOfflinePinnedSignal(sig: TriageSignalItem): boolean {
  return (
    sig.strategy_type === "PINNED_OFFLINE"
    || sig.pinned_source === "offline"
    || sig.signal_id.startsWith("pin:")
  );
}

function getSignalRouteKey(sig: TriageSignalItem): string {
  if (sig.route_key && sig.route_key.trim()) return sig.route_key.trim();
  const r = sig.route;
  return buildCanonicalRouteKey({
    symbol: r?.symbol || sig.symbol,
    buy_exchange: r?.buy_exchange,
    buy_market_type: String(r?.buy_market_type || "future"),
    buy_raw_symbol: r?.buy_raw_symbol,
    buy_hl_dex: r?.buy_hl_dex,
    sell_exchange: r?.sell_exchange,
    sell_market_type: String(r?.sell_market_type || "future"),
    sell_raw_symbol: r?.sell_raw_symbol,
    sell_hl_dex: r?.sell_hl_dex
  });
}

function toPinnedRoutePayload(sig: TriageSignalItem): TriagePinnedRoutePayload {
  const r = sig.route;
  return {
    route_key: getSignalRouteKey(sig),
    symbol: r?.symbol || sig.symbol,
    pair_type: r?.pair_type || sig.pair_type || "FF",
    buy_exchange: r?.buy_exchange || "",
    buy_market_type: String(r?.buy_market_type || "future"),
    buy_raw_symbol: r?.buy_raw_symbol ?? null,
    buy_hl_dex: r?.buy_hl_dex ?? null,
    sell_exchange: r?.sell_exchange || "",
    sell_market_type: String(r?.sell_market_type || "future"),
    sell_raw_symbol: r?.sell_raw_symbol ?? null,
    sell_hl_dex: r?.sell_hl_dex ?? null
  };
}

function resolveSignalBadge(
  strategyType: string,
  triggerMode?: string | null
): { label: string; color: string } {
  if (strategyType === "PINNED_OFFLINE") {
    return { label: "暂离队", color: "default" };
  }
  const tm = String(triggerMode || "").trim().toUpperCase();
  if (tm === "INTERVAL_ACCEL_ARB") {
    return { label: "周期加速", color: "volcano" };
  }
  if (tm === "INTERVAL_REVERT_ARB") {
    return { label: "周期恢复", color: "green" };
  }
  if (tm === "BASIS_FUNDING_CONFLUENCE") {
    return { label: "双正共振", color: "cyan" };
  }
  return {
    label: STRATEGY_LABEL[strategyType] || strategyType,
    color: STRATEGY_COLOR[strategyType] || "default"
  };
}

function readStrMetric(metrics: Record<string, unknown>, key: string): string | null {
  const v = metrics[key];
  return typeof v === "string" && v.trim() ? v.trim() : null;
}

const QUICK_MUTE_EXCHANGES = ["binance", "okx", "bybit", "bitget", "gate", "hyperliquid", "lighter"] as const;
const INDEX_EXCHANGE_ORDER = ["binance", "okx", "bybit", "bitget", "gate"];
const SENTINEL_COMPACT_EX_SHORT: Record<string, string> = {
  binance: "BN",
  bybit: "Bybit",
  okx: "OKX",
  gate: "Gate",
  bitget: "Bitget",
  hyperliquid: "HL"
};

function formatSentinelCompactScope(cfg?: ArbSentinelItem["config"] | null): string | null {
  if (!cfg) return null;
  const exs = cfg.watch_exchanges ?? [];
  const sigs = cfg.watch_signals ?? [];
  const comps = cfg.watch_constituents ?? [];
  if (exs.length === 0 && sigs.length === 0 && comps.length === 0) {
    return null;
  }
  const parts: string[] = [];
  if (exs.length > 0) {
    const labels = exs.map((ex) => SENTINEL_COMPACT_EX_SHORT[ex.toLowerCase()] ?? ex.toUpperCase());
    parts.push(labels.length <= 2 ? labels.join("/") : `${labels.slice(0, 2).join("/")}+${labels.length - 2}`);
  } else {
    parts.push("全所");
  }
  if (sigs.length > 0) {
    parts.push(sigs.length <= 2 ? sigs.join("+") : `${sigs.length}路`);
  } else {
    parts.push("6路");
  }
  if (comps.length > 0 && exs.length <= 1 && sigs.length <= 1) {
    parts.push(`${comps.length}源`);
  }
  return parts.join("·");
}

const DERIV_COMPONENT_SYM_SUFFIX_RE = /[-_/](?:SWAP|PERP|PERPETUAL|FUTURE|FUTURES|UMCBL)$/i;
const DERIV_COMPONENT_EXTRA_KEYS = ["contractType", "contract_type", "marketType", "market_type", "type"] as const;

function isDerivativeComponentClient(c: IndexComponent): boolean {
  if (DERIV_COMPONENT_SYM_SUFFIX_RE.test((c.symbol || "").trim())) {
    return true;
  }
  const extra = c.extra;
  if (extra && typeof extra === "object") {
    for (const k of DERIV_COMPONENT_EXTRA_KEYS) {
      const val = extra[k];
      if (typeof val === "string") {
        const low = val.trim().toLowerCase();
        if (low.includes("future") || low.includes("perp") || low.includes("swap")) {
          return true;
        }
      }
    }
  }
  return false;
}

function extractIndexConstituentsByExchange(
  snapshots: IndexComponentSnapshot[]
): Record<string, SentinelLiveConstituentChip[]> {
  const out: Record<string, SentinelLiveConstituentChip[]> = {};
  for (const snap of snapshots) {
    const ex = snap.exchange.trim().toLowerCase();
    if (!ex || !Array.isArray(snap.components) || snap.components.length === 0) continue;
    const nonNullWeights = snap.components
      .map((c) => c.weight)
      .filter((w): w is number => typeof w === "number" && Number.isFinite(w) && w >= 0);
    const totalRaw = nonNullWeights.reduce((acc, w) => acc + w, 0);
    const scale = totalRaw > 0 && totalRaw <= 1.5 ? 100 : 1;
    const accMap = new Map<string, number | null>();
    for (const c of snap.components) {
      let key = normalizeConstituentSourceClient(c.source || "");
      if (!key) continue;
      if (!key.endsWith("_future") && isDerivativeComponentClient(c)) {
        key = `${key}_future`;
      }
      const w =
        typeof c.weight === "number" && Number.isFinite(c.weight) && c.weight >= 0
          ? c.weight * scale
          : nonNullWeights.length === 0
            ? 100 / snap.components.length
            : 0;
      const prev = accMap.get(key);
      accMap.set(key, (prev ?? 0) + w);
    }
    if (accMap.size > 0) {
      out[ex] = Array.from(accMap.entries())
        .map(([key, weightPct]) => ({
          key,
          weightPct: weightPct !== null ? Math.round(weightPct * 100) / 100 : null
        }))
        .sort((a, b) => (b.weightPct ?? -1) - (a.weightPct ?? -1) || a.key.localeCompare(b.key));
    }
  }
  return out;
}

const TRANSFER_EXCHANGE_LABEL: Record<string, string> = {
  binance: "BN",
  okx: "OKX",
  bybit: "Bybit",
  bitget: "Bitget",
  gate: "Gate"
};
const TRANSFER_NOTICE_RE =
  /(?:deposit|withdraw|充币|提币|充提|充值|提现).*(?:suspend|pause|halt|close|disable|maint|暂停|关闭|停止|维护)|(?:suspend|pause|halt|close|disable|maint|暂停|关闭|停止|维护).*(?:deposit|withdraw|充币|提币|充提|充值|提现)/i;

function formatTransferSideShort(state: string): string {
  if (state === "enabled") return "开";
  if (state === "partial") return "部分";
  if (state === "disabled") return "停";
  return "?";
}

function classifySpotTransferVenue(venue: TriageSpotTransferVenue): {
  tone: "ok" | "suspended" | "partial" | "warn" | "muted";
  text: string;
} {
  if (venue.query_status === "no_spot") {
    return { tone: "muted", text: "未上现货" };
  }
  if (venue.query_status === "needs_key") {
    return { tone: "muted", text: "需只读Key" };
  }
  if (venue.query_status === "auth_error") {
    return { tone: "warn", text: "Key失效" };
  }
  if (venue.query_status === "error") {
    return { tone: "warn", text: "查询降级" };
  }
  const dep = venue.deposit_state;
  const wd = venue.withdraw_state;
  const text = `充${formatTransferSideShort(dep)} · 提${formatTransferSideShort(wd)}`;
  // 与后端 any_suspended 严格对齐：未采集到现货行情的残壳不亮红底 suspended，避免与顶栏绿标左右互搏
  if (!venue.has_spot_market && (dep === "disabled" || wd === "disabled")) {
    return { tone: "muted", text };
  }
  if (dep === "disabled" || wd === "disabled") {
    return { tone: "suspended", text };
  }
  if (dep === "partial" || wd === "partial") {
    return { tone: "partial", text };
  }
  if (dep === "enabled" && wd === "enabled") {
    return { tone: "ok", text };
  }
  return { tone: "muted", text };
}

function formatBoolTransferFlag(val: boolean | null): string {
  if (val === true) return "开";
  if (val === false) return "停";
  return "?";
}

function buildSpotTransferTooltip(venue: TriageSpotTransferVenue, noticeTitle?: string): string {
  const lines: string[] = [];
  const exLabel = TRANSFER_EXCHANGE_LABEL[venue.exchange.toLowerCase()] || venue.exchange.toUpperCase();
  lines.push(`${exLabel} · ${venue.asset}${venue.has_spot_market ? "（已上现货）" : "（未采集到现货行情）"}`);
  if (venue.networks.length > 0) {
    lines.push(`充开 ${venue.enabled_deposit_chains}/${venue.total_chains} 链 · 提开 ${venue.enabled_withdraw_chains}/${venue.total_chains} 链`);
    for (const n of venue.networks.slice(0, 8)) {
      lines.push(`• ${n.network}：充${formatBoolTransferFlag(n.deposit_enabled)} / 提${formatBoolTransferFlag(n.withdraw_enabled)}`);
    }
    if (venue.networks.length > 8) {
      lines.push(`…共 ${venue.networks.length} 条链（可展开逐链明细查看全部）`);
    }
  }
  if (venue.note) {
    lines.push(venue.note);
  }
  if (noticeTitle) {
    lines.push(`近24h公告参考：${noticeTitle}`);
  }
  return lines.join("\n");
}

function isFiniteNum(v: number | null | undefined): v is number {
  return typeof v === "number" && Number.isFinite(v);
}

const SENTINEL_EXPLICIT_K_ALIAS_MAP: Record<string, string> = {
  KPEPE: "PEPE",
  KBONK: "BONK",
  KSHIB: "SHIB",
  KFLOKI: "FLOKI",
  KLUNC: "LUNC",
  KNEIRO: "NEIRO",
  KDOGS: "DOGS"
};

function stripMultiplierBase(usdtSym: string): string {
  const base = usdtSym.endsWith("USDT") ? usdtSym.slice(0, -4) : usdtSym;
  if (base in SENTINEL_EXPLICIT_K_ALIAS_MAP) {
    return SENTINEL_EXPLICIT_K_ALIAS_MAP[base];
  }
  return base.replace(/^(1000000|100000|10000|1000|100|10|1M)(?=[A-Z]{2,})/, "");
}

function normalizeSentinelBaseSymbol(raw: string): string {
  const tail = raw.trim().toUpperCase().split(":").pop() ?? "";
  const compact = tail
    .replace(/[_/]/g, "-")
    .replace(/-USDT-SWAP$/, "")
    .replace(/-USDC-SWAP$/, "")
    .replace(/-SWAP$/, "")
    .replace(/-USDT$/, "")
    .replace(/-USDC$/, "")
    .replace(/-/g, "");
  if (!compact) return "";
  const noQuote =
    compact.endsWith("USDT") && compact.length > 4
      ? compact.slice(0, -4)
      : compact.endsWith("USDC") && compact.length > 4
        ? compact.slice(0, -4)
        : compact;
  return stripMultiplierBase(noQuote);
}

function isSameUnderlyingWatchSymbol(primaryUsdtSym: string, candidateUsdtSym: string): boolean {
  if (!primaryUsdtSym || !candidateUsdtSym) return false;
  if (primaryUsdtSym === candidateUsdtSym) return true;
  const pBase = stripMultiplierBase(primaryUsdtSym);
  const cBase = stripMultiplierBase(candidateUsdtSym);
  return pBase.length > 0 && pBase === cBase;
}

const NON_USDT_QUOTES = ["USDC", "BUSD", "FDUSD", "TUSD", "USDE", "EUR", "USD"] as const;

function normalizeIndexWatchSymbol(raw: string): string {
  const tail = raw.trim().toUpperCase().split(":").pop() ?? "";
  const normalized = tail.replace(/[_/]/g, "-").replace(/-SWAP$/, "").replace(/-/g, "");
  if (!normalized) return "";
  if (normalized.endsWith("USDT")) return normalized;
  if (NON_USDT_QUOTES.some((q) => normalized.length > q.length && normalized.endsWith(q))) {
    return "";
  }
  return `${normalized}USDT`;
}

function fmtSignedPct(v: number | null | undefined, digits = 2): string {
  if (!isFiniteNum(v)) return "—";
  return `${v >= 0 ? "+" : ""}${v.toFixed(digits)}%`;
}

const QUEUE_EXCHANGE_SHORT: Record<string, string> = {
  binance: "BN",
  okx: "OKX",
  bybit: "Bybit",
  bitget: "BG",
  gate: "Gate",
  hyperliquid: "HL",
  aster: "Aster",
  lighter: "Lighter"
};

function formatQueueVenueBadge(
  exchange: string,
  marketType: string,
  hlDex: string | null | undefined,
  showPerpSuffix: boolean
): string {
  const exLow = (exchange || "").trim().toLowerCase();
  const base = QUEUE_EXCHANGE_SHORT[exLow] ?? (exchange || "").trim().toUpperCase();
  const dexLow = (hlDex || "").trim().toLowerCase();
  const dexTag = exLow === "hyperliquid" && dexLow && dexLow !== "main" ? `:${dexLow}` : "";
  const isSpot = (marketType || "").trim().toLowerCase() === "spot";
  const mtSuffix = isSpot ? "现" : showPerpSuffix ? "永" : "";
  return `${base}${dexTag}${mtSuffix}`;
}

function fmtCompactQueueUsd(v: number | null | undefined): string {
  if (!isFiniteNum(v)) return "—";
  if (v >= 1_000_000) return `${(v / 1_000_000).toFixed(1)}M`;
  if (v >= 1000) return `${(v / 1000).toFixed(1)}k`;
  return `${v.toFixed(0)}`;
}

function fmtCompactPremDiff(v: number | null | undefined): string {
  if (!isFiniteNum(v)) return "--";
  if (Math.abs(v) < 0.005) return "0";
  return `${v > 0 ? "+" : ""}${v.toFixed(2)}`;
}

function formatQueueFundingLeg(
  rate: number | null,
  iv: number | null,
  cap: number | null,
  floor: number | null,
  isSpot: boolean,
  stealth: boolean
) {
  if (isSpot) {
    return <span className="triage-2a-muted">--</span>;
  }
  const ivLabel = formatFundingIntervalLabel(iv);
  const ivNum = iv !== null && Number.isFinite(iv) ? Math.round(iv) : null;
  const ivCls = stealth
    ? ivNum === 1
      ? "triage-2a-stealth-mark"
      : "triage-2a-stealth-strong"
    : ivNum === 1
      ? "triage-2a-iv-1h"
      : ivNum === 4
        ? "triage-2a-iv-4h"
        : "triage-2a-iv-8h";
  const capInline = formatAstroFundingCapInline(rate, cap, floor, false);
  const nearCap = isNearFundingCap(rate, cap, floor, false);
  const capCls = nearCap
    ? stealth
      ? "triage-2a-stealth-mark"
      : "triage-2a-cap-hit"
    : "triage-2a-muted";
  return (
    <>
      <span>{formatAstroFunding(rate)}</span>
      <span className="triage-2a-sep">/</span>
      <span className={ivCls}>{ivLabel}</span>
      <span className="triage-2a-sep">/</span>
      <span className={capCls}>{capInline}</span>
    </>
  );
}

function fmtUsd(v: number | null | undefined): string {
  if (!isFiniteNum(v)) return "—";
  if (v >= 1_000_000) return `${(v / 1_000_000).toFixed(1)}M U`;
  if (v >= 1000) return `${(v / 1000).toFixed(1)}k U`;
  return `${v.toFixed(0)} U`;
}

function readNumMetric(metrics: Record<string, unknown>, key: string): number | null {
  const v = metrics[key];
  return typeof v === "number" && Number.isFinite(v) ? v : null;
}

function readAltRoutes(metrics: Record<string, unknown>): TriageAltRoute[] {
  const raw = metrics.alt_routes;
  if (!Array.isArray(raw)) return [];
  return raw.filter(
    (item): item is TriageAltRoute =>
      Boolean(item && typeof item === "object" && "buy_exchange" in item && "sell_exchange" in item)
  );
}

function fmtAgeMs(ms: number | null | undefined): string {
  if (!isFiniteNum(ms)) return "—";
  if (ms < 1000) return `${Math.round(ms)}ms`;
  return `${(ms / 1000).toFixed(1)}s`;
}

function fmtGatePrice(v: number | null | undefined): string {
  if (!isFiniteNum(v)) return "—";
  if (v === 0) return "0";
  const abs = Math.abs(v);
  if (abs >= 1000) return v.toFixed(2);
  if (abs >= 1) return Number(v.toPrecision(6)).toString();
  if (abs >= 1e-6) {
    const decimals = Math.min(8, Math.max(4, Math.ceil(-Math.log10(abs)) + 4));
    return v.toFixed(decimals).replace(/0+$/, "").replace(/\.$/, "");
  }
  return v.toPrecision(5);
}

function formatPairTypePlain(pairType: string): string {
  const pt = pairType.trim().toUpperCase();
  if (pt === "FF" || pt === "FR") return "合约对合约";
  if (pt === "SF") return "现货对合约";
  return pt;
}

function formatComponentSourceName(source: string): string {
  return source
    .split(/[^a-zA-Z0-9]+/)
    .filter(Boolean)
    .map((part) => `${part.charAt(0).toUpperCase()}${part.slice(1)}`)
    .join("");
}

function formatComponentWeight(weight?: number | null): string {
  if (!isFiniteNum(weight)) return "";
  const pct = weight * 100;
  return `${Math.abs(pct - Math.round(pct)) < 0.05 ? Math.round(pct) : pct.toFixed(1)}%`;
}

function formatSnapshotComponentsLine(components: IndexComponent[]): string {
  if (!components.length) return "暂无成分明细";
  const sorted = [...components].sort((a, b) => (b.weight ?? 0) - (a.weight ?? 0));
  return sorted
    .map((c) => {
      const name = formatComponentSourceName(c.source) || c.source;
      const w = formatComponentWeight(c.weight);
      return w ? `${name} ${w}` : name;
    })
    .join(" · ");
}

function formatIndexChangeSummary(change: IndexComponentChange): string {
  const oldMap = new Map(change.old_components.map((c) => [`${c.source}:${c.symbol}`, c]));
  const newMap = new Map(change.new_components.map((c) => [`${c.source}:${c.symbol}`, c]));
  const keys = Array.from(new Set([...oldMap.keys(), ...newMap.keys()]));
  const diffs: Array<{ source: string; oldW: number; newW: number; delta: number }> = [];
  for (const key of keys) {
    const oldC = oldMap.get(key);
    const newC = newMap.get(key);
    const oldW = oldC?.weight ?? 0;
    const newW = newC?.weight ?? 0;
    if (Math.abs(newW - oldW) < 1e-6) continue;
    diffs.push({
      source: formatComponentSourceName((newC ?? oldC)?.source ?? key),
      oldW,
      newW,
      delta: Math.abs(newW - oldW)
    });
  }
  diffs.sort((a, b) => b.delta - a.delta);
  if (diffs.length === 0) {
    const addedCount = change.added_components.length;
    const removedCount = change.removed_components.length;
    if (addedCount || removedCount) {
      return `新增 ${addedCount} 项 / 移除 ${removedCount} 项`;
    }
    return "指数成分列表已更新";
  }
  return diffs
    .slice(0, 3)
    .map((d) => `${d.source} 权重 ${formatComponentWeight(d.oldW) || "0%"} → ${formatComponentWeight(d.newW) || "0%"}`)
    .join("，");
}

function formatRelativeTimePlain(isoText: string): string {
  const ts = Date.parse(isoText);
  if (!Number.isFinite(ts)) return "近期";
  const diffMin = Math.max(0, Math.round((Date.now() - ts) / 60_000));
  if (diffMin < 1) return "刚刚";
  if (diffMin < 60) return `${diffMin} 分钟前`;
  const diffHours = Math.round(diffMin / 60);
  if (diffHours < 48) return `${diffHours} 小时前`;
  const d = new Date(ts);
  return `${String(d.getMonth() + 1).padStart(2, "0")}-${String(d.getDate()).padStart(2, "0")} ${String(d.getHours()).padStart(2, "0")}:${String(d.getMinutes()).padStart(2, "0")}`;
}

const OPEN_GATE_STATE_META: Record<TriageOpenGateLeg["state"], { text: string; color: string }> = {
  available: { text: "可开仓", color: "green" },
  tight: { text: "贴近限价墙", color: "orange" },
  blocked: { text: "禁止开仓", color: "red" },
  unknown: { text: "待核实", color: "default" }
};

function parsePositiveInt(raw: string | null): number | null {
  if (!raw) return null;
  const n = Number(raw);
  return Number.isSafeInteger(n) && n > 0 ? n : null;
}

function readTriageQueryFromUrl(): TriageDossierQuery | null {
  if (typeof window === "undefined") return null;
  const sp = new URLSearchParams(window.location.search);
  const signalId = sp.get("signal_id");
  const draftId = sp.get("draft_id");
  const deadlineMs = parsePositiveInt(sp.get("deadline_ms"));
  const symbol = sp.get("symbol");
  const buyEx = sp.get("buy_exchange");
  const sellEx = sp.get("sell_exchange");
  const routeFields: Partial<TriageDossierQuery> =
    symbol && buyEx && sellEx
      ? {
          symbol,
          pair_type: sp.get("pair_type") || "FF",
          buy_exchange: buyEx,
          buy_market_type: sp.get("buy_market_type") || "future",
          sell_exchange: sellEx,
          sell_market_type: sp.get("sell_market_type") || "future",
          buy_raw_symbol: sp.get("buy_raw_symbol"),
          sell_raw_symbol: sp.get("sell_raw_symbol"),
          buy_hl_dex: sp.get("buy_hl_dex"),
          sell_hl_dex: sp.get("sell_hl_dex"),
          strategy_type: sp.get("strategy_type") || "SPREAD_REVERSION",
          trigger_mode: sp.get("trigger_mode")
        }
      : {};
  if (signalId) return { signal_id: signalId, ...routeFields, deadline_ms: deadlineMs };
  if (draftId) return { draft_id: draftId, deadline_ms: deadlineMs };
  if (symbol && buyEx && sellEx) {
    return {
      ...routeFields,
      deadline_ms: deadlineMs
    };
  }
  return null;
}

function buildSignalDossierQuery(sig: TriageSignalItem): TriageDossierQuery {
  const r = sig.route;
  const offlinePin = isOfflinePinnedSignal(sig);
  const syntheticV23 = sig.signal_id.startsWith("v23:");
  return {
    signal_id: offlinePin || syntheticV23 ? null : sig.signal_id,
    symbol: r?.symbol || sig.symbol,
    pair_type: r?.pair_type || sig.pair_type,
    buy_exchange: r?.buy_exchange,
    buy_market_type: r?.buy_market_type || "future",
    sell_exchange: r?.sell_exchange,
    sell_market_type: r?.sell_market_type || "future",
    buy_raw_symbol: r?.buy_raw_symbol ?? null,
    sell_raw_symbol: r?.sell_raw_symbol ?? null,
    buy_hl_dex: r?.buy_hl_dex ?? null,
    sell_hl_dex: r?.sell_hl_dex ?? null,
    strategy_type: offlinePin ? "SPREAD_REVERSION" : (sig.strategy_type || "SPREAD_REVERSION"),
    trigger_mode: readStrMetric(sig.metrics, "trigger_mode")
  };
}

function queryIdentityKey(q: TriageDossierQuery | null): string {
  if (!q) return "";
  return [
    q.signal_id ?? "",
    q.draft_id ?? "",
    q.symbol ?? "",
    q.pair_type ?? "",
    q.buy_exchange ?? "",
    q.buy_market_type ?? "",
    q.sell_exchange ?? "",
    q.sell_market_type ?? "",
    q.buy_raw_symbol ?? "",
    q.sell_raw_symbol ?? "",
    q.buy_hl_dex ?? "",
    q.sell_hl_dex ?? "",
    q.trigger_mode ?? ""
  ].join("|");
}

function openPairMonitorFromDossier(dossier: TriageDossierResponse): void {
  const url = new URL("/", window.location.origin);
  url.searchParams.set("page", "pair-monitor");
  url.searchParams.set("leg1_exchange", dossier.route.buy_exchange);
  url.searchParams.set("leg1_market_type", dossier.route.buy_market_type);
  url.searchParams.set("leg1_symbol", dossier.route.buy_raw_symbol || dossier.route.symbol);
  if (dossier.route.buy_hl_dex) url.searchParams.set("leg1_dex", dossier.route.buy_hl_dex);
  url.searchParams.set("leg2_exchange", dossier.route.sell_exchange);
  url.searchParams.set("leg2_market_type", dossier.route.sell_market_type);
  url.searchParams.set("leg2_symbol", dossier.route.sell_raw_symbol || dossier.route.symbol);
  if (dossier.route.sell_hl_dex) url.searchParams.set("leg2_dex", dossier.route.sell_hl_dex);
  url.searchParams.set("hours", "4");
  url.searchParams.set("interval_minutes", "5");
  window.history.pushState({}, "", `${url.pathname}${url.search}`);
  window.dispatchEvent(new Event("taoli1:navigate"));
}

function renderEventIntelHealthTag(health: EventIntelHealth | null) {
  if (!health || !health.configured) {
    return <Tag color="default">防雷源：未配置</Tag>;
  }
  const rawAge =
    typeof health.age_seconds === "number"
      ? health.age_seconds
      : typeof health.stale_age_seconds === "number"
        ? health.stale_age_seconds
        : null;
  const isUnavailable = health.available === false;
  if (health.stale || isUnavailable || health.writer_healthy === false) {
    const age = rawAge !== null ? `${Math.round(rawAge)}s` : "未知";
    return (
      <Tooltip title={health.error || health.stale_reason || "Event-Intel 防雷快照超时陈旧，派息敏感标的已自动降级 WATCH"}>
        <Tag color="orange" icon={<WarningOutlined />}>
          防雷源失联 {age}
        </Tag>
      </Tooltip>
    );
  }
  const age = rawAge !== null ? `${Math.round(rawAge)}s` : "实时";
  return (
    <Tag color="green" icon={<CheckCircleOutlined />}>
      Event-Intel 正常 ({age})
    </Tag>
  );
}

type NewSymbolAlertMode = "visual_only" | "visual_sound" | "visual_toast";
type NewSymbolPool = "actionable" | "watch";

interface NewSymbolAlertEntry {
  symbol: string;
  pool: NewSymbolPool;
  openSpreadPct: number | null;
  detectedAtMs: number;
  signalId: string;
}

const NEW_SYMBOL_MODE_STORAGE_KEY = "taoli1:triage-new-symbol-mode.v1";
const HIDE_LEGACY_ONLY_STORAGE_KEY = "taoli1:triage-hide-legacy-only.v1";
const NEW_SYMBOL_COOLDOWN_MS = 10 * 60 * 1000;
const NEW_SYMBOL_HIGHLIGHT_TTL_MS = 120 * 1000;

function readInitialNewSymbolMode(): NewSymbolAlertMode {
  try {
    const raw = window.localStorage.getItem(NEW_SYMBOL_MODE_STORAGE_KEY);
    if (raw === "visual_sound" || raw === "visual_toast" || raw === "visual_only") {
      return raw;
    }
  } catch {
    // ignore storage errors
  }
  return "visual_only";
}

function playGentleChime(): void {
  try {
    const AudioCtx =
      window.AudioContext || (window as unknown as { webkitAudioContext?: typeof AudioContext }).webkitAudioContext;
    if (!AudioCtx) return;
    const ctx = new AudioCtx();
    const osc = ctx.createOscillator();
    const gain = ctx.createGain();
    osc.type = "sine";
    osc.frequency.setValueAtTime(660, ctx.currentTime);
    osc.frequency.exponentialRampToValueAtTime(880, ctx.currentTime + 0.14);
    gain.gain.setValueAtTime(0.06, ctx.currentTime);
    gain.gain.exponentialRampToValueAtTime(0.001, ctx.currentTime + 0.24);
    osc.connect(gain);
    gain.connect(ctx.destination);
    osc.start();
    osc.stop(ctx.currentTime + 0.25);
    osc.onended = () => {
      void ctx.close().catch(() => {});
    };
  } catch {
    // 浏览器音频策略受限或无音频设备时静默跳过
  }
}

export function TriagePage() {
  const [queueOnlyMode, setQueueOnlyMode] = useState<boolean>(isQueueOnlyModeFromUrl);
  const [desktopShell, setDesktopShell] = useState<boolean>(isDesktopShellHost);
  const [queuePinned, setQueuePinned] = useState<boolean>(readInitialQueuePinned);
  const [detailHidden, setDetailHidden] = useState<boolean>(() => readBoolStorage(TRIAGE_DETAIL_HIDDEN_STORAGE_KEY, false));
  const [stealthMode, setStealthMode] = useState<boolean>(() => readBoolStorage(TRIAGE_STEALTH_MODE_STORAGE_KEY, isQueueOnlyModeFromUrl()));
  const [newSymbolMode, setNewSymbolMode] = useState<NewSymbolAlertMode>(readInitialNewSymbolMode);
  const newSymbolModeRef = useRef<NewSymbolAlertMode>(newSymbolMode);
  newSymbolModeRef.current = newSymbolMode;
  const [unackedNewAlerts, setUnackedNewAlerts] = useState<Record<string, NewSymbolAlertEntry>>({});
  const baselineReadyRef = useRef(false);
  const prevPoolSymbolsRef = useRef<{ actionable: Set<string>; watch: Set<string> }>({
    actionable: new Set(),
    watch: new Set()
  });
  const poolLastLeftAtRef = useRef<Map<string, number>>(new Map());
  const originalTitleRef = useRef<string | null>(null);
  const [indexDrawerOpen, setIndexDrawerOpen] = useState(false);
  const [indexLiveResp, setIndexLiveResp] = useState<TriageLiveIndexComponentsResponse | null>(null);
  const [indexLiveLoading, setIndexLiveLoading] = useState(false);
  const [indexLiveError, setIndexLiveError] = useState<string | null>(null);
  const [indexRefreshCooldownSec, setIndexRefreshCooldownSec] = useState(0);
  const indexLiveSeqRef = useRef(0);
  const indexLiveAbortRef = useRef<AbortController | null>(null);
  const hideDetail = queueOnlyMode || detailHidden;
  const [queueTab, setQueueTab] = useState<QueueTab>("actionable");
  const [unifiedSourceFilter, setUnifiedSourceFilter] = useState<UnifiedSourceFilter>("all");
  const [strategyFilter, setStrategyFilter] = useState<StrategyFilter>("ALL");
  const [searchKeyword, setSearchKeyword] = useState("");
  const [hours, setHours] = useState<number>(24);
  const [dossierAutoRefresh, setDossierAutoRefresh] = useState<boolean>(false);

  const [signalsLoading, setSignalsLoading] = useState(false);
  const [signalsError, setSignalsError] = useState<string | null>(null);
  const [intelHealth, setIntelHealth] = useState<EventIntelHealth | null>(null);
  const [huiceShadow, setHuiceShadow] = useState<HuiceV23ShadowComparison | null>(null);
  const [actionable, setActionable] = useState<TriageSignalItem[]>([]);
  const [watchQueue, setWatchQueue] = useState<TriageSignalItem[]>([]);
  const [pinnedQueue, setPinnedQueue] = useState<TriageSignalItem[]>([]);
  const [pinBusyKeys, setPinBusyKeys] = useState<Record<string, boolean>>({});
  const pendingPinOverridesRef = useRef<Map<string, { pinned: boolean; sig: TriageSignalItem }>>(new Map());
  const [watchedSymbols, setWatchedSymbols] = useState<string[]>([]);
  const [feedbackBusyKey, setFeedbackBusyKey] = useState<string | null>(null);
  const [labeledSignals, setLabeledSignals] = useState<Record<string, string>>({});
  const [rejectPopoverKey, setRejectPopoverKey] = useState<string | null>(null);
  const [recentDrafts, setRecentDrafts] = useState<AstroDraftRecord[]>([]);
  const [finishedDraftsExpanded, setFinishedDraftsExpanded] = useState(false);
  const [clearingDrafts, setClearingDrafts] = useState(false);

  const [activeQuery, setActiveQuery] = useState<TriageDossierQuery | null>(() => readTriageQueryFromUrl());
  const [dossier, setDossier] = useState<TriageDossierResponse | null>(null);
  const [dossierLoading, setDossierLoading] = useState(false);
  const [dossierError, setDossierError] = useState<string | null>(null);
  const [selectedDraft, setSelectedDraft] = useState<AstroDraftRecord | null>(null);

  const [drawerOpen, setDrawerOpen] = useState(false);
  const [quickDraftOpen, setQuickDraftOpen] = useState(false);
  const [quickDraftDossier, setQuickDraftDossier] = useState<TriageDossierResponse | null>(null);
  const [quickDraftInitialDraft, setQuickDraftInitialDraft] = useState<AstroDraftRecord | null>(null);
  const [quickDraftBrakeReasons, setQuickDraftBrakeReasons] = useState<string[]>([]);
  const [quickCreateStateByKey, setQuickCreateStateByKey] = useState<Record<string, "creating" | "created" | "unknown">>({});
  const quickCreateTimersRef = useRef<Map<string, ReturnType<typeof setTimeout>>>(new Map());
  const routeLockVersion = useSyncExternalStore(
    subscribeRouteLocks,
    getRouteLockVersion,
    getRouteLockVersion
  );
  const [mutes, setMutes] = useState<TriageMuteItem[]>([]);
  const mutesRef = useRef<TriageMuteItem[]>(mutes);
  mutesRef.current = mutes;
  const [aliasGroups, setAliasGroups] = useState<string[][]>([]);
  const aliasGroupsRef = useRef<string[][]>(aliasGroups);
  aliasGroupsRef.current = aliasGroups;
  const [hideLegacyOnly, setHideLegacyOnly] = useState<boolean>(() => readBoolStorage(HIDE_LEGACY_ONLY_STORAGE_KEY, false));
  const hideLegacyOnlyRef = useRef<boolean>(hideLegacyOnly);
  hideLegacyOnlyRef.current = hideLegacyOnly;
  const [defaultExcludedExchanges, setDefaultExcludedExchanges] = useState<string[]>([]);
  const [mutesDrawerOpen, setMutesDrawerOpen] = useState(false);
  const [snapshotDrawerOpen, setSnapshotDrawerOpen] = useState(false);
  const [queueSnapshotView, setQueueSnapshotView] = useState(false);
  const [ambushDrawerOpen, setAmbushDrawerOpen] = useState(false);
  const [queueAmbushView, setQueueAmbushView] = useState(false);
  const [ambushSummaryCount, setAmbushSummaryCount] = useState(0);
  const [queueCrackOnly, setQueueCrackOnly] = useState(false);
  const [draftPresetOverride, setDraftPresetOverride] = useState<AstroDraftPresetOverride | null>(null);
  const presetNonceRef = useRef(0);
  const spreadChartAnchorRef = useRef<HTMLDivElement | null>(null);
  const [removingMuteKey, setRemovingMuteKey] = useState<string | null>(null);
  const [muteLoading, setMuteLoading] = useState<string | null>(null);
  const [quickExSymExchange, setQuickExSymExchange] = useState<string>("gate");
  const [quickExSymSymbol, setQuickExSymSymbol] = useState<string>("");
  const [customMuteTarget, setCustomMuteTarget] = useState<{
    symbol: string;
    buyVenue?: string;
    sellVenue?: string;
  } | null>(null);
  const [customMuteHoursInput, setCustomMuteHoursInput] = useState<string>("24");
  const [quickSymMuteSymbol, setQuickSymMuteSymbol] = useState<string>("");
  const [quickSymMuteMode, setQuickSymMuteMode] = useState<"24h" | "72h" | "custom" | "permanent">("24h");
  const [quickSymMuteCustomHours, setQuickSymMuteCustomHours] = useState<string>("48");
  const [lastConfirmedCardId, setLastConfirmedCardId] = useState<string | null>(null);
  const [queueNowMs, setQueueNowMs] = useState(() => Date.now());
  const [queueLastUpdatedMs, setQueueLastUpdatedMs] = useState<number | null>(null);

  // 5 大所指数成分一键订阅 + 成分快照/近期变动
  const [indexWatchlist, setIndexWatchlist] = useState<IndexComponentWatchItem[]>([]);
  const [indexAutoWatch, setIndexAutoWatch] = useState<IndexComponentAutoWatchStatus | null>(null);
  const [indexSubBusy, setIndexSubBusy] = useState(false);
  const [indexSnapshots, setIndexSnapshots] = useState<IndexComponentSnapshot[]>([]);
  const [indexChanges, setIndexChanges] = useState<IndexComponentChange[]>([]);
  const [indexCompOpen, setIndexCompOpen] = useState(false);
  const [transferDetailsOpen, setTransferDetailsOpen] = useState(false);
  const [reviewExpanded, setReviewExpanded] = useState(false);

  // 跨所变盘哨兵（Arb Sentinel）状态与控制台 Drawer
  const [sentinels, setSentinels] = useState<ArbSentinelItem[]>([]);
  const [sentinelRadar, setSentinelRadar] = useState<ArbSentinelRadarStatus | null>(null);
  const [sentinelRadarBusy, setSentinelRadarBusy] = useState(false);
  const [sentinelMaxSymbols, setSentinelMaxSymbols] = useState(20);
  const [sentinelNotifierReady, setSentinelNotifierReady] = useState(true);
  const [sentinelDrawerOpen, setSentinelDrawerOpen] = useState(false);
  const [sentinelScopedLaunchSeq, setSentinelScopedLaunchSeq] = useState(0);
  const [sentinelBusySymbol, setSentinelBusySymbol] = useState<string | null>(null);
  const sentinelBusyRef = useRef(false);
  const sentinelRadarBusyRef = useRef(false);
  const sentinelSeqRef = useRef(0);
  const sentinelAbortRef = useRef<AbortController | null>(null);

  const signalsSeqRef = useRef(0);
  const signalsAbortRef = useRef<AbortController | null>(null);
  const signalsInFlightSinceRef = useRef(0);
  const signalsConsecutiveFailRef = useRef(0);
  const hasQueueSnapshotRef = useRef(false);
  const lastDraftsFetchedAtRef = useRef(0);
  const queueTabRef = useRef(queueTab);
  queueTabRef.current = queueTab;
  const dossierSeqRef = useRef(0);
  const dossierAbortRef = useRef<AbortController | null>(null);
  const dossierInFlightRef = useRef(false);
  const lastQueryIdRef = useRef<string>("");
  const activeQueryRef = useRef<TriageDossierQuery | null>(activeQuery);
  activeQueryRef.current = activeQuery;
  const muteOpBusyRef = useRef(false);
  const indexSubBusyRef = useRef(false);
  const indexCompSeqRef = useRef(0);
  const currentWatchSymbolRef = useRef("");
  const existingCardsSectionRef = useRef<HTMLDivElement | null>(null);
  const [mutatedCardsOverlay, setMutatedCardsOverlay] = useState<Record<string, WebAstroCard>>({});
  const [inlineEditCard, setInlineEditCard] = useState<WebAstroCard | null>(null);
  const [inlineEditShowRefParams, setInlineEditShowRefParams] = useState(false);
  const [inlineDetailCardId, setInlineDetailCardId] = useState<string | null>(null);
  const [inlineToggleModalActive, setInlineToggleModalActive] = useState(false);
  const inlineCardModalActive = inlineEditCard !== null || inlineToggleModalActive;

  useEffect(() => {
    setMutatedCardsOverlay({});
  }, [dossier?.generated_at_ms]);

  const loadSignals = useCallback(
    async (opts: { silent?: boolean; skipMutes?: boolean; skipIfInFlight?: boolean; forceDrafts?: boolean } = {}) => {
      // 定时静默轮询若上一批队列请求在 18s 内（高于 15s 请求超时）仍在途，跳过本拍避免边界撞车中止自身
      if (
        opts.skipIfInFlight &&
        signalsInFlightSinceRef.current > 0 &&
        Date.now() - signalsInFlightSinceRef.current < 18_000
      ) {
        return;
      }
    const seq = ++signalsSeqRef.current;
    signalsAbortRef.current?.abort();
    const controller = new AbortController();
    signalsAbortRef.current = controller;
    signalsInFlightSinceRef.current = Date.now();
    if (!opts.silent) setSignalsLoading(true);
    try {
      const shouldSkipDrafts =
        queueOnlyMode &&
        Boolean(opts.silent) &&
        !opts.forceDrafts &&
        queueTabRef.current !== "drafts" &&
        lastDraftsFetchedAtRef.current > 0 &&
        Date.now() - lastDraftsFetchedAtRef.current < 30_000;
      const [sigResp, draftsResp, mutesResp] = await Promise.all([
        listTriageSignals({ active_only: true, include_watch: true, limit: 60 }, controller.signal),
        shouldSkipDrafts
          ? Promise.resolve(null)
          : listAstroDrafts(50, controller.signal, { redirectOnUnauthorized: false }).catch(() => null),
        opts.skipMutes || (queueOnlyMode && opts.silent) ? Promise.resolve(null) : listTriageMutes(controller.signal).catch(() => null)
      ]);
      if (seq !== signalsSeqRef.current) return;
      const overrides = pendingPinOverridesRef.current;
      const applyPinOverride = (items: TriageSignalItem[]) => {
        if (overrides.size === 0) return items;
        return items.map((item) => {
          const ov = overrides.get(getSignalRouteKey(item));
          return ov ? { ...item, pinned: ov.pinned } : item;
        });
      };
      const serverPinned = Array.isArray(sigResp.pinned) ? sigResp.pinned : [];
      let mergedPinned = applyPinOverride(serverPinned).filter((item) => item.pinned !== false);
      if (overrides.size > 0) {
        const seenKeys = new Set(mergedPinned.map((item) => getSignalRouteKey(item)));
        for (const [rk, ov] of overrides.entries()) {
          if (ov.pinned && !seenKeys.has(rk)) {
            mergedPinned = [{ ...ov.sig, pinned: true, route_key: rk }, ...mergedPinned];
          }
        }
      }
      setIntelHealth(sigResp.event_intel_health);
      if (sigResp.huice_v23_shadow !== undefined) {
        setHuiceShadow(sigResp.huice_v23_shadow ?? null);
      }
      setActionable(applyPinOverride(sigResp.actionable));
      setWatchQueue(applyPinOverride(sigResp.watch));
      setPinnedQueue(mergedPinned);
      if (Array.isArray(sigResp.watched_symbols)) {
        setWatchedSymbols(sigResp.watched_symbols);
      }
      if (Array.isArray(sigResp.alias_groups)) {
        setAliasGroups(sigResp.alias_groups);
      }
      const syncedNowMs = Date.now();
      if (draftsResp !== null) {
        lastDraftsFetchedAtRef.current = syncedNowMs;
        setRecentDrafts(draftsResp);
      }
      if (mutesResp && Array.isArray(mutesResp.items)) {
        setMutes(mutesResp.items);
        if (Array.isArray(mutesResp.default_excluded_exchanges)) {
          setDefaultExcludedExchanges(mutesResp.default_excluded_exchanges);
        }
      }
      signalsConsecutiveFailRef.current = 0;
      hasQueueSnapshotRef.current = true;
      setQueueNowMs(syncedNowMs);
      setQueueLastUpdatedMs(syncedNowMs);
      setSignalsError(null);
      if (sigResp.ambush_summary && typeof sigResp.ambush_summary.count === "number") {
        setAmbushSummaryCount(sigResp.ambush_summary.count);
      }

      // #T029 新标的进队检测（首次加载静默建基线 0 误报；待判含 v2.3 新增 S/J + 观察双池按 Symbol；10m 防闪回；观察->待判升级必再提醒）
      // 必须读取实时 ref 而非闭包旧值，防止 skipMutes 或 queueOnly 3s 静默轮询时已静音 v2.3 卡闪回
      const nextActionableMap = new Map<string, TriageSignalItem>();
      const effectiveMutes = mutesResp && Array.isArray(mutesResp.items) ? mutesResp.items : mutesRef.current;
      const effectiveAliases = Array.isArray(sigResp.alias_groups) ? sigResp.alias_groups : aliasGroupsRef.current;
      const hideLegacyNow = hideLegacyOnlyRef.current;
      const shadowMatchedKeys = new Set(
        sigResp.huice_v23_shadow?.enabled
          ? (sigResp.huice_v23_shadow.both_matched ?? []).map((r) => r.route_key)
          : []
      );
      const shadowBlockedKeys = new Set(
        sigResp.huice_v23_shadow?.enabled
          ? (sigResp.huice_v23_shadow.legacy_only_blocked ?? []).map((r) => r.route_key)
          : []
      );
      for (const s of sigResp.actionable) {
        const rk = getSignalRouteKey(s);
        if (hideLegacyNow && sigResp.huice_v23_shadow?.enabled && shadowBlockedKeys.has(rk) && !shadowMatchedKeys.has(rk)) {
          continue;
        }
        const sym = String(s.symbol || "").trim().toUpperCase();
        if (sym && !nextActionableMap.has(sym)) nextActionableMap.set(sym, s);
      }
      if (sigResp.huice_v23_shadow?.enabled) {
        for (const row of sigResp.huice_v23_shadow.v23_only_added ?? []) {
          const tierUp = (row.v23.tier || "").trim().toUpperCase();
          if (tierUp !== "S" && tierUp !== "J") continue;
          const sym = String(row.symbol || "").trim().toUpperCase();
          if (!sym || nextActionableMap.has(sym)) continue;
          const muted = matchMuteForSpreadRow({
            symbol: sym,
            buyExchange: row.route.buy_exchange,
            buyDex: row.route.buy_hl_dex,
            buyRawSymbol: row.route.buy_raw_symbol,
            sellExchange: row.route.sell_exchange,
            sellDex: row.route.sell_hl_dex,
            sellRawSymbol: row.route.sell_raw_symbol,
            mutes: effectiveMutes,
            aliasGroups: effectiveAliases
          });
          if (muted) continue;
          nextActionableMap.set(sym, {
            signal_id: `v23:${row.route_key}`,
            signal_key: row.route_key,
            route_key: row.route_key,
            strategy_type: "SPREAD_REVERSION",
            symbol: row.symbol,
            pair_type: row.pair_type || "FF",
            route: row.route,
            metrics: { open_spread_pct: row.v23.open_spread_pct ?? null },
            red_flags: [],
            score: tierUp === "S" ? 80 : 60,
            expires_at_ms: 0,
            created_at_ms: syncedNowMs
          });
        }
      }
      const nextWatchMap = new Map<string, TriageSignalItem>();
      for (const s of sigResp.watch) {
        const sym = String(s.symbol || "").trim().toUpperCase();
        if (sym && !nextWatchMap.has(sym)) nextWatchMap.set(sym, s);
      }
      const nextActionableSet = new Set(nextActionableMap.keys());
      const nextWatchSet = new Set(nextWatchMap.keys());

      if (!baselineReadyRef.current) {
        baselineReadyRef.current = true;
        prevPoolSymbolsRef.current = { actionable: nextActionableSet, watch: nextWatchSet };
      } else {
        const prev = prevPoolSymbolsRef.current;
        const newlyTriggered: NewSymbolAlertEntry[] = [];
        const processPool = (
          pool: NewSymbolPool,
          prevSet: Set<string>,
          currMap: Map<string, TriageSignalItem>,
          currSet: Set<string>
        ) => {
          for (const oldSym of prevSet) {
            if (!currSet.has(oldSym)) {
              poolLastLeftAtRef.current.set(`${pool}:${oldSym}`, syncedNowMs);
            }
          }
          for (const [sym, sig] of currMap.entries()) {
            if (prevSet.has(sym)) continue;
            const leftAt = poolLastLeftAtRef.current.get(`${pool}:${sym}`);
            if (leftAt !== undefined && syncedNowMs - leftAt < NEW_SYMBOL_COOLDOWN_MS) {
              continue;
            }
            if (pool === "watch") {
              // 待判老币降级落入观察池（或 10 分钟内刚离开待判）不误报「观察来新标的」；观察→待判仍必重提醒
              const actLeftAt = poolLastLeftAtRef.current.get(`actionable:${sym}`);
              if (
                prev.actionable.has(sym) ||
                (actLeftAt !== undefined && syncedNowMs - actLeftAt < NEW_SYMBOL_COOLDOWN_MS)
              ) {
                continue;
              }
            }
            const openRaw = readNumMetric(sig.metrics, "open_spread_pct") ?? readNumMetric(sig.metrics, "executable_open_pct");
            newlyTriggered.push({
              symbol: sym,
              pool,
              openSpreadPct: openRaw,
              detectedAtMs: syncedNowMs,
              signalId: sig.signal_id
            });
          }
        };
        processPool("actionable", prev.actionable, nextActionableMap, nextActionableSet);
        processPool("watch", prev.watch, nextWatchMap, nextWatchSet);
        prevPoolSymbolsRef.current = { actionable: nextActionableSet, watch: nextWatchSet };

        if (newlyTriggered.length > 0) {
          setUnackedNewAlerts((cur) => {
            const next = { ...cur };
            for (const entry of newlyTriggered) {
              const existing = next[entry.symbol];
              // 待判优先级高于观察，观察升级进待判必须再次高亮覆盖
              if (!existing || entry.pool === "actionable" || existing.pool !== "actionable") {
                next[entry.symbol] = entry;
              }
            }
            return next;
          });
          const modeNow = newSymbolModeRef.current;
          const topEntry =
            newlyTriggered.find((e) => e.pool === "actionable") ?? newlyTriggered[0];
          if (modeNow === "visual_sound") {
            playGentleChime();
          } else if (
            modeNow === "visual_toast" &&
            typeof Notification !== "undefined" &&
            Notification.permission === "granted"
          ) {
            try {
              const n = new Notification(
                `${topEntry.pool === "actionable" ? "待判新标的" : "观察新标的"}：${topEntry.symbol}`,
                {
                  body:
                    topEntry.openSpreadPct !== null
                      ? `开仓价差 ${fmtSignedPct(topEntry.openSpreadPct)}`
                      : "点击回到机会队列查看"
                }
              );
              n.onclick = () => {
                window.focus();
                n.close();
              };
            } catch {
              // ignore notification runtime failures
            }
          }
        }
      }

      // 首次打开且 URL 未指定标的时，自动选中队列首条高分信号并附带路线参数防 404
      if (!activeQueryRef.current) {
        const first = sigResp.actionable[0] ?? sigResp.watch[0] ?? serverPinned[0];
        if (first) {
          setActiveQuery(buildSignalDossierQuery(first));
        }
      }
    } catch (err) {
      if (controller.signal.aborted || seq !== signalsSeqRef.current) return;
      signalsConsecutiveFailRef.current += 1;
      const shouldSuppress =
        Boolean(opts.silent) &&
        hasQueueSnapshotRef.current &&
        signalsConsecutiveFailRef.current < 2;
      if (!shouldSuppress) {
        setSignalsError(err instanceof Error ? err.message : String(err));
      }
    } finally {
      if (seq === signalsSeqRef.current) {
        signalsInFlightSinceRef.current = 0;
        setSignalsLoading(false);
      }
    }
  }, [queueOnlyMode]);

  const REJECT_REASON_OPTIONS: Array<{ code: TriageRejectReason; label: string }> = [
    { code: "SLIPPAGE_DEPTH", label: "滑点/深度虚" },
    { code: "FUNDING_FLIP", label: "资费将反" },
    { code: "CAP_RULE_TRAP", label: "封顶/规则坑" },
    { code: "THIN_EDGE", label: "净利太薄" },
    { code: "EXCH_RESTRICTED", label: "交易所受限" }
  ];

  const handleSubmitFeedback = useCallback(
    async (
      sig: TriageSignalItem,
      label: TriageFeedbackLabelKind,
      opts?: { reason?: TriageRejectReason; preferredRouteKey?: string; preferredOver?: string[] }
    ) => {
      const busyKey = `${sig.signal_id}:${label}:${opts?.preferredRouteKey ?? ""}`;
      setFeedbackBusyKey(busyKey);
      setRejectPopoverKey(null);
      try {
        const rawTier = (sig.queue_tier || readStrMetric(sig.metrics, "queue_tier") || "J").toUpperCase();
        const tierNorm = rawTier === "S" || rawTier === "J" || rawTier === "O" ? rawTier : "J";
        const vStar = sig.v_star ?? readNumMetric(sig.metrics, "v_star");
        await submitTriageFeedbackLabel({
          signal_id: sig.signal_id,
          group_key: sig.group_key ?? readStrMetric(sig.metrics, "group_key") ?? undefined,
          wave_id: sig.wave_id ?? readStrMetric(sig.metrics, "wave_id") ?? undefined,
          symbol: sig.symbol,
          tier: tierNorm,
          family: sig.family ?? readStrMetric(sig.metrics, "family") ?? undefined,
          h_star: sig.h_star ?? readStrMetric(sig.metrics, "h_star") ?? undefined,
          v_star: vStar ?? undefined,
          score: sig.score,
          primary_route_key: sig.signal_key,
          label,
          reason: opts?.reason ?? "",
          preferred_route_key: opts?.preferredRouteKey,
          preferred_over: opts?.preferredOver,
          source: "web"
        });
        setLabeledSignals((prev) => ({ ...prev, [sig.signal_id]: label }));
        const zh = label === "APPROVE" ? "已记「会做」" : label === "PREFER" ? "已记「选这条」" : "已记「不做」";
        message.success(`${sig.symbol} ${zh}`);
      } catch (err) {
        message.error(`打标失败：${err instanceof Error ? err.message : String(err)}`);
      } finally {
        setFeedbackBusyKey(null);
      }
    },
    []
  );

  const handleToggleWatch = useCallback(
    async (sig: TriageSignalItem, nextWatched: boolean) => {
      const busyKey = `${sig.signal_id}:watch`;
      setFeedbackBusyKey(busyKey);
      try {
        const resp = await toggleTriageWatchlist(sig.symbol, nextWatched);
        setWatchedSymbols(resp.watched_symbols);
        message.success(nextWatched ? `已关注 ${sig.symbol}（J 层破例推送）` : `已取消关注 ${sig.symbol}`);
      } catch (err) {
        message.error(`关注更新失败：${err instanceof Error ? err.message : String(err)}`);
      } finally {
        setFeedbackBusyKey(null);
      }
    },
    []
  );

  const handleTogglePin = useCallback(
    async (sig: TriageSignalItem, nextPinned: boolean) => {
      const routeKey = getSignalRouteKey(sig);
      if (pinBusyKeys[routeKey]) return;
      const prevPinned = Boolean(sig.pinned);
      const prevInPinnedList = pinnedQueue.find((item) => getSignalRouteKey(item) === routeKey) ?? null;

      pendingPinOverridesRef.current.set(routeKey, { pinned: nextPinned, sig });
      setPinBusyKeys((prev) => ({ ...prev, [routeKey]: true }));

      setActionable((prev) =>
        prev.map((item) => (getSignalRouteKey(item) === routeKey ? { ...item, pinned: nextPinned } : item))
      );
      setWatchQueue((prev) =>
        prev.map((item) => (getSignalRouteKey(item) === routeKey ? { ...item, pinned: nextPinned } : item))
      );
      setPinnedQueue((prev) => {
        if (nextPinned) {
          if (prev.some((item) => getSignalRouteKey(item) === routeKey)) {
            return prev.map((item) => (getSignalRouteKey(item) === routeKey ? { ...item, pinned: true } : item));
          }
          const pinnedSource = queueTab === "watch" ? "watch" : queueTab === "actionable" ? "actionable" : sig.pinned_source;
          return [{ ...sig, pinned: true, route_key: routeKey, pinned_source: pinnedSource, pinned_at_ms: Date.now() }, ...prev];
        }
        return prev.filter((item) => getSignalRouteKey(item) !== routeKey);
      });

      try {
        await toggleTriagePinnedRoute(toPinnedRoutePayload(sig), nextPinned);
        pendingPinOverridesRef.current.delete(routeKey);
        message.success(nextPinned ? `已固定 ${formatStealthSymbol(sig.symbol)}（离队持续 3s 盯盘）` : `已取消固定 ${formatStealthSymbol(sig.symbol)}`);
        void loadSignals({ silent: true, skipMutes: true });
      } catch (err) {
        pendingPinOverridesRef.current.delete(routeKey);
        setActionable((prev) =>
          prev.map((item) => (getSignalRouteKey(item) === routeKey ? { ...item, pinned: prevPinned } : item))
        );
        setWatchQueue((prev) =>
          prev.map((item) => (getSignalRouteKey(item) === routeKey ? { ...item, pinned: prevPinned } : item))
        );
        setPinnedQueue((prev) => {
          if (nextPinned) {
            return prevInPinnedList ? prev : prev.filter((item) => getSignalRouteKey(item) !== routeKey);
          }
          if (prevInPinnedList && !prev.some((item) => getSignalRouteKey(item) === routeKey)) {
            return [prevInPinnedList, ...prev];
          }
          return prev;
        });
        message.error(`固定状态更新失败：${err instanceof Error ? err.message : String(err)}`);
      } finally {
        setPinBusyKeys((prev) => {
          if (!prev[routeKey]) return prev;
          const next = { ...prev };
          delete next[routeKey];
          return next;
        });
      }
    },
    [loadSignals, pinBusyKeys, pinnedQueue, queueTab]
  );

  const loadDossier = useCallback(
    async (
      query: TriageDossierQuery | null,
      opts: { hoursOverride?: number; forceRefresh?: boolean; silent?: boolean } = {}
    ) => {
      if (!query) {
        dossierInFlightRef.current = false;
        setDossier(null);
        setSelectedDraft(null);
        setDossierError(null);
        setDrawerOpen(false);
        return;
      }
      const nextId = queryIdentityKey(query);
      const switchedTarget = nextId !== lastQueryIdRef.current;
      if (opts.silent && !switchedTarget && dossierInFlightRef.current) {
        return;
      }
      lastQueryIdRef.current = nextId;

      const seq = ++dossierSeqRef.current;
      dossierAbortRef.current?.abort();
      const controller = new AbortController();
      dossierAbortRef.current = controller;
      dossierInFlightRef.current = true;
      if (!opts.silent) {
        setDossierLoading(true);
        setDossierError(null);
      }
      if (switchedTarget) {
        // 切换目标信号/草案时立即清空旧研判单并关闭抽屉，彻底杜绝跨标的误操作
        setDossier(null);
        setSelectedDraft(null);
        setDrawerOpen(false);
      }

      try {
        const targetHours = opts.hoursOverride ?? hours;
        const [dosResp, draftResp] = await Promise.all([
          getTriageDossier(
            { ...query, hours: targetHours, force_refresh: opts.forceRefresh },
            controller.signal
          ),
          query.draft_id
            ? getAstroDraft(query.draft_id, query.deadline_ms, controller.signal).catch(() => null)
            : Promise.resolve(null)
        ]);
        if (seq !== dossierSeqRef.current) return;
        setDossier(dosResp);
        setSelectedDraft(draftResp);
        setDossierError(null);
        if (draftResp && draftResp.source === "event_intel_hmac") {
          setDrawerOpen(true);
        }
      } catch (err) {
        if (controller.signal.aborted || seq !== dossierSeqRef.current) return;
        if (!opts.silent) {
          setDossier(null);
          setSelectedDraft(null);
          setDrawerOpen(false);
        }
        setDossierError(err instanceof Error ? err.message : String(err));
      } finally {
        if (seq === dossierSeqRef.current) {
          dossierInFlightRef.current = false;
          if (!opts.silent) setDossierLoading(false);
        }
      }
    },
    [hours]
  );

  // 初始化拉取指数成分手动订阅清单与自动联动状态（纯队列小窗跳过，静默容错）
  useEffect(() => {
    if (queueOnlyMode) return undefined;
    let cancelled = false;
    void Promise.allSettled([listIndexComponentWatchlist(), getIndexComponentAutoWatch()]).then(
      ([manualRes, autoRes]) => {
        if (cancelled) return;
        if (manualRes.status === "fulfilled" && Array.isArray(manualRes.value)) {
          setIndexWatchlist(manualRes.value);
        }
        if (autoRes.status === "fulfilled" && autoRes.value) {
          setIndexAutoWatch(autoRes.value);
        }
      }
    );
    return () => {
      cancelled = true;
    };
  }, [queueOnlyMode]);

  const loadSentinels = useCallback(async () => {
    const seq = ++sentinelSeqRef.current;
    sentinelAbortRef.current?.abort();
    const controller = new AbortController();
    sentinelAbortRef.current = controller;
    try {
      const resp = await listTriageSentinels(controller.signal);
      if (seq !== sentinelSeqRef.current) return;
      if (Array.isArray(resp.items)) {
        setSentinels(resp.items);
      }
      if (typeof resp.max_symbols === "number" && resp.max_symbols > 0) {
        setSentinelMaxSymbols(resp.max_symbols);
      }
      setSentinelNotifierReady(Boolean(resp.notifier_ready));
      if (resp.radar !== undefined) {
        setSentinelRadar(resp.radar);
      }
    } catch {
      // 哨兵状态刷新失败不阻断研判主界面
    }
  }, []);

  useEffect(() => {
    if (queueOnlyMode) return undefined;
    void loadSentinels();
    return () => {
      sentinelAbortRef.current?.abort();
    };
  }, [queueOnlyMode, loadSentinels]);

  // 控制台 Drawer 打开期间按 8s 自适应刷新只读运行态（不影响 Drawer 内未保存表单草稿）
  useEffect(() => {
    if (!sentinelDrawerOpen) return;
    void loadSentinels();
    const stop = startAdaptivePoll(
      () => {
        void loadSentinels();
      },
      { activeMs: 8_000, blurredMs: 25_000, refreshOnVisible: true }
    );
    return () => {
      stop();
    };
  }, [sentinelDrawerOpen, loadSentinels]);

  const currentSentinelSymbol = useMemo(
    () => (dossier?.route.symbol ? normalizeSentinelBaseSymbol(dossier.route.symbol) : ""),
    [dossier?.route.symbol]
  );

  const activeSentinels = useMemo(
    () => sentinels.filter((item) => item.enabled),
    [sentinels]
  );

  const activeCurrentSentinel = useMemo(() => {
    if (!currentSentinelSymbol) return null;
    return (
      activeSentinels.find(
        (item) => normalizeSentinelBaseSymbol(item.symbol) === currentSentinelSymbol
      ) ?? null
    );
  }, [activeSentinels, currentSentinelSymbol]);

  const activeCurrentSentinelScope = useMemo(
    () => formatSentinelCompactScope(activeCurrentSentinel?.config),
    [activeCurrentSentinel]
  );

  const currentIndexConstituentsByExchange = useMemo(
    () => extractIndexConstituentsByExchange(indexSnapshots),
    [indexSnapshots]
  );

  const handleUpsertSentinel = useCallback(async (payload: ArbSentinelUpsertRequest): Promise<boolean> => {
    if (sentinelBusyRef.current) return false;
    sentinelBusyRef.current = true;
    sentinelSeqRef.current += 1;
    sentinelAbortRef.current?.abort();
    const normSym = normalizeSentinelBaseSymbol(payload.symbol) || "__quick__";
    setSentinelBusySymbol(normSym);
    try {
      const resp = await upsertTriageSentinel(payload);
      sentinelSeqRef.current += 1;
      if (Array.isArray(resp.items)) {
        setSentinels(resp.items);
      }
      if (typeof resp.max_symbols === "number" && resp.max_symbols > 0) {
        setSentinelMaxSymbols(resp.max_symbols);
      }
      setSentinelNotifierReady(Boolean(resp.notifier_ready));
      if (resp.radar !== undefined) {
        setSentinelRadar(resp.radar);
      }
      if (payload.reset_baseline) {
        message.success(`已重置 ${resp.item.symbol} 变盘哨兵孤岛基线，正在重新建线`);
      } else if (payload.enabled === false) {
        message.success(`已暂停 ${resp.item.symbol} 变盘哨兵`);
      } else {
        const scopedLabel = formatSentinelCompactScope(resp.item.config);
        message.success(
          scopedLabel
            ? `已更新 ${resp.item.symbol} 定向变盘哨兵（${scopedLabel}），将按所选范围推送 PingDeck`
            : `已开启 ${resp.item.symbol} 跨所变盘哨兵（6 路监控），上线确认卡将推送至 PingDeck`
        );
      }
      return true;
    } catch (err) {
      message.error(err instanceof Error ? err.message : String(err));
      return false;
    } finally {
      sentinelBusyRef.current = false;
      setSentinelBusySymbol(null);
    }
  }, []);

  const handleDeleteSentinel = useCallback(async (symbol: string): Promise<boolean> => {
    if (sentinelBusyRef.current) return false;
    sentinelBusyRef.current = true;
    sentinelSeqRef.current += 1;
    sentinelAbortRef.current?.abort();
    const normSym = normalizeSentinelBaseSymbol(symbol) || symbol;
    setSentinelBusySymbol(normSym);
    try {
      const resp = await deleteTriageSentinel(normSym);
      sentinelSeqRef.current += 1;
      if (Array.isArray(resp.items)) {
        setSentinels(resp.items);
      }
      setSentinelNotifierReady(Boolean(resp.notifier_ready));
      if (resp.radar !== undefined) {
        setSentinelRadar(resp.radar);
      }
      message.success(`已关闭 ${resp.symbol} 跨所变盘哨兵`);
      return true;
    } catch (err) {
      message.error(err instanceof Error ? err.message : String(err));
      return false;
    } finally {
      sentinelBusyRef.current = false;
      setSentinelBusySymbol(null);
    }
  }, []);

  const handleToggleSentinelRadar = useCallback(async (enabled: boolean): Promise<boolean> => {
    if (sentinelRadarBusyRef.current || sentinelBusyRef.current) return false;
    sentinelRadarBusyRef.current = true;
    sentinelSeqRef.current += 1;
    sentinelAbortRef.current?.abort();
    setSentinelRadarBusy(true);
    try {
      const resp = await updateTriageSentinelRadarSettings(enabled);
      sentinelSeqRef.current += 1;
      if (Array.isArray(resp.items)) {
        setSentinels(resp.items);
      }
      if (resp.radar !== undefined) {
        setSentinelRadar(resp.radar);
      }
      setSentinelNotifierReady(Boolean(resp.notifier_ready));
      message.success(enabled ? "已开启全市场指数改表雷达与自动热池" : "已关闭全市场指数改表雷达与自动热池");
      return true;
    } catch (err) {
      message.error(err instanceof Error ? err.message : String(err));
      return false;
    } finally {
      sentinelRadarBusyRef.current = false;
      setSentinelRadarBusy(false);
    }
  }, []);

  const handleChangeRadarP0Mode = useCallback(
    async (p0Mode: "actionable_only" | "p1_only" | "all"): Promise<boolean> => {
      if (sentinelRadarBusyRef.current || sentinelBusyRef.current) return false;
      sentinelRadarBusyRef.current = true;
      sentinelSeqRef.current += 1;
      sentinelAbortRef.current?.abort();
      setSentinelRadarBusy(true);
      try {
        const resp = await updateTriageSentinelRadarSettings({ p0_mode: p0Mode });
        sentinelSeqRef.current += 1;
        if (Array.isArray(resp.items)) {
          setSentinels(resp.items);
        }
        if (resp.radar !== undefined) {
          setSentinelRadar(resp.radar);
        }
        setSentinelNotifierReady(Boolean(resp.notifier_ready));
        const modeLabel =
          p0Mode === "actionable_only"
            ? "仅强信号进 P0"
            : p0Mode === "p1_only"
              ? "全降 P1 观察"
              : "全部进 P0";
        message.success(`全市场改表雷达已切为「${modeLabel}」`);
        return true;
      } catch (err) {
        message.error(err instanceof Error ? err.message : String(err));
        return false;
      } finally {
        sentinelRadarBusyRef.current = false;
        setSentinelRadarBusy(false);
      }
    },
    []
  );

  const handleMuteRadarSymbol = useCallback(
    async (symbol: string): Promise<boolean> => {
      if (sentinelBusyRef.current || sentinelRadarBusyRef.current) return false;
      sentinelBusyRef.current = true;
      sentinelSeqRef.current += 1;
      sentinelAbortRef.current?.abort();
      const normSym = normalizeSentinelBaseSymbol(symbol) || symbol.trim().toUpperCase();
      setSentinelBusySymbol(normSym);
      try {
        const resp = await muteTriageRoute({
          symbol: `${normSym}USDT`,
          buy_exchange: "*",
          sell_exchange: "*",
          duration_hours: 24,
          both_directions: true,
          reason: "改表雷达一键静音"
        });
        if (Array.isArray(resp.items)) {
          setMutes(resp.items);
        }
        await loadSentinels();
        message.success(`已将 ${normSym} 静音 24 小时（可在「黑名单/屏蔽」解禁）`);
        return true;
      } catch (err) {
        message.error(err instanceof Error ? err.message : String(err));
        return false;
      } finally {
        sentinelBusyRef.current = false;
        setSentinelBusySymbol(null);
      }
    },
    [loadSentinels]
  );

  const currentWatchSymbol = useMemo(
    () => (dossier?.route.symbol ? normalizeIndexWatchSymbol(dossier.route.symbol) : ""),
    [dossier?.route.symbol]
  );
  currentWatchSymbolRef.current = currentWatchSymbol;

  // 收集当前路线及跨所报价中所有同源 USDT 符号（兼容 PEPEUSDT <-> 1000PEPEUSDT 别名落库，严防跨币污染）
  const routeIndexMatchSymbols = useMemo(() => {
    const out = new Set<string>();
    if (!currentWatchSymbol) return [];
    out.add(currentWatchSymbol);
    const addSym = (raw: string | null | undefined) => {
      if (!raw) return;
      const norm = normalizeIndexWatchSymbol(raw);
      if (norm && isSameUnderlyingWatchSymbol(currentWatchSymbol, norm)) {
        out.add(norm);
      }
    };
    addSym(dossier?.route.buy_raw_symbol);
    addSym(dossier?.route.sell_raw_symbol);
    for (const entry of dossier?.venue_anchor.ladder ?? []) {
      addSym(entry.raw_symbol);
    }
    return Array.from(out).slice(0, 3);
  }, [currentWatchSymbol, dossier?.route.buy_raw_symbol, dossier?.route.sell_raw_symbol, dossier?.venue_anchor.ladder]);

  const routeIndexMatchKey = routeIndexMatchSymbols.join("|");

  const loadSymbolIndexComponents = useCallback(async (primarySym: string, matchSymbols: string[]) => {
    const seq = ++indexCompSeqRef.current;
    const querySymbols = matchSymbols.length > 0 ? matchSymbols : (primarySym ? [primarySym] : []);
    if (!primarySym || querySymbols.length === 0) {
      setIndexSnapshots([]);
      setIndexChanges([]);
      return;
    }
    const matchSet = new Set(querySymbols);
    const [snapBatches, changeBatches] = await Promise.all([
      Promise.all(
        querySymbols.map((sym) =>
          listIndexComponentSnapshots({ symbol: sym, limit: 30 }).catch(() => [] as IndexComponentSnapshot[])
        )
      ),
      Promise.all(
        querySymbols.map((sym) =>
          listIndexComponentChanges({ symbol: sym, limit: 15 }).catch(() => [] as IndexComponentChange[])
        )
      )
    ]);
    if (seq !== indexCompSeqRef.current || currentWatchSymbolRef.current !== primarySym) return;
    const snapMap = new Map<string, IndexComponentSnapshot>();
    for (const batch of snapBatches) {
      for (const s of batch) {
        const norm = normalizeIndexWatchSymbol(s.symbol);
        if (!matchSet.has(norm)) continue;
        const key = `${s.exchange.toLowerCase()}|${norm}`;
        const prev = snapMap.get(key);
        if (!prev || Date.parse(s.observed_at) > Date.parse(prev.observed_at)) {
          snapMap.set(key, s);
        }
      }
    }
    const exactSnaps = Array.from(snapMap.values()).sort((a, b) => {
      const ia = INDEX_EXCHANGE_ORDER.indexOf(a.exchange.toLowerCase());
      const ib = INDEX_EXCHANGE_ORDER.indexOf(b.exchange.toLowerCase());
      const ra = ia === -1 ? 99 : ia;
      const rb = ib === -1 ? 99 : ib;
      return ra - rb || a.exchange.localeCompare(b.exchange);
    });
    const changeMap = new Map<string, IndexComponentChange>();
    for (const batch of changeBatches) {
      for (const c of batch) {
        if (!matchSet.has(normalizeIndexWatchSymbol(c.symbol))) continue;
        changeMap.set(c.id, c);
      }
    }
    const exactChanges = Array.from(changeMap.values()).sort(
      (a, b) => (Date.parse(b.created_at) || 0) - (Date.parse(a.created_at) || 0)
    );
    setIndexSnapshots(exactSnaps);
    setIndexChanges(exactChanges);
  }, []);

  const toggleDetailHidden = useCallback(() => {
    setDetailHidden((prev) => {
      const next = !prev;
      writeBoolStorage(TRIAGE_DETAIL_HIDDEN_STORAGE_KEY, next);
      return next;
    });
  }, []);

  useEffect(() => {
    setDesktopShell(isDesktopShellHost());
    setQueuePinned(readInitialQueuePinned());
    const onPinChanged = (evt: Event) => {
      const detail = (evt as CustomEvent<boolean>).detail;
      setQueuePinned(Boolean(detail));
    };
    window.addEventListener("taoli1:queue-pin-changed", onPinChanged);
    return () => window.removeEventListener("taoli1:queue-pin-changed", onPinChanged);
  }, []);

  const fetchPricePerf72h = useCallback(
    (signal: AbortSignal) => {
      if (!activeQuery) {
        return Promise.reject(new Error("当前无选中路线"));
      }
      return getTriagePricePerformance({ ...activeQuery, hours: 72 }, signal);
    },
    [activeQuery]
  );

  const toggleStealthMode = useCallback(() => {
    setStealthMode((prev) => {
      const next = !prev;
      writeBoolStorage(TRIAGE_STEALTH_MODE_STORAGE_KEY, next);
      return next;
    });
  }, []);

  // 非输入态快捷键：] 或 Ctrl+Shift+H 一键切换隐藏/展开右侧详情（老板键）
  useEffect(() => {
    if (queueOnlyMode) return undefined;
    const onKeyDown = (event: KeyboardEvent) => {
      if (isEditableKeyboardTarget(event.target)) return;
      const isCtrlShiftH = (event.ctrlKey || event.metaKey) && event.shiftKey && event.key.toLowerCase() === "h";
      const isPlainBracket = event.key === "]" && !event.ctrlKey && !event.metaKey && !event.altKey;
      if (!isCtrlShiftH && !isPlainBracket) return;
      event.preventDefault();
      toggleDetailHidden();
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [queueOnlyMode, toggleDetailHidden]);

  // 切换标的时拉取该标的的 5 所指数成分快照与近期变更（隐藏详情或纯队列模式跳过）
  useEffect(() => {
    setIndexSnapshots([]);
    setIndexChanges([]);
    setIndexCompOpen(false);
    if (hideDetail || !currentWatchSymbol) return;
    void loadSymbolIndexComponents(currentWatchSymbol, routeIndexMatchSymbols);
  }, [hideDetail, currentWatchSymbol, routeIndexMatchKey, loadSymbolIndexComponents]);

  // 监听 URL 变化（PingDeck 深链 / 机会表跳转 / 浏览器前进后退）
  useEffect(() => {
    const syncFromUrl = () => {
      setQueueOnlyMode(isQueueOnlyModeFromUrl());
      const q = readTriageQueryFromUrl();
      if (q) setActiveQuery(q);
    };
    window.addEventListener("popstate", syncFromUrl);
    window.addEventListener("taoli1:navigate", syncFromUrl);
    return () => {
      window.removeEventListener("popstate", syncFromUrl);
      window.removeEventListener("taoli1:navigate", syncFromUrl);
    };
  }, []);

  // 三档可见性自适应轮询左侧机会队列（完整页 hidden 0 / blurred 20s / active 5s；独立小窗或固定 Tab 保持 3s 实时跳数）
  useEffect(() => {
    void loadSignals();
    const pollOptions = queueOnlyMode
      ? { activeMs: 3_000, blurredMs: 3_000, refreshOnVisible: true }
      : queueTab === "pinned"
        ? { activeMs: 3_000, blurredMs: 15_000, refreshOnVisible: true }
        : { activeMs: 5_000, blurredMs: 20_000, refreshOnVisible: true };
    const stop = startAdaptivePoll(
      () => {
        void loadSignals({ silent: true, skipIfInFlight: true });
      },
      pollOptions
    );
    return () => {
      stop();
      signalsInFlightSinceRef.current = 0;
      signalsAbortRef.current?.abort();
    };
  }, [loadSignals, queueOnlyMode, queueTab]);

  // 选中路由或时间窗变化时加载研判单（隐藏右侧详情或纯队列小窗时暂停重型 dossier 请求）
  useEffect(() => {
    if (hideDetail) {
      dossierInFlightRef.current = false;
      dossierAbortRef.current?.abort();
      setDossierLoading(false);
      return undefined;
    }
    void loadDossier(activeQuery, { hoursOverride: hours });
    return () => {
      dossierInFlightRef.current = false;
      dossierAbortRef.current?.abort();
    };
  }, [hideDetail, activeQuery, hours, loadDossier]);

  // 可选详情页 10s 自动刷新（默认关闭；隐藏详情/纯队列小窗/页面隐藏零唤醒、失焦降频 30s；抽屉或改卡弹窗打开时自动暂停）
  useEffect(() => {
    if (hideDetail || !dossierAutoRefresh || !activeQuery || drawerOpen || mutesDrawerOpen || sentinelDrawerOpen || snapshotDrawerOpen || ambushDrawerOpen || inlineCardModalActive) return;
    const stop = startAdaptivePoll(
      () => {
        if (dossierInFlightRef.current) return;
        const latest = activeQueryRef.current;
        if (!latest) return;
        void loadDossier(latest, { hoursOverride: hours, silent: true });
      },
      { activeMs: 10_000, blurredMs: 30_000, refreshOnVisible: true }
    );
    return () => {
      stop();
    };
  }, [hideDetail, dossierAutoRefresh, activeQuery, drawerOpen, mutesDrawerOpen, sentinelDrawerOpen, snapshotDrawerOpen, ambushDrawerOpen, inlineCardModalActive, hours, loadDossier]);

  // P1-4：切换反手或同币多所路线时构造纯路由查询，显式清空 signal_id / draft_id / selectedDraft 防止被旧信号劫持
  const selectPureRoute = useCallback((target: TriageEquilibriumReverseTarget) => {
    const next: TriageDossierQuery = {
      signal_id: null,
      draft_id: null,
      symbol: target.symbol,
      pair_type: target.pair_type || "FR",
      buy_exchange: target.buy_exchange,
      buy_market_type: target.buy_market_type || "future",
      sell_exchange: target.sell_exchange,
      sell_market_type: target.sell_market_type || "future",
      buy_raw_symbol: target.buy_raw_symbol ?? null,
      sell_raw_symbol: target.sell_raw_symbol ?? null,
      buy_hl_dex: target.buy_hl_dex ?? null,
      sell_hl_dex: target.sell_hl_dex ?? null,
      strategy_type: target.strategy_type || "SPREAD_REVERSION"
    };
    setActiveQuery(next);
    setSelectedDraft(null);
    const url = new URL("/", window.location.origin);
    url.searchParams.set("page", "triage");
    url.searchParams.set("symbol", target.symbol);
    url.searchParams.set("pair_type", next.pair_type || "FR");
    url.searchParams.set("buy_exchange", target.buy_exchange);
    url.searchParams.set("buy_market_type", next.buy_market_type || "future");
    url.searchParams.set("sell_exchange", target.sell_exchange);
    url.searchParams.set("sell_market_type", next.sell_market_type || "future");
    if (target.buy_raw_symbol) url.searchParams.set("buy_raw_symbol", target.buy_raw_symbol);
    if (target.sell_raw_symbol) url.searchParams.set("sell_raw_symbol", target.sell_raw_symbol);
    if (target.buy_hl_dex) url.searchParams.set("buy_hl_dex", target.buy_hl_dex);
    if (target.sell_hl_dex) url.searchParams.set("sell_hl_dex", target.sell_hl_dex);
    if (next.strategy_type) url.searchParams.set("strategy_type", next.strategy_type);
    window.history.replaceState({}, "", `${url.pathname}${url.search}`);
  }, []);

  const cycleNewSymbolMode = useCallback(() => {
    const order: NewSymbolAlertMode[] = ["visual_only", "visual_sound", "visual_toast"];
    const next = order[(order.indexOf(newSymbolModeRef.current) + 1) % order.length];
    setNewSymbolMode(next);
    try {
      window.localStorage.setItem(NEW_SYMBOL_MODE_STORAGE_KEY, next);
    } catch {
      // ignore storage errors
    }
    if (next === "visual_sound") {
      playGentleChime();
      message.info("新标的提醒已切为：视觉 + 轻提示音");
    } else if (next === "visual_toast") {
      if (typeof Notification !== "undefined" && Notification.permission === "default") {
        void Notification.requestPermission().catch(() => {});
      }
      message.info("新标的提醒已切为：视觉 + 桌面气泡");
    } else {
      message.info("新标的提醒已切为：仅静默视觉");
    }
  }, []);

  const acknowledgeAllNewAlerts = useCallback(() => {
    setUnackedNewAlerts({});
  }, []);

  const acknowledgeSymbolAlert = useCallback((symbol: string) => {
    const sym = symbol.trim().toUpperCase();
    setUnackedNewAlerts((cur) => {
      if (!(sym in cur)) return cur;
      const next = { ...cur };
      delete next[sym];
      return next;
    });
  }, []);

  // 自动清理超过 120s 的 NEW 高亮
  useEffect(() => {
    const keys = Object.keys(unackedNewAlerts);
    if (keys.length === 0) return undefined;
    const id = window.setInterval(() => {
      const now = Date.now();
      setUnackedNewAlerts((cur) => {
        let changed = false;
        const next: Record<string, NewSymbolAlertEntry> = {};
        for (const [k, v] of Object.entries(cur)) {
          if (now - v.detectedAtMs < NEW_SYMBOL_HIGHLIGHT_TTL_MS) {
            next[k] = v;
          } else {
            changed = true;
          }
        }
        return changed ? next : cur;
      });
    }, 5_000);
    return () => window.clearInterval(id);
  }, [unackedNewAlerts]);

  const unackedEntries = useMemo(
    () =>
      Object.values(unackedNewAlerts).sort((a, b) => {
        const pa = a.pool === "actionable" ? 0 : 1;
        const pb = b.pool === "actionable" ? 0 : 1;
        if (pa !== pb) return pa - pb;
        return b.detectedAtMs - a.detectedAtMs;
      }),
    [unackedNewAlerts]
  );
  const topNewAlert = unackedEntries[0] ?? null;
  const hasUnackedActionable = unackedEntries.some((e) => e.pool === "actionable");
  const hasUnackedWatch = unackedEntries.some((e) => e.pool === "watch");

  // 窗口标题栏同步 [新·SYM] Monitor Queue（消退后还原）
  useEffect(() => {
    if (originalTitleRef.current === null) {
      originalTitleRef.current = document.title || "Monitor Queue";
    }
    if (topNewAlert) {
      const base = queueOnlyMode ? "Monitor Queue" : originalTitleRef.current;
      document.title = `[新·${topNewAlert.symbol}] ${base}`;
    } else if (originalTitleRef.current !== null) {
      document.title = originalTitleRef.current;
    }
    return () => {
      if (!topNewAlert && originalTitleRef.current !== null) {
        document.title = originalTitleRef.current;
      }
    };
  }, [topNewAlert, queueOnlyMode]);

  useEffect(() => {
    return () => {
      if (originalTitleRef.current !== null) {
        document.title = originalTitleRef.current;
      }
    };
  }, []);

  // #T031 实时指数成分与单位影响抽屉拉取
  useEffect(() => {
    if (indexRefreshCooldownSec <= 0) return undefined;
    const t = window.setTimeout(() => setIndexRefreshCooldownSec((s) => Math.max(0, s - 1)), 1000);
    return () => window.clearTimeout(t);
  }, [indexRefreshCooldownSec]);

  const loadLiveIndexComponents = useCallback(
    async (opts?: { refresh?: boolean }) => {
      const sym = dossier?.route?.symbol?.trim();
      if (!sym) return;
      const isRefresh = Boolean(opts?.refresh);
      const seq = ++indexLiveSeqRef.current;
      indexLiveAbortRef.current?.abort();
      const ctrl = new AbortController();
      indexLiveAbortRef.current = ctrl;
      setIndexLiveLoading(true);
      setIndexLiveError(null);
      if (isRefresh) setIndexRefreshCooldownSec(5);
      try {
        const res = await fetchTriageLiveIndexComponents(
          {
            symbol: sym,
            buy_exchange: dossier?.route?.buy_exchange,
            sell_exchange: dossier?.route?.sell_exchange,
            refresh: isRefresh,
            live_prices: true
          },
          ctrl.signal
        );
        if (seq !== indexLiveSeqRef.current) return;
        setIndexLiveResp(res);
      } catch (err) {
        if (ctrl.signal.aborted || seq !== indexLiveSeqRef.current) return;
        setIndexLiveError(err instanceof Error ? err.message : String(err));
      } finally {
        if (seq === indexLiveSeqRef.current) {
          setIndexLiveLoading(false);
        }
      }
    },
    [dossier?.route?.symbol, dossier?.route?.buy_exchange, dossier?.route?.sell_exchange]
  );

  const openIndexImpactDrawer = useCallback(() => {
    setIndexDrawerOpen(true);
    void loadLiveIndexComponents({ refresh: false });
  }, [loadLiveIndexComponents]);

  useEffect(() => {
    indexLiveAbortRef.current?.abort();
    indexLiveSeqRef.current += 1;
    setIndexLiveResp(null);
    setIndexLiveError(null);
    setIndexLiveLoading(false);
  }, [dossier?.route?.symbol, dossier?.route?.buy_exchange, dossier?.route?.sell_exchange]);

  const selectSignal = (sig: TriageSignalItem, opts?: { revealDetail?: boolean }) => {
    acknowledgeSymbolAlert(sig.symbol);
    const next = buildSignalDossierQuery(sig);
    setActiveQuery(next);
    setSelectedDraft(null);
    const destination = buildFullTriageUrlForQuery(next);
    if (queueOnlyMode) {
      openFullTriageFromQueue(destination);
      return;
    }
    if (opts?.revealDetail && detailHidden) {
      setDetailHidden(false);
      writeBoolStorage(TRIAGE_DETAIL_HIDDEN_STORAGE_KEY, false);
    }
    window.history.replaceState({}, "", destination);
  };

  const selectAltRoute = (sig: TriageSignalItem, alt: TriageAltRoute) => {
    const next: TriageDossierQuery = {
      symbol: alt.symbol || sig.symbol,
      pair_type: alt.pair_type || sig.pair_type,
      buy_exchange: alt.buy_exchange,
      buy_market_type: String(alt.buy_market_type || "future"),
      sell_exchange: alt.sell_exchange,
      sell_market_type: String(alt.sell_market_type || "future"),
      buy_raw_symbol: alt.buy_raw_symbol ?? null,
      sell_raw_symbol: alt.sell_raw_symbol ?? null,
      buy_hl_dex: alt.buy_hl_dex ?? null,
      sell_hl_dex: alt.sell_hl_dex ?? null,
      strategy_type: alt.strategy_type || sig.strategy_type,
      trigger_mode: alt.trigger_mode ?? readStrMetric(sig.metrics, "trigger_mode")
    };
    setActiveQuery(next);
    setSelectedDraft(null);
    const destination = buildFullTriageUrlForQuery(next);
    if (queueOnlyMode) {
      openFullTriageFromQueue(destination);
      return;
    }
    window.history.replaceState({}, "", destination);
  };

  useEffect(() => {
    const timers = quickCreateTimersRef.current;
    return () => {
      timers.forEach((t) => clearTimeout(t));
      timers.clear();
    };
  }, []);

  const openQuickDraftDrawer = useCallback((
    targetDossier: TriageDossierResponse,
    draft: AstroDraftRecord | null,
    brakeReasons: string[],
    override?: AstroDraftPresetOverride | null
  ) => {
    setQuickDraftDossier(targetDossier);
    setQuickDraftInitialDraft(draft);
    setQuickDraftBrakeReasons(brakeReasons);
    setDraftPresetOverride(
      override
        ? { ...override, routeIdentityKey: buildDossierRouteIdentityKey(targetDossier, draft) }
        : null
    );
    setQuickDraftOpen(true);
    setDrawerOpen(true);
  }, []);

  const openAstroCardsTarget = useCallback((cardId: string | null) => {
    if (queueOnlyMode) {
      openFullTriageFromQueue(buildAstroCardsUrl(cardId));
      return;
    }
    const url = new URL("/", window.location.origin);
    url.searchParams.set("page", "astro-cards");
    if (cardId) url.searchParams.set("card_id", cardId);
    window.history.pushState({}, "", `${url.pathname}${url.search}`);
    window.dispatchEvent(new Event("taoli1:navigate"));
  }, [queueOnlyMode]);

  const runOneClickCreate = useCallback(async (
    query: TriageDossierQuery,
    loadingKey: string,
    buildPresetOverride?: (resp: TriageDossierResponse) => AstroDraftPresetOverride | null
  ) => {
    const routeKey = query.symbol && query.buy_exchange && query.sell_exchange
      ? buildCanonicalRouteKey(query)
      : "";
    if (routeKey && isRouteLockedUnknown(routeKey)) {
      setQuickCreateStateByKey((prev) => ({ ...prev, [loadingKey]: "unknown" }));
      notifyQuickCreateOutcome(
        {
          status: "unknown_locked",
          routeKey,
          message: "提交结果未明，请先去卡片配置核对，切勿盲目连点重提"
        },
        { stealthMode: queueOnlyMode ? stealthMode : false, onOpenCard: openAstroCardsTarget }
      );
      return;
    }
    const oldTimer = quickCreateTimersRef.current.get(loadingKey);
    if (oldTimer) {
      clearTimeout(oldTimer);
      quickCreateTimersRef.current.delete(loadingKey);
    }
    setQuickCreateStateByKey((prev) => ({ ...prev, [loadingKey]: "creating" }));
    const outcome = await quickCreatePausedCard(query, { buildPresetOverride });

    if (outcome.status === "created") {
      setQuickCreateStateByKey((prev) => ({ ...prev, [loadingKey]: "created" }));
      const timer = setTimeout(() => {
        quickCreateTimersRef.current.delete(loadingKey);
        setQuickCreateStateByKey((prev) => {
          if (prev[loadingKey] !== "created") return prev;
          const next = { ...prev };
          delete next[loadingKey];
          return next;
        });
      }, 6000);
      quickCreateTimersRef.current.set(loadingKey, timer);
      if (outcome.cardId) setLastConfirmedCardId(outcome.cardId);
      void loadSignals({ silent: true, forceDrafts: true });
      if (!queueOnlyMode && activeQueryRef.current) {
        void loadDossier(activeQueryRef.current, { forceRefresh: true, silent: true });
      }
    } else if (outcome.status === "unknown_locked") {
      setQuickCreateStateByKey((prev) => ({ ...prev, [loadingKey]: "unknown" }));
      void loadSignals({ silent: true, forceDrafts: true });
    } else if (outcome.status !== "locked_in_flight") {
      setQuickCreateStateByKey((prev) => {
        if (!prev[loadingKey]) return prev;
        const next = { ...prev };
        delete next[loadingKey];
        return next;
      });
    }

    notifyQuickCreateOutcome(outcome, {
      stealthMode: queueOnlyMode ? stealthMode : false,
      onOpenCard: openAstroCardsTarget,
      onExpandDrawer: openQuickDraftDrawer
    });
  }, [loadDossier, loadSignals, openAstroCardsTarget, openQuickDraftDrawer, queueOnlyMode, stealthMode]);

  const handleQuickCreateDraft = useCallback(async (sig: TriageSignalItem, alt?: TriageAltRoute) => {
    const query: TriageDossierQuery = alt
      ? {
          symbol: alt.symbol || sig.symbol,
          pair_type: alt.pair_type || sig.pair_type,
          buy_exchange: alt.buy_exchange,
          buy_market_type: String(alt.buy_market_type || "future"),
          sell_exchange: alt.sell_exchange,
          sell_market_type: String(alt.sell_market_type || "future"),
          buy_raw_symbol: alt.buy_raw_symbol ?? null,
          sell_raw_symbol: alt.sell_raw_symbol ?? null,
          buy_hl_dex: alt.buy_hl_dex ?? null,
          sell_hl_dex: alt.sell_hl_dex ?? null,
          strategy_type: alt.strategy_type || sig.strategy_type,
          trigger_mode: alt.trigger_mode ?? readStrMetric(sig.metrics, "trigger_mode")
        }
      : buildSignalDossierQuery(sig);
    const loadingKey = alt
      ? `alt:${sig.signal_id}:${alt.buy_exchange}:${alt.sell_exchange}:${alt.buy_raw_symbol ?? ""}:${alt.sell_hl_dex ?? ""}`
      : `sig:${sig.signal_id}`;
    await runOneClickCreate(query, loadingKey);
  }, [runOneClickCreate]);

  const handleSnapshotJump = useCallback((route: TriageSignalRoute, scrollToChart: boolean) => {
    const query: TriageDossierQuery = {
      signal_id: null,
      draft_id: null,
      symbol: route.symbol,
      pair_type: route.pair_type || "FF",
      buy_exchange: route.buy_exchange,
      buy_market_type: String(route.buy_market_type || "future"),
      sell_exchange: route.sell_exchange,
      sell_market_type: String(route.sell_market_type || "future"),
      buy_raw_symbol: route.buy_raw_symbol ?? null,
      sell_raw_symbol: route.sell_raw_symbol ?? null,
      buy_hl_dex: route.buy_hl_dex ?? null,
      sell_hl_dex: route.sell_hl_dex ?? null
    };
    if (queueOnlyMode) {
      openFullTriageFromQueue(buildFullTriageUrlForQuery(query));
      return;
    }
    setSnapshotDrawerOpen(false);
    setAmbushDrawerOpen(false);
    setDetailHidden(false);
    setActiveQuery(query);
    if (scrollToChart) {
      window.setTimeout(() => {
        spreadChartAnchorRef.current?.scrollIntoView({ behavior: "smooth", block: "center" });
      }, 280);
    }
  }, [queueOnlyMode]);

  const handleSnapshotQuickCreate = useCallback((route: TriageSignalRoute, occ?: TriageSnapshotOccurrence) => {
    // 快照跳转与建卡严格走纯路线（signal_id=null），避免经典波次 PRIMARY_SWITCH 覆写旧 signal_id 后劫持路线
    const pureQuery: TriageDossierQuery = {
      signal_id: null,
      draft_id: null,
      symbol: route.symbol,
      pair_type: route.pair_type || "FF",
      buy_exchange: route.buy_exchange,
      buy_market_type: String(route.buy_market_type || "future"),
      sell_exchange: route.sell_exchange,
      sell_market_type: String(route.sell_market_type || "future"),
      buy_raw_symbol: route.buy_raw_symbol ?? null,
      sell_raw_symbol: route.sell_raw_symbol ?? null,
      buy_hl_dex: route.buy_hl_dex ?? null,
      sell_hl_dex: route.sell_hl_dex ?? null,
      strategy_type: "SPREAD_REVERSION"
    };
    void runOneClickCreate(pureQuery, `snap:${occ?.snapshot_id ?? route.symbol}`);
  }, [runOneClickCreate]);

  const handleAmbushOpenDraft = useCallback(async (selection: TriageAmbushDraftSelection) => {
    const pref = selection.prefill;
    const pureQuery: TriageDossierQuery = {
      signal_id: null,
      draft_id: null,
      symbol: pref.symbol,
      pair_type: pref.pair_type,
      buy_exchange: pref.buy_exchange,
      buy_market_type: pref.buy_market_type || "future",
      sell_exchange: pref.sell_exchange,
      sell_market_type: pref.sell_market_type || "future",
      buy_raw_symbol: pref.buy_raw_symbol ?? null,
      sell_raw_symbol: pref.sell_raw_symbol ?? null,
      buy_hl_dex: pref.buy_hl_dex ?? null,
      sell_hl_dex: pref.sell_hl_dex ?? null,
      strategy_type: "SPREAD_REVERSION"
    };
    const loadingKey = `ambush:${selection.item.pair_key}:${selection.planKind}`;
    await runOneClickCreate(pureQuery, loadingKey, (resp) => {
      const stepTiers =
        selection.useStepOpen && selection.stepOpenPrefill && selection.stepOpenPrefill.tiers.length === 3
          ? selection.stepOpenPrefill.tiers
          : null;
      const openPct = stepTiers ? stepTiers[0].open_pct : pref.open_spread_pct;
      return {
        nonce: ++presetNonceRef.current,
        routeIdentityKey: buildDossierRouteIdentityKey(resp, null),
        presetKey: `ambush-${selection.planKind.toLowerCase()}`,
        label: selection.planKind === "A" ? "结构埋伏 · 剧本A" : stepTiers ? "结构埋伏 · 剧本B(3档stepOpen)" : "结构埋伏 · 剧本B",
        targetRr: null,
        evidenceTsMs: resp.generated_at_ms,
        open_spread_pct: openPct,
        close_spread_pct: pref.close_spread_pct,
        disable_close: pref.disable_close || openPct < 0,
        strategy_intent: pref.strategy_intent,
        requires_manual_close_ack: false,
        manual_close_deadline_text: "",
        step_open_tiers: stepTiers,
        negative_ticket_warning: selection.plan.negative_ticket_warning ?? null
      };
    });
  }, [runOneClickCreate]);

  const selectDraft = (draft: AstroDraftRecord, opts?: { revealDetail?: boolean }) => {
    const next: TriageDossierQuery = { draft_id: draft.draft_id };
    setActiveQuery(next);
    setSelectedDraft(draft);
    const destination = buildFullTriageUrlForQuery(next);
    if (queueOnlyMode) {
      openFullTriageFromQueue(destination);
      return;
    }
    if (opts?.revealDetail && detailHidden) {
      setDetailHidden(false);
      writeBoolStorage(TRIAGE_DETAIL_HIDDEN_STORAGE_KEY, false);
    }
    window.history.replaceState({}, "", destination);
  };

  const { activeDrafts, finishedDrafts } = useMemo(() => {
    const active: AstroDraftRecord[] = [];
    const finished: AstroDraftRecord[] = [];
    for (const d of recentDrafts) {
      if (isDraftActive(d, queueNowMs)) {
        active.push(d);
      } else {
        finished.push(d);
      }
    }
    return { activeDrafts: active, finishedDrafts: finished };
  }, [recentDrafts, queueNowMs]);

  const handleClearFinishedDrafts = async () => {
    if (clearingDrafts) return;
    setClearingDrafts(true);
    try {
      const res = await clearFinishedAstroDrafts();
      const nowMs = Date.now();
      const stillActiveIds = new Set(
        recentDrafts.filter((d) => isDraftActive(d, nowMs)).map((d) => d.draft_id)
      );
      setRecentDrafts((prev) => prev.filter((d) => isDraftActive(d, nowMs)));
      setFinishedDraftsExpanded(false);
      if (activeQuery?.draft_id && !stillActiveIds.has(activeQuery.draft_id)) {
        lastQueryIdRef.current = "";
        setActiveQuery(null);
        setSelectedDraft(null);
        setDossier(null);
        setDossierError(null);
        setDrawerOpen(false);
        const nextUrl = new URL(window.location.href);
        nextUrl.searchParams.delete("draft_id");
        window.history.replaceState({}, "", `${nextUrl.pathname}${nextUrl.search}`);
      }
      message.success(`已清空 ${res.deleted} 条已完结/已过期草案`);
      await loadSignals({ silent: true, skipMutes: true });
    } catch (err: unknown) {
      message.error(err instanceof Error ? err.message : "清空草案失败");
    } finally {
      setClearingDrafts(false);
    }
  };

  const manualIndexWatchItem = useMemo(() => {
    if (!currentWatchSymbol) return null;
    const matchSet = new Set(routeIndexMatchSymbols.length > 0 ? routeIndexMatchSymbols : [currentWatchSymbol]);
    return (
      indexWatchlist.find((item) => normalizeIndexWatchSymbol(item.symbol) === currentWatchSymbol)
      ?? indexWatchlist.find((item) => matchSet.has(normalizeIndexWatchSymbol(item.symbol)))
      ?? null
    );
  }, [indexWatchlist, currentWatchSymbol, routeIndexMatchSymbols]);

  const autoIndexWatchActive = useMemo(() => {
    if (!currentWatchSymbol || !indexAutoWatch?.enabled) return false;
    const matchSet = new Set(routeIndexMatchSymbols.length > 0 ? routeIndexMatchSymbols : [currentWatchSymbol]);
    return indexAutoWatch.items.some((item) => matchSet.has(normalizeIndexWatchSymbol(item.symbol)));
  }, [indexAutoWatch, currentWatchSymbol, routeIndexMatchSymbols]);

  const handleToggleIndexSubscription = async () => {
    if (!currentWatchSymbol || indexSubBusyRef.current) return;
    indexSubBusyRef.current = true;
    setIndexSubBusy(true);
    const targetSym = currentWatchSymbol;
    const targetMatchSymbols = [...routeIndexMatchSymbols];
    try {
      if (manualIndexWatchItem) {
        await deleteIndexComponentWatchItem(manualIndexWatchItem.id);
        const latest = await listIndexComponentWatchlist().catch(() => null);
        if (latest) {
          setIndexWatchlist(latest);
        } else {
          setIndexWatchlist((prev) => prev.filter((item) => item.id !== manualIndexWatchItem.id));
        }
        message.success(`已取消订阅 ${targetSym} 指数成分监控`);
      } else {
        const created = await createIndexComponentWatchItem({ symbol: targetSym, note: "研判台一键订阅" });
        const latest = await listIndexComponentWatchlist().catch(() => null);
        if (latest) {
          setIndexWatchlist(latest);
        } else {
          setIndexWatchlist((prev) => [
            created,
            ...prev.filter((item) => normalizeIndexWatchSymbol(item.symbol) !== targetSym)
          ]);
        }
        message.success(
          `已订阅 ${targetSym} 指数成分监控（Binance / OKX / Bybit / Bitget / Gate），成分变更将实时推送`
        );
        // 仅当用户仍停留在原标的时刷新快照，防止异步返回覆盖新切换标的的面板
        if (currentWatchSymbolRef.current === targetSym) {
          void loadSymbolIndexComponents(targetSym, targetMatchSymbols);
        }
      }
    } catch (err) {
      message.error(err instanceof Error ? err.message : String(err));
    } finally {
      indexSubBusyRef.current = false;
      setIndexSubBusy(false);
    }
  };

  const handleMute = async (mode: "2h" | "24h" | "perm_route" | "perm_symbol") => {
    if (!dossier || muteOpBusyRef.current) return;
    muteOpBusyRef.current = true;
    setMuteLoading(mode);
    const snapshotRoute = dossier.route;
    const snapshotStrategy = dossier.verdict.strategy_type;
    const startQuery = activeQueryRef.current;
    const startQueryJson = JSON.stringify(startQuery ?? null);
    const isPerm = mode === "perm_route" || mode === "perm_symbol";
    const wholeSymbol = mode === "perm_symbol";
    const durationHours: 2 | 24 | null = mode === "2h" ? 2 : mode === "24h" ? 24 : null;
    const buyVenue = wholeSymbol
      ? "*"
      : formatVenueKey(snapshotRoute.buy_exchange, snapshotRoute.buy_hl_dex, snapshotRoute.buy_raw_symbol);
    const sellVenue = wholeSymbol
      ? "*"
      : formatVenueKey(snapshotRoute.sell_exchange, snapshotRoute.sell_hl_dex, snapshotRoute.sell_raw_symbol);
    try {
      const res = await muteTriageRoute({
        symbol: snapshotRoute.symbol,
        buy_exchange: buyVenue,
        sell_exchange: sellVenue,
        duration_hours: durationHours,
        permanent: isPerm,
        both_directions: true,
        reason: wholeSymbol
          ? "研判台整币永久黑名单"
          : isPerm
            ? "研判台路线永久黑名单"
            : `研判台一键静音 ${durationHours}h`
      });
      if (Array.isArray(res.items)) {
        setMutes(res.items);
        mutesRef.current = res.items;
      }
      const label = wholeSymbol
        ? `已永久拉黑整币 ${res.symbol}`
        : isPerm
          ? `已永久拉黑 ${res.symbol}（${formatVenueShort(res.buy_exchange)}↔${formatVenueShort(res.sell_exchange)}）`
          : `已静音 ${res.symbol}（${durationHours}h）`;
      message.success(`${label}，同步撤旧 ${res.dismissed_signals} 条活跃信号`);
      void loadSignals({ silent: true, skipMutes: Array.isArray(res.items) });
      if (JSON.stringify(activeQueryRef.current ?? null) === startQueryJson) {
        const routeQuery: TriageDossierQuery = startQuery?.signal_id
          ? {
              symbol: snapshotRoute.symbol,
              pair_type: snapshotRoute.pair_type,
              buy_exchange: snapshotRoute.buy_exchange,
              buy_market_type: snapshotRoute.buy_market_type,
              sell_exchange: snapshotRoute.sell_exchange,
              sell_market_type: snapshotRoute.sell_market_type,
              buy_raw_symbol: snapshotRoute.buy_raw_symbol ?? undefined,
              sell_raw_symbol: snapshotRoute.sell_raw_symbol ?? undefined,
              buy_hl_dex: snapshotRoute.buy_hl_dex ?? undefined,
              sell_hl_dex: snapshotRoute.sell_hl_dex ?? undefined,
              strategy_type: snapshotStrategy
            }
          : (activeQueryRef.current ?? {});
        if (startQuery?.signal_id) {
          setActiveQuery(routeQuery);
        } else {
          void loadDossier(routeQuery, { forceRefresh: true });
        }
      }
    } catch (err) {
      message.error(err instanceof Error ? err.message : String(err));
    } finally {
      muteOpBusyRef.current = false;
      setMuteLoading(null);
    }
  };

  const handleMuteExchange = async (exchange: string) => {
    const ex = exchange.trim().toLowerCase();
    if (!ex || muteOpBusyRef.current) return;
    muteOpBusyRef.current = true;
    setMuteLoading(`perm_ex:${ex}`);
    const snapshotRoute = dossier?.route ?? null;
    const snapshotStrategy = dossier?.verdict.strategy_type;
    const startQuery = activeQueryRef.current;
    const startQueryJson = JSON.stringify(startQuery ?? null);
    try {
      const res = await muteTriageRoute({
        exchange: ex,
        permanent: true,
        duration_hours: null,
        reason: "研判台永久拉黑交易所"
      });
      if (Array.isArray(res.items)) {
        setMutes(res.items);
        mutesRef.current = res.items;
      }
      if (Array.isArray(res.default_excluded_exchanges)) {
        setDefaultExcludedExchanges(res.default_excluded_exchanges);
      }
      setUnackedNewAlerts((cur) => {
        const next: Record<string, NewSymbolAlertEntry> = {};
        let changed = false;
        for (const [k, v] of Object.entries(cur)) {
          const hit = v.signalId.startsWith("v23:")
            ? v.signalId.toLowerCase().includes(`|${ex}|`)
            : false;
          if (hit) { changed = true; continue; }
          next[k] = v;
        }
        return changed ? next : cur;
      });
      message.success(`已永久拉黑交易所 ${formatVenueShort(ex)}，同步撤旧 ${res.dismissed_signals} 条活跃信号`);
      void loadSignals({ silent: true, skipMutes: Array.isArray(res.items) });
      if (snapshotRoute && JSON.stringify(activeQueryRef.current ?? null) === startQueryJson) {
        const routeQuery: TriageDossierQuery = startQuery?.signal_id
          ? {
              symbol: snapshotRoute.symbol,
              pair_type: snapshotRoute.pair_type,
              buy_exchange: snapshotRoute.buy_exchange,
              buy_market_type: snapshotRoute.buy_market_type,
              sell_exchange: snapshotRoute.sell_exchange,
              sell_market_type: snapshotRoute.sell_market_type,
              buy_raw_symbol: snapshotRoute.buy_raw_symbol ?? undefined,
              sell_raw_symbol: snapshotRoute.sell_raw_symbol ?? undefined,
              buy_hl_dex: snapshotRoute.buy_hl_dex ?? undefined,
              sell_hl_dex: snapshotRoute.sell_hl_dex ?? undefined,
              strategy_type: snapshotStrategy
            }
          : (activeQueryRef.current ?? {});
        if (startQuery?.signal_id) {
          setActiveQuery(routeQuery);
        } else {
          void loadDossier(routeQuery, { forceRefresh: true });
        }
      }
    } catch (err) {
      message.error(err instanceof Error ? err.message : String(err));
    } finally {
      muteOpBusyRef.current = false;
      setMuteLoading(null);
    }
  };

  const handleMuteExchangeSymbol = async (
    exchange: string,
    targetSymbol?: string,
    opts: { loadingKey?: string } = {}
  ): Promise<boolean> => {
    const ex = exchange.trim().toLowerCase();
    const sym = normalizeMuteSymbolClient(targetSymbol ?? dossier?.route.symbol ?? "");
    if (!ex || !sym || sym === "*" || muteOpBusyRef.current) return false;
    muteOpBusyRef.current = true;
    setMuteLoading(opts.loadingKey ?? `perm_ex_sym:${ex}`);
    const snapshotRoute = dossier?.route ?? null;
    const snapshotStrategy = dossier?.verdict.strategy_type;
    const startQuery = activeQueryRef.current;
    const startQueryJson = JSON.stringify(startQuery ?? null);
    try {
      const res = await muteTriageRoute({
        symbol: sym,
        buy_exchange: ex,
        sell_exchange: "*",
        duration_hours: null,
        permanent: true,
        both_directions: true,
        reason: "研判台单所单币永久黑名单"
      });
      if (Array.isArray(res.items)) {
        setMutes(res.items);
        mutesRef.current = res.items;
      }
      if (Array.isArray(res.default_excluded_exchanges)) {
        setDefaultExcludedExchanges(res.default_excluded_exchanges);
      }
      setUnackedNewAlerts((cur) => {
        const symNorm = normalizeMuteSymbolClient(res.symbol);
        const next: Record<string, NewSymbolAlertEntry> = {};
        let changed = false;
        for (const [k, v] of Object.entries(cur)) {
          if (normalizeMuteSymbolClient(v.symbol) === symNorm) {
            changed = true;
            continue;
          }
          next[k] = v;
        }
        return changed ? next : cur;
      });
      message.success(`已永久拉黑 ${formatVenueShort(ex)} 的 ${res.symbol}，同步撤旧 ${res.dismissed_signals} 条活跃信号`);
      void loadSignals({ silent: true, skipMutes: Array.isArray(res.items) });
      const hitsCurrent =
        snapshotRoute !== null &&
        normalizeMuteSymbolClient(snapshotRoute.symbol) === normalizeMuteSymbolClient(res.symbol) &&
        (
          exchangeRuleMatches(ex, snapshotRoute.buy_exchange, snapshotRoute.buy_hl_dex, snapshotRoute.buy_raw_symbol)
          || exchangeRuleMatches(ex, snapshotRoute.sell_exchange, snapshotRoute.sell_hl_dex, snapshotRoute.sell_raw_symbol)
        );
      if (hitsCurrent && snapshotRoute && JSON.stringify(activeQueryRef.current ?? null) === startQueryJson) {
        const routeQuery: TriageDossierQuery = startQuery?.signal_id
          ? {
              symbol: snapshotRoute.symbol,
              pair_type: snapshotRoute.pair_type,
              buy_exchange: snapshotRoute.buy_exchange,
              buy_market_type: snapshotRoute.buy_market_type,
              sell_exchange: snapshotRoute.sell_exchange,
              sell_market_type: snapshotRoute.sell_market_type,
              buy_raw_symbol: snapshotRoute.buy_raw_symbol ?? undefined,
              sell_raw_symbol: snapshotRoute.sell_raw_symbol ?? undefined,
              buy_hl_dex: snapshotRoute.buy_hl_dex ?? undefined,
              sell_hl_dex: snapshotRoute.sell_hl_dex ?? undefined,
              strategy_type: snapshotStrategy
            }
          : (activeQueryRef.current ?? {});
        if (startQuery?.signal_id) {
          setActiveQuery(routeQuery);
        } else {
          void loadDossier(routeQuery, { forceRefresh: true });
        }
      }
      return true;
    } catch (err) {
      message.error(err instanceof Error ? err.message : String(err));
      return false;
    } finally {
      muteOpBusyRef.current = false;
      setMuteLoading(null);
    }
  };

  const handleMuteWholeSymbol = async (
    targetSymbol: string,
    durationHours: number | null,
    permanent: boolean,
    opts: { loadingKey?: string } = {}
  ): Promise<boolean> => {
    const sym = normalizeMuteSymbolClient(targetSymbol);
    if (!sym || sym === "*" || muteOpBusyRef.current) return false;
    if (!permanent && (durationHours === null || !Number.isInteger(durationHours) || durationHours < MIN_CUSTOM_MUTE_HOURS || durationHours > MAX_CUSTOM_MUTE_HOURS)) {
      message.error(`请输入 ${MIN_CUSTOM_MUTE_HOURS}–${MAX_CUSTOM_MUTE_HOURS} 之间的正整数小时`);
      return false;
    }
    muteOpBusyRef.current = true;
    setMuteLoading(opts.loadingKey ?? (permanent ? "perm_sym_quick" : `sym_${durationHours}h`));
    const snapshotRoute = dossier?.route ?? null;
    const snapshotStrategy = dossier?.verdict.strategy_type;
    const startQuery = activeQueryRef.current;
    const startQueryJson = JSON.stringify(startQuery ?? null);
    try {
      const res = await muteTriageRoute({
        symbol: sym,
        buy_exchange: "*",
        sell_exchange: "*",
        duration_hours: permanent ? null : durationHours,
        permanent,
        both_directions: true,
        reason: permanent ? "研判台整币永久黑名单" : "研判台整币定时静音"
      });
      if (Array.isArray(res.items)) {
        setMutes(res.items);
        mutesRef.current = res.items;
      }
      if (Array.isArray(res.default_excluded_exchanges)) {
        setDefaultExcludedExchanges(res.default_excluded_exchanges);
      }
      setUnackedNewAlerts((cur) => {
        const symNorm = normalizeMuteSymbolClient(res.symbol);
        const next: Record<string, NewSymbolAlertEntry> = {};
        let changed = false;
        for (const [k, v] of Object.entries(cur)) {
          if (normalizeMuteSymbolClient(v.symbol) === symNorm) {
            changed = true;
            continue;
          }
          next[k] = v;
        }
        return changed ? next : cur;
      });
      const label = permanent
        ? `已永久拉黑整币 ${res.symbol}`
        : `已静音整币 ${res.symbol}（${durationHours}h）`;
      message.success(`${label}，同步撤旧 ${res.dismissed_signals} 条活跃信号`);
      void loadSignals({ silent: true, skipMutes: Array.isArray(res.items) });
      const hitsCurrent =
        !queueOnlyMode &&
        snapshotRoute !== null &&
        normalizeMuteSymbolClient(snapshotRoute.symbol) === normalizeMuteSymbolClient(res.symbol);
      if (hitsCurrent && snapshotRoute && JSON.stringify(activeQueryRef.current ?? null) === startQueryJson) {
        const routeQuery: TriageDossierQuery = startQuery?.signal_id
          ? {
              symbol: snapshotRoute.symbol,
              pair_type: snapshotRoute.pair_type,
              buy_exchange: snapshotRoute.buy_exchange,
              buy_market_type: snapshotRoute.buy_market_type,
              sell_exchange: snapshotRoute.sell_exchange,
              sell_market_type: snapshotRoute.sell_market_type,
              buy_raw_symbol: snapshotRoute.buy_raw_symbol ?? undefined,
              sell_raw_symbol: snapshotRoute.sell_raw_symbol ?? undefined,
              buy_hl_dex: snapshotRoute.buy_hl_dex ?? undefined,
              sell_hl_dex: snapshotRoute.sell_hl_dex ?? undefined,
              strategy_type: snapshotStrategy
            }
          : (activeQueryRef.current ?? {});
        if (startQuery?.signal_id) {
          setActiveQuery(routeQuery);
        } else {
          void loadDossier(routeQuery, { forceRefresh: true });
        }
      }
      return true;
    } catch (err) {
      message.error(err instanceof Error ? err.message : String(err));
      return false;
    } finally {
      muteOpBusyRef.current = false;
      setMuteLoading(null);
    }
  };

  const handleMuteSingleDirectionRoute = async (
    targetSymbol: string,
    buyVenue: string,
    sellVenue: string,
    durationHours: number | null,
    permanent: boolean,
    opts: { loadingKey?: string } = {}
  ): Promise<boolean> => {
    const sym = normalizeMuteSymbolClient(targetSymbol);
    const buyKey = buyVenue.trim().toLowerCase();
    const sellKey = sellVenue.trim().toLowerCase();
    if (!sym || sym === "*" || !buyKey || !sellKey || muteOpBusyRef.current) return false;
    if (
      !permanent
      && (durationHours === null || !Number.isInteger(durationHours) || durationHours < MIN_CUSTOM_MUTE_HOURS || durationHours > MAX_CUSTOM_MUTE_HOURS)
    ) {
      message.error(`请输入 ${MIN_CUSTOM_MUTE_HOURS}–${MAX_CUSTOM_MUTE_HOURS} 之间的正整数小时`);
      return false;
    }
    muteOpBusyRef.current = true;
    setMuteLoading(opts.loadingKey ?? (permanent ? `perm_route_uni:${buyKey}->${sellKey}` : `route_uni_${durationHours}h:${buyKey}->${sellKey}`));
    const snapshotRoute = dossier?.route ?? null;
    const snapshotStrategy = dossier?.verdict.strategy_type;
    const startQuery = activeQueryRef.current;
    const startQueryJson = JSON.stringify(startQuery ?? null);
    try {
      const res = await muteTriageRoute({
        symbol: sym,
        buy_exchange: buyKey,
        sell_exchange: sellKey,
        duration_hours: permanent ? null : durationHours,
        permanent,
        both_directions: false,
        reason: permanent ? "研判台单向交易对永久黑名单" : "研判台单向交易对定时静音"
      });
      if (Array.isArray(res.items)) {
        setMutes(res.items);
        mutesRef.current = res.items;
      }
      if (Array.isArray(res.default_excluded_exchanges)) {
        setDefaultExcludedExchanges(res.default_excluded_exchanges);
      }
      // 基于结构体 route 与同池存活备选/兄弟路线精确清理未读新标提醒（兼容含冒号 HL 子 DEX 标的，覆盖主队列与 v2.3 新增）
      setUnackedNewAlerts((cur) => {
        const resSym = normalizeMuteSymbolClient(res.symbol);
        const effMutes: TriageMuteItem[] = Array.isArray(res.items) ? res.items : mutesRef.current;
        const uniItem: TriageMuteItem = {
          symbol: res.symbol,
          exchange: null,
          buy_exchange: buyKey,
          sell_exchange: sellKey,
          both_directions: false,
          permanent,
          scope: "route",
          until: res.expires_at ?? null,
          note: "",
          created_at: ""
        };
        const matchesRouteWithRule = (
          symVal: string,
          r: {
            buy_exchange: string;
            buy_hl_dex?: string | null;
            buy_raw_symbol?: string | null;
            sell_exchange: string;
            sell_hl_dex?: string | null;
            sell_raw_symbol?: string | null;
          },
          rules: ReadonlyArray<TriageMuteItem>
        ) =>
          Boolean(
            matchMuteForSpreadRow({
              symbol: symVal,
              buyExchange: r.buy_exchange,
              buyDex: r.buy_hl_dex,
              buyRawSymbol: r.buy_raw_symbol,
              sellExchange: r.sell_exchange,
              sellDex: r.sell_hl_dex,
              sellRawSymbol: r.sell_raw_symbol,
              mutes: rules,
              aliasGroups: aliasGroupsRef.current
            })
          );
        const poolSurvives = (pool: NewSymbolPool, symKey: string): boolean => {
          const baseList = pool === "watch" ? watchQueue : actionable;
          for (const s of baseList) {
            if (normalizeMuteSymbolClient(s.symbol) !== symKey) continue;
            if (!matchesRouteWithRule(s.symbol, s.route, effMutes)) return true;
            const alts = Array.isArray(s.metrics?.alt_routes) ? s.metrics.alt_routes : [];
            for (const a of alts) {
              if (!matchesRouteWithRule(s.symbol, a, effMutes)) return true;
            }
          }
          if (pool === "actionable") {
            const added = huiceShadow?.v23_only_added ?? [];
            for (const row of added) {
              if (normalizeMuteSymbolClient(row.symbol) !== symKey) continue;
              if (row.v23?.tier !== "S" && row.v23?.tier !== "J") continue;
              if (!matchesRouteWithRule(row.symbol, row.route, effMutes)) return true;
            }
          }
          return false;
        };
        const next: Record<string, NewSymbolAlertEntry> = {};
        let changed = false;
        for (const [k, v] of Object.entries(cur)) {
          const vSym = normalizeMuteSymbolClient(v.symbol);
          if (vSym === resSym) {
            const sigHit = [...actionable, ...watchQueue].find((s) => s.signal_id === v.signalId);
            const v23Hit = (huiceShadow?.v23_only_added ?? []).find((r) => `v23:${r.route_key}` === v.signalId);
            const hitRoute = sigHit?.route ?? v23Hit?.route ?? null;
            const hitSym = sigHit?.symbol ?? v23Hit?.symbol ?? v.symbol;
            if (hitRoute && matchesRouteWithRule(hitSym, hitRoute, [uniItem]) && !poolSurvives(v.pool, vSym)) {
              changed = true;
              continue;
            }
          }
          next[k] = v;
        }
        return changed ? next : cur;
      });
      const dirLabel = `${formatVenueShort(res.buy_exchange)} → ${formatVenueShort(res.sell_exchange)}`;
      const label = permanent
        ? `已永久屏蔽 ${res.symbol}（${dirLabel} 单向）`
        : `已静音 ${res.symbol}（${dirLabel} 单向 ${durationHours}h）`;
      message.success(`${label}，同步撤旧 ${res.dismissed_signals} 条活跃信号`);
      void loadSignals({ silent: true, skipMutes: Array.isArray(res.items) });
      const hitsCurrent =
        !queueOnlyMode
        && snapshotRoute !== null
        && normalizeMuteSymbolClient(snapshotRoute.symbol) === normalizeMuteSymbolClient(res.symbol)
        && exchangeRuleMatches(buyKey, snapshotRoute.buy_exchange, snapshotRoute.buy_hl_dex, snapshotRoute.buy_raw_symbol)
        && exchangeRuleMatches(sellKey, snapshotRoute.sell_exchange, snapshotRoute.sell_hl_dex, snapshotRoute.sell_raw_symbol);
      if (hitsCurrent && snapshotRoute && JSON.stringify(activeQueryRef.current ?? null) === startQueryJson) {
        const routeQuery: TriageDossierQuery = startQuery?.signal_id
          ? {
              symbol: snapshotRoute.symbol,
              pair_type: snapshotRoute.pair_type,
              buy_exchange: snapshotRoute.buy_exchange,
              buy_market_type: snapshotRoute.buy_market_type,
              sell_exchange: snapshotRoute.sell_exchange,
              sell_market_type: snapshotRoute.sell_market_type,
              buy_raw_symbol: snapshotRoute.buy_raw_symbol ?? undefined,
              sell_raw_symbol: snapshotRoute.sell_raw_symbol ?? undefined,
              buy_hl_dex: snapshotRoute.buy_hl_dex ?? undefined,
              sell_hl_dex: snapshotRoute.sell_hl_dex ?? undefined,
              strategy_type: snapshotStrategy
            }
          : (activeQueryRef.current ?? {});
        if (startQuery?.signal_id) {
          setActiveQuery(routeQuery);
        } else {
          void loadDossier(routeQuery, { forceRefresh: true });
        }
      }
      return true;
    } catch (err) {
      message.error(err instanceof Error ? err.message : String(err));
      return false;
    } finally {
      muteOpBusyRef.current = false;
      setMuteLoading(null);
    }
  };

  const openCustomMuteModal = (symbol: string, defaultHours = 24) => {
    setCustomMuteTarget({ symbol });
    setCustomMuteHoursInput(String(defaultHours));
  };

  const openCustomRouteMuteModal = (symbol: string, buyVenue: string, sellVenue: string, defaultHours = 24) => {
    setCustomMuteTarget({ symbol, buyVenue, sellVenue });
    setCustomMuteHoursInput(String(defaultHours));
  };

  const handleRemoveMute = async (item: TriageMuteItem) => {
    if (muteOpBusyRef.current) return;
    muteOpBusyRef.current = true;
    const isEx = isExchangeMuteItem(item);
    const isExSym = isExchangeSymbolMuteItem(item);
    const exName = (item.exchange || item.buy_exchange || "").trim().toLowerCase();
    const exSymVenue = exchangeSymbolMuteVenue(item);
    const key = isEx ? `ex|${exName}` : `${item.symbol}|${item.buy_exchange}|${item.sell_exchange}`;
    setRemovingMuteKey(key);
    try {
      const res = await removeTriageMute(
        isEx
          ? { symbol: "*", exchange: exName, buy_exchange: exName, sell_exchange: "*" }
          : {
              symbol: item.symbol,
              buy_exchange: item.buy_exchange,
              sell_exchange: item.sell_exchange
            }
      );
      setMutes(res.items);
      mutesRef.current = res.items;
      message.success(
        `已移出屏蔽/黑名单：${
          isEx ? `交易所 ${formatVenueShort(exName)}` : isExSym ? `${formatVenueShort(exSymVenue)} · ${item.symbol}` : item.symbol
        }`
      );
      void loadSignals({ silent: true, skipMutes: true });
      const latestQuery = activeQueryRef.current;
      if (latestQuery) {
        void loadDossier(latestQuery, { forceRefresh: true });
      }
    } catch (err) {
      message.error(err instanceof Error ? err.message : String(err));
    } finally {
      muteOpBusyRef.current = false;
      setRemovingMuteKey(null);
    }
  };

  // 若后端关闭 v2.3 开关，自动将停留在 v2.3 的页签回退至待判，避免误落 watch
  useEffect(() => {
    if (queueTab === "v23" && huiceShadow !== null && !huiceShadow.enabled) {
      setQueueTab("actionable");
    }
  }, [queueTab, huiceShadow]);

  const huiceShadowLookup = useMemo(() => {
    const blockedExact = new Map<string, HuiceV23BlockedRow>();
    const matchedExact = new Map<string, HuiceV23MatchedRow>();
    const addedExact = new Map<string, HuiceV23AddedRow>();
    const blockedScoped = new Map<string, HuiceV23BlockedRow[]>();
    const matchedScoped = new Map<string, HuiceV23MatchedRow[]>();
    const addedScoped = new Map<string, HuiceV23AddedRow[]>();

    const makeScopedKey = (
      sym?: string | null,
      buyEx?: string | null,
      buyMt?: string | null,
      buyDex?: string | null,
      sellEx?: string | null,
      sellMt?: string | null,
      sellDex?: string | null
    ) => {
      const bEx = (buyEx || "").trim().toLowerCase();
      const sEx = (sellEx || "").trim().toLowerCase();
      const bD = bEx === "hyperliquid" ? (buyDex || "main").trim().toLowerCase() : "";
      const sD = sEx === "hyperliquid" ? (sellDex || "main").trim().toLowerCase() : "";
      return `${(sym || "").trim().toUpperCase()}|${bEx}|${String(buyMt || "future").trim().toLowerCase()}|${bD}|${sEx}|${String(sellMt || "future").trim().toLowerCase()}|${sD}`;
    };

    const rawCompatible = (queryRaw?: string | null, candRaw?: string | null) => {
      const q = (queryRaw || "").trim().toUpperCase();
      const c = (candRaw || "").trim().toUpperCase();
      return !q || !c || q === c;
    };

    if (huiceShadow?.enabled) {
      for (const row of huiceShadow.legacy_only_blocked ?? []) {
        blockedExact.set(row.route_key, row);
        const sk = makeScopedKey(
          row.route.symbol || row.symbol,
          row.route.buy_exchange,
          String(row.route.buy_market_type || "future"),
          row.route.buy_hl_dex,
          row.route.sell_exchange,
          String(row.route.sell_market_type || "future"),
          row.route.sell_hl_dex
        );
        const arr = blockedScoped.get(sk) ?? [];
        arr.push(row);
        blockedScoped.set(sk, arr);
      }
      for (const row of huiceShadow.both_matched ?? []) {
        matchedExact.set(row.route_key, row);
        const sk = makeScopedKey(
          row.route.symbol || row.symbol,
          row.route.buy_exchange,
          String(row.route.buy_market_type || "future"),
          row.route.buy_hl_dex,
          row.route.sell_exchange,
          String(row.route.sell_market_type || "future"),
          row.route.sell_hl_dex
        );
        const arr = matchedScoped.get(sk) ?? [];
        arr.push(row);
        matchedScoped.set(sk, arr);
      }
      for (const row of huiceShadow.v23_only_added ?? []) {
        addedExact.set(row.route_key, row);
        const sk = makeScopedKey(
          row.route.symbol || row.symbol,
          row.route.buy_exchange,
          String(row.route.buy_market_type || "future"),
          row.route.buy_hl_dex,
          row.route.sell_exchange,
          String(row.route.sell_market_type || "future"),
          row.route.sell_hl_dex
        );
        const arr = addedScoped.get(sk) ?? [];
        arr.push(row);
        addedScoped.set(sk, arr);
      }
    }

    const resolve = (params: {
      exactKey?: string | null;
      symbol?: string | null;
      buyExchange?: string | null;
      buyMarketType?: string | null;
      buyRawSymbol?: string | null;
      buyHlDex?: string | null;
      sellExchange?: string | null;
      sellMarketType?: string | null;
      sellRawSymbol?: string | null;
      sellHlDex?: string | null;
    }) => {
      if (!huiceShadow?.enabled) return { blocked: null, matched: null, added: null };
      const ek = (params.exactKey || "").trim();
      // 第一阶段：全三桶精确 routeKey 命中，任一桶命中即直接返回，严禁跨桶模糊串标
      if (ek) {
        const mExact = matchedExact.get(ek) ?? null;
        const bExact = blockedExact.get(ek) ?? null;
        const aExact = addedExact.get(ek) ?? null;
        if (mExact || bExact || aExact) {
          return { blocked: bExact, matched: mExact, added: aExact };
        }
      }
      // 第二阶段：仅当任一腿缺 raw_symbol 时按 7 元键兜底（含 market_type + hl_dex 且拒绝已知冲突 raw_symbol）
      if (params.buyRawSymbol && params.sellRawSymbol) {
        return { blocked: null, matched: null, added: null };
      }
      const sk = makeScopedKey(
        params.symbol,
        params.buyExchange,
        params.buyMarketType,
        params.buyHlDex,
        params.sellExchange,
        params.sellMarketType,
        params.sellHlDex
      );
      const pick = <T extends { route: { buy_raw_symbol?: string | null; sell_raw_symbol?: string | null } }>(
        list: T[] | undefined
      ): T | null =>
        (list ?? []).find(
          (row) =>
            rawCompatible(params.buyRawSymbol, row.route.buy_raw_symbol) &&
            rawCompatible(params.sellRawSymbol, row.route.sell_raw_symbol)
        ) ?? null;
      return {
        blocked: pick(blockedScoped.get(sk)),
        matched: pick(matchedScoped.get(sk)),
        added: pick(addedScoped.get(sk))
      };
    };

    return { resolve };
  }, [huiceShadow]);

  const activeSelectedLooseOrCanonicalKey = useMemo(() => {
    if (!activeQuery) return null;
    const sym = (activeQuery.symbol || "").trim().toUpperCase();
    const buyEx = (activeQuery.buy_exchange || "").trim().toLowerCase();
    const sellEx = (activeQuery.sell_exchange || "").trim().toLowerCase();
    if (!sym || !buyEx || !sellEx) return null;
    if (activeQuery.buy_raw_symbol || activeQuery.sell_raw_symbol) {
      return buildCanonicalRouteKey({
        symbol: sym,
        buy_exchange: buyEx,
        buy_market_type: activeQuery.buy_market_type || "future",
        buy_raw_symbol: activeQuery.buy_raw_symbol,
        buy_hl_dex: activeQuery.buy_hl_dex,
        sell_exchange: sellEx,
        sell_market_type: activeQuery.sell_market_type || "future",
        sell_raw_symbol: activeQuery.sell_raw_symbol,
        sell_hl_dex: activeQuery.sell_hl_dex
      });
    }
    const bDex = buyEx === "hyperliquid" ? (activeQuery.buy_hl_dex || "main").trim().toLowerCase() : "";
    const sDex = sellEx === "hyperliquid" ? (activeQuery.sell_hl_dex || "main").trim().toLowerCase() : "";
    return `${sym}|${buyEx}|${String(activeQuery.buy_market_type || "future").toLowerCase()}|${bDex}|${sellEx}|${String(activeQuery.sell_market_type || "future").toLowerCase()}|${sDex}`;
  }, [activeQuery]);

  const activeDossierShadowMatch = useMemo(() => {
    if (!huiceShadow?.enabled) return { blocked: null, matched: null, added: null };
    const r = dossier?.route;
    const sym = (r?.symbol || activeQuery?.symbol || "").trim().toUpperCase();
    const buyEx = (r?.buy_exchange || activeQuery?.buy_exchange || "").trim().toLowerCase();
    const sellEx = (r?.sell_exchange || activeQuery?.sell_exchange || "").trim().toLowerCase();
    if (!sym || !buyEx || !sellEx) return { blocked: null, matched: null, added: null };
    const buyMt = String(r?.buy_market_type || activeQuery?.buy_market_type || "future");
    const sellMt = String(r?.sell_market_type || activeQuery?.sell_market_type || "future");
    const buyRaw = r?.buy_raw_symbol || activeQuery?.buy_raw_symbol;
    const sellRaw = r?.sell_raw_symbol || activeQuery?.sell_raw_symbol;
    const buyDex = r?.buy_hl_dex || activeQuery?.buy_hl_dex;
    const sellDex = r?.sell_hl_dex || activeQuery?.sell_hl_dex;
    const exactKey = buildCanonicalRouteKey({
      symbol: sym,
      buy_exchange: buyEx,
      buy_market_type: buyMt,
      buy_raw_symbol: buyRaw,
      buy_hl_dex: buyDex,
      sell_exchange: sellEx,
      sell_market_type: sellMt,
      sell_raw_symbol: sellRaw,
      sell_hl_dex: sellDex
    });
    return huiceShadowLookup.resolve({
      exactKey,
      symbol: sym,
      buyExchange: buyEx,
      buyMarketType: buyMt,
      buyRawSymbol: buyRaw,
      buyHlDex: buyDex,
      sellExchange: sellEx,
      sellMarketType: sellMt,
      sellRawSymbol: sellRaw,
      sellHlDex: sellDex
    });
  }, [huiceShadow?.enabled, huiceShadowLookup, dossier?.route, activeQuery]);

  const pinnedRouteKeySet = useMemo(() => {
    const keys = new Set<string>();
    for (const item of pinnedQueue) {
      keys.add(getSignalRouteKey(item));
    }
    return keys;
  }, [pinnedQueue]);

  const unmutedHuiceShadow = useMemo<HuiceV23ShadowComparison | null>(() => {
    if (!huiceShadow?.enabled) return huiceShadow;
    if (mutes.length === 0) return huiceShadow;
    const nextAdded = (huiceShadow.v23_only_added ?? []).filter(
      (row) =>
        matchMuteForSpreadRow({
          symbol: row.symbol,
          buyExchange: row.route.buy_exchange,
          buyDex: row.route.buy_hl_dex,
          buyRawSymbol: row.route.buy_raw_symbol,
          sellExchange: row.route.sell_exchange,
          sellDex: row.route.sell_hl_dex,
          sellRawSymbol: row.route.sell_raw_symbol,
          mutes,
          aliasGroups
        }) === null
    );
    if (nextAdded.length === (huiceShadow.v23_only_added ?? []).length) return huiceShadow;
    return { ...huiceShadow, v23_only_added: nextAdded };
  }, [huiceShadow, mutes, aliasGroups]);

  const unifiedActionable = useMemo(() => {
    return buildUnifiedActionableEntries({
      actionable,
      huiceShadow: unmutedHuiceShadow,
      resolveShadow: huiceShadowLookup.resolve,
      getRouteKey: getSignalRouteKey,
      pinnedKeys: pinnedRouteKeySet,
      hideLegacyOnly,
      generatedAtMs: queueNowMs
    });
  }, [actionable, unmutedHuiceShadow, huiceShadowLookup, pinnedRouteKeySet, hideLegacyOnly, queueNowMs]);

  const filteredEntries = useMemo<UnifiedActionableEntry[]>(() => {
    const kw = searchKeyword.trim();
    const matchesSearchAndStrategy = (item: TriageSignalItem) => {
      if (queueTab !== "pinned" && strategyFilter !== "ALL" && item.strategy_type !== strategyFilter) return false;
      if (!kw) return true;
      const buyVenueKey = formatVenueKey(item.route.buy_exchange, item.route.buy_hl_dex, item.route.buy_raw_symbol);
      const sellVenueKey = formatVenueKey(item.route.sell_exchange, item.route.sell_hl_dex, item.route.sell_raw_symbol);
      return matchesWithAliasGroups(
        [
          item.symbol,
          item.route.symbol,
          item.route.buy_exchange,
          item.route.sell_exchange,
          buyVenueKey,
          formatVenueShort(buyVenueKey),
          sellVenueKey,
          formatVenueShort(sellVenueKey),
          item.route.buy_raw_symbol,
          item.route.sell_raw_symbol
        ],
        kw,
        aliasGroups
      );
    };

    if (queueTab === "actionable") {
      return unifiedActionable.entries.filter((entry) => {
        if (queueCrackOnly && !(Array.isArray(entry.signal.structural_cracks) && entry.signal.structural_cracks.length > 0)) {
          return false;
        }
        if (unifiedSourceFilter === "all" && hideLegacyOnly && entry.source === "legacy_only") {
          return false;
        }
        if (unifiedSourceFilter !== "all" && entry.source !== unifiedSourceFilter) {
          return false;
        }
        return matchesSearchAndStrategy(entry.signal);
      });
    }

    const list = queueTab === "pinned" ? pinnedQueue : watchQueue;
    return list.filter(matchesSearchAndStrategy).map((sig) => ({
      signal: sig,
      source: "legacy_plain" as const,
      routeKey: getSignalRouteKey(sig),
      isSyntheticV23: sig.signal_id.startsWith("v23:"),
      blockedHit: null,
      matchedHit: null,
      addedHit: null
    }));
  }, [queueTab, unifiedActionable.entries, queueCrackOnly, unifiedSourceFilter, hideLegacyOnly, watchQueue, pinnedQueue, strategyFilter, searchKeyword, aliasGroups]);

  // 4 列全大白话盘口深度表（已删除 VWAP、费用/资费、扣费净差）
  const depthColumns: ColumnsType<TriageDepthTier> = [
    {
      title: "单笔开仓金额",
      dataIndex: "notional_usdt",
      key: "notional_usdt",
      render: (v: number) => <strong className="triage-mono">{v.toLocaleString()} U</strong>
    },
    {
      title: (
        <Tooltip title="按当前真实 20 档挂单吃单后的平均成交价差">
          <span className="triage-help-th">
            实际能拿到的价差 <QuestionCircleOutlined />
          </span>
        </Tooltip>
      ),
      dataIndex: "executable_open_pct",
      key: "exec",
      align: "right",
      render: (v: number | null) => <strong className="triage-mono">{fmtSignedPct(v)}</strong>
    },
    {
      title: (
        <Tooltip title="比买一/卖一多损耗掉的吃单滑点">
          <span className="triage-help-th">
            吃单滑点 <QuestionCircleOutlined />
          </span>
        </Tooltip>
      ),
      dataIndex: "slippage_loss_pct",
      key: "slip",
      align: "right",
      render: (v: number | null) => {
        if (!isFiniteNum(v)) return <span className="triage-mono">—</span>;
        const abs = Math.abs(v);
        return (
          <Typography.Text type="secondary" className="triage-mono">
            {abs < 0.005 ? "0.00%" : `-${abs.toFixed(2)}%`}
          </Typography.Text>
        );
      }
    },
    {
      title: "能否一次吃满",
      key: "fill",
      align: "right",
      render: (_, r) => (
        <Tag color={r.fully_filled ? "green" : "orange"} style={{ marginInlineEnd: 0 }}>
          {r.fully_filled ? "可吃满" : `仅够 ${Math.round(Math.min(r.buy_filled_usdt, r.sell_filled_usdt))} U`}
        </Tag>
      )
    }
  ];

  // 5 列全大白话跨所报价与指数对比表（全部统一 %，彻底消灭 bp）
  const anchorColumns: ColumnsType<VenueAnchorEntry> = [
    {
      title: "交易所",
      key: "ex",
      render: (_, r) => (
        <Space size={4} wrap>
          <strong>{r.exchange}</strong>
          {r.is_buy_leg ? <Tag color="green" style={{ marginInlineEnd: 0 }}>买</Tag> : null}
          {r.is_sell_leg ? <Tag color="red" style={{ marginInlineEnd: 0 }}>卖</Tag> : null}
          {r.market_type === "spot" ? <Tag style={{ marginInlineEnd: 0 }}>现货</Tag> : null}
          {r.dex ? <Tag color="cyan" style={{ marginInlineEnd: 0 }}>{r.dex}</Tag> : null}
          {r.excluded_from_anchor ? <Tag color="default" style={{ marginInlineEnd: 0 }}>不计参考</Tag> : null}
        </Space>
      )
    },
    {
      title: "合约价",
      dataIndex: "mid",
      key: "mid",
      align: "right",
      render: (v: number) => <span className="triage-mono">{fmtGatePrice(v)}</span>
    },
    {
      title: (
        <Tooltip title="该所合约价格相对所有交易所中位价是偏低(便宜)还是偏高(贵)">
          <span className="triage-help-th">
            较别家贵/便宜 <QuestionCircleOutlined />
          </span>
        </Tooltip>
      ),
      key: "dev_pct",
      align: "right",
      render: (_, r) => {
        const devPct = isFiniteNum(r.dev_from_median_pct)
          ? r.dev_from_median_pct
          : isFiniteNum(r.dev_from_median_bps)
            ? r.dev_from_median_bps / 100.0
            : null;
        if (!isFiniteNum(devPct)) return <span className="triage-mono">—</span>;
        if (Math.abs(devPct) < 0.005) {
          return <Typography.Text type="secondary" className="triage-mono">0.00% (中位)</Typography.Text>;
        }
        const significant = Math.abs(devPct) >= 0.15;
        const tone = significant ? (devPct < 0 ? "success" : "danger") : "secondary";
        return (
          <Typography.Text strong={significant} type={tone} className="triage-mono">
            {devPct < 0 ? `便宜 ${Math.abs(devPct).toFixed(2)}%` : `贵 ${devPct.toFixed(2)}%`}
          </Typography.Text>
        );
      }
    },
    {
      title: (
        <Tooltip title="该所自己算的现货参考价；如果唯独某所和别人不同，说明它的指数成分异常">
          <span className="triage-help-th">
            现货指数价 <QuestionCircleOutlined />
          </span>
        </Tooltip>
      ),
      key: "index_price",
      align: "right",
      render: (_, r) => {
        if (!isFiniteNum(r.index_price)) return <span className="triage-mono">—</span>;
        const idxDev = r.index_dev_from_median_pct;
        const outlier = isFiniteNum(idxDev) && Math.abs(idxDev) >= 0.3;
        return (
          <Typography.Text strong={outlier} type={outlier ? "danger" : undefined} className="triage-mono">
            {fmtGatePrice(r.index_price)}
            {outlier ? ` (${idxDev > 0 ? "高" : "低"} ${Math.abs(idxDev).toFixed(1)}%)` : ""}
          </Typography.Text>
        );
      }
    },
    {
      title: (
        <Tooltip title="合约价相对自家现货指数价的涨跌百分比：负数=贴水，正数=溢价">
          <span className="triage-help-th">
            较现货升贴水 <QuestionCircleOutlined />
          </span>
        </Tooltip>
      ),
      key: "premium_pct",
      align: "right",
      render: (_, r) => {
        if (!isFiniteNum(r.premium_pct)) return <span className="triage-mono">—</span>;
        if (Math.abs(r.premium_pct) < 0.01) {
          return <Typography.Text type="secondary" className="triage-mono">平水 0.00%</Typography.Text>;
        }
        const notable = Math.abs(r.premium_pct) >= 1.0;
        return (
          <Typography.Text
            strong={notable}
            type={notable ? "warning" : undefined}
            className="triage-mono"
          >
            {r.premium_pct < 0 ? `贴水 ${r.premium_pct.toFixed(2)}%` : `溢价 +${r.premium_pct.toFixed(2)}%`}
          </Typography.Text>
        );
      }
    }
  ];

  const existingCardColumns: ColumnsType<AstroExistingCardBrief> = [
    {
      title: "卡片 / 类型",
      key: "name",
      render: (_, c) => (
        <Space size={4} wrap>
          <strong>{c.name || "—"}</strong>
          <Tag>{c.type || "—"}</Tag>
          {c.id && lastConfirmedCardId && c.id === lastConfirmedCardId ? (
            <Tag color="green">刚建好 · {c.id}</Tag>
          ) : null}
        </Space>
      )
    },
    {
      title: "路线",
      key: "route",
      render: (_, c) => `${c.buyEx || "—"} → ${c.sellEx || "—"}`
    },
    {
      title: "运行态",
      key: "status",
      render: (_, c) => (
        <Space size={4}>
          <Tag color={c.status ? "green" : "default"}>{c.status ? "运行" : "暂停"}</Tag>
          <Tag color={c.disableOpen ? "blue" : "orange"}>{c.disableOpen ? "禁开" : "可开"}</Tag>
        </Space>
      )
    },
    {
      title: "开 / 平阈值",
      key: "pos",
      align: "right",
      render: (_, c) => <span className="triage-mono">{String(c.openPosition ?? "—")} / {String(c.closePosition ?? "—")}</span>
    },
    {
      title: "持仓 (A / B)",
      key: "hold",
      align: "right",
      render: (_, c) => <span className="triage-mono">{String(c.aExPosition ?? "0")} / {String(c.bExPosition ?? "0")}</span>
    }
  ];

  const conflictAction = dossier?.astro_context.conflict_preview?.action;
  const recommended = dossier?.astro_context.recommended_params ?? null;
  const hasPreloadedDraft = Boolean(selectedDraft && activeQuery?.draft_id === selectedDraft.draft_id);
  const primaryCtaDisabled = Boolean(
    !dossier
    || dossierLoading
    || inlineCardModalActive
    || (!hasPreloadedDraft
      && (conflictAction === "BLOCKED_ACTIVE_OR_HOLDING" || !recommended?.can_create_paused))
  );

  const inlineWebCards = useMemo<WebAstroCard[]>(() => {
    const raw = dossier?.astro_context.same_symbol_cards ?? [];
    const projected: WebAstroCard[] = [];
    for (const item of raw) {
      const cid = item.id ?? null;
      const card = (cid && mutatedCardsOverlay[cid]) || item.web_card || null;
      if (card) projected.push(card);
    }
    return projected;
  }, [dossier?.astro_context.same_symbol_cards, mutatedCardsOverlay]);

  const inlineWebCardsAvailable =
    (dossier?.astro_context.same_symbol_cards.length ?? 0) > 0
    && inlineWebCards.length === (dossier?.astro_context.same_symbol_cards.length ?? 0);

  const inlineDetailCard = useMemo(
    () => (inlineDetailCardId ? inlineWebCards.find((c) => c.id === inlineDetailCardId) ?? null : null),
    [inlineDetailCardId, inlineWebCards]
  );

  const liveInlineEditCard = useMemo(
    () => (inlineEditCard?.id ? inlineWebCards.find((c) => c.id === inlineEditCard.id) ?? inlineEditCard : inlineEditCard),
    [inlineEditCard, inlineWebCards]
  );

  const conflictTargetWebCard = useMemo(() => {
    const targetId = dossier?.astro_context.conflict_preview?.existing_card_id;
    if (targetId) {
      const exact = inlineWebCards.find((c) => c.id === targetId);
      if (exact) return exact;
    }
    return inlineWebCards[0] ?? null;
  }, [dossier?.astro_context.conflict_preview?.existing_card_id, inlineWebCards]);

  const handleInlineCardMutated = useCallback(
    (nextCard: WebAstroCard, meta?: { previousCard?: WebAstroCard; warning?: string | null }) => {
      if (nextCard.id) {
        setMutatedCardsOverlay((prev) => ({ ...prev, [nextCard.id!]: nextCard }));
      }
      if (astroCardsStore.hasSubscribers() || astroCardsStore.getSnapshot().fetchedAtMs !== null) {
        astroCardsStore.replaceCard(nextCard);
      }
      const bucketChanged =
        meta?.previousCard !== undefined
        && cardConflictBucket(meta.previousCard) !== cardConflictBucket(nextCard);
      if (bucketChanged && activeQueryRef.current) {
        void loadDossier(activeQueryRef.current, { forceRefresh: true, silent: true });
      }
    },
    [loadDossier]
  );

  const openAstroCardsPage = useCallback((cardId?: string | null) => {
    const url = new URL("/", window.location.origin);
    url.searchParams.set("page", "astro-cards");
    if (cardId) url.searchParams.set("card_id", cardId);
    window.history.pushState({}, "", `${url.pathname}${url.search}`);
    window.dispatchEvent(new Event("taoli1:navigate"));
  }, []);
  const primaryCtaLabel = selectedDraft?.source === "event_intel_hmac"
    ? "审阅静态暂停卡草案"
    : hasPreloadedDraft
      ? "查看/确认选中草案"
      : conflictAction === "UPDATE_PAUSED_EMPTY"
        ? "查看/更新暂停卡"
        : "一键建暂停卡";

  // 跨所报价与指数对比卡片的大白话状态徽章
  const anchorBadge = useMemo<{ text: string; color: string } | null>(() => {
    if (!dossier) return null;
    const va = dossier.venue_anchor;
    if (isFiniteNum(va.index_max_gap_pct) && va.index_max_gap_pct >= 0.5) {
      const worst = [...va.ladder]
        .filter(
          (e) =>
            e.market_type === "future"
            && !e.excluded_from_anchor
            && isFiniteNum(e.index_dev_from_median_pct)
        )
        .sort((a, b) => Math.abs(b.index_dev_from_median_pct!) - Math.abs(a.index_dev_from_median_pct!))[0];
      if (worst && isFiniteNum(worst.index_dev_from_median_pct)) {
        const dir = worst.index_dev_from_median_pct > 0 ? "偏高" : "偏低";
        return {
          text: `${worst.exchange} 指数${dir} ${Math.abs(worst.index_dev_from_median_pct).toFixed(2)}%`,
          color: "red"
        };
      }
      return { text: `各所指数相差 ${va.index_max_gap_pct.toFixed(2)}%`, color: "red" };
    }
    if (va.outlier_leg === "buy" && isFiniteNum(va.buy_dev_bps)) {
      const pct = va.buy_dev_bps / 100.0;
      return {
        text: `${dossier.route.buy_exchange} 合约${pct < 0 ? "便宜" : "贵"} ${Math.abs(pct).toFixed(2)}%`,
        color: "green"
      };
    }
    if (va.outlier_leg === "sell" && isFiniteNum(va.sell_dev_bps)) {
      const pct = va.sell_dev_bps / 100.0;
      return {
        text: `${dossier.route.sell_exchange} 合约${pct > 0 ? "贵" : "便宜"} ${Math.abs(pct).toFixed(2)}%`,
        color: "green"
      };
    }
    if (va.outlier_leg === "both") return { text: "双腿均偏离别家", color: "orange" };
    if (va.outlier_leg === "none") return { text: "各所报价接近", color: "default" };
    return { text: "参考所不足", color: "default" };
  }, [dossier]);

  // 顶栏「静音 / 拉黑 ▾」分组菜单（支持 Hyperliquid 子 DEX 精确屏蔽与整所屏蔽）
  const muteMenuItems = useMemo<MenuProps["items"]>(() => {
    if (!dossier) return [];
    const normSym = normalizeMuteSymbolClient(dossier.route.symbol);
    const mutedExRules = mutes
      .filter((m) => isExchangeMuteItem(m))
      .map((m) => (m.exchange || m.buy_exchange || "").toLowerCase())
      .filter(Boolean);
    const mutedExSymRules = mutes
      .filter(
        (m) =>
          isExchangeSymbolMuteItem(m)
          && m.permanent
          && m.both_directions
          && normalizeMuteSymbolClient(m.symbol) === normSym
      )
      .map((m) => exchangeSymbolMuteVenue(m))
      .filter(Boolean);
    const buyEx = dossier.route.buy_exchange.toLowerCase();
    const sellEx = dossier.route.sell_exchange.toLowerCase();
    const buyVenueKey = formatVenueKey(buyEx, dossier.route.buy_hl_dex, dossier.route.buy_raw_symbol);
    const sellVenueKey = formatVenueKey(sellEx, dossier.route.sell_hl_dex, dossier.route.sell_raw_symbol);
    const isVenueGlobalBlocked = (venueKey: string) =>
      defaultExcludedExchanges.includes(venueKey.split(":")[0])
      || mutedExRules.some((rule) =>
        rule === venueKey || (rule === "hyperliquid" && venueKey.startsWith("hyperliquid:"))
      );
    const isVenueSymBlocked = (venueKey: string) =>
      isVenueGlobalBlocked(venueKey)
      || mutedExSymRules.some((rule) =>
        rule === venueKey || (rule === "hyperliquid" && venueKey.startsWith("hyperliquid:"))
      );
    const legVenueKeys = Array.from(new Set([buyVenueKey, sellVenueKey]));
    const hasHlSubDex = legVenueKeys.some((vk) => vk.startsWith("hyperliquid:"));
    const buyExLabel = formatVenueShort(buyVenueKey);
    const sellExLabel = formatVenueShort(sellVenueKey);

    return [
      {
        type: "group",
        label: `本交易对（单向 ${buyExLabel} → ${sellExLabel}）`,
        children: [
          {
            key: "mute_uni_24h",
            label: (
              <span className="triage-mute-menu-row">
                <span>屏蔽本交易对 24h</span>
                <Typography.Text type="secondary" style={{ fontSize: 11 }}>单向</Typography.Text>
              </span>
            ),
            onClick: () => void handleMuteSingleDirectionRoute(dossier.route.symbol, buyVenueKey, sellVenueKey, 24, false)
          },
          {
            key: "mute_uni_custom",
            label: (
              <span className="triage-mute-menu-row">
                <span>本交易对定时静音...</span>
                <Typography.Text type="secondary" style={{ fontSize: 11 }}>1–8760h</Typography.Text>
              </span>
            ),
            onClick: () => openCustomRouteMuteModal(dossier.route.symbol, buyVenueKey, sellVenueKey, 24)
          },
          {
            key: "mute_uni_perm",
            danger: true,
            label: (
              <span className="triage-mute-menu-row">
                <span>永久屏蔽本交易对</span>
                <Typography.Text type="secondary" style={{ fontSize: 11 }}>黑名单</Typography.Text>
              </span>
            ),
            onClick: () => void handleMuteSingleDirectionRoute(dossier.route.symbol, buyVenueKey, sellVenueKey, null, true)
          }
        ]
      },
      { type: "divider" },
      {
        type: "group",
        label: "临时静音（单条路线）",
        children: [
          {
            key: "mute_2h",
            label: (
              <span className="triage-mute-menu-row">
                <span>静音 2h</span>
                <Typography.Text type="secondary" style={{ fontSize: 11 }}>双方向</Typography.Text>
              </span>
            ),
            onClick: () => void handleMute("2h")
          },
          {
            key: "mute_24h",
            label: (
              <span className="triage-mute-menu-row">
                <span>静音 24h</span>
                <Typography.Text type="secondary" style={{ fontSize: 11 }}>双方向</Typography.Text>
              </span>
            ),
            onClick: () => void handleMute("24h")
          }
        ]
      },
      { type: "divider" },
      {
        type: "group",
        label: "整币定时静音（不拦持仓告警）",
        children: [
          {
            key: "mute_sym_24h",
            label: (
              <span className="triage-mute-menu-row">
                <span>整币静音 24h</span>
                <Typography.Text type="secondary" style={{ fontSize: 11 }}>全部路线</Typography.Text>
              </span>
            ),
            onClick: () => void handleMuteWholeSymbol(dossier.route.symbol, 24, false)
          },
          {
            key: "mute_sym_72h",
            label: (
              <span className="triage-mute-menu-row">
                <span>整币静音 72h</span>
                <Typography.Text type="secondary" style={{ fontSize: 11 }}>全部路线</Typography.Text>
              </span>
            ),
            onClick: () => void handleMuteWholeSymbol(dossier.route.symbol, 72, false)
          },
          {
            key: "mute_sym_custom",
            label: (
              <span className="triage-mute-menu-row">
                <span>整币自定义时长...</span>
                <Typography.Text type="secondary" style={{ fontSize: 11 }}>1–8760h</Typography.Text>
              </span>
            ),
            onClick: () => openCustomMuteModal(dossier.route.symbol, 24)
          }
        ]
      },
      { type: "divider" },
      {
        type: "group",
        label: "路线 / 本币永久拉黑",
        children: [
          {
            key: "perm_route",
            danger: true,
            label: `永久拉黑路线 (${buyExLabel}↔${sellExLabel})`,
            onClick: () => void handleMute("perm_route")
          },
          {
            key: "perm_symbol",
            danger: true,
            label: `拉黑整币 (${dossier.route.symbol})`,
            onClick: () => void handleMute("perm_symbol")
          },
          ...legVenueKeys.map((vk) => {
            const blocked = isVenueSymBlocked(vk);
            const labelShort = formatVenueShort(vk);
            return {
              key: `perm_ex_sym:${vk}`,
              danger: !blocked,
              disabled: blocked,
              label: blocked ? `${labelShort}·本币已屏蔽` : `仅拉黑 ${labelShort} 本币`,
              onClick: () => void handleMuteExchangeSymbol(vk, dossier.route.symbol)
            };
          }),
          ...(hasHlSubDex
            ? [
                {
                  key: "perm_ex_sym:hyperliquid",
                  danger: !isVenueSymBlocked("hyperliquid"),
                  disabled: isVenueSymBlocked("hyperliquid"),
                  label: isVenueSymBlocked("hyperliquid") ? "hl 整所·本币已屏蔽" : "仅拉黑 hl 整所本币",
                  onClick: () => void handleMuteExchangeSymbol("hyperliquid", dossier.route.symbol)
                }
              ]
            : [])
        ]
      },
      { type: "divider" },
      {
        type: "group",
        label: "整所 / 子 DEX 全局拉黑（不中断采集）",
        children: [
          ...legVenueKeys.map((vk) => {
            const blocked = isVenueGlobalBlocked(vk);
            const labelShort = formatVenueShort(vk);
            return {
              key: `perm_ex:${vk}`,
              danger: !blocked,
              disabled: blocked,
              label: blocked ? `${labelShort} 已屏蔽` : `拉黑 ${labelShort}（全部标的）`,
              onClick: () => void handleMuteExchange(vk)
            };
          }),
          ...(hasHlSubDex
            ? [
                {
                  key: "perm_ex:hyperliquid",
                  danger: !isVenueGlobalBlocked("hyperliquid"),
                  disabled: isVenueGlobalBlocked("hyperliquid"),
                  label: isVenueGlobalBlocked("hyperliquid") ? "hl 整所已屏蔽" : "拉黑整个 hl（全部子 DEX）",
                  onClick: () => void handleMuteExchange("hyperliquid")
                }
              ]
            : [])
        ]
      }
    ];
  }, [dossier, mutes, defaultExcludedExchanges]);

  const latestIndexChange = indexChanges[0] ?? null;
  const changedExchangesSet = useMemo(
    () => new Set(indexChanges.map((c) => c.exchange.toLowerCase())),
    [indexChanges]
  );

  const dossierRouteKey = dossier
    ? `${dossier.route.symbol}|${dossier.route.buy_exchange}|${dossier.route.buy_market_type}|${dossier.route.buy_raw_symbol ?? ""}|${dossier.route.sell_exchange}|${dossier.route.sell_market_type}|${dossier.route.sell_raw_symbol ?? ""}|${dossier.route.buy_hl_dex ?? ""}|${dossier.route.sell_hl_dex ?? ""}`
    : "";

  useEffect(() => {
    setTransferDetailsOpen(false);
    setReviewExpanded(false);
  }, [dossierRouteKey]);

  const fundingModel = useMemo(
    () =>
      dossier
        ? buildTriageFundingModel({
            analysis: dossier.equilibrium_analysis,
            regime: dossier.regime_analysis,
            venueAnchor: dossier.venue_anchor,
            openSpreadPct: dossier.route.open_spread_pct,
            fundingEvents: dossier.funding_and_events,
            route: dossier.route
          })
        : null,
    [dossier]
  );

  const reviewBundle = useMemo(() => {
    if (!dossier) {
      return {
        delistAlerts: [] as TriageDossierResponse["verdict"]["hard_flags"],
        hardFlags: [] as TriageDossierResponse["verdict"]["hard_flags"],
        regimeTag: null as { label: string; color: string; tone: "error" | "success" | "info" | "warning" } | null,
        reviewItems: [] as Array<{
          key: string;
          tag: string;
          tagColor: string;
          title: string;
          detail: string;
          isWarning: boolean;
          countsTowardTotal: boolean;
        }>,
        reviewWarningCount: 0,
        totalAlertCount: 0
      };
    }

    const delistSeen = new Set<string>();
    const delistAlerts = [...dossier.verdict.hard_flags, ...dossier.verdict.soft_warnings].filter((f) => {
      if (f.code !== "DELISTING_ANNOUNCED") return false;
      const dedupKey = `${f.title}|${f.detail}`;
      if (delistSeen.has(dedupKey)) return false;
      delistSeen.add(dedupKey);
      return true;
    });

    const hardFlags = dossier.verdict.hard_flags.filter(
      (f) => f.code !== "DELISTING_ANNOUNCED" && f.code !== "DIVIDEND_WINDOW" && f.code !== "DIVIDEND_PREPRICE_SUSPECT"
    );
    const hardCodeSet = new Set(hardFlags.map((f) => f.code));
    const hardIdentitySet = new Set(hardFlags.map((f) => `${f.code}|${f.title}`));
    const softWarnings = dossier.verdict.soft_warnings.filter(
      (f) => f.code !== "DELISTING_ANNOUNCED" && f.code !== "DIVIDEND_WINDOW" && f.code !== "DIVIDEND_PREPRICE_SUSPECT"
    );
    const dividendGuard = dossier.funding_and_events?.dividend_guard ?? null;
    const dividendFlag =
      dossier.verdict.soft_warnings.find(
        (f) => f.code === "DIVIDEND_WINDOW" || f.code === "DIVIDEND_PREPRICE_SUSPECT"
      ) ?? null;

    const regime = dossier.regime_analysis ?? null;
    const regimeTag = regime
      ? {
          label: regime.label,
          color:
            regime.code === "PRICED_IN_FUNDING_TRAP"
              ? "red"
              : regime.code === "PREMIUM_COLLAPSE_LAG" || regime.code === "PURE_SPREAD_IMPULSE"
                ? "green"
                : regime.code === "PREMIUM_SURGE_LAG"
                  ? "blue"
                  : "orange",
          tone: (
            regime.code === "PRICED_IN_FUNDING_TRAP"
              ? "error"
              : regime.code === "PREMIUM_COLLAPSE_LAG" || regime.code === "PURE_SPREAD_IMPULSE"
                ? "success"
                : regime.code === "PREMIUM_SURGE_LAG"
                  ? "info"
                  : "warning"
          ) as "error" | "success" | "info" | "warning"
        }
      : null;

    const reviewItems: Array<{
      key: string;
      tag: string;
      tagColor: string;
      title: string;
      detail: string;
      isWarning: boolean;
      countsTowardTotal: boolean;
    }> = [];

    const consumedSoftIdx = new Set<number>();
    if (regime && regimeTag) {
      let mergedDetail = "";
      if (regime.code === "FUNDING_INTERVAL_CHANGE") {
        const matchIdx = softWarnings.findIndex((w) => w.code === "FUNDING_RULE_CHANGE_NOTICE");
        if (matchIdx >= 0) {
          consumedSoftIdx.add(matchIdx);
          const matched = softWarnings[matchIdx];
          if (matched.detail && matched.detail !== regime.headline) {
            mergedDetail = matched.detail;
          }
        }
      }
      const isWarning = regimeTag.tone === "warning" || regimeTag.tone === "error";
      const dupHard = hardCodeSet.has(regime.code);
      reviewItems.push({
        key: `regime-${regime.code}`,
        tag: regimeTag.label,
        tagColor: regimeTag.color,
        title: regime.headline,
        detail: mergedDetail,
        isWarning,
        countsTowardTotal: isWarning && !dupHard
      });
    }

    softWarnings.forEach((flag, idx) => {
      if (consumedSoftIdx.has(idx)) return;
      if (hardIdentitySet.has(`${flag.code}|${flag.title}`)) return;
      reviewItems.push({
        key: `w-${flag.code}-${idx}`,
        tag: "提醒",
        tagColor: "orange",
        title: flag.title,
        detail: flag.detail && flag.detail !== flag.title ? flag.detail : "",
        isWarning: true,
        countsTowardTotal: true
      });
    });

    const reviewWarningCount = reviewItems.filter((item) => item.countsTowardTotal).length;
    const hasDividendAlert = Boolean((dividendGuard && dividendGuard.triggered) || dividendFlag);
    const totalAlertCount = hardFlags.length + delistAlerts.length + (hasDividendAlert ? 1 : 0) + reviewWarningCount;

    return {
      delistAlerts,
      dividendGuard,
      dividendFlag,
      hardFlags,
      regimeTag,
      reviewItems,
      reviewWarningCount,
      totalAlertCount
    };
  }, [dossier]);

  const transferNoticeByExchange = useMemo(() => {
    const out = new Map<string, string>();
    const anns = dossier?.funding_and_events?.recent_announcements ?? [];
    for (const ann of anns) {
      const ex = (ann.exchange || "").trim().toLowerCase();
      if (!ex || out.has(ex)) continue;
      if (TRANSFER_NOTICE_RE.test(ann.title || "")) {
        out.set(ex, ann.title);
      }
    }
    return out;
  }, [dossier?.funding_and_events?.recent_announcements]);

  const bookWidthPct =
    dossier && isFiniteNum(dossier.route.open_spread_pct) && isFiniteNum(dossier.route.close_spread_pct)
      ? Math.max(0, dossier.route.close_spread_pct - dossier.route.open_spread_pct)
      : null;

  const isFundingCarryStrategy = dossier?.verdict.strategy_type === "FUNDING_CARRY";
  const actualBookDepthUsdt = useMemo(() => {
    if (!dossier) return null;
    const dl = dossier.depth_ladder;
    if (isFiniteNum(dl.min_depth_usdt)) return dl.min_depth_usdt;
    if (isFiniteNum(dl.buy_depth_usdt) && isFiniteNum(dl.sell_depth_usdt)) {
      return Math.min(dl.buy_depth_usdt, dl.sell_depth_usdt);
    }
    const maxTierFilled = dl.tiers.reduce<number | null>((acc, tier) => {
      if (!isFiniteNum(tier.buy_filled_usdt) || !isFiniteNum(tier.sell_filled_usdt)) return acc;
      const filled = Math.min(tier.buy_filled_usdt, tier.sell_filled_usdt);
      return acc === null ? filled : Math.max(acc, filled);
    }, null);
    if (maxTierFilled !== null) return maxTierFilled;
    return dl.status === "ok" && isFiniteNum(dl.max_positive_edge_usdt) && dl.max_positive_edge_usdt > 0
      ? dl.max_positive_edge_usdt
      : null;
  }, [dossier]);

  const pageClassName = [
    "page",
    "triage-page",
    stealthMode ? "is-stealth" : "",
    hideDetail ? "is-detail-hidden" : "",
    queueOnlyMode ? "is-queue-only" : ""
  ].filter(Boolean).join(" ");

  return (
    <div className={pageClassName} data-queue-only={queueOnlyMode ? "true" : "false"} data-stealth={stealthMode ? "true" : "false"}>
      {!queueOnlyMode ? (
      <header className="triage-topbar">
        <div className="triage-topbar-left">
          <Typography.Title level={4} style={{ margin: 0 }}>
            <RadarChartOutlined style={{ marginRight: 8 }} />
            {stealthMode ? "Monitor Console" : "半自动套利 · 一屏研判台"}
          </Typography.Title>
          {renderEventIntelHealthTag(intelHealth)}
          <Tag color={stealthMode ? "default" : "blue"}>执行端：Astro 安全暂停卡（不自动开仓）</Tag>
          {huiceShadow?.enabled ? (
            <Tooltip
              title={`Huice v2.3 (${huiceShadow.mode}) | ${huiceShadow.summary.session} · ${huiceShadow.summary.settle_tier} | Bybit*PERP ${huiceShadow.summary.bybit_perp_count} · BN*USDC ${huiceShadow.summary.binance_usdc_count} · Lighter ${huiceShadow.summary.lighter_count} | ${huiceShadow.summary.legacy_params_hash} vs ${huiceShadow.summary.v23_params_hash}（点击切到左侧 v2.3 队列）`}
            >
              <button
                type="button"
                className={`triage-v23-topbar-badge${huiceShadow.mode === "active" ? " is-active" : ""}${queueTab === "v23" ? " is-current" : ""}`}
                data-testid="topbar-huice-v23-badge"
                onClick={() => setQueueTab("v23")}
              >
                {huiceShadow.mode === "active" ? "v2.3 接管" : "v2.3 影子"} · 拦{huiceShadow.summary.legacy_only_blocked_count} / 双{huiceShadow.summary.both_matched_count} / 增{huiceShadow.summary.v23_only_added_count}
              </button>
            </Tooltip>
          ) : null}
          {activeSentinels.length > 0 ? (
            <button
              type="button"
              className="triage-sentinel-topbar-badge"
              data-testid="topbar-sentinel-badge"
              onClick={() => setSentinelDrawerOpen(true)}
            >
              🚨 哨兵中:{" "}
              {activeSentinels
                .slice(0, 3)
                .map((s) => s.symbol)
                .join(" / ")}
              {activeSentinels.length > 3 ? ` +${activeSentinels.length - 3}` : ""}
            </button>
          ) : null}
        </div>
        <div className="triage-topbar-right">
          <Button
            icon={<AlertOutlined />}
            data-testid="topbar-sentinel-btn"
            onClick={() => setSentinelDrawerOpen(true)}
          >
            变盘哨兵{activeSentinels.length > 0 ? ` (${activeSentinels.length})` : ""}
          </Button>
          <Button
            data-testid="topbar-ambush-btn"
            onClick={() => setAmbushDrawerOpen(true)}
          >
            🎯 埋伏池{ambushSummaryCount > 0 ? ` (${ambushSummaryCount})` : ""}
          </Button>
          <Button
            icon={<HistoryOutlined />}
            data-testid="topbar-snapshots-btn"
            onClick={() => setSnapshotDrawerOpen(true)}
          >
            快照回溯
          </Button>
          <Button
            icon={<StopOutlined />}
            onClick={() => setMutesDrawerOpen(true)}
          >
            黑名单/屏蔽{mutes.length > 0 ? ` (${mutes.length})` : ""}
          </Button>
          <Button
            icon={<ReloadOutlined />}
            loading={signalsLoading}
            onClick={() => void loadSignals()}
          >
            刷新队列
          </Button>
          {!hideDetail && dossier ? (
            <>
              <Tooltip title="开启后每 10 秒静默刷新当前研判盘口与资费溢价（打开建卡抽屉或切到后台时自动暂停）">
                <Space size={6} align="center" style={{ padding: "0 4px" }}>
                  <Switch
                    size="small"
                    aria-label="详情自动刷新10s"
                    checked={dossierAutoRefresh}
                    onChange={setDossierAutoRefresh}
                  />
                  <Typography.Text style={{ fontSize: 12 }}>
                    自动刷新 10s{dossierAutoRefresh && (drawerOpen || mutesDrawerOpen || sentinelDrawerOpen || snapshotDrawerOpen || ambushDrawerOpen) ? "（暂停）" : ""}
                  </Typography.Text>
                </Space>
              </Tooltip>
              <Button
                icon={<SyncOutlined />}
                loading={dossierLoading}
                onClick={() => void loadDossier(activeQuery, { forceRefresh: true })}
              >
                强刷实时盘口
              </Button>
            </>
          ) : null}
        </div>
      </header>
      ) : null}

      {signalsError ? (
        <Alert
          className="triage-signals-error-alert"
          type="warning"
          showIcon
          message={`信号队列刷新异常：${signalsError}`}
          action={
            <Button size="small" onClick={() => void loadSignals()}>
              重试
            </Button>
          }
        />
      ) : null}

      <div className={`triage-layout${hideDetail ? " is-detail-hidden" : ""}`}>
        {/* 左侧：活跃机会队列 / 观察池 / 近期草案 */}
        <Card
          className="triage-queue-card"
          size="small"
          title={
            queueOnlyMode ? (
              <span className="triage-queue-title-wrap">
                <span>{stealthMode ? "Monitor Queue" : "机会队列"}</span>
                {queueLastUpdatedMs !== null ? (
                  <span
                    className="triage-queue-heartbeat"
                    data-testid="triage-queue-heartbeat"
                    title="每 3s 自动刷新（最小化时暂停）"
                  >
                    {formatClockHms(queueLastUpdatedMs)}
                  </span>
                ) : null}
              </span>
            ) : (
              stealthMode ? "Monitor Queue" : "机会与草案队列"
            )
          }
          extra={
            <div className="triage-queue-actions">
              <button
                type="button"
                className={`triage-queue-tool-btn${stealthMode ? " is-active" : ""}`}
                data-testid="triage-stealth-toggle"
                aria-pressed={stealthMode}
                title="切换素色低调模式（灰黑等宽紧凑排版，持久化保存）"
                onClick={toggleStealthMode}
              >
                {stealthMode ? "素色" : "彩标"}
              </button>
              <button
                type="button"
                className={`triage-queue-tool-btn triage-queue-bell-btn${newSymbolMode !== "visual_only" ? " is-active" : ""}`}
                data-testid="triage-new-symbol-bell"
                aria-label="切换新标的提醒方式"
                title={
                  newSymbolMode === "visual_only"
                    ? "新标的提醒：仅静默视觉（点击切换轻提示音）"
                    : newSymbolMode === "visual_sound"
                      ? "新标的提醒：视觉 + 轻提示音（点击切换桌面气泡）"
                      : "新标的提醒：视觉 + 桌面气泡（点击切换仅静默视觉）"
                }
                onClick={cycleNewSymbolMode}
              >
                <BellOutlined />
                <span>{newSymbolMode === "visual_only" ? "静" : newSymbolMode === "visual_sound" ? "音" : "弹"}</span>
              </button>
              {queueOnlyMode && desktopShell ? (
                <button
                  type="button"
                  className={`triage-queue-tool-btn triage-queue-pin-btn${queuePinned ? " is-active is-pinned" : ""}`}
                  data-testid="triage-queue-pin-btn"
                  aria-pressed={queuePinned}
                  aria-label={queuePinned ? "取消队列小窗置顶" : "置顶队列小窗"}
                  title={queuePinned ? "已置顶（点击取消 · 全局显隐 Alt+1）" : "钉在最前端（全局显隐 Alt+1）"}
                  onClick={triggerDesktopQueuePinToggle}
                >
                  {queuePinned ? <PushpinFilled /> : <PushpinOutlined />}
                </button>
              ) : null}
              {queueOnlyMode ? (
                <>
                  <button
                    type="button"
                    className={`triage-queue-tool-btn${queueAmbushView ? " is-active" : ""}`}
                    data-testid="triage-queue-ambush-btn"
                    aria-pressed={queueAmbushView}
                    aria-label="结构埋伏池"
                    title="切入 🎯 结构埋伏池（A+B 双剧本）"
                    onClick={() => {
                      setQueueAmbushView((prev) => {
                        const next = !prev;
                        if (next) setQueueSnapshotView(false);
                        return next;
                      });
                    }}
                  >
                    🎯{ambushSummaryCount > 0 ? ` ${ambushSummaryCount}` : ""}
                  </button>
                  <button
                    type="button"
                    className={`triage-queue-tool-btn${queueSnapshotView ? " is-active" : ""}`}
                    data-testid="triage-queue-snapshots-btn"
                    aria-pressed={queueSnapshotView}
                    aria-label="待判快照回溯"
                    title="待判信号快照回溯与通知验真"
                    onClick={() => {
                      setQueueSnapshotView((prev) => {
                        const next = !prev;
                        if (next) setQueueAmbushView(false);
                        return next;
                      });
                    }}
                  >
                    <ClockCircleOutlined />
                  </button>
                  <button
                    type="button"
                    className="triage-queue-tool-btn"
                    title="刷新队列"
                    aria-label="刷新队列"
                    onClick={() => void loadSignals()}
                  >
                    <ReloadOutlined spin={signalsLoading} />
                  </button>
                  <button
                    type="button"
                    className="triage-queue-tool-btn"
                    data-testid="triage-open-full-btn"
                    title="在主窗口或新标签页打开完整研判"
                    onClick={() => openFullTriageFromQueue(buildFullTriageUrlForQuery(activeQuery))}
                  >
                    <span className="triage-open-full-short">↗</span>
                    <span className="triage-open-full-text"> 完整页</span>
                  </button>
                </>
              ) : (
                <>
                  <button
                    type="button"
                    className="triage-queue-tool-btn"
                    data-testid="triage-popout-queue-btn"
                    title="弹出 360px 独立纯队列小窗贴边盯盘"
                    onClick={popOutTriageQueueWindow}
                  >
                    <ExportOutlined /> 独立小窗
                  </button>
                  <button
                    type="button"
                    className={`triage-queue-tool-btn${detailHidden ? " is-active" : ""}`}
                    data-testid="triage-toggle-detail-btn"
                    aria-pressed={detailHidden}
                    title="快捷键：] 或 Ctrl+Shift+H（隐藏后暂停右侧详情轮询）"
                    onClick={toggleDetailHidden}
                  >
                    {detailHidden ? <><EyeOutlined /> 展开详情</> : <><EyeInvisibleOutlined /> 隐藏详情</>}
                  </button>
                </>
              )}
            </div>
          }
        >
          {queueOnlyMode && queueAmbushView ? (
            <TriageAmbushPanel
              active
              compact
              stealthMode={stealthMode}
              createStateByKey={quickCreateStateByKey}
              onBack={() => setQueueAmbushView(false)}
              onInspectRoute={(route) => handleSnapshotJump(route, false)}
              onOpenChart={(route) => handleSnapshotJump(route, true)}
              onOpenDraft={(sel) => void handleAmbushOpenDraft(sel)}
              onBoardLoaded={(resp) => setAmbushSummaryCount(resp.summary.count)}
            />
          ) : queueOnlyMode && queueSnapshotView ? (
            <TriageSnapshotReplayPanel
              active
              compact
              stealthMode={stealthMode}
              createStateByKey={quickCreateStateByKey}
              onBack={() => setQueueSnapshotView(false)}
              onInspectRoute={(route) => handleSnapshotJump(route, false)}
              onOpenChart={(route) => handleSnapshotJump(route, true)}
              onQuickCreate={(route, occ) => handleSnapshotQuickCreate(route, occ)}
            />
          ) : (
          <>
          <Segmented
            block
            className="triage-queue-tabs"
            value={queueTab}
            onChange={(v) => setQueueTab(v as QueueTab)}
            options={[
              {
                label: (
                  <span className="triage-queue-tab-label">
                    <span>待判</span>
                    <span className={`triage-queue-tab-count triage-mono${stealthMode ? " is-stealth" : " is-actionable"}`}>
                      {unifiedActionable.counts.allVisible}
                    </span>
                    {hasUnackedActionable ? (
                      <span
                        className={`triage-tab-pulse-dot${stealthMode ? " is-stealth" : " is-actionable"}`}
                        data-testid="triage-tab-dot-actionable"
                        aria-hidden="true"
                      />
                    ) : null}
                  </span>
                ),
                value: "actionable"
              },
              {
                label: (
                  <span className="triage-queue-tab-label">
                    <span>观察</span>
                    <span className={`triage-queue-tab-count triage-mono${stealthMode ? " is-stealth" : " is-watch"}`}>
                      {watchQueue.length}
                    </span>
                    {hasUnackedWatch ? (
                      <span
                        className={`triage-tab-pulse-dot${stealthMode ? " is-stealth" : " is-watch"}`}
                        data-testid="triage-tab-dot-watch"
                        aria-hidden="true"
                      />
                    ) : null}
                  </span>
                ),
                value: "watch"
              },
              ...(huiceShadow?.enabled
                ? [
                    {
                      label: (
                        <span className="triage-queue-tab-label" data-testid="triage-tab-v23">
                          <span>v2.3</span>
                          <span className={`triage-queue-tab-count triage-mono${stealthMode ? " is-stealth" : " is-v23"}`}>
                            {(huiceShadow.summary.legacy_only_blocked_count ?? 0) +
                              (huiceShadow.summary.both_matched_count ?? 0) +
                              (huiceShadow.summary.v23_only_added_count ?? 0)}
                          </span>
                        </span>
                      ),
                      value: "v23" as const
                    }
                  ]
                : []),
              {
                label: (
                  <span className="triage-queue-tab-label">
                    <span>固定</span>
                    <span className={`triage-queue-tab-count triage-mono${stealthMode ? " is-stealth" : " is-pinned"}`}>
                      {pinnedQueue.length}
                    </span>
                  </span>
                ),
                value: "pinned"
              },
              {
                label: (
                  <span className="triage-queue-tab-label">
                    <span>草案</span>
                    <span className={`triage-queue-tab-count triage-mono${stealthMode ? " is-stealth" : " is-drafts"}`}>
                      {activeDrafts.length}
                    </span>
                  </span>
                ),
                value: "drafts"
              }
            ]}
          />

          {topNewAlert ? (
            <div
              className={`triage-new-alert-banner is-${topNewAlert.pool}${stealthMode ? " is-stealth" : ""}`}
              data-testid="triage-new-alert-banner"
              role="status"
            >
              <span className="triage-new-alert-text">
                <span
                  className={`triage-tab-pulse-dot${stealthMode ? " is-stealth" : topNewAlert.pool === "actionable" ? " is-actionable" : " is-watch"}`}
                  aria-hidden="true"
                />
                <span className="triage-new-alert-msg">
                  {queueTab === topNewAlert.pool
                    ? `${topNewAlert.pool === "actionable" ? "待判新标的" : "观察新标的"} `
                    : `${topNewAlert.pool === "actionable" ? "待判来新标的" : "观察来新标的"} `}
                  <strong>{topNewAlert.symbol}</strong>
                  {topNewAlert.openSpreadPct !== null ? (
                    <span className="triage-mono"> {fmtSignedPct(topNewAlert.openSpreadPct)}</span>
                  ) : null}
                  {unackedEntries.length > 1 ? ` +${unackedEntries.length - 1}` : ""}
                </span>
              </span>
              <span className="triage-new-alert-actions">
                {queueTab !== topNewAlert.pool ? (
                  <button
                    type="button"
                    className="triage-new-alert-btn is-primary"
                    data-testid="triage-new-alert-goto"
                    onClick={() => {
                      setQueueTab(topNewAlert.pool);
                    }}
                  >
                    去查看
                  </button>
                ) : null}
                <button
                  type="button"
                  className="triage-new-alert-btn"
                  data-testid="triage-new-alert-ack"
                  onClick={acknowledgeAllNewAlerts}
                >
                  知道了
                </button>
              </span>
            </div>
          ) : null}

          {queueTab !== "drafts" ? (
            <div className={`triage-queue-filter-row${queueTab === "pinned" || queueTab === "v23" ? " is-single" : ""}`}>
              <Input
                allowClear
                size="small"
                placeholder={queueTab === "v23" ? "搜币种 / 交易所 / 拒因 / 子轨" : "搜币种 / 交易所"}
                value={searchKeyword}
                onChange={(e) => setSearchKeyword(e.target.value)}
              />
              {queueTab !== "pinned" && queueTab !== "v23" ? (
                <Select
                  size="small"
                  className="triage-queue-strategy-select"
                  value={strategyFilter}
                  onChange={(v) => setStrategyFilter(v as StrategyFilter)}
                  options={[
                    { label: "全部策略", value: "ALL" },
                    { label: "价差脉冲", value: "SPREAD_REVERSION" },
                    { label: "资费套利", value: "FUNDING_CARRY" },
                    { label: "事件驱动", value: "EVENT_DRIVEN" }
                  ]}
                />
              ) : null}
            </div>
          ) : null}

          {queueTab === "actionable" && huiceShadow?.enabled ? (
            <div className="triage-unified-filter-bar" data-testid="triage-unified-filter-bar">
              <div className="triage-unified-filter-pills">
                {(
                  [
                    { key: "all", label: `全部可做 ${unifiedActionable.counts.allVisible}` },
                    { key: "both", label: `双中 ${unifiedActionable.counts.both}` },
                    { key: "v23_added", label: `v2.3新增 ${unifiedActionable.counts.v23Added}` },
                    { key: "legacy_only", label: `仅旧 ${unifiedActionable.counts.legacyOnly}` }
                  ] as const
                ).map((opt) => (
                  <button
                    key={opt.key}
                    type="button"
                    data-testid={`triage-unified-chip-${opt.key}`}
                    className={`triage-unified-chip${opt.key !== "all" ? ` is-${opt.key}` : ""}${!queueCrackOnly && unifiedSourceFilter === opt.key ? " is-active" : ""}`}
                    onClick={() => {
                      setQueueCrackOnly(false);
                      setUnifiedSourceFilter(opt.key);
                    }}
                  >
                    {opt.label}
                  </button>
                ))}
                <button
                  type="button"
                  data-testid="triage-queue-ambush-chip"
                  className={`triage-unified-chip${queueCrackOnly ? " is-active" : ""}`}
                  title="筛选带结构裂纹的信号，或进入 🎯 埋伏池"
                  onClick={() => {
                    const hasCracks = unifiedActionable.entries.some(
                      (e) => Array.isArray(e.signal.structural_cracks) && e.signal.structural_cracks.length > 0
                    );
                    if (!hasCracks && ambushSummaryCount > 0) {
                      if (queueOnlyMode) {
                        setQueueSnapshotView(false);
                        setQueueAmbushView(true);
                      } else {
                        setAmbushDrawerOpen(true);
                      }
                      return;
                    }
                    setQueueCrackOnly((prev) => !prev);
                  }}
                >
                  🎯 埋伏 {ambushSummaryCount}
                </button>
              </div>
              <label className="triage-unified-hide-legacy" title="仅隐藏旧推但被 v2.3 建议拦的信号">
                <input
                  type="checkbox"
                  checked={hideLegacyOnly}
                  data-testid="triage-hide-legacy-checkbox"
                  onChange={(e) => {
                    const next = e.target.checked;
                    setHideLegacyOnly(next);
                    writeBoolStorage(HIDE_LEGACY_ONLY_STORAGE_KEY, next);
                    if (next && unifiedSourceFilter === "legacy_only") {
                      setUnifiedSourceFilter("all");
                    }
                  }}
                />
                <span>藏仅旧</span>
              </label>
            </div>
          ) : null}

          <div className="triage-queue-list">
            {queueTab === "v23" && huiceShadow?.enabled ? (
              <HuiceV23ShadowComparePanel
                variant="sidebar"
                shadow={huiceShadow}
                searchKeyword={searchKeyword}
                selectedRouteKey={activeSelectedLooseOrCanonicalKey}
                onSelectRoute={(nextQuery) => {
                  const destination = buildFullTriageUrlForQuery(nextQuery);
                  setActiveQuery(nextQuery);
                  setSelectedDraft(null);
                  if (queueOnlyMode) {
                    openFullTriageFromQueue(destination);
                    return;
                  }
                  if (detailHidden) {
                    setDetailHidden(false);
                    writeBoolStorage(TRIAGE_DETAIL_HIDDEN_STORAGE_KEY, false);
                  }
                  window.history.replaceState({}, "", destination);
                }}
              />
            ) : queueTab === "drafts" ? (
              recentDrafts.length === 0 ? (
                <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description="暂无近期 Astro 暂停卡草案" />
              ) : (
                <>
                  {activeDrafts.length === 0 ? (
                    <div className="triage-draft-empty-hint">
                      当前暂无待处理草案
                    </div>
                  ) : (
                    activeDrafts.map((d) => {
                      const selected = activeQuery?.draft_id === d.draft_id;
                      const effStatus = getEffectiveDraftStatus(d, queueNowMs);
                      return (
                        <div key={d.draft_id} className="triage-signal-card-wrap">
                          <button
                            type="button"
                            className={`triage-signal-item${selected ? " is-selected" : ""}${stealthMode ? " is-stealth" : ""}`}
                            onClick={() => selectDraft(d)}
                          >
                            {stealthMode ? (
                              <>
                                <div className="triage-stealth-row">
                                  <div className="triage-stealth-left">
                                    <span className="triage-stealth-sym">{formatStealthSymbol(d.pair_name)}</span>
                                    <span className="triage-stealth-route">
                                      {String(d.authoritative_pair.buyEx ?? "")}→{String(d.authoritative_pair.sellEx ?? "")}
                                    </span>
                                  </div>
                                  <span className="triage-stealth-score">{effStatus}</span>
                                </div>
                                <div className="triage-stealth-row triage-stealth-sub">
                                  <span>开 {d.open_spread_pct}% · 平 {d.close_spread_pct}%</span>
                                  <span className="triage-stealth-age">{d.pair_type}</span>
                                </div>
                              </>
                            ) : (
                              <>
                                <div className="triage-signal-head">
                                  <Space size={4}>
                                    <strong>{d.pair_name}</strong>
                                    <Tag>{d.pair_type}</Tag>
                                  </Space>
                                  <Tag color={getDraftStatusTagColor(effStatus)}>
                                    {effStatus}
                                  </Tag>
                                </div>
                                <div className="triage-signal-route">
                                  {String(d.authoritative_pair.buyEx ?? "")} → {String(d.authoritative_pair.sellEx ?? "")} ·{" "}
                                  {d.expected_action === "UPDATE_PAUSED_EMPTY" ? "原地更新" : "新建暂停"}
                                </div>
                                <div className="triage-signal-foot">
                                  <Typography.Text type="secondary" style={{ fontSize: 11 }}>
                                    开 {d.open_spread_pct}% / 平 {d.close_spread_pct}%
                                  </Typography.Text>
                                  <Typography.Text type="secondary" style={{ fontSize: 11 }}>
                                    {d.source}
                                  </Typography.Text>
                                </div>
                              </>
                            )}
                          </button>
                          {detailHidden && !queueOnlyMode ? (
                            <button
                              type="button"
                              className="triage-queue-peek-btn"
                              title="展开右侧详情查看此草案"
                              aria-label={`展开查看 ${d.pair_name}`}
                              onClick={() => selectDraft(d, { revealDetail: true })}
                            >
                              ↗
                            </button>
                          ) : null}
                        </div>
                      );
                    })
                  )}
                  {finishedDrafts.length > 0 ? (
                    <div className="triage-draft-finished-wrap">
                      <div className="triage-draft-finished-bar">
                        <button
                          type="button"
                          className="triage-draft-finished-toggle"
                          data-testid="triage-drafts-finished-toggle"
                          aria-expanded={finishedDraftsExpanded}
                          onClick={() => setFinishedDraftsExpanded((prev) => !prev)}
                        >
                          <span>{finishedDraftsExpanded ? "▾" : "▸"}</span>
                          <span>已完结 / 已过期 · {finishedDrafts.length} 条</span>
                        </button>
                        <button
                          type="button"
                          className="triage-draft-clear-btn"
                          data-testid="triage-drafts-clear-btn"
                          disabled={clearingDrafts}
                          onClick={() => void handleClearFinishedDrafts()}
                        >
                          {clearingDrafts ? "清空中…" : "清空"}
                        </button>
                      </div>
                      {finishedDraftsExpanded ? (
                        <div className="triage-draft-finished-list">
                          {finishedDrafts.map((d) => {
                            const selected = activeQuery?.draft_id === d.draft_id;
                            const effStatus = getEffectiveDraftStatus(d, queueNowMs);
                            return (
                              <div key={d.draft_id} className="triage-signal-card-wrap">
                                <button
                                  type="button"
                                  className={`triage-signal-item is-finished${selected ? " is-selected" : ""}${stealthMode ? " is-stealth" : ""}`}
                                  onClick={() => selectDraft(d)}
                                >
                                  {stealthMode ? (
                                    <>
                                      <div className="triage-stealth-row">
                                        <div className="triage-stealth-left">
                                          <span className="triage-stealth-sym">{formatStealthSymbol(d.pair_name)}</span>
                                          <span className="triage-stealth-route">
                                            {String(d.authoritative_pair.buyEx ?? "")}→{String(d.authoritative_pair.sellEx ?? "")}
                                          </span>
                                        </div>
                                        <span className="triage-stealth-score is-muted">{effStatus}</span>
                                      </div>
                                      <div className="triage-stealth-row triage-stealth-sub">
                                        <span>开 {d.open_spread_pct}% · 平 {d.close_spread_pct}%</span>
                                        <span className="triage-stealth-age">{d.pair_type}</span>
                                      </div>
                                    </>
                                  ) : (
                                    <>
                                      <div className="triage-signal-head">
                                        <Space size={4}>
                                          <strong>{d.pair_name}</strong>
                                          <Tag>{d.pair_type}</Tag>
                                        </Space>
                                        <Tag color={getDraftStatusTagColor(effStatus)}>
                                          {effStatus}
                                        </Tag>
                                      </div>
                                      <div className="triage-signal-route">
                                        {String(d.authoritative_pair.buyEx ?? "")} → {String(d.authoritative_pair.sellEx ?? "")} ·{" "}
                                        {d.expected_action === "UPDATE_PAUSED_EMPTY" ? "原地更新" : "新建暂停"}
                                      </div>
                                      <div className="triage-signal-foot">
                                        <Typography.Text type="secondary" style={{ fontSize: 11 }}>
                                          开 {d.open_spread_pct}% / 平 {d.close_spread_pct}%
                                        </Typography.Text>
                                        <Typography.Text type="secondary" style={{ fontSize: 11 }}>
                                          {d.source}
                                        </Typography.Text>
                                      </div>
                                    </>
                                  )}
                                </button>
                                {detailHidden && !queueOnlyMode ? (
                                  <button
                                    type="button"
                                    className="triage-queue-peek-btn"
                                    title="展开右侧详情查看此草案"
                                    aria-label={`展开查看 ${d.pair_name}`}
                                    onClick={() => selectDraft(d, { revealDetail: true })}
                                  >
                                    ↗
                                  </button>
                                ) : null}
                              </div>
                            );
                          })}
                        </div>
                      ) : null}
                    </div>
                  ) : null}
                </>
              )
            ) : filteredEntries.length === 0 ? (
              <Empty
                image={Empty.PRESENTED_IMAGE_SIMPLE}
                description={
                  queueTab === "actionable"
                    ? "当前暂无高信噪比待判机会（可从「实时机会」或「资费套利」一键点进研判）"
                    : queueTab === "pinned"
                      ? "暂无固定交易对，可在待判/观察点右上角图钉固定"
                      : "观察队列为空"
                }
              />
            ) : (
              filteredEntries.map((entry) => {
                const sig = entry.signal;
                const routeKey = entry.routeKey;
                const isSyntheticV23 = entry.isSyntheticV23;
                const isOfflinePin = isOfflinePinnedSignal(sig);
                const isPinned = Boolean(sig.pinned) || queueTab === "pinned" || pinnedRouteKeySet.has(routeKey);
                const pinBusy = Boolean(pinBusyKeys[routeKey]);
                const activeRouteKey = activeQuery
                  ? buildCanonicalRouteKey({
                      symbol: activeQuery.symbol,
                      buy_exchange: activeQuery.buy_exchange,
                      buy_market_type: activeQuery.buy_market_type,
                      buy_raw_symbol: activeQuery.buy_raw_symbol,
                      buy_hl_dex: activeQuery.buy_hl_dex,
                      sell_exchange: activeQuery.sell_exchange,
                      sell_market_type: activeQuery.sell_market_type,
                      sell_raw_symbol: activeQuery.sell_raw_symbol,
                      sell_hl_dex: activeQuery.sell_hl_dex
                    })
                  : "";
                const selected = isOfflinePin || isSyntheticV23
                  ? Boolean(activeQuery && !activeQuery.signal_id && !activeQuery.draft_id && activeRouteKey === routeKey)
                  : activeQuery?.signal_id === sig.signal_id;
                const liveOpen = readNumMetric(sig.metrics, "open_spread_pct") ?? readNumMetric(sig.metrics, "executable_open_pct");
                const liveClose = readNumMetric(sig.metrics, "close_spread_pct");
                const netEdge = readNumMetric(sig.metrics, "conservative_net_edge_pct") ?? readNumMetric(sig.metrics, "net_edge_pct");
                const capUsdt = readNumMetric(sig.metrics, "max_positive_edge_usdt") ?? readNumMetric(sig.metrics, "depth_usdt");
                const volUsdt = readNumMetric(sig.metrics, "volume_24h_usdt");
                const buyIsSpot = String(sig.route.buy_market_type || "future").toLowerCase() === "spot";
                const sellIsSpot = String(sig.route.sell_market_type || "future").toLowerCase() === "spot";
                const mixedMarket = buyIsSpot !== sellIsSpot;
                const buyPrem = buyIsSpot ? null : readNumMetric(sig.metrics, "buy_premium_pct");
                const sellPrem = sellIsSpot ? null : readNumMetric(sig.metrics, "sell_premium_pct");
                const premDiff =
                  buyIsSpot || sellIsSpot
                    ? null
                    : readNumMetric(sig.metrics, "premium_diff_pct") ??
                      (buyPrem !== null && sellPrem !== null ? sellPrem - buyPrem : null);
                const buyRate = buyIsSpot ? null : readNumMetric(sig.metrics, "buy_funding_rate_pct");
                const sellRate = sellIsSpot ? null : readNumMetric(sig.metrics, "sell_funding_rate_pct");
                const buyIv = buyIsSpot ? null : readNumMetric(sig.metrics, "buy_funding_interval_hours");
                const sellIv = sellIsSpot ? null : readNumMetric(sig.metrics, "sell_funding_interval_hours");
                const buyCap = buyIsSpot ? null : readNumMetric(sig.metrics, "buy_funding_cap_pct");
                const buyFloor = buyIsSpot ? null : readNumMetric(sig.metrics, "buy_funding_floor_pct");
                const sellCap = sellIsSpot ? null : readNumMetric(sig.metrics, "sell_funding_cap_pct");
                const sellFloor = sellIsSpot ? null : readNumMetric(sig.metrics, "sell_funding_floor_pct");
                const fundingDiff =
                  readNumMetric(sig.metrics, "funding_diff_pct") ??
                  ((buyIsSpot || buyRate !== null) && (sellIsSpot || sellRate !== null)
                    ? (sellIsSpot ? 0 : sellRate!) - (buyIsSpot ? 0 : buyRate!)
                    : null);
                const altRoutes = readAltRoutes(sig.metrics);
                const queueTier = (sig.queue_tier || readStrMetric(sig.metrics, "queue_tier") || "").toUpperCase();
                const vStarVal = sig.v_star ?? readNumMetric(sig.metrics, "v_star");
                const rawDefects = Array.isArray(sig.defects)
                  ? sig.defects
                  : Array.isArray(sig.metrics.defects)
                    ? (sig.metrics.defects as TriageSoftDefect[])
                    : [];
                const isWatched = Boolean(sig.watched) || watchedSymbols.includes(sig.symbol.toUpperCase());
                const markedLabel = labeledSignals[sig.signal_id];
                const remainSec = !isOfflinePin && sig.expires_at_ms > 0 ? Math.max(0, Math.ceil((sig.expires_at_ms - queueNowMs) / 1000)) : null;
                const delistFlag = sig.red_flags.find((f) => f.code === "DELISTING_ANNOUNCED");
                const dividendFlag = sig.red_flags.find((f) => f.code === "DIVIDEND_WINDOW");
                const dividendSuspectFlag = sig.red_flags.find((f) => f.code === "DIVIDEND_PREPRICE_SUSPECT");
                const hasHard = sig.red_flags.some((f) => f.severity === "hard");
                const sigTriggerMode = readStrMetric(sig.metrics, "trigger_mode");
                const sigBadge = resolveSignalBadge(sig.strategy_type, sigTriggerMode);
                const shortSym = formatStealthSymbol(sig.symbol);
                const badgeToneClass = stealthMode || isOfflinePin
                  ? "is-stealth"
                  : sigBadge.color === "cyan" || sigBadge.color === "green"
                    ? "is-cyan"
                    : sigBadge.color === "blue" || sigBadge.color === "purple"
                      ? "is-blue"
                      : "is-amber";
                const pinnedSourceHint =
                  queueTab === "pinned"
                    ? sig.pinned_source === "actionable"
                      ? "待判"
                      : sig.pinned_source === "watch"
                        ? "观察"
                        : null
                    : null;
                const fundingDiffTitle = `买腿 ${sig.route.buy_exchange}: ${formatAstroFundingCapDetail(buyCap, buyFloor, buyIsSpot)} ｜ 卖腿 ${sig.route.sell_exchange}: ${formatAstroFundingCapDetail(sellCap, sellFloor, sellIsSpot)}`;
                const netSignCls = stealthMode
                  ? "triage-2a-stealth-strong"
                  : (netEdge ?? 0) > 0
                    ? "triage-2a-pos"
                    : (netEdge ?? 0) < 0
                      ? "triage-2a-neg"
                      : "";
                const fundingDiffCls = stealthMode
                  ? "triage-2a-stealth-strong"
                  : fundingDiff === null
                    ? "triage-2a-muted"
                    : fundingDiff > 0
                      ? "triage-2a-pos"
                      : fundingDiff < 0
                        ? "triage-2a-neg"
                        : "";
                const quoteStale = isOfflinePin && sig.metrics.quote_stale === true;
                const quoteStaleAgeRaw = readNumMetric(sig.metrics, "quote_stale_age_s");
                const quoteStaleAgeS = quoteStaleAgeRaw !== null ? Math.max(0, Math.round(quoteStaleAgeRaw)) : null;
                const mainCreateKey = `sig:${sig.signal_id}`;
                const mainRouteKey = buildCanonicalRouteKey(buildSignalDossierQuery(sig));
                const mainCreateState = (routeLockVersion >= 0 && isRouteLockedUnknown(mainRouteKey))
                  ? "unknown"
                  : (routeLockVersion >= 0 && isRouteInFlight(mainRouteKey))
                    ? "creating"
                    : quickCreateStateByKey[mainCreateKey];
                const mainCreateBusy = mainCreateState === "creating";
                const isNewCard =
                  (queueTab === "actionable" || queueTab === "watch") &&
                  unackedNewAlerts[sig.symbol.trim().toUpperCase()]?.pool === queueTab;
                const unifiedCls =
                  queueTab === "actionable" && entry.source !== "legacy_plain"
                    ? ` is-unified-${entry.source}`
                    : "";
                return (
                  <div
                    key={`${queueTab}-${sig.signal_id}`}
                    data-unified-source={queueTab === "actionable" ? entry.source : undefined}
                    className={`triage-signal-card-wrap${unifiedCls}${selected ? " is-selected" : ""}${queueTab === "pinned" && isPinned ? " is-pinned-card" : ""}${isNewCard ? ` is-new-card is-${queueTab}` : ""}${stealthMode ? " is-stealth" : ""}`}
                  >
                    <div className="triage-signal-main-zone">
                    <button
                      type="button"
                      className={`triage-signal-item triage-signal-2a${selected ? " is-selected" : ""}${queueTab === "pinned" && isPinned ? " is-pinned-card" : ""}${isNewCard ? ` is-new-card is-${queueTab}` : ""}${stealthMode ? " is-stealth" : ""}`}
                      onClick={() => selectSignal(sig)}
                    >
                      <div className="triage-2a-head">
                        <div className="triage-2a-head-left">
                          <span
                            className={`triage-2a-sym${stealthMode ? " triage-stealth-sym" : ""}`}
                            title={sig.symbol}
                          >
                            {shortSym}
                          </span>
                          {isNewCard ? (
                            <span
                              className={`triage-2a-new-badge${stealthMode ? " is-stealth" : queueTab === "watch" ? " is-watch" : ""}`}
                              data-testid="triage-card-new-badge"
                            >
                              NEW
                            </span>
                          ) : null}
                          {shortSym !== sig.symbol ? (
                            <span className="triage-sr-only">{sig.symbol}</span>
                          ) : null}
                          {!stealthMode && queueTab === "actionable" && entry.source === "both" ? (
                            <span className="triage-2a-badge is-unified-both" data-testid="triage-unified-badge-both">
                              双中·{(entry.matchedHit?.v23.tier || queueTier || "").toUpperCase()}
                            </span>
                          ) : !stealthMode && queueTab === "actionable" && entry.source === "v23_added" ? (
                            <span className="triage-2a-badge is-unified-added" data-testid="triage-unified-badge-added">
                              v2.3增·{queueTier}
                            </span>
                          ) : !stealthMode && queueTab === "actionable" && entry.source === "legacy_only" ? (
                            <span className="triage-2a-badge is-unified-legacy" data-testid="triage-unified-badge-legacy">
                              仅旧{queueTier ? `·${queueTier}` : ""}
                            </span>
                          ) : !stealthMode && !isOfflinePin && queueTier === "S" ? (
                            <span className="triage-2a-badge is-tier-s" data-testid="triage-tier-badge-s">S 强</span>
                          ) : !stealthMode && !isOfflinePin && queueTier === "J" ? (
                            <span className="triage-2a-badge is-tier-j" data-testid="triage-tier-badge-j">J 待判</span>
                          ) : null}
                          <span className={`triage-2a-badge ${badgeToneClass}`}>
                            {isSyntheticV23 ? getV23SubTrackShortLabel(sig.sub_track, sig.sub_track_badge) : sigBadge.label}
                          </span>
                          {!stealthMode && sig.engine_version === "v2.3" && entry.source !== "v23_added" ? (
                            <span
                              className="triage-2a-badge is-tier-s"
                              title={`Huice v2.3 (${sig.params_hash || ""})`}
                            >
                              {sig.sub_track_badge || "[v2.3]"}
                            </span>
                          ) : !stealthMode && huiceShadow?.enabled && !isOfflinePin && queueTab !== "actionable" ? (
                            <span
                              className="triage-2a-badge"
                              title={`旧引擎 (${sig.params_hash || "legacy"})`}
                            >
                              legacy
                            </span>
                          ) : null}
                          {!stealthMode && delistFlag ? (
                            <span className="triage-2a-badge is-danger">下架币</span>
                          ) : null}
                          {Array.isArray(sig.structural_cracks) && sig.structural_cracks.length > 0 ? (
                            <Tooltip
                              mouseEnterDelay={0.15}
                              title={sig.structural_cracks.map((c) => c.badge_text).join(" · ")}
                            >
                              <span
                                className={`triage-2a-badge${stealthMode ? "" : " is-amber"}`}
                                data-testid="triage-card-crack-badge"
                              >
                                ⚡
                              </span>
                            </Tooltip>
                          ) : null}
                          {!stealthMode && dividendFlag ? (
                            <Tooltip mouseEnterDelay={0.15} title={dividendFlag.detail || dividendFlag.title}>
                              <span className="triage-2a-badge is-danger" data-testid="triage-card-dividend-badge">
                                派息窗口
                              </span>
                            </Tooltip>
                          ) : !stealthMode && dividendSuspectFlag ? (
                            <Tooltip mouseEnterDelay={0.15} title={dividendSuspectFlag.detail || dividendSuspectFlag.title}>
                              <span className="triage-2a-badge is-amber" data-testid="triage-card-dividend-suspect-badge">
                                疑似派息抢跑
                              </span>
                            </Tooltip>
                          ) : null}
                          {!stealthMode && hasHard ? (
                            <span className="triage-2a-badge is-danger">红灯</span>
                          ) : null}
                        </div>
                        <div className="triage-2a-head-right">
                          {isOfflinePin ? (
                            <span className="triage-2a-remain">实时盯盘</span>
                          ) : isSyntheticV23 ? (
                            <span className="triage-2a-remain">v2.3 实时</span>
                          ) : (
                            <>
                              {remainSec !== null ? (
                                <span
                                  className={`triage-2a-remain triage-mono${!stealthMode && remainSec <= 30 ? " is-urgent" : ""}`}
                                >
                                  {remainSec > 0 ? `${remainSec}s` : stealthMode ? "exp" : "到期"}
                                </span>
                              ) : null}
                              <span className="triage-2a-score triage-mono">
                                {stealthMode && (hasHard || delistFlag || dividendFlag || dividendSuspectFlag) ? "! " : ""}
                                {stealthMode ? sig.score.toFixed(0) : `${sig.score.toFixed(0)}分`}
                              </span>
                            </>
                          )}
                        </div>
                      </div>

                      <div className="triage-2a-route-row">
                        <div className="triage-2a-route-chips">
                          <span className={`triage-2a-ex${stealthMode ? " is-stealth" : buyIsSpot ? " is-spot" : ""}`}>
                            {formatQueueVenueBadge(sig.route.buy_exchange, String(sig.route.buy_market_type || "future"), sig.route.buy_hl_dex, mixedMarket)}
                          </span>
                          <span className="triage-2a-muted">→</span>
                          <span className={`triage-2a-ex${stealthMode ? " is-stealth" : sellIsSpot ? " is-spot" : ""}`}>
                            {formatQueueVenueBadge(sig.route.sell_exchange, String(sig.route.sell_market_type || "future"), sig.route.sell_hl_dex, mixedMarket)}
                          </span>
                        </div>
                        <div className="triage-2a-spread triage-mono">
                          {fmtSignedPct(liveOpen)} <span className="triage-2a-muted">/</span> {fmtSignedPct(liveClose)}
                        </div>
                      </div>

                      <div className="triage-queue-grid-2a">
                        <span className="triage-2a-muted">溢价</span>
                        <span className="triage-2a-muted triage-mono triage-2a-nowrap" title="两腿溢价差 (卖-买)">
                          {fmtCompactPremDiff(premDiff)}
                        </span>
                        <span className="triage-2a-cell-r triage-mono triage-2a-nowrap">
                          {buyIsSpot ? <span className="triage-2a-muted">--</span> : formatAstroPremium(buyPrem)}
                        </span>
                        <span className="triage-2a-pipe">|</span>
                        <span className="triage-2a-cell-r triage-mono triage-2a-nowrap">
                          {sellIsSpot ? <span className="triage-2a-muted">--</span> : formatAstroPremium(sellPrem)}
                        </span>

                        <span className="triage-2a-muted">费率</span>
                        <span className={`triage-mono triage-2a-nowrap ${fundingDiffCls}`} title={fundingDiffTitle}>
                          {formatAstroFunding(fundingDiff, true)}
                        </span>
                        <span className="triage-2a-cell-r triage-mono triage-2a-nowrap" title={`买腿 ${sig.route.buy_exchange}: ${formatAstroFundingCapDetail(buyCap, buyFloor, buyIsSpot)}`}>
                          {formatQueueFundingLeg(buyRate, buyIv, buyCap, buyFloor, buyIsSpot, stealthMode)}
                        </span>
                        <span className="triage-2a-pipe">|</span>
                        <span className="triage-2a-cell-r triage-mono triage-2a-nowrap" title={`卖腿 ${sig.route.sell_exchange}: ${formatAstroFundingCapDetail(sellCap, sellFloor, sellIsSpot)}`}>
                          {formatQueueFundingLeg(sellRate, sellIv, sellCap, sellFloor, sellIsSpot, stealthMode)}
                        </span>
                      </div>

                      <div className="triage-2a-foot triage-mono">
                        <span className="triage-2a-foot-main">
                          {!isOfflinePin && vStarVal !== null ? `V* ${fmtSignedPct(vStarVal)} · ` : ""}
                          净 <span className={netSignCls}>{fmtSignedPct(netEdge)}</span>
                          {capUsdt !== null ? ` · 容 ${fmtCompactQueueUsd(capUsdt)}` : ""}
                          {volUsdt !== null ? ` · 额 ${fmtCompactQueueUsd(volUsdt)}` : ""}
                        </span>
                        {altRoutes.length > 0 && !stealthMode ? (
                          <span className="triage-2a-alt-count">+{altRoutes.length} 备选路线</span>
                        ) : delistFlag ? (
                          <span
                            className={`triage-2a-delist${stealthMode ? " is-stealth" : ""}`}
                            title={delistFlag.detail}
                          >
                            {stealthMode ? "! 下架" : `⚠️ ${delistFlag.title}`}
                          </span>
                        ) : isOfflinePin ? (
                          <span
                            className={`triage-2a-sync-hint${quoteStale ? " is-stale" : ""}`}
                            title={quoteStale ? "内存行情已过常规新鲜阈值，当前展示宽限窗快照" : undefined}
                          >
                            {quoteStale && quoteStaleAgeS !== null ? `行情滞后 ${quoteStaleAgeS}s` : "3s 同步中"}
                          </span>
                        ) : pinnedSourceHint ? (
                          <span className="triage-2a-sync-hint">{pinnedSourceHint}</span>
                        ) : null}
                      </div>
                      {!stealthMode && !isOfflinePin && huiceShadow?.enabled ? (() => {
                        const shadowMatch = huiceShadowLookup.resolve({
                          exactKey: routeKey,
                          symbol: sig.route.symbol || sig.symbol,
                          buyExchange: sig.route.buy_exchange,
                          buyMarketType: String(sig.route.buy_market_type || "future"),
                          buyRawSymbol: sig.route.buy_raw_symbol,
                          buyHlDex: sig.route.buy_hl_dex,
                          sellExchange: sig.route.sell_exchange,
                          sellMarketType: String(sig.route.sell_market_type || "future"),
                          sellRawSymbol: sig.route.sell_raw_symbol,
                          sellHlDex: sig.route.sell_hl_dex
                        });
                        const blockedHit = shadowMatch.blocked;
                        const matchedHit = shadowMatch.matched;
                        const addedHit = shadowMatch.added;
                        if (blockedHit) {
                          return (
                            <div
                              className="triage-2a-v23-inline is-blocked"
                              title={`v2.3 实算 V* ${fmtSignedPct(blockedHit.v23.v_star)}：${(blockedHit.v23.rejects ?? []).map((r) => r.detail).join("；")}`}
                            >
                              ⛔ v2.3 拦：{blockedHit.reject_badges.join(" / ")}
                            </div>
                          );
                        }
                        if (matchedHit) {
                          return (
                            <div
                              className="triage-2a-v23-inline is-matched triage-mono"
                              title={`Huice v2.3 (${matchedHit.v23.preset_card_id || matchedHit.v23.sub_track})`}
                            >
                              ✓ v2.3 双中 · {matchedHit.v23.tier === "O" ? "O观察" : matchedHit.v23.tier} · V*{fmtSignedPct(matchedHit.v23.v_star)} · H*={matchedHit.v23.h_star || "—"} · {matchedHit.v23.exec_mode}{matchedHit.v23.tradfi_offhours ? " · ⚠盘外休市" : ""}{matchedHit.v23.reset_blackout ? " · ⚠整点防踩踏" : ""}
                            </div>
                          );
                        }
                        if (addedHit) {
                          return (
                            <div
                              className="triage-2a-v23-inline is-added triage-mono"
                              title={`Huice v2.3 (${addedHit.v23.preset_card_id || addedHit.v23.sub_track})`}
                            >
                              ★ v2.3 新增 · {addedHit.v23.tier === "O" ? "O观察" : addedHit.v23.tier} · V*{fmtSignedPct(addedHit.v23.v_star)} · H*={addedHit.v23.h_star || "—"} · {addedHit.v23.exec_mode || "MT"}{addedHit.v23.tradfi_offhours ? " · ⚠盘外休市" : ""}{addedHit.v23.reset_blackout ? " · ⚠整点防踩踏" : ""}
                            </div>
                          );
                        }
                        return null;
                      })() : null}
                      {!stealthMode && !isOfflinePin && rawDefects.length > 0 ? (
                        <div className="triage-2a-defects-row">
                          {rawDefects.slice(0, 3).map((d, dIdx) => (
                            <span
                              key={`${sig.signal_id}-def-${d.code || dIdx}`}
                              className={`triage-2a-defect-chip${d.severity === "major" ? " is-major" : ""}`}
                              title={d.detail || d.label}
                            >
                              {d.label || d.code}
                            </span>
                          ))}
                        </div>
                      ) : null}
                      {!stealthMode && delistFlag && altRoutes.length > 0 ? (
                        <div className="triage-2a-delist is-wrap" title={delistFlag.detail}>
                          ⚠️ {delistFlag.title}
                        </div>
                      ) : null}
                    </button>
                    <button
                      type="button"
                      className={`triage-2a-pin-btn${isPinned ? " is-pinned" : ""}${stealthMode ? " is-stealth" : ""}`}
                      data-testid="triage-card-pin-btn"
                      aria-pressed={isPinned}
                      aria-label={isPinned ? "取消固定此交易对" : "固定此交易对"}
                      title={isPinned ? "取消固定此交易对" : "固定此交易对（离队不消失，3s 实时盯盘）"}
                      disabled={pinBusy}
                      onClick={(e) => {
                        e.stopPropagation();
                        void handleTogglePin(sig, !isPinned);
                      }}
                    >
                      {isPinned ? <PushpinFilled /> : <PushpinOutlined />}
                    </button>
                    <div className={`triage-2a-feedback-row${stealthMode ? " is-stealth" : ""}`}>
                      {!stealthMode && !isOfflinePin && !isSyntheticV23 ? (
                        <>
                          <button
                            type="button"
                            className={`triage-2a-fb-btn${markedLabel === "APPROVE" ? " is-marked-ok" : ""}`}
                            disabled={feedbackBusyKey === `${sig.signal_id}:APPROVE:`}
                            onClick={() => void handleSubmitFeedback(sig, "APPROVE")}
                          >
                            ✅ 会做
                          </button>
                          <Popover
                            trigger="click"
                            open={rejectPopoverKey === sig.signal_id}
                            onOpenChange={(open) => setRejectPopoverKey(open ? sig.signal_id : null)}
                            content={
                              <div className="triage-reject-reasons">
                                {REJECT_REASON_OPTIONS.map((opt) => (
                                  <Button
                                    key={opt.code}
                                    size="small"
                                    onClick={() => void handleSubmitFeedback(sig, "REJECT", { reason: opt.code })}
                                  >
                                    {opt.label}
                                  </Button>
                                ))}
                                <Button
                                  size="small"
                                  type="text"
                                  onClick={() => void handleSubmitFeedback(sig, "REJECT", { reason: "" })}
                                >
                                  直接标不做
                                </Button>
                              </div>
                            }
                          >
                            <button
                              type="button"
                              className={`triage-2a-fb-btn${markedLabel === "REJECT" ? " is-marked-no" : ""}`}
                              disabled={feedbackBusyKey?.startsWith(`${sig.signal_id}:REJECT:`) ?? false}
                            >
                              ❌ 不做
                            </button>
                          </Popover>
                          <button
                            type="button"
                            className={`triage-2a-fb-btn${isWatched ? " is-watched" : ""}`}
                            disabled={feedbackBusyKey === `${sig.signal_id}:watch`}
                            title={isWatched ? "取消关注" : "关注该币（进入 J 层时破例推送）"}
                            onClick={() => void handleToggleWatch(sig, !isWatched)}
                          >
                            {isWatched ? "★ 已关注" : "⭐ 关注"}
                          </button>
                        </>
                      ) : null}
                      <button
                        type="button"
                        data-testid="triage-card-create-btn"
                        className={`triage-2a-create-btn${stealthMode ? " is-stealth" : ""}${mainCreateState === "created" ? " is-created" : mainCreateState === "unknown" ? " is-unknown" : ""}`}
                        disabled={mainCreateBusy}
                        title="原地直接创建暂停态 Astro 卡（仅硬阻断或命中同路空仓卡时刹停提示）"
                        onClick={(e) => {
                          e.stopPropagation();
                          void handleQuickCreateDraft(sig);
                        }}
                      >
                        {mainCreateBusy
                          ? "建卡中…"
                          : mainCreateState === "created"
                            ? "✓ 已建"
                            : mainCreateState === "unknown"
                              ? "待核对"
                              : stealthMode
                                ? "建卡"
                                : "＋ 建卡"}
                      </button>
                      {!stealthMode ? (() => {
                        const cardBuyKey = formatVenueKey(sig.route.buy_exchange, sig.route.buy_hl_dex, sig.route.buy_raw_symbol);
                        const cardSellKey = formatVenueKey(sig.route.sell_exchange, sig.route.sell_hl_dex, sig.route.sell_raw_symbol);
                        const cardVenues = Array.from(new Set([cardBuyKey, cardSellKey]));
                        const cardHasHlSubDex = cardVenues.some((vk) => vk.startsWith("hyperliquid:"));
                        const cardMuteItems: MenuProps["items"] = [
                          {
                            type: "group",
                            label: `本交易对（单向 ${formatVenueShort(cardBuyKey)} → ${formatVenueShort(cardSellKey)}）`,
                            children: [
                              {
                                key: "card-route-24h",
                                label: (
                                  <span className="triage-mute-menu-row">
                                    <span>屏蔽本交易对 24h</span>
                                    <Typography.Text type="secondary" style={{ fontSize: 11 }}>单向</Typography.Text>
                                  </span>
                                ),
                                onClick: () => void handleMuteSingleDirectionRoute(sig.symbol, cardBuyKey, cardSellKey, 24, false)
                              },
                              {
                                key: "card-route-custom",
                                label: (
                                  <span className="triage-mute-menu-row">
                                    <span>本交易对定时静音...</span>
                                    <Typography.Text type="secondary" style={{ fontSize: 11 }}>1–8760h</Typography.Text>
                                  </span>
                                ),
                                onClick: () => openCustomRouteMuteModal(sig.symbol, cardBuyKey, cardSellKey, 24)
                              },
                              {
                                key: "card-route-perm",
                                danger: true,
                                label: (
                                  <span className="triage-mute-menu-row">
                                    <span>永久屏蔽本交易对</span>
                                    <Typography.Text type="secondary" style={{ fontSize: 11 }}>黑名单</Typography.Text>
                                  </span>
                                ),
                                onClick: () => void handleMuteSingleDirectionRoute(sig.symbol, cardBuyKey, cardSellKey, null, true)
                              }
                            ]
                          },
                          { type: "divider" },
                          {
                            type: "group",
                            label: `整币定时静音（${shortSym}）`,
                            children: [
                              {
                                key: "card-whole-24h",
                                label: "整币静音 24h",
                                onClick: () => void handleMuteWholeSymbol(sig.symbol, 24, false)
                              },
                              {
                                key: "card-whole-custom",
                                label: "整币定时静音...",
                                onClick: () => openCustomMuteModal(sig.symbol, 24)
                              }
                            ]
                          },
                          { type: "divider" },
                          {
                            type: "group",
                            label: `仅对 ${shortSym} 屏蔽`,
                            children: [
                              ...cardVenues.map((vk) => ({
                                key: `card-sym:${vk}`,
                                label: `本币屏蔽 ${formatVenueShort(vk)}`,
                                onClick: () => void handleMuteExchangeSymbol(vk, sig.symbol)
                              })),
                              ...(cardHasHlSubDex
                                ? [{
                                    key: "card-sym:hyperliquid",
                                    label: "本币屏蔽 hl 整所",
                                    onClick: () => void handleMuteExchangeSymbol("hyperliquid", sig.symbol)
                                  }]
                                : [])
                            ]
                          },
                          { type: "divider" },
                          {
                            type: "group",
                            label: "全局屏蔽（不中断采集）",
                            children: [
                              ...cardVenues.map((vk) => ({
                                key: `card-global:${vk}`,
                                danger: true,
                                label: `全局屏蔽 ${formatVenueShort(vk)}`,
                                onClick: () => void handleMuteExchange(vk)
                              })),
                              ...(cardHasHlSubDex
                                ? [{
                                    key: "card-global:hyperliquid",
                                    danger: true,
                                    label: "全局屏蔽 hl 整所",
                                    onClick: () => void handleMuteExchange("hyperliquid")
                                  }]
                                : [])
                            ]
                          }
                        ];
                        return (
                          <Dropdown trigger={["click"]} menu={{ items: cardMuteItems }}>
                            <button
                              type="button"
                              className="triage-2a-mute-btn"
                              data-testid="triage-card-mute-btn"
                              title="快速屏蔽交易所或 HL 子 DEX（仅本币 / 全局）"
                              aria-label={`快速屏蔽 ${shortSym}`}
                              disabled={muteLoading !== null}
                              onClick={(e) => e.stopPropagation()}
                            >
                              <StopOutlined />
                            </button>
                          </Dropdown>
                        );
                      })() : null}
                      {detailHidden && !queueOnlyMode ? (
                        <button
                          type="button"
                          className="triage-queue-peek-btn"
                          title="展开右侧详情查看此机会"
                          aria-label={`展开查看 ${sig.symbol}`}
                          onClick={() => selectSignal(sig, { revealDetail: true })}
                        >
                          ↗
                        </button>
                      ) : null}
                    </div>
                    </div>
                    {!stealthMode && altRoutes.length > 0 ? (
                      <div className="triage-alt-routes-row">
                        {altRoutes.map((alt, idx) => {
                          const altKey =
                            alt.signal_key ||
                            `${sig.strategy_type}:${alt.pair_type || sig.pair_type}:${sig.symbol}:${alt.buy_exchange}:${alt.buy_market_type}->${alt.sell_exchange}:${alt.sell_market_type}`;
                          const altCreateKey = `alt:${sig.signal_id}:${alt.buy_exchange}:${alt.sell_exchange}:${alt.buy_raw_symbol ?? ""}:${alt.sell_hl_dex ?? ""}`;
                          const altRouteKey = buildCanonicalRouteKey({
                            symbol: alt.symbol || sig.symbol,
                            buy_exchange: alt.buy_exchange,
                            buy_market_type: String(alt.buy_market_type || "future"),
                            buy_raw_symbol: alt.buy_raw_symbol ?? null,
                            buy_hl_dex: alt.buy_hl_dex ?? null,
                            sell_exchange: alt.sell_exchange,
                            sell_market_type: String(alt.sell_market_type || "future"),
                            sell_raw_symbol: alt.sell_raw_symbol ?? null,
                            sell_hl_dex: alt.sell_hl_dex ?? null
                          });
                          const altCreateState = (routeLockVersion >= 0 && isRouteLockedUnknown(altRouteKey))
                            ? "unknown"
                            : (routeLockVersion >= 0 && isRouteInFlight(altRouteKey))
                              ? "creating"
                              : quickCreateStateByKey[altCreateKey];
                          const altBusy = altCreateState === "creating";
                          const altLabel = alt.pareto_uncertain
                            ? `${alt.style_tag ? `${alt.style_tag} · ` : ""}${alt.buy_exchange}→${alt.sell_exchange}${
                                isFiniteNum(alt.executable_open_pct)
                                  ? ` · 开${fmtSignedPct(alt.executable_open_pct)}`
                                  : ""
                              }${
                                isFiniteNum(alt.expected_4h_net_funding_pct)
                                  ? ` · 4h${fmtSignedPct(alt.expected_4h_net_funding_pct)}`
                                  : ""
                              }`
                            : `切至 ${alt.buy_exchange}→${alt.sell_exchange} (${fmtSignedPct(alt.net_edge_pct)})`;
                          return (
                            <div key={`${sig.signal_id}-alt-${idx}`} className="triage-alt-route-item">
                              <div className="triage-alt-route-summary">
                                <span className="triage-alt-route-prefix">
                                  ↳ 备选{altRoutes.length > 1 ? ` ${idx + 1}` : ""}
                                </span>
                                <button
                                  type="button"
                                  className="triage-alt-route-link"
                                  title={alt.cap_summary ? `${altLabel} ｜ 封顶摘要: ${alt.cap_summary}` : altLabel}
                                  onClick={() => selectAltRoute(sig, alt)}
                                >
                                  {altLabel}
                                </button>
                              </div>
                              <div className="triage-alt-route-actions">
                                <button
                                  type="button"
                                  className="triage-2a-fb-btn"
                                  title="标注更偏好这条备选路线"
                                  disabled={feedbackBusyKey === `${sig.signal_id}:PREFER:${altKey}`}
                                  onClick={() =>
                                    void handleSubmitFeedback(sig, "PREFER", {
                                      preferredRouteKey: altKey,
                                      preferredOver: [sig.signal_key]
                                    })
                                  }
                                >
                                  ⭐ 选这条
                                </button>
                                <button
                                  type="button"
                                  data-testid="triage-alt-create-btn"
                                  className={`triage-2a-create-btn is-alt${altCreateState === "created" ? " is-created" : altCreateState === "unknown" ? " is-unknown" : ""}`}
                                  disabled={altBusy}
                                  title="原地直接为这条备选路线创建暂停态 Astro 卡"
                                  onClick={(e) => {
                                    e.stopPropagation();
                                    void handleQuickCreateDraft(sig, alt);
                                  }}
                                >
                                  {altBusy
                                    ? "建卡中…"
                                    : altCreateState === "created"
                                      ? "✓ 已建"
                                      : altCreateState === "unknown"
                                        ? "待核对"
                                        : "＋ 建备选卡"}
                                </button>
                                {(() => {
                                  const altBuyKey = formatVenueKey(alt.buy_exchange, alt.buy_hl_dex, alt.buy_raw_symbol);
                                  const altSellKey = formatVenueKey(alt.sell_exchange, alt.sell_hl_dex, alt.sell_raw_symbol);
                                  const altMuteItems: MenuProps["items"] = [
                                    {
                                      type: "group",
                                      label: `备选单向（${formatVenueShort(altBuyKey)} → ${formatVenueShort(altSellKey)}）`,
                                      children: [
                                        {
                                          key: "alt-route-24h",
                                          label: (
                                            <span className="triage-mute-menu-row">
                                              <span>屏蔽此备选 24h</span>
                                              <Typography.Text type="secondary" style={{ fontSize: 11 }}>单向</Typography.Text>
                                            </span>
                                          ),
                                          onClick: () => void handleMuteSingleDirectionRoute(sig.symbol, altBuyKey, altSellKey, 24, false)
                                        },
                                        {
                                          key: "alt-route-custom",
                                          label: (
                                            <span className="triage-mute-menu-row">
                                              <span>此备选定时静音...</span>
                                              <Typography.Text type="secondary" style={{ fontSize: 11 }}>1–8760h</Typography.Text>
                                            </span>
                                          ),
                                          onClick: () => openCustomRouteMuteModal(sig.symbol, altBuyKey, altSellKey, 24)
                                        },
                                        {
                                          key: "alt-route-perm",
                                          danger: true,
                                          label: (
                                            <span className="triage-mute-menu-row">
                                              <span>永久屏蔽此备选</span>
                                              <Typography.Text type="secondary" style={{ fontSize: 11 }}>黑名单</Typography.Text>
                                            </span>
                                          ),
                                          onClick: () => void handleMuteSingleDirectionRoute(sig.symbol, altBuyKey, altSellKey, null, true)
                                        }
                                      ]
                                    }
                                  ];
                                  return (
                                    <Dropdown trigger={["click"]} menu={{ items: altMuteItems }}>
                                      <button
                                        type="button"
                                        className="triage-2a-mute-btn is-alt"
                                        data-testid="triage-alt-mute-btn"
                                        title={`单向屏蔽备选 ${formatVenueShort(altBuyKey)} → ${formatVenueShort(altSellKey)}`}
                                        aria-label={`单向屏蔽备选 ${shortSym} ${formatVenueShort(altBuyKey)} 到 ${formatVenueShort(altSellKey)}`}
                                        disabled={muteLoading !== null}
                                        onClick={(e) => e.stopPropagation()}
                                      >
                                        <StopOutlined />
                                      </button>
                                    </Dropdown>
                                  );
                                })()}
                              </div>
                            </div>
                          );
                        })}
                      </div>
                    ) : null}
                  </div>
                );
              })
            )}
          </div>
          </>
          )}
        </Card>

        {/* 右侧：极简大白话 5 区块一屏研判工作区（隐藏详情或纯队列小窗时卸载并停止轮询） */}
        {!hideDetail ? (
        <main className="triage-dossier-col">
          {dossierError ? (
            <Alert
              type="error"
              showIcon
              message="加载研判单失败"
              description={dossierError}
              action={
                activeQuery ? (
                  <Button
                    size="small"
                    loading={dossierLoading}
                    onClick={() => void loadDossier(activeQuery, { forceRefresh: true })}
                  >
                    重试
                  </Button>
                ) : undefined
              }
            />
          ) : null}

          {!dossier && dossierLoading ? (
            <Card>
              <div style={{ padding: 48, textAlign: "center", display: "grid", gap: 12, justifyItems: "center" }}>
                <Spin />
                <Typography.Text type="secondary">
                  正在并发聚合盘口深度、跨所报价与指数、历史价差、Event-Intel 与 Astro 现存卡...
                </Typography.Text>
              </div>
            </Card>
          ) : !dossier ? (
            <Card>
              <Empty
                description="请从左侧队列选择一条待判机会/草案，或从「实时机会」「资金费率套利」点击「研判」直达"
              />
            </Card>
          ) : (
            <>
              {/* 区块 1：首屏核心决策区（顶栏合行 + 4 格 KPI + 置顶双腿资费/周期/溢价表 + 下沉路由与去重风控） */}
              <section className={`triage-verdict-banner level-${dossier.verdict.level}`}>
                <div className="triage-verdict-top">
                  <div className="triage-hero-title-group">
                    <Typography.Title level={4} style={{ margin: 0 }}>
                      {dossier.route.symbol}
                    </Typography.Title>
                    <Tooltip title={`Astro 卡片类型：${dossier.route.pair_type}`}>
                      <Tag style={{ marginInlineEnd: 0 }}>{formatPairTypePlain(dossier.route.pair_type)}</Tag>
                    </Tooltip>
                    {(() => {
                      const verdictBadge = resolveSignalBadge(
                        dossier.verdict.strategy_type,
                        dossier.verdict.trigger_mode || activeQuery?.trigger_mode
                      );
                      return (
                        <Tag color={verdictBadge.color} style={{ marginInlineEnd: 0 }}>
                          {verdictBadge.label}
                        </Tag>
                      );
                    })()}
                    {reviewBundle.totalAlertCount > 0 ? (() => {
                      const isDanger =
                        dossier.verdict.level === "RED_BLOCKED"
                        || reviewBundle.hardFlags.length > 0
                        || reviewBundle.delistAlerts.length > 0
                        || reviewBundle.regimeTag?.tone === "error";
                      const canToggle = reviewBundle.reviewItems.length > 0;
                      const pillLabel =
                        reviewBundle.hardFlags.length > 0 || reviewBundle.delistAlerts.length > 0 || isDanger
                          ? `${reviewBundle.totalAlertCount} 项风控`
                          : `${reviewBundle.totalAlertCount} 项复核`;
                      const pillIcon = isDanger ? <StopOutlined /> : <WarningOutlined />;
                      const pillClass = `triage-hero-review-pill ${isDanger ? "is-danger" : "is-warn"}${canToggle ? "" : " is-static"}`;
                      return (
                        <Tooltip title={dossier.verdict.label}>
                          {canToggle ? (
                            <button
                              type="button"
                              data-testid="triage-hero-review-pill"
                              aria-expanded={reviewExpanded}
                              className={pillClass}
                              onClick={() => setReviewExpanded((v) => !v)}
                            >
                              {pillIcon}
                              <span>{pillLabel}</span>
                              <span>{reviewExpanded ? "▴" : "▾"}</span>
                            </button>
                          ) : (
                            <span data-testid="triage-hero-review-pill" className={pillClass}>
                              {pillIcon}
                              <span>{pillLabel}</span>
                            </span>
                          )}
                        </Tooltip>
                      );
                    })() : (
                      <Tooltip title={dossier.verdict.label}>
                        <Tag
                          color={
                            dossier.verdict.level === "GREEN_FOCUS"
                              ? "green"
                              : dossier.verdict.level === "AMBER_CAUTION"
                                ? "orange"
                                : "red"
                          }
                          icon={
                            dossier.verdict.level === "GREEN_FOCUS" ? (
                              <CheckCircleOutlined />
                            ) : dossier.verdict.level === "AMBER_CAUTION" ? (
                              <WarningOutlined />
                            ) : (
                              <StopOutlined />
                            )
                          }
                          style={{ marginInlineEnd: 0 }}
                        >
                          {dossier.verdict.level === "GREEN_FOCUS" ? "门禁通过" : dossier.verdict.label}
                        </Tag>
                      </Tooltip>
                    )}
                    {dossier.verdict.muted ? (
                      <Tag color="default" style={{ marginInlineEnd: 0 }}>
                        路线已静音
                      </Tag>
                    ) : null}
                    {dossier.quote_age_ms !== null ? (
                      <Tag
                        color={dossier.quote_age_ms > 10_000 ? "orange" : "default"}
                        style={{ marginInlineEnd: 0 }}
                      >
                        行情延迟 {fmtAgeMs(dossier.quote_age_ms)}
                      </Tag>
                    ) : null}
                    {dossier.huice_v23_eval ? (
                      <Tag
                        color={dossier.huice_v23_eval.passed ? "purple" : "red"}
                        style={{ marginInlineEnd: 0 }}
                        data-testid="dossier-huice-v23-badge"
                      >
                        {dossier.huice_v23_eval.passed
                          ? `${dossier.huice_v23_eval.sub_track_badge || "[v2.3]"} ${dossier.huice_v23_eval.tier} · V* ${
                              typeof dossier.huice_v23_eval.v_star === "number"
                                ? `${dossier.huice_v23_eval.v_star >= 0 ? "+" : ""}${dossier.huice_v23_eval.v_star.toFixed(2)}%`
                                : "—"
                            } · H*=${dossier.huice_v23_eval.h_star || "—"} · ${dossier.huice_v23_eval.exec_mode || "MT"}`
                          : `v2.3 拦截: ${(dossier.huice_v23_eval.rejects || []).map((r) => r.label).join(" / ") || "未通过"}`}
                      </Tag>
                    ) : null}
                  </div>

                  {/* 操作按钮与标题合并为同行，释放首屏纵深 */}
                  <Space wrap size={6} className="triage-hero-actions">
                    {(() => {
                      const heroRouteKey = buildCanonicalRouteKey(dossier.route);
                      const heroUiKey = `hero:${heroRouteKey}`;
                      const heroState = (routeLockVersion >= 0 && isRouteLockedUnknown(heroRouteKey))
                        ? "unknown"
                        : (routeLockVersion >= 0 && isRouteInFlight(heroRouteKey))
                          ? "creating"
                          : quickCreateStateByKey[heroUiKey];
                      const heroBusy = heroState === "creating";
                      return (
                        <>
                          <Button
                            size="small"
                            type="primary"
                            icon={<SafetyCertificateOutlined />}
                            loading={heroBusy}
                            disabled={primaryCtaDisabled || heroBusy}
                            data-testid="triage-hero-create-btn"
                            onClick={() => {
                              if (hasPreloadedDraft) {
                                setQuickDraftOpen(false);
                                setQuickDraftDossier(null);
                                setQuickDraftInitialDraft(null);
                                setQuickDraftBrakeReasons([]);
                                setDrawerOpen(true);
                                return;
                              }
                              const heroQuery: TriageDossierQuery = {
                                signal_id: dossier.signal_id,
                                draft_id: null,
                                symbol: dossier.route.symbol,
                                pair_type: dossier.route.pair_type,
                                buy_exchange: dossier.route.buy_exchange,
                                buy_market_type: String(dossier.route.buy_market_type || "future"),
                                sell_exchange: dossier.route.sell_exchange,
                                sell_market_type: String(dossier.route.sell_market_type || "future"),
                                buy_raw_symbol: dossier.route.buy_raw_symbol ?? null,
                                sell_raw_symbol: dossier.route.sell_raw_symbol ?? null,
                                buy_hl_dex: dossier.route.buy_hl_dex ?? null,
                                sell_hl_dex: dossier.route.sell_hl_dex ?? null,
                                strategy_type: activeQuery?.strategy_type ?? dossier.verdict.strategy_type,
                                trigger_mode: activeQuery?.trigger_mode ?? null
                              };
                              void runOneClickCreate(heroQuery, heroUiKey);
                            }}
                          >
                            {heroBusy
                              ? "建卡中…"
                              : heroState === "created"
                                ? "✓ 已建"
                                : heroState === "unknown"
                                  ? "待核对"
                                  : primaryCtaLabel}
                          </Button>
                          {!hasPreloadedDraft ? (
                            <Button
                              size="small"
                              data-testid="triage-hero-open-drawer-btn"
                              disabled={primaryCtaDisabled}
                              title="打开预览抽屉微调参数或执行 dry_run 演练"
                              onClick={() => {
                                setQuickDraftOpen(false);
                                setQuickDraftDossier(null);
                                setQuickDraftInitialDraft(null);
                                setQuickDraftBrakeReasons([]);
                                setDrawerOpen(true);
                              }}
                            >
                              调参抽屉
                            </Button>
                          ) : null}
                        </>
                      );
                    })()}
                    <Button
                      size="small"
                      icon={<LineChartOutlined />}
                      onClick={() => openPairMonitorFromDossier(dossier)}
                    >
                      价差曲线
                    </Button>
                    <Button
                      size="small"
                      icon={<EyeInvisibleOutlined />}
                      data-testid="triage-hero-hide-detail-btn"
                      title="快捷键：] 或 Ctrl+Shift+H"
                      onClick={toggleDetailHidden}
                    >
                      收起详情
                    </Button>
                    <Dropdown
                      trigger={["click"]}
                      menu={{ items: muteMenuItems }}
                      disabled={dossierLoading || muteLoading !== null || removingMuteKey !== null}
                    >
                      <Button
                        size="small"
                        icon={<AudioMutedOutlined />}
                        loading={muteLoading !== null}
                        disabled={dossierLoading || muteLoading !== null || removingMuteKey !== null}
                      >
                        静音 / 拉黑 <DownOutlined />
                      </Button>
                    </Dropdown>
                  </Space>
                </div>

                {/* 核心 5 格 KPI：开平价差 / 深度 / 净资费 / 双腿溢价差 / 涨跌幅 单排等宽齐平 */}
                <div className="triage-hero-kpis triage-mono">
                  <div className="triage-hero-kpi-card">
                    <div className="triage-hero-kpi-label">现开仓价差</div>
                    <div
                      className="triage-hero-kpi-val"
                      style={{ color: (dossier.route.open_spread_pct ?? 0) > 0 ? "#10b981" : undefined }}
                    >
                      {fmtSignedPct(dossier.route.open_spread_pct)}
                    </div>
                    <Tooltip title="反向平仓时两所盘口价差；回落至 0% 以下平仓可赚取全部价差">
                      <div className="triage-hero-kpi-sub" style={{ cursor: "help" }}>
                        平仓 {fmtSignedPct(dossier.route.close_spread_pct)}
                        {isFiniteNum(bookWidthPct) ? ` · 宽 ${bookWidthPct.toFixed(2)}%` : ""}
                      </div>
                    </Tooltip>
                  </div>

                  <Tooltip
                    title={
                      isFundingCarryStrategy
                        ? "资费套利策略主显双腿前 20 档盘口较浅一侧的真实挂单深度（min_depth_usdt）；次级指标「纯价差扣费」为不含未来资费收益时仅靠开仓价差扣费仍为正收益的最大深度（0 U 不代表盘口无深度）"
                        : "按双腿前 20 档真实盘口逐档测算，扣除滑点、双边手续费与近期资费后净收益仍为正的最大可开仓深度；次级指标「实深」为双腿前 20 档盘口较浅一侧的物理挂单深度"
                    }
                  >
                    <div
                      className="triage-hero-kpi-card triage-depth-kpi"
                      data-testid="triage-topbar-depth-kpi"
                    >
                      {isFundingCarryStrategy ? (
                        <>
                          <div className="triage-hero-kpi-label">
                            <span>盘口实深</span>
                            <QuestionCircleOutlined className="triage-kpi-help-icon" />
                          </div>
                          <div className="triage-hero-kpi-val">{fmtUsd(actualBookDepthUsdt)}</div>
                          <div className="triage-hero-kpi-sub">
                            纯价差扣费 {fmtUsd(dossier.depth_ladder.max_positive_edge_usdt)}
                          </div>
                        </>
                      ) : (
                        <>
                          <div className="triage-hero-kpi-label">
                            <span>正收益可做深度</span>
                            <QuestionCircleOutlined className="triage-kpi-help-icon" />
                          </div>
                          <div className="triage-hero-kpi-val">
                            {fmtUsd(dossier.depth_ladder.max_positive_edge_usdt)}
                          </div>
                          <div className="triage-hero-kpi-sub">实深 {fmtUsd(actualBookDepthUsdt)}</div>
                        </>
                      )}
                    </div>
                  </Tooltip>

                  <Tooltip title="下次结算预计净收支与未来 4h 累计净资费（+ 绿字收息 / - 红字付息）">
                    <div className="triage-hero-kpi-card" data-testid="triage-topbar-net-funding-kpi">
                      <div className="triage-hero-kpi-label">
                        {fundingModel?.nextNetFundingLabel ?? "下次净资费"}
                      </div>
                      <div
                        className="triage-hero-kpi-val"
                        style={{
                          color: isFiniteNum(fundingModel?.nextNetFundingPct)
                            ? fundingModel!.nextNetFundingPct! > 0.005
                              ? "#10b981"
                              : fundingModel!.nextNetFundingPct! < -0.005
                                ? "#ef4444"
                                : undefined
                            : undefined
                        }}
                      >
                        {fmtFundingPct(fundingModel?.nextNetFundingPct)}
                      </div>
                      <div className="triage-hero-kpi-sub">
                        {isFiniteNum(fundingModel?.cum4h)
                          ? `4h 累计 ${fmtFundingPct(fundingModel?.cum4h)}`
                          : fundingModel?.hasIntervalMismatch
                            ? `周期不同 (${fundingModel.buyRow.intervalHours}h / ${fundingModel.sellRow.intervalHours}h)`
                            : "双腿净资费汇总"}
                      </div>
                    </div>
                  </Tooltip>

                  <Tooltip title="两所合约溢价指数之差（卖腿溢价 − 买腿溢价）及当前资费/指数态势判断">
                    <div className="triage-hero-kpi-card" data-testid="triage-topbar-prem-diff-kpi">
                      <div className="triage-hero-kpi-label triage-kpi-label-with-link">
                        <span>{fundingModel?.hasSpotLeg ? "现合溢价差" : "双腿溢价差 (卖-买)"}</span>
                        <button
                          type="button"
                          className="triage-kpi-inspect-btn"
                          data-testid="triage-kpi-inspect-components-btn"
                          onClick={(e) => {
                            e.stopPropagation();
                            openIndexImpactDrawer();
                          }}
                        >
                          查成分 ↗
                        </button>
                      </div>
                      <div className="triage-hero-kpi-val" style={{ color: "var(--triage-accent)" }}>
                        {fmtFundingPct(fundingModel?.decomp.premDiff)}
                      </div>
                      <div
                        className={`triage-hero-kpi-sub triage-tone-${fundingModel?.ledgerBadge.color ?? "default"}`}
                      >
                        {fundingModel?.ledgerBadge.text ?? "—"}
                      </div>
                    </div>
                  </Tooltip>

                  {(() => {
                    const perf = dossier.price_performance;
                    const buyChg = perf?.changes?.buy;
                    const sellChg = perf?.changes?.sell;
                    const buyShort = shortVenueForKpi(dossier.route.buy_exchange);
                    const sellShort = shortVenueForKpi(dossier.route.sell_exchange);
                    const kpiTitle = `买腿 ${buyShort}：1h ${fmtChangeCompact(buyChg?.h1)} / 4h ${fmtChangeCompact(buyChg?.h4)} / 24h ${fmtChangeCompact(buyChg?.h24)} ｜ 卖腿 ${sellShort}：1h ${fmtChangeCompact(sellChg?.h1)} / 4h ${fmtChangeCompact(sellChg?.h4)} / 24h ${fmtChangeCompact(sellChg?.h24)}`;
                    return (
                      <div
                        className="triage-hero-kpi-card is-change"
                        data-testid="triage-topbar-price-change-kpi"
                        title={kpiTitle}
                      >
                        <div className="triage-hero-kpi-label">
                          <span>24h 涨幅 · {buyShort}</span>
                        </div>
                        <div
                          className="triage-hero-kpi-val"
                          style={{ color: changeColorOf(buyChg?.h24) }}
                        >
                          {fmtChangeCompact(buyChg?.h24)}
                        </div>
                        <div className="triage-hero-kpi-sub">
                          1h{" "}
                          <span style={{ color: changeColorOf(buyChg?.h1), fontWeight: 600 }}>
                            {fmtChangeCompact(buyChg?.h1)}
                          </span>
                          {" · "}4h{" "}
                          <span style={{ color: changeColorOf(buyChg?.h4), fontWeight: 600 }}>
                            {fmtChangeCompact(buyChg?.h4)}
                          </span>
                        </div>
                      </div>
                    );
                  })()}
                </div>

                {/* 首屏直出：双腿核心 4 列速览表（当前费率为主 + 资费周期/变周期时机 + 溢价指数；资费降级时仍保留双腿路线与盘口价） */}
                {fundingModel ? (
                  <TriageHeroFundingTable model={fundingModel} canonicalSymbol={dossier.route.symbol} />
                ) : null}

                {/* 位置 A：双所累计涨跌幅（%）走势图（首屏费率表正下方直出，可一键折叠持久化） */}
                <TriagePriceChangeChart
                  performance={dossier.price_performance}
                  buyExchange={dossier.route.buy_exchange}
                  sellExchange={dossier.route.sell_exchange}
                  routeKey={dossierRouteKey}
                  shortExchangeLabel={shortVenueForKpi}
                  fetch72h={fetchPricePerf72h}
                />

                {/* 下沉区：Astro 单行路由提示 + 高危必显红灯 + 去重折叠的人工复核条 */}
                {dossier.astro_context.conflict_preview ? (
                  <div
                    className={`triage-astro-strip ${
                      conflictAction === "BLOCKED_ACTIVE_OR_HOLDING"
                        ? "is-danger"
                        : conflictAction === "UPDATE_PAUSED_EMPTY"
                          ? "is-info"
                          : "is-ok"
                    }`}
                  >
                    <span className="triage-astro-strip-text">
                      <strong>Astro：</strong>
                      {dossier.astro_context.conflict_preview.reason}
                    </span>
                    {conflictAction === "BLOCKED_ACTIVE_OR_HOLDING" && conflictTargetWebCard ? (
                      <Button
                        size="small"
                        type="primary"
                        ghost
                        disabled={drawerOpen}
                        onClick={() => {
                          existingCardsSectionRef.current?.scrollIntoView?.({ behavior: "smooth", block: "center" });
                          setInlineEditShowRefParams(true);
                          setInlineEditCard(conflictTargetWebCard);
                        }}
                      >
                        原地编辑该现存卡
                      </Button>
                    ) : null}
                  </div>
                ) : null}

                {huiceShadow?.enabled ? (
                  <HuiceV23DossierCompareStrip
                    blocked={activeDossierShadowMatch.blocked}
                    matched={activeDossierShadowMatch.matched}
                    added={activeDossierShadowMatch.added}
                    routeEval={dossier.huice_v23_eval}
                  />
                ) : null}

                {reviewBundle.delistAlerts.map((delistAlert, idx) => (
                  <Alert
                    key={`delist-${idx}-${delistAlert.title}`}
                    type="error"
                    showIcon
                    message={`⚠️ ${delistAlert.title}`}
                    description={delistAlert.detail}
                  />
                ))}

                {reviewBundle.dividendGuard?.triggered ? (
                  <Alert
                    data-testid="triage-dossier-dividend-alert"
                    type={reviewBundle.dividendGuard.code === "DIVIDEND_WINDOW" ? "error" : "warning"}
                    showIcon
                    message={
                      reviewBundle.dividendGuard.code === "DIVIDEND_WINDOW"
                        ? `派息窗口：${reviewBundle.dividendGuard.summary}`
                        : `疑似派息抢跑：${reviewBundle.dividendGuard.summary}`
                    }
                    description={
                      <div style={{ display: "flex", flexDirection: "column", gap: 4, fontSize: 12 }}>
                        <div>
                          <strong>双腿补息对照：</strong>
                          {reviewBundle.dividendGuard.leg_comparison.buy_venue_label}（
                          {reviewBundle.dividendGuard.leg_comparison.buy_rule}）vs{" "}
                          {reviewBundle.dividendGuard.leg_comparison.sell_venue_label}（
                          {reviewBundle.dividendGuard.leg_comparison.sell_rule}）
                        </div>
                        {isFiniteNum(reviewBundle.dividendGuard.estimated_yield_pct) ? (
                          <div>
                            <strong>派息测算：</strong>估算派息率{" "}
                            <span className="triage-mono">
                              {reviewBundle.dividendGuard.estimated_yield_pct!.toFixed(2)}%
                            </span>
                            {isFiniteNum(reviewBundle.dividendGuard.net_spread_after_dividend_pct) ? (
                              <>
                                {" "}· 扣息后净价差{" "}
                                <span className="triage-mono">
                                  {fmtSignedPct(reviewBundle.dividendGuard.net_spread_after_dividend_pct)}
                                </span>
                              </>
                            ) : null}
                          </div>
                        ) : null}
                        {reviewBundle.dividendGuard.notices.length > 0 ? (
                          <div>
                            <strong>命中原始公告：</strong>
                            <ul style={{ margin: "2px 0 0 18px", padding: 0 }}>
                              {reviewBundle.dividendGuard.notices.slice(0, 4).map((n, i) => (
                                <li key={`div-n-${i}`}>
                                  [{n.exchange_label || n.exchange}
                                  {n.ex_date ? ` · 除息 ${n.ex_date}` : ""}
                                  {isFiniteNum(n.amount_per_share) ? ` · $${n.amount_per_share}` : ""}]{" "}
                                  {n.title}
                                </li>
                              ))}
                            </ul>
                          </div>
                        ) : null}
                      </div>
                    }
                  />
                ) : reviewBundle.dividendFlag ? (
                  <Alert
                    data-testid="triage-dossier-dividend-alert"
                    type={reviewBundle.dividendFlag.code === "DIVIDEND_WINDOW" ? "error" : "warning"}
                    showIcon
                    message={`${reviewBundle.dividendFlag.code === "DIVIDEND_WINDOW" ? "🚨" : "⚠️"} ${reviewBundle.dividendFlag.title}`}
                    description={reviewBundle.dividendFlag.detail}
                  />
                ) : null}

                {reviewBundle.hardFlags.length > 0 ? (
                  <div className="triage-hard-flags-box" data-testid="triage-hard-flags-box">
                    {reviewBundle.hardFlags.map((flag, i) => (
                      <Tooltip key={`h-${flag.code}-${i}`} title={flag.detail}>
                        <Tag color="red" icon={<ExclamationCircleOutlined />} style={{ marginInlineEnd: 0 }}>
                          硬红灯：{flag.title}
                        </Tag>
                      </Tooltip>
                    ))}
                  </div>
                ) : null}

                {reviewBundle.reviewItems.length > 0 ? (
                  <div
                    className={`triage-review-box ${
                      reviewBundle.regimeTag?.tone === "error"
                        ? "is-danger"
                        : reviewBundle.reviewWarningCount > 0
                          ? "is-warn"
                          : reviewBundle.regimeTag?.tone === "success"
                            ? "is-ok"
                            : "is-info"
                    }`}
                    data-testid="triage-review-box"
                  >
                    <button
                      type="button"
                      className="triage-review-bar"
                      data-testid="triage-review-bar"
                      aria-expanded={reviewExpanded}
                      onClick={() => setReviewExpanded((v) => !v)}
                    >
                      <div className="triage-review-bar-left">
                        {reviewBundle.reviewWarningCount > 0 ? (
                          <span className="triage-review-badge">
                            <WarningOutlined /> 人工复核 ({reviewBundle.reviewWarningCount})
                          </span>
                        ) : null}
                        {reviewBundle.regimeTag ? (
                          <Tag color={reviewBundle.regimeTag.color} style={{ marginInlineEnd: 0 }}>
                            {reviewBundle.regimeTag.label}
                          </Tag>
                        ) : null}
                        <span className="triage-review-preview">
                          {reviewBundle.reviewItems.map((item) => item.title).join(" · ")}
                        </span>
                      </div>
                      <span className="triage-review-toggle-text">
                        {reviewExpanded ? "收起 ▴" : "展开 ▾"}
                      </span>
                    </button>

                    {reviewExpanded ? (
                      <div className="triage-review-list" data-testid="triage-review-list">
                        {reviewBundle.reviewItems.map((item) => (
                          <div key={item.key} className="triage-review-item">
                            <Tag color={item.tagColor} style={{ marginInlineEnd: 0 }}>
                              {item.tag}
                            </Tag>
                            <div className="triage-review-item-body">
                              <div className="triage-review-item-title">{item.title}</div>
                              {item.detail ? (
                                <div className="triage-review-item-detail">{item.detail}</div>
                              ) : null}
                            </div>
                          </div>
                        ))}
                      </div>
                    ) : null}
                  </div>
                ) : null}
              </section>

              {dossier.funding_and_events.event_intel.stale ? (
                <Alert
                  type="warning"
                  showIcon
                  message={`Event-Intel 事件防雷源失联（${Math.round(dossier.funding_and_events.event_intel.age_seconds ?? dossier.funding_and_events.event_intel.stale_age_seconds ?? 0)}s），请人工复核近期派息、充提与护栏状态`}
                />
              ) : null}

              {/* 区块 2：双腿资费与溢价拆解明细（价差来源 + 合理性账本 + 反手/周期切换 + 三合一折叠抽屉） */}
              <TriageEquilibriumCard
                analysis={dossier.equilibrium_analysis}
                regime={dossier.regime_analysis}
                venueAnchor={dossier.venue_anchor}
                openSpreadPct={dossier.route.open_spread_pct}
                fundingEvents={dossier.funding_and_events}
                route={dossier.route}
                model={fundingModel ?? undefined}
                onSwitchRoute={selectPureRoute}
              />

              {/* 区块 3：左「溢价联动与历史价差」｜ 右「各交易所报价与指数对比 + 一键订阅指数成分」 */}
              <div className="triage-grid-2">
                <div id="triage-spread-chart-anchor" ref={spreadChartAnchorRef} style={{ minWidth: 0 }}>
                <TriageSpreadChart
                  history={dossier.spread_history}
                  premiumSeries60m={dossier.premium_series_60m}
                  currentSpreadPct={dossier.route.open_spread_pct}
                  buyExchange={dossier.route.buy_exchange}
                  sellExchange={dossier.route.sell_exchange}
                  buyPremiumPct={dossier.regime_analysis?.buy_leg.premium_pct ?? dossier.equilibrium_analysis?.buy_leg_funding?.premium_index_pct ?? null}
                  sellPremiumPct={dossier.regime_analysis?.sell_leg.premium_pct ?? dossier.equilibrium_analysis?.sell_leg_funding?.premium_index_pct ?? null}
                  currentIndexDiffPct={dossier.venue_anchor.buy_sell_index_diff_pct ?? null}
                  hours={hours}
                  onChangeHours={setHours}
                  routeKey={dossierRouteKey}
                />
                </div>

                <Card
                  className="triage-block-card triage-anchor-card"
                  size="small"
                  title="各交易所报价与指数对比"
                  extra={
                    currentWatchSymbol || currentSentinelSymbol ? (
                      <Space size={6} wrap>
                        {currentSentinelSymbol ? (
                          activeCurrentSentinel ? (
                            <Tooltip
                              title={
                                activeCurrentSentinelScope
                                  ? `该标的定向变盘哨兵运行中（${activeCurrentSentinelScope}），点击打开控制台调整范围、查看实时状态或关闭`
                                  : "该标的 6 路跨所变盘哨兵运行中，点击打开控制台查看实时状态、重置基线或关闭"
                              }
                            >
                              <Button
                                size="small"
                                data-testid="arb-sentinel-toggle-btn"
                                loading={sentinelBusySymbol === currentSentinelSymbol}
                                type="default"
                                icon={<AlertOutlined />}
                                className="triage-sentinel-btn-active"
                                onClick={() => setSentinelDrawerOpen(true)}
                              >
                                {activeCurrentSentinelScope
                                  ? `变盘哨兵中 (${activeCurrentSentinelScope})`
                                  : "变盘哨兵中 (6路)"}
                              </Button>
                            </Tooltip>
                          ) : (
                            <Space.Compact size="small">
                              <Tooltip title="一键开启 6 路跨所变盘哨兵（指数改表 / 溢价骤缩 / 充提恢复 / 孤岛现货崩盘 / 周期突变 / 整点吃息），P0 直推 PingDeck 强响铃">
                                <Button
                                  size="small"
                                  data-testid="arb-sentinel-toggle-btn"
                                  loading={sentinelBusySymbol === currentSentinelSymbol}
                                  type="primary"
                                  danger
                                  ghost
                                  icon={<AlertOutlined />}
                                  onClick={() =>
                                    void handleUpsertSentinel({ symbol: currentSentinelSymbol, enabled: true })
                                  }
                                >
                                  开启变盘哨兵
                                </Button>
                              </Tooltip>
                              <Tooltip title="定向筛选交易所、信号路数（如仅 S1 指数改表）与重点成分来源后开启，跳过无关所轮询与刷屏">
                                <Button
                                  size="small"
                                  data-testid="arb-sentinel-scoped-btn"
                                  disabled={sentinelBusySymbol !== null}
                                  type="default"
                                  onClick={() => {
                                    setSentinelScopedLaunchSeq((n) => n + 1);
                                    setSentinelDrawerOpen(true);
                                  }}
                                >
                                  定所开启
                                </Button>
                              </Tooltip>
                            </Space.Compact>
                          )
                        ) : null}
                        {currentWatchSymbol ? (
                          <Tooltip
                            title={
                              manualIndexWatchItem
                                ? "已加入手动订阅（覆盖 Binance / OKX / Bybit / Bitget / Gate 5 所），点击取消"
                                : autoIndexWatchActive
                                  ? "当前已由浮窗/持仓/运行卡片自动联动监控；点击可固定加入手动订阅列表"
                                  : "订阅后将监控 Binance / OKX / Bybit / Bitget / Gate 5 所现货指数成分权重变动并实时推送"
                            }
                          >
                            <Button
                              size="small"
                              data-testid="index-sub-btn"
                              loading={indexSubBusy}
                              type={manualIndexWatchItem || autoIndexWatchActive ? "default" : "primary"}
                              ghost={!manualIndexWatchItem && !autoIndexWatchActive}
                              icon={manualIndexWatchItem || autoIndexWatchActive ? <CheckOutlined /> : <PlusOutlined />}
                              className={
                                manualIndexWatchItem || autoIndexWatchActive ? "triage-index-sub-active" : undefined
                              }
                              onClick={() => void handleToggleIndexSubscription()}
                            >
                              {manualIndexWatchItem
                                ? "已订阅指数成分 (5所)"
                                : autoIndexWatchActive
                                  ? "自动监控指数成分 (5所)"
                                  : "订阅指数成分变动 (5所)"}
                            </Button>
                          </Tooltip>
                        ) : null}
                      </Space>
                    ) : null
                  }
                >
                  <div className="triage-block-kpis">
                    <span>
                      各所现货指数价：
                      {isFiniteNum(dossier.venue_anchor.index_max_gap_pct) ? (
                        <strong
                          style={{
                            color:
                              dossier.venue_anchor.index_max_gap_pct >= 0.5
                                ? "#ef4444"
                                : dossier.venue_anchor.index_max_gap_pct >= 0.15
                                  ? "#f59e0b"
                                  : "#10b981"
                          }}
                        >
                          {dossier.venue_anchor.index_max_gap_pct >= 0.5
                            ? `出现分化！（最大差 ${dossier.venue_anchor.index_max_gap_pct.toFixed(2)}%）`
                            : dossier.venue_anchor.index_max_gap_pct >= 0.15
                              ? `略有偏差（最大差 ${dossier.venue_anchor.index_max_gap_pct.toFixed(2)}%）`
                              : `基本一致（最大差仅 ${dossier.venue_anchor.index_max_gap_pct.toFixed(2)}%）`}
                        </strong>
                      ) : (
                        <strong>参考 {dossier.venue_anchor.healthy_venue_count} 家交易所</strong>
                      )}
                    </span>
                    <span>
                      现货参考价{" "}
                      <strong>
                        {fmtGatePrice(
                          dossier.venue_anchor.index_median_price ?? dossier.venue_anchor.reference_median_price
                        )}
                      </strong>
                    </span>
                    {anchorBadge ? (
                      <Tag color={anchorBadge.color} style={{ marginInlineEnd: 0 }}>
                        {anchorBadge.text}
                      </Tag>
                    ) : null}
                  </div>

                  <Table
                    className="triage-anchor-table"
                    size="small"
                    pagination={false}
                    rowKey={(r) => `${r.exchange}-${r.market_type}-${r.raw_symbol ?? ""}-${r.dex ?? ""}`}
                    columns={anchorColumns}
                    dataSource={dossier.venue_anchor.ladder}
                    scroll={{ y: 210, x: "max-content" }}
                    locale={{ emptyText: "暂无跨所实时报价" }}
                  />

                  {dossier.spot_transfers && dossier.spot_transfers.venues.length > 0 ? (() => {
                    const st = dossier.spot_transfers;
                    const buyExLow = dossier.route.buy_exchange.toLowerCase();
                    const sellExLow = dossier.route.sell_exchange.toLowerCase();
                    const totalChainsCount = st.venues.reduce((acc, v) => acc + v.networks.length, 0);
                    const hasAnyPartial = st.venues.some(
                      (v) => v.query_status === "ok" && (v.deposit_state === "partial" || v.withdraw_state === "partial")
                    );
                    const hasAnyOkOpen = st.venues.some(
                      (v) => v.query_status === "ok" && v.deposit_state === "enabled" && v.withdraw_state === "enabled"
                    );
                    const summaryTag = st.any_suspended
                      ? { color: "red", text: "存在全链暂停" }
                      : hasAnyPartial
                        ? { color: "orange", text: "部分链暂停" }
                        : st.status !== "ok"
                          ? { color: "orange", text: "部分查询降级" }
                          : hasAnyOkOpen
                            ? { color: "green", text: "已核验所正常" }
                            : { color: "default", text: "待配Key / 无现货" };
                    return (
                      <div
                        className={`triage-transfer-box${st.any_suspended ? " has-suspended" : ""}`}
                        data-testid="triage-spot-transfers-box"
                      >
                        <div className="triage-transfer-head">
                          <Space size={6} wrap>
                            <span className="triage-transfer-title">
                              各所现货充提（{st.asset}）
                            </span>
                            <Tag color={summaryTag.color} style={{ marginInlineEnd: 0 }}>
                              {summaryTag.text}
                            </Tag>
                          </Space>
                          {totalChainsCount > 0 ? (
                            <Button
                              size="small"
                              type="link"
                              style={{ paddingInline: 0, height: "auto", fontSize: 12 }}
                              data-testid="spot-transfer-details-btn"
                              icon={transferDetailsOpen ? <CaretDownOutlined /> : <CaretRightOutlined />}
                              onClick={() => setTransferDetailsOpen((v) => !v)}
                            >
                              逐链明细 ({totalChainsCount})
                            </Button>
                          ) : null}
                        </div>

                        <div className="triage-transfer-grid">
                          {st.venues.map((venue) => {
                            const exLow = venue.exchange.toLowerCase();
                            const exLabel = TRANSFER_EXCHANGE_LABEL[exLow] || venue.exchange.toUpperCase();
                            const isBuyLeg = exLow === buyExLow;
                            const isSellLeg = exLow === sellExLow;
                            const noticeTitle = venue.query_status === "needs_key"
                              ? transferNoticeByExchange.get(exLow)
                              : undefined;
                            const badge = classifySpotTransferVenue(venue);
                            return (
                              <Tooltip
                                key={exLow}
                                title={
                                  <span style={{ whiteSpace: "pre-line", fontSize: 12 }}>
                                    {buildSpotTransferTooltip(venue, noticeTitle)}
                                  </span>
                                }
                              >
                                <div
                                  className={`triage-transfer-chip is-${badge.tone}${isBuyLeg || isSellLeg ? " is-route-leg" : ""}`}
                                  data-testid={`spot-transfer-venue-${exLow}`}
                                >
                                  <div className="triage-transfer-chip-top">
                                    <strong>{exLabel}</strong>
                                    <span className="triage-transfer-chip-flags">
                                      {isBuyLeg ? <span className="triage-transfer-leg-tag is-buy">买</span> : null}
                                      {isSellLeg ? <span className="triage-transfer-leg-tag is-sell">卖</span> : null}
                                      {noticeTitle ? (
                                        <span className="triage-transfer-notice-dot" title={noticeTitle}>
                                          公告
                                        </span>
                                      ) : null}
                                    </span>
                                  </div>
                                  <div className="triage-transfer-chip-status">{badge.text}</div>
                                </div>
                              </Tooltip>
                            );
                          })}
                        </div>

                        {transferDetailsOpen && totalChainsCount > 0 ? (
                          <div className="triage-transfer-details triage-mono" data-testid="spot-transfer-details-panel">
                            {st.venues
                              .filter((v) => v.networks.length > 0)
                              .map((venue) => {
                                const exLow = venue.exchange.toLowerCase();
                                const exLabel = TRANSFER_EXCHANGE_LABEL[exLow] || venue.exchange.toUpperCase();
                                return (
                                  <div key={exLow} className="triage-transfer-detail-group">
                                    <div className="triage-transfer-detail-venue">
                                      <strong>{exLabel}</strong> ({venue.asset})
                                    </div>
                                    <div className="triage-transfer-detail-chains">
                                      {venue.networks.map((net, idx) => (
                                        <span key={`${exLow}-${net.network}-${idx}`} className="triage-transfer-chain-pill">
                                          <span className="triage-transfer-chain-name">{net.network}</span>
                                          <span className={net.deposit_enabled === true ? "is-open" : net.deposit_enabled === false ? "is-off" : "is-unk"}>
                                            充{formatBoolTransferFlag(net.deposit_enabled)}
                                          </span>
                                          <span>/</span>
                                          <span className={net.withdraw_enabled === true ? "is-open" : net.withdraw_enabled === false ? "is-off" : "is-unk"}>
                                            提{formatBoolTransferFlag(net.withdraw_enabled)}
                                          </span>
                                        </span>
                                      ))}
                                    </div>
                                  </div>
                                );
                              })}
                          </div>
                        ) : null}
                      </div>
                    );
                  })() : null}

                  {latestIndexChange ? (
                    <div className="triage-comp-change-alert" data-testid="index-comp-change-alert">
                      ⚠️ {formatRelativeTimePlain(latestIndexChange.created_at)}检测到{" "}
                      <strong>{latestIndexChange.exchange}</strong> 指数成分变动：
                      {formatIndexChangeSummary(latestIndexChange)}
                    </div>
                  ) : null}

                  <div>
                    <Button
                      size="small"
                      data-testid="triage-block3-open-components-btn"
                      icon={<RadarChartOutlined />}
                      onClick={openIndexImpactDrawer}
                    >
                      查看实时指数成分与单位影响 ({indexSnapshots.length > 0 ? `${indexSnapshots.length}所` : "5所"})
                    </Button>
                    {indexCompOpen ? (
                      <div className="triage-comp-snapshot-box triage-mono" data-testid="index-comp-snapshot-box">
                        {indexSnapshots.length > 0 ? (
                          indexSnapshots.map((snap) => {
                            const hasRecentChange = changedExchangesSet.has(snap.exchange.toLowerCase());
                            return (
                              <div
                                key={`${snap.exchange}-${snap.symbol}`}
                                className={`triage-comp-snapshot-row${hasRecentChange ? " is-changed" : ""}`}
                              >
                                <strong>
                                  {formatComponentSourceName(snap.exchange)}
                                  {hasRecentChange ? " (近期变更)" : ""}
                                </strong>
                                ：{formatSnapshotComponentsLine(snap.components)}
                              </div>
                            );
                          })
                        ) : (
                          <Typography.Text type="secondary" style={{ fontSize: 12 }}>
                            暂无已入库的指数成分快照；点击右上角「订阅指数成分变动」后，后台巡检将自动抓齐 5 所成分权重。
                          </Typography.Text>
                        )}
                      </div>
                    ) : null}
                  </div>
                </Card>
              </div>

              {/* 区块 4：左「不同金额实盘开仓深度 & 限价检查」｜ 右「事件防雷与交易所公告」 */}
              <div className="triage-grid-2">
                <Card
                  className="triage-block-card"
                  size="small"
                  title="不同金额实盘开仓深度 & 限价检查"
                  extra={
                    dossier.depth_ladder.status !== "ok" ? (
                      <Tag color="orange">盘口数据降级</Tag>
                    ) : dossier.open_gate?.spot_exit_blocked ? (
                      <Tag color="red">现货平仓受限</Tag>
                    ) : dossier.open_gate?.blocked ? (
                      <Tag color="red">存在禁开阻断</Tag>
                    ) : (
                      dossier.open_gate?.buy_leg.state === "tight"
                      || dossier.open_gate?.sell_leg.state === "tight"
                      || dossier.open_gate?.buy_exit_leg?.state === "tight"
                      || dossier.open_gate?.sell_exit_leg?.state === "tight"
                    ) ? (
                      <Tag color="orange">贴近限价墙 · 注意余量</Tag>
                    ) : (
                      <Tag color="green">盘口正常 · 双腿可开仓</Tag>
                    )
                  }
                >
                  {dossier.depth_ladder.status !== "ok" ? (
                    <Alert
                      type="warning"
                      showIcon
                      message={dossier.depth_ladder.error || "盘口深度暂不可用，其余研判区块仍可正常参考"}
                    />
                  ) : null}

                  <div className="triage-block-kpis">
                    <span>
                      买一/卖一价差{" "}
                      <strong>
                        {fmtSignedPct(dossier.depth_ladder.top_open_pct ?? dossier.route.open_spread_pct)}
                      </strong>
                    </span>
                    <span>
                      前20档深度{" "}
                      <strong>
                        买 {fmtUsd(dossier.depth_ladder.buy_depth_usdt)} / 卖 {fmtUsd(dossier.depth_ladder.sell_depth_usdt)}
                      </strong>
                    </span>
                    {dossier.open_gate
                      && !dossier.open_gate.blocked
                      && isFiniteNum(dossier.open_gate.buy_leg.headroom_pct)
                      && isFiniteNum(dossier.open_gate.sell_leg.headroom_pct) ? (
                      <span>
                        距交易所限价墙{" "}
                        <strong
                          style={{
                            color:
                              Math.min(
                                dossier.open_gate.buy_leg.headroom_pct,
                                dossier.open_gate.sell_leg.headroom_pct
                              ) < 2.0
                                ? "#f59e0b"
                                : "#10b981"
                          }}
                        >
                          买腿还有 {dossier.open_gate.buy_leg.headroom_pct.toFixed(1)}% / 卖腿还有{" "}
                          {dossier.open_gate.sell_leg.headroom_pct.toFixed(1)}%
                        </strong>
                      </span>
                    ) : null}
                  </div>

                  {dossier.open_gate ? (
                    <div
                      className={`triage-open-gate-strip${dossier.open_gate.blocked ? " is-blocked" : ""}`}
                      data-testid="triage-open-gate-strip"
                    >
                      <div className="triage-open-gate-head">
                        <span>距交易所限价墙 &amp; 开仓检查</span>
                        <Space size={4}>
                          {dossier.open_gate.status === "degraded" ? (
                            <Tooltip title={dossier.open_gate.error || "实时限价查询降级，当前按缓存规则估算"}>
                              <Tag color="orange">限价查询降级</Tag>
                            </Tooltip>
                          ) : null}
                          <Tag color={dossier.open_gate.blocked ? "red" : "green"}>
                            {dossier.open_gate.spot_exit_blocked
                              ? "现货平仓受限"
                              : dossier.open_gate.blocked
                                ? "存在禁开阻断"
                                : "双腿可开仓"}
                          </Tag>
                        </Space>
                      </div>
                      <div className="triage-open-gate-legs">
                        {(
                          [
                            { label: "买腿", leg: dossier.open_gate.buy_leg },
                            { label: "卖腿", leg: dossier.open_gate.sell_leg }
                          ] as const
                        ).map(({ label, leg }) => {
                          const meta = OPEN_GATE_STATE_META[leg.state] ?? OPEN_GATE_STATE_META.unknown;
                          return (
                            <div key={`${label}-${leg.exchange}-${leg.raw_symbol}`} className="triage-open-gate-leg">
                              <span>
                                <strong>{label}</strong> {leg.exchange}
                              </span>
                              <Tooltip title={leg.detail || leg.title}>
                                <Tag color={meta.color} style={{ marginInlineEnd: 0 }}>
                                  {meta.text}
                                </Tag>
                              </Tooltip>
                              {leg.state !== "available" && leg.title ? <span>{leg.title}</span> : null}
                              {isFiniteNum(leg.limit_price) ? (
                                <span className="triage-open-gate-meta">
                                  {isFiniteNum(leg.headroom_pct) ? (
                                    leg.headroom_pct >= 0 ? (
                                      <>
                                        距限价墙还有{" "}
                                        <strong style={{ color: leg.headroom_pct < 2.0 ? "#f59e0b" : "#10b981" }}>
                                          {leg.headroom_pct.toFixed(2)}%
                                        </strong>
                                      </>
                                    ) : (
                                      <>
                                        已触及限价墙{" "}
                                        <strong style={{ color: "#ef4444" }}>
                                          {fmtSignedPct(leg.headroom_pct, 2)}
                                        </strong>
                                      </>
                                    )
                                  ) : (
                                    "交易所限价"
                                  )}
                                  {" "}（限价 <strong>{fmtGatePrice(leg.limit_price)}</strong>）
                                </span>
                              ) : null}
                              {isFiniteNum(leg.oi_ratio_pct) ? (
                                <span className="triage-open-gate-meta">
                                  持仓上限已用 <strong>{leg.oi_ratio_pct.toFixed(1)}%</strong>
                                </span>
                              ) : null}
                              {leg.source ? (
                                <Tooltip title={leg.source}>
                                  <Tag style={{ marginInlineEnd: 0 }}>{leg.authoritative ? "实时查询" : "规则估算"}</Tag>
                                </Tooltip>
                              ) : null}
                            </div>
                          );
                        })}

                        {(
                          [
                            { key: "buy_exit", leg: dossier.open_gate.buy_exit_leg ?? null },
                            { key: "sell_exit", leg: dossier.open_gate.sell_exit_leg ?? null }
                          ] as const
                        )
                          .filter(
                            (item): item is { key: "buy_exit" | "sell_exit"; leg: NonNullable<typeof item.leg> } =>
                              item.leg !== null && (item.leg.market_type === "spot" || item.leg.state !== "available")
                          )
                          .map(({ key, leg }) => {
                            const meta = OPEN_GATE_STATE_META[leg.state] ?? OPEN_GATE_STATE_META.unknown;
                            const isSpot = leg.market_type === "spot";
                            const isSellExit = leg.side === "sell";
                            const rowLabel = isSpot
                              ? isSellExit
                                ? "平仓退路（现货卖出）"
                                : "平仓退路（现货买回）"
                              : isSellExit
                                ? "平仓退路（合约平多）"
                                : "平仓退路（合约平空）";
                            const limitLabel = isSellExit ? "最低卖价 sellLmt" : "最高买价 buyLmt";
                            const compliantUsdt = isFiniteNum(leg.compliant_depth_usdt) ? leg.compliant_depth_usdt : null;
                            const compliantQty = isFiniteNum(leg.compliant_base_qty) ? leg.compliant_base_qty : null;
                            const fmtBaseQty = (qty: number): string =>
                              qty >= 1000
                                ? Math.round(qty).toLocaleString("en-US")
                                : qty >= 10
                                  ? qty.toFixed(2)
                                  : qty.toFixed(4);
                            const blockedSpotBadgeText = isSpot && leg.state === "blocked"
                              ? isSellExit
                                ? `卖出受限 · 合规买量 ${compliantUsdt !== null && compliantUsdt <= 0 ? "0" : fmtUsd(compliantUsdt ?? 0)}`
                                : `买回受限 · 合规卖量 ${compliantUsdt !== null && compliantUsdt <= 0 ? "0" : fmtUsd(compliantUsdt ?? 0)}`
                              : meta.text;
                            const previewRows = Array.isArray(leg.levels_preview) ? leg.levels_preview.slice(0, 5) : [];
                            const showBookPreview =
                              previewRows.length > 0
                              && ((leg.blocked_levels_count ?? 0) > 0 || leg.state !== "available");
                            const firstBlockedIdx = previewRows.findIndex((lv) => !lv.compliant);
                            return (
                              <div
                                key={`${key}-${leg.exchange}-${leg.raw_symbol}`}
                                className={`triage-open-gate-exit-wrap${leg.state === "blocked" ? " is-blocked" : ""}`}
                                data-testid={`triage-exit-gate-${key}`}
                              >
                                <div className="triage-open-gate-leg">
                                  <span>
                                    <strong>{rowLabel}</strong> {leg.exchange}
                                  </span>
                                  <Tooltip title={leg.detail || leg.title}>
                                    <Tag color={leg.state === "blocked" ? "red" : meta.color} style={{ marginInlineEnd: 0 }}>
                                      {blockedSpotBadgeText}
                                    </Tag>
                                  </Tooltip>
                                  {isFiniteNum(leg.limit_price) ? (
                                    <span className="triage-open-gate-meta">
                                      {limitLabel} <strong>{fmtGatePrice(leg.limit_price)}</strong>
                                      {isFiniteNum(leg.headroom_pct) ? (
                                        <>
                                          {" · 余量 "}
                                          <strong
                                            style={{
                                              color:
                                                leg.headroom_pct <= 0
                                                  ? "#ef4444"
                                                  : leg.headroom_pct < 2.0
                                                    ? "#f59e0b"
                                                    : "#10b981"
                                            }}
                                          >
                                            {fmtSignedPct(leg.headroom_pct, 2)}
                                          </strong>
                                        </>
                                      ) : null}
                                    </span>
                                  ) : null}
                                  {compliantUsdt !== null ? (
                                    <span className="triage-open-gate-meta">
                                      {isSellExit ? "合规买量" : "合规卖量"}{" "}
                                      <strong style={{ color: compliantUsdt < 200 ? "#ef4444" : undefined }}>
                                        {compliantUsdt <= 0 ? "$0" : fmtUsd(compliantUsdt)}
                                      </strong>
                                      {compliantQty !== null ? `（${fmtBaseQty(compliantQty)} 币）` : ""}
                                    </span>
                                  ) : null}
                                  {leg.source ? (
                                    <Tooltip title={leg.source}>
                                      <Tag style={{ marginInlineEnd: 0 }}>{leg.authoritative ? "实时查询" : "规则估算"}</Tag>
                                    </Tooltip>
                                  ) : null}
                                </div>

                                {showBookPreview ? (
                                  <div className="triage-exit-book-box" data-testid={`triage-exit-book-${key}`}>
                                    <div className="triage-exit-book-head">
                                      <span>
                                        {isSellExit ? "现货买盘前 5 档（平仓卖出可吃深度）" : "现货卖盘前 5 档（平仓买回可吃深度）"}
                                      </span>
                                      {(leg.blocked_levels_count ?? 0) > 0 ? (
                                        <span className="triage-exit-book-warn">
                                          {leg.blocked_levels_count}/{leg.total_levels_count ?? previewRows.length} 档受限不可成交
                                        </span>
                                      ) : null}
                                    </div>
                                    <div className="triage-exit-book-rows">
                                      {previewRows.map((lv, idx) => (
                                        <div key={`${idx}-${lv.price}`}>
                                          {firstBlockedIdx === idx && isFiniteNum(leg.limit_price) ? (
                                            <div className="triage-exit-book-divider" data-testid="triage-exit-book-limit-line">
                                              <span>
                                                — {limitLabel} {fmtGatePrice(leg.limit_price)}（以下档位被交易所拒单）—
                                              </span>
                                            </div>
                                          ) : null}
                                          <div
                                            className={`triage-exit-book-row${lv.compliant ? " is-compliant" : " is-blocked"}`}
                                            data-compliant={lv.compliant ? "true" : "false"}
                                          >
                                            <span className="triage-exit-book-lvl">
                                              {isSellExit ? `买${idx + 1}` : `卖${idx + 1}`}
                                            </span>
                                            <span className="triage-exit-book-px">
                                              {lv.compliant ? fmtGatePrice(lv.price) : `× ${fmtGatePrice(lv.price)}`}
                                            </span>
                                            <span className="triage-exit-book-notional">{fmtUsd(lv.notional_usdt)}</span>
                                            <span className="triage-exit-book-tag">
                                              {lv.compliant ? "可成交" : "超限拒单"}
                                            </span>
                                          </div>
                                        </div>
                                      ))}
                                    </div>
                                  </div>
                                ) : null}
                              </div>
                            );
                          })}
                      </div>
                    </div>
                  ) : null}

                  <Table
                    size="small"
                    pagination={false}
                    rowKey="notional_usdt"
                    columns={depthColumns}
                    dataSource={dossier.depth_ladder.tiers}
                    locale={{ emptyText: "暂无深度分档数据" }}
                  />
                </Card>

                <Card
                  className="triage-block-card"
                  size="small"
                  title="事件防雷与交易所公告"
                  extra={
                    dossier.funding_and_events.event_intel.stale ? (
                      <Tag color="orange">
                        防雷源陈旧 ({Math.round(dossier.funding_and_events.event_intel.age_seconds ?? dossier.funding_and_events.event_intel.stale_age_seconds ?? 0)}s)
                      </Tag>
                    ) : dossier.funding_and_events.event_intel.available !== false && dossier.funding_and_events.event_intel.configured !== false ? (
                      <Tag color="green">
                        Event-Intel 正常 ({Math.round(dossier.funding_and_events.event_intel.age_seconds ?? dossier.funding_and_events.event_intel.stale_age_seconds ?? 0)}s)
                      </Tag>
                    ) : (
                      <Tag>Event-Intel 未连接</Tag>
                    )
                  }
                >
                  {dossier.regime_analysis ? (
                    <div className="triage-block-kpis">
                      <span>
                        近 60m 溢价变化{" "}
                        <strong>
                          {({
                            collapsing: "快速收窄",
                            surging: "初起放大",
                            sustained_extreme: "持续极端无变化",
                            normal: "走势平稳",
                            unknown: "样本累积中"
                          } as Record<string, string>)[dossier.regime_analysis.premium_trend]
                            || dossier.regime_analysis.premium_trend}
                        </strong>
                      </span>
                      {isFiniteNum(dossier.regime_analysis.spot_spread_pct) ? (
                        <span>
                          同期现货价差 <strong>{fmtSignedPct(dossier.regime_analysis.spot_spread_pct)}</strong>
                        </span>
                      ) : null}
                      {dossier.regime_analysis.buy_leg.reset_suspected || dossier.regime_analysis.sell_leg.reset_suspected ? (
                        <Tag color="orange" style={{ marginInlineEnd: 0 }}>刚过整点 · 费率防抖生效</Tag>
                      ) : null}
                    </div>
                  ) : null}

                  <div className="triage-event-section">
                    <Typography.Text strong style={{ fontSize: 12 }}>
                      72h 资费周期 / 限额 / 指数公告
                    </Typography.Text>
                    {(dossier.regime_analysis?.funding_rule_changes?.length ?? 0) > 0 || latestIndexChange ? (
                      <ul className="triage-news-list">
                        {latestIndexChange ? (
                          <li key="idx-chg">
                            <Tag color="orange">成分监测</Tag>
                            {latestIndexChange.exchange} 指数成分发生变动：{formatIndexChangeSummary(latestIndexChange)}
                          </li>
                        ) : null}
                        {(dossier.regime_analysis?.funding_rule_changes ?? []).map((rc, idx) => (
                          <li key={`rc-${idx}`}>
                            <Tag color={rc.on_route_leg ? "orange" : "default"}>{rc.exchange}</Tag>
                            {rc.title}
                          </li>
                        ))}
                      </ul>
                    ) : (
                      <Typography.Text type="secondary" style={{ fontSize: 12 }}>
                        近 72h 无资费周期、限额或指数成分变更公告。
                      </Typography.Text>
                    )}
                  </div>

                  <div className="triage-event-section is-bordered">
                    <Typography.Text strong style={{ fontSize: 12 }}>
                      Event-Intel 与 24h 交易所公告
                    </Typography.Text>
                    {dossier.funding_and_events.event_intel.active_events.length > 0 ||
                    dossier.funding_and_events.recent_announcements.length > 0 ? (
                      <ul className="triage-news-list">
                        {dossier.funding_and_events.event_intel.active_events.map((ev, idx) => (
                          <li key={`ev-${idx}`}>
                            <Tag color="orange">{String(ev.kind ?? "event")}</Tag>
                            {String(ev.title ?? ev.detail ?? JSON.stringify(ev))}
                          </li>
                        ))}
                        {dossier.funding_and_events.recent_announcements.map((a, idx) => (
                          <li key={`ann-${idx}`}>
                            <Tag>{a.exchange}</Tag>
                            {a.title}
                          </li>
                        ))}
                      </ul>
                    ) : (
                      <Typography.Text type="secondary" style={{ fontSize: 12 }}>
                        Event-Intel 无命中风险事件；近 24h 无下架或充提暂停公告。
                      </Typography.Text>
                    )}
                  </div>
                </Card>
              </div>

              {/* 区块 5：Astro 现存卡片态势 */}
              <div ref={existingCardsSectionRef}>
              <Card
                className="triage-block-card"
                size="small"
                title={
                  <Space size={8} wrap>
                    <span>Astro 现存卡片</span>
                    <Tag color={dossier.astro_context.status === "ok" ? "green" : "orange"}>
                      {dossier.astro_context.status === "ok" ? "在线" : "状态降级"}
                    </Tag>
                    {dossier.astro_context.web_control_switch ? (
                      <Tag color={dossier.astro_context.web_control_switch.effective ? "success" : "default"}>
                        {dossier.astro_context.web_control_switch.effective ? "原地可写" : "只读"}
                      </Tag>
                    ) : null}
                    {recommended?.disable_close ? (
                      <Tag color="orange">已禁清（占位值，不触发自动平仓）</Tag>
                    ) : null}
                  </Space>
                }
                extra={
                  <Space size={8}>
                    <Button size="small" type="link" style={{ padding: 0 }} onClick={() => openAstroCardsPage()}>
                      前往 Astro 卡片管理页
                    </Button>
                    <Typography.Text type="secondary" style={{ fontSize: 12 }}>
                      点击顶栏「{primaryCtaLabel}」自行定参
                    </Typography.Text>
                  </Space>
                }
              >
                {dossier.astro_context.status !== "ok" ? (
                  <Alert
                    type="warning"
                    showIcon
                    message={dossier.astro_context.error || "Astro 卡片列表查询降级（可先看研判数据，确认建卡前会自动重查）"}
                  />
                ) : null}

                {dossier.astro_context.same_symbol_cards.length === 0 ? (
                  <Typography.Text type="secondary" style={{ fontSize: 12 }}>
                    远端暂无同标的运行中或暂停卡片
                  </Typography.Text>
                ) : inlineWebCardsAvailable ? (
                  <AstroCardsTable
                    compact
                    cards={inlineWebCards}
                    switchStatus={dossier.astro_context.web_control_switch ?? null}
                    highlightCardId={lastConfirmedCardId}
                    fetchedAtMs={dossier.astro_context.fetched_at_ms}
                    writeDisabledReason={drawerOpen ? "建卡草案抽屉打开期间暂停现存卡写入，请先关闭抽屉" : null}
                    onEditCard={(card) => {
                      setInlineEditShowRefParams(false);
                      setInlineEditCard(card);
                    }}
                    onInspectCard={(card) => setInlineDetailCardId(card.id)}
                    onCardMutated={handleInlineCardMutated}
                    onModalActiveChange={setInlineToggleModalActive}
                  />
                ) : (
                  <Table
                    size="small"
                    pagination={false}
                    rowKey={(c) => String(c.id || `${c.name ?? ""}-${c.type ?? ""}-${c.buyEx ?? ""}-${c.sellEx ?? ""}`)}
                    columns={existingCardColumns}
                    dataSource={dossier.astro_context.same_symbol_cards}
                  />
                )}
              </Card>
              </div>
            </>
          )}
        </main>
        ) : null}
      </div>

      {queueOnlyMode ? (
        <QueueHoldingDock
          stealthMode={stealthMode}
          onOpenDestination={openFullTriageFromQueue}
        />
      ) : null}

      {!queueOnlyMode ? (
        <>
      <Drawer
        title="🎯 结构埋伏池（A+B 双剧本 · 默认零推送）"
        open={ambushDrawerOpen}
        width={780}
        rootClassName={[
          "triage-ambush-drawer-root",
          typeof document !== "undefined" &&
          (document.documentElement.classList.contains("taoli-theme-dark") ||
            document.body.classList.contains("taoli-theme-dark"))
            ? "taoli-theme-dark"
            : "",
          stealthMode ||
          (typeof document !== "undefined" &&
            (document.documentElement.classList.contains("app-shell-quiet") ||
              document.body.classList.contains("app-shell-quiet")))
            ? "app-shell-quiet"
            : ""
        ]
          .filter(Boolean)
          .join(" ")}
        onClose={() => setAmbushDrawerOpen(false)}
      >
        <TriageAmbushPanel
          active={ambushDrawerOpen}
          stealthMode={stealthMode}
          createStateByKey={quickCreateStateByKey}
          onInspectRoute={(route) => handleSnapshotJump(route, false)}
          onOpenChart={(route) => handleSnapshotJump(route, true)}
          onOpenDraft={(sel) => void handleAmbushOpenDraft(sel)}
          onBoardLoaded={(resp) => setAmbushSummaryCount(resp.summary.count)}
        />
      </Drawer>

      <Drawer
        title="待判信号快照回溯与通知验真"
        open={snapshotDrawerOpen}
        width={760}
        onClose={() => setSnapshotDrawerOpen(false)}
      >
        <TriageSnapshotReplayPanel
          active={snapshotDrawerOpen}
          stealthMode={stealthMode}
          createStateByKey={quickCreateStateByKey}
          onInspectRoute={(route) => handleSnapshotJump(route, false)}
          onOpenChart={(route) => handleSnapshotJump(route, true)}
          onQuickCreate={(route, occ) => handleSnapshotQuickCreate(route, occ)}
        />
      </Drawer>

      <Drawer
        title={`屏蔽与黑名单管理（共 ${mutes.length} 项）`}
        open={mutesDrawerOpen}
        width={480}
        onClose={() => setMutesDrawerOpen(false)}
      >
        <Space direction="vertical" size={12} style={{ width: "100%" }}>
          <Card size="small" title="按交易所快速永久拉黑（不中断行情采集；标的查询页默认隐藏，可勾临时查看）">
            <Space size={[6, 6]} wrap>
              {Array.from(
                new Set([
                  ...QUICK_MUTE_EXCHANGES,
                  ...(dossier
                    ? [
                        formatVenueKey(dossier.route.buy_exchange, dossier.route.buy_hl_dex, dossier.route.buy_raw_symbol),
                        formatVenueKey(dossier.route.sell_exchange, dossier.route.sell_hl_dex, dossier.route.sell_raw_symbol)
                      ].filter((vk) => vk.includes(":"))
                    : [])
                ])
              ).map((ex) => {
                const already = mutes.some(
                  (m) => isExchangeMuteItem(m) && (m.exchange || m.buy_exchange).toLowerCase() === ex
                );
                const isDefault = defaultExcludedExchanges.includes(ex);
                const exLabel = formatVenueShort(ex);
                return (
                  <Button
                    key={ex}
                    size="small"
                    danger={!already && !isDefault}
                    disabled={already || isDefault || muteLoading !== null || removingMuteKey !== null}
                    onClick={() => void handleMuteExchange(ex)}
                  >
                    {already ? `${exLabel} (已拉黑)` : isDefault ? `${exLabel} (默认排除)` : `+ 拉黑 ${exLabel}`}
                  </Button>
                );
              })}
            </Space>
            {defaultExcludedExchanges.length > 0 ? (
              <Typography.Text type="secondary" style={{ display: "block", marginTop: 6, fontSize: 12 }}>
                服务端默认排除：{defaultExcludedExchanges.join("、")}（通过环境变量控制）
              </Typography.Text>
            ) : null}
          </Card>

          <Card size="small" title="按标的定时静音 / 拉黑（整币全部路线）">
            <Space direction="vertical" size={8} style={{ width: "100%" }}>
              <Input
                size="small"
                aria-label="输入要整币静音或拉黑的标的"
                placeholder={dossier ? `标的，如 ${dossier.route.symbol}` : "标的，如 KORUUSDT"}
                value={quickSymMuteSymbol}
                disabled={muteLoading !== null || removingMuteKey !== null}
                onChange={(e) => setQuickSymMuteSymbol(e.target.value)}
              />
              <div className="triage-mute-chip-row">
                {(
                  [
                    { key: "24h", label: "24h" },
                    { key: "72h", label: "72h" },
                    { key: "custom", label: "自定义" },
                    { key: "permanent", label: "永久拉黑" }
                  ] as const
                ).map((opt) => (
                  <button
                    key={opt.key}
                    type="button"
                    className={`triage-mute-chip${quickSymMuteMode === opt.key ? " is-active" : ""}${opt.key === "permanent" ? " is-danger" : ""}`}
                    disabled={muteLoading !== null || removingMuteKey !== null}
                    onClick={() => setQuickSymMuteMode(opt.key)}
                  >
                    {opt.label}
                  </button>
                ))}
              </div>
              {quickSymMuteMode === "custom" ? (
                <Space direction="vertical" size={6} style={{ width: "100%" }}>
                  <div className="triage-mute-chip-row">
                    {CUSTOM_MUTE_DURATION_PRESETS.map((h) => (
                      <button
                        key={h}
                        type="button"
                        className={`triage-mute-chip${parseCustomMuteHours(quickSymMuteCustomHours) === h ? " is-active" : ""}`}
                        onClick={() => setQuickSymMuteCustomHours(String(h))}
                      >
                        {h === 168 ? "7天(168h)" : `${h}h`}
                      </button>
                    ))}
                  </div>
                  <Input
                    size="small"
                    inputMode="numeric"
                    aria-label="自定义整币静音小时数"
                    placeholder="手填小时数（1–8760）"
                    value={quickSymMuteCustomHours}
                    suffix="小时"
                    status={quickSymMuteCustomHours.trim() && parseCustomMuteHours(quickSymMuteCustomHours) === null ? "error" : undefined}
                    disabled={muteLoading !== null || removingMuteKey !== null}
                    onChange={(e) => setQuickSymMuteCustomHours(e.target.value)}
                  />
                </Space>
              ) : null}
              {(() => {
                const normSym = normalizeMuteSymbolClient(quickSymMuteSymbol);
                const isPerm = quickSymMuteMode === "permanent";
                const hoursVal =
                  quickSymMuteMode === "24h"
                    ? 24
                    : quickSymMuteMode === "72h"
                      ? 72
                      : quickSymMuteMode === "custom"
                        ? parseCustomMuteHours(quickSymMuteCustomHours)
                        : null;
                const canSubmit = Boolean(normSym && normSym !== "*") && (isPerm || hoursVal !== null);
                return (
                  <Button
                    size="small"
                    type={isPerm ? "default" : "primary"}
                    danger={isPerm}
                    block
                    loading={muteLoading === "whole_sym_quick"}
                    disabled={!canSubmit || muteLoading !== null || removingMuteKey !== null}
                    onClick={() => {
                      void handleMuteWholeSymbol(quickSymMuteSymbol, hoursVal, isPerm, {
                        loadingKey: "whole_sym_quick"
                      }).then((ok) => {
                        if (ok) setQuickSymMuteSymbol("");
                      });
                    }}
                  >
                    {isPerm
                      ? "+ 永久拉黑整币"
                      : hoursVal !== null
                        ? `+ 静音整币 ${hoursVal}h（不拦持仓告警）`
                        : "请输入 1–8760 小时"}
                  </Button>
                );
              })()}
            </Space>
          </Card>

          <Card size="small" title="按「交易所 + 标的」永久拉黑（仅屏蔽该所该币）">
            <Space.Compact style={{ width: "100%" }}>
              <Select
                size="small"
                style={{ width: 132 }}
                aria-label="选择要屏蔽的交易所"
                value={quickExSymExchange}
                disabled={muteLoading !== null || removingMuteKey !== null}
                onChange={(val) => setQuickExSymExchange(val)}
                options={Array.from(
                  new Set([
                    ...QUICK_MUTE_EXCHANGES,
                    ...(dossier
                      ? [
                          formatVenueKey(dossier.route.buy_exchange, dossier.route.buy_hl_dex, dossier.route.buy_raw_symbol),
                          formatVenueKey(dossier.route.sell_exchange, dossier.route.sell_hl_dex, dossier.route.sell_raw_symbol),
                          dossier.route.buy_exchange.toLowerCase(),
                          dossier.route.sell_exchange.toLowerCase()
                        ]
                      : []),
                    ...mutes
                      .map((m) => (isExchangeMuteItem(m) ? (m.exchange || m.buy_exchange || "").toLowerCase() : exchangeSymbolMuteVenue(m)))
                      .filter((v) => v.includes(":"))
                  ])
                ).map((ex) => ({ value: ex, label: formatVenueShort(ex) }))}
              />
              <Input
                size="small"
                aria-label="输入要屏蔽的标的"
                placeholder={dossier ? `标的，如 ${dossier.route.symbol}` : "标的，如 GIGADEVUSDT"}
                value={quickExSymSymbol}
                disabled={muteLoading !== null || removingMuteKey !== null}
                onChange={(e) => setQuickExSymSymbol(e.target.value)}
                onPressEnter={() => {
                  void handleMuteExchangeSymbol(quickExSymExchange, quickExSymSymbol, {
                    loadingKey: "perm_ex_sym_quick"
                  }).then((ok) => {
                    if (ok) setQuickExSymSymbol("");
                  });
                }}
              />
              <Button
                size="small"
                danger
                loading={muteLoading === "perm_ex_sym_quick"}
                disabled={
                  !normalizeMuteSymbolClient(quickExSymSymbol)
                  || normalizeMuteSymbolClient(quickExSymSymbol) === "*"
                  || muteLoading !== null
                  || removingMuteKey !== null
                }
                onClick={() => {
                  void handleMuteExchangeSymbol(quickExSymExchange, quickExSymSymbol, {
                    loadingKey: "perm_ex_sym_quick"
                  }).then((ok) => {
                    if (ok) setQuickExSymSymbol("");
                  });
                }}
              >
                + 拉黑所+币
              </Button>
            </Space.Compact>
          </Card>

          {mutes.length === 0 ? (
            <Empty
              image={Empty.PRESENTED_IMAGE_SIMPLE}
              description="暂无永久黑名单或临时静音项。在研判页点击「静音 / 拉黑」后会归集到这里，支持随时移除。"
            />
          ) : (
            <Space direction="vertical" size={10} style={{ width: "100%" }}>
              {mutes.map((item) => {
                const isEx = isExchangeMuteItem(item);
                const isExSym = isExchangeSymbolMuteItem(item);
                const exName = (item.exchange || item.buy_exchange || "").trim().toLowerCase();
                const exSymVenue = exchangeSymbolMuteVenue(item);
                const key = muteItemKey(item);
                const scopeLabel = isEx
                  ? `屏蔽 ${formatVenueShort(exName)} 全部信号`
                  : isExSym
                    ? `仅屏蔽 ${formatVenueShort(exSymVenue)}${
                        item.both_directions
                          ? "（双方向）"
                          : item.buy_exchange === "*"
                            ? "（仅卖方）"
                            : "（仅买方）"
                      }`
                    : item.scope === "symbol"
                      ? "整币全部路线"
                      : `${formatVenueShort(item.buy_exchange)} ${item.both_directions ? "↔" : "→"} ${formatVenueShort(item.sell_exchange)}${item.both_directions ? "（双向）" : "（单向）"}`;
                const badgeText = isEx
                  ? "交易所黑名单"
                  : isExSym
                    ? item.permanent
                      ? "所+币黑名单"
                      : "所+币静音"
                    : item.scope === "route"
                      ? item.permanent
                        ? item.both_directions
                          ? "永久黑名单"
                          : "单向黑名单"
                        : item.both_directions
                          ? "临时静音"
                          : "单向静音"
                      : item.permanent
                        ? "永久黑名单"
                        : "临时静音";
                return (
                  <Card key={key} size="small">
                    <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center", gap: 8 }}>
                      <Space direction="vertical" size={2}>
                        <Space size={6} wrap>
                          <strong>{isEx ? formatVenueShort(exName) : item.symbol}</strong>
                          <Tag color={item.permanent ? "red" : "orange"}>
                            {badgeText}
                          </Tag>
                          <Tag>{scopeLabel}</Tag>
                        </Space>
                        <Typography.Text type="secondary" style={{ fontSize: 12 }}>
                          {item.permanent
                            ? "长期屏蔽（不自动过期）"
                            : (() => {
                                const remain = formatMuteRemaining(item.until, queueNowMs);
                                const untilText = item.until ? new Date(item.until).toLocaleString() : "-";
                                return `到期：${untilText}${remain ? `（${remain}）` : ""}`;
                              })()}
                          {item.note ? ` · ${item.note}` : ""}
                        </Typography.Text>
                      </Space>
                      <Button
                        size="small"
                        danger
                        loading={removingMuteKey === key}
                        disabled={removingMuteKey !== null || muteLoading !== null}
                        onClick={() => void handleRemoveMute(item)}
                      >
                        移除
                      </Button>
                    </div>
                  </Card>
                );
              })}
            </Space>
          )}
        </Space>
      </Drawer>

      <ArbSentinelDrawer
        open={sentinelDrawerOpen}
        items={sentinels}
        maxSymbols={sentinelMaxSymbols}
        notifierReady={sentinelNotifierReady}
        currentSymbol={currentSentinelSymbol}
        busySymbol={sentinelBusySymbol}
        radar={sentinelRadar}
        radarBusy={sentinelRadarBusy}
        scopedLaunchSeq={sentinelScopedLaunchSeq}
        currentIndexConstituentsByExchange={currentIndexConstituentsByExchange}
        onClose={() => setSentinelDrawerOpen(false)}
        onUpsert={handleUpsertSentinel}
        onDelete={handleDeleteSentinel}
        onToggleRadar={handleToggleSentinelRadar}
        onChangeRadarP0Mode={handleChangeRadarP0Mode}
        onMuteRadarSymbol={handleMuteRadarSymbol}
        onRefresh={() => void loadSentinels()}
      />

      <AstroCardDetailDrawer
        open={inlineDetailCard !== null}
        card={inlineDetailCard}
        switchStatus={dossier?.astro_context.web_control_switch ?? null}
        writeDisabledReason={drawerOpen ? "建卡草案抽屉打开期间暂停现存卡写入，请先关闭抽屉" : null}
        onClose={() => setInlineDetailCardId(null)}
        onEdit={(card) => {
          setInlineDetailCardId(null);
          setInlineEditShowRefParams(false);
          setInlineEditCard(card);
        }}
        onCardSynced={(synced) => handleInlineCardMutated(synced)}
      />

      <AstroCardEditModal
        open={inlineEditCard !== null}
        card={inlineEditCard}
        liveCard={liveInlineEditCard}
        switchStatus={dossier?.astro_context.web_control_switch ?? null}
        referenceParams={inlineEditShowRefParams ? recommended : null}
        onCancel={() => {
          setInlineEditCard(null);
          setInlineEditShowRefParams(false);
        }}
        onCardSynced={(synced) => handleInlineCardMutated(synced, { previousCard: inlineEditCard ?? undefined })}
        onCommitted={(res: WebAstroCardCommitResponse) => {
          if (res.card) {
            handleInlineCardMutated(res.card, {
              previousCard: inlineEditCard ?? undefined,
              warning: res.warning,
            });
          }
          if (res.warning) {
            message.warning(res.warning, 6);
          } else {
            message.success("现存卡参数已原地更新生效");
          }
          setInlineEditCard(null);
          setInlineEditShowRefParams(false);
        }}
      />

      <TriageIndexImpactDrawer
        open={indexDrawerOpen}
        symbol={dossier?.route?.symbol || ""}
        buyExchange={dossier?.route?.buy_exchange || ""}
        sellExchange={dossier?.route?.sell_exchange || ""}
        data={indexLiveResp}
        loading={indexLiveLoading}
        error={indexLiveError}
        refreshCooldownSec={indexRefreshCooldownSec}
        fallbackSnapshots={indexSnapshots}
        onRefresh={() => void loadLiveIndexComponents({ refresh: true })}
        onClose={() => setIndexDrawerOpen(false)}
      />
        </>
      ) : null}

      <Modal
        open={customMuteTarget !== null}
        title={(() => {
          if (!customMuteTarget) return "定时静音";
          const symLabel = normalizeMuteSymbolClient(customMuteTarget.symbol) || customMuteTarget.symbol;
          if (customMuteTarget.buyVenue && customMuteTarget.sellVenue) {
            return `单向屏蔽交易对 · ${symLabel}（${formatVenueShort(customMuteTarget.buyVenue)} → ${formatVenueShort(customMuteTarget.sellVenue)}）`;
          }
          return `整币定时静音 · ${symLabel}`;
        })()}
        width={360}
        centered
        destroyOnClose
        okText={(() => {
          const h = parseCustomMuteHours(customMuteHoursInput);
          const isRoute = Boolean(customMuteTarget?.buyVenue && customMuteTarget?.sellVenue);
          return h !== null ? (isRoute ? `单向静音 ${h}h` : `静音整币 ${h}h`) : "确认静音";
        })()}
        cancelText="取消"
        okButtonProps={{
          disabled: parseCustomMuteHours(customMuteHoursInput) === null || muteLoading !== null,
          loading: muteLoading === "custom_sym_modal" || muteLoading === "custom_route_modal"
        }}
        onCancel={() => {
          if (muteLoading === "custom_sym_modal" || muteLoading === "custom_route_modal") return;
          setCustomMuteTarget(null);
        }}
        onOk={() => {
          if (!customMuteTarget) return;
          const h = parseCustomMuteHours(customMuteHoursInput);
          if (h === null) {
            message.error(`请输入 ${MIN_CUSTOM_MUTE_HOURS}–${MAX_CUSTOM_MUTE_HOURS} 之间的正整数小时`);
            return;
          }
          if (customMuteTarget.buyVenue && customMuteTarget.sellVenue) {
            void handleMuteSingleDirectionRoute(
              customMuteTarget.symbol,
              customMuteTarget.buyVenue,
              customMuteTarget.sellVenue,
              h,
              false,
              { loadingKey: "custom_route_modal" }
            ).then((ok) => {
              if (ok) setCustomMuteTarget(null);
            });
            return;
          }
          void handleMuteWholeSymbol(customMuteTarget.symbol, h, false, {
            loadingKey: "custom_sym_modal"
          }).then((ok) => {
            if (ok) setCustomMuteTarget(null);
          });
        }}
      >
        <Space direction="vertical" size={10} style={{ width: "100%" }}>
          <Typography.Text type="secondary" style={{ fontSize: 12 }}>
            {customMuteTarget?.buyVenue && customMuteTarget?.sellVenue
              ? `仅单向屏蔽「买 ${formatVenueShort(customMuteTarget.buyVenue)} → 卖 ${formatVenueShort(customMuteTarget.sellVenue)}」，保留反手方向与同币其他交易所组合，到期自动恢复。`
              : "覆盖该标的全部交易所路线，到期自动恢复推送；不影响已有持仓的爆仓与持仓保镖安全告警。"}
          </Typography.Text>
          <div className="triage-mute-chip-row">
            {CUSTOM_MUTE_DURATION_PRESETS.map((h) => (
              <button
                key={h}
                type="button"
                data-testid={`custom-mute-preset-${h}`}
                className={`triage-mute-chip${parseCustomMuteHours(customMuteHoursInput) === h ? " is-active" : ""}`}
                onClick={() => setCustomMuteHoursInput(String(h))}
              >
                {h === 168 ? "7天(168h)" : `${h}h`}
              </button>
            ))}
          </div>
          <Input
            data-testid="custom-mute-hours-input"
            inputMode="numeric"
            placeholder="手填正整数小时（1–8760）"
            suffix="小时"
            value={customMuteHoursInput}
            status={customMuteHoursInput.trim() && parseCustomMuteHours(customMuteHoursInput) === null ? "error" : undefined}
            onChange={(e) => setCustomMuteHoursInput(e.target.value)}
            onPressEnter={() => {
              if (!customMuteTarget) return;
              const h = parseCustomMuteHours(customMuteHoursInput);
              if (h === null) return;
              if (customMuteTarget.buyVenue && customMuteTarget.sellVenue) {
                void handleMuteSingleDirectionRoute(
                  customMuteTarget.symbol,
                  customMuteTarget.buyVenue,
                  customMuteTarget.sellVenue,
                  h,
                  false,
                  { loadingKey: "custom_route_modal" }
                ).then((ok) => {
                  if (ok) setCustomMuteTarget(null);
                });
                return;
              }
              void handleMuteWholeSymbol(customMuteTarget.symbol, h, false, {
                loadingKey: "custom_sym_modal"
              }).then((ok) => {
                if (ok) setCustomMuteTarget(null);
              });
            }}
          />
          {customMuteHoursInput.trim() && parseCustomMuteHours(customMuteHoursInput) === null ? (
            <Typography.Text type="danger" style={{ fontSize: 12 }}>
              请输入 {MIN_CUSTOM_MUTE_HOURS}–{MAX_CUSTOM_MUTE_HOURS} 之间的正整数小时
            </Typography.Text>
          ) : null}
        </Space>
      </Modal>

      <AstroDraftDrawer
        open={drawerOpen}
        compact={queueOnlyMode}
        dossier={quickDraftOpen ? quickDraftDossier : dossier}
        initialDraft={quickDraftOpen ? quickDraftInitialDraft : (hasPreloadedDraft ? selectedDraft : null)}
        initialBrakeReasons={quickDraftOpen ? quickDraftBrakeReasons : undefined}
        deadlineMs={quickDraftOpen ? null : (activeQuery?.deadline_ms ?? null)}
        presetOverride={quickDraftOpen ? draftPresetOverride : null}
        onClose={() => {
          setDrawerOpen(false);
          setQuickDraftOpen(false);
          setQuickDraftDossier(null);
          setQuickDraftInitialDraft(null);
          setQuickDraftBrakeReasons([]);
          setDraftPresetOverride(null);
        }}
        onConfirmed={(result: AstroDraftConfirmResponse) => {
          const cid = result.card_id ?? result.draft.expected_card_id ?? null;
          if (cid) setLastConfirmedCardId(cid);
          void loadSignals({ silent: true, forceDrafts: true });
          if (!queueOnlyMode && activeQuery) {
            void loadDossier(activeQuery, { forceRefresh: true });
          }
        }}
      />
    </div>
  );
}
