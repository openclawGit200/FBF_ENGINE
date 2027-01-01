"""**GRILL ME 訪談交件與守衛**（2026-12-29 DEC-062）。

**這個檔守的是「程序完整性」，不是「訪談夠不夠」**：
引擎沒有智能 → 它**判斷不了**訪談的品質。
它只確認三件事：

1. **有沒有交**（`grill.interview_missing`）。
2. **形狀對不對**（`grill.shape_invalid`／`grill.no_questions`／
   `grill.question_unanswered`／`grill.open_questions`／
   `grill.assumptions_unresolved`）—— 這裡的正確讀法是
   「**PLANNER 有沒有把自己還沒解決的點誠實寫下來**」。
3. **有沒有不誠實訊號**（`answer` 只是把 `recommendation` 照抄一遍）
   → **只留痕、不阻擋** → 讓**人**在確認之前看得到、自己判斷。

「夠不夠」「對不對」是 **PLANNER 與人**的事（提示詞負責提醒），
**不是**引擎能判斷的——這個檔不寫任何「引擎會判斷訪談品質」的斷言。

這個檔守四件事：

1. **形狀守衛**：形狀不對 → 不收（缺口代碼逐條指出缺哪一欄）。
2. **交件留痕**：交件 → 訪談紀錄進正本（需求欄位 ＋ journal）。
3. **確認硬門檻**：需求沒有訪談紀錄 → 不准被確認（既有已確認的不追溯）。
4. **人看得到**：訪談紀錄能被 `fbflow_read`／CLI 讀到；
   `requirement confirm` 的輸出帶摘要；`requirement interview` 印全文。
"""
from __future__ import annotations

import glob
import json
import os
import shutil
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from fbf_engine import engine, prompts, store, workflow  # noqa: E402
from tests.test_fbf_engine import Harness, write_interview_file  # noqa: E402
from tests.test_mcp_server import MCPHarness, PLANNER  # noqa: E402

#: 一份**合法**的訪談紀錄（契約形狀）。
#: `covers`＝這一場訪談決定了哪幾條需求（**可以涵蓋多條**）。
GOOD_INTERVIEW = {
    "needs_map": False,
    "covers": ["R-001"],
    "rounds": [{
        "questions": [{"id": "Q1", "kind": "decision", "question_kind": "preference",
                       "question": "這個需求要驗到哪一層？", "blocked_by": [],
                       "recommendation": "邏輯層", "answer": "邏輯層就好"}],
        "open": [], "assumptions": [],
    }],
}
#: CLI 測試用（那邊的需求 id 是 `R-777`）。
CLI_INTERVIEW = {
    "needs_map": False,
    "covers": ["R-777"],
    "rounds": [{
        "questions": [{"id": "Q1", "kind": "decision", "question_kind": "preference",
                       "question": "這個需求要驗到哪一層？", "blocked_by": [],
                       "recommendation": "邏輯層", "answer": "邏輯層就好"}],
        "open": [], "assumptions": [],
    }],
}
#: 合法的事前驗尸（確認需求的另一道硬門檻，DEC-031）。
GOOD_PREMORTEM = [
    {"cause": "輸入資料根本不存在", "mitigation": "先做資料落地再做本需求"},
    {"cause": "沒有人會用這個流程", "mitigation": "先找一個真實用例走一次"},
    {"cause": "做完也驗不出來", "mitigation": "補一個可重跑的驗收腳本"},
]


class TestInterviewShapeGuard(unittest.TestCase):
    """**形狀守衛**：程序完整性（不是「訪談夠不夠」）。"""

    def test_a_valid_interview_passes(self):
        gaps, _ = workflow.check_interview(GOOD_INTERVIEW)
        self.assertEqual(gaps, [])

    def test_a_non_object_is_rejected(self):
        gaps, _ = workflow.check_interview("我問了三個問題")
        self.assertIn(workflow.GAP_GRILL_SHAPE_INVALID, gaps)

    def test_empty_rounds_is_rejected(self):
        gaps, _ = workflow.check_interview({"needs_map": False, "covers": [], "rounds": []})
        self.assertIn(workflow.GAP_GRILL_SHAPE_INVALID, gaps)

    def test_a_round_without_questions_is_rejected(self):
        gaps, _ = workflow.check_interview(
            {"needs_map": False, "covers": [], "rounds": [{"questions": [], "open": [], "assumptions": []}]})
        self.assertIn(workflow.GAP_GRILL_NO_QUESTIONS, gaps)

    def test_a_question_without_an_answer_is_rejected(self):
        gaps, _ = workflow.check_interview(
            {"needs_map": False, "covers": [], "rounds": [{"questions": [{"id": "Q1", "kind": "decision", "question_kind": "preference", "question": "問什麼", "blocked_by": [], "recommendation": "邏輯層"}],
                         "open": [], "assumptions": []}]})
        self.assertIn(workflow.GAP_GRILL_QUESTION_UNANSWERED, gaps)

    def test_open_items_do_not_block_the_end(self):
        """**還有沒問完的點 → 不擋收尾**（2026-12-29 使用者指示）。

        **它原本守的是「PLANNER 有沒有把未決項寫下來」** →
        改成守「**有寫下來，而且留痕、人看得到**」。
        """
        gaps, _ = workflow.check_interview(
            {"needs_map": False, "covers": [], "rounds": [{"questions": [{"id": "Q1", "kind": "decision", "question_kind": "preference", "question": "問什麼", "blocked_by": [],
                                       "recommendation": "邏輯層", "answer": "答什麼"}],
                         "open": ["還沒問完的"], "assumptions": []}]})
        self.assertIn(workflow.GAP_GRILL_OPEN_QUESTIONS, gaps)
        self.assertEqual(workflow.blocking_interview_gaps(gaps), [],
                         "未決項不該擋收尾（結束由 PLANNER 判斷）")
        self.assertIn(workflow.GAP_GRILL_OPEN_QUESTIONS,
                      workflow.GRILL_NON_BLOCKING_GAPS)

    def test_assumptions_do_not_block_the_end(self):
        """**把使用者沒講過的假設當成結論 → 不擋收尾**，但要留痕。"""
        gaps, _ = workflow.check_interview(
            {"needs_map": False, "covers": [], "rounds": [{"questions": [{"id": "Q1", "kind": "decision", "question_kind": "preference", "question": "問什麼", "blocked_by": [],
                                       "recommendation": "邏輯層", "answer": "答什麼"}],
                         "open": [], "assumptions": ["我猜使用者要這個"]}]})
        self.assertIn(workflow.GAP_GRILL_ASSUMPTIONS_UNRESOLVED, gaps)
        self.assertEqual(workflow.blocking_interview_gaps(gaps), [],
                         "假設不該擋收尾（結束由 PLANNER 判斷）")
        self.assertIn(workflow.GAP_GRILL_ASSUMPTIONS_UNRESOLVED,
                      workflow.GRILL_NON_BLOCKING_GAPS)

    def test_the_shape_gaps_still_block(self):
        """**程序完整性沒被削弱**：形狀不對 → 還是要擋。"""
        for code, payload in (
            (workflow.GAP_GRILL_SHAPE_INVALID,
             {"needs_map": False, "covers": [], "rounds": [{"questions": [{"id": "Q1"}],
                                       "open": [], "assumptions": []}]}),
            (workflow.GAP_GRILL_NO_QUESTIONS,
             {"needs_map": False, "covers": [], "rounds": [{"questions": [], "open": [],
                                       "assumptions": []}]}),
            (workflow.GAP_GRILL_QUESTION_UNANSWERED,
             {"needs_map": False, "covers": [], "rounds": [{"questions": [{"id": "Q1", "kind": "decision", "question_kind": "preference", "question": "問什麼", "blocked_by": [], "recommendation": "邏輯層"}],
                                       "open": [], "assumptions": []}]}),
        ):
            gaps, _ = workflow.check_interview(payload)
            self.assertIn(code, gaps)
            self.assertIn(code, workflow.blocking_interview_gaps(gaps),
                          "形狀錯誤要擋（那是資料錯誤，不是判斷）")

    def test_every_gap_has_a_hint(self):
        """**每個缺口都要有人話**——PLANNER 才知道要改哪一欄。"""
        for code in (workflow.GAP_GRILL_INTERVIEW_MISSING,
                     workflow.GAP_GRILL_SHAPE_INVALID,
                     workflow.GAP_GRILL_NO_QUESTIONS,
                     workflow.GAP_GRILL_QUESTION_UNANSWERED,
                     workflow.GAP_GRILL_OPEN_QUESTIONS,
                     workflow.GAP_GRILL_ASSUMPTIONS_UNRESOLVED):
            self.assertIn(code, workflow.GAP_HINTS)

    def test_the_problem_text_points_at_the_field(self):
        """**光給代碼沒用**——要指出是哪一欄不對。"""
        gaps, details = workflow.check_interview(
            {"needs_map": False, "covers": [], "rounds": [{"questions": [{"id": "Q1", "kind": "decision", "question_kind": "preference", "question": "問什麼", "blocked_by": [], "recommendation": "邏輯層"}],
                         "open": [], "assumptions": []}]})
        self.assertTrue(details)
        self.assertIn("answer", details[0]["field"])
        self.assertIn(workflow.INTERVIEW_STANDARD,
                      workflow.interview_problem_text(gaps, details))


