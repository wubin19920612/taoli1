import { sessionFetch } from "./auth";

export const MAX_ALERT_RULES = 40;
export const MAX_OPEN_POSITIONS = 100;
export const TEST_NOTIFY_COOLDOWN_SECONDS = 60;
export const MAX_LIST_EVENTS_LIMIT = 100;

export type RuleExchange = "binance" | "okx" | "both";
export type PositionExchange = "binance" | "okx";
export type MonitorUnderlying = "BTC" | "ETH";
export type OptionSide = "PUT" | "CALL";
export type SettlementType = "linear" | "inverse";
export type RegimeTarget = "extreme_cheap" | "cheap" | "normal" | "rich" | "extreme_rich";
export type RuleType =
  | "regime_shift"
  | "sell_put"
  | "sell_call"
  | "arb_cross"
  | "arb_parity"
  | "arb_calendar";
export type PositionStatus = "open" | "closed" | "expired";
export type PositionSide = "short" | "long";
export type DeliveryStatus = "shadow" | "delivery_unknown" | "sent" | "failed";
export type AlertSeverity = "info" | "warn" | "critical";
export type AlertSourceType = "rule" | "position" | "test";
export type AlertChannel = "live" | "shadow";
export type FeeCurrency = "USDT" | "BTC" | "ETH";
export type ItmStatus = "otm" | "near_strike" | "at_strike" | "itm" | "unknown";
export type DteMilestone = number | "expired";
export type EffectiveMonitorMode = "disabled" | "shadow" | "live";

/** 后端 DecimalStr 在 JSON 中统一序列化为十进制字符串。 */
export type DecimalStr = string;
export type DecimalInput = string | number;

/** 严格普通十进制数字格式（拒绝科学计数法如 1e-8、NaN、Infinity）。 */
export const PLAIN_DECIMAL_REGEX = /^-?(?:\d+(?:\.\d+)?|\.\d+)$/;

/**
 * 校验输入是否为合法且有限的普通十进制字符串（拒绝 1e-8、NaN、Infinity）。
 */
export function isPlainDecimalString(raw: unknown): raw is string {
  if (typeof raw !== "string") return false;
  const trimmed = raw.trim();
  if (!trimmed || !PLAIN_DECIMAL_REGEX.test(trimmed)) return false;
  return Number.isFinite(Number(trimmed));
}

/**
 * 将有限数值无损展开为普通十进制字符串（绝不产出科学计数法如 1e-8）。
 */
export function numberToPlainDecimalString(value: number): string | null {
  if (typeof value !== "number" || !Number.isFinite(value)) return null;
  if (Object.is(value, -0) || value === 0) return "0";
  const raw = String(value);
  if (PLAIN_DECIMAL_REGEX.test(raw)) return raw;
  const match = raw.match(/^(-?)(\d+)(?:\.(\d+))?[eE]([+-]?\d+)$/);
  if (!match) return null;
  const sign = match[1];
  const intPart = match[2];
  const fracPart = match[3] ?? "";
  const exp = Number.parseInt(match[4], 10);
  if (!Number.isFinite(exp)) return null;
  const digits = `${intPart}${fracPart}`;
  const decimalPos = intPart.length + exp;
  let result: string;
  if (decimalPos <= 0) {
    result = `0.${"0".repeat(-decimalPos)}${digits}`;
  } else if (decimalPos >= digits.length) {
    result = `${digits}${"0".repeat(decimalPos - digits.length)}`;
  } else {
    result = `${digits.slice(0, decimalPos)}.${digits.slice(decimalPos)}`;
  }
  if (result.includes(".")) {
    result = result.replace(/\.?0+$/, "");
  }
  if (!result || result === "0") return "0";
  return `${sign}${result}`;
}

/**
 * 精确比较两个合法普通十进制字符串（基于整数缩放，无 JS 浮点误差）。
 * 返回 -1 (a < b)、0 (a === b)、1 (a > b)。
 */
