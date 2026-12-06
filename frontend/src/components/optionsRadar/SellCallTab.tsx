import {
  Alert, Button, Card, Checkbox, Collapse, Empty, Form, InputNumber, Segmented, Space, Spin,
  Table, Tabs, Tag, Tooltip, Typography
} from "antd";
import type { ColumnsType } from "antd/es/table";
import { useCallback, useEffect, useMemo, useRef, useState, type CSSProperties } from "react";
import type { OptionsPutBasis } from "../../api/optionsPut";
import {
  DEFAULT_MIN_PREMIUM_BY_UNDERLYING,
  EXCHANGE_DEFAULT_FEES,
  scanOptionsRadarSellCall,
  type CallContract,
  type CallMatrixCell,
  type CallRecommendation,
  type CallStrikeMatrix,
  type RadarExchange,
  type RadarUnderlying,
  type SellCallScanResponse
} from "../../api/optionsRadar";
import {
  formatOptionNumber,
  formatOptionPercent,
  formatOptionPoints,
  formatOptionQty,
  formatOptionVolatility
} from "../optionsPut/OptionsPutRecommendations";
import type { RadarDepthTarget } from "./RadarDepthDrawer";

export interface SellCallTabProps {
  exchange: RadarExchange;
  underlying: RadarUnderlying;
  active: boolean;
  forceRefreshNonce: number;
  autoRefreshNonce: number;
  onOpenDepth: (target: RadarDepthTarget) => void;
  onMarketMeta?: (meta: {
    exchange: RadarExchange;
    underlying: RadarUnderlying;
    indexPrice: number | null;
    asOfMs: number;
    indexTimeMs: number | null;
    stale: boolean;
  }) => void;
}

interface SellCallBaseFilters {
  price_basis: OptionsPutBasis;
  min_dte_days: number;
  max_dte_days: number;
  only_major_expiries: boolean;
  max_spread_pct: number;
  min_abs_delta: number;
  max_abs_delta: number;
  otm_only: boolean;
}

interface SellCallFilters extends SellCallBaseFilters {
  holding_qty: number;
  target_sell_price: number | null;
  cost_basis_price: number | null;
  min_premium_usdt: number;
  fee_rate: number;
  fee_cap_ratio: number;
}

type FormValues = Omit<SellCallFilters, "price_basis">;
type KeyedSnapshot = { queryKey: string; data: SellCallScanResponse };
type InFlightRequest = { key: string; controller: AbortController };

const callProfiles = [
  { key: "conservative", label: "稳健防卖飞" },
  { key: "balanced", label: "均衡备兑" },
  { key: "aggressive", label: "积极止盈高息" }
] as const;

const callScoreLabels: Record<string, string> = {
  yield: "收益",
  upside: "防卖飞",
  vol: "波动率溢价",
  liquidity: "流动性",
  expiry: "到期日"
};

const callFlagLabels: Record<string, string> = {
  NEAR_EXPIRY: "临到期",
  NO_BID: "无买一",
  CROSSED_BOOK: "盘口倒挂"
};

const callMatrixMetrics = {
  static_net_apr_pct: { label: "静态净年化", format: formatOptionPercent },
  exercised_apr_pct: { label: "行权综合年化", format: formatOptionPercent },
  effective_sell_price: { label: "有效止盈价", format: formatOptionNumber },
  upside_room_pct: { label: "上行空间", format: formatOptionPercent },
  mark_iv: { label: "IV", format: formatOptionVolatility }
} as const;

type CallMatrixMetric = keyof typeof callMatrixMetrics;

function roundDecimal12(value: number): number {
  return Number(value.toFixed(12));
}

const defaultBaseFilters: SellCallBaseFilters = {
  price_basis: "bid",
  min_dte_days: 5,
  max_dte_days: 30,
  only_major_expiries: false,
  max_spread_pct: 5,
  min_abs_delta: 0.10,
  max_abs_delta: 0.35,
  otm_only: true
};

function makeDefaultFilters(exchange: RadarExchange, underlying: RadarUnderlying): SellCallFilters {
  const fees = EXCHANGE_DEFAULT_FEES[exchange];
  return {
    ...defaultBaseFilters,
    holding_qty: 1,
    target_sell_price: null,
    cost_basis_price: null,
    min_premium_usdt: DEFAULT_MIN_PREMIUM_BY_UNDERLYING[underlying],
    fee_rate: fees.fee_rate,
    fee_cap_ratio: fees.fee_cap_ratio
  };
}

