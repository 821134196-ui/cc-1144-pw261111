# 节点维护控制器（Node Maintenance Controller）

一次硬件维护要把**同一个副本组**里的数个实例轮流挪走。控制器必须同时满足两条
互不覆盖的硬要求——**副本下限**与**队列积压**——还要处理三类真实调度意外：

1. 许可已发、节点却迟迟没停（GRANTED 挂起），它仍然占用预算；
2. 一批节点进入维护期间，同组另一个节点故障；
3. 故障/维护扰动之后，网络里送来**上一轮（旧 epoch）的恢复回执**，必须被围栏拒绝。

控制器根据**实测请求失败率**在 `NORMAL / SLOW / WITHDRAW` 三档间切换（带阈值
与驻留去抖），并与一个**固定批次策略**在完全相同的脚本场景和随机流下对比，
展示“固定批次”与“按服务容量调整”的差别。

整个项目 **Python 标准库零第三方依赖**，离散 tick 确定性仿真（1 tick = 1 秒，
无墙钟），状态、调度决策、节点模拟器都可以在本地一键复跑。

---

## 1. 一分钟复跑

要求：Python 3.10+（开发验证环境为 Python 3.11.2），无需 `pip install`。

```bash
# 方式一：一键脚本（先跑 21 个 unittest，再跑双策略演示并生成报告）
bash run_demo.sh

# 方式二：只跑演示
python3 -m maintenance_controller.demo

# 换种子 / 时长 / 输出目录 / 单策略（参数会透传给 demo）
python3 -m maintenance_controller.demo --seed 42 --horizon 240 --out out_run
python3 -m maintenance_controller.demo --policy capacity

# 只跑测试
python3 -m unittest discover -s tests -v
```

默认产物写入 `output/`：

| 路径 | 内容 |
|---|---|
| `output/report.html` | 浏览器打开的对比报告：指标瓦片 + 内嵌四联 SVG 图 + 指标表 + 事件时间线 |
| `output/comparison.svg` | 无依赖手写 SVG 四联图（失败率 / 积压 / 容量与到达率 / 完工数） |
| `output/comparison.md` | 同内容的 Markdown 报告 |
| `output/comparison.json` | 两策略全部汇总指标、配置、场景元数据 |
| `output/fixed/ticks.csv`、`output/capacity/ticks.csv` | 逐 tick：到达/服务/超时/拒绝/杀死、队列、μ、失败率窗口、各状态节点数、地板余量 |
| `output/fixed/decisions.jsonl`、`output/capacity/decisions.jsonl` | 调度全过程：campaign、每次计划、预算判定明细、发许可、模式切换、撤回/召回、回执接受/拒绝 |
| `output/fixed/summary.json`、`output/capacity/summary.json` | 单策略汇总 |

退出码：测试失败或运行中出现副本下限违约时进程返回非 0（demo 自检 `floor_violation_ticks`），可直接接 CI。

---

## 2. 目录与模块地图

```
maintenance_controller/
  config.py       # ControllerConfig（阈值/窗口/上限）、NodeSpec、EventSpec、Scenario、default_scenario
  model.py        # Node/NodeState 状态机、ClusterState/GroupQueue/Receipt、advance_node() 纯状态转移
  budget.py       # BudgetPlanner：约束 A 副本下限 + 约束 B 积压投影，合取准入；容量折算
  policies.py     # BatchPolicy 协议；FixedBatchPolicy（固定 2 个/12 tick）与 CapacityAwarePolicy
  controller.py    # MaintenanceController：节拍、预算闸门、发许可、失败率 FSM、撤回召回、回执围栏
  simulator.py    # NodeSimulator：Knuth 泊松到达、FIFO 队列/超时/硬上限、节点推进、故障/旧回执注入
  runner.py       # run_policy / run_both：确定性主循环、ticks 快照、指标汇总
  report.py       # CSV/JSONL/JSON/Markdown/HTML/SVG 全部产物生成
  demo.py         # CLI 入口
tests/            # 21 个 unittest：预算双约束、回执围栏、端到端场景、确定性、CLI 产物
run_demo.sh       # 测试 + 演示一键脚本
requirements.txt  # 仅说明“标准库即可”，无第三方依赖
```

