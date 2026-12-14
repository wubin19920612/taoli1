import { Alert, Button, Card, Checkbox, DatePicker, Select, Space, Table, Tag, Typography } from "antd";
import type { ColumnsType } from "antd/es/table";
import type { Dayjs } from "dayjs";
import { useEffect, useState } from "react";

import { getShadowBuckets, getShadowStatus, getShadowTrades } from "../api/client";
import type { ShadowBucket, ShadowDimension, ShadowStatus, ShadowTrade } from "../api/shadow";

const labels: Record<ShadowDimension, string> = {
  variant: "策略变体", pair: "交易所对", spread_tier: "价差档位", liquidity: "流动性档",
  routes: "通道组合", fake_flag: "假机会", executable: "可执行", strategy_version: "策略版本"
};
const states = { INSUFFICIENT: "样本不足", POSITIVE: "期望值为正", NOT_POSITIVE: "未证实为正" };
const reasons: Record<string, string> = {
  stale: "行情过期", stop: "止损", converged: "收敛", timeout: "24 小时退出", timeout_hard: "48 小时退出"
};
const fakeReasons: Record<string, string> = {
  median_outlier: "中位价异常", frozen_leg: "价格冻结", spread_plateau: "价差平台", volume_unknown: "成交额未知", extreme_spread: "极端价差"
};
const number = (value: number | null | undefined) => value == null ? "—" : value.toFixed(2);
const percent = (value: number | null) => value == null ? "—" : `${(value * 100).toFixed(1)}%`;

