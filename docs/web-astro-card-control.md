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
| `WEB_ASTRO_ALLOW_DELETE_CARD` | `false` | L3 安全删卡开关（仅启动读取、无运行时接口）；须同时满足 `effective=true`（`delete_effective = effective && allow_delete_card`）才放行删除提交 |
| `WEB_ASTRO_MAX_LEVERAGE` | `0` | Web 端最大杠杆上限；`0` 回退至 `MOBILE_MAX_LEVERAGE`（默认 10） |
| `WEB_ASTRO_LARGE_CAP_USDT` | `5000` | 大额仓位上限警戒线（触发 L3 高危确认） |
| `WEB_ASTRO_EST_MMR_PCT` | `1.0` | 逐仓理论强平估算假设维持保证金率（仅前端灰斜体提示，不触发自动动作） |

有效可写条件：`WEB_ASTRO_CARD_CONTROL_ENABLED=true` AND `NOT ASTRO_DRY_RUN_ONLY` AND SQLite 运行时开关（`web_astro_control_switch`）开启 AND 单 worker（`WEB_CONCURRENCY` / `UVICORN_WORKERS` 均 ≤ 1）。

- **一键降级只读**：网页顶栏「一键降级只读」免确认生效，立即递增 `write_generation` 并中断锁内尚未发出的在途写请求。
- **手机端单向联动**：手机端执行紧急停用时，单向同步关闭 Web 运行时开关。

## 2. 能力边界与核心不变量

- **原地无重载与 L3 安全删卡**：
  - 改参与开关写路径 100% 仅调用 `AstroSdkClient.update_pair`（完整回传锁内重读的 pair 字典并保留 `id` 及未触碰字段/存量 `Infinity`），禁用 `add_pair`；
  - 删卡写路径仅在 `WEB_ASTRO_ALLOW_DELETE_CARD=true` 且满足 `effective=true` 时开放，调用 `AstroSdkClient.delete_pair(card_id)` 发送最小载荷 `{"action":"delete","pair":{"id":"<card_id>"}}`，严格 Fail-Closed 仅允许删除 `status=false` 且双腿 `aExPosition`/`bExPosition` 显式存在且为有限 `0`、无活跃挂单/在途残留的卡片（若 `disableOpen=false` 则在弹窗给黄色提醒）；
  - 删卡在 preview 与 commit 锁内双重校验三账本（`astro_card_ops` / `astro_draft_store` 保护态与未过期 pending / `astro_card_attempts` 缺失 503 Fail-Closed）、三道 `write_generation` 门禁、配置指纹 CAS 与严格空仓+暂停物理检查，断链 2s 回查与反转三态对账（`confirmed` / `not_applied` / `diverged`）均内置瞬态空列表防护（`before_total_cards >= 2 and len(pairs) == 0` 返回 `409 RECONCILE_INCONCLUSIVE`）；
  - **去冷却与操作确认设置（`web_astro_control_preferences`）**：删卡（`kind="delete"`）与卡片三开关（`kind="control"`：启用 / 禁开 / 禁平）统一 **0s 冷却、免手输卡名与免勾选**；支持通过顶栏「操作设置」及 `PUT /api/astro/cards/preferences` 在服务端持久化独立配置 `confirm_delete` / `confirm_toggle`（默认均为 `true`，随 `WebAstroSwitchStatus` 跨网页与桌面端同步）：开启时保留无冷却差异预览弹窗（L0 刹车保留气泡确认），关闭时零弹窗直接执行（仍完整保留 `preview_token` CAS、锁内空仓/暂停重查、`WEB_ASTRO_ALLOW_ENABLE_LIVE` 环境闸门、10s 配额保护与审计对账）；「编辑参数」（`kind="params"`）保持原有 L1/L2/L3 冷却与高危确认机制不变。
  - **Astro `delete` 重载证据边界**：已只读核实官方 `astro-btc/Astro@main` 的 `SDK-API.md` 与 `sdk-demo.js`——仅 `add` 明确声明会重启 `astro-core`（需等 3s），`update` 与 `delete` 均无重启声明且 `sdk-demo.js` 在 `delete` 后 0ms 立即 `list` 校验；但 Astro 闭源服务端源码未反编译核验，运维变更前仍需保持谨慎、严禁在生产盲测真实删除。
- **仿原生多列网格、晴空鲜亮主题与新增序排序**：
  - 卡片网格默认最小卡宽 `265px`（常规 1440 屏 100% 即可排 4 列），顶栏提供独立「列数（自动/3/4/5/6）」+「缩放（100% 标准/90% 紧凑/80% 超密）」（切列默认联动：5→紧凑、6→超密、其余→标准，之后可独立覆写，持久化至 `taoli1:astro-cards-cols.v1` / `taoli1:astro-cards-density.v1`）；
  - 缩放仅通过 `.astro-cards-grid[data-cols][data-density]` CSS 变量作用于网格子树，严禁 `transform: scale` / `zoom` / `container-type`，侧边栏/顶栏零缩放且 AntD 浮层锚点零偏移；费率结算 `<15m` 支持双腿独立标橙、分隔符保持常规色；
  - 卡片网格采用「晴空鲜亮 / 提亮暗夜 / 柔和低调」三主题（纯 AntD token 同步推导），置顶卡以暖金阳顶条、浅暖底色、实心「📌 置顶」徽标及「已置顶 / 全部卡片」轻分组清晰分层（危险态红框与红顶条保持最高优先级，不被置顶或选中高亮覆盖），底部三开关按启用(绿)/禁开(琥珀)/禁平(红)语义分色；
  - 排序与展示：后端透传 Astro `list_pairs` 上游原生顺位 `upstream_order`（`0` = 最新新增）且不再按卡名字母排序；前端默认「最新新增优先」（置顶卡按置顶序在前，未置顶卡严格按新增倒序，所有排序模式均禁用字母兜底，单卡原地更新保留原顺位）；`FF` / `SF` / `FR` / `SR` 统一采用四色实心文字徽章并补齐 `SR` 筛选与现货买腿识别；两腿同名交易对（如 `XDP-XDP`、`AEON-AEON`）在展示层折叠为单个（`XDP`、`AEON`），异名（如 `OAI-OPENAI`）保留双列，底层写接口与 L3 校验保持原始 `card.name`；
  - 删卡入口仅限卡片网格右上角 `🗑️` 与详情抽屉底部「危险区」（主管控表格与 Triage 紧凑表不放）。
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
- 强平缓冲为理论估算、ADL 为市场级代理；Astro 闭源服务端 `delete` 行为依据官方 `SDK-API.md` / `sdk-demo.js` 核实，未反编译闭源服务端。
- `preview_token` 签名密钥随进程重启轮换，重启后需重新点击预览。
