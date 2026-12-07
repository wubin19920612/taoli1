# 期权雷达二期 M2（三大套利扫描）交付交接文档（2026-12-07）

- **工作树 / 分支**：`D:\taoli\taoli1\.worktrees\options-radar-m2` / `feat/options-radar-m2`（基线 `70e5d3c`，本地已提交，**尚未推送、尚未部署生产**）
- **规格文档**：[options-radar-m2-spec-2026-12-07.md](options-radar-m2-spec-2026-12-07.md)
- **范围红线**：聚焦 Binance（USDT 正向 `linear`）+ OKX（主力币本位 `BTC-USD`/`ETH-USD` `inverse`，过滤 `*_UM` 死盘）；全只读公开行情，不含双币赢、不含 Bybit、不接私钥、不执行自动下单、不承诺“无风险锁定收益”；严守 `taoli1-prod` 1.9G 内存小机零常驻轮询红线；100% 兼容一期 `/api/options/put/*`、M1 `/api/options/radar/*` 与 `main.py` 零改动。

---

## 一、核心交付清单（17 个文件）

### 1. WP-M2A：永续参考提供器与套利数据契约
- `backend/app/models/options_arb.py`：定义 `PerpSnapshot`、`PerpLegSummary` 及三套套利入参/候选/汇总/响应强类型模型；全部模型启用 `allow_inf_nan=False`，`executable_flag` 默认 `False`，`CrossArbParams.min_net_edge_usd` 限精度，`CalendarArbParams` 校验期限跨度，`CalendarArbCandidate` 强校验 `entry_credit == (net_debit_per_contract_usd <= 0)`。
- `backend/app/services/options/providers/perp.py`：`PerpReferenceProvider` 按需单飞拉取 Binance（`BTCUSDT`/`ETHUSDT`）与 OKX（`BTC-USDT-SWAP`/`ETH-USDT-SWAP`）公开 BBO 与资金费率；zlib 压缩缓存 + 12s TTL + 60s 宽限（72s 绝对上限）+ 3s 冷却；强制 `Accept-Encoding: identity` 流式 4 MiB 防解压炸弹；严格校验合约标识、上游时间与白名单周期（`{1,2,4,6,8,12,24}`），坏值告警不冒充 8h；资金费局部失败不丢弃 BBO；`aclose()` 并发安全幂等。
- `backend/tests/test_options_perp_provider.py`：27 个离线单测全绿。

### 2. WP-M2B：三大无 I/O 纯函数套利扫描引擎（128 位 Decimal）
- `backend/app/services/options/arb_cross.py`（跨所同合约套利）：精确对齐 `(expiry_ms, strike, side)`；OKX 反向腿校验原币盘口并统一按 `native * spot` 折算；输出含 OKX 原币开仓费的有符号净币现金流 `okx_signed_coin_flow`、1% 币价敏感度与按指数换汇估算的 `spot_hedged_edge_usd`，支持 `max_coin_exposure`（默认 `0.25`）与 `max_abs_delta` 门禁，强制双维度新鲜度（互差 `<=30s`、各自年龄 `<=30s`、非 `stale`），流式 Top 40 裁剪。
- `backend/app/services/options/arb_parity.py`（平价合成永续基差）：严格核验线性永续身份；OKX 反向合约实现精确对冲缩放 $q = 1 - d$（$F = K / q$，$q \in [0.2, 2.0]$，双腿双向最大 1-tick 敏感度）；扣减期权开仓费与永续开平双边费（`2 * q * perp_px * perp_fee_rate`）；拦截 `syn_fwd <= 0`；校验资金费时间戳新鲜度（`<=180s`，跨主机 NTP 时钟容差 `<=15s`），缺失/过期时严置 `combined_ref_apr_pct = None`。
- `backend/app/services/options/arb_calendar.py`（日历倒挂扫描）：客观标签 `entry_credit`（`net_debit <= 0`，此时 `base_roi_pct = None`）；以精确毫秒差校对 `min_dte_gap_days`；$T_1$ 近月到期估值扣除近月短腿内在价值，并输出基准 / Vol Crush `-5pp` / `-10pp` 三档情景（压力 IV 上限严控不高于基准 IV）；分段扫描变号 + 二分求盈亏平衡区间，严格区分 `bounded` / `open_left` / `open_right` / `unbounded_in_range` / `no_profit_at_strike` / `breakeven_at_strike` / `eval_error` / `missing_far_iv`。
- `backend/tests/test_options_arb_engines.py`：21 个离线金融数学与边界回归单测全绿。

