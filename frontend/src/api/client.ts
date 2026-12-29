import { sessionFetch } from "./auth";
import type { ArbMvpStatus, CardTarget } from "./types";
import type { RangeBacktestRequest, RangeBacktestResult } from "./rangeBacktest";
import type {
  FeaturesResponse,
  AccountConnection,
  AccountConnectionOverview,
  AccountConnectionTestResult,
  AccountConnectionUpdate,
  AccountConnectionWrite,
  AccountPositionIdentity,
  AccountPositionSnapshot,
  AlertEvent,
  BigSpreadMute,
  BigSpreadMuteCreate,
  BigSpreadMuteRoute,
  AlertMessageTemplateSettings,
  AlertRule,
  AnnouncementExchangeOption,
  AnnouncementFilters,
  AnnouncementSettings,
  AstroAutomationSettings,
  AstroActionResult,
  AstroCardCreateRequest,
  AstroFuturesCardType,
  AstroCardVariant,
  AstroInstrumentRouteRequest,
  AstroCardSettings,
  AstroPairStatus,
  AstroPairPlan,
  AstroPreaddPreview,
  AstroPreaddRunResult,
  AstroPreaddSettings,
  AstroSdkStatus,
  FundingArbitragePreview,
  FundingArbitrageSettings,
  FloatingWatchSettings,
  GateTwapJobStatus,
  GateTwapMarketSnapshot,
  GateTwapPlan,
  GateTwapRequest,
  GateTwapRunRequest,
  HealthStatus,
  HyperliquidDexMarket,
  HyperliquidTradeStatusResult,
  HyperliquidTradeStatusWatch,
  ExchangeAnnouncement,
  IndexComponentChange,
  IndexComponentAutoWatchStatus,
  IndexComponentNotificationSettings,
  IndexComponentChangeFilters,
  IndexComponentSnapshot,
  IndexComponentSnapshotFilters,
  IndexComponentWatchItem,
  InstrumentLookupResult,
  InstrumentMarketCapResult,
  InstrumentStatisticsResult,
  OpportunityHistoryStats,
  OpportunityHistoryStatsQuery,
  PairSpreadCompareGroup,
  PairSpreadDiagnosticResult,
  PairSpreadFundingHistoryResult,
  PairSpreadQueryResult,
  PairSpreadPreset,
  PairSpreadFundingRecordRequest,
  PairSpreadFundingRecordStatus,
  MarketType,
  MarketFilters,
  MarketSnapshot,
  Opportunity,
  OpportunityFilters,
  PhonePriceAlertDiagnostics,
  PhonePriceAlertEvent,
  PhonePriceAlertRule,
  PremiumIndexCurrentSnapshot,
  PremiumIndexQueryResult,
  RiskSettings,
  ServiceControlStatus,
  ServiceRestartResult,
  SymbolSpreadQueryResult,
  TradeAvailabilityResult,
  TradeAvailabilityWatch
} from "./types";

const API_BASE = "/api";

export async function getShadowStatus(): Promise<import("./shadow").ShadowStatus> {
  return fetchJson("/shadow/status");
}

export async function getShadowBuckets(params: { dims: string; since?: string; until?: string; include_fake: boolean }): Promise<import("./shadow").ShadowBucket[]> {
  const query = new URLSearchParams({ dims: params.dims, include_fake: params.include_fake ? "1" : "0" });
  if (params.since) query.set("since", params.since);
  if (params.until) query.set("until", params.until);
  return fetchJson(`/shadow/buckets?${query}`);
}

export async function getShadowTrades(status?: "open" | "closed"): Promise<import("./shadow").ShadowTrade[]> {
  return fetchJson(`/shadow/trades?limit=100${status ? `&status=${status}` : ""}`);
}

export async function getFeatures(): Promise<FeaturesResponse> {
  return fetchJson<FeaturesResponse>("/features");
}

function buildUrl(path: string, params?: object) {
  const url = new URL(`${API_BASE}${path}`, window.location.origin);
  Object.entries((params ?? {}) as Record<string, string | number | boolean | string[] | undefined>).forEach(([key, value]) => {
    if (value !== undefined && value !== "") {
      if (Array.isArray(value)) {
        if (value.length > 0) {
          url.searchParams.set(key, value.join(","));
        }
      } else {
        url.searchParams.set(key, String(value));
      }
    }
  });
  return url.toString();
}

export class ApiError extends Error {
  constructor(message: string, public readonly status: number) {
    super(message);
    this.name = "ApiError";
  }
}

const PROXY_ERROR_MESSAGES: Partial<Record<number, string>> = {
  502: "后端服务暂时不可用，可能正在重启，请稍后重试。",
  503: "服务正在启动或暂时不可用，请稍后重试。",
  504: "后端服务响应超时，请稍后重试。"
};

function looksLikeHtmlError(text: string): boolean {
  return text.startsWith("<") || /<(?:!doctype\s+)?html(?:\s|>)|<head(?:\s|>)|<body(?:\s|>)/i.test(text);
}

