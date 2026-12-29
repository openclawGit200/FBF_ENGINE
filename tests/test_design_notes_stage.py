"""**「設計決策回報」關卡**（2026-12-29 使用者指示）。

**使用者要的**：「不要動 GRILL ME，在 GRILL ME 完成後、要進下一階段前，多加這一關」——
提示詞是：「從剛剛 grill me 的過程中以及提供給你的規格書，文件等，
分析一下有沒有你想到、但我的提示詞裡沒提到的品味與設計決策。
把它們輸出給我，並附上你針對每一項考慮過的其他選項」。

**為什麼值得做成一個關卡**（而不是加在 GRILL 的提示詞裡）：
那些決策是**只有 PLANNER 在訪談過程中才看得到**、而需求草稿不會記的東西。
不加這一關，它們就隨著訪談結束消失在對話裡——沒有人看過，
後面的施工也不知道有人曾經想過別的做法。

**這個檔守五件事**：
1. 提示詞要帶著使用者那一段（原文 + 執行規定）。
2. 需求確認後 → **先派這一關**，**不派拆單**。
3. 這一關完成 → 才派拆單（順序是規則的一部分）。
4. 清單要**留在正本**（journal）——對話會被壓縮、會被關掉。
5. **已經在跑的專案不受影響**，**而且不會卡死**：
   「回報過沒有」的判斷綁在**需求**上，不是整個專案一次。
6. **覆蓋不能有破口**：decompose 進行中才確認的需求，會被記下來事後補報。
"""
from __future__ import annotations

import json
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from fbf_engine import engine, prompts, store, workflow  # noqa: E402
from tests.test_fbf_engine import Harness  # noqa: E402


class DesignNotesHarness(Harness):
    """共用輔助：查這一關的 task、journal。"""

    def notes_task(self, status="open"):
        return self.conn.execute(
            "SELECT * FROM tasks WHERE stage = ? AND status = ?",
            (workflow.STAGE_DESIGN_NOTES, status)).fetchone()

    def decompose_task(self):
        return self.conn.execute(
            "SELECT * FROM tasks WHERE stage = ? AND status = 'open'",
            (workflow.STAGE_DECOMPOSE,)).fetchone()


class TestDesignNotesPrompt(DesignNotesHarness):
    """第 1 件事：提示詞要帶著使用者那一段。"""

    def test_提示詞帶著使用者那一段(self):
        """**使用者逐字給的指示**要真的出現在派工提示詞裡。"""
        prompt = prompts.render_design_notes_prompt("T-000001", "")
        self.assertIn("品味與設計決策", prompt)
        self.assertIn("其他選項", prompt)
        self.assertIn("grill me", prompt)

    def test_提示詞要說清楚輸出給誰跟交件方式(self):
        """沒有交件方式 → 這一棒會做完就結束，引擎永遠收不掉它。"""
        prompt = prompts.render_design_notes_prompt("T-000001", "")
        self.assertIn("fbflow_design_notes_complete", prompt)
        self.assertIn("使用者", prompt)

    def test_不要動grill_me(self):
        """使用者明確說**不要動 GRILL ME**——那一段的提示詞不能被塞這件事。"""
        grill = prompts.render_grill_prompt("T-000001", "")
        self.assertNotIn("品味與設計決策", grill)

    def test_提示詞要說清楚這一棒處理哪幾條需求(self):
        """角色要知道自己在處理哪幾條——不然不知道該分析什麼。"""
        prompt = prompts.render_design_notes_prompt("T-000001", "", ["R-001", "R-002"])
        self.assertIn("R-001", prompt)
        self.assertIn("R-002", prompt)

    def test_補報那棒要說明是補報(self):
        """**事後補報**那一棒：提示詞要講清楚那條需求已經拆成工單了。"""
        prompt = prompts.render_design_notes_prompt(
            "T-000001", "", ["R-001", "R-002"], ["R-002"])
        self.assertIn("補報", prompt)
        self.assertIn("R-002", prompt)

    def test_多條一起補報時單複數要對(self):
        """**decompose 進行中可以同時來好幾條需求** → 一律寫「那條需求…它的」
        會讀成文法怪异的句子（2026-12-29）。"""
        prompt = prompts.render_design_notes_prompt(
            "T-000001", "", ["R-002", "R-003"], ["R-002", "R-003"])
        self.assertIn("R-002、R-003", prompt)
        self.assertIn("那些需求", prompt)
        self.assertNotIn("那條需求", prompt)


