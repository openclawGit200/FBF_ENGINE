"""**完成標準即全部標準：執行者不准自加驗收條款**（2026-12-31 完整規劃 §10.9.7）。

**為什麼要有這個檔**：
驗收條款就是全部完成標準——執行者照條款做、照條款驗，
**不准自己加標準，也不准自己減標準**。
覺得標準不足，開問題單請規劃者裁決，不要在交件裡偷加。

**這個檔守四件事**：

1. **規劃者新增條款照常通過**，而且落表要記住**是誰加的**（`checks.source_role`）。
2. **非規劃者新增條款 → 退件 `check.executor_added`**，而且要**指名是哪幾條**。
3. **施工／驗收交件頂層出現 `checks` 欄位** → 出現**新編號**就退件；
   只是**引用既有編號**不擋。
4. **既有條款被原地修改 → 保留原來源角色**（不覆寫）；舊條款來源角色為空不影響結案。

**紅燈怎麼來的**：沒有守衛 → 執行者可以自己偷偷加一條好做的條款。
"""
from __future__ import annotations

import json
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from fbf_engine import store, workflow  # noqa: E402
from tests.test_fbf_engine import HANDOFF, Harness  # noqa: E402

#: **一條新條款**（交給驗收方式設計那一棒用）。
NEW_CHECK = {
    "id": "AC-02", "requirement_id": "R-001", "method": "跑測試",
    "scope": "全部", "threshold": "100%", "evidence": "out.txt",
    "required": True, "execution_kind": "test",
}


class CheckSourceRoleHarness(Harness):
    """共用輔助：走到某一棒，並且用**那一棒自己的席位**交件。"""

    def _to_acceptance_design(self):
        self.make_work()
        self.coordinator.tick()
        self.submit(workflow.DESIGN, self.design_payload(), "ses_thinker")

    def _to_build(self):
        self._to_acceptance_design()
        self.submit(workflow.ACCEPTANCE_DESIGN, self.acceptance_payload(),
                    "ses_planner")

    def _to_verify(self):
        self._to_build()
        self.submit(workflow.BUILD, self.build_payload(), "ses_worker")

    # ------------------------------------------------------------ 交件

    def _submit_stage(self, stage, payload, session_id=""):
        task = self.open_task(stage=stage)
        self.assertIsNotNone(task, "找不到 %s 階段的待辦" % stage)
        result = self.coordinator.submit_work(
            task["id"], "W-001", self.version("W-001"),
            session_id or task["assigned_session"], stage, payload, "")
        self.coordinator.tick()
        return result

    def _last_gaps(self):
        row = self.conn.execute(
            "SELECT gaps FROM submissions WHERE status = 'rejected'"
            " ORDER BY id DESC LIMIT 1").fetchone()
        return json.loads(row["gaps"] or "[]") if row else []

    def _all_gaps(self):
        gaps = []
        for row in self.conn.execute("SELECT gaps FROM submissions"):
            gaps.extend(json.loads(row["gaps"] or "[]"))
        return gaps

    def _rejection_text(self):
        """**退件紀錄裡的人可讀文字**（退件理由 ＋ 逐欄位解說）。"""
        row = self.conn.execute(
            "SELECT reason, details FROM rejection_log ORDER BY id DESC LIMIT 1"
        ).fetchone()
        if row is None:
            return ""
        return "%s %s" % (row["reason"] or "", row["details"] or "")

    def _source_role(self, check_id):
        row = self.conn.execute(
            "SELECT source_role FROM checks WHERE work_id = 'W-001' AND id = ?",
            (check_id,)).fetchone()
        return row["source_role"] if row else None

    # ------------------------------------------------------------ 改派

    def _reassign(self, stage, session_id):
        """把某一棒改派給別的 session（**角色不變、席位換人**）。"""
        task = self.open_task(stage=stage)
        self.assertIsNotNone(task, "找不到 %s 階段的待辦" % stage)
        with store.tx(self.conn):
            self.conn.execute(
                "UPDATE tasks SET assigned_session = ? WHERE id = ?",
                (session_id, task["id"]))
        return task

    def _back_to_acceptance_design(self, session_id="ses_planner"):
        """把工單放回「驗收方式設計中」，好再交一次那一棒。

        **為什麼要這樣做**：驗收方式設計那一棒在一輪流程裡只走一次；
        要驗「既有條款被原地修改時保留原來源角色」，就得能再交一次。
        """
        with store.tx(self.conn):
            self.conn.execute(
                "UPDATE tasks SET status = 'cancelled' WHERE work_id = 'W-001'"
                " AND status = 'open'")
            self.conn.execute(
                "UPDATE works SET state = ?, assigned_session = ?,"
                " assigned_role = 'PLANNER' WHERE id = 'W-001'",
                (workflow.ACCEPTANCE_DESIGN, session_id))
            task_id = store.next_id(self.conn, "tasks", "T", 6)
            self.conn.execute(
                "INSERT INTO tasks(id, work_id, stage, assigned_session, assigned_role,"
                " status, created_at, updated_at)"
                " VALUES (?, 'W-001', ?, ?, 'PLANNER', 'open', ?, ?)",
                (task_id, workflow.ACCEPTANCE_DESIGN, session_id,
                 store.now(), store.now()))
        return task_id


