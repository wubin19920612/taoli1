import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import {
  fetchWebAstroCards,
  fetchWebAstroOps,
  type WebAstroCard,
  type WebAstroSwitchStatus,
} from "../api/astroCards";
import { fetchLiqRiskOverview } from "../api/liqRisk";
import * as Formatters from "../components/astro/AstroCardFormatters";
import { resetSettlementClockForTest } from "../components/astro/settlementClock";
import { astroCardsStore } from "../stores/astroCardsStore";
import { AstroCardsPage, HIDE_EMPTY_PAUSED_STORAGE_KEY } from "./AstroCardsPage";

vi.mock("../api/astroCards", async () => {
  const actual = await vi.importActual<typeof import("../api/astroCards")>("../api/astroCards");
  return {
    ...actual,
    fetchWebAstroCards: vi.fn(),
    fetchWebAstroOps: vi.fn(),
  };
});

vi.mock("../api/liqRisk", async () => {
  const actual = await vi.importActual<typeof import("../api/liqRisk")>("../api/liqRisk");
  return {
    ...actual,
    fetchLiqRiskOverview: vi.fn(),
  };
});

function makeSwitch(overrides?: Partial<WebAstroSwitchStatus>): WebAstroSwitchStatus {
  return {
    effective: true,
    env_enabled: true,
    runtime_enabled: true,
    dry_run_only: false,
    single_worker_ok: true,
    allow_enable_live: true,
    allow_delete_card: true,
    delete_effective: true,
    confirm_delete: true,
    confirm_toggle: true,
    max_leverage: 10,
    large_cap_usdt: 5000,
    est_mmr_pct: 1.0,
    changed_at: 1700000000,
    changed_by: "web:Chrome",
    write_generation: 1,
    reason: "",
    ...overrides,
  };
}

