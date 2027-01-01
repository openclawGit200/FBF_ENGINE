"""**派工形狀：分工與競賽**（2026-12-31 完整規劃 §10.9.8）。

**為什麼要有這個檔**：
派工只有兩種形狀——分工形狀（一件工作拆給不同棒次接力，既有流水線就是這種）
與競賽形狀（同一問題派給多名候選平行作答，10.7 的競賽）。
形狀要記錄在派工紀錄上；**競賽形狀的回傳缺版本或方法，整份丟棄，不准引擎猜**。

**為什麼先做這一段**（施工順序）：
10.7 的競賽依賴本項的 `tasks.dispatch_shape` 欄位與回傳完整性守衛，
規格寫死「施工順序上 10.9.8 的欄位先加」→ 所以本檔在第二期先落地欄位與
`check_arena_return` 純函式，競賽交件處（候選／評判）的丟棄行為隨 10.7 一起接線。

**這個檔守三件事**：
1. `tasks` 表有 `dispatch_shape` 欄位，既有派工預設是分工形狀（`split`）。
2. `workflow.check_arena_return` 的判斷正確——缺版本、缺方法、空字串都算缺失。
3. 缺口代碼 `dispatch.return_incomplete` 三件套齊全（常數、說明、觸發處）。

**紅燈怎麼來的**：沒有欄位 → 資料庫建不起來；沒有純函式 → 呼叫端無從判斷。
"""
from __future__ import annotations

import os
import shutil
import sqlite3
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from fbf_engine import engine, store, workflow  # noqa: E402


def _read_source(path: str) -> str:
    """讀一個原始碼檔的全部內容。"""
    with open(path, encoding="utf-8") as fh:
        return fh.read()


class DispatchShapeColumnTest(unittest.TestCase):
    """`tasks.dispatch_shape` 欄位：分工與競賽兩種形狀都要能記。"""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="fbf-dispatch-shape-")
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.coordinator = engine.Coordinator(self.tmp)
        self.addCleanup(self.coordinator.close)
        self.conn = self.coordinator.conn

    def test_column_exists(self):
        """欄位要真的在表裡——`CREATE TABLE IF NOT EXISTS` 不會補欄位。"""
        columns = {row["name"] for row in self.conn.execute("PRAGMA table_info(tasks)")}
        self.assertIn(
            "dispatch_shape", columns,
            "tasks 表少了 dispatch_shape 欄位：派工形狀（分工／競賽）沒地方記",
        )

    def test_default_is_split(self):
        """既有派工不改就自動是分工形狀——舊派工紀錄預設分工，不追溯。"""
        with store.tx(self.conn):
            self.conn.execute(
                "INSERT INTO tasks(id, stage, status, created_at, updated_at)"
                " VALUES ('T-001', 'build', 'open', ?, ?)",
                (store.now(), store.now()),
            )
        row = self.conn.execute(
            "SELECT dispatch_shape FROM tasks WHERE id = 'T-001'").fetchone()
        self.assertEqual(
            "split", row["dispatch_shape"],
            "既有派工紀錄的形狀預設必須是 split（分工），不然每張單都要回頭補",
        )

    def test_arena_shape_can_be_recorded(self):
        """競賽形狀要能寫進去（10.7 的候選與評判派工會用）。"""
        with store.tx(self.conn):
            self.conn.execute(
                "INSERT INTO tasks(id, stage, status, dispatch_shape, created_at, updated_at)"
                " VALUES ('T-002', 'arena_candidate', 'open', 'arena', ?, ?)",
                (store.now(), store.now()),
            )
        row = self.conn.execute(
            "SELECT dispatch_shape FROM tasks WHERE id = 'T-002'").fetchone()
        self.assertEqual("arena", row["dispatch_shape"])


