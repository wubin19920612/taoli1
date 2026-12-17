import { Card, Segmented, Space, Tag, Typography } from "antd";
import { useMemo, useState } from "react";
import type { TriagePremiumSeries60m, TriageSpreadHistoryBlock } from "../../api/triage";

interface TriageSpreadChartProps {
  history: TriageSpreadHistoryBlock;
  premiumSeries60m?: TriagePremiumSeries60m | null;
  currentSpreadPct: number | null;
  buyExchange: string;
  sellExchange: string;
  buyPremiumPct?: number | null;
  sellPremiumPct?: number | null;
  currentIndexDiffPct?: number | null;
  hours: number;
  onChangeHours: (hours: number) => void;
  routeKey: string;
}

type ChartTab = "prem60" | "hist24";

function isFiniteNum(v: number | null | undefined): v is number {
  return typeof v === "number" && Number.isFinite(v);
}

function fmtPct(v: number | null | undefined, digits = 2): string {
  if (!isFiniteNum(v)) return "—";
  return `${v >= 0 ? "+" : ""}${v.toFixed(digits)}%`;
}

function fmtTimeShort(ms: number): string {
  const d = new Date(ms);
  const hh = String(d.getHours()).padStart(2, "0");
  const mm = String(d.getMinutes()).padStart(2, "0");
  return `${hh}:${mm}`;
}

function buildPolylinePath(
  pts: Array<{ x: number; y: number }>
): string {
  if (pts.length === 0) return "";
  return pts
    .map((p, idx) => `${idx === 0 ? "M" : "L"}${p.x.toFixed(1)},${p.y.toFixed(1)}`)
    .join(" ");
}

