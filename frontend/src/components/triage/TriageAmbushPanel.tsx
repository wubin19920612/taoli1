import { ArrowLeftOutlined, LineChartOutlined, ReloadOutlined, RiseOutlined } from "@ant-design/icons";
import { Alert, Button, Checkbox, Empty, Modal, Spin, Switch, Tag, Tooltip, message } from "antd";
import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  confirmWebAstroDraft,
  getTriageAmbush,
  previewWebAstroDraft,
  type AmbushBoardResponse,
  type AmbushDraftPrefill,
  type AmbushFilterMode,
  type AmbushPairItem,
  type AmbushPlanView,
  type AmbushStepOpenPrefill,
  type TriageSignalRoute
} from "../../api/triage";
import "./TriageAmbushPanel.css";

export interface TriageAmbushDraftSelection {
  item: AmbushPairItem;
  planKind: "A" | "B";
  plan: AmbushPlanView;
  prefill: AmbushDraftPrefill;
  stepOpenPrefill: AmbushStepOpenPrefill | null;
  useStepOpen: boolean;
}

export interface TriageAmbushPanelProps {
  active?: boolean;
  compact?: boolean;
  stealthMode?: boolean;
  createStateByKey?: Record<string, "creating" | "created" | "unknown">;
  onBack?: () => void;
  onInspectRoute: (route: TriageSignalRoute) => void;
  onOpenChart: (route: TriageSignalRoute) => void;
  onOpenDraft: (selection: TriageAmbushDraftSelection) => void;
  onBoardLoaded?: (resp: AmbushBoardResponse) => void;
}

interface BatchSelectedItem {
  key: string; // route_key 唯一去重
  symbol: string;
  planKind: "A" | "B";
  directionLabel: string;
  prefill: AmbushDraftPrefill;
  stepOpenPrefill: AmbushStepOpenPrefill | null;
  useStepOpen: boolean;
  negativeTicketWarning: string | null;
}

interface BatchResultRow {
  key: string;
  symbol: string;
  planKind: "A" | "B";
  directionLabel: string;
  state: "pending" | "running" | "success" | "dry_run_ok" | "skipped" | "failed";
  detail: string;
}

const FILTER_OPTIONS: Array<{ key: AmbushFilterMode; label: string }> = [
  { key: "all", label: "全部" },
  { key: "flat", label: "平地待发" },
  { key: "rising", label: "溢价抬头" },
  { key: "volcano", label: "多波活火山" }
];

const PLAN_STATUS_META: Record<string, { label: string; color: string }> = {
  READY: { label: "可建卡", color: "green" },
  WAIT_FLAT: { label: "等平地", color: "default" },
  NEUTRAL_WAIT: { label: "中性观望", color: "default" },
  PRICED_IN: { label: "已抢跑", color: "orange" },
  COST_TOO_HIGH: { label: "成本偏高", color: "orange" },
  REGIME_CONFLICT: { label: "状态冲突", color: "orange" },
  TOXIC: { label: "毒路线", color: "red" },
  MUTED_DIRECTION: { label: "已静音", color: "default" },
  INVALIDATED: { label: "已失效", color: "red" }
};

const STAGE_LABEL: Record<string, string> = {
  flat: "平地待发",
  rising: "溢价抬头",
  volcano: "多波活火山"
};

function fmtSigned(v: number | null | undefined, digits = 2): string {
  if (typeof v !== "number" || !Number.isFinite(v)) return "—";
  return `${v >= 0 ? "+" : ""}${v.toFixed(digits)}%`;
}

function fmtSymShort(sym: string): string {
  const up = (sym || "").toUpperCase();
  return up.endsWith("USDT") && up.length > 4 ? up.slice(0, -4) : up;
}

function fmtToken(tok: string): string {
  if (!tok) return "—";
  if (tok === "hl:") return "HL";
  if (tok.startsWith("hl:")) return `HL:${tok.slice(3)}`;
  return tok.toUpperCase();
}

