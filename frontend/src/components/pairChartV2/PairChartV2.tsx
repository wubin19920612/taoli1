import type { TemplateLines } from "../pairTemplate/recommend";
import type { AutoscaleInfo, IRange } from "lightweight-charts";
import { Button, InputNumber, Popover, Switch, Tag, Tooltip, Typography } from "antd";
import dayjs from "dayjs";
import { useEffect, useMemo, useRef, useState } from "react";
import {
  BaselineSeries, ColorType, CrosshairMode, HistogramSeries, LineSeries, LineStyle, LineType, TickMarkType,
  createChart, createSeriesMarkers,
  type IChartApi, type ISeriesApi, type ISeriesMarkersPluginApi, type SeriesMarker, type Time
} from "lightweight-charts";
import type { PairSpreadPoint, PairSpreadQueryResult, PairSpreadRealtimeFundingPoint } from "../../api/types";
import { formatPriceRatio } from "../../utils/pairRatio";
import { startAdaptivePoll } from "../../utils/pageVisibility";
import {
  chartData, compactLegLabel, exactAt, fundingSourceLabel, isFiniteNumber, latestAt, latestWithin, legPremiumPlainText, MAX_CHART_HOURS,
  priceFormatFor, readoutVerdict, spreadTurningPoints, thresholdMetric, utcSeconds,
  type PremiumCompareInput, type ValuePoint
} from "./data";
import {
  readExpandLegPremiums, readShowPremiumDiff, readShowTurningPoints, readSplitFundingRates, readThresholds,
  writeExpandLegPremiums, writeShowPremiumDiff, writeShowTurningPoints, writeSplitFundingRates, writeThresholds, type Thresholds
} from "./storage";
import { useRangeSelection } from "./useRangeSelection";
import "./pairChartV2.css";

export type PairChartV2Controls = {
  loading: boolean;
  onSwap: () => void;
  onLoadHours: (hours: number) => void;
  premiumEnabled?: boolean;
  premiumLoading?: boolean;
  premiumSupported?: boolean;
  premiumCompare?: PremiumCompareInput | null;
  onTogglePremium?: (enabled: boolean) => void;
  fundingRecordSamples?: PairSpreadRealtimeFundingPoint[];
  fundingRecordWatched?: boolean;
};
type Props = PairChartV2Controls & {
  templateLines?: TemplateLines | null;
  result: PairSpreadQueryResult | null;
  points: PairSpreadPoint[];
  labels: [string, string];
  onRangeSelect: (start: number, end: number) => void;
  onRangeClear: () => void;
};
type Series = {
  spread: ISeriesApi<"Line">;
  left: ISeriesApi<"Line">;
  right: ISeriesApi<"Line">;
  leftFunding: ISeriesApi<"Line">;
  rightFunding: ISeriesApi<"Line">;
  settlements: ISeriesApi<"Histogram">;
  netFunding: ISeriesApi<"Baseline">;
  indexBaseline: ISeriesApi<"Line">;
  leftPremium?: ISeriesApi<"Line">;
  rightPremium?: ISeriesApi<"Line">;
};
const percent = (value: number | null | undefined) => isFiniteNumber(value) ? `${value.toFixed(4)}%` : "—";
const signedPercent = (value: number | null | undefined, digits = 4) => {
  if (!isFiniteNumber(value)) return "—";
  const rounded = Number(value.toFixed(digits));
  const normalized = Object.is(rounded, -0) || rounded === 0 ? 0 : rounded;
  return `${normalized >= 0 ? "+" : ""}${normalized.toFixed(digits)}%`;
};
const localDate = (time: Time) => typeof time === "number" ? dayjs.unix(time) : dayjs(typeof time === "string" ? time : `${time.year}-${time.month}-${time.day}`);
const localTime = (time: Time) => localDate(time).format("YYYY-MM-DD HH:mm:ss");
const tickTime = (time: Time, type: TickMarkType) => localDate(time).format(
  type === TickMarkType.Year ? "YYYY" : type === TickMarkType.Month ? "YYYY-MM" : type === TickMarkType.DayOfMonth ? "MM-DD" : type === TickMarkType.TimeWithSeconds ? "HH:mm:ss" : "HH:mm"
);
const colors = {
  spread: "#1D9E75",
  left: "#0891b2",
  right: "#ea580c",
  thresholds: "#D99520",
  baseline: "#64748b",
  fundingPos: "#22c55e",
  fundingNeg: "#ef4444"
};

function QuoteAge({ label, age }: { label: string; age?: number | null }) {
  return <Tag color={!isFiniteNumber(age) || age < 0 ? undefined : age <= 2000 ? "green" : age <= 10000 ? "gold" : "red"}>
    {label} {isFiniteNumber(age) && age >= 0 ? `${(age / 1000).toFixed(1)}s` : "时效未知"}
  </Tag>;
}