class TestAnswerEchoes(unittest.TestCase):
    """**不誠實訊號**：回答只是把建議照抄一遍 → **只留痕、不阻擋**。

    引擎沒有智能 → 它分不出「使用者真的同意」跟「使用者根本沒回話」，
    它只能指出「這兩段字一樣」→ **判斷交給人**。
    """

    def test_an_answer_equal_to_the_recommendation_is_an_echo(self):
        self.assertTrue(workflow.answer_echoes_recommendation(
            {"recommendation": "邏輯層", "answer": "邏輯層"}))

    def test_whitespace_does_not_hide_an_echo(self):
        self.assertTrue(workflow.answer_echoes_recommendation(
            {"recommendation": "邏輯 層", "answer": "邏輯層"}))

    def test_a_different_answer_is_not_an_echo(self):
        self.assertFalse(workflow.answer_echoes_recommendation(
            {"recommendation": "邏輯層", "answer": "產出層就好"}))

    def test_an_empty_recommendation_is_not_an_echo(self):
        self.assertFalse(workflow.answer_echoes_recommendation(
            {"recommendation": "", "answer": "邏輯層"}))

    def test_an_empty_answer_is_not_an_echo(self):
        self.assertFalse(workflow.answer_echoes_recommendation(
            {"recommendation": "邏輯層", "answer": ""}))

    def test_the_echoes_are_listed_per_question(self):
        interview = {
            "rounds": [{
                "questions": [
                    {"id": "Q1", "question": "問一", "recommendation": "答一",
                     "answer": "答一"},
                    {"id": "Q2", "question": "問二", "recommendation": "答二",
                     "answer": "真的答二"},
                ],
                "open": [], "assumptions": [],
            }],
        }
        echoes = workflow.interview_answer_echoes(interview)
        self.assertEqual(len(echoes), 1)
        self.assertEqual(echoes[0]["question_id"], "Q1")


class TestGrillNotesSubmission(Harness):
    """**交件**：訪談紀錄進正本、journal 留痕、形狀不對不收。"""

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

    def test_a_valid_submission_is_stored_in_the_requirement(self):
        task = self._grill_task()
        self.assertIsNotNone(task, "應該要派一張訪談棒")
        self.coordinator.complete_grill_notes(
            task["id"], task["assigned_session"], GOOD_INTERVIEW)
        row = self.conn.execute(
            "SELECT interview, confirmed_at FROM requirements WHERE id = 'R-001'"
        ).fetchone()
        stored = json.loads(row["interview"])
        self.assertEqual(stored["rounds"][0]["questions"][0]["answer"], "邏輯層就好")

    def test_a_valid_submission_closes_the_task(self):
        task = self._grill_task()
        self.coordinator.complete_grill_notes(
            task["id"], task["assigned_session"], GOOD_INTERVIEW)
        row = self.conn.execute("SELECT status FROM tasks WHERE id = ?",
                                (task["id"],)).fetchone()
        self.assertEqual(row["status"], "done")

    def test_a_valid_submission_leaves_a_trace_in_the_journal(self):
        task = self._grill_task()
        self.coordinator.complete_grill_notes(
            task["id"], task["assigned_session"], GOOD_INTERVIEW)
        rows = self.conn.execute(
            "SELECT detail FROM journal WHERE op = 'grill.notes'").fetchall()
        self.assertTrue(rows, "journal 裡要留得下訪談紀錄")
        detail = json.loads(rows[-1]["detail"])
        self.assertEqual(detail["requirement_id"], "R-001")
        self.assertEqual(detail["interview"]["rounds"][0]["questions"][0]["id"], "Q1")

    def test_a_bad_shape_is_refused_and_the_task_stays_open(self):
        task = self._grill_task()
        with self.assertRaises(ValueError):
            self.coordinator.complete_grill_notes(
                task["id"], task["assigned_session"],
                {"rounds": [{"questions": [{"id": "Q1", "kind": "decision", "question_kind": "preference", "question": "問什麼", "blocked_by": [], "recommendation": "邏輯層"}],
                            "open": [], "assumptions": []}]})
        row = self.conn.execute("SELECT status FROM tasks WHERE id = ?",
                                (task["id"],)).fetchone()
        self.assertEqual(row["status"], "open", "不合格的交件不能把棒子收掉")

    def test_an_echo_is_recorded_but_not_blocked(self):
        """**不誠實訊號只留痕、不阻擋**（使用者可能真的就是同意）。"""
        task = self._grill_task()
        interview = {"needs_map": False, "covers": ["R-001"], "rounds": [{"questions": [
            {"id": "Q1", "kind": "decision", "question_kind": "preference", "question": "要驗哪一層？", "blocked_by": [], "recommendation": "邏輯層",
             "answer": "邏輯層"}],
            "open": [], "assumptions": []}]}
        self.coordinator.complete_grill_notes(
            task["id"], task["assigned_session"], interview)
        rows = self.conn.execute(
            "SELECT detail FROM journal"
            " WHERE op = 'grill.answer_echoes_recommendation'").fetchall()
        self.assertTrue(rows, "照抄建議的題目要留痕給人看")
        detail = json.loads(rows[-1]["detail"])
        self.assertEqual(detail["question_id"], "Q1")
        self.assertEqual(detail["requirement_id"], "R-001")
        # **沒有被擋**——棒子照樣收掉、需求照樣有訪談紀錄。
        status = self.conn.execute("SELECT status FROM tasks WHERE id = ?",
                                   (task["id"],)).fetchone()["status"]
        self.assertEqual(status, "done")

    def test_a_project_level_interview_is_not_bound_to_a_requirement(self):
        """**專案層級的第一次訪談不綁任何需求**（不要綁錯需求）。"""
        with store.tx(self.conn):
            self.conn.execute("DELETE FROM requirements")
        task = self._grill_task()
        self.assertIsNotNone(task)
        # **專案層級的訪談 `covers` 可以是空的**（第一次訪談時還沒有需求）。
        interview = {"needs_map": False, "covers": [], "rounds": GOOD_INTERVIEW["rounds"]}
        self.coordinator.complete_grill_notes(
            task["id"], task["assigned_session"], interview)
        detail = json.loads(self.conn.execute(
            "SELECT detail FROM journal WHERE op = 'grill.notes'").fetchall()[-1]["detail"])
        self.assertEqual(detail["requirement_id"], "", "專案層級訪談不該綁需求")
        n = self.conn.execute("SELECT COUNT(*) AS n FROM requirements").fetchone()["n"]
        self.assertEqual(n, 0, "不該憑空生出需求")