function extractErrorMessage(text: string, status: number): string {
  if (status === 401) return "登录已失效，请重新登录。";
  const normalized = text.trim();
  if (!normalized) {
    return PROXY_ERROR_MESSAGES[status] ?? `请求失败（HTTP ${status}）`;
  }
  try {
    const parsed = JSON.parse(normalized) as { detail?: unknown };
    if (parsed && typeof parsed.detail === "string" && parsed.detail.trim()) {
      return parsed.detail;
    }
  } catch {
    // Non-JSON responses are handled below.
  }
  if (status === 502 || status === 503 || status === 504) {
    return PROXY_ERROR_MESSAGES[status]!;
  }
  if (looksLikeHtmlError(normalized)) {
    return `服务端返回异常响应（HTTP ${status}），请稍后重试`;
  }
  const compact = normalized.replace(/\s+/g, " ").trim();
  return compact.length > 160 ? `${compact.slice(0, 159)}…` : compact;
}

export function isAuthenticationError(error: unknown): error is ApiError {
  return error instanceof ApiError
    && error.status === 401;
}

async function fetchJson<T>(path: string, options: RequestInit = {}): Promise<T> {
  const response = await sessionFetch(buildUrl(path), {
    ...options,
    headers: {
      "Content-Type": "application/json",
      ...options.headers
    }
  });
  if (!response.ok) {
    const text = await response.text();
    throw new ApiError(extractErrorMessage(text, response.status), response.status);
  }
  if (response.status === 204 || response.status === 205) {
    return undefined as T;
  }
  return response.json() as Promise<T>;
}

export function listOpportunities(filters: OpportunityFilters): Promise<Opportunity[]> {
  const url = buildUrl("/opportunities", filters);
  return sessionFetch(url).then(async (response) => {
    if (!response.ok) {
      throw new Error(extractErrorMessage(await response.text(), response.status));
    }
    return response.json() as Promise<Opportunity[]>;
  });
}

export interface MobileCardControlState {
  env_enabled: boolean;
  dry_run: boolean;
  runtime_enabled: boolean;
  effective: boolean;
  changed_at: number | null;
  changed_by: string | null;
}

export function getMobileCardControl(): Promise<MobileCardControlState> {
  return fetchJson("/settings/mobile-card-control");
}

export function setMobileCardControl(enabled: boolean): Promise<MobileCardControlState> {
  return fetchJson("/settings/mobile-card-control", { method: "PUT", body: JSON.stringify({ enabled }) });
}

export function listMarkets(filters: MarketFilters = {}): Promise<MarketSnapshot[]> {
  const url = buildUrl("/markets", filters);
  return sessionFetch(url).then(async (response) => {
    if (!response.ok) {
      throw new Error(extractErrorMessage(await response.text(), response.status));
    }
    return response.json() as Promise<MarketSnapshot[]>;
  });
}

export function lookupInstrument(
  symbol: string,
  hyperliquidDex?: string,
  assetId?: string,
  signal?: AbortSignal
): Promise<InstrumentLookupResult> {
  const params = new URLSearchParams();
  if (hyperliquidDex) params.set("dex", hyperliquidDex);
  if (assetId) params.set("asset_id", assetId);
  const query = params.size ? `?${params.toString()}` : "";
  return fetchJson<InstrumentLookupResult>(`/instruments/${encodeURIComponent(symbol)}${query}`, { signal });
}

export function getInstrumentMarketCap(
  base: string,
  coinId?: string,
  signal?: AbortSignal
): Promise<InstrumentMarketCapResult> {
  const query = coinId ? `?${new URLSearchParams({ coin_id: coinId }).toString()}` : "";
  return fetchJson<InstrumentMarketCapResult>(`/instrument-market-cap/${encodeURIComponent(base)}${query}`, { signal });
}

export function getInstrumentStatistics(
  symbol: string,
  assetId?: string,
  signal?: AbortSignal
): Promise<InstrumentStatisticsResult> {
  const query = assetId ? `?${new URLSearchParams({ asset_id: assetId })}` : "";
  return fetchJson<InstrumentStatisticsResult>(`/instruments/${encodeURIComponent(symbol)}/statistics${query}`, { signal });
}

export async function getHyperliquidTradeStatus(
  symbol: string,
  dex?: string,
  rawSymbol?: string
): Promise<HyperliquidTradeStatusResult> {
  const params = new URLSearchParams();
  if (dex) params.set("dex", dex);
  if (rawSymbol) params.set("raw_symbol", rawSymbol);
  const query = params.size ? `?${params.toString()}` : "";
  const value = await fetchJson<unknown>(
    `/hyperliquid/trade-status/${encodeURIComponent(symbol)}${query}`
  );
  if (!value || typeof value !== "object" || !Array.isArray((value as HyperliquidTradeStatusResult).markets)) {
    throw new Error("Hyperliquid 交易状态响应格式无效");
  }
  return value as HyperliquidTradeStatusResult;
}

export async function listHyperliquidTradeStatusWatches(): Promise<HyperliquidTradeStatusWatch[]> {
  const value = await fetchJson<unknown>("/hyperliquid/trade-status/watches/list");
  if (!Array.isArray(value)) throw new Error("Hyperliquid 恢复监控响应格式无效");
  return value as HyperliquidTradeStatusWatch[];
}

export function createHyperliquidTradeStatusWatch(payload: {
  symbol: string;
  dex: string;
  raw_symbol: string;
  monitor_buy?: boolean;
  monitor_sell?: boolean;
}): Promise<HyperliquidTradeStatusWatch> {
  return fetchJson<HyperliquidTradeStatusWatch>("/hyperliquid/trade-status/watches", {
    method: "POST",
    body: JSON.stringify(payload)
  });
}

