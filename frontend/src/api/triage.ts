import { sessionFetch } from "./auth";
import type { WebAstroCard, WebAstroSwitchStatus } from "./astroCards";
import { ApiError } from "./client";
import type { MarketType } from "./types";

const API_BASE = "/api";

export type TriageStrategyType = "SPREAD_REVERSION" | "FUNDING_CARRY" | "EVENT_DRIVEN";
export type TriageStrategyIntent = "SPREAD_REVERSION" | "REVERSE_FUNDING_CAPTURE";
export type TriagePairType = "FF" | "SF" | "FR";
export type TriageCardVariant = "non_gc" | "gc";
export type TriageSectionStatus = "ok" | "degraded" | "unavailable";
export type TriageVerdictLevel = "GREEN_FOCUS" | "AMBER_CAUTION" | "RED_BLOCKED";
export type TriageDraftAction = "CREATE_PAUSED" | "UPDATE_PAUSED_EMPTY" | "BLOCKED_ACTIVE_OR_HOLDING";

export interface TriageRedFlag {
  code: string;
  severity: "hard" | "warning" | string;
  title: string;
  detail: string;
  venue?: string;
}

export interface EventIntelHealth {
  configured: boolean;
  available?: boolean;
  stale: boolean;
  age_seconds?: number | null;
  stale_age_seconds?: number | null;
  stale_reason?: string;
  writer_healthy?: boolean;
  error?: string;
}

export interface TriageSignalRoute {
  symbol: string;
  pair_type: string;
  buy_exchange: string;
  buy_market_type: MarketType | string;
  buy_raw_symbol?: string | null;
  buy_hl_dex?: string | null;
  sell_exchange: string;
  sell_market_type: MarketType | string;
  sell_raw_symbol?: string | null;
  sell_hl_dex?: string | null;
}

export interface TriageSoftDefect {
  code: string;
  severity: "major" | "minor" | string;
  label: string;
  detail?: string;
}

export interface TriageAltRoute {
  signal_key?: string;
  symbol?: string;
  pair_type?: string;
  strategy_type?: string;
  trigger_mode?: string | null;
  buy_exchange: string;
  buy_market_type: MarketType | string;
  buy_raw_symbol?: string | null;
  buy_hl_dex?: string | null;
  sell_exchange: string;
  sell_market_type: MarketType | string;
  sell_raw_symbol?: string | null;
  sell_hl_dex?: string | null;
  executable_open_pct?: number | null;
  net_edge_pct?: number | null;
  expected_4h_net_funding_pct?: number | null;
  v_star?: number | null;
  max_positive_edge_usdt?: number | null;
  score?: number | null;
  pareto_uncertain?: boolean;
  style_tag?: string | null;
  cap_summary?: string | null;
}

export interface TriageSignalItem {
  signal_id: string;
  signal_key: string;
  strategy_type: TriageStrategyType | string;
  tier?: "ACTIONABLE" | "WATCH" | string;
  queue_tier?: "S" | "J" | "O" | string;
  group_key?: string | null;
  wave_id?: string | null;
  family?: string | null;
  h_star?: string | null;
  v_star?: number | null;
  defects?: TriageSoftDefect[];
  frontier?: Array<Record<string, unknown>>;
  watched?: boolean;
  symbol: string;
  pair_type: string;
  route: TriageSignalRoute;
  metrics: Record<string, unknown>;
  red_flags: TriageRedFlag[];
  score: number;
  status?: string;
  delivery_state?: string;
  source_version?: number;
  expires_at_ms: number;
  dismiss_reason?: string;
  created_at_ms: number;
  updated_at_ms?: number;
  pinned?: boolean;
  pinned_at_ms?: number;
  pinned_source?: "actionable" | "watch" | "offline" | string;
  route_key?: string;
  structural_cracks?: AmbushCrackView[] | null;
  engine_version?: "legacy" | "v2.3" | string;
  params_hash?: string | null;
  sub_track?: string | null;
  sub_track_badge?: string | null;
}

export interface HuiceV23RejectItem {
  code: string;
  label: string;
  detail: string;
}

export interface HuiceV23RouteMeta extends TriageSignalRoute {
  buy_quote?: string | null;
  sell_quote?: string | null;
}

export interface HuiceV23EvalDetail {
  engine_version: string;
  params_hash: string;
  route_key?: string;
  symbol?: string;
  base_canon?: string;
  pair_type?: string;
  route?: HuiceV23RouteMeta;
  passed?: boolean;
  tier: string;
  sub_track?: string;
  sub_track_badge?: string;
  trigger_mode?: string;
  recalled_by?: string | null;
  v_star: number | null;
  h_star?: string;
  hold_min?: number;
  policy_tier?: string;
  policy_label?: string;
  regime?: string;
  eta_prod?: number;
  open_spread_pct?: number;
  close_spread_pct?: number;
  carry_8h_bp?: number;
  buy_premium_pct?: number | null;
  sell_premium_pct?: number | null;
  premium_diff_pct?: number | null;
  buy_funding_rate_pct?: number | null;
  buy_funding_interval_hours?: number | null;
  buy_funding_cap_pct?: number | null;
  buy_funding_floor_pct?: number | null;
  sell_funding_rate_pct?: number | null;
  sell_funding_interval_hours?: number | null;
  sell_funding_cap_pct?: number | null;
  sell_funding_floor_pct?: number | null;
  funding_diff_pct?: number | null;
  min_vol_24h_usdt?: number | null;
  max_bbo_bp?: number;
  eff_cost_pct?: number;
  exec_mode?: string;
  maker_exchange?: string | null;
  taker_exchange?: string | null;
  limit_pricing?: string;
  maker_ttl_sec?: number;
  leverage_int?: number;
  effective_leverage?: number;
  notional_scale?: number;
  tranche_weights?: number[];
  step_close?: unknown[];
  preset_card_id?: string;
  preset_name?: string;
  session?: string;
  settle_tier?: string;
  session_size_mult?: number;
  aftershock_guard_anchor?: string;
  minutes_to_settle?: number | null;
  tradfi_offhours?: boolean;
  tradfi_session_reason?: string | null;
  reset_blackout?: boolean;
  reset_blackout_reason?: string | null;
  soft_warnings?: HuiceV23RejectItem[];
  reasons?: string[];
  rejects: HuiceV23RejectItem[];
}

export interface HuiceV23LegacySummary {
  engine_version: string;
  params_hash: string;
  signal_id?: string | null;
  legacy_queue: "actionable" | "watch" | string;
  tier: string;
  strategy_type: string;
  trigger_mode: string;
  v_star: number | null;
  h_star: string;
  open_spread_pct: number | null;
  score: number | null;
  exec_mode: string;
  leverage: number | null;
  tranches: number | string;
}

export interface HuiceV23BlockedRow {
  comparison_type: "legacy_only_blocked";
  route_key: string;
  symbol: string;
  pair_type: string;
  route: HuiceV23RouteMeta;
  legacy: HuiceV23LegacySummary;
  v23: HuiceV23EvalDetail;
  reject_codes: string[];
  reject_badges: string[];
}

export interface HuiceV23MatchedRow {
  comparison_type: "both_matched";
  route_key: string;
  symbol: string;
  pair_type: string;
  route: HuiceV23RouteMeta;
  legacy: HuiceV23LegacySummary;
  v23: HuiceV23EvalDetail;
  deltas: {
    v_star_delta_pct: number | null;
    exec_mode_changed: boolean;
    horizon_changed: boolean;
    leverage_changed: boolean;
  };
}

export interface HuiceV23AddedRow {
  comparison_type: "v23_only_added";
  shadow_badge: string;
  route_key: string;
  symbol: string;
  pair_type: string;
  route: HuiceV23RouteMeta;
  v23: HuiceV23EvalDetail;
}

export interface HuiceV23ShadowSummary {
  mode: "off" | "shadow" | "active" | string;
  legacy_engine_version: string;
  legacy_params_hash: string;
  v23_engine_version: string;
  v23_params_hash: string;
  frozen_policy_sha256?: string;
  lpp_takeover_window_hours?: number;
  evaluated_at_ms: number;
  tick_count: number;
  session: string;
  settle_tier: string;
  blackout_active: boolean;
  blackout_reason: string | null;
  legacy_actionable_count: number;
  legacy_watch_count: number;
  v23_total_count: number;
  legacy_only_blocked_count: number;
  both_matched_count: number;
  v23_only_added_count: number;
  by_sub_track: Record<string, number>;
  by_reject_code: Record<string, number>;
  markets_seen: number;
  opps_seen: number;
  bybit_perp_count: number;
  binance_usdc_count: number;
  lighter_count: number;
}

export interface HuiceV23ShadowComparison {
  enabled: boolean;
  mode: "off" | "shadow" | "active" | string;
  summary: HuiceV23ShadowSummary;
  legacy_only_blocked: HuiceV23BlockedRow[];
  both_matched: HuiceV23MatchedRow[];
  v23_only_added: HuiceV23AddedRow[];
}

export interface TriageSignalsResponse {
  generated_at_ms: number;
  event_intel_health: EventIntelHealth;
  actionable: TriageSignalItem[];
  watch: TriageSignalItem[];
  pinned?: TriageSignalItem[];
  watched_symbols?: string[];
  disfavored_exchanges?: string[];
  alias_groups?: string[][];
  huice_v23_mode?: "off" | "shadow" | "active" | string;
  huice_v23_shadow?: HuiceV23ShadowComparison | null;
  ambush_summary?: { count: number } | null;
}

