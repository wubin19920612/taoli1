import { Alert, Button, Checkbox, Drawer, Input, Radio, Space, Spin, Tag, Tooltip, Typography } from "antd";
import type { KeyboardEvent } from "react";
import {
  manualOpenErrorText,
  type LivePosition,
  type LiveSummary,
  type ManualOpenCandidateItem,
  type ManualOpenState,
  type ManualOpenStatusResponse,
} from "../../api/liveExec";
import { useManualOpen } from "./useManualOpen";

const ACK_LABELS: Record<string, string> = {
  oi_missing: "已知悉部分合约缺少实时持仓量（OI）数据，仍按当前预检继续开仓",
  volume_too_low: "已知悉部分合约 24h 成交额低于自动策略门槛，仍按当前预检继续开仓",
};

const STATE_META: Record<ManualOpenState, { label: string; tone: "info" | "success" | "warning" | "error" }> = {
  PREFLIGHTING: { label: "预检计算中", tone: "info" },
  READY: { label: "预检就绪 · 待确认", tone: "info" },
  ACCEPTED: { label: "已受理 · 排队执行", tone: "info" },
  DISPATCHING: { label: "协调器准备发单", tone: "info" },
  EXECUTING: { label: "双腿 IOC 并发执行中", tone: "info" },
  VERIFYING: { label: "已成交 · 核实远端持仓中", tone: "warning" },
  RECOVERING: { label: "单腿/异常 · 自动恢复减仓中", tone: "warning" },
  OPENED: { label: "双腿开仓已核实入账", tone: "success" },
  RECOVERED_FLAT: { label: "已自动减仓归零（未留持仓）", tone: "warning" },
  NO_FILL: { label: "双腿均未成交（零持仓）", tone: "info" },
  REJECTED: { label: "发单前风控拦截（未发单）", tone: "error" },
  EXPIRED: { label: "已过期作废（未发单）", tone: "warning" },
  ATTENTION: { label: "需人工关注 · 持续恢复与查账中", tone: "error" },
};

function fmtStr(v: string | number | null | undefined, suffix = ""): string {
  if (v == null || v === "") return "—";
  return `${v}${suffix}`;
}

function fmtFundingCountdown(nextMs: number | null | undefined, serverMs: number | null | undefined): string {
  if (nextMs == null || serverMs == null) return "—";
  const sec = Math.max(0, Math.floor((nextMs - serverMs) / 1000));
  const h = Math.floor(sec / 3600);
  const m = Math.floor((sec % 3600) / 60);
  return h > 0 ? `${h}h${m}m` : `${m}m${sec % 60}s`;
}

function isMultiplierNonOne(mult: string | undefined): boolean {
  if (!mult) return false;
  const n = Number(mult);
  return Number.isFinite(n) && n !== 1;
}

function activeBasesSet(positions: LivePosition[]): Set<string> {
  const out = new Set<string>();
  for (const pos of positions) {
    if (pos.symbol) out.add(pos.symbol.toUpperCase());
  }
  return out;
}

function candidateTitle(item: ManualOpenCandidateItem): string {
  return `${item.canonical_base} · 多 ${item.buy_leg.exchange.toUpperCase()} / 空 ${item.sell_leg.exchange.toUpperCase()}`;
}

