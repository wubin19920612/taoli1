import { Alert, Button, Card, Col, Descriptions, Empty, Row, Space, Table, Tag, Typography } from "antd";
import type { ColumnsType } from "antd/es/table";
import { useCallback, useEffect, useRef, useState } from "react";
import type { LiveAccount, LiveFlattenStatus, LiveGroup, LiveManualCloseResponse, LiveOpeningSkipReason, LivePeriod, LivePosition, LiveSummary, LiveTrade, ManualOpenStatusResponse } from "../api/liveExec";
import { isPageHidden } from "../utils/pageVisibility";
import { ProfitHistogram } from "./liveExec/ProfitHistogram";
import { useLiveExec } from "./liveExec/useLiveExec";
import { LiveExecAdmin } from "./liveExec/LiveExecAdmin";
import { LiveOpeningControl } from "./liveExec/LiveOpeningControl";
import { useLiveExecAdmin } from "./liveExec/useLiveExecAdmin";
import { LiveExternalPositions } from "./liveExec/LiveExternalPositions";
import { LiveExternalLiabilities } from "./liveExec/LiveExternalLiabilities";
import { LiveProgramRisk } from "./liveExec/LiveProgramRisk";
import { LiveTradingDesk, type DeskFeedback } from "./liveExec/LiveTradingDesk";
import { LiveManualCloseModal, type ManualCloseTarget } from "./liveExec/LiveManualCloseModal";
import { LiveManualOpenDrawer } from "./liveExec/LiveManualOpenDrawer";
import { PollingStatus, oldestHealth } from "./liveExec/PollingStatus";
import type { PollingHealth } from "./liveExec/usePollingHealth";
import "./liveExec/liveExec.css";
import { remotePositionView } from "./liveExec/remotePositionView";

const reasons: Record<string, string> = {
  converged: "收敛止盈", stop_loss: "止损", max_hold: "超时", pre_funding: "结算前平仓",
  stale: "行情中断", one_leg: "单腿处理", halt: "熔断", manual: "手动平仓", manual_close: "手动平仓",
  repair_failed: "残仓处理",
};
const states = { opening: "开仓中", open: "持仓中", closing: "平仓中", one_leg: "单腿处理中" };
const openingSkipReasons: { key: LiveOpeningSkipReason; label: string; explanation: string }[] = [
  { key: "book_skew", label: "盘口不同步", explanation: "两腿盘口时间差超过开仓允许范围。" },
  { key: "book_stale", label: "盘口陈旧", explanation: "盘口时间信息缺失、无效或已过期。" },
  { key: "funding_diff", label: "资金费率检查未通过", explanation: "资金费率数据无效，或归一化后的费率、费率差超限。" },
  { key: "baseline_not_flat", label: "基准不平坦", explanation: "历史基准偏移或波动过大，未通过平坦性检查。" },
  { key: "not_single_venue_outlier", label: "非单一交易所异常", explanation: "价格偏离未能归因于单一交易所，未通过异常模式检查。" },
  { key: "too_few_venues", label: "交易所数量不足", explanation: "有效且及时的参考交易所不足，无法判断单所异常。" },
  { key: "size_too_small", label: "定量不足", explanation: "按深度、OI 和剩余额度计算并取整后，未达到最小下单量或名义额。" },
  { key: "oi_missing", label: "缺少有效 OI", explanation: "两腿均缺少单位可核实且未过期的持仓量数据。" },
  { key: "mapping_ratio_mismatch", label: "映射价格比不符", explanation: "新鲜盘口价格比与已确认的代码倍率不符。" },
  { key: "volume_too_low", label: "成交额不足", explanation: "两腿成交额或满足门槛的有效交易所家数不足。" },
  { key: "volume_unknown", label: "成交额未知", explanation: "精确合约成交额缺失或已超过五分钟。" },
  { key: "category_unconfirmed", label: "类别未确认", explanation: "类别、股票标的市场或所选择尚未满足交易资格。" },
];
const failureLabels: Record<string, string> = {
  not_configured: "未配置", timeout: "请求超时", unreachable: "上游不可达", invalid_json: "数据格式异常",
  invalid_configuration: "配置无效", request_failed: "请求失败",
};
function failureLabel(reason: string): string {
  const status = /^upstream_http_(\d{3})$/.exec(reason);
  return failureLabels[reason] ?? (status ? `上游响应异常 ${status[1]}` : "上游服务异常");
}
const number = (value: number | null | undefined, digits = 2) =>
  value == null || !Number.isFinite(value) ? "—" : value.toFixed(digits);