export function ShadowLedgerPage() {
  const [dims, setDims] = useState<ShadowDimension[]>(["variant", "pair"]);
  const [includeFake, setIncludeFake] = useState(false);
  const [range, setRange] = useState<[Dayjs | null, Dayjs | null] | null>(null);
  const [tradeStatus, setTradeStatus] = useState<"open" | "closed" | undefined>();
  const [status, setStatus] = useState<ShadowStatus | null>(null);
  const [buckets, setBuckets] = useState<ShadowBucket[]>([]);
  const [trades, setTrades] = useState<ShadowTrade[]>([]);
  const [error, setError] = useState("");
  const [loading, setLoading] = useState(false);
  const [refresh, setRefresh] = useState(0);

  useEffect(() => {
    let active = true;
    setLoading(true);
    setError("");
    Promise.all([
      getShadowStatus(),
      getShadowBuckets({ dims: dims.join(","), include_fake: includeFake,
        since: range?.[0]?.toISOString(), until: range?.[1]?.toISOString() }),
      getShadowTrades(tradeStatus)
    ]).then(([nextStatus, nextBuckets, nextTrades]) => {
      if (active) { setStatus(nextStatus); setBuckets(nextBuckets); setTrades(nextTrades); }
    }).catch((reason: unknown) => {
      if (active) setError(reason instanceof Error ? reason.message : "加载影子账本失败");
    }).finally(() => { if (active) setLoading(false); });
    return () => { active = false; };
  }, [dims, includeFake, range, tradeStatus, refresh]);

  const columns: ColumnsType<ShadowBucket> = [
    {
      title: "分桶 / 状态", key: "dimensions", width: "24%",
      render: (_, row) => (
        <Space direction="vertical" size={2}>
          <span>{Object.entries(row.dimensions).map(([key, value]) => `${labels[key as ShadowDimension]}：${typeof value === "boolean" ? value ? "是" : "否" : value}`).join("；") || "全部"}</span>
          <Tag color={row.status === "POSITIVE" ? "green" : "default"} style={{ width: "fit-content" }}>{states[row.status]}</Tag>
        </Space>
      )
    },
    {
      title: "事件 / 天 / 币", key: "counts", width: "13%",
      render: (_, row) => (
        <Space direction="vertical" size={0}>
          <span>{`${row.n_evt} / ${row.days} / ${row.coins}`}</span>
          <Typography.Text type="secondary" style={{ fontSize: 12 }}>最小 {row.n_min ?? "—"}</Typography.Text>
        </Space>
      )
    },
    {
      title: "胜率（95% 区间）", key: "win", width: "16%",
      render: (_, row) => (
        <Space direction="vertical" size={0}>
          <Typography.Text strong>{percent(row.win_rate)}</Typography.Text>
          <Typography.Text type="secondary" style={{ fontSize: 12 }}>{`${percent(row.wilson_low)}～${percent(row.wilson_high)}`}</Typography.Text>
        </Space>
      )
    },
    {
      title: "期望 E / lcb / σ (bp)", key: "expectation", width: "17%",
      render: (_, row) => (
        <Space direction="vertical" size={0}>
          <Typography.Text strong type={row.E == null ? undefined : row.E >= 0 ? "success" : "danger"}>E {number(row.E)}</Typography.Text>
          <Typography.Text type="secondary" style={{ fontSize: 12 }}>{`lcb ${number(row.lcb)} · σ ${number(row.sigma)}`}</Typography.Text>
        </Space>
      )
    },
    {
      title: "价差 / 滑点 / 费 / 资 (bp)", key: "breakdown", width: "20%",
      render: (_, row) => (
        <Space direction="vertical" size={0}>
          <span>{`价差 ${number(row.spread_bps)} · 滑点 ${number(row.slippage_bps)}`}</span>
          <Typography.Text type="secondary" style={{ fontSize: 12 }}>{`费 ${number(row.fees_bps)} · 资 ${number(row.funding_bps)}`}</Typography.Text>
        </Space>
      )
    },
    { title: "最差 5% (bp)", dataIndex: "cvar5", width: "10%", render: number }
  ];
  const tradeColumns: ColumnsType<ShadowTrade> = [
    {
      title: "币 / 变体 / 通道", key: "symbol", width: "16%",
      render: (_, row) => (
        <Space direction="vertical" size={0}>
          <Typography.Text strong>{`${row.symbol} / ${row.variant}`}</Typography.Text>
          <Typography.Text type="secondary" style={{ fontSize: 12 }}>{`${row.routes} / ${row.executable ? "是" : "否"}`}</Typography.Text>
        </Space>
      )
    },
    { title: "原始市场（买 → 卖）", key: "markets", width: "24%", render: (_, row) => `${row.buy_market_key.exchange}:${row.buy_market_key.raw_symbol} → ${row.sell_market_key.exchange}:${row.sell_market_key.raw_symbol}` },
    {
      title: "开仓 / 平仓状态", key: "exit", width: "21%",
      render: (_, row) => (
        <Space direction="vertical" size={0}>
          <span>{new Date(row.opened_at).toLocaleString("zh-CN")}</span>
          <Typography.Text type="secondary" style={{ fontSize: 12 }}>{row.closed_at ? `${new Date(row.closed_at).toLocaleString("zh-CN")} / ${reasons[row.exit_reason ?? ""] ?? row.exit_reason}` : "未平仓"}</Typography.Text>
        </Space>
      )
    },
    {
      title: "价差 (%) / 净收益 (bp)", key: "spread", width: "15%",
      render: (_, row) => (
        <Space direction="vertical" size={0}>
          <span>{`${number(row.open_spread_pct)} / ${number(row.close_spread_pct)}`}</span>
          <Typography.Text strong type={row.net_bps == null ? undefined : row.net_bps >= 0 ? "success" : "danger"}>{`${number(row.net_bps)} bp`}</Typography.Text>
        </Space>
      )
    },
    { title: "假机会评分", key: "fake", width: "24%", render: (_, row) => `${row.fake_flag ? "假机会" : "未判假"} (${row.fake_score ?? 0}) ${row.fake_reasons.map(r => fakeReasons[r] ?? r).join("、")}` }
  ];
  return <Space direction="vertical" size="middle" style={{ width: "100%", padding: 16 }}>
    <Typography.Title level={3}>影子账本</Typography.Title>
    <Alert type="info" showIcon message="模拟观察，不代表实际成交" description="默认排除假机会；仅统计已平仓事件。资金费与滑点为估计，流动性暂按两腿较小的 24h 成交额分档。日期分组采用北京时间。" />
    {error && <Alert type="error" showIcon message={error} />}
    <Space wrap>
      <Tag>{status?.enabled ? "记录已开启" : "记录已关闭"}</Tag>
      <span>未平：{status?.open_count ?? "—"}；上限丢弃：{status?.dropped ?? "—"}；异常：{status?.errors ?? "—"}</span>
      <span>目录更新：{status?.catalog_updated_at ? new Date(status.catalog_updated_at).toLocaleString("zh-CN") : "尚未成功更新"}</span>
      <Button loading={loading} onClick={() => setRefresh(v => v + 1)}>刷新</Button>
    </Space>
    <Card title="分桶统计">
      <Space wrap style={{ marginBottom: 16 }}>
        <Select aria-label="统计维度" mode="multiple" style={{ minWidth: 280 }} value={dims} onChange={setDims}
          options={Object.entries(labels).map(([value, label]) => ({ value, label }))} />
        <DatePicker.RangePicker showTime value={range} onChange={setRange} />
        <Checkbox checked={includeFake} onChange={event => setIncludeFake(event.target.checked)}>包含假机会</Checkbox>
      </Space>
      <Table tableLayout="fixed" rowKey={row => JSON.stringify(row.dimensions)} columns={columns} dataSource={buckets} loading={loading}
        size="small" locale={{ emptyText: "暂无已平仓统计" }} />
    </Card>
    <Card title="最近影子单" extra={<Select aria-label="影子单状态" allowClear placeholder="全部状态" style={{ width: 130 }}
      value={tradeStatus} onChange={setTradeStatus} options={[{ value: "open", label: "未平仓" }, { value: "closed", label: "已平仓" }]} />}>
      <Table tableLayout="fixed" rowKey="id" columns={tradeColumns} dataSource={trades} loading={loading} size="small" locale={{ emptyText: "暂无影子单" }} />
    </Card>
  </Space>;
}
