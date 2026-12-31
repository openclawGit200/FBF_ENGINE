"""**設計決策回報棒的停滯防線**（2026-12-31 完整規劃 §2.4）。

**現況的洞**（規劃 §2.4 的原話）：
> 設計決策回報棒（`design_notes` 階段）硬擋拆單——未完成就不派拆單——
> 但沒有重派上限、沒有退件預算、狀態查詢不暴露。
> 規劃者不交件，拆單永遠不派，且沒有訊號浮到人面前。
> 訪談棒已有完整防線（重派上限 3 次、退件預算、卡住進狀態警告），本項比照辦理。

**這個檔守四件事**（照規劃 §14.1 的 2.4 案例）：
1. **派滿 3 次未完成 → 不再派**（`DESIGN_NOTES_MAX_DISPATCHES`）。
2. **狀態查詢含卡住清單**（需求編號、派了幾次、人的出口指令）。
3. **卡住後拆單放行，且提示詞帶警告**（停滯變成可見的風險）。
4. **完成後計數歸零**（回報過 → 不再被舊的失敗次數拖累）。
"""
from __future__ import annotations

import json
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from fbf_engine import engine, store, workflow  # noqa: E402
from tests.test_fbf_engine import Harness  # noqa: E402


class StalledHarness(Harness):
    """共用輔助：關掉開著的棒次、數派工次數、看提示詞。"""

    def close_open_tasks(self):
        """**把開著的棒次收掉**——測試要模擬「那一棒被丟掉、沒人交件」。

        沒有這一段，`design_notes` 的「還有 open 的 task → 不重派」守衛
        會讓第二次以後的派工根本不會發生 → 測不到上限。
        """
        with store.tx(self.conn):
            self.conn.execute("UPDATE tasks SET status = 'done' WHERE status = 'open'")

    def dispatch_count(self, requirement_id="R-001"):
        """這條需求被派過幾次設計決策回報棒。"""
        return self.coordinator._design_notes_dispatch_count(requirement_id)

    def dispatch_journal_count(self, requirement_id="R-001"):
        """journal 上真的記了幾次派工（**不靠引擎自己的計數**）。"""
        rows = self.conn.execute(
            "SELECT detail FROM journal WHERE op = 'design_notes.dispatch'").fetchall()
        count = 0
        for row in rows:
            try:
                detail = json.loads(row["detail"] or "{}")
            except (TypeError, ValueError):
                continue
            if requirement_id in (detail.get("requirements") or []):
                count += 1
        return count

    def notes_task(self, status="open"):
        return self.conn.execute(
            "SELECT * FROM tasks WHERE stage = ? AND status = ?"
            " ORDER BY created_at DESC LIMIT 1",
            (workflow.STAGE_DESIGN_NOTES, status)).fetchone()

    def dispatch_three_times(self, keep_last_open=False):
        """**派三次設計決策回報棒**（每次都假裝那一棒被丟掉、沒人交件）。

        `keep_last_open` ＝ 第三次那一棒留著 open → 可以真的交件（測計數歸零）。
        """
        for i in range(3):
            self.coordinator.tick()
            if not (keep_last_open and i == 2):
                self.close_open_tasks()

    def decompose_task(self):
        return self.conn.execute(
            "SELECT * FROM tasks WHERE stage = ? AND status = 'open'"
            " ORDER BY created_at DESC LIMIT 1",
            (workflow.STAGE_DECOMPOSE,)).fetchone()

    def prompt_of(self, task_id):
        """那一棒派出去的提示詞原文。"""
        row = self.conn.execute(
            "SELECT payload FROM outbox WHERE task_id = ? AND kind = 'dispatch'"
            " ORDER BY id DESC LIMIT 1", (task_id,)).fetchone()
        if row is None:
            return ""
        try:
            return json.loads(row["payload"]).get("text", "")
        except (TypeError, ValueError):
            return row["payload"] or ""


