import { useEffect, useState } from "react";
import { AUTH_REQUIRED_EVENT, sessionFetch } from "../../api/auth";
import type { LiveTrade } from "../../api/liveExec";
import { isPageHidden } from "../../utils/pageVisibility";

export const LIVE_EXEC_DISPLAY_CATALOG_SCHEMA_VERSION = 1;

export type LiveExecTone = "positive" | "warning" | "danger" | "neutral";

export interface LiveExecExitReasonSpec {
  label: string;
  tone?: LiveExecTone;
}

export interface LiveExecSkipSpec {
  key: string;
  label: string;
  explanation: string;
}

export interface LiveExecDisplayCatalog {
  schema_version: number;
  catalog_version: string;
  exit_reasons: Record<string, LiveExecExitReasonSpec>;
  cancel_reasons: Record<string, string>;
  alert_reasons: Record<string, string>;
  opening_skips: LiveExecSkipSpec[];
  position_statuses: Record<string, string>;
  failure_labels: Record<string, string>;
  exchanges: Record<string, string>;
}

function createDict<T>(entries?: Record<string, T>): Record<string, T> {
  const dict = Object.create(null) as Record<string, T>;
  if (entries) {
    for (const [k, v] of Object.entries(entries)) {
      dict[k] = v;
    }
  }
  return dict;
}

function ownGet<T>(map: Record<string, T>, key: string): T | undefined {
  return Object.prototype.hasOwnProperty.call(map, key) ? map[key] : undefined;
}

function isFiniteNumber(value: unknown): value is number {
  return typeof value === "number" && Number.isFinite(value);
}

