# 跨所执行 Phase 3 WP4 本地交接

工作区为 `D:\taoli\taoli1\.worktrees\crossex-exec-phase1`。分支为 `codex/crossex-phase3-ws-direct`，基线为 `12392c6b9d3e482bce67e928de860492cae9796f`。本轮范围包括开仓三道门、预热、热切档和离线验收。

## 放行与恢复

- `engine.py` 与 `execution.py` 的双腿 IOC 屏障先完成两份 SENT 的 SQLite FULL 提交，再提交权益和负债检查的写入。最后重读已覆盖腿的 WS 代次和盘口，按原数量、限价和当前成本计算收益。两腿共享同一决定。混合覆盖保留未覆盖腿的 REST 快照，并检查合并盘口的时效和时差。
- `maker.py` 与 `engine.py` 在 Maker 挂单和预留对冲各自的 SENT 提交后复核深度、费率、资金费和净收益。拒发的对冲只留一份 UNSENT，父单进入减仓流程。RESTING 注册对冲方向、限价和剩余量，前五档可成交量跌破需求时锁存告警，经 WakeHub 唤醒协调器撤单。
- `management.py`、`__main__.py` 与 `transport.py` 将已提交的运行档位绑定到放行门。损坏记录触发告警和新开仓拦截，协调器继续运行存量风控。管理员可用接口返回的版本号执行 PUT 恢复。切回 Mode 0 时排空空闲连接，借出的连接归还后关闭，旧 WS 和预热线程在后台回收。
- `accounts.py` 负责 Bitget settings 缓存的代次与请求顺序校验。`prewarm.py` 与 `market.py` 对每个原始市场的实时和历史 Funding 发布递增代次，各自检查过期时间。双腿 IOC、Maker 挂单和预留对冲在 WS 读取前后比较 Funding，并在收益复核后按当前时间再次检查。期间即使费率越线后又恢复原值，代次变化仍会拒发。
- 后台预热使用普通公有请求配额，各代预热线程共用一个预算。每个请求返回或失败后，全局至少间隔 800ms，同一交易所至少间隔 4/3 秒。`tools/fill_sim/network.py` 已恢复到分支基线。开仓双腿保留原有并发队列和预留额度。
- 预留对冲在 SENT 提交和盘口复核后重检 10 秒账户快照与停止状态，拒发时落一笔 UNSENT。RESTING 或 HEDGE_PENDING 期间，协调器通过 WS 内存盘口和 Funding 缓存跟踪其他在仓配对，保留陈旧、临近结算及强制退出检查。
- 持久化的 `phase3_runtime` 必须具备 mode、version、source、updated_at 四个字段及合法值。损坏记录返回 `corrupted=true`，安全停开仓，保留有效版本号供管理员 PUT 恢复。

## 验收入口

`tools/crossex_exec/tests/test_phase3_direct_drive.py` 覆盖 SQLite 放行顺序、混合覆盖、后台预热、回环 HTTP 实际到达间隔、深档撤量、损坏配置、WP1 本地重认和同库延迟。延迟样本在同一个引擎和数据库内连续开平 20 次，两腿分别复用回环 HTTP 连接。各阶段独立取分位数。

运行时代码只使用标准库。验收范围为 Windows 本机测试与回环收发。工作区保留原有改动，`tools/crossex_exec/prewarm.py` 和 `tools/crossex_exec/tests/test_phase3_direct_drive.py` 在接手时即为未跟踪文件，本交接文档也是未跟踪文件。交付状态为本地工作树。后续模块可在新任务中以此工作区为起点。

## 第三轮终审修复

- 双腿 IOC 的 Mode 1/2/3 最终放行，以及 Maker 挂单和预留对冲的最终放行，均用当前引擎时钟逐腿复核 Funding。距结算恰好 1800 秒可通过时间检查，低于 1800 秒或采集时间来自未来则以 `funding_unknown_or_near` 拒发。Mode 0 的 REST 实时报价缓存有效期为小于 180 秒，Mode 1/2/3 为小于 60 秒。结算历史保留独立有效期，评审缓存继续保留原有的 1860 秒距结算门槛。
- `_maker_stopped` 将 STOP 纳入挂单和对冲放行检查。SIGTERM/SIGINT 同时设置引擎的进程关闭标志。健康账户从 RUN 刷新后进入 REFRESH_PENDING，新开仓等待收益证明重签，已预留的对冲仍须通过新快照和父单授权检查。账户刷新失败进入 STOP。
- RESTING/HEDGE_PENDING 期间，跟踪其他持仓遇到 Funding 缓存未命中会保留上次检查时间。已知距结算低于 300 秒仍强退，正常联网刷新失败仍告警并触发退出。减仓和修复单逐腿读取新鲜的 WS 盘口，缺失或过期的腿回退公有盘口请求。
- SQLite 顺序测试让第一腿的回环服务器收齐 POST 后才允许第二腿开始写请求头，第一腿等待第二腿也收齐 POST 才响应。测试用 SQLite trace 核对最终 WS 读取到第二腿开始写头之间只有 SELECT，并核对两份 ACK 各自的提交顺序。

