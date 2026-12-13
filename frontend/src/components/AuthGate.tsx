import { useEffect, useState, type ReactNode } from "react";
import { ConfigProvider, theme } from "antd";
import { AUTH_REQUIRED_EVENT, clearLegacyPasswords, loginReturnPath } from "../api/auth";
import { LoginPage } from "../pages/LoginPage";
import { HUD_AUTH_TITLE, isHudStandaloneContext } from "../utils/floatingWatch";

const HUD_COMPACT_MAX_HEIGHT = 56;

export function AuthGate({ children }: { children: ReactNode }) {
  const [login, setLogin] = useState(() => {
    clearLegacyPasswords();
    return window.location.pathname === "/login";
  });
  const [hudMode, setHudMode] = useState(() => isHudStandaloneContext());
  const [compactStrip, setCompactStrip] = useState(
    () => typeof window !== "undefined" && window.innerHeight <= HUD_COMPACT_MAX_HEIGHT
  );

  useEffect(() => {
    const update = () => {
      setLogin(window.location.pathname === "/login");
      setHudMode(isHudStandaloneContext());
    };
    window.addEventListener(AUTH_REQUIRED_EVENT, update);
    window.addEventListener("popstate", update);
    // Covers a request that failed between initial rendering and effect setup.
    update();
    return () => {
      window.removeEventListener(AUTH_REQUIRED_EVENT, update);
      window.removeEventListener("popstate", update);
    };
  }, []);

  useEffect(() => {
    if (!login || !hudMode) return undefined;
    document.title = HUD_AUTH_TITLE;
    document.documentElement.classList.add("taoli-hud-transparent");
    document.body.classList.add("taoli-hud-transparent");
    let checking = false;
    const syncCompact = () => setCompactStrip(window.innerHeight <= HUD_COMPACT_MAX_HEIGHT);
    const recheckSession = async () => {
      if (checking) return;
      checking = true;
      try {
        // 主窗口重新完成后共享同一 WebView2 Cookie，切回浮窗或展开时自动复核会话恢复盯盘
        const resp = await fetch("/api/auth/sessions", { credentials: "same-origin" });
        if (resp.ok && window.location.pathname === "/login") {
          window.history.replaceState(null, "", loginReturnPath());
          window.dispatchEvent(new Event(AUTH_REQUIRED_EVENT));
        }
      } catch {
        // 保持登录态等待手动登录
      } finally {
        checking = false;
      }
    };
    const onResize = () => {
      const nextCompact = window.innerHeight <= HUD_COMPACT_MAX_HEIGHT;
      setCompactStrip(nextCompact);
      if (!nextCompact) void recheckSession();
    };
    const onVisible = () => {
      if (document.visibilityState === "visible") void recheckSession();
    };
    syncCompact();
    window.addEventListener("resize", onResize);
    window.addEventListener("focus", recheckSession);
    document.addEventListener("visibilitychange", onVisible);
    return () => {
      document.documentElement.classList.remove("taoli-hud-transparent");
      document.body.classList.remove("taoli-hud-transparent");
      window.removeEventListener("resize", onResize);
      window.removeEventListener("focus", recheckSession);
      document.removeEventListener("visibilitychange", onVisible);
    };
  }, [hudMode, login]);

  if (!login) return <>{children}</>;

  if (hudMode) {
    if (compactStrip) {
      return (
        <div className="floating-watch-hud-strip" role="status" aria-live="polite">
          <span className="hud-strip-msg hud-strip-warn">● 登录已过期 · 点展开重新登录</span>
        </div>
      );
    }
    return (
      <ConfigProvider
        theme={{
          algorithm: theme.darkAlgorithm,
          token: {
            colorPrimary: "#10b981",
            colorBgBase: "#0c1322",
            colorBgContainer: "#111b30",
            colorBorder: "rgba(148, 163, 184, 0.28)",
            borderRadius: 8
          }
        }}
      >
        <LoginPage hudMode />
      </ConfigProvider>
    );
  }

  return <LoginPage />;
}
