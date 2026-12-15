import { ReloadOutlined } from "@ant-design/icons";
import {
  Alert, Button, Card, Checkbox, Collapse, Form, InputNumber, Segmented, Space, Spin,
  Switch, Table, Tabs, Tag, theme, Tooltip, Typography
} from "antd";
import type { ColumnsType } from "antd/es/table";
import { useCallback, useEffect, useMemo, useRef, useState, type CSSProperties } from "react";
import {
  comparePlainDecimals,
  isPlainDecimalString,
  numberToPlainDecimalString,
  type MonitorUnderlying,
  type PositionExchange,
  type QuickPositionDraft
} from "../api/optionsMonitor";
import type { ExpiryMetrics, OptionsPutScanParams, PutContract } from "../api/optionsPut";
import {
  DEFAULT_MIN_PREMIUM_BY_UNDERLYING,
  EXCHANGE_DEFAULT_FEES,
  getOptionsRadarRegime,
  scanOptionsRadarSellPut,
  type ArbitrageMode,
  type MarketRegimeResponse,
  type RadarExchange,
  type RadarSellPutScanResponse,
  type RadarUnderlying
} from "../api/optionsRadar";
import { OptionsPutMatrix } from "../components/optionsPut/OptionsPutMatrix";
import { normalizePyramidWeights, OptionsPutPyramid } from "../components/optionsPut/OptionsPutPyramid";
import {
  expiryTypeLabels, formatOptionNumber, formatOptionPercent, formatOptionPoints,
  formatOptionQty, formatOptionTime, formatOptionVolatility, OptionsPutRecommendations
} from "../components/optionsPut/OptionsPutRecommendations";
import { ArbitrageTab, type ArbitrageMarketMeta } from "../components/optionsRadar/ArbitrageTab";
import { BuyOptionsTab } from "../components/optionsRadar/BuyOptionsTab";
import { ExchangeCompareTab } from "../components/optionsRadar/ExchangeCompareTab";
import { MarketRegimeBanner } from "../components/optionsRadar/MarketRegimeBanner";
import { MonitorTab } from "../components/optionsRadar/MonitorTab";
import { RadarDepthDrawer, type RadarDepthTarget } from "../components/optionsRadar/RadarDepthDrawer";
import { SellCallTab } from "../components/optionsRadar/SellCallTab";
import { isPageHidden, isWindowBlurred, subscribeVisibilityAndFocus } from "../utils/pageVisibility";
import "./OptionsPutPage.css";

const storageKey = "taoli1:options-put-filters.v1";
const refreshIntervalMs = 20_000;
const highSkewThreshold = 0.03;

type PrimaryTabKey = "sell-put" | "sell-call" | "buy" | "compare" | "arbitrage" | "monitor";
const PRIMARY_TAB_KEYS: readonly PrimaryTabKey[] = ["sell-put", "sell-call", "buy", "compare", "arbitrage", "monitor"];

function parseTabFromSearch(search: string): PrimaryTabKey {
  const requested = new URLSearchParams(search).get("tab");
  if (requested && (PRIMARY_TAB_KEYS as readonly string[]).includes(requested)) {
    return requested as PrimaryTabKey;
  }
  return "sell-put";
}

function readInitialPrimaryTab(): PrimaryTabKey {
  if (typeof window === "undefined") return "sell-put";
  return parseTabFromSearch(window.location.search);
}

function writeTabToUrl(nextTab: PrimaryTabKey): void {
  if (typeof window === "undefined") return;
  const url = new URL(window.location.href);
  if (url.searchParams.get("tab") === nextTab) return;
  url.searchParams.set("tab", nextTab);
  window.history.pushState(window.history.state, "", `${url.pathname}${url.search}${url.hash}`);
}

function toValidUtc8ExpiryMs(year: number, month: number, day: number): number | null {
  if (month < 1 || month > 12 || day < 1 || day > 31) return null;
  const utcMs = Date.UTC(year, month - 1, day, 8, 0, 0, 0);
  if (!Number.isFinite(utcMs) || utcMs <= 0) return null;
  const check = new Date(utcMs);
  if (
    check.getUTCFullYear() !== year
    || check.getUTCMonth() !== month - 1
    || check.getUTCDate() !== day
  ) {
    return null;
  }
  return utcMs;
}

function parseOptionSymbolMeta(symbol: string, expiryDate?: string): { strike: string | null; expiryMs: number | null } {
  let strike: string | null = null;
  let expiryMs: number | null = null;
  if (expiryDate) {
    const dateMatch = expiryDate.match(/^(\d{4})-(\d{2})-(\d{2})$/);
    if (dateMatch) {
      expiryMs = toValidUtc8ExpiryMs(Number(dateMatch[1]), Number(dateMatch[2]), Number(dateMatch[3]));
    }
  }
  const symMatch = symbol.match(/(?:^|-)(\d{2})(\d{2})(\d{2})-(\d+(?:\.\d+)?)-([PC])$/i);
  if (symMatch) {
    if (expiryMs === null) {
      expiryMs = toValidUtc8ExpiryMs(2000 + Number(symMatch[1]), Number(symMatch[2]), Number(symMatch[3]));
    }
    const rawStrike = symMatch[4];
    if (isPlainDecimalString(rawStrike) && comparePlainDecimals(rawStrike, "0") > 0) {
      strike = rawStrike;
    }
  }
  return { strike, expiryMs };
}

function positiveNumberToDecimalStr(value: number | null | undefined): string | null {
  if (typeof value !== "number" || !Number.isFinite(value) || value <= 0) return null;
  return numberToPlainDecimalString(value);
}

type Filters = Required<Omit<OptionsPutScanParams, "exchange" | "force" | "pyramid_enabled" | "underlying">> & {
  exchange: RadarExchange;
  underlying: RadarUnderlying;
};

function makeDefaultSellPutFilters(exchange: RadarExchange, underlying: RadarUnderlying): Filters {
  const fees = EXCHANGE_DEFAULT_FEES[exchange];
  return {
    exchange,
    underlying,
    price_basis: "bid",
    target_buy_price: null,
    capital_usdt: 50_000,
    min_dte_days: 5,
    max_dte_days: 30,
    only_major_expiries: false,
    max_spread_pct: 5,
    min_premium_usdt: DEFAULT_MIN_PREMIUM_BY_UNDERLYING[underlying],
    min_abs_delta: 0.15,
    max_abs_delta: 0.35,
    otm_only: true,
    fee_rate: fees.fee_rate,
    fee_cap_ratio: fees.fee_cap_ratio,
    pyramid_mode: "same_expiry",
    pyramid_weights: "20,30,50"
  };
}

const defaultFilters: Filters = makeDefaultSellPutFilters("binance", "BTC");

const numericFields = {
  target_buy_price: { label: "心理目标接货价（USDT）", min: 0.000000000001, step: 100, max: 999_999_999_999 },
  capital_usdt: { label: "抄底资金（USDT）", min: 0.000000000001, step: 100, max: 999_999_999_999 },
  min_dte_days: { label: "最短到期天数", min: 0, step: 1 },
  max_dte_days: { label: "最长到期天数", min: 0.000000000001, step: 1 },
  max_spread_pct: { label: "点差上限（%）", min: 0, max: 100, step: 0.1 },
  min_premium_usdt: { label: "最小单币权利金（USD/币）", min: 0, step: 10, max: 999_999_999_999 },
  min_abs_delta: { label: "|Delta| 下限", min: 0, max: 1, step: 0.01 },
  max_abs_delta: { label: "|Delta| 上限", min: 0, max: 1, step: 0.01 },
  fee_rate: { label: "交易费率（%）", min: 0, max: 100, step: 0.001 },
  fee_cap_ratio: { label: "手续费上限（%）", min: 0, max: 100, step: 1 }
} satisfies Record<string, { label: string; min: number; max?: number; step: number }>;

type NumericField = keyof typeof numericFields;
type FormFilters = Pick<Filters, NumericField | "only_major_expiries" | "otm_only">;
const numericKeys = Object.keys(numericFields) as NumericField[];
const advancedFields = numericKeys.filter((key) => key !== "target_buy_price" && key !== "capital_usdt");