const percentage = (value: number | null | undefined) => value == null ? "—" : `${number(value * 100, 1)}%`;
const feeRate = (value: number | null | undefined) => value == null ? "—" : `${number(value * 100, 4)}%`;
const price = (value: number | null | undefined) => value == null ? "—" : value.toLocaleString("zh-CN", { maximumSignificantDigits: 10 });
const side = (value: string | null) => value === "long" ? "多" : value === "short" ? "空" : "—";
const date = (value: string | null) => value && Number.isFinite(Date.parse(value)) ? new Date(value).toLocaleString("zh-CN", { hour12: false }) : "—";
function duration(seconds: number | null): string {
  if (seconds == null || !Number.isFinite(seconds)) return "—";
  const value = Math.max(0, Math.floor(seconds));
  return `${Math.floor(value / 3600)}时 ${Math.floor(value % 3600 / 60)}分 ${value % 60}秒`;
}
function countdown(value: string | null, now: number): string {
  if (!value || !Number.isFinite(Date.parse(value))) return "—";
  const seconds = (Date.parse(value) - now) / 1000;
  return seconds <= 0 ? "已到期" : duration(seconds);
}
function Profit({ usd, bps }: { usd: number | null; bps?: number | null }) {
  return <Typography.Text type={usd == null ? undefined : usd < 0 ? "danger" : "success"}>
    {number(usd)} USD{bps !== undefined && ` / ${number(bps)} bp`}
  </Typography.Text>;
}