export function comparePlainDecimals(a: string, b: string): number {
  const splitParts = (raw: string): { neg: boolean; intPart: string; fracPart: string } => {
    const trimmed = raw.trim();
    const neg = trimmed.startsWith("-");
    const unsigned = neg ? trimmed.slice(1) : trimmed;
    const dotIdx = unsigned.indexOf(".");
    const intPart = (dotIdx >= 0 ? unsigned.slice(0, dotIdx) : unsigned) || "0";
    const fracPart = dotIdx >= 0 ? unsigned.slice(dotIdx + 1) : "";
    return { neg, intPart, fracPart };
  };
  const left = splitParts(a);
  const right = splitParts(b);
  const scale = Math.max(left.fracPart.length, right.fracPart.length);
  const toScaled = (p: { neg: boolean; intPart: string; fracPart: string }): bigint => {
    const combined = `${p.intPart}${p.fracPart.padEnd(scale, "0")}`;
    const magnitude = BigInt(combined);
    return p.neg && magnitude !== 0n ? -magnitude : magnitude;
  };
  const leftVal = toScaled(left);
  const rightVal = toScaled(right);
  if (leftVal < rightVal) return -1;
  if (leftVal > rightVal) return 1;
  return 0;
}

/**
 * 安全解析后端 DecimalStr 字符串或数值，不误判 "0" 为空，绝不对字符串直接调用 .toFixed()。
 */
export function parseDecimalStr(value: DecimalStr | number | null | undefined): number | null {
  if (value === null || value === undefined) return null;
  if (typeof value === "number") return Number.isFinite(value) ? value : null;
  if (typeof value !== "string") return null;
  const trimmed = value.trim();
  if (!trimmed) return null;
  const parsed = Number(trimmed);
  return Number.isFinite(parsed) ? parsed : null;
}

export function formatDecimalStr(
  value: DecimalStr | number | null | undefined,
  digits = 2,
  fixed = false
): string {
  const parsed = parseDecimalStr(value);
  if (parsed === null) return "—";
  return parsed.toLocaleString("zh-CN", {
    minimumFractionDigits: fixed ? digits : 0,
    maximumFractionDigits: digits
  });
}

export function formatSignedDecimalStr(
  value: DecimalStr | number | null | undefined,
  digits = 2,
  fixed = false
): string {
  const parsed = parseDecimalStr(value);
  if (parsed === null) return "—";
  const prefix = parsed > 0 ? "+" : "";
  return `${prefix}${formatDecimalStr(parsed, digits, fixed)}`;
}

export function formatDecimalPercent(
  value: DecimalStr | number | null | undefined,
  digits = 2,
  signed = false
): string {
  const parsed = parseDecimalStr(value);
  if (parsed === null) return "—";
  const prefix = signed && parsed > 0 ? "+" : "";
  return `${prefix}${formatDecimalStr(parsed, digits)}%`;
}

export interface OptionsMonitorSettings {
  enabled: boolean;
  poll_interval_seconds: number;
  default_cooldown_minutes: number;
  quiet_hours_enabled: boolean;
  quiet_start_hour_utc8: number;
  quiet_end_hour_utc8: number;
  quiet_allow_critical: boolean;
  max_notifications_per_cycle: number;
  retention_days: number;
  record_mobile: boolean;
}

export interface RegimeShiftRuleParams {
  target_regimes: RegimeTarget[];
  min_ivr_pct: number | null;
  max_ivr_pct: number | null;
  trigger_on_change_only: boolean;
}

export interface SellPutRuleParams<D = DecimalStr> {
  target_buy_price: D | null;
  min_net_apr_pct: D;
  min_dte_days: number;
  max_dte_days: number;
  min_abs_delta: number;
  max_abs_delta: number;
  max_spread_pct: D;
  otm_only: boolean;
  capital_usdt: D;
}

export interface SellCallRuleParams<D = DecimalStr> {
  holding_cost_usd: D | null;
  min_net_apr_pct: D;
  min_dte_days: number;
  max_dte_days: number;
  min_abs_delta: number;
  max_abs_delta: number;
  max_spread_pct: D;
  otm_only: boolean;
  holding_coin_qty: D;
}

export interface ArbCrossRuleParams<D = DecimalStr> {
  side: OptionSide | null;
  direction: "both" | "sell_binance_buy_okx" | "sell_okx_buy_binance";
  min_spot_hedged_edge_usd: D;
  max_coin_exposure: D;
  max_abs_delta: number;
  max_spread_pct: D;
  min_dte_days: number;
  max_dte_days: number;
}

export interface ArbParityRuleParams<D = DecimalStr> {
  min_basis_net_apr_pct: D | null;
  min_combined_ref_apr_pct: number | null;
  match_mode: "all" | "any";
  min_dte_days: number;
  max_dte_days: number;
  max_moneyness_pct: D;
  max_spread_pct: D;
}

