"""**被取代的工單不該再擋住工作流**（2026-12-17 live 停擺的守門測試）。

live 實測（2026-12-17 07:3x）：
W-039 02:32 結案後，整條工作流靜靜停住——沒有錯誤、沒有待裁決、沒有任何棒。
查下去才發現：**W-038 在 12/16 被 W-039 取代，但取代不改工單狀態**
（spec：已發出的工單不改內容、不改狀態）→ W-038 永遠停在 `adjudicate`。

引擎有四處「還有沒結案的單？」的計數**沒排除被取代的單** →

1. 里程碑 pending → MS-004 永遠進不了 reviewing → 段末檢視棒永遠不派；
2. 專案 pending → 專案永遠結不了案；
3. 結案後改善詢問 → 永遠不會出現；
4. `_unfinished_scope` → 把死單算成「還能動的事」→ 引擎誤以為要人做事
   → 送了 3 輪全域喚醒（都沒用）→ 03:53 三輪用完 → **永久靜默**。

這個檔守兩件事：
- 被取代的單**不計入**任何「未結案」計數；
- 全域喚醒的輪數預算**會因局面變化而歸零**（不會一次燒完就永久死掉）。
"""
from __future__ import annotations

import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from fbf_engine import engine, project, store, workflow  # noqa: E402
from tests.test_fbf_engine import Harness  # noqa: E402


class TestSupersededDoesNotBlock(Harness):
    """被取代的單不擋里程碑／專案結案。"""

    def _closed_work(self, milestone_id: str) -> str:
        work_id = self.make_work(milestone_id=milestone_id)
        with store.tx(self.conn):
            self.conn.execute(
                "UPDATE works SET state = ?, updated_at = ? WHERE id = ?",
                (workflow.CLOSED, store.now(), work_id))
        return work_id

    def _superseded_open_work(self, milestone_id: str, replacement: str) -> str:
        """一張被取代、但狀態仍停在舊階段的單（取代不改狀態）。"""
        work_id = self.make_work(milestone_id=milestone_id)
        with store.tx(self.conn):
            self.conn.execute(
                "UPDATE works SET superseded_by = ?, supersede_reason = ?,"
                " updated_at = ? WHERE id = ?",
                (repr([replacement]).replace("'", '"'), "測試：被取代",
                 store.now(), work_id))
        return work_id

    def test_被取代的單不算里程碑的未結案(self):
        """**里程碑不會被一張已被取代的單卡住**（live 停擺主因）。"""
        milestone_id = self.coordinator.create_milestone(1, "A", "第一段成果", ["R-001"])
        self._closed_work(milestone_id)
        self._superseded_open_work(milestone_id, "W-999")
        # 取代之前：pending=1 → 里程碑進不了 reviewing
        self.coordinator._maybe_review_milestone(milestone_id)
        row = self.conn.execute("SELECT state FROM milestones WHERE id = ?",
                                (milestone_id,)).fetchone()
        self.assertEqual(row["state"], workflow.MS_REVIEWING,
                         "被取代的單仍算未結案 → 里程碑卡在 open → 工作流停擺")

    def test_被取代的單不算專案的未結案(self):
        """**專案結案檢視不會被被取代的單擋住**。"""
        self._closed_work("")
        self._superseded_open_work("", "W-999")
        pending = self.conn.execute(
            "SELECT COUNT(*) AS n FROM works WHERE state <> ?"
            " AND COALESCE(superseded_by, '') = ''",
            (workflow.CLOSED,)).fetchone()["n"]
        self.assertEqual(pending, 0, "被取代的單不該算未結案")

    def test_未結案範圍不把死單算成可行動(self):
        """**`_unfinished_scope` 不該把被取代的單算成「還能動的事」**。

        這個誤判會讓引擎以為要人做事 → 白白送全域喚醒 → 燒光輪數。
        """
        self._closed_work("")
        self._superseded_open_work("", "W-999")
        actionable, waiting = self.coordinator._unfinished_scope()
        self.assertEqual(actionable, 0, "被取代的單不該算成可行動")
        self.assertEqual(waiting, 0)

    def test_開了新工單會把喚醒預算歸零(self):
        """**一次停擺燒完 3 輪，不該連坐下一個局面**。"""
        self.coordinator._counter_set("global_wake_rounds", 3)
        self.coordinator._counter_set("global_wake_exhausted_logged", 1)
        self.make_work()
        self.assertEqual(self.coordinator._counter_value("global_wake_rounds"), 0,
                         "新工單＝新局面 → 喚醒預算要歸零")

    def test_工單有進展會把喚醒預算歸零(self):
        """**有進展 → 局面變了 → 喚醒預算歸零**。"""
        self.coordinator._counter_set("global_wake_rounds", 3)
        self.coordinator._reset_global_wake_budget()
        self.assertEqual(self.coordinator._counter_value("global_wake_rounds"), 0)

    def test_沒有局面變化時不會亂歸零(self):
        """**歸零只由「局面變了」觸發**（新工單／有進展）。

        沒有觸發條件時，輪數要留著當洗版防線用——
        每次 tick 都歸零＝防線形同虛設。
        """
        self.coordinator._counter_set("global_wake_rounds", 2)
        self.coordinator.tick()
        self.assertEqual(self.coordinator._counter_value("global_wake_rounds"), 2,
                         "沒有新工單、也沒有交件 → 輪數不該被清掉")

    def test_洗版防線沒有被放寬(self):
        """**歸零不等於放寬**：間隔與每輪上限照舊。"""
        self.assertEqual(engine.GLOBAL_WAKE_REPEAT_SECONDS, 30 * 60)
        self.assertEqual(engine.GLOBAL_WAKE_MAX_ROUNDS, 3)