function buildRouteFromItem(item: AmbushPairItem): TriageSignalRoute {
  const pref = item.plan_b.draft_prefill || item.plan_a.draft_prefill;
  if (pref) {
    return {
      symbol: item.symbol,
      pair_type: pref.pair_type,
      buy_exchange: pref.buy_exchange,
      buy_market_type: pref.buy_market_type || "future",
      buy_raw_symbol: pref.buy_raw_symbol ?? null,
      buy_hl_dex: pref.buy_hl_dex ?? null,
      sell_exchange: pref.sell_exchange,
      sell_market_type: pref.sell_market_type || "future",
      sell_raw_symbol: pref.sell_raw_symbol ?? null,
      sell_hl_dex: pref.sell_hl_dex ?? null
    };
  }
  return {
    symbol: item.symbol,
    pair_type: "FF",
    buy_exchange: item.legs.x.exchange,
    buy_market_type: "future",
    buy_raw_symbol: item.legs.x.raw_symbol || null,
    buy_hl_dex: item.legs.x.hl_dex ?? null,
    sell_exchange: item.legs.y.exchange,
    sell_market_type: "future",
    sell_raw_symbol: item.legs.y.raw_symbol || null,
    sell_hl_dex: item.legs.y.hl_dex ?? null
  };
}

function SparklineMini({ values }: { values: Array<number | null> }) {
  const pts = useMemo(() => {
    const valid = values.filter((v): v is number => typeof v === "number" && Number.isFinite(v));
    if (valid.length < 2) return "";
    const maxV = Math.max(...valid, 1.0);
    const w = 120;
    const h = 20;
    const segs: string[] = [];
    values.forEach((v, idx) => {
      if (typeof v !== "number" || !Number.isFinite(v)) return;
      const x = (idx / Math.max(1, values.length - 1)) * w;
      const y = h - Math.max(0, Math.min(1, v / maxV)) * (h - 2) - 1;
      segs.push(`${x.toFixed(1)},${y.toFixed(1)}`);
    });
    return segs.join(" ");
  }, [values]);

  if (!pts) return null;
  return (
    <svg width="120" height="20" viewBox="0 0 120 20" aria-hidden="true" style={{ flexShrink: 0 }}>
      <polyline fill="none" stroke="var(--triage-accent)" strokeWidth="1.5" points={pts} />
    </svg>
  );
}

