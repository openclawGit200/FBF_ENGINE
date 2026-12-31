"""**6.1 輪次欄位**（2026-12-31 完整規劃 6.1a）。

**這組測試守什麼**：`rejection_log`／`submissions`／`results` 原本沒有輪次欄位，
分輪查詢只能用時間區間切 → 證據包分不清輪。新寫入的列**必須帶當前輪次代碼**。

**舊資料怎麼辦**：不追溯。舊列的 `project_code` 是空值，
查詢時用時間區間切並在證據包標明「含時間區間推估的舊資料 N 筆」。
"""
import shutil
import tempfile
import unittest

from fbf_engine import engine, project, store, workflow


class ProjectCodeColumns(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="fbf-pc-cols-")
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        # **用協調器自己的連線**——同一個檔案開兩條連線會互相鎖。
        self.coordinator = engine.Coordinator(self.tmp)
        self.addCleanup(self.coordinator.close)
        self.conn = self.coordinator.conn
        self.code = project.current_code(self.conn)

    def _seed_requirement(self, rid="R-001"):
        with store.tx(self.conn):
            self.conn.execute(
                "INSERT INTO requirements(id,text,success_criterion,confirmed_at,"
                " created_at) VALUES(?,?,?,?,?)",
                (rid, "做東西", "做出來", store.now(), store.now()))

    def _seed_work(self, work_id="W-001", requirement_id="R-001", state="design"):
        with store.tx(self.conn):
            self.conn.execute(
                "INSERT INTO works(id,title,requirement_id,state,created_at,updated_at)"
                " VALUES(?,?,?,?,?,?)",
                (work_id, "t", requirement_id, state, store.now(), store.now()))

    def test_rejection_log_gets_project_code(self):
        """退件紀錄要帶輪次代碼。"""
        self._seed_requirement()
        self._seed_work()
        with store.tx(self.conn):
            self.conn.execute(
                "INSERT INTO submissions(id, task_id, work_id, expected_version,"
                " session_id, stage, payload, status, gaps, project_code,"
                " created_at, updated_at)"
                " VALUES('S-000001','T-001','W-001',1,'sess','design','{}',"
                "'pending','[]',?,?,?)",
                (self.code, store.now(), store.now()))
            self.coordinator._write_rejection_log(
                "S-000001", ["check.field_missing"],
                [{"field": "checks", "problem": "少東西"}])
        row = self.conn.execute(
            "SELECT project_code FROM rejection_log ORDER BY id DESC LIMIT 1").fetchone()
        self.assertEqual(self.code, row["project_code"])

    def test_submission_gets_project_code(self):
        """交件紀錄要帶輪次代碼。"""
        self._seed_requirement()
        self._seed_work("W-002")
        with store.tx(self.conn):
            self.conn.execute(
                "INSERT INTO tasks(id, work_id, stage, status, created_at, updated_at)"
                " VALUES('T-002','W-002','design','open',?,?)",
                (store.now(), store.now()))
            self.coordinator._submit("work", "T-002", "W-002", 1, "sess", "design",
                                      {"x": 1})
        row = self.conn.execute(
            "SELECT project_code FROM submissions ORDER BY id DESC LIMIT 1").fetchone()
        self.assertEqual(self.code, row["project_code"])

    def test_result_gets_project_code(self):
        """驗收結果要帶輪次代碼。"""
        self._seed_requirement()
        self._seed_work("W-003")
        with store.tx(self.conn):
            self.conn.execute(
                "INSERT INTO checks(work_id,id,requirement_id,method,required,"
                " execution_kind,created_at)"
                " VALUES('W-003','AC-01','R-001','跑測試',0,'manual',?)",
                (store.now(),))
            result = workflow.resolve_manual_check(
                self.conn, "W-003", "AC-01", "passed", actor="human")
            self.assertTrue(result["ok"])
        row = self.conn.execute(
            "SELECT project_code FROM results WHERE work_id = 'W-003'").fetchone()
        self.assertEqual(self.code, row["project_code"])

    def test_old_db_opens_without_crash(self):
        """舊資料庫開新版不炸，新欄位補齊、舊資料讀得出來。"""
        old = tempfile.mkdtemp(prefix="fbf-pc-old-")
        self.addCleanup(shutil.rmtree, old, ignore_errors=True)
        old_conn = store.connect(old)
        # **舊版資料庫**：只有既有 schema（`project_code` 只在遷移清單裡，
        # 建表語句本來就沒有這三欄 → 這正是「舊正本」的形狀）。
        old_conn.executescript(store.SCHEMA)
        old_conn.execute(
            "INSERT INTO requirements(id,text,success_criterion,created_at)"
            " VALUES('R-900','舊需求','做出來',?)", (store.now(),))
        old_conn.execute(
            "INSERT INTO works(id,title,requirement_id,state,created_at,updated_at)"
            " VALUES('W-900','舊單','R-900','closed',?,?)",
            (store.now(), store.now()))
        old_conn.commit()
        old_conn.close()

        fresh = store.connect(old)
        self.addCleanup(fresh.close)
        store.init_db(fresh)
        for table in ("works", "submissions", "results", "rejection_log"):
            columns = {r[1] for r in fresh.execute(
                "PRAGMA table_info(%s)" % table).fetchall()}
            self.assertIn("project_code", columns, table)
        row = fresh.execute("SELECT project_code FROM works").fetchone()
        self.assertIsNone(row["project_code"])
        self.assertEqual("舊單", fresh.execute(
            "SELECT title FROM works WHERE id = 'W-900'").fetchone()["title"])


if __name__ == "__main__":
    unittest.main()
