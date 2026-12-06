import { Alert, Button, Card, Collapse, Space, Spin, Table, Tag, Typography } from "antd";
import type { ColumnsType } from "antd/es/table";
import type {
  MarketRegimeResponse,
  RegimeStatus,
  StrategyBias,
  TermComparePoint
} from "../../api/optionsRadar";
import {
  expiryTypeLabels,
  formatOptionNumber,
  formatOptionPercent,
  formatOptionPoints,
  formatOptionTime,
  formatOptionVolatility
} from "../optionsPut/OptionsPutRecommendations";

export interface MarketRegimeBannerProps {
  data: MarketRegimeResponse | null;
  loading: boolean;
  error: string | null;
  onRetry?: () => void;
}

const statusMeta: Record<RegimeStatus, { label: string; toneClass: string }> = {
  rich_sell: { label: "卖方黄金窗口", toneClass: "options-radar-tag-sell-strong" },
  favorable_sell: { label: "偏贵利好卖方", toneClass: "options-radar-tag-sell" },
  neutral: { label: "均衡中性", toneClass: "options-radar-tag-neutral" },
  favorable_buy: { label: "偏便宜利好买方", toneClass: "options-radar-tag-buy" }
};

const biasMeta: Record<StrategyBias, { label: string; toneClass: string }> = {
  sell: { label: "偏向卖方", toneClass: "options-radar-tag-sell" },
  neutral: { label: "暂缓方向偏向", toneClass: "options-radar-tag-warning" },
  buy: { label: "偏向买方", toneClass: "options-radar-tag-buy" }
};

const alertLabels: Record<string, string> = {
  intraday_shock: "日内剧烈波动",
  term_backwardation: "近月期限倒挂",
  degraded_data: "部分数据退化"
};

const ivSourceLabels: Record<string, string> = {
  deribit_dvol: "Deribit DVOL",
  binance_30d_atm: "Binance 30D ATM",
  okx_30d_atm: "OKX 30D ATM"
};

function formatSignedPercent(value: number | null | undefined, digits = 2): string {
  if (value == null || !Number.isFinite(value)) return "—";
  return `${value > 0 ? "+" : ""}${formatOptionNumber(value, digits)}%`;
}

const termColumns: ColumnsType<TermComparePoint> = [
  {
    title: "到期日",
    dataIndex: "expiry_date",
    key: "expiry_date",
    render: (value: string, row) => (
      <Space size={4}>
        <Typography.Text strong={row.is_major_expiry}>{value}</Typography.Text>
        {row.is_major_expiry && <Tag className="options-put-signal">主力</Tag>}
      </Space>
    )
  },
  {
    title: "类型",
    dataIndex: "expiry_type",
    key: "expiry_type",
    render: (value: TermComparePoint["expiry_type"]) => expiryTypeLabels[value] ?? value
  },
  {
    title: "DTE（天）",
    dataIndex: "dte_days",
    key: "dte_days",
    align: "right",
    render: (value: number) => formatOptionNumber(value)
  },
  {
    title: "Binance ATM IV",
    dataIndex: "binance_atm_iv",
    key: "binance_atm_iv",
    align: "right",
    render: (value: number | null) => formatOptionVolatility(value)
  },
  {
    title: "OKX ATM IV",
    dataIndex: "okx_atm_iv",
    key: "okx_atm_iv",
    align: "right",
    render: (value: number | null) => formatOptionVolatility(value)
  },
  {
    title: "Deribit ATM IV",
    dataIndex: "deribit_atm_iv",
    key: "deribit_atm_iv",
    align: "right",
    render: (value: number | null) => formatOptionVolatility(value)
  },
  {
    title: "BN vs Deribit",
    dataIndex: "binance_vs_deribit_pts",
    key: "binance_vs_deribit_pts",
    align: "right",
    render: (value: number | null) => formatOptionPoints(value)
  },
  {
    title: "OKX vs Deribit",
    dataIndex: "okx_vs_deribit_pts",
    key: "okx_vs_deribit_pts",
    align: "right",
    render: (value: number | null) => formatOptionPoints(value)
  },
  {
    title: "BN 25Δ P-C 溢价",
    dataIndex: "binance_put_call_25d_skew",
    key: "binance_put_call_25d_skew",
    align: "right",
    render: (value: number | null) => formatOptionPoints(value)
  },
  {
    title: "OKX 25Δ P-C 溢价",
    dataIndex: "okx_put_call_25d_skew",
    key: "okx_put_call_25d_skew",
    align: "right",
    render: (value: number | null) => formatOptionPoints(value)
  }
];