export function LiveManualOpenDrawer({
  open,
  disabled,
  disabledReason,
  summary,
  positions,
  onClose,
  onTerminalRefresh,
}: {
  open: boolean;
  disabled: boolean;
  disabledReason: string;
  summary: LiveSummary | null;
  positions: LivePosition[];
  onClose: () => void;
  onTerminalRefresh: (status: ManualOpenStatusResponse) => void;
}) {
  const mo = useManualOpen({ open, disabled, onTerminalRefresh });
  const occupiedBases = activeBasesSet(positions);

  const filteredItems = (mo.candidates?.items ?? []).filter(item => {
    const q = mo.searchQuery.trim().toUpperCase();
    if (!q) return true;
    return item.canonical_base.toUpperCase().includes(q)
      || item.buy_leg.exchange.toUpperCase().includes(q)
      || item.sell_leg.exchange.toUpperCase().includes(q)
      || item.pair_ref.toUpperCase().includes(q);
  });

  const requiredAcks = mo.status?.required_acks ?? [];
  const allAcksChecked = requiredAcks.every(key =>
    (key === "oi_missing" && mo.acks.oi_missing === true)
    || (key === "volume_too_low" && mo.acks.volume_too_low === true),
  );
  const preview = mo.status?.preview ?? null;
  const submitBlocked = disabled
    || mo.phase !== "review"
    || !preview
    || mo.remainingMs <= 0
    || !allAcksChecked
    || (mo.candidates?.submission_enabled === false);

  const blockEnterSubmit = (e: KeyboardEvent<HTMLDivElement>) => {
    // 非编辑态（复核/提交/504核实）一律禁止 Enter 误触发真钱提交
    if (e.key === "Enter" && mo.phase !== "edit" && mo.phase !== "preflighting") {
      e.preventDefault();
    }
  };

  // 允许随时关闭抽屉以便操作同页应急平仓；在途单号保留于 sessionStorage，重开抽屉可自动恢复追踪
  const canCloseDrawer = true;
  const reasonCount = Array.from(mo.draft.reason).length;
  const dualNotionalPreview = mo.draft.sizeKind === "notional_usdt" && Number.isFinite(Number(mo.draft.sizeValue)) && Number(mo.draft.sizeValue) > 0
    ? (Number(mo.draft.sizeValue) * 2).toFixed(2)
    : null;

  return (
    <Drawer
      open={open}
      onClose={() => { if (canCloseDrawer) onClose(); }}
      width={520}
      destroyOnClose={false}
      closable={canCloseDrawer}
      maskClosable={canCloseDrawer}
      keyboard={canCloseDrawer}
      className="live-manual-open-drawer"
      title={
        <div className="mo-drawer-title">
          <span>手动双腿开仓</span>
          <Tag color={summary?.manual_open_mode === "shadow" ? "blue" : summary?.mode === "live" ? "volcano" : "default"}>
            {summary?.manual_open_mode === "shadow" ? "影子演练" : summary?.mode === "live" ? "实盘 IOC" : "模式未就绪"}
          </Tag>
          {mo.candidates?.auto_opening_paused && <Tag color="orange">自动已暂停</Tag>}
        </div>
      }
      extra={
        <button
          type="button"
          className="desk-head-btn"
          disabled={mo.candidatesLoading || mo.phase === "submitting"}
          onClick={() => void mo.loadCandidates()}
        >
          刷新目录
        </button>
      }
    >
      <div className="mo-body" onKeyDown={blockEnterSubmit} data-testid="live-manual-open-drawer">
        {disabled && (
          <Alert type="warning" showIcon message={disabledReason || "当前写操作不可用，无法发起预检或提交"} />
        )}
        {mo.otherTabActiveId && mo.otherTabActiveId !== mo.requestId && (
          <Alert
            type="warning"
            showIcon
            message={`另一浏览器标签页存在在途手动开仓（${mo.otherTabActiveId.slice(0, 8)}），请勿重复开仓`}
          />
        )}
        {mo.candidates?.blocking_codes && mo.candidates.blocking_codes.length > 0 && (
          <Alert
            type="error"
            showIcon
            message="系统门禁拦截"
            description={mo.candidates.blocking_codes.map(code => manualOpenErrorText(code)).join("；")}
          />
        )}

        {/* 顶部共享硬顶额度条 */}
        {mo.candidates?.caps && (
          <div className="mo-caps-strip">
            <span>单腿硬顶 <strong>{mo.candidates.caps.effective_leg_cap_usd} U</strong></span>
            <span className="desk-sep">·</span>
            <span>剩余总敞口 <strong>{mo.candidates.caps.remaining_total_usd} / {mo.candidates.caps.effective_total_cap_usd} U</strong></span>
            <span className="desk-sep">·</span>
            <span>持仓 <strong>{mo.candidates.caps.open_pairs}/{mo.candidates.caps.effective_max_pairs}</strong>（手动≤{mo.candidates.caps.manual_max_open_pairs}）</span>
          </div>
        )}

        {/* 阶段 1：选腿与参数表单 */}
        {(mo.phase === "edit" || mo.phase === "preflighting") && (
          <div className="mo-section">
            <div className="mo-field-head">
              <Typography.Text strong>1. 选择标的与有向双腿</Typography.Text>
              <Typography.Text type="secondary" style={{ fontSize: 12 }}>
                仅展示已确认映射与可用路由
              </Typography.Text>
            </div>
            <Input
              aria-label="搜索开仓标的"
              placeholder="按币种或交易所筛选（如 BTC / BINANCE / HYPERLIQUID）"
              value={mo.searchQuery}
              disabled={mo.phase === "preflighting"}
              onChange={e => mo.setSearchQuery(e.target.value)}
            />
            {mo.candidatesError && <Alert type="error" showIcon message={mo.candidatesError} />}
            <div className="mo-candidate-list" role="listbox" aria-label="可开标的列表">
              {mo.candidatesLoading && !mo.candidates && (
                <div className="mo-loading-row"><Spin size="small" /> <span>加载实时候选目录...</span></div>
              )}
              {!mo.candidatesLoading && filteredItems.length === 0 && (
                <div className="mo-empty-hint">暂无匹配的可开双腿标的</div>
              )}
              {filteredItems.map(item => {
                const selected = item.pair_ref === mo.draft.pair_ref;
                const baseBusy = occupiedBases.has(item.canonical_base.toUpperCase());
                const multTag = isMultiplierNonOne(item.buy_leg.quantity_multiplier)
                  ? `买×${item.buy_leg.quantity_multiplier}`
                  : isMultiplierNonOne(item.sell_leg.quantity_multiplier)
                    ? `卖×${item.sell_leg.quantity_multiplier}`
                    : null;
                const hasUsdc = item.buy_leg.quote !== "USDT" || item.sell_leg.quote !== "USDT";
                const hasLighter = item.buy_leg.exchange === "lighter" || item.sell_leg.exchange === "lighter";
                const hasHl = item.buy_leg.exchange === "hyperliquid" || item.sell_leg.exchange === "hyperliquid";
                const itemDisabled = Boolean(item.disabled_reason);
                return (
                  <Tooltip key={item.pair_ref} title={item.disabled_reason ? manualOpenErrorText(item.disabled_reason) : ""}>
                    <button
                      type="button"
                      role="option"
                      aria-selected={selected}
                      disabled={mo.phase === "preflighting" || itemDisabled}
                      className={`mo-candidate-row ${selected ? "is-selected" : ""} ${itemDisabled ? "is-disabled" : ""}`}
                      onClick={() => mo.updateDraft({ pair_ref: item.pair_ref })}
                    >
                      <div className="mo-cand-main">
                        <span className="mo-cand-base">{item.canonical_base}</span>
                        <span className="desk-badge desk-badge-long">多</span>
                        <span className="mo-cand-venue">{item.buy_leg.exchange.toUpperCase()}</span>
                        <span className="desk-sep">/</span>
                        <span className="desk-badge desk-badge-short">空</span>
                        <span className="mo-cand-venue">{item.sell_leg.exchange.toUpperCase()}</span>
                      </div>
                      <div className="mo-cand-tags">
                        {baseBusy && <span className="mo-micro-tag is-danger">同币持仓</span>}
                        {multTag && <span className="mo-micro-tag is-warn">{multTag}</span>}
                        {hasUsdc && <span className="mo-micro-tag is-info">USDC</span>}
                        {hasLighter && (
                          <span className={`mo-micro-tag ${(item.buy_leg.exchange === "lighter" ? item.buy_leg.ws_ready : item.sell_leg.ws_ready) ? "is-ok" : "is-danger"}`}>
                            Lighter WS
                          </span>
                        )}
                        {hasHl && <span className="mo-micro-tag is-info">HL Grid</span>}
                      </div>
                    </button>
                  </Tooltip>
                );
              })}
            </div>

            {mo.selectedCandidate && (
              <div className="mo-selected-meta">
                <span>步长：买 {mo.selectedCandidate.buy_leg.qty_step} / 卖 {mo.selectedCandidate.sell_leg.qty_step}</span>
                <span>最小名义：{mo.selectedCandidate.buy_leg.min_notional} / {mo.selectedCandidate.sell_leg.min_notional}</span>
              </div>
            )}

            <div className="mo-field-head" style={{ marginTop: 8 }}>
              <Typography.Text strong>2. 开仓规模与价格保护（双腿 IOC）</Typography.Text>
            </div>
            <div className="mo-size-row">
              <Radio.Group
                size="small"
                value={mo.draft.sizeKind}
                disabled={mo.phase === "preflighting"}
                onChange={e => mo.updateDraft({ sizeKind: e.target.value })}
                optionType="button"
                options={[
                  { label: "每腿金额 (USDT)", value: "notional_usdt" },
                  { label: "共同基础币数量", value: "common_base_qty" },
                ]}
              />
              {dualNotionalPreview && (
                <span className="mo-dual-hint">双腿合计约 {dualNotionalPreview} U</span>
              )}
            </div>
            <Input
              aria-label="开仓规模"
              value={mo.draft.sizeValue}
              disabled={mo.phase === "preflighting"}
              placeholder={mo.draft.sizeKind === "notional_usdt" ? "输入每腿 USDT 上限（如 10）" : "输入共同基础币数量（须为共同步长整数倍）"}
              onChange={e => mo.updateDraft({ sizeValue: e.target.value })}
            />

            <div className="mo-two-col">
              <div>
                <div className="mo-label">最大滑点保护 (bp, 1–30)</div>
                <Input
                  aria-label="最大滑点保护"
                  value={mo.draft.maxSlippageBps}
                  disabled={mo.phase === "preflighting"}
                  onChange={e => mo.updateDraft({ maxSlippageBps: e.target.value })}
                />
              </div>
              <div>
                <div className="mo-label">最小净价差地板 (bp, ≥0)</div>
                <Input
                  aria-label="最小净价差保护"
                  value={mo.draft.minNetSpreadBps}
                  disabled={mo.phase === "preflighting"}
                  onChange={e => mo.updateDraft({ minNetSpreadBps: e.target.value })}
                />
              </div>
            </div>

            <div>
              <div className="mo-field-head">
                <span className="mo-label">开仓原因（脱敏留痕，1–200 可见字符）</span>
                <span className="mo-label">{reasonCount} / 200</span>
              </div>
              <Input
                aria-label="开仓原因"
                value={mo.draft.reason}
                disabled={mo.phase === "preflighting"}
                onChange={e => mo.updateDraft({ reason: e.target.value })}
              />
            </div>

            {mo.error && <Alert type="error" showIcon message={mo.error} />}
            {mo.blockingCodes.length > 0 && (
              <div className="mo-block-list">
                {mo.blockingCodes.map(c => <Tag key={c} color="red">{manualOpenErrorText(c)}</Tag>)}
              </div>
            )}

            <div className="mo-actions">
              <Button
                type="primary"
                block
                loading={mo.phase === "preflighting"}
                disabled={disabled || !mo.selectedCandidate || Boolean(mo.selectedCandidate.disabled_reason)}
                onClick={() => void mo.runPreflight()}
              >
                {mo.phase === "preflighting" ? "正在拉取实时双腿盘口与保证金试算..." : "执行实时预检（Preflight）"}
              </Button>
            </div>
          </div>
        )}

        {/* 过期但无 preview 时的兜底重检操作区 */}
        {mo.phase === "expired" && !preview && (
          <div className="mo-section">
            <Alert type="warning" showIcon message={mo.error ?? "预检报价已过期，请重新预检"} />
            <div className="mo-actions-row">
              <Button onClick={mo.resetToEdit}>返回修改</Button>
              <Button type="primary" disabled={disabled} onClick={() => void mo.runPreflight()}>重新预检</Button>
            </div>
          </div>
        )}

        {/* 阶段 2：抽屉内锁定复核确认态（不叠弹窗） */}
        {(mo.phase === "review" || mo.phase === "expired" || mo.phase === "submitting") && preview && (
          <div className="mo-section" data-testid="mo-review-panel">
            <div className="mo-review-header">
              <span className="mo-review-title">
                {mo.selectedCandidate ? candidateTitle(mo.selectedCandidate) : mo.draft.pair_ref}
              </span>
              <span className={`mo-ttl-pill ${mo.phase === "expired" || mo.remainingMs <= 2000 ? "is-hot" : ""}`}>
                {mo.phase === "expired" ? "已过期" : `报价有效 ${(mo.remainingMs / 1000).toFixed(1)}s`}
              </span>
            </div>

            {/* 双腿实时盘口与冻结限价明细 */}
            <div className="mo-legs-card">
              {preview.legs.map((leg, idx) => {
                const isBuy = leg.side === "buy" || leg.side === "long";
                return (
                  <div key={idx} className="mo-leg-detail">
                    <div className="mo-leg-top">
                      <span className={`desk-badge ${isBuy ? "desk-badge-long" : "desk-badge-short"}`}>{isBuy ? "多" : "空"}</span>
                      <strong className="mo-mono">{(leg.exchange ?? leg.market_key).toUpperCase()}</strong>
                      {leg.raw_symbol && <span className="live-close-leg-raw">{leg.raw_symbol}</span>}
                      <span className="mo-micro-tag is-info">{leg.book_source.toUpperCase()} {leg.book_age_ms != null ? `${leg.book_age_ms}ms` : ""}</span>
                      <span className="mo-leg-notional mo-mono">{fmtStr(leg.notional_usd, " U")}</span>
                    </div>
                    <div className="mo-leg-grid mo-mono">
                      <span>原生量 {fmtStr(leg.native_qty)}{isMultiplierNonOne(leg.quantity_multiplier) ? ` (×${leg.quantity_multiplier})` : ""}</span>
                      <span>预估 VWAP {fmtStr(leg.vwap)}</span>
                      <span>冻结限价 <strong>{fmtStr(leg.limit_price)}</strong></span>
                      <span>滑点 {fmtStr(leg.slippage_bps, "bp")}</span>
                      <span>限价深度 {fmtStr(leg.depth_usd_within_limit, " U")}</span>
                      <span>预估费 {fmtStr(leg.fee_usd, " U")}</span>
                      <span>杠杆 {fmtStr(leg.leverage, "x")} ({leg.leverage_status})</span>
                      <span>资金费 {fmtStr(leg.funding_rate)}{leg.funding_interval_s ? ` (${Math.round(leg.funding_interval_s / 3600)}h)` : ""} / {fmtFundingCountdown(leg.next_funding_at_ms, mo.status?.server_time_ms)}</span>
                      <span>OI {fmtStr(leg.oi_usd, " U")}</span>
                      <span>24h量 {fmtStr(leg.turnover_24h_usd, " U")}</span>
                    </div>
                  </div>
                );
              })}
            </div>

            {/* 净价差双约束与保证金测算 */}
            <div className="mo-pricing-grid mo-mono">
              <div><span>VWAP 净价差</span><strong className={Number(preview.pricing.net_vwap_bps) >= 0 ? "desk-pos" : "desk-neg"}>{preview.pricing.net_vwap_bps} bp</strong></div>
              <div><span>限价最坏净差</span><strong className={Number(preview.pricing.net_limit_bps) >= 0 ? "desk-pos" : "desk-neg"}>{preview.pricing.net_limit_bps} bp</strong></div>
              <div><span>往返费 / FX / 资金费</span><span>{preview.pricing.roundtrip_fee_bps} / {preview.pricing.fx_buffer_bps} / {preview.pricing.funding_cost_bps} bp</span></div>
              <div><span>共同基础数量</span><span>{preview.common_qty}（步长 {preview.common_step}）</span></div>
            </div>

            {preview.accounts.length > 0 && (
              <div className="mo-accounts-card">
                {preview.accounts.map(acc => (
                  <div key={acc.route} className="mo-acc-row mo-mono">
                    <span className="mo-acc-name">{acc.route.toUpperCase()}</span>
                    <span>预估可用 {fmtStr(acc.available_margin_usd, " U")}</span>
                    <span>预估IM {fmtStr(acc.est_incremental_margin_usd, " U")}</span>
                    <span>开后预估倍数 <strong>{fmtStr(acc.margin_multiple_after_est, "x")}</strong></span>
                  </div>
                ))}
              </div>
            )}

            <Alert
              type="info"
              showIcon
              message="手动仓退出规则（manual_v1）"
              description="自动屏蔽收敛止盈与 2h 最长持仓；严格保留 1% 止损、50bp 恶化、60s 盘口失明、资金费结算前强平与全部单腿恢复。"
            />

            {requiredAcks.length > 0 && (
              <div className="mo-ack-box">
                {requiredAcks.map(key => {
                  const ackKey = key as "oi_missing" | "volume_too_low";
                  return (
                    <Checkbox
                      key={key}
                      checked={Boolean(mo.acks[ackKey])}
                      disabled={mo.phase !== "review"}
                      onChange={e => mo.toggleAck(ackKey, e.target.checked)}
                    >
                      {ACK_LABELS[key] ?? `确认预检告警：${key}`}
                    </Checkbox>
                  );
                })}
              </div>
            )}

            {mo.error && <Alert type={mo.phase === "expired" ? "warning" : "error"} showIcon message={mo.error} />}

            <div className="mo-actions-row">
              <Button disabled={mo.phase === "submitting"} onClick={mo.resetToEdit}>返回修改</Button>
              {mo.phase === "expired" ? (
                <Button type="primary" disabled={disabled} onClick={() => void mo.runPreflight()}>
                  重新预检
                </Button>
              ) : (
                <Button
                  type="primary"
                  danger
                  loading={mo.phase === "submitting"}
                  disabled={submitBlocked}
                  aria-label="确认提交手动双腿开仓"
                  onClick={() => void mo.submitConfirmed()}
                >
                  确认提交双腿开仓（IOC）
                </Button>
              )}
            </div>
          </div>
        )}

        {/* 阶段 3：原地异步进度与 504 查态恢复 */}
        {(mo.phase === "tracking" || mo.phase === "verifying_timeout") && (
          <div className="mo-section" data-testid="mo-tracking-panel">
            {mo.phase === "verifying_timeout" ? (
              <Alert
                type="warning"
                showIcon
                message="受理结果待核实（只读查态中，严禁换单号重复开仓）"
                description={mo.error ?? "网络或隧道超时，正在按原请求号持续核实服务端状态"}
              />
            ) : mo.status && (
              <Alert
                type={STATE_META[mo.status.state]?.tone ?? "info"}
                showIcon
                message={STATE_META[mo.status.state]?.label ?? mo.status.state}
                description={mo.status.error_code ? manualOpenErrorText(mo.status.error_code) : undefined}
              />
            )}

            <div className="mo-meta-box mo-mono">
              <div><span>请求号</span><code>{mo.requestId ?? "—"}</code></div>
              {mo.status?.pair_id && <div><span>持仓对 ID</span><code>{mo.status.pair_id}</code></div>}
              {mo.status?.filled_ratio && <div><span>双腿成交比例</span><strong>{mo.status.filled_ratio}</strong></div>}
              {mo.status?.unhedged_common_qty && Number(mo.status.unhedged_common_qty) > 0 && (
                <div><span>当前未对冲量</span><strong className="desk-neg">{mo.status.unhedged_common_qty}</strong></div>
              )}
            </div>

            {mo.status && mo.status.legs.length > 0 && (
              <div className="mo-legs-card">
                {mo.status.legs.map((leg, i) => (
                  <div key={i} className="mo-track-leg mo-mono">
                    <span className="desk-badge desk-badge-info">{leg.leg}</span>
                    <span>态 {leg.order_state}</span>
                    <span>成 {fmtStr(leg.filled_common_qty)}/{fmtStr(leg.requested_common_qty)}</span>
                    <span>均价 {fmtStr(leg.average_fill_price)}</span>
                    {leg.accounting_pending && <Tag color="orange">待补账</Tag>}
                  </div>
                ))}
              </div>
            )}

            {mo.status?.requires_attention && (
              <Alert
                type="error"
                showIcon
                message="风险尚未完全收敛（ATTENTION）"
                description="服务端已锁定新增开仓并持续执行恢复与查账，请刷新右侧持仓与远端仓位核实，切勿手动重复开仓。"
              />
            )}

            <div className="mo-actions-row">
              {mo.phase === "verifying_timeout" && mo.canResubmitSameKey && (
                <Button type="primary" danger disabled={disabled} onClick={() => void mo.submitConfirmed()}>
                  原键原样重提
                </Button>
              )}
              {(mo.status?.terminal || mo.timeoutConfirmedMissing) && (
                <Space>
                  <Button onClick={mo.resetToEdit}>新建开仓</Button>
                  <Button type="primary" onClick={onClose}>关闭抽屉</Button>
                </Space>
              )}
            </div>
          </div>
        )}
      </div>
    </Drawer>
  );
}