export interface TriagePinnedRoutePayload {
  route_key?: string | null;
  symbol: string;
  pair_type: string;
  buy_exchange: string;
  buy_market_type: string;
  buy_raw_symbol?: string | null;
  buy_hl_dex?: string | null;
  sell_exchange: string;
  sell_market_type: string;
  sell_raw_symbol?: string | null;
  sell_hl_dex?: string | null;
}

export interface TriagePinnedRouteItem extends TriagePinnedRoutePayload {
  route_key: string;
  pinned_at_ms: number;
}

export interface TriagePinnedRouteResponse {
  ok: boolean;
  route_key: string;
  pinned: boolean;
  changed: boolean;
  pinned_routes: TriagePinnedRouteItem[];
  count: number;
  max_count: number;
}

export interface TriageDepthTier {
  notional_usdt: number;
  buy_filled_usdt: number;
  sell_filled_usdt: number;
  fully_filled: boolean;
  buy_vwap: number | null;
  sell_vwap: number | null;
  executable_open_pct: number | null;
  slippage_loss_pct: number | null;
  cost_pct: number;
  funding_edge_pct: number;
  spread_net_edge_pct?: number | null;
  net_edge_pct: number | null;
}

export interface TriageDepthBlock {
  status: TriageSectionStatus;
  fetched_at_ms: number;
  error: string;
  top_open_pct?: number | null;
  funding_label?: string;
  buy_depth_usdt: number | null;
  sell_depth_usdt: number | null;
  min_depth_usdt: number | null;
  buy_book_age_ms: number | null;
  sell_book_age_ms: number | null;
  max_positive_edge_usdt: number;
  tiers: TriageDepthTier[];
}

export interface TriageLegIntervalTransition {
  exchange: string;
  symbol: string;
  raw_symbol: string;
  current_interval_hours: number;
  phase:
    | "STABLE"
    | "ESCALATING"
    | "JUST_ESCALATED"
    | "CAP_EXPANDED"
    | "REVERTING"
    | "JUST_REVERTED"
    | "STUCK_1H_LAG_BN"
    | string;
  urgency: string;
  confidence: string;
  rule_family: string;
  default_interval_hours?: number | null;
  default_interval_assumed?: boolean;
  target_interval_hours?: number | null;
  previous_interval_hours?: number | null;
  previous_cap_pct?: number | null;
  current_cap_pct?: number | null;
  settled_streak?: number | null;
  required_streak?: number | null;
  current_bar_qualifies?: boolean | null;
  window_qualified_hours?: number | null;
  window_required_hours?: number | null;
  earliest_switch_at_ms?: number | null;
  earliest_switch_cst?: string | null;
  switch_overdue?: boolean;
  confirmed_at_ms?: number | null;
  age_minutes?: number | null;
  dominant_fast_polarity?: number;
  anchor_exchange?: string | null;
  anchor_interval_hours?: number | null;
  anchor_streak?: number | null;
  is_tradfi?: boolean;
  history_ready?: boolean;
  badge_text: string;
  badge_tone: string;
  detail_text: string;
}

export interface TriageRegimeLegState {
  exchange: string;
  market_type: string;
  premium_pct: number | null;
  raw_premium_pct?: number | null;
  premium_source: string;
  premium_peak_60m_pct: number | null;
  raw_funding_rate_pct: number | null;
  effective_funding_rate_pct: number | null;
  interval_hours: number | null;
  minutes_to_settlement: number | null;
  cap_pct: number | null;
  floor_pct: number | null;
  is_capped: boolean;
  cap_source: string;
  reset_suspected: boolean;
  interval_changed_from?: number | null;
  interval_transition?: TriageLegIntervalTransition | null;
  premium_delta_15m_pct?: number | null;
  premium_delta_span_min?: number | null;
  index_price?: number | null;
}

export interface TriageFundingRuleChangeItem {
  exchange: string;
  symbol: string;
  title: string;
  published_at: string;
  url: string;
  on_route_leg: boolean;
}

export interface TriageRegimeAnalysis {
  code: string;
  label: string;
  direction_advice: string;
  confidence: string;
  headline: string;
  reasons: string[];
  rule_change_active: boolean;
  funding_rule_changes: TriageFundingRuleChangeItem[];
  buy_leg: TriageRegimeLegState;
  sell_leg: TriageRegimeLegState;
  premium_gap_pct: number | null;
  premium_trend: string;
  spot_spread_pct: number | null;
  futures_minus_spot_basis_pct: number | null;
  interval_mismatch: string | null;
  hourly_net_funding_pct: number | null;
  expected_1h_net_funding_pct: number | null;
  expected_4h_net_funding_pct: number | null;
  expected_8h_net_funding_pct: number | null;
  ladder_funding_override_pct: number | null;
  ladder_funding_label: string;
  below_baseline_p50: boolean;
  structural_high_p50: boolean;
  interval_transition_signal?: string | null;
}

export interface VenueAnchorEntry {
  exchange: string;
  market_type: string;
  raw_symbol?: string | null;
  dex?: string | null;
  bid: number;
  ask: number;
  mid: number;
  index_price?: number | null;
  premium_pct?: number | null;
  age_ms: number;
  is_buy_leg: boolean;
  is_sell_leg: boolean;
  excluded_from_anchor: boolean;
  dev_from_median_bps?: number;
  dev_from_median_pct?: number | null;
  index_dev_from_median_pct?: number | null;
}

export interface TriageVenueAnchorBlock {
  status: TriageSectionStatus;
  fetched_at_ms: number;
  healthy_venue_count: number;
  reference_median_price: number | null;
  outlier_leg: "buy" | "sell" | "both" | "none" | "unknown" | string;
  buy_dev_bps: number | null;
  sell_dev_bps: number | null;
  index_median_price?: number | null;
  index_max_gap_pct?: number | null;
  buy_index_price?: number | null;
  sell_index_price?: number | null;
  buy_sell_index_diff_pct?: number | null;
  ladder: VenueAnchorEntry[];
}

export interface TriageBaselineStats {
  sample_count: number;
  span_minutes: number;
  p10: number | null;
  p50: number | null;
  p90: number | null;
  min: number | null;
  max: number | null;
  current_percentile: number | null;
  delta_from_p50_pct: number | null;
  new_listing_no_baseline: boolean;
}

export interface TriageSpreadHistoryBlock {
  status: TriageSectionStatus;
  fetched_at_ms: number;
  source: string;
  hours: number;
  points: Array<[number, number]>;
  stats?: {
    sample_count?: number;
    p10?: number | null;
    p25?: number | null;
    p50?: number | null;
    p75?: number | null;
    p90?: number | null;
    p95?: number | null;
    min?: number | null;
    max?: number | null;
    current_percentile?: number | null;
  };
  baseline?: TriageBaselineStats;
  error?: string;
}

export interface TriageImmediateSettlement {
  ok: boolean;
  next_settlement_time: string | null;
  minutes_to_settlement: number | null;
  immediate_net_cashflow_pct: number | null;
  long_settles_next: boolean;
  short_settles_next: boolean;
  conservative_expected_pnl_pct: number | null;
  reason: string;
}

export interface TriageAnnouncementItem {
  source: string;
  exchange: string;
  title: string;
  published_at: string | null;
}

export interface TriageDividendNotice {
  source: string;
  exchange: string;
  exchange_label?: string;
  base_symbol: string;
  title: string;
  published_at: string;
  ex_date: string | null;
  ex_date_iso?: string | null;
  amount_per_share: number | null;
  url?: string;
  detail?: string;
}

export interface TriageDividendLegComparison {
  buy_venue_label: string;
  buy_rule: string;
  buy_note: string;
  sell_venue_label: string;
  sell_rule: string;
  sell_note: string;
  asymmetric: boolean;
  impact: string;
}

export interface TriageDividendGuard {
  triggered: boolean;
  code: string;
  label: string;
  severity: string;
  summary: string;
  notices: TriageDividendNotice[];
  leg_comparison: TriageDividendLegComparison;
  estimated_yield_pct: number | null;
  net_spread_after_dividend_pct: number | null;
  suspect_evidence?: {
    non_comp_venue: string;
    non_comp_premium_pct: number;
    premium_gap_pct: number;
    funding_capped_hits: string[];
    param_event_count: number;
  } | null;
  param_events?: Array<Record<string, unknown>>;
}

export interface TriageEventIntelContext {
  symbol?: string;
  configured?: boolean;
  available?: boolean;
  stale: boolean;
  age_seconds?: number | null;
  stale_age_seconds?: number | null;
  stale_reason?: string;
  writer_healthy?: boolean;
  downgrade_to_watch: boolean;
  red_flags: TriageRedFlag[];
  active_events: Array<Record<string, unknown>>;
}

export interface TriageFundingAndEventsBlock {
  status: TriageSectionStatus;
  fetched_at_ms: number;
  buy_funding_rate_pct: number | null;
  sell_funding_rate_pct: number | null;
  buy_next_funding_pct: number | null;
  sell_next_funding_pct: number | null;
  buy_interval_hours: number | null;
  sell_interval_hours: number | null;
  current_cycle_edge_pct: number | null;
  next_cycle_edge_pct: number | null;
  immediate_settlement: TriageImmediateSettlement | null;
  event_intel: TriageEventIntelContext;
  dividend_guard?: TriageDividendGuard | null;
  recent_announcements: TriageAnnouncementItem[];
  news_status: TriageSectionStatus;
  news_error: string;
}

