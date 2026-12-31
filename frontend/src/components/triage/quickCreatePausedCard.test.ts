import { beforeEach, describe, expect, it, vi } from "vitest";
import { getAstroStatus } from "../../api/client";
import {
  TriageApiError,
  confirmWebAstroDraft,
  getTriageDossier,
  previewWebAstroDraft,
  type AstroDraftConfirmResponse,
  type AstroDraftRecord,
  type TriageDossierQuery,
  type TriageDossierResponse
} from "../../api/triage";
import {
  buildAstroCardsUrl,
  buildCanonicalRouteKey,
  evaluateOneClickAutoConfirmBlockers,
  isRouteInFlight,
  isRouteLockedUnknown,
  markRouteUnknown,
  quickCreatePausedCard,
  resetQuickCreateLocksForTest,
  type AstroDraftPresetOverride
} from "./quickCreatePausedCard";

vi.mock("../../api/triage", async () => {
  const actual = await vi.importActual<typeof import("../../api/triage")>("../../api/triage");
  return {
    ...actual,
    getTriageDossier: vi.fn(),
    previewWebAstroDraft: vi.fn(),
    confirmWebAstroDraft: vi.fn()
  };
});

vi.mock("../../api/client", async () => {
  const actual = await vi.importActual<typeof import("../../api/client")>("../../api/client");
  return {
    ...actual,
    getAstroStatus: vi.fn()
  };
});

const NOW_MS = Date.UTC(2026, 11, 31, 6, 0, 0);

function makeQuery(overrides: Partial<TriageDossierQuery> = {}): TriageDossierQuery {
  return {
    signal_id: "sig-sol-1",
    symbol: "SOLUSDT",
    pair_type: "FR",
    buy_exchange: "binance",
    buy_market_type: "future",
    buy_raw_symbol: "SOLUSDT",
    buy_hl_dex: null,
    sell_exchange: "bybit",
    sell_market_type: "future",
    sell_raw_symbol: "SOLUSDT",
    sell_hl_dex: null,
    strategy_type: "SPREAD_REVERSION",
    ...overrides
  };
}

function makeDossier(overrides: Partial<TriageDossierResponse> = {}): TriageDossierResponse {
  return {
    generated_at_ms: NOW_MS,
    quote_age_ms: 250,
    signal_id: "sig-sol-1",
    draft_id: null,
    route: {
      symbol: "SOLUSDT",
      pair_type: "FR",
      buy_exchange: "binance",
      buy_market_type: "future",
      buy_raw_symbol: "SOLUSDT",
      buy_hl_dex: null,
      sell_exchange: "bybit",
      sell_market_type: "future",
      sell_raw_symbol: "SOLUSDT",
      sell_hl_dex: null,
      open_spread_pct: 1.15,
      close_spread_pct: 0.2,
      fee_adjusted_open_pct: 0.99,
      buy_ask: 200,
      sell_bid: 202.3
    },
    verdict: {
      status: "ok",
      fetched_at_ms: NOW_MS,
      strategy_type: "SPREAD_REVERSION",
      level: "GREEN_FOCUS",
      label: "通过",
      muted: false,
      hard_flags: [],
      soft_warnings: []
    },
    depth_ladder: {
      status: "ok",
      fetched_at_ms: NOW_MS,
      error: "",
      buy_depth_usdt: 8000,
      sell_depth_usdt: 8000,
      min_depth_usdt: 8000,
      buy_book_age_ms: 100,
      sell_book_age_ms: 100,
      max_positive_edge_usdt: 2000,
      tiers: []
    },
    venue_anchor: {
      status: "ok",
      fetched_at_ms: NOW_MS,
      healthy_venue_count: 4,
      reference_median_price: 200.5,
      outlier_leg: "sell",
      buy_dev_bps: -2,
      sell_dev_bps: 110,
      ladder: []
    },
    spread_history: {
      status: "ok",
      fetched_at_ms: NOW_MS,
      source: "opportunity_history",
      hours: 24,
      points: []
    },
    funding_and_events: {
      status: "ok",
      fetched_at_ms: NOW_MS,
      buy_funding_rate_pct: 0.01,
      sell_funding_rate_pct: 0.01,
      buy_next_funding_pct: 0.01,
      sell_next_funding_pct: 0.01,
      buy_interval_hours: 8,
      sell_interval_hours: 8,
      current_cycle_edge_pct: 0,
      next_cycle_edge_pct: 0,
      immediate_settlement: null,
      event_intel: {
        symbol: "SOL",
        available: true,
        stale: false,
        age_seconds: 2,
        writer_healthy: true,
        downgrade_to_watch: false,
        red_flags: [],
        active_events: []
      },
      recent_announcements: [],
      news_status: "ok",
      news_error: ""
    },
    astro_context: {
      status: "ok",
      fetched_at_ms: NOW_MS,
      error: "",
      same_symbol_cards: [],
      conflict_preview: {
        action: "CREATE_PAUSED",
        existing_card_id: null,
        existing_card_name: null,
        reason: "无同路线现存卡片，将新建暂停态卡片"
      },
      recommended_params: {
        strategy_type: "SPREAD_REVERSION",
        strategy_intent: "SPREAD_REVERSION",
        pair_type: "FR",
        pair_name: "SOL-SOL",
        card_variant: "non_gc",
        available_variants: ["non_gc", "gc"],
        open_spread_pct: 1.05,
        close_spread_pct: 0.2,
        disable_close: false,
        max_trade_usdt: 300,
        min_notional: 20,
        max_notional: 50,
        leverage: 2,
        regression_value: "1",
        can_create_paused: true,
        rationale: ["干净新建"],
        warnings: []
      }
    },
    ...overrides
  };
}

