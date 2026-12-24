import {
  AudioMutedOutlined,
  CaretDownOutlined,
  CaretRightOutlined,
  DeleteOutlined,
  PlusOutlined,
  RadarChartOutlined,
  ReloadOutlined,
  SyncOutlined
} from "@ant-design/icons";
import {
  Alert,
  Button,
  Card,
  Drawer,
  Empty,
  Input,
  InputNumber,
  Segmented,
  Select,
  Space,
  Switch,
  Tag,
  Typography
} from "antd";
import { useEffect, useMemo, useState } from "react";
import type {
  ArbSentinelDwVenueRuntime,
  ArbSentinelItem,
  ArbSentinelRadarP0Mode,
  ArbSentinelRadarStatus,
  ArbSentinelUpsertRequest
} from "../../api/triage";

const RADAR_P0_MODE_OPTIONS: { label: string; value: ArbSentinelRadarP0Mode }[] = [
  { label: "仅强信号进P0", value: "actionable_only" },
  { label: "全降P1观察", value: "p1_only" },
  { label: "全部进P0", value: "all" }
];

const RADAR_P0_MODE_HINTS: Record<ArbSentinelRadarP0Mode, string> = {
  actionable_only: "仅「起爆·前半场」「终结·吃回归(≥0.8%)」与起爆后撤表止损发 P0；成分调整/已砸平/盘口受限自动降 P1。",
  p1_only: "雷达与自动热池全部降为 P1 留档观察，不触发 P0 强响铃（不影响手动盯盘币种）。",
  all: "所有实锤改表与大跳变均发 P0 强响铃（噪声较多，仅建议全量盯盘时开启）。"
};

export interface SentinelLiveConstituentChip {
  key: string;
  weightPct: number | null;
}

interface ArbSentinelDrawerProps {
  open: boolean;
  items: ArbSentinelItem[];
  maxSymbols: number;
  notifierReady: boolean;
  currentSymbol: string;
  busySymbol: string | null;
  radar?: ArbSentinelRadarStatus | null;
  radarBusy?: boolean;
  scopedLaunchSeq?: number;
  currentIndexConstituentsByExchange?: Record<string, SentinelLiveConstituentChip[]>;
  onClose: () => void;
  onUpsert: (payload: ArbSentinelUpsertRequest) => Promise<boolean>;
  onDelete: (symbol: string) => Promise<boolean>;
  onToggleRadar?: (enabled: boolean) => Promise<boolean>;
  onChangeRadarP0Mode?: (mode: ArbSentinelRadarP0Mode) => Promise<boolean>;
  onMuteRadarSymbol?: (symbol: string) => Promise<boolean>;
  onRefresh: () => void;
}

interface AdvancedDraft {
  weight_drop_pct: number;
  spot_warn_drop_pct: number;
  spot_crash_drop_pct: number;
  snipe_max_spread_pct: number;
  watch_exchanges: string[];
  watch_signals: string[];
  watch_constituents: string[];
}

const SENTINEL_EXCHANGE_OPTIONS = [
  { value: "binance", label: "BN" },
  { value: "bybit", label: "Bybit" },
  { value: "okx", label: "OKX" },
  { value: "gate", label: "Gate" },
  { value: "bitget", label: "Bitget" },
  { value: "hyperliquid", label: "HL" }
] as const;

const SENTINEL_SIGNAL_OPTIONS = [
  { value: "S1", label: "S1 指数改表" },
  { value: "S2", label: "S2 溢价骤缩" },
  { value: "S3", label: "S3 充提恢复" },
  { value: "S4", label: "S4 孤岛现货" },
  { value: "S5", label: "S5 周期/费率" },
  { value: "S6", label: "S6 吃息/抢跑" }
] as const;

const FALLBACK_CONSTITUENT_CHIPS: SentinelLiveConstituentChip[] = [
  { key: "binance_future", weightPct: null },
  { key: "bitget_future", weightPct: null },
  { key: "okx_future", weightPct: null },
  { key: "bybit_future", weightPct: null },
  { key: "gate_future", weightPct: null },
  { key: "binance", weightPct: null },
  { key: "okx", weightPct: null },
  { key: "bybit", weightPct: null },
  { key: "bitget", weightPct: null },
  { key: "gate", weightPct: null }
];

const CONSTITUENT_SOURCE_ALIASES: Record<string, string> = {
  "gate.io": "gate",
  gateio: "gate",
  gate_io: "gate",
  huobi: "htx",
  huobipro: "htx",
  huobi_pro: "htx",
  "huobi.pro": "htx",
  okex: "okx",
  mxc: "mexc",
  mexc_global: "mexc",
  coinbasepro: "coinbase",
  coinbase_pro: "coinbase",
  cryptocom: "crypto.com",
  crypto_com: "crypto.com",
  bitmax: "ascendex"
};

const CONSTITUENT_SPOT_DEX_EXEMPT = new Set([
  "uniswap",
  "pancakeswap",
  "sushiswap",
  "quickswap",
  "biswap",
  "apeswap",
  "spookyswap",
  "raydium",
  "serum"
]);

const CONSTITUENT_DERIV_SUFFIX_RE =
  /(?:[\s\-_.]*(?:futures?|perpetuals?|perps?|swaps?|umcbl|linear|usdtm)|[\s\-_.]+um)$/i;
const CONSTITUENT_SPOT_SUFFIX_RE = /[\s\-_.]*spot$/i;

export function normalizeConstituentSourceClient(raw: string): string {
  let text = (raw || "").trim().toLowerCase();
  if (!text) return "";
  if (CONSTITUENT_SPOT_DEX_EXEMPT.has(text)) return text;
  let isDeriv = false;
  const derivMatch = CONSTITUENT_DERIV_SUFFIX_RE.exec(text);
  if (derivMatch && derivMatch.index > 0) {
    const candidate = text.slice(0, derivMatch.index).trim();
    if (candidate) {
      text = candidate;
      isDeriv = true;
    }
  }
  if (!isDeriv) {
    const spotMatch = CONSTITUENT_SPOT_SUFFIX_RE.exec(text);
    if (spotMatch && spotMatch.index > 0) {
      const candidate = text.slice(0, spotMatch.index).trim();
      if (candidate) {
        text = candidate;
      }
    }
  }
  let norm = CONSTITUENT_SOURCE_ALIASES[text] ?? text;
  if (isDeriv && !norm.endsWith("_future")) {
    norm = `${norm}_future`;
  }
  return norm;
}

