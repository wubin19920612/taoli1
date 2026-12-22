import { act, cleanup } from "@testing-library/react";
import { message } from "antd";
import { afterEach, vi } from "vitest";
import { createMockChart, createMockSeriesMarkers } from "../src/components/pairChartV2/chartTestUtils";

vi.mock("lightweight-charts", async (importOriginal) => ({
  ...await importOriginal<typeof import("lightweight-charts")>(),
  createChart: vi.fn(createMockChart),
  createSeriesMarkers: vi.fn(createMockSeriesMarkers)
}));

afterEach(() => {
  cleanup();
  act(() => {
    message.destroy();
  });
});

Object.defineProperty(window, "matchMedia", {
  writable: true,
  value: vi.fn().mockImplementation((query: string) => ({
    matches: false,
    media: query,
    onchange: null,
    addListener: vi.fn(),
    removeListener: vi.fn(),
    addEventListener: vi.fn(),
    removeEventListener: vi.fn(),
    dispatchEvent: vi.fn()
  }))
});

class ResizeObserverMock {
  observe() {}
  unobserve() {}
  disconnect() {}
}

Object.defineProperty(window, "ResizeObserver", {
  writable: true,
  value: ResizeObserverMock
});

Object.defineProperty(window, "getComputedStyle", {
  writable: true,
  value: vi.fn().mockImplementation(() => ({
    getPropertyValue: vi.fn().mockReturnValue(""),
    width: "0px",
    height: "0px",
    overflow: "hidden",
    overflowX: "hidden",
    overflowY: "hidden"
  }))
});
