"""**工單前線**（2026-12-31 完整規劃 §4.1）。

**這組測試守什麼**：
一張工單在**工單前線**上，當且僅當它
1. 狀態是待辦（`workflow.BACKLOG`）、
2. **未被取代**（也沒被取消）、
3. `depends_on` 裡的**全部**工單都已結案。

**紅燈怎麼來的**：§4.1a 之前引擎沒有 `work_frontier()` → 呼叫就炸。
"""
from __future__ import annotations

import json
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from fbf_engine import engine, store, workflow  # noqa: E402
from tests.test_fbf_engine import HANDOFF, Harness  # noqa: E402


class FrontierHarness(Harness):
    """共用輔助：開工單、把工單走完（結案）。"""

    def make_work(self, title="測試工單", depends_on=None, milestone_id=""):
        return self.coordinator.create_work(
            title, "R-001", "把東西做出來", [{"name": "out.txt"}],
            milestone_id, depends_on=depends_on)

    def close_work(self, work_id):
        """**把一張工單走完五棒、結案**。"""
        self.coordinator.tick()
        self.submit(workflow.DESIGN, self.design_payload(), "ses_thinker",
                    work_id=work_id)
        self.submit(workflow.ACCEPTANCE_DESIGN, self.acceptance_payload(),
                    "ses_planner", work_id=work_id)
        self.submit(workflow.BUILD, self.build_payload(), "ses_worker",
                    work_id=work_id)
        self.submit(workflow.VERIFY, self.verify_payload(), "ses_thinker",
                    work_id=work_id)
        self.submit(workflow.ADJUDICATE,
                    {"action": "close", "close_reason": "完成", "handoff": HANDOFF},
                    "ses_planner", work_id=work_id)

    def mark_superseded(self, work_id, replacements=("W-999",)):
        """**直接把一張工單標成「已被取代」**（測試用）。

        **為什麼不呼叫 `supersede_work`**：那條路徑會**拒絕**取代「還有未結案下遊」
        的工單（要先換掉下游）→ 規格 §4.1 的「前置被取代」這個狀態
        **走工具走不出來**。但規則本身仍要成立（舊資料、或別條路徑寫進去的狀態）
        → 這裡直接寫正本。
        """
        with store.tx(self.conn):
            self.conn.execute(
                "UPDATE works SET superseded_by = ?, supersede_reason = ?,"
                " updated_at = ? WHERE id = ?",
                (json.dumps(list(replacements)), "測試：前置被取代",
                 store.now(), work_id))

    def frontier_ids(self):
        return [str(item["id"]) for item in engine.work_frontier(self.conn)]


class TestWorkFrontier(FrontierHarness):

    def test_a_work_whose_predecessor_is_not_closed_is_not_on_the_frontier(self):
        """**前置未結案 → 不在前線**（規格 §4.1）。"""
        first = self.make_work("第一張")
        second = self.make_work("第二張", depends_on=[first])
        frontier = self.frontier_ids()
        self.assertIn(first, frontier)
        self.assertNotIn(second, frontier,
                         "前置還沒結案 → 這張不該在前線")

    def test_a_work_whose_predecessor_is_superseded_is_not_on_the_frontier(self):
        """**前置被取代 → 不在前線**（規格 §4.1）。"""
        first = self.make_work("第一張")
        second = self.make_work("第二張", depends_on=[first])
        self.mark_superseded(first)
        frontier = self.frontier_ids()
        self.assertNotIn(second, frontier,
                         "前置被取代 → 這張不該在前線")

    def test_a_cancelled_predecessor_also_blocks_the_frontier(self):
        """**前置被取消（純取消）→ 也不在前線**。

        取消的單 `superseded_by` 是空陣列 `"[]"`（不是空字串）——
        引擎既有的「活著」判定（`COALESCE(superseded_by, '') = ''`）
        把它算成**不在** → 前線也不該有它的下遊。
        """
        first = self.make_work("第一張")
        second = self.make_work("第二張", depends_on=[first])
        with store.tx(self.conn):
            self.conn.execute(
                "UPDATE works SET superseded_by = ?, supersede_reason = ?,"
                " updated_at = ? WHERE id = ?",
                ("[]", "測試：前置被取消", store.now(), first))
        self.assertNotIn(second, self.frontier_ids())

    def test_a_work_whose_predecessors_are_all_closed_is_on_the_frontier(self):
        """**前置全部結案 → 進前線**（規格 §4.1）。"""
        first = self.make_work("第一張")
        self.close_work(first)
        second = self.make_work("第二張", depends_on=[first])
        self.assertIn(second, self.frontier_ids(),
                      "前置都結案了 → 這張該在前線")

    def test_a_work_without_dependencies_is_on_the_frontier(self):
        """**沒有前置的待辦工單 → 在前線**。"""
        only = self.make_work("只有這張")
        self.assertEqual(self.frontier_ids(), [only])

    def test_a_superseded_work_is_not_on_the_frontier(self):
        """**自己被取代 → 不在前線**。"""
        only = self.make_work("只有這張")
        self.mark_superseded(only)
        self.assertEqual(self.frontier_ids(), [])

    def test_the_frontier_is_sorted_by_creation_time(self):
        """**排序依開票時間（由舊到新）**（規格 §4.1a）。"""
        first = self.make_work("一")
        second = self.make_work("二")
        third = self.make_work("三")
        # **故意把開票時間調成跟編號相反** → 只靠排序規則才排得出來。
        with store.tx(self.conn):
            self.conn.execute("UPDATE works SET created_at = ? WHERE id = ?",
                              ("2026-01-01T00:00:03", first))
            self.conn.execute("UPDATE works SET created_at = ? WHERE id = ?",
                              ("2026-01-01T00:00:02", second))
            self.conn.execute("UPDATE works SET created_at = ? WHERE id = ?",
                              ("2026-01-01T00:00:01", third))
        self.assertEqual(self.frontier_ids(), [third, second, first])

    def test_a_work_in_another_state_is_not_on_the_frontier(self):
        """**不是待辦 → 不在前線**（前線只認待辦）。"""
        only = self.make_work("只有這張")
        with store.tx(self.conn):
            self.conn.execute("UPDATE works SET state = ? WHERE id = ?",
                              (workflow.DESIGN, only))
        self.assertEqual(self.frontier_ids(), [])


if __name__ == "__main__":
    unittest.main()
