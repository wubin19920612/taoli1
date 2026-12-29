import {
  DeleteOutlined,
  EditOutlined,
  EllipsisOutlined,
  ExclamationCircleOutlined,
  EyeOutlined,
  PushpinFilled,
  PushpinOutlined,
  QuestionCircleOutlined,
  SwapOutlined,
  SyncOutlined,
} from "@ant-design/icons";
import { Button, Dropdown, Empty, Popconfirm, Spin, Switch, Tag, message, theme } from "antd";
import type { MenuProps } from "antd";
import type { CSSProperties } from "react";
import { Suspense, lazy, memo, useCallback, useEffect, useMemo, useRef, useState } from "react";

import {
  AstroCardApiError,
  commitWebAstroCard,
  createIdempotencyKey,
  previewWebAstroCard,
  reconcileWebAstroOp,
  type AdlLevel,
  type CardState,
  type CardToggleField,
  type WebAstroCard,
  type WebAstroCardParamChangesInput,
  type WebAstroCardPreviewResponse,
  type WebAstroCardToggleInput,
  type WebAstroGuardianBadge,
  type WebAstroSwitchStatus,
} from "../../api/astroCards";
const AstroCardConfirmModal = lazy(() =>
  import("./AstroCardConfirmModal").then((m) => ({ default: m.AstroCardConfirmModal }))
);
import {
  adlLevelMeta,
  buildPairMonitorUrlForCard,
  buildTriageUrlForCard,
  cardTypeMeta,
  computeRealOpenSpreadPct,
  formatAstroAmount,
  formatAstroFunding,
  formatAstroFundingCapDetail,
  formatAstroFundingCapInline,
  formatAstroIntervalTransitionCompact,
  formatAstroIntervalTransitionTooltip,
  formatAstroPremium,
  formatAstroPrice,
  formatAstroQty,
  formatAstroRationalityCompact,
  formatAstroRationalityTooltip,
  formatCardDisplayTitle,
  formatCardTouchLabel,
  formatCardTouchTooltip,
  formatFundingIntervalLabel,
  formatLocalTimeCached,
  formatPct,
  formatStepTiersTooltip,
  formatUsdt,
  isL0Toggle,
  isNearFundingCap,
  isSpotBuyLeg,
  isSpotSellLeg,
  premiumSourceLabel,
  resolveDeleteActionState,
  resolveLiqNote,
  toUnknownAstroCard,
  toggleFieldLabel,
} from "./AstroCardFormatters";
import { SettlementCountdownPair } from "./settlementClock";
import "./AstroCardsGrid.css";

export type GridColsMode = "auto" | "3" | "4" | "5" | "6";
export type GridDensityMode = "normal" | "compact" | "dense";

interface AstroCardsGridProps {
  cards: WebAstroCard[];
  loading?: boolean;
  switchStatus: WebAstroSwitchStatus | null;
  highlightCardId?: string | null;
  pinnedIds: Set<string>;
  fallbackTargetMsByCardId?: Readonly<Record<string, number>>;
  gridCols?: GridColsMode;
  gridDensity?: GridDensityMode;
  externalBusy?: boolean;
  onTogglePin: (cardId: string) => void;
  onEditCard: (card: WebAstroCard, initialPatch?: Partial<WebAstroCardParamChangesInput> | null) => void;
  onInspectCard: (card: WebAstroCard, initialTab?: "overview" | "guardian") => void;
  onCardMutated: (card: WebAstroCard, meta?: { previousCard?: WebAstroCard; warning?: string | null }) => void;
  onRequestDeleteCard?: (card: WebAstroCard) => Promise<void> | void;
  onCardDeleted?: (cardId: string) => void;
  onUnknownOp?: (cardId: string, opId: string) => void;
  onBusyChange?: (busy: boolean) => void;
  onOpenOps?: () => void;
}

interface CardColorTokens {
  colorSuccess: string;
  colorError: string;
  colorWarning: string;
  colorPrimary: string;
  colorText: string;
  colorTextSecondary: string;
  colorTextQuaternary: string;
}

type CardBusyKind = CardToggleField | "delete" | "reconcile" | null;

const getBodyContainer = (): HTMLElement => document.body;

