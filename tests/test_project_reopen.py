"""**專案已結案、又有了新工作 → 開一個新專案（發新的專案代碼）。**

**使用者裁決（2026-11-28）**：

1. 走**專案建立流程** → 一個新專案代碼。
2. **專案已結案**（不管復盤做完沒）→ **只要開新工單，就視為新專案** → 新代碼。

**為什麼要換代碼**（這次改動真正要修的洞）：
以前「這個專案是誰」是**寫死的** `PRJ-001` ＋ `settings.closed_at`，
專案代碼只是拿來顯示的 → 復盤產出**跨輪累積、從不清空**，
復盤的**輸入**（退件紀錄）也不分輪 → PLANNER 每一輪都在重講上一輪的故事，
還漏掉這一輪真正該反思的退件（實測 2026-11-27：同一件事記了 3 次、
本輪的 4 筆退件一筆沒提）。

**這個檔守六件事**：

- 結案 → 開新工單 → **換新的專案代碼**，而那張工單記的是**新代碼**。
- 換代碼 → 下一輪 tick 真的會派結案檢視（用新代碼的那一列）。
- **不動歷史**：已結案的工單、上一輪的結案理由都留著。
- 還沒結案的專案**不換代碼**（現在這一輪還在跑）。
- **確認新需求不會馬上換代碼**——觸發點是**開新工單**。
- 新代碼 → 結案後的改善詢問可以再問一次（新的工作循環）。
"""
from __future__ import annotations

import os
import subprocess
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from fbf_engine import engine, project, store, workflow  # noqa: E402
from tests.test_fbf_engine import HANDOFF, Harness  # noqa: E402