主循环每个 tick 的固定顺序（`runner.py`）：

```
脚本事件注入（维护开始/流量变更/节点故障/旧回执）
  → advance_nodes() 推进所有节点状态机，产生当前轮恢复回执
  → 回执投递控制器（epoch/grant 围栏）
  → step_traffic() 泊松到达 → 硬上限拒绝 →  deadline 超时 → FIFO 服务 → 故障杀死
  → controller.on_tick() 失败率反馈 → 策略出计划 → BudgetPlanner 双约束判定 → 发许可/阻断/撤回
  → 写 tick 快照
```

---

## 3. 核心机制

### 3.1 节点状态机：GRANTED 也占预算

```
UP ──grant──▶ GRANTED ──stop_delay──▶ DRAINING ──drain_ticks──▶ DOWN
                  │  (仍按系数 1 满额服务)   (容量线性降到 0)     (硬件维护, 容量 0)
                  │                                              │
                  │  WITHDRAW 可安全召回(仅 GRANTED)              ▼
                  └──revoke──▶ UP                          RECOVERING (容量线性回升)
                                                               │ recover_ticks
                                                               ▼
                                                              UP ── emit Receipt(epoch, grant_id)

UP ──node_failure──▶ FAILED ──repair_at──▶ UP（故障节点同样计入预算占用）
```

关键语义：**`GRANTED` 表示许可已生效但停机动作还没开始**——节点此刻仍在满额服务，
但在预算账本里与 `DRAINING/DOWN`、`FAILED` 一样属于“已占用副本”。默认场景中
`n2` 的 `stop_delay=24`（t=10 拿许可，t=34 才开始摘流），它在 t=10–t=25 一直
挂在 GRANTED，是“收到许可迟迟没停也算占用预算”的活体证据。

状态转移是 `model.advance_node(node, t)` 纯函数，**模拟器和预算投影共用同一套
状态机**，因此“投影里未来会发生什么”与“仿真里实际发生什么”口径一致。

### 3.2 双约束预算：两个独立账本，合取准入，互不覆盖

每个候选批次都经过 `BudgetPlanner.evaluate()`（控制器唯一准入咽喉）：

- **约束 A — 副本下限（硬安全）**

  ```
  k_floor = max(0, 总副本数 − |有效许可节点(active_grant) ∪ 故障节点(failed)| − min_replicas)
  ```

  准入还要求 `本批新增 ≤ k_floor`。trace 的 `floor_detail` 列出每个被占用节点
  及其来源（`consumed_by_grant` / `consumed_by_failure`）。

- **约束 B — 队列积压（容量/SLO）**

  从当前真实队列 `q` 出发，把候选前缀 `k=0..|requested|` 分别克隆进投影，用同一
  状态机推进 `projection_horizon=12` tick，按流体递推
  `q ← max(0, q + λ·dt − μ(k)·dt)` 求峰值，要求 `peak ≤ max_backlog=520`。
  随 `k` 增大未来容量只减不增、峰值单调不降，因此用前缀搜索得到 `k_backlog`。
  投影**刻意不扣 deadline 超时丢弃**（真实超时会把请求移出队列），所以它是偏
  保守的上界——例如 t=22 固定批次投影峰值 2143，而实际峰值 946。

- **合取**：`admitted = requested[:min(|requested|, k_floor, k_backlog)]`。
  判定记录同时给出 `floor_ok_for_requested` 与 `backlog_ok_for_requested` 两个
  独立布尔值、`k_floor/k_backlog`、投影曲线和逐 k 峰值。任一约束失败都不会被
  另一条掩盖；整批拒绝时 `reason` 同时携带两个约束的明细（见 t=22 记录）。

