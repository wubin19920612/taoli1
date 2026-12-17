import {
  AudioMutedOutlined,
  CheckCircleOutlined,
  DownOutlined,
  ExclamationCircleOutlined,
  LineChartOutlined,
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
import type { ColumnsType } from "antd/es/table";
import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  getAstroDraft,
  getTriageDossier,
  listAstroDrafts,
  listTriageMutes,
  listTriageSignals,
  muteTriageRoute,
  removeTriageMute,
  type AstroDraftConfirmResponse,
  type AstroDraftRecord,
  type AstroExistingCardBrief,
  type EventIntelHealth,
  type TriageAltRoute,
  type TriageDepthTier,
  type TriageDossierQuery,
  type TriageDossierResponse,
  type TriageEquilibriumPreset,
  type TriageEquilibriumReverseTarget,
  type TriageMuteItem,
  type TriageOpenGateLeg,
  type TriageSignalItem,
  type VenueAnchorEntry
} from "../api/triage";
import {
  AstroDraftDrawer,
  buildDossierRouteIdentityKey,
  type AstroDraftPresetOverride
} from "../components/triage/AstroDraftDrawer";
import { TriageEquilibriumCard } from "../components/triage/TriageEquilibriumCard";
import { TriageSpreadChart } from "../components/triage/TriageSpreadChart";
import { marketTypeText } from "../constants/marketLabels";
import { startAdaptivePoll } from "../utils/pageVisibility";
import "./TriagePage.css";

type QueueTab = "actionable" | "watch" | "drafts";
type StrategyFilter = "ALL" | "SPREAD_REVERSION" | "FUNDING_CARRY" | "EVENT_DRIVEN";

const STRATEGY_LABEL: Record<string, string> = {
  SPREAD_REVERSION: "价差脉冲",
  FUNDING_CARRY: "资费套利",
  EVENT_DRIVEN: "事件驱动"
};

const STRATEGY_COLOR: Record<string, string> = {
  SPREAD_REVERSION: "orange",
  FUNDING_CARRY: "blue",
  EVENT_DRIVEN: "purple"
};

const OUTLIER_LEG_LABEL: Record<string, { text: string; color: string }> = {
  buy: { text: "买腿单边低估（可重点看）", color: "green" },
  sell: { text: "卖腿单边高估（可重点看）", color: "green" },
  both: { text: "双腿均偏离中位", color: "orange" },
  none: { text: "双腿贴近中位价", color: "default" },
  unknown: { text: "参考所不足", color: "default" }
};

const QUICK_MUTE_EXCHANGES = ["binance", "okx", "bybit", "bitget", "gate", "hyperliquid", "lighter"] as const;

function normalizeMuteSymbolClient(raw: string): string {
  return raw.trim().toUpperCase().replace(/[-_/]/g, "");
}

function isExchangeMuteItem(item: TriageMuteItem): boolean {
  return item.scope === "exchange" || (item.symbol === "*" && Boolean(item.exchange));
}

function isExchangeSymbolMuteItem(item: TriageMuteItem): boolean {
  if (isExchangeMuteItem(item)) return false;
  return item.scope === "exchange_symbol" || (item.buy_exchange === "*") !== (item.sell_exchange === "*");
}

function exchangeSymbolMuteVenue(item: TriageMuteItem): string {
  return (item.buy_exchange === "*" ? item.sell_exchange : item.buy_exchange).trim().toLowerCase();
}

function fmtSignedPct(v: number | null | undefined, digits = 2): string {
  if (typeof v !== "number" || !Number.isFinite(v)) return "—";
  return `${v >= 0 ? "+" : ""}${v.toFixed(digits)}%`;
}

function fmtUsd(v: number | null | undefined): string {
  if (typeof v !== "number" || !Number.isFinite(v)) return "—";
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
  if (typeof ms !== "number" || !Number.isFinite(ms)) return "—";
  if (ms < 1000) return `${Math.round(ms)}ms`;
  return `${(ms / 1000).toFixed(1)}s`;
}

