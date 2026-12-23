import {
  CaretDownOutlined,
  CaretRightOutlined,
  QuestionCircleOutlined,
  SwapOutlined,
  WarningOutlined
} from "@ant-design/icons";
import { Alert, Button, Card, Space, Table, Tag, Tooltip, Typography } from "antd";
import type { ColumnsType } from "antd/es/table";
import { useEffect, useMemo, useState } from "react";
import type {
  TriageDossierResponse,
  TriageEquilibriumAnalysis,
  TriageEquilibriumLegFunding,
  TriageEquilibriumPeerRow,
  TriageEquilibriumReverseTarget,
  TriageEquilibriumTimelineEvent,
  TriageFundingAndEventsBlock,
  TriageLegIntervalTransition,
  TriageRegimeAnalysis,
  TriageRegimeLegState,
  TriageVenueAnchorBlock
} from "../../api/triage";
import { marketTypeText } from "../../constants/marketLabels";

export interface TriageFundingModelInput {
  analysis: TriageEquilibriumAnalysis | null | undefined;
  regime?: TriageRegimeAnalysis | null;
  venueAnchor?: TriageVenueAnchorBlock | null;
  openSpreadPct?: number | null;
  fundingEvents?: TriageFundingAndEventsBlock | null;
  route: TriageDossierResponse["route"];
}

interface TriageEquilibriumCardProps extends TriageFundingModelInput {
  model?: TriageFundingModel;
  onSwitchRoute: (target: TriageEquilibriumReverseTarget) => void;
}

export interface LegTableRow {
  key: "buy" | "sell";
  side: "long" | "short";
  dirLabel: string;
  exchange: string;
  marketType: string;
  rawSymbol?: string | null;
  hlDex?: string | null;
  legPrice: number | null;
  intervalHours: number | null;
  intervalChangedFrom: number | null;
  intervalTransition: TriageLegIntervalTransition | null;
  minutesToSettlement: number | null;
  nextSettlementMs: number | null;
  reportedRatePct: number | null;
  projectedRatePct: number | null;
  steadyRatePct: number | null;
  premiumPct: number | null;
  rawPremiumPct: number | null;
  premiumSource: string;
  premiumDelta15mPct: number | null;
  premiumDeltaSpanMin: number | null;
  capPct: number | null;
  floorPct: number | null;
  capSource: string;
  currentLocked: boolean;
  twapRampingWarning: boolean;
  offhoursHalfPremium: boolean;
  nearCapSqueeze: boolean;
  resetSuspected: boolean;
  isCapped: boolean;
}

export interface TriageFundingDecomp {
  spread: number | null;
  indexDiff: number | null;
  premDiff: number | null;
  idxGap: number;
  tag: { text: string; color: string };
}

export interface TriageFundingModel {
  buyRow: LegTableRow;
  sellRow: LegTableRow;
  legRows: LegTableRow[];
  hasSpotLeg: boolean;
  hasAnyFundingData: boolean;
  hasIntervalMismatch: boolean;
  decomp: TriageFundingDecomp;
  timeline: TriageEquilibriumTimelineEvent[];
  peers: TriageEquilibriumPeerRow[];
  nextEvent: TriageEquilibriumTimelineEvent | null;
  nextNetFundingPct: number | null;
  nextNetFundingLabel: string;
  cum4h: number | null;
  ledgerBadge: { text: string; color: string };
  quickSummary: string;
  capSummary: string;
}

function isFiniteNum(v: number | null | undefined): v is number {
  return typeof v === "number" && Number.isFinite(v);
}

export function fmtFundingPct(v: number | null | undefined, digits = 2): string {
  if (!isFiniteNum(v)) return "—";
  return `${v >= 0 ? "+" : ""}${v.toFixed(digits)}%`;
}

function fmtSignedZeroCleanPct(v: number | null | undefined, digits = 3): string {
  if (!isFiniteNum(v)) return "—";
  const threshold = 0.5 * 10 ** -digits;
  if (Math.abs(v) < threshold) {
    return `${(0).toFixed(digits)}%`;
  }
  return `${v > 0 ? "+" : ""}${v.toFixed(digits)}%`;
}

function fmtLegPrice(v: number | null | undefined): string {
  if (!isFiniteNum(v)) return "";
  if (v === 0) return "0";
  const abs = Math.abs(v);
  if (abs >= 1000) return v.toFixed(2);
  if (abs >= 1) return Number(v.toPrecision(6)).toString();
  if (abs >= 1e-6) {
    const decimals = Math.min(8, Math.max(4, Math.ceil(-Math.log10(abs)) + 4));
    return v.toFixed(decimals).replace(/0+$/, "").replace(/\.$/, "");
  }
  return v.toPrecision(5);
}

interface PremiumSourceMeta {
  label: "原生" | "估";
  isNative: boolean;
  tooltip: string;
}

const PREMIUM_SOURCE_META: Record<string, PremiumSourceMeta> = {
  exchange_premium: {
    label: "原生",
    isNative: true,
    tooltip: "交易所原生溢价指数（exchange_premium）：交易所直接上报，与资金费率公式同源"
  },
  mark_index: {
    label: "估",
    isNative: false,
    tooltip: "估算溢价（mark_index）：由标记价格相对现货指数价差近似推算"
  },
  approx_mark_index: {
    label: "估",
    isNative: false,
    tooltip: "估算溢价（approx_mark_index）：由标记价格相对现货指数价差近似估算"
  },
  spot_median: {
    label: "估",
    isNative: false,
    tooltip: "估算溢价（spot_median）：由合约中间价相对同标的现货中位价近似估算"
  },
  peer_index_fallback: {
    label: "估",
    isNative: false,
    tooltip: "估算溢价（peer_index_fallback）：由合约中间价相对跨所参考指数中位价近似估算"
  }
};

function resolvePremiumSourceMeta(source: string): PremiumSourceMeta | null {
  const key = source.trim().toLowerCase();
  return PREMIUM_SOURCE_META[key] ?? null;
}

function fmtClockHm(ms: number | null | undefined): string {
  if (!isFiniteNum(ms) || ms <= 0) return "";
  const d = new Date(ms);
  const hh = String(d.getHours()).padStart(2, "0");
  const mm = String(d.getMinutes()).padStart(2, "0");
  return `${hh}:${mm}`;
}

function formatCapRange(floorPct: number | null, capPct: number | null, capSource: string): string {
  if (!isFiniteNum(capPct) && !isFiniteNum(floorPct)) return "—";
  const suffix = capSource === "assumed" ? "(估)" : "";
  if (isFiniteNum(capPct) && isFiniteNum(floorPct) && Math.abs(capPct + floorPct) < 1e-4) {
    return `±${capPct.toFixed(2)}%${suffix}`;
  }
  const f = isFiniteNum(floorPct) ? `${floorPct.toFixed(2)}%` : "—";
  const c = isFiniteNum(capPct) ? `+${capPct.toFixed(2)}%` : "—";
  return `${f} ~ ${c}${suffix}`;
}