// 内置离线兜底字典（全部使用无原型字典，避免命中 Object.prototype 属性），服务端返回新字典时按字段覆盖合并。
export const DEFAULT_LIVE_EXEC_DISPLAY_CATALOG: LiveExecDisplayCatalog = {
  schema_version: LIVE_EXEC_DISPLAY_CATALOG_SCHEMA_VERSION,
  catalog_version: "builtin",
  exit_reasons: createDict<LiveExecExitReasonSpec>({
    converged: { label: "收敛止盈", tone: "positive" },
    stop_loss: { label: "止损", tone: "danger" },
    max_hold: { label: "超时", tone: "warning" },
    pre_funding: { label: "结算前平仓", tone: "warning" },
    stale: { label: "行情中断", tone: "danger" },
    one_leg: { label: "单腿处理", tone: "danger" },
    halt: { label: "熔断", tone: "danger" },
    manual: { label: "手动平仓", tone: "neutral" },
    manual_close: { label: "手动平仓", tone: "neutral" },
    repair_failed: { label: "残仓处理", tone: "danger" },
  }),
  cancel_reasons: createDict<string>({
    maker_adverse_book: "盘口不利撤单",
    maker_ttl: "挂单超时",
    maker_hedge_book_stale: "对冲盘口陈旧",
    post_only_rejected: "PostOnly 拒单",
    maker_rejected: "挂单被拒",
    maker_risk_gate: "风控拦截撤单",
    maker_stopped: "停机撤单",
    funding_near: "临近结算撤单",
    maker_unfilled: "未成交撤单",
    maker_status_unavailable: "状态不可核实",
    manual_close: "手动撤销",
  }),
  alert_reasons: createDict<string>({
    STOP: "手动停开文件生效",
    account_snapshot_stale: "账户快照陈旧",
    account_snapshot_unavailable: "账户快照不可用",
    risk_stopped: "风控暂停开仓",
    daily_loss: "触发日亏损上限",
    total_loss: "触发累计亏损上限",
    account_equity_drop: "账户净值回撤超限",
    account_liability: "存在账户负债",
    position_mismatch: "持仓不一致",
    unknown_order: "存在未确认委托",
    actual_fees_unavailable: "实际费率不可用",
    accounting_pending: "账务核对中",
    funding_settlement_accounting_required: "待结算资费入账",
    cycle_failed_closed: "主循环保护熔断",
    program_income_unverifiable: "程序损益待核实",
    program_contract_mixed: "程序合约混用冲突",
    isolated_position: "检测到逐仓持仓",
    fills_pending: "成交明细待补账",
    entry_accounting_unknown: "开仓账务未确认",
    negative_local_position: "本地持仓账务异常",
    unhedged_position: "存在未对冲敞口",
    unknown_close: "平仓状态待核实",
    close_incomplete: "平仓未完全收口",
    funding_refresh_failed: "资金费率刷新失败",
    exit_pricing_unavailable: "平仓定价不可用",
    repair_stopped: "残仓修复已暂停",
    execution_alert: "执行层告警",
    external_refresh_pending: "外部账户刷新中",
    flatten_pending: "待执行一键平仓",
    stop_locked: "存在风控停机锁",
    engine_halting: "引擎停机中",
    engine_halted: "引擎已停机",
    wave68_config_invalid: "排除交易所配置无效",
    deployment_cap_exceeded: "超出部署资金上限",
    reject_rate: "近期拒单率超限",
  }),
  opening_skips: [
    { key: "book_skew", label: "盘口不同步", explanation: "两腿盘口的采样时间相差过大" },
    { key: "book_stale", label: "盘口陈旧", explanation: "最新盘口已超过有效时间" },
    { key: "funding_diff", label: "资金费率未通过", explanation: "两腿资金费差或费率未通过开仓条件" },
    { key: "baseline_not_flat", label: "基准不平坦", explanation: "历史基准偏移或波动过大" },
    { key: "not_single_venue_outlier", label: "非单一所异常", explanation: "未发现仅一家交易所的价格偏离" },
    { key: "too_few_venues", label: "交易所不足", explanation: "可用于比价的有效参考交易所数量不足" },
    { key: "size_too_small", label: "定量不足", explanation: "可开仓数量或名义额未达到最小门槛" },
    { key: "oi_missing", label: "缺少有效OI", explanation: "缺少有效的合约持仓量数据" },
    { key: "mapping_ratio_mismatch", label: "映射价格比不符", explanation: "标的映射后的价格比例异常" },
    { key: "identity_price_mismatch", label: "标的映射价差异常", explanation: "同一映射两腿参考价格偏离过大" },
    { key: "volume_too_low", label: "成交额不足", explanation: "成交额低于开仓门槛" },
    { key: "volume_unknown", label: "成交额未知", explanation: "尚未取得有效成交额数据" },
    { key: "category_unconfirmed", label: "类别未确认", explanation: "标的类别或市场尚未满足交易资格" },
    { key: "tick_too_coarse", label: "最小跳动过粗", explanation: "合约单跳价差超过自动开仓上限" },
    { key: "exchange_open_excluded", label: "排除交易所", explanation: "该交易所已配置为禁止自动开仓" },
  ],
  position_statuses: createDict<string>({
    opening: "开仓中",
    open: "持仓中",
    closing: "平仓中",
    one_leg: "单腿处理中",
  }),
  failure_labels: createDict<string>({
    not_configured: "未配置",
    timeout: "请求超时",
    unreachable: "上游不可达",
    invalid_json: "数据格式异常",
    invalid_configuration: "配置无效",
    request_failed: "请求失败",
  }),
  exchanges: createDict<string>({
    binance: "Binance",
    bitget: "Bitget",
    bybit: "Bybit",
    gate: "Gate",
    okx: "OKX",
    aster: "Aster",
    hyperliquid: "Hyperliquid",
    lighter: "Lighter",
    crossex: "CrossEx",
  }),
};

function isPlainObject(value: unknown): value is Record<string, unknown> {
  return value !== null && typeof value === "object" && !Array.isArray(value);
}

function validTone(value: unknown): LiveExecTone | undefined {
  if (typeof value !== "string") return undefined;
  const normalized = value.trim().toLowerCase();
  return normalized === "positive" || normalized === "warning" || normalized === "danger" || normalized === "neutral"
    ? normalized
    : undefined;
}

