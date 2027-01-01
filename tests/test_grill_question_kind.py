"""**盤問分類：能實驗定的不要問人**（2026-12-31 完整規劃 §10.9.9）。

**為什麼要有這個檔**：
訪談題目**先分類再決定問誰**——能用實驗定的事不要問人，問人只問偏好與取捨。
設計決策回報的每項決策要附**三個判準欄位**（狀態歸誰管／是不是單向門／
呼叫者要知道什麼），讓後人看得出來。

**兩個軸，不要混**：
- `kind`＝**決策題／事實題**（誰來答）。
- `question_kind`＝**實驗題／偏好題**（怎麼定案）。

**這個檔守四件事**：

1. **實驗題當決策題交件被退**（`grill.experiment_asked_human`），要指名哪一題；
   改成事實題並附實驗來源就通過。
2. **偏好題照舊規則**（決策題要附建議答案）；**缺 `question_kind` → 既有形狀代碼**
   `grill.shape_invalid`（**不另發明代碼**）。
3. **設計決策缺任一判準欄位被退**（`design_note.criteria_missing`），
   要指名第幾筆缺哪個判準；三判準齊全就通過，而且**整份存進 journal**。
4. **真的沒有設計決策** → 交空陣列且 `notes` 明講沒有（通過）；
   沒明講 → **照既有規則處理，不放寬**。

**紅燈怎麼來的**：沒有分類守衛 → 能實驗定的事照樣拿去問人；
沒有判準守衛 → 設計決策回報只剩一句話，後人看不出狀態歸誰。
"""
from __future__ import annotations

import inspect
import json
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from fbf_engine import engine, store, workflow  # noqa: E402
from tests.test_fbf_engine import Harness  # noqa: E402


def _decision(qid, question_kind="preference", **extra):
    """一題**決策題**（要人拍板的題目）。"""
    question = {"id": qid, "kind": "decision", "question_kind": question_kind,
                "question": "這個需求要驗到哪一層？", "blocked_by": [],
                "recommendation": "邏輯層就好", "answer": "使用者怎麼答"}
    question.update(extra)
    return question


def _fact(qid, question_kind="experiment", **extra):
    """一題**事實題**（自己查得到的事實）。"""
    question = {"id": qid, "kind": "fact", "question_kind": question_kind,
                "question": "現在程式裡怎麼實作的？", "blocked_by": [],
                "recommendation": "",
                "source": "fbf_engine/workflow.py（grep -n check_interview）",
                "answer": "查到的事實"}
    question.update(extra)
    return question


def _interview(questions, covers=("R-001",)):
    """一份**訪談交件**（新契約形狀）。"""
    return {"needs_map": False, "covers": list(covers),
            "rounds": [{"questions": list(questions), "open": [],
                        "assumptions": []}]}


#: **一項完整的設計決策**（三個判準齊全）。
GOOD_DECISION = {
    "title": "狀態歸屬",
    "state_owner": "works 表（這一列是唯一真相）",
    "one_way": True,
    "caller_knowledge": "呼叫者要知道狀態存在哪一張表、哪一欄",
}


class GrillQuestionKindTest(unittest.TestCase):
    """**訪談交件的形狀**：分類欄位與分類守衛。"""

    def test_an_experiment_question_may_not_be_asked_as_a_decision(self):
        """實驗題當決策題 → 退件 `grill.experiment_asked_human`，要指名哪一題。"""
        gaps, details = workflow.check_interview(
            _interview([_decision("Q-EXPERIMENT", question_kind="experiment")]))
        self.assertIn("grill.experiment_asked_human", gaps)
        self.assertIn(
            "Q-EXPERIMENT", json.dumps(details, ensure_ascii=False),
            "退件要指名是哪一題",
        )

    def test_the_experiment_guard_blocks_the_end_of_the_interview(self):
        """這是**資料錯誤** → 要擋收尾（不是只留痕）。"""
        gaps, _ = workflow.check_interview(
            _interview([_decision("Q-EXPERIMENT", question_kind="experiment")]))
        self.assertIn("grill.experiment_asked_human",
                      workflow.blocking_interview_gaps(gaps),
                      "實驗題拿去問人要擋，不是只留痕")

    def test_an_experiment_question_as_a_fact_is_accepted(self):
        """改成事實題並附實驗來源 → 通過。"""
        gaps, _ = workflow.check_interview(_interview([_fact("Q-EXPERIMENT")]))
        self.assertEqual([], gaps)

    def test_a_preference_question_with_a_recommendation_is_accepted(self):
        """偏好題當決策題、附建議答案 → 照舊規則通過。"""
        gaps, _ = workflow.check_interview(
            _interview([_decision("Q-PREFERENCE", question_kind="preference")]))
        self.assertEqual([], gaps)

    def test_a_question_without_a_question_kind_is_a_shape_problem(self):
        """缺 `question_kind` → 既有形狀代碼（**不另發明代碼**）。"""
        question = _decision("Q-PREFERENCE")
        del question["question_kind"]
        gaps, _ = workflow.check_interview(_interview([question]))
        self.assertIn("grill.shape_invalid", gaps)
        self.assertNotIn("grill.experiment_asked_human", gaps,
                         "缺分類欄位是形狀問題，不該另發明代碼")

    def test_an_unknown_question_kind_is_a_shape_problem(self):
        """`question_kind` 不是兩種值之一 → 也是形狀問題。"""
        gaps, _ = workflow.check_interview(
            _interview([_decision("Q-PREFERENCE", question_kind="猜的")]))
        self.assertIn("grill.shape_invalid", gaps)


