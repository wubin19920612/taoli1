import type {
  AdlLevel,
  AstroStepTier,
  CardRiskLevel,
  CardState,
  CardToggleField,
  LiqLevel,
  PremiumSource,
  WebAstroCard,
  WebAstroCardRiskMetrics,
  WebAstroIntervalTransition,
  WebAstroSwitchStatus,
} from "../../api/astroCards";

const DEFAULT_LIVE_LIQ_NOTE =
  "已接入交易所实盘强平价与整户 MMR；全仓共享腿受同账户全部仓位联动影响，GC 双情景为线性下界（未含阶梯跳档）。";
const DEFAULT_ADL_PROXY_NOTE =
  "市场级被减仓风险启发式（代入卡面杠杆），非交易所账户实际 ADL 队列档位。";

export function resolveLiqNote(risk: Pick<WebAstroCardRiskMetrics, "liq_note" | "data_source" | "mmr_assumption_pct">): string {
  const raw = (risk.liq_note || "").trim();
  if (raw) return raw;
  if (risk.data_source === "live") return DEFAULT_LIVE_LIQ_NOTE;
  const mmr = Number.isFinite(risk.mmr_assumption_pct) ? risk.mmr_assumption_pct.toFixed(2) : "1.00";
  return `按单腿逐仓理论估算（假设 MMR≈${mmr}%，不含资金费累计与阶梯 MMR）；全仓或 gc-* 跨所账户受同账户其他仓位盈亏共享影响，真实强平价可能更高或更低，请以交易所实盘为准。`;
}

export function resolveAdlProxyNote(risk: Pick<WebAstroCardRiskMetrics, "adl_proxy_note">): string {
  const raw = (risk.adl_proxy_note || "").trim();
  return raw || DEFAULT_ADL_PROXY_NOTE;
}

export function formatPct(val: number | null | undefined, digits = 2, signed = false): string {
  if (val === null || val === undefined || !Number.isFinite(val)) return "—";
  const sign = signed && val > 0 ? "+" : "";
  return `${sign}${val.toFixed(digits)}%`;
}

export function formatUsdt(val: number | null | undefined, digits = 1): string {
  if (val === null || val === undefined || !Number.isFinite(val)) return "—";
  return `${val.toLocaleString(undefined, {
    minimumFractionDigits: digits,
    maximumFractionDigits: digits,
  })} U`;
}

export function formatCompactNum(val: number | null | undefined, maxDigits = 4): string {
  if (val === null || val === undefined || !Number.isFinite(val)) return "—";
  return Number(val.toFixed(maxDigits)).toString();
}

export function formatCountdown(seconds: number | null | undefined): string {
  if (seconds === null || seconds === undefined || !Number.isFinite(seconds)) return "—";
  const clamped = Math.max(0, Math.floor(seconds));
  const h = Math.floor(clamped / 3600);
  const m = Math.floor((clamped % 3600) / 60);
  const s = clamped % 60;
  if (h > 0) {
    return `${h}:${String(m).padStart(2, "0")}:${String(s).padStart(2, "0")}`;
  }
  return `${String(m).padStart(2, "0")}:${String(s).padStart(2, "0")}`;
}

export interface CardTypeMeta {
  code: string;
  shortTitle: string;
  cssMod: "ff" | "sf" | "fr" | "sr" | "fs" | "ss" | "other";
  color: string;
}

/** 统一卡片类型元数据：FF/SF/FR/SR（含 FS/SS 兜底）四色高辨识度徽章与中文含义 */
export function cardTypeMeta(pairType: string | null | undefined): CardTypeMeta {
  const up = (pairType || "FF").trim().toUpperCase();
  switch (up) {
    case "FF":
      return { code: "FF", shortTitle: "永续-永续 · 价差", cssMod: "ff", color: "#2563eb" };
    case "SF":
      return { code: "SF", shortTitle: "现货-永续 · 价差", cssMod: "sf", color: "#10b981" };
    case "FR":
      return { code: "FR", shortTitle: "永续-永续 · 比值", cssMod: "fr", color: "#8b5cf6" };
    case "SR":
      return { code: "SR", shortTitle: "现货-永续 · 比值", cssMod: "sr", color: "#f97316" };
    case "FS":
      return { code: "FS", shortTitle: "永续-现货 · 价差", cssMod: "fs", color: "#0ea5e9" };
    case "SS":
      return { code: "SS", shortTitle: "现货-现货 · 价差", cssMod: "ss", color: "#14b8a6" };
    default:
      return { code: up || "FF", shortTitle: up || "未知类型", cssMod: "other", color: "#64748b" };
  }
}

/** 买腿是否为现货（覆盖 SF / SR / SS） */
export function isSpotBuyLeg(pairType: string | null | undefined): boolean {
  return (pairType || "").trim().toUpperCase().startsWith("S");
}

/** 卖腿是否为现货（覆盖 FS / SS） */
export function isSpotSellLeg(pairType: string | null | undefined): boolean {
  const up = (pairType || "").trim().toUpperCase();
  return up.length >= 2 && up[1] === "S";
}

/**
 * 纯展示卡名格式化：
 * - 两腿交易对相同（如 XDP-XDP / AEON-AEON / A-B-A-B）折叠为单个（XDP / AEON / A-B）；
 * - 两腿交易对不同（如 OAI-OPENAI / GOLD-XAU / 1000PEPE-PEPE）完整双列；
 * - 仅用于 UI 展示，底层写接口与 L3 删卡/改参校验仍使用原始 card.name。
 */
export function formatCardDisplayTitle(card: Pick<WebAstroCard, "name">): string {
  const raw = (card.name || "").trim();
  if (!raw) return "(未命名)";
  const hyphenIdx = raw.indexOf("-");
  if (hyphenIdx > 0) {
    const mid = Math.floor(raw.length / 2);
    if (raw.length % 2 === 1 && raw[mid] === "-") {
      const leftHalf = raw.slice(0, mid).trim();
      const rightHalf = raw.slice(mid + 1).trim();
      if (leftHalf && rightHalf && leftHalf.toUpperCase() === rightHalf.toUpperCase()) {
        return leftHalf;
      }
    }
    const left = raw.slice(0, hyphenIdx).trim();
    const right = raw.slice(hyphenIdx + 1).trim();
    if (left && right && left.toUpperCase() === right.toUpperCase()) {
      return left;
    }
  }
  return raw;
}

