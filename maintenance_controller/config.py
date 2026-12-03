"""场景与控制器参数。

``default_scenario`` 是题目要求的确定性复跑脚本，时间线（tick=秒）：

- t=10  第一轮维护开始：向 n1、n2 发放许可（固定批次与容量策略首批相同）。
         n1 按正常节奏摘流/停机/恢复；**n2 收到许可后延迟 24 tick 才停机**，
         期间一直是 GRANTED，按需求“已收到许可但迟迟没停也算占用预算”。
- t=14  流量从 520 升到 760 req/s（维护期叠加业务高峰，n1 恰好开始停机）。
- t=18  非维护目标节点 **n7 突发故障**，40 秒后修复（t=58）；当场杀死少量
         在途请求，并在修复前移除 100 req/s 容量与 1 个副本余量。
- t=26  注入一条**上一轮（epoch=0）的 n2 恢复回执**（迟到消息），
         控制器必须按 epoch/grant 围栏拒绝，不能误判当前轮 n2 已恢复。
- t≈27+ 真实超时失败率爬升：容量策略先越过 5% 进入 SLOW（缩小/放慢），
         再越过 12% 进入 WITHDRAW——撤回下一批，并在 n2 仍处于 GRANTED
         （t=34 才该开始摘流）时召回它、立即恢复其容量；固定批次策略没有
         失败率反馈，不召回 n2，n2 按原计划在故障最深阶段停机。
- t=58  n7 修复；t=66 流量回落 600；队列逐步排空后容量策略恢复正常，
         按当时服务容量逐波（通常每波 1 个）完成 n2..n5 的维护。

所有事件都是脚本化、时间确定的；流量抖动使用固定种子的泊松随机数，
且只在模拟器每 tick 调用一次，因此两种策略看到的负载完全一致、可逐字节复跑。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Dict, List, Optional

from .model import ReplicaGroup


@dataclass(frozen=True)
class ControllerConfig:
    """控制器与预算闸门参数（两种策略共用同一套硬约束）。"""

    # 失败率反馈窗口与阈值（带迟滞，避免抖动）
    fr_window: int = 6
    warn_fr: float = 0.05          # >= 5%  -> SLOW
    critical_fr: float = 0.12      # >= 12% -> WITHDRAW
    release_fr: float = 0.02       # 低于 2% 且持续 dwell_ticks 才解除
    dwell_ticks: int = 4

    # 队列积压硬要求（预算约束 B）：规划投影峰值积压不得超过该值
    max_backlog: float = 520.0
    projection_horizon: int = 12   # 积压前瞻投影窗口（tick）
    request_deadline: int = 2      # 请求等待超过 2s 视为超时失败
    hard_queue_cap: float = 4000.0  # 队列硬上限，超过则直接拒绝

    # 容量折算
    capacity_safety_margin: float = 20.0  # 容量 sizing 时保留的安全余量 req/s

    # 自适应减慢的缩放
    slow_size_factor: float = 0.5
    slow_interval_factor: float = 2.0
    withdraw_interval: int = 2     # WITHDRAW 状态下重新评估的间隔

    # 固定批次策略参数（基线）
    fixed_batch_size: int = 2
    fixed_interval: int = 12

    # 容量调整策略参数
    capacity_max_batch: int = 3
    capacity_interval: int = 6


@dataclass(frozen=True)
class NodeSpec:
    id: str
    group: str = "rg-api"
    capacity: float = 100.0
    stop_delay: int = 1
    drain_ticks: int = 3
    maint_ticks: int = 12
    recover_ticks: int = 4


@dataclass(frozen=True)
class EventSpec:
    """脚本事件。kind 取值：

    - ``campaign_start``  : 开始一轮维护（epoch + 目标节点）
    - ``traffic``         : 调整某组到达率
    - ``node_failure``    : 节点故障，``repair_after`` 秒后修复
    - ``stale_receipt``   : 注入上一轮的迟到恢复回执
    """

    t: int
    kind: str
    group: Optional[str] = None
    rate: Optional[float] = None
    node: Optional[str] = None
    repair_after: Optional[int] = None
    kill_inflight: int = 0
    epoch: Optional[int] = None
    grant_id: Optional[str] = None
    receipt_seq: int = 0
    targets: Optional[List[str]] = None


@dataclass
class Scenario:
    name: str
    seed: int
    horizon: int
    primary_group: str
    groups: List[ReplicaGroup]
    nodes: List[NodeSpec]
    events: List[EventSpec]
    initial_arrival: Dict[str, float]
    maintenance_targets: List[str]
    config: ControllerConfig = field(default_factory=ControllerConfig)

    def events_at(self, t: int) -> List[EventSpec]:
        return [e for e in self.events if e.t == t]


def default_scenario(seed: int = 20261204, horizon: int = 200) -> Scenario:
    """构造题目场景：8 副本同组、5 个维护目标、故障 + 旧回执注入。"""
    cfg = ControllerConfig()

    # 8 个节点同属 rg-api，每节点 100 req/s；副本下限 4（最多 4 个副本被承诺移除）。
    node_specs: List[NodeSpec] = []
    for i in range(1, 9):
        nid = f"n{i}"
        if nid == "n2":
            # 已发许可但迟迟不停：许可后 24 tick 才进入摘流
            # （t=10 发许可 -> t=34 才 DRAINING），足以让危急撤回先触发并召回。
            node_specs.append(NodeSpec(id=nid, stop_delay=24))
        else:
            node_specs.append(NodeSpec(id=nid))

    events = [
        EventSpec(t=10, kind="campaign_start", epoch=1,
                  targets=["n1", "n2", "n3", "n4", "n5"]),
        EventSpec(t=14, kind="traffic", group="rg-api", rate=760.0),
        # 维护组开始进入维护期间，非目标节点 n7 故障，40s 后修复（t=58）
        EventSpec(t=18, kind="node_failure", node="n7",
                  repair_after=40, kill_inflight=12),
        # 上一轮（epoch=0）n2 的恢复回执迟到——此时 n2 正持有 epoch=1 的新许可
        EventSpec(t=26, kind="stale_receipt", node="n2", epoch=0,
                  grant_id="round0-grant-n2", receipt_seq=99),
        EventSpec(t=66, kind="traffic", group="rg-api", rate=600.0),
        EventSpec(t=130, kind="traffic", group="rg-api", rate=520.0),
    ]

    return Scenario(
        name="maintenance-shock-demo",
        seed=seed,
        horizon=horizon,
        primary_group="rg-api",
        groups=[ReplicaGroup(name="rg-api", min_replicas=4)],
        nodes=node_specs,
        events=events,
        initial_arrival={"rg-api": 520.0},
        maintenance_targets=["n1", "n2", "n3", "n4", "n5"],
        config=cfg,
    )
