"""**經驗提醒退場與分流**（完整規劃 8.5b）。

**經驗提醒（WI）不是一個籃子**：格式類（欄位、格式、證據形狀）與判斷類
（品味、取捨、脈絡判斷）**該給的人不一樣**。

**分流寫死**（8.5b）：
- **格式類**（`kind='contract'`）→ **全部角色都投遞**（含思考者）。
  格式是硬規則 → 設計解法的時候也該知道（少一個欄位就做錯形狀）。
- **判斷類**（`kind='judgment'`）→ **維持現行投遞範圍**
  （WORKER 棒與 PLANNER 的驗收方式設計棒；**THINKER 棒刻意不帶**——
  2026-11-26 使用者裁決：設計要獨立，選擇才需要參考）。
- 查詢條件加 `status='active'` → **退場的經驗不再投遞**。
- 候選升級成守衛或技能後 → **來源經驗標 `retired`**（文件已經變成程式了，
  繼續投遞只是噪音）。

**這個檔守四件事**（§14.6 的 8.5 案例）：
1. 格式類經驗投遞給思考者。
2. 判斷類經驗不投遞給思考者（維持現行投遞範圍）。
3. `status='retired'` 的經驗不再投遞。
4. 升級後來源經驗標 `retired`。
"""
from __future__ import annotations

import json
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from fbf_engine import store, workflow  # noqa: E402
from tests.test_fbf_engine import Harness  # noqa: E402

#: `rule_pipeline` 是第三期（8.1b）才會建的模組 → 防護式匯入，
#: 讓每個案例各自紅（紅的原因＝功能未施工）。
try:
    from fbf_engine import rule_pipeline  # noqa: E402
except ImportError:  # pragma: no cover - 第三期施工前都走這裡
    rule_pipeline = None


class InstructionKindHarness(Harness):
    """共用輔助：造經驗、找派工提示詞。"""

    def insert_instruction(self, work_id, problem, solution, tags,
                           kind="judgment", status="active"):
        """寫一條經驗提醒（`work_instructions`）。

        `kind`／`status` 直接指定——這兩欄是 8.5b 新增的
        （`kind` 只能 `contract`／`judgment`，`status` 只能 `active`／`retired`）。
        """
        with store.tx(self.conn):
            cursor = self.conn.execute(
                "INSERT INTO work_instructions(work_id, tags, problem, solution,"
                " created_at, kind, status) VALUES (?,?,?,?,?,?,?)",
                (work_id, json.dumps(list(tags), ensure_ascii=False),
                 problem, solution, store.now(), kind, status))
            return int(cursor.lastrowid)

    def dispatch_text(self, work_id, stage):
        """某一棒派工提示詞的內容。"""
        row = self.conn.execute(
            "SELECT o.payload FROM outbox o JOIN tasks t ON t.id = o.task_id"
            " WHERE o.kind = 'dispatch' AND t.work_id = ? AND t.stage = ?"
            " ORDER BY o.id DESC LIMIT 1", (work_id, stage)).fetchone()
        return str(row["payload"] or "") if row else ""

    def instruction_status(self, instruction_id):
        row = self.conn.execute(
            "SELECT status, kind FROM work_instructions WHERE id = ?",
            (instruction_id,)).fetchone()
        return (str(row["status"] or ""), str(row["kind"] or "")) if row else ("", "")

    def two_works(self):
        """兩張同需求（同一批標籤）的工單：W-001 是被派工的，W-002 掛經驗。"""
        self.make_work()
        self.coordinator.create_work("先前的單", "R-001", "同類的活",
                                     [{"name": "old.txt"}], "")


class TestInstructionKindDelivery(InstructionKindHarness):
    """8.5 案例一：**格式類投遞給思考者**／**判斷類不投遞給思考者**。"""

    def test_格式類經驗投遞給思考者(self):
        """`kind='contract'` → **design 棒（思考者）也要帶**。"""
        self.two_works()
        self.insert_instruction("W-002", "格式坑：少一個必填欄位",
                                "格式解：照格式類模板把欄位補齊",
                                ["R-001"], kind="contract")
        self.coordinator.tick()
        text = self.dispatch_text("W-001", workflow.DESIGN)
        self.assertTrue(text, "沒有派 design 棒（測試前提不對）")
        self.assertIn("格式坑：少一個必填欄位", text,
                      "格式類經驗要投遞給思考者")

    def test_判斷類經驗不投遞給思考者(self):
        """`kind='judgment'` → 維持現行投遞範圍：**THINKER 棒不帶**。"""
        self.two_works()
        self.insert_instruction("W-002", "判斷坑：需求講不清楚",
                                "判斷解：先回頭問人再動手",
                                ["R-001"], kind="judgment")
        self.coordinator.tick()
        text = self.dispatch_text("W-001", workflow.DESIGN)
        self.assertTrue(text, "沒有派 design 棒（測試前提不對）")
        self.assertNotIn("判斷坑：需求講不清楚", text,
                         "判斷類經驗不投遞給思考者（設計要獨立）")

    def test_判斷類經驗照樣投遞給施工棒(self):
        """**維持現行投遞範圍**：判斷類照樣給 WORKER 棒（別把功能改壞了）。"""
        self.two_works()
        self.insert_instruction("W-002", "判斷坑：需求講不清楚",
                                "判斷解：先回頭問人再動手",
                                ["R-001"], kind="judgment")
        self.coordinator.tick()
        self.submit(workflow.DESIGN, self.design_payload(), "ses_thinker")
        self.submit(workflow.ACCEPTANCE_DESIGN, self.acceptance_payload(),
                    "ses_planner")
        text = self.dispatch_text("W-001", workflow.BUILD)
        self.assertTrue(text, "沒有派 build 棒（測試前提不對）")
        self.assertIn("判斷坑：需求講不清楚", text,
                      "判斷類經驗維持現行投遞範圍（WORKER 棒要帶）")