export interface ArbCalendarRuleParams<D = DecimalStr> {
  side: OptionSide | null;
  min_iv_spread_pts: number;
  require_entry_credit: boolean;
  min_vol_crush_dn5_usd: D | null;
  near_min_dte_days: number;
  near_max_dte_days: number;
  far_min_dte_days: number;
  far_max_dte_days: number;
  min_dte_gap_days: number;
  max_moneyness_pct: D;
  max_spread_pct: D;
}

export type RuleParams<D = DecimalStr> =
  | RegimeShiftRuleParams
  | SellPutRuleParams<D>
  | SellCallRuleParams<D>
  | ArbCrossRuleParams<D>
  | ArbParityRuleParams<D>
  | ArbCalendarRuleParams<D>;

export type RuleParamsInput = RuleParams<DecimalInput>;

export interface OptionsAlertRuleCreate {
  name: string;
  rule_type: RuleType;
  enabled?: boolean;
  exchange: RuleExchange;
  underlying: MonitorUnderlying;
  params: RuleParamsInput;
  cooldown_minutes?: number;
  confirm_hits?: number;
}

export interface OptionsAlertRuleUpdate {
  expected_revision?: number | null;
  name?: string | null;
  enabled?: boolean | null;
  exchange?: RuleExchange | null;
  underlying?: MonitorUnderlying | null;
  params?: RuleParamsInput | Record<string, unknown> | null;
  cooldown_minutes?: number | null;
  confirm_hits?: number | null;
}

export interface OptionsAlertRuleRecord {
  id: string;
  name: string;
  rule_type: RuleType;
  enabled: boolean;
  exchange: RuleExchange;
  underlying: MonitorUnderlying;
  params: RuleParams<DecimalStr>;
  cooldown_minutes: number;
  confirm_hits: number;
  revision: number;
  created_at_ms: number;
  updated_at_ms: number;
}

export interface OptionsPositionCreate {
  exchange: PositionExchange;
  underlying: MonitorUnderlying;
  symbol: string;
  side: OptionSide;
  position_side: PositionSide;
  strike: DecimalInput;
  expiry_ms: number;
  unit: DecimalInput;
  settlement_type: SettlementType;
  quantity_contracts: DecimalInput;
  entry_price_usd: DecimalInput;
  entry_native_price?: DecimalInput | null;
  entry_fee_amount?: DecimalInput;
  entry_fee_currency?: FeeCurrency;
  opened_at_ms?: number | null;
  notes?: string;
  alerts_enabled?: boolean;
  cooldown_minutes?: number;
  remind_dte_hours?: number[];
  take_profit_pct?: DecimalInput | null;
  stop_loss_pct?: DecimalInput | null;
  itm_alert_buffer_pct?: DecimalInput | null;
  max_abs_delta_alert?: number | null;
}

export interface OptionsPositionUpdate {
  expected_revision?: number | null;
  quantity_contracts?: DecimalInput | null;
  entry_price_usd?: DecimalInput | null;
  entry_native_price?: DecimalInput | null;
  entry_fee_amount?: DecimalInput | null;
  entry_fee_currency?: FeeCurrency | null;
  notes?: string | null;
  alerts_enabled?: boolean | null;
  cooldown_minutes?: number | null;
  remind_dte_hours?: number[] | null;
  take_profit_pct?: DecimalInput | null;
  stop_loss_pct?: DecimalInput | null;
  itm_alert_buffer_pct?: DecimalInput | null;
  max_abs_delta_alert?: number | null;
}

export interface OptionsPositionCloseRequest {
  expected_revision?: number | null;
  close_price: DecimalInput;
  close_price_currency: FeeCurrency;
  close_fee_amount?: DecimalInput | null;
  close_fee_known?: boolean;
  closed_at_ms?: number | null;
  notes?: string | null;
}

export interface OptionsPositionValuation {
  quote_available: boolean;
  valuation_basis: string;
  pnl_basis_currency: string;
  close_price_usd: DecimalStr | null;
  close_native_price: DecimalStr | null;
  index_price_usd: DecimalStr | null;
  unrealized_pnl_usd: DecimalStr | null;
  unrealized_pnl_native: DecimalStr | null;
  pnl_pct: number | null;
  dte_hours: number;
  distance_to_strike_pct: number | null;
  itm_status: ItmStatus;
  abs_delta: number | null;
  quote_as_of_ms: number | null;
  stale: boolean;
  warnings: string[];
}

