import {
  Alert, Button, Card, Checkbox, Collapse, Form, InputNumber, Segmented, Space, Spin,
  Table, Tag, Tooltip, Typography
} from "antd";
import type { ColumnsType } from "antd/es/table";
import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  EXCHANGE_DEFAULT_FEES,
  scanOptionsRadarBuy,
  type BuyBasis,
  type BuyContract,
  type BuyMode,
  type BuyRecommendation,
  type BuyScanParams,
  type BuyScanResponse,
  type DebitSpreadCandidate,
  type Direction,
  type RadarExchange,
  type RadarUnderlying
} from "../../api/optionsRadar";
import {
  formatOptionNumber,
  formatOptionPercent,
  formatOptionPoints,
  formatOptionQty,
  formatOptionVolatility
} from "../optionsPut/OptionsPutRecommendations";
import type { RadarDepthTarget } from "./RadarDepthDrawer";

export interface BuyOptionsTabProps {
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

interface BuyBaseFilters {
  mode: BuyMode;
  direction: Direction;
  price_basis: BuyBasis;
  budget_usdt: number;
  horizon_days: number | null;
  min_dte_days: number;
  max_dte_days: number;
  only_major_expiries: boolean;
  max_spread_pct: number;
  min_abs_delta: number;
  max_abs_delta: number;
  otm_only: boolean;
}

interface BuyFilters extends BuyBaseFilters {
  holding_qty: number;
  target_price: number | null;
  fee_rate: number;
  fee_cap_ratio: number;
}

type BuyFormValues = Omit<BuyFilters, "mode" | "direction" | "price_basis">;
type KeyedSnapshot = { queryKey: string; data: BuyScanResponse };
type InFlightRequest = { key: string; controller: AbortController };

const scenarioProfiles = [
  { key: "high_winrate", label: "高胜率稳健" },
  { key: "balanced", label: "均衡赔率" },
  { key: "high_convexity", label: "高倍凸性" }
] as const;

const hedgeProfiles = [
  { key: "tight_shield", label: "贴身防护" },
  { key: "balanced_shield", label: "均衡保险" },
  { key: "tail_insurance", label: "极端尾部险" }
] as const;

const spreadProfiles = [
  { key: "high_winrate", label: "高胜率" },
  { key: "balanced", label: "均衡" },
  { key: "high_rr", label: "高盈亏比" }
] as const;

const scenarioScoreLabels: Record<string, string> = {
  payoff: "赔率",
  reachability: "可达性",
  vol: "低波动率",
  theta: "时间衰减",
  liquidity: "流动性"
};

const hedgeScoreLabels: Record<string, string> = {
  cost: "保费成本",
  protection: "减亏防护",
  vol: "低波动率",
  liquidity: "流动性与覆盖"
};

const buyFlagLabels: Record<string, string> = {
  NO_ASK: "无卖一",
  NO_BID: "无买一",
  NEAR_EXPIRY: "临到期",
  CROSSED_BOOK: "盘口倒挂",
  NO_IV: "无 IV"
};

function roundDecimal12(value: number): number {
  return Number(value.toFixed(12));
}

const defaultBuyBaseFilters: BuyBaseFilters = {
  mode: "scenario",
  direction: "bullish",
  price_basis: "ask",
  budget_usdt: 2000,
  horizon_days: null,
  min_dte_days: 7,
  max_dte_days: 60,
  only_major_expiries: false,
  max_spread_pct: 8,
  min_abs_delta: 0.10,
  max_abs_delta: 0.65,
  otm_only: false
};

function makeDefaultBuyFilters(exchange: RadarExchange): BuyFilters {
  const fees = EXCHANGE_DEFAULT_FEES[exchange];
  return {
    ...defaultBuyBaseFilters,
    holding_qty: 1,
    target_price: null,
    fee_rate: fees.fee_rate,
    fee_cap_ratio: fees.fee_cap_ratio
  };
}

function toBuyFormValues(filters: BuyFilters): BuyFormValues {
  return {
    budget_usdt: filters.budget_usdt,
    holding_qty: filters.holding_qty,
    target_price: filters.target_price,
    horizon_days: filters.horizon_days,
    min_dte_days: filters.min_dte_days,
    max_dte_days: filters.max_dte_days,
    only_major_expiries: filters.only_major_expiries,
    max_spread_pct: filters.max_spread_pct,
    min_abs_delta: filters.min_abs_delta,
    max_abs_delta: filters.max_abs_delta,
    otm_only: filters.otm_only,
    fee_rate: Number((filters.fee_rate * 100).toFixed(10)),
    fee_cap_ratio: Number((filters.fee_cap_ratio * 100).toFixed(10))
  };
}

function formatSignedNumber(value: number | null | undefined, digits = 2): string {
  if (value == null || !Number.isFinite(value)) return "—";
  return `${value > 0 ? "+" : ""}${formatOptionNumber(value, digits)}`;
}

function formatSignedPct(value: number | null | undefined, digits = 2): string {
  if (value == null || !Number.isFinite(value)) return "—";
  return `${value > 0 ? "+" : ""}${formatOptionNumber(value, digits)}%`;
}

function formatMultiple(value: number | null | undefined): string {
  if (value == null || !Number.isFinite(value)) return "—";
  return `${formatOptionNumber(value, 2)}x`;
}

function buildBuyContractDepthTarget(contract: BuyContract, scan: BuyScanResponse): RadarDepthTarget {
  const isInverse = scan.settlement_type === "inverse" || scan.quote_currency !== "USDT";
  const quoteUnit = scan.quote_currency;
  const usdUnitLabel = isInverse ? "≈ USD" : "USDT";
  return {
    exchange: scan.exchange,
    underlying: scan.underlying,
    symbol: contract.symbol,
    side: contract.side,
    orderSide: "buy",
    orderQty: contract.buy_qty,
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
        title: "买方成本与收益口径",
        items: [
          { key: "ask-bid", label: `卖一 / 买一（${usdUnitLabel}）`, value: `${formatOptionNumber(contract.ask, 12)} / ${formatOptionNumber(contract.bid, 12)}` },
          { key: "cost", label: `单张含费成本（${usdUnitLabel}）`, value: formatOptionNumber(contract.cost_per_contract, 8) },
          ...(isInverse ? [{
            key: "native-cost",
            label: `单张含费成本（${quoteUnit}）`,
            value: formatOptionNumber(contract.native_cost_per_contract, 8)
          }] : []),
          { key: "qty", label: "可买张数 / 总支出", value: `${formatOptionQty(contract.buy_qty)} 张 / ${formatOptionNumber(contract.total_cost_usdt)} USDT` },
          { key: "breakeven", label: "盈亏平衡 / 需变动", value: `${formatOptionNumber(contract.breakeven_price)} USDT (${formatOptionPercent(contract.required_move_pct)})` },
          ...(scan.mode === "scenario" ? [
            { key: "target-roi", label: "到期赔率 / ROI", value: `${formatMultiple(contract.target_payoff_multiple)} / ${formatSignedPct(contract.target_roi_pct)}` },
            { key: "target-pnl", label: "整仓情景盈亏（USDT）", value: formatSignedNumber(contract.target_total_pnl_usdt) }
          ] : [
            { key: "coverage", label: "覆盖币数 / 覆盖率", value: `${formatOptionNumber(contract.covered_underlying_qty, 4)} ${scan.underlying} (${formatOptionPercent(contract.coverage_ratio == null ? null : contract.coverage_ratio * 100, 1)})` },
            { key: "floor", label: "免赔额 / 理论保底价", value: `${formatOptionPercent(contract.deductible_pct)} / ${formatOptionNumber(contract.floor_price)} USDT` }
          ])
        ]
      },
      {
        title: "Greeks 与波动率",
        items: [
          { key: "delta", label: "Delta / 弹性杠杆", value: `${formatOptionNumber(contract.delta, 6)} / ${formatMultiple(contract.elasticity)}` },
          { key: "theta", label: "Theta / 日变化%", value: `${formatOptionNumber(contract.theta, 6)} / ${formatSignedPct(contract.theta_decay_pct_per_day)}` },
          { key: "gamma", label: "Gamma / Vega", value: `${formatOptionNumber(contract.gamma, 8)} / ${formatOptionNumber(contract.vega, 6)}` },
          { key: "iv", label: "标记 IV / Skew", value: `${formatOptionVolatility(contract.mark_iv)} / ${formatOptionPoints(contract.skew_abs)}` }
        ]
      }
    ]
  };
}

