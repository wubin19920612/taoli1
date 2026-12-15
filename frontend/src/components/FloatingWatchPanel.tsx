import {
  CloseOutlined,
  DeleteOutlined,
  DragOutlined,
  EyeInvisibleOutlined,
  ExportOutlined,
  FilterOutlined,
  LineChartOutlined,
  MinusOutlined,
  PushpinOutlined,
  ReloadOutlined,
  UndoOutlined
} from "@ant-design/icons";
import { Alert, Button, Empty, Segmented, Spin, Tag, Tooltip, Typography } from "antd";
import { useCallback, useEffect, useMemo, useRef, useState, type CSSProperties, type PointerEvent as ReactPointerEvent } from "react";

import {
  getFloatingWatchSettings,
  isAuthenticationError,
  listAccountPositions,
  listAstroPairs,
  listPairSpreadPresets,
  lookupInstrument,
  queryPairSpread,
  mutateFloatingWatchPosition
} from "../api/client";
import type {
  AccountPositionAccountStatus,
  AccountPositionIdentity,
  AccountPositionSnapshot,
  FloatingWatchSettings,
  AstroPairStatus,
  InstrumentLookupResult,
  MarketType,
  MarketSnapshot,
  PairSpreadPreset,
  PairSpreadQueryResult
} from "../api/types";
import {
  FLOATING_WATCH_NAVIGATE_MESSAGE,
  FLOATING_WATCH_UPDATED_EVENT,
  HUD_READY_TITLE,
  HUD_THEME_QUERY_PARAM,
  removeFloatingWatchPair,
  removeFloatingWatchSymbol
} from "../utils/floatingWatch";
import { isPageHidden } from "../utils/pageVisibility";

const REFRESH_INTERVAL_MS = 10_000;
const POSITION_STORAGE_KEY = "taoli1:floating-watch-position.v1";
const COLLAPSED_STORAGE_KEY = "taoli1:floating-watch-collapsed.v1";
const SHOW_DUST_POSITIONS_STORAGE_KEY = "taoli1:floating-watch-show-dust-positions.v1";
const MIN_VISIBLE_POSITION_NOTIONAL_USDT = 1;
const STANDALONE_QUERY_PARAM = "floating_watch";
const STANDALONE_QUERY_VALUE = "standalone";
const STANDALONE_WINDOW_NAME = "taoli1-floating-watch";
const emptySettings: FloatingWatchSettings = { symbols: [], pair_ids: [], hidden_positions: [] };
const exchangeLabels: Record<string, string> = {
  aster: "Aster",
  binance: "Binance",
  binance_alpha: "Binance Alpha",
  bitget: "Bitget",
  bybit: "Bybit",
  gate: "Gate",
  hyperliquid: "Hyperliquid",
  lighter: "Lighter",
  "rh-lighter": "RH Lighter",
  arcus: "Arcus",
  okx: "OKX"
};

type WatchMode = "symbols" | "pairs" | "astro" | "positions";
type SavedPosition = { left: number; top: number };
type InstrumentState = { result: InstrumentLookupResult | null; error: string };
type PairState = { result: PairSpreadQueryResult | null; error: string };
type AstroLeg = {
  exchange: string;
  marketType: MarketType;
  symbol: string;
  dex: string;
};
type AstroMetrics = {
  legs: [AstroLeg, AstroLeg];
  markets: [MarketSnapshot, MarketSnapshot];
  openMetric: number;
  closeMetric: number;
  buyClose: number;
  sellClose: number;
};
type AstroPositionMetrics = { buyNotional: number; sellNotional: number };
type AstroProfitEstimate = { value: number; feeRate: number };
type AstroNavigationRoute = {
  legs: [AstroLeg, AstroLeg];
  markets: [MarketSnapshot, MarketSnapshot];
  leg2Multiplier: number;
};

async function mapWithConcurrency<T, R>(
  items: T[],
  concurrency: number,
  worker: (item: T) => Promise<R>
): Promise<R[]> {
  const results = new Array<R>(items.length);
  let nextIndex = 0;
  const runners = Array.from({ length: Math.min(concurrency, items.length) }, async () => {
    while (nextIndex < items.length) {
      const index = nextIndex;
      nextIndex += 1;
      results[index] = await worker(items[index]);
    }
  });
  await Promise.all(runners);
  return results;
}

function clampPosition(position: SavedPosition, width: number, height: number): SavedPosition {
  const maxLeft = Math.max(8, window.innerWidth - width - 8);
  const maxTop = Math.max(8, window.innerHeight - height - 8);
  return {
    left: Math.max(8, Math.min(maxLeft, position.left)),
    top: Math.max(8, Math.min(maxTop, position.top))
  };
}

function loadPosition(): SavedPosition | null {
  try {
    const parsed = JSON.parse(window.localStorage.getItem(POSITION_STORAGE_KEY) ?? "null") as Partial<SavedPosition> | null;
    return parsed && Number.isFinite(parsed.left) && Number.isFinite(parsed.top)
      ? { left: Number(parsed.left), top: Number(parsed.top) }
      : null;
  } catch {
    return null;
  }
}

function marketPrice(market: MarketSnapshot | null): number | null {
  if (!market) return null;
  if (typeof market.bid === "number" && typeof market.ask === "number") {
    return (market.bid + market.ask) / 2;
  }
  return market.mark_price ?? market.bid ?? market.ask ?? null;
}

function instrumentPriceRange(result: InstrumentLookupResult | null): { min: number; max: number } | null {
  const prices = result?.exchanges.flatMap((item) => [marketPrice(item.spot), marketPrice(item.future)])
    .filter((value): value is number => typeof value === "number" && Number.isFinite(value)) ?? [];
  return prices.length ? { min: Math.min(...prices), max: Math.max(...prices) } : null;
}

function price(value: number | null | undefined): string {
  if (typeof value !== "number" || !Number.isFinite(value)) return "-";
  const absolute = Math.abs(value);
  if (absolute >= 10_000) return value.toLocaleString("en-US", { maximumFractionDigits: 2 });
  if (absolute >= 100) return value.toFixed(3).replace(/0+$/, "").replace(/\.$/, "");
  if (absolute >= 1) return value.toFixed(5).replace(/0+$/, "").replace(/\.$/, "");
  return value.toPrecision(6).replace(/0+$/, "").replace(/\.$/, "");
}

function signedPct(value: number | null | undefined): string {
  if (typeof value !== "number" || !Number.isFinite(value)) return "-";
  return `${value >= 0 ? "+" : ""}${value.toFixed(3)}%`;
}

function tone(value: number | null | undefined): string {
  if (typeof value !== "number" || !Number.isFinite(value)) return "neutral";
  return value > 0 ? "positive" : value < 0 ? "negative" : "neutral";
}

function finiteNumber(value: unknown): number | null {
  if (typeof value === "number") return Number.isFinite(value) ? value : null;
  if (typeof value !== "string" || value.trim() === "") return null;
  const parsed = Number(value);
  return Number.isFinite(parsed) ? parsed : null;
}

function positionMetric(value: number | null | undefined, suffix = ""): string {
  return typeof value === "number" && Number.isFinite(value) ? `${price(value)}${suffix}` : "--";
}

function positionPnl(value: number | null | undefined): string {
  if (typeof value !== "number" || !Number.isFinite(value)) return "--";
  return `${value >= 0 ? "+" : ""}${price(value)} U`;
}

function positionPct(value: number | null | undefined): string {
  return typeof value === "number" && Number.isFinite(value) ? signedPct(value) : "--";
}

function positionUpdatedAt(value: string): string {
  const parsed = new Date(value);
  if (Number.isNaN(parsed.valueOf())) return "更新时间未知";
  return parsed.toLocaleString("zh-CN", {
    month: "2-digit",
    day: "2-digit",
    hour: "2-digit",
    minute: "2-digit",
    second: "2-digit",
    hour12: false
  });
}

function positionMarketLabel(position: AccountPositionIdentity): string {
  const marketType = position.market_type === "spot" ? "现货" : "永续";
  const dex = position.exchange === "hyperliquid" ? ` · ${position.dex || "DEX 未知"}` : "";
  return `${marketType}${dex}`;
}

function positionIdentityLabel(position: AccountPositionIdentity): string {
  const exchange = exchangeLabels[position.exchange] || position.exchange;
  const side = position.side === "long" ? "多" : "空";
  return `${exchange} ${position.account_label} · ${position.raw_symbol} · ${positionMarketLabel(position)} · ${side}`;
}

function accountStatusLabel(status: AccountPositionAccountStatus): string {
  const exchange = exchangeLabels[status.exchange] || status.exchange;
  const marketType = status.market_type === "spot" ? "现货" : "永续";
  const dex = status.exchange === "hyperliquid" ? ` · ${status.dex || "DEX 未知"}` : "";
  return `${exchange} ${status.account_label} · ${marketType}${dex}：${status.message}`;
}

function astroHasPosition(pair: AstroPairStatus): boolean {
  return [pair.aExPosition, pair.bExPosition].some((value) => {
    const parsed = finiteNumber(value);
    return parsed !== null && Math.abs(parsed) > 0;
  });
}

function astroPositionMetrics(pair: AstroPairStatus): AstroPositionMetrics {
  const buyQuantity = Math.abs(finiteNumber(pair.aExPosition) ?? 0);
  const sellQuantity = Math.abs(finiteNumber(pair.bExPosition) ?? 0);
  const averageBuy = positivePrice(finiteNumber(pair.avgOpenAExPrice)) ?? 0;
  const averageSell = positivePrice(finiteNumber(pair.avgOpenBExPrice)) ?? 0;
  return {
    buyNotional: buyQuantity * averageBuy,
    sellNotional: sellQuantity * averageSell
  };
}

function astroRealizedProfit(pair: AstroPairStatus): number | null {
  const averageCloseBuy = positivePrice(finiteNumber(pair.avgCloseAExPrice));
  const averageCloseSell = positivePrice(finiteNumber(pair.avgCloseBExPrice));
  return averageCloseBuy !== null && averageCloseSell !== null
    ? finiteNumber(pair.realizedProfit)
    : null;
}

function astroRuntimeState(pair: AstroPairStatus): { label: string; tone: "positive" | "neutral" | "warning" } {
  if (astroHasPosition(pair) && pair.disableClose) return { label: "持仓·禁平", tone: "warning" };
  if (astroHasPosition(pair) && pair.disableOpen) return { label: "持仓·禁开", tone: "warning" };
  if (astroHasPosition(pair)) return { label: "持仓中", tone: "positive" };
  if (pair.disableOpen && pair.disableClose) return { label: "已锁定", tone: "warning" };
  if (pair.disableOpen) return { label: "仅平仓", tone: "warning" };
  if (pair.disableClose) return { label: "仅开仓", tone: "warning" };
  return { label: "监控中", tone: "neutral" };
}