function FundingSummary({
  result,
  data,
  splitRates,
  showPremiumPane,
  fundingRecordWatched
}: {
  result: Props["result"];
  data: ReturnType<typeof chartData>;
  splitRates: boolean;
  showPremiumPane: boolean;
  fundingRecordWatched?: boolean;
}) {
  const [now, setNow] = useState(Date.now);
  useEffect(() => startAdaptivePoll(() => setNow(Date.now()), {
    activeMs: 1000,
    blurredMs: 5000,
    focusCatchupMinAgeMs: 1000,
    refreshOnVisible: true,
  }), []);
  const latestNet = data.netFunding[data.netFunding.length - 1];
  const netUnitSuffix = data.netFundingUnit === "%/h" ? "/h" : "";
  return <div className="pair-v2-funding-summary">
    <strong>资金费率 / 净结算（多左空右）</strong>
    {latestNet ? (
      <span className={latestNet.value >= 0 ? "pair-v2-funding-pill-pos" : "pair-v2-funding-pill-neg"}>
        净费率 {signedPercent(latestNet.value)}{netUnitSuffix}（{latestNet.value >= 0 ? "收息" : "付息"}）
      </span>
    ) : null}
    {data.mixedFundingIntervals ? (
      <Tag color="gold">异周期已折算 %/h（左 {data.leftIntervalHours}h / 右 {data.rightIntervalHours}h）</Tag>
    ) : null}
    {(["leg1", "leg2"] as const).map((leg, index) => {
      const current = result?.current?.[leg];
      const isSpot = index === 0 ? data.leftIsSpot : data.rightIsSpot;
      const rates = index === 0 ? data.leftFunding : data.rightFunding;
      const latest = isSpot ? 0 : (isFiniteNumber(current?.funding_rate_pct) ? current.funding_rate_pct : rates[rates.length - 1]?.value);
      const iv = index === 0 ? data.leftIntervalHours : data.rightIntervalHours;
      const next = current?.funding_next_time ? utcSeconds(current.funding_next_time) : null;
      const remaining = next === null ? null : Math.ceil(next - now / 1000);
      const countdown = remaining !== null && remaining >= 0
        ? `${Math.floor(remaining / 3600)}:${String(Math.floor(remaining % 3600 / 60)).padStart(2, "0")}:${String(remaining % 60).padStart(2, "0")}` : null;
      return <span key={leg} style={{ color: index === 0 ? colors.left : colors.right }}>
        {index === 0 ? "左" : "右"} {compactLegLabel(result?.[leg], result?.[index === 0 ? "leg2" : "leg1"])} {isSpot ? "现货 0%" : percent(latest)}
        {iv ? ` / ${iv}h` : ""}
        {countdown !== null ? ` · 下次结算 ${countdown}` : ""}
      </span>;
    })}
    {showPremiumPane ? <span>中区：溢价指数（0% = 现货价，上方溢价 / 下方贴水）</span> : null}
    <span>
      {splitRates
        ? "柱：已结算净费率；线：实时费率，不足两点时接历史阶梯"
        : `下区：绿=拿单收息 / 红=拿单付息${fundingRecordWatched ? "（已接入分钟记录）" : ""}`}
    </span>
  </div>;
}

function chartThemeOptions(dark: boolean) {
  return dark
    ? {
      layout: { background: { type: ColorType.Solid, color: "#111a2e" }, textColor: "#94a3b8", panes: { enableResize: false } },
      grid: { vertLines: { color: "rgba(148, 163, 184, 0.08)" }, horzLines: { color: "rgba(148, 163, 184, 0.12)" } },
      leftPriceScale: { borderColor: "rgba(148, 163, 184, 0.18)" },
      rightPriceScale: { visible: true, borderColor: "rgba(148, 163, 184, 0.18)" },
      timeScale: { timeVisible: true, secondsVisible: true, tickMarkFormatter: tickTime, borderColor: "rgba(148, 163, 184, 0.18)" }
    }
    : {
      layout: { background: { type: ColorType.Solid, color: "#ffffff" }, textColor: "#64748b", panes: { enableResize: false } },
      grid: { vertLines: { color: "#f1f5f9" }, horzLines: { color: "#e2e8f0" } },
      leftPriceScale: { borderColor: "#e2e8f0" },
      rightPriceScale: { visible: true, borderColor: "#e2e8f0" },
      timeScale: { timeVisible: true, secondsVisible: true, tickMarkFormatter: tickTime, borderColor: "#e2e8f0" }
    };
}

