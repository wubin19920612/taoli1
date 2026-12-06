# 期权雷达二期 M1 交付交接文档（2026-12-06）

- **工作树**：`D:\taoli\taoli1\.worktrees\options-radar-m1`
- **分支**：`feat/options-radar-m1`（基于线上最新基线 `origin/main` = `ec071a6c3ac9ff9a763d13cede0e0ccfadc61806`，**本地提交、未推送、未部署**）
- **设计规格**：`docs/options-radar-m1-spec-2026-12-06.md`
- **范围确认**：聚焦 **Binance + OKX + Deribit 只读全球 IV 基准锚**（**不含双币赢、不含 Bybit**），100% 兼容一期 `/api/options/put/{scan,depth}` 与老用户菜单/筛选持久化，严守 `taoli1-prod` 1.9G 内存零常驻轮询红线。

---

## 1. 交付文件清单

### 后端
- 模型扩展与新契约：
  - `backend/app/models/options_put.py`（向后兼容扩展 `Instrument`、`Quote` 末尾带默认值的结算/原生报价字段，一期 JSON 字段集零变动）
  - `backend/app/models/options_radar.py`（M1 全量请求/响应模型）
- 公共计算与行情提供器：
  - `backend/app/services/options/common.py`（Binance/OKX 默认费率、正向/币本位开仓费、步长向下取整、tick 舍入、总方差 $\sigma^2 T$ 30D ATM IV 插值、`erfc` 精度纯 stdlib Black-Scholes 定价）
  - `backend/app/services/options/providers/okx.py`（`OKXOptionsProvider`：严格限定主力 `instFamily={BTC|ETH}-USD`、过滤 `*_UM`/非 `live`/过期、强制校验 `ctType=="inverse"` 与 `settleCcy==underlying`、取 `*BS` USD 同口径 Greeks、分层压缩缓存 300s/12s/90s/5s、OI 局部降级与坏盘口防御）
  - `backend/app/services/options/providers/volatility.py`（`VolatilityBenchmarkProvider`：5 路独立单飞压缩缓存——Binance 现货整日已收盘 K 线含 UTC 跨日自动失效、Deribit 365D/1H DVOL、15D HV、16 MiB 上限裁剪版全链 `book_summary`、损坏缓存自愈与单槽异常隔离）
  - `backend/app/services/options/cache.py`（默认注册 Binance + OKX、导出跨 Tab 共享单飞 `get_chain()`、新增支持 CALL/PUT 与 `sell|buy` 双向扫盘及原生+USD 双口径 VWAP 的 `radar_depth()`，保留旧 `depth()` 仅 PUT 语义）
- 策略与状态引擎：
  - `backend/app/services/options/regime.py`（连续 UTC 昨日日 K 校验的 Close-to-Close `RV7/14/30/60` + `Parkinson RV30`、日历窗口 DVOL 52W/90D IVR/IVP 与时效校验、同所同口径 7D-30D 斜率、三所期限结构对照、高优先级暴跌日/倒挂/退化暂停方向偏向门禁）
  - `backend/app/services/options/sell_call.py`（0 杠杆现货算术覆盖卖 Call 备兑、静态/行权综合年化、有效止盈价与持仓成本止盈率、OKX 原生币费与限价、半开 Delta 三档推荐、热力矩阵）
  - `backend/app/services/options/buy_analytics.py`（默认 `ask` 含费买方预算防超支、情景反推含毫秒精度 BS 提前到达估值与超期踢出推荐、现货保护保险含裸露量整仓暴跌 20%/30% 对比、借方垂直价差双腿步长 LCM/OKX 原生先算/全量可开仓三档最优 + 流式 Top 30）
  - `backend/app/services/options/compare.py`（`(expiry_ms, strike, side)` 精确对齐 Binance/OKX 单币开仓净价对比、各自默认费率与封顶、Deribit 期限锚、单所降级、快照身份校验与 `stale` / 时差 `>30s` 禁判最优）
- 服务装配与路由：
  - `backend/app/services/options/radar_service.py`（复用 `OptionsPutService` 单飞链缓存、跨所同量纲卖 Put 权利金折算、OKX 币本位原生 tick 建议限价覆写与非足额担保警示、脱敏降级与幂等 `aclose()`）
  - `backend/app/api/routes_options_radar.py`（`/api/options/radar/{regime,sell-put,sell-call,buy,compare,depth}`，统一走 `require_dashboard_password` 鉴权与脱敏错误映射）
  - `backend/app/main.py`（最小 `+5/-0` 行挂载与资源清理）
