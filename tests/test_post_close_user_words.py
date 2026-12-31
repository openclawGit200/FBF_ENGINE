"""**7.3 原話與生成分開記、空答案區分**（2026-12-31 完整規劃 7.3a／7.3b）。

**這組測試守什麼**：復盤要能回答「這句是人說的，還是代理自己生成的？」。

所以每條建議的 `user_words` 存**使用者對這條的原話**（例如「同意」），
不是把建議全文貼進去冒充原話；事後查得出哪句是人說的。

另一半是**空答案要分得出來**：
- 某類沒有建議，而且**沒有**宣告「使用者明確不要」 → 退件
  （分得出「使用者不要」與「規劃者根本沒問」）。
- 三類全部宣告不要 → **通過**（使用者說全不要就是可以全不要）。
- 使用者**否決**的建議要留痕（`status='rejected'`），防下一輪重提。
"""
from __future__ import annotations

import shutil
import tempfile
import unittest

from fbf_engine import engine, project, store, workflow


class PostCloseUserWordsTest(unittest.TestCase):
    """原話落表、否決留痕、空答案區分。"""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="fbf-pcr-words-")
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.coordinator = engine.Coordinator(self.tmp)
        self.addCleanup(self.coordinator.close)
        self.conn = self.coordinator.conn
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

    def test_user_words_stored_in_all_three_tables(self):
        """三張表的原話都要落表。"""
        result = self._answer({
            workflow.PCR_MCP: [{"target": "t", "suggestion": "改成這樣",
                                "evidence_refs": ["E1"], "user_words": "同意"}],
            workflow.PCR_SKILL: [{"skill": "sk", "target": "t", "suggestion": "skill 改這樣",
                                  "evidence_refs": ["E1"], "user_words": "同意技能" }],
            workflow.PCR_NEW_SKILL: [{"name": "n", "purpose": "p", "source": "s",
                                      "evidence_refs": ["E1"], "user_words": "同意新增"}],
        })
        self.assertTrue(result.get("ok"), "回報失敗：%s" % result)
        expected = {
            # 新技能需求沒有 `suggestion` 欄位——它記的是 `name`（需求名稱）。
            "engine_improvements": ("suggestion", "同意"),
            "skill_improvements": ("suggestion", "同意技能"),
            "new_skill_requests": ("name", "同意新增"),
        }
        for table, (column, words) in expected.items():
            row = self.conn.execute(
                "SELECT %s, user_words FROM %s" % (column, table)).fetchone()
            self.assertEqual(words, row["user_words"], "%s 的原話沒落表" % table)

    def test_suggestion_and_user_words_are_separate(self):
        """**原話不是建議全文**——兩者分開存，事後才查得出哪句是人說的。"""
        result = self._answer({
            workflow.PCR_MCP: [{"target": "t", "suggestion": "把派工提示詞加一段",
                                "evidence_refs": ["E1"], "user_words": "同意"}],
            "declined": [workflow.PCR_SKILL, workflow.PCR_NEW_SKILL],
        })
        self.assertTrue(result.get("ok"), "回報失敗：%s" % result)
        row = self.conn.execute(
            "SELECT suggestion, user_words FROM engine_improvements").fetchone()
        self.assertEqual("把派工提示詞加一段", row["suggestion"])
        self.assertEqual("同意", row["user_words"])
        self.assertNotEqual(row["suggestion"], row["user_words"])

    def test_rejected_suggestion_is_stored_as_rejected(self):
        """USER 否決的建議要留痕，狀態是 `rejected`（防下一輪重提）。"""
        result = self._answer({
            "rejected": [{"target": "engine.prompts", "suggestion": "不要加這段",
                          "reason": "USER 說已經有解法", "evidence_refs": ["E1"]}],
            "declined": list(workflow.PCR_ANSWERS),
        })
        self.assertTrue(result.get("ok"), "回報失敗：%s" % result)
        row = self.conn.execute(
            "SELECT status, suggestion, reason FROM engine_improvements").fetchone()
        self.assertEqual("rejected", row["status"])
        self.assertEqual("不要加這段", row["suggestion"])
        self.assertIn("已經有解法", row["reason"])

    def test_missing_declined_is_rejected(self):
        """某類沒有建議、又沒宣告不要 → 退件（分得出「不要」與「沒問」）。"""
        result = self._answer({
            workflow.PCR_MCP: [{"target": "t", "suggestion": "s",
                                "evidence_refs": ["E1"], "user_words": "同意"}],
        })
        self.assertFalse(result.get("ok"))
        self.assertEqual(workflow.GAP_POST_CLOSE_DECLINED_UNDECLARED, result["code"])
        count = self.conn.execute(
            "SELECT COUNT(*) AS n FROM engine_improvements").fetchone()["n"]
        self.assertEqual(0, count, "退件了卻還是寫進去了")

    def test_declining_all_three_passes(self):
        """三類全宣告不要 → 通過（使用者說全不要就是可以全不要）。"""
        result = self._answer({
            "declined": list(workflow.PCR_ANSWERS),
        })
        self.assertTrue(result.get("ok"), "回報失敗：%s" % result)
        for table in ("engine_improvements", "skill_improvements",
                      "new_skill_requests"):
            count = self.conn.execute(
                "SELECT COUNT(*) AS n FROM %s" % table).fetchone()["n"]
            self.assertEqual(0, count, "%s 不該有列" % table)
        row = self.conn.execute(
            "SELECT declined FROM post_close_reviews WHERE id = ?",
            (project.post_close_id(self.conn),)).fetchone()
        for key in workflow.PCR_ANSWERS:
            self.assertIn(key, row["declined"])

    def test_declined_is_persisted(self):
        """宣告不要的類別要存進正本（事後查得到使用者說過不要）。"""
        result = self._answer({
            "declined": list(workflow.PCR_ANSWERS),
        })
        self.assertTrue(result.get("ok"), "回報失敗：%s" % result)
        row = self.conn.execute(
            "SELECT declined FROM post_close_reviews WHERE id = ?",
            (project.post_close_id(self.conn),)).fetchone()
        self.assertTrue(row["declined"], "declined 沒存下來")


if __name__ == "__main__":
    unittest.main()
