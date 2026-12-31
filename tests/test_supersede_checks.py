"""**取代補檢查**（2025-12-31 完整規劃 §4.4）。

**現況的洞**（規劃 §4.4 的原話）：
> 取代只查 `depends_on` 依賴者，不查契約依賴（`contract_on`）與層歸屬
> （`layer_ownership`）。前者靜默漂移：下游照舊契約施工，引擎不警告。
> 後者中途產生責任真空，之後不再重驗。

**這個檔守三件事**：
1. **契約依賴**：有下游照著本單的契約施工 → 取代／取消前必須**明示承認**
   （不直接擋，但不准靜默漂移）。
2. **層歸屬**：取代／取消後那一層要有人接手（取代者宣告同一層，或指定新的
   歸屬工單）。
3. **取代後立刻重跑層覆蓋檢查** → 不過 → **整筆取代退回**。
"""
from __future__ import annotations

import json
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from fbf_engine import store, workflow  # noqa: E402
from tests.test_fbf_engine import Harness  # noqa: E402


class SupersedeCheckHarness(Harness):
    """共用輔助：把需求宣告成有驗證層。"""

    def declare_layers(self, layers=("logic", "chain"), requirement_id="R-001"):
        """需求宣告要驗哪幾層（層級屬於需求，不在切單時自決）。"""
        with store.tx(self.conn):
            self.conn.execute(
                "UPDATE requirements SET validation_layers = ? WHERE id = ?",
                (json.dumps(list(layers)), requirement_id))

    def work_layers(self, work_id):
        row = self.conn.execute(
            "SELECT validation_layers FROM works WHERE id = ?", (work_id,)).fetchone()
        return json.loads(row["validation_layers"] or "[]")


class TestContractDependents(SupersedeCheckHarness):
    """**契約依賴必須被明示承認**（規劃 §4.4a）。"""

    def setUp(self):
        super().setUp()
        self.make_work()          # W-001：被依賴的那一張
        # W-002 照 W-001 的契約先開工（契約先行）→ 取代 W-001 會影響它。
        self.coordinator.create_work("下游", "R-001", "照契約先開工",
                                     [{"name": "out2.txt"}], "",
                                     contract_on={"W-001": "W-001 會產出的介面"})

    def test_未承認被退(self):
        """**契約依賴本來就允許先行施工** → 不直接擋，但不准靜默漂移。"""
        self.coordinator.create_work("取代者", "R-001", "換做法",
                                     [{"name": "out3.txt"}], "")
        with self.assertRaises(ValueError) as ctx:
            self.coordinator.supersede_work("W-001", ["W-003"], "做法變了")
        message = str(ctx.exception)
        self.assertIn(workflow.GAP_WORK_CONTRACT_DEPENDENT_UNACKED, message)
        self.assertIn("W-002", message, "退件要指名漏了哪一張")

    def test_承認後通過且紀錄留痕(self):
        """**明示承認就放行** → 但承認紀錄要寫進 journal。"""
        self.coordinator.create_work("取代者", "R-001", "換做法",
                                     [{"name": "out3.txt"}], "")
        result = self.coordinator.supersede_work(
            "W-001", ["W-003"], "做法變了",
            contract_dependents_ack=[{"work_id": "W-002",
                                      "note": "契約不變，改由 W-003 產出同樣介面"}])
        self.assertEqual(result["superseded_by"], ["W-003"])
        row = self.conn.execute(
            "SELECT * FROM journal WHERE op = 'work.supersede'").fetchone()
        detail = json.loads(row["detail"] or "{}")
        self.assertIn("W-002", json.dumps(detail, ensure_ascii=False))
        self.assertIn("契約不變", json.dumps(detail, ensure_ascii=False))

    def test_承認缺說明也要退(self):
        """**列了編號但沒寫處理說明** → 一樣是靜默漂移 → 退件。"""
        self.coordinator.create_work("取代者", "R-001", "換做法",
                                     [{"name": "out3.txt"}], "")
        with self.assertRaises(ValueError) as ctx:
            self.coordinator.supersede_work(
                "W-001", ["W-003"], "做法變了",
                contract_dependents_ack=[{"work_id": "W-002", "note": "  "}])
        self.assertIn(workflow.GAP_WORK_CONTRACT_DEPENDENT_UNACKED, str(ctx.exception))

    def test_承認清單會回傳(self):
        """承認過的下游要回傳出來（正本裡看得見誰被承認了）。"""
        self.coordinator.create_work("取代者", "R-001", "換做法",
                                     [{"name": "out3.txt"}], "")
        result = self.coordinator.supersede_work(
            "W-001", ["W-003"], "做法變了",
            contract_dependents_ack=[{"work_id": "W-002", "note": "契約不變"}])
        self.assertEqual(result["contract_dependents_ack"],
                         [{"work_id": "W-002", "note": "契約不變"}])


