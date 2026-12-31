"""**6.3 證據引用守衛**（2026-12-31 完整規劃 6.3a）。

**這組測試守什麼**：結案後的建議如果可以隨便寫，復盤就只是憑印象。
所以每條建議**必須引用本輪證據包裡存在的編號**——沒有證據的建議退件。

**唯一的例外**：使用者原話直接提出的建議可以免引用，
但要填 `["user"]` 且 `user_words` 有使用者的原話（事後查得出哪句是人說的）。
"""
import shutil
import tempfile
import unittest

from fbf_engine import engine, project, store, workflow


class EvidenceRefGuard(unittest.TestCase):
    """守衛本體（`workflow.check_post_close_answers`）。"""

    def test_no_refs_and_no_user_words_is_rejected(self):
        """沒引用、也沒有使用者原話 → 退件。"""
        gaps = workflow.check_post_close_answers(
            {"mcp_improvements": [{"target": "t", "suggestion": "s"}]},
            ["E1", "E2"])
        self.assertIn(workflow.GAP_POST_CLOSE_EVIDENCE_REF_MISSING, gaps)

    def test_valid_ref_passes(self):
        """引用存在的編號 → 通過。"""
        gaps = workflow.check_post_close_answers(
            {"mcp_improvements": [{"target": "t", "suggestion": "s",
                                   "evidence_refs": ["E1"]}]}, ["E1", "E2"])
        self.assertNotIn(workflow.GAP_POST_CLOSE_EVIDENCE_REF_MISSING, gaps)

    def test_unknown_ref_is_rejected(self):
        """引用不存在的編號 → 退件。"""
        gaps = workflow.check_post_close_answers(
            {"mcp_improvements": [{"target": "t", "suggestion": "s",
                                   "evidence_refs": ["E99"]}]}, ["E1", "E2"])
        self.assertIn(workflow.GAP_POST_CLOSE_EVIDENCE_REF_MISSING, gaps)

    def test_user_ref_with_user_words_passes(self):
        """使用者原話直接提出的可免引用，但要有原話。"""
        gaps = workflow.check_post_close_answers(
            {"mcp_improvements": [{"target": "t", "suggestion": "s",
                                   "evidence_refs": ["user"],
                                   "user_words": "我希望改成這樣"}]},
            ["E1"])
        self.assertNotIn(workflow.GAP_POST_CLOSE_EVIDENCE_REF_MISSING, gaps)

    def test_user_ref_without_user_words_is_rejected(self):
        """填了 ["user"] 卻沒有使用者原話 → 退件。"""
        gaps = workflow.check_post_close_answers(
            {"mcp_improvements": [{"target": "t", "suggestion": "s",
                                   "evidence_refs": ["user"]}]}, ["E1"])
        self.assertIn(workflow.GAP_POST_CLOSE_EVIDENCE_REF_MISSING, gaps)

    def test_user_words_alone_is_rejected(self):
        """**只有原話、沒有 evidence_refs 也要退件**。

        「免引用」是免掉指向**證據編號**，不是免掉整個欄位——
        免掉整個欄位就分不出「這條有證據」與「這條沒證據」。
        """
        gaps = workflow.check_post_close_answers(
            {"mcp_improvements": [{"target": "t", "suggestion": "s",
                                   "user_words": "我希望改成這樣"}]}, ["E1"])
        self.assertIn(workflow.GAP_POST_CLOSE_EVIDENCE_REF_MISSING, gaps)

    def test_illegal_declined_value_is_rejected(self):
        """`declined` 的元素只能是那三個合法值。"""
        gaps = workflow.check_post_close_answers(
            {"declined": ["mcp_improvements", "skill_improvements",
                          "new_skill", "亂加的"]}, ["E1"])
        self.assertIn(workflow.GAP_POST_CLOSE_DECLINED_UNDECLARED, gaps)

    def test_details_name_the_suggestion_and_the_ref(self):
        """退件說明要**指名哪條建議、哪個編號不存在**。"""
        details = workflow.explain_post_close_gaps(
            {"mcp_improvements": [{"target": "t", "suggestion": "s",
                                   "evidence_refs": ["E99"]}]}, ["E1"])
        self.assertTrue(details)
        self.assertIn("E99", details[0]["problem"])
        self.assertIn("mcp_improvements[0]", details[0]["field"])

    def test_all_three_kinds_are_checked(self):
        """三類建議都要查引用。"""
        for key in workflow.PCR_ANSWERS:
            payload = {key: [{"suggestion": "s"}]}
            gaps = workflow.check_post_close_answers(payload, ["E1"])
            self.assertIn(workflow.GAP_POST_CLOSE_EVIDENCE_REF_MISSING, gaps, key)

    def test_declined_undeclared_is_rejected(self):
        """某類沒建議又沒宣告不要 → 退件。"""
        gaps = workflow.check_post_close_answers(
            {"mcp_improvements": [{"suggestion": "s", "evidence_refs": ["E1"]}],
             "declined": ["skill_improvements", "new_skill"]}, ["E1"])
        self.assertNotIn(workflow.GAP_POST_CLOSE_DECLINED_UNDECLARED, gaps)

    def test_missing_declined_is_rejected(self):
        """沒宣告不要 → 退件（分得出「不要」與「沒問」）。"""
        gaps = workflow.check_post_close_answers(
            {"mcp_improvements": [{"suggestion": "s", "evidence_refs": ["E1"]}]},
            ["E1"])
        self.assertIn(workflow.GAP_POST_CLOSE_DECLINED_UNDECLARED, gaps)


