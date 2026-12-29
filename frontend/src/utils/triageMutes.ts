/**
 * 研判台与标的查询页共用的交易所 / Hyperliquid 子 DEX 屏蔽规则匹配与格式化工具。
 */
import type { TriageMuteItem } from "../api/triage";
import { symbolEquivalentBases } from "./symbolAliases";

export const CUSTOM_MUTE_DURATION_PRESETS = [2, 12, 24, 72, 168] as const;
export const MIN_CUSTOM_MUTE_HOURS = 1;
export const MAX_CUSTOM_MUTE_HOURS = 8760;

/** 严格解析自定义静音小时数（仅接受 1–8760 的纯正整数字符串）。 */
export function parseCustomMuteHours(raw: string): number | null {
  const cleaned = raw.trim();
  if (!/^\d+$/.test(cleaned)) return null;
  const num = Number(cleaned);
  if (!Number.isSafeInteger(num) || num < MIN_CUSTOM_MUTE_HOURS || num > MAX_CUSTOM_MUTE_HOURS) {
    return null;
  }
  return num;
}

/** 格式化定时静音剩余时长（如「剩 3d 2h」「剩 23h 15m」「剩 45m」「即将到期」）。 */
export function formatMuteRemaining(untilIso: string | null | undefined, nowMs: number = Date.now()): string {
  if (!untilIso) return "";
  const targetMs = Date.parse(untilIso);
  if (!Number.isFinite(targetMs)) return "";
  const diffMs = targetMs - nowMs;
  if (diffMs <= 0) return "已到期";
  const totalMin = Math.ceil(diffMs / 60_000);
  if (totalMin < 1) return "剩 <1m";
  if (totalMin < 60) return `剩 ${totalMin}m`;
  const totalHours = Math.floor(totalMin / 60);
  const remMin = totalMin % 60;
  if (totalHours < 24) {
    return remMin > 0 ? `剩 ${totalHours}h ${remMin}m` : `剩 ${totalHours}h`;
  }
  const days = Math.floor(totalHours / 24);
  const remHours = totalHours % 24;
  return remHours > 0 ? `剩 ${days}d ${remHours}h` : `剩 ${days}d`;
}

const NON_USDT_QUOTES = new Set(["USDC", "USD", "USDE", "USDS", "FDUSD", "DAI", "BTC", "ETH", "SOL", "BNB", "EUR"]);

export function normalizeMuteSymbolClient(raw: string): string {
  const trimmed = raw.trim().toUpperCase();
  if (!trimmed) return "";
  if (trimmed === "*") return "*";
  // 含冒号（如未配 1:1 别名的 xyz:ANT / xyz:SKHY）原样保留交由后端校验/裁决，严禁在前端剥离前缀篡改为 ANTUSDT。
  if (trimmed.includes(":")) {
    return trimmed.replace(/[_/]/g, "-").replace(/-SWAP$/, "").replace(/\s+/g, "");
  }
  const hasExplicitSeparator = /[-_/]/.test(trimmed);
  const sepNormalized = trimmed.replace(/[_/]/g, "-").replace(/-SWAP$/, "");
  if (hasExplicitSeparator) {
    const parts = sepNormalized.split("-").filter(Boolean);
    if (parts.length >= 2 && NON_USDT_QUOTES.has(parts[parts.length - 1])) {
      return "";
    }
  }
  const normalized = sepNormalized.replace(/-/g, "");
  if (!normalized) return "";
  if (normalized.endsWith("USDT")) return normalized;
  return `${normalized}USDT`;
}

export function effectiveLegHlDex(
  exchange: string | null | undefined,
  dex?: string | null,
  rawSymbol?: string | null
): string | null {
  if ((exchange ?? "").trim().toLowerCase() !== "hyperliquid") {
    return null;
  }
  const explicit = (dex ?? "").trim().toLowerCase();
  if (explicit) return explicit;
  const raw = (rawSymbol ?? "").trim();
  const colonIdx = raw.indexOf(":");
  if (colonIdx > 0) {
    const prefix = raw.slice(0, colonIdx).trim().toLowerCase();
    if (prefix) return prefix;
  }
  return "main";
}

export function formatVenueKey(
  exchange: string,
  dex?: string | null,
  rawSymbol?: string | null
): string {
  const ex = exchange.trim().toLowerCase();
  const hlDex = effectiveLegHlDex(ex, dex, rawSymbol);
  return hlDex ? `${ex}:${hlDex}` : ex;
}

