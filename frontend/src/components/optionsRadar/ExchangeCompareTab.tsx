import {
  Alert, Button, Card, Checkbox, Collapse, Form, InputNumber, Segmented, Space, Spin,
  Table, Tag, Tooltip, Typography
} from "antd";
import type { ColumnsType } from "antd/es/table";
import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  scanOptionsRadarCompare,
  type CompareContractRow,
  type ComparePerspective,
  type CompareScanResponse,
  type ExchangeLegSnapshot,
  type RadarUnderlying,
  type Side
} from "../../api/optionsRadar";
import {
  expiryTypeLabels,
  formatOptionNumber,
  formatOptionPercent,
  formatOptionPoints,
  formatOptionVolatility
} from "../optionsPut/OptionsPutRecommendations";
import type { RadarDepthTarget } from "./RadarDepthDrawer";

export interface ExchangeCompareTabProps {
  underlying: RadarUnderlying;
  active: boolean;
  forceRefreshNonce: number;
  autoRefreshNonce: number;
  onOpenDepth: (target: RadarDepthTarget) => void;
  onMarketMeta?: (meta: {
    exchange: "multi";
    underlying: RadarUnderlying;
    indexPrice: number | null;
    asOfMs: number;
    indexTimeMs: null;
    stale: boolean;
  }) => void;
}

type SideFilter = "ALL" | Side;
type KeyedSnapshot = { queryKey: string; data: CompareScanResponse };
type InFlightRequest = { key: string; controller: AbortController };

interface CompareFilters {
  perspective: ComparePerspective;
  side: SideFilter;
  min_dte_days: number;
  max_dte_days: number;
  max_spread_pct: number;
  min_abs_delta: number;
  max_abs_delta: number;
  only_major_expiries: boolean;
}

type CompareFormValues = Omit<CompareFilters, "perspective" | "side">;

const defaultCompareFilters: CompareFilters = {
  perspective: "sell",
  side: "ALL",
  min_dte_days: 5,
  max_dte_days: 60,
  max_spread_pct: 10,
  min_abs_delta: 0.05,
  max_abs_delta: 0.60,
  only_major_expiries: false
};

function formatSnapshotGap(gapMs: number | null): string {
  if (gapMs == null) return "—";
  if (gapMs < 1000) return `${gapMs} ms`;
  return `${(gapMs / 1000).toFixed(2)} s`;
}

function isPositivePrice(value: number | null | undefined): value is number {
  return typeof value === "number" && Number.isFinite(value) && value > 0;
}

function buildCompareDepthTarget(
  row: CompareContractRow,
  leg: ExchangeLegSnapshot,
  underlying: RadarUnderlying,
  perspective: ComparePerspective
): RadarDepthTarget {
  const isInverse = leg.settlement_type === "inverse" || leg.quote_currency !== "USDT";
  const netUnitLabel = isInverse ? "≈ USD" : "USD";
  return {
    exchange: leg.exchange,
    underlying,
    symbol: leg.symbol,
    side: row.side,
    orderSide: perspective,
    orderQty: null,
    settlementNotice: leg.settlement_notice,
    expiryDate: row.expiry_date,
    expiryType: row.expiry_type,
    dteDays: row.dte_days,
    unit: leg.unit,
    quoteCurrency: leg.quote_currency,
    settleCurrency: leg.settle_currency,
    settlementType: leg.settlement_type,
    autoLoadDepth: true,
    sections: [
      {
        title: "比价快照摘要（每 1 标的币口径）",
        items: [
          {
            key: "bid-ask",
            label: isInverse ? "折算买一 / 卖一（≈ USD）" : "买一 / 卖一（USDT）",
            value: `${formatOptionNumber(leg.bid, 8)} / ${formatOptionNumber(leg.ask, 8)}`
          },
          ...(isInverse ? [{
            key: "native",
            label: `原生买一 / 卖一（${leg.quote_currency}）`,
            value: `${formatOptionNumber(leg.native_bid, 6)} / ${formatOptionNumber(leg.native_ask, 6)}`
          }] : []),
          {
            key: "net",
            label: perspective === "sell" ? `卖方开仓净价（${netUnitLabel}）` : `买方开仓净价（${netUnitLabel}）`,
            value: formatOptionNumber(perspective === "sell" ? leg.net_sell_price_usd : leg.net_buy_price_usd, 6)
          },
          { key: "iv", label: "标记 IV / 点差", value: `${formatOptionVolatility(leg.mark_iv)} / ${formatOptionPercent(leg.spread_pct)}` },
          { key: "fee", label: "默认费率 / 上限", value: `${formatOptionPercent(leg.fee_rate * 100, 4)} / ${formatOptionPercent(leg.fee_cap_ratio * 100, 2)}` }
        ]
      }
    ]
  };
}

