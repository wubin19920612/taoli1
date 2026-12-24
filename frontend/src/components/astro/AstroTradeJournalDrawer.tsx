import { ReloadOutlined } from "@ant-design/icons";
import {
  Alert,
  Button,
  Drawer,
  Empty,
  Input,
  Segmented,
  Select,
  Space,
  Spin,
  Table,
  Tag,
  Timeline,
  Typography,
} from "antd";
import type { ColumnsType } from "antd/es/table";
import { useCallback, useEffect, useRef, useState } from "react";

import {
  fetchWebAstroTradeJournal,
  type AstroTradeFillEventItem,
  type AstroTradeJournalResponse,
  type AstroTradeRoundItem,
  type AstroTradeRoundStatus,
} from "../../api/astroCards";

interface AstroTradeJournalDrawerProps {
  open: boolean;
  onClose: () => void;
}

type JournalStatusFilter = "ALL" | AstroTradeRoundStatus;

const PAGE_SIZE = 50;

const STRATEGY_LABEL: Record<string, string> = {
  SPREAD_REVERSION: "价差脉冲",
  FUNDING_CARRY: "资费套利",
  EVENT_DRIVEN: "事件驱动",
  BASIS_FUNDING_CONFLUENCE: "双正共振",
  INTERVAL_ACCEL_ARB: "周期加速",
  INTERVAL_REVERT_ARB: "周期恢复",
};

const EVENT_META: Record<string, { label: string; color: string }> = {
  OPEN: { label: "开仓", color: "blue" },
  ADD: { label: "加仓", color: "cyan" },
  REDUCE: { label: "减仓", color: "orange" },
  CLOSE: { label: "平仓", color: "green" },
  REBALANCE: { label: "再平衡", color: "purple" },
  RECOVERED_OPEN: { label: "恢复登记", color: "default" },
  CLOSE_DISAPPEARED: { label: "删卡归档", color: "volcano" },
};

const ROUND_STATUS_META: Record<string, { label: string; color: string }> = {
  OPEN: { label: "在途", color: "blue" },
  CLOSED: { label: "已平", color: "green" },
  CLOSED_DISAPPEARED: { label: "删卡", color: "orange" },
};

function asObj(val: unknown): Record<string, unknown> | null {
  return val && typeof val === "object" && !Array.isArray(val)
    ? (val as Record<string, unknown>)
    : null;
}

function asNum(val: unknown): number | null {
  return typeof val === "number" && Number.isFinite(val) ? val : null;
}

function fmtTime(ms: number | null | undefined): string {
  if (typeof ms !== "number" || !Number.isFinite(ms) || ms <= 0) return "—";
  return new Date(ms).toLocaleString();
}

function fmtDuration(seconds: number | null | undefined): string {
  if (typeof seconds !== "number" || !Number.isFinite(seconds) || seconds < 0) return "—";
  const total = Math.floor(seconds);
  if (total < 60) return `${total}s`;
  const days = Math.floor(total / 86_400);
  const hours = Math.floor((total % 86_400) / 3_600);
  const mins = Math.floor((total % 3_600) / 60);
  const secs = total % 60;
  if (days > 0) return `${days}d ${hours}h`;
  if (hours > 0) return `${hours}h ${mins}m`;
  return `${mins}m ${secs}s`;
}

function fmtSignedPct(val: number | null | undefined, digits = 2): string {
  if (typeof val !== "number" || !Number.isFinite(val)) return "—";
  return `${val > 0 ? "+" : ""}${val.toFixed(digits)}%`;
}

function fmtUsdt(val: number | null | undefined, signed = false): string {
  if (typeof val !== "number" || !Number.isFinite(val)) return "—";
  const sign = signed && val > 0 ? "+" : "";
  return `${sign}${val.toFixed(2)} U`;
}

function fmtQty(val: number | null | undefined): string {
  if (typeof val !== "number" || !Number.isFinite(val)) return "—";
  return Number(val.toFixed(6)).toString();
}