function mergeStringMap(
  base: Record<string, string>,
  incoming: unknown,
  lowercaseKeys = false,
): { map: Record<string, string>; applied: number } {
  if (!isPlainObject(incoming)) return { map: base, applied: 0 };
  const merged = createDict(base);
  let applied = 0;
  for (const [k, v] of Object.entries(incoming)) {
    const trimmed = k.trim();
    const key = lowercaseKeys ? trimmed.toLowerCase() : trimmed;
    if (key && typeof v === "string" && v.trim()) {
      merged[key] = v.trim();
      applied += 1;
    }
  }
  return { map: applied > 0 ? merged : base, applied };
}

function mergeExitReasons(
  base: Record<string, LiveExecExitReasonSpec>,
  incoming: unknown,
): { map: Record<string, LiveExecExitReasonSpec>; applied: number } {
  if (!isPlainObject(incoming)) return { map: base, applied: 0 };
  const merged = createDict(base);
  let applied = 0;
  for (const [k, raw] of Object.entries(incoming)) {
    const key = k.trim();
    if (!key) continue;
    // 与安卓端严格一致：exit_reasons 仅接受对象 { label, tone? }，畸形单条直接跳过不影响其余条目。
    if (isPlainObject(raw) && typeof raw.label === "string" && raw.label.trim()) {
      const fallback = ownGet(base, key);
      merged[key] = { label: raw.label.trim(), tone: validTone(raw.tone) ?? fallback?.tone ?? "neutral" };
      applied += 1;
    }
  }
  return { map: applied > 0 ? merged : base, applied };
}

function mergeOpeningSkips(
  base: LiveExecSkipSpec[],
  incoming: unknown,
): { list: LiveExecSkipSpec[]; applied: number } {
  if (!Array.isArray(incoming) || incoming.length === 0) return { list: base, applied: 0 };
  const byKey = new Map(base.map(item => [item.key, item]));
  const result: LiveExecSkipSpec[] = [];
  const seen = new Set<string>();
  let applied = 0;
  for (const raw of incoming) {
    if (!isPlainObject(raw) || typeof raw.key !== "string") continue;
    const key = raw.key.trim();
    if (!key || seen.has(key)) continue;
    const fallback = byKey.get(key);
    const label = typeof raw.label === "string" && raw.label.trim() ? raw.label.trim() : fallback?.label ?? key;
    const explanation = typeof raw.explanation === "string" && raw.explanation.trim()
      ? raw.explanation.trim()
      : fallback?.explanation ?? "上游返回的其他原因";
    result.push({ key, label, explanation });
    seen.add(key);
    applied += 1;
  }
  if (applied === 0) return { list: base, applied: 0 };
  for (const item of base) {
    if (!seen.has(item.key)) result.push(item);
  }
  return { list: result, applied };
}

