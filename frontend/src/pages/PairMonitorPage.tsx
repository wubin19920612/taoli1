import { PairTemplateCard, type TemplateDexSelection } from "../components/pairTemplate/PairTemplateCard";
import type { TemplateLines } from "../components/pairTemplate/recommend";
import {
  chartData, compactLegLabel, exactAt, formatAxisPct, fundingSourceLabel, latestAt, latestWithin, legPremiumPlainText, MAX_CHART_HOURS,
  readoutVerdict, thresholdMetric, utcMs, utcSeconds,
  type BaselinePoint, type ValuePoint
} from "../components/pairChartV2/data";
import {
  hasStoredPremiumComparePreference, readExpandLegPremiums, readPremiumCompareEnabled, readShowPremiumDiff,
  readSplitFundingRates, readVersion, writeExpandLegPremiums, writePremiumCompareEnabled, writeShowPremiumDiff,
  writeSplitFundingRates, writeVersion, type ChartVersion
} from "../components/pairChartV2/storage";
import { redirectToLogin } from "../api/auth";
import {
  DeleteOutlined,
  LineChartOutlined,
  ReloadOutlined,
  PushpinOutlined,
  SaveOutlined,
  SearchOutlined,
  SwapOutlined
} from "@ant-design/icons";
import {
  Alert,
  Button,
  Form,
  Input,
  InputNumber,
  Modal,
  Segmented,
  Select,
  Space,
  Spin,
  Switch,
  Table,
  Tabs,
  Tag,
  Tooltip,
  Typography,
  message
} from "antd";
import type { TabsProps } from "antd";
import type { ColumnsType } from "antd/es/table";
import { Suspense, lazy, useCallback, useEffect, useMemo, useRef, useState, type MouseEvent as ReactMouseEvent, type ReactNode } from "react";
import {
  assignCompareColors,
  clampCompareHours,
  decodeCompareConfigFromSearchParams,
  encodeCompareConfigToSearchParams,
  presetToCompareItem,
} from "../components/pairCompare/math";
import { MAX_COMPARE_ITEMS, type CompareItem, type CompareUrlConfig } from "../components/pairCompare/types";
import "../components/pairCompare/pairCompare.css";

const PairComparePanel = lazy(() =>
  import("../components/pairCompare/PairComparePanel").then((m) => ({ default: m.PairComparePanel }))
);
import { formatPriceRatio, pairUsesRatio, priceRatio, ratioChartPoints } from "../utils/pairRatio";
import { BUILTIN_HYPERLIQUID_ALIAS_GROUPS, normalizeAliasLookupToken, symbolEquivalentBases } from "../utils/symbolAliases";
import dayjs from "dayjs";
import utc from "dayjs/plugin/utc";

import {
  ApiError,
  deletePairSpreadPreset,
  getCurrentPremiumIndex,
  getPairSpreadFundingRecordStatus,
  listHyperliquidMarkets,
  listPairSpreadPresets,
  mergePairSpreadPresets,
  queryPairSpread,
  queryPairSpreadDiagnostics,
  queryPairSpreadFundingHistory,
  queryPremiumIndex,
  startPairSpreadFundingRecord,
  stopPairSpreadFundingRecord,
  upsertPairSpreadPreset
} from "../api/client";
import type {
  MarketType,
  PairSpreadFundingRecordRequest,
  PairSpreadFundingRecordStatus,
  PairSpreadFundingPoint,
  PairSpreadDiagnosticEvent,
  PairSpreadDiagnosticResult,
  PairSpreadDiagnosticRule,
  PairSpreadCurrentLeg,
  PairSpreadLegQuery,
  PairSpreadHourlyVolumePoint,
  PairSpreadOpenInterestPoint,
  PairSpreadPoint,
  PairSpreadPreset,
  PairSpreadPriceField,
  PairSpreadQueryResult,
  PairSpreadRealtimeFundingPoint,
  HyperliquidDexMarket,
  PremiumIndexCurrentSnapshot,
  PremiumIndexPoint,
  PremiumIndexQueryResult
} from "../api/types";
import { resolveHistoryIntervalSeconds } from "../constants/queryLimits";
import { QuoteAgeTag } from "../components/QuoteAgeTag";
import { PairSummaryCards } from "../components/pairSummary/PairSummaryCards";
import { RangeBacktestPanel } from "../components/RangeBacktestPanel";
import { PairChartV2, type PairChartV2Controls } from "../components/pairChartV2/PairChartV2";
import type { RangeBacktestRange } from "../api/rangeBacktest";
import { addFloatingWatchPair } from "../utils/floatingWatch";
import { buildTimeScale } from "../utils/chartTimeScale";
import { startAdaptivePoll } from "../utils/pageVisibility";

dayjs.extend(utc);

type PairSpreadFormValues = {
  leg1_exchange: string;
  leg1_market_type: MarketType;
  leg1_dex: string;
  leg1_symbol: string;
  leg2_exchange: string;
  leg2_market_type: MarketType;
  leg2_dex: string;
  leg2_symbol: string;
  leg2_multiplier: number;
};

type LegacyPairSpreadFormValues = Omit<
  PairSpreadFormValues,
  "leg1_market_type" | "leg2_market_type" | "leg1_dex" | "leg2_dex"
> &
  Partial<Pick<PairSpreadFormValues, "leg1_market_type" | "leg2_market_type" | "leg1_dex" | "leg2_dex">>;

type PairSpreadIdentityMetadata = Pick<
  PairSpreadPreset,
  | "leg1_raw_symbol"
  | "leg1_price_multiplier"
  | "leg1_contract_size_multiplier"
  | "leg2_raw_symbol"
  | "leg2_price_multiplier"
  | "leg2_contract_size_multiplier"
>;

type SavedPairSpreadPreset = PairSpreadPreset;

type PendingPresetWrite = {
  operation: () => Promise<void>;
  errorPrefix: string;
};

type SavedPairSpreadGroup = {
  key: string;
  title: string;
  presets: SavedPairSpreadPreset[];
  latestSavedAt: string;
};

type LegacySavedPairSpreadPreset = LegacyPairSpreadFormValues & Partial<PairSpreadIdentityMetadata> & {
  id: string;
  hours: number;
  intervalMinutes?: number;
  intervalSeconds?: number;
  showDayCompare?: boolean;
  dayCompareDays?: number;
  dayCompareMode?: string;
  dayCompareStartTime?: string;
  dayCompareEndTime?: string;
  savedAt: string;
};

type PairPremiumCompareResult = {
  pairKey: string;
  left: PremiumIndexQueryResult | null;
  right: PremiumIndexQueryResult | null;
  warnings: string[];
};

type PairDayCompareSeries = {
  offsetDays: number;
  label: string;
  points: PairSpreadPoint[];
  warnings: string[];
  start_at: string;
  end_at: string;
};

type PairPriceChartMode = "auto" | "raw" | "indexed";
type PairSymbolMode = "same" | "custom";
type DayCompareWindowMode = "query" | "custom";
type DayCompareSettings = {
  mode: DayCompareWindowMode;
  startTime: string;
  endTime: string;
};
type DayCompareWindowPlan = {
  mode: DayCompareWindowMode;
  baseStart: ReturnType<typeof dayjs>;
  baseEnd: ReturnType<typeof dayjs>;
  durationHours: number;
  queryHours: number;
  intervalSeconds: number;
  useCurrentResult: boolean;
  rangeLabel: string;
};

type LastPairSpreadState = {
  values: PairSpreadFormValues;
  hours: number;
  intervalSeconds: number;
  showDayCompare: boolean;
  dayCompareDays: number;
  dayCompareMode: DayCompareWindowMode;
  dayCompareStartTime: string;
  dayCompareEndTime: string;
  result: PairSpreadQueryResult;
  savedAt: string;
};

type FundingRateDiffRow = {
  funding_time: string;
  left_rate_pct: number | null;
  right_rate_pct: number | null;
  net_rate_pct: number | null;
  source: "history" | "current" | "realtime" | "minute_record";
};

type FundingRateTotalSummary = {
  rows: FundingRateDiffRow[];
  left_total_pct: number | null;
  right_total_pct: number | null;
  net_total_pct: number | null;
  start_at: string | null;
  end_at: string | null;
  custom: boolean;
  warning: string;
};

const defaultFormValues: PairSpreadFormValues = {
  leg1_exchange: "bitget",
  leg1_market_type: "future",
  leg1_dex: "",
  leg1_symbol: "SKHY",
  leg2_exchange: "bitget",
  leg2_market_type: "future",
  leg2_dex: "",
  leg2_symbol: "SKHY",
  leg2_multiplier: 1
};

const exchangeLabels: Record<string, string> = {
  binance: "Binance",
  binance_alpha: "Binance Alpha",
  okx: "OKX",
  bybit: "Bybit",
  gate: "Gate",
  bitget: "Bitget",
  aster: "Aster",
  hyperliquid: "Hyperliquid",
  lighter: "Lighter",
  "rh-lighter": "RH Lighter",
  arcus: "Arcus"
};

const exchangeOptions = [
  "binance",
  "binance_alpha",
  "okx",
  "bybit",
  "gate",
  "bitget",
  "aster",
  "hyperliquid",
  "lighter",
  "rh-lighter",
  "arcus"
].map((value) => ({ label: exchangeLabels[value] ?? value, value }));

const intervalOptions = [
  { label: "5秒", value: 5 },
  { label: "10秒", value: 10 },
  { label: "30秒", value: 30 },
  { label: "1分钟", value: 60 },
  { label: "5分钟", value: 300 },
  { label: "15分钟", value: 900 },
  { label: "1小时", value: 3_600 },
  { label: "4小时", value: 14_400 },
  { label: "1天", value: 86_400 }
];

const CUSTOM_INTERVAL_VALUE = -1;
const DEFAULT_PAIR_INTERVAL_SECONDS = 5;
const HYPERLIQUID_MAIN_DEX = "main";
const CHART_RANGE_PRESETS: ReadonlyArray<{ label: string; hours: number; intervalSeconds: number }> = [
  { label: "1h", hours: 1, intervalSeconds: 60 },
  { label: "4h", hours: 4, intervalSeconds: 60 },
  { label: "12h", hours: 12, intervalSeconds: 300 },
  { label: "24h", hours: 24, intervalSeconds: 300 },
  { label: "72h", hours: 72, intervalSeconds: 900 },
  { label: "7d", hours: 168, intervalSeconds: 3_600 },
  { label: "30d", hours: 720, intervalSeconds: 3_600 },
  { label: "90d", hours: 2160, intervalSeconds: 14_400 }
];

const marketTypeOptions: Array<{ label: string; value: MarketType }> = [
  { label: "合约", value: "future" },
  { label: "现货", value: "spot" }
];

function marketTypeOptionsForExchange(exchange: string | undefined) {
  return marketTypeOptions.map((option) => ({
    ...option,
    disabled: exchange === "arcus" && option.value === "spot"
  }));
}

function isHyperliquidFuture(exchange: string | null | undefined, marketType: MarketType | null | undefined): boolean {
  return exchange === "hyperliquid" && marketType === "future";
}

function hyperliquidDexSelectOptions(markets: HyperliquidDexMarket[]): Array<{ label: string; value: string }> {
  const options = markets.map((market) => ({
    label: market.dex === HYPERLIQUID_MAIN_DEX ? market.full_name : `${market.dex} · ${market.full_name}`,
    value: market.dex
  }));
  return [
    { label: "自动匹配", value: "" },
    ...(options.length ? options : [{ label: "主站", value: HYPERLIQUID_MAIN_DEX }])
  ];
}

function hyperliquidAssetOptions(markets: HyperliquidDexMarket[], dex: string | null | undefined): string[] {
  const selectedMarkets = dex ? markets.filter((market) => market.dex === dex) : markets;
  return Array.from(
    new Set(
      selectedMarkets.flatMap((market) => market.assets)
        .filter((asset) => !asset.delisted)
        .map((asset) => asset.base)
        .filter(Boolean)
    )
  ).sort();
}

function resolveHyperliquidDex(markets: HyperliquidDexMarket[], symbol: string, selectedDex: string): string {
  const requested = symbol.trim().toUpperCase();
  const requestedBase = normalizeAliasLookupToken(requested);
  const matches = markets.filter((market) =>
    market.assets.some((asset) => {
      if (asset.delisted) return false;
      if (asset.base.toUpperCase() === requested || asset.symbol.toUpperCase() === requested) {
        return true;
      }
      if (asset.canonical_symbol) {
        const canonicalUpper = asset.canonical_symbol.trim().toUpperCase();
        if (
          canonicalUpper === requested ||
          (requestedBase && normalizeAliasLookupToken(canonicalUpper) === requestedBase)
        ) {
          return true;
        }
      }
      return false;
    })
  );
  if (selectedDex && matches.some((market) => market.dex === selectedDex)) {
    return selectedDex;
  }
  // 若用户/深链显式锁定有效 HL DEX（如 io），且该 DEX 存在内置/服务端等价异名（如 io:OAI <-> OPENAIUSDT），
  // 绝不可静默篡改为其他 DEX（如 xyz）；而若旧 DEX 上不存在该标的或别名（如 main/io 切到 CL），继续自动纠偏。
  if (selectedDex) {
    const selectedMarket = markets.find((market) => market.dex === selectedDex);
    if (selectedMarket) {
      const aliasBases = symbolEquivalentBases(requested, BUILTIN_HYPERLIQUID_ALIAS_GROUPS);
      const selectedMatchesAlias = selectedMarket.assets.some((asset) => {
        if (asset.delisted) return false;
        const assetBase = normalizeAliasLookupToken(asset.base || asset.symbol);
        return Boolean(assetBase && aliasBases.has(assetBase));
      });
      if (selectedMatchesAlias) {
        return selectedDex;
      }
    }
  }
  if (matches.length === 1) {
    return matches[0].dex;
  }
  if (matches.length > 1) {
    throw new Error(`Hyperliquid ${requested} 同时存在于多个 DEX（${matches.map((market) => market.dex).join("、")}），请选择 DEX`);
  }
  return selectedDex && selectedDex !== HYPERLIQUID_MAIN_DEX ? selectedDex : "";
}

const premiumIndexExchanges = new Set(["binance", "okx", "bybit", "gate", "bitget", "aster", "hyperliquid"]);

const LAST_PAIR_SPREAD_STATE_KEY = "taoli1.pairSpread.lastState.v1";
const PAIR_SPREAD_PRESETS_KEY = "taoli1.pairSpread.presets.v1";
const PAIR_SPREAD_PRESETS_SERVER_MIGRATED_KEY = "taoli1.pairSpread.presets.serverMigrated.v1";
const PAIR_SPREAD_DIAGNOSTIC_THRESHOLD_KEY = "taoli1.pairSpread.diagnosticThreshold.v1";
const MAX_SAVED_PAIR_PRESETS = 24;
const DEFAULT_DIAGNOSTIC_THRESHOLD_PCT = 1;
const DEFAULT_DAY_COMPARE_DAYS = 3;
const MAX_DAY_COMPARE_DAYS = 7;
const DEFAULT_DAY_COMPARE_SETTINGS: DayCompareSettings = {
  mode: "query",
  startTime: "",
  endTime: ""
};
const DAY_COMPARE_CLOCK_PATTERN = /^([01]\d|2[0-3]):([0-5]\d)$/;

const priceFieldLabels: Record<PairSpreadPriceField, string> = {
  mark_price: "标记价",
  mid_price: "盘口中价",
  index_price: "指数价",
  last_price: "最新价"
};

function signedPct(value: number | null | undefined, digits = 2): string {
  if (typeof value !== "number" || !Number.isFinite(value)) {
    return "-";
  }
  return `${value >= 0 ? "+" : ""}${value.toFixed(digits)}%`;
}

function finiteRate(value: number | null | undefined): number | null {
  return typeof value === "number" && Number.isFinite(value) ? value : null;
}

function fundingRateTone(value: number | null | undefined): "positive" | "negative" | "neutral" {
  const rate = finiteRate(value);
  if (rate === null || Math.abs(rate) < 0.000_000_1) {
    return "neutral";
  }
  return rate > 0 ? "positive" : "negative";
}

function signedBp(value: number | null | undefined): string {
  if (typeof value !== "number" || !Number.isFinite(value)) {
    return "-";
  }
  const bp = Math.round(value * 100);
  return `${bp >= 0 ? "+" : ""}${bp}bp`;
}

function price(value: number | null | undefined): string {
  if (typeof value !== "number" || !Number.isFinite(value)) {
    return "-";
  }
  const abs = Math.abs(value);
  if (abs >= 1000) {
    return value.toFixed(2);
  }
  if (abs >= 100) {
    return value.toFixed(3).replace(/0+$/, "").replace(/\.$/, "");
  }
  if (abs >= 1) {
    return value.toFixed(5).replace(/0+$/, "").replace(/\.$/, "");
  }
  return value.toPrecision(6);
}

function compactUsdt(value: number | null | undefined): string {
  if (typeof value !== "number" || !Number.isFinite(value)) {
    return "-";
  }
  if (value >= 1_000_000_000) {
    return `${(value / 1_000_000_000).toFixed(2)}B`;
  }
  if (value >= 1_000_000) {
    return `${(value / 1_000_000).toFixed(2)}M`;
  }
  if (value >= 1_000) {
    return `${(value / 1_000).toFixed(1)}K`;
  }
  return value.toFixed(0);
}

function compactNumber(value: number | null | undefined, digits = 4): string {
  if (typeof value !== "number" || !Number.isFinite(value)) {
    return "-";
  }
  return value.toFixed(digits).replace(/0+$/, "").replace(/\.$/, "");
}

function clampHours(value: number | null): number {
  if (typeof value !== "number" || !Number.isFinite(value)) {
    return 1;
  }
  return Math.max(1, Math.round(value));
}

function clampDiagnosticThreshold(value: number | null | undefined): number {
  if (typeof value !== "number" || !Number.isFinite(value)) {
    return DEFAULT_DIAGNOSTIC_THRESHOLD_PCT;
  }
  return Math.min(100_000, Math.max(0, Number(value.toFixed(4))));
}

function loadDiagnosticThreshold(): number {
  if (typeof window === "undefined") {
    return DEFAULT_DIAGNOSTIC_THRESHOLD_PCT;
  }
  const storedValue = window.localStorage.getItem(PAIR_SPREAD_DIAGNOSTIC_THRESHOLD_KEY);
  if (storedValue === null) {
    return DEFAULT_DIAGNOSTIC_THRESHOLD_PCT;
  }
  const stored = Number(storedValue);
  return clampDiagnosticThreshold(stored);
}

function saveDiagnosticThreshold(value: number): void {
  if (typeof window === "undefined") {
    return;
  }
  window.localStorage.setItem(
    PAIR_SPREAD_DIAGNOSTIC_THRESHOLD_KEY,
    String(clampDiagnosticThreshold(value))
  );
}

function clampIntervalSeconds(value: number | null | undefined): number {
  if (typeof value !== "number" || !Number.isFinite(value)) {
    return DEFAULT_PAIR_INTERVAL_SECONDS;
  }
  return Math.min(86_400, Math.max(5, Math.round(value)));
}

function clampDayCompareDays(value: number | null | undefined): number {
  if (typeof value !== "number" || !Number.isFinite(value)) {
    return DEFAULT_DAY_COMPARE_DAYS;
  }
  return Math.min(MAX_DAY_COMPARE_DAYS, Math.max(2, Math.round(value)));
}

function normalizeDayCompareMode(value: unknown): DayCompareWindowMode {
  return value === "custom" ? "custom" : "query";
}

function normalizeClockTime(value: unknown): string {
  if (typeof value !== "string") {
    return "";
  }
  const normalized = value.trim();
  return DAY_COMPARE_CLOCK_PATTERN.test(normalized) ? normalized : "";
}

function normalizeDayCompareSettings(value: {
  mode?: unknown;
  startTime?: unknown;
  endTime?: unknown;
}): DayCompareSettings {
  return {
    mode: normalizeDayCompareMode(value.mode),
    startTime: normalizeClockTime(value.startTime),
    endTime: normalizeClockTime(value.endTime)
  };
}

function dayCompareSettingsLabel(settings: DayCompareSettings): string {
  return settings.mode === "custom" && settings.startTime && settings.endTime
    ? ` · ${settings.startTime}-${settings.endTime}`
    : "";
}

function intervalSecondsFromLegacy(value: unknown): number {
  if (typeof value !== "number" || !Number.isFinite(value)) {
    return DEFAULT_PAIR_INTERVAL_SECONDS;
  }
  return clampIntervalSeconds(value * 60);
}

function intervalLabel(seconds: number): string {
  const normalized = clampIntervalSeconds(seconds);
  if (normalized % 86_400 === 0) {
    return `${normalized / 86_400}天`;
  }
  if (normalized % 3_600 === 0) {
    return `${normalized / 3_600}小时`;
  }
  if (normalized % 60 === 0) {
    const minutes = normalized / 60;
    return `${minutes}分钟`;
  }
  return `${normalized}秒`;
}

function intervalMinutesParam(seconds: number): number {
  const normalized = clampIntervalSeconds(seconds);
  if (normalized >= 60 && normalized % 60 === 0) {
    return normalized / 60;
  }
  return 1;
}

function historicalCompareIntervalSeconds(seconds: number): number {
  const normalized = clampIntervalSeconds(seconds);
  // 历史K线最小周期是1分钟，秒级主图做多日同时段对比时自动降到1分钟。
  if (normalized <= 60) {
    return 60;
  }
  if (normalized <= 300) {
    return 300;
  }
  if (normalized <= 900) {
    return 900;
  }
  return [3_600, 14_400, 86_400].includes(normalized) ? normalized : 900;
}

function intervalSelectValue(seconds: number): number {
  const normalized = clampIntervalSeconds(seconds);
  return intervalOptions.some((option) => option.value === normalized)
    ? normalized
    : CUSTOM_INTERVAL_VALUE;
}

function normalizeMarketType(value: unknown): MarketType {
  return value === "spot" ? "spot" : "future";
}

function normalizeAlphaSymbol(value: string): string {
  let normalized = value.trim().toUpperCase().replace(/\//g, "").replace(/-/g, "_");
  if (normalized.endsWith("_USDT")) {
    normalized = `${normalized.slice(0, -5)}USDT`;
  }
  if (/^\d+$/.test(normalized)) {
    normalized = `ALPHA_${normalized}`;
  }
  if (normalized.startsWith("ALPHA") && !normalized.startsWith("ALPHA_")) {
    normalized = `ALPHA_${normalized.slice("ALPHA".length)}`;
  }
  return normalized.endsWith("USDT") ? normalized : `${normalized}USDT`;
}

function normalizeFormSymbol(exchange: string, symbol: string): string {
  return exchange === "binance_alpha" ? normalizeAlphaSymbol(symbol) : symbol.trim().toUpperCase();
}

function normalizeFormLeg(exchange: string, dex: unknown, symbol: string): { dex: string; symbol: string } {
  if (exchange !== "hyperliquid") {
    return {
      dex: "",
      symbol: normalizeFormSymbol(exchange, symbol)
    };
  }
  let normalizedSymbol = symbol.trim();
  let normalizedDex = typeof dex === "string" ? dex.trim().toLowerCase() : "";
  const separatorIndex = normalizedSymbol.indexOf(":");
  if (separatorIndex > 0) {
    normalizedDex = normalizedSymbol.slice(0, separatorIndex).trim().toLowerCase();
    normalizedSymbol = normalizedSymbol.slice(separatorIndex + 1);
  }
  return {
    dex: normalizedDex,
    symbol: normalizeFormSymbol(exchange, normalizedSymbol)
  };
}

function shortSavedSymbol(symbol: string): string {
  return symbol.trim().toUpperCase().replace(/(?:USDT|USDC|USD)$/i, "");
}

function marketTypeText(value: MarketType | null | undefined): string {
  return value === "spot" ? "现货" : "合约";
}

function marketTypeShortText(value: MarketType | null | undefined): string {
  return value === "spot" ? "现" : "合";
}

function hyperliquidDexText(dex: string | null | undefined): string {
  return !dex || dex === HYPERLIQUID_MAIN_DEX ? "Hyperliquid 主站" : `Hyperliquid ${dex}`;
}

function legDisplay(
  exchange: string,
  marketType: MarketType | null | undefined,
  symbol: string,
  suffix = "",
  dex?: string | null
): string {
  const venue = exchange === "hyperliquid" ? hyperliquidDexText(dex) : exchangeLabels[exchange] ?? exchange;
  return `${venue} · ${marketTypeText(marketType)} · ${symbol}${suffix}`;
}

function normalizePairForm(values: LegacyPairSpreadFormValues): PairSpreadFormValues {
  const leg1Exchange = values.leg1_exchange.trim().toLowerCase();
  const leg2Exchange = values.leg2_exchange.trim().toLowerCase();
  const leg1MarketType = normalizeMarketType(values.leg1_market_type);
  const leg2MarketType = normalizeMarketType(values.leg2_market_type);
  const leg1 = normalizeFormLeg(leg1Exchange, values.leg1_dex, values.leg1_symbol);
  const leg2 = normalizeFormLeg(leg2Exchange, values.leg2_dex, values.leg2_symbol);
  return {
    leg1_exchange: leg1Exchange,
    leg1_market_type: leg1MarketType,
    leg1_dex: leg1MarketType === "future" ? leg1.dex : "",
    leg1_symbol: leg1.symbol,
    leg2_exchange: leg2Exchange,
    leg2_market_type: leg2MarketType,
    leg2_dex: leg2MarketType === "future" ? leg2.dex : "",
    leg2_symbol: leg2.symbol,
    leg2_multiplier: Number(values.leg2_multiplier)
  };
}

function normalizePairFormForSymbolMode(
  values: LegacyPairSpreadFormValues,
  symbolMode: PairSymbolMode
): PairSpreadFormValues {
  return normalizePairForm(
    symbolMode === "same"
      ? {
          ...values,
          leg2_symbol: values.leg1_symbol,
          leg2_multiplier: 1
        }
      : values
  );
}

function pairSymbolModeFromValues(values: PairSpreadFormValues): PairSymbolMode {
  const normalized = normalizePairForm(values);
  return shortSavedSymbol(normalized.leg1_symbol) === shortSavedSymbol(normalized.leg2_symbol) &&
    Math.abs(normalized.leg2_multiplier - 1) < 0.000_000_001
    ? "same"
    : "custom";
}

function pairConfigId(values: PairSpreadFormValues): string {
  const normalized = normalizePairForm(values);
  return [
    normalized.leg1_exchange,
    normalized.leg1_market_type,
    normalized.leg1_dex,
    shortSavedSymbol(normalized.leg1_symbol),
    normalized.leg2_exchange,
    normalized.leg2_market_type,
    normalized.leg2_dex,
    shortSavedSymbol(normalized.leg2_symbol)
  ].join("|");
}

function isSameSymbolPreset(preset: SavedPairSpreadPreset): boolean {
  return shortSavedSymbol(preset.leg1_symbol) === shortSavedSymbol(preset.leg2_symbol);
}

function groupSavedPairPresets(presets: SavedPairSpreadPreset[]): SavedPairSpreadGroup[] {
  const grouped = new Map<string, SavedPairSpreadGroup>();
  presets.forEach((preset) => {
    const leftSymbol = shortSavedSymbol(preset.leg1_symbol) || preset.leg1_symbol;
    const key = leftSymbol;
    const existing = grouped.get(key);
    if (existing) {
      existing.presets.push(preset);
      if (dayjs.utc(preset.savedAt).valueOf() > dayjs.utc(existing.latestSavedAt).valueOf()) {
        existing.latestSavedAt = preset.savedAt;
      }
      return;
    }
    grouped.set(key, {
      key,
      title: leftSymbol,
      presets: [preset],
      latestSavedAt: preset.savedAt
    });
  });

  return Array.from(grouped.values())
    .map((group) => ({
      ...group,
      presets: group.presets
        .slice()
        .sort((left, right) => {
          const sameSymbolLeft = isSameSymbolPreset(left);
          const sameSymbolRight = isSameSymbolPreset(right);
          if (sameSymbolLeft !== sameSymbolRight) {
            return sameSymbolLeft ? -1 : 1;
          }
          return dayjs.utc(right.savedAt).valueOf() - dayjs.utc(left.savedAt).valueOf();
        })
    }))
    .sort((left, right) => {
      const savedAtDiff = dayjs.utc(right.latestSavedAt).valueOf() - dayjs.utc(left.latestSavedAt).valueOf();
      if (savedAtDiff !== 0) {
        return savedAtDiff;
      }
      return left.title.localeCompare(right.title);
    });
}

function pairQueryFromUrl(): { values: PairSpreadFormValues; hours: number; intervalSeconds: number } | null {
  if (typeof window === "undefined") {
    return null;
  }
  const params = new URLSearchParams(window.location.search);
  const leg1Exchange = params.get("leg1_exchange");
  const leg1Dex = params.get("leg1_dex") ?? "";
  const leg1Symbol = params.get("leg1_symbol");
  const leg2Exchange = params.get("leg2_exchange");
  const leg2Dex = params.get("leg2_dex") ?? "";
  const leg2Symbol = params.get("leg2_symbol");
  if (!leg1Exchange || !leg1Symbol || !leg2Exchange || !leg2Symbol) {
    return null;
  }
  const rawIntervalSeconds = Number(params.get("interval_seconds") ?? NaN);
  const rawIntervalMinutes = Number(params.get("interval_minutes") ?? NaN);
  const intervalSeconds = Number.isFinite(rawIntervalSeconds)
    ? clampIntervalSeconds(rawIntervalSeconds)
    : intervalSecondsFromLegacy(rawIntervalMinutes);
  const multiplier = Number(params.get("leg2_multiplier") ?? 1);
  return {
    values: normalizePairForm({
      leg1_exchange: leg1Exchange,
      leg1_market_type: normalizeMarketType(params.get("leg1_market_type")),
      leg1_dex: leg1Dex,
      leg1_symbol: leg1Symbol,
      leg2_exchange: leg2Exchange,
      leg2_market_type: normalizeMarketType(params.get("leg2_market_type")),
      leg2_dex: leg2Dex,
      leg2_symbol: leg2Symbol,
      leg2_multiplier: Number.isFinite(multiplier) && multiplier > 0 ? multiplier : 1
    }),
    hours: clampHours(Number(params.get("hours") ?? 4)),
    intervalSeconds
  };
}

function positiveUrlNumber(params: URLSearchParams, key: string): number | null {
  const raw = params.get(key);
  if (raw === null || raw.trim() === "") return null;
  const parsed = Number(raw);
  return Number.isFinite(parsed) && parsed > 0 ? parsed : null;
}

function pairIdentityMetadataFromUrl(): PairSpreadIdentityMetadata {
  const params = new URLSearchParams(window.location.search);
  return {
    leg1_raw_symbol: params.get("leg1_raw_symbol"),
    leg1_price_multiplier: positiveUrlNumber(params, "leg1_price_multiplier") ?? 1,
    leg1_contract_size_multiplier: positiveUrlNumber(params, "leg1_contract_size_multiplier"),
    leg2_raw_symbol: params.get("leg2_raw_symbol"),
    leg2_price_multiplier: positiveUrlNumber(params, "leg2_price_multiplier") ?? 1,
    leg2_contract_size_multiplier: positiveUrlNumber(params, "leg2_contract_size_multiplier")
  };
}

function pairIdentityMetadataFromResult(result: PairSpreadQueryResult): PairSpreadIdentityMetadata {
  return {
    leg1_raw_symbol: result.current?.leg1.raw_symbol ?? null,
    leg1_price_multiplier: result.current?.leg1.price_multiplier ?? 1,
    leg1_contract_size_multiplier: result.current?.leg1.contract_size_multiplier ?? null,
    leg2_raw_symbol: result.current?.leg2.raw_symbol ?? null,
    leg2_price_multiplier: result.current?.leg2.price_multiplier ?? 1,
    leg2_contract_size_multiplier: result.current?.leg2.contract_size_multiplier ?? null
  };
}

function pairIdentityMetadataFromUrlOrResult(
  result: PairSpreadQueryResult
): PairSpreadIdentityMetadata {
  const params = new URLSearchParams(window.location.search);
  const resolved = pairIdentityMetadataFromResult(result);
  ([1, 2] as const).forEach((side) => {
    const rawSymbol = params.get(`leg${side}_raw_symbol`)?.trim();
    if (rawSymbol) resolved[`leg${side}_raw_symbol`] = rawSymbol;
    const priceMultiplier = positiveUrlNumber(params, `leg${side}_price_multiplier`);
    if (params.has(`leg${side}_price_multiplier`) && priceMultiplier !== null) {
      resolved[`leg${side}_price_multiplier`] = priceMultiplier;
    }
    const contractMultiplier = positiveUrlNumber(params, `leg${side}_contract_size_multiplier`);
    if (params.has(`leg${side}_contract_size_multiplier`) && contractMultiplier !== null) {
      resolved[`leg${side}_contract_size_multiplier`] = contractMultiplier;
    }
  });
  return resolved;
}

function urlIdentityMatchesPair(values: PairSpreadFormValues): boolean {
  const params = new URLSearchParams(window.location.search);
  const hasIdentity = ([1, 2] as const).some((side) => (
    params.has(`leg${side}_raw_symbol`)
    || params.has(`leg${side}_price_multiplier`)
    || params.has(`leg${side}_contract_size_multiplier`)
  ));
  if (!hasIdentity) return false;
  const urlQuery = pairQueryFromUrl();
  return Boolean(urlQuery && pairConfigId(urlQuery.values) === pairConfigId(values));
}

function replacePairIdentityMetadataInUrl(identity: Partial<PairSpreadIdentityMetadata>): void {
  if (typeof window === "undefined") return;
  const url = new URL(window.location.href);
  ([1, 2] as const).forEach((side) => {
    const rawSymbol = identity[`leg${side}_raw_symbol`]?.trim();
    if (rawSymbol) url.searchParams.set(`leg${side}_raw_symbol`, rawSymbol);
    else url.searchParams.delete(`leg${side}_raw_symbol`);
    const priceMultiplier = identity[`leg${side}_price_multiplier`];
    if (typeof priceMultiplier === "number" && Number.isFinite(priceMultiplier) && priceMultiplier > 0) {
      url.searchParams.set(`leg${side}_price_multiplier`, String(priceMultiplier));
    } else {
      url.searchParams.delete(`leg${side}_price_multiplier`);
    }
    const contractMultiplier = identity[`leg${side}_contract_size_multiplier`];
    if (typeof contractMultiplier === "number" && Number.isFinite(contractMultiplier) && contractMultiplier > 0) {
      url.searchParams.set(`leg${side}_contract_size_multiplier`, String(contractMultiplier));
    } else {
      url.searchParams.delete(`leg${side}_contract_size_multiplier`);
    }
  });
  window.history.replaceState({}, "", `${url.pathname}${url.search}${url.hash}`);
}

function pairPresetId(values: PairSpreadFormValues): string {
  const normalized = normalizePairForm(values);
  return [
    normalized.leg1_exchange,
    normalized.leg1_market_type,
    normalized.leg1_dex,
    normalized.leg1_symbol,
    normalized.leg2_exchange,
    normalized.leg2_market_type,
    normalized.leg2_dex,
    normalized.leg2_symbol,
    compactNumber(normalized.leg2_multiplier, 8)
  ].join("|");
}

function pairQueryKey(values: PairSpreadFormValues, hours: number, intervalSeconds: number): string {
  return `${pairPresetId(values)}|${clampHours(hours)}|${clampIntervalSeconds(intervalSeconds)}`;
}

function pairFormFromResult(result: PairSpreadQueryResult): PairSpreadFormValues {
  return {
    leg1_exchange: result.leg1.exchange,
    leg1_market_type: result.leg1.market_type,
    leg1_dex: result.leg1.dex ?? (isHyperliquidFuture(result.leg1.exchange, result.leg1.market_type) ? HYPERLIQUID_MAIN_DEX : ""),
    leg1_symbol: result.leg1.symbol,
    leg2_exchange: result.leg2.exchange,
    leg2_market_type: result.leg2.market_type,
    leg2_dex: result.leg2.dex ?? (isHyperliquidFuture(result.leg2.exchange, result.leg2.market_type) ? HYPERLIQUID_MAIN_DEX : ""),
    leg2_symbol: result.leg2.symbol,
    leg2_multiplier: result.leg2_multiplier
  };
}

function applyPairQueryParams(
  url: URL,
  values: PairSpreadFormValues,
  hours: number,
  intervalSeconds: number
): void {
  url.searchParams.set("leg1_exchange", values.leg1_exchange);
  url.searchParams.set("leg1_market_type", values.leg1_market_type);
  if (values.leg1_dex) {
    url.searchParams.set("leg1_dex", values.leg1_dex);
  } else {
    url.searchParams.delete("leg1_dex");
  }
  url.searchParams.set("leg1_symbol", values.leg1_symbol);
  url.searchParams.set("leg2_exchange", values.leg2_exchange);
  url.searchParams.set("leg2_market_type", values.leg2_market_type);
  if (values.leg2_dex) {
    url.searchParams.set("leg2_dex", values.leg2_dex);
  } else {
    url.searchParams.delete("leg2_dex");
  }
  url.searchParams.set("leg2_symbol", values.leg2_symbol);
  url.searchParams.set("leg2_multiplier", compactNumber(values.leg2_multiplier, 8));
  url.searchParams.set("hours", String(clampHours(hours)));
  url.searchParams.set("interval_seconds", String(clampIntervalSeconds(intervalSeconds)));
  url.searchParams.set("interval_minutes", String(intervalMinutesParam(intervalSeconds)));
}

function replacePairQueryInUrl(values: PairSpreadFormValues, hours: number, intervalSeconds: number): void {
  if (typeof window === "undefined") {
    return;
  }
  const url = new URL(window.location.href);
  const currentPage = url.searchParams.get("page");
  if (currentPage && currentPage !== "pair-monitor") {
    return;
  }
  url.searchParams.set("page", "pair-monitor");
  url.searchParams.delete("exchange");
  url.searchParams.delete("symbol");
  url.searchParams.delete("from");
  applyPairQueryParams(url, values, hours, intervalSeconds);
  window.history.replaceState({}, "", `${url.pathname}${url.search}${url.hash}`);
}

function swapPairIdentityMetadataInUrl(): void {
  if (typeof window === "undefined") return;
  const url = new URL(window.location.href);
  ["raw_symbol", "price_multiplier", "contract_size_multiplier"].forEach((field) => {
    const leftKey = `leg1_${field}`;
    const rightKey = `leg2_${field}`;
    const left = url.searchParams.get(leftKey);
    const right = url.searchParams.get(rightKey);
    if (right === null) url.searchParams.delete(leftKey);
    else url.searchParams.set(leftKey, right);
    if (left === null) url.searchParams.delete(rightKey);
    else url.searchParams.set(rightKey, left);
  });
  window.history.replaceState({}, "", `${url.pathname}${url.search}${url.hash}`);
}

function isPairSpreadLegQuery(value: unknown): value is PairSpreadLegQuery {
  if (!value || typeof value !== "object") {
    return false;
  }
  const item = value as Partial<PairSpreadLegQuery>;
  return (
    typeof item.exchange === "string" &&
    typeof item.symbol === "string" &&
    (item.market_type === "future" || item.market_type === "spot")
  );
}

function isPairSpreadQueryResult(value: unknown): value is PairSpreadQueryResult {
  if (!value || typeof value !== "object") {
    return false;
  }
  const item = value as Partial<PairSpreadQueryResult>;
  return (
    isPairSpreadLegQuery(item.leg1) &&
    isPairSpreadLegQuery(item.leg2) &&
    typeof item.hours === "number" &&
    typeof item.interval_minutes === "number" &&
    (item.interval_seconds === undefined || typeof item.interval_seconds === "number") &&
    typeof item.leg2_multiplier === "number" &&
    Array.isArray(item.points) &&
    (item.hourly_volume === undefined || Array.isArray(item.hourly_volume)) &&
    Array.isArray(item.funding_history) &&
    (item.funding_anchors === undefined || Array.isArray(item.funding_anchors)) &&
    (item.realtime_funding === undefined || Array.isArray(item.realtime_funding)) &&
    Array.isArray(item.warnings)
  );
}

function isLastPairSpreadState(value: unknown): value is LastPairSpreadState {
  if (!value || typeof value !== "object") {
    return false;
  }
  const item = value as Partial<LastPairSpreadState>;
  return (
    typeof item.savedAt === "string" &&
    typeof item.hours === "number" &&
    (typeof item.intervalSeconds === "number" || typeof (item as { intervalMinutes?: unknown }).intervalMinutes === "number") &&
    Boolean(item.values) &&
    isPairSpreadQueryResult(item.result)
  );
}

function loadLastPairSpreadState(): LastPairSpreadState | null {
  if (typeof window === "undefined") {
    return null;
  }
  try {
    const parsed = JSON.parse(window.sessionStorage.getItem(LAST_PAIR_SPREAD_STATE_KEY) ?? "null");
    if (!isLastPairSpreadState(parsed)) {
      return null;
    }
    const values = normalizePairForm(parsed.values);
    const intervalSeconds =
      typeof parsed.intervalSeconds === "number"
        ? clampIntervalSeconds(parsed.intervalSeconds)
        : intervalSecondsFromLegacy((parsed as { intervalMinutes?: unknown }).intervalMinutes);
    const result = {
      ...parsed.result,
      interval_seconds: parsed.result.interval_seconds ?? intervalSeconds
    };
    const dayCompareSettings = normalizeDayCompareSettings({
      mode: (parsed as { dayCompareMode?: unknown }).dayCompareMode,
      startTime: (parsed as { dayCompareStartTime?: unknown }).dayCompareStartTime,
      endTime: (parsed as { dayCompareEndTime?: unknown }).dayCompareEndTime
    });
    return {
      values,
      hours: clampHours(parsed.hours),
      intervalSeconds,
      showDayCompare: Boolean((parsed as { showDayCompare?: unknown }).showDayCompare),
      dayCompareDays: clampDayCompareDays((parsed as { dayCompareDays?: number }).dayCompareDays),
      dayCompareMode: dayCompareSettings.mode,
      dayCompareStartTime: dayCompareSettings.startTime,
      dayCompareEndTime: dayCompareSettings.endTime,
      result,
      savedAt: parsed.savedAt
    };
  } catch {
    return null;
  }
}

function storeLastPairSpreadState(
  values: PairSpreadFormValues,
  hours: number,
  intervalSeconds: number,
  result: PairSpreadQueryResult,
  showDayCompare = false,
  dayCompareDays = DEFAULT_DAY_COMPARE_DAYS,
  dayCompareSettings = DEFAULT_DAY_COMPARE_SETTINGS
): void {
  if (typeof window === "undefined") {
    return;
  }
  const normalizedDayCompareSettings = normalizeDayCompareSettings(dayCompareSettings);
  const state: LastPairSpreadState = {
    values,
    hours: clampHours(hours),
    intervalSeconds: clampIntervalSeconds(intervalSeconds),
    showDayCompare,
    dayCompareDays: clampDayCompareDays(dayCompareDays),
    dayCompareMode: normalizedDayCompareSettings.mode,
    dayCompareStartTime: normalizedDayCompareSettings.startTime,
    dayCompareEndTime: normalizedDayCompareSettings.endTime,
    result,
    savedAt: new Date().toISOString()
  };
  try {
    window.sessionStorage.setItem(LAST_PAIR_SPREAD_STATE_KEY, JSON.stringify(state));
  } catch {
    window.sessionStorage.removeItem(LAST_PAIR_SPREAD_STATE_KEY);
  }
}

function isSavedPreset(value: unknown): value is LegacySavedPairSpreadPreset {
  if (!value || typeof value !== "object") {
    return false;
  }
  const item = value as Partial<LegacySavedPairSpreadPreset>;
  const hasValidMarketTypes =
    (item.leg1_market_type === undefined || item.leg1_market_type === "future" || item.leg1_market_type === "spot") &&
    (item.leg2_market_type === undefined || item.leg2_market_type === "future" || item.leg2_market_type === "spot");
  return (
    typeof item.id === "string" &&
    typeof item.leg1_exchange === "string" &&
    typeof item.leg1_symbol === "string" &&
    typeof item.leg2_exchange === "string" &&
    typeof item.leg2_symbol === "string" &&
    typeof item.leg2_multiplier === "number" &&
    typeof item.hours === "number" &&
    (typeof item.intervalSeconds === "number" || typeof item.intervalMinutes === "number") &&
    typeof item.savedAt === "string" &&
    dayjs.utc(item.savedAt).isValid() &&
    (item.showDayCompare === undefined || typeof item.showDayCompare === "boolean") &&
    (item.dayCompareDays === undefined || typeof item.dayCompareDays === "number") &&
    (item.dayCompareMode === undefined || typeof item.dayCompareMode === "string") &&
    (item.dayCompareStartTime === undefined || typeof item.dayCompareStartTime === "string") &&
    (item.dayCompareEndTime === undefined || typeof item.dayCompareEndTime === "string") &&
    hasValidMarketTypes
  );
}

function normalizeSavedPreset(preset: LegacySavedPairSpreadPreset): SavedPairSpreadPreset {
  const values = normalizePairForm(preset);
  const dayCompareSettings = normalizeDayCompareSettings({
    mode: preset.dayCompareMode,
    startTime: preset.dayCompareStartTime,
    endTime: preset.dayCompareEndTime
  });
  return {
    ...preset,
    ...values,
    id: pairConfigId(values),
    hours: clampHours(preset.hours),
    intervalSeconds:
      typeof preset.intervalSeconds === "number"
        ? clampIntervalSeconds(preset.intervalSeconds)
        : intervalSecondsFromLegacy(preset.intervalMinutes),
    showDayCompare: Boolean(preset.showDayCompare),
    dayCompareDays: clampDayCompareDays(preset.dayCompareDays),
    dayCompareMode: dayCompareSettings.mode,
    dayCompareStartTime: dayCompareSettings.startTime,
    dayCompareEndTime: dayCompareSettings.endTime,
    savedAt: preset.savedAt
  };
}

function dedupeSavedPairPresets(presets: SavedPairSpreadPreset[]): SavedPairSpreadPreset[] {
  const latestByPair = new Map<string, SavedPairSpreadPreset>();
  presets.forEach((preset) => {
    const existing = latestByPair.get(preset.id);
    if (!existing || dayjs.utc(preset.savedAt).valueOf() >= dayjs.utc(existing.savedAt).valueOf()) {
      latestByPair.set(preset.id, preset);
    }
  });
  return Array.from(latestByPair.values()).sort(
    (left, right) => dayjs.utc(right.savedAt).valueOf() - dayjs.utc(left.savedAt).valueOf()
  );
}

function loadSavedPairPresets(): SavedPairSpreadPreset[] {
  if (typeof window === "undefined") {
    return [];
  }
  try {
    const parsed = JSON.parse(window.localStorage.getItem(PAIR_SPREAD_PRESETS_KEY) ?? "[]");
    if (!Array.isArray(parsed)) {
      return [];
    }
    const presets = dedupeSavedPairPresets(parsed.filter(isSavedPreset).map(normalizeSavedPreset)).slice(
      0,
      MAX_SAVED_PAIR_PRESETS
    );
    storeSavedPairPresets(presets);
    return presets;
  } catch {
    return [];
  }
}

function normalizeSavedPairPresetList(value: unknown): SavedPairSpreadPreset[] {
  if (!Array.isArray(value)) {
    return [];
  }
  return dedupeSavedPairPresets(value.filter(isSavedPreset).map(normalizeSavedPreset)).slice(
    0,
    MAX_SAVED_PAIR_PRESETS
  );
}

function storeSavedPairPresets(presets: SavedPairSpreadPreset[]): void {
  if (typeof window === "undefined") {
    return;
  }
  window.localStorage.setItem(
    PAIR_SPREAD_PRESETS_KEY,
    JSON.stringify(dedupeSavedPairPresets(presets).slice(0, MAX_SAVED_PAIR_PRESETS))
  );
}

function time(value: string | null | undefined): string {
  return value ? dayjs.utc(value).utcOffset(8).format("MM-DD HH:mm") : "-";
}

function fullTime(value: string | null | undefined): string {
  return value ? dayjs.utc(value).utcOffset(8).format("MM-DD HH:mm:ss") : "-";
}

function parseBeijingDatetimeInput(value: string): ReturnType<typeof dayjs> | null {
  const normalized = value.trim();
  if (!normalized) {
    return null;
  }
  const match = /^(\d{4})-(\d{2})-(\d{2})T(\d{2}):(\d{2})(?::(\d{2}))?$/.exec(normalized);
  if (!match) {
    return null;
  }
  const [, year, month, day, hour, minute, second = "0"] = match;
  // 页面时间统一按北京时间输入，转成 UTC 后再和接口返回时间比较。
  const parsed = dayjs.utc(
    Date.UTC(
      Number(year),
      Number(month) - 1,
      Number(day),
      Number(hour) - 8,
      Number(minute),
      Number(second)
    )
  );
  return parsed.isValid() ? parsed : null;
}

function chartTime(value: string | null | undefined, spanHours: number, compactHourLabel = false): string {
  if (!value) {
    return "-";
  }
  const parsed = dayjs.utc(value).utcOffset(8);
  if (spanHours <= 1 && parsed.second() !== 0) {
    return parsed.format("HH:mm:ss");
  }
  if (compactHourLabel) {
    return parsed.format("HH");
  }
  return spanHours <= 24 ? parsed.format("HH:mm") : parsed.format("MM-DD HH:mm");
}

function durationLabel(hours: number): string {
  if (hours < 24) {
    return `${compactNumber(hours, hours % 1 === 0 ? 0 : 1)}小时`;
  }
  const days = hours / 24;
  return `${compactNumber(days, days % 1 === 0 ? 0 : 1)}天`;
}

function dataRangeLabel(result: PairSpreadQueryResult | null, fallbackHours: number): string {
  if (!result?.first_seen_at || !result.last_seen_at) {
    return durationLabel(fallbackHours);
  }
  return `${time(result.first_seen_at)} - ${time(result.last_seen_at)}`;
}

function historyShortfallHint(
  result: PairSpreadQueryResult | null
): { label: string; detail: string } | null {
  if (!result || result.hours < 1 || !result.first_seen_at || !result.last_seen_at || result.points.length === 0) {
    return null;
  }
  const intervalSec = result.interval_seconds || result.interval_minutes * 60;
  // 秒级实时采样已有独立的 complete 样本不足徽标，仅在历史 K 线查询时提示实际跨度短缺。
  if (intervalSec < 60 || (result.complete !== undefined && result.complete !== null)) {
    return null;
  }
  const start = dayjs.utc(result.first_seen_at);
  const end = dayjs.utc(result.last_seen_at);
  if (!start.isValid() || !end.isValid()) {
    return null;
  }
  const actualHours = Math.max(0, end.diff(start, "second") / 3600);
  const intervalHours = intervalSec / 3600;
  const shortfallWarning = result.warnings.find(
    (w) =>
      w.includes("最早可对齐K线") ||
      w.includes("自动改查最近") ||
      (w.includes("Hyperliquid") && w.includes("只提供最近"))
  );
  // 留出头尾双侧整桶对齐容差，避免 6h/4h 或 7d/1d 合法满窗无 warning 时误报不足。
  const significantlyShort = actualHours + 2 * intervalHours < result.hours * 0.9;
  if (!significantlyShort && !shortfallWarning) {
    return null;
  }
  const actualText = actualHours >= 48
    ? `${(actualHours / 24).toFixed(1)}天`
    : `${actualHours.toFixed(1)}h`;
  const earliestText = start.utcOffset(8).format("MM-DD HH:mm");
  const legMatch = shortfallWarning?.match(
    /((?:左|右)腿\s+[^\s（），。]+)\s*最早\s*(?:\d{4}-)?(\d{2}-\d{2}\s+\d{2}:\d{2})/
  );
  let reason = `上游最早 ${earliestText}`;
  if (legMatch) {
    const legLabel = legMatch[1].replace(/hyperliquid\(([^)]+)\)/i, "hl:$1");
    reason = `${legLabel} 最早 ${legMatch[2]}`;
  } else if (shortfallWarning?.includes("Hyperliquid") && shortfallWarning.includes("只提供最近")) {
    reason = `HL K线数量上限 · 最早 ${earliestText}`;
  }
  return {
    label: `实际仅 ${actualText}（${reason}）`,
    detail:
      shortfallWarning ??
      `请求 ${durationLabel(result.hours)}，实际返回 ${actualText}（${time(result.first_seen_at)} - ${time(result.last_seen_at)}）`
  };
}

function rightLegLabel(result: PairSpreadQueryResult | null): string {
  if (!result) {
    return "右标的";
  }
  const divisor = result.leg2_multiplier === 1 ? "" : `/${compactNumber(result.leg2_multiplier, 4)}`;
  return legDisplay(result.leg2.exchange, result.leg2.market_type, result.leg2.symbol, divisor, result.leg2.dex);
}

function leftLegLabel(result: PairSpreadQueryResult | null): string {
  if (!result) {
    return "左标的";
  }
  return legDisplay(result.leg1.exchange, result.leg1.market_type, result.leg1.symbol, "", result.leg1.dex);
}

function exchangeToneClass(exchange: string): string {
  const normalized = exchange.trim().toLowerCase().replace(/_/g, "-");
  if (["aster", "gate", "hyperliquid", "lighter", "rh-lighter", "arcus", "bybit", "bitget", "binance", "okx", "binance-alpha"].includes(normalized)) {
    return `pair-exchange-${normalized}`;
  }
  return "pair-exchange-default";
}

function exchangeShortLabel(exchange: string): string {
  const normalized = exchange.trim().toLowerCase().replace(/_/g, "-");
  const shortLabels: Record<string, string> = {
    aster: "as",
    gate: "gt",
    hyperliquid: "hl",
    lighter: "li",
    "rh-lighter": "rh",
    arcus: "arcus",
    bybit: "by",
    bitget: "bg",
    binance: "bn",
    "binance-alpha": "ba",
    okx: "ok"
  };
  return shortLabels[normalized] ?? normalized.slice(0, 2);
}

function savedPairPresetMatchesSearch(preset: SavedPairSpreadPreset, search: string): boolean {
  return [
    shortSavedSymbol(preset.leg1_symbol),
    shortSavedSymbol(preset.leg2_symbol),
    preset.leg1_exchange,
    preset.leg2_exchange,
    exchangeShortLabel(preset.leg1_exchange),
    exchangeShortLabel(preset.leg2_exchange),
    exchangeLabels[preset.leg1_exchange] ?? "",
    exchangeLabels[preset.leg2_exchange] ?? ""
  ].some((value) => value.toLowerCase().includes(search));
}

function ExchangeChip({
  exchange,
  marketType,
  dex
}: {
  exchange: string;
  marketType: MarketType;
  dex?: string | null;
}) {
  return (
    <span
      className={`pair-exchange-chip ${exchangeToneClass(exchange)}`}
      title={exchange === "hyperliquid" ? hyperliquidDexText(dex) : exchangeLabels[exchange] ?? exchange}
    >
      <span>{exchangeShortLabel(exchange)}</span>
      <span className="pair-exchange-market">{marketTypeShortText(marketType)}</span>
      {exchange === "hyperliquid" && dex ? <span className="pair-exchange-dex">{dex}</span> : null}
    </span>
  );
}

function SavedPairPresetContent({ preset }: { preset: SavedPairSpreadPreset }) {
  const leftSymbol = shortSavedSymbol(preset.leg1_symbol);
  const rightSymbol = shortSavedSymbol(preset.leg2_symbol);
  const sameSymbol = leftSymbol === rightSymbol;
  const multiplierText = preset.leg2_multiplier === 1 ? "" : `右×${compactNumber(preset.leg2_multiplier, 4)}`;
  const dayCompareSettings = normalizeDayCompareSettings({
    mode: preset.dayCompareMode,
    startTime: preset.dayCompareStartTime,
    endTime: preset.dayCompareEndTime
  });
  const compareText = preset.showDayCompare ? `同时段${preset.dayCompareDays}天${dayCompareSettingsLabel(dayCompareSettings)}` : "";
  return (
    <span className="pair-saved-main">
      {sameSymbol ? (
        <span className="pair-saved-exchanges">
          <ExchangeChip exchange={preset.leg1_exchange} marketType={preset.leg1_market_type} dex={preset.leg1_dex} />
          <span className="pair-saved-separator">/</span>
          <ExchangeChip exchange={preset.leg2_exchange} marketType={preset.leg2_market_type} dex={preset.leg2_dex} />
        </span>
      ) : (
        <>
          <ExchangeChip exchange={preset.leg1_exchange} marketType={preset.leg1_market_type} dex={preset.leg1_dex} />
          <span className="pair-saved-symbol">{leftSymbol}</span>
          <span className="pair-saved-separator">/</span>
          <ExchangeChip exchange={preset.leg2_exchange} marketType={preset.leg2_market_type} dex={preset.leg2_dex} />
          <span className="pair-saved-symbol">{rightSymbol}</span>
        </>
      )}
      {multiplierText ? <span className="pair-saved-badge">{multiplierText}</span> : null}
      {compareText ? <span className="pair-saved-badge">{compareText}</span> : null}
    </span>
  );
}

function resultIntervalSeconds(result: PairSpreadQueryResult): number {
  return clampIntervalSeconds(result.interval_seconds ?? result.interval_minutes * 60);
}

function clockTimeParts(value: string): { hour: number; minute: number } | null {
  const match = DAY_COMPARE_CLOCK_PATTERN.exec(value);
  if (!match) {
    return null;
  }
  return { hour: Number(match[1]), minute: Number(match[2]) };
}

function localDateTimeWithClock(anchor: ReturnType<typeof dayjs>, clockTime: string): ReturnType<typeof dayjs> {
  const parts = clockTimeParts(clockTime);
  if (!parts) {
    throw new Error("同时段开始和结束时间格式不正确。");
  }
  return anchor.hour(parts.hour).minute(parts.minute).second(0).millisecond(0);
}

function filterPairPointsByWindow(
  points: PairSpreadPoint[],
  start: ReturnType<typeof dayjs>,
  end: ReturnType<typeof dayjs>
): PairSpreadPoint[] {
  const startMs = start.valueOf();
  const endMs = end.valueOf();
  return points.filter((point) => {
    const pointMs = dayjs.utc(point.bucket_at).valueOf();
    return Number.isFinite(pointMs) && pointMs >= startMs && pointMs <= endMs;
  });
}

function buildDayCompareWindowPlan(
  pairResult: PairSpreadQueryResult,
  settings: DayCompareSettings
): DayCompareWindowPlan {
  const intervalSeconds = historicalCompareIntervalSeconds(resultIntervalSeconds(pairResult));
  const observedAt = dayjs.utc(pairResult.observed_at);
  if (settings.mode !== "custom") {
    return {
      mode: "query",
      baseStart: observedAt.subtract(pairResult.hours, "hour"),
      baseEnd: observedAt,
      durationHours: pairResult.hours,
      queryHours: pairResult.hours,
      intervalSeconds,
      useCurrentResult: true,
      rangeLabel: "跟随查询"
    };
  }
  if (!settings.startTime || !settings.endTime) {
    throw new Error("请先填写同时段开始时间和结束时间。");
  }

  // 自定义窗口按北京时间解释，然后对每个历史日期平移同一段时间。
  const observedLocal = observedAt.utcOffset(8);
  let baseStart = localDateTimeWithClock(observedLocal, settings.startTime);
  let baseEnd = localDateTimeWithClock(observedLocal, settings.endTime);
  if (!baseEnd.isAfter(baseStart)) {
    baseEnd = baseEnd.add(1, "day");
  }
  while (baseEnd.isAfter(observedLocal)) {
    baseStart = baseStart.subtract(1, "day");
    baseEnd = baseEnd.subtract(1, "day");
  }

  const durationHours = (baseEnd.valueOf() - baseStart.valueOf()) / 3_600_000;
  if (!Number.isFinite(durationHours) || durationHours <= 0) {
    throw new Error("同时段开始时间必须早于结束时间。");
  }
  return {
    mode: "custom",
    baseStart,
    baseEnd,
    durationHours,
    queryHours: clampHours(Math.ceil(durationHours)),
    intervalSeconds,
    useCurrentResult: false,
    rangeLabel: `${settings.startTime}-${settings.endTime}`
  };
}

function shiftedDayCompareWindow(
  plan: DayCompareWindowPlan,
  offsetDays: number
): { start: ReturnType<typeof dayjs>; end: ReturnType<typeof dayjs> } {
  return {
    start: plan.baseStart.subtract(offsetDays, "day"),
    end: plan.baseEnd.subtract(offsetDays, "day")
  };
}

function dayCompareRequestLabel(offsetDays: number, labelDate: string): string {
  return offsetDays === 0 ? `基准 ${labelDate}` : `前${offsetDays}天 ${labelDate}`;
}

function dayCompareTickStepMs(spanHours: number): number {
  const normalizedHours = Math.max(spanHours, 0);
  if (normalizedHours <= 2) {
    return 30 * 60_000;
  }
  if (normalizedHours <= 6) {
    return 60 * 60_000;
  }
  if (normalizedHours <= 24) {
    return 2 * 60 * 60_000;
  }
  if (normalizedHours <= 48) {
    return 4 * 60 * 60_000;
  }
  if (normalizedHours <= 72) {
    return 6 * 60 * 60_000;
  }
  if (normalizedHours <= 168) {
    return 12 * 60 * 60_000;
  }
  if (normalizedHours <= 360) {
    return 24 * 60 * 60_000;
  }
  return 72 * 60 * 60_000;
}

function dayCompareTickTimeLabel(
  baseStart: ReturnType<typeof dayjs>,
  elapsedMs: number,
  spanHours: number
): string {
  const tickTime = baseStart.add(elapsedMs, "millisecond").utcOffset(8);
  if (spanHours < 24) {
    return tickTime.format("HH:mm");
  }
  if (spanHours <= 168) {
    return tickTime.format("MM-DD HH:mm");
  }
  return tickTime.format("MM-DD");
}

function dayCompareTimeTicks(
  baseStart: ReturnType<typeof dayjs>,
  maxElapsedMs: number
): Array<{ elapsedMs: number; label: string }> {
  const spanHours = maxElapsedMs / 3_600_000;
  const stepMs = dayCompareTickStepMs(spanHours);
  const ticks: Array<{ elapsedMs: number; label: string }> = [];
  for (let elapsedMs = 0; elapsedMs < maxElapsedMs; elapsedMs += stepMs) {
    ticks.push({
      elapsedMs,
      label: dayCompareTickTimeLabel(baseStart, elapsedMs, spanHours)
    });
  }
  const lastTick = ticks[ticks.length - 1];
  if (!lastTick || Math.abs(lastTick.elapsedMs - maxElapsedMs) > 60_000) {
    ticks.push({
      elapsedMs: maxElapsedMs,
      label: dayCompareTickTimeLabel(baseStart, maxElapsedMs, spanHours)
    });
  }
  return ticks;
}

function pairIdentityKey(result: PairSpreadQueryResult): string {
  const values = pairFormFromResult(result);
  return `${values.leg1_exchange}|${values.leg1_market_type}|${values.leg1_dex}|${values.leg1_symbol}|${values.leg2_exchange}|${values.leg2_market_type}|${values.leg2_dex}|${values.leg2_symbol}|${values.leg2_multiplier}`;
}

function supportsPremiumCompare(result: PairSpreadQueryResult): boolean {
  return supportsPremiumIndexLeg(result.leg1) || supportsPremiumIndexLeg(result.leg2);
}

function supportsFundingRecord(result: PairSpreadQueryResult | null): result is PairSpreadQueryResult {
  return Boolean(result && result.leg1.market_type === "future" && result.leg2.market_type === "future");
}

function fundingRecordRequestFromResult(result: PairSpreadQueryResult | null): PairSpreadFundingRecordRequest | null {
  if (!supportsFundingRecord(result)) {
    return null;
  }
  return {
    leg1: result.leg1,
    leg2: result.leg2,
    leg2_multiplier: result.leg2_multiplier
  };
}

function fundingRecordStatusQuery(result: PairSpreadQueryResult) {
  return {
    leg1_exchange: result.leg1.exchange,
    leg1_market_type: result.leg1.market_type,
    leg1_dex: result.leg1.dex ?? undefined,
    leg1_symbol: result.leg1.symbol,
    leg2_exchange: result.leg2.exchange,
    leg2_market_type: result.leg2.market_type,
    leg2_dex: result.leg2.dex ?? undefined,
    leg2_symbol: result.leg2.symbol,
    leg2_multiplier: result.leg2_multiplier,
    hours: result.hours
  };
}

function supportsPremiumIndexLeg(leg: PairSpreadLegQuery | null | undefined): leg is PairSpreadLegQuery {
  return Boolean(leg && leg.market_type === "future" && premiumIndexExchanges.has(leg.exchange));
}

function openPremiumIndexFromLeg(
  leg: PairSpreadLegQuery,
  hours: number,
  intervalSeconds: number,
  pairResult: PairSpreadQueryResult | null
) {
  const url = new URL(window.location.href);
  if (pairResult) {
    applyPairQueryParams(url, pairFormFromResult(pairResult), pairResult.hours, resultIntervalSeconds(pairResult));
  }
  url.searchParams.set("page", "premium-index");
  url.searchParams.set("from", "pair-monitor");
  url.searchParams.set("exchange", leg.exchange);
  url.searchParams.set("symbol", leg.symbol);
  if (leg.dex) {
    url.searchParams.set("dex", leg.dex);
  } else {
    url.searchParams.delete("dex");
  }
  url.searchParams.set("hours", String(clampHours(hours)));
  url.searchParams.set("interval_minutes", String(intervalMinutesParam(intervalSeconds)));
  window.history.pushState({}, "", `${url.pathname}${url.search}${url.hash}`);
  window.dispatchEvent(new Event("taoli1:navigate"));
}

function pairCurrentToPoint(result: PairSpreadQueryResult): PairSpreadPoint | null {
  const current = result.current;
  const leftMid = current?.leg1.mid_price;
  const rightMid = current?.leg2.mid_price;
  if (
    !current ||
    typeof leftMid !== "number" ||
    typeof rightMid !== "number" ||
    !Number.isFinite(leftMid) ||
    !Number.isFinite(rightMid) ||
    leftMid <= 0 ||
    rightMid <= 0
  ) {
    return null;
  }
  const spreadAbs = rightMid - leftMid;
  return {
    bucket_at: current.observed_at,
    leg1_close: leftMid,
    leg2_close: rightMid,
    spread_abs: spreadAbs,
    spread_pct: spreadAbs / ((leftMid + rightMid) / 2) * 100
  };
}

function samePairSpreadPoint(left: PairSpreadPoint, right: PairSpreadPoint): boolean {
  const closeEnough = (a: number, b: number) => Math.abs(a - b) <= Math.max(Math.abs(a), Math.abs(b), 1) * 1e-10;
  return (
    closeEnough(left.leg1_close, right.leg1_close) &&
    closeEnough(left.leg2_close, right.leg2_close) &&
    closeEnough(left.spread_abs, right.spread_abs) &&
    closeEnough(left.spread_pct, right.spread_pct)
  );
}

function pairDisplayPoints(result: PairSpreadQueryResult | null): PairSpreadPoint[] {
  if (!result) {
    return [];
  }
  const points = result.points.slice();
  const currentPoint = pairCurrentToPoint(result);
  if (!currentPoint) {
    return points;
  }
  if (!points.length) {
    return [currentPoint];
  }

  const currentMs = dayjs.utc(currentPoint.bucket_at).valueOf();
  const last = points[points.length - 1];
  const lastMs = dayjs.utc(last.bucket_at).valueOf();
  if (!Number.isFinite(currentMs) || !Number.isFinite(lastMs) || currentMs < lastMs) {
    return points;
  }
  if (currentMs === lastMs) {
    points[points.length - 1] = currentPoint;
    return points;
  }
  if (samePairSpreadPoint(last, currentPoint)) {
    return points;
  }
  return [...points, currentPoint];
}

function spreadLinePath(
  points: PairSpreadPoint[],
  xAt: (index: number) => number,
  yAt: (value: number) => number,
  gapBeforeIndices: ReadonlySet<number>
): string {
  return points
    .map((point, index) => `${index === 0 || gapBeforeIndices.has(index) ? "M" : "L"} ${xAt(index).toFixed(2)} ${yAt(point.spread_pct).toFixed(2)}`)
    .join(" ");
}

function spreadAreaPath(
  points: PairSpreadPoint[],
  xAt: (index: number) => number,
  yAt: (value: number) => number,
  baselineY: number,
  gapBeforeIndices: ReadonlySet<number>
): string {
  if (!points.length) {
    return "";
  }
  const paths: string[] = [];
  let segmentStart = 0;
  for (let end = 1; end <= points.length; end += 1) {
    if (end < points.length && !gapBeforeIndices.has(end)) continue;
    const firstX = xAt(segmentStart);
    const lastX = xAt(end - 1);
    const line = points.slice(segmentStart, end)
      .map((point, offset) => `L ${xAt(segmentStart + offset).toFixed(2)} ${yAt(point.spread_pct).toFixed(2)}`)
      .join(" ");
    paths.push(`M ${firstX.toFixed(2)} ${baselineY.toFixed(2)} ${line} L ${lastX.toFixed(2)} ${baselineY.toFixed(2)} Z`);
    segmentStart = end;
  }
  return paths.join(" ");
}

function chartSpanHours(points: PairSpreadPoint[]): number {
  if (points.length < 2) {
    return 0;
  }
  const start = dayjs.utc(points[0].bucket_at);
  const end = dayjs.utc(points[points.length - 1].bucket_at);
  return Math.max(end.diff(start, "second") / 3600, 0);
}

type TimeAxisTick = {
  ms: number;
  value: string;
};

function chooseTimeTickStepMs(spanMs: number, maxTicks: number): number | null {
  const minuteMs = 60_000;
  const hourMs = 60 * minuteMs;
  const dayMs = 24 * hourMs;
  const steps =
    spanMs <= hourMs
      ? [5 * minuteMs, 10 * minuteMs, 15 * minuteMs, 30 * minuteMs, hourMs]
      : spanMs <= 12 * hourMs
        ? [hourMs, 2 * hourMs, 3 * hourMs, 4 * hourMs, 6 * hourMs]
        : spanMs <= 24 * hourMs
          ? [hourMs, 2 * hourMs, 3 * hourMs, 4 * hourMs, 6 * hourMs, 8 * hourMs, 12 * hourMs]
          : spanMs <= 72 * hourMs
            ? [4 * hourMs, 6 * hourMs, 8 * hourMs, 12 * hourMs, dayMs]
            : [12 * hourMs, dayMs, 2 * dayMs, 3 * dayMs, 7 * dayMs];

  return steps.find((stepMs) => Math.floor(spanMs / stepMs) + 1 <= maxTicks) ?? null;
}

function chartTimeTicks(startMs: number, endMs: number, maxTicks = 7): TimeAxisTick[] {
  if (!Number.isFinite(startMs) || !Number.isFinite(endMs)) {
    return [];
  }
  const start = Math.min(startMs, endMs);
  const end = Math.max(startMs, endMs);
  if (start === end) {
    return [{ ms: start, value: dayjs.utc(start).toISOString() }];
  }

  const spanMs = end - start;
  const stepMs = chooseTimeTickStepMs(spanMs, Math.max(2, maxTicks));
  if (stepMs) {
    const chinaOffsetMs = 8 * 3_600_000;
    let cursor = Math.ceil((start + chinaOffsetMs) / stepMs) * stepMs - chinaOffsetMs;
    const ticks: TimeAxisTick[] = [];
    while (cursor <= end + 1_000) {
      if (cursor >= start - 1_000) {
        ticks.push({ ms: cursor, value: dayjs.utc(cursor).toISOString() });
      }
      cursor += stepMs;
    }
    if (ticks.length >= 2 && ticks.length <= maxTicks) {
      return ticks;
    }
  }

  const count = Math.max(2, Math.min(maxTicks, Math.ceil(spanMs / 3_600_000) + 1));
  return Array.from({ length: count }, (_, tickIndex) => {
    const tickMs = start + (spanMs * tickIndex) / (count - 1);
    return { ms: tickMs, value: dayjs.utc(tickMs).toISOString() };
  });
}

function nearestPointIndexByTime(points: PairSpreadPoint[], targetMs: number, seen: Set<number>): number | null {
  let bestIndex: number | null = null;
  let bestDistance = Number.POSITIVE_INFINITY;
  points.forEach((point, index) => {
    if (seen.has(index)) {
      return;
    }
    const pointMs = dayjs.utc(point.bucket_at).valueOf();
    const distance = Math.abs(pointMs - targetMs);
    if (Number.isFinite(distance) && distance < bestDistance) {
      bestDistance = distance;
      bestIndex = index;
    }
  });
  return bestIndex;
}

function chartTicks(points: PairSpreadPoint[], maxTicks = 7): Array<{ index: number; point: PairSpreadPoint }> {
  if (points.length <= 1) {
    return points.map((point, index) => ({ index, point }));
  }
  const startMs = dayjs.utc(points[0].bucket_at).valueOf();
  const endMs = dayjs.utc(points[points.length - 1].bucket_at).valueOf();
  const timeTicks = chartTimeTicks(startMs, endMs, maxTicks);
  const timeTickSeen = new Set<number>();
  const alignedTicks: Array<{ index: number; point: PairSpreadPoint }> = [];
  for (const tick of timeTicks) {
    const index = nearestPointIndexByTime(points, tick.ms, timeTickSeen);
    if (index !== null) {
      timeTickSeen.add(index);
      alignedTicks.push({ index, point: points[index] });
    }
  }
  if (alignedTicks.length >= Math.min(2, points.length)) {
    return alignedTicks;
  }

  const count = Math.min(maxTicks, points.length);
  const seen = new Set<number>();
  return Array.from({ length: count }, (_, tickIndex) => {
    const index = Math.round((tickIndex * (points.length - 1)) / (count - 1));
    if (seen.has(index)) {
      return null;
    }
    seen.add(index);
    return { index, point: points[index] };
  }).filter((tick): tick is { index: number; point: PairSpreadPoint } => tick !== null);
}

type ChartTurnCandidate = {
  index: number;
  kind: "peak" | "trough";
  score: number;
};

function addChartTurnCandidate(
  selected: ChartTurnCandidate[],
  candidate: ChartTurnCandidate,
  maxLabels: number,
  minIndexDistance: number
): boolean {
  if (selected.length >= maxLabels) {
    return false;
  }
  if (selected.some((item) => item.index === candidate.index)) {
    return false;
  }
  if (selected.some((item) => Math.abs(item.index - candidate.index) < minIndexDistance)) {
    return false;
  }
  selected.push(candidate);
  return true;
}

function chartTurningPoints(points: PairSpreadPoint[], maxLabels = 18): Array<{
  index: number;
  point: PairSpreadPoint;
  kind: "peak" | "trough";
}> {
  if (points.length < 3) {
    return [];
  }

  const values = points.map((point) => point.spread_pct);
  const minValue = Math.min(...values);
  const maxValue = Math.max(...values);
  const span = maxValue - minValue || 1;
  const localWindowSize = Math.max(2, Math.floor(points.length / 160));
  const contextWindowSize = Math.max(localWindowSize + 2, Math.floor(points.length / 45));
  const minProminence = Math.max(0.006, span * 0.0035);
  const candidates: ChartTurnCandidate[] = [];
  let previousDirection = 0;

  for (let index = 1; index < points.length; index += 1) {
    const delta = values[index] - values[index - 1];
    const direction = delta > 0 ? 1 : delta < 0 ? -1 : 0;
    if (direction === 0) {
      continue;
    }
    if (previousDirection !== 0 && direction !== previousDirection) {
      const turnIndex = index - 1;
      const kind = previousDirection > 0 && direction < 0 ? "peak" : "trough";
      const localScore = turningPointScore(values, turnIndex, kind, localWindowSize);
      const contextScore = turningPointScore(values, turnIndex, kind, contextWindowSize);
      const score = Math.max(localScore * 1.25, contextScore);
      if (score >= minProminence) {
        candidates.push({ index: turnIndex, kind, score });
      }
    }
    previousDirection = direction;
  }

  const minIndex = values.indexOf(minValue);
  const maxIndex = values.indexOf(maxValue);
  candidates.push({ index: maxIndex, kind: "peak", score: span });
  candidates.push({ index: minIndex, kind: "trough", score: span });

  const rankedCandidates = candidates.sort((a, b) => b.score - a.score);
  const minIndexDistance = Math.max(5, Math.floor(points.length / 48));
  const selected: ChartTurnCandidate[] = [];
  const primaryBudget = Math.max(6, Math.floor(maxLabels * 0.48));

  for (const candidate of rankedCandidates) {
    addChartTurnCandidate(selected, candidate, primaryBudget, minIndexDistance);
    if (selected.length >= primaryBudget) {
      break;
    }
  }

  const segmentCount = Math.min(10, Math.max(5, Math.ceil(points.length / 90)));
  const segmentSize = Math.ceil(points.length / segmentCount);
  for (let segmentIndex = 0; segmentIndex < segmentCount; segmentIndex += 1) {
    const start = segmentIndex * segmentSize;
    const end = Math.min(points.length - 1, start + segmentSize - 1);
    if (selected.some((item) => item.index >= start && item.index <= end)) {
      continue;
    }
    const segmentCandidate = rankedCandidates.find(
      (candidate) =>
        candidate.index >= start &&
        candidate.index <= end &&
        selected.every((item) => Math.abs(item.index - candidate.index) >= minIndexDistance)
    );
    if (segmentCandidate) {
      addChartTurnCandidate(selected, segmentCandidate, maxLabels, minIndexDistance);
    }
  }

  while (selected.length < maxLabels) {
    const selectedByIndex = [...selected].sort((a, b) => a.index - b.index);
    const gaps = [
      { start: 0, end: selectedByIndex[0]?.index ?? points.length - 1 },
      ...selectedByIndex.slice(0, -1).map((item, index) => ({
        start: item.index,
        end: selectedByIndex[index + 1].index
      })),
      { start: selectedByIndex[selectedByIndex.length - 1]?.index ?? 0, end: points.length - 1 }
    ]
      .map((gap) => ({ ...gap, size: gap.end - gap.start }))
      .filter((gap) => gap.size >= minIndexDistance * 2)
      .sort((a, b) => b.size - a.size);

    let added = false;
    for (const gap of gaps) {
      const gapCandidate = rankedCandidates.find(
        (candidate) =>
          candidate.index > gap.start &&
          candidate.index < gap.end &&
          selected.every((item) => Math.abs(item.index - candidate.index) >= minIndexDistance)
      );
      if (gapCandidate) {
        added = addChartTurnCandidate(selected, gapCandidate, maxLabels, minIndexDistance);
        if (added) {
          break;
        }
      }
    }
    if (!added) {
      break;
    }
  }

  return selected
    .sort((a, b) => a.index - b.index)
    .map(({ index, kind }) => ({ index, point: points[index], kind }));
}

function turningPointScore(
  values: number[],
  index: number,
  kind: "peak" | "trough",
  windowSize: number
): number {
  const start = Math.max(0, index - windowSize);
  const end = Math.min(values.length - 1, index + windowSize);
  const left = values.slice(start, index);
  const right = values.slice(index + 1, end + 1);
  if (!left.length || !right.length) {
    return 0;
  }
  const value = values[index];
  if (kind === "peak") {
    return Math.min(value - Math.min(...left), value - Math.min(...right));
  }
  return Math.min(Math.max(...left) - value, Math.max(...right) - value);
}

type VolumeComparisonTone = "higher" | "lower" | "balanced" | "neutral" | "unknown";

function volumeComparisonTone(
  value: number | null | undefined,
  comparisonValue: number | null | undefined
): VolumeComparisonTone {
  if (typeof value !== "number" || !Number.isFinite(value)) {
    return "unknown";
  }
  if (typeof comparisonValue !== "number" || !Number.isFinite(comparisonValue) || comparisonValue <= 0) {
    return "neutral";
  }
  const ratio = value / comparisonValue;
  if (ratio >= 1.15) {
    return "higher";
  }
  if (ratio <= 0.85) {
    return "lower";
  }
  return "balanced";
}

function VolumeMetric({
  value,
  comparisonValue
}: {
  value: number | null | undefined;
  comparisonValue: number | null | undefined;
}) {
  const tone = volumeComparisonTone(value, comparisonValue);
  const formatted = compactUsdt(value);
  const statusLabel =
    tone === "higher"
      ? "较高"
      : tone === "lower"
        ? "较低"
        : tone === "balanced"
          ? "接近"
          : tone === "neutral"
            ? "已知"
            : "暂无";
  return (
    <div
      className={`pair-metric-volume pair-metric-volume-${tone}`}
      title={formatted === "-" ? "24小时成交额暂无数据" : `24小时成交额 ${formatted} USDT`}
    >
      <span className="pair-metric-volume-label">24h成交额</span>
      <strong className="pair-metric-volume-value">{formatted}</strong>
      {formatted !== "-" ? <span className="pair-metric-volume-unit">USDT</span> : null}
      <span className="pair-metric-volume-status">{statusLabel}</span>
    </div>
  );
}

function accountPct(value: number | null | undefined): string {
  const pct = finiteRate(value);
  if (pct === null) {
    return "-";
  }
  return `${compactNumber(pct, pct >= 10 ? 1 : 2)}%`;
}

function accountCount(value: number | null | undefined): string {
  return compactUsdt(value);
}

function PositionValue({
  label,
  children,
  sub = null,
  tone = "neutral"
}: {
  label: string;
  children: ReactNode;
  sub?: ReactNode;
  tone?: "long" | "short" | "neutral";
}) {
  return (
    <div className={`pair-position-stat pair-position-stat-${tone}`}>
      <span className="pair-position-label">{label}</span>
      <strong className="pair-position-value">{children}</strong>
      {sub ? <span className="pair-position-sub">{sub}</span> : null}
    </div>
  );
}

function PairPositionLeg({ leg }: { leg: PairSpreadCurrentLeg }) {
  const rawOpenInterest = compactNumber(leg.open_interest_contracts, 2);
  const hasOpenInterestUsdt = finiteRate(leg.open_interest_usdt) !== null;
  return (
    <div className="pair-position-leg">
      <div className="pair-position-leg-head">
        <Typography.Text strong>{legDisplay(leg.exchange, leg.market_type, leg.symbol, "", leg.dex)}</Typography.Text>
        <Typography.Text type="secondary">{leg.raw_symbol}</Typography.Text>
      </div>
      <div className="pair-position-stats">
        <PositionValue
          label="OI"
          sub={rawOpenInterest === "-" ? "原始 OI 暂无" : `原始 OI ${rawOpenInterest}`}
        >
          {compactUsdt(leg.open_interest_usdt)}
          {hasOpenInterestUsdt ? <small>USDT</small> : null}
        </PositionValue>
        <PositionValue label="多 / 空人数">
          <span className="pair-position-long">{accountCount(leg.long_account_count)}</span>
          <span className="pair-position-divider">/</span>
          <span className="pair-position-short">{accountCount(leg.short_account_count)}</span>
        </PositionValue>
        <PositionValue label="多 / 空账户占比">
          <span className="pair-position-long">{accountPct(leg.long_account_pct)}</span>
          <span className="pair-position-divider">/</span>
          <span className="pair-position-short">{accountPct(leg.short_account_pct)}</span>
        </PositionValue>
        <PositionValue label="多空比" tone="neutral" sub="多头 / 空头">
          {ratioText(leg.long_short_ratio)}
        </PositionValue>
      </div>
    </div>
  );
}

function PairPositionStatsCard({ result }: { result: PairSpreadQueryResult | null }) {
  const current = result?.current;
  if (!current) {
    return null;
  }
  return (
    <section className="pair-position-card">
      <div className="pair-position-head">
        <Typography.Title level={5}>持仓与多空</Typography.Title>
        <Tag>{fullTime(current.observed_at)}</Tag>
      </div>
      <div className="pair-position-grid">
        <PairPositionLeg leg={current.leg1} />
        <PairPositionLeg leg={current.leg2} />
      </div>
    </section>
  );
}

function PairMarketDataLeg({ leg, side }: { leg: PairSpreadCurrentLeg; side: "左腿" | "右腿" }) {
  const estimatedFields = leg.estimated_fields ?? [];
  const sourceTime = leg.upstream_timestamp ?? leg.timestamp;
  return (
    <article className="pair-market-data-leg">
      <div className="pair-market-data-leg-head">
        <div>
          <span>{side}</span>
          <strong>{legDisplay(leg.exchange, leg.market_type, leg.symbol, "", leg.dex)}</strong>
          <small>{leg.raw_symbol}</small>
        </div>
        <Tag color={leg.is_estimated || estimatedFields.length ? "gold" : "green"}>
          {leg.is_estimated || estimatedFields.length ? "含估算" : "真实行情"}
        </Tag>
      </div>
      <div className="pair-market-data-grid">
        <span><small>Bid / Ask</small><strong>{price(leg.bid_price)} / {price(leg.ask_price)}</strong></span>
        <span><small>24h 成交额</small><strong>{compactUsdt(leg.volume_24h_usdt)} USDT</strong></span>
        <span><small>资金费率 / 周期</small><strong>{leg.market_type === "spot" ? "现货" : `${signedPct(leg.funding_rate_pct, 6)} / ${leg.funding_interval_hours ? `${compactNumber(leg.funding_interval_hours, 2)}h` : "-"}`}</strong></span>
        <span><small>价格 / 数量倍率</small><strong>{compactNumber(leg.price_multiplier ?? 1, 6)}x / {compactNumber(leg.contract_size_multiplier, 6)}</strong></span>
        <span><small>Taker 手续费</small><strong>{signedPct(leg.estimated_taker_fee_pct, 4)}{leg.fee_is_estimated ? "（估算）" : ""}</strong></span>
        <span><small>上游时间</small><strong title={fullTime(sourceTime)}>{fullTime(sourceTime)}</strong></span>
      </div>
      <div className="pair-market-data-source">
        <span title={leg.data_source ?? undefined}>来源：{leg.data_source || "未标注"}</span>
        <span>估算字段：{estimatedFields.length ? estimatedFields.join("、") : "无"}</span>
      </div>
    </article>
  );
}

function PairMarketDataCard({ result }: { result: PairSpreadQueryResult | null }) {
  if (!result?.current) return null;
  return (
    <section className="pair-market-data-card">
      <div className="pair-position-head">
        <Typography.Title level={5}>双腿市场身份与行情质量</Typography.Title>
        <Tag>{fullTime(result.current.observed_at)}</Tag>
      </div>
      <div className="pair-market-data-legs">
        <PairMarketDataLeg leg={result.current.leg1} side="左腿" />
        <PairMarketDataLeg leg={result.current.leg2} side="右腿" />
      </div>
    </section>
  );
}

function MetricCard({
  label,
  value,
  sub,
  highlight = null,
  tone = "neutral",
  action = null
}: {
  label: string;
  value: string;
  sub: ReactNode;
  highlight?: ReactNode;
  tone?: "positive" | "negative" | "neutral";
  action?: ReactNode;
}) {
  return (
    <div className={`pair-metric-card pair-metric-${tone}`}>
      <Typography.Text className="pair-metric-label">{label}</Typography.Text>
      <div className="pair-metric-value">{value}</div>
      <Typography.Text className="pair-metric-sub">{sub}</Typography.Text>
      {highlight ? <div className="pair-metric-highlight">{highlight}</div> : null}
      {action ? <div style={{ marginTop: 6 }}>{action}</div> : null}
    </div>
  );
}

function FundingRateValue({ value, strong = false, missingTitle = "该时点无结算" }: {
  value: number | null | undefined;
  strong?: boolean;
  missingTitle?: string;
}) {
  const rate = finiteRate(value);
  const tone = fundingRateTone(value);
  return (
    <span
      className={`pair-funding-rate-value pair-funding-rate-${tone}${strong ? " pair-funding-rate-strong" : ""}`}
      title={rate === null ? missingTitle : undefined}
    >
      {rate === null ? "—" : signedPct(rate, 4)}
    </span>
  );
}

function fundingDiffTurningPoints(rows: FundingRateDiffRow[], maxLabels = 5): Array<{
  index: number;
  row: FundingRateDiffRow;
  kind: "peak" | "trough";
}> {
  const items = rows
    .map((row, index) => ({ row, index, value: finiteRate(row.net_rate_pct) }))
    .filter((item): item is { row: FundingRateDiffRow; index: number; value: number } => item.value !== null);
  if (items.length === 0) {
    return [];
  }
  if (items.length === 1) {
    return [{ index: items[0].index, row: items[0].row, kind: items[0].value >= 0 ? "peak" : "trough" }];
  }

  const values = items.map((item) => item.value);
  const minValue = Math.min(...values);
  const maxValue = Math.max(...values);
  const span = maxValue - minValue || Math.max(Math.abs(maxValue), 0.0001);
  const localWindowSize = Math.max(1, Math.floor(items.length / 18));
  const contextWindowSize = Math.max(localWindowSize + 1, Math.floor(items.length / 7));
  const minProminence = Math.max(0.0001, span * 0.045);
  const candidates: ChartTurnCandidate[] = [];
  let previousDirection = 0;

  for (let index = 1; index < values.length; index += 1) {
    const delta = values[index] - values[index - 1];
    const direction = delta > 0 ? 1 : delta < 0 ? -1 : 0;
    if (direction === 0) {
      continue;
    }
    if (previousDirection !== 0 && direction !== previousDirection) {
      const turnIndex = index - 1;
      const kind = previousDirection > 0 && direction < 0 ? "peak" : "trough";
      const score = Math.max(
        turningPointScore(values, turnIndex, kind, localWindowSize) * 1.2,
        turningPointScore(values, turnIndex, kind, contextWindowSize)
      );
      if (score >= minProminence) {
        candidates.push({ index: turnIndex, kind, score });
      }
    }
    previousDirection = direction;
  }

  candidates.push({ index: values.indexOf(maxValue), kind: "peak", score: span });
  candidates.push({ index: values.indexOf(minValue), kind: "trough", score: span });

  const selected: ChartTurnCandidate[] = [];
  const rankedCandidates = candidates.sort((a, b) => b.score - a.score);
  const minIndexDistance = Math.max(2, Math.floor(items.length / (maxLabels + 1)));
  for (const candidate of rankedCandidates) {
    addChartTurnCandidate(selected, candidate, maxLabels, minIndexDistance);
    if (selected.length >= maxLabels) {
      break;
    }
  }

  return selected
    .sort((a, b) => a.index - b.index)
    .map(({ index, kind }) => ({ index: items[index].index, row: items[index].row, kind }));
}

function PairMinuteFundingDiffChart({
  rows,
  status,
  loading
}: {
  rows: FundingRateDiffRow[];
  status: PairSpreadFundingRecordStatus | null;
  loading: boolean;
}) {
  const width = 560;
  const height = 328;
  const padding = { top: 18, right: 24, bottom: 34, left: 58 };
  const chartWidth = width - padding.left - padding.right;
  const chartHeight = height - padding.top - padding.bottom;
  const latest = rows[rows.length - 1] ?? null;
  const latestValue = finiteRate(latest?.net_rate_pct) ?? 0;
  const latestTone = fundingRateTone(latestValue);
  const latestTagColor = latestTone === "negative" ? "red" : latestTone === "positive" ? "green" : undefined;
  const sampleIntervalSeconds = status?.item?.interval_seconds ?? 60;
  const sampleIntervalLabel = sampleIntervalSeconds % 60 === 0
    ? `${sampleIntervalSeconds / 60}分钟`
    : `${sampleIntervalSeconds}秒`;

  if (!rows.length) {
    return (
      <div className="pair-detail-card pair-funding-chart-card pair-minute-funding-card">
        <div className="pair-detail-head">
          <Typography.Title level={5}>分钟资金费率差图</Typography.Title>
          <div className="pair-funding-chart-tools">
            <Tag color="blue">{sampleIntervalLabel}记录</Tag>
            <Tag>{status?.item?.sample_count ?? 0} 点</Tag>
          </div>
        </div>
        <div className="pair-funding-chart-empty">
          {loading ? "正在加载分钟记录" : "已开启记录，等待第一条分钟采样"}
        </div>
        {status?.warnings.length ? <Alert type="warning" message={status.warnings.join("；")} showIcon /> : null}
      </div>
    );
  }

  const values = rows.map((row) => finiteRate(row.net_rate_pct) ?? 0);
  const valueMin = Math.min(...values, 0);
  const valueMax = Math.max(...values, 0);
  const span = valueMax - valueMin || Math.max(Math.abs(valueMax), 0.0001);
  const min = valueMin - span * 0.16;
  const max = valueMax + span * 0.16;
  const startMs = dayjs.utc(rows[0].funding_time).valueOf();
  const endMs = dayjs.utc(rows[rows.length - 1].funding_time).valueOf();
  const spanHours = Math.max((endMs - startMs) / 3_600_000, 0);
  const ticks = chartTimeTicks(startMs, endMs, spanHours <= 12 ? 7 : spanHours <= 72 ? 6 : 5);
  const xAt = (fundingTime: string) =>
    padding.left +
    (startMs === endMs
      ? chartWidth / 2
      : ((dayjs.utc(fundingTime).valueOf() - startMs) / (endMs - startMs)) * chartWidth);
  const yAt = (value: number) => padding.top + ((max - value) / (max - min)) * chartHeight;
  const linePath = rows
    .map((row, index) => {
      const value = finiteRate(row.net_rate_pct) ?? 0;
      return `${index === 0 ? "M" : "L"} ${xAt(row.funding_time).toFixed(2)} ${yAt(value).toFixed(2)}`;
    })
    .join(" ");
  const areaPath =
    rows.length > 1
      ? `M ${xAt(rows[0].funding_time).toFixed(2)} ${yAt(0).toFixed(2)} ${rows
          .map((row) => {
            const value = finiteRate(row.net_rate_pct) ?? 0;
            return `L ${xAt(row.funding_time).toFixed(2)} ${yAt(value).toFixed(2)}`;
          })
          .join(" ")} L ${xAt(rows[rows.length - 1].funding_time).toFixed(2)} ${yAt(0).toFixed(2)} Z`
      : "";
  const turningPoints = fundingDiffTurningPoints(rows, spanHours <= 24 ? 8 : 6);
  const latestSampleAt = status?.item?.latest_sample_at ?? latest?.funding_time ?? null;

  return (
    <div className="pair-detail-card pair-funding-chart-card pair-minute-funding-card">
      <div className="pair-detail-head">
        <Typography.Title level={5}>分钟资金费率差图</Typography.Title>
        <div className="pair-funding-chart-tools">
          <Tag color={latestTagColor}>最新 {signedPct(latestValue, 4)}</Tag>
          <Tag color="blue">{sampleIntervalLabel}记录</Tag>
          <Tag>{rows.length} 点</Tag>
          {latestSampleAt ? <Tag>更新 {time(latestSampleAt)}</Tag> : null}
        </div>
      </div>
      <svg className="pair-funding-diff-chart" role="img" aria-label="分钟资金费率差走势" viewBox={`0 0 ${width} ${height}`}>
        <defs>
          <linearGradient id="pairMinuteFundingDiffFill" x1="0" x2="0" y1="0" y2="1">
            <stop offset="0%" stopColor="#2563eb" stopOpacity="0.14" />
            <stop offset="100%" stopColor="#2563eb" stopOpacity="0.03" />
          </linearGradient>
        </defs>
        <rect x={padding.left} y={padding.top} width={chartWidth} height={chartHeight} rx="4" />
        {[0, 0.25, 0.5, 0.75, 1].map((tick) => {
          const y = padding.top + chartHeight * tick;
          const value = max - (max - min) * tick;
          return (
            <g key={tick}>
              <line className="pair-funding-chart-grid-line" x1={padding.left} y1={y} x2={padding.left + chartWidth} y2={y} />
              <text className="pair-funding-chart-axis-label" x={padding.left - 8} y={y + 4} textAnchor="end">
                {signedPct(value, 4)}
              </text>
            </g>
          );
        })}
        {ticks.map((tick, tickIndex) => {
          const x = xAt(tick.value);
          const textAnchor = tickIndex === 0 ? "start" : tickIndex === ticks.length - 1 ? "end" : "middle";
          return (
            <g key={`minute-funding-tick-${tick.value}-${tickIndex}`}>
              <line className="pair-funding-chart-time-tick" x1={x} y1={padding.top} x2={x} y2={padding.top + chartHeight} />
              <text className="pair-funding-chart-axis-label" x={x} y={height - 10} textAnchor={textAnchor}>
                {chartTime(tick.value, spanHours)}
              </text>
            </g>
          );
        })}
        <line className="pair-funding-chart-zero-line" x1={padding.left} y1={yAt(0)} x2={padding.left + chartWidth} y2={yAt(0)} />
        {areaPath ? <path className="pair-minute-funding-area" d={areaPath} /> : null}
        <path className="pair-funding-chart-line pair-minute-funding-line" d={linePath} />
        {rows.map((row, index) => {
          const value = finiteRate(row.net_rate_pct) ?? 0;
          return (
            <circle
              key={`minute-funding-point-${row.funding_time}-${index}`}
              className="pair-minute-funding-point"
              cx={xAt(row.funding_time)}
              cy={yAt(value)}
              r={rows.length <= 80 ? "2.8" : "2"}
            >
              <title>{`${time(row.funding_time)} 净费率 ${signedPct(value, 4)}`}</title>
            </circle>
          );
        })}
        {turningPoints.map(({ index, row, kind }, labelIndex) => {
          const value = finiteRate(row.net_rate_pct) ?? 0;
          const x = xAt(row.funding_time);
          const y = yAt(value);
          const labelWidth = 76;
          const labelHeight = 22;
          const labelOffset = 22 + (labelIndex % 2) * 12;
          const labelShift = ((labelIndex % 3) - 1) * 10;
          const labelCenterX = Math.min(
            padding.left + chartWidth - labelWidth / 2,
            Math.max(padding.left + labelWidth / 2, x + labelShift)
          );
          const rawLabelY = kind === "trough" ? y + labelOffset : y - labelOffset;
          const labelCenterY = Math.min(
            padding.top + chartHeight - labelHeight / 2,
            Math.max(padding.top + labelHeight / 2, rawLabelY)
          );
          return (
            <g key={`minute-funding-turn-${row.funding_time}-${kind}-${index}`} className={`pair-minute-funding-turning pair-minute-funding-turning-${kind}`}>
              <title>{`${time(row.funding_time)} 关键净费率 ${signedPct(value, 4)}`}</title>
              <line className="pair-minute-funding-leader" x1={x} y1={y} x2={labelCenterX} y2={labelCenterY} />
              <circle className="pair-minute-funding-turning-dot" cx={x} cy={y} r="4" />
              <rect
                className="pair-minute-funding-label-bg"
                x={labelCenterX - labelWidth / 2}
                y={labelCenterY - labelHeight / 2}
                width={labelWidth}
                height={labelHeight}
                rx="5"
              />
              <text className="pair-minute-funding-label" x={labelCenterX} y={labelCenterY + 4} textAnchor="middle">
                {signedPct(value, 4)}
              </text>
            </g>
          );
        })}
        <circle
          className={`pair-funding-chart-current-point pair-funding-chart-current-${latestTone}`}
          cx={xAt(latest?.funding_time ?? rows[rows.length - 1].funding_time)}
          cy={yAt(latestValue)}
          r="4.2"
        />
      </svg>
      <div className="pair-funding-chart-legend">
        <span className="pair-funding-legend-realtime">分钟记录样本</span>
      </div>
      {rows.length < 2 ? (
        <Typography.Text type="secondary">当前只有 1 个分钟点，继续记录后会自动连成曲线。</Typography.Text>
      ) : null}
      {status?.warnings.length ? <Alert type="warning" message={status.warnings.join("；")} showIcon /> : null}
    </div>
  );
}

function diagnosticEventStatusLabel(status: string): string {
  if (status === "muted") {
    return "已静默";
  }
  if (status === "sent") {
    return "已发送";
  }
  if (status === "failed") {
    return "发送失败";
  }
  return status || "未知";
}

function PairSpreadDiagnosticCard({
  result,
  thresholdPct,
  diagnostic,
  loading,
  error,
  onThresholdChange,
  onSaveThreshold,
  onDiagnose
}: {
  result: PairSpreadQueryResult | null;
  thresholdPct: number;
  diagnostic: PairSpreadDiagnosticResult | null;
  loading: boolean;
  error: string;
  onThresholdChange: (value: number) => void;
  onSaveThreshold: () => void;
  onDiagnose: () => void;
}) {
  const diagnosticColumns = useMemo<ColumnsType<PairSpreadDiagnosticRule>>(
    () => [
      {
        title: "规则",
        dataIndex: "name",
        width: 150,
        render: (value: string, row) => (
          <span className="pair-diagnostic-rule-name">
            <span>{value}</span>
            <Typography.Text type="secondary">{row.id}</Typography.Text>
          </span>
        )
      },
      {
        title: "范围",
        dataIndex: "matches_pair_scope",
        width: 92,
        render: (value: boolean, row) => (
          <Tag color={!row.enabled ? undefined : value ? "green" : "red"}>
            {!row.enabled ? "已关闭" : value ? "匹配" : "不匹配"}
          </Tag>
        )
      },
      {
        title: "阈值 / 连续",
        key: "threshold",
        width: 150,
        render: (_value: unknown, row) => (
          <span className="pair-diagnostic-rule-threshold">
            <span>开仓 ≥ {signedPct(row.min_open_spread_pct)}</span>
            <span>连续 {row.consecutive_hits} 轮</span>
          </span>
        )
      },
      {
        title: "判断",
        dataIndex: "reasons",
        render: (value: string[]) => (
          <span className="pair-diagnostic-reasons">
            {value.length ? value.join("；") : "没有额外判断"}
          </span>
        )
      }
    ],
    []
  );
  const eventColumns = useMemo<ColumnsType<PairSpreadDiagnosticEvent>>(
    () => [
      {
        title: "时间",
        dataIndex: "created_at",
        width: 126,
        render: (value: string) => fullTime(value)
      },
      {
        title: "状态",
        dataIndex: "status",
        width: 92,
        render: (value: string) => (
          <Tag color={value === "sent" ? "green" : value === "muted" ? "orange" : "red"}>
            {diagnosticEventStatusLabel(value)}
          </Tag>
        )
      },
      {
        title: "原因 / 事件消息",
        dataIndex: "message",
        render: (value: string) => (
          <Typography.Text className="pair-diagnostic-event-message" ellipsis={{ tooltip: value }}>
            {value}
          </Typography.Text>
        )
      }
    ],
    []
  );
  const longestRunLabel = diagnostic
    ? diagnostic.longest_run.point_count > 0
      ? `${diagnostic.longest_run.point_count} 个连续 ${intervalLabel(diagnostic.interval_seconds)}点`
      : "没有连续超过阈值"
    : "-";
  const verdictType = diagnostic && diagnostic.points_over_threshold > 0 ? "success" : "info";
  const verdictMessage = diagnostic
    ? diagnostic.points_over_threshold > 0
      ? `历史窗口内有 ${diagnostic.points_over_threshold} 个点达到 ${signedPct(diagnostic.threshold_pct)}，峰值 ${signedPct(diagnostic.peak_spread_pct)}。这证明历史上出现过候选机会，但仍需结合实时盘口复核。`
      : `历史窗口内没有点达到 ${signedPct(diagnostic.threshold_pct)}，暂时不能仅凭这段历史数据判断监控漏报。`
    : "点击“诊断监控”后，才会查询历史价差并读取告警事件。";

  return (
    <section className="pair-detail-card pair-diagnostic-card">
      <div className="pair-detail-head pair-diagnostic-head">
        <div>
          <Typography.Title level={5}>监控诊断</Typography.Title>
          <Typography.Text type="secondary">
            只在点击诊断时查询，不会因修改小时或点击保存预设而触发查询
          </Typography.Text>
        </div>
        <div className="pair-diagnostic-tools">
          <InputNumber
            aria-label="监控诊断阈值"
            addonBefore="阈值"
            min={0}
            max={100_000}
            precision={4}
            step={0.1}
            value={thresholdPct}
            disabled={!result || loading}
            onChange={(value) => onThresholdChange(clampDiagnosticThreshold(value))}
          />
          <Button
            icon={<SaveOutlined />}
            disabled={!result || loading}
            onClick={onSaveThreshold}
          >
            记住阈值
          </Button>
          <Button
            type="primary"
            icon={<SearchOutlined />}
            loading={loading}
            disabled={!result}
            onClick={onDiagnose}
          >
            诊断监控
          </Button>
        </div>
      </div>
      {error ? <Alert type="error" message={error} showIcon /> : null}
      {!diagnostic ? (
        <div className="pair-diagnostic-empty">{verdictMessage}</div>
      ) : (
        <>
          <Alert type={verdictType} message={verdictMessage} showIcon />
          <div className="pair-diagnostic-metrics">
            <div>
              <Typography.Text type="secondary">历史峰值</Typography.Text>
              <strong>{signedPct(diagnostic.peak_spread_pct)}</strong>
              <span>{fullTime(diagnostic.peak_at)}</span>
            </div>
            <div>
              <Typography.Text type="secondary">超过阈值</Typography.Text>
              <strong>{diagnostic.points_over_threshold} 个点</strong>
              <span>
                {fullTime(diagnostic.first_over_threshold_at)} 至 {fullTime(diagnostic.last_over_threshold_at)}
              </span>
            </div>
            <div>
              <Typography.Text type="secondary">最长连续</Typography.Text>
              <strong>{longestRunLabel}</strong>
              <span>{fullTime(diagnostic.longest_run.start_at)} 至 {fullTime(diagnostic.longest_run.end_at)}</span>
            </div>
            <div>
              <Typography.Text type="secondary">告警事件</Typography.Text>
              <strong>
                {diagnostic.alert_events.total} 条
                <small>
                  {" "}
                  发送 {diagnostic.alert_events.sent} / 静默 {diagnostic.alert_events.muted}
                </small>
              </strong>
              <span>{diagnostic.alert_events.latest_status ? `最近：${diagnosticEventStatusLabel(diagnostic.alert_events.latest_status)}` : "窗口内暂无事件"}</span>
            </div>
          </div>
          <div className="pair-diagnostic-notes">
            {diagnostic.notes.map((note) => (
              <Typography.Text key={note} type="secondary">
                {note}
              </Typography.Text>
            ))}
          </div>
          <div className="pair-diagnostic-section">
            <div className="pair-diagnostic-section-head">
              <Typography.Text strong>规则匹配</Typography.Text>
              <Tag>{diagnostic.inferred_type} · {intervalLabel(diagnostic.interval_seconds)}历史数据</Tag>
            </div>
            {diagnostic.alert_rules.length ? (
              <Table<PairSpreadDiagnosticRule>
                rowKey="id"
                columns={diagnosticColumns}
                dataSource={diagnostic.alert_rules}
                pagination={false}
                size="small"
                tableLayout="fixed"
                scroll={{ x: 720 }}
              />
            ) : (
              <Typography.Text type="secondary">当前实例没有可读取的实时告警规则。</Typography.Text>
            )}
          </div>
          <div className="pair-diagnostic-section">
            <div className="pair-diagnostic-section-head">
              <Typography.Text strong>窗口内告警事件</Typography.Text>
              <Tag>{diagnostic.alert_events.events.length} 条明细</Tag>
            </div>
            {diagnostic.alert_events.events.length ? (
              <Table<PairSpreadDiagnosticEvent>
                rowKey={(row) => `${row.created_at}-${row.rule_id}-${row.status}`}
                columns={eventColumns}
                dataSource={diagnostic.alert_events.events}
                pagination={false}
                size="small"
                tableLayout="fixed"
                scroll={{ x: 620 }}
              />
            ) : (
              <Typography.Text type="secondary">窗口内没有找到这个标的的告警事件。</Typography.Text>
            )}
          </div>
        </>
      )}
    </section>
  );
}

type PairSpreadChartOverlayProps = {
  premiumEnabled?: boolean;
  premiumLoading?: boolean;
  premiumSupported?: boolean;
  premiumCompare?: PairPremiumCompareResult | null;
  onTogglePremium?: (enabled: boolean) => void;
  fundingRecordSamples?: PairSpreadRealtimeFundingPoint[];
  fundingRecordWatched?: boolean;
};

function finiteMinMax(values: readonly number[], includeZero = false): [number, number] {
  let minVal = includeZero ? 0 : Infinity;
  let maxVal = includeZero ? 0 : -Infinity;
  for (let i = 0; i < values.length; i += 1) {
    const v = values[i];
    if (!Number.isFinite(v)) continue;
    if (v < minVal) minVal = v;
    if (v > maxVal) maxVal = v;
  }
  if (!Number.isFinite(minVal) || !Number.isFinite(maxVal)) return [0, 1];
  return [minVal, maxVal];
}

function v1SignedPct(value: number | null | undefined, digits = 4): string {
  if (typeof value !== "number" || !Number.isFinite(value)) return "—";
  const rounded = Number(value.toFixed(digits));
  const normalized = Object.is(rounded, -0) || rounded === 0 ? 0 : rounded;
  return `${normalized >= 0 ? "+" : ""}${normalized.toFixed(digits)}%`;
}

function svgBadgeWidth(text: string, minWidth = 88): number {
  let width = 16;
  for (const ch of text) {
    width += ch.charCodeAt(0) > 0x7f ? 11.5 : 6.8;
  }
  return Math.max(minWidth, Math.ceil(width));
}

// 仅在「蓝线(盘面价差) > 灰虚线(回归底线)」处生成淡绿阴影路径（含交叉点线性插值、断采缺口隔离、溢价缺桶断开，7天大数据量自动抽稀至亚像素级）
function buildMispricingBandPath(
  points: readonly PairSpreadPoint[],
  pointMs: readonly number[],
  baseline: readonly BaselinePoint[],
  gapBeforeIndices: ReadonlySet<number>,
  maxBaselineGapSec: number,
  xAt: (index: number) => number,
  yAt: (value: number) => number
): string {
  if (points.length < 2 || baseline.length < 2) return "";
  const firstBaseSec = baseline[0].time;
  const lastBaseSec = baseline[baseline.length - 1].time;
  const step = points.length > 2000 ? Math.max(1, Math.floor(points.length / 1500)) : 1;
  // 抽稀时强制保留所有断采边界（g - 1 与 g），避免抽稀区间跨越断采缺口错误连线
  const idxSet = new Set<number>();
  for (let i = 0; i < points.length; i += step) idxSet.add(i);
  idxSet.add(points.length - 1);
  for (const g of gapBeforeIndices) {
    if (g > 0 && g < points.length) {
      idxSet.add(g - 1);
      idxSet.add(g);
    }
  }
  const indices = [...idxSet].sort((a, b) => a - b);

  let ptr = 0;
  const baseAt = (sec: number): number | null => {
    if (sec < firstBaseSec || sec > lastBaseSec) return null;
    while (ptr + 1 < baseline.length && baseline[ptr + 1].time < sec) ptr += 1;
    const left = baseline[ptr];
    const right = baseline[ptr + 1];
    if (!right || right.time === left.time) return left.value;
    if (right.time - left.time > maxBaselineGapSec) {
      return sec === left.time ? left.value : sec === right.time ? right.value : null;
    }
    const frac = (sec - left.time) / (right.time - left.time);
    return left.value + (right.value - left.value) * frac;
  };

  const parts: string[] = [];
  for (let k = 1; k < indices.length; k += 1) {
    const i0 = indices[k - 1];
    const i1 = indices[k];
    if (gapBeforeIndices.has(i1)) continue;
    const s0 = points[i0].spread_pct;
    const s1 = points[i1].spread_pct;
    if (!Number.isFinite(s0) || !Number.isFinite(s1)) continue;
    const b0 = baseAt(pointMs[i0] / 1000);
    const b1 = baseAt(pointMs[i1] / 1000);
    if (b0 === null || b1 === null) continue;
    const d0 = s0 - b0;
    const d1 = s1 - b1;
    if (d0 <= 0 && d1 <= 0) continue;
    const x0 = xAt(i0);
    const x1 = xAt(i1);
    const ys0 = yAt(s0);
    const ys1 = yAt(s1);
    const yb0 = yAt(b0);
    const yb1 = yAt(b1);
    if (d0 >= 0 && d1 >= 0) {
      parts.push(
        `M ${x0.toFixed(1)} ${ys0.toFixed(1)} L ${x1.toFixed(1)} ${ys1.toFixed(1)} L ${x1.toFixed(1)} ${yb1.toFixed(1)} L ${x0.toFixed(1)} ${yb0.toFixed(1)} Z`
      );
    } else {
      const frac = Math.abs(d0) / (Math.abs(d0) + Math.abs(d1));
      const xc = x0 + (x1 - x0) * frac;
      const yc = yAt(b0 + (b1 - b0) * frac);
      if (d0 > 0) {
        parts.push(`M ${x0.toFixed(1)} ${ys0.toFixed(1)} L ${xc.toFixed(1)} ${yc.toFixed(1)} L ${x0.toFixed(1)} ${yb0.toFixed(1)} Z`);
      } else {
        parts.push(`M ${xc.toFixed(1)} ${yc.toFixed(1)} L ${x1.toFixed(1)} ${ys1.toFixed(1)} L ${x1.toFixed(1)} ${yb1.toFixed(1)} Z`);
      }
    }
  }
  return parts.join(" ");
}

function clippedStepSegments(
  rows: readonly ValuePoint[],
  startSec: number,
  endSec: number
): Array<{ startSec: number; endSec: number; value: number }> {
  if (!rows.length || endSec < startSec) return [];
  const anchors: ValuePoint[] = [];
  const before = latestAt(rows, startSec);
  if (before && before.time < startSec) {
    anchors.push({ time: startSec as ValuePoint["time"], value: before.value });
  }
  for (const row of rows) {
    if (row.time >= startSec && row.time <= endSec) {
      anchors.push(row);
    }
  }
  // 当短窗口无历史结算、仅有观察时间略晚于末桶的 current 实时费率点时，钳制延伸到当前窗口避免费率区消失
  if (!anchors.length) {
    const trailing = rows[rows.length - 1];
    if (trailing && trailing.time >= startSec) {
      anchors.push({ time: startSec as ValuePoint["time"], value: trailing.value });
    }
  }
  if (!anchors.length) return [];
  const segments: Array<{ startSec: number; endSec: number; value: number }> = [];
  for (let i = 0; i < anchors.length; i += 1) {
    const cur = anchors[i];
    const nextSec = i + 1 < anchors.length ? anchors[i + 1].time : endSec;
    if (nextSec >= cur.time) {
      segments.push({ startSec: cur.time, endSec: nextSec, value: cur.value });
    }
  }
  return segments;
}

export function PairSpreadChart({
  result,
  onRangeSelect,
  onRangeClear,
  templateLines,
  premiumEnabled = false,
  premiumLoading = false,
  premiumSupported = false,
  premiumCompare = null,
  onTogglePremium,
  fundingRecordSamples,
  fundingRecordWatched = false
}: PairSpreadChartOverlayProps & {
  templateLines?: TemplateLines | null;
  result: PairSpreadQueryResult | null;
  onRangeSelect?: (start: number, end: number) => void;
  onRangeClear?: () => void;
}) {
  const [hoveredIndex, setHoveredIndex] = useState<number | null>(null);
  const [splitRates, setSplitRates] = useState(readSplitFundingRates);
  const [showBaseline, setShowBaseline] = useState(readShowPremiumDiff);
  const [expandLegPremiums, setExpandLegPremiums] = useState(readExpandLegPremiums);
  const svgRef = useRef<SVGSVGElement>(null);
  const dragRef = useRef<number | null>(null);
  const [dragRange, setDragRange] = useState<{ start: number; end: number } | null>(null);
  const [selectedRange, setSelectedRange] = useState<{ start: number; end: number } | null>(null);
  const ratioMode = pairUsesRatio(result);
  const metric = ratioMode ? formatPriceRatio : signedPct;
  const displayPoints = useMemo(() => pairDisplayPoints(result), [result]);
  const points = useMemo(() => ratioChartPoints(displayPoints, ratioMode), [displayPoints, ratioMode]);
  const syncData = useMemo(
    () => chartData(result, displayPoints, { premiumCompare: premiumEnabled ? premiumCompare : null, fundingRecordSamples }),
    [result, displayPoints, premiumEnabled, premiumCompare, fundingRecordSamples]
  );
  const width = 1180;
  const paddingLeft = ratioMode ? 78 : 56;
  const padding = { top: 24, right: 28, bottom: 34, left: paddingLeft };
  const chartWidth = width - padding.left - padding.right;
  // 统一以 UTC 解析毫秒时间戳，避免无 Z 的 naive 时间串与 syncData.utcSeconds 跨时区错位
  const pointMs = useMemo(
    () => points.map((pt) => utcMs(pt.bucket_at) ?? Date.parse(pt.bucket_at)),
    [points]
  );
  const timeScale = useMemo(
    () => buildTimeScale(
      points.map((pt, idx) => {
        const ms = pointMs[idx];
        return Number.isFinite(ms) ? { bucket_at: new Date(ms).toISOString() } : pt;
      }),
      chartWidth
    ),
    [points, pointMs, chartWidth]
  );

  // 将所有与悬停/拖选无关的序列过滤、拐点检测、坐标映射与 SVG 路径缓存到 useMemo，保证 7 天大数据量下 60fps 悬停
  const layout = useMemo(() => {
    if (!result || points.length === 0) return null;
    const startMs = pointMs[0];
    const endMs = pointMs[pointMs.length - 1];
    const startSec = Math.floor(startMs / 1000);
    const endSec = Math.floor(endMs / 1000);
    const rightEdge = padding.left + chartWidth;
    const xOfMs = (ms: number) => padding.left + Math.max(0, Math.min(chartWidth, timeScale.xOf(ms)));
    const xAt = (index: number) => padding.left + timeScale.xOf(pointMs[index]);

    // 溢价起点按桶对齐，避免 5s/10s 非整分首点裁掉首分钟 :00 溢价桶；右边界放宽 1 个桶，避免后发的实时 current 被 endSec 误裁
    const startPremBucketSec = Math.floor(startSec / syncData.premiumBucketSec) * syncData.premiumBucketSec;
    const endPremLimitSec = endSec + syncData.premiumBucketSec;
    const visibleLeftPrem = syncData.leftPremium.filter((pt) => pt.time >= startPremBucketSec && pt.time <= endPremLimitSec);
    const visibleRightPrem = syncData.rightPremium.filter((pt) => pt.time >= startPremBucketSec && pt.time <= endPremLimitSec);
    const visibleBaseline = syncData.indexBaseline.filter((pt) => pt.time >= startPremBucketSec && pt.time <= endPremLimitSec);
    const hasLegPremData = Boolean(premiumEnabled && !ratioMode && (visibleLeftPrem.length > 0 || visibleRightPrem.length > 0));
    const hasBaselineData = Boolean(premiumEnabled && !ratioMode && syncData.canOverlayPremiumDiff && visibleBaseline.length > 0);
    const showBaselineOverlay = Boolean(hasBaselineData && showBaseline);
    const baselineIsSparse = syncData.baselineKind === "sparse";
    const allowMispricingBand = Boolean(showBaselineOverlay && !baselineIsSparse && !syncData.baselineUnstable);
    const showLegPremiumPane = Boolean(hasLegPremData && expandLegPremiums);
    const netFundingSegments = clippedStepSegments(syncData.netFunding, startSec, endSec);
    const leftFundingSegments = clippedStepSegments(syncData.leftFunding, startSec, endSec);
    const rightFundingSegments = clippedStepSegments(syncData.rightFunding, startSec, endSec);
    const showFundingPane = !ratioMode && (netFundingSegments.length > 0 || leftFundingSegments.length > 0 || rightFundingSegments.length > 0);
    const multiPane = showBaselineOverlay || showFundingPane || showLegPremiumPane;
    const v1PaneMode = showLegPremiumPane && showFundingPane
      ? "3pane"
      : showFundingPane || showLegPremiumPane || showBaselineOverlay
        ? "2pane"
        : "1pane";

    const paneGap = 16;
    const chartHeight = showLegPremiumPane ? 228 : showFundingPane ? 248 : 272;
    const fundTop = padding.top + chartHeight + paneGap;
    const fundHeight = 112;
    const premTop = (showFundingPane ? fundTop + fundHeight : padding.top + chartHeight) + paneGap;
    const premHeight = 118;
    const bottomPaneBottom = showLegPremiumPane
      ? premTop + premHeight
      : showFundingPane
        ? fundTop + fundHeight
        : padding.top + chartHeight;
    const height = bottomPaneBottom + padding.bottom;

    const values = points.map((point) => point.spread_pct).filter((value) => Number.isFinite(value));
    const templateValues = templateLines ? Object.entries(templateLines).flatMap(([key, value]) => {
      const priceVal = thresholdMetric(value, ratioMode);
      return priceVal === null ? [] : [{ key, value: priceVal }];
    }) : [];
    values.push(...templateValues.map((line) => line.value));
    if (showBaselineOverlay) {
      values.push(0);
      for (const pt of visibleBaseline) values.push(pt.value);
    }
    const [minValue, maxValue] = finiteMinMax(values);
    const span = maxValue - minValue || Math.max(Math.abs(maxValue), 1);
    const min = minValue - span * 0.14;
    const max = maxValue + span * 0.18;
    const spreadAxisDigits = span < 4 ? 2 : span < 12 ? 1 : 0;
    const gapBeforeIndices = new Set(timeScale.gaps.map((gap) => gap.afterIndex));
    const plotTop1 = multiPane ? padding.top + 22 : padding.top;
    const plotH1 = multiPane ? chartHeight - 28 : chartHeight;
    const yAt = (value: number) => plotTop1 + ((max - value) / (max - min)) * plotH1;
    const baselineValue = min <= 0 && max >= 0 ? 0 : minValue > 0 ? min : max;
    const baselineY = yAt(baselineValue);

    const premValues = [...visibleLeftPrem.map((pt) => pt.value), ...visibleRightPrem.map((pt) => pt.value)];
    const [premMinRaw, premMaxRaw] = finiteMinMax(premValues, true);
    const premSpan = premMaxRaw - premMinRaw || 0.4;
    const premMin = premMinRaw - premSpan * 0.2;
    const premMax = premMaxRaw + premSpan * 0.24;
    const yPrem = (value: number) => premTop + 20 + ((premMax - value) / (premMax - premMin)) * (premHeight - 26);
    const premAxisDigits = premSpan < 2 ? 2 : 1;

    const fundValues = splitRates
      ? [...leftFundingSegments.map((seg) => seg.value), ...rightFundingSegments.map((seg) => seg.value)]
      : netFundingSegments.map((seg) => seg.value);
    const [fundMinRaw, fundMaxRaw] = finiteMinMax(fundValues, true);
    const fundSpan = fundMaxRaw - fundMinRaw || 0.04;
    const fundMin = fundMinRaw - fundSpan * 0.2;
    const fundMax = fundMaxRaw + fundSpan * 0.26;
    const yFund = (value: number) => fundTop + 20 + ((fundMax - value) / (fundMax - fundMin)) * (fundHeight - 26);
    const yFundZero = yFund(0);
    const fundAxisDigits = fundSpan < 0.2 ? 3 : 2;

    const maxPremGapSec = syncData.premiumBucketSec * 2;
    const isolatedValuePoints = <T extends ValuePoint>(rows: readonly T[]): T[] => {
      if (rows.length <= 1) return [...rows];
      return rows.filter((pt, idx) => {
        const leftGap = idx === 0 ? Infinity : pt.time - rows[idx - 1].time;
        const rightGap = idx === rows.length - 1 ? Infinity : rows[idx + 1].time - pt.time;
        return leftGap > maxPremGapSec && rightGap > maxPremGapSec;
      });
    };
    const polylineFromValuePoints = (rows: readonly ValuePoint[], yMapper: (v: number) => number) => {
      const segments: string[] = [];
      for (let idx = 1; idx < rows.length; idx += 1) {
        const prev = rows[idx - 1];
        const cur = rows[idx];
        if (cur.time - prev.time > maxPremGapSec) continue;
        const isContinue = idx > 1 && prev.time - rows[idx - 2].time <= maxPremGapSec;
        if (!isContinue) {
          segments.push(`M ${xOfMs(prev.time * 1000).toFixed(2)} ${yMapper(prev.value).toFixed(2)}`);
        }
        segments.push(`L ${xOfMs(cur.time * 1000).toFixed(2)} ${yMapper(cur.value).toFixed(2)}`);
      }
      return segments.join(" ");
    };

    const stepPathFromSegments = (
      segments: ReadonlyArray<{ startSec: number; endSec: number; value: number }>,
      yMapper: (v: number) => number
    ) =>
      segments
        .map((seg, idx) => {
          const rawX1 = xOfMs(seg.startSec * 1000);
          const rawX2 = xOfMs(seg.endSec * 1000);
          const x1 = Math.min(rawX1, rightEdge - 1.5);
          const x2 = Math.min(rightEdge, Math.max(x1 + 1.5, rawX2));
          const y = yMapper(seg.value).toFixed(2);
          return idx === 0
            ? `M ${x1.toFixed(2)} ${y} L ${x2.toFixed(2)} ${y}`
            : `L ${x1.toFixed(2)} ${y} L ${x2.toFixed(2)} ${y}`;
        })
        .join(" ");

    // 将任意数量净费率段合并为 4 条常数 SVG <path>（正/负填充 + 正/负顶边），避免 7 天分钟记录膨胀数万 DOM 节点
    const posFillParts: string[] = [];
    const posStrokeParts: string[] = [];
    const negFillParts: string[] = [];
    const negStrokeParts: string[] = [];
    if (showFundingPane && !splitRates) {
      const zeroStr = yFundZero.toFixed(2);
      for (const seg of netFundingSegments) {
        const rawX1 = xOfMs(seg.startSec * 1000);
        const rawX2 = xOfMs(seg.endSec * 1000);
        const x1 = Math.min(rawX1, rightEdge - 1.5);
        const x2 = Math.min(rightEdge, Math.max(x1 + 1.5, rawX2));
        const x1s = x1.toFixed(2);
        const x2s = x2.toFixed(2);
        const ys = yFund(seg.value).toFixed(2);
        const rectPath = `M ${x1s} ${zeroStr} L ${x1s} ${ys} L ${x2s} ${ys} L ${x2s} ${zeroStr} Z`;
        const strokePath = `M ${x1s} ${ys} L ${x2s} ${ys}`;
        if (seg.value >= 0) {
          posFillParts.push(rectPath);
          posStrokeParts.push(strokePath);
        } else {
          negFillParts.push(rectPath);
          negStrokeParts.push(strokePath);
        }
      }
    }

    const firstFundSeg = splitRates
      ? (leftFundingSegments[0] && rightFundingSegments[0]
        ? (leftFundingSegments[0].startSec <= rightFundingSegments[0].startSec ? leftFundingSegments[0] : rightFundingSegments[0])
        : (leftFundingSegments[0] ?? rightFundingSegments[0]))
      : netFundingSegments[0];
    const noFundGapWidth = showFundingPane && firstFundSeg
      ? Math.max(0, xOfMs(firstFundSeg.startSec * 1000) - padding.left)
      : 0;

    const spanHours = chartSpanHours(points);
    const hourlyTicks = spanHours > 12 && spanHours <= 26;
    const ticks = chartTicks(points, hourlyTicks ? 25 : spanHours <= 12 ? 13 : spanHours >= 168 ? 7 : 6);
    const turningPoints = chartTurningPoints(points);

    const mispricingBandD = allowMispricingBand
      ? buildMispricingBandPath(points, pointMs, visibleBaseline, gapBeforeIndices, maxPremGapSec, xAt, yAt)
      : "";
    const baselineDots = baselineIsSparse ? visibleBaseline : isolatedValuePoints(visibleBaseline);
    const leftPremDots = syncData.leftPremiumSparse ? visibleLeftPrem : isolatedValuePoints(visibleLeftPrem);
    const rightPremDots = syncData.rightPremiumSparse ? visibleRightPrem : isolatedValuePoints(visibleRightPrem);

    return {
      visibleLeftPrem,
      visibleRightPrem,
      visibleBaseline,
      baselineDots,
      leftPremDots,
      rightPremDots,
      baselineIsSparse,
      allowMispricingBand,
      hasLegPremData,
      hasBaselineData,
      showBaselineOverlay,
      showLegPremiumPane,
      leftFundingSegments,
      rightFundingSegments,
      showFundingPane,
      noFundGapWidth,
      multiPane,
      v1PaneMode,
      chartHeight,
      premTop,
      premHeight,
      fundTop,
      fundHeight,
      bottomPaneBottom,
      height,
      templateValues,
      min,
      max,
      spreadAxisDigits,
      premMin,
      premMax,
      premAxisDigits,
      fundMin,
      fundMax,
      fundAxisDigits,
      xOfMs,
      xAt,
      yAt,
      yPrem,
      yFund,
      spreadAreaD: spreadAreaPath(points, xAt, yAt, baselineY, gapBeforeIndices),
      spreadLineD: spreadLinePath(points, xAt, yAt, gapBeforeIndices),
      baselineD: !baselineIsSparse && visibleBaseline.length > 1 ? polylineFromValuePoints(visibleBaseline, yAt) : "",
      mispricingBandD,
      leftPremD: !syncData.leftPremiumSparse && visibleLeftPrem.length > 1 ? polylineFromValuePoints(visibleLeftPrem, yPrem) : "",
      rightPremD: !syncData.rightPremiumSparse && visibleRightPrem.length > 1 ? polylineFromValuePoints(visibleRightPrem, yPrem) : "",
      leftFundD: leftFundingSegments.length > 0 ? stepPathFromSegments(leftFundingSegments, yFund) : "",
      rightFundD: rightFundingSegments.length > 0 ? stepPathFromSegments(rightFundingSegments, yFund) : "",
      netPosFillD: posFillParts.join(" "),
      netPosStrokeD: posStrokeParts.join(" "),
      netNegFillD: negFillParts.join(" "),
      netNegStrokeD: negStrokeParts.join(" "),
      spanHours,
      hourlyTicks,
      ticks,
      turningPoints
    };
  }, [
    result,
    points,
    pointMs,
    syncData,
    timeScale,
    ratioMode,
    premiumEnabled,
    showBaseline,
    expandLegPremiums,
    splitRates,
    templateLines,
    padding.left,
    padding.top,
    padding.bottom,
    chartWidth
  ]);

  const plotXOf = useCallback((clientX: number) => {
    const bounds = svgRef.current?.getBoundingClientRect();
    if (!bounds || bounds.width <= 0) return null;
    return Math.min(chartWidth, Math.max(0, (clientX - bounds.left) / bounds.width * width - padding.left));
  }, [chartWidth, padding.left]);
  const clearRange = useCallback(() => {
    dragRef.current = null;
    setDragRange(null);
    setSelectedRange(null);
    onRangeClear?.();
  }, [onRangeClear]);

  useEffect(() => {
    const move = (event: MouseEvent) => {
      const start = dragRef.current;
      if (start === null) return;
      const end = plotXOf(event.clientX);
      if (end !== null) setDragRange({ start, end });
    };
    const finish = (event: MouseEvent) => {
      if (event.button !== 0 || dragRef.current === null) return;
      const start = dragRef.current;
      const end = plotXOf(event.clientX);
      const renderedWidth = svgRef.current?.getBoundingClientRect().width ?? 0;
      dragRef.current = null;
      setDragRange(null);
      if (end === null || Math.abs(end - start) * renderedWidth / width < 8) return;
      const startMs = Math.round(timeScale.tOf(Math.min(start, end)));
      const endMs = Math.round(timeScale.tOf(Math.max(start, end)));
      if (endMs <= startMs) return;
      setSelectedRange({ start: startMs, end: endMs });
      onRangeSelect?.(startMs, endMs);
    };
    const escape = (event: KeyboardEvent) => { if (event.key === "Escape") clearRange(); };
    const cancelDrag = () => { dragRef.current = null; setDragRange(null); };
    window.addEventListener("mousemove", move);
    window.addEventListener("mouseup", finish);
    window.addEventListener("keydown", escape);
    window.addEventListener("blur", cancelDrag);
    return () => {
      window.removeEventListener("mousemove", move);
      window.removeEventListener("mouseup", finish);
      window.removeEventListener("keydown", escape);
      window.removeEventListener("blur", cancelDrag);
    };
  }, [plotXOf, timeScale, onRangeSelect, clearRange]);

  if (!result || points.length === 0 || !layout) {
    return <div className="pair-chart-empty">暂无查询结果</div>;
  }

  const {
    visibleLeftPrem,
    visibleRightPrem,
    visibleBaseline,
    baselineDots,
    leftPremDots,
    rightPremDots,
    baselineIsSparse,
    allowMispricingBand,
    hasLegPremData,
    hasBaselineData,
    showBaselineOverlay,
    showLegPremiumPane,
    leftFundingSegments,
    rightFundingSegments,
    showFundingPane,
    noFundGapWidth,
    multiPane,
    v1PaneMode,
    chartHeight,
    premTop,
    premHeight,
    fundTop,
    fundHeight,
    bottomPaneBottom,
    height,
    templateValues,
    min,
    max,
    spreadAxisDigits,
    premMin,
    premMax,
    premAxisDigits,
    fundMin,
    fundMax,
    fundAxisDigits,
    xOfMs,
    xAt,
    yAt,
    yPrem,
    yFund,
    spreadAreaD,
    spreadLineD,
    baselineD,
    mispricingBandD,
    leftPremD,
    rightPremD,
    leftFundD,
    rightFundD,
    netPosFillD,
    netPosStrokeD,
    netNegFillD,
    netNegStrokeD,
    spanHours,
    hourlyTicks,
    ticks,
    turningPoints
  } = layout;

  const latestPoint = points[points.length - 1];
  const latestTone = ratioMode ? "neutral" : fundingRateTone(latestPoint.spread_pct);
  const hoveredPoint = hoveredIndex === null ? null : points[hoveredIndex] ?? null;
  const hoveredX = hoveredPoint && hoveredIndex !== null ? xAt(hoveredIndex) : null;
  const hoveredY = hoveredPoint ? yAt(hoveredPoint.spread_pct) : null;

  const activePoint = hoveredPoint ?? latestPoint;
  const activeSec = utcSeconds(activePoint.bucket_at);
  const activeBucketSec = activeSec === null ? null : Math.floor(activeSec / syncData.premiumBucketSec) * syncData.premiumBucketSec;
  const liveToleranceSec = Math.max(syncData.premiumBucketSec * 2, 300);
  const pickActivePrem = <T extends { time: number }>(rows: readonly T[]): T | undefined => {
    if (activeBucketSec === null || activeSec === null) return undefined;
    if (hoveredPoint === null && rows.length > 0) {
      const tail = rows[rows.length - 1];
      if (Math.abs(tail.time - activeSec) <= liveToleranceSec) return tail;
    }
    return exactAt(rows as readonly (T & { time: ValuePoint["time"] })[], activeBucketSec)
      ?? latestWithin(rows, activeBucketSec, syncData.premiumBucketSec);
  };
  const activeLeftPrem = pickActivePrem(syncData.leftPremium);
  const activeRightPrem = pickActivePrem(syncData.rightPremium);
  const activeBaseline = pickActivePrem(syncData.indexBaseline);
  const activeNetFunding = activeSec === null
    ? undefined
    : (hoveredPoint === null
      ? (syncData.netFunding[syncData.netFunding.length - 1] ?? latestAt(syncData.netFunding, activeSec))
      : latestAt(syncData.netFunding, activeSec));
  const activeGap =
    !ratioMode && hasBaselineData && activeBaseline
      ? activePoint.spread_pct - activeBaseline.value
      : null;
  const activeVerdict = readoutVerdict(
    ratioMode,
    activePoint.spread_pct,
    hasBaselineData ? activeBaseline?.value : null,
    activeNetFunding?.value,
    {
      baselineUnstable: syncData.baselineUnstable
    }
  );

  const lastBaseline = visibleBaseline[visibleBaseline.length - 1];
  const lastLeftPrem = visibleLeftPrem[visibleLeftPrem.length - 1];
  const lastRightPrem = visibleRightPrem[visibleRightPrem.length - 1];
  const latestNetFunding = syncData.netFunding[syncData.netFunding.length - 1];

  const tooltipWidth = 184;
  const tooltipHeight = 88;
  const tooltipX =
    hoveredX === null
      ? 0
      : hoveredX + tooltipWidth + 12 <= padding.left + chartWidth
        ? hoveredX + 12
        : hoveredX - tooltipWidth - 12;
  const tooltipY =
    hoveredY === null
      ? 0
      : Math.min(
          padding.top + chartHeight - tooltipHeight,
          Math.max(padding.top, hoveredY - tooltipHeight / 2)
        );
  const handleChartMouseMove = (event: ReactMouseEvent<SVGRectElement>) => {
    const chartCursorX = plotXOf(event.clientX);
    if (chartCursorX === null) return;
    setHoveredIndex(timeScale.nearestIndex(timeScale.tOf(chartCursorX)));
  };
  const selection = dragRange ?? (selectedRange ? {
    start: Math.max(0, Math.min(chartWidth, timeScale.xOf(selectedRange.start))),
    end: Math.max(0, Math.min(chartWidth, timeScale.xOf(selectedRange.end)))
  } : null);

  return (
    <div className="pair-chart-card" data-v1-panes={v1PaneMode}>
      <div className="pair-chart-head">
        <Typography.Title level={5}>{ratioMode ? "价格比值曲线（左 ÷ 右）" : "价差曲线"}</Typography.Title>
        <div className="pair-chart-head-meta">
          <Tag color={latestTone === "positive" ? "red" : latestTone === "negative" ? "green" : undefined}>
            最新 {metric(latestPoint.spread_pct)}
          </Tag>
          {onTogglePremium && !ratioMode ? (
            <Button
              size="small"
              type={premiumEnabled ? "primary" : "default"}
              ghost={premiumEnabled}
              loading={premiumLoading}
              disabled={!premiumSupported && !premiumEnabled}
              aria-pressed={premiumEnabled}
              onClick={() => onTogglePremium(!premiumEnabled)}
            >
              溢价指数
            </Button>
          ) : null}
          {hasBaselineData ? (
            <Button
              size="small"
              type="text"
              aria-pressed={showBaseline}
              style={{ color: "#475569", opacity: showBaseline ? 1 : 0.4 }}
              onClick={() => {
                setShowBaseline((prev) => {
                  const next = !prev;
                  writeShowPremiumDiff(next);
                  return next;
                });
              }}
            >
              回归底线
            </Button>
          ) : null}
          {hasLegPremData ? (
            <Button
              size="small"
              type={expandLegPremiums ? "primary" : "default"}
              ghost={expandLegPremiums}
              aria-pressed={expandLegPremiums}
              onClick={() => {
                setExpandLegPremiums((prev) => {
                  const next = !prev;
                  writeExpandLegPremiums(next);
                  return next;
                });
              }}
            >
              两腿溢价
            </Button>
          ) : null}
          {showFundingPane ? (
            <Button
              size="small"
              type={splitRates ? "primary" : "default"}
              ghost={splitRates}
              aria-pressed={splitRates}
              onClick={() => {
                setSplitRates((prev) => {
                  const next = !prev;
                  writeSplitFundingRates(next);
                  return next;
                });
              }}
            >
              拆看两腿费率
            </Button>
          ) : null}
          <Typography.Text type="secondary">{fullTime(latestPoint.bucket_at)}</Typography.Text>
          <Button size="small" aria-label="清除" disabled={!selection} onClick={clearRange}>清除</Button>
        </div>
      </div>
      <Typography.Text type="secondary">按住鼠标左键拖选区间，松开后估算；按 Esc 或点“清除”取消选区。</Typography.Text>
      {multiPane ? (
        <div
          className={`pair-v2-readout${hoveredPoint ? " pair-v2-readout-hover" : ""}`}
          data-testid="pair-v1-readout"
          role={hoveredPoint ? "status" : undefined}
          style={{ marginTop: 6 }}
        >
          <div className="pair-v2-readout-row1">
            <div className="pair-v2-readout-items">
              <span className="pair-v2-time-pill">{hoveredPoint ? fullTime(activePoint.bucket_at) : `最新 ${fullTime(activePoint.bucket_at)}`}</span>
              <span>{ratioMode ? "价格比值" : "盘面价差"}：<strong style={{ color: "#2f80ed" }}>{metric(activePoint.spread_pct)}</strong></span>
              {hasBaselineData && activeBaseline ? (
                <>
                  <span>
                    vs {activeBaseline.exact ? "回归底线(指数差)" : "回归底线(推算)"}：
                    <strong style={{ color: "#475569" }}>{v1SignedPct(activeBaseline.value, 2)}</strong>
                  </span>
                  {activeGap !== null ? (
                    <span>
                      → 真实偏离：
                      <span className={syncData.baselineUnstable ? "pair-v2-tooltip-warn" : activeGap >= 0.35 ? "pair-v2-tooltip-pos" : activeGap <= 0 ? "pair-v2-tooltip-warn" : undefined}>
                        {v1SignedPct(activeGap, 2)}
                      </span>
                      （{syncData.baselineUnstable
                        ? "底线不稳·勿作回归锚"
                        : activeGap >= 0.35 ? "有回归空间" : activeGap <= 0 ? "低于底线·无肉" : "空间较小"}）
                    </span>
                  ) : null}
                </>
              ) : null}
              {activeNetFunding ? (
                <span>
                  实时净费率：
                  <span className={activeNetFunding.value >= 0 ? "pair-v2-tooltip-pos" : "pair-v2-tooltip-neg"}>
                    {v1SignedPct(activeNetFunding.value, 4)}{syncData.netFundingUnit === "%/h" ? "/h" : ""}（{activeNetFunding.value >= 0 ? "收息" : "付息"}）
                  </span>
                  {" · "}{fundingSourceLabel(activeNetFunding.source)}
                  {syncData.mixedFundingIntervals ? ` · 异周期(${syncData.leftIntervalHours}h/${syncData.rightIntervalHours}h)` : ""}
                </span>
              ) : null}
            </div>
            {activeVerdict ? <span className={`pair-v2-verdict pair-v2-verdict-${activeVerdict.tone}`}>{activeVerdict.text}</span> : null}
          </div>
          <div className="pair-v2-readout-row2">
            {hasLegPremData && (activeLeftPrem || activeRightPrem || activeBaseline) ? (
              <span>
                谁偏了：买腿 <strong style={{ color: "#0891b2" }}>{compactLegLabel(result.leg1, result.leg2)}</strong> {legPremiumPlainText(activeLeftPrem?.value, syncData.leftIsSpot)}
                {" · "}卖腿 <strong style={{ color: "#ea580c" }}>{compactLegLabel(result.leg2, result.leg1)}</strong> {legPremiumPlainText(activeRightPrem?.value, syncData.rightIsSpot)}
              </span>
            ) : null}
            <span>左价：{price(activePoint.leg1_close)} · 右价：{price(activePoint.leg2_close)}</span>
          </div>
        </div>
      ) : null}
      <svg ref={svgRef} className="pair-spread-chart" data-v1-panes={v1PaneMode} role="img" aria-label={ratioMode ? "价格比值曲线" : "均值价差率曲线"} viewBox={`0 0 ${width} ${height}`}>
        <defs>
          <linearGradient id="pairSpreadFill" x1="0" x2="0" y1="0" y2="1">
            <stop offset="0%" stopColor="#2f80ed" stopOpacity="0.18" />
            <stop offset="100%" stopColor="#2f80ed" stopOpacity="0.04" />
          </linearGradient>
          <pattern id="pairV1NoFundHatch" width="8" height="8" patternUnits="userSpaceOnUse" patternTransform="rotate(45)">
            <line x1="0" y1="0" x2="0" y2="8" stroke="#cbd5e1" strokeWidth="1.5" />
          </pattern>
        </defs>
        <rect className="pair-chart-plot-bg" x={padding.left} y={padding.top} width={chartWidth} height={chartHeight} rx="4" />
        {showFundingPane ? (
          <rect className="pair-chart-plot-bg" x={padding.left} y={fundTop} width={chartWidth} height={fundHeight} rx="4" />
        ) : null}
        {showLegPremiumPane ? (
          <rect className="pair-chart-plot-bg" x={padding.left} y={premTop} width={chartWidth} height={premHeight} rx="4" />
        ) : null}
        {timeScale.gaps.map((gap) => (
          <rect
            key={gap.afterIndex}
            className="pair-chart-gap"
            x={padding.left + timeScale.xOf(gap.startMs)}
            y={padding.top}
            width={timeScale.xOf(gap.endMs) - timeScale.xOf(gap.startMs)}
            height={bottomPaneBottom - padding.top}
            fill="#94a3b8"
            fillOpacity="0.12"
            pointerEvents="none"
          />
        ))}
        {[0, 0.25, 0.5, 0.75, 1].map((tick) => {
          const value = max - (max - min) * tick;
          const y = yAt(value);
          return (
            <g key={tick}>
              <line className="pair-chart-grid-line" x1={padding.left} y1={y} x2={padding.left + chartWidth} y2={y} />
              <text className="pair-chart-axis-label" x={padding.left - 10} y={y + 4} textAnchor="end">
                {ratioMode ? formatPriceRatio(value) : formatAxisPct(value, spreadAxisDigits)}
              </text>
            </g>
          );
        })}
        {ticks.map(({ index, point }, tickIndex) => {
          const x = xAt(index);
          const textAnchor = tickIndex === 0 ? "start" : tickIndex === ticks.length - 1 ? "end" : "middle";
          return (
            <g key={point.bucket_at}>
              <line className="pair-chart-time-tick" x1={x} y1={padding.top} x2={x} y2={bottomPaneBottom} />
              <text
                className={`pair-chart-axis-label${hourlyTicks ? " pair-chart-axis-label-hourly" : ""}`}
                x={x}
                y={height - 10}
                textAnchor={textAnchor}
              >
                {chartTime(point.bucket_at, spanHours, hourlyTicks)}
              </text>
            </g>
          );
        })}
        {min <= 0 && max >= 0 ? (
          <line className="pair-chart-zero-line" x1={padding.left} y1={yAt(0)} x2={padding.left + chartWidth} y2={yAt(0)} />
        ) : null}
        {allowMispricingBand && mispricingBandD ? (
          <path className="pair-v1-mispricing-band" d={mispricingBandD} fill="#16a34a" fillOpacity="0.18" pointerEvents="none" />
        ) : null}
        {!allowMispricingBand ? <path className="pair-chart-area" d={spreadAreaD} /> : null}
        {showBaselineOverlay ? (
          <>
            {baselineD ? (
              <path
                className="pair-v1-baseline-line"
                d={baselineD}
                fill="none"
                stroke="#64748b"
                strokeWidth="2"
                strokeDasharray="6 4"
                pointerEvents="none"
              />
            ) : null}
            {baselineDots.map((pt) => (
              <circle
                key={`base-dot-${pt.time}`}
                className="pair-v1-baseline-line pair-v1-baseline-dot"
                cx={xOfMs(pt.time * 1000)}
                cy={yAt(pt.value)}
                r="3.5"
                fill="#64748b"
                pointerEvents="none"
              />
            ))}
          </>
        ) : null}
        <path className="pair-chart-line" d={spreadLineD} />
        {multiPane ? (
          <text className="pair-chart-axis-label" x={padding.left + 8} y={padding.top + 15} style={{ fontWeight: 600 }}>
            {showBaselineOverlay
              ? baselineIsSparse
                ? `① 盘面价差（蓝实线）｜ 回归底线仅${syncData.hasExactLatestBaseline ? "最新实时精确点" : "稀疏实测点"}（含无分钟历史交易所，不画假连线/绿阴影）`
                : syncData.baselineUnstable
                  ? `① 盘面价差（蓝实线）vs 回归底线·${syncData.hasExactBaseline ? "两所指数差" : "推算"}（灰虚线）｜ 指数底线剧烈波动，已停用绿阴影防误导`
                  : `① 盘面价差（蓝实线）vs 回归底线·${syncData.hasExactBaseline ? "两所指数差" : "推算"}（灰虚线）｜ 绿阴影 = 真实可回归偏离空间`
              : ratioMode ? "① 价格比值" : "① 盘面价差（蓝实线）"}
          </text>
        ) : null}
        {multiPane ? (() => {
          const spreadTxt = `价差 ${v1SignedPct(latestPoint.spread_pct, 2)}`;
          const baseTxt = showBaselineOverlay && lastBaseline ? `底线 ${v1SignedPct(lastBaseline.value, 2)}` : "";
          const spreadW = svgBadgeWidth(spreadTxt, 92);
          const baseW = baseTxt ? svgBadgeWidth(baseTxt, 92) : 0;
          const rightEdgeX = padding.left + chartWidth - 4;
          const baseX = rightEdgeX - baseW;
          const spreadX = baseTxt ? baseX - 6 - spreadW : rightEdgeX - spreadW;
          return (
            <g className="pair-v1-right-badges" pointerEvents="none">
              <rect x={spreadX} y={padding.top + 3} width={spreadW} height="18" rx="4" fill="#2563eb" />
              <text x={spreadX + spreadW / 2} y={padding.top + 15.5} textAnchor="middle" fill="#ffffff" fontSize="11" fontWeight="700">
                {spreadTxt}
              </text>
              {baseTxt ? (
                <>
                  <rect x={baseX} y={padding.top + 3} width={baseW} height="18" rx="4" fill="#475569" />
                  <text x={baseX + baseW / 2} y={padding.top + 15.5} textAnchor="middle" fill="#ffffff" fontSize="11" fontWeight="700">
                    {baseTxt}
                  </text>
                </>
              ) : null}
            </g>
          );
        })() : null}
        {templateValues.map(({ key, value }) => <g key={`template-${key}`} data-testid={`template-line-${key}`}>
          <line x1={padding.left} x2={padding.left + chartWidth} y1={yAt(value)} y2={yAt(value)} stroke={key === "open" ? "#1677ff" : "#d97706"} strokeDasharray="6 4" />
          <text x={padding.left + 8} y={yAt(value) - 5} fill={key === "open" ? "#1677ff" : "#d97706"}>{key === "open" ? "模板开仓线" : "模板平仓线"} {metric(value)}</text>
        </g>)}
        <circle
          className={`pair-chart-current-point pair-chart-current-${latestTone}`}
          cx={xAt(points.length - 1)}
          cy={yAt(latestPoint.spread_pct)}
          r="4.6"
        >
          <title>{`${time(latestPoint.bucket_at)} ${ratioMode ? "实时价格比值" : "实时均值价差率"} ${metric(latestPoint.spread_pct)}，差价 ${price(latestPoint.spread_abs)}`}</title>
        </circle>
        {turningPoints.map(({ index, point, kind }, labelIndex) => {
          const x = xAt(index);
          const y = yAt(point.spread_pct);
          const label = metric(point.spread_pct);
          const labelWidth = Math.max(66, label.length * 8 + 12);
          const labelHeight = 22;
          const labelOffset = 22 + (labelIndex % 2) * 12;
          const labelShift = ((labelIndex % 3) - 1) * 10;
          const labelCenterX = Math.min(
            padding.left + chartWidth - labelWidth / 2,
            Math.max(padding.left + labelWidth / 2, x + labelShift)
          );
          const rawLabelY = kind === "peak" ? y - labelOffset : y + labelOffset;
          const labelCenterY = Math.min(
            padding.top + chartHeight - labelHeight / 2,
            Math.max(padding.top + (multiPane ? 24 : 0) + labelHeight / 2, rawLabelY)
          );
          return (
            <g key={`turn-${point.bucket_at}-${kind}`} className={`pair-chart-turning pair-chart-turning-${kind}`}>
              <title>{`${time(point.bucket_at)} ${ratioMode ? "价格比值" : "均值价差率"} ${label}，差价 ${price(point.spread_abs)}`}</title>
              <line className="pair-chart-turning-leader" x1={x} y1={y} x2={labelCenterX} y2={labelCenterY} />
              <circle className="pair-chart-turning-dot" cx={x} cy={y} r="4" />
              <rect
                className="pair-chart-turning-label-bg"
                x={labelCenterX - labelWidth / 2}
                y={labelCenterY - labelHeight / 2}
                width={labelWidth}
                height={labelHeight}
                rx="4"
              />
              <text className="pair-chart-turning-label" x={labelCenterX} y={labelCenterY + 4} textAnchor="middle">
                {label}
              </text>
            </g>
          );
        })}

        {/* ② 下区：红绿实时净费率面积（绿=收息 / 红=付息）或两腿明细 */}
        {showFundingPane ? (
          <g className="pair-v1-funding-pane" data-testid="pair-v1-funding-pane" pointerEvents="none">
            {[fundMax, 0, fundMin].map((val, idx) => {
              const y = yFund(val);
              return (
                <g key={`fund-tick-${idx}`}>
                  <line
                    className={val === 0 ? "pair-chart-zero-line" : "pair-chart-grid-line"}
                    x1={padding.left}
                    y1={y}
                    x2={padding.left + chartWidth}
                    y2={y}
                    strokeDasharray={val === 0 ? "4 3" : undefined}
                  />
                  <text className="pair-chart-axis-label" x={padding.left - 10} y={y + 4} textAnchor="end">
                    {val === 0 ? "0%" : formatAxisPct(val, fundAxisDigits)}
                  </text>
                </g>
              );
            })}
            {noFundGapWidth >= 90 ? (
              <g className="pair-v1-no-funding-gap">
                <rect x={padding.left + 1} y={fundTop + 19} width={noFundGapWidth - 2} height={fundHeight - 21} fill="url(#pairV1NoFundHatch)" opacity="0.55" />
                <text className="pair-chart-axis-label" x={padding.left + noFundGapWidth / 2} y={fundTop + fundHeight / 2 + 10} textAnchor="middle">
                  此时段无历史费率记录
                </text>
              </g>
            ) : null}
            {!splitRates ? (
              <>
                {netPosFillD ? <path className="pair-v1-net-funding-pos-fill" d={netPosFillD} fill="#16a34a" fillOpacity="0.22" /> : null}
                {netPosStrokeD ? <path className="pair-v1-net-funding-pos-line" d={netPosStrokeD} fill="none" stroke="#16a34a" strokeWidth="2.2" strokeLinecap="round" /> : null}
                {netNegFillD ? <path className="pair-v1-net-funding-neg-fill" d={netNegFillD} fill="#dc2626" fillOpacity="0.22" /> : null}
                {netNegStrokeD ? <path className="pair-v1-net-funding-neg-line" d={netNegStrokeD} fill="none" stroke="#dc2626" strokeWidth="2.2" strokeLinecap="round" /> : null}
              </>
            ) : (
              <>
                {leftFundingSegments.length > 0 && leftFundD ? (
                  <path className="pair-v1-funding-leg-line" d={leftFundD} fill="none" stroke="#0891b2" strokeWidth="2" strokeLinecap="round" />
                ) : null}
                {rightFundingSegments.length > 0 && rightFundD ? (
                  <path className="pair-v1-funding-leg-line" d={rightFundD} fill="none" stroke="#ea580c" strokeWidth="2" strokeLinecap="round" />
                ) : null}
              </>
            )}
            <text className="pair-chart-axis-label" x={padding.left + 8} y={fundTop + 14} style={{ fontWeight: 600 }}>
              ②{" "}
              {splitRates
                ? `两腿实时费率 · 左(青 ${compactLegLabel(result.leg1, result.leg2)}) / 右(橙 ${compactLegLabel(result.leg2, result.leg1)})`
                : `实时净费率（${syncData.netFundingUnit}）· 绿=拿单收息 / 红=拿单付息${syncData.mixedFundingIntervals ? ` · 异周期(${syncData.leftIntervalHours}h/${syncData.rightIntervalHours}h)已折算` : ""}${fundingRecordWatched ? " · 分钟记录" : ""}`}
            </text>
            {!splitRates && latestNetFunding ? (() => {
              const unitSuffix = syncData.netFundingUnit === "%/h" ? "/h" : "";
              const fundTxt = `${v1SignedPct(latestNetFunding.value, 4)}${unitSuffix} ${latestNetFunding.value >= 0 ? "收息" : "付息"}`;
              const fundW = svgBadgeWidth(fundTxt, 108);
              const fundX = padding.left + chartWidth - 4 - fundW;
              return (
                <g>
                  <rect
                    x={fundX}
                    y={fundTop + 3}
                    width={fundW}
                    height="18"
                    rx="4"
                    fill={latestNetFunding.value >= 0 ? "#16a34a" : "#dc2626"}
                  />
                  <text x={fundX + fundW / 2} y={fundTop + 15.5} textAnchor="middle" fill="#ffffff" fontSize="11" fontWeight="700">
                    {fundTxt}
                  </text>
                </g>
              );
            })() : null}
          </g>
        ) : null}

        {/* ③ 可选折叠区：两腿各自相对自家现货溢价指数（默认收起，点「两腿溢价」展开） */}
        {showLegPremiumPane ? (
          <g className="pair-v1-premium-pane" data-testid="pair-v1-premium-pane" pointerEvents="none">
            {[premMax, 0, premMin].map((val, idx) => {
              const y = yPrem(val);
              return (
                <g key={`prem-tick-${idx}`}>
                  <line
                    className={val === 0 ? "pair-chart-zero-line" : "pair-chart-grid-line"}
                    x1={padding.left}
                    y1={y}
                    x2={padding.left + chartWidth}
                    y2={y}
                    strokeDasharray={val === 0 ? "4 3" : undefined}
                  />
                  <text className="pair-chart-axis-label" x={padding.left - 10} y={y + 4} textAnchor="end">
                    {val === 0 ? "0%" : formatAxisPct(val, premAxisDigits)}
                  </text>
                </g>
              );
            })}
            {leftPremD ? (
              <path d={leftPremD} fill="none" stroke="#0891b2" strokeWidth="2" />
            ) : null}
            {leftPremDots.map((pt) => (
              <circle
                key={`left-prem-dot-${pt.time}`}
                className="pair-v1-prem-dot-left"
                cx={xOfMs(pt.time * 1000)}
                cy={yPrem(pt.value)}
                r="3.2"
                fill="#0891b2"
              />
            ))}
            {rightPremD ? (
              <path d={rightPremD} fill="none" stroke="#ea580c" strokeWidth="2" />
            ) : null}
            {rightPremDots.map((pt) => (
              <circle
                key={`right-prem-dot-${pt.time}`}
                className="pair-v1-prem-dot-right"
                cx={xOfMs(pt.time * 1000)}
                cy={yPrem(pt.value)}
                r="3.2"
                fill="#ea580c"
              />
            ))}
            <text className="pair-chart-axis-label" x={padding.left + 8} y={premTop + 14} style={{ fontWeight: 600 }}>
              {showFundingPane ? "③ " : "② "}辅助明细：两腿各自溢价指数 · 买(青 {compactLegLabel(result.leg1, result.leg2)}) / 卖(橙 {compactLegLabel(result.leg2, result.leg1)})（0% = 自家现货）
            </text>
            {lastLeftPrem || lastRightPrem ? (() => {
              const leftTxt = lastLeftPrem ? `买 ${v1SignedPct(lastLeftPrem.value, 2)}` : "";
              const rightTxt = lastRightPrem ? `卖 ${v1SignedPct(lastRightPrem.value, 2)}` : "";
              const rightW = rightTxt ? svgBadgeWidth(rightTxt, 84) : 0;
              const leftW = leftTxt ? svgBadgeWidth(leftTxt, 84) : 0;
              const rightEdgeX = padding.left + chartWidth - 4;
              const rightX = rightEdgeX - rightW;
              const leftX = rightTxt ? rightX - 6 - leftW : rightEdgeX - leftW;
              return (
                <g>
                  {leftTxt ? (
                    <>
                      <rect x={leftX} y={premTop + 3} width={leftW} height="17" rx="4" fill="#0891b2" />
                      <text x={leftX + leftW / 2} y={premTop + 15} textAnchor="middle" fill="#ffffff" fontSize="10.5" fontWeight="700">
                        {leftTxt}
                      </text>
                    </>
                  ) : null}
                  {rightTxt ? (
                    <>
                      <rect x={rightX} y={premTop + 3} width={rightW} height="17" rx="4" fill="#ea580c" />
                      <text x={rightX + rightW / 2} y={premTop + 15} textAnchor="middle" fill="#ffffff" fontSize="10.5" fontWeight="700">
                        {rightTxt}
                      </text>
                    </>
                  ) : null}
                </g>
              );
            })() : null}
          </g>
        ) : null}

        {selection ? <rect
          className="pair-chart-range-selection"
          x={padding.left + Math.min(selection.start, selection.end)}
          y={padding.top}
          width={Math.abs(selection.end - selection.start)}
          height={bottomPaneBottom - padding.top}
          fill="#2f80ed"
          fillOpacity="0.2"
          pointerEvents="none"
        /> : null}
        <rect
          className="pair-chart-hover-target"
          x={padding.left}
          y={padding.top}
          width={chartWidth}
          height={bottomPaneBottom - padding.top}
          style={{ fill: "transparent", stroke: "none" }}
          onMouseMove={handleChartMouseMove}
          onMouseLeave={() => setHoveredIndex(null)}
          onMouseDown={(event) => {
            if (event.button !== 0 || !onRangeSelect) return;
            const start = plotXOf(event.clientX);
            if (start === null) return;
            event.preventDefault();
            dragRef.current = start;
            setDragRange({ start, end: start });
          }}
        />
        {hoveredPoint && hoveredX !== null && hoveredY !== null ? (
          <g className="pair-chart-hover-detail" pointerEvents="none">
            <line
              className="pair-chart-hover-crosshair"
              x1={hoveredX}
              y1={padding.top}
              x2={hoveredX}
              y2={bottomPaneBottom}
            />
            {showBaselineOverlay && activeBaseline ? (
              <>
                <line
                  x1={hoveredX}
                  y1={hoveredY}
                  x2={hoveredX}
                  y2={yAt(activeBaseline.value)}
                  stroke={activePoint.spread_pct > activeBaseline.value ? "#16a34a" : "#d97706"}
                  strokeWidth="3.2"
                />
                <circle cx={hoveredX} cy={yAt(activeBaseline.value)} r="4" fill="#475569" stroke="#ffffff" strokeWidth="1.5" />
              </>
            ) : null}
            <circle className="pair-chart-hover-point" cx={hoveredX} cy={hoveredY} r="5" />
            {showLegPremiumPane && activeLeftPrem ? (
              <circle cx={hoveredX} cy={yPrem(activeLeftPrem.value)} r="3.8" fill="#0891b2" stroke="#ffffff" strokeWidth="1.5" />
            ) : null}
            {showLegPremiumPane && activeRightPrem ? (
              <circle cx={hoveredX} cy={yPrem(activeRightPrem.value)} r="3.8" fill="#ea580c" stroke="#ffffff" strokeWidth="1.5" />
            ) : null}
            {showFundingPane && !splitRates && activeNetFunding ? (
              <circle
                cx={hoveredX}
                cy={yFund(activeNetFunding.value)}
                r="4"
                fill={activeNetFunding.value >= 0 ? "#16a34a" : "#dc2626"}
                stroke="#ffffff"
                strokeWidth="1.5"
              />
            ) : null}
            <rect className="pair-chart-hover-tooltip-bg" x={tooltipX} y={tooltipY} width={tooltipWidth} height={tooltipHeight} rx="4" />
            <text className="pair-chart-hover-tooltip-time" x={tooltipX + 10} y={tooltipY + 18}>
              {time(hoveredPoint.bucket_at)}
            </text>
            <text className="pair-chart-hover-tooltip-rate" x={tooltipX + tooltipWidth - 10} y={tooltipY + 18} textAnchor="end">
              {metric(hoveredPoint.spread_pct)}
            </text>
            <line className="pair-chart-hover-tooltip-divider" x1={tooltipX + 10} y1={tooltipY + 27} x2={tooltipX + tooltipWidth - 10} y2={tooltipY + 27} />
            <text className="pair-chart-hover-tooltip-label" x={tooltipX + 10} y={tooltipY + 45}>
              差价
            </text>
            <text className="pair-chart-hover-tooltip-value" x={tooltipX + tooltipWidth - 10} y={tooltipY + 45} textAnchor="end">
              {price(hoveredPoint.spread_abs)}
            </text>
            <text className="pair-chart-hover-tooltip-label" x={tooltipX + 10} y={tooltipY + 62}>
              左价
            </text>
            <text className="pair-chart-hover-tooltip-value" x={tooltipX + tooltipWidth - 10} y={tooltipY + 62} textAnchor="end">
              {price(hoveredPoint.leg1_close)}
            </text>
            <text className="pair-chart-hover-tooltip-label" x={tooltipX + 10} y={tooltipY + 79}>
              右价
            </text>
            <text className="pair-chart-hover-tooltip-value" x={tooltipX + tooltipWidth - 10} y={tooltipY + 79} textAnchor="end">
              {price(hoveredPoint.leg2_close)}
            </text>
          </g>
        ) : null}
      </svg>
      <div className="pair-chart-footer">
        <div className="pair-footer-tags">
          <Tag color="blue">
            {leftLegLabel(result)} / {rightLegLabel(result)}
          </Tag>
          <Tag>{points.length} 点</Tag>
          <Tag>{intervalLabel(resultIntervalSeconds(result))} 周期</Tag>
        </div>
        <Typography.Text type="secondary">最新 {fullTime(result.observed_at)}</Typography.Text>
      </div>
    </div>
  );
}

function PairSpreadBacktest({
  result,
  v2,
  v1Overlay,
  templateLines
}: {
  result: PairSpreadQueryResult | null;
  v2?: PairChartV2Controls;
  v1Overlay?: PairSpreadChartOverlayProps;
  templateLines?: TemplateLines | null;
}) {
  const [range, setRange] = useState<RangeBacktestRange | null>(null);
  const selectRange = useCallback((start: number, end: number) => {
    setRange({ start_at: new Date(start).toISOString(), end_at: new Date(end).toISOString() });
  }, []);
  const clearRange = useCallback(() => setRange(null), []);
  return <>
    {v2 ? <PairChartV2 {...v2} templateLines={templateLines} result={result} points={pairDisplayPoints(result)}
      labels={[leftLegLabel(result), rightLegLabel(result)]} onRangeSelect={selectRange} onRangeClear={clearRange} />
      : <PairSpreadChart {...v1Overlay} result={result} templateLines={templateLines} onRangeSelect={selectRange} onRangeClear={clearRange} />}
    {result && range ? <RangeBacktestPanel leg1={result.leg1} leg2={result.leg2} range={range} defaultDirection="long1_short2" /> : null}
  </>;
}

function openInterestChangeClass(value: number | null | undefined): string {
  const change = finiteRate(value);
  if (change === null || change === 0) {
    return "pair-oi-change-neutral";
  }
  return change > 0 ? "pair-oi-change-positive" : "pair-oi-change-negative";
}

function PairOpenInterestChart({ result }: { result: PairSpreadQueryResult | null }) {
  const [hoveredIndex, setHoveredIndex] = useState<number | null>(null);
  const points = useMemo(
    () =>
      (result?.open_interest ?? [])
        .slice()
        .sort((left, right) => dayjs.utc(left.bucket_at).valueOf() - dayjs.utc(right.bucket_at).valueOf()),
    [result]
  );
  const latestSourcePoint = points.length > 0 ? points[points.length - 1] : undefined;
  const leg1Source = result?.open_interest_leg1_source ?? latestSourcePoint?.leg1_source;
  const leg2Source = result?.open_interest_leg2_source ?? latestSourcePoint?.leg2_source;
  const overallSource = result?.open_interest_source ?? latestSourcePoint?.source;
  const width = 1180;
  const height = 330;
  const padding = { top: 24, right: 28, bottom: 34, left: 64 };
  const chartWidth = width - padding.left - padding.right;
  const chartHeight = height - padding.top - padding.bottom;

  if (!result) {
    return null;
  }
  const changeValues = points
    .flatMap((point) => [point.leg1_change_usdt, point.leg2_change_usdt, point.net_change_usdt])
    .map(finiteRate)
    .filter((value): value is number => value !== null);
  if (points.length < 2 || changeValues.length === 0) {
    return (
      <div className="pair-oi-card pair-detail-card">
        <div className="pair-detail-head">
          <Typography.Title level={5}>OI变化量（USDT）</Typography.Title>
          <div className="pair-oi-summary">
            <Tag color={openInterestSourceColor(leg1Source)}>左腿 {openInterestSourceLabel(leg1Source)}</Tag>
            <Tag color={openInterestSourceColor(leg2Source)}>右腿 {openInterestSourceLabel(leg2Source)}</Tag>
            <Tag>{points.length} 点</Tag>
          </div>
        </div>
        <div className="pair-oi-empty">
          {points.length === 1
            ? `当前只有 1 个 OI点（${openInterestSourceLabel(overallSource)}），无法计算变化量。`
            : "暂无可用的 OI 变化量"}
        </div>
      </div>
    );
  }

  const minValue = Math.min(0, ...changeValues);
  const maxValue = Math.max(0, ...changeValues);
  const span = maxValue - minValue || 1;
  const min = minValue - span * 0.12;
  const max = maxValue + span * 0.12;
  const xAt = (index: number) =>
    padding.left + (points.length === 1 ? chartWidth / 2 : (chartWidth * index) / (points.length - 1));
  const yAt = (value: number) => padding.top + ((max - value) / (max - min)) * chartHeight;
  const zeroY = yAt(0);
  const axisPoints: PairSpreadPoint[] = points.map((point) => ({
    bucket_at: point.bucket_at,
    leg1_close: 1,
    leg2_close: 1,
    spread_abs: point.net_change_usdt ?? 0,
    spread_pct: point.net_change_usdt ?? 0
  }));
  const spanHours = chartSpanHours(axisPoints);
  const hourlyTicks = spanHours > 12 && spanHours <= 26;
  const ticks = chartTicks(axisPoints, hourlyTicks ? 25 : spanHours <= 12 ? 13 : spanHours >= 168 ? 7 : 6);
  const latestPoint = points[points.length - 1];
  const hoveredPoint = hoveredIndex === null ? null : points[hoveredIndex] ?? null;
  const hoveredX = hoveredIndex === null ? null : xAt(hoveredIndex);
  const hoveredY = hoveredPoint ? yAt(finiteRate(hoveredPoint.net_change_usdt) ?? 0) : null;
  const tooltipWidth = 224;
  const tooltipHeight = 105;
  const tooltipX =
    hoveredX === null
      ? 0
      : hoveredX + tooltipWidth + 12 <= padding.left + chartWidth
        ? hoveredX + 12
        : hoveredX - tooltipWidth - 12;
  const tooltipY = hoveredY === null
    ? 0
    : Math.min(padding.top + chartHeight - tooltipHeight, Math.max(padding.top, hoveredY - tooltipHeight / 2));
  const linePath = (field: keyof PairSpreadOpenInterestPoint) => {
    const segments: string[] = [];
    points.forEach((point, index) => {
      const value = finiteRate(point[field] as number | null | undefined);
      if (value === null) {
        return;
      }
      segments.push(`${segments.length === 0 || finiteRate(points[index - 1]?.[field] as number | null | undefined) === null ? "M" : "L"} ${xAt(index)} ${yAt(value)}`);
    });
    return segments.join(" ");
  };
  const handleChartMouseMove = (event: ReactMouseEvent<SVGRectElement>) => {
    const svg = event.currentTarget.ownerSVGElement;
    if (!svg) {
      return;
    }
    const bounds = svg.getBoundingClientRect();
    if (bounds.width <= 0) {
      return;
    }
    const viewBoxX = ((event.clientX - bounds.left) / bounds.width) * width;
    const chartCursorX = Math.min(chartWidth, Math.max(0, viewBoxX - padding.left));
    const index = points.length === 1 ? 0 : Math.round((chartCursorX / chartWidth) * (points.length - 1));
    setHoveredIndex(index);
  };

  return (
    <div className="pair-oi-card pair-detail-card">
      <div className="pair-detail-head">
        <Typography.Title level={5}>OI变化量（USDT）</Typography.Title>
        <div className="pair-oi-summary">
          <Tag color={openInterestSourceColor(leg1Source)}>左腿 {openInterestSourceLabel(leg1Source)}</Tag>
          <Tag color={openInterestSourceColor(leg2Source)}>右腿 {openInterestSourceLabel(leg2Source)}</Tag>
          <Tag color={openInterestSourceColor(overallSource)}>整体 {openInterestSourceLabel(overallSource)}</Tag>
          <span>
            左腿 <strong className={openInterestChangeClass(latestPoint.leg1_change_usdt)}>{signedUsdt(latestPoint.leg1_change_usdt)}</strong>
          </span>
          <span>
            右腿 <strong className={openInterestChangeClass(latestPoint.leg2_change_usdt)}>{signedUsdt(latestPoint.leg2_change_usdt)}</strong>
          </span>
          <span>
            净变化 <strong className={openInterestChangeClass(latestPoint.net_change_usdt)}>{signedUsdt(latestPoint.net_change_usdt)}</strong>
          </span>
          <Tag>{points.length} 点</Tag>
        </div>
      </div>
      <svg className="pair-spread-chart pair-oi-chart" role="img" aria-label="OI变化量曲线" viewBox={`0 0 ${width} ${height}`}>
        <rect className="pair-chart-plot-bg" x={padding.left} y={padding.top} width={chartWidth} height={chartHeight} rx="4" />
        {[0, 0.25, 0.5, 0.75, 1].map((tick) => {
          const y = padding.top + chartHeight * tick;
          const value = max - (max - min) * tick;
          return (
            <g key={tick}>
              <line className="pair-chart-grid-line" x1={padding.left} y1={y} x2={padding.left + chartWidth} y2={y} />
              <text className="pair-chart-axis-label" x={padding.left - 10} y={y + 4} textAnchor="end">{compactUsdt(value)}</text>
            </g>
          );
        })}
        {ticks.map(({ index, point }, tickIndex) => {
          const x = xAt(index);
          const textAnchor = tickIndex === 0 ? "start" : tickIndex === ticks.length - 1 ? "end" : "middle";
          return (
            <g key={point.bucket_at}>
              <line className="pair-chart-time-tick" x1={x} y1={padding.top} x2={x} y2={padding.top + chartHeight} />
              <text className={`pair-chart-axis-label${hourlyTicks ? " pair-chart-axis-label-hourly" : ""}`} x={x} y={height - 10} textAnchor={textAnchor}>{chartTime(point.bucket_at, spanHours, hourlyTicks)}</text>
            </g>
          );
        })}
        <line className="pair-chart-zero-line" x1={padding.left} y1={zeroY} x2={padding.left + chartWidth} y2={zeroY} />
        <path className="pair-oi-line pair-oi-line-left" d={linePath("leg1_change_usdt")} />
        <path className="pair-oi-line pair-oi-line-right" d={linePath("leg2_change_usdt")} />
        <path className="pair-oi-line pair-oi-line-net" d={linePath("net_change_usdt")} />
        <circle className="pair-oi-current-point" cx={xAt(points.length - 1)} cy={yAt(finiteRate(latestPoint.net_change_usdt) ?? 0)} r="4.6">
          <title>{`${time(latestPoint.bucket_at)} OI净变化 ${signedUsdt(latestPoint.net_change_usdt)}`}</title>
        </circle>
        <rect className="pair-chart-hover-target" x={padding.left} y={padding.top} width={chartWidth} height={chartHeight} style={{ fill: "transparent", stroke: "none" }} onMouseMove={handleChartMouseMove} onMouseLeave={() => setHoveredIndex(null)} />
        {hoveredPoint && hoveredX !== null && hoveredY !== null ? (
          <g className="pair-chart-hover-detail" pointerEvents="none">
            <line className="pair-chart-hover-crosshair" x1={hoveredX} y1={padding.top} x2={hoveredX} y2={padding.top + chartHeight} />
            <rect className="pair-chart-hover-tooltip-bg" x={tooltipX} y={tooltipY} width={tooltipWidth} height={tooltipHeight} rx="4" />
            <text className="pair-chart-hover-tooltip-time" x={tooltipX + 10} y={tooltipY + 18}>{time(hoveredPoint.bucket_at)}</text>
            <text className="pair-chart-hover-tooltip-label" x={tooltipX + 10} y={tooltipY + 42}>左腿变化</text>
            <text className="pair-chart-hover-tooltip-value" x={tooltipX + tooltipWidth - 10} y={tooltipY + 42} textAnchor="end">{signedUsdt(hoveredPoint.leg1_change_usdt)}</text>
            <text className="pair-chart-hover-tooltip-label" x={tooltipX + 10} y={tooltipY + 62}>右腿变化</text>
            <text className="pair-chart-hover-tooltip-value" x={tooltipX + tooltipWidth - 10} y={tooltipY + 62} textAnchor="end">{signedUsdt(hoveredPoint.leg2_change_usdt)}</text>
            <text className="pair-chart-hover-tooltip-label" x={tooltipX + 10} y={tooltipY + 82}>净变化（右-左）</text>
            <text className="pair-chart-hover-tooltip-value" x={tooltipX + tooltipWidth - 10} y={tooltipY + 82} textAnchor="end">{signedUsdt(hoveredPoint.net_change_usdt)}</text>
          </g>
        ) : null}
      </svg>
      <div className="pair-chart-footer">
        <div className="pair-footer-tags">
          <Tag color="blue">{leftLegLabel(result)} / {rightLegLabel(result)}</Tag>
          <Tag color="green">左腿变化</Tag>
          <Tag color="orange">右腿变化</Tag>
          <Tag color="purple">净变化（右-左）</Tag>
          <Tag>{intervalLabel(resultIntervalSeconds(result))} 周期</Tag>
        </div>
        <Typography.Text type="secondary">最新 {fullTime(result.observed_at)}</Typography.Text>
      </div>
    </div>
  );
}

function volumeDiffClass(value: number | null | undefined): string {
  const diff = finiteRate(value);
  if (diff === null) {
    return "pair-hourly-volume-diff-empty";
  }
  if (diff > 0) {
    return "pair-hourly-volume-diff-right";
  }
  if (diff < 0) {
    return "pair-hourly-volume-diff-left";
  }
  return "pair-hourly-volume-diff-balanced";
}

function signedUsdt(value: number | null | undefined): string {
  const diff = finiteRate(value);
  if (diff === null) {
    return "-";
  }
  return `${diff >= 0 ? "+" : "-"}${compactUsdt(Math.abs(diff))}`;
}

function openInterestSourceLabel(source: string | undefined): string {
  switch (source) {
    case "exchange_history":
      return "交易所历史";
    case "realtime_snapshot":
      return "实时采样";
    case "not_applicable":
      return "不适用（现货）";
    case "mixed":
      return "混合来源";
    case "current":
      return "当前快照";
    default:
      return "暂无数据";
  }
}

function openInterestSourceColor(source: string | undefined): string | undefined {
  switch (source) {
    case "exchange_history":
      return "green";
    case "realtime_snapshot":
      return "orange";
    case "not_applicable":
      return "default";
    case "mixed":
      return "blue";
    default:
      return undefined;
  }
}

function ratioText(value: number | null | undefined): string {
  const ratio = finiteRate(value);
  if (ratio === null) {
    return "-";
  }
  return `${compactNumber(ratio, ratio >= 10 ? 1 : 2)}x`;
}

function PairHourlyVolumeCard({ result }: { result: PairSpreadQueryResult | null }) {
  const rowsAsc = useMemo(
    () =>
      (result?.hourly_volume ?? [])
        .slice()
        .sort((left, right) => dayjs.utc(left.bucket_at).valueOf() - dayjs.utc(right.bucket_at).valueOf()),
    [result]
  );
  const tableRows = useMemo(() => rowsAsc.slice().reverse(), [rowsAsc]);
  const volumeValues = rowsAsc
    .flatMap((row) => [row.leg1_volume_usdt, row.leg2_volume_usdt])
    .filter((value): value is number => typeof value === "number" && Number.isFinite(value));
  const leftTotal = rowsAsc.reduce((total, row) => total + (finiteRate(row.leg1_volume_usdt) ?? 0), 0);
  const rightTotal = rowsAsc.reduce((total, row) => total + (finiteRate(row.leg2_volume_usdt) ?? 0), 0);
  const columns = useMemo<ColumnsType<PairSpreadHourlyVolumePoint>>(
    () => [
      {
        title: "小时",
        dataIndex: "bucket_at",
        width: 118,
        render: (value: string) => time(value)
      },
      {
        title: (
          <span className="pair-volume-column-title">
            <span>左成交额</span>
            <small>{leftLegLabel(result)}</small>
          </span>
        ),
        dataIndex: "leg1_volume_usdt",
        align: "right",
        render: (value: number | null) => (
          <span className="pair-hourly-volume-cell pair-hourly-volume-cell-left">{compactUsdt(value)}</span>
        )
      },
      {
        title: (
          <span className="pair-volume-column-title">
            <span>右成交额</span>
            <small>{rightLegLabel(result)}</small>
          </span>
        ),
        dataIndex: "leg2_volume_usdt",
        align: "right",
        render: (value: number | null) => (
          <span className="pair-hourly-volume-cell pair-hourly-volume-cell-right">{compactUsdt(value)}</span>
        )
      },
      {
        title: "合计",
        dataIndex: "total_volume_usdt",
        align: "right",
        render: (value: number | null) => compactUsdt(value)
      },
      {
        title: "右-左",
        dataIndex: "volume_diff_usdt",
        align: "right",
        render: (value: number | null) => (
          <span className={`pair-hourly-volume-diff ${volumeDiffClass(value)}`}>{signedUsdt(value)}</span>
        )
      },
      {
        title: "右/左",
        dataIndex: "volume_ratio",
        align: "right",
        render: (value: number | null) => ratioText(value)
      }
    ],
    [result]
  );

  if (!result) {
    return null;
  }

  if (!rowsAsc.length && resultIntervalSeconds(result) < 60) {
    return null;
  }

  if (!rowsAsc.length || !volumeValues.length) {
    return (
      <div className="pair-hourly-volume-card">
        <div className="pair-hourly-volume-head">
          <Typography.Title level={5}>每小时成交额</Typography.Title>
          <div className="pair-hourly-volume-summary">
            <Tag>{intervalLabel(resultIntervalSeconds(result))}</Tag>
            <Tag>0 小时</Tag>
          </div>
        </div>
        <div className="pair-hourly-volume-empty">暂无可统计的小时成交额</div>
      </div>
    );
  }

  const width = 1180;
  const height = 300;
  const padding = { top: 18, right: 28, bottom: 34, left: 64 };
  const chartWidth = width - padding.left - padding.right;
  const chartHeight = height - padding.top - padding.bottom;
  const maxValue = Math.max(...volumeValues, 1) * 1.06;
  const yAt = (value: number) => padding.top + ((maxValue - value) / maxValue) * chartHeight;
  const zeroY = yAt(0);
  const groupWidth = chartWidth / Math.max(rowsAsc.length, 1);
  const barWidth = Math.max(2, Math.min(16, groupWidth * 0.32));
  const xCenterAt = (index: number) => padding.left + groupWidth * index + groupWidth / 2;
  const startMs = dayjs.utc(rowsAsc[0].bucket_at).valueOf();
  const endMs = dayjs.utc(rowsAsc[rowsAsc.length - 1].bucket_at).valueOf();
  const spanHours = Math.max((endMs - startMs) / 3_600_000, 1);
  const tickRows =
    rowsAsc.length <= 26
      ? rowsAsc.map((row, index) => ({ row, index }))
      : chartTicks(
          rowsAsc.map((row) => ({
            bucket_at: row.bucket_at,
            leg1_close: 1,
            leg2_close: 1,
            spread_abs: 0,
            spread_pct: 0
          })),
          rowsAsc.length >= 168 ? 7 : 12
        ).map(({ index }) => ({ row: rowsAsc[index], index }));
  const barHeight = (value: number) => Math.max(value === 0 ? 1 : 6, zeroY - yAt(value));

  return (
    <div className="pair-hourly-volume-card">
      <div className="pair-hourly-volume-head">
        <Typography.Title level={5}>每小时成交额</Typography.Title>
        <div className="pair-hourly-volume-summary">
          <Tag color="green">左 {compactUsdt(leftTotal)} USDT</Tag>
          <Tag color="purple">右 {compactUsdt(rightTotal)} USDT</Tag>
          <Tag>{rowsAsc.length} 小时</Tag>
        </div>
      </div>
      <svg className="pair-hourly-volume-chart" role="img" aria-label="左右腿每小时成交额" viewBox={`0 0 ${width} ${height}`}>
        <rect
          className="pair-hourly-volume-chart-bg"
          x={padding.left}
          y={padding.top}
          width={chartWidth}
          height={chartHeight}
          rx="4"
        />
        {[0, 0.25, 0.5, 0.75, 1].map((tick) => {
          const y = padding.top + chartHeight * tick;
          const value = maxValue - maxValue * tick;
          return (
            <g key={`hourly-volume-y-${tick}`}>
              <line className="pair-hourly-volume-grid-line" x1={padding.left} y1={y} x2={padding.left + chartWidth} y2={y} />
              <text className="pair-hourly-volume-axis-label" x={padding.left - 10} y={y + 4} textAnchor="end">
                {compactUsdt(value)}
              </text>
            </g>
          );
        })}
        {tickRows.map(({ row, index }, tickIndex) => {
          const x = xCenterAt(index);
          const textAnchor = tickIndex === 0 ? "start" : tickIndex === tickRows.length - 1 ? "end" : "middle";
          return (
            <g key={`hourly-volume-tick-${row.bucket_at}`}>
              <line className="pair-hourly-volume-time-tick" x1={x} y1={padding.top} x2={x} y2={padding.top + chartHeight} />
              <text className="pair-hourly-volume-axis-label" x={x} y={height - 10} textAnchor={textAnchor}>
                {chartTime(row.bucket_at, spanHours, rowsAsc.length <= 26)}
              </text>
            </g>
          );
        })}
        {rowsAsc.map((row, index) => {
          const leftVolume = finiteRate(row.leg1_volume_usdt);
          const rightVolume = finiteRate(row.leg2_volume_usdt);
          const centerX = xCenterAt(index);
          return (
            <g key={`hourly-volume-bars-${row.bucket_at}`}>
              {leftVolume !== null ? (
                <rect
                  className="pair-hourly-volume-bar pair-hourly-volume-bar-left"
                  x={centerX - barWidth - 1}
                  y={zeroY - barHeight(leftVolume)}
                  width={barWidth}
                  height={barHeight(leftVolume)}
                  rx="2"
                >
                  <title>{`${time(row.bucket_at)} 左成交额 ${compactUsdt(leftVolume)} USDT`}</title>
                </rect>
              ) : null}
              {rightVolume !== null ? (
                <rect
                  className="pair-hourly-volume-bar pair-hourly-volume-bar-right"
                  x={centerX + 1}
                  y={zeroY - barHeight(rightVolume)}
                  width={barWidth}
                  height={barHeight(rightVolume)}
                  rx="2"
                >
                  <title>{`${time(row.bucket_at)} 右成交额 ${compactUsdt(rightVolume)} USDT`}</title>
                </rect>
              ) : null}
            </g>
          );
        })}
      </svg>
      <div className="pair-hourly-volume-legend">
        <span className="pair-hourly-volume-legend-left">{leftLegLabel(result)}</span>
        <span className="pair-hourly-volume-legend-right">{rightLegLabel(result)}</span>
      </div>
      <Table<PairSpreadHourlyVolumePoint>
        rowKey={(row) => row.bucket_at}
        columns={columns}
        dataSource={tableRows}
        pagination={{ pageSize: 24, showSizeChanger: false }}
        size="small"
        tableLayout="fixed"
        scroll={{ x: 760 }}
      />
    </div>
  );
}

function PairDayCompareChart({
  series,
  loading,
  hours,
  intervalSeconds,
  rangeLabel,
  ratioMode
}: {
  series: PairDayCompareSeries[];
  loading: boolean;
  hours: number;
  intervalSeconds: number;
  rangeLabel: string;
  ratioMode: boolean;
}) {
  const metric = ratioMode ? formatPriceRatio : signedPct;
  const activeSeries = series.map((item) => ({ ...item, points: ratioChartPoints(item.points, ratioMode) })).filter((item) => item.points.length > 0);
  const width = 1180;
  const height = 330;
  const padding = { top: 24, right: 28, bottom: 38, left: ratioMode ? 78 : 56 };
  const chartWidth = width - padding.left - padding.right;
  const chartHeight = height - padding.top - padding.bottom;

  if (!activeSeries.length) {
    return (
      <div className="pair-day-compare-card">
        <div className="pair-day-compare-head">
          <Typography.Title level={5}>{ratioMode ? "同时段比值对比（左 ÷ 右）" : "同时段价差对比"}</Typography.Title>
          <Tag>{loading ? "加载中" : "0 条"}</Tag>
        </div>
        <div className="pair-day-compare-empty">{loading ? "正在加载同时段对比" : "暂无同时段对比数据"}</div>
      </div>
    );
  }

  const values = activeSeries
    .flatMap((item) => item.points.map((point) => point.spread_pct))
    .filter((value) => Number.isFinite(value));
  const minValue = Math.min(...values, ...(ratioMode ? [] : [0]));
  const maxValue = Math.max(...values, ...(ratioMode ? [] : [0]));
  const span = maxValue - minValue || Math.max(Math.abs(maxValue), 1);
  const min = minValue - span * 0.12;
  const max = maxValue + span * 0.12;
  const expectedWindowMs = Math.max(hours, 1) * 3_600_000;
  const maxElapsedMs = Math.max(
    expectedWindowMs,
    ...activeSeries.map((item) => {
      const first = dayjs.utc(item.start_at).valueOf();
      const last = dayjs.utc(item.end_at).valueOf();
      return Math.max(last - first, 0);
    })
  );
  const xAtElapsed = (elapsedMs: number) => padding.left + (Math.max(elapsedMs, 0) / maxElapsedMs) * chartWidth;
  const yAt = (value: number) => padding.top + ((max - value) / (max - min)) * chartHeight;
  const elapsedAt = (item: PairDayCompareSeries, point: PairSpreadPoint) =>
    Math.max(dayjs.utc(point.bucket_at).valueOf() - dayjs.utc(item.start_at).valueOf(), 0);
  const colors = ["#2563eb", "#f97316", "#0f766e", "#7c3aed", "#b42318", "#0891b2", "#64748b"];
  const linePath = (item: PairDayCompareSeries) =>
    item.points
      .map((point, index) => {
        const x = xAtElapsed(elapsedAt(item, point));
        return `${index === 0 ? "M" : "L"} ${x.toFixed(2)} ${yAt(point.spread_pct).toFixed(2)}`;
      })
      .join(" ");
  const baseSeries = activeSeries.find((item) => item.offsetDays === 0) ?? activeSeries[0];
  const ticks = dayCompareTimeTicks(dayjs.utc(baseSeries.start_at), maxElapsedMs);

  return (
    <div className="pair-day-compare-card">
      <div className="pair-day-compare-head">
        <Typography.Title level={5}>{ratioMode ? "同时段比值对比（左 ÷ 右）" : "同时段价差对比"}</Typography.Title>
        <div className="pair-day-compare-summary">
          <Tag color="blue">{durationLabel(hours)}</Tag>
          {rangeLabel ? <Tag>{rangeLabel}</Tag> : null}
          <Tag>{intervalLabel(intervalSeconds)} 周期</Tag>
          <Tag>{activeSeries.length} 天</Tag>
          {loading ? <Tag color="processing">刷新中</Tag> : null}
        </div>
      </div>
      <svg className="pair-day-compare-chart" role="img" aria-label={ratioMode ? "多天同时段比值对比" : "多天同时段价差对比"} viewBox={`0 0 ${width} ${height}`}>
        <rect x={padding.left} y={padding.top} width={chartWidth} height={chartHeight} rx="4" />
        {[0, 0.25, 0.5, 0.75, 1].map((tick) => {
          const y = padding.top + chartHeight * tick;
          const value = max - (max - min) * tick;
          return (
            <g key={tick}>
              <line className="pair-day-compare-grid-line" x1={padding.left} y1={y} x2={padding.left + chartWidth} y2={y} />
              <text className="pair-day-compare-axis-label" x={padding.left - 10} y={y + 4} textAnchor="end">
                {metric(value)}
              </text>
            </g>
          );
        })}
        {ticks.map((tick, index) => {
          const x = xAtElapsed(tick.elapsedMs);
          const textAnchor = index === 0 ? "start" : index === ticks.length - 1 ? "end" : "middle";
          return (
            <g key={`day-compare-tick-${tick.elapsedMs}`}>
              <line className="pair-day-compare-time-tick" x1={x} y1={padding.top} x2={x} y2={padding.top + chartHeight} />
              <text className="pair-day-compare-axis-label" x={x} y={height - 12} textAnchor={textAnchor}>
                {tick.label}
              </text>
            </g>
          );
        })}
        {min <= 0 && max >= 0 ? (
          <line className="pair-day-compare-zero-line" x1={padding.left} y1={yAt(0)} x2={padding.left + chartWidth} y2={yAt(0)} />
        ) : null}
        {activeSeries.map((item, index) => {
          const color = colors[index % colors.length];
          const latest = item.points[item.points.length - 1];
          const latestX = xAtElapsed(elapsedAt(item, latest));
          return (
            <g key={`day-compare-series-${item.offsetDays}`}>
              <path className="pair-day-compare-line" d={linePath(item)} stroke={color} />
              <circle className="pair-day-compare-point" cx={latestX} cy={yAt(latest.spread_pct)} r="4" fill={color}>
                <title>{`${item.label} ${time(latest.bucket_at)} ${metric(latest.spread_pct)}`}</title>
              </circle>
            </g>
          );
        })}
      </svg>
      <div className="pair-day-compare-legend">
        {activeSeries.map((item, index) => {
          const latest = item.points[item.points.length - 1];
          const color = colors[index % colors.length];
          return (
            <span key={`day-compare-legend-${item.offsetDays}`} style={{ color }}>
              {item.label} {metric(latest?.spread_pct)}
            </span>
          );
        })}
      </div>
    </div>
  );
}

function PairPriceChart({
  result
}: {
  result: PairSpreadQueryResult | null;
}) {
  const [priceChartMode, setPriceChartMode] = useState<PairPriceChartMode>("auto");
  const points = pairDisplayPoints(result);
  const width = 1180;
  const height = 230;
  const padding = { top: 18, right: 28, bottom: 34, left: 56 };
  const chartWidth = width - padding.left - padding.right;
  const chartHeight = height - padding.top - padding.bottom;

  if (!result || points.length === 0) {
    return null;
  }

  const leftRawValues = points.map((point) => point.leg1_close).filter((value) => Number.isFinite(value));
  const rightRawValues = points.map((point) => point.leg2_close).filter((value) => Number.isFinite(value));
  const rawValues = [...leftRawValues, ...rightRawValues];

  if (!rawValues.length) {
    return null;
  }

  const firstFinite = (field: "leg1_close" | "leg2_close") => {
    const first = points.find((point) => Number.isFinite(point[field]) && point[field] !== 0);
    return first?.[field] ?? null;
  };
  const leftBase = firstFinite("leg1_close");
  const rightBase = firstFinite("leg2_close");
  const canIndexPrices = leftBase !== null && rightBase !== null;
  const average = (items: number[]) => items.reduce((total, value) => total + value, 0) / items.length;
  const leftAverage = leftRawValues.length ? average(leftRawValues) : null;
  const rightAverage = rightRawValues.length ? average(rightRawValues) : null;
  const priceLevelGapPct =
    leftAverage !== null && rightAverage !== null
      ? (Math.abs(leftAverage - rightAverage) / Math.max(Math.min(Math.abs(leftAverage), Math.abs(rightAverage)), 1e-9)) *
        100
      : 0;
  const autoIndexed = canIndexPrices && priceLevelGapPct >= 12;
  const indexedView = canIndexPrices && (priceChartMode === "indexed" || (priceChartMode === "auto" && autoIndexed));
  const chartPoints = points.map((point) => ({
    ...point,
    left_value: indexedView && leftBase !== null ? (point.leg1_close / leftBase) * 100 : point.leg1_close,
    right_value: indexedView && rightBase !== null ? (point.leg2_close / rightBase) * 100 : point.leg2_close,
    left_change_pct: leftBase !== null ? (point.leg1_close / leftBase - 1) * 100 : null,
    right_change_pct: rightBase !== null ? (point.leg2_close / rightBase - 1) * 100 : null
  }));
  const values = chartPoints
    .flatMap((point) => [point.left_value, point.right_value])
    .filter((value) => Number.isFinite(value));

  if (!values.length) {
    return null;
  }

  const minValue = Math.min(...values);
  const maxValue = Math.max(...values);
  const span = maxValue - minValue || Math.max(Math.abs(maxValue), 1);
  const min = minValue - span * 0.08;
  const max = maxValue + span * 0.08;
  const xAt = (index: number) =>
    padding.left + (points.length === 1 ? chartWidth / 2 : (chartWidth * index) / (points.length - 1));
  const yAt = (value: number) => padding.top + ((max - value) / (max - min)) * chartHeight;
  const spanHours = chartSpanHours(points);
  const ticks = chartTicks(points, spanHours <= 12 ? 13 : spanHours <= 24 ? 9 : spanHours >= 168 ? 7 : 6);
  const axisValueLabel = (value: number) => (indexedView ? value.toFixed(2) : price(value));
  const changeLabel = (value: number | null) =>
    typeof value === "number" && Number.isFinite(value) ? signedPct(value, 2) : "-";
  const linePath = (field: "left_value" | "right_value") =>
    chartPoints
      .map((point, index) => `${index === 0 ? "M" : "L"} ${xAt(index).toFixed(2)} ${yAt(point[field]).toFixed(2)}`)
      .join(" ");
  const lastPoint = points[points.length - 1];
  const lastChartPoint = chartPoints[chartPoints.length - 1];
  const modeLabel = indexedView
    ? priceChartMode === "auto"
      ? "自动：相对走势 · 首点=100"
      : "相对走势 · 首点=100"
    : priceChartMode === "auto"
      ? "自动：原始价格"
      : "原始价格";

  return (
    <div className="pair-price-card">
      <div className="pair-price-head">
        <div className="pair-price-title">
          <Typography.Text strong>标的价格</Typography.Text>
          <Typography.Text type="secondary">
            {indexedView
              ? "大价差组合已按各自首个价格归一化，重点看走势和相对涨跌。"
              : "显示两个标的的原始价格。"}
          </Typography.Text>
        </div>
        <div className="pair-price-controls">
          <Tag color={indexedView ? "gold" : "default"}>{modeLabel}</Tag>
          <Segmented
            size="small"
            value={priceChartMode}
            options={[
              { label: "自动", value: "auto" },
              { label: "原始价格", value: "raw" },
              { label: "相对走势", value: "indexed" }
            ]}
            onChange={(value) => setPriceChartMode(value as PairPriceChartMode)}
          />
        </div>
      </div>
      <div className="pair-price-subhead">
        <div className="pair-price-legend">
          <span className="pair-price-legend-left">
            {leftLegLabel(result)}
            {indexedView ? ` ${changeLabel(lastChartPoint.left_change_pct)}` : ""}
          </span>
          <span className="pair-price-legend-right">
            {rightLegLabel(result)}
            {indexedView ? ` ${changeLabel(lastChartPoint.right_change_pct)}` : ""}
          </span>
        </div>
        {indexedView ? (
          <Typography.Text type="secondary">
            原始最新价：左 {price(lastPoint.leg1_close)} / 右 {price(lastPoint.leg2_close)}
          </Typography.Text>
        ) : null}
      </div>
      <svg className="pair-price-chart" role="img" aria-label="左右腿标的价格曲线" viewBox={`0 0 ${width} ${height}`}>
        <rect x={padding.left} y={padding.top} width={chartWidth} height={chartHeight} rx="4" />
        {[0, 0.25, 0.5, 0.75, 1].map((tick) => {
          const y = padding.top + chartHeight * tick;
          const value = max - (max - min) * tick;
          return (
            <g key={tick}>
              <line className="pair-price-grid-line" x1={padding.left} y1={y} x2={padding.left + chartWidth} y2={y} />
              <text className="pair-price-axis-label" x={padding.left - 10} y={y + 4} textAnchor="end">
                {axisValueLabel(value)}
              </text>
            </g>
          );
        })}
        {ticks.map(({ index, point }, tickIndex) => {
          const x = xAt(index);
          const textAnchor = tickIndex === 0 ? "start" : tickIndex === ticks.length - 1 ? "end" : "middle";
          return (
            <g key={`price-tick-${point.bucket_at}`}>
              <line className="pair-price-time-tick" x1={x} y1={padding.top} x2={x} y2={padding.top + chartHeight} />
              <text className="pair-price-axis-label" x={x} y={height - 10} textAnchor={textAnchor}>
                {chartTime(point.bucket_at, spanHours)}
              </text>
            </g>
          );
        })}
        {indexedView ? (
          <line className="pair-price-base-line" x1={padding.left} y1={yAt(100)} x2={padding.left + chartWidth} y2={yAt(100)} />
        ) : null}
        <path className="pair-price-line pair-price-line-left" d={linePath("left_value")} />
        <path className="pair-price-line pair-price-line-right" d={linePath("right_value")} />
        <circle className="pair-price-dot-left" cx={xAt(points.length - 1)} cy={yAt(lastChartPoint.left_value)} r="4">
          <title>
            {`${time(lastPoint.bucket_at)} 左腿 ${price(lastPoint.leg1_close)}${
              indexedView ? `，相对首点 ${changeLabel(lastChartPoint.left_change_pct)}` : ""
            }`}
          </title>
        </circle>
        <circle className="pair-price-dot-right" cx={xAt(points.length - 1)} cy={yAt(lastChartPoint.right_value)} r="4">
          <title>
            {`${time(lastPoint.bucket_at)} 右腿 ${price(lastPoint.leg2_close)}${
              indexedView ? `，相对首点 ${changeLabel(lastChartPoint.right_change_pct)}` : ""
            }`}
          </title>
        </circle>
      </svg>
    </div>
  );
}

function premiumCurrentToPoint(current: PremiumIndexCurrentSnapshot): PremiumIndexPoint | null {
  if (typeof current.premium_pct !== "number" || !Number.isFinite(current.premium_pct)) {
    return null;
  }
  return {
    bucket_at: current.observed_at,
    premium_pct: current.premium_pct,
    mark_price: current.mark_price,
    index_price: current.index_price,
    source: current.source
  };
}

function premiumStats(points: PremiumIndexPoint[], current?: PremiumIndexCurrentSnapshot | null) {
  const values = points.map((point) => point.premium_pct).filter((value) => Number.isFinite(value));
  if (!values.length) {
    return { min: null, max: null, mean: null, current: current?.premium_pct ?? null };
  }
  return {
    min: Math.min(...values),
    max: Math.max(...values),
    mean: values.reduce((total, value) => total + value, 0) / values.length,
    current: current?.premium_pct ?? values[values.length - 1]
  };
}

function mergePremiumCurrent(
  result: PremiumIndexQueryResult,
  current: PremiumIndexCurrentSnapshot
): PremiumIndexQueryResult {
  const nextPoint = premiumCurrentToPoint(current);
  if (!nextPoint) {
    return { ...result, current, observed_at: current.observed_at };
  }
  const cutoff = dayjs.utc(current.observed_at).subtract(result.hours, "hour");
  const byTime = new Map<string, PremiumIndexPoint>();
  for (const point of Array.isArray(result.points) ? result.points : []) {
    if (dayjs.utc(point.bucket_at).isAfter(cutoff)) {
      byTime.set(point.bucket_at, point);
    }
  }
  byTime.set(nextPoint.bucket_at, nextPoint);
  const points = Array.from(byTime.values())
    .sort((a, b) => dayjs.utc(a.bucket_at).valueOf() - dayjs.utc(b.bucket_at).valueOf())
    .slice(-2400);
  return {
    ...result,
    observed_at: current.observed_at,
    point_count: points.length,
    first_seen_at: points[0]?.bucket_at ?? null,
    last_seen_at: points[points.length - 1]?.bucket_at ?? null,
    premium_pct: premiumStats(points, current),
    current,
    points
  };
}

function premiumSpanHours(points: PremiumIndexPoint[]): number {
  if (points.length < 2) {
    return 0;
  }
  const start = dayjs.utc(points[0].bucket_at);
  const end = dayjs.utc(points[points.length - 1].bucket_at);
  return Math.max(end.diff(start, "minute") / 60, 0);
}

type PremiumTurnCandidate = {
  index: number;
  kind: "peak" | "trough";
  score: number;
};

function addPremiumTurnCandidate(
  selected: PremiumTurnCandidate[],
  candidate: PremiumTurnCandidate,
  maxLabels: number,
  minIndexDistance: number
): boolean {
  if (selected.length >= maxLabels) {
    return false;
  }
  if (selected.some((item) => item.index === candidate.index)) {
    return false;
  }
  if (selected.some((item) => Math.abs(item.index - candidate.index) < minIndexDistance)) {
    return false;
  }
  selected.push(candidate);
  return true;
}

function premiumTurningPoints(points: PremiumIndexPoint[], maxLabels = 8): Array<{
  index: number;
  point: PremiumIndexPoint;
  kind: "peak" | "trough";
}> {
  if (points.length < 3) {
    return [];
  }
  const values = points.map((point) => point.premium_pct);
  const minValue = Math.min(...values);
  const maxValue = Math.max(...values);
  const span = maxValue - minValue || 1;
  const localWindowSize = Math.max(2, Math.floor(points.length / 180));
  const contextWindowSize = Math.max(localWindowSize + 2, Math.floor(points.length / 55));
  const minProminence = Math.max(0.003, span * 0.004);
  const candidates: PremiumTurnCandidate[] = [];
  let previousDirection = 0;

  for (let index = 1; index < points.length; index += 1) {
    const delta = values[index] - values[index - 1];
    const direction = delta > 0 ? 1 : delta < 0 ? -1 : 0;
    if (direction === 0) {
      continue;
    }
    if (previousDirection !== 0 && direction !== previousDirection) {
      const turnIndex = index - 1;
      const kind = previousDirection > 0 && direction < 0 ? "peak" : "trough";
      const score = Math.max(
        premiumTurnScore(values, turnIndex, kind, localWindowSize) * 1.25,
        premiumTurnScore(values, turnIndex, kind, contextWindowSize)
      );
      if (score >= minProminence) {
        candidates.push({ index: turnIndex, kind, score });
      }
    }
    previousDirection = direction;
  }

  candidates.push({ index: values.indexOf(maxValue), kind: "peak", score: span });
  candidates.push({ index: values.indexOf(minValue), kind: "trough", score: span });

  const selected: PremiumTurnCandidate[] = [];
  const rankedCandidates = candidates.sort((a, b) => b.score - a.score);
  const minIndexDistance = Math.max(5, Math.floor(points.length / 44));
  for (const candidate of rankedCandidates) {
    addPremiumTurnCandidate(selected, candidate, maxLabels, minIndexDistance);
    if (selected.length >= maxLabels) {
      break;
    }
  }

  return selected
    .sort((a, b) => a.index - b.index)
    .map(({ index, kind }) => ({ index, point: points[index], kind }));
}

function premiumTurnScore(values: number[], index: number, kind: "peak" | "trough", windowSize: number): number {
  const start = Math.max(0, index - windowSize);
  const end = Math.min(values.length - 1, index + windowSize);
  const left = values.slice(start, index);
  const right = values.slice(index + 1, end + 1);
  if (!left.length || !right.length) {
    return 0;
  }
  const value = values[index];
  if (kind === "peak") {
    return Math.min(value - Math.min(...left), value - Math.min(...right));
  }
  return Math.min(Math.max(...left) - value, Math.max(...right) - value);
}

function PairPremiumCompareChart({
  comparison,
  loading
}: {
  comparison: PairPremiumCompareResult | null;
  loading: boolean;
}) {
  const leftPoints = comparison?.left?.points ?? [];
  const rightPoints = comparison?.right?.points ?? [];
  const allPoints = [...leftPoints, ...rightPoints];
  const width = 1180;
  const height = 280;
  const padding = { top: 24, right: 28, bottom: 34, left: 56 };
  const chartWidth = width - padding.left - padding.right;
  const chartHeight = height - padding.top - padding.bottom;

  if (!comparison && loading) {
    return <div className="pair-premium-empty">正在加载溢价指数对比</div>;
  }
  if (!allPoints.length) {
    return <div className="pair-premium-empty">暂无溢价指数对比</div>;
  }

  const sortedAllPoints = allPoints
    .slice()
    .sort((a, b) => dayjs.utc(a.bucket_at).valueOf() - dayjs.utc(b.bucket_at).valueOf());
  const spanHours = premiumSpanHours(sortedAllPoints);
  const values = sortedAllPoints.map((point) => point.premium_pct).filter((value) => Number.isFinite(value));
  if (!values.length) {
    return <div className="pair-premium-empty">暂无可用溢价指数对比</div>;
  }
  const minValue = Math.min(...values);
  const maxValue = Math.max(...values);
  const span = maxValue - minValue || Math.max(Math.abs(maxValue), 0.01);
  const min = minValue - span * 0.16;
  const max = maxValue + span * 0.16;
  const startMs = dayjs.utc(sortedAllPoints[0].bucket_at).valueOf();
  const endMs = dayjs.utc(sortedAllPoints[sortedAllPoints.length - 1].bucket_at).valueOf();
  const xAt = (point: PremiumIndexPoint) =>
    padding.left + (startMs === endMs ? chartWidth / 2 : ((dayjs.utc(point.bucket_at).valueOf() - startMs) / (endMs - startMs)) * chartWidth);
  const yAt = (value: number) => padding.top + ((max - value) / (max - min)) * chartHeight;
  const linePath = (points: PremiumIndexPoint[]) =>
    points
      .map((point, index) => `${index === 0 ? "M" : "L"} ${xAt(point).toFixed(2)} ${yAt(point.premium_pct).toFixed(2)}`)
      .join(" ");
  const renderTurnLabels = (
    points: PremiumIndexPoint[],
    side: "left" | "right"
  ) =>
    premiumTurningPoints(points).map(({ index, point, kind }, labelIndex) => {
      const x = xAt(point);
      const y = yAt(point.premium_pct);
      const label = signedBp(point.premium_pct);
      const labelWidth = 58;
      const labelHeight = 22;
      const labelOffset = 20 + (labelIndex % 2) * 10;
      const labelShift = ((labelIndex % 3) - 1) * 8;
      const labelCenterX = Math.min(
        padding.left + chartWidth - labelWidth / 2,
        Math.max(padding.left + labelWidth / 2, x + labelShift)
      );
      const rawLabelY = kind === "peak" ? y - labelOffset : y + labelOffset;
      const labelCenterY = Math.min(
        padding.top + chartHeight - labelHeight / 2,
        Math.max(padding.top + labelHeight / 2, rawLabelY)
      );
      return (
        <g key={`premium-turn-${side}-${point.bucket_at}-${kind}-${index}`} className={`pair-premium-turning pair-premium-turning-${side}`}>
          <title>{`${time(point.bucket_at)} ${side === "left" ? "左腿" : "右腿"}溢价指数 ${signedPct(point.premium_pct, 4)} (${label})`}</title>
          <line className="pair-premium-turning-leader" x1={x} y1={y} x2={labelCenterX} y2={labelCenterY} />
          <circle className="pair-premium-turning-dot" cx={x} cy={y} r="3.5" />
          <rect
            className="pair-premium-turning-label-bg"
            x={labelCenterX - labelWidth / 2}
            y={labelCenterY - labelHeight / 2}
            width={labelWidth}
            height={labelHeight}
            rx="4"
          />
          <text className="pair-premium-turning-label" x={labelCenterX} y={labelCenterY + 4} textAnchor="middle">
            {label}
          </text>
        </g>
      );
    });
  const ticks = chartTicks(
    sortedAllPoints.map((point) => ({
        bucket_at: point.bucket_at,
        leg1_close: 1,
        leg2_close: 1,
        spread_abs: 0,
        spread_pct: point.premium_pct
      })),
    spanHours <= 12 ? 13 : spanHours <= 24 ? 9 : spanHours >= 168 ? 7 : 6
  );
  const leftCurrent = comparison?.left?.current?.premium_pct ?? comparison?.left?.premium_pct.current ?? null;
  const rightCurrent = comparison?.right?.current?.premium_pct ?? comparison?.right?.premium_pct.current ?? null;
  const diff =
    typeof leftCurrent === "number" && typeof rightCurrent === "number"
      ? rightCurrent - leftCurrent
      : null;

  return (
    <div className="pair-premium-card">
      <div className="pair-premium-head">
        <Typography.Title level={5}>溢价指数对比</Typography.Title>
        <div className="pair-premium-summary">
          <Tag color="blue">左 {signedPct(leftCurrent, 4)}</Tag>
          <Tag color="purple">右 {signedPct(rightCurrent, 4)}</Tag>
          <Tag>右-左 {signedPct(diff, 4)}</Tag>
        </div>
      </div>
      <svg className="pair-premium-chart" role="img" aria-label="左右腿溢价指数对比" viewBox={`0 0 ${width} ${height}`}>
        <rect x={padding.left} y={padding.top} width={chartWidth} height={chartHeight} rx="4" />
        {[0, 0.25, 0.5, 0.75, 1].map((tick) => {
          const y = padding.top + chartHeight * tick;
          const value = max - (max - min) * tick;
          return (
            <g key={tick}>
              <line className="pair-premium-grid-line" x1={padding.left} y1={y} x2={padding.left + chartWidth} y2={y} />
              <text className="pair-premium-axis-label" x={padding.left - 10} y={y + 4} textAnchor="end">
                {Math.round(value * 100)}bp
              </text>
            </g>
          );
        })}
        {ticks.map(({ index, point }, tickIndex) => {
          const source = sortedAllPoints[index];
          const x = source ? xAt(source) : padding.left;
          const textAnchor = tickIndex === 0 ? "start" : tickIndex === ticks.length - 1 ? "end" : "middle";
          return (
            <g key={`premium-tick-${point.bucket_at}-${tickIndex}`}>
              <line className="pair-premium-time-tick" x1={x} y1={padding.top} x2={x} y2={padding.top + chartHeight} />
              <text className="pair-premium-axis-label" x={x} y={height - 10} textAnchor={textAnchor}>
                {chartTime(point.bucket_at, spanHours)}
              </text>
            </g>
          );
        })}
        {min <= 0 && max >= 0 ? (
          <line className="pair-premium-zero-line" x1={padding.left} y1={yAt(0)} x2={padding.left + chartWidth} y2={yAt(0)} />
        ) : null}
        {leftPoints.length ? <path className="pair-premium-line pair-premium-line-left" d={linePath(leftPoints)} /> : null}
        {rightPoints.length ? <path className="pair-premium-line pair-premium-line-right" d={linePath(rightPoints)} /> : null}
        {renderTurnLabels(leftPoints, "left")}
        {renderTurnLabels(rightPoints, "right")}
        {leftPoints.length ? (
          <circle className="pair-premium-dot-left" cx={xAt(leftPoints[leftPoints.length - 1])} cy={yAt(leftPoints[leftPoints.length - 1].premium_pct)} r="4" />
        ) : null}
        {rightPoints.length ? (
          <circle className="pair-premium-dot-right" cx={xAt(rightPoints[rightPoints.length - 1])} cy={yAt(rightPoints[rightPoints.length - 1].premium_pct)} r="4" />
        ) : null}
      </svg>
      <div className="pair-premium-legend">
        <span className="pair-premium-legend-left">
          {comparison?.left ? `${comparison.left.exchange} · ${comparison.left.symbol}` : "左腿无数据"}
        </span>
        <span className="pair-premium-legend-right">
          {comparison?.right ? `${comparison.right.exchange} · ${comparison.right.symbol}` : "右腿无数据"}
        </span>
      </div>
      {comparison?.warnings.length ? <Alert type="warning" message={comparison.warnings.join("；")} showIcon /> : null}
    </div>
  );
}

const pointColumns: ColumnsType<PairSpreadPoint> = [
  { title: "时间", dataIndex: "bucket_at", width: 120, render: (value: string) => time(value) },
  { title: "左价", dataIndex: "leg1_close", align: "right", render: (value: number) => price(value) },
  { title: "右价", dataIndex: "leg2_close", align: "right", render: (value: number) => price(value) },
  { title: "差价", dataIndex: "spread_abs", align: "right", render: (value: number) => price(value) },
  { title: "均值价差率", key: "spreadMetric", dataIndex: "spread_pct", align: "right", render: (value: number) => signedPct(value) }
];

function fundingLegKey(exchange: string, symbol: string, dex?: string | null): string {
  return `${exchange.trim().toLowerCase()}|${dex?.trim().toLowerCase() ?? ""}|${symbol.trim().toUpperCase().replace(/[-_/]/g, "")}`;
}

function fundingTimeBucket(value: string): string {
  const parsed = dayjs.utc(value);
  return parsed.isValid() ? parsed.second(0).millisecond(0).toISOString() : value;
}

function fundingPointBelongsTo(point: PairSpreadFundingPoint, leg: PairSpreadLegQuery): boolean {
  if (leg.market_type !== "future") {
    return false;
  }
  return fundingLegKey(point.exchange, point.symbol, point.dex) === fundingLegKey(leg.exchange, leg.symbol, leg.dex);
}

export function fundingHistoryFailedForLeg(warnings: string[], leg: PairSpreadLegQuery | null | undefined): boolean {
  if (!leg) return false;
  const prefix = `${leg.exchange}:${leg.dex ? `${leg.dex}:` : ""}${leg.symbol} 历史资金费率失败`;
  return warnings.some((warning) => warning.startsWith(prefix));
}

function missingFundingRateTitle(
  leg: PairSpreadLegQuery | null | undefined,
  warnings: string[],
  requestFailed = false
): string {
  if (leg?.market_type === "spot") return "现货无资金费率";
  return requestFailed || fundingHistoryFailedForLeg(warnings, leg) ? "该腿费率取数失败" : "该时点无结算";
}

function fundingRateColumnTitle(leg: PairSpreadLegQuery | null | undefined, fallback: string): ReactNode {
  if (!leg) {
    return fallback;
  }
  return (
    <span className="pair-funding-column-title">
      <span>
        {leg.exchange === "hyperliquid" ? hyperliquidDexText(leg.dex) : exchangeLabels[leg.exchange] ?? leg.exchange} {leg.market_type === "spot" ? "现货" : "费率"}
      </span>
      <small>{leg.symbol}</small>
    </span>
  );
}

function buildFundingRateDiffRowsFromHistory(
  fundingHistory: PairSpreadFundingPoint[],
  leg1: PairSpreadLegQuery,
  leg2: PairSpreadLegQuery
): FundingRateDiffRow[] {
  const rowsByTime = new Map<string, FundingRateDiffRow>();
  for (const point of fundingHistory) {
    const fundingTime = fundingTimeBucket(point.funding_time);
    const isLeft = fundingPointBelongsTo(point, leg1);
    const isRight = fundingPointBelongsTo(point, leg2);
    if (!isLeft && !isRight) {
      continue;
    }
    const row =
      rowsByTime.get(fundingTime) ??
      {
        funding_time: fundingTime,
        left_rate_pct: null,
        right_rate_pct: null,
        net_rate_pct: null,
        source: "history" as const
      };
    if (isLeft) {
      row.left_rate_pct = finiteRate(point.funding_rate_pct);
    }
    if (isRight) {
      row.right_rate_pct = finiteRate(point.funding_rate_pct);
    }
    rowsByTime.set(fundingTime, row);
  }

  const historyRows = [...rowsByTime.values()]
    .map((row) => {
      const leftRate = finiteRate(row.left_rate_pct);
      const rightRate = finiteRate(row.right_rate_pct);
      // 净费率按右侧费率减左侧费率，和价差方向保持一致。
      return {
        ...row,
        left_rate_pct: leftRate,
        right_rate_pct: rightRate,
        net_rate_pct: leftRate === null && rightRate === null ? null : (rightRate ?? 0) - (leftRate ?? 0)
      };
    })
    .sort((a, b) => dayjs.utc(b.funding_time).valueOf() - dayjs.utc(a.funding_time).valueOf());
  return historyRows;
}

export function buildFundingRateDiffRows(result: PairSpreadQueryResult | null): FundingRateDiffRow[] {
  if (!result) {
    return [];
  }

  const historyRows = buildFundingRateDiffRowsFromHistory(result.funding_history ?? [], result.leg1, result.leg2);

  if (historyRows.length > 0) {
    return historyRows;
  }

  const current = result.current;
  const leftRate = finiteRate(current?.leg1.funding_rate_pct);
  const rightRate = finiteRate(current?.leg2.funding_rate_pct);
  if (!current || (leftRate === null && rightRate === null)) {
    return [];
  }
  return [
    {
      funding_time: current.observed_at,
      left_rate_pct: leftRate,
      right_rate_pct: rightRate,
      // 仅计算净费率时将缺失的一侧按 0 处理。
      net_rate_pct: (rightRate ?? 0) - (leftRate ?? 0),
      source: "current"
    }
  ];
}

function buildFundingRateTotalSummary(
  rows: FundingRateDiffRow[],
  result: PairSpreadQueryResult | null,
  startInput: string,
  endInput: string
): FundingRateTotalSummary {
  const hasCustomRange = Boolean(startInput.trim() || endInput.trim());
  const customStart = parseBeijingDatetimeInput(startInput);
  const customEnd = parseBeijingDatetimeInput(endInput);
  const defaultEnd = result?.observed_at
    ? dayjs.utc(result.observed_at)
    : result?.last_seen_at
      ? dayjs.utc(result.last_seen_at)
      : null;
  const defaultStart = result && defaultEnd ? defaultEnd.subtract(result.hours, "hour") : null;
  const start = hasCustomRange ? customStart : defaultStart;
  const end = hasCustomRange ? customEnd : defaultEnd;

  if (hasCustomRange && startInput.trim() && !customStart) {
    return {
      rows: [],
      left_total_pct: null,
      right_total_pct: null,
      net_total_pct: null,
      start_at: null,
      end_at: end?.toISOString() ?? null,
      custom: true,
      warning: "开始时间格式不正确。"
    };
  }
  if (hasCustomRange && endInput.trim() && !customEnd) {
    return {
      rows: [],
      left_total_pct: null,
      right_total_pct: null,
      net_total_pct: null,
      start_at: start?.toISOString() ?? null,
      end_at: null,
      custom: true,
      warning: "结束时间格式不正确。"
    };
  }
  if (start && end && start.valueOf() > end.valueOf()) {
    return {
      rows: [],
      left_total_pct: null,
      right_total_pct: null,
      net_total_pct: null,
      start_at: start.toISOString(),
      end_at: end.toISOString(),
      custom: hasCustomRange,
      warning: "开始时间不能晚于结束时间。"
    };
  }

  const filteredRows = rows.filter((row) => {
    const rowTime = dayjs.utc(row.funding_time);
    if (!rowTime.isValid()) {
      return false;
    }
    if (start && rowTime.valueOf() < start.valueOf()) {
      return false;
    }
    if (end && rowTime.valueOf() > end.valueOf()) {
      return false;
    }
    return true;
  });
  const totals = filteredRows.reduce(
    (acc, row) => {
      const leftRate = finiteRate(row.left_rate_pct);
      const rightRate = finiteRate(row.right_rate_pct);
      if (leftRate !== null) acc.left = (acc.left ?? 0) + leftRate;
      if (rightRate !== null) acc.right = (acc.right ?? 0) + rightRate;
      acc.net += finiteRate(row.net_rate_pct) ?? 0;
      return acc;
    },
    { left: null as number | null, right: null as number | null, net: 0 }
  );
  return {
    rows: filteredRows,
    left_total_pct: result?.leg1.market_type === "spot" ? null : totals.left,
    right_total_pct: result?.leg2.market_type === "spot" ? null : totals.right,
    net_total_pct: filteredRows.length ? totals.net : null,
    start_at: start?.toISOString() ?? null,
    end_at: end?.toISOString() ?? null,
    custom: hasCustomRange,
    warning: hasCustomRange && filteredRows.length === 0
      ? "指定时间段没有资金费率结算记录；资金费率通常只在交易所结算时间产生。"
      : ""
  };
}

function fundingRateSummaryRangeLabel(summary: FundingRateTotalSummary): string {
  const prefix = summary.custom ? "指定时间" : "当前周期";
  if (summary.start_at && summary.end_at) {
    return `${prefix} ${time(summary.start_at)} - ${time(summary.end_at)}`;
  }
  if (summary.start_at) {
    return `${prefix} ${time(summary.start_at)} 之后`;
  }
  if (summary.end_at) {
    return `${prefix} ${time(summary.end_at)} 之前`;
  }
  return prefix;
}

function realtimeFundingPointToRow(point: PairSpreadRealtimeFundingPoint): FundingRateDiffRow | null {
  const leftRate = finiteRate(point.left_rate_pct);
  const rightRate = finiteRate(point.right_rate_pct);
  const netRate = finiteRate(point.net_rate_pct);
  if (leftRate === null && rightRate === null && netRate === null) {
    return null;
  }
  return {
    funding_time: fundingTimeBucket(point.bucket_at),
    left_rate_pct: leftRate,
    right_rate_pct: rightRate,
    net_rate_pct: leftRate === null && rightRate === null ? null : netRate ?? (rightRate ?? 0) - (leftRate ?? 0),
    source: "realtime"
  };
}

export function buildRealtimeFundingRateDiffRows(result: PairSpreadQueryResult | null): FundingRateDiffRow[] {
  if (!result) {
    return [];
  }
  const sampleRows = (result.realtime_funding ?? [])
    .map(realtimeFundingPointToRow)
    .filter((row): row is FundingRateDiffRow => row !== null)
    .sort((a, b) => dayjs.utc(b.funding_time).valueOf() - dayjs.utc(a.funding_time).valueOf())
    .slice(0, 500);
  if (sampleRows.length > 0) {
    return sampleRows;
  }

  const current = result.current;
  const leftRate = finiteRate(current?.leg1.funding_rate_pct);
  const rightRate = finiteRate(current?.leg2.funding_rate_pct);
  if (!current || (leftRate === null && rightRate === null)) {
    return [];
  }
  return [
    {
      funding_time: current.observed_at,
      left_rate_pct: leftRate,
      right_rate_pct: rightRate,
      net_rate_pct: (rightRate ?? 0) - (leftRate ?? 0),
      source: "current"
    }
  ];
}

export function buildMinuteFundingRateDiffRows(status: PairSpreadFundingRecordStatus | null): FundingRateDiffRow[] {
  if (!status?.watched) {
    return [];
  }
  return (status.samples ?? [])
    .map((point): FundingRateDiffRow | null => {
      const leftRate = finiteRate(point.left_rate_pct);
      const rightRate = finiteRate(point.right_rate_pct);
      const netRate = finiteRate(point.net_rate_pct);
      if (leftRate === null && rightRate === null && netRate === null) {
        return null;
      }
      return {
        funding_time: fundingTimeBucket(point.bucket_at),
        left_rate_pct: leftRate,
        right_rate_pct: rightRate,
        net_rate_pct: leftRate === null && rightRate === null ? null : netRate ?? (rightRate ?? 0) - (leftRate ?? 0),
        source: "minute_record" as const
      };
    })
    .filter((row): row is FundingRateDiffRow => row !== null)
    .sort((a, b) => dayjs.utc(a.funding_time).valueOf() - dayjs.utc(b.funding_time).valueOf())
    .slice(-4000);
}

function PairWarningSummary({ warnings }: { warnings: string[] }) {
  const messages = warnings.filter(Boolean);
  if (!messages.length) return null;
  return (
    <details className="pair-warning-summary">
      <summary><strong>{messages.length} 条提示</strong><span>{messages[0]}</span></summary>
      <ul>{messages.map((message, index) => <li key={index}>{message}</li>)}</ul>
    </details>
  );
}

function PairDetailTabs({ items }: { items: NonNullable<TabsProps["items"]> }) {
  const [activeKey, setActiveKey] = useState(() => {
    try {
      const saved = localStorage.getItem("pair-monitor-detail-tab");
      return saved && items.some((item) => item.key === saved) ? saved : "funding";
    } catch {
      return "funding";
    }
  });
  return <Tabs
    className="pair-detail-tabs"
    activeKey={activeKey}
    items={items}
    onChange={(key) => {
      setActiveKey(key);
      try {
        localStorage.setItem("pair-monitor-detail-tab", key);
      } catch {
        // Storage may be unavailable; tab navigation still works for this visit.
      }
    }}
  />;
}

export function PairMonitorPage() {
  const [templateLines, setTemplateLines] = useState<TemplateLines | null>(null);
  const [chartVersion, setChartVersion] = useState<ChartVersion>(readVersion);
  const [form] = Form.useForm<PairSpreadFormValues>();
  const watchedFormValues = Form.useWatch([], form);
  const watchedLeg1Exchange = Form.useWatch("leg1_exchange", form);
  const watchedLeg1MarketType = Form.useWatch("leg1_market_type", form);
  const watchedLeg1Dex = Form.useWatch("leg1_dex", form);
  const watchedLeg2Exchange = Form.useWatch("leg2_exchange", form);
  const watchedLeg2MarketType = Form.useWatch("leg2_market_type", form);
  const watchedLeg2Dex = Form.useWatch("leg2_dex", form);
  useEffect(() => {
    if (watchedLeg1Exchange === "arcus" && watchedLeg1MarketType === "spot") {
      form.setFieldValue("leg1_market_type", "future");
    }
    if (watchedLeg2Exchange === "arcus" && watchedLeg2MarketType === "spot") {
      form.setFieldValue("leg2_market_type", "future");
    }
  }, [form, watchedLeg1Exchange, watchedLeg1MarketType, watchedLeg2Exchange, watchedLeg2MarketType]);
  const initialUrlQuery = useMemo(() => pairQueryFromUrl(), []);
  const initialCachedState = useMemo(() => {
    const cached = loadLastPairSpreadState();
    if (!cached) {
      return null;
    }
    if (!initialUrlQuery) {
      return cached;
    }
    return pairQueryKey(cached.values, cached.hours, cached.intervalSeconds) ===
      pairQueryKey(initialUrlQuery.values, initialUrlQuery.hours, initialUrlQuery.intervalSeconds)
      ? cached
      : null;
  }, [initialUrlQuery]);
  const initialDayCompareEnabled = initialCachedState?.showDayCompare ?? false;
  const initialDayCompareHistoryDays = initialCachedState?.dayCompareDays ?? DEFAULT_DAY_COMPARE_DAYS;
  const initialDayCompareSettings = normalizeDayCompareSettings({
    mode: initialCachedState?.dayCompareMode,
    startTime: initialCachedState?.dayCompareStartTime,
    endTime: initialCachedState?.dayCompareEndTime
  });
  const initialFormValues = initialCachedState?.values ?? initialUrlQuery?.values ?? defaultFormValues;
  const initialHours = initialCachedState?.hours ?? initialUrlQuery?.hours ?? 4;
  const initialIntervalSeconds = initialCachedState?.intervalSeconds ?? initialUrlQuery?.intervalSeconds ?? DEFAULT_PAIR_INTERVAL_SECONDS;
  const loadedUrlQueryRef = useRef("");
  const pendingCachedQueryRef = useRef(
    initialCachedState
      ? {
          values: initialCachedState.values,
          hours: initialCachedState.hours,
          intervalSeconds: initialCachedState.intervalSeconds,
          showDayCompare: initialDayCompareEnabled,
          dayCompareDays: initialDayCompareHistoryDays,
          dayCompareSettings: initialDayCompareSettings
        }
      : null
  );
  const [hours, setHours] = useState(() => initialHours);
  const [intervalSeconds, setIntervalSeconds] = useState(() => initialIntervalSeconds);
  const [customInterval, setCustomInterval] = useState(
    () => intervalSelectValue(initialIntervalSeconds) === CUSTOM_INTERVAL_VALUE
  );
  const [pairSymbolMode, setPairSymbolMode] = useState<PairSymbolMode>(() => pairSymbolModeFromValues(initialFormValues));
  const [locationSearch, setLocationSearch] = useState(() =>
    typeof window === "undefined" ? "" : window.location.search
  );
  const [autoRefresh, setAutoRefresh] = useState(false);
  const [showPremiumCompare, setShowPremiumCompare] = useState<boolean>(() => readPremiumCompareEnabled(readVersion()));
  const [showDayCompare, setShowDayCompare] = useState(() => initialDayCompareEnabled);
  const [dayCompareDays, setDayCompareDays] = useState(() => initialDayCompareHistoryDays);
  const [dayCompareMode, setDayCompareMode] = useState<DayCompareWindowMode>(() => initialDayCompareSettings.mode);
  const [dayCompareStartTime, setDayCompareStartTime] = useState(() => initialDayCompareSettings.startTime);
  const [dayCompareEndTime, setDayCompareEndTime] = useState(() => initialDayCompareSettings.endTime);
  const [diagnosticThresholdPct, setDiagnosticThresholdPct] = useState(loadDiagnosticThreshold);
  const [savedPresets, setSavedPresets] = useState<SavedPairSpreadPreset[]>(() => loadSavedPairPresets());
  const [pageView, setPageView] = useState<"single" | "compare">(() => {
    if (typeof window === "undefined") return "single";
    return new URLSearchParams(window.location.search).get("view") === "compare" ? "compare" : "single";
  });
  const [compareConfig, setCompareConfig] = useState<CompareUrlConfig | null>(() => {
    if (typeof window === "undefined") return null;
    return decodeCompareConfigFromSearchParams(new URLSearchParams(window.location.search));
  });
  const [compareItems, setCompareItems] = useState<CompareItem[]>(() => {
    if (typeof window === "undefined") return [];
    return decodeCompareConfigFromSearchParams(new URLSearchParams(window.location.search))?.items ?? [];
  });
  const [savedPresetSearch, setSavedPresetSearch] = useState("");
  const [savedPresetsExpanded, setSavedPresetsExpanded] = useState(() => {
    try {
      return localStorage.getItem("pair-saved-expanded") === "true";
    } catch {
      return false;
    }
  });
  const [presetSyncError, setPresetSyncError] = useState("");
  const pendingPresetWriteRef = useRef<PendingPresetWrite | null>(null);
  const [watchSaving, setWatchSaving] = useState(false);
  const presetSyncStartedRef = useRef(false);
  const presetMutationVersionRef = useRef(0);
  const [hyperliquidMarkets, setHyperliquidMarkets] = useState<HyperliquidDexMarket[]>([]);
  const hyperliquidMarketsPromiseRef = useRef<Promise<HyperliquidDexMarket[]> | null>(null);
  const [result, setResult] = useState<PairSpreadQueryResult | null>(() => initialCachedState?.result ?? null);
  const [diagnostic, setDiagnostic] = useState<PairSpreadDiagnosticResult | null>(null);
  const [premiumCompare, setPremiumCompare] = useState<PairPremiumCompareResult | null>(null);
  const [dayCompareSeries, setDayCompareSeries] = useState<PairDayCompareSeries[]>([]);
  const [loading, setLoading] = useState(false);
  const [diagnosticLoading, setDiagnosticLoading] = useState(false);
  const [premiumLoading, setPremiumLoading] = useState(false);
  const [dayCompareLoading, setDayCompareLoading] = useState(false);
  const [fundingRecordLoading, setFundingRecordLoading] = useState(false);
  const [error, setError] = useState("");
  const [diagnosticError, setDiagnosticError] = useState("");
  const [premiumError, setPremiumError] = useState("");
  const [dayCompareError, setDayCompareError] = useState("");
  const [fundingRecordError, setFundingRecordError] = useState("");
  const [fundingRecordStatus, setFundingRecordStatus] = useState<PairSpreadFundingRecordStatus | null>(null);
  const [fundingRecordOwnerKey, setFundingRecordOwnerKey] = useState("");
  const [fundingSummaryStart, setFundingSummaryStart] = useState("");
  const [fundingSummaryEnd, setFundingSummaryEnd] = useState("");
  const [fundingSummaryDraftStart, setFundingSummaryDraftStart] = useState("");
  const [fundingSummaryDraftEnd, setFundingSummaryDraftEnd] = useState("");
  const [fundingSummaryRows, setFundingSummaryRows] = useState<FundingRateDiffRow[] | null>(null);
  const [fundingSummaryLoading, setFundingSummaryLoading] = useState(false);
  const [fundingSummaryError, setFundingSummaryError] = useState("");
  const [fundingSummaryRequestFailed, setFundingSummaryRequestFailed] = useState(false);
  const initialDayCompareLoadedRef = useRef(false);
  const initialPremiumCompareLoadedRef = useRef(false);
  const activeQuerySeqRef = useRef(0);
  const premiumRequestSeqRef = useRef(0);
  const fundingRecordRequestSeqRef = useRef(0);
  const dayCompareRequestSeqRef = useRef(0);
  const premiumCompareRef = useRef<PairPremiumCompareResult | null>(null);
  premiumCompareRef.current = premiumCompare;
  const showPremiumCompareRef = useRef(showPremiumCompare);
  showPremiumCompareRef.current = showPremiumCompare;
  const auxBusyRef = useRef(false);
  auxBusyRef.current = premiumLoading || dayCompareLoading;
  const lastResultPairConfigIdRef = useRef<string>(
    initialCachedState?.result ? pairConfigId(pairFormFromResult(initialCachedState.result)) : ""
  );
  const savedPresetGroups = useMemo(() => groupSavedPairPresets(savedPresets), [savedPresets]);
  const normalizedSavedPresetSearch = savedPresetSearch.trim().toLowerCase();
  const filteredSavedPresetGroups = useMemo(() => {
    if (!normalizedSavedPresetSearch) return savedPresetGroups;
    return savedPresetGroups
      .map((group) => ({
        ...group,
        presets: group.presets.filter((preset) => savedPairPresetMatchesSearch(preset, normalizedSavedPresetSearch))
      }))
      .filter((group) => group.presets.length > 0);
  }, [savedPresetGroups, normalizedSavedPresetSearch]);
  const visibleSavedPresetGroups = normalizedSavedPresetSearch || savedPresetsExpanded
    ? filteredSavedPresetGroups
    : filteredSavedPresetGroups.slice(0, 4);
  const currentPairConfigId = pairConfigId(normalizePairFormForSymbolMode(
    { ...initialFormValues, ...watchedFormValues },
    pairSymbolMode
  ));
  const hyperliquidDexOptions = useMemo(
    () => hyperliquidDexSelectOptions(hyperliquidMarkets),
    [hyperliquidMarkets]
  );
  const leg1HyperliquidAssets = useMemo(
    () => hyperliquidAssetOptions(hyperliquidMarkets, watchedLeg1Dex),
    [hyperliquidMarkets, watchedLeg1Dex]
  );
  const leg2HyperliquidAssets = useMemo(
    () => hyperliquidAssetOptions(hyperliquidMarkets, watchedLeg2Dex),
    [hyperliquidMarkets, watchedLeg2Dex]
  );
  const loadHyperliquidMarkets = useCallback(async () => {
    if (hyperliquidMarketsPromiseRef.current) {
      return hyperliquidMarketsPromiseRef.current;
    }
    const request = listHyperliquidMarkets()
      .then((markets) => {
        setHyperliquidMarkets(markets);
        return markets;
      })
      .finally(() => {
        hyperliquidMarketsPromiseRef.current = null;
      });
    hyperliquidMarketsPromiseRef.current = request;
    return request;
  }, []);
  const resolvePairHyperliquidDexes = useCallback(async (values: PairSpreadFormValues): Promise<PairSpreadFormValues> => {
    const leg1UsesDex = isHyperliquidFuture(values.leg1_exchange, values.leg1_market_type);
    const leg2UsesDex = isHyperliquidFuture(values.leg2_exchange, values.leg2_market_type);
    if (!leg1UsesDex && !leg2UsesDex) {
      return values;
    }
    const markets = hyperliquidMarkets.length ? hyperliquidMarkets : await loadHyperliquidMarkets();
    if (!markets.length) {
      throw new Error("Hyperliquid DEX 市场列表为空，请稍后重试");
    }
    return {
      ...values,
      leg1_dex: leg1UsesDex ? resolveHyperliquidDex(markets, values.leg1_symbol, values.leg1_dex) : values.leg1_dex,
      leg2_dex: leg2UsesDex ? resolveHyperliquidDex(markets, values.leg2_symbol, values.leg2_dex) : values.leg2_dex
    };
  }, [hyperliquidMarkets, loadHyperliquidMarkets]);

  const runPresetWrite = async (
    operation: PendingPresetWrite["operation"],
    errorPrefix: string,
    redirectOnUnauthorized = true
  ) => {
    const mutationVersion = presetMutationVersionRef.current;
    try {
      await operation();
      if (presetMutationVersionRef.current === mutationVersion) {
        pendingPresetWriteRef.current = null;
        setPresetSyncError("");
      }
    } catch (exc) {
      if (presetMutationVersionRef.current !== mutationVersion) return;
      const detail = exc instanceof Error ? exc.message : String(exc);
      setPresetSyncError(errorPrefix + detail);
      if (exc instanceof ApiError && exc.status === 401) {
        pendingPresetWriteRef.current = { operation, errorPrefix };
        if (redirectOnUnauthorized) redirectToLogin();
      } else {
        pendingPresetWriteRef.current = null;
      }
    }
  };

  useEffect(() => {
    if (presetSyncStartedRef.current) {
      return;
    }
    presetSyncStartedRef.current = true;
    const localPresets = loadSavedPairPresets();
    const initialMutationVersion = presetMutationVersionRef.current;

    const syncSavedPresets = async () => {
      let serverPresets = normalizeSavedPairPresetList(await listPairSpreadPresets());
      const migrated = window.localStorage.getItem(PAIR_SPREAD_PRESETS_SERVER_MIGRATED_KEY) === "1";
      if (!migrated && localPresets.length > 0) {
        serverPresets = normalizeSavedPairPresetList(
          await mergePairSpreadPresets(localPresets)
        );
      }
      if (!migrated) {
        window.localStorage.setItem(PAIR_SPREAD_PRESETS_SERVER_MIGRATED_KEY, "1");
      }
      if (presetMutationVersionRef.current === initialMutationVersion) {
        setSavedPresets(serverPresets);
        storeSavedPairPresets(serverPresets);
      }
    };

    void runPresetWrite(syncSavedPresets, "已保存标的对同步失败，当前显示本机缓存：", false);
  }, []);

  useEffect(() => {
    if (
      isHyperliquidFuture(watchedLeg1Exchange, watchedLeg1MarketType) ||
      isHyperliquidFuture(watchedLeg2Exchange, watchedLeg2MarketType)
    ) {
      void loadHyperliquidMarkets();
    }
  }, [
    loadHyperliquidMarkets,
    watchedLeg1Exchange,
    watchedLeg1MarketType,
    watchedLeg2Exchange,
    watchedLeg2MarketType
  ]);

  const recentPoints = useMemo(
    () => pairDisplayPoints(result).reverse().slice(0, 180),
    [result]
  );
  const fundingDiffRows = useMemo(() => buildFundingRateDiffRows(result), [result]);
  const realtimeFundingDiffRows = useMemo(() => buildRealtimeFundingRateDiffRows(result), [result]);
  const minuteFundingDiffRows = useMemo(
    () => buildMinuteFundingRateDiffRows(fundingRecordStatus),
    [fundingRecordStatus]
  );
  const fundingSummaryActive = Boolean(fundingSummaryStart.trim() || fundingSummaryEnd.trim());
  const fundingHistoryWarnings = (result?.warnings ?? []).filter((warning) => warning.includes("历史资金费率失败"));
  const activeFundingWarnings = fundingSummaryActive ? fundingSummaryError.split("；") : fundingHistoryWarnings;
  const activeFundingRequestFailed = fundingSummaryActive && fundingSummaryRequestFailed;
  const leftMissingFundingTitle = missingFundingRateTitle(result?.leg1, activeFundingWarnings, activeFundingRequestFailed);
  const rightMissingFundingTitle = missingFundingRateTitle(result?.leg2, activeFundingWarnings, activeFundingRequestFailed);
  const fundingSummarySourceRows = fundingSummaryActive ? fundingSummaryRows ?? [] : fundingDiffRows;
  const fundingRateTotalSummary = useMemo(
    () => buildFundingRateTotalSummary(fundingSummarySourceRows, result, fundingSummaryStart, fundingSummaryEnd),
    [fundingSummaryEnd, fundingSummarySourceRows, fundingSummaryStart, result]
  );
  const fundingDiffTableRows = fundingSummaryActive ? fundingRateTotalSummary.rows : fundingDiffRows;
  const fundingSummaryChanged =
    fundingSummaryDraftStart !== fundingSummaryStart ||
    fundingSummaryDraftEnd !== fundingSummaryEnd;
  const fundingSummaryPairKey = useMemo(
    () => (result ? pairPresetId(pairFormFromResult(result)) : ""),
    [result]
  );
  const latestFundingDiff =
    realtimeFundingDiffRows.find((row) => finiteRate(row.net_rate_pct) !== null) ??
    fundingDiffRows.find((row) => finiteRate(row.net_rate_pct) !== null);
  const dayCompareSettings = useMemo(
    () => normalizeDayCompareSettings({
      mode: dayCompareMode,
      startTime: dayCompareStartTime,
      endTime: dayCompareEndTime
    }),
    [dayCompareMode, dayCompareEndTime, dayCompareStartTime]
  );
  const fundingDiffColumns = useMemo<ColumnsType<FundingRateDiffRow>>(
    () => [
      {
        title: "时间",
        dataIndex: "funding_time",
        width: 112,
        render: (value: string, row) => (
          <span className="pair-funding-time-cell">
            <span>{time(value)}</span>
            {row.source === "current" ? <Tag color="blue">当前</Tag> : null}
          </span>
        )
      },
      {
        title: fundingRateColumnTitle(result?.leg1, "左侧费率"),
        dataIndex: "left_rate_pct",
        align: "right",
        width: 138,
        render: (value: number | null) => <FundingRateValue value={value} missingTitle={leftMissingFundingTitle} />
      },
      {
        title: fundingRateColumnTitle(result?.leg2, "右侧费率"),
        dataIndex: "right_rate_pct",
        align: "right",
        width: 138,
        render: (value: number | null) => <FundingRateValue value={value} missingTitle={rightMissingFundingTitle} />
      },
      {
        title: "净费率",
        dataIndex: "net_rate_pct",
        align: "right",
        width: 118,
        render: (value: number | null) => <FundingRateValue value={value} strong />
      }
    ],
    [result?.leg1, result?.leg2, leftMissingFundingTitle, rightMissingFundingTitle]
  );

  const loadFundingRecordStatus = useCallback(async (pairResult: PairSpreadQueryResult) => {
    const reqSeq = ++fundingRecordRequestSeqRef.current;
    const ownerKey = pairIdentityKey(pairResult);
    if (!supportsFundingRecord(pairResult)) {
      if (fundingRecordRequestSeqRef.current === reqSeq) {
        setFundingRecordStatus(null);
        setFundingRecordOwnerKey("");
        setFundingRecordError("");
        setFundingRecordLoading(false);
      }
      return null;
    }
    setFundingRecordLoading(true);
    setFundingRecordError("");
    try {
      const nextStatus = await getPairSpreadFundingRecordStatus(fundingRecordStatusQuery(pairResult));
      if (fundingRecordRequestSeqRef.current !== reqSeq) {
        return null;
      }
      setFundingRecordStatus(nextStatus);
      setFundingRecordOwnerKey(ownerKey);
      if (nextStatus.warnings.length) {
        setFundingRecordError(nextStatus.warnings.join("；"));
      }
      return nextStatus;
    } catch (exc) {
      if (fundingRecordRequestSeqRef.current !== reqSeq) {
        return null;
      }
      setFundingRecordStatus(null);
      setFundingRecordOwnerKey("");
      setFundingRecordError(exc instanceof Error ? exc.message : String(exc));
      return null;
    } finally {
      if (fundingRecordRequestSeqRef.current === reqSeq) {
        setFundingRecordLoading(false);
      }
    }
  }, []);

  const runDiagnostic = useCallback(async () => {
    if (!result) {
      setDiagnosticError("请先查询一个价差对。");
      return;
    }
    const threshold = clampDiagnosticThreshold(diagnosticThresholdPct);
    setDiagnosticLoading(true);
    setDiagnosticError("");
    try {
      const next = await queryPairSpreadDiagnostics({
        leg1_exchange: result.leg1.exchange,
        leg1_market_type: result.leg1.market_type,
        leg1_dex: result.leg1.dex ?? undefined,
        leg1_symbol: result.leg1.symbol,
        leg2_exchange: result.leg2.exchange,
        leg2_market_type: result.leg2.market_type,
        leg2_dex: result.leg2.dex ?? undefined,
        leg2_symbol: result.leg2.symbol,
        leg2_multiplier: result.leg2_multiplier,
        hours: result.hours,
        interval_seconds: resultIntervalSeconds(result),
        threshold_pct: threshold,
        end_at: result.observed_at
      });
      setDiagnostic(next);
    } catch (exc) {
      setDiagnostic(null);
      setDiagnosticError(exc instanceof Error ? exc.message : String(exc));
    } finally {
      setDiagnosticLoading(false);
    }
  }, [diagnosticThresholdPct, result]);

  const saveDiagnosticParameter = useCallback(() => {
    const nextThreshold = clampDiagnosticThreshold(diagnosticThresholdPct);
    setDiagnosticThresholdPct(nextThreshold);
    saveDiagnosticThreshold(nextThreshold);
    setDiagnosticError("");
  }, [diagnosticThresholdPct]);

  const toggleFundingRecord = useCallback(async () => {
    const payload = fundingRecordRequestFromResult(result);
    if (!result || !payload) {
      setFundingRecordError("分钟资金费率记录只支持合约对。");
      return;
    }
    const reqSeq = ++fundingRecordRequestSeqRef.current;
    const ownerKey = pairIdentityKey(result);
    setFundingRecordLoading(true);
    setFundingRecordError("");
    try {
      const nextStatus = fundingRecordStatus?.watched
        ? await stopPairSpreadFundingRecord(payload, result.hours)
        : await startPairSpreadFundingRecord(payload, result.hours);
      if (fundingRecordRequestSeqRef.current !== reqSeq) {
        return;
      }
      setFundingRecordStatus(nextStatus);
      setFundingRecordOwnerKey(ownerKey);
      if (nextStatus.warnings.length) {
        setFundingRecordError(nextStatus.warnings.join("；"));
      }
    } catch (exc) {
      if (fundingRecordRequestSeqRef.current === reqSeq) {
        setFundingRecordError(exc instanceof Error ? exc.message : String(exc));
      }
    } finally {
      if (fundingRecordRequestSeqRef.current === reqSeq) {
        setFundingRecordLoading(false);
      }
    }
  }, [fundingRecordStatus?.watched, result]);

  const loadPremiumCompare = useCallback(async (pairResult: PairSpreadQueryResult) => {
    const reqSeq = ++premiumRequestSeqRef.current;
    const ownerKey = pairIdentityKey(pairResult);
    setPremiumLoading(true);
    setPremiumError("");
    try {
      const leftSupported = supportsPremiumIndexLeg(pairResult.leg1);
      const rightSupported = supportsPremiumIndexLeg(pairResult.leg2);
      if (!leftSupported && !rightSupported) {
        if (premiumRequestSeqRef.current === reqSeq) {
          setPremiumCompare({
            pairKey: ownerKey,
            left: null,
            right: null,
            warnings: ["溢价指数只适用于受支持的合约交易所；当前标的对暂不支持溢价指数历史对比。"]
          });
        }
        return;
      }
      const intervalMinutes = intervalMinutesParam(resultIntervalSeconds(pairResult));
      const [left, right] = await Promise.allSettled([
        leftSupported
          ? queryPremiumIndex({
              exchange: pairResult.leg1.exchange,
              symbol: pairResult.leg1.symbol,
              dex: pairResult.leg1.dex ?? undefined,
              hours: pairResult.hours,
              interval_minutes: intervalMinutes
            })
          : Promise.resolve(null),
        rightSupported
          ? queryPremiumIndex({
              exchange: pairResult.leg2.exchange,
              symbol: pairResult.leg2.symbol,
              dex: pairResult.leg2.dex ?? undefined,
              hours: pairResult.hours,
              interval_minutes: intervalMinutes
            })
          : Promise.resolve(null)
      ]);
      if (premiumRequestSeqRef.current !== reqSeq) {
        return;
      }
      const warnings: string[] = [];
      if (!leftSupported && pairResult.leg1.market_type === "future") {
        warnings.push(`左腿 ${pairResult.leg1.exchange} 暂不支持溢价指数历史，仅展示右腿溢价。`);
      }
      if (!rightSupported && pairResult.leg2.market_type === "future") {
        warnings.push(`右腿 ${pairResult.leg2.exchange} 暂不支持溢价指数历史，仅展示左腿溢价。`);
      }
      if (left.status === "rejected") {
        warnings.push(`左腿溢价指数失败：${left.reason instanceof Error ? left.reason.message : String(left.reason)}`);
      }
      if (right.status === "rejected") {
        warnings.push(`右腿溢价指数失败：${right.reason instanceof Error ? right.reason.message : String(right.reason)}`);
      }
      const normalizeResult = (value: PremiumIndexQueryResult | null): PremiumIndexQueryResult | null =>
        value && Array.isArray(value.points) ? value : null;
      setPremiumCompare({
        pairKey: ownerKey,
        left: left.status === "fulfilled" ? normalizeResult(left.value) : null,
        right: right.status === "fulfilled" ? normalizeResult(right.value) : null,
        warnings
      });
    } catch (exc) {
      if (premiumRequestSeqRef.current === reqSeq) {
        setPremiumError(exc instanceof Error ? exc.message : String(exc));
      }
    } finally {
      if (premiumRequestSeqRef.current === reqSeq) {
        setPremiumLoading(false);
      }
    }
  }, []);

  const refreshPremiumCompareCurrent = useCallback(async (pairResult: PairSpreadQueryResult) => {
    const existingSnapshot = premiumCompareRef.current;
    const ownerKey = pairIdentityKey(pairResult);
    const expectedIntervalMinutes = intervalMinutesParam(resultIntervalSeconds(pairResult));
    const leftSupported = supportsPremiumIndexLeg(pairResult.leg1);
    const rightSupported = supportsPremiumIndexLeg(pairResult.leg2);
    const hasAnyLoadedLeg = Boolean(existingSnapshot?.left || existingSnapshot?.right);
    const sameLegs = Boolean(
      existingSnapshot &&
      existingSnapshot.pairKey === ownerKey &&
      hasAnyLoadedLeg &&
      (!leftSupported || (
        existingSnapshot.left &&
        existingSnapshot.left.exchange === pairResult.leg1.exchange &&
        existingSnapshot.left.symbol === pairResult.leg1.symbol &&
        (existingSnapshot.left.dex ?? "") === (pairResult.leg1.dex ?? "") &&
        existingSnapshot.left.hours === pairResult.hours &&
        existingSnapshot.left.interval_minutes === expectedIntervalMinutes
      )) &&
      (!rightSupported || (
        existingSnapshot.right &&
        existingSnapshot.right.exchange === pairResult.leg2.exchange &&
        existingSnapshot.right.symbol === pairResult.leg2.symbol &&
        (existingSnapshot.right.dex ?? "") === (pairResult.leg2.dex ?? "") &&
        existingSnapshot.right.hours === pairResult.hours &&
        existingSnapshot.right.interval_minutes === expectedIntervalMinutes
      ))
    );
    if (!sameLegs) {
      await loadPremiumCompare(pairResult);
      return;
    }
    const reqSeq = ++premiumRequestSeqRef.current;
    setPremiumLoading(true);
    setPremiumError("");
    try {
      if (!leftSupported && !rightSupported) {
        if (premiumRequestSeqRef.current === reqSeq) {
          setPremiumCompare((existing) => existing ?? {
            pairKey: ownerKey,
            left: null,
            right: null,
            warnings: ["溢价指数只适用于受支持的合约交易所；当前标的对暂不支持溢价指数历史对比。"]
          });
        }
        return;
      }
      const [left, right] = await Promise.allSettled([
        leftSupported && existingSnapshot?.left
          ? getCurrentPremiumIndex({
              exchange: pairResult.leg1.exchange,
              symbol: pairResult.leg1.symbol,
              dex: pairResult.leg1.dex ?? undefined
            })
          : Promise.resolve(null),
        rightSupported && existingSnapshot?.right
          ? getCurrentPremiumIndex({
              exchange: pairResult.leg2.exchange,
              symbol: pairResult.leg2.symbol,
              dex: pairResult.leg2.dex ?? undefined
            })
          : Promise.resolve(null)
      ]);
      if (premiumRequestSeqRef.current !== reqSeq) {
        return;
      }
      setPremiumCompare((existing) => {
        if (!existing || existing.pairKey !== ownerKey) {
          return existing;
        }
        const warnings = [...existing.warnings].filter(
          (warning) => !warning.startsWith("左腿溢价指数失败") && !warning.startsWith("右腿溢价指数失败")
        );
        let nextLeft = existing.left;
        let nextRight = existing.right;
        if (left.status === "fulfilled" && left.value && nextLeft) {
          nextLeft = mergePremiumCurrent(nextLeft, left.value);
        } else if (left.status === "rejected") {
          warnings.push(`左腿溢价指数失败：${left.reason instanceof Error ? left.reason.message : String(left.reason)}`);
        }
        if (right.status === "fulfilled" && right.value && nextRight) {
          nextRight = mergePremiumCurrent(nextRight, right.value);
        } else if (right.status === "rejected") {
          warnings.push(`右腿溢价指数失败：${right.reason instanceof Error ? right.reason.message : String(right.reason)}`);
        }
        return {
          pairKey: existing.pairKey,
          left: nextLeft,
          right: nextRight,
          warnings
        };
      });
    } catch (exc) {
      if (premiumRequestSeqRef.current === reqSeq) {
        setPremiumError(exc instanceof Error ? exc.message : String(exc));
      }
    } finally {
      if (premiumRequestSeqRef.current === reqSeq) {
        setPremiumLoading(false);
      }
    }
  }, [loadPremiumCompare]);

  const loadDayCompare = useCallback(async (
    pairResult: PairSpreadQueryResult,
    days = dayCompareDays,
    settings = dayCompareSettings
  ) => {
    const reqSeq = ++dayCompareRequestSeqRef.current;
    setDayCompareLoading(true);
    setDayCompareError("");
    try {
      const compareDays = clampDayCompareDays(days);
      const compareSettings = normalizeDayCompareSettings(settings);
      const plan = buildDayCompareWindowPlan(pairResult, compareSettings);
      const baseValues = pairFormFromResult(pairResult);
      const baseEnd = plan.baseEnd;
      const baseWindow = shiftedDayCompareWindow(plan, 0);
      const currentSeries: PairDayCompareSeries = {
        offsetDays: 0,
        label: `${plan.mode === "custom" ? "基准" : "今天"} ${baseEnd.utcOffset(8).format("MM-DD")}`,
        points: plan.useCurrentResult
          ? pairDisplayPoints(pairResult)
          : filterPairPointsByWindow(pairDisplayPoints(pairResult), baseWindow.start, baseWindow.end),
        warnings: pairResult.warnings,
        start_at: baseWindow.start.toISOString(),
        end_at: baseWindow.end.toISOString()
      };
      const offsets = Array.from(
        { length: plan.useCurrentResult ? compareDays - 1 : compareDays },
        (_, index) => plan.useCurrentResult ? index + 1 : index
      );
      const settled = await Promise.allSettled(
        offsets.map((offsetDays) => {
          const window = shiftedDayCompareWindow(plan, offsetDays);
          return queryPairSpread({
            leg1_exchange: baseValues.leg1_exchange,
            leg1_market_type: baseValues.leg1_market_type,
            leg1_dex: baseValues.leg1_dex || undefined,
            leg1_symbol: baseValues.leg1_symbol,
            leg2_exchange: baseValues.leg2_exchange,
            leg2_market_type: baseValues.leg2_market_type,
            leg2_dex: baseValues.leg2_dex || undefined,
            leg2_symbol: baseValues.leg2_symbol,
            leg2_multiplier: baseValues.leg2_multiplier,
            hours: plan.queryHours,
            interval_minutes: intervalMinutesParam(plan.intervalSeconds),
            interval_seconds: plan.intervalSeconds,
            end_at: window.end.toISOString(),
            include_current: false
          });
        })
      );
      if (dayCompareRequestSeqRef.current !== reqSeq) {
        return;
      }
      const warnings: string[] = [];
      const historicalSeries = settled.flatMap((item, index): PairDayCompareSeries[] => {
        const offsetDays = offsets[index];
        const window = shiftedDayCompareWindow(plan, offsetDays);
        const labelDate = window.end.utcOffset(8).format("MM-DD");
        const requestLabel = dayCompareRequestLabel(offsetDays, labelDate);
        if (item.status === "rejected") {
          warnings.push(`${requestLabel} 加载失败：${item.reason instanceof Error ? item.reason.message : String(item.reason)}`);
          return [];
        }
        if (item.value.warnings.length) {
          warnings.push(`${requestLabel}：${item.value.warnings.join("；")}`);
        }
        const points = filterPairPointsByWindow(item.value.points, window.start, window.end);
        return [
          {
            offsetDays,
            label: requestLabel,
            points,
            warnings: item.value.warnings,
            start_at: window.start.toISOString(),
            end_at: window.end.toISOString()
          }
        ];
      });
      setDayCompareSeries(plan.useCurrentResult ? [currentSeries, ...historicalSeries] : historicalSeries);
      setDayCompareError(warnings.join("；"));
    } catch (exc) {
      if (dayCompareRequestSeqRef.current === reqSeq) {
        setDayCompareSeries([]);
        setDayCompareError(exc instanceof Error ? exc.message : String(exc));
      }
    } finally {
      if (dayCompareRequestSeqRef.current === reqSeq) {
        setDayCompareLoading(false);
      }
    }
  }, [dayCompareDays, dayCompareSettings]);

  useEffect(() => {
    if (initialDayCompareLoadedRef.current || !initialDayCompareEnabled || !result || !showDayCompare) {
      return;
    }
    initialDayCompareLoadedRef.current = true;
    void loadDayCompare(result, dayCompareDays, dayCompareSettings);
  }, [dayCompareDays, dayCompareSettings, initialDayCompareEnabled, loadDayCompare, result, showDayCompare]);

  const runQuery = useCallback(async (override?: {
    hours?: number;
    intervalSeconds?: number;
    preserveInterval?: boolean;
    values?: PairSpreadFormValues;
    symbolMode?: PairSymbolMode;
    premiumMode?: "history" | "current";
    premiumEnabled?: boolean;
    dayCompareEnabled?: boolean;
    dayCompareDays?: number;
    dayCompareSettings?: DayCompareSettings;
  }) => {
    const querySeq = ++activeQuerySeqRef.current;
    setLoading(true);
    setError("");
    setDiagnostic(null);
    setDiagnosticError("");
    try {
      const querySymbolMode = override?.symbolMode ?? pairSymbolMode;
      let rawValues: LegacyPairSpreadFormValues;
      if (override?.values) {
        rawValues = override.values;
      } else {
        await form.validateFields();
        rawValues = form.getFieldsValue(true) as LegacyPairSpreadFormValues;
      }
      const values = await resolvePairHyperliquidDexes(normalizePairFormForSymbolMode(rawValues, querySymbolMode));
      if (activeQuerySeqRef.current !== querySeq) {
        return;
      }
      form.setFieldsValue(values);
      const queryHours = clampHours(override?.hours ?? hours);
      const requestedIntervalSeconds = clampIntervalSeconds(
        override?.intervalSeconds ?? intervalSeconds
      );
      const queryIntervalSeconds = override?.preserveInterval ? requestedIntervalSeconds : resolveHistoryIntervalSeconds(
        queryHours,
        requestedIntervalSeconds
      );
      const premiumBeforeAwait = showPremiumCompareRef.current;
      const queryShowPremiumCompare = override?.premiumEnabled ?? showPremiumCompare;
      const queryShowDayCompare = override?.dayCompareEnabled ?? showDayCompare;
      const queryDayCompareDays = clampDayCompareDays(override?.dayCompareDays ?? dayCompareDays);
      const queryDayCompareSettings = normalizeDayCompareSettings(override?.dayCompareSettings ?? dayCompareSettings);
      const preserveUrlIdentity = urlIdentityMatchesPair(values);
      const next = await queryPairSpread({
        leg1_exchange: values.leg1_exchange,
        leg1_market_type: values.leg1_market_type,
        leg1_dex: values.leg1_dex || undefined,
        leg1_symbol: values.leg1_symbol,
        leg2_exchange: values.leg2_exchange,
        leg2_market_type: values.leg2_market_type,
        leg2_dex: values.leg2_dex || undefined,
        leg2_symbol: values.leg2_symbol,
        leg2_multiplier: values.leg2_multiplier,
        interval_minutes: intervalMinutesParam(queryIntervalSeconds),
        interval_seconds: queryIntervalSeconds,
        hours: queryHours
      });
      if (activeQuerySeqRef.current !== querySeq) {
        return;
      }
      const resultValues = pairFormFromResult(next);
      const nextPairId = pairConfigId(resultValues);
      const pairChanged = Boolean(
        lastResultPairConfigIdRef.current && lastResultPairConfigIdRef.current !== nextPairId
      );
      lastResultPairConfigIdRef.current = nextPairId;
      if (pairChanged) {
        premiumRequestSeqRef.current += 1;
        fundingRecordRequestSeqRef.current += 1;
        dayCompareRequestSeqRef.current += 1;
        setPremiumLoading(false);
        setFundingRecordLoading(false);
        setDayCompareLoading(false);
        setPremiumCompare(null);
        setPremiumError("");
        setFundingRecordStatus(null);
        setFundingRecordOwnerKey("");
        setFundingRecordError("");
        setDayCompareSeries([]);
        setDayCompareError("");
      }
      setResult(next);
      form.setFieldsValue(resultValues);
      const actualIntervalSeconds = resultIntervalSeconds(next);
      setHours(next.hours);
      setIntervalSeconds(actualIntervalSeconds);
      setCustomInterval(intervalSelectValue(actualIntervalSeconds) === CUSTOM_INTERVAL_VALUE);
      storeLastPairSpreadState(
        resultValues,
        next.hours,
        actualIntervalSeconds,
        next,
        queryShowDayCompare,
        queryDayCompareDays,
        queryDayCompareSettings
      );
      loadedUrlQueryRef.current = pairQueryKey(resultValues, next.hours, actualIntervalSeconds);
      replacePairQueryInUrl(resultValues, next.hours, actualIntervalSeconds);
      replacePairIdentityMetadataInUrl(
        preserveUrlIdentity
          ? pairIdentityMetadataFromUrlOrResult(next)
          : pairIdentityMetadataFromResult(next)
      );
      // 主查询结果就绪后立即释放主 loading，附属溢价/日对比面板在后台并发加载。
      setLoading(false);
      const auxTasks: Promise<unknown>[] = [];
      const effectiveShowPremiumCompare =
        showPremiumCompareRef.current !== premiumBeforeAwait
          ? showPremiumCompareRef.current
          : queryShowPremiumCompare;
      if (effectiveShowPremiumCompare) {
        if (override?.premiumMode === "current" && premiumCompareRef.current && !pairChanged) {
          auxTasks.push(refreshPremiumCompareCurrent(next));
        } else {
          auxTasks.push(loadPremiumCompare(next));
        }
      } else {
        premiumRequestSeqRef.current += 1;
        setPremiumLoading(false);
      }
      if (queryShowDayCompare) {
        auxTasks.push(loadDayCompare(next, queryDayCompareDays, queryDayCompareSettings));
      } else {
        dayCompareRequestSeqRef.current += 1;
        setDayCompareLoading(false);
      }
      if (auxTasks.length > 0) {
        void Promise.all(auxTasks);
      }
    } catch (exc) {
      if (activeQuerySeqRef.current === querySeq) {
        setError(exc instanceof Error ? exc.message : String(exc));
      }
    } finally {
      if (activeQuerySeqRef.current === querySeq) {
        setLoading(false);
      }
    }
  }, [
    form,
    hours,
    intervalSeconds,
    loadPremiumCompare,
    loadDayCompare,
    pairSymbolMode,
    refreshPremiumCompareCurrent,
    resolvePairHyperliquidDexes,
    dayCompareDays,
    dayCompareSettings,
    showDayCompare,
    showPremiumCompare
  ]);

  const [rangeResetSeq, setRangeResetSeq] = useState(0);
  const handleQuickRangeHours = useCallback((nextHours: number, suggestedIntervalSeconds: number) => {
    const clamped = Math.min(MAX_CHART_HOURS, clampHours(nextHours));
    setHours(clamped);
    setRangeResetSeq((prev) => prev + 1);
    if (result) {
      const nextValues = pairFormFromResult(result);
      void runQuery({
        hours: clamped,
        intervalSeconds: suggestedIntervalSeconds,
        preserveInterval: false,
        values: nextValues,
        symbolMode: pairSymbolModeFromValues(nextValues)
      });
    } else {
      void runQuery({
        hours: clamped,
        intervalSeconds: suggestedIntervalSeconds,
        preserveInterval: false
      });
    }
  }, [result, runQuery]);

  const switchTemplateDex = useCallback((dexes: TemplateDexSelection) => {
    if (!result || loading) return;
    const values = pairFormFromResult(result);
    for (const leg of ["leg1", "leg2"] as const) {
      if (dexes[leg] === undefined || !isHyperliquidFuture(values[`${leg}_exchange`], values[`${leg}_market_type`])) continue;
      values[`${leg}_dex`] = dexes[leg] === "main" ? HYPERLIQUID_MAIN_DEX : dexes[leg]!;
      // A prefix in the old symbol would override the newly selected DEX during normalization.
      values[`${leg}_symbol`] = values[`${leg}_symbol`].split(":").pop()!;
    }
    const symbolMode = pairSymbolModeFromValues(values);
    form.setFieldsValue(values);
    setPairSymbolMode(symbolMode);
    void runQuery({ values, symbolMode });
  }, [form, loading, result, runQuery]);

  const runQueryRef = useRef(runQuery);
  useEffect(() => {
    runQueryRef.current = runQuery;
  }, [runQuery]);

  const swapPairLegs = useCallback(async () => {
    try {
      await form.validateFields();
    } catch {
      return;
    }
    const currentValues = normalizePairForm(form.getFieldsValue(true) as LegacyPairSpreadFormValues);
    const leftSymbol = currentValues.leg1_symbol;
    const rightSymbol = pairSymbolMode === "same" ? leftSymbol : currentValues.leg2_symbol;
    const swappedValues: PairSpreadFormValues = {
      leg1_exchange: currentValues.leg2_exchange,
      leg1_market_type: currentValues.leg2_market_type,
      leg1_dex: currentValues.leg2_dex,
      leg1_symbol: rightSymbol,
      leg2_exchange: currentValues.leg1_exchange,
      leg2_market_type: currentValues.leg1_market_type,
      leg2_dex: currentValues.leg1_dex,
      leg2_symbol: leftSymbol,
      leg2_multiplier: 1
    };
    form.setFieldsValue(swappedValues);
    replacePairQueryInUrl(swappedValues, hours, intervalSeconds);
    swapPairIdentityMetadataInUrl();
    await runQuery({ values: swappedValues });
  }, [form, hours, intervalSeconds, pairSymbolMode, runQuery]);

  useEffect(() => {
    setFundingSummaryRows(null);
    setFundingSummaryError("");
    setFundingSummaryRequestFailed(false);
    setFundingSummaryStart("");
    setFundingSummaryEnd("");
    setFundingSummaryDraftStart("");
    setFundingSummaryDraftEnd("");
  }, [fundingSummaryPairKey]);

  const applyFundingSummaryRange = useCallback(async () => {
    const nextStart = fundingSummaryDraftStart.trim();
    const nextEnd = fundingSummaryDraftEnd.trim();
    setFundingSummaryStart(nextStart);
    setFundingSummaryEnd(nextEnd);
    setFundingSummaryError("");
    setFundingSummaryRequestFailed(false);

    if (!nextStart && !nextEnd) {
      setFundingSummaryRows(null);
      return;
    }

    const customStart = parseBeijingDatetimeInput(nextStart);
    const customEnd = parseBeijingDatetimeInput(nextEnd);
    if ((nextStart && !customStart) || (nextEnd && !customEnd)) {
      setFundingSummaryRows([]);
      setFundingSummaryError("时间格式不正确，请重新选择开始或结束时间。");
      return;
    }
    if (!result) {
      setFundingSummaryRows([]);
      setFundingSummaryError("请先查询价差对，再统计指定时间段的资金费率。");
      return;
    }

    const defaultEnd = result.observed_at
      ? dayjs.utc(result.observed_at)
      : result.last_seen_at
        ? dayjs.utc(result.last_seen_at)
        : dayjs.utc();
    const queryEnd = customEnd ?? defaultEnd;
    const queryStart = customStart ?? queryEnd.subtract(result.hours, "hour");
    if (queryStart.valueOf() > queryEnd.valueOf()) {
      setFundingSummaryRows([]);
      setFundingSummaryError("开始时间不能晚于结束时间。");
      return;
    }

    const durationHours = Math.max(queryEnd.diff(queryStart, "second") / 3600, 1 / 60);
    setFundingSummaryLoading(true);
    try {
      const values = pairFormFromResult(result);
      const summaryResult = await queryPairSpreadFundingHistory({
        leg1_exchange: values.leg1_exchange,
        leg1_market_type: values.leg1_market_type,
        leg1_dex: values.leg1_dex || undefined,
        leg1_symbol: values.leg1_symbol,
        leg2_exchange: values.leg2_exchange,
        leg2_market_type: values.leg2_market_type,
        leg2_dex: values.leg2_dex || undefined,
        leg2_symbol: values.leg2_symbol,
        leg2_multiplier: values.leg2_multiplier,
        hours: Math.ceil(durationHours),
        start_at: queryStart.toISOString(),
        end_at: queryEnd.toISOString()
      });
      const summaryRows = buildFundingRateDiffRowsFromHistory(
        summaryResult.funding_history,
        summaryResult.leg1,
        summaryResult.leg2
      );
      setFundingSummaryRows(summaryRows);
      setFundingSummaryError(summaryResult.warnings.join("；"));
    } catch (exc) {
      setFundingSummaryRows([]);
      setFundingSummaryError(exc instanceof Error ? exc.message : String(exc));
      setFundingSummaryRequestFailed(true);
    } finally {
      setFundingSummaryLoading(false);
    }
  }, [fundingSummaryDraftEnd, fundingSummaryDraftStart, result]);

  const resultRef = useRef(result);
  resultRef.current = result;
  const fundingPairKey = useMemo(() => (result ? pairIdentityKey(result) : ""), [result]);

  useEffect(() => {
    fundingRecordRequestSeqRef.current += 1;
    setFundingRecordStatus(null);
    setFundingRecordOwnerKey("");
    setFundingRecordError("");
    if (!fundingPairKey || !resultRef.current) {
      return;
    }
    void loadFundingRecordStatus(resultRef.current);
  }, [fundingPairKey, loadFundingRecordStatus]);

  useEffect(() => {
    if (!showPremiumCompare || !result || initialPremiumCompareLoadedRef.current || premiumRequestSeqRef.current > 0) {
      return;
    }
    if (premiumCompare?.pairKey === fundingPairKey) {
      initialPremiumCompareLoadedRef.current = true;
      return;
    }
    initialPremiumCompareLoadedRef.current = true;
    void loadPremiumCompare(result);
  }, [showPremiumCompare, result, fundingPairKey, premiumCompare?.pairKey, loadPremiumCompare]);

  const handleTogglePremiumCompare = useCallback((checked: boolean) => {
    showPremiumCompareRef.current = checked;
    setShowPremiumCompare(checked);
    writePremiumCompareEnabled(checked);
    if (checked && result) {
      void loadPremiumCompare(result);
    } else if (!checked) {
      premiumRequestSeqRef.current += 1;
      setPremiumLoading(false);
    }
  }, [loadPremiumCompare, result]);

  useEffect(() => {
    if (!fundingPairKey || !fundingRecordStatus?.watched) {
      return undefined;
    }
    return startAdaptivePoll(() => {
      if (resultRef.current) {
        void loadFundingRecordStatus(resultRef.current);
      }
    }, {
      activeMs: 60_000,
      blurredMs: 180_000,
      focusCatchupMinAgeMs: 60_000,
      refreshOnVisible: true,
    });
  }, [fundingPairKey, fundingRecordStatus?.watched, loadFundingRecordStatus]);

  useEffect(() => {
    const syncLocationSearch = () => {
      const search = window.location.search;
      setLocationSearch(search);
      const parsed = decodeCompareConfigFromSearchParams(new URLSearchParams(search));
      if (parsed) {
        setPageView("compare");
        setCompareConfig(parsed);
        if (parsed.items.length > 0) {
          setCompareItems(parsed.items);
        }
      } else {
        setPageView("single");
      }
    };
    window.addEventListener("popstate", syncLocationSearch);
    window.addEventListener("taoli1:navigate", syncLocationSearch);
    return () => {
      window.removeEventListener("popstate", syncLocationSearch);
      window.removeEventListener("taoli1:navigate", syncLocationSearch);
    };
  }, []);

  const handleSyncCompareUrl = useCallback((cfg: CompareUrlConfig) => {
    setCompareConfig((prev) => {
      if (
        prev &&
        prev.hours === cfg.hours &&
        prev.intervalSeconds === cfg.intervalSeconds &&
        prev.layout === cfg.layout &&
        prev.scale === cfg.scale &&
        prev.showDiffAB === cfg.showDiffAB &&
        prev.items.length === cfg.items.length &&
        prev.items.every((it, idx) => it.id === cfg.items[idx]?.id && it.reversed === cfg.items[idx]?.reversed)
      ) {
        return prev;
      }
      return cfg;
    });
    if (typeof window === "undefined") return;
    const url = new URL(window.location.href);
    const curPage = url.searchParams.get("page");
    if (curPage && curPage !== "pair-monitor") return;
    if (url.searchParams.get("view") !== "compare") return;
    encodeCompareConfigToSearchParams(url.searchParams, cfg);
    const nextHref = `${url.pathname}${url.search}${url.hash}`;
    const curHref = `${window.location.pathname}${window.location.search}${window.location.hash}`;
    if (nextHref !== curHref) {
      window.history.replaceState({}, "", nextHref);
    }
  }, []);

  const handleSwitchPageView = useCallback((nextView: "single" | "compare") => {
    setPageView(nextView);
    if (typeof window === "undefined") return;
    const url = new URL(window.location.href);
    url.searchParams.set("page", "pair-monitor");
    if (nextView === "compare") {
      const cfg: CompareUrlConfig = {
        items: compareItems,
        hours: compareConfig?.hours ?? clampCompareHours(hours),
        intervalSeconds: compareConfig?.intervalSeconds ?? intervalSeconds,
        layout: compareConfig?.layout ?? "overlay",
        scale: compareConfig?.scale ?? "abs",
        showDiffAB: compareConfig?.showDiffAB ?? false,
      };
      encodeCompareConfigToSearchParams(url.searchParams, cfg);
    } else {
      url.searchParams.delete("view");
      url.searchParams.delete("c_items");
      url.searchParams.delete("c_layout");
      url.searchParams.delete("c_scale");
      url.searchParams.delete("c_diff");
    }
    window.history.replaceState({}, "", `${url.pathname}${url.search}${url.hash}`);
  }, [compareConfig, compareItems, hours, intervalSeconds]);

  const handleAddPresetToCompare = useCallback((preset: SavedPairSpreadPreset) => {
    const candidate = presetToCompareItem(preset, 0);
    if (!candidate) {
      message.warning("该预设暂不支持加入多对对比");
      return;
    }
    setCompareItems((prev) => {
      if (prev.some((it) => it.id === candidate.id)) {
        message.info("该交易对已在多对对比列表中");
        return prev;
      }
      if (prev.length >= MAX_COMPARE_ITEMS) {
        message.warning(`最多同时对比 ${MAX_COMPARE_ITEMS} 条交易对`);
        return prev;
      }
      const next = assignCompareColors([...prev, candidate]);
      message.success(`已加入多对对比（${next.length}/${MAX_COMPARE_ITEMS}）`);
      return next;
    });
  }, []);

  const handleOpenSingleFromCompare = useCallback((item: CompareItem) => {
    const left = item.reversed ? item.leg2 : item.leg1;
    const right = item.reversed ? item.leg1 : item.leg2;
    const nextMult = item.reversed && item.leg2_multiplier !== 1
      ? Number((1 / item.leg2_multiplier).toPrecision(8))
      : item.leg2_multiplier;
    const values: PairSpreadFormValues = normalizePairForm({
      leg1_exchange: left.exchange,
      leg1_market_type: left.market_type,
      leg1_dex: left.dex ?? "",
      leg1_symbol: left.symbol,
      leg2_exchange: right.exchange,
      leg2_market_type: right.market_type,
      leg2_dex: right.dex ?? "",
      leg2_symbol: right.symbol,
      leg2_multiplier: nextMult,
    });
    const nextHours = clampHours(compareConfig?.hours ?? hours);
    const nextInterval = clampIntervalSeconds(compareConfig?.intervalSeconds ?? intervalSeconds);
    setPageView("single");
    if (typeof window !== "undefined") {
      const url = new URL(window.location.href);
      url.searchParams.delete("view");
      url.searchParams.delete("c_items");
      url.searchParams.delete("c_layout");
      url.searchParams.delete("c_scale");
      url.searchParams.delete("c_diff");
      window.history.replaceState({}, "", `${url.pathname}${url.search}${url.hash}`);
    }
    form.setFieldsValue(values);
    setPairSymbolMode(pairSymbolModeFromValues(values));
    setHours(nextHours);
    setIntervalSeconds(nextInterval);
    setCustomInterval(intervalSelectValue(nextInterval) === CUSTOM_INTERVAL_VALUE);
    void runQueryRef.current({
      values,
      symbolMode: pairSymbolModeFromValues(values),
      hours: nextHours,
      intervalSeconds: nextInterval,
    });
  }, [compareConfig, form, hours, intervalSeconds]);

  useEffect(() => {
    if (new URLSearchParams(window.location.search).get("view") === "compare") {
      return;
    }
    const urlQuery = pairQueryFromUrl();
    const currentPage = new URLSearchParams(window.location.search).get("page");
    const cachedQuery =
      !urlQuery && (!currentPage || currentPage === "pair-monitor")
        ? pendingCachedQueryRef.current
        : null;
    const incoming = urlQuery ?? cachedQuery;
    if (!incoming) {
      return;
    }
    pendingCachedQueryRef.current = null;
    const key = pairQueryKey(incoming.values, incoming.hours, incoming.intervalSeconds);
    if (loadedUrlQueryRef.current === key) {
      return;
    }
    const nextSymbolMode = pairSymbolModeFromValues(incoming.values);
    const nextShowPremiumCompare = readPremiumCompareEnabled(readVersion());
    const nextShowDayCompare = cachedQuery?.showDayCompare ?? false;
    const nextDayCompareDays = cachedQuery?.dayCompareDays ?? DEFAULT_DAY_COMPARE_DAYS;
    const nextDayCompareSettings = cachedQuery?.dayCompareSettings ?? DEFAULT_DAY_COMPARE_SETTINGS;
    loadedUrlQueryRef.current = key;
    form.setFieldsValue(incoming.values);
    setHours(incoming.hours);
    setIntervalSeconds(incoming.intervalSeconds);
    setCustomInterval(intervalSelectValue(incoming.intervalSeconds) === CUSTOM_INTERVAL_VALUE);
    setPairSymbolMode(nextSymbolMode);
    setAutoRefresh(false);
    showPremiumCompareRef.current = nextShowPremiumCompare;
    setShowPremiumCompare(nextShowPremiumCompare);
    setShowDayCompare(nextShowDayCompare);
    setDayCompareDays(nextDayCompareDays);
    setDayCompareMode(nextDayCompareSettings.mode);
    setDayCompareStartTime(nextDayCompareSettings.startTime);
    setDayCompareEndTime(nextDayCompareSettings.endTime);
    setDayCompareSeries([]);
    setDayCompareError("");
    void runQueryRef.current({
      values: incoming.values,
      symbolMode: nextSymbolMode,
      hours: incoming.hours,
      intervalSeconds: incoming.intervalSeconds,
      premiumEnabled: nextShowPremiumCompare,
      dayCompareEnabled: nextShowDayCompare,
      dayCompareDays: nextDayCompareDays,
      dayCompareSettings: nextDayCompareSettings
    });
  }, [form, locationSearch]);

  useEffect(() => {
    if (!autoRefresh || !result || pageView === "compare") {
      return undefined;
    }
    const activeMs = clampIntervalSeconds(resultIntervalSeconds(result)) * 1000;
    return startAdaptivePoll(() => {
      if (!loading && !auxBusyRef.current) {
        void runQuery({ premiumMode: "current" });
      }
    }, {
      activeMs,
      blurredMs: Math.min(180_000, activeMs * 4),
      focusCatchupMinAgeMs: activeMs,
      refreshOnVisible: true,
    });
  }, [autoRefresh, loading, result, runQuery]);

  const rerun = () => {
    if (!result) {
      void runQuery();
      return;
    }
    const resultValues = pairFormFromResult(result);
    const nextSymbolMode = pairSymbolModeFromValues(resultValues);
    form.setFieldsValue(resultValues);
    setPairSymbolMode(nextSymbolMode);
    setHours(result.hours);
    setIntervalSeconds(resultIntervalSeconds(result));
    setCustomInterval(intervalSelectValue(resultIntervalSeconds(result)) === CUSTOM_INTERVAL_VALUE);
    void runQuery({
      values: resultValues,
      symbolMode: nextSymbolMode,
      hours: result.hours,
      intervalSeconds: resultIntervalSeconds(result)
    });
  };

  const saveCurrentPreset = async () => {
    try {
      await form.validateFields();
      const values = await resolvePairHyperliquidDexes(
        normalizePairFormForSymbolMode(
          form.getFieldsValue(true) as LegacyPairSpreadFormValues,
          pairSymbolMode
        )
      );
      const matchingResult = result?.current && pairConfigId(pairFormFromResult(result)) === pairConfigId(values);
      const matchingUrlIdentity = urlIdentityMatchesPair(values);
      let identity: Partial<PairSpreadIdentityMetadata> = {};
      if (matchingResult) {
        identity = matchingUrlIdentity ? pairIdentityMetadataFromUrlOrResult(result) : pairIdentityMetadataFromResult(result);
      } else if (matchingUrlIdentity) {
        identity = pairIdentityMetadataFromUrl();
      }
      const preset: SavedPairSpreadPreset = {
        ...values,
        ...identity,
        id: pairConfigId(values),
        hours: clampHours(hours),
        intervalSeconds: clampIntervalSeconds(intervalSeconds),
        showDayCompare,
        dayCompareDays: clampDayCompareDays(dayCompareDays),
        dayCompareMode: dayCompareSettings.mode,
        dayCompareStartTime: dayCompareSettings.startTime,
        dayCompareEndTime: dayCompareSettings.endTime,
        savedAt: new Date().toISOString()
      };
      presetMutationVersionRef.current += 1;
      await runPresetWrite(async () => {
        const savedPreset = normalizeSavedPreset(await upsertPairSpreadPreset(preset));
        setSavedPresets((currentPresets) => {
          const next = [
            savedPreset,
            ...currentPresets.filter((item) => item.id !== savedPreset.id)
          ].slice(0, MAX_SAVED_PAIR_PRESETS);
          storeSavedPairPresets(next);
          return next;
        });
        form.setFieldsValue(values);
        setError("");
      }, "保存标的对失败：");
    } catch (exc) {
      const detail = exc instanceof Error ? exc.message : String(exc);
      setPresetSyncError(`保存标的对失败：${detail}`);
    }
  };

  const addCurrentPairToWatch = async () => {
    if (!result) {
      setPresetSyncError("请先查询交易对，再加入关注浮窗。");
      return;
    }
    setWatchSaving(true);
    try {
      const values = pairFormFromResult(result);
      const identity = pairIdentityMetadataFromUrlOrResult(result);
      const preset: SavedPairSpreadPreset = {
        ...values,
        ...identity,
        id: pairConfigId(values),
        hours: result.hours,
        intervalSeconds: resultIntervalSeconds(result),
        showDayCompare,
        dayCompareDays: clampDayCompareDays(dayCompareDays),
        dayCompareMode: dayCompareSettings.mode,
        dayCompareStartTime: dayCompareSettings.startTime,
        dayCompareEndTime: dayCompareSettings.endTime,
        savedAt: new Date().toISOString()
      };
      presetMutationVersionRef.current += 1;
      await runPresetWrite(async () => {
        const savedPreset = normalizeSavedPreset(await upsertPairSpreadPreset(preset));
        await addFloatingWatchPair(savedPreset.id);
        setSavedPresets((currentPresets) => {
          const next = [
            savedPreset,
            ...currentPresets.filter((item) => item.id !== savedPreset.id)
          ].slice(0, MAX_SAVED_PAIR_PRESETS);
          storeSavedPairPresets(next);
          return next;
        });
      }, "加入关注浮窗失败：");
    } catch (exc) {
      const detail = exc instanceof Error ? exc.message : String(exc);
      setPresetSyncError(`加入关注浮窗失败：${detail}`);
    } finally {
      setWatchSaving(false);
    }
  };

  const removeSavedPreset = async (id: string) => {
    presetMutationVersionRef.current += 1;
    await runPresetWrite(async () => {
      await deletePairSpreadPreset(id);
      setSavedPresets((currentPresets) => {
        const next = currentPresets.filter((preset) => preset.id !== id);
        storeSavedPairPresets(next);
        return next;
      });
    }, "删除标的对失败：");
  };

  const applySavedPreset = (preset: SavedPairSpreadPreset) => {
    const values = normalizePairForm(preset);
    const nextSymbolMode = pairSymbolModeFromValues(values);
    const nextHours = clampHours(preset.hours);
    const nextIntervalSeconds = clampIntervalSeconds(preset.intervalSeconds);
    const nextShowDayCompare = Boolean(preset.showDayCompare);
    const nextDayCompareDays = clampDayCompareDays(preset.dayCompareDays);
    const nextDayCompareSettings = normalizeDayCompareSettings({
      mode: preset.dayCompareMode,
      startTime: preset.dayCompareStartTime,
      endTime: preset.dayCompareEndTime
    });
    form.setFieldsValue(values);
    replacePairIdentityMetadataInUrl(preset);
    setHours(nextHours);
    setIntervalSeconds(nextIntervalSeconds);
    setCustomInterval(intervalSelectValue(nextIntervalSeconds) === CUSTOM_INTERVAL_VALUE);
    setPairSymbolMode(nextSymbolMode);
    setAutoRefresh(false);
    setShowDayCompare(nextShowDayCompare);
    setDayCompareDays(nextDayCompareDays);
    setDayCompareMode(nextDayCompareSettings.mode);
    setDayCompareStartTime(nextDayCompareSettings.startTime);
    setDayCompareEndTime(nextDayCompareSettings.endTime);
    setDayCompareSeries([]);
    setDayCompareError("");
    setError("");
    void runQuery({
      values,
      symbolMode: nextSymbolMode,
      hours: nextHours,
      intervalSeconds: nextIntervalSeconds,
      dayCompareEnabled: nextShowDayCompare,
      dayCompareDays: nextDayCompareDays,
      dayCompareSettings: nextDayCompareSettings
    });
  };

  const current = result?.current;
  const ratioMode = pairUsesRatio(result);
  const ratioPoints = pairDisplayPoints(result);
  const latestRatioPoint = ratioPoints[ratioPoints.length - 1];
  const openSpreadPct = current?.open_spread_pct ?? null;
  const closeSpreadPct = current?.close_spread_pct ?? null;
  const hasMidpointSpread = Boolean(
    current &&
    typeof current.leg1.mid_price === "number" &&
    typeof current.leg2.mid_price === "number"
  );
  const midpointSpreadPct = hasMidpointSpread
    ? current?.spread_pct ?? null
    : result?.spread_pct.current ?? null;
  const midpointSpreadAbs = hasMidpointSpread
    ? current?.spread_abs ?? null
    : result?.spread_abs.current ?? null;
  const spreadPct = openSpreadPct ?? midpointSpreadPct;
  const spreadTone = typeof spreadPct === "number" ? (spreadPct < 0 ? "negative" : "positive") : "neutral";
  const closeSpreadTone = typeof closeSpreadPct === "number"
    ? (closeSpreadPct < 0 ? "negative" : "positive")
    : "neutral";
  const midpointSpreadTone = typeof midpointSpreadPct === "number"
    ? (midpointSpreadPct < 0 ? "negative" : "positive")
    : "neutral";
  const markSpreadTone = typeof current?.mark_spread_pct === "number"
    ? (current.mark_spread_pct < 0 ? "negative" : "positive")
    : "neutral";
  const ratio =
    current && result && current.leg1.price > 0
      ? (current.leg2.price * result.leg2_multiplier) / current.leg1.price
      : null;
  const leftPremiumLeg = supportsPremiumIndexLeg(result?.leg1) ? result.leg1 : null;
  const rightPremiumLeg = supportsPremiumIndexLeg(result?.leg2) ? result.leg2 : null;
  const premiumLinkHours = result?.hours ?? hours;
  const premiumLinkIntervalSeconds = result ? resultIntervalSeconds(result) : intervalSeconds;
  const fundingRecordSupported = supportsFundingRecord(result);
  const fundingRecordWatched = Boolean(fundingRecordStatus?.watched);
  const fundingRecordSampleCount = fundingRecordStatus?.item?.sample_count ?? minuteFundingDiffRows.length;
  const dayCompareRangeTag =
    dayCompareSettings.mode === "custom" && dayCompareSettings.startTime && dayCompareSettings.endTime
      ? `${dayCompareSettings.startTime}-${dayCompareSettings.endTime}`
      : "";
  const dayCompareChartConfig = useMemo(() => {
    const fallbackHours = result?.hours ?? hours;
    const fallbackIntervalSeconds = result
      ? historicalCompareIntervalSeconds(resultIntervalSeconds(result))
      : historicalCompareIntervalSeconds(intervalSeconds);
    if (!result || dayCompareSettings.mode !== "custom" || !dayCompareSettings.startTime || !dayCompareSettings.endTime) {
      return {
        hours: fallbackHours,
        intervalSeconds: fallbackIntervalSeconds,
        rangeLabel: dayCompareRangeTag
      };
    }
    try {
      const plan = buildDayCompareWindowPlan(result, dayCompareSettings);
      return {
        hours: plan.durationHours,
        intervalSeconds: plan.intervalSeconds,
        rangeLabel: plan.rangeLabel
      };
    } catch {
      return {
        hours: fallbackHours,
        intervalSeconds: fallbackIntervalSeconds,
        rangeLabel: dayCompareRangeTag
      };
    }
  }, [dayCompareRangeTag, dayCompareSettings, hours, intervalSeconds, result]);
  const sameSymbolMode = pairSymbolMode === "same";
  const leg1UsesDex = isHyperliquidFuture(watchedLeg1Exchange, watchedLeg1MarketType);
  const leg2UsesDex = isHyperliquidFuture(watchedLeg2Exchange, watchedLeg2MarketType);
  const queryBarClassName = [
    "pair-query-bar",
    sameSymbolMode ? "pair-query-bar-same-symbol" : "pair-query-bar-custom-symbol",
    customInterval ? "pair-query-bar-custom-interval" : ""
  ].filter(Boolean).join(" ");

  return (
    <div className="page pair-monitor-page pair-terminal-page">
      <div className="pair-compare-mode-switch-bar">
        <Space size={8} wrap>
          <Segmented<"single" | "compare">
            size="small"
            aria-label="价差查询视图"
            value={pageView}
            onChange={(val) => handleSwitchPageView(val)}
            options={[
              { label: "单对详查", value: "single" },
              {
                label: compareItems.length > 0 ? `多对对比 (${compareItems.length})` : "多对对比",
                value: "compare",
              },
            ]}
          />
          {pageView === "compare" ? (
            <Typography.Text type="secondary" style={{ fontSize: 12 }}>
              支持 2–6 条同屏对比 · 叠加 / 分格联动 / 独立 A−B 副图 · 最高 90d
            </Typography.Text>
          ) : null}
        </Space>
      </div>
      {pageView === "compare" ? (
        <Suspense fallback={<div style={{ padding: 36, textAlign: "center" }}><Spin /></div>}>
          <PairComparePanel
            items={compareItems}
            onItemsChange={setCompareItems}
            savedPresets={savedPresets}
            hyperliquidMarkets={hyperliquidMarkets}
            initialHours={compareConfig?.hours ?? 24}
            initialIntervalSeconds={compareConfig?.intervalSeconds}
            initialLayout={compareConfig?.layout ?? "overlay"}
            initialScale={compareConfig?.scale ?? "abs"}
            initialShowDiffAB={compareConfig?.showDiffAB ?? false}
            onSyncUrlConfig={handleSyncCompareUrl}
            onOpenSinglePair={handleOpenSingleFromCompare}
          />
        </Suspense>
      ) : (
      <>
      {error ? <Alert type="error" message={error} showIcon /> : null}
      {presetSyncError ? <Alert
        type="warning"
        message={presetSyncError}
        showIcon
        action={pendingPresetWriteRef.current ? <Button size="small" onClick={redirectToLogin}>重新登录</Button> : null}
      /> : null}
      <PairWarningSummary warnings={[
        showPremiumCompare ? premiumError : "",
        showDayCompare ? dayCompareError : "",
        fundingRecordError,
        ...(result?.warnings ?? [])
      ]} />

      <section className="pair-query-panel">
        <Form
          form={form}
          initialValues={initialFormValues}
          disabled={loading}
          onValuesChange={(changedValues: Partial<PairSpreadFormValues>) => {
            if ("leg1_exchange" in changedValues || "leg1_market_type" in changedValues || "leg1_symbol" in changedValues) {
              form.setFieldValue("leg1_dex", "");
            }
            if ("leg2_exchange" in changedValues || "leg2_market_type" in changedValues || "leg2_symbol" in changedValues ||
              (pairSymbolMode === "same" && "leg1_symbol" in changedValues)) {
              form.setFieldValue("leg2_dex", "");
            }
          }}
        >
          <div className="pair-query-mode">
            <Segmented<PairSymbolMode>
              aria-label="标的模式"
              options={[{ label: "同标的", value: "same" }, { label: "自定义", value: "custom" }]}
              value={pairSymbolMode}
              onChange={(value) => setPairSymbolMode(value)}
            />
          </div>
          <div className={queryBarClassName}>
            {sameSymbolMode ? (
              <>
                <fieldset className="pair-query-leg-group">
                  <legend>左腿</legend>
                  <div className="pair-query-venue">
                    <div className="pair-query-field pair-query-primary-symbol">
                      <Typography.Text className="pair-query-field-label">标的</Typography.Text>
                      <Form.Item name="leg1_symbol" rules={[{ required: true, message: "请输入标的" }]} className="pair-query-contract">
                        <Input
                          aria-label="标的"
                          placeholder="SKHY"
                          list={leg1UsesDex ? "pair-hyperliquid-assets-leg1" : undefined}
                        />
                      </Form.Item>
                    </div>

                    <Typography.Text className="pair-query-venue-label">左交易所</Typography.Text>
                    <Form.Item name="leg1_exchange" rules={[{ required: true }]} className="pair-query-item">
                      <Select options={exchangeOptions} showSearch />
                    </Form.Item>
                    <Form.Item name="leg1_market_type" rules={[{ required: true }]} className="pair-query-market-type">
                      <Select options={marketTypeOptionsForExchange(watchedLeg1Exchange)} />
                    </Form.Item>
                    {leg1UsesDex ? (
                      <Form.Item name="leg1_dex" className="pair-query-dex">
                        <Select options={hyperliquidDexOptions} showSearch placeholder="选择 DEX" />
                      </Form.Item>
                    ) : null}
                  </div>
                </fieldset>
                <Button
                  className="pair-query-swap"
                  size="small"
                  icon={<SwapOutlined />}
                  aria-label="交换左右标的"
                  title={
                    sameSymbolMode
                      ? "交换左右交易所并立即查询"
                      : "交换左右标的并立即查询；自定义标的模式下右侧倍率重置为 1"
                  }
                  disabled={loading}
                  onClick={() => void swapPairLegs()}
                />
                <fieldset className="pair-query-leg-group">
                  <legend>右腿</legend>
                  <div className="pair-query-venue">
                    <Typography.Text className="pair-query-venue-label">右交易所</Typography.Text>
                    <Form.Item name="leg2_exchange" rules={[{ required: true }]} className="pair-query-item">
                      <Select options={exchangeOptions} showSearch />
                    </Form.Item>
                    <Form.Item name="leg2_market_type" rules={[{ required: true }]} className="pair-query-market-type">
                      <Select options={marketTypeOptionsForExchange(watchedLeg2Exchange)} />
                    </Form.Item>
                    {leg2UsesDex ? (
                      <Form.Item name="leg2_dex" className="pair-query-dex">
                        <Select options={hyperliquidDexOptions} showSearch placeholder="选择 DEX" />
                      </Form.Item>
                    ) : null}
                  </div>
                </fieldset>
              </>
            ) : (
              <>
                <fieldset className="pair-query-leg-group pair-query-leg-group-left">
                  <legend>左腿</legend>
                  <div className={`pair-query-leg-fields${leg1UsesDex ? " pair-query-leg-fields-with-dex" : ""}`}>
                    <div className="pair-query-field">
                      <Typography.Text className="pair-query-field-label">交易所</Typography.Text>
                      <Form.Item name="leg1_exchange" rules={[{ required: true }]} className="pair-query-item">
                        <Select aria-label="左侧交易所" options={exchangeOptions} showSearch />
                      </Form.Item>
                    </div>
                    <div className="pair-query-field">
                      <Typography.Text className="pair-query-field-label">市场</Typography.Text>
                      <Form.Item name="leg1_market_type" rules={[{ required: true }]} className="pair-query-market-type">
                        <Select aria-label="左侧市场" options={marketTypeOptionsForExchange(watchedLeg1Exchange)} />
                      </Form.Item>
                    </div>
                    {leg1UsesDex ? (
                      <div className="pair-query-field">
                        <Typography.Text className="pair-query-field-label">DEX</Typography.Text>
                        <Form.Item name="leg1_dex" className="pair-query-dex">
                          <Select aria-label="左侧 DEX" options={hyperliquidDexOptions} showSearch placeholder="选择 DEX" />
                        </Form.Item>
                      </div>
                    ) : null}
                    <div className="pair-query-field pair-query-field-symbol">
                      <Typography.Text className="pair-query-field-label">标的</Typography.Text>
                      <Form.Item name="leg1_symbol" rules={[{ required: true, message: "请输入左标的" }]} className="pair-query-contract">
                        <Input
                          aria-label="左侧标的"
                          placeholder="SKHY"
                          list={leg1UsesDex ? "pair-hyperliquid-assets-leg1" : undefined}
                        />
                      </Form.Item>
                    </div>
                  </div>
                </fieldset>
                <Button
                  className="pair-query-swap"
                  size="small"
                  icon={<SwapOutlined />}
                  aria-label="交换左右标的"
                  title={
                    sameSymbolMode
                      ? "交换左右交易所并立即查询"
                      : "交换左右标的并立即查询；自定义标的模式下右侧倍率重置为 1"
                  }
                  disabled={loading}
                  onClick={() => void swapPairLegs()}
                />
                <fieldset className="pair-query-leg-group pair-query-leg-group-right">
                  <legend>右腿</legend>
                  <div className={`pair-query-leg-fields pair-query-leg-fields-right${leg2UsesDex ? " pair-query-leg-fields-with-dex" : ""}`}>
                    <div className="pair-query-field">
                      <Typography.Text className="pair-query-field-label">交易所</Typography.Text>
                      <Form.Item name="leg2_exchange" rules={[{ required: true }]} className="pair-query-item">
                        <Select aria-label="右侧交易所" options={exchangeOptions} showSearch />
                      </Form.Item>
                    </div>
                    <div className="pair-query-field">
                      <Typography.Text className="pair-query-field-label">市场</Typography.Text>
                      <Form.Item name="leg2_market_type" rules={[{ required: true }]} className="pair-query-market-type">
                        <Select aria-label="右侧市场" options={marketTypeOptionsForExchange(watchedLeg2Exchange)} />
                      </Form.Item>
                    </div>
                    {leg2UsesDex ? (
                      <div className="pair-query-field">
                        <Typography.Text className="pair-query-field-label">DEX</Typography.Text>
                        <Form.Item name="leg2_dex" className="pair-query-dex">
                          <Select aria-label="右侧 DEX" options={hyperliquidDexOptions} showSearch placeholder="选择 DEX" />
                        </Form.Item>
                      </div>
                    ) : null}
                    <div className="pair-query-field pair-query-field-symbol">
                      <Typography.Text className="pair-query-field-label">标的</Typography.Text>
                      <Form.Item name="leg2_symbol" rules={[{ required: true, message: "请输入右标的" }]} className="pair-query-contract">
                        <Input
                          aria-label="右侧标的"
                          placeholder="SKHYNIX"
                          list={leg2UsesDex ? "pair-hyperliquid-assets-leg2" : undefined}
                        />
                      </Form.Item>
                    </div>
                    <div className="pair-query-field pair-query-field-multiplier">
                      <Typography.Text className="pair-query-field-label">倍率</Typography.Text>
                      <Form.Item
                        name="leg2_multiplier"
                        rules={[{ required: true, type: "number", min: 0.000001, message: "倍率必须大于0" }]}
                        className="pair-query-multiplier"
                      >
                        <InputNumber aria-label="右侧倍率" min={0.000001} step={1} />
                      </Form.Item>
                    </div>
                  </div>
                </fieldset>
              </>
            )}
            <datalist id="pair-hyperliquid-assets-leg1">
              {leg1HyperliquidAssets.map((asset) => <option key={asset} value={asset} />)}
            </datalist>
            <datalist id="pair-hyperliquid-assets-leg2">
              {leg2HyperliquidAssets.map((asset) => <option key={asset} value={asset} />)}
            </datalist>
            <fieldset className="pair-query-range-group">
              <legend>查询范围</legend>
              <div className="pair-query-range-fields">
                <div className="pair-query-field">
                  <Typography.Text className="pair-query-field-label">小时</Typography.Text>
                  <InputNumber
                    aria-label="查询小时"
                    className="pair-query-hours"
                    min={1}
                    precision={0}
                    step={1}
                    value={hours}
                    onChange={(value) => setHours(clampHours(value))}
                  />
                </div>
                <div className="pair-query-field">
                  <Typography.Text className="pair-query-field-label">采样</Typography.Text>
                  <Select
                    aria-label="采样间隔"
                    className="pair-query-select"
                    value={customInterval ? CUSTOM_INTERVAL_VALUE : intervalSelectValue(intervalSeconds)}
                    options={[
                      ...intervalOptions,
                      { label: "自定义", value: CUSTOM_INTERVAL_VALUE }
                    ]}
                    onChange={(value) => {
                      if (value === CUSTOM_INTERVAL_VALUE) {
                        setCustomInterval(true);
                      } else {
                        setCustomInterval(false);
                        setIntervalSeconds(value);
                      }
                    }}
                  />
                </div>
                {customInterval ? (
                  <div className="pair-query-field">
                    <Typography.Text className="pair-query-field-label">自定义秒</Typography.Text>
                    <InputNumber
                      aria-label="自定义秒"
                      className="pair-query-custom-interval"
                      min={5}
                      max={86_400}
                      precision={0}
                      step={1}
                      value={intervalSeconds}
                      onChange={(value) => setIntervalSeconds(clampIntervalSeconds(value))}
                    />
                  </div>
                ) : null}
                <div className="pair-query-field pair-query-refresh-field">
                  <Typography.Text className="pair-query-field-label">刷新</Typography.Text>
                  <Form.Item className="pair-query-refresh">
                    <Switch
                      aria-label="自动刷新"
                      checked={autoRefresh}
                      checkedChildren="自动"
                      unCheckedChildren="手动"
                      onChange={setAutoRefresh}
                    />
                  </Form.Item>
                </div>
              </div>
            </fieldset>
          </div>
          <div className="pair-query-actions">
            <Button type="primary" icon={<SearchOutlined />} loading={loading} onClick={() => void runQuery()}>
              查询
            </Button>
            <Button icon={<SaveOutlined />} disabled={loading} onClick={() => void saveCurrentPreset()}>
              保存
            </Button>
            <Button
              icon={<PushpinOutlined />}
              loading={watchSaving}
              disabled={!result || loading}
              onClick={() => void addCurrentPairToWatch()}
            >
              加入浮窗
            </Button>
          </div>
        </Form>
        {savedPresetGroups.length ? (
          <div className="pair-saved-presets">
            <div className="pair-saved-header">
              <Typography.Text className="pair-saved-title">已保存</Typography.Text>
              <Input
                className="pair-saved-search"
                allowClear
                size="small"
                placeholder="搜标的/交易所"
                aria-label="搜标的/交易所"
                value={savedPresetSearch}
                onChange={(event) => setSavedPresetSearch(event.target.value)}
              />
            </div>
            <div className="pair-saved-group-list">
              {visibleSavedPresetGroups.map((group) => (
                <div
                  key={group.key}
                  className="pair-saved-group"
                >
                  <div className="pair-saved-group-head">
                    <Typography.Text className="pair-saved-group-symbol">{group.title}</Typography.Text>
                    <span className="pair-saved-group-count">{group.presets.length}</span>
                  </div>
                  <div className="pair-saved-group-items">
                    {group.presets.map((preset) => (
                      <Tag
                        key={preset.id}
                        closable
                        className={`pair-saved-tag ${isSameSymbolPreset(preset) ? "pair-saved-tag-same" : "pair-saved-tag-custom"}${pairConfigId(preset) === currentPairConfigId ? " pair-saved-tag-active" : ""}`}
                        onClick={() => applySavedPreset(preset)}
                        onClose={(event) => {
                          event.preventDefault();
                          event.stopPropagation();
                          void removeSavedPreset(preset.id);
                        }}
                      >
                        <SavedPairPresetContent preset={preset} />
                        <button
                          type="button"
                          className="pair-saved-compare-btn"
                          title="加入多对对比"
                          aria-label={`将 ${preset.leg1_symbol} ${preset.leg1_exchange}/${preset.leg2_exchange} 加入多对对比`}
                          onClick={(event) => {
                            event.preventDefault();
                            event.stopPropagation();
                            handleAddPresetToCompare(preset);
                          }}
                        >
                          +对比
                        </button>
                      </Tag>
                    ))}
                  </div>
                </div>
              ))}
              {!visibleSavedPresetGroups.length ? <Typography.Text type="secondary">无匹配</Typography.Text> : null}
            </div>
            {!normalizedSavedPresetSearch && savedPresetGroups.length > 4 ? (
              <Button
                className="pair-saved-toggle"
                type="link"
                size="small"
                aria-expanded={savedPresetsExpanded}
                onClick={() => {
                  const expanded = !savedPresetsExpanded;
                  setSavedPresetsExpanded(expanded);
                  try {
                    localStorage.setItem("pair-saved-expanded", String(expanded));
                  } catch {
                    // Expansion still works when local storage is unavailable.
                  }
                }}
              >
                {savedPresetsExpanded ? "收起" : `展开全部（共 ${savedPresetGroups.length} 组）`}
              </Button>
            ) : null}
          </div>
        ) : null}
      </section>

      <section className="pair-focus-block">
        <section className="pair-focus-metrics">
          <MetricCard
            label={leftLegLabel(result)}
            value={price(current?.leg1.price)}
            sub={current ? <>
              {priceFieldLabels[current.leg1.price_field]}{" "}
              <QuoteAgeTag ageMs={current.leg1.age_ms} sourceAgeMs={current.leg1.source_age_ms} timeSource={current.leg1.time_source} />
            </> : "-"}
            highlight={
              current ? (
                <VolumeMetric
                  value={current.leg1.volume_24h_usdt}
                  comparisonValue={current.leg2.volume_24h_usdt}
                />
              ) : null
            }
            action={
              leftPremiumLeg ? (
                <Button
                  size="small"
                  type="link"
                  icon={<LineChartOutlined />}
                  onClick={() =>
                    openPremiumIndexFromLeg(leftPremiumLeg, premiumLinkHours, premiumLinkIntervalSeconds, result)
                  }
                >
                  查看溢价指数
                </Button>
              ) : null
            }
          />

          <PairSummaryCards result={result} hours={hours} ratioMode={ratioMode}
            spreadTone={spreadTone} closeSpreadTone={closeSpreadTone} price={price}
            signedPct={signedPct} exchangeLabels={exchangeLabels} />
          <MetricCard
            label={rightLegLabel(result)}
            value={price(current?.leg2.price)}
            sub={current ? <>
              {priceFieldLabels[current.leg2.price_field]}{" "}
              <QuoteAgeTag ageMs={current.leg2.age_ms} sourceAgeMs={current.leg2.source_age_ms} timeSource={current.leg2.time_source} />
            </> : "-"}
            highlight={
              current ? (
                <VolumeMetric
                  value={current.leg2.volume_24h_usdt}
                  comparisonValue={current.leg1.volume_24h_usdt}
                />
              ) : null
            }
            action={
              rightPremiumLeg ? (
                <Button
                  size="small"
                  type="link"
                  icon={<LineChartOutlined />}
                  onClick={() =>
                    openPremiumIndexFromLeg(rightPremiumLeg, premiumLinkHours, premiumLinkIntervalSeconds, result)
                  }
                >
                  查看溢价指数
                </Button>
              ) : null
            }
          />
        </section>
        {result ? <PairTemplateCard key={JSON.stringify([result.leg1, result.leg2, result.leg2_multiplier])} result={result}
          onLinesChange={setTemplateLines} onSwitchDex={switchTemplateDex} switchDexDisabled={loading} /> : null}
        <div className="pair-spread-context">
          <span>周期 {intervalLabel(result ? resultIntervalSeconds(result) : intervalSeconds)}</span>
          <span>{result ? `${dataRangeLabel(result, hours)} · ${fullTime(result.observed_at)}` : durationLabel(hours)}</span>
          {(() => {
            const shortfall = historyShortfallHint(result);
            return shortfall ? (
              <Tooltip title={shortfall.detail}>
                <Tag color="gold" data-testid="pair-history-shortfall-tag" className="pair-history-shortfall-tag">
                  {shortfall.label}
                </Tag>
              </Tooltip>
            ) : null;
          })()}
          {result?.complete === false ? (
            <Tag color="default">
              样本不足 {result.actual_samples ?? "-"}/{result.expected_samples ?? "-"}，最大缺口 {typeof result.max_gap_ms === "number" ? `${(result.max_gap_ms / 1000).toFixed(1)}s` : "未知"}
            </Tag>
          ) : null}
        </div>
        <div className="pair-chart-toolbar">
          <Segmented value={chartVersion} options={[{ label: "新版图表", value: "v2" }, { label: "原版", value: "v1" }]}
            onChange={(value) => {
              const nextVersion = value as ChartVersion;
              setChartVersion(nextVersion);
              writeVersion(nextVersion);
              if (nextVersion === "v2" && !hasStoredPremiumComparePreference() && !showPremiumCompare) {
                showPremiumCompareRef.current = true;
                setShowPremiumCompare(true);
                if (result && premiumCompare?.pairKey !== fundingPairKey) {
                  void loadPremiumCompare(result);
                }
              }
            }} />
          <div className="pair-chart-range-group" role="group" aria-label="快捷时间范围">
            {CHART_RANGE_PRESETS.map((preset) => {
              const active = hours === preset.hours;
              return (
                <Button
                  key={preset.label}
                  size="small"
                  type={active ? "primary" : "default"}
                  aria-pressed={active}
                  loading={loading && active}
                  disabled={loading}
                  data-testid={`chart-range-${preset.label}`}
                  onClick={() => handleQuickRangeHours(preset.hours, preset.intervalSeconds)}
                >
                  {preset.label}
                </Button>
              );
            })}
            {!CHART_RANGE_PRESETS.some((p) => p.hours === hours) ? (
              <span className="pair-chart-range-custom">{hours}h</span>
            ) : null}
          </div>
        </div>
        <PairSpreadBacktest
          templateLines={templateLines}
          key={JSON.stringify([chartVersion, result?.leg1, result?.leg2, result?.leg2_multiplier, rangeResetSeq])}
          result={result}
          v1Overlay={{
            premiumEnabled: showPremiumCompare,
            premiumLoading,
            premiumSupported: Boolean(result && supportsPremiumCompare(result)),
            premiumCompare: premiumCompare && premiumCompare.pairKey === fundingPairKey ? premiumCompare : null,
            onTogglePremium: handleTogglePremiumCompare,
            fundingRecordSamples: fundingRecordOwnerKey === fundingPairKey && Array.isArray(fundingRecordStatus?.samples)
              ? fundingRecordStatus.samples
              : undefined,
            fundingRecordWatched: fundingRecordOwnerKey === fundingPairKey && fundingRecordWatched
          }}
          v2={chartVersion === "v2" ? {
            loading,
            onSwap: () => void swapPairLegs(),
            onLoadHours: (nextHours) => {
              if (result) void runQuery({ hours: Math.min(MAX_CHART_HOURS, clampHours(nextHours)), values: pairFormFromResult(result),
                symbolMode: pairSymbolModeFromValues(pairFormFromResult(result)), intervalSeconds: resultIntervalSeconds(result), preserveInterval: true });
            },
            premiumEnabled: showPremiumCompare,
            premiumLoading,
            premiumSupported: Boolean(result && supportsPremiumCompare(result)),
            premiumCompare: premiumCompare && premiumCompare.pairKey === fundingPairKey ? premiumCompare : null,
            onTogglePremium: handleTogglePremiumCompare,
            fundingRecordSamples: fundingRecordOwnerKey === fundingPairKey && Array.isArray(fundingRecordStatus?.samples)
              ? fundingRecordStatus.samples
              : undefined,
            fundingRecordWatched: fundingRecordOwnerKey === fundingPairKey && fundingRecordWatched
          } : undefined} />
      </section>

      <section className="pair-query-panel pair-comparison-panel">
        <div className="pair-comparison-toolbar">
          <Typography.Text className="pair-query-option-label">图表扩展</Typography.Text>
          <Switch
            checked={showPremiumCompare}
            checkedChildren="溢价对比"
            unCheckedChildren="溢价对比"
            loading={premiumLoading}
            onChange={handleTogglePremiumCompare}
          />
          <Typography.Text type="secondary">
            {showPremiumCompare
              ? !ratioMode
                ? "已同轴联动至上方价差图（含回归底线·两所指数差与可展开两腿溢价），自动刷新时追加最新点"
                : "显示左右腿隐含溢价指数，自动刷新时追加最新点"
              : "关闭后只显示价差曲线"}
          </Typography.Text>
          <Switch
            checked={showDayCompare}
            checkedChildren="同时段"
            unCheckedChildren="同时段"
            loading={dayCompareLoading}
            onChange={(checked) => {
              setShowDayCompare(checked);
              if (result) {
                storeLastPairSpreadState(
                  pairFormFromResult(result),
                  result.hours,
                  resultIntervalSeconds(result),
                  result,
                  checked,
                  dayCompareDays,
                  dayCompareSettings
                );
              }
              if (checked && result) {
                void loadDayCompare(result, dayCompareDays, dayCompareSettings);
              }
              if (!checked) {
                dayCompareRequestSeqRef.current += 1;
                setDayCompareLoading(false);
                setDayCompareSeries([]);
                setDayCompareError("");
              }
            }}
          />
          <Segmented
            size="small"
            className="pair-day-compare-mode"
            options={[
              { label: "跟随查询", value: "query" },
              { label: "指定时间", value: "custom" }
            ]}
            value={dayCompareMode}
            disabled={!showDayCompare}
            onChange={(value) => {
              const nextSettings = normalizeDayCompareSettings({
                ...dayCompareSettings,
                mode: value
              });
              setDayCompareMode(nextSettings.mode);
              if (result) {
                storeLastPairSpreadState(
                  pairFormFromResult(result),
                  result.hours,
                  resultIntervalSeconds(result),
                  result,
                  showDayCompare,
                  dayCompareDays,
                  nextSettings
                );
              }
              if (showDayCompare && result && nextSettings.mode === "query") {
                void loadDayCompare(result, dayCompareDays, nextSettings);
              } else if (nextSettings.mode === "custom") {
                dayCompareRequestSeqRef.current += 1;
                setDayCompareLoading(false);
                setDayCompareSeries([]);
                setDayCompareError("");
              }
            }}
          />
          <InputNumber
            aria-label="同时段对比天数"
            className="pair-day-compare-days"
            min={2}
            max={MAX_DAY_COMPARE_DAYS}
            precision={0}
            size="small"
            value={dayCompareDays}
            disabled={!showDayCompare}
            addonBefore="天数"
            onChange={(value) => {
              const nextDays = clampDayCompareDays(Number(value));
              setDayCompareDays(nextDays);
              if (result) {
                storeLastPairSpreadState(
                  pairFormFromResult(result),
                  result.hours,
                  resultIntervalSeconds(result),
                  result,
                  showDayCompare,
                  nextDays,
                  dayCompareSettings
                );
              }
              if (showDayCompare && result) {
                void loadDayCompare(result, nextDays, dayCompareSettings);
              }
            }}
          />
          {dayCompareMode === "custom" ? (
            <>
              <Input
                aria-label="同时段开始时间"
                className="pair-day-compare-time"
                type="time"
                size="small"
                value={dayCompareStartTime}
                disabled={!showDayCompare}
                addonBefore="开始"
                onChange={(event) => {
                  const nextSettings = normalizeDayCompareSettings({
                    ...dayCompareSettings,
                    startTime: event.target.value
                  });
                  setDayCompareStartTime(nextSettings.startTime);
                  if (result) {
                    storeLastPairSpreadState(
                      pairFormFromResult(result),
                      result.hours,
                      resultIntervalSeconds(result),
                      result,
                      showDayCompare,
                      dayCompareDays,
                      nextSettings
                    );
                  }
                  if (showDayCompare) {
                    dayCompareRequestSeqRef.current += 1;
                    setDayCompareLoading(false);
                    setDayCompareSeries([]);
                    setDayCompareError("");
                  }
                }}
              />
              <Input
                aria-label="同时段结束时间"
                className="pair-day-compare-time"
                type="time"
                size="small"
                value={dayCompareEndTime}
                disabled={!showDayCompare}
                addonBefore="结束"
                onChange={(event) => {
                  const nextSettings = normalizeDayCompareSettings({
                    ...dayCompareSettings,
                    endTime: event.target.value
                  });
                  setDayCompareEndTime(nextSettings.endTime);
                  if (result) {
                    storeLastPairSpreadState(
                      pairFormFromResult(result),
                      result.hours,
                      resultIntervalSeconds(result),
                      result,
                      showDayCompare,
                      dayCompareDays,
                      nextSettings
                    );
                  }
                  if (showDayCompare) {
                    dayCompareRequestSeqRef.current += 1;
                    setDayCompareLoading(false);
                    setDayCompareSeries([]);
                    setDayCompareError("");
                  }
                }}
              />
              <Button
                size="small"
                icon={<ReloadOutlined />}
                disabled={!showDayCompare || !result}
                loading={dayCompareLoading}
                onClick={() => {
                  if (result) {
                    void loadDayCompare(result, dayCompareDays, dayCompareSettings);
                  }
                }}
              >
                查询同时段
              </Button>
            </>
          ) : null}
        </div>
      </section>
      {chartVersion === "v1" ? <PairPriceChart result={result} /> : null}
      {showDayCompare ? (
        <PairDayCompareChart
          series={dayCompareSeries}
          loading={dayCompareLoading}
          hours={dayCompareChartConfig.hours}
          intervalSeconds={dayCompareChartConfig.intervalSeconds}
          rangeLabel={dayCompareChartConfig.rangeLabel}
          ratioMode={ratioMode}
        />
      ) : null}
      {showPremiumCompare && ratioMode ? <PairPremiumCompareChart comparison={premiumCompare} loading={premiumLoading} /> : null}

      <PairDetailTabs items={[
        { key: "funding", label: "资金费率差", children: (
          <section className="pair-funding-grid">
            <div className="pair-detail-card pair-funding-diff-card">
              <div className="pair-detail-head">
                <Typography.Title level={5}>资金费率差</Typography.Title>
                <div className="pair-funding-diff-tools">
                  {latestFundingDiff ? (
                    <span className="pair-funding-diff-latest">
                      <Typography.Text type="secondary">最新净费率</Typography.Text>
                      <FundingRateValue value={latestFundingDiff.net_rate_pct} strong />
                    </span>
                  ) : null}
                  <Tag color="blue">右-左</Tag>
                  {fundingSummaryActive ? <Tag color="purple">指定时间</Tag> : null}
                  {fundingSummaryLoading ? <Tag color="processing">查询中</Tag> : null}
                  <Tag>{fundingDiffTableRows.length} 条</Tag>
                  {result ? (
                    fundingRecordSupported ? (
                      <>
                        <Tag color={fundingRecordWatched ? "green" : undefined}>
                          {fundingRecordWatched ? "分钟记录已开启" : "未记录分钟费率"}
                        </Tag>
                        {fundingRecordWatched ? <Tag>{fundingRecordSampleCount} 点</Tag> : <Tag>1分钟</Tag>}
                        <Button
                          size="small"
                          type={fundingRecordWatched ? "default" : "primary"}
                          icon={fundingRecordWatched ? <DeleteOutlined /> : <LineChartOutlined />}
                          loading={fundingRecordLoading}
                          onClick={() => void toggleFundingRecord()}
                        >
                          {fundingRecordWatched ? "停止记录" : "开始记录"}
                        </Button>
                      </>
                    ) : (
                      <Tag>分钟记录仅合约对</Tag>
                    )
                  ) : null}
                </div>
              </div>
              <div className="pair-funding-summary-panel">
                <div className="pair-funding-summary-main">
                  <Typography.Text type="secondary">总资金费率差（右-左）</Typography.Text>
                  <FundingRateValue value={fundingRateTotalSummary.net_total_pct} strong />
                  <span>{fundingRateSummaryRangeLabel(fundingRateTotalSummary)}</span>
                </div>
                <div className="pair-funding-summary-metrics">
                  <span>
                    <Typography.Text type="secondary">右侧合计</Typography.Text>
                    <FundingRateValue value={fundingRateTotalSummary.right_total_pct} missingTitle={rightMissingFundingTitle} />
                  </span>
                  <span>
                    <Typography.Text type="secondary">左侧合计</Typography.Text>
                    <FundingRateValue value={fundingRateTotalSummary.left_total_pct} missingTitle={leftMissingFundingTitle} />
                  </span>
                  <span>
                    <Typography.Text type="secondary">计入点数</Typography.Text>
                    <strong>{fundingRateTotalSummary.rows.length} 条</strong>
                  </span>
                </div>
                <div className="pair-funding-summary-controls">
                  <label className="pair-funding-summary-time-field">
                    <span>开始</span>
                    <Input
                      aria-label="资金费率累计开始时间"
                      type="datetime-local"
                      size="small"
                      value={fundingSummaryDraftStart}
                      onChange={(event) => setFundingSummaryDraftStart(event.target.value)}
                    />
                  </label>
                  <label className="pair-funding-summary-time-field">
                    <span>结束</span>
                    <Input
                      aria-label="资金费率累计结束时间"
                      type="datetime-local"
                      size="small"
                      value={fundingSummaryDraftEnd}
                      onChange={(event) => setFundingSummaryDraftEnd(event.target.value)}
                    />
                  </label>
                  <Button
                    size="small"
                    type="primary"
                    aria-label="确定资金费率累计时间"
                    disabled={(!fundingSummaryChanged && !fundingSummaryError) || fundingSummaryLoading}
                    loading={fundingSummaryLoading}
                    onClick={() => void applyFundingSummaryRange()}
                  >
                    确定
                  </Button>
                  <Button
                    size="small"
                    disabled={
                      !fundingSummaryDraftStart &&
                      !fundingSummaryDraftEnd &&
                      !fundingSummaryStart &&
                      !fundingSummaryEnd
                    }
                    onClick={() => {
                      setFundingSummaryDraftStart("");
                      setFundingSummaryDraftEnd("");
                      setFundingSummaryStart("");
                      setFundingSummaryEnd("");
                      setFundingSummaryRows(null);
                      setFundingSummaryError("");
                      setFundingSummaryRequestFailed(false);
                    }}
                  >
                    清空时间
                  </Button>
                </div>
              </div>
              {fundingSummaryError ? (
                <Alert
                  type="warning"
                  message={fundingSummaryError}
                  description={fundingSummaryError.includes("历史资金费率失败") ? "合计和净费率只包含已取到的数据" : undefined}
                  showIcon
                />
              ) : null}
              {!fundingSummaryActive && fundingHistoryWarnings.length ? (
                <Alert
                  type="warning"
                  message={fundingHistoryWarnings.join("；")}
                  description="合计和净费率只包含已取到的数据"
                  showIcon
                />
              ) : null}
              {!fundingSummaryLoading && fundingRateTotalSummary.warning ? (
                <Alert type="warning" message={fundingRateTotalSummary.warning} showIcon />
              ) : null}
              <Table<FundingRateDiffRow>
                rowKey={(row) => `${row.source}-${row.funding_time}`}
                columns={fundingDiffColumns}
                dataSource={fundingDiffTableRows}
                loading={loading || fundingSummaryLoading}
                pagination={{ pageSize: 8 }}
                size="small"
                tableLayout="auto"
                scroll={{ x: "max-content" }}
              />
            </div>
            {chartVersion === "v1" && fundingRecordWatched ? (
              <PairMinuteFundingDiffChart
                rows={minuteFundingDiffRows}
                status={fundingRecordStatus}
                loading={fundingRecordLoading}
              />
            ) : null}
          </section>

        ) },
        { key: "recent", label: "最近价差", children: (
          <section className="pair-detail-grid">
            <div className="pair-detail-card pair-spread-points-card">
              <div className="pair-detail-head">
                <Typography.Title level={5}>最近价差</Typography.Title>
                <Button icon={<ReloadOutlined />} disabled={!result} loading={loading} onClick={rerun}>
                  重查
                </Button>
              </div>
              <Table<PairSpreadPoint>
                rowKey={(point) => point.bucket_at}
                columns={ratioMode ? pointColumns.map((column) => column.key === "spreadMetric" ? {
                  ...column, title: "价格比值（左 ÷ 右）",
                  render: (_value: number, point: PairSpreadPoint) => formatPriceRatio(priceRatio(point.leg1_close, point.leg2_close))
                } : column) : pointColumns}
                dataSource={recentPoints}
                loading={loading}
                pagination={{ pageSize: 10 }}
                size="small"
                tableLayout="fixed"
                scroll={{ x: 640 }}
              />
            </div>
          </section>
        ) },
        { key: "quality", label: "市场质量", children: <PairMarketDataCard result={result} /> },
        { key: "positions", label: "持仓与 OI", children: <>
          <PairPositionStatsCard result={result} />
          <PairOpenInterestChart result={result} />
        </> },
        { key: "volume", label: "成交额", children: <PairHourlyVolumeCard result={result} /> },
        { key: "diagnostic", label: "诊断", children: (
          <PairSpreadDiagnosticCard
            result={result}
            thresholdPct={diagnosticThresholdPct}
            diagnostic={diagnostic}
            loading={diagnosticLoading}
            error={diagnosticError}
            onThresholdChange={setDiagnosticThresholdPct}
            onSaveThreshold={saveDiagnosticParameter}
            onDiagnose={() => void runDiagnostic()}
          />

        ) }
      ]} />
      </>
      )}
    </div>
  );
}
