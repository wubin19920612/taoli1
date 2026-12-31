import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { getAstroStatus } from "../../api/client";
import {
  TriageApiError,
  confirmWebAstroDraft,
  previewWebAstroDraft,
  type AstroDraftConfirmResponse,
  type AstroDraftRecord,
  type TriageDossierResponse
} from "../../api/triage";
import {
  AstroDraftDrawer,
  buildDossierRouteIdentityKey,
  evaluateOneClickAutoConfirmBlockers,
  hasRiskyConflictReason,
  type AstroDraftPresetOverride
} from "./AstroDraftDrawer";
import {
  acquireRouteInFlight,
  getRouteKeyFromDossier,
  markRouteUnknown,
  releaseRouteInFlight,
  resetQuickCreateLocksForTest
} from "./quickCreatePausedCard";

vi.mock("../../api/triage", async () => {
  const actual = await vi.importActual<typeof import("../../api/triage")>("../../api/triage");
  return {
    ...actual,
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

const NOW_MS = Date.UTC(2026, 11, 18, 3, 0, 0);

function makeCleanDossier(overrides: Partial<TriageDossierResponse> = {}): TriageDossierResponse {
  return {
    generated_at_ms: NOW_MS,
    quote_age_ms: 400,
    signal_id: "sig-xmr-1",
    draft_id: null,
    route: {
      symbol: "XMRUSDT",
      pair_type: "FR",
      buy_exchange: "binance",
      buy_market_type: "future",
      buy_raw_symbol: "XMRUSDT",
      buy_hl_dex: null,
      sell_exchange: "bybit",
      sell_market_type: "future",
      sell_raw_symbol: "XMRUSDT",
      sell_hl_dex: null,
      open_spread_pct: 1.12,
      close_spread_pct: 0.18,
      fee_adjusted_open_pct: 0.96,
      buy_ask: 210.0,
      sell_bid: 212.35
    },
    verdict: {
      status: "ok",
      fetched_at_ms: NOW_MS,
      strategy_type: "SPREAD_REVERSION",
      level: "GREEN_FOCUS",
      label: "核心门禁通过，可重点评估",
      muted: false,
      hard_flags: [],
      soft_warnings: []
    },
    depth_ladder: {
      status: "ok",
      fetched_at_ms: NOW_MS,
      error: "",
      buy_depth_usdt: 9000,
      sell_depth_usdt: 7500,
      min_depth_usdt: 7500,
      buy_book_age_ms: 150,
      sell_book_age_ms: 180,
      max_positive_edge_usdt: 2000,
      tiers: []
    },
    venue_anchor: {
      status: "ok",
      fetched_at_ms: NOW_MS,
      healthy_venue_count: 4,
      reference_median_price: 210.1,
      outlier_leg: "sell",
      buy_dev_bps: -2,
      sell_dev_bps: 105,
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
        symbol: "XMR",
        available: true,
        stale: false,
        age_seconds: 3,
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
        pair_name: "XMR-XMR",
        card_variant: "non_gc",
        available_variants: ["non_gc", "gc"],
        open_spread_pct: 1.05,
        close_spread_pct: 0.2,
        disable_close: false,
        max_trade_usdt: 500,
        min_notional: 20,
        max_notional: 30,
        leverage: 2,
        regression_value: "1",
        can_create_paused: true,
        rationale: ["常规干净新建暂停卡"],
        warnings: []
      }
    },
    ...overrides
  };
}

function makeCleanDraft(overrides: Partial<AstroDraftRecord> = {}): AstroDraftRecord {
  const now = Date.now();
  return {
    draft_id: "draft-xmr-clean-1",
    source: "web_session",
    signal_id: "sig-xmr-1",
    pair_name: "XMR-XMR",
    pair_type: "FR",
    expected_action: "CREATE_PAUSED",
    expected_card_id: null,
    strategy_intent: "SPREAD_REVERSION",
    open_spread_pct: "1.05",
    close_spread_pct: "0.2",
    authoritative_pair: {
      name: "XMR-XMR",
      type: "FR",
      buyEx: "binance",
      sellEx: "bybit",
      status: false,
      disableOpen: true,
      disableClose: false,
      openPosition: "0.989609",
      closePosition: "0.998004",
      maxTradeUSDT: "500",
      minNotional: "20",
      maxNotional: "30",
      leverage: "2",
      regressionValue: "1",
      rateMultiply: "1"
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

describe("AstroDraftDrawer safe one-click create & auto-brake guards", () => {
  beforeEach(() => {
    resetQuickCreateLocksForTest();
    vi.mocked(previewWebAstroDraft).mockReset();
    vi.mocked(confirmWebAstroDraft).mockReset();
    vi.mocked(getAstroStatus).mockReset().mockResolvedValue({
      enabled: true,
      dry_run_only: false,
      base_url: "http://astro.local",
      connected: true
    } as never);
  });

  it("recognizes benign CREATE_PAUSED conflict_reason vs risky conflict_reason", () => {
    expect(hasRiskyConflictReason(undefined)).toBe(false);
    expect(hasRiskyConflictReason("")).toBe(false);
    expect(hasRiskyConflictReason("   ")).toBe(false);
    expect(hasRiskyConflictReason("无同路线现存卡片，将新建暂停态卡片")).toBe(false);
    expect(hasRiskyConflictReason("存在同路线冲突卡片")).toBe(true);
    expect(hasRiskyConflictReason("命中同路线空仓暂停卡（XMR-XMR），将走原地更新")).toBe(true);
  });

  it("serially executes preview -> confirm on clean CREATE_PAUSED and locks button after receipt", async () => {
    const draft = makeCleanDraft();
    const confirmResp: AstroDraftConfirmResponse = {
      ok: true,
      dry_run: false,
      action: "CREATE_PAUSED",
      card_id: "CARD_XMR_01",
      pair_type: "FR",
      pair_name: "XMR-XMR",
      buy_ex: "binance",
      sell_ex: "bybit",
      message: "已安全创建暂停态 Astro 卡 XMR-XMR（ID: CARD_XMR_01）",
      draft: { ...draft, status: "confirmed", expected_card_id: "CARD_XMR_01" }
    };
    const onConfirmed = vi.fn();
    vi.mocked(previewWebAstroDraft).mockResolvedValueOnce(draft);
    vi.mocked(confirmWebAstroDraft).mockResolvedValueOnce(confirmResp);

    render(
      <AstroDraftDrawer
        open={true}
        dossier={makeCleanDossier()}
        onClose={() => {}}
        onConfirmed={onConfirmed}
      />
    );

    const oneClickBtn = screen.getByRole("button", { name: /一键创建暂停卡/ }) as HTMLButtonElement;
    fireEvent.click(oneClickBtn);

    expect(await screen.findByText("暂停态 Astro 卡已创建")).toBeTruthy();
    expect(screen.getByText("CARD_XMR_01")).toBeTruthy();
    expect(screen.queryByTestId("astro-one-click-brake-alert")).toBeNull();
    expect(onConfirmed).toHaveBeenCalledTimes(1);
    expect(onConfirmed).toHaveBeenCalledWith(confirmResp);
    // 已确认落库后禁用一键按钮，防止重复误点
    expect(oneClickBtn.disabled).toBe(true);
  });

  it.each([
    {
      name: "UPDATE_PAUSED_EMPTY action",
      draftOverrides: {
        expected_action: "UPDATE_PAUSED_EMPTY" as const,
        expected_card_id: "card-old-1",
        diff: [{ field: "openPosition", label: "开仓阈值", old: "0.99", new: "0.989609" }],
        conflict_reason: "命中同路线空仓暂停卡（XMR-XMR），将走原地更新"
      },
      expectedReasonPattern: /原地更新/
    },
    {
      name: "in_reload_blackout === true",
      draftOverrides: { in_reload_blackout: true },
      expectedReasonPattern: /重载禁窗/
    },
    {
      name: "non-empty risky conflict_reason",
      draftOverrides: { conflict_reason: "远端疑似存在同路线冲突卡片" },
      expectedReasonPattern: /冲突提示/
    },
    {
      name: "server-normalized pair_name mismatch",
      draftOverrides: {
        pair_name: "1000XMR-XMR",
        authoritative_pair: {
          ...makeCleanDraft().authoritative_pair,
          name: "1000XMR-XMR"
        }
      },
      expectedReasonPattern: /卡片名发生变更/
    },
    {
      name: "negative draft open_spread_pct missing disableClose lock",
      draftOverrides: {
        open_spread_pct: "-0.25",
        authoritative_pair: {
          ...makeCleanDraft().authoritative_pair,
          disableClose: false
        }
      },
      expectedReasonPattern: /disableClose=true/
    }
  ])(
    "auto-brakes to Step 2 manual confirm without calling confirmWebAstroDraft when hitting $name",
    async ({ draftOverrides, expectedReasonPattern }) => {
      vi.mocked(previewWebAstroDraft).mockResolvedValueOnce(makeCleanDraft(draftOverrides));

      render(
        <AstroDraftDrawer
          open={true}
          dossier={makeCleanDossier()}
          onClose={() => {}}
        />
      );

      fireEvent.click(screen.getByRole("button", { name: /一键创建暂停卡/ }));

      const brakeAlert = await screen.findByTestId("astro-one-click-brake-alert");
      expect(brakeAlert.textContent).toMatch(expectedReasonPattern);
      expect(previewWebAstroDraft).toHaveBeenCalledTimes(1);
      expect(confirmWebAstroDraft).not.toHaveBeenCalled();

      // 绝不自动代填二次确认名，第二步确认按钮保持锁定直到人工确认
      const confirmInput = screen.getByLabelText("二次确认卡片名") as HTMLInputElement;
      expect(confirmInput.value).toBe("");
    }
  );

  it("auto-confirms soft warnings and negative open_spread_pct when disableClose=true is locked (#T075)", async () => {
    const negDossier = makeCleanDossier({
      astro_context: {
        ...makeCleanDossier().astro_context,
        recommended_params: {
          ...makeCleanDossier().astro_context.recommended_params!,
          strategy_type: "FUNDING_CARRY",
          strategy_intent: "REVERSE_FUNDING_CAPTURE",
          open_spread_pct: -0.18,
          close_spread_pct: -0.23,
          disable_close: true
        }
      }
    });
    const negDraft = makeCleanDraft({
      draft_id: "draft-neg-auto-ok",
      open_spread_pct: "-0.18",
      close_spread_pct: "-0.23",
      warnings: ["单笔深度略薄，已下调推荐额度"],
      authoritative_pair: {
        ...makeCleanDraft().authoritative_pair,
        disableClose: true
      }
    });
    vi.mocked(previewWebAstroDraft).mockResolvedValueOnce(negDraft);
    vi.mocked(confirmWebAstroDraft).mockResolvedValueOnce({
      ok: true,
      dry_run: false,
      action: "CREATE_PAUSED",
      card_id: "CARD_NEG_OK",
      pair_type: "FR",
      pair_name: "XMR-XMR",
      buy_ex: "binance",
      sell_ex: "bybit",
      message: "已创建负基差暂停卡",
      draft: { ...negDraft, status: "confirmed", expected_card_id: "CARD_NEG_OK" }
    });

    render(<AstroDraftDrawer open={true} dossier={negDossier} onClose={() => {}} />);
    fireEvent.click(screen.getByRole("button", { name: /一键创建暂停卡/ }));

    expect(await screen.findByText("CARD_NEG_OK")).toBeTruthy();
    expect(screen.queryByTestId("astro-one-click-brake-alert")).toBeNull();
    expect(confirmWebAstroDraft).toHaveBeenCalledTimes(1);
  });

  it("blocks 409 conflict during one-click without calling confirmWebAstroDraft", async () => {
    vi.mocked(previewWebAstroDraft).mockRejectedValueOnce(
      new TriageApiError("已存在同路线运行中卡片", 409, {
        action: "BLOCKED_ACTIVE_OR_HOLDING",
        existing_card_id: "active-77",
        existing_card_name: "XMR-XMR"
      })
    );

    render(<AstroDraftDrawer open={true} dossier={makeCleanDossier()} onClose={() => {}} />);
    fireEvent.click(screen.getByRole("button", { name: /一键创建暂停卡/ }));

    expect(await screen.findByText(/已阻断：Astro 存在同路线冲突卡片 \(409\)/)).toBeTruthy();
    expect(screen.getByText(/active-77/)).toBeTruthy();
    expect(confirmWebAstroDraft).not.toHaveBeenCalled();
  });

  it("enforces manual-close-ack risk gate and auto-brakes even after checkbox ticked", async () => {
    const dossier = makeCleanDossier();
    const override: AstroDraftPresetOverride = {
      nonce: 101,
      routeIdentityKey: buildDossierRouteIdentityKey(dossier, null),
      presetKey: "PRE_SETTLEMENT_SCALP",
      label: "快枪档",
      targetRr: 1.5,
      evidenceTsMs: dossier.generated_at_ms,
      open_spread_pct: 1.2,
      close_spread_pct: 0.2,
      disable_close: false,
      strategy_intent: "SPREAD_REVERSION",
      requires_manual_close_ack: true,
      manual_close_deadline_text: "16:00 前"
    };
    vi.mocked(previewWebAstroDraft).mockResolvedValueOnce(makeCleanDraft({ open_spread_pct: "1.2" }));

    render(
      <AstroDraftDrawer
        open={true}
        dossier={dossier}
        presetOverride={override}
        onClose={() => {}}
      />
    );

    const oneClickBtn = screen.getByRole("button", { name: /一键创建暂停卡/ }) as HTMLButtonElement;
    // 未勾选手动强平确认时按钮禁用
    expect(oneClickBtn.disabled).toBe(true);

    // 勾选后点击一键建卡仍自动刹停退回第二步核对
    fireEvent.click(screen.getByRole("checkbox"));
    expect(oneClickBtn.disabled).toBe(false);
    fireEvent.click(oneClickBtn);

    const brakeAlert = await screen.findByTestId("astro-one-click-brake-alert");
    expect(brakeAlert.textContent).toMatch(/手动强平确认闸门/);
    expect(confirmWebAstroDraft).not.toHaveBeenCalled();
  });

  it("keeps static event_intel_hmac and preloaded initialDraft review flow untouched", async () => {
    // 1) event_intel_hmac 静态预载草案：完全不渲染一键建卡按钮，保留无死线勾选与人工确认流
    const staticDraft = makeCleanDraft({
      draft_id: "evt-hmac-1",
      source: "event_intel_hmac",
      pair_name: "URNM-URNMSTOCK"
    });
    const first = render(
      <AstroDraftDrawer
        open={true}
        dossier={makeCleanDossier()}
        initialDraft={staticDraft}
        onClose={() => {}}
      />
    );
    expect(screen.queryByRole("button", { name: /一键创建暂停卡/ })).toBeNull();
    expect(screen.getByText(/no_deadline_confirmed/)).toBeTruthy();
    first.unmount();

    // 2) 非 HMAC 预载草案：一键建卡按钮禁用，绝不绕过预载草案确认流
    const preloadedWebDraft = makeCleanDraft({ draft_id: "preloaded-web-1", source: "web_session" });
    render(
      <AstroDraftDrawer
        open={true}
        dossier={makeCleanDossier()}
        initialDraft={preloadedWebDraft}
        onClose={() => {}}
      />
    );
    const oneClickBtn = screen.getByRole("button", { name: /一键创建暂停卡/ }) as HTMLButtonElement;
    expect(oneClickBtn.disabled).toBe(true);
  });

  it("brakes if getAstroStatus resolves dry_run_only=true while preview is in flight", async () => {
    let resolveStatus!: (val: unknown) => void;
    let resolvePreview!: (val: AstroDraftRecord) => void;
    vi.mocked(getAstroStatus).mockReturnValueOnce(
      new Promise((resolve) => {
        resolveStatus = resolve;
      }) as never
    );
    vi.mocked(previewWebAstroDraft).mockReturnValueOnce(
      new Promise((resolve) => {
        resolvePreview = resolve;
      })
    );

    render(<AstroDraftDrawer open={true} dossier={makeCleanDossier()} onClose={() => {}} />);
    fireEvent.click(screen.getByRole("button", { name: /一键创建暂停卡/ }));

    // 预览尚未返回时，服务端状态落地为 dry_run_only=true
    resolveStatus({ enabled: true, dry_run_only: true, base_url: "http://astro.local", connected: true });
    await waitFor(() => {
      expect(screen.getByText(/ASTRO_DRY_RUN_ONLY=true/)).toBeTruthy();
    });

    resolvePreview(makeCleanDraft());
    const brakeAlert = await screen.findByTestId("astro-one-click-brake-alert");
    expect(brakeAlert.textContent).toMatch(/ASTRO_DRY_RUN_ONLY=true/);
    expect(confirmWebAstroDraft).not.toHaveBeenCalled();
  });

  it("prevents duplicate requests on rapid double-click and cancels auto-confirm on drawer close / route switch / field edit", async () => {
    // 1) 防快速双击：只发 1 次 preview + 1 次 confirm
    let resolvePreview1!: (d: AstroDraftRecord) => void;
    vi.mocked(previewWebAstroDraft).mockReturnValueOnce(
      new Promise((r) => {
        resolvePreview1 = r;
      })
    );
    const draft1 = makeCleanDraft({ draft_id: "draft-race-1" });
    vi.mocked(confirmWebAstroDraft).mockResolvedValueOnce({
      ok: true,
      dry_run: false,
      action: "CREATE_PAUSED",
      card_id: "CID_ONCE",
      pair_name: "XMR-XMR",
      draft: { ...draft1, status: "confirmed" },
      message: "ok"
    });

    const r1 = render(<AstroDraftDrawer open={true} dossier={makeCleanDossier()} onClose={() => {}} />);
    const btn1 = screen.getByRole("button", { name: /一键创建暂停卡/ });
    fireEvent.click(btn1);
    fireEvent.click(btn1);
    expect(previewWebAstroDraft).toHaveBeenCalledTimes(1);

    resolvePreview1(draft1);
    expect(await screen.findByText("CID_ONCE")).toBeTruthy();
    expect(confirmWebAstroDraft).toHaveBeenCalledTimes(1);
    r1.unmount();

    // 2) 预览在途时关闭抽屉 -> abort 信号触发且迟到响应严禁调用 confirm
    let capturedSignal: AbortSignal | undefined;
    let resolvePreview2!: (d: AstroDraftRecord) => void;
    vi.mocked(previewWebAstroDraft).mockImplementationOnce((_payload, signal) => {
      capturedSignal = signal;
      return new Promise((r) => {
        resolvePreview2 = r;
      });
    });

    const dossierA = makeCleanDossier();
    const r2 = render(<AstroDraftDrawer open={true} dossier={dossierA} onClose={() => {}} />);
    fireEvent.click(screen.getByRole("button", { name: /一键创建暂停卡/ }));
    expect(capturedSignal?.aborted).toBe(false);

    r2.rerender(<AstroDraftDrawer open={false} dossier={dossierA} onClose={() => {}} />);
    expect(capturedSignal?.aborted).toBe(true);
    resolvePreview2(makeCleanDraft({ draft_id: "draft-closed-late" }));
    await Promise.resolve();
    await Promise.resolve();
    expect(confirmWebAstroDraft).toHaveBeenCalledTimes(1); // 未新增
    r2.unmount();

    // 3) 预览在途时切换标的 -> 丢弃旧标的预览，严禁为旧标的调用 confirm
    let resolvePreview3!: (d: AstroDraftRecord) => void;
    vi.mocked(previewWebAstroDraft).mockReturnValueOnce(
      new Promise((r) => {
        resolvePreview3 = r;
      })
    );
    const dossierB = makeCleanDossier({
      signal_id: "sig-eth-99",
      route: {
        ...makeCleanDossier().route,
        symbol: "ETHUSDT",
        buy_raw_symbol: "ETHUSDT",
        sell_raw_symbol: "ETHUSDT"
      },
      astro_context: {
        ...makeCleanDossier().astro_context,
        recommended_params: {
          ...makeCleanDossier().astro_context.recommended_params!,
          pair_name: "ETH-ETH"
        }
      }
    });
    const r3 = render(<AstroDraftDrawer open={true} dossier={dossierA} onClose={() => {}} />);
    fireEvent.click(screen.getByRole("button", { name: /一键创建暂停卡/ }));
    r3.rerender(<AstroDraftDrawer open={true} dossier={dossierB} onClose={() => {}} />);
    resolvePreview3(makeCleanDraft({ draft_id: "draft-switched-late" }));
    await Promise.resolve();
    await Promise.resolve();
    expect(confirmWebAstroDraft).toHaveBeenCalledTimes(1); // 未新增
    expect((screen.getByLabelText("Astro 卡片名") as HTMLInputElement).value).toBe("ETH-ETH");
    r3.unmount();

    // 4) 预览在途时修改表单参数 -> 立即中止一键流，严禁按旧参数 confirm
    let resolvePreview4!: (d: AstroDraftRecord) => void;
    vi.mocked(previewWebAstroDraft).mockReturnValueOnce(
      new Promise((r) => {
        resolvePreview4 = r;
      })
    );
    render(<AstroDraftDrawer open={true} dossier={dossierA} onClose={() => {}} />);
    fireEvent.click(screen.getByRole("button", { name: /一键创建暂停卡/ }));
    fireEvent.change(screen.getByLabelText("开仓价差"), { target: { value: "1.5" } });
    resolvePreview4(makeCleanDraft({ draft_id: "draft-edited-late" }));
    await Promise.resolve();
    await Promise.resolve();
    expect(confirmWebAstroDraft).toHaveBeenCalledTimes(1); // 未新增
  });

  it("locks draft as unknown (fail-closed) if one-click confirm fails with 502", async () => {
    vi.mocked(previewWebAstroDraft).mockResolvedValueOnce(makeCleanDraft({ draft_id: "draft-502-oc" }));
    vi.mocked(confirmWebAstroDraft).mockRejectedValueOnce(new TriageApiError("上游超时（502）", 502));

    render(<AstroDraftDrawer open={true} dossier={makeCleanDossier()} onClose={() => {}} />);
    fireEvent.click(screen.getByRole("button", { name: /一键创建暂停卡/ }));

    expect(await screen.findByText(/上笔提交状态未明 \(unknown\) — 已锁死防盲重试/)).toBeTruthy();
    expect((screen.getByRole("button", { name: /一键创建暂停卡/ }) as HTMLButtonElement).disabled).toBe(true);
    expect((screen.getByRole("button", { name: /仅预览 \/ 演练/ }) as HTMLButtonElement).disabled).toBe(true);
  });

  it("validates safety locks in evaluateOneClickAutoConfirmBlockers pure helper", () => {
    const clean = evaluateOneClickAutoConfirmBlockers({
      draft: makeCleanDraft(),
      submittedPairName: "XMR-XMR",
      submittedPairType: "FR",
      submittedOpenSpreadPct: 1.05,
      hasPreloadedInitialDraft: false,
      requiresManualCloseAck: false,
      effectiveDeadlineMs: null,
      dryRunOnly: false
    });
    expect(clean).toEqual([]);

    const brokenSafetyLock = evaluateOneClickAutoConfirmBlockers({
      draft: makeCleanDraft({
        authoritative_pair: { ...makeCleanDraft().authoritative_pair, disableOpen: false }
      }),
      submittedPairName: "XMR-XMR",
      submittedPairType: "FR",
      submittedOpenSpreadPct: 1.05,
      hasPreloadedInitialDraft: false,
      requiresManualCloseAck: false,
      effectiveDeadlineMs: null,
      dryRunOnly: false
    });
    expect(brokenSafetyLock.some((r) => r.includes("安全锁"))).toBe(true);
  });

  it("redteam P1: preserves submitting lock & 200 receipt across close/reopen during in-flight live confirm", async () => {
    const dossier = makeCleanDossier();
    const draft = makeCleanDraft({ draft_id: "draft-reopen-200" });
    let resolveConfirm!: (resp: AstroDraftConfirmResponse) => void;
    vi.mocked(previewWebAstroDraft).mockResolvedValueOnce(draft);
    vi.mocked(confirmWebAstroDraft).mockReturnValueOnce(
      new Promise((resolve) => {
        resolveConfirm = resolve;
      })
    );

    const { rerender } = render(<AstroDraftDrawer open={true} dossier={dossier} onClose={() => {}} />);
    fireEvent.click(screen.getByRole("button", { name: /一键创建暂停卡/ }));

    await waitFor(() => {
      expect(confirmWebAstroDraft).toHaveBeenCalledTimes(1);
    });
    // confirm 在途期间关闭抽屉再立刻重开同路线：必须保持提交中锁，严禁放开并发 preview 或二次一键提交
    rerender(<AstroDraftDrawer open={false} dossier={dossier} onClose={() => {}} />);
    rerender(<AstroDraftDrawer open={true} dossier={dossier} onClose={() => {}} />);

    expect(await screen.findByTestId("astro-confirm-submitting-alert")).toBeTruthy();
    expect(screen.queryByText(/上笔提交状态未明/)).toBeNull();
    const previewBtn = screen.getByRole("button", { name: /仅预览 \/ 演练/ }) as HTMLButtonElement;
    const oneClickBtn = screen.getByRole("button", { name: /一键创建暂停卡/ }) as HTMLButtonElement;
    expect(previewBtn.disabled).toBe(true);
    expect(oneClickBtn.disabled).toBe(true);
    fireEvent.click(previewBtn);
    expect(previewWebAstroDraft).toHaveBeenCalledTimes(1);

    // confirm 返回 200 后立即展示回执；再次关闭重开同路线仍保留回执并禁止一键重复建卡
    resolveConfirm({
      ok: true,
      dry_run: false,
      action: "CREATE_PAUSED",
      card_id: "CARD_REOPEN_200",
      pair_type: "FR",
      pair_name: "XMR-XMR",
      buy_ex: "binance",
      sell_ex: "bybit",
      message: "已创建",
      draft: { ...draft, status: "confirmed", expected_card_id: "CARD_REOPEN_200" }
    });
    expect(await screen.findByText("CARD_REOPEN_200")).toBeTruthy();
    rerender(<AstroDraftDrawer open={false} dossier={dossier} onClose={() => {}} />);
    rerender(<AstroDraftDrawer open={true} dossier={dossier} onClose={() => {}} />);
    expect(await screen.findByText("CARD_REOPEN_200")).toBeTruthy();
    expect((screen.getByRole("button", { name: /一键创建暂停卡/ }) as HTMLButtonElement).disabled).toBe(true);
  });

  it("redteam P1: persists unknown fail-closed lock when 502 occurs while drawer closed/reopened, without blocking other routes", async () => {
    const dossierA = makeCleanDossier();
    const dossierB = makeCleanDossier({
      signal_id: "sig-eth-other",
      route: { ...makeCleanDossier().route, symbol: "ETHUSDT", buy_raw_symbol: "ETHUSDT", sell_raw_symbol: "ETHUSDT" },
      astro_context: {
        ...makeCleanDossier().astro_context,
        recommended_params: { ...makeCleanDossier().astro_context.recommended_params!, pair_name: "ETH-ETH" }
      }
    });
    const draft = makeCleanDraft({ draft_id: "draft-reopen-502" });
    let rejectConfirm!: (err: unknown) => void;
    vi.mocked(previewWebAstroDraft).mockResolvedValueOnce(draft);
    vi.mocked(confirmWebAstroDraft).mockReturnValueOnce(
      new Promise((_resolve, reject) => {
        rejectConfirm = reject;
      })
    );

    const { rerender } = render(<AstroDraftDrawer open={true} dossier={dossierA} onClose={() => {}} />);
    fireEvent.click(screen.getByRole("button", { name: /一键创建暂停卡/ }));
    await waitFor(() => {
      expect(confirmWebAstroDraft).toHaveBeenCalledTimes(1);
    });

    // 关闭抽屉期间 502 返回
    rerender(<AstroDraftDrawer open={false} dossier={dossierA} onClose={() => {}} />);
    rejectConfirm(new TriageApiError("网关 502 超时", 502));
    await Promise.resolve();
    await Promise.resolve();

    // 重开同路线必须立即呈现 unknown Fail-Closed 锁，且再次关开仍不可洗锁
    rerender(<AstroDraftDrawer open={true} dossier={dossierA} onClose={() => {}} />);
    expect(await screen.findByText(/上笔提交状态未明 \(unknown\) — 已锁死防盲重试/)).toBeTruthy();
    expect((screen.getByRole("button", { name: /一键创建暂停卡/ }) as HTMLButtonElement).disabled).toBe(true);
    expect((screen.getByRole("button", { name: /仅预览 \/ 演练/ }) as HTMLButtonElement).disabled).toBe(true);

    rerender(<AstroDraftDrawer open={false} dossier={dossierA} onClose={() => {}} />);
    rerender(<AstroDraftDrawer open={true} dossier={dossierA} onClose={() => {}} />);
    expect(await screen.findByText(/上笔提交状态未明 \(unknown\) — 已锁死防盲重试/)).toBeTruthy();
    expect((screen.getByRole("button", { name: /一键创建暂停卡/ }) as HTMLButtonElement).disabled).toBe(true);

    // 切到另一路线 ETHUSDT 不受旧路线 unknown 锁影响
    rerender(<AstroDraftDrawer open={true} dossier={dossierB} onClose={() => {}} />);
    expect(screen.queryByText(/上笔提交状态未明/)).toBeNull();
    expect((screen.getByRole("button", { name: /一键创建暂停卡/ }) as HTMLButtonElement).disabled).toBe(false);
  });

  it("redteam P2: awaits pending getAstroStatus() when preview resolves first, and fails closed when status fetch fails", async () => {
    // 1) preview 先于 getAstroStatus() 返回，随后 status 落地为 dry_run_only=true -> 必须等待后自动刹停
    let resolveStatus!: (val: unknown) => void;
    vi.mocked(getAstroStatus).mockReturnValueOnce(
      new Promise((resolve) => {
        resolveStatus = resolve;
      }) as never
    );
    vi.mocked(previewWebAstroDraft).mockResolvedValueOnce(makeCleanDraft({ draft_id: "draft-status-slow" }));

    const first = render(<AstroDraftDrawer open={true} dossier={makeCleanDossier()} onClose={() => {}} />);
    fireEvent.click(screen.getByRole("button", { name: /一键创建暂停卡/ }));
    await waitFor(() => {
      expect(previewWebAstroDraft).toHaveBeenCalledTimes(1);
    });
    // status 尚未返回前绝不能提前 confirm
    expect(confirmWebAstroDraft).not.toHaveBeenCalled();

    resolveStatus({ enabled: true, dry_run_only: true, base_url: "http://astro.local", connected: true });
    const dryBrake = await screen.findByTestId("astro-one-click-brake-alert");
    expect(dryBrake.textContent).toMatch(/ASTRO_DRY_RUN_ONLY=true/);
    expect(confirmWebAstroDraft).not.toHaveBeenCalled();
    first.unmount();

    // 2) getAstroStatus() 失败 (null) -> Fail-Closed 自动刹停在第二步，绝不盲目 confirm
    vi.mocked(getAstroStatus).mockRejectedValueOnce(new Error("status endpoint 503"));
    vi.mocked(previewWebAstroDraft).mockResolvedValueOnce(makeCleanDraft({ draft_id: "draft-status-err" }));

    render(<AstroDraftDrawer open={true} dossier={makeCleanDossier()} onClose={() => {}} />);
    fireEvent.click(screen.getByRole("button", { name: /一键创建暂停卡/ }));

    const unknownStatusBrake = await screen.findByTestId("astro-one-click-brake-alert");
    expect(unknownStatusBrake.textContent).toMatch(/dry_run_only 状态未知/);
    expect(confirmWebAstroDraft).not.toHaveBeenCalled();
  });

  it("renders initialBrakeReasons immediately when expanded from quick-create brake (#T075)", async () => {
    const updDraft = makeCleanDraft({
      draft_id: "draft-upd-initial",
      expected_action: "UPDATE_PAUSED_EMPTY",
      expected_card_id: "CARD_OLD_1",
      diff: [{ field: "openPosition", label: "开仓阈值", old: "0.99", new: "0.98" }]
    });
    render(
      <AstroDraftDrawer
        open={true}
        dossier={makeCleanDossier()}
        initialDraft={updDraft}
        initialBrakeReasons={["命中同路线空仓暂停卡（将走原地更新），请核对旧值→新值差异后人工确认"]}
        onClose={() => {}}
      />
    );
    const brakeAlert = await screen.findByTestId("astro-one-click-brake-alert");
    expect(brakeAlert.textContent).toContain("原地更新");
  });

  it("redteam P1: preserves presetOverride notice and requires_manual_close_ack gate when opening with initialDraft", async () => {
    const dossier = makeCleanDossier();
    const updDraft = makeCleanDraft({
      draft_id: "draft-upd-with-preset",
      expected_action: "UPDATE_PAUSED_EMPTY",
      expected_card_id: "CARD_OLD_2",
      diff: [{ field: "openPosition", label: "开仓阈值", old: "0.99", new: "0.985" }]
    });
    const override: AstroDraftPresetOverride = {
      nonce: 202,
      routeIdentityKey: buildDossierRouteIdentityKey(dossier, updDraft),
      presetKey: "ambush-b-ack",
      label: "快枪档",
      targetRr: 1.4,
      evidenceTsMs: dossier.generated_at_ms,
      open_spread_pct: 1.45,
      close_spread_pct: 0.25,
      disable_close: false,
      strategy_intent: "SPREAD_REVERSION",
      requires_manual_close_ack: true,
      manual_close_deadline_text: "20:00 前"
    };
    render(
      <AstroDraftDrawer
        open={true}
        dossier={dossier}
        initialDraft={updDraft}
        presetOverride={override}
        onClose={() => {}}
      />
    );
    expect(await screen.findByText(/已套用预设「快枪档」/)).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: /填入 XMR-XMR/ }));
    const confirmBtn = screen.getByRole("button", { name: /确认原地更新暂停卡/ }) as HTMLButtonElement;
    expect(confirmBtn.disabled).toBe(true);
    fireEvent.click(screen.getByRole("checkbox"));
    expect(confirmBtn.disabled).toBe(false);
  });

  it("redteam P1: shows external in-flight and unknown lock alerts even when previewDraft is null", async () => {
    const dossier = makeCleanDossier();
    const rk = getRouteKeyFromDossier(dossier);

    acquireRouteInFlight(rk);
    const { rerender } = render(<AstroDraftDrawer open={true} dossier={dossier} onClose={() => {}} />);
    expect(await screen.findByTestId("astro-external-inflight-alert")).toBeTruthy();
    expect((screen.getByLabelText("Astro 卡片名") as HTMLInputElement).disabled).toBe(true);
    expect((screen.getByRole("button", { name: /一键创建暂停卡/ }) as HTMLButtonElement).disabled).toBe(true);

    releaseRouteInFlight(rk);
    rerender(<AstroDraftDrawer open={true} dossier={dossier} onClose={() => {}} />);
    await waitFor(() => {
      expect(screen.queryByTestId("astro-external-inflight-alert")).toBeNull();
    });

    markRouteUnknown(rk);
    expect(await screen.findByTestId("astro-unknown-locked-alert")).toBeTruthy();
    expect((screen.getByLabelText("Astro 卡片名") as HTMLInputElement).disabled).toBe(true);
    expect((screen.getByRole("button", { name: /一键创建暂停卡/ }) as HTMLButtonElement).disabled).toBe(true);
    expect((screen.getByRole("button", { name: /仅预览 \/ 演练/ }) as HTMLButtonElement).disabled).toBe(true);
  });
});
