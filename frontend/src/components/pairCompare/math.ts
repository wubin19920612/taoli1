import type { WebAstroCard } from "../../api/astroCards";
import type { TriageDossierQuery } from "../../api/triage";
import { isPairSpreadLegSupported, splitLegSymbolAndDex } from "../astro/AstroCardFormatters";
import type {
  MarketType,
  PairCompareLayout,
  PairCompareScale,
  PairSpreadCompareItemPayload,
  PairSpreadLegQuery,
  PairSpreadPreset,
  PairSpreadQueryResult,
} from "../../api/types";
import { resolveHistoryIntervalSeconds } from "../../constants/queryLimits";
import { utcSeconds } from "../pairChartV2/data";
import {
  COMPARE_COLORS,
  COMPARE_EXCHANGE_SHORT,
  COMPARE_RANGES,
  MAX_COMPARE_HOURS,
  MAX_COMPARE_ITEMS,
  SUPPORTED_COMPARE_EXCHANGES,
  type AlignedPoint,
  type CompareItem,
  type CompareUrlConfig,
  type SeriesWindowStats,
} from "./types";

const SUPPORTED_EX_SET = new Set(SUPPORTED_COMPARE_EXCHANGES);

function isFiniteNum(v: unknown): v is number {
  return typeof v === "number" && Number.isFinite(v);
}

export function normalizeCompareExchange(raw: string | null | undefined): string {
  const cleaned = (raw ?? "").trim().toLowerCase().replace(/^gc-/, "");
  if (cleaned === "hl" || cleaned === "hyper") return "hyperliquid";
  if (cleaned === "okex") return "okx";
  if (cleaned === "gateio") return "gate";
  if (cleaned === "bitgetr") return "bitget";
  return cleaned;
}

const KNOWN_QUOTE_SUFFIXES = /(USDT|USDC|USDG|FDUSD|BUSD|USD)$/i;

