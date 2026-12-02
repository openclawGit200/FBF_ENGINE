"""**MCP 層的兩個回饋要回饋到 FBF 工作流**（2026-12-02，`PRJ-8BW3EJ` 結案後）。

**為什麼要有這個檔**：那一輪暴露的問題**不在引擎裡、在工作流的規則裡**——
引擎只會報「這張單太大」（`work_too_big`）與「驗收條款沒對上」，
但**規則本身**沒有教 PLANNER／THINKER 該怎麼估時、該怎麼寫對帳條款。
→ 這兩點寫進**規則正本**（`workflow` 的常數＋`prompts` 的角色規則與逐棒提示），
  讓下一輪的工單天生就估得準、驗得對。

**兩點回饋**（使用者裁決）：

1. **工單估時要按「大檔加權」**
   W-013 那張 4MB 內聯檔實際 build 544 分 vs 預估 10–15 分（36 倍）。
   → 估時看**要動的檔案大小**，不是看要加幾行。

2. **閘門「接受未執行」要可對帳**
   `:18084 /submit/3d` 回 200 給 prompt_id，但 ComfyUI 查無此筆。
   → 靠閘門「接受」當證據的 check，**必須加一條對帳條款**。
"""
from __future__ import annotations

import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from fbf_engine import prompts, workflow  # noqa: E402


class TestBigFileWeightedEstimate(unittest.TestCase):
    """第 1 點：估時按大檔加權。"""

    def test_the_table_exists(self):
        """參考表要有一個**可查的形狀**（大小 → 估時下限）。"""
        self.assertTrue(workflow.FILE_SIZE_ESTIMATE_FLOOR)
        for size, minutes in workflow.FILE_SIZE_ESTIMATE_FLOOR:
            self.assertTrue(size)
            self.assertGreater(minutes, 0, "估時下限必須是正數")

    def test_the_note_carries_the_measured_evidence(self):
        """提示要帶著**實測依據**（36 倍），不然又是一句沒有根據的規矩。"""
        note = workflow.BIG_FILE_ESTIMATE_NOTE
        self.assertIn("544", note, "要寫出實測的 544 分鐘")
        self.assertIn("36", note, "要寫出實測的倍數（36 倍）")

    def test_decompose_prompt_teaches_it(self):
        """**拆單棒**是估時的源頭 → 那裡一定要教。"""
        text = prompts.render_decompose_prompt("T-000001", "")
        self.assertIn("大檔", text)
        self.assertIn("544", text)

    def test_planner_role_rule_teaches_it(self):
        from_prompts = " ".join(prompts.ROLE_RULES["PLANNER"])
        self.assertIn("大檔", from_prompts)

    def test_design_stage_teaches_it(self):
        """**解法設計棒**也要教（design_note 在那裡估時）。"""
        rules = prompts.METHOD_NOTES[workflow.DESIGN]
        self.assertTrue(any("大檔" in line for line in rules),
                        "解法設計棒要教大檔加權估時")


class TestGateAcceptanceMustBeReconciled(unittest.TestCase):
    """第 2 點：閘門「接受」要能對帳。"""

    def test_acceptance_design_stage_teaches_it(self):
        """**驗收方式設計棒**是寫 check 的地方 → 對帳條款要教在那裡。"""
        rules = prompts.METHOD_NOTES[workflow.ACCEPTANCE_DESIGN]
        joined = " ".join(rules)
        self.assertIn("對帳", joined,
                      "驗收方式設計棒要教『閘門接受要對得上帳』")
        self.assertIn("N 秒", joined,
                      "要說明對帳有時間界線（送出後 N 秒內查得到）")

    def test_planner_role_rule_teaches_it(self):
        joined = " ".join(prompts.ROLE_RULES["PLANNER"])
        self.assertIn("對帳", joined)

    def test_the_measured_case_is_named(self):
        """要帶著**實測案例**（:18084 /submit/3d 回 200 但查無此筆）。"""
        rules = " ".join(prompts.METHOD_NOTES[workflow.ACCEPTANCE_DESIGN])
        self.assertIn("submit/3d", rules)
        self.assertIn("prompt_id", rules)


class TestSpecIsTheSingleSource(unittest.TestCase):
    """**規則只有一份定義**——spec 與程式要一致，不能各說各的。"""

    def _spec_text(self):
        path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                            "spec", "FBF ENGINE工作流.md")
        with open(path, encoding="utf-8") as handle:
            return handle.read()

    def test_spec_has_the_big_file_rule(self):
        self.assertIn("大檔", self._spec_text(),
                      "spec 正本要有大檔加權估時的規則")

    def test_spec_has_the_reconciliation_rule(self):
        self.assertIn("對帳", self._spec_text(),
                      "spec 正本要有閘門對帳的規則")


if __name__ == "__main__":
    unittest.main()
