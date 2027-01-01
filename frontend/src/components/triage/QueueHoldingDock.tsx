import { memo, useCallback, useEffect, useMemo, useRef, useState } from "react";
import { fetchWebAstroCards, type WebAstroCard } from "../../api/astroCards";
import {
  buildPairMonitorUrlForCard,
  buildTriageUrlForCard,
  formatCardDisplayTitle,
  formatFundingIntervalLabel,
  formatStepTiersTooltip,
  resolveLiqNote,
} from "../astro/AstroCardFormatters";
import { startAdaptivePoll } from "../../utils/pageVisibility";
import "./QueueHoldingDock.css";

const HOLDING_DOCK_OPEN_STORAGE_KEY = "taoli1:triage-queue-holding-dock-open.v1";
const HOLDING_DOCK_POLL_ACTIVE_MS = 8_000;
const HOLDING_DOCK_POLL_BLURRED_MS = 16_000;
const NEAR_CLOSE_THRESHOLD_PCT = 0.30;

function readOpenStorage(): boolean {
  try {
    const raw = window.localStorage.getItem(HOLDING_DOCK_OPEN_STORAGE_KEY);
    if (raw === "false" || raw === "0") return false;
    return true;
  } catch {
    return true;
  }
}

function writeOpenStorage(open: boolean): void {
  try {
    window.localStorage.setItem(HOLDING_DOCK_OPEN_STORAGE_KEY, open ? "true" : "false");
  } catch {
    // 忽略受限存储异常
  }
}

function formatCompactVenue(rawVenue: string | null | undefined, dex?: string | null): string {
  const clean = (rawVenue || "").trim().toLowerCase();
  if (!clean) return "--";
  const hasGc = clean.startsWith("gc-");
  const base = hasGc ? clean.slice(3) : clean;
  const aliasMap: Record<string, string> = {
    binance: "bn",
    bybit: "by",
    okx: "ok",
    okex: "ok",
    bitget: "bg",
    bitgetr: "bg",
    gate: "gt",
    gateio: "gt",
    hyperliquid: "hl",
    "rh-lighter": "rh-lt",
    lighter: "lt",
    aster: "as",
    arcus: "ar",
  };
  const shortBase = aliasMap[base] ?? base;
  const prefix = hasGc ? "gc-" : "";
  const cleanDex = (dex || "").trim().toLowerCase();
  if (shortBase === "hl" && cleanDex && cleanDex !== "main") {
    return `${prefix}hl:${cleanDex}`;
  }
  return `${prefix}${shortBase}`;
}

function formatCompactNotional(usdt: number | null | undefined): string {
  if (usdt === null || usdt === undefined || !Number.isFinite(usdt) || usdt <= 0) return "0 U";
  if (usdt >= 10_000) return `${(usdt / 1_000).toFixed(1)}k U`;
  if (usdt >= 1_000) return `${(usdt / 1_000).toFixed(1)}k U`;
  if (usdt >= 100) return `${Math.round(usdt)} U`;
  return `${usdt.toFixed(0)} U`;
}

function formatSignedPct(val: number | null | undefined, digits = 2): string {
  if (val === null || val === undefined || !Number.isFinite(val)) return "--";
  const sign = val > 0 ? "+" : "";
  return `${sign}${val.toFixed(digits)}%`;
}

function formatNetHourly(val: number | null | undefined): string {
  if (val === null || val === undefined || !Number.isFinite(val)) return "--";
  if (Math.abs(val) < 0.0005) return "0.000%/h";
  const sign = val > 0 ? "+" : "";
  return `${sign}${val.toFixed(3)}%/h`;
}

function formatLegFundingRate(rate: number | null | undefined): string {
  if (rate === null || rate === undefined || !Number.isFinite(rate)) return "--";
  if (Math.abs(rate) < 0.0005) return "0.000";
  const sign = rate > 0 ? "+" : "";
  return `${sign}${rate.toFixed(3)}`;
}

