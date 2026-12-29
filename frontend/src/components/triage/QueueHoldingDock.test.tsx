import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { fetchWebAstroCards, type WebAstroCard, type WebAstroCardsListResponse } from "../../api/astroCards";
import { resetWindowFocusForTest } from "../../utils/pageVisibility";
import { QueueHoldingDock } from "./QueueHoldingDock";

vi.mock("../../api/astroCards", async () => {
  const actual = await vi.importActual<typeof import("../../api/astroCards")>("../../api/astroCards");
  return {
    ...actual,
    fetchWebAstroCards: vi.fn(),
  };
});

function mkHoldingCard(overrides: Partial<WebAstroCard> = {}): WebAstroCard {
  return {
    id: "c-openai",
    name: "OPENAI-OAI",
    type: "FR",
    buy_ex: "gc-gate",
    sell_ex: "gc-hl",
    venue_a: "gc-gate",
    venue_b: "gc-hl",
    route_variant: "gc",
    symbol_a: "OPENAI",
    symbol_b: "OAI",
    raw_symbol_a: "OPENAI_USDT",
    raw_symbol_b: "io:OAI",
    dex_a: null,
    dex_b: "io",
    status: true,
    disable_open: false,
    disable_close: false,
    state: "running",
    holding: true,
    leg_imbalance: false,
    open_condition_pct: 6.44,
    close_condition_pct: 5.05,
    open_auto: true,
    close_auto: true,
    raw_open_position: "0",
    raw_close_position: "Infinity",
    ratio_mode: true,
    regression_value: "1",
    rate_multiply: "1",
    effective_ratio_scale: "1",
    has_step_open: true,
    has_step_close: true,
    step_open_tiers: [{ position_raw: "0.93", pct: 6.44, limit_usdt: 5000, is_active: true }],
    step_close_tiers: [{ position_raw: "0.95", pct: 5.05, limit_usdt: 0, is_active: true }],
    step_open_limit_usdt: 5000,
    step_open_capped: false,
    open_spread_now: 6.9,
    close_spread_now: 7.15,
    gap_to_open: 0.46,
    gap_to_close: -2.1,
    qty_a: 1,
    qty_b: 1,
    avg_open_a: 1000,
    avg_open_b: 1070,
    mark_price_a: 1000,
    mark_price_b: 1070,
    leg_a_notional: 1200,
    leg_b_notional: 1200,
    leg_a_mark_notional: 1200,
    leg_b_mark_notional: 1200,
    notional_usdt: 1200,
    utilization_pct: 24,
    max_trade_usdt: 500,
    min_notional: 100,
    max_notional: 25000,
    leverage: 3,
    unrealized_usdt: 12,
    astro_profit: 15,
    realized_profit: 0,
    premium_pct_a: -0.2,
    premium_pct_b: 0.1,
    premium_source_a: "native",
    premium_source_b: "native",
    funding_rate_a: -0.05,
    funding_rate_b: 0.06,
    funding_diff_pct: 0.11,
    funding_interval_h_a: 8,
    funding_interval_h_b: 1,
    net_funding_hourly_pct: 0.11,
    next_funding_at_a: null,
    next_funding_at_b: null,
    next_settlement_in_s: 3600,
    risk: {
      is_estimate: false,
      mmr_assumption_pct: 5,
      liq_px_a: null,
      liq_px_b: null,
      liq_dist_pct_a: 25,
      liq_dist_pct_b: 25,
      est_margin_usage_pct_a: null,
      est_margin_usage_pct_b: null,
      worst_liq_dist_pct: 25,
      liq_level: "safe",
      liq_note: "安全",
      adl_proxy_scope: "market",
      adl_proxy_score: 10,
      adl_proxy_level: "LOW",
      adl_proxy_drivers: [],
      adl_proxy_note: "",
    },
    config_fingerprint: "fp-1",
    has_unresolved_op: false,
    unresolved_op_id: null,
    snapshot_age_s: 1,
    cache_age_ms: 500,
    stale: false,
    metric_error: "",
    missing_fields: [],
    ...overrides,
  };
}

function mkListResp(cards: WebAstroCard[]): WebAstroCardsListResponse {
  return {
    cards,
    total_count: cards.length,
    filtered_count: cards.length,
    fetched_at_ms: Date.now(),
    cache_age_ms: 200,
    unknown_card_ids: [],
    switch: {
      effective: true,
      env_enabled: true,
      runtime_enabled: true,
      dry_run_only: false,
      single_worker_ok: true,
      allow_enable_live: false,
      max_leverage: 10,
      large_cap_usdt: 5000,
      est_mmr_pct: 5,
      changed_at: null,
      changed_by: "",
      write_generation: 1,
      reason: "",
    },
  };
}