function buildSpreadLegDepthTarget(
  spread: DebitSpreadCandidate,
  leg: "long" | "short",
  scan: BuyScanResponse
): RadarDepthTarget {
  const isLong = leg === "long";
  const isInverse = scan.settlement_type === "inverse" || spread.quote_currency !== "USDT";
  const quoteUnit = spread.quote_currency;
  const usdUnitLabel = isInverse ? "≈ USD" : "USDT";
  return {
    exchange: scan.exchange,
    underlying: scan.underlying,
    symbol: isLong ? spread.long_symbol : spread.short_symbol,
    side: spread.side,
    orderSide: isLong ? "buy" : "sell",
    orderQty: spread.qty,
    settlementNotice: scan.settlement_notice,
    expiryDate: spread.expiry_date,
    dteDays: spread.dte_days,
    unit: spread.unit,
    quoteCurrency: spread.quote_currency,
    settleCurrency: scan.settle_currency,
    settlementType: scan.settlement_type,
    autoLoadDepth: true,
    sections: [
      {
        title: `借方价差 · ${isLong ? "买腿（扫卖盘）" : "卖腿（扫买盘）"}`,
        items: [
          { key: "pair", label: "所属价差组合", value: `买 ${spread.long_symbol} / 卖 ${spread.short_symbol}` },
          { key: "leg-price", label: isLong ? `买腿卖一（${usdUnitLabel}）` : `卖腿买一（${usdUnitLabel}）`, value: formatOptionNumber(isLong ? spread.long_ask : spread.short_bid, 8) },
          ...(isInverse ? [{
            key: "native-leg",
            label: `原生报价（${quoteUnit}）`,
            value: formatOptionNumber(isLong ? spread.native_long_ask : spread.native_short_bid, 6)
          }] : []),
          { key: "spread-net", label: "组合净成本 / 最大盈利", value: `${formatOptionNumber(spread.net_cost_per_contract)} / ${formatOptionNumber(spread.max_profit_per_contract)} USDT` },
          { key: "rr", label: "组合盈亏比 / 省成本", value: `${formatMultiple(spread.reward_risk_ratio)} / ${formatOptionPercent(spread.cost_saving_pct)}` }
        ]
      }
    ]
  };
}

function ScenarioRecommendations({
  recommendations,
  hasHorizon,
  onSelect
}: {
  recommendations: Record<string, BuyRecommendation>;
  hasHorizon: boolean;
  onSelect: (contract: BuyContract) => void;
}) {
  return (
    <section aria-label="情景反推三档推荐" className="options-put-recommendations">
      {scenarioProfiles.map(({ key, label }) => {
        const rec = recommendations[key];
        const contract = rec?.contract;
        return (
          <Card
            size="small"
            key={key}
            title={label}
            extra={contract ? <Tag className="options-put-signal">命中</Tag> : <Tag>无命中</Tag>}
          >
            {contract && (
              <>
                <div className="options-put-recommendation-contract">
                  <Button type="link" size="small" onClick={() => onSelect(contract)}>
                    {contract.symbol}
                  </Button>
                  <Tooltip
                    trigger={["hover", "focus"]}
                    title={Object.entries(scenarioScoreLabels).map(([scoreKey, name]) => (
                      <div key={scoreKey}>{name} {formatOptionNumber(contract.score_components[scoreKey])} / 100</div>
                    ))}
                  >
                    <Button type="default" size="small" aria-label={`${label}评分拆解`}>
                      {formatOptionNumber(contract.score, 1)} 分
                    </Button>
                  </Tooltip>
                </div>
                <dl className="options-put-metrics">
                  <div><dt>含费成本 / 张</dt><dd>{formatOptionNumber(contract.cost_per_contract)} U</dd></div>
                  <div><dt>可买张数</dt><dd>{formatOptionQty(contract.buy_qty)}</dd></div>
                  <div><dt>盈亏平衡</dt><dd>{formatOptionNumber(contract.breakeven_price)} U</dd></div>
                  <div><dt>到期赔率 / ROI</dt><dd>{formatMultiple(contract.target_payoff_multiple)} / {formatSignedPct(contract.target_roi_pct)}</dd></div>
                  <div><dt>整仓情景盈亏</dt><dd>{formatSignedNumber(contract.target_total_pnl_usdt)} U</dd></div>
                  {hasHorizon ? (
                    <div><dt>提前到达 BS ROI</dt><dd>{formatSignedPct(contract.horizon_roi_pct)}</dd></div>
                  ) : (
                    <div><dt>弹性杠杆 / 日 Theta</dt><dd>{formatMultiple(contract.elasticity)} / {formatSignedPct(contract.theta_decay_pct_per_day)}</dd></div>
                  )}
                </dl>
              </>
            )}
            <Typography.Text type="secondary">{rec?.note ?? "暂无推荐数据"}</Typography.Text>
          </Card>
        );
      })}
    </section>
  );
}