class TestGrillDispatch(Harness):
    """**派工條件**：什麼時候才派訪談棒。"""

    def _clear_requirements(self):
        with store.tx(self.conn):
            self.conn.execute("DELETE FROM requirements")

    def _grill_task(self):
        self.coordinator.tick()
        return self.conn.execute(
            "SELECT * FROM tasks WHERE stage = ? AND status = 'open'",
            (workflow.STAGE_GRILL,)).fetchone()

    def _dispatch_target(self, task_id):
        row = self.conn.execute(
            "SELECT detail FROM journal WHERE op = 'grill.dispatch'"
            " AND target_id = ? ORDER BY seq DESC LIMIT 1", (task_id,)).fetchone()
        return json.loads(row["detail"]).get("requirement_id")

    def test_an_uninterviewed_requirement_gets_a_grill_task(self):
        with store.tx(self.conn):
            self.conn.execute(
                "UPDATE requirements SET confirmed_at = NULL, interview = ''"
                " WHERE id = 'R-001'")
        task = self._grill_task()
        self.assertIsNotNone(task, "未確認且未訪談的需求 → 應該派訪談棒")
        self.assertEqual(self._dispatch_target(task["id"]), "R-001")

    def test_a_project_without_requirements_gets_a_project_level_interview(self):
        """**專案剛啟動、還沒有需求** → 也要有一次訪談（不然永遠派不出來）。"""
        self._clear_requirements()
        task = self._grill_task()
        self.assertIsNotNone(task, "沒有任何需求時也要派第一次訪談")
        self.assertEqual(self._dispatch_target(task["id"]), "",
                         "專案層級的訪談不綁需求 id")

    def test_the_engine_does_not_redo_a_finished_project_level_interview(self):
        """**做過一次就不要再做**（不然每趟 tick 都重派 → 一直繞圈）。"""
        self._clear_requirements()
        with store.tx(self.conn):
            store.journal(self.conn, "grill.notes", "T-000001",
                          detail={"requirement_id": "", "interview": GOOD_INTERVIEW})
        task = self._grill_task()
        self.assertIsNone(task, "專案層級訪談做過了 → 不該再派")

    def test_an_interviewed_requirement_does_not_get_a_grill_task(self):
        """**已訪談過的需求 → 不再派訪談棒**（setUp 種的就是已訪談的）。"""
        task = self._grill_task()
        self.assertIsNone(task, "訪談過的需求不該再被派訪談棒")


class TestInterviewCovers(Harness):
    """**一場訪談可以涵蓋多條需求**（2026-12-29 決策 2）。

    **為什麼**：原始的 GRILL ME 模型是「**一場訪談、一棵決策樹、涵蓋整個專案**」。
    照契約字面執行（每條需求各自一場）會變成 7 條需求 7 場訪談
    → 同一場訪談被拆成 7 場。
    → `covers`＝**PLANNER 判斷這一場訪談決定了哪幾條需求**（智能層；
    引擎不判斷、只執行）。
    """

    def setUp(self):
        super().setUp()
        with store.tx(self.conn):
            self.conn.execute(
                "UPDATE requirements SET confirmed_at = NULL, interview = ''"
                " WHERE id = 'R-001'")

    def _seed_more(self, count):
        """再種 `count` 條未確認、未訪談的需求（R-001 已經有了）。"""
        self._seed_range(2, count + 1)

    def _seed_range(self, first, last):
        """種 `R-first`…`R-last` 這些未確認、未訪談的需求。"""
        with store.tx(self.conn):
            for index in range(first, last + 1):
                self.conn.execute(
                    "INSERT INTO requirements(id,text,success_criterion,"
                    " confirmed_at,premortem,interview,created_at,draft_version)"
                    " VALUES(?,?,?,NULL,?,'',?,1)",
                    ("R-%03d" % index, "需求 %d" % index, "做出來",
                     json.dumps(GOOD_PREMORTEM, ensure_ascii=False), store.now()))

    def _grill_task(self):
        self.coordinator.tick()
        return self.conn.execute(
            "SELECT * FROM tasks WHERE stage = ? AND status = 'open'",
            (workflow.STAGE_GRILL,)).fetchone()

    def _interviews_of(self, requirement_ids):
        out = {}
        for rid in requirement_ids:
            row = self.conn.execute(
                "SELECT interview FROM requirements WHERE id = ?", (rid,)).fetchone()
            out[rid] = row["interview"] if row else None
        return out

    def test_one_interview_covers_several_requirements(self):
        """**一場訪談 → 多條需求都有訪談紀錄**。"""
        self._seed_range(2, 3)
        task = self._grill_task()
        self.assertIsNotNone(task)
        interview = {"needs_map": False, "covers": ["R-001", "R-002", "R-003"],
                     "rounds": GOOD_INTERVIEW["rounds"]}
        self.coordinator.complete_grill_notes(
            task["id"], task["assigned_session"], interview)
        for rid, stored in self._interviews_of(["R-001", "R-002", "R-003"]).items():
            self.assertTrue((stored or "").strip(),
                            "%s 應該拿到這場訪談的紀錄" % rid)

    def test_the_covered_requirements_are_not_dispatched_again(self):
        """**被涵蓋的需求 → 不再各自被派一場訪談**（決策 2 的核心行為）。"""
        self._seed_range(2, 3)
        task = self._grill_task()
        interview = {"needs_map": False, "covers": ["R-001", "R-002", "R-003"],
                     "rounds": GOOD_INTERVIEW["rounds"]}
        self.coordinator.complete_grill_notes(
            task["id"], task["assigned_session"], interview)
        self.coordinator.tick()
        n = self.conn.execute(
            "SELECT COUNT(*) AS n FROM tasks WHERE stage = ? AND status = 'open'",
            (workflow.STAGE_GRILL,)).fetchone()["n"]
        self.assertEqual(n, 0, "被涵蓋的需求不該再被派訪談棒")

    def test_seven_requirements_need_only_one_interview(self):
        """**7 條需求 → 只要一場訪談**（不會變成 7 棒）。"""
        self._seed_range(2, 7)
        task = self._grill_task()
        self.assertIsNotNone(task)
        covers = ["R-%03d" % index for index in range(1, 8)]
        interview = {"needs_map": False, "covers": covers,
                     "rounds": GOOD_INTERVIEW["rounds"]}
        self.coordinator.complete_grill_notes(
            task["id"], task["assigned_session"], interview)
        tasks = self.conn.execute(
            "SELECT COUNT(*) AS n FROM tasks WHERE stage = ?",
            (workflow.STAGE_GRILL,)).fetchone()["n"]
        self.assertEqual(tasks, 1, "7 條需求不該變成 7 場訪談")
        for rid, stored in self._interviews_of(covers).items():
            self.assertTrue((stored or "").strip(), "%s 沒有訪談紀錄" % rid)

    def test_a_project_level_interview_can_cover_several_requirements(self):
        """**專案層級的第一次訪談也能涵蓋多條需求**（訪談中長出需求的情況）。"""
        with store.tx(self.conn):
            self.conn.execute("DELETE FROM requirements")
        task = self._grill_task()
        self.assertIsNotNone(task)
        # **訪談進行中長出了三條需求草稿** → 這一場訪談決定了它們。
        self._seed_range(1, 3)
        interview = {"needs_map": False, "covers": ["R-001", "R-002", "R-003"],
                     "rounds": GOOD_INTERVIEW["rounds"]}
        self.coordinator.complete_grill_notes(
            task["id"], task["assigned_session"], interview)
        for rid, stored in self._interviews_of(["R-001", "R-002", "R-003"]).items():
            self.assertTrue((stored or "").strip(),
                            "%s 應該拿到這場訪談的紀錄" % rid)

    def test_a_project_level_interview_may_cover_nothing(self):
        """**專案層級那棒 `covers` 可以是空的**（第一次訪談沒有需求是正常的）。"""
        with store.tx(self.conn):
            self.conn.execute("DELETE FROM requirements")
        task = self._grill_task()
        interview = {"needs_map": False, "covers": [], "rounds": GOOD_INTERVIEW["rounds"]}
        self.coordinator.complete_grill_notes(
            task["id"], task["assigned_session"], interview)
        status = self.conn.execute("SELECT status FROM tasks WHERE id = ?",
                                   (task["id"],)).fetchone()["status"]
        self.assertEqual(status, "done", "空的 covers 應該照樣收件")

    def test_an_unknown_cover_is_refused(self):
        """**`covers` 裡有不存在的需求 → 退件**（內容類）。"""
        task = self._grill_task()
        interview = {"needs_map": False, "covers": ["R-001", "R-999"],
                     "rounds": GOOD_INTERVIEW["rounds"]}
        with self.assertRaises(ValueError) as caught:
            self.coordinator.complete_grill_notes(
                task["id"], task["assigned_session"], interview)
        self.assertIn("R-999", str(caught.exception))
        gaps = self.conn.execute(
            "SELECT gaps FROM decisions WHERE action = 'rejected'").fetchall()
        self.assertTrue(gaps)
        self.assertIn(workflow.GAP_GRILL_COVER_UNKNOWN,
                      json.loads(gaps[-1]["gaps"]))

    def test_a_target_that_is_not_covered_does_not_block(self):
        """**沒涵蓋目標 → 不阻擋**（2026-12-29 使用者指示：結束由 PLANNER 判斷）。

        **訪談照收**，但要**留痕**；那一條需求還是「未確認且未訪談」
        → **下一趟會再被派一棒訪談**。
        """
        task = self._grill_task()
        interview = {"needs_map": False, "covers": [], "rounds": GOOD_INTERVIEW["rounds"]}
        self.coordinator.complete_grill_notes(
            task["id"], task["assigned_session"], interview)
        # **訪談照收**：棒子收掉、訪談紀錄裡沒有綁到那條需求。
        status = self.conn.execute("SELECT status FROM tasks WHERE id = ?",
                                   (task["id"],)).fetchone()["status"]
        self.assertEqual(status, "done", "沒涵蓋目標不該擋收尾")
        row = self.conn.execute(
            "SELECT interview FROM requirements WHERE id = 'R-001'").fetchone()
        self.assertFalse((row["interview"] or "").strip(),
                         "沒被 covers 的需求不該拿到訪談紀錄")
        # **留痕**：journal 有 `grill.target_not_covered`。
        rows = self.conn.execute(
            "SELECT detail FROM journal"
            " WHERE op = 'grill.target_not_covered'").fetchall()
        self.assertTrue(rows, "沒涵蓋目標要留痕")
        self.assertEqual(json.loads(rows[-1]["detail"])["requirement_id"], "R-001")

    def test_a_target_that_is_not_covered_gets_another_interview(self):
        """**那一條需求下一趟會被再派一棒**（它還是未確認且未訪談）。"""
        task = self._grill_task()
        interview = {"needs_map": False, "covers": [], "rounds": GOOD_INTERVIEW["rounds"]}
        self.coordinator.complete_grill_notes(
            task["id"], task["assigned_session"], interview)
        self.coordinator.tick()
        again = self.conn.execute(
            "SELECT * FROM tasks WHERE stage = ? AND status = 'open'",
            (workflow.STAGE_GRILL,)).fetchone()
        self.assertIsNotNone(again, "沒被涵蓋的需求下一趟要被再派一棒訪談")

    def test_too_many_rejections_stop_and_wait_for_a_human(self):
        """**退件太多次 → 收掉那一棒、停等人**（不會無限重派）。"""
        task = self._grill_task()
        for _ in range(engine.MAX_STAGE_REJECTIONS + 1):
            with self.assertRaises(ValueError):
                self.coordinator.complete_grill_notes(
                    task["id"], task["assigned_session"],
                    {"needs_map": False, "covers": ["R-999"], "rounds": GOOD_INTERVIEW["rounds"]})
        status = self.conn.execute("SELECT status FROM tasks WHERE id = ?",
                                   (task["id"],)).fetchone()["status"]
        self.assertEqual(status, "cancelled", "預算用完 → 那一棒要被收掉")
        self.coordinator.tick()
        n = self.conn.execute(
            "SELECT COUNT(*) AS n FROM tasks WHERE stage = ? AND status = 'open'",
            (workflow.STAGE_GRILL,)).fetchone()["n"]
        self.assertEqual(n, 0, "停等人裁決中 → 不該再派訪談棒")
        ops = [row["op"] for row in self.conn.execute(
            "SELECT op FROM journal WHERE op IN"
            " ('task.awaiting_decision','grill.awaiting_decision')").fetchall()]
        self.assertTrue(ops, "要留待人裁決的紀錄")

    def test_the_new_gaps_are_classified_as_content(self):
        """**內容類才燒退件預算**（DEC-060 的既有規則）。"""
        self.assertEqual(workflow.gap_class(workflow.GAP_GRILL_COVER_UNKNOWN),
                         "content")
        self.assertEqual(workflow.gap_class(workflow.GAP_GRILL_TARGET_NOT_COVERED),
                         "content")
        # **形狀類 → 格式類**：照契約改一次就能過 → 不該讓工作流停下來等人。
        self.assertEqual(workflow.gap_class(workflow.GAP_GRILL_SHAPE_INVALID),
                         "format")


