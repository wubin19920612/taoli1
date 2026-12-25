import { useEffect, useMemo, useRef, useState } from "react";
import type { TriagePricePerformanceBlock, TriagePricePerformancePoint } from "../../api/triage";

type PerfRange = "1h" | "4h" | "24h" | "72h";

const RANGE_HOURS: Record<PerfRange, number> = {
  "1h": 1,
  "4h": 4,
  "24h": 24,
  "72h": 72
};

const COLLAPSE_STORAGE_KEY = "taoli1:triage-price-chart-collapsed.v1";

interface TriagePriceChangeChartProps {
  performance?: TriagePricePerformanceBlock | null;
  buyExchange: string;
  sellExchange: string;
  routeKey: string;
  shortExchangeLabel: (exchange: string) => string;
  fetch72h: (signal: AbortSignal) => Promise<TriagePricePerformanceBlock>;
}

function readCollapsedStorage(): boolean {
  if (typeof window === "undefined") return false;
  try {
    return window.localStorage.getItem(COLLAPSE_STORAGE_KEY) === "1";
  } catch {
    return false;
  }
}

function writeCollapsedStorage(collapsed: boolean): void {
  if (typeof window === "undefined") return;
  try {
    window.localStorage.setItem(COLLAPSE_STORAGE_KEY, collapsed ? "1" : "0");
  } catch {
    // 忽略浏览器存储不可用
  }
}

function fmtSignedPct(v: number | null | undefined, digits = 1): string {
  if (typeof v !== "number" || !Number.isFinite(v)) return "—";
  const rounded = Object.is(Number(v.toFixed(digits)), -0) ? 0 : v;
  return `${rounded >= 0 ? "+" : ""}${rounded.toFixed(digits)}%`;
}

function fmtPriceCompact(v: number): string {
  if (!Number.isFinite(v) || v <= 0) return "—";
  if (v >= 1000) return v.toFixed(2);
  if (v >= 1) return v.toFixed(4);
  if (v >= 0.01) return v.toFixed(5);
  return v.toPrecision(4);
}

function fmtTickTime(tsMs: number, range: PerfRange): string {
  const d = new Date(tsMs);
  const hh = String(d.getHours()).padStart(2, "0");
  const mm = String(d.getMinutes()).padStart(2, "0");
  if (range === "72h") {
    const mo = String(d.getMonth() + 1).padStart(2, "0");
    const da = String(d.getDate()).padStart(2, "0");
    return `${mo}-${da} ${hh}`;
  }
  return `${hh}:${mm}`;
}

function fmtHoverTime(tsMs: number, range: PerfRange): string {
  const d = new Date(tsMs);
  const hh = String(d.getHours()).padStart(2, "0");
  const mm = String(d.getMinutes()).padStart(2, "0");
  if (range === "72h") {
    const mo = String(d.getMonth() + 1).padStart(2, "0");
    const da = String(d.getDate()).padStart(2, "0");
    return `${mo}-${da} ${hh}:${mm}`;
  }
  return `${hh}:${mm}`;
}

function signToneClass(v: number | null | undefined): string {
  if (typeof v !== "number" || !Number.isFinite(v)) return "";
  if (v > 0.04) return "is-up";
  if (v < -0.04) return "is-down";
  return "";
}