function toFormValues(filters: SellCallFilters): FormValues {
  return {
    holding_qty: filters.holding_qty,
    target_sell_price: filters.target_sell_price,
    cost_basis_price: filters.cost_basis_price,
    min_dte_days: filters.min_dte_days,
    max_dte_days: filters.max_dte_days,
    only_major_expiries: filters.only_major_expiries,
    max_spread_pct: filters.max_spread_pct,
    min_premium_usdt: filters.min_premium_usdt,
    min_abs_delta: filters.min_abs_delta,
    max_abs_delta: filters.max_abs_delta,
    otm_only: filters.otm_only,
    fee_rate: Number((filters.fee_rate * 100).toFixed(10)),
    fee_cap_ratio: Number((filters.fee_cap_ratio * 100).toFixed(10))
  };
}

function buildCallDepthTarget(contract: CallContract, scan: SellCallScanResponse): RadarDepthTarget {
  const isInverse = scan.settlement_type === "inverse" || scan.quote_currency !== "USDT";
  const quoteUnit = scan.quote_currency;
  const usdUnitLabel = isInverse ? "≈ USD" : "USDT";
  return {
    exchange: scan.exchange,
    underlying: scan.underlying,
    symbol: contract.symbol,
    side: "CALL",
    orderSide: "sell",
    orderQty: contract.sell_qty,
    settlementNotice: scan.settlement_notice,
    expiryDate: contract.expiry_date,
    expiryType: contract.expiry_type,
    dteDays: contract.dte_days,
    unit: contract.unit,
    quoteCurrency: scan.quote_currency,
    settleCurrency: scan.settle_currency,
    settlementType: scan.settlement_type,
    autoLoadDepth: false,
    sections: [
      {
        title: "备兑报价与收益",
        items: [
          { key: "bid-ask", label: `买一 / 卖一（${usdUnitLabel}）`, value: `${formatOptionNumber(contract.bid, 12)} / ${formatOptionNumber(contract.ask, 12)}` },
          { key: "mid-mark", label: `中间价 / 标记价（${usdUnitLabel}）`, value: `${formatOptionNumber(contract.mid, 12)} / ${formatOptionNumber(contract.mark, 12)}` },
          ...(isInverse ? [{
            key: "native-quote",
            label: `原生买一 / 卖一（${quoteUnit}）`,
            value: `${formatOptionNumber(contract.native_bid, 6)} / ${formatOptionNumber(contract.native_ask, 6)}`
          }, {
            key: "native-net",
            label: `原生净权利金 / 张（${quoteUnit}）`,
            value: formatOptionNumber(contract.native_net_premium_per_contract, 8)
          }] : []),
          {
            key: "limit",
            label: `建议限价（${usdUnitLabel}）`,
            value: isInverse
              ? (contract.suggested_limit_native != null
                ? `${formatOptionNumber(contract.suggested_limit_price, 6)}（${formatOptionNumber(contract.suggested_limit_native, 6)} ${quoteUnit}）`
                : "—")
              : formatOptionNumber(contract.suggested_limit_price, 12)
          },
          { key: "static-apr", label: "静态净年化", value: formatOptionPercent(contract.static_net_apr_pct) },
          { key: "exercised-apr", label: "行权综合年化", value: formatOptionPercent(contract.exercised_apr_pct) },
          { key: "effective-sell", label: `有效止盈卖价（${usdUnitLabel}）`, value: formatOptionNumber(contract.effective_sell_price) },
          { key: "upside", label: "防卖飞上行空间", value: formatOptionPercent(contract.upside_room_pct) },
          { key: "qty", label: "可卖张数 / 覆盖币数", value: `${formatOptionQty(contract.sell_qty)} 张 / ${formatOptionNumber(contract.covered_underlying_qty, 6)} ${scan.underlying}` }
        ]
      },
      {
        title: "Greeks 与波动率",
        items: [
          { key: "delta", label: "Delta", value: formatOptionNumber(contract.delta, 6) },
          { key: "theta", label: "Theta", value: formatOptionNumber(contract.theta, 6) },
          { key: "gamma", label: "Gamma", value: formatOptionNumber(contract.gamma, 8) },
          { key: "vega", label: "Vega", value: formatOptionNumber(contract.vega, 6) },
          { key: "mark-iv", label: "标记 IV / ATM IV", value: `${formatOptionVolatility(contract.mark_iv)} / ${formatOptionVolatility(contract.atm_iv)}` },
          { key: "skew", label: "Skew / 期限差", value: `${formatOptionPoints(contract.skew_abs)} / ${formatOptionPoints(contract.term_spread_vs_30d)}` }
        ]
      },
      {
        title: "交易手续费 · 每张",
        items: [
          { key: "fee-rate", label: "生效费率 / 上限", value: `${formatOptionPercent(scan.fee_rate_used * 100, 4)} / ${formatOptionPercent(scan.fee_cap_ratio_used * 100, 2)}` },
          { key: "fee", label: "开仓手续费（USDT）", value: formatOptionNumber(contract.fee_per_contract, 8) },
          { key: "fee-drag", label: "扣费占权利金", value: formatOptionPercent(contract.fee_drag_pct) },
          { key: "fee-cap", label: "手续费触顶", value: contract.fee_cap_applied == null ? "—" : contract.fee_cap_applied ? "是" : "否" }
        ]
      }
    ]
  };
}