function LegQuoteCell({
  leg,
  perspective,
  isWinner,
  onClick
}: {
  leg: ExchangeLegSnapshot | null;
  perspective: ComparePerspective;
  isWinner: boolean;
  onClick: (leg: ExchangeLegSnapshot) => void;
}) {
  if (!leg) return <Typography.Text type="secondary">—</Typography.Text>;
  const netPrice = perspective === "sell" ? leg.net_sell_price_usd : leg.net_buy_price_usd;
  const isInverse = leg.settlement_type === "inverse" || leg.quote_currency !== "USDT";
  const nativePrice = perspective === "sell" ? leg.native_bid : leg.native_ask;
  return (
    <div className="options-radar-cell-stack">
      <Space size={4} wrap>
        <Button
          type="link"
          size="small"
          className="options-put-contract-button"
          onClick={() => onClick(leg)}
        >
          {leg.symbol}
        </Button>
        {isWinner && <Tag className="options-put-signal">更优</Tag>}
      </Space>
      <div>
        <Typography.Text strong>
          {isInverse ? `≈ ${formatOptionNumber(netPrice)} USD` : `${formatOptionNumber(netPrice)} USD`}
        </Typography.Text>
        <Typography.Text type="secondary" className="options-radar-subtext">
          {" "}· IV {formatOptionVolatility(leg.mark_iv)}
        </Typography.Text>
      </div>
      <Typography.Text type="secondary" className="options-radar-subtext">
        {isInverse
          ? `折算买一 ${formatOptionNumber(leg.bid)} / 卖一 ${formatOptionNumber(leg.ask)} USD`
          : `买一 ${formatOptionNumber(leg.bid)} / 卖一 ${formatOptionNumber(leg.ask)} USDT`}
        {isInverse && nativePrice != null ? ` · 原生 ${formatOptionNumber(nativePrice, 4)} ${leg.quote_currency}` : ""}
      </Typography.Text>
    </div>
  );
}

