"""**契約先行（DUMMY）**——相依工單不必全部串行等。

**為什麼要有這個機制**（2026-12-01，使用者構想）：
live 實測 `客戶產品搜尋網站` 一天：W-011～W-014 全部 `depends_on` 在 W-010
（或其下游），W-010 從 13:51 跑到 17:28 → **9.6 小時只有一張單在進行**，
PLANNER 席位利用率只有 15%。

**使用者裁決的解法**：相依工單 A→B→C 若只需要 A 的**介面／資料格式**，
PLANNER 在切單時先「模擬」出 A 的假產出（DUMMY）→ B 就能**先開工**；
最後補一張 D 工單（一致性比對）等真的產出來比。
→ 依賴鏈從「串行等三張」變成「**只有最後一張等**」。

**這個檔守四件事**：
1. `contract_on`（軟依賴）**不阻擋派工**——前置沒結案，下游照契約就能開工。
2. `depends_on`（硬依賴）**仍然阻擋**——舊語意完全不變（不破壞既有工單）。
3. 同一張前置**不能同時**出現在兩邊（自相矛盾 → 擋下並說清楚）。
4. 用了 DUMMY 卻**沒有**一致性比對工單 → 健康巡檢報出來（落差沒人發現＝引擎失職）。
"""
from __future__ import annotations

import json
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from fbf_engine import workflow  # noqa: E402
from tests.test_fbf_engine import Harness  # noqa: E402


class TestContractFirstDependency(Harness):
    """契約先行（DUMMY）的派工閘門與驗證。"""

    def _work_with_contract(self, work_id="W-002", contracts=None, deps=None):
        return self.coordinator.create_work(
            "下游工單", "R-001", "照契約做下游", [{"name": "out.txt"}], "",
            depends_on=deps, contract_on=contracts)

    def test_soft_dependency_does_not_block_dispatch(self):
        """**前置沒結案，下游照契約就能開工**——這是整個機制存在的理由。"""
        self.make_work("W-001")
        # **讓 W-001 不要佔住 THINKER 席位**：引擎一次只派一張，
        # W-001 停在 backlog 會先被派去 design（THINKER 棒）→
        # 下游 W-002 雖然可以派，卻沒有空席位。
        # 這裡把 W-001 直接推到 build（WORKER 棒），留空 THINKER 給 W-002。
        self.conn.execute(
            "UPDATE works SET state='build' WHERE id='W-001'")
        self._work_with_contract("W-002", {"W-001": "介面：GET /api/x 回 {id, status}"})
        # W-001 還沒結案 → 舊語意下 W-002 應該被卡住。
        self.assertEqual(self.state("W-001"), workflow.BUILD)
        self.coordinator.tick()
        task = self.open_task("W-002")
        self.assertIsNotNone(task,
                             "軟依賴的前置還沒結案，下游應該已經能開工（契約先行）")
        self.assertEqual(task["stage"], workflow.DESIGN)

    def test_hard_dependency_still_blocks(self):
        """**硬依賴的舊語意完全不變**——這是回歸保護。"""
        self.make_work("W-001")
        self.conn.execute("UPDATE works SET state='build' WHERE id='W-001'")
        self._work_with_contract("W-002", deps=["W-001"])
        self.coordinator.tick()
        self.assertIsNone(self.open_task("W-002"),
                          "depends_on 的前置沒結案，不該派工")

    def test_same_predecessor_cannot_be_both(self):
        """同一張前置不能既等結案又等契約——自相矛盾要擋下。"""
        self.make_work("W-001")
        with self.assertRaises(ValueError) as ctx:
            self._work_with_contract("W-002", {"W-001": "契約"}, deps=["W-001"])
        self.assertIn("contract_on", str(ctx.exception))
        self.assertIn("depends_on", str(ctx.exception))

    def test_contract_summary_must_not_be_empty(self):
        """**空契約等於沒契約**——下游會無從依循，擋下。"""
        self.make_work("W-001")
        with self.assertRaises(ValueError) as ctx:
            self._work_with_contract("W-002", {"W-001": "   "})
        self.assertIn("契約摘要", str(ctx.exception))

    def test_unknown_predecessor_rejected(self):
        with self.assertRaises(ValueError) as ctx:
            self._work_with_contract("W-002", {"W-999": "契約"})
        self.assertIn("W-999", str(ctx.exception))

    def test_contract_on_is_stored(self):
        """契約要留在正本裡（下游角色靠 fbflow_read 讀它）。"""
        self.make_work("W-001")
        self._work_with_contract("W-002", {"W-001": "介面：GET /api/x 回 {id}"})
        row = self.conn.execute(
            "SELECT contract_on FROM works WHERE id='W-002'").fetchone()
        stored = json.loads(row["contract_on"])
        self.assertEqual(list(stored.keys()), ["W-001"])
        self.assertIn("GET /api/x", stored["W-001"])

    def test_decompose_prompt_teaches_dummy(self):
        """**PLANNER 拆單提示詞要教這件事**——不然機制不會被使用。"""
        from fbf_engine import prompts
        text = prompts.render_decompose_prompt("T-000001", "")
        self.assertIn("contract_on", text,
                      "拆單提示詞要教 PLANNER 用 contract_on 讓相依單並行")
        self.assertIn("一致性比對", text,
                      "拆單提示詞要教 PLANNER 補一致性比對工單")
        self.assertIn("DUMMY", text,
                      "拆單提示詞要說明 DUMMY 這件事")

    def test_planner_role_rule_teaches_dummy(self):
        """角色規則正本也要有——提示詞與規則兩邊共用才不會漂移。"""
        from fbf_engine import prompts
        rules = " ".join(prompts.ROLE_RULES["PLANNER"])
        self.assertIn("contract_on", rules)
        self.assertIn("一致性比對", rules)