测试 `tests/test_budget.py` 分别构造了“下限单独阻断”“积压单独阻断”“两者同时
阻断”和“前缀裁剪”四种情形。

### 3.3 旧回执的 epoch 围栏

每张许可带 `epoch`（维护轮次）与唯一 `grant_id`（如 `e1-g2-n2`）；节点恢复时
回执携带它当前的 `(epoch, grant_id)`。控制器 `handle_receipt` 按顺序校验：

1. `epoch` 必须等于当前 campaign epoch（**t=26 注入的 epoch=0
   `round0-grant-n2` 在此被拒，原因 `epoch_mismatch`**）；
2. `grant_id` 必须在本控制器发过的许可表中；
3. 对应许可/节点状态必须仍是“等待恢复完成”（已完成或已撤回的许可回执按
   `grant_completed/revoked`、`grant_mismatch` 幂等拒绝）。

被拒回执只计数、不改任何节点状态。`tests/test_fence.py` 覆盖旧轮回执、重复回执、
错误 grant_id、真实两轮序列四种情况；端到端测试断言两种策略都恰好在 t=26 拒绝
n2 的 epoch=0 回执各一次。

### 3.4 实测失败率反馈 FSM：SLOW 还是 WITHDRAW

反馈信号是**最近 6 tick 窗口内的真实请求失败率**
（`失败 = deadline 超时 + 硬上限拒绝 + 故障当场杀死`，来自 `tick_records`），
不是预估容量：

| 档位 | 进入条件（需连续 `dwell_ticks=4` 个 tick 满足，去抖） | 行为 |
|---|---|---|
| `NORMAL` | `fr < warn_fr=0.05`（恢复需 `fr ≤ release_fr=0.02` 并驻留） | 策略正常出批 |
| `SLOW` | `fr ≥ 0.05` 驻留 4 tick | 批次大小 ×0.5（至少 1），节拍间隔 6→12 |
| `WITHDRAW` | `fr ≥ critical_fr=0.12` 驻留 4 tick | 下一批请求 0、间隔 2；**只召回仍处于 GRANTED 的许可**（安全：DRAINING/DOWN 中的节点已在停机，绝不强行拉起），召回节点 GRANTED→UP 并释放预算 |

固定策略 `FixedBatchPolicy` 不读反馈、永远每 12 tick 申请 2 个节点（但它的批次
仍必须过同一套双约束闸门）；容量策略 `CapacityAwarePolicy` 的请求量由
`k_capacity = floor((当前实测 μ − 当前 λ − safety_margin=20) / 实例均容量)`
与 `k_floor`、`max_batch=3` 取 min 得到，再受 SLOW 缩放。**策略层只决定“想要
多少”，硬闸门永远在 `BudgetPlanner`。**

### 3.5 确定性与可复跑

- 时间全部是整数 tick；没有 `time.sleep`、墙钟、随机种子以外的不确定性。
- 唯一随机源是 `random.Random(seed)` 的 Knuth 泊松抽样，**每个 tick 每组只抽
  一次**，且两种策略各自用同一 `scenario.seed` 新建同构 RNG、事件脚本完全共享，
  所以两策略看到的逐 tick 到达流量完全相同（测试断言总到达均为 121,050）。
- 脚本事件时刻、节点各阶段时长全部由 `default_scenario` / `NodeSpec` 表给定。
- 测试固化：同 seed 两次运行的 `ticks`、`decisions`、`metrics` 逐字节级相等；
  不同 seed 只改变泊松流量，脚本事件（发许可/拒旧回执）时刻不变。

---

## 4. 默认场景与实测对比（seed=20261204, horizon=200）

场景 `maintenance-shock-demo`：单副本组 `rg-api`，`min_replicas=4`，8 个
容量 100 的节点 n1–n8；维护目标 n1–n5。