export function mergeDisplayCatalog(raw: unknown): LiveExecDisplayCatalog | null {
  if (!isPlainObject(raw)) return null;
  // 与安卓端一致：拒绝不兼容的 schema_version，保留本地兜底或上一版有效字典。
  if (raw.schema_version !== undefined && raw.schema_version !== null) {
    if (
      typeof raw.schema_version !== "number"
      || !Number.isInteger(raw.schema_version)
      || raw.schema_version !== LIVE_EXEC_DISPLAY_CATALOG_SCHEMA_VERSION
    ) {
      return null;
    }
  }

  const base = DEFAULT_LIVE_EXEC_DISPLAY_CATALOG;
  const exitReasons = mergeExitReasons(base.exit_reasons, raw.exit_reasons);
  const cancelReasons = mergeStringMap(base.cancel_reasons, raw.cancel_reasons);
  const alertReasons = mergeStringMap(base.alert_reasons, raw.alert_reasons);
  const openingSkips = mergeOpeningSkips(base.opening_skips, raw.opening_skips);
  const positionStatuses = mergeStringMap(base.position_statuses, raw.position_statuses);
  const failureLabels = mergeStringMap(base.failure_labels, raw.failure_labels);
  const exchanges = mergeStringMap(base.exchanges, raw.exchanges, true);

  // 至少解析出一条有效条目才提交更新，防止空分区或全畸形 200 覆盖已缓存的有效服务端字典。
  const totalApplied = exitReasons.applied + cancelReasons.applied + alertReasons.applied
    + openingSkips.applied + positionStatuses.applied + failureLabels.applied + exchanges.applied;
  if (totalApplied === 0) return null;

  return {
    schema_version: LIVE_EXEC_DISPLAY_CATALOG_SCHEMA_VERSION,
    catalog_version: typeof raw.catalog_version === "string" && raw.catalog_version.trim()
      ? raw.catalog_version.trim()
      : base.catalog_version,
    exit_reasons: exitReasons.map,
    cancel_reasons: cancelReasons.map,
    alert_reasons: alertReasons.map,
    opening_skips: openingSkips.list,
    position_statuses: positionStatuses.map,
    failure_labels: failureLabels.map,
    exchanges: exchanges.map,
  };
}

export type LiveTradeClassificationFields = Pick<
  LiveTrade,
  | "filled"
  | "one_leg_incident"
  | "legs"
  | "net_bps"
  | "entry_spread_bps"
  | "gross_usd"
  | "fees_usd"
  | "funding_usd"
  | "net_usd"
  | "cancel_reason"
  | "exit_reason"
>;

/** 与安卓端 LiveExecTrade.isUnfilledCancel 严格对齐：统一成交证据与原因码判定顺序，兼容缺 filled 的历史记录。 */
export function isUnfilledCancelTrade(
  row: LiveTradeClassificationFields,
  catalog: LiveExecDisplayCatalog = DEFAULT_LIVE_EXEC_DISPLAY_CATALOG,
): boolean {
  if (row.filled != null) return !row.filled;
  if (row.one_leg_incident === true) return false;

  const legs = (row.legs ?? []).filter((leg): leg is NonNullable<LiveTrade["legs"]>[number] => leg != null);
  const hasLegExecution = legs.some(leg =>
    (isFiniteNumber(leg.qty) && leg.qty > 0)
    || isFiniteNumber(leg.entry_vwap)
    || isFiniteNumber(leg.exit_vwap),
  );
  if (hasLegExecution) return false;

  if (isFiniteNumber(row.net_bps) || isFiniteNumber(row.entry_spread_bps)) return false;
  if ([row.gross_usd, row.fees_usd, row.funding_usd, row.net_usd].some(v => isFiniteNumber(v) && v !== 0)) {
    return false;
  }

  const cancelReason = row.cancel_reason?.trim();
  if (cancelReason && ownGet(catalog.cancel_reasons, cancelReason) !== undefined) return true;
  const exitReason = row.exit_reason?.trim();
  if (exitReason && ownGet(catalog.exit_reasons, exitReason) !== undefined) return false;
  if (exitReason && ownGet(catalog.cancel_reasons, exitReason) !== undefined) return true;

  // 旧后端的 M_final=0 记录仅在存在显式零成交量或双零金额实证时归为未成交撤单，避免误杀字段缺失的真实成单。
  return !exitReason && (
    legs.some(leg => leg.qty === 0) || (row.net_usd === 0 && row.fees_usd === 0)
  );
}

export function resolveExitReasonLabel(
  reason: string | null | undefined,
  catalog: LiveExecDisplayCatalog = DEFAULT_LIVE_EXEC_DISPLAY_CATALOG,
): string {
  const key = reason?.trim();
  if (!key) return "—";
  return ownGet(catalog.exit_reasons, key)?.label ?? ownGet(catalog.cancel_reasons, key) ?? "未知原因";
}