function fmtGatePrice(v: number | null | undefined): string {
  if (typeof v !== "number" || !Number.isFinite(v)) return "—";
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

const OPEN_GATE_STATE_META: Record<TriageOpenGateLeg["state"], { text: string; color: string }> = {
  available: { text: "公开可开", color: "green" },
  tight: { text: "贴墙预警", color: "orange" },
  blocked: { text: "禁开阻断", color: "red" },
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
  if (signalId) return { signal_id: signalId, deadline_ms: deadlineMs };
  if (draftId) return { draft_id: draftId, deadline_ms: deadlineMs };
  if (symbol && buyEx && sellEx) {
    return {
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
      deadline_ms: deadlineMs
    };
  }
  return null;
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
    q.sell_hl_dex ?? ""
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
  if (health.stale || !health.available || health.writer_healthy === false) {
    const age = typeof health.age_seconds === "number" ? `${Math.round(health.age_seconds)}s` : "未知";
    return (
      <Tooltip title={health.error || "Event-Intel 防雷快照超时陈旧，派息敏感标的已自动降级 WATCH"}>
        <Tag color="orange" icon={<WarningOutlined />}>
          防雷源失联 {age}
        </Tag>
      </Tooltip>
    );
  }
  const age = typeof health.age_seconds === "number" ? `${Math.round(health.age_seconds)}s` : "实时";
  return (
    <Tag color="green" icon={<CheckCircleOutlined />}>
      Event-Intel 正常 ({age})
    </Tag>
  );
}

export function TriagePage() {
  const [queueTab, setQueueTab] = useState<QueueTab>("actionable");
  const [strategyFilter, setStrategyFilter] = useState<StrategyFilter>("ALL");
  const [searchKeyword, setSearchKeyword] = useState("");
  const [hours, setHours] = useState<number>(24);
  const [targetRr, setTargetRr] = useState<number>(2.0);
  const [dossierAutoRefresh, setDossierAutoRefresh] = useState<boolean>(false);
  const [presetOverride, setPresetOverride] = useState<AstroDraftPresetOverride | null>(null);
  const presetNonceRef = useRef(0);

  const [signalsLoading, setSignalsLoading] = useState(false);
  const [signalsError, setSignalsError] = useState<string | null>(null);
  const [intelHealth, setIntelHealth] = useState<EventIntelHealth | null>(null);
  const [actionable, setActionable] = useState<TriageSignalItem[]>([]);
  const [watchQueue, setWatchQueue] = useState<TriageSignalItem[]>([]);
  const [recentDrafts, setRecentDrafts] = useState<AstroDraftRecord[]>([]);

  const [activeQuery, setActiveQuery] = useState<TriageDossierQuery | null>(() => readTriageQueryFromUrl());
  const [dossier, setDossier] = useState<TriageDossierResponse | null>(null);
  const [dossierLoading, setDossierLoading] = useState(false);
  const [dossierError, setDossierError] = useState<string | null>(null);
  const [selectedDraft, setSelectedDraft] = useState<AstroDraftRecord | null>(null);

  const [drawerOpen, setDrawerOpen] = useState(false);
  const [mutes, setMutes] = useState<TriageMuteItem[]>([]);
  const [defaultExcludedExchanges, setDefaultExcludedExchanges] = useState<string[]>([]);
  const [mutesDrawerOpen, setMutesDrawerOpen] = useState(false);
  const [removingMuteKey, setRemovingMuteKey] = useState<string | null>(null);
  const [muteLoading, setMuteLoading] = useState<string | null>(null);
  const [quickExSymExchange, setQuickExSymExchange] = useState<string>("gate");
  const [quickExSymSymbol, setQuickExSymSymbol] = useState<string>("");
  const [lastConfirmedCardId, setLastConfirmedCardId] = useState<string | null>(null);
  const [queueNowMs, setQueueNowMs] = useState(() => Date.now());

  const signalsSeqRef = useRef(0);
  const signalsAbortRef = useRef<AbortController | null>(null);
  const dossierSeqRef = useRef(0);
  const dossierAbortRef = useRef<AbortController | null>(null);
  const dossierInFlightRef = useRef(false);
  const lastQueryIdRef = useRef<string>("");
  const activeQueryRef = useRef<TriageDossierQuery | null>(activeQuery);
  activeQueryRef.current = activeQuery;
  const muteOpBusyRef = useRef(false);

  const loadSignals = useCallback(async (opts: { silent?: boolean; skipMutes?: boolean } = {}) => {
    const seq = ++signalsSeqRef.current;
    signalsAbortRef.current?.abort();
    const controller = new AbortController();
    signalsAbortRef.current = controller;
    if (!opts.silent) setSignalsLoading(true);
    try {
      const [sigResp, draftsResp, mutesResp] = await Promise.all([
        listTriageSignals({ active_only: true, include_watch: true, limit: 60 }, controller.signal),
        listAstroDrafts(25, controller.signal).catch(() => [] as AstroDraftRecord[]),
        opts.skipMutes ? Promise.resolve(null) : listTriageMutes(controller.signal).catch(() => null)
      ]);
      if (seq !== signalsSeqRef.current) return;
      setIntelHealth(sigResp.event_intel_health);
      setActionable(sigResp.actionable);
      setWatchQueue(sigResp.watch);
      setRecentDrafts(draftsResp);
      if (mutesResp && Array.isArray(mutesResp.items)) {
        setMutes(mutesResp.items);
        if (Array.isArray(mutesResp.default_excluded_exchanges)) {
          setDefaultExcludedExchanges(mutesResp.default_excluded_exchanges);
        }
      }
      setQueueNowMs(Date.now());
      setSignalsError(null);

      // 首次打开且 URL 未指定标的时，自动选中队列首条高分信号避免空屏
      if (!activeQueryRef.current) {
        const first = sigResp.actionable[0] ?? sigResp.watch[0];
        if (first) {
          setActiveQuery({ signal_id: first.signal_id });
        }
      }
    } catch (err) {
      if (controller.signal.aborted || seq !== signalsSeqRef.current) return;
      setSignalsError(err instanceof Error ? err.message : String(err));
    } finally {
      if (seq === signalsSeqRef.current) setSignalsLoading(false);
    }
  }, []);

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
        setPresetOverride(null);
      }

      try {
        const targetHours = opts.hoursOverride ?? hours;
        const [dosResp, draftResp] = await Promise.all([
          getTriageDossier(
            { ...query, hours: targetHours, target_rr: targetRr, force_refresh: opts.forceRefresh },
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
    [hours, targetRr]
  );

  // 监听 URL 变化（PingDeck 深链 / 机会表跳转 / 浏览器前进后退）
  useEffect(() => {
    const syncFromUrl = () => {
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

  // 三档可见性自适应轮询左侧机会队列（hidden 零唤醒，blurred 20s，active 5s）
  useEffect(() => {
    void loadSignals();
    const stop = startAdaptivePoll(
      () => {
        void loadSignals({ silent: true });
      },
      { activeMs: 5_000, blurredMs: 20_000, refreshOnVisible: true }
    );
    return () => {
      stop();
      signalsAbortRef.current?.abort();
    };
  }, [loadSignals]);

  // 选中路由、时间窗或目标 R:R 变化时加载/投影研判单
  useEffect(() => {
    void loadDossier(activeQuery, { hoursOverride: hours });
    return () => {
      dossierInFlightRef.current = false;
      dossierAbortRef.current?.abort();
    };
  }, [activeQuery, hours, targetRr, loadDossier]);

  // 可选详情页 10s 自动刷新（默认关闭；页面隐藏零唤醒、失焦降频 30s；建卡/黑名单抽屉打开时自动暂停）
  useEffect(() => {
    if (!dossierAutoRefresh || !activeQuery || drawerOpen || mutesDrawerOpen) return;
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
  }, [dossierAutoRefresh, activeQuery, drawerOpen, mutesDrawerOpen, hours, loadDossier]);

  // P1-4：切换反手或同币横向 PK 路线时必须构造纯路由查询，显式清空 signal_id / draft_id / selectedDraft 防止被旧信号劫持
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
    setPresetOverride(null);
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

  const selectSignal = (sig: TriageSignalItem) => {
    const next: TriageDossierQuery = { signal_id: sig.signal_id };
    setActiveQuery(next);
    setSelectedDraft(null);
    const url = new URL("/", window.location.origin);
    url.searchParams.set("page", "triage");
    url.searchParams.set("signal_id", sig.signal_id);
    window.history.replaceState({}, "", `${url.pathname}${url.search}`);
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
      strategy_type: alt.strategy_type || sig.strategy_type
    };
    setActiveQuery(next);
    setSelectedDraft(null);
    const url = new URL("/", window.location.origin);
    url.searchParams.set("page", "triage");
    url.searchParams.set("symbol", next.symbol || sig.symbol);
    url.searchParams.set("pair_type", next.pair_type || sig.pair_type);
    url.searchParams.set("buy_exchange", next.buy_exchange || alt.buy_exchange);
    url.searchParams.set("buy_market_type", next.buy_market_type || "future");
    url.searchParams.set("sell_exchange", next.sell_exchange || alt.sell_exchange);
    url.searchParams.set("sell_market_type", next.sell_market_type || "future");
    if (next.buy_raw_symbol) url.searchParams.set("buy_raw_symbol", next.buy_raw_symbol);
    if (next.sell_raw_symbol) url.searchParams.set("sell_raw_symbol", next.sell_raw_symbol);
    if (next.buy_hl_dex) url.searchParams.set("buy_hl_dex", next.buy_hl_dex);
    if (next.sell_hl_dex) url.searchParams.set("sell_hl_dex", next.sell_hl_dex);
    if (next.strategy_type) url.searchParams.set("strategy_type", next.strategy_type);
    window.history.replaceState({}, "", `${url.pathname}${url.search}`);
  };

  const selectDraft = (draft: AstroDraftRecord) => {
    const next: TriageDossierQuery = { draft_id: draft.draft_id };
    setActiveQuery(next);
    setSelectedDraft(draft);
    const url = new URL("/", window.location.origin);
    url.searchParams.set("page", "triage");
    url.searchParams.set("draft_id", draft.draft_id);
    window.history.replaceState({}, "", `${url.pathname}${url.search}`);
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
    try {
      const res = await muteTriageRoute({
        symbol: snapshotRoute.symbol,
        buy_exchange: wholeSymbol ? "*" : snapshotRoute.buy_exchange,
        sell_exchange: wholeSymbol ? "*" : snapshotRoute.sell_exchange,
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
      }
      const label = wholeSymbol
        ? `已永久拉黑整币 ${res.symbol}`
        : isPerm
          ? `已永久拉黑 ${res.symbol}（${res.buy_exchange}↔${res.sell_exchange}）`
          : `已静音 ${res.symbol}（${durationHours}h）`;
      message.success(`${label}，同步撤旧 ${res.dismissed_signals} 条活跃信号`);
      void loadSignals({ silent: true, skipMutes: Array.isArray(res.items) });
      // 仅当用户未在等待期间切换标的时刷新当前研判单；并回退用完整路线参数避免 WATCH 信号被立即剔除后按旧 signal_id 查出 404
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
      }
      if (Array.isArray(res.default_excluded_exchanges)) {
        setDefaultExcludedExchanges(res.default_excluded_exchanges);
      }
      message.success(`已永久拉黑交易所 ${ex}，同步撤旧 ${res.dismissed_signals} 条活跃信号`);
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
      }
      if (Array.isArray(res.default_excluded_exchanges)) {
        setDefaultExcludedExchanges(res.default_excluded_exchanges);
      }
      message.success(`已永久拉黑 ${ex} 的 ${res.symbol}，同步撤旧 ${res.dismissed_signals} 条活跃信号`);
      void loadSignals({ silent: true, skipMutes: Array.isArray(res.items) });
      const hitsCurrent =
        snapshotRoute !== null &&
        normalizeMuteSymbolClient(snapshotRoute.symbol) === normalizeMuteSymbolClient(res.symbol) &&
        (snapshotRoute.buy_exchange.toLowerCase() === ex || snapshotRoute.sell_exchange.toLowerCase() === ex);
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
      message.success(
        `已移出屏蔽/黑名单：${
          isEx ? `交易所 ${exName}` : isExSym ? `${exSymVenue} · ${item.symbol}` : item.symbol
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

  const filteredSignals = useMemo(() => {
    const list = queueTab === "actionable" ? actionable : watchQueue;
    const kw = searchKeyword.trim().toUpperCase();
    return list.filter((item) => {
      if (strategyFilter !== "ALL" && item.strategy_type !== strategyFilter) return false;
      if (!kw) return true;
      return (
        item.symbol.toUpperCase().includes(kw)
        || item.route.buy_exchange.toUpperCase().includes(kw)
        || item.route.sell_exchange.toUpperCase().includes(kw)
      );
    });
  }, [queueTab, actionable, watchQueue, strategyFilter, searchKeyword]);

  const depthColumns: ColumnsType<TriageDepthTier> = [
    {
      title: "试算金额",
      dataIndex: "notional_usdt",
      key: "notional_usdt",
      render: (v: number) => <strong className="triage-mono">{v} U</strong>
    },
    {
      title: "可吃覆盖",
      key: "fill",
      render: (_, r) => (
        <Tag color={r.fully_filled ? "green" : "orange"}>
          {r.fully_filled ? "足量" : `${Math.round(Math.min(r.buy_filled_usdt, r.sell_filled_usdt))}U`}
        </Tag>
      )
    },
    {
      title: "VWAP 开仓",
      dataIndex: "executable_open_pct",
      key: "exec",
      align: "right",
      render: (v: number | null) => <span className="triage-mono">{fmtSignedPct(v)}</span>
    },
    {
      title: "滑点损耗",
      dataIndex: "slippage_loss_pct",
      key: "slip",
      align: "right",
      render: (v: number | null) => {
        if (typeof v !== "number" || !Number.isFinite(v)) return <span className="triage-mono">—</span>;
        const abs = Math.abs(v);
        return <span className="triage-mono">{abs < 0.005 ? "0.00%" : `-${abs.toFixed(2)}%`}</span>;
      }
    },
    {
      title: "费用 / 资费",
      key: "cost",
      align: "right",
      render: (_, r) => (
        <span className="triage-mono">
          -{r.cost_pct.toFixed(2)}% / {fmtSignedPct(r.funding_edge_pct)}
        </span>
      )
    },
    {
      title: "价差净边际 / 含资费",
      key: "net",
      align: "right",
      render: (_, r) => {
        const spreadNet = typeof r.spread_net_edge_pct === "number"
          ? r.spread_net_edge_pct
          : (typeof r.executable_open_pct === "number" ? r.executable_open_pct - r.cost_pct : null);
        const totalNet = r.net_edge_pct;
        return (
          <Space direction="vertical" size={0} align="end">
            <Typography.Text
              strong
              type={typeof spreadNet === "number" && spreadNet > 0 ? "success" : "danger"}
              className="triage-mono"
            >
              {fmtSignedPct(spreadNet)}
            </Typography.Text>
            {typeof totalNet === "number" && (spreadNet === null || Math.abs(totalNet - spreadNet) >= 0.005) ? (
              <Typography.Text
                type={totalNet <= 0 ? "danger" : "secondary"}
                style={{ fontSize: 11 }}
                className="triage-mono"
              >
                含息 {fmtSignedPct(totalNet)}
              </Typography.Text>
            ) : null}
          </Space>
        );
      }
    }
  ];

  const anchorColumns: ColumnsType<VenueAnchorEntry> = [
    {
      title: "交易所",
      key: "ex",
      render: (_, r) => (
        <Space size={4} wrap>
          <span>{r.exchange}</span>
          <Tag>{marketTypeText(r.exchange, r.market_type, r.raw_symbol)}</Tag>
          {r.dex ? <Tag color="cyan">{r.dex}</Tag> : null}
          {r.is_buy_leg ? <Tag color="green">买腿</Tag> : null}
          {r.is_sell_leg ? <Tag color="red">卖腿</Tag> : null}
          {r.excluded_from_anchor ? <Tag color="default">排除参考</Tag> : null}
        </Space>
      )
    },
    {
      title: "中间价",
      dataIndex: "mid",
      key: "mid",
      align: "right",
      render: (v: number) => <span className="triage-mono">{v.toPrecision(6)}</span>
    },
    {
      title: "偏离中位 (bp)",
      dataIndex: "dev_from_median_bps",
      key: "dev",
      align: "right",
      render: (v: number | undefined) => {
        if (typeof v !== "number") return "—";
        const tone = Math.abs(v) >= 15 ? (v > 0 ? "danger" : "success") : undefined;
        return (
          <Typography.Text strong={Math.abs(v) >= 15} type={tone} className="triage-mono">
            {`${v >= 0 ? "+" : ""}${v.toFixed(1)} bp`}
          </Typography.Text>
        );
      }
    },
    {
      title: "延迟",
      dataIndex: "age_ms",
      key: "age",
      align: "right",
      render: (v: number) => <span className="triage-mono">{fmtAgeMs(v)}</span>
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
    || (!hasPreloadedDraft
      && (conflictAction === "BLOCKED_ACTIVE_OR_HOLDING" || !recommended?.can_create_paused))
  );
  const primaryCtaLabel = selectedDraft?.source === "event_intel_hmac"
    ? "审阅静态暂停卡草案"
    : hasPreloadedDraft
      ? "查看/确认选中草案"
      : conflictAction === "UPDATE_PAUSED_EMPTY"
        ? "预览原地更新暂停卡"
        : "预览并建暂停卡";

  const outlierMeta = dossier
    ? OUTLIER_LEG_LABEL[dossier.venue_anchor.outlier_leg] ?? { text: dossier.venue_anchor.outlier_leg, color: "default" }
    : null;

  return (
    <div className="page triage-page">
      <header className="triage-topbar">
        <div className="triage-topbar-left">
          <Typography.Title level={4} style={{ margin: 0 }}>
            <RadarChartOutlined style={{ marginRight: 8 }} />
            半自动套利 · 一屏研判台
          </Typography.Title>
          {renderEventIntelHealthTag(intelHealth)}
          <Tag color="blue">执行端：Astro 安全暂停卡（不自动开仓）</Tag>
        </div>
        <div className="triage-topbar-right">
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
          {dossier ? (
            <>
              <Tooltip title="开启后每 10 秒静默刷新当前研判盘口与平衡点（打开建卡抽屉或切到后台时自动暂停）">
                <Space size={6} align="center" style={{ padding: "0 4px" }}>
                  <Switch
                    size="small"
                    aria-label="详情自动刷新10s"
                    checked={dossierAutoRefresh}
                    onChange={setDossierAutoRefresh}
                  />
                  <Typography.Text style={{ fontSize: 12 }}>
                    自动刷新 10s{dossierAutoRefresh && (drawerOpen || mutesDrawerOpen) ? "（暂停）" : ""}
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

      {signalsError ? <Alert type="warning" showIcon message={`信号队列刷新异常：${signalsError}`} /> : null}

      <div className="triage-layout">
        {/* 左侧：活跃机会队列 / 观察池 / 近期草案 */}
        <Card className="triage-queue-card" size="small" title="机会与草案队列">
          <Segmented
            block
            value={queueTab}
            onChange={(v) => setQueueTab(v as QueueTab)}
            options={[
              {
                label: (
                  <Space size={4}>
                    <span>待判</span>
                    <Badge count={actionable.length} size="small" color="#10b981" showZero />
                  </Space>
                ),
                value: "actionable"
              },
              {
                label: (
                  <Space size={4}>
                    <span>观察</span>
                    <Badge count={watchQueue.length} size="small" color="#f59e0b" showZero />
                  </Space>
                ),
                value: "watch"
              },
              {
                label: (
                  <Space size={4}>
                    <span>草案</span>
                    <Badge count={recentDrafts.length} size="small" color="#3b82f6" showZero />
                  </Space>
                ),
                value: "drafts"
              }
            ]}
          />

          {queueTab !== "drafts" ? (
            <Space.Compact style={{ width: "100%" }}>
              <Input
                allowClear
                size="small"
                placeholder="搜币种 / 交易所"
                value={searchKeyword}
                onChange={(e) => setSearchKeyword(e.target.value)}
              />
              <Select
                size="small"
                style={{ width: 118 }}
                value={strategyFilter}
                onChange={(v) => setStrategyFilter(v as StrategyFilter)}
                options={[
                  { label: "全部策略", value: "ALL" },
                  { label: "价差脉冲", value: "SPREAD_REVERSION" },
                  { label: "资费套利", value: "FUNDING_CARRY" },
                  { label: "事件驱动", value: "EVENT_DRIVEN" }
                ]}
              />
            </Space.Compact>
          ) : null}

          <div className="triage-queue-list">
            {queueTab === "drafts" ? (
              recentDrafts.length === 0 ? (
                <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description="暂无近期 Astro 暂停卡草案" />
              ) : (
                recentDrafts.map((d) => {
                  const selected = activeQuery?.draft_id === d.draft_id;
                  return (
                    <button
                      key={d.draft_id}
                      type="button"
                      className={`triage-signal-item${selected ? " is-selected" : ""}`}
                      onClick={() => selectDraft(d)}
                    >
                      <div className="triage-signal-head">
                        <Space size={4}>
                          <strong>{d.pair_name}</strong>
                          <Tag>{d.pair_type}</Tag>
                        </Space>
                        <Tag color={d.status === "confirmed" ? "green" : d.status === "unknown" ? "red" : "blue"}>
                          {d.status}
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
                    </button>
                  );
                })
              )
            ) : filteredSignals.length === 0 ? (
              <Empty
                image={Empty.PRESENTED_IMAGE_SIMPLE}
                description={
                  queueTab === "actionable"
                    ? "当前暂无高信噪比待判机会（可从「实时机会」或「资费套利」一键点进研判）"
                    : "观察队列为空"
                }
              />
            ) : (
              filteredSignals.map((sig) => {
                const selected = activeQuery?.signal_id === sig.signal_id;
                const execOpen = readNumMetric(sig.metrics, "executable_open_pct") ?? readNumMetric(sig.metrics, "open_spread_pct");
                const netEdge = readNumMetric(sig.metrics, "conservative_net_edge_pct") ?? readNumMetric(sig.metrics, "net_edge_pct");
                const capUsdt = readNumMetric(sig.metrics, "max_positive_edge_usdt") ?? readNumMetric(sig.metrics, "depth_usdt");
                const volUsdt = readNumMetric(sig.metrics, "volume_24h_usdt");
                const altRoutes = readAltRoutes(sig.metrics);
                const remainSec = sig.expires_at_ms > 0 ? Math.max(0, Math.ceil((sig.expires_at_ms - queueNowMs) / 1000)) : null;
                const delistFlag = sig.red_flags.find((f) => f.code === "DELISTING_ANNOUNCED");
                const hasHard = sig.red_flags.some((f) => f.severity === "hard");
                return (
                  <div key={sig.signal_id} className="triage-signal-card-wrap">
                    <button
                      type="button"
                      className={`triage-signal-item${selected ? " is-selected" : ""}`}
                      onClick={() => selectSignal(sig)}
                    >
                      <div className="triage-signal-head">
                        <Space size={4} wrap>
                          <strong>{sig.symbol}</strong>
                          {delistFlag ? <Tag color="red">下架币</Tag> : null}
                          <Tag color={STRATEGY_COLOR[sig.strategy_type] || "default"}>
                            {STRATEGY_LABEL[sig.strategy_type] || sig.strategy_type}
                          </Tag>
                        </Space>
                        <Space size={4}>
                          {remainSec !== null ? (
                            <Typography.Text
                              type={remainSec <= 30 ? "danger" : "secondary"}
                              style={{ fontSize: 11 }}
                              className="triage-mono"
                            >
                              {remainSec > 0 ? `${remainSec}s` : "到期"}
                            </Typography.Text>
                          ) : null}
                          <Tag>{sig.score.toFixed(0)}分</Tag>
                        </Space>
                      </div>
                      <div className="triage-signal-route">
                        买 {sig.route.buy_exchange}({sig.route.buy_market_type}) → 卖 {sig.route.sell_exchange}({sig.route.sell_market_type})
                      </div>
                      {delistFlag ? (
                        <Tooltip title={delistFlag.detail}>
                          <div
                            style={{
                              color: "#dc2626",
                              fontSize: 12,
                              fontWeight: 600,
                              lineHeight: 1.35,
                              marginBottom: 4
                            }}
                          >
                            ⚠️ {delistFlag.title}
                          </div>
                        </Tooltip>
                      ) : null}
                      <div className="triage-signal-metrics">
                        <span>开 <strong>{fmtSignedPct(execOpen)}</strong></span>
                        <span>
                          净 <strong style={{ color: (netEdge ?? 0) > 0 ? "#10b981" : "#ef4444" }}>{fmtSignedPct(netEdge)}</strong>
                        </span>
                        {capUsdt !== null ? <span>容 <strong>{fmtUsd(capUsdt)}</strong></span> : null}
                        {hasHard ? <Tag color="red">红灯</Tag> : null}
                      </div>
                      {(volUsdt !== null || altRoutes.length > 0) ? (
                        <div className="triage-signal-foot">
                          <Typography.Text type="secondary" style={{ fontSize: 11 }} className="triage-mono">
                            {volUsdt !== null ? `24h ${fmtUsd(volUsdt)}` : ""}
                          </Typography.Text>
                          {altRoutes.length > 0 ? (
                            <Tag color="geekblue" style={{ marginInlineEnd: 0, fontSize: 11 }}>
                              +{altRoutes.length} 备选路线
                            </Tag>
                          ) : null}
                        </div>
                      ) : null}
                    </button>
                    {altRoutes.length > 0 ? (
                      <div className="triage-alt-routes-row">
                        {altRoutes.map((alt, idx) => (
                          <Button
                            key={`${sig.signal_id}-alt-${idx}`}
                            size="small"
                            type="dashed"
                            onClick={() => selectAltRoute(sig, alt)}
                          >
                            切至 {alt.buy_exchange}→{alt.sell_exchange} ({fmtSignedPct(alt.net_edge_pct)})
                          </Button>
                        ))}
                      </div>
                    ) : null}
                  </div>
                );
              })
            )}
          </div>
        </Card>

        {/* 右侧：6 区块一屏研判工作区 */}
        <main className="triage-dossier-col">
          {dossierError ? (
            <Alert type="error" showIcon message="加载研判单失败" description={dossierError} />
          ) : null}

          {!dossier && dossierLoading ? (
            <Card>
              <div style={{ padding: 48, textAlign: "center", display: "grid", gap: 12, justifyItems: "center" }}>
                <Spin />
                <Typography.Text type="secondary">
                  正在并发聚合盘口深度、跨所锚定价、24h 基线、Event-Intel 与 Astro 现存卡...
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
              {/* 区块 1：红绿灯结论与 15 秒快捷处置栏 */}
              <section className={`triage-verdict-banner level-${dossier.verdict.level}`}>
                <div className="triage-verdict-top">
                  <Space direction="vertical" size={4}>
                    <Space wrap size={6}>
                      <Tag
                        color={
                          dossier.verdict.level === "GREEN_FOCUS"
                            ? "green"
                            : dossier.verdict.level === "AMBER_CAUTION"
                              ? "orange"
                              : "red"
                        }
                        icon={
                          dossier.verdict.level === "GREEN_FOCUS"
                            ? <CheckCircleOutlined />
                            : dossier.verdict.level === "AMBER_CAUTION"
                              ? <WarningOutlined />
                              : <StopOutlined />
                        }
                      >
                        {dossier.verdict.label}
                      </Tag>
                      <Typography.Title level={4} style={{ margin: 0 }}>
                        {dossier.route.symbol}
                      </Typography.Title>
                      <Tag>{dossier.route.pair_type}</Tag>
                      <Tag color={STRATEGY_COLOR[dossier.verdict.strategy_type] || "default"}>
                        {STRATEGY_LABEL[dossier.verdict.strategy_type] || dossier.verdict.strategy_type}
                      </Tag>
                      {dossier.verdict.muted ? <Tag color="default">路线已静音</Tag> : null}
                      {dossier.quote_age_ms !== null ? (
                        <Tag color={dossier.quote_age_ms > 10_000 ? "orange" : "default"}>
                          行情延迟 {fmtAgeMs(dossier.quote_age_ms)}
                        </Tag>
                      ) : null}
                    </Space>
                    <Typography.Text type="secondary">
                      买 {dossier.route.buy_exchange}（{marketTypeText(dossier.route.buy_exchange, dossier.route.buy_market_type, dossier.route.buy_raw_symbol)}
                      {dossier.route.buy_hl_dex ? ` · ${dossier.route.buy_hl_dex}` : ""}）
                      {dossier.route.buy_ask ? ` @ ${dossier.route.buy_ask}` : ""}
                      {"  →  "}
                      卖 {dossier.route.sell_exchange}（{marketTypeText(dossier.route.sell_exchange, dossier.route.sell_market_type, dossier.route.sell_raw_symbol)}
                      {dossier.route.sell_hl_dex ? ` · ${dossier.route.sell_hl_dex}` : ""}）
                      {dossier.route.sell_bid ? ` @ ${dossier.route.sell_bid}` : ""}
                    </Typography.Text>
                  </Space>

                  <Space wrap>
                    <Button
                      type="primary"
                      icon={<SafetyCertificateOutlined />}
                      disabled={primaryCtaDisabled}
                      onClick={() => {
                        setPresetOverride(null);
                        setDrawerOpen(true);
                      }}
                    >
                      {primaryCtaLabel}
                    </Button>
                    <Button
                      icon={<AudioMutedOutlined />}
                      loading={muteLoading === "2h"}
                      disabled={dossierLoading || muteLoading !== null || removingMuteKey !== null}
                      onClick={() => void handleMute("2h")}
                    >
                      静音 2h
                    </Button>
                    <Button
                      loading={muteLoading === "24h"}
                      disabled={dossierLoading || muteLoading !== null || removingMuteKey !== null}
                      onClick={() => void handleMute("24h")}
                    >
                      静音 24h
                    </Button>
                    <Button
                      danger
                      icon={<StopOutlined />}
                      loading={muteLoading === "perm_route"}
                      disabled={dossierLoading || muteLoading !== null || removingMuteKey !== null}
                      onClick={() => void handleMute("perm_route")}
                    >
                      永久拉黑路线
                    </Button>
                    <Button
                      danger
                      loading={muteLoading === "perm_symbol"}
                      disabled={dossierLoading || muteLoading !== null || removingMuteKey !== null}
                      onClick={() => void handleMute("perm_symbol")}
                    >
                      拉黑整币
                    </Button>
                    {(() => {
                      const normSym = normalizeMuteSymbolClient(dossier.route.symbol);
                      const mutedExSet = new Set(
                        mutes
                          .filter((m) => isExchangeMuteItem(m))
                          .map((m) => (m.exchange || m.buy_exchange || "").toLowerCase())
                      );
                      const mutedExSymSet = new Set(
                        mutes
                          .filter(
                            (m) =>
                              isExchangeSymbolMuteItem(m)
                              && m.permanent
                              && m.both_directions
                              && normalizeMuteSymbolClient(m.symbol) === normSym
                          )
                          .map((m) => exchangeSymbolMuteVenue(m))
                      );
                      const buyEx = dossier.route.buy_exchange.toLowerCase();
                      const sellEx = dossier.route.sell_exchange.toLowerCase();
                      const buyExBlocked = mutedExSet.has(buyEx) || defaultExcludedExchanges.includes(buyEx);
                      const sellExBlocked = mutedExSet.has(sellEx) || defaultExcludedExchanges.includes(sellEx);
                      const buyExSymBlocked = buyExBlocked || mutedExSymSet.has(buyEx);
                      const sellExSymBlocked = sellExBlocked || mutedExSymSet.has(sellEx);
                      const wholeExMenuItems = [
                        {
                          key: `ex:${buyEx}`,
                          label: buyExBlocked
                            ? `${dossier.route.buy_exchange} 整所已屏蔽`
                            : `拉黑整个 ${dossier.route.buy_exchange}（全部标的）`,
                          danger: !buyExBlocked,
                          disabled: buyExBlocked,
                          onClick: () => void handleMuteExchange(dossier.route.buy_exchange)
                        },
                        ...(sellEx !== buyEx
                          ? [
                              {
                                key: `ex:${sellEx}`,
                                label: sellExBlocked
                                  ? `${dossier.route.sell_exchange} 整所已屏蔽`
                                  : `拉黑整个 ${dossier.route.sell_exchange}（全部标的）`,
                                danger: !sellExBlocked,
                                disabled: sellExBlocked,
                                onClick: () => void handleMuteExchange(dossier.route.sell_exchange)
                              }
                            ]
                          : [])
                      ];
                      return (
                        <>
                          <Button
                            danger={!buyExSymBlocked}
                            loading={muteLoading === `perm_ex_sym:${buyEx}`}
                            disabled={buyExSymBlocked || dossierLoading || muteLoading !== null || removingMuteKey !== null}
                            onClick={() => void handleMuteExchangeSymbol(dossier.route.buy_exchange, dossier.route.symbol)}
                          >
                            {buyExSymBlocked
                              ? `${dossier.route.buy_exchange}·本币已屏蔽`
                              : `仅拉黑 ${dossier.route.buy_exchange} 本币`}
                          </Button>
                          {sellEx !== buyEx ? (
                            <Button
                              danger={!sellExSymBlocked}
                              loading={muteLoading === `perm_ex_sym:${sellEx}`}
                              disabled={sellExSymBlocked || dossierLoading || muteLoading !== null || removingMuteKey !== null}
                              onClick={() => void handleMuteExchangeSymbol(dossier.route.sell_exchange, dossier.route.symbol)}
                            >
                              {sellExSymBlocked
                                ? `${dossier.route.sell_exchange}·本币已屏蔽`
                                : `仅拉黑 ${dossier.route.sell_exchange} 本币`}
                            </Button>
                          ) : null}
                          <Dropdown
                            trigger={["click"]}
                            menu={{ items: wholeExMenuItems }}
                            disabled={dossierLoading || muteLoading !== null || removingMuteKey !== null}
                          >
                            <Button
                              danger={!(buyExBlocked && sellExBlocked)}
                              loading={muteLoading === `perm_ex:${buyEx}` || muteLoading === `perm_ex:${sellEx}`}
                              disabled={dossierLoading || muteLoading !== null || removingMuteKey !== null}
                            >
                              拉黑整所 <DownOutlined />
                            </Button>
                          </Dropdown>
                        </>
                      );
                    })()}
                    <Button
                      icon={<LineChartOutlined />}
                      onClick={() => openPairMonitorFromDossier(dossier)}
                    >
                      价差曲线
                    </Button>
                  </Space>
                </div>

                <div className="triage-verdict-kpis">
                  <span>名义开仓 <strong>{fmtSignedPct(dossier.route.open_spread_pct)}</strong></span>
                  <span>扣费开仓 <strong>{fmtSignedPct(dossier.route.fee_adjusted_open_pct)}</strong></span>
                  <Tooltip title="平仓价差线：正值代表当前两所盘口仍拉开的价差，回落至 ≤0% 平仓才获利">
                    <span>当前平仓线 <strong>{fmtSignedPct(dossier.route.close_spread_pct)}</strong></span>
                  </Tooltip>
                  <span>
                    正边际容量 <strong>{fmtUsd(dossier.depth_ladder.max_positive_edge_usdt)}</strong>
                  </span>
                  {dossier.astro_context.conflict_preview ? (
                    <Tag
                      color={
                        conflictAction === "BLOCKED_ACTIVE_OR_HOLDING"
                          ? "red"
                          : conflictAction === "UPDATE_PAUSED_EMPTY"
                            ? "geekblue"
                            : "green"
                      }
                    >
                      Astro：{dossier.astro_context.conflict_preview.reason}
                    </Tag>
                  ) : null}
                </div>

                {dossier.regime_analysis ? (
                  <Alert
                    type={
                      dossier.regime_analysis.code === "PRICED_IN_FUNDING_TRAP"
                        ? "error"
                        : dossier.regime_analysis.code === "PREMIUM_COLLAPSE_LAG" || dossier.regime_analysis.code === "PURE_SPREAD_IMPULSE"
                          ? "success"
                          : dossier.regime_analysis.code === "PREMIUM_SURGE_LAG"
                            ? "info"
                            : "warning"
                    }
                    showIcon
                    style={{ marginTop: 8 }}
                    message={
                      <Space size={6} wrap>
                        <Tag
                          color={
                            dossier.regime_analysis.code === "PRICED_IN_FUNDING_TRAP"
                              ? "red"
                              : dossier.regime_analysis.code === "PREMIUM_COLLAPSE_LAG" || dossier.regime_analysis.code === "PURE_SPREAD_IMPULSE"
                                ? "green"
                                : dossier.regime_analysis.code === "PREMIUM_SURGE_LAG"
                                  ? "blue"
                                  : "orange"
                          }
                        >
                          结构判定：{dossier.regime_analysis.label}
                        </Tag>
                        <span>{dossier.regime_analysis.headline}</span>
                      </Space>
                    }
                  />
                ) : null}

                {(() => {
                  const delistAlert = [...dossier.verdict.hard_flags, ...dossier.verdict.soft_warnings].find(
                    (f) => f.code === "DELISTING_ANNOUNCED"
                  );
                  return delistAlert ? (
                    <Alert
                      type="error"
                      showIcon
                      style={{ marginTop: 8 }}
                      message={`⚠️ ${delistAlert.title}`}
                      description={delistAlert.detail}
                    />
                  ) : null;
                })()}

                {dossier.verdict.hard_flags.length > 0 || dossier.verdict.soft_warnings.length > 0 ? (
                  <div className="triage-flags-row">
                    {dossier.verdict.hard_flags.map((flag, i) => (
                      <Tooltip key={`h-${i}`} title={flag.detail}>
                        <Tag color="red" icon={<ExclamationCircleOutlined />}>
                          硬红灯：{flag.title}
                        </Tag>
                      </Tooltip>
                    ))}
                    {dossier.verdict.soft_warnings.map((flag, i) => (
                      <Tooltip key={`w-${i}`} title={flag.detail}>
                        <Tag
                          color={flag.code === "DELISTING_ANNOUNCED" ? "red" : "orange"}
                          icon={<WarningOutlined />}
                        >
                          {flag.code === "DELISTING_ANNOUNCED" ? `下架提醒：${flag.title}` : `提醒：${flag.title}`}
                        </Tag>
                      </Tooltip>
                    ))}
                  </div>
                ) : null}
              </section>

              {dossier.funding_and_events.event_intel.stale ? (
                <Alert
                  type="warning"
                  showIcon
                  message={`Event-Intel 事件防雷源失联（${Math.round(dossier.funding_and_events.event_intel.age_seconds ?? 0)}s），请人工复核近期派息、充提与护栏状态`}
                />
              ) : null}

              {/* 平衡点与盈亏比（R:R）自动评价区块 */}
              <TriageEquilibriumCard
                analysis={dossier.equilibrium_analysis}
                targetRr={targetRr}
                loading={dossierLoading}
                onChangeTargetRr={(rr) => {
                  setPresetOverride(null);
                  setTargetRr(rr);
                }}
                onApplyPreset={(preset: TriageEquilibriumPreset) => {
                  if (!preset.allow_one_click) return;
                  if (hasPreloadedDraft) {
                    message.warning("当前已预载指定草案，为防重复建卡已禁止预设覆写，请先查看当前草案或切换普通路线");
                    return;
                  }
                  const identity = buildDossierRouteIdentityKey(dossier, null);
                  presetNonceRef.current += 1;
                  setPresetOverride({
                    nonce: presetNonceRef.current,
                    routeIdentityKey: identity,
                    presetKey: preset.key,
                    label: preset.label,
                    targetRr: preset.target_rr,
                    evidenceTsMs: dossier.generated_at_ms,
                    open_spread_pct: preset.open_spread_pct,
                    close_spread_pct: preset.close_spread_pct,
                    disable_close: preset.disable_close,
                    strategy_intent: preset.strategy_intent,
                    requires_manual_close_ack: preset.requires_manual_close_ack,
                    manual_close_deadline_text: preset.manual_close_deadline_text
                  });
                  setDrawerOpen(true);
                }}
                onSwitchRoute={selectPureRoute}
              />

              <div className="triage-grid-2">
                {/* 区块 2：多档真实盘口深度阶梯 */}
                <Card
                  className="triage-block-card"
                  size="small"
                  title="盘口多档 VWAP 深度阶梯"
                  extra={
                    <Tag color={dossier.depth_ladder.status === "ok" ? "green" : "orange"}>
                      {dossier.depth_ladder.status === "ok" ? "实时 depth20" : "盘口降级"}
                    </Tag>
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
                    {typeof dossier.depth_ladder.top_open_pct === "number" ? (
                      <span>实时顶档开仓 <strong>{fmtSignedPct(dossier.depth_ladder.top_open_pct)}</strong></span>
                    ) : null}
                    {dossier.depth_ladder.funding_label ? (
                      <span>资费口径 <strong>{dossier.depth_ladder.funding_label}</strong></span>
                    ) : null}
                    <span>买腿深度 <strong>{fmtUsd(dossier.depth_ladder.buy_depth_usdt)}</strong></span>
                    <span>卖腿深度 <strong>{fmtUsd(dossier.depth_ladder.sell_depth_usdt)}</strong></span>
                    <span>买/卖延迟 <strong>{fmtAgeMs(dossier.depth_ladder.buy_book_age_ms)} / {fmtAgeMs(dossier.depth_ladder.sell_book_age_ms)}</strong></span>
                  </div>
                  {dossier.open_gate ? (
                    <div
                      className={`triage-open-gate-strip${dossier.open_gate.blocked ? " is-blocked" : ""}`}
                      data-testid="triage-open-gate-strip"
                    >
                      <div className="triage-open-gate-head">
                        <span>开仓门禁与限价保护带</span>
                        <Space size={4}>
                          {dossier.open_gate.status === "degraded" ? (
                            <Tooltip title={dossier.open_gate.error || "实时权威限价探针降级，当前按缓存规则/公式判定"}>
                              <Tag color="orange">限价探针降级</Tag>
                            </Tooltip>
                          ) : null}
                          <Tag color={dossier.open_gate.blocked ? "red" : "green"}>
                            {dossier.open_gate.blocked ? "存在禁开阻断" : "双腿公开未见阻断"}
                          </Tag>
                        </Space>
                      </div>
                      <div className="triage-open-gate-legs">
                        {(
                          [
                            { label: "买腿开多", leg: dossier.open_gate.buy_leg },
                            { label: "卖腿开空", leg: dossier.open_gate.sell_leg }
                          ] as const
                        ).map(({ label, leg }) => {
                          const meta = OPEN_GATE_STATE_META[leg.state] ?? OPEN_GATE_STATE_META.unknown;
                          return (
                            <div key={`${label}-${leg.exchange}-${leg.raw_symbol}`} className="triage-open-gate-leg">
                              <span>
                                <strong>{label}</strong> {leg.exchange}
                              </span>
                              <Tooltip title={leg.detail || leg.title}>
                                <Tag color={meta.color}>{meta.text}</Tag>
                              </Tooltip>
                              {leg.state !== "available" && leg.title ? <span>{leg.title}</span> : null}
                              {typeof leg.limit_price === "number" ? (
                                <span className="triage-open-gate-meta">
                                  {leg.side === "buy" ? "buyLmt" : "sellLmt"}{" "}
                                  <strong>{fmtGatePrice(leg.limit_price)}</strong>
                                  {typeof leg.headroom_pct === "number" ? (
                                    <>（余量 <strong>{fmtSignedPct(leg.headroom_pct, 2)}</strong>）</>
                                  ) : null}
                                </span>
                              ) : null}
                              {typeof leg.oi_ratio_pct === "number" ? (
                                <span className="triage-open-gate-meta">
                                  OI 上限 <strong>{leg.oi_ratio_pct.toFixed(1)}%</strong>
                                </span>
                              ) : null}
                              {leg.source ? (
                                <Tooltip title={leg.source}>
                                  <Tag>{leg.authoritative ? "权威实时" : "规则/公式"}</Tag>
                                </Tooltip>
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

                {/* 区块 3：跨所锚定价带 */}
                <Card
                  className="triage-block-card"
                  size="small"
                  title="跨所锚定价带（识别单边偏离）"
                  extra={outlierMeta ? <Tag color={outlierMeta.color}>{outlierMeta.text}</Tag> : null}
                >
                  <div className="triage-block-kpis">
                    <span>健康参考所 <strong>{dossier.venue_anchor.healthy_venue_count}</strong></span>
                    <span>
                      参考中位价{" "}
                      <strong>
                        {typeof dossier.venue_anchor.reference_median_price === "number"
                          ? dossier.venue_anchor.reference_median_price.toPrecision(6)
                          : "—"}
                      </strong>
                    </span>
                    <span>
                      买/卖偏离{" "}
                      <strong>
                        {typeof dossier.venue_anchor.buy_dev_bps === "number" ? `${dossier.venue_anchor.buy_dev_bps.toFixed(1)}bp` : "—"} /{" "}
                        {typeof dossier.venue_anchor.sell_dev_bps === "number" ? `${dossier.venue_anchor.sell_dev_bps.toFixed(1)}bp` : "—"}
                      </strong>
                    </span>
                  </div>
                  <Table
                    size="small"
                    pagination={false}
                    rowKey={(r) => `${r.exchange}-${r.market_type}-${r.raw_symbol ?? ""}-${r.dex ?? ""}`}
                    columns={anchorColumns}
                    dataSource={dossier.venue_anchor.ladder}
                    scroll={{ y: 210 }}
                    locale={{ emptyText: "暂无跨所实时报价" }}
                  />
                </Card>
              </div>

              <div className="triage-grid-2">
                {/* 区块 4：历史价差分布与 24h 基线 */}
                <Card
                  className="triage-block-card"
                  size="small"
                  title="历史价差分布与 24h 基线"
                  extra={
                    <Segmented
                      size="small"
                      value={hours}
                      onChange={(v) => setHours(Number(v))}
                      options={[
                        { label: "6h", value: 6 },
                        { label: "24h", value: 24 },
                        { label: "72h", value: 72 }
                      ]}
                    />
                  }
                >
                  <TriageSpreadChart
                    history={dossier.spread_history}
                    currentSpreadPct={dossier.route.open_spread_pct}
                    breakevenPct={dossier.equilibrium_analysis?.breakeven_open_pct ?? null}
                    recommendedOpenPct={dossier.equilibrium_analysis?.recommended_open_pct ?? null}
                  />
                </Card>

                {/* 区块 5：资费动态趋势、基差拆解与人工决策因子面板 */}
                <Card
                  className="triage-block-card"
                  size="small"
                  title="资费动态趋势、基差拆解与人工决策因子"
                  extra={
                    dossier.regime_analysis?.interval_mismatch ? (
                      <Tag color="red">周期错配 {dossier.regime_analysis.interval_mismatch}</Tag>
                    ) : dossier.funding_and_events.immediate_settlement ? (
                      <Tag color={dossier.funding_and_events.immediate_settlement.ok ? "green" : "red"}>
                        {dossier.funding_and_events.immediate_settlement.ok
                          ? `近端结算净入 ${fmtSignedPct(dossier.funding_and_events.immediate_settlement.immediate_net_cashflow_pct, 3)}`
                          : "近端结算错配拦截"}
                      </Tag>
                    ) : null
                  }
                >
                  <div className="triage-block-kpis">
                    {!(dossier.equilibrium_analysis?.buy_leg_funding && dossier.equilibrium_analysis?.sell_leg_funding) ? (
                      <>
                        <span>
                          当前费率（买/卖）{" "}
                          <strong>
                            {fmtSignedPct(dossier.funding_and_events.buy_funding_rate_pct, 3)} /{" "}
                            {fmtSignedPct(dossier.funding_and_events.sell_funding_rate_pct, 3)}
                          </strong>
                        </span>
                        <span>
                          周期（买/卖）{" "}
                          <strong>
                            {dossier.funding_and_events.buy_interval_hours ?? "—"}h /{" "}
                            {dossier.funding_and_events.sell_interval_hours ?? "—"}h
                          </strong>
                        </span>
                      </>
                    ) : null}
                    {dossier.regime_analysis ? (
                      <>
                        <span>
                          溢价指数（买/卖）{" "}
                          <strong>
                            {fmtSignedPct(dossier.regime_analysis.buy_leg.premium_pct)} /{" "}
                            {fmtSignedPct(dossier.regime_analysis.sell_leg.premium_pct)}
                          </strong>
                        </span>
                        <span>
                          每小时 / 4h / 8h 净资费{" "}
                          <Typography.Text
                            strong
                            type={
                              (dossier.regime_analysis.expected_4h_net_funding_pct ?? 0) <= -0.5
                                ? "danger"
                                : (dossier.regime_analysis.hourly_net_funding_pct ?? 0) > 0
                                  ? "success"
                                  : undefined
                            }
                          >
                            {fmtSignedPct(dossier.regime_analysis.hourly_net_funding_pct)}/h ·{" "}
                            {fmtSignedPct(dossier.regime_analysis.expected_4h_net_funding_pct)}/4h ·{" "}
                            {fmtSignedPct(dossier.regime_analysis.expected_8h_net_funding_pct)}/8h
                          </Typography.Text>
                        </span>
                        {typeof dossier.regime_analysis.spot_spread_pct === "number" ? (
                          <span>
                            同刻现货差 / 合约贴水{" "}
                            <strong>
                              {fmtSignedPct(dossier.regime_analysis.spot_spread_pct)} /{" "}
                              {fmtSignedPct(dossier.regime_analysis.futures_minus_spot_basis_pct)}
                            </strong>
                          </span>
                        ) : null}
                      </>
                    ) : (
                      <span>
                        下期同周期边际 <strong>{fmtSignedPct(dossier.funding_and_events.next_cycle_edge_pct, 3)}</strong>
                      </span>
                    )}
                  </div>

                  {dossier.regime_analysis ? (
                    <Space wrap size={4} style={{ marginBottom: 8 }}>
                      <Tag>
                        60m 溢价趋势：
                        {({
                          collapsing: "骤降收敛",
                          surging: "初起放大",
                          sustained_extreme: "持续极端",
                          normal: "平稳",
                          unknown: "样本不足"
                        } as Record<string, string>)[dossier.regime_analysis.premium_trend] || dossier.regime_analysis.premium_trend}
                      </Tag>
                      {dossier.regime_analysis.buy_leg.is_capped ? (() => {
                        const leg = dossier.regime_analysis.buy_leg;
                        const bound = (leg.effective_funding_rate_pct ?? 0) < 0 ? leg.floor_pct : leg.cap_pct;
                        return <Tag color="red">买腿触顶{typeof bound === "number" ? ` (${bound}%)` : ""}</Tag>;
                      })() : null}
                      {dossier.regime_analysis.sell_leg.is_capped ? (() => {
                        const leg = dossier.regime_analysis.sell_leg;
                        const bound = (leg.effective_funding_rate_pct ?? 0) < 0 ? leg.floor_pct : leg.cap_pct;
                        return <Tag color="red">卖腿触顶{typeof bound === "number" ? ` (${bound}%)` : ""}</Tag>;
                      })() : null}
                      {dossier.regime_analysis.buy_leg.reset_suspected || dossier.regime_analysis.sell_leg.reset_suspected ? (
                        <Tag color="orange">整点重置防抖生效</Tag>
                      ) : null}
                      {!(dossier.equilibrium_analysis?.buy_leg_funding && dossier.equilibrium_analysis?.sell_leg_funding)
                        && ((typeof dossier.regime_analysis.buy_leg.minutes_to_settlement === "number"
                          && Number.isFinite(dossier.regime_analysis.buy_leg.minutes_to_settlement))
                          || (typeof dossier.regime_analysis.sell_leg.minutes_to_settlement === "number"
                            && Number.isFinite(dossier.regime_analysis.sell_leg.minutes_to_settlement))) ? (
                          <Tag>
                            距结算 买{typeof dossier.regime_analysis.buy_leg.minutes_to_settlement === "number" && Number.isFinite(dossier.regime_analysis.buy_leg.minutes_to_settlement) ? `${Math.max(0, Math.round(dossier.regime_analysis.buy_leg.minutes_to_settlement))}m` : "—"} / 卖{typeof dossier.regime_analysis.sell_leg.minutes_to_settlement === "number" && Number.isFinite(dossier.regime_analysis.sell_leg.minutes_to_settlement) ? `${Math.max(0, Math.round(dossier.regime_analysis.sell_leg.minutes_to_settlement))}m` : "—"}
                          </Tag>
                        ) : null}
                    </Space>
                  ) : null}

                  {dossier.regime_analysis && dossier.regime_analysis.reasons.length > 0 ? (
                    <ul className="triage-news-list" style={{ marginBottom: 8 }}>
                      {dossier.regime_analysis.reasons.map((r, idx) => (
                        <li key={`rg-${idx}`}>{r}</li>
                      ))}
                    </ul>
                  ) : null}

                  {dossier.regime_analysis && dossier.regime_analysis.funding_rule_changes.length > 0 ? (
                    <div style={{ marginBottom: 8 }}>
                      <Typography.Text strong style={{ fontSize: 12 }}>72h 资费周期 / 限额变更公告</Typography.Text>
                      <ul className="triage-news-list">
                        {dossier.regime_analysis.funding_rule_changes.map((rc, idx) => (
                          <li key={`rc-${idx}`}>
                            <Tag color={rc.on_route_leg ? "orange" : "default"}>{rc.exchange}</Tag>
                            {rc.title}
                          </li>
                        ))}
                      </ul>
                    </div>
                  ) : null}

                  {dossier.funding_and_events.immediate_settlement ? (
                    <Alert
                      type={dossier.funding_and_events.immediate_settlement.ok ? "success" : "error"}
                      showIcon
                      message={
                        dossier.funding_and_events.immediate_settlement.ok
                          ? `距最近结算 ${dossier.funding_and_events.immediate_settlement.minutes_to_settlement?.toFixed(0) ?? "—"} 分钟 · 保守预期 ${fmtSignedPct(dossier.funding_and_events.immediate_settlement.conservative_expected_pnl_pct, 3)}`
                          : dossier.funding_and_events.immediate_settlement.reason
                      }
                    />
                  ) : null}

                  {dossier.funding_and_events.event_intel.active_events.length > 0 ? (
                    <div>
                      <Typography.Text strong style={{ fontSize: 12 }}>Event-Intel 活跃事件</Typography.Text>
                      <ul className="triage-news-list">
                        {dossier.funding_and_events.event_intel.active_events.map((ev, idx) => (
                          <li key={idx}>
                            <Tag color="orange">{String(ev.kind ?? "event")}</Tag>
                            {String(ev.title ?? ev.detail ?? JSON.stringify(ev))}
                          </li>
                        ))}
                      </ul>
                    </div>
                  ) : (
                    <Typography.Text type="secondary" style={{ fontSize: 12 }}>
                      Event-Intel 活跃防雷列表无该标的命中项。
                    </Typography.Text>
                  )}

                  {dossier.funding_and_events.recent_announcements.length > 0 ? (
                    <div>
                      <Typography.Text strong style={{ fontSize: 12 }}>24h 交易所相关公告</Typography.Text>
                      <ul className="triage-news-list">
                        {dossier.funding_and_events.recent_announcements.map((a, idx) => (
                          <li key={idx}>
                            <Tag>{a.exchange}</Tag>
                            {a.title}
                          </li>
                        ))}
                      </ul>
                    </div>
                  ) : null}
                </Card>
              </div>

              {/* 区块 6：Astro 现存卡片态势与推荐参数速览 */}
              <Card
                className="triage-block-card"
                size="small"
                title="Astro 现存卡片态势与推荐暂停卡参数"
                extra={
                  <Tag color={dossier.astro_context.status === "ok" ? "green" : "orange"}>
                    {dossier.astro_context.status === "ok" ? "Astro 在线" : "Astro 状态降级"}
                  </Tag>
                }
              >
                {dossier.astro_context.status !== "ok" ? (
                  <Alert
                    type="warning"
                    showIcon
                    message={dossier.astro_context.error || "Astro 卡片列表查询降级（可先看研判数据，确认建卡前会自动重查）"}
                  />
                ) : null}

                {recommended ? (
                  <div className="triage-block-kpis">
                    <span>推荐卡型 <strong>{recommended.pair_type} ({recommended.pair_name})</strong></span>
                    <span>路线变体 <strong>{recommended.card_variant}</strong></span>
                    <span>
                      开/清仓{" "}
                      <strong>
                        {fmtSignedPct(recommended.open_spread_pct)} / {fmtSignedPct(recommended.close_spread_pct)}
                      </strong>
                      {recommended.disable_close ? (
                        <Tag color="orange" style={{ marginLeft: 6 }}>
                          已禁清（占位值，不触发自动平仓）
                        </Tag>
                      ) : null}
                    </span>
                    <span>禁清仓 <strong>{recommended.disable_close ? "是（仅占位，不触发自动平仓）" : "否"}</strong></span>
                    <span>总仓位 / 单笔 <strong>{recommended.max_trade_usdt}U · 单笔[{recommended.min_notional}~{recommended.max_notional}U] · {recommended.leverage}x</strong></span>
                    {recommended.regression_value !== "1" ? (
                      <Tag color="purple">倍率基准 {recommended.regression_value}</Tag>
                    ) : null}
                  </div>
                ) : null}

                <Table
                  size="small"
                  pagination={false}
                  rowKey={(c) => String(c.id || `${c.name ?? ""}-${c.type ?? ""}-${c.buyEx ?? ""}-${c.sellEx ?? ""}`)}
                  columns={existingCardColumns}
                  dataSource={dossier.astro_context.same_symbol_cards}
                  locale={{ emptyText: "Astro 远端暂无同标的现存卡片" }}
                />
              </Card>
            </>
          )}
        </main>
      </div>

      <Drawer
        title={`屏蔽与黑名单管理（共 ${mutes.length} 项）`}
        open={mutesDrawerOpen}
        width={480}
        onClose={() => setMutesDrawerOpen(false)}
      >
        <Space direction="vertical" size={12} style={{ width: "100%" }}>
          <Card size="small" title="按交易所快速永久拉黑（不影响行情采集与标的查询）">
            <Space size={[6, 6]} wrap>
              {QUICK_MUTE_EXCHANGES.map((ex) => {
                const already = mutes.some(
                  (m) => isExchangeMuteItem(m) && (m.exchange || m.buy_exchange).toLowerCase() === ex
                );
                const isDefault = defaultExcludedExchanges.includes(ex);
                return (
                  <Button
                    key={ex}
                    size="small"
                    danger={!already && !isDefault}
                    disabled={already || isDefault || muteLoading !== null || removingMuteKey !== null}
                    onClick={() => void handleMuteExchange(ex)}
                  >
                    {already ? `${ex} (已拉黑)` : isDefault ? `${ex} (默认排除)` : `+ 拉黑 ${ex}`}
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
                    ...(dossier ? [dossier.route.buy_exchange.toLowerCase(), dossier.route.sell_exchange.toLowerCase()] : [])
                  ])
                ).map((ex) => ({ value: ex, label: ex }))}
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
              description="暂无永久黑名单或临时静音项。在研判页点击「静音」或「永久拉黑」后会归集到这里，支持随时移除。"
            />
          ) : (
            <Space direction="vertical" size={10} style={{ width: "100%" }}>
              {mutes.map((item) => {
                const isEx = isExchangeMuteItem(item);
                const isExSym = isExchangeSymbolMuteItem(item);
                const exName = (item.exchange || item.buy_exchange || "").trim().toLowerCase();
                const exSymVenue = exchangeSymbolMuteVenue(item);
                const key = isEx ? `ex|${exName}` : `${item.symbol}|${item.buy_exchange}|${item.sell_exchange}`;
                const scopeLabel = isEx
                  ? "屏蔽该所全部信号"
                  : isExSym
                    ? `仅屏蔽 ${exSymVenue}${
                        item.both_directions
                          ? "（双方向）"
                          : item.buy_exchange === "*"
                            ? "（仅卖方）"
                            : "（仅买方）"
                      }`
                    : item.scope === "symbol"
                      ? "整币全部路线"
                      : `${item.buy_exchange} ${item.both_directions ? "↔" : "→"} ${item.sell_exchange}`;
                const badgeText = isEx
                  ? "交易所黑名单"
                  : isExSym
                    ? item.permanent
                      ? "所+币黑名单"
                      : "所+币静音"
                    : item.permanent
                      ? "永久黑名单"
                      : "临时静音";
                return (
                  <Card key={key} size="small">
                    <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center", gap: 8 }}>
                      <Space direction="vertical" size={2}>
                        <Space size={6} wrap>
                          <strong>{isEx ? exName : item.symbol}</strong>
                          <Tag color={item.permanent ? "red" : "orange"}>
                            {badgeText}
                          </Tag>
                          <Tag>{scopeLabel}</Tag>
                        </Space>
                        <Typography.Text type="secondary" style={{ fontSize: 12 }}>
                          {item.permanent
                            ? "长期屏蔽（不自动过期）"
                            : `到期：${item.until ? new Date(item.until).toLocaleString() : "-"}`}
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

      <AstroDraftDrawer
        open={drawerOpen}
        dossier={dossier}
        initialDraft={hasPreloadedDraft ? selectedDraft : null}
        deadlineMs={activeQuery?.deadline_ms ?? null}
        presetOverride={presetOverride}
        onClose={() => {
          setDrawerOpen(false);
          setPresetOverride(null);
        }}
        onConfirmed={(result: AstroDraftConfirmResponse) => {
          const cid = result.card_id ?? result.draft.expected_card_id ?? null;
          if (cid) setLastConfirmedCardId(cid);
          void loadSignals({ silent: true });
          void loadDossier(activeQuery, { forceRefresh: true });
        }}
      />
    </div>
  );
}