export interface RecommendedGlobalDefaults {
  max_trade_usdt: number;
  min_notional: number;
  max_notional: number;
  leverage: number;
  exchange_max_leverage?: number | null;
  card_variant: TriageCardVariant;
  normalized?: boolean;
}

export interface RecommendedAstroParams {
  strategy_type: string;
  strategy_intent: TriageStrategyIntent;
  pair_type: TriagePairType;
  pair_name: string;
  card_variant: TriageCardVariant;
  available_variants: TriageCardVariant[];
  open_spread_pct: number;
  close_spread_pct: number;
  disable_close: boolean;
  max_trade_usdt: number;
  min_notional: number;
  max_notional: number;
  leverage: number;
  regression_value: string;
  can_create_paused: boolean;
  rationale: string[];
  warnings: string[];
  global_defaults?: RecommendedGlobalDefaults;
  equilibrium_open_pct?: number | null;
  equilibrium_close_pct?: number | null;
}

export type TriageEquilibriumActionZone = "ENTER_NOW" | "WAIT_FOR_EQUILIBRIUM" | "UNATTRACTIVE";
export type TriageEquilibriumDirectionVerdict =
  | "CURRENT_BETTER"
  | "REVERSE_BETTER"
  | "BOTH_VIABLE"
  | "NEITHER_ATTRACTIVE";

export interface TriageEquilibriumLegFunding {
  exchange: string;
  market_type: string;
  side: "long" | "short" | string;
  interval_hours: number | null;
  next_settlement_ms: number | null;
  minutes_to_settlement: number | null;
  progress_ratio: number;
  reported_rate_pct: number | null;
  projected_current_rate_pct: number;
  steady_rate_pct: number;
  premium_index_pct: number | null;
  premium_source: string;
  cap_pct: number | null;
  floor_pct: number | null;
  cap_source: string;
  formula_family: string;
  current_locked: boolean;
  twap_ramping_warning: boolean;
  offhours_half_premium: boolean;
  near_cap_squeeze: boolean;
  interval_rebound_warning: boolean;
  notional_weight: number;
  index_price?: number | null;
  mark_price?: number | null;
}

export interface TriageEquilibriumTimelineEvent {
  offset_minutes: number;
  at_ms: number;
  buy_leg_settled: boolean;
  sell_leg_settled: boolean;
  buy_leg_rate_pct: number | null;
  sell_leg_rate_pct: number | null;
  buy_leg_cf_pct: number;
  sell_leg_cf_pct: number;
  net_cf_pct: number;
  cumulative_net_cf_pct: number;
}

export interface TriageEquilibriumHorizon {
  key: string;
  label: string;
  hold_minutes: number;
  net_funding_cf_pct: number;
  breakeven_open_pct: number;
}

export interface TriageEquilibriumPreset {
  key: "PRE_SETTLEMENT_SCALP" | "BALANCED" | "CONSERVATIVE" | string;
  label: string;
  target_rr: number | null;
  open_spread_pct: number;
  close_spread_pct: number;
  disable_close: boolean;
  strategy_intent: TriageStrategyIntent;
  breakeven_open_pct: number;
  cross_settlement_breakeven_pct: number;
  expected_reward_pct: number;
  risk_budget_pct: number;
  rr_ratio: number | null;
  allow_one_click: boolean;
  disabled_reason: string;
  requires_manual_close_ack: boolean;
  manual_close_deadline_ms: number | null;
  manual_close_deadline_text: string;
  note: string;
}

export interface TriageEquilibriumReverseTarget {
  symbol: string;
  pair_type: string;
  buy_exchange: string;
  buy_market_type: string;
  buy_raw_symbol?: string | null;
  buy_hl_dex?: string | null;
  sell_exchange: string;
  sell_market_type: string;
  sell_raw_symbol?: string | null;
  sell_hl_dex?: string | null;
  strategy_type: string;
}

export interface TriageEquilibriumReverseEval {
  status: string;
  can_recommend: boolean;
  label: string;
  live_reverse_open_pct: number | null;
  hold_minutes: number | null;
  projected_1h_cf_pct?: number | null;
  projected_funding_cf_pct: number | null;
  trade_cost_pct?: number | null;
  reverse_open_slippage_pct?: number | null;
  reverse_min_depth_usdt?: number | null;
  reward_pct: number | null;
  risk_pct: number | null;
  rr_ratio: number | null;
  reverse_target_query: TriageEquilibriumReverseTarget | null;
  warnings: string[];
}

export interface TriageEquilibriumPeerRow {
  is_current: boolean;
  symbol: string;
  buy_exchange: string;
  buy_market_type: string;
  buy_raw_symbol?: string | null;
  buy_hl_dex?: string | null;
  sell_exchange: string;
  sell_market_type: string;
  sell_raw_symbol?: string | null;
  sell_hl_dex?: string | null;
  buy_interval_hours?: number | null;
  sell_interval_hours?: number | null;
  live_open_pct: number;
  next_1h_funding_pct: number;
  aligned_funding_pct: number;
  aligned_hours: number;
  breakeven_pct: number;
  recommended_open_pct: number;
  current_rr: number | null;
  action_zone: TriageEquilibriumActionZone | string;
  twap_ramping_warning: boolean;
}

export interface TriageTransitionSwitchEvent {
  leg: "buy" | "sell" | string;
  exchange: string;
  from_hours: number | null;
  to_hours: number;
  switch_at_ms: number;
  phase: string;
}

export interface TriageTransitionComparison {
  has_material_change: boolean;
  impact: "adverse" | "favorable" | "mixed" | string;
  summary_zh: string;
  switch_events: TriageTransitionSwitchEvent[];
  static_4h_cf_pct: number;
  dynamic_4h_cf_pct: number;
  static_8h_cf_pct: number;
  dynamic_8h_cf_pct: number;
  static_be_pct: number;
  dynamic_be_pct: number;
  static_rr: number | null;
  dynamic_rr: number | null;
}

export type SpreadRationalityFundingRegime =
  | "TAILWIND"
  | "TURNING_TAILWIND"
  | "TURNING_HEADWIND"
  | "HEADWIND"
  | "NEUTRAL";

export type SpreadRationalityVerdictCode =
  | "DOUBLE_POSITIVE"
  | "TAILWIND"
  | "NEUTRAL_SAFE"
  | "BUFFER_AMPLE"
  | "BUFFER_MODERATE"
  | "BUFFER_THIN"
  | "BREAKEVEN_FIRST_SETTLE"
  | "NEGATIVE_NET_SPREAD"
  | "TARGET_CLOSE_REACHED"
  | "UNAVAILABLE";

export interface TriageSpreadRationality {
  status: "ok" | "unavailable";
  basis: "open_entry" | "holding_close";
  funding_regime: SpreadRationalityFundingRegime | string;
  projected_funding_rate_a: number | null;
  projected_funding_rate_b: number | null;
  steady_funding_rate_a: number | null;
  steady_funding_rate_b: number | null;
  projected_net_hourly_pct: number | null;
  steady_net_hourly_pct: number | null;
  funding_drift_warning: boolean;
  next_settlement_net_cf_pct: number | null;
  next_settlement_minutes: number | null;
  open_spread_pct: number | null;
  close_spread_pct: number | null;
  target_close_pct: number | null;
  book_width_pct: number;
  round_trip_fee_pct: number;
  net_tradable_spread_pct: number | null;
  holding_unrealized_loss: boolean;
  index_diff_pct: number | null;
  index_divergence_dir: "none" | "positive" | "negative" | "spot_basis" | string;
  pure_contract_net_spread_pct: number | null;
  runway_hours: number | null;
  runway_capped: boolean;
  runway_settlements: number | null;
  runway_pure_hours: number | null;
  runway_pure_capped: boolean;
  includes_interval_switch: boolean;
  interval_switch_note: string;
  verdict_code: SpreadRationalityVerdictCode | string;
  verdict_label: string;
  verdict_tone: "green" | "blue" | "orange" | "red" | "default" | string;
}

export interface TriageEquilibriumAnalysis {
  status: TriageSectionStatus;
  target_rr: number;
  allowed_target_rr?: number[];
  action_zone?: TriageEquilibriumActionZone | string;
  direction_verdict?: TriageEquilibriumDirectionVerdict | string;
  live_open_spread_pct?: number | null;
  live_close_spread_pct?: number | null;
  expected_exit_pct?: number | null;
  reversion_anchor_open_pct?: number | null;
  exit_book_width_pct?: number | null;
  breakeven_open_pct?: number | null;
  recommended_open_pct?: number | null;
  current_reward_pct?: number | null;
  current_risk_pct?: number | null;
  current_rr?: number | null;
  recommended_reward_pct?: number | null;
  recommended_risk_pct?: number | null;
  recommended_rr?: number | null;
  block_card_creation?: boolean;
  history_reliable?: boolean;
  history_confidence?: string;
  coverage_span_minutes?: number;
  bucket_count?: number;
  censored_below_pct?: number | null;
  historical_exceed_ratio_pct?: number | null;
  regime_shift?: string;
  expected_hold_minutes?: number;
  worst_hold_minutes?: number;
  cost_breakdown?: {
    round_trip_fee_pct: number;
    open_slippage_pct: number;
    close_slippage_pct: number;
    total_trade_cost_pct: number;
    expected_funding_cost_pct: number;
    overrun_funding_risk_pct: number;
    tail_risk_pct: number;
  };
  buy_leg_funding?: TriageEquilibriumLegFunding;
  sell_leg_funding?: TriageEquilibriumLegFunding;
  funding_timeline?: TriageEquilibriumTimelineEvent[];
  horizon_summaries?: TriageEquilibriumHorizon[];
  presets?: TriageEquilibriumPreset[];
  reverse_evaluation?: TriageEquilibriumReverseEval;
  peer_comparison?: TriageEquilibriumPeerRow[];
  transition_comparison?: TriageTransitionComparison | null;
  spread_rationality?: TriageSpreadRationality | null;
  warnings?: string[];
  rationale?: string[];
  error?: string;
}