class TestNewProjectCode(Harness):
    """**專案代碼＝生命週期的錨點。**"""

    def _close_everything(self):
        """把所有工單走完並標專案結案。"""
        self.make_work()
        self.coordinator.tick()
        self.submit(workflow.DESIGN, self.design_payload(), "ses_thinker")
        self.submit(workflow.ACCEPTANCE_DESIGN, self.acceptance_payload(), "ses_planner")
        self.submit(workflow.BUILD, self.build_payload(), "ses_worker")
        self.submit(workflow.VERIFY, self.verify_payload(), "ses_thinker")
        self.submit(workflow.ADJUDICATE, {
            "action": "close", "close_reason": "做完了",
            "rework_reason": "", "rework_type": "", "diagnosis": "", "remedy": "",
            "handoff": HANDOFF,
        }, "ses_planner")
        self.coordinator.tick()
        task = self.conn.execute(
            "SELECT * FROM tasks WHERE stage = ? AND status = 'open'",
            (workflow.STAGE_PROJECT_REVIEW,)).fetchone()
        self.assertIsNotNone(task, "沒有派專案結案檢視")
        # **10.6c／10.6d 的結案前提**：跨模型審查列 ＋ 逐項對帳。
        self.seed_log_review()
        result = self.coordinator.apply_project_review(
            task["id"], 1, "ses_planner", workflow.PR_COMPLETE, "達成",
            log_reconciliation=self.log_reconciliation_payload())
        self.assertTrue(result.get("ok"), "專案結案失敗：%s" % result)
        return result

    def _code(self):
        return project.current_code(self.conn)

    def _codes(self):
        return [r["code"] for r in self.conn.execute(
            "SELECT code FROM project_codes ORDER BY seq").fetchall()]

    # ---------------------------------------------------------------- 換代碼

    def test_opening_a_work_after_close_issues_a_new_code(self):
        """**核心新規則**：專案已結案 → 開新工單 → **視為新專案** → 新代碼。

        而且**那張工單要記新代碼**（它屬於新的一輪）。
        """
        self._close_everything()
        before = self._code()
        self.assertTrue(project.is_closed(self.conn), "前提：這個專案已結案")

        work_id = self.coordinator.create_work(
            "新一輪的工作", "R-001", "內容", [{"name": "out.txt"}])

        after = self._code()
        self.assertNotEqual(before, after, "開新工單沒有換新的專案代碼")
        self.assertIn(after, self._codes(), "新代碼沒有記進 project_codes")
        row = self.conn.execute(
            "SELECT project_code FROM works WHERE id = ?", (work_id,)).fetchone()
        self.assertEqual(row["project_code"], after,
                         "新工單沒有記在新的專案代碼底下")

    def test_the_old_code_is_archived_not_deleted(self):
        """**舊代碼封存，不刪**——那是歷史。"""
        self._close_everything()
        before = self._code()
        self.coordinator.create_work("新一輪的工作", "R-001", "內容", [{"name": "o.txt"}])
        row = self.conn.execute(
            "SELECT state, closed_at FROM project_codes WHERE code = ?",
            (before,)).fetchone()
        self.assertIsNotNone(row, "舊代碼被刪掉了")
        self.assertEqual(row["state"], project.CODE_CLOSED, "舊代碼沒有封存")
        self.assertTrue(row["closed_at"], "舊代碼沒有記封存時間")

    def test_no_new_code_before_the_project_is_closed(self):
        """**還沒結案 → 不換代碼**——現在這一輪還在跑，不能被切掉。"""
        self.make_work()
        self.coordinator.tick()
        before = self._code()
        self.coordinator.create_work("同一輪的第二張", "R-001", "內容", [{"name": "o.txt"}])
        self.assertEqual(self._code(), before, "還沒結案就換代碼了")
        self.assertEqual(len(self._codes()), 1, "憑空多了一代")

    def test_manual_reopen_issues_a_new_code(self):
        """**手動開新專案**（`fbf.py project reopen`）→ 發新代碼。"""
        self._close_everything()
        before = self._code()
        result = engine.start_new_project(self.conn, reason="手動開新專案")
        self.assertTrue(result["reopened"], "開新專案失敗：%s" % result)
        self.assertNotEqual(self._code(), before, "手動開新專案沒有換代碼")

    # ---------------------------------------------------------------- 復盤分輪

    def test_the_review_comes_back_under_the_new_code(self):
        """**換代碼 → 下一輪 tick 就會再派結案檢視**（用新代碼那一列）。"""
        self._close_everything()
        self.coordinator.tick()
        engine.start_new_project(self.conn, reason="又開了新工單")
        new_code = self._code()
        self.coordinator.tick()
        count = self.conn.execute(
            "SELECT COUNT(*) AS n FROM tasks WHERE stage = ? AND status = 'open'",
            (workflow.STAGE_PROJECT_REVIEW,)).fetchone()["n"]
        self.assertEqual(count, 1, "換代碼後沒有派結案檢視")
        row = self.conn.execute(
            "SELECT id FROM project_reviews WHERE id = ?", (new_code,)).fetchone()
        self.assertIsNotNone(row, "新代碼沒有自己的結案審那一列")

    def test_the_history_is_kept(self):
        """**不動歷史**：已結案的工單與上一輪的結案理由都留著。"""
        self._close_everything()
        old_code = self._code()
        before = self.conn.execute(
            "SELECT reason FROM project_reviews WHERE id = ?",
            (old_code,)).fetchone()["reason"]
        engine.start_new_project(self.conn, reason="又開了新工單")
        after = self.conn.execute(
            "SELECT reason FROM project_reviews WHERE id = ?",
            (old_code,)).fetchone()["reason"]
        self.assertEqual(before, after, "換代碼把上一輪的結案理由清掉了")
        closed = self.conn.execute(
            "SELECT COUNT(*) AS n FROM works WHERE state = ?",
            (workflow.CLOSED,)).fetchone()["n"]
        self.assertEqual(closed, 1, "換代碼把已結案的工單改掉了")

    def test_improvements_are_scoped_to_the_round(self):
        """**復盤產出掛在當前代碼上**——每一輪自然分開，不會重複累積。"""
        self._close_everything()
        old_code = self._code()
        # 上一輪提了一筆引擎改善建議
        with store.tx(self.conn):
            self.conn.execute(
                "INSERT INTO engine_improvements(review_id, target, suggestion, reason,"
                " created_at) VALUES (?, '上一輪', '上一輪的建議', '因為', ?)",
                (old_code, store.now()))
        engine.start_new_project(self.conn, reason="又開了新工單")
        new_code = self._code()
        rows = self.conn.execute(
            "SELECT review_id FROM engine_improvements").fetchall()
        self.assertEqual([r["review_id"] for r in rows], [old_code],
                         "上一輪的建議跑到新代碼底下去了")
        self.assertNotEqual(new_code, old_code)

    # ---------------------------------------------------------------- 觸發點

    def test_the_review_only_sees_this_round_s_rejections(self):
        """**復盤的輸入也分輪**——只看當前代碼之後的退件。

        以前是「歷史上全部退件」（`ORDER BY id DESC LIMIT 30`）→
        PLANNER 每一輪都在重講上一輪的故事。
        實測 2026-11-27：它重提了 11-25 的三件事，
        同一輪真正該反思的 4 筆退件（selection.missing 等）**一筆沒提**。
        """
        self._close_everything()
        self._add_rejection("上一輪的退件", "2026-01-01T00:00:00")
        engine.start_new_project(self.conn, reason="又開了新工單")
        self._add_rejection("這一輪的退件", store.now())

        summary = self.coordinator._project_review_summary()
        reasons = [r["reason"] for r in summary["rejections"]]
        self.assertIn("這一輪的退件", reasons, "這一輪的退件沒被帶進復盤")
        self.assertNotIn("上一輪的退件", reasons,
                         "上一輪的退件被帶進這一輪的復盤了")

    def _add_rejection(self, reason, created_at):
        with store.tx(self.conn):
            self.conn.execute(
                "INSERT INTO rejection_log(target_kind, target_id, submission_id, stage,"
                " session_id, role, short_name, gaps, fields, reason, created_at)"
                " VALUES ('work','W-001','S-1','design','ses','THINKER','T1',"
                " '[\"solutions.count\"]','[]',?,?)", (reason, created_at))

    def test_confirming_a_requirement_does_not_issue_a_code_yet(self):
        """**確認新需求不會馬上換代碼**——觸發點是**開新工單**。

        使用者裁決：「專案已結案……**只要開新工單**，就視為新專案」。
        所以確認需求只是**記錄**，新代碼留給開工單那一刻。
        """
        self._close_everything()
        before = self._code()
        cli = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                           "fbf.py")
        import json
        # **用 `--id` 確認既有的未確認需求**（不要用 `--text` 建立的）：
        # 測試直接 INSERT 需求、沒走 `store.next_id` → counters 表不同步。
        self._seed_requirement("R-002", confirmed=False)
        # **訪談紀錄是確認的硬門檻**（2026-12-29 DEC-062）→ 附一份。
        from tests.test_fbf_engine import write_interview_file
        interview = write_interview_file(self.tmp)
        env = dict(os.environ, FBF_PROJECT_ROOT=self.tmp)
        out = subprocess.run(
            [sys.executable, cli, "requirement", "confirm", "--id", "R-002",
             "--interview-file", interview],
            capture_output=True, text=True, env=env, cwd=self.tmp)
        self.assertEqual(out.returncode, 0, out.stderr)
        data = json.loads(out.stdout)
        self.assertTrue(data.get("new_project_on_next_work"),
                        "確認需求沒有標記「下一張工單會開新專案」")
        self.assertEqual(self._code(), before,
                         "確認需求就換代碼了——觸發點應該是開新工單")

    def test_the_post_close_ask_can_happen_again(self):
        """**新代碼 → 再結案 → 結案後的改善詢問可以再問一次**。

        這是新的工作循環：上一輪問過並回報了，這一輪要能再問。
        （要再問必須**再結案一次**——改善意見要對應「這一輪工作的結果」。）
        """
        self._close_everything()
        self.coordinator.tick()
        ask = self.conn.execute(
            "SELECT * FROM tasks WHERE stage = ? AND status = 'open'",
            (workflow.STAGE_POST_CLOSE,)).fetchone()
        self.assertIsNotNone(ask, "結案後沒有發出改善詢問")
        version = self.conn.execute(
            "SELECT version FROM post_close_reviews WHERE id = ?",
            (project.post_close_id(self.conn),)).fetchone()["version"]
        self.coordinator.apply_post_close(ask["id"], int(version), "ses_planner", {})

        # 新工作循環：換代碼 → 再結案 → 應該能再問一次。
        engine.start_new_project(self.conn, reason="又開了新工單")
        self.coordinator.tick()
        review = self.conn.execute(
            "SELECT * FROM tasks WHERE stage = ? AND status = 'open'",
            (workflow.STAGE_PROJECT_REVIEW,)).fetchone()
        self.assertIsNotNone(review, "換代碼後沒有派結案檢視")
        version = self.conn.execute(
            "SELECT version FROM project_reviews WHERE id = ?",
            (project.review_id(self.conn),)).fetchone()["version"]
        self.seed_log_review()
        result = self.coordinator.apply_project_review(
            review["id"], int(version), "ses_planner", workflow.PR_COMPLETE,
            "這一輪也達成", log_reconciliation=self.log_reconciliation_payload())
        self.assertTrue(result.get("ok"), "第二輪結案失敗：%s" % result)
        self.coordinator.tick()
        again = self.conn.execute(
            "SELECT COUNT(*) AS n FROM tasks WHERE stage = ? AND status = 'open'",
            (workflow.STAGE_POST_CLOSE,)).fetchone()["n"]
        self.assertEqual(again, 1, "換代碼後沒有再問一次")


