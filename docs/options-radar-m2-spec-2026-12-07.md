# taoli1 期权雷达二期 M2 设计规格（2026-12-07）

> **基线**：`taoli1` `origin/main`（`70e5d3c`，期权雷达二期 M1 已合入上线）。  
> **范围红线**：聚焦 **Binance + OKX + Deribit 只读基准锚**（**不含双币赢、不含 Bybit**）；全只读「可成交报价下的机会扫描」，不接账户私钥、不自动下单、不承诺“无风险锁定收益”；严守 `taoli1-prod` **1.9G 内存单 worker 零常驻轮询**红线，100% 兼容一期 `/api/options/put/*` 与 M1 `/api/options/radar/*`。

---

## 1. M2 三大套利机会扫描能力

### 1.1 跨所同合约套利扫描（`GET /api/options/radar/arb/cross-exchange`）
- **数据源与新鲜度硬门禁**：
  - 并发复用 `OptionsPutService.get_chain("binance", u)` 与 `get_chain("okx", u)`（零新增期权链外呼）；
  - 唯一键 `(expiry_ms, strike, side)` 先消歧去重，杜绝多对多误配；
  - **双维度新鲜度校验**：不仅要求两所快照时间差 `snapshot_gap_ms <= 30_000`，还必须满足 **各自快照年龄 `now_ms - as_of_ms <= 30_000` 且 `stale == False`**（拦截「两腿同样陈旧但互差 < 30s」的假新鲜！）。陈旧/超差/单所故障时仍返回可见行情与原因，禁止进入可执行套利榜单。
- **开仓现金流、有符号币敞口与换汇假设（128 位 Decimal，按每 1 整个标的币对齐）**：
  - 评估两个方向：`sell_binance_buy_okx`（卖 Binance `bid` + 买 OKX `ask`）与 `sell_okx_buy_binance`（卖 OKX `bid` + 买 Binance `ask`）；
  - 双腿开仓费按各自交易所默认费率与封顶独立计算（OKX 先在原生结算币计算再按同刻指数折 USD）；
  - **显式输出有符号 OKX 币现金流**：`okx_signed_coin_flow`（买 OKX 为负、卖 OKX 为正），以及未锁汇时的敏感度参考 `spot_1pct_coin_exposure_usd = abs(okx_signed_coin_flow) * okx_spot * 0.01`（仅展示敏感度，不混淆为确定亏损）；
  - **按「现货即刻换汇锁价」基准口径计算开仓净差**：
    - `spot_fx_hedge_fee_usd = abs(okx_signed_coin_flow) * okx_spot * spot_hedge_fee_rate`（可配置，默认 `0.001` 单边现货 Taker，仅计开仓即刻换汇）；
    - `gross_spread_usd = sell_usd - buy_usd`；
    - `net_open_edge_usd = gross_spread_usd - bn_open_fee_usd - okx_open_fee_usd`；
    - `spot_hedged_edge_usd = net_open_edge_usd - spot_fx_hedge_fee_usd`；
  - 筛选项：除 `min_dte_days / max_dte_days / max_spread_pct / min_net_edge_usd` 外，支持 **`max_coin_exposure`（默认 `0.25` 币/1币名义，配合 `max_abs_delta=0.65`）** 一键剔除深度实值高币敞口伪套利（同时允许放开查看全部）；
  - **诚实风险披露**（绝不标“无风险”或“保证金上界”）：明确披露 Binance 30 分钟 TWAP USDT 交割 vs OKX 币本位结算指数价差、行权临界针风险、跨所保证金不互抵与卖腿资格/追加保证金路径。

### 1.2 平价合成永续 / 基差扫描（`GET /api/options/radar/arb/parity-perp`）
- **永续参考行情源（`providers/perp.py`，零常驻轮询）**：
  - 轻量只读 `PerpReferenceProvider`，按 `(exchange, underlying)` 单飞 + 12s TTL 压缩缓存（60s stale 宽限），仅在调用平价扫描时按需拉取所选交易所永续：
    - Binance：`fapi/v1/ticker/bookTicker`（BBO）+ `fapi/v1/premiumIndex`（`markPrice`, `indexPrice`, `lastFundingRate`, `nextFundingTime`, `time`），并附带缓存 300s 的 `fapi/v1/fundingInfo` 获取官方 `fundingIntervalHours`（若不可得标注 `funding_interval_assumed=True` 默认 `8h`）；
    - OKX：`market/ticker?instId={U}-USDT-SWAP`（`bidPx`, `askPx`, `last`, `ts`）+ `public/funding-rate?instId={U}-USDT-SWAP`（`fundingRate`, `fundingTime`, `nextFundingTime`，仅在两时间戳有效且递增时推导周期）；
  - 分别保留 `bbo_as_of_ms` 与 `funding_as_of_ms` 源时间；资金费缺失时仍可展示纯基差，绝不按 0 填入合并年化！
