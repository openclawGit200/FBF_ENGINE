"""**工作指示（WI）：跨工單的經驗累積。**

**為什麼要有這張表**（2026-11-26 使用者裁決）：
一張 3 小時的工作拆成 6 張半小時的工單，內容幾乎一樣——
**前面那張踩過的坑、找到的做法，後面 5 張必須拿得到**，
否則等於從零開始做六次。

**`handoffs` 解決不了這件事**：它是**按 work_id 存的**，每張工單各自一份，
沒有任何跨工單的查詢路徑。WI 表補的就是這條路徑。

裁決的三件事：
1. **誰記**：PLANNER 在**結案時**記（action=close）。
2. **怎麼給**：**派工提示詞直接帶**（不是讓 WORKER 自己去查）。
3. **範圍**：**只限同專案**，按**標籤**配對。

這個檔守四件事：
- PLANNER 結案時交的 WI 真的進得了表。
- **下一張同類工單的派工提示詞真的帶得到**（端到端）。
- 沒有價值的 WI 不會污染（空的不要進表）。
- 派工提示詞**不會因此變肥**（WI 有數量上限，提示詞有 1,500 字上限）。
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from fbf_engine import workflow  # noqa: E402
from tests.test_fbf_engine import HANDOFF, Harness  # noqa: E402


class TestInstructionsAreStored(Harness):
    """**PLANNER 結案時記的 WI 要真的進得了表**。"""

    def _close_with_instructions(self, instructions, work_id="W-001"):
        """走完整流程到結案，並帶上 WI。"""
        self.make_work()
        self.coordinator.tick()
        self.submit(workflow.DESIGN, self.design_payload(), "ses_thinker", work_id=work_id)
        self.submit(workflow.ACCEPTANCE_DESIGN, self.acceptance_payload(),
                    "ses_planner", work_id=work_id)
        self.submit(workflow.BUILD, self.build_payload(), "ses_worker", work_id=work_id)
        self.submit(workflow.VERIFY, self.verify_payload(), "ses_thinker", work_id=work_id)
        payload = {
            "action": "close",
            "close_reason": "做完了",
            "rework_reason": "", "rework_type": "", "diagnosis": "", "remedy": "",
            "handoff": HANDOFF,
        }
        if instructions is not None:
            payload["instructions"] = instructions
        return self.submit(workflow.ADJUDICATE, payload, "ses_planner", work_id=work_id)

    def test_instructions_reach_the_table(self):
        self._close_with_instructions([
            {"problem": "988 頁跑到一半記憶體爆掉", "solution": "改成分批，每批 100 頁",
             "tags": ["pdf-crop", "R-001"]},
        ])
        rows = self.conn.execute(
            "SELECT work_id, tags, problem, solution FROM work_instructions"
        ).fetchall()
        self.assertEqual(len(rows), 1, "WI 沒進表")
        self.assertEqual(rows[0]["work_id"], "W-001")
        self.assertIn("988 頁", rows[0]["problem"])
        self.assertIn("分批", rows[0]["solution"])

    def test_no_instructions_means_no_rows(self):
        """**沒有值得留的就不要製造噪音**——不交就不寫。"""
        self._close_with_instructions([])
        count = self.conn.execute(
            "SELECT COUNT(*) AS n FROM work_instructions").fetchone()["n"]
        self.assertEqual(count, 0, "沒有交 WI 卻寫進表了")

    def test_incomplete_instructions_are_dropped(self):
        """**只有 problem 沒有 solution 的不要進表**——那是半句話。"""
        self._close_with_instructions([
            {"problem": "有問題", "solution": "", "tags": ["x"]},
            {"problem": "", "solution": "有解法", "tags": ["x"]},
            {"problem": "有問題", "solution": "有解法", "tags": ["x"]},
        ])
        rows = self.conn.execute(
            "SELECT problem FROM work_instructions").fetchall()
        self.assertEqual(len(rows), 1, "不完整的 WI 沒被濾掉")
        self.assertEqual(rows[0]["problem"], "有問題")


class TestInstructionsReachTheNextWorker(Harness):
    """**下一張同類工單的派工提示詞要帶得到**（端到端，這是整個功能的核心）。"""

    def test_the_next_work_gets_the_lesson(self):
        # 第一張單：走到結案，記一條 WI。
        self.make_work()
        self.coordinator.tick()
        self.submit(workflow.DESIGN, self.design_payload(), "ses_thinker")
        self.submit(workflow.ACCEPTANCE_DESIGN, self.acceptance_payload(), "ses_planner")
        self.submit(workflow.BUILD, self.build_payload(), "ses_worker")
        self.submit(workflow.VERIFY, self.verify_payload(), "ses_thinker")
        self.submit(workflow.ADJUDICATE, {
            "action": "close", "close_reason": "做完了",
            "rework_reason": "", "rework_type": "", "diagnosis": "", "remedy": "",
            "instructions": [{"problem": "頁數一多就會記憶體爆掉",
                              "solution": "改成分批處理，每批 100 頁",
                              "tags": ["R-001"]}],
            "handoff": HANDOFF,
        }, "ses_planner")

        # 第二張單：**同一條需求**（→ 同一個標籤）底下的分身工單。
        self.coordinator.create_work("分身工單", "R-001", "同樣的活",
                                     [{"name": "out2.txt"}], "")
        self.coordinator.tick()
        # 走到**施工棒**——WI 是給開工的人看的（2026-11-26 裁決：
        # 「WORKER 開工時可以來這裡看一眼」）。
        self.submit(workflow.DESIGN, self.design_payload(), "ses_thinker",
                    work_id="W-002")
        self.submit(workflow.ACCEPTANCE_DESIGN, self.acceptance_payload(),
                    "ses_planner", work_id="W-002")

        rows = self.conn.execute(
            "SELECT o.payload FROM outbox o JOIN tasks t ON t.id = o.task_id"
            " WHERE o.kind = 'dispatch' AND t.work_id = 'W-002' AND t.stage = ?"
            " ORDER BY o.id", (workflow.BUILD,)).fetchall()
        self.assertTrue(rows, "第二張單沒有派工給 WORKER")
        text = rows[-1]["payload"]
        self.assertIn("記憶體爆掉", text,
                      "後面的工單沒拿到前面的經驗")
        self.assertIn("分批處理", text,
                      "後面的工單沒拿到前面的解法")

    def test_the_work_does_not_get_its_own_lesson(self):
        """**正在結案的單不該把自己的經驗當成「先前的經驗」**。"""
        self.coordinator.create_work("測試工單", "R-001", "做東西",
                                     [{"name": "out.txt"}], "")
        work = workflow.load_work(self.conn, "W-001")
        workflow.store_instructions(self.conn, "W-001", [
            {"problem": "自己的經驗", "solution": "自己的解法", "tags": ["R-001"]}])
        matched = workflow.instructions_for(self.conn, work)
        self.assertEqual(matched, [],
                         "工單配對到了自己寫的 WI")

    def test_the_designer_does_not_get_them(self):
        """**THINKER 設計解法時不帶 WI**（2026-11-26 使用者裁決）。

        **這是最容易出事的一條**：他要在解法設計時**不受既有做法的框限**——
        帶了 WI 會污染他的思路，讓他只會往既有解法裡想。
        **設計要獨立，選擇才需要參考。**

        WI 放在**另一張單**（W-002）上，否則 W-001 會因為「排除自己」
        而配對不到——那樣這條測試就會**因為錯誤的原因通過**。
        """
        self.make_work()
        self.coordinator.tick()
        self.coordinator.create_work("先前的單", "R-001", "同類的活",
                                     [{"name": "old.txt"}], "")
        workflow.store_instructions(self.conn, "W-002", [
            {"problem": "先前的坑", "solution": "先前的解法", "tags": ["R-001"]}])
        self.coordinator.tick()
        rows = self.conn.execute(
            "SELECT o.payload FROM outbox o JOIN tasks t ON t.id = o.task_id"
            " WHERE o.kind = 'dispatch' AND t.work_id = 'W-001'"
            " AND t.stage = ? ORDER BY o.id",
            (workflow.DESIGN,)).fetchall()
        self.assertTrue(rows, "沒有派 design 棒")
        text = rows[-1]["payload"]
        self.assertNotIn("先前的坑", text,
                         "design 棒帶了 WI——會污染解法設計的思路")

    def test_the_planner_gets_them_when_selecting_a_solution(self):
        """**PLANNER 挑選解法時要帶 WI**（同一則裁決的另一面）。

        選案時多一分參考：哪些做法已被驗證可行、哪些坑已有人踩過。
        """
        self.make_work()
        self.coordinator.tick()
        self.coordinator.create_work("先前的單", "R-001", "同類的活",
                                     [{"name": "old.txt"}], "")
        workflow.store_instructions(self.conn, "W-002", [
            {"problem": "先前的坑", "solution": "先前的解法", "tags": ["R-001"]}])
        self.submit(workflow.DESIGN, self.design_payload(), "ses_thinker")
        rows = self.conn.execute(
            "SELECT o.payload FROM outbox o JOIN tasks t ON t.id = o.task_id"
            " WHERE o.kind = 'dispatch' AND t.work_id = 'W-001'"
            " AND t.stage = ? ORDER BY o.id",
            (workflow.ACCEPTANCE_DESIGN,)).fetchall()
        self.assertTrue(rows, "沒有派 acceptance_design 棒")
        text = rows[-1]["payload"]
        self.assertIn("先前的坑", text, "PLANNER 選案時沒帶 WI")
        self.assertIn("先前的解法", text, "PLANNER 選案時沒帶 WI 的解法")

    def test_the_decompose_stage_cannot_have_any(self):
        """**分解關結構上不可能有 WI**（2026-11-26 使用者指出）。

        分解關是「三段啟動的第 3 段」：**第一張工單建立前**派一次，
        而且派發之後就**不會再派**（守衛：已有任何工單 → 收掉 decompose task）。

        而 WI 的每一筆都掛在一張**已存在且已結案**的工單上
        （`work_instructions.work_id` 外鍵參照 `works`）。
        **分解時 `works` 表是空的 → WI 必然是空的。**

        所以這裡守的是「**不要在分解關加 WI 段**」——
        那只會讓提示詞多一段永遠空的內容。
        """
        count = self.conn.execute(
            "SELECT COUNT(*) AS n FROM works").fetchone()["n"]
        self.assertEqual(count, 0, "測試前提不對：已經有工單了")
        rows = self.conn.execute(
            "SELECT COUNT(*) AS n FROM work_instructions").fetchone()["n"]
        self.assertEqual(rows, 0, "沒有工單卻有 WI——資料模型壞了")

    def test_unrelated_work_gets_nothing(self):
        """**標籤不合就不給**——不相干的經驗是噪音，不是幫助。"""
        self._seed_requirement("R-002")
        self.coordinator.create_work("測試工單", "R-001", "做東西",
                                     [{"name": "out.txt"}], "")
        self.coordinator.create_work("別的需求", "R-002", "別的事",
                                     [{"name": "out2.txt"}], "")
        workflow.store_instructions(self.conn, "W-001", [
            {"problem": "R-001 的經驗", "solution": "解法", "tags": ["R-001"]}])
        other = workflow.load_work(self.conn, "W-002")
        matched = workflow.instructions_for(self.conn, other)
        self.assertEqual(matched, [], "不同需求卻配對到了 WI")


class TestInstructionsStayThin(Harness):
    """**WI 進了提示詞，但不能把提示詞撐爆**。

    提示詞有 1,500 字的硬上限（`tests/test_prompt_thin.py` 守著）。
    WI 帶太多會把方法段擠掉——那比沒有 WI 更糟。
    """

    def test_only_a_few_instructions_are_carried(self):
        self.make_work()
        for i in range(10):
            workflow.store_instructions(self.conn, "W-001", [
                {"problem": "問題 %d" % i, "solution": "解法 %d" % i,
                 "tags": ["R-001"]}])
        # 讓 W-002 能配對到（W-001 的 WI 被排除在 W-001 自己之外）
        self.coordinator.create_work("分身工單", "R-001", "同樣的活",
                                     [{"name": "out2.txt"}], "")
        self.coordinator.tick()
        # **走到真正「帶 WI」的那一棒**（2026-11-27 使用者裁決：
        # WI 給 WORKER 棒與 PLANNER 的驗收方式設計棒；THINKER 棒刻意不帶）。
        # 順帶走過「一張一張派」：席位上已有單 → 下一張延後 → 做完才派。
        self.submit(workflow.DESIGN, self.design_payload(), "ses_thinker",
                    work_id="W-001")
        self.submit(workflow.DESIGN, self.design_payload(), "ses_thinker",
                    work_id="W-002")
        self.submit(workflow.ACCEPTANCE_DESIGN, self.acceptance_payload(),
                    "ses_planner", work_id="W-001")
        rows = self.conn.execute(
            "SELECT o.payload FROM outbox o JOIN tasks t ON t.id = o.task_id"
            " WHERE o.kind = 'dispatch' AND t.work_id = 'W-002' AND t.stage = ?"
            " ORDER BY o.id", (workflow.ACCEPTANCE_DESIGN,)).fetchall()
        self.assertTrue(rows, "第二張單沒有派工到 PLANNER 的驗收方式設計棒")
        text = rows[-1]["payload"]
        # **數 WI 的條數**（不要數「→」——提示詞裡別處也有箭號）。
        carried = sum(1 for i in range(10) if ("問題 %d" % i) in text)
        self.assertGreater(carried, 0, "這一棒根本沒帶 WI")
        self.assertLessEqual(carried, workflow.WI_MAX_IN_PROMPT,
                             "帶了太多 WI")
        self.assertLess(len(text), workflow.PROMPT_LIMIT, "WI 把派工提示詞撐爆了")

    def test_the_limit_is_small_enough_to_fit(self):
        """上限要真的塞得進提示詞——不是隨便定的數字。"""
        self.assertLessEqual(workflow.WI_MAX_IN_PROMPT, 5,
                             "WI 上限太大，提示詞塞不下")

    def test_the_cli_can_read_them(self):
        """CLI 可讀——不然資料寫進去就沒人看得到。"""
        import subprocess
        cli = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                           "fbf.py")
        env = dict(os.environ, FBF_PROJECT_ROOT=self.tmp)
        out = subprocess.run([sys.executable, cli, "review", "instructions"],
                             capture_output=True, text=True, env=env, cwd=self.tmp)
        self.assertEqual(out.returncode, 0, out.stderr)
        data = json.loads(out.stdout)
        self.assertTrue(data["ok"])
        self.assertIn("instructions", data)


if __name__ == "__main__":
    unittest.main()