export function stateTagMeta(state: CardState): { label: string; color: string } {
  switch (state) {
    case "running":
      return { label: "运行可开", color: "green" };
    case "open_disabled":
      return { label: "已禁开/仅平", color: "blue" };
    case "close_disabled":
      return { label: "已禁平", color: "orange" };
    default:
      return { label: "已暂停", color: "default" };
  }
}

export function riskLevelMeta(level: CardRiskLevel): { label: string; color: string } {
  switch (level) {
    case "L0":
      return { label: "L0 刹车", color: "cyan" };
    case "L1":
      return { label: "L1 常规", color: "blue" };
    case "L2":
      return { label: "L2 运行态", color: "gold" };
    case "L3":
      return { label: "L3 高危实盘", color: "red" };
  }
}

export function liqLevelColor(level: LiqLevel): string | undefined {
  switch (level) {
    case "breached":
    case "danger":
      return "red";
    case "warn":
      return "orange";
    case "safe":
      return "green";
    default:
      return undefined;
  }
}

export function adlLevelMeta(level: AdlLevel): { label: string; color: string } {
  switch (level) {
    case "BLOCKED":
      return { label: "极高", color: "red" };
    case "HIGH":
      return { label: "高", color: "volcano" };
    case "MEDIUM":
      return { label: "中", color: "gold" };
    case "LOW":
      return { label: "低", color: "green" };
    default:
      return { label: "—", color: "default" };
  }
}

export function premiumSourceLabel(src: PremiumSource): string {
  switch (src) {
    case "native":
      return "交易所原生溢价";
    case "mark_index_calc":
      return "标价/指价推算";
    case "spot_zero":
      return "现货腿(0)";
    default:
      return "行情缺失";
  }
}

export function isL0Toggle(card: WebAstroCard, field: CardToggleField, nextValue: boolean): boolean {
  if (field === "disableOpen" && !card.disable_open && nextValue) return true;
  if (field === "status" && card.status && !nextValue && !card.holding) return true;
  return false;
}

export function toggleFieldLabel(field: CardToggleField): string {
  switch (field) {
    case "status":
      return "总开关(启用卡片)";
    case "disableOpen":
      return "禁止开仓";
    case "disableClose":
      return "禁止平仓";
  }
}

/** Triage 判定卡片变更是否可能影响 conflict_preview 动作分类（暂停空仓 vs 运行/持仓） */
export function cardConflictBucket(card: WebAstroCard): "paused_empty" | "active_or_holding" {
  if (!card.status && card.disable_open && !card.holding) {
    return "paused_empty";
  }
  return "active_or_holding";
}

/** 严格 HH:MM:SS 零补齐倒计时（对齐 Astro 原生「费率结算: 02:36:49 / 02:36:49」格式） */
export function formatHmsCountdown(seconds: number | null | undefined): string {
  if (seconds === null || seconds === undefined || !Number.isFinite(seconds)) return "--";
  const clamped = Math.max(0, Math.floor(seconds));
  const h = Math.floor(clamped / 3600);
  const m = Math.floor((clamped % 3600) / 60);
  const s = clamped % 60;
  return `${String(h).padStart(2, "0")}:${String(m).padStart(2, "0")}:${String(s).padStart(2, "0")}`;
}

/** 从单腿 ISO 结算时间推导本地走表剩余秒数（无时间戳时可按需回退） */
export function remainingSecondsFromIso(
  iso: string | null | undefined,
  nowMs: number,
  fallbackSeconds?: number | null,
  elapsedSinceFetchS = 0
): number | null {
  if (iso) {
    const targetMs = Date.parse(iso);
    if (Number.isFinite(targetMs)) {
      return Math.max(0, Math.floor((targetMs - nowMs) / 1000));
    }
  }
  if (fallbackSeconds !== null && fallbackSeconds !== undefined && Number.isFinite(fallbackSeconds)) {
    return Math.max(0, Math.floor(fallbackSeconds - elapsedSinceFetchS));
  }
  return null;
}

const LOCAL_TIME_FORMATTER = new Intl.DateTimeFormat(undefined, {
  hour: "2-digit",
  minute: "2-digit",
  second: "2-digit",
});
const LOCAL_TIME_CACHE = new Map<string, string>();
const LOCAL_TIME_CACHE_MAX = 256;

/** 单例 Intl.DateTimeFormat + 有界缓存，避免 65 卡每次 render 重复 new Date().toLocaleTimeString() */
export function formatLocalTimeCached(iso: string | null | undefined): string {
  if (!iso) return "—";
  const cached = LOCAL_TIME_CACHE.get(iso);
  if (cached !== undefined) return cached;
  const parsedMs = Date.parse(iso);
  if (!Number.isFinite(parsedMs)) return "—";
  const formatted = LOCAL_TIME_FORMATTER.format(parsedMs);
  if (LOCAL_TIME_CACHE.size >= LOCAL_TIME_CACHE_MAX) {
    LOCAL_TIME_CACHE.clear();
  }
  LOCAL_TIME_CACHE.set(iso, formatted);
  return formatted;
}

/** 价格自适应精度（空值/0 按 Astro 显示 0.0000，微小币种保留 5~6 位防截断） */
export function formatAstroPrice(val: number | null | undefined): string {
  if (val === null || val === undefined || !Number.isFinite(val) || val === 0) return "0.0000";
  const abs = Math.abs(val);
  if (abs >= 1000) return val.toFixed(2);
  if (abs >= 1) return val.toFixed(4);
  if (abs >= 0.01) return val.toFixed(5);
  return val.toFixed(6);
}

/** 数量自适应精度（0 按 Astro 显示 0.0000，非零去尾零保留最多 4 位） */
export function formatAstroQty(val: number | null | undefined): string {
  if (val === null || val === undefined || !Number.isFinite(val) || val === 0) return "0.0000";
  const abs = Math.abs(val);
  if (abs >= 1000) return Number(val.toFixed(2)).toString();
  return Number(val.toFixed(4)).toString();
}

