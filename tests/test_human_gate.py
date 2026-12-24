"""**人的裁決在「里程碑續段／專案結案」層也要生效**（2026-12-15 DEC-038）。

**live 實測（2026-12-14 18:59～2026-12-15 07:30，W-030／MS-002）**：

1. 人親自看過 W-030 的三個殘缺（AC-02 FAIL、AC-03／AC-04 PARTIAL），
   逐條寫明理由，裁決收掉（`awaiting abort`）→ 工單 `state=closed`；
2. 但結果欄位仍是那些狀態 → `compute_verdict` 算出 `fail`；
3. 里程碑續段守衛與專案結案的雙向追溯**都拿總判來擋** →
   `continue MS-002` 回 `traceability.incomplete：W-030`；
4. **人已經拍板了，引擎卻說沒通過** → 整段流程卡死。

這個檔案守住修好的那件事，也守住**沒被放寬**的那件事：

- 人的裁決 → 里程碑／專案層不再重判（算過）。
- **沒有人的裁決 → 一樣擋**（不可自己放行）。
- 門檻與 `required` 仍然不許角色自己放寬。
"""
from __future__ import annotations

import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from fbf_engine import store, workflow  # noqa: E402
from tests.test_fbf_engine import HANDOFF, Harness  # noqa: E402


class HumanGateHarness(Harness):
    """一張**已結案但驗收有殘缺**的工單 ＋ 一個里程碑。"""

    def _closed_work(self, milestone_id=""):
        work_id = self.make_work(milestone_id=milestone_id)
        self.coordinator.tick()
        self.submit(workflow.DESIGN, self.design_payload(), "ses_thinker")
        self.submit(workflow.ACCEPTANCE_DESIGN, self.acceptance_payload(), "ses_planner")
        self.submit(workflow.BUILD, self.build_payload(), "ses_worker")
        self.submit(workflow.VERIFY, self.verify_payload(), "ses_thinker")
        self.submit(workflow.ADJUDICATE,
                    {"action": "close", "close_reason": "完成", "handoff": HANDOFF},
                    "ses_planner")
        return work_id

    def _closed_work_with_residual(self, milestone_id=""):
        """結案了，但**驗收結果有殘缺**（總判 fail）——live W-030 的形狀。"""
        work_id = self._closed_work(milestone_id)
        with store.tx(self.conn):
            self.conn.execute("UPDATE results SET status = 'FAIL' WHERE work_id = ?",
                              (work_id,))
        self.assertEqual(workflow.compute_verdict(self.conn, work_id), "fail",
                         "這個前提沒成立 → 測不到東西")
        return work_id

    def _milestone_review_task(self):
        row = self.conn.execute(
            "SELECT * FROM tasks WHERE stage = 'milestone_review' AND status = 'open'"
            " ORDER BY id DESC LIMIT 1").fetchone()
        self.assertIsNotNone(row, "沒有里程碑檢視單 → 守衛測不到")
        return row

    def _human_abort(self, work_id, reason="使用者裁決：殘缺項接受，本張單收掉"):
        """**人透過控制面裁決收掉這張單**（`awaiting abort` 這條路徑）。"""
        with store.tx(self.conn):
            self.conn.execute(
                "UPDATE works SET awaiting_human = 1, awaiting_reason = 'rework_limit'"
                " WHERE id = ?", (work_id,))
        result = self.coordinator.awaiting_resolve(work_id, "abort", reason)
        self.assertTrue(result.get("ok"), result)

    def _add_failing_required_check(self, work_id, check_id="AC-99"):
        """再加一條**沒達標的 required check**——live W-030 有三條，這裡要有兩條以上。"""
        with store.tx(self.conn):
            self.conn.execute(
                "INSERT INTO checks(work_id, id, requirement_id, method, scope, threshold,"
                " evidence, required, execution_kind, layer, created_at)"
                " VALUES (?, ?, 'R-001', '量測', 'scope', '門檻', 'e', 1, 'test', 'logic', ?)",
                (work_id, check_id, store.now()))
            evidence = self.conn.execute(
                "SELECT evidence_id FROM results WHERE work_id = ? LIMIT 1",
                (work_id,)).fetchone()
            self.conn.execute(
                "INSERT INTO results(work_id, check_id, round, status, reason, evidence_id,"
                " created_at) VALUES (?, ?, 1, 'FAIL', '沒達標', ?, ?)",
                (work_id, check_id, evidence["evidence_id"], store.now()))
        return check_id