class CheckSourceRoleTest(CheckSourceRoleHarness):
    """**守衛本體**：執行者不准自加驗收條款。"""

    def test_a_planner_may_add_a_new_clause(self):
        """規劃者在驗收設計新增條款 → 照常通過，來源角色記成規劃者。"""
        self._to_acceptance_design()
        payload = self.acceptance_payload()
        payload["checks"].append(dict(NEW_CHECK))
        _, report = self.submit(workflow.ACCEPTANCE_DESIGN, payload, "ses_planner")
        self.assertTrue(report["applied"], report)
        self.assertEqual("PLANNER", self._source_role("AC-02"),
                         "這條是規劃者加的，來源角色要記成規劃者")

    def test_a_non_planner_may_not_add_a_clause(self):
        """**非規劃者**在驗收設計新增條款 → 退件 `check.executor_added`。"""
        self._to_acceptance_design()
        self._reassign(workflow.ACCEPTANCE_DESIGN, "ses_thinker")
        payload = self.acceptance_payload()
        payload["checks"].append(dict(NEW_CHECK))
        _, report = self.submit(workflow.ACCEPTANCE_DESIGN, payload, "ses_thinker")
        self.assertTrue(report["rejected"], report)
        self.assertIn("check.executor_added", self._last_gaps())
        self.assertIn("AC-02", self._rejection_text(),
                      "退件要指名新增了哪一條")

    def test_modifying_an_existing_clause_does_not_trigger_this_guard(self):
        """**只修改既有條款**不觸發本守衛（仍受既有門檻守衛管）。

        **前提**：要先有「既有條款」才談得上「修改」——
        規格 §10.9.7 的判準是「交件裡出現目前條款清單（`current_checks`）沒有的條款編號」，
        第一次驗收設計時清單還是空的，那時任何條款都算「新增」。
        所以這裡先讓規劃者把 AC-01 定下來，再用非規劃者去改它。
        """
        self._to_acceptance_design()
        self.submit(workflow.ACCEPTANCE_DESIGN, self.acceptance_payload(),
                    "ses_planner")
        self._back_to_acceptance_design("ses_thinker")
        payload = self.acceptance_payload()
        payload["checks"][0]["scope"] = "主要流程"
        _, report = self.submit(workflow.ACCEPTANCE_DESIGN, payload, "ses_thinker")
        self.assertTrue(report["applied"], report)
        self.assertNotIn("check.executor_added", self._last_gaps(),
                         "只改既有條款不是自加標準")

    def test_a_builder_may_not_add_a_clause(self):
        """施工者在施工交件附新條款 → 退件 `check.executor_added` 並指名條款。"""
        self._to_build()
        payload = self.build_payload()
        payload["checks"] = [dict(NEW_CHECK, id="AC-99")]
        _, report = self.submit(workflow.BUILD, payload, "ses_worker")
        self.assertTrue(report["rejected"], report)
        self.assertIn("check.executor_added", self._last_gaps())
        self.assertIn("AC-99", self._rejection_text(),
                      "退件要指名新增了哪一條")

    def test_a_verifier_may_not_add_a_clause(self):
        """驗收者在驗收交件附新條款 → 退件 `check.executor_added`。"""
        self._to_verify()
        payload = self.verify_payload()
        payload["checks"] = [dict(NEW_CHECK, id="AC-98")]
        _, report = self.submit(workflow.VERIFY, payload, "ses_thinker")
        self.assertTrue(report["rejected"], report)
        self.assertIn("check.executor_added", self._last_gaps())
        self.assertIn("AC-98", self._rejection_text(),
                      "退件要指名新增了哪一條")

    def test_a_builder_may_reference_an_existing_clause(self):
        """施工交件**引用既有條款編號** → 不擋。"""
        self._to_build()
        payload = self.build_payload()
        payload["checks"] = [dict(NEW_CHECK, id="AC-01")]
        _, report = self.submit(workflow.BUILD, payload, "ses_worker")
        self.assertTrue(report["applied"], report)
        self.assertNotIn("check.executor_added", self._last_gaps())

    def test_an_issue_suggesting_a_new_clause_is_not_blocked(self):
        """執行者**開問題單**建議新條款 → 不擋（那是正規出口）。"""
        self._to_build()
        issue_id = self.coordinator.create_issue(
            "W-001", "ses_worker", "WORKER", "needs_decision",
            "驗收條款不足", "fbf_engine/workflow.py", "讀了現有條款",
            "照現有條款做不出來這個產出",
            "建議新增條款 AC-03：產出必須附量測數據",
            "新增條款 AC-03 並由規劃者裁決")
        self.assertTrue(issue_id, "問題單要開得起來")
        row = self.conn.execute(
            "SELECT question FROM issues WHERE id = ?", (issue_id,)).fetchone()
        self.assertIn("AC-03", row["question"])
        self.assertNotIn("check.executor_added", self._all_gaps(),
                         "開問題單不是自加標準，不該被這條守衛擋")

    def test_the_source_role_is_kept_when_an_existing_clause_is_modified(self):
        """既有條款被原地修改 → **保留原來源角色**（不覆寫）。"""
        self._to_acceptance_design()
        payload = self.acceptance_payload()
        payload["checks"].append(dict(NEW_CHECK))
        self.submit(workflow.ACCEPTANCE_DESIGN, payload, "ses_planner")
        self.assertEqual("PLANNER", self._source_role("AC-02"))
        # **換一個人改這一條**（改成只動 scope、門檻不動）。
        self._back_to_acceptance_design("ses_thinker")
        modified = self.acceptance_payload()
        modified["checks"].append(dict(NEW_CHECK, scope="主要流程"))
        _, report = self.submit(workflow.ACCEPTANCE_DESIGN, modified, "ses_thinker")
        self.assertTrue(report["applied"], report)
        self.assertEqual(
            "PLANNER", self._source_role("AC-02"),
            "既有條款被改時要保留原來源角色，不覆寫成改的人",
        )

    def test_a_clause_without_a_source_role_does_not_block_the_close(self):
        """舊條款來源角色為空 → 結案不受影響（不追溯）。"""
        self._to_build()
        self.submit(workflow.BUILD, self.build_payload(), "ses_worker")
        self.submit(workflow.VERIFY, self.verify_payload(), "ses_thinker")
        with store.tx(self.conn):
            self.conn.execute(
                "UPDATE checks SET source_role = NULL WHERE work_id = 'W-001'")
        payload = {"action": "close", "close_reason": "驗收已通過",
                   "handoff": HANDOFF}
        _, report = self.submit(workflow.ADJUDICATE, payload, "ses_planner")
        self.assertTrue(report["applied"], report)


if __name__ == "__main__":
    unittest.main()
