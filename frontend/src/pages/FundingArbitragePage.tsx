import { AreaChartOutlined, PlusOutlined, RadarChartOutlined, ReloadOutlined, SaveOutlined } from "@ant-design/icons";
import {
  Alert,
  Button,
  Collapse,
  Form,
  InputNumber,
  Modal,
  Segmented,
  Select,
  Space,
  Statistic,
  Switch,
  Table,
  Tag,
  Tooltip,
  Typography,
  message
} from "antd";
import type { ColumnsType } from "antd/es/table";
import { useCallback, useEffect, useState } from "react";
import dayjs from "dayjs";
import utc from "dayjs/plugin/utc";

import { navigateToTriage } from "../api/triage";
import {
  getAstroCardSettings,
  getAstroPreaddExchanges,
  getAstroPreaddPreview,
  getAstroPreaddSettings,
  getOpportunityHistoryStats,
  getFundingArbitragePreview,
  getFundingArbitrageSettings,
  updateAstroPreaddSettings,
  updateFundingArbitrageSettings,
  runAstroPreadd
} from "../api/client";
import type {
  AdlRiskLevel,
  AstroCardVariant,
  AstroFuturesCardType,
  AstroPreaddCandidate,
  AstroPreaddLegSnapshot,
  AstroPreaddPreview,
  AstroPreaddRunResult,
  AstroPreaddSettings,
  FundingArbitrageCandidate,
  FundingArbitrageDecision,
  FundingArbitragePreview,
  FundingArbitrageSettings,
  FundingOpportunityType,
  FundingSource,
  OpportunityHistoryPoint,
  OpportunityHistoryStats
} from "../api/types";
import { AstroCardVariantSelector } from "../components/AstroCardVariantSelector";
import { marketTypeText } from "../constants/marketLabels";

dayjs.extend(utc);

const defaultFundingSettings: FundingArbitrageSettings = {
  enabled: false,
  max_candidates: 50,
  min_entry_edge_pct: 0.03,
  min_hold_edge_pct: 0,
  min_exit_edge_pct: 0,
  min_funding_edge_pct: 0.02,
  min_volume_24h_usdt: 1_000_000,
  max_mark_index_deviation_pct: 1,
  max_basis_width_pct: 3,
  slippage_buffer_pct: 0.05,
  basis_risk_weight: 1,
  confidence_penalty_pct: 0.02,
  min_minutes_to_settlement: 5,
  max_minutes_to_settlement: 90,
  adl_block_score: 80,
  leverage: 1,
  notional_per_symbol_usdt: 100,
  prefer_hyperliquid: true,
  strong_funding_pct: 0.6,
  near_settlement_minutes: 45,
  small_basis_threshold_pct: 0.25,
  interval_mismatch_min_hours: 1,
  formula_divergence_min_funding_pct: 0.25,
  conflicted_basis_min_check_pct: 0.3,
  min_conflicted_reward_risk_ratio: 1
};

const defaultPreaddSettings: AstroPreaddSettings = {
  enabled: false,
  exchanges: ["bitget", "binance"],
  funding_threshold_pct: 0.6,
  premium_threshold_pct: 1,
  open_spread_threshold_pct: 0.9,
  min_volume_24h_usdt: 0,
  scan_interval_seconds: 60,
  max_routes_per_run: 5,
  stale_after_seconds: 30
};

const preaddExchangeLabels: Record<string, string> = {
  bitget: "Bitget", binance: "Binance", bybit: "Bybit", gate: "Gate",
  okx: "OKX", hyperliquid: "HL", lighter: "Lighter"
};

type FundingSettingsForm = Omit<FundingArbitrageSettings, "min_volume_24h_usdt"> & {
  min_volume_24h_k: number;
};

const decisionColor: Record<FundingArbitrageDecision, string> = {
  ENTER: "green",
  HOLD: "blue",
  EXIT_SOON: "orange",
  EXIT_NOW: "red",
  BLOCKED: "default"
};

const decisionText: Record<FundingArbitrageDecision, string> = {
  ENTER: "\u8fdb\u5165",
  HOLD: "\u6301\u6709",
  EXIT_SOON: "\u89c2\u5bdf\u9000\u51fa",
  EXIT_NOW: "\u7acb\u5373\u9000\u51fa",
  BLOCKED: "\u963b\u65ad"
};

const adlColor: Record<AdlRiskLevel, string> = {
  LOW: "green",
  MEDIUM: "gold",
  HIGH: "orange",
  BLOCKED: "red"
};

const fundingSourceText: Record<FundingSource, string> = {
  predicted: "\u9884\u6d4b",
  fallback_current: "\u5f53\u524d\u56de\u9000",
  missing: "\u7f3a\u5931"
};

const opportunityTypeText: Record<FundingOpportunityType, string> = {
  BASIS_AND_FUNDING_ALIGNED: "Aligned",
  STRONG_FUNDING_NEAR_SETTLEMENT: "Near",
  INTERVAL_MISMATCH: "Cycle",
  FORMULA_DIVERGENCE: "Formula",
  BASIS_CARRY_CONFLICTED: "Conflict",
  BASIS_MEAN_REVERSION: "Basis",
  PURE_FUNDING_SPREAD: "Carry"
};

function pct(value: number | null | undefined, digits = 3): string {
  return typeof value === "number" && Number.isFinite(value) ? `${value.toFixed(digits)}%` : "-";
}