class TestDesignNotesOrder(DesignNotesHarness):
    """第 2、3 件事：順序——這一關在拆單之前。"""

    def test_需求確認後先派這一關不派拆單(self):
        """setUp 已種一條已確認需求 → tick → 派這一關，**不派拆單**。"""
        self.coordinator.tick()
        task = self.notes_task()
        self.assertIsNotNone(task, "需求已確認 → 應派「設計決策回報」")
        self.assertEqual(task["assigned_role"], "PLANNER")
        self.assertIsNone(self.decompose_task(),
                          "這一關完成前不得派拆單（順序是規則的一部分）")

    def test_這一關完成才派拆單(self):
        """交出清單 → 下一趟 tick → 才派拆單。"""
        self.coordinator.tick()
        task = self.notes_task()
        self.coordinator.complete_design_notes(task["id"], task["assigned_session"],
                                               "決策一：…；其他選項：…")
        self.coordinator.tick()
        self.assertIsNotNone(self.decompose_task(), "這一關完成 → 應派拆單")

    def test_交件要帶清單(self):
        """**沒有也要明講「沒有」**——空白不收（免得這一關被靜靜跳過）。"""
        self.coordinator.tick()
        task = self.notes_task()
        with self.assertRaises(ValueError):
            self.coordinator.complete_design_notes(task["id"], task["assigned_session"], "  ")
        with self.assertRaises(ValueError):
            self.coordinator.complete_design_notes(task["id"], task["assigned_session"], "")

    def test_清單會留在正本(self):
        """**對話會被壓縮、會被關掉**——清單要寫進 journal。"""
        self.coordinator.tick()
        task = self.notes_task()
        self.coordinator.complete_design_notes(task["id"], task["assigned_session"],
                                               "決策一：選 A；其他選項：B（太慢）、C（不適用）")
        row = self.conn.execute(
            "SELECT detail FROM journal WHERE op = 'design_notes.close'"
            " ORDER BY seq DESC LIMIT 1"          # journal 的主鍵是 seq（不是 id）
        ).fetchone()
        self.assertIsNotNone(row, "journal 要留下這一關的產出")
        self.assertIn("其他選項", row["detail"])
        # task 收掉 → 這一棒結束
        status = self.conn.execute(
            "SELECT status FROM tasks WHERE id = ?", (task["id"],)).fetchone()["status"]
        self.assertEqual(status, "done")

    def test_不會重複派(self):
        """完成之後不再派（**這批需求**只做一次）。"""
        self.coordinator.tick()
        task = self.notes_task()
        self.coordinator.complete_design_notes(task["id"], task["assigned_session"], "清單")
        self.coordinator.tick()
        self.coordinator.tick()
        n = self.conn.execute(
            "SELECT COUNT(*) AS n FROM tasks WHERE stage = ?",
            (workflow.STAGE_DESIGN_NOTES,)).fetchone()["n"]
        self.assertEqual(n, 1, "這批需求 → 這一關只做一次")


class TestDesignNotesDoesNotDisturbExistingProjects(DesignNotesHarness):
    """第 5 件事：**已經在跑的專案不受影響**。"""

    def test_沒有待拆單的需求就不派這一關(self):
        """需求都已經有工單了 → 沒有東西要回報 → 不插這一關。"""
        self.make_work()
        self.coordinator.tick()
        self.assertIsNone(self.notes_task(),
                          "沒有待拆單的需求 → 不派「設計決策回報」")

    def test_拆單已經在進行中就不派這一關(self):
        """已經有 open 的 decompose task → 同樣不插一關。"""
        self.coordinator.tick()
        self.complete_design_notes()
        self.coordinator.tick()
        self.assertIsNotNone(self.decompose_task())
        n = self.conn.execute(
            "SELECT COUNT(*) AS n FROM tasks WHERE stage = ?",
            (workflow.STAGE_DESIGN_NOTES,)).fetchone()["n"]
        self.assertEqual(n, 1, "已經派過一次 → 不再派")