export interface AstroExistingCardBrief {
  id?: string | null;
  name?: string | null;
  type?: string | null;
  buyEx?: string | null;
  sellEx?: string | null;
  status?: boolean;
  disableOpen?: boolean;
  disableClose?: boolean;
  openPosition?: string | number | null;
  closePosition?: string | number | null;
  aExPosition?: string | number | null;
  bExPosition?: string | number | null;
  web_card?: WebAstroCard | null;
}

export interface AstroConflictPreview {
  action: TriageDraftAction;
  existing_card_id: string | null;
  existing_card_name: string | null;
  reason: string;
}

export interface TriageAstroContextBlock {
  status: TriageSectionStatus;
  fetched_at_ms: number;
  error: string;
  same_symbol_cards: AstroExistingCardBrief[];
  conflict_preview: AstroConflictPreview | null;
  recommended_params: RecommendedAstroParams | null;
  web_control_switch?: WebAstroSwitchStatus | null;
}

export interface TriageOpenGateLevelPreview {
  price: number;
  size: number;
  notional_usdt: number;
  compliant: boolean;
}

export interface TriageOpenGateLeg {
  exchange: string;
  market_type: string;
  raw_symbol: string;
  side: "buy" | "sell";
  state: "available" | "tight" | "blocked" | "unknown";
  reason_code: string;
  title: string;
  detail: string;
  reference_price: number | null;
  limit_price: number | null;
  headroom_pct: number | null;
  oi_ratio_pct: number | null;
  is_reduce_only_only: boolean;
  authoritative: boolean;
  source: string;
  compliant_depth_usdt?: number | null;
  compliant_base_qty?: number | null;
  near_raw_depth_usdt?: number | null;
  near_compliant_depth_usdt?: number | null;
  blocked_levels_count?: number | null;
  total_levels_count?: number | null;
  levels_preview?: TriageOpenGateLevelPreview[];
}

export interface TriageOpenGateBlock {
  status: TriageSectionStatus;
  fetched_at_ms: number;
  error: string;
  blocked: boolean;
  spot_exit_blocked?: boolean;
  buy_leg: TriageOpenGateLeg;
  sell_leg: TriageOpenGateLeg;
  buy_exit_leg?: TriageOpenGateLeg | null;
  sell_exit_leg?: TriageOpenGateLeg | null;
}

export type TriageSpotTransferState = "enabled" | "partial" | "disabled" | "unknown";
export type TriageSpotTransferQueryStatus = "ok" | "no_spot" | "needs_key" | "auth_error" | "error";

export interface TriageSpotTransferNetwork {
  network: string;
  deposit_enabled: boolean | null;
  withdraw_enabled: boolean | null;
}

export interface TriageSpotTransferVenue {
  exchange: string;
  asset: string;
  has_spot_market: boolean;
  query_status: TriageSpotTransferQueryStatus | string;
  deposit_state: TriageSpotTransferState | string;
  withdraw_state: TriageSpotTransferState | string;
  enabled_deposit_chains: number;
  enabled_withdraw_chains: number;
  total_chains: number;
  networks: TriageSpotTransferNetwork[];
  source: string;
  note: string;
  observed_at: string | null;
}

export interface TriageSpotTransfersBlock {
  status: TriageSectionStatus;
  asset: string;
  fetched_at_ms: number;
  error: string;
  any_suspended: boolean;
  suspended_exchanges: string[];
  venues: TriageSpotTransferVenue[];
}

export interface TriagePremiumSeriesPoint {
  ts_ms: number;
  buy_premium_pct: number | null;
  sell_premium_pct: number | null;
  index_diff_pct: number | null;
  open_spread_pct: number | null;
}

export interface TriagePremiumSeries60m {
  points: TriagePremiumSeriesPoint[];
  buy_peak_60m_pct: number | null;
  sell_peak_60m_pct: number | null;
  buy_delta_15m_pct: number | null;
  sell_delta_15m_pct: number | null;
  buy_delta_span_min: number | null;
  sell_delta_span_min: number | null;
  max_abs_index_diff_60m_pct: number | null;
}

export interface TriagePriceChangeWindows {
  h1: number | null;
  h4: number | null;
  h24: number | null;
}

/** [ts_ms, buy_pct, sell_pct, buy_price, sell_price] */
export type TriagePricePerformancePoint = [number, number, number, number, number];

export interface TriagePricePerformanceBlock {
  status: TriageSectionStatus;
  fetched_at_ms: number;
  hours: number;
  source: string;
  error: string;
  buy_exchange: string;
  sell_exchange: string;
  changes: {
    buy: TriagePriceChangeWindows;
    sell: TriagePriceChangeWindows;
  };
  series: TriagePricePerformancePoint[];
  amplitude_pct: number | null;
  diff_pct: number | null;
  buy_total_pct: number | null;
  sell_total_pct: number | null;
  series_span_hours: number;
  is_new_listing: boolean;
}

export interface TriageDossierResponse {
  generated_at_ms: number;
  quote_age_ms: number | null;
  signal_id: string | null;
  draft_id: string | null;
  route: {
    symbol: string;
    pair_type: string;
    buy_exchange: string;
    buy_market_type: string;
    buy_raw_symbol: string | null;
    buy_hl_dex: string | null;
    sell_exchange: string;
    sell_market_type: string;
    sell_raw_symbol: string | null;
    sell_hl_dex: string | null;
    open_spread_pct: number | null;
    close_spread_pct: number | null;
    fee_adjusted_open_pct: number | null;
    buy_ask: number | null;
    sell_bid: number | null;
  };
  verdict: {
    status: TriageSectionStatus;
    fetched_at_ms: number;
    strategy_type: string;
    trigger_mode?: string | null;
    level: TriageVerdictLevel;
    label: string;
    muted: boolean;
    hard_flags: TriageRedFlag[];
    soft_warnings: TriageRedFlag[];
  };
  equilibrium_analysis?: TriageEquilibriumAnalysis | null;
  regime_analysis?: TriageRegimeAnalysis | null;
  premium_series_60m?: TriagePremiumSeries60m | null;
  open_gate?: TriageOpenGateBlock | null;
  spot_transfers?: TriageSpotTransfersBlock | null;
  depth_ladder: TriageDepthBlock;
  venue_anchor: TriageVenueAnchorBlock;
  spread_history: TriageSpreadHistoryBlock;
  price_performance?: TriagePricePerformanceBlock | null;
  funding_and_events: TriageFundingAndEventsBlock;
  astro_context: TriageAstroContextBlock;
  huice_v23_mode?: string;
  huice_v23_eval?: HuiceV23EvalDetail | null;
}

export interface TriageDossierQuery {
  signal_id?: string | null;
  draft_id?: string | null;
  symbol?: string | null;
  pair_type?: string | null;
  buy_exchange?: string | null;
  buy_market_type?: string | null;
  sell_exchange?: string | null;
  sell_market_type?: string | null;
  buy_raw_symbol?: string | null;
  sell_raw_symbol?: string | null;
  buy_hl_dex?: string | null;
  sell_hl_dex?: string | null;
  strategy_type?: string | null;
  trigger_mode?: string | null;
  deadline_ms?: number | null;
  hours?: number;
  target_rr?: number;
  force_refresh?: boolean;
}

export interface TriageMuteItem {
  symbol: string;
  exchange?: string | null;
  buy_exchange: string;
  sell_exchange: string;
  both_directions: boolean;
  permanent: boolean;
  scope: "exchange" | "exchange_symbol" | "symbol" | "route";
  until: string | null;
  note: string;
  created_at: string;
}

export interface TriageMutesResponse {
  items: TriageMuteItem[];
  muted_exchanges?: string[];
  default_excluded_exchanges?: string[];
  total: number;
  permanent_count: number;
}

export interface TriageMuteRequest {
  symbol?: string;
  exchange?: string;
  buy_exchange?: string;
  sell_exchange?: string;
  duration_hours?: number | null;
  permanent?: boolean;
  both_directions?: boolean;
  reason?: string;
}

export interface TriageMuteResponse {
  ok: boolean;
  symbol: string;
  exchange?: string | null;
  buy_exchange: string;
  sell_exchange: string;
  both_directions?: boolean;
  permanent?: boolean;
  scope?: "exchange" | "exchange_symbol" | "symbol" | "route";
  expires_at: string | null;
  dismissed_signals: number;
  pruned_watch?: number;
  muted_exchanges?: string[];
  default_excluded_exchanges?: string[];
  items?: TriageMuteItem[];
}

export interface TriageUnmuteRequest {
  symbol?: string;
  exchange?: string;
  buy_exchange?: string;
  sell_exchange?: string;
}

