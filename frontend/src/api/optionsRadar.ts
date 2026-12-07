import { sessionFetch } from "./auth";
import { ApiError } from "./client";
import type {
  ExpiryMetrics,
  OptionsPutBasis,
  OptionsPutExpiryKind,
  OptionsPutScanParams,
  OptionsPutScanResponse
} from "./optionsPut";

export type RadarExchange = "binance" | "okx";
export type RadarUnderlying = "BTC" | "ETH";
export type SettlementType = "linear" | "inverse";
export type BuyMode = "scenario" | "hedge" | "debit_spread";
export type Direction = "bullish" | "bearish";
export type BuyBasis = "ask" | "mid" | "mark";
export type Side = "PUT" | "CALL";
export type ComparePerspective = "sell" | "buy";
export type RegimeStatus = "rich_sell" | "favorable_sell" | "neutral" | "favorable_buy";
export type StrategyBias = "sell" | "neutral" | "buy";
export type ArbitrageMode = "cross_exchange" | "parity_perp" | "calendar";
export type CrossArbDirection = "sell_binance_buy_okx" | "sell_okx_buy_binance";
export type ParityArbDirection = "short_syn_long_perp" | "long_syn_short_perp";
export type CalendarBreakevenStatus =
  | "bounded"
  | "open_left"
  | "open_right"
  | "unbounded_in_range"
  | "no_profit_at_strike"
  | "breakeven_at_strike"
  | "eval_error"
  | "missing_far_iv"
  | "iv_missing";

export const EXCHANGE_DEFAULT_FEES: Record<RadarExchange, { fee_rate: number; fee_cap_ratio: number }> = {
  binance: { fee_rate: 0.00024, fee_cap_ratio: 0.1 },
  okx: { fee_rate: 0.0003, fee_cap_ratio: 0.125 }
};

export const DEFAULT_MIN_PREMIUM_BY_UNDERLYING: Record<RadarUnderlying, number> = {
  BTC: 200,
  ETH: 20
};

export interface SettlementMeta {
  settlement_type: SettlementType;
  settle_currency: string;
  quote_currency: string;
  settlement_notice: string;
}

export interface MarketRegimeParams {
  underlying?: string;
  force?: boolean;
}

export interface RealizedVolMetrics {
  rv_7d: number | null;
  rv_14d: number | null;
  rv_30d: number | null;
  rv_60d: number | null;
  parkinson_30d: number | null;
  deribit_hv_15d: number | null;
  intraday_move_pct: number | null;
  last_close_price: number | null;
  last_close_ms: number | null;
  valid_days: number;
}

export interface DeribitBenchmarkMetrics {
  dvol_now: number | null;
  dvol_as_of_ms: number | null;
  iv_rank_1y: number | null;
  iv_percentile_1y: number | null;
  iv_rank_90d: number | null;
  iv_percentile_90d: number | null;
  dvol_1y_low: number | null;
  dvol_1y_high: number | null;
  history_days: number;
}

export interface TermComparePoint {
  expiry_date: string;
  expiry_ms: number;
  expiry_type: OptionsPutExpiryKind;
  is_major_expiry: boolean;
  dte_days: number;
  binance_atm_iv: number | null;
  okx_atm_iv: number | null;
  deribit_atm_iv: number | null;
  binance_vs_deribit_pts: number | null;
  okx_vs_deribit_pts: number | null;
  binance_put_call_25d_skew: number | null;
  okx_put_call_25d_skew: number | null;
}

export interface MarketRegimeSummary {
  status: RegimeStatus;
  strategy_bias: StrategyBias;
  regime_alerts: string[];
  headline: string;
  reasons: string[];
  iv_30d_anchor: number | null;
  iv_30d_source: string | null;
  binance_30d_atm_iv: number | null;
  okx_30d_atm_iv: number | null;
  deribit_30d_iv: number | null;
  iv_30d_interpolated: boolean;
  rv_30d: number | null;
  rv_7d: number | null;
  vrp_30d: number | null;
  iv_rv_ratio_30d: number | null;
  vrp_7d: number | null;
  iv_rv_ratio_7d: number | null;
  term_slope_7d_vs_30d: number | null;
  rule_based_disclaimer: string;
}