export function resolveExitReasonTone(
  reason: string | null | undefined,
  catalog: LiveExecDisplayCatalog = DEFAULT_LIVE_EXEC_DISPLAY_CATALOG,
): LiveExecTone {
  const key = reason?.trim();
  if (!key) return "neutral";
  return ownGet(catalog.exit_reasons, key)?.tone ?? "neutral";
}

export function liveExecToneTagColor(tone: LiveExecTone): string | undefined {
  if (tone === "positive") return "green";
  if (tone === "warning") return "orange";
  if (tone === "danger") return "red";
  return undefined;
}

export function resolveTradeReasonLabel(
  row: LiveTradeClassificationFields,
  catalog: LiveExecDisplayCatalog = DEFAULT_LIVE_EXEC_DISPLAY_CATALOG,
): string {
  if (isUnfilledCancelTrade(row, catalog)) {
    const cancel = row.cancel_reason?.trim();
    if (cancel) {
      const mapped = ownGet(catalog.cancel_reasons, cancel);
      if (mapped) return mapped;
    }
    const exit = row.exit_reason?.trim();
    if (exit) {
      const mapped = ownGet(catalog.cancel_reasons, exit);
      if (mapped) return mapped;
    }
    return cancel || "未成交撤单";
  }
  const exit = row.exit_reason?.trim();
  if (!exit) return "—";
  return ownGet(catalog.exit_reasons, exit)?.label ?? ownGet(catalog.cancel_reasons, exit) ?? "未知原因";
}

export function resolveTradeReasonTone(
  row: LiveTradeClassificationFields,
  catalog: LiveExecDisplayCatalog = DEFAULT_LIVE_EXEC_DISPLAY_CATALOG,
): LiveExecTone {
  if (isUnfilledCancelTrade(row, catalog)) return "neutral";
  return resolveExitReasonTone(row.exit_reason, catalog);
}

export function resolveAlertReasonLabel(
  reason: string | null | undefined,
  catalog: LiveExecDisplayCatalog = DEFAULT_LIVE_EXEC_DISPLAY_CATALOG,
): string {
  const key = reason?.trim();
  if (!key) return "—";
  return ownGet(catalog.alert_reasons, key) ?? key;
}

export function resolvePositionStatusLabel(
  status: string | null | undefined,
  catalog: LiveExecDisplayCatalog = DEFAULT_LIVE_EXEC_DISPLAY_CATALOG,
): string {
  const key = status?.trim();
  if (!key) return "—";
  return ownGet(catalog.position_statuses, key) ?? "未知状态";
}

export function resolveFailureLabel(
  reason: string,
  catalog: LiveExecDisplayCatalog = DEFAULT_LIVE_EXEC_DISPLAY_CATALOG,
): string {
  const status = /^upstream_http_(\d{3})$/.exec(reason);
  return ownGet(catalog.failure_labels, reason) ?? (status ? `上游响应异常 ${status[1]}` : "上游服务异常");
}

export function resolveExchangeLabel(
  exchange: string | null | undefined,
  catalog: LiveExecDisplayCatalog = DEFAULT_LIVE_EXEC_DISPLAY_CATALOG,
): string {
  const trimmed = exchange?.trim();
  if (!trimmed) return "—";
  return ownGet(catalog.exchanges, trimmed.toLowerCase()) ?? trimmed;
}

export function formatPairLabel(
  pair: string | null | undefined,
  catalog: LiveExecDisplayCatalog = DEFAULT_LIVE_EXEC_DISPLAY_CATALOG,
): string {
  const trimmed = pair?.trim();
  if (!trimmed) return "—";
  const parts = trimmed.split(/[|-]/).map(part => part.trim()).filter(Boolean);
  if (parts.length === 0) return "—";
  return parts.map(part => resolveExchangeLabel(part, catalog)).join(" ⇄ ");
}

