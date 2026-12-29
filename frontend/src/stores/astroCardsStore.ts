import { useEffect, useSyncExternalStore } from "react";

import {
  fetchWebAstroCards,
  type WebAstroCard,
  type WebAstroCardRiskMetrics,
  type WebAstroGateMonitorStatus,
  type WebAstroIntervalTransition,
  type WebAstroSpreadRationality,
  type WebAstroSwitchStatus,
} from "../api/astroCards";
import { startAdaptivePoll } from "../utils/pageVisibility";

export type AstroCardsPollMode = "2s" | "1s";

export interface AstroCardsPollPreset {
  mode: AstroCardsPollMode;
  activeMs: number;
  blurredMs: number;
  focusCatchupMinAgeMs: number;
}

export const ASTRO_CARDS_POLL_STORAGE_KEY = "taoli1:astro-cards-poll-mode.v1";

export const ASTRO_CARDS_POLL_PRESETS: Record<AstroCardsPollMode, AstroCardsPollPreset> = {
  "2s": {
    mode: "2s",
    activeMs: 2_000,
    blurredMs: 5_000,
    focusCatchupMinAgeMs: 2_000,
  },
  "1s": {
    mode: "1s",
    activeMs: 1_000,
    blurredMs: 5_000,
    focusCatchupMinAgeMs: 1_000,
  },
};

export function loadInitialPollMode(): AstroCardsPollMode {
  try {
    if (typeof window !== "undefined") {
      const raw = window.localStorage.getItem(ASTRO_CARDS_POLL_STORAGE_KEY);
      if (raw === "1s" || raw === "2s") return raw;
    }
  } catch {
    // ignore storage errors
  }
  return "2s";
}

export interface AstroCardsStoreSnapshot {
  cards: WebAstroCard[];
  fallbackTargetMsByCardId: Readonly<Record<string, number>>;
  totalCount: number;
  fetchedAtMs: number | null;
  cacheAgeMs: number | null;
  switchStatus: WebAstroSwitchStatus | null;
  gateMonitorStatus: WebAstroGateMonitorStatus | null;
  unknownCardIds: string[];
  loading: boolean;
  refreshing: boolean;
  error: string | null;
  consecutiveFailures: number;
  pollMode: AstroCardsPollMode;
}

export type AstroCardsViewSnapshot = Omit<AstroCardsStoreSnapshot, "fetchedAtMs" | "cacheAgeMs">;

const EMPTY_FALLBACK_TARGETS: Readonly<Record<string, number>> = Object.freeze({});

const INITIAL_SNAPSHOT: AstroCardsStoreSnapshot = {
  cards: [],
  fallbackTargetMsByCardId: EMPTY_FALLBACK_TARGETS,
  totalCount: 0,
  fetchedAtMs: null,
  cacheAgeMs: null,
  switchStatus: null,
  gateMonitorStatus: null,
  unknownCardIds: [],
  loading: false,
  refreshing: false,
  error: null,
  consecutiveFailures: 0,
  pollMode: "2s",
};

const FALLBACK_TARGET_TOLERANCE_MS = 3_000;

function isStringArrayEqual(a: readonly string[], b: readonly string[]): boolean {
  if (a === b) return true;
  if (a.length !== b.length) return false;
  for (let i = 0; i < a.length; i += 1) {
    if (a[i] !== b[i]) return false;
  }
  return true;
}

function isSwitchStatusEqual(
  a: WebAstroSwitchStatus | null,
  b: WebAstroSwitchStatus | null
): boolean {
  if (a === b) return true;
  if (!a || !b) return false;
  return (
    a.effective === b.effective &&
    a.env_enabled === b.env_enabled &&
    a.runtime_enabled === b.runtime_enabled &&
    a.dry_run_only === b.dry_run_only &&
    a.single_worker_ok === b.single_worker_ok &&
    a.allow_enable_live === b.allow_enable_live &&
    a.allow_delete_card === b.allow_delete_card &&
    a.delete_effective === b.delete_effective &&
    a.allow_safe_close === b.allow_safe_close &&
    a.safe_close_effective === b.safe_close_effective &&
    a.safe_close_max_buffer_pct === b.safe_close_max_buffer_pct &&
    a.confirm_delete === b.confirm_delete &&
    a.confirm_toggle === b.confirm_toggle &&
    a.max_leverage === b.max_leverage &&
    a.large_cap_usdt === b.large_cap_usdt &&
    a.est_mmr_pct === b.est_mmr_pct &&
    a.changed_at === b.changed_at &&
    a.changed_by === b.changed_by &&
    a.write_generation === b.write_generation &&
    a.reason === b.reason
  );
}

