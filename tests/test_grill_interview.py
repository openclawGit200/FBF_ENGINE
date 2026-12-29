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

import json
import os
import shutil
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from fbf_engine import engine, mcp_server, prompts, store, workflow  # noqa: E402
from tests.test_fbf_engine import Harness  # noqa: E402
from tests.test_mcp_server import MCPHarness, PLANNER  # noqa: E402

#: 一份**合法**的訪談紀錄（契約形狀）。
#: `covers`＝這一場訪談決定了哪幾條需求（**可以涵蓋多條**）。
GOOD_INTERVIEW = {
    "covers": ["R-001"],
    "rounds": [{
        "questions": [{"id": "Q1", "question": "這個需求要驗到哪一層？",
                       "recommendation": "邏輯層", "answer": "邏輯層就好"}],
        "open": [], "assumptions": [],
    }],
}
#: CLI 測試用（那邊的需求 id 是 `R-777`）。
CLI_INTERVIEW = {
    "covers": ["R-777"],
    "rounds": [{
        "questions": [{"id": "Q1", "question": "這個需求要驗到哪一層？",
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
        gaps, _ = workflow.check_interview({"covers": [], "rounds": []})
        self.assertIn(workflow.GAP_GRILL_SHAPE_INVALID, gaps)

    def test_a_round_without_questions_is_rejected(self):
        gaps, _ = workflow.check_interview(
            {"covers": [], "rounds": [{"questions": [], "open": [], "assumptions": []}]})
        self.assertIn(workflow.GAP_GRILL_NO_QUESTIONS, gaps)

    def test_a_question_without_an_answer_is_rejected(self):
        gaps, _ = workflow.check_interview(
            {"covers": [], "rounds": [{"questions": [{"id": "Q1", "question": "問什麼"}],
                         "open": [], "assumptions": []}]})
        self.assertIn(workflow.GAP_GRILL_QUESTION_UNANSWERED, gaps)

    def test_open_items_block_the_end(self):
        """**還有沒問完的點 → 不准收尾**（誠實寫下未決項）。"""
        gaps, _ = workflow.check_interview(
            {"covers": [], "rounds": [{"questions": [{"id": "Q1", "question": "問什麼",
                                       "answer": "答什麼"}],
                         "open": ["還沒問完的"], "assumptions": []}]})
        self.assertIn(workflow.GAP_GRILL_OPEN_QUESTIONS, gaps)

    def test_assumptions_block_the_end(self):
        """**把使用者沒講過的假設當成結論 → 不准收尾**。"""
        gaps, _ = workflow.check_interview(
            {"covers": [], "rounds": [{"questions": [{"id": "Q1", "question": "問什麼",
                                       "answer": "答什麼"}],
                         "open": [], "assumptions": ["我猜使用者要這個"]}]})
        self.assertIn(workflow.GAP_GRILL_ASSUMPTIONS_UNRESOLVED, gaps)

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
            {"covers": [], "rounds": [{"questions": [{"id": "Q1", "question": "問什麼"}],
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
                {"rounds": [{"questions": [{"id": "Q1", "question": "問什麼"}],
                            "open": [], "assumptions": []}]})
        row = self.conn.execute("SELECT status FROM tasks WHERE id = ?",
                                (task["id"],)).fetchone()
        self.assertEqual(row["status"], "open", "不合格的交件不能把棒子收掉")

    def test_an_echo_is_recorded_but_not_blocked(self):
        """**不誠實訊號只留痕、不阻擋**（使用者可能真的就是同意）。"""
        task = self._grill_task()
        interview = {"covers": ["R-001"], "rounds": [{"questions": [
            {"id": "Q1", "question": "要驗哪一層？", "recommendation": "邏輯層",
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
        interview = {"covers": [], "rounds": GOOD_INTERVIEW["rounds"]}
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
        interview = {"covers": ["R-001", "R-002", "R-003"],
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
        interview = {"covers": ["R-001", "R-002", "R-003"],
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
        interview = {"covers": covers, "rounds": GOOD_INTERVIEW["rounds"]}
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
        interview = {"covers": ["R-001", "R-002", "R-003"],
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
        interview = {"covers": [], "rounds": GOOD_INTERVIEW["rounds"]}
        self.coordinator.complete_grill_notes(
            task["id"], task["assigned_session"], interview)
        status = self.conn.execute("SELECT status FROM tasks WHERE id = ?",
                                   (task["id"],)).fetchone()["status"]
        self.assertEqual(status, "done", "空的 covers 應該照樣收件")

    def test_an_unknown_cover_is_refused(self):
        """**`covers` 裡有不存在的需求 → 退件**（內容類）。"""
        task = self._grill_task()
        interview = {"covers": ["R-001", "R-999"],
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

    def test_a_target_that_is_not_covered_is_refused(self):
        """**被派去訪談的那條卻沒被涵蓋 → 退件**（不會無限重派）。"""
        task = self._grill_task()
        interview = {"covers": [], "rounds": GOOD_INTERVIEW["rounds"]}
        with self.assertRaises(ValueError) as caught:
            self.coordinator.complete_grill_notes(
                task["id"], task["assigned_session"], interview)
        self.assertIn("R-001", str(caught.exception))
        gaps = self.conn.execute(
            "SELECT gaps FROM decisions WHERE action = 'rejected'").fetchall()
        self.assertTrue(gaps)
        self.assertIn(workflow.GAP_GRILL_TARGET_NOT_COVERED,
                      json.loads(gaps[-1]["gaps"]))

    def test_too_many_rejections_stop_and_wait_for_a_human(self):
        """**退件太多次 → 收掉那一棒、停等人**（不會無限重派）。"""
        task = self._grill_task()
        for _ in range(engine.MAX_STAGE_REJECTIONS + 1):
            with self.assertRaises(ValueError):
                self.coordinator.complete_grill_notes(
                    task["id"], task["assigned_session"],
                    {"covers": ["R-999"], "rounds": GOOD_INTERVIEW["rounds"]})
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
            {"covers": [], "rounds": GOOD_INTERVIEW["rounds"]})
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
        """**分工那句話**要寫在 spec：引擎只守程序完整性。"""
        spec = self._spec()
        self.assertIn("程序完整性", spec)
        self.assertIn("判斷不了", spec)

    def test_the_spec_says_one_interview_can_cover_many_requirements(self):
        spec = self._spec()
        self.assertIn("可以涵蓋多條需求", spec)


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
            {"covers": [], "rounds": [{"questions": [{"id": "Q1", "question": "問什麼"}],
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
        interview = {"covers": ["R-777"], "rounds": [{"questions": [
            {"id": "Q1", "question": long_question, "answer": "答" * 200}],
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
        interview = {"covers": ["R-777"], "rounds": [{"questions": [
            {"id": "Q1", "question": "要驗哪一層？", "recommendation": "邏輯層",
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
        interview = {"covers": ["R-778"], "rounds": CLI_INTERVIEW["rounds"]}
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
        interview = {"covers": ["R-999"], "rounds": CLI_INTERVIEW["rounds"]}
        path = self._write_interview(interview)
        code, payload = self._run(
            fbf.cmd_requirement_confirm, id="R-777", interview_file=path)
        self.assertNotEqual(code, 0, payload)
        self.assertEqual(payload.get("code"), workflow.GAP_GRILL_COVER_UNKNOWN)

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

    def test_the_grill_prompt_says_the_engine_cannot_judge(self):
        """**引擎沒有智能**——不要讓人誤以為引擎會判斷訪談品質。"""
        prompt = self._prompt()
        self.assertIn("程序完整性", prompt)
        self.assertIn("判不了訪談的品質", prompt)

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
        self.assertIn("程序完整性", notes)

    def test_the_role_rules_say_the_same_thing(self):
        rules = " ".join(prompts.ROLE_RULES["PLANNER"])
        self.assertIn("逐字", rules)
        self.assertIn("引擎判不了", rules)


if __name__ == "__main__":
    unittest.main()
