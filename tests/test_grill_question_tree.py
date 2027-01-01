"""**訪談交件契約擴充：問題樹與前線**（2026-12-31 完整規劃 §2.1）。

**這個檔守的是「問題樹的形狀」，不是「問得好不好」**：
引擎沒有智能 → 它判斷不了「這題該不該問」「問得夠不夠深」。
它只能確認四件**機械可判定**的事：

1. **每題是決策題還是事實題**（`kind`）——這決定了交件該附什麼。
2. **哪題擋哪題**（`blocked_by`）——依賴指向不存在的題號 → 退件；
   互相擋成環 → 退件（拓撲排序排不完就是有環）。
3. **決策題有沒有附建議答案**——決策題沒有建議答案 → 人要拍板時無從下手。
4. **事實題有沒有交出查證來源**——事實自己查是紀律；
   引擎能驗的下限是「你聲稱查過，就要交出查了什麼」。

**規格來源**：§2.1a（欄位擴充）、§2.1b（前線守衛）、§2.1c（事實題不得問人）；
案例清單見第 14 章 §14.1 的 2.1 一條。
"""
from __future__ import annotations

import json
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from fbf_engine import workflow  # noqa: E402


def _decision(qid, recommendation="邏輯層就好", blocked_by=(), **extra):
    """一題**決策題**（要人拍板的題目）。"""
    question = {"id": qid, "kind": "decision", "question_kind": "preference", "question": "這個需求要驗到哪一層？",
                "blocked_by": list(blocked_by) if isinstance(blocked_by, (list, tuple))
                else blocked_by,
                "recommendation": recommendation, "answer": "使用者怎麼答"}
    question.update(extra)
    return question


def _fact(qid, source="fbf_engine/workflow.py（grep -n check_interview）",
          blocked_by=(), **extra):
    """一題**事實題**（自己查得到的事實）。"""
    question = {"id": qid, "kind": "fact", "question_kind": "experiment", "question": "現在程式裡怎麼實作的？",
                "blocked_by": list(blocked_by) if isinstance(blocked_by, (list, tuple))
                else blocked_by,
                "recommendation": "", "source": source, "answer": "查到的事實"}
    question.update(extra)
    return question


def _interview(questions, needs_map=False, covers=("R-001",)):
    """一份**訪談交件**（新契約形狀）。"""
    return {"needs_map": needs_map, "covers": list(covers),
            "rounds": [{"questions": list(questions), "open": [],
                        "assumptions": []}]}


class TestQuestionTreeContract(unittest.TestCase):
    """**2.1a：每題的欄位擴充**（`kind`／`blocked_by`／`recommendation`／`id`）。"""

    def test_a_complete_question_tree_is_accepted(self):
        gaps, _ = workflow.check_interview(
            _interview([_decision("Q1"), _fact("Q2", blocked_by=["Q1"])]))
        self.assertEqual(gaps, [])

    def test_kind_is_required(self):
        question = _decision("Q1")
        del question["kind"]
        gaps, _ = workflow.check_interview(_interview([question]))
        self.assertIn(workflow.GAP_GRILL_SHAPE_INVALID, gaps)

    def test_kind_must_be_decision_or_fact(self):
        gaps, _ = workflow.check_interview(
            _interview([_decision("Q1", kind="question")]))
        self.assertIn(workflow.GAP_GRILL_SHAPE_INVALID, gaps)

    def test_blocked_by_is_required(self):
        question = _decision("Q1")
        del question["blocked_by"]
        gaps, _ = workflow.check_interview(_interview([question]))
        self.assertIn(workflow.GAP_GRILL_SHAPE_INVALID, gaps)

    def test_blocked_by_must_be_a_list(self):
        gaps, _ = workflow.check_interview(
            _interview([_decision("Q1", blocked_by="Q0")]))
        self.assertIn(workflow.GAP_GRILL_SHAPE_INVALID, gaps)

    def test_recommendation_is_required(self):
        question = _fact("Q1")
        del question["recommendation"]
        gaps, _ = workflow.check_interview(_interview([question]))
        self.assertIn(workflow.GAP_GRILL_SHAPE_INVALID, gaps)

    def test_a_fact_question_may_have_an_empty_recommendation(self):
        """事實題的建議答案**可以空**——事實沒有「建議」這回事。"""
        gaps, _ = workflow.check_interview(_interview([_fact("Q1")]))
        self.assertEqual(gaps, [])

    def test_a_question_without_an_id_is_rejected(self):
        question = _decision("Q1")
        del question["id"]
        gaps, _ = workflow.check_interview(_interview([question]))
        self.assertIn(workflow.GAP_GRILL_SHAPE_INVALID, gaps)

    def test_duplicate_ids_are_rejected(self):
        """**同場不得重複**——編號重複，依賴關係就指不準。"""
        gaps, _ = workflow.check_interview(
            _interview([_decision("Q1"), _decision("Q1")]))
        self.assertIn(workflow.GAP_GRILL_SHAPE_INVALID, gaps)

    def test_needs_map_is_required(self):
        """**3.5a 依賴**：`needs_map` 是訪談交件的必填布林欄位。"""
        interview = _interview([_decision("Q1")])
        del interview["needs_map"]
        gaps, _ = workflow.check_interview(interview)
        self.assertIn(workflow.GAP_GRILL_SHAPE_INVALID, gaps)

    def test_needs_map_must_be_a_boolean(self):
        gaps, _ = workflow.check_interview(
            _interview([_decision("Q1")], needs_map="是"))
        self.assertIn(workflow.GAP_GRILL_SHAPE_INVALID, gaps)

    def test_needs_map_true_is_accepted(self):
        gaps, _ = workflow.check_interview(
            _interview([_decision("Q1")], needs_map=True))
        self.assertEqual(gaps, [])


