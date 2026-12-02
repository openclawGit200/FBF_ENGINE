"""**巡檢：連續被收掉重派、卻一次都沒交件。**

**為什麼要有這一題**：實測（2026-11-27）專案結案檢視被連續收掉重派 **18 次**，
每一輪正本只留一句「逾時重派」→ 人完全看不出來真正的原因是
**交件的 MCP 工具被 deny 規則擋掉**（角色拿到提示詞卻交不回去）。

所以這一題不能只說「逾時」或「請交件」，要直接說出：
- 該呼叫**哪個 MCP 工具**、簽名長怎樣；
- **task_id** 是多少；
- 交不出去時**去哪裡看 deny**。

**判定基準**：自這張單上一次真的交件之後，被收掉重派 ≥ 3 次。
（「真的交件」以 journal／submissions 的紀錄為準——**不是** `review_count`
那種派工時就會長的計數欄位。）
"""
from __future__ import annotations

import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from fbf_engine import store  # noqa: E402
from tests.test_fbf_engine import Harness  # noqa: E402

#: 三次逾時重派（用固定時間戳 → 測試不依賴當下時間）。
STALL_TIMES = ["2026-11-27T10:00:00", "2026-11-27T11:00:00", "2026-11-27T12:00:00"]


class RedispatchHarness(Harness):
    """可以假造「逾時收掉重派」的測試底座。"""

    def _open_task(self, work_id=None, project_review_id=None):
        if project_review_id:
            sql = ("SELECT * FROM tasks WHERE project_review_id = ? AND status = 'open'"
                   " ORDER BY id DESC")
            args = (project_review_id,)
        else:
            sql = ("SELECT * FROM tasks WHERE work_id = ? AND status = 'open'"
                   " ORDER BY id DESC")
            args = (work_id,)
        return self.conn.execute(sql, args).fetchone()

    def _stall(self, task, ts):
        """假造一次「逾時收掉重派」：收掉那一棒、記一筆 `task.stalled`、補一張新單。"""
        with store.tx(self.conn):
            self.conn.execute(
                "UPDATE tasks SET status = 'cancelled', updated_at = ? WHERE id = ?",
                (ts, task["id"]))
            store.journal(self.conn, "task.stalled", task["id"],
                          session_id=task["assigned_session"],
                          detail={"role": task["assigned_role"], "idle_minutes": 30})
            # `store.journal` 寫的是「當下」時間；這裡要的是**可控**的時間戳
            # （測試要能排出「先逾時、後交件」的順序）。
            seq = self.conn.execute(
                "SELECT MAX(seq) AS s FROM journal").fetchone()["s"]
            self.conn.execute("UPDATE journal SET ts = ? WHERE seq = ?", (ts, seq))
            new_id = store.next_id(self.conn, "tasks", "T", 6)
            self.conn.execute(
                "INSERT INTO tasks(id, work_id, issue_id, milestone_id, project_review_id,"
                " post_close_id, stage, assigned_session, assigned_role, status,"
                " created_at, updated_at)"
                " VALUES (?,?,?,?,?,?,?,?,?, 'open', ?, ?)",
                (new_id, task["work_id"], task["issue_id"], task["milestone_id"],
                 task["project_review_id"], task["post_close_id"], task["stage"],
                 task["assigned_session"], task["assigned_role"], ts, ts))
        return new_id

    def _make_project_review(self):
        """造一張開著的「專案結案檢視」單（PLANNER 的席位）。"""
        with store.tx(self.conn):
            self.conn.execute(
                "INSERT INTO project_reviews(id, state, version, review_count, reason,"
                " created_at, updated_at) VALUES ('PRJ-001', 'reviewing', 1, 1, '', ?, ?)",
                (store.now(), store.now()))
            task_id = store.next_id(self.conn, "tasks", "T", 6)
            self.conn.execute(
                "INSERT INTO tasks(id, work_id, issue_id, milestone_id, project_review_id,"
                " post_close_id, stage, assigned_session, assigned_role, status,"
                " created_at, updated_at)"
                " VALUES (?,NULL,NULL,NULL,'PRJ-001',NULL, 'project_review',"
                " 'ses_planner', 'PLANNER', 'open', ?, ?)",
                (task_id, store.now(), store.now()))
        return task_id

    def _problems(self, code="redispatch_no_submit"):
        return [p for p in self.coordinator.health_check() if p["code"] == code]


