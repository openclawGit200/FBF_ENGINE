"""**派工提示詞的字數預算**——上限是預算，不是願望。

**為什麼要這個檔**（2026-11-26）：
「提示詞要薄」講了兩天，但**從來沒有一個數字守著每一棒**。
`test_prompt_thin.py` 只檢查**第一張派工**（design 棒）→ 其餘七棒
（含最肥的 adjudicate 棒）根本沒人管。

實測（動手前）：**adjudicate 棒 1,650 字**——早就超過當時的 1,500 上限，
而且**沒有任何測試發現**。直到要加「引擎版本落後」提醒才爆雷。

**上限放寬到 2,200**（2026-11-26 使用者裁決：
「1500 指的是字元數，那相當少，稍微放大一點也無所謂」）：
1,500 個中文字大約只有 2–3 個手機螢幕，要塞下
「要交什麼＋怎麼交＋先前踩過的坑＋收尾規則」其實很緊，
結果是每加一個規則就得砍掉別人的內容。

**這個檔守四件事**：
- **每一棒**（不只 design 棒）在最壞情境下都不超過 `PROMPT_LIMIT`。
- 最壞情境＝**3 條超長 WI ＋ 引擎版本提醒**同時出現。
- WI 進提示詞前**先蒸餾成摘要**（不是硬截斷）。
- 上限是**單一真相來源**（`workflow.PROMPT_LIMIT`），不是散落的 1500。
"""
from __future__ import annotations

import os
import sqlite3
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from fbf_engine import platform, prompts, store, workflow  # noqa: E402


#: 派工會用到的每一棒（含重工那幾關）。
ALL_WORK_STAGES = (
    workflow.DESIGN,
    workflow.ACCEPTANCE_DESIGN,
    workflow.BUILD,
    workflow.VERIFY,
    workflow.ADJUDICATE,
    workflow.REWORK_DESIGN,
    workflow.REWORK_ACCEPTANCE_DESIGN,
    workflow.REWORK_BUILD,
)

#: 最長的引擎版本提醒（版本號最長時）。
LONG_HINT = ("⚠ 引擎已升版（席位 20261101a → 現在 20261126c）："
             "MCP 工具清單可能是舊的，請人執行 "
             "`/mcp reconnect fbf-engine`（你無法自己重連）。")


def _long_wis(count=3):
    """超長的 WI——**PLANNER 自由文字，長度不可控**。"""
    return [{"problem": "我" * 400, "solution": "解" * 400}
            for _ in range(count)]


def _dispatch(stage, **kwargs):
    contract = workflow.stage_contract(stage)
    text = platform.build_dispatch_text(
        {"id": "T-000001", "stage": stage},
        {"id": "W-001", "version": 2}, contract,
        contract.get("role", ""), "",
        method_notes=prompts.method_note(stage),
        **kwargs)
    # 收尾規則是引擎在送出前追加的（`engine._enqueue_outbox`）→ 一併算。
    return text + "\n\n" + workflow.SESSION_IDLE_RULE


class TestEveryStageFitsTheBudget(unittest.TestCase):
    """**每一棒**都要在上限內——不只 design 棒。"""

    def test_the_limit_has_one_source_of_truth(self):
        """**上限只有一個地方寫**——散落的 1500 會各自漂移。"""
        self.assertEqual(workflow.PROMPT_LIMIT, 2200,
                         "上限被改了 → 同步更新這個測試與文件")
        self.assertTrue(workflow.PROMPT_LIMIT > 1500,
                        "上限不該比 1,500 更小（使用者裁決是放寬）")

    def test_every_stage_fits_without_extras(self):
        """**沒有 WI、沒有提醒**時——每一棒都要放得下。"""
        for stage in ALL_WORK_STAGES:
            with self.subTest(stage=stage):
                text = _dispatch(stage)
                self.assertLess(
                    len(text), workflow.PROMPT_LIMIT,
                    "%s 棒 %d 字 → 超過上限 %d"
                    % (stage, len(text), workflow.PROMPT_LIMIT))

    def test_every_stage_fits_in_the_worst_case(self):
        """**最壞情境**：3 條超長 WI ＋ 引擎版本提醒同時出現。

        這是「上限形同虛設」最容易發生的地方——
        WI 是 PLANNER 的自由文字，長度完全不可控。
        """
        for stage in ALL_WORK_STAGES:
            with self.subTest(stage=stage):
                text = _dispatch(stage, instructions=_long_wis(),
                                 engine_hint=LONG_HINT)
                self.assertLess(
                    len(text), workflow.PROMPT_LIMIT,
                    "%s 棒最壞情境 %d 字 → 超過上限 %d"
                    % (stage, len(text), workflow.PROMPT_LIMIT))

    def test_the_adjudicate_stage_used_to_be_over(self):
        """**adjudicate 棒是個活教材**——它動手前就已經超標。

        記住這個數字：它是「只檢查第一張派工」的守門測試漏掉的那一棒。
        """
        text = _dispatch(workflow.ADJUDICATE)
        self.assertLess(len(text), workflow.PROMPT_LIMIT)
        # 這個數字是**實測**，不是估的——改壞了要看得出來。
        self.assertLess(len(text), 1600,
                        "adjudicate 棒 %d 字 → 比瘦身前還肥" % len(text))


