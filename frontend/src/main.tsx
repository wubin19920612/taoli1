import { AuthGate } from "./components/AuthGate";
import React from "react";
import ReactDOM from "react-dom/client";
import { ConfigProvider, theme } from "antd";
import zhCN from "antd/locale/zh_CN";
import dayjs from "dayjs";
import "dayjs/locale/zh-cn";

import { AppShell } from "./components/AppShell";
import { PageErrorBoundary } from "./components/PageErrorBoundary";
import { installVitePreloadErrorRecovery } from "./utils/chunkRecovery";
import "./styles.css";

dayjs.locale("zh-cn");
installVitePreloadErrorRecovery();

ReactDOM.createRoot(document.getElementById("root")!).render(
  <React.StrictMode>
    <ConfigProvider
      locale={zhCN}
      theme={{
        algorithm: theme.defaultAlgorithm,
        token: {
          colorPrimary: "#0f766e",
          borderRadius: 6,
          fontFamily:
            "Inter, ui-sans-serif, system-ui, -apple-system, BlinkMacSystemFont, Segoe UI, sans-serif"
        }
      }}
    >
      <PageErrorBoundary scope="root">
        <AuthGate><AppShell /></AuthGate>
      </PageErrorBoundary>
    </ConfigProvider>
  </React.StrictMode>
);
