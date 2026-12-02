import {
  Alert,
  Button,
  Checkbox,
  Collapse,
  Descriptions,
  Form,
  Input,
  InputNumber,
  Modal,
  Popover,
  Radio,
  Segmented,
  Space,
  Switch,
  Table,
  Tag,
  Tooltip,
  Typography,
  message
} from "antd";
import { useEffect, useMemo, useRef, useState } from "react";
import dayjs from "dayjs";
import utc from "dayjs/plugin/utc";
import { EyeOutlined, InfoCircleOutlined, StopOutlined } from "@ant-design/icons";
import type { ColumnsType } from "antd/es/table";

import {
  createAstroCard,
  getArbMvpStatus,
  getOpportunityHistoryStats,
  getRiskSettings,
  previewAstroPair,
  updateRiskSettings
} from "../api/client";
import type {
  ArbMvpStatus,
  CardTarget,
  AstroFuturesCardType,
  AstroCardVariant,
  AstroFieldAssumption,
  AstroPairPlan,
  ExchangePollState,
  Opportunity,
  OpportunityList,
  OpportunityFilters,
  OpportunityHistoryPoint,
  OpportunityHistoryStats,
  OpportunitySpreadStats,
  OpportunityType,
  RiskSettings
} from "../api/types";
import { OpportunityTable } from "../components/OpportunityTable";
import {
  formatAstroThreshold, FuturesCardSelector, PausedCardConfirmation, previewFuturesType,
  useAstroSubmitResult, type AstroSizingFormValues, type FuturesPreviewSelection
} from "../components/astroCard/AstroCardCreateModal";
import { AstroCardVariantSelector, selectedAstroRoutes, supportsAstroCardVariant } from "../components/AstroCardVariantSelector";
import { TopFilters } from "../components/TopFilters";
import { defaultHiddenRiskLabels } from "../constants/riskLabels";
import { useRadarStore } from "../state/useRadarStore";

dayjs.extend(utc);

function normalizeSymbol(value: string): string {
  return value.trim().toUpperCase().replace(/[-_]/g, "");
}

// Matches antd Statistic precision: truncate, do not round.
function truncatedFixed(value: number, precision: number): string {
  const [integer, fraction = ""] = String(value).split(".");
  return `${integer}.${fraction.padEnd(precision, "0").slice(0, precision)}`;
}

function normalizeOpportunityList(payload: Opportunity[] | OpportunityList): OpportunityList {
  return Array.isArray(payload) ? { opportunities: payload } : payload;
}

function normalizeSymbols(values: string[] | undefined): string[] {
  return Array.from(
    new Set((values ?? []).map((item) => normalizeSymbol(item)).filter((item) => item.length > 0))
  );
}

function normalizeManualBlockSymbol(value: string): string {
  const normalized = normalizeSymbol(value);
  return normalized && !normalized.endsWith("USDT") ? `${normalized}USDT` : normalized;
}

function jsonBlock(value: unknown): string {
  return JSON.stringify(value, null, 2);
}

const astroAssumptionColumns: ColumnsType<AstroFieldAssumption> = [
  {
    title: "Field",
    dataIndex: "field",
    width: 136,
    render: (value: string, row) => (
      <Space direction="vertical" size={2}>
        <Typography.Text strong>{value}</Typography.Text>
        <Tag color={row.needs_verification ? "orange" : "green"}>
          {row.needs_verification ? "Needs verification" : "Confirmed"}
        </Tag>
      </Space>
    )
  },
  {
    title: "Source",
    dataIndex: "source",
    width: 180
  },
  {
    title: "Assumed value",
    dataIndex: "assumed_value",
    width: 160,
    render: (value: string) => <Typography.Text code>{value}</Typography.Text>
  },
  {
    title: "Note",
    dataIndex: "note"
  }
];

type ExchangeStateRow = ExchangePollState & {
  exchange: string;
};

const dashboardFilterStorageKey = "taoli1.dashboard.filters.v1";
const dashboardHealthExpandedStorageKey = "dashboard-health-expanded";
const opportunityTypes: OpportunityType[] = ["SF", "FF", "SS"];
const spreadHistoryRanges = [
  { label: "24h", value: 24 },
  { label: "72h", value: 72 },
  { label: "7天", value: 168 },
  { label: "30天", value: 720 }
];

function isOpportunityType(value: unknown): value is OpportunityType {
  return typeof value === "string" && opportunityTypes.includes(value as OpportunityType);
}

function normalizeOpportunityTypes(value: unknown): OpportunityType[] {
  if (!Array.isArray(value)) {
    return [];
  }
  return Array.from(new Set(value.filter(isOpportunityType)));
}

function defaultDashboardFilters(): OpportunityFilters {
  return {
    include_risky: false,
    sort_by: "open_spread_pct",
    sort_order: "desc",
    hidden_risk_labels: defaultHiddenRiskLabels,
    exclude_types: [],
    limit: 120
  };
}

function loadPersistedDashboardFilters(): Partial<OpportunityFilters> {
  if (typeof window === "undefined") {
    return {};
  }
  try {
    const raw = window.localStorage.getItem(dashboardFilterStorageKey);
    if (!raw) {
      return {};
    }
    const parsed = JSON.parse(raw) as { exclude_types?: unknown };
    const excludeTypes = normalizeOpportunityTypes(parsed.exclude_types);
    return excludeTypes.length > 0 ? { exclude_types: excludeTypes } : {};
  } catch {
    return {};
  }
}

function initialDashboardFilters(): OpportunityFilters {
  return {
    ...defaultDashboardFilters(),
    ...loadPersistedDashboardFilters()
  };
}

function savePersistedDashboardFilters(filters: OpportunityFilters): void {
  if (typeof window === "undefined") {
    return;
  }
  const excludeTypes = normalizeOpportunityTypes(filters.exclude_types);
  try {
    if (excludeTypes.length > 0) {
      window.localStorage.setItem(
        dashboardFilterStorageKey,
        JSON.stringify({ exclude_types: excludeTypes })
      );
    } else {
      window.localStorage.removeItem(dashboardFilterStorageKey);
    }
  } catch {
    // Ignore storage failures; filters still work for the current page lifetime.
  }
}

function formatExchangeTimestamp(value: string | null | undefined): string {
  return value ? dayjs.utc(value).format("MM-DD HH:mm:ss [UTC]") : "-";
}

