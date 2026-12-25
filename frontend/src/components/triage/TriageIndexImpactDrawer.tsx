import { ReloadOutlined } from "@ant-design/icons";
import { Alert, Button, Drawer, Empty, Spin, Tag, Typography } from "antd";
import { useEffect, useMemo, useState } from "react";

import type { IndexComponentSnapshot } from "../../api/types";
import type {
  TriageLiveIndexComponentItem,
  TriageLiveIndexComponentSnapshot,
  TriageLiveIndexComponentsResponse,
} from "../../api/triage";

const EX_SHORT: Record<string, string> = {
  binance: "BN",
  okx: "OKX",
  bybit: "Bybit",
  bitget: "Bitget",
  gate: "Gate",
};

const EX_LABEL: Record<string, string> = {
  binance: "Binance",
  okx: "OKX",
  bybit: "Bybit",
  bitget: "Bitget",
  gate: "Gate",
};

function shortEx(ex: string): string {
  const low = ex.toLowerCase();
  return EX_SHORT[low] ?? ex;
}

function displayEx(ex: string): string {
  const low = ex.toLowerCase();
  return EX_LABEL[low] ?? ex;
}

function fmtPrice(v: number | null | undefined): string {
  if (v === null || v === undefined || !Number.isFinite(v) || v <= 0) return "—";
  if (v >= 1000) return v.toFixed(2);
  if (v >= 1) return v.toFixed(4);
  if (v >= 0.01) return v.toFixed(5);
  return v.toPrecision(5);
}

function fmtSigned(v: number | null | undefined, digits = 2): string {
  if (v === null || v === undefined || !Number.isFinite(v)) return "—";
  return `${v >= 0 ? "+" : ""}${v.toFixed(digits)}%`;
}

function fmtWeight(v: number | null | undefined): string {
  if (v === null || v === undefined || !Number.isFinite(v)) return "—";
  return `${Number.isInteger(v) ? v.toFixed(0) : v.toFixed(1).replace(/\.0$/, "")}%`;
}

function signedClass(v: number | null | undefined): string {
  if (v === null || v === undefined || !Number.isFinite(v)) return "ti-muted";
  if (v > 0.05) return "ti-up";
  if (v < -0.05) return "ti-down";
  return "ti-muted";
}

function buildFooterNote(
  snap: TriageLiveIndexComponentSnapshot,
  allSnaps: TriageLiveIndexComponentSnapshot[],
  buyEx: string,
  sellEx: string
): string {
  const spotPct = snap.spot_weight_pct;
  const perpPct = snap.perp_weight_pct;
  const exName = shortEx(snap.exchange);
  const clamped = snap.components.filter((c) => c.clamped_label && c.price_1x !== null);
  if (clamped.length > 0) {
    const desc = clamped
      .slice(0, 3)
      .map(
        (c) =>
          `${c.source}(实 ${fmtPrice(c.market_price_1x)}·${c.clamped_label}至 ${fmtPrice(c.price_1x)})`
      )
      .join("、");
    return `${exName} 当前成分出现价格截断：${desc}。`;
  }
  const biggestDrop = [...snap.components]
    .filter((c) => c.drop_impact_pct !== null && c.drop_impact_pct !== undefined)
    .sort((a, b) => Math.abs(b.drop_impact_pct ?? 0) - Math.abs(a.drop_impact_pct ?? 0))[0];
  if (biggestDrop && Math.abs(biggestDrop.drop_impact_pct ?? 0) >= 0.15) {
    const opp =
      snap.exchange.toLowerCase() === sellEx
        ? shortEx(buyEx)
        : snap.exchange.toLowerCase() === buyEx
          ? shortEx(sellEx)
          : allSnaps.find((s) => s.exchange !== snap.exchange)?.exchange;
    const oppText = opp ? `，与 ${shortEx(opp)} 指数差将随之变化` : "";
    return `若 ${exName} 踢出 ${biggestDrop.source}（权重归 0%），本所指数约跳变 ${fmtSigned(biggestDrop.drop_impact_pct)}${oppText}。`;
  }
  if (spotPct !== null && spotPct !== undefined && spotPct >= 99) {
    return `${exName} 为纯现货配方，单一源被踢出对指数影响较有限，抗异动较强。`;
  }
  if (perpPct !== null && perpPct !== undefined && perpPct >= 99) {
    return `${exName} 为纯永续配方，指数高度贴合合约自身成交。`;
  }
  return `${exName} 各成分报价当前贴合（现货 ${spotPct?.toFixed(0) ?? "—"}% / 永续 ${perpPct?.toFixed(0) ?? "—"}%）。`;
}

