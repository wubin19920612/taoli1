import {
  CaretDownOutlined,
  CaretRightOutlined,
  CheckCircleOutlined,
  ExperimentOutlined,
  PlusCircleOutlined,
  StopOutlined,
  ThunderboltOutlined
} from "@ant-design/icons";
import { Button, Empty, Segmented, Space, Tag, Tooltip, Typography } from "antd";
import { useMemo, useState } from "react";
import type {
  HuiceV23AddedRow,
  HuiceV23BlockedRow,
  HuiceV23EvalDetail,
  HuiceV23MatchedRow,
  HuiceV23RouteMeta,
  HuiceV23ShadowComparison,
  TriageDossierQuery
} from "../../api/triage";
import "./HuiceV23ShadowComparePanel.css";

type CompareTab = "blocked" | "matched" | "added";

interface Props {
  shadow: HuiceV23ShadowComparison;
  onSelectRoute: (query: TriageDossierQuery) => void;
  variant?: "banner" | "sidebar";
  searchKeyword?: string;
  selectedRouteKey?: string | null;
}

const SUB_TRACK_TAG_COLOR: Record<string, string> = {
  SAME_EXCHANGE_USDC_PULSE: "purple",
  SAME_EXCHANGE_USDC_CARRY: "magenta",
  CROSS_USDC_ZERO_FX: "geekblue",
  DEX_ZERO_FEE_PULSE: "cyan",
  UNPRICED_LOCKED_TWAP: "gold",
  CORE45_RECALL: "volcano",
  MODE2_CONFLUENCE: "green",
  MODE3_INTERMEDIATE_HARVEST: "lime",
  MODE1_PULSE: "blue"
};

function fmtSignedPct(val: number | null | undefined, digits = 2): string {
  if (typeof val !== "number" || !Number.isFinite(val)) return "—";
  return `${val >= 0 ? "+" : ""}${val.toFixed(digits)}%`;
}

function fmtSignedBp(val: number | null | undefined, digits = 1): string {
  if (typeof val !== "number" || !Number.isFinite(val)) return "—";
  return `${val >= 0 ? "+" : ""}${val.toFixed(digits)}bp`;
}

function fmtWeights(weights?: number[]): string {
  if (!Array.isArray(weights) || weights.length === 0) return "—";
  return `[${weights.map((w) => Math.round(w * 100)).join("/")}%]`;
}

function fmtRouteLabel(route: HuiceV23RouteMeta): string {
  const bQuote = route.buy_quote && route.buy_quote !== "USDT" ? `(${route.buy_quote})` : "";
  const sQuote = route.sell_quote && route.sell_quote !== "USDT" ? `(${route.sell_quote})` : "";
  const bMt = route.buy_market_type === "spot" ? "现货" : "";
  const sMt = route.sell_market_type === "spot" ? "现货" : "";
  const bDex = route.buy_hl_dex && route.buy_hl_dex !== "main" ? `:${route.buy_hl_dex}` : "";
  const sDex = route.sell_hl_dex && route.sell_hl_dex !== "main" ? `:${route.sell_hl_dex}` : "";
  return `${route.buy_exchange}${bDex}${bMt}${bQuote} → ${route.sell_exchange}${sDex}${sMt}${sQuote}`;
}

function toDossierQuery(
  route: HuiceV23RouteMeta,
  symbol: string,
  pairType: string,
  strategyType: string,
  triggerMode?: string
): TriageDossierQuery {
  return {
    symbol: route.symbol || symbol,
    pair_type: route.pair_type || pairType || "FF",
    buy_exchange: route.buy_exchange,
    buy_market_type: String(route.buy_market_type || "future"),
    sell_exchange: route.sell_exchange,
    sell_market_type: String(route.sell_market_type || "future"),
    buy_raw_symbol: route.buy_raw_symbol || undefined,
    sell_raw_symbol: route.sell_raw_symbol || undefined,
    buy_hl_dex: route.buy_hl_dex || undefined,
    sell_hl_dex: route.sell_hl_dex || undefined,
    strategy_type: strategyType,
    trigger_mode: triggerMode
  };
}

