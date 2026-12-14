import { sessionFetch } from "./auth";

type Num = number | null;
type Text = string | null;
export type LiveExecResult<T> = { available: true; data: T } | { available: false; error: string };
export interface LivePeriod {
  net_usd: Num; fees_usd: Num; funding_usd: Num; trades: Num; wins: Num;
  daily_loss_limit_usd?: Num; total_loss_limit_usd?: Num;
}
export interface LiveAccount {
  equity_usd: Num; baseline_usd: Num; drop_usd: Num; margin_multiple: Num; ok: boolean | null; error: Text;
}
export type LiveOpeningSkipReason = "book_skew" | "book_stale" | "funding_diff" | "baseline_not_flat"
  | "not_single_venue_outlier" | "too_few_venues" | "size_too_small" | "oi_missing"
  | "mapping_ratio_mismatch" | "identity_price_mismatch" | "volume_too_low" | "volume_unknown"
  | "category_unconfirmed" | "tick_too_coarse" | "exchange_open_excluded";
export interface LiveSummary {
  generated_at: Text; mode: "shadow" | "live" | null; halted: boolean | null; halt_reason: Text;
  stop_file: boolean | null; opening_paused?: boolean | null; opening_paused_reason: Text;
  auto_opening_paused?: boolean | null;
  manual_open_enabled?: boolean | null;
  manual_open_mode?: "off" | "shadow" | "live" | null;
  risk_stop_reasons?: string[] | null;
  caps: { leg_max_usd: Num; total_max_usd: Num; total_open_usd: Num; equity_drop_max_usd: Num; max_pairs: Num; open_pairs: Num; manual_max_open_pairs?: Num } | null;
  accounts: { crossex: LiveAccount | null; bitget: LiveAccount | null } | null;
  today: LivePeriod | null; total: LivePeriod | null;
  fees: { crossex_taker: Num; bitget_taker: Num } | null; last_error: Text;
  stop_locks?: Record<string, string[]> | null;
  baseline_ready_pairs?: Num; structural_spread_pairs?: Num; cooldown_pairs?: Num;
  opening_skip_counts?: Record<string, Num> | null;
  config_version?: Num;
  equity_baseline_revision?: Num;
  liabilities?: { exchange_type: string; coin: string; liability: string | number; route?: string; source_field?: string }[] | null;
  effective_risk_limits?: { max_equity_drop_usd: Num; daily_loss_stop_usd: Num; total_loss_stop_usd: Num } | null;
}
interface Leg {
  exchange: Text; side: "long" | "short" | null; qty: Num;
}
interface LiveOpeningSnapshot {
  baseline_bps?: Num; excess_bps?: Num; funding_cost_bps?: Num;
  open_book_skew_ms?: Num; close_book_skew_ms?: Num;
}
export interface LivePosition extends LiveOpeningSnapshot {
  id: string; symbol: Text; opened_at: Text; held_seconds: Num;
  origin?: "auto" | "manual" | null;
  exit_profile?: Text;
  legs: (Leg & {
    route: Text; entry_price: Num; notional_usd: Num; mark_price: Num;
    raw_symbol?: Text; native_base?: Text; quantity_multiplier?: Num; native_qty?: Num; native_entry_price?: Num;
  })[] | null;
  entry_spread_bps: Num; current_spread_bps: Num; unrealized_usd: Num; unrealized_bps: Num;
  next_funding_at: Text; stop_distance_bps: Num; max_hold_at: Text;
  status: "opening" | "open" | "closing" | "one_leg" | null;
}
export interface LiveTrade extends LiveOpeningSnapshot {
  id: string; symbol: Text; pair: Text; opened_at: Text; closed_at: Text; held_seconds: Num;
  origin?: "auto" | "manual" | null;
  exit_profile?: Text;
  legs: (Leg & { entry_vwap: Num; exit_vwap: Num })[] | null;
  entry_spread_bps: Num; gross_usd?: Num; fees_usd: Num; funding_usd: Num; net_usd: Num; net_bps: Num; exit_reason: Text;
  sim: { net_bps: Num; gross_bps: Num } | null; slippage_bps: Num;
  leg_send_gap_ms: Num; leg_fill_gap_ms: Num; one_leg_incident: boolean | null;
  filled?: boolean | null;
  cancel_reason?: Text;
  entry_mode?: Text;
}
export interface LiveGroup { key: Text; n: Num; net_usd: Num; mean_bps: Num; win_rate: Num }
export interface LiveStats {
  days: Num; n: Num; histogram: { lo: number; hi: number; count: number }[] | null;
  by_symbol: LiveGroup[] | null; by_pair: LiveGroup[] | null;
  by_exit_reason: LiveGroup[] | null; by_spread_tier: LiveGroup[] | null;
  vs_sim: { n: Num; slippage_bps_p50: Num; slippage_bps_p90: Num;
    leg_fill_gap_ms_p50: Num; leg_fill_gap_ms_p90: Num; one_leg_rate: Num } | null;
}
export interface LiveResources { summary: LiveSummary | null; positions: LivePosition[] | null; trades: LiveTrade[] | null; stats: LiveStats | null }
export type LiveResource = keyof LiveResources;