function resolveGuardianPill(badge: WebAstroGuardianBadge | null | undefined): {
  text: string;
  color: string;
  bleedText: string | null;
  degraded: boolean;
  hygiene: boolean;
  tip: string;
} | null {
  if (!badge) return null;
  if (badge.watch_role === "ambush_open") {
    if (badge.severity !== "red" && badge.severity !== "yellow") return null;
    const isRed = badge.severity === "red";
    const text = isRed ? "🚨 埋伏有雷" : "⚠️ 埋伏警戒";
    const tipParts = [
      badge.label || (isRed ? "埋伏有雷·建议暂停开仓" : "埋伏警戒·建议核查"),
      badge.primary_reason || "",
      "点击查看防飞刀体检",
    ].filter(Boolean);
    return {
      text,
      color: isRed ? "error" : "warning",
      bleedText: null,
      degraded: Boolean(badge.data_degraded),
      hygiene: false,
      tip: tipParts.join(" ｜ "),
    };
  }
  if (badge.post_close_hygiene) {
    return {
      text: "✅ 已平清 · 可停卡",
      color: "success",
      bleedText: null,
      degraded: false,
      hygiene: true,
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
  const tipParts = [
    badge.primary_reason || badge.label || matched.text,
    bleedText ? `24h 资费流血 ${badge.bleed_24h_usdt!.toFixed(1)} U` : "",
    degraded ? "部分数据源降级，请打开体检核对" : "",
    "点击查看持仓体检报告",
  ].filter(Boolean);
  return {
    text: matched.text,
    color: matched.color,
    bleedText,
    degraded,
    hygiene: false,
    tip: tipParts.join(" ｜ "),
  };
}

function astroStateLabel(state: CardState): string {
  switch (state) {
    case "running":
      return "运行中";
    case "open_disabled":
      return "仅平仓";
    case "close_disabled":
      return "已禁平";
    default:
      return "已暂停";
  }
}

function adlDotColor(level: AdlLevel): string {
  switch (level) {
    case "LOW":
      return "#22c55e";
    case "MEDIUM":
      return "#f59e0b";
    case "HIGH":
    case "BLOCKED":
      return "#ef4444";
    default:
      return "#cbd5e1";
  }
}

function stepOpenCondition(current: number, delta: number): number {
  const next = Math.min(50, Math.max(-50, current + delta));
  return Number(next.toFixed(4));
}

function stepLimit(current: number | null, minNotional: number | null, dir: -1 | 1): number {
  const base = current && current > 0 ? current : 500;
  const step = base >= 5000 ? 500 : base >= 1000 ? 200 : base >= 200 ? 50 : 20;
  const floor = Math.max(10, Math.round(minNotional ?? 10));
  return Math.max(floor, Math.round(base + dir * step));
}

function stepMaxNotional(current: number | null, minNotional: number | null, dir: -1 | 1): number {
  const base = current && current > 0 ? current : 50;
  const step = base >= 500 ? 50 : base >= 100 ? 20 : 10;
  const floor = Math.max(5, Math.round(minNotional ?? 5));
  return Math.max(floor, Math.round(base + dir * step));
}

function formatLegLiqCompact(
  dist: number | null,
  src: string | undefined,
  acctMmr: number | null | undefined,
  stale: boolean | undefined,
  isSpot: boolean
): string {
  if (isSpot || src === "spot_exempt") return "现货";
  if (src === "live_cross_shared") {
    if (stale) return "全仓旧";
    return acctMmr !== null && acctMmr !== undefined ? `全仓 ${acctMmr.toFixed(0)}%` : "全仓共享";
  }
  if (dist !== null) return `${dist.toFixed(1)}%${stale ? "旧" : ""}`;
  return "--";
}

interface CardMoreMenuButtonProps {
  card: WebAstroCard;
  spreadUrl: string | null;
  triageUrl: string | null;
  anyBusy: boolean;
  onInspectCard: (card: WebAstroCard) => void;
  onReconcile: (card: WebAstroCard) => void;
  onOpenOps?: () => void;
  onPopupOpenChange: (open: boolean) => void;
}

const CardMoreMenuButton = memo(function CardMoreMenuButton({
  card,
  spreadUrl,
  triageUrl,
  anyBusy,
  onInspectCard,
  onReconcile,
  onOpenOps,
  onPopupOpenChange,
}: CardMoreMenuButtonProps) {
  const [mounted, setMounted] = useState(false);
  const [open, setOpen] = useState(false);

  const handleOpenChange = useCallback(
    (next: boolean) => {
      setOpen(next);
      onPopupOpenChange(next);
    },
    [onPopupOpenChange]
  );

  const items: MenuProps["items"] = useMemo(() => {
    if (!mounted) return [];
    return [
      {
        key: "detail",
        label: "查看卡片完整详情",
        onClick: () => onInspectCard(card),
      },
      ...(spreadUrl
        ? [
            {
              key: "spread",
              label: "查看历史价差曲线",
              onClick: () => {
                window.history.pushState({}, "", spreadUrl);
                window.dispatchEvent(new Event("taoli1:navigate"));
              },
            },
          ]
        : []),
      ...(triageUrl
        ? [
            {
              key: "triage",
              label: "去一屏研判查看该路线",
              onClick: () => {
                window.history.pushState({}, "", triageUrl);
                window.dispatchEvent(new Event("taoli1:navigate"));
              },
            },
          ]
        : []),
      ...(card.has_unresolved_op && card.unresolved_op_id
        ? [
            {
              key: "reconcile",
              label: "同步对账未决操作",
              disabled: anyBusy,
              onClick: () => onReconcile(card),
            },
          ]
        : []),
      ...(onOpenOps
        ? [
            {
              key: "ops",
              label: "查看全局审计与对账",
              onClick: onOpenOps,
            },
          ]
        : []),
    ];
  }, [mounted, card, spreadUrl, triageUrl, anyBusy, onInspectCard, onReconcile, onOpenOps]);

  const handleMenuClick = useCallback(() => {
    handleOpenChange(false);
  }, [handleOpenChange]);

  const triggerBtn = (
    <button
      type="button"
      aria-label={`更多操作 ${card.name}`}
      className="astro-icon-btn"
      onPointerEnter={!mounted ? () => setMounted(true) : undefined}
      onFocus={!mounted ? () => setMounted(true) : undefined}
      onClick={
        !mounted
          ? (e) => {
              // 阻断首次离散点击冒泡到 document，避免刚挂载的 rc-trigger 外部关闭监听闪关菜单
              e.stopPropagation();
              e.nativeEvent.stopImmediatePropagation?.();
              setMounted(true);
              setOpen(true);
              onPopupOpenChange(true);
            }
          : undefined
      }
    >
      <EllipsisOutlined />
    </button>
  );

  if (!mounted) {
    return <span className="astro-icon-btn-wrap">{triggerBtn}</span>;
  }

  return (
    <span className="astro-icon-btn-wrap">
      <Dropdown
        open={open}
        onOpenChange={handleOpenChange}
        menu={{ items, onClick: handleMenuClick }}
        trigger={["click"]}
        placement="bottomRight"
        getPopupContainer={getBodyContainer}
      >
        {triggerBtn}
      </Dropdown>
    </span>
  );
});

export interface AstroCardItemProps {
  card: WebAstroCard;
  fallbackTargetMs: number | null;
  switchStatus: WebAstroSwitchStatus | null;
  isPinned: boolean;
  isHighlighted: boolean;
  busyField: CardBusyKind;
  anyBusy: boolean;
  isDark: boolean;
  colors: CardColorTokens;
  hasDeleteHandler: boolean;
  onTogglePin: (cardId: string) => void;
  onEditCard: (card: WebAstroCard, initialPatch?: Partial<WebAstroCardParamChangesInput> | null) => void;
  onInspectCard: (card: WebAstroCard, initialTab?: "overview" | "guardian") => void;
  onL0Toggle: (card: WebAstroCard, field: CardToggleField, nextValue: boolean) => void;
  onNonL0Toggle: (card: WebAstroCard, field: CardToggleField, nextValue: boolean) => void;
  onDeleteClick: (card: WebAstroCard) => void;
  onReconcile: (card: WebAstroCard) => void;
  onOpenOps?: () => void;
}

export const AstroCardItem = memo(function AstroCardItem({
  card,
  fallbackTargetMs,
  switchStatus,
  isPinned,
  isHighlighted,
  busyField,
  anyBusy,
  isDark,
  colors,
  hasDeleteHandler,
  onTogglePin,
  onEditCard,
  onInspectCard,
  onL0Toggle,
  onNonL0Toggle,
  onDeleteClick,
  onReconcile,
  onOpenOps,
}: AstroCardItemProps) {
  const [moreMenuOpen, setMoreMenuOpen] = useState(false);
  const [openPopconfirmField, setOpenPopconfirmField] = useState<CardToggleField | null>(null);

  const effectiveWritable = Boolean(switchStatus?.effective);
  const previewOnlyDryRun = Boolean(switchStatus?.dry_run_only) && !switchStatus?.effective;
  const disabledReason = switchStatus?.reason || "当前为只读模式";
  const needToggleConfirm = switchStatus?.confirm_toggle ?? true;

  const isPopconfirmStillMounted = (() => {
    if (!openPopconfirmField || !effectiveWritable || anyBusy || !card.id || !needToggleConfirm) {
      return false;
    }
    const checked =
      openPopconfirmField === "status"
        ? card.status
        : openPopconfirmField === "disableOpen"
          ? card.disable_open
          : card.disable_close;
    return isL0Toggle(card, openPopconfirmField, !checked);
  })();

  useEffect(() => {
    if (openPopconfirmField && !isPopconfirmStillMounted) {
      setOpenPopconfirmField(null);
    }
  }, [openPopconfirmField, isPopconfirmStillMounted]);

  const hasOpenPopup = moreMenuOpen || isPopconfirmStillMounted;

  const isDanger =
    card.has_unresolved_op ||
    card.leg_imbalance ||
    card.risk.liq_level === "danger" ||
    card.risk.liq_level === "breached" ||
    card.risk.spot_exit_limit_severity === "danger" ||
    card.risk.spot_exit_limit_severity === "critical";
  const editAllowed = (effectiveWritable || previewOnlyDryRun) && !card.has_unresolved_op && Boolean(card.id);
  const isSpotA = isSpotBuyLeg(card.type);
  const isSpotB = isSpotSellLeg(card.type);
  const typeMeta = cardTypeMeta(card.type);
  const displayTitle = formatCardDisplayTitle(card);
  const titleCollapsed = displayTitle !== (card.name || "").trim();
  const deleteAction = resolveDeleteActionState(card, switchStatus, anyBusy);
  const guardianPill = resolveGuardianPill(card.guardian);

  const legANotional = card.leg_a_mark_notional ?? card.leg_a_notional ?? 0;
  const legBNotional = card.leg_b_mark_notional ?? card.leg_b_notional ?? 0;
  const realOpenSpread = computeRealOpenSpreadPct(card);

  // 严格保留单腿/异周期双 ISO 缺失门禁：仅双腿均无 ISO 且（另一腿现货 或 同周期）才回退 next_settlement_in_s
  const bothIsoMissing = !card.next_funding_at_a && !card.next_funding_at_b;
  const sameFundingInterval =
    card.funding_interval_h_a != null && card.funding_interval_h_a === card.funding_interval_h_b;
  const allowFallbackA = !isSpotA && bothIsoMissing && (isSpotB || sameFundingInterval);
  const allowFallbackB = !isSpotB && bothIsoMissing && (isSpotA || sameFundingInterval);
  const fallbackTargetMsA = allowFallbackA ? fallbackTargetMs : null;
  const fallbackTargetMsB = allowFallbackB ? fallbackTargetMs : null;
  const fallbackSecA = allowFallbackA && fallbackTargetMsA === null ? card.next_settlement_in_s : null;
  const fallbackSecB = allowFallbackB && fallbackTargetMsB === null ? card.next_settlement_in_s : null;

  const fundingCapInlineA = formatAstroFundingCapInline(card.funding_rate_a, card.funding_cap_pct_a, card.funding_floor_pct_a, isSpotA);
  const fundingCapInlineB = formatAstroFundingCapInline(card.funding_rate_b, card.funding_cap_pct_b, card.funding_floor_pct_b, isSpotB);
  const nearCapA = isNearFundingCap(card.funding_rate_a, card.funding_cap_pct_a, card.funding_floor_pct_a, isSpotA);
  const nearCapB = isNearFundingCap(card.funding_rate_b, card.funding_cap_pct_b, card.funding_floor_pct_b, isSpotB);

  const adlMeta = adlLevelMeta(card.risk.adl_proxy_level);
  const adlColor = adlDotColor(card.risk.adl_proxy_level);
  const spreadUrl = buildPairMonitorUrlForCard(card);
  const triageUrl = buildTriageUrlForCard(card);
  const hasStepOpen = Boolean(card.has_step_open);
  const hasStepClose = Boolean(card.has_step_close);
  const stepOpenTip = hasStepOpen
    ? formatStepTiersTooltip("梯度开仓档位", card.step_open_tiers, { capped: Boolean(card.step_open_capped) })
    : "";
  const stepCloseTip = hasStepClose
    ? formatStepTiersTooltip("梯度清仓档位", card.step_close_tiers)
    : "";
  const ratCompact = formatAstroRationalityCompact(card);
  const ratColor =
    ratCompact?.tone === "green"
      ? colors.colorSuccess
      : ratCompact?.tone === "red"
        ? colors.colorError
        : ratCompact?.tone === "orange"
          ? colors.colorWarning
          : ratCompact?.tone === "blue"
            ? colors.colorPrimary
            : colors.colorText;
  const ivCompact = formatAstroIntervalTransitionCompact(card);
  const ivColor =
    ivCompact?.tone === "green"
      ? colors.colorSuccess
      : ivCompact?.tone === "red"
        ? colors.colorError
        : ivCompact?.tone === "orange"
          ? colors.colorWarning
          : ivCompact?.tone === "blue"
            ? colors.colorPrimary
            : ivCompact?.tone === "purple"
              ? isDark
                ? "#c084fc"
                : "#7c3aed"
              : colors.colorText;
  const denoisedA = card.premium_raw_pct_a !== null && card.premium_raw_pct_a !== undefined;
  const denoisedB = card.premium_raw_pct_b !== null && card.premium_raw_pct_b !== undefined;
  const premTipA = denoisedA
    ? `腿A：2m去噪中位 ${formatPct(card.premium_pct_a, 2, true)}（瞬时 ${formatPct(card.premium_raw_pct_a, 2, true)}）`
    : `腿A：${premiumSourceLabel(card.premium_source_a)}`;
  const premTipB = denoisedB
    ? `腿B：2m去噪中位 ${formatPct(card.premium_pct_b, 2, true)}（瞬时 ${formatPct(card.premium_raw_pct_b, 2, true)}）`
    : `腿B：${premiumSourceLabel(card.premium_source_b)}`;
  const fundingCapDetailTip = `买腿（${card.venue_a || card.buy_ex}）：${formatAstroFundingCapDetail(card.funding_cap_pct_a, card.funding_floor_pct_a, isSpotA)}${nearCapA ? " [逼近上限]" : ""} ｜ 卖腿（${card.venue_b || card.sell_ex}）：${formatAstroFundingCapDetail(card.funding_cap_pct_b, card.funding_floor_pct_b, isSpotB)}${nearCapB ? " [逼近上限]" : ""}`;
  const fundingTip = card.rationality?.funding_drift_warning
    ? `实时费率差 ${formatPct(card.funding_diff_pct, 4, true)} ｜ 净小时费率 ${formatPct(card.net_funding_hourly_pct, 4, true)}/h ｜ ${fundingCapDetailTip} ｜ ⚠️ 稳态净资费 ${formatPct(card.rationality.steady_net_hourly_pct, 3, true)}/h 与实时费率存在显著偏差/变脸`
    : `实时费率差 ${formatPct(card.funding_diff_pct, 4, true)} ｜ 净小时费率 ${formatPct(card.net_funding_hourly_pct, 4, true)}/h ｜ ${fundingCapDetailTip}`;

  const cardClasses = [
    "astro-native-card",
    isPinned ? "astro-native-card--pinned" : "",
    card.holding ? "astro-native-card--holding" : "",
    isDanger ? "astro-native-card--danger" : "",
    isHighlighted ? "astro-native-card--highlighted" : "",
  ]
    .filter(Boolean)
    .join(" ");

  const isLiveRisk = card.risk.data_source === "live";
  const liqTextA = formatLegLiqCompact(
    card.risk.liq_dist_pct_a,
    card.risk.liq_source_a,
    card.risk.account_mmr_pct_a,
    card.risk.account_stale_a,
    isSpotA
  );
  const liqTextB = formatLegLiqCompact(
    card.risk.liq_dist_pct_b,
    card.risk.liq_source_b,
    card.risk.account_mmr_pct_b,
    card.risk.account_stale_b,
    isSpotB
  );
  const hasPerLegLiq =
    card.risk.liq_dist_pct_a !== null ||
    card.risk.liq_dist_pct_b !== null ||
    card.risk.liq_source_a === "live_cross_shared" ||
    card.risk.liq_source_b === "live_cross_shared";
  const hasWorstLiqFallback = !hasPerLegLiq && card.risk.worst_liq_dist_pct !== null;
  const liqBadgeColor =
    card.risk.liq_level === "danger" || card.risk.liq_level === "breached"
      ? colors.colorError
      : card.risk.liq_level === "warn" || card.risk.theoretical_price_inflation_warn
        ? colors.colorWarning
        : isLiveRisk
          ? colors.colorPrimary
          : colors.colorTextSecondary;

  const renderSwitch = (field: CardToggleField, checked: boolean, shortLabel: string) => {
    const nextValue = !checked;
    const isL0 = isL0Toggle(card, field, nextValue);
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
        className={`astro-card-switch astro-card-switch--${field}`}
        aria-label={`${card.name}-${shortLabel}`}
        checked={checked}
        loading={busyField === field}
        disabled={!canInteract}
        onChange={() => {
          if (isL0) {
            if (!needToggleConfirm) {
              onL0Toggle(card, field, nextValue);
            }
          } else {
            onNonL0Toggle(card, field, nextValue);
          }
        }}
      />
    );

    return (
      <span className="astro-card-switch-item" title={tip}>
        <span className="astro-card-switch-label">{shortLabel}</span>
        {isL0 && canInteract && needToggleConfirm ? (
          <Popconfirm
            title={`确认立即执行 L0 刹车：${card.name} ${toggleFieldLabel(field)} → ${nextValue ? "开启" : "关闭"}？`}
            okText="立即刹车"
            cancelText="取消"
            getPopupContainer={getBodyContainer}
            onOpenChange={(nextOpen) =>
              setOpenPopconfirmField((prev) => (nextOpen ? field : prev === field ? null : prev))
            }
            onConfirm={() => {
              setOpenPopconfirmField(null);
              onL0Toggle(card, field, nextValue);
            }}
          >
            <span style={{ display: "inline-flex", alignItems: "center" }}>{sw}</span>
          </Popconfirm>
        ) : (
          sw
        )}
      </span>
    );
  };

  return (
    <div
      className={cardClasses}
      data-pinned={isPinned ? "true" : "false"}
      data-popup-open={hasOpenPopup ? "true" : undefined}
      data-testid={`astro-card-${card.id ?? card.name}`}
    >
      {/* 顶栏第 1 行：状态胶囊 + 右侧操作按钮组（不与标的名抢宽） */}
      <div className="astro-card-header">
        <div className="astro-card-header-left">
          <span
            className={`astro-status-pill astro-status-pill--${card.state}`}
            title={`状态：${astroStateLabel(card.state)} ｜ 启用=${card.status ? "开" : "关"} / 禁开=${card.disable_open ? "是" : "否"} / 禁平=${card.disable_close ? "是" : "否"}`}
          >
            <SwapOutlined style={{ fontSize: 11 }} />
            <span>{astroStateLabel(card.state)}</span>
          </span>
        </div>

        <div className="astro-card-header-actions">
          <span className="astro-icon-btn-wrap" title={isPinned ? "取消置顶" : "置顶卡片"}>
            <button
              type="button"
              aria-label={`置顶 ${card.name}`}
              className={`astro-icon-btn ${isPinned ? "astro-icon-btn--pinned" : ""}`}
              disabled={!card.id}
              onClick={() => card.id && onTogglePin(card.id)}
            >
              {isPinned ? (
                <>
                  <PushpinFilled />
                  <span className="astro-pin-text">置顶</span>
                </>
              ) : (
                <PushpinOutlined />
              )}
            </button>
          </span>
          <span
            className="astro-icon-btn-wrap"
            title={
              card.has_unresolved_op
                ? "存在未决操作，请先同步对账"
                : !editAllowed
                  ? disabledReason
                  : previewOnlyDryRun
                    ? "演练改参数 (Dry-Run)"
                    : "改参数"
            }
          >
            <button
              type="button"
              aria-label={`改参数 ${card.name}`}
              className="astro-icon-btn"
              disabled={!editAllowed}
              onClick={() => onEditCard(card, null)}
            >
              <EditOutlined />
            </button>
          </span>
          <button
            type="button"
            aria-label={`查看详情 ${card.name}`}
            title="查看详情"
            className="astro-icon-btn"
            onClick={() => onInspectCard(card)}
          >
            <EyeOutlined />
          </button>
          {hasDeleteHandler ? (
            <span className="astro-icon-btn-wrap" title={deleteAction.tooltip}>
              <button
                type="button"
                aria-label={`删除卡片 ${card.name}`}
                className="astro-icon-btn astro-icon-btn--danger"
                disabled={!deleteAction.enabled}
                onClick={() => onDeleteClick(card)}
              >
                <DeleteOutlined />
              </button>
            </span>
          ) : null}
          <CardMoreMenuButton
            card={card}
            spreadUrl={spreadUrl}
            triageUrl={triageUrl}
            anyBusy={anyBusy}
            onInspectCard={onInspectCard}
            onReconcile={onReconcile}
            onOpenOps={onOpenOps}
            onPopupOpenChange={setMoreMenuOpen}
          />
        </div>
      </div>

      {/* 顶栏第 2 行：四类鲜彩徽章 + 标的名独占全宽，长币名与异名双列完整展示不截断 */}
      <div className="astro-card-title-row" data-testid={`astro-title-row-${card.id ?? card.name}`}>
        <span
          className={`astro-type-badge astro-type-badge--${typeMeta.cssMod}`}
          data-testid={`astro-type-badge-${card.id ?? card.name}`}
          title={`${typeMeta.code}（${typeMeta.shortTitle}）${card.route_variant === "gc" ? " · GC 跨所共享" : ""}`}
        >
          {typeMeta.code}
        </span>
        <button
          type="button"
          className="astro-card-title-btn"
          title={
            titleCollapsed
              ? `${displayTitle}（原始名：${card.name}，点击查看完整详情）`
              : `${card.name || "(未命名)"}（点击查看完整详情）`
          }
          onClick={() => onInspectCard(card)}
        >
          {displayTitle}
        </button>
        {spreadUrl || triageUrl ? (
          <div className="astro-title-links">
            {spreadUrl ? (
              <a
                href={spreadUrl}
                className="astro-spread-link"
                data-testid={`astro-spread-link-${card.id ?? card.name}`}
                aria-label={`价差图 ${card.name}`}
                title="直接打开价差查询历史曲线（支持 Ctrl+点击或中键新标签页）"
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
                  style={{ flexShrink: 0 }}
                >
                  <polyline points="1.5,11.5 5.5,7.5 9,9.8 14.5,3.5" />
                  <polyline points="11,3.5 14.5,3.5 14.5,7" />
                </svg>
                <span>价差</span>
              </a>
            ) : null}
            {triageUrl ? (
              <a
                href={triageUrl}
                className="astro-triage-link"
                data-testid={`astro-triage-link-${card.id ?? card.name}`}
                aria-label={`一屏研判 ${card.name}`}
                title="去一屏研判查看该路线（Ctrl+点击或中键新标签页打开）"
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
          </div>
        ) : null}
      </div>

      {/* 仅异常或保镖激活时出现的微警徽条 */}
      {guardianPill ||
      card.has_unresolved_op ||
      card.leg_imbalance ||
      card.stale ||
      card.risk.spot_exit_limit_severity ||
      card.open_gate?.overall_state === "blocked" ||
      card.open_gate?.overall_state === "warning" ? (
        <div className="astro-card-alert-strip">
          {guardianPill ? (
            <>
              <Tag
                color={guardianPill.color}
                data-testid={`astro-guardian-pill-${card.id ?? card.name}`}
                title={guardianPill.tip}
                onClick={() => onInspectCard(card, "guardian")}
                style={{ margin: 0, fontSize: 11, fontWeight: 600, cursor: "pointer" }}
              >
                {guardianPill.text}
              </Tag>
              {guardianPill.bleedText ? (
                <Tag
                  color="red"
                  data-testid={`astro-guardian-bleed-${card.id ?? card.name}`}
                  title={`24h 资费流血估算：${card.guardian?.bleed_24h_usdt?.toFixed(1)} U（点击查看算账明细）`}
                  onClick={() => onInspectCard(card, "guardian")}
                  style={{ margin: 0, fontSize: 11, fontWeight: 600, cursor: "pointer" }}
                >
                  {guardianPill.bleedText}
                </Tag>
              ) : null}
              {guardianPill.degraded ? (
                <Tag
                  color="default"
                  data-testid={`astro-guardian-degraded-${card.id ?? card.name}`}
                  title="部分保镖数据源缺失或陈旧（已降级标注），请点击查看数据源健康条"
                  onClick={() => onInspectCard(card, "guardian")}
                  style={{ margin: 0, fontSize: 10.5, cursor: "pointer" }}
                >
                  数据降级
                </Tag>
              ) : null}
            </>
          ) : null}
          {card.risk.spot_exit_limit_severity ? (
            <Tag
              color={card.risk.spot_exit_limit_severity === "warn" ? "orange" : "red"}
              data-testid={`astro-card-spot-exit-tag-${card.id ?? card.name}`}
              title={card.risk.spot_exit_limit_brief || "现货卖出临近或跌穿交易所限价下限"}
              style={{ margin: 0, fontSize: 11, fontWeight: 600 }}
            >
              现货卖出受限
            </Tag>
          ) : null}
          {card.has_unresolved_op ? (
            <Tag icon={<ExclamationCircleOutlined />} color="error" style={{ margin: 0, fontSize: 11 }}>
              未决待对账
            </Tag>
          ) : null}
          {card.leg_imbalance ? (
            <Tag color="red" style={{ margin: 0, fontSize: 11 }}>
              单腿失衡
            </Tag>
          ) : null}
          {card.open_gate &&
          (card.open_gate.overall_state === "blocked" || card.open_gate.overall_state === "warning") ? (
            <Tag
              color={card.open_gate.overall_state === "blocked" ? "error" : "warning"}
              data-testid={`astro-gate-tag-${card.id ?? card.name}`}
              title={`${card.open_gate.summary}${card.open_gate.action_hint ? ` · 建议：${card.open_gate.action_hint}` : ""}`}
              style={{ margin: 0, fontSize: 11, maxWidth: "100%", overflow: "hidden", textOverflow: "ellipsis" }}
            >
              {card.open_gate.overall_state === "blocked"
                ? card.open_gate.close_blocked
                  ? "平仓阻断"
                  : "禁开/限杠"
                : "门禁预警"}
              {card.open_gate.issues.length > 1 ? `(${card.open_gate.issues.length})` : ""}
            </Tag>
          ) : null}
          {card.stale ? (
            <Tag color="warning" title={card.metric_error || "行情快照已过期"} style={{ margin: 0, fontSize: 11 }}>
              行情旧
            </Tag>
          ) : null}
        </div>
      ) : null}

      {/* 13 行严格对齐 Astro 原生顺序 */}
      <div className="astro-card-rows">
        {/* 1. 交易所 + 右侧实盘开/清价差 */}
        <div className="astro-card-row">
          <div className="astro-card-row-main">
            <span className="astro-row-label">交易所:</span>
            <span className={`astro-ex-pill ${isSpotA ? "astro-ex-pill--spot" : "astro-ex-pill--perp"}`}>
              {card.buy_ex || card.venue_a}
            </span>
            <span className={`astro-ex-pill ${isSpotB ? "astro-ex-pill--spot" : "astro-ex-pill--perp"}`}>
              {card.sell_ex || card.venue_b}
            </span>
          </div>
          <span
            className="astro-row-right"
            title={`当前开仓价差 ${formatPct(card.open_spread_now, 2)}（距开 ${formatPct(card.gap_to_open, 2, true)}） ｜ 当前清仓价差 ${formatPct(card.close_spread_now, 2)}（距清 ${formatPct(card.gap_to_close, 2, true)}）`}
          >
            {card.open_spread_now !== null ? `${card.open_spread_now.toFixed(2)}%` : "--"} /{" "}
            {card.close_spread_now !== null ? `${card.close_spread_now.toFixed(2)}%` : "--"}
          </span>
        </div>

        {/* 2. 仓位价值(U) + 有持仓时右侧附浮盈 */}
        <div className="astro-card-row">
          <div className="astro-card-row-main">
            <span className="astro-row-label">仓位价值(U):</span>
            <span
              className="astro-row-value"
              style={{ fontWeight: card.holding ? 600 : 400 }}
              title={
                card.holding
                  ? `买腿现价名义 ${formatUsdt(legANotional, 1)}（成本 ${formatUsdt(card.leg_a_notional, 1)}） / 卖腿现价名义 ${formatUsdt(legBNotional, 1)}（成本 ${formatUsdt(card.leg_b_notional, 1)}）`
                  : "当前空仓"
              }
            >
              {formatAstroAmount(legANotional)} / {formatAstroAmount(legBNotional)}
            </span>
          </div>
          {card.holding && card.unrealized_usdt !== null ? (
            <span
              className="astro-row-right"
              style={{ color: card.unrealized_usdt >= 0 ? colors.colorSuccess : colors.colorError }}
            >
              {card.unrealized_usdt >= 0 ? "+" : ""}
              {card.unrealized_usdt.toFixed(2)} U
            </span>
          ) : null}
        </div>

        {/* 3. 开清条件 + [梯]标 + 清亮杠杆徽章 + 悬停安全微调（梯度卡禁用微调防误改占位值） */}
        <div className="astro-card-row">
          <div className="astro-card-row-main">
            <span className="astro-row-label">开清条件:</span>
            <span
              className="astro-row-value"
              title={
                hasStepOpen || hasStepClose
                  ? [stepOpenTip, stepCloseTip, `原始占位：开=${card.raw_open_position ?? "—"} / 清=${card.raw_close_position ?? "—"}`].filter(Boolean).join(" ｜ ")
                  : card.ratio_mode
                    ? `比值卡换算链：基准 ${card.regression_value ?? "—"} / 倍率 ${card.rate_multiply ?? "1"} / 原始开=${card.raw_open_position ?? "—"} 清=${card.raw_close_position ?? "—"}`
                    : `原始值：开=${card.raw_open_position ?? "—"} / 清=${card.raw_close_position ?? "—"}`
              }
            >
              {card.open_auto && card.open_condition_pct !== null ? `${card.open_condition_pct.toFixed(2)}%` : "--"}
              {hasStepOpen ? (
                <span className="astro-step-badge" data-testid={`astro-step-open-badge-${card.id ?? card.name}`} title={stepOpenTip}>
                  梯
                </span>
              ) : null}{" "}
              /{" "}
              {card.close_auto && card.close_condition_pct !== null ? `${card.close_condition_pct.toFixed(2)}%` : "--"}
              {hasStepClose ? (
                <span className="astro-step-badge" data-testid={`astro-step-close-badge-${card.id ?? card.name}`} title={stepCloseTip}>
                  梯
                </span>
              ) : null}
            </span>
            <span className="astro-lev-badge" title={`杠杆倍数 ${card.leverage ?? 1}x`}>
              {card.leverage ?? 1}x
            </span>
            {editAllowed ? (
              <span className="astro-inline-steppers">
                <button
                  type="button"
                  className="astro-step-btn"
                  aria-label={`下调开清条件 ${card.name}`}
                  disabled={hasStepOpen || hasStepClose}
                  title={
                    hasStepOpen || hasStepClose
                      ? "已启用梯度开清，请前往 Astro 后台调整梯档"
                      : "下调开仓条件 0.05%（进入预览确认，不直写）"
                  }
                  onClick={() =>
                    onEditCard(
                      card,
                      card.open_auto && card.open_condition_pct !== null
                        ? { open_condition_pct: stepOpenCondition(card.open_condition_pct, -0.05) }
                        : null
                    )
                  }
                >
                  -
                </button>
                <button
                  type="button"
                  className="astro-step-btn"
                  aria-label={`上调开清条件 ${card.name}`}
                  disabled={hasStepOpen || hasStepClose}
                  title={
                    hasStepOpen || hasStepClose
                      ? "已启用梯度开清，请前往 Astro 后台调整梯档"
                      : "上调开仓条件 0.05%（进入预览确认，不直写）"
                  }
                  onClick={() =>
                    onEditCard(
                      card,
                      card.open_auto && card.open_condition_pct !== null
                        ? { open_condition_pct: stepOpenCondition(card.open_condition_pct, 0.05) }
                        : null
                    )
                  }
                >
                  +
                </button>
              </span>
            ) : null}
          </div>
        </div>

        {/* 4. 实开实清 */}
        <div className="astro-card-row">
          <div className="astro-card-row-main">
            <span className="astro-row-label">实开实清:</span>
            <span
              className="astro-row-value"
              title={
                realOpenSpread !== null
                  ? "实开按当前双腿开仓均价推算；清仓成交均价待完全平仓后由 Astro 结算记录"
                  : "当前空仓无实盘开清均价"
              }
            >
              {realOpenSpread !== null ? `${realOpenSpread.toFixed(2)}%` : "--"} / --
            </span>
          </div>
        </div>

        {/* 5. 开仓均价 */}
        <div className="astro-card-row">
          <div className="astro-card-row-main">
            <span className="astro-row-label">开仓均价:</span>
            <span className="astro-row-value">
              {formatAstroPrice(card.avg_open_a)} / {formatAstroPrice(card.avg_open_b)}
            </span>
          </div>
        </div>

        {/* 6. 仓位数量 */}
        <div className="astro-card-row">
          <div className="astro-card-row-main">
            <span className="astro-row-label">仓位数量:</span>
            <span className="astro-row-value" style={{ fontWeight: card.holding ? 600 : 400 }}>
              {formatAstroQty(card.qty_a)} / {formatAstroQty(card.qty_b)}
            </span>
          </div>
        </div>

        {/* 7. 仓位限额(U) + [梯]标 + 悬停微调 + 有仓时右侧占比 */}
        <div className="astro-card-row">
          <div className="astro-card-row-main">
            <span className="astro-row-label">仓位限额(U):</span>
            <span
              className="astro-row-value"
              title={
                hasStepOpen && card.step_open_limit_usdt != null
                  ? `当前梯档上限 ${formatAstroAmount(card.step_open_limit_usdt)} U / 总上限 ${formatAstroAmount(card.max_trade_usdt)} U${stepOpenTip ? ` ｜ ${stepOpenTip}` : ""}`
                  : undefined
              }
            >
              {hasStepOpen && card.step_open_limit_usdt != null ? (
                <>
                  {formatAstroAmount(card.step_open_limit_usdt)} / {formatAstroAmount(card.max_trade_usdt)}
                  <span className="astro-step-badge" data-testid={`astro-step-limit-badge-${card.id ?? card.name}`}>
                    梯
                  </span>
                </>
              ) : (
                formatAstroAmount(card.max_trade_usdt)
              )}
            </span>
            {editAllowed ? (
              <span className="astro-inline-steppers">
                <button
                  type="button"
                  className="astro-step-btn"
                  aria-label={`调小仓位限额 ${card.name}`}
                  disabled={hasStepOpen}
                  title={
                    hasStepOpen
                      ? "已启用梯度开仓限额，请前往 Astro 后台调整梯档"
                      : "快捷调小总仓位上限（进入预览确认，不直写）"
                  }
                  onClick={() =>
                    onEditCard(card, { max_trade_usdt: stepLimit(card.max_trade_usdt, card.min_notional, -1) })
                  }
                >
                  -
                </button>
                <button
                  type="button"
                  className="astro-step-btn"
                  aria-label={`调大仓位限额 ${card.name}`}
                  disabled={hasStepOpen}
                  title={
                    hasStepOpen
                      ? "已启用梯度开仓限额，请前往 Astro 后台调整梯档"
                      : "快捷调大总仓位上限（进入预览确认，不直写）"
                  }
                  onClick={() =>
                    onEditCard(card, { max_trade_usdt: stepLimit(card.max_trade_usdt, card.min_notional, 1) })
                  }
                >
                  +
                </button>
              </span>
            ) : null}
          </div>
          {card.holding && card.utilization_pct !== null ? (
            <span
              className="astro-row-right"
              title="单腿口径占用率 = max(买腿成本, 卖腿成本) / 仓位限额"
              style={{
                fontSize: 11.5,
                color: card.utilization_pct >= 90 ? colors.colorError : colors.colorTextSecondary,
              }}
            >
              占 {Math.round(card.utilization_pct)}%
            </span>
          ) : null}
        </div>

        {/* 8. 下单范围(U) + 悬停微调 */}
        <div className="astro-card-row">
          <div className="astro-card-row-main">
            <span className="astro-row-label">下单范围(U):</span>
            <span className="astro-row-value">
              {formatAstroAmount(card.min_notional)} / {formatAstroAmount(card.max_notional)}
            </span>
            {editAllowed ? (
              <span className="astro-inline-steppers">
                <button
                  type="button"
                  className="astro-step-btn"
                  aria-label={`调小下单范围 ${card.name}`}
                  title="快捷调小单笔上限（进入预览确认，不直写）"
                  onClick={() =>
                    onEditCard(card, {
                      max_notional: stepMaxNotional(card.max_notional, card.min_notional, -1),
                    })
                  }
                >
                  -
                </button>
                <button
                  type="button"
                  className="astro-step-btn"
                  aria-label={`调大下单范围 ${card.name}`}
                  title="快捷调大单笔上限（进入预览确认，不直写）"
                  onClick={() =>
                    onEditCard(card, {
                      max_notional: stepMaxNotional(card.max_notional, card.min_notional, 1),
                    })
                  }
                >
                  +
                </button>
              </span>
            ) : null}
          </div>
        </div>

        {/* 9. 溢价指数 */}
        <div className="astro-card-row">
          <div className="astro-card-row-main">
            <span className="astro-row-label">溢价指数:</span>
            <span className="astro-row-value" title={`${premTipA} ｜ ${premTipB}`}>
              <span>
                {formatAstroPremium(card.premium_pct_a)}
                {denoisedA ? (
                  <sup className="astro-prem-denoised-sup" data-testid="astro-prem-denoised-a">
                    稳
                  </sup>
                ) : null}
              </span>
              {" | "}
              <span>
                {formatAstroPremium(card.premium_pct_b)}
                {denoisedB ? (
                  <sup className="astro-prem-denoised-sup" data-testid="astro-prem-denoised-b">
                    稳
                  </sup>
                ) : null}
              </span>
            </span>
          </div>
        </div>

        {/* 10. 实时费率（合并原「费率上限」行）：左净费率差 + 费率/周期/上限 | 费率/周期/上限（1h 红粗、4h 蓝粗、逼近上限 ≥92% 标红） */}
        <div className="astro-card-row">
          <div className="astro-card-row-main">
            <span className="astro-row-label">实时费率:</span>
            <span className="astro-row-value astro-funding-merged-val" title={fundingTip}>
              {card.funding_diff_pct !== null ? (
                <span
                  style={{
                    fontWeight: 600,
                    marginRight: 4,
                    color:
                      card.funding_diff_pct > 0
                        ? colors.colorSuccess
                        : card.funding_diff_pct < 0
                          ? colors.colorError
                          : colors.colorText,
                  }}
                >
                  {formatAstroFunding(card.funding_diff_pct, true)}
                </span>
              ) : null}
              {isSpotA ? (
                <span data-testid="funding-cap-a" style={{ color: colors.colorTextSecondary }}>--</span>
              ) : (
                <>
                  <span>{formatAstroFunding(card.funding_rate_a)}</span>
                  <span style={{ color: colors.colorTextQuaternary }}>/</span>
                  <span
                    style={
                      card.funding_interval_h_a === 1
                        ? { color: colors.colorError, fontWeight: 700 }
                        : card.funding_interval_h_a === 4
                          ? { color: colors.colorPrimary, fontWeight: 700 }
                          : undefined
                    }
                  >
                    {formatFundingIntervalLabel(card.funding_interval_h_a)}
                  </span>
                  <span style={{ color: colors.colorTextQuaternary }}>/</span>
                  <span
                    data-testid="funding-cap-a"
                    style={nearCapA ? { color: colors.colorError, fontWeight: 600 } : undefined}
                  >
                    {fundingCapInlineA}
                  </span>
                </>
              )}
              <span style={{ margin: "0 3px", color: colors.colorTextQuaternary }}>|</span>
              {isSpotB ? (
                <span data-testid="funding-cap-b" style={{ color: colors.colorTextSecondary }}>--</span>
              ) : (
                <>
                  <span>{formatAstroFunding(card.funding_rate_b)}</span>
                  <span style={{ color: colors.colorTextQuaternary }}>/</span>
                  <span
                    style={
                      card.funding_interval_h_b === 1
                        ? { color: colors.colorError, fontWeight: 700 }
                        : card.funding_interval_h_b === 4
                          ? { color: colors.colorPrimary, fontWeight: 700 }
                          : undefined
                    }
                  >
                    {formatFundingIntervalLabel(card.funding_interval_h_b)}
                  </span>
                  <span style={{ color: colors.colorTextQuaternary }}>/</span>
                  <span
                    data-testid="funding-cap-b"
                    style={nearCapB ? { color: colors.colorError, fontWeight: 600 } : undefined}
                  >
                    {fundingCapInlineB}
                  </span>
                </>
              )}
            </span>
          </div>
        </div>

        {/* 10.1 周期进度：仅在任一腿处于非 STABLE 切频/恢复状态时按需渲染（常规 4h/8h 稳定卡零额外 DOM） */}
        {ivCompact ? (
          <div className="astro-card-row" data-testid="astro-interval-progress-row">
            <div className="astro-card-row-main">
              <span className="astro-row-label">周期进度:</span>
              <span
                className="astro-row-value astro-rationality-val"
                data-testid="astro-interval-progress-val"
                title={formatAstroIntervalTransitionTooltip(card)}
                style={{ color: ivColor, fontWeight: 600 }}
              >
                {ivCompact.text}
              </span>
            </div>
          </div>
        ) : null}

        {/* 10.2 稳态/缓冲：系统化费率推算与 72h 无衰减价差合理性单行摘要（严守 <=16 字符不折行） */}
        <div className="astro-card-row" data-testid="astro-rationality-row">
          <div className="astro-card-row-main">
            <span className="astro-row-label">稳态/缓冲:</span>
            <span
              className="astro-row-value astro-rationality-val"
              data-testid="astro-rationality-val"
              title={formatAstroRationalityTooltip(card)}
              style={ratCompact ? { color: ratColor, fontWeight: 600 } : undefined}
            >
              {ratCompact ? ratCompact.text : "--"}
            </span>
          </div>
        </div>

        {/* 11. 费率结算：独立叶子组件本地 1s 走表（绝不触发卡片与网格重渲染） */}
        <div className="astro-card-row">
          <div className="astro-card-row-main">
            <span className="astro-row-label">费率结算:</span>
            <SettlementCountdownPair
              nextFundingAtA={card.next_funding_at_a}
              nextFundingAtB={card.next_funding_at_b}
              fallbackTargetMsA={fallbackTargetMsA}
              fallbackTargetMsB={fallbackTargetMsB}
              fallbackSecondsA={fallbackSecA}
              fallbackSecondsB={fallbackSecB}
              isSpotA={isSpotA}
              isSpotB={isSpotB}
              warningColor={colors.colorWarning}
              textColor={colors.colorText}
            />
            <QuestionCircleOutlined
              className="astro-help-icon"
              title={`买腿下次结算：${formatLocalTimeCached(card.next_funding_at_a)} ｜ 卖腿下次结算：${formatLocalTimeCached(card.next_funding_at_b)}`}
            />
          </div>
        </div>

        {/* 11.1 最近变动（#T032 零遮挡落位：仅在费率结算行下方按需渲染，零 AntD Tooltip 严守 65 卡性能红线） */}
        {(() => {
          const touchText = formatCardTouchLabel(card.last_touched_at_ms, card.last_touch_kind);
          if (!touchText) return null;
          const touchCls =
            card.last_touch_kind === "created"
              ? "is-new"
              : card.last_touch_kind === "seen"
                ? "is-seen"
                : "is-edit";
          return (
            <div className="astro-card-row astro-touch-row" data-testid="astro-card-touch-row">
              <div className="astro-card-row-main">
                <span className="astro-row-label">最近变动:</span>
                <span
                  className={`astro-row-value astro-touch-val ${touchCls}`}
                  title={formatCardTouchTooltip(card)}
                >
                  {touchText}
                </span>
              </div>
            </div>
          );
        })()}

        {/* 12. 实时MMR（实盘命中展示账户/单仓实盘 MMR，未配 Key 诚实展示理论估） */}
        <div className="astro-card-row">
          <div className="astro-card-row-main">
            <span className="astro-row-label">实时MMR:</span>
            <span className="astro-row-value">
              <span
                style={
                  card.risk.live_mmr_pct_a !== null &&
                  card.risk.live_mmr_pct_a !== undefined &&
                  card.risk.live_mmr_pct_a >= 20
                    ? { color: colors.colorWarning, fontWeight: 600 }
                    : undefined
                }
              >
                {card.risk.est_margin_usage_pct_a !== null
                  ? `${card.risk.est_margin_usage_pct_a.toFixed(1)}%`
                  : !card.holding && !isSpotA && !card.stale
                    ? "0.00%"
                    : "--"}
              </span>{" "}
              /{" "}
              <span
                style={
                  card.risk.live_mmr_pct_b !== null &&
                  card.risk.live_mmr_pct_b !== undefined &&
                  card.risk.live_mmr_pct_b >= 20
                    ? { color: colors.colorWarning, fontWeight: 600 }
                    : undefined
                }
              >
                {card.risk.est_margin_usage_pct_b !== null
                  ? `${card.risk.est_margin_usage_pct_b.toFixed(1)}%`
                  : !card.holding && !isSpotB && !card.stale
                    ? "0.00%"
                    : "--"}
              </span>
            </span>
            <span
              style={{
                fontSize: 11,
                color: isLiveRisk ? colors.colorPrimary : colors.colorTextSecondary,
                fontWeight: isLiveRisk ? 600 : 400,
                whiteSpace: "nowrap",
              }}
            >
              {isLiveRisk ? "实盘" : "(估)"}
            </span>
            <QuestionCircleOutlined
              className="astro-help-icon"
              title={
                isLiveRisk
                  ? `实盘整户 MMR（A: ${card.risk.account_label_a ?? "—"} ${card.risk.account_mmr_pct_a?.toFixed(1) ?? "--"}% / 单仓 ${card.risk.live_mmr_pct_a?.toFixed(1) ?? "--"}% ｜ B: ${card.risk.account_label_b ?? "—"} ${card.risk.account_mmr_pct_b?.toFixed(1) ?? "--"}% / 单仓 ${card.risk.live_mmr_pct_b?.toFixed(1) ?? "--"}%）`
                  : `理论估算占用（基准假设 MMR≈${card.risk.mmr_assumption_pct.toFixed(2)}%，行情缺失或现货腿显示 --，非交易所账户实时全仓 MMR，请以实盘为准）`
              }
            />
          </div>
        </div>

        {/* 13. 爆率/ADL：清晰区分「实盘 / 全仓共享 / 理论估」 + ADL 代理彩点 */}
        <div className="astro-card-row">
          <div className="astro-card-row-main">
            <span className="astro-row-label">爆率/ADL:</span>
            <span className="astro-row-value">
              {hasWorstLiqFallback ? (
                <span
                  style={{
                    color: liqBadgeColor,
                    fontWeight: 600,
                  }}
                >
                  {card.risk.worst_liq_dist_pct!.toFixed(1)}% ({isLiveRisk ? "实盘" : "理论估"})
                </span>
              ) : (
                <>
                  <span
                    style={
                      card.risk.liq_level === "danger" || card.risk.liq_level === "breached"
                        ? { color: colors.colorError, fontWeight: 600 }
                        : undefined
                    }
                  >
                    {liqTextA}
                  </span>
                  <span className="astro-adl-dot" style={{ background: adlColor }} />
                  <span style={{ margin: "0 4px", color: colors.colorTextQuaternary }}>|</span>
                  <span
                    style={
                      card.risk.liq_level === "danger" || card.risk.liq_level === "breached"
                        ? { color: colors.colorError, fontWeight: 600 }
                        : undefined
                    }
                  >
                    {liqTextB}
                  </span>
                  <span className="astro-adl-dot" style={{ background: adlColor }} />
                  {hasPerLegLiq ? (
                    <span
                      data-testid="astro-card-liq-source-badge"
                      style={{
                        marginLeft: 4,
                        fontSize: 10.5,
                        fontWeight: 600,
                        color: liqBadgeColor,
                      }}
                    >
                      {isLiveRisk ? "实盘" : card.risk.theoretical_price_inflation_warn ? "理论估⚠" : "理论估"}
                    </span>
                  ) : null}
                </>
              )}
            </span>
            <span
              title={`${resolveLiqNote(card.risk)}${card.risk.theoretical_guide_note ? ` ｜ ${card.risk.theoretical_guide_note}` : ""} ｜ ADL代理（市场级）：${adlMeta.label}${card.risk.adl_proxy_score !== null ? ` (${card.risk.adl_proxy_score})` : ""}${card.risk.adl_proxy_drivers.length ? ` · ${card.risk.adl_proxy_drivers.join(" / ")}` : ""}`}
              style={{ display: "inline-flex", alignItems: "center", gap: 3, whiteSpace: "nowrap", flexShrink: 0 }}
            >
              {hasWorstLiqFallback ? <span className="astro-adl-dot" style={{ background: adlColor }} /> : null}
              <span style={{ fontSize: 11, color: colors.colorTextSecondary, whiteSpace: "nowrap" }}>ADL代理</span>
              <QuestionCircleOutlined className="astro-help-icon" />
            </span>
          </div>
        </div>
      </div>

      {/* 底部极简三开关安全控制条（严格复用 L0 Popconfirm / L1-L3 preview+confirm 管道） */}
      <div className="astro-card-footer">
        <div className="astro-card-switches">
          {renderSwitch("status", card.status, "启用")}
          {renderSwitch("disableOpen", card.disable_open, "禁开")}
          {renderSwitch("disableClose", card.disable_close, "禁平")}
        </div>
        {card.has_unresolved_op && card.unresolved_op_id ? (
          <Button
            size="small"
            danger
            type="link"
            style={{ padding: 0, height: "auto", fontSize: 11.5 }}
            icon={<SyncOutlined />}
            loading={busyField === "reconcile"}
            disabled={anyBusy && busyField !== "reconcile"}
            onClick={() => onReconcile(card)}
          >
            同步对账
          </Button>
        ) : null}
      </div>
    </div>
  );
});

export const AstroCardsGrid = memo(function AstroCardsGrid({
  cards,
  loading = false,
  switchStatus,
  highlightCardId,
  pinnedIds,
  fallbackTargetMsByCardId,
  gridCols = "auto",
  gridDensity = "normal",
  externalBusy = false,
  onTogglePin,
  onEditCard,
  onInspectCard,
  onCardMutated,
  onRequestDeleteCard,
  onCardDeleted,
  onUnknownOp,
  onBusyChange,
  onOpenOps,
}: AstroCardsGridProps) {
  const { token } = theme.useToken();
  const [busyKey, setBusyKey] = useState<string | null>(null);
  const busyRef = useRef<string | null>(null);
  const [togglePreview, setTogglePreview] = useState<WebAstroCardPreviewResponse | null>(null);
  const [togglePayload, setTogglePayload] = useState<WebAstroCardToggleInput | undefined>(undefined);
  const [toggleSourceCard, setToggleSourceCard] = useState<WebAstroCard | null>(null);

  // 通过 latestRef 保持 4 个写操作回调永久引用恒定（useCallback(..., [])），彻底避免无谓 memo 击穿
  const latestRef = useRef({
    togglePreview,
    externalBusy,
    switchStatus,
    onCardMutated,
    onRequestDeleteCard,
    onCardDeleted,
    onUnknownOp,
  });
  latestRef.current = {
    togglePreview,
    externalBusy,
    switchStatus,
    onCardMutated,
    onRequestDeleteCard,
    onCardDeleted,
    onUnknownOp,
  };

  useEffect(() => {
    onBusyChange?.(busyKey !== null || togglePreview !== null);
  }, [busyKey, togglePreview, onBusyChange]);

  useEffect(() => {
    return () => {
      onBusyChange?.(false);
    };
  }, [onBusyChange]);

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
        message.error(err.message, err.code === "ASTRO_SILENT_REVERT" ? 8 : 4);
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
      const swNow = latestRef.current.switchStatus;
      const needConfirm = swNow?.confirm_toggle ?? true;
      const isDryRunOnly = Boolean(swNow?.dry_run_only) && !swNow?.effective;
      if (!needConfirm && !isDryRunOnly) {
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
        message.error(err.message, err.code === "ASTRO_SILENT_REVERT" ? 8 : 4);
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

  const handleDeleteClick = useCallback(async (card: WebAstroCard) => {
    const cur = latestRef.current;
    if (!card.id || !cur.onRequestDeleteCard || busyRef.current !== null || cur.togglePreview !== null || cur.externalBusy) return;
    const key = `del:${card.id}`;
    busyRef.current = key;
    setBusyKey(key);
    try {
      await cur.onRequestDeleteCard(card);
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
      if (res.deleted) {
        latestRef.current.onCardDeleted?.(res.card_id);
      } else if (res.card) {
        latestRef.current.onCardMutated(res.card, { previousCard: card });
      }
    } catch (err: unknown) {
      if (err instanceof AstroCardApiError && err.code === "RECONCILE_INCONCLUSIVE") {
        message.warning("远端返回异常空列表，暂无法确认删卡结果，请稍后重试对账");
      } else {
        message.error(err instanceof Error ? err.message : "只读对账失败");
      }
    } finally {
      if (busyRef.current === key) {
        busyRef.current = null;
        setBusyKey(null);
      }
    }
  }, []);

  // 晴空鲜亮（浅色）/ 提亮暗夜 / 柔和低调三主题变量（纯 AntD token 同步推导，严禁 render 期查 DOM）
  const bgLower = token.colorBgContainer.toLowerCase();
  const isDark = bgLower.startsWith("#1") || bgLower.startsWith("#0");
  const isQuiet =
    !isDark && (bgLower === "#f7f8f7" || token.colorPrimary.toLowerCase() === "#586b66");

  const cardColors = useMemo<CardColorTokens>(
    () => ({
      colorSuccess: token.colorSuccess,
      colorError: token.colorError,
      colorWarning: token.colorWarning,
      colorPrimary: token.colorPrimary,
      colorText: token.colorText,
      colorTextSecondary: token.colorTextSecondary,
      colorTextQuaternary: token.colorTextQuaternary,
    }),
    [
      token.colorSuccess,
      token.colorError,
      token.colorWarning,
      token.colorPrimary,
      token.colorText,
      token.colorTextSecondary,
      token.colorTextQuaternary,
    ]
  );

  const themeVars = useMemo<CSSProperties>(
    () => ({
      ["--ac-stage-bg" as string]: isDark ? "#0f172a" : isQuiet ? "#f3f5f4" : "#edf4ff",
      ["--ac-bg" as string]: isDark ? "#17233b" : "#ffffff",
      ["--ac-border" as string]: isDark ? "#2b3f63" : isQuiet ? "#dce3e0" : "#d5e3f7",
      ["--ac-shadow" as string]: isDark
        ? "0 3px 10px rgba(0, 0, 0, 0.32)"
        : isQuiet
          ? "0 1px 4px rgba(15, 23, 42, 0.04)"
          : "0 2px 8px rgba(37, 99, 235, 0.06)",
      ["--ac-hover-border" as string]: isDark ? "#60a5fa" : isQuiet ? "#7c948e" : "#60a5fa",
      ["--ac-hover-shadow" as string]: isDark
        ? "0 8px 24px rgba(56, 189, 248, 0.18)"
        : isQuiet
          ? "0 6px 16px rgba(15, 23, 42, 0.08)"
          : "0 8px 22px rgba(37, 99, 235, 0.13)",
      ["--ac-pin-bg" as string]: isDark
        ? "linear-gradient(180deg, rgba(251, 191, 36, 0.22) 0%, #17233b 44%)"
        : isQuiet
          ? "linear-gradient(180deg, #fdf8e7 0%, #ffffff 42%)"
          : "linear-gradient(180deg, #fef9c3 0%, #fffdf2 32%, #ffffff 76%)",
      ["--ac-pin-border" as string]: isDark ? "#fbbf24" : isQuiet ? "#d99b26" : "#f59e0b",
      ["--ac-pin-hover-border" as string]: isDark ? "#fde047" : isQuiet ? "#b47b14" : "#d97706",
      ["--ac-pin-top" as string]: isDark
        ? "linear-gradient(90deg, #f59e0b, #fde047)"
        : isQuiet
          ? "linear-gradient(90deg, #d99b26, #eab308)"
          : "linear-gradient(90deg, #f59e0b, #fbbf24)",
      ["--ac-pin-shadow" as string]: isDark
        ? "0 5px 20px rgba(251, 191, 36, 0.22)"
        : isQuiet
          ? "0 3px 12px rgba(217, 155, 38, 0.14)"
          : "0 5px 18px rgba(245, 158, 11, 0.22)",
      ["--ac-pin-hover-shadow" as string]: isDark
        ? "0 8px 24px rgba(251, 191, 36, 0.3)"
        : isQuiet
          ? "0 6px 16px rgba(217, 155, 38, 0.2)"
          : "0 8px 22px rgba(245, 158, 11, 0.28)",
      ["--ac-pin-badge-fg" as string]: isDark ? "#0f172a" : "#ffffff",
      ["--ac-pin-badge-bd" as string]: isDark ? "#fde047" : "#d97706",
      ["--ac-text" as string]: isDark ? "#f8fafc" : "#0f172a",
      ["--ac-text-secondary" as string]: isDark ? "#a5b8d4" : "#475569",
      ["--ac-muted" as string]: isDark ? "#64748b" : "#94a3b8",
      ["--ac-icon" as string]: isDark ? "#a5b8d4" : "#64748b",
      ["--ac-icon-hover-bg" as string]: isDark ? "rgba(96, 165, 250, 0.16)" : "#eff6ff",
      ["--ac-divider" as string]: isDark ? "#263858" : isQuiet ? "#e3e8e6" : "#e2ecf8",
      ["--ac-primary" as string]: isDark ? "#38bdf8" : "#2563eb",
      ["--ac-ex-perp-bg" as string]: isDark ? "rgba(250, 204, 21, 0.2)" : "#fef3c7",
      ["--ac-ex-perp-fg" as string]: isDark ? "#fde047" : "#b45309",
      ["--ac-ex-perp-bd" as string]: isDark ? "rgba(250, 204, 21, 0.42)" : "#fde68a",
      ["--ac-ex-spot-bg" as string]: isDark ? "rgba(52, 211, 153, 0.22)" : "#d1fae5",
      ["--ac-ex-spot-fg" as string]: isDark ? "#6ee7b7" : "#047857",
      ["--ac-ex-spot-bd" as string]: isDark ? "rgba(52, 211, 153, 0.45)" : "#6ee7b7",
      ["--ac-lev-bg" as string]: isDark ? "rgba(168, 85, 247, 0.26)" : "#ede9fe",
      ["--ac-lev-fg" as string]: isDark ? "#e9d5ff" : "#6d28d9",
      ["--ac-lev-bd" as string]: isDark ? "rgba(192, 132, 252, 0.5)" : "#c4b5fd",
      ["--ac-step-border" as string]: isDark ? "#475569" : "#94a3b8",
      ["--ac-danger-icon" as string]: isDark ? "#fb7185" : "#ef4444",
      ["--ac-danger-icon-hover" as string]: isDark ? "#fda4af" : "#dc2626",
      ["--ac-danger-hover-bg" as string]: isDark ? "rgba(244, 63, 94, 0.2)" : "#fef2f2",
    }),
    [isDark, isQuiet]
  );

  const { pinnedCards, unpinnedCards, showPinnedGroups } = useMemo(() => {
    const pinned: WebAstroCard[] = [];
    const unpinned: WebAstroCard[] = [];
    for (const c of cards) {
      if (c.id && pinnedIds.has(c.id)) {
        pinned.push(c);
      } else {
        unpinned.push(c);
      }
    }
    return {
      pinnedCards: pinned,
      unpinnedCards: unpinned,
      showPinnedGroups: pinned.length > 0 && unpinned.length > 0,
    };
  }, [cards, pinnedIds]);

  // #T070: >36 张卡时首帧仅挂载前 30 张（含全部置顶卡），其余按 rAF 分批补齐避免一次性堵塞主线程
  const PROGRESSIVE_THRESHOLD = 36;
  const INITIAL_MOUNT_BATCH = 30;
  const MOUNT_BATCH_STEP = 36;
  const [mountedCount, setMountedCount] = useState<number>(() =>
    cards.length > PROGRESSIVE_THRESHOLD ? INITIAL_MOUNT_BATCH : cards.length
  );

  useEffect(() => {
    if (cards.length <= PROGRESSIVE_THRESHOLD) {
      setMountedCount((prev) => (prev === cards.length ? prev : cards.length));
      return;
    }
    if (mountedCount >= cards.length) {
      return;
    }
    const minStart = Math.max(INITIAL_MOUNT_BATCH, pinnedCards.length);
    if (mountedCount < minStart) {
      setMountedCount(Math.min(cards.length, minStart));
      return;
    }
    if (typeof window === "undefined" || typeof window.requestAnimationFrame !== "function") {
      setMountedCount(cards.length);
      return;
    }
    const rafId = window.requestAnimationFrame(() => {
      setMountedCount((prev) => Math.min(cards.length, Math.max(prev, minStart) + MOUNT_BATCH_STEP));
    });
    return () => window.cancelAnimationFrame(rafId);
  }, [cards.length, mountedCount, pinnedCards.length]);

  const effectiveLimit =
    cards.length > PROGRESSIVE_THRESHOLD
      ? Math.max(INITIAL_MOUNT_BATCH, Math.min(cards.length, mountedCount))
      : cards.length;
  const visibleUnpinnedCards = useMemo(() => {
    const remaining = Math.max(0, effectiveLimit - pinnedCards.length);
    return remaining >= unpinnedCards.length ? unpinnedCards : unpinnedCards.slice(0, remaining);
  }, [effectiveLimit, pinnedCards.length, unpinnedCards]);
  const visibleFlatCards = useMemo(() => {
    if (effectiveLimit >= cards.length) return cards;
    if (pinnedCards.length === 0) return cards.slice(0, effectiveLimit);
    return [...pinnedCards, ...visibleUnpinnedCards];
  }, [cards, effectiveLimit, pinnedCards, visibleUnpinnedCards]);

  const anyBusy = busyKey !== null || togglePreview !== null || externalBusy;
  const hasDeleteHandler = Boolean(onRequestDeleteCard);

  const resolveCardBusyField = (cardId: string | null): CardBusyKind => {
    if (!cardId || !busyKey) return null;
    if (busyKey === `${cardId}:status`) return "status";
    if (busyKey === `${cardId}:disableOpen`) return "disableOpen";
    if (busyKey === `${cardId}:disableClose`) return "disableClose";
    if (busyKey === `del:${cardId}`) return "delete";
    if (busyKey === `rec:${cardId}`) return "reconcile";
    return null;
  };

  if (loading && cards.length === 0) {
    return (
      <div style={{ padding: "48px 0", textAlign: "center" }}>
        <Spin />
      </div>
    );
  }

  if (!loading && cards.length === 0) {
    return <Empty description="暂无符合条件的 Astro 卡片" style={{ padding: "36px 0" }} />;
  }

  const renderCardElement = (card: WebAstroCard) => {
    const cardKey = card.id || `${card.name}-${card.buy_ex}-${card.sell_ex}`;
    const fallbackTargetMs =
      card.id && fallbackTargetMsByCardId && card.id in fallbackTargetMsByCardId
        ? fallbackTargetMsByCardId[card.id]
        : null;
    return (
      <AstroCardItem
        key={cardKey}
        card={card}
        fallbackTargetMs={fallbackTargetMs}
        switchStatus={switchStatus}
        isPinned={Boolean(card.id && pinnedIds.has(card.id))}
        isHighlighted={Boolean(highlightCardId && card.id === highlightCardId)}
        busyField={resolveCardBusyField(card.id)}
        anyBusy={anyBusy}
        isDark={isDark}
        colors={cardColors}
        hasDeleteHandler={hasDeleteHandler}
        onTogglePin={onTogglePin}
        onEditCard={onEditCard}
        onInspectCard={onInspectCard}
        onL0Toggle={handleL0Toggle}
        onNonL0Toggle={handleNonL0Toggle}
        onDeleteClick={handleDeleteClick}
        onReconcile={handleReconcile}
        onOpenOps={onOpenOps}
      />
    );
  };

  return (
    <>
      <Spin spinning={loading}>
        <div
          className="astro-cards-grid"
          data-testid="astro-cards-grid"
          data-cols={gridCols}
          data-density={gridDensity}
          data-theme={isDark ? "dark" : isQuiet ? "quiet" : "light"}
          style={themeVars}
        >
          {showPinnedGroups ? (
            <>
              <div className="astro-cards-section-header" data-testid="astro-section-pinned">
                <PushpinFilled className="astro-section-pin-icon" />
                <span>已置顶 ({pinnedCards.length})</span>
              </div>
              <div className="astro-cards-grid-section">{pinnedCards.map(renderCardElement)}</div>
              <div className="astro-cards-section-header astro-cards-section-header--rest" data-testid="astro-section-rest">
                <span>全部卡片 ({unpinnedCards.length})</span>
              </div>
              <div className="astro-cards-grid-section">{visibleUnpinnedCards.map(renderCardElement)}</div>
            </>
          ) : (
            <div className="astro-cards-grid-section">{visibleFlatCards.map(renderCardElement)}</div>
          )}
        </div>
      </Spin>

      {togglePreview !== null ? (
        <Suspense fallback={null}>
          <AstroCardConfirmModal
            open
            preview={togglePreview}
            toggle={togglePayload}
            onCancel={() => {
              setTogglePreview(null);
              setTogglePayload(undefined);
              setToggleSourceCard(null);
            }}
            onPreviewReplaced={(nextPrev) => setTogglePreview(nextPrev)}
            onCardSynced={(synced) => onCardMutated(synced, { previousCard: toggleSourceCard ?? undefined })}
            onUnknownOp={(cid, opId) => {
              const base = togglePreview?.card ?? toggleSourceCard;
              if (base) {
                onCardMutated(toUnknownAstroCard(base, opId), { previousCard: toggleSourceCard ?? undefined });
              }
              onUnknownOp?.(cid, opId);
            }}
            onSuccess={(res) => {
              if (res.warning) {
                message.warning(res.warning, 6);
              } else {
                message.success("卡片开关已原地更新");
              }
              if (res.card) {
                onCardMutated(res.card, { previousCard: toggleSourceCard ?? undefined, warning: res.warning });
              }
              setTogglePreview(null);
              setTogglePayload(undefined);
              setToggleSourceCard(null);
            }}
          />
        </Suspense>
      ) : null}
    </>
  );
});