class SecondPhaseColumnTest(unittest.TestCase):
    """第二期純欄位變更（§5.1a／§5.2a／§5.4a／§10.8a）。

    **這裡只守資料形狀**：欄位在不在、型別對不對、可空不對、舊資料預設值是什麼。
    行為與守衛（退件代碼、判準）屬於後續項目，不在這個檔。
    """

    #: (表, 欄位, 型別, 是否 NOT NULL, 預設值)
    EXPECTED_COLUMNS = (
        ("checks", "input_ticket_id", "TEXT", 0, None),
        ("checks", "fixture_kind", "TEXT", 0, None),
        ("checks", "fixture_source", "TEXT", 0, None),
        ("decision_tickets", "input_path", "TEXT", 0, None),
        ("works", "last_side_effect_at", "TEXT", 0, None),
        ("works", "stuck_flag", "INTEGER", 1, "0"),
    )

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="fbf-phase2-columns-")
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.coordinator = engine.Coordinator(self.tmp)
        self.addCleanup(self.coordinator.close)
        self.conn = self.coordinator.conn

    def _column_info(self, table: str, column: str):
        rows = self.conn.execute("PRAGMA table_info(%s)" % table).fetchall()
        for row in rows:
            if row["name"] == column:
                return row
        return None

    def test_columns_exist_with_right_shape(self):
        """六個新欄位都在，而且型別／可空／預設值跟規格一致。"""
        for table, column, ctype, notnull, default in self.EXPECTED_COLUMNS:
            row = self._column_info(table, column)
            self.assertIsNotNone(
                row, "%s 表少了 %s 欄位" % (table, column))
            self.assertEqual(ctype, row["type"], "%s.%s 型別不對" % (table, column))
            self.assertEqual(
                notnull, row["notnull"],
                "%s.%s 的 NOT NULL 不對" % (table, column))
            self.assertEqual(
                default, row["dflt_value"],
                "%s.%s 的預設值不對" % (table, column))

    def test_old_rows_keep_empty_defaults(self):
        """舊資料一律空值或預設值——不回填、不追溯。"""
        with store.tx(self.conn):
            self.conn.execute(
                "INSERT INTO requirements(id, text, success_criterion, confirmed_at,"
                " created_at) VALUES('R-001','需求','驗收標準',?,?)",
                (store.now(), store.now()))
            self.conn.execute(
                "INSERT INTO maps(id, destination, created_at, updated_at)"
                " VALUES('MAP-001','目的地',?,?)",
                (store.now(), store.now()))
            self.conn.execute(
                "INSERT INTO works(id, title, requirement_id, state, created_at, updated_at)"
                " VALUES('W-001','舊工單','R-001',?,?,?)",
                ("backlog", store.now(), store.now()))
            self.conn.execute(
                "INSERT INTO checks(work_id, id, requirement_id, method, created_at)"
                " VALUES('W-001','C-001','R-001','怎麼驗',?)",
                (store.now(),))
            self.conn.execute(
                "INSERT INTO decision_tickets(id, map_id, type, title, question,"
                " created_at, updated_at)"
                " VALUES('DT-001','MAP-001','task','票','問題',?,?)",
                (store.now(), store.now()))
        work = self.conn.execute(
            "SELECT last_side_effect_at, stuck_flag FROM works WHERE id = 'W-001'").fetchone()
        self.assertIsNone(work["last_side_effect_at"], "舊工單的副作用時間必須留空")
        self.assertEqual(0, work["stuck_flag"], "舊工單預設不是卡住")
        check = self.conn.execute(
            "SELECT input_ticket_id, fixture_kind, fixture_source FROM checks"
            " WHERE work_id = 'W-001' AND id = 'C-001'").fetchone()
        self.assertIsNone(check["input_ticket_id"])
        self.assertIsNone(check["fixture_kind"])
        self.assertIsNone(check["fixture_source"])
        ticket = self.conn.execute(
            "SELECT input_path FROM decision_tickets WHERE id = 'DT-001'").fetchone()
        self.assertIsNone(ticket["input_path"], "舊票的投放路徑必須留空")