export interface LiveConfigRule { default: number; min: number; max: number | null; integer: boolean }
export interface LiveConfig {
  version: number; values: Record<string, number>; fallback: boolean; schema: Record<string, LiveConfigRule>;
}
export interface LiveConfigAudit {
  version: number; at: string; source: string; old: Record<string, number>; new: Record<string, number>;
  error?: "version_conflict"; expected_version?: number; current_version?: number;
}
export type LiveCategory = "crypto" | "listed_equity" | "pre_ipo" | "commodity" | "unconfirmed";
export interface LiveUniverseMarket {
  market_key: string; raw_symbol: string; exchange: string; category: LiveCategory;
  effective_category: LiveCategory; underlying_market: "US" | "KRX" | null;
  volume_usd: Num; volume_basis: Text; at: Text; selected: boolean; eligible: boolean; needs_classification: boolean;
}
export interface LiveUniverse {
  base: string; status: string; category: LiveCategory; excluded: boolean; underlying_market: "US" | "KRX" | null;
  markets: LiveUniverseMarket[];
}
export interface LiveMapping {
  id: string; base: string; status: "pending" | "confirmed" | "rejected"; multiplier: string; at: Text; ratio: Num;
  legs: { market_key: string; raw_base: string; quantity_multiplier: Num }[];
}
export interface LiveExternalIdentity {
  route: string; exchange_type: string; business: string; symbol: string; quote: string; dex: string;
}
export interface LiveExternalContract {
  identity: LiveExternalIdentity; raw_base: string; registered: boolean; forbidden: boolean;
  revision: number; registered_at: number; updated_at: number;
}
export interface LiveFlattenStatus {
  program_flat?: boolean | null; account_flat?: boolean | null; captured_at?: number | null;
}
export interface LiveExternalPositions {
  status?: string; contracts: LiveExternalContract[];
  income?: LiveProgramIncome | null;
  flatten_status?: LiveFlattenStatus | null;
}
export interface LiveExternalLiability {
  exchange_type: string; coin: string; cap: string | null; reason: string; registered_at: number | string;
  liability: string | number | null; within_cap: boolean | null;
}
export interface LiveExternalLiabilities { revision: number; items: LiveExternalLiability[] }
export interface LiveProgramIncome {
  verified?: boolean | null; reason?: Text; at?: Num; scope?: Text; day?: Text;
  captured_at?: Num; snapshot_version?: Num; revision?: Num; equity_revision?: Num;
  program_daily?: Text; program_total?: Text; program_funding_total?: Text; program_upnl?: Text;
  program_journal?: Text;
}
export interface LiveRemotePosition {
  position_key: string; route: string; symbol: string; side: string;
  exchange_type?: Text; business?: Text; quote?: Text; dex?: Text; identity_verified?: boolean | null;
  quantity?: Text; entry_price?: Text; mark_price?: Text;
  unrealized_pnl_native?: Text; unrealized_pnl_usd?: Text;
  valuation?: Text; valuation_verified?: boolean | null; valuation_error?: Text; ownership?: Text;
  snapshot_at?: Text; snapshot_version?: Num; stale?: boolean | null;
}
export interface LiveRemotePositions {
  available: boolean; positions: LiveRemotePosition[];
  snapshot_at?: Text; snapshot_version?: Num; stale?: boolean | null;
}
export interface LiveAdminResources {
  config: LiveConfig; "config/audit": LiveConfigAudit[]; universe: LiveUniverse[]; mappings: LiveMapping[];
  "external-positions": LiveExternalPositions;
  "external-liabilities": LiveExternalLiabilities;
  "remote-positions": LiveRemotePositions;
}
export type LiveAdminResource = keyof LiveAdminResources;

const readErrors: Record<string, string> = {
  not_configured: "未配置", timeout: "请求超时", unreachable: "上游不可达", invalid_json: "数据格式异常",
  invalid_configuration: "配置无效", request_failed: "请求失败",
};
export function liveAdminReadError(reason: string): string {
  const status = /^upstream_http_(\d{3})$/.exec(reason);
  return readErrors[reason] ?? (status ? `上游响应异常 ${status[1]}` : "服务不可用");
}

function isObject(value: unknown): value is Record<string, unknown> {
  return value !== null && typeof value === "object" && !Array.isArray(value);
}
function optionalFields(value: Record<string, unknown>, fields: string[], kind: "string" | "number" | "boolean"): boolean {
  return fields.every(key => value[key] == null || typeof value[key] === kind);
}
function remoteShape(value: unknown): boolean {
  const metadata = (row: Record<string, unknown>) => optionalFields(row, ["snapshot_at"], "string")
    && optionalFields(row, ["snapshot_version"], "number") && optionalFields(row, ["stale"], "boolean");
  return isObject(value) && typeof value.available === "boolean" && metadata(value)
    && Array.isArray(value.positions) && value.positions.every(row => isObject(row)
      && ["position_key", "route", "symbol", "side"].every(key => typeof row[key] === "string" && row[key] !== "")
      && metadata(row) && optionalFields(row, ["identity_verified", "valuation_verified"], "boolean")
      && optionalFields(row, ["exchange_type", "business", "quote", "dex", "quantity", "entry_price", "mark_price",
        "unrealized_pnl_native", "unrealized_pnl_usd", "valuation", "valuation_error", "ownership"], "string"));
}

interface LiabilityDecimal { digits: string; magnitude: bigint }
function parseLiabilityDecimal(value: string): LiabilityDecimal | null {
  if (!/^\+?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?$/.test(value) || /\s/.test(value)) return null;
  const [coefficient, exponent = "0"] = value.replace(/^\+/, "").toLowerCase().split("e");
  const [whole, fraction = ""] = coefficient.split(".");
  const digits = (whole + fraction).replace(/^0+/, "");
  return { digits, magnitude: BigInt(digits.length) + BigInt(exponent) - BigInt(fraction.length) };
}

function compareLiabilityDecimals(left: LiabilityDecimal, right: LiabilityDecimal): number {
  if (!left.digits || !right.digits) return left.digits ? 1 : right.digits ? -1 : 0;
  if (left.magnitude !== right.magnitude) return left.magnitude < right.magnitude ? -1 : 1;
  // Pad only the significant digits, never the exponent; quantities stay exact even at tiny scales.
  const length = Math.max(left.digits.length, right.digits.length);
  const a = left.digits.padEnd(length, "0");
  const b = right.digits.padEnd(length, "0");
  return a === b ? 0 : a < b ? -1 : 1;
}