describe("QueueHoldingDock (#T051)", () => {
  const mockedFetch = vi.mocked(fetchWebAstroCards);

  beforeEach(() => {
    localStorage.clear();
    resetWindowFocusForTest();
    mockedFetch.mockReset();
    Object.defineProperty(document, "visibilityState", { configurable: true, value: "visible" });
  });

  afterEach(() => {
    vi.useRealTimers();
  });

  it("renders holding summary, step tag, near-close and guardian/liq badges, and persists collapse state", async () => {
    const cards: WebAstroCard[] = [
      mkHoldingCard(),
      mkHoldingCard({
        id: "c-init",
        name: "INIT-INIT",
        type: "FF",
        buy_ex: "gc-okx",
        sell_ex: "gc-gate",
        dex_b: null,
        ratio_mode: false,
        has_step_open: false,
        has_step_close: false,
        notional_usdt: 800,
        close_condition_pct: 0.4,
        close_spread_now: 0.52,
        gap_to_close: -0.12,
        net_funding_hourly_pct: -0.04,
      }),
      mkHoldingCard({
        id: "c-danger",
        name: "RISK-RISK",
        type: "FF",
        buy_ex: "binance",
        sell_ex: "bybit",
        dex_b: null,
        ratio_mode: false,
        notional_usdt: 500,
        has_step_close: false,
        close_condition_pct: 1.0,
        close_spread_now: 1.6,
        gap_to_close: -0.6,
        guardian: {
          verdict: "EXIT_NOW",
          severity: "red",
          label: "建议平仓",
          primary_rule: "INDEX_SEVERED",
          primary_reason: "指数锚点脱钩",
          bleed_24h_usdt: -25,
          f24_pct: -2.5,
          adverse_dev_pct: 1.2,
          data_degraded: false,
          evidence_count: 1,
          post_close_hygiene: false,
          hygiene_message: "",
          evaluated_at_ms: Date.now(),
        },
        risk: {
          ...mkHoldingCard().risk,
          liq_level: "danger",
          liq_note: "强平接近",
        },
      }),
      mkHoldingCard({ id: "c-empty", name: "SKIP-SKIP", holding: false, notional_usdt: 0 }),
    ];
    mockedFetch.mockResolvedValue(mkListResp(cards));
    const onOpenDestination = vi.fn();

    render(<QueueHoldingDock stealthMode={false} onOpenDestination={onOpenDestination} />);

    expect(await screen.findByText(/持仓 \(3\)/)).toBeTruthy();
    expect(mockedFetch).toHaveBeenCalledWith({ state: "holding" });
    expect(screen.getByText(/总 2\.5k U/)).toBeTruthy();
    expect(screen.getByText(/1 告警/)).toBeTruthy();
    expect(screen.getByText(/1 近清仓/)).toBeTruthy();
    // 严重度排序：RISK(告警) -> INIT(近清仓) -> OPENAI(普通)
    const rows = screen.getAllByTestId("queue-holding-dock-row");
    expect(rows).toHaveLength(3);
    expect(rows[0].textContent).toContain("RISK");
    expect(rows[0].textContent).toContain("保镖·平");
    expect(rows[0].textContent).toContain("强平危");
    expect(rows[1].textContent).toContain("INIT");
    expect(rows[1].textContent).toContain("差 0.12%");
    expect(rows[2].textContent).toContain("OPENAI-OAI");
    expect(rows[2].textContent).toContain("+6.90%/+7.15%");
    expect(rows[2].textContent).toContain("开 +6.44%");
    expect(rows[2].textContent).toContain("清 +5.05%");
    expect(rows[2].textContent).toContain("[梯]");
    expect(rows[2].textContent).toContain("离清 +2.10%");
    expect(rows[2].textContent).toContain("资费 +0.110%/h");
    expect(rows[2].textContent).toContain("-0.050/8h|+0.060/1h");
    expect(rows[2].querySelector(".qhd-leg-iv.is-iv-1h")).not.toBeNull();

    // 点击持仓整行 -> 主窗打开 Astro 卡片详情；点击 📈 -> 主窗打开价差曲线图
    fireEvent.click(rows[2].querySelector(".qhd-row-main")!);
    expect(onOpenDestination).toHaveBeenCalledWith("/?page=astro-cards&card_id=c-openai");

    const chartBtn = rows[2].querySelector(".qhd-chart-btn")!;
    fireEvent.click(chartBtn);
    expect(onOpenDestination).toHaveBeenLastCalledWith(expect.stringContaining("page=pair-monitor"));
    expect(onOpenDestination.mock.calls[1][0]).toContain("leg2_dex=io");

    // 点击汇总条折叠并持久化到 localStorage
    fireEvent.click(screen.getByTestId("queue-holding-dock-toggle"));
    expect(screen.queryByTestId("queue-holding-dock-list")).toBeNull();
    expect(localStorage.getItem("taoli1:triage-queue-holding-dock-open.v1")).toBe("false");
  });

  it("collapses to compact 28px bar when zero holdings and degrades silently on fetch failure", async () => {
    mockedFetch.mockRejectedValueOnce(new Error("network down"));
    const onOpenDestination = vi.fn();

    render(<QueueHoldingDock stealthMode={false} onOpenDestination={onOpenDestination} />);

    await waitFor(() => {
      expect(screen.getByText(/当前无持仓/)).toBeTruthy();
      expect(screen.getByText("离线")).toBeTruthy();
    });
    expect(screen.getByTestId("queue-holding-dock").getAttribute("data-empty")).toBe("true");
  });

  it("pauses 8s polling when document is hidden and refreshes immediately when visible again", async () => {
    vi.useFakeTimers();
    mockedFetch.mockResolvedValue(mkListResp([mkHoldingCard()]));

    render(<QueueHoldingDock stealthMode={true} onOpenDestination={vi.fn()} />);
    await act(async () => {
      await Promise.resolve();
    });
    expect(mockedFetch).toHaveBeenCalledTimes(1);
    expect(screen.getByText("Pos (1)")).toBeTruthy();

    Object.defineProperty(document, "visibilityState", { configurable: true, value: "hidden" });
    await act(async () => {
      document.dispatchEvent(new Event("visibilitychange"));
      await vi.advanceTimersByTimeAsync(24_000);
    });
    expect(mockedFetch).toHaveBeenCalledTimes(1);

    Object.defineProperty(document, "visibilityState", { configurable: true, value: "visible" });
    await act(async () => {
      document.dispatchEvent(new Event("visibilitychange"));
      await Promise.resolve();
    });
    expect(mockedFetch).toHaveBeenCalledTimes(2);
  });

  it("ignores placeholder close thresholds on disable_close or paused holding cards", async () => {
    const cards: WebAstroCard[] = [
      mkHoldingCard({
        id: "c-no-close",
        name: "CARRY-CARRY",
        disable_close: true,
        status: true,
        close_auto: true,
        has_step_close: true,
        close_condition_pct: 0.4,
        close_spread_now: 0.45,
        gap_to_close: -0.05,
        notional_usdt: 900,
      }),
      mkHoldingCard({
        id: "c-paused-hold",
        name: "PAUSED-PAUSED",
        disable_close: false,
        status: false,
        close_auto: true,
        has_step_close: false,
        close_condition_pct: 0.5,
        close_spread_now: 0.48,
        gap_to_close: 0.02,
        notional_usdt: 600,
      }),
    ];
    mockedFetch.mockResolvedValue(mkListResp(cards));

    render(<QueueHoldingDock stealthMode={false} onOpenDestination={vi.fn()} />);

    expect(await screen.findByText(/持仓 \(2\)/)).toBeTruthy();
    expect(screen.queryByText(/近清仓/)).toBeNull();
    expect(screen.queryByText(/已达清/)).toBeNull();

    const rows = screen.getAllByTestId("queue-holding-dock-row");
    expect(rows[0].textContent).toContain("CARRY");
    expect(rows[0].textContent).toContain("禁平");
    expect(rows[0].textContent).not.toContain("清 +0.40%");
    expect(rows[0].textContent).not.toContain("差 0.05%");
    expect(rows[0].className).not.toContain("is-warn");

    expect(rows[1].textContent).toContain("PAUSED");
    expect(rows[1].textContent).toContain("已暂停");
    expect(rows[1].textContent).not.toContain("清 +0.50%");
    expect(rows[1].textContent).not.toContain("已达清");
    expect(rows[1].className).not.toContain("is-warn");
  });
});
