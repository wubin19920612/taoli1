import dayjs from "dayjs";
import utc from "dayjs/plugin/utc";
import type { UTCTimestamp } from "lightweight-charts";
import type {
  PairSpreadCurrentLeg,
  PairSpreadFundingPoint,
  PairSpreadLegQuery,
  PairSpreadPoint,
  PairSpreadQueryResult,
  PairSpreadRealtimeFundingPoint,
  PremiumIndexPoint,
  PremiumIndexQueryResult
} from "../../api/types";
import { pairUsesRatio, ratioChartPoints } from "../../utils/pairRatio";

dayjs.extend(utc);
export type ValuePoint = { time: UTCTimestamp; value: number };
export type NetFundingSource = "minute_record" | "realtime" | "history";
export type NetFundingPoint = ValuePoint & {
  leftRate: number;
  rightRate: number;
  source: NetFundingSource;
};
export type PremiumBucketPoint = ValuePoint & {
  indexPrice: number | null;
  source?: string | null;
  isTwapAnchor?: boolean;
};
export type PremiumDiffPoint = ValuePoint & {
  leftPremium: number;
  rightPremium: number;
  exactIndexDiffPct: number | null;
  hasTwapAnchor?: boolean;
};
export type BaselinePoint = ValuePoint & {
  exact: boolean;
  premDiff: number;
  leftPremium: number;
  rightPremium: number;
};
export type BaselineKind = "exact" | "estimated" | "sparse" | "none";
export type ReadoutVerdictOptions = {
  baselineUnstable?: boolean;
};
export type PremiumCompareInput = {
  left: PremiumIndexQueryResult | null;
  right: PremiumIndexQueryResult | null;
  warnings?: string[];
};
export type ChartDataOptions = {
  premiumCompare?: PremiumCompareInput | null;
  fundingRecordSamples?: readonly PairSpreadRealtimeFundingPoint[] | null;
};

export const isFiniteNumber = (value: unknown): value is number => typeof value === "number" && Number.isFinite(value);
export const MAX_CHART_HOURS = 2160;

export function fundingSourceLabel(source: NetFundingSource): string {
  if (source === "minute_record") return "分钟记录";
  if (source === "realtime") return "实时";
  return "历史阶梯";
}

export function formatAxisPct(value: number, digits: number): string {
  if (!isFiniteNumber(value)) return "—";
  const rounded = Number(value.toFixed(digits));
  const normalized = Object.is(rounded, -0) || rounded === 0 ? 0 : rounded;
  return `${normalized.toFixed(digits)}%`;
}

export function legPremiumPlainText(value: number | null | undefined, isSpot: boolean): string {
  if (isSpot) return "现货基准（0.00%）";
  if (!isFiniteNumber(value)) return "溢价未知";
  if (value > 0.05) return `比自家现货贵 ${value.toFixed(2)}%（溢价）`;
  if (value < -0.05) return `比自家现货便宜 ${Math.abs(value).toFixed(2)}%（贴水）`;
  const rounded = Number(value.toFixed(2));
  const normalized = Object.is(rounded, -0) || rounded === 0 ? 0 : rounded;
  return `贴近自家现货（${normalized >= 0 ? "+" : ""}${normalized.toFixed(2)}%）`;
}

export function readoutVerdict(
  ratioMode: boolean,
  spreadVal: number | null | undefined,
  baselineVal: number | null | undefined,
  netRateVal: number | null | undefined,
  options?: ReadoutVerdictOptions
): { text: string; tone: "pos" | "neg" | "warn" | "muted" } | null {
  if (ratioMode || !isFiniteNumber(spreadVal)) return null;
  if (isFiniteNumber(baselineVal)) {
    if (options?.baselineUnstable) {
      if (isFiniteNumber(netRateVal) && netRateVal < 0) {
        return { text: "两所指数底线剧烈波动，勿按底线做回归 · 且当前付息", tone: "neg" };
      }
      return { text: "两所指数底线剧烈波动，勿按底线做回归", tone: "warn" };
    }
    const gap = spreadVal - baselineVal;
    if (spreadVal > 0.3 && gap <= 0.15) {
      if (isFiniteNumber(netRateVal) && netRateVal < 0) {
        return { text: "假价差（指数底线更高）· 且付息，无回归空间", tone: "neg" };
      }
      return { text: "假价差（两所指数差占满，无正向回归空间）", tone: "warn" };
    }
    if (gap >= 0.35) {
      const targetNote = Math.abs(baselineVal) >= 0.5
        ? `（回归看灰线 ${baselineVal >= 0 ? "+" : ""}${baselineVal.toFixed(1)}%）`
        : "";
      if (isFiniteNumber(netRateVal) && netRateVal < 0) {
        return { text: `有真实偏离 +${gap.toFixed(2)}%${targetNote} · 但当前付息`, tone: "warn" };
      }
      if (isFiniteNumber(netRateVal) && netRateVal >= 0) {
        return { text: `真定价偏离 +${gap.toFixed(2)}%${targetNote} · 顺风收息`, tone: "pos" };
      }
      return { text: `真定价偏离 +${gap.toFixed(2)}%${targetNote}`, tone: "pos" };
    }
    if (gap <= -0.35) {
      return { text: `反向偏离 ${gap.toFixed(2)}%（多左空右逆向，可切换方向）`, tone: "warn" };
    }
    if (spreadVal > 0.3 && isFiniteNumber(netRateVal) && netRateVal < 0) {
      return { text: "拿单付息（注意结算扣费）", tone: "neg" };
    }
    return { text: "贴近回归底线，暂无明显偏离", tone: "muted" };
  }
  if (spreadVal > 0.3 && isFiniteNumber(netRateVal) && netRateVal < 0) {
    return { text: "拿单付息（注意结算扣费）", tone: "neg" };
  }
  return null;
}

export function priceFormatFor(value: number | undefined, indexed = false) {
  const magnitude = Math.abs(value ?? 0);
  const precision = indexed || magnitude >= 1000 ? 2 : magnitude >= 1 ? 4 : 6;
  return { type: "price" as const, precision, minMove: 10 ** -precision };
}