function isRoundedIntEqual(a: number | null | undefined, b: number | null | undefined): boolean {
  if (a === b) return true;
  if (a === null || a === undefined || b === null || b === undefined) return false;
  return Math.round(a) === Math.round(b);
}

function isRounded3Equal(a: number | null | undefined, b: number | null | undefined): boolean {
  if (a === b) return true;
  if (a === null || a === undefined || b === null || b === undefined) return false;
  return Math.round(a * 1000) === Math.round(b * 1000);
}

function isRiskEqual(a: WebAstroCardRiskMetrics, b: WebAstroCardRiskMetrics): boolean {
  if (a === b) return true;
  return (
    a.is_estimate === b.is_estimate &&
    a.data_source === b.data_source &&
    a.mmr_assumption_pct === b.mmr_assumption_pct &&
    a.liq_px_a === b.liq_px_a &&
    a.liq_px_b === b.liq_px_b &&
    a.liq_dist_pct_a === b.liq_dist_pct_a &&
    a.liq_dist_pct_b === b.liq_dist_pct_b &&
    a.liq_source_a === b.liq_source_a &&
    a.liq_source_b === b.liq_source_b &&
    a.margin_mode_a === b.margin_mode_a &&
    a.margin_mode_b === b.margin_mode_b &&
    a.live_mmr_pct_a === b.live_mmr_pct_a &&
    a.live_mmr_pct_b === b.live_mmr_pct_b &&
    a.account_mmr_pct_a === b.account_mmr_pct_a &&
    a.account_mmr_pct_b === b.account_mmr_pct_b &&
    a.account_label_a === b.account_label_a &&
    a.account_label_b === b.account_label_b &&
    a.account_stale_a === b.account_stale_a &&
    a.account_stale_b === b.account_stale_b &&
    a.gc_stress_up_pct === b.gc_stress_up_pct &&
    a.gc_stress_up_label === b.gc_stress_up_label &&
    a.gc_stress_down_pct === b.gc_stress_down_pct &&
    a.gc_stress_account_spread_pct === b.gc_stress_account_spread_pct &&
    a.gc_stress_card_spread_pct === b.gc_stress_card_spread_pct &&
    a.theoretical_price_inflation_warn === b.theoretical_price_inflation_warn &&
    a.theoretical_guide_note === b.theoretical_guide_note &&
    a.est_margin_usage_pct_a === b.est_margin_usage_pct_a &&
    a.est_margin_usage_pct_b === b.est_margin_usage_pct_b &&
    a.worst_liq_dist_pct === b.worst_liq_dist_pct &&
    a.liq_level === b.liq_level &&
    a.liq_note === b.liq_note &&
    a.adl_proxy_scope === b.adl_proxy_scope &&
    a.adl_proxy_score === b.adl_proxy_score &&
    a.adl_proxy_level === b.adl_proxy_level &&
    a.adl_proxy_note === b.adl_proxy_note &&
    a.spot_exit_limit_severity === b.spot_exit_limit_severity &&
    a.spot_exit_limit_brief === b.spot_exit_limit_brief &&
    isStringArrayEqual(a.adl_proxy_drivers, b.adl_proxy_drivers)
  );
}

function isIntervalTransitionEqual(
  a: WebAstroIntervalTransition | null | undefined,
  b: WebAstroIntervalTransition | null | undefined
): boolean {
  if (a === b) return true;
  if (!a || !b) return false;
  return (
    a.phase === b.phase &&
    a.urgency === b.urgency &&
    a.rule_family === b.rule_family &&
    a.current_interval_hours === b.current_interval_hours &&
    a.target_interval_hours === b.target_interval_hours &&
    a.settled_streak === b.settled_streak &&
    a.required_streak === b.required_streak &&
    a.current_bar_qualifies === b.current_bar_qualifies &&
    a.window_qualified_hours === b.window_qualified_hours &&
    a.window_required_hours === b.window_required_hours &&
    a.earliest_switch_cst === b.earliest_switch_cst &&
    a.switch_overdue === b.switch_overdue &&
    a.anchor_exchange === b.anchor_exchange &&
    a.history_ready === b.history_ready &&
    a.badge_text === b.badge_text &&
    a.badge_tone === b.badge_tone &&
    a.detail_text === b.detail_text
  );
}