export function TriageSpreadChart({
  history,
  premiumSeries60m,
  currentSpreadPct,
  buyExchange,
  sellExchange,
  buyPremiumPct = null,
  sellPremiumPct = null,
  currentIndexDiffPct = null,
  hours,
  onChangeHours,
  routeKey
}: TriageSpreadChartProps) {
  const [manualTab, setManualTab] = useState<{ routeKey: string; tab: ChartTab } | null>(null);

  const prem60Points = useMemo(
    () =>
      (premiumSeries60m?.points ?? []).filter(
        (p) =>
          isFiniteNum(p.ts_ms)
          && (isFiniteNum(p.buy_premium_pct)
            || isFiniteNum(p.sell_premium_pct)
            || isFiniteNum(p.index_diff_pct)
            || isFiniteNum(p.open_spread_pct))
      ),
    [premiumSeries60m]
  );

  const hasPrem60Chart = useMemo(() => {
    let premCount = 0;
    for (const p of prem60Points) {
      if (isFiniteNum(p.buy_premium_pct) || isFiniteNum(p.sell_premium_pct) || isFiniteNum(p.index_diff_pct)) {
        premCount += 1;
      }
    }
    return premCount >= 2;
  }, [prem60Points]);

  const activeTab: ChartTab =
    manualTab && manualTab.routeKey === routeKey
      ? manualTab.tab
      : hasPrem60Chart
        ? "prem60"
        : "hist24";

  const stats = history.stats ?? {};
  const baseline = history.baseline;
  const minVal = stats.min ?? baseline?.min ?? null;
  const p10 = stats.p10 ?? baseline?.p10 ?? null;
  const p25 = stats.p25 ?? null;
  const p50 = stats.p50 ?? baseline?.p50 ?? null;
  const p75 = stats.p75 ?? null;
  const p90 = stats.p90 ?? baseline?.p90 ?? null;
  const p95 = stats.p95 ?? null;
  const maxVal = stats.max ?? baseline?.max ?? null;
  const curPct = stats.current_percentile ?? baseline?.current_percentile ?? null;
  const sampleCount = stats.sample_count ?? baseline?.sample_count ?? history.points.length;

  const latestBuyPrem =
    isFiniteNum(buyPremiumPct)
      ? buyPremiumPct
      : prem60Points[prem60Points.length - 1]?.buy_premium_pct ?? null;
  const latestSellPrem =
    isFiniteNum(sellPremiumPct)
      ? sellPremiumPct
      : prem60Points[prem60Points.length - 1]?.sell_premium_pct ?? null;

  const hotBadge = useMemo<{ text: string; color: string } | null>(() => {
    const maxIdx = premiumSeries60m?.max_abs_index_diff_60m_pct ?? null;
    if (isFiniteNum(maxIdx) && maxIdx >= 0.5) {
      const signVal = isFiniteNum(currentIndexDiffPct) ? currentIndexDiffPct : maxIdx;
      return { text: `指数分化 ${fmtPct(signVal)}`, color: "red" };
    }
    const legMoves: Array<{ delta: number; cur: number | null; span: number }> = [];
    if (isFiniteNum(premiumSeries60m?.buy_delta_15m_pct)) {
      legMoves.push({
        delta: premiumSeries60m.buy_delta_15m_pct,
        cur: latestBuyPrem,
        span: premiumSeries60m.buy_delta_span_min ?? 15
      });
    }
    if (isFiniteNum(premiumSeries60m?.sell_delta_15m_pct)) {
      legMoves.push({
        delta: premiumSeries60m.sell_delta_15m_pct,
        cur: latestSellPrem,
        span: premiumSeries60m.sell_delta_span_min ?? 15
      });
    }
    legMoves.sort((a, b) => Math.abs(b.delta) - Math.abs(a.delta));
    const topMove = legMoves[0];
    if (topMove && Math.abs(topMove.delta) >= 1.5) {
      // 以当前绝对值与回溯前绝对值对比判断急收/骤扩，正溢价与负贴水两象限语义完全一致
      const isCollapsing = isFiniteNum(topMove.cur)
        ? Math.abs(topMove.cur) < Math.abs(topMove.cur - topMove.delta) - 0.15
        : topMove.delta > 0;
      return {
        text: `${topMove.span}m 溢价${isCollapsing ? "急收" : "骤扩"} ${fmtPct(topMove.delta, 1)}`,
        color: isCollapsing ? "green" : "orange"
      };
    }
    const maxPeak = [premiumSeries60m?.buy_peak_60m_pct, premiumSeries60m?.sell_peak_60m_pct]
      .filter(isFiniteNum)
      .sort((a, b) => Math.abs(b) - Math.abs(a))[0];
    if (isFiniteNum(maxPeak) && Math.abs(maxPeak) >= 5.0) {
      return { text: maxPeak < 0 ? "60m 持续深贴水" : "60m 持续高溢价", color: "red" };
    }
    return null;
  }, [premiumSeries60m, currentIndexDiffPct, latestBuyPrem, latestSellPrem]);

  // 60m 同轴双图几何
  const prem60Geometry = useMemo(() => {
    if (!hasPrem60Chart || prem60Points.length < 2) return null;
    const W = 520;
    const padL = 48;
    const padR = 14;
    const plotW = W - padL - padR;

    const minTs = prem60Points[0].ts_ms;
    const maxTs = Math.max(prem60Points[prem60Points.length - 1].ts_ms, minTs + 60_000);
    const mapX = (ts: number) => padL + ((ts - minTs) / (maxTs - minTs)) * plotW;

    // 上图：买腿溢价 / 卖腿溢价 / 两所指数差
    const H1 = 112;
    const padT1 = 14;
    const padB1 = 16;
    const plotH1 = H1 - padT1 - padB1;
    const premYs: number[] = [0];
    for (const p of prem60Points) {
      if (isFiniteNum(p.buy_premium_pct)) premYs.push(p.buy_premium_pct);
      if (isFiniteNum(p.sell_premium_pct)) premYs.push(p.sell_premium_pct);
      if (isFiniteNum(p.index_diff_pct)) premYs.push(p.index_diff_pct);
    }
    let minY1 = Math.min(...premYs);
    let maxY1 = Math.max(...premYs);
    const spanY1 = Math.max(0.4, maxY1 - minY1);
    minY1 -= spanY1 * 0.12;
    maxY1 += spanY1 * 0.12;
    const mapY1 = (v: number) => padT1 + (1 - (v - minY1) / (maxY1 - minY1)) * plotH1;

    const buyPts = prem60Points
      .filter((p) => isFiniteNum(p.buy_premium_pct))
      .map((p) => ({ x: mapX(p.ts_ms), y: mapY1(p.buy_premium_pct!) }));
    const sellPts = prem60Points
      .filter((p) => isFiniteNum(p.sell_premium_pct))
      .map((p) => ({ x: mapX(p.ts_ms), y: mapY1(p.sell_premium_pct!) }));
    const idxPts = prem60Points
      .filter((p) => isFiniteNum(p.index_diff_pct))
      .map((p) => ({ x: mapX(p.ts_ms), y: mapY1(p.index_diff_pct!) }));

    // 下图：同期两所合约价差（严格共享 mapX 时间轴）
    const H2 = 84;
    const padT2 = 10;
    const padB2 = 18;
    const plotH2 = H2 - padT2 - padB2;
    const spreadRaw = prem60Points.filter((p) => isFiniteNum(p.open_spread_pct));
    let spreadSection: {
      minY: number;
      maxY: number;
      pathD: string;
      lastX: number;
      lastY: number;
    } | null = null;
    if (spreadRaw.length >= 2) {
      const sYs = spreadRaw.map((p) => p.open_spread_pct!);
      let minY2 = Math.min(...sYs);
      let maxY2 = Math.max(...sYs);
      const spanY2 = Math.max(0.2, maxY2 - minY2);
      minY2 -= spanY2 * 0.12;
      maxY2 += spanY2 * 0.12;
      const mapY2 = (v: number) => padT2 + (1 - (v - minY2) / (maxY2 - minY2)) * plotH2;
      const spPts = spreadRaw.map((p) => ({ x: mapX(p.ts_ms), y: mapY2(p.open_spread_pct!) }));
      const last = spPts[spPts.length - 1];
      spreadSection = {
        minY: minY2,
        maxY: maxY2,
        pathD: buildPolylinePath(spPts),
        lastX: last.x,
        lastY: last.y
      };
    }

    return {
      W,
      H1,
      H2,
      padL,
      padR,
      padT1,
      padB1,
      padT2,
      padB2,
      minTs,
      midTs: Math.round((minTs + maxTs) / 2),
      maxTs,
      minY1,
      maxY1,
      zeroY1: mapY1(0),
      buyPath: buildPolylinePath(buyPts),
      sellPath: buildPolylinePath(sellPts),
      idxPath: buildPolylinePath(idxPts),
      buyLast: buyPts[buyPts.length - 1] ?? null,
      sellLast: sellPts[sellPts.length - 1] ?? null,
      spreadSection
    };
  }, [hasPrem60Chart, prem60Points]);

  // 24h 价差分布几何（已移除 BE / S* 参考线）
  const hist24Geometry = useMemo(() => {
    const pts = history.points.filter(
      (p): p is [number, number] => Array.isArray(p) && p.length >= 2 && Number.isFinite(p[0]) && Number.isFinite(p[1])
    );
    if (pts.length < 2) return null;

    const width = 520;
    const height = 156;
    const padL = 48;
    const padR = 14;
    const padT = 16;
    const padB = 22;
    const plotW = width - padL - padR;
    const plotH = height - padT - padB;

    const ys = pts.map((p) => p[1]);
    if (isFiniteNum(currentSpreadPct)) ys.push(currentSpreadPct);
    if (isFiniteNum(p10)) ys.push(p10);
    if (isFiniteNum(p50)) ys.push(p50);
    if (isFiniteNum(p90)) ys.push(p90);

    let minY = Math.min(...ys);
    let maxY = Math.max(...ys);
    const spanY = Math.max(0.15, maxY - minY);
    minY -= spanY * 0.1;
    maxY += spanY * 0.1;

    const minX = pts[0][0];
    const maxX = Math.max(pts[pts.length - 1][0], minX + 1);
    const mapX = (x: number) => padL + ((x - minX) / (maxX - minX)) * plotW;
    const mapY = (y: number) => padT + (1 - (y - minY) / (maxY - minY)) * plotH;

    const pathD = pts
      .map((p, idx) => `${idx === 0 ? "M" : "L"}${mapX(p[0]).toFixed(1)},${mapY(p[1]).toFixed(1)}`)
      .join(" ");

    const last = pts[pts.length - 1];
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
      p10Y: isFiniteNum(p10) ? mapY(p10) : null,
      p50Y: isFiniteNum(p50) ? mapY(p50) : null,
      p90Y: isFiniteNum(p90) ? mapY(p90) : null,
      curY: isFiniteNum(currentSpreadPct) ? mapY(currentSpreadPct) : null,
      lastX: mapX(last[0]),
      lastY: mapY(last[1])
    };
  }, [history.points, currentSpreadPct, p10, p50, p90]);

  const sourceLabel =
    history.source === "local_opportunity_history" || history.source === "opportunity_history"
      ? "本地历史库"
      : history.source === "exchange_light_kline"
        ? "轻量 K 线补齐"
        : history.source === "none" || !history.source
          ? "内存基线"
          : history.source;

  const maxAbsIdx60 = premiumSeries60m?.max_abs_index_diff_60m_pct ?? null;

  const lagCaption = useMemo(() => {
    if (isFiniteNum(maxAbsIdx60) && maxAbsIdx60 >= 0.5) {
      return "两所指数已出现分化，留意合约是否跟随滞后";
    }
    const maxDelta = [premiumSeries60m?.buy_delta_15m_pct, premiumSeries60m?.sell_delta_15m_pct]
      .filter(isFiniteNum)
      .sort((a, b) => Math.abs(b) - Math.abs(a))[0];
    if (isFiniteNum(maxDelta) && Math.abs(maxDelta) >= 1.5) {
      return "近 15m 溢价剧烈波动，对比下图合约价差跟随变化";
    }
    return "近 60m 两所合约价差同期走势";
  }, [maxAbsIdx60, premiumSeries60m]);

  return (
    <Card
      className="triage-block-card"
      size="small"
      title={
        <Space size={6} wrap>
          <span>溢价联动与历史价差</span>
          {hotBadge ? <Tag color={hotBadge.color}>{hotBadge.text}</Tag> : null}
        </Space>
      }
      extra={
        <Segmented
          size="small"
          value={activeTab}
          onChange={(v) => setManualTab({ routeKey, tab: v as ChartTab })}
          options={[
            { label: "60m 溢价联动", value: "prem60" },
            { label: `${hours}h 价差分布`, value: "hist24" }
          ]}
        />
      }
    >
      <div className="triage-spread-chart">
        {activeTab === "prem60" ? (
          <>
            <div className="triage-history-kpis">
              <span>
                买腿 {buyExchange} 60m{" "}
                <strong>
                  {isFiniteNum(premiumSeries60m?.buy_peak_60m_pct)
                    ? `峰 ${fmtPct(premiumSeries60m?.buy_peak_60m_pct, 1)} → 现 ${fmtPct(latestBuyPrem, 1)}`
                    : `现 ${fmtPct(latestBuyPrem, 1)}`}
                </strong>
              </span>
              <span>
                卖腿 {sellExchange} 60m{" "}
                <strong>
                  {isFiniteNum(premiumSeries60m?.sell_peak_60m_pct)
                    ? `峰 ${fmtPct(premiumSeries60m?.sell_peak_60m_pct, 1)} → 现 ${fmtPct(latestSellPrem, 1)}`
                    : `现 ${fmtPct(latestSellPrem, 1)}`}
                </strong>
              </span>
              <span>
                两所指数差{" "}
                <strong>
                  {isFiniteNum(maxAbsIdx60)
                    ? maxAbsIdx60 < 0.05
                      ? "全程 < 0.05%"
                      : `最大 ${maxAbsIdx60.toFixed(2)}%${isFiniteNum(currentIndexDiffPct) ? ` · 现 ${fmtPct(currentIndexDiffPct)}` : ""}`
                    : isFiniteNum(currentIndexDiffPct)
                      ? `现 ${fmtPct(currentIndexDiffPct)}`
                      : "—"}
                </strong>
              </span>
            </div>

            {prem60Geometry ? (
              <div className="triage-prem60-box">
                <div className="triage-prem60-head">
                  <strong>① 近 60m 两所溢价 &amp; 指数差</strong>
                  <div className="triage-prem60-legend">
                    <span>
                      <i className="triage-legend-line is-buy" />
                      买腿溢价
                    </span>
                    <span>
                      <i className="triage-legend-line is-sell" />
                      卖腿溢价
                    </span>
                    <span>
                      <i className="triage-legend-line is-idx" />
                      两所指数差
                    </span>
                  </div>
                </div>
                <svg
                  className="triage-prem60-svg"
                  viewBox={`0 0 ${prem60Geometry.W} ${prem60Geometry.H1}`}
                  role="img"
                  aria-label="近 60 分钟两所溢价与指数差曲线"
                >
                  <line
                    x1={prem60Geometry.padL}
                    x2={prem60Geometry.W - prem60Geometry.padR}
                    y1={prem60Geometry.zeroY1}
                    y2={prem60Geometry.zeroY1}
                    className="triage-sparkline-grid"
                  />
                  <text
                    x={prem60Geometry.padL - 4}
                    y={prem60Geometry.padT1 + 4}
                    textAnchor="end"
                    className="triage-sparkline-axis"
                  >
                    {fmtPct(prem60Geometry.maxY1, 1)}
                  </text>
                  <text
                    x={prem60Geometry.padL - 4}
                    y={prem60Geometry.H1 - prem60Geometry.padB1 + 4}
                    textAnchor="end"
                    className="triage-sparkline-axis"
                  >
                    {fmtPct(prem60Geometry.minY1, 1)}
                  </text>
                  {prem60Geometry.idxPath ? (
                    <path d={prem60Geometry.idxPath} className="triage-prem-idx-line" />
                  ) : null}
                  {prem60Geometry.buyPath ? (
                    <path d={prem60Geometry.buyPath} className="triage-prem-buy-line" />
                  ) : null}
                  {prem60Geometry.sellPath ? (
                    <path d={prem60Geometry.sellPath} className="triage-prem-sell-line" />
                  ) : null}
                  {prem60Geometry.buyLast ? (
                    <circle
                      cx={prem60Geometry.buyLast.x}
                      cy={prem60Geometry.buyLast.y}
                      r={3}
                      className="triage-prem-buy-dot"
                    />
                  ) : null}
                  {prem60Geometry.sellLast ? (
                    <circle
                      cx={prem60Geometry.sellLast.x}
                      cy={prem60Geometry.sellLast.y}
                      r={3}
                      className="triage-prem-sell-dot"
                    />
                  ) : null}
                </svg>

                <div className="triage-prem60-subhead">
                  <strong>② 同期两所合约价差</strong>
                  <Typography.Text type="secondary" style={{ fontSize: 11 }}>
                    {lagCaption}
                  </Typography.Text>
                </div>
                {prem60Geometry.spreadSection ? (
                  <svg
                    className="triage-prem60-spread-svg"
                    viewBox={`0 0 ${prem60Geometry.W} ${prem60Geometry.H2}`}
                    role="img"
                    aria-label="同期两所合约价差曲线"
                  >
                    <line
                      x1={prem60Geometry.padL}
                      x2={prem60Geometry.W - prem60Geometry.padR}
                      y1={prem60Geometry.H2 - prem60Geometry.padB2}
                      y2={prem60Geometry.H2 - prem60Geometry.padB2}
                      className="triage-sparkline-grid"
                    />
                    <text
                      x={prem60Geometry.padL - 4}
                      y={prem60Geometry.padT2 + 6}
                      textAnchor="end"
                      className="triage-sparkline-axis"
                    >
                      {fmtPct(prem60Geometry.spreadSection.maxY, 1)}
                    </text>
                    <text
                      x={prem60Geometry.padL - 4}
                      y={prem60Geometry.H2 - prem60Geometry.padB2 + 2}
                      textAnchor="end"
                      className="triage-sparkline-axis"
                    >
                      {fmtPct(prem60Geometry.spreadSection.minY, 1)}
                    </text>
                    <text
                      x={prem60Geometry.padL}
                      y={prem60Geometry.H2 - 3}
                      textAnchor="start"
                      className="triage-sparkline-axis"
                    >
                      {fmtTimeShort(prem60Geometry.minTs)}
                    </text>
                    <text
                      x={(prem60Geometry.padL + prem60Geometry.W - prem60Geometry.padR) / 2}
                      y={prem60Geometry.H2 - 3}
                      textAnchor="middle"
                      className="triage-sparkline-axis"
                    >
                      {fmtTimeShort(prem60Geometry.midTs)}
                    </text>
                    <text
                      x={prem60Geometry.W - prem60Geometry.padR}
                      y={prem60Geometry.H2 - 3}
                      textAnchor="end"
                      className="triage-sparkline-axis"
                    >
                      现在
                    </text>
                    <path d={prem60Geometry.spreadSection.pathD} className="triage-sparkline-line" />
                    <circle
                      cx={prem60Geometry.spreadSection.lastX}
                      cy={prem60Geometry.spreadSection.lastY}
                      r={3.5}
                      className="triage-sparkline-dot"
                    />
                  </svg>
                ) : (
                  <div className="triage-empty-inline">
                    <Typography.Text type="secondary">近 60m 合约价差样本较少，可切右侧查看 {hours}h 价差分布</Typography.Text>
                  </div>
                )}
              </div>
            ) : (
              <div className="triage-empty-inline">
                <Typography.Text type="secondary">
                  正在累积近 60 分钟溢价轨迹样本（系统启动后约 2 分钟起自动成图），可先切换查看「{hours}h 价差分布」
                </Typography.Text>
              </div>
            )}
          </>
        ) : (
          <>
            <div className="triage-hist24-toolbar">
              <Space size={6} wrap>
                <Tag style={{ marginInlineEnd: 0 }}>{sourceLabel}</Tag>
                <Typography.Text type="secondary" className="triage-mono" style={{ fontSize: 12 }}>
                  样本 {sampleCount}
                  {isFiniteNum(curPct) ? ` · 当前处于 ${curPct.toFixed(0)}% 分位` : ""}
                </Typography.Text>
                {baseline?.new_listing_no_baseline ? <Tag color="orange">新币/样本不足</Tag> : null}
              </Space>
              <Segmented
                size="small"
                value={hours}
                onChange={(v) => onChangeHours(Number(v))}
                options={[
                  { label: "6h", value: 6 },
                  { label: "24h", value: 24 },
                  { label: "72h", value: 72 }
                ]}
              />
            </div>

            <div className="triage-history-kpis" data-testid="triage-hist-quantiles">
              <span>最低 <strong>{fmtPct(minVal)}</strong></span>
              <span>25%分位 <strong>{fmtPct(p25)}</strong></span>
              <span>中位数(P50) <strong>{fmtPct(p50)}</strong></span>
              <span>75%分位 <strong>{fmtPct(p75)}</strong></span>
              <span>90%分位 <strong>{fmtPct(p90)}</strong></span>
              <span>95%分位 <strong>{fmtPct(p95)}</strong></span>
              <span>最高 <strong>{fmtPct(maxVal)}</strong></span>
            </div>

            {hist24Geometry ? (
              <svg
                className="triage-sparkline-svg"
                viewBox={`0 0 ${hist24Geometry.width} ${hist24Geometry.height}`}
                role="img"
                aria-label="历史价差分布曲线"
              >
                {hist24Geometry.p10Y !== null && hist24Geometry.p90Y !== null ? (
                  <rect
                    x={hist24Geometry.padL}
                    y={Math.min(hist24Geometry.p10Y, hist24Geometry.p90Y)}
                    width={hist24Geometry.plotW}
                    height={Math.max(1, Math.abs(hist24Geometry.p10Y - hist24Geometry.p90Y))}
                    className="triage-sparkline-band"
                  />
                ) : null}
                {hist24Geometry.p50Y !== null ? (
                  <>
                    <line
                      x1={hist24Geometry.padL}
                      x2={hist24Geometry.width - hist24Geometry.padR}
                      y1={hist24Geometry.p50Y}
                      y2={hist24Geometry.p50Y}
                      className="triage-sparkline-p50"
                    />
                    <text
                      x={hist24Geometry.width - hist24Geometry.padR - 2}
                      y={Math.max(hist24Geometry.padT + 10, hist24Geometry.p50Y - 4)}
                      textAnchor="end"
                      className="triage-sparkline-axis"
                    >
                      中位 {fmtPct(p50)}
                    </text>
                  </>
                ) : null}
                {hist24Geometry.curY !== null ? (
                  <>
                    <line
                      x1={hist24Geometry.padL}
                      x2={hist24Geometry.width - hist24Geometry.padR}
                      y1={hist24Geometry.curY}
                      y2={hist24Geometry.curY}
                      className="triage-sparkline-current"
                    />
                    <text
                      x={hist24Geometry.padL + 6}
                      y={Math.max(hist24Geometry.padT + 10, hist24Geometry.curY - 4)}
                      textAnchor="start"
                      className="triage-sparkline-cur-label"
                    >
                      当前 {fmtPct(currentSpreadPct)}
                    </text>
                  </>
                ) : null}
                <path d={hist24Geometry.pathD} className="triage-sparkline-line" />
                <circle cx={hist24Geometry.lastX} cy={hist24Geometry.lastY} r={3.5} className="triage-sparkline-dot" />
                <text
                  x={hist24Geometry.padL - 4}
                  y={hist24Geometry.padT + 4}
                  textAnchor="end"
                  className="triage-sparkline-axis"
                >
                  {fmtPct(hist24Geometry.maxY, 1)}
                </text>
                <text
                  x={hist24Geometry.padL - 4}
                  y={hist24Geometry.height - hist24Geometry.padB}
                  textAnchor="end"
                  className="triage-sparkline-axis"
                >
                  {fmtPct(hist24Geometry.minY, 1)}
                </text>
                <text
                  x={hist24Geometry.padL}
                  y={hist24Geometry.height - 6}
                  textAnchor="start"
                  className="triage-sparkline-axis"
                >
                  {fmtTimeShort(hist24Geometry.minX)}
                </text>
                <text
                  x={hist24Geometry.width - hist24Geometry.padR}
                  y={hist24Geometry.height - 6}
                  textAnchor="end"
                  className="triage-sparkline-axis"
                >
                  {fmtTimeShort(hist24Geometry.maxX)}
                </text>
              </svg>
            ) : (
              <div className="triage-empty-inline">
                <Typography.Text type="secondary">
                  {history.error || "暂无足够历史曲线样本，已展示现有历史分位"}
                </Typography.Text>
              </div>
            )}
          </>
        )}
      </div>
    </Card>
  );
}