class TestCoversInTheContract(unittest.TestCase):
    """**契約正本**要寫出 `covers`（角色才知道要交什麼）。"""

    def test_the_standard_shape_has_covers(self):
        self.assertIn("covers", workflow.INTERVIEW_CONTRACT["standard"])

    def test_the_example_has_covers(self):
        self.assertIn("covers", workflow.INTERVIEW_CONTRACT["example"])

    def test_a_missing_covers_is_a_shape_problem(self):
        gaps, _ = workflow.check_interview({"rounds": GOOD_INTERVIEW["rounds"]})
        self.assertIn(workflow.GAP_GRILL_SHAPE_INVALID, gaps)

    def test_covers_must_be_a_list_of_ids(self):
        gaps, _ = workflow.check_interview(
            {"covers": "R-001", "rounds": GOOD_INTERVIEW["rounds"]})
        self.assertIn(workflow.GAP_GRILL_SHAPE_INVALID, gaps)

    def test_covers_may_be_empty(self):
        gaps, _ = workflow.check_interview(
            {"needs_map": False, "covers": [], "rounds": GOOD_INTERVIEW["rounds"]})
        self.assertEqual(gaps, [])

    def test_the_prompt_lists_the_pending_requirements(self):
        """**提示詞要把待訪談的需求交給 PLANNER**（讓它一次問完）。"""
        prompt = prompts.render_grill_prompt("T-000001", "", ["R-001", "R-002"])
        self.assertIn("R-001", prompt)
        self.assertIn("R-002", prompt)
        self.assertIn("一次問完", prompt)
        self.assertIn("covers", prompt)


class TestSpecDeclaresTheContract(unittest.TestCase):
    """**spec 是規則正本**——沒有它，程式就是孤兒。"""

    def _spec(self):
        path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                            "spec", "FBF ENGINE工作流.md")
        with open(path, encoding="utf-8") as handle:
            return handle.read()

    def test_the_spec_declares_the_interview_shape(self):
        spec = self._spec()
        self.assertIn("fbflow_grill_notes_complete", spec)
        self.assertIn("covers", spec)
        self.assertIn("open", spec)
        self.assertIn("assumptions", spec)

    def test_the_spec_declares_every_gap_code(self):
        spec = self._spec()
        for code in (workflow.GAP_GRILL_INTERVIEW_MISSING,
                     workflow.GAP_GRILL_SHAPE_INVALID,
                     workflow.GAP_GRILL_NO_QUESTIONS,
                     workflow.GAP_GRILL_QUESTION_UNANSWERED,
                     workflow.GAP_GRILL_OPEN_QUESTIONS,
                     workflow.GAP_GRILL_ASSUMPTIONS_UNRESOLVED,
                     workflow.GAP_GRILL_COVER_UNKNOWN,
                     workflow.GAP_GRILL_TARGET_NOT_COVERED):
            self.assertIn(code, spec)

    def test_the_spec_says_who_judges_what(self):
        """**分工那句話**要寫在 spec：引擎管下限，模型管上限。"""
        spec = self._spec()
        self.assertIn("引擎管下限，模型管上限", spec)
        self.assertIn("引擎不該、也沒有能力代替智能判斷", spec)

    def test_the_spec_says_engine_guards_the_floor(self):
        """**分工要寫成規則正本的措辭**（不是只寫在註解裡）。"""
        spec = self._spec()
        self.assertIn("下限", spec)
        self.assertIn("上限", spec)
        self.assertIn("數量門檻", spec)

    def test_the_spec_says_one_interview_can_cover_many_requirements(self):
        spec = self._spec()
        self.assertIn("可以涵蓋多條需求", spec)


