import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { AmbushBoardResponse } from "../../api/triage";
import { TriageAmbushPanel } from "./TriageAmbushPanel";

const mockGetTriageAmbush = vi.fn();
const mockPreviewWebAstroDraft = vi.fn();
const mockConfirmWebAstroDraft = vi.fn();

vi.mock("../../api/triage", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../../api/triage")>();
  return {
    ...actual,
    getTriageAmbush: (...args: unknown[]) => mockGetTriageAmbush(...args),
    previewWebAstroDraft: (...args: unknown[]) => mockPreviewWebAstroDraft(...args),
    confirmWebAstroDraft: (...args: unknown[]) => mockConfirmWebAstroDraft(...args)
  };
});

function sampleBoard(nowMs = Date.now()): AmbushBoardResponse {
  return {
    warming_up: false,
    generated_at_ms: nowMs,
    schema_version: 1,
    summary: { count: 1, a_ready: 1, b_ready: 1, muted_hidden: 0 },
    items: [
      {
        pair_key: "BTWUSDT|binance:future--gate:future",
        symbol: "BTWUSDT",
        legs: {
          x: {
            exchange: "binance",
            raw_symbol: "BTWUSDT",
            interval_h: 1,
            cap_pct: 2.0,
            cap_h_pct: 2.0,
            cap_source: "AUTHORITATIVE",
            premium_pct: -0.8,
            funding_h_pct: -0.2,
            phase: "STABLE"
          },
          y: {
            exchange: "hyperliquid",
            hl_dex: "xyz",
            raw_symbol: "xyz:BTW",
            interval_h: 1,
            cap_pct: 0.5,
            cap_h_pct: 0.5,
            cap_source: "HL_EMPIRICAL_SOFT_CAP",
            hl_soft_cap_pct: 0.5,
            premium_pct: -0.3,
            funding_h_pct: -0.05,
            phase: "STABLE"
          }
        },
        cracks: [
          {
            kind: "CAP_MISMATCH",
            sub_kind: "HL_SOFT_CAP_PINNED_VS_CEX",
            score: 21.0,
            badge_text: "⚡ HL软顶±0.50%/h vs binance±2.00%/h"
          }
        ],
        volcano: {
          peak72_pct: 6.2,
          waves_72h: 14,
          rev_ratio: 0.86,
          alpha: 0.25,
          tau: 0.05,
          sparkline_96: [0.2, 1.5, 4.2, 0.4, 3.1]
        },
        index: { split_pct: 0.08, prem_source: "native" },
        plan_a: {
          route_key: "BTWUSDT|binance:future->hl:xyz:future|FF",
          buy_token: "binance",
          sell_token: "hl:xyz",
          status: "READY",
          executable: true,
          prem_edge_pct: 0.5,
          carry_h_pct: 0.15,
          carry_gain_pct: 1.2,
          score_prem: 14.5,
          negative_ticket: true,
          negative_ticket_warning: "⚠️ 负门票建卡：自动禁自动平仓，拉阔后需手动平仓/解禁",
          tiers: [{ label: "A", open_pct: -0.35, close_pct: -2.5, close_basis: "plan_a", hit_ratio: 0.65, ev_pct: 0.57 }],
          toxic: { flag: false, n: 0, prefill_blocked: false },
          invalidation: { state: "valid", reasons: [] },
          draft_prefill: {
            symbol: "BTWUSDT",
            pair_type: "FF",
            pair_name: "BTW",
            buy_exchange: "binance",
            sell_exchange: "hyperliquid",
            card_variant: "non_gc",
            open_spread_pct: -0.35,
            close_spread_pct: -2.5,
            max_trade_usdt: 300,
            min_notional: 15,
            max_notional: 50,
            leverage: 3,
            disable_close: true,
            strategy_intent: "REVERSE_FUNDING_CAPTURE",
            buy_raw_symbol: "BTWUSDT",
            sell_raw_symbol: "xyz:BTW",
            buy_market_type: "future",
            sell_market_type: "future",
            sell_hl_dex: "xyz"
          }
        },
        plan_b: {
          route_key: "BTWUSDT|hl:xyz:future->binance:future|FF",
          buy_token: "hl:xyz",
          sell_token: "binance",
          status: "READY",
          executable: true,
          prem_edge_pct: 1.2,
          rho: 0.92,
          carry_h_pct: 0.05,
          carry_gain_pct: 0.2,
          score_prem: 12.0,
          tiers: [
            { label: "T1", open_pct: 2.2, close_pct: 0.5, close_basis: "censor_floor" },
            { label: "T2", open_pct: 3.1, close_pct: 0.5, close_basis: "censor_floor" },
            { label: "T3", open_pct: 4.5, close_pct: 0.5, close_basis: "censor_floor" }
          ],
          toxic: { flag: false, n: 0, prefill_blocked: false },
          invalidation: { state: "valid", reasons: [] },
          draft_prefill: {
            symbol: "BTWUSDT",
            pair_type: "FF",
            pair_name: "BTW",
            buy_exchange: "hyperliquid",
            sell_exchange: "binance",
            card_variant: "non_gc",
            open_spread_pct: 3.1,
            close_spread_pct: 0.5,
            max_trade_usdt: 300,
            min_notional: 15,
            max_notional: 50,
            leverage: 3,
            disable_close: false,
            strategy_intent: "SPREAD_REVERSION",
            buy_raw_symbol: "xyz:BTW",
            sell_raw_symbol: "BTWUSDT",
            buy_market_type: "future",
            sell_market_type: "future",
            buy_hl_dex: "xyz"
          },
          step_open_prefill: {
            tiers: [
              { label: "T1", open_pct: 2.2, weight_pct: 30 },
              { label: "T2", open_pct: 3.1, weight_pct: 30 },
              { label: "T3", open_pct: 4.5, weight_pct: 40 }
            ],
            close_pct: 0.5
          }
        },
        score: 84,
        current_spread_pct: 0.42,
        stage: "flat",
        data_degraded: false,
        degraded_reasons: [],
        updated_at_ms: nowMs
      }
    ]
  };
}