export function deleteHyperliquidTradeStatusWatch(watchId: string): Promise<{ status: string }> {
  return fetchJson<{ status: string }>(
    `/hyperliquid/trade-status/watches/${encodeURIComponent(watchId)}`,
    { method: "DELETE" }
  );
}

export async function getTradeAvailability(
  symbol: string,
  signal?: AbortSignal
): Promise<TradeAvailabilityResult> {
  const value = await fetchJson<unknown>(`/trade-status/${encodeURIComponent(symbol)}`, { signal });
  if (!value || typeof value !== "object" || !Array.isArray((value as TradeAvailabilityResult).markets)) {
    throw new Error("全交易所交易可用性响应格式无效");
  }
  return value as TradeAvailabilityResult;
}

export async function listTradeAvailabilityWatches(
  signal?: AbortSignal
): Promise<TradeAvailabilityWatch[]> {
  const value = await fetchJson<unknown>("/trade-status/watches/list", { signal });
  if (!Array.isArray(value)) throw new Error("交易可用性恢复监控响应格式无效");
  return value as TradeAvailabilityWatch[];
}

export function createTradeAvailabilityWatch(payload: {
  symbol: string;
  exchange: string;
  market_type: MarketType;
  raw_symbol: string;
  dex?: string | null;
  monitor_buy?: boolean;
  monitor_sell?: boolean;
}): Promise<TradeAvailabilityWatch> {
  return fetchJson<TradeAvailabilityWatch>("/trade-status/watches", {
    method: "POST",
    body: JSON.stringify(payload)
  });
}

export function deleteTradeAvailabilityWatch(watchId: string): Promise<{ status: string }> {
  return fetchJson<{ status: string }>(
    `/trade-status/watches/${encodeURIComponent(watchId)}`,
    { method: "DELETE" }
  );
}

export async function getFloatingWatchSettings(): Promise<FloatingWatchSettings> {
  const value = await fetchJson<unknown>("/settings/floating-watch");
  if (!value || typeof value !== "object") {
    return { symbols: [], pair_ids: [], hidden_positions: [] };
  }
  const candidate = value as Partial<FloatingWatchSettings>;
  return {
    symbols: Array.isArray(candidate.symbols)
      ? candidate.symbols.filter((item): item is string => typeof item === "string")
      : [],
    pair_ids: Array.isArray(candidate.pair_ids)
      ? candidate.pair_ids.filter((item): item is string => typeof item === "string")
      : [],
    hidden_positions: Array.isArray(candidate.hidden_positions)
      ? candidate.hidden_positions.filter(
        (item): item is AccountPositionIdentity => Boolean(
          item
          && typeof item === "object"
          && typeof (item as AccountPositionIdentity).id === "string"
        )
      )
      : []
  };
}

export async function mutateFloatingWatchItem(
  action: "add" | "remove",
  itemType: "symbol" | "pair",
  value: string
): Promise<FloatingWatchSettings> {
  return fetchJson<FloatingWatchSettings>("/settings/floating-watch/items", {
    method: "POST",
    body: JSON.stringify({ action, item_type: itemType, value })
  });
}

export async function listAccountPositions(): Promise<AccountPositionSnapshot> {
  const value = await fetchJson<unknown>("/account-positions");
  if (
    !value
    || typeof value !== "object"
    || !Array.isArray((value as AccountPositionSnapshot).positions)
    || !Array.isArray((value as AccountPositionSnapshot).accounts)
  ) {
    throw new Error("账户持仓响应格式无效");
  }
  return value as AccountPositionSnapshot;
}

export function listAccountConnections(): Promise<AccountConnectionOverview> {
  return fetchJson<AccountConnectionOverview>("/account-connections");
}

export function createAccountConnection(
  payload: AccountConnectionWrite
): Promise<AccountConnection> {
  return fetchJson<AccountConnection>("/account-connections", {
    method: "POST",
    body: JSON.stringify(payload)
  });
}

export function updateAccountConnection(
  connectionId: string,
  payload: AccountConnectionUpdate
): Promise<AccountConnection> {
  return fetchJson<AccountConnection>(`/account-connections/${encodeURIComponent(connectionId)}`, {
    method: "PUT",
    body: JSON.stringify(payload)
  });
}

export async function deleteAccountConnection(connectionId: string): Promise<void> {
  const response = await sessionFetch(buildUrl(`/account-connections/${encodeURIComponent(connectionId)}`), {
    method: "DELETE",
  });
  if (!response.ok) {
    throw new Error(extractErrorMessage(await response.text(), response.status));
  }
}

export function testSavedAccountConnection(
  connectionId: string
): Promise<AccountConnectionTestResult> {
  return fetchJson<AccountConnectionTestResult>(
    `/account-connections/${encodeURIComponent(connectionId)}/test`,
    { method: "POST" }
  );
}

export function testDraftAccountConnection(
  payload: AccountConnectionWrite
): Promise<AccountConnectionTestResult> {
  return fetchJson<AccountConnectionTestResult>("/account-connections/test", {
    method: "POST",
    body: JSON.stringify(payload)
  });
}

export async function mutateFloatingWatchPosition(
  action: "add" | "remove",
  position: AccountPositionIdentity
): Promise<FloatingWatchSettings> {
  return fetchJson<FloatingWatchSettings>("/settings/floating-watch/positions", {
    method: "POST",
    body: JSON.stringify({ action, position })
  });
}

