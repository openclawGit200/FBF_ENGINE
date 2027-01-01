"""**決策紀錄（decision_records）的資料形狀**（2026-12-31 完整規劃 §2.3a）。

**這組測試守什麼**：既有的 `decisions` 表是引擎的**狀態推進紀錄**
（`scan_id`／`target_id`／`action`／`detail`），**不是**給人看的決策紀錄。
給人看的決策寫在文件裡靠自覺 → 三方漂移。
§2.3a 的這張表把「決定了什麼、為什麼、放棄了什麼、改主意的成本」固定下來。

**這個檔只驗表形狀**：欄位齊不齊、預設值對不對、可空欄位是不是真的可空。
§2.3b 的三條件守衛（缺被否決方案／缺成本／缺理由就退件）與取代舊決策的行為
屬於後續施工項目，**這裡不實作那些守衛**，只把「表長什麼樣」釘死。

**紅燈怎麼來的**：`decision_records` 還沒建表 → 查欄位就炸。
"""
from __future__ import annotations

import json
import shutil
import sqlite3
import tempfile
import unittest

from fbf_engine import engine, mcp_server, store, workflow
from tests.test_fbf_engine import Harness
from tests.test_mcp_server import MCPHarness, PLANNER

#: `decision_records` 表的欄位（規格 §2.3a 逐字照抄）。
DECISION_RECORD_COLUMNS = (
    "id", "title", "decision", "alternatives", "reason", "cost_to_reverse",
    "requirement_id", "work_id", "project_code", "status", "superseded_by",
    "created_at",
)

#: `decision_records.status` 的合法值（規格 §2.3a：active 生效中／superseded 被取代）。
DECISION_RECORD_STATUSES = ("active", "superseded")


def _columns(conn: sqlite3.Connection, table: str) -> set:
    return {row["name"] for row in conn.execute("PRAGMA table_info(%s)" % table)}


def _tables(conn: sqlite3.Connection) -> set:
    return {row["name"] for row in conn.execute(
        "SELECT name FROM sqlite_master WHERE type = 'table'")}