export function PairChartV2({
  templateLines,
  result,
  points,
  labels,
  loading,
  onSwap,
  onLoadHours,
  onRangeSelect,
  onRangeClear,
  premiumEnabled = false,
  premiumLoading = false,
  premiumSupported = false,
  premiumCompare = null,
  onTogglePremium,
  fundingRecordSamples,
  fundingRecordWatched = false
}: Props) {
  const host = useRef<HTMLDivElement>(null);
  const chartRef = useRef<IChartApi | null>(null);
  const seriesRef = useRef<Series | null>(null);
  const markersRef = useRef<ISeriesMarkersPluginApi<Time> | null>(null);
  const fitted = useRef(false);
  const hasCreatedChartRef = useRef(false);
  const pendingVisibleRangeRef = useRef<IRange<Time> | null>(null);
  const [chartEpoch, setChartEpoch] = useState(0);
  const [thresholds, setThresholds] = useState(readThresholds);
  const [visible, setVisible] = useState({ spread: true, thresholds: true });
  const [priceOverride, setPriceOverride] = useState<{ left?: boolean; right?: boolean }>({});
  const [splitRates, setSplitRates] = useState(readSplitFundingRates);
  const [showBaseline, setShowBaseline] = useState(readShowPremiumDiff);
  const [expandLegPremiums, setExpandLegPremiums] = useState(readExpandLegPremiums);
  const [showTurningPoints, setShowTurningPoints] = useState(readShowTurningPoints);
  const [rangeMode, setRangeMode] = useState(false);
  const [hoverTime, setHoverTime] = useState<number | null>(null);

  const data = useMemo(
    () => chartData(result, points, { premiumCompare: premiumEnabled ? premiumCompare : null, fundingRecordSamples }),
    [result, points, premiumEnabled, premiumCompare, fundingRecordSamples]
  );
  const ratioMode = data.ratioMode;
  const metric = ratioMode ? formatPriceRatio : percent;
  const title = ratioMode ? "价格比值曲线（左 ÷ 右）" : "价差曲线";
  const atHistoryCap = (result?.hours ?? 0) >= MAX_CHART_HOURS;
  const hasPremiumData = data.leftPremium.length > 0 || data.rightPremium.length > 0;
  const hasBaselineData = Boolean(premiumEnabled && !ratioMode && data.canOverlayPremiumDiff && data.indexBaseline.length > 0);
  const showBaselineLine = Boolean(hasBaselineData && showBaseline);
  const showPremiumPane = Boolean(premiumEnabled && !ratioMode && expandLegPremiums && hasPremiumData);
  const paneMode: "2pane" | "3pane" = showPremiumPane ? "3pane" : "2pane";
  const hidePricesByDefault = showBaselineLine || showPremiumPane;
  // 开启回归底线或两腿溢价时默认隐藏价格 A/B，让上区只留「绿实线价差 vs 灰虚线回归底线」清晰对比；点图例随时可开
  const leftPriceVisible = priceOverride.left ?? !hidePricesByDefault;
  const rightPriceVisible = priceOverride.right ?? !hidePricesByDefault;
  const effectiveVisible = {
    spread: visible.spread,
    left: leftPriceVisible,
    right: rightPriceVisible,
    thresholds: visible.thresholds
  };

  // 模式切换时清零手动价格覆写，避免旧模式残留状态覆盖新模式默认显隐
  useEffect(() => {
    setPriceOverride({});
  }, [hidePricesByDefault]);

  useEffect(() => {
    if (!host.current) return;
    const isDark = () => typeof document !== "undefined" && document.documentElement.classList.contains("taoli-theme-dark");
    const chart = createChart(host.current, {
      autoSize: true,
      ...chartThemeOptions(isDark()),
      localization: { timeFormatter: localTime }, crosshair: { mode: CrosshairMode.Normal }
    });
    chartRef.current = chart;
    const observer = typeof MutationObserver !== "undefined" && typeof document !== "undefined"
      ? new MutationObserver(() => {
        chart.applyOptions(chartThemeOptions(isDark()));
      })
      : null;
    if (observer && typeof document !== "undefined") {
      observer.observe(document.documentElement, { attributes: true, attributeFilter: ["class"] });
    }
    const line = (color: string, priceScaleId: string, paneIndex = 0) => chart.addSeries(LineSeries, {
      color, priceScaleId, lineWidth: 1, lastValueVisible: true, priceLineVisible: false
    }, paneIndex);
    const fundingPaneIndex = paneMode === "3pane" ? 2 : 1;
    // 严格保持前 6 条 series 的注册顺序（兼容存量测试契约与 2 Pane 行为）
    const spread = line(colors.spread, "right", 0);
    spread.applyOptions({ lineWidth: 3 });
    const left = line(colors.left, "left", 0), right = line(colors.right, "left", 0);
    const leftFunding = line(colors.left, "right", fundingPaneIndex);
    const rightFunding = line(colors.right, "right", fundingPaneIndex);
    const settlements = chart.addSeries(HistogramSeries, {
      priceScaleId: "right", priceLineVisible: false, lastValueVisible: false, title: "净结算"
    }, fundingPaneIndex);
    const fundingFormat = { type: "custom" as const, formatter: percent, minMove: 0.0001 };
    leftFunding.applyOptions({ lineType: LineType.WithSteps, priceFormat: fundingFormat });
    rightFunding.applyOptions({ lineType: LineType.WithSteps, priceFormat: fundingFormat });
    settlements.applyOptions({ priceFormat: fundingFormat });

    const netFunding = chart.addSeries(BaselineSeries, {
      priceScaleId: "right",
      baseValue: { type: "price", price: 0 },
      topLineColor: colors.fundingPos,
      topFillColor1: "rgba(34, 197, 94, 0.28)",
      topFillColor2: "rgba(34, 197, 94, 0.03)",
      bottomLineColor: colors.fundingNeg,
      bottomFillColor1: "rgba(239, 68, 68, 0.03)",
      bottomFillColor2: "rgba(239, 68, 68, 0.28)",
      lineWidth: 2,
      lineType: LineType.WithSteps,
      lastValueVisible: true,
      priceLineVisible: false,
      title: "实时净费率"
    }, fundingPaneIndex);
    netFunding.applyOptions({ priceFormat: fundingFormat });

    const indexBaseline = chart.addSeries(LineSeries, {
      color: colors.baseline,
      priceScaleId: "right",
      lineWidth: 2,
      lineStyle: LineStyle.Dashed,
      lastValueVisible: true,
      priceLineVisible: false,
      title: "回归底线(指数差)"
    }, 0);
    indexBaseline.applyOptions({ priceFormat: fundingFormat });

    let leftPremium: ISeriesApi<"Line"> | undefined;
    let rightPremium: ISeriesApi<"Line"> | undefined;
    if (paneMode === "3pane") {
      leftPremium = chart.addSeries(LineSeries, {
        color: colors.left,
        priceScaleId: "right",
        lineWidth: 2,
        lastValueVisible: true,
        priceLineVisible: false,
        title: "买腿(左)溢价"
      }, 1);
      rightPremium = chart.addSeries(LineSeries, {
        color: colors.right,
        priceScaleId: "right",
        lineWidth: 2,
        lastValueVisible: true,
        priceLineVisible: false,
        title: "卖腿(右)溢价"
      }, 1);
      leftPremium.applyOptions({ priceFormat: fundingFormat });
      rightPremium.applyOptions({ priceFormat: fundingFormat });
      chart.panes()[0]?.setStretchFactor(0.42);
      chart.panes()[1]?.setStretchFactor(0.29);
      chart.panes()[2]?.setStretchFactor(0.29);
    } else {
      chart.panes()[0]?.setStretchFactor(0.7);
      chart.panes()[1]?.setStretchFactor(0.3);
    }

    seriesRef.current = {
      spread, left, right, leftFunding, rightFunding, settlements, netFunding, indexBaseline, leftPremium, rightPremium
    };
    markersRef.current = createSeriesMarkers(spread, []);
    const hover = (event: { time?: Time; point?: { x: number; y: number } }) =>
      setHoverTime(event.point && typeof event.time === "number" ? event.time : null);
    chart.subscribeCrosshairMove(hover);
    // 仅在 2 Pane ↔ 3 Pane 重建时递增 chartEpoch，通知 useRangeSelection 重绑新 chart
    if (hasCreatedChartRef.current) {
      setChartEpoch((prev) => prev + 1);
    } else {
      hasCreatedChartRef.current = true;
    }
    return () => {
      if (fitted.current) {
        try {
          const visibleRange = chart.timeScale().getVisibleRange();
          if (visibleRange && visibleRange.from !== null && visibleRange.to !== null) {
            pendingVisibleRangeRef.current = visibleRange;
          }
        } catch {
          // 图表尚未灌入数据时忽略
        }
      }
      observer?.disconnect();
      chart.unsubscribeCrosshairMove(hover);
      try {
        markersRef.current?.detach();
      } catch {
        // 清理标记插件时忽略已销毁状态
      }
      markersRef.current = null;
      chart.remove();
      chartRef.current = null;
      seriesRef.current = null;
      fitted.current = false;
    };
  }, [paneMode]);

  useEffect(() => {
    const series = seriesRef.current, chart = chartRef.current;
    if (!series || !chart) return;
    const netRateFormatter = (value: number) => `${percent(value)}${data.netFundingUnit === "%/h" ? "/h" : ""}`;
    series.spread.applyOptions({ title: ratioMode ? "价格比值" : "价差", priceFormat: { type: "custom", formatter: ratioMode ? formatPriceRatio : percent, minMove: 0.000001 } });
    series.left.applyOptions({ title: labels[0], priceFormat: priceFormatFor(data.left[data.left.length - 1]?.value, ratioMode) });
    series.right.applyOptions({ title: labels[1], priceFormat: priceFormatFor(data.right[data.right.length - 1]?.value, ratioMode) });
    const leftLabel = compactLegLabel(result?.leg1, result?.leg2, "左");
    const rightLabel = compactLegLabel(result?.leg2, result?.leg1, "右");
    series.leftFunding.applyOptions({ title: `${leftLabel} 费率` });
    series.rightFunding.applyOptions({ title: `${rightLabel} 费率` });
    series.netFunding.applyOptions({
      title: data.mixedFundingIntervals ? "净费率(%/h)" : "实时净费率",
      priceFormat: { type: "custom", formatter: netRateFormatter, minMove: 0.0001 }
    });
    const baselineIsSparse = data.baselineKind === "sparse";
    series.indexBaseline.applyOptions({
      title: data.hasExactBaseline
        ? "回归底线(指数差)"
        : baselineIsSparse
          ? (data.hasExactLatestBaseline ? "回归底线(实时点)" : "回归底线(稀疏)")
          : "回归底线(推算)",
      lineVisible: !baselineIsSparse,
      pointMarkersVisible: baselineIsSparse,
      pointMarkersRadius: 3.5
    });
    for (const key of ["spread", "left", "right", "leftFunding", "rightFunding", "settlements"] as const) series[key].setData(data[key]);
    series.netFunding.setData(data.netFunding.map((row) => ({ time: row.time, value: row.value })));
    series.indexBaseline.setData(data.indexBaseline.map((row) => ({ time: row.time, value: row.value })));

    let zeroLineHost: ISeriesApi<"Line"> | undefined;
    let zeroLine: ReturnType<ISeriesApi<"Line">["createPriceLine"]> | null = null;
    if (series.leftPremium && series.rightPremium) {
      series.leftPremium.applyOptions({
        title: `买腿(左) ${compactLegLabel(result?.leg1, result?.leg2, "")} 溢价`.replace(/\s+/g, " ").trim(),
        lineVisible: !data.leftPremiumSparse,
        pointMarkersVisible: data.leftPremiumSparse,
        pointMarkersRadius: 3.5
      });
      series.rightPremium.applyOptions({
        title: `卖腿(右) ${compactLegLabel(result?.leg2, result?.leg1, "")} 溢价`.replace(/\s+/g, " ").trim(),
        lineVisible: !data.rightPremiumSparse,
        pointMarkersVisible: data.rightPremiumSparse,
        pointMarkersRadius: 3.5
      });
      series.leftPremium.setData(data.leftPremium.map((row) => ({ time: row.time, value: row.value })));
      series.rightPremium.setData(data.rightPremium.map((row) => ({ time: row.time, value: row.value })));
      zeroLineHost = data.leftPremium.length > 0 ? series.leftPremium : data.rightPremium.length > 0 ? series.rightPremium : undefined;
      if (zeroLineHost) {
        zeroLine = zeroLineHost.createPriceLine({
          price: 0,
          color: "#94a3b8",
          lineStyle: LineStyle.Dashed,
          lineWidth: 1,
          title: "0% 现货基准",
          axisLabelVisible: true,
          lineVisible: true
        });
      }
    }

    if (pendingVisibleRangeRef.current && data.spread.length) {
      const savedRange = pendingVisibleRangeRef.current;
      pendingVisibleRangeRef.current = null;
      try {
        chart.timeScale().setVisibleRange(savedRange);
        fitted.current = true;
      } catch {
        chart.timeScale().fitContent();
        fitted.current = true;
      }
    } else if (!fitted.current && data.spread.length) {
      chart.timeScale().fitContent();
      fitted.current = true;
    }

    return () => {
      if (zeroLineHost && zeroLine && seriesRef.current === series) {
        zeroLineHost.removePriceLine(zeroLine);
      }
    };
  }, [data, labels[0], labels[1], ratioMode, result?.leg1.exchange, result?.leg1.dex, result?.leg1.symbol, result?.leg2.exchange, result?.leg2.dex, result?.leg2.symbol, paneMode]);

  useEffect(() => {
    const series = seriesRef.current, chart = chartRef.current;
    if (!series || !chart) return;
    series.spread.applyOptions({ visible: effectiveVisible.spread });
    series.left.applyOptions({ visible: effectiveVisible.left });
    series.right.applyOptions({ visible: effectiveVisible.right });
    chart.applyOptions({ leftPriceScale: { visible: effectiveVisible.left || effectiveVisible.right } });
    series.indexBaseline.applyOptions({
      visible: Boolean(showBaselineLine && effectiveVisible.spread)
    });
    series.netFunding.applyOptions({ visible: !splitRates });
    series.leftFunding.applyOptions({ visible: splitRates });
    series.rightFunding.applyOptions({ visible: splitRates });
    series.settlements.applyOptions({ visible: splitRates });
    const lines = (["open", "close"] as const).flatMap((key) => {
      const value = thresholds[key];
      const price = value === null ? null : thresholdMetric(value, ratioMode);
      return price === null ? [] : [series.spread.createPriceLine({
        price, color: colors.thresholds, lineStyle: LineStyle.Dashed, lineWidth: 1,
        title: key === "open" ? "开仓阈值" : "平仓阈值", lineVisible: effectiveVisible.thresholds, axisLabelVisible: effectiveVisible.thresholds
      })];
    });
    return () => { if (seriesRef.current === series) lines.forEach((line) => series.spread.removePriceLine(line)); };
  }, [
    effectiveVisible.spread, effectiveVisible.left, effectiveVisible.right, effectiveVisible.thresholds,
    thresholds, ratioMode, splitRates, showBaselineLine, paneMode
  ]);

  useEffect(() => {
    const series = seriesRef.current;
    if (!series) return;
    const templatePrices = templateLines ? Object.values(templateLines)
      .map((value) => thresholdMetric(value, ratioMode)).filter((value): value is number => value !== null) : [];
    series.spread.applyOptions({ autoscaleInfoProvider: (original: () => AutoscaleInfo | null) => {
      const info = original();
      if (!info?.priceRange || !templatePrices.length) return info;
      return { ...info, priceRange: {
        minValue: Math.min(info.priceRange.minValue, ...templatePrices),
        maxValue: Math.max(info.priceRange.maxValue, ...templatePrices)
      } };
    } });
    if (!templateLines) return;
    const lines = Object.entries(templateLines).flatMap(([key, value]) => {
      const price = thresholdMetric(value, ratioMode);
      return price === null ? [] : [series.spread.createPriceLine({ price,
        color: key === "open" ? "#1677ff" : "#d97706", lineStyle: LineStyle.Dashed, lineWidth: 2,
        title: key === "open" ? "模板开仓线" : "模板平仓线", axisLabelVisible: true, lineVisible: true })];
    });
    return () => { if (seriesRef.current === series) lines.forEach((line) => series.spread.removePriceLine(line)); };
  }, [templateLines, ratioMode, paneMode]);

  useEffect(() => {
    const plugin = markersRef.current;
    if (!plugin) return;
    if (!showTurningPoints || !visible.spread || data.spread.length < 3) {
      plugin.setMarkers([]);
      return;
    }
    const markers: SeriesMarker<Time>[] = spreadTurningPoints(data.spread, 10, ratioMode).map(({ point, kind }) => ({
      time: point.time,
      position: kind === "peak" ? "aboveBar" : "belowBar",
      shape: "circle",
      color: kind === "peak" ? "#dc2626" : "#15803d",
      text: ratioMode ? formatPriceRatio(point.value) : signedPercent(point.value, 2)
    }));
    plugin.setMarkers(markers);
  }, [data.spread, ratioMode, showTurningPoints, visible.spread, paneMode]);

  const { box, clear } = useRangeSelection(host, chartRef, rangeMode, onRangeSelect, onRangeClear, chartEpoch);
  const updateThreshold = (key: keyof Thresholds, value: number | null) => {
    const next = { ...thresholds, [key]: value };
    setThresholds(next); writeThresholds(next);
  };
  const toggleSplitRates = () => {
    setSplitRates((prev) => {
      const next = !prev;
      writeSplitFundingRates(next);
      return next;
    });
  };
  const toggleBaseline = () => {
    setShowBaseline((prev) => {
      const next = !prev;
      writeShowPremiumDiff(next);
      return next;
    });
  };
  const toggleLegPremiums = () => {
    setExpandLegPremiums((prev) => {
      const next = !prev;
      writeExpandLegPremiums(next);
      return next;
    });
  };
  const toggleTurningPoints = () => {
    setShowTurningPoints((prev) => {
      const next = !prev;
      writeShowTurningPoints(next);
      return next;
    });
  };

  const toggleLegendItem = (key: "spread" | "left" | "right" | "thresholds") => {
    if (key === "left" || key === "right") {
      setPriceOverride((prev) => {
        const defaultVisible = !hidePricesByDefault;
        const next = !(prev[key] ?? defaultVisible);
        return { ...prev, [key]: next === defaultVisible ? undefined : next };
      });
    } else {
      setVisible((prev) => ({ ...prev, [key]: !prev[key] }));
    }
  };

  const activeTime = hoverTime ?? data.spread[data.spread.length - 1]?.time ?? null;
  const spreadStepSec = result?.interval_seconds && result.interval_seconds > 0 ? result.interval_seconds : 60;
  const spreadMaxAgeSec = Math.max(spreadStepSec * 2, 120);
  const activePrice = activeTime === null ? undefined : (exactAt(data.prices, activeTime) ?? latestWithin(data.prices, activeTime, spreadMaxAgeSec));
  const activeSpread = activeTime === null ? undefined : (exactAt(data.spread, activeTime) ?? latestWithin(data.spread, activeTime, spreadMaxAgeSec));
  const activeSettlement = activeTime === null ? undefined : latestAt(data.settlements, activeTime);
  const activeNetFunding = activeTime === null
    ? undefined
    : (hoverTime === null
      ? (data.netFunding[data.netFunding.length - 1] ?? latestAt(data.netFunding, activeTime))
      : latestAt(data.netFunding, activeTime));
  const activeBucketTime = activeTime === null ? null : Math.floor(activeTime / data.premiumBucketSec) * data.premiumBucketSec;
  const liveToleranceSec = Math.max(data.premiumBucketSec * 2, 300);
  const pickActivePrem = <T extends { time: ValuePoint["time"] }>(rows: readonly T[]): T | undefined => {
    if (activeBucketTime === null || activeTime === null) return undefined;
    if (hoverTime === null && rows.length > 0) {
      const tail = rows[rows.length - 1];
      if (Math.abs(tail.time - activeTime) <= liveToleranceSec) return tail;
    }
    return exactAt(rows, activeBucketTime) ?? latestWithin(rows, activeBucketTime, data.premiumBucketSec);
  };
  const activeLeftPrem = pickActivePrem(data.leftPremium);
  const activeRightPrem = pickActivePrem(data.rightPremium);
  const activeBaseline = pickActivePrem(data.indexBaseline);
  const baselineIsSparse = data.baselineKind === "sparse";
  const activeGap =
    !ratioMode && activeSpread && activeBaseline
      ? activeSpread.value - activeBaseline.value
      : null;
  const verdict = readoutVerdict(
    ratioMode,
    activeSpread?.value,
    hasBaselineData ? activeBaseline?.value : null,
    activeNetFunding?.value,
    {
      baselineUnstable: data.baselineUnstable
    }
  );

  return <div className="pair-chart-card pair-chart-v2" data-testid="pair-chart-v2" data-pane-mode={paneMode}>
    <div className="pair-v2-toolbar">
      <Typography.Title level={5}>{title}</Typography.Title>
      <span>{compactLegLabel(result?.leg1, result?.leg2, "左腿")} 多 / {compactLegLabel(result?.leg2, result?.leg1, "右腿")} 空</span>
      <Button size="small" disabled={!result || loading} onClick={onSwap}>⇆ 切换</Button>
      <QuoteAge label={compactLegLabel(result?.leg1, result?.leg2, "左腿")} age={result?.current?.leg1.age_ms} />
      <span>·</span><QuoteAge label={compactLegLabel(result?.leg2, result?.leg1, "右腿")} age={result?.current?.leg2.age_ms} />
      <Tooltip title={atHistoryCap ? "已达 30 天快捷上限（超过 7 天后端会改为小时周期）" : undefined}>
        <span><Button size="small" loading={loading} disabled={!result || loading || atHistoryCap}
          onClick={() => onLoadHours(Math.min(MAX_CHART_HOURS, (result?.hours ?? 0) + 24))}>再加载 1 天</Button></span>
      </Tooltip>
      <Button size="small" loading={loading} disabled={!result || loading || atHistoryCap} onClick={() => onLoadHours(MAX_CHART_HOURS)}>加载至 30 天</Button>
      <Switch size="small" checked={rangeMode} onChange={setRangeMode} aria-label="区间" /><span>区间</span>
      <Button size="small" aria-label="清除" onClick={clear}>清除</Button>
      <Popover trigger="click" title="阈值设置" content={<div className="pair-v2-settings">
        {(["open", "close"] as const).map((key) => <label key={key}>
          {key === "open" ? "开仓阈值 (%)" : "平仓阈值 (%)"}
          <InputNumber aria-label={key === "open" ? "开仓阈值 (%)" : "平仓阈值 (%)"} value={thresholds[key]} onChange={(value) => updateThreshold(key, value)} />
        </label>)}
        <span>留空不画。{ratioMode ? "比值模式按原价差率换算；有效范围 (-200%, 200%)。" : ""}</span>
      </div>}><Button size="small" aria-label="设置">设置</Button></Popover>
    </div>
    <div className="pair-v2-legend">
      {(["spread", "left", "right", "thresholds"] as const).map((key) => <Button key={key} size="small" type="text"
        aria-pressed={effectiveVisible[key]} style={{ color: colors[key], opacity: effectiveVisible[key] ? 1 : 0.4 }}
        onClick={() => toggleLegendItem(key)}>
        {key === "spread" ? ratioMode ? "价格比值" : "价差" : key === "left" ? `价格 A · ${labels[0]}` : key === "right" ? `价格 B · ${labels[1]}` : "阈值"}
      </Button>)}
      {onTogglePremium && !ratioMode ? (
        <Tooltip title={!premiumSupported && result ? "当前交易所组合暂不支持溢价指数历史查询" : "同轴展开买/卖腿溢价指数中区，并支持在价差图叠加溢价差虚线"}>
          <span>
            <Button
              size="small"
              type={premiumEnabled ? "primary" : "default"}
              ghost={premiumEnabled}
              loading={premiumLoading}
              disabled={!result || (!premiumSupported && !premiumEnabled)}
              aria-pressed={premiumEnabled}
              onClick={() => onTogglePremium(!premiumEnabled)}
            >
              溢价指数
            </Button>
          </span>
        </Tooltip>
      ) : null}
      {hasBaselineData ? (
        <Button
          size="small"
          type="text"
          aria-pressed={showBaseline}
          style={{ color: colors.baseline, opacity: showBaseline ? 1 : 0.4 }}
          onClick={toggleBaseline}
        >
          回归底线
        </Button>
      ) : null}
      {premiumEnabled && !ratioMode && hasPremiumData ? (
        <Button
          size="small"
          type={expandLegPremiums ? "primary" : "default"}
          ghost={expandLegPremiums}
          aria-pressed={expandLegPremiums}
          onClick={toggleLegPremiums}
        >
          两腿溢价
        </Button>
      ) : null}
      <Button
        size="small"
        type="text"
        aria-pressed={showTurningPoints}
        style={{ color: "#dc2626", opacity: showTurningPoints ? 1 : 0.4 }}
        onClick={toggleTurningPoints}
      >
        转折点
      </Button>
      <Button
        size="small"
        type={splitRates ? "primary" : "default"}
        ghost={splitRates}
        aria-pressed={splitRates}
        onClick={toggleSplitRates}
      >
        拆看两腿费率
      </Button>
      {premiumEnabled && !ratioMode && premiumLoading && !hasBaselineData ? <Tag color="processing">溢价加载中…</Tag> : null}
      {ratioMode && <span>价格 A/B 指数化 · 各自首点=100</span>}
      <span>按住 Shift 拖动，或开启「区间」后拖动；Esc / 清除取消</span>
    </div>
    <FundingSummary
      result={result}
      data={data}
      splitRates={splitRates}
      showPremiumPane={showPremiumPane}
      fundingRecordWatched={fundingRecordWatched}
    />
    {activeTime !== null ? (
      <div
        className={`pair-v2-readout${hoverTime !== null ? " pair-v2-readout-hover" : ""}`}
        role={hoverTime !== null ? "status" : undefined}
      >
        <div className="pair-v2-readout-row1">
          <div className="pair-v2-readout-items">
            <span className="pair-v2-time-pill">{hoverTime !== null ? localTime(activeTime as Time) : `最新 ${localTime(activeTime as Time)}`}</span>
            <span>{ratioMode ? "价格比值" : "盘面价差"}：<strong style={{ color: colors.spread }}>{metric(activeSpread?.value)}</strong></span>
            {hasBaselineData && activeBaseline ? (
              <>
                <span>
                  vs {activeBaseline.exact ? "回归底线(指数差)" : "回归底线(推算)"}：
                  <strong style={{ color: colors.baseline }}>{signedPercent(activeBaseline.value, 2)}</strong>
                </span>
                {activeGap !== null ? (
                  <span>
                    → 真实偏离：
                    <span className={data.baselineUnstable ? "pair-v2-tooltip-warn" : activeGap >= 0.35 ? "pair-v2-tooltip-pos" : activeGap <= 0 ? "pair-v2-tooltip-warn" : undefined}>
                      {signedPercent(activeGap, 2)}
                    </span>
                    （{data.baselineUnstable
                      ? "底线不稳·勿作回归锚"
                      : activeGap >= 0.35 ? "有回归空间" : activeGap <= 0 ? "低于底线·无肉" : "空间较小"}）
                  </span>
                ) : null}
              </>
            ) : null}
            {activeNetFunding ? (
              <span>
                实时净费率：
                <span className={activeNetFunding.value >= 0 ? "pair-v2-tooltip-pos" : "pair-v2-tooltip-neg"}>
                  {signedPercent(activeNetFunding.value)}{data.netFundingUnit === "%/h" ? "/h" : ""}（{activeNetFunding.value >= 0 ? "收息" : "付息"}）
                </span>
                {" · "}{fundingSourceLabel(activeNetFunding.source)}
              </span>
            ) : null}
          </div>
          {verdict ? <span className={`pair-v2-verdict pair-v2-verdict-${verdict.tone}`}>{verdict.text}</span> : null}
        </div>
        <div className="pair-v2-readout-row2">
          {premiumEnabled && !ratioMode && (activeLeftPrem || activeRightPrem || activeBaseline) ? (
            <span>
              谁偏了：买腿 <strong style={{ color: colors.left }}>{compactLegLabel(result?.leg1, result?.leg2, "左")}</strong> {legPremiumPlainText(activeLeftPrem?.value, data.leftIsSpot)}
              {" · "}卖腿 <strong style={{ color: colors.right }}>{compactLegLabel(result?.leg2, result?.leg1, "右")}</strong> {legPremiumPlainText(activeRightPrem?.value, data.rightIsSpot)}
            </span>
          ) : null}
          <span>左价：{activePrice?.leg1_close ?? "—"} · 右价：{activePrice?.leg2_close ?? "—"}</span>
          <span>最近净结算：{percent(activeSettlement?.value)}{activeSettlement ? ` (${localTime(activeSettlement.time)})` : ""}</span>
        </div>
      </div>
    ) : null}
    <div className="pair-v2-stage">
      <div
        ref={host}
        className={`pair-v2-canvas${showPremiumPane ? " pair-v2-canvas-3pane" : ""}`}
        data-testid="pair-chart-v2-canvas"
        role="img"
        aria-label={title}
      />
      {data.spread.length > 0 ? (
        <div className={`pair-v2-pane-badges${showPremiumPane ? " pair-v2-pane-badges-3pane" : ""}`} aria-hidden="true">
          <span className="pair-v2-pane-badge pair-v2-pane-badge-0">
            {showBaselineLine
              ? baselineIsSparse
                ? `① 盘面价差（绿）｜ 回归底线仅${data.hasExactLatestBaseline ? "最新实时点" : "稀疏实测点"}`
                : data.baselineUnstable
                  ? `① 盘面价差（绿）vs 回归底线·${data.hasExactBaseline ? "两所指数差" : "推算"}（灰虚 · 底线波动剧烈）`
                  : `① 盘面价差（绿）vs 回归底线·${data.hasExactBaseline ? "两所指数差" : "推算"}（灰虚）`
              : ratioMode ? "① 价格比值" : "① 盘面价差"}
          </span>
          {showPremiumPane ? (
            <span className="pair-v2-pane-badge pair-v2-pane-badge-1">
              ② 两腿各自溢价指数 · 买(青) / 卖(橙)（0% = 自家现货）
            </span>
          ) : null}
          <span className={`pair-v2-pane-badge ${showPremiumPane ? "pair-v2-pane-badge-2" : "pair-v2-pane-badge-bottom-2pane"}`}>
            {splitRates ? (showPremiumPane ? "③ 两腿实时费率 + 结算柱" : "② 两腿实时费率 + 结算柱") : (showPremiumPane ? "③ 实时净费率 · 绿=收息 / 红=付息" : "② 实时净费率 · 绿=收息 / 红=付息")}
          </span>
        </div>
      ) : null}
      {box && <div className="pair-v2-selection" data-testid="pair-v2-selection" style={box} />}
      {!data.spread.length && <div className="pair-v2-empty">{loading ? "正在加载图表" : "暂无价差数据，请查询标的对"}</div>}
    </div>
  </div>;
}