export async function getHealth(): Promise<HealthStatus> {
  return fetchJson<HealthStatus>("/health");
}

export async function getRiskSettings(): Promise<RiskSettings> {
  return fetchJson<RiskSettings>("/settings/risk");
}

export async function getPremiumIndexAlertStatus(): Promise<{
  running: boolean;
  eligible_symbols?: number;
  last_sweep_seconds?: number | null;
  last_batch_at?: string | null;
  last_error_count?: number;
}> {
  return fetchJson("/settings/premium-index-alert-status");
}

export async function updateRiskSettings(settings: RiskSettings): Promise<RiskSettings> {
  // Mutes and exchange blacklists use atomic mutations; a stale risk form must not overwrite them.
  const { big_spread_alert_mutes: _mutes, triage_muted_exchanges: _triageMutedExchanges, ...risk } = settings;
  return fetchJson<RiskSettings>("/settings/risk", {
    method: "PUT",
    body: JSON.stringify(risk)
  });
}

export async function getAlertMessageTemplate(): Promise<AlertMessageTemplateSettings> {
  return fetchJson<AlertMessageTemplateSettings>("/settings/alert-message-template");
}

export async function updateAlertMessageTemplate(
  settings: AlertMessageTemplateSettings
): Promise<AlertMessageTemplateSettings> {
  return fetchJson<AlertMessageTemplateSettings>("/settings/alert-message-template", {
    method: "PUT",
    body: JSON.stringify(settings)
  });
}

export async function getAstroCardSettings(): Promise<AstroCardSettings> {
  return fetchJson<AstroCardSettings>("/settings/astro-card");
}

export async function updateAstroCardSettings(settings: AstroCardSettings): Promise<AstroCardSettings> {
  return fetchJson<AstroCardSettings>("/settings/astro-card", {
    method: "PUT",
    body: JSON.stringify(settings)
  });
}

export async function getAstroAutomationSettings(): Promise<AstroAutomationSettings> {
  return fetchJson<AstroAutomationSettings>("/settings/astro-automation");
}

export async function updateAstroAutomationSettings(
  settings: AstroAutomationSettings
): Promise<AstroAutomationSettings> {
  return fetchJson<AstroAutomationSettings>("/settings/astro-automation", {
    method: "PUT",
    body: JSON.stringify(settings)
  });
}

export async function getAnnouncementSettings(): Promise<AnnouncementSettings> {
  return fetchJson<AnnouncementSettings>("/settings/announcements");
}

export async function updateAnnouncementSettings(settings: AnnouncementSettings): Promise<AnnouncementSettings> {
  return fetchJson<AnnouncementSettings>("/settings/announcements", {
    method: "PUT",
    body: JSON.stringify(settings)
  });
}

export async function listAnnouncements(filters: AnnouncementFilters = {}): Promise<ExchangeAnnouncement[]> {
  const url = buildUrl("/announcements", { limit: 100, ...filters });
  return sessionFetch(url).then(async (response) => {
    if (!response.ok) {
      throw new Error(extractErrorMessage(await response.text(), response.status));
    }
    return response.json() as Promise<ExchangeAnnouncement[]>;
  });
}

export async function listAnnouncementExchanges(): Promise<AnnouncementExchangeOption[]> {
  return fetchJson<AnnouncementExchangeOption[]>("/announcements/exchanges");
}

export async function getFundingArbitrageSettings(): Promise<FundingArbitrageSettings> {
  return fetchJson<FundingArbitrageSettings>("/funding-arbitrage/settings");
}

export async function updateFundingArbitrageSettings(
  settings: FundingArbitrageSettings
): Promise<FundingArbitrageSettings> {
  return fetchJson<FundingArbitrageSettings>("/funding-arbitrage/settings", {
    method: "PUT",
    body: JSON.stringify(settings)
  });
}

export async function getFundingArbitragePreview(): Promise<FundingArbitragePreview> {
  return fetchJson<FundingArbitragePreview>("/funding-arbitrage/preview");
}

export async function getAstroPreaddExchanges(): Promise<string[]> {
  return fetchJson<string[]>("/astro/preadd/exchanges");
}

export async function getAstroPreaddSettings(): Promise<AstroPreaddSettings> {
  return fetchJson<AstroPreaddSettings>("/astro/preadd/settings");
}

export async function updateAstroPreaddSettings(settings: AstroPreaddSettings): Promise<AstroPreaddSettings> {
  return fetchJson<AstroPreaddSettings>("/astro/preadd/settings", {
    method: "PUT", body: JSON.stringify(settings)
  });
}

export async function getAstroPreaddPreview(): Promise<AstroPreaddPreview> {
  return fetchJson<AstroPreaddPreview>("/astro/preadd/preview");
}

export async function runAstroPreadd(
  candidateIds?: string[], cardVariant?: AstroCardVariant
): Promise<AstroPreaddRunResult> {
  return fetchJson<AstroPreaddRunResult>("/astro/preadd/run", {
    method: "POST", body: JSON.stringify({ candidate_ids: candidateIds ?? null, card_variant: cardVariant ?? null })
  });
}

