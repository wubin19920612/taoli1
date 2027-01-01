import { sessionFetch } from "./auth";

const API_BASE = "/api/astro/cards";

export type CardToggleField = "status" | "disableOpen" | "disableClose";
export type CardRiskLevel = "L0" | "L1" | "L2" | "L3";
export type CardState = "running" | "open_disabled" | "close_disabled" | "paused";
export type PremiumSource = "native" | "mark_index_calc" | "spot_zero" | "missing";
export type LiqLevel = "safe" | "warn" | "danger" | "breached" | "unknown";
export type AdlLevel = "LOW" | "MEDIUM" | "HIGH" | "BLOCKED" | "UNKNOWN";
export type GateSeverity = "ok" | "warning" | "blocked" | "unknown";
export type GateLayer2State =
  | "ok"
  | "unconfigured"
  | "auth_error"
  | "ambiguous_account"
  | "misconfigured"
  | "error";
export type GateLookupStatus =
  | "matched"
  | "unmatched"
  | "unsupported_venue"
  | "not_applicable"
  | "error";

export interface WebAstroCardGateIssue {
  code: string;
  severity: "warning" | "blocked";
  layer: "L1_EXCHANGE" | "L1_CROSSEX" | "L2_CROSSEX_LIVE";
  scope: "open" | "close" | "holding" | "account";
  leg: "A" | "B" | "ACCOUNT";
  title: string;
  detail: string;
  action_hint: string;
}

export interface WebAstroCardLegGate {
  leg: "A" | "B";
  exchange: string;
  route_exchange: string;
  market_type: string;
  raw_symbol: string | null;
  is_gc: boolean;
  open_side: "buy" | "sell";
  open_state: GateSeverity;
  open_reason_code: string;
  open_title: string;
  open_headroom_pct: number | null;
  open_limit_price: number | null;
  close_side: "buy" | "sell";
  close_state: GateSeverity;
  close_reason_code: string;
  close_headroom_pct: number | null;
  close_limit_price: number | null;
  oi_ratio_pct: number | null;
  native_max_leverage: number | null;
  gc_lookup_status: GateLookupStatus;
  gc_symbol: string | null;
  gc_state: string | null;
  gc_support_cross: boolean | null;
  gc_delist_time_ms: number | null;
  gc_default_leverage: number | null;
  gc_tier1_leverage_max: number | null;
  gc_effective_tier: number | null;
  gc_effective_leverage_max: number | null;
  gc_effective_mmr_pct: number | null;
  gc_max_risk_limit_usdt: number | null;
  gc_target_notional_usdt: number | null;
  gc_account_leverage: number | null;
  gc_account_leverage_source: "explicit" | "default" | "position" | "unknown";
  gc_margin_mode: string | null;
  gc_position_qty: number | null;
  gc_position_notional_usdt: number | null;
  gc_position_liq_price: number | null;
  issues: WebAstroCardGateIssue[];
}

export interface WebAstroCardOpenGate {
  overall_state: GateSeverity;
  open_blocked: boolean;
  close_blocked: boolean;
  wants_auto_open: boolean;
  summary: string;
  action_hint: string;
  checked_at: string | null;
  leg_a: WebAstroCardLegGate | null;
  leg_b: WebAstroCardLegGate | null;
  issues: WebAstroCardGateIssue[];
}

export interface WebAstroCrossExAccountHealth {
  account_mode: string | null;
  position_mode: string | null;
  margin_balance_usdt: number | null;
  maintenance_margin_usdt: number | null;
  maintenance_margin_rate: number | null;
  available_margin_usdt: number | null;
  active_positions_count: number;
  checked_at: string | null;
}

export interface WebAstroGateMonitorStatus {
  enabled: boolean;
  last_checked_at: string | null;
  poll_seconds: number;
  layer2_configured: boolean;
  layer2_source: "env" | "account_connection" | "none";
  layer2_state: GateLayer2State;
  layer2_message: string;
  layer2_account_label: string;
  layer2_credential_hint: string;
  total_cards: number;
  blocked_cards: number;
  warning_cards: number;
  ok_cards: number;
  gc_cards: number;
  crossex_account: WebAstroCrossExAccountHealth | null;
  account_issues: WebAstroCardGateIssue[];
}

export interface WebAstroGateHealthCardItem {
  card_id: string | null;
  snapshot_key: string;
  name: string;
  type: string;
  buy_ex: string;
  sell_ex: string;
  state: CardState;
  holding: boolean;
  wants_auto_open: boolean;
  leverage: number | null;
  max_trade_usdt: number | null;
  open_gate: WebAstroCardOpenGate;
}

export interface WebAstroGateHealthResponse {
  fetched_at_ms: number;
  refreshed: boolean;
  monitor_status: WebAstroGateMonitorStatus;
  cards: WebAstroGateHealthCardItem[];
}
export type OpStatus =
  | "submitting"
  | "confirmed"
  | "confirmed_by_recheck"
  | "failed"
  | "unknown"
  | "not_applied"
  | "diverged";

export type LiqLegSource = "live" | "live_cross_shared" | "theoretical" | "spot_exempt" | "missing";