class TestInstructionsAreDistilled(unittest.TestCase):
    """**WI 進提示詞前要先蒸餾成摘要**（2026-11-26 使用者裁決）。

    「WI 應該先蒸餾成摘要」——**不是硬截斷**。
    硬截斷會把句子砍在半截（「988 頁的 PDF 裁切時發現記憶體爆掉，改成…」
    → 讀的人看不到解法）；蒸餾保留的是「第一個完整的意思」。
    """

    def test_a_long_lesson_becomes_one_line(self):
        """**長敘述變成一句話**——而且帶著省略號表示還有。"""
        text = workflow.distill_instruction_text(
            "我在做 988 頁的 PDF 裁切時發現，跑完整份會記憶體爆掉，"
            "所以後來改成每批 100 頁處理，這樣記憶體就降下來了，"
            "順帶一提整個流程還要重跑一次測試，"
            "而且每一批都要重新讀一遍原始 PDF 的文字層，"
            "所以整體時間反而變長了，但至少不會直接爆掉，"
            "這是這批工作最重要的一個取捨")
        self.assertLessEqual(len(text), workflow.WI_MAX_ITEM_CHARS)
        self.assertIn("記憶體爆掉", text,
                      "蒸餾後把「問題」本身也丟了 → 失去意義")
        self.assertTrue(text.endswith("…"),
                        "截掉了卻沒標省略號 → 讀的人以為那就是完整內容")

    def test_the_lead_in_noise_is_removed(self):
        """**開頭贅語不帶資訊**——去掉。"""
        value = workflow.distill_instruction_text(
            "我在這個專案裡基本上發現，頁數一多就會記憶體爆掉")
        self.assertNotIn("我在這個專案裡", value)
        self.assertNotIn("基本上", value)
        self.assertIn("記憶體爆掉", value)

    def test_a_short_lesson_is_left_alone(self):
        """**短的就別動**——蒸餾不該改寫已經好的句子。"""
        original = "頁數一多就會記憶體爆掉"
        self.assertEqual(workflow.distill_instruction_text(original), original)

    def test_the_solution_survives_distillation(self):
        """**解法要留得住**——那是 WI 存在的理由。"""
        text = workflow.distill_instruction_text(
            "改成分批處理，每批 100 頁")
        self.assertIn("分批", text)

    def test_the_prompt_carries_the_distilled_lesson(self):
        """**提示詞裡看到的是蒸餾後的版本**。"""
        text = platform.build_dispatch_text(
            {"id": "T", "stage": workflow.BUILD},
            {"id": "W-001", "version": 2},
            workflow.stage_contract(workflow.BUILD), "WORKER", "",
            instructions=[{"problem": "我" * 400, "solution": "解" * 400}])
        self.assertNotIn("我" * 400, text,
                         "WI 原樣進了提示詞 → 提示詞會爆")
        self.assertIn("…", text, "蒸餾後沒有省略號 → 讀的人以為是完整內容")