function HedgeRecommendations({
  recommendations,
  underlying,
  onSelect
}: {
  recommendations: Record<string, BuyRecommendation>;
  underlying: string;
  onSelect: (contract: BuyContract) => void;
}) {
  return (
    <section aria-label="现货保险三档防护推荐" className="options-put-recommendations">
      {hedgeProfiles.map(({ key, label }) => {
        const rec = recommendations[key];
        const contract = rec?.contract;
        return (
          <Card
            size="small"
            key={key}
            title={label}
            extra={contract ? <Tag className="options-put-signal">命中</Tag> : <Tag>无命中</Tag>}
          >
            {contract && (
              <>
                <div className="options-put-recommendation-contract">
                  <Button type="link" size="small" onClick={() => onSelect(contract)}>
                    {contract.symbol}
                  </Button>
                  <Tooltip
                    trigger={["hover", "focus"]}
                    title={Object.entries(hedgeScoreLabels).map(([scoreKey, name]) => (
                      <div key={scoreKey}>{name} {formatOptionNumber(contract.score_components[scoreKey])} / 100</div>
                    ))}
                  >
                    <Button type="default" size="small" aria-label={`${label}评分拆解`}>
                      {formatOptionNumber(contract.score, 1)} 分
                    </Button>
                  </Tooltip>
                </div>
                <dl className="options-put-metrics">
                  <div>
                    <dt>实际覆盖</dt>
                    <dd>
                      {formatOptionNumber(contract.covered_underlying_qty, 4)} {underlying} ({formatOptionPercent(contract.coverage_ratio == null ? null : contract.coverage_ratio * 100, 1)})
                    </dd>
                  </div>
                  <div><dt>保费% / 年化</dt><dd>{formatOptionPercent(contract.insurance_cost_pct)} / {formatOptionPercent(contract.insurance_apr_pct)}</dd></div>
                  <div><dt>免赔额% / 保底价</dt><dd>{formatOptionPercent(contract.deductible_pct)} / {formatOptionNumber(contract.floor_price)} U</dd></div>
                  <div>
                    <dt>暴跌 30% 对比</dt>
                    <dd>{formatSignedPct(contract.hedged_pnl_down_30_pct)} vs {formatSignedPct(contract.unhedged_pnl_down_30_pct)}</dd>
                  </div>
                </dl>
              </>
            )}
            <Typography.Text type="secondary">{rec?.note ?? "暂无防护推荐"}</Typography.Text>
          </Card>
        );
      })}
    </section>
  );
}

function SpreadRecommendations({
  recommendations,
  isInverse,
  onInspectLeg
}: {
  recommendations: Record<string, BuyRecommendation>;
  isInverse: boolean;
  onInspectLeg: (spread: DebitSpreadCandidate, leg: "long" | "short") => void;
}) {
  return (
    <section aria-label="借方价差三档组合推荐" className="options-put-recommendations">
      {spreadProfiles.map(({ key, label }) => {
        const rec = recommendations[key];
        const spread = rec?.spread;
        return (
          <Card
            size="small"
            key={key}
            title={label}
            extra={spread ? <Tag className="options-put-signal">{formatOptionNumber(spread.score, 1)} 分</Tag> : <Tag>无命中</Tag>}
          >
            {spread && (
              <>
                <div className="options-radar-spread-legs">
                  <Typography.Text strong>买 {spread.long_symbol}</Typography.Text>
                  <Typography.Text type="secondary">卖 {spread.short_symbol}</Typography.Text>
                  <Space size={6} wrap>
                    <Button size="small" onClick={() => onInspectLeg(spread, "long")}>买腿盘口</Button>
                    <Button size="small" onClick={() => onInspectLeg(spread, "short")}>卖腿盘口</Button>
                  </Space>
                </div>
                <dl className="options-put-metrics">
                  <div>
                    <dt>净成本（最大亏损）</dt>
                    <dd>
                      {formatOptionNumber(spread.net_cost_per_contract)} U
                      {isInverse && spread.native_net_cost_per_contract != null
                        ? ` (${formatOptionNumber(spread.native_net_cost_per_contract, 6)} ${spread.quote_currency})`
                        : ""}
                    </dd>
                  </div>
                  <div><dt>最大净盈利 / 盈亏比</dt><dd>{formatOptionNumber(spread.max_profit_per_contract)} U · {formatMultiple(spread.reward_risk_ratio)}</dd></div>
                  <div><dt>省成本% / 目标 ROI</dt><dd>{formatOptionPercent(spread.cost_saving_pct)} / {formatSignedPct(spread.target_roi_pct)}</dd></div>
                  <div><dt>盈亏平衡 / 需变动</dt><dd>{formatOptionNumber(spread.breakeven_price)} U ({formatOptionPercent(spread.required_move_pct)})</dd></div>
                </dl>
              </>
            )}
            <Typography.Text type="secondary">{rec?.note ?? "暂无价差组合推荐"}</Typography.Text>
          </Card>
        );
      })}
    </section>
  );
}

