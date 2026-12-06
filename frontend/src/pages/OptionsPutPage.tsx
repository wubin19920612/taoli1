import { ReloadOutlined } from "@ant-design/icons";
import {
  Alert, Button, Card, Checkbox, Collapse, Form, InputNumber, Segmented, Space, Spin,
  Switch, Table, Tabs, Tag, theme, Tooltip, Typography
} from "antd";
import type { ColumnsType } from "antd/es/table";
import { useCallback, useEffect, useMemo, useRef, useState, type CSSProperties } from "react";
import { scanOptionsPut, type ExpiryMetrics, type OptionsPutScanParams, type OptionsPutScanResponse, type PutContract } from "../api/optionsPut";
import { OptionsPutDetailDrawer } from "../components/optionsPut/OptionsPutDetailDrawer";
import { OptionsPutMatrix } from "../components/optionsPut/OptionsPutMatrix";
import { normalizePyramidWeights, OptionsPutPyramid } from "../components/optionsPut/OptionsPutPyramid";
import {
  expiryTypeLabels, formatOptionNumber, formatOptionPercent, formatOptionPoints,
  formatOptionTime, formatOptionVolatility, OptionsPutRecommendations
} from "../components/optionsPut/OptionsPutRecommendations";
import { isPageHidden, onPageVisible } from "../utils/pageVisibility";
import "./OptionsPutPage.css";

const storageKey = "taoli1:options-put-filters.v1";
const refreshIntervalMs = 20_000;
const highSkewThreshold = 0.03;

type Filters = Required<Omit<OptionsPutScanParams, "exchange" | "force" | "pyramid_enabled" | "underlying">> & {
  underlying: "BTC" | "ETH";
};

const defaultFilters: Filters = {
  underlying: "BTC",
  price_basis: "bid",
  target_buy_price: null,
  capital_usdt: 50_000,
  min_dte_days: 5,
  max_dte_days: 30,
  only_major_expiries: false,
  max_spread_pct: 5,
  min_premium_usdt: 200,
  min_abs_delta: 0.15,
  max_abs_delta: 0.35,
  otm_only: true,
  fee_rate: 0.00024,
  fee_cap_ratio: 0.10,
  pyramid_mode: "same_expiry",
  pyramid_weights: "20,30,50"
};

const numericFields = {
  target_buy_price: { label: "心理目标接货价（USDT）", min: 0.000000000001, step: 100, max: 999_999_999_999 },
  capital_usdt: { label: "抄底资金（USDT）", min: 0.000000000001, step: 100, max: 999_999_999_999 },
  min_dte_days: { label: "最短到期天数", min: 0, step: 1 },
  max_dte_days: { label: "最长到期天数", min: 0.000000000001, step: 1 },
  max_spread_pct: { label: "点差上限（%）", min: 0, max: 100, step: 0.1 },
  min_premium_usdt: { label: "最小单张权利金（USDT）", min: 0, step: 10, max: 999_999_999_999 },
  min_abs_delta: { label: "|Delta| 下限", min: 0, max: 1, step: 0.01 },
  max_abs_delta: { label: "|Delta| 上限", min: 0, max: 1, step: 0.01 },
  fee_rate: { label: "交易费率（%）", min: 0, max: 100, step: 0.001 },
  fee_cap_ratio: { label: "手续费上限（%）", min: 0, max: 100, step: 1 }
} satisfies Record<string, { label: string; min: number; max?: number; step: number }>;

type NumericField = keyof typeof numericFields;
type FormFilters = Pick<Filters, NumericField | "only_major_expiries" | "otm_only">;
const numericKeys = Object.keys(numericFields) as NumericField[];
const advancedFields = numericKeys.filter((key) => key !== "target_buy_price" && key !== "capital_usdt");

function isRate(key: NumericField) {
  return key === "fee_rate" || key === "fee_cap_ratio";
}

const defaultMinPremiumByUnderlying: Record<Filters["underlying"], number> = {
  BTC: 200,
  ETH: 20
};

function roundDecimal12(value: number): number {
  return Number(value.toFixed(12));
}