function Period({ title, data }: { title: string; data: LivePeriod | null }) {
  return <Card size="small" title={title}>
    <Descriptions size="small" column={2}>
      <Descriptions.Item label={title === "今日" ? "今日净利润" : "累计净利润"}><Profit usd={data?.net_usd ?? null} /></Descriptions.Item>
      <Descriptions.Item label="手续费">{number(data?.fees_usd)} USD</Descriptions.Item>
      <Descriptions.Item label="资金费">{number(data?.funding_usd)} USD</Descriptions.Item>
      <Descriptions.Item label="笔数">{number(data?.trades, 0)}</Descriptions.Item>
      <Descriptions.Item label="胜率">{percentage(data?.trades ? (data.wins == null ? null : data.wins / data.trades) : null)}</Descriptions.Item>
      <Descriptions.Item label="亏损上限">{number(data?.daily_loss_limit_usd ?? data?.total_loss_limit_usd)} USD</Descriptions.Item>
    </Descriptions>
  </Card>;
}
function Account({ name, data }: { name: string; data: LiveAccount | null }) {
  return <Card size="small" title={`${name} 账户`} data-testid={`live-account-${name}`}>
    {!data ? <Empty description="暂无账户数据" /> : <>
      <Descriptions size="small" column={2}>
        <Descriptions.Item label="权益">{number(data.equity_usd)} USD</Descriptions.Item>
        <Descriptions.Item label="基线">{number(data.baseline_usd)} USD</Descriptions.Item>
        <Descriptions.Item label="较基线跌幅（整户观测）"><Typography.Text>{number(data.drop_usd)}</Typography.Text> USD</Descriptions.Item>
        <Descriptions.Item label="保证金倍数">{data.margin_multiple == null ? "无保证金占用" : `${number(data.margin_multiple)} 倍`}</Descriptions.Item>
      </Descriptions>
      {data.ok === false && <Tag color="red">账户异常</Tag>}
      {data.error && <Typography.Text type="danger">{data.error}</Typography.Text>}
    </>}
  </Card>;
}
function Summary({ data, flatten, hasAdminSession, refreshSummary, health, writesBlocked }: {
  health?: PollingHealth; writesBlocked: boolean; data: LiveSummary | null; flatten?: LiveFlattenStatus | null;
  hasAdminSession: boolean; refreshSummary: () => Promise<LiveSummary | null>;
}) {
  return <Card className="live-summary" title={<><span>执行汇总</span><PollingStatus health={health} /></>}>
    <LiveOpeningControl writesBlocked={writesBlocked} data={data} hasAdminSession={hasAdminSession} refreshSummary={refreshSummary} />
    {!data ? <Empty description="暂无汇总数据" /> : <Space direction="vertical" style={{ width: "100%" }}>
      <Space wrap>
        <Tag color={data.halted ? "red" : undefined}>{data.halted ? "熔断" : data.halted === false ? "未熔断" : "熔断状态未知"}{data.halt_reason ? `：${data.halt_reason}` : ""}</Tag>
        <Typography.Text type="secondary">数据时间：{date(data.generated_at)}</Typography.Text>
      </Space>
      <Row gutter={[12, 12]}>
        <Col xs={24} xl={12}><Period title="今日" data={data.today} /></Col>
        <Col xs={24} xl={12}><Period title="累计" data={data.total} /></Col>
      </Row>
      <Descriptions size="small" column={{ xs: 1, sm: 2, lg: 3 }}>
        <Descriptions.Item label="已开名义额">{number(data.caps?.total_open_usd)} / {number(data.caps?.total_max_usd)} USD</Descriptions.Item>
        <Descriptions.Item label="持仓对数">{number(data.caps?.open_pairs, 0)} / {number(data.caps?.max_pairs, 0)}</Descriptions.Item>
        <Descriptions.Item label="单腿名义额上限">{number(data.caps?.leg_max_usd)} USD</Descriptions.Item>
        <Descriptions.Item label="通道吃单费率">{feeRate(data.fees?.crossex_taker)} / {feeRate(data.fees?.bitget_taker)}（crossex / bitget）</Descriptions.Item>
        <Descriptions.Item label="基准预热完成数">{number(data.baseline_ready_pairs, 0)}</Descriptions.Item>
        <Descriptions.Item label="结构性拉黑数">{number(data.structural_spread_pairs, 0)}</Descriptions.Item>
        <Descriptions.Item label="冷却数">{number(data.cooldown_pairs, 0)}</Descriptions.Item>
        <Descriptions.Item label="当前配置版本">{number(data.config_version, 0)}</Descriptions.Item>
        <Descriptions.Item label="程序仓位已平">{flatten?.program_flat === true ? "是" : flatten?.program_flat === false ? "否" : "—"}</Descriptions.Item>
        <Descriptions.Item label="全账户已平">{flatten?.account_flat === true ? "是" : flatten?.account_flat === false ? "否" : "—"}</Descriptions.Item>
        <Descriptions.Item label="平仓核实时间">{flatten?.captured_at != null && Number.isFinite(flatten.captured_at)
          ? new Date(flatten.captured_at * 1000).toLocaleString("zh-CN", { hour12: false }) : "—"}</Descriptions.Item>
      </Descriptions>
      <Typography.Text type="secondary">平仓状态为上次核实结果；程序已平不代表全账户已平，也不代表当前允许开仓。</Typography.Text>
      <Typography.Text type="secondary">组合计数按基础币和无方向交易所组合去重；三项可能重叠，不表示可立即开仓。</Typography.Text>
      <Typography.Text type="secondary">汇总中的名义额及持仓对数上限为代码硬上限，当前可调参数见下方。整户权益仅作观测；出入金和外仓盈亏不计入默认程序损失判断。整户保证金覆盖门槛继续生效。</Typography.Text>
      <Card size="small" title="累计放弃开仓原因" style={{ width: "100%" }}>
        <Typography.Paragraph type="secondary">累计放弃机会数（含影子模式），跨日和重启保留；各原因自对应功能启用后开始计数，按机会去重，不回填升级前历史。多条件失败只计首先判定的原因。</Typography.Paragraph>
        <Descriptions size="small" column={{ xs: 1, md: 2, xl: 3 }}>
          {openingSkipReasons.map(({ key, label, explanation }) => <Descriptions.Item key={key} label={label}>
            <span>{number(data.opening_skip_counts?.[key], 0)}</span><br />
            <Typography.Text type="secondary">{explanation}</Typography.Text>
          </Descriptions.Item>)}
        </Descriptions>
      </Card>
      <Row gutter={[12, 12]}>
        <Col xs={24} xl={12}><Account name="crossex" data={data.accounts?.crossex ?? null} /></Col>
        <Col xs={24} xl={12}><Account name="bitget" data={data.accounts?.bitget ?? null} /></Col>
      </Row>
      <Typography.Text type={data.last_error ? "danger" : "secondary"}>最后一个错误：{data.last_error ?? "无"}</Typography.Text>
    </Space>}
  </Card>;
}