/** 仓位价值 / 限额紧凑无单位数值（0 显示 0，非零整数或 1 位小数） */
export function formatAstroAmount(val: number | null | undefined): string {
  if (val === null || val === undefined || !Number.isFinite(val) || Math.abs(val) < 1e-9) return "0";
  if (Math.abs(val) >= 100) return String(Math.round(val));
  return Number(val.toFixed(1)).toString();
}

/** 溢价指数紧凑数值（0 显 0，非零保留 4 位小数，缺省显 --） */
export function formatAstroPremium(val: number | null | undefined): string {
  if (val === null || val === undefined || !Number.isFinite(val)) return "--";
  if (Math.abs(val) < 1e-8) return "0";
  return val.toFixed(4);
}

/** 资金费率紧凑数值（0 显 0，非零去多余尾零保留 3~4 位） */
export function formatAstroFunding(val: number | null | undefined, signed = false): string {
  if (val === null || val === undefined || !Number.isFinite(val)) return "--";
  if (Math.abs(val) < 1e-7) return "0";
  const rounded = Number(val.toFixed(4));
  const str = Number(rounded.toFixed(3)) === rounded ? rounded.toFixed(3).replace(/0+$/, "").replace(/\.$/, "") : String(rounded);
  return signed && rounded > 0 ? `+${str}` : str;
}

function formatCompactCapMag(val: number): string {
  return Number(Math.abs(val).toFixed(3)).toString();
}

/** 单腿费率上下限紧凑格式：对称显 ±0.3% / ±2%，非对称显 -0.5%~+0.75%，现货或未知显 -- */
export function formatAstroFundingCap(
  capPct: number | null | undefined,
  floorPct?: number | null | undefined,
  isSpot = false
): string {
  if (isSpot) return "--";
  const cap = capPct !== null && capPct !== undefined && Number.isFinite(capPct) && capPct > 0 ? capPct : null;
  const floor =
    floorPct !== null && floorPct !== undefined && Number.isFinite(floorPct) && floorPct < 0 ? floorPct : null;
  if (cap === null && floor === null) return "--";
  if (cap !== null && (floor === null || Math.abs(cap + floor) < 1e-4)) {
    return `±${formatCompactCapMag(cap)}%`;
  }
  if (cap !== null && floor !== null) {
    return `-${formatCompactCapMag(floor)}%~+${formatCompactCapMag(cap)}%`;
  }
  return `-${formatCompactCapMag(floor!)}%`;
}

/** 单腿费率上限内联紧凑格式（去 % / ±，用于 `费率/周期/上限` 合并行；不对称按当前费率符号取触发侧） */
export function formatAstroFundingCapInline(
  ratePct: number | null | undefined,
  capPct: number | null | undefined,
  floorPct?: number | null | undefined,
  isSpot = false
): string {
  if (isSpot) return "--";
  const cap = capPct !== null && capPct !== undefined && Number.isFinite(capPct) && capPct > 0 ? capPct : null;
  const floor =
    floorPct !== null && floorPct !== undefined && Number.isFinite(floorPct) && floorPct < 0 ? floorPct : null;
  if (cap === null && floor === null) return "--";
  const effCap = cap ?? Math.abs(floor!);
  const effFloor = floor ?? -cap!;
  if (Math.abs(effCap + effFloor) < 1e-4) {
    return formatCompactCapMag(effCap);
  }
  if (ratePct !== null && ratePct !== undefined && Number.isFinite(ratePct)) {
    if (ratePct < 0) return formatCompactCapMag(effFloor);
    if (ratePct > 0) return formatCompactCapMag(effCap);
  }
  return `${formatCompactCapMag(effFloor)}~${formatCompactCapMag(effCap)}`;
}

/** 格式化紧凑结算周期（仅保留数值+h，缺省显 --） */
export function formatFundingIntervalLabel(intervalHours: number | null | undefined): string {
  if (intervalHours === null || intervalHours === undefined || !Number.isFinite(intervalHours) || intervalHours <= 0) {
    return "--";
  }
  const clean = Math.abs(intervalHours - Math.round(intervalHours)) < 1e-6 ? Math.round(intervalHours) : Number(intervalHours.toFixed(1));
  return `${clean}h`;
}

/** 详情/Tooltip 费率上限完整说明 */
export function formatAstroFundingCapDetail(
  capPct: number | null | undefined,
  floorPct?: number | null | undefined,
  isSpot = false
): string {
  if (isSpot) return "现货腿无费率上限";
  const cap = capPct !== null && capPct !== undefined && Number.isFinite(capPct) && capPct > 0 ? capPct : null;
  const floor =
    floorPct !== null && floorPct !== undefined && Number.isFinite(floorPct) && floorPct < 0 ? floorPct : null;
  if (cap === null && floor === null) return "暂无数据";
  const effCap = cap ?? Math.abs(floor!);
  const effFloor = floor ?? -cap!;
  if (Math.abs(effCap + effFloor) < 1e-4) {
    const mag = formatCompactCapMag(effCap);
    return `±${mag}%（下限 -${mag}% / 上限 +${mag}%）`;
  }
  return `下限 -${formatCompactCapMag(effFloor)}% / 上限 +${formatCompactCapMag(effCap)}%`;
}

/** 单腿实时费率是否已逼近/触及上下限（阈值对齐后端 arb_regime_analyzer 的 92%） */
export function isNearFundingCap(
  ratePct: number | null | undefined,
  capPct: number | null | undefined,
  floorPct?: number | null | undefined,
  isSpot = false
): boolean {
  if (isSpot || ratePct === null || ratePct === undefined || !Number.isFinite(ratePct)) return false;
  const rawCap = capPct !== null && capPct !== undefined && Number.isFinite(capPct) && capPct > 0 ? capPct : null;
  const rawFloor =
    floorPct !== null && floorPct !== undefined && Number.isFinite(floorPct) && floorPct < 0 ? floorPct : null;
  if (rawCap === null && rawFloor === null) return false;
  const effCap = rawCap ?? Math.abs(rawFloor!);
  const effFloor = rawFloor ?? -rawCap!;
  if (ratePct >= effCap * 0.92) return true;
  if (ratePct <= effFloor * 0.92) return true;
  return false;
}

