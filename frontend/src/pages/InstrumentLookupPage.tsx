import { AstroCardCreateModal, previewFuturesType, useAstroSubmitResult, type AstroSizingFormValues, type FuturesPreviewSelection } from "../components/astroCard/AstroCardCreateModal";
import {
  assignCompareColors,
  buildCompareItemId,
  encodeCompareConfigToSearchParams,
  normalizeLegDex,
} from "../components/pairCompare/math";
import { MAX_COMPARE_ITEMS, type CompareItem } from "../components/pairCompare/types";
import { getArbMvpStatus } from "../api/client";
import { startAdaptivePoll } from "../utils/pageVisibility";
import {
  BellOutlined,
  CloseOutlined,
  DownOutlined,
  InfoCircleOutlined,
  LineChartOutlined,
  PlusOutlined,
  PushpinOutlined,
  RadarChartOutlined,
  ReloadOutlined,
  RightOutlined,
  SaveOutlined,
  SearchOutlined,
  SettingOutlined,
  StopOutlined,
  SwapOutlined
} from "@ant-design/icons";
import {
  Alert,
  AutoComplete,
  Button,
  Checkbox,
  Drawer,
  Dropdown,
  Empty,
  Form,
  Input,
  InputNumber,
  Modal,
  Popover,
  Segmented,
  Select,
  Space,
  Spin,
  Switch,
  Table,
  Tag,
  Tooltip,
  Typography,
  message
} from "antd";
import type { ColumnsType } from "antd/es/table";
import dayjs from "dayjs";
import utc from "dayjs/plugin/utc";
import { memo, useCallback, useEffect, useId, useMemo, useRef, useState, useSyncExternalStore } from "react";

import {
  createTradeAvailabilityWatch,
  createInstrumentAstroCard,
  deleteTradeAvailabilityWatch,
  getTradeAvailability,
  getInstrumentMarketCap,
  getInstrumentStatistics,
  listTradeAvailabilityWatches,
  lookupInstrument,
  previewInstrumentAstroPair,
  querySymbolExchangeSpreads
} from "../api/client";
import type {
  ArbMvpStatus,
  CardTarget,
  AstroFuturesCardType,
  AstroCardVariant,
  AstroInstrumentRouteRequest,
  AstroPairPlan,
  InstrumentExchangeSnapshot,
  InstrumentLookupResult,
  InstrumentMarketCapResult,
  InstrumentMarketCandidate,
  InstrumentSpreadComparison,
  InstrumentStatisticsResult,
  MarketTradeAvailability,
  MarketSnapshot,
  MarketType,
  SymbolSpreadPoint,
  SymbolSpreadQueryResult,
  TradeActionStatus,
  TradeAvailabilityResult,
  TradeAvailabilityWatch
} from "../api/types";
import {
  listTriageMutes,
  muteTriageRoute,
  navigateToTriage,
  removeTriageMute,
  type AstroDraftRecord,
  type TriageDossierQuery,
  type TriageDossierResponse,
  type TriageMuteItem
} from "../api/triage";
import { AstroDraftDrawer } from "../components/triage/AstroDraftDrawer";
import {
  buildCanonicalRouteKey,
  getRouteLockVersion,
  isRouteInFlight,
  isRouteLockedUnknown,
  notifyQuickCreateOutcome,
  quickCreatePausedCard,
  subscribeRouteLocks
} from "../components/triage/quickCreatePausedCard";
import { resolveHistoryIntervalSeconds } from "../constants/queryLimits";
import { addFloatingWatchSymbol } from "../utils/floatingWatch";
import { formatAliasOriginalBadge, matchesWithAliasGroups } from "../utils/symbolAliases";
import {
  exchangeRuleMatches,
  exchangeSymbolMuteVenue,
  formatVenueKey,
  formatVenueShort,
  isExchangeMuteItem,
  isExchangeSymbolMuteItem,
  matchMuteForSpreadRow,
  muteItemKey,
  relevantMutesForSymbol
} from "../utils/triageMutes";

dayjs.extend(utc);

const LAST_SYMBOL_KEY = "taoli1.instrumentLookup.lastSymbol.v1";
const SAVED_SYMBOLS_KEY = "taoli1.instrumentLookup.savedSymbols.v1";
const MAX_SAVED_SYMBOLS = 30;
const HIDDEN_SPREAD_TYPES_KEY = "instrument-hidden-spread-types";
const DEFAULT_HIDDEN_SPREAD_TYPES: SpreadTypeFilter[] = ["SS", "reverse_sf"];
const SPREAD_TYPE_FILTER_SET = new Set<SpreadTypeFilter>(["FF", "SF", "SS", "reverse_sf"]);
const AUTO_REFRESH_MS = 10_000;
const MARKET_CAP_REFRESH_MS = 300_000;
const STATISTICS_REFRESH_MS = 120_000;
const STATS_PENDING_RETRY_MS = 1_500;
const STATS_PENDING_MAX_RETRIES = 6;

type MarketDensity = "compact" | "full";

function readLayoutPreference(key: string): string | null {
  try {
    return window.localStorage.getItem(key);
  } catch {
    return null;
  }
}

function saveLayoutPreference(key: string, value: string) {
  try {
    window.localStorage.setItem(key, value);
  } catch {
    // Layout preferences remain usable when storage is unavailable.
  }
}

function readHiddenSpreadTypesPreference(): SpreadTypeFilter[] {
  const raw = readLayoutPreference(HIDDEN_SPREAD_TYPES_KEY);
  if (raw === null) return [...DEFAULT_HIDDEN_SPREAD_TYPES];
  try {
    const parsed: unknown = JSON.parse(raw);
    if (!Array.isArray(parsed)) return [...DEFAULT_HIDDEN_SPREAD_TYPES];
    const valid: SpreadTypeFilter[] = [];
    for (const item of parsed) {
      if (typeof item === "string" && SPREAD_TYPE_FILTER_SET.has(item as SpreadTypeFilter)) {
        const typed = item as SpreadTypeFilter;
        if (!valid.includes(typed)) valid.push(typed);
      }
    }
    return valid;
  } catch {
    return [...DEFAULT_HIDDEN_SPREAD_TYPES];
  }
}

function historyIssueText(error: string | null | undefined): string | null {
  if (!error || error === "双方无同一分钟历史价格" || error === "未返回可用分钟K线") return null;
  if (/超时|timeout/i.test(error)) return "历史请求超时，稍后重试";
  if (/限流|429|50011/.test(error)) return "历史接口限流，稍后重试";
  if (error.includes("已过期")) return "历史数据未更新";
  return "历史数据获取失败";
}

const exchangeLabels: Record<string, string> = {
  aster: "Aster",
  binance: "Binance",
  bitget: "Bitget",
  bybit: "Bybit",
  gate: "Gate",
  hyperliquid: "Hyperliquid",
  lighter: "Lighter",
  "rh-lighter": "RH Lighter",
  arcus: "Arcus",
  okx: "OKX"
};
const exchangeShortLabels: Record<string, string> = {
  aster: "aster",
  binance: "bn",
  bitget: "bg",
  bybit: "by",
  gate: "gate",
  hyperliquid: "hl",
  lighter: "lit",
  "rh-lighter": "rh-lit",
  arcus: "arcus",
  okx: "okx"
};
const chartExchanges: Record<MarketType, Set<string>> = {
  spot: new Set(["binance", "okx", "bybit", "gate", "bitget", "lighter", "rh-lighter"]),
  future: new Set(["binance", "okx", "bybit", "gate", "bitget", "aster", "hyperliquid", "lighter", "rh-lighter", "arcus"])
};
const seriesColors = ["#0f766e", "#2563eb", "#d97706", "#b42318", "#7c3aed", "#0891b2", "#475569"];

type TrendState = {
  loading: boolean;
  error: string;
  result: SymbolSpreadQueryResult | null;
};

type PriceSeries = {
  exchange: string;
  points: Array<{ bucketAt: string; price: number }>;
};



type SpreadTypeFilter = "FF" | "SF" | "SS" | "reverse_sf";
type SpreadSortKey = "opportunity_type" | "buy_market" | "sell_market" | "executable_spread_pct" | "close_spread_pct" | "max_spread_24h";
type SpreadSort = { key: SpreadSortKey; order: "ascend" | "descend" } | null;
type InstrumentSpreadRow = InstrumentSpreadComparison & { quoteUnavailable?: boolean };
type SpreadOrderLock = { symbol: string; rows: InstrumentSpreadComparison[] };

const spreadTypeFilterOptions: Array<{ label: string; value: SpreadTypeFilter }> = [
  { label: "FF 合约-合约", value: "FF" },
  { label: "SF 现货-合约", value: "SF" },
  { label: "SS 现货-现货", value: "SS" },
  { label: "反向 SF 合约-现货", value: "reverse_sf" }
];

function initialSymbol(): string {
  if (typeof window === "undefined") {
    return "BTC";
  }
  const fromUrl = new URLSearchParams(window.location.search).get("symbol");
  return fromUrl || window.localStorage.getItem(LAST_SYMBOL_KEY) || "BTC";
}

function normalizeSymbol(value: string): string {
  const compact = value.trim().toUpperCase().replace(/[-_/\s]/g, "");
  if (!compact) {
    return "";
  }
  return compact.endsWith("USDT") ? compact : `${compact}USDT`;
}

function readSavedSymbols(): string[] {
  if (typeof window === "undefined") return [];
  try {
    const stored = JSON.parse(window.localStorage.getItem(SAVED_SYMBOLS_KEY) ?? "[]");
    if (!Array.isArray(stored)) return [];
    return [...new Set(stored
      .filter((value): value is string => typeof value === "string")
      .map(normalizeSymbol)
      .filter((value) => /^[A-Z0-9]+USDT$/.test(value) && value.length <= 50))].slice(0, MAX_SAVED_SYMBOLS);
  } catch {
    return [];
  }
}

function price(value: number | null | undefined): string {
  if (typeof value !== "number" || !Number.isFinite(value)) {
    return "-";
  }
  const abs = Math.abs(value);
  if (abs >= 10_000) return value.toLocaleString("en-US", { maximumFractionDigits: 2 });
  if (abs >= 100) return value.toFixed(3).replace(/0+$/, "").replace(/\.$/, "");
  if (abs >= 1) return value.toFixed(5).replace(/0+$/, "").replace(/\.$/, "");
  return value.toPrecision(6);
}

function compactUsdt(value: number | null | undefined): string {
  if (typeof value !== "number" || !Number.isFinite(value)) {
    return "-";
  }
  return `${new Intl.NumberFormat("zh-CN", {
    notation: "compact",
    maximumFractionDigits: 2
  }).format(value)} USDT`;
}

function compactUsd(value: number | null | undefined): string {
  if (typeof value !== "number" || !Number.isFinite(value)) return "-";
  return `${new Intl.NumberFormat("zh-CN", { notation: "compact", maximumFractionDigits: 2 }).format(value)} USD`;
}

function multiple(value: number | null): string {
  return value === null || !Number.isFinite(value)
    ? "-"
    : `${new Intl.NumberFormat("zh-CN", { maximumSignificantDigits: 3 }).format(value)}x`;
}

function signedPct(value: number | null | undefined, digits = 3): string {
  if (typeof value !== "number" || !Number.isFinite(value)) {
    return "-";
  }
  return `${value >= 0 ? "+" : ""}${value.toFixed(digits)}%`;
}

function marketTypeLabel(value: MarketType): string {
  return value === "spot" ? "现货" : "永续";
}

function MarketTypeTag({ value }: { value: MarketType }) {
  const isSpot = value === "spot";
  return (
    <Tag className={`instrument-market-type-tag instrument-market-type-tag--${isSpot ? "spot" : "future"}`}>
      {isSpot ? "现货" : "永续合约"}
    </Tag>
  );
}

function SpreadTypeTag({ spread }: { spread: InstrumentSpreadComparison }) {
  const presentation = spread.opportunity_type === "FF"
    ? { code: "FF", route: "合约 → 合约", tone: "ff" }
    : spread.opportunity_type === "SF"
      ? { code: "SF", route: "现货 → 合约", tone: "sf" }
      : spread.opportunity_type === "SS"
        ? { code: "SS", route: "现货 → 现货", tone: "ss" }
        : { code: "反向 SF", route: "合约 → 现货", tone: "reverse-sf" };
  return (
    <Tag className={`instrument-spread-type-tag instrument-spread-type-tag--${presentation.tone}`}>
      <span><strong>{presentation.code}</strong> · {presentation.route}</span>
      <b>{exchangeShortLabels[spread.buy_exchange] ?? spread.buy_exchange} → {exchangeShortLabels[spread.sell_exchange] ?? spread.sell_exchange}</b>
    </Tag>
  );
}

function spreadGroupKey(spread: InstrumentSpreadComparison): string {
  if (!spread.buy_raw_symbol || !spread.sell_raw_symbol) return spread.id;
  return JSON.stringify([
    [spread.buy_exchange, spread.buy_market_type, spread.buy_dex ?? "", spread.buy_raw_symbol],
    [spread.sell_exchange, spread.sell_market_type, spread.sell_dex ?? "", spread.sell_raw_symbol]
  ].map((market) => JSON.stringify(market)).sort());
}

const SpreadQuoteCell = memo(function SpreadQuoteCell({ spread, side, market }: {
  spread: InstrumentSpreadRow;
  side: "buy" | "sell";
  market: MarketSnapshot | null;
}) {
  const isBuy = side === "buy";
  if (spread.quoteUnavailable) {
    return (
      <div className="instrument-spread-quote">
        <span className="instrument-spread-quote-side">{isBuy ? "买入 Ask（卖一）" : "卖出 Bid（买一）"}</span>
        <strong className="instrument-spread-quote-price">—</strong>
        <dl>
          {["24h 成交额", "资金费率", "结算周期", "下次结算"].map((label) => (
            <div key={label}><dt>{label}</dt><dd>—</dd></div>
          ))}
        </dl>
        <span className="instrument-spread-quote-updated">行情暂不可用，等待刷新</span>
      </div>
    );
  }
  const isFuture = (isBuy ? spread.buy_market_type : spread.sell_market_type) === "future";
  const rate = isBuy ? spread.buy_funding_rate_pct : spread.sell_funding_rate_pct;
  const interval = isBuy ? spread.buy_funding_interval_hours : spread.sell_funding_interval_hours;
  const volume = isBuy ? spread.buy_volume_24h_usdt : spread.sell_volume_24h_usdt;
  const timestamp = isBuy ? spread.buy_timestamp : spread.sell_timestamp;
  const estimated = (field: string) => market?.estimated_fields?.length
    ? market.estimated_fields.includes(field)
    : isBuy ? spread.buy_is_estimated : spread.sell_is_estimated;
  const fundingAvailable = typeof rate === "number" && Number.isFinite(rate);
  const intervalAvailable = typeof interval === "number" && Number.isFinite(interval) && interval > 0;
  return (
    <div className="instrument-spread-quote">
      <span className="instrument-spread-quote-side">{isBuy ? "买入 Ask（卖一）" : "卖出 Bid（买一）"}</span>
      <strong className="instrument-spread-quote-price">{price(isBuy ? spread.buy_ask : spread.sell_bid)}</strong>
      <dl>
        <div>
          <dt>24h 成交额</dt>
          <dd title={typeof volume === "number" && Number.isFinite(volume) ? volume.toLocaleString("en-US", { maximumFractionDigits: 2 }) + " USDT / 24h" : "成交额未提供"}>{estimated("volume_24h_usdt") && volume != null ? "≈ " : ""}{compactUsdt(volume)}</dd>
        </div>
        <div>
          <dt>资金费率</dt>
          <dd className={isFuture && fundingAvailable ? "instrument-rate-" + tone(rate) : ""}>
            <span title="每次结算的资金费率；正值为多头支付空头，负值为空头支付多头。双方周期可能不同，不能直接按费率相减。≈ 表示预估数据。">
              {isFuture ? fundingAvailable ? <>{estimated("funding_rate_pct") ? "≈ " : ""}{signedPct(rate, 6)}</> : "未提供" : "不适用（现货）"}
            </span>
          </dd>
        </div>
        <div>
          <dt>结算周期</dt>
          <dd>{isFuture ? intervalAvailable ? <>{estimated("funding_interval_hours") ? "≈ " : ""}每 {interval} 小时</> : "未提供" : "无（现货）"}</dd>
        </div>
        {isFuture && market?.funding_next_time ? (
          <div>
            <dt>下次结算</dt>
            <dd title={"北京时间 " + fullTime(market.funding_next_time)}>{estimated("funding_next_time") ? "≈ " : ""}{dayjs.utc(market.funding_next_time).utcOffset(8).format("MM-DD HH:mm")}</dd>
          </div>
        ) : null}
      </dl>
      <span className="instrument-spread-quote-updated" title={"北京时间 " + fullTime(timestamp)}>行情更新 {ageText(timestamp)}</span>
    </div>
  );
});

function spreadTypeOrder(value: InstrumentSpreadComparison["opportunity_type"]): number {
  if (value === "FF") return 0;
  if (value === "SF") return 1;
  if (value === "SS") return 2;
  return 3;
}

function spreadTypeFilter(value: InstrumentSpreadComparison["opportunity_type"]): SpreadTypeFilter {
  return value ?? "reverse_sf";
}

function exchangeNameOrder(left: string, right: string): number {
  const leftName = exchangeLabels[left] ?? left;
  const rightName = exchangeLabels[right] ?? right;
  return leftName.localeCompare(rightName, "en", { sensitivity: "base" });
}

function exactMarkets(result: InstrumentLookupResult | null): InstrumentMarketCandidate[] {
  if (!result) return [];
  if (Array.isArray(result.markets) && result.markets.length > 0) return result.markets;
  return result.exchanges.flatMap((snapshot) => [snapshot.spot, snapshot.future]
    .filter((market): market is MarketSnapshot => market !== null)
    .map((market) => ({
      ...market,
      data_status: "live" as const,
      age_seconds: Math.max(0, dayjs().diff(dayjs.utc(market.timestamp), "second")),
      stale_after_seconds: 30,
      error: snapshot.error
    })));
}

function volumeTotals(markets: InstrumentMarketCandidate[]) {
  const distinct = new Map<string, InstrumentMarketCandidate>();
  const unidentifiable = { future: 0, spot: 0 };
  for (const market of markets) {
    const identity = exactMarketKey(market);
    if (!identity) {
      unidentifiable[market.market_type] += 1;
      continue;
    }
    const key = JSON.stringify([identity, market.symbol_alias_price_multiplier ?? 1, market.contract_size_multiplier ?? null]);
    const previous = distinct.get(key);
    if (!previous || Date.parse(market.timestamp) > Date.parse(previous.timestamp)) distinct.set(key, market);
  }
  const totals = {
    future: { amount: 0, included: 0, total: unidentifiable.future, estimated: 0, aliases: 0 },
    spot: { amount: 0, included: 0, total: unidentifiable.spot, estimated: 0, aliases: 0 }
  };
  for (const market of distinct.values()) {
    const total = totals[market.market_type];
    total.total += 1;
    if (market.symbol_alias_original_symbol
      && market.symbol_alias_original_symbol.toUpperCase() !== market.symbol.toUpperCase()) {
      total.aliases += 1;
      continue;
    }
    const amount = market.volume_24h_usdt;
    const observed = Date.parse(market.upstream_timestamp ?? market.timestamp);
    if (market.data_status !== "live" || !Number.isFinite(observed)
      || Date.now() - observed > market.stale_after_seconds * 1000
      || typeof amount !== "number" || !Number.isFinite(amount) || amount < 0) continue;
    total.amount += amount;
    total.included += 1;
    if (market.is_estimated && (!market.estimated_fields?.length || market.estimated_fields.includes("volume_24h_usdt"))) {
      total.estimated += 1;
    }
  }
  return totals;
}

function marketDex(market: Pick<MarketSnapshot, "exchange" | "market_type" | "raw_symbol" | "dex">): string | null {
  if (market.dex) return market.dex;
  if (market.exchange !== "hyperliquid" || market.market_type !== "future") return null;
  const separator = market.raw_symbol.indexOf(":");
  return separator > 0 ? market.raw_symbol.slice(0, separator).toLowerCase() : "main";
}

function exactMarketKey(market: Pick<MarketSnapshot, "exchange" | "market_type" | "raw_symbol" | "dex">): string | null {
  const rawSymbol = market.raw_symbol?.trim();
  if (!rawSymbol || !market.exchange || !market.market_type) return null;
  const prefix = market.exchange.toLowerCase() === "hyperliquid" && market.market_type === "future"
    ? rawSymbol.includes(":") ? rawSymbol.split(":", 1)[0].toLowerCase() : "main"
    : null;
  const declaredDex = market.dex?.trim().toLowerCase() || null;
  if (prefix && declaredDex && prefix !== declaredDex) return null;
  return JSON.stringify([market.exchange.toLowerCase(), market.market_type, rawSymbol.toUpperCase(), declaredDex ?? prefix ?? ""]);
}

function associateMarkets(quotes: InstrumentMarketCandidate[], diagnostics: MarketTradeAvailability[]) {
  const counts = (keys: Array<string | null>) => keys.reduce((result, key) => {
    if (key) result.set(key, (result.get(key) ?? 0) + 1);
    return result;
  }, new Map<string, number>());
  const quoteCounts = counts(quotes.map(exactMarketKey));
  const diagnosticCounts = counts(diagnostics.map(exactMarketKey));
  const uniqueDiagnostics = new Map(diagnostics.map((market) => [exactMarketKey(market), market]));
  const rows: Array<{ quote: InstrumentMarketCandidate | null; diagnostic: MarketTradeAvailability | null }> = quotes.map((quote) => {
    const key = exactMarketKey(quote);
    return {
      quote,
      diagnostic: key && quoteCounts.get(key) === 1 && diagnosticCounts.get(key) === 1
        ? uniqueDiagnostics.get(key) ?? null : null
    };
  });
  for (const diagnostic of diagnostics) {
    const key = exactMarketKey(diagnostic);
    if (!key || quoteCounts.get(key) !== 1 || diagnosticCounts.get(key) !== 1) {
      rows.push({ quote: null, diagnostic });
    }
  }
  return rows;
}

function diagnosticFreshness(market: MarketTradeAvailability, quote: InstrumentMarketCandidate | null): string | null {
  const observed = Date.parse(market.observed_at);
  const quoteTime = quote ? Date.parse(quote.upstream_timestamp ?? quote.timestamp) : NaN;
  const cutoff = (quote?.stale_after_seconds ?? 30) * 1000;
  // 与后端 trade-status 60s 只读结果缓存对齐，避免缓存命中窗内误闪橙色「已过期」。
  const diagCutoff = Math.max(cutoff, 65_000);
  if (!Number.isFinite(observed)) return "诊断时间未知";
  if (Date.now() - observed > diagCutoff) return "诊断已过期";
  if (Number.isFinite(quoteTime) && quoteTime - observed > diagCutoff) return "诊断旧于行情";
  if (!market.orderbook_updated_at || !Number.isFinite(Date.parse(market.orderbook_updated_at)) || Date.now() - Date.parse(market.orderbook_updated_at) > diagCutoff) return "盘口过期或缺失";
  if (!Number.isFinite(Date.parse(market.market_data_updated_at)) || Date.now() - Date.parse(market.market_data_updated_at) > diagCutoff) return "诊断行情已过期";
  return null;
}

function pairSpreadSymbol(exchange: string, rawSymbol: string | null | undefined, fallback: string): string {
  const value = rawSymbol?.trim() || fallback;
  if (exchange !== "hyperliquid") return value;
  const separator = value.indexOf(":");
  return separator > 0 ? value.slice(separator + 1) : value;
}

function exactSpreadMarket(
  result: InstrumentLookupResult,
  exchange: string,
  marketType: MarketType,
  rawSymbol: string,
  dex: string | null
): InstrumentMarketCandidate | null {
  return exactMarkets(result).find((market) => (
    market.exchange === exchange
    && market.market_type === marketType
    && market.raw_symbol === rawSymbol
    && (marketDex(market) ?? "") === (dex ?? "")
  )) ?? null;
}

function pairSpreadBlocker(spread: InstrumentSpreadComparison): string | null {
  const unsupported = [
    { exchange: spread.buy_exchange, marketType: spread.buy_market_type },
    { exchange: spread.sell_exchange, marketType: spread.sell_market_type }
  ].find((leg) => !chartExchanges[leg.marketType].has(leg.exchange));
  if (!unsupported) return null;
  const exchange = exchangeLabels[unsupported.exchange] ?? unsupported.exchange;
  return `价差查询暂不支持 ${exchange} ${marketTypeLabel(unsupported.marketType)}`;
}

