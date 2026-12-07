import {
  Alert, Button, Card, Checkbox, Collapse, Descriptions, Form, InputNumber, Segmented, Space, Spin,
  Table, Tag, Tooltip, Typography
} from "antd";
import type { ColumnsType } from "antd/es/table";
import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  EXCHANGE_DEFAULT_FEES,
  scanOptionsRadarCalendarArb,
  scanOptionsRadarCrossArb,
  scanOptionsRadarParityArb,
  type ArbitrageMode,
  type CalendarArbCandidate,
  type CalendarArbParams,
  type CalendarArbResponse,
  type CalendarBreakevenStatus,
  type CrossArbCandidate,
  type CrossArbParams,
  type CrossArbResponse,
  type ParityArbCandidate,
  type ParityArbParams,
  type ParityArbResponse,
  type PerpLegSummary,
  type RadarExchange,
  type RadarUnderlying,
  type Side
} from "../../api/optionsRadar";
import {
  expiryTypeLabels,
  formatOptionNumber,
  formatOptionPercent,
  formatOptionPoints,
  formatOptionTime,
  formatOptionVolatility
} from "../optionsPut/OptionsPutRecommendations";
import type { RadarDepthTarget } from "./RadarDepthDrawer";

export interface ArbitrageMarketMeta {
  subMode: ArbitrageMode;
  queryKey: string;
  exchange: RadarExchange | "multi";
  underlying: RadarUnderlying;
  indexPrice: number | null;
  asOfMs: number;
  indexTimeMs: null;
  stale: boolean;
}

export interface ArbitrageTabProps {
  exchange: RadarExchange;
  underlying: RadarUnderlying;
  active: boolean;
  mode: ArbitrageMode;
  onModeChange: (mode: ArbitrageMode) => void;
  forceRefreshNonce: number;
  autoRefreshNonce: number;
  onOpenDepth: (target: RadarDepthTarget) => void;
  onMarketMeta?: (meta: ArbitrageMarketMeta | null) => void;
  onLoadingChange?: (loading: boolean) => void;
}

type SideFilter = "ALL" | Side;
type InFlightRequest = { key: string; controller: AbortController };
type ArbKeyedSnapshot =
  | { mode: "cross_exchange"; queryKey: string; receivedAtMs: number; data: CrossArbResponse }
  | { mode: "parity_perp"; queryKey: string; receivedAtMs: number; data: ParityArbResponse }
  | { mode: "calendar"; queryKey: string; receivedAtMs: number; data: CalendarArbResponse };

const FRESHNESS_MAX_AGE_MS = 30_000;
const HEDGE_Q_DIFF_THRESHOLD = 1e-4;

interface CrossFilters {
  side: SideFilter;
  min_dte_days: number;
  max_dte_days: number;
  only_major_expiries: boolean;
  max_spread_pct: number;
  max_abs_delta: number;
  max_coin_exposure: number;
  min_net_edge_usd: number;
  spot_hedge_fee_rate: number;
}

type CrossFormValues = Omit<CrossFilters, "side">;

interface ParityBaseFilters {
  min_dte_days: number;
  max_dte_days: number;
  only_major_expiries: boolean;
  max_moneyness_pct: number;
  max_spread_pct: number;
  perp_fee_rate: number;
}

interface ParityFormValues extends ParityBaseFilters {
  fee_rate: number;
  fee_cap_ratio: number;
}

interface CalendarBaseFilters {
  side: SideFilter;
  near_min_dte_days: number;
  near_max_dte_days: number;
  far_min_dte_days: number;
  far_max_dte_days: number;
  min_dte_gap_days: number;
  max_moneyness_pct: number;
  max_spread_pct: number;
  min_iv_spread_pts: number;
}

interface CalendarFormValues extends Omit<CalendarBaseFilters, "side"> {
  fee_rate: number;
  fee_cap_ratio: number;
}

const DEFAULT_CROSS_FILTERS: CrossFilters = {
  side: "ALL",
  min_dte_days: 1,
  max_dte_days: 180,
  only_major_expiries: false,
  max_spread_pct: 15,
  max_abs_delta: 0.65,
  max_coin_exposure: 0.25,
  min_net_edge_usd: 0,
  spot_hedge_fee_rate: 0.001
};

const DEFAULT_PARITY_BASE_FILTERS: ParityBaseFilters = {
  min_dte_days: 1,
  max_dte_days: 180,
  only_major_expiries: false,
  max_moneyness_pct: 12,
  max_spread_pct: 10,
  perp_fee_rate: 0.0005
};

const DEFAULT_CALENDAR_BASE_FILTERS: CalendarBaseFilters = {
  side: "ALL",
  near_min_dte_days: 2,
  near_max_dte_days: 21,
  far_min_dte_days: 14,
  far_max_dte_days: 90,
  min_dte_gap_days: 7,
  max_moneyness_pct: 15,
  max_spread_pct: 12,
  min_iv_spread_pts: 0.03
};

const CROSS_DISCLAIMER_FALLBACK =
  "跨所保证金不可抵消，Binance 30 分钟 TWAP USDT 交割与 OKX 币本位指数存在结算价差，仅按公开盘口与开仓换汇口径估算，不构成锁定收益。";

const PARITY_DISCLAIMER_FALLBACK =
  "基差年化已扣期权开仓费与永续开平双边费，未含到期行权费（实值触发另计）；资金费率为当前单期外推参考且浮动不锁定，USD≈USDT 按 1:1 近似。";

const CALENDAR_DISCLAIMER_FALLBACK =
  "开仓收款（entry_credit）仅表示开仓净现金流为收款，不同到期远期基差差异下近月到期交割仍可能亏损；情景盈亏基于近月到期日远月 BS 理论估值且未扣退出/交割费，事件结束后远月 IV 可能同步回落。";

const BREAKEVEN_STATUS_LABELS: Record<CalendarBreakevenStatus, string> = {
  bounded: "有界盈利区间",
  open_left: "搜索范围内未找到左侧盈亏平衡点",
  open_right: "搜索范围内未找到右侧盈亏平衡点",
  unbounded_in_range: "搜索范围内未找到盈亏平衡点",
  no_profit_at_strike: "行权价处无盈利",
  breakeven_at_strike: "行权价处盈亏平衡",
  eval_error: "盈亏平衡计算失败",
  missing_far_iv: "远月 IV 缺失",
  iv_missing: "远月 IV 缺失"
};

function getBreakevenStatusLabel(status: CalendarArbCandidate["breakeven_status"]): string {
  return Object.prototype.hasOwnProperty.call(BREAKEVEN_STATUS_LABELS, status)
    ? BREAKEVEN_STATUS_LABELS[status as CalendarBreakevenStatus]
    : status;
}

function isSnapshotAgeExpired(snap: ArbKeyedSnapshot, nowMs: number): boolean {
  return nowMs - snap.data.as_of_ms > FRESHNESS_MAX_AGE_MS
    || nowMs - snap.receivedAtMs > FRESHNESS_MAX_AGE_MS;
}

function formatCalendarBaseRoi(row: CalendarArbCandidate): string {
  if (
    row.entry_credit
    || !Number.isFinite(row.net_debit_per_contract_usd)
    || row.net_debit_per_contract_usd <= 0
    || row.base_roi_pct == null
    || !Number.isFinite(row.base_roi_pct)
  ) {
    return "—";
  }
  const clean = normalizeZero(row.base_roi_pct);
  return `${clean > 0 ? "+" : ""}${formatOptionNumber(clean, 2, true)}%`;
}

function roundDecimal12(value: number): number {
  return Number(value.toFixed(12));
}

function toPctInput(rate: number): number {
  return Number((rate * 100).toFixed(10));
}

function fromPctInput(pct: number): number {
  return Number((pct / 100).toFixed(12));
}

function normalizeZero(value: number): number {
  return Object.is(value, -0) || Math.abs(value) < 1e-12 ? 0 : value;
}

function formatSignedNumber(value: number | null | undefined, digits = 2): string {
  if (value == null || !Number.isFinite(value)) return "—";
  const clean = normalizeZero(value);
  return `${clean > 0 ? "+" : ""}${formatOptionNumber(clean, digits)}`;
}

function formatSignedPct(value: number | null | undefined, digits = 2): string {
  if (value == null || !Number.isFinite(value)) return "—";
  const clean = normalizeZero(value);
  return `${clean > 0 ? "+" : ""}${formatOptionNumber(clean, digits)}%`;
}

function formatSnapshotGap(gapMs: number | null): string {
  if (gapMs == null) return "—";
  if (gapMs < 1000) return `${gapMs} ms`;
  return `${(gapMs / 1000).toFixed(2)} s`;
}

function exchangeShortLabel(exchange: string): string {
  const normalized = exchange.toLowerCase();
  if (normalized === "binance") return "Binance";
  if (normalized === "okx") return "OKX";
  return exchange.toUpperCase();
}

function toCrossFormValues(filters: CrossFilters): CrossFormValues {
  return {
    min_dte_days: filters.min_dte_days,
    max_dte_days: filters.max_dte_days,
    only_major_expiries: filters.only_major_expiries,
    max_spread_pct: filters.max_spread_pct,
    max_abs_delta: filters.max_abs_delta,
    max_coin_exposure: filters.max_coin_exposure,
    min_net_edge_usd: filters.min_net_edge_usd,
    spot_hedge_fee_rate: toPctInput(filters.spot_hedge_fee_rate)
  };
}

function toParityFormValues(filters: ParityBaseFilters, feeRate: number, feeCap: number): ParityFormValues {
  return {
    min_dte_days: filters.min_dte_days,
    max_dte_days: filters.max_dte_days,
    only_major_expiries: filters.only_major_expiries,
    max_moneyness_pct: filters.max_moneyness_pct,
    max_spread_pct: filters.max_spread_pct,
    perp_fee_rate: toPctInput(filters.perp_fee_rate),
    fee_rate: toPctInput(feeRate),
    fee_cap_ratio: toPctInput(feeCap)
  };
}

function toCalendarFormValues(filters: CalendarBaseFilters, feeRate: number, feeCap: number): CalendarFormValues {
  return {
    near_min_dte_days: filters.near_min_dte_days,
    near_max_dte_days: filters.near_max_dte_days,
    far_min_dte_days: filters.far_min_dte_days,
    far_max_dte_days: filters.far_max_dte_days,
    min_dte_gap_days: filters.min_dte_gap_days,
    max_moneyness_pct: filters.max_moneyness_pct,
    max_spread_pct: filters.max_spread_pct,
    min_iv_spread_pts: toPctInput(filters.min_iv_spread_pts),
    fee_rate: toPctInput(feeRate),
    fee_cap_ratio: toPctInput(feeCap)
  };
}