class TestUnresolvedDoesNotBlock(Harness):
    """**未決項不擋收尾**（2026-12-29 使用者指示）——但要**留痕**、人看得到。

    **使用者指示原文**：「GRILL ME 階段由 PLANNER 決定是否結束」
    → 引擎不准用「還有未決項」去擋結束（那是引擎在替 PLANNER 判斷「夠不夠」）。
    """

    def setUp(self):
        super().setUp()
        with store.tx(self.conn):
            self.conn.execute(
                "UPDATE requirements SET confirmed_at = NULL, interview = ''"
                " WHERE id = 'R-001'")

    def _grill_task(self):
        self.coordinator.tick()
        return self.conn.execute(
            "SELECT * FROM tasks WHERE stage = ? AND status = 'open'",
            (workflow.STAGE_GRILL,)).fetchone()

    def _interview_with(self, open_items=None, assumptions=None):
        return {"needs_map": False, "covers": ["R-001"], "rounds": [{
            "questions": [{"id": "Q1", "kind": "decision", "question_kind": "preference", "question": "問什麼", "blocked_by": [], "recommendation": "邏輯層", "answer": "答什麼"}],
            "open": list(open_items or []),
            "assumptions": list(assumptions or [])}]}

    def _stored(self):
        row = self.conn.execute(
            "SELECT interview FROM requirements WHERE id = 'R-001'").fetchone()
        return json.loads(row["interview"] or "{}")

    def test_open_items_do_not_block_the_submission(self):
        task = self._grill_task()
        self.coordinator.complete_grill_notes(
            task["id"], task["assigned_session"],
            self._interview_with(open_items=["還沒問完的"]))
        status = self.conn.execute("SELECT status FROM tasks WHERE id = ?",
                                   (task["id"],)).fetchone()["status"]
        self.assertEqual(status, "done", "未決項不該擋收尾")
        # **訪談紀錄本身保留未決項**（人看得到）。
        self.assertEqual(self._stored()["rounds"][0]["open"], ["還沒問完的"])

    def test_assumptions_do_not_block_the_submission(self):
        task = self._grill_task()
        self.coordinator.complete_grill_notes(
            task["id"], task["assigned_session"],
            self._interview_with(assumptions=["我猜使用者要這個"]))
        status = self.conn.execute("SELECT status FROM tasks WHERE id = ?",
                                   (task["id"],)).fetchone()["status"]
        self.assertEqual(status, "done", "假設不該擋收尾")
        self.assertEqual(self._stored()["rounds"][0]["assumptions"],
                         ["我猜使用者要這個"])

    def test_the_unresolved_items_leave_a_trace(self):
        """**留痕**：journal 的 `grill.unresolved_declared`。"""
        task = self._grill_task()
        self.coordinator.complete_grill_notes(
            task["id"], task["assigned_session"],
            self._interview_with(open_items=["還沒問完的"],
                                 assumptions=["我猜使用者要這個"]))
        rows = self.conn.execute(
            "SELECT detail FROM journal"
            " WHERE op = 'grill.unresolved_declared'").fetchall()
        self.assertTrue(rows, "未決項要留痕")
        detail = json.loads(rows[-1]["detail"])
        self.assertEqual(detail["requirement_id"], "R-001")
        self.assertEqual(detail["rounds"][0]["open"], ["還沒問完的"])
        self.assertEqual(detail["rounds"][0]["assumptions"], ["我猜使用者要這個"])
        self.assertEqual(detail["count"], 2)

    def test_the_summary_shows_the_unresolved_items(self):
        """**人看得到**：摘要裡有「還有 N 個未決項／假設」＋內容。"""
        task = self._grill_task()
        self.coordinator.complete_grill_notes(
            task["id"], task["assigned_session"],
            self._interview_with(open_items=["還沒問完的"],
                                 assumptions=["我猜使用者要這個"]))
        summary = workflow.interview_summary(self._stored())
        self.assertEqual(summary["unresolved"]["count"], 2)
        self.assertEqual(summary["unresolved"]["open"], 1)
        self.assertEqual(summary["unresolved"]["assumptions"], 1)
        self.assertEqual(summary["unresolved"]["items"][0]["open"], ["還沒問完的"])


class TestDesignNotesComesAfterTheInterview(Harness):
    """**訪談結束就接「設計決策回報」**（2026-12-29 使用者指示）。

    新順序：**訪談交件 → 設計決策回報 → 人確認需求 → 拆單**。
    """

    def setUp(self):
        super().setUp()
        with store.tx(self.conn):
            self.conn.execute(
                "UPDATE requirements SET confirmed_at = NULL, interview = ''"
                " WHERE id = 'R-001'")

    def _interview(self):
        self.coordinator.tick()
        task = self.conn.execute(
            "SELECT * FROM tasks WHERE stage = ? AND status = 'open'",
            (workflow.STAGE_GRILL,)).fetchone()
        self.assertIsNotNone(task, "應該先派訪談棒")
        self.coordinator.complete_grill_notes(
            task["id"], task["assigned_session"],
            {"needs_map": False, "covers": ["R-001"], "rounds": [{
                "questions": [{"id": "Q1", "kind": "decision", "question_kind": "preference", "question": "問什麼", "blocked_by": [], "recommendation": "邏輯層", "answer": "答什麼"}],
                "open": [], "assumptions": []}]})
        return task

    def _open_task(self, stage):
        return self.conn.execute(
            "SELECT * FROM tasks WHERE stage = ? AND status = 'open'",
            (stage,)).fetchone()

    def test_the_interview_is_followed_by_design_notes(self):
        """**訪談交件 → 下一趟 tick 就派 design_notes**（不等人 confirm）。"""
        self._interview()
        self.coordinator.tick()
        notes = self._open_task(workflow.STAGE_DESIGN_NOTES)
        self.assertIsNotNone(notes, "訪談結束就該接設計決策回報")
        self.assertEqual(notes["assigned_role"], "PLANNER")
        row = self.conn.execute(
            "SELECT confirmed_at FROM requirements WHERE id = 'R-001'").fetchone()
        self.assertIsNone(row["confirmed_at"], "這一關不等人確認需求")

    def test_the_design_notes_prompt_says_the_human_reads_it_first(self):
        """**寫給人看**——人會在確認需求之前看到這份清單。"""
        self._interview()
        self.coordinator.tick()
        notes = self._open_task(workflow.STAGE_DESIGN_NOTES)
        payload = self.conn.execute(
            "SELECT payload FROM outbox WHERE task_id = ?",
            (notes["id"],)).fetchone()["payload"]
        self.assertIn("訪談", payload)
        self.assertIn("人會在確認需求之前看到", payload)

    def test_decompose_waits_for_the_human_confirmation(self):
        """**順序**：訪談 → 設計決策回報 → **人確認** → 才派拆單。"""
        self._interview()
        self.coordinator.tick()
        notes = self._open_task(workflow.STAGE_DESIGN_NOTES)
        self.assertIsNotNone(notes)
        self.coordinator.complete_design_notes(
            notes["id"], notes["assigned_session"], "（測試用的設計決策清單）")
        self.coordinator.tick()
        self.assertIsNone(self._open_task(workflow.STAGE_DECOMPOSE),
                          "人還沒確認需求 → 不該派拆單")
        # **人確認需求**
        with store.tx(self.conn):
            self.conn.execute(
                "UPDATE requirements SET confirmed_at = ? WHERE id = 'R-001'",
                (store.now(),))
        self.coordinator.tick()
        self.assertIsNotNone(self._open_task(workflow.STAGE_DECOMPOSE),
                             "人確認了 → 該派拆單")

    def test_an_existing_project_is_not_asked_to_report_history(self):
        """**live NEXTFLOW-MVP 的保護**：有工單、無訪談紀錄 → 不派 design_notes。

        那 7 條已確認需求**既沒有訪談紀錄、也已有工單** → 三個來源都不命中。
        """
        with store.tx(self.conn):
            # **live 的真實狀態**：已確認、有工單、**沒有訪談紀錄**。
            self.conn.execute(
                "UPDATE requirements SET confirmed_at = ?, interview = ''",
                (store.now(),))
        self.make_work()          # R-001 已經有工單了
        self.coordinator.tick()
        self.assertIsNone(self._open_task(workflow.STAGE_DESIGN_NOTES),
                          "既有需求（有工單、無訪談紀錄）不該被要求補報")

    def test_an_interviewed_requirement_is_reported_once(self):
        """**回報過了就不會一直派**（`design_notes.close` 的 covers 為準）。"""
        self._interview()
        self.coordinator.tick()
        notes = self._open_task(workflow.STAGE_DESIGN_NOTES)
        self.coordinator.complete_design_notes(
            notes["id"], notes["assigned_session"], "（測試用的設計決策清單）")
        self.coordinator.tick()
        self.assertIsNone(self._open_task(workflow.STAGE_DESIGN_NOTES),
                          "已回報過 → 不該再派")