export interface MarketRegimeResponse {
  underlying: string;
  as_of_ms: number;
  spot_price: number | null;
  stale: boolean;
  partial_warnings: string[];
  regime: MarketRegimeSummary;
  realized_vol: RealizedVolMetrics;
  deribit: DeribitBenchmarkMetrics;
  term_comparison: TermComparePoint[];
}

export interface RadarSellPutScanParams extends Omit<OptionsPutScanParams, "fee_rate" | "fee_cap_ratio"> {
  fee_rate?: number | null;
  fee_cap_ratio?: number | null;
}

export interface RadarSellPutScanResponse extends OptionsPutScanResponse, SettlementMeta {
  fee_rate_used: number;
  fee_cap_ratio_used: number;
  collateral_guarantee_mode: "full_usdt_zero_leverage" | "inverse_coin_margined_warning";
  native_quotes: Record<string, Record<string, number | null>>;
}

export interface SellCallScanParams {
  exchange?: string;
  underlying?: string;
  price_basis?: OptionsPutBasis;
  holding_qty?: number;
  target_sell_price?: number | null;
  cost_basis_price?: number | null;
  min_dte_days?: number;
  max_dte_days?: number;
  only_major_expiries?: boolean;
  max_spread_pct?: number;
  min_premium_usdt?: number;
  min_abs_delta?: number;
  max_abs_delta?: number;
  otm_only?: boolean;
  fee_rate?: number | null;
  fee_cap_ratio?: number | null;
  force?: boolean;
}

export interface RadarChainBaseResponse extends SettlementMeta {
  exchange: string;
  underlying: string;
  as_of_ms: number;
  index_time_ms: number | null;
  index_price: number;
  stale: boolean;
  partial_warnings: string[];
  fee_rate_used: number;
  fee_cap_ratio_used: number;
  anchor_30d_atm_iv: number | null;
  term_structure: ExpiryMetrics[];
}

export interface RadarContractQuote {
  symbol: string;
  expiry_date: string;
  expiry_ms: number;
  expiry_type: OptionsPutExpiryKind;
  is_major_expiry: boolean;
  dte_days: number;
  strike: number;
  unit: number;
  min_qty: number;
  max_qty: number;
  step_size: number;
  tick_size: number;
  native_tick_size: number | null;
  bid: number | null;
  ask: number | null;
  mark: number | null;
  mid: number | null;
  last: number | null;
  premium: number | null;
  native_bid: number | null;
  native_ask: number | null;
  native_mark: number | null;
  native_premium: number | null;
  fee_per_contract: number | null;
  native_fee: number | null;
  fee_cap_applied: boolean | null;
  fee_drag_pct: number | null;
  mark_iv: number | null;
  bid_iv: number | null;
  ask_iv: number | null;
  delta: number | null;
  theta: number | null;
  gamma: number | null;
  vega: number | null;
  volume: number | null;
  open_interest: number | null;
  spread_pct: number | null;
  abs_delta: number | null;
  flags: string[];
}

export interface CallMatrixCell {
  symbol: string;
  static_net_apr_pct: number | null;
  exercised_apr_pct: number | null;
  effective_sell_price: number | null;
  cost_basis_profit_pct: number | null;
  upside_room_pct: number | null;
  abs_delta: number | null;
  mark_iv: number | null;
  spread_pct: number | null;
  score: number;
  meets_filter: boolean;
  meets_target_price: boolean;
}

