"""核心状态模型：节点、副本组、队列、维护许可、恢复回执。

设计要点
--------
1. 节点状态机覆盖维护全生命周期：
   ``UP -> GRANTED(已发许可,可能迟迟不停) -> DRAINING(优雅摘流) -> DOWN(硬件维护)
   -> RECOVERING(重启/重新注册) -> UP``；
   非计划故障进入 ``FAILED``，由模拟器按脚本修复。
2. ``GRANTED`` 节点虽然仍在满额服务，但**已经占用维护预算**（许可不可凭空撤销），
   预算计算把所有持有有效许可的节点计入已承诺移除量。
3. 恢复回执带 ``epoch``（维护轮次/代际）与 ``grant_id``，控制器据此做围栏，
   上一轮的迟到回执不会被当成当前轮次的恢复确认。
"""

from __future__ import annotations

import enum
from collections import deque
from dataclasses import dataclass, field
from typing import Deque, Dict, List, Optional, Set, Tuple


class NodeState(str, enum.Enum):
    """节点在维护/故障生命周期中的状态。"""

    UP = "up"                # 健康、满额服务（无维护许可）
    GRANTED = "granted"      # 已收到维护许可，尚未开始停机；仍满额服务，但预算已占用
    DRAINING = "draining"    # 正在优雅摘流，容量线性下降
    DOWN = "down"            # 已停机，处于硬件维护窗口，容量为 0
    RECOVERING = "recovering"  # 维护完成、重启/重新注册，容量线性恢复
    FAILED = "failed"        # 非计划故障，容量为 0


# 持有有效维护许可、最终必然被移除（或正在移除）的状态。
COMMITTED_STATES: Set[NodeState] = {
    NodeState.GRANTED,
    NodeState.DRAINING,
    NodeState.DOWN,
    NodeState.RECOVERING,
}


class AdaptMode(str, enum.Enum):
    """基于实际请求失败率的自适应档位。"""

    NORMAL = "normal"      # 正常按容量预算发批
    SLOW = "slow"          # 失败率偏高：减慢（缩小批次、拉长间隔）
    WITHDRAW = "withdraw"  # 失败率危急：撤回下一批，并召回尚未停机的许可


@dataclass
class ReplicaGroup:
    """一个副本组（例如 rg-api）。

    ``min_replicas`` 是副本下限：任何时刻（把已承诺移除与故障节点都计入后）
    仍在服务的副本数不得低于它。这是**硬安全约束 A**。
    """

    name: str
    min_replicas: int


@dataclass
class Node:
    """一个物理/虚拟节点，承载该副本组上的一个实例。"""

    id: str
    group: str
    capacity: float = 100.0          # 该实例满额服务能力（请求/秒）
    state: NodeState = NodeState.UP
    # 当前（或最近一次）维护许可
    grant_id: Optional[str] = None
    epoch: int = 0
    entered_at: int = 0             # 进入当前状态的 tick
    # 维护各阶段时长（tick/秒），由场景脚本逐节点给定，保证可复跑
    stop_delay: int = 1             # 收到许可后迟迟不停的延迟（GRANTED 停留时间）
    drain_ticks: int = 3            # 摘流时长
    maint_ticks: int = 12           # 硬件停机维护时长
    recover_ticks: int = 4         # 恢复（重启+注册）时长
    # 故障修复 ETA（仅 FAILED 使用）
    repair_at: Optional[int] = None

    def capacity_factor(self, now: int) -> float:
        """返回 ``now`` 时刻该节点的容量系数 [0, 1]。"""
        if self.state in (NodeState.UP, NodeState.GRANTED):
            # 已发许可但还没开始摘流：仍按满额服务（预算另行计入承诺量）。
            return 1.0
        if self.state is NodeState.DRAINING:
            if self.drain_ticks <= 0:
                return 0.0
            elapsed = now - self.entered_at
            return max(0.0, min(1.0, 1.0 - elapsed / self.drain_ticks))
        if self.state is NodeState.RECOVERING:
            if self.recover_ticks <= 0:
                return 1.0
            elapsed = now - self.entered_at
            return max(0.0, min(1.0, elapsed / self.recover_ticks))
        # DOWN / FAILED
        return 0.0

    def capacity_at(self, now: int) -> float:
        return self.capacity * self.capacity_factor(now)


@dataclass
class Receipt:
    """节点恢复回执（节点 -> 控制器）。

    正常流程由模拟器在节点恢复 UP 时生成；脚本还会注入一条**上一轮**的
    迟到回执（``epoch=0``）来检验围栏。
    """

    node_id: str
    epoch: int
    grant_id: str
    seq: int
    t: int


@dataclass
class Grant:
    """一张维护许可（一批中的一个节点对应一张）。"""

    grant_id: str
    node_id: str
    group: str
    epoch: int
    issued_at: int
    status: str = "active"          # active | completed | revoked
    closed_at: Optional[int] = None
    close_reason: Optional[str] = None