export async function getGateTwapMarket(params: {
  contract?: string;
  settle?: string;
} = {}): Promise<GateTwapMarketSnapshot> {
  const url = buildUrl("/gate-twap/market", params);
  return sessionFetch(url).then(async (response) => {
    if (!response.ok) {
      throw new Error(extractErrorMessage(await response.text(), response.status));
    }
    return response.json() as Promise<GateTwapMarketSnapshot>;
  });
}

export async function previewGateTwap(request: GateTwapRequest): Promise<GateTwapPlan> {
  return fetchJson<GateTwapPlan>("/gate-twap/preview", {
    method: "POST",
    body: JSON.stringify(request)
  });
}

export async function startGateTwapJob(request: GateTwapRunRequest): Promise<GateTwapJobStatus> {
  return fetchJson<GateTwapJobStatus>("/gate-twap/jobs", {
    method: "POST",
    body: JSON.stringify(request)
  });
}

export async function listGateTwapJobs(): Promise<GateTwapJobStatus[]> {
  return fetchJson<GateTwapJobStatus[]>("/gate-twap/jobs");
}

export async function getGateTwapJob(jobId: string): Promise<GateTwapJobStatus> {
  return fetchJson<GateTwapJobStatus>(`/gate-twap/jobs/${jobId}`);
}

export async function cancelGateTwapJob(jobId: string): Promise<GateTwapJobStatus> {
  return fetchJson<GateTwapJobStatus>(`/gate-twap/jobs/${jobId}`, {
    method: "DELETE"
  });
}

export async function listAlertRules(): Promise<AlertRule[]> {
  return fetchJson<AlertRule[]>("/alerts/rules");
}

export async function createAlertRule(rule: AlertRule): Promise<AlertRule> {
  return fetchJson<AlertRule>("/alerts/rules", {
    method: "POST",
    body: JSON.stringify(rule)
  });
}

export async function updateAlertRule(id: string, rule: AlertRule): Promise<AlertRule> {
  return fetchJson<AlertRule>(`/alerts/rules/${id}`, {
    method: "PUT",
    body: JSON.stringify(rule)
  });
}

export async function deleteAlertRule(id: string): Promise<void> {
  await fetchJson(`/alerts/rules/${id}`, { method: "DELETE" });
}

export async function listAlertEvents(limit = 100): Promise<AlertEvent[]> {
  return fetchJson<AlertEvent[]>(`/alerts/events?limit=${limit}`);
}

export async function listBigSpreadMutes(): Promise<BigSpreadMute[]> {
  return fetchJson<BigSpreadMute[]>("/alerts/big-spread-mutes");
}

export async function createBigSpreadMute(mute: BigSpreadMuteCreate): Promise<BigSpreadMute[]> {
  return fetchJson<BigSpreadMute[]>("/alerts/big-spread-mutes", {
    method: "POST", body: JSON.stringify(mute)
  });
}

export async function deleteBigSpreadMute(route: BigSpreadMuteRoute): Promise<BigSpreadMute[]> {
  return fetchJson<BigSpreadMute[]>("/alerts/big-spread-mutes", {
    method: "DELETE", body: JSON.stringify(route)
  });
}

export async function listPhonePriceAlertRules(): Promise<PhonePriceAlertRule[]> {
  return fetchJson<PhonePriceAlertRule[]>("/phone-alerts/rules");
}

export async function createPhonePriceAlertRule(
  rule: PhonePriceAlertRule
): Promise<PhonePriceAlertRule> {
  return fetchJson<PhonePriceAlertRule>("/phone-alerts/rules", {
    method: "POST",
    body: JSON.stringify(rule)
  });
}

export async function updatePhonePriceAlertRule(
  id: string,
  rule: PhonePriceAlertRule
): Promise<PhonePriceAlertRule> {
  return fetchJson<PhonePriceAlertRule>(`/phone-alerts/rules/${id}`, {
    method: "PUT",
    body: JSON.stringify(rule)
  });
}

export async function deletePhonePriceAlertRule(id: string): Promise<void> {
  await fetchJson(`/phone-alerts/rules/${id}`, { method: "DELETE" });
}

export async function listPhonePriceAlertEvents(limit = 100): Promise<PhonePriceAlertEvent[]> {
  return fetchJson<PhonePriceAlertEvent[]>(`/phone-alerts/events?limit=${limit}`);
}

export async function getPhonePriceAlertDiagnostics(): Promise<PhonePriceAlertDiagnostics> {
  return fetchJson<PhonePriceAlertDiagnostics>("/phone-alerts/diagnostics");
}

export async function listIndexComponentChanges(
  filters: IndexComponentChangeFilters = {}
): Promise<IndexComponentChange[]> {
  const url = buildUrl("/index-components/changes", { limit: 100, ...filters });
  return sessionFetch(url).then(async (response) => {
    if (!response.ok) {
      throw new Error(extractErrorMessage(await response.text(), response.status));
    }
    return response.json() as Promise<IndexComponentChange[]>;
  });
}

export async function listIndexComponentSnapshots(
  filters: IndexComponentSnapshotFilters = {}
): Promise<IndexComponentSnapshot[]> {
  const url = buildUrl("/index-components/snapshots", { limit: 500, ...filters });
  return sessionFetch(url).then(async (response) => {
    if (!response.ok) {
      throw new Error(extractErrorMessage(await response.text(), response.status));
    }
    return response.json() as Promise<IndexComponentSnapshot[]>;
  });
}