function validNumber(key: NumericField, value: unknown): value is number {
  const field = numericFields[key];
  const scale = isRate(key) ? 100 : 1;
  return typeof value === "number" && Number.isFinite(value)
    && value >= field.min / scale
    && (!("max" in field) || value <= field.max / scale);
}

function readPreferences(): { filters: Filters; autoRefresh: boolean } {
  const defaults = { filters: { ...defaultFilters }, autoRefresh: true };
  try {
    const saved = JSON.parse(window.localStorage.getItem(storageKey) ?? "null") as Record<string, unknown> | null;
    if (!saved || typeof saved !== "object") return defaults;
    const filters = defaults.filters;
    for (const key of advancedFields) {
      const value = saved[key];
      if (validNumber(key, value)) filters[key] = roundDecimal12(value);
    }
    if (validNumber("target_buy_price", saved.target_buy_price)) filters.target_buy_price = roundDecimal12(saved.target_buy_price);
    if (validNumber("capital_usdt", saved.capital_usdt)) filters.capital_usdt = roundDecimal12(saved.capital_usdt);
    if (filters.min_dte_days > filters.max_dte_days) {
      filters.min_dte_days = defaultFilters.min_dte_days;
      filters.max_dte_days = defaultFilters.max_dte_days;
    }
    if (filters.min_abs_delta > filters.max_abs_delta) {
      filters.min_abs_delta = defaultFilters.min_abs_delta;
      filters.max_abs_delta = defaultFilters.max_abs_delta;
    }
    if (saved.underlying === "ETH") filters.underlying = "ETH";
    if (saved.price_basis === "mid" || saved.price_basis === "mark") filters.price_basis = saved.price_basis;
    if (typeof saved.only_major_expiries === "boolean") filters.only_major_expiries = saved.only_major_expiries;
    if (typeof saved.otm_only === "boolean") filters.otm_only = saved.otm_only;
    if (saved.pyramid_mode === "staggered_expiry") filters.pyramid_mode = saved.pyramid_mode;
    if (typeof saved.pyramid_weights === "string") {
      filters.pyramid_weights = normalizePyramidWeights(saved.pyramid_weights) ?? defaultFilters.pyramid_weights;
    }
    return { filters, autoRefresh: saved.autoRefresh !== false };
  } catch {
    return defaults;
  }
}

function formValues(filters: Filters): FormFilters {
  return {
    target_buy_price: filters.target_buy_price,
    capital_usdt: filters.capital_usdt,
    min_dte_days: filters.min_dte_days,
    max_dte_days: filters.max_dte_days,
    only_major_expiries: filters.only_major_expiries,
    max_spread_pct: filters.max_spread_pct,
    min_premium_usdt: filters.min_premium_usdt,
    min_abs_delta: filters.min_abs_delta,
    max_abs_delta: filters.max_abs_delta,
    otm_only: filters.otm_only,
    fee_rate: Number((filters.fee_rate * 100).toFixed(10)),
    fee_cap_ratio: Number((filters.fee_cap_ratio * 100).toFixed(10))
  };
}

function NumericFilter({ name }: { name: NumericField }) {
  const { label, ...bounds } = numericFields[name];
  const optional = name === "target_buy_price";
  return (
    <Form.Item<FormFilters> name={name} label={label} rules={optional ? [] : [{ required: true, message: `请输入${label}` }]}>
      <InputNumber
        {...bounds}
        placeholder={optional ? "不填则不限目标价" : undefined}
      />
    </Form.Item>
  );
}

function TermStructure({ terms, anchor }: { terms: ExpiryMetrics[]; anchor: number | null }) {
  return (
    <section className="options-put-pane" aria-labelledby="options-put-term-title">
      <div className="options-put-pane-toolbar">
        <Typography.Title level={5} id="options-put-term-title">期限结构</Typography.Title>
        <Typography.Text type="secondary">30D ATM IV 锚点 {formatOptionVolatility(anchor)}</Typography.Text>
      </div>
      {terms.length ? (
        <div className="options-put-terms" tabIndex={0} aria-label="期限结构滚动区">
          {terms.map((term) => (
            <Card key={term.expiry_date} size="small" className="options-put-term">
              <Space size={6} wrap>
                <Typography.Text strong>{term.expiry_date}</Typography.Text>
                <Tag>{expiryTypeLabels[term.expiry_type]}</Tag>
              </Space>
              <dl className="options-put-metrics">
                <div><dt>剩余天数</dt><dd>{formatOptionNumber(term.dte_days)}</dd></div>
                <div><dt>ATM IV</dt><dd>{formatOptionVolatility(term.atm_iv)}</dd></div>
                <div><dt>25D Put IV</dt><dd>{formatOptionVolatility(term.put_25d_iv)}</dd></div>
                <div><dt>相对 30D</dt><dd>{formatOptionPoints(term.term_spread_vs_30d)}</dd></div>
              </dl>
              {term.structure_signal === "backwardation" && <Tag className="options-put-signal">近月倒挂红利</Tag>}
            </Card>
          ))}
        </div>
      ) : <Typography.Text type="secondary">暂无期限结构数据</Typography.Text>}
    </section>
  );
}