export interface WebAstroCardRiskMetrics {
  is_estimate: boolean;
  data_source?: "live" | "theoretical";
  mmr_assumption_pct: number;
  liq_px_a: number | null;
  liq_px_b: number | null;
  liq_dist_pct_a: number | null;
  liq_dist_pct_b: number | null;
  liq_source_a?: LiqLegSource;
  liq_source_b?: LiqLegSource;
  margin_mode_a?: string | null;
  margin_mode_b?: string | null;
  live_mmr_pct_a?: number | null;
  live_mmr_pct_b?: number | null;
  account_mmr_pct_a?: number | null;
  account_mmr_pct_b?: number | null;
  account_label_a?: string | null;
  account_label_b?: string | null;
  account_stale_a?: boolean;
  account_stale_b?: boolean;
  gc_stress_up_pct?: number | null;
  gc_stress_up_label?: string | null;
  gc_stress_down_pct?: number | null;
  gc_stress_account_spread_pct?: number | null;
  gc_stress_card_spread_pct?: number | null;
  theoretical_price_inflation_warn?: boolean;
  theoretical_guide_note?: string | null;
  est_margin_usage_pct_a: number | null;
  est_margin_usage_pct_b: number | null;
  worst_liq_dist_pct: number | null;
  liq_level: LiqLevel;
  liq_note: string;
  adl_proxy_scope: "market";
  adl_proxy_score: number | null;
  adl_proxy_level: AdlLevel;
  adl_proxy_drivers: string[];
  adl_proxy_note: string;
  spot_exit_limit_severity?: "warn" | "danger" | "critical" | null;
  spot_exit_limit_brief?: string | null;
}

export interface WebAstroSpreadRationality {
  status: "ok" | "unavailable";
  basis: "open_entry" | "holding_close";
  funding_regime: "TAILWIND" | "TURNING_TAILWIND" | "TURNING_HEADWIND" | "HEADWIND" | "NEUTRAL" | string;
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
  locked_open_net_spread_pct?: number | null;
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
  verdict_code:
    | "DOUBLE_POSITIVE"
    | "TAILWIND"
    | "NEUTRAL_SAFE"
    | "BUFFER_AMPLE"
    | "BUFFER_MODERATE"
    | "BUFFER_THIN"
    | "BREAKEVEN_FIRST_SETTLE"
    | "NEGATIVE_NET_SPREAD"
    | "TARGET_CLOSE_REACHED"
    | "UNAVAILABLE"
    | string;
  verdict_label: string;
  verdict_tone: "green" | "blue" | "orange" | "red" | "default" | string;
}

export type IntervalTransitionPhase =
  | "STABLE"
  | "ESCALATING"
  | "JUST_ESCALATED"
  | "CAP_EXPANDED"
  | "REVERTING"
  | "JUST_REVERTED"
  | "STUCK_1H_LAG_BN"
  | string;

export type IntervalTransitionBadgeTone = "default" | "blue" | "green" | "orange" | "red" | "purple" | string;

export interface WebAstroIntervalTransition {
  phase: IntervalTransitionPhase;
  urgency: string;
  rule_family: string;
  current_interval_hours: number | null;
  target_interval_hours: number | null;
  settled_streak: number | null;
  required_streak: number | null;
  current_bar_qualifies: boolean | null;
  window_qualified_hours: number | null;
  window_required_hours: number | null;
  earliest_switch_cst: string | null;
  switch_overdue: boolean;
  anchor_exchange: string | null;
  history_ready: boolean;
  badge_text: string;
  badge_tone: IntervalTransitionBadgeTone;
  detail_text: string;
}

export type GuardianVerdict =
  | "EXIT_NOW"
  | "WATCH_REDUCE"
  | "FAVORABLE_HOLD"
  | "NEUTRAL_HOLD"
  | "DATA_INCOMPLETE";

export type GuardianSeverity = "red" | "yellow" | "green" | "neutral" | "incomplete";
export type GuardianEvidenceSeverity = "red" | "yellow" | "green" | "info";
export type GuardianHitScope =
  | "LONG_LEG"
  | "SHORT_LEG"
  | "BOTH_LEGS"
  | "ANCHOR_CONSTITUENT_VENUE"
  | "EXTERNAL_INFO";
export type GuardianMatchQuality = "EXACT_SYMBOL" | "BASE_WITH_CONTEXT" | "BASE_ONLY";
export type ConstituentLegStatus =
  | "ok"
  | "exempt_spot"
  | "exempt_hl"
  | "unsupported_404"
  | "missing_or_stale";
export type SourceHealthStatus = "ok" | "exempt" | "unsupported" | "stale" | "missing";
export type SafeCloseTrackStatus = "none" | "closing" | "completed_hygiene" | "residual_warn";

export interface GuardianEvidenceItem {
  rule_code: string;
  category: string;
  severity: GuardianEvidenceSeverity;
  title: string;
  detail: string;
  source: string;
  hit_scope?: GuardianHitScope | null;
  match_quality?: GuardianMatchQuality | null;
  venue?: string | null;
  observed_at?: string | null;
  event_time?: string | null;
  url?: string | null;
  dedup_key?: string | null;
  pushable?: boolean;
}

export interface GuardianLegConstituentView {
  leg: "A" | "B";
  side: "long" | "short";
  raw_exchange: string;
  canonical_exchange: string;
  is_gc_route: boolean;
  symbol: string;
  status: ConstituentLegStatus;
  source_origin: string;
  active_weights: Record<string, number>;
  zeroed_sources: string[];
  self_future_weight_pct: number;
  total_deriv_weight_pct: number;
  dominant_source?: string | null;
  observed_age_s?: number | null;
}