class DecisionRecordSchemaTest(unittest.TestCase):
    """`decision_records`：欄位齊不齊、預設值對不對、可空欄位是不是真的可空。"""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="fbf-decision-records-")
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        # **用協調器自己的連線**——同一個檔案開兩條連線會互相鎖。
        self.coordinator = engine.Coordinator(self.tmp)
        self.addCleanup(self.coordinator.close)
        self.conn = self.coordinator.conn

    def _insert_record(self, title: str = "決策", status=None):
        """落一列決策紀錄。`status` 不給就是用表預設值。"""
        with store.tx(self.conn):
            if status is None:
                self.conn.execute(
                    "INSERT INTO decision_records(title, decision, reason,"
                    " cost_to_reverse, created_at) VALUES (?, ?, ?, ?, ?)",
                    (title, "決定了什麼", "為什麼", "改主意的成本", store.now()))
            else:
                self.conn.execute(
                    "INSERT INTO decision_records(title, decision, reason,"
                    " cost_to_reverse, status, created_at) VALUES (?, ?, ?, ?, ?, ?)",
                    (title, "決定了什麼", "為什麼", "改主意的成本", status, store.now()))

    # --- 欄位與預設值 ---

    def test_decision_records_table_has_all_columns(self):
        """決策紀錄表的欄位要齊（規格 §2.3a 逐字照抄）。"""
        columns = _columns(self.conn, "decision_records")
        for column in DECISION_RECORD_COLUMNS:
            self.assertIn(column, columns, "decision_records 表少了 %s 欄位" % column)

    def test_decision_records_defaults(self):
        """不給的欄位要有預設值：status='active'、alternatives='[]'。"""
        self._insert_record()
        row = self.conn.execute(
            "SELECT * FROM decision_records ORDER BY id DESC LIMIT 1").fetchone()
        self.assertEqual("active", row["status"])
        self.assertEqual("[]", row["alternatives"])

    def test_decision_records_status_value_domain(self):
        """`decision_records.status` 的合法值域照規格（active／superseded）。"""
        self.assertEqual(("active", "superseded"), DECISION_RECORD_STATUSES)
        for index, status in enumerate(DECISION_RECORD_STATUSES):
            self._insert_record("決策-%d" % index, status=status)
            row = self.conn.execute(
                "SELECT status FROM decision_records WHERE title = ?",
                ("決策-%d" % index,)).fetchone()
            self.assertEqual(status, row["status"])

    def test_decision_records_optional_columns_are_nullable(self):
        """`requirement_id`／`work_id`／`project_code`／`superseded_by` 是可空的。"""
        self._insert_record()
        row = self.conn.execute(
            "SELECT requirement_id, work_id, project_code, superseded_by"
            " FROM decision_records ORDER BY id DESC LIMIT 1").fetchone()
        self.assertIsNone(row["requirement_id"])
        self.assertIsNone(row["work_id"])
        self.assertIsNone(row["project_code"])
        self.assertIsNone(row["superseded_by"])

    def test_decision_records_keeps_links_and_alternatives(self):
        """填了就要留得住：出處、專案代碼、否決方案都要讀得回來。"""
        with store.tx(self.conn):
            self.conn.execute(
                "INSERT INTO requirements(id, text, success_criterion, created_at)"
                " VALUES ('R-001', '做東西', '做出來', ?)", (store.now(),))
            self.conn.execute(
                "INSERT INTO works(id, title, requirement_id, state, created_at, updated_at)"
                " VALUES ('W-001', '舊工單', 'R-001', 'backlog', ?, ?)",
                (store.now(), store.now()))
            self.conn.execute(
                "INSERT INTO decision_records(title, decision, alternatives, reason,"
                " cost_to_reverse, requirement_id, work_id, project_code, created_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                ("選資料庫", "用 SQLite", '["用 Postgres", "用 MySQL"]',
                 "本地檔案就夠了", "要搬資料庫才能改", "R-001", "W-001",
                 "PRJ-000001", store.now()))
        row = self.conn.execute(
            "SELECT alternatives, reason, cost_to_reverse, requirement_id, work_id,"
            " project_code FROM decision_records WHERE title = '選資料庫'").fetchone()
        self.assertEqual('["用 Postgres", "用 MySQL"]', row["alternatives"])
        self.assertEqual("本地檔案就夠了", row["reason"])
        self.assertEqual("要搬資料庫才能改", row["cost_to_reverse"])
        self.assertEqual("R-001", row["requirement_id"])
        self.assertEqual("W-001", row["work_id"])
        self.assertEqual("PRJ-000001", row["project_code"])

    def test_decision_records_id_is_autoincrement(self):
        """`id` 是自動遞增的整數主鍵（一次落兩列，編號要長下去）。"""
        self._insert_record("第一筆")
        self._insert_record("第二筆")
        rows = self.conn.execute(
            "SELECT id, title FROM decision_records ORDER BY id").fetchall()
        self.assertEqual(2, len(rows))
        self.assertEqual("第一筆", rows[0]["title"])
        self.assertLess(rows[0]["id"], rows[1]["id"])

    # --- 舊資料庫 ---

    def _legacy_db(self) -> str:
        """造一個「決策紀錄之前」的資料庫：沒有 `decision_records` 這張表。"""
        legacy = tempfile.mkdtemp(prefix="fbf-decision-legacy-")
        self.addCleanup(shutil.rmtree, legacy, ignore_errors=True)
        conn = store.connect(legacy)
        store.init_db(conn)
        with store.tx(conn):
            conn.execute(
                "INSERT INTO requirements(id, text, success_criterion, created_at)"
                " VALUES ('R-900', '舊需求', '舊的驗收標準', ?)", (store.now(),))
            conn.execute(
                "INSERT INTO works(id, title, requirement_id, state, created_at, updated_at)"
                " VALUES ('W-900', '舊工單', 'R-900', 'backlog', ?, ?)",
                (store.now(), store.now()))
        conn.execute("DROP TABLE IF EXISTS decision_records")
        conn.commit()
        conn.close()
        return legacy

    def test_legacy_db_opens_without_error(self):
        """舊資料庫開新版不炸（不拋例外就是過）。"""
        legacy = self._legacy_db()
        conn = store.connect(legacy)
        self.addCleanup(conn.close)
        store.init_db(conn)

    def test_legacy_upgrade_creates_decision_records_table(self):
        """新表自動補齊（不是報錯、不是要人手動升級）。"""
        legacy = self._legacy_db()
        conn = store.connect(legacy)
        self.addCleanup(conn.close)
        store.init_db(conn)
        self.assertIn("decision_records", _tables(conn))
        for column in DECISION_RECORD_COLUMNS:
            self.assertIn(column, _columns(conn, "decision_records"),
                          "decision_records.%s 沒有補回來" % column)

    def test_legacy_old_rows_are_readable(self):
        """**舊資料不被回頭清算**：舊需求讀得出來，且沒被回頭補決策紀錄。"""
        legacy = self._legacy_db()
        conn = store.connect(legacy)
        self.addCleanup(conn.close)
        store.init_db(conn)
        row = conn.execute(
            "SELECT id, text FROM requirements WHERE id = 'R-900'").fetchone()
        self.assertIsNotNone(row, "舊需求不見了")
        self.assertEqual("舊需求", row["text"])
        count = conn.execute("SELECT COUNT(*) AS n FROM decision_records").fetchone()["n"]
        self.assertEqual(0, count, "舊需求不該被回頭補一筆決策紀錄")