type NumericColumn = "score" | "net_apr_pct" | "daily_yield_per_contract" | "capital_daily_yield_usdt"
  | "net_breakeven" | "safety_cushion_pct" | "spread_pct" | "mark_iv" | "skew_abs" | "abs_delta";

function sortableMetric(title: string, key: NumericColumn, format: (value: number | null) => string = formatOptionNumber) {
  return {
    title,
    dataIndex: key,
    key,
    align: "right" as const,
    defaultSortOrder: key === "score" ? "descend" as const : undefined,
    sorter: (a: PutContract, b: PutContract, order?: "ascend" | "descend" | null) => {
      const left = a[key];
      const right = b[key];
      if (left == null || right == null) return (Number(left == null) - Number(right == null)) * (order === "descend" ? -1 : 1);
      return left - right;
    },
    render: (value: number | null) => format(value)
  };
}

const flagLabels: Record<string, string> = {
  NEAR_EXPIRY: "临到期",
  NO_BID: "无买一",
  CROSSED_BOOK: "盘口倒挂"
};

function ContractSignals({ contract, termSignal, hasTarget }: {
  contract: PutContract;
  termSignal?: ExpiryMetrics["structure_signal"];
  hasTarget: boolean;
}) {
  const labels = [
    (contract.skew_abs ?? 0) >= highSkewThreshold && "高 Skew",
    termSignal === "backwardation" && "近月倒挂",
    hasTarget && contract.meets_target_price && "满足目标价",
    contract.fee_cap_applied && "手续费触顶"
  ];
  return (
    <Space size={[4, 4]} wrap>
      {!contract.meets_filter && <Tag>未通过筛选</Tag>}
      {labels.map((label) => label && <Tag key={label} className="options-put-signal">{label}</Tag>)}
      {contract.flags.map((flag) => <Tag key={flag}>{flagLabels[flag] ?? flag}</Tag>)}
    </Space>
  );
}

type Snapshot = { filters: Filters; data: OptionsPutScanResponse };
type Selection = { filters: Filters; contract: PutContract };