function signedPct(value: number | null | undefined, digits = 3): string {
  if (typeof value !== "number" || !Number.isFinite(value)) {
    return "-";
  }
  return `${value >= 0 ? "+" : ""}${value.toFixed(digits)}%`;
}

function settlementTime(value: string | null | undefined): string {
  return value ? `${dayjs.utc(value).utcOffset(8).format("MM-DD HH:mm")} UTC+8` : "-";
}

function compactNumber(value: number): string {
  return Number.isInteger(value) ? value.toFixed(0) : value.toFixed(2).replace(/0+$/, "").replace(/\.$/, "");
}

function intervalHours(value: number | null | undefined): string {
  return typeof value === "number" && Number.isFinite(value) ? `${compactNumber(value)}h` : "-";
}

function fundingIntervalSummary(row: FundingArbitrageCandidate): string {
  return `${intervalHours(row.long_funding_interval_hours)} / ${intervalHours(row.short_funding_interval_hours)} -> ${intervalHours(row.funding_comparison_interval_hours)}`;
}

function compactMoney(value: number | null | undefined): string {
  if (typeof value !== "number" || !Number.isFinite(value)) {
    return "-";
  }
  if (value >= 1_000_000) {
    return `${(value / 1_000_000).toFixed(2)}M`;
  }
  if (value >= 1_000) {
    return `${(value / 1_000).toFixed(1)}K`;
  }
  return value.toFixed(0);
}

type PreaddRouteLeg = AstroPreaddLegSnapshot & { raw_symbol?: string | null; price_multiplier?: number };

function preaddBase(symbol: string) {
  return symbol.trim().toUpperCase()
    .replace(/^[^:]*:/, "")
    .replace(/(?:[-_/](?:SWAP|PERP)|_UMCBL)$/, "")
    .replace(/[-_/]/g, "")
    .replace(/^(.+?)(?:USDT|USDC|USD)$/, "$1");
}

function preaddRequiresFr(symbol: string, buy: PreaddRouteLeg, sell: PreaddRouteLeg) {
  const buyBase = preaddBase(buy.raw_symbol ?? "") || preaddBase(symbol);
  const sellBase = preaddBase(sell.raw_symbol ?? "") || preaddBase(symbol);
  const buyMultiplier = buy.price_multiplier ?? 1;
  const sellMultiplier = sell.price_multiplier ?? 1;
  return buyBase !== sellBase || buyMultiplier !== sellMultiplier || !Number.isFinite(buyMultiplier) || buyMultiplier <= 0;
}

function preaddLegCell(snapshot: AstroPreaddLegSnapshot, side: "buy" | "sell") {
  return (
    <Space direction="vertical" size={0}>
      <Space size={4}>
        <Tag color={side === "buy" ? "green" : "red"}>{side === "buy" ? "多" : "空"}</Tag>
        <Typography.Text strong>{preaddExchangeLabels[snapshot.exchange] ?? snapshot.exchange}</Typography.Text>
      </Space>
      <Typography.Text>{`溢价 ${signedPct(snapshot.premium_index_pct)}`}</Typography.Text>
      <Typography.Text>{`资金费 ${signedPct(snapshot.funding_rate_pct, 4)} / ${intervalHours(snapshot.funding_interval_hours)}`}</Typography.Text>
      <Typography.Text type="secondary">{`24h ${compactMoney(snapshot.volume_24h_usdt)} USDT`}</Typography.Text>
    </Space>
  );
}

function leg(
  exchange: string,
  marketType: string,
  rawSymbol?: string | null,
  canonicalSymbol?: string | null
): string {
  return `${exchange} ${marketTypeText(exchange, marketType, rawSymbol, canonicalSymbol)}`;
}

function riskReasonText(values: string[]): string {
  return values.length > 0 ? values.join("; ") : "-";
}

function fundingPair(left: number | null | undefined, right: number | null | undefined): string {
  return `${pct(left)} / ${pct(right)}`;
}

function historyPointKey(value: string): string {
  return dayjs.utc(value).format("MM-DD HH:mm");
}

function normalizeSettings(value?: Partial<FundingArbitrageSettings>): FundingArbitrageSettings {
  return {
    ...defaultFundingSettings,
    ...(value ?? {})
  };
}

function settingsToForm(settings: FundingArbitrageSettings): FundingSettingsForm {
  return {
    ...settings,
    min_volume_24h_k: Math.round(settings.min_volume_24h_usdt / 1000)
  };
}

function settingsFromForm(values: Partial<FundingSettingsForm>): FundingArbitrageSettings {
  const merged = {
    ...settingsToForm(defaultFundingSettings),
    ...values
  };
  const { min_volume_24h_k: minVolumeK, ...settings } = merged;
  return {
    ...defaultFundingSettings,
    ...settings,
    min_volume_24h_usdt: (minVolumeK ?? 0) * 1000
  };
}