export function HuiceV23ShadowComparePanel({
  shadow,
  onSelectRoute,
  variant = "banner",
  searchKeyword = "",
  selectedRouteKey = null
}: Props) {
  const [expanded, setExpanded] = useState(true);
  const [userTab, setUserTab] = useState<CompareTab | null>(null);
  const [trackFilter, setTrackFilter] = useState<string>("ALL");

  const isSidebar = variant === "sidebar";
  const summary = shadow.summary;
  const kw = searchKeyword.trim().toLowerCase();

  const matchesKeyword = (
    symbol: string,
    route: HuiceV23RouteMeta,
    extraTokens: Array<string | undefined | null>
  ): boolean => {
    if (!kw) return true;
    const hay = [
      symbol,
      route.buy_exchange,
      route.sell_exchange,
      route.buy_raw_symbol,
      route.sell_raw_symbol,
      ...extraTokens
    ]
      .filter(Boolean)
      .join(" ")
      .toLowerCase();
    return hay.includes(kw);
  };

  const blocked = useMemo(
    () =>
      (shadow.legacy_only_blocked ?? []).filter((r) =>
        matchesKeyword(r.symbol, r.route, [...(r.reject_badges ?? []), ...(r.reject_codes ?? [])])
      ),
    [shadow.legacy_only_blocked, kw]
  );
  const matched = useMemo(
    () =>
      (shadow.both_matched ?? []).filter((r) =>
        matchesKeyword(r.symbol, r.route, [r.v23.sub_track, r.v23.sub_track_badge, r.v23.preset_card_id])
      ),
    [shadow.both_matched, kw]
  );
  const added = useMemo(
    () =>
      (shadow.v23_only_added ?? []).filter((r) =>
        matchesKeyword(r.symbol, r.route, [r.v23.sub_track, r.v23.sub_track_badge, r.v23.preset_card_id])
      ),
    [shadow.v23_only_added, kw]
  );

  const isRowSelected = (routeKey: string, route: HuiceV23RouteMeta): boolean => {
    if (!selectedRouteKey) return false;
    if (routeKey === selectedRouteKey) return true;
    // 仅当 selectedRouteKey 是不含 raw_symbol 的 7 元回退键时按市场类型+DEX 兜底，避免同所双稳币/子 DEX 误多选高亮
    if (selectedRouteKey.includes("->")) return false;
    const bEx = (route.buy_exchange || "").trim().toLowerCase();
    const sEx = (route.sell_exchange || "").trim().toLowerCase();
    const bDex = bEx === "hyperliquid" ? (route.buy_hl_dex || "main").trim().toLowerCase() : "";
    const sDex = sEx === "hyperliquid" ? (route.sell_hl_dex || "main").trim().toLowerCase() : "";
    const scoped = `${(route.symbol || "").trim().toUpperCase()}|${bEx}|${String(route.buy_market_type || "future").toLowerCase()}|${bDex}|${sEx}|${String(route.sell_market_type || "future").toLowerCase()}|${sDex}`;
    return scoped === selectedRouteKey;
  };

  // 若用户未手动切页，自动落到首个非空对照桶，避免首屏空白
  const activeTab: CompareTab = useMemo(() => {
    if (userTab) return userTab;
    if (blocked.length > 0) return "blocked";
    if (matched.length > 0) return "matched";
    if (added.length > 0) return "added";
    return "added";
  }, [userTab, blocked.length, matched.length, added.length]);

  const availableTracks = useMemo(() => {
    const counts = new Map<string, { badge: string; count: number }>();
    for (const row of added) {
      const key = row.v23.sub_track || "MODE1_PULSE";
      const badge = row.v23.sub_track_badge || key;
      const cur = counts.get(key);
      counts.set(key, { badge, count: (cur?.count ?? 0) + 1 });
    }
    return Array.from(counts.entries());
  }, [added]);

  const effectiveTrackFilter = useMemo(() => {
    if (trackFilter === "ALL") return "ALL";
    return availableTracks.some(([key]) => key === trackFilter) ? trackFilter : "ALL";
  }, [trackFilter, availableTracks]);

  const filteredAdded = useMemo(() => {
    if (effectiveTrackFilter === "ALL") return added;
    return added.filter((row) => (row.v23.sub_track || "MODE1_PULSE") === effectiveTrackFilter);
  }, [added, effectiveTrackFilter]);

  const isModeActive = shadow.mode === "active";

  const renderBlockedCard = (row: HuiceV23BlockedRow) => {
    const query = toDossierQuery(
      row.route,
      row.symbol,
      row.pair_type,
      row.legacy.strategy_type,
      row.legacy.trigger_mode
    );
    const selected = isRowSelected(row.route_key, row.route);
    if (isSidebar) {
      return (
        <button
          key={row.route_key}
          type="button"
          className={`hv23-card is-blocked is-sidebar-card${selected ? " is-selected" : ""}`}
          data-testid="hv23-blocked-card"
          onClick={() => onSelectRoute(query)}
        >
          <div className="hv23-sb-row">
            <div className="hv23-sb-left">
              <strong className="hv23-sym">{row.symbol.replace(/USDT$/i, "")}</strong>
              <span className="hv23-sb-pill is-legacy">
                旧·{row.legacy.legacy_queue === "actionable" ? "待判" : "观察"}
              </span>
            </div>
            <span className="hv23-route hv23-mono">{fmtRouteLabel(row.route)}</span>
          </div>
          <div className="hv23-reject-row">
            {row.reject_badges.map((badge, idx) => (
              <Tag key={`${row.route_key}-rj-${idx}`} color="red" icon={<StopOutlined />} style={{ marginInlineEnd: 0 }}>
                {badge}
              </Tag>
            ))}
          </div>
          <div className="hv23-sb-metrics hv23-mono">
            <span>旧 {row.legacy.tier} V*{fmtSignedPct(row.legacy.v_star)}</span>
            <span>→ v2.3 V*{fmtSignedPct(row.v23.v_star)}</span>
            <span>开 {fmtSignedPct(row.legacy.open_spread_pct)}</span>
          </div>
          {row.v23.rejects && row.v23.rejects.length > 0 ? (
            <div className="hv23-detail-note hv23-clamp-2">
              {row.v23.rejects.map((r) => r.detail).join("；")}
            </div>
          ) : null}
        </button>
      );
    }
    return (
    <div key={row.route_key} className="hv23-card is-blocked" data-testid="hv23-blocked-card">
      <div className="hv23-card-top">
        <div className="hv23-card-title">
          <strong className="hv23-sym">{row.symbol}</strong>
          <Tag color="default">{row.pair_type}</Tag>
          <Tag color="blue">legacy 旧推 · {row.legacy.legacy_queue === "actionable" ? "待判" : "观察"}</Tag>
          <span className="hv23-route">{fmtRouteLabel(row.route)}</span>
        </div>
        <Button
          size="small"
          type="link"
          onClick={() => onSelectRoute(query)}
        >
          打开研判
        </Button>
      </div>

      <div className="hv23-reject-row">
        <span className="hv23-label-danger">v2.3 拦截拒因：</span>
        {row.reject_badges.map((badge, idx) => (
          <Tag key={`${row.route_key}-rj-${idx}`} color="red" icon={<StopOutlined />}>
            {badge}
          </Tag>
        ))}
      </div>

      <div className="hv23-meta-line">
        <span>
          旧引擎：<strong>{row.legacy.tier}</strong> · V*{" "}
          <span className="hv23-mono">{fmtSignedPct(row.legacy.v_star)}</span> · 开仓{" "}
          <span className="hv23-mono">{fmtSignedPct(row.legacy.open_spread_pct)}</span>
        </span>
        <span>
          v2.3 实算：V* <span className="hv23-mono">{fmtSignedPct(row.v23.v_star)}</span>
          {row.v23.max_bbo_bp !== undefined ? ` · BBO ${row.v23.max_bbo_bp.toFixed(1)}bp` : ""}
          {row.v23.h_star ? ` · H*=${row.v23.h_star}` : ""}
        </span>
      </div>

      {row.v23.rejects && row.v23.rejects.length > 0 ? (
        <div className="hv23-detail-note">
          {row.v23.rejects.map((r) => r.detail).join("；")}
        </div>
      ) : null}
    </div>
    );
  };

  const renderMatchedCard = (row: HuiceV23MatchedRow) => {
    const vDelta = row.deltas.v_star_delta_pct;
    const query = toDossierQuery(
      row.route,
      row.symbol,
      row.pair_type,
      row.legacy.strategy_type,
      row.v23.trigger_mode
    );
    const selected = isRowSelected(row.route_key, row.route);
    if (isSidebar) {
      return (
        <button
          key={row.route_key}
          type="button"
          className={`hv23-card is-matched is-sidebar-card${selected ? " is-selected" : ""}`}
          data-testid="hv23-matched-card"
          onClick={() => onSelectRoute(query)}
        >
          <div className="hv23-sb-row">
            <div className="hv23-sb-left">
              <strong className="hv23-sym">{row.symbol.replace(/USDT$/i, "")}</strong>
              <Tag color={row.v23.tier === "O" ? "orange" : "green"} style={{ marginInlineEnd: 0 }}>
                双中·{row.v23.tier === "O" ? "O观察" : row.v23.tier}
              </Tag>
              {row.v23.tradfi_offhours ? (
                <Tag color="warning" style={{ marginInlineEnd: 0 }}>
                  盘外休市
                </Tag>
              ) : null}
              {row.v23.reset_blackout ? (
                <Tag color="warning" style={{ marginInlineEnd: 0 }}>
                  整点防踩踏
                </Tag>
              ) : null}
              {row.v23.sub_track_badge ? (
                <Tag
                  color={SUB_TRACK_TAG_COLOR[row.v23.sub_track || ""] || "blue"}
                  style={{ marginInlineEnd: 0 }}
                >
                  {row.v23.sub_track_badge}
                </Tag>
              ) : null}
            </div>
            <span className="hv23-route hv23-mono">{fmtRouteLabel(row.route)}</span>
          </div>
          <div className="hv23-sb-ab hv23-mono">
            <div className="hv23-sb-ab-line is-legacy">
              <span>旧</span>
              <span>
                {row.legacy.tier} · V*{fmtSignedPct(row.legacy.v_star)} · {row.legacy.h_star} · {row.legacy.exec_mode} · {row.legacy.leverage ?? "—"}x
              </span>
            </div>
            <div className="hv23-sb-ab-line is-v23">
              <span>新</span>
              <span>
                {row.v23.tier} · V*{fmtSignedPct(row.v23.v_star)}
                {vDelta !== null ? (
                  <strong className={`hv23-delta ${vDelta >= 0 ? "is-pos" : "is-neg"}`}>
                    ({vDelta >= 0 ? "+" : ""}{vDelta.toFixed(2)}%)
                  </strong>
                ) : null}
                {" "}· H*={row.v23.h_star || "—"} · {row.v23.exec_mode} · {row.v23.leverage_int ?? 2}x {fmtWeights(row.v23.tranche_weights)}
              </span>
            </div>
          </div>
        </button>
      );
    }
    return (
      <div key={row.route_key} className="hv23-card is-matched" data-testid="hv23-matched-card">
        <div className="hv23-card-top">
          <div className="hv23-card-title">
            <strong className="hv23-sym">{row.symbol}</strong>
            <Tag color="default">{row.pair_type}</Tag>
            <Tag color={row.v23.tier === "O" ? "orange" : "green"} icon={<CheckCircleOutlined />}>
              新旧双命中 · {row.v23.tier === "O" ? "O 观察" : row.v23.tier}
            </Tag>
            {row.v23.tradfi_offhours ? <Tag color="warning">盘外休市</Tag> : null}
            {row.v23.reset_blackout ? <Tag color="warning">整点防踩踏</Tag> : null}
            {row.v23.sub_track_badge ? (
              <Tag color={SUB_TRACK_TAG_COLOR[row.v23.sub_track || ""] || "blue"}>
                {row.v23.sub_track_badge}
              </Tag>
            ) : null}
            <span className="hv23-route">{fmtRouteLabel(row.route)}</span>
          </div>
          <Button
            size="small"
            type="link"
            onClick={() => onSelectRoute(query)}
          >
            打开研判
          </Button>
        </div>

        <div className="hv23-ab-grid">
          <div className="hv23-ab-col is-legacy">
            <div className="hv23-ab-head">旧引擎 ({row.legacy.engine_version} · {row.legacy.params_hash})</div>
            <div className="hv23-ab-kv hv23-mono">
              <span>层级 / V*</span>
              <strong>
                {row.legacy.tier} / {fmtSignedPct(row.legacy.v_star)}
              </strong>
            </div>
            <div className="hv23-ab-kv hv23-mono">
              <span>视界 H*</span>
              <span>{row.legacy.h_star}</span>
            </div>
            <div className="hv23-ab-kv hv23-mono">
              <span>执行路由</span>
              <span>{row.legacy.exec_mode}</span>
            </div>
            <div className="hv23-ab-kv hv23-mono">
              <span>杠杆 / 分阶</span>
              <span>
                {row.legacy.leverage ?? "—"}x / {row.legacy.tranches} 阶
              </span>
            </div>
          </div>

          <div className="hv23-ab-col is-v23">
            <div className="hv23-ab-head">
              Huice v2.3 ({row.v23.preset_card_id || row.v23.sub_track})
            </div>
            <div className="hv23-ab-kv hv23-mono">
              <span>层级 / V*</span>
              <strong>
                {row.v23.tier} / {fmtSignedPct(row.v23.v_star)}
                {vDelta !== null ? (
                  <span className={`hv23-delta ${vDelta >= 0 ? "is-pos" : "is-neg"}`}>
                    {" "}
                    ({vDelta >= 0 ? "+" : ""}
                    {vDelta.toFixed(2)}%)
                  </span>
                ) : null}
              </strong>
            </div>
            <div className="hv23-ab-kv hv23-mono">
              <span>H*(x) 倒计时</span>
              <span>
                {row.v23.h_star || "—"} ({row.v23.hold_min ?? "—"}m · {row.v23.policy_label || row.v23.policy_tier})
              </span>
            </div>
            <div className="hv23-ab-kv hv23-mono">
              <span>MT/TT 路由</span>
              <span>
                {row.v23.exec_mode}
                {row.v23.maker_exchange ? ` (Maker=${row.v23.maker_exchange})` : ""}
              </span>
            </div>
            <div className="hv23-ab-kv hv23-mono">
              <span>杠杆 / 分阶</span>
              <span>
                int {row.v23.leverage_int ?? 2}x (等效 {row.v23.effective_leverage ?? 2}x) ·{" "}
                {fmtWeights(row.v23.tranche_weights)} · stepClose=[]
              </span>
            </div>
          </div>
        </div>
      </div>
    );
  };

  const renderAddedCard = (row: HuiceV23AddedRow) => {
    const query = toDossierQuery(
      row.route,
      row.symbol,
      row.pair_type,
      row.v23.sub_track === "SAME_EXCHANGE_USDC_CARRY" || row.v23.sub_track === "UNPRICED_LOCKED_TWAP"
        ? "FUNDING_CARRY"
        : "SPREAD_REVERSION",
      row.v23.trigger_mode
    );
    const selected = isRowSelected(row.route_key, row.route);
    if (isSidebar) {
      return (
        <button
          key={row.route_key}
          type="button"
          className={`hv23-card is-added is-sidebar-card${selected ? " is-selected" : ""}`}
          data-testid="hv23-added-card"
          onClick={() => onSelectRoute(query)}
        >
          <div className="hv23-sb-row">
            <div className="hv23-sb-left">
              <strong className="hv23-sym">{row.symbol.replace(/USDT$/i, "")}</strong>
              <Tag
                color={row.v23.tier === "S" ? "green" : row.v23.tier === "J" ? "gold" : "orange"}
                style={{ marginInlineEnd: 0 }}
              >
                {row.v23.tier === "O" ? "O 观察" : `${row.v23.tier} 级`}
              </Tag>
              {row.v23.tradfi_offhours ? (
                <Tag color="warning" style={{ marginInlineEnd: 0 }}>
                  盘外休市
                </Tag>
              ) : null}
              {row.v23.reset_blackout ? (
                <Tag color="warning" style={{ marginInlineEnd: 0 }}>
                  整点防踩踏
                </Tag>
              ) : null}
              {row.v23.sub_track_badge ? (
                <Tag
                  color={SUB_TRACK_TAG_COLOR[row.v23.sub_track || ""] || "purple"}
                  style={{ marginInlineEnd: 0 }}
                >
                  {row.v23.sub_track_badge}
                </Tag>
              ) : null}
            </div>
            <span className="hv23-sb-pill is-added">{row.shadow_badge || "[v2.3 新增]"}</span>
          </div>
          <div className="hv23-sb-row">
            <span className="hv23-route hv23-mono">{fmtRouteLabel(row.route)}</span>
            <span className="hv23-mono hv23-sb-spread">
              {fmtSignedPct(row.v23.open_spread_pct)} / {fmtSignedPct(row.v23.close_spread_pct)}
            </span>
          </div>
          <div className="hv23-sb-metrics hv23-mono">
            <span>V* <strong>{fmtSignedPct(row.v23.v_star)}</strong></span>
            <span>8h息 {fmtSignedBp(row.v23.carry_8h_bp)}</span>
            <span>H*={row.v23.h_star || "—"}</span>
            <span>{row.v23.exec_mode || "MT"} · {row.v23.leverage_int ?? 2}x</span>
          </div>
          {row.v23.reasons && row.v23.reasons.length > 0 ? (
            <div className="hv23-detail-note hv23-clamp-2">
              <ThunderboltOutlined style={{ marginRight: 3 }} />
              {row.v23.reasons.join(" ｜ ")}
            </div>
          ) : null}
        </button>
      );
    }
    return (
    <div key={row.route_key} className="hv23-card is-added" data-testid="hv23-added-card">
      <div className="hv23-card-top">
        <div className="hv23-card-title">
          <strong className="hv23-sym">{row.symbol}</strong>
          <Tag color="purple" icon={<PlusCircleOutlined />}>
            {row.shadow_badge || "[v2.3 影子新增]"}
          </Tag>
          {row.v23.sub_track_badge ? (
            <Tag color={SUB_TRACK_TAG_COLOR[row.v23.sub_track || ""] || "cyan"}>
              {row.v23.sub_track_badge}
            </Tag>
          ) : null}
          <Tag color={row.v23.tier === "S" ? "green" : row.v23.tier === "J" ? "gold" : "orange"}>
            {row.v23.tier === "O" ? "O 观察" : `${row.v23.tier} 级`}
          </Tag>
          {row.v23.tradfi_offhours ? <Tag color="warning">盘外休市</Tag> : null}
          {row.v23.reset_blackout ? <Tag color="warning">整点防踩踏</Tag> : null}
          <span className="hv23-route">{fmtRouteLabel(row.route)}</span>
        </div>
        <Button
          size="small"
          type="primary"
          ghost
          onClick={() => onSelectRoute(query)}
        >
          打开研判
        </Button>
      </div>

      <div className="hv23-metrics-strip hv23-mono">
        <span>
          V* <strong>{fmtSignedPct(row.v23.v_star)}</strong>
        </span>
        <span>
          开/平 <strong>{fmtSignedPct(row.v23.open_spread_pct)}</strong> /{" "}
          {fmtSignedPct(row.v23.close_spread_pct)}
        </span>
        <span>8h 净息 {fmtSignedBp(row.v23.carry_8h_bp)}</span>
        <span>
          H*(x) <strong>{row.v23.h_star || "—"}</strong> ({row.v23.hold_min ?? "—"}m)
        </span>
        <span>
          路由 <strong>{row.v23.exec_mode || "MT"}</strong>
          {row.v23.maker_exchange ? `·Maker=${row.v23.maker_exchange}` : ""}
        </span>
        <span>
          杠杆 int {row.v23.leverage_int ?? 2}x ({row.v23.effective_leverage ?? 2}x) ·{" "}
          {fmtWeights(row.v23.tranche_weights)}
        </span>
        {row.v23.preset_card_id ? <Tag color="default">{row.v23.preset_card_id}</Tag> : null}
      </div>

      {row.v23.reasons && row.v23.reasons.length > 0 ? (
        <div className="hv23-detail-note">
          <ThunderboltOutlined style={{ marginRight: 4 }} />
          {row.v23.reasons.join(" ｜ ")}
        </div>
      ) : null}
    </div>
    );
  };

  if (isSidebar) {
    return (
      <div
        className={`hv23-sidebar-root${isModeActive ? " is-active-mode" : " is-shadow-mode"}`}
        data-testid="huice-v23-shadow-panel"
      >
        <div className="hv23-sb-meta hv23-mono">
          <Tooltip
            title={`legacy:${summary.legacy_params_hash} vs v2.3:${summary.v23_params_hash} | Policy SHA256: ${summary.frozen_policy_sha256 || "185ff75fdd7df411"} | 拍 #${summary.tick_count}`}
          >
            <span className="hv23-sb-mode-chip">
              {isModeActive ? "ACTIVE" : "SHADOW"} · {summary.session}
            </span>
          </Tooltip>
          <span className="hv23-sb-cov" title="新解锁合约覆盖数">
            PERP {summary.bybit_perp_count} · USDC {summary.binance_usdc_count} · LT {summary.lighter_count}
          </span>
        </div>

        {summary.blackout_active ? (
          <div className="hv23-sb-blackout" title={summary.blackout_reason || undefined}>
            ⚠ 整点防踩踏窗（避开 :58~:01 市价追单）
          </div>
        ) : null}

        <Segmented
          block
          size="small"
          className="hv23-sb-subtabs"
          value={activeTab}
          onChange={(val) => setUserTab(val as CompareTab)}
          options={[
            {
              value: "blocked",
              label: (
                <span className="hv23-tab-item">
                  <span>新拦</span>
                  <span className="hv23-tab-badge is-blocked hv23-mono">{blocked.length}</span>
                </span>
              )
            },
            {
              value: "matched",
              label: (
                <span className="hv23-tab-item">
                  <span>双中</span>
                  <span className="hv23-tab-badge is-matched hv23-mono">{matched.length}</span>
                </span>
              )
            },
            {
              value: "added",
              label: (
                <span className="hv23-tab-item">
                  <span>新增</span>
                  <span className="hv23-tab-badge is-added hv23-mono">{added.length}</span>
                </span>
              )
            }
          ]}
        />

        {activeTab === "added" && availableTracks.length > 1 ? (
          <div className="hv23-sb-tracks">
            <Tag.CheckableTag
              checked={effectiveTrackFilter === "ALL"}
              onChange={() => setTrackFilter("ALL")}
            >
              全部({added.length})
            </Tag.CheckableTag>
            {availableTracks.map(([key, info]) => (
              <Tag.CheckableTag
                key={key}
                checked={effectiveTrackFilter === key}
                onChange={() => setTrackFilter(key)}
              >
                {info.badge}({info.count})
              </Tag.CheckableTag>
            ))}
          </div>
        ) : null}

        <div className="hv23-sb-cards">
          {activeTab === "blocked" ? (
            blocked.length > 0 ? (
              blocked.map(renderBlockedCard)
            ) : (
              <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description="暂无「旧推·新拦」" />
            )
          ) : activeTab === "matched" ? (
            matched.length > 0 ? (
              matched.map(renderMatchedCard)
            ) : (
              <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description="暂无「新旧双命中」" />
            )
          ) : filteredAdded.length > 0 ? (
            filteredAdded.map(renderAddedCard)
          ) : (
            <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description="暂无「旧漏·v2.3 新增」" />
          )}
        </div>
      </div>
    );
  }

  return (
    <section
      className={`hv23-compare-panel${isModeActive ? " is-active-mode" : " is-shadow-mode"}`}
      data-testid="huice-v23-shadow-panel"
    >
      <div className="hv23-panel-header">
        <div className="hv23-header-left">
          <button
            type="button"
            className="hv23-collapse-btn"
            onClick={() => setExpanded((v) => !v)}
            aria-expanded={expanded}
          >
            {expanded ? <CaretDownOutlined /> : <CaretRightOutlined />}
          </button>
          <ExperimentOutlined className="hv23-icon" />
          <span className="hv23-title">Huice v2.3 双轨实时对照</span>
          <Tag color={isModeActive ? "green" : "purple"}>
            {isModeActive ? "ACTIVE 接管中" : "SHADOW 影子并行（旧推荐照常）"}
          </Tag>
          <Tooltip
            title={`旧引擎: ${summary.legacy_engine_version} (${summary.legacy_params_hash}) | 新引擎: ${summary.v23_engine_version} (${summary.v23_params_hash}) | Policy SHA256: ${summary.frozen_policy_sha256 || "185ff75fdd7df411"}`}
          >
            <span className="hv23-hash-pill hv23-mono">
              legacy:{summary.legacy_params_hash} vs v2.3:{summary.v23_params_hash}
            </span>
          </Tooltip>
          <Tag color={summary.blackout_active ? "warning" : "default"}>
            {summary.blackout_active
              ? `整点防踩踏 (${summary.blackout_reason})`
              : `${summary.session} · ${summary.settle_tier}`}
          </Tag>
        </div>

        <div className="hv23-header-right hv23-mono">
          <span title="实时采集行情池覆盖统计">
            行情 {summary.markets_seen} · Bybit*PERP {summary.bybit_perp_count} · BN*USDC{" "}
            {summary.binance_usdc_count} · Lighter {summary.lighter_count} · 拍 #{summary.tick_count}
          </span>
          <Button size="small" type="text" onClick={() => setExpanded((v) => !v)}>
            {expanded ? "收起" : "展开"}
          </Button>
        </div>
      </div>

      {expanded ? (
        <div className="hv23-panel-body">
          <div className="hv23-tabs-bar">
            <Segmented
              value={activeTab}
              onChange={(val) => setUserTab(val as CompareTab)}
              options={[
                {
                  value: "blocked",
                  label: (
                    <span className="hv23-tab-item">
                      <span>① 旧推·新拦</span>
                      <span className="hv23-tab-badge is-blocked hv23-mono">{blocked.length}</span>
                    </span>
                  )
                },
                {
                  value: "matched",
                  label: (
                    <span className="hv23-tab-item">
                      <span>② 新旧双命中</span>
                      <span className="hv23-tab-badge is-matched hv23-mono">{matched.length}</span>
                    </span>
                  )
                },
                {
                  value: "added",
                  label: (
                    <span className="hv23-tab-item">
                      <span>③ 旧漏·v2.3 新增</span>
                      <span className="hv23-tab-badge is-added hv23-mono">{added.length}</span>
                    </span>
                  )
                }
              ]}
            />

            {activeTab === "added" && availableTracks.length > 0 ? (
              <Space wrap size={4} className="hv23-track-filters">
                <Tag.CheckableTag
                  checked={effectiveTrackFilter === "ALL"}
                  onChange={() => setTrackFilter("ALL")}
                >
                  全部 ({added.length})
                </Tag.CheckableTag>
                {availableTracks.map(([key, info]) => (
                  <Tag.CheckableTag
                    key={key}
                    checked={effectiveTrackFilter === key}
                    onChange={() => setTrackFilter(key)}
                  >
                    {info.badge} ({info.count})
                  </Tag.CheckableTag>
                ))}
              </Space>
            ) : (
              <Typography.Text type="secondary" style={{ fontSize: 12 }}>
                旧待判 {summary.legacy_actionable_count} · 旧观察 {summary.legacy_watch_count} · v2.3 命中{" "}
                {summary.v23_total_count}
              </Typography.Text>
            )}
          </div>

          <div className="hv23-list-scroll">
            {activeTab === "blocked" ? (
              blocked.length > 0 ? (
                blocked.map(renderBlockedCard)
              ) : (
                <Empty
                  image={Empty.PRESENTED_IMAGE_SIMPLE}
                  description="本拍暂无「旧推·新拦」差异（旧队列推荐均通过 v2.3 门禁或旧队列当前为空）"
                />
              )
            ) : activeTab === "matched" ? (
              matched.length > 0 ? (
                matched.map(renderMatchedCard)
              ) : (
                <Empty
                  image={Empty.PRESENTED_IMAGE_SIMPLE}
                  description="本拍暂无「新旧双命中」重叠标的"
                />
              )
            ) : filteredAdded.length > 0 ? (
              filteredAdded.map(renderAddedCard)
            ) : (
              <Empty
                image={Empty.PRESENTED_IMAGE_SIMPLE}
                description="本拍暂无「旧漏·v2.3 新增」机会（行情采集就绪后每 5s 自动刷新）"
              />
            )}
          </div>
        </div>
      ) : null}
    </section>
  );
}

