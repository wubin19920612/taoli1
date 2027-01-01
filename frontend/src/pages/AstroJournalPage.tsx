import {
  CheckCircleOutlined,
  ExclamationCircleOutlined,
  HistoryOutlined,
  InfoCircleOutlined,
  LineChartOutlined,
  ReloadOutlined,
  SearchOutlined,
  SyncOutlined,
} from "@ant-design/icons";
import {
  Alert,
  Button,
  Empty,
  Input,
  Pagination,
  Segmented,
  Select,
  Space,
  Spin,
  Tag,
  Timeline,
  Typography,
} from "antd";
import { Fragment, useCallback, useEffect, useMemo, useRef, useState } from "react";

import {
  backfillWebAstroTradeJournalCrossEx,
  fetchWebAstroTradeJournal,
  fetchWebAstroTradeJournalAnalytics,
  reconcileWebAstroTradeJournal,
  type AstroJournalAnalyticsBreakdownItem,
  type AstroJournalAnalyticsDailyPoint,
  type AstroJournalSourceFilter,
  type AstroTradeFillEventItem,
  type AstroTradeJournalAnalyticsResponse,
  type AstroTradeJournalResponse,
  type AstroTradeLegBreakdown,
  type AstroTradeRoundItem,
} from "../api/astroCards";
import "./AstroJournalPage.css";

type RangeOption = "7" | "30" | "90" | "ALL";
type ChartMode = "equity" | "daily";
type DimMode = "strategy" | "route" | "symbol" | "duration";
type TableTab = "ALL" | "CLOSED" | "OPEN" | "BACKFILL";

const PAGE_SIZE = 30;

const STRATEGY_META: Record<string, { label: string; color: string }> = {
  FUNDING_CARRY: { label: "资费套利", color: "var(--aj-chart-2)" },
  SPREAD_REVERSION: { label: "价差脉冲", color: "var(--aj-chart-1)" },
  EVENT_DRIVEN: { label: "事件驱动", color: "var(--aj-chart-3)" },
  BASIS_FUNDING_CONFLUENCE: { label: "双正共振", color: "var(--aj-chart-4)" },
  INTERVAL_ACCEL_ARB: { label: "周期加速", color: "var(--aj-chart-5)" },
  INTERVAL_REVERT_ARB: { label: "周期恢复", color: "var(--aj-chart-6)" },
  MANUAL: { label: "手工单", color: "var(--aj-chart-4)" },
  CROSSEX_BACKFILL: { label: "CrossEx 回溯", color: "var(--aj-chart-5)" },
};

const EXCHANGE_META: Record<string, { label: string; color: string }> = {
  binance: { label: "BN", color: "var(--aj-warning)" },
  bn: { label: "BN", color: "var(--aj-warning)" },
  okx: { label: "OKX", color: "var(--aj-chart-1)" },
  bybit: { label: "Bybit", color: "var(--aj-chart-5)" },
  gate: { label: "Gate", color: "var(--aj-chart-4)" },
  hyperliquid: { label: "HL", color: "var(--aj-chart-2)" },
  hl: { label: "HL", color: "var(--aj-chart-2)" },
  lighter: { label: "Lighter", color: "var(--aj-chart-3)" },
  aster: { label: "Aster", color: "var(--aj-chart-6)" },
  bitget: { label: "Bitget", color: "var(--aj-chart-3)" },
};

const EVENT_LABEL: Record<string, { label: string; color: string }> = {
  OPEN: { label: "开仓", color: "blue" },
  ADD: { label: "加仓", color: "cyan" },
  REDUCE: { label: "减仓", color: "orange" },
  CLOSE: { label: "平仓", color: "green" },
  REBALANCE: { label: "再平衡", color: "purple" },
  RECOVERED_OPEN: { label: "恢复登记", color: "default" },
  CLOSE_DISAPPEARED: { label: "删卡归档", color: "volcano" },
};

function normalizeVenueBadge(rawEx: string): { label: string; color: string; isGc: boolean } {
  const lower = (rawEx || "").trim().toLowerCase();
  const isGc = lower.startsWith("gc-");
  const base = lower.replace(/^gc-/, "");
  const meta = EXCHANGE_META[base];
  if (meta) return { ...meta, isGc };
  return { label: base ? base.toUpperCase() : "—", color: "var(--aj-chart-1)", isGc };
}

function fmtSigned(val: number | null | undefined, digits = 2, suffix = " U"): string {
  if (typeof val !== "number" || !Number.isFinite(val)) return "—";
  const sign = val > 0 ? "+" : val < 0 ? "-" : "";
  return `${sign}${Math.abs(val).toFixed(digits)}${suffix}`;
}

function fmtFeeCost(val: number | null | undefined, digits = 2, suffix = ""): string {
  if (typeof val !== "number" || !Number.isFinite(val)) return "—";
  // actual_fee_usdt 正数为支出（显示 -x），负数为 Maker 返佣（显示 +x）
  if (val < -1e-9) return `+${Math.abs(val).toFixed(digits)}${suffix}`;
  return `-${Math.abs(val).toFixed(digits)}${suffix}`;
}

function fmtPrice(val: number | null | undefined): string {
  if (typeof val !== "number" || !Number.isFinite(val)) return "—";
  if (Math.abs(val) >= 100) return val.toFixed(2);
  if (Math.abs(val) >= 1) return val.toFixed(4);
  return Number(val.toFixed(6)).toString();
}

function fmtQty(val: number | null | undefined): string {
  if (typeof val !== "number" || !Number.isFinite(val)) return "—";
  return Number(val.toFixed(6)).toString();
}

function fmtShortTime(ms: number | null | undefined): string {
  if (typeof ms !== "number" || !Number.isFinite(ms) || ms <= 0) return "—";
  const d = new Date(ms);
  const mm = String(d.getMonth() + 1).padStart(2, "0");
  const dd = String(d.getDate()).padStart(2, "0");
  const hh = String(d.getHours()).padStart(2, "0");
  const mi = String(d.getMinutes()).padStart(2, "0");
  return `${mm}-${dd} ${hh}:${mi}`;
}

function fmtDurationHours(seconds: number | null | undefined, openedAtMs: number, isOpen: boolean): string {
  const sec =
    typeof seconds === "number" && Number.isFinite(seconds) && seconds >= 0
      ? seconds
      : isOpen
        ? Math.max(0, (Date.now() - openedAtMs) / 1000)
        : null;
  if (sec === null) return "—";
  const hours = sec / 3600;
  if (hours < 1) return `${Math.max(1, Math.round(sec / 60))}m`;
  return `${hours.toFixed(1)}h`;
}

function pnlClass(val: number | null | undefined): string {
  if (typeof val !== "number" || !Number.isFinite(val)) return "aj-pnl-flat";
  if (val > 0.005) return "aj-pnl-pos";
  if (val < -0.005) return "aj-pnl-neg";
  return "aj-pnl-flat";
}

function isBackfillRound(r: AstroTradeRoundItem): boolean {
  return (r.close_reason ?? "").toUpperCase() === "CROSSEX_BACKFILL";
}

function resolveStrategyKey(r: AstroTradeRoundItem): string {
  if (isBackfillRound(r)) return "CROSSEX_BACKFILL";
  const raw = (r.open_signal_strategy ?? "").trim().toUpperCase();
  return raw || "MANUAL";
}

function resolveRecBadge(r: AstroTradeRoundItem): { label: string; color: string } {
  if (isBackfillRound(r)) return { label: "回溯真账", color: "var(--aj-chart-1)" };
  const st = (r.reconcile_status ?? "ESTIMATED").toUpperCase();
  if (st === "VERIFIED") return { label: "真账", color: "var(--aj-success)" };
  if (st === "SHARED_LEG") return { label: "共享·VWAP", color: "var(--aj-warning)" };
  if (st === "PARTIAL") return { label: "半真账·已隔离", color: "var(--aj-muted)" };
  return { label: "估算", color: "var(--aj-muted)" };
}

function hasActualPnl(r: AstroTradeRoundItem): boolean {
  const st = (r.reconcile_status ?? "ESTIMATED").toUpperCase();
  return (
    (st === "VERIFIED" || st === "SHARED_LEG" || st === "PARTIAL") &&
    typeof r.actual_net_pnl_usdt === "number" &&
    Number.isFinite(r.actual_net_pnl_usdt)
  );
}