function formatPct(value: number | null | undefined): string {
  return typeof value === "number" && Number.isFinite(value) ? `${value.toFixed(3)}%` : "-";
}

function formatSigned(value: number | null | undefined): string {
  if (typeof value !== "number" || !Number.isFinite(value)) {
    return "-";
  }
  return `${value >= 0 ? "+" : ""}${value.toFixed(2)}`;
}

function spreadStatus(stats: OpportunitySpreadStats): { color: string; label: string } {
  if (typeof stats.current !== "number") {
    return { color: "default", label: "暂无当前值" };
  }
  if (typeof stats.p95 === "number" && stats.current >= stats.p95) {
    return { color: "green", label: "高于p95" };
  }
  if (typeof stats.p05 === "number" && stats.current <= stats.p05) {
    return { color: "orange", label: "低于p05" };
  }
  if (typeof stats.mean === "number" && stats.current >= stats.mean) {
    return { color: "blue", label: "高于均值" };
  }
  return { color: "default", label: "均值附近" };
}

function valuePath(
  points: OpportunityHistoryPoint[],
  field: keyof Pick<
    OpportunityHistoryPoint,
    "open_spread_pct" | "close_spread_pct" | "fee_adjusted_open_pct"
  >,
  xAt: (index: number) => number,
  yAt: (value: number) => number
): string {
  return points
    .map((point, index) => `${index === 0 ? "M" : "L"} ${xAt(index).toFixed(1)} ${yAt(point[field]).toFixed(1)}`)
    .join(" ");
}

function SpreadHistoryChart({ stats }: { stats: OpportunityHistoryStats }) {
  const points = stats.points;
  const width = 920;
  const height = 300;
  const padding = { top: 18, right: 64, bottom: 34, left: 52 };
  const chartWidth = width - padding.left - padding.right;
  const chartHeight = height - padding.top - padding.bottom;
  if (points.length === 0) {
    return (
      <div className="spread-history-empty" data-testid="spread-history-chart">
        暂无价差历史样本
      </div>
    );
  }
  const values = points.flatMap((point) => [
    point.open_spread_pct,
    point.close_spread_pct,
    point.fee_adjusted_open_pct
  ]);
  [
    stats.open_spread_pct.mean,
    stats.open_spread_pct.p05,
    stats.open_spread_pct.p95,
    stats.open_spread_pct.current
  ].forEach((value) => {
    if (typeof value === "number" && Number.isFinite(value)) {
      values.push(value);
    }
  });
  const rawMin = Math.min(...values);
  const rawMax = Math.max(...values);
  const span = rawMax - rawMin || 1;
  const min = rawMin - span * 0.12;
  const max = rawMax + span * 0.12;
  const xAt = (index: number) =>
    padding.left + (points.length === 1 ? chartWidth / 2 : (chartWidth * index) / (points.length - 1));
  const yAt = (value: number) => padding.top + ((max - value) / (max - min)) * chartHeight;
  const referenceLines = [
    { label: "p95上边界", value: stats.open_spread_pct.p95, color: "#b45309" },
    { label: "历史均值", value: stats.open_spread_pct.mean, color: "#0f766e" },
    { label: "p05下边界", value: stats.open_spread_pct.p05, color: "#64748b" }
  ].filter((line): line is { label: string; value: number; color: string } => typeof line.value === "number");
  const first = points[0];
  const last = points[points.length - 1];

  return (
    <div className="spread-history-chart-wrap">
      <svg
        className="spread-history-chart"
        data-testid="spread-history-chart"
        role="img"
        aria-label="价差历史统计图"
        viewBox={`0 0 ${width} ${height}`}
      >
        <rect x={padding.left} y={padding.top} width={chartWidth} height={chartHeight} rx="4" />
        {[0, 0.25, 0.5, 0.75, 1].map((tick) => {
          const y = padding.top + chartHeight * tick;
          const value = max - (max - min) * tick;
          return (
            <g key={tick}>
              <line className="spread-grid-line" x1={padding.left} y1={y} x2={padding.left + chartWidth} y2={y} />
              <text className="spread-axis-label" x={padding.left - 8} y={y + 4} textAnchor="end">
                {formatPct(value)}
              </text>
            </g>
          );
        })}
        {referenceLines.map((line) => {
          const y = yAt(line.value);
          return (
            <g key={line.label}>
              <line
                className="spread-reference-line"
                x1={padding.left}
                y1={y}
                x2={padding.left + chartWidth}
                y2={y}
                stroke={line.color}
              />
              <text className="spread-reference-label" x={padding.left + chartWidth + 8} y={y + 4}>
                {line.label}
              </text>
            </g>
          );
        })}
        <path
          className="spread-line spread-line-open"
          d={valuePath(points, "open_spread_pct", xAt, yAt)}
        />
        <path
          className="spread-line spread-line-close"
          d={valuePath(points, "close_spread_pct", xAt, yAt)}
        />
        <path
          className="spread-line spread-line-fee"
          d={valuePath(points, "fee_adjusted_open_pct", xAt, yAt)}
        />
        <circle
          className="spread-current-point"
          cx={xAt(points.length - 1)}
          cy={yAt(last.open_spread_pct)}
          r="4.8"
        />
        <text className="spread-axis-label" x={padding.left} y={height - 10}>
          {dayjs.utc(first.observed_at).format("MM-DD HH:mm")}
        </text>
        <text className="spread-axis-label" x={padding.left + chartWidth} y={height - 10} textAnchor="end">
          {dayjs.utc(last.observed_at).format("MM-DD HH:mm")}
        </text>
      </svg>
      <div className="spread-chart-legend">
        <span className="legend-open">开仓差</span>
        <span className="legend-close">平仓差</span>
        <span className="legend-fee">扣费开仓差</span>
      </div>
    </div>
  );
}

function StatTile({
  label,
  value,
  extra
}: {
  label: string;
  value: string | number;
  extra?: string;
}) {
  return (
    <div className="spread-stat-tile">
      <Typography.Text type="secondary">{label}</Typography.Text>
      <Typography.Title level={4}>{value}</Typography.Title>
      {extra ? <Typography.Text type="secondary">{extra}</Typography.Text> : null}
    </div>
  );
}