export interface CallContract extends CallMatrixCell, RadarContractQuote {
  sell_qty: number;
  covered_underlying_qty: number;
  idle_underlying_qty: number;
  collateral_value_usdt: number;
  net_premium_per_contract: number | null;
  native_net_premium_per_contract: number | null;
  daily_yield_per_contract: number | null;
  capital_daily_yield_usdt: number | null;
  total_net_premium_usdt: number | null;
  effective_upside_pct: number | null;
  assign_prob_pct: number | null;
  atm_iv: number | null;
  skew_abs: number | null;
  term_spread_vs_30d: number | null;
  suggested_limit_price: number | null;
  suggested_limit_native: number | null;
  score_components: Record<string, number>;
}

export interface CallRecommendation {
  contract: CallContract | null;
  fallback_contract: CallContract | null;
  note: string;
}

export interface CallStrikeMatrix {
  expiries: string[];
  strikes: string[];
  cells: Record<string, CallMatrixCell>;
}

export interface SellCallScanResponse extends RadarChainBaseResponse {
  price_basis: OptionsPutBasis;
  holding_qty: number;
  target_sell_price: number | null;
  cost_basis_price: number | null;
  contracts: CallContract[];
  recommendations: Record<string, CallRecommendation>;
  matrix: CallStrikeMatrix;
}

export interface BuyScanParams {
  exchange?: string;
  underlying?: string;
  mode?: BuyMode;
  direction?: Direction;
  price_basis?: BuyBasis;
  budget_usdt?: number;
  holding_qty?: number;
  target_price?: number | null;
  horizon_days?: number | null;
  min_dte_days?: number;
  max_dte_days?: number;
  only_major_expiries?: boolean;
  max_spread_pct?: number;
  min_abs_delta?: number;
  max_abs_delta?: number;
  otm_only?: boolean;
  fee_rate?: number | null;
  fee_cap_ratio?: number | null;
  force?: boolean;
}

export interface BuyContract extends RadarContractQuote {
  side: Side;
  buy_qty: number;
  cost_per_contract: number | null;
  native_cost_per_contract: number | null;
  total_cost_usdt: number | null;
  idle_budget_usdt: number | null;
  breakeven_price: number | null;
  required_move_pct: number | null;
  target_payoff_multiple: number | null;
  target_roi_pct: number | null;
  target_pnl_per_contract: number | null;
  target_total_pnl_usdt: number | null;
  horizon_option_price: number | null;
  horizon_roi_pct: number | null;
  horizon_multiple: number | null;
  horizon_note: string | null;
  theta_decay_pct_per_day: number | null;
  elasticity: number | null;
  atm_iv: number | null;
  skew_abs: number | null;
  covered_underlying_qty: number | null;
  coverage_ratio: number | null;
  uncovered_underlying_qty: number | null;
  insurance_cost_pct: number | null;
  insurance_apr_pct: number | null;
  deductible_pct: number | null;
  floor_price: number | null;
  max_protected_drawdown_pct: number | null;
  unhedged_pnl_down_20_usdt: number | null;
  hedged_pnl_down_20_usdt: number | null;
  unhedged_pnl_down_20_pct: number | null;
  hedged_pnl_down_20_pct: number | null;
  unhedged_pnl_down_30_usdt: number | null;
  hedged_pnl_down_30_usdt: number | null;
  unhedged_pnl_down_30_pct: number | null;
  hedged_pnl_down_30_pct: number | null;
  score: number;
  score_components: Record<string, number>;
  meets_filter: boolean;
}

export interface DebitSpreadCandidate {
  long_symbol: string;
  short_symbol: string;
  expiry_date: string;
  expiry_ms: number;
  dte_days: number;
  side: Side;
  long_strike: number;
  short_strike: number;
  unit: number;
  qty: number;
  long_ask: number;
  short_bid: number;
  long_fee_per_contract: number;
  short_fee_per_contract: number;
  native_long_ask: number | null;
  native_short_bid: number | null;
  native_long_fee: number | null;
  native_short_fee: number | null;
  native_net_cost_per_contract: number | null;
  quote_currency: string;
  net_cost_per_contract: number;
  max_loss_per_contract: number;
  max_profit_per_contract: number;
  max_roi_pct: number;
  reward_risk_ratio: number;
  breakeven_price: number;
  required_move_pct: number;
  cost_saving_pct: number;
  total_max_loss_usdt: number;
  total_max_profit_usdt: number;
  scenario_pnl_per_contract: number | null;
  target_roi_pct: number | null;
  net_delta: number | null;
  net_theta: number | null;
  net_vega: number | null;
  score: number;
  notes: string[];
}