第三轮在 Windows 原生 CPython 3.10.12 上运行 pytest，三次退出码均为 0。两个模块的 170 个 Python 文件分别通过 CPython 3.10.12 和 3.12.10 的 `py_compile`，`git diff --check` 通过。

| 范围 | pytest 原始汇总 |
|---|---|
| test_phase3_direct_drive.py | `77 passed in 26.34s` |
| test_round18_lifecycle.py | `7 passed in 0.95s` |
| tools/crossex_exec/tests 与 tools/fill_sim/tests | `1896 passed, 1653 subtests passed in 345.80s (0:05:45)` |

全量运行取同库 20 次本地回环样本，各阶段分别计算分位数，单位毫秒。

| 阶段 | P50 | P95 |
|---|---:|---:|
| review | 6.206 | 7.694 |
| risk | 5.985 | 7.911 |
| SENT | 1.007 | 1.132 |
| release_check | 3.515 | 5.266 |
| write | 0.000 | 1.000 |
| 收到 WS 更新至双腿开始写单 | 17.259 | 20.464 |

收到 WS 更新至进入审核的 P95 为 1.009 毫秒。最终 pytest 日志位于 `output/wp4-r3-final-direct.log`、`output/wp4-r3-final-lifecycle.log` 和 `output/wp4-r3-final-all.log`。第三轮交付范围为本地工作树。

## 第二轮终审修复验收

CPython 3.10.12、3.10.20 和 3.12.10 分别对两个模块的全部 170 个 Python 文件执行了 `py_compile`。`git diff --check` 通过。以下各次 pytest 的退出码均为 0。

| 范围 | Windows CPython | pytest 原始汇总 |
|---|---|---|
| test_phase3_direct_drive.py | 3.10.20 | `62 passed in 25.03s` |
| test_round18_lifecycle.py | 3.10.12 | `7 passed in 0.82s` |
| tools/crossex_exec/tests 与 tools/fill_sim/tests | 3.10.12 | `1881 passed, 1653 subtests passed in 316.23s (0:05:16)` |

回归在读取 WS 时发布实时费率、结算历史并注入缓存到期，同时覆盖越线后恢复原值的两次发布。对冲快照跨越 10 秒的用例捕获了最终检查的 `account_snapshot_stale` 并核对 UNSENT。撤单用例在跟踪已平衡的 ETH 仓位时撤掉 BTC 对冲深档，断言零次公有盘口 HTTP 且 100ms 内调用撤单。SQLite 追踪持续到两个回环 HTTP 连接分别调用底层 `send` 写 POST 请求头，最后一次 WS 读至两腿开始写单之间仅允许 SELECT。

全量运行中 20 次连续回环开平的分段延迟如下，单位为毫秒。

| 阶段 | P50 | P95 |
|---|---:|---:|
| review | 6.002 | 7.388 |
| risk | 5.051 | 6.123 |
| SENT | 0.999 | 1.017 |
| release_check | 2.996 | 3.139 |
| write | 0.000 | 0.995 |
| 收到 WS 更新至两腿开始写单 | 14.993 | 17.432 |

收到 WS 更新至进入审核的 P95 为 1.001ms。完整日志保存在工作树下的 `output/wp4-r2-all.log`。

## 上一轮验证记录

两个目录共 170 个 Python 文件通过 `py_compile`。`git diff --check` 通过。六组定向测试汇总为 `362 passed, 65 subtests passed in 44.07s`。

随后使用指定的 `pytest_cache_wp4` 和 `pytest_tmp_wp4` 对 `tools/crossex_exec/tests`、`tools/fill_sim/tests` 运行全量验收，进程退出码为 0。

```text
1856 passed, 1653 subtests passed in 335.81s (0:05:35)
```

全量测试中的本地延迟样本如下，单位为毫秒。

| 阶段 | P50 | P95 |
|---|---:|---:|
| review | 6.535 | 8.678 |
| risk | 5.999 | 7.107 |
| SENT | 1.001 | 1.083 |
| release_check | 3.843 | 5.002 |
| write | 0.000 | 1.000 |
| 收到 WS 更新至两腿开始写单 | 16.750 | 20.994 |

收到 WS 更新至进入审核的 P95 为 0.998 毫秒。write 测量放行至两腿触发传输层写入钩子的时间。交易所响应和成交回报在此区间之外。
