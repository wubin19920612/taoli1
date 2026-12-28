import type {
  HuiceV23AddedRow,
  HuiceV23BlockedRow,
  HuiceV23MatchedRow,
  HuiceV23ShadowComparison,
  TriageSignalItem
} from "../api/triage";

export type UnifiedQueueSource = "both" | "v23_added" | "legacy_only" | "legacy_plain";
export type UnifiedSourceFilter = "all" | "both" | "v23_added" | "legacy_only";

export interface UnifiedActionableEntry {
  signal: TriageSignalItem;
  source: UnifiedQueueSource;
  routeKey: string;
  isSyntheticV23: boolean;
  blockedHit: HuiceV23BlockedRow | null;
  matchedHit: HuiceV23MatchedRow | null;
  addedHit: HuiceV23AddedRow | null;
}

export interface UnifiedActionableBuildResult {
  entries: UnifiedActionableEntry[];
  counts: {
    all: number;
    allVisible: number;
    both: number;
    v23Added: number;
    legacyOnly: number;
    legacyPlain: number;
  };
}

const V23_TRACK_SHORT_LABELS: Record<string, string> = {
  MODE1_PULSE: "价差脉冲",
  MODE2_CONFLUENCE: "价差+吃息",
  MODE3_INTERMEDIATE_HARVEST: "切频收息",
  CORE45_RECALL: "Core45召回",
  SAME_EXCHANGE_USDC_PULSE: "同所UTA脉冲",
  SAME_EXCHANGE_USDC_CARRY: "同所UTA吃息",
  CROSS_USDC_ZERO_FX: "跨所双USDC",
  DEX_ZERO_FEE_PULSE: "0费DEX",
  UNPRICED_LOCKED_TWAP: "拍前锁息"
};

export function getV23SubTrackShortLabel(subTrack?: string | null, fallbackBadge?: string | null): string {
  if (subTrack && V23_TRACK_SHORT_LABELS[subTrack]) return V23_TRACK_SHORT_LABELS[subTrack];
  const cleaned = (fallbackBadge || subTrack || "").replace(/^\[v2\.3\s*/i, "").replace(/\]$/, "").trim();
  return cleaned || "v2.3新增";
}

function tierRank(tier: string | null | undefined): number {
  const t = (tier || "").trim().toUpperCase();
  if (t === "S") return 0;
  if (t === "J") return 1;
  if (t === "O") return 2;
  return 3;
}

function finiteNum(val: unknown): number | null {
  return typeof val === "number" && Number.isFinite(val) ? val : null;
}

function buildStrategyFromSubTrack(subTrack?: string | null): "FUNDING_CARRY" | "SPREAD_REVERSION" {
  return subTrack === "SAME_EXCHANGE_USDC_CARRY" || subTrack === "UNPRICED_LOCKED_TWAP"
    ? "FUNDING_CARRY"
    : "SPREAD_REVERSION";
}