export interface BuyRecommendation {
  contract: BuyContract | null;
  spread: DebitSpreadCandidate | null;
  note: string;
}

export interface BuyScanResponse extends RadarChainBaseResponse {
  mode: BuyMode;
  direction: Direction;
  price_basis: BuyBasis;
  target_price_used: number | null;
  horizon_days_used: number | null;
  contracts: BuyContract[];
  spreads: DebitSpreadCandidate[];
  recommendations: Record<string, BuyRecommendation>;
}

export interface CompareScanParams {
  underlying?: string;
  perspective?: ComparePerspective;
  side?: Side | null;
  min_dte_days?: number;
  max_dte_days?: number;
  only_major_expiries?: boolean;
  max_spread_pct?: number;
  min_abs_delta?: number;
  max_abs_delta?: number;
  force?: boolean;
}

export interface ExchangeLegSnapshot extends SettlementMeta {
  exchange: string;
  symbol: string;
  as_of_ms: number;
  index_price: number;
  unit: number;
  bid: number | null;
  ask: number | null;
  mark: number | null;
  native_bid: number | null;
  native_ask: number | null;
  native_mark: number | null;
  spread_pct: number | null;
  bid_iv: number | null;
  ask_iv: number | null;
  mark_iv: number | null;
  delta: number | null;
  volume: number | null;
  open_interest_usd: number | null;
  fee_rate: number;
  fee_cap_ratio: number;
  sell_fee_per_unit: number | null;
  buy_fee_per_unit: number | null;
  net_sell_price_usd: number | null;
  net_buy_price_usd: number | null;
  sell_net_apr_pct: number | null;
}

export interface CompareContractRow {
  expiry_ms: number;
  expiry_date: string;
  expiry_type: OptionsPutExpiryKind;
  is_major_expiry: boolean;
  dte_days: number;
  strike: number;
  side: Side;
  binance: ExchangeLegSnapshot | null;
  okx: ExchangeLegSnapshot | null;
  deribit_atm_iv: number | null;
  iv_diff_pts: number | null;
  best_sell_exchange: string | null;
  sell_advantage_usdt: number | null;
  sell_advantage_pct: number | null;
  best_buy_exchange: string | null;
  buy_saving_usdt: number | null;
  buy_saving_pct: number | null;
  comparison_notes: string[];
}

export interface CompareSummary {
  matched_count: number;
  binance_only_count: number;
  okx_only_count: number;
  snapshot_gap_ms: number | null;
  binance_better_sell_count: number;
  okx_better_sell_count: number;
  max_sell_advantage_usdt: number | null;
  binance_better_buy_count: number;
  okx_better_buy_count: number;
  max_buy_saving_usdt: number | null;
}

export interface CompareScanResponse {
  underlying: string;
  as_of_ms: number;
  stale: boolean;
  partial_warnings: string[];
  summary: CompareSummary;
  rows: CompareContractRow[];
}

export interface RadarDepthParams {
  symbol: string;
  exchange?: string;
  underlying?: string;
  limit?: 10 | 20 | 50 | 100;
  order_side?: "sell" | "buy";
  order_qty?: number | null;
}

export interface RadarDepthLevel {
  price_usd: number;
  native_price: number;
  qty: number;
  covered_underlying_qty: number;
  native_notional: number;
  usd_notional: number;
}

