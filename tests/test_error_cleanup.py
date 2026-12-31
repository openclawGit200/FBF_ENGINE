"""**7.5 錯誤示例清除**（2026-12-31 完整規劃 7.5a、7.5b、7.5c）。

**原則寫死**：修完錯誤立即刪掉錯誤示例，再寫成永久規則。

理由：代理會把庫裡現成的寫法當樣板抄襲——錯誤修法若留在庫裡，
五週後可能被複製到上百處（已有團隊實例：一個定時器的錯誤修法被複製到
183 個定時器）。所以清除不是整理，是**防擴散**；規則不是文件，
是讓同型錯誤**寫不出來或一寫就被擋**。

**順序不可換**：先寫規則、再刪示例。

**這組測試守三件事**：

1. 工單種類（feature／bugfix／refactor）合法值通過、非法值被退。
2. 清除紀錄的**完整性守衛**逐條退件（逐處判定、計數相符、
   保留要理由、要寫規則、重搜殘留為零）。
3. 修錯誤的工單**結案前沒有清除紀錄就被擋**。
"""
import shutil
import tempfile
import unittest

from fbf_engine import engine, project, prompts, store, workflow


class WorkKind(unittest.TestCase):
    """7.5a 工單種類。"""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="fbf-workkind-")
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.coordinator = engine.Coordinator(self.tmp)
        self.addCleanup(self.coordinator.close)
        self.conn = self.coordinator.conn
        with store.tx(self.conn):
            self.conn.execute(
                "INSERT INTO requirements(id,text,success_criterion,confirmed_at,"
                " created_at) VALUES('R-001','做東西','做出來',?,?)",
                (store.now(), store.now()))

    def _create(self, kind=""):
        return self.coordinator.create_work(
            "標題", "R-001", "內容", [], work_kind=kind)

    def test_legal_values_pass(self):
        """三種合法值都要能建單。"""
        for kind in workflow.WORK_KINDS:
            work_id = self._create(kind)
            row = self.conn.execute(
                "SELECT work_kind FROM works WHERE id = ?", (work_id,)).fetchone()
            self.assertEqual(kind, row["work_kind"], kind)

    def test_default_is_feature(self):
        """不填預設 feature（不追溯：舊工單一律 feature）。"""
        work_id = self._create("")
        row = self.conn.execute(
            "SELECT work_kind FROM works WHERE id = ?", (work_id,)).fetchone()
        self.assertEqual("feature", row["work_kind"])

    def test_illegal_value_is_rejected(self):
        """填了別的值要拒絕，不准靜默接受。"""
        with self.assertRaises(ValueError):
            self._create("hotfix")


class CleanupRecordGuard(unittest.TestCase):
    """7.5b 清除紀錄的完整性守衛。"""

    def _valid(self):
        return {
            "search_terms": ["setTimeout(0)"],
            "found_count": 2,
            "cleaned_count": 1,
            "kept_count": 1,
            "judgments": [
                {"location": "a.py:1", "verdict": "clean", "reason": "同一個錯誤"},
                {"location": "b.py:2", "verdict": "keep", "reason": "刻意延遲"},
            ],
            "rule_location": "workflow.py:guard",
            "residual_count": 0,
        }

    def test_valid_record_passes(self):
        """完整的紀錄通過。"""
        self.assertEqual([], workflow.check_cleanup_record(self._valid()))

    def test_empty_search_terms_is_rejected(self):
        """搜尋字串空 → 退件。"""
        record = self._valid()
        record["search_terms"] = []
        self.assertIn(workflow.GAP_CLEANUP_SEARCH_TERMS_MISSING,
                      workflow.check_cleanup_record(record))

    def test_judgment_count_must_match_found_count(self):
        """逐處判定筆數不等於搜到處數 → 退件。"""
        record = self._valid()
        record["found_count"] = 5
        self.assertIn(workflow.GAP_CLEANUP_JUDGMENT_INCOMPLETE,
                      workflow.check_cleanup_record(record))

    def test_count_mismatch_is_rejected(self):
        """清除加保留不等於搜到處數 → 退件。"""
        record = self._valid()
        record["cleaned_count"] = 5
        self.assertIn(workflow.GAP_CLEANUP_COUNT_MISMATCH,
                      workflow.check_cleanup_record(record))

    def test_keep_without_reason_is_rejected(self):
        """保留正當用法沒寫理由 → 退件。"""
        record = self._valid()
        record["judgments"][1]["reason"] = ""
        self.assertIn(workflow.GAP_CLEANUP_KEEP_REASON_MISSING,
                      workflow.check_cleanup_record(record))

    def test_rule_is_required(self):
        """沒寫永久規則 → 退件。"""
        record = self._valid()
        record["rule_location"] = ""
        self.assertIn(workflow.GAP_CLEANUP_RULE_MISSING,
                      workflow.check_cleanup_record(record))

    def test_candidate_id_alone_is_enough(self):
        """給候選規則編號也算寫了規則。"""
        record = self._valid()
        record["rule_location"] = ""
        record["rule_candidate_id"] = 3
        self.assertEqual([], workflow.check_cleanup_record(record))

    def test_residual_must_be_zero(self):
        """重搜還有殘留 → 退件。"""
        record = self._valid()
        record["residual_count"] = 1
        self.assertIn(workflow.GAP_CLEANUP_RESIDUAL_REMAINS,
                      workflow.check_cleanup_record(record))