export function adaptV23AddedToSignal(
  row: HuiceV23AddedRow,
  generatedAtMs: number,
  pinnedKeys: ReadonlySet<string>
): TriageSignalItem {
  const v23 = row.v23;
  const openPct = finiteNum(v23.open_spread_pct);
  const closePct = finiteNum(v23.close_spread_pct);
  const vStar = finiteNum(v23.v_star);
  const carry8hBp = finiteNum(v23.carry_8h_bp);
  const netEdge = vStar;
  const tier = (v23.tier || "").trim().toUpperCase();
  const buyRate = finiteNum(v23.buy_funding_rate_pct);
  const sellRate = finiteNum(v23.sell_funding_rate_pct);
  const buyIsSpot = String(row.route.buy_market_type || "future").toLowerCase() === "spot";
  const sellIsSpot = String(row.route.sell_market_type || "future").toLowerCase() === "spot";
  const fundingDiff =
    finiteNum(v23.funding_diff_pct) ??
    ((buyIsSpot || buyRate !== null) && (sellIsSpot || sellRate !== null)
      ? (sellIsSpot ? 0 : sellRate!) - (buyIsSpot ? 0 : buyRate!)
      : null);

  return {
    signal_id: `v23:${row.route_key}`,
    signal_key: row.route_key,
    route_key: row.route_key,
    strategy_type: buildStrategyFromSubTrack(v23.sub_track),
    tier: "ACTIONABLE",
    queue_tier: tier,
    h_star: v23.h_star,
    v_star: vStar,
    symbol: row.symbol,
    pair_type: row.pair_type || row.route.pair_type || "FF",
    route: {
      symbol: row.route.symbol || row.symbol,
      pair_type: row.route.pair_type || row.pair_type || "FF",
      buy_exchange: row.route.buy_exchange,
      buy_market_type: row.route.buy_market_type || "future",
      buy_raw_symbol: row.route.buy_raw_symbol ?? null,
      buy_hl_dex: row.route.buy_hl_dex ?? null,
      sell_exchange: row.route.sell_exchange,
      sell_market_type: row.route.sell_market_type || "future",
      sell_raw_symbol: row.route.sell_raw_symbol ?? null,
      sell_hl_dex: row.route.sell_hl_dex ?? null
    },
    metrics: {
      open_spread_pct: openPct,
      executable_open_pct: openPct,
      close_spread_pct: closePct,
      v_star: vStar,
      conservative_net_edge_pct: netEdge,
      net_edge_pct: netEdge,
      carry_8h_bp: carry8hBp,
      buy_premium_pct: buyIsSpot ? null : finiteNum(v23.buy_premium_pct),
      sell_premium_pct: sellIsSpot ? null : finiteNum(v23.sell_premium_pct),
      premium_diff_pct: buyIsSpot || sellIsSpot ? null : finiteNum(v23.premium_diff_pct),
      buy_funding_rate_pct: buyIsSpot ? null : buyRate,
      sell_funding_rate_pct: sellIsSpot ? null : sellRate,
      buy_funding_interval_hours: buyIsSpot ? null : finiteNum(v23.buy_funding_interval_hours),
      sell_funding_interval_hours: sellIsSpot ? null : finiteNum(v23.sell_funding_interval_hours),
      buy_funding_cap_pct: buyIsSpot ? null : finiteNum(v23.buy_funding_cap_pct),
      buy_funding_floor_pct: buyIsSpot ? null : finiteNum(v23.buy_funding_floor_pct),
      sell_funding_cap_pct: sellIsSpot ? null : finiteNum(v23.sell_funding_cap_pct),
      sell_funding_floor_pct: sellIsSpot ? null : finiteNum(v23.sell_funding_floor_pct),
      funding_diff_pct: fundingDiff,
      volume_24h_usdt: finiteNum(v23.min_vol_24h_usdt),
      trigger_mode: v23.trigger_mode ?? null,
      queue_tier: tier
    },
    red_flags: [],
    score: tier === "S" ? Math.max(80, Math.round(70 + (vStar ?? 0) * 15)) : Math.max(60, Math.round(55 + (vStar ?? 0) * 15)),
    expires_at_ms: 0,
    created_at_ms: generatedAtMs,
    pinned: pinnedKeys.has(row.route_key),
    engine_version: "v2.3",
    params_hash: v23.params_hash ?? null,
    sub_track: v23.sub_track ?? null,
    sub_track_badge: v23.sub_track_badge ?? null
  };
}

export interface ShadowResolverFn {
  (params: {
    exactKey?: string | null;
    symbol?: string | null;
    buyExchange?: string | null;
    buyMarketType?: string | null;
    buyRawSymbol?: string | null;
    buyHlDex?: string | null;
    sellExchange?: string | null;
    sellMarketType?: string | null;
    sellRawSymbol?: string | null;
    sellHlDex?: string | null;
  }): {
    blocked: HuiceV23BlockedRow | null;
    matched: HuiceV23MatchedRow | null;
    added: HuiceV23AddedRow | null;
  };
}

/**
 * #T056: 统一「待判」可做合集融合与三梯队排序（方案 A）。
 * - 梯队 1（置顶）：双中（both_matched）
 * - 梯队 2：v2.3 新增（严格仅 S / J 级，O 级薄肉留在 v2.3 Tab 审计）
 * - 梯队 3（沉底）：仅旧待判（v2.3 建议拦）
 * - 未命中影子桶或影子关闭时保留为 legacy_plain（按既有顺序）。
 */
