import { Alert, Tooltip } from "antd";
import type { LivePosition, LiveSummary } from "../../api/liveExec";
import type { ExternalPositionRow } from "./LiveExternalPositions";
import {
  resolveAlertReasonLabel,
  resolveExchangeLabel,
  resolvePositionStatusLabel,
  type LiveExecDisplayCatalog,
} from "./liveExecDisplay";

function fmtUsd(value: number | null | undefined, digits = 2): string {
  if (value == null || !Number.isFinite(value)) return "—";
  return value.toFixed(digits);
}

function fmtSignedUsd(value: number | null | undefined): string {
  if (value == null || !Number.isFinite(value)) return "—";
  return `${value >= 0 ? "+" : ""}${value.toFixed(2)}`;
}

function fmtQty(value: number | string | null | undefined): string {
  if (value == null) return "—";
  const num = typeof value === "number" ? value : Number(value);
  if (!Number.isFinite(num)) return String(value);
  return num.toLocaleString("en-US", { maximumFractionDigits: 6 });
}

function statusBadge(status: LivePosition["status"] | string, catalog?: LiveExecDisplayCatalog): { char: string; cls: string; tip: string } {
  const tip = status ? resolvePositionStatusLabel(status, catalog) : "持仓中";
  if (status === "one_leg") return { char: "单", cls: "desk-badge-danger", tip };
  if (status === "closing") return { char: "平", cls: "desk-badge-warn", tip };
  if (status === "opening") return { char: "开", cls: "desk-badge-info", tip };
  if (!status || status === "open") return { char: "持", cls: "desk-badge-ok", tip };
  return { char: "态", cls: "desk-badge-info", tip };
}

function pairCode(position: LivePosition, catalog?: LiveExecDisplayCatalog): string {
  const venues = (position.legs ?? [])
    .filter(leg => (leg.qty ?? 0) > 0 || (position.legs?.length ?? 0) <= 2)
    .map(leg => resolveExchangeLabel(leg.exchange, catalog).toUpperCase());
  const unique = [...new Set(venues.filter(v => v !== "—"))];
  const prefix = unique.length ? unique.join("·") : "CROSSEX";
  return `${prefix}:${position.symbol ?? position.id.slice(0, 8)}`;
}

function activeLegQty(position: LivePosition): string {
  const legs = position.legs ?? [];
  if (!legs.length) return "—";
  const nonZero = legs.filter(l => (l.qty ?? 0) > 0);
  const shown = nonZero.length ? nonZero : legs;
  if (shown.length === 1) {
    const leg = shown[0];
    return `${leg.side === "short" ? "-" : ""}${fmtQty(leg.qty)}`;
  }
  return shown.map(l => `${l.side === "long" ? "多" : l.side === "short" ? "空" : ""}${fmtQty(l.qty)}`).join(" / ");
}

function hasCrossExLeg(position: LivePosition): boolean {
  return Boolean(position.legs?.some(leg => leg.route === "crossex"));
}

function needsDustEmphasis(position: LivePosition): boolean {
  if (position.status === "one_leg" || position.status === "closing") return true;
  return Boolean(position.legs?.some(leg => {
    if (leg.route !== "crossex" || (leg.qty ?? 0) <= 0) return false;
    if (leg.notional_usd != null && Number.isFinite(leg.notional_usd)) return leg.notional_usd < 5;
    const px = leg.mark_price ?? leg.entry_price;
    return px != null && Number.isFinite(px) && (leg.qty ?? 0) * px < 5;
  }));
}

function formatExternalLabel(
  exchangeType: string | null | undefined,
  route: string,
  symbol: string,
  catalog?: LiveExecDisplayCatalog,
): string {
  const rawVenue = (exchangeType ?? route).toUpperCase();
  const displayVenue = resolveExchangeLabel(exchangeType ?? route, catalog).toUpperCase();
  const prefix = `${rawVenue}_FUTURE_`;
  const shortSym = symbol.startsWith(prefix) ? symbol.slice(prefix.length) : symbol;
  return `${displayVenue}:${shortSym}`;
}