export async function listIndexComponentWatchlist(): Promise<IndexComponentWatchItem[]> {
  return fetchJson<IndexComponentWatchItem[]>("/index-components/watchlist");
}

export async function getIndexComponentNotifications(): Promise<IndexComponentNotificationSettings> {
  return fetchJson<IndexComponentNotificationSettings>("/index-components/notifications");
}

export async function updateIndexComponentNotifications(enabled: boolean): Promise<IndexComponentNotificationSettings> {
  return fetchJson<IndexComponentNotificationSettings>("/index-components/notifications", {
    method: "PUT", body: JSON.stringify({ enabled })
  });
}

export async function getIndexComponentAutoWatch(): Promise<IndexComponentAutoWatchStatus> {
  return fetchJson<IndexComponentAutoWatchStatus>("/index-components/auto-watch");
}

export async function updateIndexComponentAutoWatch(enabled: boolean): Promise<IndexComponentAutoWatchStatus> {
  return fetchJson<IndexComponentAutoWatchStatus>("/index-components/auto-watch", {
    method: "PUT", body: JSON.stringify({ enabled })
  });
}

export async function syncIndexComponentAutoWatch(): Promise<IndexComponentAutoWatchStatus> {
  return fetchJson<IndexComponentAutoWatchStatus>("/index-components/auto-watch/sync", { method: "POST" });
}

export async function createIndexComponentWatchItem(
  item: Pick<IndexComponentWatchItem, "symbol" | "note">
): Promise<IndexComponentWatchItem> {
  return fetchJson<IndexComponentWatchItem>("/index-components/watchlist", {
    method: "POST",
    body: JSON.stringify(item)
  });
}

export async function deleteIndexComponentWatchItem(id: string): Promise<void> {
  await fetchJson(`/index-components/watchlist/${encodeURIComponent(id)}`, { method: "DELETE" });
}

export async function getOpportunityHistoryStats(
  query: OpportunityHistoryStatsQuery
): Promise<OpportunityHistoryStats> {
  const url = buildUrl("/history/opportunities/stats", query);
  return sessionFetch(url).then(async (response) => {
    if (!response.ok) {
      throw new Error(extractErrorMessage(await response.text(), response.status));
    }
    return response.json() as Promise<OpportunityHistoryStats>;
  });
}

export async function queryPairSpread(query: {
  leg1_exchange: string;
  leg1_symbol: string;
  leg1_market_type?: MarketType;
  leg1_dex?: string;
  leg2_exchange: string;
  leg2_symbol: string;
  leg2_market_type?: MarketType;
  leg2_dex?: string;
  hours?: number;
  interval_minutes?: number;
  interval_seconds?: number;
  leg2_multiplier?: number;
  end_at?: string;
  include_current?: boolean;
  include_series?: boolean;
  include_open_interest?: boolean;
  include_funding?: boolean;
  include_hourly_volume?: boolean;
}, signal?: AbortSignal): Promise<PairSpreadQueryResult> {
  const url = buildUrl("/pair-spread/query", query);
  return sessionFetch(url, { signal }).then(async (response) => {
    if (!response.ok) {
      const text = await response.text();
      throw new Error(extractErrorMessage(text, response.status));
    }
    return response.json() as Promise<PairSpreadQueryResult>;
  });
}

export function rangeBacktest(query: RangeBacktestRequest, signal?: AbortSignal): Promise<RangeBacktestResult> {
  return fetchJson<RangeBacktestResult>("/pair-spread/range-backtest", {
    method: "POST",
    body: JSON.stringify(query),
    signal
  });
}

export async function listPairSpreadPresets(): Promise<PairSpreadPreset[]> {
  const value = await fetchJson<unknown>("/pair-spread/presets");
  return Array.isArray(value) ? (value as PairSpreadPreset[]) : [];
}

export async function mergePairSpreadPresets(
  presets: PairSpreadPreset[]
): Promise<PairSpreadPreset[]> {
  return fetchJson<PairSpreadPreset[]>("/pair-spread/presets/merge", {
    method: "POST",
    body: JSON.stringify({ presets })
  });
}

export async function upsertPairSpreadPreset(
  preset: PairSpreadPreset
): Promise<PairSpreadPreset> {
  return fetchJson<PairSpreadPreset>(`/pair-spread/presets/${encodeURIComponent(preset.id)}`, {
    method: "PUT",
    body: JSON.stringify(preset)
  });
}

export async function deletePairSpreadPreset(id: string): Promise<void> {
  await fetchJson(`/pair-spread/presets/${encodeURIComponent(id)}`, {
    method: "DELETE",
  });
}

export async function listPairSpreadCompareGroups(): Promise<PairSpreadCompareGroup[]> {
  const value = await fetchJson<unknown>("/pair-spread/compare-groups");
  return Array.isArray(value) ? (value as PairSpreadCompareGroup[]) : [];
}

export async function upsertPairSpreadCompareGroup(
  group: PairSpreadCompareGroup
): Promise<PairSpreadCompareGroup> {
  return fetchJson<PairSpreadCompareGroup>(`/pair-spread/compare-groups/${encodeURIComponent(group.id)}`, {
    method: "PUT",
    body: JSON.stringify(group)
  });
}

export async function deletePairSpreadCompareGroup(id: string): Promise<void> {
  await fetchJson(`/pair-spread/compare-groups/${encodeURIComponent(id)}`, {
    method: "DELETE",
  });
}