function renderLegSummary(label: string, rawLeg: unknown) {
  const leg = asObj(rawLeg);
  if (!leg) return `${label}: —`;
  const ex = String(leg.exchange ?? "");
  const prem = asNum(leg.premium_pct);
  const premSrc = String(leg.premium_source ?? "");
  const fr = asNum(leg.funding_rate_pct);
  const iv = asNum(leg.funding_interval_hours);
  const parts = [`${label}${ex ? `(${ex})` : ""}`];
  parts.push(`溢价 ${fmtSignedPct(prem)}${premSrc ? `(${premSrc})` : ""}`);
  parts.push(`资费 ${fmtSignedPct(fr, 4)}${iv ? `/${iv}h` : ""}`);
  return parts.join(" · ");
}

function renderSnapshotBlock(title: string, snapshot: Record<string, unknown> | null | undefined) {
  const snap = asObj(snapshot);
  if (!snap || (!snap.pair_metrics && !snap.leg_a && !snap.leg_b)) return null;
  const pairMetrics = asObj(snap.pair_metrics);
  const idxDiff = asNum(pairMetrics?.index_diff_pct);
  const bookWidth = asNum(pairMetrics?.book_width_pct);
  const netHr = asNum(pairMetrics?.net_funding_hourly_pct);
  return (
    <div
      style={{
        padding: "6px 10px",
        borderRadius: 6,
        border: "1px solid rgba(148, 163, 184, 0.28)",
        fontSize: 12,
        display: "grid",
        gap: 3,
      }}
    >
      <div style={{ display: "flex", flexWrap: "wrap", gap: "4px 12px", alignItems: "center" }}>
        <strong>{title}</strong>
        <span>跨所指数差：{fmtSignedPct(idxDiff)}</span>
        {bookWidth !== null ? <span>盘口宽：{fmtSignedPct(bookWidth)}</span> : null}
        {netHr !== null ? <span>净小时资费：{fmtSignedPct(netHr, 4)}/h</span> : null}
      </div>
      <div style={{ color: "var(--ant-color-text-secondary, #64748b)", display: "flex", flexWrap: "wrap", gap: "2px 16px" }}>
        <span>{renderLegSummary("A腿", snap.leg_a)}</span>
        <span>{renderLegSummary("B腿", snap.leg_b)}</span>
      </div>
    </div>
  );
}

function renderEventItem(ev: AstroTradeFillEventItem) {
  const meta = EVENT_META[ev.event_type] ?? { label: ev.event_type, color: "default" };
  const snap = asObj(ev.snapshot);
  const pairMetrics = asObj(snap?.pair_metrics);
  const idxDiff = asNum(pairMetrics?.index_diff_pct);
  return {
    key: ev.event_id,
    color: meta.color === "default" ? "gray" : meta.color,
    children: (
      <div style={{ display: "grid", gap: 3, fontSize: 12 }}>
        <Space size={6} wrap>
          <Tag color={meta.color} style={{ margin: 0 }}>{meta.label}</Tag>
          <Typography.Text type="secondary" style={{ fontSize: 11.5 }}>
            {fmtTime(ev.observed_at_ms)}
          </Typography.Text>
          <span>名义 {fmtUsdt(ev.notional_after)}</span>
          {ev.open_spread_pct !== null ? <span>开 {fmtSignedPct(ev.open_spread_pct)}</span> : null}
          {ev.close_spread_pct !== null ? <span>平 {fmtSignedPct(ev.close_spread_pct)}</span> : null}
          {ev.unrealized_usdt !== null ? <span>浮盈 {fmtUsdt(ev.unrealized_usdt, true)}</span> : null}
          {ev.leg_imbalance ? <Tag color="red" style={{ margin: 0 }}>单腿失衡</Tag> : null}
        </Space>
        <div style={{ color: "var(--ant-color-text-secondary, #64748b)" }}>
          A: {fmtQty(ev.qty_a_before)} → {fmtQty(ev.qty_a_after)} ｜ B: {fmtQty(ev.qty_b_before)} → {fmtQty(ev.qty_b_after)}
          {ev.avg_open_a !== null || ev.avg_open_b !== null
            ? ` ｜ 均价 ${fmtQty(ev.avg_open_a)} / ${fmtQty(ev.avg_open_b)}`
            : ""}
          {idxDiff !== null ? ` ｜ 指数差 ${fmtSignedPct(idxDiff)}` : ""}
        </div>
        {snap ? (
          <div style={{ color: "var(--ant-color-text-secondary, #64748b)", fontSize: 11.5 }}>
            {renderLegSummary("A腿", snap.leg_a)} ｜ {renderLegSummary("B腿", snap.leg_b)}
          </div>
        ) : null}
      </div>
    ),
  };
}