function buildColumns(
  onOpenHistory: (candidate: FundingArbitrageCandidate) => void
): ColumnsType<FundingArbitrageCandidate> {
  return [
    {
      title: "决策",
      dataIndex: "decision",
      width: "7%",
      render: (value: FundingArbitrageDecision) => <Tag color={decisionColor[value]}>{decisionText[value]}</Tag>
    },
    {
      title: "标的",
      dataIndex: "symbol",
      width: "14%",
      render: (value: string, row) => (
        <Space size={4} wrap className="funding-symbol-cell">
          <Typography.Text strong>{value}</Typography.Text>
          <Tag>{row.type}</Tag>
          <Tag color="purple">{opportunityTypeText[row.primary_opportunity_type]}</Tag>
          {row.signal_tags?.includes("OFFHOURS_HALF_PREMIUM") && <Tag color="blue">休市 Premium ×0.5</Tag>}
          {row.uses_gate ? <Tag color="geekblue">Gate</Tag> : null}
          {row.uses_hyperliquid ? <Tag color="cyan">Hyper</Tag> : null}
        </Space>
      )
    },
    {
      title: "方向",
      width: "17%",
      render: (_, row) => (
        <div className="funding-route-cell">
          <span>
            <Tag color="green">多</Tag>
            {leg(row.long_exchange, row.long_market_type, row.long_raw_symbol, row.symbol)}
          </span>
          <span>
            <Tag color="red">空</Tag>
            {leg(row.short_exchange, row.short_market_type, row.short_raw_symbol, row.symbol)}
          </span>
        </div>
      )
    },
    {
      title: "价差",
      width: "12%",
      align: "right",
      render: (_, row) => (
        <div className="funding-stack-cell">
          <Typography.Text strong>{`开 ${pct(row.entry_basis_pct)}`}</Typography.Text>
          <Typography.Text type="secondary">{`平 ${pct(row.exit_basis_pct)} / 宽 ${pct(row.basis_width_pct)}`}</Typography.Text>
        </div>
      )
    },
    {
      title: "资金费率/周期",
      width: "21%",
      align: "right",
      render: (_, row) => (
        <div className="funding-stack-cell">
          <Typography.Text type="secondary">{`周期 ${fundingIntervalSummary(row)}`}</Typography.Text>
          <Typography.Text>{`当前 ${fundingPair(row.long_current_funding_pct, row.short_current_funding_pct)}`}</Typography.Text>
          <Typography.Text>{`下期 ${fundingPair(row.long_next_funding_pct, row.short_next_funding_pct)}`}</Typography.Text>
          <Typography.Text type={(row.next_funding_edge_pct ?? 0) >= 0 ? "success" : "danger"}>
            {`同周期差 ${signedPct(row.next_funding_edge_pct)}`}
          </Typography.Text>
        </div>
      )
    },
    {
      title: "综合预期",
      dataIndex: "expected_cycle_pnl_pct",
      width: "9%",
      align: "right",
      defaultSortOrder: "descend",
      sorter: (a, b) => a.expected_cycle_pnl_pct - b.expected_cycle_pnl_pct,
      render: (value: number) => (
        <Typography.Text strong type={value >= 0 ? "success" : "danger"}>
          {pct(value)}
        </Typography.Text>
      )
    },
    {
      title: "结算",
      width: "10%",
      align: "right",
      render: (_, row) => (
        <div className="funding-stack-cell">
          <Typography.Text>{settlementTime(row.next_settlement_time)}</Typography.Text>
          <Typography.Text type="secondary">
            {typeof row.minutes_to_settlement === "number" ? `${row.minutes_to_settlement.toFixed(0)} 分钟` : "-"}
          </Typography.Text>
        </div>
      )
    },
    {
      title: "ADL",
      width: "6%",
      render: (_, row) => (
        <div className="funding-stack-cell">
          <Tag color={adlColor[row.adl_risk_level]}>{row.adl_risk_level}</Tag>
          <Typography.Text type="secondary">{row.adl_risk_score.toFixed(1)}</Typography.Text>
        </div>
      )
    },
    {
      title: "操作",
      width: "7%",
      render: (_, row) => (
        <Space size={2}>
          <Tooltip title="一屏研判与暂停态建卡">
            <Button
              type="text"
              size="small"
              icon={<RadarChartOutlined />}
              aria-label={`一屏研判 ${row.symbol}`}
              onClick={() =>
                navigateToTriage({
                  symbol: row.symbol,
                  pair_type: row.type,
                  buy_exchange: row.long_exchange,
                  buy_market_type: row.long_market_type,
                  sell_exchange: row.short_exchange,
                  sell_market_type: row.short_market_type,
                  buy_raw_symbol: row.long_raw_symbol,
                  sell_raw_symbol: row.short_raw_symbol,
                  strategy_type: "FUNDING_CARRY"
                })
              }
            />
          </Tooltip>
          <Tooltip title="资金历史统计">
            <Button
              type="text"
              size="small"
              icon={<AreaChartOutlined />}
              aria-label={`资金历史 ${row.symbol}`}
              onClick={() => onOpenHistory(row)}
            />
          </Tooltip>
        </Space>
      )
    }
  ];
}

function expandedFundingRow(row: FundingArbitrageCandidate) {
  return (
    <div className="funding-expanded-row">
      <div>
        <Typography.Text type="secondary">资金来源</Typography.Text>
        <Typography.Text>{fundingSourceText[row.funding_source]}</Typography.Text>
      </div>
      <div>
        <Typography.Text type="secondary">资金周期</Typography.Text>
        <Typography.Text>{fundingIntervalSummary(row)}</Typography.Text>
      </div>
      <div>
        <Typography.Text type="secondary">流动性</Typography.Text>
        <Typography.Text>{`24h ${compactMoney(row.volume_24h_usdt)} / 深度 ${compactMoney(row.depth_usdt)}`}</Typography.Text>
      </div>
      <div>
        <Typography.Text type="secondary">风险成本</Typography.Text>
        <Typography.Text>{`基差 ${pct(row.basis_risk_penalty_pct)} / 开仓 ${pct(row.estimated_open_cost_pct)} / 平仓 ${pct(row.estimated_close_cost_pct)}`}</Typography.Text>
      </div>
      <div className="funding-expanded-reasons">
        <Typography.Text type="secondary">原因</Typography.Text>
        <Typography.Text>{riskReasonText(row.decision_reasons)}</Typography.Text>
      </div>
    </div>
  );
}