// Naive API dates are UTC too. Last input wins within the same UTC second.
export function utcMs(value: string): number | null {
  const ms = dayjs.utc(value).valueOf();
  return Number.isFinite(ms) ? ms : null;
}

export function utcSeconds(value: string): UTCTimestamp | null {
  const ms = utcMs(value);
  return ms !== null ? Math.floor(ms / 1000) as UTCTimestamp : null;
}

export function exactAt<T extends { time: UTCTimestamp }>(rows: readonly T[], time: number): T | undefined {
  let low = 0;
  let high = rows.length - 1;
  while (low <= high) {
    const mid = (low + high) >>> 1;
    const midTime = rows[mid].time;
    if (midTime === time) return rows[mid];
    if (midTime < time) low = mid + 1;
    else high = mid - 1;
  }
  return undefined;
}

export function sortedTimed<T>(rows: readonly T[], date: (row: T) => string): (T & { time: UTCTimestamp })[] {
  const byTime = new Map<number, T & { time: UTCTimestamp }>();
  for (const row of rows) {
    const time = utcSeconds(date(row));
    if (time !== null) byTime.set(time, { ...row, time });
  }
  return [...byTime.values()].sort((a, b) => a.time - b.time);
}

export function indexPrices(points: ValuePoint[]): ValuePoint[] {
  const base = points.find((point) => isFiniteNumber(point.value) && point.value > 0)?.value;
  if (base === undefined) return [];
  return points.filter((point) => isFiniteNumber(point.value) && point.value > 0)
    .map((point) => ({ ...point, value: point.value / base * 100 }));
}

function matchesLeg(row: PairSpreadFundingPoint, leg: PairSpreadLegQuery): boolean {
  if (leg.market_type !== "future" || row.exchange.toLowerCase() !== leg.exchange.toLowerCase()) return false;
  if (leg.exchange.toLowerCase() !== "hyperliquid") return row.symbol.toUpperCase() === leg.symbol.toUpperCase();
  const identity = (symbol: string, dex?: string | null) => {
    const parts = symbol.split(":");
    const prefix = parts.length > 1 ? parts[0].toLowerCase() : undefined;
    const market = dex?.toLowerCase() || prefix || "main";
    if (prefix && prefix !== market) return null;
    return `${market}:${parts[parts.length - 1].toUpperCase()}`;
  };
  const key = identity(row.symbol, row.dex);
  return key !== null && key === identity(leg.symbol, leg.dex);
}

function hyperliquidEffectiveDex(leg: PairSpreadLegQuery | null | undefined): string {
  if (!leg || leg.exchange.trim().toLowerCase() !== "hyperliquid") return "";
  const parts = leg.symbol.split(":");
  const prefix = parts.length > 1 ? parts[0].trim().toLowerCase() : "";
  return leg.dex?.trim().toLowerCase() || prefix || "";
}

function shortLegSymbol(symbol: string): string {
  const bare = symbol.trim().toUpperCase().split(":").pop() ?? "";
  return bare.replace(/[-_/]?(USDT|USDC|BUSD|FDUSD|USD)$/i, "") || bare;
}

export function compactLegLabel(
  leg: PairSpreadLegQuery | null | undefined,
  peerLeg?: PairSpreadLegQuery | null,
  fallback = "—"
): string {
  if (!leg) return fallback;
  const exchange = leg.exchange.trim().toLowerCase();
  const dex = hyperliquidEffectiveDex(leg);
  const peerDex = hyperliquidEffectiveDex(peerLeg);
  const hasSubDex = Boolean((dex && dex !== "main") || (peerDex && peerDex !== "main"));
  const differentSymbol = Boolean(peerLeg && !sameUnderlyingSymbol(leg, peerLeg));
  if (!hasSubDex && !differentSymbol) return leg.exchange;
  const venue = exchange === "hyperliquid" ? `hl:${dex || "main"}` : leg.exchange;
  return `${venue} ${shortLegSymbol(leg.symbol)}`;
}

export function sameUnderlyingSymbol(left?: PairSpreadLegQuery | null, right?: PairSpreadLegQuery | null): boolean {
  if (!left || !right) return false;
  const normalize = (symbol: string) => {
    const bare = symbol.trim().toUpperCase().split(":").pop() ?? "";
    return bare.replace(/[-_/]?(USDT|USDC|BUSD|FDUSD|USD)$/i, "") || bare;
  };
  return normalize(left.symbol) === normalize(right.symbol);
}

export function historyRates(history: PairSpreadFundingPoint[], leg: PairSpreadLegQuery): ValuePoint[] {
  const byMinute = new Map<UTCTimestamp, ValuePoint>();
  // Match the exact exchange/market first, then round independently per leg.
  // Keep the latest record in each minute so duplicates cannot create extra bars.
  for (const row of sortedTimed(history.filter((row) => matchesLeg(row, leg) && isFiniteNumber(row.funding_rate_pct)), (row) => row.funding_time)) {
    const time = Math.round(row.time / 60) * 60 as UTCTimestamp;
    byMinute.set(time, { time, value: row.funding_rate_pct });
  }
  return [...byMinute.values()];
}

const ALWAYS_HOURLY_FUNDING_EXCHANGES = new Set(["hyperliquid", "lighter", "rh-lighter", "arcus"]);
const CEX_DEFAULT_EIGHT_HOUR_EXCHANGES = new Set(["binance", "okx", "bybit", "gate", "bitget", "aster"]);
const VALID_STANDARD_FUNDING_HOURS = new Set([1, 2, 4, 8]);

