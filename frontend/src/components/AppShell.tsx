import {
  AlertOutlined,
  ArrowDownOutlined,
  ArrowUpOutlined,
  BarChartOutlined,
  BgColorsOutlined,
  ClockCircleOutlined,
  ControlOutlined,
  DashboardOutlined,
  EyeInvisibleOutlined,
  FundProjectionScreenOutlined,
  HolderOutlined,
  KeyOutlined,
  LineChartOutlined,
  MoonOutlined,
  NotificationOutlined,
  NodeIndexOutlined,
  OrderedListOutlined,
  PushpinOutlined,
  RadarChartOutlined,
  SearchOutlined,
  StockOutlined,
  SettingOutlined,
  UndoOutlined
} from "@ant-design/icons";
import { Button, ConfigProvider, Layout, Menu, Modal, Segmented, Space, Spin, Tooltip, Typography, theme } from "antd";
import type { ThemeConfig } from "antd";
import {
  lazy,
  Suspense,
  useEffect,
  useMemo,
  useState,
  type ComponentType,
  type LazyExoticComponent,
  type ReactNode
} from "react";

import { FloatingWatchPanel } from "./FloatingWatchPanel";
import { PageErrorBoundary } from "./PageErrorBoundary";
import { getFeatures, getFloatingWatchSettings } from "../api/client";
import { TRIAGE_QUERY_KEYS } from "../api/triage";
import type { OptionalFeature } from "../api/types";
import {
  FLOATING_WATCH_NAVIGATE_MESSAGE,
  FLOATING_WATCH_UPDATED_EVENT,
  HUD_THEME_QUERY_PARAM,
  isHudStandaloneContext
} from "../utils/floatingWatch";

type PageKey =
  | "shadow-ledger"
  | "live-exec"
  | "dashboard"
  | "triage"
  | "astro-cards"
  | "astro-journal"
  | "funding"
  | "options-put"
  | "instrument"
  | "pair-monitor"
  | "premium-index"
  | "gate-twap"
  | "index-components"
  | "announcements"
  | "account-connections"
  | "settings";

type LazyPage = LazyExoticComponent<ComponentType>;
type NavigationItem = {
  key: PageKey;
  icon: ReactNode;
  label: string;
};

const lazyPages: Record<PageKey, LazyPage> = {
  "shadow-ledger": lazy(() => import("../pages/ShadowLedgerPage").then((module) => ({ default: module.ShadowLedgerPage }))),
  "live-exec": lazy(() => import("../pages/LiveExecPage").then((module) => ({ default: module.LiveExecPage }))),
  dashboard: lazy(() =>
    import("../pages/DashboardPage").then((module) => ({ default: module.DashboardPage }))
  ),
  triage: lazy(() =>
    import("../pages/TriagePage").then((module) => ({ default: module.TriagePage }))
  ),
  "astro-cards": lazy(() =>
    import("../pages/AstroCardsPage").then((module) => ({ default: module.AstroCardsPage }))
  ),
  "astro-journal": lazy(() =>
    import("../pages/AstroJournalPage").then((module) => ({ default: module.AstroJournalPage }))
  ),
  funding: lazy(() =>
    import("../pages/FundingArbitragePage").then((module) => ({
      default: module.FundingArbitragePage
    }))
  ),
  "options-put": lazy(() =>
    import("../pages/OptionsPutPage").then((module) => ({ default: module.OptionsPutPage }))
  ),
  instrument: lazy(() =>
    import("../pages/InstrumentLookupPage").then((module) => ({
      default: module.InstrumentLookupPage
    }))
  ),
  "pair-monitor": lazy(() =>
    import("../pages/PairMonitorPage").then((module) => ({
      default: module.PairMonitorPage
    }))
  ),
  "premium-index": lazy(() =>
    import("../pages/PremiumIndexPage").then((module) => ({
      default: module.PremiumIndexPage
    }))
  ),
  "gate-twap": lazy(() =>
    import("../pages/GateTwapPage").then((module) => ({ default: module.GateTwapPage }))
  ),
  "index-components": lazy(() =>
    import("../pages/IndexComponentChangesPage").then((module) => ({
      default: module.IndexComponentChangesPage
    }))
  ),
  announcements: lazy(() =>
    import("../pages/AnnouncementsPage").then((module) => ({
      default: module.AnnouncementsPage
    }))
  ),
  "account-connections": lazy(() =>
    import("../pages/AccountConnectionsPage").then((module) => ({
      default: module.AccountConnectionsPage
    }))
  ),
  settings: lazy(() =>
    import("../pages/SettingsPage").then((module) => ({ default: module.SettingsPage }))
  )
};

