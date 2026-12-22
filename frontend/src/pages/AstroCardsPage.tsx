import {
  AppstoreOutlined,
  AuditOutlined,
  ControlOutlined,
  ExclamationCircleOutlined,
  LockOutlined,
  ReloadOutlined,
  SafetyOutlined,
  SettingOutlined,
  UnlockOutlined,
  UnorderedListOutlined,
} from "@ant-design/icons";
import {
  Alert,
  Badge,
  Button,
  Card,
  Divider,
  Input,
  Modal,
  Popover,
  Segmented,
  Select,
  Space,
  Switch,
  Tag,
  Tooltip,
  Typography,
  message,
  theme,
} from "antd";
import { useCallback, useEffect, useMemo, useRef, useState } from "react";

import {
  AstroCardApiError,
  commitWebAstroCard,
  createIdempotencyKey,
  previewWebAstroCard,
  refreshWebAstroGateHealth,
  updateWebAstroPreferences,
  updateWebAstroSwitch,
  type WebAstroCard,
  type WebAstroCardCommitResponse,
  type WebAstroCardParamChangesInput,
  type WebAstroCardPreviewResponse,
} from "../api/astroCards";
import { AstroCardConfirmModal } from "../components/astro/AstroCardConfirmModal";
import { AstroCardDetailDrawer } from "../components/astro/AstroCardDetailDrawer";
import { AstroCardEditModal } from "../components/astro/AstroCardEditModal";
import { formatCardDisplayTitle } from "../components/astro/AstroCardFormatters";
import { AstroCardOpsDrawer } from "../components/astro/AstroCardOpsDrawer";
import {
  AstroCardsGrid,
  type GridColsMode,
  type GridDensityMode,
} from "../components/astro/AstroCardsGrid";
import { AstroCardsTable } from "../components/astro/AstroCardsTable";
import {
  astroCardsStore,
  useAstroCardsStore,
  type AstroCardsPollMode,
} from "../stores/astroCardsStore";

type StateFilter =
  | "all"
  | "holding"
  | "live_open"
  | "open_disabled"
  | "paused"
  | "risk_imbalance"
  | "gate_issue"
  | "unresolved";

type SortMode = "newest" | "risk" | "state" | "venues";
type ViewMode = "grid" | "table";

const VIEW_STORAGE_KEY = "taoli1:astro-cards-view.v1";
const PINNED_STORAGE_KEY = "taoli1:astro-cards-pinned.v1";
const COLS_STORAGE_KEY = "taoli1:astro-cards-cols.v1";
const DENSITY_STORAGE_KEY = "taoli1:astro-cards-density.v1";
const VALID_GRID_COLS = new Set<GridColsMode>(["auto", "3", "4", "5", "6"]);
const VALID_GRID_DENSITY = new Set<GridDensityMode>(["normal", "compact", "dense"]);

function loadInitialViewMode(): ViewMode {
  try {
    const raw = window.localStorage.getItem(VIEW_STORAGE_KEY);
    if (raw === "table" || raw === "grid") return raw;
  } catch {
    // ignore storage errors
  }
  return "grid";
}

function loadInitialGridCols(): GridColsMode {
  try {
    const raw = window.localStorage.getItem(COLS_STORAGE_KEY);
    if (raw && VALID_GRID_COLS.has(raw as GridColsMode)) return raw as GridColsMode;
  } catch {
    // ignore storage errors
  }
  return "auto";
}

function loadInitialGridDensity(): GridDensityMode {
  try {
    const raw = window.localStorage.getItem(DENSITY_STORAGE_KEY);
    if (raw && VALID_GRID_DENSITY.has(raw as GridDensityMode)) return raw as GridDensityMode;
  } catch {
    // ignore storage errors
  }
  return "normal";
}

function defaultDensityForCols(cols: GridColsMode): GridDensityMode {
  if (cols === "5") return "compact";
  if (cols === "6") return "dense";
  return "normal";
}

function loadPinnedOrder(): string[] {
  try {
    const raw = window.localStorage.getItem(PINNED_STORAGE_KEY);
    if (!raw) return [];
    const parsed = JSON.parse(raw);
    if (Array.isArray(parsed)) {
      const seen = new Set<string>();
      const out: string[] = [];
      for (const v of parsed) {
        if (typeof v === "string" && v.length > 0 && !seen.has(v)) {
          seen.add(v);
          out.push(v);
        }
      }
      return out;
    }
  } catch {
    // ignore storage errors
  }
  return [];
}

function cardOrderIndex(card: WebAstroCard, fallbackIdx: number): number {
  return typeof card.upstream_order === "number" && Number.isFinite(card.upstream_order)
    ? card.upstream_order
    : fallbackIdx;
}

const LIQ_LEVEL_RANK: Record<string, number> = {
  breached: 0,
  danger: 1,
  warn: 2,
  safe: 3,
  unknown: 4,
};