class TestExistingProjectsAreNotDeadlocked(DesignNotesHarness):
    """**既有專案之後新增需求，不會卡死**（2026-12-29 修正）。

    初版用「整個專案做過一次」的計數器判斷 → 兩道閘各看起來合理，合起來讓
    **改版前就存在的專案**（有工單、counter 從沒設過）之後新增需求時：
    這一關因為「已經有工單」永遠不會被派、拆單又被 counter 閘住
    → 需求永遠拆不了單，而且沒有任何解鎖路徑。
    """

    def setUp(self):
        super().setUp()
        # 既有專案的樣子：R-001 已經有工單（改版前就拆完了）
        self.make_work()

    def test_新增需求後這一關會被派(self):
        """新增一條已確認需求 → 這一關要能再被派出來。"""
        self._seed_requirement("R-002", confirmed=True)
        self.coordinator.tick()
        task = self.notes_task()
        self.assertIsNotNone(task,
                             "既有專案新增需求 → 這一關必須能被派（否則拆單卡死）")

    def test_新增需求後流程走得完(self):
        """完整走一遍：新增需求 → 這一關 → 完成 → 拆單被派。"""
        self._seed_requirement("R-002", confirmed=True)
        self.coordinator.tick()
        task = self.notes_task()
        self.assertIsNotNone(task)
        self.coordinator.complete_design_notes(task["id"], task["assigned_session"],
                                               "針對 R-002 的設計決策清單")
        self.coordinator.tick()
        self.assertIsNotNone(self.decompose_task(),
                             "這一關完成 → 拆單才會被派（既有專案也一樣）")

    def test_沒有解鎖路徑的卡死不存在(self):
        """**回歸**：初版會卡成「design_notes 沒派、decompose 也沒派」。"""
        self._seed_requirement("R-002", confirmed=True)
        self.coordinator.tick()
        self.assertIsNotNone(self.notes_task(), "不該卡在兩道閘中間")
        self.assertIsNone(self.decompose_task(),
                          "這一關沒完成前本來就不該派拆單（但不能是『永遠不派』）")


class TestDesignNotesRunsAgainForNewBatches(DesignNotesHarness):
    """新的一批需求 → 這一關要**再跑一次**（不是整個專案只做一次）。

    「回報過沒有」的判斷綁在**當前這批未拆單的需求**上：
    上一批的需求已經拆成工單、流程歸零 → 新增需求 → 值得再回報一次。
    """

    def test_第二批需求會再跑一次這一關(self):
        """前提：上一批已拆成工單（流程歸零，沒有待拆的需求了）。"""
        # 第一批：R-001 走完這一關
        self.coordinator.tick()
        task = self.notes_task()
        self.coordinator.complete_design_notes(task["id"], task["assigned_session"], "清單")
        # R-001 拆成工單 → 沒有待拆的需求 → 流程歸零
        self.make_work()
        self.coordinator.tick()
        self.assertIsNone(self.decompose_task(), "沒有待拆的需求 → 不派拆單")
        # 第二批：新增一條需求 → 這一關要再跑一次
        self._seed_requirement("R-002", confirmed=True)
        self.coordinator.tick()
        n = self.conn.execute(
            "SELECT COUNT(*) AS n FROM tasks WHERE stage = ?",
            (workflow.STAGE_DESIGN_NOTES,)).fetchone()["n"]
        self.assertEqual(n, 2, "新的一批需求 → 這一關要再跑一次")