export function validLiabilityCap(value: string): boolean {
  if (value.length > 80) return false;
  const decimal = parseLiabilityDecimal(value);
  return decimal !== null && decimal.digits !== ""
    && compareLiabilityDecimals(decimal, { digits: "1000", magnitude: 4n }) <= 0;
}

function verifiedLiabilityStatus(row: LiveExternalLiability): boolean | null {
  if (row.liability === null || row.cap === null || row.within_cap === null) return null;
  const liability = parseLiabilityDecimal(String(row.liability));
  const cap = parseLiabilityDecimal(row.cap);
  if (!liability || !cap) return null;
  const withinCap = compareLiabilityDecimals(liability, cap) <= 0;
  return withinCap === row.within_cap ? withinCap : null;
}

function liabilitiesShape(value: unknown): boolean {
  if (!isObject(value) || !Number.isSafeInteger(value.revision) || Number(value.revision) < 0
      || !Array.isArray(value.items)) return false;
  const identities = new Set<string>();
  return value.items.every(row => {
    if (!isObject(row) || !["exchange_type", "coin", "reason"].every(key => typeof row[key] === "string" && row[key] !== "")
        || !(row.cap === null || typeof row.cap === "string" && validLiabilityCap(row.cap))
        || !(row.within_cap === null || typeof row.within_cap === "boolean")
        || !(row.liability === null || (typeof row.liability === "string" || typeof row.liability === "number")
          && parseLiabilityDecimal(String(row.liability)) !== null)
        || !(typeof row.registered_at === "number" && Number.isFinite(row.registered_at)
          || typeof row.registered_at === "string" && Number.isFinite(Date.parse(row.registered_at)))) return false;
    const identity = JSON.stringify([row.exchange_type, row.coin]);
    if (identities.has(identity)) return false;
    identities.add(identity);
    return true;
  });
}

export async function getLiveExecAdmin<K extends LiveAdminResource>(
  resource: K, signal: AbortSignal,
): Promise<LiveExecResult<LiveAdminResources[K]>> {
  try {
    const response = resource === "external-liabilities"
      ? await fetch(new URL(`/api/live-exec/${resource}`, window.location.origin).toString(), {
        signal, credentials: "same-origin", cache: "no-store",
      })
      : await sessionFetch(`/api/live-exec/${resource}`, { signal });
    if (!response.ok) return { available: false, error: "request_failed" };
    const result = await response.json();
    if (result?.available === false) return { available: false, error: String(result.error ?? "request_failed") };
    const data = result?.data;
    const shapeOk = resource === "config"
      ? data && Number.isInteger(data.version) && data.values && data.schema && typeof data.fallback === "boolean"
        && Object.entries(data.schema).every(([key, raw]) => {
          const rule = raw as LiveConfigRule | null;
          return rule && Number.isFinite(data.values[key]) && Number.isFinite(rule.default)
            && Number.isFinite(rule.min) && (rule.max === null || Number.isFinite(rule.max))
            && typeof rule.integer === "boolean";
        })
      : resource === "remote-positions" ? remoteShape(data)
      : resource === "external-liabilities" ? liabilitiesShape(data)
      : resource === "external-positions" ? data && !Array.isArray(data) && Array.isArray(data.contracts)
        && data.contracts.every((row: LiveExternalContract | null) => row && typeof row.registered === "boolean"
          && typeof row.forbidden === "boolean" && row.identity
          && (["route", "exchange_type", "business", "symbol", "quote", "dex"] as const)
            .every(key => typeof row.identity[key] === "string"))
        : Array.isArray(data);
    if (result?.available !== true || !shapeOk) return { available: false, error: "invalid_json" };
    if (resource === "external-liabilities") return { ...result, data: { ...data,
      items: (data as LiveExternalLiabilities).items.map(row => ({ ...row, within_cap: verifiedLiabilityStatus(row) })),
    } };
    return result;
  } catch {
    return { available: false, error: "request_failed" };
  }
}

// Read access may use the development bypass; only this existing session-only
// endpoint establishes that the browser can perform administrator writes.
export async function hasLiveExecAdminSession(signal: AbortSignal): Promise<boolean | null> {
  try {
    // A missing admin session must not redirect visitors who can still read.
    const response = await fetch(new URL("/api/auth/sessions", window.location.origin).toString(), {
      signal, credentials: "same-origin", cache: "no-store",
    });
    if (response.status === 401 || response.status === 403) return false;
    if (!response.ok) return null;
    const sessions: unknown = await response.json();
    return Array.isArray(sessions) && sessions.some(row => isObject(row) && row.current === true) ? true : null;
  } catch {
    return null;
  }
}

export type LiveAdminWrite =
  | { resource: "opening"; action: "pause" | "resume" | "auto-pause" | "auto-resume"; expected_paused: boolean }
  | { resource: "config"; changes: Record<string, number>; expected_version: number }
  | { resource: "universe"; base: string; action: "exclude" | "unexclude"; expected_status: string }
  | { resource: "universe"; base: string; action: "classify"; expected_status: string; classification: {
    category: Exclude<LiveCategory, "unconfirmed">; markets: string[]; underlying_market?: "US" | "KRX";
  } }
  | { resource: "mappings"; id: string; action: "confirm" | "reject";
    expected_status: LiveMapping["status"]; expected_multiplier: string }
  | { resource: "external-positions"; action: "register" | "unregister";
    identity: LiveExternalIdentity; expected_status: string; reason: string }
  | { resource: "external-liabilities"; action: "register"; exchange_type: string; coin: string;
    cap: string; reason: string; expected_revision: number }
  | { resource: "external-liabilities"; action: "unregister"; exchange_type: string; coin: string; expected_revision: number };

