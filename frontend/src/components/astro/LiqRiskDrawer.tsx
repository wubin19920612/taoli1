import { BellOutlined, ReloadOutlined, SafetyCertificateOutlined } from "@ant-design/icons";
import { Alert, Button, Divider, Drawer, Empty, Space, Switch, Table, Tag, Tooltip, Typography, message } from "antd";
import type { ColumnsType } from "antd/es/table";
import { useState } from "react";

import {
  updateLiqRiskConfig,
  type AccountMarginView,
  type LiqRiskOverviewResponse,
  type LiqRiskSeverity,
  type SpotExitLimitRiskView,
  type VenuePositionRiskView,
} from "../../api/liqRisk";
import { formatCompactNum, formatUsdt } from "./AstroCardFormatters";

interface LiqRiskDrawerProps {
  open: boolean;
  overview: LiqRiskOverviewResponse | null;
  loading?: boolean;
  onClose: () => void;
  onRefresh: (force?: boolean) => Promise<void>;
  onOverviewUpdated: (next: LiqRiskOverviewResponse) => void;
}

const EXCHANGE_NAMES: Record<string, string> = {
  gate_crossex: "Gate CrossEx",
  binance: "Binance",
  okx: "OKX",
  bybit: "Bybit",
  bitget: "Bitget",
  gate: "Gate",
  hyperliquid: "Hyperliquid",
};

function severityTagMeta(level: LiqRiskSeverity): { color: string; label: string } {
  switch (level) {
    case "critical":
      return { color: "magenta", label: "极危" };
    case "danger":
      return { color: "red", label: "P0 危急" };
    case "warn":
      return { color: "orange", label: "P1 预警" };
    case "safe":
      return { color: "green", label: "安全" };
    default:
      return { color: "default", label: "未知/陈旧" };
  }
}

