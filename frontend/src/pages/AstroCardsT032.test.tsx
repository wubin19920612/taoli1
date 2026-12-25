import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import {
  fetchWebAstroCards,
  type WebAstroCard,
  type WebAstroSwitchStatus,
} from "../api/astroCards";
import { fetchLiqRiskOverview } from "../api/liqRisk";
import { astroCardsStore } from "../stores/astroCardsStore";
import { AstroCardsPage } from "./AstroCardsPage";

vi.mock("../api/astroCards", async () => {
  const actual = await vi.importActual<typeof import("../api/astroCards")>("../api/astroCards");
  return {
    ...actual,
    fetchWebAstroCards: vi.fn(),
  };
});

vi.mock("../api/liqRisk", async () => {
  const actual = await vi.importActual<typeof import("../api/liqRisk")>("../api/liqRisk");
  return {
    ...actual,
    fetchLiqRiskOverview: vi.fn(),
  };
});

function makeSwitch(): WebAstroSwitchStatus {
  return {
    effective: false,
    env_enabled: false,
    runtime_enabled: false,
    dry_run_only: false,
    single_worker_ok: true,
    allow_enable_live: false,
    allow_delete_card: false,
    delete_effective: false,
    allow_safe_close: false,
    safe_close_effective: false,
    safe_close_max_buffer_pct: 3,
    confirm_delete: true,
    confirm_toggle: true,
    max_leverage: 10,
    large_cap_usdt: 1000,
    est_mmr_pct: 1,
    changed_at: null,
    changed_by: "",
    write_generation: 0,
    reason: "只读测试",
  };
}

function makeCard(id: string, name: string, overrides: Partial<WebAstroCard> = {}): WebAstroCard {
  return {
    id,
    name,
    type: "FR",
    buy_ex: "gc-okx",
    sell_ex: "bitget",
    venue_a: "OKX",
    venue_b: "Bitget",
    route_variant: "gc",
    symbol_a: name,
    symbol_b: name,
    raw_symbol_a: name,
    raw_symbol_b: name,
    dex_a: null,
    dex_b: null,
    status: false,
    disable_open: true,
    disable_close: false,
    state: "paused",
    holding: false,
    leg_imbalance: false,
    open_condition_pct: 1.0,
    close_condition_pct: 0.1,
    open_auto: true,
    close_auto: true,
    raw_open_position: "1",
    raw_close_position: "0.1",
    ratio_mode: false,
    regression_value: null,
    rate_multiply: null,
    effective_ratio_scale: null,
    open_spread_now: 0.5,
    close_spread_now: 0.4,
    gap_to_open: -0.5,
    gap_to_close: 0.3,
    qty_a: 0,
    qty_b: 0,
    avg_open_a: null,
    avg_open_b: null,
    mark_price_a: null,
    mark_price_b: null,
    leg_a_notional: null,
    leg_b_notional: null,
    leg_a_mark_notional: null,
    leg_b_mark_notional: null,
    notional_usdt: 0,
    utilization_pct: null,
    max_trade_usdt: 100,
    min_notional: 10,
    max_notional: 50,
    leverage: 2,
    unrealized_usdt: null,
    astro_profit: null,
    realized_profit: null,
    premium_pct_a: 0.1,
    premium_pct_b: 0.2,
    premium_source_a: "native",
    premium_source_b: "native",
    funding_rate_a: -0.01,
    funding_rate_b: 0.01,
    funding_diff_pct: 0.02,
    funding_interval_h_a: 4,
    funding_interval_h_b: 4,
    net_funding_hourly_pct: 0.005,
    next_funding_at_a: null,
    next_funding_at_b: null,
    next_settlement_in_s: null,
    risk: {
      is_estimate: true,
      mmr_assumption_pct: 1,
      liq_px_a: null,
      liq_px_b: null,
      liq_dist_pct_a: null,
      liq_dist_pct_b: null,
      est_margin_usage_pct_a: null,
      est_margin_usage_pct_b: null,
      worst_liq_dist_pct: null,
      liq_level: "unknown",
      liq_note: "",
      adl_proxy_scope: "market",
      adl_proxy_score: null,
      adl_proxy_level: "UNKNOWN",
      adl_proxy_drivers: [],
      adl_proxy_note: "",
    },
    config_fingerprint: `fp-${id}`,
    has_unresolved_op: false,
    unresolved_op_id: null,
    upstream_order: 0,
    snapshot_age_s: 1,
    cache_age_ms: 100,
    stale: false,
    metric_error: "",
    missing_fields: [],
    ...overrides,
  };
}

