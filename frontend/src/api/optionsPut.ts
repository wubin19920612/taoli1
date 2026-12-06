import { sessionFetch } from "./auth";
import { ApiError } from "./client";

export type OptionsPutBasis = "bid" | "mid" | "mark";
export type OptionsPutExpiryKind = "daily" | "weekly" | "monthly" | "quarterly";
export type OptionsPutPyramidMode = "same_expiry" | "staggered_expiry";

export interface OptionsPutScanParams {
  exchange?: string;
  underlying?: string;
  price_basis?: OptionsPutBasis;
  target_buy_price?: number | null;
  capital_usdt?: number;
  min_dte_days?: number;
  max_dte_days?: number;
  only_major_expiries?: boolean;
  max_spread_pct?: number;
  min_premium_usdt?: number;
  min_abs_delta?: number;
  max_abs_delta?: number;
  otm_only?: boolean;
  fee_rate?: number;
  fee_cap_ratio?: number;
  pyramid_enabled?: boolean;
  pyramid_mode?: OptionsPutPyramidMode;
  pyramid_weights?: string;
  force?: boolean;
}

export interface ExpiryMetrics {
  expiry_date: string;
  expiry_ms: number;
  expiry_type: OptionsPutExpiryKind;
  is_major_expiry: boolean;
  dte_days: number;
  atm_iv: number | null;
  put_25d_iv: number | null;
  term_spread_vs_30d: number | null;
  structure_signal: "backwardation" | "contango" | "flat" | null;
}

export interface MatrixCell {
  symbol: string;
  net_apr_pct: number | null;
  daily_yield_per_contract: number | null;
  capital_daily_yield_usdt: number | null;
  mark_iv: number | null;
  skew_abs: number | null;
  net_breakeven: number | null;
  safety_cushion_pct: number | null;
  spread_pct: number | null;
  abs_delta: number | null;
  score: number;
  meets_filter: boolean;
  meets_target_price: boolean;
}

export interface PutContract extends MatrixCell {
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
  bid: number | null;
  ask: number | null;
  mid: number | null;
  mark: number | null;
  last: number | null;
  premium: number | null;
  bid_iv: number | null;
  ask_iv: number | null;
  atm_iv: number | null;
  bid_skew_abs: number | null;
  skew_ratio: number | null;
  term_spread_vs_30d: number | null;
  delta: number | null;
  theta: number | null;
  gamma: number | null;
  vega: number | null;
  volume: number | null;
  amount: number | null;
  trade_count: number | null;
  open_interest: number | null;
  open_interest_usd: number | null;
  collateral_per_contract: number;
  sell_qty: number;
  collateral_used_usdt: number;
  idle_usdt: number;
  fee_per_contract: number | null;
  fee_cap_applied: boolean | null;
  fee_drag_pct: number | null;
  net_premium_per_contract: number | null;
  gross_period_roi_pct: number | null;
  net_period_roi_pct: number | null;
  gross_apr_pct: number | null;
  total_net_premium_usdt: number | null;
  gross_breakeven: number | null;
  otm_pct: number;
  bid_vs_mark_pct: number | null;
  suggested_limit_price: number | null;
  score_components: Record<string, number>;
  flags: string[];
  dual_invest_apr_pct: number | null;
}

export interface Recommendation {
  contract: PutContract | null;
  fallback_contract: PutContract | null;
  note: string;
}

export interface StrikeMatrix {
  expiries: string[];
  strikes: string[];
  cells: Record<string, MatrixCell>;
}

export interface PyramidLayer {
  symbol: string;
  expiry_date: string;
  strike: number;
  unit: number;
  budget_usdt: number;
  sell_qty: number;
  collateral_used_usdt: number;
  total_net_premium_usdt: number;
  capital_daily_yield_usdt: number;
}

export interface PyramidPlan {
  mode: string;
  layers: PyramidLayer[];
  collateral_used_usdt: number;
  idle_usdt: number;
  total_net_premium_usdt: number;
  capital_daily_yield_usdt: number;
  notes: string[];
}

export interface OptionsPutScanResponse {
  exchange: string;
  underlying: string;
  as_of_ms: number;
  index_time_ms: number | null;
  index_price: number;
  price_basis: OptionsPutBasis;
  stale: boolean;
  partial_warnings: string[];
  anchor_30d_atm_iv: number | null;
  term_structure: ExpiryMetrics[];
  contracts: PutContract[];
  recommendations: Record<string, Recommendation>;
  matrix: StrikeMatrix;
  pyramid: PyramidPlan | null;
}

export interface OptionsPutDepthParams {
  symbol: string;
  exchange?: string;
  underlying?: string;
  limit?: 10 | 20 | 50 | 100;
  sell_qty?: number | null;
}

export interface OptionsOrderBookResponse {
  exchange: string;
  underlying: string;
  symbol: string;
  as_of_ms: number;
  bids: [price: number, quantity: number][];
  asks: [price: number, quantity: number][];
  sell_qty: number | null;
  fillable_at_bid1: boolean | null;
  filled_qty: number | null;
  estimated_fill_vwap: number | null;
  depth_coverage_ratio: number | null;
}

async function fetchOptionsPut<T>(path: "scan" | "depth", params: object, signal?: AbortSignal): Promise<T> {
  const query = new URLSearchParams();
  for (const [key, value] of Object.entries(params)) {
    if (value != null) query.set(key, String(value));
  }
  const response = await sessionFetch(`/api/options/put/${path}?${query}`, { signal });
  if (!response.ok) {
    const body: { detail?: unknown } | null = await response.json().catch(() => null);
    const message = response.status === 401 ? "登录已失效，请重新登录。" : `期权行情请求失败（HTTP ${response.status}）`;
    throw new ApiError(typeof body?.detail === "string" ? body.detail : message, response.status);
  }
  return response.json() as Promise<T>;
}

export function scanOptionsPut(params: OptionsPutScanParams = {}, signal?: AbortSignal): Promise<OptionsPutScanResponse> {
  return fetchOptionsPut("scan", params, signal);
}

export function getOptionsPutDepth(params: OptionsPutDepthParams, signal?: AbortSignal): Promise<OptionsOrderBookResponse> {
  return fetchOptionsPut("depth", params, signal);
}