class GrillQuestionKindEngineTest(Harness):
    """**訪談交件**：守衛真的擋下來（不是只有純函式擋）。"""

    def setUp(self):
        super().setUp()
        # **未確認且未訪談**的需求 → 引擎才會派訪談棒。
        with store.tx(self.conn):
            self.conn.execute(
                "UPDATE requirements SET confirmed_at = NULL, interview = ''"
                " WHERE id = 'R-001'")

    def _grill_task(self):
        self.coordinator.tick()
        return self.conn.execute(
            "SELECT * FROM tasks WHERE stage = ? AND status = 'open'",
            (workflow.STAGE_GRILL,)).fetchone()

    def test_an_experiment_decision_question_is_refused(self):
        """實驗題當決策題交件 → 退件，訊息裡有代碼也有題目。"""
        task = self._grill_task()
        self.assertIsNotNone(task, "應該要派一張訪談棒")
        with self.assertRaises(ValueError) as ctx:
            self.coordinator.complete_grill_notes(
                task["id"], task["assigned_session"],
                _interview([_decision("Q-EXPERIMENT", question_kind="experiment")]))
        message = str(ctx.exception)
        self.assertIn("grill.experiment_asked_human", message)
        self.assertIn("Q-EXPERIMENT", message, "要指名是哪一題")

    def test_a_refused_interview_keeps_the_task_open(self):
        """不合格的交件不能把棒子收掉。"""
        task = self._grill_task()
        with self.assertRaises(ValueError):
            self.coordinator.complete_grill_notes(
                task["id"], task["assigned_session"],
                _interview([_decision("Q-EXPERIMENT", question_kind="experiment")]))
        row = self.conn.execute(
            "SELECT status FROM tasks WHERE id = ?", (task["id"],)).fetchone()
        self.assertEqual("open", row["status"])


