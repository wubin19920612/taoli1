import { fireEvent, render, screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import type { HuiceV23ShadowComparison } from "../../api/triage";
import { HuiceV23DossierCompareStrip, HuiceV23ShadowComparePanel } from "./HuiceV23ShadowComparePanel";

const MOCK_SHADOW: HuiceV23ShadowComparison = {
  enabled: true,
  mode: "shadow",
  summary: {
    mode: "shadow",
    legacy_engine_version: "legacy",
    legacy_params_hash: "legacy-a2fb511",
    v23_engine_version: "v2.3",
    v23_params_hash: "v23-abcdef123456",
    frozen_policy_sha256: "185ff75fdd7df411",
    lpp_takeover_window_hours: 24.0,
    evaluated_at_ms: 1793000000000,
    tick_count: 5,
    session: "ASIA",
    settle_tier: "4H_MID",
    blackout_active: false,
    blackout_reason: null,
    legacy_actionable_count: 2,
    legacy_watch_count: 1,
    v23_total_count: 3,
    legacy_only_blocked_count: 1,
    both_matched_count: 1,
    v23_only_added_count: 2,
    by_sub_track: { MODE1_PULSE: 1, SAME_EXCHANGE_USDC_PULSE: 1, DEX_ZERO_FEE_PULSE: 1 },
    by_reject_code: { V23_TRADFI_CLOSED: 1 },
    markets_seen: 1200,
    opps_seen: 450,
    bybit_perp_count: 62,
    binance_usdc_count: 28,
    lighter_count: 40
  },
  legacy_only_blocked: [
    {
      comparison_type: "legacy_only_blocked",
      route_key: "NVDAUSDT:binance:future:NVDAUSDT->hyperliquid:future:xyz:NVDA",
      symbol: "NVDAUSDT",
      pair_type: "FF",
      route: {
        symbol: "NVDAUSDT",
        pair_type: "FF",
        buy_exchange: "binance",
        buy_market_type: "future",
        buy_raw_symbol: "NVDAUSDT",
        sell_exchange: "hyperliquid",
        sell_market_type: "future",
        sell_raw_symbol: "xyz:NVDA",
        sell_hl_dex: "xyz"
      },
      legacy: {
        engine_version: "legacy",
        params_hash: "legacy-a2fb511",
        signal_id: "sig-nvda",
        legacy_queue: "actionable",
        tier: "J",
        strategy_type: "SPREAD_REVERSION",
        trigger_mode: "PULSE",
        v_star: 0.62,
        h_star: "1h",
        open_spread_pct: 1.05,
        score: 72,
        exec_mode: "TT",
        leverage: 2,
        tranches: 3
      },
      v23: {
        engine_version: "v2.3",
        params_hash: "v23-abcdef123456",
        passed: false,
        tier: "DROPPED",
        v_star: 0.41,
        max_bbo_bp: 18.5,
        h_star: "1h",
        rejects: [
          {
            code: "V23_TRADFI_CLOSED",
            label: "TradFi/亚太休市",
            detail: "买腿 binance:NVDAUSDT 当前处于 TradFi/KRX/TSE 休市窗"
          }
        ]
      },
      reject_codes: ["V23_TRADFI_CLOSED"],
      reject_badges: ["TradFi/亚太休市"]
    }
  ],
  both_matched: [
    {
      comparison_type: "both_matched",
      route_key: "WIFUSDT:binance:future:WIFUSDT->gate:future:WIF_USDT",
      symbol: "WIFUSDT",
      pair_type: "FF",
      route: {
        symbol: "WIFUSDT",
        pair_type: "FF",
        buy_exchange: "binance",
        buy_market_type: "future",
        buy_raw_symbol: "WIFUSDT",
        sell_exchange: "gate",
        sell_market_type: "future",
        sell_raw_symbol: "WIF_USDT"
      },
      legacy: {
        engine_version: "legacy",
        params_hash: "legacy-a2fb511",
        signal_id: "sig-wif",
        legacy_queue: "actionable",
        tier: "S",
        strategy_type: "SPREAD_REVERSION",
        trigger_mode: "PULSE",
        v_star: 1.15,
        h_star: "1h",
        open_spread_pct: 1.42,
        score: 88,
        exec_mode: "TT",
        leverage: 2,
        tranches: 3
      },
      v23: {
        engine_version: "v2.3",
        params_hash: "v23-abcdef123456",
        passed: true,
        tier: "S",
        sub_track: "MODE1_PULSE",
        sub_track_badge: "[v2.3 脉冲]",
        trigger_mode: "MODE1_PULSE",
        v_star: 1.28,
        h_star: "1h",
        hold_min: 60,
        policy_tier: "D2_PULSE_STD_60M",
        policy_label: "D2 标准 60m",
        exec_mode: "MT_SELL",
        maker_exchange: "gate",
        leverage_int: 2,
        effective_leverage: 1.5,
        tranche_weights: [0.35, 0.65],
        step_close: [],
        preset_card_id: "ASTRO_GOLD_120",
        rejects: []
      },
      deltas: {
        v_star_delta_pct: 0.13,
        exec_mode_changed: true,
        horizon_changed: false,
        leverage_changed: true
      }
    }
  ],
  v23_only_added: [
    {
      comparison_type: "v23_only_added",
      shadow_badge: "[v2.3 影子新增]",
      route_key: "PEPEUSDT:bybit:future:1000PEPEUSDT->bybit:future:1000PEPEPERP",
      symbol: "1000PEPEUSDT",
      pair_type: "FF",
      route: {
        symbol: "1000PEPEUSDT",
        pair_type: "FF",
        buy_exchange: "bybit",
        buy_market_type: "future",
        buy_raw_symbol: "1000PEPEUSDT",
        buy_quote: "USDT",
        sell_exchange: "bybit",
        sell_market_type: "future",
        sell_raw_symbol: "1000PEPEPERP",
        sell_quote: "USDC"
      },
      v23: {
        engine_version: "v2.3",
        params_hash: "v23-abcdef123456",
        passed: true,
        tier: "S",
        sub_track: "SAME_EXCHANGE_USDC_PULSE",
        sub_track_badge: "[v2.3 同所UTA]",
        trigger_mode: "MT_USDC_MAKER",
        v_star: 0.42,
        open_spread_pct: 0.56,
        close_spread_pct: 0.51,
        carry_8h_bp: 0,
        h_star: "15m",
        hold_min: 15,
        exec_mode: "MT_SELL",
        maker_exchange: "bybit",
        leverage_int: 2,
        effective_leverage: 2.0,
        tranche_weights: [0.35, 0.65],
        step_close: [],
        preset_card_id: "ASTRO_SAME_EXCHANGE_USDC_PULSE_V23",
        reasons: ["BYBIT 同所 UTA 零强平脉冲（56.0bp ≥ 35bp, G85 通过）"],
        rejects: []
      }
    },
    {
      comparison_type: "v23_only_added",
      shadow_badge: "[v2.3 影子新增]",
      route_key: "TRUMPUSDT:lighter:future:TRUMP->binance:future:TRUMPUSDT",
      symbol: "TRUMPUSDT",
      pair_type: "FF",
      route: {
        symbol: "TRUMPUSDT",
        pair_type: "FF",
        buy_exchange: "lighter",
        buy_market_type: "future",
        buy_raw_symbol: "TRUMP",
        buy_quote: "USDC",
        sell_exchange: "binance",
        sell_market_type: "future",
        sell_raw_symbol: "TRUMPUSDT",
        sell_quote: "USDT"
      },
      v23: {
        engine_version: "v2.3",
        params_hash: "v23-abcdef123456",
        passed: true,
        tier: "J",
        sub_track: "DEX_ZERO_FEE_PULSE",
        sub_track_badge: "[v2.3 0-Fee DEX]",
        trigger_mode: "LIGHTER_ZERO_FEE_25BP",
        v_star: 0.28,
        open_spread_pct: 0.38,
        close_spread_pct: 0.34,
        carry_8h_bp: 0,
        h_star: "15m",
        hold_min: 15,
        exec_mode: "MT_SELL",
        maker_exchange: "binance",
        leverage_int: 2,
        effective_leverage: 2.0,
        tranche_weights: [0.35, 0.65],
        step_close: [],
        preset_card_id: "ASTRO_LIGHTER_ZERO_FEE_25BP_V23",
        reasons: ["Lighter 0-Fee 反转路由（MT_SELL，Maker=binance）"],
        rejects: []
      }
    }
  ]
};

describe("HuiceV23ShadowComparePanel", () => {
  it("renders all three comparison buckets and routes click back to dossier", () => {
    const onSelectRoute = vi.fn();
    render(<HuiceV23ShadowComparePanel shadow={MOCK_SHADOW} onSelectRoute={onSelectRoute} />);

    expect(screen.getByTestId("huice-v23-shadow-panel")).toBeTruthy();
    expect(screen.getByText(/SHADOW 影子并行/)).toBeTruthy();
    expect(screen.getByText(/legacy:legacy-a2fb511 vs v2.3:v23-abcdef123456/)).toBeTruthy();

    // 默认首落 ① 旧推·新拦
    expect(screen.getByTestId("hv23-blocked-card")).toBeTruthy();
    expect(screen.getByText("TradFi/亚太休市")).toBeTruthy();

    // 切到 ② 新旧双命中
    fireEvent.click(screen.getByText("② 新旧双命中"));
    expect(screen.getByTestId("hv23-matched-card")).toBeTruthy();
    expect(screen.getByText(/ASTRO_GOLD_120/)).toBeTruthy();
    expect(screen.getByText(/stepClose=\[\]/)).toBeTruthy();

    // 切到 ③ 旧漏·v2.3 新增并筛选新武器子轨
    fireEvent.click(screen.getByText("③ 旧漏·v2.3 新增"));
    expect(screen.getAllByTestId("hv23-added-card")).toHaveLength(2);
    expect(screen.getAllByText("[v2.3 影子新增]")).toHaveLength(2);

    // 筛选 0-Fee DEX 子轨并点击打开研判
    fireEvent.click(screen.getByText("[v2.3 0-Fee DEX] (1)"));
    expect(screen.getAllByTestId("hv23-added-card")).toHaveLength(1);
    fireEvent.click(screen.getByText("打开研判"));
    expect(onSelectRoute).toHaveBeenCalledWith(
      expect.objectContaining({
        symbol: "TRUMPUSDT",
        buy_exchange: "lighter",
        sell_exchange: "binance",
        buy_raw_symbol: "TRUMP",
        sell_raw_symbol: "TRUMPUSDT"
      })
    );
  });

  it("supports left-sidebar compact mode with whole-card selection and dossier compare strip", () => {
    const onSelectRoute = vi.fn();
    render(
      <>
        <HuiceV23ShadowComparePanel
          variant="sidebar"
          shadow={MOCK_SHADOW}
          searchKeyword="TRUMP"
          onSelectRoute={onSelectRoute}
        />
        <HuiceV23DossierCompareStrip matched={MOCK_SHADOW.both_matched[0]} />
      </>
    );

    // 侧栏模式按关键字过滤后自动命中 TRUMP 新增卡，整卡点击即跳转研判
    expect(screen.getByTestId("hv23-added-card")).toBeTruthy();
    fireEvent.click(screen.getByTestId("hv23-added-card"));
    expect(onSelectRoute).toHaveBeenCalledWith(
      expect.objectContaining({ symbol: "TRUMPUSDT", buy_exchange: "lighter" })
    );

    // 右侧研判单精简对比条正常展示
    expect(screen.getByTestId("hv23-dossier-compare-strip")).toBeTruthy();
    expect(screen.getByText("Huice v2.3 双命中对照")).toBeTruthy();
  });

  it("renders Plan A off-hours warning badge, Option 2 reset soft warning and O-tier observe tag without hard blocking", () => {
    const offhoursMatched = {
      ...MOCK_SHADOW.both_matched[0],
      route_key: "FF:NVDUSDT:bybit:future:NVDUSDT::bitget:future:NVDUSDT:",
      symbol: "NVDUSDT",
      v23: {
        ...MOCK_SHADOW.both_matched[0].v23,
        symbol: "NVDUSDT",
        tier: "O",
        tradfi_offhours: true,
        tradfi_session_reason: "TRADFI_US_HOLIDAY_OR_WEEKEND",
        reset_blackout: true,
        reset_blackout_reason: "POST_RESET_STAMPEDE_BLACKOUT(:00,1H_MINOR)"
      }
    };
    const shadowWithOffhours = {
      ...MOCK_SHADOW,
      summary: {
        ...MOCK_SHADOW.summary,
        blackout_active: true,
        blackout_reason: "POST_RESET_STAMPEDE_BLACKOUT(:00,1H_MINOR)"
      },
      both_matched: [offhoursMatched]
    };
    render(
      <>
        <HuiceV23ShadowComparePanel
          variant="sidebar"
          shadow={shadowWithOffhours}
          searchKeyword="NVDUSDT"
          onSelectRoute={vi.fn()}
        />
        <HuiceV23DossierCompareStrip matched={offhoursMatched} />
      </>
    );

    expect(screen.getByText("双中·O观察")).toBeTruthy();
    expect(screen.getByText("盘外休市")).toBeTruthy();
    expect(screen.getByText("盘外休市·慎扛隔夜")).toBeTruthy();
    expect(screen.getAllByText("整点防踩踏").length).toBeGreaterThanOrEqual(2);
    expect(screen.getByText(/整点防踩踏窗/)).toBeTruthy();
  });

  it("renders Figure 2 compact leg premium/funding grid, plain-Chinese verdict and hover tooltips", async () => {
    const richMatched = {
      ...MOCK_SHADOW.both_matched[0],
      route_key: "FF:SAMSUNGUSDT:hyperliquid:future:xyz:SMSN:xyz:binance:future:SAMSUNGUSDT:",
      symbol: "SAMSUNGUSDT",
      route: {
        symbol: "SAMSUNGUSDT",
        pair_type: "FF",
        buy_exchange: "hyperliquid",
        buy_market_type: "future",
        buy_raw_symbol: "xyz:SMSN",
        buy_hl_dex: "xyz",
        sell_exchange: "binance",
        sell_market_type: "future",
        sell_raw_symbol: "SAMSUNGUSDT"
      },
      v23: {
        ...MOCK_SHADOW.both_matched[0].v23,
        symbol: "SAMSUNGUSDT",
        tier: "S",
        sub_track: "MODE3_INTERMEDIATE_HARVEST",
        sub_track_badge: "[v2.3 切频收息]",
        open_spread_pct: 2.34,
        close_spread_pct: 2.37,
        carry_8h_bp: 139.0,
        min_vol_24h_usdt: 38_900_000,
        max_bbo_bp: 3.0,
        buy_premium_pct: -1.9264,
        sell_premium_pct: 0.3171,
        premium_diff_pct: 2.2435,
        buy_funding_rate_pct: -0.1176,
        buy_funding_interval_hours: 1,
        buy_funding_cap_pct: 4.0,
        buy_funding_floor_pct: -4.0,
        sell_funding_rate_pct: 0.0926,
        sell_funding_interval_hours: 4,
        sell_funding_cap_pct: 0.5,
        sell_funding_floor_pct: -0.5,
        funding_diff_pct: 0.2102,
        exec_mode: "MT_BUY",
        maker_exchange: "hyperliquid",
        h_star: "8h",
        tradfi_offhours: true,
        tradfi_session_reason: "TRADFI_KRX_CLOSED"
      }
    };
    render(
      <HuiceV23ShadowComparePanel
        variant="sidebar"
        shadow={{ ...MOCK_SHADOW, both_matched: [richMatched] }}
        searchKeyword="SAMSUNG"
        onSelectRoute={vi.fn()}
      />
    );

    // 图 2 同款短所标 + 开/平价差 + 溢价/费率双行灰盒 + 大白话建议条
    expect(screen.getByText("HL:xyz")).toBeTruthy();
    expect(screen.getByText("BN")).toBeTruthy();
    expect(screen.getByTestId("hv23-leg-grid")).toBeTruthy();
    expect(screen.getByText("+2.24")).toBeTruthy();
    expect(screen.getByText("+0.2102")).toBeTruthy();
    expect(screen.getByText("1h")).toBeTruthy();
    expect(screen.getByText("4h")).toBeTruthy();
    expect(screen.getByText("切频收息")).toBeTruthy();
    expect(screen.getByText(/挂买吃卖\(HL挂\) · 持8h · 2x两批/)).toBeTruthy();
    expect(screen.getByText(/额 38\.9M/)).toBeTruthy();

    // 悬停标签触发 Tooltip 解释
    fireEvent.mouseOver(screen.getByText("切频收息"));
    expect(await screen.findByText(/两腿结算周期错配/)).toBeTruthy();
  });

  it("preserves spot/perp chips on same-exchange SF, cross-DEX HL chips, UTA chips and tiny funding diff sign", () => {
    const sfSameEx = {
      ...MOCK_SHADOW.both_matched[0],
      route_key: "SF:BTCUSDT:binance:spot:BTCUSDT::binance:future:BTCUSDT:",
      symbol: "BTCUSDT",
      pair_type: "SF",
      route: {
        symbol: "BTCUSDT",
        pair_type: "SF",
        buy_exchange: "binance",
        buy_market_type: "spot",
        buy_raw_symbol: "BTCUSDT",
        sell_exchange: "binance",
        sell_market_type: "future",
        sell_raw_symbol: "BTCUSDT"
      },
      v23: {
        ...MOCK_SHADOW.both_matched[0].v23,
        symbol: "BTCUSDT",
        buy_funding_rate_pct: null,
        sell_funding_rate_pct: 0.0003,
        sell_funding_interval_hours: 8,
        funding_diff_pct: 0.0003,
        max_bbo_bp: Number.NaN
      }
    };
    const hlCrossDex = {
      ...MOCK_SHADOW.both_matched[0],
      route_key: "FF:OPENAIUSDT:hyperliquid:future:io:OAI:io:hyperliquid:future:xyz:OPENAI:xyz",
      symbol: "OPENAIUSDT",
      route: {
        symbol: "OPENAIUSDT",
        pair_type: "FF",
        buy_exchange: "hyperliquid",
        buy_market_type: "future",
        buy_raw_symbol: "io:OAI",
        buy_hl_dex: "io",
        sell_exchange: "hyperliquid",
        sell_market_type: "future",
        sell_raw_symbol: "xyz:OPENAI",
        sell_hl_dex: "xyz"
      },
      v23: {
        ...MOCK_SHADOW.both_matched[0].v23,
        symbol: "OPENAIUSDT"
      }
    };
    render(
      <HuiceV23ShadowComparePanel
        variant="sidebar"
        shadow={{ ...MOCK_SHADOW, both_matched: [sfSameEx, hlCrossDex], legacy_only_blocked: [] }}
        onSelectRoute={vi.fn()}
      />
    );

    // 同所现合必须保留 现 / 永 标识，且 tiny +0.0003 费率差正常绿显，NaN max_bbo 不渲染 NaNbp
    expect(screen.getByText("BN现")).toBeTruthy();
    expect(screen.getByText("BN永")).toBeTruthy();
    expect(screen.getByText("+0.0003").className).toContain("hv23-2a-pos");
    expect(screen.queryByText(/NaN/)).toBeNull();
    // 同所跨 HL 子 DEX 保留 io / xyz 标识
    expect(screen.getByText("HL:io")).toBeTruthy();
    expect(screen.getByText("HL:xyz")).toBeTruthy();

    // 切到新增 Tab 验证同所双永续 UTA 仍显示 BY:USDT / BY:PERP
    fireEvent.click(screen.getByText("新增"));
    expect(screen.getByText("BY:USDT")).toBeTruthy();
    expect(screen.getByText("BY:PERP")).toBeTruthy();
  });
});