export function resolveOpeningSkipItems(
  counts: Record<string, number | null | undefined> | null | undefined,
  catalog: LiveExecDisplayCatalog = DEFAULT_LIVE_EXEC_DISPLAY_CATALOG,
): (LiveExecSkipSpec & { count: number | null | undefined })[] {
  const known = new Set(catalog.opening_skips.map(item => item.key));
  const items = catalog.opening_skips.map(item => ({
    ...item,
    count: counts && Object.prototype.hasOwnProperty.call(counts, item.key) ? counts[item.key] : undefined,
  }));
  if (counts) {
    for (const key of Object.keys(counts)) {
      if (!known.has(key)) {
        items.push({ key, label: key, explanation: "上游返回的其他原因", count: counts[key] });
      }
    }
  }
  return items;
}

let cachedCatalog: LiveExecDisplayCatalog = DEFAULT_LIVE_EXEC_DISPLAY_CATALOG;
let cachedEtag: string | null = null;
let cacheGeneration = 0;

export function clearLiveExecDisplayCatalogCache(): void {
  cacheGeneration += 1;
  cachedCatalog = DEFAULT_LIVE_EXEC_DISPLAY_CATALOG;
  cachedEtag = null;
}

export function resetLiveExecDisplayCatalogCacheForTest(): void {
  clearLiveExecDisplayCatalogCache();
}

if (typeof window !== "undefined") {
  window.addEventListener(AUTH_REQUIRED_EVENT, clearLiveExecDisplayCatalogCache);
}

export function useLiveExecDisplayCatalog(): LiveExecDisplayCatalog {
  const [catalog, setCatalog] = useState<LiveExecDisplayCatalog>(cachedCatalog);

  useEffect(() => {
    let active = true;
    let started = false;
    let controller: AbortController | null = null;

    const handleAuthChange = () => {
      clearLiveExecDisplayCatalogCache();
      controller?.abort();
      controller = null;
      if (active) setCatalog(DEFAULT_LIVE_EXEC_DISPLAY_CATALOG);
    };

    const fetchOnceWhenVisible = () => {
      if (!active || started || isPageHidden()) return;
      started = true;
      document.removeEventListener("visibilitychange", fetchOnceWhenVisible);
      const localController = new AbortController();
      controller = localController;
      const requestGeneration = cacheGeneration;
      const etagToSend = cachedEtag;
      const init: RequestInit = etagToSend
        ? { signal: localController.signal, headers: { "If-None-Match": etagToSend } }
        : { signal: localController.signal };

      void (async () => {
        try {
          const resp = await sessionFetch("/api/live-exec/display-catalog", init);
          if (!active || localController.signal.aborted || requestGeneration !== cacheGeneration) return;
          if (resp.status === 401 || resp.status === 403) {
            clearLiveExecDisplayCatalogCache();
            setCatalog(DEFAULT_LIVE_EXEC_DISPLAY_CATALOG);
            return;
          }
          if (resp.status === 304) return;
          if (!resp.ok) return;
          const body: unknown = await resp.json();
          if (!active || localController.signal.aborted || requestGeneration !== cacheGeneration) return;
          const merged = mergeDisplayCatalog(body);
          if (!merged) return;
          // 响应头为唯一权威来源，原子更新字典与 ETag；缺头时清除旧 ETag。
          const nextEtag = resp.headers?.get?.("etag")?.trim() || null;
          cachedCatalog = merged;
          cachedEtag = nextEtag;
          setCatalog(merged);
        } catch {
          // 服务端暂不支持或网络异常时静默保留当前字典，绝不干扰主监控状态。
        }
      })();
    };

    window.addEventListener(AUTH_REQUIRED_EVENT, handleAuthChange);
    if (isPageHidden()) {
      document.addEventListener("visibilitychange", fetchOnceWhenVisible);
    } else {
      fetchOnceWhenVisible();
    }

    return () => {
      active = false;
      window.removeEventListener(AUTH_REQUIRED_EVENT, handleAuthChange);
      document.removeEventListener("visibilitychange", fetchOnceWhenVisible);
      controller?.abort();
    };
  }, []);

  return catalog;
}