function make65Cards(baseNowMs: number, tickOffsetSec = 0, mutateIndices: number[] = []): WebAstroCard[] {
  const nextIsoA = new Date(baseNowMs + 2 * 3600 * 1000).toISOString();
  const nextIsoB = new Date(baseNowMs + 4 * 3600 * 1000).toISOString();
  const mutateSet = new Set(mutateIndices);
  const exchanges = ["binance", "bybit", "okx", "bitget", "gate"];
  const venues = ["Binance", "Bybit", "OKX", "Bitget", "Gate"];

  return Array.from({ length: 65 }, (_, i) => {
    const holding = i < 15;
    const mutated = mutateSet.has(i);
    const delta = mutated ? 0.12 : 0;
    const exA = exchanges[i % 5];
    const exB = exchanges[(i + 1) % 5];
    return {
      id: `card-${i}`,
      name: `SYM${i}`,
      type: i % 6 === 0 ? "SF" : "FF",
      buy_ex: i % 3 === 0 ? `gc-${exA}` : exA,
      sell_ex: i % 3 === 0 ? `gc-${exB}` : exB,
      venue_a: venues[i % 5],
      venue_b: venues[(i + 1) % 5],
      route_variant: i % 3 === 0 ? "gc" : "native",
      symbol_a: `SYM${i}USDT`,
      symbol_b: `SYM${i}USDT`,
      raw_symbol_a: `SYM${i}USDT`,
      raw_symbol_b: `SYM${i}USDT`,
      dex_a: null,
      dex_b: null,
      status: i < 20,
      disable_open: i >= 10,
      disable_close: false,
      state: i < 10 ? "running" : i < 20 ? "open_disabled" : "paused",
      holding,
      leg_imbalance: false,
      open_condition_pct: 0.8,
      close_condition_pct: 0.1,
      open_auto: true,
      close_auto: true,
      raw_open_position: "0.008",
      raw_close_position: "0.001",
      ratio_mode: false,
      regression_value: null,
      rate_multiply: null,
      effective_ratio_scale: "1",
      open_spread_now: 0.55 + delta,
      close_spread_now: 0.35 + delta,
      gap_to_open: -0.25 + delta,
      gap_to_close: -0.25 - delta,
      qty_a: holding ? 100 : 0,
      qty_b: holding ? 100 : 0,
      avg_open_a: holding ? 10 : null,
      avg_open_b: holding ? 10.05 : null,
      mark_price_a: 10.01,
      mark_price_b: 10.06,
      leg_a_notional: holding ? 1000 : null,
      leg_b_notional: holding ? 1005 : null,
      leg_a_mark_notional: holding ? 1001 : null,
      leg_b_mark_notional: holding ? 1006 : null,
      notional_usdt: holding ? 2005 : 0,
      utilization_pct: holding ? 50 : 0,
      max_trade_usdt: 2000,
      min_notional: 20,
      max_notional: 200,
      leverage: (i % 5) + 1,
      unrealized_usdt: holding ? 2.5 + delta : null,
      astro_profit: 0,
      realized_profit: null,
      premium_pct_a: 0.04,
      premium_pct_b: -0.02,
      premium_raw_pct_a: 0.045,
      premium_raw_pct_b: null,
      premium_source_a: "native",
      premium_source_b: "mark_index_calc",
      funding_rate_a: 0.01,
      funding_rate_b: 0.025,
      funding_diff_pct: 0.015,
      funding_interval_h_a: i % 4 === 0 ? 1 : 8,
      funding_interval_h_b: 4,
      funding_cap_pct_a: 0.75,
      funding_floor_pct_a: -0.75,
      funding_cap_pct_b: 0.75,
      funding_floor_pct_b: -0.75,
      net_funding_hourly_pct: 0.005,
      next_funding_at_a: nextIsoA,
      next_funding_at_b: nextIsoB,
      next_settlement_in_s: Math.max(1, 7200 - tickOffsetSec),
      interval_transition_a:
        i % 10 === 0
          ? {
              phase: "REVERTING",
              urgency: "soon",
              rule_family: "bn_16h",
              current_interval_hours: 1,
              target_interval_hours: 4,
              settled_streak: 10,
              required_streak: 16,
              current_bar_qualifies: true,
              window_qualified_hours: 10,
              window_required_hours: 16,
              earliest_switch_cst: "18:00",
              switch_overdue: false,
              anchor_exchange: null,
              history_ready: true,
              badge_text: "10/16h",
              badge_tone: "purple",
              detail_text: "连续达标 10/16",
            }
          : null,
      interval_transition_b: null,
      rationality: {
        status: "ok",
        basis: holding ? "holding_close" : "open_entry",
        funding_regime: "TAILWIND",
        // 模拟 TWAP 权重每拍微调第 4 位小数（0.0101..0.0104 均四舍五入为 0.010）
        projected_funding_rate_a: 0.0101 + (tickOffsetSec % 3) * 0.0001,
        projected_funding_rate_b: 0.0251 + (tickOffsetSec % 3) * 0.0001,
        steady_funding_rate_a: 0.01,
        steady_funding_rate_b: 0.025,
        projected_net_hourly_pct: 0.0051 + (tickOffsetSec % 3) * 0.0001,
        steady_net_hourly_pct: 0.005,
        funding_drift_warning: false,
        next_settlement_net_cf_pct: 0.0151 + (tickOffsetSec % 3) * 0.0001,
        next_settlement_minutes: 120.0 - tickOffsetSec / 60,
        open_spread_pct: 0.55 + delta,
        close_spread_pct: 0.35 + delta,
        target_close_pct: 0.1,
        book_width_pct: 0.1,
        round_trip_fee_pct: 0.16,
        net_tradable_spread_pct: 0.34 + delta,
        holding_unrealized_loss: false,
        locked_open_net_spread_pct: holding ? 0.24 : null,
        index_diff_pct: 0.02,
        index_divergence_dir: "none",
        pure_contract_net_spread_pct: null,
        runway_hours: 72,
        runway_capped: true,
        runway_settlements: 18,
        runway_pure_hours: null,
        runway_pure_capped: false,
        includes_interval_switch: false,
        interval_switch_note: "",
        verdict_code: "TAILWIND",
        verdict_label: "顺风收息",
        verdict_tone: "green",
      },
      risk: {
        is_estimate: true,
        data_source: "theoretical",
        mmr_assumption_pct: 1.0,
        liq_px_a: holding ? 7.5 : null,
        liq_px_b: holding ? 12.5 : null,
        liq_dist_pct_a: holding ? 25.0 : null,
        liq_dist_pct_b: holding ? 24.0 : null,
        liq_source_a: i % 6 === 0 ? "spot_exempt" : holding ? "theoretical" : "missing",
        liq_source_b: holding ? "theoretical" : "missing",
        est_margin_usage_pct_a: holding ? 12.0 : null,
        est_margin_usage_pct_b: holding ? 13.0 : null,
        worst_liq_dist_pct: holding ? 24.0 : null,
        liq_level: holding ? "safe" : "unknown",
        liq_note: "按单腿逐仓理论估算（假设 MMR≈1.00%，不含资金费累计与阶梯 MMR）",
        adl_proxy_scope: "market",
        adl_proxy_score: 20,
        adl_proxy_level: "LOW",
        adl_proxy_drivers: [],
        adl_proxy_note: "市场级被减仓风险启发式（代入卡面杠杆），非交易所账户实际 ADL 队列档位。",
      },
      config_fingerprint: `fp-${i}`,
      has_unresolved_op: false,
      unresolved_op_id: null,
      delete_eligible: !holding && i >= 20,
      delete_block_reason: holding ? "卡片当前存在持仓，严禁删除" : i < 20 ? "卡片尚未暂停" : "",
      upstream_order: i,
      snapshot_age_s: 1.5 + tickOffsetSec,
      cache_age_ms: 1000 + tickOffsetSec * 1000,
      stale: false,
      metric_error: "",
      missing_fields: [],
    };
  });
}