function dedupeNormalizedConstituents(list: string[]): string[] {
  const out: string[] = [];
  const seen = new Set<string>();
  for (const raw of list) {
    const norm = normalizeConstituentSourceClient(raw);
    if (!norm || seen.has(norm)) continue;
    seen.add(norm);
    out.push(norm);
  }
  return out;
}

function fmtChipWeightPct(weightPct: number | null): string {
  if (weightPct === null || !Number.isFinite(weightPct)) return "";
  return `${Math.abs(weightPct - Math.round(weightPct)) < 0.05 ? Math.round(weightPct) : weightPct.toFixed(1)}%`;
}

function resolveConstituentChips(
  watchExchanges: string[],
  runtimeConstituents?: Record<string, Record<string, number>> | null,
  pageConstituentsByEx?: Record<string, SentinelLiveConstituentChip[]> | null
): { chips: SentinelLiveConstituentChip[]; isLive: boolean } {
  const targetExchanges =
    watchExchanges.length > 0
      ? watchExchanges.filter((ex) => ex !== "hyperliquid")
      : ["gate", "binance", "okx", "bybit", "bitget"];

  const singleEx = targetExchanges.length === 1;
  const merged = new Map<string, number | null>();

  const addFromRuntime = (ex: string) => {
    const weights = runtimeConstituents?.[ex];
    if (!weights) return;
    for (const [src, w] of Object.entries(weights)) {
      const key = normalizeConstituentSourceClient(src);
      if (!key) continue;
      if (!merged.has(key)) {
        merged.set(key, singleEx && Number.isFinite(w) ? w : null);
      }
    }
  };

  const addFromPage = (ex: string) => {
    const list = pageConstituentsByEx?.[ex];
    if (!list) return;
    for (const item of list) {
      const key = normalizeConstituentSourceClient(item.key);
      if (!key) continue;
      if (!merged.has(key)) {
        merged.set(key, singleEx ? item.weightPct : null);
      }
    }
  };

  for (const ex of targetExchanges) {
    addFromRuntime(ex);
    addFromPage(ex);
  }

  if (merged.size === 0) {
    return { chips: FALLBACK_CONSTITUENT_CHIPS, isLive: false };
  }

  const chips = Array.from(merged.entries())
    .map(([key, weightPct]) => ({ key, weightPct }))
    .sort((a, b) => {
      const wa = a.weightPct ?? -1;
      const wb = b.weightPct ?? -1;
      if (wb !== wa) return wb - wa;
      return a.key.localeCompare(b.key);
    });
  return { chips, isLive: true };
}

function toggleInOrder(current: string[], value: string, order: readonly string[]): string[] {
  const next = new Set(current);
  if (next.has(value)) {
    next.delete(value);
  } else {
    next.add(value);
  }
  return order.filter((item) => next.has(item));
}

const DW_EXCHANGE_ORDER = ["binance", "okx", "bybit", "bitget", "gate"] as const;
const EX_SHORT: Record<string, string> = {
  binance: "BN",
  bybit: "Bybit",
  okx: "OKX",
  gate: "Gate",
  bitget: "Bitget",
  hyperliquid: "HL"
};

function exShort(ex: string): string {
  return EX_SHORT[ex.toLowerCase()] ?? ex.toUpperCase();
}

function fmtPx(v: number | null | undefined): string {
  if (typeof v !== "number" || !Number.isFinite(v)) return "—";
  const av = Math.abs(v);
  if (av >= 1000) return v.toFixed(2);
  if (av >= 1) return v.toFixed(4);
  if (av >= 0.01) return v.toFixed(5);
  return v.toPrecision(5);
}

function fmtSignedPct(v: number | null | undefined, digits = 2): string {
  if (typeof v !== "number" || !Number.isFinite(v)) return "—";
  return `${v >= 0 ? "+" : ""}${v.toFixed(digits)}%`;
}

function dwShortChar(state: string): string {
  if (state === "enabled") return "开";
  if (state === "partial") return "部";
  if (state === "disabled") return "停";
  return "?";
}

function dwTagMeta(venue: ArbSentinelDwVenueRuntime): { color: string; text: string } {
  if (venue.query_status === "no_spot") return { color: "default", text: "无现货" };
  if (venue.query_status === "needs_key") return { color: "default", text: "需Key" };
  if (venue.query_status === "auth_error") return { color: "orange", text: "Key失效" };
  if (venue.query_status !== "ok") return { color: "orange", text: "降级" };
  const text = `充${dwShortChar(venue.deposit_state)}/提${dwShortChar(venue.withdraw_state)}`;
  if (venue.deposit_state === "disabled" || venue.withdraw_state === "disabled") {
    return { color: "red", text };
  }
  if (venue.deposit_state === "partial" || venue.withdraw_state === "partial") {
    return { color: "orange", text };
  }
  if (venue.deposit_state === "enabled" && venue.withdraw_state === "enabled") {
    return { color: "green", text };
  }
  return { color: "default", text };
}

function formatShortTime(isoText: string): string {
  const ts = Date.parse(isoText);
  if (!Number.isFinite(ts)) return "";
  const d = new Date(ts);
  return `${String(d.getHours()).padStart(2, "0")}:${String(d.getMinutes()).padStart(2, "0")}:${String(d.getSeconds()).padStart(2, "0")}`;
}

function radarReasonTagColor(reason: string): string {
  if (reason.includes("雷达实锤")) return "red";
  if (reason.startsWith("现货")) return "orange";
  if (reason.startsWith("指数差")) return "gold";
  if (reason.startsWith("溢价")) return "purple";
  return "default";
}

