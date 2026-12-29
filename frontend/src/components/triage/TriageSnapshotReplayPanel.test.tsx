import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import type { TriageSnapshotsResponse } from "../../api/triage";
import { TriageSnapshotReplayPanel } from "./TriageSnapshotReplayPanel";

const mockGetTriageSnapshots = vi.fn();

vi.mock("../../api/triage", async () => {
  const actual = await vi.importActual<typeof import("../../api/triage")>("../../api/triage");
  return {
    ...actual,
    getTriageSnapshots: (...args: unknown[]) => mockGetTriageSnapshots(...args)
  };
});

function buildSample(hours: number): TriageSnapshotsResponse {
  const nowMs = Date.UTC(2026, 11, 29, 5, 40, 0);
  return {
    generated_at_ms: nowMs,
    hours,
    limit: 120,
    truncated: false,
    summary: {
      symbol_count: 2,
      occurrence_count: 3,
      in_queue_count: 1,
      effective_count: 1,
      still_high_count: 0,
      false_pulse_count: 1,
      evaluated_count: 2,
      effective_rate_pct: 33.3
    },
    groups: [
      {
        symbol: "NVDUSDT",
        primary_route_key: "rk-nvd",
        route_label: "BY → BG",
        route: {
          symbol: "NVDUSDT",
          pair_type: "FF",
          buy_exchange: "bybit",
          buy_market_type: "future",
          sell_exchange: "bitget",
          sell_market_type: "future"
        },
        occurrence_count: 2,
        latest_ts_ms: nowMs - 10 * 60_000,
        in_queue: true,
        verdict: "IN_QUEUE",
        verdict_label: "仍在窗口",
        latest_open_spread_pct: 4.74,
        now_open_spread_pct: 2.78,
        now_close_spread_pct: 2.85,
        spread_delta_pct: 1.89,
        now: {
          open_spread_pct: 2.78,
          close_spread_pct: 2.85,
          buy_premium_pct: 0.1,
          sell_premium_pct: 2.51,
          premium_diff_pct: 2.41,
          buy_funding_rate_pct: 0.01,
          sell_funding_rate_pct: 0.09,
          buy_funding_interval_hours: 8,
          sell_funding_interval_hours: 8,
          net_funding_hourly_pct: 0.01,
          in_queue: true,
          stale: false
        },
        occurrences: [
          {
            id: "occ-2",
            snapshot_id: 2,
            wave_id: "w-2",
            signal_id: "s-2",
            symbol: "NVDUSDT",
            pair_type: "FF",
            route_key: "rk-nvd",
            route_label: "BY → BG",
            route: {
              symbol: "NVDUSDT",
              pair_type: "FF",
              buy_exchange: "bybit",
              buy_market_type: "future",
              sell_exchange: "bitget",
              sell_market_type: "future"
            },
            first_seen_ms: nowMs - 10 * 60_000,
            last_seen_ms: nowMs,
            exited_at_ms: null,
            duration_s: 600,
            in_queue: true,
            tier: "S",
            source_kind: "both",
            source_label: "双中·S",
            entry_open_spread_pct: 4.74,
            peak_open_spread_pct: 4.98,
            entry_cost_pct: 0.15,
            entry_carry_8h_pct: 0.08,
            now_open_spread_pct: 2.78,
            now_close_spread_pct: 2.85,
            now_premium_diff_pct: 2.41,
            now_net_funding_hourly_pct: 0.01,
            now_stale: false,
            funding_realized_pct: 0,
            settled_n: 0,
            est_pnl_now_pct: 1.74,
            mfe_pct: 1.92,
            mae_pct: -0.05,
            verdict: "IN_QUEUE",
            verdict_label: "仍在窗口",
            close_reason: null,
            group_seq: 2
          },
          {
            id: "occ-1",
            snapshot_id: 1,
            wave_id: "w-1",
            signal_id: "s-1",
            symbol: "NVDUSDT",
            pair_type: "FF",
            route_key: "rk-nvd",
            route_label: "BY → BG",
            route: {
              symbol: "NVDUSDT",
              pair_type: "FF",
              buy_exchange: "bybit",
              buy_market_type: "future",
              sell_exchange: "bitget",
              sell_market_type: "future"
            },
            first_seen_ms: nowMs - 120 * 60_000,
            last_seen_ms: nowMs - 105 * 60_000,
            exited_at_ms: nowMs - 105 * 60_000,
            duration_s: 900,
            in_queue: false,
            tier: "J",
            source_kind: "v23_only",
            source_label: "v2.3·J",
            entry_open_spread_pct: 3.6,
            peak_open_spread_pct: 3.95,
            entry_cost_pct: 0.15,
            entry_carry_8h_pct: 0.05,
            now_open_spread_pct: 2.78,
            now_close_spread_pct: 2.85,
            now_premium_diff_pct: 2.41,
            now_net_funding_hourly_pct: 0.01,
            now_stale: false,
            funding_realized_pct: 0,
            settled_n: 0,
            est_pnl_now_pct: 0.6,
            mfe_pct: 0.95,
            mae_pct: -0.1,
            verdict: "EFFECTIVE",
            verdict_label: "通知有效",
            close_reason: "v23_only_exit",
            group_seq: 1
          }
        ]
      },
      {
        symbol: "SKYAIUSDT",
        primary_route_key: "rk-sky",
        route_label: "BN → Gate",
        route: {
          symbol: "SKYAIUSDT",
          pair_type: "FF",
          buy_exchange: "binance",
          buy_market_type: "future",
          sell_exchange: "gate",
          sell_market_type: "future"
        },
        occurrence_count: 1,
        latest_ts_ms: nowMs - 60 * 60_000,
        in_queue: false,
        verdict: "FALSE_PULSE",
        verdict_label: "假脉冲",
        latest_open_spread_pct: 1.18,
        now_open_spread_pct: 0.09,
        now_close_spread_pct: 0.21,
        spread_delta_pct: 0.97,
        now: {
          open_spread_pct: 0.09,
          close_spread_pct: 0.21,
          buy_premium_pct: 0,
          sell_premium_pct: 0.04,
          premium_diff_pct: 0.04,
          buy_funding_rate_pct: 0,
          sell_funding_rate_pct: 0.01,
          buy_funding_interval_hours: 4,
          sell_funding_interval_hours: 4,
          net_funding_hourly_pct: 0.0025,
          in_queue: false,
          stale: false
        },
        occurrences: [
          {
            id: "occ-3",
            snapshot_id: 3,
            wave_id: "w-3",
            signal_id: "s-3",
            symbol: "SKYAIUSDT",
            pair_type: "FF",
            route_key: "rk-sky",
            route_label: "BN → Gate",
            route: {
              symbol: "SKYAIUSDT",
              pair_type: "FF",
              buy_exchange: "binance",
              buy_market_type: "future",
              sell_exchange: "gate",
              sell_market_type: "future"
            },
            first_seen_ms: nowMs - 60 * 60_000,
            last_seen_ms: nowMs - 59 * 60_000,
            exited_at_ms: nowMs - 59 * 60_000,
            duration_s: 48,
            in_queue: false,
            tier: "J",
            source_kind: "legacy_only",
            source_label: "仅旧·J",
            entry_open_spread_pct: 1.18,
            peak_open_spread_pct: 1.18,
            entry_cost_pct: 0.15,
            entry_carry_8h_pct: 0.02,
            now_open_spread_pct: 0.09,
            now_close_spread_pct: 0.21,
            now_premium_diff_pct: 0.04,
            now_net_funding_hourly_pct: 0.0025,
            now_stale: false,
            funding_realized_pct: 0,
            settled_n: 0,
            est_pnl_now_pct: -0.05,
            mfe_pct: 0.14,
            mae_pct: -0.1,
            verdict: "FALSE_PULSE",
            verdict_label: "假脉冲",
            close_reason: "dip",
            group_seq: 1
          }
        ]
      }
    ],
    occurrences: []
  };
}