class CleanupReportInEngine(unittest.TestCase):
    """7.5b 交清除紀錄（引擎層）。"""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="fbf-cleanup-")
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.coordinator = engine.Coordinator(self.tmp)
        self.addCleanup(self.coordinator.close)
        self.conn = self.coordinator.conn
        self.code = project.current_code(self.conn)
        with store.tx(self.conn):
            self.conn.execute(
                "INSERT INTO requirements(id,text,success_criterion,confirmed_at,"
                " created_at) VALUES('R-001','做東西','做出來',?,?)",
                (store.now(), store.now()))
            self.conn.execute(
                "INSERT INTO works(id,title,requirement_id,state,work_kind,"
                " created_at,updated_at)"
                " VALUES('W-001','修錯誤','R-001','closed','bugfix',?,?)",
                (store.now(), store.now()))

    def _report(self, **overrides):
        payload = {
            "work_id": "W-001",
            "pattern": "用零延遲定時器修畫面閃爍",
            "search_terms": ["setTimeout(0)"],
            "search_scope": "全庫",
            "found_count": 2,
            "cleaned_count": 1,
            "kept_count": 1,
            "judgments": [
                {"location": "a.py:1", "verdict": "clean", "reason": "同一個錯誤"},
                {"location": "b.py:2", "verdict": "keep", "reason": "刻意延遲"},
            ],
            "rule_location": "workflow.py:guard",
            "residual_count": 0,
        }
        payload.update(overrides)
        return self.coordinator.report_error_cleanup(
            "ses_worker", payload.pop("work_id"), payload.pop("pattern"),
            payload.pop("search_terms"), payload.pop("search_scope"),
            payload.pop("found_count"), payload.pop("cleaned_count"),
            payload.pop("kept_count"), payload.pop("judgments"),
            payload.pop("rule_candidate_id", None), payload.pop("rule_location"),
            payload.pop("comment_removed_count", 0),
            payload.pop("comment_before", None), payload.pop("comment_after", None),
            payload.pop("residual_count", 0))

    def test_valid_report_is_stored(self):
        """合法的清除紀錄落表（欄位齊全）。"""
        result = self._report()
        self.assertTrue(result.get("ok"), "清除紀錄被退：%s" % result)
        row = self.conn.execute(
            "SELECT work_id, project_code, pattern, found_count, cleaned_count,"
            " kept_count, residual_count FROM error_cleanups").fetchone()
        self.assertEqual("W-001", row["work_id"])
        self.assertEqual(self.code, row["project_code"])
        self.assertEqual(2, row["found_count"])
        self.assertEqual(0, row["residual_count"])

    def test_incomplete_report_is_rejected_and_not_stored(self):
        """不完整的紀錄整批退回（不落表）。"""
        result = self._report(residual_count=2)
        self.assertFalse(result.get("ok"))
        self.assertEqual(workflow.GAP_CLEANUP_RESIDUAL_REMAINS, result["code"])
        count = self.conn.execute(
            "SELECT COUNT(*) AS n FROM error_cleanups").fetchone()["n"]
        self.assertEqual(0, count, "退件了卻還是落表了")