function isSpotLegType(card: WebAstroCard, side: "A" | "B"): boolean {
  const t = String(card.type || "").trim().toUpperCase();
  if (t.length < 2) return false;
  return side === "A" ? t[0] === "S" : t[1] === "S";
}

function formatLegFundingCell(
  rate: number | null | undefined,
  intervalHours: number | null | undefined,
  isSpot: boolean,
  stealthMode: boolean
) {
  if (isSpot) {
    return <span className="qhd-leg-muted">--</span>;
  }
  const ivLabel = formatFundingIntervalLabel(intervalHours ?? null);
  const ivNum =
    typeof intervalHours === "number" && Number.isFinite(intervalHours)
      ? Math.round(intervalHours)
      : null;
  const ivCls = stealthMode
    ? ""
    : ivNum === 1
      ? " is-iv-1h"
      : ivNum === 4
        ? " is-iv-4h"
        : "";
  const hasRate = rate !== null && rate !== undefined && Number.isFinite(rate);
  return (
    <span className="qhd-leg-item">
      <span className={hasRate && Math.abs(rate) >= 0.0005 ? "qhd-leg-rate-hot" : ""}>
        {formatLegFundingRate(rate)}
      </span>
      <span className="qhd-leg-muted">/</span>
      <span className={`qhd-leg-iv${ivCls}`}>{ivLabel}</span>
    </span>
  );
}

function buildAstroCardDestination(card: WebAstroCard): string {
  if (card.id) {
    return `/?page=astro-cards&card_id=${encodeURIComponent(card.id)}`;
  }
  return buildTriageUrlForCard(card) ?? "/?page=astro-cards";
}

interface HoldingRowMeta {
  card: WebAstroCard;
  key: string;
  title: string;
  routeText: string;
  notionalText: string;
  liveOpen: number | null;
  liveClose: number | null;
  openCond: number | null;
  hasStepOpen: boolean;
  stepOpenTip: string;
  closeCond: number | null;
  hasStepClose: boolean;
  stepCloseTip: string;
  distanceToClose: number | null;
  isNearClose: boolean;
  isCloseReached: boolean;
  hasCriticalRisk: boolean;
  hasWarnRisk: boolean;
  guardianLabel: string | null;
  guardianTone: "danger" | "warn" | "ok" | null;
  liqLabel: string | null;
  liqTone: "danger" | "warn" | null;
  severityRank: number;
  spreadUrl: string | null;
  cardUrl: string;
  tip: string;
}