describe("#T032 Astro cards time sort & zero-occlusion touch row", () => {
  beforeEach(() => {
    window.localStorage.clear();
    astroCardsStore.resetForTest?.();
    vi.mocked(fetchLiqRiskOverview).mockResolvedValue({
      summary: { account_count: 0, highest_level: "safe", stale_count: 0, spot_exit_risk_count: 0 },
      accounts: [],
      spot_exit_risks: [],
      is_muted: false,
      mute_until: null,
    } as unknown as Awaited<ReturnType<typeof fetchLiqRiskOverview>>);
  });

  afterEach(() => {
    vi.clearAllMocks();
  });

  it("persists 按时间 ↓/↑ pill, promotes edited idx=4 card to #1, keeps untouched legacy card row-free", async () => {
    const nowMs = Date.now();
    const cards: WebAstroCard[] = [
      makeCard("c0", "LEGACY0", { upstream_order: 0 }),
      makeCard("c1", "NATIVE_NEW", {
        upstream_order: 1,
        created_at_ms: nowMs - 60_000,
        last_touched_at_ms: nowMs - 60_000,
        last_touch_kind: "seen",
        sort_created_key_ms: nowMs - 60_000,
      }),
      makeCard("c4", "BTW_EDITED", {
        upstream_order: 4,
        last_touched_at_ms: nowMs - 5_000,
        last_touch_kind: "params",
      }),
    ];
    vi.mocked(fetchWebAstroCards).mockResolvedValue({
      cards,
      total_count: cards.length,
      filtered_count: cards.length,
      fetched_at_ms: nowMs,
      cache_age_ms: 100,
      switch: makeSwitch(),
      unknown_card_ids: [],
    });

    render(<AstroCardsPage />);
    await screen.findAllByText("BTW_EDITED");

    const timePill = screen.getByTestId("astro-time-sort-pill");
    expect(timePill.textContent).toContain("按时间 ↓");

    // 仅 2 张有时间戳卡片渲染「最近变动:」次级行，无时间戳老卡 LEGACY0 零新增行
    const touchRows = screen.getAllByTestId("astro-card-touch-row");
    expect(touchRows).toHaveLength(2);

    // 默认按时间 ↓：BTW_EDITED 在第 1 位，NATIVE_NEW 在第 2 位，LEGACY0 在最后
    const titlesDesc = Array.from(document.querySelectorAll(".astro-card-title-btn")).map(
      (el) => el.textContent
    );
    expect(titlesDesc).toEqual(["BTW_EDITED", "NATIVE_NEW", "LEGACY0"]);

    // 零遮挡断言：最近变动行位于 费率结算: 之后，且不在 header/title-row 内
    for (const row of touchRows) {
      expect(row.closest(".astro-card-header")).toBeNull();
      expect(row.closest(".astro-card-title-row")).toBeNull();
      expect(row.previousElementSibling?.textContent).toContain("费率结算:");
    }

    // 点一次切为 按时间 ↑ 并持久化 localStorage
    fireEvent.click(timePill);
    await waitFor(() => expect(timePill.textContent).toContain("按时间 ↑"));
    expect(window.localStorage.getItem("taoli1:astro-cards-sort.v1")).toBe("touched_asc");
    const titlesAsc = Array.from(document.querySelectorAll(".astro-card-title-btn")).map(
      (el) => el.textContent
    );
    expect(titlesAsc).toEqual(["NATIVE_NEW", "BTW_EDITED", "LEGACY0"]);
  });
});