export interface TriageUnmuteResponse {
  ok: boolean;
  removed: boolean;
  symbol: string;
  exchange?: string | null;
  buy_exchange: string;
  sell_exchange: string;
  muted_exchanges?: string[];
  default_excluded_exchanges?: string[];
  items: TriageMuteItem[];
}

export interface ArbSentinelConfig {
  weight_drop_pct: number;
  spot_warn_drop_pct: number;
  spot_crash_drop_pct: number;
  spot_5m_crash_pct: number;
  spot_squeeze_pct: number;
  snipe_max_spread_pct: number;
  spread_rush_3m_pct: number;
  watch_exchanges?: string[];
  watch_signals?: string[];
  watch_constituents?: string[];
}

export interface ArbSentinelPerpRuntime {
  exchange: string;
  bid: number;
  ask: number;
  mark: number | null;
  index: number | null;
  prem_pct: number | null;
  fr_pct: number | null;
  interval_h: number | null;
}

export interface ArbSentinelIsolatedSpotRuntime {
  exchange: string;
  price: number | null;
  baseline: number;
  from_base_pct: number | null;
  dev_from_perp_pct: number | null;
}

export interface ArbSentinelTopPairRuntime {
  long_exchange: string;
  short_exchange: string;
  open_spread_pct: number;
  net_fr_per_h_pct: number | null;
}

export interface ArbSentinelSnipePairRuntime {
  long_exchange: string;
  short_exchange: string;
  rev_open_cost_pct: number;
  net_receive_per_h_pct: number;
}

export interface ArbSentinelDwVenueRuntime {
  query_status: string;
  deposit_state: string;
  withdraw_state: string;
  has_spot_market: boolean;
  enabled_deposit_chains: number;
  enabled_withdraw_chains: number;
  total_chains: number;
}

export interface ArbSentinelRecentAlert {
  code: string;
  level: string;
  title: string;
  sent_at: string;
  delivered: boolean;
}

export interface ArbSentinelRuntime {
  initialized: boolean;
  pending_startup_alert: boolean;
  last_tick_at: string | null;
  perp_count: number;
  perp_median_price: number | null;
  perps: ArbSentinelPerpRuntime[];
  isolated_spots: ArbSentinelIsolatedSpotRuntime[];
  top_regression_pairs: ArbSentinelTopPairRuntime[];
  snipe_pair: ArbSentinelSnipePairRuntime | null;
  constituents: Record<string, Record<string, number>>;
  dw_status: Record<string, ArbSentinelDwVenueRuntime>;
  recent_alerts: ArbSentinelRecentAlert[];
}

export interface ArbSentinelItem {
  symbol: string;
  enabled: boolean;
  config: ArbSentinelConfig;
  persisted_isolated_spots: Record<string, number>;
  baseline_epoch: number;
  created_at: string;
  updated_at: string;
  runtime: ArbSentinelRuntime;
}

export interface ArbSentinelRadarLastEvent {
  regime: string;
  badge: string;
  exchange: string;
  delta_idx_pct: number;
  title: string;
  sent_at: string;
}

export interface ArbSentinelRadarHotlistItem {
  symbol: string;
  reasons: string[];
  score: number;
  entered_at: string;
  promoted_by_radar: boolean;
  perp_count: number;
  max_index_gap_pct: number;
  max_abs_prem_pct: number;
  max_spot_dev_pct: number;
  constituents_ready_count: number;
  constituents: Record<string, Record<string, number>>;
  last_event: ArbSentinelRadarLastEvent | null;
}

export interface ArbSentinelRadarAlertRecord {
  symbol: string;
  exchange: string;
  regime: string;
  code: string;
  level: string;
  title: string;
  sent_at: string;
  delivered: boolean;
}

export type ArbSentinelRadarP0Mode = "actionable_only" | "p1_only" | "all";

export interface ArbSentinelRadarStatus {
  enabled: boolean;
  p0_mode?: ArbSentinelRadarP0Mode;
  tracked_symbol_count: number;
  hotlist_max: number;
  last_scan_at: string | null;
  storm_paused_exchanges: string[];
  hotlist: ArbSentinelRadarHotlistItem[];
  recent_alerts: ArbSentinelRadarAlertRecord[];
}

export interface ArbSentinelRadarSettingsResponse {
  ok: boolean;
  radar: ArbSentinelRadarStatus;
  max_symbols: number;
  active_count: number;
  notifier_ready: boolean;
  items: ArbSentinelItem[];
}

export interface ArbSentinelsListResponse {
  max_symbols: number;
  active_count: number;
  notifier_ready: boolean;
  items: ArbSentinelItem[];
  radar?: ArbSentinelRadarStatus;
}

export interface ArbSentinelUpsertRequest {
  symbol: string;
  enabled?: boolean;
  reset_baseline?: boolean;
  weight_drop_pct?: number;
  spot_warn_drop_pct?: number;
  spot_crash_drop_pct?: number;
  spot_5m_crash_pct?: number;
  spot_squeeze_pct?: number;
  snipe_max_spread_pct?: number;
  spread_rush_3m_pct?: number;
  watch_exchanges?: string[];
  watch_signals?: string[];
  watch_constituents?: string[];
}

export interface ArbSentinelUpsertResponse {
  ok: boolean;
  item: ArbSentinelItem;
  max_symbols: number;
  active_count: number;
  notifier_ready: boolean;
  items: ArbSentinelItem[];
  radar?: ArbSentinelRadarStatus;
}

export interface ArbSentinelDeleteResponse {
  ok: boolean;
  removed: boolean;
  symbol: string;
  max_symbols: number;
  active_count: number;
  notifier_ready: boolean;
  items: ArbSentinelItem[];
  radar?: ArbSentinelRadarStatus;
}

export interface AstroDraftDiffItem {
  field: string;
  label: string;
  old: string | boolean;
  new: string | boolean;
}

export interface AstroDraftPreviewRequest {
  symbol: string;
  pair_type: TriagePairType;
  pair_name: string;
  buy_exchange: string;
  sell_exchange: string;
  card_variant: TriageCardVariant;
  open_spread_pct: number;
  close_spread_pct: number;
  max_trade_usdt: number;
  min_notional: number;
  max_notional: number;
  leverage: number;
  disable_close?: boolean;
  strategy_intent?: TriageStrategyIntent;
  buy_raw_symbol?: string | null;
  sell_raw_symbol?: string | null;
  buy_market_type?: "spot" | "future" | null;
  sell_market_type?: "spot" | "future" | null;
  buy_hl_dex?: string | null;
  sell_hl_dex?: string | null;
  regression_value?: string | null;
  rate_multiply?: string | null;
  signal_id?: string | null;
  deadline_ms?: number | null;
  step_open_tiers?: AmbushStepOpenTier[] | null;
}

export interface AstroDraftRecord {
  draft_id: string;
  source: "event_intel_hmac" | "web_session" | "mobile_p256" | string;
  event_id?: string | null;
  signal_id?: string | null;
  revision?: number | null;
  pair_name: string;
  pair_type: string;
  expected_action: "CREATE_PAUSED" | "UPDATE_PAUSED_EMPTY";
  expected_card_id?: string | null;
  buy_raw_symbol?: string | null;
  sell_raw_symbol?: string | null;
  buy_hl_dex?: string | null;
  sell_hl_dex?: string | null;
  strategy_intent?: string | null;
  open_spread_pct: string;
  close_spread_pct: string;
  authoritative_pair: Record<string, unknown>;
  diff: AstroDraftDiffItem[];
  warnings: string[];
  created_at_ms: number;
  expires_at_ms: number;
  remaining_sec: number;
  expired: boolean;
  status: "pending" | "submitting" | "confirmed" | "failed" | "unknown" | "expired" | string;
  result_message: string;
  confirmed_at_ms: number | null;
  in_reload_blackout?: boolean;
  conflict_reason?: string;
  spot_exit_blocked?: boolean;
  spot_exit_block_detail?: string | null;
}

export interface AstroDraftConfirmRequest {
  confirm_pair_name: string;
  expected_action?: "CREATE_PAUSED" | "UPDATE_PAUSED_EMPTY";
  deadline_ms?: number | null;
  no_deadline_confirmed?: boolean;
  force_reload_ack?: boolean;
  force_spot_exit_risk_ack?: boolean;
  dry_run?: boolean;
}

export interface AstroDraftConfirmResponse {
  ok: boolean;
  already_confirmed?: boolean;
  dry_run?: boolean;
  action?: "CREATE_PAUSED" | "UPDATE_PAUSED_EMPTY" | string;
  card_id?: string | null;
  pair_type?: string | null;
  pair_name?: string | null;
  buy_ex?: string | null;
  sell_ex?: string | null;
  astro_section_hint?: string | null;
  message: string;
  authoritative_pair?: Record<string, unknown>;
  draft: AstroDraftRecord;
}

export interface StructuredApiErrorDetail {
  action?: string;
  message?: string;
  existing_card_id?: string | null;
  existing_card_name?: string | null;
  spot_exit_blocked?: boolean;
  errors?: string[];
}

export class TriageApiError extends ApiError {
  constructor(
    message: string,
    status: number,
    public readonly detail?: StructuredApiErrorDetail | null
  ) {
    super(message, status);
    this.name = "TriageApiError";
  }
}