class EvidenceRefGuardInEngine(unittest.TestCase):
    """守衛接在引擎上（交件真的會被退、真的會落表）。"""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="fbf-evi-ref-")
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.coordinator = engine.Coordinator(self.tmp)
        self.addCleanup(self.coordinator.close)
        self.conn = self.coordinator.conn
        self.code = project.current_code(self.conn)
        self._seed_review()

    def _seed_review(self):
        """造一筆「已問、證據包已存」的復盤單。"""
        with store.tx(self.conn):
            self.conn.execute(
                "INSERT INTO post_close_reviews(id,state,version,answers,evidence_pack,"
                " created_at,updated_at) VALUES(?,?,1,'{}',?,?,?)",
                (project.post_close_id(self.conn), workflow.PCR_ASKED,
                 '{"project_code":"X","items":[{"id":"E1"},{"id":"E2"}]}',
                 store.now(), store.now()))
            self.conn.execute(
                "INSERT INTO tasks(id, work_id, issue_id, milestone_id, project_review_id,"
                " post_close_id, stage, assigned_session, assigned_role, status,"
                " created_at, updated_at)"
                " VALUES('T-001',NULL,NULL,NULL,NULL,?,?,?,?, 'open', ?, ?)",
                (project.post_close_id(self.conn), workflow.STAGE_POST_CLOSE,
                 "ses_planner", "PLANNER", store.now(), store.now()))

    def _answer(self, answers):
        version = self.conn.execute(
            "SELECT version FROM post_close_reviews WHERE id = ?",
            (project.post_close_id(self.conn),)).fetchone()["version"]
        return self.coordinator.apply_post_close(
            "T-001", int(version), "ses_planner", answers)

    def test_missing_ref_is_rejected_by_engine(self):
        """沒引用 → 引擎退件（`post_close.evidence_ref_missing`）。"""
        result = self._answer({
            "mcp_improvements": [{"target": "t", "suggestion": "s"}],
            "declined": ["skill_improvements", "new_skill"],
        })
        self.assertFalse(result.get("ok"))
        self.assertEqual(workflow.GAP_POST_CLOSE_EVIDENCE_REF_MISSING, result["code"])
        count = self.conn.execute(
            "SELECT COUNT(*) AS n FROM engine_improvements").fetchone()["n"]
        self.assertEqual(0, count, "退件了卻還是寫進去了")

    def test_valid_ref_is_stored_with_refs_and_words(self):
        """引用合法 → 落表，且 evidence_refs 與 user_words 都有存。"""
        result = self._answer({
            "mcp_improvements": [{"target": "t", "suggestion": "s",
                                   "evidence_refs": ["E1"], "user_words": "同意"}],
            "declined": ["skill_improvements", "new_skill"],
        })
        self.assertTrue(result.get("ok"), "回報失敗：%s" % result)
        row = self.conn.execute(
            "SELECT evidence_refs, user_words, review_id FROM engine_improvements"
        ).fetchone()
        self.assertIn("E1", row["evidence_refs"])
        self.assertEqual("同意", row["user_words"])
        # **7.1a**：review_id 用專案代碼（跟結案判定棒一致）。
        self.assertEqual(self.code, row["review_id"])

    def test_declined_is_stored(self):
        """宣告不要的類別要記下來（分得出「不要」與「沒問」）。"""
        result = self._answer({
            "declined": ["mcp_improvements", "skill_improvements", "new_skill"],
        })
        self.assertTrue(result.get("ok"), "回報失敗：%s" % result)
        row = self.conn.execute(
            "SELECT declined FROM post_close_reviews WHERE id = ?",
            (project.post_close_id(self.conn),)).fetchone()
        self.assertIn("new_skill", row["declined"])

    def test_rejected_suggestions_are_stored_as_rejected(self):
        """USER 否決的建議要留痕（防下一輪重提）。"""
        result = self._answer({
            "rejected": [{"target": "t", "suggestion": "不要這個", "reason": "USER 說不需要",
                          "evidence_refs": ["E1"]}],
            "declined": ["mcp_improvements", "skill_improvements", "new_skill"],
        })
        self.assertTrue(result.get("ok"), "回報失敗：%s" % result)
        row = self.conn.execute(
            "SELECT status, suggestion FROM engine_improvements").fetchone()
        self.assertEqual("rejected", row["status"])
        self.assertEqual("不要這個", row["suggestion"])


if __name__ == "__main__":
    unittest.main()