function sliceAndRezero(
  rawSeries: TriagePricePerformancePoint[],
  rangeHours: number
): { points: TriagePricePerformancePoint[]; spanHours: number } {
  const valid = rawSeries.filter(
    (p): p is TriagePricePerformancePoint =>
      Array.isArray(p) &&
      p.length >= 5 &&
      Number.isFinite(p[0]) &&
      Number.isFinite(p[3]) &&
      Number.isFinite(p[4]) &&
      p[3] > 0 &&
      p[4] > 0
  );
  if (valid.length === 0) return { points: [], spanHours: 0 };

  const lastTs = valid[valid.length - 1][0];
  let sub = valid;
  if (rangeHours < 72) {
    const cutoff = lastTs - rangeHours * 3_600_000;
    const firstIdx = valid.findIndex((p) => p[0] >= cutoff);
    if (firstIdx >= 0) {
      // 72h 源为 1h K 线 + 实时尾点时，若首个命中点晚于 cutoff，纳入前驱锚点避免切出几分钟短片段
      const startIdx = firstIdx > 0 && valid[firstIdx][0] > cutoff ? firstIdx - 1 : firstIdx;
      const sliced = valid.slice(startIdx);
      sub = sliced.length >= 2 ? sliced : valid.slice(-2);
    } else if (valid.length >= 2) {
      sub = valid.slice(-2);
    }
  }

  const baseBuy = sub[0][3];
  const baseSell = sub[0][4];
  const rezeroed: TriagePricePerformancePoint[] = sub.map(([ts, , , bp, sp]) => [
    ts,
    ((bp - baseBuy) / baseBuy) * 100,
    ((sp - baseSell) / baseSell) * 100,
    bp,
    sp
  ]);
  const spanHours = Math.max(0, (sub[sub.length - 1][0] - sub[0][0]) / 3_600_000);
  return { points: rezeroed, spanHours };
}

