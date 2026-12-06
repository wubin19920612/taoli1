# BTC 期权卖 Put 低价抄底与优选扫描 — 一期设计规格（2026-12-06）

## 1. 目标与边界

- **目标**：在 `taoli1` 中新增「期权卖 Put」只读行情分析与决策辅助模块，实时扫描币安欧式期权（USDT 结算，`eapi.binance.com`）全量未到期 Put 合约，按 **100% 现金担保、0 杠杆**口径计算真实收益/风险/情绪溢价指标，支持心理目标接货价反推、三档 Top 推荐、跨到期日热力矩阵、金字塔分批阶梯建议与按需盘口深度核验。
- **边界**：
  - 一期仅只读公开行情，不接账户私钥，不涉及自动下单；
  - 后端架构通过 `OptionsMarketProvider` 抽象天然支持 `BTC`/`ETH` 切换及后续扩展 OKX / Bybit / Deribit；
  - 一期不启常驻后台轮询，采用按需单飞分层 TTL 缓存（内存增量 < 1 MB），保护 1.9G 生产机资源；
  - 预留二期扩展点：`dual_invest_apr_pct`（双币赢对比字段）、后续 `TaskSupervisor` + `FeishuNotifier` 告警与持仓到期提醒挂载。

## 2. 后端文件布局

- `backend/app/models/options_put.py`：Pydantic v2 请求/响应与归一化期权链模型
- `backend/app/services/options/__init__.py`
- `backend/app/services/options/providers/__init__.py`
- `backend/app/services/options/providers/base.py`：`OptionsMarketProvider` 抽象基类、`OptionsProviderRegistry`、`OptionsUpstreamError`
- `backend/app/services/options/providers/binance.py`：`BinanceOptionsProvider`（对接 `https://eapi.binance.com`）
- `backend/app/services/options/cache.py`：`OptionsPutService`（按 `(exchange, underlying)` 分槽的 `asyncio.Lock` 单飞缓存 + 深度短缓存 + 冷却 + 降级）
- `backend/app/services/options/analytics.py`：纯函数金融指标、ATM IV/Skew、期限结构、0–100 综合评分、三档推荐、跨到期矩阵与金字塔分批算法（金额/步长/担保校验用 `Decimal`）
- `backend/app/api/routes_options_put.py`：`GET /api/options/put/scan`、`GET /api/options/put/depth`
- `backend/app/main.py`：挂载 `app.state.options_put_service`、`_close_state_resources` 清理与路由注册

## 3. 币安 `eapi.binance.com` 实测接口与缓存策略

1. `GET /eapi/v1/exchangeInfo`（TTL 300s）：
   - 仅保留 `status == "TRADING"`、`quoteAsset == "USDT"`、`expiryDate > now_ms` 且 `underlying == f"{underlying}USDT"` 的合约；
   - 解析 `symbol`、`side`（`PUT`/`CALL`）、`strikePrice`、`expiryDate`（ms UTC）、`unit`、`minQty`、`maxQty`、`filters[LOT_SIZE].stepSize`、`filters[PRICE_FILTER].tickSize`；
   - 同时保留 `CALL` 仅用于精确计算 ATM IV，最终筛选列表只输出 `PUT`。
2. `GET /eapi/v1/index?underlying={UNDERLYING}USDT`（TTL 12s，权重 1）：读取 `indexPrice`。
3. `GET /eapi/v1/mark`（TTL 12s，权重 5）：全量读取 `markPrice`、`markIV`、`bidIV`、`askIV`、`delta`、`theta`、`gamma`、`vega`；将 `iv <= 0.001` 或 `iv > 5.0` 视为无效噪点（归为 `None`）。
4. `GET /eapi/v1/ticker`（TTL 12s，权重 40）：全量读取 `bidPrice`、`askPrice`、`lastPrice`、`volume`、`amount`、`tradeCount`。
5. `GET /eapi/v1/openInterest?underlyingAsset={UNDERLYING}&expiration={YYMMDD}`（TTL 90s）：按当前有效到期日列表（`asyncio.Semaphore(4)` 限流并发）读取 `sumOpenInterest`、`sumOpenInterestUsd`；单个到期日超时/异常降级 `None` 并写入 `partial_warnings`，不阻断整体快照。
6. `GET /eapi/v1/depth?symbol={SYMBOL}&limit={LIMIT}`（TTL 5s，权重 1）：仅按需调用，校验 `symbol` 归属当前标的链；支持模拟 `sell_qty` 吃单深度覆盖率与加权成交价 VWAP。
7. 强制刷新 `?force=true` 设 3s 最小冷却；上游失败时若 60s 内存在旧快照则回退返回并标记 `stale=true`，否则抛出 502。

## 4. 核心指标公式（100% 现金担保、0 杠杆）