export function AstroTradeJournalDrawer({ open, onClose }: AstroTradeJournalDrawerProps) {
  const [statusFilter, setStatusFilter] = useState<JournalStatusFilter>("ALL");
  const [symbolInput, setSymbolInput] = useState("");
  const [appliedSymbol, setAppliedSymbol] = useState("");
  const [strategyFilter, setStrategyFilter] = useState<string | undefined>(undefined);
  const [page, setPage] = useState(1);

  const [data, setData] = useState<AstroTradeJournalResponse>({
    total: 0,
    open_count: 0,
    closed_count: 0,
    disappeared_count: 0,
    items: [],
  });
  const [loading, setLoading] = useState(false);
  const [errorMsg, setErrorMsg] = useState<string | null>(null);

  const [expandedKeys, setExpandedKeys] = useState<string[]>([]);
  const [eventsByRound, setEventsByRound] = useState<Record<string, AstroTradeFillEventItem[]>>({});
  const [eventsLoadingRound, setEventsLoadingRound] = useState<Record<string, boolean>>({});
  const [eventsErrorRound, setEventsErrorRound] = useState<Record<string, string>>({});

  const reqSeqRef = useRef(0);
  const detailSeqGenRef = useRef(0);
  const detailSeqRef = useRef<Record<string, number>>({});

  const loadJournal = useCallback(
    async (opts?: {
      status?: JournalStatusFilter;
      symbol?: string;
      strategy?: string | undefined;
      pageNum?: number;
      clearExpanded?: boolean;
    }) => {
      const nextStatus = opts?.status ?? statusFilter;
      const nextSymbol = opts?.symbol ?? appliedSymbol;
      const nextStrategy = opts && "strategy" in opts ? opts.strategy : strategyFilter;
      const nextPage = opts?.pageNum ?? page;
      const seq = ++reqSeqRef.current;
      setLoading(true);
      setErrorMsg(null);
      if (opts?.clearExpanded) {
        setExpandedKeys([]);
        setEventsByRound({});
        setEventsLoadingRound({});
        setEventsErrorRound({});
        detailSeqGenRef.current += 1;
        detailSeqRef.current = {};
      }
      try {
        const res = await fetchWebAstroTradeJournal({
          status: nextStatus,
          symbol: nextSymbol || undefined,
          strategy: nextStrategy || undefined,
          limit: PAGE_SIZE,
          offset: (Math.max(1, nextPage) - 1) * PAGE_SIZE,
          include_events: false,
        });
        if (seq !== reqSeqRef.current) return;
        setData(res);
      } catch (err: unknown) {
        if (seq !== reqSeqRef.current) return;
        setErrorMsg(err instanceof Error ? err.message : "加载实盘留档失败");
      } finally {
        if (seq === reqSeqRef.current) {
          setLoading(false);
        }
      }
    },
    [appliedSymbol, page, statusFilter, strategyFilter]
  );

  useEffect(() => {
    if (!open) return;
    void loadJournal({ clearExpanded: true });
  }, [open, loadJournal]);

  const loadRoundEvents = useCallback(async (roundId: string) => {
    const seq = ++detailSeqGenRef.current;
    detailSeqRef.current[roundId] = seq;
    setEventsLoadingRound((prev) => ({ ...prev, [roundId]: true }));
    setEventsErrorRound((prev) => {
      if (!(roundId in prev)) return prev;
      const next = { ...prev };
      delete next[roundId];
      return next;
    });
    try {
      const res = await fetchWebAstroTradeJournal({
        round_id: roundId,
        limit: 1,
        offset: 0,
        include_events: true,
      });
      if (detailSeqRef.current[roundId] !== seq) return;
      const matched = res.items.find((it) => it.round_id === roundId) ?? res.items[0];
      setEventsByRound((prev) => ({
        ...prev,
        [roundId]: matched?.events ?? [],
      }));
    } catch (err: unknown) {
      if (detailSeqRef.current[roundId] !== seq) return;
      setEventsErrorRound((prev) => ({
        ...prev,
        [roundId]: err instanceof Error ? err.message : "加载成交时间轴失败",
      }));
    } finally {
      if (detailSeqRef.current[roundId] === seq) {
        setEventsLoadingRound((prev) => ({ ...prev, [roundId]: false }));
      }
    }
  }, []);

  const handleExpand = (expanded: boolean, record: AstroTradeRoundItem) => {
    const rid = record.round_id;
    setExpandedKeys((prev) => {
      if (expanded) return prev.includes(rid) ? prev : [...prev, rid];
      return prev.filter((k) => k !== rid);
    });
    if (expanded && !(rid in eventsByRound) && !eventsLoadingRound[rid]) {
      void loadRoundEvents(rid);
    }
  };

  const handleApplySymbolSearch = (val: string) => {
    const clean = val.trim();
    setPage(1);
    setAppliedSymbol(clean);
  };

  const columns: ColumnsType<AstroTradeRoundItem> = [
    {
      title: "标的 / 路线",
      key: "route",
      width: 205,
      render: (_, r) => (
        <Space direction="vertical" size={2}>
          <Space size={4} wrap>
            <strong>{r.card_name}</strong>
            <Tag style={{ margin: 0, fontSize: 11 }}>{r.pair_type}</Tag>
          </Space>
          <Typography.Text type="secondary" style={{ fontSize: 11.5 }}>
            {r.buy_ex} → {r.sell_ex}
          </Typography.Text>
          {r.symbol_a || r.symbol_b ? (
            <Typography.Text type="secondary" style={{ fontSize: 11 }}>
              {r.symbol_a ?? "—"} / {r.symbol_b ?? "—"}
            </Typography.Text>
          ) : null}
        </Space>
      ),
    },
    {
      title: "状态",
      key: "status",
      width: 100,
      render: (_, r) => {
        const meta = ROUND_STATUS_META[r.status] ?? { label: r.status, color: "default" };
        return (
          <Space direction="vertical" size={2}>
            <Tag color={meta.color} style={{ margin: 0 }}>{meta.label}</Tag>
            {r.open_source === "RECOVERED_ON_STARTUP" ? (
              <Typography.Text type="secondary" style={{ fontSize: 10.5 }}>
                启动恢复
              </Typography.Text>
            ) : null}
            <Typography.Text type="secondary" style={{ fontSize: 10.5 }}>
              {r.fill_count} 笔 (+{r.add_count}/-{r.reduce_count})
            </Typography.Text>
          </Space>
        );
      },
    },
    {
      title: "开 / 平时间 · 时长",
      key: "time",
      width: 175,
      render: (_, r) => (
        <Space direction="vertical" size={1} style={{ fontSize: 12 }}>
          <span>开：{fmtTime(r.opened_at_ms)}</span>
          <span style={{ color: "var(--ant-color-text-secondary, #64748b)" }}>
            平：{r.closed_at_ms ? fmtTime(r.closed_at_ms) : "持仓中"}
          </span>
          <Typography.Text type="secondary" style={{ fontSize: 11 }}>
            时长：{fmtDuration(r.duration_s)}
          </Typography.Text>
        </Space>
      ),
    },
    {
      title: "价差（开 / 平 / 捕获）",
      key: "spread",
      width: 150,
      render: (_, r) => (
        <Space direction="vertical" size={1} style={{ fontSize: 12, fontVariantNumeric: "tabular-nums" }}>
          <span>开：{fmtSignedPct(r.open_spread_pct)}</span>
          <span>平：{fmtSignedPct(r.close_spread_pct)}</span>
          <Typography.Text type="secondary" style={{ fontSize: 11 }}>
            捕获：{fmtSignedPct(r.est_spread_capture_pct)}
          </Typography.Text>
        </Space>
      ),
    },
    {
      title: "峰值仓位",
      key: "notional",
      width: 108,
      render: (_, r) => (
        <Space direction="vertical" size={1} style={{ fontSize: 12, fontVariantNumeric: "tabular-nums" }}>
          <strong>{fmtUsdt(r.peak_notional_usdt)}</strong>
          {r.status === "OPEN" ? (
            <Typography.Text type="secondary" style={{ fontSize: 11 }}>
              当前 {fmtUsdt(r.last_notional_usdt)}
            </Typography.Text>
          ) : null}
        </Space>
      ),
    },
    {
      title: "估算盈亏",
      key: "pnl",
      width: 122,
      render: (_, r) => {
        const isRealized = r.status !== "OPEN" && r.close_realized_profit !== null;
        const pnlVal = r.est_pnl_usdt ?? (r.status === "OPEN" ? r.last_unrealized_usdt : null);
        const color =
          pnlVal === null
            ? undefined
            : pnlVal > 0
              ? "#10b981"
              : pnlVal < 0
                ? "#ef4444"
                : undefined;
        return (
          <Space direction="vertical" size={1} style={{ fontSize: 12, fontVariantNumeric: "tabular-nums" }}>
            <strong style={{ color }}>{fmtUsdt(pnlVal, true)}</strong>
            <Typography.Text type="secondary" style={{ fontSize: 10.5 }}>
              {isRealized ? "realized 差值" : r.status === "OPEN" ? "实时 unrealized" : "粘性 unrealized"}
            </Typography.Text>
          </Space>
        );
      },
    },
    {
      title: "策略",
      key: "strategy",
      width: 130,
      render: (_, r) =>
        r.open_signal_strategy ? (
          <Space direction="vertical" size={2}>
            <Tag color="geekblue" style={{ margin: 0, fontSize: 11 }}>
              {STRATEGY_LABEL[r.open_signal_strategy] ?? r.open_signal_strategy}
            </Tag>
            {r.open_signal_trigger_mode ? (
              <Typography.Text type="secondary" style={{ fontSize: 10.5 }}>
                {r.open_signal_trigger_mode}
              </Typography.Text>
            ) : null}
            {typeof r.open_snapshot_id === "number" && r.open_snapshot_id > 0 ? (
              <Tag style={{ margin: 0, fontSize: 10.5 }}>快照 #{r.open_snapshot_id}</Tag>
            ) : null}
          </Space>
        ) : (
          <Space direction="vertical" size={2}>
            <Typography.Text type="secondary" style={{ fontSize: 11.5 }}>
              手工 / 未匹配
            </Typography.Text>
            {typeof r.open_snapshot_id === "number" && r.open_snapshot_id > 0 ? (
              <Tag style={{ margin: 0, fontSize: 10.5 }}>快照 #{r.open_snapshot_id}</Tag>
            ) : null}
          </Space>
        ),
    },
  ];

  return (
    <Drawer
      open={open}
      onClose={onClose}
      width="min(1080px, 96vw)"
      title={
        <Space size={8} wrap>
          <span>Astro 实盘留档（只读）</span>
          <Tag color="blue" style={{ margin: 0 }}>在途 {data.open_count}</Tag>
          <Tag color="green" style={{ margin: 0 }}>已平 {data.closed_count}</Tag>
          <Tag color={data.disappeared_count > 0 ? "orange" : "default"} style={{ margin: 0 }}>
            删卡 {data.disappeared_count}
          </Tag>
          <Typography.Text type="secondary" style={{ fontSize: 12, fontWeight: 400 }}>
            匹配 {data.total} 轮
          </Typography.Text>
        </Space>
      }
      extra={
        <Button
          size="small"
          icon={<ReloadOutlined />}
          loading={loading}
          onClick={() => void loadJournal({ clearExpanded: true })}
        >
          刷新
        </Button>
      }
    >
      <Space direction="vertical" size={12} style={{ width: "100%" }}>
        <Space size={8} wrap style={{ width: "100%", justifyContent: "space-between" }}>
          <Space size={8} wrap>
            <Segmented
              size="small"
              aria-label="留档状态筛选"
              value={statusFilter}
              onChange={(v) => {
                setPage(1);
                setStatusFilter(v as JournalStatusFilter);
              }}
              options={[
                { value: "ALL", label: "全部" },
                { value: "OPEN", label: "在途" },
                { value: "CLOSED", label: "已平" },
                { value: "CLOSED_DISAPPEARED", label: "删卡" },
              ]}
            />
            <Input.Search
              size="small"
              allowClear
              style={{ width: 200 }}
              placeholder="搜币种（回车筛选）"
              aria-label="留档币种搜索"
              value={symbolInput}
              onChange={(e) => {
                const next = e.target.value;
                setSymbolInput(next);
                if (!next) {
                  setPage(1);
                  setAppliedSymbol("");
                }
              }}
              onSearch={handleApplySymbolSearch}
            />
            <Select
              size="small"
              allowClear
              placeholder="全部策略"
              aria-label="留档策略筛选"
              style={{ width: 150 }}
              value={strategyFilter}
              onChange={(v) => {
                setPage(1);
                setStrategyFilter(v);
              }}
              options={[
                { value: "SPREAD_REVERSION", label: "价差脉冲" },
                { value: "FUNDING_CARRY", label: "资费套利" },
                { value: "EVENT_DRIVEN", label: "事件驱动" },
                { value: "BASIS_FUNDING_CONFLUENCE", label: "双正共振" },
                { value: "INTERVAL_ACCEL_ARB", label: "周期加速" },
                { value: "INTERVAL_REVERT_ARB", label: "周期恢复" },
              ]}
            />
          </Space>
          <Typography.Text type="secondary" style={{ fontSize: 11.5 }}>
            仅打开时按需拉取，展开单轮按需加载成交时间轴与行情快照
          </Typography.Text>
        </Space>

        {errorMsg ? <Alert type="error" showIcon message={errorMsg} /> : null}

        <Table<AstroTradeRoundItem>
          size="small"
          rowKey={(r) => r.round_id}
          loading={loading}
          columns={columns}
          dataSource={data.items}
          scroll={{ x: 960 }}
          locale={{ emptyText: <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description="暂无符合条件的实盘留档记录" /> }}
          pagination={{
            current: page,
            pageSize: PAGE_SIZE,
            total: data.total,
            showSizeChanger: false,
            onChange: (nextPage) => setPage(nextPage),
          }}
          expandable={{
            expandedRowKeys: expandedKeys,
            onExpand: handleExpand,
            expandedRowRender: (record) => {
              const evs = eventsByRound[record.round_id];
              const evLoading = Boolean(eventsLoadingRound[record.round_id]);
              const evError = eventsErrorRound[record.round_id];
              return (
                <Space direction="vertical" size={10} style={{ width: "100%", paddingBlock: 4 }}>
                  <div style={{ display: "grid", gap: 6 }}>
                    {renderSnapshotBlock("开仓快照", record.open_snapshot)}
                    {renderSnapshotBlock("平仓快照", record.close_snapshot)}
                    {record.close_reason ? (
                      <Typography.Text type="secondary" style={{ fontSize: 12 }}>
                        结束原因：{record.close_reason}
                      </Typography.Text>
                    ) : null}
                  </div>
                  <div>
                    <Space size={8} style={{ marginBottom: 6 }}>
                      <Typography.Text strong style={{ fontSize: 12 }}>
                        成交时间轴（fill_events）
                      </Typography.Text>
                      {evError ? (
                        <Button
                          size="small"
                          onClick={() => void loadRoundEvents(record.round_id)}
                        >
                          重试
                        </Button>
                      ) : null}
                    </Space>
                    {evLoading ? (
                      <div style={{ padding: "8px 0" }}>
                        <Spin size="small" /> <Typography.Text type="secondary" style={{ fontSize: 12 }}>加载明细中…</Typography.Text>
                      </div>
                    ) : evError ? (
                      <Alert type="warning" showIcon message={evError} />
                    ) : !evs || evs.length === 0 ? (
                      <Typography.Text type="secondary" style={{ fontSize: 12 }}>
                        暂无成交明细事件
                      </Typography.Text>
                    ) : (
                      <Timeline items={evs.map(renderEventItem)} />
                    )}
                  </div>
                </Space>
              );
            },
          }}
        />
      </Space>
    </Drawer>
  );
}
