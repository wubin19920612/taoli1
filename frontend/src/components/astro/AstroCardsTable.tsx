import { EditOutlined, ExclamationCircleOutlined, EyeOutlined, SyncOutlined } from "@ant-design/icons";
import { Button, Popconfirm, Progress, Space, Switch, Table, Tag, Tooltip, Typography, message, theme } from "antd";
import type { ColumnsType } from "antd/es/table";
import { memo, useCallback, useEffect, useMemo, useRef, useState } from "react";

import {
  AstroCardApiError,
  commitWebAstroCard,
  createIdempotencyKey,
  previewWebAstroCard,
  reconcileWebAstroOp,
  type CardToggleField,
  type WebAstroCard,
  type WebAstroCardCommitResponse,
  type WebAstroCardPreviewResponse,
  type WebAstroCardToggleInput,
  type WebAstroGuardianBadge,
  type WebAstroSwitchStatus,
} from "../../api/astroCards";
import { AstroCardConfirmModal } from "./AstroCardConfirmModal";
import {
  adlLevelMeta,
  buildPairMonitorUrlForCard,
  buildTriageUrlForCard,
  cardTimeSortKey,
  cardTypeMeta,
  formatAstroAmount,
  formatAstroFunding,
  formatAstroFundingCapDetail,
  formatAstroFundingCapInline,
  formatAstroIntervalTransitionCompact,
  formatAstroIntervalTransitionTooltip,
  formatAstroRationalityCompact,
  formatAstroRationalityTooltip,
  formatCardDisplayTitle,
  formatCardTouchLabel,
  formatCardTouchTooltip,
  formatCompactNum,
  formatFundingIntervalLabel,
  formatPct,
  formatStepTiersTooltip,
  formatUsdt,
  isL0Toggle,
  isNearFundingCap,
  isSpotBuyLeg,
  isSpotSellLeg,
  liqLevelColor,
  premiumSourceLabel,
  resolveAdlProxyNote,
  resolveLiqNote,
  stateTagMeta,
  toUnknownAstroCard,
  toggleFieldLabel,
} from "./AstroCardFormatters";
import { SettlementCountdownSingle } from "./settlementClock";

interface AstroCardsTableProps {
  cards: WebAstroCard[];
  loading?: boolean;
  compact?: boolean;
  switchStatus: WebAstroSwitchStatus | null;
  highlightCardId?: string | null;
  writeDisabledReason?: string | null;
  fetchedAtMs?: number | null;
  fallbackTargetMsByCardId?: Readonly<Record<string, number>>;
  externalBusy?: boolean;
  onEditCard: (card: WebAstroCard) => void;
  onInspectCard: (card: WebAstroCard, initialTab?: "overview" | "guardian") => void;
  onCardMutated: (card: WebAstroCard, meta?: { previousCard?: WebAstroCard; warning?: string | null }) => void;
  onUnknownOp?: (cardId: string, opId: string) => void;
  onBusyChange?: (busy: boolean) => void;
  onModalActiveChange?: (active: boolean) => void;
}

const TABLE_PAGINATION_CONFIG = {
  pageSize: 30,
  showSizeChanger: true,
  pageSizeOptions: [20, 30, 50, 100],
};
const TABLE_SCROLL_COMPACT = { x: 1140 };
const TABLE_SCROLL_FULL = { x: 1560 };

function astroCardRowKey(c: WebAstroCard): string {
  return c.id || `${c.name}-${c.type}-${c.buy_ex}-${c.sell_ex}`;
}

function resolveTableGuardianPill(badge: WebAstroGuardianBadge | null | undefined): {
  text: string;
  color: string;
  bleedText: string | null;
  degraded: boolean;
  tip: string;
} | null {
  if (!badge) return null;
  if (badge.watch_role === "ambush_open") {
    if (badge.severity !== "red" && badge.severity !== "yellow") return null;
    const isRed = badge.severity === "red";
    const text = isRed ? "🚨 埋伏有雷" : "⚠️ 埋伏警戒";
    return {
      text,
      color: isRed ? "error" : "warning",
      bleedText: null,
      degraded: Boolean(badge.data_degraded),
      tip: [badge.label || text, badge.primary_reason || "", "点击查看防飞刀体检"].filter(Boolean).join(" ｜ "),
    };
  }
  if (badge.post_close_hygiene) {
    return {
      text: "✅ 已平清 · 可停卡",
      color: "success",
      bleedText: null,
      degraded: false,
      tip: badge.hygiene_message || "安全平仓已归零，建议打开体检抽屉一键停卡（L0）",
    };
  }
  if (badge.verdict === "NEUTRAL_HOLD") return null;
  const meta: Record<string, { text: string; color: string }> = {
    EXIT_NOW: { text: "🔴 建议平仓", color: "error" },
    WATCH_REDUCE: { text: "🟡 警戒", color: "warning" },
    FAVORABLE_HOLD: { text: "🟢 利好", color: "success" },
    DATA_INCOMPLETE: { text: "⚪ 信息不全", color: "default" },
  };
  const matched = meta[badge.verdict];
  if (!matched) return null;
  const bleedText =
    badge.bleed_24h_usdt !== null &&
    Number.isFinite(badge.bleed_24h_usdt) &&
    badge.bleed_24h_usdt <= -1
      ? `日流血 ${Math.round(badge.bleed_24h_usdt)}U`
      : null;
  const degraded = Boolean(badge.data_degraded && badge.verdict !== "DATA_INCOMPLETE");
  return {
    text: matched.text,
    color: matched.color,
    bleedText,
    degraded,
    tip: [badge.primary_reason || badge.label || matched.text, "点击查看持仓体检"].filter(Boolean).join(" ｜ "),
  };
}