export interface LiveManualCloseRequest {
  pair_id: string;
  reason: string;
  allow_close_position_api?: boolean;
}

export interface LiveManualCloseResponse {
  pair_id: string;
  request_id: string | null;
  accepted: boolean;
  idempotent: boolean;
  state: string | null;
  exit_reason: string | null;
  execution_status: string | null;
  allow_close_position_api?: boolean;
}

const manualCloseConflictMessages: Record<string, string> = {
  pair_not_active: "该持仓对已平仓或不再活跃，已为您刷新最新持仓",
  pair_unowned: "该持仓对缺少程序归属记录，拒绝手动平仓",
  live_required: "当前为影子模式，不允许执行实盘平仓",
  engine_halted: "实盘引擎已熔断停机，无法受理手动平仓",
  engine_shutting_down: "实盘服务正在停机，暂不受理新请求",
};

export function isValidManualCloseReason(raw: string): boolean {
  const trimmed = raw.trim();
  const codePoints = Array.from(raw);
  if (!trimmed || codePoints.length > 200) return false;
  // 与后端 str.isprintable() + ord(c) >= 32 对齐：拒绝控制字符、格式/代理/私用/未分配码点及 C1 控制字符
  return !/[\p{Cc}\p{Cf}\p{Cs}\p{Co}\p{Cn}\p{Zl}\p{Zp}]/u.test(raw);
}

export async function closeLiveExecPosition(req: LiveManualCloseRequest): Promise<LiveManualCloseResponse> {
  if (!/^[0-9a-f]{32}$/.test(req.pair_id)) {
    throw new Error("持仓对标识无效");
  }
  const reason = req.reason.trim();
  if (!isValidManualCloseReason(reason)) {
    throw new Error("平仓原因须为 1 至 200 个可见字符且不含控制字符");
  }
  const body: Record<string, unknown> = { confirm: true, reason };
  if (req.allow_close_position_api === true) {
    body.allow_close_position_api = true;
  }
  let response: Response;
  try {
    // 浏览器同源提交 + CSRF 校验；不使用 sessionFetch 以防上游 401 误踢本站有效登录态；严禁自动重试写请求。
    response = await fetch(
      new URL(`/api/live-exec/positions/${encodeURIComponent(req.pair_id)}/close`, window.location.origin).toString(),
      {
        method: "POST",
        credentials: "same-origin",
        headers: { "Content-Type": "application/json", "X-Live-Exec-CSRF": "1" },
        body: JSON.stringify(body),
      },
    );
  } catch {
    throw new Error("请求未完成，平仓指令可能已受理，请刷新持仓核实后再操作");
  }
  const result = await response.json().catch(() => null);
  if (response.status === 409) {
    const code = typeof result?.error === "string" ? result.error : "";
    throw new Error(manualCloseConflictMessages[code] ?? "持仓状态已变化，请刷新后核实");
  }
  if (response.status === 401 && result?.detail !== "实盘服务认证失败") {
    throw new LiveAdminSessionError();
  }
  if (response.status !== 202 || result?.available !== true || !isObject(result?.data)) {
    const message = typeof result?.detail === "string" && /[\u4e00-\u9fff]/.test(result.detail) ? result.detail
      : response.status === 404 ? "未找到该持仓对，请刷新持仓列表"
        : response.status === 503 ? "实盘协调器繁忙或服务暂不可用，请稍后重试"
          : "实盘服务返回异常受理状态，请刷新持仓核实结果";
    throw new Error(message);
  }
  const data = result.data as Record<string, unknown>;
  if (data.accepted !== true || data.pair_id !== req.pair_id || data.execution_status !== "pending") {
    throw new Error("实盘服务返回异常受理状态，请刷新持仓核实结果");
  }
  return {
    pair_id: data.pair_id,
    request_id: typeof data.request_id === "string" ? data.request_id : null,
    accepted: true,
    idempotent: data.idempotent === true,
    state: typeof data.state === "string" ? data.state : null,
    exit_reason: typeof data.exit_reason === "string" ? data.exit_reason : null,
    execution_status: "pending",
    allow_close_position_api: typeof data.allow_close_position_api === "boolean" ? data.allow_close_position_api : undefined,
  };
}

export function hasUniversePrecondition(row: LiveUniverse): boolean {
  return typeof row.status === "string" && row.status.length === 67 && /^u1:[0-9a-f]{64}$/.test(row.status);
}

export function hasMappingPrecondition(row: LiveMapping): boolean {
  return ["pending", "confirmed", "rejected"].includes(row.status) && typeof row.multiplier === "string"
    && row.multiplier.length > 0 && row.multiplier.length <= 80 && !/[^0-9.eE+\-]/.test(row.multiplier);
}

export class LiveAdminConflictError extends Error {
  constructor() { super("数据已被其他人修改，请刷新后重新确认"); }
}

export class LiveAdminSessionError extends Error {
  constructor() { super("管理员会话已失效，请重新登录后操作"); }
}