class DecisionRecordGuardTest(Harness):
    """**2.3b：三條件守衛**——沒有被否決的方案／沒有成本／沒有理由就不准寫。"""

    def _record(self, **over):
        payload = {
            "title": "選資料庫",
            "decision": "用 SQLite",
            "alternatives": ["用 Postgres", "用 MySQL"],
            "reason": "本地檔案就夠了",
            "cost_to_reverse": "要搬資料庫才能改",
        }
        payload.update(over)
        return self.coordinator.record_decision_record(**payload)

    def _rows(self):
        return self.conn.execute(
            "SELECT id, title, decision, alternatives, reason, cost_to_reverse,"
            " status, superseded_by FROM decision_records ORDER BY id").fetchall()

    def test_a_missing_alternative_is_refused(self):
        """**沒有被否決的方案 → 退件**（那不是取捨，寫不成決策紀錄）。"""
        with self.assertRaises(workflow.GuardRejection) as caught:
            self._record(alternatives=[])
        self.assertEqual(workflow.GAP_DECISION_ALTERNATIVES_MISSING,
                         caught.exception.code)
        self.assertEqual([], self._rows(), "退件就不該落表")

    def test_an_empty_alternative_string_is_refused(self):
        """**空字串不算被否決的方案**。"""
        with self.assertRaises(workflow.GuardRejection) as caught:
            self._record(alternatives=["  "])
        self.assertEqual(workflow.GAP_DECISION_ALTERNATIVES_MISSING,
                         caught.exception.code)

    def test_a_missing_cost_is_refused(self):
        """**沒寫改主意的成本 → 退件**。"""
        with self.assertRaises(workflow.GuardRejection) as caught:
            self._record(cost_to_reverse="")
        self.assertEqual(workflow.GAP_DECISION_COST_MISSING,
                         caught.exception.code)
        self.assertEqual([], self._rows(), "退件就不該落表")

    def test_a_missing_reason_is_refused(self):
        """**沒寫為什麼這樣選 → 退件**。"""
        with self.assertRaises(workflow.GuardRejection) as caught:
            self._record(reason="")
        self.assertEqual(workflow.GAP_DECISION_REASON_MISSING,
                         caught.exception.code)
        self.assertEqual([], self._rows(), "退件就不該落表")

    def test_the_three_conditions_pass_lands_the_record(self):
        """**三條全過才落表**——被否決的方案、成本、理由都留得住。"""
        result = self._record()
        rows = self._rows()
        self.assertEqual(1, len(rows))
        self.assertEqual("選資料庫", rows[0]["title"])
        self.assertEqual("用 SQLite", rows[0]["decision"])
        self.assertEqual(["用 Postgres", "用 MySQL"],
                         json.loads(rows[0]["alternatives"]))
        self.assertEqual("本地檔案就夠了", rows[0]["reason"])
        self.assertEqual("要搬資料庫才能改", rows[0]["cost_to_reverse"])
        self.assertEqual("active", rows[0]["status"])
        self.assertEqual(rows[0]["id"], result["id"])

    def test_superseding_marks_the_old_row(self):
        """**取代舊決策 → 舊列 `superseded`、`superseded_by` 指向新列**。"""
        first = self._record()
        second = self._record(title="改成用 Postgres", decision="用 Postgres",
                              alternatives=["用 SQLite"], reason="要多副本",
                              cost_to_reverse="要搬資料",
                              supersedes_id=first["id"])
        rows = self._rows()
        self.assertEqual(2, len(rows))
        self.assertEqual("superseded", rows[0]["status"])
        self.assertEqual(rows[1]["id"], rows[0]["superseded_by"])
        self.assertEqual("active", rows[1]["status"])
        self.assertIsNone(rows[1]["superseded_by"])
        self.assertEqual(first["id"], rows[0]["id"])
        self.assertEqual(second["id"], rows[1]["id"])

    def test_the_guard_codes_are_format_gaps(self):
        """**一次填錯不該燒光「停等人」的退件預算**（比照 DEC-060）。"""
        for code in (workflow.GAP_DECISION_ALTERNATIVES_MISSING,
                     workflow.GAP_DECISION_COST_MISSING,
                     workflow.GAP_DECISION_REASON_MISSING):
            self.assertEqual("format", workflow.gap_class(code), code)
            self.assertIn(code, workflow.GAP_HINTS)