function makeDraft(overrides: Partial<AstroDraftRecord> = {}): AstroDraftRecord {
  const now = Date.now();
  return {
    draft_id: "draft-sol-1",
    source: "web_session",
    signal_id: "sig-sol-1",
    pair_name: "SOL-SOL",
    pair_type: "FR",
    expected_action: "CREATE_PAUSED",
    expected_card_id: null,
    strategy_intent: "SPREAD_REVERSION",
    open_spread_pct: "1.05",
    close_spread_pct: "0.2",
    authoritative_pair: {
      name: "SOL-SOL",
      type: "FR",
      buyEx: "binance",
      sellEx: "bybit",
      status: false,
      disableOpen: true,
      disableClose: false
    },
    diff: [],
    warnings: [],
    created_at_ms: now,
    expires_at_ms: now + 120_000,
    remaining_sec: 120,
    expired: false,
    status: "pending",
    result_message: "",
    confirmed_at_ms: null,
    in_reload_blackout: false,
    conflict_reason: "无同路线现存卡片，将新建暂停态卡片",
    ...overrides
  };
}

function makeConfirmResp(draft: AstroDraftRecord, cardId = "SOL_CARD_01"): AstroDraftConfirmResponse {
  return {
    ok: true,
    dry_run: false,
    action: "CREATE_PAUSED",
    card_id: cardId,
    pair_type: draft.pair_type,
    pair_name: draft.pair_name,
    buy_ex: "binance",
    sell_ex: "bybit",
    message: `已创建 ${cardId}`,
    draft: { ...draft, status: "confirmed", expected_card_id: cardId }
  };
}