export interface GuardianAccountingView {
  close_spread_now: number | null;
  real_open_spread: number | null;
  adverse_dev_pct: number | null;
  target_close_pct: number | null;
  f24_pct: number | null;
  bleed_24h_usdt: number | null;
  remaining_gross_usdt: number | null;
  runway_h: number | null;
  runway_infinite: boolean;
  notional_a_usdt: number | null;
  notional_b_usdt: number | null;
  notional_imbalance_pct: number | null;
  anchor_overlap_pct: number | null;
  book_width_pct: number | null;
  recommended_slippage_buffer_pct: number;
}

export interface GuardianSourceHealth {
  source: string;
  critical: boolean;
  status: SourceHealthStatus;
  age_s: number | null;
  detail: string;
}

export interface GuardianSafeCloseHint {
  eligible: boolean;
  block_code: string;
  block_reason: string;
  recommended_buffer_pct: number;
  max_buffer_pct: number;
  active_safe_close_status: SafeCloseTrackStatus;
  hygiene_message: string;
}

export type GuardianWatchRole = "holding" | "ambush_open";

export interface WebAstroGuardianBadge {
  verdict: GuardianVerdict;
  severity: GuardianSeverity;
  label: string;
  primary_rule: string;
  primary_reason: string;
  bleed_24h_usdt: number | null;
  f24_pct: number | null;
  adverse_dev_pct: number | null;
  data_degraded: boolean;
  evidence_count: number;
  post_close_hygiene: boolean;
  hygiene_message: string;
  evaluated_at_ms: number;
  watch_role?: GuardianWatchRole;
  ambush_rule?: string;
}

export interface WebAstroGuardianDossier {
  card_id: string;
  card_name: string;
  holding: boolean;
  verdict: GuardianVerdict;
  severity: GuardianSeverity;
  action_headline: string;
  action_detail: string;
  primary_rule: string;
  primary_reason: string;
  data_degraded: boolean;
  degraded_reasons: string[];
  leg_a_constituents: GuardianLegConstituentView | null;
  leg_b_constituents: GuardianLegConstituentView | null;
  anchor_severed: boolean;
  anchor_severed_reasons: string[];
  accounting: GuardianAccountingView;
  evidences: GuardianEvidenceItem[];
  source_health: GuardianSourceHealth[];
  safe_close: GuardianSafeCloseHint;
  evaluated_at_ms: number;
  watch_role?: GuardianWatchRole;
  ambush_rule?: string;
}

export interface AstroStepTier {
  position_raw: string;
  pct: number | null;
  limit_usdt: number;
  is_active: boolean;
}

export interface WebAstroCard {
  id: string | null;
  name: string;
  type: string;
  buy_ex: string;
  sell_ex: string;
  venue_a: string;
  venue_b: string;
  route_variant: "gc" | "native";
  symbol_a: string | null;
  symbol_b: string | null;
  raw_symbol_a: string | null;
  raw_symbol_b: string | null;
  dex_a: string | null;
  dex_b: string | null;

  status: boolean;
  disable_open: boolean;
  disable_close: boolean;
  state: CardState;
  holding: boolean;
  leg_imbalance: boolean;

  open_condition_pct: number | null;
  close_condition_pct: number | null;
  open_auto: boolean;
  close_auto: boolean;
  raw_open_position: string | null;
  raw_close_position: string | null;
  ratio_mode: boolean;
  regression_value: string | null;
  rate_multiply: string | null;
  effective_ratio_scale: string | null;
  has_step_open?: boolean;
  has_step_close?: boolean;
  step_open_tiers?: AstroStepTier[];
  step_close_tiers?: AstroStepTier[];
  step_open_limit_usdt?: number | null;
  step_open_capped?: boolean;

  open_spread_now: number | null;
  close_spread_now: number | null;
  gap_to_open: number | null;
  gap_to_close: number | null;

  qty_a: number;
  qty_b: number;
  avg_open_a: number | null;
  avg_open_b: number | null;
  mark_price_a: number | null;
  mark_price_b: number | null;
  leg_a_notional: number | null;
  leg_b_notional: number | null;
  leg_a_mark_notional: number | null;
  leg_b_mark_notional: number | null;
  notional_usdt: number;
  utilization_pct: number | null;

  max_trade_usdt: number | null;
  min_notional: number | null;
  max_notional: number | null;
  leverage: number | null;

  unrealized_usdt: number | null;
  astro_profit: number | null;
  realized_profit: number | null;

  premium_pct_a: number | null;
  premium_pct_b: number | null;
  premium_raw_pct_a?: number | null;
  premium_raw_pct_b?: number | null;
  premium_source_a: PremiumSource;
  premium_source_b: PremiumSource;

  funding_rate_a: number | null;
  funding_rate_b: number | null;
  funding_diff_pct: number | null;
  funding_interval_h_a: number | null;
  funding_interval_h_b: number | null;
  funding_cap_pct_a?: number | null;
  funding_floor_pct_a?: number | null;
  funding_cap_pct_b?: number | null;
  funding_floor_pct_b?: number | null;
  net_funding_hourly_pct: number | null;
  next_funding_at_a: string | null;
  next_funding_at_b: string | null;
  next_settlement_in_s: number | null;
  interval_transition_a?: WebAstroIntervalTransition | null;
  interval_transition_b?: WebAstroIntervalTransition | null;
  rationality?: WebAstroSpreadRationality | null;