function isRationalityVisuallyEqual(
  a: WebAstroSpreadRationality | null | undefined,
  b: WebAstroSpreadRationality | null | undefined
): boolean {
  if (a === b) return true;
  if (!a || !b) return false;
  return (
    a.status === b.status &&
    a.basis === b.basis &&
    a.funding_regime === b.funding_regime &&
    // TWAP 时间权重每拍微调第 4 位小数，前端最高展示 3 位小数，按 3 位精度比较防击穿 memo
    isRounded3Equal(a.projected_funding_rate_a, b.projected_funding_rate_a) &&
    isRounded3Equal(a.projected_funding_rate_b, b.projected_funding_rate_b) &&
    a.steady_funding_rate_a === b.steady_funding_rate_a &&
    a.steady_funding_rate_b === b.steady_funding_rate_b &&
    isRounded3Equal(a.projected_net_hourly_pct, b.projected_net_hourly_pct) &&
    a.steady_net_hourly_pct === b.steady_net_hourly_pct &&
    a.funding_drift_warning === b.funding_drift_warning &&
    isRounded3Equal(a.next_settlement_net_cf_pct, b.next_settlement_net_cf_pct) &&
    isRoundedIntEqual(a.next_settlement_minutes, b.next_settlement_minutes) &&
    a.open_spread_pct === b.open_spread_pct &&
    a.close_spread_pct === b.close_spread_pct &&
    a.target_close_pct === b.target_close_pct &&
    a.book_width_pct === b.book_width_pct &&
    a.round_trip_fee_pct === b.round_trip_fee_pct &&
    a.net_tradable_spread_pct === b.net_tradable_spread_pct &&
    a.holding_unrealized_loss === b.holding_unrealized_loss &&
    a.locked_open_net_spread_pct === b.locked_open_net_spread_pct &&
    a.index_diff_pct === b.index_diff_pct &&
    a.index_divergence_dir === b.index_divergence_dir &&
    a.pure_contract_net_spread_pct === b.pure_contract_net_spread_pct &&
    a.runway_hours === b.runway_hours &&
    a.runway_capped === b.runway_capped &&
    a.runway_settlements === b.runway_settlements &&
    a.runway_pure_hours === b.runway_pure_hours &&
    a.runway_pure_capped === b.runway_pure_capped &&
    a.includes_interval_switch === b.includes_interval_switch &&
    a.interval_switch_note === b.interval_switch_note &&
    a.verdict_code === b.verdict_code &&
    a.verdict_label === b.verdict_label &&
    a.verdict_tone === b.verdict_tone
  );
}

function isGuardianBadgeEqual(
  a: WebAstroCard["guardian"],
  b: WebAstroCard["guardian"]
): boolean {
  if (a === b) return true;
  if (!a || !b) return false;
  return (
    a.verdict === b.verdict &&
    a.severity === b.severity &&
    a.label === b.label &&
    a.primary_rule === b.primary_rule &&
    a.primary_reason === b.primary_reason &&
    isRoundedIntEqual(a.bleed_24h_usdt, b.bleed_24h_usdt) &&
    isRounded3Equal(a.f24_pct, b.f24_pct) &&
    isRounded3Equal(a.adverse_dev_pct, b.adverse_dev_pct) &&
    a.data_degraded === b.data_degraded &&
    a.evidence_count === b.evidence_count &&
    a.post_close_hygiene === b.post_close_hygiene &&
    a.hygiene_message === b.hygiene_message
  );
}

/**
 * 卡片视觉等值比较（用于 Store 结构共享，跳过 cache_age_ms / snapshot_age_s 等纯拍次漂移字段；
 * 严格比对 upstream_order、stale、配置与全部展示指标）。
 */
