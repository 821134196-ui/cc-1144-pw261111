"""两种批次调度策略。

- :class:`FixedBatchPolicy`：基线。无论集群当前容量、积压或实际失败率如何，
  每个固定间隔请求固定数量的节点。它仍然经过控制器的双约束硬闸门
  （闸门会裁剪/拒绝），但自身没有失败率反馈，也不按容量改批大小。

- :class:`CapacityAwarePolicy`：先按当前实测服务容量与副本余量计算本批
  期望数量，再叠加控制器的失败率档位：NORMAL 用容量折算值；SLOW 减半并
  拉长间隔；WITHDRAW 请求 0（撤回下一批，召回动作由控制器执行）。

两种策略共享同一个 :class:`~maintenance_controller.budget.BudgetPlanner`
硬约束与同一套状态/事件，保证对比只反映“调度策略”本身的差异。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import List, Protocol, Sequence

from .budget import BudgetPlanner
from .config import ControllerConfig
from .model import AdaptMode, ClusterState


@dataclass
class Plan:
    """策略在某个调度 tick 给出的计划。"""

    requested: List[str]
    interval: int                 # 到下一次计划评估的 tick 数
    reason: str
    sizing_detail: dict | None = None


class BatchPolicy(Protocol):
    name: str
    adaptive: bool

    def plan(
        self,
        state: ClusterState,
        group: str,
        candidates: Sequence[str],
        now: int,
        mode: AdaptMode,
        planner: BudgetPlanner,
        cfg: ControllerConfig,
    ) -> Plan: ...


class FixedBatchPolicy:
    """固定批次 + 固定节奏（不看失败率、不看实时容量）。"""

    name = "fixed"
    adaptive = False

    def __init__(self, batch_size: int = 2, interval: int = 12):
        self.batch_size = batch_size
        self.interval = interval

    def plan(
        self,
        state: ClusterState,
        group: str,
        candidates: Sequence[str],
        now: int,
        mode: AdaptMode,
        planner: BudgetPlanner,
        cfg: ControllerConfig,
    ) -> Plan:
        requested = list(candidates[: self.batch_size])
        return Plan(
            requested=requested,
            interval=self.interval,
            reason=f"fixed_batch_size={self.batch_size},interval={self.interval}",
            sizing_detail={
                "policy": "fixed",
                "batch_size": self.batch_size,
                "candidate_pool": list(candidates),
            },
        )


class CapacityAwarePolicy:
    """按服务容量调整批次，并接收失败率反馈档位。"""

    name = "capacity"
    adaptive = True

    def __init__(
        self,
        max_batch: int = 3,
        base_interval: int = 6,
        slow_size_factor: float = 0.5,
        slow_interval_factor: float = 2.0,
        withdraw_interval: int = 2,
    ):
        self.max_batch = max_batch
        self.base_interval = base_interval
        self.slow_size_factor = slow_size_factor
        self.slow_interval_factor = slow_interval_factor
        self.withdraw_interval = withdraw_interval

    def plan(
        self,
        state: ClusterState,
        group: str,
        candidates: Sequence[str],
        now: int,
        mode: AdaptMode,
        planner: BudgetPlanner,
        cfg: ControllerConfig,
    ) -> Plan:
        if mode is AdaptMode.WITHDRAW:
            return Plan(
                requested=[],
                interval=self.withdraw_interval,
                reason="withdraw: critical failure rate, next batch withheld",
                sizing_detail={"mode": mode.value, "candidate_pool": list(candidates)},
            )

        slow_factor = self.slow_size_factor if mode is AdaptMode.SLOW else 1.0
        sized, detail = planner.capacity_sized_count(
            state,
            group,
            now,
            policy_max=self.max_batch,
            slow_factor=slow_factor,
        )
        requested = list(candidates[:sized])

        if mode is AdaptMode.SLOW:
            interval = int(self.base_interval * self.slow_interval_factor)
            reason = (
                f"slow: failure rate elevated, size {detail['raw_size']}->"
                f"{sized}, interval->{interval}"
            )
        else:
            interval = self.base_interval
            reason = f"capacity-sized: {sized} of {len(candidates)} candidates"
        detail["mode"] = mode.value
        return Plan(requested=requested, interval=interval, reason=reason,
                    sizing_detail=detail)


def build_policy(name: str, cfg: ControllerConfig) -> BatchPolicy:
    if name == "fixed":
        return FixedBatchPolicy(
            batch_size=cfg.fixed_batch_size, interval=cfg.fixed_interval
        )
    if name == "capacity":
        return CapacityAwarePolicy(
            max_batch=cfg.capacity_max_batch,
            base_interval=cfg.capacity_interval,
            slow_size_factor=cfg.slow_size_factor,
            slow_interval_factor=cfg.slow_interval_factor,
            withdraw_interval=cfg.withdraw_interval,
        )
    raise ValueError(f"unknown policy: {name!r} (expected 'fixed' or 'capacity')")