/** 仅按平均开仓价与卡片倍率推导有持仓时的实开价差（空仓或比值卡缺倍率返回 null，与后端 mobile_summary.spread_pct 对称中点口径一致） */
export function computeRealOpenSpreadPct(card: WebAstroCard): number | null {
  if (!card.holding) return null;
  if (
    card.avg_open_a === null ||
    card.avg_open_b === null ||
    !Number.isFinite(card.avg_open_a) ||
    !Number.isFinite(card.avg_open_b) ||
    card.avg_open_a <= 0 ||
    card.avg_open_b <= 0
  ) {
    return null;
  }
  let effectiveB = card.avg_open_b;
  if (card.ratio_mode) {
    const scaleRaw = card.effective_ratio_scale ? Number(card.effective_ratio_scale) : Number.NaN;
    if (!Number.isFinite(scaleRaw) || scaleRaw <= 0) {
      return null;
    }
    effectiveB = card.avg_open_b * scaleRaw;
  }
  const mid = (card.avg_open_a + effectiveB) / 2;
  if (!Number.isFinite(mid) || mid <= 0) return null;
  return ((effectiveB - card.avg_open_a) / mid) * 100;
}

const TOUCH_KIND_LABEL: Record<string, string> = {
  created: "新建",
  draft_updated: "草案更新",
  params: "改参",
  control: "操作",
  safe_close: "安全平仓",
  seen: "新发现",
};

export function formatCardTouchKind(kind: string | null | undefined): string {
  return (kind && TOUCH_KIND_LABEL[kind]) || "变动";
}

export function formatCardTouchLabel(
  tsMs: number | null | undefined,
  kind: string | null | undefined,
  nowMs: number = Date.now()
): string | null {
  if (tsMs === null || tsMs === undefined || !Number.isFinite(tsMs) || tsMs <= 0) return null;
  const dt = new Date(tsMs);
  const now = new Date(nowMs);
  const sameDay =
    dt.getFullYear() === now.getFullYear() &&
    dt.getMonth() === now.getMonth() &&
    dt.getDate() === now.getDate();
  const pad2 = (n: number) => String(n).padStart(2, "0");
  const stamp = sameDay
    ? `${pad2(dt.getHours())}:${pad2(dt.getMinutes())}`
    : `${pad2(dt.getMonth() + 1)}-${pad2(dt.getDate())}`;
  return `${stamp} ${formatCardTouchKind(kind)}`;
}

export function formatCardTouchTooltip(card: WebAstroCard): string {
  const parts: string[] = [];
  if (card.created_at_ms && Number.isFinite(card.created_at_ms)) {
    parts.push(`建卡/首次发现：${new Date(card.created_at_ms).toLocaleString("zh-CN", { hour12: false })}`);
  }
  if (card.last_touched_at_ms && Number.isFinite(card.last_touched_at_ms)) {
    parts.push(
      `最近${formatCardTouchKind(card.last_touch_kind)}：${new Date(card.last_touched_at_ms).toLocaleString("zh-CN", { hour12: false })}`
    );
  }
  return parts.join(" ｜ ");
}

export function cardTimeSortKey(card: WebAstroCard): number {
  return Math.max(card.sort_created_key_ms ?? 0, card.last_touched_at_ms ?? 0);
}

const TRIAGE_EXCHANGE_ALIASES: Record<string, string> = {
  bn: "binance",
  binance: "binance",
  by: "bybit",
  bybit: "bybit",
  ok: "okx",
  okx: "okx",
  bg: "bitget",
  bitget: "bitget",
  bitgetr: "bitget",
  gt: "gate",
  gate: "gate",
  gateio: "gate",
  hl: "hyperliquid",
  hyperliquid: "hyperliquid",
  lighter: "lighter",
  aster: "aster",
};

export function normalizeExchangeForTriage(rawEx: string | null | undefined): string {
  const cleaned = (rawEx ?? "").trim().toLowerCase().replace(/^gc-/, "");
  return TRIAGE_EXCHANGE_ALIASES[cleaned] ?? cleaned;
}

const PAIR_SPREAD_EXCHANGE_ALIASES: Record<string, string> = {
  bn: "binance",
  binance: "binance",
  binance_alpha: "binance_alpha",
  by: "bybit",
  bybit: "bybit",
  ok: "okx",
  okx: "okx",
  okex: "okx",
  bg: "bitget",
  bitget: "bitget",
  bitgetr: "bitget",
  gt: "gate",
  gate: "gate",
  gateio: "gate",
  hl: "hyperliquid",
  hyperliquid: "hyperliquid",
  lighter: "lighter",
  "rh-lighter": "rh-lighter",
  aster: "aster",
  arcus: "arcus",
};

const SUPPORTED_PAIR_SPREAD_EXCHANGES = new Set<string>([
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
  "arcus",
]);

function normalizeExchangeForPairSpread(rawEx: string | null | undefined): string {
  const cleaned = (rawEx ?? "").trim().toLowerCase().replace(/^gc-/, "");
  return PAIR_SPREAD_EXCHANGE_ALIASES[cleaned] ?? cleaned;
}

export function isPairSpreadLegSupported(exchange: string, marketType: "spot" | "future"): boolean {
  if (!SUPPORTED_PAIR_SPREAD_EXCHANGES.has(exchange)) return false;
  if (exchange === "binance_alpha" && marketType !== "spot") return false;
  if (exchange === "arcus" && marketType !== "future") return false;
  if ((exchange === "hyperliquid" || exchange === "aster") && marketType !== "future") return false;
  return true;
}

