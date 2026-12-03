"""节点模拟器：确定性地驱动节点生命周期、请求流量与队列。

复跑保证：

- 场景事件（维护开始、流量变更、节点故障/修复、旧回执注入）全部由
  :class:`~maintenance_controller.config.Scenario` 脚本按 tick 给定；
- 节点各阶段时长来自逐节点 ``NodeSpec`` 表（含 n2 的超长 stop_delay）；
- 唯一的随机源是 ``random.Random(seed)``，且每个 tick 每组只做一次
  泊松到达抽样，调用顺序固定。两种策略用同一 seed/场景，看到的负载逐 tick
  相同。
"""

from __future__ import annotations

import math
import random
from typing import Dict, List, Optional

from .config import EventSpec, Scenario
from .model import (
    ClusterState,
    GroupQueue,
    Node,
    NodeState,
    Receipt,
    advance_node,
)


def poisson(rng: random.Random, lam: float) -> int:
    """Knuth 泊松抽样（λ 较大时也只是约 λ 次循环，场景规模足够）。"""
    if lam <= 0:
        return 0
    limit = math.exp(-lam)
    k = 0
    p = 1.0
    while p > limit:
        k += 1
        p *= rng.random()
    return k - 1


def build_state(scenario: Scenario) -> ClusterState:
    declared_groups = {g.name for g in scenario.groups}
    for spec in scenario.nodes:
        if spec.group not in declared_groups:
            raise ValueError(
                f"节点 {spec.id} 属于未声明的副本组 {spec.group!r}；"
                f"已声明组：{sorted(declared_groups)}"
            )
    for gname in declared_groups:
        if not any(n.group == gname for n in scenario.nodes):
            raise ValueError(f"副本组 {gname!r} 没有任何节点")

    state = ClusterState(primary_group=scenario.primary_group)
    if scenario.primary_group not in declared_groups:
        raise ValueError(
            f"primary_group={scenario.primary_group!r} 不在已声明组 {sorted(declared_groups)} 中"
        )
    for g in scenario.groups:
        state.groups[g.name] = g
        state.queues[g.name] = GroupQueue(name=g.name)
        state.arrival_rates[g.name] = float(
            scenario.initial_arrival.get(g.name, 0.0)
        )
    for spec in scenario.nodes:
        state.nodes[spec.id] = Node(
            id=spec.id,
            group=spec.group,
            capacity=spec.capacity,
            stop_delay=spec.stop_delay,
            drain_ticks=spec.drain_ticks,
            maint_ticks=spec.maint_ticks,
            recover_ticks=spec.recover_ticks,
        )
    return state


