/**
 * 前后端同源 symbol_aliases 等价词组互搜工具。
 * 词组由后端下发（涵盖内置 1:1 别名 + 设置页用户自定义别名），前端免改代码实时生效。
 */

/** 内置 1:1 HL 跨所别名兜底组（与 backend/app/services/symbol_aliases.py KNOWN_SYMBOL_ALIASES 保持一致）。 */
export const BUILTIN_HYPERLIQUID_ALIAS_GROUPS: ReadonlyArray<ReadonlyArray<string>> = [
  ["OAIUSDT", "OPENAIUSDT"],
  ["SKHXUSDT", "SKHYNIXUSDT"],
  ["SMSNUSDT", "SAMSUNGUSDT"],
  ["ANTHUSDT", "ANTHROPICUSDT"],
];

function stripUsdtSuffix(token: string): string {
  const upper = token.trim().toUpperCase().replace(/[-_/\s]/g, "");
  return upper.endsWith("USDT") && upper.length > 4 ? upper.slice(0, -4) : upper;
}

export function normalizeAliasLookupToken(raw: string | null | undefined): string {
  const upper = (raw ?? "").trim().toUpperCase().replace(/[-_/\s]/g, "");
  if (!upper) return "";
  const colonIdx = upper.indexOf(":");
  const tail = colonIdx >= 0 ? upper.slice(colonIdx + 1) : upper;
  return stripUsdtSuffix(tail);
}

/** 仅按精确词元（去掉可选 USDT 后缀后全等）展开等价别名词根，严禁把 XAU/CL 等无关子串误并。 */
export function expandAliasSearchTerms(
  rawQuery: string,
  aliasGroups: ReadonlyArray<ReadonlyArray<string>>
): string[] {
  const cleaned = rawQuery.trim().toUpperCase();
  if (!cleaned) return [];
  const terms = new Set<string>([cleaned]);
  const queryBase = normalizeAliasLookupToken(cleaned);
  if (queryBase) {
    for (const group of aliasGroups) {
      const bases = group.map(normalizeAliasLookupToken).filter(Boolean);
      // 仅当输入与词组任一别名精确匹配时展开等价词组（含短 ticker），
      // 避免输半截字母 "O" 就误并无关币种。
      if (bases.includes(queryBase)) {
        for (const base of bases) {
          terms.add(base);
        }
      }
    }
  }
  return Array.from(terms);
}

export function symbolEquivalentBases(
  symbol: string,
  aliasGroups: ReadonlyArray<ReadonlyArray<string>>
): Set<string> {
  const base = normalizeAliasLookupToken(symbol);
  const out = new Set<string>();
  if (!base) return out;
  out.add(base);
  for (const group of aliasGroups) {
    const bases = group.map(normalizeAliasLookupToken).filter(Boolean);
    if (bases.includes(base)) {
      for (const item of bases) out.add(item);
    }
  }
  return out;
}

export function matchesWithAliasGroups(
  candidates: ReadonlyArray<string | null | undefined>,
  rawQuery: string,
  aliasGroups: ReadonlyArray<ReadonlyArray<string>>
): boolean {
  const terms = expandAliasSearchTerms(rawQuery, aliasGroups);
  if (terms.length === 0) return true;
  const haystacks = candidates
    .map((item) => (item ?? "").trim().toUpperCase())
    .filter(Boolean);
  if (haystacks.length === 0) return false;
  for (const term of terms) {
    for (const hay of haystacks) {
      if (hay.includes(term)) return true;
    }
  }
  return false;
}

export function formatAliasOriginalBadge(
  originalSymbol: string | null | undefined,
  canonicalSymbol: string | null | undefined
): string | null {
  const orig = normalizeAliasLookupToken(originalSymbol);
  const canon = normalizeAliasLookupToken(canonicalSymbol);
  if (!orig || !canon || orig === canon) return null;
  return `别名 ${orig}`;
}