### 3. WP-M2C1：服务装配与 3 个强类型只读子端点
- `backend/app/services/options/radar_service.py`：`OptionsRadarService` 兼容单/双参构造自动装配 `PerpReferenceProvider`（**`main.py` 零改动**），支持 `close_injected_providers` 与单飞受取消保护 `aclose()`；新增 `scan_arb_cross_exchange`、`scan_arb_parity_perp`、`scan_arb_calendar`，全部复用 `put_service.get_chain()` 共享单飞缓存（跨所与日历零永续外呼，平价仅拉所选交易所永续），外呼前双市场预检，局部失败脱敏降级，优先透传 `CancelledError`。
- `backend/app/api/routes_options_radar.py`：新增 `GET /api/options/radar/arb/{cross-exchange,parity-perp,calendar}`，天然受 `require_dashboard_password` 统一 401 保护与脱敏 400 / 502 错误映射。
- `backend/tests/test_options_arb_routes.py`：31 个全离线 ASGI 集成单测全绿（含跨 Tab 单飞外呼 1:1 断言与 401/400/422/502/200 降级验证）。

### 4. WP-M2C2：前端第 5 Tab「套利扫描」
- `frontend/src/api/optionsRadar.ts`：补齐与 `options_arb.py` 逐字段对齐的 TS 契约类型与 3 个套利扫描请求函数。
- `frontend/src/components/optionsRadar/ArbitrageTab.tsx`：严格懒加载 + 三子模式分段切换（跨所 / 平价 / 日历）+ 子模式专属筛选条与独立费率状态 + 永续参考条 + 三腿明细展开 + 盘口直达抽屉；切回 Tab 复核 30s 有效期并在过期/刷新失败时撤下可执行态、统一行级 `!stale && freshness_ok && executable_flag` 门禁、核对响应身份防串台、同键在途强刷去重防连点轰炸后端、日历穷尽中文盈亏平衡映射。
- `frontend/src/pages/OptionsPutPage.tsx` / `.css` / `.test.tsx`：接入第 5 Tab「套利扫描」、跨所子模式顶部单所切换禁用标注、顶部行情卡片严格同源并按子模式隔离、全主题变量适配与窄屏单列折叠；新增至 25 个页面集成测试。

---

## 二、4 轮独立只读 Codex（`gpt-6.2-astra high`）审查与验收结果

- **独立只读审查清零**：WP-M2A（17 项）、WP-M2B（16 项）、WP-M2C1（7 项）、WP-M2C2（14 项）合计 **54 项高/中/低审查发现 100% 闭环修复**。
- **后端静态检查**：全部 10 个 M2 后端文件 `ruff check` `All checks passed!`。
- **后端回归测试**：全套 10 个期权测试文件（含 79 个新增 M2 单测）+ `test_api.py` + `test_route_permissions.py` 共 **`368 passed`**。
- **前端全量测试与生产构建**：全量 51 文件 **`919/919 passed`**（`OptionsPutPage.test.tsx` 25 + `AppShell.test.tsx` 31 + 单独复验 `SettingsPage.test.tsx` 28 均全绿）；`tsc -b && vite build` `✓ built in 7.99s` 零报错。
- **直连实盘只读冒烟 & 内存红线验收**：经本地代理直连 Binance + OKX 公开行情并发扫描 BTC & ETH 全部 10 条通道（跨所 + 双所平价 + 双所日历），**10/10 全部 `fresh=True`、`warnings=[]`、零报错**；单飞缓存严格 1:1（Binance/OKX 期权链与永续各仅 1 次冷拉，热缓存复查 `309–440 ms`）；`tracemalloc` 稳态 `8.67 MiB`、峰值 **`20.76 MiB`**（实盘捕获并修复宿主机 ~5.1–5.9s NTP 偏移触发原 5s 门禁，已调整为 15s 跨主机容差）。

---

## 三、待用户确认的下一步
1. **合入推送与上线**：确认是否将 `feat/options-radar-m2` 快进合入 `main` 与 `codex/frontend-localization-polish`，推送触发 GHCR 镜像构建后，经 `deploy/linux-update.sh` 在 `taoli1-prod` 备份并滚动部署上线（注意：清理本 worktree 前须先 `cmd /c rmdir frontend\node_modules` 卸载 junction）。
2. **后续里程碑**：上线验活后可继续推进 **M3（飞书监控告警 + 买卖持仓提醒）**。