function buildHoldingRowMeta(card: WebAstroCard): HoldingRowMeta {
  const title = formatCardDisplayTitle(card);
  const legA = formatCompactVenue(card.buy_ex || card.venue_a, card.dex_a);
  const legB = formatCompactVenue(card.sell_ex || card.venue_b, card.dex_b);
  const routeText = `${legA}→${legB}`;
  const notionalText = formatCompactNotional(card.notional_usdt);
  const liveOpen =
    typeof card.open_spread_now === "number" && Number.isFinite(card.open_spread_now)
      ? card.open_spread_now
      : null;
  const liveClose =
    typeof card.close_spread_now === "number" && Number.isFinite(card.close_spread_now)
      ? card.close_spread_now
      : null;
  const autoOpenActive = Boolean(card.status && !card.disable_open && card.open_auto);
  const openCond =
    autoOpenActive &&
    typeof card.open_condition_pct === "number" &&
    Number.isFinite(card.open_condition_pct)
      ? card.open_condition_pct
      : null;
  const autoCloseActive = Boolean(card.status && !card.disable_close && card.close_auto);
  const closeCond =
    autoCloseActive &&
    typeof card.close_condition_pct === "number" &&
    Number.isFinite(card.close_condition_pct)
      ? card.close_condition_pct
      : null;

  // 后端 gap_to_close = close_cond - close_now（不检查 disable_close/status）；仅在自动清仓生效时计算离清仓距离
  let distanceToClose: number | null = null;
  if (autoCloseActive && typeof card.gap_to_close === "number" && Number.isFinite(card.gap_to_close)) {
    distanceToClose = -card.gap_to_close;
  } else if (
    autoCloseActive &&
    closeCond !== null &&
    liveClose !== null
  ) {
    distanceToClose = liveClose - closeCond;
  }
  const isCloseReached = distanceToClose !== null && distanceToClose <= 0;
  const isNearClose =
    distanceToClose !== null && distanceToClose > 0 && distanceToClose <= NEAR_CLOSE_THRESHOLD_PCT;

  const liqLevel = card.risk?.liq_level;
  const spotExitSev = card.risk?.spot_exit_limit_severity;
  let liqLabel: string | null = null;
  let liqTone: "danger" | "warn" | null = null;
  if (liqLevel === "breached" || liqLevel === "danger") {
    liqLabel = liqLevel === "breached" ? "强平!" : "强平危";
    liqTone = "danger";
  } else if (spotExitSev === "critical" || spotExitSev === "danger") {
    liqLabel = "限价危";
    liqTone = "danger";
  } else if (liqLevel === "warn") {
    liqLabel = "强平近";
    liqTone = "warn";
  } else if (spotExitSev === "warn") {
    liqLabel = "限价紧";
    liqTone = "warn";
  }

  let guardianLabel: string | null = null;
  let guardianTone: "danger" | "warn" | "ok" | null = null;
  const g = card.guardian;
  if (g) {
    if (g.post_close_hygiene) {
      guardianLabel = "可停";
      guardianTone = "ok";
    } else if (g.verdict === "EXIT_NOW") {
      guardianLabel = "保镖·平";
      guardianTone = "danger";
    } else if (g.verdict === "WATCH_REDUCE") {
      guardianLabel = "保镖";
      guardianTone = "warn";
    }
  }

  const hasCriticalRisk = liqTone === "danger" || guardianTone === "danger" || card.leg_imbalance;
  const hasWarnRisk = !hasCriticalRisk && (liqTone === "warn" || guardianTone === "warn" || isNearClose || isCloseReached);
  const severityRank = hasCriticalRisk ? 0 : hasWarnRisk ? 1 : 2;

  const hasStepOpen = Boolean(card.has_step_open);
  const stepOpenTip = hasStepOpen ? formatStepTiersTooltip("梯度开仓档位", card.step_open_tiers) : "";
  const hasStepClose = Boolean(card.has_step_close);
  const stepCloseTip = hasStepClose ? formatStepTiersTooltip("梯度清仓档位", card.step_close_tiers) : "";
  const tipParts = [
    `${card.name} (${card.type}) · ${routeText}`,
    `仓位 ${notionalText}`,
  ];
  if (g?.primary_reason) tipParts.push(`保镖：${g.primary_reason}`);
  if (card.risk) tipParts.push(`强平：${resolveLiqNote(card.risk)}`);
  if (card.risk?.spot_exit_limit_brief) tipParts.push(`限价：${card.risk.spot_exit_limit_brief}`);
  if (stepOpenTip) tipParts.push(stepOpenTip);
  if (stepCloseTip) tipParts.push(stepCloseTip);
  tipParts.push("点击在主窗口打开 Astro 卡片详情");

  return {
    card,
    key: card.id || `${card.name}|${card.venue_a}|${card.venue_b}|${card.type}`,
    title,
    routeText,
    notionalText,
    liveOpen,
    liveClose,
    openCond,
    hasStepOpen,
    stepOpenTip,
    closeCond,
    hasStepClose,
    stepCloseTip,
    distanceToClose,
    isNearClose,
    isCloseReached,
    hasCriticalRisk,
    hasWarnRisk,
    guardianLabel,
    guardianTone,
    liqLabel,
    liqTone,
    severityRank,
    spreadUrl: buildPairMonitorUrlForCard(card),
    cardUrl: buildAstroCardDestination(card),
    tip: tipParts.join(" ｜ "),
  };
}

