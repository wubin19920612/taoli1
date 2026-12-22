import { act, fireEvent, render, screen } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { BaselineSeries, createChart, HistogramSeries, LineSeries } from "lightweight-charts";
import { PairChartV2 } from "./PairChartV2";
import { binanceBybitFixture, chartFixture, chartMocks, markerMocks, premiumCompareFixture } from "./chartTestUtils";

beforeEach(() => { localStorage.clear(); chartMocks.length = 0; markerMocks.length = 0; vi.mocked(createChart).mockClear(); });
const props = () => {
  const result = chartFixture();
  return { result, points: result.points, labels: ["Binance BTC", "Bitget BTC"] as [string, string], loading: false,
    onSwap: vi.fn(), onLoadHours: vi.fn(), onRangeSelect: vi.fn(), onRangeClear: vi.fn() };
};

describe("PairChartV2", () => {
  it("draws and replaces the selected executable template converted to mid-price lines", () => {
    const p = props();
    const { rerender } = render(<PairChartV2 {...p} templateLines={{ open: 1.1, close: 0.3 }} />);
    const spread = chartMocks[0].series[0];
    expect(spread.createPriceLine).toHaveBeenCalledWith(expect.objectContaining({ title: "模板开仓线", price: 1.1, lineStyle: 2 }));
    expect(spread.createPriceLine).toHaveBeenCalledWith(expect.objectContaining({ title: "模板平仓线", price: 0.3 }));
    const autoscale = spread.applyOptions.mock.calls.find(([options]) => options.autoscaleInfoProvider)?.[0].autoscaleInfoProvider;
    expect(autoscale(() => ({ priceRange: { minValue: 0.8, maxValue: 1 } }))).toEqual({ priceRange: { minValue: 0.3, maxValue: 1.1 } });
    rerender(<PairChartV2 {...p} templateLines={{ open: -1.1, close: -0.3 }} />);
    expect(spread.removePriceLine).toHaveBeenCalledTimes(2);
    expect(spread.createPriceLine).toHaveBeenCalledWith(expect.objectContaining({ title: "模板开仓线", price: -1.1 }));
  });

  it("uses the v5 pane API, two axes, realtime rates, net bars and disposes the chart", () => {
    const p = props();
    const { unmount, rerender } = render(<PairChartV2 {...p} />);
    const chart = chartMocks[0];
    expect(chart.addSeries).toHaveBeenNthCalledWith(1, LineSeries, expect.objectContaining({ priceScaleId: "right", color: "#1D9E75" }), 0);
    expect(chart.addSeries).toHaveBeenNthCalledWith(2, LineSeries, expect.objectContaining({ priceScaleId: "left" }), 0);
    expect(chart.addSeries).toHaveBeenNthCalledWith(4, LineSeries, expect.anything(), 1);
    expect(chart.addSeries).toHaveBeenNthCalledWith(6, HistogramSeries, expect.anything(), 1);
    expect(chart.series[3].setData).toHaveBeenLastCalledWith([
      { time: Date.parse("2026-11-03T00:00:00Z") / 1000, value: 0.01 },
      { time: Date.parse("2026-11-03T00:05:00Z") / 1000, value: 0.02 }
    ]);
    expect(chart.series[4].setData).toHaveBeenLastCalledWith([
      { time: Date.parse("2026-11-03T00:00:00Z") / 1000, value: 0.03 },
      { time: Date.parse("2026-11-03T00:05:00Z") / 1000, value: 0.04 }
    ]);
    expect(chart.panes()[0].setStretchFactor).toHaveBeenCalledWith(0.7);
    expect(chart.panes()[1].setStretchFactor).toHaveBeenCalledWith(0.3);
    expect(chart.series[5].setData.mock.calls[0][0][0].value).toBeCloseTo(0.02);
    expect(vi.mocked(createChart).mock.calls[0][1]?.layout?.attributionLogo).not.toBe(false);
    rerender(<PairChartV2 {...p} points={[...p.points]} />);
    expect(createChart).toHaveBeenCalledTimes(1);
    expect(chart.scale.fitContent).toHaveBeenCalledTimes(1);
    unmount();
    expect(chart.remove).toHaveBeenCalledTimes(1);
    expect(chart.unsubscribeCrosshairMove).toHaveBeenCalledTimes(1);
    expect(chart.scale.unsubscribeVisibleLogicalRangeChange).toHaveBeenCalledTimes(1);
  });

  it("updates both price formats and last-value labels when the price magnitude changes", () => {
    const p = props();
    p.points = p.points.map((row) => ({ ...row, leg1_close: 78750, leg2_close: 78751 }));
    const { rerender } = render(<PairChartV2 {...p} />);
    const chart = chartMocks[0];
    for (const index of [1, 2]) {
      expect(chart.series[index].applyOptions).toHaveBeenCalledWith(expect.objectContaining({
        priceFormat: { type: "price", precision: 2, minMove: 0.01 }
      }));
      expect(chart.addSeries.mock.calls[index][1]).toMatchObject({ lastValueVisible: true });
    }
    for (const [value, precision] of [[1.2345, 4], [0.001234, 6]]) {
      rerender(<PairChartV2 {...p} points={p.points.map((row) => ({ ...row, leg1_close: value, leg2_close: value }))} />);
      for (const index of [1, 2]) expect(chart.series[index].applyOptions).toHaveBeenLastCalledWith(expect.objectContaining({
        priceFormat: { type: "price", precision, minMove: 10 ** -precision }
      }));
    }
  });

  it.each([145, 160, 167])("caps one more day at 168 hours from %s and explains disabled loading at the cap", async (hours) => {
    const p = props(); p.result.hours = hours;
    const { rerender } = render(<PairChartV2 {...p} />);
    fireEvent.click(screen.getByRole("button", { name: "再加载 1 天" }));
    expect(p.onLoadHours).toHaveBeenCalledTimes(1);
    expect(p.onLoadHours).toHaveBeenCalledWith(168);
    rerender(<PairChartV2 {...p} result={{ ...p.result, hours: 168 }} />);
    const more = screen.getByRole("button", { name: "再加载 1 天" });
    const sevenDays = screen.getByRole("button", { name: "加载至 7 天" });
    expect(more.hasAttribute("disabled")).toBe(true);
    expect(sevenDays.hasAttribute("disabled")).toBe(true);
    fireEvent.click(more); fireEvent.click(sevenDays);
    expect(p.onLoadHours).toHaveBeenCalledTimes(1);
    fireEvent.mouseEnter(more.parentElement!);
    expect((await screen.findByRole("tooltip")).textContent).toBe("超过 7 天后端会改为小时周期");
  });

  it("loads more, swaps, toggles series and manages empty/visible threshold lines", () => {
    const p = props(); render(<PairChartV2 {...p} />);
    const chart = chartMocks[0];
    fireEvent.click(screen.getByRole("button", { name: "再加载 1 天" }));
    fireEvent.click(screen.getByRole("button", { name: "加载至 7 天" }));
    expect(p.onLoadHours.mock.calls).toEqual([[28], [168]]);
    fireEvent.click(screen.getByRole("button", { name: "⇆ 切换" })); expect(p.onSwap).toHaveBeenCalledTimes(1);
    fireEvent.click(screen.getByRole("button", { name: "价格 A · Binance BTC" }));
    expect(chart.series[1].applyOptions).toHaveBeenLastCalledWith({ visible: false });
    expect(chart.series[0].createPriceLine).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole("button", { name: "设置" }));
    fireEvent.change(screen.getByRole("spinbutton", { name: "开仓阈值 (%)" }), { target: { value: "0.5" } });
    expect(chart.series[0].createPriceLine).toHaveBeenLastCalledWith(expect.objectContaining({ price: 0.5, lineVisible: true, title: "开仓阈值" }));
    expect(JSON.parse(localStorage.getItem("pair-chart-thresholds")!).open).toBe(0.5);
    fireEvent.click(screen.getByRole("button", { name: "阈值" }));
    expect(chart.series[0].createPriceLine).toHaveBeenLastCalledWith(expect.objectContaining({ lineVisible: false, axisLabelVisible: false }));
    fireEvent.change(screen.getByRole("spinbutton", { name: "开仓阈值 (%)" }), { target: { value: "" } });
    expect(JSON.parse(localStorage.getItem("pair-chart-thresholds")!).open).toBeNull();
    expect(chart.series[0].removePriceLine).toHaveBeenCalled();
  });

  it.each(["shift", "switch"])("selects a reverse range only on release (%s), preserves normal pan, and clears with Esc/button", (mode) => {
    const p = props(); const { unmount } = render(<PairChartV2 {...p} />);
    const host = screen.getByTestId("pair-chart-v2-canvas");
    fireEvent.mouseDown(host, { button: 0, clientX: 150, clientY: 50 });
    fireEvent.mouseUp(window, { button: 0, clientX: 450, clientY: 50 });
    expect(p.onRangeSelect).not.toHaveBeenCalled();
    if (mode === "switch") fireEvent.click(screen.getByRole("switch", { name: "区间" }));
    fireEvent.mouseDown(host, { button: 0, shiftKey: mode === "shift", clientX: 480, clientY: 50 });
    fireEvent.mouseMove(window, { clientX: 180, clientY: 50 });
    expect(screen.getByTestId("pair-v2-selection")).toBeTruthy();
    expect(p.onRangeSelect).not.toHaveBeenCalled();
    fireEvent.mouseUp(window, { button: 0, clientX: 180, clientY: 50 });
    const base = Date.parse("2026-11-03T00:00:00Z");
    expect(p.onRangeSelect).toHaveBeenCalledWith(base + 100_000, base + 400_000);
    expect(screen.getByTestId("pair-v2-selection").style.width).toBe("300px");
    fireEvent.keyDown(window, { key: "Escape" });
    expect(screen.queryByTestId("pair-v2-selection")).toBeNull(); expect(p.onRangeClear).toHaveBeenCalledTimes(1);
    fireEvent.click(screen.getByRole("button", { name: "清除" })); expect(p.onRangeClear).toHaveBeenCalledTimes(2);
    unmount(); fireEvent.keyDown(window, { key: "Escape" }); expect(p.onRangeClear).toHaveBeenCalledTimes(2);
  });

  it("shows raw leg prices and the most recent settled net fee at the crosshair", () => {
    render(<PairChartV2 {...props()} />);
    const hover = chartMocks[0].subscribeCrosshairMove.mock.calls[0][0];
    act(() => hover({ time: Date.parse("2026-11-03T00:05:00Z") / 1000, point: { x: 300, y: 30 } }));
    const tooltip = screen.getByRole("status").textContent;
    expect(tooltip).toContain("左价：101 · 右价：102");
    expect(tooltip).toContain("最近净结算：0.0200%");
    expect(tooltip).toContain("价差：0.9900%");
    act(() => hover({})); expect(screen.queryByRole("status")).toBeNull();
  });

  it("shows the last aligned settlement at or before the crosshair, formatted once in the browser's local timezone", () => {
    const p = props(); p.result = binanceBybitFixture();
    render(<PairChartV2 {...p} />);
    const hover = chartMocks[0].subscribeCrosshairMove.mock.calls[0][0];
    const local = (iso: string) => new Intl.DateTimeFormat("sv-SE", {
      year: "numeric", month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit", second: "2-digit", hourCycle: "h23"
    }).format(new Date(iso));
    const at = (iso: string) => act(() => hover({ time: Date.parse(iso) / 1000, point: { x: 300, y: 30 } }));
    at("2026-11-01T23:59:59Z");
    expect(screen.getByRole("status").textContent).toContain("最近净结算：—");
    at("2026-11-02T00:00:00Z");
    expect(screen.getByRole("status").textContent).toContain(`最近净结算：0.0000% (${local("2026-11-02T00:00:00Z")})`);
    at("2026-11-02T15:59:59Z");
    expect(screen.getByRole("status").textContent).toContain(`最近净结算：-0.0035% (${local("2026-11-02T08:00:00Z")})`);
    at("2026-11-02T16:00:00Z");
    expect(screen.getByRole("status").textContent).toContain(`最近净结算：0.0002% (${local("2026-11-02T16:00:00Z")})`);
    at("2026-11-02T20:00:00Z");
    expect(screen.getByRole("status").textContent).toContain(`最近净结算：0.0002% (${local("2026-11-02T16:00:00Z")})`);
    const chartOptions = vi.mocked(createChart).mock.calls[0][1]!;
    const time = Date.parse("2026-11-02T16:00:00Z") / 1000;
    expect((chartOptions.localization!.timeFormatter as (time: number) => string)(time)).toBe(local("2026-11-02T16:00:00Z"));
  });

  it("defaults to green/red net funding BaselineSeries and toggles split leg rates with persistence", () => {
    const p = props();
    render(<PairChartV2 {...p} />);
    const chart = chartMocks[0];
    expect(chart.addSeries).toHaveBeenNthCalledWith(7, BaselineSeries, expect.objectContaining({
      baseValue: { type: "price", price: 0 },
      topLineColor: "#22c55e",
      bottomLineColor: "#ef4444"
    }), 1);
    expect(chart.series[6].applyOptions).toHaveBeenLastCalledWith({ visible: true });
    expect(chart.series[3].applyOptions).toHaveBeenLastCalledWith({ visible: false });
    expect(chart.series[4].applyOptions).toHaveBeenLastCalledWith({ visible: false });
    expect(chart.series[5].applyOptions).toHaveBeenLastCalledWith({ visible: false });

    fireEvent.click(screen.getByRole("button", { name: "拆看两腿费率" }));
    expect(localStorage.getItem("pair-chart-v2-split-rates")).toBe("true");
    expect(chart.series[6].applyOptions).toHaveBeenLastCalledWith({ visible: false });
    expect(chart.series[3].applyOptions).toHaveBeenLastCalledWith({ visible: true });
    expect(chart.series[4].applyOptions).toHaveBeenLastCalledWith({ visible: true });
    expect(chart.series[5].applyOptions).toHaveBeenLastCalledWith({ visible: true });
  });

  it("overlays gray baseline in default 2pane, expands optional leg premiums to 3pane on demand, preserves visible range, and renders plain-Chinese readout", () => {
    const p = props();
    const onTogglePremium = vi.fn();
    const { rerender } = render(
      <PairChartV2 {...p} premiumEnabled={false} premiumSupported={true} onTogglePremium={onTogglePremium} />
    );
    const firstChart = chartMocks[0];
    expect(screen.getByTestId("pair-chart-v2").getAttribute("data-pane-mode")).toBe("2pane");
    const customRange = { from: Date.parse("2026-11-03T00:02:00Z") / 1000, to: Date.parse("2026-11-03T00:08:00Z") / 1000 };
    firstChart.scale.getVisibleRange.mockReturnValue(customRange);

    // Enabling premium overlay keeps clean 2pane by default (spread vs gray baseline + net funding) and auto-hides price A/B
    rerender(
      <PairChartV2
        {...p}
        premiumEnabled={true}
        premiumSupported={true}
        premiumCompare={premiumCompareFixture()}
        onTogglePremium={onTogglePremium}
      />
    );
    expect(chartMocks).toHaveLength(1);
    expect(screen.getByTestId("pair-chart-v2").getAttribute("data-pane-mode")).toBe("2pane");
    expect(firstChart.series[1].applyOptions).toHaveBeenLastCalledWith({ visible: false });
    expect(firstChart.series[2].applyOptions).toHaveBeenLastCalledWith({ visible: false });
    expect(firstChart.applyOptions).toHaveBeenLastCalledWith({ leftPriceScale: { visible: false } });
    expect(firstChart.series[7].applyOptions).toHaveBeenLastCalledWith({ visible: true });

    // Toggling 回归底线 hides series[7]
    fireEvent.click(screen.getByRole("button", { name: "回归底线" }));
    expect(firstChart.series[7].applyOptions).toHaveBeenLastCalledWith({ visible: false });
    fireEvent.click(screen.getByRole("button", { name: "回归底线" }));
    expect(firstChart.series[7].applyOptions).toHaveBeenLastCalledWith({ visible: true });

    // Expanding optional 两腿溢价 upgrades 2pane -> 3pane, preserves UTC visible range, and rebinds range selection
    fireEvent.click(screen.getByRole("button", { name: "两腿溢价" }));
    expect(chartMocks).toHaveLength(2);
    const secondChart = chartMocks[1];
    expect(screen.getByTestId("pair-chart-v2").getAttribute("data-pane-mode")).toBe("3pane");
    expect(secondChart.panes()[0].setStretchFactor).toHaveBeenCalledWith(0.42);
    expect(secondChart.panes()[1].setStretchFactor).toHaveBeenCalledWith(0.29);
    expect(secondChart.panes()[2].setStretchFactor).toHaveBeenCalledWith(0.29);
    expect(secondChart.scale.setVisibleRange).toHaveBeenCalledWith(customRange);
    expect(secondChart.scale.fitContent).not.toHaveBeenCalled();
    expect(secondChart.series[8].createPriceLine).toHaveBeenCalledWith(expect.objectContaining({ price: 0, title: "0% 现货基准" }));

    // Range selection must still work on the recreated 3-pane chart
    const host = screen.getByTestId("pair-chart-v2-canvas");
    fireEvent.mouseDown(host, { button: 0, shiftKey: true, clientX: 180, clientY: 50 });
    fireEvent.mouseMove(window, { clientX: 480, clientY: 50 });
    fireEvent.mouseUp(window, { button: 0, clientX: 480, clientY: 50 });
    expect(p.onRangeSelect).toHaveBeenCalledTimes(1);

    // Unified readout displays plain-Chinese spread vs baseline, real gap, leg premiums & net funding
    const hover = secondChart.subscribeCrosshairMove.mock.calls[0][0];
    act(() => hover({ time: Date.parse("2026-11-03T00:05:00Z") / 1000, point: { x: 300, y: 30 } }));
    const tooltip = screen.getByRole("status").textContent;
    expect(tooltip).toContain("回归底线(指数差)");
    expect(tooltip).toContain("真实偏离");
    expect(tooltip).toContain("比自家现货贵 0.10%（溢价）");
    expect(tooltip).toContain("比自家现货贵 1.05%（溢价）");
    expect(tooltip).toContain("实时净费率：+0.0200%（收息）");

    // Hovering an off-grid timestamp falls back to latestAt instead of flashing "—"
    act(() => hover({ time: Date.parse("2026-11-03T00:06:30Z") / 1000, point: { x: 350, y: 30 } }));
    const offGridReadout = screen.getByRole("status").textContent;
    expect(offGridReadout).toContain("盘面价差：0.9900%");
    expect(offGridReadout).toContain("左价：101");

    // Manual price override resets when disabling premium so default visible prices are restored
    fireEvent.click(screen.getByRole("button", { name: /价格 A/ }));
    fireEvent.click(screen.getByRole("button", { name: /价格 A/ }));
    rerender(<PairChartV2 {...p} premiumEnabled={false} premiumCompare={null} />);
    const thirdChart = chartMocks[2];
    expect(thirdChart.series[1].applyOptions).toHaveBeenLastCalledWith({ visible: true });
    expect(thirdChart.applyOptions).toHaveBeenLastCalledWith({ leftPriceScale: { visible: true } });
  });

  it("renders peak/trough spread turning point markers by default and toggles cleanly", () => {
    const p = props();
    const baseMs = Date.parse("2026-11-03T00:00:00Z");
    const wave = [1.2, 1.5, 1.92, 1.6, 1.3, 1.28, 1.5, 1.84, 1.4, 0.92, 1.3, 1.51, 1.39];
    p.points = wave.map((spread_pct, i) => ({
      bucket_at: new Date(baseMs + i * 300_000).toISOString(),
      leg1_close: 100,
      leg2_close: 100 * (1 + spread_pct / 100),
      spread_abs: spread_pct,
      spread_pct
    }));
    const { unmount } = render(<PairChartV2 {...p} />);
    const plugin = markerMocks[0];
    const latestMarkers = plugin.markers() as Array<{ position: string; color: string; text: string }>;
    expect(latestMarkers.some((m) => m.position === "aboveBar" && m.color === "#dc2626" && m.text === "+1.92%")).toBe(true);
    expect(latestMarkers.some((m) => m.position === "belowBar" && m.color === "#15803d" && m.text === "+0.92%")).toBe(true);

    fireEvent.click(screen.getByRole("button", { name: "转折点" }));
    expect(localStorage.getItem("pair-chart-v2-turning-points")).toBe("false");
    expect(plugin.markers()).toEqual([]);

    fireEvent.click(screen.getByRole("button", { name: "转折点" }));
    expect(plugin.markers().length).toBeGreaterThanOrEqual(2);
    unmount();
    expect(plugin.detach).toHaveBeenCalledTimes(1);
  });
});