function SellCallRecommendations({
  recommendations,
  underlying,
  quoteCurrency,
  isInverse,
  onSelect
}: {
  recommendations: Record<string, CallRecommendation>;
  underlying: string;
  quoteCurrency: string;
  isInverse: boolean;
  onSelect: (contract: CallContract) => void;
}) {
  return (
    <section aria-label="卖 Call 三档推荐" className="options-put-recommendations">
      {callProfiles.map(({ key, label }) => {
        const recommendation = recommendations[key];
        const hit = recommendation?.contract;
        const contract = hit ?? recommendation?.fallback_contract;
        const metrics = contract && [
          ["静态净年化", formatOptionPercent(contract.static_net_apr_pct)],
          ["行权综合年化", formatOptionPercent(contract.exercised_apr_pct)],
          ["资金日薪（USDT）", formatOptionNumber(contract.capital_daily_yield_usdt)],
          ["有效止盈价（USDT）", formatOptionNumber(contract.effective_sell_price)],
          ["上行空间", formatOptionPercent(contract.upside_room_pct)],
          [
            "可卖 / 覆盖",
            `${formatOptionQty(contract.sell_qty)} 张 · ${formatOptionNumber(contract.covered_underlying_qty, 4)} ${underlying}`
          ],
          [
            "建议限价",
            isInverse
              ? (contract.suggested_limit_native != null
                ? `${formatOptionNumber(contract.suggested_limit_price)} USD (${formatOptionNumber(contract.suggested_limit_native, 4)} ${quoteCurrency})`
                : "—")
              : `${formatOptionNumber(contract.suggested_limit_price, 8)} U`
          ]
        ];

        return (
          <Card
            size="small"
            key={key}
            title={label}
            extra={hit ? <Tag className="options-put-signal">命中</Tag> : <Tag>无命中</Tag>}
          >
            {contract && metrics && (
              <>
                <div className="options-put-recommendation-contract">
                  <Button type="link" size="small" onClick={() => onSelect(contract)}>
                    {!hit && "回退 · "}{contract.symbol}
                  </Button>
                  <Tooltip
                    trigger={["hover", "focus"]}
                    title={Object.entries(callScoreLabels).map(([scoreKey, name]) => (
                      <div key={scoreKey}>{name} {formatOptionNumber(contract.score_components[scoreKey])} / 100</div>
                    ))}
                  >
                    <Button type="default" size="small" aria-label={`${label}评分拆解`}>
                      {formatOptionNumber(contract.score, 1)} 分
                    </Button>
                  </Tooltip>
                </div>
                <dl className="options-put-metrics">
                  {metrics.map(([name, value]) => (
                    <div key={name}><dt>{name}</dt><dd>{value}</dd></div>
                  ))}
                </dl>
              </>
            )}
            <Typography.Text type="secondary">{recommendation?.note ?? "暂无推荐数据"}</Typography.Text>
          </Card>
        );
      })}
    </section>
  );
}

