# 一屏研判「高盈亏比平衡点与终值资费博弈」自动评估机制说明

> 适用范围：`taoli1` Web `/triage` 一屏研判台 + `astro-mobile`（`0.22.5+`）原生一屏研判  
> 核心实现：`backend/app/services/triage_equilibrium.py`、`triage_dossier.py`、`semi_param_recommender.py`、`orderbook_validator.py`

---

## 一、为什么要做这套引擎？（实战痛点拆解）

跨所合约/期现套利里，最容易让交易员踩坑的不是“算不对当前价差”，而是**把表面价差和周期初实时费率当成真实收益**。

以典型极端盘面 **BARD**（整点后 6 分 46 秒）为例：
- 买腿 `gc-okx`：4h 结算、上限 `±1%`、溢价 `-14.38%`、实时显示费率 `-0.622%`
- 卖腿 `gc-binance`：1h 结算、上限 `±2%`、溢价 `-12.74%`、实时显示费率 `-0.233%`
- 表面净费率显示为 `+0.389%`（绿字），当前开仓价差 `1.82%`。

**隐藏陷阱有四层**：
1. **周期初绿字骗局**：Binance 是 1h 周期，刚过整点 6 分钟 TWAP 才滚了 10%，显示 `-0.233%`，但溢价高达 `-12.74%`，到整点几乎必然打满 `-2.0%`；空头在整点要连续每小时挨 `-2%`，4 小时内合计要付多笔重费，而多头 OKX 4 小时只收 1 次 `-1%`，**拿着过整点反而大亏**；
2. **清仓位与成本脱离**：极端盘面未必回到 `0%`，盘口宽 + 4 笔手续费 + 500U 深度滑点往往吃掉 `0.5%~1.5%`；
3. **创极值时的盈亏比幻觉**：如果简单拿 `P95 - 当前价差` 当风险分母，一旦当前价差创出历史新高，分母会塌缩到接近 `0`，算出虚假的 `10x` 盈亏比诱导追高；
4. **方向与所选错配**：同币种可能“反手做多 1h 负费所、做空 4h 低上限所”才是高盈亏比主线，或者同币另一个对手所（如 `bybit` / `bitget` / `binance` 之间）性价比高出一截。

这套机制的目标，就是**把上面四层直觉完全数学化、自动化、实时化**，每次研判直接算出：**保本线（BE）、目标盈亏比平衡开仓点（`S*`）、同源清仓位、三档安全预设、反手博弈结论、以及同币 Top-6 横向 PK**。

---

## 二、总体评估流水线

```mermaid
flowchart LR
    A["实时行情快照 + 六所 Cap/Premium<br/>+ 20档双簿(含反向500U)<br/>+ SQL单路线历史/轻K线"] --> B["模块1: 六所终值资费<br/>与 [0, 8h] 结算时间轴"]
    A --> C["模块2: 无截断历史分布<br/>双向制度切换 + AR(1) 半衰期"]
    B --> D["模块3: 同源清仓位 S_exit*<br/>与保本开仓线 BE"]
    C --> D
    D --> E["模块4: 非塌缩动态风险 Risk(S)<br/>与 60步单调二分求 S*"]
    E --> F["三档安全预设 + 动作评级<br/>ENTER_NOW / WAIT / UNATTRACTIVE"]
    A --> G["模块5: 原坐标反手博弈<br/>+ 同币 Top-6 横向 PK"]
    F --> H["Web / Android 一键预填<br/>暂停卡硬锁 + 推荐器 BE 托底"]
    G --> H
```

---

## 三、五大核心算法模块详解

### 模块 1：逐所终值资费预测与 `[0, 8h]` 离散结算时间轴

#### 1.1 零新增 HTTP 端点的六所参数解析
复用现有行情采集链路，在 `MarketSnapshot` 上补充 5 个可选字段（`funding_cap_pct`、`funding_floor_pct`、`premium_index_pct`、`funding_formula_type`、`funding_method`），零新增网络请求、零改动 `Opportunity` 热路径：

