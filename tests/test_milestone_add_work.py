"""**修里程碑補單**（2025-12-31 完整規劃 §4.6）。

**現況的洞**（規劃 §4.6 的原話）：
> 里程碑檢視的補單動作呼叫建單時沒傳驗證層，需求有層級宣告時必拋錯；
> 而且里程碑狀態先改、檢視次數先扣，才呼叫建單，拋錯時狀態已不一致，
> 重試還吃掉一次檢視額度。專案檢視同一條路已修過（透傳加預設需求層），
> 里程碑沒比照。

**這個檔守兩件事**：
1. **需求有層宣告時里程碑補單成功**（驗證層透傳）。
2. **補單失敗時里程碑狀態與檢視次數不變**（查資料庫斷言）。
"""
from __future__ import annotations

import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from fbf_engine import store, workflow  # noqa: E402
from tests.test_fbf_engine import Harness  # noqa: E402


class MilestoneAddWorkHarness(Harness):
    """共用輔助：把里程碑推到檢視中。"""

    def closed_work(self, milestone_id=""):
        work_id = self.make_work(milestone_id=milestone_id)
        self.coordinator.tick()
        self.submit(workflow.DESIGN, self.design_payload(), "ses_thinker")
        self.submit(workflow.ACCEPTANCE_DESIGN, self.acceptance_payload(), "ses_planner")
        self.submit(workflow.BUILD, self.build_payload(), "ses_worker")
        self.submit(workflow.VERIFY, self.verify_payload(), "ses_thinker")
        self.submit(workflow.ADJUDICATE,
                    {"action": "close", "close_reason": "完成", "handoff": self.handoff()},
                    "ses_planner")
        return work_id

    def handoff(self):
        from tests.test_fbf_engine import HANDOFF
        return HANDOFF

    def review_task(self):
        task = self.conn.execute(
            "SELECT * FROM tasks WHERE stage = 'milestone_review' AND status = 'open'"
        ).fetchone()
        self.assertIsNotNone(task, "找不到里程碑檢視單")
        return task

    def milestone_state(self, milestone_id):
        row = self.conn.execute(
            "SELECT state, review_count FROM milestones WHERE id = ?",
            (milestone_id,)).fetchone()
        return row["state"], int(row["review_count"] or 0)


class TestMilestoneAddWork(MilestoneAddWorkHarness):
    """**里程碑補單**。"""

    def test_需求有層宣告時里程碑補單成功(self):
        """**驗證層要透傳**（比照專案檢視那條）→ 否則這條路結構性失敗。"""
        milestone_id = self.coordinator.create_milestone(1, "A", "第一段成果", ["R-001"])
        self.closed_work(milestone_id)
        # 需求宣告了驗證層 → 建單守衛會擋「沒宣告層級」的呼叫。
        with store.tx(self.conn):
            self.conn.execute(
                "UPDATE requirements SET validation_layers = '[\"logic\"]'"
                " WHERE id = 'R-001'")
        self.coordinator.tick()
        task = self.review_task()
        result = self.coordinator.apply_milestone_review(
            task["id"], milestone_id, 1, "ses_planner", workflow.MS_ADD_WORK,
            "還有一段沒做完，補一張工單",
            [{"title": "補的那張", "requirement_id": "R-001",
              "content": "把剩下的做完", "expected_outputs": [{"name": "out9.txt"}]}])
        self.assertTrue(result.get("ok"), result)
        rows = self.conn.execute(
            "SELECT id, validation_layers FROM works WHERE title = '補的那張'"
        ).fetchall()
        self.assertEqual(len(rows), 1, "補的工單要真的建出來")
        self.assertIn("logic", rows[0]["validation_layers"],
                      "驗證層要透傳（需求宣告的層）")

    def test_補單失敗時里程碑狀態與檢視次數不變(self):
        """**建單失敗不該動里程碑狀態**（原順序：先改狀態、再建單 → 不一致）。"""
        milestone_id = self.coordinator.create_milestone(1, "A", "第一段成果", ["R-001"])
        self.closed_work(milestone_id)
        self.coordinator.tick()
        task = self.review_task()
        before = self.milestone_state(milestone_id)
        result = self.coordinator.apply_milestone_review(
            task["id"], milestone_id, 1, "ses_planner", workflow.MS_ADD_WORK,
            "補單但會失敗",
            [{"title": "壞掉的補單", "requirement_id": "R-999",
              "content": "指向不存在需求", "expected_outputs": []}])
        self.assertFalse(result.get("ok"), "建單失敗要回錯誤")
        self.assertEqual(result.get("code"), "work.create_failed")
        after = self.milestone_state(milestone_id)
        self.assertEqual(after, before,
                         "建單失敗 → 里程碑狀態與檢視次數都不該變")
        n = self.conn.execute(
            "SELECT COUNT(*) AS n FROM works WHERE title = '壞掉的補單'"
        ).fetchone()["n"]
        self.assertEqual(int(n), 0, "建單失敗 → 不留半套工單")

    def test_補單成功會扣一次檢視額度(self):
        """**補工單檢視最多兩次**（既有上限不變）→ 補單成功才扣。"""
        milestone_id = self.coordinator.create_milestone(1, "A", "第一段成果", ["R-001"])
        self.closed_work(milestone_id)
        self.coordinator.tick()
        task = self.review_task()
        before = self.milestone_state(milestone_id)
        result = self.coordinator.apply_milestone_review(
            task["id"], milestone_id, 1, "ses_planner", workflow.MS_ADD_WORK,
            "補一張",
            [{"title": "補的那張", "requirement_id": "R-001",
              "content": "做", "expected_outputs": [{"name": "out9.txt"}]}])
        self.assertTrue(result.get("ok"), result)
        after = self.milestone_state(milestone_id)
        self.assertEqual(after[1], before[1] + 1, "補單成功 → 檢視次數加一")
        self.assertEqual(after[0], workflow.MS_OPEN, "補單 → 留在本段")


if __name__ == "__main__":
    unittest.main()