const holdingRowMetaCache = new WeakMap<WebAstroCard, HoldingRowMeta>();

function getOrBuildHoldingRowMeta(card: WebAstroCard): HoldingRowMeta {
  const cached = holdingRowMetaCache.get(card);
  if (cached) return cached;
  const built = buildHoldingRowMeta(card);
  holdingRowMetaCache.set(card, built);
  return built;
}

function holdingCardKey(card: WebAstroCard): string {
  return card.id || `${card.name}|${card.venue_a}|${card.venue_b}|${card.type}`;
}

function isHoldingCardEquivalent(a: WebAstroCard, b: WebAstroCard): boolean {
  if (a === b) return true;
  return (
    a.id === b.id &&
    a.name === b.name &&
    a.type === b.type &&
    a.buy_ex === b.buy_ex &&
    a.sell_ex === b.sell_ex &&
    a.venue_a === b.venue_a &&
    a.venue_b === b.venue_b &&
    a.dex_a === b.dex_a &&
    a.dex_b === b.dex_b &&
    a.status === b.status &&
    a.holding === b.holding &&
    a.disable_open === b.disable_open &&
    a.disable_close === b.disable_close &&
    a.open_auto === b.open_auto &&
    a.close_auto === b.close_auto &&
    a.notional_usdt === b.notional_usdt &&
    a.open_spread_now === b.open_spread_now &&
    a.close_spread_now === b.close_spread_now &&
    a.open_condition_pct === b.open_condition_pct &&
    a.close_condition_pct === b.close_condition_pct &&
    a.gap_to_close === b.gap_to_close &&
    a.net_funding_hourly_pct === b.net_funding_hourly_pct &&
    a.funding_rate_a === b.funding_rate_a &&
    a.funding_rate_b === b.funding_rate_b &&
    a.funding_interval_h_a === b.funding_interval_h_a &&
    a.funding_interval_h_b === b.funding_interval_h_b &&
    a.leg_imbalance === b.leg_imbalance &&
    a.has_step_open === b.has_step_open &&
    a.has_step_close === b.has_step_close &&
    a.risk?.liq_level === b.risk?.liq_level &&
    a.risk?.liq_dist_pct_a === b.risk?.liq_dist_pct_a &&
    a.risk?.liq_dist_pct_b === b.risk?.liq_dist_pct_b &&
    a.risk?.spot_exit_limit_severity === b.risk?.spot_exit_limit_severity &&
    a.risk?.spot_exit_limit_brief === b.risk?.spot_exit_limit_brief &&
    a.guardian?.verdict === b.guardian?.verdict &&
    a.guardian?.post_close_hygiene === b.guardian?.post_close_hygiene &&
    a.guardian?.primary_reason === b.guardian?.primary_reason &&
    JSON.stringify(a.step_open_tiers ?? null) === JSON.stringify(b.step_open_tiers ?? null) &&
    JSON.stringify(a.step_close_tiers ?? null) === JSON.stringify(b.step_close_tiers ?? null)
  );
}

export function structuralShareHoldingCards(prev: WebAstroCard[], next: WebAstroCard[]): WebAstroCard[] {
  if (prev.length === 0 && next.length === 0) return prev;
  const prevByKey = new Map<string, WebAstroCard>();
  for (const item of prev) {
    prevByKey.set(holdingCardKey(item), item);
  }
  let allSame = prev.length === next.length;
  const merged = next.map((item, idx) => {
    const existing = prevByKey.get(holdingCardKey(item));
    if (existing && isHoldingCardEquivalent(existing, item)) {
      if (prev[idx] !== existing) allSame = false;
      return existing;
    }
    allSame = false;
    return item;
  });
  return allSame ? prev : merged;
}