export function inferFundingIntervalHours(
  leg: PairSpreadLegQuery | undefined,
  currentLeg: PairSpreadCurrentLeg | null | undefined,
  history: PairSpreadFundingPoint[],
  options?: {
    premiumIntervalHours?: number | null;
    allowProtocolDefault?: boolean;
  }
): number | null {
  if (!leg || leg.market_type === "spot") return null;
  if (isFiniteNumber(currentLeg?.funding_interval_hours) && currentLeg.funding_interval_hours > 0) {
    return currentLeg.funding_interval_hours;
  }
  if (isFiniteNumber(options?.premiumIntervalHours) && options.premiumIntervalHours > 0) {
    return options.premiumIntervalHours;
  }
  if (options?.allowProtocolDefault !== false && ALWAYS_HOURLY_FUNDING_EXCHANGES.has(leg.exchange.toLowerCase())) {
    return 1;
  }
  const rates = historyRates(history, leg);
  if (rates.length >= 2) {
    const counts = new Map<number, { count: number; lastSeen: number }>();
    for (let i = 1; i < rates.length; i++) {
      const diffHours = Math.round((rates[i].time - rates[i - 1].time) / 3600);
      if (diffHours >= 1 && diffHours <= 24) {
        const prev = counts.get(diffHours);
        counts.set(diffHours, { count: (prev?.count ?? 0) + 1, lastSeen: i });
      }
    }
    let bestHours: number | null = null;
    let bestCount = 0;
    let bestLast = -1;
    for (const [hours, stat] of counts.entries()) {
      if (stat.count > bestCount || (stat.count === bestCount && stat.lastSeen > bestLast)) {
        bestHours = hours;
        bestCount = stat.count;
        bestLast = stat.lastSeen;
      }
    }
    if (bestHours !== null) return bestHours;
  }
  if (rates.length >= 1 && currentLeg?.funding_next_time) {
    const nextSec = utcSeconds(currentLeg.funding_next_time);
    const latestHist = rates[rates.length - 1];
    if (nextSec !== null && nextSec > latestHist.time) {
      const diffHours = Math.round((nextSec - latestHist.time) / 3600);
      if (VALID_STANDARD_FUNDING_HOURS.has(diffHours)) {
        return diffHours;
      }
    }
  }
  if (options?.allowProtocolDefault !== false && ALWAYS_HOURLY_FUNDING_EXCHANGES.has(leg.exchange.toLowerCase())) {
    return 1;
  }
  return null;
}

function historyIntervalAt(
  rates: readonly ValuePoint[],
  time: number,
  fallback: number,
  exchange?: string
): number {
  if (exchange && ALWAYS_HOURLY_FUNDING_EXCHANGES.has(exchange.toLowerCase())) return fallback;
  if (rates.length < 2) return fallback;
  let low = 0;
  let high = rates.length;
  while (low < high) {
    const mid = (low + high) >>> 1;
    if (rates[mid].time <= time) low = mid + 1;
    else high = mid;
  }
  const idx = low - 1;
  if (idx >= 1) {
    const diffHours = Math.round((rates[idx].time - rates[idx - 1].time) / 3600);
    if (VALID_STANDARD_FUNDING_HOURS.has(diffHours)) return diffHours;
  } else if (idx === 0) {
    const diffHours = Math.round((rates[1].time - rates[0].time) / 3600);
    if (VALID_STANDARD_FUNDING_HOURS.has(diffHours)) return diffHours;
  }
  return fallback;
}

function medianPositiveStep(times: readonly number[]): number | null {
  if (times.length < 2) return null;
  const diffs: number[] = [];
  for (let i = 1; i < times.length; i += 1) {
    const diff = times[i] - times[i - 1];
    if (diff > 0) diffs.push(diff);
  }
  if (!diffs.length) return null;
  diffs.sort((a, b) => a - b);
  return diffs[Math.floor(diffs.length / 2)];
}

function seriesMinMax(rows: readonly ValuePoint[]): [number, number] | null {
  let min = Infinity;
  let max = -Infinity;
  for (const row of rows) {
    if (!isFiniteNumber(row.value)) continue;
    if (row.value < min) min = row.value;
    if (row.value > max) max = row.value;
  }
  return Number.isFinite(min) && Number.isFinite(max) ? [min, max] : null;
}

export function netSettlements(history: PairSpreadFundingPoint[], left: PairSpreadLegQuery, right: PairSpreadLegQuery,
  direction: "long1_short2" | "short1_long2" = "long1_short2") {
  const leftRates = new Map(historyRates(history, left).map((row) => [row.time, row.value]));
  const rightRates = new Map(historyRates(history, right).map((row) => [row.time, row.value]));
  return [...new Set([...leftRates.keys(), ...rightRates.keys()])].sort((a, b) => a - b).map((time) => {
    const value = ((rightRates.get(time) ?? 0) - (leftRates.get(time) ?? 0)) * (direction === "long1_short2" ? 1 : -1);
    return { time, value, color: value >= 0 ? "#639922" : "#E24B4A" };
  });
}

function bucketizePremiumPoints(
  side: PremiumIndexQueryResult | null | undefined,
  bucketSec: number,
  currentBucketOverride?: UTCTimestamp | null
): PremiumBucketPoint[] {
  if (!side || !Array.isArray(side.points)) return [];
  const byBucket = new Map<UTCTimestamp, PremiumBucketPoint>();
  for (const row of sortedTimed(side.points, (item) => item.bucket_at)) {
    if (!isFiniteNumber(row.premium_pct)) continue;
    const bucket = Math.floor(row.time / bucketSec) * bucketSec as UTCTimestamp;
    if (
      currentBucketOverride !== undefined &&
      currentBucketOverride !== null &&
      row.source === "hyperliquid_current_anchor" &&
      bucket !== currentBucketOverride
    ) {
      continue;
    }
    const indexPrice = isFiniteNumber(row.index_price) && row.index_price > 0 ? row.index_price : null;
    byBucket.set(bucket, {
      time: bucket,
      value: row.premium_pct,
      indexPrice,
      source: row.source ?? null,
      isTwapAnchor: row.source === "hyperliquid_funding_premium"
    });
  }
  const cur = side.current;
  if (cur && isFiniteNumber(cur.premium_pct) && typeof cur.observed_at === "string") {
    const curSec = utcSeconds(cur.observed_at);
    if (curSec !== null) {
      const bucket = currentBucketOverride ?? (Math.floor(curSec / bucketSec) * bucketSec as UTCTimestamp);
      const indexPrice = isFiniteNumber(cur.index_price) && cur.index_price > 0 ? cur.index_price : null;
      byBucket.set(bucket, {
        time: bucket,
        value: cur.premium_pct,
        indexPrice,
        source: cur.source ?? null,
        isTwapAnchor: false
      });
    }
  }
  return [...byBucket.values()].sort((a, b) => a.time - b.time);
}