export function isCardVisuallyEqual(
  prev: WebAstroCard,
  next: WebAstroCard,
  fallbackTargetChanged = false
): boolean {
  if (prev === next) return true;
  if (fallbackTargetChanged) return false;
  return (
    prev.id === next.id &&
    prev.name === next.name &&
    prev.type === next.type &&
    prev.buy_ex === next.buy_ex &&
    prev.sell_ex === next.sell_ex &&
    prev.venue_a === next.venue_a &&
    prev.venue_b === next.venue_b &&
    prev.route_variant === next.route_variant &&
    prev.symbol_a === next.symbol_a &&
    prev.symbol_b === next.symbol_b &&
    prev.raw_symbol_a === next.raw_symbol_a &&
    prev.raw_symbol_b === next.raw_symbol_b &&
    prev.dex_a === next.dex_a &&
    prev.dex_b === next.dex_b &&
    prev.status === next.status &&
    prev.disable_open === next.disable_open &&
    prev.disable_close === next.disable_close &&
    prev.state === next.state &&
    prev.holding === next.holding &&
    prev.leg_imbalance === next.leg_imbalance &&
    prev.open_condition_pct === next.open_condition_pct &&
    prev.close_condition_pct === next.close_condition_pct &&
    prev.open_auto === next.open_auto &&
    prev.close_auto === next.close_auto &&
    prev.raw_open_position === next.raw_open_position &&
    prev.raw_close_position === next.raw_close_position &&
    prev.ratio_mode === next.ratio_mode &&
    prev.regression_value === next.regression_value &&
    prev.rate_multiply === next.rate_multiply &&
    prev.effective_ratio_scale === next.effective_ratio_scale &&
    prev.open_spread_now === next.open_spread_now &&
    prev.close_spread_now === next.close_spread_now &&
    prev.gap_to_open === next.gap_to_open &&
    prev.gap_to_close === next.gap_to_close &&
    prev.qty_a === next.qty_a &&
    prev.qty_b === next.qty_b &&
    prev.avg_open_a === next.avg_open_a &&
    prev.avg_open_b === next.avg_open_b &&
    prev.mark_price_a === next.mark_price_a &&
    prev.mark_price_b === next.mark_price_b &&
    prev.leg_a_notional === next.leg_a_notional &&
    prev.leg_b_notional === next.leg_b_notional &&
    prev.leg_a_mark_notional === next.leg_a_mark_notional &&
    prev.leg_b_mark_notional === next.leg_b_mark_notional &&
    prev.notional_usdt === next.notional_usdt &&
    prev.utilization_pct === next.utilization_pct &&
    prev.max_trade_usdt === next.max_trade_usdt &&
    prev.min_notional === next.min_notional &&
    prev.max_notional === next.max_notional &&
    prev.leverage === next.leverage &&
    prev.unrealized_usdt === next.unrealized_usdt &&
    prev.astro_profit === next.astro_profit &&
    prev.realized_profit === next.realized_profit &&
    prev.premium_pct_a === next.premium_pct_a &&
    prev.premium_pct_b === next.premium_pct_b &&
    prev.premium_raw_pct_a === next.premium_raw_pct_a &&
    prev.premium_raw_pct_b === next.premium_raw_pct_b &&
    prev.premium_source_a === next.premium_source_a &&
    prev.premium_source_b === next.premium_source_b &&
    prev.funding_rate_a === next.funding_rate_a &&
    prev.funding_rate_b === next.funding_rate_b &&
    prev.funding_diff_pct === next.funding_diff_pct &&
    prev.funding_interval_h_a === next.funding_interval_h_a &&
    prev.funding_interval_h_b === next.funding_interval_h_b &&
    prev.funding_cap_pct_a === next.funding_cap_pct_a &&
    prev.funding_floor_pct_a === next.funding_floor_pct_a &&
    prev.funding_cap_pct_b === next.funding_cap_pct_b &&
    prev.funding_floor_pct_b === next.funding_floor_pct_b &&
    prev.net_funding_hourly_pct === next.net_funding_hourly_pct &&
    prev.next_funding_at_a === next.next_funding_at_a &&
    prev.next_funding_at_b === next.next_funding_at_b &&
    prev.config_fingerprint === next.config_fingerprint &&
    prev.has_unresolved_op === next.has_unresolved_op &&
    prev.unresolved_op_id === next.unresolved_op_id &&
    prev.delete_eligible === next.delete_eligible &&
    prev.delete_block_reason === next.delete_block_reason &&
    prev.upstream_order === next.upstream_order &&
    prev.stale === next.stale &&
    prev.metric_error === next.metric_error &&
    isStringArrayEqual(prev.missing_fields, next.missing_fields) &&
    isRiskEqual(prev.risk, next.risk) &&
    isIntervalTransitionEqual(prev.interval_transition_a, next.interval_transition_a) &&
    isIntervalTransitionEqual(prev.interval_transition_b, next.interval_transition_b) &&
    isRationalityVisuallyEqual(prev.rationality, next.rationality) &&
    isGuardianBadgeEqual(prev.guardian, next.guardian) &&
    prev.open_gate?.overall_state === next.open_gate?.overall_state &&
    prev.open_gate?.checked_at === next.open_gate?.checked_at &&
    prev.open_gate?.summary === next.open_gate?.summary &&
    (prev.open_gate?.issues.length ?? 0) === (next.open_gate?.issues.length ?? 0)
  );
}