class TestNoContractDependents(SupersedeCheckHarness):
    """**沒有契約依賴時不多要東西**（不擋正常流程）。"""

    def test_沒有契約依賴時不需要承認(self):
        """沒有下游照契約施工 → 不用給承認清單。"""
        self.make_work()
        self.coordinator.create_work("取代者", "R-001", "換做法",
                                     [{"name": "out3.txt"}], "")
        result = self.coordinator.supersede_work("W-001", ["W-002"], "做法變了")
        self.assertEqual(result["contract_dependents_ack"], [])


class TestLayerOwnership(SupersedeCheckHarness):
    """**層歸屬要有人接手**（規劃 §4.4b）。"""

    def setUp(self):
        super().setUp()
        self.declare_layers(("logic", "chain"))
        # W-001 驗邏輯與鏈路層；W-002 把鏈路層歸屬給 W-001。
        self.coordinator.create_work("本單", "R-001", "驗兩層",
                                     [{"name": "out.txt"}], "",
                                     validation_layers=["logic", "chain"])
        self.coordinator.create_work("下游", "R-001", "把鏈路層歸給別人",
                                     [{"name": "out2.txt"}], "",
                                     validation_layers=["logic"],
                                     layer_ownership={"chain": "W-001"})

    def test_無人接手被退(self):
        """**責任真空** → 取代前必須先安排接手。"""
        self.coordinator.create_work("取代者", "R-001", "換做法",
                                     [{"name": "out3.txt"}], "",
                                     validation_layers=["logic"])
        with self.assertRaises(ValueError) as ctx:
            self.coordinator.supersede_work("W-001", ["W-003"], "做法變了")
        message = str(ctx.exception)
        self.assertIn(workflow.GAP_WORK_LAYER_OWNER_MISSING, message)
        self.assertIn("chain", message)

    def test_取代者同層通過(self):
        """**取代者宣告驗同一層** → 有人接手了 → 放行。"""
        self.coordinator.create_work("取代者", "R-001", "換做法（也驗鏈路層）",
                                     [{"name": "out3.txt"}], "",
                                     validation_layers=["logic", "chain"])
        result = self.coordinator.supersede_work("W-001", ["W-003"], "做法變了")
        self.assertEqual(result["layer_reassign"], {"chain": "W-003"})

    def test_指定新歸屬通過(self):
        """**用 `layer_reassign` 指新的歸屬工單** → 有人接手了 → 放行。"""
        self.coordinator.create_work("接手的", "R-001", "我來驗鏈路層",
                                     [{"name": "out3.txt"}], "",
                                     validation_layers=["logic", "chain"])
        result = self.coordinator.supersede_work(
            "W-001", ["W-003"], "做法變了",
            layer_reassign={"chain": "W-003"})
        self.assertEqual(result["layer_reassign"], {"chain": "W-003"})

    def test_取代後覆蓋重驗不過整筆退回(self):
        """**取代者驗了那一層，但它屬於別的需求** → 覆蓋重驗不過 → 整筆退回。"""
        self._seed_requirement("R-002", confirmed=True)
        self.declare_layers(("logic", "chain"), "R-002")
        self.coordinator.create_work("別的需求的取代者", "R-002", "換做法",
                                     [{"name": "out9.txt"}], "",
                                     validation_layers=["logic", "chain"])
        with self.assertRaises(ValueError) as ctx:
            self.coordinator.supersede_work("W-001", ["W-003"], "做法變了")
        self.assertIn(workflow.GAP_LAYER_UNCOVERED, str(ctx.exception))
        row = self.conn.execute(
            "SELECT superseded_by FROM works WHERE id = 'W-001'").fetchone()
        self.assertIsNone(row["superseded_by"], "整筆取代退回 → 沒有任何寫入")


if __name__ == "__main__":
    unittest.main()