describe("quickCreatePausedCard (#T075)", () => {
  beforeEach(() => {
    resetQuickCreateLocksForTest();
    vi.clearAllMocks();
    vi.mocked(getAstroStatus).mockResolvedValue({
      enabled: true,
      dry_run_only: false,
      base_url: "http://astro.local",
      connected: true
    } as never);
  });

  it("completes dossier -> status -> preview -> confirm(CREATE_PAUSED) in strict order for clean route", async () => {
    const order: string[] = [];
    const draft = makeDraft();
    vi.mocked(getTriageDossier).mockImplementationOnce(async () => {
      order.push("dossier");
      return makeDossier();
    });
    vi.mocked(getAstroStatus).mockImplementationOnce(async () => {
      order.push("status");
      return { enabled: true, dry_run_only: false } as never;
    });
    vi.mocked(previewWebAstroDraft).mockImplementationOnce(async () => {
      order.push("preview");
      return draft;
    });
    vi.mocked(confirmWebAstroDraft).mockImplementationOnce(async () => {
      order.push("confirm");
      return makeConfirmResp(draft, "CID_CLEAN_1");
    });

    const outcome = await quickCreatePausedCard(makeQuery());
    expect(order).toEqual(["dossier", "status", "preview", "confirm"]);
    expect(outcome.status).toBe("created");
    if (outcome.status === "created") {
      expect(outcome.cardId).toBe("CID_CLEAN_1");
      expect(outcome.softSummary).toEqual([]);
    }
    expect(confirmWebAstroDraft).toHaveBeenCalledWith(
      "draft-sol-1",
      expect.objectContaining({
        confirm_pair_name: "SOL-SOL",
        expected_action: "CREATE_PAUSED",
        dry_run: false,
        force_reload_ack: false,
        force_spot_exit_risk_ack: false,
        no_deadline_confirmed: false
      })
    );
    expect(buildAstroCardsUrl("CID_CLEAN_1")).toBe("/?page=astro-cards&card_id=CID_CLEAN_1");
  });

  it("auto-confirms soft warnings, negative open spread (locked disableClose), and ambush 3-tier stepOpen while surfacing softSummary", async () => {
    const negDraft = makeDraft({
      draft_id: "draft-neg-1",
      open_spread_pct: "-0.25",
      close_spread_pct: "-0.45",
      warnings: ["单笔深度略薄，已下调推荐额度"],
      authoritative_pair: {
        name: "SOL-SOL",
        type: "FR",
        buyEx: "binance",
        sellEx: "bybit",
        status: false,
        disableOpen: true,
        disableClose: true
      }
    });
    const dossier = makeDossier({
      astro_context: {
        ...makeDossier().astro_context,
        recommended_params: {
          ...makeDossier().astro_context.recommended_params!,
          open_spread_pct: -0.25,
          close_spread_pct: -0.45,
          disable_close: true,
          strategy_intent: "REVERSE_FUNDING_CAPTURE"
        }
      }
    });
    vi.mocked(getTriageDossier).mockResolvedValueOnce(dossier);
    vi.mocked(previewWebAstroDraft).mockResolvedValueOnce(negDraft);
    vi.mocked(confirmWebAstroDraft).mockResolvedValueOnce(makeConfirmResp(negDraft, "CID_NEG_1"));

    const preset: AstroDraftPresetOverride = {
      nonce: 1,
      routeIdentityKey: "any",
      presetKey: "ambush-b",
      label: "结构埋伏 · 剧本B(3档stepOpen)",
      targetRr: null,
      evidenceTsMs: NOW_MS,
      open_spread_pct: -0.25,
      close_spread_pct: -0.45,
      disable_close: true,
      strategy_intent: "REVERSE_FUNDING_CAPTURE",
      requires_manual_close_ack: false,
      manual_close_deadline_text: "",
      step_open_tiers: [
        { label: "T1", open_pct: -0.25, weight_pct: 30 },
        { label: "T2", open_pct: 0.4, weight_pct: 30 },
        { label: "T3", open_pct: 1.0, weight_pct: 40 }
      ],
      negative_ticket_warning: "⚠️ 负门票建卡"
    };

    const outcome = await quickCreatePausedCard(makeQuery(), {
      buildPresetOverride: () => preset
    });
    expect(outcome.status).toBe("created");
    if (outcome.status === "created") {
      expect(outcome.softSummary).toContain("开仓为负已禁清");
      expect(outcome.softSummary).toContain("3档 stepOpen");
      expect(outcome.softSummary.join(" ")).toContain("单笔深度略薄");
    }
    expect(previewWebAstroDraft).toHaveBeenCalledWith(
      expect.objectContaining({
        disable_close: true,
        step_open_tiers: preset.step_open_tiers
      }),
      undefined
    );
    expect(confirmWebAstroDraft).toHaveBeenCalledTimes(1);
  });

  it("never silently overwrites UPDATE_PAUSED_EMPTY and returns existing card id + draft for manual review", async () => {
    const updDraft = makeDraft({
      draft_id: "draft-upd-1",
      expected_action: "UPDATE_PAUSED_EMPTY",
      expected_card_id: "OLD_PAUSED_99",
      diff: [{ field: "openPosition", label: "开仓阈值", old: "0.99", new: "0.989" }],
      conflict_reason: "命中同路线空仓暂停卡（SOL-SOL），将走原地更新"
    });
    vi.mocked(getTriageDossier).mockResolvedValueOnce(makeDossier());
    vi.mocked(previewWebAstroDraft).mockResolvedValueOnce(updDraft);

    const outcome = await quickCreatePausedCard(makeQuery());
    expect(outcome.status).toBe("update_existing_paused");
    if (outcome.status === "update_existing_paused") {
      expect(outcome.existingCardId).toBe("OLD_PAUSED_99");
      expect(outcome.draft.draft_id).toBe("draft-upd-1");
    }
    expect(confirmWebAstroDraft).not.toHaveBeenCalled();
  });

  it("returns blocked_active_or_holding on 409 conflict without calling confirm", async () => {
    vi.mocked(getTriageDossier).mockResolvedValueOnce(makeDossier());
    vi.mocked(previewWebAstroDraft).mockRejectedValueOnce(
      new TriageApiError("存在同路线运行中卡片", 409, {
        action: "BLOCKED_ACTIVE_OR_HOLDING",
        existing_card_id: "LIVE_77",
        existing_card_name: "SOL-SOL"
      })
    );

    const outcome = await quickCreatePausedCard(makeQuery());
    expect(outcome.status).toBe("blocked_active_or_holding");
    if (outcome.status === "blocked_active_or_holding") {
      expect(outcome.existingCardId).toBe("LIVE_77");
    }
    expect(confirmWebAstroDraft).not.toHaveBeenCalled();
  });

  it.each([
    {
      name: "spot_exit_blocked === true",
      draft: () => makeDraft({ spot_exit_blocked: true, spot_exit_block_detail: "买一低于 sellLmt" }),
      match: /现货平仓退路受限/
    },
    {
      name: "in_reload_blackout === true",
      draft: () => makeDraft({ in_reload_blackout: true }),
      match: /重载禁窗/
    },
    {
      name: "status !== false safety lock broken",
      draft: () => makeDraft({
        authoritative_pair: { name: "SOL-SOL", type: "FR", status: true, disableOpen: true }
      }),
      match: /安全锁/
    },
    {
      name: "disableOpen !== true safety lock broken",
      draft: () => makeDraft({
        authoritative_pair: { name: "SOL-SOL", type: "FR", status: false, disableOpen: false }
      }),
      match: /安全锁/
    },
    {
      name: "negative spread missing disableClose lock",
      draft: () => makeDraft({
        open_spread_pct: "-0.3",
        authoritative_pair: { name: "SOL-SOL", type: "FR", status: false, disableOpen: true, disableClose: false }
      }),
      match: /disableClose=true/
    },
    {
      name: "pair_name mismatch",
      draft: () => makeDraft({
        pair_name: "1000SOL-SOL",
        authoritative_pair: { name: "1000SOL-SOL", type: "FR", status: false, disableOpen: true }
      }),
      match: /卡片名发生变更/
    },
    {
      name: "pair_type mismatch",
      draft: () => makeDraft({
        pair_type: "FF",
        authoritative_pair: { name: "SOL-SOL", type: "FF", status: false, disableOpen: true }
      }),
      match: /卡片类型不一致/
    },
    {
      name: "expired / non-pending draft",
      draft: () => makeDraft({ status: "expired", expired: true, remaining_sec: 0 }),
      match: /非待确认或已过有效期/
    },
    {
      name: "static event_intel_hmac draft",
      draft: () => makeDraft({ source: "event_intel_hmac" }),
      match: /预载或静态草案/
    }
  ])("hard-blocks auto confirm on $name", async ({ draft, match }) => {
    vi.mocked(getTriageDossier).mockResolvedValueOnce(makeDossier());
    vi.mocked(previewWebAstroDraft).mockResolvedValueOnce(draft());

    const outcome = await quickCreatePausedCard(makeQuery());
    expect(outcome.status).toBe("needs_drawer");
    if (outcome.status === "needs_drawer") {
      expect(outcome.blockers.join("；")).toMatch(match);
    }
    expect(confirmWebAstroDraft).not.toHaveBeenCalled();
  });

  it("blocks on #T074 route drift, dry_run_only=true, status=null, and can_create_paused=false", async () => {
    // 1) #T074 路线漂移
    vi.mocked(getTriageDossier).mockResolvedValueOnce(
      makeDossier({
        route: { ...makeDossier().route, buy_exchange: "bitget" }
      })
    );
    const drift = await quickCreatePausedCard(makeQuery());
    expect(drift.status).toBe("route_drift");
    expect(getAstroStatus).not.toHaveBeenCalled();
    expect(previewWebAstroDraft).not.toHaveBeenCalled();
    expect(confirmWebAstroDraft).not.toHaveBeenCalled();

    // 2) dry_run_only=true
    vi.mocked(getTriageDossier).mockResolvedValueOnce(makeDossier());
    vi.mocked(getAstroStatus).mockResolvedValueOnce({ enabled: true, dry_run_only: true } as never);
    const dryRes = await quickCreatePausedCard(makeQuery());
    expect(dryRes.status).toBe("dry_run_only");
    expect(previewWebAstroDraft).not.toHaveBeenCalled();

    // 3) getAstroStatus failure -> Fail-Closed
    vi.mocked(getTriageDossier).mockResolvedValueOnce(makeDossier());
    vi.mocked(getAstroStatus).mockRejectedValueOnce(new Error("network down"));
    const unkStatus = await quickCreatePausedCard(makeQuery());
    expect(unkStatus.status).toBe("status_unknown");
    expect(previewWebAstroDraft).not.toHaveBeenCalled();

    // 4) can_create_paused !== true
    vi.mocked(getTriageDossier).mockResolvedValueOnce(
      makeDossier({
        astro_context: {
          ...makeDossier().astro_context,
          recommended_params: {
            ...makeDossier().astro_context.recommended_params!,
            can_create_paused: false,
            warnings: ["缺少实时深度"]
          }
        }
      })
    );
    vi.mocked(getAstroStatus).mockResolvedValueOnce({ enabled: true, dry_run_only: false } as never);
    const cannotRes = await quickCreatePausedCard(makeQuery());
    expect(cannotRes.status).toBe("needs_drawer");
    expect(previewWebAstroDraft).not.toHaveBeenCalled();
    expect(confirmWebAstroDraft).not.toHaveBeenCalled();
  });

  it("prevents duplicate double-click on same route while allowing distinct routes concurrently", async () => {
    let resolveSol!: (d: TriageDossierResponse) => void;
    let resolveEth!: (d: TriageDossierResponse) => void;
    const ethQuery = makeQuery({
      signal_id: "sig-eth-1",
      symbol: "ETHUSDT",
      buy_raw_symbol: "ETHUSDT",
      sell_raw_symbol: "ETHUSDT"
    });

    vi.mocked(getTriageDossier).mockImplementation((q) => {
      if (q.symbol === "SOLUSDT") {
        return new Promise((r) => {
          resolveSol = r;
        });
      }
      return new Promise((r) => {
        resolveEth = r;
      });
    });

    const solDraft = makeDraft({ draft_id: "d-sol" });
    const ethDraft = makeDraft({
      draft_id: "d-eth",
      pair_name: "ETH-ETH",
      authoritative_pair: { name: "ETH-ETH", type: "FR", status: false, disableOpen: true }
    });
    vi.mocked(previewWebAstroDraft).mockImplementation(async (p) =>
      p.symbol === "SOLUSDT" ? solDraft : ethDraft
    );
    vi.mocked(confirmWebAstroDraft).mockImplementation(async (id) =>
      id === "d-sol" ? makeConfirmResp(solDraft, "SOL_1") : makeConfirmResp(ethDraft, "ETH_1")
    );

    const p1 = quickCreatePausedCard(makeQuery());
    const pDup = quickCreatePausedCard(makeQuery()); // 同路线双击
    const p2 = quickCreatePausedCard(ethQuery); // 不同路线并发不阻塞

    expect(isRouteInFlight(buildCanonicalRouteKey(makeQuery()))).toBe(true);
    expect(isRouteInFlight(buildCanonicalRouteKey(ethQuery))).toBe(true);
    expect((await pDup).status).toBe("locked_in_flight");

    resolveSol(makeDossier());
    resolveEth(
      makeDossier({
        signal_id: "sig-eth-1",
        route: { ...makeDossier().route, symbol: "ETHUSDT", buy_raw_symbol: "ETHUSDT", sell_raw_symbol: "ETHUSDT" },
        astro_context: {
          ...makeDossier().astro_context,
          recommended_params: { ...makeDossier().astro_context.recommended_params!, pair_name: "ETH-ETH" }
        }
      })
    );

    const [r1, r2] = await Promise.all([p1, p2]);
    expect(r1.status).toBe("created");
    expect(r2.status).toBe("created");
    expect(getTriageDossier).toHaveBeenCalledTimes(2);
    expect(confirmWebAstroDraft).toHaveBeenCalledTimes(2);
  });

  it("locks route Fail-Closed after 502/network unknown write result and refuses blind retry", async () => {
    const draft = makeDraft({ draft_id: "draft-502" });
    vi.mocked(getTriageDossier).mockResolvedValue(makeDossier());
    vi.mocked(previewWebAstroDraft).mockResolvedValue(draft);
    vi.mocked(confirmWebAstroDraft).mockRejectedValueOnce(new TriageApiError("Bad Gateway", 502));

    const first = await quickCreatePausedCard(makeQuery());
    expect(first.status).toBe("unknown_locked");
    const routeKey = buildCanonicalRouteKey(makeQuery());
    expect(isRouteLockedUnknown(routeKey)).toBe(true);

    const retry = await quickCreatePausedCard(makeQuery());
    expect(retry.status).toBe("unknown_locked");
    expect(confirmWebAstroDraft).toHaveBeenCalledTimes(1);

    // 校验共享锁支持手动标记
    markRouteUnknown("BTCUSDT:binance:future::BTCUSDT->bybit:future::BTCUSDT");
    expect(isRouteLockedUnknown("BTCUSDT:binance:future::BTCUSDT->bybit:future::BTCUSDT")).toBe(true);
  });

  it("evaluateOneClickAutoConfirmBlockers allows benign warnings and locked negative spread", () => {
    const draft = makeDraft({
      open_spread_pct: "-0.12",
      close_spread_pct: "-0.3",
      warnings: ["常规风险提醒"],
      authoritative_pair: {
        name: "SOL-SOL",
        type: "FR",
        status: false,
        disableOpen: true,
        disableClose: true
      }
    });
    const blockers = evaluateOneClickAutoConfirmBlockers({
      draft,
      submittedPairName: "SOL-SOL",
      submittedPairType: "FR",
      submittedOpenSpreadPct: -0.12,
      hasPreloadedInitialDraft: false,
      requiresManualCloseAck: false,
      effectiveDeadlineMs: null,
      dryRunOnly: false,
      astroStatusUnknown: false
    });
    expect(blockers).toEqual([]);
  });
});
