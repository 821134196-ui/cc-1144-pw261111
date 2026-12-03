"""节点维护控制器（Node Maintenance Controller）。

纯标准库实现，包含：

- ``model``      集群/节点/回执/指标等状态模型
- ``config``     场景与控制器参数（确定性脚本）
- ``budget``     副本下限 + 队列积压双约束预算（两条约束独立判定、互不覆盖）
- ``policies``   固定批次策略 vs 按服务容量调整策略
- ``controller`` 维护控制器：许可发放、回执纪元围栏、失败率反馈（减慢/撤回）
- ``simulator``  节点生命周期 + 流量/队列/故障模拟器（种子可复跑）
- ``runner``     单策略/双策略运行器与指标汇总
- ``report``     CSV / JSON / Markdown / SVG 对比报告
- ``demo``       命令行入口：``python -m maintenance_controller.demo``

所有时间均为整数 tick（1 tick = 1 秒），不使用墙钟时间，相同种子结果逐字节可复现。
"""

__version__ = "1.0.0"

from .model import (
    AdaptMode,
    ClusterState,
    Grant,
    Node,
    NodeState,
    Receipt,
    ReplicaGroup,
)
from .config import ControllerConfig, Scenario, NodeSpec, EventSpec, default_scenario
from .controller import MaintenanceController
from .runner import RunResult, run_policy, run_both

__all__ = [
    "__version__",
    "AdaptMode",
    "ClusterState",
    "Grant",
    "Node",
    "NodeState",
    "Receipt",
    "ReplicaGroup",
    "ControllerConfig",
    "Scenario",
    "NodeSpec",
    "EventSpec",
    "default_scenario",
    "MaintenanceController",
    "RunResult",
    "run_policy",
    "run_both",
]
