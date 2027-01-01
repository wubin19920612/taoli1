/// <reference types="vitest" />
import react from "@vitejs/plugin-react";
import { defineConfig, loadEnv, type UserConfig } from "vite";
import type { InlineConfig } from "vitest";

type ViteConfig = UserConfig & { test: InlineConfig };

export default defineConfig(({ mode }) => {
  const env = loadEnv(mode, ".", "");
  const proxyTarget = env.VITE_PROXY_TARGET ?? "http://127.0.0.1:8000";
  return {
  plugins: [react()],
  server: {
    port: 3000,
    proxy: {
      // Preserve the browser's Host for the session-only admin origin check.
      "/api/live-exec": { target: proxyTarget, changeOrigin: false },
      "/api": {
        target: proxyTarget,
        changeOrigin: true
      }
    }
  },
  build: {
    chunkSizeWarningLimit: 1200,
    rollupOptions: {
      output: {
        manualChunks(id) {
          const norm = id.replace(/\\/g, "/");
          if (!norm.includes("/node_modules/")) {
            return undefined;
          }
          if (norm.includes("/node_modules/lightweight-charts/")) {
            return "charts";
          }
          if (
            norm.includes("/node_modules/react/") ||
            norm.includes("/node_modules/react-dom/") ||
            norm.includes("/node_modules/scheduler/") ||
            norm.includes("/node_modules/@babel/runtime/") ||
            norm.includes("/node_modules/classnames/") ||
            norm.includes("/node_modules/rc-util/") ||
            norm.includes("/node_modules/@rc-component/util/")
          ) {
            return "react-vendor";
          }
          if (
            norm.includes("/node_modules/@ant-design/icons/") ||
            norm.includes("/node_modules/@ant-design/icons-svg/") ||
            norm.includes("/node_modules/@ant-design/colors/") ||
            norm.includes("/node_modules/@ant-design/fast-color/")
          ) {
            return "antd-icons";
          }
          if (
            norm.includes("/node_modules/antd/") ||
            norm.includes("/node_modules/@ant-design/") ||
            norm.includes("/node_modules/rc-") ||
            norm.includes("/node_modules/@rc-component/")
          ) {
            return "antd-core";
          }
          return undefined;
        }
      }
    }
  },
  test: {
    environment: "jsdom",
    globals: true,
    setupFiles: ["./tests/setup.ts"],
    css: false,
    minWorkers: 1
  }
} as ViteConfig;
});