const pageKeys = Object.keys(lazyPages) as PageKey[];
const pageFeatures: Partial<Record<PageKey, OptionalFeature>> = {
  "gate-twap": "gate_twap"
};
const appearanceModeStorageKey = "taoli1:appearance-mode";
const appearanceModeExplicitKey = "taoli1:appearance-mode-explicit.v1";
const navigationOrderStorageKey = "taoli1:navigation-order.v1";
const floatingWatchVisibleStorageKey = "taoli1:floating-watch-visible.v1";
const standaloneFloatingWatchParam = "floating_watch";

const defaultNavigationItems: NavigationItem[] = [
  { key: "dashboard", icon: <DashboardOutlined />, label: "实时机会" },
  { key: "triage", icon: <RadarChartOutlined />, label: "半自动研判" },
  { key: "astro-cards", icon: <ControlOutlined />, label: "Astro 卡片" },
  { key: "astro-journal", icon: <BarChartOutlined />, label: "实盘账本" },
  { key: "funding", icon: <FundProjectionScreenOutlined />, label: "资金费率套利" },
  { key: "options-put", icon: <LineChartOutlined />, label: "期权雷达" },
  { key: "instrument", icon: <SearchOutlined />, label: "标的查询" },
  { key: "pair-monitor", icon: <StockOutlined />, label: "价差查询" },
  { key: "premium-index", icon: <LineChartOutlined />, label: "溢价指数" },
  { key: "gate-twap", icon: <ClockCircleOutlined />, label: "Gate 定时减仓" },
  { key: "index-components", icon: <NodeIndexOutlined />, label: "指数成分变更" },
  { key: "shadow-ledger", icon: <OrderedListOutlined />, label: "影子账本" },
  { key: "live-exec", icon: <StockOutlined />, label: "实盘" },
  { key: "announcements", icon: <NotificationOutlined />, label: "交易所公告" },
  { key: "account-connections", icon: <KeyOutlined />, label: "账户连接" },
  { key: "settings", icon: <SettingOutlined />, label: "参数与告警" }
];
const defaultNavigationOrder = defaultNavigationItems.map((item) => item.key);
const navigationItemsByKey = new Map(defaultNavigationItems.map((item) => [item.key, item]));

type AppearanceMode = "dark" | "quiet" | "standard";

const darkTheme: ThemeConfig = {
  algorithm: theme.darkAlgorithm,
  token: {
    colorPrimary: "#10b981",
    colorInfo: "#38bdf8",
    colorSuccess: "#34d399",
    colorWarning: "#fbbf24",
    colorError: "#f87171",
    colorLink: "#38bdf8",
    colorTextBase: "#f1f5f9",
    colorBgBase: "#0b1120",
    colorBgLayout: "#0b1120",
    colorBgContainer: "#111a2e",
    colorBgElevated: "#16223a",
    colorBorder: "rgba(148, 163, 184, 0.18)",
    colorBorderSecondary: "rgba(148, 163, 184, 0.12)",
    borderRadius: 8
  },
  components: {
    Button: {
      primaryShadow: "0 2px 10px rgba(16, 185, 129, 0.28)"
    },
    Menu: {
      darkItemBg: "#080e1c",
      darkItemColor: "#94a3b8",
      darkItemHoverBg: "rgba(148, 163, 184, 0.10)",
      darkItemHoverColor: "#f8fafc",
      darkItemSelectedBg: "rgba(16, 185, 129, 0.18)",
      darkItemSelectedColor: "#6ee7b7"
    },
    Segmented: {
      itemColor: "#94a3b8",
      itemHoverColor: "#f1f5f9",
      itemSelectedBg: "#1e293b",
      itemSelectedColor: "#6ee7b7",
      trackBg: "rgba(15, 23, 42, 0.88)"
    },
    Table: {
      headerBg: "#152038",
      headerColor: "#cbd5e1",
      headerSplitColor: "rgba(148, 163, 184, 0.14)",
      rowHoverBg: "#1a2844",
      borderColor: "rgba(148, 163, 184, 0.12)"
    },
    Card: {
      headerBg: "transparent"
    }
  }
};