export interface OptionsPositionRecord {
  id: string;
  status: PositionStatus;
  exchange: PositionExchange;
  underlying: MonitorUnderlying;
  symbol: string;
  side: OptionSide;
  position_side: PositionSide;
  strike: DecimalStr;
  expiry_ms: number;
  unit: DecimalStr;
  settlement_type: SettlementType;
  contract_verified: boolean;
  quantity_contracts: DecimalStr;
  entry_price_usd: DecimalStr;
  entry_native_price: DecimalStr | null;
  entry_fee_amount: DecimalStr;
  entry_fee_currency: FeeCurrency;
  opened_at_ms: number;
  notes: string;
  alerts_enabled: boolean;
  alerts_config_corrupted: boolean;
  cooldown_minutes: number;
  remind_dte_hours: number[];
  dte_notified_hours: DteMilestone[];
  take_profit_pct: DecimalStr | null;
  stop_loss_pct: DecimalStr | null;
  itm_alert_buffer_pct: DecimalStr | null;
  max_abs_delta_alert: number | null;
  closed_at_ms: number | null;
  close_price: DecimalStr | null;
  close_price_currency: FeeCurrency | null;
  close_fee_amount: DecimalStr | null;
  close_fee_known: boolean;
  revision: number;
  created_at_ms: number;
  updated_at_ms: number;
  valuation?: OptionsPositionValuation | null;
}

export interface OptionsAlertEventRecord {
  id: number;
  event_key: string;
  source_type: AlertSourceType;
  source_id: string;
  trigger_kind: string;
  severity: AlertSeverity;
  exchange: string;
  underlying: string;
  symbol: string;
  title: string;
  message_text: string;
  payload_json: string;
  delivery_status: DeliveryStatus;
  delivery_error: string;
  created_at_ms: number;
  delivered_at_ms: number | null;
}

export interface OptionsMonitorStatusResponse {
  env_monitor_enabled: boolean;
  env_notify_enabled: boolean;
  feishu_live_send_enabled: boolean;
  feishu_webhook_configured: boolean;
  effective_mode: EffectiveMonitorMode;
  running: boolean;
  in_quiet_hours: boolean;
  settings: OptionsMonitorSettings;
  rules_total: number;
  rules_enabled: number;
  positions_open: number;
  positions_total: number;
  delivery_unknown_count: number;
  last_sent_at_ms: number | null;
  last_cycle_started_at_ms: number | null;
  last_cycle_finished_at_ms: number | null;
  last_cycle_ok: boolean | null;
  last_cycle_error: string | null;
  test_notify_cooldown_remaining_seconds: number;
}

export interface OptionsTestNotifyResponse {
  ok: boolean;
  delivery_status: DeliveryStatus;
  event_id: number | null;
  message: string;
  cooldown_remaining_seconds: number;
}

export interface DeleteMonitorResourceResponse {
  deleted: boolean;
  id: string;
}

export interface ListPositionsParams {
  status?: PositionStatus;
  with_valuation?: boolean;
}

export interface ListEventsParams {
  limit?: number;
  source_type?: AlertSourceType;
  delivery_status?: DeliveryStatus;
}

export type OptionsMonitorSettingsPatch = Partial<OptionsMonitorSettings>;

export interface QuickPositionDraft {
  exchange: PositionExchange;
  underlying: MonitorUnderlying;
  symbol: string;
  side: OptionSide;
  position_side: PositionSide;
  strike?: DecimalStr | null;
  expiry_ms?: number | null;
  unit?: DecimalStr | null;
  settlement_type?: SettlementType;
  quantity_contracts?: DecimalStr | null;
  entry_price_usd?: DecimalStr | null;
  entry_native_price?: DecimalStr | null;
  nonce: number;
}

export class OptionsMonitorApiError extends Error {
  public readonly status: number;
  public readonly retryAfterSeconds?: number;

  constructor(message: string, status: number, retryAfterSeconds?: number) {
    super(message);
    this.name = "OptionsMonitorApiError";
    this.status = status;
    this.retryAfterSeconds = retryAfterSeconds;
  }
}

const MONITOR_BASE = "/api/options/radar/monitor";

function clampRetrySeconds(seconds: number): number | undefined {
  if (!Number.isFinite(seconds) || seconds <= 0) return undefined;
  return Math.min(Math.ceil(seconds), 3600);
}

