import { useMemo, useState, type MouseEvent as ReactMouseEvent, type TouchEvent as ReactTouchEvent } from "react";
import type { PairCompareLayout, PairCompareScale } from "../../api/types";
import {
  applyDisplayScale,
  buildDiffABSeries,
  formatCompareItemTitle,
  formatSignedPct,
  formatTimeTick,
} from "./math";
import type { AlignedPoint, CompareItem, CompareSeriesState } from "./types";

interface PairCompareChartsProps {
  items: CompareItem[];
  seriesMap: Record<string, CompareSeriesState>;
  effectiveMap: Record<string, AlignedPoint[]>;
  hours: number;
  intervalSeconds: number;
  layout: PairCompareLayout;
  scale: PairCompareScale;
  showDiffAB: boolean;
}

function buildSegmentedPath(
  points: readonly AlignedPoint[],
  xAt: (t: number) => number,
  yAt: (v: number) => number,
  gapBreakSec: number
): string {
  if (!points.length) return "";
  let d = "";
  for (let i = 0; i < points.length; i += 1) {
    const pt = points[i];
    const cmd = i === 0 || pt.timeSec - points[i - 1].timeSec > gapBreakSec ? "M" : "L";
    d += `${cmd}${xAt(pt.timeSec).toFixed(1)},${yAt(pt.value).toFixed(1)} `;
  }
  return d.trim();
}

function findNearestAtOrBefore(points: readonly AlignedPoint[], timeSec: number): AlignedPoint | null {
  if (!points.length) return null;
  let lo = 0;
  let hi = points.length - 1;
  while (lo <= hi) {
    const mid = (lo + hi) >>> 1;
    if (points[mid].timeSec === timeSec) return points[mid];
    if (points[mid].timeSec < timeSec) lo = mid + 1;
    else hi = mid - 1;
  }
  return null;
}

function nearestTimeOnAxis(axis: readonly number[], targetSec: number): number | null {
  if (!axis.length) return null;
  let lo = 0;
  let hi = axis.length - 1;
  while (lo < hi) {
    const mid = (lo + hi) >>> 1;
    if (axis[mid] < targetSec) lo = mid + 1;
    else hi = mid;
  }
  if (lo === 0) return axis[0];
  const prev = axis[lo - 1];
  const cur = axis[lo];
  return Math.abs(targetSec - prev) <= Math.abs(cur - targetSec) ? prev : cur;
}