class TestGrillDispatchLimit(Harness):
    """**重派上限**：避免「反覆不涵蓋 → 無限迴圈」（2026-12-29 使用者指示）。

    **為什麼要有**：2026-12-29 指示把 `grill.target_not_covered` 改成**不阻擋**
    （結束由 PLANNER 判斷）→ 那一條需求永遠是「未確認且未訪談」
    → 永遠被派 → **席位空轉、燒 token、沒有錯誤訊號**。
    → 加上限：同一條需求被派達 **3 次**仍未被涵蓋 → 不再派，標待人處理。
    """

    def setUp(self):
        super().setUp()
        with store.tx(self.conn):
            self.conn.execute(
                "UPDATE requirements SET confirmed_at = NULL, interview = ''"
                " WHERE id = 'R-001'")

    def _grill_task(self):
        self.coordinator.tick()
        return self.conn.execute(
            "SELECT * FROM tasks WHERE stage = ? AND status = 'open'",
            (workflow.STAGE_GRILL,)).fetchone()

    def _miss_once(self):
        """派一棒 ＋ 交一份**沒有涵蓋 R-001** 的訪談（引擎不阻擋）。"""
        task = self._grill_task()
        self.assertIsNotNone(task, "應該要派訪談棒")
        self.coordinator.complete_grill_notes(
            task["id"], task["assigned_session"],
            {"needs_map": False, "covers": [], "rounds": GOOD_INTERVIEW["rounds"]})

    def test_after_three_misses_it_is_not_dispatched_again(self):
        """**連續 3 次沒被涵蓋 → 第 4 次不再派**。"""
        for _ in range(engine.GRILL_MAX_DISPATCHES):
            self._miss_once()
        task = self._grill_task()
        self.assertIsNone(task, "超過上限 → 不該再派訪談棒")
        rows = self.conn.execute(
            "SELECT detail FROM journal WHERE op = 'grill.interview_stalled'"
        ).fetchall()
        self.assertTrue(rows, "要留下「卡住了」的痕跡")
        detail = json.loads(rows[-1]["detail"])
        self.assertEqual(detail["requirement_id"], "R-001")
        self.assertEqual(detail["dispatches"], engine.GRILL_MAX_DISPATCHES)

    def test_the_stall_is_recorded_only_once(self):
        """**同一條需求不會每趟 tick 都寫一筆**。"""
        for _ in range(engine.GRILL_MAX_DISPATCHES):
            self._miss_once()
        for _ in range(3):
            self.coordinator.tick()
        n = self.conn.execute(
            "SELECT COUNT(*) AS n FROM journal"
            " WHERE op = 'grill.interview_stalled'").fetchone()["n"]
        self.assertEqual(n, 1, "卡住的紀錄只寫一次")

    def test_covering_a_requirement_resets_the_count(self):
        """**被涵蓋過 → 計數歸零**（不會被舊的失敗次數拖累）。"""
        # 先被派一次、再被涵蓋
        task = self._grill_task()
        self.coordinator.complete_grill_notes(
            task["id"], task["assigned_session"],
            {"needs_map": False, "covers": ["R-001"], "rounds": GOOD_INTERVIEW["rounds"]})
        row = self.conn.execute(
            "SELECT interview FROM requirements WHERE id = 'R-001'").fetchone()
        self.assertTrue((row["interview"] or "").strip())
        # 需求又變了 → 要重新訪談（清掉訪談紀錄 → 又是待訪談）
        with store.tx(self.conn):
            self.conn.execute("UPDATE requirements SET interview = ''")
        task = self._grill_task()
        self.assertIsNotNone(task,
                             "被涵蓋過的需求要重新訪談時，計數應該歸零 → 照樣派")

    def test_the_human_can_still_supply_the_interview(self):
        """**人的出口**：停下來之後，用 `--interview-file` 補上 → 可以被確認。"""
        import argparse
        import contextlib
        import io

        import fbf

        for _ in range(engine.GRILL_MAX_DISPATCHES):
            self._miss_once()
        self.assertIsNone(self._grill_task(), "超過上限 → 不該再派")
        # **人手动補訪談紀錄** → 需求不再卡住 → 可以被確認。
        path = write_interview_file(self.tmp, "iv-stalled.json")
        args = argparse.Namespace(project=self.tmp, id="R-001", text="",
                                  criterion="", confirmed_by="human",
                                  supersedes=[], version=1, premortem=[],
                                  interview_file=path)
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            code = fbf.cmd_requirement_confirm(args)
        self.assertEqual(code, 0, out.getvalue())
        row = self.conn.execute(
            "SELECT confirmed_at FROM requirements WHERE id = 'R-001'").fetchone()
        self.assertIsNotNone(row["confirmed_at"], "補上訪談紀錄 → 需求可被確認")

    def test_the_stalled_requirement_is_visible_to_the_human(self):
        """**人要看得到**（fbflow_status 與 CLI engine status 都列得出來）。"""
        for _ in range(engine.GRILL_MAX_DISPATCHES):
            self._miss_once()
        self.coordinator.tick()
        stalled = self.coordinator.interview_stalled_requirements()
        self.assertTrue(stalled, "卡住的需求要列得出來")
        self.assertEqual(stalled[0]["requirement_id"], "R-001")
        self.assertEqual(stalled[0]["dispatches"], engine.GRILL_MAX_DISPATCHES)
        self.assertIn("interview-file", stalled[0]["hint"])

    def test_the_prompt_names_the_target_requirement(self):
        """**提示詞要明講這一棒要訪談哪條、要涵蓋它**（減少白跑）。"""
        task = self._grill_task()
        self.assertIsNotNone(task)
        payload = self.conn.execute(
            "SELECT payload FROM outbox WHERE task_id = ?",
            (task["id"],)).fetchone()["payload"]
        self.assertIn("R-001", payload)
        self.assertIn("這一棒就是為了訪談 R-001", payload)
        self.assertIn("放進 `covers`", payload)


class CliProject(unittest.TestCase):
    """一個暫存專案（給 CLI 用）＋ 呼叫 `fbf` 的指令。"""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="fbf-grill-cli-")
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.conn = store.connect(self.tmp)
        store.init_db(self.conn)
        self.addCleanup(self.conn.close)

    def _seed(self, requirement_id="R-777", confirmed=False, interview=None,
              premortem=None):
        with store.tx(self.conn):
            self.conn.execute(
                "INSERT INTO requirements(id,text,success_criterion,confirmed_at,"
                " premortem,interview,created_at,draft_version)"
                " VALUES(?,?,?,?,?,?,?,1)",
                (requirement_id, "做東西", "做出來",
                 store.now() if confirmed else None,
                 json.dumps(premortem if premortem is not None else GOOD_PREMORTEM,
                            ensure_ascii=False),
                 json.dumps(interview, ensure_ascii=False) if interview else "",
                 store.now()))

    def _write_interview(self, payload, name="interview.json"):
        path = os.path.join(self.tmp, name)
        with open(path, "w", encoding="utf-8") as fh:
            if isinstance(payload, str):
                fh.write(payload)
            else:
                json.dump(payload, fh, ensure_ascii=False)
        return path

    def _run(self, func, **kwargs):
        import argparse
        import contextlib
        import io

        fields = {"project": self.tmp, "id": "", "text": "", "criterion": "",
                  "confirmed_by": "human", "supersedes": [], "version": 1,
                  "premortem": [], "interview_file": ""}
        fields.update(kwargs)
        args = argparse.Namespace(**fields)
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            code = func(args)
        text = out.getvalue().strip()
        try:
            payload = json.loads(text)
        except ValueError:
            payload = {"raw": text}
        return code, payload