class DesignDecisionCriteriaTest(Harness):
    """**設計決策回報**：每項決策要附三個判準欄位。"""

    def _notes_task(self):
        self.coordinator.tick()
        task = self.conn.execute(
            "SELECT * FROM tasks WHERE stage = ? AND status = 'open'",
            (workflow.STAGE_DESIGN_NOTES,)).fetchone()
        self.assertIsNotNone(task, "應該要派一張設計決策回報棒")
        return task

    def _submit(self, notes, design_decisions):
        task = self._notes_task()
        return self.coordinator.complete_design_notes(
            task["id"], task["assigned_session"], notes,
            design_decisions=design_decisions)

    def test_the_parameter_exists(self):
        """`complete_design_notes` 要多一個 `design_decisions` 參數。"""
        params = inspect.signature(engine.Coordinator.complete_design_notes).parameters
        self.assertIn("design_decisions", params,
                      "設計決策回報要收結構化的設計決策（規格 10.9.9）")

    def test_a_decision_without_a_criterion_is_refused(self):
        """缺任一判準欄位 → 退件 `design_note.criteria_missing`，指名缺哪個。"""
        with self.assertRaises(ValueError) as ctx:
            self._submit("（測試用的設計決策清單）", [
                {"title": "狀態歸屬", "state_owner": "", "one_way": True,
                 "caller_knowledge": "呼叫者要知道狀態存在哪一張表"},
            ])
        message = str(ctx.exception)
        self.assertIn("design_note.criteria_missing", message)
        self.assertIn("state_owner", message, "要指名缺哪個判準")

    def test_a_decision_without_a_state_owner_is_refused(self):
        """`state_owner` 空字串 → 一樣退件。"""
        with self.assertRaises(ValueError) as ctx:
            self._submit("（測試用的設計決策清單）", [
                dict(GOOD_DECISION, state_owner=""),
            ])
        self.assertIn("design_note.criteria_missing", str(ctx.exception))

    def test_a_decision_without_a_caller_knowledge_is_refused(self):
        """`caller_knowledge` 空字串 → 一樣退件。"""
        with self.assertRaises(ValueError) as ctx:
            self._submit("（測試用的設計決策清單）", [
                dict(GOOD_DECISION, caller_knowledge=""),
            ])
        self.assertIn("design_note.criteria_missing", str(ctx.exception))

    def test_a_decision_without_a_one_way_flag_is_refused(self):
        """`one_way` 不是布林值 → 一樣退件。"""
        with self.assertRaises(ValueError) as ctx:
            self._submit("（測試用的設計決策清單）", [
                dict(GOOD_DECISION, one_way="是"),
            ])
        self.assertIn("design_note.criteria_missing", str(ctx.exception))

    def test_a_missing_key_is_refused(self):
        """整個鍵不給 → 一樣退件。"""
        broken = dict(GOOD_DECISION)
        del broken["one_way"]
        with self.assertRaises(ValueError) as ctx:
            self._submit("（測試用的設計決策清單）", [broken])
        self.assertIn("design_note.criteria_missing", str(ctx.exception))

    def test_the_refusal_points_at_the_offending_entry(self):
        """說明文字要**指名第幾筆**（不是只丟一個代碼）。"""
        with self.assertRaises(ValueError) as ctx:
            self._submit("（測試用的設計決策清單）", [
                dict(GOOD_DECISION),
                {"title": "第二項決策", "state_owner": "", "one_way": False,
                 "caller_knowledge": "呼叫者要知道什麼"},
            ])
        message = str(ctx.exception)
        self.assertIn("state_owner", message)
        self.assertTrue(
            "第二項決策" in message
            or "第 2 筆" in message or "第2筆" in message or "第二筆" in message
            or "第 2 項" in message or "第2項" in message or "第二項" in message
            or "[1]" in message,
            "退件要指名第幾筆缺哪個判準（訊息：%s）" % message,
        )

    def test_a_complete_decision_is_accepted_and_stored_in_the_journal(self):
        """三判準齊全 → 通過，而且**整份存進 journal 紀錄**。"""
        self._submit("（測試用的設計決策清單）", [dict(GOOD_DECISION)])
        row = self.conn.execute(
            "SELECT detail FROM journal WHERE op = 'design_notes.close'"
            " ORDER BY seq DESC LIMIT 1").fetchone()
        self.assertIsNotNone(row, "journal 要留下這一關的產出")
        detail = json.loads(row["detail"])
        self.assertIn("design_decisions", detail,
                      "journal 紀錄要帶著 design_decisions")
        stored = detail["design_decisions"]
        self.assertEqual(1, len(stored))
        self.assertEqual(GOOD_DECISION["title"], stored[0]["title"])
        self.assertEqual(GOOD_DECISION["state_owner"], stored[0]["state_owner"])
        self.assertEqual(GOOD_DECISION["one_way"], stored[0]["one_way"])
        self.assertEqual(GOOD_DECISION["caller_knowledge"],
                         stored[0]["caller_knowledge"])

    def test_no_design_decision_is_allowed_when_the_note_says_so(self):
        """真的沒有設計決策 → 交空陣列且 `notes` 明講沒有 → 通過。"""
        task = self._notes_task()
        self.coordinator.complete_design_notes(
            task["id"], task["assigned_session"], "（這一輪沒有設計決策）",
            design_decisions=[])
        row = self.conn.execute(
            "SELECT status FROM tasks WHERE id = ?", (task["id"],)).fetchone()
        self.assertEqual("done", row["status"], "這一棒要收掉")

    def test_an_empty_list_without_a_note_is_still_refused(self):
        """**照既有的「notes 必須明講」規則處理，不放寬**。"""
        task = self._notes_task()
        with self.assertRaises(ValueError):
            self.coordinator.complete_design_notes(
                task["id"], task["assigned_session"], "   ",
                design_decisions=[])


if __name__ == "__main__":
    unittest.main()