describe("TriageSnapshotReplayPanel", () => {
  beforeEach(() => {
    mockGetTriageSnapshots.mockReset();
    mockGetTriageSnapshots.mockImplementation(async (hours: number) => {
      const resp = buildSample(hours);
      resp.occurrences = resp.groups.flatMap((g) => g.occurrences);
      return resp;
    });
  });

  it("renders grouped view, switches to 72h & timeline stream, and triggers actions", async () => {
    const onInspectRoute = vi.fn();
    const onOpenChart = vi.fn();
    const onQuickCreate = vi.fn();
    const onBack = vi.fn();

    render(
      <TriageSnapshotReplayPanel
        active
        compact
        onBack={onBack}
        onInspectRoute={onInspectRoute}
        onOpenChart={onOpenChart}
        onQuickCreate={onQuickCreate}
      />
    );

    await waitFor(() => {
      expect(screen.getByTestId("triage-snap-summary").textContent).toContain("2 标 · 3 次出现");
    });
    expect(screen.getByText("双中·S")).toBeTruthy();
    expect(screen.getByText("v2.3·J")).toBeTruthy();

    fireEvent.click(screen.getByRole("button", { name: "看研判" }));
    fireEvent.click(screen.getByRole("button", { name: "价差图" }));
    fireEvent.click(screen.getByRole("button", { name: "+ 建卡" }));
    expect(onInspectRoute).toHaveBeenCalledTimes(1);
    expect(onOpenChart).toHaveBeenCalledTimes(1);
    expect(onQuickCreate).toHaveBeenCalledTimes(1);

    fireEvent.click(screen.getByTestId("triage-snap-win-72h"));
    await waitFor(() => expect(mockGetTriageSnapshots).toHaveBeenCalledWith(72, 120, expect.any(AbortSignal)));

    fireEvent.click(screen.getByTestId("triage-snap-mode-stream"));
    expect(screen.getByText("仅旧·J")).toBeTruthy();

    fireEvent.click(screen.getByTestId("triage-snap-back-btn"));
    expect(onBack).toHaveBeenCalledTimes(1);
  });
});