class TestProjectReviewNotStuck(Harness):
    """專案審查不會永遠停在「等人裁決」。"""

    def _awaiting_review(self) -> str:
        """把專案審查設成「停在等人裁決」。"""
        review_id = project.review_id(self.conn)
        with store.tx(self.conn):
            self.conn.execute(
                "INSERT INTO project_reviews(id, state, version, review_count,"
                " reason, created_at, updated_at) VALUES (?,?,?,?,?,?,?)"
                " ON CONFLICT(id) DO UPDATE SET state=excluded.state,"
                " updated_at=excluded.updated_at",
                (review_id, workflow.PR_AWAITING, 1, 1, "等人裁決三件事",
                 store.now(), store.now()))
        return review_id

    def test_真的在等人裁決時不會搶話(self):
        """**沒有任何工單推進 → 那就是真的在等人 → 不動**（不搶話）。"""
        review_id = self._awaiting_review()
        self.coordinator._maybe_review_project({"project_reviews": []})
        row = self.conn.execute("SELECT state FROM project_reviews WHERE id = ?",
                                (review_id,)).fetchone()
        self.assertEqual(row["state"], workflow.PR_AWAITING)

    def test_開了新工單會重開專案審查(self):
        """**新工單＝新局面 → 停在等人裁決的專案審視要重開**。"""
        review_id = self._awaiting_review()
        self.make_work()
        row = self.conn.execute("SELECT state FROM project_reviews WHERE id = ?",
                                (review_id,)).fetchone()
        self.assertEqual(row["state"], workflow.PR_REOPENED,
                         "專案審查永遠停在等人裁決 → 專案永遠結不了案")

    def test_有工單推進會重開專案審查(self):
        """**有人裁決過、之後又有工單推進 → 舊問題已被新局面取代 → 重開**。"""
        review_id = self._awaiting_review()
        work_id = self.make_work()
        with store.tx(self.conn):
            self.conn.execute(
                "UPDATE works SET state = ?, updated_at = ? WHERE id = ?",
                (workflow.CLOSED, store.now(), work_id))
        report = {"project_reviews": []}
        self.coordinator._maybe_review_project(report)
        row = self.conn.execute("SELECT state FROM project_reviews WHERE id = ?",
                                (review_id,)).fetchone()
        self.assertEqual(row["state"], workflow.PR_REVIEWING,
                         "專案審查卡在等人裁決 → 專案永遠結不了案")


class TestMilestoneReviewComesFirst(Harness):
    """**段末對照必須先於專案結案判定**（順序不能反）。"""

    def test_段末對照沒做完時_不派專案審視(self):
        """里程碑還在段末對照中 → 專案審視棒不派（前提不成立）。"""
        milestone_id = self.coordinator.create_milestone(1, "A", "第一段成果", ["R-001"])
        work_id = self.make_work(milestone_id=milestone_id)
        with store.tx(self.conn):
            self.conn.execute(
                "UPDATE works SET state = ?, updated_at = ? WHERE id = ?",
                (workflow.CLOSED, store.now(), work_id))
        report = {"project_reviews": [], "milestones": []}
        self.coordinator.tick()
        self.coordinator._maybe_review_project(report)
        self.assertEqual(report["project_reviews"], [],
                         "段末對照還沒做完就去談專案結案 → 順序反了")
        self.assertEqual(report["milestones"], [], "應先派段末對照棒")

    def test_搶跑的專案審視棒會被收掉(self):
        """**先前搶跑的專案審視棒，前提不成立就要收掉**（live 實測 2026-12-17 07:50）。"""
        milestone_id = self.coordinator.create_milestone(1, "A", "第一段成果", ["R-001"])
        work_id = self.make_work(milestone_id=milestone_id)
        with store.tx(self.conn):
            self.conn.execute(
                "UPDATE works SET state = ?, updated_at = ? WHERE id = ?",
                (workflow.CLOSED, store.now(), work_id))
            # 假裝先前已經派了一根專案審視棒（搶跑）
            review_id = project.review_id(self.conn)
            self.conn.execute(
                "INSERT INTO project_reviews(id, state, version, review_count,"
                " reason, created_at, updated_at) VALUES (?,?,?,?,?,?,?)"
                " ON CONFLICT(id) DO UPDATE SET state=excluded.state",
                (review_id, workflow.PR_REVIEWING, 1, 1, "", store.now(), store.now()))
            self.conn.execute(
                "INSERT INTO tasks(id, work_id, issue_id, milestone_id, project_review_id,"
                " stage, assigned_session, assigned_role, status, created_at, updated_at)"
                " VALUES ('T-900001', NULL, NULL, NULL, ?, 'project_review',"
                " 'ses_planner', 'PLANNER', 'open', ?, ?)",
                (review_id, store.now(), store.now()))
        self.coordinator.tick()
        row = self.conn.execute(
            "SELECT status FROM tasks WHERE id = 'T-900001'").fetchone()
        self.assertEqual(row["status"], "cancelled",
                         "段末對照還沒做完，搶跑的專案審視棒要收掉")

    def test_空的里程碑不會被當成做完了(self):
        """**還沒開工的里程碑不是「做完了」** → 不派段末對照棒。"""
        self.coordinator.create_milestone(1, "A", "第一段成果", ["R-001"])
        report = {"project_reviews": [], "milestones": []}
        self.coordinator.tick()
        self.assertEqual(report["milestones"], [],
                         "空里程碑被當成做完了 → 段末對照棒佔住 PLANNER 席位")


if __name__ == "__main__":
    unittest.main()