export function splitLegSymbolAndDex(
  exchange: string,
  marketType: "spot" | "future",
  rawSymbol: string | null | undefined,
  fallbackSymbol: string | null | undefined,
  explicitDex: string | null | undefined
): { symbol: string; dex: string | null } | null {
  const candidate = (rawSymbol?.trim() || fallbackSymbol?.trim() || "").toUpperCase();
  if (!candidate) return null;
  if (exchange === "hyperliquid" && marketType === "future") {
    const colonIdx = candidate.indexOf(":");
    if (colonIdx > 0 && colonIdx < candidate.length - 1) {
      const prefixDex = candidate.slice(0, colonIdx).trim().toLowerCase();
      const pureSym = candidate.slice(colonIdx + 1).trim();
      if (!pureSym) return null;
      return { symbol: pureSym, dex: (explicitDex?.trim().toLowerCase() || prefixDex) || null };
    }
    const cleanDex = explicitDex?.trim().toLowerCase() || null;
    return { symbol: candidate, dex: cleanDex };
  }
  const colonIdx = candidate.indexOf(":");
  let pureSym = colonIdx > 0 ? candidate.slice(colonIdx + 1).trim() : candidate;
  if (!pureSym) return null;
  if (marketType === "spot") {
    if (exchange === "lighter" && pureSym.length > 5 && pureSym.endsWith("/USDC")) {
      pureSym = `${pureSym.slice(0, -5)}USDT`;
    } else if (exchange === "rh-lighter" && pureSym.length > 5 && pureSym.endsWith("/USDG")) {
      pureSym = `${pureSym.slice(0, -5)}USDT`;
    }
  }
  return { symbol: pureSym, dex: null };
}

function formatCleanMultiplier(val: number): string {
  if (!Number.isFinite(val) || val <= 0) return "1";
  const rounded = Number(val.toPrecision(10));
  const fixed = rounded.toFixed(10).replace(/0+$/, "").replace(/\.$/, "");
  return fixed || String(rounded);
}

/**
 * #T043: 构造从 Astro 卡片直达「价差查询 (pair-monitor)」的深链 URL：
 * - 自动剥离 gc- 并映射交易所别名；
 * - 校验两腿是否被 pair-spread 后端支持（拦截 binance_alpha 合约、arcus 现货、未知交易所）；
 * - 独立取两腿 raw_symbol / symbol 与 Hyperliquid 永续子 DEX（并剥离 symbol 自带 dex: 前缀）；
 * - FR/SR 比值卡自动换算 leg2_multiplier = 1 / effective_ratio_scale。
 */
export function buildPairMonitorUrlForCard(card: WebAstroCard): string | null {
  const leg1Ex = normalizeExchangeForPairSpread(card.buy_ex || card.venue_a);
  const leg2Ex = normalizeExchangeForPairSpread(card.sell_ex || card.venue_b);
  const leg1Market: "spot" | "future" = isSpotBuyLeg(card.type) ? "spot" : "future";
  const leg2Market: "spot" | "future" = isSpotSellLeg(card.type) ? "spot" : "future";
  if (!isPairSpreadLegSupported(leg1Ex, leg1Market) || !isPairSpreadLegSupported(leg2Ex, leg2Market)) {
    return null;
  }
  const leg1 = splitLegSymbolAndDex(leg1Ex, leg1Market, card.raw_symbol_a, card.symbol_a, card.dex_a);
  const leg2 = splitLegSymbolAndDex(leg2Ex, leg2Market, card.raw_symbol_b, card.symbol_b, card.dex_b);
  if (!leg1 || !leg2) return null;

  let leg2Multiplier: string | null = null;
  if (card.ratio_mode) {
    const scale = card.effective_ratio_scale ? Number(card.effective_ratio_scale) : Number.NaN;
    if (!Number.isFinite(scale) || scale <= 0) {
      return null;
    }
    const mult = 1 / scale;
    if (!Number.isFinite(mult) || mult <= 0) {
      return null;
    }
    leg2Multiplier = formatCleanMultiplier(mult);
  }

  const params = new URLSearchParams();
  params.set("page", "pair-monitor");
  params.set("leg1_exchange", leg1Ex);
  params.set("leg1_market_type", leg1Market);
  params.set("leg1_symbol", leg1.symbol);
  if (leg1.dex) params.set("leg1_dex", leg1.dex);
  params.set("leg2_exchange", leg2Ex);
  params.set("leg2_market_type", leg2Market);
  params.set("leg2_symbol", leg2.symbol);
  if (leg2.dex) params.set("leg2_dex", leg2.dex);
  if (leg2Multiplier && leg2Multiplier !== "1") {
    params.set("leg2_multiplier", leg2Multiplier);
  }
  params.set("hours", "4");
  params.set("interval_seconds", "60");
  return `/?${params.toString()}`;
}

/** #T042: 格式化梯度档位原生 title tooltip（避免 AntD Tooltip 影响 65 卡渲染性能） */
export function formatStepTiersTooltip(
  label: string,
  tiers: AstroStepTier[] | null | undefined,
  opts?: { capped?: boolean }
): string {
  if (!tiers || tiers.length === 0) return "";
  const rows = tiers.map((t, idx) => {
    const pctStr = t.pct !== null && Number.isFinite(t.pct) ? `${t.pct.toFixed(2)}%` : "不自动";
    const activeMark = t.is_active ? " [当前生效]" : "";
    return `第${idx + 1}档 ${pctStr} / 限额 ${formatAstroAmount(t.limit_usdt)}U${activeMark}`;
  });
  const suffix = opts?.capped ? "（当前已达最高梯档上限）" : "";
  return `${label}${suffix}：${rows.join("；")}`;
}

/** 生成跳往一屏研判（TriagePage）的深链 URL */
export function buildTriageUrlForCard(card: WebAstroCard): string | null {
  const symbol = card.symbol_a || card.symbol_b;
  const buyEx = normalizeExchangeForTriage(card.buy_ex || card.venue_a);
  const sellEx = normalizeExchangeForTriage(card.sell_ex || card.venue_b);
  if (!symbol || !buyEx || !sellEx) return null;
  const params = new URLSearchParams();
  params.set("page", "triage");
  params.set("symbol", symbol);
  params.set("pair_type", (card.type || "FF").toUpperCase());
  params.set("buy_exchange", buyEx);
  params.set("buy_market_type", isSpotBuyLeg(card.type) ? "spot" : "future");
  params.set("sell_exchange", sellEx);
  params.set("sell_market_type", isSpotSellLeg(card.type) ? "spot" : "future");
  if (card.raw_symbol_a) params.set("buy_raw_symbol", card.raw_symbol_a);
  if (card.raw_symbol_b) params.set("sell_raw_symbol", card.raw_symbol_b);
  if (card.dex_a) params.set("buy_hl_dex", card.dex_a);
  if (card.dex_b) params.set("sell_hl_dex", card.dex_b);
  return `/?${params.toString()}`;
}

