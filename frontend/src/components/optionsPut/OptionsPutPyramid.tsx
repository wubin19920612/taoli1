import { Alert, Button, Card, Input, Segmented, Space, Table, Typography } from "antd";
import type { ColumnsType } from "antd/es/table";
import { useEffect, useState } from "react";
import type { OptionsPutPyramidMode, PyramidLayer, PyramidPlan } from "../../api/optionsPut";
import { formatOptionNumber, formatOptionPercent, formatOptionQty } from "./OptionsPutRecommendations";

const presets = ["20,30,50", "30,35,35", "15,25,30,30"];

export function normalizePyramidWeights(value: string): string | null {
  const parts = value.split(",").map((part) => part.trim());
  if (value.length > 80 || parts.length < 2 || parts.length > 5) return null;
  if (parts.some((part) => !/^\d+$/.test(part) || Number(part) < 1 || Number(part) > 10000)) return null;
  return parts.map(Number).join(",");
}

const columns: ColumnsType<PyramidLayer> = [
  { title: "层", key: "layer", render: (_, _row, index) => index + 1 },
  { title: "合约", dataIndex: "symbol" },
  { title: "到期日", dataIndex: "expiry_date" },
  { title: "行权价（USDT）", dataIndex: "strike", render: (value: number) => formatOptionNumber(value) },
  { title: "分层预算", dataIndex: "budget_usdt", render: (value: number) => formatOptionNumber(value) },
  { title: "张数", dataIndex: "sell_qty", render: (value: number) => formatOptionQty(value) },
  { title: "担保（USDT）", dataIndex: "collateral_used_usdt", render: (value: number) => formatOptionNumber(value) },
  { title: "净权利金（USDT）", dataIndex: "total_net_premium_usdt", render: (value: number) => formatOptionNumber(value) },
  { title: "日薪（USDT）", dataIndex: "capital_daily_yield_usdt", render: (value: number) => formatOptionNumber(value) }
];

export function OptionsPutPyramid({
  plan, mode, weights, loading, onModeChange, onWeightsChange
}: {
  plan: PyramidPlan | null;
  mode: OptionsPutPyramidMode;
  weights: string;
  loading: boolean;
  onModeChange: (mode: OptionsPutPyramidMode) => void;
  onWeightsChange: (weights: string) => void;
}) {
  const [draft, setDraft] = useState(weights);
  const [error, setError] = useState(false);
  useEffect(() => {
    setDraft(weights);
    setError(false);
  }, [weights]);

  function applyWeights(value: string) {
    const normalized = normalizePyramidWeights(value);
    if (normalized === null) {
      setError(true);
      return;
    }
    setError(false);
    setDraft(normalized);
    onWeightsChange(normalized);
  }

  const layers = plan?.layers ?? [];
  const totalQty = layers.reduce((sum, layer) => sum + layer.sell_qty, 0);
  const totalUnderlying = layers.reduce((sum, layer) => sum + layer.sell_qty * layer.unit, 0);
  const breakeven = plan && totalUnderlying > 0
    ? (plan.collateral_used_usdt - plan.total_net_premium_usdt) / totalUnderlying
    : null;
  const apr = plan && plan.collateral_used_usdt > 0
    ? plan.capital_daily_yield_usdt * 365 * 100 / plan.collateral_used_usdt
    : null;
  const summary = plan && [
    ["总担保（USDT）", formatOptionNumber(plan.collateral_used_usdt)],
    ["闲置 USDT", formatOptionNumber(plan.idle_usdt)],
    ["总张数", formatOptionQty(totalQty)],
    ["加权接货均价（USDT）", formatOptionNumber(breakeven)],
    ["总净权利金（USDT）", formatOptionNumber(plan.total_net_premium_usdt)],
    ["组合日薪（USDT）", formatOptionNumber(plan.capital_daily_yield_usdt)],
    ["组合年化（按已用担保）", formatOptionPercent(apr)]
  ] as const;

  return (
    <section className="options-put-pane" aria-label="金字塔分批阶梯">
      <div className="options-put-pane-toolbar">
        <Segmented<OptionsPutPyramidMode>
          aria-label="阶梯模式"
          options={[
            { label: "同到期日", value: "same_expiry" },
            { label: "跨到期日", value: "staggered_expiry" }
          ]}
          value={mode}
          onChange={onModeChange}
        />
        <Space wrap>
          {presets.map((preset) => (
            <Button key={preset} aria-pressed={weights === preset} type={weights === preset ? "primary" : "default"}
              onClick={() => applyWeights(preset)}>
              {preset}
            </Button>
          ))}
        </Space>
        <Space.Compact className="options-put-weights-input">
          <Input aria-label="自定义比例" placeholder="如 20,30,50" maxLength={80}
            value={draft} status={error ? "error" : undefined}
            onChange={(event) => { setDraft(event.target.value); setError(false); }}
            onPressEnter={() => applyWeights(draft)}
          />
          <Button onClick={() => applyWeights(draft)}>应用比例</Button>
        </Space.Compact>
      </div>
      {error && <Alert showIcon type="error" message="请输入 2 至 5 个逗号分隔的整数，每个权重须为 1 至 10000。" />}
      {summary && (
        <div className="options-put-pyramid-summary">
          {summary.map(([label, value]) => (
            <Card key={label} size="small">
              <Typography.Text type="secondary">{label}</Typography.Text>
              <Typography.Text strong className="options-put-summary-value">{value}</Typography.Text>
            </Card>
          ))}
        </div>
      )}
      <Table<PyramidLayer>
        size="small"
        rowKey="symbol"
        columns={columns}
        dataSource={layers}
        loading={loading}
        pagination={false}
        scroll={{ x: "max-content" }}
        locale={{ emptyText: loading ? "正在计算阶梯" : "暂无可用分层" }}
      />
      {!!plan?.notes.length && (
        <Alert
          showIcon type="info" message="阶梯提示"
          description={<ul className="options-put-notes">{plan.notes.map((note, index) => <li key={index}>{note}</li>)}</ul>}
        />
      )}
    </section>
  );
}