export interface RadarDepthResponse extends SettlementMeta {
  exchange: string;
  underlying: string;
  symbol: string;
  side: Side;
  as_of_ms: number;
  index_price: number;
  unit: number;
  bids: RadarDepthLevel[];
  asks: RadarDepthLevel[];
  order_side: "sell" | "buy";
  order_qty: number | null;
  fillable_at_top: boolean | null;
  filled_qty: number | null;
  remaining_qty: number | null;
  covered_underlying_qty: number | null;
  estimated_fill_vwap_usd: number | null;
  estimated_fill_vwap_native: number | null;
  depth_coverage_ratio: number | null;
  notes: string[];
}

export interface PerpLegSummary {
  exchange: string;
  underlying: string;
  symbol: string;
  bid: number | null;
  ask: number | null;
  mark_price: number | null;
  index_price: number | null;
  bbo_as_of_ms: number | null;
  funding_rate: number | null;
  funding_interval_hours: number | null;
  funding_interval_assumed: boolean;
  funding_apr_pct: number | null;
  funding_as_of_ms: number | null;
  next_funding_time_ms: number | null;
}

export interface CrossArbParams {
  underlying?: string;
  side?: Side | null;
  min_dte_days?: number;
  max_dte_days?: number;
  only_major_expiries?: boolean;
  max_spread_pct?: number;
  max_abs_delta?: number;
  max_coin_exposure?: number;
  min_net_edge_usd?: number;
  spot_hedge_fee_rate?: number;
  force?: boolean;
}

export interface CrossArbCandidate {
  expiry_date: string;
  expiry_ms: number;
  expiry_type: OptionsPutExpiryKind;
  is_major_expiry: boolean;
  dte_days: number;
  strike: number;
  side: Side;
  direction: CrossArbDirection;
  sell_exchange: string;
  buy_exchange: string;
  sell_symbol: string;
  buy_symbol: string;
  sell_unit: number;
  buy_unit: number;
  sell_bid_usd: number;
  buy_ask_usd: number;
  okx_native_price: number | null;
  okx_quote_currency: string;
  sell_open_fee_usd: number;
  buy_open_fee_usd: number;
  gross_spread_usd: number;
  net_open_edge_usd: number;
  okx_signed_coin_flow: number;
  spot_1pct_coin_exposure_usd: number;
  spot_fx_hedge_fee_usd: number;
  spot_hedged_edge_usd: number;
  edge_pct_of_spot: number;
  est_ref_apr_pct: number | null;
  sell_spread_pct: number | null;
  buy_spread_pct: number | null;
  bn_mark_iv: number | null;
  okx_mark_iv: number | null;
  iv_diff_pts: number | null;
  abs_delta: number | null;
  score: number;
  executable_flag: boolean;
  risk_notes: string[];
}

export interface CrossArbSummary {
  matched_count: number;
  positive_open_edge_count: number;
  positive_hedged_edge_count: number;
  max_spot_hedged_edge_usd: number | null;
  binance_as_of_ms: number | null;
  okx_as_of_ms: number | null;
  snapshot_gap_ms: number | null;
  freshness_ok: boolean;
  freshness_reason: string | null;
}

export interface CrossArbResponse {
  underlying: string;
  as_of_ms: number;
  stale: boolean;
  partial_warnings: string[];
  summary: CrossArbSummary;
  opportunities: CrossArbCandidate[];
  risk_disclaimer: string;
}

export interface ParityArbParams {
  exchange?: string;
  underlying?: string;
  min_dte_days?: number;
  max_dte_days?: number;
  only_major_expiries?: boolean;
  max_moneyness_pct?: number;
  max_spread_pct?: number;
  perp_fee_rate?: number;
  fee_rate?: number | null;
  fee_cap_ratio?: number | null;
  force?: boolean;
}

