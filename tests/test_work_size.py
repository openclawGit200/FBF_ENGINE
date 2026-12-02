"""**工單大小要有判斷依據**——單張工單原則上不超過 30 分鐘的施工時間。

**背景（實測）**：一個 988 頁型錄的專案裡，988 頁那張工單單獨燒掉
全案 **81.9%** 的 token（161M／197M）、跑了 **182 分鐘**；
同一案的 12 頁試點單只要 **15 分鐘／12M token**。
量差 13 倍，工單數卻只差 1 張——超大的工單把失敗成本綁在「幾小時」上。

**這條規則的定位**：**判斷依據，不是硬門檻**（2026-11-26 使用者裁決）。
所以這裡守的是「規則有沒有講清楚、有沒有送到該聽的人手上」，
不是「引擎會不會擋單」——擋單會讓不可分割的工作沒法開。

守三件事：
1. **規則正本有寫**（`SKILL.md` 與 `spec/`）——兩處都要有，因為它們是
   互相對照的正本，只改一處會出現版本分歧。
2. **兩個關都看得到**——PLANNER 分解時（`SKILL.md`）與 THINKER 設計時
   （`design_note`／`rework_plan` 的必填說明）。
3. **派工提示詞帶得到**——只寫在文件裡沒用：session 動工前不一定讀得到，
   提示詞裡的短規則才是實測有效的路徑。
"""
from __future__ import annotations

import io
import os
import unittest

from fbf_engine import workflow

#: 套件根目錄（本檔的上上一層）。
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

#: 單張工單的施工時間上限（原則值）。
LIMIT_MINUTES = 30


def _read(path: str) -> str:
    with io.open(path, encoding="utf-8", errors="replace") as fh:
        return fh.read()


class TestRuleIsInBothCanonFiles(unittest.TestCase):
    """**兩份正本都要有**——它們互相對照，只改一處會版本分歧。"""

    def test_skill_md_states_the_limit(self):
        text = _read(os.path.join(ROOT, "SKILL.md"))
        self.assertIn(str(LIMIT_MINUTES), text,
                      "SKILL.md 沒寫工單大小的上限")
        self.assertIn("半小時", text,
                      "SKILL.md 沒把上限講成人話")

    def test_spec_states_the_limit(self):
        text = _read(os.path.join(ROOT, "spec", "FBF ENGINE工作流.md"))
        self.assertIn(str(LIMIT_MINUTES), text,
                      "spec 沒寫工單大小的上限")

    def test_both_files_explain_why(self):
        """有上限也要有理由——否則下個模型會當成無來源的規矩繞過。"""
        for name in ("SKILL.md", os.path.join("spec", "FBF ENGINE工作流.md")):
            text = _read(os.path.join(ROOT, name))
            self.assertIn("失敗成本", text,
                          "%s 沒講明為什麼要限制工單大小" % name)

    def test_the_limit_is_not_a_hard_gate(self):
        """**它是判斷依據，不是硬門檻**（使用者裁決）。

        規則文字必須明講這點，並且明講「不可分割的事不要硬拆」——
        否則會逼出假的兩張工單。
        """
        text = _read(os.path.join(ROOT, "SKILL.md"))
        self.assertIn("不是硬門檻", text,
                      "SKILL.md 沒說清楚這是判斷依據而非硬門檻")
        self.assertIn("不可分割", text,
                      "SKILL.md 沒講『不可分割的事不要硬拆』")


