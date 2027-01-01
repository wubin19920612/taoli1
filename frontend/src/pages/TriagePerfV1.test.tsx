import { render, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { WebAstroCard } from "../api/astroCards";
import type { TriageSignalItem, TriageSignalsResponse } from "../api/triage";
import { structuralShareHoldingCards } from "../components/triage/QueueHoldingDock";
import { TriagePage, structuralShareSignals } from "./TriagePage";

const triageApiMocks = vi.hoisted(() => ({
  listTriageSignals: vi.fn(),
  listTriageMutes: vi.fn(),
  listTriageAmbush: vi.fn(),
  listAstroDrafts: vi.fn(),
  getTriageDossier: vi.fn(),
}));

vi.mock("../api/triage", async () => {
  const actual = await vi.importActual<typeof import("../api/triage")>("../api/triage");
  return {
    ...actual,
    listTriageSignals: triageApiMocks.listTriageSignals,
    listTriageMutes: triageApiMocks.listTriageMutes,
    listTriageAmbush: triageApiMocks.listTriageAmbush,
    listAstroDrafts: triageApiMocks.listAstroDrafts,
    getTriageDossier: triageApiMocks.getTriageDossier,
  };
});

vi.mock("../api/client", async () => {
  const actual = await vi.importActual<typeof import("../api/client")>("../api/client");
  return {
    ...actual,
    fetchSettings: vi.fn().mockResolvedValue({ excluded_exchanges: [] }),
    fetchIndexWatch: vi.fn().mockResolvedValue({ items: [] }),
    fetchArbSentinels: vi.fn().mockResolvedValue({ items: [] }),
  };
});

vi.mock("../api/astroCards", async () => {
  const actual = await vi.importActual<typeof import("../api/astroCards")>("../api/astroCards");
  return {
    ...actual,
    fetchWebAstroCards: vi.fn().mockResolvedValue({
      cards: [],
      total_count: 0,
      filtered_count: 0,
      fetched_at_ms: Date.now(),
      cache_age_ms: 0,
      switch: { runtime_enabled: false, env_enabled: true, dry_run_only: false },
      unknown_card_ids: [],
    }),
  };
});

function makeSignal(id: string, score: number): TriageSignalItem {
  return {
    signal_id: id,
    signal_key: `${id}:binance:future:bybit:future`,
    route_key: `${id}:binance:future:bybit:future`,
    strategy_type: "SPREAD_REVERSION",
    symbol: `${id}USDT`,
    pair_type: "FF",
    tier: "ACTION",
    queue_tier: "S",
    score,
    v_star: 1.35,
    status: "ACTIVE",
    route: {
      symbol: `${id}USDT`,
      pair_type: "FF",
      buy_exchange: "binance",
      buy_market_type: "future",
      buy_raw_symbol: `${id}USDT`,
      sell_exchange: "bybit",
      sell_market_type: "future",
      sell_raw_symbol: `${id}USDT`,
    },
    metrics: {
      open_spread_pct: 0.42,
      queue_tier: "S",
      v_star: 1.35,
    },
    red_flags: [],
    created_at_ms: 1_750_000_000_000,
    updated_at_ms: 1_750_000_005_000,
    expires_at_ms: 1_750_003_600_000,
  } as unknown as TriageSignalItem;
}

function makeHoldingCard(id: string, closeSpread: number): WebAstroCard {
  return {
    id,
    name: id.toUpperCase(),
    type: "FF",
    buy_ex: "binance",
    sell_ex: "bybit",
    venue_a: "binance",
    venue_b: "bybit",
    dex_a: null,
    dex_b: null,
    status: true,
    holding: true,
    disable_open: false,
    disable_close: false,
    open_auto: true,
    close_auto: true,
    notional_usdt: 1500,
    open_spread_now: 0.45,
    close_spread_now: closeSpread,
    open_condition_pct: 0.6,
    close_condition_pct: 0.1,
    gap_to_close: 0.1 - closeSpread,
    net_funding_hourly_pct: 0.012,
    funding_rate_a: -0.01,
    funding_rate_b: 0.03,
    funding_interval_h_a: 4,
    funding_interval_h_b: 4,
    leg_imbalance: false,
    has_step_open: false,
    has_step_close: false,
    risk: {
      liq_level: "safe",
      liq_dist_pct_a: 35,
      liq_dist_pct_b: 36,
      liq_note: "",
      adl_proxy_note: "",
    },
    guardian: null,
  } as unknown as WebAstroCard;
}

describe("WP9 Triage & QueueHoldingDock structural sharing & queue-only slim payload", () => {
  const originalUrl = window.location.href;

  beforeEach(() => {
    vi.clearAllMocks();
    const emptySignals: TriageSignalsResponse = {
      generated_at_ms: Date.now(),
      event_intel_health: { configured: false, stale: false },
      actionable: [makeSignal("BTC", 88)],
      watch: [],
      pinned: [],
      watched_symbols: [],
      disfavored_exchanges: [],
      alias_groups: [],
      huice_v23_mode: "shadow",
      huice_v23_shadow: null,
      ambush_summary: { count: 0 },
    } as unknown as TriageSignalsResponse;
    triageApiMocks.listTriageSignals.mockResolvedValue(emptySignals);
    triageApiMocks.listTriageMutes.mockResolvedValue({ mutes: [] });
    triageApiMocks.listTriageAmbush.mockResolvedValue({ items: [], generated_at_ms: Date.now() });
    triageApiMocks.listAstroDrafts.mockResolvedValue([]);
  });

  afterEach(() => {
    window.history.replaceState({}, "", originalUrl);
  });

  it("structuralShareSignals preserves exact item & array references when poll payload is unchanged", () => {
    const s1 = makeSignal("BTC", 88);
    const s2 = makeSignal("ETH", 76);
    const prev = [s1, s2];

    // 完全等价的新快照：直接返回原数组引用与原对象引用，避免 memo 卡片无意义重绘
    const sameClone = [makeSignal("BTC", 88), makeSignal("ETH", 76)];
    const sharedAll = structuralShareSignals(prev, sameClone);
    expect(sharedAll).toBe(prev);
    expect(sharedAll[0]).toBe(s1);
    expect(sharedAll[1]).toBe(s2);

    // 仅 ETH 分数变化：BTC 必须继续保持原引用，仅 ETH 替换为新引用
    const partialNext = [makeSignal("BTC", 88), makeSignal("ETH", 91)];
    const sharedPartial = structuralShareSignals(prev, partialNext);
    expect(sharedPartial).not.toBe(prev);
    expect(sharedPartial[0]).toBe(s1);
    expect(sharedPartial[1]).not.toBe(s2);
    expect(sharedPartial[1].score).toBe(91);
  });

  it("structuralShareHoldingCards preserves unchanged WebAstroCard references for WeakMap row-meta reuse", () => {
    const c1 = makeHoldingCard("card-1", 0.25);
    const c2 = makeHoldingCard("card-2", 0.18);
    const prev = [c1, c2];

    const sameNext = [makeHoldingCard("card-1", 0.25), makeHoldingCard("card-2", 0.18)];
    const sharedSame = structuralShareHoldingCards(prev, sameNext);
    expect(sharedSame).toBe(prev);
    expect(sharedSame[0]).toBe(c1);
    expect(sharedSame[1]).toBe(c2);

    const partialNext = [makeHoldingCard("card-1", 0.25), makeHoldingCard("card-2", 0.05)];
    const sharedPartial = structuralShareHoldingCards(prev, partialNext);
    expect(sharedPartial).not.toBe(prev);
    expect(sharedPartial[0]).toBe(c1);
    expect(sharedPartial[1]).not.toBe(c2);
    expect(sharedPartial[1].close_spread_now).toBe(0.05);
  });

  it("keeps shadow comparison in ?mode=queue when huice_v23_mode is shadow, and slims payload when mode is off", async () => {
    window.history.replaceState({}, "", "/?page=triage&mode=queue");

    // 1) 默认 shadow 模式下，独立小窗必须保留 huice_v23_shadow 以合并 v2.3 S/J 卡并与主窗口共享同一后端缓存桶
    const { unmount } = render(<TriagePage />);
    await waitFor(() => {
      expect(triageApiMocks.listTriageSignals).toHaveBeenCalledTimes(1);
    });
    expect(triageApiMocks.listTriageSignals.mock.calls[0]?.[0]?.include_shadow).toBeUndefined();
    unmount();

    // 2) 当后端返回 huice_v23_mode="off" 后，小窗后续刷新自动附加 include_shadow: false
    vi.clearAllMocks();
    triageApiMocks.listTriageSignals.mockResolvedValue({
      generated_at_ms: Date.now(),
      event_intel_health: { configured: false, stale: false },
      actionable: [makeSignal("BTC", 88)],
      watch: [],
      pinned: [],
      watched_symbols: [],
      disfavored_exchanges: [],
      alias_groups: [],
      huice_v23_mode: "off",
      huice_v23_shadow: null,
      ambush_summary: { count: 0 },
    } as unknown as TriageSignalsResponse);
    triageApiMocks.listTriageMutes.mockResolvedValue({ mutes: [] });
    triageApiMocks.listTriageAmbush.mockResolvedValue({ items: [], generated_at_ms: Date.now() });
    triageApiMocks.listAstroDrafts.mockResolvedValue([]);

    const view2 = render(<TriagePage />);
    await waitFor(() => {
      expect(triageApiMocks.listTriageSignals).toHaveBeenCalledTimes(1);
    });
    const refreshBtn = view2.getByLabelText("刷新队列");
    refreshBtn.click();
    await waitFor(() => {
      expect(triageApiMocks.listTriageSignals).toHaveBeenCalledTimes(2);
    });
    expect(triageApiMocks.listTriageSignals.mock.calls[1]?.[0]).toMatchObject({ include_shadow: false });
  });
});