const quietTheme: ThemeConfig = {
  token: {
    colorPrimary: "#586b66",
    colorInfo: "#66737a",
    colorSuccess: "#617168",
    colorWarning: "#81745f",
    colorError: "#806969",
    colorLink: "#536a65",
    colorTextBase: "#303836",
    colorBgBase: "#f3f5f4",
    colorBgLayout: "#ecefed",
    colorBgContainer: "#f7f8f7",
    colorBorder: "#d5dcda"
  },
  components: {
    Button: {
      primaryShadow: "none"
    },
    Menu: {
      darkItemBg: "#3d4543",
      darkItemColor: "#cbd1cf",
      darkItemHoverBg: "#4a5350",
      darkItemSelectedBg: "#59635f",
      darkItemSelectedColor: "#f4f6f5"
    },
    Segmented: {
      itemColor: "#66706d",
      itemSelectedBg: "#f8f9f8",
      itemSelectedColor: "#303836",
      trackBg: "#e4e8e6"
    }
  }
};

function initialAppearanceMode(): AppearanceMode {
  if (typeof window === "undefined") {
    return "standard";
  }
  try {
    const saved = window.localStorage.getItem(appearanceModeStorageKey);
    const explicit = window.localStorage.getItem(appearanceModeExplicitKey) === "1";
    if (saved === "dark" || saved === "quiet") {
      return saved;
    }
    if (saved === "standard" && explicit) {
      return "standard";
    }
    // 桌面客户端主窗默认携带 ?theme=dark；若用户未显式切回原配色，则自动启用深海暗夜量化终端主题
    if (new URLSearchParams(window.location.search).get(HUD_THEME_QUERY_PARAM) === "dark") {
      return "dark";
    }
    return "standard";
  } catch {
    return "standard";
  }
}

function normalizeNavigationOrder(value: unknown): PageKey[] {
  const requested = Array.isArray(value) ? value : [];
  const known = requested.filter(
    (key, index): key is PageKey => typeof key === "string"
      && isPageKey(key)
      && requested.indexOf(key) === index
  );
  // Insert the new page beside the ledger for users with an existing saved menu.
  if (known.includes("shadow-ledger") && !known.includes("live-exec")) {
    known.splice(known.indexOf("shadow-ledger") + 1, 0, "live-exec");
  }
  if (known.includes("funding") && !known.includes("options-put")) {
    known.splice(known.indexOf("funding") + 1, 0, "options-put");
  }
  if (known.includes("dashboard") && !known.includes("triage")) {
    known.splice(known.indexOf("dashboard") + 1, 0, "triage");
  }
  if (known.includes("triage") && !known.includes("astro-cards")) {
    known.splice(known.indexOf("triage") + 1, 0, "astro-cards");
  }
  if (known.includes("astro-cards") && !known.includes("astro-journal")) {
    known.splice(known.indexOf("astro-cards") + 1, 0, "astro-journal");
  }
  return [...known, ...defaultNavigationOrder.filter((key) => !known.includes(key))];
}

function initialNavigationOrder(): PageKey[] {
  if (typeof window === "undefined") {
    return defaultNavigationOrder;
  }
  try {
    return normalizeNavigationOrder(JSON.parse(window.localStorage.getItem(navigationOrderStorageKey) ?? "[]"));
  } catch {
    return defaultNavigationOrder;
  }
}

function moveNavigationItem(order: PageKey[], key: PageKey, targetIndex: number): PageKey[] {
  const currentIndex = order.indexOf(key);
  if (currentIndex < 0) return order;
  const nextIndex = Math.max(0, Math.min(order.length - 1, targetIndex));
  if (currentIndex === nextIndex) return order;
  const next = [...order];
  next.splice(currentIndex, 1);
  next.splice(nextIndex, 0, key);
  return next;
}

function placeNavigationItem(order: PageKey[], key: PageKey, target: PageKey, after: boolean): PageKey[] {
  if (key === target) return order;
  const next = order.filter((item) => item !== key);
  const targetIndex = next.indexOf(target);
  if (targetIndex < 0) return order;
  next.splice(targetIndex + Number(after), 0, key);
  return next;
}

function isPageKey(value: string | null): value is PageKey {
  return value !== null && pageKeys.includes(value as PageKey);
}

