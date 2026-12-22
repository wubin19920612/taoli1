import { fireEvent, render, screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";

import type { PairSpreadQueryResult } from "../src/api/types";
import { PairSpreadChart } from "../src/pages/PairMonitorPage";
import { backtestLeg1, backtestLeg2 } from "./fixtures/rangeBacktest";

function chartFixture(ratioMode = false): PairSpreadQueryResult {
  const points = [0, 1, 2, 9, 10].map((minute) => ({
    bucket_at: new Date(Date.parse("2026-11-01T00:00:00Z") + minute * 60_000).toISOString(),
    leg1_close: ratioMode ? 4000 : 100,
    leg2_close: 101,
    spread_abs: 1,
    spread_pct: 1
  }));
  const stats = { min: 1, max: 1, mean: 1, current: 1 };
  return {
    leg1: backtestLeg1, leg2: backtestLeg2, hours: 1, interval_minutes: 1, interval_seconds: 60,
    leg2_multiplier: 1, observed_at: points[4].bucket_at, point_count: points.length,
    first_seen_at: points[0].bucket_at, last_seen_at: points[4].bucket_at,
    spread_abs: stats, spread_pct: stats, current: null, points, funding_history: [], warnings: []
  };
}

function setup(ratioMode = false) {
  const onRangeSelect = vi.fn();
  const onRangeClear = vi.fn();
  const result = chartFixture(ratioMode);
  const view = render(<PairSpreadChart result={result} onRangeSelect={onRangeSelect} onRangeClear={onRangeClear} />);
  const chart = screen.getByRole("img", { name: ratioMode ? "价格比值曲线" : "均值价差率曲线" });
  vi.spyOn(chart, "getBoundingClientRect").mockReturnValue({
    bottom: 185, height: 165, left: 35, right: 625, top: 20, width: 590,
    x: 35, y: 20, toJSON: () => ({})
  });
  const target = chart.querySelector(".pair-chart-hover-target")!;
  const left = ratioMode ? 78 : 56;
  const clientX = (fraction: number) => 35 + (left + (1180 - left - 28) * fraction) / 2;
  return { ...view, chart, target, clientX, onRangeSelect, onRangeClear, result };
}

describe("价差图拖选", () => {
  it.each([false, true])("松开后按真实时间回调，允许反向拖选，价格比值模式=%s", (ratioMode) => {
    const { target, chart, clientX, onRangeSelect } = setup(ratioMode);
    fireEvent.mouseDown(target, { button: 0, clientX: clientX(0.8) });
    fireEvent.mouseMove(window, { buttons: 1, clientX: clientX(0.3) });
    expect(chart.querySelector(".pair-chart-range-selection")).toBeTruthy();
    expect(onRangeSelect).not.toHaveBeenCalled();
    // Release outside the target still completes the drag.
    fireEvent.mouseUp(window, { button: 0, clientX: clientX(0.3) });
    expect(onRangeSelect).toHaveBeenCalledTimes(1);
    expect(onRangeSelect).toHaveBeenCalledWith(
      Date.parse("2026-11-01T00:03:00Z"), Date.parse("2026-11-01T00:08:00Z")
    );
  });

  it.each([0, 7.9])("单击或不足8屏幕像素的选区不回调，宽度=%s", (width) => {
    const { target, chart, clientX, onRangeSelect } = setup();
    fireEvent.mouseDown(target, { button: 0, clientX: clientX(0.5) });
    fireEvent.mouseMove(target, { buttons: 1, clientX: clientX(0.5) + width });
    fireEvent.mouseUp(target, { button: 0, clientX: clientX(0.5) + width });
    expect(onRangeSelect).not.toHaveBeenCalled();
    expect(chart.querySelector(".pair-chart-range-selection")).toBeNull();
    expect(chart.querySelector(".pair-chart-hover-detail")).toBeTruthy();
    fireEvent.mouseLeave(target);
    expect(chart.querySelector(".pair-chart-hover-detail")).toBeNull();
  });

  it("宽度恰好8屏幕像素也回调", () => {
    const { target, clientX, onRangeSelect } = setup();
    fireEvent.mouseDown(target, { button: 0, clientX: clientX(0) });
    fireEvent.mouseUp(window, { button: 0, clientX: clientX(0) + 8 });
    expect(onRangeSelect).toHaveBeenCalledTimes(1);
  });

  it("拖出绘图区时钳制时间，忽略右键", () => {
    const { target, chart, clientX, onRangeSelect } = setup();
    fireEvent.mouseDown(target, { button: 2, clientX: clientX(0.5) });
    fireEvent.mouseUp(window, { button: 2, clientX: 1000 });
    expect(onRangeSelect).not.toHaveBeenCalled();
    fireEvent.mouseDown(target, { button: 0, clientX: clientX(0.5) });
    fireEvent.mouseMove(window, { buttons: 1, clientX: 1000 });
    fireEvent.mouseUp(window, { button: 0, clientX: 1000 });
    expect(onRangeSelect).toHaveBeenCalledTimes(1);
    expect(onRangeSelect).toHaveBeenCalledWith(
      Date.parse("2026-11-01T00:05:00Z"), Date.parse("2026-11-01T00:10:00Z")
    );
    expect(chart.querySelector(".pair-chart-range-selection")).toBeTruthy();
  });

  it("Esc取消进行中的拖选，清除按钮取消已选区间", () => {
    const { target, chart, clientX, onRangeSelect, onRangeClear } = setup();
    fireEvent.mouseDown(target, { button: 0, clientX: clientX(0) });
    fireEvent.mouseMove(window, { buttons: 1, clientX: clientX(1) });
    fireEvent.keyDown(window, { key: "Escape" });
    fireEvent.mouseUp(window, { button: 0, clientX: clientX(1) });
    expect(onRangeSelect).not.toHaveBeenCalled();
    expect(chart.querySelector(".pair-chart-range-selection")).toBeNull();
    fireEvent.mouseDown(target, { button: 0, clientX: clientX(0) });
    fireEvent.mouseUp(window, { button: 0, clientX: clientX(1) });
    fireEvent.click(screen.getByRole("button", { name: "清除" }));
    expect(chart.querySelector(".pair-chart-range-selection")).toBeNull();
    expect(onRangeClear).toHaveBeenCalledTimes(2);
  });

  it("原版极简2区模式渲染回归底线、绿阴影、实时费率区，支持按需展开两腿溢价且保留左键拖选回测", () => {
    localStorage.clear();
    const onRangeSelect = vi.fn();
    const onRangeClear = vi.fn();
    const onTogglePremium = vi.fn();
    const base = chartFixture(false);
    const result: PairSpreadQueryResult = {
      ...base,
      funding_history: [
        {
          exchange: base.leg1.exchange,
          dex: base.leg1.dex,
          symbol: base.leg1.symbol,
          funding_time: "2026-11-01T00:00:00.000Z",
          funding_rate_pct: -0.2
        },
        {
          exchange: base.leg2.exchange,
          dex: base.leg2.dex,
          symbol: base.leg2.symbol,
          funding_time: "2026-11-01T00:00:00.000Z",
          funding_rate_pct: -0.04
        }
      ],
      realtime_funding: [
        {
          bucket_at: "2026-11-01T00:05:00.000Z",
          left_rate_pct: -0.16,
          right_rate_pct: -0.05,
          net_rate_pct: 0.11
        }
      ]
    };
    const premiumPoints = (values: number[]) =>
      values.map((premium_pct, idx) => ({
        bucket_at: new Date(Date.parse("2026-11-01T00:00:00Z") + [0, 1, 2, 9, 10][idx] * 60_000).toISOString(),
        mark_price: 100 * (1 + premium_pct / 100),
        index_price: 100,
        premium_pct,
        source: "test_premium"
      }));
    const premiumCompare = {
      pairKey: `${base.leg1.exchange}:future:${base.leg1.symbol}|${base.leg2.exchange}:future:${base.leg2.symbol}`,
      left: {
        exchange: base.leg1.exchange, market_type: "future", symbol: base.leg1.symbol, hours: 1, interval_minutes: 1, interval_seconds: 60,
        observed_at: base.observed_at, point_count: 5, first_seen_at: base.first_seen_at, last_seen_at: base.last_seen_at,
        premium_pct: { min: -0.4, max: -0.2, mean: -0.3, current: -0.3 }, current: null,
        points: premiumPoints([-0.4, -0.35, -0.3, -0.25, -0.2]), warnings: []
      },
      right: {
        exchange: base.leg2.exchange, market_type: "future", symbol: base.leg2.symbol, hours: 1, interval_minutes: 1, interval_seconds: 60,
        observed_at: base.observed_at, point_count: 5, first_seen_at: base.first_seen_at, last_seen_at: base.last_seen_at,
        premium_pct: { min: 0.1, max: 0.3, mean: 0.2, current: 0.2 }, current: null,
        points: premiumPoints([0.1, 0.15, 0.2, 0.25, 0.3]), warnings: []
      },
      warnings: []
    };

    render(
      <PairSpreadChart
        result={result}
        onRangeSelect={onRangeSelect}
        onRangeClear={onRangeClear}
        premiumEnabled
        premiumLoading={false}
        premiumSupported
        premiumCompare={premiumCompare}
        onTogglePremium={onTogglePremium}
        fundingRecordSamples={[]}
        fundingRecordWatched={false}
      />
    );

    const chart = screen.getByRole("img", { name: "均值价差率曲线" });
    // 默认极简 2 区：上区(盘面价差 + 灰虚回归底线 + 绿阴影) + 下区(实时净费率)，两腿溢价区默认折叠
    expect(chart.getAttribute("data-v1-panes")).toBe("2pane");
    expect(screen.queryByTestId("pair-v1-premium-pane")).toBeNull();
    expect(screen.getByTestId("pair-v1-funding-pane")).toBeTruthy();
    expect(chart.querySelector(".pair-v1-baseline-line")).toBeTruthy();
    expect(chart.querySelector(".pair-v1-mispricing-band")).toBeTruthy();
    expect(screen.getByTestId("pair-v1-readout")).toBeTruthy();

    // 切换回归底线（隐藏灰虚线与绿阴影）
    fireEvent.click(screen.getByRole("button", { name: "回归底线" }));
    expect(chart.querySelector(".pair-v1-baseline-line")).toBeNull();
    expect(chart.querySelector(".pair-v1-mispricing-band")).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "回归底线" }));
    expect(chart.querySelector(".pair-v1-baseline-line")).toBeTruthy();
    expect(chart.querySelector(".pair-v1-mispricing-band")).toBeTruthy();

    // 按需展开两腿溢价 -> 升级为 3pane
    fireEvent.click(screen.getByRole("button", { name: "两腿溢价" }));
    expect(chart.getAttribute("data-v1-panes")).toBe("3pane");
    expect(screen.getByTestId("pair-v1-premium-pane")).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "两腿溢价" }));
    expect(chart.getAttribute("data-v1-panes")).toBe("2pane");
    expect(screen.queryByTestId("pair-v1-premium-pane")).toBeNull();

    // 切换拆看两腿费率
    fireEvent.click(screen.getByRole("button", { name: "拆看两腿费率" }));
    expect(chart.querySelectorAll(".pair-v1-funding-leg-line")).toHaveLength(2);
    fireEvent.click(screen.getByRole("button", { name: "拆看两腿费率" }));
    expect(chart.querySelectorAll(".pair-v1-funding-leg-line")).toHaveLength(0);

    // 点击溢价指数按钮触发外部回调
    fireEvent.click(screen.getByRole("button", { name: "溢价指数" }));
    expect(onTogglePremium).toHaveBeenCalledTimes(1);

    // 悬停后读数条切换为悬停状态并显示回归底线、真实偏离与实时净费率
    vi.spyOn(chart, "getBoundingClientRect").mockReturnValue({
      bottom: 320, height: 300, left: 35, right: 625, top: 20, width: 590,
      x: 35, y: 20, toJSON: () => ({})
    });
    const target = chart.querySelector(".pair-chart-hover-target")!;
    const clientX = (fraction: number) => 35 + (56 + (1180 - 56 - 28) * fraction) / 2;
    fireEvent.mouseMove(target, { clientX: clientX(0.5) });
    expect(screen.getByTestId("pair-v1-readout").getAttribute("role")).toBe("status");
    expect(screen.getByTestId("pair-v1-readout").textContent).toContain("回归底线");
    expect(screen.getByTestId("pair-v1-readout").textContent).toContain("真实偏离");
    expect(screen.getByTestId("pair-v1-readout").textContent).toContain("实时净费率");

    // 极简多区模式下仍支持左键拖选区间回测
    fireEvent.mouseDown(target, { button: 0, clientX: clientX(0.2) });
    fireEvent.mouseMove(window, { buttons: 1, clientX: clientX(0.8) });
    fireEvent.mouseUp(window, { button: 0, clientX: clientX(0.8) });
    expect(onRangeSelect).toHaveBeenCalledTimes(1);
    expect(onRangeSelect).toHaveBeenCalledWith(
      Date.parse("2026-11-01T00:02:00Z"),
      Date.parse("2026-11-01T00:08:00Z")
    );
    // 净费率区合并为常数 <path>（正段填充+描边），不按段膨胀 DOM 节点
    expect(chart.querySelectorAll(".pair-v1-net-funding-pos-fill")).toHaveLength(1);
    expect(chart.querySelectorAll(".pair-v1-net-funding-pos-line")).toHaveLength(1);
  });

  it("原版多区模式兼容无Z UTC时间串、非整分首点保留首分钟溢价桶，以及仅有current晚于末桶实时费率", () => {
    localStorage.clear();
    const base = chartFixture(false);
    // 无 Z 时间串 + :05 非整分起点
    const naivePoints = [5, 65, 125].map((sec) => ({
      bucket_at: new Date(Date.parse("2026-11-01T00:00:00Z") + sec * 1000).toISOString().replace("Z", ""),
      leg1_close: 100,
      leg2_close: 101,
      spread_abs: 1,
      spread_pct: 1
    }));
    const result: PairSpreadQueryResult = {
      ...base,
      points: naivePoints,
      first_seen_at: naivePoints[0].bucket_at,
      last_seen_at: naivePoints[2].bucket_at,
      observed_at: "2026-11-01T00:03:00",
      funding_history: [],
      realtime_funding: [],
      current: {
        observed_at: "2026-11-01T00:03:00",
        leg1: { price: 100, funding_rate_pct: -0.05, funding_interval_hours: 1 },
        leg2: { price: 101, funding_rate_pct: 0.02, funding_interval_hours: 1 },
        spread_abs: 1,
        spread_pct: 1
      } as unknown as PairSpreadQueryResult["current"]
    };
    const premiumCompare = {
      pairKey: `${base.leg1.exchange}:future:${base.leg1.symbol}|${base.leg2.exchange}:future:${base.leg2.symbol}`,
      left: {
        exchange: base.leg1.exchange, market_type: "future", symbol: base.leg1.symbol, hours: 1, interval_minutes: 1, interval_seconds: 60,
        observed_at: result.observed_at, point_count: 1, first_seen_at: "2026-11-01T00:00:00", last_seen_at: "2026-11-01T00:00:00",
        premium_pct: { min: -0.3, max: -0.3, mean: -0.3, current: -0.3 }, current: null,
        // 仅有首分钟 :00 溢价桶（早于首价差点 :05）
        points: [{ bucket_at: "2026-11-01T00:00:00", mark_price: 99.7, index_price: 100, premium_pct: -0.3, source: "test" }],
        warnings: []
      },
      right: {
        exchange: base.leg2.exchange, market_type: "future", symbol: base.leg2.symbol, hours: 1, interval_minutes: 1, interval_seconds: 60,
        observed_at: result.observed_at, point_count: 1, first_seen_at: "2026-11-01T00:00:00", last_seen_at: "2026-11-01T00:00:00",
        premium_pct: { min: 0.2, max: 0.2, mean: 0.2, current: 0.2 }, current: null,
        points: [{ bucket_at: "2026-11-01T00:00:00", mark_price: 100.2, index_price: 100, premium_pct: 0.2, source: "test" }],
        warnings: []
      },
      warnings: []
    };

    render(
      <PairSpreadChart
        result={result}
        premiumEnabled
        premiumSupported
        premiumCompare={premiumCompare}
      />
    );

    const chart = screen.getByRole("img", { name: "均值价差率曲线" });
    expect(chart.getAttribute("data-v1-panes")).toBe("2pane");
    expect(chart.querySelector(".pair-v1-baseline-line")).toBeTruthy();
    expect(screen.getByTestId("pair-v1-funding-pane")).toBeTruthy();
    expect(screen.getByTestId("pair-v1-readout").textContent).toContain("实时净费率");
    // 展开两腿溢价后可见首分钟 :00 溢价点
    fireEvent.click(screen.getByRole("button", { name: "两腿溢价" }));
    expect(chart.getAttribute("data-v1-panes")).toBe("3pane");
    expect(screen.getByTestId("pair-v1-premium-pane")).toBeTruthy();
  });

  it("原版图在 Hyperliquid 稀疏整点场景下停用绿阴影/假连线并画可见离散圆点，在底线剧烈波动时停用绿阴影且左右文案一致", () => {
    localStorage.clear();
    const baseMs = Date.parse("2026-12-22T01:00:00Z");
    const base = chartFixture(false);
    const points = Array.from({ length: 13 }, (_, idx) => ({
      bucket_at: new Date(baseMs + idx * 300_000).toISOString(),
      leg1_close: 0.1812,
      leg2_close: 0.1837,
      spread_abs: 0.0025,
      spread_pct: 1.37
    }));
    const hlResult: PairSpreadQueryResult = {
      ...base,
      leg1: { exchange: "bitget", market_type: "future", symbol: "INITUSDT" },
      leg2: { exchange: "hyperliquid", market_type: "future", dex: "main", symbol: "INITUSDT" },
      hours: 1,
      interval_minutes: 5,
      interval_seconds: 300,
      observed_at: "2026-12-22T02:02:00Z",
      first_seen_at: points[0].bucket_at,
      last_seen_at: points[points.length - 1].bucket_at,
      points,
      funding_history: [],
      realtime_funding: []
    };
    const hlPremiumCompare = {
      pairKey: "bitget:future:INITUSDT|hyperliquid:future:main:INITUSDT",
      left: {
        exchange: "bitget", market_type: "future", symbol: "INITUSDT", hours: 1, interval_minutes: 5, interval_seconds: 300,
        observed_at: "2026-12-22T02:02:00Z", point_count: 13, first_seen_at: points[0].bucket_at, last_seen_at: points[12].bucket_at,
        premium_pct: { min: 0.3, max: 0.4, mean: 0.35, current: 0.39 },
        current: {
          observed_at: "2026-12-22T02:02:00Z", exchange: "bitget", symbol: "INITUSDT", raw_symbol: "INITUSDT",
          mark_price: 0.1812, index_price: 0.1805, mid_price: 0.1812, last_price: 0.1812,
          premium_pct: 0.39, mid_premium_pct: 0.39, funding_rate_pct: -0.4551, funding_next_rate_pct: null,
          funding_next_time: null, funding_interval_hours: 8, funding_rate_upper_pct: 2, funding_rate_lower_pct: -2,
          source: "mark_index"
        },
        points: points.map((p) => ({
          bucket_at: p.bucket_at, mark_price: 0.1812, index_price: 0.1805, premium_pct: 0.39, source: "bitget_mark_index"
        })),
        warnings: []
      },
      right: {
        exchange: "hyperliquid", market_type: "future", dex: "main", symbol: "INITUSDT", hours: 1, interval_minutes: 5, interval_seconds: 300,
        observed_at: "2026-12-22T02:02:00Z", point_count: 2, first_seen_at: points[0].bucket_at, last_seen_at: "2026-12-22T02:02:00Z",
        premium_pct: { min: -6.21, max: -0.5, mean: -3.35, current: -6.21 },
        current: {
          observed_at: "2026-12-22T02:02:00Z", exchange: "hyperliquid", symbol: "INITUSDT", raw_symbol: "INIT",
          mark_price: 0.1837, index_price: 0.1959, mid_price: 0.1837, last_price: null,
          premium_pct: -6.21, mid_premium_pct: -6.21, funding_rate_pct: -0.5, funding_next_rate_pct: null,
          funding_next_time: null, funding_interval_hours: 1, funding_rate_upper_pct: 4, funding_rate_lower_pct: -4,
          source: "mark_index"
        },
        points: [
          { bucket_at: "2026-12-22T01:00:00Z", mark_price: null, index_price: null, premium_pct: -0.5, source: "hyperliquid_funding_premium" },
          { bucket_at: "2026-12-22T02:00:00Z", mark_price: null, index_price: null, premium_pct: -1.2, source: "hyperliquid_funding_premium" }
        ],
        warnings: []
      },
      warnings: []
    };

    const { rerender } = render(
      <PairSpreadChart result={hlResult} premiumEnabled premiumSupported premiumCompare={hlPremiumCompare} />
    );
    const chart = screen.getByRole("img", { name: "均值价差率曲线" });
    expect(chart.querySelector(".pair-v1-mispricing-band")).toBeNull();
    expect(chart.querySelector("path.pair-v1-baseline-line")).toBeNull();
    expect(chart.querySelectorAll("circle.pair-v1-baseline-dot")).toHaveLength(1);
    expect(screen.getByTestId("pair-v1-readout").textContent).toContain("回归底线(指数差)");
    fireEvent.click(screen.getByRole("button", { name: "两腿溢价" }));
    expect(chart.querySelectorAll(".pair-v1-prem-dot-right").length).toBeGreaterThanOrEqual(2);

    const unstablePoints = [0, 1, 2].map((i) => ({
      bucket_at: new Date(baseMs + i * 300_000).toISOString(),
      leg1_close: 100, leg2_close: 105, spread_abs: 5, spread_pct: 5.0
    }));
    const unstableResult: PairSpreadQueryResult = {
      ...base,
      hours: 1, interval_minutes: 5, interval_seconds: 300,
      observed_at: unstablePoints[2].bucket_at,
      first_seen_at: unstablePoints[0].bucket_at,
      last_seen_at: unstablePoints[2].bucket_at,
      points: unstablePoints,
      funding_history: [], realtime_funding: []
    };
    const unstableCompare = {
      pairKey: "u",
      left: {
        exchange: base.leg1.exchange, market_type: "future", symbol: base.leg1.symbol, hours: 1, interval_minutes: 5, interval_seconds: 300,
        observed_at: unstablePoints[2].bucket_at, point_count: 3, first_seen_at: unstablePoints[0].bucket_at, last_seen_at: unstablePoints[2].bucket_at,
        premium_pct: { min: 0, max: 0, mean: 0, current: 0 }, current: null,
        points: unstablePoints.map((p) => ({ bucket_at: p.bucket_at, mark_price: 100, index_price: 100, premium_pct: 0, source: "bitget_mark_index" })),
        warnings: []
      },
      right: {
        exchange: base.leg2.exchange, market_type: "future", symbol: base.leg2.symbol, hours: 1, interval_minutes: 5, interval_seconds: 300,
        observed_at: unstablePoints[2].bucket_at, point_count: 3, first_seen_at: unstablePoints[0].bucket_at, last_seen_at: unstablePoints[2].bucket_at,
        premium_pct: { min: 0, max: 0, mean: 0, current: 0 }, current: null,
        points: [100, 105.5, 101].map((idxPx, i) => ({
          bucket_at: unstablePoints[i].bucket_at, mark_price: idxPx, index_price: idxPx, premium_pct: 0, source: "okx_mark_index"
        })),
        warnings: []
      },
      warnings: []
    };
    rerender(<PairSpreadChart result={unstableResult} premiumEnabled premiumSupported premiumCompare={unstableCompare} />);
    expect(chart.querySelector("path.pair-v1-baseline-line")).toBeTruthy();
    expect(chart.querySelector(".pair-v1-mispricing-band")).toBeNull();
    const readoutText = screen.getByTestId("pair-v1-readout").textContent ?? "";
    expect(readoutText).toContain("底线不稳·勿作回归锚");
    expect(readoutText).toContain("勿按底线做回归");
  });
});