const tradeColumns: ColumnsType<LiveTrade> = [
  { title: "币种 / 交易对", key: "symbol", render: (_, row) => <><div>{row.symbol ?? "—"}</div><small>{row.pair ?? "—"}</small></> },
  { title: "开仓 / 平仓时间", key: "time", render: (_, row) => <><div>{date(row.opened_at)}</div><div>{date(row.closed_at)}</div></> },
  { title: "持有时长", dataIndex: "held_seconds", render: duration },
  { width: 360, title: "两腿均价（开 → 平）", key: "legs", render: (_, row) => row.legs?.map((leg, index) => <div key={index}>{leg.exchange ?? "—"} · {side(leg.side)} · {price(leg.qty)}：{price(leg.entry_vwap)} → {price(leg.exit_vwap)}</div>) ?? "—" },
  { title: "开仓价差（bp）", dataIndex: "entry_spread_bps", render: (v: number | null) => number(v) },
  { title: "开仓基准（bp）", dataIndex: "baseline_bps", render: (v: number | null | undefined) => number(v) },
  { title: "开仓超额价差（bp）", dataIndex: "excess_bps", render: (v: number | null | undefined) => number(v) },
  { title: "预估两小时资金费成本（bp）", dataIndex: "funding_cost_bps", render: (v: number | null | undefined) => number(v) },
  { title: "开仓盘口时间差（毫秒）", dataIndex: "open_book_skew_ms", render: (v: number | null | undefined) => number(v, 0) },
  { title: "平仓盘口时间差（毫秒）", dataIndex: "close_book_skew_ms", render: (v: number | null | undefined) => number(v, 0) },
  { title: "手续费（USD）", dataIndex: "fees_usd", render: (v: number | null) => number(v) },
  { title: "资金费（USD）", dataIndex: "funding_usd", render: (v: number | null) => number(v) },
  { title: "净利润", key: "net", render: (_, row) => <Profit usd={row.net_usd} bps={row.net_bps} /> },
  { title: "平仓原因", dataIndex: "exit_reason", render: (value: string | null) => value ? reasons[value] ?? "未知原因" : "—" },
  { title: "模拟净收益（bp）", key: "sim", render: (_, row) => number(row.sim?.net_bps) },
  { title: "滑点（bp）", dataIndex: "slippage_bps", render: (v: number | null) => number(v) },
  { title: "两腿发送 / 成交时间差（毫秒）", key: "gap", render: (_, row) => `${number(row.leg_send_gap_ms, 0)} / ${number(row.leg_fill_gap_ms, 0)}` },
  { title: "单腿事件", dataIndex: "one_leg_incident", render: (value: boolean | null) => value == null ? "—" : <Tag color={value ? "red" : undefined}>{value ? "有" : "无"}</Tag> },
];

