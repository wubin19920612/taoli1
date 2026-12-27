import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type {
  OptionsAlertEventRecord,
  OptionsAlertRuleRecord,
  OptionsMonitorSettings,
  OptionsMonitorStatusResponse,
  OptionsPositionRecord
} from "../api/optionsMonitor";
import type { PutContract } from "../api/optionsPut";
import {
  getOptionsRadarDepth,
  getOptionsRadarRegime,
  scanOptionsRadarBuy,
  scanOptionsRadarCalendarArb,
  scanOptionsRadarCompare,
  scanOptionsRadarCrossArb,
  scanOptionsRadarParityArb,
  scanOptionsRadarSellCall,
  scanOptionsRadarSellPut,
  type BuyContract,
  type BuyScanResponse,
  type CalendarArbResponse,
  type CallContract,
  type CompareScanResponse,
  type CrossArbResponse,
  type DebitSpreadCandidate,
  type MarketRegimeResponse,
  type ParityArbResponse,
  type RadarDepthResponse,
  type RadarSellPutScanResponse,
  type SellCallScanResponse
} from "../api/optionsRadar";
import { AppShell } from "../components/AppShell";
import { ArbitrageTab } from "../components/optionsRadar/ArbitrageTab";
import { MonitorTab } from "../components/optionsRadar/MonitorTab";
import { OptionsPutPage } from "./OptionsPutPage";

const storageKey = "taoli1:options-put-filters.v1";
const asOf = Date.UTC(2026, 11, 6, 3, 0);
const expiry = "2026-12-18";
const expiryMs = Date.UTC(2026, 11, 18, 8);
const putSymbol = "BTC-261218-50000-P";
const okxPutSymbol = "BTC-USD-261218-50000-P";
const fallbackPutSymbol = "BTC-261218-45000-P";
const callSymbol = "BTC-261218-70000-C";
const buyCallSymbol = "BTC-261218-65000-C";
const buyCallShortSymbol = "BTC-261218-75000-C";
const hedgePutSymbol = "BTC-261218-52000-P";
const okxCallSymbol = "BTC-USD-261218-60000-C";
const okxParityPutSymbol = "BTC-USD-261218-60000-P";
const farCallSymbol = "BTC-270129-60000-C";
const nearCallSymbol = "BTC-261218-60000-C";
const farOkxCallSymbol = "BTC-USD-270129-60000-C";

const hitPut: PutContract = {
  symbol: putSymbol, expiry_date: expiry, expiry_ms: expiryMs, expiry_type: "weekly",
  is_major_expiry: true, dte_days: 12, strike: 50_000, unit: 1,
  min_qty: 0.01, max_qty: 100, step_size: 0.01, tick_size: 0.1,
  bid: 310, ask: 320, mid: 315, mark: 316, last: 314, premium: 310,
  mark_iv: 0.63, bid_iv: 0.62, ask_iv: 0.64, atm_iv: 0.58, skew_abs: 0.05,
  bid_skew_abs: 0.04, skew_ratio: 1.0862, term_spread_vs_30d: 0.04,
  abs_delta: 0.25, delta: -0.25, theta: -12, gamma: 0.000045, vega: 14,
  volume: 6, amount: 2000, trade_count: 2, open_interest: 12, open_interest_usd: 3800,
  collateral_per_contract: 50_000, collateral_used_usdt: 50_000, idle_usdt: 0, sell_qty: 1,
  fee_per_contract: 14.4, fee_cap_applied: false, fee_drag_pct: 4.65, net_premium_per_contract: 295.6,
  gross_period_roi_pct: 0.62, net_period_roi_pct: 0.5912, gross_apr_pct: 18.86, net_apr_pct: 17.98,
  daily_yield_per_contract: 24.63, capital_daily_yield_usdt: 24.63, total_net_premium_usdt: 295.6,
  gross_breakeven: 49_690, net_breakeven: 49_704.4, otm_pct: 16.67,
  safety_cushion_pct: 17.16, spread_pct: 3.125, bid_vs_mark_pct: -1.9, suggested_limit_price: 315,
  score: 84, score_components: { yield: 82, safety: 90, vol: 75, liquidity: 85, expiry: 92 },
  flags: [], meets_filter: true, meets_target_price: true, dual_invest_apr_pct: null
};

const fallbackPut: PutContract = {
  ...hitPut, symbol: fallbackPutSymbol, strike: 45_000, collateral_per_contract: 45_000, net_breakeven: 44_704.4,
  score: 71, meets_filter: false, meets_target_price: false
};

const sampleCall: CallContract = {
  symbol: callSymbol, expiry_date: expiry, expiry_ms: expiryMs, expiry_type: "weekly",
  is_major_expiry: true, dte_days: 12, strike: 70_000, unit: 1,
  min_qty: 0.01, max_qty: 100, step_size: 0.01, tick_size: 0.1, native_tick_size: null,
  bid: 420, ask: 430, mark: 426, mid: 425, last: 424, premium: 420,
  native_bid: null, native_ask: null, native_mark: null, native_premium: null,
  fee_per_contract: 14.4, native_fee: null, fee_cap_applied: false, fee_drag_pct: 3.43,
  mark_iv: 0.61, bid_iv: 0.60, ask_iv: 0.62, delta: 0.22, theta: -15, gamma: 0.00003, vega: 18,
  volume: 10, open_interest: 25, spread_pct: 2.33, abs_delta: 0.22, flags: [],
  sell_qty: 1, covered_underlying_qty: 1, idle_underlying_qty: 0, collateral_value_usdt: 60_000,
  net_premium_per_contract: 405.6, native_net_premium_per_contract: null,
  daily_yield_per_contract: 33.8, capital_daily_yield_usdt: 33.8, total_net_premium_usdt: 405.6,
  static_net_apr_pct: 20.56, exercised_apr_pct: 527.12, effective_sell_price: 70_405.6,
  cost_basis_profit_pct: 28.01, upside_room_pct: 16.67, effective_upside_pct: 17.34,
  assign_prob_pct: 22, atm_iv: 0.58, skew_abs: 0.03, term_spread_vs_30d: 0.02,
  suggested_limit_price: 425, suggested_limit_native: null,
  score: 86.5, score_components: { yield: 88, upside: 84, vol: 79, liquidity: 90, expiry: 92 },
  meets_filter: true, meets_target_price: true
};

const sampleBuyCall: BuyContract = {
  symbol: buyCallSymbol, side: "CALL", expiry_date: expiry, expiry_ms: expiryMs, expiry_type: "weekly",
  is_major_expiry: true, dte_days: 12, strike: 65_000, unit: 1,
  min_qty: 0.01, max_qty: 100, step_size: 0.01, tick_size: 0.1, native_tick_size: null,
  bid: 980, ask: 1000, mark: 990, mid: 990, last: 995, premium: 1000,
  native_bid: null, native_ask: null, native_mark: null, native_premium: null,
  fee_per_contract: 14.4, native_fee: null, fee_cap_applied: false, fee_drag_pct: 1.44,
  mark_iv: 0.55, bid_iv: 0.54, ask_iv: 0.56, delta: 0.34, theta: -28, gamma: 0.00004, vega: 21,
  volume: 15, open_interest: 40, spread_pct: 2.0, abs_delta: 0.34, flags: [],
  buy_qty: 1.97, cost_per_contract: 1014.4, native_cost_per_contract: null,
  total_cost_usdt: 1998.37, idle_budget_usdt: 1.63, breakeven_price: 66_014.4, required_move_pct: 10.02,
  target_payoff_multiple: 3.94, target_roi_pct: 294.32, target_pnl_per_contract: 2985.6, target_total_pnl_usdt: 5881.63,
  horizon_option_price: 3420, horizon_roi_pct: 237.15, horizon_multiple: 3.37,
  horizon_note: "理论值（r=0，固定当前 IV，不含退出手续费）",
  theta_decay_pct_per_day: -2.8, elasticity: 20.4, atm_iv: 0.56, skew_abs: -0.01,
  covered_underlying_qty: null, coverage_ratio: null, uncovered_underlying_qty: null,
  insurance_cost_pct: null, insurance_apr_pct: null, deductible_pct: null, floor_price: null,
  max_protected_drawdown_pct: null,
  unhedged_pnl_down_20_usdt: null, hedged_pnl_down_20_usdt: null, unhedged_pnl_down_20_pct: null, hedged_pnl_down_20_pct: null,
  unhedged_pnl_down_30_usdt: null, hedged_pnl_down_30_usdt: null, unhedged_pnl_down_30_pct: null, hedged_pnl_down_30_pct: null,
  score: 83.2, score_components: { payoff: 86, reachability: 80, vol: 78, theta: 82, liquidity: 90 },
  meets_filter: true
};

const sampleHedgePut: BuyContract = {
  ...sampleBuyCall,
  symbol: hedgePutSymbol, side: "PUT", strike: 52_000, delta: -0.24, abs_delta: 0.24,
  buy_qty: 1, cost_per_contract: 620, total_cost_usdt: 620, breakeven_price: 51_380,
  covered_underlying_qty: 1, coverage_ratio: 1, uncovered_underlying_qty: 0,
  insurance_cost_pct: 1.03, insurance_apr_pct: 31.43, deductible_pct: 13.33, floor_price: 51_380,
  max_protected_drawdown_pct: 14.37,
  unhedged_pnl_down_20_usdt: -12_000, hedged_pnl_down_20_usdt: -8620, unhedged_pnl_down_20_pct: -20, hedged_pnl_down_20_pct: -14.37,
  unhedged_pnl_down_30_usdt: -18_000, hedged_pnl_down_30_usdt: -8620, unhedged_pnl_down_30_pct: -30, hedged_pnl_down_30_pct: -14.37,
  score: 81.4, score_components: { cost: 78, protection: 88, vol: 76, liquidity: 84 }
};

const sampleSpread: DebitSpreadCandidate = {
  long_symbol: buyCallSymbol, short_symbol: buyCallShortSymbol, expiry_date: expiry, expiry_ms: expiryMs,
  dte_days: 12, side: "CALL", long_strike: 65_000, short_strike: 75_000, unit: 1, qty: 3,
  long_ask: 1000, short_bid: 380, long_fee_per_contract: 14.4, short_fee_per_contract: 14.4,
  native_long_ask: null, native_short_bid: null, native_long_fee: null, native_short_fee: null,
  native_net_cost_per_contract: null, quote_currency: "USDT",
  net_cost_per_contract: 648.8, max_loss_per_contract: 648.8, max_profit_per_contract: 9351.2,
  max_roi_pct: 1441.31, reward_risk_ratio: 14.41, breakeven_price: 65_648.8, required_move_pct: 9.41,
  cost_saving_pct: 36.04, total_max_loss_usdt: 1946.4, total_max_profit_usdt: 28053.6,
  scenario_pnl_per_contract: 3351.2, target_roi_pct: 516.52,
  net_delta: 0.21, net_theta: -12.5, net_vega: 8.4, score: 88.1,
  notes: ["双腿分开成交不保证锁定净价；仅计开仓费"]
};

function regimeResponse(query: URLSearchParams): MarketRegimeResponse {
  const underlying = query.get("underlying") ?? "BTC";
  return {
    underlying,
    as_of_ms: asOf,
    spot_price: underlying === "ETH" ? 3000 : 60_000,
    stale: false,
    partial_warnings: [],
    regime: {
      status: "rich_sell",
      strategy_bias: "neutral",
      regime_alerts: ["intraday_shock", "term_backwardation"],
      headline: "IV 显著高于实现波动率，暂缓方向偏向（日内现货剧烈波动、近月期限显著倒挂）",
      reasons: [
        "暂缓方向偏向：日内现货相对昨收变动 -6.20%（绝对值 >= 5%），历史日线 RV 滞后于实时波动。",
        "30D IV 主锚 68.00%，来源 Deribit DVOL。"
      ],
      iv_30d_anchor: 0.68,
      iv_30d_source: "deribit_dvol",
      binance_30d_atm_iv: 0.66,
      okx_30d_atm_iv: 0.69,
      deribit_30d_iv: 0.68,
      iv_30d_interpolated: false,
      rv_30d: 0.50,
      rv_7d: 0.48,
      vrp_30d: 0.18,
      iv_rv_ratio_30d: 1.36,
      vrp_7d: 0.22,
      iv_rv_ratio_7d: 1.46,
      term_slope_7d_vs_30d: 0.08,
      rule_based_disclaimer: "状态档位基于公开行情规则判定，仅供参考，不构成投资建议"
    },
    realized_vol: {
      rv_7d: 0.48, rv_14d: 0.49, rv_30d: 0.50, rv_60d: 0.52,
      parkinson_30d: 0.47, deribit_hv_15d: 0.51, intraday_move_pct: -6.2,
      last_close_price: 63_965, last_close_ms: asOf - 3_600_000, valid_days: 90
    },
    deribit: {
      dvol_now: 0.68, dvol_as_of_ms: asOf, iv_rank_1y: 78.5, iv_percentile_1y: 82.4,
      iv_rank_90d: 71.2, iv_percentile_90d: 75.0, dvol_1y_low: 0.41, dvol_1y_high: 0.76, history_days: 365
    },
    term_comparison: [{
      expiry_date: expiry, expiry_ms: expiryMs, expiry_type: "weekly", is_major_expiry: true, dte_days: 12,
      binance_atm_iv: 0.66, okx_atm_iv: 0.69, deribit_atm_iv: 0.67,
      binance_vs_deribit_pts: -0.01, okx_vs_deribit_pts: 0.02,
      binance_put_call_25d_skew: 0.045, okx_put_call_25d_skew: 0.052
    }]
  };
}

function sellPutResponse(query: URLSearchParams): RadarSellPutScanResponse {
  const mode = query.get("pyramid_mode") ?? "same_expiry";
  const underlying = query.get("underlying") ?? "BTC";
  const exchange = query.get("exchange") ?? "binance";
  const basis = query.get("price_basis");
  const isOkx = exchange === "okx";
  const mainSymbol = isOkx ? okxPutSymbol : putSymbol;
  const mainContract: PutContract = { ...hitPut, symbol: mainSymbol, unit: isOkx ? 0.01 : 1 };
  return {
    exchange, underlying, as_of_ms: asOf, index_time_ms: asOf,
    index_price: underlying === "ETH" ? 3000 : 60_000,
    price_basis: basis === "mark" || basis === "mid" ? basis : "bid",
    stale: true, partial_warnings: ["持仓量暂不可用"], anchor_30d_atm_iv: 0.54,
    settlement_type: isOkx ? "inverse" : "linear",
    settle_currency: isOkx ? underlying : "USDT",
    quote_currency: isOkx ? underlying : "USDT",
    settlement_notice: isOkx
      ? "OKX 币本位卖 Put 反向结算，不构成足额 USDT 担保，标的暴跌时币本位赔付非线性扩大"
      : "北京时间到期日 15:30 开始结算价取样，16:00 到期。行权费率 0.015%，上限为期权内在价值的 10%。",
    fee_rate_used: isOkx ? 0.0003 : 0.00024,
    fee_cap_ratio_used: isOkx ? 0.125 : 0.1,
    collateral_guarantee_mode: isOkx ? "inverse_coin_margined_warning" : "full_usdt_zero_leverage",
    native_quotes: isOkx
      ? { [mainSymbol]: { native_bid: 0.0052, native_ask: 0.0054, native_mark: 0.0053, native_fee: 0.000003, suggested_limit_native: 0.0053 } }
      : {},
    term_structure: [{
      expiry_date: expiry, expiry_ms: expiryMs, expiry_type: "weekly", is_major_expiry: true,
      dte_days: 12, atm_iv: 0.58, put_25d_iv: 0.63, term_spread_vs_30d: 0.04, structure_signal: "backwardation"
    }],
    contracts: [fallbackPut, mainContract],
    recommendations: {
      conservative: { contract: mainContract, fallback_contract: null, note: "满足该档全部筛选条件" },
      balanced: { contract: null, fallback_contract: fallbackPut, note: "仅供对照，未满足：档位 Delta" },
      aggressive: { contract: null, fallback_contract: null, note: "无有效买盘且可担保的候选合约" }
    },
    matrix: {
      expiries: [expiry], strikes: ["50000", "45000", "40000"],
      cells: {
        [`${expiry}|50000`]: { ...mainContract, capital_daily_yield_usdt: 29.56 },
        [`${expiry}|45000`]: fallbackPut
      }
    },
    pyramid: {
      mode, layers: [
        { symbol: mainSymbol, expiry_date: expiry, strike: 50_000, unit: 1, budget_usdt: 25_000, sell_qty: 0.5,
          collateral_used_usdt: 25_000, total_net_premium_usdt: 147.8, capital_daily_yield_usdt: 12.315 },
        { symbol: fallbackPutSymbol, expiry_date: expiry, strike: 45_000, unit: 1, budget_usdt: 25_000, sell_qty: 0.5,
          collateral_used_usdt: 22_500, total_net_premium_usdt: 147.8, capital_daily_yield_usdt: 12.315 }
      ],
      collateral_used_usdt: 47_500, idle_usdt: 2500, total_net_premium_usdt: 295.6,
      capital_daily_yield_usdt: 24.63, notes: ["符合条件的到期日或不同行权价不足，已缩减层数"]
    }
  };
}

function sellCallResponse(query: URLSearchParams): SellCallScanResponse {
  const underlying = query.get("underlying") ?? "BTC";
  const exchange = query.get("exchange") ?? "binance";
  const holdingQty = Number(query.get("holding_qty") ?? "1");
  return {
    exchange, underlying, as_of_ms: asOf, index_time_ms: asOf,
    index_price: underlying === "ETH" ? 3000 : 60_000,
    stale: false, partial_warnings: [],
    settlement_type: exchange === "okx" ? "inverse" : "linear",
    settle_currency: exchange === "okx" ? underlying : "USDT",
    quote_currency: exchange === "okx" ? underlying : "USDT",
    settlement_notice: exchange === "okx"
      ? "OKX 币本位反向结算：现货数量覆盖为算术估算"
      : "Binance USDT 正向现金结算：大幅上涨时现金交割会消耗期权账户 USDT 保证金",
    fee_rate_used: exchange === "okx" ? 0.0003 : 0.00024,
    fee_cap_ratio_used: exchange === "okx" ? 0.125 : 0.1,
    anchor_30d_atm_iv: 0.58,
    term_structure: [],
    price_basis: "bid",
    holding_qty: holdingQty,
    target_sell_price: query.get("target_sell_price") ? Number(query.get("target_sell_price")) : null,
    cost_basis_price: query.get("cost_basis_price") ? Number(query.get("cost_basis_price")) : null,
    contracts: [sampleCall],
    recommendations: {
      conservative: { contract: null, fallback_contract: sampleCall, note: "仅供对照，未满足：档位 Delta" },
      balanced: { contract: sampleCall, fallback_contract: null, note: "满足该档全部筛选条件" },
      aggressive: { contract: null, fallback_contract: null, note: "无有效买盘且可备兑覆盖的候选合约" }
    },
    matrix: {
      expiries: [expiry],
      strikes: ["70000"],
      cells: { [`${expiry}|70000`]: sampleCall }
    }
  };
}

function buyResponse(query: URLSearchParams): BuyScanResponse {
  const mode = (query.get("mode") ?? "scenario") as BuyScanResponse["mode"];
  const direction = (query.get("direction") ?? "bullish") as BuyScanResponse["direction"];
  const exchange = query.get("exchange") ?? "binance";
  const underlying = query.get("underlying") ?? "BTC";
  return {
    exchange, underlying, as_of_ms: asOf, index_time_ms: asOf,
    index_price: underlying === "ETH" ? 3000 : 60_000,
    stale: false, partial_warnings: [],
    settlement_type: exchange === "okx" ? "inverse" : "linear",
    settle_currency: exchange === "okx" ? underlying : "USDT",
    quote_currency: exchange === "okx" ? underlying : "USDT",
    settlement_notice: "USDT 正向现金结算，买方最大亏损严格锁定为实付权利金与开仓费（仅计开仓费）",
    fee_rate_used: 0.00024, fee_cap_ratio_used: 0.1, anchor_30d_atm_iv: 0.56, term_structure: [],
    mode, direction, price_basis: "ask",
    target_price_used: mode === "hedge" ? null : 69_000,
    horizon_days_used: query.get("horizon_days") ? Number(query.get("horizon_days")) : null,
    contracts: mode === "scenario" ? [sampleBuyCall] : mode === "hedge" ? [sampleHedgePut] : [],
    spreads: mode === "debit_spread" ? [sampleSpread] : [],
    recommendations: mode === "scenario"
      ? {
        high_winrate: { contract: null, spread: null, note: "高胜率稳健档当前无符合条件的候选合约" },
        balanced: { contract: sampleBuyCall, spread: null, note: "均衡赔率档首选" },
        high_convexity: { contract: null, spread: null, note: "高倍凸性档当前无符合条件的候选合约" }
      }
      : mode === "hedge"
        ? {
          tight_shield: { contract: null, spread: null, note: "贴身防护档当前无符合条件的保险合约" },
          balanced_shield: { contract: sampleHedgePut, spread: null, note: "均衡保险档首选" },
          tail_insurance: { contract: null, spread: null, note: "极端尾部险档当前无符合条件的保险合约" }
        }
        : {
          high_winrate: { contract: null, spread: sampleSpread, note: "高胜率价差" },
          balanced: { contract: null, spread: sampleSpread, note: "综合评分最高价差" },
          high_rr: { contract: null, spread: sampleSpread, note: "高盈亏比价差" }
        }
  };
}