export function MarketRegimeBanner({ data, loading, error, onRetry }: MarketRegimeBannerProps) {
  if (!data) {
    if (error) {
      return (
        <section aria-label="市场波动率状态" className="options-radar-regime-section">
          <Alert
            type="warning"
            showIcon
            message="市场波动率状态暂不可用"
            description={error}
            action={onRetry && <Button size="small" onClick={onRetry}>重试</Button>}
          />
        </section>
      );
    }
    if (!loading) {
      return (
        <section aria-label="市场波动率状态" className="options-radar-regime-section">
          <Card size="small" className="options-radar-regime-card">
            <Space>
              <Typography.Text type="secondary">暂无市场波动率状态数据</Typography.Text>
              {onRetry && <Button size="small" onClick={onRetry}>重试</Button>}
            </Space>
          </Card>
        </section>
      );
    }
    return (
      <section aria-label="市场波动率状态" className="options-radar-regime-section">
        <Card size="small" className="options-radar-regime-card">
          <Space>
            <Spin size="small" />
            <Typography.Text type="secondary">正在加载市场波动率状态与 Deribit 基准…</Typography.Text>
          </Space>
        </Card>
      </section>
    );
  }

  const { regime, realized_vol: rv, deribit } = data;
  const statusInfo = statusMeta[regime.status];
  const biasInfo = biasMeta[regime.strategy_bias];
  const dvolNow = deribit.dvol_now ?? regime.deribit_30d_iv;
  const ivSourceLabel = regime.iv_30d_source ? ivSourceLabels[regime.iv_30d_source] ?? regime.iv_30d_source : null;

  return (
    <section aria-label="市场波动率状态" className="options-radar-regime-section">
      <Card size="small" className="options-radar-regime-card">
        <div className="options-radar-regime-head">
          <div className="options-radar-regime-headline-group">
            <Space size={[6, 6]} wrap>
              <Tag className={`options-radar-status-tag ${statusInfo.toneClass}`}>{statusInfo.label}</Tag>
              <Tag className={`options-radar-status-tag ${biasInfo.toneClass}`}>{biasInfo.label}</Tag>
              {regime.regime_alerts.map((alertCode) => (
                <Tag key={alertCode} className="options-radar-status-tag options-radar-tag-alert">
                  {alertLabels[alertCode] ?? alertCode}
                </Tag>
              ))}
              {data.stale && <Tag color="warning">基准陈旧</Tag>}
            </Space>
            <Typography.Text strong className="options-radar-regime-headline">
              {regime.headline}
            </Typography.Text>
          </div>
          <Space size={8} wrap>
            <Typography.Text type="secondary" className="options-radar-regime-time">
              基准更新 {formatOptionTime(data.as_of_ms)}
            </Typography.Text>
            {loading && <Spin size="small" aria-label="更新波动率状态中" />}
          </Space>
        </div>

        {error && (
          <Alert
            type="warning"
            showIcon
            message={`最近一次波动率状态刷新失败：${error}`}
            action={onRetry && <Button size="small" onClick={onRetry}>重试</Button>}
          />
        )}

        <div className="options-radar-kpi-grid">
          <div className="options-radar-kpi">
            <span className="options-radar-kpi-label">Deribit 30D DVOL</span>
            <strong className="options-radar-kpi-value">{formatOptionVolatility(dvolNow)}</strong>
            <span className="options-radar-kpi-sub">
              52W IVR {formatOptionNumber(deribit.iv_rank_1y, 1)} / IVP {formatOptionPercent(deribit.iv_percentile_1y, 1)}
            </span>
          </div>
          <div className="options-radar-kpi">
            <span className="options-radar-kpi-label">30D RV / 7D RV</span>
            <strong className="options-radar-kpi-value">
              {formatOptionVolatility(rv.rv_30d)} / {formatOptionVolatility(rv.rv_7d)}
            </strong>
            <span className="options-radar-kpi-sub">
              当日涨跌 {formatSignedPercent(rv.intraday_move_pct)}
            </span>
          </div>
          <div className="options-radar-kpi">
            <span className="options-radar-kpi-label">30D VRP（IV - RV）</span>
            <strong className="options-radar-kpi-value">{formatOptionPoints(regime.vrp_30d)}</strong>
            <span className="options-radar-kpi-sub">
              IV/RV {regime.iv_rv_ratio_30d == null ? "—" : `${formatOptionNumber(regime.iv_rv_ratio_30d, 2)}x`}
              {ivSourceLabel ? ` · ${ivSourceLabel}${regime.iv_30d_interpolated ? "（插值）" : ""}` : ""}
            </span>
          </div>
          <div className="options-radar-kpi">
            <span className="options-radar-kpi-label">Binance vs OKX 30D ATM IV</span>
            <strong className="options-radar-kpi-value">
              {formatOptionVolatility(regime.binance_30d_atm_iv)} / {formatOptionVolatility(regime.okx_30d_atm_iv)}
            </strong>
            <span className="options-radar-kpi-sub">
              7D-30D 斜率 {formatOptionPoints(regime.term_slope_7d_vs_30d)}
            </span>
          </div>
        </div>

        <Collapse
          size="small"
          className="options-radar-regime-collapse"
          items={[
            {
              key: "details",
              label: `展开波动率明细与三所期限对照（${data.term_comparison.length} 个到期日）`,
              children: (
                <div className="options-put-pane">
                  <div className="options-radar-rv-grid" aria-label="多周期波动率明细">
                    <div><span>7D RV</span><strong>{formatOptionVolatility(rv.rv_7d)}</strong></div>
                    <div><span>14D RV</span><strong>{formatOptionVolatility(rv.rv_14d)}</strong></div>
                    <div><span>30D RV</span><strong>{formatOptionVolatility(rv.rv_30d)}</strong></div>
                    <div><span>60D RV</span><strong>{formatOptionVolatility(rv.rv_60d)}</strong></div>
                    <div><span>Parkinson 30D</span><strong>{formatOptionVolatility(rv.parkinson_30d)}</strong></div>
                    <div><span>Deribit 15D HV</span><strong>{formatOptionVolatility(rv.deribit_hv_15d)}</strong></div>
                    <div>
                      <span>90D IVR / IVP</span>
                      <strong>
                        {formatOptionNumber(deribit.iv_rank_90d, 1)} / {formatOptionPercent(deribit.iv_percentile_90d, 1)}
                      </strong>
                    </div>
                    <div>
                      <span>52W DVOL 区间</span>
                      <strong>
                        {formatOptionVolatility(deribit.dvol_1y_low)} ~ {formatOptionVolatility(deribit.dvol_1y_high)}
                      </strong>
                    </div>
                  </div>

                  {!!regime.reasons.length && (
                    <div>
                      <Typography.Text strong>判定理由</Typography.Text>
                      <ul className="options-put-notes">
                        {regime.reasons.map((reason, index) => <li key={index}>{reason}</li>)}
                      </ul>
                    </div>
                  )}

                  {!!data.partial_warnings.length && (
                    <Alert
                      type="info"
                      showIcon
                      message={`数据源提示（${data.partial_warnings.length}）`}
                      description={
                        <ul className="options-put-notes">
                          {data.partial_warnings.map((warning, index) => <li key={index}>{warning}</li>)}
                        </ul>
                      }
                    />
                  )}

                  <div>
                    <Typography.Text strong>三所期限结构对照</Typography.Text>
                    <Table<TermComparePoint>
                      size="small"
                      rowKey={(row) => `${row.expiry_ms}`}
                      columns={termColumns}
                      dataSource={data.term_comparison}
                      pagination={false}
                      scroll={{ x: "max-content" }}
                      locale={{ emptyText: "暂无三所期限对照数据" }}
                      className="options-radar-subtable"
                    />
                  </div>

                  <Typography.Text type="secondary" className="options-radar-disclaimer">
                    {regime.rule_based_disclaimer}
                  </Typography.Text>
                </div>
              )
            }
          ]}
        />
      </Card>
    </section>
  );
}