设标的价格 $S$（`indexPrice`）、行权价 $K$、合约乘数 $u$（BTC=1）、选定口径权利金 $P$（`bid` | `mid` | `mark`，默认 `bid`）、精确剩余天数 $T = (\text{expiry\_ms} - \text{now\_ms}) / 86{,}400{,}000$（$T \le 0$ 剔除；$T < 0.25$ 标记 `NEAR_EXPIRY` 不进推荐）：

- **手续费（每张，默认 `fee_rate = 0.00024`，`fee_cap_ratio = 0.10`）**：
  $$F = \min(\text{fee\_rate} \times S \times u,\; \text{fee\_cap\_ratio} \times P \times u)$$
  - `fee_cap_applied`: `fee_rate * S * u > fee_cap_ratio * P * u`
  - `fee_drag_pct`: `(F / (P * u)) * 100`
  - `net_premium_per_contract`: $P_{\text{net}} = P \times u - F$
- **0 杠杆担保本金与收益**：
  - 每张担保本金 $M = K \times u$
  - `gross_period_roi_pct` = `(P / K) * 100`；`net_period_roi_pct` = `(P_net / M) * 100`
  - `gross_apr_pct` = `gross_period_roi_pct * (365 / T)`；`net_apr_pct` = `net_period_roi_pct * (365 / T)`
  - `daily_yield_per_contract` = `P_net / T`
  - 按 `capital_usdt` 换算最大可卖张数（`Decimal` 向下按 `step_size` 取整）：
    $$q = \left\lfloor \frac{C}{M \cdot \text{step}} \right\rfloor \times \text{step}$$
    若 $q < \text{min\_qty}$ 则 $q = 0$。
  - `collateral_used_usdt` = $M \times q$，`idle_usdt` = $C - M \times q$
  - `total_net_premium_usdt` = $P_{\text{net}} \times q$，`capital_daily_yield_usdt` = $(P_{\text{net}} \times q) / T$
- **接货成本与安全垫**：
  - `gross_breakeven` = $K - P$；`net_breakeven` = $K - P_{\text{net}} / u$
  - `otm_pct` = `(S - K) / S * 100`；`safety_cushion_pct` = `(S - net_breakeven) / S * 100`
  - `meets_target_price`: 若未设 `target_buy_price` 为 `True`，否则 `net_breakeven <= target_buy_price`
- **点差与挂单参考**：
  - `spread_pct` = `((ask - bid) / ask) * 100`（`ask > 0 and bid > 0`，否则 `None`）
  - `bid_vs_mark_pct` = `((bid - mark) / mark) * 100`（`mark > 0 and bid > 0`，否则 `None`）
  - `suggested_limit_price`：将 `max(bid, min(mid, mark))` 按 `tick_size` 向下/就近规整（缺 `mid`/`mark` 时回退可用价）
- **到期日分类（08:00 UTC）**：
  - `quarterly`（3/6/9/12 月最后一个周五）、`monthly`（其他月份最后一个周五）、`weekly`（其余周五）、`daily`（非周五）；前三种 `is_major_expiry = True`。
- **同到期 ATM IV 与 Skew**：
  - 对每个到期日，按各行权价计算有效 `markIV`（同 K 有 Put/Call 取均值，否则单侧）；取紧邻 $S$ 两侧最近的有效行权价 $K_1 \le S \le K_2$ 做线性插值得到 `atm_iv`（若只在一侧有有效值则取最近有效行权价）。
  - `skew_abs` = `mark_iv - atm_iv`，`bid_skew_abs` = `bid_iv - atm_iv`，`skew_ratio` = `mark_iv / atm_iv`。
  - `put_25d_iv`：同到期日有效 `mark_iv` Put 中按 `abs(abs_delta - 0.25)` 最近的 2 个点插值或取最近值。
- **跨到期期限结构**：
  - 锚点 `anchor_30d_atm_iv`：选取有有效 `atm_iv` 且最接近 30 天（优先 `is_major_expiry`、DTE 在 `[20, 60]`，否则全体最接近 30 天）的到期日 `atm_iv`。
  - `term_spread_vs_30d` = `atm_iv - anchor_30d_atm_iv`。
  - `structure_signal`：`term_spread_vs_30d >= 0.03` 为 `"backwardation"`（近月倒挂红利），`<= -0.03` 为 `"contango"`，其余 `"flat"`。

## 5. 综合评分（0–100）与三档推荐

