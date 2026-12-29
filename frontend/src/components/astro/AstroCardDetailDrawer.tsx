import {
  CompassOutlined,
  DeleteOutlined,
  LineChartOutlined,
  PauseCircleOutlined,
  ReloadOutlined,
  SafetyCertificateOutlined,
} from "@ant-design/icons";
import {
  Alert,
  Button,
  Descriptions,
  Divider,
  Drawer,
  Empty,
  Space,
  Spin,
  Table,
  Tabs,
  Tag,
  Tooltip,
  Typography,
  theme,
} from "antd";
import type { ColumnsType } from "antd/es/table";
import { useCallback, useEffect, useState } from "react";

import {
  AstroCardApiError,
  fetchWebAstroCardDetail,
  fetchWebAstroCardGuardian,
  fetchWebAstroOps,
  reconcileWebAstroOp,
  type GuardianEvidenceItem,
  type GuardianLegConstituentView,
  type WebAstroCard,
  type WebAstroCardLegGate,
  type WebAstroCardOpRecord,
  type WebAstroGuardianDossier,
  type WebAstroSwitchStatus,
} from "../../api/astroCards";
import {
  adlLevelMeta,
  buildPairMonitorUrlForCard,
  buildTriageUrlForCard,
  cardTypeMeta,
  formatAstroAmount,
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
  resolveAdlProxyNote,
  resolveDeleteActionState,
  resolveLiqNote,
  stateTagMeta,
} from "./AstroCardFormatters";
import { SettlementCountdownSingle } from "./settlementClock";

interface AstroCardDetailDrawerProps {
  open: boolean;
  card: WebAstroCard | null;
  initialTab?: "overview" | "guardian";
  fallbackTargetMs?: number | null;
  switchStatus: WebAstroSwitchStatus | null;
  writeDisabledReason?: string | null;
  deleteBusy?: boolean;
  safeCloseBusy?: boolean;
  hygienePauseBusy?: boolean;
  externalBusy?: boolean;
  onClose: () => void;
  onEdit: (card: WebAstroCard) => void;
  onDelete?: (card: WebAstroCard) => void;
  onSafeClose?: (card: WebAstroCard) => void;
  onHygienePause?: (card: WebAstroCard) => void;
  onCardSynced?: (card: WebAstroCard) => void;
  onCardDeleted?: (cardId: string) => void;
}

function safeExternalUrl(url: string | null | undefined): string | null {
  if (!url) return null;
  const trimmed = url.trim();
  return /^https?:\/\//i.test(trimmed) ? trimmed : null;
}

function constituentStatusLabel(status: GuardianLegConstituentView["status"]): { text: string; color: string } {
  switch (status) {
    case "ok":
      return { text: "正常", color: "green" };
    case "exempt_spot":
      return { text: "现货豁免", color: "default" };
    case "exempt_hl":
      return { text: "HL 豁免", color: "default" };
    case "unsupported_404":
      return { text: "不支持(404)", color: "default" };
    default:
      return { text: "缺失/陈旧", color: "red" };
  }
}

function sourceHealthColor(status: string): string {
  switch (status) {
    case "ok":
      return "green";
    case "stale":
      return "orange";
    case "missing":
      return "red";
    default:
      return "default";
  }
}

function evidenceSeverityTag(severity: GuardianEvidenceItem["severity"]): { text: string; color: string } {
  switch (severity) {
    case "red":
      return { text: "🔴 高危", color: "error" };
    case "yellow":
      return { text: "🟡 警戒", color: "warning" };
    case "green":
      return { text: "🟢 利好", color: "success" };
    default:
      return { text: "ℹ️ 参考", color: "default" };
  }
}