class TestBothGatesGetTheRule(unittest.TestCase):
    """**兩個關都要判斷一次**：PLANNER 分解時、THINKER 設計時。"""

    def test_design_contract_asks_for_the_estimate(self):
        """design 關的必填說明要提到施工時間估算。"""
        contract = workflow.stage_contract(workflow.DESIGN)
        note = contract.get("required_note") or ""
        self.assertIn("施工時間", note,
                      "design 關沒要求估施工時間")
        self.assertIn(str(LIMIT_MINUTES), note,
                      "design 關的說明沒提到 %d 分鐘" % LIMIT_MINUTES)

    def test_rework_design_contract_asks_for_the_estimate(self):
        """重工同樣要判斷——重工就是「再做一次」，失敗成本一樣。"""
        contract = workflow.stage_contract(workflow.REWORK_DESIGN)
        note = contract.get("required_note") or ""
        self.assertIn("施工時間", note,
                      "重工設計關沒要求估施工時間")

    def test_no_hard_gate_was_added(self):
        """**不因為超標就擋單**——擋單會讓不可分割的工作開不出來。

        檢查方式：`works` 表沒有耗時欄位、也沒有新的缺口代碼。
        若日後有人把它改成硬門檻，這條會先紅。
        """
        from fbf_engine import store
        import sqlite3
        conn = sqlite3.connect(":memory:")
        conn.row_factory = sqlite3.Row
        store.init_db(conn)
        columns = {r["name"] for r in conn.execute("PRAGMA table_info(works)")}
        for banned in ("estimated_minutes", "duration_minutes", "estimated_tokens"):
            self.assertNotIn(banned, columns,
                             "works 表多了耗時欄位 `%s`——這條規則不該有硬門檻"
                             % banned)
        conn.close()


class TestRuleReachesThePrompt(unittest.TestCase):
    """**只寫在文件裡沒用**——提示詞才是實測有效的路徑。

    實測（2026-11-25）：THINKER 沒被事前告知「至少兩案」就只交 1 案，
    白跑一輪。同一個道理：耗時上限要進到提示詞裡。
    """

    def test_decompose_prompt_carries_the_rule(self):
        """**PLANNER 分解棒**——這是真正做拆分的那一關。

        分解棒跟 design 棒是**兩個不同的提示詞**（`render_decompose_prompt`
        對 `dispatch`），所以兩邊都要各自帶規則；只改一邊等於沒改。
        """
        from fbf_engine import prompts
        text = prompts.render_decompose_prompt("T-000001", "")
        self.assertIn(str(LIMIT_MINUTES), text,
                      "分解棒提示詞沒帶工單大小上限")

    def test_decompose_prompt_carries_the_evidence(self):
        """要帶**實測數字**——沒有數字，30 分鐘只是憑空來的規矩。"""
        from fbf_engine import prompts
        text = prompts.render_decompose_prompt("T-000001", "")
        self.assertIn("81.9%", text,
                      "分解棒提示詞沒帶實測數字（988 頁那張佔 81.9%）")

    def test_design_prompt_carries_the_rule(self):
        from tests.test_prompt_thin import Harness

        class _Case(Harness):
            def runTest(self):
                pass

        case = _Case()
        case.setUp()
        try:
            case.make_work()
            case.coordinator.tick()
            row = case.conn.execute(
                "SELECT payload FROM outbox WHERE kind = 'dispatch' ORDER BY id LIMIT 1"
            ).fetchone()
            self.assertIsNotNone(row, "沒有派工提示詞")
            payload = row["payload"]
            self.assertIn(str(LIMIT_MINUTES), payload,
                          "design 棒提示詞沒帶工單大小上限")
        finally:
            case.tearDown()

    def test_design_prompt_carries_the_evidence(self):
        """**兩邊都要帶實測數字**（D51）。

        分解棒跟 design 棒是兩個不同的提示詞——只在一邊帶，
        等於「這張單已經拆好了就不會再拆大」，那條路會漏。
        """
        from tests.test_prompt_thin import Harness

        class _Case(Harness):
            def runTest(self):
                pass

        case = _Case()
        case.setUp()
        try:
            case.make_work()
            case.coordinator.tick()
            row = case.conn.execute(
                "SELECT payload FROM outbox WHERE kind = 'dispatch' ORDER BY id LIMIT 1"
            ).fetchone()
            self.assertIsNotNone(row, "沒有派工提示詞")
            self.assertIn("81.9%", row["payload"],
                          "design 棒提示詞沒帶實測數字（988 頁那張佔 81.9%）")
        finally:
            case.tearDown()


if __name__ == "__main__":
    unittest.main()