function astroExchange(value: string | undefined): string {
  const normalized = (value || "").trim().toLowerCase().replace(/^gc-/, "");
  if (normalized === "hl") return "hyperliquid";
  if (normalized === "bitgetr") return "bitget";
  return normalized;
}

function astroSymbol(base: string): string {
  const normalized = base.trim().toUpperCase().replace(/[-_/]/g, "");
  return /(?:USDT|USDC|USD)$/.test(normalized) ? normalized : `${normalized}USDT`;
}

function astroPairBases(pair: AstroPairStatus): [string, string] | null {
  const name = pair.name?.trim();
  if (!name) return null;
  if (!pair.type?.trim().toUpperCase().endsWith("R")) return [name, name];
  const separator = name.indexOf("-");
  if (separator < 0) return [name, name];
  const left = name.slice(0, separator).trim();
  const right = name.slice(separator + 1).trim();
  return left && right ? [left, right] : null;
}

function astroLegs(pair: AstroPairStatus): [AstroLeg, AstroLeg] | null {
  const bases = astroPairBases(pair);
  if (!bases) return null;
  const type = pair.type?.toUpperCase() || "FF";
  const dexes = [
    pair.aEffectiveHlDex || pair.aHlDex || "",
    pair.bEffectiveHlDex || pair.bHlDex || ""
  ];
  return ([0, 1] as const).map((index) => ({
    exchange: astroExchange(index === 0 ? pair.buyEx : pair.sellEx),
    marketType: type[index] === "S" ? "spot" : "future",
    symbol: astroSymbol(bases[index]),
    dex: dexes[index]
  })) as [AstroLeg, AstroLeg];
}

function astroInstrumentKey(leg: AstroLeg): string {
  const dex = leg.exchange === "hyperliquid" ? leg.dex.trim().toLowerCase() : "";
  return `${leg.symbol}|${dex}`;
}

function astroMarket(
  leg: AstroLeg,
  states: Record<string, InstrumentState>
): MarketSnapshot | null {
  const result = states[astroInstrumentKey(leg)]?.result;
  const exact = result?.markets?.find((market) => {
    const rawDex = market.raw_symbol.includes(":") ? market.raw_symbol.split(":", 1)[0].toLowerCase() : "";
    const marketDex = market.dex?.toLowerCase() || (market.exchange === "hyperliquid" ? rawDex || "main" : "");
    const requestedDex = leg.exchange === "hyperliquid" ? leg.dex.trim().toLowerCase() || "main" : "";
    return market.exchange === leg.exchange
      && market.market_type === leg.marketType
      && marketDex === requestedDex
      && market.data_status === "live";
  });
  if (exact) return exact;
  if (result?.markets?.length) return null;
  const exchange = result?.exchanges.find((item) => item.exchange === leg.exchange);
  return leg.marketType === "spot" ? exchange?.spot ?? null : exchange?.future ?? null;
}

function astroNavigationRoute(
  pair: AstroPairStatus,
  states: Record<string, InstrumentState>
): AstroNavigationRoute | null {
  const legs = astroLegs(pair);
  if (!legs) return null;
  const a = astroMarket(legs[0], states);
  const b = astroMarket(legs[1], states);
  if (!a || !b) return null;
  const markets: [MarketSnapshot, MarketSnapshot] = [a, b];
  const scale = astroEffectiveRatioReference(pair, markets);
  // The spread query divides the second leg by its multiplier.
  const leg2Multiplier = scale === null ? null : positivePrice(1 / scale);
  return leg2Multiplier === null ? null : { legs, markets, leg2Multiplier };
}

function positivePrice(value: number | null | undefined): number | null {
  return typeof value === "number" && Number.isFinite(value) && value > 0 ? value : null;
}

function executablePrice(market: MarketSnapshot, side: "bid" | "ask"): number | null {
  return positivePrice(market[side]) ?? positivePrice(marketPrice(market));
}

function spreadPct(left: number, right: number): number {
  return (right - left) / ((left + right) / 2) * 100;
}

const astroRateUnits = new Map([
  ["T", 1e12], ["B", 1e9], ["M", 1e6], ["K", 1e3],
  ["1/K", 1e-3], ["1/M", 1e-6], ["1/B", 1e-9], ["1/T", 1e-12]
]);

function astroPositiveNumber(value: unknown): number | null {
  if (typeof value === "string" && !/^[+-]?(?:\d+\.?\d*|\.\d+)(?:e[+-]?\d+)?$/i.test(value.trim())) return null;
  return positivePrice(finiteNumber(value));
}

function astroRateMultiply(pair: AstroPairStatus): number | null {
  const value = pair.rateMultiply;
  if (value == null || value === "") return 1;
  if (typeof value === "string") {
    const unit = astroRateUnits.get(value.trim().toUpperCase());
    if (unit !== undefined) return unit;
  }
  return astroPositiveNumber(value);
}

function astroRatioReference(pair: AstroPairStatus): number | null {
  const value = pair.regressionValue;
  return value == null || value === "" ? 1 : astroPositiveNumber(value);
}

function astroRatioScale(pair: AstroPairStatus): number | null {
  const ref = astroRatioReference(pair);
  const mult = astroRateMultiply(pair);
  return ref === null || mult === null ? null : positivePrice(ref / mult);
}

function astroEffectiveRatioReference(
  pair: AstroPairStatus,
  markets: [MarketSnapshot, MarketSnapshot]
): number | null {
  if (!pair.type?.trim().toUpperCase().endsWith("R")) return 1;
  const scale = astroRatioScale(pair);
  if (scale === null) return null;
  const buyAliasMultiplier = positivePrice(markets[0].symbol_alias_price_multiplier) ?? 1;
  const sellAliasMultiplier = positivePrice(markets[1].symbol_alias_price_multiplier) ?? 1;
  return positivePrice(scale * buyAliasMultiplier / sellAliasMultiplier);
}

function astroMetrics(
  pair: AstroPairStatus,
  states: Record<string, InstrumentState>
): { value: AstroMetrics | null; error: string } {
  const legs = astroLegs(pair);
  if (!legs) return { value: null, error: "无法从卡片名称识别两腿标的" };
  const markets = legs.map((leg) => astroMarket(leg, states)) as [MarketSnapshot | null, MarketSnapshot | null];
  const missingIndex = markets.findIndex((market) => !market);
  if (missingIndex >= 0) {
    const leg = legs[missingIndex];
    const state = states[astroInstrumentKey(leg)];
    if (!state) return { value: null, error: "实时行情刷新中" };
    const venue = exchangeLabels[leg.exchange] ?? leg.exchange;
    return {
      value: null,
      error: state.error || `未找到 ${venue} ${marketLabel(leg.marketType)}实时行情`
    };
  }
  const completeMarkets = markets as [MarketSnapshot, MarketSnapshot];
  const ratioReference = astroEffectiveRatioReference(pair, completeMarkets);
  if (ratioReference === null) return { value: null, error: "卡片倍率配置异常" };
  const buyOpen = executablePrice(completeMarkets[0], "ask");
  const sellOpen = executablePrice(completeMarkets[1], "bid");
  const buyClose = executablePrice(completeMarkets[0], "bid");
  const sellClose = executablePrice(completeMarkets[1], "ask");
  if ([buyOpen, sellOpen, buyClose, sellClose].some((value) => value === null)) {
    return { value: null, error: "实时行情缺少有效买卖价" };
  }
  return {
    value: {
      legs,
      markets: completeMarkets,
      openMetric: spreadPct(buyOpen!, sellOpen! * ratioReference),
      closeMetric: spreadPct(buyClose!, sellClose! * ratioReference),
      buyClose: buyClose!,
      sellClose: sellClose!
    },
    error: ""
  };
}

function astroProfitFeeRate(legs: [AstroLeg, AstroLeg]): number {
  const hyperliquidLegs = legs.filter((leg) => leg.exchange === "hyperliquid").length;
  if (hyperliquidLegs === 2) return 0.0005;
  if (hyperliquidLegs === 1) return 0.0013;
  return 0.002;
}

function astroLocalProfitEstimate(
  pair: AstroPairStatus,
  metrics: AstroMetrics,
  position: AstroPositionMetrics
): AstroProfitEstimate | null {
  const buyQuantity = Math.abs(finiteNumber(pair.aExPosition) ?? 0);
  const sellQuantity = Math.abs(finiteNumber(pair.bExPosition) ?? 0);
  if (buyQuantity === 0 && sellQuantity === 0) return null;

  const averageBuy = positivePrice(finiteNumber(pair.avgOpenAExPrice));
  const averageSell = positivePrice(finiteNumber(pair.avgOpenBExPrice));
  if ((buyQuantity > 0 && averageBuy === null) || (sellQuantity > 0 && averageSell === null)) return null;

  const buyProfit = buyQuantity === 0 ? 0 : (metrics.buyClose - averageBuy!) * buyQuantity;
  const sellProfit = sellQuantity === 0 ? 0 : (averageSell! - metrics.sellClose) * sellQuantity;
  const feeRate = astroProfitFeeRate(metrics.legs);
  const fee = (position.buyNotional + position.sellNotional) * feeRate;
  return { value: buyProfit + sellProfit - fee, feeRate };
}

function astroSpreadMetric(value: number | null): string {
  if (value === null || !Number.isFinite(value)) return "-";
  const displayValue = Math.abs(value) < 0.005 ? 0 : value;
  return `${displayValue.toFixed(2)}%`;
}

function compactHours(value: unknown): string {
  const parsed = finiteNumber(value);
  if (parsed === null || parsed <= 0) return "?h";
  return `${parsed.toFixed(2).replace(/\.?0+$/, "")}h`;
}

function astroFundingMetric(market: MarketSnapshot): string {
  if (market.market_type === "spot") return "现货";
  const rate = finiteNumber(market.funding_rate_pct);
  const rateText = rate === null ? "--" : `${rate >= 0 ? "+" : ""}${rate.toFixed(4)}%`;
  return `${rateText}/${compactHours(market.funding_interval_hours)}`;
}

function astroThresholdMetric(pair: AstroPairStatus, value: unknown): string {
  const parsed = finiteNumber(value);
  if (parsed === null) return "-";
  const ratioMode = pair.type?.trim().toUpperCase().endsWith("R") === true;
  if (ratioMode) {
    const ratioThreshold = positivePrice(parsed);
    const ref = astroRatioReference(pair);
    const mult = astroRateMultiply(pair);
    if (ratioThreshold === null || ref === null || mult === null) return "-";
    return astroSpreadMetric(spreadPct(ratioThreshold * mult, ref));
  }
  return astroSpreadMetric(parsed * 100);
}

function usdt(value: number | null, signed = false): string {
  if (value === null || !Number.isFinite(value)) return "-";
  const prefix = signed && value > 0 ? "+" : "";
  return `${prefix}${value.toLocaleString("en-US", { minimumFractionDigits: 2, maximumFractionDigits: 2 })} U`;
}

function astroPositionUsdt(value: number): string {
  return `${Math.trunc(value).toLocaleString("en-US")} U`;
}

