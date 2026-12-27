# Huice v2.3.0 合入 `taoli1` 交付与操作手册

- **基线与分支**：基于 `origin/main@a2fb511` 隔离工作树 `feat/huice-v23-master`，已按序前置合流 `fix/hl-usdc-fx-preview-gate (7f339e3)` 与 `feat/astro-card-open-gate-monitor (c5171b7)`，100% 保留 `a2fb511` 现货平仓保护带与 `#T042 Safe Close` 护栏（未合入 `feat/crossex-wave7-sentinel`）。
- **只读交付包**：`backend/app/data/huice_v23/`（4 份 `_v23.json` + `manifest_v23.json`，与 `d:/research/huice` SHA-256 逐字节一致）；规范算法核位于 `backend/app/services/huice_v23/m01~m09`。

## 一、两层合入结构

1. **第一层（直接生效，14 项 P0 止血与底层硬伤修复）**
   - `m01`：下架三分域硬拒（本腿/6 大所升 `hard`、`FORCE_EXIT_PRE_DELIST_12H` 存量 `<=12h` 无条件清仓、纯现货下架放行收敛）。
   - `m02`：全 8 所 TradFi US RTH / KRX / TSE 休市门禁（修复 `2026-07-02` 全日市）、`S6` 默认关与 `:55~:59` 硬静默。
   - `m03`：订单簿 Top-20 截断、全链路中点分母、HL/Lighter 永续 1.0 parity（不乘 FX）、真 USDC 盘口（BN `*USDC` / Bybit `*PERP`）单飞 FX 折算与缺汇 fail-closed、真实分所费率表、`1.85x` 双扣滑点消除。
   - `m06`：`stepClose: []` 严格空数组、双级正整数 `int >= 1` 杠杆（`MAX_RECOMMENDED_LEVERAGE=2`）、`T2 [0.35, 0.65]` / 3 阶倒金字塔。
   - `m07`：移除 `shared_multi_lev_symbol` 降级吞告警；CrossEx HTTP 409 母池并发锁 + 8 所 `20%/25% E` 净空悬崖 + `38% E` Tier-B 节流 + 同所 UTA 零增量，全覆盖预览、网页 `commit`、建卡写路径 `AstroAlertService` 与手机端 `MobileCardControlService`。
   - `m08`：全 7 路情景 A/B 压力强平解锁、`WEB_ASTRO_EST_MMR_PCT=2.5`、4h 负资费扣减 + `1.5x` 阶梯跳档、HL 标记价取 `abs(positionValue)/abs(szi)`、Bitget 双池并行、HL 子 DEX 零盲区巡检。
   - `m09`：持仓期 `R6-MODE2-FADE` / `R7-MODE3-SLOWLEG` / `R8-S4-CAP` / `R8-S2B-SQUEEZE`（含 4h 拍前锁息 `T_settle + 90m` 余震盾及重启 `locked_first_settle_ms` 恢复）+ 平仓 `event="CLOSE"` 回写 `semi_feedback_store`。

2. **第二层（三态双轨开关，默认 `shadow`）**
   - 环境变量：`HUICE_V23_STRATEGY_MODE = "off" | "shadow" | "active"`（默认 `"shadow"`）。
   - `shadow`：旧引擎原推荐照常输出，同拍内存并行运行 `HuiceV23ShadowEvaluator`（`m04` 新 S/J/O 阈值、`ETA_PROD_TABLE` × `HORIZON_ALPHAS_BY_REGIME`、`H*(x)`、`Core_45` 召回 + `m05` 同所 UTA / 跨所双 USDC + `RESOLVPERP` / Lighter 0-Fee / `[T-45m, T-15m]` 拍前锁息，隔离 `HPERP/PNUT/IP`）。
   - 接口：Web 端 `GET /api/triage/signals`（附 `huice_v23_mode` / `huice_v23_shadow`）、`GET /api/triage/huice-v23-shadow`、`GET /api/triage/dossier`（附 `huice_v23_eval`）；移动端 `GET /api/mobile/triage/signals`、`GET /api/mobile/triage/huice-v23-shadow`、`GET /api/mobile/triage/dossier`（统一走 `attach_huice_v23_dossier_eval`）。
   - Web 与桌面客户端（`taoli1-desktop`）：保持「左队列 + 右研判单」一屏布局，顶栏仅挂紧凑状态胶囊，左侧「机会与草案队列」新增 `v2.3` 页签（`新拦 / 双中 / 新增` 三切页 + 子轨过滤 + 两阶段精确防串标路由匹配）并在旧队列卡片底部内联 1 行裁决条，右侧研判单展示 `HuiceV23DossierCompareStrip`；桌面端 360px 独立队列小窗（`queueOnlyMode`）点击 `v2.3` 卡片经 `openFullTriageFromQueue` 直接唤起主窗跳转。`taoli1-desktop` 为瘦客户端壳层（`origin/main@39c8ab8`），服务端发版即自动生效，无需改 Rust 代码。
   - Android 手机 App（`astro-mobile`，`0.22.18 / vc58`）：同步支持 `huice_v23_shadow` / `huice_v23_eval`（含浮点杠杆兼容与两阶段防串标匹配）、队列 `v2.3` 页签、旧队列内联裁决条与研判单 `HuiceV23DossierCompareCard`。
   - 独立哨兵（`D:/taoli/arb-sentinel`，`main@600eac3`）：同步统一 `L207/L211/L215` 中点分母、解耦 `S6` 窗口（默认关、`:55~:59` 硬冻结、`:07/:12` `S6c`）及独立 4h 结算前整点（`UTC 03/07/11/15/19/23` 的 `:15~:35`）锁息窗。
   - 切换与回滚：确认满意后改 `HUICE_V23_STRATEGY_MODE=active` 接管主队列；异常时改 `HUICE_V23_STRATEGY_MODE=off` 秒级回滚至纯旧策略。

## 二、安全边界与验收入账

- `SEMI_AUTO_PUSH_ENABLED=false` 时，即便 `shadow` 模式下主循环评估内存队列，`main.py` 与 `SemiSignalDispatcher` 均双重阻断一切 PingDeck/飞书外部推送。
- 实测回归：
  - `taoli1` 后端核心+移动端+实机回归全绿（含 `test_huice_v23_master_upgrade.py`、`test_astro_card_gate_monitor.py`、`test_triage_signals_live_metrics.py`、`cache_census`、`spot_exit`、`web_astro_cards`、`semi_queue_pareto`）；`verify_taoli1_v23_master_bundle.py` `PASS (9/9 gates passed)`；
  - `taoli1` 前端 Vitest 全绿（`HuiceV23ShadowComparePanel.test.tsx` + `TriagePage.test.tsx` 52 passed，`AstroCardsPage` + `SpotExitPriceLimitGuard` 回归全绿），`tsc -b && vite build` 零错；
  - `astro-mobile` Gradle 离线编译与全量 JUnit **`52 files / 587 tests / 0 failures`**；
  - `taoli1-desktop` `cargo test routing::tests` **`5 passed`**；`arb-sentinel` `pytest test_sentinel.py` **`6 passed`**；
  - 两轮 L2 独立只读红队盲审（`gemini-4-carbon-high`，严格 0 耗 Opus）：第一轮 1 P0 / 4 P1 / 1 P2 + 第二轮（含客户端/App/哨兵）1 P0 / 2 P1 / 3 P2 全部清零复验。
