"""**假資料可測規則**（2025-12-31 完整規劃 §5.2a／§5.2b）。

**規則**：工單驗收條款必須能以假資料自動執行；需要真實資料或真實環境的條款
不得作為工單驗收的自動測試。**鏈路層是例外**：鏈路層本來就要求真打，
不准用假資料降級。

**這個檔守五件事**（規格 §14.4 的 5.2 案例）：

1. **邏輯層的自動測試沒宣告假資料 → 退件** `check.fixture_undeclared`。
2. **`sample`（去識別化樣本）沒寫來源 → 退件** `check.fixture_source_missing`。
3. **鏈路層填了假資料 → 退件** `check.chain_fixture_forbidden`。
4. **自製假資料沒寫邊界案例 → 退件** `check.fixture_boundary_undeclared`。
5. **合法組合全放行**（邏輯層自製假資料＋邊界；鏈路層不填假資料）。

**層名字串以 `workflow.VALIDATION_LAYERS` 為準**（規格 §5.2a 寫死）：
`logic`（邏輯）／`chain`（鏈路）／`output`（產出）。
"""
from __future__ import annotations

import json
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from fbf_engine import store, workflow  # noqa: E402
from tests.test_fbf_engine import Harness  # noqa: E402


def check(check_id="AC-01", **over):
    """一條邏輯層的自動測試條款（**自製假資料、已寫邊界** → 合法形狀）。"""
    item = {
        "id": check_id,
        "requirement_id": "R-001",
        "method": "跑本機暫存資料庫的查詢並比對結果；"
                  "假資料涵蓋空值與超長的邊界案例",
        "scope": "本機暫存 SQLite",
        "threshold": "結果一致",
        "evidence": "查詢輸出",
        "required": True,
        "execution_kind": "test",
        "layer": "logic",
        "needs_user": "",
        "fixture_kind": "synthetic",
        "fixture_source": "",
    }
    item.update(over)
    return item


class FixtureHarness(Harness):
    """**有宣告層級的專案**（層級守衛只在這裡生效）。"""

    def setUp(self):
        super().setUp()
        with store.tx(self.conn):
            self.conn.execute(
                "UPDATE requirements SET validation_layers = ? WHERE id = 'R-001'",
                (json.dumps(["logic", "chain"]),))

    def make_layered_work(self):
        return self.coordinator.create_work(
            "測試工單", "R-001", "把東西做出來", [{"path": "out.txt"}], "",
            validation_layers=["logic", "chain"])

    def design(self):
        self.make_layered_work()
        self.coordinator.tick()
        self.submit(workflow.DESIGN, self.design_payload(), "ses_thinker")

    def declare(self, items):
        payload = self.acceptance_payload()
        payload["checks"] = items
        self.submit(workflow.ACCEPTANCE_DESIGN, payload, "ses_planner")
        row = self.conn.execute(
            "SELECT gaps FROM submissions ORDER BY id DESC LIMIT 1").fetchone()
        return (row["gaps"] or "") if row else ""


class TestFixtureDeclaration(FixtureHarness):
    """**假資料要宣告**（規格 §5.2a）。"""

    def test_邏輯層自動測試沒宣告假資料被退(self):
        """**核心新規則**：自動測試的條款不說用哪種假資料 → 退件。"""
        self.design()
        gaps = self.declare([check(fixture_kind="")])
        self.assertIn(workflow.GAP_CHECK_FIXTURE_UNDECLARED, gaps)

    def test_樣本型沒寫來源被退(self):
        """`sample`＝去識別化真實樣本 → **要寫得出它從哪來**。"""
        self.design()
        gaps = self.declare([check(fixture_kind="sample", fixture_source="")])
        self.assertIn(workflow.GAP_CHECK_FIXTURE_SOURCE_MISSING, gaps)

    def test_鏈路層填假資料被退(self):
        """**鏈路層不准用假資料降級**（要嘛真打，要嘛歸屬整合驗收單）。"""
        self.design()
        gaps = self.declare([check(
            layer="chain",
            method="用真實資料打一次上游端點，確認回應正確",
            fixture_kind="synthetic")])
        self.assertIn(workflow.GAP_CHECK_CHAIN_FIXTURE_FORBIDDEN, gaps)

    def test_自製假資料沒寫邊界案例被退(self):
        """**文字啟發式的守衛**：`method` 裡要有「邊界」兩個字。"""
        self.design()
        gaps = self.declare([check(
            method="跑本機暫存資料庫的查詢並比對結果",
            fixture_kind="synthetic")])
        self.assertIn(workflow.GAP_CHECK_FIXTURE_BOUNDARY_UNDECLARED, gaps)

    def test_自製假資料寫了邊界就放行(self):
        """`method` 有寫邊界案例 → 這條守衛不擋。"""
        self.design()
        gaps = self.declare([check(fixture_kind="synthetic")])
        self.assertNotIn(workflow.GAP_CHECK_FIXTURE_BOUNDARY_UNDECLARED, gaps)
        self.assertNotIn(workflow.GAP_CHECK_FIXTURE_UNDECLARED, gaps)

    def test_樣本型寫了來源就放行(self):
        """`sample` ＋ `fixture_source` → 這條守衛不擋。"""
        self.design()
        gaps = self.declare([check(
            fixture_kind="sample", fixture_source="data/sample.csv（已去識別化）")])
        self.assertNotIn(workflow.GAP_CHECK_FIXTURE_SOURCE_MISSING, gaps)
        self.assertNotIn(workflow.GAP_CHECK_FIXTURE_UNDECLARED, gaps)


class TestLegalCombinations(FixtureHarness):
    """**合法組合全放行**（規格 §14.4 的 5.2 最後一個案例）。"""

    def test_邏輯層自製假資料加鏈路層不填假資料(self):
        """**兩條合法的條款一起交** → 不該有任何假資料缺口。"""
        self.design()
        gaps = self.declare([
            check("AC-01", layer="logic", fixture_kind="synthetic"),
            check("AC-02", layer="chain", fixture_kind="",
                  method="用真實資料打一次上游端點，確認回應正確"),
        ])
        self.assertNotIn(workflow.GAP_CHECK_FIXTURE_UNDECLARED, gaps)
        self.assertNotIn(workflow.GAP_CHECK_FIXTURE_SOURCE_MISSING, gaps)
        self.assertNotIn(workflow.GAP_CHECK_CHAIN_FIXTURE_FORBIDDEN, gaps)
        self.assertNotIn(workflow.GAP_CHECK_FIXTURE_BOUNDARY_UNDECLARED, gaps)
        checks = workflow.current_checks(self.conn, "W-001")
        self.assertEqual("synthetic", checks["AC-01"]["fixture_kind"])
        self.assertEqual("", checks["AC-02"]["fixture_kind"] or "")

    def test_層名以workflow的定義為準(self):
        """**層名字串以 `workflow.VALIDATION_LAYERS` 為準**（規格 §5.2a）。"""
        self.assertEqual(("logic", "chain", "output"), workflow.VALIDATION_LAYERS)
        self.assertEqual(("logic", "output"), workflow.FIXTURE_DECLARED_LAYERS)
        self.assertEqual("chain", workflow.CHAIN_LAYER)
        self.assertEqual(("synthetic", "sample"), workflow.FIXTURE_KINDS)


if __name__ == "__main__":
    unittest.main()
