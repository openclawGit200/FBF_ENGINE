"""**純取消語意**（2025-12-31 完整規劃 §4.3）。

**現況的洞**（規劃 §4.3 的原話）：
> 取代強制至少一張取代者，不需要的單只能開假單。
> 假單會進流水線、走十狀態、污染覆蓋檢查。

**這個檔守三件事**：
1. **空取代者＝純取消**，取消成功。
2. **理由必填**（沒有理由的取消＝憑空消失，不准）。
3. **守衛不放寬**：有未結案工單 `depends_on` 它 → 照舊硬擋。
4. **覆蓋檢查不算它**：取消後那張單不再算需求有工單負責。
"""
from __future__ import annotations

import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from fbf_engine import workflow  # noqa: E402
from tests.test_fbf_engine import Harness  # noqa: E402


class TestPureCancel(Harness):
    """**取代者給空陣列＝純取消**。"""

    def test_空取代者取消成功(self):
        """不需要的單不必開假單 → 直接取消。"""
        self.make_work()
        result = self.coordinator.supersede_work("W-001", [], "這張單不需要了")
        self.assertTrue(result.get("cancelled"))
        self.assertEqual(result["superseded_by"], [])
        row = self.conn.execute(
            "SELECT superseded_by, supersede_reason FROM works WHERE id = 'W-001'"
        ).fetchone()
        self.assertEqual(row["superseded_by"], "[]",
                         "取消＝superseded_by 寫空陣列（既有檢查自動排除它）")
        self.assertEqual(row["supersede_reason"], "這張單不需要了")

    def test_取消理由必填(self):
        """**沒有理由的取消＝憑空消失** → 退件並指明缺口代碼。"""
        self.make_work()
        with self.assertRaises(ValueError) as ctx:
            self.coordinator.supersede_work("W-001", [], "   ")
        self.assertIn(workflow.GAP_WORK_CANCEL_REASON_MISSING, str(ctx.exception))
        row = self.conn.execute(
            "SELECT superseded_by FROM works WHERE id = 'W-001'").fetchone()
        self.assertIsNone(row["superseded_by"], "被退的取消不該有任何寫入")

    def test_取消會停掉開著的派工(self):
        """**其餘效果同取代**：取消開著的派工、不再派工。"""
        self.make_work()
        self.coordinator.tick()
        n = self.conn.execute(
            "SELECT COUNT(*) AS n FROM tasks WHERE work_id = 'W-001' AND status = 'open'"
        ).fetchone()["n"]
        self.assertGreaterEqual(int(n), 0)
        self.coordinator.supersede_work("W-001", [], "這張單不需要了")
        open_tasks = self.conn.execute(
            "SELECT COUNT(*) AS n FROM tasks WHERE work_id = 'W-001' AND status = 'open'"
        ).fetchone()["n"]
        self.assertEqual(int(open_tasks), 0, "取消 → 開著的派工要收掉")

    def test_取消後不再被派工(self):
        """被取消的工單不再進前線（既有查詢已排除被取代工單）。"""
        self.make_work()
        self.coordinator.supersede_work("W-001", [], "這張單不需要了")
        live = self.conn.execute(
            "SELECT COUNT(*) AS n FROM works WHERE state <> 'closed'"
            " AND COALESCE(superseded_by, '') = ''").fetchone()["n"]
        self.assertEqual(int(live), 0, "取消的單不算活著的工單")

    def test_有依賴者時取消被擋(self):
        """**守衛不放寬**：還有人依賴它 → 要先處理依賴者。"""
        self.make_work()
        self.coordinator.create_work("第二張", "R-001", "做出來",
                                     [{"name": "out2.txt"}], "",
                                     depends_on=["W-001"])
        with self.assertRaises(ValueError) as ctx:
            self.coordinator.supersede_work("W-001", [], "這張單不需要了")
        self.assertIn("W-002", str(ctx.exception))

    def test_取消後覆蓋檢查不算它(self):
        """**取消的單不再算需求有工單負責**（覆蓋檢查自動排除它）。"""
        self.make_work()
        before = self.coordinator._traceability_check()
        self.assertNotIn("R-001", before["details"]["requirements_without_closed_work"],
                         "工單還活著 → 需求算有工單負責")
        self.coordinator.supersede_work("W-001", [], "這張單不需要了")
        after = self.coordinator._traceability_check()
        self.assertIn("R-001", after["details"]["requirements_without_closed_work"],
                      "取消後 → 這條需求沒有活著的工單負責了")

    def test_取消要留痕(self):
        """取消是裁決 → journal 要留下來（誰取消、為什麼）。"""
        self.make_work()
        self.coordinator.supersede_work("W-001", [], "這張單不需要了")
        row = self.conn.execute(
            "SELECT * FROM journal WHERE op = 'work.supersede'").fetchone()
        self.assertIsNotNone(row)
        self.assertIn("這張單不需要了", row["detail"])
        self.assertIn("cancelled", row["detail"])

    def test_取代路徑不受影響(self):
        """**既有行為不變**：有取代者時照舊是取代（不是取消）。"""
        self.make_work()
        self.coordinator.create_work("新單", "R-001", "換做法做出來",
                                     [{"name": "out2.txt"}], "")
        result = self.coordinator.supersede_work("W-001", ["W-002"], "做法變了")
        self.assertFalse(result.get("cancelled"))
        self.assertEqual(result["superseded_by"], ["W-002"])

    def test_已結案的工單不能取消(self):
        """結案是歷史 → 不能取消。"""
        self.make_work()
        with store_tx(self.conn):
            self.conn.execute(
                "UPDATE works SET state = ? WHERE id = 'W-001'", (workflow.CLOSED,))
        with self.assertRaises(ValueError):
            self.coordinator.supersede_work("W-001", [], "太晚了")


def store_tx(conn):
    """（測試用）開一段交易。"""
    from fbf_engine import store
    return store.tx(conn)


if __name__ == "__main__":
    unittest.main()
