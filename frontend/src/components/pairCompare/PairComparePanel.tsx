import {
  DeleteOutlined,
  FolderOpenOutlined,
  PlusOutlined,
  ReloadOutlined,
  SaveOutlined,
} from "@ant-design/icons";
import {
  Alert,
  Button,
  Checkbox,
  Dropdown,
  Input,
  InputNumber,
  Modal,
  Segmented,
  Select,
  Space,
  Tag,
  Typography,
  message,
  theme,
} from "antd";
import type { CSSProperties } from "react";
import { useCallback, useEffect, useMemo, useRef, useState, useSyncExternalStore } from "react";
import { fetchWebAstroCards, type WebAstroCard } from "../../api/astroCards";
import {
  deletePairSpreadCompareGroup,
  listPairSpreadCompareGroups,
  queryPairSpread,
  upsertPairSpreadCompareGroup,
} from "../../api/client";
import type {
  MarketType,
  PairCompareLayout,
  PairCompareScale,
  PairSpreadCompareGroup,
  PairSpreadLegQuery,
} from "../../api/types";
import type { AstroDraftRecord, TriageDossierResponse } from "../../api/triage";
import { AstroDraftDrawer } from "../triage/AstroDraftDrawer";
import {
  buildCanonicalRouteKey,
  getRouteLockVersion,
  isRouteInFlight,
  isRouteLockedUnknown,
  notifyQuickCreateOutcome,
  quickCreatePausedCard,
  subscribeRouteLocks,
} from "../triage/quickCreatePausedCard";
import { PairCompareCharts } from "./PairCompareCharts";
import {
  assignCompareColors,
  astroCardToCompareItem,
  buildCompareItemId,
  buildSinglePairUrlFromCompareItem,
  buildTriageQueryFromCompareItem,
  clampCompareHours,
  compareItemToPayload,
  computeSeriesStats,
  defaultIntervalForCompareHours,
  extractEffectiveSeries,
  formatCompareItemTitle,
  formatSignedPct,
  normalizeCompareInterval,
  normalizeCompareSymbol,
  payloadToCompareItem,
  presetToCompareItem,
} from "./math";
import {
  COMPARE_COLORS,
  COMPARE_EXCHANGE_LABELS,
  COMPARE_INTERVAL_OPTIONS,
  COMPARE_RANGES,
  MAX_COMPARE_GROUPS,
  MAX_COMPARE_ITEMS,
  MAX_CONCURRENT_COMPARE_QUERIES,
  MIN_COMPARE_ITEMS,
  SUPPORTED_COMPARE_EXCHANGES,
  type AlignedPoint,
  type CompareItem,
  type CompareSeriesState,
  type PairComparePanelProps,
} from "./types";
import "./pairCompare.css";

const EXCHANGE_OPTIONS = SUPPORTED_COMPARE_EXCHANGES.map((value) => ({
  value,
  label: COMPARE_EXCHANGE_LABELS[value] ?? value,
}));

function isAbortError(err: unknown): boolean {
  if (err instanceof DOMException && err.name === "AbortError") return true;
  if (err instanceof Error && err.name === "AbortError") return true;
  return false;
}