export function buildUnifiedActionableEntries(params: {
  actionable: ReadonlyArray<TriageSignalItem>;
  huiceShadow: HuiceV23ShadowComparison | null;
  resolveShadow: ShadowResolverFn;
  getRouteKey: (sig: TriageSignalItem) => string;
  pinnedKeys: ReadonlySet<string>;
  hideLegacyOnly: boolean;
  generatedAtMs: number;
}): UnifiedActionableBuildResult {
  const {
    actionable,
    huiceShadow,
    resolveShadow,
    getRouteKey,
    pinnedKeys,
    hideLegacyOnly,
    generatedAtMs
  } = params;

  const shadowEnabled = Boolean(huiceShadow?.enabled);
  const seenRouteKeys = new Set<string>();
  const bothEntries: UnifiedActionableEntry[] = [];
  const addedEntries: UnifiedActionableEntry[] = [];
  const plainEntries: UnifiedActionableEntry[] = [];
  const legacyOnlyEntries: UnifiedActionableEntry[] = [];

  for (const sig of actionable) {
    const rk = getRouteKey(sig);
    if (rk) seenRouteKeys.add(rk);
    if (!shadowEnabled) {
      plainEntries.push({
        signal: sig,
        source: "legacy_plain",
        routeKey: rk,
        isSyntheticV23: false,
        blockedHit: null,
        matchedHit: null,
        addedHit: null
      });
      continue;
    }
    const match = resolveShadow({
      exactKey: rk,
      symbol: sig.route.symbol || sig.symbol,
      buyExchange: sig.route.buy_exchange,
      buyMarketType: String(sig.route.buy_market_type || "future"),
      buyRawSymbol: sig.route.buy_raw_symbol,
      buyHlDex: sig.route.buy_hl_dex,
      sellExchange: sig.route.sell_exchange,
      sellMarketType: String(sig.route.sell_market_type || "future"),
      sellRawSymbol: sig.route.sell_raw_symbol,
      sellHlDex: sig.route.sell_hl_dex
    });
    if (match.matched) {
      seenRouteKeys.add(match.matched.route_key);
      bothEntries.push({
        signal: sig,
        source: "both",
        routeKey: rk,
        isSyntheticV23: false,
        blockedHit: null,
        matchedHit: match.matched,
        addedHit: null
      });
    } else if (match.added) {
      // 拍间时序差下若旧信号缺 raw_symbol 经 7 元键命中 added，同步去重并归入 both，严防双卡并存
      seenRouteKeys.add(match.added.route_key);
      bothEntries.push({
        signal: sig,
        source: "both",
        routeKey: rk,
        isSyntheticV23: false,
        blockedHit: null,
        matchedHit: null,
        addedHit: match.added
      });
    } else if (match.blocked) {
      seenRouteKeys.add(match.blocked.route_key);
      legacyOnlyEntries.push({
        signal: sig,
        source: "legacy_only",
        routeKey: rk,
        isSyntheticV23: false,
        blockedHit: match.blocked,
        matchedHit: null,
        addedHit: null
      });
    } else {
      plainEntries.push({
        signal: sig,
        source: "legacy_plain",
        routeKey: rk,
        isSyntheticV23: false,
        blockedHit: null,
        matchedHit: null,
        addedHit: null
      });
    }
  }

  if (shadowEnabled) {
    for (const row of huiceShadow?.v23_only_added ?? []) {
      const tier = (row.v23.tier || "").trim().toUpperCase();
      // 严格排除 O 级薄肉进入统一待判，仅接纳 S / J 级
      if (tier !== "S" && tier !== "J") continue;
      if (seenRouteKeys.has(row.route_key)) continue;
      seenRouteKeys.add(row.route_key);
      addedEntries.push({
        signal: adaptV23AddedToSignal(row, generatedAtMs, pinnedKeys),
        source: "v23_added",
        routeKey: row.route_key,
        isSyntheticV23: true,
        blockedHit: null,
        matchedHit: null,
        addedHit: row
      });
    }
  }

  bothEntries.sort((a, b) => {
    const tr = tierRank(a.matchedHit?.v23.tier) - tierRank(b.matchedHit?.v23.tier);
    if (tr !== 0) return tr;
    const va = finiteNum(a.matchedHit?.v23.v_star) ?? finiteNum(a.signal.v_star) ?? -Infinity;
    const vb = finiteNum(b.matchedHit?.v23.v_star) ?? finiteNum(b.signal.v_star) ?? -Infinity;
    if (vb !== va) return vb - va;
    return (b.signal.score || 0) - (a.signal.score || 0);
  });

  addedEntries.sort((a, b) => {
    const tr = tierRank(a.addedHit?.v23.tier) - tierRank(b.addedHit?.v23.tier);
    if (tr !== 0) return tr;
    const va = finiteNum(a.addedHit?.v23.v_star) ?? -Infinity;
    const vb = finiteNum(b.addedHit?.v23.v_star) ?? -Infinity;
    return vb - va;
  });

  plainEntries.sort((a, b) => (b.signal.score || 0) - (a.signal.score || 0));

  legacyOnlyEntries.sort((a, b) => {
    const oa = finiteNum(a.signal.metrics.open_spread_pct) ?? -Infinity;
    const ob = finiteNum(b.signal.metrics.open_spread_pct) ?? -Infinity;
    if (ob !== oa) return ob - oa;
    return (b.signal.score || 0) - (a.signal.score || 0);
  });

  const entries = [...bothEntries, ...addedEntries, ...plainEntries, ...legacyOnlyEntries];
  const all = entries.length;
  const allVisible = hideLegacyOnly ? all - legacyOnlyEntries.length : all;

  return {
    entries,
    counts: {
      all,
      allVisible,
      both: bothEntries.length,
      v23Added: addedEntries.length,
      legacyOnly: legacyOnlyEntries.length,
      legacyPlain: plainEntries.length
    }
  };
}