class NodeSimulator:
    def __init__(self, scenario: Scenario, state: ClusterState, rng: random.Random):
        self.scenario = scenario
        self.state = state
        self.rng = rng
        self._receipt_seq = 0
        # 故障当场杀死的在途请求，按组累积到本 tick 的流量记录。
        self._killed_pending: Dict[str, int] = {}

    # ------------------------------------------------------------------
    # 事件注入
    # ------------------------------------------------------------------
    def inject_failure(self, t: int, ev: EventSpec) -> None:
        node = self.state.nodes[ev.node]
        node.state = NodeState.FAILED
        node.entered_at = t
        node.repair_at = t + int(ev.repair_after or 0)
        if ev.kill_inflight:
            self._killed_pending[node.group] = (
                self._killed_pending.get(node.group, 0) + ev.kill_inflight
            )
        self.state.world_log.append(
            {
                "t": t,
                "kind": "node_failure",
                "node": ev.node,
                "repair_at": node.repair_at,
                "kill_inflight": ev.kill_inflight,
            }
        )

    def make_stale_receipt(self, ev: EventSpec, t: int) -> Receipt:
        return Receipt(
            node_id=ev.node or "",
            epoch=int(ev.epoch or 0),
            grant_id=ev.grant_id or "",
            seq=int(ev.receipt_seq),
            t=t,
        )

    # ------------------------------------------------------------------
    # 节点生命周期
    # ------------------------------------------------------------------
    def advance_nodes(self, t: int) -> List[Receipt]:
        """推进所有节点状态机；对维护恢复的节点生成恢复回执。"""
        receipts: List[Receipt] = []
        for node in self.state.nodes.values():
            event = advance_node(node, t)
            if event == "recovered" and node.grant_id is not None:
                self._receipt_seq += 1
                receipts.append(
                    Receipt(
                        node_id=node.id,
                        epoch=node.epoch,
                        grant_id=node.grant_id,
                        seq=self._receipt_seq,
                        t=t,
                    )
                )
            elif event == "repaired":
                self.state.world_log.append(
                    {"t": t, "kind": "node_repaired", "node": node.id}
                )
        return receipts

    # ------------------------------------------------------------------
    # 流量与队列（一个 tick = 1 秒）
    # ------------------------------------------------------------------
    def step_traffic(self, t: int) -> Dict[str, dict]:
        """推进一个 tick 的到达/超时/服务，返回各组 tick 记录。"""
        dt = 1.0
        records: Dict[str, dict] = {}
        deadline = self.scenario.config.request_deadline
        hard_cap = self.scenario.config.hard_queue_cap

        for gname, q in self.state.queues.items():
            lam = self.state.arrival_rates.get(gname, 0.0)
            arrivals = poisson(self.rng, lam * dt) if lam > 0 else 0
            q.total_requests += arrivals

            # 到达入队；超过硬上限的部分直接拒绝（计入失败）。
            q.batches.append([float(t), float(arrivals)])
            q.backlog += arrivals
            rejected_hard = 0
            if q.backlog > hard_cap:
                excess = q.backlog - hard_cap
                rejected_hard += excess
                q.reject_failures += int(round(excess))
                q.backlog = hard_cap
                # 从最新批次尾部扣减被拒绝的量。
                while excess > 0 and q.batches:
                    batch = q.batches[-1]
                    take = min(batch[1], excess)
                    batch[1] -= take
                    excess -= take
                    if batch[1] <= 1e-9:
                        q.batches.pop()

            # 超时判定：FIFO 队首中等待达到 deadline 的剩余请求全部失败。
            timeout = 0.0
            while q.batches and q.batches[0][0] <= t - deadline:
                _ts, remaining = q.batches.popleft()
                if remaining > 0:
                    timeout += remaining
            if timeout > 0:
                q.timeout_failures += int(round(timeout))
                q.backlog = max(0.0, q.backlog - timeout)

            # 服务：按当前容量（含摘流/恢复线性系数）消费最旧请求。
            mu = self.state.current_capacity(gname, t)
            serve = min(q.backlog, mu * dt)
            remaining_serve = serve
            served_exact = 0.0
            while remaining_serve > 1e-9 and q.batches:
                batch = q.batches[0]
                take = min(batch[1], remaining_serve)
                batch[1] -= take
                remaining_serve -= take
                served_exact += take
                if batch[1] <= 1e-9:
                    q.batches.popleft()
            q.served_requests += int(round(served_exact))
            q.backlog = max(0.0, q.backlog - serve)

            killed = self._killed_pending.pop(gname, 0)
            if killed:
                q.killed_failures += killed

            failed_tick = (
                int(round(timeout)) + int(round(rejected_hard)) + killed
            )
            rec = {
                "t": t,
                "group": gname,
                "arrivals": int(arrivals),
                "served": int(round(serve)),
                "timeout": int(round(timeout)),
                "rejected": int(round(rejected_hard)),
                "killed": int(killed),
                "failed": failed_tick,
                "q_after": round(q.backlog, 1),
                "mu": round(mu, 1),
                "lambda": lam,
            }
            self.state.tick_records.append(rec)
            records[gname] = rec
        return records[self.scenario.primary_group]