function WinRateRing({ winRatePct }: { winRatePct: number }) {
  const r = 21;
  const cx = 28;
  const cy = 28;
  const circ = 2 * Math.PI * r;
  const clamped = Math.max(0, Math.min(100, winRatePct));
  const filled = (clamped / 100) * circ;
  return (
    <svg width="48" height="48" viewBox="0 0 56 56" aria-label={`胜率 ${Math.round(clamped)}%`}>
      <circle cx={cx} cy={cy} r={r} fill="none" stroke="var(--aj-content)" strokeWidth="5.5" />
      <circle
        cx={cx}
        cy={cy}
        r={r}
        fill="none"
        stroke="var(--aj-chart-1)"
        strokeOpacity="0.85"
        strokeWidth="5.5"
        strokeLinecap="round"
        strokeDasharray={`${filled.toFixed(1)} ${circ.toFixed(1)}`}
        transform={`rotate(-90 ${cx} ${cy})`}
      />
      <text
        x={cx}
        y={cy + 4}
        textAnchor="middle"
        fill="var(--aj-fg)"
        fontSize="12"
        fontWeight="600"
        className="aj-num"
      >
        {Math.round(clamped)}%
      </text>
    </svg>
  );
}

function EquityAndDailySvg({
  series,
  mode,
}: {
  series: AstroJournalAnalyticsDailyPoint[];
  mode: ChartMode;
}) {
  const [hoverIdx, setHoverIdx] = useState<number | null>(null);
  const W = 680;
  const H = 235;
  const padL = 52;
  const padR = 20;
  const padT = 20;
  const padB = 30;
  const plotW = W - padL - padR;
  const plotH = H - padT - padB;

  if (!series.length) {
    return (
      <div className="aj-chart-wrap" style={{ display: "flex", alignItems: "center", justifyContent: "center" }}>
        <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description="当前筛选范围内暂无已平真账走势数据" />
      </div>
    );
  }

  const vals =
    mode === "equity"
      ? [0, ...series.map((d) => d.cumulative_net_pnl_usdt), ...series.map((d) => d.net_pnl_usdt)]
      : [0, ...series.flatMap((d) => [d.trade_pnl_usdt, d.funding_usdt, -d.fee_usdt, d.net_pnl_usdt])];
  let minV = Math.min(...vals);
  let maxV = Math.max(...vals);
  const span = maxV - minV || 100;
  minV -= span * 0.14;
  maxV += span * 0.16;
  const yOf = (v: number) => padT + ((maxV - v) / (maxV - minV)) * plotH;
  const zeroY = yOf(0);
  const step = plotW / Math.max(series.length, 1);
  const showEvery = Math.max(1, Math.ceil(series.length / 10));
  const pts = series.map((d, i) => ({
    x: padL + step * i + step / 2,
    y: yOf(d.cumulative_net_pnl_usdt),
    d,
  }));
  const pathD = pts.map((p, i) => `${i === 0 ? "M" : "L"}${p.x.toFixed(1)},${p.y.toFixed(1)}`).join(" ");
  const areaD = `${pathD} L${pts[pts.length - 1].x.toFixed(1)},${zeroY.toFixed(1)} L${pts[0].x.toFixed(1)},${zeroY.toFixed(1)} Z`;
  const hovered = hoverIdx !== null ? series[hoverIdx] : null;
  const tooltipLeft =
    hoverIdx !== null
      ? Math.min(68, Math.max(4, ((padL + step * hoverIdx + step / 2) / W) * 100 - 10))
      : 4;

  return (
    <div className="aj-chart-wrap" onMouseLeave={() => setHoverIdx(null)}>
      <svg className="aj-chart-svg" viewBox={`0 0 ${W} ${H}`} role="img" aria-label="收益走势与每日三元拆解图">
        <defs>
          <linearGradient id="ajAreaGrad" x1="0" y1="0" x2="0" y2="1">
            <stop offset="0%" stopColor="var(--aj-chart-1)" stopOpacity="0.2" />
            <stop offset="100%" stopColor="var(--aj-chart-1)" stopOpacity="0.01" />
          </linearGradient>
        </defs>
        {[0, 1, 2, 3, 4].map((i) => {
          const v = minV + ((maxV - minV) * i) / 4;
          const y = yOf(v);
          return (
            <g key={i}>
              <line x1={padL} y1={y} x2={W - padR} y2={y} stroke="var(--aj-border)" strokeDasharray="3,3" strokeWidth="1" />
              <text x={padL - 8} y={y + 4} textAnchor="end" fill="var(--aj-muted)" fontSize="11" className="aj-num">
                {v >= 0 ? "+" : ""}
                {Math.round(v)}
              </text>
            </g>
          );
        })}
        <line x1={padL} y1={zeroY} x2={W - padR} y2={zeroY} stroke="var(--aj-muted)" strokeOpacity="0.45" strokeWidth="1.2" />

        {mode === "equity" ? (
          <>
            {pts.map((p, idx) => {
              const barW = Math.min(26, Math.max(4, step * 0.34));
              const yNet = yOf(p.d.net_pnl_usdt);
              const top = Math.min(zeroY, yNet);
              const h = Math.max(2.5, Math.abs(yNet - zeroY));
              return (
                <rect
                  key={`bar-${p.d.day}`}
                  x={p.x - barW / 2}
                  y={top}
                  width={barW}
                  height={h}
                  rx="2.5"
                  fill={p.d.net_pnl_usdt >= 0 ? "var(--aj-success)" : "var(--aj-error)"}
                  fillOpacity="0.24"
                  onMouseEnter={() => setHoverIdx(idx)}
                  style={{ cursor: "pointer" }}
                />
              );
            })}
            <path d={areaD} fill="url(#ajAreaGrad)" />
            <path d={pathD} fill="none" stroke="var(--aj-chart-1)" strokeWidth="2.3" strokeLinejoin="round" strokeLinecap="round" />
            {pts.map((p, idx) => (
              <g key={`pt-${p.d.day}`} onMouseEnter={() => setHoverIdx(idx)} style={{ cursor: "pointer" }}>
                <circle cx={p.x} cy={p.y} r={hoverIdx === idx ? 5.5 : 4} fill="var(--aj-card)" stroke="var(--aj-chart-1)" strokeWidth="2.2" />
                {series.length <= 12 ? (
                  <text x={p.x} y={p.y - 9} textAnchor="middle" fill="var(--aj-muted)" fontSize="11" className="aj-num">
                    {p.d.cumulative_net_pnl_usdt >= 0 ? "+" : ""}
                    {Math.round(p.d.cumulative_net_pnl_usdt)}
                  </text>
                ) : null}
                {idx % showEvery === 0 || idx === series.length - 1 ? (
                  <text x={p.x} y={H - 8} textAnchor="middle" fill="var(--aj-muted)" fontSize="11" className="aj-num">
                    {p.d.label}
                  </text>
                ) : null}
              </g>
            ))}
          </>
        ) : (
          <>
            {series.map((d, idx) => {
              const cx = padL + step * idx + step / 2;
              const groupW = Math.min(46, Math.max(12, step * 0.66));
              const bw = Math.max(3, groupW / 3 - 2);
              const bars = [
                { k: "trade", v: d.trade_pnl_usdt, color: "var(--aj-success)" },
                { k: "fund", v: d.funding_usdt, color: "var(--aj-chart-3)" },
                { k: "fee", v: -d.fee_usdt, color: "var(--aj-error)" },
              ];
              return (
                <g key={`grp-${d.day}`} onMouseEnter={() => setHoverIdx(idx)} style={{ cursor: "pointer" }}>
                  {bars.map((b, bi) => {
                    const bx = cx - groupW / 2 + bi * (bw + 2);
                    const yv = yOf(b.v);
                    const top = Math.min(zeroY, yv);
                    const h = Math.max(2, Math.abs(yv - zeroY));
                    return (
                      <rect
                        key={b.k}
                        x={bx}
                        y={top}
                        width={bw}
                        height={h}
                        rx="2"
                        fill={b.color}
                        fillOpacity="0.76"
                      />
                    );
                  })}
                  {idx % showEvery === 0 || idx === series.length - 1 ? (
                    <text x={cx} y={H - 8} textAnchor="middle" fill="var(--aj-muted)" fontSize="11" className="aj-num">
                      {d.label}
                    </text>
                  ) : null}
                </g>
              );
            })}
          </>
        )}
      </svg>

      {hovered ? (
        <div className="aj-chart-tooltip aj-num" style={{ left: `${tooltipLeft}%` }}>
          <div style={{ fontWeight: 700, color: "var(--aj-chart-1)", marginBottom: 4 }}>
            {hovered.day} · {hovered.count} 轮
          </div>
          <div style={{ display: "flex", justifyContent: "space-between", gap: 14 }}>
            <span>当日净盈亏</span>
            <strong className={pnlClass(hovered.net_pnl_usdt)}>{fmtSigned(hovered.net_pnl_usdt)}</strong>
          </div>
          <div style={{ display: "flex", justifyContent: "space-between", gap: 14 }}>
            <span>累计净盈亏</span>
            <strong className={pnlClass(hovered.cumulative_net_pnl_usdt)}>
              {fmtSigned(hovered.cumulative_net_pnl_usdt)}
            </strong>
          </div>
          <div style={{ borderTop: "1px solid var(--aj-border)", margin: "6px 0" }} />
          <div style={{ display: "flex", justifyContent: "space-between", gap: 10, fontSize: 11.5 }}>
            <span className="aj-pnl-pos">价 {fmtSigned(hovered.trade_pnl_usdt, 1, "")}</span>
            <span style={{ color: "var(--aj-chart-3)" }}>息 {fmtSigned(hovered.funding_usdt, 1, "")}</span>
            <span className={hovered.fee_usdt < 0 ? "aj-pnl-pos" : "aj-pnl-neg"}>
              费 {fmtFeeCost(hovered.fee_usdt, 1)}
            </span>
          </div>
        </div>
      ) : null}
    </div>
  );
}