class TestDispatchCap(StalledHarness):
    """**派滿 3 次未完成 → 不再派**（規劃 §2.4a）。"""

    def test_派滿三次就不再派(self):
        """派 3 次都沒人交件 → 第 4 趟不再派（避免無限迴圈、燒 token）。"""
        self.dispatch_three_times()
        self.assertEqual(self.dispatch_journal_count(), 3,
                         "前 3 次都要真的派出去")
        self.coordinator.tick()
        self.close_open_tasks()
        self.assertEqual(self.dispatch_journal_count(), 3,
                         "派滿上限 → 不再派第 4 次")

    def test_卡住只留一次痕跡(self):
        """同一條需求不會每趟 tick 都寫一筆 `design_notes.stalled`。"""
        self.dispatch_three_times()
        self.coordinator.tick()
        self.close_open_tasks()
        self.coordinator.tick()
        n = self.conn.execute(
            "SELECT COUNT(*) AS n FROM journal WHERE op = 'design_notes.stalled'"
        ).fetchone()["n"]
        self.assertEqual(n, 1, "卡住的痕跡只留一次")

    def test_卡住痕跡帶上限與需求(self):
        """留痕要寫清楚：派了幾次、上限是幾、是哪一條需求。"""
        self.dispatch_three_times()
        self.coordinator.tick()      # 這一趟才認出「卡住了」→ 留痕
        self.close_open_tasks()
        row = self.conn.execute(
            "SELECT * FROM journal WHERE op = 'design_notes.stalled'").fetchone()
        self.assertIsNotNone(row)
        detail = json.loads(row["detail"] or "{}")
        self.assertEqual(detail.get("requirement_id"), "R-001")
        self.assertEqual(detail.get("dispatches"), 3)
        self.assertEqual(detail.get("limit"), engine.DESIGN_NOTES_MAX_DISPATCHES)


class TestStatusExposesStalled(StalledHarness):
    """**狀態查詢要暴露卡住的需求**（規劃 §2.4b）。"""

    def test_卡住清單有需求編號與次數(self):
        """人要看得到：哪一條需求卡住、派了幾次。"""
        self.dispatch_three_times()
        stalled = self.coordinator.design_notes_stalled_requirements()
        self.assertEqual(len(stalled), 1)
        self.assertEqual(stalled[0]["requirement_id"], "R-001")
        self.assertEqual(stalled[0]["dispatches"], 3)

    def test_卡住清單有人類出口(self):
        """**沒有出口的警告等於沒警告**——要寫得出人怎麼自己補。"""
        self.dispatch_three_times()
        stalled = self.coordinator.design_notes_stalled_requirements()
        self.assertIn("design-notes complete", stalled[0]["hint"])
        self.assertIn("R-001", stalled[0]["hint"])

    def test_沒卡住時是空清單(self):
        """還沒派過 → 沒有卡住的需求 → 空清單（不是省略欄位）。"""
        self.assertEqual(self.coordinator.design_notes_stalled_requirements(), [])

    def test_mcp狀態查詢含卡住清單(self):
        """**MCP 的狀態工具**也要有這一段（session 端看得到）。"""
        from fbf_engine import mcp_server
        self.dispatch_three_times()
        server = mcp_server.MCPServer.__new__(mcp_server.MCPServer)
        result = server._tool_status(self.coordinator, "ses_planner", {})
        data = result.get("data") or result
        self.assertIn("design_notes_stalled", data)
        self.assertEqual(data["design_notes_stalled"][0]["requirement_id"], "R-001")