export interface ParityArbCandidate {
  exchange: string;
  settlement_type: SettlementType;
  quote_currency: string;
  expiry_date: string;
  expiry_ms: number;
  expiry_type: OptionsPutExpiryKind;
  is_major_expiry: boolean;
  dte_days: number;
  strike: number;
  moneyness_pct: number;
  direction: ParityArbDirection;
  call_symbol: string;
  put_symbol: string;
  option_unit: number;
  call_action: "sell" | "buy";
  put_action: "sell" | "buy";
  perp_action: "buy" | "sell";
  call_price_usd: number;
  put_price_usd: number;
  call_native_price: number | null;
  put_native_price: number | null;
  perp_price_used: number;
  hedge_perp_qty_per_coin: number;
  synthetic_forward_usd: number;
  official_forward_usd: number | null;
  tick_sensitivity_usd: number | null;
  gross_basis_usd: number;
  call_open_fee_usd: number;
  put_open_fee_usd: number;
  perp_roundtrip_fee_usd: number;
  total_est_fee_usd: number;
  net_basis_usd: number;
  basis_net_apr_pct: number;
  perp_funding_effect_apr_pct: number | null;
  combined_ref_apr_pct: number | null;
  call_spread_pct: number | null;
  put_spread_pct: number | null;
  score: number;
  executable_flag: boolean;
  risk_notes: string[];
}

export interface ParityArbSummary {
  evaluated_pairs: number;
  positive_basis_count: number;
  best_basis_net_apr_pct: number | null;
  best_combined_ref_apr_pct: number | null;
  option_as_of_ms: number | null;
  perp_bbo_as_of_ms: number | null;
  perp_funding_as_of_ms: number | null;
  freshness_ok: boolean;
  freshness_reason: string | null;
}

export interface ParityArbResponse {
  exchange: string;
  underlying: string;
  as_of_ms: number;
  index_price: number;
  stale: boolean;
  partial_warnings: string[];
  perp: PerpLegSummary | null;
  summary: ParityArbSummary;
  opportunities: ParityArbCandidate[];
  risk_disclaimer: string;
}

export interface CalendarArbParams {
  exchange?: string;
  underlying?: string;
  side?: Side | null;
  near_min_dte_days?: number;
  near_max_dte_days?: number;
  far_min_dte_days?: number;
  far_max_dte_days?: number;
  min_dte_gap_days?: number;
  max_moneyness_pct?: number;
  max_spread_pct?: number;
  min_iv_spread_pts?: number;
  fee_rate?: number | null;
  fee_cap_ratio?: number | null;
  force?: boolean;
}

export interface CalendarArbCandidate {
  exchange: string;
  settlement_type: SettlementType;
  quote_currency: string;
  side: Side;
  strike: number;
  moneyness_pct: number;
  unit: number;
  near_symbol: string;
  far_symbol: string;
  near_expiry_date: string;
  far_expiry_date: string;
  near_expiry_ms: number;
  far_expiry_ms: number;
  near_dte_days: number;
  far_dte_days: number;
  dte_gap_days: number;
  near_bid_usd: number;
  far_ask_usd: number;
  near_native_bid: number | null;
  far_native_ask: number | null;
  near_open_fee_usd: number;
  far_open_fee_usd: number;
  net_debit_per_contract_usd: number;
  native_net_debit_per_contract: number | null;
  entry_credit: boolean;
  near_bid_iv: number | null;
  far_ask_iv: number | null;
  far_mark_iv: number | null;
  iv_spread_pts: number | null;
  base_far_iv_used: number | null;
  scenario_pnl_at_k_base_usd: number | null;
  scenario_pnl_at_k_iv_down_5_usd: number | null;
  scenario_pnl_at_k_iv_down_10_usd: number | null;
  base_roi_pct: number | null;
  breakeven_low_usd: number | null;
  breakeven_high_usd: number | null;
  profit_zone_width_pct: number | null;
  breakeven_status: CalendarBreakevenStatus | string;
  net_theta: number | null;
  net_vega: number | null;
  net_delta: number | null;
  near_spread_pct: number | null;
  far_spread_pct: number | null;
  score: number;
  risk_notes: string[];
}