function buildPremiumDiffSeries(
  leftPremium: PremiumBucketPoint[],
  rightPremium: PremiumBucketPoint[],
  leftIsSpot: boolean,
  rightIsSpot: boolean
): PremiumDiffPoint[] {
  if (leftIsSpot && rightIsSpot) return [];
  if (leftIsSpot) {
    return rightPremium.map((right) => ({
      time: right.time,
      value: right.value,
      leftPremium: 0,
      rightPremium: right.value,
      exactIndexDiffPct: null,
      hasTwapAnchor: Boolean(right.isTwapAnchor)
    }));
  }
  if (rightIsSpot) {
    return leftPremium.map((left) => ({
      time: left.time,
      value: -left.value,
      leftPremium: left.value,
      rightPremium: 0,
      exactIndexDiffPct: null,
      hasTwapAnchor: Boolean(left.isTwapAnchor)
    }));
  }
  const rightByTime = new Map(rightPremium.map((row) => [row.time, row]));
  const diff: PremiumDiffPoint[] = [];
  for (const left of leftPremium) {
    const right = rightByTime.get(left.time);
    if (!right) continue;
    const exactIndexDiffPct =
      left.indexPrice !== null && right.indexPrice !== null
        ? (200 * (right.indexPrice - left.indexPrice)) / (right.indexPrice + left.indexPrice)
        : null;
    diff.push({
      time: left.time,
      value: right.value - left.value,
      leftPremium: left.value,
      rightPremium: right.value,
      exactIndexDiffPct,
      hasTwapAnchor: Boolean(left.isTwapAnchor || right.isTwapAnchor)
    });
  }
  return diff;
}

type MergedFundingSample = {
  time: UTCTimestamp;
  leftRate: number | null;
  rightRate: number | null;
  source: Exclude<NetFundingSource, "history">;
};

function mergeRealtimeFundingSamples(
  result: PairSpreadQueryResult | null,
  recordSamples: readonly PairSpreadRealtimeFundingPoint[] | null | undefined
): MergedFundingSample[] {
  const byTime = new Map<UTCTimestamp, MergedFundingSample>();
  for (const row of sortedTimed(result?.realtime_funding ?? [], (item) => item.bucket_at)) {
    const leftRate = isFiniteNumber(row.left_rate_pct) ? row.left_rate_pct : null;
    const rightRate = isFiniteNumber(row.right_rate_pct) ? row.right_rate_pct : null;
    if (leftRate === null && rightRate === null) continue;
    byTime.set(row.time, { time: row.time, leftRate, rightRate, source: "realtime" });
  }
  for (const row of sortedTimed(recordSamples ?? [], (item) => item.bucket_at)) {
    const leftRate = isFiniteNumber(row.left_rate_pct) ? row.left_rate_pct : null;
    const rightRate = isFiniteNumber(row.right_rate_pct) ? row.right_rate_pct : null;
    if (leftRate === null && rightRate === null) continue;
    byTime.set(row.time, { time: row.time, leftRate, rightRate, source: "minute_record" });
  }
  const current = result?.current;
  if (current) {
    const curTime = utcSeconds(current.observed_at);
    const leftRate = isFiniteNumber(current.leg1.funding_rate_pct) ? current.leg1.funding_rate_pct : null;
    const rightRate = isFiniteNumber(current.leg2.funding_rate_pct) ? current.leg2.funding_rate_pct : null;
    if (curTime !== null && (leftRate !== null || rightRate !== null)) {
      const existing = byTime.get(curTime);
      byTime.set(curTime, {
        time: curTime,
        leftRate: leftRate ?? existing?.leftRate ?? null,
        rightRate: rightRate ?? existing?.rightRate ?? null,
        source: existing?.source ?? "realtime"
      });
    }
  }
  return [...byTime.values()].sort((a, b) => a.time - b.time);
}