| 交易所 | 关键解析来源 | 专属规则与暗坑处理 |
|---|---|---|
| **Binance** | `/fapi/v1/fundingInfo` + 标记/指数价 | 线性加权周期进度按 $\alpha^2$；接入 `trading_schedule` 处理 TradFi 休市半溢价（`NO_TRADING`）；未命中 `fundingInfo` 走非对称保守兜底 |
| **Bybit** | `tickers?category=linear` 的 `fundingCap` | 零新增端点，缺省走非对称保守兜底并标 `assumed` |
| **OKX** | `funding-rate?instId=ANY` | 区分 `withRate`（利率固定 `0.01%` 整体除 `8/I`）与 `noRate`；`method=next_period` 时当期费率已锁死直接取 `funding_rate_pct`；`nextFundingTime` 缺失时用历史已知周期兜底防误退 8h |
| **Bitget** | `current-fund-rate` 的 `max/minFundingRate` | 零新增请求 |
| **Gate** | `futures/usdt/contracts` 的 `funding_rate_limit` | 强制取 `funding_rate_pct`（禁用已废弃的 `indicative`）；缺失时用 `funding_cap_ratio * maintenance_rate` 兜底 |
| **Hyperliquid** | `metaAndAssetCtxs` 原生 `premium` | 原生溢价按 `/8` 折算为 1h 费率，协议上限 `±4.0%/1h`；子 DEX 缺 `next_time` 自动按整点对齐补齐 |

#### 1.2 光滑双包络与非对称保守原则
设当前资费周期已过去比例为 $\alpha \in [0, 1]$（Binance/OKX 递增加权按 $\alpha^2$），交易所实时报出的费率为 $r$，按当前溢价指数与公式家族折算出的稳态终值费率为 $f^{\text{steady}}$：

- 混合包络：$f_{\text{blend}} = \text{clamp}(\alpha_{\text{eff}} \cdot r + (1 - \alpha_{\text{eff}}) \cdot f^{\text{steady}},\, \text{floor},\, \text{cap})$
- 进度累计包络：$f_{\text{progress}} = \text{clamp}(r + (1 - \alpha_{\text{eff}}) \cdot f^{\text{steady}},\, \text{floor},\, \text{cap})$（仅对进度型交易所且同号大溢价时纳入）
- **非对称保守选取**：
  - 若某腿处于**付息（逆风流血）方向**：在包络中取绝对值更大（更痛）的一侧，防低估整点失血；
  - 若某腿处于**收息（顺风吃费）方向**：取绝对值更小的一侧，防反转高估收益。
- **后续整点按物理小时非对称衰减**：未来第 $\Delta h$ 小时的结算，付息腿保持 `1.0x` 不打折，收息腿随时间向 `0.25x` 衰减，避免用遥远的高息幻想掩盖眼前的失血。
- **等币量名义本金加权**：做多 `buy_leg`、做空 `sell_leg` 持有相同标的数量时，两腿名义价值按已归一价格加权（`w_buy = 2*P_buy/(P_buy+P_sell)`，`w_sell = 2*P_sell/(P_buy+P_sell)`），天然兼容 `1000PEPE` 等跨倍率合约（`MarketSnapshot` 已在别名层完成倍率归一，绝不二次缩放）。
- **周期初误导预警（`twap_ramping_warning`）**：当表面费率与终值预测差异显著且对当前持仓不利时，顶栏直接亮红提示。

---

### 模块 2：无截断历史分布、制度切换与同源清仓位

1. **防挤占、防左截断历史地基**：
   - `OpportunityHistoryRepository` 下推 SQL 精确路线过滤（同时取 `open_spread_pct` 和 `close_spread_pct`），避免同币种 10 条路线互相挤掉历史样本；
   - 检测样本是否因本地告警门槛在 `0.5%` 以下发生左截断，或覆盖跨度 `< 6h` / 有效时间桶 `< 24`；命中时自动拉取轻量 K 线补无偏历史分布；
   - 若补完后仍覆盖不足（`< 6h` 或 `< 24` 桶）或仍受截断，系统自动**降级只读**：硬禁 `ENTER_NOW` 与一键预设，防止拿残缺历史算假分位。