class DecisionRecordToolTest(MCPHarness):
    """**2.3b 的 MCP 工具**：`fbflow_decision_record`。"""

    def test_the_tool_is_registered(self):
        tool = next(t for t in mcp_server.TOOLS
                    if t["name"] == "fbflow_decision_record")
        for field in ("title", "decision", "alternatives", "reason",
                      "cost_to_reverse"):
            self.assertIn(field, tool["allowed"], field)

    def test_a_missing_alternative_returns_the_gap_code(self):
        """**退件的外殼**：`{"ok": false, "code": ..., "message": ..., "details": ...}`。"""
        self.bind_all()
        result = self.call("fbflow_decision_record", {
            "title": "選資料庫", "decision": "用 SQLite", "alternatives": [],
            "reason": "本地檔案就夠了", "cost_to_reverse": "要搬資料庫才能改"},
            session=PLANNER)
        self.assertFalse(result["ok"])
        self.assertEqual("decision.alternatives_missing", result["code"])
        self.assertTrue(result["message"])
        self.assertIn("details", result)
        count = self.conn.execute(
            "SELECT COUNT(*) AS n FROM decision_records").fetchone()["n"]
        self.assertEqual(0, count, "退件就不該落表")

    def test_a_missing_cost_returns_the_gap_code(self):
        self.bind_all()
        result = self.call("fbflow_decision_record", {
            "title": "選資料庫", "decision": "用 SQLite",
            "alternatives": ["用 Postgres"], "reason": "本地檔案就夠了",
            "cost_to_reverse": ""}, session=PLANNER)
        self.assertFalse(result["ok"])
        self.assertEqual("decision.cost_missing", result["code"])

    def test_a_missing_reason_returns_the_gap_code(self):
        self.bind_all()
        result = self.call("fbflow_decision_record", {
            "title": "選資料庫", "decision": "用 SQLite",
            "alternatives": ["用 Postgres"], "reason": "",
            "cost_to_reverse": "要搬資料庫才能改"}, session=PLANNER)
        self.assertFalse(result["ok"])
        self.assertEqual("decision.reason_missing", result["code"])

    def test_a_complete_record_lands(self):
        self.bind_all()
        result = self.call("fbflow_decision_record", {
            "title": "選資料庫", "decision": "用 SQLite",
            "alternatives": ["用 Postgres"], "reason": "本地檔案就夠了",
            "cost_to_reverse": "要搬資料庫才能改"}, session=PLANNER)
        self.assertTrue(result["ok"], result)
        row = self.conn.execute(
            "SELECT title, status FROM decision_records ORDER BY id DESC LIMIT 1"
        ).fetchone()
        self.assertEqual("選資料庫", row["title"])
        self.assertEqual("active", row["status"])


if __name__ == "__main__":
    unittest.main()
