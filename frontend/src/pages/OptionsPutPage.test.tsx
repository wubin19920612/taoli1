import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { PutContract } from "../api/optionsPut";
import {
  getOptionsRadarDepth,
  getOptionsRadarRegime,
  scanOptionsRadarBuy,
  scanOptionsRadarCompare,
  scanOptionsRadarSellCall,
  scanOptionsRadarSellPut,
  type BuyContract,
  type BuyScanResponse,
  type CallContract,
  type CompareScanResponse,
  type DebitSpreadCandidate,
  type MarketRegimeResponse,
  type RadarDepthResponse,
  type RadarSellPutScanResponse,
  type SellCallScanResponse
} from "../api/optionsRadar";
import { AppShell } from "../components/AppShell";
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

let regimeCalls: URL[];
let sellPutCalls: URL[];
let sellCallCalls: URL[];
let buyCalls: URL[];
let compareCalls: URL[];
let depthCalls: URL[];

beforeEach(() => {
  window.history.replaceState(null, "", "/");
  window.localStorage.clear();
  regimeCalls = [];
  sellPutCalls = [];
  sellCallCalls = [];
  buyCalls = [];
  compareCalls = [];
  depthCalls = [];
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
});