2. **未抽稀时间分桶与双向制度切换**：
   - 在前端绘图抽稀前，按固定时间桶（5m/15m 均值）去重，再用真实时间戳提取近 4h 局部窗口：
     - **基差抬升（`REGIME_SHIFT_ELEVATED_BASIS`）**：近 4h 中枢显著高于全天基线 → 回归锚上移，且禁止直接给 `ENTER_NOW`；
     - **脉冲退潮（`REGIME_SHIFT_NORMALIZING`）**：全天被尖刺拉高、近 4h 已回落 → 回归锚切向近 4h 中位数，避免清仓线挂在现价上方成交不了。
3. **预期持仓时长 `T_exp`**：
   - 仅对桶号严格连续且连续对 `≥ 12` 的序列做 AR(1) 自回归半衰期估计，并限制在 `[30m, 240m]`；样本不足安全回退默认持有窗。
4. **同源预期清仓位与保本开仓线 `BE`**：
   - 预期清仓位：$S_{\text{exit}}^* = A + W_{\text{exit}}$（回归锚 $A$ + 历史平仓盘口宽 $W_{\text{exit}}$），并硬同步给 `semi_param_recommender` 的 `close_pct`；
   - 往返交易成本：$C_{\text{trade}} = 2(\text{buy\_fee} + \text{sell\_fee}) + C_{\text{slip\_open}} + \max(C_{\text{slip\_open}}, C_{\text{slip\_close}})$，500U 开仓滑点采用与 BBO 统一的中点分母公式，杜绝重复扣减；
   - 资费项折算：净资费为负（逆风流血）按 `1.0x` 全额计入成本，净资费为正（顺风吃息）只按 `0.70x` 折算抵扣；
   - 保本开仓线：$S_{\text{BE}} = S_{\text{exit}}^* + C_{\text{trade}} + F_{\text{exp}}$。

> **未知入场时刻保守计次**：对于尚需挂单等待的 `WAIT_FOR_EQUILIBRIUM` 场景（不知道究竟会在几点几分触发成交），不能按“此时此刻的整点偏移”算资费，而是按持仓窗对**逆风腿向上取整（`ceil`）、顺风腿向下取整（`floor`）**，保证挂单点位在最差入场时点也站得住脚。

---

### 模块 3：防塌缩动态风险 `Risk(S)` 与单调二分求解 `S*`

#### 3.1 收益与风险定义
- **预期收益**：$\text{Reward}(S) = S - S_{\text{BE}}$（当 $S \le S_{\text{BE}}$ 时显示「负期望」，`R:R = null`）。
- **风险预算**由三项相加：
  $$\text{Risk}(S) = R_{\text{price}}(S) + R_{\text{overrun}} + R_{\text{tail}}$$
  1. **动态防塌缩走阔风险**：
     $$R_{\text{price}}(S) = \max\!\left(P_{95} - S,\; \max\!\big(0.50\%,\; 0.5 C_{\text{fee}},\; 1.5\sigma_{\text{robust}},\; 0.20|S|\big)\right)$$
     引入 `0.20|S|` 比例地板后，无论 `S` 涨多高、哪怕创出历史新高，渐近最大 `R:R` 永远封顶 `5.0x`（绝不塌缩失真），且对全部允许的目标 `target_rr ∈ {1.5, 2.0, 2.5, 3.0}` 和保守档上限 `3.5` 都存在**全局唯一有界解**。
  2. **超时多扛资费风险 $R_{\text{overrun}}$**：在预期持仓 `T_exp` 之外若回归变慢，额外多扛 1~2 次逆风结算的资费损耗。
  3. **尾部冲击缓冲 $R_{\text{tail}}$**：基于近 4h 最大单桶跳变 $\times \sqrt{N_{\text{buckets}}}$ 与极端溢价/浅盘状态构造的有界尾部缓冲。