function compareResponse(query: URLSearchParams): CompareScanResponse {
  const underlying = query.get("underlying") ?? "BTC";
  return {
    underlying,
    as_of_ms: asOf,
    stale: false,
    partial_warnings: [],
    summary: {
      matched_count: 12, binance_only_count: 3, okx_only_count: 2, snapshot_gap_ms: 850,
      binance_better_sell_count: 5, okx_better_sell_count: 7, max_sell_advantage_usdt: 36.5,
      binance_better_buy_count: 8, okx_better_buy_count: 4, max_buy_saving_usdt: 28.4
    },
    rows: [{
      expiry_ms: expiryMs, expiry_date: expiry, expiry_type: "weekly", is_major_expiry: true,
      dte_days: 12, strike: 50_000, side: "PUT",
      binance: {
        exchange: "binance", symbol: putSymbol, as_of_ms: asOf, index_price: 60_000, unit: 1,
        settlement_type: "linear", settle_currency: "USDT", quote_currency: "USDT", settlement_notice: "Binance USDT 正向现金结算",
        bid: 310, ask: 320, mark: 315, native_bid: null, native_ask: null, native_mark: null,
        spread_pct: 3.125, bid_iv: 0.62, ask_iv: 0.64, mark_iv: 0.63, delta: -0.25, volume: 6, open_interest_usd: 3800,
        fee_rate: 0.00024, fee_cap_ratio: 0.1, sell_fee_per_unit: 14.4, buy_fee_per_unit: 14.4,
        net_sell_price_usd: 295.6, net_buy_price_usd: 334.4, sell_net_apr_pct: 17.98
      },
      okx: {
        exchange: "okx", symbol: okxPutSymbol, as_of_ms: asOf - 850, index_price: 60_000, unit: 0.01,
        settlement_type: "inverse", settle_currency: "BTC", quote_currency: "BTC", settlement_notice: "OKX 币本位反向结算",
        bid: 350, ask: 362, mark: 356, native_bid: 0.0058, native_ask: 0.006, native_mark: 0.0059,
        spread_pct: 3.31, bid_iv: 0.66, ask_iv: 0.68, mark_iv: 0.67, delta: -0.26, volume: 12, open_interest_usd: 5200,
        fee_rate: 0.0003, fee_cap_ratio: 0.125, sell_fee_per_unit: 18, buy_fee_per_unit: 18,
        net_sell_price_usd: 332.0, net_buy_price_usd: 380.0, sell_net_apr_pct: 20.19
      },
      deribit_atm_iv: 0.65,
      iv_diff_pts: -0.04,
      best_sell_exchange: "okx",
      sell_advantage_usdt: 36.4,
      sell_advantage_pct: 12.31,
      best_buy_exchange: "binance",
      buy_saving_usdt: 45.6,
      buy_saving_pct: 12.0,
      comparison_notes: ["按当前指数折 USD≈USDT 1:1 估算开仓净价；OKX 为币本位反向结算"]
    }]
  };
}

function depthResponse(query: URLSearchParams): RadarDepthResponse {
  const exchange = query.get("exchange") ?? "binance";
  const underlying = query.get("underlying") ?? "BTC";
  const symbol = query.get("symbol") ?? putSymbol;
  const orderSide = (query.get("order_side") ?? "sell") as "sell" | "buy";
  const orderQty = query.get("order_qty") ? Number(query.get("order_qty")) : null;
  const isOkx = exchange === "okx";
  return {
    exchange, underlying, symbol, side: symbol.endsWith("-C") ? "CALL" : "PUT",
    as_of_ms: asOf, index_price: 60_000, unit: isOkx ? 0.01 : 1,
    settlement_type: isOkx ? "inverse" : "linear",
    settle_currency: isOkx ? underlying : "USDT",
    quote_currency: isOkx ? underlying : "USDT",
    settlement_notice: isOkx ? "OKX 币本位反向结算" : "",
    order_side: orderSide,
    order_qty: orderQty,
    fillable_at_top: false,
    filled_qty: orderQty ? 0.7 : null,
    remaining_qty: orderQty ? 0.3 : null,
    covered_underlying_qty: orderQty ? (isOkx ? 0.007 : 0.7) : null,
    estimated_fill_vwap_usd: orderQty ? 305.714 : null,
    estimated_fill_vwap_native: orderQty ? (isOkx ? 0.0051 : 305.714) : null,
    depth_coverage_ratio: orderQty ? 0.7 : null,
    bids: [
      { price_usd: 310, native_price: isOkx ? 0.0052 : 310, qty: 0.4, covered_underlying_qty: isOkx ? 0.004 : 0.4, native_notional: 124, usd_notional: 124 },
      { price_usd: 300, native_price: isOkx ? 0.005 : 300, qty: 0.3, covered_underlying_qty: isOkx ? 0.003 : 0.3, native_notional: 90, usd_notional: 90 }
    ],
    asks: [
      { price_usd: 320, native_price: isOkx ? 0.0053 : 320, qty: 0.5, covered_underlying_qty: isOkx ? 0.005 : 0.5, native_notional: 160, usd_notional: 160 }
    ],
    notes: isOkx ? ["OKX 原始盘口按 BTC 报价，USD 价格按当前指数价折算（1 张 = 0.01 BTC）"] : []
  };
}

function crossArbResponse(
  query: URLSearchParams,
  options?: { staleFreshness?: boolean; asOfMs?: number }
): CrossArbResponse {
  const underlying = query.get("underlying") ?? "BTC";
  const freshnessOk = !options?.staleFreshness;
  const now = options?.asOfMs ?? Date.now();
  const sellSymbol = underlying === "ETH" ? "ETH-261218-3000-P" : putSymbol;
  const buySymbol = underlying === "ETH" ? "ETH-USD-261218-3000-P" : okxPutSymbol;
  return {
    underlying,
    as_of_ms: now,
    stale: !freshnessOk,
    partial_warnings: freshnessOk ? [] : ["跨所套利新鲜度门禁未通过：Binance 快照已滞后 45.0 秒（上限 30 秒）"],
    summary: {
      matched_count: 14,
      positive_open_edge_count: 4,
      positive_hedged_edge_count: 3,
      max_spot_hedged_edge_usd: 112.5,
      binance_as_of_ms: freshnessOk ? now : now - 45_000,
      okx_as_of_ms: now - 600,
      snapshot_gap_ms: freshnessOk ? 600 : 44_400,
      freshness_ok: freshnessOk,
      freshness_reason: freshnessOk ? null : "Binance 快照已滞后 45.0 秒（上限 30 秒）"
    },
    opportunities: [{
      expiry_date: expiry,
      expiry_ms: expiryMs,
      expiry_type: "weekly",
      is_major_expiry: true,
      dte_days: 12,
      strike: underlying === "ETH" ? 3000 : 50_000,
      side: "PUT",
      direction: "sell_binance_buy_okx",
      sell_exchange: "binance",
      buy_exchange: "okx",
      sell_symbol: sellSymbol,
      buy_symbol: buySymbol,
      sell_unit: 1,
      buy_unit: 0.01,
      sell_bid_usd: 2850,
      buy_ask_usd: 2700,
      okx_native_price: 0.045,
      okx_quote_currency: underlying,
      sell_open_fee_usd: 14.4,
      buy_open_fee_usd: 18,
      gross_spread_usd: 150,
      net_open_edge_usd: 117.6,
      okx_signed_coin_flow: -0.045,
      spot_1pct_coin_exposure_usd: 27,
      spot_fx_hedge_fee_usd: 5.1,
      spot_hedged_edge_usd: 112.5,
      edge_pct_of_spot: 0.1875,
      est_ref_apr_pct: 5.7,
      sell_spread_pct: 1.8,
      buy_spread_pct: 2.1,
      bn_mark_iv: 0.64,
      okx_mark_iv: 0.60,
      iv_diff_pts: 0.04,
      abs_delta: 0.28,
      score: 76.5,
      executable_flag: freshnessOk,
      risk_notes: ["买 OKX 净支出 0.0450 BTC/币名义，需即刻买入现货锁汇"]
    }],
    risk_disclaimer: "跨所保证金不可抵消，Binance 30 分钟 TWAP USDT 交割与 OKX 币本位指数存在结算价差，仅按公开盘口与开仓换汇口径估算，不构成无风险锁定收益。"
  };
}

function parityArbResponse(
  query: URLSearchParams,
  options?: { missingFunding?: boolean; asOfMs?: number }
): ParityArbResponse {
  const exchange = query.get("exchange") ?? "binance";
  const underlying = query.get("underlying") ?? "BTC";
  const isOkx = exchange === "okx";
  const missingFunding = Boolean(options?.missingFunding);
  const now = options?.asOfMs ?? Date.now();
  const perpSymbol = isOkx ? `${underlying}-USDT-SWAP` : `${underlying}USDT`;
  const callSym = isOkx ? okxCallSymbol : nearCallSymbol;
  const putSym = isOkx ? okxParityPutSymbol : "BTC-261218-60000-P";
  const qScale = isOkx ? 0.945 : 1;
  return {
    exchange,
    underlying,
    as_of_ms: now,
    index_price: underlying === "ETH" ? 3000 : 60_000,
    stale: false,
    partial_warnings: [],
    perp: {
      exchange,
      underlying,
      symbol: perpSymbol,
      bid: 60_010,
      ask: 60_020,
      mark_price: 60_015,
      index_price: 60_000,
      bbo_as_of_ms: now - 200,
      funding_rate: missingFunding ? null : 0.0001,
      funding_interval_hours: missingFunding ? null : 8,
      funding_interval_assumed: !isOkx && !missingFunding,
      funding_apr_pct: missingFunding ? null : 10.95,
      funding_as_of_ms: missingFunding ? null : now - 1000,
      next_funding_time_ms: missingFunding ? null : now + 3_600_000
    },
    summary: {
      evaluated_pairs: 6,
      positive_basis_count: 2,
      best_basis_net_apr_pct: 14.2,
      best_combined_ref_apr_pct: missingFunding ? null : 3.25,
      option_as_of_ms: now,
      perp_bbo_as_of_ms: now - 200,
      perp_funding_as_of_ms: missingFunding ? null : now - 1000,
      freshness_ok: true,
      freshness_reason: null
    },
    opportunities: [{
      exchange,
      settlement_type: isOkx ? "inverse" : "linear",
      quote_currency: isOkx ? underlying : "USDT",
      expiry_date: expiry,
      expiry_ms: expiryMs,
      expiry_type: "weekly",
      is_major_expiry: true,
      dte_days: 12,
      strike: 60_000,
      moneyness_pct: 0,
      direction: "short_syn_long_perp",
      call_symbol: callSym,
      put_symbol: putSym,
      option_unit: isOkx ? 0.01 : 1,
      call_action: "sell",
      put_action: "buy",
      perp_action: "buy",
      call_price_usd: 4100,
      put_price_usd: 3500,
      call_native_price: isOkx ? 0.0683 : null,
      put_native_price: isOkx ? 0.0583 : null,
      perp_price_used: 60_020,
      hedge_perp_qty_per_coin: qScale,
      synthetic_forward_usd: isOkx ? 63_492.06 : 60_600,
      official_forward_usd: 60_520,
      tick_sensitivity_usd: isOkx ? 6.72 : null,
      gross_basis_usd: 580,
      call_open_fee_usd: 14.4,
      put_open_fee_usd: 14.4,
      perp_roundtrip_fee_usd: 60.02,
      total_est_fee_usd: 88.82,
      net_basis_usd: 491.18,
      basis_net_apr_pct: 14.2,
      perp_funding_effect_apr_pct: missingFunding ? null : -10.95,
      combined_ref_apr_pct: missingFunding ? null : 3.25,
      call_spread_pct: 1.5,
      put_spread_pct: 1.7,
      score: 82.4,
      executable_flag: true,
      risk_notes: isOkx
        ? ["每 1 币期权名义配对 0.9450 币线性永续，盘中币本位保证金路径非对称"]
        : ["永续资金费率按当前单期外推，后续浮动且不锁定"]
    }],
    risk_disclaimer: "基差年化已扣期权开仓费与永续开平双边费，未含到期行权费（实值触发另计）；资金费率为当前单期外推参考且浮动不锁定，USD≈USDT 按 1:1 近似。"
  };
}

function calendarArbResponse(
  query: URLSearchParams,
  options?: { asOfMs?: number }
): CalendarArbResponse {
  const exchange = query.get("exchange") ?? "binance";
  const underlying = query.get("underlying") ?? "BTC";
  const isOkx = exchange === "okx";
  const now = options?.asOfMs ?? Date.now();
  return {
    exchange,
    underlying,
    as_of_ms: now,
    index_price: underlying === "ETH" ? 3000 : 60_000,
    stale: false,
    partial_warnings: [],
    summary: {
      evaluated_pairs: 9,
      entry_credit_count: 1,
      positive_iv_spread_count: 5,
      max_iv_spread_pts: 0.065,
      as_of_ms: now,
      freshness_ok: true,
      freshness_reason: null
    },
    opportunities: [{
      exchange,
      settlement_type: isOkx ? "inverse" : "linear",
      quote_currency: isOkx ? underlying : "USDT",
      side: "CALL",
      strike: 60_000,
      moneyness_pct: 0,
      unit: isOkx ? 0.01 : 1,
      near_symbol: isOkx ? okxCallSymbol : nearCallSymbol,
      far_symbol: isOkx ? farOkxCallSymbol : farCallSymbol,
      near_expiry_date: expiry,
      far_expiry_date: "2027-01-29",
      near_expiry_ms: expiryMs,
      far_expiry_ms: expiryMs + 42 * 86_400_000,
      near_dte_days: 12,
      far_dte_days: 54,
      dte_gap_days: 42,
      near_bid_usd: 2300,
      far_ask_usd: 2240,
      near_native_bid: isOkx ? 0.0383 : null,
      far_native_ask: isOkx ? 0.0373 : null,
      near_open_fee_usd: 14.4,
      far_open_fee_usd: 14.4,
      net_debit_per_contract_usd: -31.2,
      native_net_debit_per_contract: isOkx ? -0.00052 : null,
      entry_credit: true,
      near_bid_iv: 0.72,
      far_ask_iv: 0.655,
      far_mark_iv: 0.65,
      iv_spread_pts: 0.065,
      base_far_iv_used: 0.65,
      scenario_pnl_at_k_base_usd: 520,
      scenario_pnl_at_k_iv_down_5_usd: 185,
      scenario_pnl_at_k_iv_down_10_usd: -140,
      base_roi_pct: null,
      breakeven_low_usd: 55_400,
      breakeven_high_usd: 65_100,
      profit_zone_width_pct: 16.17,
      breakeven_status: "bounded",
      net_theta: 18.5,
      net_vega: 32.4,
      net_delta: 0.02,
      near_spread_pct: 1.9,
      far_spread_pct: 2.3,
      score: 88.2,
      risk_notes: [
        "开仓净收款（entry_credit），但不同到期远期贴水/升水基差差异及近月到期实值交割仍可能导致亏损",
        "Vol Crush -10pp 压力情景下 T1 理论盈亏转负"
      ]
    }],
    risk_disclaimer: "开仓收款（entry_credit）仅表示开仓净现金流为收款，不同到期远期基差差异下近月到期交割仍可能亏损；情景盈亏基于近月到期日远月 BS 理论估值且未扣退出/交割费，事件结束后远月 IV 可能同步回落。"
  };
}

let regimeCalls: URL[];
let sellPutCalls: URL[];
let sellCallCalls: URL[];
let buyCalls: URL[];
let compareCalls: URL[];
let depthCalls: URL[];
let crossArbCalls: URL[];
let parityArbCalls: URL[];
let calendarArbCalls: URL[];

beforeEach(() => {
  window.history.replaceState(null, "", "/");
  window.localStorage.clear();
  regimeCalls = [];
  sellPutCalls = [];
  sellCallCalls = [];
  buyCalls = [];
  compareCalls = [];
  depthCalls = [];
  crossArbCalls = [];
  parityArbCalls = [];
  calendarArbCalls = [];
  vi.stubGlobal("fetch", vi.fn(async (input: string) => {
    const url = new URL(input, "http://localhost");
    if (url.pathname === "/api/options/radar/regime") {
      regimeCalls.push(url);
      return Response.json(regimeResponse(url.searchParams));
    }
    if (url.pathname === "/api/options/radar/sell-put") {
      sellPutCalls.push(url);
      return Response.json(sellPutResponse(url.searchParams));
    }
    if (url.pathname === "/api/options/radar/sell-call") {
      sellCallCalls.push(url);
      return Response.json(sellCallResponse(url.searchParams));
    }
    if (url.pathname === "/api/options/radar/buy") {
      buyCalls.push(url);
      return Response.json(buyResponse(url.searchParams));
    }
    if (url.pathname === "/api/options/radar/compare") {
      compareCalls.push(url);
      return Response.json(compareResponse(url.searchParams));
    }
    if (url.pathname === "/api/options/radar/depth") {
      depthCalls.push(url);
      return Response.json(depthResponse(url.searchParams));
    }
    if (url.pathname === "/api/options/radar/arb/cross-exchange") {
      crossArbCalls.push(url);
      return Response.json(crossArbResponse(url.searchParams));
    }
    if (url.pathname === "/api/options/radar/arb/parity-perp") {
      parityArbCalls.push(url);
      return Response.json(parityArbResponse(url.searchParams));
    }
    if (url.pathname === "/api/options/radar/arb/calendar") {
      calendarArbCalls.push(url);
      return Response.json(calendarArbResponse(url.searchParams));
    }
    if (url.pathname === "/api/features") return Response.json({ disabled: [] });
    throw new Error(`意外请求 ${url.pathname}`);
  }));
});

afterEach(() => {
  vi.useRealTimers();
  vi.unstubAllGlobals();
});

function lastParams(calls: URL[]) {
  return Object.fromEntries(calls[calls.length - 1].searchParams);
}

