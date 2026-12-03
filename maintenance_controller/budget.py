"""维护批次的双约束预算。

题目要求“副本下限和队列积压要求不能互相覆盖”。这里的实现把两条约束
作为**两个独立账本**分别计算“本批最多能加几个节点”：

- 约束 A（副本下限，硬安全）：
  ``总副本数 - 已占用预算节点数(有效许可 ∪ 故障) - 本批新增 >= min_replicas``。
  注意 GRANTED（许可已发、迟迟未停）节点与 FAILED 节点都计入已占用，
  即使前者此刻仍在满额服务。

- 约束 B（队列积压，容量/SLO）：
  用与模拟器相同的状态机对未来 ``projection_horizon`` 个 tick 做队列流体
  投影（含已发许可节点的摘流/恢复时间表与本批候选），要求投影峰值积压
  ``<= max_backlog``。

最终准入数 ``admitted = min(请求数, k_floor, k_backlog)``，即两条约束是
合取关系；判定明细（各自余量、投影曲线、逐 k 峰值）全部进入决策 trace，
任何一条失败都不会被另一条“看起来还行”掩盖。
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field, replace
from typing import Any, Dict, List, Optional, Sequence, Tuple

from .config import ControllerConfig
from .model import ClusterState, NodeState, advance_node


@dataclass
class BudgetVerdict:
    """对一个候选批次的双约束判定结果。"""

    group: str
    requested: List[str]
    admitted_count: int
    k_floor: int
    k_backlog: int
    floor_ok_for_requested: bool
    backlog_ok_for_requested: bool
    floor_detail: Dict[str, Any] = field(default_factory=dict)
    backlog_detail: Dict[str, Any] = field(default_factory=dict)

    @property
    def admitted(self) -> List[str]:
        return self.requested[: self.admitted_count]

    @property
    def rejected(self) -> List[str]:
        return self.requested[self.admitted_count :]

    @property
    def both_ok(self) -> bool:
        return self.floor_ok_for_requested and self.backlog_ok_for_requested


class BudgetPlanner:
    """无状态（除配置外）的预算计算器；控制器每个调度 tick 调用。"""

    def __init__(self, cfg: ControllerConfig):
        self.cfg = cfg

    # ---- 约束 A：副本下限 ----------------------------------------------

    def floor_headroom(self, state: ClusterState, group: str) -> Tuple[int, Dict[str, Any]]:
        g = state.groups[group]
        group_nodes = state.nodes_of_group(group)
        total = len(group_nodes)
        consumed = sorted(state.consumed_budget_nodes(group))
        consumed_granted = sorted(state.active_grant_nodes(group))
        consumed_failed = sorted(state.failed_nodes(group))
        # 还能新承诺多少个节点，才会把“剩余服务副本”压到 min_replicas。
        k_max = max(0, total - len(consumed) - g.min_replicas)
        detail = {
            "total_replicas": total,
            "min_replicas": g.min_replicas,
            "consumed_nodes": consumed,
            "consumed_by_grant": consumed_granted,
            "consumed_by_failure": consumed_failed,
            "remaining_before_batch": total - len(consumed),
            "k_max_by_floor": k_max,
        }
        return k_max, detail

    # ---- 约束 B：队列积压投影 -------------------------------------------

    def project_peak_backlog(
        self,
        state: ClusterState,
        group: str,
        extra_node_ids: Sequence[str],
        now: int,
    ) -> Tuple[float, List[Dict[str, Any]]]:
        """投影 ``now+1 .. now+H`` 的队列积压峰值。

        做法：深拷贝本组节点，把 ``extra_node_ids`` 置为“本 tick 刚发许可”
        的 GRANTED，然后逐 tick 用与模拟器相同的 ``advance_node`` 推进，
        按流体队列递推 ``q <- max(0, q + λ·dt - μ)``。投影刻意不扣超时
        失败（真实超时会把请求移出队列），因此峰值是偏保守的上界。
        """
        clones = {
            nid: replace(node)
            for nid, node in state.nodes.items()
            if node.group == group
        }
        for nid in extra_node_ids:
            cn = clones[nid]
            cn.state = NodeState.GRANTED
            cn.entered_at = now
            cn.grant_id = f"proj-{nid}"

        q = float(state.queues[group].backlog)
        lam = float(state.arrival_rates.get(group, 0.0))
        dt = 1.0
        peak = q
        path: List[Dict[str, Any]] = []
        for tt in range(now + 1, now + self.cfg.projection_horizon + 1):
            mu = 0.0
            for cn in clones.values():
                advance_node(cn, tt)
                mu += cn.capacity_at(tt)
            q = max(0.0, q + lam * dt - mu * dt)
            peak = max(peak, q)
            path.append({"t": tt, "mu": round(mu, 1), "q": round(q, 1)})
        return peak, path

    def backlog_headroom(
        self, state: ClusterState, group: str, candidates: Sequence[str], now: int
    ) -> Tuple[int, Dict[str, Any]]:
        """返回按队列积压约束最多可准入的前缀长度 ``k_backlog`` 及明细。"""
        q_now = float(state.queues[group].backlog)
        cap = self.cfg.max_backlog
        peaks: List[float] = []
        k_backlog = 0
        projection_path: List[Dict[str, Any]] = []
        for k in range(0, len(candidates) + 1):
            peak, path = self.project_peak_backlog(state, group, candidates[:k], now)
            peaks.append(round(peak, 1))
            if k == len(candidates):
                projection_path = path
            # 每多加一个节点，未来容量只减不增，峰值单调不降。
            if peak <= cap:
                k_backlog = k
            else:
                break
        detail = {
            "q_now": round(q_now, 1),
            "max_backlog": cap,
            "peak_by_prefix_k": peaks,
            "k_max_by_backlog": k_backlog,
            "projection_horizon": self.cfg.projection_horizon,
            "projection_path": projection_path,
        }
        return k_backlog, detail

    # ---- 双约束合取判定 -------------------------------------------------

    def evaluate(
        self,
        state: ClusterState,
        group: str,
        requested: Sequence[str],
        now: int,
    ) -> BudgetVerdict:
        requested = list(requested)
        k_floor, floor_detail = self.floor_headroom(state, group)
        k_backlog, backlog_detail = self.backlog_headroom(
            state, group, requested, now
        )

        floor_ok = len(requested) <= k_floor
        backlog_ok = (
            len(requested) <= k_backlog
            and backlog_detail["peak_by_prefix_k"]
            and backlog_detail["peak_by_prefix_k"][-1] <= self.cfg.max_backlog
        )
        admitted_count = max(
            0, min(len(requested), k_floor, k_backlog)
        )
        return BudgetVerdict(
            group=group,
            requested=requested,
            admitted_count=admitted_count,
            k_floor=k_floor,
            k_backlog=k_backlog,
            floor_ok_for_requested=floor_ok,
            backlog_ok_for_requested=backlog_ok,
            floor_detail=floor_detail,
            backlog_detail=backlog_detail,
        )

    # ---- 按服务容量调整批次大小（容量策略的请求量启发式） ----------------

    def capacity_sized_count(
        self,
        state: ClusterState,
        group: str,
        now: int,
        policy_max: int,
        slow_factor: float = 1.0,
    ) -> Tuple[int, Dict[str, Any]]:
        """根据“当前实测服务容量 - 到达率 - 安全余量”折算可再移除的实例数。

        这是策略层的**请求量**计算；最终仍要经过 :meth:`evaluate` 的双约束
        硬闸门。返回的数量会被慢化系数缩放（SLOW 档位）。
        """
        mu = state.current_capacity(group, now)
        lam = float(state.arrival_rates.get(group, 0.0))
        avg_cap = sum(n.capacity for n in state.nodes_of_group(group)) / max(
            1, len(state.nodes_of_group(group))
        )
        spare = mu - lam - self.cfg.capacity_safety_margin
        k_cap = int(math.floor(spare / avg_cap)) if avg_cap > 0 else 0
        k_cap = max(0, k_cap)
        k_floor, _ = self.floor_headroom(state, group)
        raw = max(0, min(policy_max, k_cap, k_floor))
        if slow_factor < 1.0 and raw > 0:
            sized = max(1, int(math.floor(raw * slow_factor + 1e-9)))
            # 慢化只缩不增，且不超过原始容量预算。
            sized = min(sized, raw)
        else:
            sized = raw
        detail = {
            "current_capacity": round(mu, 1),
            "arrival_rate": lam,
            "safety_margin": self.cfg.capacity_safety_margin,
            "spare_capacity": round(spare, 1),
            "avg_instance_capacity": avg_cap,
            "k_capacity": k_cap,
            "k_floor": k_floor,
            "raw_size": raw,
            "slow_factor": slow_factor,
            "sized_size": sized,
        }
        return sized, detail