function buildCrossLegDepthTarget(
  row: CrossArbCandidate,
  leg: "sell" | "buy",
  underlying: RadarUnderlying
): RadarDepthTarget {
  const isSell = leg === "sell";
  const exchange = isSell ? row.sell_exchange : row.buy_exchange;
  const symbol = isSell ? row.sell_symbol : row.buy_symbol;
  const unit = isSell ? row.sell_unit : row.buy_unit;
  const isOkx = exchange.toLowerCase() === "okx";
  const quoteCurrency = isOkx ? row.okx_quote_currency : "USDT";
  return {
    exchange,
    underlying,
    symbol,
    side: row.side,
    orderSide: leg,
    orderQty: null,
    expiryDate: row.expiry_date,
    expiryType: row.expiry_type,
    dteDays: row.dte_days,
    unit,
    quoteCurrency,
    settleCurrency: quoteCurrency,
    settlementType: isOkx ? "inverse" : "linear",
    autoLoadDepth: true,
    sections: [
      {
        title: `跨所同合约 · ${isSell ? "卖腿（扫买盘）" : "买腿（扫卖盘）"}`,
        items: [
          {
            key: "direction",
            label: "套利方向",
            value: row.direction === "sell_binance_buy_okx" ? "卖 BN 买 OKX" : "卖 OKX 买 BN"
          },
          {
            key: "counter-leg",
            label: isSell ? "对向买腿合约" : "对向卖腿合约",
            value: `${exchangeShortLabel(isSell ? row.buy_exchange : row.sell_exchange)} · ${isSell ? row.buy_symbol : row.sell_symbol}`
          },
          {
            key: "leg-quote",
            label: isSell ? "卖腿买一（USD）" : "买腿卖一（USD）",
            value: `${formatOptionNumber(isSell ? row.sell_bid_usd : row.buy_ask_usd, 6)} USD`
          },
          ...(isOkx && row.okx_native_price != null ? [{
            key: "okx-native",
            label: `OKX 原生报价（${row.okx_quote_currency}）`,
            value: `${formatOptionNumber(row.okx_native_price, 6)} ${row.okx_quote_currency}`
          }] : []),
          {
            key: "hedged-edge",
            label: "现货锁汇净边际（USD）",
            value: `${formatSignedNumber(row.spot_hedged_edge_usd)} USD`
          },
          {
            key: "coin-flow",
            label: "OKX 有符号币现金流",
            value: `${formatSignedNumber(row.okx_signed_coin_flow, 4)} ${row.okx_quote_currency}（±1% 敏感度 ${formatOptionNumber(row.spot_1pct_coin_exposure_usd)} USD）`
          }
        ]
      }
    ]
  };
}

function buildParityLegDepthTarget(
  row: ParityArbCandidate,
  leg: "call" | "put",
  underlying: RadarUnderlying
): RadarDepthTarget {
  const isCall = leg === "call";
  const isInverse = row.settlement_type === "inverse" || row.quote_currency !== "USDT";
  const nativePrice = isCall ? row.call_native_price : row.put_native_price;
  return {
    exchange: row.exchange,
    underlying,
    symbol: isCall ? row.call_symbol : row.put_symbol,
    side: isCall ? "CALL" : "PUT",
    orderSide: isCall ? row.call_action : row.put_action,
    orderQty: null,
    expiryDate: row.expiry_date,
    expiryType: row.expiry_type,
    dteDays: row.dte_days,
    unit: row.option_unit,
    quoteCurrency: row.quote_currency,
    settleCurrency: row.quote_currency,
    settlementType: row.settlement_type,
    autoLoadDepth: true,
    sections: [
      {
        title: `平价合成永续 · ${isCall ? "Call 腿" : "Put 腿"}（${(isCall ? row.call_action : row.put_action) === "sell" ? "卖出扫买盘" : "买入扫卖盘"}）`,
        items: [
          {
            key: "direction",
            label: "合成方向",
            value: row.direction === "short_syn_long_perp" ? "合成空 + 多永续" : "合成多 + 空永续"
          },
          {
            key: "leg-price",
            label: isInverse ? "折算参考价（≈ USD）" : "参考价（USD）",
            value: `${formatOptionNumber(isCall ? row.call_price_usd : row.put_price_usd, 6)} USD`
          },
          ...(isInverse && nativePrice != null ? [{
            key: "native-price",
            label: `原生报价（${row.quote_currency}）`,
            value: `${formatOptionNumber(nativePrice, 6)} ${row.quote_currency}`
          }] : []),
          {
            key: "hedge-q",
            label: "永续对冲比例 q",
            value: `${formatOptionNumber(row.hedge_perp_qty_per_coin, 5)} 币永续 / 1 币期权`
          },
          {
            key: "net-basis",
            label: "扣费后净基差 / 纯基差年化",
            value: `${formatSignedNumber(row.net_basis_usd)} USD · ${formatSignedPct(row.basis_net_apr_pct)}`
          }
        ]
      }
    ]
  };
}

function buildCalendarLegDepthTarget(
  row: CalendarArbCandidate,
  leg: "near" | "far",
  underlying: RadarUnderlying
): RadarDepthTarget {
  const isNear = leg === "near";
  const isInverse = row.settlement_type === "inverse" || row.quote_currency !== "USDT";
  const nativePrice = isNear ? row.near_native_bid : row.far_native_ask;
  return {
    exchange: row.exchange,
    underlying,
    symbol: isNear ? row.near_symbol : row.far_symbol,
    side: row.side,
    orderSide: isNear ? "sell" : "buy",
    orderQty: null,
    expiryDate: isNear ? row.near_expiry_date : row.far_expiry_date,
    dteDays: isNear ? row.near_dte_days : row.far_dte_days,
    unit: row.unit,
    quoteCurrency: row.quote_currency,
    settleCurrency: row.quote_currency,
    settlementType: row.settlement_type,
    autoLoadDepth: true,
    sections: [
      {
        title: `日历倒挂 · ${isNear ? "卖近月腿（扫买盘）" : "买远月腿（扫卖盘）"}`,
        items: [
          {
            key: "pair",
            label: "日历组合",
            value: `卖近 ${row.near_symbol} / 买远 ${row.far_symbol}`
          },
          {
            key: "leg-price",
            label: isNear ? "近月买一（USD）" : "远月卖一（USD）",
            value: `${formatOptionNumber(isNear ? row.near_bid_usd : row.far_ask_usd, 6)} USD`
          },
          ...(isInverse && nativePrice != null ? [{
            key: "native-price",
            label: `原生报价（${row.quote_currency}）`,
            value: `${formatOptionNumber(nativePrice, 6)} ${row.quote_currency}`
          }] : []),
          {
            key: "iv-spread",
            label: "IV 倒挂（卖近月取买一 IV - 买远月取卖一 IV）",
            value: formatOptionPoints(row.iv_spread_pts)
          },
          {
            key: "net-debit",
            label: "净开仓成本（USD）",
            value: `${formatSignedNumber(row.net_debit_per_contract_usd)} USD${row.entry_credit ? "（开仓收款）" : ""}`
          },
          {
            key: "scenarios",
            label: "S=K 情景盈亏（基准 / -5pp / -10pp）",
            value: `${formatSignedNumber(row.scenario_pnl_at_k_base_usd)} / ${formatSignedNumber(row.scenario_pnl_at_k_iv_down_5_usd)} / ${formatSignedNumber(row.scenario_pnl_at_k_iv_down_10_usd)} USD`
          }
        ]
      }
    ]
  };
}

function RiskNotesCell({ notes }: { notes: string[] }) {
  if (!notes.length) return <Typography.Text type="secondary">—</Typography.Text>;
  const fullText = notes.join("；");
  return (
    <Tooltip trigger={["hover", "focus"]} title={fullText}>
      <Button
        type="text"
        size="small"
        className="options-radar-note-button"
        aria-label={`查看风控提示：${fullText}`}
      >
        <span className="options-radar-note-clamp">{fullText}</span>
      </Button>
    </Tooltip>
  );
}

function PerpReferenceBar({ perp }: { perp: PerpLegSummary | null }) {
  if (!perp) {
    return (
      <Alert
        type="warning"
        showIcon
        message="当前交易所永续参考盘口暂不可用"
        description="缺少有效永续买一/卖一盘口，暂无法评估平价合成基差，请稍后刷新重试。"
      />
    );
  }
  const fundingMissing = perp.funding_rate == null || perp.funding_apr_pct == null;
  return (
    <section aria-label="永续参考行情" className="options-arb-perp-bar">
      <div className="options-arb-perp-head">
        <Space size={8} wrap>
          <Tag className="options-put-signal">{exchangeShortLabel(perp.exchange)} 永续参考</Tag>
          <Typography.Text strong>{perp.symbol?.trim() || "—"}</Typography.Text>
          {perp.funding_interval_hours != null ? (
            <Tag className={perp.funding_interval_assumed ? "options-radar-tag-warning" : "options-radar-tag-neutral"}>
              {perp.funding_interval_assumed
                ? `周期 推定 ${perp.funding_interval_hours}h`
                : `周期 ${perp.funding_interval_hours}h`}
            </Tag>
          ) : (
            <Tag className="options-radar-tag-neutral">周期 —</Tag>
          )}
          {fundingMissing && <Tag className="options-radar-tag-warning">资金费率暂缺</Tag>}
        </Space>
        <Typography.Text type="secondary" className="options-radar-subtext">
          BBO {perp.bbo_as_of_ms != null ? formatOptionTime(perp.bbo_as_of_ms) : "—"}
          {" · "}资费 {perp.funding_as_of_ms != null ? formatOptionTime(perp.funding_as_of_ms) : "—"}
        </Typography.Text>
      </div>
      <div className="options-arb-perp-metrics">
        <div className="options-radar-kpi">
          <span className="options-radar-kpi-label">买一 / 卖一（USDT）</span>
          <strong className="options-radar-kpi-value">
            {formatOptionNumber(perp.bid)} / {formatOptionNumber(perp.ask)}
          </strong>
        </div>
        <div className="options-radar-kpi">
          <span className="options-radar-kpi-label">标记价 / 指数价（USDT）</span>
          <strong className="options-radar-kpi-value">
            {formatOptionNumber(perp.mark_price)} / {formatOptionNumber(perp.index_price)}
          </strong>
        </div>
        <div className="options-radar-kpi">
          <span className="options-radar-kpi-label">当前资金费率</span>
          <strong className="options-radar-kpi-value">
            {perp.funding_rate != null ? formatSignedPct(perp.funding_rate * 100, 4) : "—"}
          </strong>
          <span className="options-radar-kpi-sub">
            {perp.funding_interval_hours != null
              ? (perp.funding_interval_assumed
                ? `推定 ${perp.funding_interval_hours}h（未获取官方周期）`
                : `每 ${perp.funding_interval_hours} 小时结算`)
              : "周期 —"}
          </span>
        </div>
        <div className="options-radar-kpi">
          <span className="options-radar-kpi-label">年化参考资费</span>
          <strong className="options-radar-kpi-value">
            {perp.funding_apr_pct != null ? formatSignedPct(perp.funding_apr_pct) : "—"}
          </strong>
          <span className="options-radar-kpi-sub">
            {perp.next_funding_time_ms != null ? `下次结算 ${formatOptionTime(perp.next_funding_time_ms)}` : "当前单期外推，浮动不锁定"}
          </span>
        </div>
      </div>
    </section>
  );
}