class TestDecomposeBypass(StalledHarness):
    """**卡住 → 放行拆單，但帶警告**（規劃 §2.4c）。"""

    def test_卡住後拆單放行(self):
        """**硬擋加無暴露是最壞組合** → 卡住就不擋拆單了。"""
        self.dispatch_three_times()
        self.coordinator.tick()
        self.assertIsNotNone(self.decompose_task(),
                             "設計決策回報卡住 → 拆單要放行")

    def test_拆單提示詞帶警告(self):
        """放行不是靜靜放行 → 提示詞要寫明哪些需求的未決事項要標明假設。"""
        self.dispatch_three_times()
        self.coordinator.tick()
        task = self.decompose_task()
        text = self.prompt_of(task["id"])
        self.assertIn("設計決策回報未完成", text)
        self.assertIn("R-001", text)
        self.assertIn("假設", text)

    def test_放行要留痕(self):
        """放行是例外 → 要記在 journal（事後查得到是誰放行的）。"""
        self.dispatch_three_times()
        self.coordinator.tick()
        row = self.conn.execute(
            "SELECT * FROM journal WHERE op = 'design_notes.bypassed'").fetchone()
        self.assertIsNotNone(row, "放行要留痕")
        self.assertIn("R-001", row["detail"])

    def test_還沒卡住時照舊硬擋(self):
        """**上限之前不放行**——順序仍是規則的一部分。"""
        self.coordinator.tick()
        self.close_open_tasks()
        self.coordinator.tick()
        self.close_open_tasks()
        self.assertIsNone(self.decompose_task(),
                          "還沒卡住 → 設計決策回報沒完成就不派拆單")


class TestCounterResetsAfterCompletion(StalledHarness):
    """**完成後計數歸零**（規劃 §2.4a：自上次完成後起算）。"""

    def test_回報後計數歸零(self):
        """回報過 → 舊的失敗次數不該拖累它。"""
        self.dispatch_three_times(keep_last_open=True)
        self.assertEqual(self.dispatch_count(), 3)
        task = self.notes_task(status="open")
        self.assertIsNotNone(task)
        self.coordinator.complete_design_notes(task["id"], task["assigned_session"],
                                               "決策一：選 A；其他選項：B（太慢）")
        self.assertEqual(self.dispatch_count(), 0, "回報過 → 計數歸零")

    def test_回報後不再卡住(self):
        """回報過 → 那條需求不再出現在卡住清單。"""
        self.dispatch_three_times(keep_last_open=True)
        task = self.notes_task(status="open")
        self.coordinator.complete_design_notes(task["id"], task["assigned_session"], "清單")
        self.assertEqual(self.coordinator.design_notes_stalled_requirements(), [])


class TestHumanExit(StalledHarness):
    """**人的出口**（規劃 §2.4b）：人自己補回報 → 那條需求不再卡住。"""

    def test_人補回報後不再卡住(self):
        """人可以自己寫那份清單補上 → 計數歸零、不再卡住。"""
        self.dispatch_three_times()
        result = self.coordinator.record_design_notes(["R-001"], "人補的設計決策清單")
        self.assertTrue(result["ok"])
        self.assertEqual(self.dispatch_count(), 0)
        self.assertEqual(self.coordinator.design_notes_stalled_requirements(), [])

    def test_人補回報要留下紀錄(self):
        """人補的也要進 journal（正本留痕，不是只改狀態）。"""
        self.coordinator.record_design_notes(["R-001"], "人補的設計決策清單")
        row = self.conn.execute(
            "SELECT * FROM journal WHERE op = 'design_notes.close'"
            " ORDER BY seq DESC LIMIT 1").fetchone()
        self.assertIsNotNone(row)
        self.assertIn("R-001", row["detail"])

    def test_人補回報不存在的需求要擋(self):
        """**資料錯誤要擋**（id 打錯 → 不准寫進正本）。"""
        with self.assertRaises(ValueError):
            self.coordinator.record_design_notes(["R-999"], "清單")

    def test_人補回報要有名單(self):
        """沒有名單 → 不收（免得這件事被靜靜跳過）。"""
        with self.assertRaises(ValueError):
            self.coordinator.record_design_notes(["R-001"], "   ")


if __name__ == "__main__":
    unittest.main()