export interface DeleteActionState {
  enabled: boolean;
  isDryRun: boolean;
  tooltip: string;
}

/** 统一解析删卡按钮（网格右上角 🗑️ / 详情抽屉危险区）的可用态与 Tooltip 原因。 */
export function resolveDeleteActionState(
  card: WebAstroCard,
  sw: WebAstroSwitchStatus | null,
  busy: boolean
): DeleteActionState {
  if (!card.id) {
    return { enabled: false, isDryRun: false, tooltip: "卡片缺少有效 ID，无法删除" };
  }
  if (busy) {
    return { enabled: false, isDryRun: false, tooltip: "另一笔操作正在进行中，请稍候" };
  }
  if (card.has_unresolved_op) {
    return { enabled: false, isDryRun: false, tooltip: "该卡片存在未决写操作，请先点击「同步对账」" };
  }
  if (card.delete_eligible !== true) {
    return {
      enabled: false,
      isDryRun: false,
      tooltip: card.delete_block_reason || "仅允许删除已暂停且双腿严格空仓的卡片",
    };
  }
  if (!sw) {
    return { enabled: false, isDryRun: false, tooltip: "控制开关状态加载中" };
  }
  if (!sw.single_worker_ok) {
    return { enabled: false, isDryRun: false, tooltip: sw.reason || "检测到多 Worker 部署，已强制锁定只读" };
  }
  if (!sw.allow_delete_card) {
    return { enabled: false, isDryRun: false, tooltip: "服务端未开启 WEB_ASTRO_ALLOW_DELETE_CARD" };
  }
  if (sw.dry_run_only && !sw.effective) {
    return { enabled: true, isDryRun: true, tooltip: "演练删除 (Dry-Run)" };
  }
  if (!sw.effective) {
    return { enabled: false, isDryRun: false, tooltip: sw.reason || "当前处于只读模式" };
  }
  const needConfirm = sw.confirm_delete ?? true;
  return {
    enabled: true,
    isDryRun: false,
    tooltip: needConfirm
      ? "永久删除空仓暂停卡（弹窗确认，无冷却）"
      : "免确认直删空仓暂停卡（点即永久删除，无冷却）",
  };
}

/** 将指定卡片原地标记为未决写操作态，供 AstroCardsPage 与 TriagePage 双端统一同步（无需子组件直连 store）。 */
export function toUnknownAstroCard(card: WebAstroCard, opId?: string | null): WebAstroCard {
  return {
    ...card,
    has_unresolved_op: true,
    unresolved_op_id: opId ?? card.unresolved_op_id,
    delete_eligible: false,
    delete_block_reason: "该卡片存在未决写操作，请先同步对账",
  };
}

export type RationalityTone = "green" | "blue" | "orange" | "red" | "default";

export interface CompactRationalityDisplay {
  text: string;
  tone: RationalityTone;
}

function fmtCompactHourlyRate(val: number | null | undefined): string {
  if (val === null || val === undefined || !Number.isFinite(val)) return "--";
  if (Math.abs(val) < 0.005) return "0.00%/h";
  return `${val > 0 ? "+" : ""}${val.toFixed(2)}%/h`;
}

function fmtCompactRunwayHours(hours: number | null | undefined, capped: boolean): string {
  if (capped) return "72h+";
  if (hours === null || hours === undefined || !Number.isFinite(hours)) return "--";
  if (hours < 1) return `${hours.toFixed(1)}h`;
  return `${Math.round(hours)}h`;
}

function normalizeRationalityTone(raw: string | null | undefined): RationalityTone {
  if (raw === "green" || raw === "blue" || raw === "orange" || raw === "red") return raw;
  return "default";
}

/** Astro 265px 极简卡片「稳态/缓冲:」紧凑单行摘要（严格 <=16 字符，不折行）。 */
export function formatAstroRationalityCompact(card: WebAstroCard): CompactRationalityDisplay | null {
  const rat = card.rationality;
  if (!rat) return null;
  if (card.leg_imbalance || (rat.status !== "ok" && rat.verdict_code === "UNAVAILABLE")) {
    if (card.leg_imbalance) {
      return { text: "单腿失衡", tone: "red" };
    }
    return null;
  }

  const tone = normalizeRationalityTone(rat.verdict_tone);
  const hr = fmtCompactHourlyRate(rat.steady_net_hourly_pct);

  if (rat.verdict_code === "TARGET_CLOSE_REACHED") {
    if (tone === "green") return { text: "已达清仓·顺风", tone: "green" };
    if (tone === "blue") return { text: "已达清仓·平稳", tone: "blue" };
    return { text: "已达清仓·勿扛", tone: "red" };
  }
  if (rat.verdict_code === "DOUBLE_POSITIVE" || rat.verdict_code === "TAILWIND") {
    return { text: `${hr} · 顺风`, tone: tone === "blue" ? "blue" : "green" };
  }
  if (rat.verdict_code === "NEUTRAL_SAFE") {
    return { text: `${hr} · 平稳`, tone: "default" };
  }
  if (rat.verdict_code === "NEGATIVE_NET_SPREAD") {
    return { text: `${hr} · 负净差`, tone: "red" };
  }
  if (rat.verdict_code === "BREAKEVEN_FIRST_SETTLE") {
    return { text: `${hr} · 下期扣穿`, tone: "red" };
  }

  const hStr = fmtCompactRunwayHours(rat.runway_hours, rat.runway_capped);
  if (rat.basis === "holding_close") {
    const candidate = `${hr} · 距清扛${hStr}`;
    if (candidate.length <= 16) return { text: candidate, tone };
    const tight = `${hr}·距清扛${hStr}`;
    return {
      text: tight.length <= 16 ? tight : `${hr}·清扛${hStr}`,
      tone,
    };
  }
  if (
    rat.index_divergence_dir === "positive" &&
    rat.pure_contract_net_spread_pct !== null &&
    rat.pure_contract_net_spread_pct <= 0
  ) {
    return { text: `${hr}·劈扛${hStr}`, tone };
  }
  if (rat.funding_regime === "TURNING_HEADWIND") {
    const candidate = `→逆 ${hr}·扛${hStr}`;
    if (candidate.length <= 16) return { text: candidate, tone };
    const tight = `→逆${hr}·扛${hStr}`;
    return {
      text: tight.length <= 16 ? tight : `逆${hr}·扛${hStr}`,
      tone,
    };
  }
  const candidate = `${hr} · 扛${hStr}`;
  return {
    text: candidate.length <= 16 ? candidate : `${hr}·扛${hStr}`,
    tone,
  };
}