export async function listHyperliquidMarkets(): Promise<HyperliquidDexMarket[]> {
  const value = await fetchJson<unknown>("/pair-spread/hyperliquid-markets");
  return Array.isArray(value) ? (value as HyperliquidDexMarket[]) : [];
}

export async function querySymbolExchangeSpreads(query: {
  symbol: string;
  market_type?: MarketType;
  base_exchange?: string;
  exchanges?: string[];
  hours?: number;
  interval_seconds?: number;
  end_at?: string;
  include_current?: boolean;
}): Promise<SymbolSpreadQueryResult> {
  const url = buildUrl("/pair-spread/symbol-query", query);
  return sessionFetch(url).then(async (response) => {
    if (!response.ok) {
      const text = await response.text();
      throw new Error(extractErrorMessage(text, response.status));
    }
    return response.json() as Promise<SymbolSpreadQueryResult>;
  });
}

export async function queryPairSpreadDiagnostics(query: {
  leg1_exchange: string;
  leg1_symbol: string;
  leg1_market_type?: MarketType;
  leg1_dex?: string;
  leg2_exchange: string;
  leg2_symbol: string;
  leg2_market_type?: MarketType;
  leg2_dex?: string;
  hours?: number;
  threshold_pct?: number;
  interval_seconds?: number;
  leg2_multiplier?: number;
  end_at?: string;
}): Promise<PairSpreadDiagnosticResult> {
  const url = buildUrl("/pair-spread/diagnostics", query);
  return sessionFetch(url).then(async (response) => {
    if (!response.ok) {
      const text = await response.text();
      throw new Error(extractErrorMessage(text, response.status));
    }
    return response.json() as Promise<PairSpreadDiagnosticResult>;
  });
}

export async function queryPairSpreadFundingHistory(query: {
  leg1_exchange: string;
  leg1_symbol: string;
  leg1_market_type?: MarketType;
  leg1_dex?: string;
  leg2_exchange: string;
  leg2_symbol: string;
  leg2_market_type?: MarketType;
  leg2_dex?: string;
  hours?: number;
  leg2_multiplier?: number;
  start_at?: string;
  end_at?: string;
}): Promise<PairSpreadFundingHistoryResult> {
  const url = buildUrl("/pair-spread/funding-history", query);
  return sessionFetch(url).then(async (response) => {
    if (!response.ok) {
      const text = await response.text();
      throw new Error(extractErrorMessage(text, response.status));
    }
    return response.json() as Promise<PairSpreadFundingHistoryResult>;
  });
}

export async function getPairSpreadFundingRecordStatus(query: {
  leg1_exchange: string;
  leg1_symbol: string;
  leg1_market_type?: MarketType;
  leg1_dex?: string;
  leg2_exchange: string;
  leg2_symbol: string;
  leg2_market_type?: MarketType;
  leg2_dex?: string;
  hours?: number;
  leg2_multiplier?: number;
  end_at?: string;
}): Promise<PairSpreadFundingRecordStatus> {
  const url = buildUrl("/pair-spread/funding-records/status", query);
  return sessionFetch(url).then(async (response) => {
    if (!response.ok) {
      const text = await response.text();
      throw new Error(extractErrorMessage(text, response.status));
    }
    return response.json() as Promise<PairSpreadFundingRecordStatus>;
  });
}

export async function startPairSpreadFundingRecord(
  request: PairSpreadFundingRecordRequest,
  hours = 72
): Promise<PairSpreadFundingRecordStatus> {
  return fetchJson<PairSpreadFundingRecordStatus>(
    `/pair-spread/funding-records/watch?hours=${hours}`,
    {
      method: "POST",
      body: JSON.stringify(request)
    }
  );
}

export async function stopPairSpreadFundingRecord(
  request: PairSpreadFundingRecordRequest,
  hours = 72
): Promise<PairSpreadFundingRecordStatus> {
  return fetchJson<PairSpreadFundingRecordStatus>(
    `/pair-spread/funding-records/watch?hours=${hours}`,
    {
      method: "DELETE",
      body: JSON.stringify(request)
    }
  );
}

export async function queryPremiumIndex(query: {
  exchange: string;
  symbol: string;
  dex?: string;
  hours?: number;
  interval_minutes?: number;
}): Promise<PremiumIndexQueryResult> {
  const url = buildUrl("/premium-index/query", query);
  return sessionFetch(url).then(async (response) => {
    if (!response.ok) {
      const text = await response.text();
      throw new Error(extractErrorMessage(text, response.status));
    }
    return response.json() as Promise<PremiumIndexQueryResult>;
  });
}

export async function getCurrentPremiumIndex(query: {
  exchange: string;
  symbol: string;
  dex?: string;
}): Promise<PremiumIndexCurrentSnapshot> {
  const url = buildUrl("/premium-index/current", query);
  return sessionFetch(url).then(async (response) => {
    if (!response.ok) {
      const text = await response.text();
      throw new Error(extractErrorMessage(text, response.status));
    }
    return response.json() as Promise<PremiumIndexCurrentSnapshot>;
  });
}

export async function createTestAlertEvent(): Promise<AlertEvent> {
  return fetchJson<AlertEvent>("/alerts/test", {
    method: "POST",
    body: JSON.stringify({})
  });
}

export async function getServiceControlStatus(): Promise<ServiceControlStatus> {
  return fetchJson<ServiceControlStatus>("/admin/service-control");
}