@dataclass
class GroupQueue:
    """副本组的 FIFO 请求队列（按到达批次记账，便于计算超时失败）。"""

    name: str
    backlog: float = 0.0
    # 每个元素是 [到达 tick, 剩余请求数]；服务从队首消费，超时也从队首判定。
    batches: Deque[List[float]] = field(default_factory=deque)
    total_requests: int = 0
    served_requests: int = 0
    timeout_failures: int = 0
    reject_failures: int = 0
    killed_failures: int = 0

    @property
    def failed_requests(self) -> int:
        return (
            self.timeout_failures
            + self.reject_failures
            + self.killed_failures
        )


@dataclass
class ClusterState:
    """整个集群的可变状态（模拟器与控制器共享，调度过程全部落 trace）。"""

    primary_group: str = "rg-api"
    now: int = 0
    epoch: int = 1
    nodes: Dict[str, Node] = field(default_factory=dict)
    groups: Dict[str, ReplicaGroup] = field(default_factory=dict)
    queues: Dict[str, GroupQueue] = field(default_factory=dict)
    arrival_rates: Dict[str, float] = field(default_factory=dict)
    grants: Dict[str, Grant] = field(default_factory=dict)
    # node_id -> 当前有效 grant_id（一个节点同一时间至多一张有效许可）
    node_grant: Dict[str, str] = field(default_factory=dict)
    # 每个 tick、每个组一条流量记录（控制器据此算窗口失败率，报告据此画曲线）
    tick_records: List[Dict[str, object]] = field(default_factory=list)
    # 模拟器侧的世界事件日志（故障、修复等）
    world_log: List[Dict[str, object]] = field(default_factory=list)

    # ---- 便捷查询 ---------------------------------------------------------

    def nodes_of_group(self, group: str) -> List[Node]:
        return [n for n in self.nodes.values() if n.group == group]

    def active_grant_nodes(self, group: Optional[str] = None) -> Set[str]:
        """持有有效许可的节点集合（GRANTED 迟迟不停也在其中）。"""
        out: Set[str] = set()
        for nid, gid in self.node_grant.items():
            grant = self.grants.get(gid)
            if grant is None or grant.status != "active":
                continue
            if group is not None and grant.group != group:
                continue
            out.add(nid)
        return out

    def failed_nodes(self, group: Optional[str] = None) -> Set[str]:
        return {
            nid
            for nid, n in self.nodes.items()
            if n.state is NodeState.FAILED and (group is None or n.group == group)
        }

    def consumed_budget_nodes(self, group: str) -> Set[str]:
        """已占用维护/可用性预算的节点：有效许可节点 ∪ 故障节点。

        副本下限预算在这一集合之上计算——已许可但未停机的节点与故障节点
        都已经吃掉副本余量。
        """
        return self.active_grant_nodes(group) | self.failed_nodes(group)

    def current_capacity(self, group: str, now: int) -> float:
        return sum(n.capacity_at(now) for n in self.nodes_of_group(group))

    def window_failure_rate(self, group: str, window: int) -> Tuple[float, int, int]:
        """最近 ``window`` 个 tick 的实际请求失败率。

        返回 (失败率, 失败数, 到达数)。失败数包含超时、队列满拒绝、
        节点故障当场杀死的在途请求。
        """
        recs = [r for r in self.tick_records if r.get("group") == group][-window:]
        total = sum(int(r.get("arrivals", 0)) for r in recs)
        failed = sum(int(r.get("failed", 0)) for r in recs)
        if total <= 0:
            return 0.0, failed, total
        return failed / total, failed, total


def advance_node(node: "Node", t: int) -> Optional[str]:
    """把单个节点的生命周期状态机向前推进到 tick ``t``。

    模拟器与预算前瞻投影共用此函数，保证“规划时看到的未来”和“实际发生的”
    用的是同一套计时规则。返回事件标记：

    - ``"recovered"``：维护流程走完、本 tick 回到 UP（应生成恢复回执）；
    - ``"repaired"``：故障修复、回到 UP（非计划，不产生维护回执）；
    - ``None``：状态未发生关键跳转。
    """
    if node.state is NodeState.GRANTED:
        if t - node.entered_at >= node.stop_delay:
            node.state = NodeState.DRAINING
            node.entered_at = t
    elif node.state is NodeState.DRAINING:
        if t - node.entered_at >= node.drain_ticks:
            node.state = NodeState.DOWN
            node.entered_at = t
    elif node.state is NodeState.DOWN:
        if t - node.entered_at >= node.maint_ticks:
            node.state = NodeState.RECOVERING
            node.entered_at = t
    elif node.state is NodeState.RECOVERING:
        if t - node.entered_at >= node.recover_ticks:
            node.state = NodeState.UP
            node.entered_at = t
            return "recovered"
    elif node.state is NodeState.FAILED:
        if node.repair_at is not None and t >= node.repair_at:
            node.state = NodeState.UP
            node.entered_at = t
            node.repair_at = None
            return "repaired"
    return None
