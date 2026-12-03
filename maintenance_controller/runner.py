"""运行器：把场景脚本、节点模拟器、控制器按确定性 tick 循环串起来。

一次 ``run_policy`` 产出 :class:`RunResult`，其中包含：

- ``ticks``     每 tick 的状态快照（失败率、积压、容量、节点状态计数…），
  供 CSV/图表与不变量校验；
- ``decisions`` 控制器完整调度过程（许可、闸门判定、慢化/撤回、回执围栏…）；
- ``metrics``   汇总对比指标；
- ``state``     最终集群状态（测试/复跑检查用）。

``run_both`` 用**同一个 Scenario 对象、同一个 seed** 分别跑 fixed 与
capacity，两者的流量随机流各自从同一种子开始且调用顺序一致，保证对比
公平、结果可复现。
"""

from __future__ import annotations

import random
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

from .config import Scenario, default_scenario
from .controller import MaintenanceController
from .model import NodeState
from .policies import build_policy
from .simulator import NodeSimulator, build_state


@dataclass
class RunResult:
    policy: str
    scenario_name: str
    seed: int
    horizon: int
    ticks: List[Dict[str, Any]] = field(default_factory=list)
    decisions: List[Dict[str, Any]] = field(default_factory=list)
    metrics: Dict[str, Any] = field(default_factory=dict)
    state: Any = None
    scenario: Optional[Scenario] = None

    def decision_kinds(self) -> Dict[str, int]:
        out: Dict[str, int] = {}
        for d in self.decisions:
            out[d["kind"]] = out.get(d["kind"], 0) + 1
        return out


def _snapshot(t: int, state, controller: MaintenanceController, tick_rec: dict) -> Dict[str, Any]:
    counts = {s.value: 0 for s in NodeState}
    for n in state.nodes.values():
        counts[n.state.value] += 1
    group = state.primary_group
    q = state.queues[group]
    completed = 0
    for nid in controller.targets:
        latest = None
        for g in state.grants.values():
            if g.node_id == nid and g.epoch == controller.epoch:
                if latest is None or g.issued_at >= latest.issued_at:
                    latest = g
        if latest is not None and latest.status == "completed":
            completed += 1
    floor_margin = (
        len(state.nodes_of_group(group))
        - len(state.consumed_budget_nodes(group))
        - state.groups[group].min_replicas
    )
    return {
        "t": t,
        "mode": controller.mode.value,
        "fr_window": round(controller.fr, 4),
        "fr_failed_window": controller.fr_failed,
        "fr_total_window": controller.fr_total,
        "q_backlog": round(q.backlog, 1),
        "mu_capacity": tick_rec.get("mu", round(state.current_capacity(group, t), 1)),
        "arrival_rate": tick_rec.get("lambda", state.arrival_rates.get(group, 0.0)),
        "arrivals_tick": tick_rec.get("arrivals", 0),
        "failed_tick": tick_rec.get("failed", 0),
        "timeout_tick": tick_rec.get("timeout", 0),
        "killed_tick": tick_rec.get("killed", 0),
        "state_up": counts[NodeState.UP.value],
        "state_granted": counts[NodeState.GRANTED.value],
        "state_draining": counts[NodeState.DRAINING.value],
        "state_down": counts[NodeState.DOWN.value],
        "state_recovering": counts[NodeState.RECOVERING.value],
        "state_failed": counts[NodeState.FAILED.value],
        "active_grants": len(state.node_grant),
        "completed_targets": completed,
        "floor_margin": floor_margin,
        "stale_rejected": controller.counters["stale_receipts_rejected"],
        "revoked": controller.counters["grants_revoked"],
    }