function astroRoute(symbol: string, spread: InstrumentSpreadComparison): AstroInstrumentRouteRequest {
  return {
    symbol,
    buy_exchange: spread.buy_exchange,
    buy_market_type: spread.buy_market_type,
    buy_raw_symbol: spread.buy_raw_symbol,
    buy_dex: spread.buy_dex,
    sell_exchange: spread.sell_exchange,
    sell_market_type: spread.sell_market_type,
    sell_raw_symbol: spread.sell_raw_symbol,
    sell_dex: spread.sell_dex
  };
}

function instrumentMarket(
  result: InstrumentLookupResult,
  exchange: string,
  marketType: MarketType
): MarketSnapshot | null {
  const snapshot = result.exchanges.find((item) => item.exchange === exchange);
  return (marketType === "spot" ? snapshot?.spot : snapshot?.future) ?? null;
}

function directionalOpportunityType(
  buyMarketType: MarketType,
  sellMarketType: MarketType
): InstrumentSpreadComparison["opportunity_type"] {
  if (buyMarketType === "future" && sellMarketType === "future") return "FF";
  if (buyMarketType === "spot" && sellMarketType === "spot") return "SS";
  if (buyMarketType === "spot" && sellMarketType === "future") return "SF";
  return null;
}

/** 构造从标的查询跨所价差行跳往一屏研判台（TriagePage）的完整路线参数。 */
export function buildInstrumentSpreadTriageQuery(
  symbol: string,
  spread: InstrumentSpreadComparison,
  result?: InstrumentLookupResult | null
): TriageDossierQuery {
  const exactBuy = result
    ? exactSpreadMarket(result, spread.buy_exchange, spread.buy_market_type, spread.buy_raw_symbol, spread.buy_dex)
    : null;
  const exactSell = result
    ? exactSpreadMarket(result, spread.sell_exchange, spread.sell_market_type, spread.sell_raw_symbol, spread.sell_dex)
    : null;
  const fallbackBuy = exactBuy ?? (result && !spread.buy_raw_symbol ? instrumentMarket(result, spread.buy_exchange, spread.buy_market_type) : null);
  const fallbackSell = exactSell ?? (result && !spread.sell_raw_symbol ? instrumentMarket(result, spread.sell_exchange, spread.sell_market_type) : null);
  const pairType = spread.opportunity_type
    ?? directionalOpportunityType(spread.buy_market_type, spread.sell_market_type)
    ?? "SF";
  return {
    symbol,
    pair_type: pairType,
    buy_exchange: spread.buy_exchange,
    buy_market_type: spread.buy_market_type,
    sell_exchange: spread.sell_exchange,
    sell_market_type: spread.sell_market_type,
    buy_raw_symbol: spread.buy_raw_symbol || fallbackBuy?.raw_symbol || undefined,
    sell_raw_symbol: spread.sell_raw_symbol || fallbackSell?.raw_symbol || undefined,
    buy_hl_dex: spread.buy_dex ?? (fallbackBuy ? marketDex(fallbackBuy) : null),
    sell_hl_dex: spread.sell_dex ?? (fallbackSell ? marketDex(fallbackSell) : null),
    strategy_type: "SPREAD_REVERSION"
  };
}

function reverseInstrumentSpread(
  result: InstrumentLookupResult,
  spread: InstrumentSpreadComparison
): InstrumentSpreadComparison | null {
  const buyMarket = exactSpreadMarket(
    result,
    spread.sell_exchange,
    spread.sell_market_type,
    spread.sell_raw_symbol,
    spread.sell_dex
  ) ?? instrumentMarket(result, spread.sell_exchange, spread.sell_market_type);
  const sellMarket = exactSpreadMarket(
    result,
    spread.buy_exchange,
    spread.buy_market_type,
    spread.buy_raw_symbol,
    spread.buy_dex
  ) ?? instrumentMarket(result, spread.buy_exchange, spread.buy_market_type);
  if (!buyMarket || !sellMarket) return null;
  if (buyMarket.asset_id && sellMarket.asset_id && buyMarket.asset_id !== sellMarket.asset_id) return null;
  const buyMid = (buyMarket.bid + buyMarket.ask) / 2;
  const sellMid = (sellMarket.bid + sellMarket.ask) / 2;
  return {
    id: `${buyMarket.exchange}:${buyMarket.market_type}:${marketDex(buyMarket) ?? ""}:${buyMarket.raw_symbol}->${sellMarket.exchange}:${sellMarket.market_type}:${marketDex(sellMarket) ?? ""}:${sellMarket.raw_symbol}`,
    buy_exchange: buyMarket.exchange,
    buy_market_type: buyMarket.market_type,
    buy_raw_symbol: buyMarket.raw_symbol,
    buy_dex: marketDex(buyMarket),
    buy_price_multiplier: buyMarket.symbol_alias_price_multiplier ?? 1,
    buy_contract_size_multiplier: buyMarket.contract_size_multiplier ?? null,
    buy_bid: buyMarket.bid,
    buy_ask: buyMarket.ask,
    buy_volume_24h_usdt: buyMarket.volume_24h_usdt ?? null,
    buy_funding_rate_pct: buyMarket.funding_rate_pct ?? null,
    buy_funding_interval_hours: buyMarket.funding_interval_hours ?? null,
    buy_timestamp: buyMarket.timestamp,
    buy_data_source: buyMarket.data_source ?? null,
    buy_is_estimated: buyMarket.is_estimated ?? false,
    sell_exchange: sellMarket.exchange,
    sell_market_type: sellMarket.market_type,
    sell_raw_symbol: sellMarket.raw_symbol,
    sell_dex: marketDex(sellMarket),
    sell_price_multiplier: sellMarket.symbol_alias_price_multiplier ?? 1,
    sell_contract_size_multiplier: sellMarket.contract_size_multiplier ?? null,
    sell_bid: sellMarket.bid,
    sell_ask: sellMarket.ask,
    sell_volume_24h_usdt: sellMarket.volume_24h_usdt ?? null,
    sell_funding_rate_pct: sellMarket.funding_rate_pct ?? null,
    sell_funding_interval_hours: sellMarket.funding_interval_hours ?? null,
    sell_timestamp: sellMarket.timestamp,
    sell_data_source: sellMarket.data_source ?? null,
    sell_is_estimated: sellMarket.is_estimated ?? false,
    price_difference: sellMarket.bid - buyMarket.ask,
    executable_spread_pct: 2 * (sellMarket.bid - buyMarket.ask) / (buyMarket.ask + sellMarket.bid) * 100,
    close_spread_pct: 2 * (sellMarket.ask - buyMarket.bid) / (buyMarket.bid + sellMarket.ask) * 100,
    mid_spread_pct: 2 * (sellMid - buyMid) / (buyMid + sellMid) * 100,
    opportunity_type: directionalOpportunityType(buyMarket.market_type, sellMarket.market_type),
    reference_only: spread.reference_only,
    validation_reasons: spread.validation_reasons,
    price_scale_anomaly: spread.price_scale_anomaly,
    price_scale_ratio: spread.price_scale_ratio,
    price_scale_reason: spread.price_scale_reason,
    astro_supported: !spread.price_scale_anomaly && !spread.reference_only && !spread.validation_reasons?.length,
    astro_blocker: spread.price_scale_reason || spread.validation_reasons?.join("；") || null
  };
}

function planNumber(plan: AstroPairPlan, field: string, fallback: number): number {
  const value = Number(plan.pair?.[field]);
  return Number.isFinite(value) ? value : fallback;
}

function mid(market: MarketSnapshot | null | undefined): number | null {
  return market ? (market.bid + market.ask) / 2 : null;
}

function displayPrice(market: MarketSnapshot | null | undefined): number | null {
  return mid(market);
}

function spotFutureBasis(row: InstrumentExchangeSnapshot): number | null {
  const spot = displayPrice(row.spot);
  const future = displayPrice(row.future);
  return spot && future ? ((future - spot) / spot) * 100 : null;
}

function fullTime(value: string | null | undefined): string {
  return value ? dayjs.utc(value).utcOffset(8).format("MM-DD HH:mm:ss") : "-";
}

function marketTime(value: string | null | undefined): string {
  return value ? dayjs.utc(value).utcOffset(8).format("YYYY-MM-DD HH:mm:ss") : "-";
}

function ageText(value: string | null | undefined): string {
  if (!value) return "-";
  const seconds = Math.max(0, dayjs().diff(dayjs.utc(value), "second"));
  if (seconds < 60) return `${seconds} 秒前`;
  if (seconds < 3600) return `${Math.floor(seconds / 60)} 分钟前`;
  return fullTime(value);
}

function tone(value: number | null): string {
  if (value === null || Math.abs(value) < 0.000_001) return "neutral";
  return value > 0 ? "positive" : "negative";
}

function tradeActionMeta(action: TradeActionStatus) {
  const config = {
    available: { color: "green", label: "可用", tone: "available" },
    blocked: { color: "red", label: "受限", tone: "blocked" },
    conditional: { color: "gold", label: "未知", tone: "unknown" },
    unknown: { color: "default", label: "未知", tone: "unknown" },
    not_applicable: { color: "default", label: "不适用", tone: "unknown" }
  }[action.state];
  return config;
}

function TradeActionTile({
  action,
  label,
  hint
}: {
  action: TradeActionStatus;
  label: string;
  hint?: string;
}) {
  const config = tradeActionMeta(action);
  const detail = action.reason;
  return (
    <div className={`instrument-trade-action instrument-trade-action-${config.tone}`}>
      <span>{label}</span>
      <Tag color={config.color} title={detail || undefined}>{config.label}</Tag>
      {hint ? <small>{hint}</small> : null}
    </div>
  );
}

function TradeEvidenceTag({ evidence }: { evidence: MarketTradeAvailability["diagnostics"][number] }) {
  const scopeLabel = {
    public_market: "公开市场",
    account: "账户",
    order_error: "真实订单",
    platform_capability: "平台能力",
    none: "其他"
  }[evidence.scope];
  const stateConfig = {
    confirmed: { color: "green", label: "已确认" },
    not_checked: { color: "default", label: "未核验" },
    not_provided: { color: "default", label: "未提供" },
    error: { color: "red", label: "错误" }
  }[evidence.state];
  const detail = evidence.raw_error
    ? `${evidence.message}\n${evidence.raw_error}`
    : evidence.message;
  const label = evidence.scope === "account" && evidence.state === "not_checked"
    ? "账户未接入"
    : `${scopeLabel} ${stateConfig.label}`;
  return (
    <Tag color={stateConfig.color} title={detail || undefined}>{label}</Tag>
  );
}

function TradeMetric({
  label,
  value,
  tone,
  tooltip
}: {
  label: string;
  value: string;
  tone?: "bid" | "ask" | "positive" | "negative";
  tooltip?: string | null;
}) {
  return (
    <span
      className={`instrument-trade-metric${tone ? ` instrument-trade-metric-${tone}` : ""}`}
      title={tooltip ?? undefined}
    >
      <small>{label}</small>
      <strong>{value}</strong>
    </span>
  );
}

function TransferNetworkState({ value }: { value: boolean | null }) {
  const config = value === true
    ? { className: "enabled", label: "开启" }
    : value === false
      ? { className: "paused", label: "暂停" }
      : { className: "unknown", label: "未知" };
  return <span className={`instrument-transfer-state instrument-transfer-state-${config.className}`}>{config.label}</span>;
}

function relevantTradeActions(market: MarketTradeAvailability): TradeActionStatus[] {
  return market.market_type === "spot"
    ? [market.buy_open, market.sell_open]
    : [market.buy_open, market.sell_open, market.buy_reduce_only, market.sell_reduce_only];
}

function tradeMarketHasIssue(market: MarketTradeAvailability): boolean {
  return relevantTradeActions(market).some((action) => action.state !== "available");
}

function tradeMarketHasRestriction(market: MarketTradeAvailability): boolean {
  return relevantTradeActions(market).some((action) => action.state === "blocked");
}

function tradeMarketHasUnknown(market: MarketTradeAvailability): boolean {
  return relevantTradeActions(market).some(
    (action) => action.state === "unknown" || action.state === "conditional" || action.state === "not_applicable"
  );
}

function tradeRestrictionSummary(market: MarketTradeAvailability): string | null {
  if (market.public_restrictions.length) return market.public_restrictions.join("；");
  const issue = relevantTradeActions(market).find((action) => action.state === "blocked"
    || action.state === "conditional" || action.state === "unknown" || action.state === "not_applicable");
  return issue?.reason || (issue ? "交易状态待核实" : null);
}

function TradeActionSummaryMetric({ label, action, historical }: { label: string; action: TradeActionStatus; historical: boolean }) {
  const status = action.state === "available" ? "公开可用"
    : action.state === "conditional" || action.state === "unknown" ? "待核实"
      : tradeActionMeta(action).label;
  return <TradeMetric label={label} value={historical ? `上次${status}` : status}
    tone={historical ? undefined : action.state === "available" ? "positive" : action.state === "blocked" ? "negative" : undefined}
    tooltip={action.reason} />;
}

export function MarketDiagnosticDetails({
  market, quote, source, watch, watchSaving, refreshFailed, onToggleWatch
}: {
  market: MarketTradeAvailability;
  quote: InstrumentMarketCandidate | null;
  source: string;
  watch: TradeAvailabilityWatch | undefined;
  watchSaving: boolean;
  refreshFailed: boolean;
  onToggleWatch: () => void;
}) {
  const issue = tradeMarketHasIssue(market);
  const restriction = tradeMarketHasRestriction(market);
  const unknown = tradeMarketHasUnknown(market);
  const reason = market.public_restrictions.join("；")
    || (issue ? "公开接口未返回足够信息" : "未发现公开市场限制");
  const freshness = diagnosticFreshness(market, quote);
  const dex = marketDex(market);
  return (
    <details className="instrument-market-diagnostics" role="cell">
      <summary>
        <span className="instrument-market-diagnostic-title">
          市场诊断 · {exchangeLabels[market.exchange] ?? market.exchange} · {marketTypeLabel(market.market_type)} · {dex ? `DEX ${dex} · ` : ""}{market.raw_symbol}
        </span>
        <span className="instrument-market-diagnostic-age">{ageText(market.observed_at)}</span>
        {refreshFailed ? <Tag color="orange">{freshness ? `诊断未更新 · ${freshness}` : "诊断未更新"}</Tag>
          : freshness ? <Tag color="orange">{freshness}</Tag> : <Tag color="green">诊断新鲜</Tag>}
        {restriction ? <Tag color="red">交易受限</Tag> : unknown ? <Tag color="gold">交易待核实</Tag> : null}
      </summary>
      <div className="instrument-market-diagnostic-meta">
        <span>诊断来源：{source} · 公开状态来源：{market.public_status_source}</span>
        <span>诊断时间：{marketTime(market.observed_at)} · 行情快照：{marketTime(market.market_data_updated_at)} · 盘口：{marketTime(market.orderbook_updated_at)}</span>
        {quote ? <span>与上方行情时间分别记录，不视为同步报价（行情：{marketTime(quote.upstream_timestamp ?? quote.timestamp)}）</span> : null}
      </div>
      <div className="instrument-market-diagnostic-content">
        <div className="instrument-market-data-group">
          <span className="instrument-market-data-group-name">盘口与流动性</span>
          <TradeMetric label="盘口实际买一 Bid" value={price(market.best_bid)} tone="bid" />
          <TradeMetric label="盘口实际卖一 Ask" value={price(market.best_ask)} tone="ask" />
          <TradeMetric label="0.1% 买深度" value={compactUsdt(market.bid_depth_01pct_usdt)} />
          <TradeMetric label="0.1% 卖深度" value={compactUsdt(market.ask_depth_01pct_usdt)} />
          <TradeMetric label="1% 买深度" value={compactUsdt(market.bid_depth_1pct_usdt)} />
          <TradeMetric label="1% 卖深度" value={compactUsdt(market.ask_depth_1pct_usdt)} />
          <TradeMetric label="诊断 24h 成交额" value={compactUsdt(market.volume_24h_usdt)} />
        </div>
        <div className="instrument-market-data-group">
          <span className="instrument-market-data-group-name">交易限制</span>
          <Tag color={restriction ? "red" : unknown ? "gold" : "green"} title={market.public_status_source || undefined}>公开 {market.public_status_code}</Tag>
          <span>{reason}</span>
          <div>
            {market.diagnostics.filter((evidence) => evidence.scope !== "public_market" && ["confirmed", "error"].includes(evidence.state))
              .map((evidence) => <TradeEvidenceTag key={evidence.scope + ":" + evidence.reason_code} evidence={evidence} />)}
          </div>
          <div className={market.market_type === "spot" ? "instrument-trade-action-grid-spot" : "instrument-trade-action-grid"}>
            <TradeActionTile action={market.buy_open} label={market.market_type === "spot" ? "买入" : "开多"} />
            <TradeActionTile action={market.sell_open} label={market.market_type === "spot" ? "卖出" : "开空"} />
            {market.market_type === "future" ? <>
              <TradeActionTile action={market.buy_reduce_only} label="平空" hint="Reduce Only Buy" />
              <TradeActionTile action={market.sell_reduce_only} label="平多" hint="Reduce Only Sell" />
            </> : null}
          </div>
          {market.buy_limit_price != null ? (
            <TradeMetric
              label="买入限价上限 (buyLmt)"
              value={price(market.buy_limit_price) + (market.buy_limit_headroom_pct != null ? `（余量 ${signedPct(market.buy_limit_headroom_pct, 2)}）` : "")}
              tone={market.buy_limit_headroom_pct != null && market.buy_limit_headroom_pct <= 0.5 ? "negative" : undefined}
              tooltip={market.price_limit_source ?? undefined}
            />
          ) : null}
          {market.sell_limit_price != null ? (
            <>
              <TradeMetric
                label="卖出限价下限 (sellLmt)"
                value={price(market.sell_limit_price) + (market.sell_limit_headroom_pct != null ? `（余量 ${signedPct(market.sell_limit_headroom_pct, 2)}）` : "")}
                tone={market.sell_limit_headroom_pct != null && market.sell_limit_headroom_pct <= 0.5 ? "negative" : undefined}
                tooltip={market.price_limit_source ?? undefined}
              />
              {market.blocked_bid_levels_count != null && market.blocked_bid_levels_count > 0 ? (
                <Tag color="red" data-testid="instrument-compliant-sell-depth-tag" style={{ marginInlineEnd: 0 }}>
                  合规买量 {compactUsdt(market.compliant_sell_depth_usdt ?? 0)}（{market.blocked_bid_levels_count} 档不可成交）
                </Tag>
              ) : null}
            </>
          ) : null}
          {market.open_interest_ratio_pct != null ? (
            <TradeMetric
              label="平台 OI 上限占比"
              value={`${market.open_interest_ratio_pct.toFixed(1)}%`}
              tone={market.open_interest_ratio_pct >= 98 ? "negative" : undefined}
            />
          ) : null}
          {issue || watch ? <Button
            size="small" type={watch ? "default" : "primary"}
            icon={watch ? <CloseOutlined /> : <BellOutlined />}
            aria-label={"市场 " + (exchangeLabels[market.exchange] ?? market.exchange) + " " + market.market_type + " " + (market.dex ? market.dex + " " : "") + market.raw_symbol + " " + (watch ? "取消恢复通知" : "订阅恢复通知")}
            loading={watchSaving} onClick={onToggleWatch}
          >{watch ? "已订阅" : "订阅恢复"}</Button> : null}
        </div>
        <div className="instrument-market-data-group">
          <span className="instrument-market-data-group-name">资金与费用（诊断口径）</span>
          <TradeMetric label="资金费率 / 周期" value={market.market_type === "future" ? signedPct(market.funding_rate_pct, 6) + " / " + (market.funding_interval_hours ? market.funding_interval_hours + "h" : "未返回") : "-"} />
          <TradeMetric label="预估资金费率" value={market.market_type === "future" ? signedPct(market.funding_next_rate_pct, 6) : "-"} />
          <TradeMetric label="Maker / Taker" value={(market.maker_fee_pct === null ? "未返回" : signedPct(market.maker_fee_pct, 4)) + " / " + (market.taker_fee_pct === null ? "未返回" : signedPct(market.taker_fee_pct, 4))} />
          <TradeMetric label="手续费计入情况" value={market.fees_included ? "已计入" : "未计入"} tooltip={market.fee_note} />
          <span>{market.fee_note}</span>
        </div>
        <div className="instrument-market-data-group">
          <span className="instrument-market-data-group-name">合约规格与数据质量</span>
          <TradeMetric label="诊断价格倍率" value={market.market_multiplier + "x"} />
          <TradeMetric label="诊断数量乘数" value={String(market.contract_size_multiplier)} />
          <TradeMetric label="盘口来源" value={market.orderbook_source} tooltip={market.orderbook_source} />
          <TradeMetric label="盘口更新时间" value={ageText(market.orderbook_updated_at)} tooltip={marketTime(market.orderbook_updated_at)} />
          <TradeMetric label="诊断行情更新时间" value={ageText(market.market_data_updated_at)} tooltip={marketTime(market.market_data_updated_at)} />
          <TradeMetric label="诊断更新时间" value={ageText(market.observed_at)} tooltip={marketTime(market.observed_at)} />
        </div>
      </div>
    </details>
  );
}