export async function writeLiveExecAdmin(update: LiveAdminWrite): Promise<void> {
  const path = update.resource === "config" ? "config" : update.resource === "universe"
    ? `universe/${encodeURIComponent(update.base)}/${update.action}`
    : update.resource === "opening" ? `opening/${update.action}`
    : update.resource === "external-positions" ? `external-positions/${update.action}`
    : update.resource === "external-liabilities" ? `external-liabilities/${update.action}`
      : `mappings/${encodeURIComponent(update.id)}/${update.action}`;
  const body = update.resource === "config" ? { ...update.changes, expected_version: update.expected_version }
    : update.resource === "opening" ? { expected_paused: update.expected_paused }
    : update.resource === "universe" ? {
      ...(update.action === "classify" ? update.classification : {}), expected_status: update.expected_status,
    } : update.resource === "external-liabilities" ? {
      exchange_type: update.exchange_type, coin: update.coin, expected_revision: update.expected_revision,
      ...(update.action === "register" ? { cap: update.cap, reason: update.reason } : {}),
    } : update.resource === "external-positions"
      ? { identity: update.identity, expected_status: update.expected_status, reason: update.reason }
      : { expected_status: update.expected_status, expected_multiplier: update.expected_multiplier };
  let response: Response;
  try {
    // Browsers supply Origin; never attach either server token. Writes are never retried.
    const options = {
      method: update.resource === "config" ? "PUT" : "POST",
      headers: { "Content-Type": "application/json", "X-Live-Exec-CSRF": "1" }, body: JSON.stringify(body),
    };
    response = update.resource === "external-liabilities"
      ? await fetch(new URL(`/api/live-exec/${path}`, window.location.origin).toString(), { ...options, credentials: "same-origin" })
      : await sessionFetch(`/api/live-exec/${path}`, options);
  } catch {
    throw new Error("请求未完成，结果可能已生效，请刷新核实后再操作");
  }
  if (response.status === 409) throw new LiveAdminConflictError();
  const result = await response.json().catch(() => null);
  if (response.status === 401 && update.resource === "external-liabilities"
      && result?.detail !== "实盘服务认证失败") throw new LiveAdminSessionError();
  if (!response.ok || result?.available !== true) {
    const message = typeof result?.detail === "string" && /[\u4e00-\u9fff]/.test(result.detail) ? result.detail
      : response.status === 401 ? "登录已失效，请重新登录"
        : "操作失败，请刷新核实操作结果";
    throw new Error(message);
  }
}

export async function getLiveExec<K extends LiveResource>(
  resource: K, signal: AbortSignal, before?: string
): Promise<LiveExecResult<LiveResources[K]>> {
  const params = new URLSearchParams();
  if (resource === "trades") { params.set("limit", "50"); if (before) params.set("before", before); }
  if (resource === "stats") params.set("days", "7");
  try {
    const response = await sessionFetch(`/api/live-exec/${resource}${params.size ? `?${params}` : ""}`, { signal });
    if (!response.ok) return { available: false, error: "request_failed" };
    const result = await response.json();
    if (result?.available === false) return { available: false, error: String(result.error ?? "request_failed") };
    if (result?.available !== true || !("data" in result)) return { available: false, error: "invalid_json" };
    return result;
  } catch {
    return { available: false, error: "request_failed" };
  }
}

/* ============================================================
   二期：CrossEx 手动双腿开仓（真钱下单）API 契约与 401 隔离封装
   ============================================================ */

export interface ManualOpenCandidateLeg {
  market_key: string;
  exchange: string;
  route: string;
  dex: string;
  raw_symbol: string;
  execution_symbol: string;
  quote: string;
  quantity_multiplier: string;
  qty_step: string;
  min_qty: string;
  max_qty: string | null;
  min_notional: string;
  tick_size: string;
  price_grid_kind: string;
  book_source: string;
  ws_ready: boolean;
  leverage_status: string;
}

export interface ManualOpenCandidateItem {
  pair_ref: string;
  canonical_base: string;
  category: string;
  mapping_id: string | null;
  buy_leg: ManualOpenCandidateLeg;
  sell_leg: ManualOpenCandidateLeg;
  disabled_reason: string | null;
}

export interface ManualOpenCaps {
  effective_leg_cap_usd: string;
  effective_total_cap_usd: string;
  remaining_total_usd: string;
  open_pairs: number;
  effective_max_pairs: number;
  manual_max_open_pairs: number;
}

export interface ManualOpenCandidatesResponse {
  catalog_revision: string | number;
  config_version: number;
  generated_at_ms: number;
  submission_enabled: boolean;
  auto_opening_paused: boolean;
  blocking_codes: string[];
  caps: ManualOpenCaps;
  items: ManualOpenCandidateItem[];
  next_cursor: string | null;
}

export type ManualOpenSizeKind = "notional_usdt" | "common_base_qty";

export interface ManualOpenPreflightRequest {
  client_request_id: string;
  pair_ref: string;
  catalog_revision: string | number;
  entry_mode: "taker_taker";
  size: { kind: ManualOpenSizeKind; value: string };
  max_slippage_bps: string;
  min_net_spread_bps: string;
  reason: string;
}

export interface ManualOpenPreflightAccepted {
  client_request_id: string;
  state: "PREFLIGHTING";
  preflight_token: string;
  poll_after_ms: number;
}

export interface ManualOpenPreviewLeg {
  market_key: string;
  side: "buy" | "sell" | "long" | "short";
  exchange?: string;
  route?: string;
  raw_symbol?: string;
  quantity_multiplier?: string;
  native_qty: string;
  best_bid: string | null;
  best_ask: string | null;
  vwap: string;
  limit_price: string;
  slippage_bps: string;
  notional_usd: string;
  depth_usd_within_limit: string | null;
  oi_usd: string | null;
  turnover_24h_usd: string | null;
  taker_fee_rate: string;
  fee_usd: string;
  leverage: string | null;
  leverage_status: string;
  est_initial_margin_usd: string | null;
  funding_rate: string | null;
  funding_interval_s: number | null;
  next_funding_at_ms: number | null;
  book_source: string;
  book_age_ms: number | null;
}