export function BuyOptionsTab({
  exchange,
  underlying,
  active,
  forceRefreshNonce,
  autoRefreshNonce,
  onOpenDepth,
  onMarketMeta
}: BuyOptionsTabProps) {
  const [baseFilters, setBaseFilters] = useState<BuyBaseFilters>(defaultBuyBaseFilters);
  const [holdingQtyByUnderlying, setHoldingQtyByUnderlying] = useState<Record<RadarUnderlying, number>>({
    BTC: 1,
    ETH: 1
  });
  const [targetPriceState, setTargetPriceState] = useState<{
    underlying: RadarUnderlying;
    value: number | null;
  }>(() => ({
    underlying,
    value: null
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
    fee_cap_ratio: false
  });

  const [form] = Form.useForm<BuyFormValues>();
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
  const effectiveFilters = useMemo<BuyFilters>(() => ({
    ...baseFilters,
    holding_qty: holdingQtyByUnderlying[underlying],
    target_price: targetPriceState.underlying === underlying ? targetPriceState.value : null,
    fee_rate: feeRateState.custom ? feeRateState.value : EXCHANGE_DEFAULT_FEES[exchange].fee_rate,
    fee_cap_ratio: feeCapState.custom ? feeCapState.value : EXCHANGE_DEFAULT_FEES[exchange].fee_cap_ratio
  }), [baseFilters, exchange, feeCapState, feeRateState, holdingQtyByUnderlying, targetPriceState, underlying]);

  // 切换币种时同步表单：切至对应币种持仓并清空跨币种情景目标价。
  useEffect(() => {
    if (prevUnderlyingRef.current === underlying) return;
    prevUnderlyingRef.current = underlying;
    setTargetPriceState({ underlying, value: null });
    form.setFieldsValue({
      holding_qty: holdingQtyByUnderlying[underlying],
      target_price: null
    });
    setFilterError(null);
  }, [form, holdingQtyByUnderlying, underlying]);

  // 切换到现货保护模式时确保输入框显示当前币种的持仓量。
  useEffect(() => {
    if (baseFilters.mode === "hedge") {
      form.setFieldsValue({ holding_qty: holdingQtyByUnderlying[underlying] });
    }
  }, [baseFilters.mode, form, holdingQtyByUnderlying, underlying]);

  // 切换交易所时，仅将未手改且未编辑草稿的费率/上限同步为目标所默认值。
  useEffect(() => {
    if (prevExchangeRef.current === exchange) return;
    prevExchangeRef.current = exchange;
    const nextFee = EXCHANGE_DEFAULT_FEES[exchange];
    const formPatch: Partial<BuyFormValues> = {};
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

  const requestParams = useMemo<BuyScanParams>(() => ({
    exchange,
    underlying,
    mode: effectiveFilters.mode,
    direction: effectiveFilters.mode === "hedge" ? "bearish" : effectiveFilters.direction,
    price_basis: effectiveFilters.mode === "debit_spread" ? "ask" : effectiveFilters.price_basis,
    budget_usdt: effectiveFilters.budget_usdt,
    holding_qty: effectiveFilters.holding_qty,
    target_price: effectiveFilters.mode === "hedge" ? undefined : effectiveFilters.target_price,
    horizon_days: effectiveFilters.mode === "scenario" ? effectiveFilters.horizon_days : undefined,
    min_dte_days: effectiveFilters.min_dte_days,
    max_dte_days: effectiveFilters.max_dte_days,
    only_major_expiries: effectiveFilters.only_major_expiries,
    max_spread_pct: effectiveFilters.max_spread_pct,
    min_abs_delta: effectiveFilters.min_abs_delta,
    max_abs_delta: effectiveFilters.max_abs_delta,
    otm_only: effectiveFilters.otm_only,
    fee_rate: effectiveFilters.fee_rate,
    fee_cap_ratio: effectiveFilters.fee_cap_ratio
  }), [effectiveFilters, exchange, underlying]);

  const queryKey = useMemo(() => JSON.stringify(requestParams), [requestParams]);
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
      const data = await scanOptionsRadarBuy(
        {
          ...requestParams,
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
          message: cause instanceof Error ? cause.message : "扫描买方期权行情失败"
        });
      }
    } finally {
      if (activeRequestRef.current?.controller === controller) {
        activeRequestRef.current = null;
        setLoading(false);
      }
    }
  }, [exchange, onMarketMeta, queryKey, requestParams, underlying]);

  // 严格懒加载：仅当 Tab 激活且当前查询键尚未加载时才发请求。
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

  function submitFilters(values: Partial<BuyFormValues>) {
    const nextBudget = values.budget_usdt != null ? roundDecimal12(values.budget_usdt) : effectiveFilters.budget_usdt;
    const nextHoldingQty = values.holding_qty != null ? roundDecimal12(values.holding_qty) : effectiveFilters.holding_qty;
    const nextTargetPrice = "target_price" in values
      ? (values.target_price == null ? null : roundDecimal12(values.target_price))
      : effectiveFilters.target_price;
    const nextHorizonDays = "horizon_days" in values
      ? (values.horizon_days == null ? null : roundDecimal12(values.horizon_days))
      : effectiveFilters.horizon_days;
    const nextMinDte = values.min_dte_days ?? effectiveFilters.min_dte_days;
    const nextMaxDte = values.max_dte_days ?? effectiveFilters.max_dte_days;
    const nextMinDelta = values.min_abs_delta ?? effectiveFilters.min_abs_delta;
    const nextMaxDelta = values.max_abs_delta ?? effectiveFilters.max_abs_delta;
    const nextFeeRate = values.fee_rate != null ? Number((values.fee_rate / 100).toFixed(12)) : effectiveFilters.fee_rate;
    const nextFeeCap = values.fee_cap_ratio != null ? Number((values.fee_cap_ratio / 100).toFixed(12)) : effectiveFilters.fee_cap_ratio;

    if (nextHoldingQty <= 0) {
      setFilterError("持有现货币数必须大于 0。");
      return;
    }
    if (nextMinDte > nextMaxDte || nextMinDelta > nextMaxDelta) {
      setFilterError("到期天数与 |Delta| 的下限须小于或等于上限。");
      return;
    }

    if ("holding_qty" in values && values.holding_qty != null) {
      setHoldingQtyByUnderlying((prev) => ({ ...prev, [underlying]: nextHoldingQty }));
    }
    if ("target_price" in values) {
      setTargetPriceState({ underlying, value: nextTargetPrice });
    }
    if (draftEditedRef.current.fee_rate || Math.abs(nextFeeRate - effectiveFilters.fee_rate) >= 1e-12) {
      setFeeRateState({ custom: true, value: nextFeeRate });
    }
    if (draftEditedRef.current.fee_cap_ratio || Math.abs(nextFeeCap - effectiveFilters.fee_cap_ratio) >= 1e-12) {
      setFeeCapState({ custom: true, value: nextFeeCap });
    }
    draftEditedRef.current = { fee_rate: false, fee_cap_ratio: false };

    setBaseFilters((prev) => ({
      ...prev,
      budget_usdt: nextBudget,
      horizon_days: nextHorizonDays,
      min_dte_days: nextMinDte,
      max_dte_days: nextMaxDte,
      only_major_expiries: values.only_major_expiries ?? prev.only_major_expiries,
      max_spread_pct: values.max_spread_pct != null ? roundDecimal12(values.max_spread_pct) : prev.max_spread_pct,
      min_abs_delta: nextMinDelta,
      max_abs_delta: nextMaxDelta,
      otm_only: values.otm_only ?? prev.otm_only
    }));
    setFilterError(null);
  }

  function restoreDefaults() {
    const defaults = { ...makeDefaultBuyFilters(exchange), mode: baseFilters.mode };
    setBaseFilters({ ...defaultBuyBaseFilters, mode: baseFilters.mode });
    setHoldingQtyByUnderlying((prev) => ({ ...prev, [underlying]: 1 }));
    setTargetPriceState({ underlying, value: null });
    setFeeRateState({ custom: false, value: defaults.fee_rate });
    setFeeCapState({ custom: false, value: defaults.fee_cap_ratio });
    draftEditedRef.current = { fee_rate: false, fee_cap_ratio: false };
    form.setFieldsValue(toBuyFormValues(defaults));
    setFilterError(null);
  }

  const activeScan = snapshot?.queryKey === queryKey ? snapshot.data : null;
  const error = errorState?.queryKey === queryKey ? errorState.message : null;
  const isInverse = activeScan?.settlement_type === "inverse" || exchange === "okx";
  const quoteCurrency = activeScan?.quote_currency ?? (isInverse ? underlying : "USDT");
  const eligibleContracts = useMemo(() => activeScan?.contracts.filter((c) => c.meets_filter) ?? [], [activeScan]);
  const allContractsOrdered = useMemo(() => {
    if (!activeScan) return [];
    return [...activeScan.contracts].sort((a, b) => Number(b.meets_filter) - Number(a.meets_filter) || b.score - a.score);
  }, [activeScan]);

  const selectContract = useCallback((contract: BuyContract) => {
    if (!activeScan) return;
    onOpenDepth(buildBuyContractDepthTarget(contract, activeScan));
  }, [activeScan, onOpenDepth]);

  const inspectSpreadLeg = useCallback((spread: DebitSpreadCandidate, leg: "long" | "short") => {
    if (!activeScan) return;
    onOpenDepth(buildSpreadLegDepthTarget(spread, leg, activeScan));
  }, [activeScan, onOpenDepth]);

  const scenarioColumns: ColumnsType<BuyContract> = [
    {
      title: "合约",
      dataIndex: "symbol",
      render: (symbol: string, row) => (
        <Button
          type="link"
          size="small"
          className="options-put-contract-button"
          onClick={(e) => { e.stopPropagation(); selectContract(row); }}
        >
          {symbol}
        </Button>
      )
    },
    {
      title: "到期 / DTE",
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
      title: "含费成本 / 张",
      dataIndex: "cost_per_contract",
      align: "right",
      render: (value: number | null, row) => (
        <div className="options-radar-cell-stack">
          <span>{formatOptionNumber(value)} U</span>
          {isInverse && row.native_cost_per_contract != null && (
            <Typography.Text type="secondary" className="options-radar-subtext">
              {formatOptionNumber(row.native_cost_per_contract, 6)} {quoteCurrency}
            </Typography.Text>
          )}
        </div>
      )
    },
    {
      title: "可买张数",
      dataIndex: "buy_qty",
      align: "right",
      render: (value: number) => formatOptionQty(value)
    },
    {
      title: "盈亏平衡 / 需变动",
      align: "right",
      render: (_, row) => (
        <div className="options-radar-cell-stack">
          <span>{formatOptionNumber(row.breakeven_price)} U</span>
          <Typography.Text type="secondary" className="options-radar-subtext">
            {formatOptionPercent(row.required_move_pct)}
          </Typography.Text>
        </div>
      )
    },
    {
      title: "到期赔率 / ROI",
      align: "right",
      sorter: (a, b) => (a.target_roi_pct ?? -Infinity) - (b.target_roi_pct ?? -Infinity),
      render: (_, row) => `${formatMultiple(row.target_payoff_multiple)} / ${formatSignedPct(row.target_roi_pct)}`
    },
    {
      title: "整仓盈亏（USDT）",
      dataIndex: "target_total_pnl_usdt",
      align: "right",
      render: (value: number | null) => formatSignedNumber(value)
    },
    {
      title: "提前到达 BS ROI",
      dataIndex: "horizon_roi_pct",
      align: "right",
      render: (value: number | null, row) => (
        <Tooltip
          trigger={["hover", "focus"]}
          title={row.horizon_note ?? "填写提前到达天数后展示理论 BS 估值"}
        >
          <Button
            type="text"
            size="small"
            className="options-radar-tooltip-trigger"
            aria-label={`提前到达 BS ROI ${formatSignedPct(value)} 估值说明`}
            onClick={(e) => e.stopPropagation()}
          >
            {formatSignedPct(value)}
          </Button>
        </Tooltip>
      )
    },
    {
      title: "日 Theta%",
      dataIndex: "theta_decay_pct_per_day",
      align: "right",
      render: (value: number | null) => formatSignedPct(value)
    },
    {
      title: "弹性杠杆",
      dataIndex: "elasticity",
      align: "right",
      render: (value: number | null) => formatMultiple(value)
    },
    {
      title: "IV / |Δ| / 点差",
      align: "right",
      render: (_, row) => (
        `${formatOptionVolatility(row.mark_iv)} / ${formatOptionNumber(row.abs_delta, 3)} / ${formatOptionPercent(row.spread_pct)}`
      )
    },
    {
      title: "状态",
      render: (_, row) => (
        <Space size={[4, 4]} wrap>
          {!row.meets_filter && <Tag>未通过筛选</Tag>}
          {row.flags.map((flag) => <Tag key={flag}>{buyFlagLabels[flag] ?? flag}</Tag>)}
        </Space>
      )
    }
  ];

  const hedgeColumns: ColumnsType<BuyContract> = [
    {
      title: "合约",
      dataIndex: "symbol",
      render: (symbol: string, row) => (
        <Button
          type="link"
          size="small"
          className="options-put-contract-button"
          onClick={(e) => { e.stopPropagation(); selectContract(row); }}
        >
          {symbol}
        </Button>
      )
    },
    {
      title: "到期 / DTE",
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
      title: "实际覆盖 / 覆盖率 / 裸露量",
      align: "right",
      render: (_, row) => (
        <div className="options-radar-cell-stack">
          <span>
            {formatOptionNumber(row.covered_underlying_qty, 4)} {underlying} ({formatOptionPercent(row.coverage_ratio == null ? null : row.coverage_ratio * 100, 1)})
          </span>
          <Typography.Text type="secondary" className="options-radar-subtext">
            裸露 {formatOptionNumber(row.uncovered_underlying_qty, 4)} {underlying} · 买 {formatOptionQty(row.buy_qty)} 张
          </Typography.Text>
        </div>
      )
    },
    {
      title: "保费% / 总保费",
      align: "right",
      render: (_, row) => (
        <div className="options-radar-cell-stack">
          <span>{formatOptionPercent(row.insurance_cost_pct)}</span>
          <Typography.Text type="secondary" className="options-radar-subtext">
            {formatOptionNumber(row.total_cost_usdt)} U
          </Typography.Text>
        </div>
      )
    },
    {
      title: "年化保险费率",
      dataIndex: "insurance_apr_pct",
      align: "right",
      sorter: (a, b) => (a.insurance_apr_pct ?? Infinity) - (b.insurance_apr_pct ?? Infinity),
      render: (value: number | null) => formatOptionPercent(value)
    },
    {
      title: "免赔额% / 保底价",
      align: "right",
      render: (_, row) => `${formatOptionPercent(row.deductible_pct)} / ${formatOptionNumber(row.floor_price)} U`
    },
    {
      title: "暴跌 20%（投保 vs 未投保）",
      align: "right",
      render: (_, row) => (
        <div className="options-radar-cell-stack">
          <span>{formatSignedPct(row.hedged_pnl_down_20_pct)} vs {formatSignedPct(row.unhedged_pnl_down_20_pct)}</span>
          <Typography.Text type="secondary" className="options-radar-subtext">
            {formatSignedNumber(row.hedged_pnl_down_20_usdt)} vs {formatSignedNumber(row.unhedged_pnl_down_20_usdt)} U
          </Typography.Text>
        </div>
      )
    },
    {
      title: "暴跌 30%（投保 vs 未投保）",
      align: "right",
      render: (_, row) => (
        <div className="options-radar-cell-stack">
          <span>{formatSignedPct(row.hedged_pnl_down_30_pct)} vs {formatSignedPct(row.unhedged_pnl_down_30_pct)}</span>
          <Typography.Text type="secondary" className="options-radar-subtext">
            {formatSignedNumber(row.hedged_pnl_down_30_usdt)} vs {formatSignedNumber(row.unhedged_pnl_down_30_usdt)} U
          </Typography.Text>
        </div>
      )
    },
    {
      title: "IV / |Δ| / 点差",
      align: "right",
      render: (_, row) => (
        `${formatOptionVolatility(row.mark_iv)} / ${formatOptionNumber(row.abs_delta, 3)} / ${formatOptionPercent(row.spread_pct)}`
      )
    }
  ];

  const spreadColumns: ColumnsType<DebitSpreadCandidate> = [
    {
      title: "买腿 / 卖腿合约",
      key: "legs",
      render: (_, row) => (
        <div className="options-radar-cell-stack">
          <div><Tag className="options-put-signal">买</Tag><Typography.Text strong>{row.long_symbol}</Typography.Text></div>
          <div><Tag>卖</Tag><Typography.Text>{row.short_symbol}</Typography.Text></div>
          <Space size={4} wrap>
            <Button
              size="small"
              aria-label={`查看买腿盘口 ${row.long_symbol}`}
              onClick={() => inspectSpreadLeg(row, "long")}
            >
              买腿盘口
            </Button>
            <Button
              size="small"
              aria-label={`查看卖腿盘口 ${row.short_symbol}`}
              onClick={() => inspectSpreadLeg(row, "short")}
            >
              卖腿盘口
            </Button>
          </Space>
        </div>
      )
    },
    {
      title: "到期 / DTE",
      render: (_, row) => `${row.expiry_date} / ${formatOptionNumber(row.dte_days)}`
    },
    {
      title: "评分 / 张数",
      align: "right",
      render: (_, row) => `${formatOptionNumber(row.score, 1)} 分 / ${formatOptionQty(row.qty)} 张`
    },
    {
      title: "净成本（最大亏损）",
      align: "right",
      render: (_, row) => (
        <div className="options-radar-cell-stack">
          <span>单张 {formatOptionNumber(row.net_cost_per_contract)} U</span>
          <Typography.Text type="secondary" className="options-radar-subtext">
            整仓 {formatOptionNumber(row.total_max_loss_usdt)} U
            {isInverse && row.native_net_cost_per_contract != null
              ? ` · 原生 ${formatOptionNumber(row.native_net_cost_per_contract, 6)} ${row.quote_currency}`
              : ""}
          </Typography.Text>
        </div>
      )
    },
    {
      title: "最大净盈利",
      align: "right",
      render: (_, row) => (
        <div className="options-radar-cell-stack">
          <span>单张 {formatOptionNumber(row.max_profit_per_contract)} U</span>
          <Typography.Text type="secondary" className="options-radar-subtext">
            整仓 {formatOptionNumber(row.total_max_profit_usdt)} U
          </Typography.Text>
        </div>
      )
    },
    {
      title: "盈亏比",
      dataIndex: "reward_risk_ratio",
      align: "right",
      sorter: (a, b) => a.reward_risk_ratio - b.reward_risk_ratio,
      render: (value: number) => formatMultiple(value)
    },
    {
      title: "省成本%",
      dataIndex: "cost_saving_pct",
      align: "right",
      render: (value: number) => formatOptionPercent(value)
    },
    {
      title: "盈亏平衡 / 需变动",
      align: "right",
      render: (_, row) => `${formatOptionNumber(row.breakeven_price)} U (${formatOptionPercent(row.required_move_pct)})`
    },
    {
      title: "目标价 ROI",
      dataIndex: "target_roi_pct",
      align: "right",
      render: (value: number | null) => formatSignedPct(value)
    },
    {
      title: "净 Δ / Θ / V",
      align: "right",
      render: (_, row) => (
        `${formatOptionNumber(row.net_delta, 3)} / ${formatOptionNumber(row.net_theta, 2)} / ${formatOptionNumber(row.net_vega, 2)}`
      )
    }
  ];

  const activeMode = activeScan?.mode ?? effectiveFilters.mode;

  return (
    <div className="options-put-pane" aria-label="买方优选工作区">
      <Card size="small" className="options-put-workbench">
        <div className="options-put-decision-controls">
          <div className="options-put-control">
            <Typography.Text type="secondary">买方模式</Typography.Text>
            <Segmented<BuyMode>
              aria-label="买方模式"
              options={[
                { value: "scenario", label: "情景反推直买" },
                { value: "hedge", label: "现货保护保险" },
                { value: "debit_spread", label: "借方垂直价差" }
              ]}
              value={effectiveFilters.mode}
              onChange={(mode) => setBaseFilters((prev) => ({ ...prev, mode }))}
            />
          </div>

          {effectiveFilters.mode !== "hedge" && (
            <div className="options-put-control">
              <Typography.Text type="secondary">方向</Typography.Text>
              <Segmented<Direction>
                aria-label="买方方向"
                options={effectiveFilters.mode === "scenario" ? [
                  { value: "bullish", label: "看涨买 Call" },
                  { value: "bearish", label: "看跌买 Put" }
                ] : [
                  { value: "bullish", label: "牛市看涨价差" },
                  { value: "bearish", label: "熊市看跌价差" }
                ]}
                value={effectiveFilters.direction}
                onChange={(direction) => setBaseFilters((prev) => ({ ...prev, direction }))}
              />
            </div>
          )}

          {effectiveFilters.mode !== "debit_spread" ? (
            <div className="options-put-control">
              <Typography.Text type="secondary">买方定价口径</Typography.Text>
              <Segmented<BuyBasis>
                aria-label="买方定价口径"
                options={[
                  { value: "ask", label: "卖一 Ask" },
                  { value: "mid", label: "中间价 Mid" },
                  { value: "mark", label: "标记价 Mark" }
                ]}
                value={effectiveFilters.price_basis}
                onChange={(price_basis) => setBaseFilters((prev) => ({ ...prev, price_basis }))}
              />
            </div>
          ) : (
            <Tag>借方价差固定按买腿 Ask / 卖腿 Bid 估算</Tag>
          )}

          {loading && <Space><Spin size="small" /><Typography.Text type="secondary">正在扫描买方行情…</Typography.Text></Space>}
        </div>

        <Form<BuyFormValues>
          name="buy-options-filters"
          form={form}
          layout="vertical"
          initialValues={toBuyFormValues(effectiveFilters)}
          onFinish={submitFilters}
          onFinishFailed={() => setFilterError("请检查预算、持币或高级筛选的数值范围。")}
          onValuesChange={(changedValues) => {
            setFilterError(null);
            if ("fee_rate" in changedValues) draftEditedRef.current.fee_rate = true;
            if ("fee_cap_ratio" in changedValues) draftEditedRef.current.fee_cap_ratio = true;
          }}
        >
          <div className="options-put-core-filters">
            {effectiveFilters.mode === "hedge" ? (
              <Form.Item<BuyFormValues>
                name="holding_qty"
                label={`持有现货币数（${underlying}）`}
                rules={[{ required: true, message: "请输入持有现货币数" }]}
              >
                <InputNumber min={0.0001} step={0.1} />
              </Form.Item>
            ) : (
              <>
                <Form.Item<BuyFormValues>
                  name="budget_usdt"
                  label="风险预算（USDT，含开仓费）"
                  rules={[{ required: true, message: "请输入风险预算" }]}
                >
                  <InputNumber min={1} step={100} />
                </Form.Item>
                <Form.Item<BuyFormValues> name="target_price" label="情景目标价（USDT）">
                  <InputNumber min={0.0001} step={100} placeholder="留空默认 ±15%" />
                </Form.Item>
                {effectiveFilters.mode === "scenario" && (
                  <Form.Item<BuyFormValues> name="horizon_days" label="提前到达天数（可选）">
                    <InputNumber min={0.1} step={1} placeholder="留空按到期计算" />
                  </Form.Item>
                )}
              </>
            )}
            <Form.Item className="options-put-apply">
              <Button type="primary" htmlType="submit">应用筛选</Button>
            </Form.Item>
          </div>

          <Collapse
            size="small"
            items={[
              {
                key: "advanced",
                label: "买方高级筛选",
                forceRender: true,
                children: (
                  <>
                    <div className="options-put-advanced-grid">
                      <Form.Item<BuyFormValues> name="min_dte_days" label="最短到期天数" rules={[{ required: true }]}>
                        <InputNumber min={0} step={1} />
                      </Form.Item>
                      <Form.Item<BuyFormValues> name="max_dte_days" label="最长到期天数" rules={[{ required: true }]}>
                        <InputNumber min={0.1} step={1} />
                      </Form.Item>
                      <Form.Item<BuyFormValues> name="max_spread_pct" label="点差上限（%）" rules={[{ required: true }]}>
                        <InputNumber min={0} max={100} step={0.5} />
                      </Form.Item>
                      <Form.Item<BuyFormValues> name="min_abs_delta" label="|Delta| 下限" rules={[{ required: true }]}>
                        <InputNumber min={0} max={1} step={0.01} />
                      </Form.Item>
                      <Form.Item<BuyFormValues> name="max_abs_delta" label="|Delta| 上限" rules={[{ required: true }]}>
                        <InputNumber min={0} max={1} step={0.01} />
                      </Form.Item>
                      <Form.Item<BuyFormValues> name="fee_rate" label="交易费率（%）" rules={[{ required: true }]}>
                        <InputNumber min={0} max={100} step={0.001} />
                      </Form.Item>
                      <Form.Item<BuyFormValues> name="fee_cap_ratio" label="手续费上限（%）" rules={[{ required: true }]}>
                        <InputNumber min={0} max={100} step={0.5} />
                      </Form.Item>
                    </div>
                    <Space size={[16, 8]} wrap>
                      <Form.Item name="only_major_expiries" valuePropName="checked" noStyle>
                        <Checkbox>仅看主力到期日</Checkbox>
                      </Form.Item>
                      <Form.Item name="otm_only" valuePropName="checked" noStyle>
                        <Checkbox>仅虚值合约</Checkbox>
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
          type={isInverse ? "warning" : "info"}
          showIcon
          message={isInverse ? "OKX 币本位买方结算说明" : "Binance USDT 买方口径说明"}
          description={
            <>
              <div>{activeScan.settlement_notice}</div>
              {activeScan.target_price_used != null && activeMode !== "hedge" && (
                <div>
                  当前情景目标价：{formatOptionNumber(activeScan.target_price_used)} USDT
                  {effectiveFilters.target_price == null ? "（默认 ±15%）" : ""}
                  {activeScan.horizon_days_used != null ? ` · 提前到达 ${formatOptionNumber(activeScan.horizon_days_used)} 天（理论 BS 估值）` : ""}
                </div>
              )}
            </>
          }
        />
      )}

      {!!activeScan?.partial_warnings.length && (
        <Collapse
          size="small"
          items={[{
            key: "warnings",
            label: `买方行情提示（${activeScan.partial_warnings.length}）`,
            children: (
              <ul className="options-put-notes">
                {activeScan.partial_warnings.map((w, idx) => <li key={idx}>{w}</li>)}
              </ul>
            )
          }]}
        />
      )}

      {activeScan && activeMode === "scenario" && (
        <>
          <ScenarioRecommendations
            recommendations={activeScan.recommendations}
            hasHorizon={activeScan.horizon_days_used != null}
            onSelect={selectContract}
          />
          <Card size="small" className="options-put-views">
            <section className="options-put-pane" aria-label="买方情景优选列表">
              <div className="options-put-pane-toolbar">
                <Checkbox checked={showAll} onChange={(e) => setShowAll(e.target.checked)}>
                  同时查看未通过筛选的合约
                </Checkbox>
                <Typography.Text type="secondary">
                  通过 {eligibleContracts.length} / {activeScan.contracts.length} 份合约
                </Typography.Text>
              </div>
              <Table<BuyContract>
                size="small"
                rowKey="symbol"
                columns={scenarioColumns}
                dataSource={showAll ? allContractsOrdered : eligibleContracts}
                pagination={{ defaultPageSize: 12, pageSizeOptions: [12, 24, 48], showSizeChanger: true }}
                scroll={{ x: "max-content" }}
                locale={{ emptyText: loading ? "正在扫描买方行情…" : "暂无符合条件的买方合约" }}
                onRow={(row) => ({ onClick: () => selectContract(row), className: "options-put-contract-row" })}
              />
            </section>
          </Card>
        </>
      )}

      {activeScan && activeMode === "hedge" && (
        <>
          <HedgeRecommendations
            recommendations={activeScan.recommendations}
            underlying={activeScan.underlying}
            onSelect={selectContract}
          />
          <Card size="small" className="options-put-views">
            <section className="options-put-pane" aria-label="现货保险优选列表">
              <div className="options-put-pane-toolbar">
                <Checkbox checked={showAll} onChange={(e) => setShowAll(e.target.checked)}>
                  同时查看未通过筛选的合约
                </Checkbox>
                <Typography.Text type="secondary">
                  通过 {eligibleContracts.length} / {activeScan.contracts.length} 份保险 Put
                </Typography.Text>
              </div>
              <Table<BuyContract>
                size="small"
                rowKey="symbol"
                columns={hedgeColumns}
                dataSource={showAll ? allContractsOrdered : eligibleContracts}
                pagination={{ defaultPageSize: 12, pageSizeOptions: [12, 24, 48], showSizeChanger: true }}
                scroll={{ x: "max-content" }}
                locale={{ emptyText: loading ? "正在扫描保险 Put…" : "暂无符合条件的保险合约" }}
                onRow={(row) => ({ onClick: () => selectContract(row), className: "options-put-contract-row" })}
              />
            </section>
          </Card>
        </>
      )}

      {activeScan && activeMode === "debit_spread" && (
        <>
          <SpreadRecommendations
            recommendations={activeScan.recommendations}
            isInverse={isInverse}
            onInspectLeg={inspectSpreadLeg}
          />
          <Card size="small" className="options-put-views">
            <section className="options-put-pane" aria-label="借方垂直价差列表">
              <div className="options-put-pane-toolbar">
                <Typography.Text strong>Top {activeScan.spreads.length} 借方垂直价差组合</Typography.Text>
                <Typography.Text type="secondary">双腿分开成交不保证锁定净价 · 每行可一键查看买腿/卖腿 10 档盘口</Typography.Text>
              </div>
              <Table<DebitSpreadCandidate>
                size="small"
                rowKey={(row) => `${row.long_symbol}|${row.short_symbol}`}
                columns={spreadColumns}
                dataSource={activeScan.spreads}
                pagination={{ defaultPageSize: 10, pageSizeOptions: [10, 20, 30], showSizeChanger: true }}
                scroll={{ x: "max-content" }}
                locale={{ emptyText: loading ? "正在配对借方价差…" : "暂无符合条件的借方价差组合" }}
              />
            </section>
          </Card>
        </>
      )}
    </div>
  );
}