function InstrumentMarketRow({
  quote, diagnostic, compact, statistics, statisticsLoading, statisticsError,
  diagnosticsLoading, currentTradeStatus, currentTradeStatusError, watch, watchSaving, onToggleWatch
}: {
  quote: InstrumentMarketCandidate | null;
  diagnostic: MarketTradeAvailability | null;
  compact: boolean;
  statistics: InstrumentStatisticsResult | null | undefined;
  statisticsLoading: boolean | undefined;
  statisticsError: string;
  diagnosticsLoading: boolean;
  currentTradeStatus: TradeAvailabilityResult | null;
  currentTradeStatusError: string;
  watch: TradeAvailabilityWatch | undefined;
  watchSaving: boolean;
  onToggleWatch: () => void;
}) {
  const [expanded, setExpanded] = useState(false);
  const detailsId = useId();
  const market = quote ?? diagnostic!;
  const dex = quote ? marketDex(quote) : diagnostic?.dex;
  const diagnosticStaleness = diagnostic ? diagnosticFreshness(diagnostic, quote) : null;
  const diagnosticNotice = !diagnostic
    ? diagnosticsLoading && !currentTradeStatus ? "诊断加载中" : currentTradeStatusError ? "诊断请求失败" : "无可靠关联的市场诊断"
    : null;
  const diagnosticWarning = diagnostic ? currentTradeStatusError ? "诊断未更新" : diagnosticStaleness : null;
  const restrictionSummary = diagnostic ? tradeRestrictionSummary(diagnostic) : null;
  const hasRestriction = Boolean(diagnostic && (tradeMarketHasRestriction(diagnostic) || diagnostic.public_restrictions.length));
  const hasUnknown = Boolean(diagnostic && tradeMarketHasUnknown(diagnostic));
  const priceChanges = quote?.market_id ? statistics?.markets?.[quote.market_id] : null;
  const originalCurrency = quote?.original_quote_currency || quote?.quote || "USDT";
  const fxValid = Boolean(quote?.quote_conversion_source && quote.quote_conversion_valid_until
    && Date.parse(quote.quote_conversion_valid_until) > Date.now());
  const referenceQuote = quote?.quote_kind === "reference" || (originalCurrency !== "USDT" && !fxValid);
  const changeTooltip = priceChanges?.error ?? (statisticsError || `按该原始市场最近已完成的1分钟收盘价，相对1小时 / 24小时前同一分钟收盘价计算涨跌幅；不是高低振幅。统计截至 ${fullTime(priceChanges?.observed_at)}`);
  const restrictionTag = (
    <Tag color={diagnosticWarning ? "orange" : hasRestriction ? "red" : hasUnknown ? "gold" : "green"}>
      {diagnosticWarning ?? (hasRestriction ? "有限制" : hasUnknown ? "待核实" : "公开未发现限制")}
    </Tag>
  );
  const aliasBadge = formatAliasOriginalBadge(quote?.symbol_alias_original_symbol, quote?.symbol);
  const fullContent = (
    <>
      <div className="instrument-market-data-identity" role="cell">
        <strong>{exchangeLabels[market.exchange] ?? market.exchange}</strong>
        <span>{marketTypeLabel(market.market_type)} · {dex ? "DEX " + dex + " · " : ""}{market.raw_symbol}</span>
        <span>规范标的 {market.symbol}{aliasBadge ? <> <Tag className="instrument-alias-badge">{aliasBadge}</Tag></> : null}</span>
        {quote?.identity_status ? <span><Tag color={quote.identity_status === "verified" ? "green" : "orange"}>{quote.asset_name ?? "身份待核验"}</Tag>{quote.quote_kind === "reference" ? <Tag>参考报价</Tag> : null}</span> : null}
        {quote && originalCurrency !== "USDT" ? <span>原报价 {originalCurrency} · {fxValid ? "买卖价已折算 USDT" : quote.quote_conversion_source ? "换算已过期" : "未核验换算"}</span> : null}
        {quote?.data_status === "stale" ? <Tag color="red">行情已过期</Tag>
          : !quote ? <Tag color="orange">仅诊断，未可靠关联行情</Tag> : null}
        {diagnostic && (currentTradeStatusError || diagnosticStaleness) ?
          <Tag color="orange">{currentTradeStatusError
            ? `诊断未更新${diagnosticStaleness ? ` · ${diagnosticStaleness}` : ""}`
            : diagnosticStaleness}</Tag> : null}
      </div>
      <div className="instrument-market-data-group" role="cell">
        <span className="instrument-market-data-group-name">{referenceQuote ? "参考价格（不可成交）" : "行情可成交价格"}</span>
        <TradeMetric label="买一 Bid" value={price(quote?.bid)} tone="bid" />
        <TradeMetric label="卖一 Ask" value={price(quote?.ask)} tone="ask" />
        <TradeMetric label={originalCurrency === "USDT" ? "标记 / 指数" : `标记 / 指数（${originalCurrency}）`} value={quote ? price(quote.mark_price) + " / " + price(quote.index_price) : "-"} />
        <TradeMetric label="1h 涨跌幅" value={priceChanges?.change_1h_pct == null && statisticsLoading ? "加载中" : signedPct(priceChanges?.change_1h_pct)}
          tone={priceChanges?.change_1h_pct == null ? undefined : priceChanges.change_1h_pct >= 0 ? "positive" : "negative"} tooltip={changeTooltip} />
        <TradeMetric label="24h 涨跌幅" value={priceChanges?.change_24h_pct == null && statisticsLoading ? "加载中" : signedPct(priceChanges?.change_24h_pct)}
          tone={priceChanges?.change_24h_pct == null ? undefined : priceChanges.change_24h_pct >= 0 ? "positive" : "negative"} tooltip={changeTooltip} />
      </div>
      <div className="instrument-market-data-group" role="cell">
        <span className="instrument-market-data-group-name">行情成交额</span>
        <TradeMetric label="24h 成交额" value={compactUsdt(quote?.volume_24h_usdt)} />
        <TradeMetric label="买一数量" value={quote?.bid_size == null ? "-" : String(quote.bid_size)} />
        <TradeMetric label="卖一数量" value={quote?.ask_size == null ? "-" : String(quote.ask_size)} />
      </div>
      <div className="instrument-market-data-group" role="cell">
        <span className="instrument-market-data-group-name">行情资金费率</span>
        <TradeMetric label="当前 / 周期" value={!quote ? "-" : quote.market_type === "spot" ? "现货" : signedPct(quote.funding_rate_pct, 6) + " / " + (quote.funding_interval_hours ? quote.funding_interval_hours + "h" : "-")} />
        <TradeMetric label="下期预估" value={quote?.market_type === "future" ? signedPct(quote.funding_next_rate_pct, 6) : "-"} />
        <TradeMetric label="下次结算" value={quote?.market_type === "future" ? fullTime(quote.funding_next_time) : "-"} />
      </div>
      <div className="instrument-market-data-group" role="cell">
        <span className="instrument-market-data-group-name">盘口深度</span>
        {diagnostic ? <>
          {diagnosticWarning ? <Tag color="orange" className="instrument-market-data-warning">{diagnosticWarning}</Tag> : null}
          <TradeMetric label="0.1% 买" value={compactUsdt(diagnostic.bid_depth_01pct_usdt)} />
          <TradeMetric label="0.1% 卖" value={compactUsdt(diagnostic.ask_depth_01pct_usdt)} />
          <TradeMetric label="1% 买" value={compactUsdt(diagnostic.bid_depth_1pct_usdt)} />
          <TradeMetric label="1% 卖" value={compactUsdt(diagnostic.ask_depth_1pct_usdt)} />
        </> : <span className="instrument-market-data-unavailable">{diagnosticNotice}</span>}
      </div>
      <div className="instrument-market-data-group" role="cell">
        <span className="instrument-market-data-group-name">交易限制</span>
        {diagnostic ? <>
          <div className="instrument-market-data-restriction-summary">
            {restrictionTag}
            {restrictionSummary ? <span>{restrictionSummary}</span> : null}
          </div>
          <TradeActionSummaryMetric label={market.market_type === "spot" ? "买入" : "开多"} action={diagnostic.buy_open} historical={Boolean(diagnosticWarning)} />
          <TradeActionSummaryMetric label={market.market_type === "spot" ? "卖出" : "开空"} action={diagnostic.sell_open} historical={Boolean(diagnosticWarning)} />
          {market.market_type === "future" ? <>
            <TradeActionSummaryMetric label="平空" action={diagnostic.buy_reduce_only} historical={Boolean(diagnosticWarning)} />
            <TradeActionSummaryMetric label="平多" action={diagnostic.sell_reduce_only} historical={Boolean(diagnosticWarning)} />
          </> : null}
        </> : <span className="instrument-market-data-unavailable">{diagnosticNotice}</span>}
      </div>
      {diagnostic ? <MarketDiagnosticDetails market={diagnostic} quote={quote} source={currentTradeStatus?.source ?? "公开诊断接口"}
        watch={watch} watchSaving={watchSaving}
        refreshFailed={Boolean(currentTradeStatusError)}
        onToggleWatch={onToggleWatch} />
        : <div className="instrument-market-diagnostic-missing" role="cell">{diagnosticsLoading && !currentTradeStatus ? "诊断加载中" : currentTradeStatusError ? "诊断请求失败，未混用其他市场数据" : "无可靠关联的市场诊断"}</div>}
    </>
  );
  const rowClassName = "instrument-market-data-row" + (quote?.data_status === "stale" ? " instrument-market-data-row-stale" : "");
  if (!compact) return <article className={rowClassName} role="row">{fullContent}</article>;

  return (
    <article className={rowClassName + " instrument-market-compact-row"} role="row"
      onClick={(event) => {
        const target = event.target as HTMLElement;
        if (target.closest(".instrument-market-compact-cell") && !target.closest("button")) setExpanded((value) => !value);
      }}>
      <div className="instrument-market-compact-cell instrument-market-compact-identity" role="cell">
        <Button type="text" size="small" icon={expanded ? <DownOutlined /> : <RightOutlined />}
          aria-label={`${expanded ? "收起" : "展开"}市场 ${exchangeLabels[market.exchange] ?? market.exchange} ${marketTypeLabel(market.market_type)} ${dex ? `DEX ${dex} ` : ""}${market.raw_symbol}`}
          aria-expanded={expanded} aria-controls={expanded ? detailsId : undefined}
          onClick={() => setExpanded((value) => !value)}>
          <strong>{exchangeLabels[market.exchange] ?? market.exchange}</strong>
        </Button>
        <MarketTypeTag value={market.market_type} />
        <span title={market.raw_symbol}>{dex ? `DEX ${dex} · ` : ""}{market.raw_symbol}</span>
        {aliasBadge ? <Tag className="instrument-alias-badge">{aliasBadge}</Tag> : null}
        {quote?.identity_status && quote.identity_status !== "verified" ? <Tag color="orange">身份待核验</Tag> : null}
        {quote?.data_status === "stale" ? <Tag color="red">行情已过期</Tag>
          : !quote ? <Tag color="orange">仅诊断，未可靠关联行情</Tag> : null}
        {referenceQuote ? <Tag>参考价格（不可成交）</Tag> : null}
        {quote && originalCurrency !== "USDT" ? <span>原报价 {originalCurrency} · {fxValid ? "买卖价已折算 USDT" : quote.quote_conversion_source ? "换算已过期" : "未核验换算"}</span> : null}
      </div>
      <div className="instrument-market-compact-cell" role="cell">
        <span className="instrument-rate-positive">{price(quote?.bid)}</span><span> / </span><span className="instrument-rate-negative">{price(quote?.ask)}</span>
      </div>
      <div className="instrument-market-compact-cell" role="cell">{compactUsdt(quote?.volume_24h_usdt)}</div>
      <div className="instrument-market-compact-cell" role="cell">
        {!quote ? "-" : quote.market_type === "spot" ? "现货" : signedPct(quote.funding_rate_pct, 6) + " / " + (quote.funding_interval_hours ? quote.funding_interval_hours + "h" : "-")}
      </div>
      <div className="instrument-market-compact-cell" role="cell">
        {diagnostic ? (
          <span title={diagnosticWarning ?? "独立诊断的 0.1% 买 / 卖深度"}>
            {diagnosticWarning ? <Tag color="orange">{diagnosticWarning}</Tag> : null}
            {compactUsdt(diagnostic.bid_depth_01pct_usdt)} / {compactUsdt(diagnostic.ask_depth_01pct_usdt)}
          </span>
        ) : <span className="instrument-market-data-unavailable">{diagnosticNotice}</span>}
      </div>
      <div className="instrument-market-compact-cell" role="cell">
        {diagnostic ? (
          <span title={restrictionSummary ?? undefined}>{restrictionTag}</span>
        ) : <span className="instrument-market-data-unavailable">{diagnosticNotice}</span>}
      </div>
      {expanded ? <div className="instrument-market-expanded" role="cell" id={detailsId}>
        <div role="table" aria-label={`${market.raw_symbol} 完整市场信息`}>
          <div className="instrument-market-data-row" role="row">{fullContent}</div>
        </div>
      </div> : null}
    </article>
  );
}

function weightPct(value: number | null): string {
  return value === null ? "未返回" : `${(value * 100).toFixed(2)}%`;
}

const GLOBAL_MUTE_QUICK_VENUES = [
  "binance",
  "okx",
  "bybit",
  "bitget",
  "gate",
  "hyperliquid",
  "hyperliquid:xyz",
  "hyperliquid:io",
  "lighter",
  "aster"
] as const;

function outlierMarketIdSet(result: InstrumentLookupResult | null): Set<string> {
  return new Set((result?.outlier_markets ?? []).map((item) => item.market_id));
}

function marketMatchesOutlier(
  market: MarketSnapshot | null | undefined,
  result: InstrumentLookupResult | null
): boolean {
  if (!market || !result?.outlier_markets?.length) return false;
  const dex = marketDex(market);
  return result.outlier_markets.some(
    (o) =>
      o.exchange.toLowerCase() === market.exchange.toLowerCase()
      && o.market_type === market.market_type
      && o.raw_symbol === market.raw_symbol
      && (o.dex ?? null) === (dex ?? null)
  );
}

function resultPriceRange(result: InstrumentLookupResult | null): { min: number; max: number } | null {
  if (!result) return null;
  if (result.price_scale_conflict && (!result.outlier_markets || result.outlier_markets.length === 0)) {
    return null;
  }
  if (
    typeof result.clean_price_min === "number"
    && Number.isFinite(result.clean_price_min)
    && typeof result.clean_price_max === "number"
    && Number.isFinite(result.clean_price_max)
  ) {
    return { min: result.clean_price_min, max: result.clean_price_max };
  }
  const outlierIds = outlierMarketIdSet(result);
  const values = exactMarkets(result)
    .filter((market) => !(market.market_id && outlierIds.has(market.market_id)))
    .map((market) => displayPrice(market))
    .filter((value): value is number => value !== null && Number.isFinite(value));
  return values.length ? { min: Math.min(...values), max: Math.max(...values) } : null;
}

function maxBasis(result: InstrumentLookupResult | null): { exchange: string; value: number } | null {
  if (!result) return null;
  if (result.price_scale_conflict && (!result.outlier_markets || result.outlier_markets.length === 0)) {
    return null;
  }
  return result.exchanges.reduce<{ exchange: string; value: number } | null>((best, item) => {
    if (marketMatchesOutlier(item.spot, result) || marketMatchesOutlier(item.future, result)) {
      return best;
    }
    const value = spotFutureBasis(item);
    if (value === null || (best && Math.abs(best.value) >= Math.abs(value))) return best;
    return { exchange: item.exchange, value };
  }, null);
}

function trendPriceSeries(result: SymbolSpreadQueryResult | null): PriceSeries[] {
  const first = result?.series[0];
  if (!result || !first) return [];
  const base: PriceSeries = {
    exchange: result.base_exchange,
    points: first.points.map((point) => ({ bucketAt: point.bucket_at, price: point.base_close }))
  };
  const compared = result.series.map((series) => ({
    exchange: series.exchange,
    points: series.points.map((point) => ({ bucketAt: point.bucket_at, price: point.exchange_close }))
  }));
  return [base, ...compared];
}

function nearestPoint(series: PriceSeries, targetMs: number) {
  return series.points.reduce<(typeof series.points)[number] | null>((best, point) => {
    if (!best) return point;
    return Math.abs(dayjs.utc(point.bucketAt).valueOf() - targetMs) < Math.abs(dayjs.utc(best.bucketAt).valueOf() - targetMs)
      ? point
      : best;
  }, null);
}

const CHART_WIDTH = 1120;
const CHART_HEIGHT = 320;
const CHART_PADDING = { left: 78, right: 24, top: 22, bottom: 42 } as const;
const CHART_INNER_WIDTH = CHART_WIDTH - CHART_PADDING.left - CHART_PADDING.right;
const CHART_INNER_HEIGHT = CHART_HEIGHT - CHART_PADDING.top - CHART_PADDING.bottom;
const CHART_Y_TICKS = [0, 0.25, 0.5, 0.75, 1] as const;
const CHART_X_TICKS = [0, 0.2, 0.4, 0.6, 0.8, 1] as const;

const InstrumentPriceChart = memo(function InstrumentPriceChart({ result }: { result: SymbolSpreadQueryResult | null }) {
  const [hoverRatio, setHoverRatio] = useState<number | null>(null);
  const wrapperRef = useRef<HTMLDivElement>(null);
  const series = useMemo(() => trendPriceSeries(result), [result]);
  const showDateInAxis = Boolean(result && result.hours > 24);

  const chartData = useMemo(() => {
    if (!series.length) return null;
    let startMs = Infinity;
    let endMs = -Infinity;
    let rawMin = Infinity;
    let rawMax = -Infinity;
    const parsedSeries = series.map((item) => {
      const pts = item.points.map((pt) => {
        const ms = dayjs.utc(pt.bucketAt).valueOf();
        if (ms < startMs) startMs = ms;
        if (ms > endMs) endMs = ms;
        if (pt.price < rawMin) rawMin = pt.price;
        if (pt.price > rawMax) rawMax = pt.price;
        return { bucketAt: pt.bucketAt, price: pt.price, ms };
      });
      return { exchange: item.exchange, points: pts };
    });
    const pricePadding = Math.max((rawMax - rawMin) * 0.08, rawMax * 0.0001, Number.EPSILON);
    const minPrice = rawMin - pricePadding;
    const maxPrice = rawMax + pricePadding;
    const xAtMs = (timestamp: number) =>
      CHART_PADDING.left +
      (startMs === endMs ? CHART_INNER_WIDTH / 2 : ((timestamp - startMs) / (endMs - startMs)) * CHART_INNER_WIDTH);
    const yAt = (val: number) =>
      CHART_PADDING.top + ((maxPrice - val) / (maxPrice - minPrice)) * CHART_INNER_HEIGHT;

    const paths = parsedSeries.map((item, idx) => ({
      exchange: item.exchange,
      color: seriesColors[idx % seriesColors.length],
      d: item.points
        .map((pt, ptIdx) => `${ptIdx ? "L" : "M"}${xAtMs(pt.ms).toFixed(2)},${yAt(pt.price).toFixed(2)}`)
        .join(" ")
    }));
    return { startMs, endMs, minPrice, maxPrice, paths };
  }, [series]);

  // 静态网格、坐标轴、多所折线与图例通过 ReactElement 引用固化，60fps hoverRatio 变更仅重绘十字线与浮层
  const staticSvgLayers = useMemo(() => {
    if (!chartData) return null;
    const { startMs, endMs, minPrice, maxPrice, paths } = chartData;
    return (
      <>
        <rect
          className="instrument-chart-plot"
          x={CHART_PADDING.left}
          y={CHART_PADDING.top}
          width={CHART_INNER_WIDTH}
          height={CHART_INNER_HEIGHT}
        />
        {CHART_Y_TICKS.map((tick) => {
          const y = CHART_PADDING.top + CHART_INNER_HEIGHT * tick;
          const value = maxPrice - (maxPrice - minPrice) * tick;
          return (
            <g key={`y-${tick}`}>
              <line
                className="instrument-chart-grid"
                x1={CHART_PADDING.left}
                y1={y}
                x2={CHART_PADDING.left + CHART_INNER_WIDTH}
                y2={y}
              />
              <text className="instrument-chart-label" x={CHART_PADDING.left - 10} y={y + 4} textAnchor="end">
                {price(value)}
              </text>
            </g>
          );
        })}
        {CHART_X_TICKS.map((tick) => {
          const timestamp = startMs + (endMs - startMs) * tick;
          const x = CHART_PADDING.left + CHART_INNER_WIDTH * tick;
          return (
            <g key={`x-${tick}`}>
              <line
                className="instrument-chart-grid"
                x1={x}
                y1={CHART_PADDING.top}
                x2={x}
                y2={CHART_PADDING.top + CHART_INNER_HEIGHT}
              />
              <text
                className="instrument-chart-label"
                x={x}
                y={CHART_HEIGHT - 14}
                textAnchor={tick === 0 ? "start" : tick === 1 ? "end" : "middle"}
              >
                {dayjs.utc(timestamp).utcOffset(8).format(showDateInAxis ? "MM-DD HH:mm" : "HH:mm")}
              </text>
            </g>
          );
        })}
        {paths.map((p) => (
          <path key={p.exchange} className="instrument-chart-line" stroke={p.color} d={p.d} />
        ))}
      </>
    );
  }, [chartData, showDateInAxis]);

  const staticLegend = useMemo(
    () => (
      <div className="instrument-chart-legend">
        {series.map((item, index) => (
          <span key={item.exchange}>
            <i style={{ backgroundColor: seriesColors[index % seriesColors.length] }} />
            {exchangeLabels[item.exchange] ?? item.exchange}
          </span>
        ))}
      </div>
    ),
    [series]
  );

  if (!chartData) {
    return <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description="暂无可对齐的价格走势" />;
  }

  const hoverMs = hoverRatio === null ? null : chartData.startMs + (chartData.endMs - chartData.startMs) * hoverRatio;
  const hovered = hoverMs === null
    ? []
    : series.map((item) => ({ exchange: item.exchange, point: nearestPoint(item, hoverMs) })).filter((item) => item.point);

  return (
    <div
      className="instrument-chart-wrap"
      ref={wrapperRef}
      onMouseMove={(event) => {
        const bounds = wrapperRef.current?.getBoundingClientRect();
        if (!bounds) return;
        const leftRatio = CHART_PADDING.left / CHART_WIDTH;
        const rightRatio = (CHART_WIDTH - CHART_PADDING.right) / CHART_WIDTH;
        const position = (event.clientX - bounds.left) / bounds.width;
        setHoverRatio(Math.max(0, Math.min(1, (position - leftRatio) / (rightRatio - leftRatio))));
      }}
      onMouseLeave={() => setHoverRatio(null)}
    >
      <svg
        className="instrument-price-chart"
        role="img"
        aria-label="多交易所价格走势"
        viewBox={`0 0 ${CHART_WIDTH} ${CHART_HEIGHT}`}
      >
        {staticSvgLayers}
        {hoverRatio !== null ? (
          <line
            className="instrument-chart-crosshair"
            x1={CHART_PADDING.left + CHART_INNER_WIDTH * hoverRatio}
            x2={CHART_PADDING.left + CHART_INNER_WIDTH * hoverRatio}
            y1={CHART_PADDING.top}
            y2={CHART_PADDING.top + CHART_INNER_HEIGHT}
          />
        ) : null}
      </svg>
      {staticLegend}
      {hoverRatio !== null && hovered.length ? (
        <div className="instrument-chart-tooltip" style={{ left: `${Math.min(82, Math.max(12, hoverRatio * 100))}%` }}>
          <strong>{fullTime(hovered[0].point?.bucketAt)}</strong>
          {hovered.map((item) => <span key={item.exchange}>{exchangeLabels[item.exchange] ?? item.exchange} {price(item.point?.price)}</span>)}
        </div>
      ) : null}
    </div>
  );
});

function latestSpreadPoint(points: SymbolSpreadPoint[]): SymbolSpreadPoint | null {
  return points[points.length - 1] ?? null;
}