  risk: WebAstroCardRiskMetrics;
  open_gate?: WebAstroCardOpenGate | null;
  config_fingerprint: string;
  has_unresolved_op: boolean;
  unresolved_op_id: string | null;
  delete_eligible?: boolean;
  delete_block_reason?: string;
  guardian?: WebAstroGuardianBadge | null;

  upstream_order?: number | null;
  created_at_ms?: number | null;
  last_touched_at_ms?: number | null;
  last_touch_kind?: "created" | "draft_updated" | "params" | "control" | "safe_close" | "seen" | null;
  sort_created_key_ms?: number | null;
  snapshot_age_s: number | null;
  cache_age_ms: number | null;
  stale: boolean;
  metric_error: string;
  missing_fields: string[];
}

export interface WebAstroSwitchStatus {
  effective: boolean;
  env_enabled: boolean;
  runtime_enabled: boolean;
  dry_run_only: boolean;
  single_worker_ok: boolean;
  allow_enable_live: boolean;
  allow_delete_card?: boolean;
  delete_effective?: boolean;
  allow_safe_close?: boolean;
  safe_close_effective?: boolean;
  safe_close_max_buffer_pct?: number;
  confirm_delete?: boolean;
  confirm_toggle?: boolean;
  max_leverage: number;
  large_cap_usdt: number;
  est_mmr_pct: number;
  changed_at: number | null;
  changed_by: string;
  write_generation: number;
  reason: string;
}

export interface WebAstroCardsListResponse {
  cards: WebAstroCard[];
  total_count: number;
  filtered_count: number;
  fetched_at_ms: number;
  cache_age_ms: number | null;
  switch: WebAstroSwitchStatus;
  unknown_card_ids: string[];
  gate_monitor_status?: WebAstroGateMonitorStatus | null;
}

export interface WebAstroCardDetailResponse {
  card: WebAstroCard;
  fetched_at_ms: number;
  fresh: boolean;
  switch: WebAstroSwitchStatus;
}

export interface WebAstroCardToggleInput {
  field: CardToggleField;
  value: boolean;
}

export type ConditionInput = number | "Infinity" | "-Infinity";

export interface WebAstroCardParamChangesInput {
  open_condition_pct?: ConditionInput;
  close_condition_pct?: ConditionInput;
  max_trade_usdt?: number;
  min_notional?: number;
  max_notional?: number;
  leverage?: number;
}

export interface WebAstroCardSafeCloseInput {
  slippage_buffer_pct?: number | null;
}

export interface WebAstroSafeClosePreviewMeta {
  close_spread_now: number;
  target_close_pct: number;
  slippage_buffer_pct: number;
  recommended_buffer_pct: number;
  max_buffer_pct: number;
  book_width_pct: number | null;
  worst_extra_slippage_usdt: number | null;
  bleed_24h_usdt: number | null;
  notional_usdt: number;
  leg_imbalance: boolean;
  spot_exit_probe_unknown: boolean;
  ratio_mode: boolean;
  raw_close_target: string;
  ttl_seconds: number;
}

export interface WebAstroDiffItem {
  field: string;
  astro_key: string;
  label: string;
  before: string;
  after: string;
  raw_before: string | null;
  raw_after: string | null;
  ratio_multiplier: number | null;
  unit: string;
  direction: "tighten" | "loosen" | "neutral" | "enable" | "disable" | "delete";
}

export interface WebAstroCardPreviewRequest {
  kind: "control" | "params" | "delete" | "safe_close";
  toggle?: WebAstroCardToggleInput;
  changes?: WebAstroCardParamChangesInput;
  safe_close?: WebAstroCardSafeCloseInput;
}

export interface WebAstroCardPreviewResponse {
  card_id: string;
  card_name: string;
  kind: "control" | "params" | "delete" | "safe_close";
  changed: boolean;
  diff: WebAstroDiffItem[];
  warnings: string[];
  risk_level: CardRiskLevel;
  risk_flag_codes: string[];
  risk_reasons: string[];
  summary_bullets: string[];
  immediate_exec_warning: string | null;
  cooldown_seconds: number;
  requires_ack: boolean;
  requires_card_name: boolean;
  requires_immediate_exec_ack: boolean;
  allow_enable_live_blocked: boolean;
  allow_delete_card_blocked?: boolean;
  allow_safe_close_blocked?: boolean;
  is_l0_brake: boolean;
  preview_token: string | null;
  token_issued_at_ms: number | null;
  token_expires_at_ms: number | null;
  safe_close_meta?: WebAstroSafeClosePreviewMeta | null;
  card: WebAstroCard;
}

export interface WebAstroCardCommitRequest {
  kind: "control" | "params" | "delete" | "safe_close";
  idempotency_key: string;
  preview_token?: string | null;
  toggle?: WebAstroCardToggleInput;
  expected_value?: boolean;
  changes?: WebAstroCardParamChangesInput;
  safe_close?: WebAstroCardSafeCloseInput;
  confirm_card_name?: string;
  confirm_ack?: boolean;
  immediate_exec_ack?: boolean;
}

