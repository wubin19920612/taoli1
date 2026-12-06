import { Empty, Segmented, Typography } from "antd";
import { useMemo, useState, type CSSProperties } from "react";
import type { MatrixCell, StrikeMatrix } from "../../api/optionsPut";
import {
  formatOptionNumber,
  formatOptionPercent,
  formatOptionPoints,
  formatOptionVolatility
} from "./OptionsPutRecommendations";

const metrics = {
  net_apr_pct: { label: "净年化 APR", format: formatOptionPercent },
  daily_yield_per_contract: { label: "单张日薪", format: formatOptionNumber },
  capital_daily_yield_usdt: { label: "资金日薪", format: formatOptionNumber },
  skew_abs: { label: "IV & Skew", format: formatOptionPoints },
  net_breakeven: { label: "净接货成本", format: formatOptionNumber }
};

type Metric = keyof typeof metrics;

export function OptionsPutMatrix({ matrix, onSelect }: {
  matrix: StrikeMatrix | undefined;
  onSelect: (symbol: string) => void;
}) {
  const [metric, setMetric] = useState<Metric>("net_apr_pct");
  const range = useMemo(() => {
    const allCells = Object.values(matrix?.cells ?? {});
    const filteredValues = allCells
      .filter((cell) => cell.meets_filter)
      .map((cell) => cell[metric])
      .filter((value): value is number => value != null);
    const values = (filteredValues.length
      ? filteredValues
      : allCells.map((cell) => cell[metric]).filter((value): value is number => value != null)
    ).sort((a, b) => a - b);
    if (!values.length) return [0, 0] as const;
    if (values.length >= 6) {
      const lo = values[Math.floor((values.length - 1) * 0.05)];
      const hi = values[Math.ceil((values.length - 1) * 0.95)];
      return [lo, hi] as const;
    }
    return [values[0], values[values.length - 1]] as const;
  }, [matrix, metric]);
  const [min, max] = range;
  const metricConfig = metrics[metric];

  function renderCell(cell: MatrixCell | undefined, expiry: string, strike: string) {
    if (!cell) return <span className="options-put-matrix-empty">—</span>;
    const value = cell[metric];
    const raw = value == null ? null : max === min ? 0.5 : (value - min) / (max - min);
    const position = raw == null ? null : Math.min(1, Math.max(0, raw));
    const tint = position == null ? 0 : 5 + 19 * position;
    const main = metric === "skew_abs" ? formatOptionVolatility(cell.mark_iv) : metricConfig.format(value);
    const sub = metric === "skew_abs" ? `Skew ${formatOptionPoints(cell.skew_abs)}` : null;
    return (
      <button
        type="button"
        className="options-put-matrix-cell"
        style={{ "--options-put-tint": `${tint}%` } as CSSProperties}
        aria-label={`${expiry} 行权价 ${strike} ${cell.symbol} ${metricConfig.label} ${main}${sub ? ` ${sub}` : ""}`}
        onClick={() => onSelect(cell.symbol)}
      >
        <strong>{main}</strong>
        {sub && <small>{sub}</small>}
        <small>{cell.meets_filter ? "通过筛选" : "未通过筛选"}</small>
      </button>
    );
  }

  return (
    <section className="options-put-pane" aria-label="跨到期日热力矩阵">
      <div className="options-put-pane-toolbar">
        <Segmented<Metric>
          aria-label="矩阵主指标"
          value={metric}
          options={(Object.keys(metrics) as Metric[]).map((value) => ({ value, label: metrics[value].label }))}
          onChange={setMetric}
        />
        <Typography.Text type="secondary">
          {metric === "skew_abs" ? "色阶按 Skew 从低到高" : "颜色随指标数值升高加深"}
          {["daily_yield_per_contract", "capital_daily_yield_usdt", "net_breakeven"].includes(metric) && " · USDT"}
        </Typography.Text>
      </div>
      {matrix?.expiries.length && matrix.strikes.length ? (
        <div className="options-put-matrix-scroll" tabIndex={0} aria-label="到期日与行权价矩阵滚动区">
          <table className="options-put-matrix">
            <thead>
              <tr>
                <th scope="col">到期日 / 行权价</th>
                {matrix.strikes.map((strike) => <th key={strike} scope="col">{formatOptionNumber(Number(strike), 12)}</th>)}
              </tr>
            </thead>
            <tbody>
              {matrix.expiries.map((expiry) => (
                <tr key={expiry}>
                  <th scope="row">{expiry}</th>
                  {matrix.strikes.map((strike) => (
                    <td key={strike}>{renderCell(matrix.cells[`${expiry}|${strike}`], expiry, strike)}</td>
                  ))}
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      ) : <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description="暂无矩阵数据" />}
    </section>
  );
}