class DesignArenaTableTest(unittest.TestCase):
    """§10.7a：競賽表 `design_arena` 的形狀。"""

    #: 欄位完整定義（照抄規格，不增不減）。
    EXPECTED_COLUMNS = (
        "id", "requirement_id", "trigger_reason", "scoring_criteria",
        "candidates", "judge", "grafted_items", "synthesis", "divergence",
        "status", "created_at", "updated_at",
    )

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="fbf-design-arena-")
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.coordinator = engine.Coordinator(self.tmp)
        self.addCleanup(self.coordinator.close)
        self.conn = self.coordinator.conn
        with store.tx(self.conn):
            self.conn.execute(
                "INSERT INTO requirements(id, text, success_criterion, confirmed_at,"
                " created_at) VALUES('R-001','需求','驗收標準',?,?)",
                (store.now(), store.now()))

    def test_table_exists_with_exact_columns(self):
        """表在那裡，而且欄位不多不少。"""
        tables = {row["name"] for row in self.conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()}
        self.assertIn("design_arena", tables, "少了 design_arena 表")
        columns = [row["name"] for row in self.conn.execute(
            "PRAGMA table_info(design_arena)").fetchall()]
        self.assertEqual(list(self.EXPECTED_COLUMNS), columns,
                         "design_arena 的欄位跟規格不一致")

    def test_defaults_of_new_arena(self):
        """新開一場競賽：候選是空陣列、評判與結論是空字串、狀態是 open。"""
        with store.tx(self.conn):
            self.conn.execute(
                "INSERT INTO design_arena(id, requirement_id, trigger_reason,"
                " scoring_criteria, created_at, updated_at)"
                " VALUES('ARENA-001','R-001','{\"detail\":\"跨模組\"}','[\"能不能跑\"]',?,?)",
                (store.now(), store.now()))
        row = self.conn.execute(
            "SELECT candidates, judge, grafted_items, synthesis, divergence, status"
            " FROM design_arena WHERE id = 'ARENA-001'").fetchone()
        self.assertEqual("[]", row["candidates"], "開場時候選是空陣列")
        self.assertEqual("", row["judge"], "評判交件前是空字串")
        self.assertEqual("[]", row["grafted_items"], "嫁接項預設是空陣列")
        self.assertEqual("", row["synthesis"], "合成結論預設是空字串")
        self.assertEqual("", row["divergence"], "分歧紀錄預設是空字串")
        self.assertEqual("open", row["status"], "競賽預設狀態是 open")

    def test_requirement_id_is_required(self):
        """這場競賽一定要替某條需求選型——沒有需求編號不成立。"""
        with self.assertRaises(sqlite3.IntegrityError):
            with store.tx(self.conn):
                self.conn.execute(
                    "INSERT INTO design_arena(id, requirement_id, trigger_reason,"
                    " scoring_criteria, created_at, updated_at)"
                    " VALUES('ARENA-002',NULL,'{}','[]',?,?)",
                    (store.now(), store.now()))

    def test_only_one_open_arena_per_requirement(self):
        """同一條需求同時最多一場進行中的競賽。"""
        with store.tx(self.conn):
            self.conn.execute(
                "INSERT INTO design_arena(id, requirement_id, trigger_reason,"
                " scoring_criteria, created_at, updated_at)"
                " VALUES('ARENA-003','R-001','{}','[]',?,?)",
                (store.now(), store.now()))
        with self.assertRaises(sqlite3.IntegrityError):
            with store.tx(self.conn):
                self.conn.execute(
                    "INSERT INTO design_arena(id, requirement_id, trigger_reason,"
                    " scoring_criteria, created_at, updated_at)"
                    " VALUES('ARENA-004','R-001','{}','[]',?,?)",
                    (store.now(), store.now()))

    def test_open_and_judged_can_coexist(self):
        """一場進行中加一場已評判要能共存（歷史留著）。"""
        with store.tx(self.conn):
            self.conn.execute(
                "INSERT INTO design_arena(id, requirement_id, trigger_reason,"
                " scoring_criteria, status, created_at, updated_at)"
                " VALUES('ARENA-005','R-001','{}','[]','judged',?,?)",
                (store.now(), store.now()))
            self.conn.execute(
                "INSERT INTO design_arena(id, requirement_id, trigger_reason,"
                " scoring_criteria, status, created_at, updated_at)"
                " VALUES('ARENA-006','R-001','{}','[]','open',?,?)",
                (store.now(), store.now()))
        rows = self.conn.execute(
            "SELECT id FROM design_arena WHERE requirement_id = 'R-001'").fetchall()
        self.assertEqual(2, len(rows))

    def test_indexes_exist(self):
        """`requirement_id` 有一般索引，另外有部分唯一索引擋兩場 open。"""
        rows = self.conn.execute(
            "SELECT name, sql FROM sqlite_master WHERE type = 'index'"
            " AND tbl_name = 'design_arena'").fetchall()
        sqls = [(row["name"], row["sql"] or "") for row in rows]
        self.assertTrue(
            any("UNIQUE" not in sql.upper() and "design_arena" in sql
                for _, sql in sqls),
            "design_arena 的 requirement_id 少了一般索引")
        self.assertTrue(
            any("UNIQUE" in sql.upper() and "status" in sql for _, sql in sqls),
            "design_arena 少了 status='open' 的部分唯一索引")

    def test_id_comes_from_counter(self):
        """編號走既有 `next_id` 機制（ARENA-001），不另造一套。"""
        self.assertEqual(
            "ARENA-001", store.next_id(self.conn, "arena", "ARENA", 3))


