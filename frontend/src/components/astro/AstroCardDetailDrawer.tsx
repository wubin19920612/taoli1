import { CompassOutlined, DeleteOutlined, ReloadOutlined } from "@ant-design/icons";
import { Alert, Button, Descriptions, Divider, Drawer, Space, Table, Tag, Tooltip, Typography, theme } from "antd";
import type { ColumnsType } from "antd/es/table";
import { useEffect, useState } from "react";

import {
  AstroCardApiError,
  fetchWebAstroCardDetail,
  fetchWebAstroOps,
  reconcileWebAstroOp,
  type WebAstroCard,
  type WebAstroCardOpRecord,
  type WebAstroSwitchStatus,
} from "../../api/astroCards";
import {
  adlLevelMeta,
  buildTriageUrlForCard,
  cardTypeMeta,
  formatAstroFundingCap,
  formatCardDisplayTitle,
  formatCompactNum,
  formatPct,
  formatUsdt,
  isNearFundingCap,
  isSpotBuyLeg,
  isSpotSellLeg,
  liqLevelColor,
  normalizeIntervalTransitionTone,
  premiumSourceLabel,
  resolveDeleteActionState,
  stateTagMeta,
} from "./AstroCardFormatters";
import { SettlementCountdownSingle } from "./settlementClock";

interface AstroCardDetailDrawerProps {
  open: boolean;
  card: WebAstroCard | null;
  fallbackTargetMs?: number | null;
  switchStatus: WebAstroSwitchStatus | null;
  writeDisabledReason?: string | null;
  deleteBusy?: boolean;
  externalBusy?: boolean;
  onClose: () => void;
  onEdit: (card: WebAstroCard) => void;
  onDelete?: (card: WebAstroCard) => void;
  onCardSynced?: (card: WebAstroCard) => void;
  onCardDeleted?: (cardId: string) => void;
}