export function chartData(
  result: PairSpreadQueryResult | null,
  points: PairSpreadPoint[],
  options?: ChartDataOptions
) {
  const ratioMode = pairUsesRatio(result);
  const prices = sortedTimed(points, (row) => row.bucket_at);
  const spread = sortedTimed(ratioChartPoints(points, ratioMode), (row) => row.bucket_at)
    .filter((row) => isFiniteNumber(row.spread_pct)).map((row) => ({ time: row.time, value: row.spread_pct }));
  const priceLine = (field: "leg1_close" | "leg2_close") => {
    const line = prices.filter((row) => isFiniteNumber(row[field])).map((row) => ({ time: row.time, value: row[field] }));
    return ratioMode ? indexPrices(line) : line;
  };

  const leftIsSpot = result?.leg1.market_type === "spot";
  const rightIsSpot = result?.leg2.market_type === "spot";
  const leftHistory = result ? historyRates(result.funding_history, result.leg1) : [];
  const rightHistory = result ? historyRates(result.funding_history, result.leg2) : [];
  const leftAnchors = result ? historyRates(result.funding_anchors ?? [], result.leg1) : [];
  const rightAnchors = result ? historyRates(result.funding_anchors ?? [], result.leg2) : [];
  const windowStartSec = spread[0]?.time ?? null;

  const leadingAnchorFor = (history: ValuePoint[], anchors: ValuePoint[]): ValuePoint | null => {
    if (!anchors.length) return null;
    const firstHistTime = history[0]?.time ?? Infinity;
    const valid = anchors.filter((row) =>
      row.time < firstHistTime && (windowStartSec === null || row.time < windowStartSec)
    );
    return valid.length ? valid[valid.length - 1] : null;
  };
  const leftLeadingAnchor = leftIsSpot ? null : leadingAnchorFor(leftHistory, leftAnchors);
  const rightLeadingAnchor = rightIsSpot ? null : leadingAnchorFor(rightHistory, rightAnchors);
  // 真实时间戳的锚点序列仅用于费率周期推断，避免将图表时间轴拉早到窗口起点之前。
  const leftHistoryWithAnchor = leftLeadingAnchor ? [leftLeadingAnchor, ...leftHistory] : leftHistory;
  const rightHistoryWithAnchor = rightLeadingAnchor ? [rightLeadingAnchor, ...rightHistory] : rightHistory;
  const anchorFundingHistory = result
    ? (result.funding_anchors?.length ? [...result.funding_anchors, ...result.funding_history] : result.funding_history)
    : [];
  const mergedSamples = mergeRealtimeFundingSamples(result, options?.fundingRecordSamples);

  const rateLine = (side: "left" | "right", history: ValuePoint[], leadingAnchor: ValuePoint | null) => {
    const line = mergedSamples
      .map((row) => ({ time: row.time, value: side === "left" ? row.leftRate : row.rightRate }))
      .filter((row): row is ValuePoint => isFiniteNumber(row.value));
    if (line.length >= 2) return line;
    const latest = line[0];
    const base = latest ? [...history.filter((row) => row.time < latest.time), latest] : history;
    if (
      leadingAnchor &&
      windowStartSec !== null &&
      (base.length === 0 || base[0].time > windowStartSec)
    ) {
      return [{ time: windowStartSec, value: leadingAnchor.value }, ...base];
    }
    return base;
  };

  const leftFunding = rateLine("left", leftHistory, leftLeadingAnchor);
  const rightFunding = rateLine("right", rightHistory, rightLeadingAnchor);

  let leftIntervalHours = inferFundingIntervalHours(
    result?.leg1,
    result?.current?.leg1,
    anchorFundingHistory,
    { premiumIntervalHours: options?.premiumCompare?.left?.current?.funding_interval_hours }
  );
  let rightIntervalHours = inferFundingIntervalHours(
    result?.leg2,
    result?.current?.leg2,
    anchorFundingHistory,
    { premiumIntervalHours: options?.premiumCompare?.right?.current?.funding_interval_hours }
  );
  // 若对手腿已确认异于 8h（如 Hyperliquid 1h）而另一条主所 CEX 合约腿因短窗口/降级缺少周期，兜底按 8h 折算防拿 1h 硬减 8h
  if (!leftIsSpot && !rightIsSpot && result) {
    const leftEx = result.leg1.exchange.toLowerCase();
    const rightEx = result.leg2.exchange.toLowerCase();
    const hasFundingWarn = result.warnings.some((w) => w.includes("资金费") || w.includes("funding"));
    if (
      leftIntervalHours === null &&
      rightIntervalHours !== null &&
      rightIntervalHours !== 8 &&
      CEX_DEFAULT_EIGHT_HOUR_EXCHANGES.has(leftEx) &&
      (!hasFundingWarn || leftHistory.length === 0)
    ) {
      leftIntervalHours = 8;
    } else if (
      rightIntervalHours === null &&
      leftIntervalHours !== null &&
      leftIntervalHours !== 8 &&
      CEX_DEFAULT_EIGHT_HOUR_EXCHANGES.has(rightEx) &&
      (!hasFundingWarn || rightHistory.length === 0)
    ) {
      rightIntervalHours = 8;
    }
  }
  const hasHistoricalIntervalChange = (rates: readonly ValuePoint[], curIv: number | null, exchange: string) => {
    if (ALWAYS_HOURLY_FUNDING_EXCHANGES.has(exchange.toLowerCase())) return false;
    if (curIv === null || rates.length < 2) return false;
    for (let i = 1; i < rates.length; i += 1) {
      const diff = Math.round((rates[i].time - rates[i - 1].time) / 3600);
      if (VALID_STANDARD_FUNDING_HOURS.has(diff) && diff !== curIv) return true;
    }
    return false;
  };
  const mixedFundingIntervals = Boolean(
    !leftIsSpot &&
    !rightIsSpot &&
    leftIntervalHours !== null &&
    rightIntervalHours !== null &&
    (
      leftIntervalHours !== rightIntervalHours ||
      hasHistoricalIntervalChange(leftHistoryWithAnchor, leftIntervalHours, result?.leg1.exchange ?? "") ||
      hasHistoricalIntervalChange(rightHistoryWithAnchor, rightIntervalHours, result?.leg2.exchange ?? "")
    )
  );
  const netFundingUnit: "%/h" | "%" = mixedFundingIntervals ? "%/h" : "%";

  // 合成单条红绿实时净费率（优先分钟记录/实时点，历史段用已结算阶梯回退；异周期或中途切周期自动折算 %/h；现货腿恒视为 0%）
  const sampleByTime = new Map(mergedSamples.map((row) => [row.time, row]));
  const leftSamplePoints = mergedSamples
    .filter((row) => isFiniteNumber(row.leftRate))
    .map((row) => ({ time: row.time, value: row.leftRate! }));
  const rightSamplePoints = mergedSamples
    .filter((row) => isFiniteNumber(row.rightRate))
    .map((row) => ({ time: row.time, value: row.rightRate! }));

  const firstLeftSampleTime = leftSamplePoints[0]?.time ?? Infinity;
  const firstRightSampleTime = rightSamplePoints[0]?.time ?? Infinity;
  const leftFullTimeline: ValuePoint[] = leftIsSpot
    ? []
    : [...leftHistory.filter((row) => row.time < firstLeftSampleTime), ...leftSamplePoints];
  const rightFullTimeline: ValuePoint[] = rightIsSpot
    ? []
    : [...rightHistory.filter((row) => row.time < firstRightSampleTime), ...rightSamplePoints];
  const leftLookupTimeline: ValuePoint[] =
    leftLeadingAnchor && leftLeadingAnchor.time < firstLeftSampleTime
      ? [leftLeadingAnchor, ...leftFullTimeline]
      : leftFullTimeline;
  const rightLookupTimeline: ValuePoint[] =
    rightLeadingAnchor && rightLeadingAnchor.time < firstRightSampleTime
      ? [rightLeadingAnchor, ...rightFullTimeline]
      : rightFullTimeline;

  const baseFundingTimes = [
    ...new Set([
      ...leftFullTimeline.map((row) => row.time),
      ...rightFullTimeline.map((row) => row.time)
    ])
  ].sort((a, b) => a - b);
  const shouldInjectWindowStart = Boolean(
    windowStartSec !== null &&
    (leftLeadingAnchor || rightLeadingAnchor) &&
    (baseFundingTimes.length === 0 || baseFundingTimes[0] > windowStartSec)
  );
  const allFundingTimes = shouldInjectWindowStart && windowStartSec !== null
    ? [windowStartSec, ...baseFundingTimes]
    : baseFundingTimes;

  const netFunding: NetFundingPoint[] = [];
  for (const time of allFundingTimes) {
    const sample = sampleByTime.get(time);
    const leftRate = leftIsSpot ? 0 : (sample?.leftRate ?? latestAt(leftLookupTimeline, time)?.value ?? null);
    const rightRate = rightIsSpot ? 0 : (sample?.rightRate ?? latestAt(rightLookupTimeline, time)?.value ?? null);
    if (!isFiniteNumber(leftRate) || !isFiniteNumber(rightRate)) continue;
    const source: NetFundingSource = sample ? sample.source : "history";
    const leftEffIv = source === "history" && leftIntervalHours !== null
      ? historyIntervalAt(leftHistoryWithAnchor, time, leftIntervalHours, result?.leg1.exchange)
      : leftIntervalHours;
    const rightEffIv = source === "history" && rightIntervalHours !== null
      ? historyIntervalAt(rightHistoryWithAnchor, time, rightIntervalHours, result?.leg2.exchange)
      : rightIntervalHours;
    const value = mixedFundingIntervals && leftEffIv !== null && rightEffIv !== null
      ? rightRate / rightEffIv - leftRate / leftEffIv
      : rightRate - leftRate;
    netFunding.push({ time, value, leftRate, rightRate, source });
  }

  // 溢价指数标准时间桶对齐 + 溢价差（口径与 intervalMinutesParam 一致：优先采用溢价返回粒度，非 60s 整倍回退 60s）
  const returnedPremIntervalMin = [
    options?.premiumCompare?.left?.interval_minutes,
    options?.premiumCompare?.right?.interval_minutes
  ].find((value): value is number => isFiniteNumber(value) && value > 0);
  const rawResultSec = result
    ? (isFiniteNumber(result.interval_seconds) && result.interval_seconds > 0
        ? result.interval_seconds
        : (result.interval_minutes || 1) * 60)
    : 60;
  const fallbackPremBucketSec = rawResultSec >= 60 && rawResultSec % 60 === 0 ? rawResultSec : 60;
  const bucketSec = Math.max(60, returnedPremIntervalMin ? returnedPremIntervalMin * 60 : fallbackPremBucketSec);

  // 双腿并发拉取 current 时若跨过分/5m 边界（|差值| <= 120s），统一向前对齐到较新的实时桶，
  // 既防双腿实时 index_price 错桶丢精确底线，又避免向旧桶回退覆盖已收盘历史桶或 HL 整点锚点
  let sharedCurrentBucket: UTCTimestamp | null = null;
  if (!leftIsSpot && !rightIsSpot) {
    const leftCur = options?.premiumCompare?.left?.current;
    const rightCur = options?.premiumCompare?.right?.current;
    const leftCurSec = leftCur && isFiniteNumber(leftCur.premium_pct) && typeof leftCur.observed_at === "string"
      ? utcSeconds(leftCur.observed_at)
      : null;
    const rightCurSec = rightCur && isFiniteNumber(rightCur.premium_pct) && typeof rightCur.observed_at === "string"
      ? utcSeconds(rightCur.observed_at)
      : null;
    if (leftCurSec !== null && rightCurSec !== null && Math.abs(leftCurSec - rightCurSec) <= 120) {
      sharedCurrentBucket = Math.floor(Math.max(leftCurSec, rightCurSec) / bucketSec) * bucketSec as UTCTimestamp;
    }
  }

  const leftPremium = leftIsSpot ? [] : bucketizePremiumPoints(options?.premiumCompare?.left, bucketSec, sharedCurrentBucket);
  const rightPremium = rightIsSpot ? [] : bucketizePremiumPoints(options?.premiumCompare?.right, bucketSec, sharedCurrentBucket);
  const canOverlayPremiumDiff = Boolean(
    !ratioMode &&
    result &&
    result.leg2_multiplier === 1 &&
    sameUnderlyingSymbol(result.leg1, result.leg2)
  );
  const premiumDiff = canOverlayPremiumDiff
    ? buildPremiumDiffSeries(leftPremium, rightPremium, leftIsSpot, rightIsSpot)
    : [];

  // 回归底线（两所指数差）：有真实双腿 index_price 时直接算精确指数差；无 index_price 时按「盘面价差 − 两腿溢价差」推算
  // 禁止拿 Hyperliquid 滞后 1h TWAP 锚点（hasTwapAnchor）与瞬时盘面价差相减伪造历史回归底线
  const spreadByBucket = new Map<number, number>();
  for (const pt of spread) {
    const bucket = Math.floor(pt.time / bucketSec) * bucketSec;
    if (!spreadByBucket.has(bucket)) {
      spreadByBucket.set(bucket, pt.value);
    }
  }
  const indexBaseline: BaselinePoint[] = [];
  for (const pt of premiumDiff) {
    if (pt.exactIndexDiffPct !== null) {
      indexBaseline.push({
        time: pt.time,
        value: pt.exactIndexDiffPct,
        exact: true,
        premDiff: pt.value,
        leftPremium: pt.leftPremium,
        rightPremium: pt.rightPremium
      });
    } else if (!pt.hasTwapAnchor) {
      const spreadVal = exactAt(spread, pt.time)?.value ?? spreadByBucket.get(pt.time);
      if (isFiniteNumber(spreadVal)) {
        indexBaseline.push({
          time: pt.time,
          value: spreadVal - pt.value,
          exact: false,
          premDiff: pt.value,
          leftPremium: pt.leftPremium,
          rightPremium: pt.rightPremium
        });
      }
    }
  }

  const spreadMedianStepSec = medianPositiveStep(spread.map((pt) => pt.time));
  const effectiveStepSec = Math.max(bucketSec, spreadMedianStepSec ?? bucketSec);
  const leftPremiumSparse = Boolean(
    leftPremium.length > 0 && (
      leftPremium.length === 1 ||
      leftPremium.some((pt) => pt.isTwapAnchor) ||
      (medianPositiveStep(leftPremium.map((pt) => pt.time)) ?? 0) > effectiveStepSec * 2
    )
  );
  const rightPremiumSparse = Boolean(
    rightPremium.length > 0 && (
      rightPremium.length === 1 ||
      rightPremium.some((pt) => pt.isTwapAnchor) ||
      (medianPositiveStep(rightPremium.map((pt) => pt.time)) ?? 0) > effectiveStepSec * 2
    )
  );
  const hasTwapPremiumAnchor = leftPremium.some((pt) => pt.isTwapAnchor) || rightPremium.some((pt) => pt.isTwapAnchor);

  const exactCount = indexBaseline.filter((pt) => pt.exact).length;
  const baselineMedianStepSec = medianPositiveStep(indexBaseline.map((pt) => pt.time));
  let baselineKind: BaselineKind = "none";
  if (indexBaseline.length > 0) {
    const isDenseEnough = baselineMedianStepSec !== null && baselineMedianStepSec <= effectiveStepSec * 2;
    if (exactCount >= 2 && exactCount / indexBaseline.length >= 0.5 && isDenseEnough) {
      baselineKind = "exact";
    } else if (indexBaseline.length === 1 || hasTwapPremiumAnchor || !isDenseEnough) {
      baselineKind = "sparse";
    } else {
      baselineKind = "estimated";
    }
  }
  const hasExactBaseline = baselineKind === "exact";
  const hasExactLatestBaseline = Boolean(indexBaseline.length > 0 && indexBaseline[indexBaseline.length - 1].exact);

  // 底线稳定性护栏：两所指数自身振幅剧烈失真时，停用“真实可回归”绿阴影防反向误导
  let baselineUnstable = false;
  if ((baselineKind === "exact" || baselineKind === "estimated") && indexBaseline.length >= 3 && spread.length >= 2) {
    const firstBase = indexBaseline[0].time;
    const lastBase = indexBaseline[indexBaseline.length - 1].time;
    const baseRange = seriesMinMax(indexBaseline);
    const coveredSpread = spread.filter((pt) => pt.time >= firstBase && pt.time <= lastBase + bucketSec);
    const spreadRange = seriesMinMax(coveredSpread);
    if (baseRange && spreadRange && coveredSpread.length >= 2) {
      const baseSpan = baseRange[1] - baseRange[0];
      const spreadSpan = spreadRange[1] - spreadRange[0];
      baselineUnstable = (baseSpan >= 1.8 && baseSpan > spreadSpan * 1.35) || baseSpan >= 3.5;
    }
  }

  return {
    ratioMode,
    prices,
    spread,
    left: priceLine("leg1_close"),
    right: priceLine("leg2_close"),
    leftFunding,
    rightFunding,
    settlements: result ? netSettlements(result.funding_history, result.leg1, result.leg2) : [],
    netFunding,
    netFundingUnit,
    mixedFundingIntervals,
    leftIntervalHours,
    rightIntervalHours,
    leftIsSpot,
    rightIsSpot,
    leftPremium,
    rightPremium,
    leftPremiumSparse,
    rightPremiumSparse,
    hasTwapPremiumAnchor,
    premiumDiff,
    indexBaseline,
    baselineKind,
    hasExactBaseline,
    hasExactLatestBaseline,
    baselineUnstable,
    canOverlayPremiumDiff,
    premiumBucketSec: bucketSec
  };
}