class TestDesignNotesCoversLateRequirements(DesignNotesHarness):
    """**decompose 進行中才確認的需求** → 事後要補報（覆蓋不能有破口）。

    那一棒不可能為它跑這一關（守衛明講「進行中不插關」），但它照樣被拆成工單
    → 沒有人回報過它的設計決策 → 事後補報（`design_notes.skip` → 補一棒）。
    """

    def test_進行中來的需求會補報(self):
        # 第一批：R-001 走完這一關 → 拆單棒派出來
        self.coordinator.tick()
        task = self.notes_task()
        self.coordinator.complete_design_notes(task["id"], task["assigned_session"], "清單")
        self.coordinator.tick()
        dt = self.decompose_task()
        self.assertIsNotNone(dt)
        # decompose 進行中：來了 R-002（已確認），PLANNER 照流程把它拆了
        self._seed_requirement("R-002", confirmed=True)
        # **R-001 也要被拆**：拆單那一棒的意義就是把這批需求拆成工單，
        # 而 `complete_decompose` 的嚴格守衛要求「每條已確認需求都有工單」
        # （這道守衛不動——放寬它會造成真死鎖）。
        self.coordinator.create_work("第一張單", "R-001", "把東西做出來",
                                     [{"name": "out.txt"}])
        self.coordinator.create_work("第二張單", "R-002", "把東西做出來",
                                     [{"name": "out2.txt"}], "")
        self.coordinator.complete_decompose(dt["id"], dt["assigned_session"])
        # 事後要補報 R-002
        self.coordinator.tick()
        nt = self.notes_task()
        self.assertIsNotNone(nt, "進行中來的需求 → 事後要補報這一關")
        row = self.conn.execute(
            "SELECT detail FROM journal WHERE op = 'design_notes.dispatch'"
            " ORDER BY seq DESC LIMIT 1").fetchone()
        self.assertIn("R-002", row["detail"], "補的那一棒要針對 R-002")

    def test_補報完就不會再派(self):
        """補報 → 記錄涵蓋 R-002 → 不再重複派。"""
        self.coordinator.tick()
        task = self.notes_task()
        self.coordinator.complete_design_notes(task["id"], task["assigned_session"], "清單")
        self.coordinator.tick()
        dt = self.decompose_task()
        self._seed_requirement("R-002", confirmed=True)
        # R-001 也要被拆（`complete_decompose` 的嚴格守衛：每條已確認需求都有工單）
        self.coordinator.create_work("第一張單", "R-001", "把東西做出來",
                                     [{"name": "out.txt"}])
        self.coordinator.create_work("第二張單", "R-002", "把東西做出來",
                                     [{"name": "out2.txt"}], "")
        self.coordinator.complete_decompose(dt["id"], dt["assigned_session"])
        self.coordinator.tick()
        nt = self.notes_task()
        self.coordinator.complete_design_notes(nt["id"], nt["assigned_session"], "補報")
        self.coordinator.tick()
        self.coordinator.tick()
        n = self.conn.execute(
            "SELECT COUNT(*) AS n FROM tasks WHERE stage = ? AND status = 'open'",
            (workflow.STAGE_DESIGN_NOTES,)).fetchone()["n"]
        self.assertEqual(n, 0, "補報完 → 沒有開著的補報棒")

    def test_補報棒的提示詞要帶到需求(self):
        """整合層：**實際派出去的**提示詞要指名那一條、並說明是補報。"""
        self.coordinator.tick()
        task = self.notes_task()
        self.coordinator.complete_design_notes(task["id"], task["assigned_session"], "清單")
        self.coordinator.tick()
        dt = self.decompose_task()
        self._seed_requirement("R-002", confirmed=True)
        self.coordinator.create_work("第一張單", "R-001", "把東西做出來",
                                     [{"name": "out.txt"}])
        self.coordinator.create_work("第二張單", "R-002", "把東西做出來",
                                     [{"name": "out2.txt"}], "")
        self.coordinator.complete_decompose(dt["id"], dt["assigned_session"])
        self.coordinator.tick()
        nt = self.notes_task()
        row = self.conn.execute(
            "SELECT payload FROM outbox WHERE task_id = ? AND kind = 'dispatch'"
            " ORDER BY id DESC LIMIT 1", (nt["id"],)).fetchone()
        self.assertIsNotNone(row, "補報棒要有派工提示詞")
        try:
            text = json.loads(row["payload"]).get("text", "")
        except (TypeError, ValueError):
            text = row["payload"]
        self.assertIn("R-002", text, "提示詞要指名要補報哪條需求")
        self.assertIn("補報", text, "提示詞要說明這是事後補報")


if __name__ == "__main__":
    unittest.main()
