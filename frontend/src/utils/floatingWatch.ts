import { mutateFloatingWatchItem } from "../api/client";
import type { FloatingWatchSettings } from "../api/types";

export const FLOATING_WATCH_UPDATED_EVENT = "taoli1:floating-watch-updated";
export const FLOATING_WATCH_NAVIGATE_MESSAGE = "taoli1:floating-watch-navigate";
export const HUD_THEME_QUERY_PARAM = "theme";
export const HUD_THEME_QUERY_VALUE = "hud";
export const HUD_READY_TITLE = "TAOLI_HUD_READY|v1";
export const HUD_AUTH_TITLE = "TAOLI_HUD_AUTH|v1";

function hasHudParams(url: URL): boolean {
  return (
    url.searchParams.get("floating_watch") === "standalone"
    && url.searchParams.get(HUD_THEME_QUERY_PARAM) === HUD_THEME_QUERY_VALUE
  );
}

/** 识别当前是否处于桌面端 HUD 浮窗上下文（兼容 401 跳转到 /login?next=... 场景）。 */
export function isHudStandaloneContext(href?: string): boolean {
  if (typeof window === "undefined" && !href) return false;
  try {
    const baseOrigin = typeof window !== "undefined" ? window.location.origin : "http://localhost";
    const current = new URL(href ?? window.location.href, baseOrigin);
    if (hasHudParams(current)) return true;
    if (current.pathname === "/login") {
      const next = current.searchParams.get("next");
      if (!next) return false;
      const target = new URL(next, current.origin);
      return target.origin === current.origin && hasHudParams(target);
    }
    return false;
  } catch {
    return false;
  }
}

function announce(settings: FloatingWatchSettings): void {
  window.dispatchEvent(new CustomEvent<FloatingWatchSettings>(FLOATING_WATCH_UPDATED_EVENT, {
    detail: settings
  }));
}

async function mutate(
  action: "add" | "remove",
  itemType: "symbol" | "pair",
  value: string
): Promise<FloatingWatchSettings> {
  const saved = await mutateFloatingWatchItem(action, itemType, value);
  announce(saved);
  return saved;
}

export async function addFloatingWatchSymbol(symbol: string): Promise<FloatingWatchSettings> {
  return mutate("add", "symbol", symbol);
}

export async function addFloatingWatchPair(pairId: string): Promise<FloatingWatchSettings> {
  return mutate("add", "pair", pairId);
}

export async function removeFloatingWatchSymbol(symbol: string): Promise<FloatingWatchSettings> {
  return mutate("remove", "symbol", symbol);
}

export async function removeFloatingWatchPair(pairId: string): Promise<FloatingWatchSettings> {
  return mutate("remove", "pair", pairId);
}
