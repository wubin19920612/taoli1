# taoli1 Web / Desktop Astro 卡片观看 · 修改 · 控制说明

本能力允许在 `taoli1` Web 及 `taoli1-desktop` 内直接查看、修改参数与控制实盘 Astro 卡片，覆盖：
1. **独立菜单页「Astro 卡片」**（低调模式显示「卡片配置」，深链 `?page=astro-cards&card_id=<id>`）；
2. **一屏研判（`TriagePage`）底部「Astro 现存卡片」原地查看 / 改参 / 开关联动**及冲突横幅导流（不增加后台全量轮询）。

## 1. 环境变量与安全开关（默认全只读）

| 环境变量 | 默认值 | 说明 |
| :--- | :--- | :--- |
| `WEB_ASTRO_CARD_CONTROL_ENABLED` | `false` | Web 写控制总开关；为 `false` 时全接口降级只读 |
| `ASTRO_DRY_RUN_ONLY` | `true` | 演练开关；为 `true` 时支持看卡与 `preview` 差异预览，禁止 `commit` |
| `WEB_ASTRO_ALLOW_ENABLE_LIVE` | `false` | 实盘开仓子开关；为 `false` 时禁止从网页把卡片切入可自动开仓态（含把 `openPosition` 从 `Infinity` 改为有限值） |
| `WEB_ASTRO_MAX_LEVERAGE` | `0` | Web 端最大杠杆上限；`0` 回退至 `MOBILE_MAX_LEVERAGE`（默认 10） |
| `WEB_ASTRO_LARGE_CAP_USDT` | `5000` | 大额仓位上限警戒线（触发 L3 高危确认） |
| `WEB_ASTRO_EST_MMR_PCT` | `1.0` | 逐仓理论强平估算假设维持保证金率（仅前端灰斜体提示，不触发自动动作） |

有效可写条件：`WEB_ASTRO_CARD_CONTROL_ENABLED=true` AND `NOT ASTRO_DRY_RUN_ONLY` AND SQLite 运行时开关（`web_astro_control_switch`）开启 AND 单 worker（`WEB_CONCURRENCY` / `UVICORN_WORKERS` 均 ≤ 1）。

- **一键降级只读**：网页顶栏「一键降级只读」免确认生效，立即递增 `write_generation` 并中断锁内尚未发出的在途写请求。
- **手机端单向联动**：手机端执行紧急停用时，单向同步关闭 Web 运行时开关。

## 2. 能力边界与核心不变量

- **原地无重载**：写路径 100% 仅调用 `AstroSdkClient.update_pair`（完整回传锁内重读的 pair 字典并保留 `id` 及未触碰字段/存量 `Infinity`），禁用 `add_pair`，Phase 1 不开放删卡。
- **新建暂停卡底线不变**：一屏研判新建卡片仍独占 `AstroDraftDrawer`（强制 `status=false, disableOpen=true`）。
- **Android 契约零破坏**：`/api/mobile/*` 与 `models/mobile.py` 原样保留；Web 端统一使用真实语义标签：`maxTradeUSDT`=「总仓位上限(U)」，`minNotional ~ maxNotional`=「单笔下单范围(U)」，占用率按单腿成本口径展示。
- **鉴权与防重**：`/api/astro/cards*`（含只读）强制 `session_only=True` 完整会话（拒绝静态 `X-API-Token` / dev bypass / `mobile_readonly`），写接口校验 `X-Taoli-Intent: astro-card-write` 与同源 `Origin`/`Sec-Fetch-Site`。
- **并发、幂等与断链**：复用 `astro_alert_service.pair_lock` 多键排序锁；无状态 HMAC `preview_token` 绑定配置指纹、持仓/失衡态、风险标签与服务端冷却时间戳；写前 `submitting` 落盘 `astro_card_ops`，超时/异常绝不自动重试，锁内 2s 只读回查未命中即标 `unknown` 并提供三态只读对账（`confirmed` / `not_applied` / `diverged`）；L0 刹车（单卡禁开 / 空仓停用）享预留令牌可穿透 `unknown` 闸门。
- **数据诚实边界**：零 `ccxt`、零新增私有交易所请求；溢价指数与费率倒计时直取 `snapshot_store`；强平缓冲标注「理论估」与全仓/`gc-*` 风险披露；ADL 标注「市场代理（非账户队列档位）」。
- **1.9G 内存防线**：零新增后台循环与 SQLite 连接（与 `AstroDraftStore` 共用 `drafts_db` 与 `_db_lock`），新增限频结构与相关缓存/锁均已登记于 `backend/app/runtime/cache_census.py`。

## 3. 分阶段灰度上线建议

1. **只读观察**：默认 `WEB_ASTRO_CARD_CONTROL_ENABLED=false` 上线，核对列表/详情/Triage 联动与 24h RSS 增量。
2. **演练与小额实测**：置 `WEB_ASTRO_CARD_CONTROL_ENABLED=true`、`WEB_ASTRO_ALLOW_ENABLE_LIVE=false`，先在网页开启运行时开关并对一张空仓暂停卡测试改参、L0 禁开与一键降级只读。
3. **按需放开实盘开关**：观测稳定后再由运维显式调整 `WEB_ASTRO_ALLOW_ENABLE_LIVE=true`。

## 4. 已知限制

- 依赖单 worker 部署（进程内 `pair_lock` 互斥）；多 worker 环境自动锁死只读。
- Phase 1 不开放删卡；强平缓冲为理论估算、ADL 为市场级代理。
- `preview_token` 签名密钥随进程重启轮换，重启后需重新点击预览。