function ParityThreeLegsDetail({
  row,
  perp,
  onInspectLeg
}: {
  row: ParityArbCandidate;
  perp: PerpLegSummary | null;
  onInspectLeg: (row: ParityArbCandidate, leg: "call" | "put") => void;
}) {
  const isInverse = row.settlement_type === "inverse" || row.quote_currency !== "USDT";
  return (
    <div className="options-arb-legs-panel" aria-label={`三腿明细 ${row.call_symbol}`}>
      <div className="options-arb-legs-grid">
        <Card
          size="small"
          title={`Call 腿 · ${row.call_action === "sell" ? "卖出（买一）" : "买入（卖一）"}`}
          extra={
            <Button size="small" onClick={() => onInspectLeg(row, "call")}>
              Call 10 档盘口
            </Button>
          }
        >
          <Descriptions
            size="small"
            column={1}
            items={[
              { key: "symbol", label: "合约", children: row.call_symbol },
              { key: "price", label: isInverse ? "折算价（≈ USD）" : "成交参考价（USD）", children: `${formatOptionNumber(row.call_price_usd, 6)} USD` },
              ...(isInverse ? [{
                key: "native",
                label: `原生报价（${row.quote_currency}）`,
                children: row.call_native_price != null ? `${formatOptionNumber(row.call_native_price, 6)} ${row.quote_currency}` : "—"
              }] : []),
              { key: "spread", label: "盘口点差", children: formatOptionPercent(row.call_spread_pct) },
              { key: "fee", label: "开仓费（USD）", children: `${formatOptionNumber(row.call_open_fee_usd, 4)} USD` }
            ]}
          />
        </Card>

        <Card
          size="small"
          title={`Put 腿 · ${row.put_action === "sell" ? "卖出（买一）" : "买入（卖一）"}`}
          extra={
            <Button size="small" onClick={() => onInspectLeg(row, "put")}>
              Put 10 档盘口
            </Button>
          }
        >
          <Descriptions
            size="small"
            column={1}
            items={[
              { key: "symbol", label: "合约", children: row.put_symbol },
              { key: "price", label: isInverse ? "折算价（≈ USD）" : "成交参考价（USD）", children: `${formatOptionNumber(row.put_price_usd, 6)} USD` },
              ...(isInverse ? [{
                key: "native",
                label: `原生报价（${row.quote_currency}）`,
                children: row.put_native_price != null ? `${formatOptionNumber(row.put_native_price, 6)} ${row.quote_currency}` : "—"
              }] : []),
              { key: "spread", label: "盘口点差", children: formatOptionPercent(row.put_spread_pct) },
              { key: "fee", label: "开仓费（USD）", children: `${formatOptionNumber(row.put_open_fee_usd, 4)} USD` }
            ]}
          />
        </Card>

        <Card
          size="small"
          title={`永续腿 · ${row.perp_action === "buy" ? "做多（卖一）" : "做空（买一）"}`}
        >
          <Descriptions
            size="small"
            column={1}
            items={[
              { key: "symbol", label: "永续合约", children: perp?.symbol?.trim() || "—" },
              { key: "price", label: "永续成交价（USDT）", children: `${formatOptionNumber(row.perp_price_used)} USDT` },
              {
                key: "q",
                label: "配对永续数量 q",
                children: `${formatOptionNumber(row.hedge_perp_qty_per_coin, 5)} 币永续 / 1 币期权`
              },
              { key: "perp-fee", label: "永续开平双边费（USD）", children: `${formatOptionNumber(row.perp_roundtrip_fee_usd, 4)} USD` },
              {
                key: "funding",
                label: "资费影响 / 合并参考年化",
                children: `${row.perp_funding_effect_apr_pct != null ? formatSignedPct(row.perp_funding_effect_apr_pct) : "—"} / ${row.combined_ref_apr_pct != null ? formatSignedPct(row.combined_ref_apr_pct) : "—"}`
              }
            ]}
          />
        </Card>
      </div>

      <Descriptions
        size="small"
        bordered
        column={{ xs: 1, sm: 1, md: 2, lg: 3 }}
        items={[
          { key: "syn-fwd", label: "合成远期（USD）", children: `${formatOptionNumber(row.synthetic_forward_usd)} USD` },
          {
            key: "off-fwd",
            label: "官方 fwdPx（USD）",
            children: row.official_forward_usd != null ? `${formatOptionNumber(row.official_forward_usd)} USD` : "—"
          },
          {
            key: "tick-sens",
            label: "1-tick 远期敏感度",
            children: row.tick_sensitivity_usd != null ? `±${formatOptionNumber(row.tick_sensitivity_usd)} USD` : "—"
          },
          { key: "gross", label: "毛基差（USD）", children: `${formatSignedNumber(row.gross_basis_usd)} USD` },
          { key: "total-fee", label: "总估算费用（USD）", children: `${formatOptionNumber(row.total_est_fee_usd)} USD` },
          { key: "net", label: "扣费后净基差（USD）", children: `${formatSignedNumber(row.net_basis_usd)} USD` }
        ]}
      />

      {!!row.risk_notes.length && (
        <ul className="options-put-notes">
          {row.risk_notes.map((note, idx) => (
            <li key={idx}>{note}</li>
          ))}
        </ul>
      )}
    </div>
  );
}