export function AstroCardDetailDrawer({
  open,
  card,
  initialTab = "overview",
  fallbackTargetMs = null,
  switchStatus,
  writeDisabledReason,
  deleteBusy = false,
  safeCloseBusy = false,
  hygienePauseBusy = false,
  externalBusy = false,
  onClose,
  onEdit,
  onDelete,
  onSafeClose,
  onHygienePause,
  onCardSynced,
  onCardDeleted,
}: AstroCardDetailDrawerProps) {
  const { token } = theme.useToken();
  const [activeTab, setActiveTab] = useState<"overview" | "guardian">(initialTab);
  const [freshLoading, setFreshLoading] = useState(false);
  const [ops, setOps] = useState<WebAstroCardOpRecord[]>([]);
  const [opsLoading, setOpsLoading] = useState(false);
  const [reconcilingId, setReconcilingId] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const [errorMsg, setErrorMsg] = useState<string | null>(null);
  const [dossier, setDossier] = useState<WebAstroGuardianDossier | null>(null);
  const [dossierLoading, setDossierLoading] = useState(false);
  const [dossierError, setDossierError] = useState<string | null>(null);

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

  const loadGuardianDossier = useCallback(async (cardId: string) => {
    setDossierLoading(true);
    setDossierError(null);
    try {
      const res = await fetchWebAstroCardGuardian(cardId);
      setDossier(res);
    } catch (err: unknown) {
      setDossierError(err instanceof Error ? err.message : "加载持仓体检报告失败");
    } finally {
      setDossierLoading(false);
    }
  }, []);

  useEffect(() => {
    if (open && card?.id) {
      setActiveTab(initialTab);
      setNotice(null);
      setErrorMsg(null);
      setDossier(null);
      setDossierError(null);
      void loadCardOps(card.id);
    }
  }, [open, card?.id, initialTab]);

  // 仅当打开「持仓体检」Tab 时按需懒加载 GET /api/astro/cards/{id}/guardian
  useEffect(() => {
    if (!open || !card?.id || activeTab !== "guardian") return;
    let cancelled = false;
    setDossierLoading(true);
    setDossierError(null);
    void fetchWebAstroCardGuardian(card.id)
      .then((res) => {
        if (!cancelled) setDossier(res);
      })
      .catch((err: unknown) => {
        if (!cancelled) {
          setDossierError(err instanceof Error ? err.message : "加载持仓体检报告失败");
        }
      })
      .finally(() => {
        if (!cancelled) setDossierLoading(false);
      });
    return () => {
      cancelled = true;
    };
  }, [open, card?.id, activeTab]);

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
  const spreadUrl = buildPairMonitorUrlForCard(card);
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

  const isAmbushGuardian =
    card.guardian?.watch_role === "ambush_open" || dossier?.watch_role === "ambush_open";

  const isPostCloseHygiene =
    !isAmbushGuardian &&
    !card.holding &&
    card.status &&
    Boolean(
      card.guardian?.post_close_hygiene ||
        dossier?.safe_close?.active_safe_close_status === "completed_hygiene"
    );
  const hygieneMessage =
    dossier?.safe_close?.hygiene_message ||
    card.guardian?.hygiene_message ||
    "安全平仓已双腿归零，建议一键停卡保持账面卫生（L0 刹车，不自动改参）";

  const safeCloseBlockReason = (() => {
    if (writeDisabledReason) return writeDisabledReason;
    if (card.has_unresolved_op) return "存在未决写操作（unknown），请先点击「同步对账」";
    if (!card.id) return "卡片缺少有效 ID";
    if (!card.holding) return "当前空仓，无需安全平仓";
    if (card.qty_a === 0 || card.qty_b === 0) {
      return "纯单腿残仓禁止一键安全平仓，请直接到交易所手工处理";
    }
    if (switchStatus && switchStatus.allow_safe_close === false) {
      return "服务端未开启 WEB_ASTRO_ALLOW_SAFE_CLOSE 开关";
    }
    if (switchStatus && !switchStatus.effective && !switchStatus.dry_run_only) {
      return switchStatus.reason || "当前处于只读模式，请先开启网页改卡开关";
    }
    if (dossier && !dossier.safe_close.eligible && dossier.safe_close.block_reason) {
      return dossier.safe_close.block_reason;
    }
    return null;
  })();

  const renderConstituentLeg = (legView: GuardianLegConstituentView | null, label: string) => {
    if (!legView) {
      return (
        <div
          style={{
            padding: "8px 10px",
            borderRadius: token.borderRadius,
            border: `1px solid ${token.colorBorderSecondary}`,
            background: token.colorFillQuaternary,
          }}
        >
          <Typography.Text type="secondary" style={{ fontSize: 12 }}>
            {label}：暂无指数成分数据
          </Typography.Text>
        </div>
      );
    }
    const st = constituentStatusLabel(legView.status);
    const rows: Array<{ key: string; source: string; weightPct: number | null; zeroed: boolean }> = [
      ...Object.entries(legView.active_weights)
        .sort((a, b) => b[1] - a[1])
        .map(([src, w]) => ({
          key: `active-${src}`,
          source: src,
          weightPct: w,
          zeroed: false,
        })),
      ...legView.zeroed_sources.map((src) => ({
        key: `zero-${src}`,
        source: src,
        weightPct: 0,
        zeroed: true,
      })),
    ];
    return (
      <div
        data-testid={`guardian-constituent-leg-${legView.leg}`}
        style={{
          padding: "10px 12px",
          borderRadius: token.borderRadius,
          border: `1px solid ${token.colorBorderSecondary}`,
          background: token.colorBgContainer,
        }}
      >
        <Space size={6} wrap style={{ marginBottom: 6 }}>
          <Typography.Text strong style={{ fontSize: 12.5 }}>
            {label}：{legView.raw_exchange || legView.canonical_exchange}
          </Typography.Text>
          <Tag color={st.color} style={{ margin: 0, fontSize: 11 }}>
            {st.text}
          </Tag>
          {legView.self_future_weight_pct >= 80 ? (
            <Tag color="error" style={{ margin: 0, fontSize: 11 }}>
              自引 {legView.self_future_weight_pct.toFixed(0)}% (LPP)
            </Tag>
          ) : null}
          {legView.observed_age_s !== null && legView.observed_age_s !== undefined ? (
            <Typography.Text type="secondary" style={{ fontSize: 11 }}>
              采样龄 {Math.round(legView.observed_age_s)}s
            </Typography.Text>
          ) : null}
        </Space>
        {rows.length > 0 ? (
          <Table
            size="small"
            pagination={false}
            rowKey={(r) => r.key}
            dataSource={rows}
            columns={[
              {
                title: "指数成分源",
                dataIndex: "source",
                key: "source",
                render: (src: string, row) => (
                  <Typography.Text
                    strong={row.zeroed}
                    type={row.zeroed ? "danger" : undefined}
                    style={{ fontSize: 12, fontFamily: "ui-monospace, monospace" }}
                  >
                    {src}
                  </Typography.Text>
                ),
              },
              {
                title: "权重",
                dataIndex: "weightPct",
                key: "weightPct",
                width: 150,
                render: (w: number | null, row) =>
                  row.zeroed ? (
                    <Tag color="error" data-testid={`guardian-zeroed-source-${row.source}`} style={{ margin: 0, fontWeight: 700 }}>
                      0%（已剔除）
                    </Tag>
                  ) : (
                    <Typography.Text strong={Boolean(w !== null && w >= 50)} style={{ fontSize: 12 }}>
                      {w !== null ? `${w.toFixed(1)}%` : "—"}
                    </Typography.Text>
                  ),
              },
            ]}
          />
        ) : (
          <Typography.Text type="secondary" style={{ fontSize: 12 }}>
            {legView.status === "exempt_spot"
              ? "现货腿不适用永续指数成分"
              : legView.status === "exempt_hl"
                ? "Hyperliquid / HIP-3 腿豁免外部成分拉取（零权重开销）"
                : "无可用成分权重明细"}
          </Typography.Text>
        )}
      </div>
    );
  };

  const renderGuardianTab = () => {
    if (dossierLoading && !dossier) {
      return (
        <div style={{ padding: "36px 0", textAlign: "center" }}>
          <Spin tip="加载持仓体检报告..." />
        </div>
      );
    }
    if (dossierError) {
      return (
        <Alert
          type="error"
          showIcon
          message="持仓体检加载失败"
          description={dossierError}
          action={
            <Button size="small" onClick={() => card.id && void loadGuardianDossier(card.id)}>
              重试
            </Button>
          }
        />
      );
    }
    if (!dossier) {
      return <Empty description="暂无该卡片的持仓体检记录" />;
    }

    const alertType =
      dossier.verdict === "EXIT_NOW" || (isAmbushGuardian && dossier.severity === "red")
        ? "error"
        : dossier.verdict === "WATCH_REDUCE"
          ? "warning"
          : dossier.verdict === "FAVORABLE_HOLD"
            ? "success"
            : "info";
    const acct = dossier.accounting;

    return (
      <Space direction="vertical" size={12} style={{ width: "100%" }} data-testid="astro-guardian-tab-panel">
        <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center", gap: 8, flexWrap: "wrap" }}>
          <Space size={6} wrap>
            <SafetyCertificateOutlined />
            <Typography.Text strong>
              {isAmbushGuardian ? "空仓埋伏防飞刀体检（纯内存只读）" : "持仓事件保镖体检（纯内存只读）"}
            </Typography.Text>
            {dossier.data_degraded ? <Tag color="default">数据降级</Tag> : null}
            {dossier.anchor_severed ? <Tag color="error">指数断锚</Tag> : null}
          </Space>
          <Button
            size="small"
            icon={<ReloadOutlined />}
            loading={dossierLoading}
            onClick={() => card.id && void loadGuardianDossier(card.id)}
          >
            刷新体检
          </Button>
        </div>

        <Alert
          type={alertType}
          showIcon
          data-testid="guardian-verdict-alert"
          message={dossier.action_headline || dossier.verdict}
          description={
            <Space direction="vertical" size={4} style={{ width: "100%" }}>
              {dossier.action_detail ? <div>{dossier.action_detail}</div> : null}
              {dossier.anchor_severed_reasons.length > 0 ? (
                <Typography.Text type="danger" style={{ fontSize: 12 }}>
                  断锚依据：{dossier.anchor_severed_reasons.join("；")}
                </Typography.Text>
              ) : null}
              {dossier.degraded_reasons.length > 0 ? (
                <Typography.Text type="secondary" style={{ fontSize: 12 }}>
                  降级说明：{dossier.degraded_reasons.join("；")}
                </Typography.Text>
              ) : null}
            </Space>
          }
        />

        {isPostCloseHygiene ? (
          <Alert
            type="success"
            showIcon
            data-testid="guardian-hygiene-banner"
            message="安全平仓已完成并归零"
            description={hygieneMessage}
          />
        ) : null}

        {isAmbushGuardian ? (
          <Descriptions size="small" bordered column={2} title="空仓埋伏防飞刀概览" data-testid="guardian-ambush-desc">
            <Descriptions.Item label="触发规则">
              <Tag color={dossier.severity === "red" ? "error" : dossier.severity === "yellow" ? "warning" : "default"}>
                {dossier.ambush_rule || dossier.primary_rule || "无硬雷"}
              </Tag>
            </Descriptions.Item>
            <Descriptions.Item label="开仓触发线">
              {formatPct(acct.real_open_spread, 2, true)}
            </Descriptions.Item>
            <Descriptions.Item label="两腿指数重叠度">
              {acct.anchor_overlap_pct !== null ? `${acct.anchor_overlap_pct.toFixed(0)}%` : "—"}
            </Descriptions.Item>
            <Descriptions.Item label="操作建议">
              系统只读监控，请手动关闭开仓或暂停卡片
            </Descriptions.Item>
          </Descriptions>
        ) : (
          <Descriptions size="small" bordered column={2} title="方向性价差与流血算账" data-testid="guardian-accounting-desc">
            <Descriptions.Item label="实清价差 / 实开均价差">
              {formatPct(acct.close_spread_now, 2, true)} / {formatPct(acct.real_open_spread, 2, true)}
            </Descriptions.Item>
            <Descriptions.Item label="逆向偏离 (adverse_dev)">
              <Typography.Text
                strong={Boolean(acct.adverse_dev_pct !== null && acct.adverse_dev_pct >= 2)}
                type={acct.adverse_dev_pct !== null && acct.adverse_dev_pct >= 2 ? "danger" : undefined}
              >
                {formatPct(acct.adverse_dev_pct, 2, true)}
              </Typography.Text>
            </Descriptions.Item>
            <Descriptions.Item label="24h 净资费 (F24)">
              <Typography.Text
                strong={Boolean(acct.f24_pct !== null && acct.f24_pct <= -0.8)}
                type={acct.f24_pct !== null && acct.f24_pct < 0 ? "danger" : acct.f24_pct !== null && acct.f24_pct > 0 ? "success" : undefined}
              >
                {formatPct(acct.f24_pct, 2, true)}
              </Typography.Text>
            </Descriptions.Item>
            <Descriptions.Item label="24h 资费流血 (USDT)">
              <Typography.Text
                strong
                type={acct.bleed_24h_usdt !== null && acct.bleed_24h_usdt < 0 ? "danger" : "success"}
              >
                {acct.bleed_24h_usdt !== null ? `${acct.bleed_24h_usdt >= 0 ? "+" : ""}${acct.bleed_24h_usdt.toFixed(1)} U/天` : "—"}
              </Typography.Text>
            </Descriptions.Item>
            <Descriptions.Item label="剩余毛利空间 / 跑道">
              {formatUsdt(acct.remaining_gross_usdt, 1)} ｜{" "}
              {acct.runway_infinite ? "无流血 (∞)" : acct.runway_h !== null ? `${acct.runway_h.toFixed(1)}h` : "—"}
            </Descriptions.Item>
            <Descriptions.Item label="两腿重叠 / 名义失衡">
              {acct.anchor_overlap_pct !== null ? `${acct.anchor_overlap_pct.toFixed(0)}%` : "—"} /{" "}
              {acct.notional_imbalance_pct !== null ? `${acct.notional_imbalance_pct.toFixed(1)}%` : "—"}
            </Descriptions.Item>
            <Descriptions.Item label="双腿盘口宽 / 推荐滑点带" span={2}>
              {acct.book_width_pct !== null ? `${acct.book_width_pct.toFixed(2)}%` : "缺失"} ｜ 推荐保护带{" "}
              <strong>{acct.recommended_slippage_buffer_pct.toFixed(2)}%</strong>（上限 {dossier.safe_close.max_buffer_pct.toFixed(1)}%）
            </Descriptions.Item>
          </Descriptions>
        )}

        <div>
          <Typography.Text strong style={{ display: "block", marginBottom: 6 }}>
            两腿指数成分权重（0% 剔除来源红亮）
          </Typography.Text>
          <Space direction="vertical" size={8} style={{ width: "100%" }}>
            {renderConstituentLeg(dossier.leg_a_constituents, "买腿 A（多头）")}
            {renderConstituentLeg(dossier.leg_b_constituents, "卖腿 B（空头）")}
          </Space>
        </div>

        <div>
          <Typography.Text strong style={{ display: "block", marginBottom: 6 }}>
            可追溯证据链（{dossier.evidences.length} 条）
          </Typography.Text>
          {dossier.evidences.length === 0 ? (
            <Typography.Text type="secondary" style={{ fontSize: 12 }}>
              当前无异常或事件证据命中
            </Typography.Text>
          ) : (
            <Space direction="vertical" size={6} style={{ width: "100%" }} data-testid="guardian-evidence-list">
              {dossier.evidences.map((ev, idx) => {
                const sev = evidenceSeverityTag(ev.severity);
                const href = safeExternalUrl(ev.url);
                return (
                  <div
                    key={`${ev.rule_code}-${idx}`}
                    style={{
                      padding: "8px 10px",
                      borderRadius: token.borderRadius,
                      border: `1px solid ${token.colorBorderSecondary}`,
                      background: token.colorFillQuaternary,
                    }}
                  >
                    <Space size={6} wrap style={{ marginBottom: 2 }}>
                      <Tag color={sev.color} style={{ margin: 0, fontSize: 11 }}>
                        {sev.text}
                      </Tag>
                      <Tag style={{ margin: 0, fontSize: 11, fontFamily: "ui-monospace, monospace" }}>
                        {ev.rule_code}
                      </Tag>
                      <Typography.Text strong style={{ fontSize: 12.5 }}>
                        {ev.title}
                      </Typography.Text>
                      {ev.hit_scope ? <Tag style={{ margin: 0, fontSize: 10.5 }}>{ev.hit_scope}</Tag> : null}
                      {ev.match_quality ? <Tag style={{ margin: 0, fontSize: 10.5 }}>{ev.match_quality}</Tag> : null}
                    </Space>
                    <div style={{ fontSize: 12, color: token.colorTextSecondary, marginTop: 2 }}>{ev.detail}</div>
                    <Space size={10} wrap style={{ marginTop: 4, fontSize: 11 }}>
                      <Typography.Text type="secondary">来源：{ev.source}</Typography.Text>
                      {ev.venue ? <Typography.Text type="secondary">所：{ev.venue}</Typography.Text> : null}
                      {ev.event_time ? (
                        <Typography.Text type="secondary">
                          生效：{new Date(ev.event_time).toLocaleString()}
                        </Typography.Text>
                      ) : null}
                      {ev.observed_at ? (
                        <Typography.Text type="secondary">
                          观测：{new Date(ev.observed_at).toLocaleString()}
                        </Typography.Text>
                      ) : null}
                      {href ? (
                        <a href={href} target="_blank" rel="noopener noreferrer">
                          查看原始公告 ↗
                        </a>
                      ) : null}
                    </Space>
                  </div>
                );
              })}
            </Space>
          )}
        </div>

        <div>
          <Typography.Text strong style={{ display: "block", marginBottom: 6 }}>
            数据源健康条（* 为 Fail-Closed 关键源）
          </Typography.Text>
          <Space size={6} wrap data-testid="guardian-source-health-strip">
            {dossier.source_health.map((sh, idx) => (
              <Tooltip key={`${sh.source}-${idx}`} title={sh.detail || `${sh.source}: ${sh.status}`}>
                <Tag color={sourceHealthColor(sh.status)} style={{ margin: 0, fontSize: 11 }}>
                  {sh.critical ? "*" : ""}
                  {sh.source}: {sh.status}
                  {sh.age_s !== null ? ` (${Math.round(sh.age_s)}s)` : ""}
                </Tag>
              </Tooltip>
            ))}
          </Space>
        </div>
      </Space>
    );
  };

  const drawerFooter =
    !isAmbushGuardian && (onSafeClose || onHygienePause) ? (
      <div
        data-testid="astro-drawer-guardian-footer"
        style={{
          display: "flex",
          alignItems: "center",
          justifyContent: "space-between",
          gap: 12,
          flexWrap: "wrap",
        }}
      >
        {isPostCloseHygiene && onHygienePause ? (
          <>
            <Typography.Text type="success" style={{ fontSize: 12 }}>
              ✅ 平仓已归零，可一键停卡保持账面卫生
            </Typography.Text>
            <Button
              type="primary"
              icon={<PauseCircleOutlined />}
              data-testid="astro-hygiene-pause-btn"
              loading={hygienePauseBusy}
              disabled={externalBusy || Boolean(writeDisabledReason) || !switchStatus?.effective}
              onClick={() => onHygienePause(card)}
            >
              一键停卡
            </Button>
          </>
        ) : (
          <>
            <Typography.Text type="secondary" style={{ fontSize: 12 }}>
              {safeCloseBlockReason
                ? `一键安全平仓暂不可用：${safeCloseBlockReason}`
                : "仅清仓模式 · 单次原子写 5 项（禁开 + openPosition=Infinity + 滑点保护带）"}
            </Typography.Text>
            <Tooltip title={safeCloseBlockReason || "打开一键安全平仓预览弹窗（不立即写入）"}>
              <span className="astro-icon-btn-wrap">
                <Button
                  type="primary"
                  danger
                  icon={<SafetyCertificateOutlined />}
                  data-testid="astro-safe-close-btn"
                  loading={safeCloseBusy}
                  disabled={Boolean(safeCloseBlockReason) || safeCloseBusy || externalBusy || !onSafeClose}
                  onClick={() => onSafeClose?.(card)}
                >
                  一键安全平仓
                </Button>
              </span>
            </Tooltip>
          </>
        )}
      </div>
    ) : undefined;

  return (
    <Drawer
      open={open}
      onClose={onClose}
      width={720}
      footer={drawerFooter}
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
          {spreadUrl ? (
            <Button
              size="small"
              icon={<LineChartOutlined />}
              data-testid="astro-drawer-open-spread"
              style={{ borderColor: "rgba(16, 185, 129, 0.48)", color: "#059669" }}
              onClick={() => {
                onClose();
                window.history.pushState({}, "", spreadUrl);
                window.dispatchEvent(new Event("taoli1:navigate"));
              }}
            >
              价差图
            </Button>
          ) : null}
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

        <Tabs
          activeKey={activeTab}
          onChange={(k) => setActiveTab(k as "overview" | "guardian")}
          items={[
            {
              key: "overview",
              label: "卡片详情与审计",
              children: (
                <Space direction="vertical" size={12} style={{ width: "100%" }}>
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
            <Space size={4} wrap>
              <span>{card.open_auto ? formatPct(card.open_condition_pct) : "不自动"} / {formatPct(card.open_spread_now)}</span>
              {card.has_step_open ? <Tag color="blue" style={{ margin: 0, fontSize: 10 }}>梯</Tag> : null}
            </Space>
          </Descriptions.Item>
          <Descriptions.Item label="清仓条件 / 实清">
            <Space size={4} wrap>
              <span>{card.close_auto ? formatPct(card.close_condition_pct) : "不自动"} / {formatPct(card.close_spread_now)}</span>
              {card.has_step_close ? <Tag color="blue" style={{ margin: 0, fontSize: 10 }}>梯</Tag> : null}
            </Space>
          </Descriptions.Item>
          {card.has_step_open || card.has_step_close ? (
            <Descriptions.Item label="梯度开清档位表" span={2}>
              <Space direction="vertical" size={8} style={{ width: "100%" }} data-testid="astro-drawer-step-tiers">
                {card.has_step_open && (card.step_open_tiers?.length ?? 0) > 0 ? (
                  <div>
                    <Typography.Text strong style={{ fontSize: 12 }}>
                      开仓梯度（stepOpen）{card.step_open_capped ? " · 已满梯" : ""}
                    </Typography.Text>
                    <Table
                      size="small"
                      pagination={false}
                      style={{ marginTop: 4 }}
                      rowKey={(r, i) => `open-${i}-${r.limit_usdt}`}
                      dataSource={card.step_open_tiers}
                      columns={[
                        { title: "档位", key: "idx", width: 56, render: (_, __, i) => `第${i + 1}档` },
                        {
                          title: "阈值 (%)",
                          dataIndex: "pct",
                          key: "pct",
                          render: (pct: number | null) => (pct !== null && Number.isFinite(pct) ? `${pct.toFixed(2)}%` : "不自动"),
                        },
                        {
                          title: "原始值",
                          dataIndex: "position_raw",
                          key: "raw",
                          render: (v: string) => <span style={{ fontFamily: "ui-monospace, monospace" }}>{v}</span>,
                        },
                        {
                          title: "限额 (U)",
                          dataIndex: "limit_usdt",
                          key: "limit",
                          render: (v: number) => `${formatAstroAmount(v)} U`,
                        },
                        {
                          title: "状态",
                          dataIndex: "is_active",
                          key: "active",
                          width: 90,
                          render: (a: boolean) => (a ? <Tag color="blue" style={{ margin: 0 }}>当前生效</Tag> : null),
                        },
                      ]}
                    />
                  </div>
                ) : null}
                {card.has_step_close && (card.step_close_tiers?.length ?? 0) > 0 ? (
                  <div>
                    <Typography.Text strong style={{ fontSize: 12 }}>
                      清仓梯度（stepClose）
                    </Typography.Text>
                    <Table
                      size="small"
                      pagination={false}
                      style={{ marginTop: 4 }}
                      rowKey={(r, i) => `close-${i}-${r.limit_usdt}`}
                      dataSource={card.step_close_tiers}
                      columns={[
                        { title: "档位", key: "idx", width: 56, render: (_, __, i) => `第${i + 1}档` },
                        {
                          title: "阈值 (%)",
                          dataIndex: "pct",
                          key: "pct",
                          render: (pct: number | null) => (pct !== null && Number.isFinite(pct) ? `${pct.toFixed(2)}%` : "不自动"),
                        },
                        {
                          title: "原始值",
                          dataIndex: "position_raw",
                          key: "raw",
                          render: (v: string) => <span style={{ fontFamily: "ui-monospace, monospace" }}>{v}</span>,
                        },
                        {
                          title: "限额 (U)",
                          dataIndex: "limit_usdt",
                          key: "limit",
                          render: (v: number) => `${formatAstroAmount(v)} U`,
                        },
                        {
                          title: "状态",
                          dataIndex: "is_active",
                          key: "active",
                          width: 90,
                          render: (a: boolean) => (a ? <Tag color="green" style={{ margin: 0 }}>当前生效</Tag> : null),
                        },
                      ]}
                    />
                  </div>
                ) : null}
              </Space>
            </Descriptions.Item>
          ) : null}
          {card.ratio_mode ? (
            <Descriptions.Item label="比值换算链" span={2}>
              基准 regressionValue={card.regression_value ?? "—"} ｜ 倍率 rateMultiply={card.rate_multiply ?? "1"} ｜
              有效缩放 scale={card.effective_ratio_scale ?? "—"} ｜ 原始开/清={card.raw_open_position ?? "—"} /{" "}
              {card.raw_close_position ?? "—"}
            </Descriptions.Item>
          ) : null}
          <Descriptions.Item label="总仓位上限 (U)">
            <Space size={4} wrap>
              <span>
                {card.has_step_open && card.step_open_limit_usdt != null
                  ? `${formatAstroAmount(card.step_open_limit_usdt)} / ${formatAstroAmount(card.max_trade_usdt)} U`
                  : formatUsdt(card.max_trade_usdt, 0)}
              </span>
              {card.has_step_open ? <Tag color="blue" style={{ margin: 0, fontSize: 10 }}>梯</Tag> : null}
            </Space>
          </Descriptions.Item>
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
                    {resolveLiqNote(card.risk)}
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
                {resolveAdlProxyNote(card.risk)}
              </Typography.Text>
            </Space>
          </Descriptions.Item>
          {card.open_gate ? (
            <Descriptions.Item label="开仓门禁与 CrossEx 实盘体检" span={2}>
              {(() => {
                const og = card.open_gate;
                const stateColor =
                  og.overall_state === "blocked"
                    ? "error"
                    : og.overall_state === "warning"
                      ? "warning"
                      : og.overall_state === "ok"
                        ? "success"
                        : "default";
                const stateText =
                  og.overall_state === "blocked"
                    ? "存在阻断"
                    : og.overall_state === "warning"
                      ? "存在预警"
                      : og.overall_state === "ok"
                        ? "正常"
                        : "待巡检";
                const levSrcZh: Record<string, string> = {
                  explicit: "实盘已设",
                  position: "持仓生效",
                  default: "平台默认",
                  unknown: "未核实",
                };
                const renderLegLine = (lg: WebAstroCardLegGate | null) => {
                  if (!lg) return null;
                  return (
                    <div key={lg.leg} style={{ fontSize: 12, lineHeight: 1.6 }}>
                      <strong>
                        {lg.leg}腿 ({lg.route_exchange})
                      </strong>
                      ：开仓 {lg.open_state}
                      {lg.open_headroom_pct !== null ? `（限价余量 ${lg.open_headroom_pct.toFixed(2)}%）` : ""}
                      {" · "}平仓 {lg.close_state}
                      {lg.close_headroom_pct !== null ? `（余量 ${lg.close_headroom_pct.toFixed(2)}%）` : ""}
                      {lg.oi_ratio_pct !== null ? ` · OI ${lg.oi_ratio_pct.toFixed(1)}%` : ""}
                      {lg.native_max_leverage !== null ? ` · 底层上限 ${lg.native_max_leverage}x` : ""}
                      {lg.is_gc ? (
                        <div>
                          <Typography.Text type="secondary" style={{ fontSize: 11.5 }}>
                            CrossEx {lg.gc_symbol ?? lg.gc_lookup_status}
                            {lg.gc_state ? ` [${lg.gc_state}]` : ""}
                            {lg.gc_support_cross === false ? " · 不支持全仓" : ""}
                            {lg.gc_effective_leverage_max !== null
                              ? ` · 档位上限 ${lg.gc_effective_leverage_max}x(T${lg.gc_effective_tier ?? 1})`
                              : ""}
                            {lg.gc_effective_mmr_pct !== null ? ` · MMR ${lg.gc_effective_mmr_pct.toFixed(1)}%` : ""}
                            {lg.gc_max_risk_limit_usdt !== null ? ` · 限额 ${lg.gc_max_risk_limit_usdt.toFixed(0)}U` : ""}
                            {lg.gc_account_leverage !== null
                              ? ` · 实盘杠杆 ${lg.gc_account_leverage}x(${levSrcZh[lg.gc_account_leverage_source] ?? lg.gc_account_leverage_source})`
                              : ""}
                            {lg.gc_margin_mode ? ` · 模式 ${lg.gc_margin_mode}` : ""}
                            {lg.gc_position_notional_usdt !== null
                              ? ` · 实盘持仓 ${lg.gc_position_notional_usdt.toFixed(1)}U`
                              : ""}
                          </Typography.Text>
                        </div>
                      ) : null}
                    </div>
                  );
                };
                return (
                  <Space direction="vertical" size={6} style={{ width: "100%" }} data-testid="astro-drawer-open-gate">
                    <Space size={6} wrap>
                      <Tag color={stateColor} style={{ margin: 0 }}>
                        {stateText}
                      </Tag>
                      <Typography.Text style={{ fontSize: 12 }}>{og.summary}</Typography.Text>
                    </Space>
                    {og.issues.length > 0 ? (
                      <Space direction="vertical" size={2} style={{ width: "100%" }}>
                        {og.issues.map((iss, idx) => (
                          <div key={idx} style={{ fontSize: 12 }}>
                            <Tag color={iss.severity === "blocked" ? "error" : "warning"} style={{ marginRight: 6 }}>
                              {iss.severity === "blocked" ? "P0" : "P1"}
                            </Tag>
                            <span>{iss.detail}</span>
                          </div>
                        ))}
                      </Space>
                    ) : null}
                    {og.action_hint ? (
                      <Typography.Text type="warning" style={{ fontSize: 12 }}>
                        行动指引：{og.action_hint}
                      </Typography.Text>
                    ) : null}
                    {renderLegLine(og.leg_a)}
                    {renderLegLine(og.leg_b)}
                  </Space>
                );
              })()}
            </Descriptions.Item>
          ) : null}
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
              ),
            },
            {
              key: "guardian",
              label: (
                <Space size={4} data-testid="astro-drawer-guardian-tab-label">
                  <span>{isAmbushGuardian ? "防飞刀体检" : "持仓体检"}</span>
                  {card.guardian && card.guardian.verdict !== "NEUTRAL_HOLD" ? (
                    <Tag
                      color={
                        card.guardian.watch_role === "ambush_open"
                          ? card.guardian.severity === "red"
                            ? "error"
                            : "warning"
                          : card.guardian.post_close_hygiene || card.guardian.verdict === "FAVORABLE_HOLD"
                            ? "success"
                            : card.guardian.verdict === "EXIT_NOW"
                              ? "error"
                              : card.guardian.verdict === "WATCH_REDUCE"
                                ? "warning"
                                : "default"
                      }
                      style={{ margin: 0, fontSize: 10, lineHeight: "16px", paddingInline: 4 }}
                    >
                      {card.guardian.watch_role === "ambush_open"
                        ? card.guardian.severity === "red"
                          ? "🚨"
                          : "⚠️"
                        : card.guardian.post_close_hygiene
                          ? "已平清"
                          : card.guardian.verdict === "EXIT_NOW"
                            ? "🔴"
                            : card.guardian.verdict === "WATCH_REDUCE"
                              ? "🟡"
                              : card.guardian.verdict === "FAVORABLE_HOLD"
                                ? "🟢"
                                : "⚪"}
                    </Tag>
                  ) : null}
                </Space>
              ),
              children: renderGuardianTab(),
            },
          ]}
        />
      </Space>
    </Drawer>
  );
}