function astroProfitUsdt(value: number | null): string {
  return value === null ? "--" : usdt(value, true);
}

function astroLegLabel(leg: AstroLeg): string {
  const venue = leg.exchange === "hyperliquid" && leg.dex
    ? `Hyperliquid ${leg.dex}`
    : exchangeLabels[leg.exchange] ?? leg.exchange;
  return `${venue} ${marketLabel(leg.marketType)}`;
}

function marketLabel(value: string): string {
  return value === "spot" ? "现货" : "永续";
}

function pairLegLabel(preset: PairSpreadPreset, side: 1 | 2): string {
  const exchange = preset[`leg${side}_exchange`];
  const dex = preset[`leg${side}_dex`];
  const venue = exchange === "hyperliquid" && dex && dex !== "main"
    ? `Hyperliquid ${dex}`
    : exchangeLabels[exchange] ?? exchange;
  return `${venue} ${marketLabel(preset[`leg${side}_market_type`])}`;
}

function navigateFromWatch(url: URL, standalone: boolean, preserveStandalone = false): void {
  url.searchParams.delete(STANDALONE_QUERY_PARAM);
  if (url.searchParams.get(HUD_THEME_QUERY_PARAM) === "hud") {
    url.searchParams.delete(HUD_THEME_QUERY_PARAM);
  }
  const destination = `${url.pathname}${url.search}${url.hash}`;
  if (standalone) {
    try {
      if (
        window.opener
        && !window.opener.closed
        && window.opener.location.origin === window.location.origin
      ) {
        window.opener.postMessage({
          type: FLOATING_WATCH_NAVIGATE_MESSAGE,
          destination
        }, window.location.origin);
        window.opener.focus();
        return;
      }
    } catch {
      // Fall through when the opener is no longer same-origin or accessible.
    }
    if (preserveStandalone) {
      window.open(destination, "_blank", "noopener,noreferrer");
      return;
    }
    const appWindow = window.open(destination, "_blank");
    if (appWindow) {
      appWindow.focus();
      return;
    }
    window.location.assign(destination);
    return;
  }
  window.history.pushState({}, "", destination);
  window.dispatchEvent(new Event("taoli1:navigate"));
}

function openMainDashboard(standalone: boolean): void {
  const url = new URL(window.location.href);
  url.search = "";
  url.hash = "";
  url.searchParams.set("page", "dashboard");
  navigateFromWatch(url, standalone, true);
}

function clampBarRatio(value: number, max: number, floor = 0.14): number {
  if (!Number.isFinite(value) || !Number.isFinite(max) || max <= 0) return floor;
  return Math.max(floor, Math.min(1, Math.abs(value) / max));
}

function openInstrument(symbol: string, standalone: boolean): void {
  const url = new URL(window.location.href);
  url.searchParams.set("page", "instrument");
  url.searchParams.set("symbol", symbol);
  navigateFromWatch(url, standalone);
}

function astroPairSpreadLegRoute(leg: AstroLeg, market: MarketSnapshot): { symbol: string; dex: string } {
  const rawSymbol = market.raw_symbol.trim();
  if (leg.exchange === "hyperliquid" && leg.marketType === "future") {
    const separatorIndex = rawSymbol.indexOf(":");
    if (separatorIndex > 0) {
      return {
        symbol: rawSymbol.slice(separatorIndex + 1).trim() || leg.symbol,
        dex: rawSymbol.slice(0, separatorIndex).trim().toLowerCase() || leg.dex || "main"
      };
    }
    return { symbol: rawSymbol || leg.symbol, dex: leg.dex || "main" };
  }
  return { symbol: rawSymbol || leg.symbol, dex: "" };
}

function openAstroPair(
  route: AstroNavigationRoute,
  standalone: boolean
): void {
  const url = new URL(window.location.href);
  url.searchParams.set("page", "pair-monitor");
  url.searchParams.delete("symbol");
  route.legs.forEach((leg, index) => {
    const key = index + 1;
    const marketRoute = astroPairSpreadLegRoute(leg, route.markets[index]);
    url.searchParams.set(`leg${key}_exchange`, leg.exchange);
    url.searchParams.set(`leg${key}_market_type`, leg.marketType);
    url.searchParams.set(`leg${key}_symbol`, marketRoute.symbol);
    url.searchParams.set(`leg${key}_raw_symbol`, route.markets[index].raw_symbol);
    url.searchParams.set(
      `leg${key}_price_multiplier`,
      String(route.markets[index].symbol_alias_price_multiplier ?? 1)
    );
    if (route.markets[index].contract_size_multiplier !== null && route.markets[index].contract_size_multiplier !== undefined) {
      url.searchParams.set(
        `leg${key}_contract_size_multiplier`,
        String(route.markets[index].contract_size_multiplier)
      );
    } else {
      url.searchParams.delete(`leg${key}_contract_size_multiplier`);
    }
    if (marketRoute.dex) url.searchParams.set(`leg${key}_dex`, marketRoute.dex);
    else url.searchParams.delete(`leg${key}_dex`);
  });
  url.searchParams.set("leg2_multiplier", String(route.leg2Multiplier));
  url.searchParams.set("hours", "4");
  url.searchParams.set("interval_seconds", "60");
  url.searchParams.delete("interval_minutes");
  navigateFromWatch(url, standalone, true);
}

function openPair(preset: PairSpreadPreset, standalone: boolean): void {
  const url = new URL(window.location.href);
  url.searchParams.set("page", "pair-monitor");
  url.searchParams.delete("symbol");
  ([1, 2] as const).forEach((side) => {
    url.searchParams.set(`leg${side}_exchange`, preset[`leg${side}_exchange`]);
    url.searchParams.set(`leg${side}_market_type`, preset[`leg${side}_market_type`]);
    url.searchParams.set(`leg${side}_symbol`, preset[`leg${side}_symbol`]);
    const dex = preset[`leg${side}_dex`];
    if (dex) url.searchParams.set(`leg${side}_dex`, dex);
    else url.searchParams.delete(`leg${side}_dex`);
    const rawSymbol = preset[`leg${side}_raw_symbol`];
    if (rawSymbol) url.searchParams.set(`leg${side}_raw_symbol`, rawSymbol);
    else url.searchParams.delete(`leg${side}_raw_symbol`);
    const priceMultiplier = preset[`leg${side}_price_multiplier`];
    if (typeof priceMultiplier === "number") {
      url.searchParams.set(`leg${side}_price_multiplier`, String(priceMultiplier));
    } else {
      url.searchParams.delete(`leg${side}_price_multiplier`);
    }
    const contractMultiplier = preset[`leg${side}_contract_size_multiplier`];
    if (typeof contractMultiplier === "number") {
      url.searchParams.set(`leg${side}_contract_size_multiplier`, String(contractMultiplier));
    } else {
      url.searchParams.delete(`leg${side}_contract_size_multiplier`);
    }
  });
  url.searchParams.set("leg2_multiplier", String(preset.leg2_multiplier));
  url.searchParams.set("hours", String(preset.hours));
  url.searchParams.set("interval_seconds", String(preset.intervalSeconds));
  url.searchParams.delete("interval_minutes");
  navigateFromWatch(url, standalone);
}

type FloatingWatchPanelProps = {
  visible: boolean;
  onClose: () => void;
  standalone?: boolean;
  hudMode?: boolean;
};

const HUD_COMPACT_MAX_HEIGHT = 56;