class TestDummyNeedsComparison(Harness):
    """**DUMMY 的安全網**：沒有一致性比對工單 → 問人。"""

    def _dummy_work(self):
        self.make_work("W-001")
        self.coordinator.create_work(
            "下游工單", "R-001", "照 DUMMY 做", [{"name": "out.txt"}], "",
            contract_on={"W-001": "介面：GET /api/x 回 {id}"})

    def test_missing_comparison_is_reported(self):
        """用了 DUMMY 卻沒有比對工單 → 健康巡檢要報（落差沒人發現＝引擎失職）。"""
        self._dummy_work()
        problems = self.coordinator.health_check()
        codes = [p["code"] for p in problems]
        self.assertIn("dummy_without_comparison", codes,
                      "用了 DUMMY 卻沒有一致性比對工單，必須報出來")

    def test_comparison_work_silences_the_report(self):
        """補了比對工單（depends_on 列出全部相關工單）→ 不再報。"""
        self._dummy_work()
        self.coordinator.create_work(
            "一致性比對", "R-001", "比對真實產出與 DUMMY", [{"name": "cmp.md"}], "",
            depends_on=["W-001", "W-002"])
        problems = self.coordinator.health_check()
        codes = [p["code"] for p in problems]
        self.assertNotIn("dummy_without_comparison", codes,
                         "已經有一致性比對工單，不該再報")

    def test_report_names_the_works_involved(self):
        """訊息要講清楚是哪幾張單、要怎麼修。"""
        self._dummy_work()
        problems = self.coordinator.health_check()
        hit = [p for p in problems if p["code"] == "dummy_without_comparison"]
        self.assertTrue(hit)
        message = hit[0]["message"]
        self.assertIn("W-002", message)
        self.assertIn("W-001", message)
        self.assertIn("一致性比對", message)


class TestContractOnDoesNotFakeIdle(Harness):
    """**軟依賴的單不算「被卡住」**——席位的閒置判斷要看對。"""

    def test_seat_not_idle_when_soft_dep_available(self):
        """下游能開工時，那個席位**不算閒置**（有活可做）。"""
        self.make_work("W-001")
        self.coordinator.create_work(
            "下游工單", "R-001", "照契約做", [{"name": "out.txt"}], "",
            contract_on={"W-001": "介面：GET /api/x"})
        row = self.conn.execute(
            "SELECT state FROM works WHERE id='W-002'").fetchone()
        self.assertEqual(row["state"], workflow.BACKLOG)


if __name__ == "__main__":
    unittest.main()