function mockLiqOverview(baseNow: number) {
  vi.mocked(fetchLiqRiskOverview).mockResolvedValue({
    enabled: true,
    is_muted: false,
    muted_until: null,
    config: {
      enabled: true,
      muted_until: null,
      theoretical_push_enabled: false,
      mmr_p1_pct: 45,
      mmr_p0_pct: 70,
      mmr_critical_pct: 85,
      liq_dist_p1_pct: 15,
      liq_dist_p0_pct: 8,
      liq_dist_critical_pct: 4,
      gc_scenario_a_p1_pct: 80,
      gc_scenario_a_p0_pct: 35,
      gc_scenario_a_critical_pct: 15,
      gc_spread_p1_pct: 15,
      gc_spread_p0_pct: 8,
    },
    summary: {
      has_configured_accounts: false,
      account_count: 0,
      total_positions: 0,
      stale_count: 0,
      highest_level: "safe",
      gc_account: null,
      worst_other_account: null,
      worst_position: null,
    },
    accounts: [],
    risky_positions: [],
    updated_at: new Date(baseNow).toISOString(),
  });
}

describe("AstroCards 65-card Performance & P0 Regression Gates", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    window.localStorage.clear();
    astroCardsStore.resetForTest();
    resetSettlementClockForTest();
    vi.mocked(fetchWebAstroOps).mockResolvedValue({ ops: [], total_returned: 0 });
  });

  afterEach(() => {
    astroCardsStore.resetForTest();
    resetSettlementClockForTest();
    vi.useRealTimers();
    Object.defineProperty(document, "visibilityState", {
      configurable: true,
      value: "visible",
    });
  });

  it("65 卡基准验收：1s 倒计时 0 次重渲染、纯漂移 0 渲染、3 卡变动仅渲染 3 卡且常驻 AntD Trigger 清零", async () => {
    vi.useFakeTimers();
    const baseNow = 1766500000000;
    vi.setSystemTime(baseNow);
    mockLiqOverview(baseNow);

    const renderSpy = vi.spyOn(Formatters, "formatCardDisplayTitle");
    const initialResp = {
      cards: make65Cards(baseNow, 0, []),
      total_count: 65,
      filtered_count: 65,
      fetched_at_ms: baseNow,
      cache_age_ms: 1000,
      switch: makeSwitch(),
      unknown_card_ids: [],
    };
    vi.mocked(fetchWebAstroCards).mockResolvedValue(initialResp);

    const tMount0 = performance.now();
    const { container } = render(<AstroCardsPage />);
    await act(async () => {
      await Promise.resolve();
      await Promise.resolve();
    });
    const tMountMs = performance.now() - tMount0;

    const gridEl = screen.getByTestId("astro-cards-grid");
    const antDropdownTriggers = gridEl.querySelectorAll(".ant-dropdown-trigger").length;
    const antTooltipOpeners = gridEl.querySelectorAll(".ant-tooltip-open").length;
    // #T070: 首帧仅渐进挂载前 30 张卡，绝不同步创建全部 65 张 DOM
    expect(renderSpy).toHaveBeenCalledTimes(30);
    expect(antDropdownTriggers).toBe(0);
    expect(antTooltipOpeners).toBe(0);

    // 推进 rAF 完成其余 35 张分批挂载（不触发后续 1s 倒计时）
    await act(async () => {
      vi.advanceTimersByTime(50);
    });
    expect(renderSpy).toHaveBeenCalledTimes(65);
    const domNodes = gridEl.querySelectorAll("*").length;

    // 1. 1s 倒计时仅更新叶子节点文本，整网格 AstroCardItem 重渲染 = 0 次
    renderSpy.mockClear();
    const card0 = screen.getByTestId("astro-card-card-0");
    const countdownBefore = card0.querySelector('[data-testid="funding-countdown-b"]')?.textContent;
    expect(countdownBefore).toBe("04:00:00");

    const tTick0 = performance.now();
    await act(async () => {
      vi.advanceTimersByTime(1000);
    });
    const tick1Ms = performance.now() - tTick0;

    const countdownAfter = card0.querySelector('[data-testid="funding-countdown-b"]')?.textContent;
    expect(countdownAfter).toBe("03:59:59");
    expect(renderSpy).toHaveBeenCalledTimes(0);

    // 2. 纯漂移字段轮询（65 卡均无实质变化，仅 cache_age_ms/snapshot_age_s/next_settlement_in_s/第4位TWAP漂移）
    const prevCardsRef = astroCardsStore.getSnapshot().cards;
    vi.mocked(fetchWebAstroCards).mockResolvedValueOnce({
      cards: make65Cards(baseNow, 1, []),
      total_count: 65,
      filtered_count: 65,
      fetched_at_ms: baseNow + 1000,
      cache_age_ms: 2000,
      switch: makeSwitch(),
      unknown_card_ids: [],
    });
    renderSpy.mockClear();
    await act(async () => {
      await astroCardsStore.refresh({ silent: true, force: true });
    });
    expect(astroCardsStore.getSnapshot().cards).toBe(prevCardsRef);
    expect(renderSpy).toHaveBeenCalledTimes(0);

    // 3. 仅 3 张卡价差变动（其余 62 卡仅漂移），必须仅重渲染 3 张 AstroCardItem
    vi.mocked(fetchWebAstroCards).mockResolvedValueOnce({
      cards: make65Cards(baseNow, 2, [0, 10, 25]),
      total_count: 65,
      filtered_count: 65,
      fetched_at_ms: baseNow + 2000,
      cache_age_ms: 3000,
      switch: makeSwitch(),
      unknown_card_ids: [],
    });
    renderSpy.mockClear();
    const tPoll0 = performance.now();
    await act(async () => {
      await astroCardsStore.refresh({ silent: true, force: true });
    });
    const tPollMs = performance.now() - tPoll0;
    expect(renderSpy).toHaveBeenCalledTimes(3);
    renderSpy.mockRestore();

    console.log(
      JSON.stringify({
        phase: "AFTER",
        cards: 65,
        mountMs: Number(tMountMs.toFixed(1)),
        gridDomNodes: domNodes,
        avgNodesPerCard: Number((domNodes / 65).toFixed(1)),
        antDropdownTriggers,
        tick1sMs: Number(tick1Ms.toFixed(1)),
        poll3ChangedMs: Number(tPollMs.toFixed(1)),
        totalContainerNodes: container.querySelectorAll("*").length,
      })
    );
  }, 30000);

  it("document.hidden 暂停共享 1s 倒计时时钟，切回 visible 立即追平最新秒数", async () => {
    vi.useFakeTimers();
    const baseNow = 1766500000000;
    vi.setSystemTime(baseNow);
    mockLiqOverview(baseNow);

    const oneCard = make65Cards(baseNow, 0, []).slice(0, 1);
    vi.mocked(fetchWebAstroCards).mockResolvedValue({
      cards: oneCard,
      total_count: 1,
      filtered_count: 1,
      fetched_at_ms: baseNow,
      cache_age_ms: 0,
      switch: makeSwitch(),
      unknown_card_ids: [],
    });

    render(<AstroCardsPage />);
    await act(async () => {
      await Promise.resolve();
      await Promise.resolve();
    });

    const cdB = () =>
      screen.getByTestId("astro-card-card-0").querySelector('[data-testid="funding-countdown-b"]')?.textContent;
    expect(cdB()).toBe("04:00:00");

    // 切到后台标签页
    Object.defineProperty(document, "visibilityState", { configurable: true, value: "hidden" });
    await act(async () => {
      document.dispatchEvent(new Event("visibilitychange"));
    });

    // 后台经过 10 秒：倒计时冻结不触发任何定时器渲染
    await act(async () => {
      vi.advanceTimersByTime(10_000);
    });
    expect(cdB()).toBe("04:00:00");

    // 切回前台可见：立即追平 10 秒
    Object.defineProperty(document, "visibilityState", { configurable: true, value: "visible" });
    await act(async () => {
      document.dispatchEvent(new Event("visibilitychange"));
    });
    expect(cdB()).toBe("03:59:50");
  });

  it("CardMoreMenuButton 首击直接展开菜单不闪关，且点击详情后抽屉倒计时实时走表不被冻结", async () => {
    vi.useFakeTimers();
    const baseNow = 1766500000000;
    vi.setSystemTime(baseNow);
    mockLiqOverview(baseNow);

    // 构造无 ISO、依赖 next_settlement_in_s 回退的卡片，验证详情抽屉实时走表
    const card = {
      ...make65Cards(baseNow, 0, [])[1],
      id: "card-no-iso",
      name: "BTC",
      funding_interval_h_a: 8,
      funding_interval_h_b: 8,
      next_funding_at_a: null,
      next_funding_at_b: null,
      next_settlement_in_s: 3600,
    };
    vi.mocked(fetchWebAstroCards).mockResolvedValue({
      cards: [card],
      total_count: 1,
      filtered_count: 1,
      fetched_at_ms: baseNow,
      cache_age_ms: 0,
      switch: makeSwitch(),
      unknown_card_ids: [],
    });

    render(<AstroCardsPage />);
    await act(async () => {
      await Promise.resolve();
      await Promise.resolve();
    });

    // 无前置 hover 直接首击「更多操作 BTC」
    const moreBtn = screen.getByRole("button", { name: "更多操作 BTC" });
    await act(async () => {
      fireEvent.click(moreBtn);
    });

    // 菜单项必须保持展开可见（无首击冒泡闪关）
    const detailMenuItem = screen.getByText("查看卡片完整详情");
    expect(detailMenuItem).toBeTruthy();

    await act(async () => {
      fireEvent.click(detailMenuItem);
    });
    // #T070: AstroCardDetailDrawer 已改 React.lazy，等待懒加载块落定后再校验实时倒计时
    await act(async () => {
      await vi.dynamicImportSettled();
    });
    await act(async () => {
      await Promise.resolve();
      await Promise.resolve();
    });

    // 详情抽屉内倒计时应随时间推进实时递减（不冻结在初始 1:00:00）
    expect(screen.getByText(/倒计时 1:00:00/)).toBeTruthy();
    await act(async () => {
      vi.advanceTimersByTime(3000);
    });
    expect(screen.getByText(/倒计时 59:57/)).toBeTruthy();
  });

  it("hideEmptyPaused 持久化至 localStorage，且 Store 结构共享防御 null ID、重复 ID 与 upstream_order 换序", async () => {
    const baseNow = 1766500000000;
    mockLiqOverview(baseNow);
    const cards = make65Cards(baseNow, 0, []).slice(0, 2);
    vi.mocked(fetchWebAstroCards).mockResolvedValue({
      cards,
      total_count: 2,
      filtered_count: 2,
      fetched_at_ms: baseNow,
      cache_age_ms: 0,
      switch: makeSwitch(),
      unknown_card_ids: [],
    });

    const { unmount } = render(<AstroCardsPage />);
    await waitFor(() => expect(screen.getByTestId("astro-card-card-0")).toBeTruthy());

    const toggle = screen.getByRole("switch", { name: "隐藏空仓暂停卡" });
    expect(toggle.getAttribute("aria-checked")).toBe("false");
    fireEvent.click(toggle);
    expect(window.localStorage.getItem(HIDE_EMPTY_PAUSED_STORAGE_KEY)).toBe("1");
    expect(toggle.getAttribute("aria-checked")).toBe("true");
    unmount();

    // 重新挂载应从 localStorage 恢复为 true
    render(<AstroCardsPage />);
    await waitFor(() => expect(screen.getByTestId("astro-card-card-0")).toBeTruthy());
    expect(screen.getByRole("switch", { name: "隐藏空仓暂停卡" }).getAttribute("aria-checked")).toBe("true");

    // Store 结构共享边界：null ID / 重复 ID / upstream_order 变化均绝不错误复用旧引用
    const nullCard1 = { ...cards[0], id: null, name: "NULL1", upstream_order: 0 };
    const nullCard2 = { ...cards[1], id: null, name: "NULL2", upstream_order: 1 };
    const dupA = { ...cards[0], id: "dup", name: "DUP1", upstream_order: 2 };
    const dupB = { ...cards[1], id: "dup", name: "DUP2", upstream_order: 3 };
    const uniq = { ...cards[0], id: "uniq-1", name: "UNIQ", upstream_order: 4 };

    vi.mocked(fetchWebAstroCards).mockResolvedValueOnce({
      cards: [nullCard1, nullCard2, dupA, dupB, uniq],
      total_count: 5,
      filtered_count: 5,
      fetched_at_ms: baseNow + 1000,
      cache_age_ms: 100,
      switch: makeSwitch(),
      unknown_card_ids: [],
    });
    await astroCardsStore.refresh({ silent: true, force: true });
    const snap1 = astroCardsStore.getSnapshot();

    // 第二拍：uniq-1 顺位从 4 变 0，null/dup 卡片各自保持独立
    vi.mocked(fetchWebAstroCards).mockResolvedValueOnce({
      cards: [
        { ...uniq, upstream_order: 0 },
        { ...nullCard1, upstream_order: 1 },
        { ...nullCard2, upstream_order: 2 },
        { ...dupA, upstream_order: 3 },
        { ...dupB, upstream_order: 4 },
      ],
      total_count: 5,
      filtered_count: 5,
      fetched_at_ms: baseNow + 2000,
      cache_age_ms: 200,
      switch: makeSwitch(),
      unknown_card_ids: [],
    });
    await astroCardsStore.refresh({ silent: true, force: true });
    const snap2 = astroCardsStore.getSnapshot();
    expect(snap2.cards[0].id).toBe("uniq-1");
    expect(snap2.cards[0].upstream_order).toBe(0);
    expect(snap2.cards[0]).not.toBe(snap1.cards[4]);
    expect(snap2.cards[1].name).toBe("NULL1");
    expect(snap2.cards[2].name).toBe("NULL2");
    expect(snap2.cards[3].name).toBe("DUP1");
    expect(snap2.cards[4].name).toBe("DUP2");
  });
});