export interface CalendarArbSummary {
  evaluated_pairs: number;
  entry_credit_count: number;
  positive_iv_spread_count: number;
  max_iv_spread_pts: number | null;
  as_of_ms: number | null;
  freshness_ok: boolean;
  freshness_reason: string | null;
}

export interface CalendarArbResponse {
  exchange: string;
  underlying: string;
  as_of_ms: number;
  index_price: number;
  stale: boolean;
  partial_warnings: string[];
  summary: CalendarArbSummary;
  opportunities: CalendarArbCandidate[];
  risk_disclaimer: string;
}

type RadarEndpoint =
  | "regime"
  | "sell-put"
  | "sell-call"
  | "buy"
  | "compare"
  | "depth"
  | "arb/cross-exchange"
  | "arb/parity-perp"
  | "arb/calendar";

async function fetchOptionsRadar<T>(path: RadarEndpoint, params: object, signal?: AbortSignal): Promise<T> {
  const query = new URLSearchParams();
  for (const [key, value] of Object.entries(params)) {
    if (value != null && value !== "") query.set(key, String(value));
  }
  const suffix = query.toString();
  const url = suffix ? `/api/options/radar/${path}?${suffix}` : `/api/options/radar/${path}`;
  const response = await sessionFetch(url, { signal });
  if (!response.ok) {
    const body: { detail?: unknown } | null = await response.json().catch(() => null);
    const message = response.status === 401 ? "登录已失效，请重新登录。" : `期权雷达请求失败（HTTP ${response.status}）`;
    throw new ApiError(typeof body?.detail === "string" ? body.detail : message, response.status);
  }
  return response.json() as Promise<T>;
}

export function getOptionsRadarRegime(
  params: MarketRegimeParams = {},
  signal?: AbortSignal
): Promise<MarketRegimeResponse> {
  return fetchOptionsRadar("regime", params, signal);
}

export function scanOptionsRadarSellPut(
  params: RadarSellPutScanParams = {},
  signal?: AbortSignal
): Promise<RadarSellPutScanResponse> {
  return fetchOptionsRadar("sell-put", params, signal);
}

export function scanOptionsRadarSellCall(
  params: SellCallScanParams = {},
  signal?: AbortSignal
): Promise<SellCallScanResponse> {
  return fetchOptionsRadar("sell-call", params, signal);
}

export function scanOptionsRadarBuy(
  params: BuyScanParams = {},
  signal?: AbortSignal
): Promise<BuyScanResponse> {
  return fetchOptionsRadar("buy", params, signal);
}

export function scanOptionsRadarCompare(
  params: CompareScanParams = {},
  signal?: AbortSignal
): Promise<CompareScanResponse> {
  return fetchOptionsRadar("compare", params, signal);
}

export function getOptionsRadarDepth(
  params: RadarDepthParams,
  signal?: AbortSignal
): Promise<RadarDepthResponse> {
  const sanitizedParams: RadarDepthParams = {
    ...params,
    order_qty: params.order_qty != null && params.order_qty > 0 ? params.order_qty : undefined
  };
  return fetchOptionsRadar("depth", sanitizedParams, signal);
}

export function scanOptionsRadarCrossArb(
  params: CrossArbParams = {},
  signal?: AbortSignal
): Promise<CrossArbResponse> {
  return fetchOptionsRadar("arb/cross-exchange", params, signal);
}

export function scanOptionsRadarParityArb(
  params: ParityArbParams = {},
  signal?: AbortSignal
): Promise<ParityArbResponse> {
  return fetchOptionsRadar("arb/parity-perp", params, signal);
}

export function scanOptionsRadarCalendarArb(
  params: CalendarArbParams = {},
  signal?: AbortSignal
): Promise<CalendarArbResponse> {
  return fetchOptionsRadar("arb/calendar", params, signal);
}