function reconcileCardsAndTargets(
  prevCards: WebAstroCard[],
  prevTargets: Readonly<Record<string, number>>,
  incomingCards: WebAstroCard[],
  fetchedAtMs: number
): {
  cards: WebAstroCard[];
  fallbackTargetMsByCardId: Readonly<Record<string, number>>;
} {
  // 仅对新旧列表中均唯一出现的非空 card.id 启用结构共享，防止 id===null 或重复 ID 串卡
  const prevCounts = new Map<string, number>();
  for (const c of prevCards) {
    if (typeof c.id === "string" && c.id.length > 0) {
      prevCounts.set(c.id, (prevCounts.get(c.id) ?? 0) + 1);
    }
  }
  const prevUniqueById = new Map<string, WebAstroCard>();
  for (const c of prevCards) {
    if (typeof c.id === "string" && c.id.length > 0 && prevCounts.get(c.id) === 1) {
      prevUniqueById.set(c.id, c);
    }
  }

  const nextCounts = new Map<string, number>();
  for (const c of incomingCards) {
    if (typeof c.id === "string" && c.id.length > 0) {
      nextCounts.set(c.id, (nextCounts.get(c.id) ?? 0) + 1);
    }
  }

  const nextTargets: Record<string, number> = {};
  let targetsChanged = false;
  let allSameRefs = prevCards.length === incomingCards.length;
  const mergedCards = new Array<WebAstroCard>(incomingCards.length);

  for (let i = 0; i < incomingCards.length; i += 1) {
    const incoming = incomingCards[i];
    const uniqueId =
      typeof incoming.id === "string" && incoming.id.length > 0 && nextCounts.get(incoming.id) === 1
        ? incoming.id
        : null;

    let fallbackTargetChanged = false;
    if (uniqueId !== null) {
      const prevTarget = prevTargets[uniqueId];
      const hasFallbackSec =
        incoming.next_settlement_in_s !== null && Number.isFinite(incoming.next_settlement_in_s);
      if (hasFallbackSec) {
        const candidateMs = fetchedAtMs + incoming.next_settlement_in_s! * 1000;
        const bothExpiredAtZero =
          incoming.next_settlement_in_s === 0 &&
          prevTarget !== undefined &&
          prevTarget <= fetchedAtMs;
        if (
          bothExpiredAtZero ||
          (prevTarget !== undefined &&
            Math.abs(candidateMs - prevTarget) <= FALLBACK_TARGET_TOLERANCE_MS)
        ) {
          nextTargets[uniqueId] = prevTarget;
        } else {
          nextTargets[uniqueId] = candidateMs;
          fallbackTargetChanged = true;
          targetsChanged = true;
        }
      } else if (prevTarget !== undefined) {
        fallbackTargetChanged = true;
        targetsChanged = true;
      }
    }

    let chosen = incoming;
    if (uniqueId !== null) {
      const prev = prevUniqueById.get(uniqueId);
      if (prev !== undefined) {
        prevUniqueById.delete(uniqueId);
        if (isCardVisuallyEqual(prev, incoming, fallbackTargetChanged)) {
          chosen = prev;
        }
      }
    }
    mergedCards[i] = chosen;
    if (allSameRefs && prevCards[i] !== chosen) {
      allSameRefs = false;
    }
  }

  if (!targetsChanged) {
    const prevKeys = Object.keys(prevTargets);
    const nextKeys = Object.keys(nextTargets);
    if (prevKeys.length !== nextKeys.length) {
      targetsChanged = true;
    } else {
      for (const k of prevKeys) {
        if (prevTargets[k] !== nextTargets[k]) {
          targetsChanged = true;
          break;
        }
      }
    }
  }

  return {
    cards: allSameRefs ? prevCards : mergedCards,
    fallbackTargetMsByCardId: targetsChanged
      ? Object.keys(nextTargets).length === 0
        ? EMPTY_FALLBACK_TARGETS
        : nextTargets
      : prevTargets,
  };
}

type Listener = () => void;

class AstroCardsStore {
  private snapshot: AstroCardsStoreSnapshot = {
    ...INITIAL_SNAPSHOT,
    pollMode: loadInitialPollMode(),
  };
  private viewSnapshot: AstroCardsViewSnapshot = {
    cards: INITIAL_SNAPSHOT.cards,
    fallbackTargetMsByCardId: INITIAL_SNAPSHOT.fallbackTargetMsByCardId,
    totalCount: INITIAL_SNAPSHOT.totalCount,
    switchStatus: INITIAL_SNAPSHOT.switchStatus,
    gateMonitorStatus: INITIAL_SNAPSHOT.gateMonitorStatus,
    unknownCardIds: INITIAL_SNAPSHOT.unknownCardIds,
    loading: INITIAL_SNAPSHOT.loading,
    refreshing: INITIAL_SNAPSHOT.refreshing,
    error: INITIAL_SNAPSHOT.error,
    consecutiveFailures: INITIAL_SNAPSHOT.consecutiveFailures,
    pollMode: loadInitialPollMode(),
  };
  private listeners = new Set<Listener>();
  private pollSubscribers = 0;
  private stopPoll: (() => void) | null = null;
  private pollModeExplicit = false;
  private inflight: Promise<void> | null = null;
  private inflightFresh = false;
  private nextAllowedAtMs = 0;
  private switchMutationSeq = 0;