export function PairCompareCharts({
  items,
  seriesMap,
  effectiveMap,
  hours,
  intervalSeconds,
  layout,
  scale,
  showDiffAB,
}: PairCompareChartsProps) {
  const [hoverTimeSec, setHoverTimeSec] = useState<number | null>(null);

  const visibleLoaded = useMemo(() => {
    return items
      .filter((item) => item.visible && (effectiveMap[item.id]?.length ?? 0) > 0)
      .map((item) => {
        const eff = effectiveMap[item.id] ?? [];
        const disp = layout === "overlay" ? applyDisplayScale(eff, scale) : eff;
        return { item, eff, disp };
      });
  }, [items, effectiveMap, layout, scale]);

  const timeline = useMemo(() => {
    const set = new Set<number>();
    for (const entry of visibleLoaded) {
      for (const p of entry.eff) set.add(p.timeSec);
    }
    return [...set].sort((a, b) => a - b);
  }, [visibleLoaded]);

  const minTime = timeline[0] ?? 0;
  const maxTime = timeline[timeline.length - 1] ?? minTime + 1;
  const timeSpan = Math.max(1, maxTime - minTime);
  const gapBreakSec = Math.max(intervalSeconds * 2.5, 180);

  const activeTimeSec = useMemo(() => {
    if (!timeline.length) return null;
    if (hoverTimeSec !== null && hoverTimeSec >= minTime && hoverTimeSec <= maxTime) {
      return nearestTimeOnAxis(timeline, hoverTimeSec);
    }
    return timeline[timeline.length - 1];
  }, [hoverTimeSec, minTime, maxTime, timeline]);

  const diffAB = useMemo(() => {
    if (!showDiffAB || visibleLoaded.length < 2) return [];
    return buildDiffABSeries(visibleLoaded[0].eff, visibleLoaded[1].eff);
  }, [showDiffAB, visibleLoaded]);

  const anyLoading = items.some((it) => it.visible && seriesMap[it.id]?.status === "loading");

  if (!visibleLoaded.length) {
    return (
      <div className="pair-compare-hint" style={{ padding: "36px 0", textAlign: "center" }} data-testid="pair-compare-empty-chart">
        {anyLoading ? "正在并行拉取对比曲线…" : items.length === 0 ? "请先添加至少 2 条交易对开始对比" : "当前没有可绘制的已启用曲线"}
      </div>
    );
  }

  const updateHoverFromPointer = (clientX: number, target: SVGSVGElement, padL: number, cw: number, vbW: number) => {
    const rect = target.getBoundingClientRect();
    if (!rect.width || cw <= 0) return;
    const svgX = ((clientX - rect.left) / rect.width) * vbW;
    const ratio = Math.max(0, Math.min(1, (svgX - padL) / cw));
    const targetSec = minTime + ratio * timeSpan;
    const snapped = nearestTimeOnAxis(timeline, targetSec);
    if (snapped !== null && snapped !== hoverTimeSec) {
      setHoverTimeSec(snapped);
    }
  };

  const makeHoverHandlers = (padL: number, cw: number, vbW: number) => ({
    onMouseMove: (e: ReactMouseEvent<SVGSVGElement>) => {
      updateHoverFromPointer(e.clientX, e.currentTarget, padL, cw, vbW);
    },
    onTouchMove: (e: ReactTouchEvent<SVGSVGElement>) => {
      if (e.touches[0]) {
        updateHoverFromPointer(e.touches[0].clientX, e.currentTarget, padL, cw, vbW);
      }
    },
    onMouseLeave: () => setHoverTimeSec(null),
  });

  const renderReadout = () => {
    const tLabel = activeTimeSec !== null ? formatTimeTick(activeTimeSec, hours) : "--";
    const diffPt = activeTimeSec !== null && diffAB.length ? findNearestAtOrBefore(diffAB, activeTimeSec) : null;
    return (
      <div className="pair-compare-readout" data-testid="pair-compare-readout">
        <span className="pair-compare-hint">时间</span>
        <strong>{tLabel}</strong>
        {visibleLoaded.map(({ item, eff, disp }) => {
          const rawPt = activeTimeSec !== null ? findNearestAtOrBefore(eff, activeTimeSec) : null;
          const dispPt = activeTimeSec !== null ? findNearestAtOrBefore(disp, activeTimeSec) : null;
          return (
            <span key={item.id} className="pair-compare-readout-item">
              <span className="pair-compare-dot" style={{ background: item.color }} />
              <span className="pair-compare-hint">{formatCompareItemTitle(item)}</span>
              <strong>{rawPt ? formatSignedPct(rawPt.value, 2) : "缺失"}</strong>
              {layout === "overlay" && scale !== "abs" && dispPt ? (
                <span className="pair-compare-hint">({formatSignedPct(dispPt.value, 2)})</span>
              ) : null}
            </span>
          );
        })}
        {layout === "overlay" && showDiffAB && visibleLoaded.length >= 2 ? (
          <span className="pair-compare-readout-diff">
            <span className="pair-compare-hint">A−B</span>
            <strong className={diffPt ? (diffPt.value >= 0 ? "pair-compare-tone-pos" : "pair-compare-tone-warn") : "pair-compare-hint"}>
              {diffPt ? formatSignedPct(diffPt.value, 2) : "无交集"}
            </strong>
          </span>
        ) : null}
      </div>
    );
  };

  if (layout === "overlay") {
    const W = 900;
    const H = 290;
    const pad = { l: 62, r: 18, t: 16, b: 28 };
    const cw = W - pad.l - pad.r;
    const ch = H - pad.t - pad.b;

    const allVals = visibleLoaded.flatMap((entry) => entry.disp.map((p) => p.value));
    let minV = Math.min(...allVals);
    let maxV = Math.max(...allVals);
    if (scale !== "abs") {
      minV = Math.min(minV, 0);
      maxV = Math.max(maxV, 0);
    }
    const span = Math.max(maxV - minV, 0.2);
    minV -= span * 0.1;
    maxV += span * 0.1;

    const xAt = (t: number) => pad.l + ((t - minTime) / timeSpan) * cw;
    const yAt = (v: number) => pad.t + ((maxV - v) / (maxV - minV)) * ch;
    const hx = activeTimeSec !== null ? xAt(activeTimeSec) : null;

    const yTicks = [0, 0.25, 0.5, 0.75, 1].map((r) => maxV - r * (maxV - minV));
    const xTickIndices =
      timeline.length >= 4
        ? [0, Math.floor(timeline.length / 3), Math.floor((timeline.length * 2) / 3), timeline.length - 1]
        : timeline.length > 1
          ? [0, timeline.length - 1]
          : [0];

    const renderDiffSubChart = () => {
      if (!showDiffAB || visibleLoaded.length < 2) return null;
      if (!diffAB.length) {
        return (
          <div className="pair-compare-diff-panel" data-testid="pair-compare-diff-panel">
            <div className="pair-compare-diff-head">
              <span className="pair-compare-hint">
                副图 · 换腿差（{formatCompareItemTitle(visibleLoaded[0].item)} − {formatCompareItemTitle(visibleLoaded[1].item)}）
              </span>
              <span className="pair-compare-hint">无精确重合时间点</span>
            </div>
          </div>
        );
      }
      const DH = 96;
      const dPad = { l: 62, r: 18, t: 12, b: 16 };
      const dCh = DH - dPad.t - dPad.b;
      let dMin = Math.min(0, ...diffAB.map((p) => p.value));
      let dMax = Math.max(0, ...diffAB.map((p) => p.value));
      const dSpan = Math.max(dMax - dMin, 0.15);
      dMin -= dSpan * 0.14;
      dMax += dSpan * 0.14;
      const dyAt = (v: number) => dPad.t + ((dMax - v) / (dMax - dMin)) * dCh;
      const dy0 = dyAt(0);
      const dPath = buildSegmentedPath(diffAB, xAt, dyAt, gapBreakSec);
      const curDiff = activeTimeSec !== null ? findNearestAtOrBefore(diffAB, activeTimeSec) : diffAB[diffAB.length - 1];
      return (
        <div className="pair-compare-diff-panel" data-testid="pair-compare-diff-panel">
          <div className="pair-compare-diff-head">
            <span className="pair-compare-hint">
              副图 · 换腿差（{formatCompareItemTitle(visibleLoaded[0].item)} − {formatCompareItemTitle(visibleLoaded[1].item)}）独立纵轴
            </span>
            <strong className={curDiff && curDiff.value >= 0 ? "pair-compare-tone-pos" : "pair-compare-tone-warn"}>
              {curDiff ? formatSignedPct(curDiff.value, 2) : "无交集"}
            </strong>
          </div>
          <div className="pair-compare-chart-scroll">
            <svg
              className="pair-compare-svg"
              viewBox={`0 0 ${W} ${DH}`}
              aria-label="A减B换腿差独立副图"
              {...makeHoverHandlers(dPad.l, cw, W)}
            >
              <line x1={dPad.l} y1={dy0} x2={W - dPad.r} y2={dy0} stroke="var(--pc-muted)" strokeOpacity="0.5" strokeDasharray="3 3" />
              <text x={dPad.l - 8} y={dyAt(dMax) + 4} textAnchor="end" fill="var(--pc-muted)" fontSize="11">
                {formatSignedPct(dMax, 2)}
              </text>
              <text x={dPad.l - 8} y={dy0 + 4} textAnchor="end" fill="var(--pc-muted)" fontSize="11">
                0%
              </text>
              <text x={dPad.l - 8} y={dyAt(dMin) + 4} textAnchor="end" fill="var(--pc-muted)" fontSize="11">
                {formatSignedPct(dMin, 2)}
              </text>
              <path d={dPath} fill="none" stroke="var(--pc-pos)" strokeWidth="1.9" strokeLinejoin="round" />
              {hx !== null ? (
                <line x1={hx} y1={dPad.t} x2={hx} y2={dPad.t + dCh} stroke="var(--pc-text)" strokeOpacity="0.35" strokeDasharray="3 3" />
              ) : null}
              {hx !== null && curDiff ? (
                <circle cx={hx} cy={dyAt(curDiff.value)} r="4" fill="var(--pc-pos)" stroke="var(--pc-card-bg)" strokeWidth="1.6" />
              ) : null}
            </svg>
          </div>
        </div>
      );
    };

    return (
      <>
        {renderReadout()}
        <div className="pair-compare-chart-scroll">
          <svg
            className="pair-compare-svg"
            data-testid="pair-compare-overlay-svg"
            viewBox={`0 0 ${W} ${H}`}
            aria-label="多交易对价差叠加对比图"
            {...makeHoverHandlers(pad.l, cw, W)}
          >
            {yTicks.map((val, idx) => {
              const y = yAt(val);
              return (
                <g key={`yt-${idx}`}>
                  <line x1={pad.l} y1={y} x2={W - pad.r} y2={y} stroke="var(--pc-divider)" strokeDasharray="3 3" />
                  <text x={pad.l - 8} y={y + 4} textAnchor="end" fill="var(--pc-muted)" fontSize="11">
                    {formatSignedPct(val, 2)}
                  </text>
                </g>
              );
            })}
            {minV < 0 && maxV > 0 ? (
              <line x1={pad.l} y1={yAt(0)} x2={W - pad.r} y2={yAt(0)} stroke="var(--pc-muted)" strokeOpacity="0.55" strokeWidth="1.2" />
            ) : null}
            {xTickIndices.map((ti, idx) => {
              const t = timeline[ti];
              const x = xAt(t);
              const anchor = idx === 0 ? "start" : idx === xTickIndices.length - 1 ? "end" : "middle";
              return (
                <text key={`xt-${ti}`} x={x} y={H - 6} textAnchor={anchor} fill="var(--pc-muted)" fontSize="11">
                  {formatTimeTick(t, hours)}
                </text>
              );
            })}
            {visibleLoaded.map(({ item, disp }) => (
              <path
                key={item.id}
                d={buildSegmentedPath(disp, xAt, yAt, gapBreakSec)}
                fill="none"
                stroke={item.color}
                strokeWidth="2.2"
                strokeLinejoin="round"
                strokeLinecap="round"
              />
            ))}
            {hx !== null ? (
              <line x1={hx} y1={pad.t} x2={hx} y2={pad.t + ch} stroke="var(--pc-text)" strokeOpacity="0.35" strokeDasharray="3 3" />
            ) : null}
            {hx !== null &&
              visibleLoaded.map(({ item, disp }) => {
                const pt = activeTimeSec !== null ? findNearestAtOrBefore(disp, activeTimeSec) : null;
                if (!pt) return null;
                return (
                  <circle
                    key={`dot-${item.id}`}
                    cx={hx}
                    cy={yAt(pt.value)}
                    r="4.5"
                    fill={item.color}
                    stroke="var(--pc-card-bg)"
                    strokeWidth="1.8"
                  />
                );
              })}
          </svg>
        </div>
        {renderDiffSubChart()}
      </>
    );
  }

  // 分格联动模式：每条独立 Y 轴，共享时间十字线
  const GW = 440;
  const GH = 148;
  const gPad = { l: 56, r: 12, t: 12, b: 22 };
  const gCw = GW - gPad.l - gPad.r;
  const gCh = GH - gPad.t - gPad.b;
  const gxAt = (t: number) => gPad.l + ((t - minTime) / timeSpan) * gCw;

  return (
    <>
      {renderReadout()}
      <div className="pair-compare-grid" data-testid="pair-compare-grid">
        {visibleLoaded.map(({ item, eff }) => {
          let minV = Math.min(...eff.map((p) => p.value));
          let maxV = Math.max(...eff.map((p) => p.value));
          const span = Math.max(maxV - minV, 0.15);
          minV -= span * 0.12;
          maxV += span * 0.12;
          const gyAt = (v: number) => gPad.t + ((maxV - v) / (maxV - minV)) * gCh;
          const pt = activeTimeSec !== null ? findNearestAtOrBefore(eff, activeTimeSec) : eff[eff.length - 1];
          const hx = activeTimeSec !== null ? gxAt(activeTimeSec) : null;
          return (
            <div key={item.id} className="pair-compare-grid-item" data-testid={`pair-compare-grid-card-${item.id}`}>
              <div className="pair-compare-grid-head">
                <span className="pair-compare-grid-title">
                  <span className="pair-compare-dot" style={{ background: item.color }} />
                  <span>{formatCompareItemTitle(item)}</span>
                </span>
                <strong style={{ fontFamily: "ui-monospace,monospace" }}>
                  {pt ? formatSignedPct(pt.value, 2) : "缺失"}
                </strong>
              </div>
              <svg
                className="pair-compare-grid-svg"
                viewBox={`0 0 ${GW} ${GH}`}
                aria-label={`${formatCompareItemTitle(item)} 独立纵轴价差图`}
                {...makeHoverHandlers(gPad.l, gCw, GW)}
              >
                {[maxV, (maxV + minV) / 2, minV].map((val, idx) => {
                  const y = gyAt(val);
                  return (
                    <g key={`gt-${idx}`}>
                      <line x1={gPad.l} y1={y} x2={GW - gPad.r} y2={y} stroke="var(--pc-divider)" strokeDasharray="3 3" />
                      <text x={gPad.l - 6} y={y + 4} textAnchor="end" fill="var(--pc-muted)" fontSize="11">
                        {formatSignedPct(val, 2)}
                      </text>
                    </g>
                  );
                })}
                <text x={gPad.l} y={GH - 4} textAnchor="start" fill="var(--pc-muted)" fontSize="11">
                  {formatTimeTick(minTime, hours)}
                </text>
                <text x={GW - gPad.r} y={GH - 4} textAnchor="end" fill="var(--pc-muted)" fontSize="11">
                  {formatTimeTick(maxTime, hours)}
                </text>
                <path
                  d={buildSegmentedPath(eff, gxAt, gyAt, gapBreakSec)}
                  fill="none"
                  stroke={item.color}
                  strokeWidth="2.1"
                  strokeLinejoin="round"
                  strokeLinecap="round"
                />
                {hx !== null ? (
                  <line x1={hx} y1={gPad.t} x2={hx} y2={gPad.t + gCh} stroke="var(--pc-text)" strokeOpacity="0.35" strokeDasharray="3 3" />
                ) : null}
                {hx !== null && pt ? (
                  <circle cx={hx} cy={gyAt(pt.value)} r="4" fill={item.color} stroke="var(--pc-surface)" strokeWidth="1.6" />
                ) : null}
              </svg>
            </div>
          );
        })}
      </div>
    </>
  );
}