function formatIntervalTransitionText(tr: TriageLegIntervalTransition): string {
  const base = tr.badge_text.trim();
  if (!base) return "";
  const cst = (tr.earliest_switch_cst ?? "").trim();
  if (cst && !base.includes(cst) && !base.includes("最快")) {
    return `${base} · 最快 ${cst}`;
  }
  if (!cst && isFiniteNum(tr.earliest_switch_at_ms) && tr.earliest_switch_at_ms > 0) {
    const hm = fmtClockHm(tr.earliest_switch_at_ms);
    if (hm && !base.includes(hm) && !base.includes("最快")) {
      return `${base} · 最快 ${hm}`;
    }
  }
  return base;
}

function resolveTransitionCapsuleColor(tone: string | undefined): string {
  if (tone === "red") return "red";
  if (tone === "orange") return "orange";
  if (tone === "green") return "green";
  if (tone === "blue") return "blue";
  if (tone === "purple") return "purple";
  return "default";
}

function buildLegRow(
  key: "buy" | "sell",
  eqLeg: TriageEquilibriumLegFunding | undefined,
  regLeg: TriageRegimeLegState | undefined,
  fallbackExchange: string,
  fallbackMarketType: string,
  fallbackRawSymbol: string | null,
  fallbackHlDex: string | null,
  legPrice: number | null | undefined,
  fallbackRate: number | null | undefined,
  fallbackInterval: number | null | undefined
): LegTableRow {
  const side: "long" | "short" = key === "buy" ? "long" : "short";
  const marketType = eqLeg?.market_type ?? regLeg?.market_type ?? fallbackMarketType;
  const isSpot = marketType === "spot";
  const projected = isFiniteNum(eqLeg?.projected_current_rate_pct)
    ? eqLeg.projected_current_rate_pct
    : regLeg?.effective_funding_rate_pct ?? (isSpot ? 0 : fallbackRate ?? null);
  const reported = eqLeg?.reported_rate_pct ?? regLeg?.raw_funding_rate_pct ?? (isSpot ? 0 : fallbackRate ?? null);
  const capPct = eqLeg?.cap_pct ?? regLeg?.cap_pct ?? null;
  const floorPct = eqLeg?.floor_pct ?? regLeg?.floor_pct ?? null;
  const nearCap = Boolean(
    eqLeg?.near_cap_squeeze
    || regLeg?.is_capped
    || (isFiniteNum(projected) && isFiniteNum(capPct) && capPct > 0 && projected >= capPct - 0.02)
    || (isFiniteNum(projected) && isFiniteNum(floorPct) && floorPct < 0 && projected <= floorPct + 0.02)
  );
  let premiumPct: number | null = isSpot ? 0 : null;
  let premiumSource = isSpot ? "spot" : "";
  if (isSpot) {
    premiumPct = 0;
    premiumSource = "spot";
  } else if (isFiniteNum(regLeg?.premium_pct)) {
    premiumPct = regLeg.premium_pct;
    premiumSource = regLeg.premium_source ?? "";
  } else if (isFiniteNum(eqLeg?.premium_index_pct)) {
    premiumPct = eqLeg.premium_index_pct;
    premiumSource = eqLeg.premium_source ?? "";
  } else {
    premiumPct = null;
    premiumSource = regLeg?.premium_source ?? eqLeg?.premium_source ?? "";
  }
  return {
    key,
    side,
    dirLabel: key === "buy" ? "买(多)" : "卖(空)",
    exchange: eqLeg?.exchange ?? regLeg?.exchange ?? fallbackExchange,
    marketType,
    rawSymbol: fallbackRawSymbol,
    hlDex: fallbackHlDex,
    legPrice: isFiniteNum(legPrice) ? legPrice : null,
    intervalHours: isSpot ? null : (eqLeg?.interval_hours ?? regLeg?.interval_hours ?? fallbackInterval ?? null),
    intervalChangedFrom: regLeg?.interval_changed_from ?? null,
    intervalTransition: isSpot ? null : (regLeg?.interval_transition ?? null),
    minutesToSettlement: isSpot ? null : (eqLeg?.minutes_to_settlement ?? regLeg?.minutes_to_settlement ?? null),
    nextSettlementMs: isSpot ? null : (eqLeg?.next_settlement_ms ?? null),
    reportedRatePct: reported,
    projectedRatePct: projected,
    steadyRatePct: isSpot ? 0 : (isFiniteNum(eqLeg?.steady_rate_pct) ? eqLeg.steady_rate_pct : null),
    premiumPct,
    rawPremiumPct: isSpot ? null : (isFiniteNum(regLeg?.raw_premium_pct) ? regLeg.raw_premium_pct : null),
    premiumSource,
    premiumDelta15mPct: regLeg?.premium_delta_15m_pct ?? null,
    premiumDeltaSpanMin: regLeg?.premium_delta_span_min ?? null,
    capPct: isSpot ? null : capPct,
    floorPct: isSpot ? null : floorPct,
    capSource: eqLeg?.cap_source ?? regLeg?.cap_source ?? "",
    currentLocked: Boolean(eqLeg?.current_locked),
    twapRampingWarning: Boolean(eqLeg?.twap_ramping_warning),
    offhoursHalfPremium: Boolean(eqLeg?.offhours_half_premium),
    nearCapSqueeze: nearCap,
    resetSuspected: Boolean(regLeg?.reset_suspected),
    isCapped: Boolean(regLeg?.is_capped)
  };
}

function legProjectedBadge(row: LegTableRow): { text: string; color: string } | null {
  if (row.marketType === "spot") return null;
  const refRate = isFiniteNum(row.projectedRatePct) ? row.projectedRatePct : row.reportedRatePct;
  if (!isFiniteNum(refRate)) return null;
  const cf = row.side === "long" ? -refRate : refRate;
  const dirWord = cf > 0.005 ? "收息" : cf < -0.005 ? "付息" : "平息";
  const tone = cf > 0.005 ? "green" : cf < -0.005 ? "red" : "default";
  if (row.currentLocked) {
    return { text: `已锁 · ${dirWord}`, color: cf < -0.005 ? "red" : "blue" };
  }
  if (row.twapRampingWarning) {
    return { text: `爬升 · ${dirWord}`, color: cf < -0.005 ? "red" : "orange" };
  }
  if (row.nearCapSqueeze) {
    return { text: `打满 · ${dirWord}`, color: tone };
  }
  if (row.offhoursHalfPremium) {
    return { text: `休市半溢 · ${dirWord}`, color: "purple" };
  }
  return { text: dirWord, color: tone };
}