// Existing spread = 200 * (right - left) / (right + left); ratio = left / right.
export function thresholdMetric(percent: number, ratioMode: boolean): number | null {
  if (!isFiniteNumber(percent)) return null;
  if (!ratioMode) return percent;
  return percent > -200 && percent < 200 ? (200 - percent) / (200 + percent) : null;
}

export function latestAt<T extends { time: number }>(rows: readonly T[], time: number): T | undefined {
  let low = 0, high = rows.length;
  while (low < high) {
    const mid = (low + high) >>> 1;
    if (rows[mid].time <= time) low = mid + 1;
    else high = mid;
  }
  return rows[low - 1];
}

export function latestWithin<T extends { time: number }>(
  rows: readonly T[],
  time: number,
  maxAgeSec: number
): T | undefined {
  const row = latestAt(rows, time);
  return row && time - row.time <= maxAgeSec ? row : undefined;
}

export type SpreadTurningPoint = {
  index: number;
  point: ValuePoint;
  kind: "peak" | "trough";
};

type TurnCandidate = {
  index: number;
  kind: "peak" | "trough";
  score: number;
};

function turningScore(values: number[], index: number, kind: "peak" | "trough", windowSize: number): number {
  const start = Math.max(0, index - windowSize);
  const end = Math.min(values.length - 1, index + windowSize);
  if (index <= start || index >= end) return 0;
  const value = values[index];
  if (kind === "peak") {
    let leftMin = Infinity;
    for (let i = start; i < index; i += 1) if (values[i] < leftMin) leftMin = values[i];
    let rightMin = Infinity;
    for (let i = index + 1; i <= end; i += 1) if (values[i] < rightMin) rightMin = values[i];
    return Math.min(value - leftMin, value - rightMin);
  }
  let leftMax = -Infinity;
  for (let i = start; i < index; i += 1) if (values[i] > leftMax) leftMax = values[i];
  let rightMax = -Infinity;
  for (let i = index + 1; i <= end; i += 1) if (values[i] > rightMax) rightMax = values[i];
  return Math.min(leftMax - value, rightMax - value);
}