class TestConfirmGate(CliProject):
    """**確認硬門檻**：需求沒有訪談紀錄 → 不准被確認。"""

    def _confirm(self):
        import fbf
        return self._run(fbf.cmd_requirement_confirm, id="R-777")

    def test_a_requirement_without_an_interview_cannot_be_confirmed(self):
        self._seed(interview=None)
        code, payload = self._confirm()
        self.assertNotEqual(code, 0, payload)
        self.assertEqual(payload.get("code"), workflow.GAP_GRILL_INTERVIEW_MISSING)
        row = self.conn.execute(
            "SELECT confirmed_at FROM requirements WHERE id = 'R-777'").fetchone()
        self.assertIsNone(row["confirmed_at"], "被擋的需求不該被標成已確認")

    def test_an_interview_file_allows_confirmation(self):
        """**人自己寫的訪談紀錄也算數**（CLI 是人的通道）。"""
        self._seed(interview=None)
        path = self._write_interview(CLI_INTERVIEW)
        code, payload = self._run(
            __import__("fbf").cmd_requirement_confirm,
            id="R-777", interview_file=path)
        self.assertEqual(code, 0, payload)
        row = self.conn.execute(
            "SELECT confirmed_at, interview FROM requirements WHERE id = 'R-777'"
        ).fetchone()
        self.assertIsNotNone(row["confirmed_at"])
        self.assertEqual(json.loads(row["interview"])["rounds"][0]["questions"][0]["id"],
                         "Q1")

    def test_a_confirmed_requirement_is_not_retroactively_blocked(self):
        """**既有已確認的需求不追溯**（升版不能擋掉既有流程）。"""
        self._seed(confirmed=True, interview=None)
        code, payload = self._confirm()
        self.assertEqual(code, 0, payload)

    def test_a_broken_interview_file_is_refused(self):
        self._seed(interview=None)
        path = self._write_interview("{不是 JSON")
        code, payload = self._run(
            __import__("fbf").cmd_requirement_confirm,
            id="R-777", interview_file=path)
        self.assertNotEqual(code, 0, payload)
        self.assertEqual(payload.get("code"), workflow.GAP_GRILL_SHAPE_INVALID)

    def test_an_invalid_interview_shape_is_refused(self):
        self._seed(interview=None)
        path = self._write_interview(
            {"needs_map": False, "covers": [], "rounds": [{"questions": [{"id": "Q1", "kind": "decision", "question_kind": "preference", "question": "問什麼", "blocked_by": [], "recommendation": "邏輯層"}],
                         "open": [], "assumptions": []}]})
        code, payload = self._run(
            __import__("fbf").cmd_requirement_confirm,
            id="R-777", interview_file=path)
        self.assertNotEqual(code, 0, payload)
        self.assertEqual(payload.get("code"), workflow.GAP_GRILL_QUESTION_UNANSWERED)


class TestInterviewIsVisible(MCPHarness):
    """**人看得到**：訪談紀錄不能只有引擎看得到。"""

    def setUp(self):
        super().setUp()
        self.register(PLANNER, "PLANNER", "P1")
        with store.tx(self.conn):
            self.conn.execute(
                "UPDATE requirements SET interview = ? WHERE id = 'R-001'",
                (json.dumps(GOOD_INTERVIEW, ensure_ascii=False),))

    def test_fbflow_read_returns_the_interview(self):
        """**`fbflow_read` 要帶得出訪談紀錄**（連解析好的版本）。"""
        result = self.call("fbflow_read",
                           {"target_kind": "requirement", "target_id": "R-001"})
        self.assertTrue(result["ok"], result)
        data = result["data"]
        self.assertEqual(
            data["interview"]["rounds"][0]["questions"][0]["answer"], "邏輯層就好")
        self.assertEqual(data["interview_summary"]["questions"], 1)

    def test_fbflow_status_carries_the_interview(self):
        """**`fbflow_status` 的欄位白名單要算進 interview**。"""
        result = self.call("fbflow_status", {})
        self.assertTrue(result["ok"], result)
        confirmed = result["data"]["confirmed_requirements"]
        self.assertTrue(confirmed)
        self.assertTrue((confirmed[0].get("interview") or "").strip(),
                        "訪談紀錄不能變成只有引擎看得到")


class TestInterviewIsVisibleOnCli(CliProject):
    """**CLI 也要看得到**：摘要＋全文。"""

    def test_the_cli_confirm_output_has_an_interview_summary(self):
        """**確認的輸出要帶摘要**——人一眼看得出問了什麼、答了什麼。"""
        import fbf
        self._seed(interview=CLI_INTERVIEW)
        code, payload = self._run(fbf.cmd_requirement_confirm, id="R-777")
        self.assertEqual(code, 0, payload)
        summary = payload["interview_summary"]
        self.assertEqual(summary["questions"], 1)
        self.assertEqual(summary["items"][0]["question"], "這個需求要驗到哪一層？")
        self.assertEqual(summary["items"][0]["answer"], "邏輯層就好")

    def test_the_summary_truncates_to_eighty_characters(self):
        import fbf
        long_question = "問" * 200
        interview = {"needs_map": False, "covers": ["R-777"], "rounds": [{"questions": [
            {"id": "Q1", "kind": "decision", "question_kind": "preference", "question": long_question, "blocked_by": [], "recommendation": "邏輯層", "answer": "答" * 200}],
            "open": [], "assumptions": []}]}
        self._seed(interview=interview)
        code, payload = self._run(fbf.cmd_requirement_confirm, id="R-777")
        self.assertEqual(code, 0, payload)
        summary = payload["interview_summary"]
        self.assertEqual(len(summary["items"][0]["question"]),
                         workflow.INTERVIEW_SUMMARY_LIMIT)
        self.assertTrue(summary["truncated"])

    def test_the_cli_confirm_output_lists_the_echoes(self):
        """**不誠實訊號要讓人看得到**（只提示、不阻擋）。"""
        import fbf
        interview = {"needs_map": False, "covers": ["R-777"], "rounds": [{"questions": [
            {"id": "Q1", "kind": "decision", "question_kind": "preference", "question": "要驗哪一層？", "blocked_by": [], "recommendation": "邏輯層",
             "answer": "邏輯層"}], "open": [], "assumptions": []}]}
        self._seed(interview=interview)
        code, payload = self._run(fbf.cmd_requirement_confirm, id="R-777")
        self.assertEqual(code, 0, "不誠實訊號不阻擋：%s" % payload)
        self.assertEqual(payload["answer_echoes_recommendation"][0]["question_id"],
                         "Q1")

    def test_the_cli_covers_lets_other_requirements_skip_the_file(self):
        """**CLI 帶 `covers`** → 被 covers 的需求之後**不用再給** `--interview-file`。"""
        import fbf
        self._seed("R-777", interview=None)
        self._seed("R-778", interview=None)
        interview = {"needs_map": False, "covers": ["R-778"], "rounds": CLI_INTERVIEW["rounds"]}
        path = self._write_interview(interview)
        # 先用這份訪談紀錄確認 R-777
        code, payload = self._run(
            fbf.cmd_requirement_confirm, id="R-777", interview_file=path)
        self.assertEqual(code, 0, payload)
        # **R-778 被 covers 了** → 它現在也有訪談紀錄 → 不給檔案也能被確認
        row = self.conn.execute(
            "SELECT interview FROM requirements WHERE id = 'R-778'").fetchone()
        self.assertTrue((row["interview"] or "").strip(),
                        "被 covers 的需求應該拿到訪談紀錄")
        code, payload = self._run(fbf.cmd_requirement_confirm, id="R-778")
        self.assertEqual(code, 0, payload)
        confirmed = self.conn.execute(
            "SELECT confirmed_at FROM requirements WHERE id = 'R-778'").fetchone()
        self.assertIsNotNone(confirmed["confirmed_at"])

    def test_the_cli_refuses_an_unknown_cover(self):
        """**`covers` 裡有不存在的需求 → 擋下來**（不要靜默寫壞的紀錄）。"""
        import fbf
        self._seed(interview=None)
        interview = {"needs_map": False, "covers": ["R-999"], "rounds": CLI_INTERVIEW["rounds"]}
        path = self._write_interview(interview)
        code, payload = self._run(
            fbf.cmd_requirement_confirm, id="R-777", interview_file=path)
        self.assertNotEqual(code, 0, payload)
        self.assertEqual(payload.get("code"), workflow.GAP_GRILL_COVER_UNKNOWN)

    def test_the_cli_interview_command_shows_the_unresolved_items(self):
        """**未決項要人看得到**（人才能判斷「夠不夠」）。"""
        import fbf
        interview = {"needs_map": False, "covers": ["R-777"], "rounds": [{
            "questions": [{"id": "Q1", "kind": "decision", "question_kind": "preference", "question": "問什麼", "blocked_by": [], "recommendation": "邏輯層", "answer": "答什麼"}],
            "open": ["還沒問完的"], "assumptions": ["我猜使用者要這個"]}]}
        self._seed(interview=interview)
        code, payload = self._run(fbf.cmd_requirement_interview, id="R-777")
        self.assertEqual(code, 0, payload)
        unresolved = payload["interview_summary"]["unresolved"]
        self.assertEqual(unresolved["count"], 2)
        self.assertEqual(unresolved["items"][0]["open"], ["還沒問完的"])

    def test_the_cli_confirm_output_shows_the_unresolved_items(self):
        """**確認的輸出也要帶未決項**（人確認之前就看得到）。"""
        import fbf
        interview = {"needs_map": False, "covers": ["R-777"], "rounds": [{
            "questions": [{"id": "Q1", "kind": "decision", "question_kind": "preference", "question": "問什麼", "blocked_by": [], "recommendation": "邏輯層", "answer": "答什麼"}],
            "open": ["還沒問完的"], "assumptions": []}]}
        self._seed(interview=interview)
        code, payload = self._run(fbf.cmd_requirement_confirm, id="R-777")
        self.assertEqual(code, 0, payload)
        self.assertEqual(payload["interview_summary"]["unresolved"]["count"], 1)

    def test_the_cli_interview_command_prints_the_full_record(self):
        """**唯讀指令**：印出訪談紀錄全文（人得能逐字核對）。"""
        import fbf
        self._seed(interview=CLI_INTERVIEW)
        code, payload = self._run(fbf.cmd_requirement_interview, id="R-777")
        self.assertEqual(code, 0, payload)
        self.assertEqual(payload["interview"]["rounds"][0]["questions"][0]["id"], "Q1")
        self.assertEqual(payload["interview_summary"]["questions"], 1)

    def test_the_cli_interview_command_changes_nothing(self):
        """**純唯讀**——不動正本。"""
        import fbf
        self._seed(interview=CLI_INTERVIEW)
        before = dict(self.conn.execute(
            "SELECT * FROM requirements WHERE id = 'R-777'").fetchone())
        journal_before = self.conn.execute(
            "SELECT COUNT(*) AS n FROM journal").fetchone()["n"]
        code, _ = self._run(fbf.cmd_requirement_interview, id="R-777")
        self.assertEqual(code, 0)
        after = dict(self.conn.execute(
            "SELECT * FROM requirements WHERE id = 'R-777'").fetchone())
        journal_after = self.conn.execute(
            "SELECT COUNT(*) AS n FROM journal").fetchone()["n"]
        self.assertEqual(before, after, "唯讀指令不該改需求")
        self.assertEqual(journal_before, journal_after, "唯讀指令不該寫 journal")

    def test_the_cli_interview_command_reports_a_missing_requirement(self):
        import fbf
        code, payload = self._run(fbf.cmd_requirement_interview, id="R-999")
        self.assertNotEqual(code, 0)
        self.assertEqual(payload.get("code"), "requirement.missing")