class TestLegacyProjectAdoption(Harness):
    """**舊正本遷移**：寫死的 `PRJ-001` 那一列要補登到第一代專案代碼上。

    升級前的正本：結案審固定是 `PRJ-001`。現在 ID ＝當前專案代碼 →
    不補登的話，那個專案會看起來「**從來沒結案過**」
    （`_maybe_review_project` 找不到當前代碼那一列 → 以為還沒結案）。
    """

    def test_a_legacy_closed_project_stays_closed(self):
        with store.tx(self.conn):
            store.set_setting(self.conn, "project_code", "PRJ-LEGACY01")
            store.set_setting(self.conn, "closed_at", "2026-11-25T17:43:22")
            self.conn.execute(
                "INSERT INTO project_reviews(id, state, version, review_count, reason,"
                " created_at, updated_at)"
                " VALUES ('PRJ-001', 'closed', 24, 24, '上一輪的結案理由',"
                " '2026-11-25T17:43:22', '2026-11-27T13:45:20')")

        code = project.current_code(self.conn)
        self.assertEqual(code, "PRJ-LEGACY01")
        row = self.conn.execute(
            "SELECT state, reason FROM project_reviews WHERE id = ?", (code,)).fetchone()
        self.assertIsNotNone(row, "舊正本的結案審沒有補登到當前代碼")
        self.assertEqual(row["state"], "closed", "補登後狀態不對")
        self.assertEqual(row["reason"], "上一輪的結案理由", "補登時把理由弄掉了")
        self.assertTrue(project.is_closed(self.conn),
                        "舊正本看起來像沒結案過 → 開新工單時不會發新代碼")

    def test_the_legacy_row_is_kept_as_history(self):
        """**舊的那一列留著**——那是歷史。"""
        with store.tx(self.conn):
            store.set_setting(self.conn, "project_code", "PRJ-LEGACY02")
            self.conn.execute(
                "INSERT INTO project_reviews(id, state, version, review_count, reason,"
                " created_at, updated_at)"
                " VALUES ('PRJ-001', 'closed', 24, 24, '上一輪的結案理由',"
                " '2026-11-25T17:43:22', '2026-11-27T13:45:20')")
        project.current_code(self.conn)
        row = self.conn.execute(
            "SELECT id, version FROM project_reviews WHERE id = 'PRJ-001'").fetchone()
        self.assertIsNotNone(row, "舊的那一列被刪了")
        self.assertEqual(int(row["version"]), 24, "舊那一列的輪次被改掉了")


if __name__ == "__main__":
    unittest.main()