const QueueHoldingRow = memo(function QueueHoldingRow({
  row: r,
  stealthMode,
  onOpenDestination,
}: {
  row: HoldingRowMeta;
  stealthMode: boolean;
  onOpenDestination: (destination: string) => void;
}) {
  const distText =
    r.distanceToClose === null
      ? null
      : r.isCloseReached
        ? "已达清"
        : r.isNearClose
          ? `差 ${r.distanceToClose.toFixed(2)}%`
          : `离清 +${r.distanceToClose.toFixed(2)}%`;
  const openText = r.card.disable_open
    ? "禁开"
    : !r.card.status
      ? "已暂停"
      : r.openCond !== null
        ? `开 ${formatSignedPct(r.openCond, 2)}`
        : "开 手动";
  const closeText = r.card.disable_close
    ? "禁平"
    : !r.card.status
      ? "已暂停"
      : r.closeCond !== null
        ? `清 ${formatSignedPct(r.closeCond, 2)}`
        : "清 手动";
  const netFunding = r.card.net_funding_hourly_pct;
  const fundingCls =
    stealthMode || netFunding === null || !Number.isFinite(netFunding)
      ? ""
      : netFunding > 0.0005
        ? "is-pos"
        : netFunding < -0.0005
          ? "is-neg"
          : "";
  const legASpot = isSpotLegType(r.card, "A");
  const legBSpot = isSpotLegType(r.card, "B");
  const rowCls = [
    "qhd-row",
    r.hasCriticalRisk ? "is-danger" : r.hasWarnRisk ? "is-warn" : "",
    stealthMode ? "is-stealth" : "",
  ]
    .filter(Boolean)
    .join(" ");

  return (
    <div className={rowCls} data-testid="queue-holding-dock-row">
      <button
        type="button"
        className="qhd-row-main"
        title={r.tip}
        onClick={() => onOpenDestination(r.cardUrl)}
      >
        {/* 行 1：标的 / 双腿(≥380px) / 仓位 / 风险标 ｜ 实时开/平价差 */}
        <div className="qhd-line qhd-line-top">
          <div className="qhd-line-left">
            <span className="qhd-sym">{r.title}</span>
            <span className="qhd-route qhd-route-inline">{r.routeText}</span>
            <span className="qhd-badge is-size">{r.notionalText}</span>
            {r.card.leg_imbalance ? <span className="qhd-badge is-danger">失衡</span> : null}
            {r.liqLabel ? <span className={`qhd-badge is-${r.liqTone}`}>{r.liqLabel}</span> : null}
            {r.guardianLabel ? <span className={`qhd-badge is-${r.guardianTone}`}>{r.guardianLabel}</span> : null}
            {!r.liqLabel && !r.guardianLabel && r.isCloseReached ? (
              <span className="qhd-badge is-warn">已达清</span>
            ) : !r.liqLabel && !r.guardianLabel && r.isNearClose ? (
              <span className="qhd-badge is-warn">近清仓</span>
            ) : null}
          </div>
          <span
            className={`qhd-live-spread${
              r.hasCriticalRisk ? " is-danger" : r.hasWarnRisk ? " is-warn" : " is-ok"
            }`}
            title="实时开仓价差 / 实时平仓价差"
          >
            <span className="qhd-live-open">{formatSignedPct(r.liveOpen, 2)}</span>
            <span className="qhd-live-sep">/</span>
            <span>{formatSignedPct(r.liveClose, 2)}</span>
          </span>
        </div>

        {/* 行 2：设定开/清条件（<380px 窄窗下移双腿至此） ｜ 离清距离 */}
        <div className="qhd-line qhd-line-mid">
          <div className="qhd-line-left qhd-cond-group">
            <span className="qhd-route qhd-route-narrow">{r.routeText}</span>
            <span className="qhd-cond-sep qhd-route-narrow">·</span>
            <span className="qhd-meta-item qhd-cond-open" title={r.stepOpenTip || undefined}>
              {openText}
              {r.hasStepOpen && r.openCond !== null ? <span className="qhd-step-tag">[梯]</span> : null}
            </span>
            <span className="qhd-cond-sep">·</span>
            <span className="qhd-meta-item qhd-cond-close" title={r.stepCloseTip || undefined}>
              {closeText}
              {r.hasStepClose && r.closeCond !== null ? <span className="qhd-step-tag">[梯]</span> : null}
            </span>
          </div>
          <span className={`qhd-dist${r.isCloseReached || r.isNearClose ? " is-warn" : ""}`}>
            {distText ?? "--"}
          </span>
        </div>

        {/* 行 3：净每小时资费 ｜ 买腿费率/周期 | 卖腿费率/周期 */}
        <div className="qhd-line qhd-line-bot">
          <span className={`qhd-meta-item qhd-funding ${fundingCls}`}>
            资费 {formatNetHourly(netFunding)}
          </span>
          <span className="qhd-leg-funding" title="买腿费率/周期 | 卖腿费率/周期">
            {formatLegFundingCell(r.card.funding_rate_a, r.card.funding_interval_h_a, legASpot, stealthMode)}
            <span className="qhd-leg-pipe">|</span>
            {formatLegFundingCell(r.card.funding_rate_b, r.card.funding_interval_h_b, legBSpot, stealthMode)}
          </span>
        </div>
      </button>
      {r.spreadUrl ? (
        <button
          type="button"
          className="qhd-chart-btn"
          data-testid="queue-holding-dock-chart-btn"
          title="在主窗口打开历史价差曲线"
          aria-label={`打开 ${r.title} 历史价差曲线`}
          onClick={(e) => {
            e.stopPropagation();
            onOpenDestination(r.spreadUrl!);
          }}
        >
          {stealthMode ? "↗" : "📈"}
        </button>
      ) : null}
    </div>
  );
});

