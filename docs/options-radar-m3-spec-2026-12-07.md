# 期权雷达二期 M3（飞书监控告警 + 买卖持仓提醒）正式设计规格（2026-12-07，已吸收 L2 挑刺）

- **前置基线**：M1（`70e5d3c`）+ M2（`e825b0e`）
- **范围红线**：
  - 聚焦 **Binance（USDT 正向 `linear`）+ OKX（主力币本位 `BTC-USD`/`ETH-USD` `inverse`，过滤 `*_UM` 死盘）+ Deribit（只读全球 IV 基准锚）**；
  - **严禁包含双币赢、严禁包含 Bybit、严禁接账户私钥、严禁调用私有接口、严禁自动下单、严禁前端传入 Webhook URL**；
  - 严格保护 `taoli1-prod`（1.9G 宿主机、`backend mem_limit: 1024m` 单 worker 容器）：双环境变量默认关闭（`OPTIONS_RADAR_MONITOR_ENABLED=False`、`OPTIONS_RADAR_MONITOR_NOTIFY_ENABLED=False`）；总开关关闭或活跃规则=0 且活跃持仓=0 时 **0 上游 HTTP 外呼、0 快照分配**；不加入 `/api/health/ready` 关键集合，仅通过 `beat("options-radar-monitor", ok)` 上报 `/api/health/detail`；
  - 100% 向后兼容一期 `/api/options/put/*`、M1 `/api/options/radar/*`、M2 `/api/options/radar/arb/*` 及老用户菜单 `key="options-put"`。

---

## 一、吸收 Codex L2 挑刺后的 9 项核心架构定稿

1. **OKX 反向持仓盈亏基准统一（原币为真源）**：
   - Binance `linear` 持仓按 USDT 权利金与 USDT 手续费计算盈亏率；
   - OKX `inverse` 持仓**一律以原币（BTC/ETH）权利金与原币开仓费**计算盈亏率作为止盈/止损触发唯一真源，USD 金额显式标注「按当前指数折算」；若 `entry_native_price` 缺失，前端与后端显式标注「原币成本未知」并禁用依赖原币成本的价格止盈/止损提醒；卖方百分比统一标明「占入场权利金」。
2. **建仓走统一合约元数据解析校验**：
   - 新建持仓优先按 `(exchange, symbol)` 从实时公开期权链自动解析并固化 `underlying` / `side` / `strike` / `expiry_ms` / `unit` / `settlement_type`（`contract_verified=True`）；
   - 允许历史/非活跃合约手工录入（`contract_verified=False`），但强制校验字段合法性并仅启用到期提醒，禁止未核验合约触发价格止盈止损，杜绝乘数填错放大假警报。
3. **观察指纹防同缓存重复累计 `confirm_hits`**：
   - 状态表记录 `last_obs_key`（单链 `as_of_ms` 或双链 `bn_as_of_ms:okx_as_of_ms` 或含永续 `perp_bbo_as_of_ms`）；
   - 复用未刷新的同一份缓存时，`obs_key == last_obs_key` **不递增 `hit_streak`**，同时缺数/失鲜重置 `hit_streak=0`。
4. **最优一档价估算透明标注**：
   - 持仓盯市明确标注「按平仓方向一档最优价（卖方 `ask` / 买方 `bid`）估值，整仓深度未知」；存在一档数量且小于持仓张数时附流动性提示；缺盘口、倒挂或快照 `stale` / 超 30s 时严格跳过价格类提醒，绝不用 `mark/last` 或 `0` 替代。
5. **到期提醒阶段与拉链彻底解耦 + 永久里程碑去重**：
   - 每轮先执行 **阶段 1（纯本地时钟，零网络）**：扫描全部 `open` 持仓，按最新时间推进到期提醒与 `open -> expired` 终态；
   - 恢复防轰炸规则：已过 `expiry_ms` 仅发一次 `expired` 并同事务转 `expired`（不补发 `24h`/`4h`）；未过期且剩余 `<=4h` 仅发 `4h` 档（不补发 `24h`）；`alerts_enabled=False` 仍推进 `open -> expired` 终态但不发飞书；
   - 已触发档位持久化于持仓表生命周期字段 `dte_notified_hours_json`（与持仓共存），绝不因 30 天事件表清理而复发；
   - **阶段 2（有界超时网络拉取）**：按活跃规则与需盯市持仓提取依赖并集（纯到期持仓零拉链），对上游拉取与飞书投递分别加 `asyncio.wait_for` 硬超时。
