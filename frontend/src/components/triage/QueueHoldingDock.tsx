import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { fetchWebAstroCards, type WebAstroCard } from "../../api/astroCards";
import {
  buildPairMonitorUrlForCard,
  buildTriageUrlForCard,
  formatCardDisplayTitle,
  formatStepTiersTooltip,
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
  if (Math.abs(val) < 0.0005) return "0.00%/h";
  const sign = val > 0 ? "+" : "";
  return `${sign}${val.toFixed(2)}%/h`;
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
  liveSpread: number | null;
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
  const liveSpread =
    typeof card.close_spread_now === "number" && Number.isFinite(card.close_spread_now)
      ? card.close_spread_now
      : typeof card.open_spread_now === "number" && Number.isFinite(card.open_spread_now)
        ? card.open_spread_now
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
    typeof card.close_spread_now === "number" &&
    Number.isFinite(card.close_spread_now)
  ) {
    distanceToClose = card.close_spread_now - closeCond;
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

  const hasStepClose = Boolean(card.has_step_close);
  const stepCloseTip = hasStepClose ? formatStepTiersTooltip("梯度清仓档位", card.step_close_tiers) : "";
  const tipParts = [
    `${card.name} (${card.type}) · ${routeText}`,
    `仓位 ${notionalText}`,
  ];
  if (g?.primary_reason) tipParts.push(`保镖：${g.primary_reason}`);
  if (card.risk?.liq_note) tipParts.push(`强平：${card.risk.liq_note}`);
  if (card.risk?.spot_exit_limit_brief) tipParts.push(`限价：${card.risk.spot_exit_limit_brief}`);
  if (stepCloseTip) tipParts.push(stepCloseTip);
  tipParts.push("点击在主窗口打开 Astro 卡片详情");

  return {
    card,
    key: card.id || `${card.name}|${card.venue_a}|${card.venue_b}|${card.type}`,
    title,
    routeText,
    notionalText,
    liveSpread,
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
      const resp = await fetchWebAstroCards();
      if (!mountedRef.current) return;
      setCards(Array.isArray(resp.cards) ? resp.cards : []);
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
      .map(buildHoldingRowMeta)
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
          {rows.map((r) => {
            const distText =
              r.distanceToClose === null
                ? null
                : r.isCloseReached
                  ? "已达清"
                  : r.isNearClose
                    ? `差 ${r.distanceToClose.toFixed(2)}%`
                    : `离清 +${r.distanceToClose.toFixed(2)}%`;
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
            const rowCls = [
              "qhd-row",
              r.hasCriticalRisk ? "is-danger" : r.hasWarnRisk ? "is-warn" : "",
              stealthMode ? "is-stealth" : "",
            ].filter(Boolean).join(" ");

            return (
              <div key={r.key} className={rowCls} data-testid="queue-holding-dock-row">
                <button
                  type="button"
                  className="qhd-row-main"
                  title={r.tip}
                  onClick={() => onOpenDestination(r.cardUrl)}
                >
                  <div className="qhd-line qhd-line-top">
                    <div className="qhd-line-left">
                      <span className="qhd-sym">{r.title}</span>
                      <span className="qhd-route">{r.routeText}</span>
                      <span className="qhd-badge is-size">{r.notionalText}</span>
                      {r.card.leg_imbalance ? (
                        <span className="qhd-badge is-danger">失衡</span>
                      ) : null}
                      {r.liqLabel ? (
                        <span className={`qhd-badge is-${r.liqTone}`}>{r.liqLabel}</span>
                      ) : null}
                      {r.guardianLabel ? (
                        <span className={`qhd-badge is-${r.guardianTone}`}>{r.guardianLabel}</span>
                      ) : null}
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
                    >
                      {formatSignedPct(r.liveSpread, 2)}
                    </span>
                  </div>

                  <div className="qhd-line qhd-line-bot">
                    <div className="qhd-line-left">
                      <span className="qhd-meta-item" title={r.stepCloseTip || undefined}>
                        {closeText}
                        {r.hasStepClose && r.closeCond !== null ? <span className="qhd-step-tag">[梯]</span> : null}
                      </span>
                      <span className={`qhd-meta-item qhd-funding ${fundingCls}`}>
                        净 {formatNetHourly(netFunding)}
                      </span>
                    </div>
                    <span
                      className={`qhd-dist${
                        r.isCloseReached || r.isNearClose ? " is-warn" : ""
                      }`}
                    >
                      {distText ?? "--"}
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
          })}
        </div>
      ) : null}
    </section>
  );
}