class TestDistillationHappensAtWriteTime(unittest.TestCase):
    """**蒸餾發生在寫入時**——表裡存的、派工時帶的，是同一份摘要。

    2026-11-26 使用者裁決：「WI 應該要在每次寫入後，
    先把已經寫入 SQLite 的，蒸餾成摘要」。
    → **蒸餾在 `store_instructions` 就做掉**，
    不是等到派工時才臨時處理。

    **為什麼要在寫入時**：
    - **只有一個真相**——表裡是長文、提示詞裡是短文，兩套說法會對不上。
    - **寫入時才知道值不值得留**——蒸餾後變空的（只有贅語）直接不寫。
    - **派工時就不用再算**——省下每次配對的處理。
    """

    def setUp(self):
        self.conn = sqlite3.connect(":memory:")
        self.conn.row_factory = sqlite3.Row
        store.init_db(self.conn)

    def tearDown(self):
        self.conn.close()

    def test_the_table_holds_the_summary_not_the_narrative(self):
        """**表裡存的是摘要**——不是原始敘述。"""
        workflow.store_instructions(self.conn, "W-001", [{
            "problem": "我在這個專案裡基本上發現，頁數一多就會記憶體爆掉，"
                       "所以後來改成每批 100 頁處理，這樣記憶體就降下來了",
            "solution": "改成分批處理，每批 100 頁",
            "tags": ["R-001"],
        }])
        row = self.conn.execute(
            "SELECT problem, solution FROM work_instructions").fetchone()
        self.assertLessEqual(len(row["problem"]), workflow.WI_MAX_ITEM_CHARS)
        self.assertLessEqual(len(row["solution"]), workflow.WI_MAX_ITEM_CHARS)
        self.assertNotIn("我在這個專案裡", row["problem"],
                         "開頭贅語沒被去掉 → 摘要沒蒸餾乾淨")
        self.assertIn("記憶體爆掉", row["problem"],
                      "蒸餾把問題本身也丟了 → 失去意義")

    def test_normalizing_also_distills(self):
        """**提交時就蒸餾**——`normalize_instructions` 是另一道防線。"""
        out = workflow.normalize_instructions([{
            "problem": "我在這個專案裡基本上發現，頁數一多就會記憶體爆掉",
            "solution": "改成分批處理，每批 100 頁",
            "tags": ["R-001"],
        }])
        self.assertEqual(len(out), 1)
        self.assertNotIn("我在這個專案裡", out[0]["problem"])
        self.assertLessEqual(len(out[0]["problem"]), workflow.WI_MAX_ITEM_CHARS)

    def test_a_distilled_lesson_stays_distilled(self):
        """**蒸餾是冪等的**——不會愈蒸愈短。"""
        once = workflow.distill_instruction_text(
            "我在這個專案裡基本上發現，頁數一多就會記憶體爆掉")
        twice = workflow.distill_instruction_text(once)
        self.assertEqual(once, twice,
                         "蒸餾不冪等 → 重複處理會把內容蒸餾掉")


class TestTheBudgetShedsLessonsNotRules(unittest.TestCase):
    """**空間不夠時，犧牲的是經驗，不是規則**。

    規則（要交什麼、怎麼交）少一條 → 角色交錯 → 退件 → 整輪白跑。
    經驗少一條 → 只是這次少知道一個坑。
    """

    def test_the_contract_survives_even_with_no_room(self):
        """**就算沒有空間，規則也不能少**。"""
        contract = workflow.stage_contract(workflow.ADJUDICATE)
        text = platform.build_dispatch_text(
            {"id": "T", "stage": workflow.ADJUDICATE},
            {"id": "W-001", "version": 2}, contract, "PLANNER", "",
            method_notes=prompts.method_note(workflow.ADJUDICATE),
            instructions=_long_wis(3), engine_hint=LONG_HINT)
        # adjudicate 的關鍵規則：一個都不能少。
        self.assertIn("close", text)
        self.assertIn("rework_reason", text)
        self.assertIn("diagnosis", text)
        self.assertIn("handoff", text)
        self.assertIn("message_id", text)

    def test_lessons_are_dropped_before_the_limit_is_broken(self):
        """**寧可少帶一條經驗**——超上限就是角色什麼都收不到。"""
        contract = workflow.stage_contract(workflow.ADJUDICATE)
        text = platform.build_dispatch_text(
            {"id": "T", "stage": workflow.ADJUDICATE},
            {"id": "W-001", "version": 2}, contract, "PLANNER", "",
            method_notes=prompts.method_note(workflow.ADJUDICATE),
            instructions=_long_wis(3), engine_hint=LONG_HINT)
        self.assertLess(len(text) + len(workflow.SESSION_IDLE_RULE),
                        workflow.PROMPT_LIMIT)
        # 被丟掉的是**經驗**，不是規則。
        self.assertNotIn("解" * 400, text)


if __name__ == "__main__":
    unittest.main()
