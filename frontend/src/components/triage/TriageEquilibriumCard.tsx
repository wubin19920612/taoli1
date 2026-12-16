import {
  SwapOutlined,
  ThunderboltOutlined,
  WarningOutlined
} from "@ant-design/icons";
import { Alert, Button, Card, Collapse, Segmented, Space, Table, Tag, Tooltip, Typography } from "antd";
import type { ColumnsType } from "antd/es/table";
import { useMemo } from "react";
import type {
  TriageEquilibriumAnalysis,
  TriageEquilibriumLegFunding,
  TriageEquilibriumPeerRow,
  TriageEquilibriumPreset,
  TriageEquilibriumReverseTarget,
  TriageEquilibriumTimelineEvent
} from "../../api/triage";

interface TriageEquilibriumCardProps {
  analysis: TriageEquilibriumAnalysis | null | undefined;
  targetRr: number;
  loading?: boolean;
  onChangeTargetRr: (rr: number) => void;
  onApplyPreset: (preset: TriageEquilibriumPreset) => void;
  onSwitchRoute: (target: TriageEquilibriumReverseTarget) => void;
}

function fmtPct(v: number | null | undefined, digits = 2): string {
  if (typeof v !== "number" || !Number.isFinite(v)) return "—";
  return `${v >= 0 ? "+" : ""}${v.toFixed(digits)}%`;
}

function fmtRr(rr: number | null | undefined, reward: number | null | undefined): string {
  if (typeof reward === "number" && Number.isFinite(reward) && reward <= 0) {
    return "负期望";
  }
  if (typeof rr !== "number" || !Number.isFinite(rr)) return "—";
  return `${rr.toFixed(2)}x`;
}

function actionZoneMeta(zone?: string): { text: string; color: string } {
  if (zone === "ENTER_NOW") return { text: "已达平衡区 · 可进场", color: "green" };
  if (zone === "WAIT_FOR_EQUILIBRIUM") return { text: "等待走阔挂单", color: "orange" };
  return { text: "不划算 / 暂放弃", color: "red" };
}

function directionMeta(verdict?: string): { text: string; color: string } {
  if (verdict === "REVERSE_BETTER") return { text: "反手吃资费更优", color: "purple" };
  if (verdict === "BOTH_VIABLE") return { text: "双向均有机会", color: "blue" };
  if (verdict === "CURRENT_BETTER") return { text: "当前方向占优", color: "green" };
  return { text: "双向暂不划算", color: "default" };
}

function renderLegFundingLine(label: string, leg?: TriageEquilibriumLegFunding) {
  if (!leg) return null;
  const premText =
    typeof leg.premium_index_pct === "number" && Number.isFinite(leg.premium_index_pct)
      ? `${leg.premium_index_pct >= 0 ? "+" : ""}${leg.premium_index_pct.toFixed(2)}%`
      : "—";
  const capText =
    typeof leg.cap_pct === "number" && Number.isFinite(leg.cap_pct)
      ? `±${leg.cap_pct.toFixed(2)}%${leg.cap_source === "assumed" ? "(估)" : ""}`
      : "—";
  const etaText =
    typeof leg.minutes_to_settlement === "number" && Number.isFinite(leg.minutes_to_settlement)
      ? `${Math.round(leg.minutes_to_settlement)}m`
      : "—";
  return (
    <div className="triage-eq-leg-row">
      <Space size={6} wrap>
        <Tag color={leg.side === "long" ? "green" : "volcano"}>{label} · {leg.exchange}</Tag>
        <span className="triage-mono">周期 <strong>{leg.interval_hours ?? "—"}h</strong>（距结 {etaText}）</span>
        <span className="triage-mono">溢价 <strong>{premText}</strong></span>
        <span className="triage-mono">上限 <strong>{capText}</strong></span>
        <span className="triage-mono">
          表面 {fmtPct(leg.reported_rate_pct, 3)} → 终值{" "}
          <strong style={{ color: leg.twap_ramping_warning ? "#ef4444" : undefined }}>
            {fmtPct(leg.projected_current_rate_pct, 3)}
          </strong>
        </span>
        {leg.current_locked ? <Tag color="blue">当期锁死</Tag> : null}
        {leg.twap_ramping_warning ? <Tag color="red">周期初爬升预警</Tag> : null}
        {leg.offhours_half_premium ? <Tag color="purple">休市半溢价</Tag> : null}
      </Space>
    </div>
  );
}