export const AstroCardsTable = memo(function AstroCardsTable({
  cards,
  loading = false,
  compact = false,
  switchStatus,
  highlightCardId,
  writeDisabledReason,
  fetchedAtMs,
  fallbackTargetMsByCardId,
  externalBusy = false,
  onEditCard,
  onInspectCard,
  onCardMutated,
  onUnknownOp,
  onBusyChange,
  onModalActiveChange,
}: AstroCardsTableProps) {
  const { token } = theme.useToken();
  const bgLower = token.colorBgContainer.toLowerCase();
  const isDark = bgLower.startsWith("#1") || bgLower.startsWith("#0");
  const [busyKey, setBusyKey] = useState<string | null>(null);
  const busyRef = useRef<string | null>(null);
  const [togglePreview, setTogglePreview] = useState<WebAstroCardPreviewResponse | null>(null);
  const [togglePayload, setTogglePayload] = useState<WebAstroCardToggleInput | undefined>(undefined);
  const [toggleSourceCard, setToggleSourceCard] = useState<WebAstroCard | null>(null);

  useEffect(() => {
    onModalActiveChange?.(togglePreview !== null);
  }, [togglePreview, onModalActiveChange]);

  useEffect(() => {
    onBusyChange?.(busyKey !== null || togglePreview !== null);
  }, [busyKey, togglePreview, onBusyChange]);

  useEffect(() => {
    return () => {
      onBusyChange?.(false);
    };
  }, [onBusyChange]);

  const effectiveWritable = Boolean(switchStatus?.effective) && !writeDisabledReason;
  const previewOnlyDryRun = Boolean(switchStatus?.dry_run_only) && !switchStatus?.effective && !writeDisabledReason;
  const disabledReason = writeDisabledReason || switchStatus?.reason || "当前为只读模式";
  const needToggleConfirm = switchStatus?.confirm_toggle ?? true;

  const latestRef = useRef({
    togglePreview,
    externalBusy,
    needToggleConfirm,
    previewOnlyDryRun,
    onCardMutated,
    onUnknownOp,
  });
  latestRef.current = {
    togglePreview,
    externalBusy,
    needToggleConfirm,
    previewOnlyDryRun,
    onCardMutated,
    onUnknownOp,
  };

  const handleL0Toggle = useCallback(async (card: WebAstroCard, field: CardToggleField, nextValue: boolean) => {
    const cur = latestRef.current;
    if (!card.id || busyRef.current !== null || cur.togglePreview !== null || cur.externalBusy) return;
    const key = `${card.id}:${field}`;
    busyRef.current = key;
    setBusyKey(key);
    try {
      const currentVal = field === "status" ? card.status : field === "disableOpen" ? card.disable_open : card.disable_close;
      const res = await commitWebAstroCard(card.id, {
        kind: "control",
        idempotency_key: createIdempotencyKey("l0"),
        toggle: { field, value: nextValue },
        expected_value: currentVal,
      });
      if (res.warning) {
        message.warning(res.warning, 6);
      } else {
        message.success(`${card.name}：${toggleFieldLabel(field)} 已更新`);
      }
      if (res.card) {
        latestRef.current.onCardMutated(res.card, { previousCard: card, warning: res.warning });
      }
    } catch (err: unknown) {
      if (err instanceof AstroCardApiError) {
        if (err.code === "WRITE_OUTCOME_UNKNOWN" && err.opId) {
          latestRef.current.onCardMutated(toUnknownAstroCard(err.conflictCard ?? card, err.opId), { previousCard: card });
          latestRef.current.onUnknownOp?.(card.id, err.opId);
        } else if (err.conflictCard) {
          latestRef.current.onCardMutated(err.conflictCard, { previousCard: card });
        }
        message.error(err.message);
      } else {
        message.error(err instanceof Error ? err.message : "快捷刹车提交失败");
      }
    } finally {
      if (busyRef.current === key) {
        busyRef.current = null;
        setBusyKey(null);
      }
    }
  }, []);

  const handleNonL0Toggle = useCallback(async (card: WebAstroCard, field: CardToggleField, nextValue: boolean) => {
    const cur = latestRef.current;
    if (!card.id || busyRef.current !== null || cur.togglePreview !== null || cur.externalBusy) return;
    const key = `${card.id}:${field}`;
    busyRef.current = key;
    setBusyKey(key);
    try {
      const toggle: WebAstroCardToggleInput = { field, value: nextValue };
      const prev = await previewWebAstroCard(card.id, { kind: "control", toggle });
      if (!prev.changed) {
        message.info("远端开关状态已与目标一致");
        latestRef.current.onCardMutated(prev.card, { previousCard: card });
        return;
      }
      if (!latestRef.current.needToggleConfirm && !latestRef.current.previewOnlyDryRun) {
        if (prev.allow_enable_live_blocked || !prev.preview_token) {
          latestRef.current.onCardMutated(prev.card, { previousCard: card });
          message.error(
            prev.allow_enable_live_blocked
              ? "服务端未开启 WEB_ASTRO_ALLOW_ENABLE_LIVE，禁止将卡片切入可开仓实盘态"
              : prev.risk_reasons[0] || "当前服务端策略阻断该开关变更"
          );
          return;
        }
        const res = await commitWebAstroCard(card.id, {
          kind: "control",
          idempotency_key: createIdempotencyKey("web"),
          preview_token: prev.preview_token,
          toggle,
        });
        if (res.warning) {
          message.warning(res.warning, 6);
        } else {
          message.success(`${card.name}：${toggleFieldLabel(field)} 已更新`);
        }
        if (res.card) {
          latestRef.current.onCardMutated(res.card, { previousCard: card, warning: res.warning });
        }
        return;
      }
      setToggleSourceCard(card);
      setTogglePayload(toggle);
      setTogglePreview(prev);
    } catch (err: unknown) {
      if (err instanceof AstroCardApiError) {
        if (err.code === "WRITE_OUTCOME_UNKNOWN" && err.opId) {
          latestRef.current.onCardMutated(toUnknownAstroCard(err.conflictCard ?? card, err.opId), { previousCard: card });
          latestRef.current.onUnknownOp?.(card.id, err.opId);
        } else if (err.conflictCard) {
          latestRef.current.onCardMutated(err.conflictCard, { previousCard: card });
        }
        message.error(err.message);
      } else {
        message.error(err instanceof Error ? err.message : "切换卡片开关失败");
      }
    } finally {
      if (busyRef.current === key) {
        busyRef.current = null;
        setBusyKey(null);
      }
    }
  }, []);

  const handleReconcile = useCallback(async (card: WebAstroCard) => {
    const cur = latestRef.current;
    if (!card.unresolved_op_id || busyRef.current !== null || cur.togglePreview !== null || cur.externalBusy) return;
    const key = `rec:${card.id}`;
    busyRef.current = key;
    setBusyKey(key);
    try {
      const res = await reconcileWebAstroOp(card.unresolved_op_id);
      message.info(`对账结果（${res.status}）：${res.message}`);
      if (res.card) {
        latestRef.current.onCardMutated(res.card, { previousCard: card });
      }
    } catch (err: unknown) {
      message.error(err instanceof Error ? err.message : "只读对账失败");
    } finally {
      if (busyRef.current === key) {
        busyRef.current = null;
        setBusyKey(null);
      }
    }
  }, []);

  const anyBusy = busyKey !== null || togglePreview !== null || externalBusy;

  const renderSwitchControl = useCallback(
    (card: WebAstroCard, field: CardToggleField, checked: boolean, shortLabel: string) => {
      const nextValue = !checked;
      const isL0 = isL0Toggle(card, field, nextValue);
      // 存在 unknown 未决操作时，仅允许 L0 禁开穿透，其余开关禁用并引导对账
      const blockedByUnknown = card.has_unresolved_op && !isL0;
      const canInteract =
        (effectiveWritable || (previewOnlyDryRun && !isL0)) && !blockedByUnknown && !anyBusy && Boolean(card.id);
      const tip = anyBusy
        ? "另一笔开关预览或确认正在进行中，请先完成或取消当前操作"
        : blockedByUnknown
          ? "本卡存在未决操作，请先点击「同步对账」（仅 L0 禁开刹车可用）"
          : !canInteract
            ? disabledReason
            : !needToggleConfirm && !previewOnlyDryRun
              ? `免确认直切（无冷却）：${toggleFieldLabel(field)} → ${nextValue ? "开启" : "关闭"}`
              : isL0
                ? `L0 快捷刹车：${toggleFieldLabel(field)} → ${nextValue ? "开启" : "关闭"}`
                : `点击弹窗确认（无冷却）：${toggleFieldLabel(field)} → ${nextValue ? "开启" : "关闭"}`;

      const sw = (
        <Switch
          size="small"
          aria-label={`${card.name}-${shortLabel}`}
          checked={checked}
          loading={busyKey === `${card.id}:${field}`}
          disabled={!canInteract}
          onChange={() => {
            if (isL0) {
              if (!needToggleConfirm) {
                void handleL0Toggle(card, field, nextValue);
              }
            } else {
              void handleNonL0Toggle(card, field, nextValue);
            }
          }}
        />
      );

      return (
        <Tooltip title={tip}>
          <Space size={4} style={{ display: "inline-flex", alignItems: "center" }}>
            <Typography.Text type="secondary" style={{ fontSize: 11, minWidth: 24 }}>
              {shortLabel}
            </Typography.Text>
            {isL0 && canInteract && needToggleConfirm ? (
              <Popconfirm
                title={`确认立即执行 L0 刹车：${card.name} ${toggleFieldLabel(field)} → ${nextValue ? "开启" : "关闭"}？`}
                okText="立即刹车"
                cancelText="取消"
                onConfirm={() => void handleL0Toggle(card, field, nextValue)}
              >
                <span>{sw}</span>
              </Popconfirm>
            ) : (
              sw
            )}
          </Space>
        </Tooltip>
      );
    },
    [
      effectiveWritable,
      previewOnlyDryRun,
      anyBusy,
      disabledReason,
      needToggleConfirm,
      busyKey,
      handleL0Toggle,
      handleNonL0Toggle,
    ]
  );

  const fullColumns = useMemo<ColumnsType<WebAstroCard>>(() => [
    {
      title: "卡片 / 路由",
      key: "identity",
      width: compact ? 180 : 210,
      fixed: compact ? undefined : "left",
      render: (_, card) => {
        const st = stateTagMeta(card.state);
        const typeMeta = cardTypeMeta(card.type);
        const displayTitle = formatCardDisplayTitle(card);
        const titleCollapsed = displayTitle !== (card.name || "").trim();
        const gPill = resolveTableGuardianPill(card.guardian);
        return (
          <Space direction="vertical" size={2}>
            <Space size={4} wrap>
              <Tooltip title={titleCollapsed ? `原始名：${card.name}` : undefined}>
                <Button
                  type="link"
                  size="small"
                  style={{ padding: 0, height: "auto", fontWeight: 600 }}
                  onClick={() => onInspectCard(card)}
                >
                  {displayTitle}
                </Button>
              </Tooltip>
              <Tooltip title={`${typeMeta.code}（${typeMeta.shortTitle}）`}>
                <Tag
                  color={typeMeta.color}
                  style={{ margin: 0, fontWeight: 700, fontFamily: "ui-monospace, monospace" }}
                >
                  {typeMeta.code}
                </Tag>
              </Tooltip>
              <Tag color={st.color} style={{ margin: 0 }}>
                {st.label}
              </Tag>
            </Space>
            <Space size={4} wrap>
              <Typography.Text type="secondary" style={{ fontSize: 11 }}>
                {card.venue_a} → {card.venue_b}
              </Typography.Text>
              {card.route_variant === "gc" ? (
                <Tag color="purple" style={{ margin: 0, fontSize: 10 }}>
                  GC
                </Tag>
              ) : null}
              {card.dex_a && card.dex_a !== "main" ? (
                <Tag color="geekblue" style={{ margin: 0, fontSize: 10 }}>
                  A:{card.dex_a}
                </Tag>
              ) : null}
              {card.dex_b && card.dex_b !== "main" ? (
                <Tag color="geekblue" style={{ margin: 0, fontSize: 10 }}>
                  B:{card.dex_b}
                </Tag>
              ) : null}
            </Space>
            {gPill ||
            card.has_unresolved_op ||
            card.leg_imbalance ||
            card.stale ||
            card.open_gate?.overall_state === "blocked" ||
            card.open_gate?.overall_state === "warning" ? (
              <Space size={4} wrap>
                {gPill ? (
                  <>
                    <Tooltip title={gPill.tip}>
                      <Tag
                        color={gPill.color}
                        data-testid={`astro-table-guardian-pill-${card.id ?? card.name}`}
                        onClick={() => onInspectCard(card, "guardian")}
                        style={{ margin: 0, fontSize: 10, fontWeight: 600, cursor: "pointer" }}
                      >
                        {gPill.text}
                      </Tag>
                    </Tooltip>
                    {gPill.bleedText ? (
                      <Tag
                        color="red"
                        onClick={() => onInspectCard(card, "guardian")}
                        style={{ margin: 0, fontSize: 10, fontWeight: 600, cursor: "pointer" }}
                      >
                        {gPill.bleedText}
                      </Tag>
                    ) : null}
                    {gPill.degraded ? (
                      <Tooltip title="部分保镖数据源缺失或陈旧（已降级标注）">
                        <Tag
                          color="default"
                          onClick={() => onInspectCard(card, "guardian")}
                          style={{ margin: 0, fontSize: 10, cursor: "pointer" }}
                        >
                          数据降级
                        </Tag>
                      </Tooltip>
                    ) : null}
                  </>
                ) : null}
                {card.has_unresolved_op ? (
                  <Tag icon={<ExclamationCircleOutlined />} color="error" style={{ margin: 0, fontSize: 10 }}>
                    未决需对账
                  </Tag>
                ) : null}
                {card.leg_imbalance ? (
                  <Tag color="red" style={{ margin: 0, fontSize: 10 }}>
                    单腿失衡
                  </Tag>
                ) : null}
                {card.open_gate && (card.open_gate.overall_state === "blocked" || card.open_gate.overall_state === "warning") ? (
                  <Tooltip title={`${card.open_gate.summary}${card.open_gate.action_hint ? ` · ${card.open_gate.action_hint}` : ""}`}>
                    <Tag
                      color={card.open_gate.overall_state === "blocked" ? "error" : "warning"}
                      style={{ margin: 0, fontSize: 10 }}
                    >
                      {card.open_gate.overall_state === "blocked" ? "门禁阻断" : "门禁预警"}
                    </Tag>
                  </Tooltip>
                ) : null}
                {card.stale ? (
                  <Tooltip title={card.metric_error || "行情快照已过期"}>
                    <Tag color="warning" style={{ margin: 0, fontSize: 10 }}>
                      行情旧
                    </Tag>
                  </Tooltip>
                ) : null}
              </Space>
            ) : null}
          </Space>
        );
      },
    },
    {
      title: "三开关控制",
      key: "switches",
      width: 112,
      render: (_, card) => (
        <Space direction="vertical" size={2}>
          {renderSwitchControl(card, "status", card.status, "启用")}
          {renderSwitchControl(card, "disableOpen", card.disable_open, "禁开")}
          {renderSwitchControl(card, "disableClose", card.disable_close, "禁平")}
        </Space>
      ),
    },
    {
      title: "仓位 / 均价 / 占用率",
      key: "position",
      width: compact ? 175 : 200,
      render: (_, card) => (
        <Space direction="vertical" size={2} style={{ width: "100%" }}>
          <Space size={6} wrap>
            <Typography.Text strong={card.holding}>
              {card.holding ? formatUsdt(card.notional_usdt, 1) : "空仓"}
            </Typography.Text>
            {card.unrealized_usdt !== null ? (
              <Typography.Text
                style={{
                  fontSize: 12,
                  color: card.unrealized_usdt >= 0 ? token.colorSuccess : token.colorError,
                }}
              >
                浮盈 {card.unrealized_usdt >= 0 ? "+" : ""}
                {card.unrealized_usdt.toFixed(2)} U
              </Typography.Text>
            ) : null}
          </Space>
          {card.holding ? (
            <>
              <Typography.Text type="secondary" style={{ fontSize: 11 }}>
                A: {formatCompactNum(card.qty_a, 3)} @ {formatCompactNum(card.avg_open_a, 4)} ({formatUsdt(card.leg_a_notional, 0)})
              </Typography.Text>
              <Typography.Text type="secondary" style={{ fontSize: 11 }}>
                B: {formatCompactNum(card.qty_b, 3)} @ {formatCompactNum(card.avg_open_b, 4)} ({formatUsdt(card.leg_b_notional, 0)})
              </Typography.Text>
            </>
          ) : null}
          {card.utilization_pct !== null ? (
            <Tooltip title="单腿口径占用率 = max(买腿成本名义, 卖腿成本名义) / 总仓位上限">
              <div style={{ display: "flex", alignItems: "center", gap: 6 }}>
                <Progress
                  percent={Math.min(100, Math.round(card.utilization_pct))}
                  size="small"
                  showInfo={false}
                  style={{ width: 70, margin: 0 }}
                  strokeColor={card.utilization_pct >= 90 ? token.colorError : token.colorPrimary}
                />
                <Typography.Text type="secondary" style={{ fontSize: 11 }}>
                  {card.utilization_pct.toFixed(0)}% (单腿)
                </Typography.Text>
              </div>
            </Tooltip>
          ) : null}
        </Space>
      ),
    },
    {
      title: "开清条件 vs 实开实清",
      key: "spreads",
      width: compact ? 165 : 185,
      render: (_, card) => {
        const hasStepOpen = Boolean(card.has_step_open);
        const hasStepClose = Boolean(card.has_step_close);
        const tip =
          hasStepOpen || hasStepClose
            ? [
                hasStepOpen ? formatStepTiersTooltip("梯度开仓", card.step_open_tiers, { capped: Boolean(card.step_open_capped) }) : "",
                hasStepClose ? formatStepTiersTooltip("梯度清仓", card.step_close_tiers) : "",
              ].filter(Boolean).join(" ｜ ")
            : card.ratio_mode
              ? `比值卡换算链：基准 ${card.regression_value ?? "—"} / 倍率 ${card.rate_multiply ?? "1"} / 原始开=${card.raw_open_position ?? "—"} 清=${card.raw_close_position ?? "—"}`
              : `原始值：开=${card.raw_open_position ?? "—"} / 清=${card.raw_close_position ?? "—"}`;
        return (
          <Space direction="vertical" size={2}>
            <Tooltip title={tip}>
              <div style={{ fontSize: 12 }}>
                条件：<strong>{card.open_auto ? formatPct(card.open_condition_pct) : "不自动"}</strong>
                {hasStepOpen ? <Tag color="blue" style={{ marginLeft: 3, marginRight: 0, fontSize: 10, lineHeight: "14px", paddingInline: 3 }}>梯</Tag> : null}
                {" / "}
                <strong>{card.close_auto ? formatPct(card.close_condition_pct) : "不自动"}</strong>
                {hasStepClose ? <Tag color="blue" style={{ marginLeft: 3, marginRight: 0, fontSize: 10, lineHeight: "14px", paddingInline: 3 }}>梯</Tag> : null}
              </div>
            </Tooltip>
          <div style={{ fontSize: 12 }}>
            实盘：
            <Typography.Text
              style={{
                color:
                  card.gap_to_open !== null && card.gap_to_open >= 0
                    ? token.colorSuccess
                    : undefined,
              }}
            >
              {formatPct(card.open_spread_now)}
            </Typography.Text>{" "}
            / {formatPct(card.close_spread_now)}
          </div>
          {card.gap_to_open !== null || card.gap_to_close !== null ? (
            <Typography.Text type="secondary" style={{ fontSize: 11 }}>
              距开 {formatPct(card.gap_to_open, 2, true)} · 距清 {formatPct(card.gap_to_close, 2, true)}
            </Typography.Text>
          ) : null}
        </Space>
        );
      },
    },
    {
      title: "上限 / 单笔 / 杠杆",
      key: "limits",
      width: 155,
      render: (_, card) => (
        <Space direction="vertical" size={2}>
          <div style={{ fontSize: 12 }}>
            总上限：
            {card.has_step_open && card.step_open_limit_usdt != null ? (
              <>
                <strong>{formatAstroAmount(card.step_open_limit_usdt)} / {formatAstroAmount(card.max_trade_usdt)} U</strong>
                <Tag color="blue" style={{ marginLeft: 3, marginRight: 0, fontSize: 10, lineHeight: "14px", paddingInline: 3 }}>梯</Tag>
              </>
            ) : (
              <strong>{formatUsdt(card.max_trade_usdt, 0)}</strong>
            )}
          </div>
          <Typography.Text type="secondary" style={{ fontSize: 11 }}>
            单笔：{formatCompactNum(card.min_notional, 0)}~{formatCompactNum(card.max_notional, 0)} U
          </Typography.Text>
          <Typography.Text type="secondary" style={{ fontSize: 11 }}>
            杠杆：{card.leverage ?? "—"}x
          </Typography.Text>
        </Space>
      ),
    },
    ...(!compact
      ? [
          {
            title: "溢价指数",
            key: "premium",
            width: 125,
            render: (_: unknown, card: WebAstroCard) => {
              const denoisedA = card.premium_raw_pct_a !== null && card.premium_raw_pct_a !== undefined;
              const denoisedB = card.premium_raw_pct_b !== null && card.premium_raw_pct_b !== undefined;
              return (
                <Space direction="vertical" size={2}>
                  <Tooltip
                    title={
                      denoisedA
                        ? `A腿 2m去噪中位 ${formatPct(card.premium_pct_a, 2, true)}（瞬时 ${formatPct(card.premium_raw_pct_a, 2, true)}）`
                        : `A腿来源：${premiumSourceLabel(card.premium_source_a)}`
                    }
                  >
                    <Typography.Text style={{ fontSize: 12 }}>
                      A: {formatPct(card.premium_pct_a, 3, true)}
                      {denoisedA ? <sup style={{ fontSize: 9.5, color: token.colorPrimary, marginLeft: 1 }}>稳</sup> : null}
                    </Typography.Text>
                  </Tooltip>
                  <Tooltip
                    title={
                      denoisedB
                        ? `B腿 2m去噪中位 ${formatPct(card.premium_pct_b, 2, true)}（瞬时 ${formatPct(card.premium_raw_pct_b, 2, true)}）`
                        : `B腿来源：${premiumSourceLabel(card.premium_source_b)}`
                    }
                  >
                    <Typography.Text style={{ fontSize: 12 }}>
                      B: {formatPct(card.premium_pct_b, 3, true)}
                      {denoisedB ? <sup style={{ fontSize: 9.5, color: token.colorPrimary, marginLeft: 1 }}>稳</sup> : null}
                    </Typography.Text>
                  </Tooltip>
                </Space>
              );
            },
          },
        ]
      : []),
    {
      title: "费率 / 倒计时",
      key: "funding",
      width: compact ? 168 : 190,
      render: (_, card) => {
        const cardFallbackTargetMs =
          card.id && fallbackTargetMsByCardId && card.id in fallbackTargetMsByCardId
            ? fallbackTargetMsByCardId[card.id]
            : fetchedAtMs !== null &&
                fetchedAtMs !== undefined &&
                card.next_settlement_in_s !== null
              ? fetchedAtMs + card.next_settlement_in_s * 1000
              : null;
        const isSpotA = isSpotBuyLeg(card.type);
        const isSpotB = isSpotSellLeg(card.type);
        const capInlineA = formatAstroFundingCapInline(card.funding_rate_a, card.funding_cap_pct_a, card.funding_floor_pct_a, isSpotA);
        const capInlineB = formatAstroFundingCapInline(card.funding_rate_b, card.funding_cap_pct_b, card.funding_floor_pct_b, isSpotB);
        const nearCapA = isNearFundingCap(card.funding_rate_a, card.funding_cap_pct_a, card.funding_floor_pct_a, isSpotA);
        const nearCapB = isNearFundingCap(card.funding_rate_b, card.funding_cap_pct_b, card.funding_floor_pct_b, isSpotB);
        const tableFundingTip = `买腿（${card.venue_a || card.buy_ex}）：${formatAstroFundingCapDetail(card.funding_cap_pct_a, card.funding_floor_pct_a, isSpotA)}${nearCapA ? " [逼近上限]" : ""} ｜ 卖腿（${card.venue_b || card.sell_ex}）：${formatAstroFundingCapDetail(card.funding_cap_pct_b, card.funding_floor_pct_b, isSpotB)}${nearCapB ? " [逼近上限]" : ""}${card.rationality?.funding_drift_warning ? ` ｜ ⚠️ 稳态净资费 ${formatPct(card.rationality.steady_net_hourly_pct, 3, true)}/h` : ""}`;
        const ratCompact = formatAstroRationalityCompact(card);
        const ratColor =
          ratCompact?.tone === "green"
            ? token.colorSuccess
            : ratCompact?.tone === "red"
              ? token.colorError
              : ratCompact?.tone === "orange"
                ? token.colorWarning
                : ratCompact?.tone === "blue"
                  ? token.colorPrimary
                  : undefined;
        const ivCompact = formatAstroIntervalTransitionCompact(card);
        const ivColor =
          ivCompact?.tone === "green"
            ? token.colorSuccess
            : ivCompact?.tone === "red"
              ? token.colorError
              : ivCompact?.tone === "orange"
                ? token.colorWarning
                : ivCompact?.tone === "blue"
                  ? token.colorPrimary
                  : ivCompact?.tone === "purple"
                    ? (isDark ? "#c084fc" : "#7c3aed")
                    : undefined;
        return (
          <Space direction="vertical" size={2}>
            <div
              style={{ fontSize: 11.5, fontVariantNumeric: "tabular-nums", whiteSpace: "nowrap", letterSpacing: "-0.02em" }}
              title={tableFundingTip}
            >
              {card.funding_diff_pct !== null ? (
                <Typography.Text
                  strong
                  style={{
                    marginRight: 5,
                    color:
                      card.funding_diff_pct > 0
                        ? token.colorSuccess
                        : card.funding_diff_pct < 0
                          ? token.colorError
                          : undefined,
                  }}
                >
                  {formatAstroFunding(card.funding_diff_pct, true)}
                </Typography.Text>
              ) : null}
              {isSpotA ? (
                <span style={{ color: token.colorTextSecondary }}>--</span>
              ) : (
                <>
                  <span>{formatAstroFunding(card.funding_rate_a)}</span>
                  <span style={{ color: token.colorTextQuaternary }}>/</span>
                  <span
                    style={
                      card.funding_interval_h_a === 1
                        ? { color: token.colorError, fontWeight: 700 }
                        : card.funding_interval_h_a === 4
                          ? { color: token.colorPrimary, fontWeight: 700 }
                          : undefined
                    }
                  >
                    {formatFundingIntervalLabel(card.funding_interval_h_a)}
                  </span>
                  <span style={{ color: token.colorTextQuaternary }}>/</span>
                  <span style={nearCapA ? { color: token.colorError, fontWeight: 600 } : { color: token.colorTextSecondary }}>
                    {capInlineA}
                  </span>
                </>
              )}
              <span style={{ margin: "0 3px", color: token.colorTextQuaternary }}>|</span>
              {isSpotB ? (
                <span style={{ color: token.colorTextSecondary }}>--</span>
              ) : (
                <>
                  <span>{formatAstroFunding(card.funding_rate_b)}</span>
                  <span style={{ color: token.colorTextQuaternary }}>/</span>
                  <span
                    style={
                      card.funding_interval_h_b === 1
                        ? { color: token.colorError, fontWeight: 700 }
                        : card.funding_interval_h_b === 4
                          ? { color: token.colorPrimary, fontWeight: 700 }
                          : undefined
                    }
                  >
                    {formatFundingIntervalLabel(card.funding_interval_h_b)}
                  </span>
                  <span style={{ color: token.colorTextQuaternary }}>/</span>
                  <span style={nearCapB ? { color: token.colorError, fontWeight: 600 } : { color: token.colorTextSecondary }}>
                    {capInlineB}
                  </span>
                </>
              )}
            </div>
            {ivCompact ? (
              <Tooltip title={formatAstroIntervalTransitionTooltip(card)}>
                <Typography.Text
                  style={{ fontSize: 11, color: ivColor, fontWeight: 600, cursor: "help" }}
                  data-testid="astro-table-interval-progress"
                >
                  周期：{ivCompact.text}
                </Typography.Text>
              </Tooltip>
            ) : null}
            {ratCompact ? (
              <Tooltip title={formatAstroRationalityTooltip(card)}>
                <Typography.Text
                  style={{ fontSize: 11, color: ratColor, fontWeight: 600, cursor: "help" }}
                  data-testid="astro-table-rationality"
                >
                  稳态：{ratCompact.text}
                </Typography.Text>
              </Tooltip>
            ) : null}
            <Typography.Text type="secondary" style={{ fontSize: 11 }}>
              结算：
              <SettlementCountdownSingle
                nextFundingAtA={card.next_funding_at_a}
                nextFundingAtB={card.next_funding_at_b}
                fallbackTargetMs={cardFallbackTargetMs}
                fallbackSeconds={card.next_settlement_in_s}
              />
            </Typography.Text>
          </Space>
        );
      },
    },
    {
      title: "强平 / ADL 代理",
      key: "risk",
      width: compact ? 165 : 188,
      render: (_, card) => {
        const liqColor = liqLevelColor(card.risk.liq_level);
        const adlMeta = adlLevelMeta(card.risk.adl_proxy_level);
        const isLive = card.risk.data_source === "live";
        const isCrossShared =
          card.risk.liq_source_a === "live_cross_shared" ||
          card.risk.liq_source_b === "live_cross_shared";
        const sharedMmr = card.risk.account_mmr_pct_b ?? card.risk.account_mmr_pct_a ?? null;
        const anyStale = Boolean(card.risk.account_stale_a || card.risk.account_stale_b);
        return (
          <Space direction="vertical" size={2}>
            {card.risk.spot_exit_limit_severity ? (
              <Tooltip title={card.risk.spot_exit_limit_brief || "现货卖出临近或跌穿交易所限价下限"}>
                <Tag
                  color={card.risk.spot_exit_limit_severity === "warn" ? "orange" : "red"}
                  data-testid={`astro-table-spot-exit-tag-${card.id ?? card.name}`}
                  style={{ margin: 0, fontSize: 10, fontWeight: 600 }}
                >
                  现货卖出受限
                </Tag>
              </Tooltip>
            ) : null}
            <Tooltip title={`${resolveLiqNote(card.risk)}${card.risk.theoretical_guide_note ? ` ｜ ${card.risk.theoretical_guide_note}` : ""}`}>
              <Space size={4} wrap>
                {isLive ? (
                  <Tag color={liqColor ?? "blue"} style={{ margin: 0, fontSize: 10 }}>
                    实盘
                  </Tag>
                ) : card.holding ? (
                  <Tag color={card.risk.theoretical_price_inflation_warn ? "orange" : "default"} style={{ margin: 0, fontSize: 10 }}>
                    {card.risk.theoretical_price_inflation_warn ? "理论估⚠" : "理论估"}
                  </Tag>
                ) : null}
                {card.risk.worst_liq_dist_pct === null ? (
                  isCrossShared ? (
                    <Typography.Text
                      style={{
                        fontSize: 12,
                        fontWeight: 600,
                        color:
                          liqColor === "red"
                            ? token.colorError
                            : liqColor === "orange"
                              ? token.colorWarning
                              : undefined,
                      }}
                    >
                      {anyStale
                        ? "全仓(陈旧)"
                        : `全仓共享${sharedMmr !== null ? ` · MMR ${sharedMmr.toFixed(0)}%` : ""}`}
                    </Typography.Text>
                  ) : (
                    <Typography.Text type="secondary" italic style={{ fontSize: 12 }}>
                      — {isLive ? "" : "(理论估)"}
                    </Typography.Text>
                  )
                ) : card.risk.worst_liq_dist_pct <= 0 ? (
                  <Tag color="red" style={{ margin: 0 }}>
                    {isLive ? "已临强平" : "理论已穿透，请核对交易所"}
                  </Tag>
                ) : (
                  <Typography.Text
                    italic={!isLive}
                    strong={isLive}
                    type={liqColor ? undefined : "secondary"}
                    style={{
                      fontSize: 12,
                      color:
                        liqColor === "red"
                          ? token.colorError
                          : liqColor === "orange"
                            ? token.colorWarning
                            : undefined,
                    }}
                  >
                    {isLive ? "" : "≈ "}
                    {card.risk.worst_liq_dist_pct.toFixed(1)}%
                  </Typography.Text>
                )}
              </Space>
            </Tooltip>
            <Tooltip
              title={`${resolveAdlProxyNote(card.risk)}${card.risk.adl_proxy_drivers.length ? ` 驱动：${card.risk.adl_proxy_drivers.join("、")}` : ""}`}
            >
              <Space size={4}>
                <Typography.Text type="secondary" style={{ fontSize: 11 }}>
                  ADL代理
                </Typography.Text>
                <Tag color={adlMeta.color} style={{ margin: 0, fontSize: 10 }}>
                  {adlMeta.label}
                  {card.risk.adl_proxy_score !== null ? ` ${card.risk.adl_proxy_score.toFixed(0)}` : ""}
                </Tag>
              </Space>
            </Tooltip>
          </Space>
        );
      },
    },
    {
      title: "最近变动",
      key: "last_touched",
      width: compact ? 104 : 114,
      sorter: (a, b) => cardTimeSortKey(a) - cardTimeSortKey(b),
      render: (_, card) => {
        const text = formatCardTouchLabel(card.last_touched_at_ms, card.last_touch_kind);
        if (!text) {
          return <Typography.Text type="secondary" style={{ fontSize: 12 }}>—</Typography.Text>;
        }
        return (
          <Typography.Text
            style={{
              fontSize: 12,
              fontVariantNumeric: "tabular-nums",
              color:
                card.last_touch_kind === "created"
                  ? token.colorSuccess
                  : card.last_touch_kind === "seen"
                    ? token.colorWarning
                    : token.colorPrimary,
            }}
            title={formatCardTouchTooltip(card)}
          >
            {text}
          </Typography.Text>
        );
      },
    },
    {
      title: "操作",
      key: "actions",
      width: compact ? 236 : 262,
      fixed: compact ? undefined : "right",
      render: (_, card) => {
        const spreadUrl = buildPairMonitorUrlForCard(card);
        const triageUrl = buildTriageUrlForCard(card);
        return (
          <Space size={4} wrap>
            {card.has_unresolved_op && card.unresolved_op_id ? (
              <Button
                size="small"
                danger
                icon={<SyncOutlined />}
                loading={busyKey === `rec:${card.id}`}
                onClick={() => void handleReconcile(card)}
              >
                同步对账
              </Button>
            ) : (
              <Tooltip title={effectiveWritable || previewOnlyDryRun ? "修改卡片参数" : disabledReason}>
                <Button
                  size="small"
                  type="primary"
                  ghost
                  icon={<EditOutlined />}
                  disabled={(!effectiveWritable && !previewOnlyDryRun) || !card.id}
                  onClick={() => onEditCard(card)}
                >
                  改参数
                </Button>
              </Tooltip>
            )}
            {spreadUrl ? (
              <a
                href={spreadUrl}
                className="ant-btn ant-btn-sm ant-btn-default"
                data-testid={`astro-table-spread-link-${card.id ?? card.name}`}
                aria-label={`价差-${card.name}`}
                title="直接打开价差查询历史曲线（Ctrl+点击或中键新标签页打开）"
                style={{
                  display: "inline-flex",
                  alignItems: "center",
                  gap: 3,
                  paddingInline: 6,
                  height: 24,
                  lineHeight: "22px",
                  textDecoration: "none",
                  borderColor: "rgba(16, 185, 129, 0.42)",
                  color: "#059669",
                  background: "rgba(16, 185, 129, 0.1)",
                }}
                onClick={(e) => {
                  if (e.button !== 0 || e.metaKey || e.ctrlKey || e.shiftKey || e.altKey) {
                    return;
                  }
                  e.preventDefault();
                  window.history.pushState({}, "", spreadUrl);
                  window.dispatchEvent(new Event("taoli1:navigate"));
                }}
              >
                <svg
                  width="11"
                  height="11"
                  viewBox="0 0 16 16"
                  fill="none"
                  stroke="currentColor"
                  strokeWidth="1.9"
                  strokeLinecap="round"
                  strokeLinejoin="round"
                  aria-hidden="true"
                >
                  <polyline points="1.5,11.5 5.5,7.5 9,9.8 14.5,3.5" />
                  <polyline points="11,3.5 14.5,3.5 14.5,7" />
                </svg>
                价差
              </a>
            ) : null}
            {triageUrl ? (
              <a
                href={triageUrl}
                className="ant-btn ant-btn-sm ant-btn-default"
                data-testid={`astro-table-triage-link-${card.id ?? card.name}`}
                aria-label={`研判-${card.name}`}
                title="去一屏研判查看该路线（Ctrl+点击或中键新标签页打开）"
                style={{ display: "inline-flex", alignItems: "center", paddingInline: 6, height: 24, lineHeight: "22px", textDecoration: "none" }}
                onClick={(e) => {
                  if (e.button !== 0 || e.metaKey || e.ctrlKey || e.shiftKey || e.altKey) {
                    return;
                  }
                  e.preventDefault();
                  window.history.pushState({}, "", triageUrl);
                  window.dispatchEvent(new Event("taoli1:navigate"));
                }}
              >
                ↗ 研判
              </a>
            ) : null}
            <Button size="small" icon={<EyeOutlined />} onClick={() => onInspectCard(card)} aria-label={`详情-${card.name}`} />
          </Space>
        );
      },
    },
  ], [
    compact,
    token,
    isDark,
    renderSwitchControl,
    fallbackTargetMsByCardId,
    fetchedAtMs,
    busyKey,
    effectiveWritable,
    previewOnlyDryRun,
    disabledReason,
    onEditCard,
    onInspectCard,
    handleReconcile,
  ]);

  const rowClassName = useCallback(
    (c: WebAstroCard) => (highlightCardId && c.id === highlightCardId ? "astro-card-row-highlight" : ""),
    [highlightCardId]
  );

  return (
    <>
      <Table
        size="small"
        loading={loading}
        pagination={compact ? false : TABLE_PAGINATION_CONFIG}
        scroll={compact ? TABLE_SCROLL_COMPACT : TABLE_SCROLL_FULL}
        rowKey={astroCardRowKey}
        rowClassName={rowClassName}
        columns={fullColumns}
        dataSource={cards}
      />

      {togglePreview !== null ? (
        <AstroCardConfirmModal
          open
          preview={togglePreview}
          toggle={togglePayload}
          onCancel={() => {
            setTogglePreview(null);
            setTogglePayload(undefined);
            setToggleSourceCard(null);
          }}
          onPreviewReplaced={(next) => setTogglePreview(next)}
          onCardSynced={(synced) => onCardMutated(synced, { previousCard: toggleSourceCard ?? undefined })}
          onUnknownOp={(cid, opId) => {
            const base = togglePreview?.card ?? toggleSourceCard;
            if (base) {
              onCardMutated(toUnknownAstroCard(base, opId), { previousCard: toggleSourceCard ?? undefined });
            }
            onUnknownOp?.(cid, opId);
          }}
          onSuccess={(res: WebAstroCardCommitResponse) => {
            if (res.warning) {
              message.warning(res.warning, 6);
            } else {
              message.success(`${togglePreview?.card_name ?? "卡片"} 开关已更新`);
            }
            if (res.card) {
              onCardMutated(res.card, { previousCard: toggleSourceCard ?? undefined, warning: res.warning });
            }
            setTogglePreview(null);
            setTogglePayload(undefined);
            setToggleSourceCard(null);
          }}
        />
      ) : null}
    </>
  );
});
