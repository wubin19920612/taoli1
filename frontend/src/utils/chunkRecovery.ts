export const CHUNK_RELOAD_STORAGE_KEY = "taoli1:chunk-reload-at.v1";
export const CHUNK_RELOAD_COOLDOWN_MS = 15_000;

const CHUNK_ERROR_PATTERNS = [
  /failed to fetch dynamically imported module/i,
  /importing a module script failed/i,
  /error loading dynamically imported module/i,
  /unable to preload css/i,
  /failed to load module script/i,
  /loading chunk [^\s]+ failed/i,
  /chunkloaderror/i,
];

let reloadInFlight = false;

function defaultReload(): void {
  window.location.reload();
}

export function isChunkLoadError(error: unknown): boolean {
  if (!error) return false;
  const name = typeof error === "object" && error !== null && "name" in error
    ? String((error as { name?: unknown }).name ?? "")
    : "";
  const message = typeof error === "object" && error !== null && "message" in error
    ? String((error as { message?: unknown }).message ?? "")
    : String(error);
  const text = `${name} ${message}`;
  return CHUNK_ERROR_PATTERNS.some((pattern) => pattern.test(text));
}

export function tryReloadOnceForChunkError(
  reloadFn: () => void = defaultReload,
  now: number = Date.now(),
): boolean {
  if (reloadInFlight) return true;
  try {
    const raw = window.sessionStorage.getItem(CHUNK_RELOAD_STORAGE_KEY);
    if (raw !== null) {
      const last = Number(raw);
      if (Number.isFinite(last) && now >= last && now - last < CHUNK_RELOAD_COOLDOWN_MS) {
        return false;
      }
    }
    window.sessionStorage.setItem(CHUNK_RELOAD_STORAGE_KEY, String(now));
  } catch {
    // 若 sessionStorage 不可用，禁止盲目自动重载以防死循环，交由 ErrorBoundary 展示手动刷新按钮。
    return false;
  }

  reloadInFlight = true;
  try {
    reloadFn();
    return true;
  } catch {
    reloadInFlight = false;
    return false;
  }
}

export function forceManualReload(reloadFn: () => void = defaultReload): void {
  try {
    window.sessionStorage.removeItem(CHUNK_RELOAD_STORAGE_KEY);
  } catch {
    // 忽略受限存储错误，继续执行用户显式触发的重载。
  }
  reloadInFlight = true;
  try {
    reloadFn();
  } catch {
    reloadInFlight = false;
  }
}

export function installVitePreloadErrorRecovery(
  target: Window = window,
  reloadFn: () => void = defaultReload,
): () => void {
  const onPreloadError = (event: Event) => {
    if (tryReloadOnceForChunkError(reloadFn)) {
      event.preventDefault();
    }
  };
  target.addEventListener("vite:preloadError", onPreloadError);
  return () => {
    target.removeEventListener("vite:preloadError", onPreloadError);
  };
}

export function resetChunkRecoveryStateForTests(): void {
  reloadInFlight = false;
}
