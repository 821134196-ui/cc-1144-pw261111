"""恢复回执的代际围栏测试：上一轮迟到回执必须被拒绝，
当前轮匹配回执被接受，重复回执幂等拒绝。"""

import unittest

from maintenance_controller.config import default_scenario
from maintenance_controller.controller import MaintenanceController
from maintenance_controller.model import NodeState, Receipt
from maintenance_controller.policies import FixedBatchPolicy
from maintenance_controller.simulator import build_state


def make_controller(policy=None):
    scen = default_scenario(seed=1)
    state = build_state(scen)
    policy = policy or FixedBatchPolicy(
        batch_size=scen.config.fixed_batch_size,
        interval=scen.config.fixed_interval,
    )
    ctrl = MaintenanceController(scen.config, policy, state)
    return scen, state, ctrl


class ReceiptFenceTests(unittest.TestCase):
    def test_stale_epoch0_receipt_for_currently_granted_node_is_rejected(self):
        _scen, state, ctrl = make_controller()
        ctrl.start_campaign(10, epoch=1, targets=["n1", "n2", "n3", "n4", "n5"])
        ctrl.on_tick(10)  # 首批固定发放 n1、n2

        gid_n2 = state.node_grant["n2"]
        self.assertEqual(state.nodes["n2"].state, NodeState.GRANTED)
        self.assertTrue(gid_n2.startswith("e1-"))

        # 题目场景：t=26 收到上一轮（epoch=0）n2 的恢复回执
        stale = Receipt(node_id="n2", epoch=0, grant_id="round0-grant-n2",
                        seq=99, t=26)
        accepted = ctrl.handle_receipt(stale)
        self.assertIsNone(accepted)
        self.assertEqual(ctrl.counters["stale_receipts_rejected"], 1)
        self.assertEqual(ctrl.counters["receipts_rejected"], 1)

        # 关键：旧回执不得改变当前轮状态/预算——n2 仍是有效 GRANTED 许可
        self.assertEqual(state.node_grant.get("n2"), gid_n2)
        self.assertEqual(state.nodes["n2"].state, NodeState.GRANTED)
        self.assertEqual(state.grants[gid_n2].status, "active")

        kinds = [d["kind"] for d in ctrl.decisions]
        self.assertIn("receipt_rejected", kinds)
        rej = next(d for d in ctrl.decisions if d["kind"] == "receipt_rejected")
        self.assertEqual(rej["reason"], "epoch_mismatch")
        self.assertEqual(rej["receipt_epoch"], 0)
        self.assertEqual(rej["current_epoch"], 1)

    def test_current_receipt_accepted_then_duplicate_rejected(self):
        _scen, state, ctrl = make_controller()
        ctrl.start_campaign(10, epoch=1, targets=["n1", "n2", "n3", "n4", "n5"])
        ctrl.on_tick(10)
        gid_n1 = state.node_grant["n1"]

        # 模拟器在节点真正恢复 UP 时才生成当前轮回执
        state.nodes["n1"].state = NodeState.UP
        r1 = Receipt(node_id="n1", epoch=1, grant_id=gid_n1, seq=1, t=30)
        grant = ctrl.handle_receipt(r1)
        self.assertIsNotNone(grant)
        self.assertEqual(grant.status, "completed")
        self.assertNotIn("n1", state.node_grant)
        self.assertEqual(ctrl.counters["receipts_accepted"], 1)

        # 同一回执重复投递（至少一次语义下的幂等）：拒绝且不重复记账
        r1_dup = Receipt(node_id="n1", epoch=1, grant_id=gid_n1, seq=1, t=31)
        self.assertIsNone(ctrl.handle_receipt(r1_dup))
        self.assertEqual(ctrl.counters["duplicate_receipts_rejected"], 1)
        self.assertEqual(ctrl.counters["receipts_accepted"], 1)

    def test_wrong_grant_id_same_epoch_rejected(self):
        _scen, state, ctrl = make_controller()
        ctrl.start_campaign(10, epoch=1, targets=["n1", "n2"])
        ctrl.on_tick(10)
        bogus = Receipt(node_id="n1", epoch=1, grant_id="e1-g999-n1", seq=2, t=20)
        self.assertIsNone(ctrl.handle_receipt(bogus))
        self.assertEqual(ctrl.counters["receipts_rejected"], 1)
        self.assertEqual(ctrl.counters["stale_receipts_rejected"], 0)

    def test_two_real_rounds_old_receipt_from_round_zero_fenced(self):
        """完整两轮：第 0 轮的许可/回执流程走完后，第 1 轮中迟到的
        epoch=0 回执仍被围栏；第 1 轮自己的回执正常接受。"""
        _scen, state, ctrl = make_controller()
        # 第 0 轮（历史轮次）：对 n1 发许可并正常回收执
        ctrl.start_campaign(0, epoch=0, targets=["n1"])
        ctrl.on_tick(0)
        old_gid = state.node_grant["n1"]
        state.nodes["n1"].state = NodeState.UP
        ctrl.handle_receipt(Receipt("n1", 0, old_gid, 1, t=20))
        self.assertEqual(ctrl.counters["receipts_accepted"], 1)

        # 第 1 轮：n1 再次进入维护
        ctrl.start_campaign(30, epoch=1, targets=["n1"])
        ctrl.on_tick(30)
        new_gid = state.node_grant["n1"]
        self.assertNotEqual(old_gid, new_gid)

        # 第 0 轮的回执（重复/迟到）在第 1 轮到达 -> epoch 围栏拒绝
        late_old = Receipt("n1", 0, old_gid, 2, t=45)
        self.assertIsNone(ctrl.handle_receipt(late_old))
        self.assertEqual(ctrl.counters["stale_receipts_rejected"], 1)
        # 第 1 轮回执正常
        state.nodes["n1"].state = NodeState.UP
        ctrl.handle_receipt(Receipt("n1", 1, new_gid, 3, t=60))
        self.assertEqual(ctrl.counters["receipts_accepted"], 2)
        self.assertEqual(state.grants[new_gid].status, "completed")


if __name__ == "__main__":
    unittest.main()
