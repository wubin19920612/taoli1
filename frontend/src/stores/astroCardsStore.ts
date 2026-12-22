import { useEffect, useSyncExternalStore } from "react";

import {
  fetchWebAstroCards,
  type WebAstroCard,
  type WebAstroGateMonitorStatus,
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

const INITIAL_SNAPSHOT: AstroCardsStoreSnapshot = {
  cards: [],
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

type Listener = () => void;

class AstroCardsStore {
  private snapshot: AstroCardsStoreSnapshot = {
    ...INITIAL_SNAPSHOT,
    pollMode: loadInitialPollMode(),
  };
  private listeners = new Set<Listener>();
  private pollSubscribers = 0;
  private stopPoll: (() => void) | null = null;
  private pollModeExplicit = false;
  private inflight: Promise<void> | null = null;
  private nextAllowedAtMs = 0;
  private switchMutationSeq = 0;

  getSnapshot = (): AstroCardsStoreSnapshot => this.snapshot;

  subscribe = (listener: Listener): (() => void) => {
    this.listeners.add(listener);
    return () => {
      this.listeners.delete(listener);
    };
  };

  private emit(partial: Partial<AstroCardsStoreSnapshot>): void {
    this.snapshot = { ...this.snapshot, ...partial };
    for (const listener of this.listeners) {
      listener();
    }
  }

  hasSubscribers(): boolean {
    return this.listeners.size > 0;
  }

  refresh = async (options?: { silent?: boolean; force?: boolean; afterInflight?: boolean }): Promise<void> => {
    if (this.inflight) {
      if (options?.afterInflight) {
        // 强刷（如实盘复检后）：等在途旧轮询落地后再补发一次新拉取，防旧快照倒盖（P2-2）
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
    this.inflight = fetchWebAstroCards()
      .then((res) => {
        this.nextAllowedAtMs = 0;
        const switchStatus =
          this.switchMutationSeq === seqAtStart ? res.switch : this.snapshot.switchStatus;
        this.emit({
          cards: res.cards,
          totalCount: res.total_count,
          fetchedAtMs: res.fetched_at_ms,
          cacheAgeMs: res.cache_age_ms,
          switchStatus,
          gateMonitorStatus: res.gate_monitor_status ?? null,
          unknownCardIds: res.unknown_card_ids,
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
    this.emit({
      cards: nextCards,
      totalCount: exists ? this.snapshot.totalCount : this.snapshot.totalCount + 1,
      unknownCardIds: Array.from(nextUnknown),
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
    this.emit({
      cards: nextCards,
      totalCount: existed ? Math.max(0, this.snapshot.totalCount - 1) : this.snapshot.totalCount,
      unknownCardIds: nextUnknown,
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