class TestFrontLineGuards(unittest.TestCase):
    """**2.1b：前線守衛**（依賴指向、依賴成環、決策題缺建議答案）。"""

    def test_a_decision_question_without_a_recommendation_is_rejected(self):
        gaps, _ = workflow.check_interview(
            _interview([_decision("Q1", recommendation="")]))
        self.assertIn(workflow.GAP_GRILL_RECOMMENDATION_MISSING, gaps)

    def test_a_dependency_on_an_unknown_question_is_rejected(self):
        gaps, _ = workflow.check_interview(
            _interview([_decision("Q1", blocked_by=["Q9"])]))
        self.assertIn(workflow.GAP_GRILL_BLOCK_UNKNOWN, gaps)

    def test_two_questions_blocking_each_other_are_rejected(self):
        """甲擋乙、乙擋甲 → 成環。"""
        gaps, _ = workflow.check_interview(
            _interview([_decision("Q1", blocked_by=["Q2"]),
                        _decision("Q2", blocked_by=["Q1"])]))
        self.assertIn(workflow.GAP_GRILL_BLOCK_CYCLE, gaps)

    def test_a_three_question_cycle_is_rejected(self):
        """多題環一樣要擋。"""
        gaps, _ = workflow.check_interview(
            _interview([_decision("Q1", blocked_by=["Q3"]),
                        _decision("Q2", blocked_by=["Q1"]),
                        _decision("Q3", blocked_by=["Q2"])]))
        self.assertIn(workflow.GAP_GRILL_BLOCK_CYCLE, gaps)

    def test_a_question_blocking_itself_is_rejected(self):
        gaps, _ = workflow.check_interview(
            _interview([_decision("Q1", blocked_by=["Q1"])]))
        self.assertIn(workflow.GAP_GRILL_BLOCK_CYCLE, gaps)

    def test_a_three_question_chain_is_accepted(self):
        """三題鏈依賴（Q1 → Q2 → Q3）**合法通過**。"""
        gaps, _ = workflow.check_interview(
            _interview([_decision("Q1", blocked_by=["Q2"]),
                        _decision("Q2", blocked_by=["Q3"]),
                        _decision("Q3")]))
        self.assertEqual(gaps, [])

    def test_the_new_gaps_block_the_end(self):
        """這四條是**資料錯誤**→ 會擋收尾（不是「未決項」那一類）。"""
        for code in (workflow.GAP_GRILL_BLOCK_UNKNOWN,
                     workflow.GAP_GRILL_BLOCK_CYCLE,
                     workflow.GAP_GRILL_RECOMMENDATION_MISSING,
                     workflow.GAP_GRILL_FACT_WITHOUT_SOURCE):
            self.assertIn(code, workflow.blocking_interview_gaps([code]))