export function AstroCardDetailDrawer({
  open,
  card,
  fallbackTargetMs = null,
  switchStatus,
  writeDisabledReason,
  deleteBusy = false,
  externalBusy = false,
  onClose,
  onEdit,
  onDelete,
  onCardSynced,
  onCardDeleted,
}: AstroCardDetailDrawerProps) {
  const { token } = theme.useToken();
  const [freshLoading, setFreshLoading] = useState(false);
  const [ops, setOps] = useState<WebAstroCardOpRecord[]>([]);
  const [opsLoading, setOpsLoading] = useState(false);
  const [reconcilingId, setReconcilingId] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const [errorMsg, setErrorMsg] = useState<string | null>(null);

  const loadCardOps = async (cardId: string) => {
    setOpsLoading(true);
    try {
      const res = await fetchWebAstroOps({ card_id: cardId, limit: 20 });
      setOps(res.ops);
    } catch {
      setOps([]);
    } finally {
      setOpsLoading(false);
    }
  };

  useEffect(() => {
    if (open && card?.id) {
      setNotice(null);
      setErrorMsg(null);
      void loadCardOps(card.id);
    }
  }, [open, card?.id]);

  if (!card) return null;

  const stMeta = stateTagMeta(card.state);
  const typeMeta = cardTypeMeta(card.type);
  const displayTitle = formatCardDisplayTitle(card);
  const titleCollapsed = displayTitle !== (card.name || "").trim();
  const adlMeta = adlLevelMeta(card.risk.adl_proxy_level);

  const handleFreshRefresh = async () => {
    if (!card.id) return;
    setFreshLoading(true);
    setErrorMsg(null);
    setNotice(null);
    try {
      const res = await fetchWebAstroCardDetail(card.id, { fresh: true });
      onCardSynced?.(res.card);
      setNotice("已从 Astro 获取最新无缓存快照");
    } catch (err: unknown) {
      setErrorMsg(err instanceof Error ? err.message : "强制刷新失败");
    } finally {
      setFreshLoading(false);
    }
  };

  const handleReconcile = async (opId: string) => {
    setReconcilingId(opId);
    setErrorMsg(null);
    try {
      const res = await reconcileWebAstroOp(opId);
      setNotice(`对账结果（${res.status}）：${res.message}`);
      if (res.deleted) {
        onCardDeleted?.(res.card_id);
        return;
      }
      if (res.card) onCardSynced?.(res.card);
      if (card.id) await loadCardOps(card.id);
    } catch (err: unknown) {
      if (err instanceof AstroCardApiError && err.code === "RECONCILE_INCONCLUSIVE") {
        setErrorMsg("远端返回异常空列表，暂无法确认删卡结果（op 保持未决），请稍后重试对账");
      } else {
        setErrorMsg(err instanceof Error ? err.message : "对账失败");
      }
    } finally {
      setReconcilingId(null);
    }
  };

  const opCols: ColumnsType<WebAstroCardOpRecord> = [
    {
      title: "时间",
      dataIndex: "created_at_ms",
      width: 140,
      render: (ms: number) => new Date(ms).toLocaleString(),
    },
    { title: "级别", dataIndex: "risk_level", width: 64, render: (v: string) => <Tag>{v}</Tag> },
    {
      title: "状态",
      dataIndex: "status",
      width: 110,
      render: (s: string) => (
        <Tag color={s === "confirmed" || s === "confirmed_by_recheck" ? "green" : s === "unknown" ? "red" : "orange"}>
          {s}
        </Tag>
      ),
    },
    {
      title: "变更/说明",
      key: "msg",
      render: (_, row) => (
        <Space direction="vertical" size={2}>
          {row.diff.map((d, idx) => (
            <span key={idx} style={{ fontSize: 12 }}>
              {String(d.label ?? d.field ?? "")}: {String(d.before ?? "")} → {String(d.after ?? "")}
            </span>
          ))}
          {row.message ? <Typography.Text type="secondary" style={{ fontSize: 12 }}>{row.message}</Typography.Text> : null}
        </Space>
      ),
    },
    {
      title: "对账",
      key: "act",
      width: 90,
      render: (_, row) =>
        row.status === "unknown" || row.status === "submitting" ? (
          <Button
            size="small"
            danger
            loading={reconcilingId === row.id}
            onClick={() => void handleReconcile(row.id)}
          >
            同步对账
          </Button>
        ) : null,
    },
  ];

  const canEdit = Boolean(switchStatus?.effective || switchStatus?.dry_run_only) && !writeDisabledReason && !card.has_unresolved_op;
  const deleteAction = writeDisabledReason
    ? { enabled: false, isDryRun: false, tooltip: writeDisabledReason }
    : resolveDeleteActionState(card, switchStatus, deleteBusy || externalBusy);
  const triageUrl = buildTriageUrlForCard(card);
  const activeTrA =
    card.interval_transition_a &&
    card.interval_transition_a.phase !== "STABLE" &&
    card.interval_transition_a.badge_text
      ? card.interval_transition_a
      : null;
  const activeTrB =
    card.interval_transition_b &&
    card.interval_transition_b.phase !== "STABLE" &&
    card.interval_transition_b.badge_text
      ? card.interval_transition_b
      : null;

  return (
    <Drawer
      open={open}
      onClose={onClose}
      width={680}
      title={
        <Space size={8} wrap>
          <span>{displayTitle}</span>
          {titleCollapsed ? (
            <Typography.Text type="secondary" style={{ fontSize: 12, fontWeight: 400 }}>
              ({card.name})
            </Typography.Text>
          ) : null}
          <Tooltip title={`${typeMeta.code}（${typeMeta.shortTitle}）`}>
            <Tag
              color={typeMeta.color}
              style={{ margin: 0, fontWeight: 700, fontFamily: "ui-monospace, monospace" }}
            >
              {typeMeta.code}
            </Tag>
          </Tooltip>
          <Tag color={stMeta.color}>{stMeta.label}</Tag>
          <Tag color={card.route_variant === "gc" ? "purple" : "default"}>
            {card.route_variant === "gc" ? "GC 跨所共享" : "原生路由"}
          </Tag>
        </Space>
      }
      extra={
        <Space>
          {triageUrl ? (
            <Button
              size="small"
              icon={<CompassOutlined />}
              data-testid="astro-drawer-open-triage"
              onClick={() => {
                onClose();
                window.history.pushState({}, "", triageUrl);
                window.dispatchEvent(new Event("taoli1:navigate"));
              }}
            >
              一屏研判
            </Button>
          ) : null}
          <Button size="small" icon={<ReloadOutlined />} loading={freshLoading} onClick={() => void handleFreshRefresh()}>
            强制实时查
          </Button>
          <Tooltip title={writeDisabledReason || (card.has_unresolved_op ? "存在未决操作，请先同步对账" : switchStatus?.reason || "")}>
            <Button size="small" type="primary" disabled={!canEdit} onClick={() => onEdit(card)}>
              编辑参数
            </Button>
          </Tooltip>
        </Space>
      }
    >
      <Space direction="vertical" size={12} style={{ width: "100%" }}>
        {card.has_unresolved_op && card.unresolved_op_id ? (
          <Alert
            type="error"
            showIcon
            message="该卡片存在结果未明的写操作（unknown），常规修改已暂停"
            action={
              <Button
                size="small"
                danger
                loading={reconcilingId === card.unresolved_op_id}
                onClick={() => void handleReconcile(card.unresolved_op_id!)}
              >
                立即同步对账
              </Button>
            }
          />
        ) : null}

        {notice ? <Alert type="success" showIcon message={notice} /> : null}
        {errorMsg ? <Alert type="error" showIcon message={errorMsg} /> : null}

        <Descriptions size="small" bordered column={2}>
          <Descriptions.Item label="卡片 ID">{card.id ?? "—"}</Descriptions.Item>
          <Descriptions.Item label="配置指纹">{card.config_fingerprint.slice(0, 12)}</Descriptions.Item>
          <Descriptions.Item label="买入腿 (A)">
            {card.venue_a} ({card.buy_ex}) {card.dex_a ? `· HL:${card.dex_a}` : ""}
          </Descriptions.Item>
          <Descriptions.Item label="卖出腿 (B)">
            {card.venue_b} ({card.sell_ex}) {card.dex_b ? `· HL:${card.dex_b}` : ""}
          </Descriptions.Item>
          <Descriptions.Item label="开仓条件 / 实开">
            {card.open_auto ? formatPct(card.open_condition_pct) : "不自动"} / {formatPct(card.open_spread_now)}
          </Descriptions.Item>
          <Descriptions.Item label="清仓条件 / 实清">
            {card.close_auto ? formatPct(card.close_condition_pct) : "不自动"} / {formatPct(card.close_spread_now)}
          </Descriptions.Item>
          {card.ratio_mode ? (
            <Descriptions.Item label="比值换算链" span={2}>
              基准 regressionValue={card.regression_value ?? "—"} ｜ 倍率 rateMultiply={card.rate_multiply ?? "1"} ｜
              有效缩放 scale={card.effective_ratio_scale ?? "—"} ｜ 原始开/清={card.raw_open_position ?? "—"} /{" "}
              {card.raw_close_position ?? "—"}
            </Descriptions.Item>
          ) : null}
          <Descriptions.Item label="总仓位上限 (U)">{formatUsdt(card.max_trade_usdt, 0)}</Descriptions.Item>
          <Descriptions.Item label="单笔下单范围 (U)">
            {formatCompactNum(card.min_notional, 2)} ~ {formatCompactNum(card.max_notional, 2)} U（杠杆 {card.leverage ?? "—"}x）
          </Descriptions.Item>
          <Descriptions.Item label="买腿持仓/均价">
            量 {formatCompactNum(card.qty_a, 4)} · 均 {formatCompactNum(card.avg_open_a, 6)} · 成本 {formatUsdt(card.leg_a_notional)} / 现价 {formatUsdt(card.leg_a_mark_notional)}
          </Descriptions.Item>
          <Descriptions.Item label="卖腿持仓/均价">
            量 {formatCompactNum(card.qty_b, 4)} · 均 {formatCompactNum(card.avg_open_b, 6)} · 成本 {formatUsdt(card.leg_b_notional)} / 现价 {formatUsdt(card.leg_b_mark_notional)}
          </Descriptions.Item>
          <Descriptions.Item label="占用率（单腿口径）">
            {formatPct(card.utilization_pct, 1)} {card.leg_imbalance ? <Tag color="red">单腿失衡</Tag> : null}
          </Descriptions.Item>
          <Descriptions.Item label="未实现 / Astro 盈亏">
            {formatUsdt(card.unrealized_usdt, 2)} / {formatUsdt(card.astro_profit, 2)}
          </Descriptions.Item>
          <Descriptions.Item label="溢价指数 (A / B)">
            {formatPct(card.premium_pct_a, 3, true)} ({premiumSourceLabel(card.premium_source_a)}
            {card.premium_raw_pct_a !== null && card.premium_raw_pct_a !== undefined
              ? ` · 2m稳/瞬时 ${formatPct(card.premium_raw_pct_a, 2, true)}`
              : ""}
            ) / {formatPct(card.premium_pct_b, 3, true)} ({premiumSourceLabel(card.premium_source_b)}
            {card.premium_raw_pct_b !== null && card.premium_raw_pct_b !== undefined
              ? ` · 2m稳/瞬时 ${formatPct(card.premium_raw_pct_b, 2, true)}`
              : ""}
            )
          </Descriptions.Item>
          <Descriptions.Item label="费率差 / 最近结算">
            {formatPct(card.funding_diff_pct, 4, true)}（净时 {formatPct(card.net_funding_hourly_pct, 4, true)}）· 倒计时{" "}
            <SettlementCountdownSingle
              nextFundingAtA={card.next_funding_at_a}
              nextFundingAtB={card.next_funding_at_b}
              fallbackTargetMs={fallbackTargetMs}
              fallbackSeconds={card.next_settlement_in_s}
            />
          </Descriptions.Item>
          {activeTrA || activeTrB ? (
            <Descriptions.Item label="周期切换进度 (A / B)" span={2}>
              <Space direction="vertical" size={4} data-testid="astro-drawer-interval-transition">
                {[
                  { key: "a", label: `买腿 (${card.venue_a || card.buy_ex})`, tr: activeTrA },
                  { key: "b", label: `卖腿 (${card.venue_b || card.sell_ex})`, tr: activeTrB },
                ].map(({ key, label, tr }) =>
                  tr ? (
                    <Space key={key} size={6} wrap>
                      <Typography.Text style={{ fontSize: 12 }}>{label}：</Typography.Text>
                      <Tag
                        color={(() => {
                          const tone = normalizeIntervalTransitionTone(tr.badge_tone);
                          return tone === "default" ? undefined : tone;
                        })()}
                        style={{ margin: 0 }}
                        data-testid={`astro-drawer-interval-tag-${key}`}
                      >
                        {tr.badge_text}
                      </Tag>
                      {tr.detail_text ? (
                        <Typography.Text type="secondary" style={{ fontSize: 12 }}>
                          {tr.detail_text}
                        </Typography.Text>
                      ) : null}
                    </Space>
                  ) : null
                )}
              </Space>
            </Descriptions.Item>
          ) : null}
          {card.rationality ? (
            <Descriptions.Item label="稳态费率与价差缓冲" span={2}>
              {(() => {
                const rat = card.rationality;
                const tagColor = rat.verdict_tone === "default" ? undefined : rat.verdict_tone;
                const rwText =
                  rat.runway_hours !== null
                    ? `${rat.runway_capped ? "72h+" : `${rat.runway_hours.toFixed(1)}h`}${
                        rat.runway_settlements !== null ? `（${rat.runway_settlements}次结算）` : ""
                      }`
                    : "—";
                return (
                  <Space direction="vertical" size={4} data-testid="astro-drawer-rationality">
                    <Space size={6} wrap>
                      <Tag color={tagColor} style={{ margin: 0 }}>
                        {rat.verdict_label || rat.verdict_code}
                      </Tag>
                      {rat.funding_drift_warning ? (
                        <Tag color="orange" style={{ margin: 0 }}>
                          稳态变脸提醒
                        </Tag>
                      ) : null}
                      {rat.holding_unrealized_loss ? (
                        <Tag color="orange" style={{ margin: 0 }}>
                          持仓浮亏
                        </Tag>
                      ) : null}
                      <Typography.Text style={{ fontSize: 12 }}>
                        本期净时 <strong>{formatPct(rat.projected_net_hourly_pct, 3, true)}/h</strong> ｜ 稳态净时{" "}
                        <strong>{formatPct(rat.steady_net_hourly_pct, 3, true)}/h</strong>
                      </Typography.Text>
                    </Space>
                    <Typography.Text type="secondary" style={{ fontSize: 12 }}>
                      双腿推算费率：A 本期 {formatPct(rat.projected_funding_rate_a, 3, true)} / 稳态{" "}
                      {formatPct(rat.steady_funding_rate_a, 3, true)} ｜ B 本期{" "}
                      {formatPct(rat.projected_funding_rate_b, 3, true)} / 稳态{" "}
                      {formatPct(rat.steady_funding_rate_b, 3, true)}
                    </Typography.Text>
                    <Typography.Text type="secondary" style={{ fontSize: 12 }}>
                      {rat.basis === "holding_close"
                        ? `待回归空间 ${formatPct(rat.net_tradable_spread_pct, 2, true)}（实清 ${formatPct(rat.close_spread_pct, 2)} - 目标 ${formatPct(rat.target_close_pct, 2)}）`
                        : `扣费净价差 ${formatPct(rat.net_tradable_spread_pct, 2, true)}（开仓 ${formatPct(rat.open_spread_pct, 2)} - 费 ${rat.round_trip_fee_pct.toFixed(2)}% - 0.5×宽 ${(0.5 * rat.book_width_pct).toFixed(2)}%）`}
                      {" · "}可扛 <strong>{rwText}</strong>
                      {rat.basis === "holding_close" &&
                      rat.locked_open_net_spread_pct !== null &&
                      rat.locked_open_net_spread_pct !== undefined
                        ? ` ｜ 已锁实开净空间 ${formatPct(rat.locked_open_net_spread_pct, 2, true)}`
                        : ""}
                    </Typography.Text>
                    {rat.index_diff_pct !== null ? (
                      <Typography.Text type="secondary" style={{ fontSize: 12 }}>
                        两所指数差 {formatPct(rat.index_diff_pct, 2, true)}
                        {rat.index_divergence_dir === "positive"
                          ? rat.pure_contract_net_spread_pct !== null && rat.pure_contract_net_spread_pct <= 0
                            ? "（纯合约倒挂·赌指数回归）"
                            : rat.pure_contract_net_spread_pct !== null &&
                                (rat.runway_pure_capped || rat.runway_pure_hours !== null)
                              ? `（扣指数差净空间 ${formatPct(rat.pure_contract_net_spread_pct, 2, true)}，仅扛 ${
                                  rat.runway_pure_capped ? "72h+" : `${rat.runway_pure_hours!.toFixed(1)}h`
                                }）`
                              : "（正指数劈叉）"
                          : rat.index_divergence_dir === "negative"
                            ? "（负指数差，非虚增）"
                            : rat.index_divergence_dir === "spot_basis"
                              ? "（现指偏离）"
                              : ""}
                      </Typography.Text>
                    ) : null}
                    {rat.includes_interval_switch && rat.interval_switch_note ? (
                      <Typography.Text type="secondary" style={{ fontSize: 12 }} data-testid="astro-drawer-interval-switch-note">
                        已计入周期切换：<strong>{rat.interval_switch_note}</strong>
                      </Typography.Text>
                    ) : null}
                  </Space>
                );
              })()}
            </Descriptions.Item>
          ) : null}
          <Descriptions.Item label="费率上限 (A / B)" span={2}>
            {(() => {
              const isSpotA = isSpotBuyLeg(card.type);
              const isSpotB = isSpotSellLeg(card.type);
              const capA = formatAstroFundingCap(card.funding_cap_pct_a, card.funding_floor_pct_a, isSpotA);
              const capB = formatAstroFundingCap(card.funding_cap_pct_b, card.funding_floor_pct_b, isSpotB);
              const nearA = isNearFundingCap(card.funding_rate_a, card.funding_cap_pct_a, card.funding_floor_pct_a, isSpotA);
              const nearB = isNearFundingCap(card.funding_rate_b, card.funding_cap_pct_b, card.funding_floor_pct_b, isSpotB);
              return (
                <Space size={6} wrap>
                  <span>
                    买腿 {capA} / 卖腿 {capB}
                  </span>
                  {nearA || nearB ? <Tag color="red">逼近上限</Tag> : null}
                </Space>
              );
            })()}
          </Descriptions.Item>
          <Descriptions.Item
            label={card.risk.data_source === "live" ? "实盘强平与保证金风控" : "理论强平缓冲（估）"}
            span={2}
          >
            {(() => {
              const isLive = card.risk.data_source === "live";
              const renderLegRisk = (
                label: string,
                src: string | undefined,
                liqPx: number | null,
                dist: number | null,
                liveMmr: number | null | undefined,
                acctMmr: number | null | undefined,
                acctLabel: string | null | undefined,
                usage: number | null,
                stale: boolean | undefined
              ) => {
                if (src === "spot_exempt") {
                  return (
                    <Typography.Text type="secondary" style={{ fontSize: 12 }}>
                      {label}：现货腿豁免强平
                    </Typography.Text>
                  );
                }
                if (src === "live_cross_shared") {
                  return (
                    <Space size={6} wrap style={{ fontSize: 12 }}>
                      <Tag color="blue" style={{ margin: 0 }}>实盘 · 全仓共享</Tag>
                      <span>
                        {label}（{acctLabel || "已连账户"}）整户 MMR{" "}
                        <strong>{acctMmr !== null && acctMmr !== undefined ? `${acctMmr.toFixed(1)}%` : "--"}</strong>
                      </span>
                      {liveMmr !== null && liveMmr !== undefined ? (
                        <Tag color={liveMmr >= 20 ? "orange" : "default"} style={{ margin: 0 }}>
                          单币MMR {liveMmr.toFixed(1)}%
                        </Tag>
                      ) : null}
                      {stale ? <Tag color="warning" style={{ margin: 0 }}>数据陈旧</Tag> : null}
                    </Space>
                  );
                }
                if (src === "live" && dist !== null) {
                  return (
                    <Space size={6} wrap style={{ fontSize: 12 }}>
                      <Tag color="blue" style={{ margin: 0 }}>实盘</Tag>
                      <span>
                        {label}（{acctLabel || "已连账户"}）强平价 <strong>{formatCompactNum(liqPx, 5)}</strong> · 距强平{" "}
                        <strong>{dist.toFixed(1)}%</strong>
                      </span>
                      {liveMmr !== null && liveMmr !== undefined ? (
                        <Tag color={liveMmr >= 20 ? "orange" : "default"} style={{ margin: 0 }}>
                          单币MMR {liveMmr.toFixed(1)}%
                        </Tag>
                      ) : null}
                      {stale ? <Tag color="warning" style={{ margin: 0 }}>数据陈旧</Tag> : null}
                    </Space>
                  );
                }
                if (dist !== null) {
                  return (
                    <Typography.Text type="secondary" style={{ fontSize: 12 }}>
                      {label}估强平价 {formatCompactNum(liqPx, 5)} · 距 {dist.toFixed(1)}% (占用 {usage?.toFixed(0) ?? "--"}%)
                    </Typography.Text>
                  );
                }
                return null;
              };
              const hasGcStress =
                Boolean(card.risk.gc_stress_up_label) ||
                card.risk.gc_stress_account_spread_pct !== null &&
                  card.risk.gc_stress_account_spread_pct !== undefined;
              return (
                <Space direction="vertical" size={4} data-testid="astro-drawer-liq-risk">
                  <Space wrap>
                    <Tag color={isLive ? "blue" : card.risk.theoretical_price_inflation_warn ? "orange" : "default"} style={{ margin: 0 }}>
                      {isLive ? "实盘真相源" : card.risk.theoretical_price_inflation_warn ? "理论估 · 价格暴涨膨胀提醒" : "理论估"}
                    </Tag>
                    <Typography.Text type={isLive ? undefined : "secondary"} italic={!isLive}>
                      最紧腿：
                      {card.risk.worst_liq_dist_pct !== null
                        ? `${isLive ? "" : "≈ "}${card.risk.worst_liq_dist_pct.toFixed(1)}%`
                        : card.risk.liq_source_a === "live_cross_shared" || card.risk.liq_source_b === "live_cross_shared"
                          ? "全仓共享（见整户 MMR）"
                          : "—（空仓或现货）"}
                    </Typography.Text>
                    {liqLevelColor(card.risk.liq_level) ? (
                      <Tag color={liqLevelColor(card.risk.liq_level)}>{card.risk.liq_level}</Tag>
                    ) : null}
                  </Space>
                  {renderLegRisk(
                    "买腿 A",
                    card.risk.liq_source_a,
                    card.risk.liq_px_a,
                    card.risk.liq_dist_pct_a,
                    card.risk.live_mmr_pct_a,
                    card.risk.account_mmr_pct_a,
                    card.risk.account_label_a,
                    card.risk.est_margin_usage_pct_a,
                    card.risk.account_stale_a
                  )}
                  {renderLegRisk(
                    "卖腿 B",
                    card.risk.liq_source_b,
                    card.risk.liq_px_b,
                    card.risk.liq_dist_pct_b,
                    card.risk.live_mmr_pct_b,
                    card.risk.account_mmr_pct_b,
                    card.risk.account_label_b,
                    card.risk.est_margin_usage_pct_b,
                    card.risk.account_stale_b
                  )}
                  {hasGcStress ? (
                    <Typography.Text style={{ fontSize: 12 }}>
                      GC 双情景边界：情景A 同向{" "}
                      <strong>
                        {card.risk.gc_stress_down_pct !== null && card.risk.gc_stress_down_pct !== undefined
                          ? `${card.risk.gc_stress_up_label ?? "净多头(防跳档)"} / 抗跌 ${card.risk.gc_stress_down_pct.toFixed(1)}%`
                          : card.risk.gc_stress_up_label ?? "--"}
                      </strong>
                      {" ｜ "}情景B 整户抗扩{" "}
                      <strong>
                        {card.risk.gc_stress_account_spread_pct !== null && card.risk.gc_stress_account_spread_pct !== undefined
                          ? `${card.risk.gc_stress_account_spread_pct.toFixed(1)}%`
                          : "--"}
                      </strong>
                      {card.risk.gc_stress_card_spread_pct !== null && card.risk.gc_stress_card_spread_pct !== undefined
                        ? `（单卡独立抗扩 ${card.risk.gc_stress_card_spread_pct.toFixed(1)}%，假设同户其余仓位静止）`
                        : ""}
                    </Typography.Text>
                  ) : null}
                  {card.risk.theoretical_guide_note ? (
                    <Typography.Text type="warning" style={{ fontSize: 11.5 }}>
                      {card.risk.theoretical_guide_note}
                    </Typography.Text>
                  ) : null}
                  <Typography.Text type="secondary" style={{ fontSize: 11 }}>
                    {card.risk.liq_note}
                  </Typography.Text>
                </Space>
              );
            })()}
          </Descriptions.Item>
          <Descriptions.Item label="ADL 市场代理" span={2}>
            <Space direction="vertical" size={2}>
              <Space wrap>
                <Tag color={adlMeta.color}>
                  {adlMeta.label} {card.risk.adl_proxy_score !== null ? `(${card.risk.adl_proxy_score})` : ""}
                </Tag>
                {card.risk.adl_proxy_drivers.map((d, i) => (
                  <Tag key={i}>{d}</Tag>
                ))}
              </Space>
              <Typography.Text type="secondary" style={{ fontSize: 11 }}>
                {card.risk.adl_proxy_note}
              </Typography.Text>
            </Space>
          </Descriptions.Item>
        </Descriptions>

        <Divider style={{ margin: "8px 0" }}>本卡最近审计记录</Divider>
        <Table
          size="small"
          loading={opsLoading}
          pagination={false}
          rowKey={(r) => r.id}
          columns={opCols}
          dataSource={ops}
        />

        {onDelete ? (
          <div
            data-testid="astro-detail-danger-zone"
            style={{
              marginTop: 4,
              padding: "12px 14px",
              borderRadius: token.borderRadius,
              border: `1px solid ${token.colorErrorBorder}`,
              background: token.colorErrorBg,
              display: "flex",
              alignItems: "center",
              justifyContent: "space-between",
              gap: 12,
              flexWrap: "wrap",
            }}
          >
            <Space direction="vertical" size={2}>
              <Typography.Text strong type="danger">
                危险区 · 永久删除卡片（L3 不可逆）
              </Typography.Text>
              <Typography.Text type="secondary" style={{ fontSize: 12 }}>
                仅允许删除已暂停且双腿严格空仓的卡片，删除前将锁内无缓存复核。
              </Typography.Text>
            </Space>
            <Tooltip title={deleteAction.tooltip}>
              <span className="astro-icon-btn-wrap">
                <Button
                  danger
                  icon={<DeleteOutlined />}
                  loading={deleteBusy}
                  disabled={!deleteAction.enabled}
                  onClick={() => onDelete(card)}
                >
                  {deleteAction.isDryRun
                    ? "演练删除卡片"
                    : switchStatus?.confirm_delete === false
                      ? "免确认删除卡片"
                      : "永久删除卡片"}
                </Button>
              </span>
            </Tooltip>
          </div>
        ) : null}
      </Space>
    </Drawer>
  );
}