const BINANCE_PUT_SETTLEMENT_FALLBACK =
  "北京时间到期日 15:30 开始结算价取样，16:00 到期。实值 Put 以 USDT 结算价差，如计划接货，需要另行买入现货。行权费率 0.015%，上限为期权内在价值的 10%，扫描收益仅扣交易手续费。";

const OKX_PUT_SETTLEMENT_FALLBACK =
  "OKX 币本位反向结算：卖 Put 不构成足额 USDT 担保，标的下跌时币本位赔付呈非线性扩大，收益与接货成本按当前指数价折 USD 估算，请严控保证金与仓位风险。";

function isRate(key: NumericField) {
  return key === "fee_rate" || key === "fee_cap_ratio";
}

function roundDecimal12(value: number): number {
  return Number(value.toFixed(12));
}

function validNumber(key: NumericField, value: unknown): value is number {
  const field = numericFields[key];
  const scale = isRate(key) ? 100 : 1;
  return typeof value === "number" && Number.isFinite(value)
    && value >= field.min / scale
    && (!("max" in field) || value <= field.max / scale);
}

interface StoredPreferences {
  filters: Filters;
  autoRefresh: boolean;
  customFeeRate: boolean;
  customFeeCap: boolean;
  customMinPremium: boolean;
}

function readPreferences(): StoredPreferences {
  const defaults: StoredPreferences = {
    filters: { ...defaultFilters },
    autoRefresh: true,
    customFeeRate: false,
    customFeeCap: false,
    customMinPremium: false
  };
  try {
    const saved = JSON.parse(window.localStorage.getItem(storageKey) ?? "null") as Record<string, unknown> | null;
    if (!saved || typeof saved !== "object") return defaults;
    // 先解析交易所与标的，再按该市场默认权利金与费率补全缺失或无效字段。
    const exchange: RadarExchange = saved.exchange === "okx" ? "okx" : "binance";
    const underlying: RadarUnderlying = saved.underlying === "ETH" ? "ETH" : "BTC";
    const marketDefaults = makeDefaultSellPutFilters(exchange, underlying);
    const filters: Filters = { ...marketDefaults };

    for (const key of advancedFields) {
      const value = saved[key];
      if (validNumber(key, value)) filters[key] = roundDecimal12(value);
    }
    if (validNumber("target_buy_price", saved.target_buy_price)) {
      filters.target_buy_price = roundDecimal12(saved.target_buy_price);
    }
    if (validNumber("capital_usdt", saved.capital_usdt)) {
      filters.capital_usdt = roundDecimal12(saved.capital_usdt);
    }
    if (filters.min_dte_days > filters.max_dte_days) {
      filters.min_dte_days = marketDefaults.min_dte_days;
      filters.max_dte_days = marketDefaults.max_dte_days;
    }
    if (filters.min_abs_delta > filters.max_abs_delta) {
      filters.min_abs_delta = marketDefaults.min_abs_delta;
      filters.max_abs_delta = marketDefaults.max_abs_delta;
    }
    if (saved.price_basis === "mid" || saved.price_basis === "mark") filters.price_basis = saved.price_basis;
    if (typeof saved.only_major_expiries === "boolean") filters.only_major_expiries = saved.only_major_expiries;
    if (typeof saved.otm_only === "boolean") filters.otm_only = saved.otm_only;
    if (saved.pyramid_mode === "staggered_expiry") filters.pyramid_mode = saved.pyramid_mode;
    if (typeof saved.pyramid_weights === "string") {
      filters.pyramid_weights = normalizePyramidWeights(saved.pyramid_weights) ?? marketDefaults.pyramid_weights;
    }

    const customFeeRate = typeof saved.customFeeRate === "boolean"
      ? saved.customFeeRate
      : validNumber("fee_rate", saved.fee_rate) && Math.abs(filters.fee_rate - marketDefaults.fee_rate) >= 1e-12;
    const customFeeCap = typeof saved.customFeeCap === "boolean"
      ? saved.customFeeCap
      : validNumber("fee_cap_ratio", saved.fee_cap_ratio) && Math.abs(filters.fee_cap_ratio - marketDefaults.fee_cap_ratio) >= 1e-12;
    const customMinPremium = typeof saved.customMinPremium === "boolean"
      ? saved.customMinPremium
      : validNumber("min_premium_usdt", saved.min_premium_usdt) && Math.abs(filters.min_premium_usdt - marketDefaults.min_premium_usdt) >= 1e-12;

    return {
      filters,
      autoRefresh: saved.autoRefresh !== false,
      customFeeRate,
      customFeeCap,
      customMinPremium
    };
  } catch {
    return defaults;
  }
}

