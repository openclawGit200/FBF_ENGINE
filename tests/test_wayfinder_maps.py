"""**探路層：地圖與迷霧的資料形狀**（2026-12-31 完整規劃 §3.1a／§3.2a）。

**這組測試守什麼**：探路階段有兩個概念要先站穩——
**地圖**（這趟旅程要去哪、走到哪了）與**迷霧**（已知的未知）。

**這個檔只驗表形狀**：欄位齊不齊、預設值對不對、外鍵有沒有真的擋。
§3.2b 的守衛（`out_of_scope` 永不畢業、畢業必須同時寫票編號）屬於後續施工項目，
**這裡不實作那些行為**，只把「表長什麼樣」釘死。

**紅燈怎麼來的**：`maps`／`fog_items` 還沒建表 → 查欄位就炸；
`requirements.map_id` 沒有遷移 → 舊資料庫開不起來。
"""
from __future__ import annotations

import shutil
import sqlite3
import tempfile
import unittest

from fbf_engine import engine, store

#: `maps` 表的欄位（規格 §3.1a 逐字照抄）。
MAP_COLUMNS = (
    "id", "destination", "notes", "status", "project_code", "created_at", "updated_at",
)

#: `maps.status` 的合法值（規格 §3.1a：charting 畫圖中／walking 行進中／cleared 已清空／abandoned 放棄）。
MAP_STATUSES = ("charting", "walking", "cleared", "abandoned")

#: `fog_items` 表的欄位（規格 §3.2a 逐字照抄）。
FOG_COLUMNS = (
    "id", "map_id", "description", "status", "graduated_to_ticket_id", "reason",
    "created_at", "updated_at",
)

#: `fog_items.status` 的合法值（規格 §3.2a：fog 迷霧中／graduated 已畢業／out_of_scope 確定不做）。
FOG_STATUSES = ("fog", "graduated", "out_of_scope")

#: 第二期新增的表（拿掉＝回到第二期之前的 schema）。
NEW_TABLES = ("maps", "fog_items", "decision_tickets", "ticket_blocks")


def _columns(conn: sqlite3.Connection, table: str) -> set:
    return {row["name"] for row in conn.execute("PRAGMA table_info(%s)" % table)}


def _tables(conn: sqlite3.Connection) -> set:
    return {row["name"] for row in conn.execute(
        "SELECT name FROM sqlite_master WHERE type = 'table'")}