export function buildTriageFundingModel({
  analysis,
  regime,
  venueAnchor,
  openSpreadPct,
  fundingEvents,
  route
}: TriageFundingModelInput): TriageFundingModel {
  const buyRow = buildLegRow(
    "buy",
    analysis?.buy_leg_funding,
    regime?.buy_leg,
    route.buy_exchange,
    route.buy_market_type,
    route.buy_raw_symbol,
    route.buy_hl_dex,
    route.buy_ask,
    fundingEvents?.buy_funding_rate_pct,
    fundingEvents?.buy_interval_hours
  );
  const sellRow = buildLegRow(
    "sell",
    analysis?.sell_leg_funding,
    regime?.sell_leg,
    route.sell_exchange,
    route.sell_market_type,
    route.sell_raw_symbol,
    route.sell_hl_dex,
    route.sell_bid,
    fundingEvents?.sell_funding_rate_pct,
    fundingEvents?.sell_interval_hours
  );
  const legRows = [buyRow, sellRow];
  const hasSpotLeg = route.buy_market_type === "spot" || route.sell_market_type === "spot";
  const hasIntervalMismatch = Boolean(
    route.buy_market_type !== "spot"
    && route.sell_market_type !== "spot"
    && buyRow.intervalHours
    && sellRow.intervalHours
    && buyRow.intervalHours !== sellRow.intervalHours
  );

  // 价差来源物理拆解：当前合约价差 ≈ 两所现货指数差 + 两所合约溢价差
  const spread = isFiniteNum(openSpreadPct)
    ? openSpreadPct
    : isFiniteNum(analysis?.live_open_spread_pct)
      ? analysis.live_open_spread_pct
      : null;

  const buyIdx = analysis?.buy_leg_funding?.index_price ?? regime?.buy_leg?.index_price ?? venueAnchor?.buy_index_price ?? null;
  const sellIdx = analysis?.sell_leg_funding?.index_price ?? regime?.sell_leg?.index_price ?? venueAnchor?.sell_index_price ?? null;
  let indexDiff: number | null = null;
  if (isFiniteNum(buyIdx) && isFiniteNum(sellIdx) && buyIdx > 0 && sellIdx > 0) {
    indexDiff = (2.0 * (sellIdx - buyIdx)) / (sellIdx + buyIdx) * 100.0;
  } else if (isFiniteNum(venueAnchor?.buy_sell_index_diff_pct)) {
    indexDiff = venueAnchor.buy_sell_index_diff_pct;
  }

  let premDiff: number | null = null;
  if (isFiniteNum(buyRow.premiumPct) && isFiniteNum(sellRow.premiumPct)) {
    premDiff = sellRow.premiumPct - buyRow.premiumPct;
  } else if (isFiniteNum(regime?.premium_gap_pct)) {
    premDiff = regime.premium_gap_pct;
  }

  const idxGap = Math.max(
    isFiniteNum(indexDiff) ? Math.abs(indexDiff) : 0,
    isFiniteNum(venueAnchor?.index_max_gap_pct) ? Math.abs(venueAnchor.index_max_gap_pct) : 0
  );

  let tag: { text: string; color: string };
  if (hasSpotLeg && isFiniteNum(indexDiff) && Math.abs(indexDiff) >= 0.5) {
    tag = { text: "现指偏离", color: "orange" };
  } else if (!hasSpotLeg && isFiniteNum(indexDiff) && Math.abs(indexDiff) >= 0.5) {
    tag = { text: "指数劈叉 · 属成分博弈", color: "orange" };
  } else if (regime?.code === "PRICED_IN_FUNDING_TRAP") {
    tag = { text: "溢价横盘无松动 · 慎正开", color: "red" };
  } else if (regime?.code === "PREMIUM_COLLAPSE_LAG" || regime?.code === "PREMIUM_SURGE_LAG") {
    tag = { text: "指数一致 · 合约溢价异动", color: "green" };
  } else if (isFiniteNum(indexDiff) && Math.abs(indexDiff) < 0.15 && isFiniteNum(premDiff) && Math.abs(premDiff) >= 0.3) {
    tag = { text: "指数一致 · 纯合约掉队", color: "green" };
  } else if (isFiniteNum(indexDiff) && Math.abs(indexDiff) < 0.15) {
    tag = { text: hasSpotLeg ? "现指基本一致" : "两所指数基本一致", color: "default" };
  } else if (isFiniteNum(indexDiff)) {
    tag = { text: hasSpotLeg ? "现指略有偏离" : "两所指数略有偏差", color: "orange" };
  } else {
    tag = { text: "指数价暂缺", color: "default" };
  }
  const decomp: TriageFundingDecomp = { spread, indexDiff, premDiff, idxGap, tag };

  const timeline = analysis?.funding_timeline ?? [];
  const peers = analysis?.peer_comparison ?? [];
  const nextEvent = timeline[0] ?? null;
  const within4h = timeline.filter((e) => e.offset_minutes <= 245);
  const cum4h = within4h.length > 0
    ? within4h[within4h.length - 1].cumulative_net_cf_pct
    : (regime?.expected_4h_net_funding_pct ?? null);

  let ledgerBadge: { text: string; color: string };
  if (isFiniteNum(decomp.indexDiff) && Math.abs(decomp.indexDiff) >= 0.5) {
    ledgerBadge = { text: "指数劈叉 · 留意成分变动", color: "orange" };
  } else if (regime?.code === "PRICED_IN_FUNDING_TRAP") {
    ledgerBadge = { text: "持续贴水 · 逆风付息", color: "red" };
  } else if (regime?.code === "PREMIUM_COLLAPSE_LAG") {
    ledgerBadge = { text: "溢价急收 · 定价滞后", color: "green" };
  } else if (regime?.code === "PREMIUM_SURGE_LAG") {
    ledgerBadge = { text: "溢价骤扩 · 异动窗口", color: "blue" };
  } else if (buyRow.twapRampingWarning || sellRow.twapRampingWarning) {
    ledgerBadge = { text: "周期初爬升预警", color: "red" };
  } else {
    const refCf = nextEvent?.net_cf_pct ?? cum4h;
    if (isFiniteNum(refCf) && refCf > 0.05) ledgerBadge = { text: "近期顺风收息", color: "green" };
    else if (isFiniteNum(refCf) && refCf < -0.05) ledgerBadge = { text: "近期逆风付息", color: "orange" };
    else ledgerBadge = { text: "资费平稳", color: "default" };
  }

  let nextNetFundingPct: number | null = null;
  let nextNetFundingLabel = "下次净资费";
  if (nextEvent) {
    const hm = fmtClockHm(nextEvent.at_ms);
    nextNetFundingPct = nextEvent.net_cf_pct;
    nextNetFundingLabel = `下次净资费${hm ? ` (${hm})` : ""}`;
  } else if (isFiniteNum(regime?.expected_1h_net_funding_pct)) {
    nextNetFundingPct = regime.expected_1h_net_funding_pct;
    nextNetFundingLabel = "预计 1h 净资费";
  } else if (
    fundingEvents?.immediate_settlement?.ok
    && isFiniteNum(fundingEvents.immediate_settlement.immediate_net_cashflow_pct)
  ) {
    nextNetFundingPct = fundingEvents.immediate_settlement.immediate_net_cashflow_pct;
    nextNetFundingLabel = "下次净资费";
  } else if (isFiniteNum(fundingEvents?.current_cycle_edge_pct)) {
    nextNetFundingPct = fundingEvents.current_cycle_edge_pct;
    nextNetFundingLabel = "当前净资费";
  }

  const summaryParts: string[] = [];
  if (nextEvent) {
    const hm = fmtClockHm(nextEvent.at_ms);
    summaryParts.push(`下次结算${hm ? `(${hm})` : ""} ${fmtFundingPct(nextEvent.net_cf_pct)}`);
  }
  if (isFiniteNum(cum4h)) {
    summaryParts.push(`4h 累计 ${fmtFundingPct(cum4h)}`);
  }
  const quickSummary = summaryParts.join(" · ");

  const buyCapStr = buyRow.marketType === "spot" ? "现货" : formatCapRange(buyRow.floorPct, buyRow.capPct, buyRow.capSource);
  const sellCapStr = sellRow.marketType === "spot" ? "现货" : formatCapRange(sellRow.floorPct, sellRow.capPct, sellRow.capSource);
  const capSummary = buyCapStr === "—" && sellCapStr === "—" ? "" : `${buyCapStr} / ${sellCapStr}`;

  const hasAnyFundingData = Boolean(
    analysis?.buy_leg_funding
    || analysis?.sell_leg_funding
    || regime
    || isFiniteNum(fundingEvents?.buy_funding_rate_pct)
    || isFiniteNum(fundingEvents?.sell_funding_rate_pct)
  );

  return {
    buyRow,
    sellRow,
    legRows,
    hasSpotLeg,
    hasAnyFundingData,
    hasIntervalMismatch,
    decomp,
    timeline,
    peers,
    nextEvent,
    nextNetFundingPct,
    nextNetFundingLabel,
    cum4h,
    ledgerBadge,
    quickSummary,
    capSummary
  };
}

