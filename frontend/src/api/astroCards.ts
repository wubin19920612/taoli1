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

export interface WebAstroCardRiskMetrics {
  is_estimate: true;
  mmr_assumption_pct: number;
  liq_px_a: number | null;
  liq_px_b: number | null;
  liq_dist_pct_a: number | null;
  liq_dist_pct_b: number | null;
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
  rationality?: WebAstroSpreadRationality | null;

  risk: WebAstroCardRiskMetrics;
  open_gate?: WebAstroCardOpenGate | null;
  config_fingerprint: string;
  has_unresolved_op: boolean;
  unresolved_op_id: string | null;
  delete_eligible?: boolean;
  delete_block_reason?: string;

  upstream_order?: number | null;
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
  kind: "control" | "params" | "delete";
  toggle?: WebAstroCardToggleInput;
  changes?: WebAstroCardParamChangesInput;
}

export interface WebAstroCardPreviewResponse {
  card_id: string;
  card_name: string;
  kind: "control" | "params" | "delete";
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
  is_l0_brake: boolean;
  preview_token: string | null;
  token_issued_at_ms: number | null;
  token_expires_at_ms: number | null;
  card: WebAstroCard;
}

export interface WebAstroCardCommitRequest {
  kind: "control" | "params" | "delete";
  idempotency_key: string;
  preview_token?: string | null;
  toggle?: WebAstroCardToggleInput;
  expected_value?: boolean;
  changes?: WebAstroCardParamChangesInput;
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
  kind: "control" | "params" | "switch" | "reconcile" | "delete";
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
    const detail =
      (typeof data?.detail === "string" && data.detail) ||
      (typeof data?.message === "string" && data.message) ||
      `请求失败（HTTP ${response.status}）`;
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
}): Promise<WebAstroCardsListResponse> {
  const sp = new URLSearchParams();
  if (params?.q) sp.set("q", params.q);
  if (params?.exchange) sp.set("exchange", params.exchange);
  if (params?.state) sp.set("state", params.state);
  if (params?.type) sp.set("type", params.type);
  if (params?.route) sp.set("route", params.route);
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