class WayfinderMapSchemaTest(unittest.TestCase):
    """`maps` 與 `fog_items`：欄位齊不齊、預設值對不對。"""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="fbf-wayfinder-maps-")
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        # **用協調器自己的連線**——同一個檔案開兩條連線會互相鎖。
        self.coordinator = engine.Coordinator(self.tmp)
        self.addCleanup(self.coordinator.close)
        self.conn = self.coordinator.conn

    def _insert_map(self, map_id="MAP-001", status=None):
        with store.tx(self.conn):
            if status is None:
                self.conn.execute(
                    "INSERT INTO maps(id, destination, created_at, updated_at)"
                    " VALUES (?, ?, ?, ?)",
                    (map_id, "走完要拿到什麼", store.now(), store.now()))
            else:
                self.conn.execute(
                    "INSERT INTO maps(id, destination, status, created_at, updated_at)"
                    " VALUES (?, ?, ?, ?, ?)",
                    (map_id, "走完要拿到什麼", status, store.now(), store.now()))
        return map_id

    # --- §3.1a 地圖表 ---

    def test_maps_table_has_all_columns(self):
        """地圖表的欄位要齊（規格 §3.1a 逐字照抄）。"""
        columns = _columns(self.conn, "maps")
        for column in MAP_COLUMNS:
            self.assertIn(column, columns, "maps 表少了 %s 欄位" % column)

    def test_maps_defaults(self):
        """不給的欄位要有預設值：status='charting'、notes=''。"""
        self._insert_map()
        row = self.conn.execute(
            "SELECT * FROM maps WHERE id = 'MAP-001'").fetchone()
        self.assertEqual("charting", row["status"])
        self.assertEqual("", row["notes"])
        self.assertIsNone(row["project_code"])

    def test_maps_status_value_domain(self):
        """`maps.status` 的合法值域照規格（charting／walking／cleared／abandoned）。"""
        self.assertEqual(("charting", "walking", "cleared", "abandoned"), MAP_STATUSES)
        self.assertIn("charting", MAP_STATUSES)
        for index, status in enumerate(MAP_STATUSES):
            map_id = "MAP-1%02d" % index
            self._insert_map(map_id, status=status)
            row = self.conn.execute(
                "SELECT status FROM maps WHERE id = ?", (map_id,)).fetchone()
            self.assertEqual(status, row["status"])

    def test_maps_has_no_settled_decisions_column(self):
        """**已定決策不另存**：單一真相在決策票上，`maps` 不准有這類欄位。"""
        columns = _columns(self.conn, "maps")
        for column in ("decided_decisions", "decisions", "settled_decisions", "resolved_decisions"):
            self.assertNotIn(column, columns,
                             "maps 不准存已定決策（查已解決的決策票即時生成清單）")

    def test_map_numbering_comes_from_counter(self):
        """地圖編號由 `counters` 產生，形狀是 MAP-001。"""
        with store.tx(self.conn):
            first = store.next_id(self.conn, "map", "MAP", 3)
            second = store.next_id(self.conn, "map", "MAP", 3)
        self.assertEqual("MAP-001", first)
        self.assertEqual("MAP-002", second)

    # --- §3.1a 需求與地圖的關聯 ---

    def test_requirements_has_map_id_column(self):
        """需求要記得住自己掛哪張地圖（欄位在遷移清單裡）。"""
        self.assertIn("map_id", _columns(self.conn, "requirements"))

    def test_requirements_map_id_is_nullable(self):
        """一條需求最多掛一張地圖 → 沒掛地圖的需求是 NULL（不是空字串）。"""
        with store.tx(self.conn):
            self.conn.execute(
                "INSERT INTO requirements(id, text, success_criterion, created_at)"
                " VALUES ('R-001', '做東西', '做出來', ?)", (store.now(),))
            self.conn.execute(
                "INSERT INTO requirements(id, text, success_criterion, map_id, created_at)"
                " VALUES ('R-002', '做東西', '做出來', 'MAP-001', ?)", (store.now(),))
        rows = self.conn.execute(
            "SELECT id, map_id FROM requirements ORDER BY id").fetchall()
        self.assertIsNone(rows[0]["map_id"])
        self.assertEqual("MAP-001", rows[1]["map_id"])

    # --- §3.2a 迷霧表 ---

    def test_fog_items_table_has_all_columns(self):
        """迷霧表的欄位要齊（規格 §3.2a 逐字照抄）。"""
        columns = _columns(self.conn, "fog_items")
        for column in FOG_COLUMNS:
            self.assertIn(column, columns, "fog_items 表少了 %s 欄位" % column)

    def test_fog_items_defaults(self):
        """不給的欄位要有預設值：status='fog'、reason=''。"""
        map_id = self._insert_map()
        with store.tx(self.conn):
            self.conn.execute(
                "INSERT INTO fog_items(map_id, description, created_at, updated_at)"
                " VALUES (?, ?, ?, ?)",
                (map_id, "看不清的是什麼", store.now(), store.now()))
        row = self.conn.execute(
            "SELECT * FROM fog_items ORDER BY id DESC LIMIT 1").fetchone()
        self.assertEqual("fog", row["status"])
        self.assertEqual("", row["reason"])
        self.assertIsNone(row["graduated_to_ticket_id"])

    def test_fog_items_status_value_domain(self):
        """`fog_items.status` 的合法值域照規格（fog／graduated／out_of_scope）。"""
        self.assertEqual(("fog", "graduated", "out_of_scope"), FOG_STATUSES)
        self.assertIn("fog", FOG_STATUSES)
        map_id = self._insert_map()
        for index, status in enumerate(FOG_STATUSES):
            with store.tx(self.conn):
                self.conn.execute(
                    "INSERT INTO fog_items(map_id, description, status, created_at, updated_at)"
                    " VALUES (?, ?, ?, ?, ?)",
                    (map_id, "第 %d 個未知" % index, status, store.now(), store.now()))
            row = self.conn.execute(
                "SELECT status FROM fog_items ORDER BY id DESC LIMIT 1").fetchone()
            self.assertEqual(status, row["status"])

    def test_fog_items_requires_existing_map(self):
        """迷霧掛在地圖上 → 外鍵要真的擋（地圖不存在就不准插）。"""
        with store.tx(self.conn):
            with self.assertRaises(sqlite3.IntegrityError):
                self.conn.execute(
                    "INSERT INTO fog_items(map_id, description, created_at, updated_at)"
                    " VALUES ('MAP-404', '幽靈地圖的迷霧', ?, ?)",
                    (store.now(), store.now()))

    # --- 舊資料庫 ---

    def _legacy_db(self) -> str:
        """造一個「第二期之前」的資料庫：沒有這四張表、需求沒有 map_id。"""
        legacy = tempfile.mkdtemp(prefix="fbf-wayfinder-legacy-")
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
        # 拿掉第二期的東西 → 回到第二期之前的形狀（先子表後父表）。
        for table in ("ticket_blocks", "decision_tickets", "fog_items", "maps"):
            conn.execute("DROP TABLE IF EXISTS %s" % table)
        conn.execute("ALTER TABLE requirements DROP COLUMN map_id")
        conn.commit()
        conn.close()
        return legacy

    def test_legacy_db_opens_without_error(self):
        """舊資料庫開新版不炸（不拋例外就是過）。"""
        legacy = self._legacy_db()
        conn = store.connect(legacy)
        self.addCleanup(conn.close)
        store.init_db(conn)

    def test_legacy_upgrade_creates_new_tables(self):
        """新表自動補齊（不是報錯、不是要人手動升級）。"""
        legacy = self._legacy_db()
        conn = store.connect(legacy)
        self.addCleanup(conn.close)
        store.init_db(conn)
        tables = _tables(conn)
        for table in NEW_TABLES:
            self.assertIn(table, tables, "%s 沒有補回來" % table)

    def test_legacy_upgrade_restores_map_id_column(self):
        """需求的地圖欄位補回來。"""
        legacy = self._legacy_db()
        conn = store.connect(legacy)
        self.addCleanup(conn.close)
        store.init_db(conn)
        self.assertIn("map_id", _columns(conn, "requirements"))

    def test_legacy_old_rows_are_readable(self):
        """**舊資料不被回頭清算**：舊需求讀得出來，且沒被塞進地圖。"""
        legacy = self._legacy_db()
        conn = store.connect(legacy)
        self.addCleanup(conn.close)
        store.init_db(conn)
        row = conn.execute(
            "SELECT id, text, map_id FROM requirements WHERE id = 'R-900'").fetchone()
        self.assertIsNotNone(row, "舊需求不見了")
        self.assertEqual("舊需求", row["text"])
        self.assertIsNone(row["map_id"], "舊需求不該被回頭掛上地圖")


if __name__ == "__main__":
    unittest.main()