function renderBadge(item: TriageLiveIndexComponentItem): string | null {
  if (item.clamped_label && item.market_price_1x !== null && item.market_price_1x !== undefined) {
    return `实${fmtPrice(item.market_price_1x)}·${item.clamped_label}`;
  }
  if ((item.weight_pct ?? 0) === 0 && item.restore_impact_pct !== null && item.restore_impact_pct !== undefined) {
    return `已归0·恢复约${fmtSigned(item.restore_impact_pct)}`;
  }
  return null;
}

export interface TriageIndexImpactDrawerProps {
  open: boolean;
  symbol: string;
  buyExchange: string;
  sellExchange: string;
  data: TriageLiveIndexComponentsResponse | null;
  loading: boolean;
  error: string | null;
  refreshCooldownSec: number;
  fallbackSnapshots?: IndexComponentSnapshot[];
  fallbackError?: string | null;
  onRefresh: () => void;
  onClose: () => void;
}

function formatFallbackLine(snap: IndexComponentSnapshot): string {
  const parts = snap.components.map((c) => {
    const name = c.source ? c.source.charAt(0).toUpperCase() + c.source.slice(1) : c.symbol;
    const w = c.weight !== null && c.weight !== undefined && Number.isFinite(c.weight)
      ? `${c.weight <= 1.5 && snap.components.reduce((s, x) => s + (x.weight ?? 0), 0) <= 1.5 ? (c.weight * 100).toFixed(0) : c.weight.toFixed(0)}%`
      : "—";
    return `${name} ${w}`;
  });
  return parts.join(" · ");
}