export function TriageAmbushPanel({
  active = true,
  compact = false,
  stealthMode = false,
  createStateByKey,
  onBack,
  onInspectRoute,
  onOpenChart,
  onOpenDraft,
  onBoardLoaded
}: TriageAmbushPanelProps) {
  const [filter, setFilter] = useState<AmbushFilterMode>("all");
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [board, setBoard] = useState<AmbushBoardResponse | null>(null);
  // 每个 pair_key 的剧本 B 是否启用 3 档 stepOpen（默认单档 T2）
  const [stepOpenByPair, setStepOpenByPair] = useState<Record<string, boolean>>({});
  // 跨路线 / A+B 批量勾选（键 = route_key，同一条逻辑路线不会重复勾选）
  const [selectedMap, setSelectedMap] = useState<Record<string, BatchSelectedItem>>({});
  const [batchModalOpen, setBatchModalOpen] = useState(false);
  const [batchDryRun, setBatchDryRun] = useState(false);
  const [batchRunning, setBatchRunning] = useState(false);
  const [batchResults, setBatchResults] = useState<BatchResultRow[]>([]);

  const abortRef = useRef<AbortController | null>(null);
  const reqSeqRef = useRef(0);

  const loadBoard = useCallback(
    async (targetFilter: AmbushFilterMode) => {
      abortRef.current?.abort();
      const ctrl = new AbortController();
      abortRef.current = ctrl;
      const seq = ++reqSeqRef.current;
      setLoading(true);
      setError(null);
      try {
        const resp = await getTriageAmbush(targetFilter, 60, ctrl.signal);
        if (ctrl.signal.aborted || seq !== reqSeqRef.current) return;
        setBoard(resp);
        // 刷新后按 route_key 自动重绑最新 prefill/方向，已消失或变向/不可执行的条目自动清除，防止 120s 刷新绕过过期护栏
        setSelectedMap((prev) => {
          const entries = Object.entries(prev);
          if (entries.length === 0) return prev;
          const liveByKey = new Map<string, { item: AmbushPairItem; planKind: "A" | "B"; plan: AmbushPlanView }>();
          for (const it of resp.items) {
            if (it.plan_a.executable && it.plan_a.draft_prefill) {
              const ka = it.plan_a.route_key || `${it.pair_key}:A`;
              liveByKey.set(ka, { item: it, planKind: "A", plan: it.plan_a });
            }
            if (it.plan_b.executable && it.plan_b.draft_prefill) {
              const kb = it.plan_b.route_key || `${it.pair_key}:B`;
              liveByKey.set(kb, { item: it, planKind: "B", plan: it.plan_b });
            }
          }
          const next: Record<string, BatchSelectedItem> = {};
          for (const [k, oldSel] of entries) {
            const hit = liveByKey.get(k);
            if (!hit || hit.planKind !== oldSel.planKind || !hit.plan.draft_prefill) continue;
            const nextDir = `${fmtToken(hit.plan.buy_token)} → ${fmtToken(hit.plan.sell_token)}`;
            if (nextDir !== oldSel.directionLabel) continue;
            next[k] = {
              ...oldSel,
              prefill: hit.plan.draft_prefill,
              stepOpenPrefill: hit.plan.step_open_prefill ?? null,
              useStepOpen: oldSel.useStepOpen && Boolean(hit.plan.step_open_prefill),
              negativeTicketWarning: hit.plan.negative_ticket_warning ?? null
            };
          }
          return next;
        });
        onBoardLoaded?.(resp);
      } catch (err) {
        if (ctrl.signal.aborted || seq !== reqSeqRef.current) return;
        setError(err instanceof Error ? err.message : "结构埋伏池加载失败");
      } finally {
        if (!ctrl.signal.aborted && seq === reqSeqRef.current) {
          setLoading(false);
        }
      }
    },
    [onBoardLoaded]
  );

  useEffect(() => {
    if (!active) return;
    void loadBoard(filter);
    return () => {
      abortRef.current?.abort();
    };
  }, [active, filter, loadBoard]);

  const ensureFreshBoardBeforeSubmit = useCallback(async (): Promise<boolean> => {
    if (!board) return false;
    const ageMs = Date.now() - (board.generated_at_ms || 0);
    if (ageMs <= 120_000) return true;
    message.info("埋伏池快照已超过 120 秒，正在自动刷新方向与点位…");
    await loadBoard(filter);
    return false;
  }, [board, filter, loadBoard]);

  const toggleSelectPlan = (
    item: AmbushPairItem,
    planKind: "A" | "B",
    plan: AmbushPlanView,
    checked: boolean
  ) => {
    if (!plan.executable || !plan.draft_prefill) return;
    const key = plan.route_key || `${item.pair_key}:${planKind}`;
    setSelectedMap((prev) => {
      const next = { ...prev };
      if (!checked) {
        delete next[key];
      } else {
        const useStep = planKind === "B" && Boolean(stepOpenByPair[item.pair_key]) && Boolean(plan.step_open_prefill);
        next[key] = {
          key,
          symbol: item.symbol,
          planKind,
          directionLabel: `${fmtToken(plan.buy_token)} → ${fmtToken(plan.sell_token)}`,
          prefill: plan.draft_prefill!,
          stepOpenPrefill: plan.step_open_prefill ?? null,
          useStepOpen: useStep,
          negativeTicketWarning: plan.negative_ticket_warning ?? null
        };
      }
      return next;
    });
  };

  const handleSingleCreateClick = async (item: AmbushPairItem, planKind: "A" | "B", plan: AmbushPlanView) => {
    if (!plan.executable || !plan.draft_prefill) return;
    const stillFresh = await ensureFreshBoardBeforeSubmit();
    if (!stillFresh) return;

    const useStep = planKind === "B" && Boolean(stepOpenByPair[item.pair_key]) && Boolean(plan.step_open_prefill);
    const launch = () => {
      onOpenDraft({
        item,
        planKind,
        plan,
        prefill: plan.draft_prefill!,
        stepOpenPrefill: useStep ? (plan.step_open_prefill ?? null) : null,
        useStepOpen: useStep
      });
    };

    if (plan.toxic?.flag && !plan.toxic.prefill_blocked) {
      Modal.confirm({
        title: "毒路线二次确认",
        content: `${item.symbol} 该方向近 72h 4h 均亏 ${fmtSigned(plan.toxic.mean_pnl_4h_pct)}（n=${plan.toxic.n}），确认仍直接创建暂停卡？${
          plan.toxic.alt_safe_route_hint ? ` 建议优先查看兄弟路线：${plan.toxic.alt_safe_route_hint}` : ""
        }`,
        okText: "继续建暂停卡",
        cancelText: "取消",
        onOk: launch
      });
      return;
    }
    launch();
  };

  const selectedList = useMemo(() => Object.values(selectedMap), [selectedMap]);

  const handleRunBatchCreate = async () => {
    if (selectedList.length === 0 || batchRunning) return;
    const stillFresh = await ensureFreshBoardBeforeSubmit();
    if (!stillFresh) return;

    setBatchRunning(true);
    const initRows: BatchResultRow[] = selectedList.map((it) => ({
      key: it.key,
      symbol: it.symbol,
      planKind: it.planKind,
      directionLabel: it.directionLabel,
      state: "pending",
      detail: "等待提交"
    }));
    setBatchResults(initRows);

    const updateRow = (idx: number, patch: Partial<BatchResultRow>) => {
      setBatchResults((prev) => prev.map((r, i) => (i === idx ? { ...r, ...patch } : r)));
    };

    // 严格串行逐张调用既有预览+确认接口，逐卡回显成功/跳过/冲突，零静默吞错
    for (let i = 0; i < selectedList.length; i++) {
      const entry = selectedList[i];
      updateRow(i, { state: "running", detail: "正在校验并预览暂停卡…" });
      try {
        const pref = entry.prefill;
        const stepTiers =
          entry.useStepOpen && entry.stepOpenPrefill && entry.stepOpenPrefill.tiers.length === 3
            ? entry.stepOpenPrefill.tiers
            : undefined;
        const openPct = stepTiers ? stepTiers[0].open_pct : pref.open_spread_pct;
        const preview = await previewWebAstroDraft({
          symbol: pref.symbol,
          pair_type: pref.pair_type,
          pair_name: pref.pair_name,
          buy_exchange: pref.buy_exchange,
          sell_exchange: pref.sell_exchange,
          card_variant: pref.card_variant,
          open_spread_pct: openPct,
          close_spread_pct: pref.close_spread_pct,
          max_trade_usdt: pref.max_trade_usdt,
          min_notional: pref.min_notional,
          max_notional: pref.max_notional,
          leverage: pref.leverage,
          disable_close: pref.disable_close || openPct < 0,
          strategy_intent: pref.strategy_intent,
          buy_raw_symbol: pref.buy_raw_symbol,
          sell_raw_symbol: pref.sell_raw_symbol,
          buy_market_type: pref.buy_market_type,
          sell_market_type: pref.sell_market_type,
          buy_hl_dex: pref.buy_hl_dex,
          sell_hl_dex: pref.sell_hl_dex,
          regression_value: pref.pair_type === "FR" ? pref.regression_value : undefined,
          rate_multiply: pref.pair_type === "FR" ? pref.rate_multiply : undefined,
          step_open_tiers: stepTiers
        });

        if (preview.expected_action !== "CREATE_PAUSED" && !batchDryRun) {
          updateRow(i, {
            state: "skipped",
            detail: `命中同路线现存暂停卡（${preview.conflict_reason || preview.expected_action}），批量模式默认跳过防误覆盖`
          });
          continue;
        }

        const confirm = await confirmWebAstroDraft(preview.draft_id, {
          confirm_pair_name: preview.pair_name,
          expected_action: preview.expected_action,
          dry_run: batchDryRun
        });
        updateRow(i, {
          state: batchDryRun ? "dry_run_ok" : "success",
          detail: batchDryRun
            ? `演练通过 (${preview.pair_name}${stepTiers ? " · 3档stepOpen" : ""})`
            : confirm.message || `已创建暂停卡 ID: ${confirm.card_id || "—"}`
        });
      } catch (err) {
        const msg = err instanceof Error ? err.message : String(err);
        const isConflict = msg.includes("409") || msg.includes("已存在") || msg.includes("冲突");
        updateRow(i, {
          state: isConflict ? "skipped" : "failed",
          detail: msg
        });
      }
    }
    setBatchRunning(false);
  };

  const renderPlanBox = (item: AmbushPairItem, planKind: "A" | "B", plan: AmbushPlanView) => {
    const meta = PLAN_STATUS_META[plan.status] || { label: plan.status, color: "default" };
    const selKey = plan.route_key || `${item.pair_key}:${planKind}`;
    const isChecked = Boolean(selectedMap[selKey]);
    const hasStep = planKind === "B" && Boolean(plan.step_open_prefill && plan.step_open_prefill.tiers.length === 3);
    const useStep = hasStep && Boolean(stepOpenByPair[item.pair_key]);
    const dirTxt = plan.buy_token && plan.sell_token
      ? `${planKind === "A" ? "多" : "买"} ${fmtToken(plan.buy_token)} → ${planKind === "A" ? "空" : "卖"} ${fmtToken(plan.sell_token)}`
      : "等待方向确认";

    return (
      <div
        className={`triage-ambush-plan-box ${planKind === "A" ? "is-plan-a" : "is-plan-b"}`}
        data-testid={`ambush-plan-${planKind.toLowerCase()}-${item.symbol}`}
      >
        <div className="triage-ambush-plan-head">
          <strong style={{ color: planKind === "A" ? "var(--triage-success)" : "var(--triage-link)" }}>
            {planKind === "A" ? "📌 剧本 A · 平地吃拉阔" : "🎯 剧本 B · 高位接针回归"}
          </strong>
          <Tag color={stealthMode ? "default" : meta.color} style={{ margin: 0, fontSize: 11 }}>
            {meta.label}
          </Tag>
        </div>

        <div className="triage-ambush-plan-dir">{dirTxt}</div>

        <div className="triage-ambush-metrics-row">
          <span>E {fmtSigned(plan.prem_edge_pct)}</span>
          {planKind === "B" && plan.rho !== null && plan.rho !== undefined ? (
            <span>ρ {(plan.rho * 100).toFixed(0)}%</span>
          ) : null}
          <span>C_h {fmtSigned(plan.carry_h_pct, 3)}/h</span>
          <span>分 {plan.score_prem >= 0 ? "+" : ""}{plan.score_prem.toFixed(1)}</span>
        </div>

        {plan.tiers.length > 0 ? (
          <div className="triage-ambush-tiers">
            {plan.tiers.map((t) => (
              <span key={t.label} className="triage-ambush-tier-pill">
                {t.label} 开{fmtSigned(t.open_pct)} / 清{fmtSigned(t.close_pct)}
                {typeof t.ev_pct === "number" ? ` EV${fmtSigned(t.ev_pct)}` : ""}
              </span>
            ))}
          </div>
        ) : null}

        {hasStep ? (
          <div className="triage-ambush-mode-toggle" data-testid={`ambush-step-toggle-${item.symbol}`}>
            <button
              type="button"
              className={`triage-ambush-pill${!useStep ? " is-active" : ""}`}
              onClick={() => {
                setStepOpenByPair((p) => ({ ...p, [item.pair_key]: false }));
                setSelectedMap((prev) =>
                  prev[selKey] ? { ...prev, [selKey]: { ...prev[selKey], useStepOpen: false } } : prev
                );
              }}
            >
              单档(T2)
            </button>
            <button
              type="button"
              className={`triage-ambush-pill${useStep ? " is-active" : ""}`}
              onClick={() => {
                setStepOpenByPair((p) => ({ ...p, [item.pair_key]: true }));
                setSelectedMap((prev) =>
                  prev[selKey] && plan.step_open_prefill
                    ? { ...prev, [selKey]: { ...prev[selKey], useStepOpen: true, stepOpenPrefill: plan.step_open_prefill } }
                    : prev
                );
              }}
            >
              3档 stepOpen (30/30/40)
            </button>
          </div>
        ) : null}

        {plan.negative_ticket && plan.negative_ticket_warning ? (
          <div className="triage-ambush-warn-line" data-testid={`ambush-neg-ticket-${item.symbol}`}>
            {plan.negative_ticket_warning}
          </div>
        ) : null}

        {plan.toxic?.flag ? (
          <div className="triage-ambush-warn-line">
            ☠ 毒路线 (n={plan.toxic.n}, 4h均{fmtSigned(plan.toxic.mean_pnl_4h_pct)})
            {plan.toxic.alt_safe_route_hint ? ` · 推荐改看 ${plan.toxic.alt_safe_route_hint}` : ""}
          </div>
        ) : null}

        {plan.invalidation?.state === "invalidated" && plan.invalidation.reasons.length > 0 ? (
          <div className="triage-ambush-warn-line">
            失效：{plan.invalidation.reasons.join("；")}
          </div>
        ) : null}

        {!plan.executable && plan.block_reason ? (
          <div style={{ fontSize: 11, color: "var(--triage-muted)" }}>{plan.block_reason}</div>
        ) : null}

        <div className="triage-ambush-plan-foot">
          {plan.executable && plan.draft_prefill ? (
            <Checkbox
              checked={isChecked}
              data-testid={`ambush-batch-check-${planKind.toLowerCase()}-${item.symbol}`}
              onChange={(e) => toggleSelectPlan(item, planKind, plan, e.target.checked)}
            >
              <span style={{ fontSize: 11, color: "var(--triage-muted)" }}>批量</span>
            </Checkbox>
          ) : <span />}
          <Button
            size="small"
            type={planKind === "A" ? "primary" : "default"}
            disabled={!plan.executable || !plan.draft_prefill || createStateByKey?.[`ambush:${item.pair_key}:${planKind}`] === "creating"}
            loading={createStateByKey?.[`ambush:${item.pair_key}:${planKind}`] === "creating"}
            data-testid={`ambush-create-${planKind.toLowerCase()}-${item.symbol}`}
            onClick={() => void handleSingleCreateClick(item, planKind, plan)}
          >
            {(() => {
              const st = createStateByKey?.[`ambush:${item.pair_key}:${planKind}`];
              if (st === "creating") return "建卡中…";
              if (st === "created") return "✓ 已建";
              if (st === "unknown") return "待核对";
              return planKind === "A"
                ? "＋ 按剧本 A 建暂停卡"
                : useStep
                  ? "＋ 3档 stepOpen 建埋伏卡"
                  : "＋ 按剧本 B 建埋伏卡";
            })()}
          </Button>
        </div>
      </div>
    );
  };

  return (
    <div
      className={`triage-ambush-panel${compact ? " is-compact" : ""}${stealthMode ? " is-stealth" : ""}`}
      data-testid="triage-ambush-panel"
    >
      {compact && onBack ? (
        <div className="triage-ambush-back-bar">
          <button
            type="button"
            className="triage-ambush-mini-btn"
            data-testid="triage-ambush-back-btn"
            onClick={onBack}
          >
            <ArrowLeftOutlined /> 返回队列
          </button>
          <span style={{ fontSize: 12, fontWeight: 700 }}>
            🎯 结构埋伏池 {board ? `(${board.summary.count})` : ""}
          </span>
        </div>
      ) : null}

      <div className="triage-ambush-toolbar">
        <div className="triage-ambush-pills">
          {FILTER_OPTIONS.map((opt) => (
            <button
              key={opt.key}
              type="button"
              data-testid={`ambush-filter-${opt.key}`}
              className={`triage-ambush-pill${filter === opt.key ? " is-active" : ""}`}
              onClick={() => setFilter(opt.key)}
            >
              {opt.label}
            </button>
          ))}
        </div>
        <div style={{ display: "flex", alignItems: "center", gap: 6 }}>
          {board && board.summary.muted_hidden > 0 ? (
            <span style={{ fontSize: 11, color: "var(--triage-muted)" }}>
              已静音隐藏 {board.summary.muted_hidden}
            </span>
          ) : null}
          <Button
            size="small"
            icon={<ReloadOutlined />}
            loading={loading}
            data-testid="ambush-refresh-btn"
            onClick={() => void loadBoard(filter)}
          >
            刷新
          </Button>
        </div>
      </div>

      {selectedList.length > 0 ? (
        <div className="triage-ambush-batch-bar" data-testid="ambush-batch-bar">
          <span>
            已选 <strong>{selectedList.length}</strong> 条独立路线（严格逐张串行建暂停卡）
          </span>
          <div style={{ display: "flex", gap: 6 }}>
            <Button size="small" onClick={() => setSelectedMap({})}>
              清空
            </Button>
            <Button
              size="small"
              type="primary"
              data-testid="ambush-batch-open-btn"
              onClick={() => {
                setBatchResults([]);
                setBatchModalOpen(true);
              }}
            >
              批量建暂停卡 ({selectedList.length})
            </Button>
          </div>
        </div>
      ) : null}

      {board?.warming_up ? (
        <Alert type="info" showIcon message="结构埋伏池正在后台水合 72h 历史数据（不阻塞行情），稍后自动就绪" />
      ) : null}
      {error ? <Alert type="error" showIcon message={error} /> : null}

      {loading && !board ? (
        <div style={{ padding: "32px 0", textAlign: "center" }}>
          <Spin tip="加载结构埋伏池..." />
        </div>
      ) : !board || board.items.length === 0 ? (
        <Empty description="当前筛选下暂无命中结构裂纹的活跃埋伏对" />
      ) : (
        <div className="triage-ambush-list">
          {board.items.map((item) => {
            const hlSoftLeg = [item.legs.x, item.legs.y].find((l) => l.cap_source === "HL_EMPIRICAL_SOFT_CAP");
            const t2 = item.plan_b.tiers.find((t) => t.label === "T2") || item.plan_b.tiers[0];
            const peakMax = Math.max(item.volcano.peak72_pct || 1, 1);
            const curPct = item.current_spread_pct ?? 0;
            const dotPos = Math.max(2, Math.min(98, (Math.max(0, curPct) / peakMax) * 100));
            const p90Pos = t2 ? Math.max(4, Math.min(98, (t2.open_pct / peakMax) * 100)) : null;
            const route = buildRouteFromItem(item);

            return (
              <div key={item.pair_key} className="triage-ambush-card" data-testid={`ambush-card-${item.symbol}`}>
                <div className="triage-ambush-card-head">
                  <div className="triage-ambush-card-title">
                    <span className="triage-ambush-sym">{fmtSymShort(item.symbol)}</span>
                    <span className="triage-ambush-stage">{STAGE_LABEL[item.stage] || item.stage}</span>
                    {item.cracks.map((c, idx) => (
                      <span key={`${c.kind}-${idx}`} className="triage-ambush-crack-badge" title={c.sub_kind}>
                        {c.badge_text}
                      </span>
                    ))}
                    {hlSoftLeg && hlSoftLeg.hl_soft_cap_pct ? (
                      <span className="triage-ambush-softcap-badge" data-testid={`ambush-hl-softcap-${item.symbol}`}>
                        软顶 ≈±{hlSoftLeg.hl_soft_cap_pct.toFixed(2)}%/1h（协议4%）
                      </span>
                    ) : null}
                  </div>
                  <div className="triage-ambush-card-actions">
                    <button
                      type="button"
                      className="triage-ambush-mini-btn"
                      onClick={() => onOpenChart(route)}
                    >
                      <LineChartOutlined /> 价差图
                    </button>
                    <button
                      type="button"
                      className="triage-ambush-mini-btn"
                      onClick={() => onInspectRoute(route)}
                    >
                      <RiseOutlined /> 研判
                    </button>
                  </div>
                </div>

                <div className="triage-ambush-ruler-box">
                  <div className="triage-ambush-ruler-meta">
                    <span>
                      72h 峰 <strong className="triage-ambush-mono">{item.volcano.peak72_pct.toFixed(2)}%</strong>
                      {" · "}
                      {item.volcano.waves_72h}波（回归 {(item.volcano.rev_ratio * 100).toFixed(0)}%）
                      {item.index.split_pct !== null && item.index.split_pct !== undefined
                        ? ` · Δ_idx ${item.index.split_pct.toFixed(2)}%`
                        : ""}
                    </span>
                    <SparklineMini values={item.volcano.sparkline_96} />
                  </div>
                  <div className="triage-ambush-ruler-track">
                    <div
                      className="triage-ambush-ruler-dot"
                      style={{ left: `${dotPos.toFixed(1)}%` }}
                      title={`当前价差 ${fmtSigned(curPct)}`}
                    />
                    {p90Pos !== null ? (
                      <div
                        className="triage-ambush-ruler-p90"
                        style={{ left: `${p90Pos.toFixed(1)}%` }}
                        title={`推荐接针位 ${fmtSigned(t2?.open_pct)}`}
                      />
                    ) : null}
                  </div>
                  <div className="triage-ambush-ruler-meta triage-ambush-mono">
                    <span>● 现 {fmtSigned(item.current_spread_pct)}</span>
                    <span>
                      {t2 ? `▏埋伏位 ${fmtSigned(t2.open_pct)}` : ""} · 总分 {item.score.toFixed(0)}
                    </span>
                  </div>
                </div>

                <div className="triage-ambush-plans-grid">
                  {renderPlanBox(item, "A", item.plan_a)}
                  {renderPlanBox(item, "B", item.plan_b)}
                </div>
              </div>
            );
          })}
        </div>
      )}

      <Modal
        title={`批量建暂停卡确认（共 ${selectedList.length} 张）`}
        open={batchModalOpen}
        width={620}
        onCancel={() => {
          if (!batchRunning) setBatchModalOpen(false);
        }}
        footer={[
          <Button key="close" disabled={batchRunning} onClick={() => setBatchModalOpen(false)}>
            关闭
          </Button>,
          <Button
            key="run"
            type="primary"
            loading={batchRunning}
            disabled={selectedList.length === 0}
            data-testid="ambush-batch-confirm-btn"
            onClick={() => void handleRunBatchCreate()}
          >
            {batchDryRun ? "开始逐张演练 (dry-run)" : "确认逐张串行创建暂停卡"}
          </Button>
        ]}
      >
        <div style={{ display: "flex", flexDirection: "column", gap: 10 }}>
          <Alert
            type="info"
            showIcon
            message="全部卡片强制暂停态（status=false, disableOpen=true），按勾选顺序逐张串行调用既有建卡接口并逐卡回显。"
          />
          <div style={{ display: "flex", alignItems: "center", gap: 8 }}>
            <Switch size="small" checked={batchDryRun} disabled={batchRunning} onChange={setBatchDryRun} />
            <span style={{ fontSize: 12 }}>仅演练校验（dry_run=true，不真实写入 Astro）</span>
          </div>
          <div style={{ display: "flex", flexDirection: "column", gap: 6, maxHeight: 320, overflowY: "auto" }}>
            {selectedList.map((entry, idx) => {
              const resRow = batchResults[idx];
              return (
                <div
                  key={entry.key}
                  data-testid={`ambush-batch-row-${idx}`}
                  style={{
                    padding: "8px 10px",
                    borderRadius: 6,
                    border: "1px solid var(--triage-border, #e2e8f0)",
                    fontSize: 12
                  }}
                >
                  <div style={{ display: "flex", justifyContent: "space-between", gap: 8, fontWeight: 600 }}>
                    <span>
                      #{idx + 1} {fmtSymShort(entry.symbol)} · 剧本 {entry.planKind} · {entry.directionLabel}
                    </span>
                    <span className="triage-ambush-mono">
                      {entry.useStepOpen && entry.stepOpenPrefill
                        ? `stepOpen 3档 (${entry.stepOpenPrefill.tiers.map((t) => `${t.open_pct}%`).join("/")})`
                        : `开 ${fmtSigned(entry.prefill.open_spread_pct)} / 清 ${fmtSigned(entry.prefill.close_spread_pct)}`}
                    </span>
                  </div>
                  {entry.negativeTicketWarning ? (
                    <div style={{ color: "#d97706", fontSize: 11, marginTop: 2 }}>{entry.negativeTicketWarning}</div>
                  ) : null}
                  {resRow ? (
                    <div
                      data-testid={`ambush-batch-status-${idx}`}
                      style={{
                        marginTop: 4,
                        fontSize: 11.5,
                        color:
                          resRow.state === "success" || resRow.state === "dry_run_ok"
                            ? "#059669"
                            : resRow.state === "failed"
                              ? "#dc2626"
                              : "#d97706"
                      }}
                    >
                      [{resRow.state}] {resRow.detail}
                    </div>
                  ) : null}
                </div>
              );
            })}
          </div>
        </div>
      </Modal>
    </div>
  );
}