  getSnapshot = (): AstroCardsStoreSnapshot => this.snapshot;

  /** 剔除每拍必变的 fetchedAtMs / cacheAgeMs，零业务变更轮询时页面主树 0 重渲染。 */
  getViewSnapshot = (): AstroCardsViewSnapshot => this.viewSnapshot;

  getCacheAgeMs = (): number | null => this.snapshot.cacheAgeMs;

  subscribe = (listener: Listener): (() => void) => {
    this.listeners.add(listener);
    return () => {
      this.listeners.delete(listener);
    };
  };

  private syncViewSnapshot(): void {
    const s = this.snapshot;
    const v = this.viewSnapshot;
    if (
      v.cards === s.cards &&
      v.fallbackTargetMsByCardId === s.fallbackTargetMsByCardId &&
      v.totalCount === s.totalCount &&
      v.switchStatus === s.switchStatus &&
      v.gateMonitorStatus === s.gateMonitorStatus &&
      v.unknownCardIds === s.unknownCardIds &&
      v.loading === s.loading &&
      v.refreshing === s.refreshing &&
      v.error === s.error &&
      v.consecutiveFailures === s.consecutiveFailures &&
      v.pollMode === s.pollMode
    ) {
      return;
    }
    this.viewSnapshot = {
      cards: s.cards,
      fallbackTargetMsByCardId: s.fallbackTargetMsByCardId,
      totalCount: s.totalCount,
      switchStatus: s.switchStatus,
      gateMonitorStatus: s.gateMonitorStatus,
      unknownCardIds: s.unknownCardIds,
      loading: s.loading,
      refreshing: s.refreshing,
      error: s.error,
      consecutiveFailures: s.consecutiveFailures,
      pollMode: s.pollMode,
    };
  }

  private emit(partial: Partial<AstroCardsStoreSnapshot>): void {
    this.snapshot = { ...this.snapshot, ...partial };
    this.syncViewSnapshot();
    for (const listener of this.listeners) {
      listener();
    }
  }

  hasSubscribers(): boolean {
    return this.listeners.size > 0;
  }

  refresh = async (options?: {
    silent?: boolean;
    force?: boolean;
    afterInflight?: boolean;
    fresh?: boolean;
  }): Promise<void> => {
    if (this.inflight) {
      if (options?.afterInflight || (options?.fresh && !this.inflightFresh)) {
        // 强刷（如实盘复检后或手动点击「刷新」穿透 SWR）：等在途普通 SWR 轮询落定后再补发一次 fresh 拉取。
        await this.inflight.catch(() => undefined);
      } else {
        return this.inflight;
      }
    }
    if (this.inflight) {
      return this.inflight;
    }
    const now = Date.now();
    if (!options?.force && now < this.nextAllowedAtMs) {
      return;
    }
    const isInitial = this.snapshot.fetchedAtMs === null;
    if (!options?.silent) {
      this.emit({ loading: isInitial, refreshing: !isInitial, error: null });
    }
    const seqAtStart = this.switchMutationSeq;
    const isFresh = Boolean(options?.fresh);
    this.inflightFresh = isFresh;
    this.inflight = fetchWebAstroCards(isFresh ? { fresh: true } : undefined)
      .then((res) => {
        this.nextAllowedAtMs = 0;
        const incomingSwitch =
          this.switchMutationSeq === seqAtStart ? res.switch : this.snapshot.switchStatus;
        const switchStatus = isSwitchStatusEqual(this.snapshot.switchStatus, incomingSwitch)
          ? this.snapshot.switchStatus
          : incomingSwitch;
        const unknownCardIds = isStringArrayEqual(this.snapshot.unknownCardIds, res.unknown_card_ids)
          ? this.snapshot.unknownCardIds
          : res.unknown_card_ids;
        const anchorBaseMs =
          typeof res.fetched_at_ms === "number" && Number.isFinite(res.fetched_at_ms)
            ? res.fetched_at_ms
            : Date.now();
        const { cards, fallbackTargetMsByCardId } = reconcileCardsAndTargets(
          this.snapshot.cards,
          this.snapshot.fallbackTargetMsByCardId,
          res.cards,
          anchorBaseMs
        );
        this.emit({
          cards,
          fallbackTargetMsByCardId,
          totalCount: res.total_count,
          fetchedAtMs: res.fetched_at_ms,
          cacheAgeMs: res.cache_age_ms,
          switchStatus,
          gateMonitorStatus: res.gate_monitor_status ?? null,
          unknownCardIds,
          loading: false,
          refreshing: false,
          error: null,
          consecutiveFailures: 0,
        });
      })
      .catch((err: unknown) => {
        const failures = this.snapshot.consecutiveFailures + 1;
        // 连续失败指数退避（最多 40s），避免服务端抖动时反复打爆请求
        const backoffMs = Math.min(40_000, 10_000 * Math.pow(2, Math.min(2, failures - 1)));
        this.nextAllowedAtMs = Date.now() + backoffMs;
        const msg = err instanceof Error ? err.message : "加载 Astro 卡片列表失败";
        this.emit({
          loading: false,
          refreshing: false,
          error: msg,
          consecutiveFailures: failures,
        });
      })
      .finally(() => {
        this.inflight = null;
        this.inflightFresh = false;
      });
    return this.inflight;
  };

