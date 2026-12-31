"""**待辦工單原地修改**（2025-12-31 完整規劃 §4.5）。

**現況的洞**（規劃 §4.5 的原話）：
> 已發出的工單不改內容是刻意裁決，但待辦狀態的工單還沒派工、沒交件、沒證據，
> 改它不違反裁決理由。

**這個檔守五件事**：
1. **四個欄位可以改**（title／content／expected_outputs／validation_layers），
   改完 **版本加一**。
2. **第五個欄位**（其他任何欄位）→ 退件 `work.update_field_forbidden`。
3. **非待辦工單** → 退件 `work.update_not_backlog`。
4. **有開著派工** → 退件 `work.update_not_backlog`。
5. **改層走既有守衛**（給不合法層 → 退件）。
"""
from __future__ import annotations

import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from fbf_engine import store, workflow  # noqa: E402
from tests.test_fbf_engine import Harness  # noqa: E402


class TestBacklogUpdate(Harness):
    """**待辦工單可以原地改**。"""

    def test_四欄位可改且版本加一(self):
        """改完要留痕：版本加一、journal 記改前改後與理由。"""
        self.make_work()
        before = self.conn.execute(
            "SELECT version FROM works WHERE id = 'W-001'").fetchone()["version"]
        result = self.coordinator.update_backlog_work(
            "W-001",
            {"title": "新標題", "content": "新內容",
             "expected_outputs": [{"name": "out.txt"}, {"name": "out2.txt"}]},
            "需求講清楚了，標題與產出要改")
        self.assertEqual(result["version"], int(before) + 1, "版本要加一")
        row = self.conn.execute(
            "SELECT title, content, expected_outputs FROM works WHERE id = 'W-001'"
        ).fetchone()
        self.assertEqual(row["title"], "新標題")
        self.assertEqual(row["content"], "新內容")
        self.assertIn("out2.txt", row["expected_outputs"])
        journal = self.conn.execute(
            "SELECT * FROM journal WHERE op = 'work.updated'").fetchone()
        self.assertIsNotNone(journal, "改動要留痕")
        self.assertIn("需求講清楚了", journal["detail"])

    def test_第五欄位被退(self):
        """**其他欄位不接受**——已發出的工單不准偷改規格。"""
        self.make_work()
        with self.assertRaises(ValueError) as ctx:
            self.coordinator.update_backlog_work(
                "W-001", {"title": "新標題", "state": "closed"}, "想直接改狀態")
        self.assertIn(workflow.GAP_WORK_UPDATE_FIELD_FORBIDDEN, str(ctx.exception))
        self.assertIn("state", str(ctx.exception))

    def test_非待辦被退(self):
        """**已派工的工單不准原地改**。"""
        self.make_work()
        with store.tx(self.conn):
            self.conn.execute(
                "UPDATE works SET state = 'building' WHERE id = 'W-001'")
        with self.assertRaises(ValueError) as ctx:
            self.coordinator.update_backlog_work(
                "W-001", {"title": "新標題"}, "想改")
        self.assertIn(workflow.GAP_WORK_UPDATE_NOT_BACKLOG, str(ctx.exception))

    def test_有開著派工被退(self):
        """**已經派出去的那張單**改內容＝改別人正在做的事。"""
        self.make_work()
        self.coordinator.tick()
        open_task = self.conn.execute(
            "SELECT id FROM tasks WHERE work_id = 'W-001' AND status = 'open'"
        ).fetchone()
        if open_task is None:
            self.skipTest("這個情境沒有派工出去（席位忙）")
        with self.assertRaises(ValueError) as ctx:
            self.coordinator.update_backlog_work(
                "W-001", {"title": "新標題"}, "想改")
        self.assertIn(workflow.GAP_WORK_UPDATE_NOT_BACKLOG, str(ctx.exception))

    def test_理由必填(self):
        """**沒有理由的修改**＝偷偷改規格 → 退件。"""
        self.make_work()
        with self.assertRaises(ValueError) as ctx:
            self.coordinator.update_backlog_work("W-001", {"title": "新標題"}, "  ")
        self.assertIn(workflow.GAP_WORK_UPDATE_REASON_MISSING, str(ctx.exception))
        row = self.conn.execute(
            "SELECT title FROM works WHERE id = 'W-001'").fetchone()
        self.assertEqual(row["title"], "測試工單", "被退的修改不該有任何寫入")

    def test_改層走既有守衛(self):
        """**層級屬於需求** → 給不合法層 → 既有守衛擋下來。"""
        self.make_work()
        with store.tx(self.conn):
            self.conn.execute(
                "UPDATE requirements SET validation_layers = '[\"logic\"]'"
                " WHERE id = 'R-001'")
        with self.assertRaises(ValueError):
            self.coordinator.update_backlog_work(
                "W-001", {"validation_layers": ["不存在的層"]}, "改層級")
        row = self.conn.execute(
            "SELECT validation_layers FROM works WHERE id = 'W-001'").fetchone()
        self.assertEqual(row["validation_layers"], "[]", "被退的修改不該有任何寫入")

    def test_改層合法就過(self):
        """合法層 → 走既有守衛 → 通過。"""
        self.make_work()
        with store.tx(self.conn):
            self.conn.execute(
                "UPDATE requirements SET validation_layers = '[\"logic\"]'"
                " WHERE id = 'R-001'")
        result = self.coordinator.update_backlog_work(
            "W-001", {"validation_layers": ["logic"]}, "補上層級宣告")
        self.assertIn("logic", result["after"]["validation_layers"])

    def test_被取代的工單不能改(self):
        """已被取代的工單 → 不是活著的工單 → 退件。"""
        self.make_work()
        self.coordinator.supersede_work("W-001", [], "這張單不需要了")
        with self.assertRaises(ValueError) as ctx:
            self.coordinator.update_backlog_work(
                "W-001", {"title": "新標題"}, "想改")
        self.assertIn(workflow.GAP_WORK_UPDATE_NOT_BACKLOG, str(ctx.exception))


if __name__ == "__main__":
    unittest.main()