| t | 事件 |
|---:|---|
| 10 | campaign 开始（epoch=1），目标 n1…n5；两策略首批都发出 n1、n2 许可（n2 `stop_delay=24`） |
| 14 | 到达率 520 → **760 req/s**（超过当时可用容量的安全范围） |
| 18 | **n7 故障**，40 tick 后修复，当场杀死 12 个在途请求 |
| 22 | 固定策略申请 [n3,n4]：下限侧 `k_floor=1`（n1/n2 有效许可 + n7 故障已占 3）、积压侧投影 `k_backlog=0`（峰值 2143 > 520）→ **整批拒绝，两条理由同时入 trace** |
| 23 | 容量策略实测窗口失败率 6.6% → **NORMAL→SLOW** |
| 25 | 失败率 12.3% → **SLOW→WITHDRAW**；召回仍为 GRANTED 的 **n2**（t=34 才会摘流，召回安全） |
| 26 | 注入 n2 的**上一轮 epoch=0 恢复回执** → 两策略均以 `epoch_mismatch` 拒绝 |
| 34/46/58 | 固定策略三次再申请 [n3,n4]，均被积压投影闸门拒绝（投影峰值 2658 / 2052 / 718） |
| 58 | n7 修复回到 UP |
| 65 | 容量策略窗口失败率回落至 0% → WITHDRAW→NORMAL |
| 66 | 到达率回落 600；容量策略重新给 n2 发许可（新 grant，正常完成） |
| 70/82 | 固定策略在队列压力缓解后发放 n3,n4 / n5 |
| 128 / 102 | 容量策略 / 固定策略 5 个目标全部拿到当前轮回执、维护完成 |

最终指标（取自本次 `output/comparison.json`，可由上面的命令原样复现）：

| 指标 | 固定批次 fixed | 按容量调整 capacity |
|---|---:|---:|
| 总到达请求（两策略相同） | 121,050 | 121,050 |
| **实际失败请求数** | **3,976** | **2,426（↓39%，为固定的 61%）** |
| 全程失败率 | 3.28% | 2.00% |
| 6-tick 窗口失败率峰值 | 21.24% | 18.76% |
| 窗口失败率均值 | 2.65% | 1.62% |
| 积压峰值（请求） | 946 | 893 |
| 副本下限违约 tick | **0**（最小余量 1） | **0**（最小余量 1） |
| 双约束闸门整批拒绝 | 4（均含独立双理由） | 0（请求量在策略层已按容量收敛） |
| SLOW / WITHDRAW 进入 | 0 / 0 | 1 / 1 |
| 许可召回 | 0 | 1（n2） |
| 发许可 / 接受当前轮回执 / 拒绝旧回执 | 5 / 5 / 1 | 6 / 5 / 1 |
| 全部完成时刻 | **t=102（更快）** | t=128 |

**如何解读这个对比**：固定批次机械地每 12 tick 挪 2 个节点，在 t=22 的冲击
窗口被双约束闸门挡住 4 次、只能等压力消退后批量推进，整体完工更早（t=102），
但冲击期间没有任何反馈保护，失败请求多出 1,550 个。容量策略先用容量折算把
请求量压到安全范围，再在实测失败率越线时 SLOW、危急时 WITHDRAW 并召回挂起的
n2，等于在最危险的窗口把 100 容量留在服务面；代价是完工晚 26 tick，换来
失败请求下降 39%、峰值失败率与积压峰值均更低。这正是“固定批次 vs 按服务
容量调整”在同一场景、同一随机流上的可复现差异。

**关于 `max_backlog=520` 与 43 个超限 tick 的口径**：520 是**准入投影上限**
（决定“这一批能不能加节点”），同时也是图中阈值线和汇总里的实际积压对照线。
本场景的脚本冲击（流量 520→760 的跳变叠加 n7 故障与 n1/n2 摘流）本身就让
集群在 t=19–61 处于“到达 > 可用容量”的真实过载，两策略的实际队列都一度超过
520（峰值 946/893）——这正是失败率信号与反馈回路要应对的扰动，而非准入闸门
失效：闸门在每个危险批次上都给出了保守投影并阻断/收缩（固定 4 次阻断；容量
策略在 t=16 起的计划请求量即为 0，t=25 直接撤回并召回）。控制器的硬保证是
**绝不在保守投影显示积压上限会被突破时新增维护节点，且副本下限全程零违约**；
外生冲击造成的瞬时积压则由超时/失败计数和 SLOW/WITHDRAW 回路抑制。