#### 3.2 60 步单调二分求解 `S*` 与动作评级
由于 $\text{Reward}(S) / \text{Risk}(S)$ 对 $S > S_{\text{BE}}$ 单调递增，引擎用 60 步二分法在微秒级精确求出满足 $\text{Reward}(S^*) / \text{Risk}(S^*) = R_{\text{target}}$ 的平衡开仓点 `S*`，并按以下护栏给出评级：
- **硬熔断 → `UNATTRACTIVE`**：命中硬红灯、退市公告、或保本线 / `S*` 超出 `30%` 合理上限（直接 `block_card_creation = True`）；
- **`ENTER_NOW`**：当前实时价差 `≥ S*`、实时 `R:R ≥ target_rr`，且必须同时满足历史可靠、未创观测期新极值、未命中基差中枢抬升；
- **`WAIT_FOR_EQUILIBRIUM`**：`S*` 落在历史可触达区间内（`max(P95, hist_max, live) + max(0.50%, IQR)`），建议挂单等待脉冲；
- **`UNATTRACTIVE`**：`S*` 远超历史可达范围或无正期望。

---

### 模块 4：三档策略预设与建卡安全护栏

| 预设档位 | 适用意图 | 核心安全门禁 |
|---|---|---|
| **结算前快枪** (`PRE_SETTLEMENT_SCALP`) | 不跨整点，只吃整点前价差回归 | 命中以下任一条件直接降级只读禁一键：① 距结算 `< 20m`；② 任一腿预测费率达上限 `80%+`（防结算前挤兑）；③ 万一漏平挨下次逆风一刀 `> 预期收益 × 30%`。放行时强制勾选「知悉必须在 `HH:MM CST` 前手动平仓」 |
| **平衡推荐** (`BALANCED`) | 按用户所选 `target_rr`（默认 `2.0x`）做主力挂单 | `UNATTRACTIVE`、历史不可靠、硬红灯或 `>30%` 时禁一键 |
| **保守挂单** (`CONSERVATIVE`) | 挂更高位等脉冲尖刺（`min(3.5, max(3.0, target_rr+0.5))`） | 强制按未知入场保守资费核算；同上门禁 |

**额外硬底线**：
- **Astro 合法性约束**：每档硬保 `open_spread_pct > close_spread_pct`；若出现负开仓价差，强制锁定 `disable_close = True` + `REVERSE_FUNDING_CAPTURE` + `requires_manual_close_ack = True`，且在**非 `FUNDING_CARRY` 路线直接禁止一键带入**（避免价差回归意图静默变成永不自动清仓的卡片）；
- **推荐器无条件 `BE` 托底**：`recommend_astro_params` 只要拿到有效 `breakeven_open_pct`，无论动作是不是 `UNATTRACTIVE`，都无条件将 `SPREAD_REVERSION` 的开仓底线抬高至 `≥ BE + 最小净边际`；
- **执行与防重放锁不可动摇**：所有建卡依然强制暂停态（`status=false, disableOpen=true`）；Web 端存在预载 `unknown/confirmed` 草案或旧时间戳时严禁预设覆写；Android 端保持 `routeIdentityKey` 不可变、P-256 指纹与 `unknownDraftForRoute` Fail-Closed 锁、以及一次性消费预设（关窗/重开/切 `target_rr` 自动清空旧预设）。

---

### 模块 5：原坐标反手博弈与同币多所 Top-6 横向 PK