function LegReviewCard({
  leg,
  venueRaw,
  symbolFallback,
  openAvgFallback,
  closeAvgFallback,
  isOpen,
  breakdown,
}: {
  leg: "A" | "B";
  venueRaw: string;
  symbolFallback: string | null;
  openAvgFallback: number | null | undefined;
  closeAvgFallback: number | null | undefined;
  isOpen: boolean;
  breakdown?: AstroTradeLegBreakdown;
}) {
  const isLong = leg === "A";
  const badge = normalizeVenueBadge(breakdown?.exchange || venueRaw);
  const openAvg = breakdown?.open_avg ?? openAvgFallback ?? null;
  const closeAvg = breakdown?.close_avg ?? closeAvgFallback ?? null;
  const qty = breakdown?.close_qty ?? breakdown?.open_qty ?? null;
  const verified = breakdown ? breakdown.verified : null;
  return (
    <div className={isLong ? "aj-leg-long aj-num" : "aj-leg-short aj-num"}>
      <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center", gap: 8 }}>
        <strong style={{ color: isLong ? "var(--aj-success)" : "var(--aj-error)" }}>
          {leg} 腿 · {isLong ? "多" : "空"} {badge.label}
        </strong>
        <span style={{ color: "var(--aj-muted)", fontSize: 11.5 }}>
          {qty !== null ? `数量 ${fmtQty(qty)}` : symbolFallback || "—"}
        </span>
      </div>
      <div style={{ fontWeight: 500, fontSize: 12 }}>
        开 {fmtPrice(openAvg)} → 平 {closeAvg !== null ? fmtPrice(closeAvg) : isOpen ? "持仓中" : "—"}
      </div>
      {breakdown && verified ? (
        <div style={{ display: "flex", flexWrap: "wrap", justifyContent: "space-between", gap: 6, fontSize: 12 }}>
          <strong className={pnlClass(breakdown.trade_pnl)}>
            价差 {fmtSigned(breakdown.trade_pnl)}
          </strong>
          <span style={{ color: "var(--aj-muted)", fontSize: 11.5 }}>
            息 {fmtSigned(breakdown.funding, 2, "")} · 费 {fmtFeeCost(breakdown.fee, 2)}
          </span>
        </div>
      ) : (
        <div style={{ fontSize: 12, color: "var(--aj-muted)" }}>
          {verified === false ? "未接入真账（旧态/非 CrossEx 腿）" : "历史旧数据无单腿明细，展示行级均价"}
        </div>
      )}
    </div>
  );
}