  replaceCard = (nextCard: WebAstroCard): void => {
    const cardId = nextCard.id;
    if (!cardId) return;
    const prevCard = this.snapshot.cards.find((c) => c.id === cardId);
    let normalizedCard = nextCard;
    if (nextCard.upstream_order === undefined || nextCard.upstream_order === null) {
      if (prevCard && typeof prevCard.upstream_order === "number") {
        normalizedCard = { ...nextCard, upstream_order: prevCard.upstream_order };
      } else if (!prevCard) {
        const orders = this.snapshot.cards
          .map((c) => c.upstream_order)
          .filter((v): v is number => typeof v === "number" && Number.isFinite(v));
        const nextTopOrder = orders.length > 0 ? Math.min(...orders) - 1 : -1;
        normalizedCard = { ...nextCard, upstream_order: nextTopOrder };
      }
    }
    const exists = Boolean(prevCard);
    const nextCards = exists
      ? this.snapshot.cards.map((c) => (c.id === cardId ? normalizedCard : c))
      : [normalizedCard, ...this.snapshot.cards];
    const nextUnknown = new Set(this.snapshot.unknownCardIds);
    if (normalizedCard.has_unresolved_op) {
      nextUnknown.add(cardId);
    } else {
      nextUnknown.delete(cardId);
    }
    const nextUnknownArr = Array.from(nextUnknown);
    const nextTargets: Record<string, number> = { ...this.snapshot.fallbackTargetMsByCardId };
    let targetsChanged = false;
    if (
      normalizedCard.next_settlement_in_s !== null &&
      Number.isFinite(normalizedCard.next_settlement_in_s)
    ) {
      nextTargets[cardId] = Date.now() + normalizedCard.next_settlement_in_s * 1000;
      targetsChanged = true;
    } else if (cardId in nextTargets) {
      delete nextTargets[cardId];
      targetsChanged = true;
    }
    this.emit({
      cards: nextCards,
      fallbackTargetMsByCardId: targetsChanged
        ? Object.keys(nextTargets).length === 0
          ? EMPTY_FALLBACK_TARGETS
          : nextTargets
        : this.snapshot.fallbackTargetMsByCardId,
      totalCount: exists ? this.snapshot.totalCount : this.snapshot.totalCount + 1,
      unknownCardIds: isStringArrayEqual(this.snapshot.unknownCardIds, nextUnknownArr)
        ? this.snapshot.unknownCardIds
        : nextUnknownArr,
    });
  };

  applyConflictCard = (conflictCard: WebAstroCard): void => {
    this.replaceCard(conflictCard);
  };

  removeCard = (cardId: string): void => {
    if (!cardId) return;
    const existed = this.snapshot.cards.some((c) => c.id === cardId);
    const nextCards = this.snapshot.cards.filter((c) => c.id !== cardId);
    const nextUnknown = this.snapshot.unknownCardIds.filter((id) => id !== cardId);
    let nextTargets = this.snapshot.fallbackTargetMsByCardId;
    if (cardId in nextTargets) {
      const copy = { ...nextTargets };
      delete copy[cardId];
      nextTargets = Object.keys(copy).length === 0 ? EMPTY_FALLBACK_TARGETS : copy;
    }
    this.emit({
      cards: nextCards,
      fallbackTargetMsByCardId: nextTargets,
      totalCount: existed ? Math.max(0, this.snapshot.totalCount - 1) : this.snapshot.totalCount,
      unknownCardIds: isStringArrayEqual(this.snapshot.unknownCardIds, nextUnknown)
        ? this.snapshot.unknownCardIds
        : nextUnknown,
    });
  };