- **精确正向与反向币本位数量缩放公式（128 位 Decimal）**：
  - 按 `(expiry_ms, strike)` 配对同所同到期有效双边 `CALL` + `PUT`，默认近 ATM 区间 `max_moneyness_pct=12%`；
  - **Binance（USDT 线性正向）**：数量缩放因子 $q = 1$：
    - 合成空 + 多永续（`short_syn_long_perp`）：$F_{\text{short}} = K + C_{\text{bid}} - P_{\text{ask}}$，永续买 `perp_ask`，毛基差 $= F_{\text{short}} - P_{\text{ask}}$；
    - 合成多 + 空永续（`long_syn_short_perp`）：$F_{\text{long}} = K + C_{\text{ask}} - P_{\text{bid}}$，永续卖 `perp_bid`，毛基差 $= P_{\text{bid}} - F_{\text{long}}$；
  - **OKX（BTC/ETH 币本位反向）**：严格采用缩放因子 $q = 1 - d$（$d$ 为每 1 币名义的净币权利金支出）：
    - 合成空 + 多永续：$d = C_{\text{native,bid}} - P_{\text{native,ask}}$，$q = 1 - d$，校验 $q \in [0.2, 2.0]$，合成远期 $F_{\text{short}} = K / q$，每 1 币期权名义配对买 **$q$ 币**线性永续，毛基差 $= q \cdot (F_{\text{short}} - P_{\text{ask}})$；
    - 合成多 + 空永续：$d = C_{\text{native,ask}} - P_{\text{native,bid}}$，$q = 1 - d$，校验 $q \in [0.2, 2.0]$，合成远期 $F_{\text{long}} = K / q$，每 1 币期权名义配对卖 **$q$ 币**线性永续，毛基差 $= q \cdot (P_{\text{bid}} - F_{\text{long}})$；
    - 输出 `tick_sensitivity_usd`（按最小 1 tick 原生报价变动重算 $F$ 变化），防止深实值分母敏感度失真。
- **全链路开平成本与分口径年化**：
  - 明确计入 **三腿开仓费 + 永续平仓费**：`call_open_fee + put_open_fee + 2 * q * perp_px * perp_fee_rate`（默认 `perp_fee_rate=0.0005`，可调 Maker `0.0002`），单独列明到期行权费率（仅实值触发，按实际触发条件另算）；
  - 拆列三项年化（分母统一按 `q * perp_px` 名义额明示）：
    1. `basis_net_apr_pct`（扣期权开仓 + 永续双边费后的基差参考年化）；
    2. `perp_funding_effect_apr_pct`（当前单期资费按周期年化的方向性参考，缺资费置 `None`）；
    3. `combined_ref_apr_pct`（仅资费有效时输出 `basis_net_apr + funding_effect_apr`，醒目标注资费浮动不锁定、USD≈USDT 近似与退出滑点风险）；
  - 详情展示 **Call + Put + 永续三腿**完整报价与盘口入口。

### 1.3 日历倒挂扫描（`GET /api/options/radar/arb/calendar`）
- **配对与裁剪**：
  - 同所、同 `(strike, side)`，按到期升序先切 DTE 窗口（默认近月 `[2, 21]` 天、远月 `[14, 90]` 天、跨期 `>= 7` 天、`|K - spot|/spot <= 15%`、双腿点差合规），保留 `iv_spread_pts = near_bid_iv - far_ask_iv >= min_iv_spread_pts`（默认 `0.03`）或 `entry_credit`（`net_debit <= 0`）的候选，流式 `heapq` 保留 Top 40。