const historyColumns: ColumnsType<OpportunityHistoryPoint> = [
  {
    title: "时间",
    dataIndex: "observed_at",
    width: 118,
    render: (value: string) => historyPointKey(value)
  },
  { title: "开仓价差", dataIndex: "open_spread_pct", align: "right", render: (value: number) => pct(value) },
  { title: "平仓价差", dataIndex: "close_spread_pct", align: "right", render: (value: number) => pct(value) },
  {
    title: "当前资金费率",
    width: 150,
    align: "right",
    render: (_, row) => fundingPair(row.funding_rate_buy_pct, row.funding_rate_sell_pct)
  },
  { title: "当前资金差", dataIndex: "net_funding_pct", align: "right", render: (value: number | null) => signedPct(value) },
  {
    title: "下期资金费率",
    width: 150,
    align: "right",
    render: (_, row) => fundingPair(row.funding_next_rate_buy_pct, row.funding_next_rate_sell_pct)
  },
  { title: "下期资金差", dataIndex: "net_funding_next_pct", align: "right", render: (value: number | null) => signedPct(value) },
  {
    title: "结算时间",
    width: 220,
    render: (_, row) => `${settlementTime(row.funding_next_time_buy)} / ${settlementTime(row.funding_next_time_sell)}`
  }
];