export function LiqRiskDrawer({
  open,
  overview,
  loading = false,
  onClose,
  onRefresh,
  onOverviewUpdated,
}: LiqRiskDrawerProps) {
  const [busyAction, setBusyAction] = useState<string | null>(null);

  const handleToggleEnabled = async (enabled: boolean) => {
    setBusyAction("enabled");
    try {
      const next = await updateLiqRiskConfig({ enabled });
      onOverviewUpdated(next);
      message.success(enabled ? "已开启爆仓风险推送监控" : "已暂停爆仓风险后台推送");
    } catch (err: unknown) {
      message.error(err instanceof Error ? err.message : "更新监控开关失败");
    } finally {
      setBusyAction(null);
    }
  };

  const handleMute = async (hours: number) => {
    setBusyAction(`mute:${hours}`);
    try {
      const next = await updateLiqRiskConfig({ mute_hours: hours });
      onOverviewUpdated(next);
      message.success(hours > 0 ? `已静音爆仓推送 ${hours} 小时` : "已取消爆仓推送静音");
    } catch (err: unknown) {
      message.error(err instanceof Error ? err.message : "更新静音状态失败");
    } finally {
      setBusyAction(null);
    }
  };

  const accountCols: ColumnsType<AccountMarginView> = [
    {
      title: "账户 / 交易所",
      key: "acct",
      width: 170,
      render: (_, row) => (
        <Space direction="vertical" size={0}>
          <Space size={4} wrap>
            <Typography.Text strong>{EXCHANGE_NAMES[row.exchange] ?? row.exchange}</Typography.Text>
            {row.dex && row.dex !== "main" ? <Tag style={{ margin: 0 }}>{row.dex}</Tag> : null}
          </Space>
          <Typography.Text type="secondary" style={{ fontSize: 12 }}>
            {row.account_label} · {row.position_count} 仓
          </Typography.Text>
        </Space>
      ),
    },
    {
      title: "整户 MMR",
      key: "mmr",
      width: 110,
      render: (_, row) => {
        const meta = severityTagMeta(row.risk_level);
        return (
          <Space direction="vertical" size={2}>
            <Tag color={meta.color} style={{ margin: 0, fontWeight: 600 }}>
              {row.mmr_usage_pct !== null ? `${row.mmr_usage_pct.toFixed(1)}%` : "--"} · {meta.label}
            </Tag>
            {row.stale || row.status !== "ok" ? (
              <Tooltip title={row.error_message || "数据陈旧或接口异常"}>
                <Tag color="warning" style={{ margin: 0, fontSize: 10 }}>
                  数据陈旧
                </Tag>
              </Tooltip>
            ) : null}
          </Space>
        );
      },
    },
    {
      title: "净值 / 维持保证金",
      key: "eq",
      width: 150,
      render: (_, row) => (
        <Space direction="vertical" size={0} style={{ fontSize: 12 }}>
          <span>净值 {formatUsdt(row.equity_usd, 0)}</span>
          <Typography.Text type="secondary" style={{ fontSize: 11 }}>
            MM {formatUsdt(row.maintenance_margin_usd, 1)}
            {row.isolated_reserve_usd > 0 ? ` · 逐仓锁 ${formatUsdt(row.isolated_reserve_usd, 0)}` : ""}
          </Typography.Text>
        </Space>
      ),
    },
    {
      title: "GC / 全仓双情景边界",
      key: "stress",
      render: (_, row) => {
        const st = row.stress;
        if (!st || st.exposure_direction === "empty") {
          return <Typography.Text type="secondary">—（无全仓敞口）</Typography.Text>;
        }
        return (
          <Tooltip title={st.caveat_note}>
            <Space direction="vertical" size={0} style={{ fontSize: 12 }}>
              <span>
                情景A(同向)：
                <strong>
                  {st.scenario_a_down_pct !== null
                    ? `${st.scenario_a_up_label} / 抗跌 ${st.scenario_a_down_pct.toFixed(1)}%`
                    : st.scenario_a_up_label}
                </strong>
              </span>
              <Typography.Text type="secondary" style={{ fontSize: 11 }}>
                情景B(整户抗扩)：
                <strong>
                  {st.scenario_b_account_spread_pct !== null ? `${st.scenario_b_account_spread_pct.toFixed(1)}%` : "--"}
                </strong>
                （空腿MMR {st.weighted_short_mmr_pct.toFixed(1)}%）
              </Typography.Text>
            </Space>
          </Tooltip>
        );
      },
    },
  ];

  const posCols: ColumnsType<VenuePositionRiskView> = [
    {
      title: "所 / 标的",
      key: "sym",
      width: 175,
      render: (_, row) => (
        <Space direction="vertical" size={0}>
          <Space size={4} wrap>
            <Typography.Text strong>{row.raw_symbol}</Typography.Text>
            <Tag color={row.side === "long" ? "green" : "red"} style={{ margin: 0, fontSize: 10 }}>
              {row.side === "long" ? "多" : "空"}
            </Tag>
            <Tag style={{ margin: 0, fontSize: 10 }}>
              {row.margin_mode === "isolated" ? "逐仓" : "全仓"}
            </Tag>
          </Space>
          <Typography.Text type="secondary" style={{ fontSize: 11 }}>
            {EXCHANGE_NAMES[row.exchange] ?? row.exchange}
            {row.sub_exchange && row.sub_exchange !== row.exchange ? `(${row.sub_exchange})` : ""} · {row.account_label}
          </Typography.Text>
        </Space>
      ),
    },
    {
      title: "名义 / 标记价",
      key: "px",
      width: 130,
      render: (_, row) => (
        <Space direction="vertical" size={0} style={{ fontSize: 12 }}>
          <span>{formatUsdt(row.notional_usd, 0)}</span>
          <Typography.Text type="secondary" style={{ fontSize: 11 }}>
            标价 {formatCompactNum(row.mark_price, 5)}
          </Typography.Text>
        </Space>
      ),
    },
    {
      title: "实盘强平价 / 距强平",
      key: "liq",
      width: 165,
      render: (_, row) => {
        const meta = severityTagMeta(row.risk_level);
        if (row.liq_price === null || row.liq_dist_pct === null) {
          return (
            <Space direction="vertical" size={0}>
              <Tag color={meta.color} style={{ margin: 0 }}>
                全仓共享 · 户MMR {row.account_mmr_pct !== null ? `${row.account_mmr_pct.toFixed(1)}%` : "--"}
              </Tag>
            </Space>
          );
        }
        return (
          <Space direction="vertical" size={0}>
            <Tag color={meta.color} style={{ margin: 0, fontWeight: 600 }}>
              距强平 {row.liq_dist_pct.toFixed(1)}%
            </Tag>
            <Typography.Text type="secondary" style={{ fontSize: 11 }}>
              强平价 {formatCompactNum(row.liq_price, 5)}
            </Typography.Text>
          </Space>
        );
      },
    },
    {
      title: "单仓 MMR",
      key: "pmmr",
      width: 95,
      render: (_, row) => {
        if (row.position_mmr_pct === null) return <Typography.Text type="secondary">--</Typography.Text>;
        const high = row.position_mmr_pct >= 20.0;
        return (
          <Tag color={high ? "orange" : "default"} style={{ margin: 0 }}>
            {row.position_mmr_pct.toFixed(1)}%
          </Tag>
        );
      },
    },
  ];

  const spotExitRisks = overview?.spot_exit_risks ?? [];
  const hasActiveSpotExitAlert = spotExitRisks.some(
    (item) => item.risk_level === "warn" || item.risk_level === "danger" || item.risk_level === "critical"
  );
  const spotExitCols: ColumnsType<SpotExitLimitRiskView> = [
    {
      title: "所 / 现货标的",
      key: "spot_sym",
      width: 175,
      render: (_, row) => (
        <Space direction="vertical" size={0}>
          <Space size={4} wrap>
            <Typography.Text strong>{row.raw_symbol}</Typography.Text>
            <Tag color="blue" style={{ margin: 0, fontSize: 10 }}>
              {EXCHANGE_NAMES[row.exchange] ?? row.exchange}
            </Tag>
            <Tag style={{ margin: 0, fontSize: 10 }}>
              {row.source_kind === "both"
                ? "Astro+账户"
                : row.source_kind === "astro_card"
                  ? "Astro 持仓卡"
                  : "账户余额"}
            </Tag>
          </Space>
          {row.related_label ? (
            <Typography.Text type="secondary" style={{ fontSize: 11 }}>
              {row.related_label}
              {row.holding_usd !== null ? ` · 持仓 ${formatUsdt(row.holding_usd, 0)}` : ""}
            </Typography.Text>
          ) : null}
        </Space>
      ),
    },
    {
      title: "买一 / 限价下限",
      key: "spot_px",
      width: 150,
      render: (_, row) => (
        <Space direction="vertical" size={0} style={{ fontSize: 12 }}>
          <span>参考 {formatCompactNum(row.reference_price, 6)}</span>
          <Typography.Text type="secondary" style={{ fontSize: 11 }}>
            {row.close_side === "sell" ? "最低卖价" : "最高买价"} {formatCompactNum(row.limit_price, 6)}
          </Typography.Text>
        </Space>
      ),
    },
    {
      title: "限价余量 / 合规买量",
      key: "spot_depth",
      width: 170,
      render: (_, row) => {
        const meta = severityTagMeta(row.risk_level);
        const hrText =
          row.headroom_pct !== null
            ? `${row.headroom_pct >= 0 ? "+" : ""}${row.headroom_pct.toFixed(2)}%`
            : "--";
        return (
          <Space direction="vertical" size={2}>
            <Tag color={meta.color} style={{ margin: 0, fontWeight: 600 }}>
              余量 {hrText} · {meta.label}
            </Tag>
            <Typography.Text type="secondary" style={{ fontSize: 11 }}>
              合规可吃{" "}
              <strong style={{ color: (row.compliant_depth_usdt ?? 0) < (row.min_required_depth_usdt ?? 200) ? "#ef4444" : undefined }}>
                {row.compliant_depth_usdt !== null ? formatUsdt(row.compliant_depth_usdt, 0) : "--"}
              </strong>
            </Typography.Text>
          </Space>
        );
      },
    },
    {
      title: "风险说明",
      key: "spot_reason",
      render: (_, row) => (
        <Typography.Text style={{ fontSize: 12 }}>{row.reason || "—"}</Typography.Text>
      ),
    },
  ];

  const isMuted = Boolean(overview?.is_muted);

  return (
    <Drawer
      open={open}
      onClose={onClose}
      width={760}
      title={
        <Space size={8}>
          <SafetyCertificateOutlined />
          <span>已开持仓爆仓风控监控（实盘真相源）</span>
          {isMuted ? <Tag color="orange">推送已静音</Tag> : null}
        </Space>
      }
      extra={
        <Space size={8}>
          <Button
            size="small"
            icon={<ReloadOutlined />}
            loading={loading}
            onClick={() => void onRefresh(true)}
          >
            实时刷新
          </Button>
        </Space>
      }
    >
      <Space direction="vertical" size={12} style={{ width: "100%" }}>
        <div
          style={{
            display: "flex",
            alignItems: "center",
            justifyContent: "space-between",
            flexWrap: "wrap",
            gap: 10,
            padding: "10px 12px",
            borderRadius: 8,
            border: "1px solid rgba(148,163,184,0.28)",
          }}
        >
          <Space size={8}>
            <BellOutlined />
            <Typography.Text strong>后台分级推送</Typography.Text>
            <Switch
              size="small"
              aria-label="爆仓风险后台推送开关"
              checked={overview?.enabled ?? true}
              loading={busyAction === "enabled"}
              onChange={(checked) => void handleToggleEnabled(checked)}
            />
            <Typography.Text type="secondary" style={{ fontSize: 12 }}>
              P1: MMR≥{overview?.config.mmr_p1_pct ?? 45}% / 距≤{overview?.config.liq_dist_p1_pct ?? 15}% ｜ P0: MMR≥
              {overview?.config.mmr_p0_pct ?? 70}% / 距≤{overview?.config.liq_dist_p0_pct ?? 8}% ｜ 极危直通: ≥
              {overview?.config.mmr_critical_pct ?? 85}% / ≤{overview?.config.liq_dist_critical_pct ?? 4}%
            </Typography.Text>
          </Space>
          <Space size={6}>
            <Button
              size="small"
              loading={busyAction === "mute:2"}
              onClick={() => void handleMute(2)}
            >
              静音 2h
            </Button>
            <Button
              size="small"
              loading={busyAction === "mute:24"}
              onClick={() => void handleMute(24)}
            >
              静音 24h
            </Button>
            {isMuted ? (
              <Button
                size="small"
                type="primary"
                ghost
                loading={busyAction === "mute:0"}
                onClick={() => void handleMute(0)}
              >
                取消静音
              </Button>
            ) : null}
          </Space>
        </div>

        {isMuted && overview?.muted_until ? (
          <Alert
            type="warning"
            showIcon
            message={`推送已静音至 ${new Date(overview.muted_until).toLocaleString("zh-CN", { hour12: false })}（前台仍持续实时展示风险）`}
          />
        ) : null}

        {spotExitRisks.length > 0 ? (
          <div data-testid="liq-drawer-spot-exit-section">
            <Divider orientation="left" style={{ margin: "4px 0 8px" }}>
              现货卖出限价风险（{spotExitRisks.length}）
            </Divider>
            {hasActiveSpotExitAlert ? (
              <Alert
                type="error"
                showIcon
                style={{ marginBottom: 8 }}
                message="现货卖出受限时切勿先平合约空单，避免暴露裸多敞口！"
                description="请先确认现货合规可吃深度或等指数回落/限价放开后再联动减仓。"
              />
            ) : null}
            <Table<SpotExitLimitRiskView>
              size="small"
              rowKey={(r) => r.key}
              pagination={false}
              columns={spotExitCols}
              dataSource={spotExitRisks}
              scroll={{ x: 640 }}
            />
            <Typography.Text type="secondary" style={{ fontSize: 11.5, display: "block", marginTop: 4 }}>
              注：实盘扫描覆盖统一/交易账户，不含资金/理财子账户。
            </Typography.Text>
          </div>
        ) : null}

        {!overview || overview.accounts.length === 0 ? (
          <Empty
            description="尚未配置已启用的只读交易所账户连接（支持 Gate CrossEx、Binance、OKX、Bybit、Bitget、Gate 与 Hyperliquid 公开地址）。前往「账户连接」添加只读 Key 后自动接入实盘强平监控。"
          />
        ) : (
          <>
            <Divider orientation="left" style={{ margin: "4px 0" }}>
              实盘账户保证金与 GC 双情景（{overview.accounts.length}）
            </Divider>
            <Table<AccountMarginView>
              size="small"
              rowKey={(r) => `${r.connection_id}:${r.dex ?? ""}`}
              pagination={false}
              columns={accountCols}
              dataSource={overview.accounts}
              scroll={{ x: 680 }}
            />
            <Typography.Text type="secondary" style={{ fontSize: 11.5 }}>
              注：GC 双情景均为线性下界（未含风险限额阶梯跳档，高波动山寨币实际更紧）；未配只读 Key 的理论估模式默认仅 Web 标黄/标红展示不刷屏推送。
            </Typography.Text>

            <Divider orientation="left" style={{ margin: "4px 0" }}>
              实盘持仓强平明细 · 含手工单（{overview.risky_positions.length}）
            </Divider>
            <Table<VenuePositionRiskView>
              size="small"
              rowKey={(r) => `${r.connection_id}:${r.dex ?? ""}:${r.raw_symbol}:${r.side}`}
              pagination={overview.risky_positions.length > 20 ? { pageSize: 20 } : false}
              columns={posCols}
              dataSource={overview.risky_positions}
              locale={{ emptyText: "当前所有已连账户均无未平仓合约持仓" }}
              scroll={{ x: 640 }}
            />
          </>
        )}
      </Space>
    </Drawer>
  );
}