/** 仅用于手动输入兜底：保留带 `/` 或已有计价后缀（如 USDC/USDG/USD/FDUSD/BUSD）的原生标的，避免篡改非 USDT 合约/现货。 */
export function normalizeCompareSymbol(raw: string | null | undefined, exchange?: string): string {
  let sym = (raw ?? "").trim().toUpperCase();
  if (!sym) return "";
  if (sym.includes(":")) {
    sym = sym.split(":").pop() ?? sym;
  }
  if (exchange === "binance_alpha") {
    sym = sym.replace(/\//g, "").replace(/-/g, "_");
    if (sym.endsWith("_USDT")) sym = `${sym.slice(0, -5)}USDT`;
    if (/^\d+$/.test(sym)) sym = `ALPHA_${sym}`;
    if (sym.startsWith("ALPHA") && !sym.startsWith("ALPHA_")) {
      sym = `ALPHA_${sym.slice(5)}`;
    }
    return sym.endsWith("USDT") ? sym : `${sym}USDT`;
  }
  if (sym.includes("/")) return sym;
  sym = sym.replace(/_/g, "-");
  if (sym.endsWith("-SWAP")) sym = sym.slice(0, -5);
  if (exchange === "arcus" && sym.endsWith("-USD")) sym = sym.slice(0, -4);
  const compact = sym.replace(/-/g, "");
  if (!compact) return "";
  return KNOWN_QUOTE_SUFFIXES.test(compact) ? compact : `${compact}USDT`;
}

/** 用于 URL 解码 / 已保存预设：保留原生计价符号（如 Lighter ETH/USDC、RH-Lighter NVDA/USDG、Bybit BTCUSDC）。 */
export function preserveCompareSymbol(raw: string | null | undefined, exchange?: string): string {
  let sym = (raw ?? "").trim().toUpperCase();
  if (!sym) return "";
  if (sym.includes(":")) {
    sym = sym.split(":").pop() ?? sym;
  }
  if (exchange === "binance_alpha") {
    return normalizeCompareSymbol(sym, exchange);
  }
  if (sym.endsWith("-SWAP")) sym = sym.slice(0, -5);
  return sym;
}

export function shortCompareSymbol(raw: string | null | undefined): string {
  const bare = (raw ?? "").trim().toUpperCase().split(":").pop() ?? "";
  return bare.replace(/[-_/]?(USDT|USDC|BUSD|FDUSD|USD)$/i, "") || bare;
}

export function normalizeLegDex(leg: Pick<PairSpreadLegQuery, "exchange" | "market_type" | "dex">): string | undefined {
  if (leg.exchange !== "hyperliquid" || leg.market_type !== "future") return undefined;
  const dex = (leg.dex ?? "").trim().toLowerCase();
  return dex || undefined;
}

export function buildCompareItemId(
  leg1: PairSpreadLegQuery,
  leg2: PairSpreadLegQuery,
  leg2Multiplier = 1
): string {
  const l1Dex = normalizeLegDex(leg1) ?? "";
  const l2Dex = normalizeLegDex(leg2) ?? "";
  const mult = isFiniteNum(leg2Multiplier) && leg2Multiplier > 0 ? Number(leg2Multiplier.toPrecision(8)) : 1;
  return [
    leg1.exchange,
    leg1.market_type,
    l1Dex,
    leg1.symbol.toUpperCase(),
    leg2.exchange,
    leg2.market_type,
    l2Dex,
    leg2.symbol.toUpperCase(),
    String(mult),
  ].join("|");
}

export function assignCompareColors(items: CompareItem[]): CompareItem[] {
  return items.map((item, idx) => ({
    ...item,
    color: COMPARE_COLORS[idx % COMPARE_COLORS.length],
  }));
}

export function formatLegShort(leg: PairSpreadLegQuery, showMarket = true): string {
  const ex = COMPARE_EXCHANGE_SHORT[leg.exchange] ?? leg.exchange;
  const dex = normalizeLegDex(leg);
  const venue = leg.exchange === "hyperliquid" && dex && dex !== "main" ? `HL:${dex}` : ex;
  if (!showMarket) return venue;
  if (leg.exchange === "binance_alpha") return venue;
  return leg.market_type === "spot" ? `${venue}(现)` : venue;
}

export function formatCompareItemTitle(item: Pick<CompareItem, "leg1" | "leg2" | "reversed" | "leg2_multiplier">, includeSymbol = true): string {
  const left = item.reversed ? item.leg2 : item.leg1;
  const right = item.reversed ? item.leg1 : item.leg2;
  const leftSym = shortCompareSymbol(left.symbol);
  const rightSym = shortCompareSymbol(right.symbol);
  const leftTxt = formatLegShort(left, true);
  const rightTxt = formatLegShort(right, true);
  const multNote = item.leg2_multiplier !== 1 ? ` (×${Number(item.leg2_multiplier.toPrecision(4))})` : "";
  if (leftSym === rightSym) {
    return includeSymbol
      ? `${leftSym} · ${leftTxt}→${rightTxt}${multNote}`
      : `${leftTxt}→${rightTxt}${multNote}`;
  }
  return `${leftTxt} ${leftSym}→${rightTxt} ${rightSym}${multNote}`;
}

export function formatSignedPct(val: number | null | undefined, digits = 2): string {
  if (!isFiniteNum(val)) return "--";
  const rounded = Number(val.toFixed(digits));
  const norm = Object.is(rounded, -0) || rounded === 0 ? 0 : rounded;
  return `${norm >= 0 ? "+" : ""}${norm.toFixed(digits)}%`;
}

export function clampCompareHours(hours: number | null | undefined): number {
  if (!isFiniteNum(hours)) return 24;
  return Math.max(1, Math.min(MAX_COMPARE_HOURS, Math.round(hours)));
}

export function defaultIntervalForCompareHours(hours: number): number {
  const exact = COMPARE_RANGES.find((r) => r.hours === hours);
  if (exact) return exact.intervalSeconds;
  if (hours <= 24) return 60;
  if (hours <= 72) return 900;
  if (hours <= 720) return 3_600;
  return 14_400;
}

export function normalizeCompareInterval(hours: number, requested: number): number {
  const safeReq = isFiniteNum(requested) && requested >= 60 ? Math.round(requested) : defaultIntervalForCompareHours(hours);
  return resolveHistoryIntervalSeconds(hours, safeReq);
}

export function payloadToCompareItem(
  payload: PairSpreadCompareItemPayload,
  idx: number
): CompareItem {
  return {
    ...payload,
    visible: true,
    color: COMPARE_COLORS[idx % COMPARE_COLORS.length],
  };
}

export function compareItemToPayload(item: CompareItem): PairSpreadCompareItemPayload {
  return {
    id: item.id,
    leg1: {
      exchange: item.leg1.exchange,
      symbol: item.leg1.symbol,
      market_type: item.leg1.market_type,
      dex: normalizeLegDex(item.leg1),
    },
    leg2: {
      exchange: item.leg2.exchange,
      symbol: item.leg2.symbol,
      market_type: item.leg2.market_type,
      dex: normalizeLegDex(item.leg2),
    },
    leg2_multiplier: item.leg2_multiplier,
    leg1_raw_symbol: item.leg1_raw_symbol ?? undefined,
    leg2_raw_symbol: item.leg2_raw_symbol ?? undefined,
    leg1_price_multiplier: item.leg1_price_multiplier ?? 1,
    leg2_price_multiplier: item.leg2_price_multiplier ?? 1,
    leg1_contract_size_multiplier: item.leg1_contract_size_multiplier ?? undefined,
    leg2_contract_size_multiplier: item.leg2_contract_size_multiplier ?? undefined,
    reversed: Boolean(item.reversed),
    label: item.label ?? undefined,
  };
}

export function presetToCompareItem(preset: PairSpreadPreset, idx = 0): CompareItem | null {
  const ex1 = normalizeCompareExchange(preset.leg1_exchange);
  const ex2 = normalizeCompareExchange(preset.leg2_exchange);
  const mt1: MarketType = preset.leg1_market_type;
  const mt2: MarketType = preset.leg2_market_type;
  if (!isPairSpreadLegSupported(ex1, mt1) || !isPairSpreadLegSupported(ex2, mt2)) return null;
  const sym1 = preserveCompareSymbol(preset.leg1_symbol, ex1);
  const sym2 = preserveCompareSymbol(preset.leg2_symbol, ex2);
  if (!sym1 || !sym2) return null;
  const leg1: PairSpreadLegQuery = {
    exchange: ex1,
    symbol: sym1,
    market_type: mt1,
    dex: ex1 === "hyperliquid" && mt1 === "future" ? (preset.leg1_dex?.trim().toLowerCase() || undefined) : undefined,
  };
  const leg2: PairSpreadLegQuery = {
    exchange: ex2,
    symbol: sym2,
    market_type: mt2,
    dex: ex2 === "hyperliquid" && mt2 === "future" ? (preset.leg2_dex?.trim().toLowerCase() || undefined) : undefined,
  };
  const mult = isFiniteNum(preset.leg2_multiplier) && preset.leg2_multiplier > 0 ? preset.leg2_multiplier : 1;
  return {
    id: buildCompareItemId(leg1, leg2, mult),
    leg1,
    leg2,
    leg2_multiplier: mult,
    leg1_raw_symbol: preset.leg1_raw_symbol ?? undefined,
    leg2_raw_symbol: preset.leg2_raw_symbol ?? undefined,
    leg1_price_multiplier: preset.leg1_price_multiplier ?? 1,
    leg2_price_multiplier: preset.leg2_price_multiplier ?? 1,
    leg1_contract_size_multiplier: preset.leg1_contract_size_multiplier ?? undefined,
    leg2_contract_size_multiplier: preset.leg2_contract_size_multiplier ?? undefined,
    reversed: false,
    visible: true,
    color: COMPARE_COLORS[idx % COMPARE_COLORS.length],
  };
}

export function astroCardToCompareItem(card: WebAstroCard, idx = 0): CompareItem | null {
  const ex1 = normalizeCompareExchange(card.buy_ex || card.venue_a);
  const ex2 = normalizeCompareExchange(card.sell_ex || card.venue_b);
  const ctype = (card.type || "FF").trim().toUpperCase();
  const mt1: MarketType = ctype.startsWith("S") ? "spot" : "future";
  const mt2: MarketType = ctype.length >= 2 && ctype[1] === "S" ? "spot" : "future";
  if (!isPairSpreadLegSupported(ex1, mt1) || !isPairSpreadLegSupported(ex2, mt2)) return null;
  const parsed1 = splitLegSymbolAndDex(ex1, mt1, card.raw_symbol_a, card.symbol_a, card.dex_a);
  const parsed2 = splitLegSymbolAndDex(ex2, mt2, card.raw_symbol_b, card.symbol_b, card.dex_b);
  if (!parsed1 || !parsed2) return null;

  let mult = 1;
  if (card.ratio_mode) {
    // 与 AstroCardFormatters.buildPairMonitorUrlForCard 同源：后端按 leg2_close / leg2_multiplier 计算，故取 1 / scale。
    const scale = card.effective_ratio_scale ? Number(card.effective_ratio_scale) : Number.NaN;
    if (!Number.isFinite(scale) || scale <= 0) return null;
    const inv = 1 / scale;
    if (!Number.isFinite(inv) || inv <= 0) return null;
    mult = Number(inv.toPrecision(10));
  }

  const leg1: PairSpreadLegQuery = {
    exchange: ex1,
    symbol: parsed1.symbol,
    market_type: mt1,
    dex: parsed1.dex ?? undefined,
  };
  const leg2: PairSpreadLegQuery = {
    exchange: ex2,
    symbol: parsed2.symbol,
    market_type: mt2,
    dex: parsed2.dex ?? undefined,
  };
  return {
    id: buildCompareItemId(leg1, leg2, mult),
    leg1,
    leg2,
    leg2_multiplier: mult,
    leg1_raw_symbol: card.raw_symbol_a ?? undefined,
    leg2_raw_symbol: card.raw_symbol_b ?? undefined,
    reversed: false,
    visible: true,
    label: card.name,
    color: COMPARE_COLORS[idx % COMPARE_COLORS.length],
  };
}

/** 提取某条曲线的有效价差序列（严格按真实 UTC 秒排序去重，零插值，支持一键反向）。 */
export function extractEffectiveSeries(
  result: PairSpreadQueryResult | null | undefined,
  reversed: boolean
): AlignedPoint[] {
  if (!result || !Array.isArray(result.points) || result.points.length === 0) return [];
  const byTime = new Map<number, number>();
  const sign = reversed ? -1 : 1;
  for (const pt of result.points) {
    if (!isFiniteNum(pt.spread_pct)) continue;
    const sec = utcSeconds(pt.bucket_at);
    if (sec === null) continue;
    byTime.set(sec, Number((pt.spread_pct * sign).toFixed(6)));
  }
  return [...byTime.entries()]
    .sort((a, b) => a[0] - b[0])
    .map(([timeSec, value]) => ({ timeSec, value }));
}

export function applyDisplayScale(
  points: readonly AlignedPoint[],
  scale: PairCompareScale
): AlignedPoint[] {
  if (points.length === 0 || scale === "abs") return points.map((p) => ({ ...p }));
  if (scale === "delta") {
    const first = points[0].value;
    return points.map((p) => ({ timeSec: p.timeSec, value: p.value - first }));
  }
  const mean = points.reduce((sum, p) => sum + p.value, 0) / points.length;
  return points.map((p) => ({ timeSec: p.timeSec, value: p.value - mean }));
}

/** 基于精确时间戳交集计算 A − B 换腿差序列，绝不插值伪造缺失 K 线。 */
export function buildDiffABSeries(
  seriesA: readonly AlignedPoint[],
  seriesB: readonly AlignedPoint[]
): AlignedPoint[] {
  if (!seriesA.length || !seriesB.length) return [];
  const mapB = new Map<number, number>();
  for (const p of seriesB) mapB.set(p.timeSec, p.value);
  const diff: AlignedPoint[] = [];
  for (const p of seriesA) {
    const bv = mapB.get(p.timeSec);
    if (bv !== undefined) {
      diff.push({ timeSec: p.timeSec, value: p.value - bv });
    }
  }
  return diff;
}

/** 基于精确时间戳交集计算皮尔逊相关系数 r；样本 < 3 或方差为 0 返回 null。 */
export function pearsonCorrelationByTime(
  baseSeries: readonly AlignedPoint[],
  targetSeries: readonly AlignedPoint[]
): number | null {
  if (baseSeries.length < 3 || targetSeries.length < 3) return null;
  const targetMap = new Map<number, number>();
  for (const p of targetSeries) targetMap.set(p.timeSec, p.value);
  const xs: number[] = [];
  const ys: number[] = [];
  for (const p of baseSeries) {
    const y = targetMap.get(p.timeSec);
    if (y !== undefined) {
      xs.push(p.value);
      ys.push(y);
    }
  }
  const n = xs.length;
  if (n < 3) return null;
  const mx = xs.reduce((a, b) => a + b, 0) / n;
  const my = ys.reduce((a, b) => a + b, 0) / n;
  let num = 0;
  let da = 0;
  let db = 0;
  for (let i = 0; i < n; i += 1) {
    const dx = xs[i] - mx;
    const dy = ys[i] - my;
    num += dx * dy;
    da += dx * dx;
    db += dy * dy;
  }
  if (da === 0 || db === 0) return null;
  return num / Math.sqrt(da * db);
}

export function computeNetFundingSummary(
  result: PairSpreadQueryResult | null | undefined,
  reversed: boolean
): { text: string; tone: "pos" | "neg" | "muted" } {
  const cur = result?.current;
  if (!cur) return { text: "--", tone: "muted" };
  const l1Spot = cur.leg1.market_type === "spot";
  const l2Spot = cur.leg2.market_type === "spot";
  if (l1Spot && l2Spot) return { text: "现货对 0%", tone: "muted" };
  const r1 = l1Spot ? 0 : cur.leg1.funding_rate_pct;
  const r2 = l2Spot ? 0 : cur.leg2.funding_rate_pct;
  if (!isFiniteNum(r1) || !isFiniteNum(r2)) return { text: "--", tone: "muted" };
  const iv1 = l1Spot ? null : cur.leg1.funding_interval_hours;
  const iv2 = l2Spot ? null : cur.leg2.funding_interval_hours;
  const sign = reversed ? -1 : 1;

  let value: number;
  let unit = "%";
  let digits = 3;
  if (!l1Spot && !l2Spot && isFiniteNum(iv1) && iv1 > 0 && isFiniteNum(iv2) && iv2 > 0 && iv1 !== iv2) {
    value = (r2 / iv2 - r1 / iv1) * sign;
    unit = "%/h";
    digits = 3;
  } else {
    value = (r2 - r1) * sign;
    const sameIv = !l1Spot && !l2Spot && isFiniteNum(iv1) && iv1 === iv2 ? iv1 : (l1Spot ? iv2 : iv1);
    unit = isFiniteNum(sameIv) && sameIv > 0 ? `%/${sameIv}h` : "%";
    digits = 3;
  }
  const rounded = Number(value.toFixed(digits));
  const norm = Object.is(rounded, -0) || rounded === 0 ? 0 : rounded;
  const tone = norm > 0.0005 ? "pos" : norm < -0.0005 ? "neg" : "muted";
  return { text: `${norm >= 0 ? "+" : ""}${norm.toFixed(digits)}${unit}`, tone };
}

export function extractGapHint(result: PairSpreadQueryResult | null | undefined, requestedHours: number): string | null {
  if (!result) return null;
  if (result.complete === false && isFiniteNum(result.actual_samples) && isFiniteNum(result.expected_samples)) {
    return `缺口 ${result.actual_samples}/${result.expected_samples}`;
  }
  const shortfall = (result.warnings ?? []).find(
    (w) => w.includes("没有拿到可对齐") || w.includes("最早可对齐") || w.includes("历史上限") || w.includes("仅支持")
  );
  if (shortfall) {
    return shortfall.length > 18 ? "数据有缺口" : shortfall;
  }
  const ivSec = isFiniteNum(result.interval_seconds) && result.interval_seconds > 0 ? result.interval_seconds : 60;
  const expectedMin = Math.floor((requestedHours * 3600) / ivSec);
  if (expectedMin >= 20 && result.point_count < expectedMin * 0.75) {
    return `样本 ${result.point_count}/${expectedMin}`;
  }
  return null;
}

export function computeSeriesStats(
  effectivePoints: readonly AlignedPoint[],
  result: PairSpreadQueryResult | null | undefined,
  reversed: boolean,
  requestedHours: number,
  baseSeries: readonly AlignedPoint[] | null,
  isBase: boolean,
  visible: boolean
): SeriesWindowStats {
  const funding = computeNetFundingSummary(result, reversed);
  const gapHint = extractGapHint(result, requestedHours);
  if (effectivePoints.length === 0) {
    return {
      latest: null,
      min: null,
      max: null,
      amplitude: null,
      mean: null,
      percentile: null,
      pointCount: 0,
      pearsonR: null,
      isBase,
      fundingSummary: funding.text,
      fundingTone: funding.tone,
      gapHint,
    };
  }
  let min = Infinity;
  let max = -Infinity;
  let sum = 0;
  for (const p of effectivePoints) {
    if (p.value < min) min = p.value;
    if (p.value > max) max = p.value;
    sum += p.value;
  }
  const latest = effectivePoints[effectivePoints.length - 1].value;
  const amplitude = max - min;
  const mean = sum / effectivePoints.length;
  const percentile = amplitude > 0 ? Math.max(0, Math.min(100, Math.round(((latest - min) / amplitude) * 100))) : 50;
  const pearsonR = !visible || !baseSeries ? null : isBase ? 1 : pearsonCorrelationByTime(baseSeries, effectivePoints);
  return {
    latest,
    min,
    max,
    amplitude,
    mean,
    percentile,
    pointCount: effectivePoints.length,
    pearsonR,
    isBase,
    fundingSummary: funding.text,
    fundingTone: funding.tone,
    gapHint,
  };
}

export function encodeCompareConfigToSearchParams(params: URLSearchParams, cfg: CompareUrlConfig): void {
  params.set("page", "pair-monitor");
  params.set("view", "compare");
  params.set("hours", String(clampCompareHours(cfg.hours)));
  params.set("interval_seconds", String(normalizeCompareInterval(cfg.hours, cfg.intervalSeconds)));
  params.set("c_layout", cfg.layout);
  params.set("c_scale", cfg.scale);
  params.set("c_diff", cfg.showDiffAB ? "1" : "0");
  const slim = cfg.items.slice(0, MAX_COMPARE_ITEMS).map((item) => ({
    l1: [
      item.leg1.exchange,
      item.leg1.market_type,
      item.leg1.symbol,
      normalizeLegDex(item.leg1) ?? "",
      item.leg1_raw_symbol ?? "",
      item.leg1_price_multiplier && item.leg1_price_multiplier !== 1 ? item.leg1_price_multiplier : 1,
      item.leg1_contract_size_multiplier ?? "",
    ],
    l2: [
      item.leg2.exchange,
      item.leg2.market_type,
      item.leg2.symbol,
      normalizeLegDex(item.leg2) ?? "",
      item.leg2_raw_symbol ?? "",
      item.leg2_price_multiplier && item.leg2_price_multiplier !== 1 ? item.leg2_price_multiplier : 1,
      item.leg2_contract_size_multiplier ?? "",
    ],
    m: item.leg2_multiplier !== 1 ? item.leg2_multiplier : 1,
    r: item.reversed ? 1 : 0,
  }));
  if (slim.length > 0) {
    params.set("c_items", JSON.stringify(slim));
  } else {
    params.delete("c_items");
  }
}

export function decodeCompareConfigFromSearchParams(params: URLSearchParams): CompareUrlConfig | null {
  if (params.get("view") !== "compare") return null;
  const hours = clampCompareHours(Number(params.get("hours") ?? 24));
  const intervalSeconds = normalizeCompareInterval(hours, Number(params.get("interval_seconds") ?? defaultIntervalForCompareHours(hours)));
  const rawLayout = params.get("c_layout");
  const layout: PairCompareLayout = rawLayout === "grid" ? "grid" : "overlay";
  const rawScale = params.get("c_scale");
  const scale: PairCompareScale = rawScale === "delta" || rawScale === "demean" ? rawScale : "abs";
  const showDiffAB = params.get("c_diff") === "1";

  const items: CompareItem[] = [];
  const seen = new Set<string>();
  const rawItems = params.get("c_items");
  if (rawItems) {
    try {
      const parsed = JSON.parse(rawItems);
      if (Array.isArray(parsed)) {
        for (const entry of parsed) {
          if (items.length >= MAX_COMPARE_ITEMS || !entry || typeof entry !== "object") continue;
          const l1 = (entry as { l1?: unknown }).l1;
          const l2 = (entry as { l2?: unknown }).l2;
          if (!Array.isArray(l1) || !Array.isArray(l2) || l1.length < 3 || l2.length < 3) continue;
          const ex1 = normalizeCompareExchange(String(l1[0] ?? ""));
          const ex2 = normalizeCompareExchange(String(l2[0] ?? ""));
          if (!SUPPORTED_EX_SET.has(ex1) || !SUPPORTED_EX_SET.has(ex2)) continue;
          const mt1: MarketType = l1[1] === "spot" ? "spot" : "future";
          const mt2: MarketType = l2[1] === "spot" ? "spot" : "future";
          if (!isPairSpreadLegSupported(ex1, mt1) || !isPairSpreadLegSupported(ex2, mt2)) continue;
          const sym1 = preserveCompareSymbol(String(l1[2] ?? ""), ex1);
          const sym2 = preserveCompareSymbol(String(l2[2] ?? ""), ex2);
          if (!sym1 || !sym2) continue;
          const leg1: PairSpreadLegQuery = {
            exchange: ex1,
            market_type: mt1,
            symbol: sym1,
            dex: ex1 === "hyperliquid" && mt1 === "future" ? (String(l1[3] ?? "").trim().toLowerCase() || undefined) : undefined,
          };
          const leg2: PairSpreadLegQuery = {
            exchange: ex2,
            market_type: mt2,
            symbol: sym2,
            dex: ex2 === "hyperliquid" && mt2 === "future" ? (String(l2[3] ?? "").trim().toLowerCase() || undefined) : undefined,
          };
          const rawMult = Number((entry as { m?: unknown }).m ?? 1);
          const mult = isFiniteNum(rawMult) && rawMult > 0 ? rawMult : 1;
          const id = buildCompareItemId(leg1, leg2, mult);
          if (seen.has(id)) continue;
          seen.add(id);
          const pm1 = Number(l1[5] ?? 1);
          const pm2 = Number(l2[5] ?? 1);
          const cm1 = l1[6] !== "" && l1[6] !== undefined && l1[6] !== null ? Number(l1[6]) : null;
          const cm2 = l2[6] !== "" && l2[6] !== undefined && l2[6] !== null ? Number(l2[6]) : null;
          items.push({
            id,
            leg1,
            leg2,
            leg2_multiplier: mult,
            leg1_raw_symbol: typeof l1[4] === "string" && l1[4].trim() ? l1[4].trim() : undefined,
            leg2_raw_symbol: typeof l2[4] === "string" && l2[4].trim() ? l2[4].trim() : undefined,
            leg1_price_multiplier: isFiniteNum(pm1) && pm1 > 0 ? pm1 : 1,
            leg2_price_multiplier: isFiniteNum(pm2) && pm2 > 0 ? pm2 : 1,
            leg1_contract_size_multiplier: isFiniteNum(cm1) && cm1 > 0 ? cm1 : undefined,
            leg2_contract_size_multiplier: isFiniteNum(cm2) && cm2 > 0 ? cm2 : undefined,
            reversed: (entry as { r?: unknown }).r === 1,
            visible: true,
            color: COMPARE_COLORS[items.length % COMPARE_COLORS.length],
          });
        }
      }
    } catch {
      // 忽略损坏的 URL 参数，回退为空列表
    }
  }
  return { items, hours, intervalSeconds, layout, scale, showDiffAB };
}

export function buildSinglePairUrlFromCompareItem(item: CompareItem, hours: number, intervalSeconds: number): string {
  const left = item.reversed ? item.leg2 : item.leg1;
  const right = item.reversed ? item.leg1 : item.leg2;
  const params = new URLSearchParams();
  params.set("page", "pair-monitor");
  params.set("leg1_exchange", left.exchange);
  params.set("leg1_market_type", left.market_type);
  params.set("leg1_symbol", left.symbol);
  if (normalizeLegDex(left)) params.set("leg1_dex", normalizeLegDex(left)!);
  params.set("leg2_exchange", right.exchange);
  params.set("leg2_market_type", right.market_type);
  params.set("leg2_symbol", right.symbol);
  if (normalizeLegDex(right)) params.set("leg2_dex", normalizeLegDex(right)!);
  params.set("leg2_multiplier", String(item.reversed && item.leg2_multiplier !== 1 ? Number((1 / item.leg2_multiplier).toPrecision(8)) : item.leg2_multiplier));
  params.set("hours", String(clampCompareHours(hours)));
  params.set("interval_seconds", String(normalizeCompareInterval(hours, intervalSeconds)));
  const leftRaw = item.reversed ? item.leg2_raw_symbol : item.leg1_raw_symbol;
  const rightRaw = item.reversed ? item.leg1_raw_symbol : item.leg2_raw_symbol;
  if (leftRaw) params.set("leg1_raw_symbol", leftRaw);
  if (rightRaw) params.set("leg2_raw_symbol", rightRaw);
  return `/?${params.toString()}`;
}

export function buildTriageQueryFromCompareItem(item: CompareItem): TriageDossierQuery {
  const left = item.reversed ? item.leg2 : item.leg1;
  const right = item.reversed ? item.leg1 : item.leg2;
  const leftRaw = item.reversed ? item.leg2_raw_symbol : item.leg1_raw_symbol;
  const rightRaw = item.reversed ? item.leg1_raw_symbol : item.leg2_raw_symbol;
  return {
    signal_id: null,
    draft_id: null,
    symbol: shortCompareSymbol(left.symbol) ? `${shortCompareSymbol(left.symbol)}USDT` : left.symbol,
    pair_type: `${left.market_type === "spot" ? "S" : "F"}${right.market_type === "spot" ? "S" : "F"}`,
    buy_exchange: left.exchange,
    buy_market_type: left.market_type,
    sell_exchange: right.exchange,
    sell_market_type: right.market_type,
    buy_raw_symbol: leftRaw ?? null,
    sell_raw_symbol: rightRaw ?? null,
    buy_hl_dex: normalizeLegDex(left) ?? null,
    sell_hl_dex: normalizeLegDex(right) ?? null,
    strategy_type: "SPREAD_REVERSION",
  };
}

export function buildTriageUrlFromCompareItem(item: CompareItem): string {
  const q = buildTriageQueryFromCompareItem(item);
  const params = new URLSearchParams();
  params.set("page", "triage");
  if (q.symbol) params.set("symbol", q.symbol);
  if (q.pair_type) params.set("pair_type", q.pair_type);
  if (q.buy_exchange) params.set("buy_exchange", q.buy_exchange);
  if (q.buy_market_type) params.set("buy_market_type", q.buy_market_type);
  if (q.sell_exchange) params.set("sell_exchange", q.sell_exchange);
  if (q.sell_market_type) params.set("sell_market_type", q.sell_market_type);
  if (q.buy_raw_symbol) params.set("buy_raw_symbol", q.buy_raw_symbol);
  if (q.sell_raw_symbol) params.set("sell_raw_symbol", q.sell_raw_symbol);
  if (q.buy_hl_dex) params.set("buy_hl_dex", q.buy_hl_dex);
  if (q.sell_hl_dex) params.set("sell_hl_dex", q.sell_hl_dex);
  return `/?${params.toString()}`;
}

export function formatTimeTick(timeSec: number, hours: number): string {
  const d = new Date(timeSec * 1000);
  const mo = String(d.getMonth() + 1).padStart(2, "0");
  const da = String(d.getDate()).padStart(2, "0");
  const hh = String(d.getHours()).padStart(2, "0");
  const mm = String(d.getMinutes()).padStart(2, "0");
  if (hours <= 24) return `${hh}:${mm}`;
  if (hours <= 168) return `${mo}-${da} ${hh}:${mm}`;
  return `${mo}-${da}`;
}