export function FundingArbitragePage() {
  const [form] = Form.useForm<FundingSettingsForm>();
  const [preaddForm] = Form.useForm<AstroPreaddSettings>();
  const [settings, setSettings] = useState<FundingArbitrageSettings>(defaultFundingSettings);
  const [preview, setPreview] = useState<FundingArbitragePreview | null>(null);
  const [historyCandidate, setHistoryCandidate] = useState<FundingArbitrageCandidate | null>(null);
  const [historyStats, setHistoryStats] = useState<OpportunityHistoryStats | null>(null);
  const [historyHours, setHistoryHours] = useState(168);
  const [historyLoading, setHistoryLoading] = useState(false);
  const [historyError, setHistoryError] = useState("");
  const [loading, setLoading] = useState(true);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState("");
  const [preaddSettings, setPreaddSettings] = useState(defaultPreaddSettings);
  const [preaddCardVariant, setPreaddCardVariant] = useState<AstroCardVariant>("both");
  const [futuresCardType, setFuturesCardType] = useState<AstroFuturesCardType>("FR");
  const [preaddExchanges, setPreaddExchanges] = useState<string[]>([]);
  const [preaddPreview, setPreaddPreview] = useState<AstroPreaddPreview | null>(null);
  const [preaddResult, setPreaddResult] = useState<AstroPreaddRunResult | null>(null);
  const [preaddError, setPreaddError] = useState("");
  const [preaddLoading, setPreaddLoading] = useState(false);
  const [preaddSaving, setPreaddSaving] = useState(false);
  const [preaddRunning, setPreaddRunning] = useState(false);

  const load = useCallback(async () => {
    setLoading(true);
    setError("");
    try {
      const [nextSettings, nextPreview] = await Promise.all([
        getFundingArbitrageSettings(),
        getFundingArbitragePreview()
      ]);
      const normalized = normalizeSettings(nextSettings);
      setSettings(normalized);
      form.setFieldsValue(settingsToForm(normalized));
      setPreview(nextPreview);
    } catch (exc) {
      setError(exc instanceof Error ? exc.message : String(exc));
    } finally {
      setLoading(false);
    }
  }, [form]);

  const loadPreadd = useCallback(async () => {
    setPreaddLoading(true);
    setPreaddError("");
    try {
      const [nextSettings, exchanges, nextPreview, cardSettings] = await Promise.all([
        getAstroPreaddSettings(), getAstroPreaddExchanges(), getAstroPreaddPreview(), getAstroCardSettings()
      ]);
      setPreaddSettings(nextSettings);
      setPreaddExchanges(exchanges);
      setPreaddPreview(nextPreview);
      setPreaddCardVariant(cardSettings.card_variant ?? "both");
      setFuturesCardType(cardSettings.futures_card_type ?? "FR");
      preaddForm.setFieldsValue(nextSettings);
    } catch (exc) {
      setPreaddError(exc instanceof Error ? exc.message : String(exc));
    } finally {
      setPreaddLoading(false);
    }
  }, [preaddForm]);

  useEffect(() => {
    form.setFieldsValue(settingsToForm(defaultFundingSettings));
    void load();
  }, [form, load]);

  useEffect(() => {
    preaddForm.setFieldsValue(defaultPreaddSettings);
    void loadPreadd();
  }, [preaddForm, loadPreadd]);

  const savePreadd = async () => {
    setPreaddSaving(true);
    setPreaddError("");
    try {
      const saved = await updateAstroPreaddSettings(await preaddForm.validateFields());
      setPreaddSettings(saved);
      preaddForm.setFieldsValue(saved);
      setPreaddPreview(await getAstroPreaddPreview());
      message.success("预建规则已保存");
    } catch (exc) {
      setPreaddError(exc instanceof Error ? exc.message : String(exc));
    } finally {
      setPreaddSaving(false);
    }
  };

  const confirmPreadd = (candidate?: AstroPreaddCandidate) => {
    let selectedVariant = preaddCardVariant;
    const candidates = candidate ? [candidate] : (preaddPreview?.items ?? []).slice(0, preaddSettings.max_routes_per_run);
    const cardTypes = new Set(candidates.map(({ symbol, buy_leg, sell_leg }) =>
      preaddRequiresFr(symbol, buy_leg, sell_leg) ? "FR" : futuresCardType
    ));
    Modal.confirm({
      title: candidate ? `预建 ${candidate.symbol} 卡片` : "预建当前候选卡片",
      content: (
        <Space direction="vertical" size={8} style={{ width: "100%" }}>
          <Typography.Text>卡片将以暂停、禁开状态创建；不会开启仓位。</Typography.Text>
          <Typography.Text>本次合约卡型：{[...cardTypes].join(" / ") || futuresCardType}（按当前候选）</Typography.Text>
          <Typography.Text>两腿基础币或价格倍率不同时自动锁定 FR。</Typography.Text>
          <Typography.Text>本次建卡路线</Typography.Text>
          <AstroCardVariantSelector
            defaultValue={selectedVariant}
            onChange={(value) => { selectedVariant = value; }}
          />
        </Space>
      ),
      okText: "确认预建",
      cancelText: "取消",
      onOk: async () => {
        setPreaddRunning(true);
        setPreaddError("");
        try {
          const outcome = await runAstroPreadd(candidate ? [candidate.id] : undefined, selectedVariant);
          setPreaddResult(outcome);
          setPreaddPreview(await getAstroPreaddPreview());
        } catch (exc) {
          setPreaddError(exc instanceof Error ? exc.message : String(exc));
        } finally {
          setPreaddRunning(false);
        }
      }
    });
  };

  const openHistory = useCallback(async (candidate: FundingArbitrageCandidate, hours = historyHours) => {
    setHistoryCandidate(candidate);
    setHistoryStats(null);
    setHistoryError("");
    setHistoryLoading(true);
    try {
      setHistoryStats(
        await getOpportunityHistoryStats({
          symbol: candidate.symbol,
          opportunity_id: candidate.id,
          type: candidate.type,
          hours,
          point_limit: 240
        })
      );
    } catch (exc) {
      setHistoryError(exc instanceof Error ? exc.message : String(exc));
    } finally {
      setHistoryLoading(false);
    }
  }, [historyHours]);

  const save = async () => {
    setSaving(true);
    setError("");
    try {
      const values = await form.validateFields();
      const saved = normalizeSettings(await updateFundingArbitrageSettings(settingsFromForm(values)));
      setSettings(saved);
      form.setFieldsValue(settingsToForm(saved));
      setPreview(await getFundingArbitragePreview());
      message.success("\u8d44\u91d1\u8d39\u7387\u5957\u5229\u53c2\u6570\u5df2\u4fdd\u5b58");
    } catch (exc) {
      setError(exc instanceof Error ? exc.message : String(exc));
    } finally {
      setSaving(false);
    }
  };

  const closeHistory = () => {
    setHistoryCandidate(null);
    setHistoryStats(null);
    setHistoryError("");
    setHistoryLoading(false);
  };

  const changeHistoryRange = (value: string | number) => {
    const nextHours = Number(value);
    setHistoryHours(nextHours);
    if (historyCandidate) {
      void openHistory(historyCandidate, nextHours);
    }
  };

  const columns = buildColumns((candidate) => void openHistory(candidate));

  return (
    <div className="page funding-page">
      {error ? <Alert type="error" message={error} showIcon /> : null}
      <section className="toolbar">
        <div className="toolbar-controls">
          <Typography.Title level={4}>{"\u8d44\u91d1\u8d39\u7387\u5957\u5229"}</Typography.Title>
          <Typography.Text type="secondary">
            {"滚动一周期收益预览"}
          </Typography.Text>
        </div>
        <div className="toolbar-actions">
          <Button icon={<ReloadOutlined />} onClick={() => void load()} loading={loading}>
            {"\u5237\u65b0"}
          </Button>
        </div>
      </section>

      <Collapse
        className="funding-settings-collapse"
        items={[{
          key: "strategy",
          label: "策略参数",
          forceRender: true,
          extra: (
            <Space wrap onClick={(event) => event.stopPropagation()} onKeyDown={(event) => event.stopPropagation()}>
              <Typography.Text type="secondary" className="funding-settings-summary">
                {settings.enabled ? "预览开启" : "预览关闭"} · 入场 {settings.min_entry_edge_pct}% · 每标的 {settings.notional_per_symbol_usdt} USDT
              </Typography.Text>
              <Button type="primary" icon={<SaveOutlined />} onClick={() => void save()} loading={saving} disabled={loading || saving}>
                保存策略参数
              </Button>
            </Space>
          ),
          children: (
            <Form
              form={form}
              layout="vertical"
              disabled={loading || saving}
              onValuesChange={() => {
                const values = form.getFieldsValue(true) as Partial<FundingSettingsForm>;
                setSettings(settingsFromForm({ ...settingsToForm(settings), ...values }));
              }}
            >
              <div className="funding-settings-grid">
                <Form.Item label={"\u542f\u7528\u9884\u89c8"} name="enabled" valuePropName="checked">
                  <Switch />
                </Form.Item>
                <Form.Item label="Hyperliquid 优先" name="prefer_hyperliquid" valuePropName="checked">
                  <Switch />
                </Form.Item>
                <Form.Item label={"\u6700\u591a\u5019\u9009"} name="max_candidates" rules={[{ required: true }]}>
                  <InputNumber min={1} max={500} className="wide-input" />
                </Form.Item>
                <Form.Item
                  label={"\u6bcf\u6807\u7684\u8d44\u91d1 USDT"}
                  name="notional_per_symbol_usdt"
                  rules={[{ required: true }]}
                >
                  <InputNumber min={1} step={10} className="wide-input" />
                </Form.Item>
                <Form.Item label={"\u8fdb\u5165\u7efc\u5408\u9608\u503c"} name="min_entry_edge_pct" rules={[{ required: true }]}>
                  <InputNumber step={0.01} suffix="%" className="wide-input" />
                </Form.Item>
                <Form.Item label={"\u6301\u6709\u7efc\u5408\u9608\u503c"} name="min_hold_edge_pct" rules={[{ required: true }]}>
                  <InputNumber step={0.01} suffix="%" className="wide-input" />
                </Form.Item>
                <Form.Item label={"\u9000\u51fa\u7efc\u5408\u9608\u503c"} name="min_exit_edge_pct" rules={[{ required: true }]}>
                  <InputNumber step={0.01} suffix="%" className="wide-input" />
                </Form.Item>
                <Form.Item label={"\u539f\u59cb\u8d44\u8d39\u4e0b\u9650"} name="min_funding_edge_pct" rules={[{ required: true }]}>
                  <InputNumber step={0.01} suffix="%" className="wide-input" />
                </Form.Item>
                <Form.Item label={"24h \u6210\u4ea4\u989d K"} name="min_volume_24h_k" rules={[{ required: true }]}>
                  <InputNumber min={0} step={100} suffix="K" className="wide-input" />
                </Form.Item>
                <Form.Item label={"\u6700\u5927\u57fa\u5dee\u5bbd\u5ea6"} name="max_basis_width_pct" rules={[{ required: true }]}>
                  <InputNumber min={0} step={0.1} suffix="%" className="wide-input" />
                </Form.Item>
                <Form.Item
                  label={"\u6700\u5927\u6807\u8bb0\u504f\u79bb"}
                  name="max_mark_index_deviation_pct"
                  rules={[{ required: true }]}
                >
                  <InputNumber min={0} step={0.1} suffix="%" className="wide-input" />
                </Form.Item>
                <Form.Item label={"ADL \u963b\u65ad\u5206"} name="adl_block_score" rules={[{ required: true }]}>
                  <InputNumber min={0} step={5} className="wide-input" />
                </Form.Item>
                <Form.Item label={"\u6700\u5c0f\u7ed3\u7b97\u5206\u949f"} name="min_minutes_to_settlement" rules={[{ required: true }]}>
                  <InputNumber min={0} step={1} className="wide-input" />
                </Form.Item>
                <Form.Item label={"\u6700\u5927\u7ed3\u7b97\u5206\u949f"} name="max_minutes_to_settlement" rules={[{ required: true }]}>
                  <InputNumber min={1} step={5} className="wide-input" />
                </Form.Item>
                <Form.Item label={"\u6ed1\u70b9\u7f13\u51b2"} name="slippage_buffer_pct" rules={[{ required: true }]}>
                  <InputNumber min={0} step={0.01} suffix="%" className="wide-input" />
                </Form.Item>
                <Form.Item label={"\u57fa\u5dee\u6743\u91cd"} name="basis_risk_weight" rules={[{ required: true }]}>
                  <InputNumber min={0} step={0.1} className="wide-input" />
                </Form.Item>
                <Form.Item label={"\u7f6e\u4fe1\u60e9\u7f5a"} name="confidence_penalty_pct" rules={[{ required: true }]}>
                  <InputNumber min={0} step={0.01} suffix="%" className="wide-input" />
                </Form.Item>
                <Form.Item label={"\u6760\u6746"} name="leverage" rules={[{ required: true }]}>
                  <InputNumber min={1} step={1} className="wide-input" />
                </Form.Item>
                <Form.Item label={"逆风价差检查"} name="conflicted_basis_min_check_pct" rules={[{ required: true }]}>
                  <InputNumber min={0} step={0.05} suffix="%" className="wide-input" />
                </Form.Item>
                <Form.Item label={"最低盈亏比"} name="min_conflicted_reward_risk_ratio" rules={[{ required: true }]}>
                  <InputNumber min={0} step={0.1} className="wide-input" />
                </Form.Item>
              </div>
            </Form>
          )
        }]}
      />
      {preaddError ? <Alert type="error" showIcon message={preaddError} /> : null}
      <Collapse
        className="funding-settings-collapse"
        items={[{
          key: "preadd",
          label: "Astro 预建",
          forceRender: true,
          extra: (
            <Space wrap onClick={(event) => event.stopPropagation()} onKeyDown={(event) => event.stopPropagation()}>
              <Typography.Text type="secondary" className="funding-settings-summary">
                <span>{preaddSettings.enabled ? "自动监测中" : "自动监测关闭"}</span> · 每 {preaddSettings.scan_interval_seconds} 秒扫描 · 每轮最多 {preaddSettings.max_routes_per_run} 条路线
              </Typography.Text>
              <Button icon={<SaveOutlined />} onClick={() => void savePreadd()} loading={preaddSaving} disabled={preaddLoading || preaddSaving}>
                保存预建规则
              </Button>
            </Space>
          ),
          children: <div className="funding-preadd-panel">
            <div className="toolbar">
              <div className="toolbar-controls">
                <Typography.Title level={5}>Astro 交易对预建</Typography.Title>
              </div>
              <div className="toolbar-actions">
                <Button icon={<ReloadOutlined />} onClick={() => void loadPreadd()} loading={preaddLoading}>
                  刷新候选
                </Button>
                <Button
                  type="primary"
                  icon={<PlusOutlined />}
                  disabled={!preaddPreview?.items.length || preaddRunning}
                  loading={preaddRunning}
                  onClick={() => confirmPreadd()}
                >
                  立即预建
                </Button>
              </div>
            </div>
            {preaddResult ? (
              <Alert
                showIcon
                type={preaddResult.failed ? "error" : preaddResult.created ? "success" : "warning"}
                message={`预建 ${preaddResult.created} 路线，跳过 ${preaddResult.skipped}，失败 ${preaddResult.failed}`}
                description={[...preaddResult.warnings, ...preaddResult.results].join("；")}
              />
            ) : null}
            <Alert
              className="rule-guide"
              type={preaddPreview?.warnings.length ? "warning" : "info"}
              showIcon
              message="候选判定说明"
              description={
                <ul className="funding-preadd-notes">
                  {preaddPreview?.warnings.map((warning, index) => <li key={index}>{warning}</li>)}
                  <li>当前全局默认合约卡型：{futuresCardType}</li>
                  <li>资金费和溢价是“或”关系，任意一边达到任一阈值即可进入候选；资金费按单次结算原值比较，不按周期换算。</li>
                  <li>Bybit 自身达到资金费阈值时只按收资金费方向，忽略相反的溢价收敛信号，并使用负价差阈值反向开仓；其他情况的信号方向冲突时不会预建。</li>
                  <li>修改参数后需要先保存才会生效。</li>
                </ul>
              }
            />
            <Form form={preaddForm} layout="vertical" disabled={preaddLoading || preaddSaving}>
              <div className="funding-settings-grid">
                <Form.Item label="自动预建" name="enabled" valuePropName="checked">
                  <Switch />
                </Form.Item>
                <Form.Item
                  label="预建交易所"
                  name="exchanges"
                  rules={[{ required: true, type: "array", min: 2, message: "至少选择两个交易所" }]}
                >
                  <Select
                    mode="multiple"
                    options={preaddExchanges.map((exchange) => ({
                      label: preaddExchangeLabels[exchange] ?? exchange, value: exchange
                    }))}
                  />
                </Form.Item>
                <Form.Item
                  label="资金费绝对值（单次结算）"
                  name="funding_threshold_pct"
                  rules={[{ required: true }]}
                  extra="任一边的下期预测资金费达到此值即触发；没有预测值时使用当前资金费。正负都按绝对值判断。"
                >
                  <InputNumber min={0.001} max={100} step={0.05} suffix="%" className="wide-input" />
                </Form.Item>
                <Form.Item
                  label="溢价近似绝对值（标记/指数）"
                  name="premium_threshold_pct"
                  rules={[{ required: true }]}
                  extra="任一边的 |标记价格 ÷ 指数价格 - 1| 达到此值即触发。正溢价倾向做空该侧，负溢价倾向做多该侧。"
                >
                  <InputNumber min={0.001} max={100} step={0.1} suffix="%" className="wide-input" />
                </Form.Item>
                <Form.Item
                  label="预建开仓价差阈值绝对值"
                  name="open_spread_threshold_pct"
                  rules={[{ required: true }]}
                  extra="普通候选写入正阈值；Bybit 资金费候选写入同绝对值的负阈值，按资金费方向反向开仓。预建卡片仍为暂停、禁开状态。"
                >
                  <InputNumber min={0.001} max={100} step={0.1} suffix="%" className="wide-input" />
                </Form.Item>
                <Form.Item
                  label="单边24h最低成交量"
                  name="min_volume_24h_usdt"
                  rules={[{ required: true }]}
                  extra="做多侧和做空侧都必须达到此 USDT 成交量；设为 0 表示不限制。缺少成交量的数据在阈值大于 0 时会被排除。"
                >
                  <InputNumber min={0} max={1_000_000_000_000} step={100_000} suffix="USDT" className="wide-input" />
                </Form.Item>
                <Form.Item label="自动扫描间隔" name="scan_interval_seconds" rules={[{ required: true }]}>
                  <InputNumber min={30} max={3600} step={30} suffix="秒" className="wide-input" />
                </Form.Item>
                <Form.Item label="每轮最多路线" name="max_routes_per_run" rules={[{ required: true }]}>
                  <InputNumber min={1} max={20} className="wide-input" />
                </Form.Item>
                <Form.Item label="行情最大延迟" name="stale_after_seconds" rules={[{ required: true }]}>
                  <InputNumber min={5} max={300} suffix="秒" className="wide-input" />
                </Form.Item>
              </div>
            </Form>
            <Table<AstroPreaddCandidate>
              className="opportunity-table funding-table"
              size="small"
              tableLayout="fixed"
              rowKey="id"
              dataSource={preaddPreview?.items ?? []}
              loading={preaddLoading}
              pagination={{ pageSize: 10 }}
              columns={[
                { title: "标的", dataIndex: "symbol", width: "11%" },
                { title: "信号", width: "16%", render: (_, row) => row.signal_type === "funding"
                  ? `${row.signal_exchange} ${row.funding_source === "predicted" ? "下期" : "当前"} ${signedPct(row.signal_value_pct)} / ${row.funding_interval_hours ?? "?"}h`
                  : `${row.signal_exchange} 溢价近似 ${signedPct(row.signal_value_pct)}` },
                { title: "开仓方式", width: "14%", render: (_, row) => (
                  <Space direction="vertical" size={0}>
                    <Tag color={row.entry_mode === "bybit_funding_reverse" ? "gold" : "blue"}>
                      {row.entry_mode === "bybit_funding_reverse" ? "反向开仓" : "价差收敛"}
                    </Tag>
                    <Typography.Text type="secondary">
                      {row.entry_mode === "bybit_funding_reverse" ? "仅做 Bybit 资金费" : "等待价差收敛"}
                    </Typography.Text>
                    <Typography.Text>{`卡片 ${signedPct(row.card_open_spread_pct)}`}</Typography.Text>
                  </Space>
                ) },
                { title: "做多侧行情", width: "19%", render: (_, row) => preaddLegCell(row.buy_leg, "buy") },
                { title: "做空侧行情", width: "19%", render: (_, row) => preaddLegCell(row.sell_leg, "sell") },
                { title: "当前可成交价差", width: "9%", render: (_, row) => signedPct(row.live_spread_pct) },
                { title: "行情时间", width: "8%", render: (_, row) => settlementTime(row.observed_at) },
                { title: "操作", width: "4%", render: (_, row) => (
                  <Button
                    type="link"
                    icon={<PlusOutlined />}
                    title="预建这条暂停卡片"
                    aria-label={`预建 ${row.symbol} ${row.buy_exchange} 到 ${row.sell_exchange}`}
                    disabled={preaddRunning}
                    onClick={() => confirmPreadd(row)}
                  />
                ) }
              ]}
            />
          </div>
        }]}
      />

      <section className="metric-row funding-metrics">
        <Statistic
          title={"\u5019\u9009"}
          value={preview?.displayed_candidates ?? 0}
          suffix={`/ ${preview?.total_pairs_evaluated ?? 0}`}
        />
        <Statistic title="可入场" value={preview?.enter_count ?? 0} />
        <Statistic title="持有" value={preview?.hold_count ?? 0} />
        <Statistic title={"\u9000\u51fa"} value={preview?.exit_count ?? 0} />
        <Statistic title={"\u963b\u65ad"} value={preview?.blocked_count ?? 0} />
        <Statistic title="减仓风险" value={preview?.blocked_adl_risk ?? 0} />
      </section>

      <Table
        className="opportunity-table funding-table"
        columns={columns}
        dataSource={preview?.candidates ?? []}
        loading={loading}
        rowKey="id"
        pagination={{ pageSize: 50, showSizeChanger: true }}
        size="small"
        tableLayout="fixed"
        expandable={{
          expandedRowRender: expandedFundingRow,
          rowExpandable: () => true
        }}
      />
      <Modal
        open={historyCandidate !== null}
        title="资金费率与价差历史"
        width={1040}
        onCancel={closeHistory}
        footer={[
          <Button key="close" onClick={closeHistory}>
            关闭
          </Button>
        ]}
        destroyOnHidden
      >
        {historyCandidate ? (
          <Space direction="vertical" size={12} className="funding-history-panel">
            <div className="funding-history-head">
              <Space size={8} wrap>
                <Typography.Title level={4}>{historyCandidate.symbol}</Typography.Title>
                <Tag>{historyCandidate.type}</Tag>
                <Tag color="blue">{`${historyCandidate.long_exchange} -> ${historyCandidate.short_exchange}`}</Tag>
              </Space>
              <Segmented
                value={historyHours}
                options={[
                  { label: "24h", value: 24 },
                  { label: "72h", value: 72 },
                  { label: "7天", value: 168 },
                  { label: "30天", value: 720 }
                ]}
                onChange={changeHistoryRange}
              />
            </div>
            {historyLoading ? <Alert type="info" showIcon message="加载历史资金费率..." /> : null}
            {historyError ? <Alert type="error" showIcon message={historyError} /> : null}
            {historyStats ? (
              <>
                <div className="funding-history-stats">
                  <Statistic title="样本数" value={historyStats.count} />
                  <Statistic title="当前开仓价差" value={historyStats.open_spread_pct.current ?? 0} precision={3} suffix="%" />
                  <Statistic title="当前资金费率差" value={historyStats.net_funding_pct.current ?? 0} precision={3} suffix="%" />
                  <Statistic title="下期资金费率差" value={historyStats.net_funding_next_pct.current ?? 0} precision={3} suffix="%" />
                </div>
                <Table
                  size="small"
                  rowKey={(row) => row.observed_at}
                  pagination={{ pageSize: 12 }}
                  dataSource={historyStats.points.slice(0, 80)}
                  columns={historyColumns}
                  scroll={{ x: 760 }}
                />
              </>
            ) : null}
          </Space>
        ) : null}
      </Modal>
    </div>
  );
}