/** Astro 卡片「稳态/缓冲:」完整 Hover 说明。 */
export function formatAstroRationalityTooltip(card: WebAstroCard): string {
  const rat = card.rationality;
  if (!rat) return "暂无稳态费率与价差缓冲推算";
  if (card.leg_imbalance) {
    return "单腿持仓失衡，请先人工处理敞口后再评估资费缓冲";
  }
  const parts: string[] = [
    `结论：${rat.verdict_label || rat.verdict_code}`,
    `本期推算 ${formatPct(rat.projected_net_hourly_pct, 3, true)}/h ｜ 稳态 ${formatPct(rat.steady_net_hourly_pct, 3, true)}/h`,
  ];
  if (rat.funding_drift_warning) {
    parts.push("提醒：实时费率与稳态推算存在显著偏差/变脸");
  }
  if (rat.basis === "holding_close") {
    parts.push(
      `待回归空间 ${formatPct(rat.net_tradable_spread_pct, 2, true)}（实清 ${formatPct(rat.close_spread_pct, 2)} - 目标 ${formatPct(rat.target_close_pct, 2)}）`
    );
    if (rat.holding_unrealized_loss) {
      parts.push("当前持仓浮亏，已禁止标绿");
    }
    if (rat.locked_open_net_spread_pct !== null && rat.locked_open_net_spread_pct !== undefined) {
      parts.push(`已锁实开净空间 ${formatPct(rat.locked_open_net_spread_pct, 2, true)}`);
    }
  } else {
    parts.push(
      `扣费净价差 ${formatPct(rat.net_tradable_spread_pct, 2, true)}（开仓 ${formatPct(rat.open_spread_pct, 2)} - 费 ${rat.round_trip_fee_pct.toFixed(2)}% - 0.5×盘口宽 ${(0.5 * rat.book_width_pct).toFixed(2)}%）`
    );
  }
  if (rat.runway_hours !== null) {
    const rw = rat.runway_capped ? "72h+" : `${rat.runway_hours.toFixed(1)}h`;
    const settles = rat.runway_settlements !== null ? `（${rat.runway_settlements}次结算）` : "";
    parts.push(`72h无衰减可扛：${rw}${settles}`);
  }
  if (rat.next_settlement_minutes !== null && rat.next_settlement_net_cf_pct !== null) {
    parts.push(
      `下次结算：约 ${Math.round(rat.next_settlement_minutes)}m 后，预计净收支 ${formatPct(rat.next_settlement_net_cf_pct, 3, true)}`
    );
  }
  if (rat.index_divergence_dir === "positive" && rat.index_diff_pct !== null) {
    let pureText = "正指数劈叉";
    if (rat.pure_contract_net_spread_pct !== null && rat.pure_contract_net_spread_pct <= 0) {
      pureText = "纯合约倒挂·赌指数回归";
    } else if (
      rat.pure_contract_net_spread_pct !== null &&
      (rat.runway_pure_capped || rat.runway_pure_hours !== null)
    ) {
      pureText = `扣指数差仅扛 ${rat.runway_pure_capped ? "72h+" : `${rat.runway_pure_hours!.toFixed(1)}h`}`;
    }
    parts.push(`两所指数差 ${formatPct(rat.index_diff_pct, 2, true)}（${pureText}）`);
  }
  if (rat.includes_interval_switch && rat.interval_switch_note) {
    parts.push(`已计入周期切换：${rat.interval_switch_note}`);
  }
  return parts.join(" ｜ ");
}

export type IntervalTransitionTone = "default" | "blue" | "green" | "orange" | "red" | "purple";

export interface CompactIntervalTransitionDisplay {
  text: string;
  tone: IntervalTransitionTone;
}

const INTERVAL_TONE_PRIORITY: Record<IntervalTransitionTone, number> = {
  default: 0,
  green: 1,
  blue: 2,
  purple: 3,
  orange: 4,
  red: 5,
};

export function normalizeIntervalTransitionTone(raw: string | null | undefined): IntervalTransitionTone {
  if (raw === "red" || raw === "orange" || raw === "purple" || raw === "blue" || raw === "green") {
    return raw;
  }
  return "default";
}

function isActiveTransition(tr: WebAstroIntervalTransition | null | undefined): tr is WebAstroIntervalTransition {
  return Boolean(tr && tr.phase && tr.phase !== "STABLE" && tr.badge_text);
}

function resolveRevertCounts(tr: WebAstroIntervalTransition): { n: number; req: number; targetH: number } {
  const req = tr.required_streak ?? tr.window_required_hours ?? 16;
  const n =
    tr.settled_streak !== null && tr.settled_streak !== undefined
      ? tr.settled_streak
      : tr.window_qualified_hours !== null && tr.window_qualified_hours !== undefined
        ? Math.round(tr.window_qualified_hours)
        : 0;
  const targetH = tr.target_interval_hours ?? 4;
  return { n, req, targetH };
}