describe("期权雷达工作台", () => {
  it("首屏严格懒加载：仅请求状态条与卖 Put，展示暴跌暂缓警报、三所对照展开与卖 Put 推荐", async () => {
    const user = userEvent.setup();
    render(<OptionsPutPage />);
    expect(await screen.findByText("60,000 USDT")).toBeTruthy();

    // 严格懒加载校验
    expect(regimeCalls).toHaveLength(1);
    expect(sellPutCalls).toHaveLength(1);
    expect(sellCallCalls).toHaveLength(0);
    expect(buyCalls).toHaveLength(0);
    expect(compareCalls).toHaveLength(0);
    expect(depthCalls).toHaveLength(0);
    expect(crossArbCalls).toHaveLength(0);
    expect(parityArbCalls).toHaveLength(0);
    expect(calendarArbCalls).toHaveLength(0);

    // 市场波动率状态条校验（暴跌暂缓偏向警报 + KPI + 三所对照展开）
    const regimeRegion = within(screen.getByRole("region", { name: "市场波动率状态" }));
    expect(regimeRegion.getByText("卖方黄金窗口")).toBeTruthy();
    expect(regimeRegion.getByText("暂缓方向偏向")).toBeTruthy();
    expect(regimeRegion.getByText("日内剧烈波动")).toBeTruthy();
    expect(regimeRegion.getByText("近月期限倒挂")).toBeTruthy();
    expect(regimeRegion.getByText("68%")).toBeTruthy();
    expect(regimeRegion.getByText(/当日涨跌 -6.2%/)).toBeTruthy();
    expect(regimeRegion.getByText("+18 个百分点")).toBeTruthy();

    await user.click(regimeRegion.getByRole("button", { name: /展开波动率明细与三所期限对照/ }));
    expect(regimeRegion.getByText("Parkinson 30D")).toBeTruthy();
    expect(regimeRegion.getByText("Deribit 15D HV")).toBeTruthy();
    expect(regimeRegion.getByText("状态档位基于公开行情规则判定，仅供参考，不构成投资建议")).toBeTruthy();
    expect(regimeRegion.getByText("+2 个百分点")).toBeTruthy();

    // 卖 Put 回归校验
    expect(lastParams(sellPutCalls)).toMatchObject({
      exchange: "binance", underlying: "BTC", price_basis: "bid", capital_usdt: "50000",
      min_premium_usdt: "200", fee_rate: "0.00024", fee_cap_ratio: "0.1"
    });
    const recommendations = within(screen.getByRole("region", { name: "三档推荐" }));
    expect(recommendations.getByText("稳健收租")).toBeTruthy();
    expect(recommendations.getByRole("button", { name: `回退 · ${fallbackPutSymbol}` })).toBeTruthy();

    const list = within(screen.getByRole("region", { name: "优选合约" }));
    expect(list.getByRole("button", { name: putSymbol })).toBeTruthy();
    expect(list.queryByRole("button", { name: fallbackPutSymbol })).toBeNull();
    await user.click(list.getByRole("checkbox", { name: "同时查看未通过筛选的合约" }));
    expect(list.getByRole("button", { name: fallbackPutSymbol })).toBeTruthy();
  });

  it("卖 Put 切 OKX 展示币本位警告与原生报价、自动切换费率；切 ETH 清空目标价并切默认最小权利金", async () => {
    const user = userEvent.setup();
    render(<OptionsPutPage />);
    await screen.findByText("60,000 USDT");

    // 填入目标价后切到 OKX
    const targetInput = screen.getByRole("spinbutton", { name: "心理目标接货价（USDT）" });
    fireEvent.change(targetInput, { target: { value: "52000" } });
    await user.click(screen.getByRole("button", { name: "应用筛选" }));
    await waitFor(() => expect(lastParams(sellPutCalls).target_buy_price).toBe("52000"));

    await user.click(screen.getByRole("radio", { name: "OKX" }));
    expect(await screen.findByText(/OKX 币本位卖 Put 风险提醒/)).toBeTruthy();
    expect(await screen.findByText(/不构成足额 USDT 担保/)).toBeTruthy();
    expect(lastParams(sellPutCalls)).toMatchObject({
      exchange: "okx", fee_rate: "0.0003", fee_cap_ratio: "0.125"
    });
    expect(screen.getByText(/原生买一 0.0052/)).toBeTruthy();

    // 切币种 BTC -> ETH：清空目标价，且默认最小权利金从 200 -> 20
    await user.click(screen.getByRole("radio", { name: "ETH" }));
    await screen.findByText("3,000 USDT");
    expect(lastParams(sellPutCalls)).toMatchObject({
      underlying: "ETH", min_premium_usdt: "20"
    });
    expect(lastParams(sellPutCalls)).not.toHaveProperty("target_buy_price");
    expect(lastParams(regimeCalls).underlying).toBe("ETH");

    // 立即刷新同时对状态条与当前 Tab 传 force=true
    await user.click(screen.getByRole("button", { name: "立即刷新" }));
    await waitFor(() => {
      expect(lastParams(sellPutCalls).force).toBe("true");
      expect(lastParams(regimeCalls).force).toBe("true");
    });
  });

  it("卖 Put 矩阵点击打开通用盘口抽屉，按需请求 /api/options/radar/depth", async () => {
    const user = userEvent.setup();
    render(<OptionsPutPage />);
    await screen.findByText("60,000 USDT");

    await user.click(screen.getByRole("tab", { name: "跨到期日矩阵" }));
    const matrix = within(screen.getByRole("region", { name: "跨到期日热力矩阵" }));
    await user.click(matrix.getByRole("button", { name: /50000 .*净年化 APR 17.98%/ }));

    const dialog = within(await screen.findByRole("dialog", { name: putSymbol }));
    expect(dialog.getByText("Gamma")).toBeTruthy();
    expect(depthCalls).toHaveLength(0);

    await user.click(dialog.getByRole("button", { name: "查看 10 档盘口" }));
    expect(await dialog.findByText("40% · 买一不足")).toBeTruthy();
    expect(dialog.getByText("70%")).toBeTruthy();
    expect(dialog.getByText("305.714")).toBeTruthy();
    expect(dialog.getByRole("table", { name: "买盘" })).toBeTruthy();
    expect(dialog.getByRole("table", { name: "卖盘" })).toBeTruthy();
    expect(Object.fromEntries(depthCalls[0].searchParams)).toEqual({
      exchange: "binance", underlying: "BTC", symbol: putSymbol, limit: "10", order_side: "sell", order_qty: "1"
    });
  });

  it("切换到卖 Call 备兑 Tab 才加载，支持表单提交、三档推荐与矩阵打开盘口抽屉", async () => {
    const user = userEvent.setup();
    render(<OptionsPutPage />);
    await screen.findByText("60,000 USDT");
    expect(sellCallCalls).toHaveLength(0);

    await user.click(screen.getByRole("tab", { name: "卖 Call 备兑" }));
    expect(await screen.findByText("Binance USDT 备兑保证金提醒")).toBeTruthy();
    expect(sellCallCalls).toHaveLength(1);

    const recs = within(screen.getByRole("region", { name: "卖 Call 三档推荐" }));
    expect(recs.getByText("稳健防卖飞")).toBeTruthy();
    expect(recs.getByText("均衡备兑")).toBeTruthy();
    expect(recs.getByText("积极止盈高息")).toBeTruthy();

    const callPane = within(screen.getByRole("generic", { name: "卖 Call 备兑工作区" }));
    fireEvent.change(callPane.getByRole("spinbutton", { name: "持有标的币数（BTC）" }), { target: { value: "2.5" } });
    fireEvent.change(callPane.getByRole("spinbutton", { name: "心理目标止盈卖价（USDT）" }), { target: { value: "72000" } });
    fireEvent.change(callPane.getByRole("spinbutton", { name: "持仓成本均价（USDT）" }), { target: { value: "55000" } });
    await user.click(callPane.getByRole("button", { name: "应用筛选" }));
    await waitFor(() => expect(lastParams(sellCallCalls)).toMatchObject({
      holding_qty: "2.5", target_sell_price: "72000", cost_basis_price: "55000"
    }));

    await user.click(callPane.getByRole("tab", { name: "跨到期热力矩阵" }));
    const matrix = within(screen.getByRole("region", { name: "卖 Call 跨到期热力矩阵" }));
    await user.click(matrix.getByRole("button", { name: /70000 .*静态净年化 20.56%/ }));
    const dialog = within(await screen.findByRole("dialog", { name: callSymbol }));
    expect(dialog.getByText("看涨 Call")).toBeTruthy();
  });

  it("买方优选 Tab 支持情景反推、现货保护保险与借方垂直价差（含买腿/卖腿双向盘口）", async () => {
    const user = userEvent.setup();
    render(<OptionsPutPage />);
    await screen.findByText("60,000 USDT");
    expect(buyCalls).toHaveLength(0);

    await user.click(screen.getByRole("tab", { name: "买方优选" }));
    expect(await screen.findByRole("region", { name: "情景反推三档推荐" })).toBeTruthy();
    expect(lastParams(buyCalls)).toMatchObject({ mode: "scenario", direction: "bullish", price_basis: "ask" });
    expect(screen.getByText("高胜率稳健")).toBeTruthy();
    expect(screen.getByText("均衡赔率")).toBeTruthy();
    expect(screen.getByText("高倍凸性")).toBeTruthy();

    // 切换现货保护保险
    await user.click(screen.getByRole("radio", { name: "现货保护保险" }));
    expect(await screen.findByRole("region", { name: "现货保险三档防护推荐" })).toBeTruthy();
    expect(lastParams(buyCalls).mode).toBe("hedge");
    expect(screen.getByText("贴身防护")).toBeTruthy();
    expect(screen.getByText("均衡保险")).toBeTruthy();
    expect(screen.getByText("极端尾部险")).toBeTruthy();
    expect(screen.getAllByText(/-14.37% vs -30%/).length).toBeGreaterThan(0);

    // 切换借方垂直价差并分别打开买腿/卖腿盘口
    await user.click(screen.getByRole("radio", { name: "借方垂直价差" }));
    expect(await screen.findByRole("region", { name: "借方价差三档组合推荐" })).toBeTruthy();
    expect(lastParams(buyCalls).mode).toBe("debit_spread");

    await user.click(screen.getByRole("button", { name: `查看买腿盘口 ${buyCallSymbol}` }));
    await waitFor(() => expect(depthCalls).toHaveLength(1));
    expect(lastParams(depthCalls)).toMatchObject({ symbol: buyCallSymbol, order_side: "buy", order_qty: "3" });
    await user.click(screen.getByRole("button", { name: "Close" }));

    await user.click(screen.getByRole("button", { name: `查看卖腿盘口 ${buyCallShortSymbol}` }));
    await waitFor(() => expect(depthCalls).toHaveLength(2));
    expect(lastParams(depthCalls)).toMatchObject({ symbol: buyCallShortSymbol, order_side: "sell", order_qty: "3" });
  });

  it("跨所比价 Tab 标注双所对比，支持卖方/买方视角切换并直接打开对应交易所盘口", async () => {
    const user = userEvent.setup();
    render(<OptionsPutPage />);
    await screen.findByText("60,000 USDT");
    expect(compareCalls).toHaveLength(0);

    await user.click(screen.getByRole("tab", { name: "跨所比价" }));
    expect(await screen.findByText("比价视图自动对比双所")).toBeTruthy();
    expect(await screen.findByRole("region", { name: "跨所比价汇总" })).toBeTruthy();
    expect(lastParams(compareCalls)).toMatchObject({ underlying: "BTC", perspective: "sell" });
    expect(screen.getByText("850 ms")).toBeTruthy();
    expect(screen.getByText("OKX 胜出")).toBeTruthy();

    await user.click(screen.getByRole("radio", { name: "买方比价（谁买得省）" }));
    await waitFor(() => expect(lastParams(compareCalls).perspective).toBe("buy"));
    expect(await screen.findByText("Binance 胜出")).toBeTruthy();

    // 点击 OKX 合约直接打开 OKX 买方 10 档盘口
    const tableRegion = within(screen.getByRole("region", { name: "跨所期权比价表" }));
    await user.click(tableRegion.getByRole("button", { name: okxPutSymbol }));
    await waitFor(() => expect(depthCalls).toHaveLength(1));
    expect(lastParams(depthCalls)).toMatchObject({ exchange: "okx", symbol: okxPutSymbol, order_side: "buy" });
  });

  it("老用户 localStorage 迁移与损坏回退完全兼容，AppShell 保留 options-put 路由与低调主题", async () => {
    window.localStorage.setItem(storageKey, JSON.stringify({
      underlying: "ETH", target_buy_price: 2600, autoRefresh: false
    }));
    const { unmount } = render(<OptionsPutPage />);
    await screen.findByText("3,000 USDT");
    expect(lastParams(sellPutCalls)).toMatchObject({ exchange: "binance", underlying: "ETH", target_buy_price: "2600" });
    expect(screen.getByRole("switch", { name: "自动刷新（20 秒）" }).getAttribute("aria-checked")).toBe("false");
    unmount();

    // 损坏 JSON 回退默认
    window.localStorage.setItem(storageKey, "{broken");
    const second = render(<OptionsPutPage />);
    await screen.findByText("60,000 USDT");
    expect(lastParams(sellPutCalls)).toMatchObject({ exchange: "binance", underlying: "BTC", capital_usdt: "50000" });
    second.unmount();

    // AppShell 旧菜单迁移与低调主题
    window.history.replaceState(null, "", "/?page=options-put");
    window.localStorage.setItem("taoli1:navigation-order.v1", JSON.stringify(["instrument", "funding", "dashboard"]));
    window.localStorage.setItem("taoli1:appearance-mode", "quiet");
    window.localStorage.setItem("taoli1:floating-watch-visible.v1", "0");
    render(<AppShell />);
    expect(await screen.findByText("60,000 USDT")).toBeTruthy();
    expect(screen.getAllByRole("menuitem").slice(0, 4).map((item) => item.textContent)).toEqual([
      "标的查询", "资金费率套利", "期权雷达", "实时机会"
    ]);
    const page = screen.getByRole("heading", { name: "期权雷达" }).closest<HTMLElement>(".options-put-page");
    expect(page?.style.getPropertyValue("--options-put-primary")).toBe("#586b66");
  });

  it("后台静默暂停，回到前台恢复状态条与当前 Tab 扫描与 20 秒间隔", async () => {
    vi.useFakeTimers({ toFake: ["setInterval", "clearInterval"] });
    const visibility = vi.spyOn(document, "visibilityState", "get").mockReturnValue("visible");
    await act(async () => { render(<OptionsPutPage />); });
    expect(sellPutCalls).toHaveLength(1);
    expect(regimeCalls).toHaveLength(1);

    visibility.mockReturnValue("hidden");
    await act(async () => { await vi.advanceTimersByTimeAsync(40_000); });
    expect(sellPutCalls).toHaveLength(1);
    expect(regimeCalls).toHaveLength(1);

    visibility.mockReturnValue("visible");
    await act(async () => { document.dispatchEvent(new Event("visibilitychange")); });
    expect(sellPutCalls).toHaveLength(2);
    expect(regimeCalls).toHaveLength(2);

    await act(async () => { await vi.advanceTimersByTimeAsync(20_000); });
    expect(sellPutCalls).toHaveLength(3);
    expect(regimeCalls).toHaveLength(3);
    expect(lastParams(sellPutCalls)).not.toHaveProperty("force");
    visibility.mockRestore();
  });

  it("按查询键去重、键变化立即取消旧请求且旧响应不回写；卖 Put A→B→A 与切 Tab 取消均清理 loading", async () => {
    const user = userEvent.setup();
    interface PendingFetch {
      url: URL;
      signal?: AbortSignal;
      resolve: (res: Response) => void;
    }
    const pendingSellPut: PendingFetch[] = [];
    let deferSellPut = false;

    vi.stubGlobal("fetch", vi.fn((input: string, init?: RequestInit) => {
      const url = new URL(input, "http://localhost");
      if (url.pathname === "/api/options/radar/regime") {
        regimeCalls.push(url);
        return Promise.resolve(Response.json(regimeResponse(url.searchParams)));
      }
      if (url.pathname === "/api/options/radar/sell-put") {
        sellPutCalls.push(url);
        if (deferSellPut) {
          return new Promise<Response>((resolve) => {
            pendingSellPut.push({ url, signal: init?.signal ?? undefined, resolve });
          });
        }
        return Promise.resolve(Response.json(sellPutResponse(url.searchParams)));
      }
      if (url.pathname === "/api/options/radar/sell-call") {
        sellCallCalls.push(url);
        return Promise.resolve(Response.json(sellCallResponse(url.searchParams)));
      }
      throw new Error(`意外请求 ${url.pathname}`);
    }));

    render(<OptionsPutPage />);
    expect(await screen.findByText("60,000 USDT")).toBeTruthy();
    expect(screen.getByRole("region", { name: "三档推荐" })).toBeTruthy();

    // 开启延迟，从 bid -> mid -> mark 连续切换：旧 mid 请求应被 abort，且 mark 请求立即发出
    deferSellPut = true;
    await user.click(screen.getByRole("radio", { name: "中间价 Mid" }));
    await waitFor(() => expect(pendingSellPut).toHaveLength(1));
    // 查询键不匹配时立即隐藏旧 bid 推荐
    expect(screen.queryByRole("region", { name: "三档推荐" })).toBeNull();

    await user.click(screen.getByRole("radio", { name: "标记价 Mark" }));
    await waitFor(() => expect(pendingSellPut).toHaveLength(2));
    expect(pendingSellPut[0].signal?.aborted).toBe(true);
    expect(pendingSellPut[1].url.searchParams.get("price_basis")).toBe("mark");

    // 即使旧 mid 响应后到达，也绝不能回写覆盖 mark
    await act(async () => {
      pendingSellPut[0].resolve(Response.json({
        ...sellPutResponse(pendingSellPut[0].url.searchParams),
        index_price: 99_999
      }));
    });
    expect(screen.queryByText("99,999 USDT")).toBeNull();
    expect(screen.queryByRole("region", { name: "三档推荐" })).toBeNull();

    // 当前 mark 响应到达后正常展示
    await act(async () => {
      pendingSellPut[1].resolve(Response.json(sellPutResponse(pendingSellPut[1].url.searchParams)));
    });
    expect(await screen.findByRole("region", { name: "三档推荐" })).toBeTruthy();

    // 参数 A(mark) -> B(mid，在途) -> A(mark)：中止 B、直接命中 A 缓存并展示 A 数据且不卡 loading
    await user.click(screen.getByRole("radio", { name: "中间价 Mid" }));
    await waitFor(() => expect(pendingSellPut).toHaveLength(3));
    expect(screen.queryByRole("region", { name: "三档推荐" })).toBeNull();

    await user.click(screen.getByRole("radio", { name: "标记价 Mark" }));
    expect(pendingSellPut[2].signal?.aborted).toBe(true);
    expect(pendingSellPut).toHaveLength(3);
    expect(screen.getByRole("region", { name: "三档推荐" })).toBeTruthy();
    expect(screen.queryByText("正在扫描行情…")).toBeNull();

    // 刷新中切走 Tab 会取消请求并同步清理 loading；切回已缓存条件不永久转圈
    await user.click(screen.getByRole("button", { name: "立即刷新" }));
    await waitFor(() => expect(pendingSellPut).toHaveLength(4));
    await user.click(screen.getByRole("tab", { name: "卖 Call 备兑" }));
    expect(pendingSellPut[3].signal?.aborted).toBe(true);

    await user.click(screen.getByRole("tab", { name: "卖 Put 抄底" }));
    expect(screen.getByRole("region", { name: "三档推荐" })).toBeTruthy();
    expect(screen.queryByLabelText("更新行情中")).toBeNull();
  });

  it("卖 Call 切币种/交易所首帧即发干净参数、按币种隔离持仓并保留手改费率与未提交草稿", async () => {
    const user = userEvent.setup();
    render(<OptionsPutPage />);
    await screen.findByText("60,000 USDT");

    // 切到卖 Call 备兑
    await user.click(screen.getByRole("tab", { name: "卖 Call 备兑" }));
    await screen.findByText("Binance USDT 备兑保证金提醒");
    const callPane = within(screen.getByRole("generic", { name: "卖 Call 备兑工作区" }));

    // 核对统一的单币权利金标签
    await user.click(callPane.getByRole("button", { name: /备兑高级筛选/ }));
    expect(callPane.getByRole("spinbutton", { name: "最小单币权利金（USD/币）" })).toBeTruthy();

    // 在 Binance BTC 设置持仓 2.5、目标价 72000、成本价 55000，并手改费率为 0.03%（与 OKX 默认同值）
    fireEvent.change(callPane.getByRole("spinbutton", { name: "持有标的币数（BTC）" }), { target: { value: "2.5" } });
    fireEvent.change(callPane.getByRole("spinbutton", { name: "心理目标止盈卖价（USDT）" }), { target: { value: "72000" } });
    fireEvent.change(callPane.getByRole("spinbutton", { name: "持仓成本均价（USDT）" }), { target: { value: "55000" } });
    fireEvent.change(callPane.getByRole("spinbutton", { name: "交易费率（%）" }), { target: { value: "0.03" } });
    await user.click(callPane.getByRole("button", { name: "应用筛选" }));
    await waitFor(() => expect(lastParams(sellCallCalls)).toMatchObject({
      underlying: "BTC", holding_qty: "2.5", target_sell_price: "72000", cost_basis_price: "55000",
      fee_rate: "0.0003", fee_cap_ratio: "0.1"
    }));

    // 切 BTC -> ETH：仅发 1 次干净请求，不能带旧目标价/旧成本价/旧权利金/旧 BTC 持仓
    const callsBeforeEth = sellCallCalls.length;
    await user.click(screen.getByRole("radio", { name: "ETH" }));
    await waitFor(() => expect(sellCallCalls).toHaveLength(callsBeforeEth + 1));
    expect(lastParams(sellCallCalls)).toMatchObject({
      underlying: "ETH", holding_qty: "1", min_premium_usdt: "20"
    });
    expect(lastParams(sellCallCalls)).not.toHaveProperty("target_sell_price");
    expect(lastParams(sellCallCalls)).not.toHaveProperty("cost_basis_price");

    // 设置 ETH 持仓 10 后切回 BTC：BTC 恢复自己的 2.5，绝不把 10 ETH 当成 10 BTC
    fireEvent.change(callPane.getByRole("spinbutton", { name: "持有标的币数（ETH）" }), { target: { value: "10" } });
    await user.click(callPane.getByRole("button", { name: "应用筛选" }));
    await waitFor(() => expect(lastParams(sellCallCalls)).toMatchObject({ underlying: "ETH", holding_qty: "10" }));

    const callsBeforeBtc = sellCallCalls.length;
    await user.click(screen.getByRole("radio", { name: "BTC" }));
    await waitFor(() => expect(sellCallCalls).toHaveLength(callsBeforeBtc + 1));
    expect(lastParams(sellCallCalls)).toMatchObject({
      underlying: "BTC", holding_qty: "2.5", min_premium_usdt: "200"
    });

    // 手改过的费率（0.03%）在 Binance -> OKX -> Binance 往返中保持 0.03%，未手改的手续费上限随所同步
    const callsBeforeOkx = sellCallCalls.length;
    await user.click(screen.getByRole("radio", { name: "OKX" }));
    await waitFor(() => expect(sellCallCalls).toHaveLength(callsBeforeOkx + 1));
    expect(lastParams(sellCallCalls)).toMatchObject({
      exchange: "okx", fee_rate: "0.0003", fee_cap_ratio: "0.125"
    });

    // 修改手续费上限草稿但不提交，再切回 Binance：草稿不被覆盖，手改费率仍保留 0.03%
    const capInput = callPane.getByRole("spinbutton", { name: "手续费上限（%）" }) as HTMLInputElement;
    fireEvent.change(capInput, { target: { value: "8.5" } });
    const callsBeforeBackBinance = sellCallCalls.length;
    await user.click(screen.getByRole("radio", { name: "Binance" }));
    await waitFor(() => expect(sellCallCalls).toHaveLength(callsBeforeBackBinance + 1));
    expect(lastParams(sellCallCalls)).toMatchObject({
      exchange: "binance", fee_rate: "0.0003", fee_cap_ratio: "0.1"
    });
    expect(capInput.value).toBe("8.5");
  }, 15_000);

  it("买方优选切币种/交易所首帧即发干净参数并按币种隔离现货保护持仓", async () => {
    const user = userEvent.setup();
    render(<OptionsPutPage />);
    await screen.findByText("60,000 USDT");

    await user.click(screen.getByRole("tab", { name: "买方优选" }));
    await screen.findByRole("region", { name: "情景反推三档推荐" });
    const buyPane = within(screen.getByRole("generic", { name: "买方优选工作区" }));
    fireEvent.change(buyPane.getByRole("spinbutton", { name: "情景目标价（USDT）" }), { target: { value: "75000" } });
    await user.click(buyPane.getByRole("button", { name: "应用筛选" }));
    await waitFor(() => expect(lastParams(buyCalls)).toMatchObject({ underlying: "BTC", target_price: "75000" }));

    const buyCallsBeforeEth = buyCalls.length;
    await user.click(screen.getByRole("radio", { name: "ETH" }));
    await waitFor(() => expect(buyCalls).toHaveLength(buyCallsBeforeEth + 1));
    expect(lastParams(buyCalls).underlying).toBe("ETH");
    expect(lastParams(buyCalls)).not.toHaveProperty("target_price");

    await user.click(buyPane.getByRole("radio", { name: "现货保护保险" }));
    await screen.findByRole("region", { name: "现货保险三档防护推荐" });
    fireEvent.change(buyPane.getByRole("spinbutton", { name: "持有现货币数（ETH）" }), { target: { value: "10" } });
    await user.click(buyPane.getByRole("button", { name: "应用筛选" }));
    await waitFor(() => expect(lastParams(buyCalls)).toMatchObject({ underlying: "ETH", holding_qty: "10" }));

    const buyCallsBeforeBtc = buyCalls.length;
    await user.click(screen.getByRole("radio", { name: "BTC" }));
    await waitFor(() => expect(buyCalls).toHaveLength(buyCallsBeforeBtc + 1));
    expect(lastParams(buyCalls)).toMatchObject({ underlying: "BTC", holding_qty: "1" });
  }, 15_000);

  it("买方看涨切看跌与比价切方向立即撤下旧结果、Tooltip 键盘可聚焦、顶部行情严格同源且过滤零指数", async () => {
    const user = userEvent.setup();
    let resolveDeferredBuy: ((res: Response) => void) | null = null;
    let resolveDeferredCompare: ((res: Response) => void) | null = null;
    let resolveDeferredEthRegime: ((res: Response) => void) | null = null;
    let deferBearishBuy = false;
    let deferPutCompare = false;
    let deferEth = false;
    let compareZeroBinance = true;

    vi.stubGlobal("fetch", vi.fn((input: string) => {
      const url = new URL(input, "http://localhost");
      if (url.pathname === "/api/options/radar/regime") {
        regimeCalls.push(url);
        if (deferEth && url.searchParams.get("underlying") === "ETH") {
          return new Promise<Response>((resolve) => { resolveDeferredEthRegime = resolve; });
        }
        return Promise.resolve(Response.json(regimeResponse(url.searchParams)));
      }
      if (url.pathname === "/api/options/radar/sell-put") {
        sellPutCalls.push(url);
        return Promise.resolve(Response.json(sellPutResponse(url.searchParams)));
      }
      if (url.pathname === "/api/options/radar/buy") {
        buyCalls.push(url);
        if (deferBearishBuy && url.searchParams.get("direction") === "bearish") {
          return new Promise<Response>((resolve) => { resolveDeferredBuy = resolve; });
        }
        return Promise.resolve(Response.json(buyResponse(url.searchParams)));
      }
      if (url.pathname === "/api/options/radar/compare") {
        compareCalls.push(url);
        if (deferPutCompare && url.searchParams.get("side") === "PUT") {
          return new Promise<Response>((resolve) => { resolveDeferredCompare = resolve; });
        }
        if (deferEth && url.searchParams.get("underlying") === "ETH") {
          return new Promise<Response>(() => {});
        }
        const payload = compareResponse(url.searchParams);
        if (compareZeroBinance && payload.rows[0]?.binance && payload.rows[0]?.okx) {
          payload.rows[0].binance.index_price = 0;
          payload.rows[0].okx.index_price = 61_234;
          payload.rows[0].side = "CALL";
        }
        return Promise.resolve(Response.json(payload));
      }
      throw new Error(`意外请求 ${url.pathname}`);
    }));

    render(<OptionsPutPage />);
    await screen.findByText("60,000 USDT");

    // 买方看涨 -> 看跌：在看跌响应返回前，旧 Call 合约和入口必须立即消失
    await user.click(screen.getByRole("tab", { name: "买方优选" }));
    expect(await screen.findByRole("region", { name: "情景反推三档推荐" })).toBeTruthy();
    expect(screen.getAllByRole("button", { name: buyCallSymbol }).length).toBeGreaterThan(0);

    // 提前到达 BS ROI 的 Tooltip 触发器必须为键盘可聚焦按钮
    const bsTooltipBtn = screen.getByRole("button", { name: /提前到达 BS ROI .*估值说明/ });
    expect(bsTooltipBtn.tagName).toBe("BUTTON");

    deferBearishBuy = true;
    await user.click(screen.getByRole("radio", { name: "看跌买 Put" }));
    await waitFor(() => expect(resolveDeferredBuy).not.toBeNull());
    expect(screen.queryByRole("region", { name: "情景反推三档推荐" })).toBeNull();
    expect(screen.queryByRole("button", { name: buyCallSymbol })).toBeNull();

    // 切到跨所比价：跳过 binance.index_price=0 正确取正数 okx.index_price=61234
    await user.click(screen.getByRole("tab", { name: "跨所比价" }));
    expect(await screen.findByText("61,234 USDT")).toBeTruthy();
    const compareTable = within(screen.getByRole("region", { name: "跨所期权比价表" }));
    expect(compareTable.getByText("CALL")).toBeTruthy();

    // 口径备注的 Tooltip 触发器必须为键盘可聚焦按钮
    const noteTooltipBtn = compareTable.getByRole("button", { name: /查看完整口径备注/ });
    expect(noteTooltipBtn.tagName).toBe("BUTTON");

    // 比价切 Put 时，未返回前不得残留旧 Call 行
    deferPutCompare = true;
    await user.click(screen.getByRole("radio", { name: "Put" }));
    await waitFor(() => expect(resolveDeferredCompare).not.toBeNull());
    expect(compareTable.queryByText("CALL")).toBeNull();

    // 切 BTC -> ETH 且 ETH 尚未返回时，顶部行情绝不把 BTC 的 61,234 标成 ETH
    compareZeroBinance = false;
    deferEth = true;
    await user.click(screen.getByRole("radio", { name: "ETH" }));
    await waitFor(() => expect(resolveDeferredEthRegime).not.toBeNull());
    expect(screen.queryByText("61,234 USDT")).toBeNull();
    expect(screen.getByText("ETH 现货指数价")).toBeTruthy();

    // 仅当 ETH regime 返回后，顶部同源展示 ETH 3,000 USDT
    await act(async () => {
      resolveDeferredEthRegime!(Response.json(regimeResponse(new URLSearchParams("underlying=ETH"))));
    });
    expect(await screen.findByText("3,000 USDT")).toBeTruthy();
  });

  it("偏好恢复先定市场再补默认值；恢复默认保留市场与自动刷新；OKX 缺原生限价严显 — 且抽屉继承主题变量", async () => {
    const user = userEvent.setup();
    window.localStorage.setItem(storageKey, JSON.stringify({
      exchange: "okx", underlying: "ETH", autoRefresh: false
    }));
    window.localStorage.setItem("taoli1:appearance-mode", "quiet");
    window.localStorage.setItem("taoli1:floating-watch-visible.v1", "0");
    window.history.replaceState(null, "", "/?page=options-put");

    vi.stubGlobal("fetch", vi.fn(async (input: string) => {
      const url = new URL(input, "http://localhost");
      if (url.pathname === "/api/features") return Response.json({ disabled: [] });
      if (url.pathname === "/api/options/radar/regime") {
        regimeCalls.push(url);
        return Response.json(regimeResponse(url.searchParams));
      }
      if (url.pathname === "/api/options/radar/sell-put") {
        sellPutCalls.push(url);
        const base = sellPutResponse(url.searchParams);
        // 构造 OKX 原生建议限价缺失但原生权利金存在的场景
        base.native_quotes = {
          [okxPutSymbol]: {
            native_bid: 0.0052,
            native_ask: 0.0054,
            native_mark: 0.0053,
            native_premium: 0.0055,
            native_fee: 0.000003,
            suggested_limit_native: null
          }
        };
        return Response.json(base);
      }
      throw new Error(`意外请求 ${url.pathname}`);
    }));

    render(<AppShell />);
    expect(await screen.findByText("3,000 USDT")).toBeTruthy();

    // 先定市场 (okx, ETH) 再补默认 min_premium_usdt=20 与 OKX 费率
    expect(lastParams(sellPutCalls)).toMatchObject({
      exchange: "okx", underlying: "ETH", min_premium_usdt: "20",
      fee_rate: "0.0003", fee_cap_ratio: "0.125"
    });
    expect(screen.getByRole("switch", { name: "自动刷新（20 秒）" }).getAttribute("aria-checked")).toBe("false");

    // 核对卖 Put 最小单币权利金标签 + 修改资金后点击“恢复默认”保留 OKX/ETH/autoRefresh=false
    await user.click(screen.getByRole("button", { name: /高级筛选/ }));
    expect(screen.getByRole("spinbutton", { name: "最小单币权利金（USD/币）" })).toBeTruthy();
    fireEvent.change(screen.getByRole("spinbutton", { name: "抄底资金（USDT）" }), { target: { value: "80000" } });
    await user.click(screen.getByRole("button", { name: "应用筛选" }));
    await waitFor(() => expect(lastParams(sellPutCalls).capital_usdt).toBe("80000"));

    await user.click(screen.getByRole("button", { name: "恢复默认" }));
    await waitFor(() => expect(lastParams(sellPutCalls).capital_usdt).toBe("50000"));
    expect(lastParams(sellPutCalls)).toMatchObject({
      exchange: "okx", underlying: "ETH", min_premium_usdt: "20",
      fee_rate: "0.0003", fee_cap_ratio: "0.125"
    });
    expect(screen.getByRole("switch", { name: "自动刷新（20 秒）" }).getAttribute("aria-checked")).toBe("false");

    // 打开 OKX 合约抽屉：原生建议限价缺失严格显示 —，权利金单独列示；抽屉继承 quiet 主题 CSS 变量
    const list = within(screen.getByRole("region", { name: "优选合约" }));
    await user.click(list.getByRole("button", { name: okxPutSymbol }));
    const dialogEl = await screen.findByRole("dialog", { name: okxPutSymbol });
    const dialog = within(dialogEl);

    const limitLabelCell = dialog.getByText("原生建议限价（ETH）").closest("th");
    expect(limitLabelCell?.nextElementSibling?.textContent).toBe("—");
    const premiumLabelCell = dialog.getByText("原生所选口径权利金（ETH）").closest("th");
    expect(premiumLabelCell?.nextElementSibling?.textContent).toBe("0.0055");

    const drawerRoot = dialogEl.closest<HTMLElement>(".options-radar-depth-drawer");
    expect(drawerRoot?.style.getPropertyValue("--options-put-primary")).toBe("#586b66");
    expect(dialogEl.style.getPropertyValue("--options-put-primary")).toBe("#586b66");
  });

  it("跨所比价区分快照时差三态、超 30 秒不展示胜方，并明确标注 USD 与 OKX 原生报价", async () => {
    const user = userEvent.setup();
    let gapOverride: number | null = null;

    vi.stubGlobal("fetch", vi.fn(async (input: string) => {
      const url = new URL(input, "http://localhost");
      if (url.pathname === "/api/options/radar/regime") {
        regimeCalls.push(url);
        return Response.json(regimeResponse(url.searchParams));
      }
      if (url.pathname === "/api/options/radar/sell-put") {
        sellPutCalls.push(url);
        return Response.json(sellPutResponse(url.searchParams));
      }
      if (url.pathname === "/api/options/radar/compare") {
        compareCalls.push(url);
        const payload = compareResponse(url.searchParams);
        payload.summary.snapshot_gap_ms = gapOverride;
        return Response.json(payload);
      }
      if (url.pathname === "/api/options/radar/depth") {
        depthCalls.push(url);
        return Response.json(depthResponse(url.searchParams));
      }
      throw new Error(`意外请求 ${url.pathname}`);
    }));

    render(<OptionsPutPage />);
    await screen.findByText("60,000 USDT");

    // 态 1：snapshot_gap_ms == null
    gapOverride = null;
    await user.click(screen.getByRole("tab", { name: "跨所比价" }));
    const summaryRegion = within(await screen.findByRole("region", { name: "跨所比价汇总" }));
    expect(summaryRegion.getAllByText("双所时差未知 / 仅单所数据").length).toBeGreaterThan(0);
    expect(summaryRegion.queryByText("30 秒内对齐有效")).toBeNull();
    expect(screen.queryByText("OKX 胜出")).toBeNull();
    expect(screen.queryByText("更优")).toBeNull();

    // 态 2：snapshot_gap_ms > 30_000（35s），即使后端给出 best_sell_exchange 也不得展示胜方
    gapOverride = 35_000;
    await user.click(screen.getByRole("button", { name: "立即刷新" }));
    expect(await summaryRegion.findByText("35.00 s")).toBeTruthy();
    expect(summaryRegion.getAllByText("时差超 30 秒，暂不判定最优").length).toBeGreaterThan(0);
    expect(screen.queryByText("OKX 胜出")).toBeNull();
    expect(screen.queryByText("更优")).toBeNull();

    // 态 3：snapshot_gap_ms <= 30_000（850ms），有效对齐展示胜方与 USD 标示
    gapOverride = 850;
    await user.click(screen.getByRole("button", { name: "立即刷新" }));
    expect(await summaryRegion.findByText("30 秒内对齐有效")).toBeTruthy();
    expect(screen.getByText("OKX 胜出")).toBeTruthy();
    expect(screen.getByText("≈ 332 USD")).toBeTruthy();
    expect(screen.getByText("295.6 USD")).toBeTruthy();

    // 点击 OKX 合约检查盘口抽屉 USD 与原生价列以及标准主题 CSS 变量继承
    const tableRegion = within(screen.getByRole("region", { name: "跨所期权比价表" }));
    await user.click(tableRegion.getByRole("button", { name: okxPutSymbol }));
    const dialogEl = await screen.findByRole("dialog", { name: okxPutSymbol });
    const dialog = within(dialogEl);
    expect(await dialog.findAllByText("折算价（≈ USD）")).toHaveLength(2);
    expect(dialog.getAllByText("原生价（BTC）")).toHaveLength(2);
    expect(dialog.getByText("预计扫盘 VWAP（≈ USD）")).toBeTruthy();
    expect(dialogEl.style.getPropertyValue("--options-put-primary")).toBe("#1677ff");
  });

  it("可交易 0 张保留提示且 /depth 不传 order_qty=0；fillable_at_top 三态清晰展示", async () => {
    const user = userEvent.setup();
    let fillableMode: boolean | null = null;

    vi.stubGlobal("fetch", vi.fn(async (input: string) => {
      const url = new URL(input, "http://localhost");
      if (url.pathname === "/api/options/radar/regime") {
        regimeCalls.push(url);
        return Response.json(regimeResponse(url.searchParams));
      }
      if (url.pathname === "/api/options/radar/sell-put") {
        sellPutCalls.push(url);
        const base = sellPutResponse(url.searchParams);
        base.contracts = [{ ...hitPut, sell_qty: 0 }];
        return Response.json(base);
      }
      if (url.pathname === "/api/options/radar/depth") {
        depthCalls.push(url);
        const base = depthResponse(url.searchParams);
        base.fillable_at_top = fillableMode;
        return Response.json(base);
      }
      throw new Error(`意外请求 ${url.pathname}`);
    }));

    render(<OptionsPutPage />);
    await screen.findByText("60,000 USDT");

    const list = within(screen.getByRole("region", { name: "优选合约" }));
    await user.click(list.getByRole("button", { name: putSymbol }));
    const dialog = within(await screen.findByRole("dialog", { name: putSymbol }));
    expect(dialog.getByText(/当前可交易 0 张/)).toBeTruthy();

    // fillable_at_top = null -> 显示“未知”，且 depth 请求不含 order_qty
    await user.click(dialog.getByRole("button", { name: "查看 10 档盘口" }));
    await waitFor(() => expect(depthCalls).toHaveLength(1));
    expect(lastParams(depthCalls)).not.toHaveProperty("order_qty");
    expect(await dialog.findByText("未知")).toBeTruthy();

    // fillable_at_top = true -> 显示“可全部顶档成交（买一）”
    fillableMode = true;
    await user.click(dialog.getByRole("button", { name: "刷新 10 档盘口" }));
    expect(await dialog.findByText("可全部顶档成交（买一）")).toBeTruthy();
  });

  it("六端点契约回归：零值参数、IV 小数点差、带符号 Theta 百分数与费率往返", async () => {
    const user = userEvent.setup();
    const seenUrls: URL[] = [];
    vi.stubGlobal("fetch", vi.fn(async (input: string) => {
      const url = new URL(input, "http://localhost");
      seenUrls.push(url);
      if (url.pathname === "/api/options/radar/regime") {
        regimeCalls.push(url);
        const payload = regimeResponse(url.searchParams);
        payload.regime.vrp_30d = 0;
        payload.term_comparison[0].binance_vs_deribit_pts = -0.025;
        payload.term_comparison[0].okx_vs_deribit_pts = 0.035;
        return Response.json(payload);
      }
      if (url.pathname === "/api/options/radar/sell-put") {
        sellPutCalls.push(url);
        return Response.json(sellPutResponse(url.searchParams));
      }
      if (url.pathname === "/api/options/radar/sell-call") {
        sellCallCalls.push(url);
        return Response.json(sellCallResponse(url.searchParams));
      }
      if (url.pathname === "/api/options/radar/buy") {
        buyCalls.push(url);
        const payload = buyResponse(url.searchParams);
        payload.contracts = [
          { ...sampleBuyCall, symbol: "BTC-261218-65000-C", theta_decay_pct_per_day: -2.8 },
          { ...sampleBuyCall, symbol: "BTC-261218-66000-C", theta_decay_pct_per_day: 0 },
          { ...sampleBuyCall, symbol: "BTC-261218-67000-C", theta_decay_pct_per_day: 0.45 }
        ];
        return Response.json(payload);
      }
      if (url.pathname === "/api/options/radar/compare") {
        compareCalls.push(url);
        return Response.json(compareResponse(url.searchParams));
      }
      if (url.pathname === "/api/options/radar/depth") {
        depthCalls.push(url);
        return Response.json(depthResponse(url.searchParams));
      }
      throw new Error(`意外请求 ${url.pathname}`);
    }));

    // 1. 直接验证六端点客户端路径、零值与布尔序列化、depth 省略 order_qty=0
    await getOptionsRadarRegime({ underlying: "BTC", force: false });
    await scanOptionsRadarSellPut({
      exchange: "binance", underlying: "BTC", min_dte_days: 0, min_premium_usdt: 0,
      min_abs_delta: 0, max_spread_pct: 0, fee_rate: 0, fee_cap_ratio: 0, otm_only: false
    });
    await scanOptionsRadarSellCall({
      exchange: "okx", underlying: "ETH", min_dte_days: 0, min_premium_usdt: 0,
      fee_rate: 0.0003, fee_cap_ratio: 0.125, only_major_expiries: false
    });
    await scanOptionsRadarBuy({
      exchange: "binance", underlying: "BTC", mode: "scenario", direction: "bullish",
      min_dte_days: 0, max_spread_pct: 0, min_abs_delta: 0, fee_rate: 0, fee_cap_ratio: 0
    });
    await scanOptionsRadarCompare({
      underlying: "BTC", perspective: "sell", min_dte_days: 0, max_spread_pct: 0, min_abs_delta: 0
    });
    await getOptionsRadarDepth({ exchange: "binance", underlying: "BTC", symbol: putSymbol, order_side: "sell", order_qty: 0 });
    await getOptionsRadarDepth({ exchange: "binance", underlying: "BTC", symbol: putSymbol, order_side: "buy", order_qty: 0.5 });

    expect(seenUrls.map((u) => u.pathname)).toEqual([
      "/api/options/radar/regime",
      "/api/options/radar/sell-put",
      "/api/options/radar/sell-call",
      "/api/options/radar/buy",
      "/api/options/radar/compare",
      "/api/options/radar/depth",
      "/api/options/radar/depth"
    ]);
    expect(Object.fromEntries(seenUrls[1].searchParams)).toMatchObject({
      min_dte_days: "0", min_premium_usdt: "0", min_abs_delta: "0",
      max_spread_pct: "0", fee_rate: "0", fee_cap_ratio: "0", otm_only: "false"
    });
    expect(Object.fromEntries(seenUrls[5].searchParams)).not.toHaveProperty("order_qty");
    expect(Object.fromEntries(seenUrls[6].searchParams)).toMatchObject({ order_side: "buy", order_qty: "0.5" });

    // 2. 页面渲染验证：IV 小数点差（0 / -2.5 / +3.5 个百分点）、带符号 Theta%（-2.8% / 0% / +0.45%）与费率表单 0% / 0.024% 往返
    render(<OptionsPutPage />);
    expect(await screen.findByText("60,000 USDT")).toBeTruthy();

    const regimeRegion = within(screen.getByRole("region", { name: "市场波动率状态" }));
    expect(regimeRegion.getByText("0 个百分点")).toBeTruthy();
    await user.click(regimeRegion.getByRole("button", { name: /展开波动率明细与三所期限对照/ }));
    expect(regimeRegion.getByText("-2.5 个百分点")).toBeTruthy();
    expect(regimeRegion.getByText("+3.5 个百分点")).toBeTruthy();

    // 卖 Put 费率百分比往返（0% 与 0.024% 精确提交）
    await user.click(screen.getByRole("button", { name: /高级筛选/ }));
    fireEvent.change(screen.getByRole("spinbutton", { name: "交易费率（%）" }), { target: { value: "0" } });
    fireEvent.change(screen.getByRole("spinbutton", { name: "手续费上限（%）" }), { target: { value: "0" } });
    await user.click(screen.getByRole("button", { name: "应用筛选" }));
    await waitFor(() => expect(lastParams(sellPutCalls)).toMatchObject({ fee_rate: "0", fee_cap_ratio: "0" }));

    fireEvent.change(screen.getByRole("spinbutton", { name: "交易费率（%）" }), { target: { value: "0.024" } });
    fireEvent.change(screen.getByRole("spinbutton", { name: "手续费上限（%）" }), { target: { value: "12.5" } });
    await user.click(screen.getByRole("button", { name: "应用筛选" }));
    await waitFor(() => expect(lastParams(sellPutCalls)).toMatchObject({ fee_rate: "0.00024", fee_cap_ratio: "0.125" }));

    // 买方优选带符号 Theta 百分数渲染（-2.8%、0%、+0.45%）
    await user.click(screen.getByRole("tab", { name: "买方优选" }));
    const buyList = within(await screen.findByRole("region", { name: "买方情景优选列表" }));
    expect(buyList.getByText("-2.8%")).toBeTruthy();
    expect(buyList.getByText("0%")).toBeTruthy();
    expect(buyList.getByText("+0.45%")).toBeTruthy();
  });

  it("套利扫描第 5 Tab 严格懒加载，跨所同合约展示有符号币敞口、过旧禁执行警示并直开双腿盘口", async () => {
    const user = userEvent.setup();
    let staleCross = false;

    vi.stubGlobal("fetch", vi.fn(async (input: string) => {
      const url = new URL(input, "http://localhost");
      if (url.pathname === "/api/options/radar/regime") {
        regimeCalls.push(url);
        return Response.json(regimeResponse(url.searchParams));
      }
      if (url.pathname === "/api/options/radar/sell-put") {
        sellPutCalls.push(url);
        return Response.json(sellPutResponse(url.searchParams));
      }
      if (url.pathname === "/api/options/radar/arb/cross-exchange") {
        crossArbCalls.push(url);
        return Response.json(crossArbResponse(url.searchParams, { staleFreshness: staleCross }));
      }
      if (url.pathname === "/api/options/radar/depth") {
        depthCalls.push(url);
        return Response.json(depthResponse(url.searchParams));
      }
      throw new Error(`意外请求 ${url.pathname}`);
    }));

    render(<OptionsPutPage />);
    await screen.findByText("60,000 USDT");
    expect(crossArbCalls).toHaveLength(0);
    expect(parityArbCalls).toHaveLength(0);
    expect(calendarArbCalls).toHaveLength(0);

    // 切到套利扫描第 5 Tab（默认跨所同合约）
    await user.click(screen.getByRole("tab", { name: "套利扫描" }));
    expect(await screen.findByText("跨所扫描自动对比双所")).toBeTruthy();
    expect(crossArbCalls).toHaveLength(1);
    expect(screen.getByRole("radio", { name: "Binance" })).toHaveProperty("disabled", true);

    // 顶部风险声明、专属筛选条与汇总 KPI
    expect(screen.getAllByText(/跨所保证金不可抵消/).length).toBeGreaterThan(0);
    expect(screen.getByRole("spinbutton", { name: "最大币敞口（币/1币名义）" })).toBeTruthy();
    expect(screen.queryByRole("spinbutton", { name: "永续单边费率（%）" })).toBeNull();
    expect(screen.queryByRole("spinbutton", { name: "最小 IV 倒挂（百分点）" })).toBeNull();
    const summary = within(screen.getByRole("region", { name: "跨所套利汇总" }));
    expect(summary.getByText("14")).toBeTruthy();
    expect(summary.getByText("+112.5 USD")).toBeTruthy();
    expect(summary.getByText("新鲜度通过")).toBeTruthy();

    // 有符号 OKX 币敞口与可聚焦 Tooltip 按钮 + 可执行状态
    const tableRegion = within(screen.getByRole("region", { name: "跨所同合约套利列表" }));
    expect(tableRegion.getByText("卖 BN 买 OKX")).toBeTruthy();
    expect(tableRegion.getByText("可执行")).toBeTruthy();
    const coinFlowBtn = tableRegion.getByRole("button", { name: /OKX 有符号币现金流 -0.045 BTC/ });
    expect(coinFlowBtn.tagName).toBe("BUTTON");
    expect(tableRegion.getByText("1% 敏感度 27 USD")).toBeTruthy();

    // 点击卖腿/买腿盘口按钮直开 RadarDepthDrawer
    await user.click(tableRegion.getByRole("button", { name: `查看卖腿盘口 ${putSymbol}` }));
    await waitFor(() => expect(depthCalls).toHaveLength(1));
    expect(lastParams(depthCalls)).toMatchObject({ exchange: "binance", symbol: putSymbol, order_side: "sell" });
    await user.click(screen.getByRole("button", { name: "Close" }));

    await user.click(tableRegion.getByRole("button", { name: `查看买腿盘口 ${okxPutSymbol}` }));
    await waitFor(() => expect(depthCalls).toHaveLength(2));
    expect(lastParams(depthCalls)).toMatchObject({ exchange: "okx", symbol: okxPutSymbol, order_side: "buy" });
    await user.click(screen.getByRole("button", { name: "Close" }));

    // 模拟双所过旧禁执行警示
    staleCross = true;
    await user.click(screen.getByRole("button", { name: "立即刷新" }));
    expect(await screen.findByText(/双所行情新鲜度门禁未通过 · 当前结果仅观察禁止执行/)).toBeTruthy();
    expect(tableRegion.getByText("仅观察（行情陈旧或超差）")).toBeTruthy();
  });

  it("平价合成永续展示永续参考条、assumed 8h、缺资费严显 —、OKX q≠1 与三腿明细展开直开盘口", async () => {
    const user = userEvent.setup();
    let missingFunding = false;

    vi.stubGlobal("fetch", vi.fn(async (input: string) => {
      const url = new URL(input, "http://localhost");
      if (url.pathname === "/api/options/radar/regime") {
        regimeCalls.push(url);
        return Response.json(regimeResponse(url.searchParams));
      }
      if (url.pathname === "/api/options/radar/sell-put") {
        sellPutCalls.push(url);
        return Response.json(sellPutResponse(url.searchParams));
      }
      if (url.pathname === "/api/options/radar/arb/cross-exchange") {
        crossArbCalls.push(url);
        return Response.json(crossArbResponse(url.searchParams));
      }
      if (url.pathname === "/api/options/radar/arb/parity-perp") {
        parityArbCalls.push(url);
        return Response.json(parityArbResponse(url.searchParams, { missingFunding }));
      }
      if (url.pathname === "/api/options/radar/depth") {
        depthCalls.push(url);
        return Response.json(depthResponse(url.searchParams));
      }
      throw new Error(`意外请求 ${url.pathname}`);
    }));

    render(<OptionsPutPage />);
    await screen.findByText("60,000 USDT");

    await user.click(screen.getByRole("tab", { name: "套利扫描" }));
    await screen.findByRole("region", { name: "跨所套利汇总" });

    // 切到平价合成永续：只展示平价筛选条，且交易所解除禁用
    await user.click(screen.getByRole("radio", { name: "平价合成永续" }));
    const perpBar = within(await screen.findByRole("region", { name: "永续参考行情" }));
    expect(screen.queryByText("跨所扫描自动对比双所")).toBeNull();
    expect(screen.getByRole("radio", { name: "OKX" })).toHaveProperty("disabled", false);
    expect(perpBar.getByText("BTCUSDT")).toBeTruthy();
    expect(perpBar.getByText("周期 推定 8h")).toBeTruthy();
    expect(perpBar.getByText("+0.01%")).toBeTruthy();
    expect(perpBar.getByText("+10.95%")).toBeTruthy();
    expect(screen.getByRole("spinbutton", { name: "永续单边费率（%）" })).toBeTruthy();
    expect(screen.queryByRole("spinbutton", { name: "最大币敞口（币/1币名义）" })).toBeNull();
    expect(screen.queryByRole("spinbutton", { name: "最小 IV 倒挂（百分点）" })).toBeNull();
    expect(lastParams(parityArbCalls)).toMatchObject({
      exchange: "binance", underlying: "BTC", fee_rate: "0.00024", fee_cap_ratio: "0.1"
    });

    // 切 OKX：首帧自动携带 OKX 默认费率，展示 q≠1 与 1-tick 敏感度，且展开三腿明细直开 Call/Put 盘口
    const parityCallsBeforeOkx = parityArbCalls.length;
    await user.click(screen.getByRole("radio", { name: "OKX" }));
    await waitFor(() => expect(parityArbCalls).toHaveLength(parityCallsBeforeOkx + 1));
    expect(lastParams(parityArbCalls)).toMatchObject({
      exchange: "okx", fee_rate: "0.0003", fee_cap_ratio: "0.125"
    });

    const parityList = within(await screen.findByRole("region", { name: "平价合成永续套利列表" }));
    expect(parityList.getByText("0.945 币永续 / 1 币期权")).toBeTruthy();
    expect(parityList.getByText("反向缩放 q≠1")).toBeTruthy();
    expect(parityList.getByText("1-tick 敏感度 ±6.72 USD")).toBeTruthy();
    expect(parityList.getByText("官方 fwdPx 60,520 USD")).toBeTruthy();

    // 展开三腿明细（Call + Put + 永续）并点击 Call/Put 盘口
    await user.click(parityList.getByRole("button", { name: /展开三腿明细/ }));
    const legsPanel = within(await screen.findByRole("generic", { name: `三腿明细 ${okxCallSymbol}` }));
    expect(legsPanel.getByText(okxCallSymbol)).toBeTruthy();
    expect(legsPanel.getByText(okxParityPutSymbol)).toBeTruthy();
    expect(legsPanel.getByText("BTC-USDT-SWAP")).toBeTruthy();

    await user.click(legsPanel.getByRole("button", { name: "Call 10 档盘口" }));
    await waitFor(() => expect(depthCalls).toHaveLength(1));
    expect(lastParams(depthCalls)).toMatchObject({ exchange: "okx", symbol: okxCallSymbol, order_side: "sell" });
    await user.click(screen.getByRole("button", { name: "Close" }));

    await user.click(legsPanel.getByRole("button", { name: "Put 10 档盘口" }));
    await waitFor(() => expect(depthCalls).toHaveLength(2));
    expect(lastParams(depthCalls)).toMatchObject({ exchange: "okx", symbol: okxParityPutSymbol, order_side: "buy" });
    await user.click(screen.getByRole("button", { name: "Close" }));

    // 缺资费场景：合并参考年化严格显示 —，绝不填 0
    missingFunding = true;
    await user.click(screen.getByRole("button", { name: "立即刷新" }));
    expect(await screen.findByText("资金费率暂缺")).toBeTruthy();
    expect(parityList.getByText("合并 —")).toBeTruthy();
    expect(parityList.getByText("资费影响 —")).toBeTruthy();
  });

  it("日历倒挂展示客观开仓收款标签、Vol Crush -5pp/-10pp 情景与直开近/远月盘口", async () => {
    const user = userEvent.setup();
    render(<OptionsPutPage />);
    await screen.findByText("60,000 USDT");

    await user.click(screen.getByRole("tab", { name: "套利扫描" }));
    await screen.findByRole("region", { name: "跨所套利汇总" });

    await user.click(screen.getByRole("radio", { name: "日历倒挂" }));
    const calSummary = within(await screen.findByRole("region", { name: "日历倒挂汇总" }));
    expect(screen.getByRole("spinbutton", { name: "最小 IV 倒挂（百分点）" })).toBeTruthy();
    expect(screen.queryByRole("spinbutton", { name: "最大币敞口（币/1币名义）" })).toBeNull();
    expect(screen.queryByRole("spinbutton", { name: "永续单边费率（%）" })).toBeNull();
    expect(calSummary.getByText("9")).toBeTruthy();
    expect(calSummary.getByText("+6.5 个百分点")).toBeTruthy();

    // 绝不出现“无风险硬套利”字样，使用客观“开仓收款”Tag，entry_credit 时基准 ROI 为 —
    const arbPane = screen.getByRole("generic", { name: "套利扫描工作区" });
    expect(arbPane.textContent).not.toContain("无风险硬套利");

    const calList = within(screen.getByRole("region", { name: "日历倒挂套利列表" }));
    expect(calList.getByText("开仓收款")).toBeTruthy();
    expect(calList.getByText("-31.2 USD")).toBeTruthy();
    expect(calList.getByText("+520 USD")).toBeTruthy();
    expect(calList.getByText("IV -5pp +185 USD")).toBeTruthy();
    expect(calList.getByText("IV -10pp -140 USD")).toBeTruthy();
    expect(calList.getByText("[55,400, 65,100] USD")).toBeTruthy();
    expect(calList.getByText(/有界盈利区间/)).toBeTruthy();
    expect(calList.getByText("卖近月取买一 IV 72% / 买远月取卖一 IV 65.5%")).toBeTruthy();
    expect(calList.getByText("Θ +18.5 / ν +32.4")).toBeTruthy();

    // 校验基准 ROI 单元格为 —
    const roiHeaderCells = calList.getAllByRole("columnheader").map((th) => th.textContent?.trim());
    const roiColIdx = roiHeaderCells.indexOf("基准 ROI");
    const firstRowCells = calList.getAllByRole("row")[1].querySelectorAll("td");
    expect(firstRowCells[roiColIdx]?.textContent?.trim()).toBe("—");

    // 点击近月/远月盘口直开 RadarDepthDrawer
    await user.click(calList.getByRole("button", { name: `查看近月盘口 ${nearCallSymbol}` }));
    await waitFor(() => expect(depthCalls).toHaveLength(1));
    expect(lastParams(depthCalls)).toMatchObject({ exchange: "binance", symbol: nearCallSymbol, order_side: "sell" });
    await user.click(screen.getByRole("button", { name: "Close" }));

    await user.click(calList.getByRole("button", { name: `查看远月盘口 ${farCallSymbol}` }));
    await waitFor(() => expect(depthCalls).toHaveLength(2));
    expect(lastParams(depthCalls)).toMatchObject({ exchange: "binance", symbol: farCallSymbol, order_side: "buy" });
  });

  it("套利扫描 3 子模式切换按查询键防竞态中止旧请求、旧响应不回写且切回已缓存模式清理 loading", async () => {
    const user = userEvent.setup();
    interface PendingFetch {
      url: URL;
      signal?: AbortSignal;
      resolve: (res: Response) => void;
    }
    const pendingParity: PendingFetch[] = [];
    const pendingCalendar: PendingFetch[] = [];
    let deferParity = false;
    let deferCalendar = false;

    vi.stubGlobal("fetch", vi.fn((input: string, init?: RequestInit) => {
      const url = new URL(input, "http://localhost");
      if (url.pathname === "/api/options/radar/regime") {
        regimeCalls.push(url);
        return Promise.resolve(Response.json(regimeResponse(url.searchParams)));
      }
      if (url.pathname === "/api/options/radar/sell-put") {
        sellPutCalls.push(url);
        return Promise.resolve(Response.json(sellPutResponse(url.searchParams)));
      }
      if (url.pathname === "/api/options/radar/arb/cross-exchange") {
        crossArbCalls.push(url);
        return Promise.resolve(Response.json(crossArbResponse(url.searchParams)));
      }
      if (url.pathname === "/api/options/radar/arb/parity-perp") {
        parityArbCalls.push(url);
        if (deferParity) {
          return new Promise<Response>((resolve) => {
            pendingParity.push({ url, signal: init?.signal ?? undefined, resolve });
          });
        }
        return Promise.resolve(Response.json(parityArbResponse(url.searchParams)));
      }
      if (url.pathname === "/api/options/radar/arb/calendar") {
        calendarArbCalls.push(url);
        if (deferCalendar) {
          return new Promise<Response>((resolve) => {
            pendingCalendar.push({ url, signal: init?.signal ?? undefined, resolve });
          });
        }
        return Promise.resolve(Response.json(calendarArbResponse(url.searchParams)));
      }
      throw new Error(`意外请求 ${url.pathname}`);
    }));

    // 直接校验 3 套利端点客户端路径与零值参数序列化
    await scanOptionsRadarCrossArb({ underlying: "BTC", min_dte_days: 0, max_spread_pct: 0, min_net_edge_usd: 0, only_major_expiries: false });
    await scanOptionsRadarParityArb({ exchange: "binance", underlying: "BTC", min_dte_days: 0, perp_fee_rate: 0, fee_rate: 0, fee_cap_ratio: 0 });
    await scanOptionsRadarCalendarArb({ exchange: "okx", underlying: "ETH", near_min_dte_days: 0, min_iv_spread_pts: 0, fee_rate: 0, fee_cap_ratio: 0 });
    expect(lastParams(crossArbCalls)).toMatchObject({ min_dte_days: "0", max_spread_pct: "0", min_net_edge_usd: "0", only_major_expiries: "false" });
    expect(lastParams(parityArbCalls)).toMatchObject({ min_dte_days: "0", perp_fee_rate: "0", fee_rate: "0", fee_cap_ratio: "0" });
    expect(lastParams(calendarArbCalls)).toMatchObject({ near_min_dte_days: "0", min_iv_spread_pts: "0", fee_rate: "0", fee_cap_ratio: "0" });

    render(<OptionsPutPage />);
    await screen.findByText("60,000 USDT");

    await user.click(screen.getByRole("tab", { name: "套利扫描" }));
    expect(await screen.findByRole("region", { name: "跨所套利汇总" })).toBeTruthy();

    // 跨所 -> 平价(在途) -> 日历(在途)：平价旧请求应立即 abort，晚到不回写
    deferParity = true;
    deferCalendar = true;
    await user.click(screen.getByRole("radio", { name: "平价合成永续" }));
    await waitFor(() => expect(pendingParity).toHaveLength(1));
    expect(screen.queryByRole("region", { name: "跨所套利汇总" })).toBeNull();

    await user.click(screen.getByRole("radio", { name: "日历倒挂" }));
    await waitFor(() => expect(pendingCalendar).toHaveLength(1));
    expect(pendingParity[0].signal?.aborted).toBe(true);

    // 即使旧平价响应后到达，绝不污染日历视图
    await act(async () => {
      pendingParity[0].resolve(Response.json(parityArbResponse(pendingParity[0].url.searchParams)));
    });
    expect(screen.queryByRole("region", { name: "永续参考行情" })).toBeNull();

    // 日历响应到达后正常展示
    await act(async () => {
      pendingCalendar[0].resolve(Response.json(calendarArbResponse(pendingCalendar[0].url.searchParams)));
    });
    expect(await screen.findByRole("region", { name: "日历倒挂汇总" })).toBeTruthy();

    // 日历(已缓存) -> 平价(在途) -> 日历(切回缓存)：中止平价在途请求并清理 loading
    await user.click(screen.getByRole("radio", { name: "平价合成永续" }));
    await waitFor(() => expect(pendingParity).toHaveLength(2));
    await user.click(screen.getByRole("radio", { name: "日历倒挂" }));
    expect(pendingParity[1].signal?.aborted).toBe(true);
    expect(screen.getByRole("region", { name: "日历倒挂汇总" })).toBeTruthy();
    expect(screen.queryByText("正在扫描套利机会…")).toBeNull();

    // 在途切走一级 Tab：立即中止在途套利请求
    await user.click(screen.getByRole("radio", { name: "平价合成永续" }));
    await waitFor(() => expect(pendingParity).toHaveLength(3));
    await user.click(screen.getByRole("tab", { name: "卖 Put 抄底" }));
    expect(pendingParity[2].signal?.aborted).toBe(true);
  }, 15_000);

  it("离开套利 Tab 超 30 秒切回主动刷新并在过期/刷新失败时撤下可执行；行门禁与日历不可执行警示统一生效", async () => {
    const user = userEvent.setup();
    let nowMs = Date.UTC(2026, 11, 7, 1, 0, 0);
    const nowSpy = vi.spyOn(Date, "now").mockImplementation(() => nowMs);
    let failCross = false;
    let forceStaleRowExecTrue = false;
    let calendarStale = false;

    window.localStorage.setItem(storageKey, JSON.stringify({ autoRefresh: false }));

    vi.stubGlobal("fetch", vi.fn(async (input: string) => {
      const url = new URL(input, "http://localhost");
      if (url.pathname === "/api/options/radar/regime") {
        regimeCalls.push(url);
        return Response.json(regimeResponse(url.searchParams));
      }
      if (url.pathname === "/api/options/radar/sell-put") {
        sellPutCalls.push(url);
        return Response.json(sellPutResponse(url.searchParams));
      }
      if (url.pathname === "/api/options/radar/arb/cross-exchange") {
        crossArbCalls.push(url);
        if (failCross) return Response.json({ detail: "上游超时" }, { status: 503 });
        const payload = crossArbResponse(url.searchParams, { asOfMs: nowMs });
        if (forceStaleRowExecTrue) {
          payload.summary.freshness_ok = false;
          payload.summary.freshness_reason = "双所快照时差超限";
          payload.opportunities[0].executable_flag = true;
        }
        return Response.json(payload);
      }
      if (url.pathname === "/api/options/radar/arb/parity-perp") {
        parityArbCalls.push(url);
        const payload = parityArbResponse(url.searchParams, { asOfMs: nowMs });
        payload.stale = true;
        payload.opportunities[0].executable_flag = true;
        return Response.json(payload);
      }
      if (url.pathname === "/api/options/radar/arb/calendar") {
        calendarArbCalls.push(url);
        const payload = calendarArbResponse(url.searchParams, { asOfMs: nowMs });
        if (calendarStale) {
          payload.summary.freshness_ok = false;
          payload.summary.freshness_reason = "期权链快照已滞后 40 秒";
        }
        return Response.json(payload);
      }
      throw new Error(`意外请求 ${url.pathname}`);
    }));

    try {
      render(<OptionsPutPage />);
      await screen.findByText("60,000 USDT");

      await user.click(screen.getByRole("tab", { name: "套利扫描" }));
      const crossTable = within(await screen.findByRole("region", { name: "跨所同合约套利列表" }));
      expect(crossTable.getByText("可执行")).toBeTruthy();
      expect(crossArbCalls).toHaveLength(1);

      // 离开第 5 Tab，时钟推进 35 秒且后台刷新失败：切回必须主动发 force=false 刷新，并撤下可执行显示过期提示
      await user.click(screen.getByRole("tab", { name: "卖 Put 抄底" }));
      nowMs += 35_000;
      failCross = true;
      await user.click(screen.getByRole("tab", { name: "套利扫描" }));

      await waitFor(() => expect(crossArbCalls).toHaveLength(2));
      expect(lastParams(crossArbCalls)).not.toHaveProperty("force");
      expect(await screen.findByText("快照已过期，仅观察不可执行")).toBeTruthy();
      expect(crossTable.queryByText("可执行")).toBeNull();
      expect(crossTable.getByText("仅观察（行情陈旧或超差）")).toBeTruthy();

      // 后端 summary.freshness_ok=false 但 row.executable_flag=true：统一门禁必须强制不可执行
      failCross = false;
      forceStaleRowExecTrue = true;
      await user.click(screen.getByRole("button", { name: "立即刷新" }));
      expect(await screen.findByText(/双所行情新鲜度门禁未通过 · 当前结果仅观察禁止执行/)).toBeTruthy();
      expect(crossTable.queryByText("可执行")).toBeNull();
      expect(crossTable.getByText("仅观察（行情陈旧或超差）")).toBeTruthy();

      // 平价模式 data.stale=true 且 row.executable_flag=true：行级同样强制不可执行
      await user.click(screen.getByRole("radio", { name: "平价合成永续" }));
      const parityList = within(await screen.findByRole("region", { name: "平价合成永续套利列表" }));
      expect(parityList.queryByText("可执行")).toBeNull();
      expect(parityList.getByText("仅观察（行情陈旧或超差）")).toBeTruthy();

      // 日历模式新鲜度未通过：警示必须明确写出“仅观察，不可执行”
      calendarStale = true;
      await user.click(screen.getByRole("radio", { name: "日历倒挂" }));
      expect(await screen.findByText(/期权链快照新鲜度未通过 · 仅观察，不可执行/)).toBeTruthy();
    } finally {
      nowSpy.mockRestore();
    }
  });

  it("顶部行情卡片严格同源展示，跨所不混拼 regime 与套利状态，切子模式隔离槽位并显式标注回退来源", async () => {
    const user = userEvent.setup();
    const regimeTime = Date.UTC(2026, 11, 7, 2, 0, 0);
    const crossTime = Date.UTC(2026, 11, 7, 2, 5, 0);
    const parityTime = Date.UTC(2026, 11, 7, 2, 6, 0);
    const nowSpy = vi.spyOn(Date, "now").mockImplementation(() => parityTime);
    let resolveCalendar: ((res: Response) => void) | null = null;

    vi.stubGlobal("fetch", vi.fn((input: string) => {
      const url = new URL(input, "http://localhost");
      if (url.pathname === "/api/options/radar/regime") {
        regimeCalls.push(url);
        const payload = regimeResponse(url.searchParams);
        payload.as_of_ms = regimeTime;
        payload.spot_price = 60_000;
        payload.stale = false;
        return Promise.resolve(Response.json(payload));
      }
      if (url.pathname === "/api/options/radar/sell-put") {
        sellPutCalls.push(url);
        return Promise.resolve(Response.json(sellPutResponse(url.searchParams)));
      }
      if (url.pathname === "/api/options/radar/arb/cross-exchange") {
        crossArbCalls.push(url);
        const payload = crossArbResponse(url.searchParams, { staleFreshness: true, asOfMs: crossTime });
        return Promise.resolve(Response.json(payload));
      }
      if (url.pathname === "/api/options/radar/arb/parity-perp") {
        parityArbCalls.push(url);
        const payload = parityArbResponse(url.searchParams, { asOfMs: parityTime });
        payload.index_price = 61_500;
        payload.stale = true;
        return Promise.resolve(Response.json(payload));
      }
      if (url.pathname === "/api/options/radar/arb/calendar") {
        calendarArbCalls.push(url);
        return new Promise<Response>((resolve) => {
          resolveCalendar = resolve;
        });
      }
      throw new Error(`意外请求 ${url.pathname}`);
    }));

    try {
      render(<OptionsPutPage />);
      await screen.findByText("60,000 USDT");

      // 跨所套利：regime(60,000, stale=false) 与 crossArb(stale=true) 来源、时间、状态分离展示
      await user.click(screen.getByRole("tab", { name: "套利扫描" }));
      expect(await screen.findByText("来源：市场体制参考")).toBeTruthy();
      expect(screen.getByText(/体制参考更新 .*（北京时间）/)).toBeTruthy();
      expect(screen.queryByText("体制参考陈旧")).toBeNull();
      expect(screen.getByText(/跨所套利扫描更新 .*（北京时间）/)).toBeTruthy();
      expect(screen.getByText("扫描行情陈旧")).toBeTruthy();

      // 切平价：顶部展示平价自身指数价 61,500 USDT 与陈旧标记
      await user.click(screen.getByRole("radio", { name: "平价合成永续" }));
      expect(await screen.findByText("61,500 USDT")).toBeTruthy();
      expect(screen.getByText("行情陈旧")).toBeTruthy();

      // 同所同币种切到日历（在途未返回）：绝不沿用平价 61,500 USDT 与平价行情陈旧，而是回退 regime 并显式标注回退来源
      await user.click(screen.getByRole("radio", { name: "日历倒挂" }));
      await waitFor(() => expect(resolveCalendar).not.toBeNull());
      expect(screen.queryByText("61,500 USDT")).toBeNull();
      expect(screen.getByText("60,000 USDT")).toBeTruthy();
      expect(screen.getByText("回退：市场体制参考（非单所指数）")).toBeTruthy();
      expect(screen.queryByText("行情陈旧")).toBeNull();

      // 日历返回后，顶部切换为日历自身指数价并撤下回退标注
      await act(async () => {
        const calPayload = calendarArbResponse(new URLSearchParams("exchange=binance&underlying=BTC"), { asOfMs: parityTime });
        calPayload.index_price = 61_800;
        resolveCalendar!(Response.json(calPayload));
      });
      expect(await screen.findByText("61,800 USDT")).toBeTruthy();
      expect(screen.queryByText("回退：市场体制参考（非单所指数）")).toBeNull();
    } finally {
      nowSpy.mockRestore();
    }
  });

  it("日历基准 ROI 双重防线、全部 breakeven_status 中文映射与无歧义 IV 文案完整生效", async () => {
    const user = userEvent.setup();
    vi.stubGlobal("fetch", vi.fn(async (input: string) => {
      const url = new URL(input, "http://localhost");
      if (url.pathname === "/api/options/radar/regime") {
        regimeCalls.push(url);
        return Response.json(regimeResponse(url.searchParams));
      }
      if (url.pathname === "/api/options/radar/sell-put") {
        sellPutCalls.push(url);
        return Response.json(sellPutResponse(url.searchParams));
      }
      if (url.pathname === "/api/options/radar/arb/cross-exchange") {
        crossArbCalls.push(url);
        return Response.json(crossArbResponse(url.searchParams));
      }
      if (url.pathname === "/api/options/radar/arb/calendar") {
        calendarArbCalls.push(url);
        const payload = calendarArbResponse(url.searchParams);
        const baseRow = payload.opportunities[0];
        payload.opportunities = [
          {
            ...baseRow,
            near_symbol: "BTC-261218-60000-C",
            far_symbol: "BTC-270129-60000-C",
            entry_credit: false,
            net_debit_per_contract_usd: 100,
            base_roi_pct: 0,
            breakeven_status: "breakeven_at_strike"
          },
          {
            ...baseRow,
            near_symbol: "BTC-261218-61000-C",
            far_symbol: "BTC-270129-61000-C",
            entry_credit: false,
            net_debit_per_contract_usd: 0,
            base_roi_pct: 42.5,
            breakeven_status: "eval_error"
          },
          {
            ...baseRow,
            near_symbol: "BTC-261218-62000-C",
            far_symbol: "BTC-270129-62000-C",
            entry_credit: false,
            net_debit_per_contract_usd: -5,
            base_roi_pct: 18.2,
            breakeven_status: "open_left"
          },
          {
            ...baseRow,
            near_symbol: "BTC-261218-63000-C",
            far_symbol: "BTC-270129-63000-C",
            entry_credit: false,
            net_debit_per_contract_usd: 50,
            base_roi_pct: 12.5,
            breakeven_status: "open_right"
          },
          {
            ...baseRow,
            near_symbol: "BTC-261218-64000-C",
            far_symbol: "BTC-270129-64000-C",
            entry_credit: true,
            net_debit_per_contract_usd: -10,
            base_roi_pct: null,
            breakeven_status: "unbounded_in_range"
          },
          {
            ...baseRow,
            near_symbol: "BTC-261218-65000-C",
            far_symbol: "BTC-270129-65000-C",
            entry_credit: false,
            net_debit_per_contract_usd: 80,
            base_roi_pct: -5,
            breakeven_status: "no_profit_at_strike"
          },
          {
            ...baseRow,
            near_symbol: "BTC-261218-66000-C",
            far_symbol: "BTC-270129-66000-C",
            entry_credit: false,
            net_debit_per_contract_usd: 80,
            base_roi_pct: null,
            breakeven_status: "iv_missing"
          }
        ];
        return Response.json(payload);
      }
      throw new Error(`意外请求 ${url.pathname}`);
    }));

    render(<OptionsPutPage />);
    await screen.findByText("60,000 USDT");

    await user.click(screen.getByRole("tab", { name: "套利扫描" }));
    await screen.findByRole("region", { name: "跨所套利汇总" });
    await user.click(screen.getByRole("radio", { name: "日历倒挂" }));

    const calList = within(await screen.findByRole("region", { name: "日历倒挂套利列表" }));
    const headers = calList.getAllByRole("columnheader").map((th) => th.textContent?.trim());
    const roiIdx = headers.indexOf("基准 ROI");
    const rows = calList.getAllByRole("row").slice(1);

    // 正净支出下真实 0% 显示 0.00%；零净支出/负净支出即使 entry_credit=false 且 base_roi_pct 非空也严显 —
    expect(rows[0].querySelectorAll("td")[roiIdx]?.textContent?.trim()).toBe("0.00%");
    expect(rows[1].querySelectorAll("td")[roiIdx]?.textContent?.trim()).toBe("—");
    expect(rows[2].querySelectorAll("td")[roiIdx]?.textContent?.trim()).toBe("—");
    expect(rows[3].querySelectorAll("td")[roiIdx]?.textContent?.trim()).toBe("+12.50%");

    // 全部 breakeven_status 中文映射校验（无英文裸露，且使用严谨搜索范围措辞）
    expect(calList.getByText(/行权价处盈亏平衡/)).toBeTruthy();
    expect(calList.getByText(/盈亏平衡计算失败/)).toBeTruthy();
    expect(calList.getByText(/搜索范围内未找到左侧盈亏平衡点/)).toBeTruthy();
    expect(calList.getByText(/搜索范围内未找到右侧盈亏平衡点/)).toBeTruthy();
    expect(calList.getByText(/搜索范围内未找到盈亏平衡点/)).toBeTruthy();
    expect(calList.getByText(/行权价处无盈利/)).toBeTruthy();
    expect(calList.getByText(/远月 IV 缺失/)).toBeTruthy();
    expect(calList.queryByText(/breakeven_at_strike|eval_error|iv_missing/)).toBeNull();
    expect(calList.getAllByText(/卖近月取买一 IV .* \/ 买远月取卖一 IV/).length).toBeGreaterThan(0);
  });

  it("响应身份错配拒绝写入报错、平价 q 精度与缺 tick/缺永续兜底、平价与日历费率重置互不干扰", async () => {
    const user = userEvent.setup();
    let mismatchCrossUnderlying = true;
    let mismatchParityExchange = false;

    vi.stubGlobal("fetch", vi.fn(async (input: string) => {
      const url = new URL(input, "http://localhost");
      if (url.pathname === "/api/options/radar/regime") {
        regimeCalls.push(url);
        return Response.json(regimeResponse(url.searchParams));
      }
      if (url.pathname === "/api/options/radar/sell-put") {
        sellPutCalls.push(url);
        return Response.json(sellPutResponse(url.searchParams));
      }
      if (url.pathname === "/api/options/radar/arb/cross-exchange") {
        crossArbCalls.push(url);
        const payload = crossArbResponse(url.searchParams);
        if (mismatchCrossUnderlying) payload.underlying = "ETH";
        return Response.json(payload);
      }
      if (url.pathname === "/api/options/radar/arb/parity-perp") {
        parityArbCalls.push(url);
        const payload = parityArbResponse(url.searchParams);
        if (mismatchParityExchange) {
          payload.exchange = "okx";
          return Response.json(payload);
        }
        payload.perp = {
          ...payload.perp!,
          symbol: "",
          funding_interval_hours: 4,
          funding_interval_assumed: true
        };
        payload.opportunities[0] = {
          ...payload.opportunities[0],
          settlement_type: "inverse",
          hedge_perp_qty_per_coin: 1.00015,
          tick_sensitivity_usd: null
        };
        return Response.json(payload);
      }
      if (url.pathname === "/api/options/radar/arb/calendar") {
        calendarArbCalls.push(url);
        return Response.json(calendarArbResponse(url.searchParams));
      }
      throw new Error(`意外请求 ${url.pathname}`);
    }));

    render(<OptionsPutPage />);
    await screen.findByText("60,000 USDT");

    // 1. 跨所响应标的不匹配：拒绝写入并显示错误提示
    await user.click(screen.getByRole("tab", { name: "套利扫描" }));
    expect(await screen.findByText(/套利响应标的不匹配/)).toBeTruthy();
    expect(screen.queryByRole("region", { name: "跨所套利汇总" })).toBeNull();
    mismatchCrossUnderlying = false;

    // 2. 平价响应交易所不匹配：同样拒绝写入并显示错误提示
    mismatchParityExchange = true;
    await user.click(screen.getByRole("radio", { name: "平价合成永续" }));
    expect(await screen.findByText(/套利响应身份不匹配/)).toBeTruthy();
    expect(screen.queryByRole("region", { name: "平价套利汇总" })).toBeNull();

    // 3. 恢复身份匹配后，校验 q 精度（1.00015 不四舍五入成 1.0000）、缺 tick 显 —、推定 4h 与缺永续 symbol 显 —
    mismatchParityExchange = false;
    await user.click(screen.getByRole("button", { name: "立即刷新" }));
    const perpBar = within(await screen.findByRole("region", { name: "永续参考行情" }));
    expect(perpBar.getByText("周期 推定 4h")).toBeTruthy();
    expect(perpBar.getByText("推定 4h（未获取官方周期）")).toBeTruthy();

    const parityList = within(screen.getByRole("region", { name: "平价合成永续套利列表" }));
    expect(parityList.getByText("1.00015 币永续 / 1 币期权")).toBeTruthy();
    expect(parityList.getByText("反向缩放 q≠1")).toBeTruthy();
    expect(parityList.getByText("1-tick 敏感度 —")).toBeTruthy();

    await user.click(parityList.getByRole("button", { name: /展开三腿明细/ }));
    const legsPanel = within(await screen.findByRole("generic", { name: `三腿明细 ${nearCallSymbol}` }));
    expect(legsPanel.queryByText("BTC-USDT")).toBeNull();
    const perpSymbolLabel = legsPanel.getByText("永续合约");
    expect(perpSymbolLabel.nextElementSibling?.textContent?.trim()).toBe("—");

    // 4. 平价与日历费率手改和恢复默认互相隔离
    await user.click(screen.getByRole("button", { name: /平价高级筛选/ }));
    fireEvent.change(screen.getByRole("spinbutton", { name: "期权交易费率（%）" }), { target: { value: "0.05" } });
    await user.click(screen.getByRole("button", { name: "应用筛选" }));
    await waitFor(() => expect(lastParams(parityArbCalls).fee_rate).toBe("0.0005"));

    // 切到日历：日历保持 Binance 默认 0.024%（0.00024），不受平价手改影响
    await user.click(screen.getByRole("radio", { name: "日历倒挂" }));
    await waitFor(() => expect(calendarArbCalls).toHaveLength(1));
    expect(lastParams(calendarArbCalls).fee_rate).toBe("0.00024");

    // 日历手改费率后点击“恢复默认”，仅重置日历本身，再切回平价仍保留 0.05%（0.0005）
    await user.click(screen.getByRole("button", { name: /日历高级筛选/ }));
    fireEvent.change(screen.getByRole("spinbutton", { name: "期权交易费率（%）" }), { target: { value: "0.08" } });
    await user.click(screen.getByRole("button", { name: "应用筛选" }));
    await waitFor(() => expect(lastParams(calendarArbCalls).fee_rate).toBe("0.0008"));

    await user.click(screen.getByRole("button", { name: "恢复默认" }));
    await waitFor(() => expect(lastParams(calendarArbCalls).fee_rate).toBe("0.00024"));

    const parityCallsBeforeBack = parityArbCalls.length;
    await user.click(screen.getByRole("radio", { name: "平价合成永续" }));
    await waitFor(() => expect(parityArbCalls).toHaveLength(parityCallsBeforeBack + 1));
    expect(lastParams(parityArbCalls).fee_rate).toBe("0.0005");
  }, 15_000);

  it("同键在途强刷复用请求不中止重发，且顶部刷新按钮在套利加载期间展示 loading 并防重点击", async () => {
    const user = userEvent.setup();
    interface PendingFetch {
      signal?: AbortSignal;
      resolve: (res: Response) => void;
    }
    const pendingCross: PendingFetch[] = [];
    let deferCross = false;

    vi.stubGlobal("fetch", vi.fn((input: string, init?: RequestInit) => {
      const url = new URL(input, "http://localhost");
      if (url.pathname === "/api/options/radar/regime") {
        regimeCalls.push(url);
        return Promise.resolve(Response.json(regimeResponse(url.searchParams)));
      }
      if (url.pathname === "/api/options/radar/sell-put") {
        sellPutCalls.push(url);
        return Promise.resolve(Response.json(sellPutResponse(url.searchParams)));
      }
      if (url.pathname === "/api/options/radar/arb/cross-exchange") {
        crossArbCalls.push(url);
        if (deferCross) {
          return new Promise<Response>((resolve) => {
            pendingCross.push({ signal: init?.signal ?? undefined, resolve });
          });
        }
        return Promise.resolve(Response.json(crossArbResponse(url.searchParams)));
      }
      throw new Error(`意外请求 ${url.pathname}`);
    }));

    // 1. 页面级：刷新中按钮 disabled 且不重复发请求
    const { unmount } = render(<OptionsPutPage />);
    await screen.findByText("60,000 USDT");
    await user.click(screen.getByRole("tab", { name: "套利扫描" }));
    await screen.findByRole("region", { name: "跨所套利汇总" });
    expect(crossArbCalls).toHaveLength(1);

    deferCross = true;
    const refreshBtn = screen.getByRole("button", { name: "立即刷新" }) as HTMLButtonElement;
    await user.click(refreshBtn);
    await waitFor(() => expect(pendingCross).toHaveLength(1));
    expect(refreshBtn.disabled).toBe(true);
    fireEvent.click(refreshBtn);
    expect(crossArbCalls).toHaveLength(2);
    expect(pendingCross[0].signal?.aborted).toBe(false);

    await act(async () => {
      pendingCross[0].resolve(Response.json(crossArbResponse(new URLSearchParams("underlying=BTC"))));
    });
    await waitFor(() => expect(refreshBtn.disabled).toBe(false));
    unmount();

    // 2. 组件级：连续递增 forceRefreshNonce 触发同键在途强刷，复用在途请求而不 abort 重发
    crossArbCalls = [];
    pendingCross.length = 0;
    const { rerender } = render(
      <ArbitrageTab
        exchange="binance"
        underlying="BTC"
        active
        mode="cross_exchange"
        onModeChange={vi.fn()}
        forceRefreshNonce={0}
        autoRefreshNonce={0}
        onOpenDepth={vi.fn()}
      />
    );
    await waitFor(() => expect(pendingCross).toHaveLength(1));
    rerender(
      <ArbitrageTab
        exchange="binance"
        underlying="BTC"
        active
        mode="cross_exchange"
        onModeChange={vi.fn()}
        forceRefreshNonce={1}
        autoRefreshNonce={0}
        onOpenDepth={vi.fn()}
      />
    );
    rerender(
      <ArbitrageTab
        exchange="binance"
        underlying="BTC"
        active
        mode="cross_exchange"
        onModeChange={vi.fn()}
        forceRefreshNonce={2}
        autoRefreshNonce={0}
        onOpenDepth={vi.fn()}
      />
    );
    expect(crossArbCalls).toHaveLength(1);
    expect(pendingCross[0].signal?.aborted).toBe(false);
  });
});