function SpreadStatsDescriptions({ stats }: { stats: OpportunityHistoryStats }) {
  return (
    <Descriptions bordered size="small" column={4} className="spread-history-descriptions">
      <Descriptions.Item label="开仓均值">{formatPct(stats.open_spread_pct.mean)}</Descriptions.Item>
      <Descriptions.Item label="开仓中位">{formatPct(stats.open_spread_pct.median)}</Descriptions.Item>
      <Descriptions.Item label="开仓p05">{formatPct(stats.open_spread_pct.p05)}</Descriptions.Item>
      <Descriptions.Item label="开仓p95">{formatPct(stats.open_spread_pct.p95)}</Descriptions.Item>
      <Descriptions.Item label="平仓当前">{formatPct(stats.close_spread_pct.current)}</Descriptions.Item>
      <Descriptions.Item label="平仓均值">{formatPct(stats.close_spread_pct.mean)}</Descriptions.Item>
      <Descriptions.Item label="扣费当前">{formatPct(stats.fee_adjusted_open_pct.current)}</Descriptions.Item>
      <Descriptions.Item label="扣费均值">{formatPct(stats.fee_adjusted_open_pct.mean)}</Descriptions.Item>
      <Descriptions.Item label="下周期资金均值">
        {formatPct(stats.net_funding_next_pct.mean)}
      </Descriptions.Item>
      <Descriptions.Item label="下周期资金当前">
        {formatPct(stats.net_funding_next_pct.current)}
      </Descriptions.Item>
      <Descriptions.Item label="开仓z-score">
        {formatSigned(stats.open_spread_pct.z_score)}
      </Descriptions.Item>
      <Descriptions.Item label="决策状态">
        <Tag color={spreadStatus(stats.open_spread_pct).color}>
          {spreadStatus(stats.open_spread_pct).label}
        </Tag>
      </Descriptions.Item>
    </Descriptions>
  );
}

function exchangeStatusColor(status: ExchangePollState["status"] | null | undefined): string | undefined {
  switch (status) {
    case "healthy":
      return "green";
    case "degraded":
      return "gold";
    case "cooling_down":
      return "red";
    default:
      return undefined;
  }
}

function exchangeStatusLabel(status: ExchangePollState["status"] | null | undefined): string {
  return status ?? "unknown";
}

function formatFailureCount(value: number | null | undefined): string | number {
  return typeof value === "number" ? value : "n/a";
}

function formatInFlight(value: boolean | null | undefined) {
  if (typeof value !== "boolean") {
    return <Tag>unknown</Tag>;
  }
  return <Tag color={value ? "blue" : "default"}>{value ? "yes" : "no"}</Tag>;
}

function pairNumber(pair: Record<string, unknown> | null | undefined, key: string): number | undefined {
  const value = pair?.[key];
  if (typeof value === "number" && Number.isFinite(value)) {
    return value;
  }
  if (typeof value === "string") {
    const parsed = Number(value);
    return Number.isFinite(parsed) ? parsed : undefined;
  }
  return undefined;
}

function pairString(pair: Record<string, unknown> | null | undefined, key: string): string {
  const value = pair?.[key];
  if (value === null || value === undefined) {
    return "-";
  }
  return String(value);
}

function pairBoolean(pair: Record<string, unknown> | null | undefined, key: string): boolean | undefined {
  const value = pair?.[key];
  if (typeof value === "boolean") {
    return value;
  }
  if (typeof value === "string") {
    const normalized = value.trim().toLowerCase();
    if (normalized === "true") {
      return true;
    }
    if (normalized === "false") {
      return false;
    }
  }
  return undefined;
}

function sizingFromPlan(plan: AstroPairPlan): AstroSizingFormValues {
  return {
    max_trade_usdt: pairNumber(plan.pair, "maxTradeUSDT") ?? 0,
    leverage: pairNumber(plan.pair, "leverage") ?? 1,
    min_notional: pairNumber(plan.pair, "minNotional") ?? 0,
    max_notional: pairNumber(plan.pair, "maxNotional") ?? 0,
    open_enabled: pairBoolean(plan.pair, "disableOpen") === false,
    card_variant: plan.card_variant ?? "both",
    save_as_default: false
  };
}

const exchangeStateColumns: ColumnsType<ExchangeStateRow> = [
  {
    title: "Exchange",
    dataIndex: "exchange",
    width: 120,
    render: (value: string) => <Typography.Text strong>{value}</Typography.Text>
  },
  {
    title: "Status",
    dataIndex: "status",
    width: 120,
    render: (value: ExchangePollState["status"] | null | undefined) => (
      <Tag color={exchangeStatusColor(value)}>{exchangeStatusLabel(value)}</Tag>
    )
  },
  {
    title: "Last success UTC",
    dataIndex: "last_success_at",
    width: 132,
    render: (value: string | null) => formatExchangeTimestamp(value)
  },
  {
    title: "Last error UTC",
    dataIndex: "last_error_at",
    width: 132,
    render: (value: string | null) => formatExchangeTimestamp(value)
  },
  {
    title: "Failures",
    dataIndex: "consecutive_failures",
    width: 84,
    align: "right",
    render: (value: number | null | undefined) => formatFailureCount(value)
  },
  {
    title: "Cooldown UTC",
    dataIndex: "cooldown_until",
    width: 132,
    render: (value: string | null) => formatExchangeTimestamp(value)
  },
  {
    title: "Next due UTC",
    dataIndex: "next_due_at",
    width: 132,
    render: (value: string | null) => formatExchangeTimestamp(value)
  },
  {
    title: "In flight",
    dataIndex: "in_flight",
    width: 92,
    render: (value: boolean | null | undefined) => formatInFlight(value)
  }
];