function formatSingleLegIntervalCompact(
  sideLabel: "买" | "卖",
  tr: WebAstroIntervalTransition,
  fallbackIntervalH: number | null | undefined
): string {
  const phase = tr.phase;
  const family = tr.rule_family || "";
  if (phase === "STUCK_1H_LAG_BN") {
    return `${sideLabel} 滞留1h·BN回`;
  }
  if (phase === "CAP_EXPANDED") {
    return `${sideLabel} 费率扩限`;
  }
  if (phase === "JUST_ESCALATED") {
    const cur = tr.current_interval_hours ?? fallbackIntervalH ?? 1;
    return `${sideLabel} 刚切${cur}h`;
  }
  if (phase === "JUST_REVERTED") {
    const cur = tr.current_interval_hours ?? tr.target_interval_hours ?? fallbackIntervalH ?? 4;
    return `${sideLabel} 刚回${cur}h`;
  }
  if (phase === "ESCALATING") {
    if (family === "aster_mirror_bn") {
      return `${sideLabel} 镜像BN切1h`;
    }
    const targetH = tr.target_interval_hours ?? 1;
    return tr.earliest_switch_cst ? `${sideLabel} 将切${targetH}h·${tr.earliest_switch_cst}` : `${sideLabel} 将切${targetH}h`;
  }
  if (family === "bitget_follow_bn_pending") {
    return `${sideLabel} 跟BN·BN已回`;
  }
  if (family === "bitget_follow_bn_waiting") {
    if (!tr.history_ready) return `${sideLabel} 跟BN·同步中`;
    const n = tr.settled_streak ?? 0;
    const req = tr.required_streak ?? 16;
    if (tr.current_bar_qualifies === false) return `${sideLabel} 跟BN${n}/${req}!`;
    return `${sideLabel} 跟BN ${n}/${req}`;
  }
  // REVERTING（BN / Bybit / Gate / Bitget启发式 16h，OKX 12h）
  const { n, req, targetH } = resolveRevertCounts(tr);
  if (!tr.history_ready) {
    return tr.current_bar_qualifies === false ? `${sideLabel} 回${targetH}h·超阈` : `${sideLabel} 回${targetH}h·同步中`;
  }
  if (tr.switch_overdue) {
    return `${sideLabel} ${n}/${req}·延后`;
  }
  if (tr.current_bar_qualifies === false) {
    return `${sideLabel} ${n}/${req}·超阈`;
  }
  if (tr.earliest_switch_cst && (n >= req - 2 || tr.urgency === "imminent")) {
    return `${sideLabel} ${n}/${req}·${tr.earliest_switch_cst}`;
  }
  return `${sideLabel} 回${targetH}h ${n}/${req}`;
}

function formatMiniLegToken(tr: WebAstroIntervalTransition, fallbackIntervalH: number | null | undefined): string {
  const phase = tr.phase;
  const family = tr.rule_family || "";
  if (phase === "STUCK_1H_LAG_BN") return "滞留1h";
  if (phase === "CAP_EXPANDED") return "扩限";
  if (phase === "JUST_ESCALATED") return `切${tr.current_interval_hours ?? fallbackIntervalH ?? 1}h`;
  if (phase === "JUST_REVERTED") return `回${tr.current_interval_hours ?? tr.target_interval_hours ?? fallbackIntervalH ?? 4}h`;
  if (phase === "ESCALATING") return family === "aster_mirror_bn" ? "镜像1h" : `切${tr.target_interval_hours ?? 1}h`;
  if (family === "bitget_follow_bn_pending") return "BN已回";
  if (family === "bitget_follow_bn_waiting") {
    if (!tr.history_ready) return "跟BN";
    const n = tr.settled_streak ?? 0;
    return tr.current_bar_qualifies === false ? `BN${n}!` : `BN${n}`;
  }
  const { n, req } = resolveRevertCounts(tr);
  if (!tr.history_ready) return tr.current_bar_qualifies === false ? "超阈" : "同步";
  if (tr.switch_overdue) return `${n}延后`;
  if (tr.current_bar_qualifies === false) return `${n}/${req}!`;
  return `${n}/${req}`;
}

/** Astro 卡片「周期进度:」单行摘要（适配 4/5/6 列三档密度不折行不截断，双腿按严重度取最高色）。 */
export function formatAstroIntervalTransitionCompact(card: WebAstroCard): CompactIntervalTransitionDisplay | null {
  const trA = isActiveTransition(card.interval_transition_a) ? card.interval_transition_a : null;
  const trB = isActiveTransition(card.interval_transition_b) ? card.interval_transition_b : null;
  if (!trA && !trB) return null;

  if (trA && trB) {
    const toneA = normalizeIntervalTransitionTone(trA.badge_tone);
    const toneB = normalizeIntervalTransitionTone(trB.badge_tone);
    const tone = INTERVAL_TONE_PRIORITY[toneA] >= INTERVAL_TONE_PRIORITY[toneB] ? toneA : toneB;
    const tokA = formatMiniLegToken(trA, card.funding_interval_h_a);
    const tokB = formatMiniLegToken(trB, card.funding_interval_h_b);
    return { text: `买${tokA}|卖${tokB}`, tone };
  }
  if (trA) {
    return {
      text: formatSingleLegIntervalCompact("买", trA, card.funding_interval_h_a),
      tone: normalizeIntervalTransitionTone(trA.badge_tone),
    };
  }
  return {
    text: formatSingleLegIntervalCompact("卖", trB!, card.funding_interval_h_b),
    tone: normalizeIntervalTransitionTone(trB!.badge_tone),
  };
}

/** Astro 卡片「周期进度:」完整 Hover 说明。 */
export function formatAstroIntervalTransitionTooltip(card: WebAstroCard): string {
  const trA = isActiveTransition(card.interval_transition_a) ? card.interval_transition_a : null;
  const trB = isActiveTransition(card.interval_transition_b) ? card.interval_transition_b : null;
  if (!trA && !trB) return "";
  const lines: string[] = [];
  if (trA) {
    const venue = card.venue_a || card.buy_ex;
    lines.push(`买腿(${venue})：${trA.badge_text}${trA.detail_text ? ` — ${trA.detail_text}` : ""}`);
  }
  if (trB) {
    const venue = card.venue_b || card.sell_ex;
    lines.push(`卖腿(${venue})：${trB.badge_text}${trB.detail_text ? ` — ${trB.detail_text}` : ""}`);
  }
  return lines.join(" ｜ ");
}