export function TriagePriceChangeChart({
  performance,
  buyExchange,
  sellExchange,
  routeKey,
  shortExchangeLabel,
  fetch72h
}: TriagePriceChangeChartProps) {
  const [collapsed, setCollapsed] = useState<boolean>(readCollapsedStorage);
  const [range, setRange] = useState<PerfRange>("24h");
  const [hoverIdx, setHoverIdx] = useState<number | null>(null);
  const [cache72h, setCache72h] = useState<{
    routeKey: string;
    fetchedAt: number;
    data: TriagePricePerformanceBlock;
  } | null>(null);
  const [loading72h, setLoading72h] = useState(false);
  const [error72h, setError72h] = useState<string>("");
  const reqSeqRef = useRef(0);
  const abortRef = useRef<AbortController | null>(null);
  const lastRouteRef = useRef<string>(routeKey);

  useEffect(() => {
    if (lastRouteRef.current !== routeKey) {
      lastRouteRef.current = routeKey;
      abortRef.current?.abort();
      reqSeqRef.current += 1;
      setHoverIdx(null);
      setLoading72h(false);
      setError72h("");
      // 切换路线时若此前停在 72h，默认回到随 dossier 立即就绪的 24h，避免无谓多打一次 72h 请求
      setRange("24h");
    }
  }, [routeKey]);

  useEffect(() => () => abortRef.current?.abort(), []);

  const toggleCollapsed = () => {
    setCollapsed((prev) => {
      const next = !prev;
      writeCollapsedStorage(next);
      return next;
    });
  };

  const handleSelectRange = (nextRange: PerfRange) => {
    setRange(nextRange);
    setHoverIdx(null);
    setError72h("");
    if (nextRange !== "72h") {
      abortRef.current?.abort();
      setLoading72h(false);
      return;
    }
    if (performance && performance.hours >= 72 && performance.series.length >= 2) {
      return;
    }
    if (
      cache72h &&
      cache72h.routeKey === routeKey &&
      Date.now() - cache72h.fetchedAt < 30_000 &&
      cache72h.data.series.length >= 2
    ) {
      return;
    }
    abortRef.current?.abort();
    const controller = new AbortController();
    abortRef.current = controller;
    const seq = ++reqSeqRef.current;
    setLoading72h(true);
    void fetch72h(controller.signal)
      .then((res) => {
        if (seq !== reqSeqRef.current || controller.signal.aborted) return;
        setCache72h({ routeKey, fetchedAt: Date.now(), data: res });
        if (res.status !== "ok" && res.error) {
          setError72h(res.error);
        }
      })
      .catch((err: unknown) => {
        if (seq !== reqSeqRef.current || controller.signal.aborted) return;
        setError72h(err instanceof Error ? err.message : "72h 走势拉取失败");
      })
      .finally(() => {
        if (seq === reqSeqRef.current) {
          setLoading72h(false);
        }
      });
  };

  const activeSourceBlock = useMemo(() => {
    if (range === "72h") {
      if (performance && performance.hours >= 72 && performance.series.length >= 2) {
        return performance;
      }
      if (cache72h && cache72h.routeKey === routeKey) {
        return cache72h.data;
      }
      return null;
    }
    return performance ?? (cache72h && cache72h.routeKey === routeKey ? cache72h.data : null);
  }, [range, performance, cache72h, routeKey]);

  const { points, spanHours } = useMemo(
    () => sliceAndRezero(activeSourceBlock?.series ?? [], RANGE_HOURS[range]),
    [activeSourceBlock, range]
  );

  const geometry = useMemo(() => {
    if (points.length < 2) return null;
    const W = 720;
    const H = 138;
    const padL = 54;
    const padR = 14;
    const padT = 14;
    const padB = 22;
    const plotW = W - padL - padR;
    const plotH = H - padT - padB;

    const minTs = points[0][0];
    const maxTs = Math.max(points[points.length - 1][0], minTs + 60_000);
    const xOf = (ts: number) => padL + ((ts - minTs) / (maxTs - minTs)) * plotW;

    let rawMin = 0;
    let rawMax = 0;
    for (const p of points) {
      if (p[1] < rawMin) rawMin = p[1];
      if (p[2] < rawMin) rawMin = p[2];
      if (p[1] > rawMax) rawMax = p[1];
      if (p[2] > rawMax) rawMax = p[2];
    }
    const span = Math.max(rawMax - rawMin, 0.8);
    const yMin = rawMin - span * 0.14;
    const yMax = rawMax + span * 0.16;
    const yOf = (v: number) => padT + plotH * (1 - (v - yMin) / (yMax - yMin));

    const ptsBuy = points.map((p) => ({ x: xOf(p[0]), y: yOf(p[1]) }));
    const ptsSell = points.map((p) => ({ x: xOf(p[0]), y: yOf(p[2]) }));
    const linePath = (arr: Array<{ x: number; y: number }>) =>
      arr.map((pt, i) => `${i === 0 ? "M" : "L"}${pt.x.toFixed(1)},${pt.y.toFixed(1)}`).join(" ");
    const buyPath = linePath(ptsBuy);
    const sellPath = linePath(ptsSell);
    const areaPath = `${sellPath} L${ptsBuy
      .slice()
      .reverse()
      .map((pt) => `${pt.x.toFixed(1)},${pt.y.toFixed(1)}`)
      .join(" L")} Z`;

    const tickCandidates = [yMax, 0, yMin];
    const ticks: Array<{ val: number; y: number; isZero: boolean }> = [];
    for (const tv of tickCandidates) {
      const y = yOf(tv);
      if (!ticks.some((u) => Math.abs(u.y - y) < 18)) {
        ticks.push({ val: tv, y, isZero: Math.abs(tv) < 0.01 });
      }
    }

    const xTickCount = Math.min(6, points.length);
    const xTicks: Array<{ label: string; x: number; anchor: "start" | "middle" | "end" }> = [];
    for (let i = 0; i < xTickCount; i += 1) {
      const idx = xTickCount === 1 ? 0 : Math.round((i * (points.length - 1)) / (xTickCount - 1));
      const p = points[idx];
      xTicks.push({
        label: fmtTickTime(p[0], range),
        x: xOf(p[0]),
        anchor: i === 0 ? "start" : i === xTickCount - 1 ? "end" : "middle"
      });
    }

    const amplitudePct = rawMax - rawMin;
    const last = points[points.length - 1];
    const diffPct = last[2] - last[1];

    return {
      W,
      H,
      padL,
      padR,
      padT,
      padB,
      plotW,
      ptsBuy,
      ptsSell,
      buyPath,
      sellPath,
      areaPath,
      ticks,
      xTicks,
      amplitudePct,
      diffPct,
      lastBuyPct: last[1],
      lastSellPct: last[2]
    };
  }, [points, range]);

  const buyLabel = shortExchangeLabel(buyExchange);
  const sellLabel = shortExchangeLabel(sellExchange);
  const hoveredPt = hoverIdx !== null && hoverIdx >= 0 && hoverIdx < points.length ? points[hoverIdx] : null;
  const hoveredBuyCoord = hoverIdx !== null && geometry ? geometry.ptsBuy[hoverIdx] : null;
  const hoveredSellCoord = hoverIdx !== null && geometry ? geometry.ptsSell[hoverIdx] : null;
  const hoveredSpreadPct =
    hoveredPt && hoveredPt[3] > 0 ? ((hoveredPt[4] - hoveredPt[3]) / hoveredPt[3]) * 100 : null;

  const isShortListing =
    (range === "1h" && spanHours > 0 && spanHours < 0.8) ||
    (range === "4h" && spanHours > 0 && spanHours < 3.5) ||
    (range === "24h" && spanHours > 0 && spanHours < 22.5) ||
    (range === "72h" && spanHours > 0 && spanHours < 68);

  const handleSvgMouseMove = (evt: React.MouseEvent<SVGSVGElement>) => {
    if (!geometry || points.length < 2) return;
    const rect = evt.currentTarget.getBoundingClientRect();
    if (rect.width <= 0) return;
    const relX = ((evt.clientX - rect.left) / rect.width) * geometry.W;
    const clampedX = Math.max(geometry.padL, Math.min(geometry.W - geometry.padR, relX));
    const minTs = points[0][0];
    const maxTs = Math.max(points[points.length - 1][0], minTs + 60_000);
    const targetTs = minTs + ((clampedX - geometry.padL) / geometry.plotW) * (maxTs - minTs);
    let bestIdx = 0;
    let bestDist = Infinity;
    for (let i = 0; i < points.length; i += 1) {
      const d = Math.abs(points[i][0] - targetTs);
      if (d < bestDist) {
        bestDist = d;
        bestIdx = i;
      }
    }
    if (hoverIdx !== bestIdx) {
      setHoverIdx(bestIdx);
    }
  };

  const displayBuyPct = hoveredPt ? hoveredPt[1] : geometry?.lastBuyPct ?? null;
  const displaySellPct = hoveredPt ? hoveredPt[2] : geometry?.lastSellPct ?? null;

  return (
    <div className="triage-price-chart" data-testid="triage-price-change-chart">
      <div className="triage-price-chart-head">
        <div className="triage-price-chart-meta">
          <span className="triage-price-chart-title">累计涨跌幅走势 (%)</span>
          <span className="triage-price-legend-item">
            <span className="triage-price-swatch is-buy" aria-hidden="true" />
            <span>买 {buyLabel}</span>
            <strong className={`triage-mono ${signToneClass(displayBuyPct)}`}>
              {hoveredPt
                ? `${fmtSignedPct(displayBuyPct)} (${fmtPriceCompact(hoveredPt[3])})`
                : fmtSignedPct(displayBuyPct)}
            </strong>
          </span>
          <span className="triage-price-legend-item">
            <span className="triage-price-swatch is-sell" aria-hidden="true" />
            <span>卖 {sellLabel}</span>
            <strong className={`triage-mono ${signToneClass(displaySellPct)}`}>
              {hoveredPt
                ? `${fmtSignedPct(displaySellPct)} (${fmtPriceCompact(hoveredPt[4])})`
                : fmtSignedPct(displaySellPct)}
            </strong>
          </span>
          {geometry ? (
            <span className="triage-price-chart-readout triage-mono" data-testid="triage-price-chart-readout">
              {hoveredPt
                ? `${fmtHoverTime(hoveredPt[0], range)} · 当时价差 ${fmtSignedPct(hoveredSpreadPct, 2)}`
                : `涨幅差 ${fmtSignedPct(geometry.diffPct)} · 区间振幅 ${geometry.amplitudePct.toFixed(1)}%${
                    isShortListing ? ` · 实际仅 ${spanHours.toFixed(1)}h` : ""
                  }`}
            </span>
          ) : null}
        </div>

        <div className="triage-price-chart-controls">
          <div className="triage-price-range-group triage-mono" role="group" aria-label="累计涨跌幅时间窗">
            {(["1h", "4h", "24h", "72h"] as PerfRange[]).map((r) => (
              <button
                key={r}
                type="button"
                data-testid={`triage-price-range-${r}`}
                aria-pressed={range === r}
                className={`triage-price-range-btn${range === r ? " is-active" : ""}`}
                onClick={() => handleSelectRange(r)}
              >
                {r}
              </button>
            ))}
          </div>
          <button
            type="button"
            className="triage-price-collapse-btn"
            data-testid="triage-price-collapse-btn"
            aria-expanded={!collapsed}
            onClick={toggleCollapsed}
          >
            {collapsed ? "展开 ▾" : "收起 ▴"}
          </button>
        </div>
      </div>

      {!collapsed ? (
        geometry ? (
          <div className="triage-price-chart-scroll">
            <svg
              viewBox={`0 0 ${geometry.W} ${geometry.H}`}
              className="triage-price-svg"
              role="img"
              aria-label="双所累计涨跌幅百分比走势图"
              onMouseMove={handleSvgMouseMove}
              onMouseLeave={() => setHoverIdx(null)}
            >
              {geometry.ticks.map((t, i) => (
                <g key={i}>
                  <line
                    x1={geometry.padL}
                    y1={t.y}
                    x2={geometry.W - geometry.padR}
                    y2={t.y}
                    className={t.isZero ? "triage-price-zero-line" : "triage-price-grid-line"}
                  />
                  <text
                    x={geometry.padL - 6}
                    y={t.y + 4}
                    textAnchor="end"
                    className={t.isZero ? "triage-price-zero-label" : "triage-price-axis-label"}
                  >
                    {t.isZero ? "0%" : fmtSignedPct(t.val)}
                  </text>
                </g>
              ))}
              <path d={geometry.areaPath} className="triage-price-band" />
              <path d={geometry.buyPath} className="triage-price-line-buy" />
              <path d={geometry.sellPath} className="triage-price-line-sell" />
              <circle
                cx={geometry.ptsBuy[geometry.ptsBuy.length - 1].x}
                cy={geometry.ptsBuy[geometry.ptsBuy.length - 1].y}
                r={3}
                className="triage-price-dot-buy"
              />
              <circle
                cx={geometry.ptsSell[geometry.ptsSell.length - 1].x}
                cy={geometry.ptsSell[geometry.ptsSell.length - 1].y}
                r={3}
                className="triage-price-dot-sell"
              />
              {hoveredBuyCoord && hoveredSellCoord ? (
                <g>
                  <line
                    x1={hoveredBuyCoord.x}
                    y1={geometry.padT}
                    x2={hoveredBuyCoord.x}
                    y2={geometry.H - geometry.padB}
                    className="triage-price-crosshair"
                  />
                  <circle cx={hoveredBuyCoord.x} cy={hoveredBuyCoord.y} r={4} className="triage-price-hover-buy" />
                  <circle cx={hoveredSellCoord.x} cy={hoveredSellCoord.y} r={4} className="triage-price-hover-sell" />
                </g>
              ) : null}
              {geometry.xTicks.map((xt, idx) => (
                <text
                  key={idx}
                  x={xt.x}
                  y={geometry.H - 5}
                  textAnchor={xt.anchor}
                  className="triage-price-axis-label"
                >
                  {xt.label}
                </text>
              ))}
            </svg>
          </div>
        ) : (
          <div className="triage-price-empty">
            {loading72h
              ? "正在加载 72h 走势..."
              : error72h || activeSourceBlock?.error || "暂无足够 K 线数据绘制累计涨跌幅走势"}
          </div>
        )
      ) : null}
    </div>
  );
}