function formValues(filters: Filters): FormFilters {
  return {
    target_buy_price: filters.target_buy_price,
    capital_usdt: filters.capital_usdt,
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

function NumericFilter({ name }: { name: NumericField }) {
  const { label, ...bounds } = numericFields[name];
  const optional = name === "target_buy_price";
  return (
    <Form.Item<FormFilters> name={name} label={label} rules={optional ? [] : [{ required: true, message: `请输入${label}` }]}>
      <InputNumber
        {...bounds}
        placeholder={optional ? "不填则不限目标价" : undefined}
      />
    </Form.Item>
  );
}

function TermStructure({ terms, anchor }: { terms: ExpiryMetrics[]; anchor: number | null }) {
  return (
    <section className="options-put-pane" aria-labelledby="options-put-term-title">
      <div className="options-put-pane-toolbar">
        <Typography.Title level={5} id="options-put-term-title">期限结构</Typography.Title>
        <Typography.Text type="secondary">30D ATM IV 锚点 {formatOptionVolatility(anchor)}</Typography.Text>
      </div>
      {terms.length ? (
        <div className="options-put-terms" tabIndex={0} aria-label="期限结构滚动区">
          {terms.map((term) => (
            <Card key={term.expiry_date} size="small" className="options-put-term">
              <Space size={6} wrap>
                <Typography.Text strong>{term.expiry_date}</Typography.Text>
                <Tag>{expiryTypeLabels[term.expiry_type]}</Tag>
              </Space>
              <dl className="options-put-metrics">
                <div><dt>剩余天数</dt><dd>{formatOptionNumber(term.dte_days)}</dd></div>
                <div><dt>ATM IV</dt><dd>{formatOptionVolatility(term.atm_iv)}</dd></div>
                <div><dt>25D Put IV</dt><dd>{formatOptionVolatility(term.put_25d_iv)}</dd></div>
                <div><dt>相对 30D</dt><dd>{formatOptionPoints(term.term_spread_vs_30d)}</dd></div>
              </dl>
              {term.structure_signal === "backwardation" && <Tag className="options-put-signal">近月倒挂红利</Tag>}
            </Card>
          ))}
        </div>
      ) : <Typography.Text type="secondary">暂无期限结构数据</Typography.Text>}
    </section>
  );
}

type NumericColumn = "score" | "net_apr_pct" | "daily_yield_per_contract" | "capital_daily_yield_usdt"
  | "net_breakeven" | "safety_cushion_pct" | "spread_pct" | "mark_iv" | "skew_abs" | "abs_delta";

function sortableMetric(title: string, key: NumericColumn, format: (value: number | null) => string = formatOptionNumber) {
  return {
    title,
    dataIndex: key,
    key,
    align: "right" as const,
    defaultSortOrder: key === "score" ? "descend" as const : undefined,
    sorter: (a: PutContract, b: PutContract, order?: "ascend" | "descend" | null) => {
      const left = a[key];
      const right = b[key];
      if (left == null || right == null) return (Number(left == null) - Number(right == null)) * (order === "descend" ? -1 : 1);
      return left - right;
    },
    render: (value: number | null) => format(value)
  };
}

const flagLabels: Record<string, string> = {
  NEAR_EXPIRY: "临到期",
  NO_BID: "无买一",
  CROSSED_BOOK: "盘口倒挂"
};

function ContractSignals({ contract, termSignal, hasTarget }: {
  contract: PutContract;
  termSignal?: ExpiryMetrics["structure_signal"];
  hasTarget: boolean;
}) {
  const labels = [
    (contract.skew_abs ?? 0) >= highSkewThreshold && "高 Skew",
    termSignal === "backwardation" && "近月倒挂",
    hasTarget && contract.meets_target_price && "满足目标价",
    contract.fee_cap_applied && "手续费触顶"
  ];
  return (
    <Space size={[4, 4]} wrap>
      {!contract.meets_filter && <Tag>未通过筛选</Tag>}
      {labels.map((label) => label && <Tag key={label} className="options-put-signal">{label}</Tag>)}
      {contract.flags.map((flag) => <Tag key={flag}>{flagLabels[flag] ?? flag}</Tag>)}
    </Space>
  );
}

interface NativeQuoteFields {
  bid: number | null;
  ask: number | null;
  mark: number | null;
  premium: number | null;
  fee: number | null;
  suggestedLimit: number | null;
}

function readNativeQuote(entry?: Record<string, number | null>): NativeQuoteFields | null {
  if (!entry) return null;
  const bid = entry.native_bid ?? entry.bid ?? null;
  const ask = entry.native_ask ?? entry.ask ?? null;
  const mark = entry.native_mark ?? entry.mark ?? null;
  const premium = entry.native_premium ?? entry.premium ?? null;
  const fee = entry.native_fee ?? entry.fee ?? null;
  const suggestedLimit = entry.suggested_limit_native ?? null;
  if ([bid, ask, mark, premium, fee, suggestedLimit].every((v) => v == null)) return null;
  return { bid, ask, mark, premium, fee, suggestedLimit };
}

function buildSellPutDepthTarget(
  contract: PutContract,
  scan: RadarSellPutScanResponse,
  feeRate: number,
  feeCap: number
): RadarDepthTarget {
  const effectiveFeeRate = scan.fee_rate_used ?? feeRate;
  const effectiveFeeCap = scan.fee_cap_ratio_used ?? feeCap;
  const nominalFee = contract.premium != null ? effectiveFeeRate * scan.index_price * contract.unit : null;
  const capFee = contract.premium != null ? effectiveFeeCap * contract.premium * contract.unit : null;
  const isInverse = scan.settlement_type === "inverse" || scan.exchange.toLowerCase() === "okx";
  const quoteCurrency = scan.quote_currency || (isInverse ? scan.underlying : "USDT");
  const nativeQuote = readNativeQuote(scan.native_quotes?.[contract.symbol]);
  const settlementNotice = scan.settlement_notice || (isInverse ? OKX_PUT_SETTLEMENT_FALLBACK : BINANCE_PUT_SETTLEMENT_FALLBACK);

  const usdUnitLabel = isInverse ? "≈ USD" : "USDT";

  return {
    exchange: scan.exchange,
    underlying: scan.underlying,
    symbol: contract.symbol,
    side: "PUT",
    orderSide: "sell",
    orderQty: contract.sell_qty,
    settlementNotice,
    expiryDate: contract.expiry_date,
    expiryType: contract.expiry_type,
    dteDays: contract.dte_days,
    unit: contract.unit,
    quoteCurrency,
    settleCurrency: scan.settle_currency,
    settlementType: scan.settlement_type,
    autoLoadDepth: false,
    sections: [
      {
        title: "报价与收益",
        items: [
          { key: "bid", label: `买一 / 卖一（${usdUnitLabel}）`, value: `${formatOptionNumber(contract.bid, 12)} / ${formatOptionNumber(contract.ask, 12)}` },
          { key: "mark", label: `中间价 / 标记价（${usdUnitLabel}）`, value: `${formatOptionNumber(contract.mid, 12)} / ${formatOptionNumber(contract.mark, 12)}` },
          ...(nativeQuote ? [
            {
              key: "native-bid-ask",
              label: `原生买一 / 卖一（${quoteCurrency}）`,
              value: `${formatOptionNumber(nativeQuote.bid, 6)} / ${formatOptionNumber(nativeQuote.ask, 6)}`
            },
            {
              key: "native-mark",
              label: `原生标记价（${quoteCurrency}）`,
              value: formatOptionNumber(nativeQuote.mark, 6)
            },
            {
              key: "native-limit",
              label: `原生建议限价（${quoteCurrency}）`,
              value: formatOptionNumber(nativeQuote.suggestedLimit, 6)
            },
            {
              key: "native-premium",
              label: `原生所选口径权利金（${quoteCurrency}）`,
              value: formatOptionNumber(nativeQuote.premium, 6)
            },
            {
              key: "native-fee",
              label: `原生开仓费 / 张（${quoteCurrency}）`,
              value: formatOptionNumber(nativeQuote.fee, 8)
            }
          ] : []),
          { key: "limit", label: `建议限价（${usdUnitLabel}）`, value: formatOptionNumber(contract.suggested_limit_price, 12) },
          { key: "premium", label: `所选口径权利金（${usdUnitLabel}）`, value: formatOptionNumber(contract.premium, 12) },
          { key: "breakeven", label: `净接货成本（${usdUnitLabel}）`, value: formatOptionNumber(contract.net_breakeven) },
          { key: "safety", label: "安全垫", value: formatOptionPercent(contract.safety_cushion_pct) },
          { key: "roi", label: "净年化", value: formatOptionPercent(contract.net_apr_pct) },
          { key: "qty", label: "可卖张数", value: formatOptionQty(contract.sell_qty) }
        ]
      },
      {
        title: "Greeks 与波动率",
        items: [
          { key: "delta", label: "Delta", value: formatOptionNumber(contract.delta, 8) },
          { key: "theta", label: "Theta", value: formatOptionNumber(contract.theta, 8) },
          { key: "gamma", label: "Gamma", value: formatOptionNumber(contract.gamma, 8) },
          { key: "vega", label: "Vega", value: formatOptionNumber(contract.vega, 8) },
          { key: "mark-iv", label: "标记 IV", value: formatOptionVolatility(contract.mark_iv) },
          { key: "atm-iv", label: "同到期 ATM IV", value: formatOptionVolatility(contract.atm_iv) },
          { key: "bid-iv", label: "买一 IV", value: formatOptionVolatility(contract.bid_iv) },
          { key: "ask-iv", label: "卖一 IV", value: formatOptionVolatility(contract.ask_iv) },
          { key: "skew", label: "Skew", value: formatOptionPoints(contract.skew_abs) },
          { key: "bid-skew", label: "买一 Skew", value: formatOptionPoints(contract.bid_skew_abs) },
          { key: "skew-ratio", label: "标记 IV / ATM IV", value: formatOptionNumber(contract.skew_ratio, 4) },
          { key: "term", label: "期限利差（相对 30D）", value: formatOptionPoints(contract.term_spread_vs_30d) }
        ]
      },
      {
        title: "交易手续费 · 每张",
        items: [
          { key: "fee-rate", label: "费率", value: formatOptionPercent(effectiveFeeRate * 100, 10) },
          { key: "fee-nominal", label: "按指数价计算（USDT）", value: formatOptionNumber(nominalFee, 12) },
          { key: "fee-cap", label: `权利金的 ${formatOptionPercent(effectiveFeeCap * 100, 10)} 上限（USDT）`, value: formatOptionNumber(capFee, 12) },
          { key: "fee", label: "实际计入（USDT）", value: formatOptionNumber(contract.fee_per_contract, 12) },
          { key: "fee-cap-applied", label: "手续费触顶", value: contract.fee_cap_applied == null ? "—" : contract.fee_cap_applied ? "是" : "否" },
          { key: "fee-drag", label: "扣费占权利金", value: formatOptionPercent(contract.fee_drag_pct) }
        ]
      }
    ]
  };
}

type KeyedSnapshot<T> = { queryKey: string; data: T };
type InFlightRequest = { key: string; controller: AbortController };
interface MarketMeta {
  exchange: RadarExchange | "multi";
  underlying: RadarUnderlying;
  indexPrice: number | null;
  asOfMs: number;
  indexTimeMs: number | null;
  stale: boolean;
}

export function OptionsPutPage() {
  const { token } = theme.useToken();
  const [initial] = useState(readPreferences);
  const [filters, setFilters] = useState(initial.filters);
  const [autoRefresh, setAutoRefresh] = useState(initial.autoRefresh);
  const [customFeeRate, setCustomFeeRate] = useState(initial.customFeeRate);
  const [customFeeCap, setCustomFeeCap] = useState(initial.customFeeCap);
  const [customMinPremium, setCustomMinPremium] = useState(initial.customMinPremium);
  const draftEditedRef = useRef({
    fee_rate: false,
    fee_cap_ratio: false,
    min_premium_usdt: false
  });
  const [activeTab, setActiveTab] = useState<PrimaryTabKey>(readInitialPrimaryTab);
  const [arbMode, setArbMode] = useState<ArbitrageMode>("cross_exchange");
  const [form] = Form.useForm<FormFilters>();
  const [filterError, setFilterError] = useState<string | null>(null);
  const [showAll, setShowAll] = useState(false);

  // 卖 Put 状态（缓存键与展示键统一为 sellPutKey）
  const [snapshot, setSnapshot] = useState<KeyedSnapshot<RadarSellPutScanResponse> | null>(null);
  const snapshotRef = useRef<KeyedSnapshot<RadarSellPutScanResponse> | null>(null);
  const [loading, setLoading] = useState(true);
  const [errorState, setErrorState] = useState<{ queryKey: string; message: string } | null>(null);
  const activeSellPutRequest = useRef<InFlightRequest | null>(null);

  // 市场状态条状态
  const [regimeSnapshot, setRegimeSnapshot] = useState<KeyedSnapshot<MarketRegimeResponse> | null>(null);
  const [regimeLoading, setRegimeLoading] = useState(true);
  const [regimeErrorState, setRegimeErrorState] = useState<{ queryKey: string; message: string } | null>(null);
  const activeRegimeRequest = useRef<InFlightRequest | null>(null);

  // 子 Tab 刷新信号 & 市场元信息汇总
  const [forceRefreshNonce, setForceRefreshNonce] = useState(0);
  const [autoRefreshNonce, setAutoRefreshNonce] = useState(0);
  const [tabMarketMeta, setTabMarketMeta] = useState<Partial<Record<Exclude<PrimaryTabKey, "sell-put" | "arbitrage" | "monitor">, MarketMeta>>>({});
  const [arbMarketMeta, setArbMarketMeta] = useState<ArbitrageMarketMeta | null>(null);
  const [arbLoading, setArbLoading] = useState(false);
  const [monitorLoading, setMonitorLoading] = useState(false);

  // 通用盘口抽屉 & 快捷登记持仓联动
  const [depthTarget, setDepthTarget] = useState<RadarDepthTarget | null>(null);
  const [pendingPositionDraft, setPendingPositionDraft] = useState<QuickPositionDraft | null>(null);
  const draftNonceRef = useRef(0);

  const navigatePrimaryTab = useCallback((nextTab: PrimaryTabKey) => {
    setActiveTab(nextTab);
    writeTabToUrl(nextTab);
  }, []);

  useEffect(() => {
    const syncTabFromUrl = () => {
      setActiveTab(parseTabFromSearch(window.location.search));
    };
    window.addEventListener("popstate", syncTabFromUrl);
    window.addEventListener("taoli1:navigate", syncTabFromUrl);
    return () => {
      window.removeEventListener("popstate", syncTabFromUrl);
      window.removeEventListener("taoli1:navigate", syncTabFromUrl);
    };
  }, []);

  function updateFilters(change: Partial<Filters>) {
    setFilters((previous) => Object.entries(change).every(([key, value]) => previous[key as keyof Filters] === value)
      ? previous : { ...previous, ...change });
  }

  function switchUnderlying(nextUnderlying: RadarUnderlying) {
    if (nextUnderlying === filters.underlying) return;
    const nextMinPremium = customMinPremium
      ? filters.min_premium_usdt
      : DEFAULT_MIN_PREMIUM_BY_UNDERLYING[nextUnderlying];
    const formPatch: Partial<FormFilters> = {
      target_buy_price: null
    };
    if (!customMinPremium && !draftEditedRef.current.min_premium_usdt) {
      formPatch.min_premium_usdt = nextMinPremium;
    }
    form.setFieldsValue(formPatch);
    setFilterError(null);
    setDepthTarget(null);
    updateFilters({
      underlying: nextUnderlying,
      target_buy_price: null,
      min_premium_usdt: nextMinPremium
    });
  }

  function switchExchange(nextExchange: RadarExchange) {
    if (nextExchange === filters.exchange) return;
    const nextFee = EXCHANGE_DEFAULT_FEES[nextExchange];
    const nextRate = customFeeRate ? filters.fee_rate : nextFee.fee_rate;
    const nextCap = customFeeCap ? filters.fee_cap_ratio : nextFee.fee_cap_ratio;
    const formPatch: Partial<FormFilters> = {};
    if (!customFeeRate && !draftEditedRef.current.fee_rate) {
      formPatch.fee_rate = Number((nextRate * 100).toFixed(10));
    }
    if (!customFeeCap && !draftEditedRef.current.fee_cap_ratio) {
      formPatch.fee_cap_ratio = Number((nextCap * 100).toFixed(10));
    }
    if (Object.keys(formPatch).length > 0) {
      form.setFieldsValue(formPatch);
    }
    setFilterError(null);
    setDepthTarget(null);
    updateFilters({
      exchange: nextExchange,
      fee_rate: nextRate,
      fee_cap_ratio: nextCap
    });
  }

  function submitFilters(values: FormFilters) {
    const next = {
      ...values,
      target_buy_price: values.target_buy_price == null ? null : roundDecimal12(values.target_buy_price),
      capital_usdt: roundDecimal12(values.capital_usdt),
      max_spread_pct: roundDecimal12(values.max_spread_pct),
      min_premium_usdt: roundDecimal12(values.min_premium_usdt),
      fee_rate: Number((values.fee_rate / 100).toFixed(12)),
      fee_cap_ratio: Number((values.fee_cap_ratio / 100).toFixed(12))
    };
    if (numericKeys.some((key) => (key !== "target_buy_price" || next[key] != null) && !validNumber(key, next[key]))) {
      setFilterError("请检查资金、目标价和高级筛选的数值范围。");
      return;
    }
    if (next.min_dte_days > next.max_dte_days || next.min_abs_delta > next.max_abs_delta) {
      setFilterError("到期天数与 |Delta| 的下限须小于或等于上限。");
      return;
    }
    if (draftEditedRef.current.fee_rate || Math.abs(next.fee_rate - filters.fee_rate) >= 1e-12) {
      setCustomFeeRate(true);
    }
    if (draftEditedRef.current.fee_cap_ratio || Math.abs(next.fee_cap_ratio - filters.fee_cap_ratio) >= 1e-12) {
      setCustomFeeCap(true);
    }
    if (draftEditedRef.current.min_premium_usdt || Math.abs(next.min_premium_usdt - filters.min_premium_usdt) >= 1e-12) {
      setCustomMinPremium(true);
    }
    draftEditedRef.current = { fee_rate: false, fee_cap_ratio: false, min_premium_usdt: false };
    setFilterError(null);
    updateFilters(next);
  }

  function restoreDefaults() {
    const marketDefaults = makeDefaultSellPutFilters(filters.exchange, filters.underlying);
    setCustomFeeRate(false);
    setCustomFeeCap(false);
    setCustomMinPremium(false);
    draftEditedRef.current = { fee_rate: false, fee_cap_ratio: false, min_premium_usdt: false };
    form.resetFields();
    form.setFieldsValue(formValues(marketDefaults));
    updateFilters(marketDefaults);
    setFilterError(null);
  }

  useEffect(() => {
    try {
      window.localStorage.setItem(storageKey, JSON.stringify({
        ...filters,
        customFeeRate,
        customFeeCap,
        customMinPremium,
        autoRefresh
      }));
    } catch {
      // 浏览器禁用存储时仍可使用本次筛选。
    }
  }, [filters, autoRefresh, customFeeRate, customFeeCap, customMinPremium]);

  const regimeKey = filters.underlying;
  const latestRegimeKeyRef = useRef(regimeKey);
  latestRegimeKeyRef.current = regimeKey;

  const cancelRegimeRequest = useCallback(() => {
    if (activeRegimeRequest.current) {
      activeRegimeRequest.current.controller.abort();
      activeRegimeRequest.current = null;
      setRegimeLoading(false);
    }
  }, []);

  const loadRegime = useCallback(async (force = false) => {
    const requestKey = regimeKey;
    if (activeRegimeRequest.current?.key === requestKey && !force) return;
    activeRegimeRequest.current?.controller.abort();
    const controller = new AbortController();
    activeRegimeRequest.current = { key: requestKey, controller };
    setRegimeLoading(true);
    setRegimeErrorState(null);
    try {
      const data = await getOptionsRadarRegime(
        { underlying: requestKey, force: force || undefined },
        controller.signal
      );
      if (
        controller.signal.aborted
        || activeRegimeRequest.current?.controller !== controller
        || latestRegimeKeyRef.current !== requestKey
      ) {
        return;
      }
      setRegimeSnapshot({ queryKey: requestKey, data });
    } catch (cause) {
      if (
        !controller.signal.aborted
        && activeRegimeRequest.current?.controller === controller
        && latestRegimeKeyRef.current === requestKey
      ) {
        setRegimeErrorState({
          queryKey: requestKey,
          message: cause instanceof Error ? cause.message : "加载市场波动率状态失败"
        });
      }
    } finally {
      if (activeRegimeRequest.current?.controller === controller) {
        activeRegimeRequest.current = null;
        setRegimeLoading(false);
      }
    }
  }, [regimeKey]);

  useEffect(() => {
    void loadRegime(false);
    return () => {
      cancelRegimeRequest();
    };
  }, [cancelRegimeRequest, loadRegime]);

  const sellPutKey = useMemo(() => JSON.stringify(filters), [filters]);
  const latestSellPutKeyRef = useRef(sellPutKey);
  latestSellPutKeyRef.current = sellPutKey;

  const cancelSellPutRequest = useCallback(() => {
    if (activeSellPutRequest.current) {
      activeSellPutRequest.current.controller.abort();
      activeSellPutRequest.current = null;
      setLoading(false);
    }
  }, []);

  const loadSellPut = useCallback(async (force = false) => {
    const requestKey = sellPutKey;
    if (activeSellPutRequest.current?.key === requestKey && !force) return;
    activeSellPutRequest.current?.controller.abort();
    const controller = new AbortController();
    activeSellPutRequest.current = { key: requestKey, controller };
    setLoading(true);
    setErrorState(null);
    try {
      const data = await scanOptionsRadarSellPut({ ...filters, force: force || undefined }, controller.signal);
      if (
        controller.signal.aborted
        || activeSellPutRequest.current?.controller !== controller
        || latestSellPutKeyRef.current !== requestKey
      ) {
        return;
      }
      const nextSnapshot = { queryKey: requestKey, data };
      snapshotRef.current = nextSnapshot;
      setSnapshot(nextSnapshot);
    } catch (cause) {
      if (
        !controller.signal.aborted
        && activeSellPutRequest.current?.controller === controller
        && latestSellPutKeyRef.current === requestKey
      ) {
        setErrorState({
          queryKey: requestKey,
          message: cause instanceof Error ? cause.message : "扫描期权行情失败"
        });
      }
    } finally {
      if (activeSellPutRequest.current?.controller === controller) {
        activeSellPutRequest.current = null;
        setLoading(false);
      }
    }
  }, [filters, sellPutKey]);

  // 严格懒加载：仅当 sell-put 激活且当前查询键尚未加载时发请求。
  useEffect(() => {
    if (activeTab !== "sell-put") {
      cancelSellPutRequest();
      return;
    }
    if (snapshotRef.current?.queryKey !== sellPutKey) {
      void loadSellPut(false);
    } else if (activeSellPutRequest.current && activeSellPutRequest.current.key !== sellPutKey) {
      cancelSellPutRequest();
    }
  }, [activeTab, cancelSellPutRequest, loadSellPut, sellPutKey]);

  useEffect(() => () => {
    cancelSellPutRequest();
  }, [cancelSellPutRequest]);

  const isActiveTabLoading = activeTab === "sell-put"
    ? loading
    : activeTab === "arbitrage"
      ? arbLoading
      : activeTab === "monitor"
        ? monitorLoading
        : false;

  const triggerManualRefresh = useCallback(() => {
    if (isActiveTabLoading) return;
    void loadRegime(true);
    if (activeTab === "sell-put") {
      void loadSellPut(true);
    } else {
      setForceRefreshNonce((n) => n + 1);
    }
  }, [activeTab, isActiveTabLoading, loadRegime, loadSellPut]);

  const triggerAutoRefresh = useCallback(() => {
    void loadRegime(false);
    if (activeTab === "sell-put") {
      void loadSellPut(false);
    } else if (activeTab !== "monitor") {
      setAutoRefreshNonce((n) => n + 1);
    }
  }, [activeTab, loadRegime, loadSellPut]);

  useEffect(() => {
    if (!autoRefresh) return;
    let lastTriggeredAt = Date.now();
    const blurredIntervalMs = Math.min(180_000, refreshIntervalMs * 4);
    let timer: number | null = null;
    const stopTimer = () => {
      if (timer !== null) {
        window.clearInterval(timer);
        timer = null;
      }
    };
    const runNow = () => {
      lastTriggeredAt = Date.now();
      triggerAutoRefresh();
    };
    const tick = () => {
      if (isPageHidden()) return;
      if (isWindowBlurred() && Date.now() - lastTriggeredAt < blurredIntervalMs) return;
      runNow();
    };
    const startTimer = () => {
      stopTimer();
      if (!isPageHidden()) {
        timer = window.setInterval(tick, refreshIntervalMs);
      }
    };
    startTimer();
    const unsubscribe = subscribeVisibilityAndFocus((reason) => {
      if (isPageHidden()) {
        stopTimer();
        return;
      }
      const shouldRun = reason === "visibility"
        || (reason === "focus" && Date.now() - lastTriggeredAt >= refreshIntervalMs);
      if (shouldRun) {
        runNow();
        startTimer();
      } else if (timer === null) {
        startTimer();
      }
    });
    return () => {
      unsubscribe();
      stopTimer();
    };
  }, [autoRefresh, triggerAutoRefresh]);

  const handleSellCallMeta = useCallback((meta: {
    exchange: RadarExchange;
    underlying: RadarUnderlying;
    indexPrice: number | null;
    asOfMs: number;
    indexTimeMs: number | null;
    stale: boolean;
  }) => {
    setTabMarketMeta((prev) => ({ ...prev, "sell-call": meta }));
  }, []);

  const handleBuyMeta = useCallback((meta: {
    exchange: RadarExchange;
    underlying: RadarUnderlying;
    indexPrice: number | null;
    asOfMs: number;
    indexTimeMs: number | null;
    stale: boolean;
  }) => {
    setTabMarketMeta((prev) => ({ ...prev, buy: meta }));
  }, []);

  const handleCompareMeta = useCallback((meta: {
    exchange: "multi";
    underlying: RadarUnderlying;
    indexPrice: number | null;
    asOfMs: number;
    indexTimeMs: null;
    stale: boolean;
  }) => {
    setTabMarketMeta((prev) => ({ ...prev, compare: meta }));
  }, []);

  const handleArbitrageMeta = useCallback((meta: ArbitrageMarketMeta | null) => {
    setArbMarketMeta(meta);
  }, []);

  const scan = snapshot?.queryKey === sellPutKey ? snapshot.data : null;
  const error = errorState?.queryKey === sellPutKey ? errorState.message : null;
  const regimeError = regimeErrorState?.queryKey === regimeKey ? regimeErrorState.message : null;
  const contracts = useMemo(() => new Map(scan?.contracts.map((contract) => [contract.symbol, contract])), [scan]);
  const eligible = useMemo(() => scan?.contracts.filter((contract) => contract.meets_filter) ?? [], [scan]);
  const allContractsOrdered = useMemo(() => {
    if (!scan) return [];
    return [...scan.contracts].sort((a, b) => Number(b.meets_filter) - Number(a.meets_filter) || b.score - a.score);
  }, [scan]);
  const termsByDate = useMemo(() => new Map(scan?.term_structure.map((term) => [term.expiry_date, term])), [scan]);

  const handleQuickRecordPosition = useCallback((draft: Omit<QuickPositionDraft, "nonce">) => {
    setDepthTarget(null);
    setPendingPositionDraft({ ...draft, nonce: ++draftNonceRef.current });
    navigatePrimaryTab("monitor");
  }, [navigatePrimaryTab]);

  const handleOpenRadarDepth = useCallback((rawTarget: RadarDepthTarget) => {
    const normalizedExchange = rawTarget.exchange.toLowerCase();
    const normalizedUnderlying = rawTarget.underlying.toUpperCase();
    if (
      (normalizedExchange !== "binance" && normalizedExchange !== "okx")
      || (normalizedUnderlying !== "BTC" && normalizedUnderlying !== "ETH")
    ) {
      setDepthTarget(rawTarget);
      return;
    }
    const exchange = normalizedExchange as PositionExchange;
    const underlying = normalizedUnderlying as MonitorUnderlying;
    const parsed = parseOptionSymbolMeta(rawTarget.symbol, rawTarget.expiryDate);

    // 仅当交易所、标的、合约类型精确匹配当前卖 Put 快照时，才读取结构化合约元数据；
    // 严禁把卖 Put 的买一价套给买方（orderSide === "buy"），也严禁从展示文案用正则抠数字。
    const exactPutContract = scan
      && scan.exchange.toLowerCase() === exchange
      && scan.underlying.toUpperCase() === underlying
      && rawTarget.side === "PUT"
      ? contracts.get(rawTarget.symbol)
      : undefined;
    const isExactSellPutQuote = Boolean(exactPutContract && rawTarget.orderSide === "sell");
    const putNative = isExactSellPutQuote
      && exactPutContract
      && exchange === "okx"
      && (scan?.quote_currency ?? underlying).toUpperCase() === underlying
      ? readNativeQuote(scan?.native_quotes?.[exactPutContract.symbol])
      : null;

    const draft: Omit<QuickPositionDraft, "nonce"> = {
      exchange,
      underlying,
      symbol: rawTarget.symbol,
      side: rawTarget.side,
      position_side: rawTarget.orderSide === "sell" ? "short" : "long",
      strike: positiveNumberToDecimalStr(exactPutContract?.strike) ?? parsed.strike,
      expiry_ms: (exactPutContract && Number.isFinite(exactPutContract.expiry_ms) && exactPutContract.expiry_ms > 0)
        ? exactPutContract.expiry_ms
        : parsed.expiryMs,
      unit: positiveNumberToDecimalStr(exactPutContract?.unit ?? rawTarget.unit),
      settlement_type: rawTarget.settlementType ?? (exchange === "okx" ? "inverse" : "linear"),
      quantity_contracts: positiveNumberToDecimalStr(rawTarget.orderQty),
      entry_price_usd: isExactSellPutQuote && exactPutContract
        ? positiveNumberToDecimalStr(exactPutContract.premium ?? exactPutContract.bid ?? exactPutContract.mark)
        : null,
      entry_native_price: isExactSellPutQuote && exchange === "okx"
        ? positiveNumberToDecimalStr(putNative?.premium ?? putNative?.bid ?? putNative?.mark)
        : null
    };

    const quickSection = {
      title: "持仓与提醒联动",
      items: [
        {
          key: "quick-record-position",
          label: "登记至监控台账",
          value: (
            <Button
              type="primary"
              size="small"
              onClick={() => handleQuickRecordPosition(draft)}
            >
              一键登记持仓并提醒
            </Button>
          )
        }
      ]
    };

    setDepthTarget({
      ...rawTarget,
      sections: [quickSection, ...(rawTarget.sections ?? [])]
    });
  }, [contracts, handleQuickRecordPosition, scan]);

  const handleQuickRecordPut = useCallback((contract: PutContract) => {
    if (!scan) return;
    const exchange: PositionExchange = scan.exchange.toLowerCase() === "okx" ? "okx" : "binance";
    const underlying: MonitorUnderlying = scan.underlying.toUpperCase() === "ETH" ? "ETH" : "BTC";
    const nativeQuote = exchange === "okx" && (scan.quote_currency || underlying).toUpperCase() === underlying
      ? readNativeQuote(scan.native_quotes?.[contract.symbol])
      : null;
    handleQuickRecordPosition({
      exchange,
      underlying,
      symbol: contract.symbol,
      side: "PUT",
      position_side: "short",
      strike: positiveNumberToDecimalStr(contract.strike),
      expiry_ms: Number.isFinite(contract.expiry_ms) && contract.expiry_ms > 0 ? contract.expiry_ms : null,
      unit: positiveNumberToDecimalStr(contract.unit),
      settlement_type: scan.settlement_type ?? (exchange === "okx" ? "inverse" : "linear"),
      quantity_contracts: positiveNumberToDecimalStr(contract.sell_qty),
      entry_price_usd: positiveNumberToDecimalStr(contract.premium ?? contract.bid ?? contract.mark),
      entry_native_price: exchange === "okx"
        ? positiveNumberToDecimalStr(nativeQuote?.premium ?? nativeQuote?.bid ?? nativeQuote?.mark)
        : null
    });
  }, [handleQuickRecordPosition, scan]);

  const selectPutContract = useCallback((contract: PutContract) => {
    if (!scan) return;
    handleOpenRadarDepth(buildSellPutDepthTarget(contract, scan, filters.fee_rate, filters.fee_cap_ratio));
  }, [filters.fee_cap_ratio, filters.fee_rate, handleOpenRadarDepth, scan]);

  const isOkxSellPut = filters.exchange === "okx";
  const quoteCurrency = scan?.quote_currency || (isOkxSellPut ? filters.underlying : "USDT");

  const columns: ColumnsType<PutContract> = [
    {
      title: "合约",
      dataIndex: "symbol",
      render: (symbol: string, contract) => {
        const nativeQuote = isOkxSellPut ? readNativeQuote(scan?.native_quotes?.[symbol]) : null;
        return (
          <div className="options-radar-symbol-cell">
            <Button
              type="link"
              size="small"
              className="options-put-contract-button"
              onClick={(event) => { event.stopPropagation(); selectPutContract(contract); }}
            >
              {symbol}
            </Button>
            {nativeQuote && (
              <Typography.Text type="secondary" className="options-radar-subtext">
                原生买一 {formatOptionNumber(nativeQuote.bid, 4)} / 卖一 {formatOptionNumber(nativeQuote.ask, 4)} {quoteCurrency}
              </Typography.Text>
            )}
          </div>
        );
      }
    },
    { title: "到期 / 剩余天数", render: (_, contract) => `${contract.expiry_date} / ${formatOptionNumber(contract.dte_days)}` },
    sortableMetric("综合评分", "score"),
    sortableMetric("净年化", "net_apr_pct", formatOptionPercent),
    sortableMetric("单张日薪（USDT）", "daily_yield_per_contract"),
    sortableMetric("资金日薪（USDT）", "capital_daily_yield_usdt"),
    sortableMetric("净接货成本（USDT）", "net_breakeven"),
    sortableMetric("安全垫", "safety_cushion_pct", formatOptionPercent),
    sortableMetric("点差", "spread_pct", formatOptionPercent),
    sortableMetric("IV", "mark_iv", formatOptionVolatility),
    sortableMetric("Skew", "skew_abs", formatOptionPoints),
    sortableMetric("|Delta|", "abs_delta", (value) => formatOptionNumber(value, 4)),
    {
      title: "信号",
      render: (_, contract) => (
        <ContractSignals
          contract={contract}
          termSignal={termsByDate.get(contract.expiry_date)?.structure_signal}
          hasTarget={filters.target_buy_price != null}
        />
      )
    },
    {
      title: "操作",
      key: "record-position",
      render: (_, contract) => (
        <Button
          size="small"
          onClick={(event) => {
            event.stopPropagation();
            handleQuickRecordPut(contract);
          }}
        >
          登记持仓
        </Button>
      )
    }
  ];

  const currentRegime = regimeSnapshot
    && regimeSnapshot.queryKey === regimeKey
    && regimeSnapshot.data.underlying.toUpperCase() === filters.underlying
    ? regimeSnapshot.data
    : null;

  const isCrossArbView = activeTab === "arbitrage" && arbMode === "cross_exchange";
  const isMonitorView = activeTab === "monitor";
  const isMultiExchangeView = activeTab === "compare" || isCrossArbView;

  // 顶部行情卡片严格同源：仅使用与当前 (underlying, exchange, activeTab, arbMode/queryKey) 完全匹配的单一快照；
  // 价格与来源/时间/陈旧态成组展示，绝不把 regime 的价格配上另一响应的时间或陈旧标记。
  const activeTabSource: MarketMeta | null = (() => {
    if (activeTab === "monitor") return null;
    if (activeTab === "sell-put") {
      if (!scan) return null;
      return {
        exchange: filters.exchange,
        underlying: filters.underlying,
        indexPrice: scan.index_price > 0 ? scan.index_price : null,
        asOfMs: scan.as_of_ms,
        indexTimeMs: scan.index_time_ms,
        stale: scan.stale
      };
    }
    if (activeTab === "arbitrage") {
      if (!arbMarketMeta) return null;
      if (arbMarketMeta.subMode !== arbMode || arbMarketMeta.underlying !== filters.underlying) return null;
      if (arbMode === "cross_exchange") {
        return arbMarketMeta.exchange === "multi" ? arbMarketMeta : null;
      }
      return arbMarketMeta.exchange === filters.exchange ? arbMarketMeta : null;
    }
    const meta = tabMarketMeta[activeTab];
    if (!meta || meta.underlying !== filters.underlying) return null;
    if (activeTab === "compare") {
      return meta.exchange === "multi" ? meta : null;
    }
    return meta.exchange === filters.exchange ? meta : null;
  })();

  const regimeMarketSource: MarketMeta | null = currentRegime ? {
    exchange: "multi",
    underlying: filters.underlying,
    indexPrice: currentRegime.spot_price != null && currentRegime.spot_price > 0 ? currentRegime.spot_price : null,
    asOfMs: currentRegime.as_of_ms,
    indexTimeMs: null,
    stale: currentRegime.stale
  } : null;

  const hasOwnTabPrice = activeTabSource?.indexPrice != null;
  const isRegimePriceFallback = !hasOwnTabPrice && regimeMarketSource?.indexPrice != null;
  const isSplitCrossPriceAndScan = Boolean(activeTabSource && !hasOwnTabPrice);
  const priceSource: MarketMeta | null = hasOwnTabPrice
    ? activeTabSource
    : regimeMarketSource?.indexPrice != null
      ? regimeMarketSource
      : null;
  const statusSource: MarketMeta | null = activeTabSource ?? regimeMarketSource;
  const isStatusRegimeFallback = !activeTabSource && regimeMarketSource != null;

  const displaySpotPrice = priceSource?.indexPrice ?? null;
  const displayAsOfMs = statusSource?.asOfMs ?? null;
  const displayIndexTimeMs = statusSource?.indexTimeMs ?? null;
  const displayStale = statusSource?.stale ?? false;

  const palette = {
    "--options-put-primary": token.colorPrimary,
    "--options-put-surface": token.colorBgContainer,
    "--options-put-border": token.colorBorderSecondary,
    "--options-put-text": token.colorText,
    "--options-put-secondary": token.colorTextSecondary,
    "--options-put-bg-subtle": token.colorFillAlter,
    "--options-put-success": token.colorSuccess,
    "--options-put-warning": token.colorWarning,
    "--options-put-error": token.colorError,
    "--options-put-info": token.colorInfo
  } as CSSProperties;

  const sellPutPane = (
    <div className="options-put-pane" aria-label="卖 Put 抄底工作区">
      {isOkxSellPut && (
        <Alert
          type="warning"
          showIcon
          message="OKX 币本位卖 Put 风险提醒（非足额 USDT 担保）"
          description={scan?.settlement_notice || OKX_PUT_SETTLEMENT_FALLBACK}
        />
      )}

      <Card size="small" className="options-put-workbench">
        <div className="options-put-decision-controls">
          <div className="options-put-control">
            <Typography.Text type="secondary">定价口径</Typography.Text>
            <Segmented<Filters["price_basis"]>
              aria-label="定价口径"
              options={[
                { value: "bid", label: "买一 Bid" },
                { value: "mid", label: "中间价 Mid" },
                { value: "mark", label: "标记价 Mark" }
              ]}
              value={filters.price_basis}
              onChange={(price_basis) => updateFilters({ price_basis })}
            />
          </div>
          {scan?.price_basis && scan.price_basis !== "bid" && (
            <Tag>收益按所选价格估算 · 可成交报价见买盘</Tag>
          )}
          {loading && !scan && (
            <Space><Spin size="small" /><Typography.Text type="secondary">正在扫描行情…</Typography.Text></Space>
          )}
        </div>

        {!!scan?.partial_warnings.length && (
          <Collapse
            size="small"
            items={[{
              key: "warnings",
              label: `部分行情缺失（${scan.partial_warnings.length}）`,
              children: <ul className="options-put-notes">{scan.partial_warnings.map((warning, index) => <li key={index}>{warning}</li>)}</ul>
            }]}
          />
        )}

        <Form<FormFilters>
          name="sell-put-filters"
          form={form}
          layout="vertical"
          initialValues={formValues(initial.filters)}
          onFinish={submitFilters}
          onFinishFailed={() => setFilterError("请展开高级筛选检查必填项与数值范围。")}
          onValuesChange={(changedValues) => {
            setFilterError(null);
            if ("fee_rate" in changedValues) draftEditedRef.current.fee_rate = true;
            if ("fee_cap_ratio" in changedValues) draftEditedRef.current.fee_cap_ratio = true;
            if ("min_premium_usdt" in changedValues) draftEditedRef.current.min_premium_usdt = true;
          }}
        >
          <div className="options-put-core-filters">
            <NumericFilter name="target_buy_price" />
            <NumericFilter name="capital_usdt" />
            <Form.Item className="options-put-apply">
              <Button type="primary" htmlType="submit">应用筛选</Button>
            </Form.Item>
          </div>
          <Collapse
            size="small"
            items={[{
              key: "advanced",
              label: "高级筛选",
              forceRender: true,
              children: (
                <>
                  <div className="options-put-advanced-grid">
                    {advancedFields.map((key) => <NumericFilter name={key} key={key} />)}
                  </div>
                  <Space size={[16, 8]} wrap>
                    <Form.Item name="only_major_expiries" valuePropName="checked" noStyle>
                      <Checkbox>仅看周五/月底/季度主力到期日</Checkbox>
                    </Form.Item>
                    <Form.Item name="otm_only" valuePropName="checked" noStyle>
                      <Checkbox>仅虚值 Put</Checkbox>
                    </Form.Item>
                    <Button onClick={restoreDefaults}>恢复默认</Button>
                  </Space>
                </>
              )
            }]}
          />
        </Form>
        {filterError && <Alert type="error" showIcon message={filterError} />}
      </Card>

      {error && <Alert type="error" showIcon message={error} />}
      {scan && (
        <>
          <TermStructure terms={scan.term_structure} anchor={scan.anchor_30d_atm_iv} />
          <OptionsPutRecommendations recommendations={scan.recommendations} onSelect={selectPutContract} />
        </>
      )}

      <Card size="small" className="options-put-views">
        <Tabs
          items={[
            {
              key: "list",
              label: "优选列表",
              children: (
                <section className="options-put-pane" aria-label="优选合约">
                  <div className="options-put-pane-toolbar">
                    <Checkbox checked={showAll} onChange={(event) => setShowAll(event.target.checked)}>
                      同时查看未通过筛选的合约
                    </Checkbox>
                    {scan && <Typography.Text type="secondary">通过 {eligible.length} / {scan.contracts.length} 份合约</Typography.Text>}
                    <Tooltip trigger={["hover", "focus"]} title="相对同到期 ATM IV 高至少 3 个百分点时标记为高 Skew。">
                      <Button type="text" size="small" className="options-radar-tooltip-trigger">
                        高 Skew ≥ 3 个百分点
                      </Button>
                    </Tooltip>
                  </div>
                  <Table<PutContract>
                    size="small"
                    rowKey="symbol"
                    columns={columns}
                    dataSource={showAll ? allContractsOrdered : eligible}
                    pagination={{ defaultPageSize: 12, pageSizeOptions: [12, 24, 48], showSizeChanger: true }}
                    scroll={{ x: "max-content" }}
                    locale={{ emptyText: loading ? "正在扫描行情…" : "暂无符合条件的合约" }}
                    onRow={(contract) => ({ onClick: () => selectPutContract(contract), className: "options-put-contract-row" })}
                  />
                </section>
              )
            },
            {
              key: "matrix",
              label: "跨到期日矩阵",
              children: (
                <OptionsPutMatrix
                  matrix={scan?.matrix}
                  onSelect={(symbol) => {
                    const contract = contracts.get(symbol);
                    if (contract) selectPutContract(contract);
                  }}
                />
              )
            },
            {
              key: "pyramid",
              label: "金字塔阶梯",
              children: (
                <OptionsPutPyramid
                  plan={scan?.pyramid ?? null}
                  loading={loading && !scan}
                  mode={filters.pyramid_mode}
                  weights={filters.pyramid_weights}
                  onModeChange={(pyramid_mode) => updateFilters({ pyramid_mode })}
                  onWeightsChange={(pyramid_weights) => updateFilters({ pyramid_weights })}
                />
              )
            }
          ]}
        />
      </Card>
    </div>
  );

  return (
    <div className="page options-put-page" style={palette}>
      <Card size="small" className="options-put-workbench">
        <div className="options-put-heading">
          <div>
            <Typography.Title level={4}>期权雷达</Typography.Title>
            <Typography.Text type="secondary">
              Binance USDT · OKX 币本位 · Deribit 全球基准锚 · 只读分析
            </Typography.Text>
          </div>
          <Space wrap>
            <Switch checked={autoRefresh} onChange={setAutoRefresh} aria-label="自动刷新（20 秒）" />
            <Typography.Text>自动刷新（20 秒）</Typography.Text>
            <Button
              aria-label="立即刷新"
              icon={<ReloadOutlined aria-hidden />}
              loading={isActiveTabLoading}
              disabled={isActiveTabLoading}
              onClick={triggerManualRefresh}
            >
              立即刷新
            </Button>
          </Space>
        </div>

        <div className="options-put-decision-controls">
          <div className="options-put-control">
            <Typography.Text type="secondary">币种</Typography.Text>
            <Segmented<RadarUnderlying>
              aria-label="币种"
              options={["BTC", "ETH"]}
              value={filters.underlying}
              onChange={switchUnderlying}
            />
          </div>
          <div className="options-put-control">
            <Space size={6}>
              <Typography.Text type="secondary">交易所</Typography.Text>
              {activeTab === "compare" && <Tag className="options-put-signal">比价视图自动对比双所</Tag>}
              {isCrossArbView && <Tag className="options-put-signal">跨所扫描自动对比双所</Tag>}
            </Space>
            <Segmented<RadarExchange>
              aria-label="交易所"
              disabled={isMultiExchangeView}
              options={[
                { value: "binance", label: "Binance" },
                { value: "okx", label: "OKX" }
              ]}
              value={filters.exchange}
              onChange={switchExchange}
            />
          </div>
          <div className="options-put-control options-put-quote">
            <Space size={6} wrap>
              <Typography.Text type="secondary">{filters.underlying} 现货指数价</Typography.Text>
              {isRegimePriceFallback && !isMonitorView && (
                <Tag className="options-radar-tag-neutral">
                  {isMultiExchangeView ? "来源：市场体制参考" : "回退：市场体制参考（非单所指数）"}
                </Tag>
              )}
            </Space>
            <Typography.Text strong className="options-put-quote-value">
              {displaySpotPrice != null ? `${formatOptionNumber(displaySpotPrice)} USDT` : "—"}
            </Typography.Text>
            {isSplitCrossPriceAndScan && regimeMarketSource && regimeMarketSource.indexPrice != null && (
              <Space size={6} wrap>
                <Typography.Text type="secondary" className="options-radar-subtext">
                  体制参考更新 {formatOptionTime(regimeMarketSource.asOfMs)}（北京时间）
                </Typography.Text>
                {regimeMarketSource.stale && <Tag color="warning">体制参考陈旧</Tag>}
              </Space>
            )}
          </div>
        </div>

        <div className="options-put-market-status" aria-live="polite">
          {displayAsOfMs != null ? (
            <>
              <Typography.Text type="secondary">
                {isStatusRegimeFallback
                  ? `体制参考更新 ${formatOptionTime(displayAsOfMs)}（北京时间）`
                  : isSplitCrossPriceAndScan
                    ? `${isCrossArbView ? "跨所套利扫描更新" : "当前视图扫描更新"} ${formatOptionTime(displayAsOfMs)}（北京时间）`
                    : `行情更新 ${formatOptionTime(displayAsOfMs)}（北京时间）`}
                {displayIndexTimeMs != null && ` · 指数 ${formatOptionTime(displayIndexTimeMs)}`}
              </Typography.Text>
              {displayStale && (
                <Tag color="warning">
                  {isSplitCrossPriceAndScan && isCrossArbView ? "扫描行情陈旧" : "行情陈旧"}
                </Tag>
              )}
              {isActiveTabLoading && <Spin size="small" aria-label="更新行情中" />}
            </>
          ) : (
            (isActiveTabLoading || regimeLoading) && (
              <Space><Spin size="small" /><Typography.Text type="secondary">正在扫描行情…</Typography.Text></Space>
            )
          )}
        </div>
      </Card>

      <MarketRegimeBanner
        data={currentRegime}
        loading={regimeLoading}
        error={regimeError}
        onRetry={() => void loadRegime(true)}
      />

      <Tabs
        className="options-radar-primary-tabs"
        activeKey={activeTab}
        onChange={(key) => navigatePrimaryTab(key as PrimaryTabKey)}
        items={[
          {
            key: "sell-put",
            label: "卖 Put 抄底",
            children: sellPutPane
          },
          {
            key: "sell-call",
            label: "卖 Call 备兑",
            children: (
              <SellCallTab
                exchange={filters.exchange}
                underlying={filters.underlying}
                active={activeTab === "sell-call"}
                forceRefreshNonce={forceRefreshNonce}
                autoRefreshNonce={autoRefreshNonce}
                onOpenDepth={handleOpenRadarDepth}
                onMarketMeta={handleSellCallMeta}
              />
            )
          },
          {
            key: "buy",
            label: "买方优选",
            children: (
              <BuyOptionsTab
                exchange={filters.exchange}
                underlying={filters.underlying}
                active={activeTab === "buy"}
                forceRefreshNonce={forceRefreshNonce}
                autoRefreshNonce={autoRefreshNonce}
                onOpenDepth={handleOpenRadarDepth}
                onMarketMeta={handleBuyMeta}
              />
            )
          },
          {
            key: "compare",
            label: "跨所比价",
            children: (
              <ExchangeCompareTab
                underlying={filters.underlying}
                active={activeTab === "compare"}
                forceRefreshNonce={forceRefreshNonce}
                autoRefreshNonce={autoRefreshNonce}
                onOpenDepth={handleOpenRadarDepth}
                onMarketMeta={handleCompareMeta}
              />
            )
          },
          {
            key: "arbitrage",
            label: "套利扫描",
            children: (
              <ArbitrageTab
                exchange={filters.exchange}
                underlying={filters.underlying}
                active={activeTab === "arbitrage"}
                mode={arbMode}
                onModeChange={setArbMode}
                forceRefreshNonce={forceRefreshNonce}
                autoRefreshNonce={autoRefreshNonce}
                onOpenDepth={handleOpenRadarDepth}
                onMarketMeta={handleArbitrageMeta}
                onLoadingChange={setArbLoading}
              />
            )
          },
          {
            key: "monitor",
            label: "监控与持仓",
            children: (
              <MonitorTab
                active={activeTab === "monitor"}
                defaultExchange={filters.exchange}
                defaultUnderlying={filters.underlying}
                forceRefreshNonce={forceRefreshNonce}
                pendingPositionDraft={pendingPositionDraft}
                onConsumePositionDraft={() => setPendingPositionDraft(null)}
                onOpenDepth={setDepthTarget}
                onLoadingChange={setMonitorLoading}
              />
            )
          }
        ]}
      />

      {depthTarget && (
        <RadarDepthDrawer target={depthTarget} palette={palette} onClose={() => setDepthTarget(null)} />
      )}
    </div>
  );
}
