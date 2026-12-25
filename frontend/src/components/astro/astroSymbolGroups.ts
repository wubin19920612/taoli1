import type { WebAstroCard } from "../../api/astroCards";
import { cardTimeSortKey } from "./AstroCardFormatters";

/** 纯本地卡名折叠（如 XDP-XDP -> XDP），仅用于标的栏 aliasSummary 提示，避免重复触发卡片渲染路径。 */
function foldCardDisplayName(rawName: string | null | undefined): string {
  const raw = (rawName || "").trim();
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

export interface AstroSymbolGroup {
  key: string;
  label: string;
  aliases: string[];
  aliasSummary: string | null;
  totalCount: number;
  visibleCount: number;
  holdingCount: number;
  liveCount: number;
  latestTouchKey: number;
  minUpstreamOrder: number;
  members: Set<string>;
}

const QUOTE_SUFFIXES = ["USDT", "USDC", "USD", "BUSD", "FDUSD"] as const;
const IGNORED_BRIDGE_TOKENS = new Set([
  "",
  "USDT",
  "USDC",
  "USD",
  "BUSD",
  "FDUSD",
  "PERP",
  "SWAP",
  "SPOT",
  "MAIN",
]);

/**
 * 规范化单个合约/现货腿的基础标的名（零硬编码别名表）：
 * - 剥离 HL DEX 前缀（如 `xyz:BTC` -> `BTC`）
 * - 剥离 `-SWAP` / `-PERP` / `_PERP` / `-SPOT` 与常见计价后缀（保留至少 2 字符）
 * - 剥离数量倍率前缀（`1000PEPE` -> `PEPE`，保留 `1INCH` 等原生币名）
 */
export function normalizeSymbolBaseToken(raw: string | null | undefined): string {
  if (!raw) return "";
  let text = raw.trim().toUpperCase();
  if (!text) return "";
  const colonIdx = text.lastIndexOf(":");
  if (colonIdx >= 0 && colonIdx < text.length - 1) {
    text = text.slice(colonIdx + 1).trim();
  }
  text = text.replace(/[-_](SWAP|PERP|SPOT|UM|CM|FUTURE|FUTURES)$/i, "");
  const quoteMatch = text.match(/[-_/]?(USDT|USDC|USD|BUSD|FDUSD)$/i);
  if (quoteMatch) {
    const stem = text.slice(0, text.length - quoteMatch[0].length);
    if (stem.length >= 2) text = stem;
  } else {
    for (const suffix of QUOTE_SUFFIXES) {
      if (text.endsWith(suffix) && text.length - suffix.length >= 2) {
        text = text.slice(0, text.length - suffix.length);
        break;
      }
    }
  }
  text = text.replace(/^[-_/\s]+|[-_/\s]+$/g, "");
  const multMatch = text.match(/^(?:1000000|100000|10000|1000|100)([A-Z][A-Z0-9]+)$/);
  if (multMatch) {
    text = multMatch[1];
  }
  if (text.length < 2 || IGNORED_BRIDGE_TOKENS.has(text)) return "";
  return text;
}

/** 从单张卡片提取参与 Union-Find 归并的所有规范化基名（涵盖跨所异名对如 SMSN-SAMSUNG / OAI-OPENAI）。 */
export function extractCardBaseTokens(card: Pick<WebAstroCard, "name" | "symbol_a" | "symbol_b" | "raw_symbol_a" | "raw_symbol_b">): string[] {
  const out = new Set<string>();
  const add = (tok: string) => {
    if (tok && tok.length >= 2 && !IGNORED_BRIDGE_TOKENS.has(tok)) out.add(tok);
  };

  const nameRaw = (card.name || "").trim();
  if (nameRaw.includes("-")) {
    for (const part of nameRaw.split("-")) {
      add(normalizeSymbolBaseToken(part));
    }
  } else {
    add(normalizeSymbolBaseToken(nameRaw));
  }
  add(normalizeSymbolBaseToken(card.symbol_a));
  add(normalizeSymbolBaseToken(card.symbol_b));
  if (out.size === 0) {
    add(normalizeSymbolBaseToken(card.raw_symbol_a));
    add(normalizeSymbolBaseToken(card.raw_symbol_b));
  }
  return Array.from(out);
}

class UnionFind {
  private parent = new Map<string, string>();

  find(x: string): string {
    if (!this.parent.has(x)) this.parent.set(x, x);
    let root = x;
    while (this.parent.get(root) !== root) {
      root = this.parent.get(root)!;
    }
    let cur = x;
    while (cur !== root) {
      const next = this.parent.get(cur)!;
      this.parent.set(cur, root);
      cur = next;
    }
    return root;
  }

  union(a: string, b: string): void {
    const ra = this.find(a);
    const rb = this.find(b);
    if (ra === rb) return;
    if (ra < rb) this.parent.set(rb, ra);
    else this.parent.set(ra, rb);
  }
}

export interface SymbolGroupingResult {
  groups: AstroSymbolGroup[];
  cardGroupKeyByIndex: string[];
}

/**
 * 基于无向连通分量（Union-Find）将全部卡片自动归并到标的组，零硬编码别名表：
 * - 自动将 SMSN-SAMSUNG + SAMSUNG-SAMSUNG 归入同一颗 SAMSUNG；
 * - 自动将 OAI-OPENAI + OPENAI-OAI + OPENAI 归入同一颗 OPENAI；
 * - 严格按组内最新一张卡的 last_touched_at_ms / sort_created_key_ms 降序 + upstream_order 升序排最左。
 */
export function buildAstroSymbolGroups(
  allCards: WebAstroCard[],
  visibleMask?: boolean[],
): SymbolGroupingResult {
  const uf = new UnionFind();
  const cardTokens: string[][] = allCards.map((card) => {
    const tokens = extractCardBaseTokens(card);
    if (tokens.length === 0) {
      const fallback = (card.name || card.id || "").trim().toUpperCase() || "OTHER";
      return [fallback];
    }
    const first = tokens[0];
    uf.find(first);
    for (let i = 1; i < tokens.length; i += 1) {
      uf.union(first, tokens[i]);
    }
    return tokens;
  });

  interface Bucket {
    tokens: Map<string, number>;
    displayCounts: Map<string, number>;
    totalCount: number;
    visibleCount: number;
    holdingCount: number;
    liveCount: number;
    latestTouchKey: number;
    minUpstreamOrder: number;
  }

  const buckets = new Map<string, Bucket>();
  const cardGroupKeyByIndex: string[] = [];

  for (let i = 0; i < allCards.length; i += 1) {
    const card = allCards[i];
    const tokens = cardTokens[i];
    const root = uf.find(tokens[0]);
    cardGroupKeyByIndex.push(root);

    let bucket = buckets.get(root);
    if (!bucket) {
      bucket = {
        tokens: new Map(),
        displayCounts: new Map(),
        totalCount: 0,
        visibleCount: 0,
        holdingCount: 0,
        liveCount: 0,
        latestTouchKey: 0,
        minUpstreamOrder: Number.MAX_SAFE_INTEGER,
      };
      buckets.set(root, bucket);
    }

    for (const tok of tokens) {
      bucket.tokens.set(tok, (bucket.tokens.get(tok) ?? 0) + 1);
    }
    const dispTitle = foldCardDisplayName(card.name);
    bucket.displayCounts.set(dispTitle, (bucket.displayCounts.get(dispTitle) ?? 0) + 1);

    bucket.totalCount += 1;
    const isVisible = visibleMask ? Boolean(visibleMask[i]) : true;
    if (isVisible) bucket.visibleCount += 1;
    if (card.holding) bucket.holdingCount += 1;
    else if (card.status) bucket.liveCount += 1;

    const tk = cardTimeSortKey(card);
    if (tk > bucket.latestTouchKey) bucket.latestTouchKey = tk;
    const uo = typeof card.upstream_order === "number" && Number.isFinite(card.upstream_order)
      ? card.upstream_order
      : i;
    if (uo < bucket.minUpstreamOrder) bucket.minUpstreamOrder = uo;
  }

  const groups: AstroSymbolGroup[] = [];
  for (const [key, bucket] of buckets.entries()) {
    const sortedTokens = Array.from(bucket.tokens.entries()).sort((a, b) => {
      if (b[1] !== a[1]) return b[1] - a[1];
      if (b[0].length !== a[0].length) return b[0].length - a[0].length;
      return a[0].localeCompare(b[0]);
    });
    const label = sortedTokens[0]?.[0] ?? key;
    const aliases = sortedTokens.map(([tok]) => tok);
    const aliasSummary = bucket.displayCounts.size > 1
      ? `含 ${Array.from(bucket.displayCounts.entries())
          .sort((a, b) => b[1] - a[1] || a[0].localeCompare(b[0]))
          .map(([title, cnt]) => `${title}(${cnt})`)
          .join(" + ")}`
      : null;

    groups.push({
      key,
      label,
      aliases,
      aliasSummary,
      totalCount: bucket.totalCount,
      visibleCount: bucket.visibleCount,
      holdingCount: bucket.holdingCount,
      liveCount: bucket.liveCount,
      latestTouchKey: bucket.latestTouchKey,
      minUpstreamOrder: bucket.minUpstreamOrder,
      members: new Set(aliases),
    });
  }

  groups.sort((a, b) => {
    const ha = a.latestTouchKey > 0 ? 0 : 1;
    const hb = b.latestTouchKey > 0 ? 0 : 1;
    if (ha !== hb) return ha - hb;
    if (b.latestTouchKey !== a.latestTouchKey) return b.latestTouchKey - a.latestTouchKey;
    if (a.minUpstreamOrder !== b.minUpstreamOrder) return a.minUpstreamOrder - b.minUpstreamOrder;
    return a.label.localeCompare(b.label);
  });

  return { groups, cardGroupKeyByIndex };
}