function buildApiUrl(path: string, params?: Record<string, string | number | boolean | null | undefined>): string {
  const url = new URL(`${API_BASE}${path}`, window.location.origin);
  if (params) {
    for (const [k, v] of Object.entries(params)) {
      if (v !== undefined && v !== null && v !== "") {
        url.searchParams.set(k, String(v));
      }
    }
  }
  return url.toString();
}

function formatUnstructuredError(raw: string, status: number): string {
  if (status === 502 || status === 503) {
    return `服务重启中或暂不可达（HTTP ${status}），几秒后将自动恢复`;
  }
  if (status === 504) {
    return "网关响应超时（HTTP 504），请稍候或点击重试";
  }
  const looksLikeHtml =
    raw.startsWith("<") || /<(?:!doctype\s+)?html(?:\s|>)|<head(?:\s|>)|<body(?:\s|>)/i.test(raw);
  if (looksLikeHtml) {
    return `服务端返回异常响应（HTTP ${status}），请稍后重试`;
  }
  const compact = raw.replace(/\s+/g, " ").trim();
  return compact.length > 160 ? `${compact.slice(0, 159)}…` : compact;
}

function parseStructuredError(text: string, status: number): TriageApiError {
  if (status === 401) {
    return new TriageApiError("登录已失效，请重新登录。", 401);
  }
  const raw = text.trim();
  if (!raw) {
    if (status === 502 || status === 503 || status === 504) {
      return new TriageApiError(formatUnstructuredError("", status), status);
    }
    return new TriageApiError(`请求失败（HTTP ${status}）`, status);
  }
  try {
    const parsed = JSON.parse(raw) as { detail?: unknown };
    if (parsed && typeof parsed.detail === "string" && parsed.detail.trim()) {
      return new TriageApiError(parsed.detail.trim(), status);
    }
    if (parsed && Array.isArray(parsed.detail) && parsed.detail.length > 0) {
      const msgs = parsed.detail
        .map((item) => {
          if (item && typeof item === "object" && "msg" in item) {
            const loc = Array.isArray((item as { loc?: unknown }).loc)
              ? (item as { loc: unknown[] }).loc.slice(1).join(".")
              : "";
            const msg = String((item as { msg: unknown }).msg);
            return loc ? `${loc}: ${msg}` : msg;
          }
          return typeof item === "string" ? item : JSON.stringify(item);
        })
        .filter(Boolean);
      if (msgs.length > 0) {
        return new TriageApiError(msgs.join("；"), status, { errors: msgs });
      }
    }
    if (parsed && parsed.detail && typeof parsed.detail === "object") {
      const d = parsed.detail as StructuredApiErrorDetail;
      if (Array.isArray(d.errors) && d.errors.length > 0) {
        return new TriageApiError(d.errors.join("；"), status, d);
      }
      if (typeof d.message === "string" && d.message.trim()) {
        return new TriageApiError(d.message.trim(), status, d);
      }
      return new TriageApiError(JSON.stringify(d), status, d);
    }
  } catch {
    // 非 JSON 响应交由下方清洗与截断处理
  }
  return new TriageApiError(formatUnstructuredError(raw, status), status);
}

export const DEFAULT_TRIAGE_DOSSIER_TIMEOUT_MS = 12_000;
export const DEFAULT_TRIAGE_LIST_TIMEOUT_MS = 15_000;

async function requestJson<T>(
  path: string,
  options: {
    method?: string;
    params?: Record<string, string | number | boolean | null | undefined>;
    body?: unknown;
    signal?: AbortSignal;
    timeoutMs?: number;
    redirectOnUnauthorized?: boolean;
  } = {}
): Promise<T> {
  const url = buildApiUrl(path, options.params);
  const timeoutMs = options.timeoutMs;
  let timer: ReturnType<typeof setTimeout> | null = null;
  let timedOut = false;
  let onCallerAbort: (() => void) | null = null;
  let effectiveSignal = options.signal;

  if (timeoutMs && timeoutMs > 0) {
    const localController = new AbortController();
    effectiveSignal = localController.signal;
    if (options.signal) {
      if (options.signal.aborted) {
        localController.abort(options.signal.reason);
      } else {
        onCallerAbort = () => localController.abort(options.signal?.reason);
        options.signal.addEventListener("abort", onCallerAbort, { once: true });
      }
    }
    timer = setTimeout(() => {
      timedOut = true;
      localController.abort();
    }, timeoutMs);
  }

  const init: RequestInit = {
    method: options.method ?? "GET",
    signal: effectiveSignal,
    headers: options.body !== undefined ? { "Content-Type": "application/json" } : undefined,
    body: options.body !== undefined ? JSON.stringify(options.body) : undefined
  };
  try {
    const response = await sessionFetch(url, init, {
      redirectOnUnauthorized: options.redirectOnUnauthorized
    });
    if (!response.ok) {
      const text = await response.text();
      throw parseStructuredError(text, response.status);
    }
    return (await response.json()) as T;
  } catch (err) {
    if (timedOut && !options.signal?.aborted) {
      throw new TriageApiError(
        `请求超时（>${Math.max(1, Math.round((timeoutMs ?? 0) / 1000))}s），服务端或网络较慢，请点击重试`,
        504
      );
    }
    throw err;
  } finally {
    if (timer !== null) clearTimeout(timer);
    if (onCallerAbort && options.signal) {
      options.signal.removeEventListener("abort", onCallerAbort);
    }
  }
}

export function listTriageSignals(
  params: {
    active_only?: boolean;
    include_watch?: boolean;
    limit?: number;
    include_shadow?: boolean;
  } = {},
  signal?: AbortSignal
): Promise<TriageSignalsResponse> {
  return requestJson<TriageSignalsResponse>("/triage/signals", {
    params: {
      active_only: params.active_only ?? true,
      include_watch: params.include_watch ?? true,
      limit: params.limit ?? 50,
      ...(params.include_shadow !== undefined ? { include_shadow: params.include_shadow } : {})
    },
    signal,
    timeoutMs: DEFAULT_TRIAGE_LIST_TIMEOUT_MS
  });
}

export function getTriageDossier(
  query: TriageDossierQuery,
  signal?: AbortSignal
): Promise<TriageDossierResponse> {
  return requestJson<TriageDossierResponse>("/triage/dossier", {
    params: {
      signal_id: query.signal_id,
      draft_id: query.draft_id,
      symbol: query.symbol,
      pair_type: query.pair_type,
      buy_exchange: query.buy_exchange,
      buy_market_type: query.buy_market_type,
      sell_exchange: query.sell_exchange,
      sell_market_type: query.sell_market_type,
      buy_raw_symbol: query.buy_raw_symbol,
      sell_raw_symbol: query.sell_raw_symbol,
      buy_hl_dex: query.buy_hl_dex,
      sell_hl_dex: query.sell_hl_dex,
      strategy_type: query.strategy_type,
      trigger_mode: query.trigger_mode,
      hours: query.hours,
      target_rr: query.target_rr,
      force_refresh: query.force_refresh ? true : undefined
    },
    signal,
    timeoutMs: DEFAULT_TRIAGE_DOSSIER_TIMEOUT_MS
  });
}

export function getTriagePricePerformance(
  query: TriageDossierQuery,
  signal?: AbortSignal
): Promise<TriagePricePerformanceBlock> {
  return requestJson<TriagePricePerformanceBlock>("/triage/price-performance", {
    params: {
      signal_id: query.signal_id,
      draft_id: query.draft_id,
      symbol: query.symbol,
      pair_type: query.pair_type,
      buy_exchange: query.buy_exchange,
      buy_market_type: query.buy_market_type,
      sell_exchange: query.sell_exchange,
      sell_market_type: query.sell_market_type,
      buy_raw_symbol: query.buy_raw_symbol,
      sell_raw_symbol: query.sell_raw_symbol,
      buy_hl_dex: query.buy_hl_dex,
      sell_hl_dex: query.sell_hl_dex,
      strategy_type: query.strategy_type,
      trigger_mode: query.trigger_mode,
      hours: query.hours ?? 72
    },
    signal,
    timeoutMs: DEFAULT_TRIAGE_DOSSIER_TIMEOUT_MS
  });
}

export function listTriageMutes(signal?: AbortSignal): Promise<TriageMutesResponse> {
  return requestJson<TriageMutesResponse>("/triage/mutes", {
    signal,
    timeoutMs: DEFAULT_TRIAGE_LIST_TIMEOUT_MS
  });
}

export function muteTriageRoute(payload: TriageMuteRequest): Promise<TriageMuteResponse> {
  return requestJson<TriageMuteResponse>("/triage/mute", {
    method: "POST",
    body: payload
  });
}

export type TriageFeedbackLabelKind = "APPROVE" | "REJECT" | "PREFER";
export type TriageRejectReason =
  | ""
  | "SLIPPAGE_DEPTH"
  | "FUNDING_FLIP"
  | "CAP_RULE_TRAP"
  | "THIN_EDGE"
  | "EXCH_RESTRICTED";

export interface TriageFeedbackLabelRequest {
  signal_id?: string | null;
  group_key?: string | null;
  wave_id?: string | null;
  symbol: string;
  tier?: "S" | "J" | "O" | "DROPPED";
  family?: string | null;
  h_star?: string | null;
  v_star?: number | null;
  score?: number | null;
  primary_route_key?: string | null;
  label: TriageFeedbackLabelKind;
  reason?: TriageRejectReason;
  preferred_route_key?: string | null;
  preferred_over?: string[] | null;
  source?: "web" | "app";
}