export function OptionsPutPage() {
  const { token } = theme.useToken();
  const [initial] = useState(readPreferences);
  const [filters, setFilters] = useState(initial.filters);
  const [autoRefresh, setAutoRefresh] = useState(initial.autoRefresh);
  const [form] = Form.useForm<FormFilters>();
  const [filterError, setFilterError] = useState<string | null>(null);
  const [showAll, setShowAll] = useState(false);
  const [snapshot, setSnapshot] = useState<Snapshot | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [selection, setSelection] = useState<Selection | null>(null);
  const activeRequest = useRef<AbortController | null>(null);

  function updateFilters(change: Partial<Filters>) {
    setFilters((previous) => Object.entries(change).every(([key, value]) => previous[key as keyof Filters] === value)
      ? previous : { ...previous, ...change });
  }

  function switchUnderlying(nextUnderlying: Filters["underlying"]) {
    if (nextUnderlying === filters.underlying) return;
    const prevDefaultMin = defaultMinPremiumByUnderlying[filters.underlying];
    const nextMinPremium = filters.min_premium_usdt === prevDefaultMin
      ? defaultMinPremiumByUnderlying[nextUnderlying]
      : filters.min_premium_usdt;
    const patch: Partial<Filters> = {
      underlying: nextUnderlying,
      target_buy_price: null,
      min_premium_usdt: nextMinPremium
    };
    form.setFieldsValue({
      target_buy_price: null,
      min_premium_usdt: nextMinPremium
    });
    setFilterError(null);
    updateFilters(patch);
  }

  function submitFilters(values: FormFilters) {
    const next = {
      ...values,
      target_buy_price: values.target_buy_price == null ? null : roundDecimal12(values.target_buy_price),
      capital_usdt: roundDecimal12(values.capital_usdt),
      max_spread_pct: roundDecimal12(values.max_spread_pct),
      min_premium_usdt: roundDecimal12(values.min_premium_usdt),
      fee_rate: Number((values.fee_rate / 100).toFixed(12)),
      fee_cap_ratio: Number((values.fee_cap_ratio / 100).toFixed(12))
    };
    if (numericKeys.some((key) => (key !== "target_buy_price" || next[key] != null) && !validNumber(key, next[key]))) {
      setFilterError("请检查资金、目标价和高级筛选的数值范围。");
      return;
    }
    if (next.min_dte_days > next.max_dte_days || next.min_abs_delta > next.max_abs_delta) {
      setFilterError("到期天数与 |Delta| 的下限须小于或等于上限。");
      return;
    }
    setFilterError(null);
    updateFilters(next);
  }

  function restoreDefaults() {
    form.resetFields();
    form.setFieldsValue(formValues(defaultFilters));
    updateFilters(defaultFilters);
    setAutoRefresh(true);
    setFilterError(null);
  }

  useEffect(() => {
    try {
      window.localStorage.setItem(storageKey, JSON.stringify({ ...filters, autoRefresh }));
    } catch {
      // 浏览器禁用存储时仍可使用本次筛选。
    }
  }, [filters, autoRefresh]);

  const load = useCallback(async (force = false) => {
    if (activeRequest.current && !force) return;
    activeRequest.current?.abort();
    const controller = new AbortController();
    activeRequest.current = controller;
    setLoading(true);
    setError(null);
    try {
      const data = await scanOptionsPut({ ...filters, force: force || undefined }, controller.signal);
      if (!controller.signal.aborted) setSnapshot({ filters, data });
    } catch (cause) {
      if (!controller.signal.aborted) setError(cause instanceof Error ? cause.message : "扫描期权行情失败");
    } finally {
      if (activeRequest.current === controller) {
        activeRequest.current = null;
        setLoading(false);
      }
    }
  }, [filters]);

  useEffect(() => {
    void load();
    return () => {
      activeRequest.current?.abort();
      activeRequest.current = null;
    };
  }, [load]);

  useEffect(() => {
    if (!autoRefresh) return;
    const tick = () => {
      if (!isPageHidden()) void load();
    };
    let timer = window.setInterval(tick, refreshIntervalMs);
    const unsubscribe = onPageVisible(() => {
      tick();
      window.clearInterval(timer);
      timer = window.setInterval(tick, refreshIntervalMs);
    });
    return () => {
      unsubscribe();
      window.clearInterval(timer);
    };
  }, [autoRefresh, load]);

  const scan = snapshot?.filters === filters ? snapshot.data : null;
  const contracts = useMemo(() => new Map(scan?.contracts.map((contract) => [contract.symbol, contract])), [scan]);
  const eligible = useMemo(() => scan?.contracts.filter((contract) => contract.meets_filter) ?? [], [scan]);
  const allContractsOrdered = useMemo(() => {
    if (!scan) return [];
    return [...scan.contracts].sort((a, b) => Number(b.meets_filter) - Number(a.meets_filter) || b.score - a.score);
  }, [scan]);
  const termsByDate = useMemo(() => new Map(scan?.term_structure.map((term) => [term.expiry_date, term])), [scan]);
  const selected = selection?.filters === filters ? contracts.get(selection.contract.symbol) ?? selection.contract : null;
  const selectContract = (contract: PutContract) => setSelection({ filters, contract });

  const columns: ColumnsType<PutContract> = [
    {
      title: "合约", dataIndex: "symbol",
      render: (symbol: string, contract) => (
        <Button type="link" size="small" className="options-put-contract-button"
          onClick={(event) => { event.stopPropagation(); selectContract(contract); }}>
          {symbol}
        </Button>
      )
    },
    { title: "到期 / 剩余天数", render: (_, contract) => `${contract.expiry_date} / ${formatOptionNumber(contract.dte_days)}` },
    sortableMetric("综合评分", "score"),
    sortableMetric("净年化", "net_apr_pct", formatOptionPercent),
    sortableMetric("单张日薪（USDT）", "daily_yield_per_contract"),
    sortableMetric("资金日薪（USDT）", "capital_daily_yield_usdt"),
    sortableMetric("净接货成本（USDT）", "net_breakeven"),
    sortableMetric("安全垫", "safety_cushion_pct", formatOptionPercent),
    sortableMetric("点差", "spread_pct", formatOptionPercent),
    sortableMetric("IV", "mark_iv", formatOptionVolatility),
    sortableMetric("Skew", "skew_abs", formatOptionPoints),
    sortableMetric("|Delta|", "abs_delta", (value) => formatOptionNumber(value, 4)),
    {
      title: "信号",
      render: (_, contract) => <ContractSignals contract={contract}
        termSignal={termsByDate.get(contract.expiry_date)?.structure_signal} hasTarget={filters.target_buy_price != null} />
    }
  ];

  const palette = {
    "--options-put-primary": token.colorPrimary,
    "--options-put-surface": token.colorBgContainer,
    "--options-put-border": token.colorBorderSecondary,
    "--options-put-text": token.colorText,
    "--options-put-secondary": token.colorTextSecondary
  } as CSSProperties;

  return (
    <div className="page options-put-page" style={palette}>
      <Card size="small" className="options-put-workbench">
        <div className="options-put-heading">
          <div>
            <Typography.Title level={4}>期权卖 Put</Typography.Title>
            <Typography.Text type="secondary">币安 USDT 期权 · 100% 现金担保 · 0 杠杆</Typography.Text>
          </div>
          <Space wrap>
            <Switch checked={autoRefresh} onChange={setAutoRefresh} aria-label="自动刷新（20 秒）" />
            <Typography.Text>自动刷新（20 秒）</Typography.Text>
            <Button icon={<ReloadOutlined aria-hidden />} onClick={() => void load(true)}>立即刷新</Button>
          </Space>
        </div>
        <div className="options-put-decision-controls">
          <div className="options-put-control">
            <Typography.Text type="secondary">币种</Typography.Text>
            <Segmented<Filters["underlying"]> aria-label="币种" options={["BTC", "ETH"]} value={filters.underlying}
              onChange={switchUnderlying} />
          </div>
          <div className="options-put-control">
            <Typography.Text type="secondary">定价口径</Typography.Text>
            <Segmented<Filters["price_basis"]>
              aria-label="定价口径"
              options={[{ value: "bid", label: "买一 Bid" }, { value: "mid", label: "中间价 Mid" }, { value: "mark", label: "标记价 Mark" }]}
              value={filters.price_basis}
              onChange={(price_basis) => updateFilters({ price_basis })}
            />
          </div>
          <div className="options-put-control options-put-quote">
            <Typography.Text type="secondary">{filters.underlying} 现货指数价</Typography.Text>
            <Typography.Text strong>{formatOptionNumber(scan?.index_price)} USDT</Typography.Text>
          </div>
        </div>
        <div className="options-put-market-status" aria-live="polite">
          {scan ? (
            <>
              <Typography.Text type="secondary">
                行情更新 {formatOptionTime(scan.as_of_ms)}（北京时间）
                {scan.index_time_ms != null && ` · 指数 ${formatOptionTime(scan.index_time_ms)}`}
              </Typography.Text>
              {scan.stale && <Tag color="warning">行情陈旧</Tag>}
              {scan.price_basis !== "bid" && <Tag>收益按所选价格估算 · 可成交报价见买盘</Tag>}
              {loading && <Spin size="small" aria-label="更新行情中" />}
            </>
          ) : loading && <Space><Spin size="small" /><Typography.Text type="secondary">正在扫描行情…</Typography.Text></Space>}
        </div>
        {!!scan?.partial_warnings.length && (
          <Collapse size="small" items={[{
            key: "warnings",
            label: `部分行情缺失（${scan.partial_warnings.length}）`,
            children: <ul className="options-put-notes">{scan.partial_warnings.map((warning, index) => <li key={index}>{warning}</li>)}</ul>
          }]} />
        )}
        <Form<FormFilters> form={form} layout="vertical" initialValues={formValues(initial.filters)}
          onFinish={submitFilters}
          onFinishFailed={() => setFilterError("请展开高级筛选检查必填项与数值范围。")}
          onValuesChange={() => setFilterError(null)}>
          <div className="options-put-core-filters">
            <NumericFilter name="target_buy_price" />
            <NumericFilter name="capital_usdt" />
            <Form.Item className="options-put-apply">
              <Button type="primary" htmlType="submit">应用筛选</Button>
            </Form.Item>
          </div>
          <Collapse size="small" items={[{
            key: "advanced", label: "高级筛选", forceRender: true,
            children: (
              <>
                <div className="options-put-advanced-grid">
                  {advancedFields.map((key) => <NumericFilter name={key} key={key} />)}
                </div>
                <Space size={[16, 8]} wrap>
                  <Form.Item name="only_major_expiries" valuePropName="checked" noStyle>
                    <Checkbox>仅看周五/月底/季度主力到期日</Checkbox>
                  </Form.Item>
                  <Form.Item name="otm_only" valuePropName="checked" noStyle>
                    <Checkbox>仅虚值 Put</Checkbox>
                  </Form.Item>
                  <Button onClick={restoreDefaults}>恢复默认</Button>
                </Space>
              </>
            )
          }]} />
        </Form>
        {filterError && <Alert type="error" showIcon message={filterError} />}
      </Card>

      {error && <Alert type="error" showIcon message={error} />}
      {scan && (
        <>
          <TermStructure terms={scan.term_structure} anchor={scan.anchor_30d_atm_iv} />
          <OptionsPutRecommendations recommendations={scan.recommendations} onSelect={selectContract} />
        </>
      )}

      <Card size="small" className="options-put-views">
        <Tabs items={[
          {
            key: "list", label: "优选列表",
            children: (
              <section className="options-put-pane" aria-label="优选合约">
                <div className="options-put-pane-toolbar">
                  <Checkbox checked={showAll} onChange={(event) => setShowAll(event.target.checked)}>
                    同时查看未通过筛选的合约
                  </Checkbox>
                  {scan && <Typography.Text type="secondary">通过 {eligible.length} / {scan.contracts.length} 份合约</Typography.Text>}
                  <Tooltip title="相对同到期 ATM IV 高至少 3 个百分点时标记为高 Skew。">
                    <Typography.Text type="secondary">高 Skew ≥ 3 个百分点</Typography.Text>
                  </Tooltip>
                </div>
                <Table<PutContract>
                  size="small"
                  rowKey="symbol"
                  columns={columns}
                  dataSource={showAll ? allContractsOrdered : eligible}
                  pagination={{ defaultPageSize: 12, pageSizeOptions: [12, 24, 48], showSizeChanger: true }}
                  scroll={{ x: "max-content" }}
                  locale={{ emptyText: loading ? "正在扫描行情…" : "暂无符合条件的合约" }}
                  onRow={(contract) => ({ onClick: () => selectContract(contract), className: "options-put-contract-row" })}
                />
              </section>
            )
          },
          {
            key: "matrix", label: "跨到期日矩阵",
            children: <OptionsPutMatrix matrix={scan?.matrix} onSelect={(symbol) => {
              const contract = contracts.get(symbol);
              if (contract) selectContract(contract);
            }} />
          },
          {
            key: "pyramid", label: "金字塔阶梯",
            children: <OptionsPutPyramid plan={scan?.pyramid ?? null}
              loading={loading && !scan}
              mode={filters.pyramid_mode} weights={filters.pyramid_weights}
              onModeChange={(pyramid_mode) => updateFilters({ pyramid_mode })}
              onWeightsChange={(pyramid_weights) => updateFilters({ pyramid_weights })}
            />
          }
        ]} />
      </Card>
      <OptionsPutDetailDrawer contract={selected} scan={scan}
        feeRate={filters.fee_rate} feeCap={filters.fee_cap_ratio} onClose={() => setSelection(null)} />
    </div>
  );
}