function parseRetryAfterSeconds(response: Response, body: unknown): number | undefined {
  const headerVal = response.headers?.get?.("Retry-After")?.trim();
  if (headerVal) {
    if (/^\d+$/.test(headerVal)) {
      const parsed = clampRetrySeconds(Number.parseInt(headerVal, 10));
      if (parsed !== undefined) return parsed;
    } else {
      const dateMs = Date.parse(headerVal);
      if (Number.isFinite(dateMs)) {
        const diffSec = Math.ceil((dateMs - Date.now()) / 1000);
        const parsed = clampRetrySeconds(diffSec);
        if (parsed !== undefined) return parsed;
      }
    }
  }
  if (body && typeof body === "object") {
    const record = body as Record<string, unknown>;
    const directCandidates = [record.retry_after_seconds, record.cooldown_remaining_seconds];
    for (const item of directCandidates) {
      if (typeof item === "number") {
        const parsed = clampRetrySeconds(item);
        if (parsed !== undefined) return parsed;
      }
    }
    const detail = record.detail;
    if (detail && typeof detail === "object") {
      const detailRec = detail as Record<string, unknown>;
      for (const item of [detailRec.retry_after_seconds, detailRec.cooldown_remaining_seconds]) {
        if (typeof item === "number") {
          const parsed = clampRetrySeconds(item);
          if (parsed !== undefined) return parsed;
        }
      }
    }
    const detailText = typeof detail === "string"
      ? detail
      : detail && typeof detail === "object" && typeof (detail as { message?: unknown }).message === "string"
        ? (detail as { message: string }).message
        : null;
    if (detailText) {
      const match = detailText.match(/(\d+)\s*(?:s|sec|seconds?|秒)/i);
      if (match) {
        const parsed = clampRetrySeconds(Number.parseInt(match[1], 10));
        if (parsed !== undefined) return parsed;
      }
    }
  }
  return undefined;
}

function extractDetailMessage(body: unknown, status: number): string {
  if (status === 401) return "登录已失效，请重新登录。";
  if (body && typeof body === "object" && "detail" in body) {
    const detail = (body as { detail?: unknown }).detail;
    if (typeof detail === "string" && detail.trim()) {
      return detail;
    }
    if (Array.isArray(detail)) {
      const parts = detail
        .map((item) => (item && typeof item === "object" && "msg" in item && typeof item.msg === "string" ? item.msg : null))
        .filter((msg): msg is string => Boolean(msg));
      if (parts.length > 0) return parts.join("；");
    }
    if (detail && typeof detail === "object" && "message" in detail && typeof (detail as { message?: unknown }).message === "string") {
      return (detail as { message: string }).message;
    }
  }
  if (status === 409) return "数据修订号冲突，可能已被其他操作修改，请刷新后重试。";
  if (status === 429) return "测试推送仍在冷却中，请稍后再试。";
  return `期权监控请求失败（HTTP ${status}）`;
}

async function requestJson<T>(
  path: string,
  options: {
    method?: "GET" | "POST" | "PUT" | "PATCH" | "DELETE";
    params?: Record<string, string | number | boolean | null | undefined>;
    body?: unknown;
    signal?: AbortSignal;
  } = {}
): Promise<T> {
  const query = new URLSearchParams();
  if (options.params) {
    for (const [key, value] of Object.entries(options.params)) {
      if (value !== undefined && value !== null && value !== "") {
        query.set(key, String(value));
      }
    }
  }
  const suffix = query.toString();
  const url = `${MONITOR_BASE}${path}${suffix ? `?${suffix}` : ""}`;
  const init: RequestInit = {
    method: options.method ?? "GET",
    signal: options.signal
  };
  if (options.body !== undefined) {
    init.headers = { "Content-Type": "application/json" };
    init.body = JSON.stringify(options.body);
  }
  const response = await sessionFetch(url, init);
  if (!response.ok) {
    const body = await response.json().catch(() => null);
    const retryAfterSeconds = response.status === 429
      ? parseRetryAfterSeconds(response, body)
      : undefined;
    throw new OptionsMonitorApiError(
      extractDetailMessage(body, response.status),
      response.status,
      retryAfterSeconds
    );
  }
  return response.json() as Promise<T>;
}

function isValidStatusPayload(value: unknown): value is OptionsMonitorStatusResponse {
  if (!value || typeof value !== "object" || Array.isArray(value)) return false;
  const record = value as Record<string, unknown>;
  if (!record.settings || typeof record.settings !== "object" || Array.isArray(record.settings)) {
    return false;
  }
  const settings = record.settings as Record<string, unknown>;
  return typeof settings.enabled === "boolean" && typeof record.effective_mode === "string";
}