function makeMonitorSettings(overrides: Partial<OptionsMonitorSettings> = {}): OptionsMonitorSettings {
  return {
    enabled: true,
    poll_interval_seconds: 60,
    default_cooldown_minutes: 60,
    quiet_hours_enabled: false,
    quiet_start_hour_utc8: 0,
    quiet_end_hour_utc8: 8,
    quiet_allow_critical: true,
    max_notifications_per_cycle: 5,
    retention_days: 30,
    record_mobile: true,
    ...overrides
  };
}

function makeMonitorStatus(overrides: Partial<OptionsMonitorStatusResponse> = {}): OptionsMonitorStatusResponse {
  return {
    env_monitor_enabled: true,
    env_notify_enabled: false,
    feishu_live_send_enabled: false,
    feishu_webhook_configured: false,
    effective_mode: "shadow",
    running: true,
    in_quiet_hours: false,
    settings: makeMonitorSettings(),
    rules_total: 1,
    rules_enabled: 1,
    positions_open: 2,
    positions_total: 2,
    delivery_unknown_count: 2,
    last_sent_at_ms: asOf - 600_000,
    last_cycle_started_at_ms: asOf - 60_000,
    last_cycle_finished_at_ms: asOf - 55_000,
    last_cycle_ok: true,
    last_cycle_error: null,
    test_notify_cooldown_remaining_seconds: 0,
    ...overrides
  };
}