class TestInstructionRetirement(InstructionKindHarness):
    """8.5 案例二：**退場的經驗不再投遞**。"""

    def test_退場的經驗不再投遞(self):
        """`status='retired'` → 不投遞（格式類也一樣）。"""
        self.two_works()
        self.insert_instruction("W-002", "退場坑：以前的做法",
                                "退場解：已經變成程式守衛了",
                                ["R-001"], kind="contract", status="retired")
        self.coordinator.tick()
        text = self.dispatch_text("W-001", workflow.DESIGN)
        self.assertTrue(text, "沒有派 design 棒（測試前提不對）")
        self.assertNotIn("退場坑：以前的做法", text,
                         "退場的經驗不該再投遞")

    def test_退場的經驗也不投遞給施工棒(self):
        """退場是**全面**不再投遞（查詢條件加 `status='active'`）。"""
        self.two_works()
        self.insert_instruction("W-002", "退場坑：以前的做法",
                                "退場解：已經變成程式守衛了",
                                ["R-001"], kind="judgment", status="retired")
        self.coordinator.tick()
        self.submit(workflow.DESIGN, self.design_payload(), "ses_thinker")
        self.submit(workflow.ACCEPTANCE_DESIGN, self.acceptance_payload(),
                    "ses_planner")
        text = self.dispatch_text("W-001", workflow.BUILD)
        self.assertTrue(text, "沒有派 build 棒（測試前提不對）")
        self.assertNotIn("退場坑：以前的做法", text,
                         "退場的經驗不該再投遞給施工棒")


class TestSourceInstructionsRetiredOnPromotion(InstructionKindHarness):
    """8.5 案例三：**升級後來源經驗標 `retired`**。"""

    def _seed_candidate(self, instruction_ids):
        """造一筆候選，`evidence_refs` 記下來源經驗的編號（8.1c 聚合時記下）。"""
        with store.tx(self.conn):
            cursor = self.conn.execute(
                "INSERT INTO rule_candidates(source, statement, evidence_refs,"
                " first_seen, last_seen, created_at, updated_at)"
                " VALUES (?,?,?,?,?,?,?)",
                ("manual", "把這個做法變成常駐規則",
                 json.dumps([int(one) for one in instruction_ids], ensure_ascii=False),
                 store.now(), store.now(), store.now(), store.now()))
            return int(cursor.lastrowid)

    def test_升級後來源經驗標退場(self):
        """候選升級 → 來源經驗逐筆標 `retired`（不准繼續投遞）。"""
        self.assertIsNotNone(rule_pipeline, "rule_pipeline 還沒建立")
        self.two_works()
        instruction_id = self.insert_instruction(
            "W-002", "升級坑：以前靠人記", "升級解：現在有程式守衛了",
            ["R-001"], kind="contract")
        candidate_id = self._seed_candidate([instruction_id])
        rule_pipeline.retire_source_instructions(self.conn, candidate_id)
        status, _kind = self.instruction_status(instruction_id)
        self.assertEqual(status, "retired",
                         "升級後來源經驗要標 retired（實際：%r）" % status)

    def test_升級後來源經驗不再投遞(self):
        """標了退場 → 派工提示詞裡就不該再出現。"""
        self.assertIsNotNone(rule_pipeline, "rule_pipeline 還沒建立")
        self.two_works()
        instruction_id = self.insert_instruction(
            "W-002", "升級坑：以前靠人記", "升級解：現在有程式守衛了",
            ["R-001"], kind="contract")
        candidate_id = self._seed_candidate([instruction_id])
        rule_pipeline.retire_source_instructions(self.conn, candidate_id)
        self.coordinator.tick()
        text = self.dispatch_text("W-001", workflow.DESIGN)
        self.assertTrue(text, "沒有派 design 棒（測試前提不對）")
        self.assertNotIn("升級坑：以前靠人記", text,
                         "升級後的來源經驗不該再投遞")


class TestInstructionKindGapContract(unittest.TestCase):
    """**缺口代碼三件套**（§14.7 通用條款）：常數 ＋ 說明文字。"""

    def test_每個缺口代碼都有常數跟說明文字(self):
        missing = []
        for name, value in vars(workflow).items():
            if not name.startswith("GAP_") or not isinstance(value, str):
                continue
            if "." not in value:
                continue
            if not (workflow.GAP_HINTS.get(value) or "").strip():
                missing.append(value)
        self.assertEqual(missing, [], "有缺口代碼沒有說明文字")


if __name__ == "__main__":
    unittest.main()