class TestPrompt(unittest.TestCase):
    """**提示詞**：把「誰負責什麼」講清楚。"""

    def _prompt(self):
        return prompts.render_grill_prompt("T-000001", "")

    def test_the_grill_prompt_says_answers_are_verbatim(self):
        """**`answer` 要逐字引用使用者回話**（人才能逐字核對）。"""
        self.assertIn("逐字", self._prompt())

    def test_the_grill_prompt_tells_planner_to_show_the_summary(self):
        """**交件後要把摘要寫給使用者看**（人的判斷要真的插在流程裡）。"""
        prompt = self._prompt()
        self.assertIn("摘要寫給使用者看", prompt)
        self.assertIn("requirement interview", prompt)

    def test_there_is_no_quantity_threshold(self):
        """**引擎管下限，模型管上限**——沒有「至少 N 題／N 字／N 輪」的門檻。

        這種門檻等於**引擎在管上限**（規定訪談要多少才准收尾）→
        與 2026-12-29 使用者的定調衝突。
        """
        gaps, _ = workflow.check_interview(
            {"needs_map": False, "covers": [], "rounds": [{"questions": [{"id": "Q1", "kind": "decision", "question_kind": "preference", "question": "好？", "blocked_by": [],
                                                      "recommendation": "好", "answer": "好"}],
                                       "open": [], "assumptions": []}]})
        self.assertEqual(gaps, [], "一題、答案兩個字 → 照樣通過（引擎不管上限）")

    def test_the_prompt_says_engine_guards_the_floor(self):
        """**提示詞要把上下限講給 PLANNER 聽**。"""
        prompt = self._prompt()
        self.assertIn("下限由引擎守", prompt)
        self.assertIn("上限是你的責任", prompt)

    def test_the_grill_prompt_says_the_engine_cannot_judge(self):
        """**引擎沒有智能**——不要讓人誤以為引擎會判斷訪談品質。"""
        prompt = self._prompt()
        self.assertIn("引擎管下限，模型管上限", prompt)
        self.assertIn("它不會替你決定「夠了」", prompt)

    def test_the_grill_prompt_says_the_end_is_the_planners_call(self):
        """**訪談結束由 PLANNER 判斷**（2026-12-29 使用者指示）。"""
        prompt = self._prompt()
        self.assertIn("訪談結束由你判斷", prompt)

    def test_the_grill_prompt_says_unresolved_items_do_not_block(self):
        """**未決項不擋收尾，但人會看到**。"""
        prompt = self._prompt()
        self.assertIn("不會擋你收尾", prompt)
        self.assertIn("人會在確認需求之前看到", prompt)

    def test_the_startup_is_now_four_stages(self):
        """**三段 → 四段**（DEC-061 加了「設計決策回報」那一關）。"""
        prompt = self._prompt()
        self.assertIn("共 4 段", prompt)
        self.assertIn("四段說明", prompt)
        self.assertNotIn("共 3 段", prompt)
        self.assertNotIn("三段說明", prompt)

    def test_the_startup_explanation_has_the_new_order(self):
        """**順序**：席位 → 訪談 → 設計決策回報 → 人確認 → 拆單。"""
        prompt = self._prompt()
        self.assertLess(prompt.index("段 2"), prompt.index("段 3"))
        self.assertLess(prompt.index("段 3"), prompt.index("段 4"))
        self.assertIn("設計決策回報", prompt)

    def test_the_decompose_prompt_calls_itself_the_fourth_stage(self):
        decompose = prompts.render_decompose_prompt("T-000001", "")
        self.assertIn("四段啟動的第 4 段", decompose)
        self.assertNotIn("三段啟動", decompose)

    def test_the_stale_three_stage_wording_is_gone(self):
        """**「三段」不能還留在啟動階段的說明裡**（2026-12-29 指示第 9 點）。

        剩下的「三段」只有兩種意思：角色接力（PLANNER／THINKER／WORKER）
        與設計決策的「每項寫三段」——那兩處不是啟動階段。
        """
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        paths = [os.path.join(root, "fbf.py")]
        paths += sorted(glob.glob(os.path.join(root, "fbf_engine", "*.py")))
        stale = []
        for path in paths:
            with open(path, encoding="utf-8") as handle:
                for number, line in enumerate(handle, 1):
                    if "三段" not in line:
                        continue
                    if ("三段接力" in line or "寫三段" in line
                            or "每項寫三段" in line):
                        continue
                    stale.append("%s:%d" % (os.path.basename(path), number))
        self.assertEqual(stale, [],
                         "啟動階段的說明不該還寫「三段」：%s" % stale)

    def test_the_grill_prompt_carries_the_contract(self):
        prompt = self._prompt()
        self.assertIn("fbflow_grill_notes_complete", prompt)
        self.assertIn(workflow.INTERVIEW_CONTRACT["standard"], prompt)

    def test_the_grill_prompt_does_not_say_one_question_at_a_time(self):
        """**多輪 frontier 設計**——不是「一次只問一題」。"""
        self.assertNotIn("一次只問一題", self._prompt())

    def test_the_method_notes_say_the_same_thing(self):
        notes = " ".join(prompts.METHOD_NOTES[workflow.STAGE_GRILL])
        self.assertIn("逐字", notes)
        self.assertIn("引擎管下限，模型管上限", notes)

    def test_the_role_rules_say_the_same_thing(self):
        rules = " ".join(prompts.ROLE_RULES["PLANNER"])
        self.assertIn("逐字", rules)
        self.assertIn("引擎管下限，模型管上限", rules)


if __name__ == "__main__":
    unittest.main()