function makeSampleRule(overrides: Partial<OptionsAlertRuleRecord> = {}): OptionsAlertRuleRecord {
  return {
    id: "rule-sell-put-1",
    name: "BTC 卖 Put 高年化提醒",
    rule_type: "sell_put",
    enabled: true,
    exchange: "binance",
    underlying: "BTC",
    params: {
      target_buy_price: "52000",
      min_net_apr_pct: "18",
      min_dte_days: 5,
      max_dte_days: 30,
      min_abs_delta: 0.15,
      max_abs_delta: 0.35,
      max_spread_pct: "6",
      otm_only: true,
      capital_usdt: "50000"
    },
    cooldown_minutes: 60,
    confirm_hits: 2,
    revision: 3,
    created_at_ms: asOf - 86_400_000,
    updated_at_ms: asOf - 3_600_000,
    ...overrides
  };
}

function makeSamplePositions(): OptionsPositionRecord[] {
  return [
    {
      id: "pos-okx-1",
      status: "open",
      exchange: "okx",
      underlying: "BTC",
      symbol: okxPutSymbol,
      side: "PUT",
      position_side: "short",
      strike: "50000",
      expiry_ms: expiryMs,
      unit: "0.01",
      settlement_type: "inverse",
      contract_verified: true,
      quantity_contracts: "100",
      entry_price_usd: "350",
      entry_native_price: "0.0058",
      entry_fee_amount: "0.0003",
      entry_fee_currency: "BTC",
      opened_at_ms: asOf - 86_400_000,
      notes: "OKX 币本位卖 Put",
      alerts_enabled: true,
      alerts_config_corrupted: false,
      cooldown_minutes: 120,
      remind_dte_hours: [24, 4],
      dte_notified_hours: [],
      take_profit_pct: "50",
      stop_loss_pct: "100",
      itm_alert_buffer_pct: "3",
      max_abs_delta_alert: 0.45,
      closed_at_ms: null,
      close_price: null,
      close_price_currency: null,
      close_fee_amount: null,
      close_fee_known: false,
      revision: 2,
      created_at_ms: asOf - 86_400_000,
      updated_at_ms: asOf - 1000,
      valuation: {
        quote_available: true,
        valuation_basis: "top_of_book_ask",
        pnl_basis_currency: "BTC",
        close_price_usd: "240",
        close_native_price: "0.004",
        index_price_usd: "60000",
        unrealized_pnl_usd: "108",
        unrealized_pnl_native: "0.0015",
        pnl_pct: 25.86,
        dte_hours: 288,
        distance_to_strike_pct: 16.67,
        itm_status: "otm",
        abs_delta: 0.22,
        quote_as_of_ms: asOf,
        stale: false,
        warnings: ["一档卖量 20 张小于持仓 100 张"]
      }
    },
    {
      id: "pos-okx-unverified",
      status: "open",
      exchange: "okx",
      underlying: "BTC",
      symbol: "BTC-USD-261218-65000-P",
      side: "PUT",
      position_side: "short",
      strike: "65000",
      expiry_ms: expiryMs,
      unit: "0.01",
      settlement_type: "inverse",
      contract_verified: false,
      quantity_contracts: "50",
      entry_price_usd: "600",
      entry_native_price: null,
      entry_fee_amount: "0",
      entry_fee_currency: "USDT",
      opened_at_ms: asOf - 86_400_000,
      notes: "历史手工补录",
      alerts_enabled: true,
      alerts_config_corrupted: false,
      cooldown_minutes: 120,
      remind_dte_hours: [24, 4],
      dte_notified_hours: [],
      take_profit_pct: null,
      stop_loss_pct: null,
      itm_alert_buffer_pct: null,
      max_abs_delta_alert: null,
      closed_at_ms: null,
      close_price: null,
      close_price_currency: null,
      close_fee_amount: null,
      close_fee_known: false,
      revision: 1,
      created_at_ms: asOf - 86_400_000,
      updated_at_ms: asOf - 1000,
      valuation: {
        quote_available: false,
        valuation_basis: "unavailable",
        pnl_basis_currency: "unknown",
        close_price_usd: null,
        close_native_price: null,
        index_price_usd: "60000",
        unrealized_pnl_usd: null,
        unrealized_pnl_native: null,
        pnl_pct: null,
        dte_hours: 12,
        distance_to_strike_pct: -8.33,
        itm_status: "itm",
        abs_delta: null,
        quote_as_of_ms: asOf,
        stale: false,
        warnings: ["缺少原币成本且合约未核验"]
      }
    }
  ];
}