export async function restartServiceControl(service: "backend" | "frontend"): Promise<ServiceRestartResult> {
  return fetchJson<ServiceRestartResult>(`/admin/service-control/${service}/restart`, {
    method: "POST",
    body: JSON.stringify({})
  });
}

export async function getAstroStatus(): Promise<AstroSdkStatus> {
  return fetchJson<AstroSdkStatus>("/astro/status");
}

export async function previewAstroPair(opportunityId: string, target: CardTarget = "astro", futuresCardType?: AstroFuturesCardType): Promise<AstroPairPlan> {
  const params = new URLSearchParams();
  if (target !== "astro" || futuresCardType) params.set("target", target);
  if (target === "astro" && futuresCardType) params.set("futures_card_type", futuresCardType);
  const query = params.toString();
  return fetchJson<AstroPairPlan>(`/astro/preview/${opportunityId}${query ? `?${query}` : ""}`);
}

export async function createAstroCard(
  opportunityId: string,
  request: AstroCardCreateRequest = {}
): Promise<AstroActionResult> {
  return fetchJson<AstroActionResult>(`/astro/opportunities/${opportunityId}/card`, {
    method: "POST",
    body: JSON.stringify(request)
  });
}

export async function previewInstrumentAstroPair(
  route: AstroInstrumentRouteRequest, target: CardTarget = "astro",
  thresholds: Pick<AstroCardCreateRequest, "open_spread_pct" | "close_spread_pct"> = {},
  futuresCardType?: AstroFuturesCardType
): Promise<AstroPairPlan> {
  return fetchJson<AstroPairPlan>(`/astro/instrument/preview${target === "astro" ? "" : `?target=${target}`}`, {
    method: "POST",
    body: JSON.stringify({ ...route, ...(target === "astro" ? { ...thresholds, futures_card_type: futuresCardType } : {}) })
  });
}

export function lookupInstrumentAstroCard(route: AstroInstrumentRouteRequest) {
  return fetchJson<import("./types").AstroCardLookup>("/astro/instrument/card/lookup", {
    method: "POST", body: JSON.stringify(route)
  });
}

export function updateInstrumentAstroCard(payload: {
  route: AstroInstrumentRouteRequest; open_spread_pct: number; close_spread_pct: number;
  card_id?: string;
  expected_open_position?: string; expected_close_position?: string;
}) {
  return fetchJson<AstroActionResult>("/astro/instrument/card/update", {
    method: "POST", body: JSON.stringify(payload)
  });
}

export async function createInstrumentAstroCard(
  route: AstroInstrumentRouteRequest,
  expectedOpenSpreadPct: number,
  card: AstroCardCreateRequest = {}
): Promise<AstroActionResult> {
  return fetchJson<AstroActionResult>("/astro/instrument/card", {
    method: "POST",
    body: JSON.stringify({
      route,
      card,
      expected_open_spread_pct: expectedOpenSpreadPct
    })
  });
}

export async function listAstroPairs(): Promise<AstroPairStatus[]> {
  const value = await fetchJson<unknown>("/astro/pairs");
  if (!Array.isArray(value)) throw new Error("Astro 卡片列表格式无效");
  return value.filter(
    (item): item is AstroPairStatus => typeof item === "object" && item !== null && !Array.isArray(item)
  );
}

export function getMarketIdentities(search = "", offset = 0, limit = 50): Promise<import("./types").MarketIdentityOverview> {
  return fetchJson(`/market-identities?${new URLSearchParams({ search, offset: String(offset), limit: String(limit) })}`);
}
export function saveMarketIdentity(value: import("./types").MarketIdentityMutation): Promise<import("./types").MarketBinding> {
  return fetchJson("/market-identities/binding", { method: "PUT", body: JSON.stringify(value) });
}
export function previewMarketIdentity(value: import("./types").MarketIdentityMutation): Promise<{ affected_opportunities: number }> {
  return fetchJson("/market-identities/binding-preview", { method: "POST", body: JSON.stringify(value) });
}
export function saveMarketValidationSettings(value: import("./types").MarketValidationSettings): Promise<import("./types").MarketValidationSettings> {
  return fetchJson("/market-identities/settings", { method: "PUT", body: JSON.stringify(value) });
}
export function getMarketCardAudit(): Promise<Array<{ card_id?: string; card_name: string; errors: string[]; validation?: { blockers: Array<{ message: string }> } }>> {
  return fetchJson("/market-identities/card-audit");
}

export async function getArbMvpStatus(): Promise<ArbMvpStatus> {
  return fetchJson<ArbMvpStatus>("/arb-mvp/status");
}

export interface LoginSession {
  created_at: number;
  expires_at: number;
  last_seen_at: number;
  ip: string;
  user_agent: string;
  current: boolean;
}

export function login(password: string, code: string): Promise<{ ok: boolean }> {
  return fetchJson("/auth/login", { method: "POST", body: JSON.stringify({ password, code }) });
}
export function listSessions(): Promise<LoginSession[]> {
  return fetchJson("/auth/sessions");
}
export function logout(): Promise<{ ok: boolean }> {
  return fetchJson("/auth/logout", { method: "POST" });
}
export function revokeAllSessions(): Promise<{ ok: boolean }> {
  return fetchJson("/auth/sessions/revoke-all", { method: "POST" });
}