export function PairComparePanel({
  items,
  onItemsChange,
  savedPresets,
  hyperliquidMarkets,
  initialHours = 24,
  initialIntervalSeconds,
  initialLayout = "overlay",
  initialScale = "abs",
  initialShowDiffAB = false,
  onSyncUrlConfig,
  onOpenSinglePair,
}: PairComparePanelProps) {
  const { token } = theme.useToken();
  const [hours, setHours] = useState<number>(() => clampCompareHours(initialHours));
  const [intervalSeconds, setIntervalSeconds] = useState<number>(() =>
    normalizeCompareInterval(
      clampCompareHours(initialHours),
      initialIntervalSeconds ?? defaultIntervalForCompareHours(clampCompareHours(initialHours))
    )
  );
  const [layout, setLayout] = useState<PairCompareLayout>(initialLayout);
  const [scale, setScale] = useState<PairCompareScale>(initialScale);
  const [showDiffAB, setShowDiffAB] = useState<boolean>(initialShowDiffAB);
  const [seriesMap, setSeriesMap] = useState<Record<string, CompareSeriesState>>({});

  // 响应外部导航 / popstate 变更同步视图参数
  useEffect(() => {
    const nextH = clampCompareHours(initialHours);
    setHours((prev) => (prev === nextH ? prev : nextH));
    const nextIv = normalizeCompareInterval(nextH, initialIntervalSeconds ?? defaultIntervalForCompareHours(nextH));
    setIntervalSeconds((prev) => (prev === nextIv ? prev : nextIv));
    setLayout((prev) => (prev === initialLayout ? prev : initialLayout));
    setScale((prev) => (prev === initialScale ? prev : initialScale));
    setShowDiffAB((prev) => (prev === initialShowDiffAB ? prev : initialShowDiffAB));
  }, [initialHours, initialIntervalSeconds, initialLayout, initialScale, initialShowDiffAB]);

  // 云端对比组
  const [cloudGroups, setCloudGroups] = useState<PairSpreadCompareGroup[]>([]);
  const [groupsError, setGroupsError] = useState("");
  const [saveGroupOpen, setSaveGroupOpen] = useState(false);
  const [saveGroupName, setSaveGroupName] = useState("");
  const [activeGroupId, setActiveGroupId] = useState<string | null>(null);
  const [saveGroupBusy, setSaveGroupBusy] = useState(false);

  // 手动添加交易对弹窗
  const [addOpen, setAddOpen] = useState(false);
  const [addLeg1Ex, setAddLeg1Ex] = useState("gate");
  const [addLeg1Mt, setAddLeg1Mt] = useState<MarketType>("future");
  const [addLeg1Dex, setAddLeg1Dex] = useState("");
  const [addLeg1Sym, setAddLeg1Sym] = useState("");
  const [addLeg2Ex, setAddLeg2Ex] = useState("binance");
  const [addLeg2Mt, setAddLeg2Mt] = useState<MarketType>("future");
  const [addLeg2Dex, setAddLeg2Dex] = useState("");
  const [addLeg2Sym, setAddLeg2Sym] = useState("");
  const [addMult, setAddMult] = useState<number>(1);
  const [sameSymbolAdd, setSameSymbolAdd] = useState(true);

  // 从已保存勾选弹窗
  const [presetPickerOpen, setPresetPickerOpen] = useState(false);
  const [presetSelectedIds, setPresetSelectedIds] = useState<string[]>([]);

  // 导入持仓卡弹窗
  const [holdingModalOpen, setHoldingModalOpen] = useState(false);
  const [holdingLoading, setHoldingLoading] = useState(false);
  const [holdingCards, setHoldingCards] = useState<WebAstroCard[]>([]);
  const [holdingSelectedIds, setHoldingSelectedIds] = useState<string[]>([]);
  const [holdingError, setHoldingError] = useState("");

  // 一键直建暂停卡状态与按需展开抽屉
  const [qcStateById, setQcStateById] = useState<Record<string, "creating" | "created" | "unknown">>({});
  const qcTimersRef = useRef<Map<string, ReturnType<typeof setTimeout>>>(new Map());
  const routeLockVersion = useSyncExternalStore(
    subscribeRouteLocks,
    getRouteLockVersion,
    getRouteLockVersion
  );
  const [qcDrawer, setQcDrawer] = useState<{
    open: boolean;
    dossier: TriageDossierResponse | null;
    initialDraft: AstroDraftRecord | null;
    brakeReasons: string[];
  }>({ open: false, dossier: null, initialDraft: null, brakeReasons: [] });

  useEffect(() => {
    const timers = qcTimersRef.current;
    return () => {
      timers.forEach((t) => clearTimeout(t));
      timers.clear();
    };
  }, []);

  const handleQuickCreateFromCompare = useCallback(async (item: CompareItem) => {
    const query = buildTriageQueryFromCompareItem(item);
    const routeKey = buildCanonicalRouteKey(query);
    if (isRouteLockedUnknown(routeKey)) {
      notifyQuickCreateOutcome({
        status: "unknown_locked",
        routeKey,
        message: "提交结果未明，请先去卡片配置核对，切勿盲目连点重提",
      });
      setQcStateById((prev) => ({ ...prev, [routeKey]: "unknown" }));
      return;
    }
    const prevTimer = qcTimersRef.current.get(routeKey);
    if (prevTimer) {
      clearTimeout(prevTimer);
      qcTimersRef.current.delete(routeKey);
    }
    setQcStateById((prev) => ({ ...prev, [routeKey]: "creating" }));
    const outcome = await quickCreatePausedCard(query);
    if (outcome.status === "created") {
      setQcStateById((prev) => ({ ...prev, [routeKey]: "created" }));
      const timer = setTimeout(() => {
        qcTimersRef.current.delete(routeKey);
        setQcStateById((prev) => {
          if (prev[routeKey] !== "created") return prev;
          const next = { ...prev };
          delete next[routeKey];
          return next;
        });
      }, 6000);
      qcTimersRef.current.set(routeKey, timer);
    } else if (outcome.status === "unknown_locked") {
      setQcStateById((prev) => ({ ...prev, [routeKey]: "unknown" }));
    } else if (outcome.status !== "locked_in_flight") {
      setQcStateById((prev) => {
        if (!prev[routeKey]) return prev;
        const next = { ...prev };
        delete next[routeKey];
        return next;
      });
    }
    notifyQuickCreateOutcome(outcome, {
      onExpandDrawer: (dos, draft, brakeReasons) => {
        setQcDrawer({ open: true, dossier: dos, initialDraft: draft, brakeReasons });
      },
    });
  }, []);

  const requestSeqRef = useRef(0);
  const abortRef = useRef<AbortController | null>(null);
  const itemFetchSeqRef = useRef<Record<string, number>>({});

  // 同步外层 URL 变化
  useEffect(() => {
    if (onSyncUrlConfig) {
      onSyncUrlConfig({ items, hours, intervalSeconds, layout, scale, showDiffAB });
    }
  }, [items, hours, intervalSeconds, layout, scale, showDiffAB, onSyncUrlConfig]);

  // 初次加载云端对比组
  const refreshCloudGroups = useCallback(async () => {
    try {
      const list = await listPairSpreadCompareGroups();
      setCloudGroups(list);
      setGroupsError("");
    } catch (err: unknown) {
      setGroupsError(err instanceof Error ? err.message : "加载云端对比组失败");
    }
  }, []);

  useEffect(() => {
    void refreshCloudGroups();
  }, [refreshCloudGroups]);

  // 清理未完成的并发请求
  useEffect(() => {
    return () => {
      abortRef.current?.abort();
    };
  }, []);

  const fetchOneItem = useCallback(
    async (item: CompareItem, targetHours: number, targetInterval: number, signal: AbortSignal, batchSeq: number) => {
      const localSeq = (itemFetchSeqRef.current[item.id] ?? 0) + 1;
      itemFetchSeqRef.current[item.id] = localSeq;
      setSeriesMap((prev) => ({
        ...prev,
        [item.id]: { status: "loading", result: prev[item.id]?.result ?? null, error: "" },
      }));
      try {
        const res = await queryPairSpread(
          {
            leg1_exchange: item.leg1.exchange,
            leg1_symbol: item.leg1.symbol,
            leg1_market_type: item.leg1.market_type,
            leg1_dex: item.leg1.dex ?? undefined,
            leg2_exchange: item.leg2.exchange,
            leg2_symbol: item.leg2.symbol,
            leg2_market_type: item.leg2.market_type,
            leg2_dex: item.leg2.dex ?? undefined,
            hours: targetHours,
            interval_seconds: targetInterval,
            leg2_multiplier: item.leg2_multiplier,
            include_current: true,
            include_series: true,
            include_open_interest: false,
            include_funding: false,
            include_hourly_volume: false,
          },
          signal
        );
        if (signal.aborted) return;
        if (batchSeq !== requestSeqRef.current || itemFetchSeqRef.current[item.id] !== localSeq) return;
        setSeriesMap((prev) => ({
          ...prev,
          [item.id]: { status: "ready", result: res, error: "" },
        }));
      } catch (err: unknown) {
        if (isAbortError(err) || signal.aborted) return;
        if (batchSeq !== requestSeqRef.current || itemFetchSeqRef.current[item.id] !== localSeq) return;
        const msg = err instanceof Error ? err.message : "查询失败";
        setSeriesMap((prev) => ({
          ...prev,
          [item.id]: { status: "error", result: null, error: msg },
        }));
      }
    },
    []
  );

  const itemsQueryKey = useMemo(() => items.map((it) => it.id).join("||"), [items]);
  const itemsRef = useRef(items);
  itemsRef.current = items;

  const fetchAll = useCallback(
    async (targetItems: CompareItem[], targetHours: number, targetInterval: number) => {
      abortRef.current?.abort();
      const controller = new AbortController();
      abortRef.current = controller;
      const batchSeq = requestSeqRef.current + 1;
      requestSeqRef.current = batchSeq;

      const aliveIds = new Set(targetItems.map((it) => it.id));
      setSeriesMap((prev) => {
        const next: Record<string, CompareSeriesState> = {};
        for (const key of Object.keys(prev)) {
          if (aliveIds.has(key)) next[key] = prev[key];
        }
        return next;
      });

      if (targetItems.length === 0) return;

      // 受控并发池（最多 3 条并发，避免瞬间打爆上游限频）
      let cursor = 0;
      const workerCount = Math.min(MAX_CONCURRENT_COMPARE_QUERIES, targetItems.length);
      const workers = Array.from({ length: workerCount }, async () => {
        while (cursor < targetItems.length && !controller.signal.aborted && requestSeqRef.current === batchSeq) {
          const idx = cursor;
          cursor += 1;
          const item = targetItems[idx];
          if (!item) continue;
          await fetchOneItem(item, targetHours, targetInterval, controller.signal, batchSeq);
        }
      });
      await Promise.all(workers);
    },
    [fetchOneItem]
  );

  useEffect(() => {
    void fetchAll(itemsRef.current, hours, intervalSeconds);
  }, [itemsQueryKey, hours, intervalSeconds, fetchAll]);

  const handleRetryOne = (item: CompareItem) => {
    const controller = abortRef.current ?? new AbortController();
    if (!abortRef.current) abortRef.current = controller;
    void fetchOneItem(item, hours, intervalSeconds, controller.signal, requestSeqRef.current);
  };

  const handleRangeSelect = (nextHours: number, nextInterval: number) => {
    setHours(nextHours);
    setIntervalSeconds(nextInterval);
  };

  const handleToggleVisible = (id: string) => {
    onItemsChange(items.map((it) => (it.id === id ? { ...it, visible: !it.visible } : it)));
  };

  const handleToggleReverse = (id: string) => {
    onItemsChange(items.map((it) => (it.id === id ? { ...it, reversed: !it.reversed } : it)));
  };

  const handleRemoveItem = (id: string) => {
    onItemsChange(assignCompareColors(items.filter((it) => it.id !== id)));
  };

  const appendItemsUnique = (incoming: CompareItem[]) => {
    const existingIds = new Set(items.map((it) => it.id));
    const added: CompareItem[] = [];
    for (const item of incoming) {
      if (existingIds.has(item.id)) continue;
      if (items.length + added.length >= MAX_COMPARE_ITEMS) break;
      existingIds.add(item.id);
      added.push(item);
    }
    if (!added.length) {
      message.info(items.length >= MAX_COMPARE_ITEMS ? `最多同时对比 ${MAX_COMPARE_ITEMS} 条交易对` : "所选交易对已在列表中");
      return;
    }
    onItemsChange(assignCompareColors([...items, ...added]));
    message.success(`已加入 ${added.length} 条交易对`);
  };

  const hlDexOptions = useMemo(() => {
    const opts = hyperliquidMarkets.map((m) => ({
      value: m.dex,
      label: m.dex === "main" ? m.full_name : `${m.dex} · ${m.full_name}`,
    }));
    return opts.length ? opts : [{ value: "main", label: "主站 (main)" }, { value: "xyz", label: "xyz" }, { value: "io", label: "io" }];
  }, [hyperliquidMarkets]);

  const handleConfirmAdd = () => {
    const effSym1 = normalizeCompareSymbol(addLeg1Sym, addLeg1Ex);
    const effSym2 = normalizeCompareSymbol(sameSymbolAdd ? addLeg1Sym : addLeg2Sym, addLeg2Ex);
    if (!effSym1 || !effSym2) {
      message.warning("请输入有效标的");
      return;
    }
    const mt1: MarketType = addLeg1Ex === "binance_alpha" ? "spot" : addLeg1Ex === "arcus" ? "future" : addLeg1Mt;
    const mt2: MarketType = addLeg2Ex === "binance_alpha" ? "spot" : addLeg2Ex === "arcus" ? "future" : addLeg2Mt;
    const leg1: PairSpreadLegQuery = {
      exchange: addLeg1Ex,
      market_type: mt1,
      symbol: effSym1,
      dex: addLeg1Ex === "hyperliquid" && mt1 === "future" ? (addLeg1Dex.trim().toLowerCase() || "main") : undefined,
    };
    const leg2: PairSpreadLegQuery = {
      exchange: addLeg2Ex,
      market_type: mt2,
      symbol: effSym2,
      dex: addLeg2Ex === "hyperliquid" && mt2 === "future" ? (addLeg2Dex.trim().toLowerCase() || "main") : undefined,
    };
    const mult = sameSymbolAdd ? 1 : (Number.isFinite(addMult) && addMult > 0 ? addMult : 1);
    const nextItem: CompareItem = {
      id: buildCompareItemId(leg1, leg2, mult),
      leg1,
      leg2,
      leg2_multiplier: mult,
      reversed: false,
      visible: true,
      color: COMPARE_COLORS[items.length % COMPARE_COLORS.length],
    };
    appendItemsUnique([nextItem]);
    setAddOpen(false);
    setAddLeg1Sym("");
    setAddLeg2Sym("");
    setAddMult(1);
  };

  const handleOpenHoldingModal = async () => {
    setHoldingModalOpen(true);
    setHoldingLoading(true);
    setHoldingError("");
    setHoldingSelectedIds([]);
    try {
      const resp = await fetchWebAstroCards({ state: "holding" });
      const legal = (resp.cards ?? []).filter((c) => c.holding && astroCardToCompareItem(c, 0) !== null);
      setHoldingCards(legal);
      setHoldingSelectedIds(legal.slice(0, Math.max(0, MAX_COMPARE_ITEMS - items.length)).map((c) => c.id || c.name));
    } catch (err: unknown) {
      setHoldingError(err instanceof Error ? err.message : "读取持仓卡片失败");
      setHoldingCards([]);
    } finally {
      setHoldingLoading(false);
    }
  };

  const handleConfirmHoldingImport = () => {
    const selectedSet = new Set(holdingSelectedIds);
    const converted = holdingCards
      .filter((c) => selectedSet.has(c.id || c.name))
      .map((c, idx) => astroCardToCompareItem(c, idx))
      .filter((x): x is CompareItem => x !== null);
    appendItemsUnique(converted);
    setHoldingModalOpen(false);
  };

  const handleConfirmPresetImport = () => {
    const selectedSet = new Set(presetSelectedIds);
    const converted = savedPresets
      .filter((p) => selectedSet.has(p.id))
      .map((p, idx) => presetToCompareItem(p, idx))
      .filter((x): x is CompareItem => x !== null);
    appendItemsUnique(converted);
    setPresetPickerOpen(false);
  };

  const handleSaveCloudGroup = async () => {
    if (items.length < MIN_COMPARE_ITEMS || items.length > MAX_COMPARE_ITEMS) {
      message.warning(`请保持 ${MIN_COMPARE_ITEMS}–${MAX_COMPARE_ITEMS} 条交易对后再保存对比组`);
      return;
    }
    const cleanName = saveGroupName.trim();
    if (!cleanName) {
      message.warning("请输入对比组名称");
      return;
    }
    setSaveGroupBusy(true);
    try {
      const id =
        activeGroupId && cloudGroups.some((g) => g.id === activeGroupId && g.name === cleanName)
          ? activeGroupId
          : `cmp_${Date.now().toString(36)}_${Math.random().toString(36).slice(2, 7)}`;
      const saved = await upsertPairSpreadCompareGroup({
        id,
        name: cleanName,
        items: items.map(compareItemToPayload),
        hours,
        intervalSeconds,
        layout,
        scale,
        showDiffAB,
        savedAt: new Date().toISOString(),
      });
      setActiveGroupId(saved.id);
      await refreshCloudGroups();
      setSaveGroupOpen(false);
      message.success(`已保存对比组「${saved.name}」`);
    } catch (err: unknown) {
      message.error(err instanceof Error ? err.message : "保存对比组失败");
    } finally {
      setSaveGroupBusy(false);
    }
  };

  const handleLoadCloudGroup = (group: PairSpreadCompareGroup) => {
    const nextItems = group.items.slice(0, MAX_COMPARE_ITEMS).map((it, idx) => payloadToCompareItem(it, idx));
    setActiveGroupId(group.id);
    setSaveGroupName(group.name);
    setHours(clampCompareHours(group.hours));
    setIntervalSeconds(normalizeCompareInterval(group.hours, group.intervalSeconds));
    setLayout(group.layout);
    setScale(group.scale);
    setShowDiffAB(group.showDiffAB);
    onItemsChange(nextItems);
    message.success(`已载入对比组「${group.name}」`);
  };

  const handleDeleteCloudGroup = async (groupId: string) => {
    try {
      await deletePairSpreadCompareGroup(groupId);
      if (activeGroupId === groupId) setActiveGroupId(null);
      await refreshCloudGroups();
      message.success("已删除对比组");
    } catch (err: unknown) {
      message.error(err instanceof Error ? err.message : "删除对比组失败");
    }
  };

  const effectiveMap = useMemo(() => {
    const out: Record<string, AlignedPoint[]> = {};
    for (const item of items) {
      out[item.id] = extractEffectiveSeries(seriesMap[item.id]?.result, item.reversed);
    }
    return out;
  }, [items, seriesMap]);

  const baseVisibleItem = useMemo(
    () => items.find((it) => it.visible && (effectiveMap[it.id]?.length ?? 0) > 0) ?? null,
    [items, effectiveMap]
  );
  const baseSeries = baseVisibleItem ? effectiveMap[baseVisibleItem.id] : null;

  const statsRows = useMemo(() => {
    return items.map((item) => {
      const state = seriesMap[item.id];
      const eff = effectiveMap[item.id] ?? [];
      const stats = computeSeriesStats(
        eff,
        state?.result,
        item.reversed,
        hours,
        baseSeries,
        Boolean(baseVisibleItem && baseVisibleItem.id === item.id),
        item.visible
      );
      return { item, state, stats };
    });
  }, [items, seriesMap, effectiveMap, hours, baseSeries, baseVisibleItem]);

  const bgLower = token.colorBgContainer.toLowerCase();
  const isDark = bgLower.startsWith("#1") || bgLower.startsWith("#0");
  const isQuiet = !isDark && (bgLower === "#f7f8f7" || token.colorPrimary.toLowerCase() === "#586b66");

  const themeVars = useMemo<CSSProperties>(
    () => ({
      ["--pc-card-bg" as string]: isDark ? "#141d2e" : "#ffffff",
      ["--pc-surface" as string]: isDark ? "#0e1625" : isQuiet ? "#f3f5f4" : "#f8fafc",
      ["--pc-border" as string]: isDark ? "#283956" : isQuiet ? "#d5ddd9" : "#d8e1ee",
      ["--pc-divider" as string]: isDark ? "#1f2e47" : isQuiet ? "#e4e9e6" : "#e5ebf3",
      ["--pc-hover-bg" as string]: isDark ? "rgba(148,163,184,0.16)" : "rgba(15,23,42,0.06)",
      ["--pc-text" as string]: isDark ? "#f1f5f9" : "#0f172a",
      ["--pc-muted" as string]: isDark ? "#94a3b8" : "#64748b",
      ["--pc-primary" as string]: isDark ? "#3b82f6" : token.colorPrimary,
      ["--pc-pos" as string]: isDark ? "#34d399" : "#15803d",
      ["--pc-neg" as string]: isDark ? "#fb7185" : "#dc2626",
      ["--pc-warn" as string]: isDark ? "#fbbf24" : "#b45309",
      ["--pc-danger" as string]: isDark ? "#f87171" : "#dc2626",
    }),
    [isDark, isQuiet, token.colorPrimary]
  );

  const intervalOptionsForHours = useMemo(
    () =>
      COMPARE_INTERVAL_OPTIONS.map((opt) => ({
        ...opt,
        disabled: hours > 168 && opt.value < 3_600,
      })),
    [hours]
  );

  const hintText =
    layout === "grid"
      ? "各图独立纵轴 · 悬停任意图同步全屏十字线"
      : scale === "abs"
        ? "绝对值同轴 · 直比高低与交叉点"
        : scale === "delta"
          ? "起点归零 · 识别共振与领先滞后"
          : "减各自窗口均值 · 看同步偏离程度";

  return (
    <div
      className="pair-compare-root"
      style={themeVars}
      data-testid="pair-compare-panel"
      data-theme={isDark ? "dark" : isQuiet ? "quiet" : "light"}
    >
      {/* 顶部工具条与胶囊栏 */}
      <div className="pair-compare-card">
        <div className="pair-compare-toolbar">
          <div className="pair-compare-toolbar-group">
            <Button
              size="small"
              icon={<PlusOutlined />}
              disabled={items.length >= MAX_COMPARE_ITEMS}
              onClick={() => setAddOpen(true)}
              data-testid="pair-compare-add-btn"
            >
              添加交易对
            </Button>
            <Button
              size="small"
              onClick={() => void handleOpenHoldingModal()}
              data-testid="pair-compare-import-holding-btn"
            >
              导入持仓
            </Button>
            <Button
              size="small"
              disabled={!savedPresets.length}
              onClick={() => {
                setPresetSelectedIds([]);
                setPresetPickerOpen(true);
              }}
              data-testid="pair-compare-import-presets-btn"
            >
              从已保存勾选 ({savedPresets.length})
            </Button>
            <Button
              size="small"
              icon={<SaveOutlined />}
              disabled={items.length < MIN_COMPARE_ITEMS}
              onClick={() => {
                if (!saveGroupName && activeGroupId) {
                  const found = cloudGroups.find((g) => g.id === activeGroupId);
                  if (found) setSaveGroupName(found.name);
                }
                setSaveGroupOpen(true);
              }}
              data-testid="pair-compare-save-group-btn"
            >
              保存对比组
            </Button>
            <Dropdown
              trigger={["click"]}
              menu={{
                items: cloudGroups.length
                  ? cloudGroups.map((g) => ({
                      key: g.id,
                      label: (
                        <div style={{ display: "flex", alignItems: "center", justifyContent: "space-between", gap: 12, minWidth: 180 }}>
                          <span onClick={() => handleLoadCloudGroup(g)}>
                            {g.name} ({g.items.length}对 · {g.hours >= 24 ? `${Math.round(g.hours / 24)}d` : `${g.hours}h`})
                          </span>
                          <DeleteOutlined
                            style={{ color: token.colorError }}
                            onClick={(e) => {
                              e.stopPropagation();
                              void handleDeleteCloudGroup(g.id);
                            }}
                          />
                        </div>
                      ),
                    }))
                  : [{ key: "empty", disabled: true, label: "暂无云端对比组" }],
              }}
            >
              <Button size="small" icon={<FolderOpenOutlined />} data-testid="pair-compare-groups-btn">
                对比组 ({cloudGroups.length}/{MAX_COMPARE_GROUPS})
              </Button>
            </Dropdown>
          </div>

          <div className="pair-compare-toolbar-group">
            <div className="pair-compare-range-group" role="group" aria-label="对比时间范围">
              {COMPARE_RANGES.map((r) => (
                <button
                  key={r.label}
                  type="button"
                  data-testid={`pair-compare-range-${r.label}`}
                  className={`pair-compare-range-btn${hours === r.hours ? " is-active" : ""}`}
                  onClick={() => handleRangeSelect(r.hours, r.intervalSeconds)}
                >
                  {r.label}
                </button>
              ))}
            </div>
            <Select
              size="small"
              aria-label="对比采样周期"
              style={{ width: 76 }}
              value={intervalSeconds}
              options={intervalOptionsForHours}
              onChange={(val) => setIntervalSeconds(val)}
            />
            <Button
              size="small"
              icon={<ReloadOutlined />}
              disabled={!items.length}
              onClick={() => void fetchAll(items, hours, intervalSeconds)}
              data-testid="pair-compare-refresh-btn"
            >
              刷新
            </Button>
          </div>
        </div>

        {groupsError ? <Alert type="warning" showIcon message={`云端对比组暂不可用：${groupsError}`} /> : null}

        {/* 已选交易对胶囊栏 */}
        <div className="pair-compare-chips" data-testid="pair-compare-chips">
          {items.map((item, idx) => {
            const st = seriesMap[item.id];
            const isErr = st?.status === "error";
            const isLoad = st?.status === "loading";
            return (
              <div
                key={item.id}
                className={`pair-compare-chip${item.visible ? "" : " is-hidden"}${isErr ? " is-error" : ""}`}
                data-testid={`pair-compare-chip-${idx}`}
              >
                <button
                  type="button"
                  className="pair-compare-chip-toggle"
                  onClick={() => handleToggleVisible(item.id)}
                  title="点击切换显隐"
                >
                  <span className="pair-compare-dot" style={{ background: item.color }} />
                  <span>{String.fromCharCode(65 + idx)} · {formatCompareItemTitle(item)}</span>
                </button>
                {isLoad ? <span className="pair-compare-hint">…</span> : null}
                {isErr ? (
                  <button
                    type="button"
                    className="pair-compare-chip-action is-danger"
                    title={`失败：${st.error}（点击重试）`}
                    onClick={() => handleRetryOne(item)}
                  >
                    ↻重试
                  </button>
                ) : null}
                <button
                  type="button"
                  className="pair-compare-chip-action"
                  title="买卖腿反向"
                  onClick={() => handleToggleReverse(item.id)}
                >
                  ⇄
                </button>
                <button
                  type="button"
                  className="pair-compare-chip-action is-danger"
                  title="移除该交易对"
                  onClick={() => handleRemoveItem(item.id)}
                >
                  ×
                </button>
              </div>
            );
          })}
          {items.length < MAX_COMPARE_ITEMS ? (
            <span className="pair-compare-hint">已选 {items.length}/{MAX_COMPARE_ITEMS}（支持 2–6 条同屏）</span>
          ) : (
            <Tag color="blue" style={{ margin: 0 }}>已满 6 条</Tag>
          )}
        </div>
      </div>

      {/* 主图表卡片 */}
      <div className="pair-compare-card">
        <div className="pair-compare-controls-bar">
          <Space size={8} wrap>
            <Segmented<PairCompareLayout>
              size="small"
              aria-label="对比视图模式"
              value={layout}
              onChange={(val) => setLayout(val)}
              options={[
                { label: "叠加同图", value: "overlay" },
                { label: "分格联动", value: "grid" },
              ]}
            />
            {layout === "overlay" ? (
              <Segmented<PairCompareScale>
                size="small"
                aria-label="纵轴对齐模式"
                value={scale}
                onChange={(val) => setScale(val)}
                options={[
                  { label: "绝对价差 %", value: "abs" },
                  { label: "起点归零 Δ%", value: "delta" },
                  { label: "去均值偏离", value: "demean" },
                ]}
              />
            ) : null}
          </Space>
          <Space size={10} wrap>
            {layout === "overlay" ? (
              <Checkbox
                checked={showDiffAB}
                onChange={(e) => setShowDiffAB(e.target.checked)}
                data-testid="pair-compare-diff-ab-toggle"
              >
                独立同轴 A−B 换腿差副图
              </Checkbox>
            ) : null}
            <span className="pair-compare-hint">{hintText}</span>
          </Space>
        </div>

        <PairCompareCharts
          items={items}
          seriesMap={seriesMap}
          effectiveMap={effectiveMap}
          hours={hours}
          intervalSeconds={intervalSeconds}
          layout={layout}
          scale={scale}
          showDiffAB={showDiffAB}
        />
      </div>

      {/* 底部同步对比决策表 */}
      <div className="pair-compare-card">
        <div className="pair-compare-toolbar">
          <Typography.Text strong style={{ fontSize: 13 }}>
            区间对比指标（与当前时间窗口 &amp; 正反向实时同步）
          </Typography.Text>
          <span className="pair-compare-hint">相关系数 r 以首条启用曲线为基准 · 净费率仅展示最新摘要</span>
        </div>
        <div className="pair-compare-table-wrap">
          <table className="pair-compare-table" data-testid="pair-compare-stats-table">
            <thead>
              <tr>
                <th>交易对（买 → 卖）</th>
                <th className="is-num">最新价差</th>
                <th>区间分位</th>
                <th className="is-num">最高 / 最低</th>
                <th className="is-num">振幅</th>
                <th className="is-num">均值</th>
                <th className="is-num">相关性 r</th>
                <th className="is-num">操作</th>
              </tr>
            </thead>
            <tbody>
              {statsRows.map(({ item, state, stats }) => {
                const rText = stats.pearsonR === null ? "--" : stats.isBase ? "基准" : stats.pearsonR.toFixed(2);
                const rCls =
                  stats.pearsonR === null
                    ? "pair-compare-tone-muted"
                    : Math.abs(stats.pearsonR) >= 0.75
                      ? "pair-compare-tone-pos"
                      : "pair-compare-tone-warn";
                const fundingCls =
                  stats.fundingTone === "pos"
                    ? "pair-compare-tone-pos"
                    : stats.fundingTone === "neg"
                      ? "pair-compare-tone-neg"
                      : "pair-compare-tone-muted";
                const singleUrl = buildSinglePairUrlFromCompareItem(item, hours, intervalSeconds);
                const rowRouteKey = buildCanonicalRouteKey(buildTriageQueryFromCompareItem(item));
                const rowQcState = (routeLockVersion >= 0 && isRouteLockedUnknown(rowRouteKey))
                  ? "unknown"
                  : (routeLockVersion >= 0 && isRouteInFlight(rowRouteKey))
                    ? "creating"
                    : qcStateById[rowRouteKey];
                return (
                  <tr key={item.id} className={item.visible ? "" : "is-hidden"}>
                    <td>
                      <div style={{ display: "flex", alignItems: "center", gap: 6 }}>
                        <span className="pair-compare-dot" style={{ background: item.color }} />
                        <div>
                          <div style={{ fontWeight: 500 }}>{formatCompareItemTitle(item)}</div>
                          <div style={{ fontSize: 11 }} className={fundingCls}>
                            净费率 {stats.fundingSummary}
                            {stats.gapHint ? (
                              <Tag color="gold" style={{ marginLeft: 6, fontSize: 10, lineHeight: "14px" }}>
                                {stats.gapHint}
                              </Tag>
                            ) : null}
                            {state?.status === "error" ? (
                              <Tag color="red" style={{ marginLeft: 6, fontSize: 10, lineHeight: "14px" }}>
                                失败：{state.error.slice(0, 24)}
                              </Tag>
                            ) : null}
                          </div>
                        </div>
                      </div>
                    </td>
                    <td className="is-num" style={{ fontWeight: 600 }}>
                      {stats.latest !== null ? formatSignedPct(stats.latest, 2) : state?.status === "loading" ? "…" : "--"}
                    </td>
                    <td>
                      {stats.percentile !== null ? (
                        <div className="pair-compare-pct-bar">
                          <div className="pair-compare-pct-track">
                            <div className="pair-compare-pct-fill" style={{ width: `${stats.percentile}%`, background: item.color }} />
                          </div>
                          <span className="pair-compare-hint" style={{ width: 32, textAlign: "right", fontFamily: "ui-monospace,monospace" }}>
                            P{stats.percentile}
                          </span>
                        </div>
                      ) : (
                        <span className="pair-compare-hint">--</span>
                      )}
                    </td>
                    <td className="is-num">
                      <div>{formatSignedPct(stats.max, 2)}</div>
                      <div className="pair-compare-hint">{formatSignedPct(stats.min, 2)}</div>
                    </td>
                    <td className="is-num">{stats.amplitude !== null ? `${stats.amplitude.toFixed(2)}%` : "--"}</td>
                    <td className="is-num">{formatSignedPct(stats.mean, 2)}</td>
                    <td className={`is-num ${rCls}`} style={{ fontWeight: 600 }}>{rText}</td>
                    <td className="is-num">
                      <span className="pair-compare-row-actions">
                        {state?.status === "error" ? (
                          <Button size="small" danger onClick={() => handleRetryOne(item)}>重试</Button>
                        ) : null}
                        <Button size="small" onClick={() => handleToggleReverse(item.id)} title="镜像翻转买卖方向">
                          ⇄
                        </Button>
                        <Button
                          size="small"
                          onClick={() => {
                            if (onOpenSinglePair) {
                              onOpenSinglePair(item);
                            } else {
                              window.history.pushState({}, "", singleUrl);
                              window.dispatchEvent(new Event("taoli1:navigate"));
                            }
                          }}
                        >
                          ↗ 详查
                        </Button>
                        <Button
                          size="small"
                          type="primary"
                          loading={rowQcState === "creating"}
                          disabled={rowQcState === "creating"}
                          data-testid={`pair-compare-create-${item.id}`}
                          onClick={() => void handleQuickCreateFromCompare(item)}
                        >
                          {rowQcState === "creating"
                            ? "建卡中…"
                            : rowQcState === "created"
                              ? "✓ 已建"
                              : rowQcState === "unknown"
                                ? "待核对"
                                : "+ 建卡"}
                        </Button>
                      </span>
                    </td>
                  </tr>
                );
              })}
              {!statsRows.length ? (
                <tr>
                  <td colSpan={8} style={{ textAlign: "center", padding: "24px 0" }} className="pair-compare-hint">
                    暂无对比交易对，可通过上方「添加交易对 / 导入持仓 / 从已保存勾选」或「标的查询」多选跳转添加
                  </td>
                </tr>
              ) : null}
            </tbody>
          </table>
        </div>
      </div>

      {/* 手动添加弹窗 */}
      <Modal
        open={addOpen}
        title="添加对比交易对"
        okText="加入对比"
        onCancel={() => setAddOpen(false)}
        onOk={handleConfirmAdd}
      >
        <Space direction="vertical" size={10} style={{ width: "100%" }}>
          <Checkbox checked={sameSymbolAdd} onChange={(e) => setSameSymbolAdd(e.target.checked)}>
            同标的模式（左右腿同一币种）
          </Checkbox>
          <Space wrap>
            <Select style={{ width: 130 }} value={addLeg1Ex} options={EXCHANGE_OPTIONS} showSearch onChange={setAddLeg1Ex} aria-label="对比左腿交易所" />
            <Select
              style={{ width: 82 }}
              value={addLeg1Ex === "binance_alpha" ? "spot" : addLeg1Ex === "arcus" ? "future" : addLeg1Mt}
              disabled={addLeg1Ex === "binance_alpha" || addLeg1Ex === "arcus"}
              options={[{ value: "future", label: "永续" }, { value: "spot", label: "现货" }]}
              onChange={setAddLeg1Mt}
            />
            {addLeg1Ex === "hyperliquid" && addLeg1Mt === "future" ? (
              <Select style={{ width: 110 }} value={addLeg1Dex || "main"} options={hlDexOptions} onChange={setAddLeg1Dex} showSearch />
            ) : null}
            <Input
              style={{ width: 140 }}
              placeholder="如 OPENAI"
              value={addLeg1Sym}
              onChange={(e) => setAddLeg1Sym(e.target.value)}
              aria-label="对比左腿标的"
            />
          </Space>
          <Space wrap>
            <Select style={{ width: 130 }} value={addLeg2Ex} options={EXCHANGE_OPTIONS} showSearch onChange={setAddLeg2Ex} aria-label="对比右腿交易所" />
            <Select
              style={{ width: 82 }}
              value={addLeg2Ex === "binance_alpha" ? "spot" : addLeg2Ex === "arcus" ? "future" : addLeg2Mt}
              disabled={addLeg2Ex === "binance_alpha" || addLeg2Ex === "arcus"}
              options={[{ value: "future", label: "永续" }, { value: "spot", label: "现货" }]}
              onChange={setAddLeg2Mt}
            />
            {addLeg2Ex === "hyperliquid" && addLeg2Mt === "future" ? (
              <Select style={{ width: 110 }} value={addLeg2Dex || "main"} options={hlDexOptions} onChange={setAddLeg2Dex} showSearch />
            ) : null}
            {!sameSymbolAdd ? (
              <>
                <Input
                  style={{ width: 120 }}
                  placeholder="右腿标的"
                  value={addLeg2Sym}
                  onChange={(e) => setAddLeg2Sym(e.target.value)}
                  aria-label="对比右腿标的"
                />
                <InputNumber
                  style={{ width: 86 }}
                  min={0.000001}
                  step={1}
                  value={addMult}
                  onChange={(v) => setAddMult(typeof v === "number" && v > 0 ? v : 1)}
                  addonBefore="×"
                />
              </>
            ) : null}
          </Space>
        </Space>
      </Modal>

      {/* 从已保存勾选弹窗 */}
      <Modal
        open={presetPickerOpen}
        title="从已保存预设勾选加入对比"
        okText={`加入已选 (${presetSelectedIds.length})`}
        okButtonProps={{ disabled: !presetSelectedIds.length }}
        onCancel={() => setPresetPickerOpen(false)}
        onOk={handleConfirmPresetImport}
      >
        <Space direction="vertical" size={6} style={{ width: "100%", maxHeight: 340, overflowY: "auto" }}>
          {savedPresets.map((preset) => {
            const candidate = presetToCompareItem(preset, 0);
            const checked = presetSelectedIds.includes(preset.id);
            const exists = Boolean(candidate && items.some((it) => it.id === candidate.id));
            const maxLeft = MAX_COMPARE_ITEMS - items.length;
            const disabled = !candidate || exists || (!checked && presetSelectedIds.length >= maxLeft);
            return (
              <Checkbox
                key={preset.id}
                checked={checked}
                disabled={disabled}
                onChange={(e) => {
                  setPresetSelectedIds((prev) =>
                    e.target.checked ? [...prev, preset.id] : prev.filter((id) => id !== preset.id)
                  );
                }}
              >
                {candidate ? formatCompareItemTitle(candidate) : `${preset.leg1_symbol} ${preset.leg1_exchange}/${preset.leg2_exchange}`}
                {exists ? "（已加入）" : ""}
              </Checkbox>
            );
          })}
        </Space>
      </Modal>

      {/* 导入持仓卡弹窗 */}
      <Modal
        open={holdingModalOpen}
        title="导入当前 Astro 持仓卡路线"
        okText={`导入已选 (${holdingSelectedIds.length})`}
        okButtonProps={{ disabled: !holdingSelectedIds.length || holdingLoading }}
        onCancel={() => setHoldingModalOpen(false)}
        onOk={handleConfirmHoldingImport}
      >
        {holdingError ? <Alert type="error" showIcon message={holdingError} style={{ marginBottom: 8 }} /> : null}
        {holdingLoading ? (
          <div style={{ padding: 24, textAlign: "center" }} className="pair-compare-hint">正在读取持仓卡…</div>
        ) : !holdingCards.length ? (
          <div style={{ padding: 24, textAlign: "center" }} className="pair-compare-hint">当前无符合条件的可对比持仓卡</div>
        ) : (
          <Space direction="vertical" size={6} style={{ width: "100%", maxHeight: 340, overflowY: "auto" }}>
            {holdingCards.map((card) => {
              const cid = card.id || card.name;
              const candidate = astroCardToCompareItem(card, 0);
              if (!candidate) return null;
              const checked = holdingSelectedIds.includes(cid);
              const exists = items.some((it) => it.id === candidate.id);
              const maxLeft = MAX_COMPARE_ITEMS - items.length;
              return (
                <Checkbox
                  key={cid}
                  checked={checked}
                  disabled={exists || (!checked && holdingSelectedIds.length >= maxLeft)}
                  onChange={(e) => {
                    setHoldingSelectedIds((prev) =>
                      e.target.checked ? [...prev, cid] : prev.filter((id) => id !== cid)
                    );
                  }}
                >
                  {card.name} · {formatCompareItemTitle(candidate, false)}
                  {exists ? "（已加入）" : ""}
                </Checkbox>
              );
            })}
          </Space>
        )}
      </Modal>

      {/* 保存云端对比组弹窗 */}
      <Modal
        open={saveGroupOpen}
        title="保存对比组（云端同步）"
        okText="保存"
        confirmLoading={saveGroupBusy}
        onCancel={() => setSaveGroupOpen(false)}
        onOk={() => void handleSaveCloudGroup()}
      >
        <Space direction="vertical" size={8} style={{ width: "100%" }}>
          <Input
            maxLength={60}
            placeholder="例如：OPENAI 三路线对比"
            value={saveGroupName}
            onChange={(e) => setSaveGroupName(e.target.value)}
            aria-label="对比组名称"
          />
          <Typography.Text type="secondary" style={{ fontSize: 12 }}>
            将保存当前 {items.length} 条交易对、周期（{hours >= 24 ? `${Math.round(hours / 24)}d` : `${hours}h`}）、布局及 A−B 副图设置至云端（最多 {MAX_COMPARE_GROUPS} 组）。
          </Typography.Text>
        </Space>
      </Modal>

      <AstroDraftDrawer
        open={qcDrawer.open}
        dossier={qcDrawer.dossier}
        initialDraft={qcDrawer.initialDraft}
        initialBrakeReasons={qcDrawer.brakeReasons}
        onClose={() => setQcDrawer({ open: false, dossier: null, initialDraft: null, brakeReasons: [] })}
      />
    </div>
  );
}