class TestRedispatchNoSubmit(RedispatchHarness):
    """**連續重派卻沒交件 → 巡檢要說得出怎麼修。**"""

    def test_three_stalls_without_submission_is_reported(self):
        work_id = self.make_work()
        self.coordinator.tick()
        for ts in STALL_TIMES:
            self._stall(self._open_task(work_id), ts)
        problems = self._problems()
        self.assertEqual(len(problems), 1, "沒有抓到「連續重派卻沒交件」")
        self.assertEqual(problems[0]["kind"], "work")
        self.assertEqual(problems[0]["id"], work_id)

    def test_message_names_the_mcp_tool_and_the_task(self):
        """訊息要直接說出**該呼叫哪個工具、task_id 是多少**。"""
        work_id = self.make_work()
        self.coordinator.tick()
        for ts in STALL_TIMES:
            self._stall(self._open_task(work_id), ts)
        problem = self._problems()[0]
        self.assertIn("fbflow_report_work", problem["message"])
        self.assertIn(problem["task_id"], problem["message"])

    def test_message_points_at_the_deny_rules(self):
        """交不出去最常見的原因是 deny 擋掉 → 訊息要指路。"""
        work_id = self.make_work()
        self.coordinator.tick()
        for ts in STALL_TIMES:
            self._stall(self._open_task(work_id), ts)
        message = self._problems()[0]["message"]
        self.assertIn("deny", message)
        self.assertIn(".claude/settings.local.json", message)

    def test_project_review_names_its_own_tool(self):
        """**不同類的單叫不同的工具**——結案檢視不是 fbflow_report_work。"""
        self._make_project_review()
        for ts in STALL_TIMES:
            self._stall(self._open_task(project_review_id="PRJ-001"), ts)
        problems = self._problems()
        self.assertEqual(len(problems), 1)
        self.assertEqual(problems[0]["kind"], "project_review")
        self.assertIn("fbflow_report_project_review", problems[0]["message"])
        self.assertNotIn("fbflow_report_work", problems[0]["message"])

    def test_two_stalls_are_not_enough(self):
        """門檻以下不算問題——逾時兩次還可能只是人不在。"""
        work_id = self.make_work()
        self.coordinator.tick()
        for ts in STALL_TIMES[:2]:
            self._stall(self._open_task(work_id), ts)
        self.assertEqual(self._problems(), [])

    def test_a_submission_resets_the_count(self):
        """**交過件就重新算**——問題是「一直交不回去」，不是「歷史上曾經卡住」。"""
        work_id = self.make_work()
        self.coordinator.tick()
        for ts in STALL_TIMES:
            self._stall(self._open_task(work_id), ts)
        # 在最後一次逾時之後交件 → 後面沒再被重派 → 不算問題。
        with store.tx(self.conn):
            task = self._open_task(work_id)
            sub_id = store.next_id(self.conn, "submissions", "S", 6)
            self.conn.execute(
                "INSERT INTO submissions(id, task_id, work_id, issue_id, expected_version,"
                " session_id, stage, payload, message_id, status, gaps, created_at,"
                " updated_at) VALUES (?,?,?,NULL,1,?, 'design','{}','m','applied','[]',?,?)",
                (sub_id, task["id"], work_id, task["assigned_session"],
                 "2026-11-27T13:00:00", "2026-11-27T13:00:00"))
        self.assertEqual(self._problems(), [])

    def test_closed_work_is_not_reported(self):
        """已經收掉的舊單不再被抱怨——只管現在還開著的單。"""
        work_id = self.make_work()
        self.coordinator.tick()
        for ts in STALL_TIMES:
            self._stall(self._open_task(work_id), ts)
        with store.tx(self.conn):
            self.conn.execute("UPDATE tasks SET status = 'cancelled' WHERE work_id = ?",
                              (work_id,))
        self.assertEqual(self._problems(), [])

    def test_health_problem_is_written_to_journal_once(self):
        """**新問題寫進正本（journal）**，且不重複寫。"""
        work_id = self.make_work()
        self.coordinator.tick()
        for ts in STALL_TIMES:
            self._stall(self._open_task(work_id), ts)
        self.coordinator.tick()
        self.coordinator.tick()
        count = self.conn.execute(
            "SELECT COUNT(*) AS n FROM journal WHERE op = 'health.problem'"
            " AND detail LIKE '%redispatch_no_submit%'").fetchone()["n"]
        self.assertEqual(count, 1, "同一個問題被重複寫進正本")


if __name__ == "__main__":
    unittest.main()
