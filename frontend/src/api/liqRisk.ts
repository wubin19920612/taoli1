import { sessionFetch } from "./auth";

export type LiqRiskSeverity = "safe" | "warn" | "danger" | "critical" | "unknown";

export interface LiqRiskMonitorConfig {
  enabled: boolean;
  muted_until: string | null;
  theoretical_push_enabled: boolean;
  mmr_p1_pct: number;
  mmr_p0_pct: number;
  mmr_critical_pct: number;
  liq_dist_p1_pct: number;
  liq_dist_p0_pct: number;
  liq_dist_critical_pct: number;
  gc_scenario_a_p1_pct: number;
  gc_scenario_a_p0_pct: number;
  gc_scenario_a_critical_pct: number;
  gc_spread_p1_pct: number;
  gc_spread_p0_pct: number;
}

export interface LiqRiskConfigUpdateRequest {
  enabled?: boolean;
  mute_hours?: number;
  theoretical_push_enabled?: boolean;
  mmr_p1_pct?: number;
  mmr_p0_pct?: number;
  mmr_critical_pct?: number;
  liq_dist_p1_pct?: number;
  liq_dist_p0_pct?: number;
  liq_dist_critical_pct?: number;
  gc_scenario_a_p1_pct?: number;
  gc_scenario_a_p0_pct?: number;
  gc_scenario_a_critical_pct?: number;
  gc_spread_p1_pct?: number;
  gc_spread_p0_pct?: number;
}

export interface LiqStressView {
  cross_equity_usd: number;
  cross_mm_usd: number;
  isolated_reserve_usd: number;
  long_notional_usd: number;
  short_notional_usd: number;
  non_stable_net_usd: number;
  net_exposure_usd: number;
  exposure_direction: "balanced_or_short" | "net_long" | "critical_boundary" | "breached" | "empty";
  scenario_a_up_pct: number | null;
  scenario_a_up_label: string;
  scenario_a_down_pct: number | null;
  scenario_b_account_spread_pct: number | null;
  weighted_short_mmr_pct: number;
  effective_one_side_notional_usd: number;
  has_unpriced_non_stable: boolean;
  has_liabilities: boolean;
  caveat_note: string;
}

export interface AccountMarginView {
  connection_id: string;
  exchange: string;
  account_label: string;
  dex: string | null;
  account_mode: string;
  equity_usd: number | null;
  cross_equity_usd: number | null;
  maintenance_margin_usd: number | null;
  cross_mm_usd: number | null;
  mmr_usage_pct: number | null;
  isolated_reserve_usd: number;
  non_stable_net_usd: number;
  has_unpriced_non_stable: boolean;
  has_liabilities: boolean;
  status: string;
  stale: boolean;
  age_seconds: number | null;
  error_message: string;
  position_count: number;
  risk_level: LiqRiskSeverity;
  stress: LiqStressView | null;
  fetched_at: string | null;
}

export interface VenuePositionRiskView {
  connection_id: string;
  exchange: string;
  sub_exchange: string;
  account_label: string;
  raw_symbol: string;
  canonical_base: string;
  multiplier: number;
  dex: string | null;
  side: "long" | "short";
  margin_mode: "cross" | "isolated";
  qty: number;
  entry_price: number | null;
  mark_price: number | null;
  notional_usd: number | null;
  unrealized_pnl_usd: number | null;
  leverage: number | null;
  liq_price: number | null;
  liq_dist_pct: number | null;
  position_mm_usd: number | null;
  position_mmr_pct: number | null;
  account_mmr_pct: number | null;
  risk_level: LiqRiskSeverity;
  stale: boolean;
}

export interface SpotExitLimitRiskView {
  key: string;
  exchange: string;
  raw_symbol: string;
  canonical_base: string;
  close_side: "sell" | "buy";
  source_kind: "astro_card" | "account_balance" | "both";
  related_label: string;
  holding_usd: number | null;
  reference_price: number | null;
  limit_price: number | null;
  headroom_pct: number | null;
  compliant_depth_usdt: number | null;
  min_required_depth_usdt: number | null;
  risk_level: LiqRiskSeverity;
  reason: string;
  updated_at: string | null;
}

export interface LiqRiskSummaryView {
  has_configured_accounts: boolean;
  account_count: number;
  total_positions: number;
  stale_count: number;
  spot_exit_risk_count?: number;
  highest_level: LiqRiskSeverity;
  gc_account: AccountMarginView | null;
  worst_other_account: AccountMarginView | null;
  worst_position: VenuePositionRiskView | null;
}

export interface LiqRiskOverviewResponse {
  enabled: boolean;
  is_muted: boolean;
  muted_until: string | null;
  config: LiqRiskMonitorConfig;
  summary: LiqRiskSummaryView;
  accounts: AccountMarginView[];
  risky_positions: VenuePositionRiskView[];
  spot_exit_risks?: SpotExitLimitRiskView[];
  updated_at: string;
}

async function parseLiqJson<T>(res: Response): Promise<T> {
  const text = await res.text();
  let data: Record<string, unknown> | null = null;
  if (text) {
    try {
      data = JSON.parse(text) as Record<string, unknown>;
    } catch {
      data = null;
    }
  }
  if (!res.ok) {
    const detail =
      (typeof data?.detail === "string" && data.detail) ||
      `请求失败（HTTP ${res.status}）`;
    throw new Error(detail);
  }
  return (data ?? {}) as T;
}

export async function fetchLiqRiskOverview(options?: {
  refresh?: boolean;
}): Promise<LiqRiskOverviewResponse> {
  const qs = options?.refresh ? "?refresh=true" : "";
  const res = await sessionFetch(`/api/liq-risk/overview${qs}`);
  return parseLiqJson<LiqRiskOverviewResponse>(res);
}

export async function updateLiqRiskConfig(
  payload: LiqRiskConfigUpdateRequest
): Promise<LiqRiskOverviewResponse> {
  const res = await sessionFetch("/api/liq-risk/config", {
    method: "PUT",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
  });
  return parseLiqJson<LiqRiskOverviewResponse>(res);
}