export function ArbitrageTab({
  exchange,
  underlying,
  active,
  mode,
  onModeChange,
  forceRefreshNonce,
  autoRefreshNonce,
  onOpenDepth,
  onMarketMeta,
  onLoadingChange
}: ArbitrageTabProps) {
  const [crossFilters, setCrossFilters] = useState<CrossFilters>(DEFAULT_CROSS_FILTERS);
  const [parityBaseFilters, setParityBaseFilters] = useState<ParityBaseFilters>(DEFAULT_PARITY_BASE_FILTERS);
  const [calendarBaseFilters, setCalendarBaseFilters] = useState<CalendarBaseFilters>(DEFAULT_CALENDAR_BASE_FILTERS);

  const [parityFeeRateState, setParityFeeRateState] = useState(() => ({
    custom: false,
    value: EXCHANGE_DEFAULT_FEES[exchange].fee_rate
  }));
  const [parityFeeCapState, setParityFeeCapState] = useState(() => ({
    custom: false,
    value: EXCHANGE_DEFAULT_FEES[exchange].fee_cap_ratio
  }));
  const [calendarFeeRateState, setCalendarFeeRateState] = useState(() => ({
    custom: false,
    value: EXCHANGE_DEFAULT_FEES[exchange].fee_rate
  }));
  const [calendarFeeCapState, setCalendarFeeCapState] = useState(() => ({
    custom: false,
    value: EXCHANGE_DEFAULT_FEES[exchange].fee_cap_ratio
  }));

  const parityDraftRef = useRef({ fee_rate: false, fee_cap_ratio: false });
  const calendarDraftRef = useRef({ fee_rate: false, fee_cap_ratio: false });

  const [crossForm] = Form.useForm<CrossFormValues>();
  const [parityForm] = Form.useForm<ParityFormValues>();
  const [calendarForm] = Form.useForm<CalendarFormValues>();
  const [filterError, setFilterError] = useState<string | null>(null);

  const [snapshot, setSnapshot] = useState<ArbKeyedSnapshot | null>(null);
  const snapshotRef = useRef<ArbKeyedSnapshot | null>(null);
  const [loading, setLoading] = useState(false);
  const [errorState, setErrorState] = useState<{ queryKey: string; message: string } | null>(null);
  const errorStateRef = useRef<{ queryKey: string; message: string } | null>(null);
  errorStateRef.current = errorState;
  const [refreshFailedKey, setRefreshFailedKey] = useState<string | null>(null);
  const refreshFailedKeyRef = useRef<string | null>(null);
  refreshFailedKeyRef.current = refreshFailedKey;
  const [nowMs, setNowMs] = useState(() => Date.now());

  const forceNonceRef = useRef(forceRefreshNonce);
  const autoNonceRef = useRef(autoRefreshNonce);
  const activeRequestRef = useRef<InFlightRequest | null>(null);

  // 平价与日历分别派生当前交易所生效期权费率，未手改时随交易所默认费率同步且互不串扰。
  const effectiveParityFeeRate = parityFeeRateState.custom
    ? parityFeeRateState.value
    : EXCHANGE_DEFAULT_FEES[exchange].fee_rate;
  const effectiveParityFeeCap = parityFeeCapState.custom
    ? parityFeeCapState.value
    : EXCHANGE_DEFAULT_FEES[exchange].fee_cap_ratio;
  const effectiveCalendarFeeRate = calendarFeeRateState.custom
    ? calendarFeeRateState.value
    : EXCHANGE_DEFAULT_FEES[exchange].fee_rate;
  const effectiveCalendarFeeCap = calendarFeeCapState.custom
    ? calendarFeeCapState.value
    : EXCHANGE_DEFAULT_FEES[exchange].fee_cap_ratio;

  // 切换交易所、手改费率或切到单所子模式时，仅同步当前已挂载表单中未编辑草稿的费率/上限字段。
  useEffect(() => {
    if (mode === "parity_perp") {
      const patch: Partial<ParityFormValues> = {};
      if (!parityDraftRef.current.fee_rate) patch.fee_rate = toPctInput(effectiveParityFeeRate);
      if (!parityDraftRef.current.fee_cap_ratio) patch.fee_cap_ratio = toPctInput(effectiveParityFeeCap);
      if (Object.keys(patch).length > 0) parityForm.setFieldsValue(patch);
    } else if (mode === "calendar") {
      const patch: Partial<CalendarFormValues> = {};
      if (!calendarDraftRef.current.fee_rate) patch.fee_rate = toPctInput(effectiveCalendarFeeRate);
      if (!calendarDraftRef.current.fee_cap_ratio) patch.fee_cap_ratio = toPctInput(effectiveCalendarFeeCap);
      if (Object.keys(patch).length > 0) calendarForm.setFieldsValue(patch);
    }
  }, [
    calendarForm,
    effectiveCalendarFeeCap,
    effectiveCalendarFeeRate,
    effectiveParityFeeCap,
    effectiveParityFeeRate,
    mode,
    parityForm
  ]);

  const currentQuery = useMemo(() => {
    if (mode === "cross_exchange") {
      const params: CrossArbParams = {
        underlying,
        side: crossFilters.side === "ALL" ? undefined : crossFilters.side,
        min_dte_days: crossFilters.min_dte_days,
        max_dte_days: crossFilters.max_dte_days,
        only_major_expiries: crossFilters.only_major_expiries,
        max_spread_pct: crossFilters.max_spread_pct,
        max_abs_delta: crossFilters.max_abs_delta,
        max_coin_exposure: crossFilters.max_coin_exposure,
        min_net_edge_usd: crossFilters.min_net_edge_usd,
        spot_hedge_fee_rate: crossFilters.spot_hedge_fee_rate
      };
      return {
        mode: "cross_exchange" as const,
        params,
        queryKey: JSON.stringify({ mode: "cross_exchange", ...params })
      };
    }
    if (mode === "parity_perp") {
      const params: ParityArbParams = {
        exchange,
        underlying,
        min_dte_days: parityBaseFilters.min_dte_days,
        max_dte_days: parityBaseFilters.max_dte_days,
        only_major_expiries: parityBaseFilters.only_major_expiries,
        max_moneyness_pct: parityBaseFilters.max_moneyness_pct,
        max_spread_pct: parityBaseFilters.max_spread_pct,
        perp_fee_rate: parityBaseFilters.perp_fee_rate,
        fee_rate: effectiveParityFeeRate,
        fee_cap_ratio: effectiveParityFeeCap
      };
      return {
        mode: "parity_perp" as const,
        params,
        queryKey: JSON.stringify({ mode: "parity_perp", ...params })
      };
    }
    const params: CalendarArbParams = {
      exchange,
      underlying,
      side: calendarBaseFilters.side === "ALL" ? undefined : calendarBaseFilters.side,
      near_min_dte_days: calendarBaseFilters.near_min_dte_days,
      near_max_dte_days: calendarBaseFilters.near_max_dte_days,
      far_min_dte_days: calendarBaseFilters.far_min_dte_days,
      far_max_dte_days: calendarBaseFilters.far_max_dte_days,
      min_dte_gap_days: calendarBaseFilters.min_dte_gap_days,
      max_moneyness_pct: calendarBaseFilters.max_moneyness_pct,
      max_spread_pct: calendarBaseFilters.max_spread_pct,
      min_iv_spread_pts: calendarBaseFilters.min_iv_spread_pts,
      fee_rate: effectiveCalendarFeeRate,
      fee_cap_ratio: effectiveCalendarFeeCap
    };
    return {
      mode: "calendar" as const,
      params,
      queryKey: JSON.stringify({ mode: "calendar", ...params })
    };
  }, [
    calendarBaseFilters,
    crossFilters,
    effectiveCalendarFeeCap,
    effectiveCalendarFeeRate,
    effectiveParityFeeCap,
    effectiveParityFeeRate,
    exchange,
    mode,
    parityBaseFilters,
    underlying
  ]);

  const currentQueryKey = currentQuery.queryKey;
  const latestQueryKeyRef = useRef(currentQueryKey);
  latestQueryKeyRef.current = currentQueryKey;

  const cancelActiveRequest = useCallback(() => {
    if (activeRequestRef.current) {
      activeRequestRef.current.controller.abort();
      activeRequestRef.current = null;
      setLoading(false);
    }
  }, []);

  const load = useCallback(async (force = false) => {
    const requestKey = currentQuery.queryKey;
    // 同查询键在途请求（含连续点击强刷）直接复用，避免 abort 重发打爆后端扫描。
    if (activeRequestRef.current?.key === requestKey) return;
    activeRequestRef.current?.controller.abort();
    const controller = new AbortController();
    activeRequestRef.current = { key: requestKey, controller };
    setLoading(true);
    setErrorState(null);
    try {
      if (currentQuery.mode === "cross_exchange") {
        const data = await scanOptionsRadarCrossArb(
          { ...currentQuery.params, force: force || undefined },
          controller.signal
        );
        if (
          controller.signal.aborted
          || activeRequestRef.current?.controller !== controller
          || latestQueryKeyRef.current !== requestKey
        ) {
          return;
        }
        if (typeof data.underlying !== "string" || data.underlying.toUpperCase() !== underlying.toUpperCase()) {
          throw new Error(`套利响应标的不匹配（期望 ${underlying}，实际 ${String(data.underlying)}）`);
        }
        const receivedAtMs = Date.now();
        const nextSnapshot: ArbKeyedSnapshot = { mode: "cross_exchange", queryKey: requestKey, receivedAtMs, data };
        snapshotRef.current = nextSnapshot;
        setSnapshot(nextSnapshot);
        setNowMs(receivedAtMs);
        setRefreshFailedKey((prev) => (prev === requestKey ? null : prev));
      } else if (currentQuery.mode === "parity_perp") {
        const data = await scanOptionsRadarParityArb(
          { ...currentQuery.params, force: force || undefined },
          controller.signal
        );
        if (
          controller.signal.aborted
          || activeRequestRef.current?.controller !== controller
          || latestQueryKeyRef.current !== requestKey
        ) {
          return;
        }
        if (
          typeof data.underlying !== "string"
          || data.underlying.toUpperCase() !== underlying.toUpperCase()
          || typeof data.exchange !== "string"
          || data.exchange.toLowerCase() !== exchange.toLowerCase()
        ) {
          throw new Error(
            `套利响应身份不匹配（期望 ${exchangeShortLabel(exchange)} ${underlying}，实际 ${String(data.exchange)} ${String(data.underlying)}）`
          );
        }
        const receivedAtMs = Date.now();
        const nextSnapshot: ArbKeyedSnapshot = { mode: "parity_perp", queryKey: requestKey, receivedAtMs, data };
        snapshotRef.current = nextSnapshot;
        setSnapshot(nextSnapshot);
        setNowMs(receivedAtMs);
        setRefreshFailedKey((prev) => (prev === requestKey ? null : prev));
      } else {
        const data = await scanOptionsRadarCalendarArb(
          { ...currentQuery.params, force: force || undefined },
          controller.signal
        );
        if (
          controller.signal.aborted
          || activeRequestRef.current?.controller !== controller
          || latestQueryKeyRef.current !== requestKey
        ) {
          return;
        }
        if (
          typeof data.underlying !== "string"
          || data.underlying.toUpperCase() !== underlying.toUpperCase()
          || typeof data.exchange !== "string"
          || data.exchange.toLowerCase() !== exchange.toLowerCase()
        ) {
          throw new Error(
            `套利响应身份不匹配（期望 ${exchangeShortLabel(exchange)} ${underlying}，实际 ${String(data.exchange)} ${String(data.underlying)}）`
          );
        }
        const receivedAtMs = Date.now();
        const nextSnapshot: ArbKeyedSnapshot = { mode: "calendar", queryKey: requestKey, receivedAtMs, data };
        snapshotRef.current = nextSnapshot;
        setSnapshot(nextSnapshot);
        setNowMs(receivedAtMs);
        setRefreshFailedKey((prev) => (prev === requestKey ? null : prev));
      }
    } catch (cause) {
      if (
        !controller.signal.aborted
        && activeRequestRef.current?.controller === controller
        && latestQueryKeyRef.current === requestKey
      ) {
        setRefreshFailedKey(requestKey);
        setErrorState({
          queryKey: requestKey,
          message: cause instanceof Error ? cause.message : "套利扫描请求失败"
        });
      }
    } finally {
      if (activeRequestRef.current?.controller === controller) {
        activeRequestRef.current = null;
        setLoading(false);
      }
    }
  }, [currentQuery, exchange, underlying]);

  // 严格懒加载与有效期复核：未激活时中止在途；切回或键变更时若无缓存、已超 30s 有效期或上次刷新失败则自动后台刷新。
  useEffect(() => {
    if (!active) {
      cancelActiveRequest();
      return;
    }
    const currentNow = Date.now();
    setNowMs(currentNow);
    const currentSnap = snapshotRef.current;
    if (!currentSnap || currentSnap.queryKey !== currentQueryKey) {
      void load(false);
    } else if (
      isSnapshotAgeExpired(currentSnap, currentNow)
      || errorStateRef.current?.queryKey === currentQueryKey
      || refreshFailedKeyRef.current === currentQueryKey
    ) {
      void load(false);
    } else if (activeRequestRef.current && activeRequestRef.current.key !== currentQueryKey) {
      cancelActiveRequest();
    }
  }, [active, cancelActiveRequest, currentQueryKey, load]);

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

  function submitCrossFilters(values: Partial<CrossFormValues>) {
    const nextMinDte = values.min_dte_days ?? crossFilters.min_dte_days;
    const nextMaxDte = values.max_dte_days ?? crossFilters.max_dte_days;
    if (nextMinDte > nextMaxDte) {
      setFilterError("到期天数下限须小于或等于上限。");
      return;
    }
    setFilterError(null);
    setCrossFilters((prev) => ({
      ...prev,
      min_dte_days: nextMinDte,
      max_dte_days: nextMaxDte,
      only_major_expiries: values.only_major_expiries ?? prev.only_major_expiries,
      max_spread_pct: values.max_spread_pct != null ? roundDecimal12(values.max_spread_pct) : prev.max_spread_pct,
      max_abs_delta: values.max_abs_delta != null ? roundDecimal12(values.max_abs_delta) : prev.max_abs_delta,
      max_coin_exposure: values.max_coin_exposure != null ? roundDecimal12(values.max_coin_exposure) : prev.max_coin_exposure,
      min_net_edge_usd: values.min_net_edge_usd != null ? roundDecimal12(values.min_net_edge_usd) : prev.min_net_edge_usd,
      spot_hedge_fee_rate: values.spot_hedge_fee_rate != null ? fromPctInput(values.spot_hedge_fee_rate) : prev.spot_hedge_fee_rate
    }));
  }

  function restoreCrossDefaults() {
    setCrossFilters(DEFAULT_CROSS_FILTERS);
    crossForm.setFieldsValue(toCrossFormValues(DEFAULT_CROSS_FILTERS));
    setFilterError(null);
  }

  function submitParityFilters(values: Partial<ParityFormValues>) {
    const nextMinDte = values.min_dte_days ?? parityBaseFilters.min_dte_days;
    const nextMaxDte = values.max_dte_days ?? parityBaseFilters.max_dte_days;
    if (nextMinDte > nextMaxDte) {
      setFilterError("到期天数下限须小于或等于上限。");
      return;
    }
    const nextFeeRate = values.fee_rate != null ? fromPctInput(values.fee_rate) : effectiveParityFeeRate;
    const nextFeeCap = values.fee_cap_ratio != null ? fromPctInput(values.fee_cap_ratio) : effectiveParityFeeCap;

    if (parityDraftRef.current.fee_rate || Math.abs(nextFeeRate - effectiveParityFeeRate) >= 1e-12) {
      setParityFeeRateState({ custom: true, value: nextFeeRate });
    }
    if (parityDraftRef.current.fee_cap_ratio || Math.abs(nextFeeCap - effectiveParityFeeCap) >= 1e-12) {
      setParityFeeCapState({ custom: true, value: nextFeeCap });
    }
    parityDraftRef.current = { fee_rate: false, fee_cap_ratio: false };

    setFilterError(null);
    setParityBaseFilters((prev) => ({
      ...prev,
      min_dte_days: nextMinDte,
      max_dte_days: nextMaxDte,
      only_major_expiries: values.only_major_expiries ?? prev.only_major_expiries,
      max_moneyness_pct: values.max_moneyness_pct != null ? roundDecimal12(values.max_moneyness_pct) : prev.max_moneyness_pct,
      max_spread_pct: values.max_spread_pct != null ? roundDecimal12(values.max_spread_pct) : prev.max_spread_pct,
      perp_fee_rate: values.perp_fee_rate != null ? fromPctInput(values.perp_fee_rate) : prev.perp_fee_rate
    }));
  }

  function restoreParityDefaults() {
    const fees = EXCHANGE_DEFAULT_FEES[exchange];
    setParityBaseFilters(DEFAULT_PARITY_BASE_FILTERS);
    setParityFeeRateState({ custom: false, value: fees.fee_rate });
    setParityFeeCapState({ custom: false, value: fees.fee_cap_ratio });
    parityDraftRef.current = { fee_rate: false, fee_cap_ratio: false };
    parityForm.setFieldsValue(toParityFormValues(DEFAULT_PARITY_BASE_FILTERS, fees.fee_rate, fees.fee_cap_ratio));
    setFilterError(null);
  }

  function submitCalendarFilters(values: Partial<CalendarFormValues>) {
    const nearMin = values.near_min_dte_days ?? calendarBaseFilters.near_min_dte_days;
    const nearMax = values.near_max_dte_days ?? calendarBaseFilters.near_max_dte_days;
    const farMin = values.far_min_dte_days ?? calendarBaseFilters.far_min_dte_days;
    const farMax = values.far_max_dte_days ?? calendarBaseFilters.far_max_dte_days;
    if (nearMin > nearMax || farMin > farMax) {
      setFilterError("近月与远月到期天数的下限须小于或等于上限。");
      return;
    }
    const nextFeeRate = values.fee_rate != null ? fromPctInput(values.fee_rate) : effectiveCalendarFeeRate;
    const nextFeeCap = values.fee_cap_ratio != null ? fromPctInput(values.fee_cap_ratio) : effectiveCalendarFeeCap;

    if (calendarDraftRef.current.fee_rate || Math.abs(nextFeeRate - effectiveCalendarFeeRate) >= 1e-12) {
      setCalendarFeeRateState({ custom: true, value: nextFeeRate });
    }
    if (calendarDraftRef.current.fee_cap_ratio || Math.abs(nextFeeCap - effectiveCalendarFeeCap) >= 1e-12) {
      setCalendarFeeCapState({ custom: true, value: nextFeeCap });
    }
    calendarDraftRef.current = { fee_rate: false, fee_cap_ratio: false };

    setFilterError(null);
    setCalendarBaseFilters((prev) => ({
      ...prev,
      near_min_dte_days: nearMin,
      near_max_dte_days: nearMax,
      far_min_dte_days: farMin,
      far_max_dte_days: farMax,
      min_dte_gap_days: values.min_dte_gap_days != null ? roundDecimal12(values.min_dte_gap_days) : prev.min_dte_gap_days,
      max_moneyness_pct: values.max_moneyness_pct != null ? roundDecimal12(values.max_moneyness_pct) : prev.max_moneyness_pct,
      max_spread_pct: values.max_spread_pct != null ? roundDecimal12(values.max_spread_pct) : prev.max_spread_pct,
      min_iv_spread_pts: values.min_iv_spread_pts != null ? fromPctInput(values.min_iv_spread_pts) : prev.min_iv_spread_pts
    }));
  }

  function restoreCalendarDefaults() {
    const fees = EXCHANGE_DEFAULT_FEES[exchange];
    setCalendarBaseFilters(DEFAULT_CALENDAR_BASE_FILTERS);
    setCalendarFeeRateState({ custom: false, value: fees.fee_rate });
    setCalendarFeeCapState({ custom: false, value: fees.fee_cap_ratio });
    calendarDraftRef.current = { fee_rate: false, fee_cap_ratio: false };
    calendarForm.setFieldsValue(toCalendarFormValues(DEFAULT_CALENDAR_BASE_FILTERS, fees.fee_rate, fees.fee_cap_ratio));
    setFilterError(null);
  }

  // 渲染严格绑定当前查询键，避免切子模式/币种/筛选时残留旧结果。
  const matchedSnapshot = snapshot && snapshot.mode === mode && snapshot.queryKey === currentQueryKey
    ? snapshot
    : null;
  const activeCrossData = matchedSnapshot?.mode === "cross_exchange" ? matchedSnapshot.data : null;
  const activeParityData = matchedSnapshot?.mode === "parity_perp" ? matchedSnapshot.data : null;
  const activeCalendarData = matchedSnapshot?.mode === "calendar" ? matchedSnapshot.data : null;
  const error = errorState?.queryKey === currentQueryKey ? errorState.message : null;

  const isAgeExpired = matchedSnapshot ? isSnapshotAgeExpired(matchedSnapshot, nowMs) : false;
  const hasRefreshFailure = Boolean(
    matchedSnapshot && (errorState?.queryKey === currentQueryKey || refreshFailedKey === currentQueryKey)
  );
  const isClientExpired = isAgeExpired || hasRefreshFailure;

  const crossEffectiveFreshnessOk = Boolean(
    activeCrossData && !activeCrossData.stale && activeCrossData.summary.freshness_ok && !isClientExpired
  );
  const parityEffectiveFreshnessOk = Boolean(
    activeParityData && !activeParityData.stale && activeParityData.summary.freshness_ok && !isClientExpired
  );
  const calendarEffectiveFreshnessOk = Boolean(
    activeCalendarData && !activeCalendarData.stale && activeCalendarData.summary.freshness_ok && !isClientExpired
  );

  // 停留在套利 Tab 且关闭自动刷新时，在快照满 30 秒有效期时自动重算客户端新鲜度，撤下过期可执行态。
  useEffect(() => {
    if (!active || !matchedSnapshot || isAgeExpired) return;
    const effectiveAgeMs = Math.max(
      0,
      nowMs - matchedSnapshot.data.as_of_ms,
      nowMs - matchedSnapshot.receivedAtMs
    );
    const delayMs = Math.max(0, FRESHNESS_MAX_AGE_MS - effectiveAgeMs) + 20;
    const timer = window.setTimeout(() => {
      setNowMs(Date.now());
    }, delayMs);
    return () => window.clearTimeout(timer);
  }, [active, isAgeExpired, matchedSnapshot, nowMs]);

  // 向父页同步当前子模式与查询键严格匹配的行情元信息；未命中时立即清空，不沿用上一子模式。
  useEffect(() => {
    if (!active) return;
    if (!matchedSnapshot) {
      onMarketMeta?.(null);
      return;
    }
    if (matchedSnapshot.mode === "cross_exchange") {
      onMarketMeta?.({
        subMode: "cross_exchange",
        queryKey: matchedSnapshot.queryKey,
        exchange: "multi",
        underlying,
        indexPrice: null,
        asOfMs: matchedSnapshot.data.as_of_ms,
        indexTimeMs: null,
        stale: matchedSnapshot.data.stale || isClientExpired
      });
    } else {
      onMarketMeta?.({
        subMode: matchedSnapshot.mode,
        queryKey: matchedSnapshot.queryKey,
        exchange,
        underlying,
        indexPrice: matchedSnapshot.data.index_price > 0 ? matchedSnapshot.data.index_price : null,
        asOfMs: matchedSnapshot.data.as_of_ms,
        indexTimeMs: null,
        stale: matchedSnapshot.data.stale || isClientExpired
      });
    }
  }, [active, exchange, isClientExpired, matchedSnapshot, onMarketMeta, underlying]);

  useEffect(() => {
    onLoadingChange?.(active ? loading : false);
  }, [active, loading, onLoadingChange]);

  useEffect(() => () => {
    onLoadingChange?.(false);
  }, [onLoadingChange]);

  const inspectCrossLeg = useCallback((row: CrossArbCandidate, leg: "sell" | "buy") => {
    onOpenDepth(buildCrossLegDepthTarget(row, leg, underlying));
  }, [onOpenDepth, underlying]);

  const inspectParityLeg = useCallback((row: ParityArbCandidate, leg: "call" | "put") => {
    onOpenDepth(buildParityLegDepthTarget(row, leg, underlying));
  }, [onOpenDepth, underlying]);

  const inspectCalendarLeg = useCallback((row: CalendarArbCandidate, leg: "near" | "far") => {
    onOpenDepth(buildCalendarLegDepthTarget(row, leg, underlying));
  }, [onOpenDepth, underlying]);

  const crossColumns: ColumnsType<CrossArbCandidate> = [
    {
      title: "合约 / 到期 / DTE",
      key: "contract",
      render: (_, row) => (
        <div className="options-radar-cell-stack">
          <Space size={4} wrap>
            <Typography.Text strong>{row.expiry_date}</Typography.Text>
            <Tag>{expiryTypeLabels[row.expiry_type]}</Tag>
            <Tag className={row.side === "PUT" ? "options-radar-tag-sell" : "options-radar-tag-buy"}>{row.side}</Tag>
            <Typography.Text strong>{formatOptionNumber(row.strike)} USD</Typography.Text>
          </Space>
          <Typography.Text type="secondary" className="options-radar-subtext">
            剩余 {formatOptionNumber(row.dte_days)} 天
            {row.abs_delta != null ? ` · |Delta| ${formatOptionNumber(row.abs_delta, 3)}` : ""}
          </Typography.Text>
          <Typography.Text type="secondary" className="options-radar-subtext">
            卖 {row.sell_symbol} / 买 {row.buy_symbol}
          </Typography.Text>
        </div>
      )
    },
    {
      title: "方向",
      dataIndex: "direction",
      render: (direction: CrossArbCandidate["direction"]) => (
        <Tag className="options-put-signal">
          {direction === "sell_binance_buy_okx" ? "卖 BN 买 OKX" : "卖 OKX 买 BN"}
        </Tag>
      )
    },
    {
      title: "双腿盘口（USD / OKX 原生）",
      key: "quotes",
      render: (_, row) => (
        <div className="options-radar-cell-stack">
          <span>
            卖({exchangeShortLabel(row.sell_exchange)}) 买一 {formatOptionNumber(row.sell_bid_usd)} USD
          </span>
          <span>
            买({exchangeShortLabel(row.buy_exchange)}) 卖一 {formatOptionNumber(row.buy_ask_usd)} USD
          </span>
          {row.okx_native_price != null && (
            <Typography.Text type="secondary" className="options-radar-subtext">
              OKX 原生 {formatOptionNumber(row.okx_native_price, 6)} {row.okx_quote_currency}
            </Typography.Text>
          )}
          <Typography.Text type="secondary" className="options-radar-subtext">
            开仓费 {formatOptionNumber(row.sell_open_fee_usd + row.buy_open_fee_usd)} USD
          </Typography.Text>
        </div>
      )
    },
    {
      title: "开仓 / 锁汇净边际（USD）",
      key: "edge",
      align: "right",
      render: (_, row) => (
        <div className="options-radar-cell-stack options-radar-align-end">
          <Typography.Text strong>
            锁汇 {formatSignedNumber(row.spot_hedged_edge_usd)} USD
          </Typography.Text>
          <Typography.Text type="secondary" className="options-radar-subtext">
            开仓 {formatSignedNumber(row.net_open_edge_usd)} USD · 换汇费 {formatOptionNumber(row.spot_fx_hedge_fee_usd)} USD
          </Typography.Text>
          <Typography.Text type="secondary" className="options-radar-subtext">
            占现货 {formatSignedPct(row.edge_pct_of_spot, 3)}
          </Typography.Text>
        </div>
      )
    },
    {
      title: "OKX 有符号币敞口",
      key: "coin-flow",
      align: "right",
      render: (_, row) => (
        <div className="options-radar-cell-stack options-radar-align-end">
          <Tooltip
            trigger={["hover", "focus"]}
            title={
              row.okx_signed_coin_flow < 0
                ? "负值表示买 OKX 净支出标的币，未锁汇时承受标的上涨敞口"
                : row.okx_signed_coin_flow > 0
                  ? "正值表示卖 OKX 净收取标的币，未锁汇时承受标的下跌敞口"
                  : "无 OKX 币本位现金流敞口"
            }
          >
            <Button
              type="text"
              size="small"
              className="options-radar-tooltip-trigger"
              aria-label={`OKX 有符号币现金流 ${formatSignedNumber(row.okx_signed_coin_flow, 4)} ${row.okx_quote_currency}`}
            >
              <strong>{formatSignedNumber(row.okx_signed_coin_flow, 4)} {row.okx_quote_currency}</strong>
            </Button>
          </Tooltip>
          <Typography.Text type="secondary" className="options-radar-subtext">
            1% 敏感度 {formatOptionNumber(row.spot_1pct_coin_exposure_usd)} USD
          </Typography.Text>
        </div>
      )
    },
    {
      title: "估算年化",
      dataIndex: "est_ref_apr_pct",
      align: "right",
      render: (value: number | null) => (
        <Typography.Text strong>{value != null ? formatSignedPct(value) : "—"}</Typography.Text>
      )
    },
    {
      title: "点差 / IV 差",
      key: "spread-iv",
      align: "right",
      render: (_, row) => (
        <div className="options-radar-cell-stack options-radar-align-end">
          <span>
            卖 {formatOptionPercent(row.sell_spread_pct)} / 买 {formatOptionPercent(row.buy_spread_pct)}
          </span>
          <Typography.Text type="secondary" className="options-radar-subtext">
            IV 差 {formatOptionPoints(row.iv_diff_pts)}
          </Typography.Text>
        </div>
      )
    },
    {
      title: "状态与风控",
      key: "status",
      render: (_, row) => {
        const executable = crossEffectiveFreshnessOk && row.executable_flag;
        return (
          <div className="options-radar-cell-stack">
            <Tag className={executable ? "options-radar-tag-sell-strong" : "options-radar-tag-warning"}>
              {executable ? "可执行" : "仅观察（行情陈旧或超差）"}
            </Tag>
            <RiskNotesCell notes={row.risk_notes} />
          </div>
        );
      }
    },
    {
      title: "盘口核验",
      key: "depth",
      render: (_, row) => (
        <Space size={4} wrap>
          <Button
            size="small"
            aria-label={`查看卖腿盘口 ${row.sell_symbol}`}
            onClick={() => inspectCrossLeg(row, "sell")}
          >
            卖腿盘口
          </Button>
          <Button
            size="small"
            aria-label={`查看买腿盘口 ${row.buy_symbol}`}
            onClick={() => inspectCrossLeg(row, "buy")}
          >
            买腿盘口
          </Button>
        </Space>
      )
    }
  ];

  const parityColumns: ColumnsType<ParityArbCandidate> = [
    {
      title: "到期 / DTE / 行权价",
      key: "contract",
      render: (_, row) => (
        <div className="options-radar-cell-stack">
          <Space size={4} wrap>
            <Typography.Text strong>{row.expiry_date}</Typography.Text>
            <Tag>{expiryTypeLabels[row.expiry_type]}</Tag>
            <Typography.Text strong>{formatOptionNumber(row.strike)} USD</Typography.Text>
          </Space>
          <Typography.Text type="secondary" className="options-radar-subtext">
            剩余 {formatOptionNumber(row.dte_days)} 天 · 偏离 {formatOptionPercent(row.moneyness_pct)}
          </Typography.Text>
        </div>
      )
    },
    {
      title: "方向",
      dataIndex: "direction",
      render: (direction: ParityArbCandidate["direction"]) => (
        <div className="options-radar-cell-stack">
          <Tag className="options-put-signal">
            {direction === "short_syn_long_perp" ? "合成空 + 多永续" : "合成多 + 空永续"}
          </Tag>
          <Typography.Text type="secondary" className="options-radar-subtext">
            {direction === "short_syn_long_perp" ? "卖 Call · 买 Put · 买永续" : "买 Call · 卖 Put · 卖永续"}
          </Typography.Text>
        </div>
      )
    },
    {
      title: "永续对冲比例 q",
      key: "hedge-q",
      render: (_, row) => {
        const isInverse = row.settlement_type === "inverse";
        const isScaled = Math.abs(row.hedge_perp_qty_per_coin - 1) >= HEDGE_Q_DIFF_THRESHOLD;
        return (
          <div className="options-radar-cell-stack">
            <Space size={4} wrap>
              <Typography.Text strong>
                {formatOptionNumber(row.hedge_perp_qty_per_coin, 5)} 币永续 / 1 币期权
              </Typography.Text>
              {isScaled ? (
                <Tag className="options-radar-tag-warning">反向缩放 q≠1</Tag>
              ) : isInverse ? (
                <Tag className="options-radar-tag-neutral">币本位反向</Tag>
              ) : null}
            </Space>
            <Typography.Text type="secondary" className="options-radar-subtext">
              {row.tick_sensitivity_usd != null
                ? `1-tick 敏感度 ±${formatOptionNumber(row.tick_sensitivity_usd)} USD`
                : isInverse
                  ? "1-tick 敏感度 —"
                  : "USDT 线性正向 · 1-tick 敏感度 —"}
            </Typography.Text>
          </div>
        );
      }
    },
    {
      title: "合成远期 vs 永续（USD）",
      key: "forward",
      align: "right",
      render: (_, row) => (
        <div className="options-radar-cell-stack options-radar-align-end">
          <span>合成远期 {formatOptionNumber(row.synthetic_forward_usd)} USD</span>
          <span>永续 {formatOptionNumber(row.perp_price_used)} USDT</span>
          {row.official_forward_usd != null && (
            <Typography.Text type="secondary" className="options-radar-subtext">
              官方 fwdPx {formatOptionNumber(row.official_forward_usd)} USD
            </Typography.Text>
          )}
        </div>
      )
    },
    {
      title: "净基差（USD）",
      key: "net-basis",
      align: "right",
      render: (_, row) => (
        <div className="options-radar-cell-stack options-radar-align-end">
          <Typography.Text strong>{formatSignedNumber(row.net_basis_usd)} USD</Typography.Text>
          <Typography.Text type="secondary" className="options-radar-subtext">
            毛基差 {formatSignedNumber(row.gross_basis_usd)} · 总费 {formatOptionNumber(row.total_est_fee_usd)} USD
          </Typography.Text>
        </div>
      )
    },
    {
      title: "纯基差净年化",
      dataIndex: "basis_net_apr_pct",
      align: "right",
      render: (value: number) => <Typography.Text strong>{formatSignedPct(value)}</Typography.Text>
    },
    {
      title: "资费影响 / 合并参考年化",
      key: "funding-combined",
      align: "right",
      render: (_, row) => (
        <div className="options-radar-cell-stack options-radar-align-end">
          <Tooltip
            trigger={["hover", "focus"]}
            title="永续资金费率按当前单期外推，后续浮动不锁定；缺失时严格显示 — 而非 0。"
          >
            <Button
              type="text"
              size="small"
              className="options-radar-tooltip-trigger"
              aria-label={`合并参考年化 ${row.combined_ref_apr_pct != null ? formatSignedPct(row.combined_ref_apr_pct) : "暂无"}`}
            >
              <strong>
                合并 {row.combined_ref_apr_pct != null ? formatSignedPct(row.combined_ref_apr_pct) : "—"}
              </strong>
            </Button>
          </Tooltip>
          <Typography.Text type="secondary" className="options-radar-subtext">
            资费影响 {row.perp_funding_effect_apr_pct != null ? formatSignedPct(row.perp_funding_effect_apr_pct) : "—"}
          </Typography.Text>
        </div>
      )
    },
    {
      title: "状态与盘口",
      key: "actions",
      render: (_, row) => {
        const executable = parityEffectiveFreshnessOk && row.executable_flag;
        return (
          <div className="options-radar-cell-stack">
            <Tag className={executable ? "options-radar-tag-sell-strong" : "options-radar-tag-warning"}>
              {executable ? "可执行" : "仅观察（行情陈旧或超差）"}
            </Tag>
            <Space size={4} wrap>
              <Button
                size="small"
                aria-label={`查看 Call 盘口 ${row.call_symbol}`}
                onClick={() => inspectParityLeg(row, "call")}
              >
                Call 盘口
              </Button>
              <Button
                size="small"
                aria-label={`查看 Put 盘口 ${row.put_symbol}`}
                onClick={() => inspectParityLeg(row, "put")}
              >
                Put 盘口
              </Button>
            </Space>
          </div>
        );
      }
    }
  ];

  const calendarColumns: ColumnsType<CalendarArbCandidate> = [
    {
      title: "近月 / 远月与跨度",
      key: "legs",
      render: (_, row) => (
        <div className="options-radar-cell-stack">
          <span>
            卖近 <Typography.Text strong>{row.near_expiry_date}</Typography.Text> ({formatOptionNumber(row.near_dte_days)}d)
          </span>
          <span>
            买远 <Typography.Text strong>{row.far_expiry_date}</Typography.Text> ({formatOptionNumber(row.far_dte_days)}d)
          </span>
          <Typography.Text type="secondary" className="options-radar-subtext">
            跨期 {formatOptionNumber(row.dte_gap_days)} 天 · {row.near_symbol} / {row.far_symbol}
          </Typography.Text>
        </div>
      )
    },
    {
      title: "行权价 / 类型",
      key: "strike",
      render: (_, row) => (
        <div className="options-radar-cell-stack">
          <Space size={4} wrap>
            <Typography.Text strong>{formatOptionNumber(row.strike)} USD</Typography.Text>
            <Tag className={row.side === "PUT" ? "options-radar-tag-sell" : "options-radar-tag-buy"}>{row.side}</Tag>
          </Space>
          <Typography.Text type="secondary" className="options-radar-subtext">
            偏离 {formatOptionPercent(row.moneyness_pct)} · 乘数 {formatOptionNumber(row.unit, 4)}
          </Typography.Text>
        </div>
      )
    },
    {
      title: "IV 倒挂",
      key: "iv-spread",
      align: "right",
      render: (_, row) => (
        <div className="options-radar-cell-stack options-radar-align-end">
          <Typography.Text strong>{formatOptionPoints(row.iv_spread_pts)}</Typography.Text>
          <Typography.Text type="secondary" className="options-radar-subtext">
            卖近月取买一 IV {formatOptionVolatility(row.near_bid_iv)} / 买远月取卖一 IV {formatOptionVolatility(row.far_ask_iv)}
          </Typography.Text>
        </div>
      )
    },
    {
      title: "净开仓成本（USD）",
      key: "net-debit",
      align: "right",
      render: (_, row) => {
        const isInverse = row.settlement_type === "inverse" || row.quote_currency !== "USDT";
        return (
          <div className="options-radar-cell-stack options-radar-align-end">
            <Space size={4} wrap>
              <Typography.Text strong>{formatSignedNumber(row.net_debit_per_contract_usd)} USD</Typography.Text>
              {row.entry_credit && <Tag className="options-put-signal">开仓收款</Tag>}
            </Space>
            {isInverse && row.native_net_debit_per_contract != null && (
              <Typography.Text type="secondary" className="options-radar-subtext">
                原生 {formatSignedNumber(row.native_net_debit_per_contract, 6)} {row.quote_currency}
              </Typography.Text>
            )}
            <Typography.Text type="secondary" className="options-radar-subtext">
              卖近买一 {formatOptionNumber(row.near_bid_usd)} / 买远卖一 {formatOptionNumber(row.far_ask_usd)} USD
            </Typography.Text>
          </div>
        );
      }
    },
    {
      title: "S=K 三档情景盈亏（USD）",
      key: "scenarios",
      align: "right",
      render: (_, row) => (
        <div className="options-radar-cell-stack options-radar-align-end">
          <span>
            基准 <Typography.Text strong>{formatSignedNumber(row.scenario_pnl_at_k_base_usd)} USD</Typography.Text>
          </span>
          <span className={row.scenario_pnl_at_k_iv_down_5_usd != null && row.scenario_pnl_at_k_iv_down_5_usd < 0 ? "options-arb-stress-negative" : undefined}>
            IV -5pp {formatSignedNumber(row.scenario_pnl_at_k_iv_down_5_usd)} USD
          </span>
          <span className={row.scenario_pnl_at_k_iv_down_10_usd != null && row.scenario_pnl_at_k_iv_down_10_usd < 0 ? "options-arb-stress-negative" : undefined}>
            IV -10pp {formatSignedNumber(row.scenario_pnl_at_k_iv_down_10_usd)} USD
          </span>
        </div>
      )
    },
    {
      title: "基准 ROI",
      key: "base-roi",
      align: "right",
      render: (_, row) => (
        <Typography.Text strong>
          {formatCalendarBaseRoi(row)}
        </Typography.Text>
      )
    },
    {
      title: "理论盈亏平衡区间",
      key: "breakeven",
      render: (_, row) => {
        const statusText = getBreakevenStatusLabel(row.breakeven_status);
        const hasBounds = row.breakeven_low_usd != null || row.breakeven_high_usd != null;
        return (
          <div className="options-radar-cell-stack">
            <span>
              {hasBounds
                ? `[${row.breakeven_low_usd != null ? formatOptionNumber(row.breakeven_low_usd) : "—"}, ${row.breakeven_high_usd != null ? formatOptionNumber(row.breakeven_high_usd) : "—"}] USD`
                : "—"}
            </span>
            <Typography.Text type="secondary" className="options-radar-subtext">
              {statusText}
              {row.profit_zone_width_pct != null ? ` · 宽 ${formatOptionPercent(row.profit_zone_width_pct)}` : ""}
            </Typography.Text>
          </div>
        );
      }
    },
    {
      title: "净 Theta / 净 Vega",
      key: "greeks",
      align: "right",
      render: (_, row) => (
        <div className="options-radar-cell-stack options-radar-align-end">
          <span>
            Θ {formatSignedNumber(row.net_theta, 4)} / ν {formatSignedNumber(row.net_vega, 4)}
          </span>
          <Typography.Text type="secondary" className="options-radar-subtext">
            Δ {formatSignedNumber(row.net_delta, 4)}
          </Typography.Text>
          <RiskNotesCell notes={row.risk_notes} />
        </div>
      )
    },
    {
      title: "盘口核验",
      key: "depth",
      render: (_, row) => (
        <Space size={4} wrap>
          <Button
            size="small"
            aria-label={`查看近月盘口 ${row.near_symbol}`}
            onClick={() => inspectCalendarLeg(row, "near")}
          >
            近月盘口
          </Button>
          <Button
            size="small"
            aria-label={`查看远月盘口 ${row.far_symbol}`}
            onClick={() => inspectCalendarLeg(row, "far")}
          >
            远月盘口
          </Button>
        </Space>
      )
    }
  ];

  const activeWarnings = mode === "cross_exchange"
    ? activeCrossData?.partial_warnings ?? []
    : mode === "parity_perp"
      ? activeParityData?.partial_warnings ?? []
      : activeCalendarData?.partial_warnings ?? [];

  return (
    <div className="options-put-pane" aria-label="套利扫描工作区">
      <Card size="small" className="options-put-workbench">
        <div className="options-put-decision-controls">
          <div className="options-put-control">
            <Typography.Text type="secondary">套利子模式</Typography.Text>
            <Segmented<ArbitrageMode>
              aria-label="套利扫描子模式"
              options={[
                { value: "cross_exchange", label: "跨所同合约" },
                { value: "parity_perp", label: "平价合成永续" },
                { value: "calendar", label: "日历倒挂" }
              ]}
              value={mode}
              onChange={(nextMode) => {
                setFilterError(null);
                onModeChange(nextMode);
              }}
            />
          </div>

          {mode === "cross_exchange" && (
            <div className="options-put-control">
              <Typography.Text type="secondary">合约方向</Typography.Text>
              <Segmented<SideFilter>
                aria-label="跨所合约方向"
                options={[
                  { value: "ALL", label: "全部" },
                  { value: "PUT", label: "Put" },
                  { value: "CALL", label: "Call" }
                ]}
                value={crossFilters.side}
                onChange={(side) => setCrossFilters((prev) => ({ ...prev, side }))}
              />
            </div>
          )}

          {mode === "calendar" && (
            <div className="options-put-control">
              <Typography.Text type="secondary">合约方向</Typography.Text>
              <Segmented<SideFilter>
                aria-label="日历合约方向"
                options={[
                  { value: "ALL", label: "全部" },
                  { value: "PUT", label: "Put" },
                  { value: "CALL", label: "Call" }
                ]}
                value={calendarBaseFilters.side}
                onChange={(side) => setCalendarBaseFilters((prev) => ({ ...prev, side }))}
              />
            </div>
          )}

          {loading && (
            <Space>
              <Spin size="small" />
              <Typography.Text type="secondary">正在扫描套利机会…</Typography.Text>
            </Space>
          )}
        </div>

        {mode === "cross_exchange" && (
          <Form<CrossFormValues>
            name="arb-cross-filters"
            form={crossForm}
            layout="vertical"
            initialValues={toCrossFormValues(crossFilters)}
            onFinish={submitCrossFilters}
            onValuesChange={() => setFilterError(null)}
          >
            <div className="options-put-core-filters">
              <Form.Item<CrossFormValues> name="max_coin_exposure" label="最大币敞口（币/1币名义）" rules={[{ required: true }]}>
                <InputNumber min={0} max={10} step={0.05} />
              </Form.Item>
              <Form.Item<CrossFormValues> name="min_net_edge_usd" label="最小锁汇净边际（USD）" rules={[{ required: true }]}>
                <InputNumber min={-100000} max={100000} step={10} />
              </Form.Item>
              <Form.Item<CrossFormValues> name="spot_hedge_fee_rate" label="现货换汇费率（%）" rules={[{ required: true }]}>
                <InputNumber min={0} max={10} step={0.01} />
              </Form.Item>
              <Form.Item className="options-put-apply">
                <Button type="primary" htmlType="submit">应用筛选</Button>
              </Form.Item>
            </div>
            <Collapse
              size="small"
              items={[{
                key: "cross-advanced",
                label: "跨所高级筛选（DTE / 点差 / Delta / 主力到期）",
                forceRender: true,
                children: (
                  <>
                    <div className="options-put-advanced-grid">
                      <Form.Item<CrossFormValues> name="min_dte_days" label="最短到期天数" rules={[{ required: true }]}>
                        <InputNumber min={0} step={1} />
                      </Form.Item>
                      <Form.Item<CrossFormValues> name="max_dte_days" label="最长到期天数" rules={[{ required: true }]}>
                        <InputNumber min={0.1} step={1} />
                      </Form.Item>
                      <Form.Item<CrossFormValues> name="max_spread_pct" label="点差上限（%）" rules={[{ required: true }]}>
                        <InputNumber min={0} max={100} step={0.5} />
                      </Form.Item>
                      <Form.Item<CrossFormValues> name="max_abs_delta" label="|Delta| 上限" rules={[{ required: true }]}>
                        <InputNumber min={0.01} max={1} step={0.05} />
                      </Form.Item>
                    </div>
                    <Space size={[16, 8]} wrap>
                      <Form.Item name="only_major_expiries" valuePropName="checked" noStyle>
                        <Checkbox>仅看主力到期日</Checkbox>
                      </Form.Item>
                      <Button onClick={restoreCrossDefaults}>恢复默认</Button>
                    </Space>
                  </>
                )
              }]}
            />
          </Form>
        )}

        {mode === "parity_perp" && (
          <Form<ParityFormValues>
            name="arb-parity-filters"
            form={parityForm}
            layout="vertical"
            initialValues={toParityFormValues(parityBaseFilters, effectiveParityFeeRate, effectiveParityFeeCap)}
            onFinish={submitParityFilters}
            onValuesChange={(changedValues) => {
              setFilterError(null);
              if ("fee_rate" in changedValues) parityDraftRef.current.fee_rate = true;
              if ("fee_cap_ratio" in changedValues) parityDraftRef.current.fee_cap_ratio = true;
            }}
          >
            <div className="options-put-core-filters">
              <Form.Item<ParityFormValues> name="max_moneyness_pct" label="最大偏离度（%）" rules={[{ required: true }]}>
                <InputNumber min={0.5} max={50} step={1} />
              </Form.Item>
              <Form.Item<ParityFormValues> name="perp_fee_rate" label="永续单边费率（%）" rules={[{ required: true }]}>
                <InputNumber min={0} max={5} step={0.01} />
              </Form.Item>
              <Form.Item<ParityFormValues> name="max_spread_pct" label="点差上限（%）" rules={[{ required: true }]}>
                <InputNumber min={0} max={100} step={0.5} />
              </Form.Item>
              <Form.Item className="options-put-apply">
                <Button type="primary" htmlType="submit">应用筛选</Button>
              </Form.Item>
            </div>
            <Collapse
              size="small"
              items={[{
                key: "parity-advanced",
                label: "平价高级筛选（DTE / 期权费率 / 主力到期）",
                forceRender: true,
                children: (
                  <>
                    <div className="options-put-advanced-grid">
                      <Form.Item<ParityFormValues> name="min_dte_days" label="最短到期天数" rules={[{ required: true }]}>
                        <InputNumber min={0} step={1} />
                      </Form.Item>
                      <Form.Item<ParityFormValues> name="max_dte_days" label="最长到期天数" rules={[{ required: true }]}>
                        <InputNumber min={0.1} step={1} />
                      </Form.Item>
                      <Form.Item<ParityFormValues> name="fee_rate" label="期权交易费率（%）" rules={[{ required: true }]}>
                        <InputNumber min={0} max={100} step={0.001} />
                      </Form.Item>
                      <Form.Item<ParityFormValues> name="fee_cap_ratio" label="期权手续费上限（%）" rules={[{ required: true }]}>
                        <InputNumber min={0} max={100} step={0.5} />
                      </Form.Item>
                    </div>
                    <Space size={[16, 8]} wrap>
                      <Form.Item name="only_major_expiries" valuePropName="checked" noStyle>
                        <Checkbox>仅看主力到期日</Checkbox>
                      </Form.Item>
                      <Button onClick={restoreParityDefaults}>恢复默认</Button>
                    </Space>
                  </>
                )
              }]}
            />
          </Form>
        )}

        {mode === "calendar" && (
          <Form<CalendarFormValues>
            name="arb-calendar-filters"
            form={calendarForm}
            layout="vertical"
            initialValues={toCalendarFormValues(calendarBaseFilters, effectiveCalendarFeeRate, effectiveCalendarFeeCap)}
            onFinish={submitCalendarFilters}
            onValuesChange={(changedValues) => {
              setFilterError(null);
              if ("fee_rate" in changedValues) calendarDraftRef.current.fee_rate = true;
              if ("fee_cap_ratio" in changedValues) calendarDraftRef.current.fee_cap_ratio = true;
            }}
          >
            <div className="options-put-core-filters">
              <Form.Item<CalendarFormValues> name="min_iv_spread_pts" label="最小 IV 倒挂（百分点）" rules={[{ required: true }]}>
                <InputNumber min={-100} max={500} step={0.5} />
              </Form.Item>
              <Form.Item<CalendarFormValues> name="max_moneyness_pct" label="最大偏离度（%）" rules={[{ required: true }]}>
                <InputNumber min={0.5} max={50} step={1} />
              </Form.Item>
              <Form.Item<CalendarFormValues> name="min_dte_gap_days" label="最小跨期天数" rules={[{ required: true }]}>
                <InputNumber min={0.5} step={1} />
              </Form.Item>
              <Form.Item className="options-put-apply">
                <Button type="primary" htmlType="submit">应用筛选</Button>
              </Form.Item>
            </div>
            <Collapse
              size="small"
              items={[{
                key: "calendar-advanced",
                label: "日历高级筛选（近/远月 DTE / 点差 / 期权费率）",
                forceRender: true,
                children: (
                  <>
                    <div className="options-put-advanced-grid">
                      <Form.Item<CalendarFormValues> name="near_min_dte_days" label="近月最短天数" rules={[{ required: true }]}>
                        <InputNumber min={0} step={1} />
                      </Form.Item>
                      <Form.Item<CalendarFormValues> name="near_max_dte_days" label="近月最长天数" rules={[{ required: true }]}>
                        <InputNumber min={0.5} step={1} />
                      </Form.Item>
                      <Form.Item<CalendarFormValues> name="far_min_dte_days" label="远月最短天数" rules={[{ required: true }]}>
                        <InputNumber min={0.5} step={1} />
                      </Form.Item>
                      <Form.Item<CalendarFormValues> name="far_max_dte_days" label="远月最长天数" rules={[{ required: true }]}>
                        <InputNumber min={1} step={1} />
                      </Form.Item>
                      <Form.Item<CalendarFormValues> name="max_spread_pct" label="点差上限（%）" rules={[{ required: true }]}>
                        <InputNumber min={0} max={100} step={0.5} />
                      </Form.Item>
                      <Form.Item<CalendarFormValues> name="fee_rate" label="期权交易费率（%）" rules={[{ required: true }]}>
                        <InputNumber min={0} max={100} step={0.001} />
                      </Form.Item>
                      <Form.Item<CalendarFormValues> name="fee_cap_ratio" label="期权手续费上限（%）" rules={[{ required: true }]}>
                        <InputNumber min={0} max={100} step={0.5} />
                      </Form.Item>
                    </div>
                    <Space size={[16, 8]} wrap>
                      <Button onClick={restoreCalendarDefaults}>恢复默认</Button>
                    </Space>
                  </>
                )
              }]}
            />
          </Form>
        )}

        {filterError && <Alert type="error" showIcon message={filterError} />}
      </Card>

      {error && <Alert type="error" showIcon message={error} />}

      {!!activeWarnings.length && (
        <Alert
          type="warning"
          showIcon
          message={`套利扫描提示（${activeWarnings.length}）`}
          description={
            <ul className="options-put-notes">
              {activeWarnings.map((warning, idx) => <li key={idx}>{warning}</li>)}
            </ul>
          }
        />
      )}

      {mode === "cross_exchange" && (
        <>
          <Alert
            type="warning"
            showIcon
            message="跨所套利风控声明（跨所保证金不可抵消 · 交割指数价差）"
            description={activeCrossData?.risk_disclaimer || CROSS_DISCLAIMER_FALLBACK}
          />

          {activeCrossData && !crossEffectiveFreshnessOk && (
            <Alert
              type="error"
              showIcon
              message={isClientExpired
                ? "快照已过期，仅观察不可执行"
                : "双所行情新鲜度门禁未通过 · 当前结果仅观察禁止执行"}
              description={isClientExpired
                ? (hasRefreshFailure
                  ? "本轮刷新失败导致保留旧快照，当前结果仅观察不可执行，请稍后重试刷新。"
                  : "当前快照已超过 30 秒有效期，当前结果仅观察不可执行，请刷新获取最新双所行情。")
                : (activeCrossData.summary.freshness_reason || "双所快照存在陈旧或超差，请等待新鲜行情。")}
            />
          )}

          {activeCrossData && (
            <section aria-label="跨所套利汇总" className="options-radar-kpi-grid">
              <div className="options-radar-kpi">
                <span className="options-radar-kpi-label">重合合约数</span>
                <strong className="options-radar-kpi-value">{activeCrossData.summary.matched_count}</strong>
                <span className="options-radar-kpi-sub">
                  开仓正边际 {activeCrossData.summary.positive_open_edge_count} 条
                </span>
              </div>
              <div className="options-radar-kpi">
                <span className="options-radar-kpi-label">现货锁汇正边际数</span>
                <strong className="options-radar-kpi-value">{activeCrossData.summary.positive_hedged_edge_count}</strong>
                <span className="options-radar-kpi-sub">
                  当前展示 {activeCrossData.opportunities.length} 条机会
                </span>
              </div>
              <div className="options-radar-kpi">
                <span className="options-radar-kpi-label">最高净边际（USD）</span>
                <strong className="options-radar-kpi-value">
                  {activeCrossData.summary.max_spot_hedged_edge_usd != null
                    ? `${formatSignedNumber(activeCrossData.summary.max_spot_hedged_edge_usd)} USD`
                    : "—"}
                </strong>
                <span className="options-radar-kpi-sub">按现货即刻换汇锁价口径</span>
              </div>
              <div className="options-radar-kpi">
                <span className="options-radar-kpi-label">双所快照时差与新鲜度</span>
                <Space size={6} wrap>
                  <strong className="options-radar-kpi-value">
                    {formatSnapshotGap(activeCrossData.summary.snapshot_gap_ms)}
                  </strong>
                  <Tag className={crossEffectiveFreshnessOk ? "options-radar-tag-sell-strong" : "options-radar-tag-warning"}>
                    {crossEffectiveFreshnessOk
                      ? "新鲜度通过"
                      : isClientExpired
                        ? "快照已过期 · 仅观察"
                        : "过旧或超差 · 仅观察"}
                  </Tag>
                </Space>
                <span className="options-radar-kpi-sub">
                  {activeCrossData.summary.freshness_reason
                    ?? `BN ${activeCrossData.summary.binance_as_of_ms != null ? formatOptionTime(activeCrossData.summary.binance_as_of_ms) : "—"} · OKX ${activeCrossData.summary.okx_as_of_ms != null ? formatOptionTime(activeCrossData.summary.okx_as_of_ms) : "—"}`}
                </span>
              </div>
            </section>
          )}

          <Card size="small" className="options-put-views">
            <section className="options-put-pane" aria-label="跨所同合约套利列表">
              <div className="options-put-pane-toolbar">
                <Typography.Text strong>
                  Binance vs OKX 同合约跨所套利扫描（按每 1 {underlying} 名义对齐）
                </Typography.Text>
                <Typography.Text type="secondary">点击卖腿/买腿按钮直开对应交易所 10 档盘口</Typography.Text>
              </div>
              <Table<CrossArbCandidate>
                size="small"
                rowKey={(row) => `${row.expiry_ms}|${row.strike}|${row.side}|${row.direction}`}
                columns={crossColumns}
                dataSource={activeCrossData?.opportunities ?? []}
                pagination={{ defaultPageSize: 15, pageSizeOptions: [15, 30, 40], showSizeChanger: true }}
                scroll={{ x: "max-content" }}
                locale={{ emptyText: loading ? "正在扫描跨所同合约套利机会…" : "暂无符合条件的跨所套利机会" }}
              />
            </section>
          </Card>
        </>
      )}

      {mode === "parity_perp" && (
        <>
          {activeParityData && <PerpReferenceBar perp={activeParityData.perp} />}

          <Alert
            type="warning"
            showIcon
            message="平价合成永续口径说明"
            description={activeParityData?.risk_disclaimer || PARITY_DISCLAIMER_FALLBACK}
          />

          {activeParityData && !parityEffectiveFreshnessOk && (
            <Alert
              type="error"
              showIcon
              message={isClientExpired
                ? "快照已过期，仅观察不可执行"
                : "期权与永续新鲜度门禁未通过 · 仅观察不可执行"}
              description={isClientExpired
                ? (hasRefreshFailure
                  ? "本轮刷新失败导致保留旧快照，当前结果仅观察不可执行，请稍后重试刷新。"
                  : "当前快照已超过 30 秒有效期，当前结果仅观察不可执行，请刷新获取最新行情。")
                : (activeParityData.summary.freshness_reason || "期权链或永续 BBO 存在陈旧或超差。")}
            />
          )}

          {activeParityData && (
            <section aria-label="平价套利汇总" className="options-radar-kpi-grid">
              <div className="options-radar-kpi">
                <span className="options-radar-kpi-label">评估 Call+Put 配对数</span>
                <strong className="options-radar-kpi-value">{activeParityData.summary.evaluated_pairs}</strong>
                <span className="options-radar-kpi-sub">
                  正净基差 {activeParityData.summary.positive_basis_count} 条
                </span>
              </div>
              <div className="options-radar-kpi">
                <span className="options-radar-kpi-label">最高纯基差净年化</span>
                <strong className="options-radar-kpi-value">
                  {formatSignedPct(activeParityData.summary.best_basis_net_apr_pct)}
                </strong>
                <span className="options-radar-kpi-sub">已扣期权开仓费与永续双边费</span>
              </div>
              <div className="options-radar-kpi">
                <span className="options-radar-kpi-label">最高合并参考年化</span>
                <strong className="options-radar-kpi-value">
                  {activeParityData.summary.best_combined_ref_apr_pct != null
                    ? formatSignedPct(activeParityData.summary.best_combined_ref_apr_pct)
                    : "—"}
                </strong>
                <span className="options-radar-kpi-sub">缺资费时严格显示 —，不填 0</span>
              </div>
              <div className="options-radar-kpi">
                <span className="options-radar-kpi-label">行情同步与新鲜度</span>
                <Space size={6} wrap>
                  <Tag className={parityEffectiveFreshnessOk ? "options-radar-tag-sell-strong" : "options-radar-tag-warning"}>
                    {parityEffectiveFreshnessOk
                      ? "新鲜度通过"
                      : isClientExpired
                        ? "快照已过期 · 仅观察"
                        : "过旧或超差 · 仅观察"}
                  </Tag>
                </Space>
                <span className="options-radar-kpi-sub">
                  {activeParityData.summary.freshness_reason
                    ?? `期权 ${activeParityData.summary.option_as_of_ms != null ? formatOptionTime(activeParityData.summary.option_as_of_ms) : "—"} · 永续 ${activeParityData.summary.perp_bbo_as_of_ms != null ? formatOptionTime(activeParityData.summary.perp_bbo_as_of_ms) : "—"}`}
                </span>
              </div>
            </section>
          )}

          <Card size="small" className="options-put-views">
            <section className="options-put-pane" aria-label="平价合成永续套利列表">
              <div className="options-put-pane-toolbar">
                <Typography.Text strong>
                  {exchangeShortLabel(exchange)} {underlying} 平价合成永续基差列表
                </Typography.Text>
                <Typography.Text type="secondary">
                  展开行查看 Call + Put + 永续三腿明细，可一键打开 Call / Put 10 档盘口
                </Typography.Text>
              </div>
              <Table<ParityArbCandidate>
                size="small"
                rowKey={(row) => `${row.expiry_ms}|${row.strike}|${row.direction}|${row.call_symbol}|${row.put_symbol}`}
                columns={parityColumns}
                dataSource={activeParityData?.opportunities ?? []}
                expandable={{
                  columnTitle: "三腿明细",
                  expandIcon: ({ expanded, onExpand, record }) => (
                    <Button
                      size="small"
                      type="link"
                      className="options-put-contract-button"
                      aria-expanded={expanded}
                      aria-label={`${expanded ? "收起" : "展开"}三腿明细 ${record.expiry_date} ${record.strike} ${record.direction}`}
                      onClick={(event) => onExpand(record, event)}
                    >
                      {expanded ? "收起三腿" : "三腿明细"}
                    </Button>
                  ),
                  expandedRowRender: (row) => (
                    <ParityThreeLegsDetail
                      row={row}
                      perp={activeParityData?.perp ?? null}
                      onInspectLeg={inspectParityLeg}
                    />
                  )
                }}
                pagination={{ defaultPageSize: 15, pageSizeOptions: [15, 30, 40], showSizeChanger: true }}
                scroll={{ x: "max-content" }}
                locale={{ emptyText: loading ? "正在扫描平价合成永续机会…" : "暂无符合条件的平价合成永续机会" }}
              />
            </section>
          </Card>
        </>
      )}

      {mode === "calendar" && (
        <>
          <Alert
            type="warning"
            showIcon
            message="日历倒挂口径说明（含 Vol Crush 情景压测）"
            description={activeCalendarData?.risk_disclaimer || CALENDAR_DISCLAIMER_FALLBACK}
          />

          {activeCalendarData && !calendarEffectiveFreshnessOk && (
            <Alert
              type="error"
              showIcon
              message={isClientExpired
                ? "快照已过期，仅观察不可执行"
                : "期权链快照新鲜度未通过 · 仅观察，不可执行"}
              description={isClientExpired
                ? (hasRefreshFailure
                  ? "本轮刷新失败导致保留旧快照，当前结果仅观察，不可执行，请稍后重试刷新。"
                  : "当前日历快照已超过 30 秒有效期，当前结果仅观察，不可执行，请刷新确认最新行情。")
                : (activeCalendarData.summary.freshness_reason
                  ? `${activeCalendarData.summary.freshness_reason}（当前结果仅观察，不可执行）`
                  : "期权链快照存在陈旧，当前结果仅观察，不可执行，请刷新确认。")}
            />
          )}

          {activeCalendarData && (
            <section aria-label="日历倒挂汇总" className="options-radar-kpi-grid">
              <div className="options-radar-kpi">
                <span className="options-radar-kpi-label">评估组合数</span>
                <strong className="options-radar-kpi-value">{activeCalendarData.summary.evaluated_pairs}</strong>
                <span className="options-radar-kpi-sub">
                  当前展示 {activeCalendarData.opportunities.length} 条机会
                </span>
              </div>
              <div className="options-radar-kpi">
                <span className="options-radar-kpi-label">开仓收款数（entry_credit）</span>
                <strong className="options-radar-kpi-value">{activeCalendarData.summary.entry_credit_count}</strong>
                <span className="options-radar-kpi-sub">仅客观标注开仓净现金流为收款</span>
              </div>
              <div className="options-radar-kpi">
                <span className="options-radar-kpi-label">正 IV 倒挂数</span>
                <strong className="options-radar-kpi-value">{activeCalendarData.summary.positive_iv_spread_count}</strong>
                <span className="options-radar-kpi-sub">卖近月取买一 IV 高于买远月取卖一 IV</span>
              </div>
              <div className="options-radar-kpi">
                <span className="options-radar-kpi-label">最大 IV 倒挂</span>
                <strong className="options-radar-kpi-value">
                  {formatOptionPoints(activeCalendarData.summary.max_iv_spread_pts)}
                </strong>
                <span className="options-radar-kpi-sub">
                  {calendarEffectiveFreshnessOk
                    ? "快照新鲜度通过"
                    : isClientExpired
                      ? "快照已过期 · 仅观察，不可执行"
                      : (activeCalendarData.summary.freshness_reason ?? "快照过旧 · 仅观察，不可执行")}
                </span>
              </div>
            </section>
          )}

          <Card size="small" className="options-put-views">
            <section className="options-put-pane" aria-label="日历倒挂套利列表">
              <div className="options-put-pane-toolbar">
                <Typography.Text strong>
                  {exchangeShortLabel(exchange)} {underlying} 日历倒挂扫描（卖近月 / 买远月）
                </Typography.Text>
                <Typography.Text type="secondary">
                  提供基准与 Vol Crush (-5pp / -10pp) 情景估值，点击近/远月按钮直开 10 档盘口
                </Typography.Text>
              </div>
              <Table<CalendarArbCandidate>
                size="small"
                rowKey={(row) => `${row.near_symbol}|${row.far_symbol}`}
                columns={calendarColumns}
                dataSource={activeCalendarData?.opportunities ?? []}
                pagination={{ defaultPageSize: 15, pageSizeOptions: [15, 30, 40], showSizeChanger: true }}
                scroll={{ x: "max-content" }}
                locale={{ emptyText: loading ? "正在扫描日历倒挂机会…" : "暂无符合条件的日历倒挂机会" }}
              />
            </section>
          </Card>
        </>
      )}
    </div>
  );
}