export function formatVenueShort(venueKey: string): string {
  const clean = venueKey.trim().toLowerCase();
  if (clean.startsWith("hyperliquid:")) {
    return `hl:${clean.slice("hyperliquid:".length)}`;
  }
  return clean;
}

export function exchangeRuleMatches(
  ruleVenue: string,
  legExchange: string,
  legDex?: string | null,
  legRawSymbol?: string | null
): boolean {
  const rule = (ruleVenue ?? "").trim().toLowerCase();
  const ex = (legExchange ?? "").trim().toLowerCase();
  if (!rule || !ex) return false;
  if (rule === "*") return true;
  const colonIdx = rule.indexOf(":");
  if (colonIdx < 0) return rule === ex;
  const ruleEx = rule.slice(0, colonIdx);
  const ruleDex = rule.slice(colonIdx + 1);
  if (ruleEx !== ex) return false;
  return effectiveLegHlDex(ex, legDex, legRawSymbol) === ruleDex;
}

export function isExchangeMuteItem(item: TriageMuteItem): boolean {
  return item.scope === "exchange" || (item.symbol === "*" && Boolean(item.exchange));
}

export function isExchangeSymbolMuteItem(item: TriageMuteItem): boolean {
  if (isExchangeMuteItem(item)) return false;
  return item.scope === "exchange_symbol" || (item.buy_exchange === "*") !== (item.sell_exchange === "*");
}

export function exchangeSymbolMuteVenue(item: TriageMuteItem): string {
  return (item.buy_exchange === "*" ? item.sell_exchange : item.buy_exchange).trim().toLowerCase();
}

export function muteItemKey(item: TriageMuteItem): string {
  if (isExchangeMuteItem(item)) {
    return `ex|${(item.exchange || item.buy_exchange || "").trim().toLowerCase()}`;
  }
  return `${item.symbol}|${item.buy_exchange}|${item.sell_exchange}`;
}

export interface SpreadMuteMatch {
  scope: "global" | "symbol";
  venue: string;
  item: TriageMuteItem;
  label: string;
}

function muteSymbolMatchesLeg(
  muteSymbol: string,
  canonicalSymbol: string,
  rawSymbols: ReadonlyArray<string | null | undefined>,
  aliasOriginals: ReadonlyArray<string | null | undefined>
): boolean {
  const target = normalizeMuteSymbolClient(muteSymbol);
  if (!target || target === "*") return false;
  if (target === normalizeMuteSymbolClient(canonicalSymbol)) return true;
  // 仅当该腿自身原始符号/别名原符号与屏蔽条目一致时才视为等价命中，严禁跨所误伤（如 bybit:EDGEX vs gate:EDGE）。
  for (const candidate of [...rawSymbols, ...aliasOriginals]) {
    if (!candidate) continue;
    const rawTrimmed = candidate.trim().toUpperCase();
    if (rawTrimmed === target) return true;
    const tail = rawTrimmed.includes(":") ? rawTrimmed.slice(rawTrimmed.indexOf(":") + 1) : rawTrimmed;
    if (normalizeMuteSymbolClient(tail) === target) return true;
  }
  return false;
}

