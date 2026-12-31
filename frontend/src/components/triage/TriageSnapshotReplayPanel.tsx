import { ArrowLeftOutlined, ReloadOutlined } from "@ant-design/icons";
import { Alert, Empty, Spin } from "antd";
import { useCallback, useEffect, useRef, useState } from "react";
import {
  getTriageSnapshots,
  type TriageSignalRoute,
  type TriageSnapshotGroup,
  type TriageSnapshotHours,
  type TriageSnapshotOccurrence,
  type TriageSnapshotsResponse
} from "../../api/triage";

type ReplayMode = "group" | "stream";

export interface TriageSnapshotReplayPanelProps {
  active?: boolean;
  compact?: boolean;
  stealthMode?: boolean;
  createStateByKey?: Record<string, "creating" | "created" | "unknown">;
  onBack?: () => void;
  onInspectRoute: (route: TriageSignalRoute) => void;
  onOpenChart: (route: TriageSignalRoute) => void;
  onQuickCreate?: (route: TriageSignalRoute, occ?: TriageSnapshotOccurrence) => void;
}

const HOUR_OPTIONS: TriageSnapshotHours[] = [6, 24, 72];

function fmtSignedPct(val: number | null | undefined, digits = 2): string {
  if (typeof val !== "number" || !Number.isFinite(val)) return "—";
  return `${val >= 0 ? "+" : ""}${val.toFixed(digits)}%`;
}

function fmtSignedNum(val: number | null | undefined, digits = 2): string {
  if (typeof val !== "number" || !Number.isFinite(val)) return "—";
  return `${val >= 0 ? "+" : ""}${val.toFixed(digits)}`;
}

function fmtDuration(seconds: number): string {
  const s = Math.max(0, Math.floor(seconds));
  if (s < 60) return `${s}s`;
  const m = Math.floor(s / 60);
  if (m < 60) return `${m}m`;
  const h = Math.floor(m / 60);
  const remM = m % 60;
  return remM > 0 ? `${h}h${remM}m` : `${h}h`;
}

function fmtTimeClock(tsMs: number, nowMs: number): string {
  const dt = new Date(tsMs);
  const now = new Date(nowMs);
  const hh = String(dt.getHours()).padStart(2, "0");
  const mm = String(dt.getMinutes()).padStart(2, "0");
  const isSameDay =
    dt.getFullYear() === now.getFullYear() &&
    dt.getMonth() === now.getMonth() &&
    dt.getDate() === now.getDate();
  if (isSameDay) return `${hh}:${mm}`;
  const yest = new Date(now);
  yest.setDate(now.getDate() - 1);
  const isYesterday =
    dt.getFullYear() === yest.getFullYear() &&
    dt.getMonth() === yest.getMonth() &&
    dt.getDate() === yest.getDate();
  if (isYesterday) return `昨 ${hh}:${mm}`;
  return `${dt.getMonth() + 1}/${dt.getDate()} ${hh}:${mm}`;
}

function fmtOccRange(occ: TriageSnapshotOccurrence, nowMs: number): string {
  const start = fmtTimeClock(occ.first_seen_ms, nowMs);
  if (occ.in_queue) return `${start}~仍在队`;
  const endMs = occ.exited_at_ms ?? occ.last_seen_ms;
  const end = fmtTimeClock(endMs, nowMs);
  const shortEnd = end.includes(" ") ? end.split(" ").pop() || end : end;
  return `${start}~${shortEnd}`;
}

function verdictBadgeClass(verdict: string): string {
  if (verdict === "IN_QUEUE") return "is-live";
  if (verdict === "EFFECTIVE") return "is-ok";
  if (verdict === "STILL_HIGH") return "is-warn";
  return "is-bad";
}

function verdictShortLabel(verdict: string, fullLabel: string): string {
  if (verdict === "IN_QUEUE") return "在队";
  if (verdict === "EFFECTIVE") return "有效";
  if (verdict === "STILL_HIGH") return "高位";
  if (verdict === "FALSE_PULSE") return "闪退";
  return fullLabel || verdict;
}