function tryAddTurnCandidate(
  selected: TurnCandidate[],
  candidate: TurnCandidate,
  maxLabels: number,
  minIndexDistance: number
): boolean {
  if (selected.length >= maxLabels) return false;
  if (selected.some((item) => item.index === candidate.index)) return false;
  if (selected.some((item) => Math.abs(item.index - candidate.index) < minIndexDistance)) return false;
  selected.push(candidate);
  return true;
}

// 复用原版价差图转折点显著度与分段补齐算法，输出按时间严格升序排列的波峰/波谷标注
export function spreadTurningPoints(
  rawPoints: readonly ValuePoint[],
  maxLabels = 10,
  ratioMode = false
): SpreadTurningPoint[] {
  if (rawPoints.length < 3 || maxLabels <= 0) return [];
  let strictlySorted = true;
  for (let i = 0; i < rawPoints.length; i += 1) {
    if (!isFiniteNumber(rawPoints[i].value) || (i > 0 && rawPoints[i].time <= rawPoints[i - 1].time)) {
      strictlySorted = false;
      break;
    }
  }
  let points: readonly ValuePoint[] = rawPoints;
  if (!strictlySorted) {
    const byTime = new Map<UTCTimestamp, ValuePoint>();
    for (const point of rawPoints) {
      if (isFiniteNumber(point.value)) byTime.set(point.time, point);
    }
    points = [...byTime.values()].sort((a, b) => a.time - b.time);
    if (points.length < 3) return [];
  }

  const values = points.map((point) => point.value);
  let minValue = Infinity;
  let maxValue = -Infinity;
  let minIndex = 0;
  let maxIndex = 0;
  for (let i = 0; i < values.length; i += 1) {
    const v = values[i];
    if (v < minValue) { minValue = v; minIndex = i; }
    if (v > maxValue) { maxValue = v; maxIndex = i; }
  }
  const span = maxValue - minValue;
  if (!Number.isFinite(span) || span <= 0) return [];

  const localWindowSize = Math.max(2, Math.floor(points.length / 160));
  const contextWindowSize = Math.max(localWindowSize + 2, Math.floor(points.length / 45));
  const minProminence = ratioMode ? span * 0.0035 : Math.max(0.006, span * 0.0035);
  const candidates: TurnCandidate[] = [];
  let previousDirection = 0;

  for (let index = 1; index < points.length; index += 1) {
    const delta = values[index] - values[index - 1];
    const direction = delta > 0 ? 1 : delta < 0 ? -1 : 0;
    if (direction === 0) continue;
    if (previousDirection !== 0 && direction !== previousDirection) {
      const turnIndex = index - 1;
      const kind = previousDirection > 0 && direction < 0 ? "peak" : "trough";
      const localScore = turningScore(values, turnIndex, kind, localWindowSize);
      const contextScore = turningScore(values, turnIndex, kind, contextWindowSize);
      const score = Math.max(localScore * 1.25, contextScore);
      if (score >= minProminence) {
        candidates.push({ index: turnIndex, kind, score });
      }
    }
    previousDirection = direction;
  }

  candidates.push({ index: maxIndex, kind: "peak", score: span });
  if (minIndex !== maxIndex) {
    candidates.push({ index: minIndex, kind: "trough", score: span });
  }

  const ranked = candidates.sort((a, b) => b.score - a.score);
  const minIndexDistance = Math.max(4, Math.floor(points.length / 26));
  const selected: TurnCandidate[] = [];
  const primaryBudget = Math.max(4, Math.floor(maxLabels * 0.5));

  for (const candidate of ranked) {
    tryAddTurnCandidate(selected, candidate, primaryBudget, minIndexDistance);
    if (selected.length >= primaryBudget) break;
  }

  const segmentCount = Math.min(8, Math.max(4, Math.ceil(points.length / 90)));
  const segmentSize = Math.ceil(points.length / segmentCount);
  for (let seg = 0; seg < segmentCount; seg += 1) {
    const start = seg * segmentSize;
    const end = Math.min(points.length - 1, start + segmentSize - 1);
    if (selected.some((item) => item.index >= start && item.index <= end)) continue;
    const candidate = ranked.find(
      (item) =>
        item.index >= start &&
        item.index <= end &&
        selected.every((picked) => Math.abs(picked.index - item.index) >= minIndexDistance)
    );
    if (candidate) tryAddTurnCandidate(selected, candidate, maxLabels, minIndexDistance);
  }

  while (selected.length < maxLabels) {
    const byIndex = [...selected].sort((a, b) => a.index - b.index);
    const gaps = [
      { start: 0, end: byIndex[0]?.index ?? points.length - 1 },
      ...byIndex.slice(0, -1).map((item, idx) => ({ start: item.index, end: byIndex[idx + 1].index })),
      { start: byIndex[byIndex.length - 1]?.index ?? 0, end: points.length - 1 }
    ]
      .map((gap) => ({ ...gap, size: gap.end - gap.start }))
      .filter((gap) => gap.size >= minIndexDistance * 2)
      .sort((a, b) => b.size - a.size);

    let added = false;
    for (const gap of gaps) {
      const candidate = ranked.find(
        (item) =>
          item.index > gap.start &&
          item.index < gap.end &&
          selected.every((picked) => Math.abs(picked.index - item.index) >= minIndexDistance)
      );
      if (candidate && tryAddTurnCandidate(selected, candidate, maxLabels, minIndexDistance)) {
        added = true;
        break;
      }
    }
    if (!added) break;
  }

  return selected
    .sort((a, b) => a.index - b.index)
    .map(({ index, kind }) => ({ index, point: points[index], kind }));
}