export function AstroCardsPage() {
  const { token } = theme.useToken();
  const snap = useAstroCardsStore({ autoPoll: true });

  const [searchText, setSearchText] = useState("");
  const [stateFilter, setStateFilter] = useState<StateFilter>("all");
  const [typeFilter, setTypeFilter] = useState<string>("ALL");
  const [routeFilter, setRouteFilter] = useState<string>("all");
  const [exchangeFilter, setExchangeFilter] = useState<string | undefined>(undefined);
  const [sortMode, setSortMode] = useState<SortMode>("newest");
  const [viewMode, setViewMode] = useState<ViewMode>(loadInitialViewMode);
  const [gridCols, setGridCols] = useState<GridColsMode>(loadInitialGridCols);
  const [gridDensity, setGridDensity] = useState<GridDensityMode>(loadInitialGridDensity);
  const [isWideViewport, setIsWideViewport] = useState<boolean>(() =>
    typeof window !== "undefined" ? window.innerWidth >= 680 : true
  );
  const [pinnedOrder, setPinnedOrder] = useState<string[]>(loadPinnedOrder);
  const pinnedIds = useMemo(() => new Set(pinnedOrder), [pinnedOrder]);
  const [hideEmptyPaused, setHideEmptyPaused] = useState(false);

  const [detailCardId, setDetailCardId] = useState<string | null>(null);
  const [editCard, setEditCard] = useState<WebAstroCard | null>(null);
  const [editInitialPatch, setEditInitialPatch] = useState<Partial<WebAstroCardParamChangesInput> | null>(null);
  const [deletePreview, setDeletePreview] = useState<WebAstroCardPreviewResponse | null>(null);
  const [deleteBusy, setDeleteBusy] = useState(false);
  const deleteBusyRef = useRef(false);
  const [toggleBusy, setToggleBusy] = useState(false);
  const toggleBusyRef = useRef(false);
  const [opsOpen, setOpsOpen] = useState(false);
  const [switchBusy, setSwitchBusy] = useState(false);
  const [gateRefreshBusy, setGateRefreshBusy] = useState(false);
  const gateRefreshBusyRef = useRef(false);
  const [prefBusyKey, setPrefBusyKey] = useState<"confirm_delete" | "confirm_toggle" | null>(null);
  const prefBusyRef = useRef(false);
  const [enableSwitchModalOpen, setEnableSwitchModalOpen] = useState(false);
  const deepLinkAppliedRef = useRef(false);

  useEffect(() => {
    const onResize = () => setIsWideViewport(window.innerWidth >= 680);
    window.addEventListener("resize", onResize);
    return () => window.removeEventListener("resize", onResize);
  }, []);

  const handleViewModeChange = (next: ViewMode) => {
    setViewMode(next);
    try {
      window.localStorage.setItem(VIEW_STORAGE_KEY, next);
    } catch {
      // ignore storage errors
    }
  };

  const handleGridColsChange = (next: GridColsMode) => {
    const linked = defaultDensityForCols(next);
    setGridCols(next);
    setGridDensity(linked);
    try {
      window.localStorage.setItem(COLS_STORAGE_KEY, next);
      window.localStorage.setItem(DENSITY_STORAGE_KEY, linked);
    } catch {
      // ignore storage errors
    }
  };

  const handleGridDensityChange = (next: GridDensityMode) => {
    setGridDensity(next);
    try {
      window.localStorage.setItem(DENSITY_STORAGE_KEY, next);
    } catch {
      // ignore storage errors
    }
  };

  const handleToggleBusyChange = useCallback((busy: boolean) => {
    toggleBusyRef.current = busy;
    setToggleBusy(busy);
  }, []);

  const handleRequestDelete = async (card: WebAstroCard) => {
    if (!card.id || deleteBusyRef.current || toggleBusyRef.current || deletePreview !== null) return;
    deleteBusyRef.current = true;
    setDeleteBusy(true);
    try {
      const prev = await previewWebAstroCard(card.id, { kind: "delete" });
      const curSw = astroCardsStore.getSnapshot().switchStatus;
      const needConfirm = curSw?.confirm_delete ?? true;
      const isDryRunOnly = Boolean(curSw?.dry_run_only) && !curSw?.effective;
      if (needConfirm || isDryRunOnly) {
        setDeletePreview(prev);
        return;
      }
      if (prev.allow_delete_card_blocked || !prev.preview_token) {
        astroCardsStore.replaceCard(prev.card);
        message.error(
          prev.risk_reasons.find((r) => r.includes("WEB_ASTRO_ALLOW_DELETE_CARD") || r.includes("只读")) ||
            "当前服务端策略阻断删卡提交"
        );
        return;
      }
      const res = await commitWebAstroCard(card.id, {
        kind: "delete",
        idempotency_key: createIdempotencyKey("web"),
        preview_token: prev.preview_token,
      });
      const targetId = res.deleted_card_id || card.id;
      if (res.deleted && targetId) {
        handleCardDeleted(targetId);
      }
      if (res.warning) {
        message.warning(res.warning, 6);
      } else {
        message.success(`卡片「${card.name}」已从 Astro 永久删除`);
      }
    } catch (err: unknown) {
      if (err instanceof AstroCardApiError) {
        if (err.conflictCard) {
          astroCardsStore.replaceCard(err.conflictCard);
        }
        if (err.code === "WRITE_OUTCOME_UNKNOWN" && err.opId) {
          handleCardUnknown(card.id, err.opId);
        }
        if (err.status === 502) {
          void astroCardsStore.refresh({ silent: true, force: true });
        }
        message.error(err.message);
      } else {
        message.error(err instanceof Error ? err.message : "删除卡片失败");
      }
    } finally {
      deleteBusyRef.current = false;
      setDeleteBusy(false);
    }
  };

  const handleCardDeleted = (cardId: string) => {
    if (!cardId) return;
    astroCardsStore.removeCard(cardId);
    setDetailCardId((prev) => (prev === cardId ? null : prev));
    setEditCard((prev) => {
      if (prev?.id === cardId) {
        setEditInitialPatch(null);
        return null;
      }
      return prev;
    });
    setDeletePreview((prev) => (prev?.card_id === cardId ? null : prev));
    setPinnedOrder((prev) => {
      if (!prev.includes(cardId)) return prev;
      const next = prev.filter((id) => id !== cardId);
      try {
        window.localStorage.setItem(PINNED_STORAGE_KEY, JSON.stringify(next));
      } catch {
        // ignore storage errors
      }
      return next;
    });
    void astroCardsStore.refresh({ silent: true, force: true });
  };

  const handleCardUnknown = (cardId: string, opId: string) => {
    // 绝不乐观移除，原地标未决引导同步对账
    astroCardsStore.markCardUnknown(cardId, opId);
  };

  const handleTogglePin = (cardId: string) => {
    setPinnedOrder((prev) => {
      const next = prev.includes(cardId)
        ? prev.filter((id) => id !== cardId)
        : [cardId, ...prev];
      try {
        window.localStorage.setItem(PINNED_STORAGE_KEY, JSON.stringify(next));
      } catch {
        // ignore storage errors
      }
      return next;
    });
  };

  const openEditModal = (card: WebAstroCard, patch: Partial<WebAstroCardParamChangesInput> | null = null) => {
    setEditInitialPatch(patch);
    setEditCard(card);
  };

  // 支持 ?page=astro-cards&card_id=... 深链自动打开详情抽屉
  useEffect(() => {
    if (deepLinkAppliedRef.current || snap.cards.length === 0) return;
    try {
      const cid = new URLSearchParams(window.location.search).get("card_id");
      if (cid && snap.cards.some((c) => c.id === cid)) {
        setDetailCardId(cid);
        deepLinkAppliedRef.current = true;
      }
    } catch {
      // ignore URL parsing issues
    }
  }, [snap.cards]);

  const typeOptions = useMemo(() => {
    const base = ["FF", "SF", "FR", "SR"];
    const extra: string[] = [];
    for (const c of snap.cards) {
      const up = (c.type || "").trim().toUpperCase();
      if (up && !base.includes(up) && !extra.includes(up)) {
        extra.push(up);
      }
    }
    return [
      { value: "ALL", label: "全部类型" },
      ...base.map((t) => ({ value: t, label: t })),
      ...extra.sort().map((t) => ({ value: t, label: t })),
    ];
  }, [snap.cards]);

  const exchangeOptions = useMemo(() => {
    const set = new Set<string>();
    for (const c of snap.cards) {
      if (c.venue_a) set.add(c.venue_a);
      if (c.venue_b) set.add(c.venue_b);
    }
    return Array.from(set)
      .sort()
      .map((v) => ({ label: v, value: v }));
  }, [snap.cards]);

  const kpi = useMemo(() => {
    let holding = 0;
    let imbalance = 0;
    let riskImbalance = 0;
    let gateBlocked = 0;
    let gateWarning = 0;
    let runningLive = 0;
    let openDisabled = 0;
    let paused = 0;
    for (const c of snap.cards) {
      if (c.holding) holding += 1;
      if (c.leg_imbalance) imbalance += 1;
      if (c.leg_imbalance || c.risk.liq_level === "danger" || c.risk.liq_level === "breached") {
        riskImbalance += 1;
      }
      if (c.open_gate?.overall_state === "blocked") gateBlocked += 1;
      else if (c.open_gate?.overall_state === "warning") gateWarning += 1;
      if (c.status && !c.disable_open) runningLive += 1;
      else if (c.status && c.disable_open) openDisabled += 1;
      else paused += 1;
    }
    return {
      total: snap.cards.length,
      holding,
      imbalance,
      riskImbalance,
      gateBlocked,
      gateWarning,
      gateIssue: gateBlocked + gateWarning,
      runningLive,
      openDisabled,
      paused,
      unknown: snap.unknownCardIds.length,
    };
  }, [snap.cards, snap.unknownCardIds]);

  const filteredCards = useMemo(() => {
    const q = searchText.trim().toLowerCase();
    const indexed = snap.cards
      .map((card, idx) => ({ card, order: cardOrderIndex(card, idx) }))
      .filter(({ card: c }) => {
        if (hideEmptyPaused && !c.holding && !c.status && c.disable_open) {
          return false;
        }
        if (q) {
          const hay = [
            c.name,
            formatCardDisplayTitle(c),
            c.id ?? "",
            c.symbol_a ?? "",
            c.symbol_b ?? "",
            c.raw_symbol_a ?? "",
            c.raw_symbol_b ?? "",
            c.buy_ex,
            c.sell_ex,
            c.venue_a,
            c.venue_b,
          ]
            .join(" ")
            .toLowerCase();
          if (!hay.includes(q)) return false;
        }
        if (typeFilter !== "ALL" && c.type.toUpperCase() !== typeFilter) return false;
        if (routeFilter !== "all" && c.route_variant !== routeFilter) return false;
        if (exchangeFilter && c.venue_a !== exchangeFilter && c.venue_b !== exchangeFilter) {
          return false;
        }
        switch (stateFilter) {
          case "holding":
            return c.holding;
          case "live_open":
            return c.status && !c.disable_open;
          case "open_disabled":
            return c.status && c.disable_open;
          case "paused":
            return !c.status;
          case "risk_imbalance":
            return c.leg_imbalance || c.risk.liq_level === "danger" || c.risk.liq_level === "breached";
          case "gate_issue":
            return c.open_gate?.overall_state === "blocked" || c.open_gate?.overall_state === "warning";
          case "unresolved":
            return c.has_unresolved_op;
          default:
            return true;
        }
      });

    const compareUnpinned = (
      a: { card: WebAstroCard; order: number },
      b: { card: WebAstroCard; order: number }
    ): number => {
      if (sortMode === "risk") {
        const ua = a.card.has_unresolved_op ? 0 : 1;
        const ub = b.card.has_unresolved_op ? 0 : 1;
        if (ua !== ub) return ua - ub;
        const ia = a.card.leg_imbalance ? 0 : 1;
        const ib = b.card.leg_imbalance ? 0 : 1;
        if (ia !== ib) return ia - ib;
        const ga = a.card.open_gate?.overall_state === "blocked" ? 0 : a.card.open_gate?.overall_state === "warning" ? 1 : 2;
        const gb = b.card.open_gate?.overall_state === "blocked" ? 0 : b.card.open_gate?.overall_state === "warning" ? 1 : 2;
        if (ga !== gb) return ga - gb;
        const la = LIQ_LEVEL_RANK[a.card.risk.liq_level] ?? 9;
        const lb = LIQ_LEVEL_RANK[b.card.risk.liq_level] ?? 9;
        if (la !== lb) return la - lb;
        const ha = a.card.holding ? 0 : 1;
        const hb = b.card.holding ? 0 : 1;
        if (ha !== hb) return ha - hb;
        const sa = a.card.status && !a.card.disable_open ? 0 : a.card.status ? 1 : 2;
        const sb = b.card.status && !b.card.disable_open ? 0 : b.card.status ? 1 : 2;
        if (sa !== sb) return sa - sb;
        if (b.card.notional_usdt !== a.card.notional_usdt) {
          return b.card.notional_usdt - a.card.notional_usdt;
        }
        return a.order - b.order;
      }
      if (sortMode === "state") {
        const rank: Record<string, number> = {
          running: 0,
          close_disabled: 1,
          open_disabled: 2,
          paused: 3,
        };
        return (
          (rank[a.card.state] ?? 9) - (rank[b.card.state] ?? 9) ||
          b.card.notional_usdt - a.card.notional_usdt ||
          a.order - b.order
        );
      }
      if (sortMode === "venues") {
        return (
          `${a.card.venue_a}-${a.card.venue_b}`.localeCompare(`${b.card.venue_a}-${b.card.venue_b}`) ||
          a.order - b.order
        );
      }
      // newest（默认）：严格遵循 Astro 上游新增倒序，绝不按字母排序
      return a.order - b.order;
    };

    const pinRank = new Map<string, number>();
    pinnedOrder.forEach((id, idx) => pinRank.set(id, idx));

    const pinned: Array<{ card: WebAstroCard; order: number }> = [];
    const unpinned: Array<{ card: WebAstroCard; order: number }> = [];
    for (const item of indexed) {
      if (item.card.id && pinRank.has(item.card.id)) {
        pinned.push(item);
      } else {
        unpinned.push(item);
      }
    }
    pinned.sort((a, b) => (pinRank.get(a.card.id!) ?? 0) - (pinRank.get(b.card.id!) ?? 0));
    unpinned.sort(compareUnpinned);

    return [...pinned, ...unpinned].map((item) => item.card);
  }, [snap.cards, searchText, stateFilter, typeFilter, routeFilter, exchangeFilter, hideEmptyPaused, sortMode, pinnedOrder]);

  const detailCard = useMemo(
    () => (detailCardId ? snap.cards.find((c) => c.id === detailCardId) ?? null : null),
    [detailCardId, snap.cards]
  );

  const liveEditCard = useMemo(
    () => (editCard?.id ? snap.cards.find((c) => c.id === editCard.id) ?? editCard : editCard),
    [editCard, snap.cards]
  );

  const sw = snap.switchStatus;
  const confirmDelete = sw?.confirm_delete ?? true;
  const confirmToggle = sw?.confirm_toggle ?? true;
  const fastModeLabels = [
    ...(!confirmDelete ? ["删卡"] : []),
    ...(!confirmToggle ? ["三开关"] : []),
  ];

  const handleUpdatePreference = async (
    key: "confirm_delete" | "confirm_toggle",
    nextVal: boolean
  ) => {
    if (prefBusyRef.current) return;
    prefBusyRef.current = true;
    setPrefBusyKey(key);
    try {
      const next = await updateWebAstroPreferences({ [key]: nextVal });
      astroCardsStore.setSwitchStatus(next);
      if (key === "confirm_delete") {
        message.success(
          nextVal
            ? "已开启「删除卡片前需确认」（无冷却弹窗）"
            : "已关闭「删除卡片前需确认」（点 🗑️ 直接安全删卡）"
        );
      } else {
        message.success(
          nextVal
            ? "已开启「启用/禁开/禁平前需确认」（无冷却）"
            : "已关闭「启用/禁开/禁平前需确认」（三开关直切生效）"
        );
      }
    } catch (err: unknown) {
      message.error(err instanceof Error ? err.message : "保存操作设置失败");
    } finally {
      prefBusyRef.current = false;
      setPrefBusyKey(null);
    }
  };

  const handleForceReadonly = async () => {
    setSwitchBusy(true);
    try {
      const next = await updateWebAstroSwitch(false, false);
      astroCardsStore.setSwitchStatus(next);
      message.warning("已立即降级为只读模式（在途写请求已拦截）");
    } catch (err: unknown) {
      message.error(err instanceof Error ? err.message : "降级只读失败");
    } finally {
      setSwitchBusy(false);
    }
  };

  const handleEnableWrite = async () => {
    setSwitchBusy(true);
    try {
      const next = await updateWebAstroSwitch(true, true);
      astroCardsStore.setSwitchStatus(next);
      setEnableSwitchModalOpen(false);
      message.success("网页改卡运行时开关已开启");
    } catch (err: unknown) {
      message.error(err instanceof Error ? err.message : "开启失败");
    } finally {
      setSwitchBusy(false);
    }
  };

  const handleGateRefresh = async () => {
    if (gateRefreshBusyRef.current) return;
    gateRefreshBusyRef.current = true;
    setGateRefreshBusy(true);
    try {
      const res = await refreshWebAstroGateHealth();
      astroCardsStore.setGateMonitorStatus(res.monitor_status);
      await astroCardsStore.refresh({ silent: true, force: true, afterInflight: true });
      const st = res.monitor_status;
      message.success(
        `实盘只读体检完成：阻断 ${st.blocked_cards} · 预警 ${st.warning_cards} · 正常 ${st.ok_cards}`
      );
    } catch (err: unknown) {
      message.error(err instanceof Error ? err.message : "实盘只读复检失败");
    } finally {
      gateRefreshBusyRef.current = false;
      setGateRefreshBusy(false);
    }
  };

  const renderGateMonitorCapsule = () => {
    const gm = snap.gateMonitorStatus;
    if (!gm || !gm.enabled) return null;
    const acct = gm.crossex_account;
    const labelMap: Record<string, { color: string; text: string }> = {
      ok: { color: "success", text: "GC 实盘体检: 已连" },
      unconfigured: { color: "default", text: "GC 实盘体检: 未配Key" },
      auth_error: { color: "error", text: "GC 实盘体检: 鉴权失败" },
      ambiguous_account: { color: "warning", text: "GC 实盘体检: 多账号冲突" },
      misconfigured: { color: "warning", text: "GC 实盘体检: 配置异常" },
      error: { color: "warning", text: "GC 实盘体检: 请求异常" },
    };
    const meta = labelMap[gm.layer2_state] ?? { color: "default", text: "GC 实盘体检" };
    return (
      <Tooltip
        title={
          <div>
            <div>{gm.layer2_message || "第一层免密钥门禁运行中"}</div>
            {gm.layer2_account_label || gm.layer2_credential_hint ? (
              <div style={{ fontSize: 12 }}>
                绑定账号：{gm.layer2_account_label || "—"}
                {gm.layer2_credential_hint ? ` (${gm.layer2_credential_hint})` : ""}
              </div>
            ) : null}
            {acct ? (
              <div style={{ fontSize: 12 }}>
                实盘账户：{acct.account_mode ?? "—"} / {acct.position_mode ?? "—"} · 余额{" "}
                {acct.margin_balance_usdt !== null ? `${acct.margin_balance_usdt.toFixed(2)} U` : "—"} · 维持率{" "}
                {acct.maintenance_margin_rate !== null ? acct.maintenance_margin_rate.toFixed(2) : "—"} · 持仓{" "}
                {acct.active_positions_count}
              </div>
            ) : null}
          </div>
        }
      >
        <Tag color={meta.color} data-testid="astro-gate-monitor-capsule" style={{ margin: 0 }}>
          {meta.text}
          {acct && acct.maintenance_margin_rate !== null ? ` (维持率 ${acct.maintenance_margin_rate.toFixed(2)})` : ""}
        </Tag>
      </Tooltip>
    );
  };

  const renderSwitchCapsule = () => {
    if (!sw) return <Tag>状态加载中</Tag>;
    if (!sw.single_worker_ok) {
      return (
        <Tooltip title={sw.reason}>
          <Tag icon={<LockOutlined />} color="error">
            多 Worker 只读锁死
          </Tag>
        </Tooltip>
      );
    }
    if (sw.dry_run_only) {
      return (
        <Tooltip title={sw.reason}>
          <Tag icon={<SafetyOutlined />} color="blue">
            Dry-Run 演练态
          </Tag>
        </Tooltip>
      );
    }
    if (!sw.env_enabled) {
      return (
        <Tooltip title={sw.reason}>
          <Tag icon={<LockOutlined />} color="default">
            环境全局只读
          </Tag>
        </Tooltip>
      );
    }
    if (!sw.effective) {
      return (
        <Tooltip title={sw.reason}>
          <Tag icon={<LockOutlined />} color="warning">
            运行时只读
          </Tag>
        </Tooltip>
      );
    }
    return (
      <Tooltip
        title={
          sw.allow_enable_live
            ? "可改参、刹车及开启实盘（L3 门禁）"
            : "可改参与刹车；WEB_ASTRO_ALLOW_ENABLE_LIVE=false（暂禁网页开启实盘）"
        }
      >
        <Tag icon={<UnlockOutlined />} color="success">
          {sw.allow_enable_live ? "可写（含实盘开关）" : "可写（改参+刹车）"}
        </Tag>
      </Tooltip>
    );
  };

  return (
    <Space direction="vertical" size={12} style={{ width: "100%" }}>
      <Card
        size="small"
        style={{ background: token.colorBgContainer }}
        title={
          <Space size={10} wrap>
            <ControlOutlined />
            <span>Astro 卡片管控</span>
            {renderSwitchCapsule()}
            {renderGateMonitorCapsule()}
            <Tag color="blue">持仓 {kpi.holding} / {kpi.total}</Tag>
            <Tag color="green">运行可开 {kpi.runningLive}</Tag>
            {kpi.imbalance > 0 ? <Tag color="red">单腿失衡 {kpi.imbalance}</Tag> : null}
            {kpi.unknown > 0 ? (
              <Tag icon={<ExclamationCircleOutlined />} color="error">
                未决待对账 {kpi.unknown}
              </Tag>
            ) : null}
            {snap.cacheAgeMs !== null ? (
              <Tooltip title="Astro 卡片列表缓存（上游 10s 缓存保护）；盘口价差按当前刷新档位实时重算">
                <Typography.Text type="secondary" style={{ fontSize: 12 }}>
                  缓存 {Math.round(snap.cacheAgeMs / 1000)}s
                </Typography.Text>
              </Tooltip>
            ) : null}
          </Space>
        }
        extra={
          <Space size={8} wrap>
            <Popover
              trigger="click"
              placement="bottomRight"
              title={
                <Space size={6}>
                  <span>卡片操作确认设置</span>
                  <Tag style={{ margin: 0, fontSize: 11 }}>服务端同步</Tag>
                </Space>
              }
              content={
                <div style={{ width: 296 }}>
                  <div style={{ display: "flex", alignItems: "flex-start", justifyContent: "space-between", gap: 12 }}>
                    <div style={{ minWidth: 0 }}>
                      <Typography.Text strong style={{ display: "block", fontSize: 13 }}>
                        删除卡片前需确认
                      </Typography.Text>
                      <Typography.Text type="secondary" style={{ fontSize: 12 }}>
                        关闭后点击 🗑️ 直接删除（均无冷却；后端仍强制校验已暂停与严格空仓）
                      </Typography.Text>
                    </div>
                    <Switch
                      size="small"
                      aria-label="删除卡片前需确认"
                      checked={confirmDelete}
                      loading={prefBusyKey === "confirm_delete"}
                      disabled={!sw || prefBusyKey !== null}
                      onChange={(checked) => void handleUpdatePreference("confirm_delete", checked)}
                    />
                  </div>
                  <Divider style={{ margin: "10px 0" }} />
                  <div style={{ display: "flex", alignItems: "flex-start", justifyContent: "space-between", gap: 12 }}>
                    <div style={{ minWidth: 0 }}>
                      <Typography.Text strong style={{ display: "block", fontSize: 13 }}>
                        启用 / 禁开 / 禁平前需确认
                      </Typography.Text>
                      <Typography.Text type="secondary" style={{ fontSize: 12 }}>
                        关闭后拨动卡片三开关直接生效（均无冷却；所有场景一律免确认）
                      </Typography.Text>
                    </div>
                    <Switch
                      size="small"
                      aria-label="启用/禁开/禁平前需确认"
                      checked={confirmToggle}
                      loading={prefBusyKey === "confirm_toggle"}
                      disabled={!sw || prefBusyKey !== null}
                      onChange={(checked) => void handleUpdatePreference("confirm_toggle", checked)}
                    />
                  </div>
                  <Divider style={{ margin: "10px 0 8px" }} />
                  <Typography.Text type="secondary" style={{ fontSize: 11.5 }}>
                    高频连续操作仍受服务端 10s 配额与空仓/暂停硬锁保护。
                  </Typography.Text>
                </div>
              }
            >
              <Button
                size="small"
                icon={<SettingOutlined />}
                style={
                  fastModeLabels.length > 0
                    ? { borderColor: token.colorWarning, color: token.colorWarning }
                    : undefined
                }
              >
                {fastModeLabels.length > 0 ? `操作设置 · ${fastModeLabels.join("/")}免确认` : "操作设置"}
              </Button>
            </Popover>
            {sw && sw.env_enabled && !sw.dry_run_only && sw.single_worker_ok ? (
              sw.runtime_enabled ? (
                <Button
                  size="small"
                  danger
                  icon={<LockOutlined />}
                  loading={switchBusy}
                  onClick={() => void handleForceReadonly()}
                >
                  一键降级只读
                </Button>
              ) : (
                <Button
                  size="small"
                  type="primary"
                  icon={<UnlockOutlined />}
                  loading={switchBusy}
                  onClick={() => setEnableSwitchModalOpen(true)}
                >
                  开启网页改卡
                </Button>
              )
            ) : null}
            <Badge count={kpi.unknown} size="small">
              <Button size="small" icon={<AuditOutlined />} onClick={() => setOpsOpen(true)}>
                审计与对账
              </Button>
            </Badge>
            <Tooltip title="前台价差轮询频率（失焦自动降频至 5s，后台标签页暂停；不增加 Astro 上游 10s 缓存请求）">
              <span style={{ display: "inline-flex" }}>
                <Segmented
                  size="small"
                  aria-label="价差刷新频率"
                  value={snap.pollMode}
                  onChange={(v) => astroCardsStore.setPollMode(v as AstroCardsPollMode)}
                  options={[
                    { value: "2s", label: "2s" },
                    { value: "1s", label: "1s" },
                  ]}
                />
              </span>
            </Tooltip>
            {snap.gateMonitorStatus?.enabled ? (
              <Tooltip title="触发一次实盘只读复检（穿透 L1 公开规则与 L2 Gate CrossEx 账户体检缓存，5s 单飞节流）">
                <Button
                  size="small"
                  data-testid="astro-gate-refresh-btn"
                  icon={<SafetyOutlined />}
                  loading={gateRefreshBusy}
                  onClick={() => void handleGateRefresh()}
                >
                  实盘复检
                </Button>
              </Tooltip>
            ) : null}
            <Button
              size="small"
              icon={<ReloadOutlined />}
              loading={snap.loading || snap.refreshing}
              onClick={() => void astroCardsStore.refresh({ force: true })}
            >
              刷新
            </Button>
          </Space>
        }
      >
        <Space direction="vertical" size={10} style={{ width: "100%" }}>
          {snap.error ? <Alert type="error" showIcon message={snap.error} /> : null}
          {snap.gateMonitorStatus && snap.gateMonitorStatus.account_issues.length > 0 ? (
            <Alert
              type={
                snap.gateMonitorStatus.account_issues.some((i) => i.severity === "blocked")
                  ? "error"
                  : "warning"
              }
              showIcon
              message={snap.gateMonitorStatus.account_issues.map((i) => `${i.title}：${i.detail}`).join(" ｜ ")}
            />
          ) : null}
          {kpi.unknown > 0 ? (
            <Alert
              type="error"
              showIcon
              message={`当前有 ${kpi.unknown} 张卡片存在结果未明写操作（unknown），请点击「同步对账」确认远端实盘状态`}
              action={
                <Button size="small" danger onClick={() => setOpsOpen(true)}>
                  查看未决记录
                </Button>
              }
            />
          ) : null}

          <Space size={8} wrap style={{ width: "100%", justifyContent: "space-between" }}>
            <Space size={8} wrap>
              <Input.Search
                size="small"
                allowClear
                style={{ width: 220 }}
                placeholder="搜卡名 / Symbol / 合约 / ID / 所"
                value={searchText}
                onChange={(e) => setSearchText(e.target.value)}
              />
              <Select
                size="small"
                aria-label="卡片类型筛选"
                style={{ width: 106 }}
                value={typeFilter}
                onChange={setTypeFilter}
                options={typeOptions}
              />
              <Select
                size="small"
                style={{ width: 108 }}
                value={routeFilter}
                onChange={setRouteFilter}
                options={[
                  { value: "all", label: "全部路由" },
                  { value: "native", label: "原生路由" },
                  { value: "gc", label: "GC 跨所共享" },
                ]}
              />
              <Select
                size="small"
                allowClear
                placeholder="筛选交易所"
                style={{ width: 122 }}
                value={exchangeFilter}
                onChange={setExchangeFilter}
                options={exchangeOptions}
              />
            </Space>

            <Space size={8} wrap>
              <Select
                size="small"
                aria-label="卡片排序方式"
                style={{ width: 136 }}
                value={sortMode}
                onChange={(v) => setSortMode(v as SortMode)}
                options={[
                  { value: "newest", label: "最新新增优先" },
                  { value: "risk", label: "智能风险/持仓优先" },
                  { value: "state", label: "按卡片状态" },
                  { value: "venues", label: "按交易所组合" },
                ]}
              />
              <Space size={4}>
                <Switch
                  size="small"
                  checked={hideEmptyPaused}
                  onChange={setHideEmptyPaused}
                  aria-label="隐藏空仓暂停卡"
                />
                <Typography.Text type="secondary" style={{ fontSize: 12 }}>
                  隐藏空仓暂停卡
                </Typography.Text>
              </Space>
              {viewMode === "grid" && isWideViewport ? (
                <>
                  <Segmented
                    size="small"
                    aria-label="每行列数"
                    value={gridCols}
                    onChange={(v) => handleGridColsChange(v as GridColsMode)}
                    options={[
                      { value: "auto", label: "自动" },
                      { value: "3", label: "3列" },
                      { value: "4", label: "4列" },
                      { value: "5", label: "5列" },
                      { value: "6", label: "6列" },
                    ]}
                  />
                  <Select
                    size="small"
                    aria-label="卡片缩放"
                    style={{ width: 116 }}
                    value={gridDensity}
                    onChange={(v) => handleGridDensityChange(v as GridDensityMode)}
                    options={[
                      { value: "normal", label: "100% 标准" },
                      { value: "compact", label: "90% 紧凑" },
                      { value: "dense", label: "80% 超密" },
                    ]}
                  />
                </>
              ) : null}
              <Segmented
                size="small"
                aria-label="视图切换"
                value={viewMode}
                onChange={(v) => handleViewModeChange(v as ViewMode)}
                options={[
                  { value: "grid", label: "卡片", icon: <AppstoreOutlined /> },
                  { value: "table", label: "表格", icon: <UnorderedListOutlined /> },
                ]}
              />
            </Space>
          </Space>

          {/* Astro 同款轻量快捷状态筛选条（点击再点取消回全部） */}
          <div
            className="astro-quick-pills"
            style={{
              ["--ac-border" as string]: token.colorBorderSecondary,
              ["--ac-pill-bg" as string]: token.colorFillQuaternary,
              ["--ac-pill-active-bg" as string]: token.colorPrimaryBg,
              ["--ac-text" as string]: token.colorText,
              ["--ac-text-secondary" as string]: token.colorTextSecondary,
              ["--ac-primary" as string]: token.colorPrimary,
            }}
          >
            <button
              type="button"
              className={`astro-quick-pill ${stateFilter === "all" ? "astro-quick-pill--active" : ""}`}
              onClick={() => setStateFilter("all")}
            >
              <span>全部 ({kpi.total})</span>
            </button>
            <button
              type="button"
              className={`astro-quick-pill ${stateFilter === "holding" ? "astro-quick-pill--active" : ""}`}
              onClick={() => setStateFilter((prev) => (prev === "holding" ? "all" : "holding"))}
            >
              <span className="astro-pill-dot" style={{ background: "#22c55e" }} />
              <span>有持仓 ({kpi.holding})</span>
            </button>
            <button
              type="button"
              className={`astro-quick-pill ${stateFilter === "live_open" ? "astro-quick-pill--active" : ""}`}
              onClick={() => setStateFilter((prev) => (prev === "live_open" ? "all" : "live_open"))}
            >
              <span className="astro-pill-dot" style={{ background: "#16a34a" }} />
              <span>运行可开 ({kpi.runningLive})</span>
            </button>
            <button
              type="button"
              className={`astro-quick-pill ${stateFilter === "open_disabled" ? "astro-quick-pill--active" : ""}`}
              onClick={() => setStateFilter((prev) => (prev === "open_disabled" ? "all" : "open_disabled"))}
            >
              <span className="astro-pill-dot" style={{ background: "#1677ff" }} />
              <span>禁开/仅平 ({kpi.openDisabled})</span>
            </button>
            <button
              type="button"
              className={`astro-quick-pill ${stateFilter === "paused" ? "astro-quick-pill--active" : ""}`}
              onClick={() => setStateFilter((prev) => (prev === "paused" ? "all" : "paused"))}
            >
              <span className="astro-pill-dot" style={{ background: "#e26d75" }} />
              <span>已暂停 ({kpi.paused})</span>
            </button>
            {kpi.riskImbalance > 0 || stateFilter === "risk_imbalance" ? (
              <button
                type="button"
                className={`astro-quick-pill ${stateFilter === "risk_imbalance" ? "astro-quick-pill--active" : ""}`}
                onClick={() => setStateFilter((prev) => (prev === "risk_imbalance" ? "all" : "risk_imbalance"))}
              >
                <span className="astro-pill-dot" style={{ background: "#ef4444" }} />
                <span>风险失衡 ({kpi.riskImbalance})</span>
              </button>
            ) : null}
            {kpi.gateIssue > 0 || stateFilter === "gate_issue" ? (
              <button
                type="button"
                data-testid="astro-pill-gate-issue"
                className={`astro-quick-pill ${stateFilter === "gate_issue" ? "astro-quick-pill--active" : ""}`}
                onClick={() => setStateFilter((prev) => (prev === "gate_issue" ? "all" : "gate_issue"))}
              >
                <span
                  className="astro-pill-dot"
                  style={{ background: kpi.gateBlocked > 0 ? "#ef4444" : "#f59e0b" }}
                />
                <span>门禁异常 ({kpi.gateIssue})</span>
              </button>
            ) : null}
            {kpi.unknown > 0 || stateFilter === "unresolved" ? (
              <button
                type="button"
                className={`astro-quick-pill ${stateFilter === "unresolved" ? "astro-quick-pill--active" : ""}`}
                onClick={() => setStateFilter((prev) => (prev === "unresolved" ? "all" : "unresolved"))}
              >
                <span className="astro-pill-dot" style={{ background: "#ef4444" }} />
                <span>未决 ({kpi.unknown})</span>
              </button>
            ) : null}
          </div>

          {stateFilter === "unresolved" && filteredCards.length === 0 && snap.unknownCardIds.length > 0 ? (
            <Alert
              type="warning"
              showIcon
              message={`当前列表未展示已移除或不可见的未决卡片（共 ${snap.unknownCardIds.length} 条待对账记录），请打开审计与对账抽屉完成同步对账`}
              action={
                <Button size="small" type="primary" danger onClick={() => setOpsOpen(true)}>
                  打开审计抽屉对账
                </Button>
              }
            />
          ) : null}

          {viewMode === "grid" ? (
            <AstroCardsGrid
              cards={filteredCards}
              loading={snap.loading}
              switchStatus={sw}
              highlightCardId={detailCardId}
              pinnedIds={pinnedIds}
              fetchedAtMs={snap.fetchedAtMs}
              gridCols={gridCols}
              gridDensity={gridDensity}
              externalBusy={deleteBusy || deletePreview !== null}
              onTogglePin={handleTogglePin}
              onEditCard={(card, patch) => openEditModal(card, patch ?? null)}
              onInspectCard={(card) => setDetailCardId(card.id)}
              onCardMutated={(card) => astroCardsStore.replaceCard(card)}
              onRequestDeleteCard={handleRequestDelete}
              onCardDeleted={handleCardDeleted}
              onUnknownOp={handleCardUnknown}
              onBusyChange={handleToggleBusyChange}
              onOpenOps={() => setOpsOpen(true)}
            />
          ) : (
            <AstroCardsTable
              cards={filteredCards}
              loading={snap.loading}
              switchStatus={sw}
              highlightCardId={detailCardId}
              fetchedAtMs={snap.fetchedAtMs}
              externalBusy={deleteBusy || deletePreview !== null}
              onEditCard={(card) => openEditModal(card, null)}
              onInspectCard={(card) => setDetailCardId(card.id)}
              onCardMutated={(card) => astroCardsStore.replaceCard(card)}
              onUnknownOp={handleCardUnknown}
              onBusyChange={handleToggleBusyChange}
            />
          )}
        </Space>
      </Card>

      <AstroCardDetailDrawer
        open={detailCard !== null}
        card={detailCard}
        switchStatus={sw}
        deleteBusy={deleteBusy}
        externalBusy={toggleBusy || deletePreview !== null}
        onClose={() => setDetailCardId(null)}
        onEdit={(card) => openEditModal(card, null)}
        onDelete={(card) => void handleRequestDelete(card)}
        onCardSynced={(card) => astroCardsStore.replaceCard(card)}
        onCardDeleted={handleCardDeleted}
      />

      <AstroCardConfirmModal
        open={deletePreview !== null}
        preview={deletePreview}
        onCancel={() => setDeletePreview(null)}
        onPreviewReplaced={(nextPrev) => setDeletePreview(nextPrev)}
        onCardSynced={(card) => astroCardsStore.replaceCard(card)}
        onDeleted={handleCardDeleted}
        onUnknownOp={handleCardUnknown}
        onAfterDeleteRejected={() => void astroCardsStore.refresh({ silent: true, force: true })}
        onSuccess={(res) => {
          const targetId = res.deleted_card_id || deletePreview?.card_id || "";
          if (res.deleted && targetId) {
            handleCardDeleted(targetId);
          } else {
            setDeletePreview(null);
          }
          if (res.warning) {
            message.warning(res.warning, 6);
          } else {
            message.success("卡片已从 Astro 永久删除");
          }
        }}
      />

      <AstroCardEditModal
        open={editCard !== null}
        card={editCard}
        liveCard={liveEditCard}
        switchStatus={sw}
        initialPatch={editInitialPatch}
        onCancel={() => {
          setEditCard(null);
          setEditInitialPatch(null);
        }}
        onCardSynced={(card) => astroCardsStore.replaceCard(card)}
        onCommitted={(res: WebAstroCardCommitResponse) => {
          if (res.card) astroCardsStore.replaceCard(res.card);
          if (res.warning) {
            message.warning(res.warning, 6);
          } else {
            message.success("卡片参数已原地更新生效");
          }
          setEditCard(null);
          setEditInitialPatch(null);
        }}
      />

      <AstroCardOpsDrawer
        open={opsOpen}
        onClose={() => setOpsOpen(false)}
        onCardSynced={(card) => astroCardsStore.replaceCard(card)}
        onCardDeleted={handleCardDeleted}
      />

      <Modal
        open={enableSwitchModalOpen}
        onCancel={() => setEnableSwitchModalOpen(false)}
        title="确认开启网页改卡运行时开关"
        okText="确认开启"
        okButtonProps={{ danger: true, loading: switchBusy }}
        onOk={() => void handleEnableWrite()}
      >
        <Space direction="vertical" size={8}>
          <Alert
            type="warning"
            showIcon
            message="开启后允许在网页端及桌面端执行实盘 Astro 卡片参数修改与开关控制"
            description="本操作将写入审计账本并向手机端推送通知；您随时可点击顶部「一键降级只读」立即中断全部在途写入。"
          />
        </Space>
      </Modal>
    </Space>
  );
}