export interface WebAstroCardCommitResponse {
  ok: boolean;
  replayed: boolean;
  op_id: string;
  status: OpStatus;
  warning: string | null;
  card: WebAstroCard | null;
  deleted?: boolean;
  deleted_card_id?: string | null;
}

export interface WebAstroCardOpRecord {
  id: string;
  idempotency_key: string;
  created_at_ms: number;
  updated_at_ms: number;
  source: "web" | "web_l0" | "mobile_kill";
  session_hash_prefix: string;
  client_ip: string;
  browser_label: string;
  card_id: string;
  card_name: string;
  pair_type: string;
  kind: "control" | "params" | "switch" | "reconcile" | "delete" | "safe_close";
  risk_level: string;
  risk_flag_codes: string[];
  holding_at_write: boolean;
  diff: Array<Record<string, unknown>>;
  before_fp: string;
  after_fp: string;
  status: OpStatus;
  error_code: string;
  message: string;
}

export interface WebAstroCardOpsResponse {
  ops: WebAstroCardOpRecord[];
  total_returned: number;
}

export interface WebAstroCardReconcileResponse {
  op_id: string;
  card_id: string;
  status: "confirmed" | "not_applied" | "diverged";
  message: string;
  card: WebAstroCard | null;
  deleted?: boolean;
}

export class AstroCardApiError extends Error {
  status: number;
  code: string;
  opId: string | null;
  conflictCard: WebAstroCard | null;

  constructor(
    message: string,
    status: number,
    options?: { code?: string; opId?: string | null; conflictCard?: WebAstroCard | null }
  ) {
    super(message);
    this.name = "AstroCardApiError";
    this.status = status;
    this.code = options?.code ?? "";
    this.opId = options?.opId ?? null;
    this.conflictCard = options?.conflictCard ?? null;
  }
}

export function createIdempotencyKey(prefix = "web"): string {
  if (typeof crypto !== "undefined" && typeof crypto.randomUUID === "function") {
    return `${prefix}_${crypto.randomUUID()}`;
  }
  return `${prefix}_${Date.now().toString(36)}_${Math.random().toString(36).slice(2, 12)}`;
}

async function parseJsonOrThrow<T>(response: Response): Promise<T> {
  const text = await response.text();
  let data: Record<string, unknown> | null = null;
  if (text) {
    try {
      data = JSON.parse(text) as Record<string, unknown>;
    } catch {
      data = null;
    }
  }
  if (!response.ok) {
    const gatewayFallback =
      response.status === 502 || response.status === 503
        ? `服务重启中或暂不可达（HTTP ${response.status}），几秒后将自动恢复`
        : response.status === 504
          ? "网关响应超时（HTTP 504），请稍候或点击重试"
          : `请求失败（HTTP ${response.status}）`;
    const detail =
      (typeof data?.detail === "string" && data.detail) ||
      (typeof data?.message === "string" && data.message) ||
      gatewayFallback;
    const code = typeof data?.code === "string" ? data.code : "";
    const opId = typeof data?.op_id === "string" ? data.op_id : null;
    const conflictCard =
      data?.card && typeof data.card === "object" ? (data.card as WebAstroCard) : null;
    throw new AstroCardApiError(detail, response.status, { code, opId, conflictCard });
  }
  return (data ?? {}) as T;
}

function writeHeaders(): Record<string, string> {
  return {
    "Content-Type": "application/json",
    "X-Taoli-Intent": "astro-card-write",
  };
}

export async function fetchWebAstroCards(params?: {
  q?: string;
  exchange?: string;
  state?: string;
  type?: string;
  route?: string;
  fresh?: boolean;
}): Promise<WebAstroCardsListResponse> {
  const sp = new URLSearchParams();
  if (params?.q) sp.set("q", params.q);
  if (params?.exchange) sp.set("exchange", params.exchange);
  if (params?.state) sp.set("state", params.state);
  if (params?.type) sp.set("type", params.type);
  if (params?.route) sp.set("route", params.route);
  if (params?.fresh) sp.set("fresh", "true");
  const qs = sp.toString();
  const res = await sessionFetch(`${API_BASE}${qs ? `?${qs}` : ""}`);
  return parseJsonOrThrow<WebAstroCardsListResponse>(res);
}

export async function fetchWebAstroCardDetail(
  cardId: string,
  options?: { fresh?: boolean }
): Promise<WebAstroCardDetailResponse> {
  const qs = options?.fresh ? "?fresh=true" : "";
  const res = await sessionFetch(`${API_BASE}/${encodeURIComponent(cardId)}${qs}`);
  return parseJsonOrThrow<WebAstroCardDetailResponse>(res);
}

export async function fetchWebAstroCardGuardian(cardId: string): Promise<WebAstroGuardianDossier> {
  const res = await sessionFetch(`${API_BASE}/${encodeURIComponent(cardId)}/guardian`);
  return parseJsonOrThrow<WebAstroGuardianDossier>(res);
}

export async function previewWebAstroCard(
  cardId: string,
  payload: WebAstroCardPreviewRequest
): Promise<WebAstroCardPreviewResponse> {
  const res = await sessionFetch(`${API_BASE}/${encodeURIComponent(cardId)}/preview`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
  });
  return parseJsonOrThrow<WebAstroCardPreviewResponse>(res);
}