function externalOwnershipMeta(ownership: ExternalPositionRow["ownership"]): { badge: string; cls: string; tag: string; tip: string } {
  if (ownership === "external") return { badge: "外", cls: "desk-badge-ext", tag: "外仓隔离", tip: "已登记外部持仓（程序严格隔离）" };
  if (ownership === "unregistered") return { badge: "未", cls: "desk-badge-warn", tag: "未登记外仓", tip: "未登记的远端外部持仓，请核对或登记" };
  return { badge: "核", cls: "desk-badge-danger", tag: "归属待核", tip: "远端仓位归属待核实" };
}

function CrossExLogo() {
  return (
    <span className="desk-brand-icon" aria-hidden="true">
      <svg width="20" height="20" viewBox="0 0 24 24" fill="none">
        <circle cx="12" cy="12" r="9.2" stroke="currentColor" strokeWidth="2.4" strokeDasharray="44 14" strokeLinecap="round" />
        <rect x="12" y="10.6" width="6.2" height="2.8" rx="1.4" fill="currentColor" />
      </svg>
    </span>
  );
}

export interface DeskFeedback {
  type: "success" | "info" | "warning";
  message: string;
}

export function LiveTradingDesk({
  summary,
  positions,
  remoteRows,
  remoteFresh,
  writesBlocked,
  openWritesBlocked,
  hasAdminSession,
  feedback,
  onDismissFeedback,
  onRequestClose,
  onRequestManualOpen,
  onManualRefresh,
  catalog,
}: {
  summary: LiveSummary | null;
  positions: LivePosition[];
  remoteRows: ExternalPositionRow[] | null;
  remoteFresh: boolean;
  writesBlocked: boolean;
  openWritesBlocked?: boolean;
  hasAdminSession: boolean;
  feedback: DeskFeedback | null;
  onDismissFeedback: () => void;
  onRequestClose: (position: LivePosition, preferDustApi: boolean) => void;
  onRequestManualOpen?: () => void;
  onManualRefresh: () => void;
  catalog?: LiveExecDisplayCatalog;
}) {
  const closeDisabled = writesBlocked || !hasAdminSession || summary?.halted === true || summary?.mode !== "live";
  const closeDisabledTip = !hasAdminSession
    ? "管理员会话未验证"
    : summary?.mode !== "live"
      ? "仅实盘模式允许手动平仓"
      : summary?.halted === true
        ? "引擎已熔断停机"
        : writesBlocked
          ? "等待最新安全快照就绪"
          : "";

  // 新开禁用条件严格独立于应急平仓，兼容仅返 stop_file 的旧摘要，绝不因暂停新开导致应急平仓失效
  const globalPaused = summary?.opening_paused === true || (summary?.opening_paused == null && summary?.stop_file === true);
  const effectiveOpenBlocked = openWritesBlocked ?? writesBlocked;
  const openDisabled = effectiveOpenBlocked
    || !hasAdminSession
    || summary?.halted === true
    || (summary?.mode !== "live" && summary?.mode !== "shadow")
    || globalPaused
    || summary?.manual_open_enabled === false;
  const openDisabledTip = !hasAdminSession
    ? "管理员会话未验证"
    : summary?.halted === true
      ? "引擎已熔断停机"
      : globalPaused
        ? "全局开仓已暂停（STOP 生效）"
        : summary?.manual_open_enabled === false
          ? "服务端手动开仓总闸未开启"
          : summary?.mode !== "live" && summary?.mode !== "shadow"
            ? "等待执行模式就绪"
            : effectiveOpenBlocked
              ? "等待最新安全快照就绪"
              : "打开手动双腿开仓抽屉（实时预检 + 二次确认）";

  const crossAcc = summary?.accounts?.crossex ?? null;
  const bitgetAcc = summary?.accounts?.bitget ?? null;
  const lockKeys = Object.keys(summary?.stop_locks ?? {});
  // 复用 remotePositionView 归属映射，避免遗漏 external_registered / unregistered 真实外仓
  const externalRows = (remoteRows ?? []).filter(row => row.ownership !== "program");
  const liabilities = summary?.liabilities ?? [];
  const flatVerified = summary !== null && remoteRows !== null && remoteFresh;

  const statusTone = summary?.halted
    ? "is-danger"
    : lockKeys.length > 0 || summary?.opening_paused
      ? "is-warn"
      : summary?.mode === "live"
        ? "is-ok"
        : "is-idle";

  return (
    <section className="live-desk-shell" data-testid="live-trading-desk">
      <div className="live-desk-topbar">
        <div className="live-desk-topbar-left">
          <span className={`desk-status-dot ${statusTone}`} />
          <span className="desk-title">CrossEx 实盘操控台</span>
          <span className="desk-meta-pill">
            持仓 {positions.length} / {summary?.caps?.max_pairs ?? "—"}
          </span>
          {lockKeys.length > 0 && (
            <Tooltip title={`当前停止锁：${lockKeys.map(key => resolveAlertReasonLabel(key, catalog)).join("、")}`}>
              <span className="desk-lock-pill">锁 {lockKeys.length}</span>
            </Tooltip>
          )}
        </div>
        <div className="live-desk-topbar-right">
          <Tooltip title={openDisabledTip}>
            <button
              type="button"
              className={`desk-head-btn ${openDisabled ? "desk-head-btn-muted" : "desk-head-btn-primary"}`}
              aria-label="打开手动开仓抽屉"
              disabled={openDisabled || !onRequestManualOpen}
              onClick={() => onRequestManualOpen?.()}
            >
              手动开仓
            </button>
          </Tooltip>
          <button
            type="button"
            className="desk-head-btn"
            aria-label="刷新实盘操控台"
            onClick={onManualRefresh}
          >
            刷新
          </button>
        </div>
      </div>

      {feedback && (
        <div className="live-desk-feedback">
          <Alert type={feedback.type} showIcon closable onClose={onDismissFeedback} message={feedback.message} />
        </div>
      )}

      <div className="live-desk-grid">
        {/* 左栏：Gate CrossEx + Bitget 统一保证金区（致敬紧凑金融终端布局） */}
        <div className="live-desk-brand">
          <div className="desk-venue-row">
            <CrossExLogo />
            <div className="desk-venue-name-wrap">
              <span className="desk-venue-name">Gate CrossEx</span>
              <span className="desk-venue-sub">统一保证金账户</span>
            </div>
          </div>
          <div className="desk-margin-block">
            <div className="desk-margin-main">
              <span className="desk-badge desk-badge-margin">保</span>
              <span className="desk-currency">USDT</span>
              <span className="desk-equity-num">{fmtUsd(crossAcc?.equity_usd, 4)}</span>
            </div>
            <div className="desk-margin-subrow">
              <span>Bitget USDT <strong>{fmtUsd(bitgetAcc?.equity_usd, 2)}</strong></span>
              <span className="desk-sep">·</span>
              <span>
                今日{" "}
                <strong className={
                  summary?.today?.net_usd == null ? "" : summary.today.net_usd < 0 ? "desk-neg" : "desk-pos"
                }>
                  {summary?.today?.net_usd == null ? "—" : `${fmtSignedUsd(summary.today.net_usd)} USD`}
                </strong>
              </span>
            </div>
          </div>
        </div>

        {/* 右栏：紧凑账本清单 + 行内操作胶囊 */}
        <div className="live-desk-ledger">
          {positions.map(pos => {
            const badge = statusBadge(pos.status, catalog);
            const crossLeg = hasCrossExLeg(pos);
            const emphasizeDust = crossLeg && needsDustEmphasis(pos);
            const pnl = pos.unrealized_usd;
            return (
              <div key={pos.id} className="desk-ledger-row" data-testid={`desk-pos-${pos.id}`}>
                <div className="desk-row-left">
                  <Tooltip title={badge.tip}>
                    <span className={`desk-badge ${badge.cls}`}>{badge.char}</span>
                  </Tooltip>
                  {pos.origin === "manual" && (
                    <Tooltip title="手动双腿开仓（屏蔽收敛与2h上限，保留全部止损/强平保护）">
                      <span className="desk-badge desk-badge-manual">手</span>
                    </Tooltip>
                  )}
                  <span className="desk-row-code" title={`${pos.symbol ?? ""} (${pos.id})`}>
                    {pairCode(pos, catalog)}
                  </span>
                </div>
                <div className="desk-row-mid">
                  <span className="desk-row-qty">{activeLegQty(pos)}</span>
                  <span className={`desk-row-pnl ${pnl == null ? "" : pnl < 0 ? "desk-neg" : "desk-pos"}`}>
                    {pnl == null ? "" : `${fmtSignedUsd(pnl)} USD`}
                  </span>
                </div>
                <div className="desk-row-actions">
                  <Tooltip title={closeDisabled ? closeDisabledTip : "发起整对手动平仓（经协调器安全减仓）"}>
                    <button
                      type="button"
                      className="desk-pill-btn desk-pill-close"
                      aria-label={`手动平仓 ${pos.symbol ?? pos.id}`}
                      disabled={closeDisabled}
                      onClick={() => onRequestClose(pos, false)}
                    >
                      平仓
                    </button>
                  </Tooltip>
                  {crossLeg && (
                    <Tooltip title={closeDisabled ? closeDisabledTip : "整对平仓，并允许符合条件的 CrossEx 残仓腿调用专用全平接口（另一腿也会同步平仓）"}>
                      <button
                        type="button"
                        className={`desk-pill-btn ${emphasizeDust ? "desk-pill-dust-hot" : "desk-pill-dust"}`}
                        aria-label={`整对含清残 ${pos.symbol ?? pos.id}`}
                        disabled={closeDisabled}
                        onClick={() => onRequestClose(pos, true)}
                      >
                        平仓·清残
                      </button>
                    </Tooltip>
                  )}
                </div>
              </div>
            );
          })}

          {externalRows.map(ext => {
            const meta = externalOwnershipMeta(ext.ownership);
            return (
              <div key={ext.key} className="desk-ledger-row desk-ledger-row-muted">
                <div className="desk-row-left">
                  <Tooltip title={meta.tip}>
                    <span className={`desk-badge ${meta.cls}`}>{meta.badge}</span>
                  </Tooltip>
                  <span className="desk-row-code" title={ext.symbol ?? undefined}>
                    {formatExternalLabel(ext.exchange, ext.route ?? "crossex", ext.symbol ?? "—", catalog)}
                  </span>
                </div>
                <div className="desk-row-mid">
                  <span className="desk-row-qty">
                    {ext.side === "short" ? "-" : ""}{fmtQty(ext.quantity)}
                  </span>
                  <span className="desk-row-pnl">
                    {ext.usdUpnl ? `${fmtSignedUsd(Number(ext.usdUpnl))} USD` : ""}
                  </span>
                </div>
                <div className="desk-row-actions">
                  <span className="desk-readonly-tag">{meta.tag}</span>
                </div>
              </div>
            );
          })}

          {liabilities.map((item, idx) => (
            <div key={`${item.exchange_type}-${item.coin}-${idx}`} className="desk-ledger-row desk-ledger-row-muted">
              <div className="desk-row-left">
                <Tooltip title="账户当前负债观测">
                  <span className="desk-badge desk-badge-warn">余</span>
                </Tooltip>
                <span className="desk-row-code">
                  {resolveExchangeLabel(item.exchange_type, catalog).toUpperCase()}:{item.coin}
                </span>
              </div>
              <div className="desk-row-mid">
                <span className="desk-row-qty desk-neg">-{fmtQty(item.liability)}</span>
              </div>
              <div className="desk-row-actions">
                <span className="desk-readonly-tag">负债</span>
              </div>
            </div>
          ))}

          {positions.length === 0 && externalRows.length === 0 && liabilities.length === 0 && (
            <div className="desk-empty-row">
              <span className={`desk-badge ${flatVerified ? "desk-badge-ok" : "desk-badge-info"}`}>
                {flatVerified ? "空" : "等"}
              </span>
              <span className="desk-empty-text">
                {flatVerified ? "当前无活跃持仓与负债，系统待机巡航中" : "正在同步最新远端持仓快照，请稍候核实"}
              </span>
            </div>
          )}
        </div>
      </div>
    </section>
  );
}