interface TriageHeroFundingTableProps {
  model: TriageFundingModel;
  canonicalSymbol?: string | null;
}

export function TriageHeroFundingTable({ model, canonicalSymbol }: TriageHeroFundingTableProps) {
  return (
    <div className="triage-hero-table-wrap" data-testid="triage-hero-funding-table">
      <table className="triage-hero-table triage-mono">
        <thead>
          <tr>
            <th>方向 · 交易所 · 价格</th>
            <th>
              <Tooltip title="主行优先展示交易所此刻当前费率与本腿收支方向（做多负费=收息、做空负费=付息）；副行保留按持仓方向折算的本期预计结算收支及预测费率">
                <span className="triage-help-th">
                  当前费率（收支） <QuestionCircleOutlined />
                </span>
              </Tooltip>
            </th>
            <th>
              <Tooltip title="主行为当前结算周期与距下次结算倒计时；副行直接展示周期切换条件、进度与最快切回/切快时刻">
                <span className="triage-help-th">
                  资费周期 · 变周期时机 <QuestionCircleOutlined />
                </span>
              </Tooltip>
            </th>
            <th className="is-right">
              <Tooltip title="驱动永续合约资金费率的溢价指数及最近 15 分钟变化幅度；「原生」代表交易所直出，「估」代表标记/指数或现货参考近似估算">
                <span className="triage-help-th">
                  溢价指数 · 15m变化 <QuestionCircleOutlined />
                </span>
              </Tooltip>
            </th>
          </tr>
        </thead>
        <tbody>
          {model.legRows.map((r) => {
            const isSpot = r.marketType === "spot";
            const badge = legProjectedBadge(r);
            const rawCf = isFiniteNum(r.projectedRatePct)
              ? (r.side === "long" ? -r.projectedRatePct : r.projectedRatePct)
              : null;
            const cf = rawCf !== null ? (Object.is(rawCf, -0) ? 0 : rawCf) : null;
            const cfColor = cf !== null ? (cf > 0.005 ? "#10b981" : cf < -0.005 ? "#ef4444" : undefined) : undefined;
            const showSteadyDiff =
              isFiniteNum(r.projectedRatePct)
              && isFiniteNum(r.steadyRatePct)
              && Math.abs(r.steadyRatePct - r.projectedRatePct) >= 0.05;

            const iv = r.intervalHours ? `${r.intervalHours}h` : "—";
            const eta = isFiniteNum(r.minutesToSettlement) ? `剩 ${Math.max(0, Math.round(r.minutesToSettlement))}m` : "—";
            const hm = fmtClockHm(r.nextSettlementMs);
            const tr = r.intervalTransition;
            const showCapsule = Boolean(tr && tr.phase !== "STABLE" && tr.badge_text);
            const capsuleText = showCapsule && tr ? formatIntervalTransitionText(tr) : "";

            const delta = r.premiumDelta15mPct;
            const span = r.premiumDeltaSpanMin ?? 15;
            const hasDelta = isFiniteNum(delta);
            const arrow = hasDelta ? (delta >= 0.3 ? " ↗" : delta <= -0.3 ? " ↘" : "") : "";
            let deltaToneClass = "is-muted";
            if (hasDelta && Math.abs(delta) >= 0.3) {
              if (isFiniteNum(r.premiumPct)) {
                const prevAbs = Math.abs(r.premiumPct - delta);
                const curAbs = Math.abs(r.premiumPct);
                deltaToneClass = curAbs < prevAbs - 0.15 ? "is-good" : curAbs > prevAbs + 0.15 ? "is-bad" : "is-muted";
              } else {
                deltaToneClass = delta > 0 ? "is-good" : "is-bad";
              }
            }
            const srcMeta = !isSpot && isFiniteNum(r.premiumPct) ? resolvePremiumSourceMeta(r.premiumSource) : null;
            const isDenoised = !isSpot && isFiniteNum(r.rawPremiumPct);
            const priceText = fmtLegPrice(r.legPrice);
            const mktLabel = marketTypeText(r.exchange, r.marketType, r.rawSymbol, canonicalSymbol);

            const projSub = !isSpot && isFiniteNum(r.projectedRatePct) && cf !== null ? (
              <div className="triage-hero-cell-sub">
                <span>预计</span>
                <strong style={{ color: cfColor }} data-testid={`triage-proj-cf-${r.key}`}>
                  {fmtSignedZeroCleanPct(cf, 3)}
                </strong>
                <span className="triage-proj-raw-rate">
                  费率 {fmtSignedZeroCleanPct(r.projectedRatePct, 3)}
                </span>
                {showSteadyDiff && isFiniteNum(r.steadyRatePct) ? (
                  <span
                    className="triage-proj-raw-rate"
                    data-testid={`triage-proj-steady-${r.key}`}
                  >
                    · 下期稳态 {fmtSignedZeroCleanPct(r.steadyRatePct, 3)}
                  </span>
                ) : null}
              </div>
            ) : null;

            return (
              <tr key={r.key}>
                {/* 列 1：方向 · 交易所 · 价格 */}
                <td>
                  <div className="triage-hero-cell-main">
                    <Tag color={r.side === "long" ? "green" : "volcano"} style={{ marginInlineEnd: 0 }}>
                      {r.dirLabel}
                    </Tag>
                    <strong className="triage-hero-exchange">{r.exchange}</strong>
                    {isSpot ? <Tag style={{ marginInlineEnd: 0 }}>现货</Tag> : null}
                    {r.hlDex ? <Tag color="cyan" style={{ marginInlineEnd: 0 }}>{r.hlDex}</Tag> : null}
                  </div>
                  <div className="triage-hero-cell-sub">
                    <span>{mktLabel}</span>
                    {priceText ? <span>@ {priceText}</span> : null}
                  </div>
                </td>

                {/* 列 2：当前费率（主视觉） + 预计结算收支（副行） */}
                <td>
                  {isSpot ? (
                    <div className="triage-hero-cell-main triage-hero-muted">—</div>
                  ) : (
                    <div className="triage-hero-rate-cell" data-testid={`triage-proj-cell-${r.key}`}>
                      <div className="triage-hero-cell-main">
                        <strong
                          className="triage-hero-primary-num"
                          data-testid={`triage-cur-rate-${r.key}`}
                        >
                          {fmtSignedZeroCleanPct(r.reportedRatePct, 3)}
                        </strong>
                        {badge ? (
                          <Tag color={badge.color} style={{ marginInlineEnd: 0 }}>
                            {badge.text}
                          </Tag>
                        ) : null}
                        {r.resetSuspected ? (
                          <Tag color="orange" style={{ marginInlineEnd: 0 }}>
                            刚过整点
                          </Tag>
                        ) : null}
                      </div>
                      {showSteadyDiff && isFiniteNum(r.steadyRatePct) && isFiniteNum(r.projectedRatePct) && projSub ? (
                        <Tooltip
                          title={`本期预计结算费率 ${fmtSignedZeroCleanPct(r.projectedRatePct, 3)}；若当前溢价维持，下期稳态费率约 ${fmtSignedZeroCleanPct(r.steadyRatePct, 3)}`}
                        >
                          {projSub}
                        </Tooltip>
                      ) : projSub}
                    </div>
                  )}
                </td>

                {/* 列 3：资费周期 · 变周期时机 */}
                <td>
                  {isSpot ? (
                    <div className="triage-hero-cell-main triage-hero-muted">现货（无资费）</div>
                  ) : (
                    <>
                      <div className="triage-hero-cell-main">
                        <strong className="triage-hero-primary-num">{iv}</strong>
                        <span className="triage-hero-muted">
                          · {eta}
                          {hm ? ` (${hm})` : ""}
                        </span>
                      </div>
                      <div className="triage-hero-cell-sub">
                        {showCapsule && tr ? (
                          <Tooltip title={tr.detail_text || tr.badge_text}>
                            <Tag
                              color={resolveTransitionCapsuleColor(tr.badge_tone)}
                              style={{ marginInlineEnd: 0 }}
                              data-testid={`triage-interval-capsule-${r.key}`}
                            >
                              {capsuleText}
                            </Tag>
                          </Tooltip>
                        ) : r.intervalChangedFrom ? (
                          <Tag color="orange" style={{ marginInlineEnd: 0 }}>
                            原 {r.intervalChangedFrom}h 已切换
                          </Tag>
                        ) : !model.hasAnyFundingData ? (
                          <span>暂无资费快照</span>
                        ) : (
                          <span>固定周期 · 无切换</span>
                        )}
                      </div>
                    </>
                  )}
                </td>

                {/* 列 4：溢价指数 · 15m 变化 */}
                <td className="is-right">
                  {isSpot ? (
                    <div className="triage-hero-cell-main is-right">0.00%</div>
                  ) : (
                    <div className="triage-hero-prem-cell" data-testid={`triage-prem-cell-${r.key}`}>
                      <div className="triage-hero-cell-main is-right">
                        {isDenoised ? (
                          <Tooltip
                            title={`2m去噪中位 ${fmtFundingPct(r.premiumPct, 2)}（当前瞬时 ${fmtFundingPct(r.rawPremiumPct, 2)}）`}
                          >
                            <span style={{ display: "inline-flex", alignItems: "center", gap: 4, cursor: "help" }}>
                              <strong className="triage-hero-primary-num">{fmtFundingPct(r.premiumPct, 2)}</strong>
                              <span
                                className="triage-prem-src-badge is-denoised"
                                data-testid={`triage-prem-denoised-${r.key}`}
                              >
                                2m稳
                              </span>
                            </span>
                          </Tooltip>
                        ) : (
                          <strong className="triage-hero-primary-num">{fmtFundingPct(r.premiumPct, 2)}</strong>
                        )}
                        {srcMeta ? (
                          <Tooltip title={srcMeta.tooltip}>
                            <span className={`triage-prem-src-badge ${srcMeta.isNative ? "is-native" : "is-est"}`}>
                              {srcMeta.label}
                            </span>
                          </Tooltip>
                        ) : null}
                      </div>
                      {hasDelta ? (
                        <div className={`triage-hero-cell-sub is-right triage-hero-delta ${deltaToneClass}`}>
                          {span}m {fmtFundingPct(delta, 1)}
                          {arrow}
                        </div>
                      ) : null}
                    </div>
                  )}
                </td>
              </tr>
            );
          })}
        </tbody>
      </table>
    </div>
  );
}