export function InstrumentLookupPage() {
  const [astroSizingForm] = Form.useForm<AstroSizingFormValues>();
  const [cardTarget, setCardTarget] = useState<CardTarget>("astro");
  const [arbStatus, setArbStatus] = useState<ArbMvpStatus | null>(null);
  const astroSizingRef = useRef<Partial<Pick<AstroSizingFormValues, "max_trade_usdt" | "leverage" | "min_notional" | "max_notional">>>({});
  const arbSizingRef = useRef<Partial<Pick<AstroSizingFormValues, "max_trade_usdt" | "leverage" | "min_notional" | "max_notional">>>({});
  const [readyPreviewTarget, setReadyPreviewTarget] = useState<CardTarget | null>(null);

  const startingSymbol = useMemo(initialSymbol, []);
  const [query, setQuery] = useState(startingSymbol);
  const [activeSymbol, setActiveSymbol] = useState("");
  const [savedSymbols, setSavedSymbols] = useState(readSavedSymbols);
  const [result, setResult] = useState<InstrumentLookupResult | null>(null);
  const [selectedAsset, setSelectedAsset] = useState("");
  const assetSelectionRef = useRef<{ symbol: string; assetId?: string }>({ symbol: "" });
  const [statisticsState, setStatisticsState] = useState<{
    symbol: string;
    loading: boolean;
    value: InstrumentStatisticsResult | null;
    error: string;
  } | null>(null);
  const [marketCapState, setMarketCapState] = useState<{
    base: string;
    loading: boolean;
    value: InstrumentMarketCapResult | null;
  } | null>(null);
  const [tradeStatus, setTradeStatus] = useState<TradeAvailabilityResult | null>(null);
  const [tradeWatches, setTradeWatches] = useState<TradeAvailabilityWatch[]>([]);
  const [tradeStatusError, setTradeStatusError] = useState<{ symbol: string; message: string } | null>(null);
  const [diagnosticsLoading, setDiagnosticsLoading] = useState(false);
  const [tradeWatchSaving, setTradeWatchSaving] = useState("");
  const [tradeAvailabilityFilter, setTradeAvailabilityFilter] = useState<"all" | "blocked" | "unknown">("all");
  const [tradeOnlyIssues, setTradeOnlyIssues] = useState(false);
  const [tradeMarketTypeFilter, setTradeMarketTypeFilter] = useState<"all" | MarketType>("all");
  const [loading, setLoading] = useState(false);
  const [switchingInstrument, setSwitchingInstrument] = useState(false);
  const [refreshing, setRefreshing] = useState(false);
  const [watchSaving, setWatchSaving] = useState(false);
  const [error, setError] = useState("");
  const [autoRefresh, setAutoRefresh] = useState(true);
  const [trendOpen, setTrendOpen] = useState(false);
  const [marketDensity, setMarketDensity] = useState<MarketDensity>(() => readLayoutPreference("instrument-market-density") === "full" ? "full" : "compact");
  const [transferOpen, setTransferOpen] = useState(() => readLayoutPreference("instrument-transfer-open") === "true");
  const [indexOpen, setIndexOpen] = useState(() => readLayoutPreference("instrument-index-open") === "true");
  const [trendType, setTrendType] = useState<MarketType>("future");
  const [trendHours, setTrendHours] = useState(24);
  const [trendCache, setTrendCache] = useState<Record<string, TrendState>>({});
  const [hiddenSpreadTypes, setHiddenSpreadTypes] = useState<SpreadTypeFilter[]>(readHiddenSpreadTypesPreference);
  const [spreadExchangeSearch, setSpreadExchangeSearch] = useState("");
  const [spreadSort, setSpreadSort] = useState<SpreadSort>({ key: "executable_spread_pct", order: "descend" });
  const [spreadOrderLock, setSpreadOrderLock] = useState<SpreadOrderLock | null>(null);
  const [selectedCompareKeys, setSelectedCompareKeys] = useState<string[]>([]);
  const [triageMutes, setTriageMutes] = useState<TriageMuteItem[]>([]);
  const [defaultExcludedExchanges, setDefaultExcludedExchanges] = useState<string[]>([]);
  const [showMutedSpreads, setShowMutedSpreads] = useState(false);
  const [tempHiddenVenues, setTempHiddenVenues] = useState<string[]>([]);
  const [openVenuePillKey, setOpenVenuePillKey] = useState<string | null>(null);
  const [restoreMenuOpen, setRestoreMenuOpen] = useState(false);
  const [globalMuteDrawerOpen, setGlobalMuteDrawerOpen] = useState(false);
  const [showScaleAnomalies, setShowScaleAnomalies] = useState(false);
  const [muteBusyKey, setMuteBusyKey] = useState("");
  const [openMuteMenuRowId, setOpenMuteMenuRowId] = useState<string | null>(null);
  const [astroSymbol, setAstroSymbol] = useState("");
  const [astroSpread, setAstroSpread] = useState<InstrumentSpreadComparison | null>(null);
  const [astroReversed, setAstroReversed] = useState(false);
  const [astroPlan, setAstroPlan] = useState<AstroPairPlan | null>(null);
  const [futuresPreviewSelection, setFuturesPreviewSelection] = useState<FuturesPreviewSelection | null>(null);
  const selectedCardVariant: AstroCardVariant = Form.useWatch("card_variant", astroSizingForm)
    ?? astroPlan?.card_variant ?? "both";
  const [astroPreviewLoading, setAstroPreviewLoading] = useState(false);
  const [astroPreviewError, setAstroPreviewError] = useState("");
  const [astroSubmitLoading, setAstroSubmitLoading] = useState(false);
  const submission = useAstroSubmitResult();
  const { setResult: setAstroSubmitResult } = submission;
  const [astroSubmitError, setAstroSubmitError] = useState("");
  const [qcStateByKey, setQcStateByKey] = useState<Record<string, "creating" | "created" | "unknown">>({});
  const qcTimersRef = useRef<Map<string, ReturnType<typeof setTimeout>>>(new Map());
  const routeLockVersion = useSyncExternalStore(
    subscribeRouteLocks,
    getRouteLockVersion,
    getRouteLockVersion
  );
  const [qcDrawer, setQcDrawer] = useState<{
    open: boolean;
    dossier: TriageDossierResponse | null;
    initialDraft: AstroDraftRecord | null;
    brakeReasons: string[];
  }>({ open: false, dossier: null, initialDraft: null, brakeReasons: [] });
  const requestIdRef = useRef(0);
  const tradeSeqRef = useRef(0);
  const statsSeqRef = useRef(0);
  const marketCapRequestIdRef = useRef(0);
  const lookupAbortRef = useRef<AbortController | null>(null);
  const tradeAbortRef = useRef<AbortController | null>(null);
  const statsAbortRef = useRef<AbortController | null>(null);
  const marketCapAbortRef = useRef<AbortController | null>(null);
  const statsPendingTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null);
  const statsLoadedSymbolRef = useRef("");
  const statsInFlightRef = useRef(false);
  const marketCapLoadedBaseRef = useRef("");
  const marketCapInFlightRef = useRef(false);
  const mountedRef = useRef(true);
  const autoRefreshPendingRef = useRef(false);
  const astroPreviewRequestIdRef = useRef(0);
  const astroSubmitRequestIdRef = useRef(0);

  const clearStatsPendingTimer = useCallback(() => {
    if (statsPendingTimerRef.current !== null) {
      clearTimeout(statsPendingTimerRef.current);
      statsPendingTimerRef.current = null;
    }
  }, []);

  useEffect(() => {
    mountedRef.current = true;
    const qcTimers = qcTimersRef.current;
    return () => {
      mountedRef.current = false;
      clearStatsPendingTimer();
      qcTimers.forEach((t) => clearTimeout(t));
      qcTimers.clear();
      lookupAbortRef.current?.abort();
      tradeAbortRef.current?.abort();
      statsAbortRef.current?.abort();
      marketCapAbortRef.current?.abort();
    };
  }, [clearStatsPendingTimer]);

  const isAbortError = (exc: unknown, signal?: AbortSignal): boolean =>
    Boolean(signal?.aborted) || (exc instanceof DOMException && exc.name === "AbortError")
    || (exc instanceof Error && exc.name === "AbortError");

  const resetAstroPreview = useCallback(() => {
    astroPreviewRequestIdRef.current += 1;
    astroSubmitRequestIdRef.current += 1;
    setAstroSymbol("");
    setAstroSpread(null);
    setAstroReversed(false);
    setAstroPlan(null);
    setFuturesPreviewSelection(null);
    setReadyPreviewTarget(null);
    setAstroPreviewLoading(false);
    setAstroPreviewError("");
    setAstroSubmitLoading(false);
    setAstroSubmitResult(null);
    setAstroSubmitError("");
    setQcDrawer({ open: false, dossier: null, initialDraft: null, brakeReasons: [] });
    astroSizingForm.resetFields();
  }, [astroSizingForm, setAstroSubmitResult]);

  const handleQuickCreateSpread = useCallback(async (
    spread: InstrumentSpreadComparison,
    reversed = false
  ) => {
    if (!result || switchingInstrument) return;
    const selectedSpread = reversed ? reverseInstrumentSpread(result, spread) : spread;
    if (!selectedSpread) {
      message.error("无法读取反向路线的最新盘口，请刷新后重试");
      return;
    }
    const query = buildInstrumentSpreadTriageQuery(result.symbol, selectedSpread, result);
    const routeKey = buildCanonicalRouteKey(query);
    const uiKey = routeKey;
    if (isRouteLockedUnknown(routeKey)) {
      setQcStateByKey((prev) => ({ ...prev, [uiKey]: "unknown" }));
      notifyQuickCreateOutcome({
        status: "unknown_locked",
        routeKey,
        message: "提交结果未明，请先去卡片配置核对，切勿盲目连点重提"
      });
      return;
    }
    const oldTimer = qcTimersRef.current.get(uiKey);
    if (oldTimer) {
      clearTimeout(oldTimer);
      qcTimersRef.current.delete(uiKey);
    }
    setQcStateByKey((prev) => ({ ...prev, [uiKey]: "creating" }));
    const outcome = await quickCreatePausedCard(query);
    if (!mountedRef.current) return;
    if (outcome.status === "created") {
      setQcStateByKey((prev) => ({ ...prev, [uiKey]: "created" }));
      const timer = setTimeout(() => {
        qcTimersRef.current.delete(uiKey);
        if (!mountedRef.current) return;
        setQcStateByKey((prev) => {
          if (prev[uiKey] !== "created") return prev;
          const next = { ...prev };
          delete next[uiKey];
          return next;
        });
      }, 6000);
      qcTimersRef.current.set(uiKey, timer);
    } else if (outcome.status === "unknown_locked") {
      setQcStateByKey((prev) => ({ ...prev, [uiKey]: "unknown" }));
    } else if (outcome.status !== "locked_in_flight") {
      setQcStateByKey((prev) => {
        if (!prev[uiKey]) return prev;
        const next = { ...prev };
        delete next[uiKey];
        return next;
      });
    }
    notifyQuickCreateOutcome(outcome, {
      onExpandDrawer: (dos, draft, brakeReasons) => {
        setQcDrawer({ open: true, dossier: dos, initialDraft: draft, brakeReasons });
      }
    });
  }, [result, switchingInstrument]);

  const loadMarketCap = useCallback(async (base: string, coinId?: string, background = false) => {
    marketCapAbortRef.current?.abort();
    const controller = new AbortController();
    marketCapAbortRef.current = controller;
    const requestId = ++marketCapRequestIdRef.current;
    marketCapInFlightRef.current = true;
    setMarketCapState((current) => ({
      base,
      loading: true,
      value: current?.base === base && current.value
        ? background ? current.value : {
          ...current.value,
          status: "ambiguous",
          selected_id: coinId ?? null,
          market_cap_usd: null,
          updated_at: null
        }
        : null
    }));
    try {
      const value = await getInstrumentMarketCap(base, coinId, controller.signal);
      if (mountedRef.current && requestId === marketCapRequestIdRef.current) {
        marketCapInFlightRef.current = false;
        marketCapLoadedBaseRef.current = base;
        setMarketCapState({ base, loading: false, value });
      }
    } catch (exc) {
      if (isAbortError(exc, controller.signal)) return;
      if (mountedRef.current && requestId === marketCapRequestIdRef.current) {
        marketCapInFlightRef.current = false;
        setMarketCapState((current) => ({
          base,
          loading: false,
          value: current?.base === base && current.value ? {
            ...current.value, status: "source_error", market_cap_usd: null, updated_at: null
          } : null
        }));
      }
    }
  }, []);

  const loadTradeStatus = useCallback(async (symbol: string, preserveExisting: boolean) => {
    tradeAbortRef.current?.abort();
    const controller = new AbortController();
    tradeAbortRef.current = controller;
    const seq = ++tradeSeqRef.current;
    if (!preserveExisting) {
      setTradeStatus((current) => current?.query === symbol ? current : null);
      setTradeStatusError((current) => current?.symbol === symbol ? current : null);
    }
    setDiagnosticsLoading(true);
    try {
      const [statusResult, watchesResult] = await Promise.allSettled([
        getTradeAvailability(symbol, controller.signal),
        listTradeAvailabilityWatches(controller.signal)
      ]);
      if (!mountedRef.current || controller.signal.aborted || seq !== tradeSeqRef.current) return;
      if (statusResult.status === "fulfilled") {
        setTradeStatus(statusResult.value);
        setTradeStatusError(null);
      } else if (!isAbortError(statusResult.reason, controller.signal)) {
        setTradeStatusError({
          symbol,
          message: statusResult.reason instanceof Error
            ? statusResult.reason.message
            : String(statusResult.reason)
        });
      }
      if (watchesResult.status === "fulfilled") {
        setTradeWatches(watchesResult.value);
      }
    } finally {
      if (mountedRef.current && seq === tradeSeqRef.current) {
        setDiagnosticsLoading(false);
      }
    }
  }, []);

  const loadStatistics = useCallback(async (
    symbol: string,
    assetId: string | undefined,
    options: { preserveExisting?: boolean; retryCount?: number; allowCanonicalRedirect?: boolean } = {}
  ) => {
    const { preserveExisting = false, retryCount = 0, allowCanonicalRedirect = false } = options;
    clearStatsPendingTimer();
    statsAbortRef.current?.abort();
    const controller = new AbortController();
    statsAbortRef.current = controller;
    const seq = ++statsSeqRef.current;
    statsInFlightRef.current = true;
    setStatisticsState((current) => ({
      symbol,
      loading: true,
      error: "",
      value: preserveExisting && current?.symbol === symbol ? current.value : null
    }));
    try {
      const value = await getInstrumentStatistics(symbol, assetId, controller.signal);
      if (!mountedRef.current || controller.signal.aborted || seq !== statsSeqRef.current) return;
      if (!allowCanonicalRedirect && value.symbol !== symbol) {
        throw new Error("历史统计标的不匹配，未混用其他标的数据");
      }
      const resolvedSymbol = value.symbol;
      const pendingCount = Number(value.pending_count ?? 0);
      const shouldRetry = pendingCount > 0 && retryCount < STATS_PENDING_MAX_RETRIES;
      statsLoadedSymbolRef.current = resolvedSymbol;
      statsInFlightRef.current = shouldRetry;
      setStatisticsState({
        symbol: resolvedSymbol,
        loading: shouldRetry,
        value,
        error: ""
      });
      if (shouldRetry) {
        statsPendingTimerRef.current = setTimeout(() => {
          statsPendingTimerRef.current = null;
          if (!mountedRef.current || seq !== statsSeqRef.current) return;
          void loadStatistics(resolvedSymbol, assetId, {
            preserveExisting: true,
            retryCount: retryCount + 1,
            allowCanonicalRedirect: false
          });
        }, STATS_PENDING_RETRY_MS);
      }
    } catch (exc) {
      if (isAbortError(exc, controller.signal)) return;
      if (!mountedRef.current || seq !== statsSeqRef.current) return;
      statsInFlightRef.current = false;
      const status = typeof exc === "object" && exc !== null && "status" in exc
        ? (exc as { status?: unknown }).status
        : undefined;
      if (status === 409) {
        setStatisticsState({
          symbol,
          loading: false,
          value: null,
          error: "请先选择底层资产，再查看历史统计"
        });
        return;
      }
      const messageText = exc instanceof Error ? exc.message : String(exc);
      setStatisticsState((current) => ({
        symbol,
        loading: false,
        value: preserveExisting && current?.symbol === symbol ? current.value : null,
        error: messageText
      }));
    }
  }, [clearStatsPendingTimer]);

  const runLookup = useCallback(async (value: string, background = false, assetOverride?: string | null) => {
    const normalized = normalizeSymbol(value);
    if (!normalized) {
      setError("请输入有效标的");
      return;
    }
    const selection = assetSelectionRef.current;
    const assetId = assetOverride === null ? undefined : assetOverride ?? (selection.symbol === normalized ? selection.assetId : undefined);
    const changesInstrument = !background && selection.symbol !== "" &&
      (normalized !== selection.symbol || assetId !== selection.assetId);
    const preserveSameSymbol = background || (selection.symbol === normalized && assetId === selection.assetId);

    setSwitchingInstrument(changesInstrument);
    if (changesInstrument) {
      resetAstroPreview();
      setTempHiddenVenues([]);
      setOpenVenuePillKey(null);
      setShowScaleAnomalies(false);
    }

    lookupAbortRef.current?.abort();
    const lookupController = new AbortController();
    lookupAbortRef.current = lookupController;
    const requestId = requestIdRef.current + 1;
    requestIdRef.current = requestId;
    background ? setRefreshing(true) : setLoading(true);
    if (!background) setError("");

    // T=0 先发主查询（保持首请求顺序契约），并在同一 tick 并行齐发 trade-status/watches；
    // statistics 与 market-cap 在主查询返回确认非歧义后立即并发启动（绝不等待 trade-status，绝不锁「查询」按钮）。
    const lookupPromise = lookupInstrument(normalized, undefined, assetId, lookupController.signal);
    const parallelTradeStarted = !background || preserveSameSymbol;
    if (parallelTradeStarted) {
      void loadTradeStatus(normalized, preserveSameSymbol);
    }

    try {
      const next = await lookupPromise;
      if (!mountedRef.current || lookupController.signal.aborted || requestId !== requestIdRef.current) return;
      setSwitchingInstrument(false);
      // 必须记录服务端规范标的，避免别名查询后二次点击「查询」误判切换标的清空预览与子状态。
      assetSelectionRef.current = { symbol: next.symbol, assetId };
      setSelectedAsset(assetId ?? "");
      setResult(next);
      // 主表格渲染并立即解禁「查询」按钮，不再 await trade-status / watches。
      if (!background) setQuery(next.symbol);
      setActiveSymbol(next.symbol);
      if (!background) {
        setTrendOpen(false);
        setTrendCache({});
        const futureCount = next.exchanges.filter((item) => item.future).length;
        const spotCount = next.exchanges.filter((item) => item.spot).length;
        setTrendType(futureCount >= 2 || futureCount >= spotCount ? "future" : "spot");
      }
      window.localStorage.setItem(LAST_SYMBOL_KEY, next.symbol);
      const url = new URL(window.location.href);
      url.searchParams.set("symbol", next.symbol);
      window.history.replaceState({}, "", `${url.pathname}${url.search}${url.hash}`);
      setLoading(false);
      setRefreshing(false);

      if (next.market_count === 0) {
        tradeSeqRef.current += 1;
        tradeAbortRef.current?.abort();
        setTradeStatus(null);
        setTradeStatusError(null);
        setDiagnosticsLoading(false);
        clearStatsPendingTimer();
        statsSeqRef.current += 1;
        statsAbortRef.current?.abort();
        statsInFlightRef.current = false;
        statsLoadedSymbolRef.current = "";
        setStatisticsState(null);
        marketCapRequestIdRef.current += 1;
        marketCapAbortRef.current?.abort();
        marketCapInFlightRef.current = false;
        marketCapLoadedBaseRef.current = "";
        setMarketCapState(null);
      } else {
        // 若用户输入的是别名导致规范标的改变，立即取消别名请求并按规范标的补拉。
        if (!parallelTradeStarted || next.symbol !== normalized) {
          void loadTradeStatus(next.symbol, next.symbol === normalized && preserveSameSymbol);
        }
        if (next.identity_ambiguous && !assetId) {
          clearStatsPendingTimer();
          statsSeqRef.current += 1;
          statsAbortRef.current?.abort();
          statsInFlightRef.current = false;
          statsLoadedSymbolRef.current = "";
          setStatisticsState({
            symbol: next.symbol,
            loading: false,
            value: null,
            error: "请先选择底层资产，再查看历史统计"
          });
          marketCapRequestIdRef.current += 1;
          marketCapAbortRef.current?.abort();
          marketCapInFlightRef.current = false;
          marketCapLoadedBaseRef.current = "";
          setMarketCapState(null);
        } else if (!background) {
          // 确认非歧义且有市场后立即并发发起 1m 统计与市值，与在途 trade-status 互不阻塞。
          void loadStatistics(next.symbol, assetId, {
            preserveExisting: preserveSameSymbol || next.symbol === statsLoadedSymbolRef.current,
            retryCount: 0,
            allowCanonicalRedirect: false
          });
          if (next.base) {
            void loadMarketCap(next.base, undefined, preserveSameSymbol || next.base === marketCapLoadedBaseRef.current);
          }
        } else {
          // 冷启动曾遇 market_count === 0 后由 10s 自动刷新恢复有行情时，立即补拉统计与市值。
          if (statsLoadedSymbolRef.current !== next.symbol && !statsInFlightRef.current) {
            void loadStatistics(next.symbol, assetId, {
              preserveExisting: true,
              retryCount: 0,
              allowCanonicalRedirect: false
            });
          }
          if (next.base && marketCapLoadedBaseRef.current !== next.base && !marketCapInFlightRef.current) {
            void loadMarketCap(next.base, undefined, true);
          }
        }
      }
    } catch (exc) {
      if (isAbortError(exc, lookupController.signal)) return;
      if (mountedRef.current && requestId === requestIdRef.current) {
        if (parallelTradeStarted) {
          tradeSeqRef.current += 1;
          tradeAbortRef.current?.abort();
          setDiagnosticsLoading(false);
        }
        if (!background) {
          clearStatsPendingTimer();
          statsSeqRef.current += 1;
          statsAbortRef.current?.abort();
          statsInFlightRef.current = false;
          marketCapRequestIdRef.current += 1;
          marketCapAbortRef.current?.abort();
          marketCapInFlightRef.current = false;
        }
        setError(exc instanceof Error ? exc.message : String(exc));
      }
    } finally {
      if (mountedRef.current && requestId === requestIdRef.current) {
        setSwitchingInstrument(false);
        setLoading(false);
        setRefreshing(false);
      }
    }
  }, [clearStatsPendingTimer, loadMarketCap, loadStatistics, loadTradeStatus, resetAstroPreview]);

  useEffect(() => {
    void runLookup(startingSymbol);
  }, [runLookup, startingSymbol]);

  const refreshTriageMutes = useCallback(async () => {
    try {
      const resp = await listTriageMutes();
      if (Array.isArray(resp.items)) {
        setTriageMutes(resp.items);
      }
      if (Array.isArray(resp.default_excluded_exchanges)) {
        setDefaultExcludedExchanges(resp.default_excluded_exchanges);
      }
    } catch {
      // 云端屏蔽读取失败时不阻断标的查询主流程
    }
  }, []);

  useEffect(() => {
    void refreshTriageMutes();
  }, [refreshTriageMutes]);

  const statisticsSymbol = result?.market_count ? result.symbol : "";
  useEffect(() => {
    if (!statisticsSymbol || !autoRefresh) return undefined;
    if (result?.identity_ambiguous && !selectedAsset) return undefined;
    return startAdaptivePoll(() => {
      if (document.visibilityState === "hidden") return;
      void loadStatistics(statisticsSymbol, selectedAsset || undefined, {
        preserveExisting: true,
        retryCount: 0,
        allowCanonicalRedirect: false
      });
    }, {
      activeMs: STATISTICS_REFRESH_MS,
      blurredMs: Math.min(180_000, STATISTICS_REFRESH_MS * 4),
      focusCatchupMinAgeMs: STATISTICS_REFRESH_MS,
      refreshOnVisible: true,
    });
  }, [statisticsSymbol, autoRefresh, selectedAsset, result?.identity_ambiguous, loadStatistics]);
  const statistics = statisticsState?.symbol === result?.symbol ? statisticsState?.value : null;
  const statisticsLoading = statisticsState?.symbol === result?.symbol && statisticsState?.loading;
  const statisticsError = statisticsState?.symbol === result?.symbol ? statisticsState?.error ?? "" : "";

  useEffect(() => {
    const handleNavigation = () => {
      const next = new URLSearchParams(window.location.search).get("symbol");
      if (next && normalizeSymbol(next) !== activeSymbol) void runLookup(next);
    };
    window.addEventListener("taoli1:navigate", handleNavigation);
    return () => window.removeEventListener("taoli1:navigate", handleNavigation);
  }, [activeSymbol, runLookup]);

  useEffect(() => {
    if (!autoRefresh || !activeSymbol) return undefined;
    const refresh = () => {
      if (document.visibilityState === "hidden" || autoRefreshPendingRef.current || loading) return;
      autoRefreshPendingRef.current = true;
      void runLookup(activeSymbol, true).finally(() => { autoRefreshPendingRef.current = false; });
    };
    return startAdaptivePoll(refresh, {
      activeMs: AUTO_REFRESH_MS,
      blurredMs: Math.min(120_000, AUTO_REFRESH_MS * 4),
      focusCatchupMinAgeMs: AUTO_REFRESH_MS,
      refreshOnVisible: true,
    });
  }, [activeSymbol, autoRefresh, loading, runLookup]);

  const availableTrendExchanges = useMemo(
    () => result?.exchanges
      .filter((item) => Boolean(item[trendType]) && chartExchanges[trendType].has(item.exchange))
      .map((item) => item.exchange) ?? [],
    [result, trendType]
  );
  const trendKey = result ? `${result.symbol}:${trendType}:${trendHours}` : "";
  const trendState = trendCache[trendKey] ?? { loading: false, error: "", result: null };

  useEffect(() => {
    if (
      !trendOpen
      || !result
      || !trendKey
      || trendCache[trendKey]?.loading
      || trendCache[trendKey]?.result
      || trendCache[trendKey]?.error
    ) return;
    if (availableTrendExchanges.length < 2) {
      setTrendCache((current) => ({
        ...current,
        [trendKey]: { loading: false, error: "至少需要两个支持历史查询的交易所有该市场数据", result: null }
      }));
      return;
    }
    const baseExchange = availableTrendExchanges.includes("binance") ? "binance" : availableTrendExchanges[0];
    setTrendCache((current) => ({
      ...current,
      [trendKey]: { loading: true, error: "", result: null }
    }));
    void querySymbolExchangeSpreads({
      symbol: result.symbol,
      market_type: trendType,
      base_exchange: baseExchange,
      exchanges: availableTrendExchanges,
      hours: trendHours,
      interval_seconds: resolveHistoryIntervalSeconds(trendHours, trendHours <= 24 ? 60 : trendHours <= 168 ? 300 : 900),
      include_current: true
    }).then((next) => {
      setTrendCache((current) => ({
        ...current,
        [trendKey]: { loading: false, error: "", result: next }
      }));
    }).catch((exc) => {
      setTrendCache((current) => ({
        ...current,
        [trendKey]: { loading: false, error: exc instanceof Error ? exc.message : String(exc), result: null }
      }));
    });
  }, [availableTrendExchanges, result, trendCache, trendHours, trendKey, trendOpen, trendType]);

  const summaryAmbiguous = Boolean(result?.identity_ambiguous && !selectedAsset);
  const summaryResult = summaryAmbiguous ? null : result;
  const priceRange = resultPriceRange(summaryResult);
  const strongestBasis = maxBasis(summaryResult);
  const instrumentMarkets = exactMarkets(result);
  const volumes = volumeTotals(summaryResult?.markets ?? []);
  const marketCap = result && !result.identity_ambiguous && marketCapState?.base === result.base ? marketCapState.value : null;
  const marketCapLoading = Boolean(result && !result.identity_ambiguous && marketCapState?.base === result.base && marketCapState.loading);
  const capRatio = volumes.future.included && marketCap?.status === "available" && marketCap.market_cap_usd
    ? volumes.future.amount / marketCap.market_cap_usd : null;
  const spotRatio = volumes.future.included && volumes.spot.included && volumes.spot.amount > 0
    ? volumes.future.amount / volumes.spot.amount : null;
  const selectedCoin = marketCap?.candidates?.find((coin) => coin.id === marketCap.selected_id);

  useEffect(() => {
    if (!result?.base || result.market_count === 0 || result.identity_ambiguous) return undefined;
    const base = result.base;
    return startAdaptivePoll(() => {
      void loadMarketCap(base, marketCap?.selected_id ?? undefined, true);
    }, {
      activeMs: MARKET_CAP_REFRESH_MS,
      blurredMs: MARKET_CAP_REFRESH_MS * 4,
      focusCatchupMinAgeMs: MARKET_CAP_REFRESH_MS,
      refreshOnVisible: false,
      visibleCatchupMinAgeMs: MARKET_CAP_REFRESH_MS,
    });
  }, [loadMarketCap, result?.base, result?.market_count, result?.identity_ambiguous, marketCap?.selected_id]);
  const marketCounts = instrumentMarkets.reduce(
    (counts, market) => ({
      spot: counts.spot + Number(market.market_type === "spot"),
      future: counts.future + Number(market.market_type === "future")
    }),
    { spot: 0, future: 0 }
  );
  const instrumentSpreads = result?.spreads ?? [];
  const spreadOrderFixed = Boolean(spreadOrderLock && spreadOrderLock.symbol === result?.symbol);
  const spreadComparators: Record<SpreadSortKey, (left: InstrumentSpreadComparison, right: InstrumentSpreadComparison) => number> = {
    opportunity_type: (left, right) => spreadTypeOrder(left.opportunity_type) - spreadTypeOrder(right.opportunity_type),
    buy_market: (left, right) => exchangeNameOrder(left.buy_exchange, right.buy_exchange),
    sell_market: (left, right) => exchangeNameOrder(left.sell_exchange, right.sell_exchange),
    executable_spread_pct: (left, right) => left.executable_spread_pct - right.executable_spread_pct,
    close_spread_pct: (left, right) => left.close_spread_pct - right.close_spread_pct,
    max_spread_24h: (left, right) => {
      const leftValue = statistics?.spreads?.[left.id]?.max_spread_pct ?? Number.NEGATIVE_INFINITY;
      const rightValue = statistics?.spreads?.[right.id]?.max_spread_pct ?? Number.NEGATIVE_INFINITY;
      return leftValue === rightValue ? 0 : leftValue - rightValue;
    }
  };
  const sortedInstrumentSpreads = spreadSort
    ? [...instrumentSpreads].sort((left, right) => spreadComparators[spreadSort.key](left, right) * (spreadSort.order === "ascend" ? 1 : -1))
    : instrumentSpreads;
  const currentSpreadGroups = new Map(instrumentSpreads.map((spread) => [spreadGroupKey(spread), spread]));
  const fixedSpreadGroups = new Set(spreadOrderFixed ? spreadOrderLock?.rows.map(spreadGroupKey) : []);
  // Keep a slot for each locked group even when a refresh temporarily omits its
  // quotes. The saved row supplies identity only; unavailable values and actions
  // are hidden until the group returns in a current response.
  const orderedInstrumentSpreads: InstrumentSpreadRow[] = spreadOrderFixed
    ? [
      ...spreadOrderLock!.rows.map((spread) => currentSpreadGroups.get(spreadGroupKey(spread)) ?? { ...spread, quoteUnavailable: true }),
      ...sortedInstrumentSpreads.filter((spread) => !fixedSpreadGroups.has(spreadGroupKey(spread)))
    ]
    : sortedInstrumentSpreads;

  useEffect(() => {
    if (!spreadOrderLock || !result) return;
    if (spreadOrderLock.symbol !== result.symbol) {
      setSpreadOrderLock(null);
      return;
    }
    const previousGroups = new Map(spreadOrderLock.rows.map((spread) => [spreadGroupKey(spread), spread]));
    const rows = orderedInstrumentSpreads.map((spread) => spread.quoteUnavailable
      ? previousGroups.get(spreadGroupKey(spread))! : spread);
    if (rows.length !== spreadOrderLock.rows.length || rows.some((spread, index) => spread !== spreadOrderLock.rows[index])) {
      setSpreadOrderLock({ ...spreadOrderLock, rows });
    }
  }, [result, spreadOrderLock, orderedInstrumentSpreads]);

  const aliasGroups = result?.symbol_alias_groups ?? [];
  const mergedAliasBadges = useMemo(() => {
    if (!result) return [];
    const seen = new Set<string>();
    const items: Array<{ key: string; label: string }> = [];
    for (const market of exactMarkets(result)) {
      const orig = market.symbol_alias_original_symbol;
      const badge = formatAliasOriginalBadge(orig, result.symbol);
      if (!badge) continue;
      const venue = formatVenueShort(formatVenueKey(market.exchange, marketDex(market), market.raw_symbol));
      const mult = market.symbol_alias_price_multiplier ?? 1;
      const label = `${venue} ${badge.replace(/^别名\s+/, "")} (${mult === 1 ? "1:1" : `${mult}×`})`;
      const key = `${venue}:${label}`;
      if (seen.has(key)) continue;
      seen.add(key);
      items.push({ key, label });
    }
    return items;
  }, [result]);
  const hiddenSpreadTypeSet = new Set(hiddenSpreadTypes);
  const spreadExchanges = [...new Set(orderedInstrumentSpreads.flatMap(
    (spread) => [spread.buy_exchange, spread.sell_exchange]
  ))].sort(exchangeNameOrder);
  const exchangeSearchTerm = spreadExchangeSearch.trim().toLowerCase();
  const exactExchange = spreadExchanges.find((exchange) => (
    exchange.toLowerCase() === exchangeSearchTerm
    || (exchangeLabels[exchange] ?? exchange).toLowerCase() === exchangeSearchTerm
  ));
  const exchangeMatchesSearch = (exchange: string) => (
    !exchangeSearchTerm
    || (exactExchange
      ? exchange === exactExchange
      : exchange.toLowerCase().includes(exchangeSearchTerm)
        || (exchangeLabels[exchange] ?? exchange).toLowerCase().includes(exchangeSearchTerm))
  );
  const spreadMatchesSearch = (spread: InstrumentSpreadRow) => {
    if (!exchangeSearchTerm) return true;
    if (exchangeMatchesSearch(spread.buy_exchange) || exchangeMatchesSearch(spread.sell_exchange)) {
      return true;
    }
    if (exactExchange) {
      return false;
    }
    const buyMkt = result ? exactSpreadMarket(result, spread.buy_exchange, spread.buy_market_type, spread.buy_raw_symbol, spread.buy_dex) : null;
    const sellMkt = result ? exactSpreadMarket(result, spread.sell_exchange, spread.sell_market_type, spread.sell_raw_symbol, spread.sell_dex) : null;
    const buyAliasOrig = formatAliasOriginalBadge(buyMkt?.symbol_alias_original_symbol, result?.symbol)
      ? buyMkt?.symbol_alias_original_symbol
      : null;
    const sellAliasOrig = formatAliasOriginalBadge(sellMkt?.symbol_alias_original_symbol, result?.symbol)
      ? sellMkt?.symbol_alias_original_symbol
      : null;
    return matchesWithAliasGroups(
      [
        formatVenueKey(spread.buy_exchange, spread.buy_dex, spread.buy_raw_symbol),
        formatVenueShort(formatVenueKey(spread.buy_exchange, spread.buy_dex, spread.buy_raw_symbol)),
        buyAliasOrig,
        formatVenueKey(spread.sell_exchange, spread.sell_dex, spread.sell_raw_symbol),
        formatVenueShort(formatVenueKey(spread.sell_exchange, spread.sell_dex, spread.sell_raw_symbol)),
        sellAliasOrig
      ],
      spreadExchangeSearch,
      aliasGroups
    );
  };
  const spreadExchangeOptions = spreadExchanges
    .filter(exchangeMatchesSearch)
    .map((exchange) => ({ value: exchangeLabels[exchange] ?? exchange }));
  const typeAndSearchSpreads = orderedInstrumentSpreads.filter(
    (spread) => !hiddenSpreadTypeSet.has(spreadTypeFilter(spread.opportunity_type))
      && spreadMatchesSearch(spread)
  );
  const matchTempHiddenForSpread = (spread: InstrumentSpreadRow) => {
    if (tempHiddenVenues.length === 0) return null;
    for (const rule of tempHiddenVenues) {
      if (
        exchangeRuleMatches(rule, spread.buy_exchange, spread.buy_dex, spread.buy_raw_symbol)
        || exchangeRuleMatches(rule, spread.sell_exchange, spread.sell_dex, spread.sell_raw_symbol)
      ) {
        return {
          scope: "temp" as const,
          venue: rule,
          item: null,
          label: `临时隐藏 ${formatVenueShort(rule)}`
        };
      }
    }
    return null;
  };
  const spreadMuteMatchById = new Map(
    typeAndSearchSpreads.map((spread) => {
      const buyMkt = result ? exactSpreadMarket(result, spread.buy_exchange, spread.buy_market_type, spread.buy_raw_symbol, spread.buy_dex) : null;
      const sellMkt = result ? exactSpreadMarket(result, spread.sell_exchange, spread.sell_market_type, spread.sell_raw_symbol, spread.sell_dex) : null;
      const cloudMatch = matchMuteForSpreadRow({
        symbol: result?.symbol ?? "",
        buyExchange: spread.buy_exchange,
        buyDex: spread.buy_dex,
        buyRawSymbol: spread.buy_raw_symbol,
        buyAliasOriginalSymbol: buyMkt?.symbol_alias_original_symbol,
        sellExchange: spread.sell_exchange,
        sellDex: spread.sell_dex,
        sellRawSymbol: spread.sell_raw_symbol,
        sellAliasOriginalSymbol: sellMkt?.symbol_alias_original_symbol,
        mutes: triageMutes,
        aliasGroups
      });
      return [spread.id, cloudMatch ?? matchTempHiddenForSpread(spread)];
    })
  );
  const mutedSpreadCount = typeAndSearchSpreads.filter((spread) => spreadMuteMatchById.get(spread.id) != null).length;
  const unmutedSpreads = showMutedSpreads
    ? typeAndSearchSpreads
    : typeAndSearchSpreads.filter((spread) => spreadMuteMatchById.get(spread.id) == null);
  const scaleAnomalySpreadCount = unmutedSpreads.filter((spread) => spread.price_scale_anomaly === true).length;
  const visibleInstrumentSpreads = showScaleAnomalies
    ? unmutedSpreads
    : unmutedSpreads.filter((spread) => spread.price_scale_anomaly !== true);
  const aliasedVenueOriginals = result
    ? exactMarkets(result)
        .filter((market) => Boolean(formatAliasOriginalBadge(market.symbol_alias_original_symbol, result.symbol)))
        .map((market) => ({
          venueKey: formatVenueKey(market.exchange, marketDex(market), market.raw_symbol),
          originalSymbol: market.symbol_alias_original_symbol ?? ""
        }))
    : [];
  const activeMuteChips = relevantMutesForSymbol(result?.symbol ?? "", triageMutes, aliasGroups, aliasedVenueOriginals);
  const currentSymbolVenueKeys = useMemo(() => {
    const keys = new Set<string>();
    if (result) {
      for (const market of exactMarkets(result)) {
        keys.add(formatVenueKey(market.exchange, marketDex(market), market.raw_symbol));
      }
      for (const spread of result.spreads ?? []) {
        keys.add(formatVenueKey(spread.buy_exchange, spread.buy_dex, spread.buy_raw_symbol));
        keys.add(formatVenueKey(spread.sell_exchange, spread.sell_dex, spread.sell_raw_symbol));
      }
    }
    for (const item of activeMuteChips.symbolMutes) {
      if (isExchangeSymbolMuteItem(item)) {
        const rule = exchangeSymbolMuteVenue(item);
        // 若当前币已含 hyperliquid:<dex> 子 DEX，避免再额外塞入重复的 "hyperliquid" 整所胶囊导致同一 muteItemKey 重复渲染
        if (rule === "hyperliquid" && Array.from(keys).some((k) => k.startsWith("hyperliquid:"))) {
          continue;
        }
        keys.add(rule);
      }
    }
    for (const vk of tempHiddenVenues) {
      keys.add(vk);
    }
    return Array.from(keys).filter(Boolean);
  }, [result, activeMuteChips.symbolMutes, tempHiddenVenues]);

  const toggleTempHideVenue = (venueKey: string) => {
    const norm = venueKey.trim().toLowerCase();
    if (!norm) return;
    setTempHiddenVenues((prev) => (prev.includes(norm) ? prev.filter((item) => item !== norm) : [...prev, norm]));
    setOpenVenuePillKey(null);
    setOpenMuteMenuRowId(null);
  };

  const getVenuePillMuteState = (venueKey: string): {
    status: "none" | "global" | "symbol" | "temp";
    item: TriageMuteItem | null;
    viaWholeHl?: boolean;
  } => {
    const [ex, dex] = venueKey.includes(":") ? venueKey.split(":", 2) : [venueKey, null];
    for (const item of activeMuteChips.globalMutes) {
      const rule = (item.exchange || item.buy_exchange || "").trim().toLowerCase();
      if (exchangeRuleMatches(rule, ex, dex)) {
        return { status: "global", item, viaWholeHl: Boolean(dex && rule === "hyperliquid") };
      }
    }
    for (const item of activeMuteChips.symbolMutes) {
      if (!isExchangeSymbolMuteItem(item)) continue;
      const rule = exchangeSymbolMuteVenue(item);
      if (exchangeRuleMatches(rule, ex, dex)) {
        return { status: "symbol", item, viaWholeHl: Boolean(dex && rule === "hyperliquid") };
      }
    }
    for (const rule of tempHiddenVenues) {
      if (exchangeRuleMatches(rule, ex, dex)) {
        return { status: "temp", item: null, viaWholeHl: Boolean(dex && rule === "hyperliquid") };
      }
    }
    return { status: "none", item: null };
  };

  const relevantGlobalMutesForCurrentBar = activeMuteChips.globalMutes.filter((item) => {
    const rule = (item.exchange || item.buy_exchange || "").trim().toLowerCase();
    return currentSymbolVenueKeys.some((vk) => {
      const [ex, dex] = vk.includes(":") ? vk.split(":", 2) : [vk, null];
      // 若全局屏蔽为 hyperliquid 整所而当前币仅挂有子 DEX，仅匹配精确规则，不静默混入「相关全局」防误清全站子 DEX
      if (dex && rule === "hyperliquid") return false;
      return exchangeRuleMatches(rule, ex, dex);
    });
  });

  const handleRestoreScopedMutes = async (includeRelevantGlobals: boolean) => {
    if (muteBusyKey) return;
    setRestoreMenuOpen(false);
    setTempHiddenVenues([]);
    const targets: TriageMuteItem[] = [
      ...activeMuteChips.symbolMutes,
      ...(includeRelevantGlobals ? relevantGlobalMutesForCurrentBar : [])
    ];
    if (targets.length === 0) {
      message.success("已恢复本页临时隐藏项");
      return;
    }
    setMuteBusyKey("restore_all");
    try {
      let latestItems = triageMutes;
      let removed = 0;
      for (const item of targets) {
        const isGlobal = isExchangeMuteItem(item);
        const exName = (item.exchange || item.buy_exchange || "").trim().toLowerCase();
        const resp = await removeTriageMute(
          isGlobal
            ? { symbol: "*", exchange: exName, buy_exchange: exName, sell_exchange: "*" }
            : {
                symbol: item.symbol,
                buy_exchange: item.buy_exchange,
                sell_exchange: item.sell_exchange
              }
        );
        if (Array.isArray(resp.items)) {
          latestItems = resp.items;
        }
        removed += 1;
      }
      setTriageMutes(latestItems);
      message.success(
        includeRelevantGlobals
          ? `已恢复本币/临时与相关全局屏蔽共 ${removed} 项`
          : `已恢复本币/临时屏蔽（保留全局屏蔽）共 ${removed} 项`
      );
    } catch (exc) {
      message.error(exc instanceof Error ? exc.message : String(exc));
      await refreshTriageMutes();
    } finally {
      setMuteBusyKey("");
    }
  };

  const handleQuickMute = async (scope: "symbol" | "global", venueKey: string) => {
    if (!result || muteBusyKey) return;
    const key = `${scope}|${venueKey}`;
    setMuteBusyKey(key);
    try {
      const resp = await muteTriageRoute(
        scope === "global"
          ? {
              exchange: venueKey,
              permanent: true,
              duration_hours: null,
              reason: "标的查询页全局屏蔽（不中断采集）"
            }
          : {
              symbol: result.symbol,
              exchange: venueKey,
              permanent: true,
              duration_hours: null,
              reason: "标的查询页单所单币屏蔽"
            }
      );
      if (Array.isArray(resp.items)) {
        setTriageMutes(resp.items);
      } else {
        await refreshTriageMutes();
      }
      setOpenMuteMenuRowId(null);
      setOpenVenuePillKey(null);
      message.success(
        scope === "global"
          ? `已全局屏蔽 ${formatVenueShort(venueKey)}（不中断采集）`
          : `已仅对 ${result.base} 屏蔽 ${formatVenueShort(venueKey)}`
      );
    } catch (exc) {
      message.error(exc instanceof Error ? exc.message : String(exc));
    } finally {
      setMuteBusyKey("");
    }
  };

  const handleQuickUnmute = async (item: TriageMuteItem) => {
    if (muteBusyKey) return;
    const key = muteItemKey(item);
    const isGlobal = isExchangeMuteItem(item);
    const exName = (item.exchange || item.buy_exchange || "").trim().toLowerCase();
    setMuteBusyKey(key);
    try {
      const resp = await removeTriageMute(
        isGlobal
          ? { symbol: "*", exchange: exName, buy_exchange: exName, sell_exchange: "*" }
          : {
              symbol: item.symbol,
              buy_exchange: item.buy_exchange,
              sell_exchange: item.sell_exchange
            }
      );
      setTriageMutes(resp.items);
      message.success(
        `已恢复 ${isGlobal ? `全局 ${formatVenueShort(exName)}` : `本币 ${formatVenueShort(exchangeSymbolMuteVenue(item))}`}`
      );
    } catch (exc) {
      message.error(exc instanceof Error ? exc.message : String(exc));
    } finally {
      setMuteBusyKey("");
    }
  };
  const currentTradeStatus = tradeStatus?.query === result?.symbol ? tradeStatus : null;
  const currentTradeStatusError = tradeStatusError && tradeStatusError.symbol === result?.symbol ? tradeStatusError.message : "";
  const marketRows = associateMarkets(instrumentMarkets, currentTradeStatus?.markets ?? []);
  const visibleMarketRows = marketRows.filter(({ quote, diagnostic }) => {
    const marketType = quote?.market_type ?? diagnostic?.market_type;
    if (tradeMarketTypeFilter !== "all" && marketType !== tradeMarketTypeFilter) return false;
    if (!diagnostic) return true;
    if (tradeOnlyIssues && !tradeMarketHasIssue(diagnostic)) return false;
    if (tradeAvailabilityFilter === "blocked" && !tradeMarketHasRestriction(diagnostic)) return false;
    if (tradeAvailabilityFilter === "unknown" && !tradeMarketHasUnknown(diagnostic)) return false;
    return true;
  });
  const spotTransferMarkets = currentTradeStatus?.markets.filter(
    (market) => market.market_type === "spot"
  ) ?? [];
  const marketRowKeys = new Map<string, number>();

  const tradeMarketKey = (market: MarketTradeAvailability) => (
    `${market.exchange}:${market.market_type}:${market.dex ?? ""}:${market.raw_symbol}`
  );

  const tradeWatchFor = (market: MarketTradeAvailability) => tradeWatches.find(
    (watch) => watch.exchange === market.exchange
      && watch.market_type === market.market_type
      && (watch.dex ?? "") === (market.dex ?? "")
      && watch.raw_symbol.toUpperCase() === market.raw_symbol.toUpperCase()
  );

  const toggleTradeWatch = async (market: MarketTradeAvailability) => {
    const existing = tradeWatchFor(market);
    setTradeWatchSaving(tradeMarketKey(market));
    try {
      if (existing) {
        await deleteTradeAvailabilityWatch(existing.id);
        setTradeWatches((current) => current.filter((watch) => watch.id !== existing.id));
        message.success(`${market.exchange} / ${market.raw_symbol} 已停止恢复监控`);
      } else {
        const saved = await createTradeAvailabilityWatch({
          symbol: market.symbol,
          exchange: market.exchange,
          market_type: market.market_type,
          raw_symbol: market.raw_symbol,
          dex: market.dex,
          monitor_buy: true,
          monitor_sell: true
        });
        setTradeWatches((current) => [
          saved,
          ...current.filter((watch) => watch.id !== saved.id)
        ]);
        message.success(`${market.exchange} / ${market.raw_symbol} 已监控普通交易恢复`);
      }
    } catch (exc) {
      message.error(exc instanceof Error ? exc.message : String(exc));
    } finally {
      setTradeWatchSaving("");
    }
  };

  const setSpreadTypeHidden = (type: SpreadTypeFilter, hidden: boolean) => {
    setHiddenSpreadTypes((current) => {
      const next = hidden
        ? current.includes(type) ? current : [...current, type]
        : current.filter((item) => item !== type);
      saveLayoutPreference(HIDDEN_SPREAD_TYPES_KEY, JSON.stringify(next));
      return next;
    });
  };

  const addCurrentSymbolToWatch = async () => {
    if (!result) return;
    setWatchSaving(true);
    try {
      await addFloatingWatchSymbol(result.symbol);
      message.success(`${result.base} 已加入关注浮窗`);
    } catch (exc) {
      message.error(exc instanceof Error ? exc.message : String(exc));
    } finally {
      setWatchSaving(false);
    }
  };

  const saveCurrentSymbol = () => {
    if (!result || normalizeSymbol(query) !== result.symbol || savedSymbols.includes(result.symbol)) return;
    const next = [result.symbol, ...savedSymbols].slice(0, MAX_SAVED_SYMBOLS);
    try {
      window.localStorage.setItem(SAVED_SYMBOLS_KEY, JSON.stringify(next));
      setSavedSymbols(next);
      message.success(`${result.symbol} 已保存`);
    } catch {
      message.error("保存失败，请检查浏览器存储权限");
    }
  };

  const removeSavedSymbol = (symbol: string) => {
    const next = savedSymbols.filter((item) => item !== symbol);
    try {
      window.localStorage.setItem(SAVED_SYMBOLS_KEY, JSON.stringify(next));
      setSavedSymbols(next);
    } catch {
      message.error("移除失败，请检查浏览器存储权限");
    }
  };

  useEffect(() => {
    setSelectedCompareKeys([]);
  }, [result?.symbol]);

  const openSelectedCompare = () => {
    if (!result || selectedCompareKeys.length < 2) return;
    const keySet = new Set(selectedCompareKeys);
    const chosen: CompareItem[] = [];
    for (const spread of orderedInstrumentSpreads) {
      const k = spreadGroupKey(spread);
      if (!keySet.has(k) || spread.quoteUnavailable) continue;
      const fallbackBuy = instrumentMarket(result, spread.buy_exchange, spread.buy_market_type);
      const fallbackSell = instrumentMarket(result, spread.sell_exchange, spread.sell_market_type);
      const buyRaw = spread.buy_raw_symbol || fallbackBuy?.raw_symbol || result.symbol;
      const sellRaw = spread.sell_raw_symbol || fallbackSell?.raw_symbol || result.symbol;
      const leg1 = {
        exchange: spread.buy_exchange,
        market_type: spread.buy_market_type,
        symbol: pairSpreadSymbol(spread.buy_exchange, buyRaw, result.symbol),
        dex: spread.buy_dex ?? (fallbackBuy ? marketDex(fallbackBuy) : null) ?? undefined,
      };
      const leg2 = {
        exchange: spread.sell_exchange,
        market_type: spread.sell_market_type,
        symbol: pairSpreadSymbol(spread.sell_exchange, sellRaw, result.symbol),
        dex: spread.sell_dex ?? (fallbackSell ? marketDex(fallbackSell) : null) ?? undefined,
      };
      const cleanLeg1 = { ...leg1, dex: normalizeLegDex(leg1) };
      const cleanLeg2 = { ...leg2, dex: normalizeLegDex(leg2) };
      const id = buildCompareItemId(cleanLeg1, cleanLeg2, 1);
      if (chosen.some((it) => it.id === id)) continue;
      chosen.push({
        id,
        leg1: cleanLeg1,
        leg2: cleanLeg2,
        leg2_multiplier: 1,
        leg1_raw_symbol: buyRaw,
        leg2_raw_symbol: sellRaw,
        leg1_price_multiplier: spread.buy_price_multiplier ?? fallbackBuy?.symbol_alias_price_multiplier ?? 1,
        leg2_price_multiplier: spread.sell_price_multiplier ?? fallbackSell?.symbol_alias_price_multiplier ?? 1,
        leg1_contract_size_multiplier: spread.buy_contract_size_multiplier ?? fallbackBuy?.contract_size_multiplier ?? undefined,
        leg2_contract_size_multiplier: spread.sell_contract_size_multiplier ?? fallbackSell?.contract_size_multiplier ?? undefined,
        reversed: false,
        visible: true,
        color: "",
      });
      if (chosen.length >= MAX_COMPARE_ITEMS) break;
    }
    if (chosen.length < 2) {
      message.warning("请至少选择 2 条有效差价路线进行对比");
      return;
    }
    const url = new URL(window.location.href);
    url.search = "";
    encodeCompareConfigToSearchParams(url.searchParams, {
      items: assignCompareColors(chosen),
      hours: 24,
      intervalSeconds: 60,
      layout: "overlay",
      scale: "abs",
      showDiffAB: false,
    });
    window.history.pushState({}, "", `${url.pathname}${url.search}${url.hash}`);
    window.dispatchEvent(new Event("taoli1:navigate"));
  };

  const openPairSpread = (spread: InstrumentSpreadComparison) => {
    if (!result) return;
    const url = new URL(window.location.href);
    url.searchParams.set("page", "pair-monitor");
    url.searchParams.delete("symbol");
    const fallbackBuyMarket = instrumentMarket(result, spread.buy_exchange, spread.buy_market_type);
    const fallbackSellMarket = instrumentMarket(result, spread.sell_exchange, spread.sell_market_type);
    const legs = [
      {
        exchange: spread.buy_exchange,
        marketType: spread.buy_market_type,
        rawSymbol: spread.buy_raw_symbol || fallbackBuyMarket?.raw_symbol || result.symbol,
        dex: spread.buy_dex ?? (fallbackBuyMarket ? marketDex(fallbackBuyMarket) : null),
        priceMultiplier: spread.buy_price_multiplier ?? fallbackBuyMarket?.symbol_alias_price_multiplier ?? 1,
        contractSizeMultiplier: spread.buy_contract_size_multiplier ?? fallbackBuyMarket?.contract_size_multiplier ?? null
      },
      {
        exchange: spread.sell_exchange,
        marketType: spread.sell_market_type,
        rawSymbol: spread.sell_raw_symbol || fallbackSellMarket?.raw_symbol || result.symbol,
        dex: spread.sell_dex ?? (fallbackSellMarket ? marketDex(fallbackSellMarket) : null),
        priceMultiplier: spread.sell_price_multiplier ?? fallbackSellMarket?.symbol_alias_price_multiplier ?? 1,
        contractSizeMultiplier: spread.sell_contract_size_multiplier ?? fallbackSellMarket?.contract_size_multiplier ?? null
      }
    ];
    legs.forEach((leg, index) => {
      const key = index + 1;
      url.searchParams.set(`leg${key}_exchange`, leg.exchange);
      url.searchParams.set(`leg${key}_market_type`, leg.marketType);
      url.searchParams.set(`leg${key}_symbol`, pairSpreadSymbol(leg.exchange, leg.rawSymbol, result.symbol));
      url.searchParams.set(`leg${key}_raw_symbol`, leg.rawSymbol);
      url.searchParams.set(`leg${key}_price_multiplier`, String(leg.priceMultiplier));
      if (leg.contractSizeMultiplier !== null) {
        url.searchParams.set(`leg${key}_contract_size_multiplier`, String(leg.contractSizeMultiplier));
      } else {
        url.searchParams.delete(`leg${key}_contract_size_multiplier`);
      }
      if (leg.dex) {
        url.searchParams.set(`leg${key}_dex`, leg.dex);
      } else {
        url.searchParams.delete(`leg${key}_dex`);
      }
    });
    url.searchParams.set("leg2_multiplier", "1");
    url.searchParams.set("hours", "4");
    url.searchParams.set("interval_seconds", "60");
    url.searchParams.delete("interval_minutes");
    window.open(url.toString(), "_blank", "noopener,noreferrer");
  };

  const openTriage = (spread: InstrumentSpreadComparison) => {
    if (!result || switchingInstrument) return;
    navigateToTriage(buildInstrumentSpreadTriageQuery(result.symbol, spread, result));
  };

  useEffect(() => {
    if (!astroSpread) return;
    let active = true;
    void getArbMvpStatus().then(status => { if (active) setArbStatus(status); }).catch(() => {});
    return () => { active = false; };
  }, [astroSpread]);

  const closeAstroPreview = () => {
    if (!astroSubmitLoading) resetAstroPreview();
  };

  const openAstroPreview = async (
    spread: InstrumentSpreadComparison,
    reversed = false
  ) => {
    if (!result || switchingInstrument || astroSubmitLoading) return;
    const selectedSpread = reversed ? reverseInstrumentSpread(result, spread) : spread;
    if (!selectedSpread) {
      message.error("无法读取反向路线的最新盘口，请刷新后重试");
      return;
    }
    const requestId = ++astroPreviewRequestIdRef.current;
    astroSubmitRequestIdRef.current += 1;
    const symbol = result.symbol;
    setAstroSymbol(symbol);
    setAstroSpread(selectedSpread);
    setAstroReversed(reversed);
    setCardTarget("astro");
    setArbStatus(null);
    astroSizingRef.current = {};
    arbSizingRef.current = {};
    setAstroPlan(null);
    setFuturesPreviewSelection(null);
    setReadyPreviewTarget(null);
    setAstroPreviewError("");
    setAstroSubmitResult(null);
    setAstroSubmitError("");
    setAstroPreviewLoading(true);
    try {
      const plan = await previewInstrumentAstroPair(astroRoute(symbol, selectedSpread));
      if (requestId !== astroPreviewRequestIdRef.current) return;
      setAstroPlan(plan);
      if (plan.pair) {
        setReadyPreviewTarget("astro");
        astroSizingForm.setFieldsValue({
          max_trade_usdt: planNumber(plan, "maxTradeUSDT", 10),
          leverage: planNumber(plan, "leverage", 1),
          min_notional: planNumber(plan, "minNotional", 10),
          max_notional: planNumber(plan, "maxNotional", 10),
          open_enabled: plan.pair.status === true && plan.pair.disableOpen !== true,
          card_variant: plan.card_variant ?? "both",
          save_as_default: false
        });
      }
    } catch (exc) {
      if (requestId !== astroPreviewRequestIdRef.current) return;
      setAstroPreviewError(exc instanceof Error ? exc.message : String(exc));
    } finally {
      if (requestId === astroPreviewRequestIdRef.current) {
        setAstroPreviewLoading(false);
      }
    }
  };

  const changeCardTarget = async (target: CardTarget, futuresCardType?: AstroFuturesCardType) => {
    if (astroSubmitLoading || (!futuresCardType && target === cardTarget) || !astroSpread) return;
    const currentSizing = futuresCardType ? astroSizingForm.getFieldsValue(true) : undefined;
    if (!astroPreviewLoading && readyPreviewTarget === cardTarget && astroPlan?.pair) {
      const sizing = astroSizingForm.getFieldsValue(["max_trade_usdt", "leverage", "min_notional", "max_notional"]);
      if (cardTarget === "astro") astroSizingRef.current = sizing;
      else arbSizingRef.current = sizing;
    }
    const requestId = ++astroPreviewRequestIdRef.current;
    setCardTarget(target);
    setFuturesPreviewSelection(futuresCardType ? {
      type: futuresCardType,
      canUseFf: (astroPlan ? astroPlan.can_use_ff : futuresPreviewSelection?.canUseFf) === true
    } : null);
    setAstroPlan(null);
    setReadyPreviewTarget(null);
    setAstroPreviewLoading(true);
    setAstroPreviewError("");
    setAstroSubmitError("");
    setAstroSubmitResult(null);
    try {
      const plan = await previewInstrumentAstroPair(astroRoute(astroSymbol, astroSpread), target, {}, futuresCardType);
      if (requestId !== astroPreviewRequestIdRef.current) return;
      setAstroPlan(plan);
      if (plan.can_submit) setFuturesPreviewSelection(null);
      if (plan.pair) {
        setReadyPreviewTarget(target);
        if (target === "astro") {
          astroSizingForm.setFieldsValue({
            max_trade_usdt: planNumber(plan, "maxTradeUSDT", 10),
            leverage: planNumber(plan, "leverage", 1),
            min_notional: planNumber(plan, "minNotional", 10),
            max_notional: planNumber(plan, "maxNotional", 10),
            open_enabled: plan.pair.status === true && plan.pair.disableOpen !== true,
            card_variant: plan.card_variant ?? "both",
            save_as_default: false,
            ...(currentSizing ?? astroSizingRef.current)
          });
        } else {
          astroSizingForm.setFieldsValue({
            max_trade_usdt: Number(plan.pair.maxPositionUsd ?? arbStatus?.default_max_position_usd ?? 100),
            leverage: Number((plan.pair.legA as {leverage?: number})?.leverage ?? 1),
            min_notional: Number(plan.pair.minOrderUsd), max_notional: Number(plan.pair.maxOrderUsd),
            open_enabled: false, card_variant: "both", save_as_default: false,
            ...arbSizingRef.current
          });
        }
      }
    } catch (exc) {
      if (requestId === astroPreviewRequestIdRef.current) setAstroPreviewError(exc instanceof Error ? exc.message : String(exc));
    } finally {
      if (requestId === astroPreviewRequestIdRef.current) setAstroPreviewLoading(false);
    }
  };

  const submitAstroCard = async () => {
    if (astroSubmitLoading || astroPreviewLoading || readyPreviewTarget !== cardTarget || (submission.required && !submission.confirmed)) return;
    const previewRequestId = astroPreviewRequestIdRef.current;
    if (
      !astroSymbol
      || !astroSpread
      || !astroPlan?.pair || !astroPlan.can_submit
      || astroPlan.source_open_spread_pct === null
    ) return;
    const requestId = ++astroSubmitRequestIdRef.current;
    setAstroSubmitLoading(true);
    setAstroSubmitError("");
    try {
      const sizing = await astroSizingForm.validateFields();
      if (previewRequestId !== astroPreviewRequestIdRef.current) return;
      if (cardTarget === "arb_live") {
        const confirmed = await new Promise<boolean>((resolve) => {
          Modal.confirm({ title: `将在 arb-mvp live（主网）上架卡片 ${String(astroPlan?.pair?.name ?? "")}，不会下单`,
            okText: "确认上架", cancelText: "取消", onOk: () => resolve(true), onCancel: () => resolve(false) });
        });
        if (!confirmed || requestId !== astroSubmitRequestIdRef.current) return;
      }
      const payload = {
        ...sizing, target: cardTarget, futures_card_type: previewFuturesType(astroPlan, cardTarget),
        ...(submission.confirmed ? { confirm_paused_ff_override: true } : {}),
        ...(cardTarget !== "astro" ? { open_enabled: false } : {})
      };

      const next = await createInstrumentAstroCard(
        astroRoute(astroSymbol, astroSpread),
        astroPlan.source_open_spread_pct,
        payload
      );
      if (requestId !== astroSubmitRequestIdRef.current) return;
      setAstroSubmitResult(next);
      if (next.status === "created" || next.status === "updated") {
        message.success(next.message);
      } else if (next.status === "failed") {
        message.error(next.message);
      } else {
        message.warning(next.message);
      }
    } catch (exc) {
      if (requestId !== astroSubmitRequestIdRef.current) return;
      const text = exc instanceof Error ? exc.message : String(exc);
      setAstroSubmitError(text);
      message.error(text);
    } finally {
      if (requestId === astroSubmitRequestIdRef.current) {
        setAstroSubmitLoading(false);
      }
    }
  };

  const spreadColumns: ColumnsType<InstrumentSpreadRow> = [
    {
      title: "差价类型",
      dataIndex: "opportunity_type",
      width: "10.5%",
      sorter: true,
      render: (_, spread) => {
        const muteMatch = spreadMuteMatchById.get(spread.id);
        return (
          <div className="instrument-spread-type-cell">
            <SpreadTypeTag spread={spread} />
            {spread.price_scale_anomaly ? (
              <Tag
                color="error"
                data-testid="instrument-scale-anomaly-tag"
                title={spread.price_scale_reason || "归一化价格量级异常，已禁用建卡"}
              >
                量级异常{spread.price_scale_ratio ? ` (${spread.price_scale_ratio.toFixed(spread.price_scale_ratio >= 10 ? 0 : 1)}×)` : ""}
              </Tag>
            ) : null}
            {muteMatch ? (
              <Tag className={`instrument-muted-inline-tag is-${muteMatch.scope}`} data-testid="instrument-muted-row-tag">
                {muteMatch.label}
              </Tag>
            ) : null}
          </div>
        );
      }
    },
    {
      title: "买入市场",
      key: "buy_market",
      width: "10.5%",
      sorter: true,
      render: (_, spread) => {
        const exactLeg = result ? exactSpreadMarket(result, spread.buy_exchange, spread.buy_market_type, spread.buy_raw_symbol, spread.buy_dex) : null;
        const aliasBadge = formatAliasOriginalBadge(exactLeg?.symbol_alias_original_symbol, result?.symbol);
        return (
          <div
            className="instrument-market-cell"
            title={`价格倍率 ${spread.buy_price_multiplier ?? 1}x · 数量乘数 ${spread.buy_contract_size_multiplier ?? "-"} · ${spread.buy_is_estimated ? "预估行情" : "非预估行情"} · 来源 ${spread.buy_data_source ?? "未提供"}`}
          >
            <Space size={4} wrap>
              <Typography.Text strong>{exchangeLabels[spread.buy_exchange] ?? spread.buy_exchange}</Typography.Text>
              <MarketTypeTag value={spread.buy_market_type} />
              {aliasBadge ? <Tag className="instrument-alias-badge" data-testid="instrument-alias-badge">{aliasBadge}</Tag> : null}
            </Space>
            {spread.buy_raw_symbol ? <span>{spread.buy_dex ? `DEX ${spread.buy_dex} · ` : ""}{spread.buy_raw_symbol}</span> : null}
            <span className="instrument-spread-market-note">价格倍率 {spread.buy_price_multiplier ?? 1}×{spread.buy_is_estimated ? " · 预估行情" : ""}</span>
          </div>
        );
      }
    },
    {
      title: <span className="instrument-spread-column-title">买入 Ask<small>盘口卖一 · 归一价格</small></span>,
      dataIndex: "buy_ask",
      width: "15.5%",
      align: "right",
      render: (_, spread) => (
        <SpreadQuoteCell
          spread={spread}
          side="buy"
          market={result ? exactSpreadMarket(result, spread.buy_exchange, spread.buy_market_type, spread.buy_raw_symbol, spread.buy_dex) : null}
        />
      )
    },
    {
      title: "卖出市场",
      key: "sell_market",
      width: "10.5%",
      sorter: true,
      render: (_, spread) => {
        const exactLeg = result ? exactSpreadMarket(result, spread.sell_exchange, spread.sell_market_type, spread.sell_raw_symbol, spread.sell_dex) : null;
        const aliasBadge = formatAliasOriginalBadge(exactLeg?.symbol_alias_original_symbol, result?.symbol);
        return (
          <div
            className="instrument-market-cell"
            title={`价格倍率 ${spread.sell_price_multiplier ?? 1}x · 数量乘数 ${spread.sell_contract_size_multiplier ?? "-"} · ${spread.sell_is_estimated ? "预估行情" : "非预估行情"} · 来源 ${spread.sell_data_source ?? "未提供"}`}
          >
            <Space size={4} wrap>
              <Typography.Text strong>{exchangeLabels[spread.sell_exchange] ?? spread.sell_exchange}</Typography.Text>
              <MarketTypeTag value={spread.sell_market_type} />
              {aliasBadge ? <Tag className="instrument-alias-badge" data-testid="instrument-alias-badge">{aliasBadge}</Tag> : null}
            </Space>
            {spread.sell_raw_symbol ? <span>{spread.sell_dex ? `DEX ${spread.sell_dex} · ` : ""}{spread.sell_raw_symbol}</span> : null}
            <span className="instrument-spread-market-note">价格倍率 {spread.sell_price_multiplier ?? 1}×{spread.sell_is_estimated ? " · 预估行情" : ""}</span>
          </div>
        );
      }
    },
    {
      title: <span className="instrument-spread-column-title">卖出 Bid<small>盘口买一 · 归一价格</small></span>,
      dataIndex: "sell_bid",
      width: "15.5%",
      align: "right",
      render: (_, spread) => (
        <SpreadQuoteCell
          spread={spread}
          side="sell"
          market={result ? exactSpreadMarket(result, spread.sell_exchange, spread.sell_market_type, spread.sell_raw_symbol, spread.sell_dex) : null}
        />
      )
    },
    {
      title: <span className="instrument-spread-column-title">开仓价差<small>卖 Bid − 买 Ask</small></span>,
      dataIndex: "executable_spread_pct",
      width: "8.5%",
      align: "right",
      sorter: true,
      render: (value: number, spread) => spread.quoteUnavailable ? "—" : (
        <div
          className={`instrument-spread-value instrument-spread-open-pill instrument-rate-${tone(value)}`}
          title={`买入 Ask ${price(spread.buy_ask)} · 卖出 Bid ${price(spread.sell_bid)}；未扣手续费及滑点`}
        >
          <strong>{signedPct(value)}</strong>
          <small>{spread.reference_only ? "参考价差，非成交报价" : "买 Ask → 卖 Bid"}</small>
        </div>
      )
    },
    {
      title: <span className="instrument-spread-column-title">平仓价差<small>卖 Ask − 买 Bid</small></span>,
      dataIndex: "close_spread_pct",
      width: "8%",
      align: "right",
      sorter: true,
      render: (value: number, spread) => spread.quoteUnavailable ? "—" : (
        <div
          className="instrument-spread-value instrument-spread-close-value"
          title={`买入 Bid ${price(spread.buy_bid)} · 卖出 Ask ${price(spread.sell_ask)}；非平仓净收益，未扣手续费及滑点`}
        >
          <strong>{signedPct(value)}</strong>
          <small>买 Bid → 卖 Ask</small>
        </div>
      )
    },
    {
      title: <span className="instrument-spread-column-title">24h 最大/最小价差<small>同分钟收盘价 · 预估</small></span>,
      key: "max_spread_24h",
      width: "11.5%",
      align: "right",
      sorter: true,
      render: (_, spread) => {
        if (spread.quoteUnavailable) return "—";
        const history = statistics?.spreads?.[spread.id];
        const maximum = history?.max_spread_pct ?? null;
        const minimum = history?.min_spread_pct ?? null;
        const valueText = (value: number | null) => value == null
          ? statisticsLoading ? "加载中" : "-"
          : `≈ ${signedPct(value)}`;
        const issue = historyIssueText(history?.error);
        const coverageText = history?.point_count
          ? `${history.complete ? "完整24h" : "部分样本"} · ${history.point_count} 点`
          : issue ?? (history ? "暂无共同样本" : "暂无历史样本");
        const historyDetails = `当前买卖方向近24小时，同一分钟收盘价按价格倍率归一后计算最大值和最小值；不是历史买一卖一可成交价差，未扣手续费及滑点。${history ? `对齐 ${history.point_count} / 1440 点；覆盖 ${fullTime(history.first_seen_at)} 至 ${fullTime(history.last_seen_at)}` : ""}`;
        const tooltip = [history?.error || statisticsError, historyDetails].filter(Boolean).join("；");
        return (
          <div className="instrument-spread-range" title={tooltip}>
            <div className={`instrument-spread-range-row instrument-rate-${tone(maximum)}`}>
              <span>最大</span>
              <strong>{valueText(maximum)}</strong>
            </div>
            <div className={`instrument-spread-range-row instrument-rate-${tone(minimum)}`}>
              <span>最小</span>
              <strong>{valueText(minimum)}</strong>
            </div>
            <small>{coverageText}</small>
            {history?.point_count && issue ? <>
              <small className="instrument-history-warning">{issue} · 已保留有效样本</small>
              <small>样本截至 {fullTime(history.last_seen_at)}</small>
            </> : null}
            {history?.max_at || history?.min_at ? (
              <small>峰值 {history?.max_at ? dayjs(history.max_at).format("MM-DD HH:mm") : "-"} · 谷值 {history?.min_at ? dayjs(history.min_at).format("MM-DD HH:mm") : "-"}</small>
            ) : null}
          </div>
        );
      }
    },
    {
      title: "操作",
      key: "action",
      width: "9.5%",
      render: (_, spread) => {
        const blocker = pairSpreadBlocker(spread);
        const buyVenueKey = formatVenueKey(spread.buy_exchange, spread.buy_dex, spread.buy_raw_symbol);
        const sellVenueKey = formatVenueKey(spread.sell_exchange, spread.sell_dex, spread.sell_raw_symbol);
        const venueOptions = Array.from(new Set([buyVenueKey, sellVenueKey]));
        const hasHlSubDex = venueOptions.some((key) => key.startsWith("hyperliquid:"));
        const mutePopoverContent = (
          <div className="instrument-quick-mute-menu">
            <div className="instrument-quick-mute-group">
              <span className="instrument-quick-mute-title">仅对 {result?.base ?? "当前标的"} 屏蔽</span>
              <div className="instrument-quick-mute-btns">
                {venueOptions.map((venueKey) => (
                  <button
                    key={`sym-${venueKey}`}
                    type="button"
                    className="instrument-mute-pill is-symbol"
                    disabled={Boolean(muteBusyKey)}
                    onClick={() => void handleQuickMute("symbol", venueKey)}
                  >
                    仅本币屏蔽 {formatVenueShort(venueKey)}
                  </button>
                ))}
                {hasHlSubDex ? (
                  <button
                    type="button"
                    className="instrument-mute-pill is-symbol"
                    disabled={Boolean(muteBusyKey)}
                    onClick={() => void handleQuickMute("symbol", "hyperliquid")}
                  >
                    仅本币屏蔽 hl 整所
                  </button>
                ) : null}
              </div>
            </div>
            <div className="instrument-quick-mute-group">
              <span className="instrument-quick-mute-title">全局屏蔽（不中断采集）</span>
              <div className="instrument-quick-mute-btns">
                {venueOptions.map((venueKey) => (
                  <button
                    key={`global-${venueKey}`}
                    type="button"
                    className="instrument-mute-pill is-global"
                    disabled={Boolean(muteBusyKey)}
                    onClick={() => void handleQuickMute("global", venueKey)}
                  >
                    全局屏蔽 {formatVenueShort(venueKey)}
                  </button>
                ))}
                {hasHlSubDex ? (
                  <button
                    type="button"
                    className="instrument-mute-pill is-global"
                    disabled={Boolean(muteBusyKey)}
                    onClick={() => void handleQuickMute("global", "hyperliquid")}
                  >
                    全局屏蔽 hl 整所
                  </button>
                ) : null}
              </div>
            </div>
            <div className="instrument-quick-mute-group">
              <span className="instrument-quick-mute-title">仅本页临时隐藏（不写黑名单）</span>
              <div className="instrument-quick-mute-btns">
                {venueOptions.map((venueKey) => (
                  <button
                    key={`temp-${venueKey}`}
                    type="button"
                    className="instrument-mute-pill is-temp"
                    onClick={() => toggleTempHideVenue(venueKey)}
                  >
                    临时隐藏 {formatVenueShort(venueKey)}
                  </button>
                ))}
              </div>
            </div>
          </div>
        );
        const fwdRouteKey = result
          ? buildCanonicalRouteKey(buildInstrumentSpreadTriageQuery(result.symbol, spread, result))
          : "";
        const revRouteKey = fwdRouteKey && result
          ? buildCanonicalRouteKey({
              symbol: result.symbol,
              buy_exchange: spread.sell_exchange,
              buy_market_type: spread.sell_market_type,
              buy_raw_symbol: spread.sell_raw_symbol,
              buy_hl_dex: spread.sell_dex,
              sell_exchange: spread.buy_exchange,
              sell_market_type: spread.buy_market_type,
              sell_raw_symbol: spread.buy_raw_symbol,
              sell_hl_dex: spread.buy_dex
            })
          : "";
        const resolveSpreadQcState = (rk: string) => {
          if (!rk) return undefined;
          if (routeLockVersion >= 0 && isRouteLockedUnknown(rk)) return "unknown" as const;
          if (routeLockVersion >= 0 && isRouteInFlight(rk)) return "creating" as const;
          return qcStateByKey[rk];
        };
        const fwdState = resolveSpreadQcState(fwdRouteKey);
        const revState = resolveSpreadQcState(revRouteKey);
        return (
          <div className="instrument-spread-actions">
            <span
              title={
                spread.price_scale_anomaly
                  ? spread.price_scale_reason || "归一化价格量级异常，已禁用建卡防错仓"
                  : spread.quoteUnavailable
                    ? "行情暂不可用，等待刷新"
                    : spread.astro_blocker
                      ? `${spread.astro_blocker}；点击将校验并按暂停态安全处理`
                      : "一键直接创建暂停态 Astro 卡（不弹窗，如需调参或选 arb 请点下方「调参」）"
              }
            >
              <Button
                className="instrument-spread-action-primary"
                size="small"
                type="primary"
                icon={fwdState === "created" || fwdState === "unknown" ? undefined : <PlusOutlined />}
                loading={fwdState === "creating"}
                disabled={spread.quoteUnavailable || switchingInstrument || Boolean(spread.price_scale_anomaly) || fwdState === "creating"}
                data-testid={`instrument-spread-create-${spread.id}`}
                onClick={() => void handleQuickCreateSpread(spread, false)}
              >
                {fwdState === "creating"
                  ? "建卡中…"
                  : fwdState === "created"
                    ? "✓ 已建"
                    : fwdState === "unknown"
                      ? "待核对"
                      : "建卡"}
              </Button>
            </span>
            <span title={spread.quoteUnavailable ? "行情暂不可用，等待刷新" : "跳到半自动一屏研判台评估盘口、防雷并生成暂停态 Astro 草案"}>
              <Button
                className="instrument-spread-action-triage"
                size="small"
                icon={<RadarChartOutlined />}
                aria-label={`一屏研判 ${result?.symbol ?? ""} ${spread.id}`}
                data-testid={`instrument-spread-triage-${spread.id}`}
                disabled={!result || spread.quoteUnavailable || switchingInstrument}
                onClick={() => openTriage(spread)}
              >
                研判台
              </Button>
            </span>
            <div className="instrument-spread-action-sub">
              <span title={spread.quoteUnavailable ? "行情暂不可用，等待刷新" : blocker ?? "在价差查询查看走势图"}>
                <Button
                  aria-label={`价差查询 ${result?.symbol ?? ""} ${spread.id}`}
                  size="small"
                  icon={<LineChartOutlined />}
                  disabled={spread.quoteUnavailable || Boolean(blocker)}
                  onClick={() => openPairSpread(spread)}
                />
              </span>
              <span
                title={
                  spread.price_scale_anomaly
                    ? spread.price_scale_reason || "归一化价格量级异常，已禁用反向建卡防错仓"
                    : spread.quoteUnavailable
                      ? "行情暂不可用，等待刷新"
                      : "交换买卖方向，一键直接创建反向暂停态 Astro 卡"
                }
              >
                <Button
                  size="small"
                  icon={revState === "created" || revState === "unknown" ? undefined : <SwapOutlined />}
                  loading={revState === "creating"}
                  disabled={spread.quoteUnavailable || switchingInstrument || Boolean(spread.price_scale_anomaly) || revState === "creating"}
                  data-testid={`instrument-spread-reverse-create-${spread.id}`}
                  onClick={() => void handleQuickCreateSpread(spread, true)}
                >
                  {revState === "creating"
                    ? "建卡中…"
                    : revState === "created"
                      ? "✓ 已建"
                      : revState === "unknown"
                        ? "待核对"
                        : "反向"}
                </Button>
              </span>
            </div>
            <div className="instrument-spread-action-sub">
              <Dropdown
                trigger={["click"]}
                placement="bottomRight"
                disabled={spread.quoteUnavailable || switchingInstrument || Boolean(spread.price_scale_anomaly)}
                menu={{
                  items: [
                    {
                      key: "custom-fwd",
                      label: "自定义参数（正向 · 可选 arb）",
                      onClick: () => void openAstroPreview(spread, false)
                    },
                    {
                      key: "custom-rev",
                      label: "自定义参数（反向 · 可选 arb）",
                      onClick: () => void openAstroPreview(spread, true)
                    }
                  ]
                }}
              >
                <Button
                  size="small"
                  title="打开原弹窗自定义仓位、选 FR/FF 或 arb 执行器"
                  icon={<SettingOutlined />}
                  aria-label={`自定义调参 ${result?.symbol ?? ""} ${spread.id}`}
                  data-testid={`instrument-spread-custom-${spread.id}`}
                  disabled={spread.quoteUnavailable || switchingInstrument || Boolean(spread.price_scale_anomaly)}
                />
              </Dropdown>
              <Popover
                trigger="click"
                placement="bottomRight"
                open={openMuteMenuRowId === spread.id}
                onOpenChange={(open) => setOpenMuteMenuRowId(open ? spread.id : null)}
                content={mutePopoverContent}
              >
                <Button
                  className="instrument-spread-action-mute"
                  size="small"
                  icon={<StopOutlined />}
                  aria-label={`快速屏蔽 ${result?.symbol ?? ""} ${spread.id}`}
                  data-testid={`instrument-spread-mute-${spread.id}`}
                  disabled={!result || spread.quoteUnavailable || switchingInstrument}
                >
                  屏蔽
                </Button>
              </Popover>
            </div>
          </div>
        );
      }
    }
  ];

  const trendColumns = useMemo<ColumnsType<SymbolSpreadQueryResult["series"][number]>>(() => [
    { title: "交易所", dataIndex: "exchange", render: (value: string) => exchangeLabels[value] ?? value },
    {
      title: "最新价差",
      key: "current",
      align: "right",
      render: (_, series) => signedPct(series.current?.spread_pct ?? latestSpreadPoint(series.points)?.spread_pct)
    },
    { title: "最高", dataIndex: ["spread_pct", "max"], align: "right", render: (value) => signedPct(value) },
    { title: "最低", dataIndex: ["spread_pct", "min"], align: "right", render: (value) => signedPct(value) },
    { title: "均值", dataIndex: ["spread_pct", "mean"], align: "right", render: (value) => signedPct(value) },
    { title: "点数", dataIndex: "point_count", align: "right", width: 90 }
  ], []);

  return (
    <div className="page instrument-lookup-page">
      <section className="instrument-query-card">
        <div className="instrument-heading">
          <div>
            <div className="instrument-title-line">
              <Typography.Title level={2}>标的查询</Typography.Title>
              <Tooltip title="诊断口径：账户数据未接入 · 未发送探测订单 · 当前仅依据公开市场数据判断">
                <button type="button" className="instrument-info-trigger" aria-label="诊断口径"><InfoCircleOutlined /></button>
              </Tooltip>
            </div>
            <Typography.Text type="secondary">{result ? `${result.base} / ${result.quote}` : "跨交易所市场总览"}</Typography.Text>
          </div>
          <div className="instrument-search-tools">
            <Input
              aria-label="查询标的"
              value={query}
              onChange={(event) => setQuery(event.target.value)}
              onPressEnter={() => void runLookup(query)}
              prefix={<SearchOutlined />}
              placeholder="BTC 或 BTCUSDT"
              disabled={loading}
            />
            <Button type="primary" icon={<SearchOutlined />} loading={loading} onClick={() => void runLookup(query)}>查询</Button>
            <Button
              icon={<SaveOutlined />}
              aria-label="保存当前标的"
              disabled={!result || loading || normalizeSymbol(query) !== result.symbol || savedSymbols.includes(result.symbol)}
              onClick={saveCurrentSymbol}
            >
              保存
            </Button>
            <Button
              icon={<PushpinOutlined />}
              loading={watchSaving}
              disabled={!result || loading}
              onClick={() => void addCurrentSymbolToWatch()}
            >
              加入浮窗
            </Button>
            <Button title="立即刷新" aria-label="立即刷新" icon={<ReloadOutlined spin={refreshing} />} disabled={!activeSymbol || loading} onClick={() => void runLookup(activeSymbol, true)} />
            <Space size={6}><Switch size="small" checked={autoRefresh} onChange={setAutoRefresh} /><Typography.Text type="secondary">自动刷新</Typography.Text></Space>
          </div>
        </div>

        {savedSymbols.length > 0 ? (
          <div className="instrument-saved-symbols">
            <Typography.Text type="secondary">已保存</Typography.Text>
            <div className="instrument-saved-symbol-list">
              {savedSymbols.map((symbol) => (
                <div className="instrument-saved-symbol" key={symbol}>
                  <Button size="small" type="text" disabled={loading} onClick={() => void runLookup(symbol)}>
                    {symbol}
                  </Button>
                  <Button
                    size="small"
                    type="text"
                    title={`移除 ${symbol}`}
                    aria-label={`移除已保存标的 ${symbol}`}
                    icon={<CloseOutlined />}
                    onClick={() => removeSavedSymbol(symbol)}
                  />
                </div>
              ))}
            </div>
          </div>
        ) : null}

        <div className="instrument-diagnostic-scope instrument-visually-hidden" role="note">
          <strong>诊断口径</strong>
          <span>账户数据未接入 · 未发送探测订单 · 当前仅依据公开市场数据判断</span>
        </div>

        <section className="instrument-summary-band">
          <div><span>规范标的</span><strong>{result?.symbol ?? "-"}</strong></div>
          <div><span>覆盖交易所</span><strong>{result ? `${result.exchange_count} / ${result.exchanges.length}` : "-"}</strong></div>
          <div><span>市场</span><strong>{result ? `${marketCounts.spot} 现货 · ${marketCounts.future} 永续` : "-"}</strong></div>
          <div><span>价格区间</span><strong>{summaryAmbiguous ? "先选择底层资产" : result?.price_scale_conflict && !result?.outlier_markets?.length ? "量级冲突待核验" : priceRange ? `${price(priceRange.min)} - ${price(priceRange.max)}` : "-"}</strong></div>
          <div><span>最大现永基差</span><strong className={`instrument-rate-${tone(strongestBasis?.value ?? null)}`}>{result?.price_scale_conflict && !result?.outlier_markets?.length ? "量级冲突待核验" : strongestBasis ? `${signedPct(strongestBasis.value)} · ${exchangeLabels[strongestBasis.exchange]}` : "-"}</strong></div>
          <div><span>快照时间</span><strong>{fullTime(result?.observed_at)}</strong></div>
          <div><span>合约 / 流通市值</span><strong>{capRatio === null ? "-" : `≈${multiple(capRatio)}`}</strong></div>
          <div><span>合约 / 现货</span><strong>{multiple(spotRatio)}</strong></div>
          {result && !summaryAmbiguous ? <Popover trigger="click" placement="bottomRight" content={<div className="instrument-ratio-source">
            <span>合约 24h {compactUsdt(volumes.future.included ? volumes.future.amount : null)} · {volumes.future.included}/{volumes.future.total} 市场{volumes.future.estimated ? " · 含预估" : ""}{volumes.future.aliases ? ` · ${volumes.future.aliases} 个别名未计` : ""}</span>
            <span>现货 24h {compactUsdt(volumes.spot.included ? volumes.spot.amount : null)} · {volumes.spot.included}/{volumes.spot.total} 市场{volumes.spot.estimated ? " · 含预估" : ""}{volumes.spot.aliases ? ` · ${volumes.spot.aliases} 个别名未计` : ""}</span>
            {result.identity_ambiguous ? <span>同名资产尚未绑定流通市值来源，暂不计算市值比例。</span> : <>
            {marketCap && marketCap.candidates?.length > 1 ? <Select
              size="small"
              aria-label="选择 CoinGecko 币种"
              placeholder="选择 CoinGecko 币种"
              value={marketCap.selected_id ?? undefined}
              loading={marketCapLoading}
              options={marketCap.candidates.map((coin) => ({ value: coin.id, label: `${coin.name} (${coin.symbol}${coin.market_cap_rank ? ` #${coin.market_cap_rank}` : ""})` }))}
              onChange={(coinId) => void loadMarketCap(result.base, coinId)}
            /> : null}
            <span>
              流通市值 {marketCapLoading && !marketCap?.market_cap_usd ? "加载中" : compactUsd(marketCap?.market_cap_usd)}
              {marketCapLoading && marketCap?.market_cap_usd ? " · 更新中" : ""}
              {selectedCoin ? ` · ${selectedCoin.name}` : ""}
              {marketCap?.updated_at ? ` · ${fullTime(marketCap.updated_at)}` : ""}
              {marketCap?.status === "source_error" || (!marketCapLoading && !marketCap) ? " · CoinGecko 暂不可用" : ""}
              {marketCap?.status === "not_found" ? " · CoinGecko 无匹配" : ""}
              {marketCap?.status === "unavailable" ? " · CoinGecko 未提供市值" : ""}
            </span>
            {(marketCap?.status === "source_error" || (!marketCapLoading && !marketCap)) ? (
              <Button size="small" type="text" title="重试市值查询" aria-label="重试市值查询" icon={<ReloadOutlined />}
                onClick={() => void loadMarketCap(result.base, marketCap?.selected_id ?? undefined)} />
            ) : null}
            <span>市值为 USD，成交额为 USDT；比值按近似平价计算</span>
            </>}
          </div>}>
            <Button type="link" size="small" className="instrument-source-trigger">来源与口径</Button>
          </Popover> : null}
        </section>

      </section>

      {error ? <Alert type="error" showIcon message={error} /> : null}
      {result?.identity_ambiguous ? <Space wrap style={{ marginBottom: 12 }}>
        <Typography.Text>底层资产</Typography.Text>
        <Select aria-label="选择底层资产" value={selectedAsset} style={{ minWidth: 220 }}
          options={[{ value: "", label: "显示全部资产分组" }, ...(result.asset_groups ?? []).filter((group) => group.asset_id).map((group) => ({ value: group.asset_id!, label: group.display_name }))]}
          onChange={(value) => { setStatisticsState(null); setTrendCache({}); setTrendOpen(false); void runLookup(result.symbol, false, value || null); }} />
      </Space> : null}
      {result?.identity_ambiguous ? <Alert type="warning" showIcon message="同名代码包含不同底层资产，已分别核验并禁止跨资产同币配对。"
        description={`${result.asset_groups?.map((group) => `${group.display_name}（${group.market_ids.length} 个市场）`).join("；")}。${summaryAmbiguous ? "请先选择底层资产，再查看汇总价格和成交额比例。" : ""}`} /> : null}
      {result && result.exchange_count === 0 ? <Alert type="warning" showIcon message={`当前聚合行情中没有 ${result.symbol} 的精确匹配数据`} /> : null}

      {marketRows.length || orderedInstrumentSpreads.length || (result && result.exchange_count > 0) || spotTransferMarkets.length || currentTradeStatus?.index_compositions?.length ? (
        <nav className="instrument-section-nav" aria-label="标的页内导航">
          {[
            { id: "instrument-spreads", label: `跨市场差价 ${visibleInstrumentSpreads.length}`, visible: orderedInstrumentSpreads.length > 0 },
            { id: "instrument-markets", label: `市场明细 ${visibleMarketRows.length}`, visible: marketRows.length > 0 },
            { id: "instrument-trend", label: "走势", visible: Boolean(result && result.exchange_count > 0) },
            { id: "instrument-transfers", label: `充提通道 ${spotTransferMarkets.length}`, visible: spotTransferMarkets.length > 0 },
            { id: "instrument-index", label: `指数成分 ${currentTradeStatus?.index_compositions?.length ?? 0}`, visible: Boolean(currentTradeStatus?.index_compositions?.length) }
          ].filter((item) => item.visible).map((item) => (
            <a key={item.id} href={`#${item.id}`} onClick={(event) => {
              event.preventDefault();
              document.getElementById(item.id)?.scrollIntoView({ behavior: "smooth", block: "start" });
            }}>{item.label}</a>
          ))}
        </nav>
      ) : null}

      {orderedInstrumentSpreads.length > 0 ? (
        <section id="instrument-spreads" className="instrument-market-table">
          <div className="instrument-section-head instrument-spread-head">
            <div>
              <Typography.Title level={4}>跨市场差价</Typography.Title>
              <Typography.Text type="secondary">按可成交盘口及价格倍率归一计算；未扣手续费及滑点，每组保留较优方向。≈ 表示预估数据，结算时间为北京时间。</Typography.Text>
            </div>
            <Space size={[10, 4]} wrap className="instrument-spread-filters">
              <Tooltip title={spreadOrderFixed ? "行情继续更新，已有市场组保持位置；行情暂缺时保留占位，恢复后原位更新；新市场组追加末尾。解除后恢复实时排序。" : "固定当前排列顺序，避免行情刷新时行位置跳动；价格、资费和成交额继续更新。"}>
                <Button
                  icon={<PushpinOutlined />}
                  type={spreadOrderFixed ? "primary" : "default"}
                  aria-label={spreadOrderFixed ? "解除固定" : "固定排序"}
                  aria-pressed={spreadOrderFixed}
                  onClick={() => setSpreadOrderLock(spreadOrderFixed || !result ? null : {
                    symbol: result.symbol,
                    rows: sortedInstrumentSpreads
                  })}
                >
                  {spreadOrderFixed ? "解除固定" : "固定排序"}
                </Button>
              </Tooltip>
              <AutoComplete
                className="instrument-spread-exchange-search"
                value={spreadExchangeSearch}
                options={spreadExchangeOptions}
                onChange={setSpreadExchangeSearch}
                allowClear
              >
                <Input
                  aria-label="搜索差价交易所"
                  prefix={<SearchOutlined />}
                  placeholder="搜索交易所（买入或卖出）"
                />
              </AutoComplete>
              <Typography.Text type="secondary">屏蔽类型</Typography.Text>
              {spreadTypeFilterOptions.map((option) => (
                <Checkbox
                  key={option.value}
                  checked={hiddenSpreadTypeSet.has(option.value)}
                  onChange={(event) => setSpreadTypeHidden(option.value, event.target.checked)}
                >
                  {option.label}
                </Checkbox>
              ))}
              <Checkbox
                checked={showMutedSpreads}
                data-testid="instrument-show-muted-toggle"
                onChange={(event) => setShowMutedSpreads(event.target.checked)}
              >
                临时看已屏蔽 ({mutedSpreadCount})
              </Checkbox>
              <Tag>{visibleInstrumentSpreads.length} / {orderedInstrumentSpreads.length} 组</Tag>
              {visibleInstrumentSpreads.some((spread) => spread.quoteUnavailable) ? (
                <Tag color="warning">{visibleInstrumentSpreads.filter((spread) => spread.quoteUnavailable).length} 组行情暂缺</Tag>
              ) : null}
            </Space>
          </div>
          {mergedAliasBadges.length > 0 ? (
            <div className="instrument-alias-strip" data-testid="instrument-alias-strip">
              {mergedAliasBadges.map((item) => (
                <Tag key={item.key} className="instrument-alias-badge">已自动并入同标的别名：{item.label}</Tag>
              ))}
            </div>
          ) : null}
          {scaleAnomalySpreadCount > 0 || (result?.outlier_markets?.length ?? 0) > 0 ? (
            <div className="instrument-scale-anomaly-banner" data-testid="instrument-scale-anomaly-banner" role="alert">
              <div className="instrument-scale-anomaly-text">
                <strong>⚠ 检测到 {result?.outlier_markets?.length ? `${result.outlier_markets.length} 个量级异常市场` : "量级冲突"}：</strong>
                {result?.outlier_markets?.length ? (
                  <span>
                    {result.outlier_markets.map((o) => {
                      const vk = formatVenueKey(o.exchange, o.dex, o.raw_symbol);
                      return `${formatVenueShort(vk)} ${price(o.mid_price)}（${o.diagnosis}）`;
                    }).join("；")}
                  </span>
                ) : (
                  <span>两家市场归一化价格差超过 2.0×，无法凭中位数判定哪家离群，已默认折叠。</span>
                )}
                {scaleAnomalySpreadCount > 0 ? (
                  <span> · {showScaleAnomalies ? `已展开 ${scaleAnomalySpreadCount} 组异常差价（已禁建卡）` : `已折叠 ${scaleAnomalySpreadCount} 组异常差价`}</span>
                ) : null}
              </div>
              <div className="instrument-scale-anomaly-actions">
                {scaleAnomalySpreadCount > 0 ? (
                  <Button
                    size="small"
                    data-testid="instrument-scale-anomaly-toggle"
                    onClick={() => setShowScaleAnomalies((prev) => !prev)}
                  >
                    {showScaleAnomalies ? `收起异常 (${scaleAnomalySpreadCount})` : `展开查看 (${scaleAnomalySpreadCount})`}
                  </Button>
                ) : null}
                {(result?.outlier_markets ?? []).map((o) => {
                  const vk = formatVenueKey(o.exchange, o.dex, o.raw_symbol);
                  const alreadyMuted = getVenuePillMuteState(vk).status !== "none";
                  if (alreadyMuted) return null;
                  return (
                    <Button
                      key={`outlier-mute-${o.market_id}`}
                      size="small"
                      danger
                      disabled={Boolean(muteBusyKey)}
                      onClick={() => void handleQuickMute("symbol", vk)}
                    >
                      本币屏蔽 {formatVenueShort(vk)}
                    </Button>
                  );
                })}
              </div>
            </div>
          ) : null}
          <div className="instrument-mute-bar" data-testid="instrument-mute-bar">
            <div className="instrument-mute-bar-pills">
              <span className="instrument-mute-bar-label">⊘ 屏蔽所：</span>
              {currentSymbolVenueKeys.length === 0 ? (
                <span className="instrument-mute-bar-empty">暂无覆盖市场</span>
              ) : (
                currentSymbolVenueKeys.map((venueKey) => {
                  const pillState = getVenuePillMuteState(venueKey);
                  const shortLabel = formatVenueShort(venueKey);
                  if (pillState.status === "none") {
                    const isSubDex = venueKey.startsWith("hyperliquid:");
                    return (
                      <Popover
                        key={`pill-${venueKey}`}
                        trigger="click"
                        placement="bottomLeft"
                        open={openVenuePillKey === venueKey}
                        onOpenChange={(open) => setOpenVenuePillKey(open ? venueKey : null)}
                        content={
                          <div className="instrument-pill-popover" data-testid={`instrument-pill-menu-${venueKey}`}>
                            <div className="instrument-pill-popover-title">屏蔽 {shortLabel}</div>
                            <button
                              type="button"
                              className="instrument-pill-pop-item"
                              disabled={Boolean(muteBusyKey)}
                              onClick={() => void handleQuickMute("symbol", venueKey)}
                            >
                              <span className="is-symbol-text">仅对 {result?.base ?? "本币"} 屏蔽</span>
                              <small>云同步</small>
                            </button>
                            <button
                              type="button"
                              className="instrument-pill-pop-item"
                              disabled={Boolean(muteBusyKey)}
                              onClick={() => void handleQuickMute("global", venueKey)}
                            >
                              <span className="is-global-text">全局屏蔽 {isSubDex ? shortLabel : "此所"}</span>
                              <small>不中断采集</small>
                            </button>
                            {isSubDex ? (
                              <button
                                type="button"
                                className="instrument-pill-pop-item"
                                disabled={Boolean(muteBusyKey)}
                                onClick={() => void handleQuickMute("global", "hyperliquid")}
                              >
                                <span className="is-global-text">全局屏蔽 hl 整所</span>
                                <small>不中断采集</small>
                              </button>
                            ) : null}
                            <button
                              type="button"
                              className="instrument-pill-pop-item"
                              onClick={() => toggleTempHideVenue(venueKey)}
                            >
                              <span>仅本页临时隐藏</span>
                              <small>不入黑名单</small>
                            </button>
                          </div>
                        }
                      >
                        <button
                          type="button"
                          className="instrument-venue-pill"
                          data-testid={`instrument-venue-pill-${venueKey}`}
                        >
                          {shortLabel}
                        </button>
                      </Popover>
                    );
                  }
                  const prefix = pillState.status === "global" ? "全局" : pillState.status === "symbol" ? "本币" : "临时";
                  const chipKey = pillState.item ? muteItemKey(pillState.item) : `temp-${venueKey}`;
                  const displayVenue = pillState.viaWholeHl ? "hl整所" : shortLabel;
                  return (
                    <button
                      key={`pill-${venueKey}`}
                      type="button"
                      className={`instrument-mute-pill is-${pillState.status} is-strike`}
                      data-testid={pillState.viaWholeHl ? `instrument-mute-chip-${chipKey}-${venueKey}` : `instrument-mute-chip-${chipKey}`}
                      disabled={pillState.item ? muteBusyKey === chipKey : false}
                      onClick={() => {
                        if (pillState.status === "temp") {
                          const targetRule = pillState.viaWholeHl ? "hyperliquid" : venueKey;
                          toggleTempHideVenue(targetRule);
                        } else if (pillState.item) {
                          void handleQuickUnmute(pillState.item);
                        }
                      }}
                      title={pillState.viaWholeHl ? "当前受 hl 整所屏蔽覆盖，点击将解除整所屏蔽（影响全部 HL 子 DEX）" : "点击立即恢复"}
                    >
                      <span className="instrument-mute-strike-text">{prefix} {displayVenue}</span>
                      <b>×</b>
                    </button>
                  );
                })
              )}
              {activeMuteChips.symbolMutes
                .filter((item) => !isExchangeSymbolMuteItem(item))
                .map((item) => {
                  const key = muteItemKey(item);
                  const label = item.scope === "symbol"
                    ? `整币 ${item.symbol}`
                    : `${formatVenueShort(item.buy_exchange)}${item.both_directions ? "↔" : "→"}${formatVenueShort(item.sell_exchange)}${item.both_directions ? "" : "（单向）"}`;
                  return (
                    <button
                      key={key}
                      type="button"
                      className="instrument-mute-pill is-symbol is-strike"
                      data-testid={`instrument-mute-chip-${key}`}
                      disabled={muteBusyKey === key}
                      onClick={() => void handleQuickUnmute(item)}
                      title="点击一键解除此屏蔽（云端同步）"
                    >
                      <span className="instrument-mute-strike-text">{label}</span>
                      <b>×</b>
                    </button>
                  );
                })}
            </div>
            <div className="instrument-mute-bar-right">
              {tempHiddenVenues.length > 0 || activeMuteChips.symbolMutes.length > 0 || relevantGlobalMutesForCurrentBar.length > 0 ? (
                relevantGlobalMutesForCurrentBar.length > 0 ? (
                  <Popover
                    trigger="click"
                    placement="bottomRight"
                    open={restoreMenuOpen}
                    onOpenChange={setRestoreMenuOpen}
                    content={
                      <div className="instrument-pill-popover" data-testid="instrument-restore-popover">
                        <div className="instrument-pill-popover-title">选择「全部恢复」范围（ESC 取消零副作用）</div>
                        {tempHiddenVenues.length > 0 || activeMuteChips.symbolMutes.length > 0 ? (
                          <button
                            type="button"
                            className="instrument-pill-pop-item"
                            onClick={() => void handleRestoreScopedMutes(false)}
                          >
                            <span className="is-symbol-text">仅恢复本币 / 临时</span>
                            <small>保留全局</small>
                          </button>
                        ) : null}
                        <button
                          type="button"
                          className="instrument-pill-pop-item"
                          onClick={() => void handleRestoreScopedMutes(true)}
                        >
                          <span className="is-global-text">连同相关全局恢复 ({relevantGlobalMutesForCurrentBar.length})</span>
                          <small>不含整所</small>
                        </button>
                        <button
                          type="button"
                          className="instrument-pill-pop-item"
                          onClick={() => setRestoreMenuOpen(false)}
                        >
                          <span>取消（不做更改）</span>
                        </button>
                      </div>
                    }
                  >
                    <button
                      type="button"
                      className="instrument-mute-restore-btn"
                      data-testid="instrument-mute-restore-all"
                      disabled={Boolean(muteBusyKey)}
                    >
                      全部恢复
                    </button>
                  </Popover>
                ) : (
                  <button
                    type="button"
                    className="instrument-mute-restore-btn"
                    data-testid="instrument-mute-restore-all"
                    disabled={Boolean(muteBusyKey)}
                    onClick={() => void handleRestoreScopedMutes(false)}
                  >
                    全部恢复
                  </button>
                )
              ) : null}
              <Button
                size="small"
                data-testid="instrument-global-mute-manage-btn"
                onClick={() => setGlobalMuteDrawerOpen(true)}
              >
                全局管理 ({triageMutes.length})
              </Button>
            </div>
          </div>
          {selectedCompareKeys.length > 0 ? (
            <div
              data-testid="instrument-compare-bar"
              style={{
                display: "flex",
                alignItems: "center",
                justifyContent: "space-between",
                gap: 8,
                padding: "6px 10px",
                marginBottom: 8,
                borderRadius: 8,
                border: "1px solid rgba(37, 99, 235, 0.35)",
                background: "rgba(37, 99, 235, 0.08)",
                fontSize: 12,
              }}
            >
              <span>
                已勾选 {selectedCompareKeys.length} / {MAX_COMPARE_ITEMS} 条差价路线
                {selectedCompareKeys.length < 2 ? "（再选至少 1 条即可对比）" : ""}
              </span>
              <Space size={6}>
                <Button size="small" onClick={() => setSelectedCompareKeys([])}>清空</Button>
                <Button
                  size="small"
                  type="primary"
                  data-testid="instrument-compare-jump-btn"
                  disabled={selectedCompareKeys.length < 2}
                  onClick={openSelectedCompare}
                >
                  对比已选 ({selectedCompareKeys.length}) →
                </Button>
              </Space>
            </div>
          ) : null}
          <Table<InstrumentSpreadRow>
            className="instrument-spread-table"
            tableLayout="fixed"
            rowKey={spreadGroupKey}
            rowSelection={{
              selectedRowKeys: selectedCompareKeys,
              columnWidth: 34,
              onChange: (keys) => {
                setSelectedCompareKeys(keys.slice(0, MAX_COMPARE_ITEMS).map(String));
              },
              getCheckboxProps: (spread) => {
                const key = spreadGroupKey(spread);
                const checked = selectedCompareKeys.includes(key);
                return {
                  disabled: Boolean(spread.quoteUnavailable) || (!checked && selectedCompareKeys.length >= MAX_COMPARE_ITEMS),
                };
              },
            }}
            rowClassName={(spread) => {
              const classes: string[] = [];
              if (spreadMuteMatchById.get(spread.id)) classes.push("instrument-spread-row-muted");
              if (spread.price_scale_anomaly) classes.push("instrument-spread-row-anomaly");
              return classes.join(" ");
            }}
            columns={spreadColumns.map((column) => {
              const key = (column.key ?? ("dataIndex" in column ? column.dataIndex : undefined)) as SpreadSortKey;
              return column.sorter ? {
                ...column,
                key,
                sorter: !spreadOrderFixed,
                sortOrder: !spreadOrderFixed && spreadSort?.key === key ? spreadSort.order : null
              } : column;
            })}
            onChange={(_, __, sorter) => {
              if (spreadOrderFixed || Array.isArray(sorter)) return;
              const key = sorter.columnKey as SpreadSortKey;
              setSpreadSort(sorter.order && key in spreadComparators ? { key, order: sorter.order } : null);
            }}
            dataSource={visibleInstrumentSpreads}
            pagination={false}
            size="small"
          />
        </section>
      ) : null}

      {marketRows.length > 0 ? (
        <section id="instrument-markets" className="instrument-market-table instrument-exact-markets">
          <div className="instrument-section-head">
            <div>
              <Typography.Title level={4}>市场明细</Typography.Title>
              <Typography.Text type="secondary">逐个原始市场展示；盘口深度与公开交易限制来自独立诊断</Typography.Text>
            </div>
            <Space size={[8, 4]} wrap>
              <Segmented<MarketDensity> size="small" aria-label="市场明细密度" value={marketDensity}
                options={[{ label: "紧凑", value: "compact" }, { label: "完整", value: "full" }]}
                onChange={(value) => { setMarketDensity(value); saveLayoutPreference("instrument-market-density", value); }} />
              <Segmented<"all" | MarketType> size="small" value={tradeMarketTypeFilter}
                options={[{ label: "全部", value: "all" }, { label: "现货", value: "spot" }, { label: "永续", value: "future" }]}
                onChange={setTradeMarketTypeFilter} />
              <Segmented<"all" | "blocked" | "unknown"> size="small" value={tradeAvailabilityFilter}
                options={[{ label: "全部状态", value: "all" }, { label: "有限制", value: "blocked" }, { label: "未知", value: "unknown" }]}
                onChange={setTradeAvailabilityFilter} />
              <Space size={5}><Switch size="small" checked={tradeOnlyIssues} onChange={setTradeOnlyIssues} /><Typography.Text>只看异常</Typography.Text></Space>
              <Tag>{instrumentMarkets.length} 个行情市场</Tag>
            </Space>
          </div>
          {currentTradeStatusError ? <Alert type="warning" showIcon
            message={currentTradeStatus ? "市场诊断刷新失败；显示上次诊断" : "市场诊断失败；行情仍可查看"}
            description={currentTradeStatusError} /> : null}
          {currentTradeStatus && Object.keys(currentTradeStatus.errors).length ? <Alert type="warning" showIcon
            message={Object.keys(currentTradeStatus.errors).length + " 个市场诊断降级"}
            description={Object.entries(currentTradeStatus.errors).map(([key, value]) => key + ": " + value).join(" | ")} /> : null}
          <div className={"instrument-market-data-list" + (marketDensity === "compact" ? " instrument-market-compact-list" : "")} role="table" aria-label="精确行情市场">
            <div className={"instrument-market-data-head" + (marketDensity === "compact" ? " instrument-market-compact-head" : "")} role="row">
              {marketDensity === "compact" ? <>
                <span role="columnheader">市场</span><span role="columnheader">Bid / Ask</span><span role="columnheader">24h 成交额</span><span role="columnheader">资金费率 / 周期</span><span role="columnheader">0.1% 买 / 卖深度</span><span role="columnheader">交易限制</span>
              </> : <><span>市场身份</span><span>行情 Bid / Ask</span><span>成交额</span><span>资金费率</span><span>盘口深度</span><span>交易限制</span></>}
            </div>
            {visibleMarketRows.map(({ quote, diagnostic }) => {
              const market = quote ?? diagnostic!;
              const rowIdentity = `${quote ? "quote" : "diagnostic"}:${exactMarketKey(market) ?? JSON.stringify([market.exchange, market.market_type, market.raw_symbol, market.dex])}`;
              const occurrence = marketRowKeys.get(rowIdentity) ?? 0;
              marketRowKeys.set(rowIdentity, occurrence + 1);
              return <InstrumentMarketRow key={`${rowIdentity}:${occurrence}`} quote={quote} diagnostic={diagnostic}
                compact={marketDensity === "compact"} statistics={statistics} statisticsLoading={statisticsLoading} statisticsError={statisticsError}
                diagnosticsLoading={diagnosticsLoading} currentTradeStatus={currentTradeStatus} currentTradeStatusError={currentTradeStatusError}
                watch={diagnostic ? tradeWatchFor(diagnostic) : undefined}
                watchSaving={Boolean(diagnostic && tradeWatchSaving === tradeMarketKey(diagnostic))}
                onToggleWatch={() => { if (diagnostic) void toggleTradeWatch(diagnostic); }} />;
            })}
            {visibleMarketRows.length === 0 ? <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description="当前筛选下没有市场" /> : null}
          </div>
        </section>
      ) : null}
      {result && result.exchange_count > 0 ? (
        <section id="instrument-trend" className={`instrument-trend-section ${trendOpen ? "instrument-trend-open" : ""}`}>
          <div className="instrument-section-head">
            <Space size={10}>
              <LineChartOutlined />
              <Typography.Title level={4}>走势与价差</Typography.Title>
            </Space>
            <Button
              icon={trendOpen ? <DownOutlined /> : <RightOutlined />}
              onClick={() => setTrendOpen((value) => !value)}
            >
              {trendOpen ? "收起" : "展开"}
            </Button>
          </div>
          {trendOpen ? (
            <div className="instrument-trend-content">
              <div className="instrument-trend-toolbar">
                <Segmented<MarketType>
                  value={trendType}
                  options={[
                    { label: `现货 ${marketCounts.spot}`, value: "spot", disabled: marketCounts.spot === 0 },
                    { label: `永续 ${marketCounts.future}`, value: "future", disabled: marketCounts.future === 0 }
                  ]}
                  onChange={setTrendType}
                />
                <Segmented<number>
                  value={trendHours}
                  options={[{ label: "24 小时", value: 24 }, { label: "7 天", value: 168 }, { label: "30 天", value: 720 }]}
                  onChange={setTrendHours}
                />
                <Button
                  title="刷新走势"
                  aria-label="刷新走势"
                  icon={<ReloadOutlined />}
                  disabled={trendState.loading}
                  onClick={() => setTrendCache((current) => {
                    const next = { ...current };
                    delete next[trendKey];
                    return next;
                  })}
                />
              </div>
              {trendState.error ? <Alert type="warning" showIcon message={trendState.error} /> : null}
              {trendState.result?.warnings.length ? <Alert type="warning" showIcon message={trendState.result.warnings.join("；")} /> : null}
              {trendState.loading ? <div className="instrument-trend-loading"><Spin /></div> : <InstrumentPriceChart result={trendState.result} />}
              {trendState.result ? (
                <Table
                  rowKey="exchange"
                  className="instrument-spread-table"
                  columns={trendColumns}
                  dataSource={trendState.result.series}
                  pagination={false}
                  size="small"
                  scroll={{ x: 680 }}
                />
              ) : null}
            </div>
          ) : null}
        </section>
      ) : null}

      {spotTransferMarkets.length ? (
        <section id="instrument-transfers" className="instrument-market-table instrument-transfer-status">
          <div className="instrument-section-head instrument-collapse-head">
            <div>
              <Typography.Title level={4}>
                <button type="button" className="instrument-collapse-trigger" aria-label="现货充提通道" aria-expanded={transferOpen} aria-controls="instrument-transfers-content"
                  onClick={() => { const next = !transferOpen; setTransferOpen(next); saveLayoutPreference("instrument-transfer-open", String(next)); }}>
                  {transferOpen ? <DownOutlined /> : <RightOutlined />} 现货充提通道
                </button>
              </Typography.Title>
              <Typography.Text type="secondary">每条网络独立展示，不合并为“部分开放”</Typography.Text>
            </div>
            <Tag>{spotTransferMarkets.length} 个现货市场</Tag>
          </div>
          {transferOpen ? <div id="instrument-transfers-content" className="instrument-transfer-grid" role="table" aria-label="现货逐链充提状态">
            <div className="instrument-transfer-grid-head" role="row">
              <span>交易所</span>
              <span>资产</span>
              <span>网络</span>
              <span>充币</span>
              <span>提币</span>
              <span>数据来源</span>
              <span>更新时间</span>
            </div>
            {spotTransferMarkets.flatMap((market) => {
              const transfer = market.spot_transfer;
              const networks = transfer?.networks.length
                ? transfer.networks
                : [{ network: "未返回链列表", deposit_enabled: null, withdraw_enabled: null }];
              const sourceDetail = transfer?.error || transfer?.note || transfer?.source || "没有可公开核验的逐链状态";
              return networks.map((network, index) => (
                <div
                  className={`instrument-transfer-grid-row${index === 0 ? " instrument-transfer-grid-row-start" : ""}`}
                  key={`${tradeMarketKey(market)}:${network.network}:${index}`}
                  role="row"
                >
                  <div data-label="交易所" role="cell">
                    <strong>{exchangeLabels[market.exchange] ?? market.exchange}</strong>
                    <span>{market.raw_symbol}</span>
                  </div>
                  <div data-label="资产" role="cell"><strong>{transfer?.asset ?? "-"}</strong></div>
                  <div data-label="网络" role="cell"><strong>{network.network}</strong></div>
                  <div data-label="充币" role="cell"><TransferNetworkState value={network.deposit_enabled} /></div>
                  <div data-label="提币" role="cell"><TransferNetworkState value={network.withdraw_enabled} /></div>
                  <div data-label="数据来源" role="cell">
                    <span title={sourceDetail}>{transfer?.source || sourceDetail}</span>
                  </div>
                  <div data-label="更新时间" role="cell">
                    <span title={fullTime(transfer?.observed_at)}>{ageText(transfer?.observed_at)}</span>
                  </div>
                </div>
              ));
            })}
          </div> : null}
        </section>
      ) : null}

      {currentTradeStatus?.index_compositions?.length ? (
        <section id="instrument-index" className="instrument-market-table instrument-index-compositions">
          <div className="instrument-section-head instrument-collapse-head">
            <div>
              <Typography.Title level={4}>
                <button type="button" className="instrument-collapse-trigger" aria-label="合约指数成分" aria-expanded={indexOpen} aria-controls="instrument-index-content"
                  onClick={() => { const next = !indexOpen; setIndexOpen(next); saveLayoutPreference("instrument-index-open", String(next)); }}>
                  {indexOpen ? <DownOutlined /> : <RightOutlined />} 合约指数成分
                </button>
              </Typography.Title>
              <Typography.Text type="secondary">按合约交易所分组；仅展示官方接口真实返回</Typography.Text>
            </div>
            <Tag>
              {currentTradeStatus.index_compositions.length} 个合约 · {currentTradeStatus.index_compositions.reduce((total, item) => total + item.components.length, 0)} 个成分
            </Tag>
          </div>
          {indexOpen ? <div id="instrument-index-content" className="instrument-index-card-grid">
            {currentTradeStatus.index_compositions.map((composition) => (
              <article
                className="instrument-index-card"
                key={`${composition.exchange}:${composition.market_type}:${composition.dex ?? ""}:${composition.raw_symbol}`}
              >
                <div className="instrument-index-card-title">
                  <div>
                    <strong>{exchangeLabels[composition.exchange] ?? composition.exchange} · {composition.symbol.replace(/USDT$/, "")}</strong>
                    <span>{marketTypeLabel(composition.market_type)} · {composition.dex ? `DEX ${composition.dex} · ` : ""}{composition.market_type} / {composition.dex ? `${composition.dex} / ` : ""}{composition.raw_symbol}</span>
                  </div>
                  <div className="instrument-index-price">
                    <span>加权指数</span>
                    <b>{composition.index_price === null ? "未返回" : price(composition.index_price)}</b>
                  </div>
                </div>
                <div className="instrument-index-source">指数来源：{composition.source}</div>
                <div className="instrument-index-component-head">
                  <span>占比</span><span>价格</span><span>来源 / 原始符号</span>
                </div>
                {composition.components.length ? composition.components.map((component, index) => (
                  <div className="instrument-index-component-row" key={`${component.source_exchange}:${component.raw_symbol}:${index}`}>
                    <strong>{weightPct(component.weight)}</strong>
                    <strong>{component.price === null ? "未返回" : price(component.price)}</strong>
                    <span>
                      <b>{exchangeLabels[component.source_exchange] ?? component.source_exchange} · {component.market_type ? marketTypeLabel(component.market_type) : "未返回"}</b>
                      <small>{component.raw_symbol}</small>
                    </span>
                  </div>
                )) : (
                  <div className="instrument-index-empty" title={composition.error || composition.note || undefined}>
                    {composition.status === "error" ? "查询失败" : "未返回"}
                  </div>
                )}
                <div className="instrument-index-card-foot">
                  <span>权重 <b>{weightPct(composition.weight_total)}</b></span>
                  <span title={fullTime(composition.observed_at)}>更新 {ageText(composition.observed_at)}</span>
                </div>
              </article>
            ))}
          </div> : null}
        </section>
      ) : null}

      <AstroCardCreateModal
        astroSpread={astroSpread}
        astroSymbol={astroSymbol}
        astroReversed={astroReversed}
        astroPlan={astroPlan}
        futuresPreviewSelection={futuresPreviewSelection}
        astroPreviewLoading={astroPreviewLoading}
        astroPreviewError={astroPreviewError}
        astroSubmitLoading={astroSubmitLoading}
        submission={submission}
        changeFuturesCardType={type => void changeCardTarget("astro", type)}
        astroSubmitError={astroSubmitError}
        astroSizingForm={astroSizingForm}
        cardTarget={cardTarget}
        arbStatus={arbStatus}
        readyPreviewTarget={readyPreviewTarget}
        selectedCardVariant={selectedCardVariant}
        closeAstroPreview={closeAstroPreview}
        submitAstroCard={submitAstroCard}
        changeCardTarget={changeCardTarget}
      />
      <AstroDraftDrawer
        open={qcDrawer.open}
        dossier={qcDrawer.dossier}
        initialDraft={qcDrawer.initialDraft}
        initialBrakeReasons={qcDrawer.brakeReasons}
        onClose={() => setQcDrawer({ open: false, dossier: null, initialDraft: null, brakeReasons: [] })}
      />
      <Drawer
        title={`全局屏蔽与黑名单管理（共 ${triageMutes.length} 项）`}
        open={globalMuteDrawerOpen}
        width={460}
        onClose={() => setGlobalMuteDrawerOpen(false)}
        data-testid="instrument-global-mute-drawer"
      >
        <Space direction="vertical" size={14} style={{ width: "100%" }}>
          <div>
            <Typography.Text strong style={{ display: "block", marginBottom: 6 }}>
              按交易所 / HL 子 DEX 快速全局屏蔽（不中断行情采集；标的查询默认隐藏，可勾临时查看）
            </Typography.Text>
            <Space size={[6, 6]} wrap>
              {Array.from(
                new Set([
                  ...GLOBAL_MUTE_QUICK_VENUES,
                  ...currentSymbolVenueKeys.filter((vk) => vk.includes(":"))
                ])
              ).map((venueKey) => {
                const matchedItem = triageMutes.find(
                  (m) => isExchangeMuteItem(m) && (m.exchange || m.buy_exchange || "").trim().toLowerCase() === venueKey
                );
                const isDefault = defaultExcludedExchanges.includes(venueKey);
                const shortLabel = formatVenueShort(venueKey);
                return matchedItem ? (
                  <Button
                    key={`gm-${venueKey}`}
                    size="small"
                    type="primary"
                    danger
                    ghost
                    disabled={Boolean(muteBusyKey)}
                    onClick={() => void handleQuickUnmute(matchedItem)}
                  >
                    已屏蔽 {shortLabel} ×
                  </Button>
                ) : (
                  <Button
                    key={`gm-${venueKey}`}
                    size="small"
                    danger={!isDefault}
                    disabled={isDefault || Boolean(muteBusyKey)}
                    onClick={() => void handleQuickMute("global", venueKey)}
                  >
                    {isDefault ? `${shortLabel} (默认排除)` : `+ 全局屏蔽 ${shortLabel}`}
                  </Button>
                );
              })}
            </Space>
            {defaultExcludedExchanges.length > 0 ? (
              <Typography.Text type="secondary" style={{ display: "block", marginTop: 6, fontSize: 12 }}>
                服务端默认排除：{defaultExcludedExchanges.join("、")}
              </Typography.Text>
            ) : null}
          </div>

          <div>
            <Typography.Text strong style={{ display: "block", marginBottom: 6 }}>
              当前全部云端屏蔽规则（{triageMutes.length}）
            </Typography.Text>
            {triageMutes.length === 0 ? (
              <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description="暂无云端屏蔽项" />
            ) : (
              <div className="instrument-drawer-mute-list">
                {triageMutes.map((item) => {
                  const key = muteItemKey(item);
                  const isGlobal = isExchangeMuteItem(item);
                  const isExSym = isExchangeSymbolMuteItem(item);
                  const title = isGlobal
                    ? formatVenueShort((item.exchange || item.buy_exchange || "").toLowerCase())
                    : isExSym
                      ? `${item.symbol} · ${formatVenueShort(exchangeSymbolMuteVenue(item))}`
                      : item.scope === "symbol"
                        ? item.symbol
                        : `${item.symbol} · ${formatVenueShort(item.buy_exchange)}${item.both_directions ? "↔" : "→"}${formatVenueShort(item.sell_exchange)}`;
                  return (
                    <div key={`dr-${key}`} className="instrument-drawer-mute-item">
                      <div className="instrument-drawer-mute-meta">
                        <Tag color={isGlobal ? "red" : "orange"} style={{ marginInlineEnd: 0 }}>
                          {isGlobal ? "全局" : isExSym ? "本币所" : item.scope === "symbol" ? "整币" : item.both_directions ? "双向路线" : "单向路线"}
                        </Tag>
                        <strong>{title}</strong>
                        <small>{item.until ? `至 ${dayjs(item.until).format("MM-DD HH:mm")}` : "永久"}</small>
                      </div>
                      <Button
                        size="small"
                        danger
                        type="link"
                        disabled={muteBusyKey === key}
                        onClick={() => void handleQuickUnmute(item)}
                      >
                        解除
                      </Button>
                    </div>
                  );
                })}
              </div>
            )}
          </div>
        </Space>
      </Drawer>
    </div>
  );
}