class TestHumanDecisionCountsAtClosureLevel(HumanGateHarness):
    """**有人的裁決 → 這一段／這個專案算過。**"""

    def test_milestone_continue_passes_after_human_decision(self):
        """人裁決收掉 W-030 → `continue MS-002` 不該再被總判擋下。"""
        milestone_id = self.coordinator.create_milestone(1, "A", "第一段成果", ["R-001"])
        work_id = self._closed_work_with_residual(milestone_id)
        self.coordinator.tick()
        task = self._milestone_review_task()
        # 沒有人的裁決 → 擋（對照組先確認）
        blocked = self.coordinator.apply_milestone_review(
            task["id"], milestone_id, 1, "ses_planner", workflow.MS_CONTINUE, "續段")
        self.assertFalse(blocked["ok"], "沒有人的裁決竟然放行了")
        self.assertEqual(blocked["code"], "traceability.incomplete")
        self.assertIn(work_id, blocked["message"])

        # 人裁決 → 放行
        self._human_abort(work_id)
        result = self.coordinator.apply_milestone_review(
            task["id"], milestone_id, 1, "ses_planner", workflow.MS_CONTINUE, "續段")
        self.assertTrue(result["ok"], result)
        row = self.conn.execute("SELECT state FROM milestones WHERE id = ?",
                                (milestone_id,)).fetchone()
        self.assertEqual(row["state"], workflow.MS_DONE)

    def test_project_close_passes_after_human_decision(self):
        """專案結案的雙向追溯也要認人的裁決（兩道門同一套判定）。"""
        work_id = self._closed_work_with_residual()
        blocked = self.coordinator.project_close("human")
        self.assertFalse(blocked["ok"], "沒有人的裁決竟然結案了")
        self.assertEqual(blocked["code"], "traceability.incomplete")

        self._human_abort(work_id)
        result = self.coordinator.project_close("human")
        self.assertTrue(result["ok"], result)
        self.assertTrue(store.get_setting(self.conn, "closed_at", ""))
        row = self.conn.execute("SELECT state FROM project_reviews").fetchone()
        self.assertEqual(row["state"], workflow.PR_CLOSED)

    def test_human_decision_keeps_the_reason(self):
        """放行要**看得見理由**——不然就變成「不知為何就過了」。"""
        work_id = self._closed_work_with_residual()
        self._human_abort(work_id, "使用者裁決：服務負載造成，非鏈路缺陷")
        ok, why = workflow.gate_satisfied(self.conn, work_id)
        self.assertTrue(ok, why)
        self.assertIn("服務負載", why)

    def test_human_decision_without_reason_does_not_count(self):
        """**沒有理由的紀錄不算「人看過」**——不能靠空白紀錄放行。"""
        work_id = self._closed_work_with_residual()
        with store.tx(self.conn):
            store.record_decision(self.conn, "scan-x", "awaiting.abort",
                                   target_id=work_id, detail={"reason": "   "})
        ok, why = workflow.gate_satisfied(self.conn, work_id)
        self.assertFalse(ok, "空白理由也放行 → 這不是裁決，是後門")
        self.assertIn("沒有人核准", why)


class TestWithoutHumanDecisionNothingLoosens(HumanGateHarness):
    """**沒有人的裁決 → 一樣擋**（不可自己放行）。"""

    def test_gate_still_blocks_without_any_human_trace(self):
        work_id = self._closed_work_with_residual()
        ok, why = workflow.gate_satisfied(self.conn, work_id)
        self.assertFalse(ok, "沒有人的裁決就放行 → 這條規則形同虛設")
        self.assertIn("總判 fail", why)

    def test_unfinished_work_still_blocks(self):
        """工單還沒結案 → 擋（人的裁決不能把沒做完的單算成完成）。"""
        work_id = self.make_work()
        self.coordinator.tick()
        self._human_abort(work_id)
        ok, why = workflow.gate_satisfied(self.conn, work_id)
        self.assertTrue(ok, "abort 會把工單收掉 → 這裡應該是過")
        # 反過來：沒結案又沒有人裁決 → 擋
        other = self.make_work(work_id="W-002")
        ok2, why2 = workflow.gate_satisfied(self.conn, other)
        self.assertFalse(ok2, "沒結案的單被算成過了")
        self.assertIn("尚未結案", why2)

    def test_approval_covers_every_failing_required_check(self):
        """**逐條核准**：每條沒 PASS 的 required check 都有核准 → 也算過。"""
        work_id = self._closed_work_with_residual()
        self._add_failing_required_check(work_id, "AC-99")
        checks = [c["id"] for c in workflow.current_checks(self.conn, work_id).values()
                  if int(c.get("required") or 0) == 1]
        self.assertGreaterEqual(len(checks), 2)
        # 只核准一部分 → 還是不算過
        with store.tx(self.conn):
            self.conn.execute(
                "INSERT INTO threshold_approvals(id, work_id, check_id, reason,"
                " approved_by, created_at) VALUES ('TA-T1', ?, ?, '人核准', 'human', ?)",
                (work_id, checks[0], store.now()))
        ok, why = workflow.gate_satisfied(self.conn, work_id)
        self.assertFalse(ok, "只核准一部分就放行 → 放太寬了")
        self.assertIn(checks[1], why)
        # 全部核准 → 過
        with store.tx(self.conn):
            for index, check_id in enumerate(checks[1:], start=2):
                self.conn.execute(
                    "INSERT INTO threshold_approvals(id, work_id, check_id, reason,"
                    " approved_by, created_at) VALUES (?, ?, ?, '人核准', 'human', ?)",
                    ("TA-T%d" % index, work_id, check_id, store.now()))
        ok2, why2 = workflow.gate_satisfied(self.conn, work_id)
        self.assertTrue(ok2, why2)


class TestHumanDecisionIsTraceable(HumanGateHarness):
    """**人的裁決要留下可歸因的痕跡**。"""

    def test_awaiting_resolve_journals_human_actor(self):
        """`awaiting resolve` 必須寫一筆 `actor='human'` 的 journal。"""
        work_id = self._closed_work_with_residual()
        self._human_abort(work_id, "人裁決")
        row = self.conn.execute(
            "SELECT actor, detail FROM journal WHERE op = 'work.awaiting_resolved'"
            " AND target_id = ? ORDER BY seq DESC LIMIT 1", (work_id,)).fetchone()
        self.assertIsNotNone(row, "人的裁決沒有 journal 痕跡 → 分不出人裁還是代理裁")
        self.assertEqual(row["actor"], "human")
        self.assertIn("人裁決", row["detail"])


if __name__ == "__main__":
    unittest.main()