interface DossierStripProps {
  blocked?: HuiceV23BlockedRow | null;
  matched?: HuiceV23MatchedRow | null;
  added?: HuiceV23AddedRow | null;
  routeEval?: HuiceV23EvalDetail | null;
}

export function HuiceV23DossierCompareStrip({ blocked, matched, added, routeEval }: DossierStripProps) {
  if (matched) {
    const vDelta = matched.deltas.v_star_delta_pct;
    return (
      <div className="hv23-dossier-strip is-matched" data-testid="hv23-dossier-compare-strip">
        <div className="hv23-ds-head">
          <Tag color={matched.v23.tier === "O" ? "orange" : "green"} icon={<CheckCircleOutlined />} style={{ marginInlineEnd: 0 }}>
            Huice v2.3 双命中对照{matched.v23.tier === "O" ? " · O观察" : ""}
          </Tag>
          {matched.v23.tradfi_offhours ? (
            <Tag color="warning" style={{ marginInlineEnd: 0 }}>
              盘外休市·慎扛隔夜
            </Tag>
          ) : null}
          {matched.v23.reset_blackout ? (
            <Tag color="warning" style={{ marginInlineEnd: 0 }}>
              整点防踩踏
            </Tag>
          ) : null}
          {matched.v23.sub_track_badge ? (
            <Tag
              color={SUB_TRACK_TAG_COLOR[matched.v23.sub_track || ""] || "blue"}
              style={{ marginInlineEnd: 0 }}
            >
              {matched.v23.sub_track_badge}
            </Tag>
          ) : null}
          <span className="hv23-mono hv23-ds-preset">{matched.v23.preset_card_id || matched.v23.sub_track}</span>
        </div>
        <div className="hv23-ab-grid">
          <div className="hv23-ab-col is-legacy">
            <div className="hv23-ab-head">旧引擎 ({matched.legacy.params_hash})</div>
            <div className="hv23-ab-kv hv23-mono">
              <span>层 / V*</span>
              <strong>{matched.legacy.tier} / {fmtSignedPct(matched.legacy.v_star)}</strong>
            </div>
            <div className="hv23-ab-kv hv23-mono">
              <span>视界 / 路由</span>
              <span>{matched.legacy.h_star} · {matched.legacy.exec_mode} · {matched.legacy.leverage ?? "—"}x/{matched.legacy.tranches}阶</span>
            </div>
          </div>
          <div className="hv23-ab-col is-v23">
            <div className="hv23-ab-head">Huice v2.3 ({matched.v23.params_hash})</div>
            <div className="hv23-ab-kv hv23-mono">
              <span>层 / V*</span>
              <strong>
                {matched.v23.tier} / {fmtSignedPct(matched.v23.v_star)}
                {vDelta !== null ? (
                  <span className={`hv23-delta ${vDelta >= 0 ? "is-pos" : "is-neg"}`}>
                    {" "}({vDelta >= 0 ? "+" : ""}{vDelta.toFixed(2)}%)
                  </span>
                ) : null}
              </strong>
            </div>
            <div className="hv23-ab-kv hv23-mono">
              <span>H* / 路由 / 杠杆</span>
              <span>
                {matched.v23.h_star || "—"}({matched.v23.hold_min ?? "—"}m) · {matched.v23.exec_mode} · int {matched.v23.leverage_int ?? 2}x {fmtWeights(matched.v23.tranche_weights)} · stepClose=[]
              </span>
            </div>
          </div>
        </div>
      </div>
    );
  }

  if (blocked) {
    return (
      <div className="hv23-dossier-strip is-blocked" data-testid="hv23-dossier-compare-strip">
        <div className="hv23-ds-head">
          <Tag color="red" icon={<StopOutlined />} style={{ marginInlineEnd: 0 }}>
            旧推 · v2.3 拦截
          </Tag>
          {blocked.reject_badges.map((b, i) => (
            <Tag key={`ds-rj-${i}`} color="red" style={{ marginInlineEnd: 0 }}>
              {b}
            </Tag>
          ))}
          <span className="hv23-mono hv23-ds-preset">
            旧 {blocked.legacy.tier} V*{fmtSignedPct(blocked.legacy.v_star)} → v2.3 V*{fmtSignedPct(blocked.v23.v_star)}
          </span>
        </div>
        {blocked.v23.rejects && blocked.v23.rejects.length > 0 ? (
          <div className="hv23-detail-note">{blocked.v23.rejects.map((r) => r.detail).join("；")}</div>
        ) : null}
      </div>
    );
  }

  if (added) {
    return (
      <div className="hv23-dossier-strip is-added" data-testid="hv23-dossier-compare-strip">
        <div className="hv23-ds-head">
          <Tag color="purple" icon={<PlusCircleOutlined />} style={{ marginInlineEnd: 0 }}>
            {added.shadow_badge || "[v2.3 影子新增]"}
          </Tag>
          {added.v23.tradfi_offhours ? (
            <Tag color="warning" style={{ marginInlineEnd: 0 }}>
              盘外休市·慎扛隔夜
            </Tag>
          ) : null}
          {added.v23.reset_blackout ? (
            <Tag color="warning" style={{ marginInlineEnd: 0 }}>
              整点防踩踏
            </Tag>
          ) : null}
          {added.v23.sub_track_badge ? (
            <Tag
              color={SUB_TRACK_TAG_COLOR[added.v23.sub_track || ""] || "cyan"}
              style={{ marginInlineEnd: 0 }}
            >
              {added.v23.sub_track_badge}
            </Tag>
          ) : null}
          <span className="hv23-mono hv23-ds-preset">
            {added.v23.tier} 级 · V* {fmtSignedPct(added.v23.v_star)} · H*={added.v23.h_star || "—"}({added.v23.hold_min ?? "—"}m) · {added.v23.exec_mode || "MT"} · int {added.v23.leverage_int ?? 2}x {fmtWeights(added.v23.tranche_weights)} · stepClose=[]
          </span>
        </div>
        {added.v23.reasons && added.v23.reasons.length > 0 ? (
          <div className="hv23-detail-note">
            <ThunderboltOutlined style={{ marginRight: 4 }} />
            {added.v23.reasons.join(" ｜ ")}
          </div>
        ) : null}
      </div>
    );
  }

  if (routeEval && !routeEval.passed && routeEval.rejects && routeEval.rejects.length > 0) {
    return (
      <div className="hv23-dossier-strip is-blocked" data-testid="hv23-dossier-compare-strip">
        <div className="hv23-ds-head">
          <Tag color="red" icon={<StopOutlined />} style={{ marginInlineEnd: 0 }}>
            v2.3 评估拦截
          </Tag>
          {routeEval.rejects.map((r, i) => (
            <Tag key={`ev-rj-${i}`} color="red" style={{ marginInlineEnd: 0 }}>
              {r.label}
            </Tag>
          ))}
        </div>
        <div className="hv23-detail-note">{routeEval.rejects.map((r) => r.detail).join("；")}</div>
      </div>
    );
  }

  return null;
}