export function TriageEquilibriumCard({
  analysis,
  targetRr,
  loading = false,
  onChangeTargetRr,
  onApplyPreset,
  onSwitchRoute
}: TriageEquilibriumCardProps) {
  const peerColumns = useMemo<ColumnsType<TriageEquilibriumPeerRow>>(
    () => [
      {
        title: "路线（买→卖）",
        key: "route",
        render: (_, r) => (
          <Space size={4}>
            <strong className="triage-mono">
              {r.buy_exchange}→{r.sell_exchange}
            </strong>
            {r.is_current ? <Tag color="blue">当前</Tag> : null}
            {r.twap_ramping_warning ? (
              <Tooltip title="该路线空/多腿处于周期初爬升态，终值资费将显著高于表面实时费率">
                <Tag color="red">爬升</Tag>
              </Tooltip>
            ) : null}
          </Space>
        )
      },
      {
        title: "实时价差",
        dataIndex: "live_open_pct",
        align: "right",
        render: (v: number) => <span className="triage-mono">{fmtPct(v)}</span>
      },
      {
        title: "1h / 对齐终值资费",
        key: "funding",
        align: "right",
        render: (_, r) => (
          <span className="triage-mono">
            {fmtPct(r.next_1h_funding_pct)} / {fmtPct(r.aligned_funding_pct)} ({r.aligned_hours}h)
          </span>
        )
      },
      {
        title: "保本线 BE",
        dataIndex: "breakeven_pct",
        align: "right",
        render: (v: number) => <span className="triage-mono">{fmtPct(v)}</span>
      },
      {
        title: "推荐开仓 S*",
        dataIndex: "recommended_open_pct",
        align: "right",
        render: (v: number) => <strong className="triage-mono">{fmtPct(v)}</strong>
      },
      {
        title: "当前 R:R",
        key: "rr",
        align: "right",
        render: (_, r) => {
          const negative = r.live_open_pct <= r.breakeven_pct;
          return (
            <Tag color={negative ? "red" : (r.current_rr ?? 0) >= targetRr ? "green" : "orange"}>
              {negative ? "负期望" : r.current_rr !== null ? `${r.current_rr.toFixed(2)}x` : "—"}
            </Tag>
          );
        }
      },
      {
        title: "操作",
        key: "op",
        align: "right",
        render: (_, r) =>
          r.is_current ? (
            <Typography.Text type="secondary" style={{ fontSize: 12 }}>当前路线</Typography.Text>
          ) : (
            <Button
              size="small"
              type="link"
              onClick={() =>
                onSwitchRoute({
                  symbol: r.symbol,
                  pair_type: "FR",
                  buy_exchange: r.buy_exchange,
                  buy_market_type: r.buy_market_type,
                  buy_raw_symbol: r.buy_raw_symbol,
                  buy_hl_dex: r.buy_hl_dex,
                  sell_exchange: r.sell_exchange,
                  sell_market_type: r.sell_market_type,
                  sell_raw_symbol: r.sell_raw_symbol,
                  sell_hl_dex: r.sell_hl_dex,
                  strategy_type: "SPREAD_REVERSION"
                })
              }
            >
              研判
            </Button>
          )
      }
    ],
    [onSwitchRoute, targetRr]
  );

  const timelineColumns = useMemo<ColumnsType<TriageEquilibriumTimelineEvent>>(
    () => [
      {
        title: "距今",
        dataIndex: "offset_minutes",
        render: (v: number) => <span className="triage-mono">+{Math.round(v)}m</span>
      },
      {
        title: "多腿结算",
        key: "buy",
        render: (_, ev) => (ev.buy_leg_settled ? fmtPct(ev.buy_leg_cf_pct, 3) : "—")
      },
      {
        title: "空腿结算",
        key: "sell",
        render: (_, ev) => (ev.sell_leg_settled ? fmtPct(ev.sell_leg_cf_pct, 3) : "—")
      },
      {
        title: "本次净额",
        dataIndex: "net_cf_pct",
        align: "right",
        render: (v: number) => (
          <span className="triage-mono" style={{ color: v >= 0 ? "#10b981" : "#ef4444" }}>
            {fmtPct(v, 3)}
          </span>
        )
      },
      {
        title: "累计净资费",
        dataIndex: "cumulative_net_cf_pct",
        align: "right",
        render: (v: number) => (
          <strong className="triage-mono" style={{ color: v >= 0 ? "#10b981" : "#ef4444" }}>
            {fmtPct(v, 3)}
          </strong>
        )
      }
    ],
    []
  );

  if (!analysis || analysis.status === "unavailable") {
    return (
      <Card className="triage-block-card" size="small" title="高盈亏比平衡点与终值资费博弈">
        <Typography.Text type="secondary">
          {analysis?.error || "当前路线缺少双腿行情快照，暂未生成平衡点评估"}
        </Typography.Text>
      </Card>
    );
  }

  if (analysis.error && analysis.recommended_open_pct === undefined) {
    return (
      <Card className="triage-block-card" size="small" title="高盈亏比平衡点与终值资费博弈">
        <Alert type="warning" showIcon message={analysis.error} />
      </Card>
    );
  }

  const zone = actionZoneMeta(analysis.action_zone);
  const dir = directionMeta(analysis.direction_verdict);
  const ramping = Boolean(
    analysis.buy_leg_funding?.twap_ramping_warning || analysis.sell_leg_funding?.twap_ramping_warning
  );
  const rev = analysis.reverse_evaluation;
  const presets = analysis.presets ?? [];
  const allowedRr = analysis.allowed_target_rr?.length ? analysis.allowed_target_rr : [1.5, 2.0, 2.5, 3.0];

  return (
    <Card
      className="triage-block-card triage-equilibrium-card"
      size="small"
      title={
        <Space size={8} wrap>
          <span>高盈亏比平衡点与终值资费博弈</span>
          <Tag color={zone.color}>{zone.text}</Tag>
          <Tag color={dir.color}>{dir.text}</Tag>
          {analysis.history_reliable === false ? (
            <Tag color="orange">
              {analysis.history_confidence === "censored" ? "样本左截断 · 只读参考" : "历史覆盖不足 · 只读参考"}
            </Tag>
          ) : null}
        </Space>
      }
      extra={
        <Space size={8} wrap>
          <Typography.Text type="secondary" style={{ fontSize: 12 }}>目标 R:R</Typography.Text>
          <Segmented
            size="small"
            disabled={loading}
            value={targetRr}
            onChange={(v) => onChangeTargetRr(Number(v))}
            options={allowedRr.map((r) => ({ label: `${r.toFixed(1)}x`, value: r }))}
          />
        </Space>
      }
    >
      <Space direction="vertical" size={10} style={{ width: "100%" }}>
        {ramping ? (
          <Alert
            type="error"
            showIcon
            icon={<WarningOutlined />}
            message="谨防周期初表面费率误导：溢价指数偏深，按本周期终值推算净资费将大幅偏离当前表面费率"
          />
        ) : null}

        {analysis.direction_verdict === "REVERSE_BETTER" && rev?.reverse_target_query ? (
          <Alert
            type="info"
            showIcon
            icon={<SwapOutlined />}
            message={
              <Space wrap size={8}>
                <span>
                  <strong>反手吃资费性价比更高</strong>（{rev.label}：预计持仓 {rev.hold_minutes?.toFixed(0) ?? "—"}m 净资费{" "}
                  {fmtPct(rev.projected_funding_cf_pct)}，净期望 {fmtPct(rev.reward_pct)}，R:R{" "}
                  {fmtRr(rev.rr_ratio, rev.reward_pct)}）
                </span>
                <Button
                  size="small"
                  type="primary"
                  icon={<SwapOutlined />}
                  onClick={() => onSwitchRoute(rev.reverse_target_query!)}
                >
                  切换研判反手方向
                </Button>
              </Space>
            }
          />
        ) : null}

        {/* 核心四指标条 */}
        <div className="triage-eq-kpi-grid">
          <div className="triage-eq-kpi-box">
            <span className="triage-eq-kpi-label">现价差 & 实时 R:R</span>
            <strong className="triage-mono triage-eq-kpi-val">
              {fmtPct(analysis.live_open_spread_pct)}{" "}
              <Tag
                color={
                  (analysis.current_reward_pct ?? -1) <= 0
                    ? "red"
                    : (analysis.current_rr ?? 0) >= targetRr
                      ? "green"
                      : "orange"
                }
              >
                {fmtRr(analysis.current_rr, analysis.current_reward_pct)}
              </Tag>
            </strong>
            <span className="triage-eq-kpi-sub">
              现净预期 {fmtPct(analysis.current_reward_pct)} / 风险 {fmtPct(analysis.current_risk_pct)}
            </span>
          </div>

          <div className="triage-eq-kpi-box">
            <span className="triage-eq-kpi-label">终值保本底线 (BE)</span>
            <strong className="triage-mono triage-eq-kpi-val">{fmtPct(analysis.breakeven_open_pct)}</strong>
            <span className="triage-eq-kpi-sub">
              含 {analysis.expected_hold_minutes?.toFixed(0) ?? "—"}m 资费 {fmtPct(analysis.cost_breakdown?.expected_funding_cost_pct)} + 滑费{" "}
              {fmtPct(analysis.cost_breakdown?.total_trade_cost_pct)}
            </span>
          </div>

          <div className="triage-eq-kpi-box triage-eq-kpi-highlight">
            <span className="triage-eq-kpi-label">推荐平衡开仓位 S*</span>
            <strong className="triage-mono triage-eq-kpi-val">{fmtPct(analysis.recommended_open_pct)}</strong>
            <span className="triage-eq-kpi-sub">
              目标 {fmtRr(analysis.recommended_rr, analysis.recommended_reward_pct)}
              {typeof analysis.historical_exceed_ratio_pct === "number"
                ? ` · 24h 历史触达 ${analysis.historical_exceed_ratio_pct.toFixed(1)}%`
                : ""}
            </span>
          </div>

          <div className="triage-eq-kpi-box">
            <span className="triage-eq-kpi-label">同源预期清仓位 S_exit*</span>
            <strong className="triage-mono triage-eq-kpi-val">{fmtPct(analysis.expected_exit_pct)}</strong>
            <span className="triage-eq-kpi-sub">
              回归锚 {fmtPct(analysis.reversion_anchor_open_pct)} + 平仓宽 {fmtPct(analysis.exit_book_width_pct)}
            </span>
          </div>
        </div>

        {/* 三档策略预设与一键带入 */}
        {presets.length > 0 ? (
          <div className="triage-eq-presets-grid">
            {presets.map((preset) => (
              <div key={preset.key} className="triage-eq-preset-item">
                <div className="triage-eq-preset-head">
                  <Space size={4}>
                    <strong>{preset.label}</strong>
                    {preset.requires_manual_close_ack ? <Tag color="orange">需手动强平</Tag> : null}
                  </Space>
                  <Tag color={preset.expected_reward_pct <= 0 ? "red" : preset.allow_one_click ? "green" : "default"}>
                    {fmtRr(preset.rr_ratio, preset.expected_reward_pct)}
                  </Tag>
                </div>
                <div className="triage-eq-preset-nums triage-mono">
                  <span>开 <strong>{fmtPct(preset.open_spread_pct)}</strong></span>
                  <span>
                    清 <strong>{fmtPct(preset.close_spread_pct)}</strong>
                    {preset.disable_close ? (
                      <Tag color="orange" style={{ marginLeft: 4 }}>
                        已禁清（占位值）
                      </Tag>
                    ) : null}
                  </span>
                  <span>BE {fmtPct(preset.breakeven_open_pct)}</span>
                  <span>跨结BE {fmtPct(preset.cross_settlement_breakeven_pct)}</span>
                </div>
                <Typography.Text type="secondary" style={{ fontSize: 11 }}>
                  {preset.note}
                </Typography.Text>
                <div>
                  <Tooltip title={!preset.allow_one_click ? (preset.disabled_reason || "当前降级只读，不可一键带入") : undefined}>
                    <Button
                      size="small"
                      type={preset.key === "BALANCED" && preset.allow_one_click ? "primary" : "default"}
                      icon={<ThunderboltOutlined />}
                      disabled={!preset.allow_one_click}
                      onClick={() => onApplyPreset(preset)}
                    >
                      {preset.allow_one_click ? "带入建暂停卡" : "仅只读参考"}
                    </Button>
                  </Tooltip>
                </div>
              </div>
            ))}
          </div>
        ) : null}

        {analysis.warnings && analysis.warnings.length > 0 ? (
          <Alert
            type="warning"
            showIcon
            message={analysis.warnings.join("；")}
          />
        ) : null}

        {(() => {
          const linkedNotes = (analysis.rationale ?? []).filter((r) => r.includes("联动"));
          return linkedNotes.length > 0 ? (
            <Alert
              type="info"
              showIcon
              message={linkedNotes.join("；")}
            />
          ) : null;
        })()}

        {/* 可折叠明细：终值资费时间轴 + 反手评估 + 同币多所横向 PK */}
        <Collapse
          size="small"
          items={[
            {
              key: "funding_timeline",
              label: `终值资费时间轴与 4 档持仓窗口（对齐周期 ${analysis.horizon_summaries?.length ? analysis.horizon_summaries[analysis.horizon_summaries.length - 1].label : "—"}）`,
              children: (
                <Space direction="vertical" size={8} style={{ width: "100%" }}>
                  {renderLegFundingLine("多腿", analysis.buy_leg_funding)}
                  {renderLegFundingLine("空腿", analysis.sell_leg_funding)}
                  {analysis.horizon_summaries && analysis.horizon_summaries.length > 0 ? (
                    <div className="triage-eq-horizons">
                      {analysis.horizon_summaries.map((h) => (
                        <Tag key={h.key} color={h.net_funding_cf_pct < -0.2 ? "red" : h.net_funding_cf_pct > 0.2 ? "green" : "default"}>
                          {h.label}：资费 {fmtPct(h.net_funding_cf_pct)} · BE {fmtPct(h.breakeven_open_pct)}
                        </Tag>
                      ))}
                    </div>
                  ) : null}
                  {analysis.funding_timeline && analysis.funding_timeline.length > 0 ? (
                    <Table
                      size="small"
                      pagination={false}
                      rowKey="at_ms"
                      columns={timelineColumns}
                      dataSource={analysis.funding_timeline}
                      scroll={{ y: 180 }}
                    />
                  ) : null}
                </Space>
              )
            },
            ...(rev
              ? [
                  {
                    key: "reverse",
                    label: `反手方向博弈（${rev.label} · ${fmtRr(rev.rr_ratio, rev.reward_pct)}）`,
                    children: (
                      <Space direction="vertical" size={6} style={{ width: "100%" }}>
                        <div className="triage-block-kpis triage-mono">
                          <span>反手现价差 <strong>{fmtPct(rev.live_reverse_open_pct)}</strong></span>
                          <span>预计资费收入 <strong>{fmtPct(rev.projected_funding_cf_pct)}</strong></span>
                          <span>净期望 / 风险 <strong>{fmtPct(rev.reward_pct)} / {fmtPct(rev.risk_pct)}</strong></span>
                          <span>反手 R:R <strong>{fmtRr(rev.rr_ratio, rev.reward_pct)}</strong></span>
                        </div>
                        {rev.warnings?.length ? (
                          <Alert type="warning" showIcon message={rev.warnings.join("；")} />
                        ) : null}
                        {rev.reverse_target_query ? (
                          <Button
                            size="small"
                            icon={<SwapOutlined />}
                            onClick={() => onSwitchRoute(rev.reverse_target_query!)}
                          >
                            切换到反手路线深度研判
                          </Button>
                        ) : null}
                      </Space>
                    )
                  }
                ]
              : []),
            ...(analysis.peer_comparison && analysis.peer_comparison.length > 0
              ? [
                  {
                    key: "peer_pk",
                    label: `同币多所横向 PK 对比（共 ${analysis.peer_comparison.length} 条合法活跃路线）`,
                    children: (
                      <Table
                        size="small"
                        pagination={false}
                        rowKey={(r) => `${r.buy_exchange}-${r.sell_exchange}-${r.buy_raw_symbol ?? ""}-${r.sell_raw_symbol ?? ""}`}
                        columns={peerColumns}
                        dataSource={analysis.peer_comparison}
                        scroll={{ x: 640 }}
                      />
                    )
                  }
                ]
              : [])
          ]}
        />
      </Space>
    </Card>
  );
}