export async function commitWebAstroCard(
  cardId: string,
  payload: WebAstroCardCommitRequest
): Promise<WebAstroCardCommitResponse> {
  const res = await sessionFetch(`${API_BASE}/${encodeURIComponent(cardId)}/commit`, {
    method: "POST",
    headers: writeHeaders(),
    body: JSON.stringify(payload),
  });
  return parseJsonOrThrow<WebAstroCardCommitResponse>(res);
}

export async function reconcileWebAstroOp(opId: string): Promise<WebAstroCardReconcileResponse> {
  const res = await sessionFetch(`${API_BASE}/ops/${encodeURIComponent(opId)}/reconcile`, {
    method: "POST",
    headers: writeHeaders(),
    body: "{}",
  });
  return parseJsonOrThrow<WebAstroCardReconcileResponse>(res);
}

export type AstroTradeRoundStatus = "OPEN" | "CLOSED" | "CLOSED_DISAPPEARED";
export type AstroTradeOpenSource = "LIVE_OPEN" | "RECOVERED_ON_STARTUP";
export type AstroTradeFillEventType =
  | "OPEN"
  | "ADD"
  | "REDUCE"
  | "CLOSE"
  | "REBALANCE"
  | "RECOVERED_OPEN"
  | "CLOSE_DISAPPEARED";

export interface AstroTradeFillEventItem {
  event_id: string;
  round_id: string;
  card_id: string;
  event_type: AstroTradeFillEventType | string;
  observed_at_ms: number;
  qty_a_before: number;
  qty_b_before: number;
  qty_a_after: number;
  qty_b_after: number;
  delta_a: number;
  delta_b: number;
  avg_open_a: number | null;
  avg_open_b: number | null;
  notional_after: number;
  unrealized_usdt: number | null;
  open_spread_pct: number | null;
  close_spread_pct: number | null;
  leg_imbalance: boolean;
  card_state: string;
  snapshot: Record<string, unknown>;
}

export type AstroTradeReconcileStatus = "ESTIMATED" | "PARTIAL" | "SHARED_LEG" | "VERIFIED";

export interface AstroTradeJournalSummary {
  key_configured: boolean;
  verified_count: number;
  shared_count: number;
  partial_count: number;
  estimated_count: number;
  backfill_count?: number;
  verified_net_pnl_usdt: number;
  verified_trade_pnl_usdt: number;
  verified_funding_usdt: number;
  verified_fee_usdt: number;
  open_settled_net_pnl_usdt?: number;
  total_est_pnl_usdt: number;
  combined_pnl_usdt: number;
  last_reconciled_at_ms: number | null;
}

export interface AstroTradeReconcilePeer {
  round_id: string;
  card_name: string;
  leg: string;
  share_pct: number | null;
}

export interface AstroTradeLegBreakdown {
  exchange: string;
  symbol: string;
  position_side: "LONG" | "SHORT" | string;
  verified: boolean;
  open_avg: number | null;
  close_avg: number | null;
  open_qty: number | null;
  close_qty: number | null;
  trade_pnl: number | null;
  funding: number | null;
  fee: number | null;
  net_pnl: number | null;
}

export interface AstroTradeReconcileMeta {
  source?: string;
  account_label?: string;
  verified_legs?: string[];
  estimated_legs?: string[];
  shared_legs?: string[];
  shared_leg_peers?: AstroTradeReconcilePeer[];
  fee_unpriced_coins?: string[];
  est_pnl_source?: string;
  in_flight?: boolean;
  open_diff_s?: number;
  close_diff_s?: number;
  leg_breakdown?: {
    A?: AstroTradeLegBreakdown;
    B?: AstroTradeLegBreakdown;
  };
  [key: string]: unknown;
}

export interface AstroTradeRoundItem {
  round_id: string;
  card_id: string;
  card_name: string;
  pair_type: string;
  buy_ex: string;
  sell_ex: string;
  symbol_a: string | null;
  symbol_b: string | null;
  status: AstroTradeRoundStatus | string;
  open_source: AstroTradeOpenSource | string;
  opened_at_ms: number;
  closed_at_ms: number | null;
  close_reason: string | null;
  duration_s: number | null;
  fill_count: number;
  add_count: number;
  reduce_count: number;
  open_signal_id: string | null;
  open_snapshot_id?: number | null;
  open_signal_strategy: string | null;
  open_signal_trigger_mode: string | null;
  open_avg_a: number | null;
  open_avg_b: number | null;
  peak_notional_usdt: number;
  last_qty_a: number;
  last_qty_b: number;
  last_avg_open_a: number | null;
  last_avg_open_b: number | null;
  last_notional_usdt: number;
  last_unrealized_usdt: number | null;
  max_unrealized_usdt: number | null;
  min_unrealized_usdt: number | null;
  open_spread_pct: number | null;
  close_spread_pct: number | null;
  close_realized_profit: number | null;
  est_pnl_usdt: number | null;
  est_spread_capture_pct: number | null;
  reconcile_status?: AstroTradeReconcileStatus | string;
  reconciled_at_ms?: number | null;
  reconcile_error?: string | null;
  actual_open_avg_a?: number | null;
  actual_open_avg_b?: number | null;
  actual_close_avg_a?: number | null;
  actual_close_avg_b?: number | null;
  actual_open_spread_pct?: number | null;
  actual_close_spread_pct?: number | null;
  actual_spread_capture_pct?: number | null;
  actual_trade_pnl_usdt?: number | null;
  actual_funding_usdt?: number | null;
  actual_fee_usdt?: number | null;
  actual_net_pnl_usdt?: number | null;
  actual_trade_count?: number | null;
  actual_funding_count?: number | null;
  reconcile_meta?: AstroTradeReconcileMeta;
  open_snapshot: Record<string, unknown>;
  close_snapshot: Record<string, unknown> | null;
  updated_at_ms: number;
  events: AstroTradeFillEventItem[];
}