export interface ManualOpenPreviewAccount {
  route: string;
  available_margin_usd: string | null;
  est_incremental_margin_usd: string | null;
  est_free_after_usd: string | null;
  margin_multiple: string | null;
  margin_multiple_after_est: string | null;
  evidence_at_ms: number | null;
}

export interface ManualOpenPreviewPricing {
  gross_vwap_bps: string;
  gross_limit_bps: string;
  roundtrip_fee_bps: string;
  fx_buffer_bps: string;
  funding_cost_bps: string;
  net_vwap_bps: string;
  net_limit_bps: string;
}

export interface ManualOpenPreview {
  quote_hash: string;
  quoted_at_ms: number;
  common_qty: string;
  common_step: string;
  legs: ManualOpenPreviewLeg[];
  accounts: ManualOpenPreviewAccount[];
  pricing: ManualOpenPreviewPricing;
  capacity?: Partial<ManualOpenCaps> & Record<string, unknown>;
  risk?: { decision?: string; blocking_codes?: string[]; warning_codes?: string[] };
  exit_policy_preview?: Record<string, unknown>;
}

export interface ManualOpenStatusLeg {
  leg: string;
  order_state: string;
  requested_common_qty: string | null;
  filled_common_qty: string | null;
  average_fill_price: string | null;
  fee_usd: string | null;
  accounting_pending: boolean;
}

export type ManualOpenState =
  | "PREFLIGHTING"
  | "READY"
  | "ACCEPTED"
  | "DISPATCHING"
  | "EXECUTING"
  | "VERIFYING"
  | "RECOVERING"
  | "OPENED"
  | "RECOVERED_FLAT"
  | "NO_FILL"
  | "REJECTED"
  | "EXPIRED"
  | "ATTENTION";

export interface ManualOpenStatusResponse {
  client_request_id: string;
  state: ManualOpenState;
  state_revision: number;
  terminal: boolean;
  server_time_ms: number;
  boot_id: string | null;
  expires_at_ms: number | null;
  error_code: string | null;
  warning_codes: string[];
  required_acks: string[];
  pair_id: string | null;
  preview?: ManualOpenPreview | null;
  legs: ManualOpenStatusLeg[];
  unhedged_common_qty: string | null;
  filled_ratio: string | null;
  recovery_state: string | null;
  requires_attention: boolean;
  exit_profile: string | null;
  poll_after_ms: number;
}

export interface ManualOpenSubmitRequest {
  client_request_id: string;
  preflight_token: string;
  quote_hash: string;
  confirm: true;
  acks?: { oi_missing?: boolean; volume_too_low?: boolean };
}

export class ManualOpenApiError extends Error {
  status: number;
  code: string;
  retryPolicy: string | null;
  blockingCodes: string[];
  constructor(status: number, code: string, message: string, retryPolicy: string | null = null, blockingCodes: string[] = []) {
    super(message);
    this.name = "ManualOpenApiError";
    this.status = status;
    this.code = code;
    this.retryPolicy = retryPolicy;
    this.blockingCodes = blockingCodes;
  }
}

export const MANUAL_OPEN_ERROR_LABELS: Record<string, string> = {
  invalid_body: "请求参数格式无效",
  invalid_query: "查询参数无效",
  invalid_idempotency_key: "请求号无效或与幂等键不一致",
  invalid_size: "开仓数量或金额无效（须满足步长与限额）",
  invalid_protection: "滑点或最小净价差参数越界",
  unsupported_entry_mode: "当前仅支持双腿吃单（taker_taker）模式",
  rate_limited: "操作过于频繁，请稍后再试",
  upstream_auth_failed: "实盘服务认证失败",
  admin_required: "实盘服务拒绝管理权限",
  csrf_failed: "请求来源校验失败，请从本站实盘页面操作",
  session_binding_invalid: "会话已变化，请重新执行预检",
  request_not_found: "未找到该手动开仓请求",
  idempotency_conflict: "同一请求号已用于不同参数，禁止复用",
  preflight_not_ready: "预检尚未就绪，请稍候",
  preflight_consumed: "该预检凭证已被消费，请重新预检",
  quote_expired: "预检报价已过期，请重新预检",
  quote_hash_mismatch: "确认报价已失效，请重新预检",
  ack_required: "请勾选确认全部风险提示项",
  catalog_changed: "合约目录已更新，请刷新标的列表",
  config_version_changed: "实盘配置已变更，请重新预检",
  opening_in_progress: "当前已有开仓任务正在执行，请稍候",
  manual_open_disabled: "手动开仓总闸未启用",
  live_required: "当前模式不允许提交实盘开仓",
  opening_paused: "全局开仓已暂停（STOP 生效），禁止开仓",
  engine_halted: "实盘引擎已熔断停机",
  engine_halting: "实盘引擎正在熔断平仓",
  engine_shutting_down: "实盘服务正在关闭",
  risk_stopped: "风控已暂停开仓（请查看风险诊断原因）",
  stop_locked: "存在未解除的停止锁",
  flatten_pending: "存在未完成的全平指令",
  position_mismatch: "远端持仓核对不一致，禁止新开",
  base_occupied: "该标的已有活跃持仓或开仓任务",
  position_limit: "已达总持仓对数上限",
  manual_position_limit: "已达手动持仓对数上限",
  leg_notional_limit: "单腿名义金额超过硬顶（含 3% 安全余量）",
  total_notional_limit: "总开仓名义额超过硬顶",
  margin_insufficient: "账户可用保证金不足或开后保证金倍数低于 3x",
  margin_unverified: "无法核实账户可用保证金（证据缺失或已过期）",
  market_unavailable: "所选合约市场当前不可用",
  mapping_unconfirmed: "异名/倍率合约映射尚未确认",
  mapping_ratio_mismatch: "合约映射价格比与倍率偏差超过 1%",
  category_forbidden: "该类别（如 Pre-IPO/商品）禁止开仓",
  external_contract_forbidden: "目标合约已登记为外部持仓，禁止程序介入",
  dex_disabled: "对应 USDC/DEX 实盘开关未启用",
  instrument_cooldown: "目标合约处于风控冷却期",
  oi_fraction_exceeded: "下单规模超过合约持仓量（OI）占比上限",
  book_stale: "实时盘口数据已过期",
  book_skew: "两腿盘口时间偏斜超限",
  lighter_ws_unavailable: "Lighter 实时 WS 盘口未就绪（严禁降级 REST）",
  depth_insufficient: "冻结限价内盘口深度不足",
  price_grid_invalid: "限价投影不符合交易所价格格点",
  spread_below_min: "扣费与资金费后的净价差低于最低保护线",
  fees_unavailable: "手续费率证据缺失",
  fx_unavailable: "跨币种汇率（USDT/USDC）证据缺失或过期",
  funding_unknown_or_near: "资金费率缺失或临近结算窗口（按逐腿规则硬拒）",
  funding_blacklist: "合约受资金费黑名单限制",
  no_fill: "双腿 IOC 均未成交，未产生持仓",
  recovered_flat: "发生单腿成交并已自动减仓归零",
  snapshot_pending: "账户快照正在刷新覆盖，请稍后重试",
  maker_busy_timeout: "等待自动 Maker 收敛超时，已安全放弃",
  start_deadline_exceeded: "超过最晚启动窗口，已安全放弃",
  restart_before_send: "服务重启前尚未发单，已安全作废（绝不补发）",
  leverage_setup_failed: "杠杆对齐失败，未发出开仓单",
  release_rejected: "发单最后时刻门禁复核未通过，已拦截",
  unknown_order: "存在状态未明订单，已锁定并转入原单号查证恢复",
  repair_failed: "单腿自动减仓 3 次未清零，已转入持续恢复与人工关注",
  busy: "实盘服务繁忙，请稍后重试",
  upstream_timeout: "实盘服务受理超时，结果可能已生效，请按原请求号查态核实",
  upstream_unreachable: "实盘服务连接失败，请按原请求号查态核实",
  invalid_upstream_response: "实盘服务返回异常格式，请按原请求号查态核实",
  temporarily_unavailable: "实盘服务暂不可用，请稍后核实",
  recovery_required: "状态需核实，请按原请求号查态",
};

