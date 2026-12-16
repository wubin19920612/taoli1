import { Tag, Typography } from "antd";
import { useMemo } from "react";
import type { TriageSpreadHistoryBlock } from "../../api/triage";

interface TriageSpreadChartProps {
  history: TriageSpreadHistoryBlock;
  currentSpreadPct: number | null;
  breakevenPct?: number | null;
  recommendedOpenPct?: number | null;
}

function fmtPct(v: number | null | undefined): string {
  if (typeof v !== "number" || !Number.isFinite(v)) return "—";
  return `${v >= 0 ? "+" : ""}${v.toFixed(2)}%`;
}

function fmtTimeShort(ms: number): string {
  const d = new Date(ms);
  const hh = String(d.getHours()).padStart(2, "0");
  const mm = String(d.getMinutes()).padStart(2, "0");
  return `${hh}:${mm}`;
}

export function TriageSpreadChart({
  history,
  currentSpreadPct,
  breakevenPct = null,
  recommendedOpenPct = null
}: TriageSpreadChartProps) {
  const stats = history.stats ?? {};
  const baseline = history.baseline;
  const p10 = stats.p10 ?? baseline?.p10 ?? null;
  const p50 = stats.p50 ?? baseline?.p50 ?? null;
  const p90 = stats.p90 ?? baseline?.p90 ?? null;
  const curPct = stats.current_percentile ?? baseline?.current_percentile ?? null;
  const sampleCount = stats.sample_count ?? baseline?.sample_count ?? history.points.length;

  const geometry = useMemo(() => {
    const pts = history.points.filter(
      (p): p is [number, number] => Array.isArray(p) && p.length >= 2 && Number.isFinite(p[0]) && Number.isFinite(p[1])
    );
    if (pts.length < 2) return null;

    const width = 560;
    const height = 136;
    const padL = 42;
    const padR = 12;
    const padT = 12;
    const padB = 22;
    const plotW = width - padL - padR;
    const plotH = height - padT - padB;

    const ys = pts.map((p) => p[1]);
    if (typeof currentSpreadPct === "number" && Number.isFinite(currentSpreadPct)) ys.push(currentSpreadPct);
    if (typeof p10 === "number" && Number.isFinite(p10)) ys.push(p10);
    if (typeof p90 === "number" && Number.isFinite(p90)) ys.push(p90);

    let minY = Math.min(...ys);
    let maxY = Math.max(...ys);
    const spanY = Math.max(0.1, maxY - minY);
    minY -= spanY * 0.08;
    maxY += spanY * 0.08;

    const minX = pts[0][0];
    const maxX = Math.max(pts[pts.length - 1][0], minX + 1);
    const mapX = (x: number) => padL + ((x - minX) / (maxX - minX)) * plotW;
    const mapY = (y: number) => padT + (1 - (y - minY) / (maxY - minY)) * plotH;

    const pathD = pts
      .map((p, idx) => `${idx === 0 ? "M" : "L"}${mapX(p[0]).toFixed(1)},${mapY(p[1]).toFixed(1)}`)
      .join(" ");

    const last = pts[pts.length - 1];
    // P2-2 防挤压护栏：Y 轴 domain 绝不纳入 BE / S*，落在可视范围内画虚线，超出范围改用顶/底角标提示
    const inRange = (v: number | null | undefined): v is number =>
      typeof v === "number" && Number.isFinite(v) && v >= minY && v <= maxY;
    const outOfRange = (v: number | null | undefined): "above" | "below" | null => {
      if (typeof v !== "number" || !Number.isFinite(v)) return null;
      if (v > maxY) return "above";
      if (v < minY) return "below";
      return null;
    };
    return {
      width,
      height,
      padL,
      padR,
      padT,
      padB,
      plotW,
      plotH,
      minY,
      maxY,
      minX,
      maxX,
      pathD,
      p10Y: typeof p10 === "number" ? mapY(p10) : null,
      p50Y: typeof p50 === "number" ? mapY(p50) : null,
      p90Y: typeof p90 === "number" ? mapY(p90) : null,
      curY: typeof currentSpreadPct === "number" && Number.isFinite(currentSpreadPct) ? mapY(currentSpreadPct) : null,
      beY: inRange(breakevenPct) ? mapY(breakevenPct) : null,
      beOut: outOfRange(breakevenPct),
      recY: inRange(recommendedOpenPct) ? mapY(recommendedOpenPct) : null,
      recOut: outOfRange(recommendedOpenPct),
      lastX: mapX(last[0]),
      lastY: mapY(last[1])
    };
  }, [history.points, currentSpreadPct, p10, p50, p90, breakevenPct, recommendedOpenPct]);

  const sourceLabel =
    history.source === "local_opportunity_history" || history.source === "opportunity_history"
      ? "本地历史库"
      : history.source === "exchange_light_kline"
        ? "轻量 K 线补齐"
        : history.source === "none" || !history.source
          ? "内存基线"
          : history.source;

  return (
    <div className="triage-spread-chart">
      <div className="triage-history-kpis">
        <span>P10 <strong>{fmtPct(p10)}</strong></span>
        <span>P50 <strong>{fmtPct(p50)}</strong></span>
        <span>P90 <strong>{fmtPct(p90)}</strong></span>
        <span>
          当前分位{" "}
          <strong>{typeof curPct === "number" ? `${curPct.toFixed(0)}%` : "—"}</strong>
        </span>
        <span>样本 <strong>{sampleCount}</strong></span>
        <Tag>{sourceLabel}</Tag>
        {baseline?.new_listing_no_baseline ? <Tag color="orange">新币/基线不足 30m</Tag> : null}
        {geometry?.beOut ? (
          <Tag color="orange">
            BE {fmtPct(breakevenPct)} {geometry.beOut === "above" ? "↑ 超出历史视窗" : "↓ 低于历史视窗"}
          </Tag>
        ) : null}
        {geometry?.recOut ? (
          <Tag color="red">
            S* {fmtPct(recommendedOpenPct)} {geometry.recOut === "above" ? "↑ 超出历史视窗" : "↓ 低于历史视窗"}
          </Tag>
        ) : null}
      </div>

      {geometry ? (
        <svg
          className="triage-sparkline-svg"
          viewBox={`0 0 ${geometry.width} ${geometry.height}`}
          role="img"
          aria-label="历史价差分布曲线"
        >
          {geometry.p10Y !== null && geometry.p90Y !== null ? (
            <rect
              x={geometry.padL}
              y={Math.min(geometry.p10Y, geometry.p90Y)}
              width={geometry.plotW}
              height={Math.max(1, Math.abs(geometry.p10Y - geometry.p90Y))}
              className="triage-sparkline-band"
            />
          ) : null}
          {geometry.p50Y !== null ? (
            <line
              x1={geometry.padL}
              x2={geometry.width - geometry.padR}
              y1={geometry.p50Y}
              y2={geometry.p50Y}
              className="triage-sparkline-p50"
            />
          ) : null}
          {geometry.curY !== null ? (
            <line
              x1={geometry.padL}
              x2={geometry.width - geometry.padR}
              y1={geometry.curY}
              y2={geometry.curY}
              className="triage-sparkline-current"
            />
          ) : null}
          {geometry.beY !== null ? (
            <line
              x1={geometry.padL}
              x2={geometry.width - geometry.padR}
              y1={geometry.beY}
              y2={geometry.beY}
              stroke="#d97706"
              strokeWidth={1.2}
              strokeDasharray="4 3"
            />
          ) : null}
          {geometry.recY !== null ? (
            <line
              x1={geometry.padL}
              x2={geometry.width - geometry.padR}
              y1={geometry.recY}
              y2={geometry.recY}
              stroke="#16a34a"
              strokeWidth={1.4}
              strokeDasharray="5 3"
            />
          ) : null}
          <path d={geometry.pathD} className="triage-sparkline-line" />
          <circle cx={geometry.lastX} cy={geometry.lastY} r={3.5} className="triage-sparkline-dot" />
          <text x={geometry.padL - 4} y={geometry.padT + 4} textAnchor="end" className="triage-sparkline-axis">
            {fmtPct(geometry.maxY)}
          </text>
          <text
            x={geometry.padL - 4}
            y={geometry.height - geometry.padB}
            textAnchor="end"
            className="triage-sparkline-axis"
          >
            {fmtPct(geometry.minY)}
          </text>
          <text x={geometry.padL} y={geometry.height - 6} textAnchor="start" className="triage-sparkline-axis">
            {fmtTimeShort(geometry.minX)}
          </text>
          <text
            x={geometry.width - geometry.padR}
            y={geometry.height - 6}
            textAnchor="end"
            className="triage-sparkline-axis"
          >
            {fmtTimeShort(geometry.maxX)}
          </text>
        </svg>
      ) : (
        <div className="triage-empty-inline">
          <Typography.Text type="secondary">
            {history.error || "暂无足够历史曲线样本，已展示 24h 基线分位"}
          </Typography.Text>
        </div>
      )}
    </div>
  );
}