export interface AstroTradeJournalResponse {
  total: number;
  open_count: number;
  closed_count: number;
  disappeared_count: number;
  summary?: AstroTradeJournalSummary | null;
  items: AstroTradeRoundItem[];
}

export interface AstroTradeJournalReconcileRequest {
  round_id?: string | null;
  mode?: "unreconciled" | "all" | "open";
  force?: boolean;
}

export interface AstroTradeJournalReconcileResponse {
  ok: boolean;
  key_configured: boolean;
  account_label: string;
  status: string;
  message: string;
  checked_count: number;
  verified_count: number;
  shared_count: number;
  partial_count: number;
  estimated_count: number;
  failed_count: number;
  updated_round_ids: string[];
  errors: Array<Record<string, unknown>>;
}

export type AstroJournalSourceFilter = "ALL" | "LIVE" | "BACKFILL";

export interface AstroTradeJournalBackfillRequest {
  days?: number;
}

export interface AstroTradeJournalBackfillResponse {
  ok: boolean;
  key_configured: boolean;
  account_label: string;
  status: string;
  message: string;
  effective_days: number;
  scanned_count: number;
  excluded_live_overlap_count: number;
  matched_pairs_count: number;
  inserted_count: number;
  already_existed_count: number;
  unmatched_count: number;
}

export interface AstroJournalAnalyticsTradeExtreme {
  round_id: string;
  card_name: string;
  net_pnl_usdt: number;
}

export interface AstroJournalAnalyticsCounts {
  total: number;
  closed_verified_count: number;
  closed_shared_count: number;
  closed_clean_count: number;
  open_count: number;
  partial_count: number;
  estimated_closed_count: number;
  backfill_count: number;
  live_count: number;
}

export interface AstroJournalAnalyticsKpi {
  net_pnl_usdt: number;
  trade_pnl_usdt: number;
  funding_usdt: number;
  fee_usdt: number;
  open_settled_net_pnl_usdt: number;
  open_funding_usdt: number;
  open_fee_usdt: number;
  partial_net_pnl_usdt: number;
  estimated_pnl_usdt: number;
  win_count: number;
  loss_count: number;
  flat_count: number;
  win_rate_pct: number;
  profit_factor: number | null;
  profit_factor_infinite: boolean;
  avg_win_usdt: number | null;
  avg_loss_usdt: number | null;
  best_trade: AstroJournalAnalyticsTradeExtreme | null;
  worst_trade: AstroJournalAnalyticsTradeExtreme | null;
  avg_roi_pct: number | null;
  fee_drag_pct: number | null;
  fee_bps_on_notional: number | null;
  median_duration_h: number | null;
  net_pnl_per_hour_usdt: number | null;
  avg_single_leg_notional_usdt: number | null;
  net_yield_bps_per_leg_notional: number | null;
  avg_spread_capture_pct: number | null;
  max_drawdown_usdt: number;
}

export interface AstroJournalAnalyticsDailyPoint {
  day: string;
  label: string;
  count: number;
  trade_pnl_usdt: number;
  funding_usdt: number;
  fee_usdt: number;
  net_pnl_usdt: number;
  cumulative_net_pnl_usdt: number;
}

export interface AstroJournalAnalyticsBreakdownItem {
  key: string;
  label: string;
  count: number;
  win_count: number;
  win_rate_pct: number;
  net_pnl_usdt: number;
  trade_pnl_usdt: number;
  funding_usdt: number;
  fee_usdt: number;
  avg_duration_h: number;
}

export interface AstroJournalAnalyticsBreakdowns {
  by_strategy: AstroJournalAnalyticsBreakdownItem[];
  by_route: AstroJournalAnalyticsBreakdownItem[];
  by_symbol: AstroJournalAnalyticsBreakdownItem[];
  by_duration: AstroJournalAnalyticsBreakdownItem[];
}

export interface AstroJournalAnalyticsDiagnostic {
  key: string;
  tone: "success" | "warning" | "info";
  title: string;
  body: string;
}

export interface AstroTradeJournalAnalyticsResponse {
  timezone: string;
  filters: {
    days?: number | null;
    source?: AstroJournalSourceFilter;
    symbol?: string | null;
    strategy?: string | null;
  };
  counts: AstroJournalAnalyticsCounts;
  kpi: AstroJournalAnalyticsKpi;
  daily_series: AstroJournalAnalyticsDailyPoint[];
  breakdowns: AstroJournalAnalyticsBreakdowns;
  diagnostics: AstroJournalAnalyticsDiagnostic[];
}