const STRICT_DECIMAL_RE = /^(?:0|[1-9][0-9]*)(?:\.[0-9]{1,12})?$/;

export function isStrictDecimalString(raw: string): boolean {
  return STRICT_DECIMAL_RE.test(raw);
}

export function isNormalizedPositiveDecimal(raw: string): boolean {
  if (!STRICT_DECIMAL_RE.test(raw)) return false;
  const n = Number(raw);
  return Number.isFinite(n) && n > 0;
}

export function isNormalizedDecimalInRange(raw: string, min: number, max: number): boolean {
  if (!STRICT_DECIMAL_RE.test(raw)) return false;
  const n = Number(raw);
  return Number.isFinite(n) && n >= min && n <= max;
}

export function generateManualOpenRequestId(): string {
  const bytes = new Uint8Array(16);
  if (typeof globalThis.crypto?.getRandomValues === "function") {
    globalThis.crypto.getRandomValues(bytes);
  } else {
    for (let i = 0; i < bytes.length; i += 1) {
      bytes[i] = Math.floor(Math.random() * 256);
    }
  }
  return Array.from(bytes, b => b.toString(16).padStart(2, "0")).join("");
}

export function manualOpenErrorText(code: string | null | undefined, fallback?: string): string {
  if (code && MANUAL_OPEN_ERROR_LABELS[code]) return MANUAL_OPEN_ERROR_LABELS[code];
  if (fallback && /[\u4e00-\u9fff]/.test(fallback)) return fallback;
  return code ? `操作受阻（${code}）` : "操作失败，请按原请求号核实结果";
}

function throwManualOpenHttpError(status: number, body: unknown): never {
  const obj = isObject(body) ? body : {};
  const rawCode = typeof obj.error === "string" ? obj.error : typeof obj.code === "string" ? obj.code : null;
  const code = rawCode ?? (status === 504 ? "upstream_timeout" : "temporarily_unavailable");
  const detail = typeof obj.detail === "string" ? obj.detail : undefined;
  const retryPolicy = typeof obj.retry_policy === "string" ? obj.retry_policy : null;
  const blocking = Array.isArray(obj.blocking_codes)
    ? obj.blocking_codes.filter((item): item is string => typeof item === "string")
    : [];
  // 严格隔离上游 401：兼容 error/code/detail，仅在非上游认证失败时才判定为本站管理员会话失效
  if (status === 401 && detail !== "实盘服务认证失败" && code !== "upstream_auth_failed") {
    throw new LiveAdminSessionError();
  }
  throw new ManualOpenApiError(status, code, manualOpenErrorText(code, detail), retryPolicy, blocking);
}

export async function getManualOpenCandidates(
  params: { q?: string; cursor?: string; limit?: number } = {},
  signal?: AbortSignal,
): Promise<ManualOpenCandidatesResponse> {
  const qs = new URLSearchParams();
  if (params.q && params.q.trim()) qs.set("q", params.q.trim());
  if (params.cursor) qs.set("cursor", params.cursor);
  if (params.limit != null) qs.set("limit", String(params.limit));
  const url = new URL(`/api/live-exec/manual-open/candidates${qs.size ? `?${qs}` : ""}`, window.location.origin).toString();
  let response: Response;
  try {
    response = await fetch(url, { method: "GET", credentials: "same-origin", cache: "no-store", redirect: "error", signal });
  } catch (err) {
    if (err instanceof DOMException && err.name === "AbortError") throw err;
    throw new ManualOpenApiError(0, "upstream_unreachable", "无法连接实盘候选目录，请稍后重试");
  }
  const body = await response.json().catch(() => null);
  if (!response.ok) throwManualOpenHttpError(response.status, body);
  if (!isObject(body) || body.available !== true || !isObject(body.data) || !Array.isArray(body.data.items)) {
    throw new ManualOpenApiError(502, "invalid_upstream_response", "实盘候选目录格式异常");
  }
  return body.data as unknown as ManualOpenCandidatesResponse;
}