describe("TriageAmbushPanel (#T068)", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    mockGetTriageAmbush.mockResolvedValue(sampleBoard());
  });

  afterEach(() => {
    cleanup();
  });

  it("renders A/B plans, HL empirical soft cap badge, negative ticket warning, and 3-tier stepOpen toggle", async () => {
    const onOpenDraft = vi.fn();
    render(
      <TriageAmbushPanel
        active
        onInspectRoute={vi.fn()}
        onOpenChart={vi.fn()}
        onOpenDraft={onOpenDraft}
      />
    );

    await waitFor(() => {
      expect(screen.getByTestId("ambush-card-BTWUSDT")).toBeTruthy();
    });
    expect(screen.getByTestId("ambush-hl-softcap-BTWUSDT").textContent).toContain("软顶 ≈±0.50%/1h");
    expect(screen.getByTestId("ambush-neg-ticket-BTWUSDT").textContent).toContain("负门票建卡");

    // 切至 3 档 stepOpen 后点建卡，断言传出 useStepOpen=true 且 3 档权重和 100%
    const toggleBox = screen.getByTestId("ambush-step-toggle-BTWUSDT");
    fireEvent.click(toggleBox.querySelectorAll("button")[1]);
    fireEvent.click(screen.getByTestId("ambush-create-b-BTWUSDT"));

    await waitFor(() => {
      expect(onOpenDraft).toHaveBeenCalledTimes(1);
    });
    const sel = onOpenDraft.mock.calls[0][0];
    expect(sel.planKind).toBe("B");
    expect(sel.useStepOpen).toBe(true);
    expect(sel.stepOpenPrefill.tiers).toHaveLength(3);
  });

  it("runs sequential batch multi-route creation for A+B dual directions and reports per-card outcomes without swallowing errors", async () => {
    mockPreviewWebAstroDraft
      .mockResolvedValueOnce({
        draft_id: "d-a",
        pair_name: "BTW",
        expected_action: "CREATE_PAUSED"
      })
      .mockRejectedValueOnce(new Error("409 已存在同路线运行中卡片"));
    mockConfirmWebAstroDraft.mockResolvedValueOnce({
      ok: true,
      card_id: "card-a-1",
      message: "已安全创建暂停态 Astro 卡 BTW"
    });

    render(
      <TriageAmbushPanel
        active
        onInspectRoute={vi.fn()}
        onOpenChart={vi.fn()}
        onOpenDraft={vi.fn()}
      />
    );

    await waitFor(() => {
      expect(screen.getByTestId("ambush-batch-check-a-BTWUSDT")).toBeTruthy();
    });

    fireEvent.click(screen.getByTestId("ambush-batch-check-a-BTWUSDT"));
    fireEvent.click(screen.getByTestId("ambush-batch-check-b-BTWUSDT"));
    expect(screen.getByTestId("ambush-batch-bar")).toBeTruthy();

    fireEvent.click(screen.getByTestId("ambush-batch-open-btn"));
    fireEvent.click(screen.getByTestId("ambush-batch-confirm-btn"));

    await waitFor(() => {
      expect(screen.getByTestId("ambush-batch-status-0").textContent).toContain("[success]");
      expect(screen.getByTestId("ambush-batch-status-1").textContent).toContain("[skipped]");
      expect(screen.getByTestId("ambush-batch-status-1").textContent).toContain("409");
    });
    expect(mockPreviewWebAstroDraft).toHaveBeenCalledTimes(2);
    expect(mockConfirmWebAstroDraft).toHaveBeenCalledTimes(1);
  });

  it("renders compact 360px mode with back button", async () => {
    const onBack = vi.fn();
    render(
      <TriageAmbushPanel
        active
        compact
        stealthMode
        onBack={onBack}
        onInspectRoute={vi.fn()}
        onOpenChart={vi.fn()}
        onOpenDraft={vi.fn()}
      />
    );

    await waitFor(() => {
      expect(screen.getByTestId("triage-ambush-back-btn")).toBeTruthy();
    });
    expect(screen.getByTestId("triage-ambush-panel").className).toContain("is-compact");
    fireEvent.click(screen.getByTestId("triage-ambush-back-btn"));
    expect(onBack).toHaveBeenCalledTimes(1);
  });
});