---

## 5. 测试

```bash
python3 -m unittest discover -s tests -v
```

21 个用例分四组：

- `tests/test_budget.py`（5）：GRANTED+FAILED 共同占用下限；k 前缀搜索；
  积压单独阻断；合取判定双理由；容量折算与 SLOW 缩放。
- `tests/test_fence.py`（4）：epoch=0 旧回执拒绝且状态不变；当前回执接受与
  重复幂等；错误 grant_id；真实两轮序列。
- `tests/test_scenario.py`（10）：端到端事件序列与时刻（t=23 slow / t=25
  withdraw+召回 n2 / t=26 旧回执）；双策略指标对比与完工先后；相同负载；
  每个发许可都有对应通过的预算判定；同 seed 逐 trace 一致；不同 seed 事件
  时刻不变；过载有超时失败、健康集群零失败。
- `tests/test_cli_report.py`（2）：`demo.main` 在临时目录跑全量产物并校验
  SVG 合法 XML/配色、Markdown 内容、comparison.json、jsonl 每行合法；
  单策略模式只写 run 产物。

---

## 6. 自定义场景与编程接口

```python
from maintenance_controller.config import Scenario, ReplicaGroup, NodeSpec, EventSpec
from maintenance_controller.runner import run_policy, run_both

scenario = Scenario(
    name="my-drill", seed=1, horizon=300, primary_group="rg-api",
    groups=[ReplicaGroup(name="rg-api", min_replicas=4)],
    nodes=[NodeSpec(id=f"n{i}", group="rg-api", capacity=100,
                    stop_delay=1, drain_ticks=3, maint_ticks=12, recover_ticks=4)
           for i in range(8)],
    initial_arrival={"rg-api": 520.0},
    maintenance_targets=["n1", "n2", "n3"],
    events=[
        EventSpec(t=10, kind="campaign_start", epoch=1, targets=["n1", "n2", "n3"]),
        EventSpec(t=20, kind="node_failure", node="n7", repair_after=40, kill_inflight=12),
        EventSpec(t=26, kind="stale_receipt", node="n2", epoch=0,
                  grant_id="round0-grant-n2", receipt_seq=99),
    ],
)

result = run_policy("capacity", scenario=scenario)   # 或 "fixed"
print(result.metrics)
for d in result.decisions:        # 完整调度 trace
    ...
# 同场景双策略对比（各自独立 RNG，负载一致）
both = run_both(scenario=scenario, seed=1)
```

可调阈值集中在 `config.ControllerConfig`（frozen dataclass）：失败率阈值
`warn_fr/critical_fr/release_fr`、`dwell_ticks`、`fr_window`、
`max_backlog`、`projection_horizon`、`request_deadline`、`hard_queue_cap`、
`capacity_safety_margin`、两策略批次/间隔参数等；CLI 目前暴露 `--seed/--horizon/
--out/--policy/--no-report`。

## 7. 设计边界

- 仿真为**控制策略验证**用途的离散流体/队列模型：请求按泊松到达、FIFO 服务、
  deadline 超时与整批在途杀死；节点容量按线性系数摘流/恢复。它不模拟网络分区、
  调度器抢占或真实硬件日志，但状态机、预算账本、围栏与反馈逻辑都是真实控制器
  可直接映射的决策结构（`decisions.jsonl` 即审计日志格式）。
- 所有数值产物由本仓库代码在固定 seed 下生成；修改任何阈值或脚本后，重跑
  `bash run_demo.sh` 即可刷新全部报告与测试断言。
