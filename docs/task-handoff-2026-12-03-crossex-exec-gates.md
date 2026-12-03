# CrossEx Phase 2 开仓门禁修复交接

分支为 `codex/crossex-phase2-maker`，修改基线为 `b2a3d43`。本次处理只读审查的五项问题。

| 代码入口 | 已验证的行为 |
| --- | --- |
| `maker.py` 的 `_candidate` | 按配置的 `depth_fraction` 计算深度预算，对冲深度倍数另行检查。回归中 1,010 U 的深度按 1% 得到 10.10 U 预算。 |
| `engine.py` 的 `_check_pair`、`check_release`、`check_send_size` | 发送复核与最终放行各自固定费率和时间。最终放行保留前置定仓，并在收益复核前再次定仓。费率跳升后，两腿仍有足够收益，但深度不足；盯盘订单记录 `release_rejection=size_too_small`、放行阶段的 `SKIP` 和两条 `UNSENT`。 |
| `sizing.py` 的 `size_plan` | 以原始带宽边界筛选深度，再用保护限价折算数量。首档价格 100、带宽 25 bp 时，买入上界为 100.25，卖出下界为 99.75。 |
| `maker.py` 的 `_candidate` 和 `sizing.py` 的 `_smaller_plan` | 买 Maker 降档时检查自身买盘的累计退出量。0.1005 的可退出量按 0.001 步长命中 0.100。 |
| `accounts.py` 的 `_bitget_leverage` | 实例覆盖的 `settings` 读回值只用于当次检查。随后按缓存查询仍得到原适配器确认的杠杆。 |

上述文件均在 `tools/crossex_exec/`。五条回归位于 `tests/test_phase2_hotfix.py`。旧夹具的对冲深度从约 60 U 调到约 80 U，使默认 20% 深度预算能继续验证接近 15 U 的挂单。

## 验收与线上状态

Windows 原生 Python 3.12 离线验证。指定的八份 pytest 文件共 282 项通过，另有 `test_auto_leverage.py`、`test_engine.py`、`test_merge_final_review.py` 共 196 项通过。工作区检查时未列出其他未跟踪产物。

本次验证覆盖模拟交易所、临时 SQLite 数据库和订单日志。线上版本及真实账户行为未经核验。若安排上线，请在独立部署任务中核对执行器版本、运行模式及自然触发的放行日志。