function pageFromUrl(): PageKey | null {
  if (typeof window === "undefined") {
    return null;
  }
  const normalizedPath = window.location.pathname.replace(/\/+$/, "");
  if (normalizedPath === "/triage") return "triage";
  const requested = new URLSearchParams(window.location.search).get("page");
  // Retain old bookmarks and navigation events as an alias for the settings history tab.
  if (requested === "history") return "settings";
  return isPageKey(requested) ? requested : null;
}

function isStandaloneFloatingWatchWindow(): boolean {
  if (typeof window === "undefined") {
    return false;
  }
  return new URLSearchParams(window.location.search).get(standaloneFloatingWatchParam) === "standalone";
}

function isStandaloneTriageQueueWindow(): boolean {
  if (typeof window === "undefined") {
    return false;
  }
  return pageFromUrl() === "triage" && new URLSearchParams(window.location.search).get("mode") === "queue";
}

function pushPageToUrl(page: PageKey): void {
  if (typeof window === "undefined") {
    return;
  }
  const url = new URL(window.location.href);
  if (page !== "triage") {
    if (url.pathname.replace(/\/+$/, "") === "/triage") {
      url.pathname = "/";
    }
    for (const key of TRIAGE_QUERY_KEYS) {
      url.searchParams.delete(key);
    }
  }
  url.searchParams.set("page", page);
  window.history.pushState({}, "", `${url.pathname}${url.search}${url.hash}`);
}

