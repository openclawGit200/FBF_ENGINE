"""**7.1 結案後三表寫入輪次統一**（2026-12-31 完整規劃 7.1a）。

**這組測試守什麼**：結案判定棒寫進 `engine_improvements` 的 `review_id` 用的是
**專案代碼**，結案後那棒如果用**詢問代碼**，兩批編號就永遠對不上——
「這輪有哪些建議」查不出來，歷輪清單（E16）也就拼不起來。

所以規定寫死：**結案後三張建議表的 `review_id` 一律用專案代碼**，
既有舊資料不回填（不追溯）。

**這個檔守三件事**：
1. 三張表（引擎改善／技能改善／新技能需求）寫進去的 `review_id` 都是專案代碼。
2. `review_id` **不是**詢問代碼（`post_close_id`）——這是這個改動的全部重點。
3. 使用者否決的建議也走同一個 `review_id`（否決紀錄也要能被查到）。
"""
from __future__ import annotations

import shutil
import tempfile
import unittest

from fbf_engine import engine, project, store, workflow


class PostCloseRoundIdTest(unittest.TestCase):
    """結案後三表寫入的輪次欄位。"""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="fbf-pcr-round-")
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.coordinator = engine.Coordinator(self.tmp)
        self.addCleanup(self.coordinator.close)
        self.conn = self.coordinator.conn
        self.code = project.current_code(self.conn)
        self.review_id = project.post_close_id(self.conn)
        self._seed_review()

    def _seed_review(self):
        """造一筆「已問、證據包已存」的復盤單。"""
        with store.tx(self.conn):
            self.conn.execute(
                "INSERT INTO post_close_reviews(id,state,version,answers,evidence_pack,"
                " created_at,updated_at) VALUES(?,?,1,'{}',?,?,?)",
                (self.review_id, workflow.PCR_ASKED,
                 '{"project_code":"X","items":[{"id":"E1"},{"id":"E2"}]}',
                 store.now(), store.now()))
            self.conn.execute(
                "INSERT INTO tasks(id, work_id, issue_id, milestone_id, project_review_id,"
                " post_close_id, stage, assigned_session, assigned_role, status,"
                " created_at, updated_at)"
                " VALUES('T-001',NULL,NULL,NULL,NULL,?,?,?,?, 'open', ?, ?)",
                (self.review_id, workflow.STAGE_POST_CLOSE,
                 "ses_planner", "PLANNER", store.now(), store.now()))

    def _answer(self, answers):
        version = self.conn.execute(
            "SELECT version FROM post_close_reviews WHERE id = ?",
            (self.review_id,)).fetchone()["version"]
        return self.coordinator.apply_post_close(
            "T-001", int(version), "ses_planner", answers)

    def _rows(self, table):
        return self.conn.execute(
            "SELECT review_id FROM %s ORDER BY id" % table).fetchall()

    def test_all_three_tables_use_project_code(self):
        """三張表的 `review_id` 都是專案代碼。"""
        result = self._answer({
            workflow.PCR_MCP: [{"target": "t", "suggestion": "s",
                                "evidence_refs": ["E1"], "user_words": "同意"}],
            workflow.PCR_SKILL: [{"skill": "sk", "target": "t", "suggestion": "s",
                                  "evidence_refs": ["E1"], "user_words": "同意"}],
            workflow.PCR_NEW_SKILL: [{"name": "n", "purpose": "p", "source": "s",
                                      "evidence_refs": ["E1"], "user_words": "同意"}],
        })
        self.assertTrue(result.get("ok"), "回報失敗：%s" % result)
        for table in ("engine_improvements", "skill_improvements", "new_skill_requests"):
            rows = self._rows(table)
            self.assertEqual(1, len(rows), "%s 沒有寫進去" % table)
            self.assertEqual(self.code, rows[0]["review_id"],
                             "%s 的 review_id 不是專案代碼" % table)

    def test_review_id_is_not_the_inquiry_id(self):
        """**重點**：`review_id` 不是詢問代碼。

        用詢問代碼會讓兩批建議（結案判定棒的、結案後的）對不上，
        歷輪清單拼不起來。
        """
        result = self._answer({
            workflow.PCR_MCP: [{"target": "t", "suggestion": "s",
                                "evidence_refs": ["E1"], "user_words": "同意"}],
            "declined": [workflow.PCR_SKILL, workflow.PCR_NEW_SKILL],
        })
        self.assertTrue(result.get("ok"), "回報失敗：%s" % result)
        row = self.conn.execute(
            "SELECT review_id FROM engine_improvements").fetchone()
        self.assertNotEqual(self.review_id, row["review_id"],
                            "review_id 還是詢問代碼——兩批建議對不上")

    def test_rejected_suggestion_uses_project_code(self):
        """否決的建議也用專案代碼（否決紀錄也要能被查到）。"""
        result = self._answer({
            "rejected": [{"target": "t", "suggestion": "不要這個",
                          "reason": "USER 說不需要", "evidence_refs": ["E1"]}],
            "declined": list(workflow.PCR_ANSWERS),
        })
        self.assertTrue(result.get("ok"), "回報失敗：%s" % result)
        row = self.conn.execute(
            "SELECT review_id, status FROM engine_improvements").fetchone()
        self.assertEqual(self.code, row["review_id"])
        self.assertEqual("rejected", row["status"])

    def test_project_code_is_not_empty(self):
        """專案代碼不能是空字串——空字串等於沒有輪次。"""
        self.assertTrue(self.code, "專案代碼是空的——寫進去等於沒分輪次")


if __name__ == "__main__":
    unittest.main()