function GroupTable({ title, rows, exitReason = false }: { title: string; rows: LiveGroup[] | null | undefined; exitReason?: boolean }) {
  const columns: ColumnsType<LiveGroup> = [
    { title: "分组", dataIndex: "key", render: (key: string | null) => key ? exitReason ? reasons[key] ?? "未知原因" : key : "—" },
    { title: "笔数", dataIndex: "n", render: (v: number | null) => number(v, 0) },
    { title: "净利润（USD）", dataIndex: "net_usd", render: (v: number | null) => number(v) },
    { title: "平均净收益（bp）", dataIndex: "mean_bps", render: (v: number | null) => number(v) },
    { title: "胜率", dataIndex: "win_rate", render: percentage },
  ];
  return <Card size="small" title={title}><Table tableLayout="fixed" size="small" rowKey={row => row.key ?? "unknown"} columns={columns}
    dataSource={rows ?? []} pagination={false} scroll={{ x: 500 }} locale={{ emptyText: "暂无分组统计" }} /></Card>;
}

export function LiveExecPage() {
  const { summary, positions, trades, stats, error, health, writesBlocked, loadingMore, canLoadMore, loadMore, refreshSummary, refreshPositions } = useLiveExec();
  const management = useLiveExecAdmin();
  const allWritesBlocked = writesBlocked || management.writesBlocked;
  // 操控台开/平仓严格绑定 6 项 5 秒实时安全源，避免被 30 秒慢历史/审计表（trades/stats/universe/mappings/audit）周期尾巴误锁
  const deskWritesBlocked = health.summary.unsafe
    || health.positions.unsafe
    || management.health["external-positions"].unsafe
    || management.health["remote-positions"].unsafe
    || management.health["external-liabilities"].unsafe
    || management.health.session.unsafe
    || !management.hasAdminSession;
  // 打开手动开仓抽屉本身为只读操作，真正预检与发单由东京引擎实时强校验，故仅依赖 summary/positions/session 轻门禁
  const openWritesBlocked = health.summary.unsafe
    || health.positions.unsafe
    || management.health.session.unsafe
    || !management.hasAdminSession;
  const [now, setNow] = useState(Date.now);
  const [closeTarget, setCloseTarget] = useState<ManualCloseTarget | null>(null);
  const [manualOpenVisible, setManualOpenVisible] = useState(false);
  const [deskFeedback, setDeskFeedback] = useState<DeskFeedback | null>(null);
  const followUpTimerRef = useRef<number | null>(null);
  const mountedRef = useRef(true);
  const remote = management.data["remote-positions"];
  const external = remotePositionView(remote, management.data["external-positions"], now);
  const closeDisabled = deskWritesBlocked || !management.hasAdminSession || summary?.halted === true || summary?.mode !== "live";
  const globalPaused = summary?.opening_paused === true || (summary?.opening_paused == null && summary?.stop_file === true);
  const openDisabled = openWritesBlocked
    || !management.hasAdminSession
    || summary?.halted === true
    || (summary?.mode !== "live" && summary?.mode !== "shadow")
    || globalPaused
    || summary?.manual_open_enabled === false;
  const openDisabledReason = !management.hasAdminSession
    ? "管理员会话未验证，无法发起手动开仓"
    : summary?.halted === true
      ? "实盘引擎已熔断停机"
      : globalPaused
        ? "全局开仓已暂停（STOP 生效），请先恢复或改用仅暂停自动策略"
        : summary?.manual_open_enabled === false
          ? "服务端手动开仓总闸未开启"
          : openWritesBlocked
            ? "等待最新安全快照就绪"
            : "等待执行模式就绪";
  useEffect(() => {
    mountedRef.current = true;
    const timer = window.setInterval(() => { if (!isPageHidden()) setNow(Date.now()); }, 1000);
    return () => {
      mountedRef.current = false;
      window.clearInterval(timer);
      if (followUpTimerRef.current !== null) {
        window.clearTimeout(followUpTimerRef.current);
        followUpTimerRef.current = null;
      }
    };
  }, []);
  const handleManualRefresh = useCallback(() => {
    void refreshPositions();
    void management.refresh(true);
  }, [refreshPositions, management.refresh]);
  const handleRequestClose = useCallback((position: LivePosition, preferDustApi: boolean) => {
    setDeskFeedback(null);
    setCloseTarget({ position, preferDustApi });
  }, []);
  const handleRefreshCloseTarget = useCallback((nextPosition: LivePosition | null) => {
    if (!mountedRef.current) return;
    setCloseTarget(prev => (prev && nextPosition ? { ...prev, position: nextPosition } : null));
  }, []);
  const handleCloseAccepted = useCallback((res: LiveManualCloseResponse, position: LivePosition) => {
    if (!mountedRef.current) return;
    setCloseTarget(null);
    const shortReq = res.request_id ? `（单号 ${res.request_id.slice(0, 8)}）` : "";
    const modeNote = res.allow_close_position_api ? " · 含 CrossEx 残仓授权" : "";
    setDeskFeedback({
      type: res.idempotent ? "info" : "success",
      message: res.idempotent
        ? `${position.symbol ?? position.id} 已有平仓指令待执行${shortReq}，正在刷新持仓`
        : `已受理 ${position.symbol ?? position.id} 整对手动平仓${shortReq}${modeNote}，待协调器执行`,
    });
    void refreshPositions();
    void management.refresh(true);
    if (followUpTimerRef.current !== null) window.clearTimeout(followUpTimerRef.current);
    followUpTimerRef.current = window.setTimeout(() => {
      followUpTimerRef.current = null;
      if (mountedRef.current && !isPageHidden()) {
        void refreshPositions();
        void management.refresh(false, ["external-positions", "remote-positions", "external-liabilities"]);
      }
    }, 2500);
  }, [refreshPositions, management.refresh]);
  const handleManualOpenTerminal = useCallback((st: ManualOpenStatusResponse) => {
    if (!mountedRef.current) return;
    if (st.state === "OPENED") {
      setDeskFeedback({
        type: "success",
        message: `手动双腿开仓已入账${st.pair_id ? `（${st.pair_id.slice(0, 8)}）` : ""}，正在刷新最新持仓`,
      });
    } else if (st.state === "RECOVERED_FLAT" || st.requires_attention) {
      setDeskFeedback({
        type: "warning",
        message: st.requires_attention
          ? `手动开仓进入人工关注状态（${st.client_request_id.slice(0, 8)}），请核对持仓与远端仓位`
          : `手动开仓单腿已自动减仓归零（${st.client_request_id.slice(0, 8)}），已刷新持仓`,
      });
    }
    void refreshPositions();
    void management.refresh(true);
    if (followUpTimerRef.current !== null) window.clearTimeout(followUpTimerRef.current);
    followUpTimerRef.current = window.setTimeout(() => {
      followUpTimerRef.current = null;
      if (mountedRef.current && !isPageHidden()) {
        void refreshPositions();
        void management.refresh(false, ["external-positions", "remote-positions", "external-liabilities"]);
      }
    }, 2500);
  }, [refreshPositions, management.refresh]);
  const positionColumns: ColumnsType<LivePosition> = [
    {
      title: "币种", dataIndex: "symbol",
      render: (value: string | null, row) => (
        <Space size={4}>
          <span>{value ?? "—"}</span>
          {row.origin === "manual" && <Tag color="purple">手动</Tag>}
        </Space>
      ),
    },
    { width: 440, title: "两腿（交易所 / 通道 / 方向 / 数量 / 开仓价 / 标记价）", key: "legs", render: (_, row) => row.legs?.map((leg, index) => <div key={index}>{leg.exchange ?? "—"} / {leg.route ?? "—"} / {side(leg.side)} / {price(leg.qty)} / {price(leg.entry_price)} / {price(leg.mark_price)}</div>) ?? "—" },
    { title: "开仓 / 当前价差（bp）", key: "spread", render: (_, row) => `${number(row.entry_spread_bps)} / ${number(row.current_spread_bps)}` },
    { title: "开仓基准（bp）", dataIndex: "baseline_bps", render: (v: number | null | undefined) => number(v) },
    { title: "开仓超额价差（bp）", dataIndex: "excess_bps", render: (v: number | null | undefined) => number(v) },
    { title: "预估两小时资金费成本（bp）", dataIndex: "funding_cost_bps", render: (v: number | null | undefined) => number(v) },
    { title: "开仓盘口时间差（毫秒）", dataIndex: "open_book_skew_ms", render: (v: number | null | undefined) => number(v, 0) },
    { title: "平仓盘口时间差（毫秒）", dataIndex: "close_book_skew_ms", render: (v: number | null | undefined) => number(v, 0) },
    { title: "浮动盈亏", key: "pnl", render: (_, row) => <Profit usd={row.unrealized_usd} bps={row.unrealized_bps} /> },
    { width: 180, title: "已持有时长", key: "held", render: (_, row) => duration(row.opened_at && Number.isFinite(Date.parse(row.opened_at)) ? (now - Date.parse(row.opened_at)) / 1000 : row.held_seconds) },
    { width: 180, title: "距资金费结算", key: "funding", render: (_, row) => countdown(row.next_funding_at, now) },
    { title: "距止损（bp）", dataIndex: "stop_distance_bps", render: (v: number | null) => number(v) },
    { width: 180, title: "距最长持仓到期", key: "expiry", render: (_, row) => countdown(row.max_hold_at, now) },
    { title: "状态", dataIndex: "status", render: (value: LivePosition["status"]) => value ? <Tag color={value === "one_leg" ? "red" : "blue"}>{states[value] ?? "未知状态"}</Tag> : "—" },
    {
      title: "操作", key: "actions", width: 136, fixed: "right",
      render: (_, row) => {
        const hasCross = Boolean(row.legs?.some(l => l.route === "crossex"));
        return (
          <div className="live-table-actions">
            <button
              type="button"
              className="desk-pill-btn desk-pill-close"
              disabled={closeDisabled}
              onClick={() => handleRequestClose(row, false)}
            >
              平仓
            </button>
            {hasCross && (
              <button
                type="button"
                className="desk-pill-btn desk-pill-dust"
                disabled={closeDisabled}
                onClick={() => handleRequestClose(row, true)}
              >
                平仓·清残
              </button>
            )}
          </div>
        );
      },
    },
  ];
  const vs = stats?.vs_sim;
  return <Space className="live-exec-page" direction="vertical" size="middle" style={{ width: "100%", padding: 16 }}>
    <Typography.Title level={3}>实盘</Typography.Title>
    <div className="live-notice-slot">{error && <Alert type="warning" showIcon message={`实盘服务未连接（${failureLabel(error)}）`} />}</div>
    <LiveTradingDesk
      summary={summary}
      positions={positions}
      remoteRows={external.rows}
      remoteFresh={external.fresh}
      writesBlocked={deskWritesBlocked}
      openWritesBlocked={openWritesBlocked}
      hasAdminSession={management.hasAdminSession}
      feedback={deskFeedback}
      onDismissFeedback={() => setDeskFeedback(null)}
      onRequestClose={handleRequestClose}
      onRequestManualOpen={() => { setDeskFeedback(null); setManualOpenVisible(true); }}
      onManualRefresh={handleManualRefresh}
    />
    <LiveManualOpenDrawer
      open={manualOpenVisible}
      disabled={openDisabled}
      disabledReason={openDisabledReason}
      summary={summary}
      positions={positions}
      onClose={() => setManualOpenVisible(false)}
      onTerminalRefresh={handleManualOpenTerminal}
    />
    <LiveManualCloseModal
      target={closeTarget}
      disabled={closeDisabled}
      preflightClose={refreshPositions}
      onRefreshTarget={handleRefreshCloseTarget}
      onCancel={() => setCloseTarget(null)}
      onAccepted={handleCloseAccepted}
      onConflictRefresh={handleManualRefresh}
    />
    <Summary health={health.summary} writesBlocked={allWritesBlocked} data={summary} flatten={management.data["external-positions"]?.flatten_status}
      hasAdminSession={management.hasAdminSession} refreshSummary={refreshSummary} />
    <LiveProgramRisk health={oldestHealth(health.summary, management.health["external-positions"], management.health["remote-positions"])} summary={summary} registry={management.data["external-positions"]} snapshot={remote} now={now} />
    <LiveExternalPositions health={oldestHealth(management.health["external-positions"], management.health["remote-positions"])} writesBlocked={allWritesBlocked} registry={management.data["external-positions"]} rows={external.rows}
      snapshot={remote} now={now} cancellable={external.cancellable}
      error={management.errors["external-positions"]}
      remoteError={management.errors["remote-positions"]}
      refresh={() => management.refresh(true)} />
    <LiveExternalLiabilities health={management.health["external-liabilities"]} writesBlocked={allWritesBlocked} registry={management.data["external-liabilities"]} summary={summary}
      error={management.errors["external-liabilities"]} hasAdminSession={management.hasAdminSession}
      refresh={() => management.refresh(true)} />
    <Typography.Paragraph type="secondary">基准、超额价差和预估两小时资金费成本均为开仓复核快照；开仓超额价差尚未扣除费用，预估成本不等于实际已付资金费。盘口时间差不代表订单发送或成交时间差；平仓盘口时间差可能远超 300 毫秒。历史快照缺失时显示“—”。</Typography.Paragraph>
    <Card title={<><span>当前持仓</span><PollingStatus health={health.positions} /></>}><Table tableLayout="fixed" rowKey="id" size="small" columns={positionColumns} dataSource={positions}
      pagination={false} scroll={{ x: 2800 }} locale={{ emptyText: "暂无当前持仓" }} /></Card>
    <Card title={<><span>已平仓记录</span><PollingStatus health={health.trades} /></>}>
      <Table tableLayout="fixed" rowKey="id" size="small" columns={tradeColumns} dataSource={trades}
        pagination={false} scroll={{ x: 3400 }} locale={{ emptyText: "暂无已平仓记录" }} />
      <Button style={{ marginTop: 12 }} disabled={!canLoadMore} loading={loadingMore} onClick={loadMore}>加载更多</Button>
    </Card>
    <Card title={<><span>{`利润分布（近 ${stats?.days ?? "—"} 天，共 ${stats?.n ?? "—"} 笔）`}</span><PollingStatus health={health.stats} /></>}>
      <Row gutter={[16, 16]}>
        <Col xs={24} xl={10}><Typography.Text>净收益（bp） / 笔数</Typography.Text><ProfitHistogram bins={stats?.histogram} /></Col>
        <Col xs={24} xl={14}><Row gutter={[12, 12]}>
          <Col xs={24} lg={12}><GroupTable title="按币种" rows={stats?.by_symbol} /></Col>
          <Col xs={24} lg={12}><GroupTable title="按交易对" rows={stats?.by_pair} /></Col>
          <Col xs={24} lg={12}><GroupTable title="按平仓原因" rows={stats?.by_exit_reason} exitReason /></Col>
          <Col xs={24} lg={12}><GroupTable title="按开仓价差" rows={stats?.by_spread_tier} /></Col>
        </Row></Col>
      </Row>
    </Card>
    <Card title={<><span>实盘与模拟对比</span><PollingStatus health={health.stats} /></>}>{!vs ? <Empty description="暂无模拟对比数据" /> : <Descriptions column={{ xs: 1, md: 2, xl: 3 }}>
      <Descriptions.Item label="对比笔数">{number(vs.n, 0)}</Descriptions.Item>
      <Descriptions.Item label="滑点中位数">{number(vs.slippage_bps_p50)} bp</Descriptions.Item>
      <Descriptions.Item label="滑点第 90 百分位">{number(vs.slippage_bps_p90)} bp</Descriptions.Item>
      <Descriptions.Item label="两腿成交间隔中位数">{number(vs.leg_fill_gap_ms_p50, 0)} 毫秒</Descriptions.Item>
      <Descriptions.Item label="两腿成交间隔第 90 百分位">{number(vs.leg_fill_gap_ms_p90, 0)} 毫秒</Descriptions.Item>
      <Descriptions.Item label="单腿事件率">{percentage(vs.one_leg_rate)}</Descriptions.Item>
    </Descriptions>}</Card>
    <LiveExecAdmin writesBlocked={allWritesBlocked} management={management} />
  </Space>;
}
