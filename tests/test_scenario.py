"""端到端场景测试：题目规定的事件序列、双策略差异、不变量与可复跑性。"""

import json
import unittest

from maintenance_controller.config import NodeSpec, Scenario, default_scenario
from maintenance_controller.model import ReplicaGroup
from maintenance_controller.runner import run_both, run_policy


class ScenarioIntegrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.results = run_both(seed=20261204, horizon=200)
        cls.fixed = cls.results["fixed"]
        cls.cap = cls.results["capacity"]

    def test_no_replica_floor_violation_either_policy(self):
        for name, r in self.results.items():
            self.assertEqual(
                r.metrics["floor_violation_ticks"], [],
                f"{name} 存在副本下限违约",
            )
            self.assertGreaterEqual(r.metrics["min_floor_margin"], 0)
            # 逐 tick 快照里的余量同样非负
            self.assertTrue(all(tk["floor_margin"] >= 0 for tk in r.ticks))

    def test_stale_previous_round_receipt_fenced_in_both_runs(self):
        for name, r in self.results.items():
            self.assertEqual(r.metrics["stale_receipts_rejected"], 1, name)
            rej = [d for d in r.decisions
                   if d["kind"] == "receipt_rejected" and d.get("reason") == "epoch_mismatch"]
            self.assertEqual(len(rej), 1, name)
            self.assertEqual(rej[0]["node"], "n2")
            self.assertEqual(rej[0]["receipt_epoch"], 0)
            self.assertEqual(rej[0]["current_epoch"], 1)
            self.assertEqual(rej[0]["t"], 26)

    def test_capacity_policy_slow_then_withdraw_and_revokes_pending_n2(self):
        m = self.cap.metrics
        self.assertEqual(m["slow_entries"], 1)
        self.assertEqual(m["withdraw_entries"], 1)
        self.assertEqual(m["grants_revoked"], 1)

        modes = [(d["t"], d["from_mode"], d["to_mode"])
                 for d in self.cap.decisions if d["kind"] == "adapt_mode_change"]
        self.assertIn((23, "normal", "slow"), modes)
        self.assertIn((25, "slow", "withdraw"), modes)

        revoked = [d for d in self.cap.decisions if d["kind"] == "grant_revoked"]
        self.assertEqual(len(revoked), 1)
        self.assertEqual(revoked[0]["node"], "n2")
        # 撤回发生在 n2 计划开始摘流（t=34）之前，召回时它仍是 GRANTED
        self.assertLess(revoked[0]["t"], 34)

        wd = [d for d in self.cap.decisions if d["kind"] == "withdraw_next_batch"][0]
        self.assertEqual(wd["revoked_pending_nodes"], ["n2"])
        self.assertTrue(wd["next_batch"] == "withheld")

        # n2 的第一张许可被撤销，之后重新发放并正常完成；5 个目标全部完成
        self.assertEqual(m["grants_issued"], 6)
        self.assertEqual(m["grants_revoked"], 1)
        self.assertEqual(m["receipts_accepted"], 5)
        self.assertTrue(m["all_targets_completed"])
        self.assertIsNotNone(m["completion_time"])

    def test_fixed_policy_has_no_feedback_actions_but_keeps_safety_gates(self):
        m = self.fixed.metrics
        self.assertEqual(m["slow_entries"], 0)
        self.assertEqual(m["withdraw_entries"], 0)
        self.assertEqual(m["grants_revoked"], 0)
        self.assertEqual(m["stale_receipts_rejected"], 1)
        self.assertTrue(m["all_targets_completed"])
        # 固定批次在 t=22 申请 [n3,n4] 时被双约束闸门拒绝（trace 有独立理由）
        blocked = [d for d in self.fixed.decisions if d["kind"] == "batch_blocked"]
        self.assertTrue(blocked)
        t22 = next(d for d in blocked if d["t"] == 22)
        self.assertIn("replica_floor", t22["reason"])
        self.assertIn("queue_backlog", t22["reason"])

    def test_capacity_policy_reduces_failures_versus_fixed(self):
        fm, cm = self.fixed.metrics, self.cap.metrics
        self.assertGreater(fm["total_failed_requests"], 0)
        # 调参后实测容量策略失败数约为固定策略的 0.61；留足回归余量取 0.8
        self.assertLess(
            cm["total_failed_requests"],
            0.8 * fm["total_failed_requests"],
            f"capacity={cm['total_failed_requests']} fixed={fm['total_failed_requests']}",
        )
        self.assertLessEqual(
            cm["peak_window_failure_rate"], fm["peak_window_failure_rate"]
        )
        # 自适应更保守：完工不早于固定批次，但都在 horizon 内
        self.assertGreaterEqual(cm["completion_time"], fm["completion_time"])
        self.assertLessEqual(cm["completion_time"], 200)
        self.assertLessEqual(fm["completion_time"], 200)

    def test_both_policies_see_identical_offered_load(self):
        self.assertEqual(
            self.fixed.metrics["total_arrivals"],
            self.cap.metrics["total_arrivals"],
        )

    def test_every_issued_grant_matches_a_passing_verdict(self):
        for name, r in self.results.items():
            verdicts = {(d["t"], tuple(d["admitted"])): d
                        for d in r.decisions if d["kind"] == "budget_evaluation"}
            for g in (d for d in r.decisions if d["kind"] == "grant_issued"):
                key = (g["t"], (g["node"],))
                # 同一 tick 可能发多张；找包含该节点的判定
                match = [d for d in r.decisions
                         if d["kind"] == "budget_evaluation" and d["t"] == g["t"]
                         and g["node"] in d["admitted"]]
                self.assertTrue(match, f"{name} t={g['t']} grant {g['node']} 无准入判定")