- **严谨现金流与含短腿的 $T_1$ 情景估值（撤除“无风险硬套利”承诺）**：
  - 净开仓成本（128 位 Decimal，OKX 先按原生币算再折 USD）：`net_debit = (far_ask - near_bid) * u + near_open_fee + far_open_fee`；
  - **撤除 `is_hard_arb`**，改为客观标签 `entry_credit: bool = net_debit <= 0`（并明示：不同到期远期存在贴水/升水差异，开仓收款在近月到期交割仍可能亏损）；
  - **含近月短腿内在价值的 $T_1$ 理论损益函数**：
    $$\text{PnL}_{T_1}(S, \sigma) = \text{BS}(\text{side}, S, K, \frac{T_2 - T_1}{365}, \sigma) \cdot u - \text{Intrinsic}(\text{side}, S, K) \cdot u - \text{net\_debit}$$
    - 基准远月 IV：$\sigma_{\text{base}} = \min(\text{far\_mark\_iv}, \text{far\_ask\_iv})$（缺失时用可用者）；
    - **同时输出三组 $S = K$ 情景盈亏（去掉“最大利润”承诺）**：
      1. 基准情景 `scenario_pnl_at_k_base`（远月 IV 不变）；
      2. **Vol Crush 压力情景 -5pp** `scenario_pnl_at_k_iv_down_5`（$\max(0.05, \sigma_{\text{base}} - 0.05)$）；
      3. **Vol Crush 压力情景 -10pp** `scenario_pnl_at_k_iv_down_10`（$\max(0.05, \sigma_{\text{base}} - 0.10)$）；
    - 盈亏平衡区间 `[be_low, be_high]`：仅在 `PnL(K) > 0` 时对 `[0.3*K, K]` 和 `[K, 2.5*K]` 分段采样检测严格变号区间后再二分至 `1e-4 * K` 精度；未找到根时置 `None` 并通过 `breakeven_status` 明确说明（绝不将搜索端点当盈亏平衡价）；当 `net_debit <= 0` 时 `base_roi_pct = None`（防除零/负分母）；
    - 输出净 Greeks：`net_theta = far_theta - near_theta`、`net_vega = far_vega - near_vega`、`net_delta = far_delta - near_delta`。

---

## 2. 后端路由与前端接入
- **后端 3 个强类型子端点**（挂载在既有 `routes_options_radar.py` `/options/radar` 路由器下，统一受 `require_dashboard_password` 保护）：
  - `GET /api/options/radar/arb/cross-exchange`
  - `GET /api/options/radar/arb/parity-perp`
  - `GET /api/options/radar/arb/calendar`
- **前端**：
  - 在「期权雷达」一级 Tabs 新增第 5 个严格懒加载 Tab：**「套利扫描」**（`ArbitrageTab.tsx`），内嵌三子模式 `Segmented` 切换（`跨所同合约 | 平价合成永续 | 日历倒挂`），仅展示当前子模式筛选条；
  - 列表首屏突出「方向、参考年化/净边际、币敞口或缩放比 $q$、情景压测与行情年龄」，跨所/日历支持点击各腿直开 `RadarDepthDrawer`，平价支持展开三腿明细（Call + Put + 永续 BBO/资费）与期权双腿盘口核验。

---

## 3. 工作包拆解与验收反例门禁
- **WP-M2A（永续提供器 + 模型契约）**：`models/options_arb.py`、`providers/perp.py`、`tests/test_options_perp_provider.py`（单飞压缩缓存、Binance/OKX 资费周期校验与缺资费处理、源时间与过期判定）。
- **WP-M2B（三大套利扫描纯函数引擎）**：`services/options/arb_cross.py`、`services/options/arb_parity.py`、`services/options/arb_calendar.py`、`tests/test_options_arb_engines.py`（强制通过三大核心反例：**反向合成 $q \neq 1$ 对冲量验算、日历 `entry_credit` 开仓收款但近月到期实值亏损验算、双腿时间戳接近但同时过旧拦截**）。
- **WP-M2C（路由集成 + 前端套利 Tab + 验收）**：扩展 `radar_service.py`、`routes_options_radar.py`、`frontend/src/api/optionsRadar.ts`、`frontend/src/components/optionsRadar/ArbitrageTab.tsx`、`OptionsPutPage.tsx` 及前后端集成测试；每包执行独立只读 Codex 预审 + 全量回归 + 实盘只读冒烟与冷缓存峰值 RSS 验收。