export async function requestManualOpenPreflight(
  req: ManualOpenPreflightRequest,
): Promise<ManualOpenPreflightAccepted> {
  if (!/^[0-9a-f]{32}$/.test(req.client_request_id)) {
    throw new ManualOpenApiError(400, "invalid_idempotency_key", MANUAL_OPEN_ERROR_LABELS.invalid_idempotency_key);
  }
  let response: Response;
  try {
    // 浏览器原生 fetch，严禁重试写请求，且隔离上游 401 不误踢本站登录态
    response = await fetch(
      new URL("/api/live-exec/manual-open/preflight", window.location.origin).toString(),
      {
        method: "POST",
        credentials: "same-origin",
        cache: "no-store",
        redirect: "error",
        headers: {
          "Content-Type": "application/json",
          "X-Live-Exec-CSRF": "1",
          "Idempotency-Key": req.client_request_id,
        },
        body: JSON.stringify(req),
      },
    );
  } catch {
    throw new ManualOpenApiError(0, "upstream_unreachable", "预检请求未完成，请稍后重新预检");
  }
  const body = await response.json().catch(() => null);
  if (response.status !== 202) throwManualOpenHttpError(response.status, body);
  if (!isObject(body) || body.available !== true || !isObject(body.data)
      || body.data.client_request_id !== req.client_request_id
      || typeof body.data.preflight_token !== "string" || !body.data.preflight_token) {
    throw new ManualOpenApiError(502, "invalid_upstream_response", "预检受理响应格式异常");
  }
  return body.data as unknown as ManualOpenPreflightAccepted;
}

export async function submitManualOpenRequest(
  req: ManualOpenSubmitRequest,
): Promise<{ status: number; idempotent: boolean; data: ManualOpenStatusResponse }> {
  if (!/^[0-9a-f]{32}$/.test(req.client_request_id)) {
    throw new ManualOpenApiError(400, "invalid_idempotency_key", MANUAL_OPEN_ERROR_LABELS.invalid_idempotency_key);
  }
  const payload: Record<string, unknown> = {
    client_request_id: req.client_request_id,
    preflight_token: req.preflight_token,
    quote_hash: req.quote_hash,
    confirm: true,
  };
  if (req.acks && Object.keys(req.acks).length > 0) {
    payload.acks = req.acks;
  }
  let response: Response;
  try {
    // 严禁任何自动重试；网络不确定交由调用方按原 client_request_id 只读查态
    response = await fetch(
      new URL("/api/live-exec/manual-open/requests", window.location.origin).toString(),
      {
        method: "POST",
        credentials: "same-origin",
        cache: "no-store",
        redirect: "error",
        headers: {
          "Content-Type": "application/json",
          "X-Live-Exec-CSRF": "1",
          "Idempotency-Key": req.client_request_id,
        },
        body: JSON.stringify(payload),
      },
    );
  } catch {
    throw new ManualOpenApiError(0, "upstream_timeout", MANUAL_OPEN_ERROR_LABELS.upstream_timeout, "query_only");
  }
  const body = await response.json().catch(() => null);
  if (response.status !== 202 && response.status !== 200) {
    throwManualOpenHttpError(response.status, body);
  }
  if (!isObject(body) || body.available !== true || !isObject(body.data)
      || body.data.client_request_id !== req.client_request_id) {
    throw new ManualOpenApiError(502, "invalid_upstream_response", MANUAL_OPEN_ERROR_LABELS.invalid_upstream_response, "query_only");
  }
  return {
    status: response.status,
    idempotent: response.status === 200,
    data: body.data as unknown as ManualOpenStatusResponse,
  };
}

export async function getManualOpenRequestStatus(
  requestId: string,
  signal?: AbortSignal,
): Promise<{ found: true; data: ManualOpenStatusResponse } | { found: false }> {
  if (!/^[0-9a-f]{32}$/.test(requestId)) {
    throw new ManualOpenApiError(400, "invalid_idempotency_key", MANUAL_OPEN_ERROR_LABELS.invalid_idempotency_key);
  }
  let response: Response;
  try {
    response = await fetch(
      new URL(`/api/live-exec/manual-open/requests/${encodeURIComponent(requestId)}`, window.location.origin).toString(),
      { method: "GET", credentials: "same-origin", cache: "no-store", redirect: "error", signal },
    );
  } catch (err) {
    if (err instanceof DOMException && err.name === "AbortError") throw err;
    throw new ManualOpenApiError(0, "upstream_unreachable", "查态连接中断，将继续核实");
  }
  const body = await response.json().catch(() => null);
  if (response.status === 404) {
    return { found: false };
  }
  if (!response.ok) throwManualOpenHttpError(response.status, body);
  if (!isObject(body) || body.available !== true || !isObject(body.data)
      || body.data.client_request_id !== requestId
      || typeof body.data.state !== "string"
      || !Array.isArray(body.data.legs)) {
    throw new ManualOpenApiError(502, "invalid_upstream_response", "查态响应格式异常");
  }
  return { found: true, data: body.data as unknown as ManualOpenStatusResponse };
}