export function TriageEquilibriumCard({
  analysis,
  regime,
  venueAnchor,
  openSpreadPct,
  fundingEvents,
  route,
  model: precomputedModel,
  onSwitchRoute
}: TriageEquilibriumCardProps) {
  const [capsOpen, setCapsOpen] = useState(false);
  const [peersOpen, setPeersOpen] = useState(false);
  const [timelineOpen, setTimelineOpen] = useState(false);

  const routeIdentity = `${route.symbol}|${route.buy_exchange}|${route.buy_market_type}|${route.buy_raw_symbol ?? ""}|${route.sell_exchange}|${route.sell_market_type}|${route.sell_raw_symbol ?? ""}|${route.buy_hl_dex ?? ""}|${route.sell_hl_dex ?? ""}`;
  useEffect(() => {
    setCapsOpen(false);
    setPeersOpen(false);
    setTimelineOpen(false);
  }, [routeIdentity]);

  const fallbackModel = useMemo(
    () =>
      precomputedModel
        ? null
        : buildTriageFundingModel({
            analysis,
            regime,
            venueAnchor,
            openSpreadPct,
            fundingEvents,
            route
          }),
    [precomputedModel, analysis, regime, venueAnchor, openSpreadPct, fundingEvents, route]
  );
  const model = precomputedModel ?? fallbackModel!;
  const { buyRow, sellRow, legRows, hasSpotLeg, decomp, timeline, peers, ledgerBadge, quickSummary } = model;

  const detailColumns = useMemo<ColumnsType<LegTableRow>>(
    () => [
      {
        title: "方向 · 交易所",
        key: "dir",
        render: (_, r) => (
          <Space size={6} className="triage-mono" style={{ whiteSpace: "nowrap" }}>
            <Tag color={r.side === "long" ? "green" : "volcano"} style={{ marginInlineEnd: 0 }}>
              {r.dirLabel}
            </Tag>
            <strong>{r.exchange}</strong>
            {r.hlDex ? <Tag color="cyan" style={{ marginInlineEnd: 0 }}>{r.hlDex}</Tag> : null}
          </Space>
        )
      },
      {
        title: "当前 / 预计 / 稳态费率",
        key: "rates",
        align: "right",
        render: (_, r) => {
          if (r.marketType === "spot") {
            return <Typography.Text type="secondary">现货（无资费）</Typography.Text>;
          }
          const steadyTxt = isFiniteNum(r.steadyRatePct) ? ` · 稳态 ${fmtSignedZeroCleanPct(r.steadyRatePct, 3)}` : "";
          return (
            <span className="triage-mono" style={{ whiteSpace: "nowrap" }}>
              现 {fmtFundingPct(r.reportedRatePct, 3)} · 预 {fmtSignedZeroCleanPct(r.projectedRatePct, 3)}
              {steadyTxt}
            </span>
          );
        }
      },
      {
        title: "资费上下限",
        key: "cap",
        align: "right",
        render: (_, r) => (
          <Typography.Text className="triage-mono" style={{ whiteSpace: "nowrap" }}>
            {r.marketType === "spot" ? "—" : formatCapRange(r.floorPct, r.capPct, r.capSource)}
          </Typography.Text>
        )
      },
      {
        title: "溢价数据源 · 稳定性",
        key: "prem_src",
        align: "right",
        render: (_, r) => {
          if (r.marketType === "spot") return <span className="triage-mono">—</span>;
          const srcMeta = isFiniteNum(r.premiumPct) ? resolvePremiumSourceMeta(r.premiumSource) : null;
          const isDenoised = isFiniteNum(r.rawPremiumPct);
          return (
            <Space size={6} className="triage-mono" style={{ whiteSpace: "nowrap" }}>
              {srcMeta ? (
                <Tooltip title={srcMeta.tooltip}>
                  <span className={`triage-prem-src-badge ${srcMeta.isNative ? "is-native" : "is-est"}`}>
                    {srcMeta.label}
                  </span>
                </Tooltip>
              ) : (
                <Typography.Text type="secondary">—</Typography.Text>
              )}
              {isDenoised ? (
                <Tooltip title={`2m去噪中位 ${fmtFundingPct(r.premiumPct, 2)}（当前瞬时 ${fmtFundingPct(r.rawPremiumPct, 2)}）`}>
                  <span className="triage-prem-src-badge is-denoised">2m稳（瞬时 {fmtFundingPct(r.rawPremiumPct, 2)}）</span>
                </Tooltip>
              ) : null}
            </Space>
          );
        }
      }
    ],
    []
  );

  const peerColumns = useMemo<ColumnsType<TriageEquilibriumPeerRow>>(
    () => [
      {
        title: "路线（买→卖）",
        key: "route",
        render: (_, r) => (
          <Space size={4} wrap>
            <strong className="triage-mono">
              {r.buy_exchange} → {r.sell_exchange}
            </strong>
            {r.is_current ? <Tag color="blue" style={{ marginInlineEnd: 0 }}>当前</Tag> : null}
            {r.twap_ramping_warning ? (
              <Tooltip title="该路线存在周期初爬升态，整点结算资费将显著高于此刻显示值">
                <Tag color="red" style={{ marginInlineEnd: 0 }}>爬升</Tag>
              </Tooltip>
            ) : null}
          </Space>
        )
      },
      {
        title: "周期(买/卖)",
        key: "intervals",
        render: (_, r) => {
          const bText = r.buy_market_type === "spot" ? "现货" : r.buy_interval_hours ? `${r.buy_interval_hours}h` : "—";
          const sText = r.sell_market_type === "spot" ? "现货" : r.sell_interval_hours ? `${r.sell_interval_hours}h` : "—";
          return <span className="triage-mono">{bText} / {sText}</span>;
        }
      },
      {
        title: "当前价差",
        dataIndex: "live_open_pct",
        align: "right",
        render: (v: number) => <span className="triage-mono">{fmtFundingPct(v)}</span>
      },
      {
        title: "下 1h 净资费",
        dataIndex: "next_1h_funding_pct",
        align: "right",
        render: (v: number) => (
          <span
            className="triage-mono"
            style={{ color: v < -0.005 ? "#ef4444" : v > 0.005 ? "#10b981" : undefined }}
          >
            {fmtFundingPct(v)}
          </span>
        )
      },
      {
        title: "对齐周期累计净资费",
        key: "aligned",
        align: "right",
        render: (_, r) => (
          <strong
            className="triage-mono"
            style={{ color: r.aligned_funding_pct < -0.005 ? "#ef4444" : r.aligned_funding_pct > 0.005 ? "#10b981" : undefined }}
          >
            {fmtFundingPct(r.aligned_funding_pct)} ({r.aligned_hours}h)
          </strong>
        )
      },
      {
        title: "操作",
        key: "op",
        align: "right",
        render: (_, r) =>
          r.is_current ? (
            <Typography.Text type="secondary" style={{ fontSize: 12 }}>当前</Typography.Text>
          ) : (
            <Button
              size="small"
              type="link"
              onClick={() =>
                onSwitchRoute({
                  symbol: r.symbol,
                  pair_type: r.buy_market_type === "spot" || r.sell_market_type === "spot" ? "SF" : "FR",
                  buy_exchange: r.buy_exchange,
                  buy_market_type: r.buy_market_type,
                  buy_raw_symbol: r.buy_raw_symbol,
                  buy_hl_dex: r.buy_hl_dex,
                  sell_exchange: r.sell_exchange,
                  sell_market_type: r.sell_market_type,
                  sell_raw_symbol: r.sell_raw_symbol,
                  sell_hl_dex: r.sell_hl_dex,
                  strategy_type: "SPREAD_REVERSION"
                })
              }
            >
              研判
            </Button>
          )
      }
    ],
    [onSwitchRoute]
  );

  const timelineColumns = useMemo<ColumnsType<TriageEquilibriumTimelineEvent>>(
    () => [
      {
        title: "结算时刻",
        key: "time",
        render: (_, ev) => {
          const hm = fmtClockHm(ev.at_ms);
          return (
            <span className="triage-mono">
              {hm ? `${hm} ` : ""}(+{Math.round(ev.offset_minutes)}m)
            </span>
          );
        }
      },
      {
        title: "买(多)腿",
        key: "buy",
        align: "right",
        render: (_, ev) => (
          <span className="triage-mono">{ev.buy_leg_settled ? fmtFundingPct(ev.buy_leg_cf_pct, 3) : "—"}</span>
        )
      },
      {
        title: "卖(空)腿",
        key: "sell",
        align: "right",
        render: (_, ev) => (
          <span className="triage-mono">{ev.sell_leg_settled ? fmtFundingPct(ev.sell_leg_cf_pct, 3) : "—"}</span>
        )
      },
      {
        title: "本次净资费",
        dataIndex: "net_cf_pct",
        align: "right",
        render: (v: number) => (
          <span className="triage-mono" style={{ color: v >= 0 ? "#10b981" : "#ef4444" }}>
            {fmtFundingPct(v, 3)}
          </span>
        )
      },
      {
        title: "累计净资费",
        dataIndex: "cumulative_net_cf_pct",
        align: "right",
        render: (v: number) => (
          <strong className="triage-mono" style={{ color: v >= 0 ? "#10b981" : "#ef4444" }}>
            {fmtFundingPct(v, 3)}
          </strong>
        )
      }
    ],
    []
  );

  if (!model.hasAnyFundingData && (!analysis || analysis.status === "unavailable")) {
    return (
      <Card className="triage-block-card" size="small" title="双腿资费与溢价变化">
        <Typography.Text type="secondary">
          {analysis?.error || "当前路线缺少双腿实时快照，暂未生成资费与溢价明细"}
        </Typography.Text>
      </Card>
    );
  }

  const ramping = Boolean(buyRow.twapRampingWarning || sellRow.twapRampingWarning);
  const rev = analysis?.reverse_evaluation;
  const showReverseStrip = Boolean(
    analysis?.direction_verdict === "REVERSE_BETTER"
    && rev?.can_recommend !== false
    && rev?.reverse_target_query
  );
  const maxTimelineHours = timeline.length > 0 ? Math.max(1, Math.round(timeline[timeline.length - 1].offset_minutes / 60)) : 4;
  const transCmp = analysis?.transition_comparison?.has_material_change ? analysis.transition_comparison : null;

  return (
    <Card
      className="triage-block-card triage-funding-card"
      size="small"
      title={
        <Space size={8} wrap>
          <span>双腿资费与溢价变化</span>
          <Tag color={ledgerBadge.color}>{ledgerBadge.text}</Tag>
          {model.hasIntervalMismatch ? (
            <Tag color="orange">
              周期不同 ({buyRow.intervalHours}h / {sellRow.intervalHours}h)
            </Tag>
          ) : null}
        </Space>
      }
      extra={
        quickSummary ? (
          <Typography.Text type="secondary" className="triage-mono" style={{ fontSize: 12 }}>
            {quickSummary}
          </Typography.Text>
        ) : null
      }
    >
      <Space direction="vertical" size={10} style={{ width: "100%" }}>
        {/* 1 行价差来源物理拆解 */}
        <div className="triage-decomp-strip triage-mono" data-testid="triage-decomp-strip">
          <div className="triage-decomp-formula">
            <strong>价差来源</strong>
            <span>
              当前合约价差 <strong>{fmtFundingPct(decomp.spread)}</strong>
            </span>
            <Tooltip title="受双腿盘口吃单宽度、标记价/冲击价口径差及采集时间差影响，实时合约价差与两项之和存在轻微偏差">
              <span className="triage-decomp-op" style={{ cursor: "help" }}>
                ≈
              </span>
            </Tooltip>
            <span>
              {hasSpotLeg ? "现指偏离" : "两所现货指数差"}{" "}
              <strong
                style={{
                  color: isFiniteNum(decomp.indexDiff)
                    ? Math.abs(decomp.indexDiff) >= 0.5
                      ? "#f59e0b"
                      : Math.abs(decomp.indexDiff) < 0.15
                        ? "#10b981"
                        : "#f59e0b"
                    : undefined
                }}
              >
                {fmtFundingPct(decomp.indexDiff)}
              </strong>
            </span>
            <span className="triage-decomp-op">+</span>
            <span>
              两所合约溢价差{" "}
              <strong style={{ color: "var(--triage-accent)" }}>{fmtFundingPct(decomp.premDiff)}</strong>
            </span>
          </div>
          <Tag color={decomp.tag.color} style={{ marginInlineEnd: 0 }}>
            {decomp.tag.text}
          </Tag>
        </div>

        {/* 1 行价差合理性账本（仅 status === "ok" 展示，否则隐藏不留空壳） */}
        {analysis?.spread_rationality?.status === "ok" ? (() => {
          const rat = analysis.spread_rationality;
          const isPositiveVerdict =
            rat.verdict_code === "DOUBLE_POSITIVE"
            || rat.verdict_code === "TAILWIND"
            || rat.verdict_code === "NEUTRAL_SAFE";
          const steadyHrColor = isFiniteNum(rat.steady_net_hourly_pct)
            ? rat.steady_net_hourly_pct > 0.01
              ? "#10b981"
              : rat.steady_net_hourly_pct < -0.01
                ? "#ef4444"
                : undefined
            : undefined;
          const netSpreadColor = isFiniteNum(rat.net_tradable_spread_pct)
            ? rat.net_tradable_spread_pct > 0
              ? "#10b981"
              : "#ef4444"
            : undefined;
          const tipLines: string[] = [
            `扣费净价差 ${fmtFundingPct(rat.net_tradable_spread_pct)} = 开仓价差 ${fmtFundingPct(rat.open_spread_pct)} - 往返费 ${rat.round_trip_fee_pct.toFixed(2)}% - 0.5×盘口宽(${(0.5 * rat.book_width_pct).toFixed(2)}%)`,
            `本期推算净资费 ${fmtFundingPct(rat.projected_net_hourly_pct, 3)}/h ｜ 稳态净资费 ${fmtFundingPct(rat.steady_net_hourly_pct, 3)}/h`
          ];
          if (isFiniteNum(rat.next_settlement_minutes) && isFiniteNum(rat.next_settlement_net_cf_pct)) {
            tipLines.push(
              `下次结算：约 ${Math.round(rat.next_settlement_minutes)}m 后，预计净收支 ${fmtFundingPct(rat.next_settlement_net_cf_pct, 3)}`
            );
          }
          if (rat.includes_interval_switch && rat.interval_switch_note) {
            tipLines.push(`已计入周期切换：${rat.interval_switch_note}`);
          }
          if (rat.index_divergence_dir === "positive" && isFiniteNum(rat.index_diff_pct)) {
            tipLines.push(
              `正指数劈叉 ${fmtFundingPct(rat.index_diff_pct)}，扣除指数差后纯合约净价差 ${fmtFundingPct(rat.pure_contract_net_spread_pct)}`
            );
          }
          return (
            <Tooltip title={tipLines.join(" ｜ ")}>
              <div
                className="triage-rationality-strip triage-mono"
                data-testid="triage-rationality-strip"
              >
                <div className="triage-decomp-formula">
                  <strong>价差合理性</strong>
                  <span>
                    稳态净资费{" "}
                    <strong style={{ color: steadyHrColor }}>
                      {isFiniteNum(rat.steady_net_hourly_pct) ? `${fmtFundingPct(rat.steady_net_hourly_pct, 2)}/h` : "—"}
                    </strong>
                  </span>
                  <span className="triage-decomp-op">·</span>
                  <span>
                    扣费净价差{" "}
                    <strong style={{ color: netSpreadColor }}>
                      {fmtFundingPct(rat.net_tradable_spread_pct, 2)}
                    </strong>
                  </span>
                  {!isPositiveVerdict ? (
                    <>
                      <span className="triage-decomp-op">·</span>
                      <span>
                        可扛{" "}
                        <strong>
                          {rat.verdict_code === "NEGATIVE_NET_SPREAD"
                            ? "0.0h"
                            : isFiniteNum(rat.runway_hours)
                              ? rat.runway_capped
                                ? "72h+"
                                : `${rat.runway_hours.toFixed(1)}h`
                              : "—"}
                        </strong>
                        {rat.verdict_code !== "NEGATIVE_NET_SPREAD" && isFiniteNum(rat.runway_settlements)
                          ? `（${rat.runway_settlements}次结算）`
                          : ""}
                      </span>
                      {rat.includes_interval_switch && rat.interval_switch_note ? (
                        <Tag color="purple" style={{ marginInlineEnd: 0 }}>
                          {rat.interval_switch_note}
                        </Tag>
                      ) : null}
                      {rat.index_divergence_dir === "positive" &&
                      ((isFiniteNum(rat.pure_contract_net_spread_pct) && rat.pure_contract_net_spread_pct <= 0) ||
                        (isFiniteNum(rat.pure_contract_net_spread_pct) &&
                          (rat.runway_pure_capped || isFiniteNum(rat.runway_pure_hours)))) ? (
                        <>
                          <span className="triage-decomp-op">｜</span>
                          {isFiniteNum(rat.pure_contract_net_spread_pct) && rat.pure_contract_net_spread_pct <= 0 ? (
                            <Typography.Text type="danger" strong>
                              纯合约倒挂·赌指数回归
                            </Typography.Text>
                          ) : (
                            <span>
                              扣指数差：仅扛{" "}
                              <strong
                                style={{
                                  color:
                                    !rat.runway_pure_capped && (rat.runway_pure_hours ?? 0) < 4
                                      ? "#ef4444"
                                      : "#f59e0b"
                                }}
                              >
                                {rat.runway_pure_capped ? "72h+" : `${rat.runway_pure_hours!.toFixed(1)}h`}
                              </strong>
                            </span>
                          )}
                        </>
                      ) : null}
                    </>
                  ) : null}
                </div>
                <Tag
                  color={rat.verdict_tone === "default" ? undefined : rat.verdict_tone}
                  style={{ marginInlineEnd: 0 }}
                >
                  {rat.verdict_label}
                </Tag>
              </div>
            </Tooltip>
          );
        })() : null}

        {ramping ? (
          <Alert
            type="error"
            showIcon
            icon={<WarningOutlined />}
            message="周期初提醒：交易所刚过整点，当前显示费率偏低，按此刻溢价推算整点结算将显著走阔"
          />
        ) : null}

        {/* 条件反手提示条（仅反手更优时展示，纯大白话） */}
        {showReverseStrip && rev?.reverse_target_query ? (
          <div className="triage-reverse-strip" data-testid="triage-reverse-strip">
            <Space wrap size={8}>
              <Tag color="blue" style={{ marginInlineEnd: 0 }}>
                反手吃资费更优
              </Tag>
              <span>
                反向{" "}
                <strong>
                  买 {rev.reverse_target_query.buy_exchange}（{marketTypeText(rev.reverse_target_query.buy_exchange, rev.reverse_target_query.buy_market_type, rev.reverse_target_query.buy_raw_symbol)}）
                  → 卖 {rev.reverse_target_query.sell_exchange}（{marketTypeText(rev.reverse_target_query.sell_exchange, rev.reverse_target_query.sell_market_type, rev.reverse_target_query.sell_raw_symbol)}）
                </strong>
                ：反手价差 <strong className="triage-mono">{fmtFundingPct(rev.live_reverse_open_pct)}</strong>
                {isFiniteNum(rev.projected_1h_cf_pct) ? (
                  <>
                    ，下 1h 净资费{" "}
                    <strong className="triage-mono" style={{ color: rev.projected_1h_cf_pct >= 0 ? "#10b981" : "#ef4444" }}>
                      {fmtFundingPct(rev.projected_1h_cf_pct)}
                    </strong>
                  </>
                ) : null}
                {isFiniteNum(rev.projected_funding_cf_pct) ? (
                  <>
                    ，{rev.hold_minutes ? `${Math.round(rev.hold_minutes)}m ` : ""}累计净资费{" "}
                    <strong className="triage-mono" style={{ color: rev.projected_funding_cf_pct >= 0 ? "#10b981" : "#ef4444" }}>
                      {fmtFundingPct(rev.projected_funding_cf_pct)}
                    </strong>
                  </>
                ) : null}
              </span>
            </Space>
            <Button
              size="small"
              type="primary"
              icon={<SwapOutlined />}
              onClick={() => onSwitchRoute(rev.reverse_target_query!)}
            >
              切反手研判
            </Button>
          </div>
        ) : null}

        {/* 周期切换影响对比条（仅存在实质切换预期时按需渲染，常规币种零额外元素） */}
        {transCmp ? (
          <div
            className={`triage-transition-comparison ${
              transCmp.impact === "adverse"
                ? "is-adverse"
                : transCmp.impact === "favorable"
                  ? "is-favorable"
                  : ""
            }`}
            data-testid="triage-transition-comparison"
          >
            <div className="triage-transition-comparison-head triage-mono">
              <Space size={6} wrap>
                <Tag
                  color={
                    transCmp.impact === "adverse"
                      ? "red"
                      : transCmp.impact === "favorable"
                        ? "green"
                        : "orange"
                  }
                  style={{ marginInlineEnd: 0 }}
                >
                  {transCmp.impact === "adverse"
                    ? "周期切换·逆风"
                    : transCmp.impact === "favorable"
                      ? "周期切换·顺风"
                      : "周期切换影响"}
                </Tag>
                {transCmp.switch_events?.map((ev, idx) => (
                  <span key={`${ev.leg}-${ev.exchange}-${idx}`}>
                    <strong>{ev.exchange}</strong>{" "}
                    {ev.from_hours ? `${ev.from_hours}h→` : ""}
                    {ev.to_hours}h
                    {isFiniteNum(ev.switch_at_ms) ? ` (${fmtClockHm(ev.switch_at_ms)})` : ""}
                  </span>
                ))}
              </Space>
              <Space size={10} wrap>
                <span>
                  8h净息{" "}
                  <strong>{fmtFundingPct(transCmp.static_8h_cf_pct)}</strong>
                  {" → "}
                  <strong
                    style={{
                      color:
                        transCmp.dynamic_8h_cf_pct < transCmp.static_8h_cf_pct
                          ? "#ef4444"
                          : transCmp.dynamic_8h_cf_pct > transCmp.static_8h_cf_pct
                            ? "#10b981"
                            : undefined
                    }}
                  >
                    {fmtFundingPct(transCmp.dynamic_8h_cf_pct)}
                  </strong>
                </span>
                <span>
                  保本线{" "}
                  <strong>{fmtFundingPct(transCmp.static_be_pct)}</strong>
                  {" → "}
                  <strong>{fmtFundingPct(transCmp.dynamic_be_pct)}</strong>
                </span>
              </Space>
            </div>
            {transCmp.summary_zh ? (
              <div className="triage-transition-comparison-note">{transCmp.summary_zh}</div>
            ) : null}
          </div>
        ) : null}

        {/* 三个紧凑折叠入口（次级参数 / 多所路线 / 逐整点表） */}
        <Space size={8} wrap>
          <Button
            size="small"
            data-testid="triage-funding-caps-toggle"
            icon={capsOpen ? <CaretDownOutlined /> : <CaretRightOutlined />}
            onClick={() => setCapsOpen((v) => !v)}
          >
            资费上下限与预计明细{model.capSummary ? ` (${model.capSummary})` : ""}
          </Button>
          {peers.length > 0 ? (
            <Button
              size="small"
              icon={peersOpen ? <CaretDownOutlined /> : <CaretRightOutlined />}
              onClick={() => setPeersOpen((v) => !v)}
            >
              同币多所路线对比 ({peers.length} 条)
            </Button>
          ) : null}
          {timeline.length > 0 ? (
            <Button
              size="small"
              icon={timelineOpen ? <CaretDownOutlined /> : <CaretRightOutlined />}
              onClick={() => setTimelineOpen((v) => !v)}
            >
              未来 {maxTimelineHours}h 逐整点结算表
            </Button>
          ) : null}
        </Space>

        {capsOpen ? (
          <Table
            size="small"
            pagination={false}
            rowKey="key"
            columns={detailColumns}
            dataSource={legRows}
            scroll={{ x: 560 }}
          />
        ) : null}

        {peersOpen && peers.length > 0 ? (
          <Table
            size="small"
            pagination={false}
            rowKey={(r) => `${r.buy_exchange}-${r.sell_exchange}-${r.buy_raw_symbol ?? ""}-${r.sell_raw_symbol ?? ""}`}
            columns={peerColumns}
            dataSource={peers}
            scroll={{ x: 560 }}
          />
        ) : null}

        {timelineOpen && timeline.length > 0 ? (
          <Table
            size="small"
            pagination={false}
            rowKey="at_ms"
            columns={timelineColumns}
            dataSource={timeline}
            scroll={{ y: 180 }}
          />
        ) : null}
      </Space>
    </Card>
  );
}