export function AppShell() {
  const [disabledFeatures, setDisabledFeatures] = useState<OptionalFeature[]>([]);
  const [featuresLoaded, setFeaturesLoaded] = useState(false);
  const [standaloneFloatingWatch, setStandaloneFloatingWatch] = useState(isStandaloneFloatingWatchWindow);
  const [standaloneTriageQueue, setStandaloneTriageQueue] = useState(isStandaloneTriageQueueWindow);
  const [page, setPage] = useState<PageKey>(() => pageFromUrl() ?? "dashboard");
  const [appearanceMode, setAppearanceMode] = useState<AppearanceMode>(initialAppearanceMode);
  const [navigationOrder, setNavigationOrder] = useState<PageKey[]>(initialNavigationOrder);
  const [draftNavigationOrder, setDraftNavigationOrder] = useState<PageKey[]>(initialNavigationOrder);
  const [navigationOrderOpen, setNavigationOrderOpen] = useState(false);
  const [draggingPage, setDraggingPage] = useState<PageKey | null>(null);
  const [floatingWatchVisible, setFloatingWatchVisible] = useState(
    () => window.localStorage.getItem(floatingWatchVisibleStorageKey) === "1"
  );
  const CurrentPage = useMemo(() => lazyPages[page], [page]);
  const quietMode = appearanceMode === "quiet";
  const darkMode = appearanceMode === "dark";
  const navigationItems = useMemo(
    () => navigationOrder
      .filter((key) => !disabledFeatures.includes(pageFeatures[key]!))
      .map((key) => {
        const item = navigationItemsByKey.get(key);
        if (!item) return undefined;
        if (quietMode && key === "astro-cards") {
          return { ...item, label: "卡片配置" };
        }
        return item;
      })
      .filter((item): item is NavigationItem => Boolean(item)),
    [navigationOrder, disabledFeatures, quietMode]
  );
  const pageFeature = pageFeatures[page];
  const pageDisabled = pageFeature !== undefined && disabledFeatures.includes(pageFeature);

  useEffect(() => {
    let cancelled = false;
    void getFeatures()
      .then((features) => {
        if (!cancelled) setDisabledFeatures(Array.isArray(features.disabled) ? features.disabled : []);
      })
      .catch(() => {
        if (!cancelled) setDisabledFeatures([]);
      })
      .finally(() => {
        if (!cancelled) setFeaturesLoaded(true);
      });
    return () => { cancelled = true; };
  }, []);

  const handleAppearanceModeChange = (nextMode: AppearanceMode) => {
    setAppearanceMode(nextMode);
    try {
      window.localStorage.setItem(appearanceModeStorageKey, nextMode);
      window.localStorage.setItem(appearanceModeExplicitKey, "1");
    } catch {
      // The selected mode still applies for this session when storage is unavailable.
    }
  };

  useEffect(() => {
    if (standaloneFloatingWatch || standaloneTriageQueue) return;
    try {
      window.localStorage.setItem(appearanceModeStorageKey, appearanceMode);
    } catch {
      // The selected mode still applies for this session when storage is unavailable.
    }
  }, [appearanceMode, standaloneFloatingWatch, standaloneTriageQueue]);

  useEffect(() => {
    try {
      window.localStorage.setItem(navigationOrderStorageKey, JSON.stringify(navigationOrder));
    } catch {
      // The selected order still applies for this session when storage is unavailable.
    }
  }, [navigationOrder]);

  useEffect(() => {
    const syncPageFromUrl = () => {
      setStandaloneFloatingWatch(isStandaloneFloatingWatchWindow());
      setStandaloneTriageQueue(isStandaloneTriageQueueWindow());
      setPage(pageFromUrl() ?? "dashboard");
    };
    window.addEventListener("popstate", syncPageFromUrl);
    window.addEventListener("taoli1:navigate", syncPageFromUrl);
    return () => {
      window.removeEventListener("popstate", syncPageFromUrl);
      window.removeEventListener("taoli1:navigate", syncPageFromUrl);
    };
  }, []);

  useEffect(() => {
    if (standaloneFloatingWatch || standaloneTriageQueue) return undefined;
    const navigateFromFloatingWatch = (event: MessageEvent) => {
      if (event.origin !== window.location.origin) return;
      const data = event.data as { type?: unknown; destination?: unknown } | null;
      if (
        !data
        || data.type !== FLOATING_WATCH_NAVIGATE_MESSAGE
        || typeof data.destination !== "string"
      ) {
        return;
      }
      const destination = new URL(data.destination, window.location.origin);
      if (destination.origin !== window.location.origin) return;
      window.history.pushState({}, "", `${destination.pathname}${destination.search}${destination.hash}`);
      window.dispatchEvent(new Event("taoli1:navigate"));
    };
    window.addEventListener("message", navigateFromFloatingWatch);
    return () => window.removeEventListener("message", navigateFromFloatingWatch);
  }, [standaloneFloatingWatch, standaloneTriageQueue]);

  useEffect(() => {
    if (standaloneFloatingWatch || standaloneTriageQueue) return undefined;
    const showFloatingWatch = () => {
      setFloatingWatchVisible(true);
      window.localStorage.setItem(floatingWatchVisibleStorageKey, "1");
    };
    window.addEventListener(FLOATING_WATCH_UPDATED_EVENT, showFloatingWatch);
    return () => window.removeEventListener(FLOATING_WATCH_UPDATED_EVENT, showFloatingWatch);
  }, [standaloneFloatingWatch, standaloneTriageQueue]);

  useEffect(() => {
    if (standaloneFloatingWatch || standaloneTriageQueue) return;
    if (window.localStorage.getItem(floatingWatchVisibleStorageKey) !== null) return;
    let cancelled = false;
    void getFloatingWatchSettings()
      .then((settings) => {
        if (
          !cancelled
          && window.localStorage.getItem(floatingWatchVisibleStorageKey) === null
          && settings.symbols.length + settings.pair_ids.length > 0
        ) {
          setFloatingWatchVisible(true);
          window.localStorage.setItem(floatingWatchVisibleStorageKey, "1");
        }
      })
      .catch(() => {
        // The header button remains available when the initial sync is unavailable.
      });
    return () => {
      cancelled = true;
    };
  }, [standaloneFloatingWatch, standaloneTriageQueue]);

  useEffect(() => {
    const hudActive = standaloneFloatingWatch && isHudStandaloneContext();
    if (!hudActive) return undefined;
    document.documentElement.classList.add("taoli-hud-transparent");
    document.body.classList.add("taoli-hud-transparent");
    return () => {
      document.documentElement.classList.remove("taoli-hud-transparent");
      document.body.classList.remove("taoli-hud-transparent");
    };
  }, [standaloneFloatingWatch]);

  useEffect(() => {
    const darkActive = !standaloneFloatingWatch && darkMode;
    document.documentElement.classList.toggle("taoli-theme-dark", darkActive);
    document.body.classList.toggle("taoli-theme-dark", darkActive);
    return () => {
      document.documentElement.classList.remove("taoli-theme-dark");
      document.body.classList.remove("taoli-theme-dark");
    };
  }, [darkMode, standaloneFloatingWatch]);

  if (standaloneFloatingWatch) {
    const hudMode = isHudStandaloneContext();
    const closeStandaloneWindow = () => {
      window.close();
      window.setTimeout(() => {
        if (window.closed) return;
        const url = new URL(window.location.href);
        url.searchParams.delete(standaloneFloatingWatchParam);
        url.searchParams.delete(HUD_THEME_QUERY_PARAM);
        if (!url.searchParams.has("page")) url.searchParams.set("page", "dashboard");
        window.history.replaceState({}, "", `${url.pathname}${url.search}${url.hash}`);
        setStandaloneFloatingWatch(false);
      }, 0);
    };
    const standaloneTheme = hudMode
      ? {
        algorithm: theme.darkAlgorithm,
        token: {
          colorPrimary: "#10b981",
          colorBgBase: "#0c1322",
          colorBgContainer: "#111b30",
          colorBorder: "rgba(148, 163, 184, 0.28)",
          borderRadius: 8
        }
      }
      : (darkMode ? darkTheme : quietMode ? quietTheme : undefined);
    return (
      <ConfigProvider theme={standaloneTheme}>
        <main className={`floating-watch-standalone-shell${hudMode ? " floating-watch-hud-shell" : ` app-shell-${appearanceMode}`}`}>
          <FloatingWatchPanel
            visible
            standalone
            hudMode={hudMode}
            onClose={closeStandaloneWindow}
          />
        </main>
      </ConfigProvider>
    );
  }

  if (standaloneTriageQueue) {
    const TriageQueuePage = lazyPages.triage;
    return (
      <ConfigProvider theme={darkMode ? darkTheme : quietMode ? quietTheme : undefined}>
        <main className={`triage-queue-standalone-shell app-shell-${appearanceMode}`}>
          <PageErrorBoundary resetKey="triage-queue">
            <Suspense fallback={<div className="page-loading"><Spin size="large" /></div>}>
              <TriageQueuePage />
            </Suspense>
          </PageErrorBoundary>
        </main>
      </ConfigProvider>
    );
  }

  return (
    <ConfigProvider theme={darkMode ? darkTheme : quietMode ? quietTheme : undefined}>
      <Layout className={`app-shell app-shell-${appearanceMode}`}>
        <Layout.Sider breakpoint="xl" collapsedWidth={0} width={216} className="app-sider">
          <div className="brand">
            <Space>
              <AlertOutlined />
              <Typography.Text strong>{quietMode ? "数据台" : "套利雷达"}</Typography.Text>
            </Space>
            <Tooltip title="调整菜单顺序">
              <Button
                className="navigation-order-trigger"
                type="text"
                aria-label="调整菜单顺序"
                icon={<OrderedListOutlined />}
                onClick={() => {
                  setDraftNavigationOrder(navigationOrder);
                  setNavigationOrderOpen(true);
                }}
              />
            </Tooltip>
          </div>
          <Menu
            theme="dark"
            mode="inline"
            selectedKeys={[page]}
            onClick={(item) => {
              const nextPage = item.key as PageKey;
              setPage(nextPage);
              pushPageToUrl(nextPage);
            }}
            items={navigationItems}
          />
        </Layout.Sider>
        <Layout>
          <Layout.Header className="app-header">
            <Typography.Title level={3}>{quietMode ? "数据工作台" : "CEX 套利雷达"}</Typography.Title>
            <Space className="app-header-tools" size={10}>
              <Tooltip title={floatingWatchVisible ? "隐藏关注浮窗" : "打开关注浮窗"}>
                <Button
                  aria-label={floatingWatchVisible ? "隐藏关注浮窗" : "打开关注浮窗"}
                  type={floatingWatchVisible ? "primary" : "default"}
                  icon={<PushpinOutlined />}
                  onClick={() => {
                    const next = !floatingWatchVisible;
                    setFloatingWatchVisible(next);
                    window.localStorage.setItem(floatingWatchVisibleStorageKey, next ? "1" : "0");
                  }}
                >
                  关注
                </Button>
              </Tooltip>
              <Tooltip title="切换显示配色">
                <Segmented
                  className="appearance-switch"
                  size="small"
                  aria-label="显示配色"
                  value={appearanceMode}
                  options={[
                    { label: "暗夜", value: "dark", icon: <MoonOutlined /> },
                    { label: "低调", value: "quiet", icon: <EyeInvisibleOutlined /> },
                    { label: "原配色", value: "standard", icon: <BgColorsOutlined /> }
                  ]}
                  onChange={(value) => handleAppearanceModeChange(value as AppearanceMode)}
                />
              </Tooltip>
            </Space>
          </Layout.Header>
          <Layout.Content className="app-content">
            <PageErrorBoundary scope="page" resetKey={page}>
              <Suspense
                fallback={
                  <div className="page-loading">
                    <Spin />
                  </div>
                }
              >
                {pageFeature && !featuresLoaded ? (
                  <div className="page-loading"><Spin /></div>
                ) : pageDisabled ? (
                  <Typography.Text>该功能已停用</Typography.Text>
                ) : <CurrentPage />}
              </Suspense>
            </PageErrorBoundary>
          </Layout.Content>
        </Layout>
        <Modal
          title="调整菜单顺序"
          open={navigationOrderOpen}
          width={520}
          onCancel={() => setNavigationOrderOpen(false)}
          footer={(
            <div className="navigation-order-footer">
              <Button
                aria-label="恢复默认菜单顺序"
                icon={<UndoOutlined />}
                onClick={() => setDraftNavigationOrder(defaultNavigationOrder)}
              >
                恢复默认
              </Button>
              <Space>
                <Button aria-label="取消调整菜单顺序" onClick={() => setNavigationOrderOpen(false)}>取消</Button>
                <Button
                  type="primary"
                  aria-label="保存菜单顺序"
                  onClick={() => {
                    setNavigationOrder(draftNavigationOrder);
                    setNavigationOrderOpen(false);
                  }}
                >
                  保存
                </Button>
              </Space>
            </div>
          )}
        >
          <ol className="navigation-order-list">
            {draftNavigationOrder.map((key, index) => {
              const item = navigationItemsByKey.get(key);
              if (!item || disabledFeatures.includes(pageFeatures[key]!)) return null;
              return (
                <li
                  key={key}
                  className={draggingPage === key ? "navigation-order-item navigation-order-item-dragging" : "navigation-order-item"}
                  draggable
                  onDragStart={(event) => {
                    setDraggingPage(key);
                    event.dataTransfer.effectAllowed = "move";
                    event.dataTransfer.setData("text/plain", key);
                  }}
                  onDragOver={(event) => {
                    event.preventDefault();
                    event.dataTransfer.dropEffect = "move";
                  }}
                  onDrop={(event) => {
                    event.preventDefault();
                    const draggedKey = draggingPage ?? event.dataTransfer.getData("text/plain");
                    if (!isPageKey(draggedKey)) return;
                    const bounds = event.currentTarget.getBoundingClientRect();
                    setDraftNavigationOrder((current) => placeNavigationItem(
                      current,
                      draggedKey,
                      key,
                      event.clientY > bounds.top + bounds.height / 2
                    ));
                    setDraggingPage(null);
                  }}
                  onDragEnd={() => setDraggingPage(null)}
                >
                  <span className="navigation-order-handle" aria-hidden="true"><HolderOutlined /></span>
                  <span className="navigation-order-icon" aria-hidden="true">{item.icon}</span>
                  <span className="navigation-order-label">{item.label}</span>
                  <Space className="navigation-order-actions" size={2}>
                    <Tooltip title="上移">
                      <Button
                        type="text"
                        size="small"
                        aria-label={`上移 ${item.label}`}
                        icon={<ArrowUpOutlined />}
                        disabled={index === 0}
                        onClick={() => setDraftNavigationOrder((current) => moveNavigationItem(current, key, index - 1))}
                      />
                    </Tooltip>
                    <Tooltip title="下移">
                      <Button
                        type="text"
                        size="small"
                        aria-label={`下移 ${item.label}`}
                        icon={<ArrowDownOutlined />}
                        disabled={index === draftNavigationOrder.length - 1}
                        onClick={() => setDraftNavigationOrder((current) => moveNavigationItem(current, key, index + 1))}
                      />
                    </Tooltip>
                  </Space>
                </li>
              );
            })}
          </ol>
        </Modal>
        <FloatingWatchPanel
          visible={floatingWatchVisible}
          onClose={() => {
            setFloatingWatchVisible(false);
            window.localStorage.setItem(floatingWatchVisibleStorageKey, "0");
          }}
        />
      </Layout>
    </ConfigProvider>
  );
}