export async function fetchWebAstroOps(params?: {
  limit?: number;
  card_id?: string;
  status?: string;
}): Promise<WebAstroCardOpsResponse> {
  const sp = new URLSearchParams();
  if (params?.limit) sp.set("limit", String(params.limit));
  if (params?.card_id) sp.set("card_id", params.card_id);
  if (params?.status) sp.set("status", params.status);
  const qs = sp.toString();
  const res = await sessionFetch(`${API_BASE}/ops${qs ? `?${qs}` : ""}`);
  return parseJsonOrThrow<WebAstroCardOpsResponse>(res);
}

export async function fetchWebAstroTradeJournal(params?: {
  status?: "ALL" | AstroTradeRoundStatus;
  card_id?: string;
  round_id?: string;
  symbol?: string;
  strategy?: string;
  days?: number;
  source?: AstroJournalSourceFilter;
  limit?: number;
  offset?: number;
  include_events?: boolean;
}): Promise<AstroTradeJournalResponse> {
  const sp = new URLSearchParams();
  if (params?.status && params.status !== "ALL") sp.set("status", params.status);
  if (params?.card_id) sp.set("card_id", params.card_id);
  if (params?.round_id) sp.set("round_id", params.round_id);
  if (params?.symbol) sp.set("symbol", params.symbol.trim());
  if (params?.strategy) sp.set("strategy", params.strategy);
  if (typeof params?.days === "number" && params.days > 0) sp.set("days", String(params.days));
  if (params?.source && params.source !== "ALL") sp.set("source", params.source);
  if (typeof params?.limit === "number") sp.set("limit", String(params.limit));
  if (typeof params?.offset === "number") sp.set("offset", String(params.offset));
  if (typeof params?.include_events === "boolean") {
    sp.set("include_events", params.include_events ? "true" : "false");
  }
  const qs = sp.toString();
  const res = await sessionFetch(`${API_BASE}/journal${qs ? `?${qs}` : ""}`);
  return parseJsonOrThrow<AstroTradeJournalResponse>(res);
}

export async function fetchWebAstroTradeJournalAnalytics(params?: {
  days?: number;
  source?: AstroJournalSourceFilter;
  symbol?: string;
  strategy?: string;
}): Promise<AstroTradeJournalAnalyticsResponse> {
  const sp = new URLSearchParams();
  if (typeof params?.days === "number" && params.days > 0) sp.set("days", String(params.days));
  if (params?.source && params.source !== "ALL") sp.set("source", params.source);
  if (params?.symbol) sp.set("symbol", params.symbol.trim());
  if (params?.strategy) sp.set("strategy", params.strategy);
  const qs = sp.toString();
  const res = await sessionFetch(`${API_BASE}/journal/analytics${qs ? `?${qs}` : ""}`);
  return parseJsonOrThrow<AstroTradeJournalAnalyticsResponse>(res);
}

export async function backfillWebAstroTradeJournalCrossEx(
  body: AstroTradeJournalBackfillRequest = { days: 90 }
): Promise<AstroTradeJournalBackfillResponse> {
  const res = await sessionFetch(`${API_BASE}/journal/backfill-crossex`, {
    method: "POST",
    headers: writeHeaders(),
    body: JSON.stringify(body),
  });
  return parseJsonOrThrow<AstroTradeJournalBackfillResponse>(res);
}

export async function reconcileWebAstroTradeJournal(
  body: AstroTradeJournalReconcileRequest = {}
): Promise<AstroTradeJournalReconcileResponse> {
  const res = await sessionFetch(`${API_BASE}/journal/reconcile`, {
    method: "POST",
    headers: writeHeaders(),
    body: JSON.stringify(body),
  });
  return parseJsonOrThrow<AstroTradeJournalReconcileResponse>(res);
}

export async function fetchWebAstroSwitch(): Promise<WebAstroSwitchStatus> {
  const res = await sessionFetch(`${API_BASE}/switch`);
  return parseJsonOrThrow<WebAstroSwitchStatus>(res);
}

export async function updateWebAstroSwitch(
  enabled: boolean,
  confirm = false
): Promise<WebAstroSwitchStatus> {
  const res = await sessionFetch(`${API_BASE}/switch`, {
    method: "PUT",
    headers: writeHeaders(),
    body: JSON.stringify({ enabled, confirm }),
  });
  return parseJsonOrThrow<WebAstroSwitchStatus>(res);
}

export async function updateWebAstroPreferences(patch: {
  confirm_delete?: boolean;
  confirm_toggle?: boolean;
}): Promise<WebAstroSwitchStatus> {
  const res = await sessionFetch(`${API_BASE}/preferences`, {
    method: "PUT",
    headers: writeHeaders(),
    body: JSON.stringify(patch),
  });
  return parseJsonOrThrow<WebAstroSwitchStatus>(res);
}

export async function fetchWebAstroGateHealth(): Promise<WebAstroGateHealthResponse> {
  const res = await sessionFetch(`${API_BASE}/gate-health`);
  return parseJsonOrThrow<WebAstroGateHealthResponse>(res);
}

export async function refreshWebAstroGateHealth(): Promise<WebAstroGateHealthResponse> {
  const res = await sessionFetch(`${API_BASE}/gate-refresh`, {
    method: "POST",
    headers: writeHeaders(),
    body: "{}",
  });
  return parseJsonOrThrow<WebAstroGateHealthResponse>(res);
}