class SecondPhaseLegacyDatabaseTest(unittest.TestCase):
    """舊資料庫開啟不炸，而且新表新欄自動補齊、舊資料讀得出來。"""

    NEW_TABLE = "design_arena"
    NEW_COLUMNS = (
        ("checks", "input_ticket_id"),
        ("checks", "fixture_kind"),
        ("checks", "fixture_source"),
        ("decision_tickets", "input_path"),
        ("works", "last_side_effect_at"),
        ("works", "stuck_flag"),
    )

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="fbf-phase2-legacy-")
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)

    def _strip_to_legacy(self, coordinator):
        """把資料庫改回第二期之前的樣子（拿掉新表與新欄位）。"""
        conn = coordinator.conn
        conn.execute("DROP TABLE IF EXISTS %s" % self.NEW_TABLE)
        for table, column in self.NEW_COLUMNS:
            conn.execute("ALTER TABLE %s DROP COLUMN %s" % (table, column))
        coordinator.close()

    def _reopen(self):
        coordinator = engine.Coordinator(self.tmp)
        self.addCleanup(coordinator.close)
        return coordinator

    def test_legacy_db_opens_and_gets_new_shape(self):
        """舊庫重新開啟不拋例外，新表新欄自動補齊。"""
        first = engine.Coordinator(self.tmp)
        with store.tx(first.conn):
            first.conn.execute(
                "INSERT INTO requirements(id, text, success_criterion, confirmed_at,"
                " created_at) VALUES('R-001','舊需求','舊的驗收標準',?,?)",
                (store.now(), store.now()))
            first.conn.execute(
                "INSERT INTO works(id, title, requirement_id, state, created_at, updated_at)"
                " VALUES('W-001','舊工單','R-001',?,?,?)",
                ("backlog", store.now(), store.now()))
        self._strip_to_legacy(first)

        second = self._reopen()          # **不拋例外就是過**
        conn = second.conn
        tables = {row["name"] for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()}
        self.assertIn(self.NEW_TABLE, tables, "design_arena 沒有補回來")
        for table, column in self.NEW_COLUMNS:
            columns = {row["name"] for row in conn.execute(
                "PRAGMA table_info(%s)" % table).fetchall()}
            self.assertIn(column, columns, "%s.%s 沒有補回來" % (table, column))

        row = conn.execute(
            "SELECT title, last_side_effect_at, stuck_flag FROM works"
            " WHERE id = 'W-001'").fetchone()
        self.assertIsNotNone(row, "舊工單不見了")
        self.assertEqual("舊工單", row["title"])
        self.assertIsNone(row["last_side_effect_at"], "舊工單的副作用時間必須留空")
        self.assertEqual(0, row["stuck_flag"], "舊工單預設不是卡住")


class CheckArenaReturnTest(unittest.TestCase):
    """`check_arena_return`：競賽回傳少了哪幾欄。"""

    def test_complete_payload_is_accepted(self):
        """版本與方法都在 → 沒有缺漏。"""
        self.assertEqual(
            [], workflow.check_arena_return({"version": "v1", "method": "讀了程式碼"}),
        )

    def test_missing_version(self):
        """缺版本 → 缺漏清單只有 version。"""
        self.assertEqual(
            ["version"], workflow.check_arena_return({"method": "讀了程式碼"}),
        )

    def test_missing_method(self):
        """缺方法 → 缺漏清單只有 method。"""
        self.assertEqual(
            ["method"], workflow.check_arena_return({"version": "v1"}),
        )

    def test_missing_both(self):
        """兩者都缺 → 兩個都列。"""
        self.assertEqual(
            ["version", "method"], workflow.check_arena_return({}),
        )

    def test_empty_string_counts_as_missing(self):
        """空字串視同缺失——引擎不准猜版本、補方法。"""
        self.assertEqual(
            ["version", "method"],
            workflow.check_arena_return({"version": "  ", "method": ""}),
        )

    def test_non_dict_payload(self):
        """整份不是物件 → 兩欄都算缺（整份丟棄，不進退件預算）。"""
        self.assertEqual(
            ["version", "method"], workflow.check_arena_return(["v1", "讀了程式碼"]),
        )


class GapCodeTripleTest(unittest.TestCase):
    """缺口代碼三件套：常數、說明文字、觸發處。"""

    def test_constant_defined(self):
        """常數要在 `workflow.py` 定義。"""
        self.assertEqual(
            "dispatch.return_incomplete", workflow.GAP_DISPATCH_RETURN_INCOMPLETE,
        )

    def test_hint_explains_how_to_fix(self):
        """說明文字要寫明缺什麼、怎麼補——只寫「格式錯誤」不算。"""
        hint = workflow.GAP_HINTS.get(workflow.GAP_DISPATCH_RETURN_INCOMPLETE, "")
        self.assertTrue(hint, "dispatch.return_incomplete 沒有 GAP_HINTS 說明")
        self.assertIn("version", hint, "說明要點名缺版本號")
        self.assertIn("method", hint, "說明要點名缺方法")
        self.assertIn("重交", hint, "說明要寫明怎麼補（補齊整份重交）")

    def test_hint_is_used_somewhere(self):
        """說明要在程式碼裡被用到——沒有觸發處的三件套不算齊。

        **觸發處**（競賽交件缺版本／方法就整份丟棄）在 10.7 的競賽交件處理處接線；
        那一批會先寫紅的斷言（查 `engine.py` 有沒有回傳這個代碼），再寫程式。
        """
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        workflow_source = _read_source(os.path.join(root, "fbf_engine", "workflow.py"))
        self.assertGreaterEqual(
            workflow_source.count("GAP_DISPATCH_RETURN_INCOMPLETE"), 2,
            "缺口代碼要在 workflow.py 裡出現至少兩次（定義、說明）",
        )


if __name__ == "__main__":
    unittest.main()