export function ArbSentinelDrawer({
  open,
  items,
  maxSymbols,
  notifierReady,
  currentSymbol,
  busySymbol,
  radar = null,
  radarBusy = false,
  scopedLaunchSeq = 0,
  currentIndexConstituentsByExchange = {},
  onClose,
  onUpsert,
  onDelete,
  onToggleRadar,
  onChangeRadarP0Mode,
  onMuteRadarSymbol,
  onRefresh
}: ArbSentinelDrawerProps) {
  // 独立草稿状态：轮询更新 items（只读运行态）绝不覆写未保存表单草稿
  const [quickSymbol, setQuickSymbol] = useState("");
  const [quickSubmitting, setQuickSubmitting] = useState(false);
  const [quickScopeOpen, setQuickScopeOpen] = useState(false);
  const [quickWatchExchanges, setQuickWatchExchanges] = useState<string[]>([]);
  const [quickWatchSignals, setQuickWatchSignals] = useState<string[]>([]);
  const [quickWatchConstituents, setQuickWatchConstituents] = useState<string[]>([]);
  const [expandedAdv, setExpandedAdv] = useState<Record<string, boolean>>({});
  const [drafts, setDrafts] = useState<Record<string, AdvancedDraft>>({});

  useEffect(() => {
    if (scopedLaunchSeq > 0) {
      if (currentSymbol) {
        setQuickSymbol(currentSymbol);
      }
      setQuickScopeOpen(true);
    }
  }, [scopedLaunchSeq, currentSymbol]);

  const sortedItems = useMemo(() => {
    const cur = currentSymbol.trim().toUpperCase();
    return [...items].sort((a, b) => {
      const aCur = cur && a.symbol.toUpperCase() === cur ? 0 : 1;
      const bCur = cur && b.symbol.toUpperCase() === cur ? 0 : 1;
      if (aCur !== bCur) return aCur - bCur;
      if (a.enabled !== b.enabled) return a.enabled ? -1 : 1;
      return a.symbol.localeCompare(b.symbol);
    });
  }, [items, currentSymbol]);

  const activeCount = useMemo(() => items.filter((it) => it.enabled).length, [items]);

  const quickHasS1 = quickWatchSignals.length === 0 || quickWatchSignals.includes("S1");
  const quickOnlyHL =
    quickWatchExchanges.length === 1 && quickWatchExchanges[0] === "hyperliquid";
  const quickMatchesCurrent =
    Boolean(currentSymbol) &&
    quickSymbol.trim().toUpperCase().replace(/(USDT|USDC)$/i, "") === currentSymbol.trim().toUpperCase();

  const quickConstituentChipInfo = useMemo(
    () =>
      resolveConstituentChips(
        quickWatchExchanges,
        null,
        quickMatchesCurrent || !quickSymbol.trim() ? currentIndexConstituentsByExchange : null
      ),
    [quickWatchExchanges, quickMatchesCurrent, quickSymbol, currentIndexConstituentsByExchange]
  );

  const handleQuickStart = async () => {
    const raw = quickSymbol.trim();
    if (!raw || busySymbol !== null || quickSubmitting) return;
    setQuickSubmitting(true);
    try {
      const payload: ArbSentinelUpsertRequest = { symbol: raw, enabled: true };
      const effectiveConstituents = quickHasS1 && !quickOnlyHL ? quickWatchConstituents : [];
      if (
        quickScopeOpen ||
        quickWatchExchanges.length > 0 ||
        quickWatchSignals.length > 0 ||
        effectiveConstituents.length > 0
      ) {
        payload.watch_exchanges = quickWatchExchanges;
        payload.watch_signals = quickWatchSignals;
        payload.watch_constituents = effectiveConstituents;
      }
      const ok = await onUpsert(payload);
      if (ok) {
        setQuickSymbol("");
        setQuickWatchExchanges([]);
        setQuickWatchSignals([]);
        setQuickWatchConstituents([]);
        setQuickScopeOpen(false);
      }
    } finally {
      setQuickSubmitting(false);
    }
  };

  const toggleAdvanced = (item: ArbSentinelItem) => {
    const sym = item.symbol;
    setExpandedAdv((prev) => {
      const nextOpen = !prev[sym];
      if (nextOpen) {
        setDrafts((dPrev) =>
          dPrev[sym]
            ? dPrev
            : {
                ...dPrev,
                [sym]: {
                  weight_drop_pct: item.config.weight_drop_pct,
                  spot_warn_drop_pct: item.config.spot_warn_drop_pct,
                  spot_crash_drop_pct: item.config.spot_crash_drop_pct,
                  snipe_max_spread_pct: item.config.snipe_max_spread_pct,
                  watch_exchanges: [...(item.config.watch_exchanges ?? [])],
                  watch_signals: [...(item.config.watch_signals ?? [])],
                  watch_constituents: [...(item.config.watch_constituents ?? [])]
                }
              }
        );
      }
      return { ...prev, [sym]: nextOpen };
    });
  };

  const updateDraftField = (
    sym: string,
    field: "weight_drop_pct" | "spot_warn_drop_pct" | "spot_crash_drop_pct" | "snipe_max_spread_pct",
    value: number | null
  ) => {
    if (typeof value !== "number" || !Number.isFinite(value)) return;
    setDrafts((prev) => {
      const existing = prev[sym];
      if (!existing) return prev;
      return { ...prev, [sym]: { ...existing, [field]: value } };
    });
  };

  const updateDraftScope = (
    sym: string,
    patch: Partial<Pick<AdvancedDraft, "watch_exchanges" | "watch_signals" | "watch_constituents">>
  ) => {
    setDrafts((prev) => {
      const existing = prev[sym];
      if (!existing) return prev;
      const next: AdvancedDraft = { ...existing, ...patch };
      const hasS1 = next.watch_signals.length === 0 || next.watch_signals.includes("S1");
      const onlyHL = next.watch_exchanges.length === 1 && next.watch_exchanges[0] === "hyperliquid";
      if ((!hasS1 || onlyHL) && next.watch_constituents.length > 0) {
        next.watch_constituents = [];
      }
      return { ...prev, [sym]: next };
    });
  };

  const handleSaveAdvanced = async (item: ArbSentinelItem) => {
    const d = drafts[item.symbol];
    if (!d || busySymbol !== null) return;
    const draftHasS1 = d.watch_signals.length === 0 || d.watch_signals.includes("S1");
    const draftOnlyHL = d.watch_exchanges.length === 1 && d.watch_exchanges[0] === "hyperliquid";
    const ok = await onUpsert({
      symbol: item.symbol,
      enabled: item.enabled,
      weight_drop_pct: d.weight_drop_pct,
      spot_warn_drop_pct: d.spot_warn_drop_pct,
      spot_crash_drop_pct: d.spot_crash_drop_pct,
      snipe_max_spread_pct: d.snipe_max_spread_pct,
      watch_exchanges: d.watch_exchanges,
      watch_signals: d.watch_signals,
      watch_constituents: draftHasS1 && !draftOnlyHL ? d.watch_constituents : []
    });
    if (ok) {
      setDrafts((prev) => {
        const next = { ...prev };
        delete next[item.symbol];
        return next;
      });
      setExpandedAdv((prev) => ({ ...prev, [item.symbol]: false }));
    }
  };

  const handleDeleteItem = async (sym: string) => {
    const ok = await onDelete(sym);
    if (ok) {
      setDrafts((prev) => {
        if (!(sym in prev)) return prev;
        const next = { ...prev };
        delete next[sym];
        return next;
      });
      setExpandedAdv((prev) => {
        if (!(sym in prev)) return prev;
        const next = { ...prev };
        delete next[sym];
        return next;
      });
    }
  };

  return (
    <Drawer
      title={
        <Space size={8}>
          <span>跨所变盘哨兵控制台</span>
          <Tag color={activeCount > 0 ? "red" : "default"}>
            {activeCount} / {maxSymbols} 在盯
          </Tag>
          {radar ? (
            <Tag color={radar.enabled ? "blue" : "default"} data-testid="sentinel-drawer-hotlist-tag">
              热池 {radar.hotlist.length}/{radar.hotlist_max}
            </Tag>
          ) : null}
        </Space>
      }
      open={open}
      width={540}
      onClose={onClose}
      extra={
        <Button size="small" icon={<ReloadOutlined />} data-testid="sentinel-drawer-refresh-btn" onClick={onRefresh}>
          刷新
        </Button>
      }
    >
      <Space direction="vertical" size={12} style={{ width: "100%" }}>
        {!notifierReady ? (
          <Alert
            type="warning"
            showIcon
            message="通知通道未就绪（FEISHU_LIVE_SEND_ENABLED=false），哨兵将仅更新面板运行态，不推送 PingDeck"
          />
        ) : null}

        <Card size="small" title="手动输入币种快速开启（6 路变盘监控 · P0 直推 PingDeck 强响铃）">
          <Space direction="vertical" size={8} style={{ width: "100%" }}>
            <Space.Compact style={{ width: "100%" }}>
              <Input
                size="small"
                aria-label="输入变盘哨兵币种"
                data-testid="sentinel-quick-input"
                placeholder={`输入币种，如 ${Array.from(new Set([currentSymbol, "INIT", "1000PEPE"].filter((x): x is string => Boolean(x)))).join(" / ")}`}
                value={quickSymbol}
                disabled={busySymbol !== null}
                onChange={(e) => setQuickSymbol(e.target.value)}
                onPressEnter={() => void handleQuickStart()}
              />
              <Button
                size="small"
                type="primary"
                icon={<PlusOutlined />}
                data-testid="sentinel-quick-start-btn"
                loading={quickSubmitting}
                disabled={!quickSymbol.trim() || busySymbol !== null || quickSubmitting || activeCount >= maxSymbols}
                onClick={() => void handleQuickStart()}
              >
                开启哨兵
              </Button>
            </Space.Compact>

            <div>
              <Button
                size="small"
                type="link"
                style={{ paddingInline: 0, height: "auto", fontSize: 12 }}
                data-testid="sentinel-quick-scope-toggle"
                icon={quickScopeOpen ? <CaretDownOutlined /> : <CaretRightOutlined />}
                onClick={() => setQuickScopeOpen((v) => !v)}
              >
                精准范围（不选=全所 6 路）
                {quickWatchExchanges.length > 0 || quickWatchSignals.length > 0 || quickWatchConstituents.length > 0
                  ? ` · 已选 ${quickWatchExchanges.length > 0 ? quickWatchExchanges.map(exShort).join("/") : "全所"} / ${quickWatchSignals.length > 0 ? quickWatchSignals.join("+") : "6路"}${quickWatchConstituents.length > 0 ? ` / ${quickWatchConstituents.length}成分` : ""}`
                  : ""}
              </Button>

              {quickScopeOpen ? (
                <div className="triage-sentinel-scope-box" data-testid="sentinel-quick-scope-panel">
                  <div className="triage-sentinel-scope-row">
                    <span className="triage-sentinel-scope-label">监控交易所：</span>
                    <Space size={4} wrap>
                      {SENTINEL_EXCHANGE_OPTIONS.map((opt) => {
                        const selected = quickWatchExchanges.includes(opt.value);
                        return (
                          <Tag
                            key={opt.value}
                            color={selected ? "cyan" : "default"}
                            className="triage-sentinel-scope-tag"
                            data-testid={`sentinel-quick-ex-${opt.value}`}
                            onClick={() => {
                              const nextEx = toggleInOrder(
                                quickWatchExchanges,
                                opt.value,
                                SENTINEL_EXCHANGE_OPTIONS.map((x) => x.value)
                              );
                              setQuickWatchExchanges(nextEx);
                              if (nextEx.length === 1 && nextEx[0] === "hyperliquid") {
                                setQuickWatchConstituents([]);
                              }
                            }}
                          >
                            {opt.label}
                          </Tag>
                        );
                      })}
                      {quickWatchExchanges.length > 0 ? (
                        <Button
                          size="small"
                          type="link"
                          style={{ paddingInline: 4, height: "auto", fontSize: 11 }}
                          data-testid="sentinel-quick-ex-clear"
                          onClick={() => setQuickWatchExchanges([])}
                        >
                          清空=全所
                        </Button>
                      ) : (
                        <Typography.Text type="secondary" style={{ fontSize: 11 }}>
                          全所
                        </Typography.Text>
                      )}
                    </Space>
                  </div>

                  <div className="triage-sentinel-scope-row">
                    <span className="triage-sentinel-scope-label">信号路数：</span>
                    <Space size={4} wrap>
                      <Tag
                        color={quickWatchSignals.length === 0 ? "blue" : "default"}
                        className="triage-sentinel-scope-tag"
                        data-testid="sentinel-quick-sig-all"
                        onClick={() => setQuickWatchSignals([])}
                      >
                        全部 6 路
                      </Tag>
                      <Tag
                        color={quickWatchSignals.length === 1 && quickWatchSignals[0] === "S1" ? "purple" : "default"}
                        className="triage-sentinel-scope-tag"
                        data-testid="sentinel-quick-sig-s1only"
                        onClick={() => setQuickWatchSignals(["S1"])}
                      >
                        仅 S1 指数改表
                      </Tag>
                      {SENTINEL_SIGNAL_OPTIONS.map((opt) => {
                        const selected = quickWatchSignals.includes(opt.value);
                        return (
                          <Tag
                            key={opt.value}
                            color={selected ? "purple" : "default"}
                            className="triage-sentinel-scope-tag"
                            data-testid={`sentinel-quick-sig-${opt.value}`}
                            onClick={() => {
                              const nextSigs = toggleInOrder(
                                quickWatchSignals,
                                opt.value,
                                SENTINEL_SIGNAL_OPTIONS.map((x) => x.value)
                              );
                              setQuickWatchSignals(nextSigs);
                              if (nextSigs.length > 0 && !nextSigs.includes("S1")) {
                                setQuickWatchConstituents([]);
                              }
                            }}
                          >
                            {opt.label}
                          </Tag>
                        );
                      })}
                    </Space>
                  </div>

                  {quickHasS1 && !quickOnlyHL ? (
                    <div className="triage-sentinel-scope-row triage-sentinel-scope-col">
                      <span className="triage-sentinel-scope-label">
                        S1 重点成分源（不选=全成分，支持任意输入如 BinanceFutures）：
                      </span>
                      <Select
                        mode="tags"
                        size="small"
                        allowClear
                        style={{ width: "100%" }}
                        data-testid="sentinel-quick-constituents-select"
                        placeholder="输入如 BinanceFutures / BitgetFutures，或点选下方实时成分"
                        value={quickWatchConstituents}
                        onChange={(vals) => setQuickWatchConstituents(dedupeNormalizedConstituents(vals))}
                        options={quickConstituentChipInfo.chips.map((c) => ({
                          value: c.key,
                          label: c.weightPct !== null ? `${c.key} (${fmtChipWeightPct(c.weightPct)})` : c.key
                        }))}
                      />
                      <div className="triage-sentinel-chip-bar" data-testid="sentinel-quick-constituent-chips">
                        <Typography.Text type="secondary" style={{ fontSize: 11 }}>
                          {quickConstituentChipInfo.isLive ? "实时成分：" : "常用成分："}
                        </Typography.Text>
                        {quickConstituentChipInfo.chips.map((chip) => {
                          const picked = quickWatchConstituents.includes(chip.key);
                          const wText = fmtChipWeightPct(chip.weightPct);
                          return (
                            <Tag
                              key={chip.key}
                              color={picked ? "gold" : chip.weightPct === 0 ? "volcano" : "default"}
                              className="triage-sentinel-scope-tag"
                              data-testid={`sentinel-quick-chip-${chip.key}`}
                              onClick={() => {
                                setQuickWatchConstituents((prev) =>
                                  prev.includes(chip.key)
                                    ? prev.filter((k) => k !== chip.key)
                                    : [...prev, chip.key]
                                );
                              }}
                            >
                              {chip.key}
                              {wText ? ` ${wText}` : ""}
                            </Tag>
                          );
                        })}
                      </div>
                    </div>
                  ) : null}
                </div>
              ) : null}
            </div>
          </Space>
        </Card>

        {radar ? (
          <Card
            size="small"
            data-testid="sentinel-radar-card"
            title={
              <Space size={6}>
                <RadarChartOutlined />
                <span>全市场改表雷达 · 自动热池</span>
              </Space>
            }
            extra={
              <Space size={8}>
                <Typography.Text type="secondary" style={{ fontSize: 11 }}>
                  {radar.enabled ? `扫描 ${radar.tracked_symbol_count} 币` : "已关闭"}
                </Typography.Text>
                <Switch
                  size="small"
                  aria-label="全市场指数改表雷达总开关"
                  data-testid="sentinel-radar-switch"
                  checked={radar.enabled}
                  loading={radarBusy}
                  disabled={radarBusy || busySymbol !== null}
                  onChange={(checked) => void onToggleRadar?.(checked)}
                />
              </Space>
            }
          >
            {!radar.enabled ? (
              <Typography.Text type="secondary" style={{ fontSize: 12 }}>
                已关闭全市场 5s 指数阶跃雷达与 30s 自动热池留底；开启后自动捕获冷门/突袭改表起爆点。
              </Typography.Text>
            ) : (
              <Space direction="vertical" size={8} style={{ width: "100%" }}>
                {onChangeRadarP0Mode ? (
                  <div
                    data-testid="sentinel-radar-p0-mode-bar"
                    style={{
                      display: "flex",
                      flexDirection: "column",
                      gap: 4,
                      padding: "6px 8px",
                      borderRadius: 6,
                      background: "var(--ant-color-fill-quaternary, rgba(128,128,128,0.06))"
                    }}
                  >
                    <Space size={8} wrap style={{ justifyContent: "space-between", width: "100%" }}>
                      <Typography.Text style={{ fontSize: 12, fontWeight: 500 }}>
                        雷达 P0 范围
                      </Typography.Text>
                      <Segmented
                        size="small"
                        data-testid="sentinel-radar-p0-mode-segmented"
                        options={RADAR_P0_MODE_OPTIONS}
                        value={radar.p0_mode ?? "actionable_only"}
                        disabled={radarBusy || busySymbol !== null}
                        onChange={(val) =>
                          void onChangeRadarP0Mode(val as ArbSentinelRadarP0Mode)
                        }
                      />
                    </Space>
                    <Typography.Text type="secondary" style={{ fontSize: 11 }}>
                      {RADAR_P0_MODE_HINTS[radar.p0_mode ?? "actionable_only"]}
                    </Typography.Text>
                  </div>
                ) : null}

                {radar.storm_paused_exchanges.length > 0 ? (
                  <Tag color="orange" style={{ marginInlineEnd: 0 }}>
                    风暴熔断暂停：{radar.storm_paused_exchanges.map(exShort).join(" / ")}
                  </Tag>
                ) : null}

                {radar.hotlist.length === 0 ? (
                  <Typography.Text type="secondary" style={{ fontSize: 12 }}>
                    全市场 5s 指数阶跃扫描中（当前无满足孤岛/高溢价前兆的自动热池标的）。
                  </Typography.Text>
                ) : (
                  <div className="triage-radar-hotlist">
                    {radar.hotlist.map((entry) => {
                      const rowBusy = busySymbol === entry.symbol;
                      return (
                        <div
                          key={entry.symbol}
                          className="triage-radar-hotlist-row"
                          data-testid={`sentinel-hotlist-row-${entry.symbol}`}
                        >
                          <div className="triage-radar-hotlist-main">
                            <Space size={4} wrap>
                              <strong>{entry.symbol}</strong>
                              {entry.reasons.slice(0, 3).map((r) => (
                                <Tag
                                  key={r}
                                  color={radarReasonTagColor(r)}
                                  style={{ marginInlineEnd: 0, fontSize: 11 }}
                                >
                                  {r}
                                </Tag>
                              ))}
                              <Typography.Text type="secondary" style={{ fontSize: 11 }}>
                                留底 {entry.constituents_ready_count}所
                              </Typography.Text>
                            </Space>
                          </div>
                          <div className="triage-radar-hotlist-actions">
                            <Button
                              size="small"
                              type="link"
                              style={{ paddingInline: 4, height: "auto", fontSize: 12 }}
                              data-testid={`sentinel-hotlist-promote-${entry.symbol}`}
                              loading={rowBusy}
                              disabled={busySymbol !== null || radarBusy || activeCount >= maxSymbols}
                              onClick={() => void onUpsert({ symbol: entry.symbol, enabled: true })}
                            >
                              转固定
                            </Button>
                            <Button
                              size="small"
                              type="link"
                              danger
                              icon={<AudioMutedOutlined />}
                              style={{ paddingInline: 4, height: "auto", fontSize: 12 }}
                              data-testid={`sentinel-hotlist-mute-${entry.symbol}`}
                              loading={rowBusy}
                              disabled={busySymbol !== null || radarBusy}
                              onClick={() => void onMuteRadarSymbol?.(entry.symbol)}
                            >
                              静音24h
                            </Button>
                          </div>
                        </div>
                      );
                    })}
                  </div>
                )}

                {radar.recent_alerts.length > 0 ? (
                  <div className="triage-radar-last-line" data-testid="sentinel-radar-last-alert">
                    <Tag
                      color={radar.recent_alerts[0].level === "urgent" ? "red" : "blue"}
                      style={{ marginInlineEnd: 4 }}
                    >
                      {radar.recent_alerts[0].level === "urgent" ? "P0" : "P1"}
                    </Tag>
                    <span className="triage-mono" style={{ marginRight: 4 }}>
                      {formatShortTime(radar.recent_alerts[0].sent_at)}
                    </span>
                    <span>{radar.recent_alerts[0].title}</span>
                  </div>
                ) : null}
              </Space>
            )}
          </Card>
        ) : null}

        {sortedItems.length === 0 ? (
          <Empty
            image={Empty.PRESENTED_IMAGE_SIMPLE}
            description="当前无在盯标的。可在上方输入币种开启，或在研判页点击「开启变盘哨兵」一键布控。"
          />
        ) : (
          sortedItems.map((item) => {
            const rt = item.runtime;
            const isBusy = busySymbol === item.symbol;
            const isAdvOpen = Boolean(expandedAdv[item.symbol]);
            const draft = drafts[item.symbol] ?? {
              weight_drop_pct: item.config.weight_drop_pct,
              spot_warn_drop_pct: item.config.spot_warn_drop_pct,
              spot_crash_drop_pct: item.config.spot_crash_drop_pct,
              snipe_max_spread_pct: item.config.snipe_max_spread_pct,
              watch_exchanges: [...(item.config.watch_exchanges ?? [])],
              watch_signals: [...(item.config.watch_signals ?? [])],
              watch_constituents: [...(item.config.watch_constituents ?? [])]
            };
            const itemWatchExchanges = item.config.watch_exchanges ?? [];
            const itemWatchSignals = item.config.watch_signals ?? [];
            const itemWatchConstituents = item.config.watch_constituents ?? [];
            const itemWatchConstituentSet = new Set(itemWatchConstituents);
            const itemIsCompScoped = itemWatchExchanges.length > 0 || itemWatchConstituents.length > 0;
            const allCompEntries = Object.entries(rt.constituents || {});
            const scopedCompEntries =
              itemWatchExchanges.length > 0
                ? allCompEntries.filter(([ex]) => itemWatchExchanges.includes(ex.toLowerCase()))
                : allCompEntries;
            const compEntries = scopedCompEntries.length > 0 ? scopedCompEntries : allCompEntries;
            const dwEntries = DW_EXCHANGE_ORDER.filter((ex) => Boolean(rt.dw_status?.[ex]));
            const draftHasS1 = draft.watch_signals.length === 0 || draft.watch_signals.includes("S1");
            const draftOnlyHL =
              draft.watch_exchanges.length === 1 && draft.watch_exchanges[0] === "hyperliquid";
            const draftChipInfo = isAdvOpen
              ? resolveConstituentChips(
                  draft.watch_exchanges,
                  rt.constituents,
                  currentSymbol && item.symbol === currentSymbol ? currentIndexConstituentsByExchange : null
                )
              : null;

            return (
              <Card
                key={item.symbol}
                size="small"
                className="triage-sentinel-card"
                data-testid={`sentinel-card-${item.symbol}`}
                title={
                  <Space size={6} wrap>
                    <strong>{item.symbol}</strong>
                    {item.enabled ? (
                      rt.initialized ? (
                        <Tag color="red">运行中 ({rt.perp_count}所)</Tag>
                      ) : (
                        <Tag color="processing">首拍建线中…</Tag>
                      )
                    ) : (
                      <Tag color="default">已暂停</Tag>
                    )}
                    {currentSymbol && item.symbol === currentSymbol ? (
                      <Tag color="blue">当前标的</Tag>
                    ) : null}
                    {itemWatchExchanges.length > 0 ||
                    itemWatchSignals.length > 0 ||
                    itemWatchConstituents.length > 0 ? (
                      <span
                        className="triage-sentinel-scope-badges"
                        data-testid={`sentinel-scope-badges-${item.symbol}`}
                      >
                        {itemWatchExchanges.length > 0 ? (
                          <Tag color="cyan" style={{ marginInlineEnd: 0 }}>
                            仅 {itemWatchExchanges.map(exShort).join("/")}
                          </Tag>
                        ) : null}
                        {itemWatchSignals.length > 0 ? (
                          <Tag color="purple" style={{ marginInlineEnd: 0 }}>
                            {itemWatchSignals.length === 1
                              ? `仅 ${itemWatchSignals[0]}`
                              : itemWatchSignals.join("+")}
                          </Tag>
                        ) : null}
                        {itemWatchConstituents.length > 0 ? (
                          <Tag color="gold" style={{ marginInlineEnd: 0 }}>
                            关注: {itemWatchConstituents.join(", ")}
                          </Tag>
                        ) : null}
                      </span>
                    ) : null}
                  </Space>
                }
                extra={
                  <Space size={6}>
                    <Button
                      size="small"
                      icon={<SyncOutlined />}
                      data-testid={`sentinel-reset-${item.symbol}`}
                      loading={isBusy}
                      disabled={busySymbol !== null}
                      onClick={() => void onUpsert({ symbol: item.symbol, enabled: true, reset_baseline: true })}
                    >
                      重置基线
                    </Button>
                    <Button
                      size="small"
                      danger
                      icon={<DeleteOutlined />}
                      data-testid={`sentinel-delete-${item.symbol}`}
                      loading={isBusy}
                      disabled={busySymbol !== null}
                      onClick={() => void handleDeleteItem(item.symbol)}
                    >
                      关闭
                    </Button>
                  </Space>
                }
              >
                <div className="triage-sentinel-meta">
                  <div>
                    <Typography.Text type="secondary">孤岛现货：</Typography.Text>
                    {rt.isolated_spots.length > 0 ? (
                      <Space size={4} wrap>
                        {rt.isolated_spots.map((iso) => (
                          <Tag
                            key={iso.exchange}
                            color={
                              iso.from_base_pct !== null && iso.from_base_pct <= -item.config.spot_warn_drop_pct
                                ? "red"
                                : "orange"
                            }
                            style={{ marginInlineEnd: 0 }}
                          >
                            {exShort(iso.exchange)} {fmtPx(iso.price)} (基线 {fmtPx(iso.baseline)} ·{" "}
                            {fmtSignedPct(iso.from_base_pct, 1)})
                          </Tag>
                        ))}
                      </Space>
                    ) : (
                      <Typography.Text className="triage-mono">
                        暂无孤岛现货{rt.perp_median_price ? `（合约中位 ${fmtPx(rt.perp_median_price)}）` : ""}
                      </Typography.Text>
                    )}
                  </div>

                  <div>
                    <Typography.Text type="secondary">Top 回归对：</Typography.Text>
                    {rt.top_regression_pairs.length > 0 ? (
                      <Space size={4} wrap>
                        {rt.top_regression_pairs.slice(0, 2).map((p) => (
                          <Tag key={`${p.long_exchange}-${p.short_exchange}`} color="green" style={{ marginInlineEnd: 0 }}>
                            多{exShort(p.long_exchange)}/空{exShort(p.short_exchange)} {fmtSignedPct(p.open_spread_pct)}
                          </Tag>
                        ))}
                      </Space>
                    ) : (
                      <Typography.Text type="secondary">—</Typography.Text>
                    )}
                  </div>

                  {dwEntries.length > 0 ? (
                    <div>
                      <Typography.Text type="secondary">5 所充提：</Typography.Text>
                      <Space size={4} wrap>
                        {dwEntries.map((ex) => {
                          const meta = dwTagMeta(rt.dw_status[ex]);
                          return (
                            <Tag key={ex} color={meta.color} style={{ marginInlineEnd: 0 }}>
                              {exShort(ex)} {meta.text}
                            </Tag>
                          );
                        })}
                      </Space>
                    </div>
                  ) : null}

                  {compEntries.length > 0 ? (
                    <div className="triage-mono" style={{ fontSize: 11 }}>
                      <Typography.Text type="secondary">
                        {itemWatchExchanges.length > 0 ? "定向权重：" : "5 所权重："}
                      </Typography.Text>
                      {compEntries.map(([ex, weights], exIdx) => {
                        const sortedW = Object.entries(weights).sort(
                          (a, b) => b[1] - a[1] || a[0].localeCompare(b[0])
                        );
                        const shownW = itemIsCompScoped ? sortedW : sortedW.slice(0, 3);
                        return (
                          <span key={ex}>
                            {exIdx > 0 ? " · " : ""}
                            {exShort(ex)}(
                            {shownW.map(([src, w], wIdx) => {
                              const isWatched = itemWatchConstituentSet.has(src);
                              return (
                                <span
                                  key={src}
                                  className={isWatched ? "triage-sentinel-watched-src" : undefined}
                                >
                                  {wIdx > 0 ? "/" : ""}
                                  {src}:{w.toFixed(0)}%
                                </span>
                              );
                            })}
                            )
                          </span>
                        );
                      })}
                    </div>
                  ) : null}

                  {rt.recent_alerts.length > 0 ? (
                    <div className="triage-sentinel-alerts">
                      <Typography.Text type="secondary" style={{ fontSize: 11 }}>
                        最近告警：
                      </Typography.Text>
                      {rt.recent_alerts.slice(0, 3).map((al, idx) => (
                        <div key={`${al.code}-${al.sent_at}-${idx}`} className="triage-sentinel-alert-row">
                          <Tag color={al.level === "urgent" ? "red" : "blue"} style={{ marginInlineEnd: 4 }}>
                            {al.level === "urgent" ? "P0" : "P1"}
                          </Tag>
                          <span className="triage-mono" style={{ marginRight: 4 }}>
                            {formatShortTime(al.sent_at)}
                          </span>
                          <span>{al.title}</span>
                        </div>
                      ))}
                    </div>
                  ) : null}

                  <div className="triage-sentinel-adv-wrap">
                    <Button
                      size="small"
                      type="link"
                      style={{ paddingInline: 0, height: "auto", fontSize: 12 }}
                      data-testid={`sentinel-adv-toggle-${item.symbol}`}
                      icon={isAdvOpen ? <CaretDownOutlined /> : <CaretRightOutlined />}
                      onClick={() => toggleAdvanced(item)}
                    >
                      范围与高级阈值（交易所 / 信号 / 成分 / 4 项参数）
                    </Button>
                    {isAdvOpen ? (
                      <div className="triage-sentinel-adv-grid" data-testid={`sentinel-adv-panel-${item.symbol}`}>
                        <div
                          className="triage-sentinel-scope-box"
                          style={{ gridColumn: "1 / -1" }}
                          data-testid={`sentinel-draft-scope-${item.symbol}`}
                        >
                          <div className="triage-sentinel-scope-row">
                            <span className="triage-sentinel-scope-label">监控交易所：</span>
                            <Space size={4} wrap>
                              {SENTINEL_EXCHANGE_OPTIONS.map((opt) => {
                                const selected = draft.watch_exchanges.includes(opt.value);
                                return (
                                  <Tag
                                    key={opt.value}
                                    color={selected ? "cyan" : "default"}
                                    className="triage-sentinel-scope-tag"
                                    data-testid={`sentinel-draft-ex-${item.symbol}-${opt.value}`}
                                    onClick={() =>
                                      updateDraftScope(item.symbol, {
                                        watch_exchanges: toggleInOrder(
                                          draft.watch_exchanges,
                                          opt.value,
                                          SENTINEL_EXCHANGE_OPTIONS.map((x) => x.value)
                                        )
                                      })
                                    }
                                  >
                                    {opt.label}
                                  </Tag>
                                );
                              })}
                              {draft.watch_exchanges.length > 0 ? (
                                <Button
                                  size="small"
                                  type="link"
                                  style={{ paddingInline: 4, height: "auto", fontSize: 11 }}
                                  data-testid={`sentinel-draft-ex-clear-${item.symbol}`}
                                  onClick={() => updateDraftScope(item.symbol, { watch_exchanges: [] })}
                                >
                                  清空=全所
                                </Button>
                              ) : (
                                <Typography.Text type="secondary" style={{ fontSize: 11 }}>
                                  全所
                                </Typography.Text>
                              )}
                            </Space>
                          </div>

                          <div className="triage-sentinel-scope-row">
                            <span className="triage-sentinel-scope-label">信号路数：</span>
                            <Space size={4} wrap>
                              <Tag
                                color={draft.watch_signals.length === 0 ? "blue" : "default"}
                                className="triage-sentinel-scope-tag"
                                data-testid={`sentinel-draft-sig-all-${item.symbol}`}
                                onClick={() => updateDraftScope(item.symbol, { watch_signals: [] })}
                              >
                                全部 6 路
                              </Tag>
                              <Tag
                                color={
                                  draft.watch_signals.length === 1 && draft.watch_signals[0] === "S1"
                                    ? "purple"
                                    : "default"
                                }
                                className="triage-sentinel-scope-tag"
                                data-testid={`sentinel-draft-sig-s1only-${item.symbol}`}
                                onClick={() => updateDraftScope(item.symbol, { watch_signals: ["S1"] })}
                              >
                                仅 S1 指数改表
                              </Tag>
                              {SENTINEL_SIGNAL_OPTIONS.map((opt) => {
                                const selected = draft.watch_signals.includes(opt.value);
                                return (
                                  <Tag
                                    key={opt.value}
                                    color={selected ? "purple" : "default"}
                                    className="triage-sentinel-scope-tag"
                                    data-testid={`sentinel-draft-sig-${item.symbol}-${opt.value}`}
                                    onClick={() =>
                                      updateDraftScope(item.symbol, {
                                        watch_signals: toggleInOrder(
                                          draft.watch_signals,
                                          opt.value,
                                          SENTINEL_SIGNAL_OPTIONS.map((x) => x.value)
                                        )
                                      })
                                    }
                                  >
                                    {opt.label}
                                  </Tag>
                                );
                              })}
                            </Space>
                          </div>

                          {draftHasS1 && !draftOnlyHL && draftChipInfo ? (
                            <div className="triage-sentinel-scope-row triage-sentinel-scope-col">
                              <span className="triage-sentinel-scope-label">
                                S1 重点成分源（清空即恢复全成分）：
                              </span>
                              <Select
                                mode="tags"
                                size="small"
                                allowClear
                                style={{ width: "100%" }}
                                data-testid={`sentinel-draft-constituents-${item.symbol}`}
                                placeholder="输入如 BinanceFutures / BitgetFutures，或点选下方成分"
                                value={draft.watch_constituents}
                                onChange={(vals) =>
                                  updateDraftScope(item.symbol, {
                                    watch_constituents: dedupeNormalizedConstituents(vals)
                                  })
                                }
                                options={draftChipInfo.chips.map((c) => ({
                                  value: c.key,
                                  label: c.weightPct !== null ? `${c.key} (${fmtChipWeightPct(c.weightPct)})` : c.key
                                }))}
                              />
                              <div className="triage-sentinel-chip-bar">
                                <Typography.Text type="secondary" style={{ fontSize: 11 }}>
                                  {draftChipInfo.isLive ? "实时成分：" : "常用成分："}
                                </Typography.Text>
                                {draftChipInfo.chips.map((chip) => {
                                  const picked = draft.watch_constituents.includes(chip.key);
                                  const wText = fmtChipWeightPct(chip.weightPct);
                                  return (
                                    <Tag
                                      key={chip.key}
                                      color={picked ? "gold" : chip.weightPct === 0 ? "volcano" : "default"}
                                      className="triage-sentinel-scope-tag"
                                      data-testid={`sentinel-draft-chip-${item.symbol}-${chip.key}`}
                                      onClick={() =>
                                        updateDraftScope(item.symbol, {
                                          watch_constituents: draft.watch_constituents.includes(chip.key)
                                            ? draft.watch_constituents.filter((k) => k !== chip.key)
                                            : [...draft.watch_constituents, chip.key]
                                        })
                                      }
                                    >
                                      {chip.key}
                                      {wText ? ` ${wText}` : ""}
                                    </Tag>
                                  );
                                })}
                              </div>
                            </div>
                          ) : null}
                        </div>
                        <label className="triage-field">
                          <span>指数权重变动 (%)</span>
                          <InputNumber
                            size="small"
                            min={0.5}
                            max={50}
                            step={0.5}
                            style={{ width: "100%" }}
                            aria-label={`${item.symbol} 指数权重变动阈值`}
                            value={draft.weight_drop_pct}
                            onChange={(v) => updateDraftField(item.symbol, "weight_drop_pct", v)}
                          />
                        </label>
                        <label className="triage-field">
                          <span>孤岛现货预警回落 (%)</span>
                          <InputNumber
                            size="small"
                            min={1}
                            max={80}
                            step={1}
                            style={{ width: "100%" }}
                            aria-label={`${item.symbol} 孤岛现货预警回落`}
                            value={draft.spot_warn_drop_pct}
                            onChange={(v) => updateDraftField(item.symbol, "spot_warn_drop_pct", v)}
                          />
                        </label>
                        <label className="triage-field">
                          <span>孤岛现货崩盘回落 (%)</span>
                          <InputNumber
                            size="small"
                            min={2}
                            max={90}
                            step={1}
                            style={{ width: "100%" }}
                            aria-label={`${item.symbol} 孤岛现货崩盘回落`}
                            value={draft.spot_crash_drop_pct}
                            onChange={(v) => updateDraftField(item.symbol, "spot_crash_drop_pct", v)}
                          />
                        </label>
                        <label className="triage-field">
                          <span>整点吃息价差上限 (%)</span>
                          <InputNumber
                            size="small"
                            min={0.2}
                            max={30}
                            step={0.5}
                            style={{ width: "100%" }}
                            aria-label={`${item.symbol} 整点吃息价差上限`}
                            value={draft.snipe_max_spread_pct}
                            onChange={(v) => updateDraftField(item.symbol, "snipe_max_spread_pct", v)}
                          />
                        </label>
                        <div style={{ gridColumn: "1 / -1", display: "flex", justifyContent: "flex-end" }}>
                          <Button
                            size="small"
                            type="primary"
                            data-testid={`sentinel-save-adv-${item.symbol}`}
                            loading={isBusy}
                            disabled={busySymbol !== null}
                            onClick={() => void handleSaveAdvanced(item)}
                          >
                            保存配置
                          </Button>
                        </div>
                      </div>
                    ) : null}
                  </div>
                </div>
              </Card>
            );
          })
        )}
      </Space>
    </Drawer>
  );
}
