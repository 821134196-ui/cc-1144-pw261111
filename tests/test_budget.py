"""双约束预算闸门的单元测试：两条约束独立判定、合取准入；
GRANTED（已许可未停机）与 FAILED 节点都占用副本预算。"""

import unittest

from maintenance_controller.budget import BudgetPlanner
from maintenance_controller.config import ControllerConfig, EventSpec, NodeSpec, Scenario
from maintenance_controller.model import (
    ClusterState,
    Grant,
    NodeState,
    ReplicaGroup,
)
from maintenance_controller.simulator import build_state


def make_state(n_nodes=5, min_replicas=3, arrival=0.0, caps=None):
    nodes = [
        NodeSpec(id=f"n{i}", group="g1",
                 capacity=(caps[i] if caps else 100.0))
        for i in range(n_nodes)
    ]
    scen = Scenario(
        name="unit", seed=1, horizon=10, primary_group="g1",
        groups=[ReplicaGroup(name="g1", min_replicas=min_replicas)],
        nodes=nodes, events=[], initial_arrival={"g1": arrival},
        maintenance_targets=[f"n{i}" for i in range(n_nodes)],
        config=ControllerConfig(),
    )
    return scen, build_state(scen)


def occupy_grant(state: ClusterState, node_id: str, t: int = 5, epoch: int = 1):
    """模拟控制器已向某节点发放有效许可（节点停在 GRANTED）。"""
    gid = f"e{epoch}-g-test-{node_id}"
    state.grants[gid] = Grant(
        grant_id=gid, node_id=node_id, group="g1", epoch=epoch, issued_at=t
    )
    state.node_grant[node_id] = gid
    node = state.nodes[node_id]
    node.state = NodeState.GRANTED
    node.grant_id = gid
    node.epoch = epoch
    node.entered_at = t


class BudgetGateTests(unittest.TestCase):
    def setUp(self):
        self.cfg = ControllerConfig()
        self.planner = BudgetPlanner(self.cfg)

    def test_floor_headroom_counts_granted_pending_and_failed(self):
        _scen, state = make_state(n_nodes=5, min_replicas=3)
        k, detail = self.planner.floor_headroom(state, "g1")
        self.assertEqual(k, 2)  # 5 - 0 consumed - 3 floor

        # 已发许可但迟迟没停的 n0：仍满额服务，但预算已占用
        occupy_grant(state, "n0")
        k, detail = self.planner.floor_headroom(state, "g1")
        self.assertEqual(k, 1)  # 5 - 1(grant) - 3
        self.assertIn("n0", detail["consumed_by_grant"])

        # 另一个节点故障：同样吃掉副本余量
        state.nodes["n1"].state = NodeState.FAILED
        k, _ = self.planner.floor_headroom(state, "g1")
        self.assertEqual(k, 0)  # 5 - 1(grant) - 1(failed) - 3

        verdict = self.planner.evaluate(state, "g1", ["n2"], now=5)
        self.assertTrue(verdict.floor_ok_for_requested is False)
        self.assertEqual(verdict.admitted_count, 0)

    def test_floor_trims_prefix_while_backlog_passes(self):
        _scen, state = make_state(n_nodes=5, min_replicas=3)
        occupy_grant(state, "n0")  # consumed=1 -> k_floor=1
        verdict = self.planner.evaluate(state, "g1", ["n1", "n2"], now=5)
        self.assertEqual(verdict.k_floor, 1)
        # 队列空、无到达，积压约束放行全部
        self.assertTrue(verdict.backlog_ok_for_requested)
        self.assertEqual(verdict.admitted, ["n1"])
        self.assertEqual(verdict.rejected, ["n2"])

    def test_backlog_gate_blocks_even_when_floor_has_room(self):
        # 6 副本、下限 2：副本侧允许 4 个；但到达率 800 > 总容量 600，
        # 当前积压 300，投影后峰值远超 max_backlog=520。
        _scen, state = make_state(n_nodes=6, min_replicas=2, arrival=800.0)
        state.queues["g1"].backlog = 300.0
        verdict = self.planner.evaluate(state, "g1", ["n0", "n1"], now=5)
        self.assertTrue(verdict.floor_ok_for_requested)  # 副本约束通过
        self.assertFalse(verdict.backlog_ok_for_requested)  # 积压约束独立否决
        self.assertEqual(verdict.k_backlog, 0)
        self.assertEqual(verdict.admitted_count, 0)
        self.assertFalse(verdict.both_ok)
        self.assertIn("peak_by_prefix_k", verdict.backlog_detail)

    def test_two_constraints_are_conjunctive_and_trace_has_both_reasons(self):
        _scen, state = make_state(n_nodes=8, min_replicas=4, arrival=760.0)
        # 复现场景 t=22 的预算局面：n1/n2 有效许可 + n7 故障
        occupy_grant(state, "n1")
        occupy_grant(state, "n2")
        state.nodes["n7"].state = NodeState.FAILED
        state.queues["g1"].backlog = 400.0
        verdict = self.planner.evaluate(state, "g1", ["n3", "n4"], now=22)
        # 副本侧 k_floor=1（8-3-4），积压侧在高负载投影下 k_backlog=0
        self.assertEqual(verdict.k_floor, 1)
        self.assertEqual(verdict.k_backlog, 0)
        self.assertEqual(verdict.admitted_count, 0)
        self.assertFalse(verdict.floor_ok_for_requested)
        self.assertFalse(verdict.backlog_ok_for_requested)
        # 两条约束的独立明细都必须保留在判定结果中
        self.assertIn("consumed_nodes", verdict.floor_detail)
        self.assertIn("peak_by_prefix_k", verdict.backlog_detail)

    def test_capacity_sized_count_uses_live_capacity(self):
        _scen, state = make_state(n_nodes=8, min_replicas=4, arrival=520.0)
        sized, detail = self.planner.capacity_sized_count(
            state, "g1", now=10, policy_max=3, slow_factor=1.0
        )
        # μ=800, λ=520, margin=20 -> spare=260 -> k_cap=2
        self.assertEqual(detail["k_capacity"], 2)
        self.assertEqual(sized, 2)

        # 一个节点停机后 μ=700，把到达率提到 760 -> 无容量余量 -> 0
        state.nodes["n0"].state = NodeState.DOWN
        state.arrival_rates["g1"] = 760.0
        sized, detail = self.planner.capacity_sized_count(
            state, "g1", now=14, policy_max=3, slow_factor=1.0
        )
        self.assertEqual(detail["k_capacity"], 0)
        self.assertEqual(sized, 0)

        # SLOW 缩放：raw=2 -> 1
        _scen2, state2 = make_state(n_nodes=8, min_replicas=4, arrival=520.0)
        sized_slow, detail_slow = self.planner.capacity_sized_count(
            state2, "g1", now=10, policy_max=3, slow_factor=0.5
        )
        self.assertEqual(sized_slow, 1)
        self.assertEqual(detail_slow["raw_size"], 2)


if __name__ == "__main__":
    unittest.main()