export interface TriageFeedbackLabelResponse {
  ok: boolean;
  snapshot_id: number;
  label_id: number;
  symbol: string;
  label: TriageFeedbackLabelKind;
  reason: string;
  preferred_route_key?: string | null;
}

export interface TriageWatchlistResponse {
  ok: boolean;
  symbol: string;
  watched: boolean;
  watched_symbols: string[];
}

export interface TriageDisfavoredExchangeResponse {
  ok: boolean;
  exchange: string;
  disfavored: boolean;
  disfavored_exchanges: string[];
}

export function submitTriageFeedbackLabel(
  payload: TriageFeedbackLabelRequest
): Promise<TriageFeedbackLabelResponse> {
  return requestJson<TriageFeedbackLabelResponse>("/triage/feedback/label", {
    method: "POST",
    body: payload
  });
}

export function toggleTriageWatchlist(
  symbol: string,
  watched: boolean
): Promise<TriageWatchlistResponse> {
  return requestJson<TriageWatchlistResponse>("/triage/watchlist", {
    method: "POST",
    body: { symbol, watched }
  });
}

export function toggleTriagePinnedRoute(
  route: TriagePinnedRoutePayload,
  pinned: boolean
): Promise<TriagePinnedRouteResponse> {
  return requestJson<TriagePinnedRouteResponse>("/triage/pinned-routes", {
    method: "POST",
    body: { route, pinned }
  });
}

export function toggleTriageDisfavoredExchange(
  exchange: string,
  disfavored: boolean
): Promise<TriageDisfavoredExchangeResponse> {
  return requestJson<TriageDisfavoredExchangeResponse>("/triage/disfavored-exchange", {
    method: "POST",
    body: { exchange, disfavored }
  });
}

export function removeTriageMute(payload: TriageUnmuteRequest): Promise<TriageUnmuteResponse> {
  return requestJson<TriageUnmuteResponse>("/triage/mutes/remove", {
    method: "POST",
    body: payload
  });
}

export function listTriageSentinels(signal?: AbortSignal): Promise<ArbSentinelsListResponse> {
  return requestJson<ArbSentinelsListResponse>("/triage/sentinels", {
    signal,
    timeoutMs: DEFAULT_TRIAGE_LIST_TIMEOUT_MS
  });
}

export function getHuiceV23ShadowComparison(signal?: AbortSignal): Promise<HuiceV23ShadowComparison> {
  return requestJson<HuiceV23ShadowComparison>("/triage/huice-v23-shadow", {
    signal,
    timeoutMs: DEFAULT_TRIAGE_LIST_TIMEOUT_MS
  });
}

export function upsertTriageSentinel(payload: ArbSentinelUpsertRequest): Promise<ArbSentinelUpsertResponse> {
  return requestJson<ArbSentinelUpsertResponse>("/triage/sentinels", {
    method: "POST",
    body: payload
  });
}

export function deleteTriageSentinel(symbol: string): Promise<ArbSentinelDeleteResponse> {
  return requestJson<ArbSentinelDeleteResponse>(`/triage/sentinels/${encodeURIComponent(symbol)}`, {
    method: "DELETE"
  });
}

export interface ArbSentinelRadarSettingsRequest {
  enabled?: boolean;
  p0_mode?: ArbSentinelRadarP0Mode;
}

export function updateTriageSentinelRadarSettings(
  payload: boolean | ArbSentinelRadarSettingsRequest
): Promise<ArbSentinelRadarSettingsResponse> {
  const body: ArbSentinelRadarSettingsRequest =
    typeof payload === "boolean" ? { enabled: payload } : payload;
  return requestJson<ArbSentinelRadarSettingsResponse>("/triage/sentinels/radar/settings", {
    method: "POST",
    body
  });
}

export interface AstroDraftClearFinishedResponse {
  ok: boolean;
  deleted: number;
  remaining: number;
}

export function listAstroDrafts(
  limit = 30,
  signal?: AbortSignal,
  options?: { redirectOnUnauthorized?: boolean }
): Promise<AstroDraftRecord[]> {
  return requestJson<AstroDraftRecord[]>("/astro/drafts", {
    params: { limit },
    signal,
    timeoutMs: DEFAULT_TRIAGE_LIST_TIMEOUT_MS,
    redirectOnUnauthorized: options?.redirectOnUnauthorized
  });
}

export function clearFinishedAstroDrafts(): Promise<AstroDraftClearFinishedResponse> {
  return requestJson<AstroDraftClearFinishedResponse>("/astro/drafts/clear-finished", {
    method: "POST",
    body: {}
  });
}

export function getAstroDraft(
  draftId: string,
  deadlineMs?: number | null,
  signal?: AbortSignal
): Promise<AstroDraftRecord> {
  return requestJson<AstroDraftRecord>(`/astro/drafts/${encodeURIComponent(draftId)}`, {
    params: { deadline_ms: deadlineMs ?? undefined },
    signal
  });
}

export function previewWebAstroDraft(
  payload: AstroDraftPreviewRequest,
  signal?: AbortSignal
): Promise<AstroDraftRecord> {
  return requestJson<AstroDraftRecord>("/astro/drafts/preview", {
    method: "POST",
    body: payload,
    signal
  });
}

export function confirmWebAstroDraft(
  draftId: string,
  payload: AstroDraftConfirmRequest
): Promise<AstroDraftConfirmResponse> {
  return requestJson<AstroDraftConfirmResponse>(`/astro/drafts/${encodeURIComponent(draftId)}/confirm`, {
    method: "POST",
    body: payload
  });
}

export const TRIAGE_QUERY_KEYS = [
  "signal_id",
  "draft_id",
  "symbol",
  "pair_type",
  "buy_exchange",
  "buy_market_type",
  "sell_exchange",
  "sell_market_type",
  "buy_raw_symbol",
  "sell_raw_symbol",
  "buy_hl_dex",
  "sell_hl_dex",
  "strategy_type",
  "trigger_mode",
  "deadline_ms"
] as const;

export function buildTriageDestination(query: TriageDossierQuery): string {
  const url = new URL("/", window.location.origin);
  url.searchParams.set("page", "triage");
  const entries: Array<[string, string | null | undefined]> = [
    ["signal_id", query.signal_id],
    ["draft_id", query.draft_id],
    ["symbol", query.symbol],
    ["pair_type", query.pair_type],
    ["buy_exchange", query.buy_exchange],
    ["buy_market_type", query.buy_market_type],
    ["sell_exchange", query.sell_exchange],
    ["sell_market_type", query.sell_market_type],
    ["buy_raw_symbol", query.buy_raw_symbol],
    ["sell_raw_symbol", query.sell_raw_symbol],
    ["buy_hl_dex", query.buy_hl_dex],
    ["sell_hl_dex", query.sell_hl_dex],
    ["strategy_type", query.strategy_type],
    ["trigger_mode", query.trigger_mode]
  ];
  for (const [k, v] of entries) {
    if (v !== undefined && v !== null && v !== "") {
      url.searchParams.set(k, v);
    }
  }
  return `${url.pathname}${url.search}`;
}

export interface TriageLiveIndexComponentItem {
  source: string;
  symbol: string;
  weight_pct: number | null;
  price: number | null;
  kind?: "spot" | "perp" | null;
  price_1x?: number | null;
  market_price_1x?: number | null;
  dev_pct?: number | null;
  contrib_pct?: number | null;
  drop_impact_pct?: number | null;
  restore_impact_pct?: number | null;
  clamped_direction?: "capped" | "floored" | null;
  clamped_label?: "被压低" | "被托高" | null;
}

export interface TriageLiveIndexComponentSnapshot {
  exchange: string;
  symbol: string;
  raw_symbol: string | null;
  observed_at: string;
  index_price: number | null;
  reconstructed_index_price?: number | null;
  spot_weight_pct?: number | null;
  perp_weight_pct?: number | null;
  source: string;
  from_cache: boolean;
  components: TriageLiveIndexComponentItem[];
}

export interface TriageLiveIndexDivergenceSummary {
  buy_exchange: string;
  sell_exchange: string;
  buy_index_price: number | null;
  sell_index_price: number | null;
  diff_pct: number | null;
  buy_spot_pct: number | null;
  sell_spot_pct: number | null;
  headline: string;
  note: string;
}

export interface TriageLiveIndexComponentWeightDiff {
  source: string;
  symbol: string;
  old_weight_pct: number | null;
  new_weight_pct: number | null;
}

export interface TriageLiveIndexComponentChange {
  exchange: string;
  symbol: string;
  created_at: string;
  added_sources: string[];
  removed_sources: string[];
  weight_changes: TriageLiveIndexComponentWeightDiff[];
}

export interface TriageLiveIndexComponentsResponse {
  symbol: string;
  fetched_at: string;
  source_mode: "db" | "live" | "db_plus_live" | "empty";
  supported_exchanges: string[];
  snapshots: TriageLiveIndexComponentSnapshot[];
  recent_changes: TriageLiveIndexComponentChange[];
  missing_exchanges: string[];
  divergence_summary?: TriageLiveIndexDivergenceSummary | null;
}