export function matchMuteForSpreadRow(params: {
  symbol: string;
  buyExchange: string;
  buyDex?: string | null;
  buyRawSymbol?: string | null;
  buyAliasOriginalSymbol?: string | null;
  sellExchange: string;
  sellDex?: string | null;
  sellRawSymbol?: string | null;
  sellAliasOriginalSymbol?: string | null;
  mutes: ReadonlyArray<TriageMuteItem>;
  aliasGroups?: ReadonlyArray<ReadonlyArray<string>>;
}): SpreadMuteMatch | null {
  const {
    symbol,
    buyExchange,
    buyDex,
    buyRawSymbol,
    buyAliasOriginalSymbol,
    sellExchange,
    sellDex,
    sellRawSymbol,
    sellAliasOriginalSymbol,
    mutes
  } = params;
  // 1) 全局交易所/子 DEX 屏蔽优先级最高
  for (const item of mutes) {
    if (!isExchangeMuteItem(item)) continue;
    const rule = (item.exchange || item.buy_exchange || "").trim().toLowerCase();
    if (
      exchangeRuleMatches(rule, buyExchange, buyDex, buyRawSymbol)
      || exchangeRuleMatches(rule, sellExchange, sellDex, sellRawSymbol)
    ) {
      return {
        scope: "global",
        venue: rule,
        item,
        label: `全局屏蔽 ${formatVenueShort(rule)}`
      };
    }
  }
  // 2) 针对当前标的的屏蔽（严格按规范标的或命中的异名腿原符号匹配，避免跨所误伤）
  for (const item of mutes) {
    if (isExchangeMuteItem(item)) continue;
    const direct =
      exchangeRuleMatches(item.buy_exchange, buyExchange, buyDex, buyRawSymbol)
      && exchangeRuleMatches(item.sell_exchange, sellExchange, sellDex, sellRawSymbol);
    const reverse =
      item.both_directions
      && exchangeRuleMatches(item.buy_exchange, sellExchange, sellDex, sellRawSymbol)
      && exchangeRuleMatches(item.sell_exchange, buyExchange, buyDex, buyRawSymbol);
    if (!direct && !reverse) continue;
    const matchedRaws: Array<string | null | undefined> = [];
    const matchedAliases: Array<string | null | undefined> = [];
    if (item.scope === "symbol" || item.scope === "route") {
      matchedRaws.push(buyRawSymbol, sellRawSymbol);
      matchedAliases.push(buyAliasOriginalSymbol, sellAliasOriginalSymbol);
    } else {
      const rule = exchangeSymbolMuteVenue(item);
      if (exchangeRuleMatches(rule, buyExchange, buyDex, buyRawSymbol)) {
        matchedRaws.push(buyRawSymbol);
        matchedAliases.push(buyAliasOriginalSymbol);
      }
      if (exchangeRuleMatches(rule, sellExchange, sellDex, sellRawSymbol)) {
        matchedRaws.push(sellRawSymbol);
        matchedAliases.push(sellAliasOriginalSymbol);
      }
    }
    if (!muteSymbolMatchesLeg(item.symbol, symbol, matchedRaws, matchedAliases)) continue;
    if (isExchangeSymbolMuteItem(item)) {
      const rule = exchangeSymbolMuteVenue(item);
      return {
        scope: "symbol",
        venue: rule,
        item,
        label: `本币屏蔽 ${formatVenueShort(rule)}`
      };
    }
    const label = item.scope === "symbol"
      ? `整币屏蔽 ${item.symbol}`
      : `路线屏蔽 ${formatVenueShort(item.buy_exchange)}${item.both_directions ? "↔" : "→"}${formatVenueShort(item.sell_exchange)}${item.both_directions ? "" : "（单向）"}`;
    return {
      scope: "symbol",
      venue: item.scope === "symbol" ? "*" : `${item.buy_exchange}->${item.sell_exchange}`,
      item,
      label
    };
  }
  return null;
}

export function relevantMutesForSymbol(
  symbol: string,
  mutes: ReadonlyArray<TriageMuteItem>,
  aliasGroups: ReadonlyArray<ReadonlyArray<string>> = [],
  aliasedVenueOriginals: ReadonlyArray<{ venueKey: string; originalSymbol: string }> = []
): { symbolMutes: TriageMuteItem[]; globalMutes: TriageMuteItem[] } {
  const normSym = normalizeMuteSymbolClient(symbol);
  const symEquiv = symbolEquivalentBases(symbol, aliasGroups);
  const symbolMutes: TriageMuteItem[] = [];
  const globalMutes: TriageMuteItem[] = [];
  for (const item of mutes) {
    if (isExchangeMuteItem(item)) {
      globalMutes.push(item);
      continue;
    }
    if (!normSym) continue;
    const itemNorm = normalizeMuteSymbolClient(item.symbol);
    if (itemNorm === normSym) {
      symbolMutes.push(item);
      continue;
    }
    // 仅当当前标的确实并入了对应 venue 上的别名腿时，才展示该别名下的屏蔽胶囊，避免跨所误显
    if (aliasedVenueOriginals.length > 0 && isExchangeSymbolMuteItem(item)) {
      const rule = exchangeSymbolMuteVenue(item);
      if (
        aliasedVenueOriginals.some(
          ({ venueKey, originalSymbol }) =>
            exchangeRuleMatches(rule, venueKey.split(":")[0], venueKey.includes(":") ? venueKey.split(":")[1] : null)
            && normalizeMuteSymbolClient(originalSymbol) === itemNorm
        )
      ) {
        symbolMutes.push(item);
      }
      continue;
    }
    if (item.scope === "symbol" && Array.from(symEquiv).some((tok) => symbolEquivalentBases(item.symbol, aliasGroups).has(tok))) {
      symbolMutes.push(item);
    }
  }
  return { symbolMutes, globalMutes };
}
