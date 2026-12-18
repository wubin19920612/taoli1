import {
  AuditOutlined,
  ControlOutlined,
  ExclamationCircleOutlined,
  LockOutlined,
  ReloadOutlined,
  SafetyOutlined,
  UnlockOutlined,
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
} from "../api/astroCards";
import { AstroCardDetailDrawer } from "../components/astro/AstroCardDetailDrawer";
import { AstroCardEditModal } from "../components/astro/AstroCardEditModal";
import { AstroCardOpsDrawer } from "../components/astro/AstroCardOpsDrawer";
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

export function AstroCardsPage() {
  const { token } = theme.useToken();
  const snap = useAstroCardsStore({ autoPoll: true });

  const [searchText, setSearchText] = useState("");
  const [stateFilter, setStateFilter] = useState<StateFilter>("all");
  const [typeFilter, setTypeFilter] = useState<string>("ALL");
  const [routeFilter, setRouteFilter] = useState<string>("all");
  const [exchangeFilter, setExchangeFilter] = useState<string | undefined>(undefined);
  const [sortMode, setSortMode] = useState<SortMode>("risk");
  const [hideEmptyPaused, setHideEmptyPaused] = useState(false);

  const [detailCardId, setDetailCardId] = useState<string | null>(null);
  const [editCard, setEditCard] = useState<WebAstroCard | null>(null);
  const [opsOpen, setOpsOpen] = useState(false);
  const [switchBusy, setSwitchBusy] = useState(false);
  const [enableSwitchModalOpen, setEnableSwitchModalOpen] = useState(false);
  const deepLinkAppliedRef = useRef(false);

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
    let runningLive = 0;
    for (const c of snap.cards) {
      if (c.holding) holding += 1;
      if (c.leg_imbalance) imbalance += 1;
      if (c.status && !c.disable_open) runningLive += 1;
    }
    return {
      total: snap.cards.length,
      holding,
      imbalance,
      runningLive,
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
    return sorted;
  }, [snap.cards, searchText, stateFilter, typeFilter, routeFilter, exchangeFilter, hideEmptyPaused, sortMode]);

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
                style={{ width: 230 }}
                placeholder="搜卡名 / Symbol / 合约 / ID / 所"
                value={searchText}
                onChange={(e) => setSearchText(e.target.value)}
              />
              <Segmented
                size="small"
                value={stateFilter}
                onChange={(v) => setStateFilter(v as StateFilter)}
                options={[
                  { label: "全部", value: "all" },
                  { label: `持仓(${kpi.holding})`, value: "holding" },
                  { label: "运行可开", value: "live_open" },
                  { label: "禁开/仅平", value: "open_disabled" },
                  { label: "暂停", value: "paused" },
                  { label: "风险失衡", value: "risk_imbalance" },
                  { label: `未决(${kpi.unknown})`, value: "unresolved" },
                ]}
              />
            </Space>

            <Space size={8} wrap>
              <Select
                size="small"
                style={{ width: 92 }}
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
                style={{ width: 126 }}
                value={exchangeFilter}
                onChange={setExchangeFilter}
                options={exchangeOptions}
              />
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
            </Space>
          </Space>

          <AstroCardsTable
            cards={filteredCards}
            loading={snap.loading}
            switchStatus={sw}
            highlightCardId={detailCardId}
            fetchedAtMs={snap.fetchedAtMs}
            onEditCard={(card) => setEditCard(card)}
            onInspectCard={(card) => setDetailCardId(card.id)}
            onCardMutated={(card) => astroCardsStore.replaceCard(card)}
          />
        </Space>
      </Card>

      <AstroCardDetailDrawer
        open={detailCard !== null}
        card={detailCard}
        switchStatus={sw}
        onClose={() => setDetailCardId(null)}
        onEdit={(card) => setEditCard(card)}
        onCardSynced={(card) => astroCardsStore.replaceCard(card)}
      />

      <AstroCardEditModal
        open={editCard !== null}
        card={editCard}
        liveCard={liveEditCard}
        switchStatus={sw}
        onCancel={() => setEditCard(null)}
        onCardSynced={(card) => astroCardsStore.replaceCard(card)}
        onCommitted={(res: WebAstroCardCommitResponse) => {
          if (res.card) astroCardsStore.replaceCard(res.card);
          if (res.warning) {
            message.warning(res.warning, 6);
          } else {
            message.success("卡片参数已原地更新生效");
          }
          setEditCard(null);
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
