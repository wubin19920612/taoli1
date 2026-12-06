# taoli1 期权雷达二期 M1 设计规格（2026-12-06）

> **基线**：`taoli1` `origin/main`（`ec071a6`，一期币安卖 Put 工作台）；工作树：`D:\taoli\taoli1\.worktrees\options-radar-m1`（分支 `feat/options-radar-m1`）。  
> **范围红线**：聚焦 **Binance + OKX + Deribit（只读全球 IV 基准锚）**；**不含双币赢、不含 Bybit**；全只读公开行情，不接账户私钥，不执行自动下单；严格遵循 `taoli1-prod` **1.9G 内存零常驻轮询**红线，100% 向后兼容一期 `/api/options/put/*` 接口。

---

## 1. M1 四大核心能力与边界

1. **IV vs RV 市场状态 + Deribit 全球基准锚**
   - 拉取 Binance 现货日 K（100 根，剔除未收盘日 K，校验日期连续性与 OHLC 合法性）计算 Close-to-Close 年化 `RV7 / RV14 / RV30 / RV60` 与 `Parkinson RV30`；
   - 拉取 Deribit 365D DVOL 日 K、实时 1H DVOL、15D HV 及轻量全链 `book_summary`（解析即裁剪，不留原始 JSON），输出全球 30D IV 锚、52W/90D IVR & IVP、跨 Binance/OKX/Deribit 期限结构 ATM IV 对照（30D 基准优先采用总方差 $\sigma^2 T$ 夹值插值）以及 Binance/OKX 25Δ Put-Call 溢价；
   - **防误导高优先级门禁**：在五档市场状态（`rich_sell / favorable_sell / neutral / favorable_buy` + 警示标记）前，优先检查日内现货相对昨收剧烈涨跌（`|intraday_move_pct| >= 5%`）、近月显著倒挂（`term_slope_7d_vs_30d >= +6pp`）及数据源退化；命中门禁时强制将 `strategy_bias` 降为 `"neutral"`（暂停方向推荐）并附详细中文理由。
2. **卖 Call 备兑（Covered Call）扫描**
   - 支持 Binance（USDT 正向）与 OKX（`BTC-USD`/`ETH-USD` 币本位反向），输入持有币数量 `holding_qty`（0 杠杆算术覆盖向下取整）、可选目标止盈卖价 `target_sell_price`、可选持仓均价 `cost_basis_price`；
   - 输出静态收租净年化、被行权综合年化、有效止盈卖价（明确标明「开仓即折 USD 锁定权利金」口径，OKX 另列原生币计现金流）、防卖飞空间%、三档推荐（半开 Delta 区间）与热力矩阵；
   - UI 明确区分「现货算术覆盖」与「交易所账户保证金充足（公开行情无法验证）」，并提示 Binance 卖 Call 需备足 USDT 保证金防现金交割 vs OKX 币本位现货天然无爆仓备兑。
3. **买方优选扫描（3 模式）**
   - 默认定价口径为 **`ask`**（卖一保守成交口径），支持 `ask | mid | mark`；开仓费加在买方成本中（`budget_usdt` 含开仓费）。
   - **情景反推（`scenario`）**：看涨买 Call / 看跌买 Put，输入预算、情景目标价、可选 `horizon_days`；输出盈亏平衡价、所需涨跌幅、到期赔率/ROI/单张及整仓 PnL、提前到达理论 BS 估值（$r=0$，固定当前 IV，以用户目标现货价代入；`horizon > dte` 置空说明）、日 Theta 损耗 `max(-theta, 0) / P`、弹性杠杆、三档推荐（剔除临到期/缺 ask/缺 IV/单边盘口合约）。
   - **现货保护保险（`hedge`）**：输入持币数，筛选 Put，输出实际覆盖币数 `q * unit`、覆盖率与剩余裸露量、当期/年化保险费率、免赔额%、理论组合保底价与**整仓（含裸露部分）暴跌 20%/30% 对比**，三档防护推荐。
   - **借方垂直价差（`debit_spread`）**：同所、同族、同 `expiry_ms`、同结算规则、等覆盖币数自动配对 Bull Call / Bear Put Spread；买腿 `ask` + 卖腿 `bid` 逐腿独立算费，剔除无有效双边价或宽度 $W \le C_{\text{spread}}$ 组合，每到期限制有效候选腿并流式取评分 Top 30（控峰值内存），输出净成本（最大亏损）、最大净盈利、盈亏比、省成本%、情景目标价 ROI、净 Delta/Theta/Vega 及 OKX 原生币现金流。
