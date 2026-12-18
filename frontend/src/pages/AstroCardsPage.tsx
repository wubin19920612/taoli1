import {
  AppstoreOutlined,
  AuditOutlined,
  ControlOutlined,
  ExclamationCircleOutlined,
  LockOutlined,
  ReloadOutlined,
  SafetyOutlined,
  UnlockOutlined,
  UnorderedListOutlined,
} from "@ant-design/icons";
import {
  Alert,
  Badge,
  Button,
  Card,
  Input,
  Modal,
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
import { useEffect, useMemo, useRef, useState } from "react";

import {
  updateWebAstroSwitch,
  type WebAstroCard,
  type WebAstroCardCommitResponse,
  type WebAstroCardParamChangesInput,
} from "../api/astroCards";
import { AstroCardDetailDrawer } from "../components/astro/AstroCardDetailDrawer";
import { AstroCardEditModal } from "../components/astro/AstroCardEditModal";
import { AstroCardOpsDrawer } from "../components/astro/AstroCardOpsDrawer";
import { AstroCardsGrid } from "../components/astro/AstroCardsGrid";
import { AstroCardsTable } from "../components/astro/AstroCardsTable";
import { astroCardsStore, useAstroCardsStore } from "../stores/astroCardsStore";

type StateFilter =
  | "all"
  | "holding"
  | "live_open"
  | "open_disabled"
  | "paused"
  | "risk_imbalance"
  | "unresolved";

type SortMode = "risk" | "state" | "venues";
type ViewMode = "grid" | "table";

const VIEW_STORAGE_KEY = "taoli1:astro-cards-view.v1";
const PINNED_STORAGE_KEY = "taoli1:astro-cards-pinned.v1";

function loadInitialViewMode(): ViewMode {
  try {
    const raw = window.localStorage.getItem(VIEW_STORAGE_KEY);
    if (raw === "table" || raw === "grid") return raw;
  } catch {
    // ignore storage errors
  }
  return "grid";
}

function loadPinnedIds(): Set<string> {
  try {
    const raw = window.localStorage.getItem(PINNED_STORAGE_KEY);
    if (!raw) return new Set();
    const parsed = JSON.parse(raw);
    if (Array.isArray(parsed)) {
      return new Set(parsed.filter((v): v is string => typeof v === "string" && v.length > 0));
    }
  } catch {
    // ignore storage errors
  }
  return new Set();
}

export function AstroCardsPage() {
  const { token } = theme.useToken();
  const snap = useAstroCardsStore({ autoPoll: true });

  const [searchText, setSearchText] = useState("");
  const [stateFilter, setStateFilter] = useState<StateFilter>("all");
  const [typeFilter, setTypeFilter] = useState<string>("ALL");
  const [routeFilter, setRouteFilter] = useState<string>("all");
  const [exchangeFilter, setExchangeFilter] = useState<string | undefined>(undefined);
  const [sortMode, setSortMode] = useState<SortMode>("risk");
  const [viewMode, setViewMode] = useState<ViewMode>(loadInitialViewMode);
  const [pinnedIds, setPinnedIds] = useState<Set<string>>(loadPinnedIds);
  const [hideEmptyPaused, setHideEmptyPaused] = useState(false);

  const [detailCardId, setDetailCardId] = useState<string | null>(null);
  const [editCard, setEditCard] = useState<WebAstroCard | null>(null);
  const [editInitialPatch, setEditInitialPatch] = useState<Partial<WebAstroCardParamChangesInput> | null>(null);
  const [opsOpen, setOpsOpen] = useState(false);
  const [switchBusy, setSwitchBusy] = useState(false);
  const [enableSwitchModalOpen, setEnableSwitchModalOpen] = useState(false);
  const deepLinkAppliedRef = useRef(false);

  const handleViewModeChange = (next: ViewMode) => {
    setViewMode(next);
    try {
      window.localStorage.setItem(VIEW_STORAGE_KEY, next);
    } catch {
      // ignore storage errors
    }
  };

  const handleTogglePin = (cardId: string) => {
    setPinnedIds((prev) => {
      const next = new Set(prev);
      if (next.has(cardId)) {
        next.delete(cardId);
      } else {
        next.add(cardId);
      }
      try {
        window.localStorage.setItem(PINNED_STORAGE_KEY, JSON.stringify(Array.from(next)));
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
    let runningLive = 0;
    let openDisabled = 0;
    let paused = 0;
    for (const c of snap.cards) {
      if (c.holding) holding += 1;
      if (c.leg_imbalance) imbalance += 1;
      if (c.leg_imbalance || c.risk.liq_level === "danger" || c.risk.liq_level === "breached") {
        riskImbalance += 1;
      }
      if (c.status && !c.disable_open) runningLive += 1;
      else if (c.status && c.disable_open) openDisabled += 1;
      else paused += 1;
    }
    return {
      total: snap.cards.length,
      holding,
      imbalance,
      riskImbalance,
      runningLive,
      openDisabled,
      paused,
      unknown: snap.unknownCardIds.length,
    };
  }, [snap.cards, snap.unknownCardIds]);

  const filteredCards = useMemo(() => {
    const q = searchText.trim().toLowerCase();
    const list = snap.cards.filter((c) => {
      if (hideEmptyPaused && !c.holding && !c.status && c.disable_open) {
        return false;
      }
      if (q) {
        const hay = [
          c.name,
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
        case "unresolved":
          return c.has_unresolved_op;
        default:
          return true;
      }
    });

    const sorted = [...list];
    if (sortMode === "state") {
      const rank: Record<string, number> = {
        running: 0,
        close_disabled: 1,
        open_disabled: 2,
        paused: 3,
      };
      sorted.sort((a, b) => (rank[a.state] ?? 9) - (rank[b.state] ?? 9) || b.notional_usdt - a.notional_usdt);
    } else if (sortMode === "venues") {
      sorted.sort((a, b) => `${a.venue_a}-${a.venue_b}`.localeCompare(`${b.venue_a}-${b.venue_b}`) || a.name.localeCompare(b.name));
    }
    if (pinnedIds.size > 0) {
      sorted.sort((a, b) => {
        const pa = a.id && pinnedIds.has(a.id) ? 0 : 1;
        const pb = b.id && pinnedIds.has(b.id) ? 0 : 1;
        return pa - pb;
      });
    }
    return sorted;
  }, [snap.cards, searchText, stateFilter, typeFilter, routeFilter, exchangeFilter, hideEmptyPaused, sortMode, pinnedIds]);

  const detailCard = useMemo(
    () => (detailCardId ? snap.cards.find((c) => c.id === detailCardId) ?? null : null),
    [detailCardId, snap.cards]
  );

  const liveEditCard = useMemo(
    () => (editCard?.id ? snap.cards.find((c) => c.id === editCard.id) ?? editCard : editCard),
    [editCard, snap.cards]
  );

  const sw = snap.switchStatus;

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
            <Tag color="blue">持仓 {kpi.holding} / {kpi.total}</Tag>
            <Tag color="green">运行可开 {kpi.runningLive}</Tag>
            {kpi.imbalance > 0 ? <Tag color="red">单腿失衡 {kpi.imbalance}</Tag> : null}
            {kpi.unknown > 0 ? (
              <Tag icon={<ExclamationCircleOutlined />} color="error">
                未决待对账 {kpi.unknown}
              </Tag>
            ) : null}
            {snap.cacheAgeMs !== null ? (
              <Typography.Text type="secondary" style={{ fontSize: 12 }}>
                缓存 {Math.round(snap.cacheAgeMs / 1000)}s
              </Typography.Text>
            ) : null}
          </Space>
        }
        extra={
          <Space size={8} wrap>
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
                style={{ width: 106 }}
                value={typeFilter}
                onChange={setTypeFilter}
                options={[
                  { value: "ALL", label: "全部类型" },
                  { value: "FF", label: "FF" },
                  { value: "FR", label: "FR" },
                  { value: "SF", label: "SF" },
                ]}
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
                style={{ width: 126 }}
                value={sortMode}
                onChange={(v) => setSortMode(v as SortMode)}
                options={[
                  { value: "risk", label: "智能风险排序" },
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

          {viewMode === "grid" ? (
            <AstroCardsGrid
              cards={filteredCards}
              loading={snap.loading}
              switchStatus={sw}
              highlightCardId={detailCardId}
              pinnedIds={pinnedIds}
              fetchedAtMs={snap.fetchedAtMs}
              onTogglePin={handleTogglePin}
              onEditCard={(card, patch) => openEditModal(card, patch ?? null)}
              onInspectCard={(card) => setDetailCardId(card.id)}
              onCardMutated={(card) => astroCardsStore.replaceCard(card)}
              onOpenOps={() => setOpsOpen(true)}
            />
          ) : (
            <AstroCardsTable
              cards={filteredCards}
              loading={snap.loading}
              switchStatus={sw}
              highlightCardId={detailCardId}
              fetchedAtMs={snap.fetchedAtMs}
              onEditCard={(card) => openEditModal(card, null)}
              onInspectCard={(card) => setDetailCardId(card.id)}
              onCardMutated={(card) => astroCardsStore.replaceCard(card)}
            />
          )}
        </Space>
      </Card>

      <AstroCardDetailDrawer
        open={detailCard !== null}
        card={detailCard}
        switchStatus={sw}
        onClose={() => setDetailCardId(null)}
        onEdit={(card) => openEditModal(card, null)}
        onCardSynced={(card) => astroCardsStore.replaceCard(card)}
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