export interface QueueHoldingDockProps {
  stealthMode: boolean;
  onOpenDestination: (destination: string) => void;
}

/**
 * #T051: Monitor Queue 独立小窗底部常驻可折叠持仓坞（方案 A，纯前端 8s 自适应轮询）。
 * - 零新增 AntD Tooltip，全部说明走原生 title 属性；
 * - document.hidden 自动暂停轮询，切回可见立即补拉；
 * - 拉取失败静默降级，绝不阻断上方机会队列盯盘。
 */
export function QueueHoldingDock({ stealthMode, onOpenDestination }: QueueHoldingDockProps) {
  const [expanded, setExpanded] = useState<boolean>(readOpenStorage);
  const [cards, setCards] = useState<WebAstroCard[]>([]);
  const [loadedOnce, setLoadedOnce] = useState(false);
  const [fetchDegraded, setFetchDegraded] = useState(false);
  const inFlightRef = useRef(false);
  const mountedRef = useRef(true);

  const loadCards = useCallback(async () => {
    if (inFlightRef.current) return;
    inFlightRef.current = true;
    try {
      const resp = await fetchWebAstroCards({ state: "holding" });
      if (!mountedRef.current) return;
      const incoming = Array.isArray(resp.cards) ? resp.cards : [];
      setCards((prev) => structuralShareHoldingCards(prev, incoming));
      setLoadedOnce(true);
      setFetchDegraded(false);
    } catch {
      if (!mountedRef.current) return;
      setFetchDegraded(true);
    } finally {
      inFlightRef.current = false;
    }
  }, []);

  useEffect(() => {
    mountedRef.current = true;
    void loadCards();
    const stop = startAdaptivePoll(
      () => {
        void loadCards();
      },
      {
        activeMs: HOLDING_DOCK_POLL_ACTIVE_MS,
        blurredMs: HOLDING_DOCK_POLL_BLURRED_MS,
        refreshOnVisible: true,
      }
    );
    return () => {
      mountedRef.current = false;
      stop();
    };
  }, [loadCards]);

  const rows = useMemo<HoldingRowMeta[]>(() => {
    return cards
      .filter((c) => c.holding === true)
      .map(getOrBuildHoldingRowMeta)
      .sort((a, b) => {
        if (a.severityRank !== b.severityRank) return a.severityRank - b.severityRank;
        return (b.card.notional_usdt || 0) - (a.card.notional_usdt || 0);
      });
  }, [cards]);

  const summary = useMemo(() => {
    let totalUsdt = 0;
    let criticalCount = 0;
    let nearCloseCount = 0;
    let warnCount = 0;
    for (const r of rows) {
      if (Number.isFinite(r.card.notional_usdt) && r.card.notional_usdt > 0) {
        totalUsdt += r.card.notional_usdt;
      }
      if (r.hasCriticalRisk) {
        criticalCount += 1;
      } else if (r.liqTone === "warn" || r.guardianTone === "warn") {
        warnCount += 1;
      }
      if (r.isNearClose || r.isCloseReached) {
        nearCloseCount += 1;
      }
    }
    return { totalUsdt, criticalCount, nearCloseCount, warnCount };
  }, [rows]);

  const toggleExpanded = () => {
    setExpanded((prev) => {
      const next = !prev;
      writeOpenStorage(next);
      return next;
    });
  };

  const hasHoldings = rows.length > 0;

  if (!hasHoldings) {
    return (
      <section
        className={`qhd-dock is-empty${stealthMode ? " is-stealth" : ""}`}
        data-testid="queue-holding-dock"
        data-empty="true"
        aria-label="持仓坞"
      >
        <div
          className="qhd-empty-bar"
          title={fetchDegraded ? "持仓数据刷新失败，将在后台自动重试" : "当前无 Astro 持仓（每 8s 后台静默同步）"}
        >
          <span className="qhd-title-text">
            {stealthMode ? "Positions (0)" : "💼 当前无持仓"}
          </span>
          {fetchDegraded ? (
            <span className="qhd-degraded-note">{loadedOnce ? "暂滞" : "离线"}</span>
          ) : null}
        </div>
      </section>
    );
  }

  return (
    <section
      className={`qhd-dock${expanded ? " is-expanded" : " is-collapsed"}${stealthMode ? " is-stealth" : ""}`}
      data-testid="queue-holding-dock"
      data-empty="false"
      data-expanded={expanded ? "true" : "false"}
      aria-label="持仓坞"
    >
      <button
        type="button"
        className="qhd-toggle"
        data-testid="queue-holding-dock-toggle"
        aria-expanded={expanded}
        onClick={toggleExpanded}
        title="点击展开或收起持仓列表（每 8s 刷新，最小化自动暂停）"
      >
        <span className="qhd-toggle-left">
          <span className="qhd-title-text">
            {stealthMode ? `Pos (${rows.length})` : `💼 持仓 (${rows.length})`}
          </span>
          <span className="qhd-summary-meta">
            <span>总 {formatCompactNotional(summary.totalUsdt)}</span>
            {summary.criticalCount > 0 ? (
              <span className="qhd-summary-alert is-danger">
                · {summary.criticalCount} 告警
              </span>
            ) : null}
            {summary.criticalCount === 0 && summary.warnCount > 0 ? (
              <span className="qhd-summary-alert is-warn">
                · {summary.warnCount} 警戒
              </span>
            ) : null}
            {summary.nearCloseCount > 0 ? (
              <span className="qhd-summary-alert is-warn">
                · {summary.nearCloseCount} 近清仓
              </span>
            ) : null}
            {fetchDegraded ? <span className="qhd-degraded-note">· 暂滞</span> : null}
          </span>
        </span>
        <span className="qhd-toggle-action">{expanded ? "收起 ▾" : "展开 ▴"}</span>
      </button>

      {expanded ? (
        <div className="qhd-list" data-testid="queue-holding-dock-list">
          {rows.map((r) => (
            <QueueHoldingRow
              key={r.key}
              row={r}
              stealthMode={stealthMode}
              onOpenDestination={onOpenDestination}
            />
          ))}
        </div>
      ) : null}
    </section>
  );
}
