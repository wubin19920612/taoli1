# 任务交接：BTC 期权卖 Put 低价抄底与优选扫描（一期）

- **日期**：2026-12-06
- **目标与范围**：在 `taoli1` 中新增只读「期权卖 Put」分析与决策辅助工作台，对接币安欧式期权公开行情（`eapi.binance.com`），按 100% 现金担保、0 杠杆口径自动计算毛/净年化、日薪、真实接货成本、安全垫、点差、盘口/标记偏离、同到期 ATM IV & Skew、跨到期期限结构（近月倒挂红利），并提供目标成本反推、三档推荐、跨到期热力矩阵、金字塔分批阶梯建议与按需 10 档盘口深度核验。一期不涉及自动下单与私钥，架构预留多交易所扩展与二期告警/双币赢对比挂钩点。
- **分支与基线**：
  - 工作树：`D:\taoli\taoli1\.worktrees\options-put-scanner`
  - 分支：`feat/options-put-scanner`（基于 `origin/main` = `4effa59`）
  - 推送与部署状态：仅本地提交，未推送、未部署 `taoli1-prod`

## 关键代码入口

### 后端
- 模型：[options_put.py](file:///d:/taoli/taoli1/.worktrees/options-put-scanner/backend/app/models/options_put.py)
- 交易所抽象与币安实现：[base.py](file:///d:/taoli/taoli1/.worktrees/options-put-scanner/backend/app/services/options/providers/base.py)、[binance.py](file:///d:/taoli/taoli1/.worktrees/options-put-scanner/backend/app/services/options/providers/binance.py)
- 单飞缓存服务：[cache.py](file:///d:/taoli/taoli1/.worktrees/options-put-scanner/backend/app/services/options/cache.py)（按 `(exchange, underlying)` 单飞、`exchangeInfo` 300s / `index+mark+ticker` 12s / `openInterest` 90s / `depth` 5s，强制刷新 3s 冷却，上游失败 60s 宽限期回退 `stale=true`，一期零常驻轮询）
- 纯函数指标与评分引擎：[analytics.py](file:///d:/taoli/taoli1/.worktrees/options-put-scanner/backend/app/services/options/analytics.py)
- API 路由与主应用接入：[routes_options_put.py](file:///d:/taoli/taoli1/.worktrees/options-put-scanner/backend/app/api/routes_options_put.py)、[main.py](file:///d:/taoli/taoli1/.worktrees/options-put-scanner/backend/app/main.py)（`/api/options/put/scan`、`/api/options/put/depth`，走统一 `require_dashboard_password`）

### 前端
- API 客户端：[optionsPut.ts](file:///d:/taoli/taoli1/.worktrees/options-put-scanner/frontend/src/api/optionsPut.ts)
- 主工作台与样式：[OptionsPutPage.tsx](file:///d:/taoli/taoli1/.worktrees/options-put-scanner/frontend/src/pages/OptionsPutPage.tsx)、[OptionsPutPage.css](file:///d:/taoli/taoli1/.worktrees/options-put-scanner/frontend/src/pages/OptionsPutPage.css)
- 子组件：
  - [OptionsPutRecommendations.tsx](file:///d:/taoli/taoli1/.worktrees/options-put-scanner/frontend/src/components/optionsPut/OptionsPutRecommendations.tsx)（三档推荐与评分拆解）
  - [OptionsPutMatrix.tsx](file:///d:/taoli/taoli1/.worktrees/options-put-scanner/frontend/src/components/optionsPut/OptionsPutMatrix.tsx)（到期日 × 行权价五指标热力矩阵）
  - [OptionsPutPyramid.tsx](file:///d:/taoli/taoli1/.worktrees/options-put-scanner/frontend/src/components/optionsPut/OptionsPutPyramid.tsx)（同到期/跨到期金字塔阶梯生成器）
  - [OptionsPutDetailDrawer.tsx](file:///d:/taoli/taoli1/.worktrees/options-put-scanner/frontend/src/components/optionsPut/OptionsPutDetailDrawer.tsx)（Greeks、手续费明细、现金结算提示与按需 10 档盘口核验）
- 导航接入：[AppShell.tsx](file:///d:/taoli/taoli1/.worktrees/options-put-scanner/frontend/src/components/AppShell.tsx)（`options-put`「期权卖 Put」位于「资金费率套利」后，兼容旧版自定义菜单）

### 设计规格
- [options-put-scanner-spec-2026-12-06.md](file:///d:/taoli/taoli1/.worktrees/options-put-scanner/docs/options-put-scanner-spec-2026-12-06.md)

## 重要业务规则与防线

1. **金额/张数精度**：手续费 `min(0.024% × S × unit, 10% × P × unit)`、净权利金、净接货成本、按 `step_size` 向下取整可卖张数以及金字塔总担保 $\sum K_i u q_i \le C$ 均采用 `Decimal` 计算，杜绝浮点舍入超支。
2. **默认保守口径**：默认按买一价 `bid` 估算收益与成本，支持一键切换 `mid` / `mark` 并标注估算提示；到期日北京时间 15:30 取样结算价、16:00 USDT 现金结算（行权费 0.015%，上限 10% 内在价值）在详情抽屉明示。
3. **跨币种防误筛**：前端切换 `BTC / ETH` 时自动清空跨币种 `target_buy_price` 并将未手动改动过的最小权利金在 `200 U (BTC)` 与 `20 U (ETH)` 间切换。
4. **独立审查修复**：已补齐 `same_expiry` 仅含日度到期日回退、`ROUND_HALF_EVEN` 期限利差比较、低价合约 `suggested_limit_price` 不产出 `0`、`put_25d_iv` 跨 0.25 夹值、Put `/depth` 拦截 Call symbol、`tradeCount`/`index.time` 非整型降级、热力图 P5–P95 分位防极值压扁与 `sell_qty` 精度不进位展示。

## 测试与验收结果

- 后端单元测试：`41 passed in 5.27s`（`test_options_put_analytics.py` + `test_options_put_provider_and_routes.py`，全 mock 无外部网络依赖）
- 后端静态检查：`ruff check` 全部新增后端文件 0 报错
- 前端单元测试：`39 passed`（`OptionsPutPage.test.tsx` 8/8 + `AppShell.test.tsx` 31/31）
- 前端类型与构建：`tsc -b && vite build` 零报错（懒加载 chunk `OptionsPutPage` 14.96 kB gzip）
- 实盘只读冒烟：连接真实 `eapi.binance.com` 零报错拉通 401 张 BTC Put、11 个到期日持仓量、期限结构倒挂识别与 10 档盘口深度

## 已知限制与下一步建议

- **已知限制**：一期仅支持币安公开行情与前端 `localStorage` 筛选持久化；`taoli1` 本地主目录 `main` 仍停在旧基线 `1f331d8`，本分支基于最新线上 `origin/main`（`4effa59`）。
- **下一步**：
  1. 本地预览体验后，如确认合入上线，可按既有流程合入 `main`、经 GitHub Actions 构建 GHCR 镜像并滚动部署至 `taoli1-prod`；
  2. 二期可按需扩展：Bybit / OKX 跨所比价 Provider、币安双币赢同期限年化对比、异常高 IV / 目标年化飞书告警，以及到期日 15:30 现货 TWAP 接货提醒。