function sourceBadgeClass(kind: string): string {
  if (kind === "both") return "is-ok";
  if (kind === "v23_only") return "is-live";
  return "is-muted";
}

function groupDeltaText(g: TriageSnapshotGroup): { text: string; cls: string } {
  if (g.in_queue && g.latest_open_spread_pct !== null && g.now_open_spread_pct !== null) {
    const diff = g.now_open_spread_pct - g.latest_open_spread_pct;
    return {
      text: diff >= 0 ? `走扩 +${diff.toFixed(2)}%` : `收敛 ${Math.abs(diff).toFixed(2)}%`,
      cls: diff >= 0 ? "is-live-text" : "is-ok-text"
    };
  }
  if (g.verdict === "FALSE_PULSE") {
    const firstOcc = g.occurrences[0];
    return {
      text: firstOcc ? `${fmtDuration(firstOcc.duration_s)} 消散` : "消散",
      cls: "is-bad-text"
    };
  }
  if (typeof g.spread_delta_pct === "number" && Number.isFinite(g.spread_delta_pct)) {
    if (g.spread_delta_pct >= 0.3) {
      return { text: `收敛 +${g.spread_delta_pct.toFixed(2)}%`, cls: "is-ok-text" };
    }
    return { text: `差 ${fmtSignedPct(g.spread_delta_pct)}`, cls: "is-muted-text" };
  }
  return { text: g.verdict_label, cls: "is-muted-text" };
}

function fmtSymbolShort(sym: string): string {
  return sym.toUpperCase().endsWith("USDT") && sym.length > 4 ? sym.slice(0, -4) : sym;
}