4. **Binance vs OKX 买卖双视角比价**
   - 并发拉取 Binance 与 OKX（单所故障降级不 502），按 `(expiry_ms, strike, side)` 精确对齐；
   - 统一按 **每 1 整个标的币的当前快照开仓净价（USD≈USDT 1:1 近似，仅计开仓费）** 对齐对比：卖方比 `bid_usd - fee_per_unit`（选高者）、买方比 `ask_usd + fee_per_unit`（选低者），附 IV 差、Deribit 同到期 ATM IV 锚、双所快照时间差、OKX 原生币报价与结算币差异提示；双所时间差 `> 30s` 或缺有效盘口时保留可见行情并将 `best_*` 置空。

---

## 2. OKX 币本位规范与交易所默认费率

| 维度 | Binance (`eapi.binance.com`) | OKX (`www.okx.com/api/v5`) |
|---|---|---|
| 合约族 | `underlying={BTC|ETH}USDT`, `quoteAsset=USDT` | 严格限定 `instFamily={BTC|ETH}-USD`（过滤 `*_UM` 死盘） |
| 结算类型 | `linear`（USDT 正向现金结算） | `inverse`（BTC/ETH 币本位反向现金结算） |
| 合约乘数 `unit` | `1`（BTC / ETH） | `ctVal * ctMult`：`0.01 BTC` / `0.1 ETH` |
| 原生报价单位 | USDT / 1 标的币 | BTC 或 ETH / 1 标的币（`tickSz=0.0001`） |
| USD 统一折算 | 直接使用 | `native_price * index_price`（128 位 Decimal；同时保留 `native_*` 与 `fwdPx`） |
| Greeks 来源 | `eapi/v1/mark` | `public/opt-summary` 严格取 **`deltaBS / gammaBS / thetaBS / vegaBS`**（与 Binance 同 USD BS 口径） |
| 默认开仓费 | `0.024%` 标的价值，上限 `10%` 权利金 | 原生币算 `unit * min(0.0003, 0.125 * native_premium)`（保守 Taker 0.03%，上限 12.5%），再折 USD |
| 卖 Put 特殊红线 | 可按 $K \times u$ 严格 0 杠杆 USDT 担保 | **禁止标为足额 USDT 担保**；大跌时币本位赔付非线性扩大，UI 显式警示 |

---

## 3. 架构、缓存与接口清单

### 3.1 后端模块与文件规划
- **共用模型与底座（WP-A）**：
  - `backend/app/models/options_put.py`：在 `Instrument`、`Quote` 末尾新增带默认值字段（`settlement_type`, `settle_currency`, `quote_currency`, `native_tick_size`, `native_bid`, `native_ask`, `native_mark`, `forward_price`），100% 兼容一期位置参数构造、旧压缩缓存解码与旧 JSON 响应。
  - `backend/app/models/options_radar.py`：新增 M1 请求/响应模型（`MarketRegimeResponse`、`SellCallScanParams/Response`、`BuyScanParams/Response`、`CompareScanParams/Response`、`RadarDepthResponse`）。
  - `backend/app/services/options/common.py`：交易所默认费率、统一原生/USD 开仓费、张数向下取整、通用插值（含总方差 $\sigma^2 T$ 30D 插值）与纯 stdlib `math.erf` Black-Scholes 定价函数。
  - `backend/app/services/options/providers/okx.py`：`OKXOptionsProvider`（分层压缩缓存：instruments 300s / market+summary 12s / oi 90s / books 5s）。
  - `backend/app/services/options/cache.py`：默认注册 `[BinanceOptionsProvider(), OKXOptionsProvider()]`，扩展支持通用盘口扫描（缓存原始双边 `Book`，按 `order_side=sell|buy` 与任意 `CALL|PUT` 现场扫盘模拟 VWAP 与覆盖率），同时保留 `depth()` 旧行为（仅允许 `PUT`）。