export function AstroJournalPage() {
  const [rangeOpt, setRangeOpt] = useState<RangeOption>("30");
  const [tableTab, setTableTab] = useState<TableTab>("ALL");
  const [symbolInput, setSymbolInput] = useState("");
  const [appliedSymbol, setAppliedSymbol] = useState("");
  const [strategyFilter, setStrategyFilter] = useState<string>("ALL");
  const [page, setPage] = useState(1);

  const [chartMode, setChartMode] = useState<ChartMode>("equity");
  const [dimMode, setDimMode] = useState<DimMode>("strategy");

  const [analytics, setAnalytics] = useState<AstroTradeJournalAnalyticsResponse | null>(null);
  const [journal, setJournal] = useState<AstroTradeJournalResponse>({
    total: 0,
    open_count: 0,
    closed_count: 0,
    disappeared_count: 0,
    summary: null,
    items: [],
  });
  const [loading, setLoading] = useState(false);
  const [errorMsg, setErrorMsg] = useState<string | null>(null);
  const [actionBanner, setActionBanner] = useState<{
    type: "success" | "info" | "warning" | "error";
    text: string;
    showAccountsLink?: boolean;
  } | null>(null);

  const [syncing, setSyncing] = useState(false);
  const [backfilling, setBackfilling] = useState(false);
  const [reconcilingRoundId, setReconcilingRoundId] = useState<string | null>(null);

  const [expandedId, setExpandedId] = useState<string | null>(null);
  const [eventsByRound, setEventsByRound] = useState<Record<string, AstroTradeFillEventItem[]>>({});
  const [eventsLoadingRound, setEventsLoadingRound] = useState<Record<string, boolean>>({});
  const [eventsErrorRound, setEventsErrorRound] = useState<Record<string, string>>({});

  const reqSeqRef = useRef(0);

  const effectiveDays = rangeOpt === "ALL" ? undefined : Number(rangeOpt);
  const effectiveSource: AstroJournalSourceFilter =
    tableTab === "BACKFILL" ? "BACKFILL" : "ALL";
  const effectiveStatus =
    tableTab === "CLOSED" ? "CLOSED" : tableTab === "OPEN" ? "OPEN" : "ALL";
  const effectiveStrategy = strategyFilter === "ALL" ? undefined : strategyFilter;

  const goAccountConnections = useCallback(() => {
    window.history.pushState({}, "", "/?page=account-connections");
    window.dispatchEvent(new Event("taoli1:navigate"));
  }, []);

  const loadAll = useCallback(async () => {
    const seq = ++reqSeqRef.current;
    setLoading(true);
    setErrorMsg(null);
    try {
      const [analyticsRes, journalRes] = await Promise.all([
        fetchWebAstroTradeJournalAnalytics({
          days: effectiveDays,
          source: effectiveSource,
          symbol: appliedSymbol || undefined,
          strategy: effectiveStrategy,
        }),
        fetchWebAstroTradeJournal({
          status: effectiveStatus,
          days: effectiveDays,
          source: effectiveSource,
          symbol: appliedSymbol || undefined,
          strategy: effectiveStrategy,
          limit: PAGE_SIZE,
          offset: (Math.max(1, page) - 1) * PAGE_SIZE,
          include_events: false,
        }),
      ]);
      if (seq !== reqSeqRef.current) return;
      setAnalytics(analyticsRes);
      setJournal(journalRes);
    } catch (err: unknown) {
      if (seq !== reqSeqRef.current) return;
      setErrorMsg(err instanceof Error ? err.message : "加载实盘账本数据失败");
    } finally {
      if (seq === reqSeqRef.current) {
        setLoading(false);
      }
    }
  }, [appliedSymbol, effectiveDays, effectiveSource, effectiveStatus, effectiveStrategy, page]);

  useEffect(() => {
    void loadAll();
  }, [loadAll]);

  const handleBatchReconcile = useCallback(
    async (mode: "unreconciled" | "all") => {
      setSyncing(true);
      setActionBanner(null);
      try {
        const res = await reconcileWebAstroTradeJournal({
          mode,
          force: mode === "all",
        });
        if (!res.key_configured) {
          setActionBanner({
            type: "warning",
            text: res.message || "未配置 Gate CrossEx 纯只读 API Key，仅完成估算态修复。",
            showAccountsLink: res.status === "unconfigured",
          });
        } else if (!res.ok) {
          setActionBanner({ type: "error", text: res.message || "同步交易所真账失败" });
        } else {
          setActionBanner({
            type: "success",
            text: `${res.message}${res.account_label ? `（${res.account_label}）` : ""}`,
          });
        }
        await loadAll();
      } catch (err: unknown) {
        setActionBanner({
          type: "error",
          text: err instanceof Error ? err.message : "同步交易所真账失败",
        });
      } finally {
        setSyncing(false);
      }
    },
    [loadAll]
  );

  const handleBackfillCrossEx = useCallback(async () => {
    setBackfilling(true);
    setActionBanner(null);
    try {
      const res = await backfillWebAstroTradeJournalCrossEx({ days: 90 });
      if (!res.key_configured) {
        setActionBanner({
          type: "warning",
          text: res.message || "未配置 Gate CrossEx 纯只读 API Key，无法执行 90 天历史回溯。",
          showAccountsLink: res.status === "unconfigured",
        });
      } else if (!res.ok) {
        setActionBanner({ type: "error", text: res.message || "CrossEx 历史回溯失败" });
      } else {
        setActionBanner({
          type: "success",
          text: `${res.message}${res.unmatched_count > 0 ? ` · 未配对单腿 ${res.unmatched_count}` : ""}`,
        });
        if (rangeOpt === "7" || rangeOpt === "30") {
          setRangeOpt("90");
          setPage(1);
        } else {
          await loadAll();
        }
      }
    } catch (err: unknown) {
      setActionBanner({
        type: "error",
        text: err instanceof Error ? err.message : "触发 CrossEx 历史回溯失败",
      });
    } finally {
      setBackfilling(false);
    }
  }, [loadAll, rangeOpt]);

  const handleSingleReconcile = useCallback(
    async (roundId: string) => {
      setReconcilingRoundId(roundId);
      setActionBanner(null);
      try {
        const res = await reconcileWebAstroTradeJournal({ round_id: roundId, force: true });
        if (!res.key_configured) {
          setActionBanner({
            type: "warning",
            text: res.message || "未配置 Gate CrossEx 纯只读 API Key",
            showAccountsLink: res.status === "unconfigured",
          });
        } else if (!res.ok) {
          setActionBanner({ type: "error", text: res.message || "单轮重算失败" });
        } else {
          setActionBanner({ type: "success", text: `单轮重算完成：${res.message}` });
        }
        await loadAll();
      } catch (err: unknown) {
        setActionBanner({
          type: "error",
          text: err instanceof Error ? err.message : "单轮重算失败",
        });
      } finally {
        setReconcilingRoundId(null);
      }
    },
    [loadAll]
  );

  const loadRoundEvents = useCallback(async (roundId: string) => {
    setEventsLoadingRound((prev) => ({ ...prev, [roundId]: true }));
    setEventsErrorRound((prev) => {
      if (!(roundId in prev)) return prev;
      const next = { ...prev };
      delete next[roundId];
      return next;
    });
    try {
      const res = await fetchWebAstroTradeJournal({
        round_id: roundId,
        limit: 1,
        offset: 0,
        include_events: true,
      });
      const matched = res.items.find((it) => it.round_id === roundId) ?? res.items[0];
      setEventsByRound((prev) => ({ ...prev, [roundId]: matched?.events ?? [] }));
    } catch (err: unknown) {
      setEventsErrorRound((prev) => ({
        ...prev,
        [roundId]: err instanceof Error ? err.message : "加载成交时间轴失败",
      }));
    } finally {
      setEventsLoadingRound((prev) => ({ ...prev, [roundId]: false }));
    }
  }, []);

  const toggleExpandRow = (record: AstroTradeRoundItem) => {
    const rid = record.round_id;
    const next = expandedId === rid ? null : rid;
    setExpandedId(next);
    if (next && !isBackfillRound(record) && !(rid in eventsByRound) && !eventsLoadingRound[rid]) {
      void loadRoundEvents(rid);
    }
  };

  const kpi = analytics?.kpi;
  const counts = analytics?.counts;
  const dailySeries = analytics?.daily_series ?? [];
  const diagnostics = analytics?.diagnostics ?? [];

  const dimItems: AstroJournalAnalyticsBreakdownItem[] = useMemo(() => {
    if (!analytics) return [];
    if (dimMode === "strategy") return analytics.breakdowns.by_strategy;
    if (dimMode === "route") return analytics.breakdowns.by_route;
    if (dimMode === "symbol") return analytics.breakdowns.by_symbol;
    return analytics.breakdowns.by_duration;
  }, [analytics, dimMode]);

  const dimMaxAbs = useMemo(
    () => Math.max(...dimItems.map((it) => Math.abs(it.net_pnl_usdt)), 1),
    [dimItems]
  );

  const dimTop = useMemo(
    () => (dimItems.length ? [...dimItems].sort((a, b) => b.net_pnl_usdt - a.net_pnl_usdt)[0] : null),
    [dimItems]
  );
  const dimBottom = useMemo(
    () => (dimItems.length ? [...dimItems].sort((a, b) => a.net_pnl_usdt - b.net_pnl_usdt)[0] : null),
    [dimItems]
  );

  const mixBarWidths = useMemo(() => {
    const t = Math.abs(kpi?.trade_pnl_usdt ?? 0);
    const f = Math.abs(kpi?.funding_usdt ?? 0);
    const fee = Math.abs(kpi?.fee_usdt ?? 0);
    const total = t + f + fee || 1;
    return {
      trade: (t / total) * 100,
      fund: (f / total) * 100,
      fee: (fee / total) * 100,
    };
  }, [kpi]);

  const finalCum = dailySeries.length
    ? dailySeries[dailySeries.length - 1].cumulative_net_pnl_usdt
    : 0;

  return (
    <div className="aj-page">
      {/* 顶栏 */}
      <header className="aj-hero">
        <div className="aj-hero-left">
          <div className="aj-hero-icon" aria-hidden="true">
            <LineChartOutlined style={{ fontSize: 18 }} />
          </div>
          <div style={{ minWidth: 0 }}>
            <div className="aj-hero-title-row">
              <h1 className="aj-hero-title">实盘账本 &amp; 套利复盘</h1>
              <span className="aj-pill-subtle">
                <span className="aj-dot" style={{ background: "var(--aj-success)" }} />
                宽屏分析台
              </span>
              {counts ? (
                <span className="aj-num" style={{ fontSize: 12, color: "var(--aj-muted)" }}>
                  共 {counts.total} 轮（已平真账 {counts.closed_clean_count} · 在途 {counts.open_count}
                  {counts.backfill_count > 0 ? ` · 回溯 ${counts.backfill_count}` : ""}）
                </span>
              ) : null}
            </div>
            <p className="aj-hero-sub">
              单腿本金口径 · 共享腿移动均价隔离合仓 rpnl · 支持 Gate CrossEx 与直连 Bitget 双源真账对账及 90 天回溯（东八区 UTC+8 分日）
            </p>
          </div>
        </div>

        <div className="aj-hero-actions">
          <Segmented
            size="small"
            aria-label="时间范围"
            value={rangeOpt}
            onChange={(val) => {
              setRangeOpt(val as RangeOption);
              setPage(1);
            }}
            options={[
              { label: "近 7 天", value: "7" },
              { label: "近 30 天", value: "30" },
              { label: "90 天", value: "90" },
              { label: "全部", value: "ALL" },
            ]}
          />
          <Button
            size="small"
            icon={<HistoryOutlined />}
            loading={backfilling}
            onClick={() => void handleBackfillCrossEx()}
          >
            回溯 CrossEx 历史
          </Button>
          <Button
            size="small"
            type="primary"
            icon={<SyncOutlined spin={syncing} />}
            loading={syncing}
            onClick={() => void handleBatchReconcile("unreconciled")}
          >
            同步真账
          </Button>
          <Button
            size="small"
            loading={syncing}
            onClick={() => void handleBatchReconcile("all")}
          >
            全量重算
          </Button>
          <Button
            size="small"
            icon={<ReloadOutlined />}
            loading={loading}
            onClick={() => void loadAll()}
          >
            刷新
          </Button>
        </div>
      </header>

      {journal.summary && !journal.summary.key_configured ? (
        <Alert
          type="info"
          showIcon
          message="未配置 Gate CrossEx 纯只读 API Key，当前仅显示本地估算记录（无法同步真账或回溯 90 天历史）"
          action={
            <Button size="small" onClick={goAccountConnections}>
              去「账户连接」配置
            </Button>
          }
        />
      ) : null}

      {actionBanner ? (
        <Alert
          type={actionBanner.type}
          showIcon
          closable
          onClose={() => setActionBanner(null)}
          message={actionBanner.text}
          action={
            actionBanner.showAccountsLink ? (
              <Button size="small" onClick={goAccountConnections}>
                去「账户连接」
              </Button>
            ) : undefined
          }
        />
      ) : null}

      {errorMsg ? <Alert type="error" showIcon message={errorMsg} /> : null}

      {/* 一、4 张清爽克制 KPI 卡片 */}
      <section className="aj-kpi-grid" aria-label="核心收益 KPI">
        {/* KPI 1: 已平真实净盈亏 */}
        <div className="aj-kpi-card" style={{ ["--accent-c" as string]: "var(--aj-success)" }}>
          <div className="aj-kpi-head">
            <div className="aj-kpi-label-wrap">
              <span className="aj-kpi-icon">¥</span>
              <span>已平真实净盈亏</span>
            </div>
            <span className="aj-pill-subtle aj-num">{counts?.closed_clean_count ?? 0} 轮完整真账</span>
          </div>
          <div>
            <div className={`aj-kpi-value aj-num ${pnlClass(kpi?.net_pnl_usdt)}`}>
              {fmtSigned(kpi?.net_pnl_usdt ?? 0)}
            </div>
            <div className="aj-kpi-sub-row aj-num">
              <span>
                价差 <b className={pnlClass(kpi?.trade_pnl_usdt)}>{fmtSigned(kpi?.trade_pnl_usdt ?? 0, 1, "")}</b>
              </span>
              <span>
                资费 <b className={pnlClass(kpi?.funding_usdt)}>{fmtSigned(kpi?.funding_usdt ?? 0, 1, "")}</b>
              </span>
              <span>
                手续费 <b>{fmtFeeCost(kpi?.fee_usdt ?? 0, 1)}</b>
              </span>
            </div>
          </div>
          <div style={{ display: "flex", flexDirection: "column", gap: 4 }}>
            <div className="aj-bar-track">
              <div style={{ width: `${mixBarWidths.trade}%`, background: "var(--aj-success)", opacity: 0.78 }} />
              <div style={{ width: `${mixBarWidths.fund}%`, background: "var(--aj-chart-3)", opacity: 0.78 }} />
              <div style={{ width: `${mixBarWidths.fee}%`, background: "var(--aj-error)", opacity: 0.65 }} />
            </div>
            <div style={{ display: "flex", justifyContent: "space-between", fontSize: 11.5, color: "var(--aj-muted)" }}>
              <span>价差 / 资费 / 手续费</span>
              <span className="aj-num">
                在途 {counts?.open_count ?? 0} 轮 ({fmtSigned(kpi?.open_settled_net_pnl_usdt ?? 0, 1)})
              </span>
            </div>
          </div>
        </div>

        {/* KPI 2: 胜率 & 盈亏比 */}
        <div className="aj-kpi-card" style={{ ["--accent-c" as string]: "var(--aj-chart-1)" }}>
          <div className="aj-kpi-head">
            <div className="aj-kpi-label-wrap">
              <span className="aj-kpi-icon">◎</span>
              <span>胜率 &amp; 盈亏比</span>
            </div>
            <span className="aj-pill-subtle aj-num">
              均 ROI {kpi?.avg_roi_pct !== null && kpi?.avg_roi_pct !== undefined ? fmtSigned(kpi.avg_roi_pct, 2, "%") : "—"}
            </span>
          </div>
          <div style={{ display: "flex", alignItems: "center", justifyContent: "space-between", gap: 10 }}>
            <div>
              <div className="aj-kpi-value aj-num">{(kpi?.win_rate_pct ?? 0).toFixed(1)}%</div>
              <div className="aj-kpi-sub-row aj-num" style={{ marginTop: 4 }}>
                盈亏比{" "}
                <b>
                  {kpi?.profit_factor_infinite
                    ? "∞"
                    : kpi?.profit_factor !== null && kpi?.profit_factor !== undefined
                      ? kpi.profit_factor.toFixed(2)
                      : "—"}
                </b>{" "}
                ({kpi?.win_count ?? 0}胜/{kpi?.loss_count ?? 0}负)
              </div>
            </div>
            <WinRateRing winRatePct={kpi?.win_rate_pct ?? 0} />
          </div>
          <div className="aj-kpi-foot-grid aj-num">
            <div>
              <div className="aj-kpi-foot-label">最大单笔盈</div>
              <div className="aj-kpi-foot-val aj-pnl-pos">
                {kpi?.best_trade
                  ? `${fmtSigned(kpi.best_trade.net_pnl_usdt, 1)} (${kpi.best_trade.card_name})`
                  : "—"}
              </div>
            </div>
            <div>
              <div className="aj-kpi-foot-label">最大单笔亏</div>
              <div className="aj-kpi-foot-val aj-pnl-neg">
                {kpi?.worst_trade
                  ? `${fmtSigned(kpi.worst_trade.net_pnl_usdt, 1)} (${kpi.worst_trade.card_name})`
                  : "—"}
              </div>
            </div>
          </div>
        </div>

        {/* KPI 3: 手续费侵蚀 & 资费 */}
        <div className="aj-kpi-card" style={{ ["--accent-c" as string]: "var(--aj-warning)" }}>
          <div className="aj-kpi-head">
            <div className="aj-kpi-label-wrap">
              <span className="aj-kpi-icon">⚡</span>
              <span>手续费侵蚀 &amp; 资费</span>
            </div>
            <span className="aj-pill-subtle aj-num">
              {kpi?.fee_bps_on_notional !== null && kpi?.fee_bps_on_notional !== undefined
                ? `${kpi.fee_bps_on_notional.toFixed(1)} bps`
                : "—"}
            </span>
          </div>
          <div>
            <div style={{ display: "flex", alignItems: "baseline", gap: 8 }}>
              <div className="aj-kpi-value aj-num">
                {kpi?.fee_drag_pct !== null && kpi?.fee_drag_pct !== undefined
                  ? `${kpi.fee_drag_pct.toFixed(1)}%`
                  : "—"}
              </div>
              <span style={{ fontSize: 12, color: "var(--aj-muted)" }}>占正向毛利</span>
            </div>
            <div className="aj-bar-track" style={{ marginTop: 8 }}>
              <div
                style={{
                  width: `${Math.min(100, Math.max(0, kpi?.fee_drag_pct ?? 0))}%`,
                  background: "var(--aj-warning)",
                  opacity: 0.82,
                }}
              />
            </div>
          </div>
          <div className="aj-kpi-foot-grid aj-num">
            <div>
              <div className="aj-kpi-foot-label">累计手续费</div>
              <div className="aj-kpi-foot-val">{fmtFeeCost(kpi?.fee_usdt ?? 0, 2, " U")}</div>
            </div>
            <div>
              <div className="aj-kpi-foot-label">累计资费净额</div>
              <div className={`aj-kpi-foot-val ${pnlClass(kpi?.funding_usdt)}`}>
                {fmtSigned(kpi?.funding_usdt ?? 0)}
              </div>
            </div>
          </div>
        </div>

        {/* KPI 4: 资金周转效率（中位时长 + 每小时净产出 + 场均单腿仓位 + 每万U净收益bps） */}
        <div className="aj-kpi-card" style={{ ["--accent-c" as string]: "var(--aj-chart-3)" }}>
          <div className="aj-kpi-head">
            <div className="aj-kpi-label-wrap">
              <span className="aj-kpi-icon">◷</span>
              <span>资金周转效率</span>
            </div>
            <span className="aj-pill-subtle aj-num">
              中位 {kpi?.median_duration_h !== null && kpi?.median_duration_h !== undefined ? `${kpi.median_duration_h.toFixed(1)}h` : "—"}
            </span>
          </div>
          <div>
            <div className={`aj-kpi-value aj-num ${pnlClass(kpi?.net_pnl_per_hour_usdt)}`}>
              {kpi?.net_pnl_per_hour_usdt !== null && kpi?.net_pnl_per_hour_usdt !== undefined
                ? `${fmtSigned(kpi.net_pnl_per_hour_usdt, 2, " U/h")}`
                : "—"}
            </div>
            <div style={{ fontSize: 12, color: "var(--aj-muted)", marginTop: 4 }}>
              按单腿名义本金与实际持仓时长核算
            </div>
          </div>
          <div className="aj-kpi-foot-grid aj-num">
            <div>
              <div className="aj-kpi-foot-label">场均单腿仓位</div>
              <div className="aj-kpi-foot-val">
                {kpi?.avg_single_leg_notional_usdt !== null && kpi?.avg_single_leg_notional_usdt !== undefined
                  ? `${Math.round(kpi.avg_single_leg_notional_usdt).toLocaleString("en-US")} U`
                  : "—"}
              </div>
            </div>
            <div>
              <div className="aj-kpi-foot-label">每万U单腿净收益</div>
              <div className={`aj-kpi-foot-val ${pnlClass(kpi?.net_yield_bps_per_leg_notional)}`}>
                {kpi?.net_yield_bps_per_leg_notional !== null && kpi?.net_yield_bps_per_leg_notional !== undefined
                  ? `${fmtSigned(kpi.net_yield_bps_per_leg_notional, 1, " bps")}`
                  : "—"}
              </div>
            </div>
          </div>
        </div>
      </section>

      {/* 二、双图核心可视化区 */}
      <section className="aj-charts-grid">
        <div className="aj-panel">
          <div className="aj-panel-head">
            <div>
              <h2 className="aj-panel-title">收益走势与三元归因</h2>
              <p className="aj-panel-sub">按东八区平仓结算日聚合 · 悬停查看当日价差、资金费与手续费</p>
            </div>
            <Segmented
              size="small"
              aria-label="图表模式"
              value={chartMode}
              onChange={(val) => setChartMode(val as ChartMode)}
              options={[
                { label: "累计净盈亏", value: "equity" },
                { label: "每日三元拆解", value: "daily" },
              ]}
            />
          </div>

          <Spin spinning={loading && !analytics}>
            <EquityAndDailySvg series={dailySeries} mode={chartMode} />
          </Spin>

          <div className="aj-chart-legend">
            <div className="aj-legend-items">
              <span className="aj-legend-item">
                <span className="aj-dot" style={{ background: "var(--aj-chart-1)" }} />
                累计曲线
              </span>
              <span className="aj-legend-item">
                <span className="aj-dot" style={{ background: "var(--aj-success)" }} />
                价差盈亏
              </span>
              <span className="aj-legend-item">
                <span className="aj-dot" style={{ background: "var(--aj-chart-3)" }} />
                资金费
              </span>
              <span className="aj-legend-item">
                <span className="aj-dot" style={{ background: "var(--aj-error)", opacity: 0.8 }} />
                手续费
              </span>
            </div>
            <span className="aj-num">
              最大回撤 <b className="aj-pnl-neg">-{(kpi?.max_drawdown_usdt ?? 0).toFixed(1)} U</b> · 终值{" "}
              <b className={pnlClass(finalCum)}>{fmtSigned(finalCum, 1)}</b>
            </span>
          </div>
        </div>

        <div className="aj-panel">
          <div className="aj-panel-head">
            <h2 className="aj-panel-title">多维归因排行</h2>
            <Segmented
              size="small"
              aria-label="归因维度"
              value={dimMode}
              onChange={(val) => setDimMode(val as DimMode)}
              options={[
                { label: "按策略", value: "strategy" },
                { label: "按通道", value: "route" },
                { label: "按币种", value: "symbol" },
                { label: "按时长", value: "duration" },
              ]}
            />
          </div>

          <div className="aj-dim-list">
            {dimItems.length === 0 ? (
              <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description="暂无可归因已平真账" />
            ) : (
              dimItems.slice(0, 8).map((item, idx) => {
                const widthPct = Math.max(5, (Math.abs(item.net_pnl_usdt) / dimMaxAbs) * 100);
                return (
                  <div className="aj-dim-row" key={item.key}>
                    <div className="aj-dim-meta">
                      <div className="aj-dim-left">
                        <span className="aj-dim-rank aj-num">{idx + 1}</span>
                        <span className="aj-dim-label" title={item.label}>
                          {item.label}
                        </span>
                        <span className="aj-num" style={{ color: "var(--aj-muted)", flexShrink: 0 }}>
                          {item.count}轮 · {Math.round(item.win_rate_pct)}%胜
                        </span>
                      </div>
                      <strong className={`aj-num ${pnlClass(item.net_pnl_usdt)}`} style={{ flexShrink: 0 }}>
                        {fmtSigned(item.net_pnl_usdt, 1)}
                      </strong>
                    </div>
                    <div className="aj-bar-track">
                      <div
                        style={{
                          width: `${widthPct}%`,
                          background: item.net_pnl_usdt >= 0 ? "var(--aj-success)" : "var(--aj-error)",
                          opacity: 0.72,
                        }}
                      />
                    </div>
                  </div>
                );
              })
            )}
          </div>

          {dimTop && dimBottom ? (
            <div className="aj-dim-foot">
              <strong style={{ color: "var(--aj-primary)", flexShrink: 0 }}>结论</strong>
              <span>
                最强贡献 <b className="aj-pnl-pos">{dimTop.label} ({fmtSigned(dimTop.net_pnl_usdt, 1)})</b>；主要拖累{" "}
                <b className="aj-pnl-neg">{dimBottom.label} ({fmtSigned(dimBottom.net_pnl_usdt, 1)})</b>。
              </span>
            </div>
          ) : null}
        </div>
      </section>

      {/* 三、3 条细左线诊断卡 */}
      {diagnostics.length > 0 ? (
        <section className="aj-diag-grid" aria-label="套利诊断建议">
          {diagnostics.slice(0, 3).map((diag) => {
            const toneColor =
              diag.tone === "success"
                ? "var(--aj-success)"
                : diag.tone === "warning"
                  ? "var(--aj-warning)"
                  : "var(--aj-chart-1)";
            const Icon =
              diag.tone === "success"
                ? CheckCircleOutlined
                : diag.tone === "warning"
                  ? ExclamationCircleOutlined
                  : InfoCircleOutlined;
            return (
              <div className="aj-diag-card" key={diag.key} style={{ ["--c" as string]: toneColor }}>
                <span className="aj-diag-icon">
                  <Icon style={{ fontSize: 13 }} />
                </span>
                <div style={{ minWidth: 0 }}>
                  <div className="aj-diag-title">{diag.title}</div>
                  <p className="aj-diag-body">{diag.body}</p>
                </div>
              </div>
            );
          })}
        </section>
      ) : null}

      {/* 四、下半区鲜明易读宽屏明细表 */}
      <section className="aj-table-card" aria-label="交易明细表">
        <div className="aj-table-toolbar">
          <Space size={8} wrap>
            <Segmented
              size="small"
              aria-label="明细状态筛选"
              value={tableTab}
              onChange={(val) => {
                setTableTab(val as TableTab);
                setPage(1);
                setExpandedId(null);
              }}
              options={[
                { label: "全部", value: "ALL" },
                { label: "已平", value: "CLOSED" },
                { label: "在途", value: "OPEN" },
                { label: "历史回溯", value: "BACKFILL" },
              ]}
            />
            <Input
              size="small"
              allowClear
              prefix={<SearchOutlined style={{ color: "var(--aj-muted)" }} />}
              placeholder="搜币种 (OPENAI / OAI / ANT)"
              aria-label="搜币种"
              style={{ width: 220 }}
              value={symbolInput}
              onChange={(e) => {
                const next = e.target.value;
                setSymbolInput(next);
                if (!next) {
                  setAppliedSymbol("");
                  setPage(1);
                }
              }}
              onPressEnter={() => {
                setAppliedSymbol(symbolInput.trim());
                setPage(1);
              }}
            />
            <Select
              size="small"
              aria-label="策略筛选"
              style={{ width: 150 }}
              value={strategyFilter}
              onChange={(val) => {
                setStrategyFilter(val);
                setPage(1);
              }}
              options={[
                { value: "ALL", label: "全部策略" },
                { value: "FUNDING_CARRY", label: "资费套利" },
                { value: "SPREAD_REVERSION", label: "价差脉冲" },
                { value: "EVENT_DRIVEN", label: "事件驱动" },
                { value: "BASIS_FUNDING_CONFLUENCE", label: "双正共振" },
                { value: "MANUAL", label: "手工单" },
                { value: "CROSSEX_BACKFILL", label: "CrossEx 回溯" },
              ]}
            />
          </Space>

          <div className="aj-num" style={{ fontSize: 12, color: "var(--aj-muted)" }}>
            点击任意行展开「多绿 / 空红双腿复盘卡」 ·{" "}
            <strong style={{ color: "var(--aj-fg)" }}>
              {journal.items.length} / {journal.total} 轮
            </strong>
          </div>
        </div>

        <Spin spinning={loading}>
          <div className="aj-table-scroll">
            <table className="aj-table">
              <thead>
                <tr>
                  <th style={{ width: "25%" }}>标的 · 通道 · 策略</th>
                  <th style={{ width: "15%" }}>状态 · 时长</th>
                  <th className="aj-text-right" style={{ width: "12%" }}>单腿仓位</th>
                  <th className="aj-text-right" style={{ width: "15%" }}>价差 (开 → 平)</th>
                  <th className="aj-text-right" style={{ width: "17%" }}>三元构成 (价/息/费)</th>
                  <th className="aj-text-right" style={{ width: "16%" }}>净盈亏 &amp; ROI</th>
                </tr>
              </thead>
              <tbody>
                {journal.items.length === 0 ? (
                  <tr>
                    <td colSpan={6} style={{ padding: "36px 0", textAlign: "center" }}>
                      <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description="没有符合筛选条件的记录" />
                    </td>
                  </tr>
                ) : (
                  journal.items.map((r) => {
                    const isOpen = r.status === "OPEN";
                    const isBf = isBackfillRound(r);
                    const isExp = expandedId === r.round_id;
                    const stratKey = resolveStrategyKey(r);
                    const stratMeta = STRATEGY_META[stratKey] ?? { label: stratKey, color: "var(--aj-chart-1)" };
                    const recMeta = resolveRecBadge(r);
                    const buyBadge = normalizeVenueBadge(r.buy_ex);
                    const sellBadge = normalizeVenueBadge(r.sell_ex);

                    const legNotional = r.peak_notional_usdt * 0.5;
                    const actualReady = hasActualPnl(r);
                    const netPnl = actualReady
                      ? r.actual_net_pnl_usdt ?? null
                      : r.est_pnl_usdt ?? (isOpen ? r.last_unrealized_usdt : null);
                    const roiPct =
                      netPnl !== null && legNotional >= 5.0 ? (netPnl / legNotional) * 100 : null;
                    const openSp =
                      r.actual_open_spread_pct !== null && r.actual_open_spread_pct !== undefined
                        ? r.actual_open_spread_pct
                        : r.open_spread_pct;
                    const closeSp =
                      r.actual_close_spread_pct !== null && r.actual_close_spread_pct !== undefined
                        ? r.actual_close_spread_pct
                        : r.close_spread_pct;
                    const capSp =
                      r.actual_spread_capture_pct !== null && r.actual_spread_capture_pct !== undefined
                        ? r.actual_spread_capture_pct
                        : r.est_spread_capture_pct;
                    const netTone =
                      netPnl !== null && netPnl > 0.005
                        ? "var(--aj-success)"
                        : netPnl !== null && netPnl < -0.005
                          ? "var(--aj-error)"
                          : "var(--aj-muted)";

                    const legBd = r.reconcile_meta?.leg_breakdown;
                    const peers = r.reconcile_meta?.shared_leg_peers ?? [];
                    const evs = eventsByRound[r.round_id];
                    const evLoading = Boolean(eventsLoadingRound[r.round_id]);
                    const evError = eventsErrorRound[r.round_id];

                    return (
                      <Fragment key={r.round_id}>
                        <tr
                          className={`aj-row${isExp ? " aj-row-expanded" : ""}`}
                          onClick={() => toggleExpandRow(r)}
                        >
                          <td>
                            <div style={{ display: "flex", flexWrap: "wrap", alignItems: "center", gap: 6 }}>
                              <strong style={{ fontSize: 13.5 }}>{r.card_name}</strong>
                              <span className="aj-pill-subtle" style={{ padding: "0 5px", fontSize: 10.5 }}>
                                {r.pair_type}
                              </span>
                              <span className="aj-pill-soft" style={{ ["--c" as string]: stratMeta.color }}>
                                {stratMeta.label}
                              </span>
                            </div>
                            <div style={{ marginTop: 6, display: "flex", alignItems: "center", gap: 6, flexWrap: "wrap" }}>
                              <span className="aj-ex-badge" style={{ ["--c" as string]: buyBadge.color }}>
                                {buyBadge.label}
                              </span>
                              <span style={{ color: "var(--aj-muted)" }}>→</span>
                              <span className="aj-ex-badge" style={{ ["--c" as string]: sellBadge.color }}>
                                {sellBadge.label}
                              </span>
                              {isBf ? (
                                <span style={{ color: "var(--aj-chart-1)", fontWeight: 600, fontSize: 11 }}>
                                  历史回溯
                                </span>
                              ) : typeof r.open_snapshot_id === "number" && r.open_snapshot_id > 0 ? (
                                <span className="aj-num" style={{ color: "var(--aj-muted)", fontSize: 11 }}>
                                  #{r.open_snapshot_id}
                                </span>
                              ) : null}
                            </div>
                          </td>

                          <td className="aj-num">
                            <div style={{ display: "flex", alignItems: "center", gap: 6 }}>
                              <span
                                className="aj-pill-soft"
                                style={{
                                  ["--c" as string]: isOpen
                                    ? "var(--aj-chart-1)"
                                    : r.status === "CLOSED_DISAPPEARED"
                                      ? "var(--aj-warning)"
                                      : "var(--aj-success)",
                                }}
                              >
                                <span
                                  className="aj-dot"
                                  style={{
                                    background: isOpen
                                      ? "var(--aj-chart-1)"
                                      : r.status === "CLOSED_DISAPPEARED"
                                        ? "var(--aj-warning)"
                                        : "var(--aj-success)",
                                  }}
                                />
                                {isOpen ? "持仓中" : r.status === "CLOSED_DISAPPEARED" ? "删卡" : "已平"}
                              </span>
                              <strong>{fmtDurationHours(r.duration_s, r.opened_at_ms, isOpen)}</strong>
                            </div>
                            <div style={{ marginTop: 6, color: "var(--aj-muted)", fontSize: 11.5 }}>
                              {fmtShortTime(r.opened_at_ms)} → {isOpen ? "至今" : fmtShortTime(r.closed_at_ms)}
                            </div>
                          </td>

                          <td className="aj-text-right aj-num">
                            <div style={{ fontWeight: 700, fontSize: 13 }}>
                              {Math.round(legNotional).toLocaleString("en-US")} U
                            </div>
                            <div style={{ marginTop: 4, color: "var(--aj-muted)", fontSize: 11.5 }}>
                              双腿 {Math.round(r.peak_notional_usdt).toLocaleString("en-US")} U
                            </div>
                          </td>

                          <td className="aj-text-right aj-num">
                            <div style={{ fontWeight: 500 }}>
                              {fmtSigned(openSp, 2, "%")} → {fmtSigned(closeSp, 2, "%")}
                            </div>
                            <div className={pnlClass(capSp)} style={{ marginTop: 4, fontWeight: 600 }}>
                              捕获 {capSp !== null && capSp !== undefined ? fmtSigned(capSp, 2, "%") : isOpen ? "在途" : "—"}
                            </div>
                          </td>

                          <td className="aj-text-right aj-num">
                            {actualReady ? (
                              <div style={{ display: "flex", justifyContent: "flex-end", gap: 5, fontWeight: 600 }}>
                                <span className={pnlClass(r.actual_trade_pnl_usdt)} title="价差盈亏">
                                  {fmtSigned(r.actual_trade_pnl_usdt, 1, "")}
                                </span>
                                <span style={{ color: "var(--aj-muted)", opacity: 0.5 }}>/</span>
                                <span
                                  style={{
                                    color:
                                      (r.actual_funding_usdt ?? 0) >= 0 ? "var(--aj-chart-3)" : "var(--aj-error)",
                                  }}
                                  title="资金费"
                                >
                                  {fmtSigned(r.actual_funding_usdt, 1, "")}
                                </span>
                                <span style={{ color: "var(--aj-muted)", opacity: 0.5 }}>/</span>
                                <span
                                  className={(r.actual_fee_usdt ?? 0) < 0 ? "aj-pnl-pos" : "aj-pnl-neg"}
                                  title="手续费（正支出/负返佣）"
                                >
                                  {fmtFeeCost(r.actual_fee_usdt ?? 0, 1)}
                                </span>
                              </div>
                            ) : (
                              <div style={{ color: "var(--aj-muted)" }}>估算·未含费息</div>
                            )}
                            <div style={{ marginTop: 4, color: "var(--aj-muted)", fontSize: 11.5 }}>
                              {isBf
                                ? "CrossEx 完整平仓"
                                : `${r.fill_count} 笔 (+${r.add_count}/-${r.reduce_count})`}
                            </div>
                          </td>

                          <td className="aj-text-right aj-num">
                            <div style={{ display: "inline-flex", alignItems: "center", gap: 6 }}>
                              <strong className={pnlClass(netPnl)} style={{ fontSize: 13.5 }}>
                                {fmtSigned(netPnl)}
                              </strong>
                              {roiPct !== null ? (
                                <span className="aj-pill-soft" style={{ ["--c" as string]: netTone }}>
                                  {fmtSigned(roiPct, 2, "%")}
                                </span>
                              ) : null}
                            </div>
                            <div
                              style={{
                                marginTop: 5,
                                display: "flex",
                                justifyContent: "flex-end",
                                alignItems: "center",
                                gap: 5,
                                fontSize: 11.5,
                              }}
                            >
                              <span className="aj-dot" style={{ background: recMeta.color }} />
                              <span style={{ color: recMeta.color, fontWeight: 500 }}>{recMeta.label}</span>
                            </div>
                          </td>
                        </tr>

                        {isExp ? (
                          <tr key={`${r.round_id}-exp`} className="aj-expand-row">
                            <td colSpan={6}>
                              <div className="aj-expand-grid">
                                {/* 左：多绿/空红双腿复盘卡 + 盈亏瀑布 */}
                                <div className="aj-expand-box">
                                  <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center", gap: 8, flexWrap: "wrap" }}>
                                    <strong style={{ fontSize: 13.5 }}>双腿成交均价与盈亏瀑布</strong>
                                    {r.reconcile_status === "SHARED_LEG" ? (
                                      <span className="aj-pill-soft" style={{ ["--c" as string]: "var(--aj-warning)" }}>
                                        共享腿已按移动均价隔离合仓 rpnl
                                      </span>
                                    ) : null}
                                  </div>

                                  <div className="aj-legs-grid">
                                    <LegReviewCard
                                      leg="A"
                                      venueRaw={r.buy_ex}
                                      symbolFallback={r.symbol_a}
                                      openAvgFallback={r.actual_open_avg_a ?? r.open_avg_a}
                                      closeAvgFallback={r.actual_close_avg_a}
                                      isOpen={isOpen}
                                      breakdown={legBd?.A}
                                    />
                                    <LegReviewCard
                                      leg="B"
                                      venueRaw={r.sell_ex}
                                      symbolFallback={r.symbol_b}
                                      openAvgFallback={r.actual_open_avg_b ?? r.open_avg_b}
                                      closeAvgFallback={r.actual_close_avg_b}
                                      isOpen={isOpen}
                                      breakdown={legBd?.B}
                                    />
                                  </div>

                                  <div className="aj-waterfall aj-num">
                                    <Space size={6} wrap>
                                      <span className="aj-pill-soft" style={{ ["--c" as string]: "var(--aj-success)" }}>
                                        价差 {fmtSigned(r.actual_trade_pnl_usdt)}
                                      </span>
                                      <span className="aj-pill-soft" style={{ ["--c" as string]: "var(--aj-chart-3)" }}>
                                        资费 {fmtSigned(r.actual_funding_usdt)}
                                      </span>
                                      <span className="aj-pill-soft" style={{ ["--c" as string]: "var(--aj-error)" }}>
                                        手续费 {fmtFeeCost(r.actual_fee_usdt ?? 0, 2, " U")}
                                      </span>
                                    </Space>
                                    <strong className={pnlClass(netPnl)} style={{ fontSize: 13.5 }}>
                                      = 净盈亏 {fmtSigned(netPnl)}
                                    </strong>
                                  </div>
                                </div>

                                {/* 右：复盘备注、口径说明与时间轴 */}
                                <div className="aj-expand-box" style={{ justifyContent: "space-between" }}>
                                  <div style={{ display: "flex", flexDirection: "column", gap: 8 }}>
                                    <div style={{ display: "flex", alignItems: "center", gap: 8, fontWeight: 700, fontSize: 13.5 }}>
                                      <span className="aj-dot" style={{ background: "var(--aj-chart-1)" }} />
                                      复盘备注 &amp; 口径说明
                                    </div>
                                    <p style={{ margin: 0, color: "var(--aj-muted)", lineHeight: 1.6 }}>
                                      {isBf
                                        ? `由 Gate CrossEx history_positions 只读配对回溯（双腿开仓差 ${r.reconcile_meta?.open_diff_s ?? "—"}s、平仓差 ${r.reconcile_meta?.close_diff_s ?? "—"}s），严格排除实时账本重叠单腿。`
                                        : r.reconcile_status === "SHARED_LEG" && peers.length > 0
                                          ? `与 ${peers.map((p) => `${p.card_name}(${p.leg}腿)`).join("、")} 共享同所合约，已启用非对称因果窗与时间序移动均价子账本核算。`
                                          : r.reconcile_status === "PARTIAL"
                                            ? "存在未接入或未配置只读 Key 的交易所腿，该单边半真账已自动从顶部 KPI 与曲线统计中隔离。"
                                            : actualReady
                                              ? "双腿均由交易所真账流水（Gate CrossEx / 直连 Bitget）精确核对，满足 净盈亏 = 价差 + 资费 - 手续费。"
                                              : "当前为估算态（未含手续费与资金费），点击顶栏「同步真账」即可回填交易所实盘账单。"}
                                    </p>
                                    {r.reconcile_error ? (
                                      <Typography.Text type="warning" style={{ fontSize: 12 }}>
                                        对账提示：{r.reconcile_error}
                                      </Typography.Text>
                                    ) : null}

                                    {!isBf ? (
                                      <div style={{ marginTop: 4 }}>
                                        <div style={{ fontWeight: 600, marginBottom: 6 }}>成交时间轴（fill_events）</div>
                                        {evLoading ? (
                                          <Spin size="small" />
                                        ) : evError ? (
                                          <Alert type="warning" showIcon message={evError} />
                                        ) : !evs || evs.length === 0 ? (
                                          <span style={{ color: "var(--aj-muted)" }}>暂无成交事件记录</span>
                                        ) : (
                                          <Timeline
                                            items={evs.slice(0, 8).map((ev) => {
                                              const em = EVENT_LABEL[ev.event_type] ?? {
                                                label: ev.event_type,
                                                color: "default",
                                              };
                                              return {
                                                key: ev.event_id,
                                                color: em.color === "default" ? "gray" : em.color,
                                                children: (
                                                  <div className="aj-num" style={{ fontSize: 11.5 }}>
                                                    <Tag color={em.color} style={{ marginInlineEnd: 6 }}>
                                                      {em.label}
                                                    </Tag>
                                                    <span style={{ color: "var(--aj-muted)" }}>
                                                      {fmtShortTime(ev.observed_at_ms)}
                                                    </span>{" "}
                                                    · A:{fmtQty(ev.qty_a_before)}→{fmtQty(ev.qty_a_after)} / B:
                                                    {fmtQty(ev.qty_b_before)}→{fmtQty(ev.qty_b_after)}
                                                  </div>
                                                ),
                                              };
                                            })}
                                          />
                                        )}
                                      </div>
                                    ) : null}
                                  </div>

                                  {!isBf ? (
                                    <div
                                      style={{
                                        display: "flex",
                                        justifyContent: "space-between",
                                        alignItems: "center",
                                        gap: 8,
                                        paddingTop: 10,
                                        borderTop: "1px solid var(--aj-border)",
                                      }}
                                    >
                                      <span style={{ color: "var(--aj-muted)" }}>
                                        留档记录：<b>{r.fill_count} 笔</b>（+{r.add_count} 加 / -{r.reduce_count} 减）
                                      </span>
                                      <Button
                                        size="small"
                                        icon={<SyncOutlined spin={reconcilingRoundId === r.round_id} />}
                                        loading={reconcilingRoundId === r.round_id}
                                        onClick={(e) => {
                                          e.stopPropagation();
                                          void handleSingleReconcile(r.round_id);
                                        }}
                                      >
                                        重算此轮
                                      </Button>
                                    </div>
                                  ) : (
                                    <div
                                      style={{
                                        paddingTop: 10,
                                        borderTop: "1px solid var(--aj-border)",
                                        color: "var(--aj-muted)",
                                      }}
                                    >
                                      来源：Gate CrossEx 90 天历史仓位只读回溯（幂等真账，无需重算）
                                    </div>
                                  )}
                                </div>
                              </div>
                            </td>
                          </tr>
                        ) : null}
                      </Fragment>
                    );
                  })
                )}
              </tbody>
            </table>
          </div>

          {journal.total > PAGE_SIZE ? (
            <div className="aj-pagination">
              <Pagination
                size="small"
                current={page}
                pageSize={PAGE_SIZE}
                total={journal.total}
                showSizeChanger={false}
                onChange={(nextPage) => {
                  setPage(nextPage);
                  setExpandedId(null);
                }}
              />
            </div>
          ) : null}
        </Spin>
      </section>
    </div>
  );
}
