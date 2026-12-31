"""**舊資料庫開啟不炸**（2026-12-31 完整規劃 §15 第一期驗收）。

**為什麼要這個檔**：第一期新增了五張表與十幾個欄位。
新功能上線前一定要確認：**用舊版 schema 建的資料庫，開得起來、而且舊資料不受新規則回頭清算**。

**怎麼模擬舊資料庫**：把新表與新欄位**拿掉**（等同第一期之前建的 schema），
再重新開一次 → 引擎必須自己補齊（`CREATE TABLE IF NOT EXISTS` ＋ 遷移清單）。

**這個檔守三件事**：
1. 舊庫重新開啟**不拋例外**。
2. 新表與新欄位**自動補齊**（不是報錯、不是要人手動升級）。
3. **舊資料不被回頭清算**——既有的工單不會因為新欄位有了就被判違規。
"""
from __future__ import annotations

import shutil
import sqlite3
import tempfile
import unittest

from fbf_engine import store

#: 第一期新增的表（拿掉＝回到第一期之前的 schema）。
NEW_TABLES = (
    "error_cleanups",
    "rule_enforcement",
    "verification_checks",
    "execution_log",
    "lint_rules",
)

#: 第一期新增的欄位（表名, 欄位名）。
NEW_COLUMNS = (
    ("works", "work_kind"),
    ("works", "load_bearing_fact"),
    ("works", "proof_level"),
    ("works", "proof_evidence"),
    ("works", "unproven"),
    ("works", "risk_flags"),
    ("rejection_log", "project_code"),
    ("submissions", "project_code"),
    ("results", "project_code"),
    ("post_close_reviews", "evidence_pack"),
    ("post_close_reviews", "declined"),
    ("engine_improvements", "evidence_refs"),
    ("engine_improvements", "user_words"),
    ("skill_improvements", "evidence_refs"),
    ("skill_improvements", "user_words"),
    ("new_skill_requests", "evidence_refs"),
    ("new_skill_requests", "user_words"),
)


def _table_names(conn: sqlite3.Connection) -> set:
    rows = conn.execute(
        "SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()
    return {row["name"] for row in rows}


def _column_names(conn: sqlite3.Connection, table: str) -> set:
    rows = conn.execute("PRAGMA table_info(%s)" % table).fetchall()
    return {row["name"] for row in rows}


class LegacyDatabaseOpenTest(unittest.TestCase):
    """舊 schema 的資料庫要開得起來，而且舊資料不受影響。"""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="fbf-legacy-db-")
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)

    def _strip_to_legacy(self):
        """把資料庫改回第一期之前的樣子。"""
        conn = store.connect(self.tmp)
        store.init_db(conn)
        for table in NEW_TABLES:
            conn.execute("DROP TABLE IF EXISTS %s" % table)
        for table, column in NEW_COLUMNS:
            conn.execute("ALTER TABLE %s DROP COLUMN %s" % (table, column))
        conn.close()

    def test_legacy_db_opens_without_error(self):
        """舊庫重新開啟不拋例外。"""
        self._strip_to_legacy()
        conn = store.connect(self.tmp)
        self.addCleanup(conn.close)
        store.init_db(conn)          # **不拋例外就是過**
        self.assertTrue(True)

    def test_new_tables_are_recreated(self):
        """新表自動補齊（不是報錯、不是要人手動升級）。"""
        self._strip_to_legacy()
        conn = store.connect(self.tmp)
        self.addCleanup(conn.close)
        store.init_db(conn)
        tables = _table_names(conn)
        for table in NEW_TABLES:
            self.assertIn(table, tables, "%s 沒有補回來" % table)

    def test_new_columns_are_restored(self):
        """新欄位自動補齊。"""
        self._strip_to_legacy()
        conn = store.connect(self.tmp)
        self.addCleanup(conn.close)
        store.init_db(conn)
        for table, column in NEW_COLUMNS:
            self.assertIn(column, _column_names(conn, table),
                          "%s.%s 沒有補回來" % (table, column))

    def test_existing_rows_survive(self):
        """**舊資料不被回頭清算**：既有的工單開得起來、內容沒被動到。"""
        conn = store.connect(self.tmp)
        store.init_db(conn)
        with store.tx(conn):
            conn.execute(
                "INSERT INTO requirements(id, text, success_criterion, confirmed_at,"
                " created_at) VALUES('R-001','舊需求','舊的驗收標準',?,?)",
                (store.now(), store.now()))
            conn.execute(
                "INSERT INTO works(id, title, requirement_id, state, created_at, updated_at)"
                " VALUES('W-001','舊工單','R-001',?,?,?)",
                ("backlog", store.now(), store.now()))
        conn.close()

        self._strip_to_legacy()

        conn2 = store.connect(self.tmp)
        self.addCleanup(conn2.close)
        store.init_db(conn2)
        row = conn2.execute(
            "SELECT id, title, work_kind FROM works WHERE id = 'W-001'").fetchone()
        self.assertIsNotNone(row, "舊工單不見了")
        self.assertEqual("舊工單", row["title"])
        # 新欄位補回來時有預設值 → 舊工單仍是 feature（不是被回頭判違規）。
        self.assertEqual("feature", row["work_kind"])

    def test_execution_log_triggers_exist_after_upgrade(self):
        """只追加的兩個觸發器要跟著表一起回來（否則紀錄可以被改）。"""
        self._strip_to_legacy()
        conn = store.connect(self.tmp)
        self.addCleanup(conn.close)
        store.init_db(conn)
        rows = conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'trigger'"
            " AND tbl_name = 'execution_log'").fetchall()
        names = {row["name"] for row in rows}
        self.assertIn("execution_log_no_update", names)
        self.assertIn("execution_log_no_delete", names)


if __name__ == "__main__":
    unittest.main()