function makeSampleEvents(): OptionsAlertEventRecord[] {
  return [
    {
      id: 101,
      event_key: "rule:rule-sell-put-1:2026-12-06",
      source_type: "rule",
      source_id: "rule-sell-put-1",
      trigger_kind: "sell_put_opportunity",
      severity: "warn",
      exchange: "binance",
      underlying: "BTC",
      symbol: putSymbol,
      title: "卖 Put 净年化达标提醒",
      message_text: "标的 BTC 合约 BTC-261218-50000-P 净年化 18.5%（已脱敏正文）",
      payload_json: "{}",
      delivery_status: "delivery_unknown",
      delivery_error: "feishu_timeout",
      created_at_ms: asOf - 120_000,
      delivered_at_ms: null
    }
  ];
}

describe("期权雷达第 6 Tab「监控与持仓」", () => {
  interface MonitorMockState {
    monitorCalls: { method: string; pathname: string; searchParams: URLSearchParams; body?: unknown; signal?: AbortSignal }[];
    status: OptionsMonitorStatusResponse;
    rules: OptionsAlertRuleRecord[];
    positions: OptionsPositionRecord[];
    events: OptionsAlertEventRecord[];
    ruleUpdateStatus?: number;
    positionUpdateStatus?: number;
    positionCloseStatus?: number;
    testNotifyStatus?: number;
    testNotifyDetail?: string;
    testNotifyRetryAfter?: string;
    deferStatus?: boolean;
    resolveStatus?: (res: Response) => void;
    deferPositions?: boolean;
    pendingPositions: { url: URL; signal?: AbortSignal; resolve: (res: Response) => void }[];
  }

  function installMonitorMock(overrides: Partial<MonitorMockState> = {}): MonitorMockState {
    const state: MonitorMockState = {
      monitorCalls: [],
      status: makeMonitorStatus(),
      rules: [makeSampleRule()],
      positions: makeSamplePositions(),
      events: makeSampleEvents(),
      pendingPositions: [],
      ...overrides
    };

    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = new URL(String(input), "http://localhost");
      const method = (init?.method ?? "GET").toUpperCase();
      if (url.pathname === "/api/options/radar/regime") {
        regimeCalls.push(url);
        return Response.json(regimeResponse(url.searchParams));
      }
      if (url.pathname === "/api/options/radar/sell-put") {
        sellPutCalls.push(url);
        return Response.json(sellPutResponse(url.searchParams));
      }
      if (url.pathname === "/api/options/radar/buy") {
        buyCalls.push(url);
        return Response.json(buyResponse(url.searchParams));
      }
      if (url.pathname === "/api/options/radar/depth") {
        depthCalls.push(url);
        return Response.json(depthResponse(url.searchParams));
      }
      if (url.pathname.startsWith("/api/options/radar/monitor/")) {
        const body = init?.body ? JSON.parse(String(init.body)) : undefined;
        state.monitorCalls.push({
          method,
          pathname: url.pathname,
          searchParams: url.searchParams,
          body,
          signal: init?.signal ?? undefined
        });
        const sub = url.pathname.replace("/api/options/radar/monitor", "");
        if (sub === "/status" && method === "GET") {
          if (state.deferStatus) {
            return new Promise<Response>((resolve) => {
              state.resolveStatus = resolve;
            });
          }
          return Response.json(state.status);
        }
        if (sub === "/settings" && method === "PUT") {
          state.status = {
            ...state.status,
            settings: body as OptionsMonitorSettings
          };
          return Response.json(state.status.settings);
        }
        if (sub === "/settings" && method === "PATCH") {
          state.status = {
            ...state.status,
            settings: {
              ...state.status.settings,
              ...(body as Partial<OptionsMonitorSettings>)
            }
          };
          return Response.json(state.status.settings);
        }
        if (sub === "/rules" && method === "GET") {
          return Response.json(state.rules);
        }
        if (sub === "/rules" && method === "POST") {
          const created: OptionsAlertRuleRecord = {
            id: `rule-created-${state.rules.length + 1}`,
            ...(body as Omit<OptionsAlertRuleRecord, "id" | "revision" | "created_at_ms" | "updated_at_ms">),
            revision: 1,
            created_at_ms: asOf,
            updated_at_ms: asOf
          };
          state.rules = [...state.rules, created];
          state.status = { ...state.status, rules_total: state.rules.length, rules_enabled: state.rules.filter((r) => r.enabled).length };
          return Response.json(created);
        }
        if (sub.startsWith("/rules/") && method === "PUT") {
          if (state.ruleUpdateStatus === 409) {
            return Response.json({ detail: "规则版本已过期" }, { status: 409 });
          }
          const id = decodeURIComponent(sub.slice("/rules/".length));
          const existing = state.rules.find((r) => r.id === id) ?? state.rules[0];
          const updated: OptionsAlertRuleRecord = {
            ...existing,
            ...(body as Partial<OptionsAlertRuleRecord>),
            revision: existing.revision + 1,
            updated_at_ms: asOf
          };
          state.rules = state.rules.map((r) => (r.id === id ? updated : r));
          return Response.json(updated);
        }
        if (sub.startsWith("/rules/") && method === "DELETE") {
          const id = decodeURIComponent(sub.slice("/rules/".length));
          state.rules = state.rules.filter((r) => r.id !== id);
          return Response.json({ deleted: true, id });
        }
        if (sub === "/positions" && method === "GET") {
          if (state.deferPositions) {
            return new Promise<Response>((resolve) => {
              state.pendingPositions.push({ url, signal: init?.signal ?? undefined, resolve });
            });
          }
          const statusFilter = url.searchParams.get("status");
          const filtered = statusFilter ? state.positions.filter((p) => p.status === statusFilter) : state.positions;
          return Response.json(filtered);
        }
        if (sub === "/positions" && method === "POST") {
          const payload = body as Record<string, unknown>;
          const created: OptionsPositionRecord = {
            id: `pos-created-${state.positions.length + 1}`,
            status: "open",
            exchange: payload.exchange as "binance" | "okx",
            underlying: payload.underlying as "BTC" | "ETH",
            symbol: String(payload.symbol),
            side: payload.side as "PUT" | "CALL",
            position_side: payload.position_side as "short" | "long",
            strike: String(payload.strike),
            expiry_ms: Number(payload.expiry_ms),
            unit: String(payload.unit),
            settlement_type: payload.settlement_type as "linear" | "inverse",
            contract_verified: true,
            quantity_contracts: String(payload.quantity_contracts),
            entry_price_usd: String(payload.entry_price_usd),
            entry_native_price: payload.entry_native_price != null ? String(payload.entry_native_price) : null,
            entry_fee_amount: String(payload.entry_fee_amount ?? "0"),
            entry_fee_currency: (payload.entry_fee_currency as "USDT" | "BTC" | "ETH") ?? "USDT",
            opened_at_ms: asOf,
            notes: String(payload.notes ?? ""),
            alerts_enabled: payload.alerts_enabled !== false,
            alerts_config_corrupted: false,
            cooldown_minutes: Number(payload.cooldown_minutes ?? 120),
            remind_dte_hours: (payload.remind_dte_hours as number[]) ?? [24, 4],
            dte_notified_hours: [],
            take_profit_pct: payload.take_profit_pct != null ? String(payload.take_profit_pct) : null,
            stop_loss_pct: payload.stop_loss_pct != null ? String(payload.stop_loss_pct) : null,
            itm_alert_buffer_pct: payload.itm_alert_buffer_pct != null ? String(payload.itm_alert_buffer_pct) : null,
            max_abs_delta_alert: (payload.max_abs_delta_alert as number | null) ?? null,
            closed_at_ms: null,
            close_price: null,
            close_price_currency: null,
            close_fee_amount: null,
            close_fee_known: false,
            revision: 1,
            created_at_ms: asOf,
            updated_at_ms: asOf,
            valuation: null
          };
          state.positions = [created, ...state.positions];
          return Response.json(created);
        }
        if (sub.startsWith("/positions/") && !sub.endsWith("/close") && method === "PUT") {
          if (state.positionUpdateStatus === 409) {
            return Response.json({ detail: "持仓修订号冲突" }, { status: 409 });
          }
          const id = decodeURIComponent(sub.slice("/positions/".length));
          const existing = state.positions.find((p) => p.id === id) ?? state.positions[0];
          const patch = body as Record<string, unknown>;
          const updated: OptionsPositionRecord = {
            ...existing,
            quantity_contracts: patch.quantity_contracts != null ? String(patch.quantity_contracts) : existing.quantity_contracts,
            entry_price_usd: patch.entry_price_usd != null ? String(patch.entry_price_usd) : existing.entry_price_usd,
            entry_native_price: "entry_native_price" in patch
              ? (patch.entry_native_price != null ? String(patch.entry_native_price) : null)
              : existing.entry_native_price,
            entry_fee_amount: patch.entry_fee_amount != null ? String(patch.entry_fee_amount) : existing.entry_fee_amount,
            entry_fee_currency: (patch.entry_fee_currency as "USDT" | "BTC" | "ETH") ?? existing.entry_fee_currency,
            notes: patch.notes != null ? String(patch.notes) : existing.notes,
            alerts_enabled: typeof patch.alerts_enabled === "boolean" ? patch.alerts_enabled : existing.alerts_enabled,
            take_profit_pct: "take_profit_pct" in patch
              ? (patch.take_profit_pct != null ? String(patch.take_profit_pct) : null)
              : existing.take_profit_pct,
            stop_loss_pct: "stop_loss_pct" in patch
              ? (patch.stop_loss_pct != null ? String(patch.stop_loss_pct) : null)
              : existing.stop_loss_pct,
            revision: existing.revision + 1,
            updated_at_ms: asOf
          };
          state.positions = state.positions.map((p) => (p.id === id ? updated : p));
          return Response.json(updated);
        }
        if (sub.endsWith("/close") && method === "POST") {
          if (state.positionCloseStatus === 409) {
            return Response.json({ detail: "持仓修订号冲突" }, { status: 409 });
          }
          const id = decodeURIComponent(sub.slice("/positions/".length, -"/close".length));
          const existing = state.positions.find((p) => p.id === id) ?? state.positions[0];
          const closeBody = body as Record<string, unknown>;
          const closed: OptionsPositionRecord = {
            ...existing,
            status: "closed",
            close_price: String(closeBody.close_price),
            close_price_currency: closeBody.close_price_currency as "USDT" | "BTC" | "ETH",
            close_fee_known: Boolean(closeBody.close_fee_known),
            close_fee_amount: closeBody.close_fee_amount != null ? String(closeBody.close_fee_amount) : null,
            closed_at_ms: asOf,
            revision: existing.revision + 1
          };
          state.positions = state.positions.map((p) => (p.id === id ? closed : p));
          return Response.json(closed);
        }
        if (sub === "/events" && method === "GET") {
          return Response.json(state.events);
        }
        if (sub === "/test-notify" && method === "POST") {
          if (state.testNotifyStatus === 429) {
            const headers: HeadersInit = state.testNotifyRetryAfter
              ? { "Retry-After": state.testNotifyRetryAfter }
              : {};
            return Response.json(
              { detail: state.testNotifyDetail ?? "测试推送冷却中，请 45 秒后再试" },
              { status: 429, headers }
            );
          }
          return Response.json({
            ok: true,
            delivery_status: "sent",
            event_id: 202,
            message: "已向飞书发送测试推送",
            cooldown_remaining_seconds: 60
          });
        }
      }
      throw new Error(`意外请求 ${url.pathname}`);
    }));

    return state;
  }

  it("首屏未切第 6 Tab 零 /monitor/* 请求；默认进入规则子视图不请求持仓估值，切到持仓子视图才按需请求", async () => {
    const user = userEvent.setup();
    const state = installMonitorMock();

    render(<OptionsPutPage />);
    await screen.findByText("60,000 USDT");
    expect(state.monitorCalls).toHaveLength(0);

    await user.click(screen.getByRole("tab", { name: "监控与持仓" }));

    expect(await screen.findByText("纯影子观察（落库不发飞书）")).toBeTruthy();
    expect(await screen.findByText("存在 2 条投递结果未知记录，系统不盲重发")).toBeTruthy();
    expect(await screen.findByText("BTC 卖 Put 高年化提醒")).toBeTruthy();

    // 规则子视图仅请求 status 和 rules，绝不预加载 /positions?with_valuation=true，计数直接来自 /status
    expect(state.monitorCalls.some((c) => c.pathname === "/api/options/radar/monitor/status")).toBe(true);
    expect(state.monitorCalls.some((c) => c.pathname === "/api/options/radar/monitor/rules")).toBe(true);
    expect(state.monitorCalls.some((c) => c.pathname === "/api/options/radar/monitor/positions")).toBe(false);
    expect(screen.getByText("买卖持仓台账 (2)")).toBeTruthy();

    // 切换到持仓子视图后才按需请求 /positions?status=open&with_valuation=true
    await user.click(screen.getByText("买卖持仓台账 (2)"));
    await waitFor(() => {
      expect(
        state.monitorCalls.some(
          (c) =>
            c.pathname === "/api/options/radar/monitor/positions"
            && c.searchParams.get("status") === "open"
            && c.searchParams.get("with_valuation") === "true"
        )
      ).toBe(true);
    });

    // 点击未知投递告警横幅中的快捷跳转，切到事件视图并筛选 delivery_unknown
    await user.click(screen.getByRole("button", { name: "查看未知记录" }));
    expect(await screen.findByText("卖 Put 净年化达标提醒")).toBeTruthy();
    expect(screen.getByText("feishu_timeout")).toBeTruthy();
    expect(
      state.monitorCalls.some(
        (c) =>
          c.pathname === "/api/options/radar/monitor/events"
          && c.searchParams.get("delivery_status") === "delivery_unknown"
      )
    ).toBe(true);

    // 展开事件查看脱敏正文
    const expandBtn = document.querySelector(".ant-table-row-expand-icon") as HTMLElement | null;
    expect(expandBtn).toBeTruthy();
    await user.click(expandBtn!);
    expect(await screen.findByText(/已脱敏正文/)).toBeTruthy();
  });

  it("创建规则支持 6 类策略联动与双所锁定，编辑携带 expected_revision 并提示 409 冲突", async () => {
    const user = userEvent.setup();
    const state = installMonitorMock({ ruleUpdateStatus: 409 });

    render(<OptionsPutPage />);
    await screen.findByText("60,000 USDT");
    await user.click(screen.getByRole("tab", { name: "监控与持仓" }));
    await screen.findByText("BTC 卖 Put 高年化提醒");

    // 打开新建监控规则弹窗
    await user.click(screen.getByRole("button", { name: "新建监控规则" }));
    const createDialog = await screen.findByRole("dialog", { name: "新建监控规则" });

    // 切到 regime_shift：自动锁定双所 (both) 并渲染目标档位
    fireEvent.mouseDown(within(createDialog).getByLabelText("策略类型"));
    await user.click(await screen.findByText("市场体制 / IVR", { selector: ".ant-select-item-option-content" }));
    expect(within(createDialog).getByText("该策略类型固定覆盖双所（both）")).toBeTruthy();
    expect(within(createDialog).getByText("目标波动率档位")).toBeTruthy();

    // 切到 arb_cross：保持锁定双所 (both) 并渲染锁汇净边际
    fireEvent.mouseDown(within(createDialog).getByLabelText("策略类型"));
    await user.click(await screen.findByText("跨所套利", { selector: ".ant-select-item-option-content" }));
    expect(within(createDialog).getByText("最低锁汇净边际（USD）")).toBeTruthy();

    // 切到 arb_parity：恢复单所并渲染最低基差净年化
    fireEvent.mouseDown(within(createDialog).getByLabelText("策略类型"));
    await user.click(await screen.findByText("平价基差", { selector: ".ant-select-item-option-content" }));
    expect(within(createDialog).getByText("最低基差净年化（%，可空）")).toBeTruthy();

    // 切到 arb_calendar：恢复单所并渲染最小近远月间隔
    fireEvent.mouseDown(within(createDialog).getByLabelText("策略类型"));
    await user.click(await screen.findByText("日历倒挂", { selector: ".ant-select-item-option-content" }));
    expect(within(createDialog).getByText("最小近远月间隔（天）")).toBeTruthy();

    fireEvent.change(within(createDialog).getByLabelText("规则名称"), { target: { value: "BTC 日历倒挂机会" } });
    await user.click(within(createDialog).getByRole("button", { name: "创建规则" }));

    await waitFor(() => {
      const post = state.monitorCalls.find((c) => c.method === "POST" && c.pathname === "/api/options/radar/monitor/rules");
      expect(post).toBeTruthy();
      expect(post?.body).toMatchObject({
        name: "BTC 日历倒挂机会",
        rule_type: "arb_calendar",
        exchange: "binance",
        underlying: "BTC"
      });
    });

    // 编辑已有规则触发 409 冲突：等待刷新并同步最新修订号提示
    const editButtons = screen.getAllByRole("button", { name: /编\s*辑/ });
    await user.click(editButtons[0]);
    const editDialog = await screen.findByRole("dialog", { name: "编辑监控规则" });
    await user.click(within(editDialog).getByRole("button", { name: "保存规则" }));
    expect(await within(editDialog).findByText(/规则版本冲突（HTTP 409）/)).toBeTruthy();
    const put = state.monitorCalls.find((c) => c.method === "PUT" && c.pathname.startsWith("/api/options/radar/monitor/rules/"));
    expect(put?.body).toMatchObject({ expected_revision: 3 });
  }, 15_000);

  it("支持前 5 Tab 一键带入登记持仓（Binance 彻底省略 entry_native_price）、展示中性虚值与动态币种平仓", async () => {
    const user = userEvent.setup();
    const state = installMonitorMock();

    render(<OptionsPutPage />);
    await screen.findByText("60,000 USDT");

    // 1. 在卖 Put 列表点击「登记持仓」自动切到第 6 Tab、同步 URL 并预填结构化表单
    const listRegion = within(screen.getByRole("region", { name: "优选合约" }));
    await user.click(listRegion.getByRole("button", { name: "登记持仓" }));
    expect(new URLSearchParams(window.location.search).get("tab")).toBe("monitor");

    const createDialog = await screen.findByRole("dialog", { name: "登记期权持仓" });
    expect((within(createDialog).getByLabelText("合约代码") as HTMLInputElement).value).toBe(putSymbol);
    expect((within(createDialog).getByLabelText("行权价（USD）") as HTMLInputElement).value).toBe("50000");

    await user.click(within(createDialog).getByRole("button", { name: "确认登记" }));
    await waitFor(() => {
      const post = state.monitorCalls.find((c) => c.method === "POST" && c.pathname === "/api/options/radar/monitor/positions");
      expect(post).toBeTruthy();
      expect(post?.body).toMatchObject({
        exchange: "binance",
        underlying: "BTC",
        symbol: putSymbol,
        side: "PUT",
        position_side: "short",
        settlement_type: "linear",
        entry_fee_currency: "USDT"
      });
      // Binance linear 持仓严禁序列化 entry_native_price 键（连 null 都不能有）
      expect(Object.prototype.hasOwnProperty.call(post?.body, "entry_native_price")).toBe(false);
    });

    // 2. 校验 OKX 反向原币真源、缺原币提示、一档价深度未知、未核验合约、中性虚值与实值徽章
    const posRegion = within(screen.getByRole("region", { name: "买卖持仓台账" }));
    expect(await posRegion.findByText(/原币真源 · 占入场权利金/)).toBeTruthy();
    expect(posRegion.getByText(/≈ \+108 USD（按当前指数折算）/)).toBeTruthy();
    expect(posRegion.getByText("一档买/卖价估算，深度未知")).toBeTruthy();
    expect(posRegion.getByText("虚值（OTM）")).toBeTruthy();
    expect(posRegion.queryByText("安全 OTM")).toBeNull();
    expect(posRegion.getByText(/距行权 \+16.67%/)).toBeTruthy();
    expect(posRegion.getByText("原币成本未知")).toBeTruthy();
    expect(posRegion.getByText("未核验合约 · 仅到期提醒")).toBeTruthy();
    expect(posRegion.getByText("已穿破实值")).toBeTruthy();

    // 3. 整笔平仓弹窗（标签含动态币种 BTC）
    const okxRow = posRegion.getByText(okxPutSymbol).closest("tr")!;
    await user.click(within(okxRow).getByRole("button", { name: "整笔平仓" }));
    const closeDialog = await screen.findByRole("dialog", { name: "整笔平仓（一次平掉全部数量）" });
    expect((within(closeDialog).getByLabelText("平仓成交价（BTC，支持 0 归零作废）") as HTMLInputElement).value).toBe("0.004");

    await user.click(within(closeDialog).getByLabelText("已知平仓手续费"));
    const feeInput = await within(closeDialog).findByLabelText("平仓手续费金额（BTC）");
    fireEvent.change(feeInput, { target: { value: "0.0002" } });
    await user.click(within(closeDialog).getByRole("button", { name: "确认整笔平仓" }));

    await waitFor(() => {
      const closeCall = state.monitorCalls.find((c) => c.method === "POST" && c.pathname === "/api/options/radar/monitor/positions/pos-okx-1/close");
      expect(closeCall).toBeTruthy();
      expect(closeCall?.body).toMatchObject({
        expected_revision: 2,
        close_price: "0.004",
        close_price_currency: "BTC",
        close_fee_known: true,
        close_fee_amount: "0.0002"
      });
    });
  }, 15_000);

  it("DecimalStr 0.00000001 编辑只改备注零改动透传不变成 1e-8，且卖方止盈/止损双标占入场权利金并保留 0.1% 精度", async () => {
    const user = userEvent.setup();
    const tinyPos = {
      ...makeSamplePositions()[0],
      id: "pos-okx-tiny",
      entry_native_price: "0.00000001",
      entry_fee_amount: "0.00000001",
      take_profit_pct: "0.1",
      stop_loss_pct: "0.1",
      notes: "旧备注"
    };
    const state = installMonitorMock({ positions: [tinyPos] });

    window.history.replaceState(null, "", "/?page=options-put&tab=monitor");
    render(<OptionsPutPage />);
    await screen.findByText("纯影子观察（落库不发飞书）");

    await user.click(screen.getByText(/买卖持仓台账/));
    const posRegion = within(await screen.findByRole("region", { name: "买卖持仓台账" }));
    expect(await posRegion.findByText(/止盈 0.1%（占入场权利金） · 止损 0.1%（占入场权利金）/)).toBeTruthy();

    await user.click(posRegion.getByRole("button", { name: "编辑阈值" }));
    const editDialog = await screen.findByRole("dialog", { name: /编辑持仓与提醒/ });
    expect((within(editDialog).getByLabelText("OKX 原币入场价（BTC，盈亏率真源）") as HTMLInputElement).value).toBe("0.00000001");
    expect(within(editDialog).getByLabelText("止损提醒（%，占入场权利金）")).toBeTruthy();

    // 仅修改备注并保存：所有 DecimalStr 字段必须保持原始普通十进制字符串，绝不变 "1e-8"
    fireEvent.change(within(editDialog).getByLabelText("备注"), { target: { value: "只改备注不碰精度" } });
    await user.click(within(editDialog).getByRole("button", { name: "保存修改" }));

    await waitFor(() => {
      const put = state.monitorCalls.find(
        (c) => c.method === "PUT" && c.pathname === "/api/options/radar/monitor/positions/pos-okx-tiny"
      );
      expect(put).toBeTruthy();
      expect(put?.body).toMatchObject({
        entry_native_price: "0.00000001",
        entry_fee_amount: "0.00000001",
        take_profit_pct: "0.1",
        stop_loss_pct: "0.1",
        notes: "只改备注不碰精度"
      });
    });
  });

  it("无估值或陈旧估值平仓价默认留空并支持显式归零；OKX 平仓切币种清空旧价格与手续费并动态更新标签", async () => {
    const user = userEvent.setup();
    const basePositions = makeSamplePositions();
    const stalePos: OptionsPositionRecord = {
      ...basePositions[0],
      id: "pos-okx-stale",
      symbol: "BTC-USD-261218-48000-P",
      valuation: {
        ...basePositions[0].valuation!,
        quote_available: true,
        stale: true,
        close_native_price: "0.0035"
      }
    };
    const state = installMonitorMock({
      positions: [basePositions[0], basePositions[1], stalePos]
    });

    window.history.replaceState(null, "", "/?page=options-put&tab=monitor");
    render(<OptionsPutPage />);
    await screen.findByText("纯影子观察（落库不发飞书）");
    await user.click(screen.getByText(/买卖持仓台账/));
    const posRegion = within(await screen.findByRole("region", { name: "买卖持仓台账" }));
    await posRegion.findByText(okxPutSymbol);

    // 1. 无估值持仓：平仓价默认留空，点「填入 0（归零作废）」才填 "0"
    const noQuoteRow = posRegion.getByText("BTC-USD-261218-65000-P").closest("tr")!;
    await user.click(within(noQuoteRow).getByRole("button", { name: "整笔平仓" }));
    let closeDialog = await screen.findByRole("dialog", { name: "整笔平仓（一次平掉全部数量）" });
    const noQuotePriceInput = within(closeDialog).getByLabelText("平仓成交价（BTC，支持 0 归零作废）") as HTMLInputElement;
    expect(noQuotePriceInput.value).toBe("");

    // 直接确认会被表单校验拦截，不发平仓请求
    await user.click(within(closeDialog).getByRole("button", { name: "确认整笔平仓" }));
    await waitFor(() => expect(within(closeDialog).getByText(/请填写平仓成交价/)).toBeTruthy());
    expect(state.monitorCalls.some((c) => c.pathname.endsWith("/close"))).toBe(false);

    // 点击显式归零按钮填入 "0"
    await user.click(within(closeDialog).getByRole("button", { name: "填入 0（归零作废）" }));
    expect(noQuotePriceInput.value).toBe("0");
    await user.click(within(closeDialog).getByRole("button", { name: /取\s*消/ }));
    await waitFor(() => expect(screen.queryByRole("dialog", { name: "整笔平仓（一次平掉全部数量）" })).toBeNull());

    // 2. 陈旧估值持仓：展示陈旧警告与快照时间，默认留空且禁用「重用快照参考价」
    const staleRow = posRegion.getByText("BTC-USD-261218-48000-P").closest("tr")!;
    await user.click(within(staleRow).getByRole("button", { name: "整笔平仓" }));
    closeDialog = await screen.findByRole("dialog", { name: "整笔平仓（一次平掉全部数量）" });
    expect(within(closeDialog).getByText(/当前估值行情已陈旧/)).toBeTruthy();
    expect((within(closeDialog).getByLabelText("平仓成交价（BTC，支持 0 归零作废）") as HTMLInputElement).value).toBe("");
    const reuseStaleBtn = within(closeDialog).getByRole("button", { name: "重用快照参考价" }) as HTMLButtonElement;
    expect(reuseStaleBtn.disabled).toBe(true);
    await user.click(within(closeDialog).getByRole("button", { name: /取\s*消/ }));
    await waitFor(() => expect(screen.queryByRole("dialog", { name: "整笔平仓（一次平掉全部数量）" })).toBeNull());

    // 3. 有效估值 OKX 持仓：切币种 BTC -> USDT 清空价格和手续费并更新标签；重用快照切回 BTC 同样清空旧 USDT 手续费
    const freshRow = posRegion.getByText(okxPutSymbol).closest("tr")!;
    await user.click(within(freshRow).getByRole("button", { name: "整笔平仓" }));
    closeDialog = await screen.findByRole("dialog", { name: "整笔平仓（一次平掉全部数量）" });
    expect((within(closeDialog).getByLabelText("平仓成交价（BTC，支持 0 归零作废）") as HTMLInputElement).value).toBe("0.004");

    await user.click(within(closeDialog).getByLabelText("已知平仓手续费"));
    const btcFeeInput = (await within(closeDialog).findByLabelText("平仓手续费金额（BTC）")) as HTMLInputElement;
    fireEvent.change(btcFeeInput, { target: { value: "0.0003" } });
    expect(btcFeeInput.value).toBe("0.0003");

    // 切币种 BTC -> USDT
    fireEvent.mouseDown(within(closeDialog).getByLabelText("成交币种"));
    await user.click(await screen.findByText("USDT", { selector: ".ant-select-item-option-content" }));

    const usdtPriceInput = (await within(closeDialog).findByLabelText("平仓成交价（USDT，支持 0 归零作废）")) as HTMLInputElement;
    const usdtFeeInput = (await within(closeDialog).findByLabelText("平仓手续费金额（USDT）")) as HTMLInputElement;
    expect(usdtPriceInput.value).toBe("");
    expect(usdtFeeInput.value).toBe("");

    // 填入 USDT 手续费后再点「重用快照参考价」切回 BTC：旧 USDT 手续费被清空
    fireEvent.change(usdtFeeInput, { target: { value: "12.5" } });
    await user.click(within(closeDialog).getByRole("button", { name: "重用快照参考价" }));
    const restoredBtcPrice = (await within(closeDialog).findByLabelText("平仓成交价（BTC，支持 0 归零作废）")) as HTMLInputElement;
    const clearedBtcFee = (await within(closeDialog).findByLabelText("平仓手续费金额（BTC）")) as HTMLInputElement;
    expect(restoredBtcPrice.value).toBe("0.004");
    expect(clearedBtcFee.value).toBe("");
  }, 15_000);

  it("429 解析 Retry-After 响应头、首次状态未就绪前禁用测试推送按钮、并区分 live+未运行与运行态", async () => {
    const user = userEvent.setup();
    const state = installMonitorMock({
      deferStatus: true,
      testNotifyStatus: 429,
      testNotifyDetail: "冷却中请稍候",
      testNotifyRetryAfter: "37",
      status: makeMonitorStatus({
        env_monitor_enabled: true,
        env_notify_enabled: true,
        feishu_live_send_enabled: true,
        feishu_webhook_configured: true,
        effective_mode: "live",
        running: false,
        delivery_unknown_count: 0
      })
    });

    window.history.replaceState(null, "", "/?page=options-put&tab=monitor");
    render(<OptionsPutPage />);

    // 1. 首次 /status 返回确认服务端冷却状态前，测试推送按钮必须保持禁用
    const testBtnBefore = (await screen.findByRole("button", { name: "测试飞书推送" })) as HTMLButtonElement;
    expect(testBtnBefore.disabled).toBe(true);

    // 2. /status 返回 effective_mode="live" && running=false：展示“飞书实发已配置 · 后台未运行”，绝不误称“飞书实发运行中”
    await act(async () => {
      state.resolveStatus?.(Response.json(state.status));
    });
    expect(await screen.findByText("飞书实发已配置 · 后台未运行")).toBeTruthy();
    expect(screen.queryByText("飞书实发运行中")).toBeNull();
    await waitFor(() => expect(testBtnBefore.disabled).toBe(false));

    // 3. 429 带 Retry-After: 37（detail 中不含数字）正确按 37s 进入冷却倒计时
    await user.click(testBtnBefore);
    expect(await screen.findByText(/剩余约 37 秒/)).toBeTruthy();
    const cooldownBtn = screen.getByRole("button", { name: /测试飞书推送 \(3[67]s\)/ }) as HTMLButtonElement;
    expect(cooldownBtn.disabled).toBe(true);
  });

  it("手动登记无假默认值、切交易所/标的联动清空、总开关用 PATCH 且切持仓筛选取消旧请求不漏显旧仓位", async () => {
    const user = userEvent.setup();
    const state = installMonitorMock();

    window.history.replaceState(null, "", "/?page=options-put&tab=monitor");
    render(<OptionsPutPage />);
    await screen.findByText("纯影子观察（落库不发飞书）");

    // 1. 顶部总开关仅发单字段 PATCH /settings
    await user.click(screen.getByRole("switch", { name: "期权监控总开关" }));
    await waitFor(() => {
      const patch = state.monitorCalls.find((c) => c.method === "PATCH" && c.pathname === "/api/options/radar/monitor/settings");
      expect(patch).toBeTruthy();
      expect(patch?.body).toEqual({ enabled: false });
    });

    // 2. 切到持仓子视图并点击手动「登记持仓」：严禁预填假行权价、假到期时间或入场价 100
    await user.click(screen.getByText(/买卖持仓台账/));
    const posRegion = within(await screen.findByRole("region", { name: "买卖持仓台账" }));
    await posRegion.findByText(okxPutSymbol);

    await user.click(screen.getByRole("button", { name: "登记持仓" }));
    const createDialog = await screen.findByRole("dialog", { name: "登记期权持仓" });
    expect((within(createDialog).getByLabelText("行权价（USD）") as HTMLInputElement).value).toBe("");
    expect((within(createDialog).getByLabelText("到期时间（北京时间 UTC+8）") as HTMLInputElement).value).toBe("");
    expect((within(createDialog).getByLabelText("入场价格（USDT）") as HTMLInputElement).value).toBe("");

    // 填入合约后切换交易所 Binance -> OKX：联动清空合约与成本字段
    fireEvent.change(within(createDialog).getByLabelText("合约代码"), { target: { value: putSymbol } });
    fireEvent.change(within(createDialog).getByLabelText("行权价（USD）"), { target: { value: "50000" } });
    fireEvent.change(within(createDialog).getByLabelText("入场价格（USDT）"), { target: { value: "310" } });
    fireEvent.mouseDown(within(createDialog).getByLabelText("交易所"));
    await user.click(await screen.findByText("OKX (币本位反向)", { selector: ".ant-select-item-option-content" }));

    expect((within(createDialog).getByLabelText("合约代码") as HTMLInputElement).value).toBe("");
    expect((within(createDialog).getByLabelText("行权价（USD）") as HTMLInputElement).value).toBe("");
    expect((within(createDialog).getByLabelText("入场折算价（USD / 币名义）") as HTMLInputElement).value).toBe("");
    await user.click(within(createDialog).getByRole("button", { name: /取\s*消/ }));
    await waitFor(() => expect(screen.queryByRole("dialog", { name: "登记期权持仓" })).toBeNull());

    // 3. 切持仓筛选进行中 -> 已平仓（延迟返回）-> 已到期：立即隐藏旧仓位并中止在途的已平仓请求
    state.deferPositions = true;
    await user.click(screen.getByRole("radio", { name: "已平仓" }));
    await waitFor(() => expect(state.pendingPositions).toHaveLength(1));
    expect(posRegion.queryByText(okxPutSymbol)).toBeNull();

    await user.click(screen.getByRole("radio", { name: "已到期" }));
    await waitFor(() => expect(state.pendingPositions).toHaveLength(2));
    expect(state.pendingPositions[0].signal?.aborted).toBe(true);
    expect(state.pendingPositions[1].url.searchParams.get("status")).toBe("expired");
  }, 15_000);

  it("买方抽屉快捷登记严禁套用卖 Put 买一价且缺失项留空；popstate 缺失或非法 tab 一律回退 sell-put", async () => {
    const user = userEvent.setup();
    installMonitorMock();

    render(<OptionsPutPage />);
    await screen.findByText("60,000 USDT");

    // 1. 切到买方优选 Tab 并检查 URL 同步
    await user.click(screen.getByRole("tab", { name: "买方优选" }));
    expect(new URLSearchParams(window.location.search).get("tab")).toBe("buy");
    const buyList = within(await screen.findByRole("region", { name: "买方情景优选列表" }));
    await user.click(buyList.getByRole("button", { name: buyCallSymbol }));

    const drawer = within(await screen.findByRole("dialog", { name: buyCallSymbol }));
    await user.click(drawer.getByRole("button", { name: "一键登记持仓并提醒" }));
    expect(new URLSearchParams(window.location.search).get("tab")).toBe("monitor");

    // 买方抽屉无结构化买方报价字段时入场价留空，绝不抠文本或填 100
    const createDialog = await screen.findByRole("dialog", { name: "登记期权持仓" });
    expect((within(createDialog).getByLabelText("合约代码") as HTMLInputElement).value).toBe(buyCallSymbol);
    expect((within(createDialog).getByLabelText("入场价格（USDT）") as HTMLInputElement).value).toBe("");
    await user.click(within(createDialog).getByRole("button", { name: /取\s*消/ }));

    // 2. popstate 遇到缺失或非法 tab 一律回退到 sell-put
    act(() => {
      window.history.pushState({}, "", "/?page=options-put&tab=not-a-tab");
      window.dispatchEvent(new Event("popstate"));
    });
    expect(screen.getByRole("tab", { name: "卖 Put 抄底" }).getAttribute("aria-selected")).toBe("true");
  });

  it("编辑弹窗打开期间收到新快捷草稿先暂存提示确认替换；409 冲突同步新版 revision 或已平仓自动关闭；切走 Tab 中止在途操作", async () => {
    const user = userEvent.setup();
    const state = installMonitorMock();
    let patchResolve: ((res: Response) => void) | null = null;
    let patchSignal: AbortSignal | undefined;
    const baseFetch = vi.mocked(fetch).getMockImplementation()!;
    vi.mocked(fetch).mockImplementation(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = new URL(String(input), "http://localhost");
      if (url.pathname === "/api/options/radar/monitor/settings" && init?.method === "PATCH") {
        patchSignal = init.signal ?? undefined;
        state.monitorCalls.push({
          method: "PATCH",
          pathname: url.pathname,
          searchParams: url.searchParams,
          body: init.body ? JSON.parse(String(init.body)) : undefined,
          signal: init.signal ?? undefined
        });
        return new Promise<Response>((resolve) => {
          patchResolve = resolve;
        });
      }
      return baseFetch(input, init);
    });

    // 1. 组件级测试：弹窗打开编辑持仓 A 时收到新草稿 B，先暂存不覆盖，点「确认替换」后才以 B 重建表单
    const onConsume = vi.fn();
    const { rerender, unmount } = render(
      <MonitorTab
        active
        defaultExchange="binance"
        defaultUnderlying="BTC"
        forceRefreshNonce={0}
        pendingPositionDraft={null}
        onConsumePositionDraft={onConsume}
        onOpenDepth={vi.fn()}
      />
    );
    await screen.findByText("纯影子观察（落库不发飞书）");
    await user.click(screen.getByText(/买卖持仓台账/));
    const posRegion = within(await screen.findByRole("region", { name: "买卖持仓台账" }));
    await posRegion.findByText(okxPutSymbol);

    const okxRow = posRegion.getByText(okxPutSymbol).closest("tr")!;
    await user.click(within(okxRow).getByRole("button", { name: "编辑阈值" }));
    const editDialog = await screen.findByRole("dialog", { name: new RegExp(`编辑持仓与提醒 · ${okxPutSymbol}`) });
    const noteInput = within(editDialog).getByLabelText("备注") as HTMLInputElement;
    fireEvent.change(noteInput, { target: { value: "未保存的编辑内容" } });

    rerender(
      <MonitorTab
        active
        defaultExchange="binance"
        defaultUnderlying="BTC"
        forceRefreshNonce={0}
        pendingPositionDraft={{
          exchange: "binance",
          underlying: "BTC",
          symbol: putSymbol,
          side: "PUT",
          position_side: "short",
          strike: "50000",
          expiry_ms: expiryMs,
          unit: "1",
          settlement_type: "linear",
          quantity_contracts: "2",
          entry_price_usd: "310",
          entry_native_price: null,
          nonce: 99
        }}
        onConsumePositionDraft={onConsume}
        onOpenDepth={vi.fn()}
      />
    );

    // 尚未确认替换：原编辑内容完好保留，顶部出现确认条
    expect(await within(editDialog).findByText(new RegExp(`收到新合约快捷草稿（${putSymbol}）`))).toBeTruthy();
    expect(noteInput.value).toBe("未保存的编辑内容");
    expect(onConsume).toHaveBeenCalledTimes(1);

    // 点击「确认替换」后重建为新建弹窗，彻底清除旧编辑字段
    await user.click(within(editDialog).getByRole("button", { name: "确认替换" }));
    const newDialog = await screen.findByRole("dialog", { name: "登记期权持仓" });
    expect((within(newDialog).getByLabelText("合约代码") as HTMLInputElement).value).toBe(putSymbol);
    expect((within(newDialog).getByLabelText("备注") as HTMLInputElement).value).toBe("");
    await user.click(within(newDialog).getByRole("button", { name: /取\s*消/ }));
    await waitFor(() => expect(screen.queryByRole("dialog", { name: "登记期权持仓" })).toBeNull());

    // 2. 409 冲突刷新同步新 revision，重试成功；再模拟平仓 409 后持仓已平仓自动关闭弹窗
    state.positionUpdateStatus = 409;
    await user.click(within(okxRow).getByRole("button", { name: "编辑阈值" }));
    let conflictDialog = await screen.findByRole("dialog", { name: new RegExp(`编辑持仓与提醒 · ${okxPutSymbol}`) });
    // 模拟服务端已升到 revision=5，刷新列表返回 v5
    state.positions = state.positions.map((p) => (p.id === "pos-okx-1" ? { ...p, revision: 5, notes: "他人最新备注" } : p));
    await user.click(within(conflictDialog).getByRole("button", { name: "保存修改" }));

    conflictDialog = await screen.findByRole("dialog", { name: new RegExp(`编辑持仓与提醒 · ${okxPutSymbol}`) });
    expect(await within(conflictDialog).findByText(/已同步最新持仓（v5）/)).toBeTruthy();
    expect((within(conflictDialog).getByLabelText("备注") as HTMLInputElement).value).toBe("他人最新备注");

    // 解除 409 后原地再次提交：必须携带最新 expected_revision=5
    state.positionUpdateStatus = undefined;
    await user.click(within(conflictDialog).getByRole("button", { name: "保存修改" }));
    await waitFor(() => {
      const puts = state.monitorCalls.filter(
        (c) => c.method === "PUT" && c.pathname === "/api/options/radar/monitor/positions/pos-okx-1"
      );
      expect(puts).toHaveLength(2);
      expect(puts[1].body).toMatchObject({ expected_revision: 5 });
    });

    // 平仓 409 且刷新后持仓已非 open -> 自动关闭平仓弹窗并给出提示
    state.positionCloseStatus = 409;
    const latestOkxRow = posRegion.getByText(okxPutSymbol).closest("tr")!;
    await user.click(within(latestOkxRow).getByRole("button", { name: "整笔平仓" }));
    const closeDialog = await screen.findByRole("dialog", { name: "整笔平仓（一次平掉全部数量）" });
    state.positions = state.positions.map((p) => (p.id === "pos-okx-1" ? { ...p, status: "closed", revision: 7 } : p));
    await user.click(within(closeDialog).getByRole("button", { name: "确认整笔平仓" }));
    await waitFor(() => expect(screen.queryByRole("dialog", { name: "整笔平仓（一次平掉全部数量）" })).toBeNull());
    expect(await screen.findByText(/该持仓已平仓、已到期或已删除/)).toBeTruthy();

    // 3. 切走 Tab（active=false）立即中止在途总开关 PATCH 请求，离开后绝不再继续发出 /monitor/* 请求
    await user.click(screen.getByRole("switch", { name: "期权监控总开关" }));
    await waitFor(() => expect(patchResolve).not.toBeNull());
    expect(patchSignal?.aborted).toBe(false);
    const countBeforeDeactivate = state.monitorCalls.length;
    rerender(
      <MonitorTab
        active={false}
        defaultExchange="binance"
        defaultUnderlying="BTC"
        forceRefreshNonce={0}
        pendingPositionDraft={null}
        onConsumePositionDraft={onConsume}
        onOpenDepth={vi.fn()}
      />
    );
    expect(patchSignal?.aborted).toBe(true);
    await act(async () => {
      patchResolve?.(Response.json(makeMonitorSettings({ enabled: false })));
    });
    expect(state.monitorCalls).toHaveLength(countBeforeDeactivate);
    unmount();
  }, 15_000);

  it("监控设置校验静默起止不能相同且不含 Webhook 输入框；测试飞书推送支持 429 冷却倒计时与成功提示", async () => {
    const user = userEvent.setup();
    const state = installMonitorMock({
      testNotifyStatus: 429,
      testNotifyDetail: "测试推送冷却中，请 45 秒后再试"
    });

    render(<OptionsPutPage />);
    await screen.findByText("60,000 USDT");
    await user.click(screen.getByRole("tab", { name: "监控与持仓" }));
    await screen.findByText("纯影子观察（落库不发飞书）");

    // 1. 监控设置弹窗校验
    await user.click(screen.getByRole("button", { name: "监控设置" }));
    const settingsDialog = await screen.findByRole("dialog", { name: "期权监控全局设置" });
    expect(within(settingsDialog).queryByLabelText(/webhook/i)).toBeNull();
    expect(within(settingsDialog).queryByPlaceholderText(/webhook/i)).toBeNull();

    await user.click(within(settingsDialog).getByLabelText("启用 UTC+8 静默时段"));
    fireEvent.change(within(settingsDialog).getByLabelText("静默开始小时（UTC+8，0-23）"), { target: { value: "8" } });
    fireEvent.change(within(settingsDialog).getByLabelText("静默结束小时（UTC+8，0-23）"), { target: { value: "8" } });
    await user.click(within(settingsDialog).getByRole("button", { name: "保存设置" }));
    expect(await within(settingsDialog).findByText(/静默起止小时不能相同/)).toBeTruthy();
    expect(state.monitorCalls.some((c) => c.method === "PUT" && c.pathname === "/api/options/radar/monitor/settings")).toBe(false);

    fireEvent.change(within(settingsDialog).getByLabelText("静默结束小时（UTC+8，0-23）"), { target: { value: "20" } });
    await user.click(within(settingsDialog).getByRole("button", { name: "保存设置" }));
    await waitFor(() => {
      const put = state.monitorCalls.find((c) => c.method === "PUT" && c.pathname === "/api/options/radar/monitor/settings");
      expect(put?.body).toMatchObject({
        quiet_hours_enabled: true,
        quiet_start_hour_utc8: 8,
        quiet_end_hour_utc8: 20
      });
    });

    // 2. 测试推送 429 冷却提示与按钮倒计时禁用
    await user.click(screen.getByRole("button", { name: "测试飞书推送" }));
    expect(await screen.findByText(/测试推送冷却中（HTTP 429）/)).toBeTruthy();
    const cooldownBtn = screen.getByRole("button", { name: /测试飞书推送 \(4[45]s\)/ }) as HTMLButtonElement;
    expect(cooldownBtn.disabled).toBe(true);
  });

  it("支持 URL ?tab=monitor 直达第 6 Tab，不触发卖 Put 请求并隐藏单所冲突回退提示", async () => {
    window.history.replaceState(null, "", "/?page=options-put&tab=monitor");
    const state = installMonitorMock({
      status: makeMonitorStatus({
        env_monitor_enabled: true,
        env_notify_enabled: true,
        feishu_live_send_enabled: true,
        feishu_webhook_configured: true,
        effective_mode: "live",
        running: true,
        delivery_unknown_count: 0
      })
    });

    render(<OptionsPutPage />);
    expect(await screen.findByText("飞书实发运行中")).toBeTruthy();
    expect(screen.getByRole("tab", { name: "监控与持仓" }).getAttribute("aria-selected")).toBe("true");
    expect(sellPutCalls).toHaveLength(0);
    expect(state.monitorCalls.some((c) => c.pathname === "/api/options/radar/monitor/status")).toBe(true);
    expect(screen.queryByText("回退：市场体制参考（非单所指数）")).toBeNull();
  });
});