export function DashboardPage() {
  const [astroSizingForm] = Form.useForm<AstroSizingFormValues>();
  const [cardTarget, setCardTarget] = useState<CardTarget>("astro");
  const [arbStatus, setArbStatus] = useState<ArbMvpStatus | null>(null);
  const astroSizingRef = useRef<Partial<Pick<AstroSizingFormValues, "max_trade_usdt" | "leverage" | "min_notional" | "max_notional">>>({});
  const arbSizingRef = useRef<Partial<Pick<AstroSizingFormValues, "max_trade_usdt" | "leverage" | "min_notional" | "max_notional">>>({});
  const [readyPreviewTarget, setReadyPreviewTarget] = useState<CardTarget | null>(null);
  const astroPreviewRequestIdRef = useRef(0);
  const [futuresPreviewSelection, setFuturesPreviewSelection] = useState<FuturesPreviewSelection | null>(null);

  const [filters, setFilters] = useState<OpportunityFilters>(() => initialDashboardFilters());
  const [riskSettings, setRiskSettings] = useState<RiskSettings | null>(null);
  const [savingSymbol, setSavingSymbol] = useState<string | null>(null);
  const [manualBlockSymbol, setManualBlockSymbol] = useState("");
  const [healthExpanded, setHealthExpanded] = useState(() => {
    try {
      return window.localStorage.getItem(dashboardHealthExpandedStorageKey) === "true";
    } catch {
      return false;
    }
  });
  const [settingsLoaded, setSettingsLoaded] = useState(false);
  const [astroPreviewOpportunity, setAstroPreviewOpportunity] = useState<Opportunity | null>(null);
  const [astroPreviewPlan, setAstroPreviewPlan] = useState<AstroPairPlan | null>(null);
  const selectedCardVariant: AstroCardVariant = Form.useWatch("card_variant", astroSizingForm)
    ?? astroPreviewPlan?.card_variant ?? "both";
  const [astroPreviewLoading, setAstroPreviewLoading] = useState(false);
  const [astroPreviewError, setAstroPreviewError] = useState<string | null>(null);
  const [astroSubmitLoading, setAstroSubmitLoading] = useState(false);
  const submission = useAstroSubmitResult();
  const { result: astroSubmitResult, setResult: setAstroSubmitResult } = submission;
  const [astroSubmitError, setAstroSubmitError] = useState<string | null>(null);
  const [historyOpportunity, setHistoryOpportunity] = useState<Opportunity | null>(null);
  const [historyStats, setHistoryStats] = useState<OpportunityHistoryStats | null>(null);
  const [historyLoading, setHistoryLoading] = useState(false);
  const [historyError, setHistoryError] = useState<string | null>(null);
  const [historyHours, setHistoryHours] = useState(168);
  const [autoRefresh, setAutoRefresh] = useState(true);
  const [refreshIntervalMs, setRefreshIntervalMs] = useState(8000);
  const metadataFilters = useMemo(() => ({ ...filters, include_metadata: true }), [filters]);
  const { opportunities: opportunityPayload, health, loading, error, refresh } = useRadarStore(
    metadataFilters,
    settingsLoaded,
    { autoRefresh, refreshIntervalMs }
  );
  // The existing store forwards JSON unchanged; accept both the opt-in envelope and legacy arrays.
  const { opportunities, excluded_stale: excludedStale } = normalizeOpportunityList(opportunityPayload);
  const errors = health?.exchange_errors ?? {};
  const exchangeStates = useMemo(
    () =>
      Object.entries(health?.exchange_states ?? {}).map(([exchange, state]) => ({
        exchange,
        ...state
      })),
    [health]
  );
  const blockedSymbols = riskSettings ? normalizeSymbols(riskSettings.excluded_symbols) : [];
  const manualBlockCandidate = normalizeManualBlockSymbol(manualBlockSymbol);
  const astroPreviewSymbol = useMemo(
    () => (astroPreviewOpportunity ? normalizeSymbol(astroPreviewOpportunity.symbol) : null),
    [astroPreviewOpportunity]
  );

  const changeFilters = (nextFilters: OpportunityFilters) => {
    setFilters(nextFilters);
    savePersistedDashboardFilters(nextFilters);
  };

  useEffect(() => {
    try {
      window.localStorage.setItem(dashboardHealthExpandedStorageKey, String(healthExpanded));
    } catch {
      // Keep the details toggle usable when storage is unavailable.
    }
  }, [healthExpanded]);

  useEffect(() => {
    let cancelled = false;
    void getRiskSettings()
      .then((settings) => {
        if (cancelled) {
          return;
        }
        const normalizedSettings = {
          ...settings,
          excluded_symbols: normalizeSymbols(settings.excluded_symbols)
        };
        setRiskSettings(normalizedSettings);
        if (typeof settings.min_volume_24h_usdt === "number") {
          setFilters((current) => ({
            ...current,
            min_volume_24h_k: Math.round(settings.min_volume_24h_usdt / 1000)
          }));
        }
        setSettingsLoaded(true);
      })
      .catch(() => {
        if (!cancelled) {
          setSettingsLoaded(true);
        }
      });
    return () => {
      cancelled = true;
    };
  }, []);

  const toggleBlockedSymbol = async (symbol: string, block: boolean): Promise<boolean> => {
    if (!riskSettings) {
      return false;
    }
    const normalizedSymbol = normalizeSymbol(symbol);
    if (!normalizedSymbol) {
      return false;
    }
    const currentExcluded = normalizeSymbols(riskSettings.excluded_symbols);
    if (block && currentExcluded.includes(normalizedSymbol)) {
      message.info(`${normalizedSymbol} 已在全局黑名单`);
      return true;
    }
    const nextExcluded = block
      ? normalizeSymbols([...currentExcluded, normalizedSymbol])
      : currentExcluded.filter((item) => item !== normalizedSymbol);
    setSavingSymbol(normalizedSymbol);
    try {
      const saved = await updateRiskSettings({
        ...riskSettings,
        excluded_symbols: nextExcluded
      });
      const normalizedSaved = {
        ...saved,
        excluded_symbols: normalizeSymbols(saved.excluded_symbols)
      };
      setRiskSettings(normalizedSaved);
      message.success(block ? `Blocked ${normalizedSymbol}` : `Unblocked ${normalizedSymbol}`);
      await refresh({ force: true, showLoading: true });
      return true;
    } catch (exc) {
      message.error(exc instanceof Error ? exc.message : String(exc));
      return false;
    } finally {
      setSavingSymbol(null);
    }
  };

  const blockManualSymbol = async () => {
    const normalizedSymbol = normalizeManualBlockSymbol(manualBlockSymbol);
    if (!normalizedSymbol) {
      return;
    }
    if (await toggleBlockedSymbol(normalizedSymbol, true)) {
      setManualBlockSymbol("");
    }
  };

  useEffect(() => {
    if (!astroPreviewOpportunity) return;
    let active = true;
    void getArbMvpStatus().then(status => { if (active) setArbStatus(status); }).catch(() => {});
    return () => { active = false; };
  }, [astroPreviewOpportunity]);

  const closeAstroPreview = () => {
    if (astroSubmitLoading) return;
    astroPreviewRequestIdRef.current += 1;
    setAstroPreviewOpportunity(null);
    setAstroPreviewPlan(null);
    setFuturesPreviewSelection(null);
    setReadyPreviewTarget(null);
    setAstroPreviewError(null);
    setAstroPreviewLoading(false);
    setAstroSubmitLoading(false);
    setAstroSubmitResult(null);
    setAstroSubmitError(null);
    astroSizingForm.resetFields();
  };

  const openAstroPreview = async (opportunity: Opportunity) => {
    if (astroSubmitLoading) return;
    const requestId = ++astroPreviewRequestIdRef.current;
    setAstroPreviewOpportunity(opportunity);
    setCardTarget("astro");
    setArbStatus(null);
    astroSizingRef.current = {};
    arbSizingRef.current = {};
    setAstroPreviewPlan(null);
    setFuturesPreviewSelection(null);
    setReadyPreviewTarget(null);
    setAstroPreviewError(null);
    setAstroSubmitResult(null);
    setAstroSubmitError(null);
    setAstroPreviewLoading(true);
    try {
      const plan = await previewAstroPair(opportunity.id);
      if (requestId !== astroPreviewRequestIdRef.current) return;
      setAstroPreviewPlan(plan);
      if (plan.pair) {
        setReadyPreviewTarget("astro");
        astroSizingForm.setFieldsValue(sizingFromPlan(plan));
      } else {
        astroSizingForm.resetFields();
      }
    } catch (exc) {
      if (requestId !== astroPreviewRequestIdRef.current) return;
      setAstroPreviewError(exc instanceof Error ? exc.message : String(exc));
    } finally {
      if (requestId === astroPreviewRequestIdRef.current) setAstroPreviewLoading(false);
    }
  };

  const changeCardTarget = async (target: CardTarget, futuresCardType?: AstroFuturesCardType) => {
    if (astroSubmitLoading || (!futuresCardType && target === cardTarget) || !astroPreviewOpportunity) return;
    const currentSizing = futuresCardType ? astroSizingForm.getFieldsValue(true) : undefined;
    if (!astroPreviewLoading && readyPreviewTarget === cardTarget && astroPreviewPlan?.pair) {
      const sizing = astroSizingForm.getFieldsValue(["max_trade_usdt", "leverage", "min_notional", "max_notional"]);
      if (cardTarget === "astro") astroSizingRef.current = sizing;
      else arbSizingRef.current = sizing;
    }
    const requestId = ++astroPreviewRequestIdRef.current;
    setCardTarget(target);
    setFuturesPreviewSelection(futuresCardType ? {
      type: futuresCardType,
      canUseFf: (astroPreviewPlan ? astroPreviewPlan.can_use_ff : futuresPreviewSelection?.canUseFf) === true
    } : null);
    setAstroPreviewPlan(null);
    setReadyPreviewTarget(null);
    setAstroPreviewLoading(true);
    setAstroPreviewError(null);
    setAstroSubmitError(null);
    setAstroSubmitResult(null);
    try {
      const plan = await previewAstroPair(astroPreviewOpportunity.id, target, futuresCardType);
      if (requestId !== astroPreviewRequestIdRef.current) return;
      setAstroPreviewPlan(plan);
      if (plan.can_submit) setFuturesPreviewSelection(null);
      if (plan.pair) {
        setReadyPreviewTarget(target);
        if (target === "astro") {
          astroSizingForm.setFieldsValue(sizingFromPlan(plan));
          astroSizingForm.setFieldsValue(currentSizing ?? astroSizingRef.current);
        } else {
          astroSizingForm.setFieldsValue({
            max_trade_usdt: Number(plan.pair.maxPositionUsd ?? arbStatus?.default_max_position_usd ?? 100),
            leverage: Number((plan.pair.legA as {leverage?: number})?.leverage ?? 1),
            min_notional: Number(plan.pair.minOrderUsd), max_notional: Number(plan.pair.maxOrderUsd),
            open_enabled: false, card_variant: "both", save_as_default: false,
            ...arbSizingRef.current
          });
        }
      }
    } catch (exc) {
      if (requestId === astroPreviewRequestIdRef.current) setAstroPreviewError(exc instanceof Error ? exc.message : String(exc));
    } finally {
      if (requestId === astroPreviewRequestIdRef.current) setAstroPreviewLoading(false);
    }
  };

  const submitAstroCard = async () => {
    if (astroSubmitLoading || astroPreviewLoading || readyPreviewTarget !== cardTarget || (submission.required && !submission.confirmed)) return;
    const previewRequestId = astroPreviewRequestIdRef.current;
    if (!astroPreviewOpportunity || !astroPreviewPlan?.pair || !astroPreviewPlan.can_submit) {
      return;
    }
    setAstroSubmitLoading(true);
    setAstroSubmitError(null);
    try {
      const sizing = await astroSizingForm.validateFields();
      if (previewRequestId !== astroPreviewRequestIdRef.current) return;
      if (cardTarget === "arb_live") {
        const confirmed = await new Promise<boolean>((resolve) => {
          Modal.confirm({ title: `将在 arb-mvp live（主网）上架卡片 ${String(astroPreviewPlan?.pair?.name ?? "")}，不会下单`,
            okText: "确认上架", cancelText: "取消", onOk: () => resolve(true), onCancel: () => resolve(false) });
        });
        if (!confirmed) return;
      }
      const payload = {
        ...sizing, target: cardTarget, futures_card_type: previewFuturesType(astroPreviewPlan, cardTarget),
        ...(submission.confirmed ? { confirm_paused_ff_override: true } : {}),
        ...(cardTarget !== "astro" ? { open_enabled: false } : {})
      };

      const result = await createAstroCard(astroPreviewOpportunity.id, payload);
      setAstroSubmitResult(result);
      if (result.status === "created" || result.status === "updated") {
        message.success(result.message);
      } else if (result.status === "failed") {
        message.error(result.message);
      } else {
        message.warning(result.message);
      }
    } catch (exc) {
      const text = exc instanceof Error ? exc.message : String(exc);
      setAstroSubmitError(text);
      message.error(text);
    } finally {
      setAstroSubmitLoading(false);
    }
  };

  const openSpreadHistory = async (opportunity: Opportunity, hours = historyHours) => {
    setHistoryOpportunity(opportunity);
    setHistoryStats(null);
    setHistoryError(null);
    setHistoryLoading(true);
    try {
      const stats = await getOpportunityHistoryStats({
        symbol: opportunity.symbol,
        opportunity_id: opportunity.id,
        type: opportunity.type,
        hours,
        point_limit: 360
      });
      setHistoryStats(stats);
    } catch (exc) {
      setHistoryError(exc instanceof Error ? exc.message : String(exc));
    } finally {
      setHistoryLoading(false);
    }
  };

  const closeSpreadHistory = () => {
    setHistoryOpportunity(null);
    setHistoryStats(null);
    setHistoryError(null);
    setHistoryLoading(false);
  };

  const changeSpreadHistoryRange = (value: string | number) => {
    const nextHours = Number(value);
    setHistoryHours(nextHours);
    if (historyOpportunity) {
      void openSpreadHistory(historyOpportunity, nextHours);
    }
  };

  const astroSubmitDisabled =
    readyPreviewTarget !== cardTarget ||
    astroPreviewLoading ||
    astroSubmitLoading ||
    !astroPreviewPlan?.pair ||
    !astroPreviewPlan.can_submit ||
    (cardTarget === "astro" && !supportsAstroCardVariant(astroPreviewPlan.route_variants, selectedCardVariant));

  return (
    <div className="page">
      <div className="dashboard-filter-row">
        <TopFilters
          filters={filters}
          loading={loading}
          autoRefresh={autoRefresh}
          refreshIntervalMs={refreshIntervalMs}
          onChange={changeFilters}
          onRefresh={() => void refresh({ force: true, showLoading: true })}
          onAutoRefreshChange={setAutoRefresh}
          onRefreshIntervalChange={setRefreshIntervalMs}
        />
        <Popover
          title="全局屏蔽"
          trigger="click"
          placement="bottomRight"
          content={
            <div className="dashboard-blocked-content">
              <Space.Compact className="blocked-strip-input">
                <Input
                  aria-label="输入要屏蔽的标的"
                  placeholder="PURRUSDT"
                  value={manualBlockSymbol}
                  disabled={!riskSettings || savingSymbol !== null}
                  onChange={(event) => setManualBlockSymbol(event.target.value)}
                  onPressEnter={() => void blockManualSymbol()}
                />
                <Tooltip title="屏蔽标的">
                  <Button
                    aria-label="屏蔽输入标的"
                    icon={<StopOutlined />}
                    loading={savingSymbol === manualBlockCandidate && Boolean(manualBlockCandidate)}
                    disabled={!riskSettings || savingSymbol !== null || !manualBlockCandidate}
                    onClick={() => void blockManualSymbol()}
                  />
                </Tooltip>
              </Space.Compact>
              {blockedSymbols.length > 0 ? (
                <Space size={8} wrap className="blocked-strip-list">
                  {blockedSymbols.map((symbol) => (
                    <Button
                      key={symbol}
                      size="small"
                      type="text"
                      icon={<EyeOutlined />}
                      aria-label={`\u53d6\u6d88\u5c4f\u853d ${symbol}`}
                      loading={savingSymbol === symbol}
                      disabled={savingSymbol !== null && savingSymbol !== symbol}
                      onClick={() => void toggleBlockedSymbol(symbol, false)}
                    >
                      取消屏蔽 {symbol}
                    </Button>
                  ))}
                </Space>
              ) : null}
            </div>
          }
        >
          <Button className="dashboard-blocked-toggle">屏蔽 {blockedSymbols.length}</Button>
        </Popover>
      </div>
      {error ? <Alert className="page-alert" type="error" message={error} showIcon /> : null}
      <div className="metric-row dashboard-status-row">
        <span className="dashboard-status-metric">
          <Typography.Text type="secondary">机会数</Typography.Text>{" "}
          <Typography.Text strong>{opportunities.length}</Typography.Text>
        </span>
        <span className="dashboard-status-metric">
          <Typography.Text type="secondary">市场数</Typography.Text>{" "}
          <Typography.Text strong>{health?.markets ?? 0}</Typography.Text>
        </span>
        <span className="dashboard-status-metric">
          <Typography.Text type="secondary">列表最大开仓价差</Typography.Text>{" "}
          <Typography.Text strong>
            {truncatedFixed(opportunities.length ? Math.max(...opportunities.map((item) => item.open_spread_pct)) : 0, 3)}%
          </Typography.Text>
        </span>
        {(excludedStale ?? 0) > 0 ? (
          <Typography.Text type="secondary">已剔除过期 {excludedStale}</Typography.Text>
        ) : null}
        <Button
          type="text"
          className="dashboard-health-toggle"
          aria-expanded={healthExpanded}
          aria-controls="dashboard-health-details"
          onClick={() => setHealthExpanded((current) => !current)}
        >
          <Tag color={health ? (Object.keys(errors).length > 0 ? "gold" : "green") : undefined}>
            {health ? (Object.keys(errors).length > 0 ? `链路异常 ${Object.keys(errors).length}` : "链路正常") : "链路状态加载中"}
          </Tag>
        </Button>
      </div>
      {healthExpanded ? (
        <div id="dashboard-health-details" className="dashboard-health-details">
          {Object.keys(errors).length > 0 ? (
            <Alert
              className="page-alert"
              type="warning"
              message="交易所外部 API 链路异常"
              description={
                <div className="exchange-error-list">
                  {Object.entries(errors).map(([key, value]) => (
                    <div key={key} className="exchange-error-item">
                      <Typography.Text strong>{key}</Typography.Text>
                      <Typography.Text>{`: ${value}`}</Typography.Text>
                    </div>
                  ))}
                </div>
              }
              showIcon
            />
          ) : null}
          {exchangeStates.length > 0 ? (
            <div className="metric-row">
              <Space direction="vertical" size={10} style={{ width: "100%" }}>
                <Typography.Title level={5} style={{ margin: 0 }}>
                  交易所状态
                </Typography.Title>
                <Table
                  size="small"
                  pagination={false}
                  rowKey="exchange"
                  columns={exchangeStateColumns}
                  dataSource={exchangeStates}
                  scroll={{ x: 960 }}
                />
              </Space>
            </div>
          ) : null}
        </div>
      ) : null}
      <div className="dashboard-opportunity-heading">
        <Typography.Title level={5}>机会列表</Typography.Title>
        <Tooltip title={
          <>
            {filters.exchange ? `与 ${filters.exchange} 买入或卖出侧相关的价差。` : "全部交易所价差。"}
            在符合当前筛选的采集数据中先排序，再取前 {filters.limit ?? "全部"} 条。
            成交额为双方 24h USDT；净资金费率按小时归一化，正值表示买多卖空净收入，预测不保证实现；缺失值排末尾。
          </>
        }>
          <InfoCircleOutlined tabIndex={0} aria-label="机会列表说明" />
        </Tooltip>
      </div>
      <OpportunityTable
        opportunities={opportunities}
        loading={loading}
        sortBy={filters.sort_by}
        sortOrder={filters.sort_order}
        onSortChange={(sort_by, sort_order) => setFilters((current) => ({ ...current, sort_by, sort_order }))}
        blockedSymbols={blockedSymbols}
        actionLoadingSymbol={savingSymbol}
        previewLoadingSymbol={astroPreviewSymbol}
        onToggleSymbol={(symbol, block) => void toggleBlockedSymbol(symbol, block)}
        onPreviewAstro={(opportunity) => void openAstroPreview(opportunity)}
        onOpenHistory={(opportunity) => void openSpreadHistory(opportunity)}
      />
      <Modal
        open={historyOpportunity !== null}
        title="价差历史统计"
        width={1080}
        onCancel={closeSpreadHistory}
        footer={[
          <Button key="close" onClick={closeSpreadHistory}>
            关闭
          </Button>
        ]}
        destroyOnHidden
      >
        {historyOpportunity ? (
          <Space direction="vertical" size={12} className="spread-history-panel">
            <div className="spread-history-head">
              <Space direction="vertical" size={2}>
                <Space size={8} wrap>
                  <Typography.Title level={4}>{historyOpportunity.symbol}</Typography.Title>
                  <Tag>{historyOpportunity.type}</Tag>
                  <Tag color="blue">
                    {historyOpportunity.buy_exchange}/{historyOpportunity.sell_exchange}
                  </Tag>
                </Space>
                <Typography.Text type="secondary">
                  {historyOpportunity.id}
                </Typography.Text>
              </Space>
              <Segmented
                value={historyHours}
                options={spreadHistoryRanges}
                onChange={changeSpreadHistoryRange}
              />
            </div>
            {historyLoading ? <Alert type="info" showIcon message="加载价差历史..." /> : null}
            {historyError ? <Alert type="error" showIcon message={historyError} /> : null}
            {historyStats ? (
              <>
                <div className="spread-history-stats">
                  <StatTile label="样本数" value={historyStats.count} />
                  <StatTile
                    label="当前开仓差"
                    value={formatPct(historyStats.open_spread_pct.current)}
                    extra={`z ${formatSigned(historyStats.open_spread_pct.z_score)}`}
                  />
                  <StatTile
                    label="p95上边界"
                    value={formatPct(historyStats.open_spread_pct.p95)}
                    extra={`p05 ${formatPct(historyStats.open_spread_pct.p05)}`}
                  />
                  <StatTile
                    label="下周期资金差"
                    value={formatPct(historyStats.net_funding_next_pct.current)}
                    extra={`均值 ${formatPct(historyStats.net_funding_next_pct.mean)}`}
                  />
                  <StatTile
                    label="历史区间"
                    value={historyStats.first_seen_at ? dayjs.utc(historyStats.first_seen_at).format("MM-DD HH:mm") : "-"}
                    extra={historyStats.last_seen_at ? dayjs.utc(historyStats.last_seen_at).format("MM-DD HH:mm") : "-"}
                  />
                </div>
                <SpreadHistoryChart stats={historyStats} />
                <SpreadStatsDescriptions stats={historyStats} />
              </>
            ) : null}
          </Space>
        ) : null}
      </Modal>
      <Modal
        open={astroPreviewOpportunity !== null}
        title="Astro 建卡预览"
        width={1040}
        onCancel={closeAstroPreview}
        footer={[
          <Button key="close" onClick={closeAstroPreview}>
            关闭
          </Button>,
          <Button
            key="submit"
            type="primary"
            disabled={astroSubmitDisabled || (submission.required && !submission.confirmed)}
            loading={astroSubmitLoading}
            onClick={() => void submitAstroCard()}
          >
            {submission.required ? "确认创建" : "创建卡片"}
          </Button>
        ]}
        destroyOnHidden
      >
        {astroPreviewOpportunity ? (
          <Space direction="vertical" size={12} className="astro-preview-panel">
            <div>
              <Typography.Text>建卡目标</Typography.Text>{" "}
              <Radio.Group value={cardTarget} disabled={astroSubmitLoading} onChange={(event) => void changeCardTarget(event.target.value)}>
                <Radio value="astro">Astro</Radio>
                <Radio value="arb_paper" disabled={!arbStatus?.paper?.configured}>arb-mvp 模拟盘</Radio>
                <Radio value="arb_live" disabled={!arbStatus?.live?.configured}>arb-mvp live</Radio>
              </Radio.Group>
            </div>
            {cardTarget !== "astro" ? <Alert type="info" showIcon message="arb-mvp 卡片建好后是 STOPPED、禁止开仓，需要在 arb-mvp 界面手动开始交易" /> : null}

            <FuturesCardSelector plan={astroPreviewPlan} target={cardTarget} pendingSelection={futuresPreviewSelection}
              disabled={astroPreviewLoading || astroSubmitLoading}
              onChange={type => void changeCardTarget("astro", type)} />
            {astroPreviewLoading ? <Alert type="info" showIcon message="正在生成预览" /> : null}
            {astroPreviewError ? <Alert type="error" showIcon message={astroPreviewError} /> : null}
            {astroSubmitError ? <Alert type="error" showIcon message={astroSubmitError} /> : null}
            {astroSubmitResult ? (
              <Alert
                type={
                  astroSubmitResult.status === "created" || astroSubmitResult.status === "updated"
                    ? "success"
                    : astroSubmitResult.status === "failed"
                      ? "error"
                      : "warning"
                }
                showIcon
                message={astroSubmitResult.message}
              />
            ) : null}
            <PausedCardConfirmation submission={submission} disabled={astroSubmitLoading} />
            {astroSubmitResult?.warnings?.length ? (
              <Alert
                type="warning"
                showIcon
                message={astroSubmitResult.warnings.join(" | ")}
              />
            ) : null}
            {astroPreviewPlan && astroPreviewPlan.warnings.length > 0 ? (
              <Alert
                type="warning"
                showIcon
                message={astroPreviewPlan.warnings.join(" | ")}
              />
            ) : null}
            {astroPreviewPlan && astroPreviewPlan.blockers.length > 0 ? (
              <Alert
                type="error"
                showIcon
                message="当前不能创建"
                description={astroPreviewPlan.blockers.join(" | ")}
              />
            ) : null}
            <Descriptions bordered size="small" column={2}>
              <Descriptions.Item label="标的">{astroPreviewOpportunity.symbol}</Descriptions.Item>
              <Descriptions.Item label="机会 ID">{astroPreviewOpportunity.id}</Descriptions.Item>
              {cardTarget === "astro" && astroPreviewPlan?.pair && <Descriptions.Item label="卡片名称与类型" span={2}>
                {pairString(astroPreviewPlan.pair, "name")} · {pairString(astroPreviewPlan.pair, "type")}
              </Descriptions.Item>}
              {cardTarget === "astro" && astroPreviewPlan?.pair?.type === "FR" && <Descriptions.Item label="回归参考值" span={2}>
                {pairString(astroPreviewPlan.pair, "regressionValue")}（FR 满足 开仓比率 &lt; 平仓比率）
              </Descriptions.Item>}
              {cardTarget === "astro" && astroPreviewPlan?.pair && <Descriptions.Item label="Astro 开仓阈值">{formatAstroThreshold(astroPreviewPlan.pair, "openPosition")}</Descriptions.Item>}
              {cardTarget === "astro" && astroPreviewPlan?.pair && <Descriptions.Item label="Astro 平仓阈值">{formatAstroThreshold(astroPreviewPlan.pair, "closePosition")}</Descriptions.Item>}
              <Descriptions.Item label="模式">
                <Tag color="blue">{astroPreviewPlan?.mode ?? "dry_run"}</Tag>
              </Descriptions.Item>
              <Descriptions.Item label="允许提交">
                <Tag color={astroPreviewPlan?.can_submit ? "green" : "red"}>
                  {astroPreviewPlan?.can_submit ? "yes" : "no"}
                </Tag>
              </Descriptions.Item>
            </Descriptions>
            {astroPreviewPlan ? (
              <>
                <div className="astro-preview-section">
                  {astroPreviewPlan.pair ? (
                    <Form form={astroSizingForm} layout="vertical" disabled={astroSubmitLoading} className="astro-sizing-form"
                      onValuesChange={changed => { if (changed.card_variant && submission.required) submission.setResult(null); }}>
                      <div className="form-grid">
                        <Form.Item label={cardTarget === "astro" ? "单笔金额 USDT" : "最大持仓 (USD)"} name="max_trade_usdt" rules={[{ required: true }]}>
                          <InputNumber min={0.01} step={1} className="wide-input" />
                        </Form.Item>
                        <Form.Item label="杠杆" name="leverage" rules={[{ required: true }]}>
                          <InputNumber min={1} step={1} className="wide-input" />
                        </Form.Item>
                        <Form.Item label="最小名义金额 USDT" name="min_notional" rules={[{ required: true }]}>
                          <InputNumber min={0} step={1} className="wide-input" />
                        </Form.Item>
                        <Form.Item label="最大名义金额 USDT" name="max_notional" rules={[{ required: true }]}>
                          <InputNumber min={0.01} step={1} className="wide-input" />
                        </Form.Item>
                        {cardTarget === "astro" ? (<Form.Item label="创建后允许开仓" name="open_enabled" valuePropName="checked">
                          <Switch checkedChildren="开启" unCheckedChildren="关闭" />
                        </Form.Item>) : null}
                      </div>
                      {cardTarget === "astro" ? (<Form.Item label="建卡路线" name="card_variant" rules={[{ required: true }]}>
                        <AstroCardVariantSelector routes={astroPreviewPlan.route_variants} />
                      </Form.Item>) : null}
                      <Form.Item name="save_as_default" valuePropName="checked">
                        <Checkbox>保存为全局建卡默认值</Checkbox>
                      </Form.Item>
                    </Form>
                  ) : null}
                </div>
                <Collapse
                  items={[{
                    key: "technical-details",
                    label: "技术细节",
                    children: (
                      <Space direction="vertical" size={12} className="astro-preview-panel">
                        <div className="astro-preview-section">
                          <Typography.Title level={5}>生成的卡片默认值</Typography.Title>
                          <Descriptions bordered size="small" column={2}>
                            <Descriptions.Item label="Generated openPosition">
                              <Typography.Text code>{pairString(astroPreviewPlan.pair, cardTarget === "astro" ? "openPosition" : "openSpread")}</Typography.Text>
                            </Descriptions.Item>
                            <Descriptions.Item label="Generated closePosition">
                              <Typography.Text code>{pairString(astroPreviewPlan.pair, cardTarget === "astro" ? "closePosition" : "closeSpread")}</Typography.Text>
                            </Descriptions.Item>
                            {cardTarget === "astro" ? (<Descriptions.Item label="将创建路线" span={2}>
                              {selectedAstroRoutes(astroPreviewPlan.route_variants, selectedCardVariant)}
                            </Descriptions.Item>) : null}
                          </Descriptions>
                        </div>
                        <div className="astro-preview-section">
                          <Typography.Title level={5}>字段假设</Typography.Title>
                          <Table
                            size="small"
                            pagination={false}
                            rowKey="field"
                            columns={astroAssumptionColumns}
                            dataSource={astroPreviewPlan.assumptions}
                            scroll={{ x: 760 }}
                          />
                        </div>
                        <div className="astro-preview-section">
                          <Typography.Title level={5}>Pair payload</Typography.Title>
                          <pre className="astro-preview-json">{jsonBlock(astroPreviewPlan.pair)}</pre>
                        </div>
                        <div className="astro-preview-section">
                          <Typography.Title level={5}>SDK payload</Typography.Title>
                          <pre className="astro-preview-json">{jsonBlock(astroPreviewPlan.sdk_payload)}</pre>
                        </div>
                      </Space>
                    )
                  }]}
                />
              </>
            ) : null}
          </Space>
        ) : null}
      </Modal>
    </div>
  );
}