6. **修订号 `revision` 乐观锁防并发陈旧误发 + 同事务硬上限**：
   - `options_alert_rules` 与 `options_positions` 均设整数 `revision`（初始 `1`，每次更新/平仓自增）；
   - 后台事件落库短事务内复核 `revision`、总开关、`status='open'` 与 `alerts_enabled=1`，任一变化立即丢弃陈旧事件；
   - 规则上限 40 条、活跃持仓上限 100 条均在 `BEGIN IMMEDIATE` 同事务内原子计数插入；
   - 手动平仓明确为「整笔平仓」，记录 `close_price`、`close_price_currency`（`USDT`/`BTC`/`ETH`）、`close_fee`、`close_fee_known`、`closed_at_ms`，同参数重试幂等返回已有结果，冲突返回 `409`。
7. **清晰分离 `shadow` 与实发冷却 + 手机通知对齐**：
   - 状态表分离 `shadow_cooldown_until_ms` 与 `live_cooldown_until_ms`：静默时段或纯影子模式下写 `shadow` 仅推进 `shadow` 节流、**绝不推进实发冷却**，确保静默结束或实发开启后仍有效的风险能按时首次实发；
   - `record_mobile` 仅在真实飞书投递（非 `shadow`）时生效，统一传 `kind="options_radar"` 与同一 `event_key` 语义，彻底防止静默事件绕开到手机推送；
   - 飞书投递沿用「先落库 `delivery_unknown` 再释锁调 `send_text`，成功改 `sent`，明确业务/4xx 错改 `failed`，超时/模糊网络错留 `delivery_unknown` 绝不盲重发」，状态接口暴露 `delivery_unknown_count` 与最近明确成功时间。
8. **实值三态精确边界 + 静默与每轮全局限流**：
   - 实值边界修正为三态：Put `S < K` / Call `S > K` 为 `critical`（「已穿破实值」），`S == K` 为 `warn`（「触及行权价」），`0 < dist_pct <= buffer` 为 `warn`（「临近行权价」）；`warn -> critical` 支持穿透冷却立即升级；
   - 静默时段明确为 UTC+8 左闭右开 `[start, end)`（支持跨午夜，起止相等视为全天静默无效/禁用校验）；
   - 每轮设置全局飞书发送上限（默认 5 条，`critical` 优先），避免故障恢复或极端行情瞬时刷屏，同时状态仅在真实变更时写库、历史事件分批清理（每批 ≤500 行）减少 SQLite 写锁竞争；
   - `POST /monitor/test-notify` 的 60s 全局冷却持久化至 SQLite 原子占窗（跨重启生效，超限返回 `429`），受 `FEISHU_LIVE_SEND_ENABLED` 与 Webhook 存在性硬门禁。
9. **分包与核心必测 6 用例（写入每包验收门禁）**：
   - **WP-M3A**：SQLite Schema + `models/options_monitor.py` + `db/options_monitor_repo.py`（专用 512 KiB 缓存连接、原子配额、`revision` 乐观守卫、分批清理与 `test-notify` 原子占窗）+ 单测；
   - **WP-M3B**：`services/options/monitor_engine.py`（纯函数规则+持仓评估，复用公开计算入口）+ `services/options/monitor_service.py`（两阶段后台循环、依赖并集最小外呼、幂等发送、`TaskSupervisor` `beat()`）+ 单测；
   - **WP-M3C1**：`api/routes_options_monitor.py`（`/api/options/radar/monitor/*` 全路由 + 401/403/429 鉴权防刷）+ `core/config.py` / `main.py` 最小接入 + ASGI 全集成测试；
   - **WP-M3C2**：前端 `AlertSwitchboard.tsx` + `OptionsPutPage.tsx` 第 6 Tab「监控与持仓」+ `MonitorTab.tsx`（含前 5 Tab 一键带入登记持仓）+ 测试与构建。
   - **6 项必测核心用例**：① OKX 反向原币盈利 vs 历史美元现金流亏损符号相反时不误触发止损；② 同一份缓存连续两轮命中仅计 1 次 `confirm_hits`；③ 上游行情挂起超时时仍准时生成 4h 到期提醒；④ 拉链期间用户手动平仓/改阈值后不生成旧止损事件；⑤ 静默结束/实发开启后仍有效风险正常首次实发；⑥ 飞书成功返回前写回失败/超时保持 `delivery_unknown` 且绝不盲重发。
