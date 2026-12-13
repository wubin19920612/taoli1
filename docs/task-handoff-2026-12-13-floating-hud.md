# 任务交接：桌面浮窗 HUD V2 与跨市场差价自适应美化（2026-12-13）

## 1. 目标与范围
- 所属模块：前端浮窗盯盘（`FloatingWatchPanel` / `AppShell` / `AuthGate` / `LoginPage`）与标的查询「跨市场差价」表格（`InstrumentLookupPage`）。
- 目标：
  1. 为 `taoli1-desktop` 提供 `?floating_watch=standalone&theme=hud` 透明深海夜空玻璃 HUD 模式（对标 `WinMemPulse`）：38px 折叠态发光双彩条左胶囊、展开态当前活跃模式双霓虹概览进度条、4 模按比例发光背景能量条、底部 58%/42%「立即刷新 / 主面板」动作坞（复用 `window.open` 保持远程零 IPC）、`TAOLI_HUD_READY|v1` / `TAOLI_HUD_AUTH|v1` 标题握手及 401 会话自动复核；
  2. 将标的查询页「跨市场差价」由硬编码 `scroll={{ x: 1510 }}` 与固定像素列宽改为 9 列百分比自适应（操作列 9.5% 紧凑双行动作组），在常规桌面窗口下无需横向拖拽并升级开仓价差高亮与等宽排版。
- 严格边界：零改动后端代码、零影响网页浅色主界面、零破坏既有测试与 API 契约。

## 2. 分支与基线
- 基线：`origin/codex/frontend-localization-polish` & `origin/main`（`5045f10335d05e90dec87cc747958b02320babc3`）
- 工作分支：`feat/floating-hud`（独立工作树 `D:\taoli\taoli1\.worktrees\floating-hud`），提交并快进推送至 `origin/codex/frontend-localization-polish` 与 `origin/main`。

## 3. 关键代码入口与业务规则
- `frontend/src/utils/floatingWatch.ts`：`isHudStandaloneContext`、`HUD_READY_TITLE`（`TAOLI_HUD_READY|v1`）、`HUD_AUTH_TITLE`（`TAOLI_HUD_AUTH|v1`）。
- `frontend/src/components/AppShell.tsx`：识别 `?floating_watch=standalone&theme=hud`，挂载 `taoli-hud-transparent` 透明底类与深海夜空暗色 AntD Theme。
- `frontend/src/components/AuthGate.tsx` & `frontend/src/pages/LoginPage.tsx`：HUD 401 紧凑提示条、上报 `TAOLI_HUD_AUTH|v1` 阻止桌面端误收起、展开/聚焦时自动调用 `/api/auth/sessions` 复核共享 Cookie 恢复盯盘。
- `frontend/src/components/FloatingWatchPanel.tsx`：
  - 38px 折叠态保持 React `collapsed === false` 且组件真实可见，确保 10s 轮询持续运行；
  - 顶部双指标概览严格仅读取当前活跃 `mode` 的实时有效数据，不跨模式拼装未刷新或失败缓存；
  - 导航至主面板自动剥离 `floating_watch` 与 `theme=hud`。
- `frontend/src/pages/InstrumentLookupPage.tsx` & `frontend/src/styles.css`：跨市场差价 9 列保持原有 DOM 顺序（`td[3]` 为卖出市场）与移动端卡片响应，桌面端改为百分比自适应零横向滚动。

## 4. 测试结果
- `tsc -b && vite build`：通过（0 错误）。
- `vitest run tests/FloatingWatchPanel.test.tsx tests/InstrumentLookupPage.test.tsx tests/LoginAuth.test.tsx tests/AppShell.test.tsx`：4/4 文件，148/148 通过。
- 全量前端测试 `vitest run`：52/52 文件通过。
- 跨模型审计：经只读 Codex（`gpt-6.3-astra high`）两轮跨仓 Diff 审计，已修复全部高/中/低危问题。

## 5. 线上部署注意事项
- 2026-12-13 部署时线上 `taoli1-backend-1` 正在运行 `local/taoli1-backend:ef6c932`（12-11 防 OOM 灰度镜像），因本次为 100% 纯前端改动，生产更新仅通过 GitHub Actions 预构建 `ghcr.io/wubin19920612/taoli1-frontend:sha-<commit>` 并在 `taoli1-prod` 上固定 `BACKEND_IMAGE=local/taoli1-backend:ef6c932` 执行 `--no-deps --no-build frontend` 无损替换前端容器，保持后端零重启、零回退。