export async function getOptionsMonitorStatus(signal?: AbortSignal): Promise<OptionsMonitorStatusResponse> {
  const payload = await requestJson<unknown>("/status", { signal });
  if (!isValidStatusPayload(payload)) {
    throw new Error("期权雷达监控状态响应格式无效");
  }
  return payload;
}

export function updateOptionsMonitorSettings(
  settings: OptionsMonitorSettings,
  signal?: AbortSignal
): Promise<OptionsMonitorSettings> {
  return requestJson<OptionsMonitorSettings>("/settings", {
    method: "PUT",
    body: settings,
    signal
  });
}

export function patchOptionsMonitorSettings(
  patch: OptionsMonitorSettingsPatch,
  signal?: AbortSignal
): Promise<OptionsMonitorSettings> {
  return requestJson<OptionsMonitorSettings>("/settings", {
    method: "PATCH",
    body: patch,
    signal
  });
}

export function patchOptionsMonitorEnabled(
  enabled: boolean,
  signal?: AbortSignal
): Promise<OptionsMonitorSettings> {
  return patchOptionsMonitorSettings({ enabled }, signal);
}

export function listOptionsMonitorRules(signal?: AbortSignal): Promise<OptionsAlertRuleRecord[]> {
  return requestJson<OptionsAlertRuleRecord[]>("/rules", { signal });
}

export function createOptionsMonitorRule(
  payload: OptionsAlertRuleCreate,
  signal?: AbortSignal
): Promise<OptionsAlertRuleRecord> {
  return requestJson<OptionsAlertRuleRecord>("/rules", {
    method: "POST",
    body: payload,
    signal
  });
}

export function updateOptionsMonitorRule(
  ruleId: string,
  payload: OptionsAlertRuleUpdate,
  signal?: AbortSignal
): Promise<OptionsAlertRuleRecord> {
  return requestJson<OptionsAlertRuleRecord>(`/rules/${encodeURIComponent(ruleId)}`, {
    method: "PUT",
    body: payload,
    signal
  });
}

export function deleteOptionsMonitorRule(
  ruleId: string,
  signal?: AbortSignal
): Promise<DeleteMonitorResourceResponse> {
  return requestJson<DeleteMonitorResourceResponse>(`/rules/${encodeURIComponent(ruleId)}`, {
    method: "DELETE",
    signal
  });
}

export function listOptionsMonitorPositions(
  params: ListPositionsParams = {},
  signal?: AbortSignal
): Promise<OptionsPositionRecord[]> {
  return requestJson<OptionsPositionRecord[]>("/positions", {
    params: {
      status: params.status,
      with_valuation: params.with_valuation
    },
    signal
  });
}

export function createOptionsMonitorPosition(
  payload: OptionsPositionCreate,
  signal?: AbortSignal
): Promise<OptionsPositionRecord> {
  return requestJson<OptionsPositionRecord>("/positions", {
    method: "POST",
    body: payload,
    signal
  });
}

export function updateOptionsMonitorPosition(
  posId: string,
  payload: OptionsPositionUpdate,
  signal?: AbortSignal
): Promise<OptionsPositionRecord> {
  return requestJson<OptionsPositionRecord>(`/positions/${encodeURIComponent(posId)}`, {
    method: "PUT",
    body: payload,
    signal
  });
}

export function closeOptionsMonitorPosition(
  posId: string,
  payload: OptionsPositionCloseRequest,
  signal?: AbortSignal
): Promise<OptionsPositionRecord> {
  return requestJson<OptionsPositionRecord>(`/positions/${encodeURIComponent(posId)}/close`, {
    method: "POST",
    body: payload,
    signal
  });
}

export function deleteOptionsMonitorPosition(
  posId: string,
  signal?: AbortSignal
): Promise<DeleteMonitorResourceResponse> {
  return requestJson<DeleteMonitorResourceResponse>(`/positions/${encodeURIComponent(posId)}`, {
    method: "DELETE",
    signal
  });
}

export function listOptionsMonitorEvents(
  params: ListEventsParams = {},
  signal?: AbortSignal
): Promise<OptionsAlertEventRecord[]> {
  return requestJson<OptionsAlertEventRecord[]>("/events", {
    params: {
      limit: params.limit ?? 50,
      source_type: params.source_type,
      delivery_status: params.delivery_status
    },
    signal
  });
}

export function sendOptionsMonitorTestNotify(signal?: AbortSignal): Promise<OptionsTestNotifyResponse> {
  return requestJson<OptionsTestNotifyResponse>("/test-notify", {
    method: "POST",
    signal
  });
}