export function FloatingWatchPanel({ visible, onClose, standalone = false, hudMode = false }: FloatingWatchPanelProps) {
  const [mode, setMode] = useState<WatchMode>("symbols");
  const [collapsed, setCollapsed] = useState(
    () => !standalone && window.localStorage.getItem(COLLAPSED_STORAGE_KEY) === "1"
  );
  const [compactStrip, setCompactStrip] = useState(
    () => hudMode && typeof window !== "undefined" && window.innerHeight <= HUD_COMPACT_MAX_HEIGHT
  );
  const [position, setPosition] = useState<SavedPosition | null>(loadPosition);
  const [settings, setSettings] = useState<FloatingWatchSettings>(emptySettings);
  const [presets, setPresets] = useState<PairSpreadPreset[]>([]);
  const [instruments, setInstruments] = useState<Record<string, InstrumentState>>({});
  const [pairs, setPairs] = useState<Record<string, PairState>>({});
  const [astroPairs, setAstroPairs] = useState<AstroPairStatus[]>([]);
  const [astroInstruments, setAstroInstruments] = useState<Record<string, InstrumentState>>({});
  const [accountPositions, setAccountPositions] = useState<AccountPositionSnapshot | null>(null);
  const [accountPositionError, setAccountPositionError] = useState("");
  const [managingHiddenPositions, setManagingHiddenPositions] = useState(false);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState("");
  const [astroError, setAstroError] = useState("");
  const [removing, setRemoving] = useState("");
  const [positionMutation, setPositionMutation] = useState("");
  const [showDustPositions, setShowDustPositions] = useState(
    () => window.localStorage.getItem(SHOW_DUST_POSITIONS_STORAGE_KEY) === "1"
  );
  const panelRef = useRef<HTMLElement | null>(null);
  const refreshQueue = useRef<Promise<void>>(Promise.resolve());
  const astroAuthBlocked = useRef<boolean | null>(null);
  const astroRequestSequence = useRef(0);
  const lastRefreshMode = useRef<WatchMode>(mode);

  const refresh = useCallback((requestedMode: WatchMode, retryAstroAuth = false): Promise<void> => {
    const run = async () => {
      setLoading(true);
      try {
        // Reset inside the queue so an in-flight rejection cannot cancel an explicit retry.
        if (retryAstroAuth || requestedMode !== lastRefreshMode.current) {
          astroAuthBlocked.current = null;
        }
        lastRefreshMode.current = requestedMode;
        const astroRequestId = astroAuthBlocked.current === null ? ++astroRequestSequence.current : null;
        const astroResultPromise = astroRequestId !== null
          ? listAstroPairs()
            .then((items) => ({ items, error: "" }))
            .catch((caught) => {
              // Settings can fail first and release the queue while this request is still pending.
              if (astroRequestId !== astroRequestSequence.current) return null;
              if (isAuthenticationError(caught)) {
                astroAuthBlocked.current = true;
              }
              return {
                items: null,
                error: caught instanceof Error ? caught.message : String(caught)
              };
            })
          : null;
        const nextSettings = await getFloatingWatchSettings();
        setSettings(nextSettings);
        if (requestedMode === "symbols") {
          const instrumentEntries = await mapWithConcurrency(
            nextSettings.symbols,
            3,
            async (symbol): Promise<[string, InstrumentState]> => {
              try {
                return [symbol, { result: await lookupInstrument(symbol), error: "" }];
              } catch (caught) {
                return [symbol, { result: null, error: caught instanceof Error ? caught.message : String(caught) }];
              }
            }
          );
          setInstruments(Object.fromEntries(instrumentEntries));
        } else if (requestedMode === "pairs") {
          const allPresets = await listPairSpreadPresets();
          const watchedPresets = nextSettings.pair_ids
            .map((id) => allPresets.find((preset) => preset.id === id))
            .filter((preset): preset is PairSpreadPreset => Boolean(preset));
          const pairEntries = await mapWithConcurrency(
            watchedPresets,
            3,
            async (preset): Promise<[string, PairState]> => {
              try {
                const result = await queryPairSpread({
                  leg1_exchange: preset.leg1_exchange,
                  leg1_market_type: preset.leg1_market_type,
                  leg1_dex: preset.leg1_dex || undefined,
                  leg1_symbol: preset.leg1_symbol,
                  leg2_exchange: preset.leg2_exchange,
                  leg2_market_type: preset.leg2_market_type,
                  leg2_dex: preset.leg2_dex || undefined,
                  leg2_symbol: preset.leg2_symbol,
                  leg2_multiplier: preset.leg2_multiplier,
                  hours: 1,
                  interval_seconds: 5,
                  include_current: true,
                  include_series: false
                });
                return [preset.id, { result, error: "" }];
              } catch (caught) {
                return [preset.id, { result: null, error: caught instanceof Error ? caught.message : String(caught) }];
              }
            }
          );
          setPresets(watchedPresets);
          setPairs(Object.fromEntries(pairEntries));
        } else if (requestedMode === "positions") {
          try {
            setAccountPositions(await listAccountPositions());
            setAccountPositionError("");
          } catch (caught) {
            setAccountPositionError(caught instanceof Error ? caught.message : String(caught));
          }
        }
        const astroResult = await astroResultPromise;
        if (astroRequestId === astroRequestSequence.current && astroResult?.items) {
          setAstroPairs(astroResult.items);
          if (requestedMode === "astro") {
            const legs = Array.from(new Map(
              astroResult.items
                .filter((pair) => pair.status === true)
                .flatMap((pair) => astroLegs(pair) ?? [])
                .map((leg): [string, AstroLeg] => [astroInstrumentKey(leg), leg])
            ).values());
            const instrumentEntries = await mapWithConcurrency(
              legs,
              3,
              async (leg): Promise<[string, InstrumentState]> => {
                const key = astroInstrumentKey(leg);
                try {
                  return [key, {
                    result: await lookupInstrument(
                      leg.symbol,
                      leg.exchange === "hyperliquid" ? (leg.dex || undefined) : undefined
                    ),
                    error: ""
                  }];
                } catch (caught) {
                  return [key, {
                    result: null,
                    error: caught instanceof Error ? caught.message : String(caught)
                  }];
                }
              }
            );
            if (astroRequestId === astroRequestSequence.current) {
              setAstroInstruments(Object.fromEntries(instrumentEntries));
            }
          }
        }
        if (astroRequestId === astroRequestSequence.current && astroResult) setAstroError(astroResult.error);
        setError("");
      } catch (caught) {
        setError(caught instanceof Error ? caught.message : String(caught));
      } finally {
        setLoading(false);
      }
    };
    const queued = refreshQueue.current.catch(() => undefined).then(run);
    refreshQueue.current = queued;
    return queued;
  }, []);

  useEffect(() => {
    if (!hudMode) {
      setCompactStrip(false);
      return undefined;
    }
    // 向桌面端发出轻量被动能力信号，表示当前云端支持 34px 真实可见紧凑布局
    document.title = HUD_READY_TITLE;
    const syncCompact = () => setCompactStrip(window.innerHeight <= HUD_COMPACT_MAX_HEIGHT);
    syncCompact();
    window.addEventListener("resize", syncCompact);
    return () => window.removeEventListener("resize", syncCompact);
  }, [hudMode]);

  useEffect(() => {
    if (!visible || collapsed) return undefined;
    let stopped = false;
    let timer: number | undefined;
    let pollSeq = 0;
    const clear = () => {
      if (timer !== undefined) {
        window.clearTimeout(timer);
        timer = undefined;
      }
    };
    const poll = async (skipWhenHidden = false) => {
      const seq = ++pollSeq;
      clear();
      if (stopped || (skipWhenHidden && isPageHidden())) return;
      await refresh(mode);
      if (!stopped && seq === pollSeq && !isPageHidden()) {
        timer = window.setTimeout(() => void poll(true), REFRESH_INTERVAL_MS);
      }
    };
    if (!isPageHidden()) {
      void poll();
    }
    const onVisibilityChange = () => {
      if (isPageHidden()) {
        pollSeq += 1;
        clear();
      } else {
        void poll();
      }
    };
    document.addEventListener("visibilitychange", onVisibilityChange);
    return () => {
      document.removeEventListener("visibilitychange", onVisibilityChange);
      stopped = true;
      pollSeq += 1;
      clear();
    };
  }, [collapsed, mode, refresh, visible]);

  useEffect(() => {
    const handleUpdate = (event: Event) => {
      const updated = (event as CustomEvent<FloatingWatchSettings>).detail;
      if (updated) {
        setSettings({
          ...updated,
          hidden_positions: Array.isArray(updated.hidden_positions) ? updated.hidden_positions : []
        });
      }
      if (!standalone) {
        setCollapsed(false);
        window.localStorage.setItem(COLLAPSED_STORAGE_KEY, "0");
      }
      if (visible) void refresh(mode);
    };
    window.addEventListener(FLOATING_WATCH_UPDATED_EVENT, handleUpdate);
    return () => window.removeEventListener(FLOATING_WATCH_UPDATED_EVENT, handleUpdate);
  }, [mode, refresh, standalone, visible]);

  useEffect(() => {
    if (!visible || standalone || !position) return undefined;
    const keepPanelInViewport = () => {
      if (window.innerWidth <= 600) return;
      const panel = panelRef.current;
      if (!panel) return;
      setPosition((current) => {
        if (!current) return current;
        const bounds = panel.getBoundingClientRect();
        const next = clampPosition(current, bounds.width, bounds.height);
        if (next.left === current.left && next.top === current.top) return current;
        window.localStorage.setItem(POSITION_STORAGE_KEY, JSON.stringify(next));
        return next;
      });
    };
    keepPanelInViewport();
    window.addEventListener("resize", keepPanelInViewport);
    return () => window.removeEventListener("resize", keepPanelInViewport);
  }, [collapsed, position, standalone, visible]);

  const missingPairIds = useMemo(
    () => settings.pair_ids.filter((id) => !presets.some((preset) => preset.id === id)),
    [presets, settings.pair_ids]
  );
  const runningAstroPairs = useMemo(
    () => astroPairs.filter((pair) => pair.status === true),
    [astroPairs]
  );
  const tradingAstroPairs = useMemo(
    () => runningAstroPairs.filter(astroHasPosition),
    [runningAstroPairs]
  );
  const tradingSymbols = useMemo(
    () => new Set(
      tradingAstroPairs.flatMap((pair) => astroLegs(pair)?.map((leg) => leg.symbol) ?? [])
    ),
    [tradingAstroPairs]
  );
  const hiddenPositions = settings.hidden_positions ?? [];
  const hiddenPositionIds = useMemo(
    () => new Set(hiddenPositions.map((accountPosition) => accountPosition.id)),
    [hiddenPositions]
  );
  const unhiddenAccountPositions = useMemo(
    () => (accountPositions?.positions ?? []).filter((item) => !hiddenPositionIds.has(item.id)),
    [accountPositions, hiddenPositionIds]
  );
  const dustAccountPositions = useMemo(
    () => unhiddenAccountPositions.filter(
      (item) => item.notional_usdt !== null
        && item.notional_usdt < MIN_VISIBLE_POSITION_NOTIONAL_USDT
    ),
    [unhiddenAccountPositions]
  );
  const visibleAccountPositions = useMemo(
    () => showDustPositions
      ? unhiddenAccountPositions
      : unhiddenAccountPositions.filter(
        (item) => item.notional_usdt === null
          || item.notional_usdt >= MIN_VISIBLE_POSITION_NOTIONAL_USDT
      ),
    [showDustPositions, unhiddenAccountPositions]
  );
  const positionIssueAccounts = useMemo(
    () => (accountPositions?.accounts ?? []).filter(
      (account) => ["permission_denied", "error", "stale"].includes(account.state)
    ),
    [accountPositions]
  );
  const configuredPositionAccounts = useMemo(
    () => (accountPositions?.accounts ?? []).filter((account) => account.configured),
    [accountPositions]
  );
  const configuredPositionAccountCount = useMemo(
    () => new Set(configuredPositionAccounts.map((account) => account.account_id)).size,
    [configuredPositionAccounts]
  );
  const positionAccountCount = useMemo(
    () => new Set((accountPositions?.accounts ?? []).map((account) => account.account_id)).size,
    [accountPositions]
  );

  // 必须位于条件 return 之前以保证每次渲染 Hook 调用顺序一致
  const hudStripItems = useMemo(() => {
    if (!visible || !hudMode || !compactStrip) return [];
    if (mode === "symbols") {
      const items = settings.symbols.slice(0, 2).map((symbol) => {
        const st = instruments[symbol];
        const bestSpread = st?.result?.spreads.length
          ? Math.max(...st.result.spreads.map((s) => s.executable_spread_pct))
          : null;
        return {
          key: `sym:${symbol}`,
          label: symbol.replace(/USDT$/, ""),
          value: st?.error ? "异常" : signedPct(bestSpread),
          tone: tone(bestSpread),
          rawAbs: typeof bestSpread === "number" && Number.isFinite(bestSpread) ? Math.abs(bestSpread) : 0,
          onClick: () => openInstrument(symbol, standalone)
        };
      });
      const maxAbs = Math.max(0.5, ...items.map((i) => i.rawAbs));
      return items.map((i) => ({ ...i, ratio: clampBarRatio(i.rawAbs, maxAbs, 0.22) }));
    }
    if (mode === "pairs") {
      const items = presets.slice(0, 2).map((preset) => {
        const st = pairs[preset.id];
        const current = st?.result?.current;
        const spread = current?.open_spread_pct ?? current?.spread_pct ?? null;
        return {
          key: `pair:${preset.id}`,
          label: `${preset.leg1_symbol.replace(/USDT$/, "")}/${preset.leg2_symbol.replace(/USDT$/, "")}`,
          value: st?.error ? "异常" : signedPct(spread),
          tone: tone(spread),
          rawAbs: typeof spread === "number" && Number.isFinite(spread) ? Math.abs(spread) : 0,
          onClick: () => openPair(preset, standalone)
        };
      });
      const maxAbs = Math.max(0.5, ...items.map((i) => i.rawAbs));
      return items.map((i) => ({ ...i, ratio: clampBarRatio(i.rawAbs, maxAbs, 0.22) }));
    }
    if (mode === "astro") {
      const ordered = [...tradingAstroPairs, ...runningAstroPairs.filter((p) => !astroHasPosition(p))];
      const items = ordered.slice(0, 2).map((pair, idx) => {
        const live = astroMetrics(pair, astroInstruments);
        const ratioMode = pair.type?.trim().toUpperCase().endsWith("R") === true;
        const route = astroNavigationRoute(pair, astroInstruments);
        const label = (pair.name || "Astro").split(/\s+/)[0].slice(0, 10);
        const value = live.value ? astroSpreadMetric(live.value.openMetric) : "刷新中";
        const rawAbs = live.value && Number.isFinite(live.value.openMetric) ? Math.abs(live.value.openMetric) : 0;
        return {
          key: `astro:${pair.id || idx}`,
          label,
          value,
          tone: live.value && !ratioMode ? tone(live.value.openMetric) : "neutral",
          rawAbs,
          onClick: () => {
            if (route) openAstroPair(route, standalone);
          }
        };
      });
      const maxAbs = Math.max(0.5, ...items.map((i) => i.rawAbs));
      return items.map((i) => ({ ...i, ratio: clampBarRatio(i.rawAbs, maxAbs, 0.28) }));
    }
    if (visibleAccountPositions.length === 0) return [];
    const first = visibleAccountPositions[0];
    const hasTotalPnl = visibleAccountPositions.some(
      (item) => typeof item.unrealized_pnl_usdt === "number" && Number.isFinite(item.unrealized_pnl_usdt)
    );
    const totalPnl = visibleAccountPositions.reduce(
      (sum, item) => sum + (typeof item.unrealized_pnl_usdt === "number" && Number.isFinite(item.unrealized_pnl_usdt) ? item.unrealized_pnl_usdt : 0),
      0
    );
    return [
      {
        key: "pos:count",
        label: "持仓",
        value: `${visibleAccountPositions.length} 笔`,
        tone: "neutral" as const,
        ratio: Math.min(1, Math.max(0.25, visibleAccountPositions.length / 6)),
        onClick: undefined
      },
      hasTotalPnl
        ? {
          key: "pos:total-pnl",
          label: "总盈亏",
          value: positionPnl(totalPnl),
          tone: tone(totalPnl),
          ratio: 0.68,
          onClick: undefined
        }
        : {
          key: `pos:${first.id}`,
          label: first.symbol.replace(/USDT$/, ""),
          value: first.side === "long" ? "多" : "空",
          tone: first.side === "long" ? ("positive" as const) : ("negative" as const),
          ratio: 0.68,
          onClick: () => openInstrument(first.symbol, standalone)
        }
    ];
  }, [
    astroInstruments,
    compactStrip,
    hudMode,
    instruments,
    mode,
    pairs,
    presets,
    runningAstroPairs,
    settings.symbols,
    standalone,
    tradingAstroPairs,
    visible,
    visibleAccountPositions
  ]);

  const hudOverview = useMemo(() => {
    if (!visible || !hudMode) return null;

    // 严格仅从当前活跃 mode 计算顶部实时双指标与能量条基准，绝不混用未刷新模式的过期或已失败缓存
    const symbolScores = settings.symbols.map((symbol) => {
      const st = instruments[symbol];
      if (!st || st.error || !st.result?.spreads.length) return null;
      return Math.max(...st.result.spreads.map((s) => s.executable_spread_pct));
    });
    const validSymbolSpreads = symbolScores.filter((v): v is number => typeof v === "number" && Number.isFinite(v));
    const maxSymbolAbs = Math.max(0.05, ...validSymbolSpreads.map((v) => Math.abs(v)));
    let topSymbolIdx = -1;
    let topSymbolAbs = -1;
    symbolScores.forEach((v, i) => {
      if (typeof v === "number" && Number.isFinite(v) && Math.abs(v) > topSymbolAbs) {
        topSymbolAbs = Math.abs(v);
        topSymbolIdx = i;
      }
    });

    const pairScores = presets.map((preset) => {
      const st = pairs[preset.id];
      if (!st || st.error) return null;
      const cur = st.result?.current;
      const val = cur?.open_spread_pct ?? cur?.spread_pct ?? null;
      return typeof val === "number" && Number.isFinite(val) ? val : null;
    });
    const validPairSpreads = pairScores.filter((v): v is number => v !== null);
    const maxPairAbs = Math.max(0.05, ...validPairSpreads.map((v) => Math.abs(v)));
    let topPairIdx = -1;
    let topPairAbs = -1;
    pairScores.forEach((v, i) => {
      if (v !== null && Math.abs(v) > topPairAbs) {
        topPairAbs = Math.abs(v);
        topPairIdx = i;
      }
    });

    const astroScores = runningAstroPairs.map((pair) => {
      const pos = astroPositionMetrics(pair);
      const astroProfit = finiteNumber(pair.profit);
      const live = astroMetrics(pair, astroInstruments);
      const localProfit = astroProfit === null && live.value
        ? astroLocalProfitEstimate(pair, live.value, pos)
        : null;
      const est = astroProfit ?? localProfit?.value ?? null;
      return {
        est,
        score: est !== null ? Math.abs(est) : Math.max(pos.buyNotional, pos.sellNotional)
      };
    });
    const maxAstroAbs = Math.max(1, ...astroScores.map((s) => s.score));
    let topAstroIdx = -1;
    let topAstroScore = -1;
    astroScores.forEach((s, i) => {
      if (s.score > topAstroScore) {
        topAstroScore = s.score;
        topAstroIdx = i;
      }
    });

    const posScores = visibleAccountPositions.map((item) => Math.abs(item.unrealized_pnl_usdt ?? item.notional_usdt ?? 0));
    const maxPosAbs = Math.max(1, ...posScores);
    let topPosIdx = -1;
    let topPosScore = -1;
    posScores.forEach((s, i) => {
      if (s > topPosScore) {
        topPosScore = s;
        topPosIdx = i;
      }
    });

    let primary: { label: string; summary: string; ratio: number; tone: string };
    let secondary: { label: string; summary: string; ratio: number; tone: string };

    if (mode === "symbols") {
      const best = validSymbolSpreads.length ? Math.max(...validSymbolSpreads) : null;
      const tradingCount = settings.symbols.filter((s) => tradingSymbols.has(astroSymbol(s))).length;
      primary = error
        ? { label: "标的价差同步", summary: "同步异常 · 请刷新", ratio: 0.25, tone: "neg" }
        : best !== null
          ? {
            label: "最优标的价差",
            summary: `${signedPct(best)} · ${validSymbolSpreads.length}/${Math.max(1, settings.symbols.length)} 活跃`,
            ratio: Math.max(0.14, Math.min(1, Math.abs(best) / 0.8)),
            tone: best < 0 ? "neg" : "emerald"
          }
          : {
            label: "最优标的价差",
            summary: settings.symbols.length ? "等待刷新…" : "暂无关注标的",
            ratio: 0.16,
            tone: "emerald"
          };
      secondary = {
        label: "标的监控状态",
        summary: `${settings.symbols.length} 关注 · ${tradingCount} 交易中`,
        ratio: settings.symbols.length > 0
          ? Math.max(0.18, Math.min(1, validSymbolSpreads.length / settings.symbols.length))
          : 0.14,
        tone: "sky"
      };
    } else if (mode === "pairs") {
      const best = validPairSpreads.length ? Math.max(...validPairSpreads) : null;
      primary = error
        ? { label: "交易对价差同步", summary: "同步异常 · 请刷新", ratio: 0.25, tone: "neg" }
        : best !== null
          ? {
            label: "最优对价差",
            summary: `${signedPct(best)} · ${validPairSpreads.length}/${Math.max(1, presets.length)} 活跃`,
            ratio: Math.max(0.14, Math.min(1, Math.abs(best) / 0.8)),
            tone: best < 0 ? "neg" : "emerald"
          }
          : {
            label: "最优对价差",
            summary: presets.length ? "等待刷新…" : "暂无关注交易对",
            ratio: 0.16,
            tone: "emerald"
          };
      secondary = {
        label: "交易对覆盖",
        summary: `${presets.length} 组监控 · 10s 轮询`,
        ratio: presets.length > 0
          ? Math.max(0.18, Math.min(1, validPairSpreads.length / presets.length))
          : 0.14,
        tone: "sky"
      };
    } else if (mode === "astro") {
      const validEsts = astroScores.map((s) => s.est).filter((v): v is number => v !== null);
      const totalEst = validEsts.reduce((sum, v) => sum + v, 0);
      primary = astroError
        ? { label: "Astro 状态同步", summary: "读取失败 · 请检查", ratio: 0.25, tone: "neg" }
        : validEsts.length > 0
          ? {
            label: "Astro 预估盈亏",
            summary: `${astroProfitUsdt(totalEst)} · ${validEsts.length} 卡片`,
            ratio: Math.max(0.18, Math.min(1, Math.abs(totalEst) / 200)),
            tone: totalEst < 0 ? "neg" : "emerald"
          }
          : {
            label: "Astro 运行监控",
            summary: `${runningAstroPairs.length} 运行 · ${tradingAstroPairs.length} 持仓`,
            ratio: runningAstroPairs.length > 0 ? 0.45 : 0.16,
            tone: "emerald"
          };
      secondary = {
        label: "策略持仓占比",
        summary: `${tradingAstroPairs.length}/${Math.max(1, runningAstroPairs.length)} 持仓中`,
        ratio: runningAstroPairs.length > 0
          ? Math.max(0.16, Math.min(1, tradingAstroPairs.length / runningAstroPairs.length))
          : 0.14,
        tone: "sky"
      };
    } else {
      const hasPosPnl = visibleAccountPositions.some(
        (item) => typeof item.unrealized_pnl_usdt === "number" && Number.isFinite(item.unrealized_pnl_usdt)
      );
      const totalPosPnl = visibleAccountPositions.reduce(
        (sum, item) => sum + (typeof item.unrealized_pnl_usdt === "number" && Number.isFinite(item.unrealized_pnl_usdt) ? item.unrealized_pnl_usdt : 0),
        0
      );
      const totalNotional = visibleAccountPositions.reduce(
        (sum, item) => sum + (typeof item.notional_usdt === "number" && Number.isFinite(item.notional_usdt) ? Math.abs(item.notional_usdt) : 0),
        0
      );
      primary = accountPositionError
        ? { label: "账户持仓同步", summary: "读取失败 · 请检查", ratio: 0.25, tone: "neg" }
        : visibleAccountPositions.length > 0
          ? {
            label: "账户实时总盈亏",
            summary: `${hasPosPnl ? positionPnl(totalPosPnl) : "同步中"} · ${visibleAccountPositions.length} 笔`,
            ratio: Math.max(0.18, Math.min(1, hasPosPnl ? Math.abs(totalPosPnl) / 250 : 0.35)),
            tone: hasPosPnl && totalPosPnl < 0 ? "neg" : "emerald"
          }
          : {
            label: "账户实时总盈亏",
            summary: "当前无可见持仓",
            ratio: 0.14,
            tone: "emerald"
          };
      secondary = {
        label: "可见名义仓位",
        summary: `${astroPositionUsdt(totalNotional)} · ${configuredPositionAccountCount}/${positionAccountCount} 账户`,
        ratio: positionAccountCount > 0
          ? Math.max(0.16, Math.min(1, configuredPositionAccountCount / positionAccountCount))
          : 0.14,
        tone: "sky"
      };
    }

    return {
      primary,
      secondary,
      maxSymbolAbs,
      topSymbolIdx,
      maxPairAbs,
      topPairIdx,
      maxPosAbs,
      topPosIdx,
      maxAstroAbs,
      topAstroIdx
    };
  }, [
    accountPositionError,
    astroError,
    astroInstruments,
    configuredPositionAccountCount,
    error,
    hudMode,
    instruments,
    mode,
    pairs,
    positionAccountCount,
    presets,
    runningAstroPairs,
    settings.symbols,
    tradingAstroPairs.length,
    tradingSymbols,
    visible,
    visibleAccountPositions
  ]);

  if (!visible) return null;

  const panelStyle: CSSProperties | undefined = !standalone && position
    ? { left: position.left, top: position.top, right: "auto", bottom: "auto" }
    : undefined;

  const startDrag = (event: ReactPointerEvent<HTMLDivElement>) => {
    if (standalone) return;
    if ((event.target as HTMLElement).closest("button")) return;
    if (window.innerWidth <= 600) return;
    const panel = event.currentTarget.closest<HTMLElement>(".floating-watch-panel");
    if (!panel) return;
    const bounds = panel.getBoundingClientRect();
    const offsetX = event.clientX - bounds.left;
    const offsetY = event.clientY - bounds.top;
    const move = (pointerEvent: PointerEvent) => {
      setPosition(clampPosition(
        { left: pointerEvent.clientX - offsetX, top: pointerEvent.clientY - offsetY },
        bounds.width,
        bounds.height
      ));
    };
    const stop = (pointerEvent: PointerEvent) => {
      move(pointerEvent);
      window.removeEventListener("pointermove", move);
      window.removeEventListener("pointerup", stop);
      const next = clampPosition(
        { left: pointerEvent.clientX - offsetX, top: pointerEvent.clientY - offsetY },
        bounds.width,
        bounds.height
      );
      window.localStorage.setItem(POSITION_STORAGE_KEY, JSON.stringify(next));
    };
    window.addEventListener("pointermove", move);
    window.addEventListener("pointerup", stop);
  };

  const setPanelCollapsed = (next: boolean) => {
    setCollapsed(next);
    window.localStorage.setItem(COLLAPSED_STORAGE_KEY, next ? "1" : "0");
  };

  const toggleDustPositions = () => {
    setShowDustPositions((current) => {
      const next = !current;
      window.localStorage.setItem(SHOW_DUST_POSITIONS_STORAGE_KEY, next ? "1" : "0");
      return next;
    });
  };

  const openStandaloneWindow = () => {
    const url = new URL(window.location.href);
    url.search = "";
    url.hash = "";
    url.searchParams.set(STANDALONE_QUERY_PARAM, STANDALONE_QUERY_VALUE);
    const width = 420;
    const height = Math.max(420, Math.min(720, window.screen.availHeight - 80));
    const left = Math.max(0, window.screen.availWidth - width - 24);
    const top = Math.max(0, Math.min(64, window.screen.availHeight - height));
    const popup = window.open(
      url.toString(),
      STANDALONE_WINDOW_NAME,
      `popup=yes,width=${width},height=${height},left=${left},top=${top},resizable=yes,scrollbars=no`
    );
    if (!popup) {
      setError("浏览器拦截了独立窗口，请允许本站打开弹出窗口。");
      return;
    }
    popup.focus();
    onClose();
  };

  const removeSymbol = async (symbol: string) => {
    setRemoving(`symbol:${symbol}`);
    try {
      const next = await removeFloatingWatchSymbol(symbol);
      setSettings((current) => ({
        ...next,
        hidden_positions: Array.isArray(next.hidden_positions)
          ? next.hidden_positions
          : current.hidden_positions ?? []
      }));
      setInstruments((current) => {
        const copy = { ...current };
        delete copy[symbol];
        return copy;
      });
      setError("");
    } catch (caught) {
      setError(caught instanceof Error ? caught.message : String(caught));
    } finally {
      setRemoving("");
    }
  };

  const removePair = async (pairId: string) => {
    setRemoving(`pair:${pairId}`);
    try {
      const next = await removeFloatingWatchPair(pairId);
      setSettings((current) => ({
        ...next,
        hidden_positions: Array.isArray(next.hidden_positions)
          ? next.hidden_positions
          : current.hidden_positions ?? []
      }));
      setPresets((current) => current.filter((preset) => preset.id !== pairId));
      setError("");
    } catch (caught) {
      setError(caught instanceof Error ? caught.message : String(caught));
    } finally {
      setRemoving("");
    }
  };

  const changePositionVisibility = async (
    action: "add" | "remove",
    accountPosition: AccountPositionIdentity
  ) => {
    setPositionMutation(accountPosition.id);
    try {
      const next = await mutateFloatingWatchPosition(action, accountPosition);
      setSettings({
        ...next,
        hidden_positions: Array.isArray(next.hidden_positions) ? next.hidden_positions : []
      });
      setError("");
    } catch (caught) {
      setError(caught instanceof Error ? caught.message : String(caught));
    } finally {
      setPositionMutation("");
    }
  };

  if (hudMode && compactStrip) {
    const activeModeError = error
      || (mode === "astro" ? astroError : mode === "positions" ? accountPositionError : "");
    return (
      <div className="floating-watch-hud-strip" role="region" aria-label="盯盘实时胶囊">
        {activeModeError ? (
          <span className="hud-strip-msg hud-strip-warn">● 行情异常 · 悬停展开查看</span>
        ) : hudStripItems.length === 0 ? (
          <span className="hud-strip-msg">{loading ? "● 同步行情中…" : "● taoli1 · 暂无关注"}</span>
        ) : (
          hudStripItems.map((item, idx) => (
            <button
              key={item.key}
              type="button"
              className={`hud-strip-item hud-strip-tone-${item.tone}${idx > 0 ? " hud-strip-sep" : ""}`}
              onClick={item.onClick}
              disabled={!item.onClick}
            >
              <span className="hud-strip-top">
                <span className="hud-strip-left">
                  <span className="hud-strip-dot" aria-hidden="true" />
                  <span className="hud-strip-label">{item.label}</span>
                </span>
                <span className="hud-strip-val">{item.value}</span>
              </span>
              <span className="hud-strip-track" aria-hidden="true">
                <span
                  className="hud-strip-fill"
                  style={{ width: `${Math.round(item.ratio * 100)}%` }}
                />
              </span>
            </button>
          ))
        )}
      </div>
    );
  }

  return (
    <aside
      ref={panelRef}
      className={`floating-watch-panel${collapsed ? " floating-watch-panel-collapsed" : ""}${standalone ? " floating-watch-panel-standalone" : ""}${hudMode ? " floating-watch-hud-panel" : ""}`}
      style={panelStyle}
      aria-label={standalone ? "独立关注窗口" : "关注浮窗"}
    >
      {!hudMode ? (
      <div className="floating-watch-header" onPointerDown={startDrag}>
        {!standalone ? <span className="floating-watch-drag" aria-hidden="true"><DragOutlined /></span> : null}
        <PushpinOutlined />
        <Typography.Text strong>关注行情</Typography.Text>
        <Tag>{settings.symbols.length + settings.pair_ids.length}</Tag>
        <span className="floating-watch-header-actions">
          {!collapsed ? (
            <Tooltip title="立即刷新">
              <Button aria-label="刷新关注行情" type="text" size="small" icon={<ReloadOutlined spin={loading} />} onClick={() => void refresh(mode, true)} />
            </Tooltip>
          ) : null}
          {!standalone ? (
            <Tooltip title="打开独立窗口">
              <Button
                aria-label="打开独立关注窗口"
                type="text"
                size="small"
                icon={<ExportOutlined />}
                onClick={openStandaloneWindow}
              />
            </Tooltip>
          ) : null}
          {!standalone ? (
            <Tooltip title={collapsed ? "展开" : "收起"}>
              <Button
                aria-label={collapsed ? "展开关注浮窗" : "收起关注浮窗"}
                type="text"
                size="small"
                icon={collapsed ? <LineChartOutlined /> : <MinusOutlined />}
                onClick={() => setPanelCollapsed(!collapsed)}
              />
            </Tooltip>
          ) : null}
          <Tooltip title={standalone ? "关闭窗口" : "隐藏"}>
            <Button
              aria-label={standalone ? "关闭独立关注窗口" : "隐藏关注浮窗"}
              type="text"
              size="small"
              icon={<CloseOutlined />}
              onClick={onClose}
            />
          </Tooltip>
        </span>
      </div>
      ) : null}
      {!collapsed ? (
        <div className="floating-watch-body">
          {hudMode && hudOverview ? (
            <div className="floating-watch-hud-overview" aria-label="盯盘实时概览">
              <div className="hud-meter-block">
                <div className="hud-meter-head">
                  <span className="hud-meter-title">
                    <span className={`hud-meter-dot hud-meter-dot-${hudOverview.primary.tone}`} aria-hidden="true" />
                    <span>{hudOverview.primary.label}</span>
                  </span>
                  <span className={`hud-meter-summary hud-meter-summary-${hudOverview.primary.tone}`}>
                    {hudOverview.primary.summary}
                  </span>
                </div>
                <div className="hud-meter-track" aria-hidden="true">
                  <div
                    className={`hud-meter-fill hud-meter-fill-${hudOverview.primary.tone}`}
                    style={{ width: `${Math.round(hudOverview.primary.ratio * 100)}%` }}
                  />
                </div>
              </div>
              <div className="hud-meter-block">
                <div className="hud-meter-head">
                  <span className="hud-meter-title">
                    <span className={`hud-meter-dot hud-meter-dot-${hudOverview.secondary.tone}`} aria-hidden="true" />
                    <span>{hudOverview.secondary.label}</span>
                  </span>
                  <span className={`hud-meter-summary hud-meter-summary-${hudOverview.secondary.tone}`}>
                    {hudOverview.secondary.summary}
                  </span>
                </div>
                <div className="hud-meter-track" aria-hidden="true">
                  <div
                    className={`hud-meter-fill hud-meter-fill-${hudOverview.secondary.tone}`}
                    style={{ width: `${Math.round(hudOverview.secondary.ratio * 100)}%` }}
                  />
                </div>
              </div>
            </div>
          ) : null}
          <Segmented
            block
            size="small"
            value={mode}
            options={[
              { label: `标的 ${settings.symbols.length}`, value: "symbols" },
              { label: `交易对 ${settings.pair_ids.length}`, value: "pairs" },
              {
                label: `Astro ${runningAstroPairs.length}${tradingAstroPairs.length ? ` · ${tradingAstroPairs.length} 持仓` : ""}`,
                value: "astro"
              },
              { label: `持仓 ${visibleAccountPositions.length}`, value: "positions" }
            ]}
            onChange={(value) => setMode(value as WatchMode)}
          />
          {error ? <Alert type="warning" showIcon message={error} /> : null}
          {mode === "astro" && astroError ? <Alert type="warning" showIcon message={`Astro 卡片读取失败：${astroError}`} /> : null}
          {mode === "positions" && accountPositionError ? (
            <Alert type="warning" showIcon message={`账户持仓读取失败：${accountPositionError}`} />
          ) : null}
          {loading && (
            (mode === "symbols" && settings.symbols.length === 0)
            || (mode === "pairs" && settings.pair_ids.length === 0)
            || (mode === "astro" && runningAstroPairs.length === 0)
            || (mode === "positions" && accountPositions === null)
          ) ? <Spin className="floating-watch-loading" /> : null}
          {mode === "symbols" ? (
            <div className="floating-watch-list">
              {settings.symbols.map((symbol, idx) => {
                const state = instruments[symbol];
                const range = instrumentPriceRange(state?.result ?? null);
                const isTrading = tradingSymbols.has(astroSymbol(symbol));
                const bestSpread = state?.result?.spreads.length
                  ? Math.max(...state.result.spreads.map((spread) => spread.executable_spread_pct))
                  : null;
                const spreadTone = tone(bestSpread);
                const hudRowStyle = hudMode && hudOverview
                  ? ({
                    "--hud-bar-pct": `${Math.round(clampBarRatio(bestSpread ?? 0, hudOverview.maxSymbolAbs, 0.12) * 100)}%`
                  } as CSSProperties)
                  : undefined;
                return (
                  <div
                    className={`floating-watch-row${isTrading ? " floating-watch-row-trading" : ""}${hudMode ? ` floating-watch-hud-energy hud-energy-${spreadTone}${hudOverview?.topSymbolIdx === idx ? " is-top" : ""}` : ""}`}
                    style={hudRowStyle}
                    key={symbol}
                  >
                    <button className="floating-watch-row-main" type="button" onClick={() => openInstrument(symbol, standalone)}>
                      <span className="floating-watch-row-title floating-watch-symbol-title">
                        {hudMode ? <span className="hud-rank" aria-hidden="true">{idx + 1}.</span> : null}
                        <span>{symbol.replace(/USDT$/, "")}</span>
                        {isTrading ? (
                          <span className="floating-watch-trading-status">
                            <span className="floating-watch-trading-dot" aria-hidden="true" />
                            交易中
                          </span>
                        ) : null}
                      </span>
                      <span className="floating-watch-row-sub">{range ? `${price(range.min)} - ${price(range.max)}` : state?.error || "等待刷新"}</span>
                      <span className={`floating-watch-value floating-watch-value-${spreadTone}`}>{signedPct(bestSpread)}</span>
                    </button>
                    <Tooltip title="取消关注">
                      <Button
                        aria-label={`取消关注标的 ${symbol}`}
                        type="text"
                        size="small"
                        danger
                        icon={<DeleteOutlined />}
                        loading={removing === `symbol:${symbol}`}
                        onClick={() => void removeSymbol(symbol)}
                      />
                    </Tooltip>
                  </div>
                );
              })}
              {!loading && settings.symbols.length === 0 ? <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description="还没有关注标的" /> : null}
            </div>
          ) : mode === "pairs" ? (
            <div className="floating-watch-list">
              {presets.map((preset, idx) => {
                const state = pairs[preset.id];
                const current = state?.result?.current;
                const spread = current?.open_spread_pct ?? current?.spread_pct ?? null;
                const spreadTone = tone(spread);
                const hudRowStyle = hudMode && hudOverview
                  ? ({
                    "--hud-bar-pct": `${Math.round(clampBarRatio(spread ?? 0, hudOverview.maxPairAbs, 0.12) * 100)}%`
                  } as CSSProperties)
                  : undefined;
                return (
                  <div
                    className={`floating-watch-row floating-watch-pair-row${hudMode ? ` floating-watch-hud-energy hud-energy-${spreadTone}${hudOverview?.topPairIdx === idx ? " is-top" : ""}` : ""}`}
                    style={hudRowStyle}
                    key={preset.id}
                  >
                    <button className="floating-watch-row-main" type="button" onClick={() => openPair(preset, standalone)}>
                      <span className="floating-watch-row-title">
                        {hudMode ? <span className="hud-rank" aria-hidden="true">{idx + 1}. </span> : null}
                        {preset.leg1_symbol.replace(/USDT$/, "")} / {preset.leg2_symbol.replace(/USDT$/, "")}
                      </span>
                      <span className="floating-watch-row-sub">{pairLegLabel(preset, 1)} {price(current?.leg1.price)} → {pairLegLabel(preset, 2)} {price(current?.leg2.price)}</span>
                      <span className={`floating-watch-value floating-watch-value-${spreadTone}`}>{state?.error ? "异常" : signedPct(spread)}</span>
                    </button>
                    <Tooltip title="取消关注">
                      <Button
                        aria-label={`取消关注交易对 ${preset.id}`}
                        type="text"
                        size="small"
                        danger
                        icon={<DeleteOutlined />}
                        loading={removing === `pair:${preset.id}`}
                        onClick={() => void removePair(preset.id)}
                      />
                    </Tooltip>
                  </div>
                );
              })}
              {missingPairIds.map((pairId) => (
                <div className="floating-watch-row floating-watch-missing-row" key={pairId}>
                  <div className="floating-watch-row-main">
                    <span className="floating-watch-row-title">已删除的交易对</span>
                    <span className="floating-watch-row-sub">保存配置不存在，请移出浮窗</span>
                  </div>
                  <Button aria-label={`取消关注交易对 ${pairId}`} type="text" size="small" danger icon={<DeleteOutlined />} onClick={() => void removePair(pairId)} />
                </div>
              ))}
              {!loading && settings.pair_ids.length === 0 ? <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description="还没有关注交易对" /> : null}
            </div>
          ) : mode === "astro" ? (
            <div className="floating-watch-list">
              {runningAstroPairs.map((pair, index) => {
                const runtime = astroRuntimeState(pair);
                const astroProfit = finiteNumber(pair.profit);
                const realizedProfit = astroRealizedProfit(pair);
                const hasPosition = astroHasPosition(pair);
                const position = astroPositionMetrics(pair);
                const live = astroMetrics(pair, astroInstruments);
                const localProfit = astroProfit === null && live.value
                  ? astroLocalProfitEstimate(pair, live.value, position)
                  : null;
                const estimatedProfit = astroProfit ?? localProfit?.value ?? null;
                const profitTone = tone(estimatedProfit);
                const ratioMode = pair.type?.trim().toUpperCase().endsWith("R") === true;
                const navigationRoute = astroNavigationRoute(pair, astroInstruments);
                const astroScore = estimatedProfit !== null ? Math.abs(estimatedProfit) : Math.max(position.buyNotional, position.sellNotional);
                const astroEnergyTone = profitTone === "negative" ? "negative" : "sky";
                const astroStyle = hudMode && hudOverview
                  ? ({
                    "--hud-bar-pct": `${Math.round(clampBarRatio(astroScore, hudOverview.maxAstroAbs, 0.14) * 100)}%`
                  } as CSSProperties)
                  : undefined;
                return (
                  <div
                    className={`floating-watch-row floating-watch-astro-row${hudMode ? ` floating-watch-hud-energy hud-energy-${astroEnergyTone}${hudOverview?.topAstroIdx === index ? " is-top" : ""}` : ""}`}
                    style={astroStyle}
                    key={pair.id || `${pair.name || "astro"}-${index}`}
                  >
                    <div className="floating-watch-row-main floating-watch-astro-row-main">
                      <span className="floating-watch-row-title floating-watch-astro-title" title={pair.name || "未命名卡片"}>
                        <button
                          className="floating-watch-astro-link"
                          type="button"
                          aria-label={`打开 Astro 交易对 ${pair.name || "未命名卡片"} 的价差查询`}
                          title={navigationRoute ? "打开价差查询" : "等待双方市场信息后可打开价差查询"}
                          disabled={!navigationRoute}
                          onClick={() => navigationRoute && openAstroPair(navigationRoute, standalone)}
                        >
                          <span>{pair.name || "未命名卡片"}</span>
                          <LineChartOutlined aria-hidden="true" />
                        </button>
                        <span className="floating-watch-astro-type">{pair.type || "-"}</span>
                      </span>
                      <span className={`floating-watch-value floating-watch-astro-state floating-watch-astro-state-${runtime.tone}`}>
                        {runtime.label}
                      </span>
                      {live.value ? (
                        <>
                          <span className="floating-watch-row-sub floating-watch-astro-route">
                            {astroLegLabel(live.value.legs[0])} {price(marketPrice(live.value.markets[0]))}
                            <span aria-hidden="true"> → </span>
                            {astroLegLabel(live.value.legs[1])} {price(marketPrice(live.value.markets[1]))}
                          </span>
                          <span className="floating-watch-row-sub floating-watch-astro-spread">
                            <span>当前价差</span>
                            <strong className={ratioMode ? undefined : `floating-watch-value-${tone(live.value.openMetric)}`}>
                              开 {astroSpreadMetric(live.value.openMetric)} / 平 {astroSpreadMetric(live.value.closeMetric)}
                            </strong>
                          </span>
                          <span
                            className="floating-watch-row-sub floating-watch-astro-spread floating-watch-astro-funding"
                            title="当前单次结算资金费率 / 结算周期"
                          >
                            <span>资金费率</span>
                            <strong>
                              买 {astroFundingMetric(live.value.markets[0])} · 卖 {astroFundingMetric(live.value.markets[1])}
                            </strong>
                          </span>
                        </>
                      ) : (
                        <span className="floating-watch-row-sub floating-watch-astro-error">{live.error || "实时行情刷新中"}</span>
                      )}
                      <span className="floating-watch-row-sub floating-watch-astro-spread">
                        <span>
                          开清条件 {ratioMode ? <span className="floating-watch-astro-type">1:{price(astroRatioReference(pair))}</span> : null}
                        </span>
                        <strong>开 {astroThresholdMetric(pair, pair.openPosition)} / 平 {astroThresholdMetric(pair, pair.closePosition)}</strong>
                      </span>
                      {hasPosition ? (
                        <>
                          <div className="floating-watch-astro-metrics">
                            <span><span>买腿仓位</span><strong>{astroPositionUsdt(position.buyNotional)}</strong></span>
                            <span><span>卖腿仓位</span><strong>{astroPositionUsdt(position.sellNotional)}</strong></span>
                            <span className={`floating-watch-astro-profit floating-watch-value-${profitTone}`}>
                              <span>{astroProfit !== null ? "Astro 预估" : "本地预估"}</span>
                              <strong>{astroProfitUsdt(estimatedProfit)}</strong>
                            </span>
                            <span><span>已实现</span><strong>{astroProfitUsdt(realizedProfit)}</strong></span>
                          </div>
                          {astroProfit === null ? (
                            <span className="floating-watch-row-sub floating-watch-astro-profit-note">
                              {localProfit
                                ? `本地估算 · 已按双腿仓位扣 ${(localProfit.feeRate * 100).toFixed(2)}% 手续费`
                                : "Astro 未返回，等待实时行情后本地估算"}
                            </span>
                          ) : null}
                        </>
                      ) : (
                        <span className="floating-watch-row-sub floating-watch-astro-position">
                          当前无持仓 · 已实现 {astroProfitUsdt(realizedProfit)}
                        </span>
                      )}
                    </div>
                  </div>
                );
              })}
              {!loading && !astroError && runningAstroPairs.length === 0 ? (
                <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description="没有正在运行的 Astro 卡片" />
              ) : null}
            </div>
          ) : (
            <div className="floating-watch-list floating-watch-position-list">
              <div className="floating-watch-position-toolbar">
                <Typography.Text type="secondary">
                  已配置账户 {configuredPositionAccountCount} / {positionAccountCount}
                </Typography.Text>
                <span className="floating-watch-position-actions">
                  <Tooltip title={showDustPositions ? "隐藏小于 1 USDT 的持仓" : "显示小于 1 USDT 的持仓"}>
                    <Button
                      aria-label={`${showDustPositions ? "隐藏" : "显示"}小于 1 USDT 的持仓（${dustAccountPositions.length}）`}
                      type={showDustPositions ? "default" : "text"}
                      size="small"
                      icon={<FilterOutlined />}
                      onClick={toggleDustPositions}
                    >
                      {dustAccountPositions.length}
                    </Button>
                  </Tooltip>
                  <Tooltip title={managingHiddenPositions ? "返回当前持仓" : "管理已屏蔽持仓"}>
                    <Button
                      aria-label={managingHiddenPositions ? "返回当前持仓" : "管理已屏蔽持仓"}
                      type={managingHiddenPositions ? "default" : "text"}
                      size="small"
                      icon={<EyeInvisibleOutlined />}
                      onClick={() => setManagingHiddenPositions((current) => !current)}
                    >
                      {hiddenPositions.length}
                    </Button>
                  </Tooltip>
                </span>
              </div>
              {managingHiddenPositions ? (
                <div className="floating-watch-hidden-positions" aria-label="已屏蔽持仓">
                  {hiddenPositions.map((hiddenPosition) => (
                    <div className="floating-watch-hidden-position" key={hiddenPosition.id}>
                      <span>
                        <strong>{hiddenPosition.raw_symbol}</strong>
                        <small>{positionIdentityLabel(hiddenPosition)}</small>
                      </span>
                      <Tooltip title="恢复到浮窗">
                        <Button
                          aria-label={`恢复持仓 ${positionIdentityLabel(hiddenPosition)}`}
                          type="text"
                          size="small"
                          icon={<UndoOutlined />}
                          loading={positionMutation === hiddenPosition.id}
                          onClick={() => void changePositionVisibility("remove", hiddenPosition)}
                        />
                      </Tooltip>
                    </div>
                  ))}
                  {hiddenPositions.length === 0 ? (
                    <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description="没有已屏蔽持仓" />
                  ) : null}
                </div>
              ) : null}
              {positionIssueAccounts.map((account) => (
                <Alert
                  className="floating-watch-position-alert"
                  key={`${account.exchange}:${account.account_id}:${account.market_type}:${account.dex ?? ""}`}
                  type="warning"
                  showIcon
                  message={accountStatusLabel(account)}
                />
              ))}
              {!managingHiddenPositions ? visibleAccountPositions.map((accountPosition, idx) => {
                const sideLabel = accountPosition.side === "long" ? "多" : "空";
                const estimatedRoi = accountPosition.estimated_fields.includes("roi_pct");
                const estimatedMark = accountPosition.estimated_fields.includes("mark_price");
                const estimatedNotional = accountPosition.estimated_fields.includes("notional_usdt");
                const estimatedPnl = accountPosition.estimated_fields.includes("unrealized_pnl_usdt");
                const multiplier = accountPosition.contract_multiplier === null
                  ? "--"
                  : `${price(accountPosition.contract_multiplier)} ${accountPosition.quantity_unit}/张`;
                const posScore = Math.abs(accountPosition.unrealized_pnl_usdt ?? accountPosition.notional_usdt ?? 0);
                const posEnergyTone = tone(accountPosition.unrealized_pnl_usdt) === "negative" ? "negative" : "positive";
                const posStyle = hudMode && hudOverview
                  ? ({
                    "--hud-bar-pct": `${Math.round(clampBarRatio(posScore, hudOverview.maxPosAbs, 0.14) * 100)}%`
                  } as CSSProperties)
                  : undefined;
                return (
                  <article
                    className={`floating-watch-account-position floating-watch-account-position-${accountPosition.freshness}${hudMode ? ` floating-watch-hud-energy hud-energy-${posEnergyTone}${hudOverview?.topPosIdx === idx ? " is-top" : ""}` : ""}`}
                    style={posStyle}
                    key={accountPosition.id}
                  >
                    <div className="floating-watch-account-position-head">
                      <span className="floating-watch-account-position-title">
                        <strong title={accountPosition.raw_symbol}>{accountPosition.raw_symbol}</strong>
                        <small>{accountPosition.symbol}</small>
                      </span>
                      <Tag color={accountPosition.side === "long" ? "green" : "red"}>{sideLabel}</Tag>
                      <Tooltip title="仅在关注浮窗中屏蔽，不会修改交易所仓位">
                        <Button
                          aria-label={`在浮窗中屏蔽持仓 ${positionIdentityLabel(accountPosition)}`}
                          type="text"
                          size="small"
                          icon={<EyeInvisibleOutlined />}
                          loading={positionMutation === accountPosition.id}
                          onClick={() => void changePositionVisibility("add", accountPosition)}
                        />
                      </Tooltip>
                    </div>
                    <div className="floating-watch-account-position-route">
                      <span>{exchangeLabels[accountPosition.exchange] || accountPosition.exchange}</span>
                      <span>{accountPosition.account_label}</span>
                      <span>{positionMarketLabel(accountPosition)}</span>
                    </div>
                    <div className="floating-watch-account-position-metrics">
                      <span><small>数量</small><strong>{positionMetric(accountPosition.quantity)} {accountPosition.quantity_unit}</strong></span>
                      <span><small>开仓均价</small><strong>{positionMetric(accountPosition.entry_price)}</strong></span>
                      <span><small>标记价{estimatedMark ? "（估）" : ""}</small><strong>{positionMetric(accountPosition.mark_price)}</strong></span>
                      <span><small>名义价值{estimatedNotional ? "（估）" : ""}</small><strong>{positionMetric(accountPosition.notional_usdt, " U")}</strong></span>
                      <span className={`floating-watch-value-${tone(accountPosition.unrealized_pnl_usdt)}`}>
                        <small>未实现盈亏{estimatedPnl ? "（估）" : ""}</small><strong>{positionPnl(accountPosition.unrealized_pnl_usdt)}</strong>
                      </span>
                      <span className={`floating-watch-value-${tone(accountPosition.roi_pct)}`}>
                        <small>收益率{estimatedRoi ? "（估）" : ""}</small><strong>{positionPct(accountPosition.roi_pct)}</strong>
                      </span>
                      <span><small>杠杆</small><strong>{positionMetric(accountPosition.leverage, "x")}</strong></span>
                      <span><small>市场倍率</small><strong>{multiplier}</strong></span>
                    </div>
                    <div className="floating-watch-account-position-basis">
                      <span>{accountPosition.price_basis}</span>
                      {accountPosition.contract_quantity !== null ? (
                        <span>{positionMetric(accountPosition.contract_quantity)} 张</span>
                      ) : null}
                    </div>
                    <div className="floating-watch-account-position-update">
                      <span>{positionUpdatedAt(accountPosition.updated_at)}</span>
                      <Tag color={accountPosition.freshness === "fresh" ? "green" : "orange"}>
                        {accountPosition.freshness === "fresh"
                          ? `新鲜 · ${Math.round(accountPosition.age_seconds)}s`
                          : `过期 · ${Math.round(accountPosition.age_seconds)}s`}
                      </Tag>
                    </div>
                  </article>
                );
              }) : null}
              {!loading && !managingHiddenPositions && configuredPositionAccounts.length === 0 ? (
                <Empty
                  image={Empty.PRESENTED_IMAGE_SIMPLE}
                  description={(
                    <span className="floating-watch-position-empty-copy">
                      <span>未配置交易所账户持仓读取凭据</span>
                      <small>Astro 卡片状态不作为账户仓位来源</small>
                    </span>
                  )}
                />
              ) : null}
              {!loading
                && !managingHiddenPositions
                && configuredPositionAccounts.length > 0
                && (accountPositions?.positions.length ?? 0) === 0
                && positionIssueAccounts.length === 0 ? (
                  <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description="当前无持仓" />
                ) : null}
              {!loading
                && !managingHiddenPositions
                && configuredPositionAccounts.length > 0
                && (accountPositions?.positions.length ?? 0) === 0
                && positionIssueAccounts.length > 0 ? (
                  <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description="账户状态未确认，不能判定为无持仓" />
                ) : null}
              {!loading
                && !managingHiddenPositions
                && (accountPositions?.positions.length ?? 0) > 0
                && visibleAccountPositions.length === 0 ? (
                  <Empty
                    image={Empty.PRESENTED_IMAGE_SIMPLE}
                    description={unhiddenAccountPositions.length > 0
                      ? "当前持仓均小于 1 USDT，已默认隐藏"
                      : "当前持仓均已在浮窗中屏蔽"}
                  />
                ) : null}
            </div>
          )}
          {hudMode ? (
            <div className="floating-watch-hud-dock">
              <button
                type="button"
                className="hud-dock-btn hud-dock-primary"
                disabled={loading}
                onClick={() => void refresh(mode, true)}
              >
                {loading ? "同步中..." : "立即刷新"}
              </button>
              <button
                type="button"
                className="hud-dock-btn hud-dock-ghost"
                onClick={() => openMainDashboard(standalone)}
              >
                主面板
              </button>
            </div>
          ) : (
            <div className="floating-watch-footer">
              <Typography.Text type="secondary">
                {mode === "astro"
                  ? "每 10 秒同步 Astro 运行状态"
                  : mode === "positions"
                    ? "每 10 秒查询已配置账户 · 屏蔽仅影响本浮窗"
                    : "每 10 秒刷新 · 点击行查看详情"}
              </Typography.Text>
            </div>
          )}
        </div>
      ) : null}
    </aside>
  );
}