class TestFactQuestionsNeedASource(unittest.TestCase):
    """**2.1c：事實題不得問人**（事實題要交出查了什麼）。"""

    def test_a_fact_question_without_a_source_is_rejected(self):
        gaps, _ = workflow.check_interview(_interview([_fact("Q1", source="")]))
        self.assertIn(workflow.GAP_GRILL_FACT_WITHOUT_SOURCE, gaps)

    def test_a_fact_question_without_a_source_field_is_rejected(self):
        question = _fact("Q1")
        del question["source"]
        gaps, _ = workflow.check_interview(_interview([question]))
        self.assertIn(workflow.GAP_GRILL_FACT_WITHOUT_SOURCE, gaps)

    def test_a_fact_question_with_a_source_is_accepted(self):
        gaps, _ = workflow.check_interview(_interview([_fact("Q1")]))
        self.assertEqual(gaps, [])

    def test_a_decision_question_does_not_need_a_source(self):
        """決策題要的是**人的判斷**，不是查證來源。"""
        gaps, _ = workflow.check_interview(_interview([_decision("Q1")]))
        self.assertEqual(gaps, [])


class TestTheGapCodeTriplet(unittest.TestCase):
    """**缺口代碼三件套**（常數 ＋ 說明文字 ＋ 觸發處）。"""

    def test_every_new_gap_has_a_hint(self):
        for code in (workflow.GAP_GRILL_BLOCK_UNKNOWN,
                     workflow.GAP_GRILL_BLOCK_CYCLE,
                     workflow.GAP_GRILL_RECOMMENDATION_MISSING,
                     workflow.GAP_GRILL_FACT_WITHOUT_SOURCE):
            self.assertIn(code, workflow.GAP_HINTS, code)
            self.assertTrue(workflow.GAP_HINTS[code].strip(), code)

    def test_the_hints_say_what_to_do(self):
        """說明文字要寫明**缺什麼、怎麼補**——只寫「格式錯誤」不算。"""
        self.assertIn("blocked_by", workflow.GAP_HINTS[workflow.GAP_GRILL_BLOCK_UNKNOWN])
        self.assertIn("recommendation", workflow.GAP_HINTS[
            workflow.GAP_GRILL_RECOMMENDATION_MISSING])
        self.assertIn("source", workflow.GAP_HINTS[
            workflow.GAP_GRILL_FACT_WITHOUT_SOURCE])
        self.assertIn("blocked_by", workflow.GAP_HINTS[workflow.GAP_GRILL_BLOCK_CYCLE])

    def test_the_gap_codes_are_the_ones_the_spec_names(self):
        self.assertEqual(workflow.GAP_GRILL_BLOCK_UNKNOWN, "grill.block_unknown")
        self.assertEqual(workflow.GAP_GRILL_BLOCK_CYCLE, "grill.block_cycle")
        self.assertEqual(workflow.GAP_GRILL_RECOMMENDATION_MISSING,
                         "grill.recommendation_missing")
        self.assertEqual(workflow.GAP_GRILL_FACT_WITHOUT_SOURCE,
                         "grill.fact_without_source")


class TestTheContractShowsTheNewShape(unittest.TestCase):
    """**契約正本**（提示詞、文件、SKILL 共用那一份）要跟守衛一致。"""

    def test_the_standard_shape_carries_the_new_fields(self):
        for field in ("needs_map", "kind", "blocked_by", "recommendation"):
            self.assertIn(field, workflow.INTERVIEW_STANDARD, field)

    def test_the_example_carries_the_new_fields(self):
        for field in ("needs_map", "kind", "blocked_by", "recommendation", "source"):
            self.assertIn(field, workflow.INTERVIEW_EXAMPLE, field)

    def test_the_example_itself_passes_the_guard(self):
        """契約範例自己就要是**合法交件**——不然照抄範例還會被退。"""
        gaps, _ = workflow.check_interview(json.loads(workflow.INTERVIEW_EXAMPLE))
        self.assertEqual(gaps, [])


if __name__ == "__main__":
    unittest.main()