export function TriageIndexImpactDrawer({
  open,
  symbol,
  buyExchange,
  sellExchange,
  data,
  loading,
  error,
  refreshCooldownSec,
  fallbackSnapshots = [],
  onRefresh,
  onClose,
}: TriageIndexImpactDrawerProps) {
  const buyLow = buyExchange.trim().toLowerCase();
  const sellLow = sellExchange.trim().toLowerCase();
  const snapshots = data?.snapshots ?? [];

  const [selectedEx, setSelectedEx] = useState<string>("");

  useEffect(() => {
    if (!open || snapshots.length === 0) return;
    if (selectedEx && snapshots.some((s) => s.exchange.toLowerCase() === selectedEx)) return;
    const preferred =
      snapshots.find((s) => s.exchange.toLowerCase() === sellLow) ??
      snapshots.find((s) => s.exchange.toLowerCase() === buyLow) ??
      snapshots[0];
    if (preferred) setSelectedEx(preferred.exchange.toLowerCase());
  }, [open, snapshots, selectedEx, buyLow, sellLow]);

  const activeSnap = useMemo(() => {
    if (snapshots.length === 0) return null;
    return (
      snapshots.find((s) => s.exchange.toLowerCase() === selectedEx) ??
      snapshots[0]
    );
  }, [snapshots, selectedEx]);

  const sourceModeLabel =
    data?.source_mode === "live"
      ? "刚刚实时拉取"
      : data?.source_mode === "db_plus_live"
        ? "库内+实时补齐"
        : data?.source_mode === "db"
          ? "库内快照"
          : "暂无数据";

  return (
    <Drawer
      open={open}
      onClose={onClose}
      width={680}
      destroyOnClose={false}
      className="triage-index-impact-drawer"
      title={
        <div className="ti-drawer-title">
          <span>{symbol} · 实时指数成分与单位影响</span>
          <Typography.Text type="secondary" style={{ fontSize: 12, fontWeight: 400 }}>
            {loading ? "抓齐 5 所实时成分中…" : `${sourceModeLabel} · ${snapshots.length} 所`}
          </Typography.Text>
        </div>
      }
      extra={
        <Button
          size="small"
          icon={<ReloadOutlined spin={loading} />}
          disabled={loading || refreshCooldownSec > 0}
          onClick={onRefresh}
        >
          {refreshCooldownSec > 0 ? `冷却 ${refreshCooldownSec}s` : "刷新实价"}
        </Button>
      }
    >
      {error ? (
        <Alert type="error" showIcon message={`拉取指数成分失败：${error}`} style={{ marginBottom: 10 }} />
      ) : null}

      {loading && !data ? (
        <div style={{ padding: "48px 0", textAlign: "center" }}>
          <Spin tip="免订阅直抓 5 所实时成分…" />
        </div>
      ) : snapshots.length === 0 ? (
        fallbackSnapshots.length > 0 ? (
          <div className="ti-drawer-body" data-testid="index-comp-snapshot-box">
            <Alert type="info" showIcon message="当前展示已入库成分快照（实时拉取暂不可用，可点击右上角刷新重试）" />
            {fallbackSnapshots.map((snap) => (
              <div key={`${snap.exchange}-${snap.symbol}`} className="triage-comp-snapshot-row triage-mono">
                <strong>{displayEx(snap.exchange)}</strong>：{formatFallbackLine(snap)}
              </div>
            ))}
          </div>
        ) : (
          <Empty description="暂未获取到 5 大 CEX 现货指数成分快照" />
        )
      ) : (
        <div className="ti-drawer-body">
          {/* 顶部 5 所 Tab 切换 */}
          <div className="ti-tab-strip triage-mono" role="tablist" aria-label="切换交易所指数成分">
            {snapshots.map((snap) => {
              const ex = snap.exchange.toLowerCase();
              const isActive = activeSnap?.exchange.toLowerCase() === ex;
              const legSuffix = ex === sellLow ? " · 卖腿" : ex === buyLow ? " · 买腿" : "";
              return (
                <button
                  key={ex}
                  type="button"
                  role="tab"
                  aria-selected={isActive}
                  className={`ti-ex-tab${isActive ? " is-active" : ""}`}
                  onClick={() => setSelectedEx(ex)}
                >
                  {shortEx(ex)}
                  {legSuffix}
                </button>
              );
            })}
          </div>

          {/* 1. 买卖两所劈叉一句话归因 */}
          {data?.divergence_summary ? (
            <div className="ti-summary-banner" data-testid="triage-index-divergence-banner">
              <strong className="ti-warn">
                指数劈叉归因（{data.divergence_summary.headline}）：
              </strong>
              <span>{data.divergence_summary.note}</span>
            </div>
          ) : null}

          {/* 2. 全市场现货/合约权重结构横条 */}
          <div className="ti-ratio-strip" data-testid="triage-index-ratio-strip">
            {snapshots.map((snap) => {
              const ex = snap.exchange.toLowerCase();
              const active = activeSnap?.exchange.toLowerCase() === ex;
              const spotPct = snap.spot_weight_pct ?? 0;
              const perpPct = snap.perp_weight_pct ?? Math.max(0, 100 - spotPct);
              const idxShow = snap.index_price ?? snap.reconstructed_index_price;
              return (
                <button
                  key={ex}
                  type="button"
                  className={`ti-ratio-card triage-mono${active ? " is-active" : ""}`}
                  onClick={() => setSelectedEx(ex)}
                >
                  <div className="ti-ratio-head">
                    <span className="ti-ratio-name">{shortEx(ex)}</span>
                    <span>{fmtPrice(idxShow)}</span>
                  </div>
                  <div className="ti-ratio-bar">
                    <div className="ti-bar-spot" style={{ width: `${Math.min(100, Math.max(0, spotPct))}%` }} />
                    <div className="ti-bar-perp" style={{ width: `${Math.min(100, Math.max(0, perpPct))}%` }} />
                  </div>
                  <div className="ti-ratio-foot">
                    <span>现 {snap.spot_weight_pct !== null && snap.spot_weight_pct !== undefined ? `${snap.spot_weight_pct.toFixed(0)}%` : "—"}</span>
                    <span>永 {snap.perp_weight_pct !== null && snap.perp_weight_pct !== undefined ? `${snap.perp_weight_pct.toFixed(0)}%` : "—"}</span>
                  </div>
                </button>
              );
            })}
          </div>

          {/* 3. 选中交易所 5 列成分单位影响拆解表 */}
          {activeSnap ? (
            <div className="ti-table-card">
              <div className="ti-table-head">
                <span>
                  <strong>
                    {displayEx(activeSnap.exchange)}
                    {activeSnap.exchange.toLowerCase() === sellLow
                      ? "（卖腿）"
                      : activeSnap.exchange.toLowerCase() === buyLow
                        ? "（买腿）"
                        : ""}
                  </strong>
                  {" · 实盘指数 "}
                  <span className="triage-mono">{fmtPrice(activeSnap.index_price ?? activeSnap.reconstructed_index_price)}</span>
                  <span className="ti-muted" style={{ marginLeft: 6 }}>
                    (现货 {activeSnap.spot_weight_pct !== null && activeSnap.spot_weight_pct !== undefined ? `${activeSnap.spot_weight_pct.toFixed(0)}%` : "—"} / 永续{" "}
                    {activeSnap.perp_weight_pct !== null && activeSnap.perp_weight_pct !== undefined ? `${activeSnap.perp_weight_pct.toFixed(0)}%` : "—"})
                  </span>
                </span>
                <span className="ti-muted">按权重倒序</span>
              </div>

              <div className="ti-table-wrap">
                <table className="ti-table">
                  <thead>
                    <tr>
                      <th className="ti-left">成分单位</th>
                      <th className="ti-right">权重</th>
                      <th className="ti-right">成员价 (偏离本所指数)</th>
                      <th className="ti-right" title="权重 × 相对指数偏离：该成员当前把本所指数拉高(+)或压低(-)了多少">
                        拉偏贡献
                      </th>
                      <th className="ti-right" title="若该成员因偏离过大被踢出(权重归 0%)，本所指数将瞬间跳变多少">
                        若踢出(归0)冲击
                      </th>
                    </tr>
                  </thead>
                  <tbody className="triage-mono">
                    {activeSnap.components.map((item) => {
                      const badge = renderBadge(item);
                      const showPx = item.price_1x ?? item.price;
                      const isPerp = item.kind === "perp";
                      const impactVal =
                        (item.weight_pct ?? 0) === 0 && item.restore_impact_pct !== null && item.restore_impact_pct !== undefined
                          ? item.restore_impact_pct
                          : item.drop_impact_pct;
                      return (
                        <tr key={`${item.source}-${item.symbol}`}>
                          <td className="ti-left ti-sans">
                            <span className="ti-comp-name">
                              <span className={`ti-kind-tag${isPerp ? " is-perp" : " is-spot"}`}>
                                {isPerp ? "永" : "现"}
                              </span>
                              <span className="ti-source-txt">{item.source}</span>
                              {badge ? <span className="ti-clamp-tag">{badge}</span> : null}
                            </span>
                          </td>
                          <td className="ti-right ti-bold">{fmtWeight(item.weight_pct)}</td>
                          <td className="ti-right">
                            <span>{fmtPrice(showPx)}</span>
                            {item.dev_pct !== null && item.dev_pct !== undefined ? (
                              <span className={`${signedClass(item.dev_pct)}`} style={{ marginLeft: 4 }}>
                                ({fmtSigned(item.dev_pct)})
                              </span>
                            ) : null}
                          </td>
                          <td className={`ti-right ${signedClass(item.contrib_pct)}`}>
                            {fmtSigned(item.contrib_pct)}
                          </td>
                          <td className={`ti-right ${signedClass(impactVal)}`}>
                            {(item.weight_pct ?? 0) === 0 && item.restore_impact_pct !== null && item.restore_impact_pct !== undefined
                              ? `恢复 ${fmtSigned(item.restore_impact_pct)}`
                              : fmtSigned(item.drop_impact_pct)}
                          </td>
                        </tr>
                      );
                    })}
                  </tbody>
                </table>
              </div>

              <div className="ti-table-foot">
                <strong>变盘推演：</strong>
                {buildFooterNote(activeSnap, snapshots, buyLow, sellLow)}
              </div>
            </div>
          ) : null}

          {data?.missing_exchanges && data.missing_exchanges.length > 0 ? (
            <div style={{ display: "flex", alignItems: "center", gap: 6, flexWrap: "wrap", fontSize: 12 }}>
              <span className="ti-muted">暂缺：</span>
              {data.missing_exchanges.map((ex) => (
                <Tag key={ex} style={{ margin: 0 }}>
                  {displayEx(ex)}
                </Tag>
              ))}
            </div>
          ) : null}

          {data?.recent_changes && data.recent_changes.length > 0 ? (
            <Alert
              type="warning"
              showIcon
              message={`近 7 天检测到 ${displayEx(data.recent_changes[0].exchange)} 等交易所成分权重发生变动（共 ${data.recent_changes.length} 条）`}
            />
          ) : null}
        </div>
      )}
    </Drawer>
  );
}
