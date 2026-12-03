# CrossEx Phase 2 开仓门禁修复交接

分支为 `codex/crossex-phase2-maker`。首轮从 `b2a3d43` 修复至 `d6bf42f`，二轮基于 `d6bf42f` 收敛发送、放行、Maker 退出和 Bitget 杠杆缓存。

## 首轮修复

| 代码入口 | 已验证的行为 |
| --- | --- |
| `maker.py` 的 `_candidate` | 按配置的 `depth_fraction` 计算深度预算，对冲深度倍数另行检查。回归中 1,010 U 的深度按 1% 得到 10.10 U 预算。 |
| `engine.py` 的 `_check_pair`、`check_release`、`check_send_size` | 发送复核与最终放行各自固定费率和时间。最终放行保留前置定仓，并在收益复核前再次定仓。费率跳升后，两腿仍有足够收益，但深度不足；盯盘订单记录 `release_rejection=size_too_small`、放行阶段的 `SKIP` 和两条 `UNSENT`。 |
| `sizing.py` 的 `size_plan` | 以原始带宽边界筛选深度，再用保护限价折算数量。首档价格 100、带宽 25 bp 时，买入上界为 100.25，卖出下界为 99.75。 |
| `maker.py` 的 `_candidate` 和 `sizing.py` 的 `_smaller_plan` | 买 Maker 降档时检查自身买盘的累计退出量。0.1005 的可退出量按 0.001 步长命中 0.100。 |
| `accounts.py` 的 `_bitget_leverage` | 原始适配器校验统一守护缓存读写与异常失效；未定制合约读取仍保留整份有效账户设置缓存（兼容跨合约缓存复用），而未确认的远程写失败主动清空缓存。 |
| `maker.py` 的 `_candidate` 与 `engine.py` 的 `authorize` / `check_release` | 对冲深度倍数上界与退出最小数量纳入降档候选；Maker 发送前及双 Taker 放行屏障前复核最新时点与全部路由腿 OI 新鲜度。 |

上述文件均在 `tools/crossex_exec/`。五条回归位于 `tests/test_phase2_hotfix.py`。旧夹具的对冲深度从约 60 U 调到约 80 U，使默认 20% 深度预算能继续验证接近 15 U 的挂单。

## 首轮验收

Windows 原生 Python 3.12 离线验证。指定的八份 pytest 文件共 282 项通过，另有 `test_auto_leverage.py`、`test_engine.py`、`test_merge_final_review.py` 共 196 项通过。工作区检查时未列出其他未跟踪产物。

## 二轮修复与回归

回归断言位于 `tools/crossex_exec/tests/test_phase2_hotfix.py`。

| 入口 | 行为与验证 |
| --- | --- |
| `engine.py` · `check_release`、`check_send_size` | 在账本锁内的前置定仓算出可用敞口。最终定仓复用该值，按最终时间与费率重算。SQLite 跟踪断言覆盖从前置检查结束到成功放行返回的整段，执行了两次定仓，最终阶段 SQL 条数为零。拒绝时仍写入审计记录。 |
| `engine.py` · `check_pair`、`check_release` | 有公开 OI 路由的每一腿都必须进入本轮定仓。回归让 Bitget 腿过期、另一腿保持新鲜，分别在 send、release 前置和 release 最终定仓触发拒绝。每例仅有一条 `oi_missing` SKIP，记录失败腿、原始合约、阶段及 `not_used_by_sizing`，两笔订单均为 `UNSENT`。盯盘放行拒绝会保留诊断，供两笔订单记为未发送后写入。 |
| `maker.py` · `_candidate`，`policy.py` · `reduction_limit_price` | 买 Maker 用完整数量对应的最深买价和最坏 30 bp 检查减仓名义额，与实际减仓共用限价及一 tick 保底。回归中 0.148 的最深买价为 99.80，30 bp 保护限价为 99.50，名义额 14.726，可过 14.72 门槛，在 14.74 门槛拒绝。 |
| `maker.py` · `_candidate` | 卖 Maker 按自身卖盘验证全量回补，按最优卖价核算最小回补量。自身退出盘口的累计量用于双向降档，两侧分别验证 0.1005 的累计量按 0.001 步长落到 0.100。 |
| `accounts.py` · `_bitget_leverage` | 缓存读写共用适配器方法身份检查。保存原始 `Bitget.settings` 引用，使类级和实例级替换都能识别。允许目标合约缺失时，一次真实读取若返回空杠杆便清空旧缓存；回归验证随后只读缓存会报 `settings_cache_miss`，恢复合约后可读到新杠杆。 |

## 交付边界

本轮使用 Windows 原生 Python 3.12.10、模拟交易所及临时 SQLite 数据库。指定的八份测试文件共 460 项通过，其中 `test_phase2_hotfix.py` 有 34 项。最终复跑包含这八份及 `test_engine.py`、`test_round9_safety.py`、`test_merge_final_review.py`，合计 532 项全部通过。工作区检查未列出本任务以外的改动或未跟踪产物。

执行器由独立的 `crossex-exec.service` 运行。本轮交付到指定 Git 分支，未部署、备份生产库或核验线上版本及真实账户。若安排上线，在独立部署任务中核对执行器版本、运行模式及自然触发的放行日志。