class CleanupStage(unittest.TestCase):
    """7.5c 結案總清棒：派工、涵蓋檢查、人類出口。"""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="fbf-cleanup-stage-")
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.coordinator = engine.Coordinator(self.tmp)
        self.addCleanup(self.coordinator.close)
        self.conn = self.coordinator.conn
        self.code = project.current_code(self.conn)
        with store.tx(self.conn):
            self.conn.execute(
                "INSERT INTO requirements(id,text,success_criterion,confirmed_at,"
                " created_at) VALUES('R-001','做東西','做出來',?,?)",
                (store.now(), store.now()))

    def _seed_bugfix(self, work_id="W-001"):
        with store.tx(self.conn):
            self.conn.execute(
                "INSERT INTO works(id,title,requirement_id,state,work_kind,"
                " project_code,created_at,updated_at)"
                " VALUES(?,'修錯誤','R-001','closed','bugfix',?,?,?)",
                (work_id, self.code, store.now(), store.now()))

    def _cleanup_task(self):
        return self.conn.execute(
            "SELECT * FROM tasks WHERE stage = ? AND status = 'open'",
            (workflow.STAGE_ERROR_CLEANUP,)).fetchone()

    def test_dispatch_happens_when_bugfix_exists(self):
        """本輪有修錯誤工單 → 派總清棒（派給施工者）。"""
        self._seed_bugfix()
        with store.tx(self.conn):
            self.conn.execute(
                "INSERT INTO roles(role, short_name, session_id, agent, status,"
                " project_code, created_at, updated_at)"
                " VALUES('WORKER','W1','ses_worker','opencode','active',?,?,?)",
                (self.code, store.now(), store.now()))
        report = {"dispatched": []}
        task_id = self.coordinator._maybe_dispatch_error_cleanup(report)
        self.assertIsNotNone(task_id, "沒有派總清棒")
        task = self._cleanup_task()
        self.assertIsNotNone(task)
        self.assertEqual("WORKER", task["assigned_role"],
                         "總清是動手活，要派給施工者")

    def test_no_dispatch_without_bugfix(self):
        """沒有修錯誤工單也沒有殘留 → **不派**（不要空轉）。"""
        with store.tx(self.conn):
            self.conn.execute(
                "INSERT INTO works(id,title,requirement_id,state,work_kind,"
                " project_code,created_at,updated_at)"
                " VALUES('W-002','新功能','R-001','closed','feature',?,?,?)",
                (self.code, store.now(), store.now()))
            self.conn.execute(
                "INSERT INTO roles(role, short_name, session_id, agent, status,"
                " project_code, created_at, updated_at)"
                " VALUES('WORKER','W1','ses_worker','opencode','active',?,?,?)",
                (self.code, store.now(), store.now()))
        report = {"dispatched": []}
        self.assertIsNone(self.coordinator._maybe_dispatch_error_cleanup(report))

    def test_missing_pattern_is_rejected(self):
        """漏了某一張修錯誤工單的型態 → 退件並指名。"""
        self._seed_bugfix()
        with store.tx(self.conn):
            self.conn.execute(
                "INSERT INTO tasks(id, work_id, issue_id, milestone_id, project_review_id,"
                " stage, assigned_session, assigned_role, status, created_at, updated_at)"
                " VALUES('T-900',NULL,NULL,NULL,NULL,?,?,?, 'open', ?, ?)",
                (workflow.STAGE_ERROR_CLEANUP, "ses_worker", "WORKER",
                 store.now(), store.now()))
        result = self.coordinator.apply_error_cleanup(
            "T-900", 1, "ses_worker",
            [{"work_id": "W-999", "pattern": "別的型態",
              "search_terms": ["x"], "search_scope": "全庫",
              "found_count": 1, "cleaned_count": 1, "kept_count": 0,
              "judgments": [{"location": "a.py:1", "verdict": "clean", "reason": "r"}],
              "rule_location": "workflow.py:g", "residual_count": 0}],
            {"patterns": 1})
        self.assertFalse(result.get("ok"))
        self.assertEqual(workflow.GAP_CLEANUP_PATTERN_UNACCOUNTED, result["code"])
        self.assertIn("W-001", result["message"])

    def test_incomplete_record_rejects_whole_batch(self):
        """任一筆紀錄不過完整性守衛 → **整批退回**（不准部分落表）。"""
        self._seed_bugfix()
        with store.tx(self.conn):
            self.conn.execute(
                "INSERT INTO tasks(id, work_id, issue_id, milestone_id, project_review_id,"
                " stage, assigned_session, assigned_role, status, created_at, updated_at)"
                " VALUES('T-901',NULL,NULL,NULL,NULL,?,?,?, 'open', ?, ?)",
                (workflow.STAGE_ERROR_CLEANUP, "ses_worker", "WORKER",
                 store.now(), store.now()))
        good = {"work_id": "W-001", "pattern": "型態", "search_terms": ["x"],
                "search_scope": "全庫", "found_count": 1, "cleaned_count": 1,
                "kept_count": 0,
                "judgments": [{"location": "a.py:1", "verdict": "clean", "reason": "r"}],
                "rule_location": "workflow.py:g", "residual_count": 0}
        bad = dict(good, work_id="W-001", residual_count=3)
        result = self.coordinator.apply_error_cleanup(
            "T-901", 1, "ses_worker", [good, bad], {"patterns": 1})
        self.assertFalse(result.get("ok"))
        count = self.conn.execute(
            "SELECT COUNT(*) AS n FROM error_cleanups").fetchone()["n"]
        self.assertEqual(0, count, "整批退回卻還是落表了")

    def test_valid_batch_is_stored_and_marks_done(self):
        """合規的總清交件落表，並標記本輪總清已完成。"""
        self._seed_bugfix()
        with store.tx(self.conn):
            self.conn.execute(
                "INSERT INTO tasks(id, work_id, issue_id, milestone_id, project_review_id,"
                " stage, assigned_session, assigned_role, status, created_at, updated_at)"
                " VALUES('T-902',NULL,NULL,NULL,NULL,?,?,?, 'open', ?, ?)",
                (workflow.STAGE_ERROR_CLEANUP, "ses_worker", "WORKER",
                 store.now(), store.now()))
        record = {"work_id": "W-001", "pattern": "型態", "search_terms": ["x"],
                  "search_scope": "全庫", "found_count": 1, "cleaned_count": 1,
                  "kept_count": 0,
                  "judgments": [{"location": "a.py:1", "verdict": "clean", "reason": "r"}],
                  "rule_location": "workflow.py:g", "residual_count": 0}
        result = self.coordinator.apply_error_cleanup(
            "T-902", 1, "ses_worker", [record], {"patterns": 1})
        self.assertTrue(result.get("ok"), "總清交件被退：%s" % result)
        self.assertEqual(1, self.conn.execute(
            "SELECT COUNT(*) AS n FROM error_cleanups").fetchone()["n"])
        self.assertTrue(store.get_setting(
            self.conn, "error_cleanup_done:%s" % self.code, ""))

    def test_human_can_skip_cleanup(self):
        """**人的出口**：宣告跳過 → 不再擋流程，理由記日誌。"""
        self._seed_bugfix()
        result = self.coordinator.skip_error_cleanup("這輪沒有同型錯誤")
        self.assertTrue(result.get("ok"))
        self.assertFalse(self.coordinator._error_cleanup_pending(),
                         "跳過之後還在擋")
        row = self.conn.execute(
            "SELECT op, detail FROM journal WHERE op = 'error_cleanup.skipped'"
        ).fetchone()
        self.assertIsNotNone(row, "跳過沒有留痕")
        self.assertIn("沒有同型錯誤", row["detail"])

    def test_skip_requires_a_reason(self):
        """跳過必須給理由。"""
        result = self.coordinator.skip_error_cleanup("")
        self.assertFalse(result.get("ok"))

    def test_prompt_contains_the_required_sections(self):
        """總清提示詞要寫死順序與交件格式。"""
        text = prompts.render_error_cleanup_prompt(
            "T-1", self.tmp, ["用零延遲定時器修畫面閃爍"], ["W-001｜型態"])
        self.assertIn("先寫規則、再刪示例", text)
        self.assertIn("用零延遲定時器修畫面閃爍", text)
        self.assertIn("judgments", text)
        self.assertIn("residual_count", text)
        self.assertIn("fbflow_error_cleanup_complete", text)


if __name__ == "__main__":
    unittest.main()