export function TriageSnapshotReplayPanel({
  active = true,
  compact = false,
  stealthMode = false,
  createStateByKey,
  onBack,
  onInspectRoute,
  onOpenChart,
  onQuickCreate
}: TriageSnapshotReplayPanelProps) {
  const [mode, setMode] = useState<ReplayMode>("group");
  const [hours, setHours] = useState<TriageSnapshotHours>(24);
  const [expandedSym, setExpandedSym] = useState<string | null>(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [data, setData] = useState<TriageSnapshotsResponse | null>(null);
  const reqSeqRef = useRef(0);
  const abortRef = useRef<AbortController | null>(null);

  const loadData = useCallback(async (targetHours: TriageSnapshotHours) => {
    abortRef.current?.abort();
    const ctrl = new AbortController();
    abortRef.current = ctrl;
    const seq = ++reqSeqRef.current;
    setLoading(true);
    setError(null);
    try {
      const resp = await getTriageSnapshots(targetHours, 120, ctrl.signal);
      if (ctrl.signal.aborted || seq !== reqSeqRef.current) return;
      setData(resp);
      setExpandedSym((prev) => {
        if (prev && resp.groups.some((g) => g.symbol === prev)) return prev;
        return resp.groups[0]?.symbol ?? null;
      });
    } catch (err) {
      if (ctrl.signal.aborted || seq !== reqSeqRef.current) return;
      setError(err instanceof Error ? err.message : "快照回溯加载失败");
    } finally {
      if (!ctrl.signal.aborted && seq === reqSeqRef.current) setLoading(false);
    }
  }, []);

  useEffect(() => {
    if (!active) {
      reqSeqRef.current += 1;
      abortRef.current?.abort();
      return undefined;
    }
    void loadData(hours);
    return () => {
      reqSeqRef.current += 1;
      abortRef.current?.abort();
    };
  }, [active, hours, loadData]);

  const nowMs = data?.generated_at_ms ?? Date.now();
  const summary = data?.summary;
  const groups = data?.groups ?? [];
  const occurrences = data?.occurrences ?? [];

  return (
    <div
      className={`triage-snap-panel${compact ? " is-compact" : ""}${stealthMode ? " is-stealth" : ""}`}
      data-testid="triage-snapshot-replay-panel"
    >
      {onBack ? (
        <div className="triage-snap-backbar">
          <button
            type="button"
            className="triage-snap-back-btn"
            data-testid="triage-snap-back-btn"
            onClick={onBack}
          >
            <ArrowLeftOutlined /> 返回队列
          </button>
          <span className="triage-snap-back-title">待判快照回溯</span>
          <button
            type="button"
            className="triage-snap-refresh-btn"
            aria-label="刷新快照"
            disabled={loading}
            onClick={() => void loadData(hours)}
          >
            <ReloadOutlined spin={loading} />
          </button>
        </div>
      ) : null}

      <div className="triage-snap-toolbar">
        <div className="triage-snap-controls">
          <div className="triage-snap-seg" role="tablist" aria-label="回溯视图切换">
            <button
              type="button"
              role="tab"
              aria-selected={mode === "group"}
              data-testid="triage-snap-mode-group"
              className={`triage-snap-seg-btn${mode === "group" ? " is-active" : ""}`}
              onClick={() => setMode("group")}
            >
              按标的聚合
            </button>
            <button
              type="button"
              role="tab"
              aria-selected={mode === "stream"}
              data-testid="triage-snap-mode-stream"
              className={`triage-snap-seg-btn${mode === "stream" ? " is-active" : ""}`}
              onClick={() => setMode("stream")}
            >
              时间线流
            </button>
          </div>
          <div className="triage-snap-win-group" role="group" aria-label="时间窗口">
            {HOUR_OPTIONS.map((h) => (
              <button
                key={h}
                type="button"
                aria-pressed={hours === h}
                data-testid={`triage-snap-win-${h}h`}
                className={`triage-snap-win-btn${hours === h ? " is-active" : ""}`}
                onClick={() => setHours(h)}
              >
                {h}h
              </button>
            ))}
          </div>
          {!onBack ? (
            <button
              type="button"
              className="triage-snap-refresh-btn"
              aria-label="刷新快照"
              disabled={loading}
              onClick={() => void loadData(hours)}
            >
              <ReloadOutlined spin={loading} />
            </button>
          ) : null}
        </div>
        {summary ? (
          <div className="triage-snap-summary triage-mono" data-testid="triage-snap-summary">
            <span>
              {summary.symbol_count} 标 · {summary.occurrence_count} 次出现
            </span>
            <span className="triage-snap-badge is-ok">
              有效 {summary.effective_count}/{summary.occurrence_count} (
              {Math.round(summary.effective_rate_pct)}%)
            </span>
          </div>
        ) : null}
      </div>

      {error ? (
        <Alert
          type="warning"
          showIcon
          message={`回溯加载失败：${error}`}
          action={
            <button type="button" className="triage-snap-action-btn" onClick={() => void loadData(hours)}>
              重试
            </button>
          }
        />
      ) : null}

      <div className="triage-snap-body">
        {loading && !data ? (
          <div className="triage-snap-loading">
            <Spin size="small" />
            <span>正在聚合近 {hours}h 待判快照…</span>
          </div>
        ) : mode === "group" ? (
          groups.length === 0 ? (
            <Empty
              image={Empty.PRESENTED_IMAGE_SIMPLE}
              description={`近 ${hours}h 暂无待判 S/J 信号快照`}
            />
          ) : (
            <div className="triage-snap-group-list">
              {groups.map((g) => {
                const isOpen = expandedSym === g.symbol;
                const delta = groupDeltaText(g);
                const symLabel = fmtSymbolShort(g.symbol);
                return (
                  <div
                    key={g.symbol}
                    className={`triage-snap-card${isOpen ? " is-open" : ""}`}
                    data-testid={`triage-snap-group-${symLabel}`}
                  >
                    <button
                      type="button"
                      className="triage-snap-card-head"
                      aria-expanded={isOpen}
                      onClick={() => setExpandedSym((cur) => (cur === g.symbol ? null : g.symbol))}
                    >
                      <div className="triage-snap-card-left">
                        <span className="triage-snap-sym">{symLabel}</span>
                        <span className="triage-snap-badge is-muted triage-mono">{g.route_label}</span>
                        <span className="triage-snap-badge is-muted triage-mono">{g.occurrence_count}次</span>
                        <span className={`triage-snap-badge ${verdictBadgeClass(g.verdict)}`}>
                          {g.verdict_label}
                        </span>
                      </div>
                      <div className="triage-snap-card-right triage-mono">
                        {!compact ? (
                          <span className="triage-snap-head-compare">
                            当时 <b>{fmtSignedPct(g.latest_open_spread_pct)}</b> → 现{" "}
                            <b>{fmtSignedPct(g.now_close_spread_pct ?? g.now_open_spread_pct)}</b>
                          </span>
                        ) : null}
                        <span className={`triage-snap-delta ${delta.cls}`}>{delta.text}</span>
                        <span className="triage-snap-caret">{isOpen ? "▾" : "▸"}</span>
                      </div>
                    </button>

                    {isOpen ? (
                      <div className="triage-snap-card-detail">
                        <div className="triage-snap-occ-list">
                          {g.occurrences.map((o) => {
                            const multiRoute = g.occurrences.some((it) => it.route_key !== g.primary_route_key);
                            return (
                            <div key={o.id} className="triage-snap-occ-row">
                              <div className="triage-snap-occ-left">
                                <span className="triage-snap-seq triage-mono">#{o.group_seq}</span>
                                <span className="triage-snap-time triage-mono">{fmtOccRange(o, nowMs)}</span>
                                <span className="triage-snap-dur triage-mono">({fmtDuration(o.duration_s)})</span>
                                {multiRoute ? (
                                  <span className="triage-snap-badge is-muted triage-mono">{o.route_label}</span>
                                ) : null}
                                <span className={`triage-snap-badge ${sourceBadgeClass(o.source_kind)}`}>
                                  {o.source_label}
                                </span>
                              </div>
                              <div className="triage-snap-occ-right triage-mono">
                                <span className="triage-snap-occ-kv">
                                  当时 <b>{fmtSignedPct(o.entry_open_spread_pct)}</b>
                                  {!compact && o.peak_open_spread_pct !== null ? (
                                    <span className="triage-snap-peak"> 峰 {fmtSignedPct(o.peak_open_spread_pct)}</span>
                                  ) : null}
                                </span>
                                <span className="triage-snap-occ-kv">
                                  若进现{" "}
                                  <b
                                    className={
                                      typeof o.est_pnl_now_pct === "number"
                                        ? o.est_pnl_now_pct >= 0
                                          ? "is-ok-text"
                                          : "is-bad-text"
                                        : ""
                                    }
                                  >
                                    {fmtSignedPct(o.est_pnl_now_pct)}
                                  </b>
                                  {" · 最高 "}
                                  <b>{fmtSignedPct(o.mfe_pct)}</b>
                                </span>
                                <span className={`triage-snap-badge ${verdictBadgeClass(o.verdict)}`}>
                                  {verdictShortLabel(o.verdict, o.verdict_label)}
                                </span>
                              </div>
                            </div>
                          );
                          })}
                        </div>

                        <div className="triage-snap-live-strip">
                          <div className="triage-snap-live-metrics triage-mono">
                            <span className="triage-snap-live-label">
                              此刻实时{g.now.stale ? " (暂滞)" : ""}
                            </span>
                            <span>
                              开/平 <b>{fmtSignedPct(g.now.open_spread_pct)} / {fmtSignedPct(g.now.close_spread_pct)}</b>
                            </span>
                            {!compact ? (
                              <span>
                                溢价 <b>{fmtSignedNum(g.now.premium_diff_pct)}</b>
                              </span>
                            ) : null}
                            <span>
                              费率 <b>{fmtSignedPct(g.now.net_funding_hourly_pct, 3)}/h</b>
                            </span>
                          </div>
                          <div className="triage-snap-live-actions">
                            <button
                              type="button"
                              className="triage-snap-action-btn"
                              onClick={() => onInspectRoute(g.route)}
                            >
                              看研判
                            </button>
                            <button
                              type="button"
                              className="triage-snap-action-btn"
                              onClick={() => onOpenChart(g.route)}
                            >
                              价差图
                            </button>
                            {g.now.in_queue && onQuickCreate ? (() => {
                              const snapKey = `snap:${g.occurrences[0]?.snapshot_id ?? g.route.symbol}`;
                              const snapState = createStateByKey?.[snapKey];
                              return (
                                <button
                                  type="button"
                                  className={`triage-snap-action-btn is-primary${snapState === "created" ? " is-created" : snapState === "unknown" ? " is-unknown" : ""}`}
                                  disabled={snapState === "creating"}
                                  onClick={() => onQuickCreate(g.route, g.occurrences[0])}
                                >
                                  {snapState === "creating"
                                    ? "建卡中…"
                                    : snapState === "created"
                                      ? "✓ 已建"
                                      : snapState === "unknown"
                                        ? "待核对"
                                        : "+ 建卡"}
                                </button>
                              );
                            })() : null}
                          </div>
                        </div>
                      </div>
                    ) : null}
                  </div>
                );
              })}
            </div>
          )
        ) : occurrences.length === 0 ? (
          <Empty
            image={Empty.PRESENTED_IMAGE_SIMPLE}
            description={`近 ${hours}h 暂无待判 S/J 信号快照`}
          />
        ) : (
          <div className="triage-snap-stream-list">
            {occurrences.map((item) => (
              <div
                key={item.id}
                role="button"
                tabIndex={0}
                className="triage-snap-stream-row"
                onClick={() => onInspectRoute(item.route)}
                onKeyDown={(e) => {
                  if (e.key === "Enter" || e.key === " ") {
                    e.preventDefault();
                    onInspectRoute(item.route);
                  }
                }}
              >
                <div className="triage-snap-occ-left">
                  <span className="triage-snap-time triage-mono">{fmtOccRange(item, nowMs)}</span>
                  <span className="triage-snap-sym">{fmtSymbolShort(item.symbol)}</span>
                  <span className="triage-snap-badge is-muted triage-mono">{item.route_label}</span>
                  <span className={`triage-snap-badge ${sourceBadgeClass(item.source_kind)}`}>
                    {item.source_label}
                  </span>
                </div>
                <div className="triage-snap-occ-right triage-mono">
                  <span className="triage-snap-occ-kv">
                    当时 <b>{fmtSignedPct(item.entry_open_spread_pct)}</b> → 现{" "}
                    <b>{fmtSignedPct(item.now_close_spread_pct ?? item.now_open_spread_pct)}</b>
                  </span>
                  <span
                    className={`triage-snap-delta ${
                      typeof item.est_pnl_now_pct === "number"
                        ? item.est_pnl_now_pct >= 0
                          ? "is-ok-text"
                          : "is-bad-text"
                        : "is-muted-text"
                    }`}
                  >
                    现 {fmtSignedPct(item.est_pnl_now_pct)}
                  </span>
                  {!compact ? (
                    <span className="triage-snap-peak">峰 {fmtSignedPct(item.mfe_pct)}</span>
                  ) : null}
                  <span className={`triage-snap-badge ${verdictBadgeClass(item.verdict)}`}>
                    {verdictShortLabel(item.verdict, item.verdict_label)}
                  </span>
                </div>
              </div>
            ))}
          </div>
        )}
      </div>

      <div className="triage-snap-foot">
        <span>只记待判 S/J · 同标同路线 10 分钟内合并防抖</span>
        <span className="triage-mono">实时盘口零额外权重覆盖</span>
      </div>
    </div>
  );
}
