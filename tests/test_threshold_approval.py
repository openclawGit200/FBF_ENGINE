"""**「人已核准的門檻修訂」**（2026-11-30，補引擎缺口②）。

**問題**：「門檻不得降低」這條規則是對的——它防止 agent 自己把驗收標準放水。
但有些門檻是**結構性不可達**的：實例是 macOS TCC 擋掉 launchd agent 讀
`~/Documents`，「launchd 常駐」這條門檻在這台機器**永遠過不了**。
規則沒有出路 → agent 不能改（規則擋）、不改又過不了（門檻擋）→ 單子僵住。

**這裡釘住那條出路**，而且釘住它**沒有削弱原規則**：

1. 沒有人的核准 → **照舊擋**（門檻不得降低、required 不得改成 false）。
2. 人核准一次 → **只放行那一次**修訂（用掉就失效）。
3. 核准只影響**那張單的那幾條 check**（不外溢到別張單、別條 check）。
4. 退件說明要**講出人要走的那一步**（可複製的命令），不是只丟一個缺口代碼。
5. 核准必須有原因、必須指向真的存在的 check。
"""
from __future__ import annotations

import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from fbf_engine import store, workflow  # noqa: E402
from tests.test_fbf_engine import HANDOFF, Harness  # noqa: E402


class TestThresholdApproval(Harness):
    """門檻放寬的唯一出路＝**人核准一次**。"""

    # ------------------------------------------------------------ 準備

    def _to_acceptance_revision(self, work_id="W-001"):
        """走到「已經有驗收結果、而且又回到驗收方式設計中」。

        走的是**真的迴圈**（兩輪退回 → 再檢討 → 回到驗收方式設計），
        不是手改資料庫 → 測的是引擎實際會遇到的情況。
        """
        self.make_work()
        self.coordinator.tick()
        self.submit(workflow.DESIGN, self.design_payload(), "ses_thinker")
        self.submit(workflow.ACCEPTANCE_DESIGN, self.acceptance_payload(), "ses_planner")
        self.submit(workflow.BUILD, self.build_payload(), "ses_worker")
        self.submit(workflow.VERIFY, self.verify_payload(), "ses_thinker")
        rework = {"action": "rework", "rework_reason": "驗收方式訂錯了",
                  "rework_type": workflow.REWORK_TYPE_ACCEPTANCE, "handoff": HANDOFF}
        for round_no in (1, 2):
            self.submit(workflow.ADJUDICATE, rework, "ses_planner")
            self._submit_rework_design("改驗收方式",
                                       contexts=("ctx-c%d" % round_no, "ctx-d%d" % round_no))
            self.submit(workflow.REWORK_BUILD, self.build_payload(), "ses_worker")
            self.submit(workflow.VERIFY, self.verify_payload(), "ses_thinker")
        review = {"action": "review", "diagnosis": "acceptance", "remedy": "revise",
                  "handoff": HANDOFF}
        self.submit(workflow.ADJUDICATE, review, "ses_planner")
        self.assertEqual(self.state(work_id), workflow.ACCEPTANCE_DESIGN)

    def _lowered_payload(self, threshold="50%"):
        payload = self.acceptance_payload()
        payload["checks"][0]["threshold"] = threshold
        return payload

    def _last_rejected(self):
        """最近一次退件（**退件明細在 `rejection_log`**，不在 `submissions`）。"""
        return self.conn.execute(
            "SELECT gaps, details FROM rejection_log ORDER BY id DESC LIMIT 1").fetchone()

    def _insert_check(self, work_id, check_id, threshold="100%"):
        """直接放一條 check 進正本（測「核准不外溢」用，不必走完整迴圈）。"""
        with store.tx(self.conn):
            self.conn.execute(
                "INSERT INTO checks(work_id, id, requirement_id, method, scope, threshold,"
                " evidence, required, execution_kind, created_at)"
                " VALUES (?,?,?,?,?,?,?,?,?,?)",
                (work_id, check_id, "R-001", "跑測試", "全部", threshold,
                 "out.txt", 1, "test", store.now()))

    # ------------------------------------------------------------ 規則沒被削弱

    def test_without_approval_the_threshold_is_still_blocked(self):
        """**沒有核准 → 照舊擋。**（這條規則還在）"""
        self._to_acceptance_revision()
        self.submit(workflow.ACCEPTANCE_DESIGN, self._lowered_payload(), "ses_planner")
        row = self._last_rejected()
        self.assertIsNotNone(row, "應該被退件")
        self.assertIn(workflow.GAP_CHECK_THRESHOLD_LOWERED, row["gaps"])

    def test_without_approval_required_cannot_be_dropped(self):
        """**沒有核准 → required 也不准改成 false。**"""
        self._to_acceptance_revision()
        payload = self.acceptance_payload()
        payload["checks"][0]["required"] = False
        self.submit(workflow.ACCEPTANCE_DESIGN, payload, "ses_planner")
        row = self._last_rejected()
        self.assertIsNotNone(row, "應該被退件")
        self.assertIn(workflow.GAP_CHECK_REQUIRED_DOWNGRADED, row["gaps"])

    # ------------------------------------------------------------ 出路

    def test_human_approval_lets_that_one_revision_through(self):
        """**人核准一次 → 那一次修訂放行。**"""
        self._to_acceptance_revision()
        result = self.coordinator.approve_threshold_revision(
            "W-001", ["AC-01"], "launchd 在這台機器被 TCC 擋住，這條門檻不可達")
        self.assertTrue(result["ok"], result)
        _, report = self.submit(workflow.ACCEPTANCE_DESIGN,
                                self._lowered_payload(), "ses_planner")
        self.assertTrue(report["applied"], report)
        row = self.conn.execute(
            "SELECT threshold FROM checks WHERE work_id = 'W-001' AND id = 'AC-01'"
        ).fetchone()
        self.assertEqual(row["threshold"], "50%")

    def test_approval_is_consumed_after_one_use(self):
        """**一次核准只對一次修訂有效**——用掉就要再核准。"""
        self._to_acceptance_revision()
        self.coordinator.approve_threshold_revision("W-001", ["AC-01"], "不可達")
        self.submit(workflow.ACCEPTANCE_DESIGN, self._lowered_payload(), "ses_planner")
        self.assertEqual(workflow.threshold_approvals(self.conn, "W-001"), {},
                         "核准用掉後就不該再留著")
        row = self.conn.execute(
            "SELECT used_at FROM threshold_approvals WHERE work_id = 'W-001'"
            " AND check_id = 'AC-01'").fetchone()
        self.assertIsNotNone(row["used_at"], "用掉的核准要記 used_at")

    def test_approval_covers_required_downgrade_too(self):
        """**核准也涵蓋 required 改成 false**（同一條 check 的驗收方式修訂）。"""
        self._to_acceptance_revision()
        self.coordinator.approve_threshold_revision("W-001", ["AC-01"], "不可達")
        payload = self.acceptance_payload()
        payload["checks"][0]["required"] = False
        _, report = self.submit(workflow.ACCEPTANCE_DESIGN, payload, "ses_planner")
        self.assertTrue(report["applied"], report)

    # ------------------------------------------------------------ 不外溢

    def test_approval_does_not_cover_another_check(self):
        """**核准 AC-01 不代表 AC-02 也能放寬。**"""
        self._to_acceptance_revision()
        self._insert_check("W-001", "AC-02", "100%")
        self.coordinator.approve_threshold_revision("W-001", ["AC-01"], "只核准 AC-01")
        payload = self.acceptance_payload()
        payload["checks"].append(
            {"id": "AC-02", "requirement_id": "R-001", "method": "跑測試",
             "scope": "全部", "threshold": "10%", "evidence": "out.txt",
             "required": True, "execution_kind": "test"})
        gaps, _ = workflow.check_stage(self.conn,
                                       workflow.load_work(self.conn, "W-001"),
                                       workflow.ACCEPTANCE_DESIGN, payload)
        self.assertIn(workflow.GAP_CHECK_THRESHOLD_LOWERED, gaps,
                      "AC-02 沒有核准 → 照舊要擋")

    def test_approval_does_not_apply_to_another_work(self):
        """**核准 W-001 不代表 W-002 也能放寬。**"""
        self._to_acceptance_revision()
        self.coordinator.approve_threshold_revision("W-001", ["AC-01"], "只核准 W-001")
        self.make_work()                     # → W-002
        self._insert_check("W-002", "AC-01", "100%")
        payload = self._lowered_payload()
        gaps, _ = workflow.check_stage(self.conn,
                                       workflow.load_work(self.conn, "W-002"),
                                       workflow.ACCEPTANCE_DESIGN, payload)
        self.assertIn(workflow.GAP_CHECK_THRESHOLD_LOWERED, gaps,
                      "W-002 沒有核准 → 照舊要擋")

    # ------------------------------------------------------------ 核准這件事本身

    def test_approval_requires_a_reason(self):
        """**核准要寫原因**——「為什麼這條門檻不可達」是核准的一部分。"""
        self._to_acceptance_revision()
        result = self.coordinator.approve_threshold_revision("W-001", ["AC-01"], "  ")
        self.assertFalse(result["ok"])
        self.assertEqual(result["code"], "reason.missing")

    def test_approval_rejects_an_unknown_check(self):
        """**不能核准不存在的 check**（否則會有永遠用不掉的核准）。"""
        self._to_acceptance_revision()
        result = self.coordinator.approve_threshold_revision("W-001", ["AC-99"], "不可達")
        self.assertFalse(result["ok"])
        self.assertEqual(result["code"], "check.missing")

    def test_approval_is_recorded_in_the_journal(self):
        """**核准要留下痕跡**（誰、何時、為什麼）。"""
        self._to_acceptance_revision()
        self.coordinator.approve_threshold_revision(
            "W-001", ["AC-01"], "TCC 擋掉 launchd", actor="human")
        row = self.conn.execute(
            "SELECT actor, detail FROM journal WHERE op = 'threshold.approve'"
            " ORDER BY seq DESC LIMIT 1").fetchone()
        self.assertIsNotNone(row, "journal 要有 threshold.approve")
        self.assertEqual(row["actor"], "human")
        self.assertIn("TCC", row["detail"])

    def test_the_revision_is_recorded_when_it_is_applied(self):
        """**實際套用修訂時要再記一次**（舊門檻 → 新門檻）。"""
        self._to_acceptance_revision()
        self.coordinator.approve_threshold_revision("W-001", ["AC-01"], "不可達")
        self.submit(workflow.ACCEPTANCE_DESIGN, self._lowered_payload(), "ses_planner")
        row = self.conn.execute(
            "SELECT detail FROM journal WHERE op = 'threshold.revised'"
            " ORDER BY seq DESC LIMIT 1").fetchone()
        self.assertIsNotNone(row, "journal 要有 threshold.revised")
        self.assertIn("100%", row["detail"])
        self.assertIn("50%", row["detail"])

    # ------------------------------------------------------------ 退件說明

    def test_rejection_note_carries_the_human_command(self):
        """**退件說明要講出人要走的那一步**——否則 agent 只會一直回報。

        live 實測（11-28）：PLANNER 遇到沒有出路的規則時，
        花了 7 分鐘讀引擎原始碼 debug；它需要的是一條**可複製的命令**。
        """
        self._to_acceptance_revision()
        self.submit(workflow.ACCEPTANCE_DESIGN, self._lowered_payload(), "ses_planner")
        row = self._last_rejected()
        self.assertIsNotNone(row)
        self.assertIn("threshold approve", row["details"])
        self.assertIn("--work W-001", row["details"])
        self.assertIn("--check AC-01", row["details"])


if __name__ == "__main__":
    unittest.main()