function SellCallMatrix({
  matrix,
  onSelect
}: {
  matrix: CallStrikeMatrix | undefined;
  onSelect: (symbol: string) => void;
}) {
  const [metric, setMetric] = useState<CallMatrixMetric>("static_net_apr_pct");
  const range = useMemo(() => {
    const allCells = Object.values(matrix?.cells ?? {});
    const filtered = allCells
      .filter((cell) => cell.meets_filter)
      .map((cell) => cell[metric])
      .filter((v): v is number => v != null);
    const values = (filtered.length
      ? filtered
      : allCells.map((cell) => cell[metric]).filter((v): v is number => v != null)
    ).sort((a, b) => a - b);
    if (!values.length) return [0, 0] as const;
    if (values.length >= 6) {
      return [
        values[Math.floor((values.length - 1) * 0.05)],
        values[Math.ceil((values.length - 1) * 0.95)]
      ] as const;
    }
    return [values[0], values[values.length - 1]] as const;
  }, [matrix, metric]);

  const [min, max] = range;
  const config = callMatrixMetrics[metric];

  function renderCell(cell: CallMatrixCell | undefined, expiry: string, strike: string) {
    if (!cell) return <span className="options-put-matrix-empty">—</span>;
    const value = cell[metric];
    const raw = value == null ? null : max === min ? 0.5 : (value - min) / (max - min);
    const pos = raw == null ? null : Math.min(1, Math.max(0, raw));
    const tint = pos == null ? 0 : 5 + 19 * pos;
    const main = config.format(value);
    return (
      <button
        type="button"
        className="options-put-matrix-cell"
        style={{ "--options-put-tint": `${tint}%` } as CSSProperties}
        aria-label={`${expiry} 行权价 ${strike} ${cell.symbol} ${config.label} ${main}`}
        onClick={() => onSelect(cell.symbol)}
      >
        <strong>{main}</strong>
        <small>{cell.meets_filter ? "通过筛选" : "未通过筛选"}</small>
      </button>
    );
  }

  return (
    <section className="options-put-pane" aria-label="卖 Call 跨到期热力矩阵">
      <div className="options-put-pane-toolbar">
        <Segmented<CallMatrixMetric>
          aria-label="备兑矩阵主指标"
          value={metric}
          options={(Object.keys(callMatrixMetrics) as CallMatrixMetric[]).map((key) => ({
            value: key,
            label: callMatrixMetrics[key].label
          }))}
          onChange={setMetric}
        />
        <Typography.Text type="secondary">点击单元格查看合约详情与 10 档盘口</Typography.Text>
      </div>
      {matrix?.expiries.length && matrix.strikes.length ? (
        <div className="options-put-matrix-scroll" tabIndex={0} aria-label="备兑到期日与行权价矩阵滚动区">
          <table className="options-put-matrix">
            <thead>
              <tr>
                <th scope="col">到期日 / 行权价</th>
                {matrix.strikes.map((strike) => (
                  <th key={strike} scope="col">{formatOptionNumber(Number(strike), 12)}</th>
                ))}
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
      ) : (
        <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description="暂无备兑矩阵数据" />
      )}
    </section>
  );
}