对每个有效候选 Put 计算 5 项子分（均限制在 `[0, 100]`）：
1. `yield`：60% 市场绝对锚（`net_apr_pct / 45.0 * 100` 饱和截断）+ 40% 候选池内 `net_apr_pct` 与每万 U 日薪分位均值；对 `dte_days < 3` 施加轻微平滑折减防止临到期年化虚高。
2. `safety`：安全垫映射（`safety_cushion_pct` 0%→20% 映射 20→100）与目标 `|Delta|` 中心贴合度加权（主表默认中枢 `0.24`，各档推荐用各档中枢）；设置 `target_buy_price` 且满足时额外鼓励贴近目标价（不过深偏离）。
3. `vol`：基准 50 + `skew_abs * 350`（正向恐慌溢价加分）+ `max(0, term_spread_vs_30d) * 250`（近月倒挂加分），截断 `[0, 100]`。
4. `liquidity`：点差扣分（0%→5% 映射 100→40）、`bid_vs_mark_pct` 奖惩、24h 成交量与 OI 对数活跃分、以及手续费磨损扣分（`fee_drag_pct` 越高扣越多）。
5. `expiry`：主力到期日（`monthly`/`quarterly` 100、`weekly` 92、`daily` 65）叠加 DTE 7–21 天甜点区贴合度。

- 主表综合分默认权重：`yield 30% / safety 25% / vol 20% / liquidity 15% / expiry 10%`。
- **三档 Top 推荐**（尊重 `otm_only`、天数、点差、最小权利金、有效买一、目标价与 `only_major_expiries` 约束；各自使用档位 `|Delta|` 区间与权重，无满足时在 `fallback_contract` 给出最接近合约并写明原因）：
  - `conservative`（稳健收租）：`|Delta| [0.12, 0.20]`，权重 `25/35/15/15/10`
  - `balanced`（均衡接货）：`|Delta| [0.20, 0.28]`，权重 `30/25/20/15/10`
  - `aggressive`（积极高息）：`|Delta| [0.28, 0.38]`，权重 `40/15/20/15/10`

## 6. 金字塔分批阶梯建议

- 支持 `same_expiry`（选综合最优主力到期日，在该到期日内按行权价从高到低分 2–5 层）与 `staggered_expiry`（按不同到期日从近到远、行权价从近到深错峰分批）。
- 第 1 层取贴近目标价（或符合筛选最高行权价）的优选合约，后续各层依次向下寻找不同行权价（步距约 3%~8% 或低一档行权价）。
- 每层预算 `budget_i = C * w_i`，张数 `q_i = floor(budget_i / (K_i * u * step)) * step`（`Decimal`）；若总资金不足以使每层达到 `min_qty`，自动缩减层数并记录 `notes`，严格保证 `sum(K_i * u * q_i) <= C`。

## 7. API 契约

- `GET /api/options/put/scan`
  - 参数：`exchange=binance`, `underlying=BTC`, `price_basis=bid`, `target_buy_price`, `capital_usdt=50000`, `min_dte_days=5`, `max_dte_days=30`, `only_major_expiries=false`, `max_spread_pct=5`, `min_premium_usdt=200`, `min_abs_delta=0.15`, `max_abs_delta=0.35`, `otm_only=true`, `fee_rate=0.00024`, `fee_cap_ratio=0.10`, `pyramid_enabled=true`, `pyramid_mode=same_expiry`, `pyramid_weights=20,30,50`, `force=false`
  - 返回：`OptionsPutScanResponse`（字段见 `backend/app/models/options_put.py`）
- `GET /api/options/put/depth`
  - 参数：`symbol`（必填）, `exchange=binance`, `underlying=BTC`, `limit=10`, `sell_qty`（可选）
  - 返回：`OptionsOrderBookResponse`

## 8. 前端页面布局

- 侧栏入口：`options-put`（「期权卖 Put」），插入 `funding` 之后；
- 顶部决策栏：币种切换（`BTC / ETH`）、定价口径（`买一 Bid / 中间价 Mid / 标记价 Mark`）、实时指数价与数据新鲜度、自动刷新开关（20s + `pageVisibility`）与手动刷新、核心输入「心理目标接货价」「抄底资金 USDT」+ 可折叠过滤条（天数、仅看周五/月底、点差上限、最小权利金、`|Delta|`、手续费参数），筛选偏好持久化到 `localStorage` (`taoli1:options-put-filters.v1`)；
- 期限结构横条：各到期日 ATM IV / 25D Put IV / 倒挂红利标签；
- 三档 Top 推荐卡（稳健收租 / 均衡接货 / 积极高息），附评分拆解 Tooltip 与可卖张数/实得日薪/建议限价单；
- 下方三 Tab：
  1. **优选列表**：全指标可排序表 + 信号徽章 + 行点击打开盘口深度与详情抽屉；
  2. **跨到期日矩阵**：`到期日 × 行权价` 热力矩阵，可切换单元格指标（`净年化 APR` / `净日薪` / `IV & Skew` / `净接货成本`），点击直达详情抽屉；
  3. **金字塔阶梯**：模式切换（同到期日 / 跨到期日）、比例预设（`20/30/50`、`30/35/35`、`15/25/30/30`）与组合指标汇总。
