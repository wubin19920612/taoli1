# 期权雷达二期 M3（飞书监控告警 + 买卖持仓提醒）交付交接文档（2026-12-07）

- **工作树 / 分支**：`D:\taoli\taoli1\.worktrees\options-radar-m3` / `feat/options-radar-m3`（基线 `e825b0e`，本地已提交，**尚未推送、尚未部署生产**）
- **规格文档**：[options-radar-m3-spec-2026-12-07.md](options-radar-m3-spec-2026-12-07.md)
- **范围红线**：聚焦 Binance（USDT 正向 `linear`）+ OKX（主力币本位 `BTC-USD`/`ETH-USD` `inverse`，过滤 `*_UM` 死盘）+ Deribit（只读 IV 基准锚）；全只读公开行情，不含双币赢、不含 Bybit、不接私钥、不自动下单、严禁前端输入 Webhook URL；双环境变量默认关闭（`OPTIONS_RADAR_MONITOR_ENABLED=False`、`OPTIONS_RADAR_MONITOR_NOTIFY_ENABLED=False`），空任务零上游外呼；不加入 `/api/health/ready` 关键列表；100% 兼容一期 `/api/options/put/*`、M1 `/api/options/radar/*`、M2 `/api/options/radar/arb/*` 与老用户菜单。

---

## 一、核心交付清单（20 个文件）

### 1. WP-M3A：数据契约、Schema 与 SQLite 原子仓储
- `backend/app/db/schema.py`：幂等新增 `options_alert_rules`、`options_positions`、`options_monitor_state`（含 `state_version`）、`options_alert_events` 4 张结构化表及 4 个查询/清理索引，不触碰任何既有表。
- `backend/app/models/options_monitor.py`：定义 `OptionsMonitorSettings`（含 UTC+8 静默校验）、6 类强类型规则参数模型、规则/持仓/估值/平仓/状态/事件模型；全部入参 `extra="forbid", allow_inf_nan=False, frozen=True`，`DecimalStr` 统一无损十进制字符串格式化（不调 `.normalize()`、无科学计数法），SQLite int64 时间戳上限，受控 `delivery_error` 字符白名单，事件 `payload_json` 限 8 KiB / 4 层并拦截 `1e999`。
- `backend/app/db/options_monitor_repo.py`：专用 512 KiB 小缓存连接工厂 `connect_options_monitor_db` + `OptionsMonitorRepository`（每连接 `asyncio.Lock` + `isolated_write_transaction` + `BEGIN IMMEDIATE`）：
  - 单事务原子配额（40 规则 / 100 活跃持仓）、单事务 `patch_settings` 防跨连接丢更新、配置损坏保护性停机（`enabled=False`）；
  - `revision` + `state_version` 乐观并发守卫、分通道写列彻底隔离 `live`/`shadow` 冷却、`sys:` 命名空间保护、`dte_notified_hours_json` 永久里程碑（`shadow` 不消耗 live 里程碑）、坏规则/坏持仓隔离不拖垮整表、整笔平仓幂等/冲突语义、60s 持久化原子 `test-notify` 占窗、跳过 `delivery_unknown` 且带批次预算的分批清理。
- `backend/tests/test_options_monitor_repo.py`：18 个离线 SQLite 并发与事务单测全绿。

### 2. WP-M3B：纯函数评估引擎与两阶段后台监控服务
- `backend/app/services/options/monitor_engine.py`：128 位 Decimal 无 I/O 纯函数引擎：
  - `plan_fetch_requirements` 按需提取最小依赖并集（纯到期持仓与未核验合约零拉链）；
  - 6 类规则全复用 M1/M2 公开纯函数（严守 30s/180s 新鲜度、防误导门禁、缺失资费不填 0、无“无风险硬套利”文案）；
  - `valuate_position_with_exact` 实现 OKX `inverse` 原币真源盈亏（含 `entry_fee_currency=='USDT'` 按入场隐含汇率可审计换算、缺 `entry_native_price` 停用价格提醒）、Binance `linear` 一档最优价估值（深度未知透明标注、绝不用 `mark`/`0` 替代）、未舍入 Decimal 精准触发、实值三态精确边界（`itm` / `at_strike` / `near_strike` / `otm`）。
- `backend/app/services/options/monitor_service.py`：`OptionsRadarMonitor` 两阶段循环：
  - 阶段 1 纯本地零网络优先规划到期提醒与无条件推进 `open -> expired`（停机恢复仅选最紧迫档位不连发三条）；
  - 阶段 2 `asyncio.Semaphore(2)` 受限并发 + 总截止时间按需复用单飞缓存，逐条隔离数据/算术异常；
  - 单调高水位防缓存回退伪造 `confirm_hits`，全轮统一按 `critical` 优先 + 最久未发防饥饿分配预算，领用前按最新时钟复核到期/新鲜度/静默，释锁投递飞书（默认保守保留 `delivery_unknown` 绝不盲重发、仅明确 4xx/未发出标 `failed`、`record_mobile` 仅实发时生效），健康度心跳上报 `TaskSupervisor`。