- 后端测试（新增 5 个测试文件）：
  - `backend/tests/test_options_okx_and_common.py`
  - `backend/tests/test_options_regime.py`
  - `backend/tests/test_options_sell_call_and_compare.py`
  - `backend/tests/test_options_buy_analytics.py`
  - `backend/tests/test_options_radar_routes.py`

### 前端
- API 与组件（新建 6 文件）：
  - `frontend/src/api/optionsRadar.ts`
  - `frontend/src/components/optionsRadar/MarketRegimeBanner.tsx`
  - `frontend/src/components/optionsRadar/SellCallTab.tsx`
  - `frontend/src/components/optionsRadar/BuyOptionsTab.tsx`
  - `frontend/src/components/optionsRadar/ExchangeCompareTab.tsx`
  - `frontend/src/components/optionsRadar/RadarDepthDrawer.tsx`
- 工作台与菜单升级（修改 5 文件）：
  - `frontend/src/pages/OptionsPutPage.tsx` & `OptionsPutPage.css`（升级为「期权雷达」4 Tab 严格懒加载工作台，兼容老 `taoli1:options-put-filters.v1` 持久化与标准/`quiet` 双主题）
  - `frontend/src/components/AppShell.tsx`（保留 `key: "options-put"` 兼容老配置与书签，显示名升级为「期权雷达」）
  - `frontend/src/pages/OptionsPutPage.test.tsx` & `frontend/tests/AppShell.test.tsx`

---

## 2. 独立只读审查与验收结果

- **独立只读 Codex（`gpt-6.2-astra high`）5 轮分包深度审查**：
  - WP-A（17 项）、WP-B（14 项）、WP-C（16 项）、WP-D1（9 项）、WP-D2（20 项）全部高/中/低真实发现均已 100% 闭环清零并补齐回归测试。
- **后端验收**：
  - `ruff check` 全部 17 个 M1 新增/修改期权后端文件：`All checks passed!`（0 报错）；
  - 期权全套 7 个测试套件：**`141 passed`**（含一期 41 项零破坏回归、跨 Tab 单飞验证、6 端点 401 鉴权）；
  - 全站 API 回归 `backend/tests/test_api.py`：**`113 passed`**。
- **前端验收**：
  - 全量 `npx vitest run`：**`51 Test Files / 910 passed (910)`**（`OptionsPutPage.test.tsx` 16/16、`AppShell.test.tsx` 31/31）；
  - `npm run build`（`tsc -b && vite build`）：零报错（`OptionsPutPage` 懒加载 chunk `31.88 kB gzip`）。
- **实盘只读冒烟验收**（直连真实 Binance + OKX + Deribit）：
  - BTC / ETH 状态条与防误导门禁（当日涨跌触发 `intraday_shock` + `term_backwardation` 正确降级 `bias=neutral`）、三所 13 个到期日对齐、8 次跨 Tab 复用单飞缓存扫描合计 `~1.8s`、跨所比价与双所双向 10 档盘口 VWAP 全通零告警；
  - 冷启双币种 + 三所全链 + 全策略追踪内存峰值 `~41 MiB`（含模块导入，净缓存增量 < 3 MiB），满足 1.9G 小机红线。

---

## 3. 已知限制与下一步

- **已知限制**：
  1. 本次改动仅提交在本地分支 `feat/options-radar-m1`，**尚未合入 `main` / `codex/frontend-localization-polish`、尚未 push、尚未部署 `taoli1-prod`**；
  2. OKX 币本位 USD 折算按同步 `index_price` 近似 USD≈USDT 1:1，前端与响应均已明示「仅计开仓费」及币本位结算风险；
  3. 仍保持全只读公开行情，不接账户私钥，无自动下单，无双币赢/Bybit。
- **下一步**：
  1. 可先在本机预览验证界面交互（走代理/本地 dev server），确认无误后按既有发布流程合入 `main` & `codex/frontend-localization-polish`、触发 GitHub Actions 构建 GHCR 双镜像并滚动部署 `taoli1-prod`；
  2. M1 上线稳态运行后，按既定路线推进 **M2（跨所/平价合成永续/日历倒挂套利扫描）→ M3（飞书监控告警 + 买卖持仓提醒）**。