- **波动率基准与市场状态（WP-B）**：
  - `backend/app/services/options/providers/volatility.py`：`VolatilityBenchmarkProvider`（按 `(source, dataset, underlying)` 独立单飞压缩缓存：Deribit DVOL 1D 1800s / DVOL 1H 60s / HV 300s / 裁剪版 book_summary 60s / Binance 现货日 K 300s，局部故障降级）。
  - `backend/app/services/options/regime.py`：纯函数 RV（Close-to-Close + Parkinson）、IVR/IVP、跨所期限结构对照、25Δ 偏斜与高优先级防误导市场状态判定。
- **策略计算引擎（WP-C）**：
  - `backend/app/services/options/sell_call.py`：卖 Call 备兑纯函数引擎（推荐、评分、矩阵）。
  - `backend/app/services/options/buy_analytics.py`：买方三模式纯函数引擎（情景反推、现货保险、借方垂直价差）。
  - `backend/app/services/options/compare.py`：Binance vs OKX 买卖双视角比价纯函数引擎。
- **路由与服务集成 + 前端（WP-D）**：
  - `backend/app/services/options/radar_service.py`：`OptionsRadarService`（组合 `OptionsPutService` 与 `VolatilityBenchmarkProvider`，共享单飞链快照，避免切 Tab 重复拉上游）。
  - `backend/app/api/routes_options_radar.py`：
    - `GET /api/options/radar/regime`
    - `GET /api/options/radar/sell-put`（薄适配复用 `OptionsPutService`，支持 `binance|okx` 并附 `settlement_warning`）
    - `GET /api/options/radar/sell-call`
    - `GET /api/options/radar/buy`
    - `GET /api/options/radar/compare`
    - `GET /api/options/radar/depth`（支持 `binance|okx`、`CALL|PUT`、`order_side=sell|buy`、`order_qty`）
  - `backend/app/main.py`：挂载 `options_radar_service`、清理钩子与 `routes_options_radar.router`（保留 `routes_options_put.router` 零改动）。
  - 前端：`frontend/src/api/optionsRadar.ts`、`frontend/src/components/optionsRadar/*`（`MarketRegimeBanner`、`SellCallTab`、`BuyOptionsTab`、`ExchangeCompareTab`、`RadarDepthDrawer`）、重构 `OptionsPutPage.tsx` 为「期权雷达」工作台（复用现有 `optionsPut/*` 组件承载卖 Put Tab），`AppShell.tsx` 保持 `key: "options-put"` 并将 label 升级为「期权雷达」，同步更新 `AppShell.test.tsx`。

---

## 4. 实施工作包拆解与放行门禁

| 工作包 | 独占文件范围 | 验收与放行门禁 |
|---|---|---|
| **WP-A** 底座与 OKX Provider | `models/options_put.py`, `models/options_radar.py`, `services/options/common.py`, `services/options/providers/okx.py`, `services/options/cache.py`, `tests/test_options_okx_and_common.py` | 一期 41 项测试全绿（验证旧响应字段零新增/旧构造/旧压缩解码/旧 depth 拦 CALL）；OKX 币本位价/张数/费用/BS Greeks 离线逐项核对 + 实盘只读冒烟 |
| **WP-B** 波动率基准与市场状态 | `services/options/providers/volatility.py`, `services/options/regime.py`, `tests/test_options_regime.py` | RV 连续窗口与缺日校验、Parkinson 公式、DVOL 归一化、IVR/IVP 并列值、缺源降级、暴跌日高优先级 `neutral` 防误导全覆盖 |
| **WP-C** 卖 Call / 买方 / 比价引擎 | `services/options/sell_call.py`, `services/options/buy_analytics.py`, `services/options/compare.py`, `tests/test_options_m1_strategies.py` | 备兑覆盖取整与成本止盈、含费买方预算与 BS 提前到达、整仓含裸露暴跌对比、借方价差双腿过滤与 Top 30 裁剪、跨所时间差与单所降级全覆盖 |
| **WP-D** 路由、前端期权雷达与集成验收 | `services/options/radar_service.py`, `api/routes_options_radar.py`, `main.py`, `frontend/src/api/optionsRadar.ts`, `frontend/src/components/optionsRadar/*`, `frontend/src/pages/OptionsPutPage.*`, `frontend/src/components/AppShell.tsx`, 对应前后端测试 | 后端全套单测 + `ruff` 0 错；前端全量 `vitest` + `tsc -b && vite build` 0 错；切 Tab 单飞外呼次数验证、单所降级验证、本机预览核验、峰值内存估算 |