export function fetchTriageLiveIndexComponents(
  params: {
    symbol: string;
    buy_exchange?: string | null;
    sell_exchange?: string | null;
    refresh?: boolean;
    live_prices?: boolean;
  },
  signal?: AbortSignal
): Promise<TriageLiveIndexComponentsResponse> {
  return requestJson<TriageLiveIndexComponentsResponse>("/triage/index-components", {
    params: {
      symbol: params.symbol,
      buy_exchange: params.buy_exchange ?? undefined,
      sell_exchange: params.sell_exchange ?? undefined,
      refresh: params.refresh ? "true" : undefined,
      live_prices: params.live_prices === false ? "false" : "true"
    },
    signal,
    timeoutMs: 12_000
  });
}

export function navigateToTriage(query: TriageDossierQuery): void {
  const dest = buildTriageDestination(query);
  window.history.pushState({}, "", dest);
  window.dispatchEvent(new Event("taoli1:navigate"));
}

export type TriageSnapshotHours = 6 | 24 | 72;
export type TriageSnapshotVerdict = "IN_QUEUE" | "EFFECTIVE" | "STILL_HIGH" | "FALSE_PULSE";
export type TriageSnapshotSourceKind = "both" | "v23_only" | "legacy_only";

export interface TriageSnapshotLiveQuote {
  open_spread_pct: number | null;
  close_spread_pct: number | null;
  buy_premium_pct: number | null;
  sell_premium_pct: number | null;
  premium_diff_pct: number | null;
  buy_funding_rate_pct: number | null;
  sell_funding_rate_pct: number | null;
  buy_funding_interval_hours: number | null;
  sell_funding_interval_hours: number | null;
  net_funding_hourly_pct: number | null;
  in_queue: boolean;
  stale: boolean;
}

export interface TriageSnapshotOccurrence {
  id: string;
  snapshot_id: number;
  wave_id: string;
  signal_id: string | null;
  symbol: string;
  pair_type: string;
  route_key: string;
  route_label: string;
  route: TriageSignalRoute;
  first_seen_ms: number;
  last_seen_ms: number;
  exited_at_ms: number | null;
  duration_s: number;
  in_queue: boolean;
  tier: "S" | "J" | string;
  source_kind: TriageSnapshotSourceKind | string;
  source_label: string;
  sub_track?: string | null;
  sub_track_badge?: string | null;
  entry_open_spread_pct: number | null;
  peak_open_spread_pct: number | null;
  entry_cost_pct: number | null;
  entry_carry_8h_pct: number | null;
  now_open_spread_pct: number | null;
  now_close_spread_pct: number | null;
  now_premium_diff_pct: number | null;
  now_net_funding_hourly_pct: number | null;
  now_stale: boolean;
  funding_realized_pct: number;
  settled_n: number;
  est_pnl_now_pct: number | null;
  mfe_pct: number | null;
  mae_pct: number | null;
  verdict: TriageSnapshotVerdict | string;
  verdict_label: string;
  close_reason: string | null;
  group_seq: number;
}

export interface TriageSnapshotGroup {
  symbol: string;
  primary_route_key: string;
  route_label: string;
  route: TriageSignalRoute;
  occurrence_count: number;
  latest_ts_ms: number;
  in_queue: boolean;
  verdict: TriageSnapshotVerdict | string;
  verdict_label: string;
  latest_open_spread_pct: number | null;
  now_open_spread_pct: number | null;
  now_close_spread_pct: number | null;
  spread_delta_pct: number | null;
  now: TriageSnapshotLiveQuote;
  occurrences: TriageSnapshotOccurrence[];
}

export interface TriageSnapshotsSummary {
  symbol_count: number;
  occurrence_count: number;
  in_queue_count: number;
  effective_count: number;
  still_high_count: number;
  false_pulse_count: number;
  evaluated_count: number;
  effective_rate_pct: number;
}

export interface TriageSnapshotsResponse {
  generated_at_ms: number;
  hours: TriageSnapshotHours | number;
  limit: number;
  truncated: boolean;
  summary: TriageSnapshotsSummary;
  groups: TriageSnapshotGroup[];
  occurrences: TriageSnapshotOccurrence[];
}

export function getTriageSnapshots(
  hours: TriageSnapshotHours = 24,
  limit = 120,
  signal?: AbortSignal
): Promise<TriageSnapshotsResponse> {
  return requestJson<TriageSnapshotsResponse>("/triage/snapshots", {
    params: { hours, limit },
    signal,
    timeoutMs: 12_000
  });
}

// ======================================================================
// #T068 结构埋伏池（A+B 双剧本 + 方向性溢价优势）
// ======================================================================

export type AmbushFilterMode = "all" | "flat" | "rising" | "volcano";

export interface AmbushCrackView {
  kind: "CAP_MISMATCH" | "INTERVAL_ASYMMETRY" | "MULTI_WAVE_VOLATILE" | string;
  sub_kind: string;
  score: number;
  badge_text: string;
}

export interface AmbushLegView {
  exchange: string;
  hl_dex?: string | null;
  raw_symbol: string;
  interval_h?: number | null;
  cap_pct?: number | null;
  cap_h_pct?: number | null;
  cap_source: "AUTHORITATIVE" | "LAST_KNOWN" | "HL_EMPIRICAL_SOFT_CAP" | "PROTOCOL_CEILING" | "MISSING" | string;
  hl_soft_cap_pct?: number | null;
  premium_pct?: number | null;
  funding_h_pct?: number | null;
  phase: string;
  lock_kind?: "announced" | "empirical" | null;
}

export interface AmbushTierView {
  label: "T1" | "T2" | "T3" | "A" | string;
  open_pct: number;
  close_pct: number;
  close_basis: "live" | "censor_floor" | "full_quantile" | "plan_a" | string;
  hit_ratio?: number | null;
  ev_pct?: number | null;
}

export interface AmbushStepOpenTier {
  label: "T1" | "T2" | "T3";
  open_pct: number;
  weight_pct: number;
}

export interface AmbushStepOpenPrefill {
  tiers: AmbushStepOpenTier[];
  close_pct: number;
}

export interface AmbushToxicView {
  flag: boolean;
  n: number;
  mean_pnl_4h_pct?: number | null;
  mean_mae_4h_pct?: number | null;
  prefill_blocked: boolean;
  alt_safe_route_hint?: string | null;
}

export interface AmbushInvalidationView {
  state: "valid" | "invalidated" | string;
  reasons: string[];
}

export interface AmbushDraftPrefill {
  symbol: string;
  pair_type: TriagePairType;
  pair_name: string;
  buy_exchange: string;
  sell_exchange: string;
  card_variant: TriageCardVariant;
  open_spread_pct: number;
  close_spread_pct: number;
  max_trade_usdt: number;
  min_notional: number;
  max_notional: number;
  leverage: number;
  disable_close: boolean;
  strategy_intent: TriageStrategyIntent;
  buy_raw_symbol?: string | null;
  sell_raw_symbol?: string | null;
  buy_market_type?: "spot" | "future" | null;
  sell_market_type?: "spot" | "future" | null;
  buy_hl_dex?: string | null;
  sell_hl_dex?: string | null;
  regression_value?: string | null;
  rate_multiply?: string | null;
  max_leverage?: number;
  hl_gc_supported?: boolean;
}

export interface AmbushPlanView {
  route_key: string;
  buy_token: string;
  sell_token: string;
  status:
    | "READY"
    | "WAIT_FLAT"
    | "NEUTRAL_WAIT"
    | "PRICED_IN"
    | "COST_TOO_HIGH"
    | "REGIME_CONFLICT"
    | "TOXIC"
    | "MUTED_DIRECTION"
    | "INVALIDATED"
    | string;
  executable: boolean;
  prem_edge_pct?: number | null;
  rho?: number | null;
  carry_h_pct?: number | null;
  carry_gain_pct?: number | null;
  score_prem: number;
  negative_ticket?: boolean;
  negative_ticket_warning?: string | null;
  tiers: AmbushTierView[];
  toxic: AmbushToxicView;
  invalidation: AmbushInvalidationView;
  draft_prefill?: AmbushDraftPrefill | null;
  step_open_prefill?: AmbushStepOpenPrefill | null;
  block_reason?: string | null;
}

export interface AmbushVolcanoView {
  peak72_pct: number;
  waves_72h: number;
  rev_ratio: number;
  alpha: number;
  tau?: number | null;
  sparkline_96: Array<number | null>;
}

export interface AmbushIndexView {
  split_pct?: number | null;
  prem_source: "native" | "median_anchor" | "unavailable" | string;
}

export interface AmbushPairItem {
  pair_key: string;
  symbol: string;
  legs: { x: AmbushLegView; y: AmbushLegView };
  cracks: AmbushCrackView[];
  volcano: AmbushVolcanoView;
  index: AmbushIndexView;
  plan_a: AmbushPlanView;
  plan_b: AmbushPlanView;
  score: number;
  current_spread_pct?: number | null;
  stage: "flat" | "rising" | "volcano" | string;
  data_degraded: boolean;
  degraded_reasons: string[];
  updated_at_ms: number;
}

export interface AmbushBoardSummary {
  count: number;
  a_ready: number;
  b_ready: number;
  muted_hidden: number;
}

export interface AmbushBoardResponse {
  items: AmbushPairItem[];
  summary: AmbushBoardSummary;
  warming_up: boolean;
  generated_at_ms: number;
  schema_version: number;
}

export function getTriageAmbush(
  filter: AmbushFilterMode = "all",
  limit = 60,
  signal?: AbortSignal
): Promise<AmbushBoardResponse> {
  return requestJson<AmbushBoardResponse>("/triage/ambush", {
    params: { filter, limit },
    signal,
    timeoutMs: 10_000
  });
}