  markCardUnknown = (cardId: string, opId?: string | null): void => {
    if (!cardId) return;
    const nextCards = this.snapshot.cards.map((c) =>
      c.id === cardId
        ? {
            ...c,
            has_unresolved_op: true,
            unresolved_op_id: opId ?? c.unresolved_op_id,
            delete_eligible: false,
            delete_block_reason: "该卡片存在未决写操作，请先同步对账",
          }
        : c
    );
    const nextUnknown = new Set(this.snapshot.unknownCardIds);
    nextUnknown.add(cardId);
    this.emit({
      cards: nextCards,
      unknownCardIds: Array.from(nextUnknown),
    });
  };

  setSwitchStatus = (sw: WebAstroSwitchStatus): void => {
    this.switchMutationSeq += 1;
    this.emit({ switchStatus: sw });
  };

  setGateMonitorStatus = (status: WebAstroGateMonitorStatus | null): void => {
    this.emit({ gateMonitorStatus: status });
  };

  private startPollTimer(): void {
    if (this.stopPoll) {
      this.stopPoll();
      this.stopPoll = null;
    }
    const preset = ASTRO_CARDS_POLL_PRESETS[this.snapshot.pollMode] ?? ASTRO_CARDS_POLL_PRESETS["2s"];
    this.stopPoll = startAdaptivePoll(
      () => {
        void this.refresh({ silent: true });
      },
      {
        activeMs: preset.activeMs,
        blurredMs: preset.blurredMs,
        focusCatchupMinAgeMs: preset.focusCatchupMinAgeMs,
        refreshOnVisible: true,
      }
    );
  }

  setPollMode = (mode: AstroCardsPollMode): void => {
    if (mode !== "2s" && mode !== "1s") return;
    this.pollModeExplicit = true;
    try {
      if (typeof window !== "undefined") {
        window.localStorage.setItem(ASTRO_CARDS_POLL_STORAGE_KEY, mode);
      }
    } catch {
      // ignore storage errors
    }
    if (this.snapshot.pollMode === mode) return;
    this.emit({ pollMode: mode });
    if (this.pollSubscribers > 0) {
      this.startPollTimer();
    }
  };

  retainPolling(): () => void {
    this.pollSubscribers += 1;
    if (this.pollSubscribers === 1) {
      if (!this.pollModeExplicit) {
        const storedMode = loadInitialPollMode();
        if (storedMode !== this.snapshot.pollMode) {
          this.emit({ pollMode: storedMode });
        }
      }
      void this.refresh({ force: true });
      this.startPollTimer();
    }
    return () => {
      this.pollSubscribers = Math.max(0, this.pollSubscribers - 1);
      if (this.pollSubscribers === 0 && this.stopPoll) {
        this.stopPoll();
        this.stopPoll = null;
      }
    };
  }

  resetForTest(): void {
    if (this.stopPoll) {
      this.stopPoll();
      this.stopPoll = null;
    }
    this.pollSubscribers = 0;
    this.pollModeExplicit = false;
    this.inflight = null;
    this.nextAllowedAtMs = 0;
    this.switchMutationSeq = 0;
    this.snapshot = { ...INITIAL_SNAPSHOT };
    this.syncViewSnapshot();
    for (const listener of this.listeners) {
      listener();
    }
  }
}

export const astroCardsStore = new AstroCardsStore();

export function useAstroCardsStore(options?: { autoPoll?: boolean }): AstroCardsStoreSnapshot {
  const autoPoll = options?.autoPoll ?? false;
  const snapshot = useSyncExternalStore(
    astroCardsStore.subscribe,
    astroCardsStore.getSnapshot,
    astroCardsStore.getSnapshot
  );

  useEffect(() => {
    if (!autoPoll) return undefined;
    return astroCardsStore.retainPolling();
  }, [autoPoll]);

  return snapshot;
}

export function useAstroCardsViewStore(options?: { autoPoll?: boolean }): AstroCardsViewSnapshot {
  const autoPoll = options?.autoPoll ?? false;
  const viewSnap = useSyncExternalStore(
    astroCardsStore.subscribe,
    astroCardsStore.getViewSnapshot,
    astroCardsStore.getViewSnapshot
  );

  useEffect(() => {
    if (!autoPoll) return undefined;
    return astroCardsStore.retainPolling();
  }, [autoPoll]);

  return viewSnap;
}

export function useAstroCardsCacheAgeMs(): number | null {
  return useSyncExternalStore(
    astroCardsStore.subscribe,
    astroCardsStore.getCacheAgeMs,
    astroCardsStore.getCacheAgeMs
  );
}