export function ExchangeCompareTab({
  underlying,
  active,
  forceRefreshNonce,
  autoRefreshNonce,
  onOpenDepth,
  onMarketMeta
}: ExchangeCompareTabProps) {
  const [filters, setFilters] = useState<CompareFilters>(defaultCompareFilters);
  const [form] = Form.useForm<CompareFormValues>();
  const [filterError, setFilterError] = useState<string | null>(null);
  const [snapshot, setSnapshot] = useState<KeyedSnapshot | null>(null);
  const snapshotRef = useRef<KeyedSnapshot | null>(null);
  const [loading, setLoading] = useState(false);
  const [errorState, setErrorState] = useState<{ queryKey: string; message: string } | null>(null);

  const forceNonceRef = useRef(forceRefreshNonce);
  const autoNonceRef = useRef(autoRefreshNonce);
  const activeRequestRef = useRef<InFlightRequest | null>(null);

  const queryKey = useMemo(
    () => JSON.stringify({ underlying, ...filters }),
    [filters, underlying]
  );
  const latestQueryKeyRef = useRef(queryKey);
  latestQueryKeyRef.current = queryKey;

  const cancelActiveRequest = useCallback(() => {
    if (activeRequestRef.current) {
      activeRequestRef.current.controller.abort();
      activeRequestRef.current = null;
      setLoading(false);
    }
  }, []);

  const load = useCallback(async (force = false) => {
    const requestKey = queryKey;
    if (activeRequestRef.current?.key === requestKey && !force) return;
    activeRequestRef.current?.controller.abort();
    const controller = new AbortController();
    activeRequestRef.current = { key: requestKey, controller };
    setLoading(true);
    setErrorState(null);
    try {
      const response = await scanOptionsRadarCompare(
        {
          underlying,
          perspective: filters.perspective,
          side: filters.side === "ALL" ? undefined : filters.side,
          min_dte_days: filters.min_dte_days,
          max_dte_days: filters.max_dte_days,
          max_spread_pct: filters.max_spread_pct,
          min_abs_delta: filters.min_abs_delta,
          max_abs_delta: filters.max_abs_delta,
          only_major_expiries: filters.only_major_expiries,
          force: force || undefined
        },
        controller.signal
      );
      if (
        controller.signal.aborted
        || activeRequestRef.current?.controller !== controller
        || latestQueryKeyRef.current !== requestKey
      ) {
        return;
      }
      const nextSnapshot = { queryKey: requestKey, data: response };
      snapshotRef.current = nextSnapshot;
      setSnapshot(nextSnapshot);
      let indexPrice: number | null = null;
      for (const row of response.rows) {
        if (isPositivePrice(row.binance?.index_price)) {
          indexPrice = row.binance.index_price;
          break;
        }
        if (isPositivePrice(row.okx?.index_price)) {
          indexPrice = row.okx.index_price;
          break;
        }
      }
      onMarketMeta?.({
        exchange: "multi",
        underlying,
        indexPrice,
        asOfMs: response.as_of_ms,
        indexTimeMs: null,
        stale: response.stale
      });
    } catch (cause) {
      if (
        !controller.signal.aborted
        && activeRequestRef.current?.controller === controller
        && latestQueryKeyRef.current === requestKey
      ) {
        setErrorState({
          queryKey: requestKey,
          message: cause instanceof Error ? cause.message : "跨所比价查询失败"
        });
      }
    } finally {
      if (activeRequestRef.current?.controller === controller) {
        activeRequestRef.current = null;
        setLoading(false);
      }
    }
  }, [filters, onMarketMeta, queryKey, underlying]);

  // 严格懒加载：仅当比价 Tab 激活且当前查询键未加载时发请求。
  useEffect(() => {
    if (!active) {
      cancelActiveRequest();
      return;
    }
    if (snapshotRef.current?.queryKey !== queryKey) {
      void load(false);
    } else if (activeRequestRef.current && activeRequestRef.current.key !== queryKey) {
      cancelActiveRequest();
    }
  }, [active, cancelActiveRequest, load, queryKey]);

  useEffect(() => {
    if (forceRefreshNonce === forceNonceRef.current) return;
    forceNonceRef.current = forceRefreshNonce;
    if (active) void load(true);
  }, [active, forceRefreshNonce, load]);

  useEffect(() => {
    if (autoRefreshNonce === autoNonceRef.current) return;
    autoNonceRef.current = autoRefreshNonce;
    if (active) void load(false);
  }, [active, autoRefreshNonce, load]);

  useEffect(() => () => {
    cancelActiveRequest();
  }, [cancelActiveRequest]);

  function submitFilters(values: CompareFormValues) {
    if (values.min_dte_days > values.max_dte_days || values.min_abs_delta > values.max_abs_delta) {
      setFilterError("到期天数与 |Delta| 的下限须小于或等于上限。");
      return;
    }
    setFilterError(null);
    setFilters((prev) => ({ ...prev, ...values }));
  }

  function restoreDefaults() {
    form.setFieldsValue({
      min_dte_days: defaultCompareFilters.min_dte_days,
      max_dte_days: defaultCompareFilters.max_dte_days,
      max_spread_pct: defaultCompareFilters.max_spread_pct,
      min_abs_delta: defaultCompareFilters.min_abs_delta,
      max_abs_delta: defaultCompareFilters.max_abs_delta,
      only_major_expiries: defaultCompareFilters.only_major_expiries
    });
    setFilterError(null);
    setFilters(defaultCompareFilters);
  }

  const perspective = filters.perspective;
  const activeData = snapshot?.queryKey === queryKey ? snapshot.data : null;
  const error = errorState?.queryKey === queryKey ? errorState.message : null;
  const summary = activeData?.summary;
  const snapshotGapMs = summary?.snapshot_gap_ms ?? null;
  const gapState: "unknown" | "valid" | "exceeded" = snapshotGapMs == null
    ? "unknown"
    : snapshotGapMs <= 30_000
      ? "valid"
      : "exceeded";
  const canHighlightWinner = Boolean(activeData && !activeData.stale && gapState === "valid");
  const gapStatusLabel = gapState === "unknown"
    ? "双所时差未知 / 仅单所数据"
    : gapState === "valid"
      ? "30 秒内对齐有效"
      : "时差超 30 秒，暂不判定最优";

  const columns: ColumnsType<CompareContractRow> = [
    {
      title: "到期 / 行权价 / 类型",
      key: "contract",
      render: (_, row) => (
        <div className="options-radar-cell-stack">
          <Space size={4} wrap>
            <Typography.Text strong>{row.expiry_date}</Typography.Text>
            <Tag>{expiryTypeLabels[row.expiry_type]}</Tag>
            <Tag className={row.side === "PUT" ? "options-radar-tag-sell" : "options-radar-tag-buy"}>
              {row.side}
            </Tag>
          </Space>
          <Typography.Text type="secondary" className="options-radar-subtext">
            行权价 {formatOptionNumber(row.strike)} USD · 剩余 {formatOptionNumber(row.dte_days)} 天
          </Typography.Text>
        </div>
      )
    },
    {
      title: perspective === "sell" ? "Binance（卖方净价 · USD）" : "Binance（买方净价 · USD）",
      key: "binance",
      render: (_, row) => (
        <LegQuoteCell
          leg={row.binance}
          perspective={perspective}
          isWinner={canHighlightWinner && (perspective === "sell" ? row.best_sell_exchange : row.best_buy_exchange) === "binance"}
          onClick={(leg) => onOpenDepth(buildCompareDepthTarget(row, leg, underlying, perspective))}
        />
      )
    },
    {
      title: perspective === "sell" ? "OKX（卖方折算净价 · ≈ USD）" : "OKX（买方折算净价 · ≈ USD）",
      key: "okx",
      render: (_, row) => (
        <LegQuoteCell
          leg={row.okx}
          perspective={perspective}
          isWinner={canHighlightWinner && (perspective === "sell" ? row.best_sell_exchange : row.best_buy_exchange) === "okx"}
          onClick={(leg) => onOpenDepth(buildCompareDepthTarget(row, leg, underlying, perspective))}
        />
      )
    },
    {
      title: "Deribit ATM IV",
      dataIndex: "deribit_atm_iv",
      align: "right",
      render: (value: number | null) => formatOptionVolatility(value)
    },
    {
      title: "IV 差（BN - OKX）",
      dataIndex: "iv_diff_pts",
      align: "right",
      render: (value: number | null) => formatOptionPoints(value)
    },
    {
      title: perspective === "sell" ? "卖方最优 / 单币优势" : "买方最优 / 单币节省",
      key: "winner",
      align: "right",
      render: (_, row) => {
        if (!canHighlightWinner) {
          return <Tag>暂不判定</Tag>;
        }
        const best = perspective === "sell" ? row.best_sell_exchange : row.best_buy_exchange;
        const deltaUsd = perspective === "sell" ? row.sell_advantage_usdt : row.buy_saving_usdt;
        const deltaPct = perspective === "sell" ? row.sell_advantage_pct : row.buy_saving_pct;
        if (!best) {
          return <Tag>暂不判定</Tag>;
        }
        return (
          <div className="options-radar-cell-stack options-radar-align-end">
            <Tag className="options-put-signal">{best === "binance" ? "Binance 胜出" : "OKX 胜出"}</Tag>
            <Typography.Text strong>
              +{formatOptionNumber(deltaUsd)} USD ({formatOptionPercent(deltaPct)})
            </Typography.Text>
          </div>
        );
      }
    },
    {
      title: "口径备注",
      dataIndex: "comparison_notes",
      render: (notes: string[]) => (
        notes.length ? (
          <Tooltip trigger={["hover", "focus"]} title={notes.join("；")}>
            <Button
              type="text"
              size="small"
              className="options-radar-note-button"
              aria-label={`查看完整口径备注：${notes.join("；")}`}
            >
              <span className="options-radar-note-clamp">{notes.join("；")}</span>
            </Button>
          </Tooltip>
        ) : "—"
      )
    }
  ];

  return (
    <div className="options-put-pane" aria-label="跨所比价工作区">
      <Card size="small" className="options-put-workbench">
        <div className="options-put-decision-controls">
          <div className="options-put-control">
            <Typography.Text type="secondary">比价视角</Typography.Text>
            <Segmented<ComparePerspective>
              aria-label="比价视角"
              options={[
                { value: "sell", label: "卖方比价（谁收得多）" },
                { value: "buy", label: "买方比价（谁买得省）" }
              ]}
              value={filters.perspective}
              onChange={(perspectiveValue) => setFilters((prev) => ({ ...prev, perspective: perspectiveValue }))}
            />
          </div>
          <div className="options-put-control">
            <Typography.Text type="secondary">合约方向</Typography.Text>
            <Segmented<SideFilter>
              aria-label="合约方向"
              options={[
                { value: "ALL", label: "全部" },
                { value: "PUT", label: "Put" },
                { value: "CALL", label: "Call" }
              ]}
              value={filters.side}
              onChange={(side) => setFilters((prev) => ({ ...prev, side }))}
            />
          </div>
          {loading && <Space><Spin size="small" /><Typography.Text type="secondary">正在比对双所行情…</Typography.Text></Space>}
        </div>

        <Form<CompareFormValues>
          name="compare-filters"
          form={form}
          layout="vertical"
          initialValues={{
            min_dte_days: filters.min_dte_days,
            max_dte_days: filters.max_dte_days,
            max_spread_pct: filters.max_spread_pct,
            min_abs_delta: filters.min_abs_delta,
            max_abs_delta: filters.max_abs_delta,
            only_major_expiries: filters.only_major_expiries
          }}
          onFinish={submitFilters}
          onValuesChange={() => setFilterError(null)}
        >
          <Collapse
            size="small"
            items={[
              {
                key: "compare-filters",
                label: "比价筛选条件（DTE / 点差 / Delta / 主力到期）",
                forceRender: true,
                children: (
                  <>
                    <div className="options-put-advanced-grid">
                      <Form.Item<CompareFormValues> name="min_dte_days" label="最短到期天数" rules={[{ required: true }]}>
                        <InputNumber min={0} step={1} />
                      </Form.Item>
                      <Form.Item<CompareFormValues> name="max_dte_days" label="最长到期天数" rules={[{ required: true }]}>
                        <InputNumber min={0.1} step={1} />
                      </Form.Item>
                      <Form.Item<CompareFormValues> name="max_spread_pct" label="点差上限（%）" rules={[{ required: true }]}>
                        <InputNumber min={0} max={100} step={0.5} />
                      </Form.Item>
                      <Form.Item<CompareFormValues> name="min_abs_delta" label="|Delta| 下限" rules={[{ required: true }]}>
                        <InputNumber min={0} max={1} step={0.01} />
                      </Form.Item>
                      <Form.Item<CompareFormValues> name="max_abs_delta" label="|Delta| 上限" rules={[{ required: true }]}>
                        <InputNumber min={0} max={1} step={0.01} />
                      </Form.Item>
                    </div>
                    <Space size={[16, 8]} wrap>
                      <Form.Item name="only_major_expiries" valuePropName="checked" noStyle>
                        <Checkbox>仅看主力到期日</Checkbox>
                      </Form.Item>
                      <Button type="primary" htmlType="submit">应用筛选</Button>
                      <Button onClick={restoreDefaults}>恢复默认</Button>
                    </Space>
                  </>
                )
              }
            ]}
          />
        </Form>
        {filterError && <Alert type="error" showIcon message={filterError} />}
      </Card>

      {error && <Alert type="error" showIcon message={error} />}

      {!!activeData?.partial_warnings.length && (
        <Alert
          type="warning"
          showIcon
          message={`跨所比价提示（${activeData.partial_warnings.length}）`}
          description={
            <ul className="options-put-notes">
              {activeData.partial_warnings.map((w, idx) => <li key={idx}>{w}</li>)}
            </ul>
          }
        />
      )}

      {summary && (
        <section aria-label="跨所比价汇总" className="options-radar-kpi-grid">
          <div className="options-radar-kpi">
            <span className="options-radar-kpi-label">重合合约数</span>
            <strong className="options-radar-kpi-value">{summary.matched_count}</strong>
            <span className="options-radar-kpi-sub">
              仅 Binance {summary.binance_only_count} · 仅 OKX {summary.okx_only_count}
            </span>
          </div>
          <div className="options-radar-kpi">
            <span className="options-radar-kpi-label">双所快照时间差</span>
            <strong className="options-radar-kpi-value">{formatSnapshotGap(summary.snapshot_gap_ms)}</strong>
            <span className="options-radar-kpi-sub">{gapStatusLabel}</span>
          </div>
          <div className="options-radar-kpi">
            <span className="options-radar-kpi-label">卖方胜出（BN vs OKX）</span>
            <strong className="options-radar-kpi-value">
              {canHighlightWinner ? `${summary.binance_better_sell_count} : ${summary.okx_better_sell_count}` : "暂不判定"}
            </strong>
            <span className="options-radar-kpi-sub">
              {canHighlightWinner
                ? `最大单币优势 ${formatOptionNumber(summary.max_sell_advantage_usdt)} USD`
                : (activeData?.stale ? "行情陈旧，暂不判定最优" : gapStatusLabel)}
            </span>
          </div>
          <div className="options-radar-kpi">
            <span className="options-radar-kpi-label">买方胜出（BN vs OKX）</span>
            <strong className="options-radar-kpi-value">
              {canHighlightWinner ? `${summary.binance_better_buy_count} : ${summary.okx_better_buy_count}` : "暂不判定"}
            </strong>
            <span className="options-radar-kpi-sub">
              {canHighlightWinner
                ? `最大单币节省 ${formatOptionNumber(summary.max_buy_saving_usdt)} USD`
                : (activeData?.stale ? "行情陈旧，暂不判定最优" : gapStatusLabel)}
            </span>
          </div>
        </section>
      )}

      <Card size="small" className="options-put-views">
        <section className="options-put-pane" aria-label="跨所期权比价表">
          <div className="options-put-pane-toolbar">
            <Typography.Text strong>
              Binance vs OKX 买卖双视角并排比价（按每 1 {underlying} 开仓净价折 USD 对齐）
            </Typography.Text>
            <Typography.Text type="secondary">点击任一合约符号查看该交易所 10 档盘口</Typography.Text>
          </div>
          <Table<CompareContractRow>
            size="small"
            rowKey={(row) => `${row.expiry_ms}|${row.strike}|${row.side}`}
            columns={columns}
            dataSource={activeData?.rows ?? []}
            pagination={{ defaultPageSize: 15, pageSizeOptions: [15, 30, 60], showSizeChanger: true }}
            scroll={{ x: "max-content" }}
            locale={{ emptyText: loading ? "正在比对 Binance 与 OKX 行情…" : "暂无可比对的期权合约" }}
          />
        </section>
      </Card>
    </div>
  );
}