class ReproducibilityTests(unittest.TestCase):
    def test_same_seed_produces_identical_traces(self):
        s1 = default_scenario(seed=777, horizon=120)
        s2 = default_scenario(seed=777, horizon=120)
        r1 = run_policy("capacity", scenario=s1)
        r2 = run_policy("capacity", scenario=s2)
        self.assertEqual(
            [t for t in r1.ticks], [t for t in r2.ticks]
        )
        self.assertEqual(
            json.dumps(r1.decisions, ensure_ascii=False, sort_keys=True),
            json.dumps(r2.decisions, ensure_ascii=False, sort_keys=True),
        )
        self.assertEqual(r1.metrics, r2.metrics)

    def test_different_seed_changes_traffic_but_not_scripted_events(self):
        r1 = run_policy("fixed", scenario=default_scenario(seed=1, horizon=60))
        r2 = run_policy("fixed", scenario=default_scenario(seed=2, horizon=60))
        # 脚本事件时间线不变（grant/拒绝时刻一致），泊松流量允许不同
        g1 = [(d["t"], d["kind"]) for d in r1.decisions
              if d["kind"] in ("grant_issued", "receipt_rejected")]
        g2 = [(d["t"], d["kind"]) for d in r2.decisions
              if d["kind"] in ("grant_issued", "receipt_rejected")]
        self.assertEqual(g1, g2)


class SimulatorSignalTests(unittest.TestCase):
    def test_overload_produces_timeouts_healthy_cluster_does_not(self):
        from maintenance_controller.config import Scenario as _Scenario
        from maintenance_controller.model import ReplicaGroup as _RG

        def run(arrival):
            scen = _Scenario(
                name="signal", seed=3, horizon=12, primary_group="g",
                groups=[_RG(name="g", min_replicas=1)],
                nodes=[NodeSpec(id="a", group="g"), NodeSpec(id="b", group="g")],
                events=[], initial_arrival={"g": arrival},
                maintenance_targets=[],
            )
            return run_policy("fixed", scenario=scen)

        over = run(300.0)   # 2×100 容量 vs 300 到达 -> 过载
        healthy = run(120.0)  # 容量 200 -> 健康
        self.assertGreater(over.metrics["total_failed_requests"], 0)
        self.assertEqual(healthy.metrics["total_failed_requests"], 0)
        self.assertGreater(over.metrics["peak_backlog"], 0)


if __name__ == "__main__":
    unittest.main()
