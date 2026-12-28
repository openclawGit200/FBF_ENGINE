"""**空里程碑不能存在**（2026-12-24，live 實測 NEXTFLOW-MVP）。

**病根**：空里程碑（本來就沒有任何工單的段落）會讓整條工作流卡死——
它擋住後面的段，卻不會觸發段末對照自己收掉 →
沒有棒、沒人在等、單子卻沒結案 → **引擎靜靜停擺**，
而且 tick 報告裡什麼痕跡都沒有。

**使用者裁決 2026-12-24**：「沒有工單的里程碑在 MCP 就要用程式碼鎖死，不能出現」。

**這個檔守三件事**：

1. **建立時**：里程碑必須宣告它交付哪條需求 → 沒有需求的段落建不出來。
2. **放行時**（拆單完成）：里程碑宣告的需求底下必須有工單 → 空段不放行。
3. **既有空段**：舊資料（沒有宣告需求的空里程碑）→ 引擎自動收掉，不讓它擋路。
"""
from __future__ import annotations

import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from fbf_engine import mcp_server, workflow  # noqa: E402
from tests.test_fbf_engine import Harness  # noqa: E402


class TestMilestoneMustDeclareRequirement(Harness):
    """第 1 道：沒有需求的段落建不出來。"""

    def test_沒宣告需求就建不了(self):
        with self.assertRaises(ValueError) as ctx:
            self.coordinator.create_milestone(1, "A", "第一段成果")
        self.assertIn("requirement_ids", str(ctx.exception))

    def test_宣告了未確認的需求也不行(self):
        self._seed_requirement("R-009", confirmed=False)
        with self.assertRaises(ValueError) as ctx:
            self.coordinator.create_milestone(1, "A", "第一段成果", ["R-009"])
        self.assertIn("R-009", str(ctx.exception))

    def test_宣告不存在的需求不行(self):
        with self.assertRaises(ValueError) as ctx:
            self.coordinator.create_milestone(1, "A", "第一段成果", ["R-404"])
        self.assertIn("R-404", str(ctx.exception))

    def test_好好宣告就能建(self):
        milestone_id = self.coordinator.create_milestone(
            1, "A", "第一段成果", ["R-001"])
        self.assertTrue(milestone_id.startswith("MS-"))
        rows = self.conn.execute(
            "SELECT requirement_id FROM milestone_requirements WHERE milestone_id = ?",
            (milestone_id,)).fetchall()
        self.assertEqual([r["requirement_id"] for r in rows], ["R-001"])


class TestMcpToolRequiresRequirementIds(Harness):
    """MCP 層：工具的參數要求也一起鎖死。"""

    def test_工具層缺requirement_ids被擋(self):
        server = mcp_server.MCPServer(project_root=self.tmp, resident=False)
        self.addCleanup(server.close)
        tool = next(t for t in mcp_server.TOOLS
                    if t["name"] == "fbflow_milestone_create")
        self.assertIn("requirement_ids", tool["required"])
        # 而且白名單裡要放行這個欄位（否則就算宣告了也會被擋）。
        self.assertIn("requirement_ids", tool["allowed"])


class TestDecomposeRequiresWorkInMilestone(Harness):
    """第 2 道：拆單放行時，空段不放行。"""

    def _decompose_task(self):
        # **先過「設計決策回報」關卡**（2026-12-29 使用者指示新增）
        # → 那一關完成，引擎才派拆單。
        self.complete_design_notes()
        self.coordinator.tick()
        row = self.conn.execute(
            "SELECT * FROM tasks WHERE stage = ? AND status = 'open'",
            (workflow.STAGE_DECOMPOSE,)).fetchone()
        self.assertIsNotNone(row, "已確認需求、尚無工單 → 應派 decompose")
        return row

    def test_里程碑沒有工單就不放行拆單(self):
        """需求有工單，但**不在這個里程碑底下** → 這個段是空的 → 不放行。"""
        empty_ms = self.coordinator.create_milestone(1, "A", "第一段成果", ["R-001"])
        other_ms = self.coordinator.create_milestone(2, "B", "第二段成果", ["R-001"])
        dec = self._decompose_task()
        # R-001 的工單掛在**別的段** → 需求層的檢查過了，但 A 這一段是空的。
        self.coordinator.create_work("測試工單", "R-001", "把東西做出來",
                                     [{"name": "out.txt"}], other_ms)
        with self.assertRaises(ValueError) as ctx:
            self.coordinator.complete_decompose(dec["id"], dec["assigned_session"])
        self.assertIn(empty_ms, str(ctx.exception))

    def test_需求完全沒工單也不放行(self):
        """更前面的那道（需求沒工單）也擋。"""
        self.coordinator.create_milestone(1, "A", "第一段成果", ["R-001"])
        dec = self._decompose_task()
        with self.assertRaises(ValueError) as ctx:
            self.coordinator.complete_decompose(dec["id"], dec["assigned_session"])
        self.assertIn("R-001", str(ctx.exception))

    def test_有工單就放行(self):
        milestone_id = self.coordinator.create_milestone(
            1, "A", "第一段成果", ["R-001"])
        dec = self._decompose_task()
        self.coordinator.create_work("測試工單", "R-001", "把東西做出來",
                                     [{"name": "out.txt"}], milestone_id)
        # 放行（不raise＝過了）。
        self.coordinator.complete_decompose(dec["id"], dec["assigned_session"])


class TestLegacyEmptyMilestoneIsVoided(Harness):
    """第 3 道：既有的空段自動收掉，不讓它擋路。"""

    def test_舊的空里程碑會被自動收掉(self):
        # 模擬 2026-12-24 之前的資料：一個沒有宣告需求、底下也沒有工單的段。
        self.conn.execute(
            "INSERT INTO milestones(id, seq, name, outcome, state, review_count,"
            " version, created_at, updated_at) VALUES ('MS-099', 1, '空段', '空',"
            " 'open', 0, 1, '2026-12-24T00:00:00', '2026-12-24T00:00:00')")
        self.conn.commit()
        report = {}
        self.coordinator._void_empty_legacy_milestones(report)
        state = self.conn.execute(
            "SELECT state FROM milestones WHERE id = 'MS-099'").fetchone()["state"]
        self.assertEqual(state, "done")
        self.assertEqual(report.get("voided_milestones", [])[0]["milestone"], "MS-099")

    def test_有宣告需求的段不會被自動收掉(self):
        """新建立的段如果還沒拆工單 → 不能被自動收掉（那是拆單守門的事）。"""
        self.coordinator.create_milestone(1, "A", "第一段成果", ["R-001"])
        report = {}
        self.coordinator._void_empty_legacy_milestones(report)
        state = self.conn.execute(
            "SELECT state FROM milestones WHERE id = 'MS-001'").fetchone()["state"]
        self.assertEqual(state, "open")


if __name__ == "__main__":
    unittest.main()