export function SellCallTab({
  exchange,
  underlying,
  active,
  forceRefreshNonce,
  autoRefreshNonce,
  onOpenDepth,
  onMarketMeta
}: SellCallTabProps) {
  const [baseFilters, setBaseFilters] = useState<SellCallBaseFilters>(defaultBaseFilters);
  const [holdingQtyByUnderlying, setHoldingQtyByUnderlying] = useState<Record<RadarUnderlying, number>>({
    BTC: 1,
    ETH: 1
  });
  const [priceTargets, setPriceTargets] = useState<{
    underlying: RadarUnderlying;
    target_sell_price: number | null;
    cost_basis_price: number | null;
  }>(() => ({
    underlying,
    target_sell_price: null,
    cost_basis_price: null
  }));
  const [minPremiumState, setMinPremiumState] = useState(() => ({
    custom: false,
    value: DEFAULT_MIN_PREMIUM_BY_UNDERLYING[underlying]
  }));
  const [feeRateState, setFeeRateState] = useState(() => ({
    custom: false,
    value: EXCHANGE_DEFAULT_FEES[exchange].fee_rate
  }));
  const [feeCapState, setFeeCapState] = useState(() => ({
    custom: false,
    value: EXCHANGE_DEFAULT_FEES[exchange].fee_cap_ratio
  }));
  const draftEditedRef = useRef({
    fee_rate: false,
    fee_cap_ratio: false,
    min_premium_usdt: false
  });

  const [form] = Form.useForm<FormValues>();
  const [filterError, setFilterError] = useState<string | null>(null);
  const [showAll, setShowAll] = useState(false);
  const [snapshot, setSnapshot] = useState<KeyedSnapshot | null>(null);
  const snapshotRef = useRef<KeyedSnapshot | null>(null);
  const [loading, setLoading] = useState(false);
  const [errorState, setErrorState] = useState<{ queryKey: string; message: string } | null>(null);

  const prevUnderlyingRef = useRef<RadarUnderlying>(underlying);
  const prevExchangeRef = useRef<RadarExchange>(exchange);
  const forceNonceRef = useRef(forceRefreshNonce);
  const autoNonceRef = useRef(autoRefreshNonce);
  const activeRequestRef = useRef<InFlightRequest | null>(null);

  // 原子派生当前 (exchange, underlying) 的完整有效参数，切币种/交易所首帧即发干净请求。
  const effectiveFilters = useMemo<SellCallFilters>(() => ({
    ...baseFilters,
    holding_qty: holdingQtyByUnderlying[underlying],
    target_sell_price: priceTargets.underlying === underlying ? priceTargets.target_sell_price : null,
    cost_basis_price: priceTargets.underlying === underlying ? priceTargets.cost_basis_price : null,
    min_premium_usdt: minPremiumState.custom ? minPremiumState.value : DEFAULT_MIN_PREMIUM_BY_UNDERLYING[underlying],
    fee_rate: feeRateState.custom ? feeRateState.value : EXCHANGE_DEFAULT_FEES[exchange].fee_rate,
    fee_cap_ratio: feeCapState.custom ? feeCapState.value : EXCHANGE_DEFAULT_FEES[exchange].fee_cap_ratio
  }), [baseFilters, exchange, feeCapState, feeRateState, holdingQtyByUnderlying, minPremiumState, priceTargets, underlying]);

  // 切换币种时同步表单：切换至对应币种持仓、清空目标价与成本价，并仅同步未手改的最小权利金。
  useEffect(() => {
    if (prevUnderlyingRef.current === underlying) return;
    prevUnderlyingRef.current = underlying;
    setPriceTargets({ underlying, target_sell_price: null, cost_basis_price: null });
    const formPatch: Partial<FormValues> = {
      holding_qty: holdingQtyByUnderlying[underlying],
      target_sell_price: null,
      cost_basis_price: null
    };
    if (!minPremiumState.custom && !draftEditedRef.current.min_premium_usdt) {
      formPatch.min_premium_usdt = DEFAULT_MIN_PREMIUM_BY_UNDERLYING[underlying];
    }
    form.setFieldsValue(formPatch);
    setFilterError(null);
  }, [form, holdingQtyByUnderlying, minPremiumState.custom, underlying]);

  // 切换交易所时，仅将未手改且未编辑草稿的费率/上限同步为目标所默认值。
  useEffect(() => {
    if (prevExchangeRef.current === exchange) return;
    prevExchangeRef.current = exchange;
    const nextFee = EXCHANGE_DEFAULT_FEES[exchange];
    const formPatch: Partial<FormValues> = {};
    if (!feeRateState.custom && !draftEditedRef.current.fee_rate) {
      formPatch.fee_rate = Number((nextFee.fee_rate * 100).toFixed(10));
    }
    if (!feeCapState.custom && !draftEditedRef.current.fee_cap_ratio) {
      formPatch.fee_cap_ratio = Number((nextFee.fee_cap_ratio * 100).toFixed(10));
    }
    if (Object.keys(formPatch).length > 0) {
      form.setFieldsValue(formPatch);
    }
    setFilterError(null);
  }, [exchange, feeCapState.custom, feeRateState.custom, form]);

  const queryKey = useMemo(
    () => JSON.stringify({ exchange, underlying, ...effectiveFilters }),
    [effectiveFilters, exchange, underlying]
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
      const data = await scanOptionsRadarSellCall(
        {
          exchange,
          underlying,
          ...effectiveFilters,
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
      const nextSnapshot = { queryKey: requestKey, data };
      snapshotRef.current = nextSnapshot;
      setSnapshot(nextSnapshot);
      onMarketMeta?.({
        exchange,
        underlying,
        indexPrice: data.index_price > 0 ? data.index_price : null,
        asOfMs: data.as_of_ms,
        indexTimeMs: data.index_time_ms,
        stale: data.stale
      });
    } catch (cause) {
      if (
        !controller.signal.aborted
        && activeRequestRef.current?.controller === controller
        && latestQueryKeyRef.current === requestKey
      ) {
        setErrorState({
          queryKey: requestKey,
          message: cause instanceof Error ? cause.message : "扫描卖 Call 备兑行情失败"
        });
      }
    } finally {
      if (activeRequestRef.current?.controller === controller) {
        activeRequestRef.current = null;
        setLoading(false);
      }
    }
  }, [effectiveFilters, exchange, onMarketMeta, queryKey, underlying]);

  // 严格懒加载：仅当 Tab 激活且当前查询键尚未加载时才发起请求。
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

  function submitFilters(values: FormValues) {
    const nextHoldingQty = roundDecimal12(values.holding_qty);
    const nextTargetSellPrice = values.target_sell_price == null ? null : roundDecimal12(values.target_sell_price);
    const nextCostBasisPrice = values.cost_basis_price == null ? null : roundDecimal12(values.cost_basis_price);
    const nextMinPremium = roundDecimal12(values.min_premium_usdt);
    const nextFeeRate = Number((values.fee_rate / 100).toFixed(12));
    const nextFeeCap = Number((values.fee_cap_ratio / 100).toFixed(12));

    if (nextHoldingQty <= 0) {
      setFilterError("持有标的币数必须大于 0。");
      return;
    }
    if (values.min_dte_days > values.max_dte_days || values.min_abs_delta > values.max_abs_delta) {
      setFilterError("到期天数与 |Delta| 的下限须小于或等于上限。");
      return;
    }
    setHoldingQtyByUnderlying((prev) => ({ ...prev, [underlying]: nextHoldingQty }));
    setPriceTargets({
      underlying,
      target_sell_price: nextTargetSellPrice,
      cost_basis_price: nextCostBasisPrice
    });
    if (draftEditedRef.current.min_premium_usdt || Math.abs(nextMinPremium - effectiveFilters.min_premium_usdt) >= 1e-12) {
      setMinPremiumState({ custom: true, value: nextMinPremium });
    }
    if (draftEditedRef.current.fee_rate || Math.abs(nextFeeRate - effectiveFilters.fee_rate) >= 1e-12) {
      setFeeRateState({ custom: true, value: nextFeeRate });
    }
    if (draftEditedRef.current.fee_cap_ratio || Math.abs(nextFeeCap - effectiveFilters.fee_cap_ratio) >= 1e-12) {
      setFeeCapState({ custom: true, value: nextFeeCap });
    }
    draftEditedRef.current = { fee_rate: false, fee_cap_ratio: false, min_premium_usdt: false };
    setBaseFilters((prev) => ({
      ...prev,
      min_dte_days: values.min_dte_days,
      max_dte_days: values.max_dte_days,
      only_major_expiries: values.only_major_expiries,
      max_spread_pct: roundDecimal12(values.max_spread_pct),
      min_abs_delta: values.min_abs_delta,
      max_abs_delta: values.max_abs_delta,
      otm_only: values.otm_only
    }));
    setFilterError(null);
  }

  function restoreDefaults() {
    const defaults = makeDefaultFilters(exchange, underlying);
    setBaseFilters(defaultBaseFilters);
    setHoldingQtyByUnderlying((prev) => ({ ...prev, [underlying]: 1 }));
    setPriceTargets({ underlying, target_sell_price: null, cost_basis_price: null });
    setMinPremiumState({ custom: false, value: defaults.min_premium_usdt });
    setFeeRateState({ custom: false, value: defaults.fee_rate });
    setFeeCapState({ custom: false, value: defaults.fee_cap_ratio });
    draftEditedRef.current = { fee_rate: false, fee_cap_ratio: false, min_premium_usdt: false };
    form.setFieldsValue(toFormValues(defaults));
    setFilterError(null);
  }

  const activeScan = snapshot?.queryKey === queryKey ? snapshot.data : null;
  const error = errorState?.queryKey === queryKey ? errorState.message : null;
  const isInverse = activeScan?.settlement_type === "inverse" || exchange === "okx";
  const quoteCurrency = activeScan?.quote_currency ?? (isInverse ? underlying : "USDT");
  const contractsBySymbol = useMemo(
    () => new Map(activeScan?.contracts.map((item) => [item.symbol, item])),
    [activeScan]
  );
  const eligible = useMemo(() => activeScan?.contracts.filter((c) => c.meets_filter) ?? [], [activeScan]);
  const allOrdered = useMemo(() => {
    if (!activeScan) return [];
    return [...activeScan.contracts].sort((a, b) => Number(b.meets_filter) - Number(a.meets_filter) || b.score - a.score);
  }, [activeScan]);

  const selectContract = useCallback((contract: CallContract) => {
    if (!activeScan) return;
    onOpenDepth(buildCallDepthTarget(contract, activeScan));
  }, [activeScan, onOpenDepth]);

  const columns: ColumnsType<CallContract> = [
    {
      title: "合约",
      dataIndex: "symbol",
      render: (symbol: string, row) => (
        <div className="options-radar-symbol-cell">
          <Button
            type="link"
            size="small"
            className="options-put-contract-button"
            onClick={(event) => { event.stopPropagation(); selectContract(row); }}
          >
            {symbol}
          </Button>
          {isInverse && row.native_premium != null && (
            <Typography.Text type="secondary" className="options-radar-subtext">
              原生 {formatOptionNumber(row.native_premium, 4)} {quoteCurrency}
            </Typography.Text>
          )}
        </div>
      )
    },
    {
      title: "到期 / 剩余天数",
      render: (_, row) => `${row.expiry_date} / ${formatOptionNumber(row.dte_days)}`
    },
    {
      title: "综合评分",
      dataIndex: "score",
      align: "right",
      defaultSortOrder: "descend",
      sorter: (a, b) => a.score - b.score,
      render: (value: number) => formatOptionNumber(value, 1)
    },
    {
      title: "静态净年化",
      dataIndex: "static_net_apr_pct",
      align: "right",
      sorter: (a, b) => (a.static_net_apr_pct ?? -Infinity) - (b.static_net_apr_pct ?? -Infinity),
      render: (value: number | null) => formatOptionPercent(value)
    },
    {
      title: "行权综合年化",
      dataIndex: "exercised_apr_pct",
      align: "right",
      sorter: (a, b) => (a.exercised_apr_pct ?? -Infinity) - (b.exercised_apr_pct ?? -Infinity),
      render: (value: number | null) => formatOptionPercent(value)
    },
    {
      title: "资金日薪（USDT）",
      dataIndex: "capital_daily_yield_usdt",
      align: "right",
      sorter: (a, b) => (a.capital_daily_yield_usdt ?? -Infinity) - (b.capital_daily_yield_usdt ?? -Infinity),
      render: (value: number | null) => formatOptionNumber(value)
    },
    {
      title: "有效止盈价（USDT）",
      dataIndex: "effective_sell_price",
      align: "right",
      render: (value: number | null) => formatOptionNumber(value)
    },
    {
      title: "上行空间",
      dataIndex: "upside_room_pct",
      align: "right",
      render: (value: number | null) => formatOptionPercent(value)
    },
    {
      title: "相对成本止盈率",
      dataIndex: "cost_basis_profit_pct",
      align: "right",
      render: (value: number | null) => formatOptionPercent(value)
    },
    {
      title: "可卖张数 / 覆盖币数",
      align: "right",
      render: (_, row) => `${formatOptionQty(row.sell_qty)} / ${formatOptionNumber(row.covered_underlying_qty, 4)} ${underlying}`
    },
    {
      title: "IV",
      dataIndex: "mark_iv",
      align: "right",
      render: (value: number | null) => formatOptionVolatility(value)
    },
    {
      title: "Skew",
      dataIndex: "skew_abs",
      align: "right",
      render: (value: number | null) => formatOptionPoints(value)
    },
    {
      title: "|Delta|",
      dataIndex: "abs_delta",
      align: "right",
      render: (value: number | null) => formatOptionNumber(value, 4)
    },
    {
      title: "信号",
      render: (_, row) => (
        <Space size={[4, 4]} wrap>
          {!row.meets_filter && <Tag>未通过筛选</Tag>}
          {effectiveFilters.target_sell_price != null && row.meets_target_price && (
            <Tag className="options-put-signal">满足止盈价</Tag>
          )}
          {row.fee_cap_applied && <Tag className="options-put-signal">手续费触顶</Tag>}
          {row.flags.map((flag) => <Tag key={flag}>{callFlagLabels[flag] ?? flag}</Tag>)}
        </Space>
      )
    }
  ];

  return (
    <div className="options-put-pane" aria-label="卖 Call 备兑工作区">
      <Card size="small" className="options-put-workbench">
        <div className="options-put-decision-controls">
          <div className="options-put-control">
            <Typography.Text type="secondary">定价口径</Typography.Text>
            <Segmented<OptionsPutBasis>
              aria-label="备兑定价口径"
              options={[
                { value: "bid", label: "买一 Bid" },
                { value: "mid", label: "中间价 Mid" },
                { value: "mark", label: "标记价 Mark" }
              ]}
              value={effectiveFilters.price_basis}
              onChange={(price_basis) => setBaseFilters((prev) => ({ ...prev, price_basis }))}
            />
          </div>
          {loading && <Space><Spin size="small" /><Typography.Text type="secondary">正在扫描卖 Call 行情…</Typography.Text></Space>}
        </div>

        <Form<FormValues>
          name="sell-call-filters"
          form={form}
          layout="vertical"
          initialValues={toFormValues(effectiveFilters)}
          onFinish={submitFilters}
          onFinishFailed={() => setFilterError("请检查持仓数量与高级筛选数值范围。")}
          onValuesChange={(changedValues) => {
            setFilterError(null);
            if ("fee_rate" in changedValues) draftEditedRef.current.fee_rate = true;
            if ("fee_cap_ratio" in changedValues) draftEditedRef.current.fee_cap_ratio = true;
            if ("min_premium_usdt" in changedValues) draftEditedRef.current.min_premium_usdt = true;
          }}
        >
          <div className="options-put-core-filters">
            <Form.Item<FormValues>
              name="holding_qty"
              label={`持有标的币数（${underlying}）`}
              rules={[{ required: true, message: "请输入持有标的币数" }]}
            >
              <InputNumber min={0.0001} step={0.1} />
            </Form.Item>
            <Form.Item<FormValues> name="target_sell_price" label="心理目标止盈卖价（USDT）">
              <InputNumber min={0.0001} step={100} placeholder="选填，不填则不限" />
            </Form.Item>
            <Form.Item<FormValues> name="cost_basis_price" label="持仓成本均价（USDT）">
              <InputNumber min={0.0001} step={100} placeholder="选填，计算相对成本止盈率" />
            </Form.Item>
            <Form.Item className="options-put-apply">
              <Button type="primary" htmlType="submit">应用筛选</Button>
            </Form.Item>
          </div>
          <Collapse
            size="small"
            items={[
              {
                key: "advanced",
                label: "备兑高级筛选",
                forceRender: true,
                children: (
                  <>
                    <div className="options-put-advanced-grid">
                      <Form.Item<FormValues> name="min_dte_days" label="最短到期天数" rules={[{ required: true }]}>
                        <InputNumber min={0} step={1} />
                      </Form.Item>
                      <Form.Item<FormValues> name="max_dte_days" label="最长到期天数" rules={[{ required: true }]}>
                        <InputNumber min={0.1} step={1} />
                      </Form.Item>
                      <Form.Item<FormValues> name="max_spread_pct" label="点差上限（%）" rules={[{ required: true }]}>
                        <InputNumber min={0} max={100} step={0.1} />
                      </Form.Item>
                      <Form.Item<FormValues> name="min_premium_usdt" label="最小单币权利金（USD/币）" rules={[{ required: true }]}>
                        <InputNumber min={0} step={10} />
                      </Form.Item>
                      <Form.Item<FormValues> name="min_abs_delta" label="|Delta| 下限" rules={[{ required: true }]}>
                        <InputNumber min={0} max={1} step={0.01} />
                      </Form.Item>
                      <Form.Item<FormValues> name="max_abs_delta" label="|Delta| 上限" rules={[{ required: true }]}>
                        <InputNumber min={0} max={1} step={0.01} />
                      </Form.Item>
                      <Form.Item<FormValues> name="fee_rate" label="交易费率（%）" rules={[{ required: true }]}>
                        <InputNumber min={0} max={100} step={0.001} />
                      </Form.Item>
                      <Form.Item<FormValues> name="fee_cap_ratio" label="手续费上限（%）" rules={[{ required: true }]}>
                        <InputNumber min={0} max={100} step={0.5} />
                      </Form.Item>
                    </div>
                    <Space size={[16, 8]} wrap>
                      <Form.Item name="only_major_expiries" valuePropName="checked" noStyle>
                        <Checkbox>仅看周五/月底/季度主力到期日</Checkbox>
                      </Form.Item>
                      <Form.Item name="otm_only" valuePropName="checked" noStyle>
                        <Checkbox>仅虚值 Call</Checkbox>
                      </Form.Item>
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

      {activeScan?.settlement_notice && (
        <Alert
          type={isInverse ? "info" : "warning"}
          showIcon
          message={isInverse ? "OKX 币本位备兑口径说明" : "Binance USDT 备兑保证金提醒"}
          description={activeScan.settlement_notice}
        />
      )}

      {!!activeScan?.partial_warnings.length && (
        <Collapse
          size="small"
          items={[{
            key: "warnings",
            label: `部分行情提示（${activeScan.partial_warnings.length}）`,
            children: (
              <ul className="options-put-notes">
                {activeScan.partial_warnings.map((w, idx) => <li key={idx}>{w}</li>)}
              </ul>
            )
          }]}
        />
      )}

      {activeScan && (
        <SellCallRecommendations
          recommendations={activeScan.recommendations}
          underlying={activeScan.underlying}
          quoteCurrency={quoteCurrency}
          isInverse={isInverse}
          onSelect={selectContract}
        />
      )}

      <Card size="small" className="options-put-views">
        <Tabs
          items={[
            {
              key: "list",
              label: "优选列表",
              children: (
                <section className="options-put-pane" aria-label="卖 Call 优选合约">
                  <div className="options-put-pane-toolbar">
                    <Checkbox checked={showAll} onChange={(e) => setShowAll(e.target.checked)}>
                      同时查看未通过筛选的合约
                    </Checkbox>
                    {activeScan && (
                      <Typography.Text type="secondary">
                        通过 {eligible.length} / {activeScan.contracts.length} 份合约 · 持有 {formatOptionNumber(activeScan.holding_qty, 4)} {activeScan.underlying}
                      </Typography.Text>
                    )}
                    {activeScan && activeScan.term_structure.length > 0 && (
                      <Typography.Text type="secondary">
                        30D ATM IV {formatOptionVolatility(activeScan.anchor_30d_atm_iv)}
                      </Typography.Text>
                    )}
                  </div>
                  <Table<CallContract>
                    size="small"
                    rowKey="symbol"
                    columns={columns}
                    dataSource={showAll ? allOrdered : eligible}
                    pagination={{ defaultPageSize: 12, pageSizeOptions: [12, 24, 48], showSizeChanger: true }}
                    scroll={{ x: "max-content" }}
                    locale={{ emptyText: loading ? "正在扫描卖 Call 行情…" : "暂无符合条件的备兑合约" }}
                    onRow={(row) => ({ onClick: () => selectContract(row), className: "options-put-contract-row" })}
                  />
                </section>
              )
            },
            {
              key: "matrix",
              label: "跨到期热力矩阵",
              children: (
                <SellCallMatrix
                  matrix={activeScan?.matrix}
                  onSelect={(symbol) => {
                    const found = contractsBySymbol.get(symbol);
                    if (found) selectContract(found);
                  }}
                />
              )
            }
          ]}
        />
      </Card>
    </div>
  );
}