def run_policy(
    policy_name: str,
    scenario: Optional[Scenario] = None,
    seed: Optional[int] = None,
) -> RunResult:
    scenario = scenario or default_scenario(seed=seed or 20261204)
    if seed is not None:
        # 允许调用方覆盖种子而不改场景脚本（场景事件时间线不变）。
        scenario = _with_seed(scenario, seed)

    state = build_state(scenario)
    rng = random.Random(scenario.seed)
    sim = NodeSimulator(scenario, state, rng)
    policy = build_policy(policy_name, scenario.config)
    controller = MaintenanceController(scenario.config, policy, state)

    result = RunResult(
        policy=policy_name,
        scenario_name=scenario.name,
        seed=scenario.seed,
        horizon=scenario.horizon,
        state=state,
        scenario=scenario,
    )

    for t in range(scenario.horizon + 1):
        state.now = t

        # 1) 脚本事件（维护开始 / 流量 / 故障 / 旧回执）
        receipts = []
        for ev in scenario.events_at(t):
            if ev.kind == "campaign_start":
                controller.start_campaign(t, int(ev.epoch or 1), list(ev.targets or []))
            elif ev.kind == "traffic":
                if ev.group:
                    state.arrival_rates[ev.group] = float(ev.rate or 0.0)
            elif ev.kind == "node_failure":
                sim.inject_failure(t, ev)
            elif ev.kind == "stale_receipt":
                receipts.append(sim.make_stale_receipt(ev, t))

        # 2) 节点生命周期推进（可能产生正常恢复回执）
        receipts.extend(sim.advance_nodes(t))

        # 3) 回执交付控制器（旧回执在此被围栏拒绝）
        for r in receipts:
            controller.handle_receipt(r)

        # 4) 流量 / 队列 / 失败指标
        tick_rec = sim.step_traffic(t)

        # 5) 控制器调度（失败率反馈 + 双约束闸门 + 许可/召回）
        controller.on_tick(t)

        # 6) 快照
        result.ticks.append(_snapshot(t, state, controller, tick_rec))

    result.decisions = controller.decisions
    result.metrics = _summarize(result, controller, scenario)
    return result


def _with_seed(scenario: Scenario, seed: int) -> Scenario:
    import dataclasses

    return dataclasses.replace(scenario, seed=seed)


def _summarize(result: RunResult, controller: MaintenanceController, scenario: Scenario) -> Dict[str, Any]:
    ticks = result.ticks
    group = scenario.primary_group
    q = result.state.queues[group]
    fr_series = [tk["fr_window"] for tk in ticks]
    q_series = [tk["q_backlog"] for tk in ticks]

    floor_violations = [tk["t"] for tk in ticks if tk["floor_margin"] < 0]
    backlog_violation_ticks = [
        tk["t"] for tk in ticks if tk["q_backlog"] > scenario.config.max_backlog
    ]

    completion_t = None
    for d in result.decisions:
        if d["kind"] == "campaign_complete":
            completion_t = d.get("t_complete", d["t"])

    kinds = result.decision_kinds()
    return {
        "policy": result.policy,
        "seed": result.seed,
        "horizon": result.horizon,
        "total_arrivals": q.total_requests,
        "total_failed_requests": q.failed_requests,
        "timeout_failures": q.timeout_failures,
        "reject_failures": q.reject_failures,
        "killed_failures": q.killed_failures,
        "overall_failure_rate": round(
            q.failed_requests / q.total_requests, 6
        ) if q.total_requests else 0.0,
        "peak_window_failure_rate": round(max(fr_series), 4) if fr_series else 0.0,
        "mean_window_failure_rate": round(
            sum(fr_series) / len(fr_series), 4
        ) if fr_series else 0.0,
        "peak_backlog": round(max(q_series), 1) if q_series else 0.0,
        "backlog_limit": scenario.config.max_backlog,
        "backlog_violation_ticks": len(backlog_violation_ticks),
        "backlog_violation_times": backlog_violation_ticks,
        "floor_violation_ticks": floor_violations,
        "min_floor_margin": min((tk["floor_margin"] for tk in ticks), default=0),
        "grants_issued": controller.counters["grants_issued"],
        "receipts_accepted": controller.counters["receipts_accepted"],
        "stale_receipts_rejected": controller.counters["stale_receipts_rejected"],
        "duplicate_receipts_rejected": controller.counters[
            "duplicate_receipts_rejected"
        ],
        "grants_revoked": controller.counters["grants_revoked"],
        "slow_entries": controller.counters["slow_entries"],
        "withdraw_entries": controller.counters["withdraw_entries"],
        "budget_trims": controller.counters["budget_trims"],
        "budget_blocks": controller.counters["budget_blocks"],
        "completed_targets": ticks[-1]["completed_targets"] if ticks else 0,
        "all_targets_completed": ticks[-1]["completed_targets"] == len(
            scenario.maintenance_targets
        )
        if ticks
        else False,
        "completion_time": completion_t,
        "decision_counts": kinds,
    }


def run_both(
    scenario: Optional[Scenario] = None,
    seed: int = 20261204,
    horizon: Optional[int] = None,
) -> Dict[str, RunResult]:
    base = scenario or default_scenario(seed=seed, horizon=horizon or 200)
    if horizon is not None:
        import dataclasses

        base = dataclasses.replace(base, horizon=horizon)
    # 两个策略各自从相同种子构建独立状态与 RNG；场景脚本对象共享（只读）。
    return {
        "fixed": run_policy("fixed", scenario=base),
        "capacity": run_policy("capacity", scenario=base),
    }
