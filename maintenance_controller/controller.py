"""节点维护控制器。

职责
----
1. 管理一轮维护（``epoch``）的目标节点与许可生命周期；
2. 每个 tick 读取模拟器写入的真实请求指标，计算窗口失败率，驱动
   NORMAL -> SLOW -> WITHDRAW（带迟滞与驻留）自适应档位；
3. 调用 :class:`BudgetPlanner` 的双约束闸门决定本批实际准入节点；
4. 处理恢复回执，按 ``(epoch, grant_id, node, active)`` 做代际围栏——
   上一轮的迟到回执一律拒绝并计数，绝不改变当前轮状态/预算；
5. WITHDRAW 进入时召回“已发许可但尚未开始摘流（GRANTED）”的节点，
   立即释放其预算；已经 DRAINING/DOWN 的节点不强行中断（安全）。

控制器不直接跑时间或流量；它只读写 :class:`ClusterState` 并把每个决策
追加到 ``self.decisions``（JSON 可序列化），供 trace/报告/测试复跑。
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional

from .budget import BudgetPlanner, BudgetVerdict
from .config import ControllerConfig
from .model import (
    AdaptMode,
    ClusterState,
    Grant,
    NodeState,
    Receipt,
)
from .policies import BatchPolicy, Plan


class MaintenanceController:
    def __init__(
        self,
        config: ControllerConfig,
        policy: BatchPolicy,
        state: ClusterState,
    ):
        self.cfg = config
        self.policy = policy
        self.state = state
        self.planner = BudgetPlanner(config)

        self.decisions: List[Dict[str, Any]] = []
        self.counters: Dict[str, int] = {
            "grants_issued": 0,
            "receipts_accepted": 0,
            "receipts_rejected": 0,
            "stale_receipts_rejected": 0,
            "duplicate_receipts_rejected": 0,
            "grants_revoked": 0,
            "slow_entries": 0,
            "withdraw_entries": 0,
            "budget_trims": 0,
            "budget_blocks": 0,
        }

        self.mode: AdaptMode = AdaptMode.NORMAL
        self.fr: float = 0.0
        self.fr_failed: int = 0
        self.fr_total: int = 0
        self._dwell: int = 0
        self._next_plan_t: int = 0
        self._grant_seq: int = 0
        self.campaign_active: bool = False
        self.epoch: int = state.epoch
        self.targets: List[str] = []
        self.completion_logged: bool = False
        self.last_verdict: Optional[BudgetVerdict] = None
        self.last_plan: Optional[Plan] = None

    # ------------------------------------------------------------------
    # 决策日志
    # ------------------------------------------------------------------
    def log(self, kind: str, **payload: Any) -> Dict[str, Any]:
        rec = {"t": self.state.now, "kind": kind, "policy": self.policy.name}
        rec.update(payload)
        self.decisions.append(rec)
        return rec

    # ------------------------------------------------------------------
    # 维护轮次
    # ------------------------------------------------------------------
    def start_campaign(self, t: int, epoch: int, targets: List[str]) -> None:
        self.state.now = t
        self.epoch = epoch
        self.state.epoch = epoch
        self.targets = list(targets)
        self.campaign_active = True
        self.completion_logged = False
        self.mode = AdaptMode.NORMAL
        self._dwell = 0
        self._next_plan_t = t  # 当 tick 立即尝试首批
        self.log(
            "campaign_start",
            epoch=epoch,
            targets=list(targets),
            policy_adaptive=self.policy.adaptive,
        )

    # ------------------------------------------------------------------
    # 恢复回执围栏
    # ------------------------------------------------------------------
    def handle_receipt(self, r: Receipt) -> Optional[Grant]:
        """处理节点恢复回执；不匹配当前代际/有效许可则拒绝。"""
        current_gid = self.state.node_grant.get(r.node_id)
        grant = self.state.grants.get(r.grant_id)

        reject_reason: Optional[str] = None
        if r.epoch != self.epoch:
            reject_reason = "epoch_mismatch"  # 上一轮（或其它代际）的迟到回执
        elif grant is None:
            reject_reason = "unknown_grant"
        elif grant.status != "active":
            reject_reason = f"grant_{grant.status}"  # 重复回执/已关闭
        elif current_gid != r.grant_id:
            reject_reason = "grant_mismatch"

        if reject_reason is not None:
            self.counters["receipts_rejected"] += 1
            if reject_reason == "epoch_mismatch":
                self.counters["stale_receipts_rejected"] += 1
            elif reject_reason.startswith("grant_"):
                self.counters["duplicate_receipts_rejected"] += 1
            self.log(
                "receipt_rejected",
                node=r.node_id,
                receipt_epoch=r.epoch,
                current_epoch=self.epoch,
                receipt_grant_id=r.grant_id,
                current_grant_id=current_gid,
                receipt_t=r.t,
                reason=reject_reason,
                note="stale previous-round recovery receipt fenced"
                if reject_reason == "epoch_mismatch"
                else "receipt does not match an active grant",
            )
            return None

        # 接受：关闭许可、释放预算（节点在模拟器中已回到 UP）。
        assert grant is not None
        grant.status = "completed"
        grant.closed_at = r.t
        grant.close_reason = "recovery_receipt"
        self.state.node_grant.pop(r.node_id, None)
        node = self.state.nodes.get(r.node_id)
        if node is not None:
            node.grant_id = None
        self.counters["receipts_accepted"] += 1
        self.log(
            "receipt_accepted",
            node=r.node_id,
            grant_id=r.grant_id,
            epoch=r.epoch,
            receipt_t=r.t,
        )
        self._maybe_log_campaign_complete(r.t)
        return grant

    def _latest_grant_status(self, node_id: str) -> Optional[str]:
        """该目标节点最近一张许可的状态（用于判断是否已完成）。"""
        latest: Optional[Grant] = None
        for g in self.state.grants.values():
            if g.node_id != node_id or g.epoch != self.epoch:
                continue
            if latest is None or g.issued_at >= latest.issued_at:
                latest = g
        return latest.status if latest else None

    def _maybe_log_campaign_complete(self, t: int) -> None:
        if self.completion_logged or not self.targets:
            return
        done = all(
            self._latest_grant_status(nid) == "completed" for nid in self.targets
        )
        if done:
            self.completion_logged = True
            self.log(
                "campaign_complete",
                t_complete=t,
                completed=list(self.targets),
                grants_issued=self.counters["grants_issued"],
            )

    # ------------------------------------------------------------------
    # 失败率反馈 FSM
    # ------------------------------------------------------------------
    def update_failure_feedback(self, t: int) -> None:
        fr, failed, total = self.state.window_failure_rate(
            self.state.primary_group, self.cfg.fr_window
        )
        self.fr, self.fr_failed, self.fr_total = fr, failed, total
        if not self.policy.adaptive:
            # 固定批次基线不做反馈调速；失败率仍记录在快照里用于对比。
            self.mode = AdaptMode.NORMAL
            return

        cfg = self.cfg
        if fr >= cfg.critical_fr:
            level = "critical"
        elif fr >= cfg.warn_fr:
            level = "warn"
        elif fr <= cfg.release_fr:
            level = "ok"
        else:
            level = "marginal"  # 介于 release 与 warn 之间：保持/驻留计数不增

        old = self.mode
        new = old
        if old is AdaptMode.NORMAL:
            if level == "critical":
                new = AdaptMode.WITHDRAW
            elif level == "warn":
                new = AdaptMode.SLOW
        elif old is AdaptMode.SLOW:
            if level == "critical":
                new = AdaptMode.WITHDRAW
            elif level == "ok":
                self._dwell += 1
                if self._dwell >= cfg.dwell_ticks:
                    new = AdaptMode.NORMAL
            else:
                self._dwell = 0
        elif old is AdaptMode.WITHDRAW:
            # 危急档需要失败率真正回落到 release 以下并驻留，避免抖动反复撤批。
            if level == "ok":
                self._dwell += 1
                if self._dwell >= cfg.dwell_ticks:
                    new = AdaptMode.NORMAL
            else:
                self._dwell = 0

        if new is not old:
            self.mode = new
            self._dwell = 0
            if new is AdaptMode.SLOW:
                self.counters["slow_entries"] += 1
            if new is AdaptMode.WITHDRAW:
                self.counters["withdraw_entries"] += 1
            self.log(
                "adapt_mode_change",
                from_mode=old.value,
                to_mode=new.value,
                failure_rate=round(fr, 4),
                window=f"{failed}/{total}",
                thresholds={
                    "warn": cfg.warn_fr,
                    "critical": cfg.critical_fr,
                    "release": cfg.release_fr,
                    "dwell_ticks": cfg.dwell_ticks,
                },
            )
            if new is AdaptMode.WITHDRAW:
                self._enter_withdraw(t)

    def _enter_withdraw(self, t: int) -> None:
        """进入 WITHDRAW：记录撤回决策，并召回尚未开始停机的许可。"""
        revoked = self._revoke_pending_grants(t, reason="critical_failure_rate")
        self.log(
            "withdraw_next_batch",
            failure_rate=round(self.fr, 4),
            reason=f"fr {self.fr:.1%} >= critical {self.cfg.critical_fr:.0%}",
            next_batch="withheld",
            revoked_pending_nodes=revoked,
            note="next planned batch is not issued; GRANTED-but-not-stopped "
            "permits are recalled to release budget",
        )

    def _revoke_pending_grants(self, t: int, reason: str) -> List[str]:
        """召回所有仍处于 GRANTED（许可已发、摘流未开始）的有效许可。"""
        revoked: List[str] = []
        for nid, gid in list(self.state.node_grant.items()):
            grant = self.state.grants.get(gid)
            node = self.state.nodes.get(nid)
            if grant is None or grant.status != "active" or node is None:
                continue
            if node.state is not NodeState.GRANTED:
                # DRAINING/DOWN 已经开始停机流程，强行中断不安全，保留。
                continue
            grant.status = "revoked"
            grant.closed_at = t
            grant.close_reason = reason
            self.state.node_grant.pop(nid, None)
            node.state = NodeState.UP
            node.grant_id = None
            node.entered_at = t
            self.counters["grants_revoked"] += 1
            revoked.append(nid)
            self.log(
                "grant_revoked",
                node=nid,
                grant_id=gid,
                epoch=self.epoch,
                t=t,
                reason=reason,
                budget_released=True,
            )
        return revoked

    # ------------------------------------------------------------------
    # 调度主循环（每个 tick 由 runner 调用一次）
    # ------------------------------------------------------------------
    def candidates(self) -> List[str]:
        """仍可进入下一批的目标节点：本轮未完成、无有效许可、当前 UP。"""
        out: List[str] = []
        for nid in self.targets:
            if self._latest_grant_status(nid) == "completed":
                continue
            if nid in self.state.node_grant:
                continue
            node = self.state.nodes.get(nid)
            if node is not None and node.state is NodeState.UP:
                out.append(nid)
        return out

    def on_tick(self, t: int) -> None:
        self.state.now = t
        self.update_failure_feedback(t)
        if not self.campaign_active:
            return
        if t < self._next_plan_t:
            return

        group = self.state.primary_group
        candidates = self.candidates()
        plan = self.policy.plan(
            self.state, group, candidates, t, self.mode, self.planner, self.cfg
        )
        self.last_plan = plan
        # 无论本 tick 是否发批，都按策略节奏安排下一次评估。
        self._next_plan_t = t + max(1, plan.interval)

        if not plan.requested:
            if self.policy.adaptive and self.mode is AdaptMode.WITHDRAW:
                self.log(
                    "batch_withheld",
                    reason=plan.reason,
                    candidate_pool=candidates,
                    failure_rate=round(self.fr, 4),
                    mode=self.mode.value,
                )
            else:
                self.log(
                    "plan_empty",
                    reason=plan.reason,
                    candidate_pool=candidates,
                    sizing=plan.sizing_detail,
                )
            return

        verdict = self.planner.evaluate(self.state, group, plan.requested, t)
        self.last_verdict = verdict
        self.log(
            "budget_evaluation",
            requested=verdict.requested,
            admitted=verdict.admitted,
            rejected=verdict.rejected,
            k_floor=verdict.k_floor,
            k_backlog=verdict.k_backlog,
            floor_ok=verdict.floor_ok_for_requested,
            backlog_ok=verdict.backlog_ok_for_requested,
            floor_detail=verdict.floor_detail,
            backlog_detail=verdict.backlog_detail,
            plan_reason=plan.reason,
            plan_sizing=plan.sizing_detail,
            mode=self.mode.value,
            failure_rate=round(self.fr, 4),
        )

        if verdict.admitted_count == 0:
            self.counters["budget_blocks"] += 1
            self.log(
                "batch_blocked",
                requested=plan.requested,
                reason=self._block_reason(verdict),
                k_floor=verdict.k_floor,
                k_backlog=verdict.k_backlog,
            )
            return

        if len(verdict.rejected) > 0:
            self.counters["budget_trims"] += 1
            self.log(
                "batch_trimmed",
                requested=verdict.requested,
                admitted=verdict.admitted,
                rejected=verdict.rejected,
                reason=self._block_reason(verdict),
            )

        for nid in verdict.admitted:
            self._issue_grant(t, nid)

        self._maybe_log_campaign_complete(t)

    @staticmethod
    def _block_reason(v: BudgetVerdict) -> str:
        reasons = []
        if not v.floor_ok_for_requested:
            reasons.append(
                f"replica_floor(k_floor={v.k_floor}, requested={len(v.requested)})"
            )
        if not v.backlog_ok_for_requested:
            peaks = v.backlog_detail.get("peak_by_prefix_k", [])
            reasons.append(
                f"queue_backlog(k_backlog={v.k_backlog}, "
                f"peak={peaks[-1] if peaks else '?'}, max={v.backlog_detail.get('max_backlog')})"
            )
        return " + ".join(reasons) if reasons else "unknown"

    def _issue_grant(self, t: int, nid: str) -> None:
        node = self.state.nodes[nid]
        self._grant_seq += 1
        gid = f"e{self.epoch}-g{self._grant_seq}-{nid}"
        grant = Grant(
            grant_id=gid,
            node_id=nid,
            group=node.group,
            epoch=self.epoch,
            issued_at=t,
            status="active",
        )
        self.state.grants[gid] = grant
        self.state.node_grant[nid] = gid
        node.state = NodeState.GRANTED
        node.grant_id = gid
        node.epoch = self.epoch
        node.entered_at = t
        # stop_delay / drain / maint / recover 时长保留 NodeSpec 构造时的值。
        self.counters["grants_issued"] += 1
        self.log(
            "grant_issued",
            node=nid,
            grant_id=gid,
            epoch=self.epoch,
            issued_at=t,
            stop_delay=node.stop_delay,
            timing={
                "stop_delay": node.stop_delay,
                "drain_ticks": node.drain_ticks,
                "maint_ticks": node.maint_ticks,
                "recover_ticks": node.recover_ticks,
            },
        )