1. **反手独立闭式评估（零额外网络请求）**：
   - `OrderBookDepthValidator` 在同一次拉取双腿 20 档盘口时，顺手免费计算**反向 500U 档真实成交均价**（`sell_book.asks` / `buy_book.bids`）；缺真实反向盘口时标记 `degraded` 且禁止推 `REVERSE_BETTER`；
   - `SF`（现货-合约）反手需现货底仓或借币，直接标 `unsupported_sf` 拦住不推荐；
   - 双合约 `FF/FR` 在**原坐标系**统一核算反手持有窗的净资费收益、进出点差/滑点与逆向走阔风险，若反手 `R:R` 显著胜出当前方向，给 `REVERSE_BETTER` 结论与「一键切换反手研判」按钮；
   - 切换时构造**纯路由查询**（显式清空 `signal_id` / `draft_id`），杜绝被旧信号劫持，并自动带入 `strategy_type=FUNDING_CARRY`。
2. **同币 Top-6 多所横向 PK**：
   - 扫描同币种全部候选腿，严格过统一准入（有效双边盘口、可交易、未冻结、同资产校验、`validate_pair(..., now=now)`、排除所、整币/路线/所+币/整所永久黑名单与静音）；
   - 内存滚动基线联合读取正向 `rk_fwd` 与反向 `rk_rev`，消除 `> 0` 截断偏差，输出包含当前路线在内的 Top-6 并排对比表（现价、下 1h 资费、对齐周期资费、保本线、推荐位、实时 R:R），支持一键切换。

---

## 四、实时刷新与性能保护机制

1. **后端不可变拆层缓存（适配 1.9G 轻机）**：
   - `TriageDossierService` 缓存轻量不可变底层证据 `_DossierBaseEvidence`（**3 秒 TTL / 1 秒强刷冷却**），并发请求同一路线时合并为同一个 in-flight `Future` 防惊群；
   - 切换目标盈亏比（`1.5x / 2.0x / 2.5x / 3.0x`）时直接复用 3 秒内证据经无副作用纯函数 `_project_dossier` 毫秒级重算，零重复拉盘口、零 `target_rr` 串味。
2. **双端「自动刷新 10s」开关（默认关闭）**：
   - **Web `/triage`**：顶栏提供 `自动刷新 10s` 开关（基于页面可见性自适应：前台 10s、失焦 30s、后台零唤醒），采用静默刷新不闪烁进度条、瞬断保留上一帧；打开建卡抽屉或黑名单抽屉时自动显示 `（暂停）` 并停刷；
   - **Android `TriageScreen`**：详情顶栏提供 `自动10s` 开关（绑定 `repeatOnLifecycle(Lifecycle.State.STARTED)`，退后台即停），同样采用静默无闪烁刷新，并在打开建卡/屏蔽/黑名单弹窗或切回队列时自动暂停。
3. **边界说明**：一键带入仅影响创建暂停卡时的表单初始值，已建好的 Astro 卡片为静态暂停卡，系统不会在后台自动改价或自动开仓。

---

## 五、关键默认阈值速查（便于后续实盘调优）

| 参数 | 默认值 | 位置 / 作用 |
|---|---|---|
| `DEFAULT_TARGET_RR` | `2.0`（可选 `1.5 / 2.0 / 2.5 / 3.0`，保守上限 `3.5`） | `triage_equilibrium.py` 目标盈亏比 |
| `DYNAMIC_PRICE_RISK_RATIO` | `0.20`（渐近最大 R:R `5.0x`） | 防止创历史新高时 `Risk(S)` 塌缩 |
| `MIN_HISTORY_BUCKETS_RELIABLE` / 跨度 | `24` 桶 / `6h` | 低于门槛降级只读、禁 `ENTER_NOW` 与一键预设 |
| 顺风资费折算系数 | `0.70`（逆风 `1.00`） | 顺风吃息保守打折，逆风全额计提 |
| 快枪档硬降级红线 | 距结算 `< 20m` / 近上限 `>= 80%` / 下刀 `> 30%` 预期收益 | 防止临近整点挤兑与漏平重伤 |
| `MAX_SANITY_SPREAD_PCT` | `30.0%` | 保本线或推荐开仓位超限直接阻断建卡 |
| 后端缓存 / 前端自动刷新 | `3s TTL`（强刷 `1s`）/ `10s`（默认关） | 兼顾实时性与交易所 20 档限频保护 |