- `backend/tests/test_options_monitor_engine_and_service.py`：31 个离线单测全绿（完整覆盖全部 6 项核心必测用例及审查专项回归）。

### 3. WP-M3C1：全鉴权监控路由与主应用最小接入
- `backend/app/core/config.py`：新增 `OPTIONS_RADAR_MONITOR_ENABLED=False`、`OPTIONS_RADAR_MONITOR_NOTIFY_ENABLED=False`。
- `backend/app/api/routes_options_monitor.py`：实现全部 14 个 `/api/options/radar/monitor/*` 端点（含单事务 `PATCH /settings`、`POST /test-notify` 429 + `Retry-After`、建仓合约实时链核验固化、`with_valuation` 估值异常隔离、SQLite 忙锁统一脱敏 503）。
- `backend/app/main.py`：挂载至受 `require_dashboard_password`（401 + 手机只读 403）保护的 `/api` 路由器；专用 512 KiB SQLite 连接初始化容错降级不阻断启动；仅在开启开关时注册非关键后台任务；独立 `finally` 保证关停必关闭连接。
- `backend/tests/test_options_monitor_routes.py`：全离线 ASGI 集成测试覆盖 401/403/400/404/409/422/429/503/200/201 权限矩阵、并发 PATCH 与降级兼容。

### 4. WP-M3C2：前端告警总开关与第 6 Tab「监控与持仓」
- `frontend/src/api/optionsMonitor.ts`：对齐后端全部 14 个 API 与无损 `DecimalStr` 字符串安全解析/校验，解耦 `client.ts` `ApiError` 防历史测试 mock 冲突，解析 429 `Retry-After`。
- `frontend/src/components/AlertSwitchboard.tsx` + `AlertSwitchboard.optionsMonitor.test.tsx`：新增「期权雷达告警」行（单字段 `PATCH /settings` 防覆写 + 失败回滚 + 局部故障隔离 + 直达 `?page=options-put&tab=monitor`）。
- `frontend/src/components/optionsRadar/MonitorTab.tsx` + `OptionsPutPage.{tsx,css,test.tsx}`：严格懒加载第 6 Tab「监控与持仓」（默认规则子视图不预拉持仓估值，切持仓才按需拉取）；全程 `InputNumber stringMode` 保无损字符串、无估值/陈旧估值平仓价默认留空、OKX 平仓切币种清旧金额、Binance 彻底省略 `entry_native_price`、快捷登记传结构化字段且不填假默认值、409 刷新同步、生命周期 `AbortSignal` 与主题变量回退。

---

## 二、4 轮独立只读 Codex（`gpt-6.2-astra high`）审查与全量验收结果

- **独立只读审查清零**：WP-M3A（24 项）、WP-M3B（24 项）、WP-M3C1（5 项）、WP-M3C2（24 项）合计 **77 项高/中/低发现 100% 闭环修复**。
- **后端静态检查**：全部 10 个 M3 后端文件 `ruff check` `All checks passed!`（`main.py` 本次新增行 0 告警）。
- **后端全量回归**：15 套件（全套 13 个期权测试 + `test_api.py` + `test_route_permissions.py`）**`432 passed in 115.05s`**。
- **前端全量回归与构建**：全量 52 个测试文件全部通过（`SettingsPage.test.tsx` 28 + `AlertSwitchboard.test.tsx` + `AlertSwitchboard.optionsMonitor.test.tsx` + `OptionsPutPage.test.tsx` 等全部绿灯）；`tsc -b && vite build` **`7.15s` 零报错**。
- **实盘只读纯影子冒烟 & 内存红线**：直连 Binance + OKX + Deribit 公开行情，空任务严格零外呼；全 6 类规则 + Binance/OKX 真实合约核验与盯市 9 项触发全数命中（`ok=True, fetch_errors=0, live_sent=0, shadow_recorded=9`，OKX 落 `basis=BTC` 原币真源）；`tracemalloc` 稳态 `11.96 MiB`、峰值 **`23.19 MiB`**。

---

## 三、待用户确认的下一步
1. **合入推送与滚动部署**：确认是否将 `feat/options-radar-m3` 快进合入 `main` 与 `codex/frontend-localization-polish`，经 GHCR 预构建镜像在 `taoli1-prod` 备份并滚动部署上线（注意清理本 worktree 前须先 `cmd /c rmdir frontend\node_modules` 卸载 junction）。
2. **线上开关策略**：默认双环境变量关闭（零后台外呼）；上线后若需启用，建议先在 `taoli1-prod` `.env` 设 `OPTIONS_RADAR_MONITOR_ENABLED=true`、`OPTIONS_RADAR_MONITOR_NOTIFY_ENABLED=false` 跑纯影子观察，确认无误后再按需开启 `OPTIONS_RADAR_MONITOR_NOTIFY_ENABLED=true` 实发飞书。
