# 节点维护控制器：固定批次 vs 按服务容量调整

- 场景：`maintenance-shock-demo`；种子 `20261204`； horizon=200 tick
- 复跑：`python3 -m maintenance_controller.demo`（或 `bash run_demo.sh`）
- 所有时间单位为 tick（1 tick = 1 秒）；核心逻辑仅依赖 Python 标准库

## 1. 结论速览

- 两种策略都**没有突破副本下限**（全程最小余量 fixed=1、capacity=1，均 ≥ 0），且都正确拒绝了 t=26 的上一轮旧回执（各 1 次）。
- 容量策略根据**实测失败率**在 t=23 进入 SLOW、t=25 进入 WITHDRAW，撤回下一批并召回仍处于 GRANTED 的 n2；固定策略无反馈回路，n2 按原计划在故障期停机。
- 结果：失败请求 **2426 vs 3976**（容量策略减少 39%）；窗口失败率峰值 18.8% vs 21.2%；容量策略完成全部维护的时刻为 t=128，固定策略为 t=102（固定批次更快完工，但以更高的请求失败为代价）。

## 2. 指标对比

| 指标 | 固定批次 fixed | 按容量调整 capacity | 说明 |
|---|---:|---:|---|
| 总请求数 | 121,050 | 121,050 |  |
| 实际失败请求数 | 3,976 | 2,426 | 容量策略为固定策略的 61%（↓39%） |
| 全程失败率 | 3.28% | 2.00% | 失败请求 / 总到达 |
| 窗口失败率峰值 | 21.24% | 18.76% | 6 tick 窗口失败率最大值 |
| 窗口失败率均值 | 2.65% | 1.62% |  |
| 积压峰值（请求） | 946 | 893 | 队列积压最大值 |
| 超过积压上限的 tick 数 | 43 | 43 | 上限 520 |
| 副本下限最小余量 | 1 | 1 | 全程 `总数-有效许可-故障-min_replicas` 的最小值，≥0 即无下限违约 |
| 发放许可数 | 5 | 6 |  |
| 恢复回执接受数 | 5 | 5 |  |
| 上一轮旧回执拒绝数 | 1 | 1 | epoch 围栏生效 |
| 危急撤回次数 | 0 | 1 |  |
| 减慢(SLOW)进入次数 | 0 | 1 |  |
| 许可召回数 | 0 | 1 | WITHDRAW 时召回尚未停机的 GRANTED 节点 |
| 闸门裁剪批次数 | 0 | 0 |  |
| 闸门整批拒绝次数 | 4 | 0 |  |
| 完成目标节点数 | 5/5 | 5/5 |  |
| 全部完成时间 t | 102s | 128s | 5 个目标全部拿到当前轮恢复回执的时刻 |

## 3. 对比图

![fixed-vs-capacity](comparison.svg)

浏览器打开 [`report.html`](report.html) 可查看内嵌同图与本表；逐 tick 数据见 `fixed/ticks.csv`、`capacity/ticks.csv`，完整调度过程见各自 `decisions.jsonl`。

## 4. 脚本时间线与关键调度过程

| t | 事件 / 调度决策 | 归属 |
|---:|---|---|
| 10 | 维护开始 epoch=1，目标 n1, n2, n3, n4, n5 | 场景脚本（两策略相同） |
| 10 | 发放许可 n1（e1-g1-n1，stop_delay=1） | capacity |
| 10 | 发放许可 n2（e1-g2-n2，stop_delay=24） | capacity |
| 10 | 发放许可 n1（固定批次） | fixed |
| 10 | 发放许可 n2（固定批次） | fixed |
| 14 | 到达率调整为 760 req/s | 场景脚本（两策略相同） |
| 18 | 节点 n7 故障（40s 后修复，当场杀死 12 个在途请求） | 场景脚本（两策略相同） |
| 22 | 固定批次申请 ['n3', 'n4'] 被双约束闸门拒绝：replica_floor(k_floor=1, requested=2) + queue_backlog(k_backlog=0, peak=2143.0, max=520.0) | fixed |
| 23 | 失败率 6.6%，档位 normal → **slow** | capacity |
| 25 | 失败率 12.3%，档位 slow → **withdraw** | capacity |
| 25 | 召回许可 n2（GRANTED→UP，预算释放） | capacity |
| 25 | **撤回下一批**（fr=12.3%）；召回未停机许可：n2 | capacity |
| 26 | 注入上一轮迟到回执：node=n2 epoch=0 grant=round0-grant-n2 | 场景脚本（两策略相同） |
| 26 | 拒绝 n2 的 epoch=0 旧回执（当前 epoch=1） | 两策略均拒绝 |
| 34 | 固定批次申请 ['n3', 'n4'] 被双约束闸门拒绝：queue_backlog(k_backlog=0, peak=2658.0, max=520.0) | fixed |
| 46 | 固定批次申请 ['n3', 'n4'] 被双约束闸门拒绝：queue_backlog(k_backlog=0, peak=2052.0, max=520.0) | fixed |
| 58 | 固定批次申请 ['n3', 'n4'] 被双约束闸门拒绝：queue_backlog(k_backlog=0, peak=718.0, max=520.0) | fixed |
| 65 | 失败率 0.0%，档位 withdraw → **normal** | capacity |
| 66 | 到达率调整为 600 req/s | 场景脚本（两策略相同） |
| 66 | 发放许可 n2（e1-g3-n2，stop_delay=24） | capacity |
| 70 | 发放许可 n3（固定批次） | fixed |
| 70 | 发放许可 n4（固定批次） | fixed |
| 72 | 发放许可 n3（e1-g4-n3，stop_delay=1） | capacity |
| 82 | 发放许可 n5（固定批次） | fixed |
| 90 | 发放许可 n4（e1-g5-n4，stop_delay=1） | capacity |
| 108 | 发放许可 n5（e1-g6-n5，stop_delay=1） | capacity |
| 130 | 到达率调整为 520 req/s | 场景脚本（两策略相同） |

## 5. 双约束预算如何同时生效（不互相覆盖）

每个候选批次都经过 `BudgetPlanner.evaluate`，两条约束**独立计算、合取准入**：

- **约束 A 副本下限**：`总副本数 − 已占用预算节点(有效许可 ∪ FAILED) − 本批新增 ≥ min_replicas(=4)`。已发许可但迟迟未停的 GRANTED 节点（如 n2 在 t=10–t=34）与故障节点 n7 都计入已占用。
- **约束 B 队列积压**：用与模拟器同一套状态机投影未来 12 tick 的队列峰值，要求 `peak_backlog ≤ max_backlog(=520)`。
- 准入数 = `min(请求数, k_floor, k_backlog)`；trace 的 `budget_evaluation` 记录 `k_floor / k_backlog / 两条 ok 标志 / 投影曲线`。例如 fixed 在 t=22 申请 [n3,n4] 时：副本侧只允许 1 个（n1、n2 有效许可 + n7 故障已占 3），积压侧投影峰值 2143 超限允许 0 个，最终整批拒绝——两条约束各自给出了独立理由。

## 6. 复跑与测试

```bash
# 一键：单元测试 + 双策略演示（产物写入 output/）
bash run_demo.sh

# 只跑演示并指定种子/输出目录
python3 -m maintenance_controller.demo --seed 20261204 --out output

# 仅跑某一种策略
python3 -m maintenance_controller.demo --policy capacity

# 单元/场景测试（标准库 unittest，无需安装依赖）
python3 -m unittest discover -s tests -v
```

相同种子下两次运行的 `ticks.csv` 与 `decisions.jsonl` 完全一致（测试 `test_reproducibility` 固化这一点）。
