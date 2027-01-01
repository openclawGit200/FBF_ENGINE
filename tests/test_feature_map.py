"""**功能地圖表（feature_map）的資料形狀**（2026-12-31 完整規劃 §10.4a）。

**這組測試守什麼**：地圖不是文件裝飾，是維護時逐項實走的清單——
走得通才算已驗證，走不通就明說到不了或被擋住，
不准用「程式碼看起來有這個功能」代替實走。
所以這張表要能記住：功能是什麼、從哪裡走到、做了什麼動作、
做完看得到什麼、留下什麼副作用、上次實走證明是什麼時候。

**這個檔驗三件事**：
1. **表形狀**（§10.4a）：欄位齊不齊、預設值對不對、可空欄位是不是真的可空、
   **狀態四個值域**、索引有沒有、`tasks` 的兩個新欄位有沒有。
2. **交件守衛**（§10.4b）：證明五件缺一不可、到不了要說清楚、狀態值域與重名。
3. **維護流程與警告**（§10.4c／§10.4d／§10.4e）：兩波派工、落表、過期警告、
   看板資料、提示詞關鍵句。

**紅燈怎麼來的**：`feature_map` 還沒建表 → 查欄位就炸；
`tasks` 沒有那兩個欄位 → 掃描棒不知道對應哪一列地圖、屬於哪一次維護；
守衛與派工還沒接上 → 交件過不了、棒派不出去。
"""
from __future__ import annotations

import inspect
import os
import shutil
import sqlite3
import subprocess
import tempfile
import time
import unittest

from fbf_engine import dashboard, engine, mcp_server, project, prompts, store, workflow
from tests.test_fbf_engine import Harness

#: `feature_map` 表的欄位（規格 §10.4a 逐字照抄，一個字都不能改）。
FEATURE_MAP_COLUMNS = (
    "id", "feature", "sub_features", "reach_path", "operation",
    "observable_end_state", "side_effects", "last_verified_at", "status",
    "unreachable_reason", "project_code", "updated_at",
)

#: 狀態四個值域（規格 §10.4a 寫死）：
#: `verified` 已實走證明且未過期／`stale` 未證明或已過期或路徑已漂移／
#: `unreachable` 以目前前置條件到不了／`blocked` 路徑走得到但操作失敗或結果不符。
FEATURE_MAP_STATUSES = ("verified", "stale", "unreachable", "blocked")

#: `tasks` 的兩個新欄位（規格 §10.4a）。
TASK_NEW_COLUMNS = (
    ("feature_map_id", "INTEGER"),
    ("feature_map_run", "TEXT"),
)


def _columns(conn: sqlite3.Connection, table: str) -> set:
    return {row["name"] for row in conn.execute("PRAGMA table_info(%s)" % table)}


def _column_info(conn: sqlite3.Connection, table: str) -> dict:
    return {row["name"]: row for row in conn.execute("PRAGMA table_info(%s)" % table)}


def _tables(conn: sqlite3.Connection) -> set:
    return {row["name"] for row in conn.execute(
        "SELECT name FROM sqlite_master WHERE type = 'table'")}


def _indexes(conn: sqlite3.Connection, table: str) -> set:
    return {row["name"] for row in conn.execute(
        "SELECT name FROM sqlite_master WHERE type = 'index' AND tbl_name = ?",
        (table,))}


class FeatureMapSchemaTest(unittest.TestCase):
    """`feature_map`：欄位齊不齊、預設值對不對、可空與必填是不是真的那樣。"""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="fbf-feature-map-")
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        # **用協調器自己的連線**——同一個檔案開兩條連線會互相鎖。
        self.coordinator = engine.Coordinator(self.tmp)
        self.addCleanup(self.coordinator.close)
        self.conn = self.coordinator.conn

    def _base_row(self) -> dict:
        """一列地圖的必填欄位（可空欄位故意不給 → 要塞得進去）。"""
        return {
            "feature": "匯出月報表",
            "reach_path": "後台 → 報表 → 選月份 → 按匯出",
            "operation": "選月份後按匯出",
            "observable_end_state": "下載到檔案，檔名含月份，列數與畫面總數相同",
            "project_code": "PRJ-000001",
            "updated_at": store.now(),
        }

    def _insert(self, row: dict) -> None:
        columns = ", ".join(row)
        placeholders = ", ".join("?" for _ in row)
        with store.tx(self.conn):
            self.conn.execute(
                "INSERT INTO feature_map(%s) VALUES (%s)" % (columns, placeholders),
                tuple(row.values()))

    # --- 欄位與預設值 ---

    def test_feature_map_table_has_all_columns(self):
        """地圖表的欄位要齊（規格 §10.4a 逐字照抄）。"""
        columns = _columns(self.conn, "feature_map")
        for column in FEATURE_MAP_COLUMNS:
            self.assertIn(column, columns, "feature_map 表少了 %s 欄位" % column)

    def test_feature_map_defaults(self):
        """不給的欄位要有預設值：status='stale'、sub_features='[]'、side_effects='[]'。"""
        self._insert(self._base_row())
        row = self.conn.execute(
            "SELECT status, sub_features, side_effects FROM feature_map"
            " ORDER BY id DESC LIMIT 1").fetchone()
        self.assertEqual("stale", row["status"])
        self.assertEqual("[]", row["sub_features"])
        self.assertEqual("[]", row["side_effects"])

    def test_feature_map_optional_columns_are_nullable(self):
        """`last_verified_at`／`unreachable_reason` 真的可空。"""
        self._insert(self._base_row())
        row = self.conn.execute(
            "SELECT last_verified_at, unreachable_reason FROM feature_map"
            " ORDER BY id DESC LIMIT 1").fetchone()
        self.assertIsNone(row["last_verified_at"])
        self.assertIsNone(row["unreachable_reason"])

    def test_feature_map_project_code_is_required(self):
        """`project_code` 必填：缺了 → 資料庫直接擋下來。"""
        row = {key: value for key, value in self._base_row().items()
               if key != "project_code"}
        with self.assertRaises(sqlite3.IntegrityError,
                               msg="project_code 缺了居然收得進去"):
            self._insert(row)

    # --- 狀態值域 ---

    def test_feature_map_status_value_domain(self):
        """**狀態四個值域**：verified／stale／unreachable／blocked。"""
        self.assertEqual(("verified", "stale", "unreachable", "blocked"),
                         FEATURE_MAP_STATUSES)
        for index, status in enumerate(FEATURE_MAP_STATUSES):
            row = self._base_row()
            row["feature"] = "功能-%d" % index
            row["status"] = status
            self._insert(row)
            got = self.conn.execute(
                "SELECT status FROM feature_map WHERE feature = ?",
                ("功能-%d" % index,)).fetchone()
            self.assertEqual(status, got["status"])

    def test_feature_map_keeps_every_field(self):
        """填了就要留得住：路徑、結果狀態、副作用與實走證明時間都讀得回來。"""
        row = self._base_row()
        row.update({
            "sub_features": '["月報", "季報"]',
            "side_effects": '["寫入 reports 資料表"]',
            "last_verified_at": store.now(),
            "status": "verified",
            "unreachable_reason": None,
        })
        self._insert(row)
        got = self.conn.execute(
            "SELECT * FROM feature_map ORDER BY id DESC LIMIT 1").fetchone()
        self.assertEqual("匯出月報表", got["feature"])
        self.assertEqual('["月報", "季報"]', got["sub_features"])
        self.assertEqual("後台 → 報表 → 選月份 → 按匯出", got["reach_path"])
        self.assertEqual("選月份後按匯出", got["operation"])
        self.assertEqual("下載到檔案，檔名含月份，列數與畫面總數相同",
                         got["observable_end_state"])
        self.assertEqual('["寫入 reports 資料表"]', got["side_effects"])
        self.assertIsNotNone(got["last_verified_at"])
        self.assertEqual("verified", got["status"])
        self.assertEqual("PRJ-000001", got["project_code"])

    # --- 索引 ---

    def test_feature_map_index_exists(self):
        """(project_code, status) 的索引要有——逐輪逐狀態查地圖是常態。"""
        self.assertIn("idx_feature_map_project", _indexes(self.conn, "feature_map"))

    # --- tasks 的兩個新欄位 ---

    def test_tasks_new_columns_exist(self):
        """`tasks` 的兩個新欄位要存在，型別與規格一致。"""
        info = _column_info(self.conn, "tasks")
        for column, definition in TASK_NEW_COLUMNS:
            self.assertIn(column, info, "tasks 表少了 %s 欄位" % column)
            self.assertEqual(definition, info[column]["type"])

    def test_tasks_new_columns_are_nullable(self):
        """兩個新欄位可空：沒有地圖的工單照舊（不回填、不追溯）。"""
        info = _column_info(self.conn, "tasks")
        for column, _definition in TASK_NEW_COLUMNS:
            self.assertEqual(0, info[column]["notnull"],
                             "%s 不該是 NOT NULL" % column)
        with store.tx(self.conn):
            self.conn.execute(
                "INSERT INTO tasks(id, stage, created_at, updated_at)"
                " VALUES ('T-001', 'build', ?, ?)", (store.now(), store.now()))
        row = self.conn.execute(
            "SELECT feature_map_id, feature_map_run FROM tasks WHERE id = 'T-001'"
        ).fetchone()
        self.assertIsNone(row["feature_map_id"])
        self.assertIsNone(row["feature_map_run"])

    # --- 舊資料庫 ---

    def _legacy_db(self) -> str:
        """造一個「功能地圖之前」的資料庫：沒有 `feature_map` 表，`tasks` 少兩欄。"""
        legacy = tempfile.mkdtemp(prefix="fbf-feature-map-legacy-")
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
            conn.execute(
                "INSERT INTO tasks(id, stage, created_at, updated_at)"
                " VALUES ('T-900', 'build', ?, ?)", (store.now(), store.now()))
        conn.execute("DROP TABLE IF EXISTS feature_map")
        for column, _definition in TASK_NEW_COLUMNS:
            conn.execute("ALTER TABLE tasks DROP COLUMN %s" % column)
        conn.commit()
        conn.close()
        return legacy

    def test_legacy_db_opens_without_error(self):
        """舊資料庫開新版不炸（不拋例外就是過）。"""
        legacy = self._legacy_db()
        conn = store.connect(legacy)
        self.addCleanup(conn.close)
        store.init_db(conn)

    def test_legacy_upgrade_creates_feature_map_table(self):
        """新表自動補齊（不是報錯、不是要人手動升級）。"""
        legacy = self._legacy_db()
        conn = store.connect(legacy)
        self.addCleanup(conn.close)
        store.init_db(conn)
        self.assertIn("feature_map", _tables(conn))
        for column in FEATURE_MAP_COLUMNS:
            self.assertIn(column, _columns(conn, "feature_map"),
                          "feature_map.%s 沒有補回來" % column)
        self.assertIn("idx_feature_map_project", _indexes(conn, "feature_map"))

    def test_legacy_upgrade_restores_tasks_columns(self):
        """`tasks` 的兩個新欄位自動補回來（型別照規格）。"""
        legacy = self._legacy_db()
        conn = store.connect(legacy)
        self.addCleanup(conn.close)
        store.init_db(conn)
        info = _column_info(conn, "tasks")
        for column, definition in TASK_NEW_COLUMNS:
            self.assertIn(column, info, "tasks.%s 沒有補回來" % column)
            self.assertEqual(definition, info[column]["type"])

    def test_legacy_old_rows_are_readable(self):
        """**舊資料不被回頭清算**：舊工單讀得出來，地圖空著是合法狀態。"""
        legacy = self._legacy_db()
        conn = store.connect(legacy)
        self.addCleanup(conn.close)
        store.init_db(conn)
        row = conn.execute(
            "SELECT id, title FROM works WHERE id = 'W-900'").fetchone()
        self.assertIsNotNone(row, "舊工單不見了")
        self.assertEqual("舊工單", row["title"])
        task = conn.execute(
            "SELECT id, feature_map_id, feature_map_run FROM tasks WHERE id = 'T-900'"
        ).fetchone()
        self.assertIsNotNone(task, "舊工單棒不見了")
        self.assertIsNone(task["feature_map_id"])
        self.assertIsNone(task["feature_map_run"])
        count = conn.execute("SELECT COUNT(*) AS n FROM feature_map").fetchone()["n"]
        self.assertEqual(0, count, "舊資料不該被回頭塞進地圖")


class FeatureMapProofGuardTest(unittest.TestCase):
    """**證明標準與交件契約**（規格 §10.4b）。

    **這組測試守什麼**：標了 `verified` 就要交出實走證明——
    **入口、步驟、動作、實際結果、副作用核對、第二視角**缺任何一件就退件；
    `matches` 為假不准標 `verified`；走不到就要說清楚缺哪個前置、實際走過哪幾條路。
    """

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="fbf-feature-map-guard-")
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.coordinator = engine.Coordinator(self.tmp)
        self.addCleanup(self.coordinator.close)
        self.conn = self.coordinator.conn
        #: **專案代碼要真的存在**——同輪重名的比對要靠它。
        self.code = project.current_code(self.conn)

    # --- 共用的交件樣板 ---------------------------------------------

    def _proof(self, **over):
        proof = {
            "entry": "後台 → 報表",
            "steps": ["進後台", "點報表", "選月份"],
            "action": "選月份後按匯出",
            "observed_end_state": "下載到檔案，列數與畫面總數相同",
            "side_effects_observed": ["查 reports 表：12 列"],
            "second_view": {"method": "資料庫唯讀查詢",
                            "readback": "reports 表 12 列",
                            "matches": True},
        }
        proof.update(over)
        return proof

    def _row(self, **over):
        row = {
            "feature_map_id": None,
            "status": "verified",
            "feature": "匯出月報表",
            "sub_features": ["月報"],
            "reach_path": "後台 → 報表 → 選月份 → 按匯出",
            "operation": "選月份後按匯出",
            "observable_end_state": "下載到檔案，列數與畫面總數相同",
            "side_effects": ["寫入 reports 資料表"],
            "proof": self._proof(),
            "prerequisite": "",
            "attempted_paths": [],
        }
        row.update(over)
        return row

    def _payload(self, rows, outcome="clean", changed_files=None, summary=""):
        return {"task_id": "T-000001", "outcome": outcome,
                "rows": list(rows), "changed_files": list(changed_files or []),
                "summary": summary}

    def _gaps(self, payload):
        return workflow.feature_map_gaps(self.conn, payload, wave="maintenance")

    def _codes(self, payload):
        return [gap["code"] for gap in self._gaps(payload)]

    def _fields(self, payload):
        return [gap["field"] for gap in self._gaps(payload)]

    # --- 守衛一：證明五件 --------------------------------------------

    def test_verified_without_second_view_is_rejected(self):
        """**缺第二視角**（只靠第一視角不算證明）→ 退件，缺口代碼要對。"""
        proof = self._proof()
        proof.pop("second_view")
        payload = self._payload([self._row(proof=proof)])
        self.assertIn(workflow.GAP_FEATURE_MAP_PROOF_INCOMPLETE,
                      self._codes(payload))
        self.assertIn("proof.second_view", self._fields(payload))

    def test_verified_with_false_matches_is_rejected(self):
        """**`matches` 為假** → 不准標 `verified`。"""
        proof = self._proof(second_view={"method": "資料庫唯讀查詢",
                                          "readback": "reports 表 12 列",
                                          "matches": False})
        payload = self._payload([self._row(proof=proof)])
        self.assertIn(workflow.GAP_FEATURE_MAP_PROOF_INCOMPLETE,
                      self._codes(payload))
        self.assertIn("proof.second_view.matches", self._fields(payload))

    def test_verified_without_proof_is_rejected(self):
        """**根本沒附 `proof`** → 退件。"""
        payload = self._payload([self._row(proof=None)])
        self.assertIn(workflow.GAP_FEATURE_MAP_PROOF_INCOMPLETE,
                      self._codes(payload))

    def test_verified_missing_any_proof_part_is_rejected(self):
        """**證明五件缺任何一件都不准過**（逐件各測一次）。"""
        for field in workflow.FEATURE_MAP_PROOF_FIELDS:
            with self.subTest(field=field):
                proof = self._proof()
                proof.pop(field)
                payload = self._payload([self._row(proof=proof)])
                self.assertIn(workflow.GAP_FEATURE_MAP_PROOF_INCOMPLETE,
                              self._codes(payload),
                              "缺 %s 竟然過了" % field)

    def test_verified_missing_second_view_part_is_rejected(self):
        """**第二視角三欄**缺任何一欄都不准過。"""
        for field in workflow.FEATURE_MAP_SECOND_VIEW_FIELDS:
            with self.subTest(field=field):
                second = dict(self._proof()["second_view"])
                second.pop(field)
                payload = self._payload([
                    self._row(proof=self._proof(second_view=second))])
                self.assertIn(workflow.GAP_FEATURE_MAP_PROOF_INCOMPLETE,
                              self._codes(payload),
                              "第二視角缺 %s 竟然過了" % field)

    def test_complete_proof_passes(self):
        """**五件齊全 → 通過**（沒有缺口）。"""
        self.assertEqual([], self._gaps(self._payload([self._row()])))

    # --- 守衛二：到不了要說清楚 --------------------------------------

    def test_unreachable_without_prerequisite_is_rejected(self):
        """**`unreachable` 缺前置** → 退件。"""
        payload = self._payload([self._row(
            status="unreachable", prerequisite="", proof=None,
            attempted_paths=["後台 → 報表（停在權限不足）"])])
        self.assertIn(workflow.GAP_FEATURE_MAP_UNREACHABLE_NO_REASON,
                      self._codes(payload))
        self.assertIn("prerequisite", self._fields(payload))

    def test_unreachable_without_attempted_paths_is_rejected(self):
        """**`unreachable` 缺嘗試路徑** → 退件（不准用「無法測試」帶過）。"""
        payload = self._payload([self._row(
            status="unreachable", prerequisite="缺管理員帳號", proof=None,
            attempted_paths=[])])
        self.assertIn(workflow.GAP_FEATURE_MAP_UNREACHABLE_NO_REASON,
                      self._codes(payload))
        self.assertIn("attempted_paths", self._fields(payload))

    def test_unreachable_with_both_passes(self):
        """**兩者齊全 → 通過**。"""
        payload = self._payload([self._row(
            status="unreachable", proof=None,
            prerequisite="缺管理員帳號",
            attempted_paths=["後台 → 報表（停在權限不足）"])])
        self.assertEqual([], self._gaps(payload))

    def test_blocked_without_reason_is_rejected(self):
        """**`blocked` 缺原因** → 退件（原因寫在 `prerequisite` 欄位）。"""
        payload = self._payload([self._row(
            status="blocked", proof=None, prerequisite="")])
        self.assertIn(workflow.GAP_FEATURE_MAP_UNREACHABLE_NO_REASON,
                      self._codes(payload))

    def test_blocked_with_reason_passes(self):
        """**`blocked` 有原因 → 通過**。"""
        payload = self._payload([self._row(
            status="blocked", proof=None,
            prerequisite="按匯出後沒有檔案下載")])
        self.assertEqual([], self._gaps(payload))

    # --- 守衛三：狀態值域／重名／副作用 -------------------------------

    def test_invalid_status_is_rejected(self):
        """**非法 `status`** → 退件（只有四個合法值）。"""
        payload = self._payload([self._row(status="ok")])
        self.assertIn(workflow.GAP_FEATURE_MAP_STATUS_INVALID,
                      self._codes(payload))
        self.assertIn("status", self._fields(payload))

    def test_duplicate_feature_in_same_payload_is_rejected(self):
        """**同一輪裡功能重名** → 退件。"""
        payload = self._payload([self._row(), self._row()])
        self.assertIn(workflow.GAP_FEATURE_MAP_STATUS_INVALID,
                      self._codes(payload))
        self.assertIn("feature", self._fields(payload))

    def test_duplicate_feature_with_existing_row_is_rejected(self):
        """**跟地圖上既有的列重名** → 退件（同一個 `project_code` 內唯一）。"""
        with store.tx(self.conn):
            self.conn.execute(
                "INSERT INTO feature_map(feature, reach_path, operation,"
                " observable_end_state, side_effects, status, project_code,"
                " updated_at) VALUES (?,?,?,?,?,?,?,?)",
                ("匯出月報表", "後台 → 報表", "按匯出", "下載到檔案",
                 '["寫入 reports 表"]', "stale", self.code, store.now()))
        payload = self._payload([self._row()])
        self.assertIn(workflow.GAP_FEATURE_MAP_STATUS_INVALID,
                      self._codes(payload))

    def test_empty_side_effects_is_rejected(self):
        """**副作用空陣列** → 退件（不准用空陣列蒙混）。"""
        payload = self._payload([self._row(side_effects=[])])
        self.assertIn(workflow.GAP_FEATURE_MAP_STATUS_INVALID,
                      self._codes(payload))
        self.assertIn("side_effects", self._fields(payload))

    def test_side_effects_writing_none_passes(self):
        """**確定沒有副作用也要寫一筆「無」** → 通過。"""
        payload = self._payload([self._row(side_effects=["無"])])
        self.assertEqual([], self._gaps(payload))

    # --- 交件形狀：掃描波 --------------------------------------------

    def test_scan_payload_with_bad_drift_is_rejected(self):
        """**掃描交件的 `drift` 只能是三值** → 形狀錯就退件。"""
        with self.assertRaises(ValueError):
            workflow.feature_map_gaps(
                self.conn, {"task_id": "T-1", "feature_map_id": 1,
                            "drift": "drifted", "detail": "哪裡不符"},
                wave="scan")

    def test_scan_payload_without_detail_is_rejected(self):
        """**`drift` 不是 `none` 時 `detail` 必填**。"""
        with self.assertRaises(ValueError):
            workflow.feature_map_gaps(
                self.conn, {"task_id": "T-1", "feature_map_id": 1,
                            "drift": "changed", "detail": ""},
                wave="scan")

    def test_scan_payload_shape_passes(self):
        """**掃描交件形狀對 → 通過**。"""
        self.assertEqual([], workflow.feature_map_gaps(
            self.conn, {"task_id": "T-1", "feature_map_id": 1,
                        "drift": "none", "detail": ""},
            wave="scan"))

    # --- 工具註冊（§10.4b 的交件入口）--------------------------------

    def test_two_feature_map_tools_are_registered(self):
        """**兩個交件工具要掛上 MCP**（形狀比照既有工具）。"""
        by_name = {tool["name"]: tool for tool in mcp_server.TOOLS}
        for name in ("fbflow_feature_map_scan_complete",
                     "fbflow_feature_map_complete"):
            self.assertIn(name, by_name, "少了工具 %s" % name)
            tool = by_name[name]
            self.assertIn("task_id", tool["allowed"])
            self.assertIn("task_id", tool["required"])

    def test_feature_map_tools_have_handlers(self):
        """**工具名對應得到處理函式**（`fbflow_` 去掉後是 `_tool_` 開頭）。"""
        server = mcp_server.MCPServer()
        for name in ("feature_map_scan_complete", "feature_map_complete"):
            self.assertTrue(hasattr(server, "_tool_" + name),
                            "少了處理函式 _tool_%s" % name)


class FeatureMapHarness(Harness):
    """**功能地圖的引擎層測試基座**。

    **多給一個席位**（THINKER／PLANNER 各一個）：引擎的 tick 會派別的棒
    （設計決策回報之類的）→ 席位被占住 → 功能地圖的棒就派不出去 →
    測不出本來要測的東西。

    **需求留著訪談紀錄**：這樣第一趟 tick 不會拆單 → 不會生出進行中的工單棒
    → 「有工單進行中就延後維護」那條規則不會擋住要測的觸發。
    """

    def setUp(self):
        super().setUp()
        with store.tx(self.conn):
            for role, short, sid in (("THINKER", "T2", "ses_thinker2"),
                                     ("PLANNER", "P2", "ses_planner2")):
                self.conn.execute(
                    "INSERT INTO roles(role, short_name, session_id, agent, status,"
                    " project_code, workdir, created_at)"
                    " VALUES (?,?,?,?, 'active','','',?)",
                    (role, short, sid, "opencode", store.now()))
        self._interview()

    # --- 準備 ---------------------------------------------------------

    def _map_row(self, feature="匯出月報表", status="stale",
                 last_verified_at=None):
        """**插一列地圖**（本輪專案代碼）。"""
        code = project.current_code(self.conn)
        with store.tx(self.conn):
            self.conn.execute(
                "INSERT INTO feature_map(feature, sub_features, reach_path,"
                " operation, observable_end_state, side_effects, last_verified_at,"
                " status, project_code, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
                (feature, "[]", "後台 → 報表 → 選月份 → 按匯出", "選月份後按匯出",
                 "下載到檔案，列數與畫面總數相同", '["寫入 reports 資料表"]',
                 last_verified_at, status, code, store.now()))
        return self.conn.execute(
            "SELECT * FROM feature_map ORDER BY id DESC LIMIT 1").fetchone()

    def _close_project(self):
        """**本輪結案了，而且復盤已完成**（結案後自動派的兩個前提）。"""
        code = project.current_code(self.conn)
        with store.tx(self.conn):
            self.conn.execute(
                "INSERT OR IGNORE INTO project_reviews(id, state, version,"
                " review_count, created_at, updated_at) VALUES (?,?,1,1,?,?)",
                (code, workflow.PR_CLOSED, store.now(), store.now()))
            self.conn.execute(
                "UPDATE project_reviews SET state = ?, updated_at = ?"
                " WHERE id = ?", (workflow.PR_CLOSED, store.now(), code))
            self.conn.execute(
                "INSERT OR IGNORE INTO post_close_reviews(id, state, version,"
                " answers, created_at, updated_at) VALUES (?,?,1,'{}',?,?)",
                (project.post_close_id(self.conn), workflow.PCR_ANSWERED,
                 store.now(), store.now()))

    def _maintenance_days_ago(self, days):
        """**「上次維護是 N 天前」**（`feature_map_last_maintenance_at`）。"""
        with store.tx(self.conn):
            store.set_setting(self.conn, engine.SETTING_FM_LAST_MAINTENANCE_AT,
                              store.now(time.time() - days * 86400))

    def _scan_tasks(self):
        return self.conn.execute(
            "SELECT * FROM tasks WHERE stage = ? ORDER BY id",
            (workflow.STAGE_FEATURE_MAP_SCAN,)).fetchall()

    def _maintenance_tasks(self):
        return self.conn.execute(
            "SELECT * FROM tasks WHERE stage = ? ORDER BY id",
            (workflow.STAGE_FEATURE_MAP_MAINTENANCE,)).fetchall()

    def _dispatch_text(self, task_id):
        row = self.conn.execute(
            "SELECT payload FROM outbox WHERE task_id = ? AND kind = 'dispatch'"
            " ORDER BY id DESC LIMIT 1", (task_id,)).fetchone()
        return str(row["payload"] or "") if row else ""

    def _submit_scan(self, task, drift="none", detail=""):
        """**交一棒掃描**（drift 合法 → 引擎收件）。"""
        return self.coordinator.apply_feature_map_scan(
            task["id"], task["assigned_session"],
            {"task_id": task["id"], "feature_map_id": task["feature_map_id"],
             "drift": drift, "detail": detail})

    def _open_maintenance_task(self, run="RUN-TEST"):
        """**開一棒維護**（測試直接造，不經過派工）。"""
        with store.tx(self.conn):
            task_id = store.next_id(self.conn, "tasks", "T", 6)
            self.conn.execute(
                "INSERT INTO tasks(id, work_id, issue_id, milestone_id, stage,"
                " assigned_session, assigned_role, status, created_at, updated_at,"
                " feature_map_id, feature_map_run)"
                " VALUES (?,NULL,NULL,NULL,?,?,?, 'open', ?, ?, NULL, ?)",
                (task_id, workflow.STAGE_FEATURE_MAP_MAINTENANCE, "ses_planner",
                 "PLANNER", store.now(), store.now(), run))
        return task_id

    def _verified_row(self, feature_map_id=None, feature="匯出月報表"):
        """**一列證明齊全的交件列**。"""
        return {
            "feature_map_id": feature_map_id,
            "status": "verified",
            "feature": feature,
            "sub_features": [],
            "reach_path": "後台 → 報表 → 選月份 → 按匯出",
            "operation": "選月份後按匯出",
            "observable_end_state": "下載到檔案，列數與畫面總數相同",
            "side_effects": ["寫入 reports 資料表"],
            "proof": {
                "entry": "後台 → 報表",
                "steps": ["進後台", "點報表", "選月份"],
                "action": "選月份後按匯出",
                "observed_end_state": "下載到檔案，列數與畫面總數相同",
                "side_effects_observed": ["查 reports 表：12 列"],
                "second_view": {"method": "資料庫唯讀查詢",
                                "readback": "reports 表 12 列",
                                "matches": True},
            },
            "prerequisite": "",
            "attempted_paths": [],
        }

    def _maintenance_payload(self, rows, outcome="clean", changed_files=None,
                              summary=""):
        return {"task_id": "T-MAINT", "outcome": outcome, "rows": list(rows),
                "changed_files": list(changed_files or []), "summary": summary}


class FeatureMapTriggerTest(FeatureMapHarness):
    """**維護觸發**（規格 §10.4c）：什麼時候派、什麼時候不派。"""

    def test_close_triggers_scan_dispatch(self):
        """**結案且復盤完成 → 自動派掃描棒**（思考者席位）。"""
        self._map_row()
        self._close_project()
        self.coordinator.tick()
        tasks = self._scan_tasks()
        self.assertEqual(1, len(tasks), "結案後沒有派掃描棒")
        self.assertEqual("THINKER", tasks[0]["assigned_role"])
        self.assertIsNotNone(tasks[0]["feature_map_id"])
        self.assertTrue(tasks[0]["feature_map_run"], "維護編號沒寫進 tasks")

    def test_same_round_is_not_dispatched_twice(self):
        """**同一輪只觸發一次**。"""
        self._map_row()
        self._close_project()
        self.coordinator.tick()
        self.coordinator.tick()
        self.assertEqual(1, len(self._scan_tasks()),
                         "同一輪又派了一次掃描棒")

    def test_31_days_since_maintenance_triggers(self):
        """**距上次維護 31 天 → 派維護**（沒有工單進行中）。"""
        self._map_row()
        self._maintenance_days_ago(31)
        self.coordinator.tick()
        self.assertEqual(1, len(self._scan_tasks()), "31 天沒派維護")

    def test_29_days_since_maintenance_does_not_trigger(self):
        """**29 天不派**（門檻是 30 天，不准自己調）。"""
        self._map_row()
        self._maintenance_days_ago(29)
        self.coordinator.tick()
        self.assertEqual(0, len(self._scan_tasks()), "29 天就派了")

    def test_work_in_flight_defers_maintenance_and_warns(self):
        """**有工單進行中 → 延後，並進健康警告**（代碼 `feature_map.stale`）。"""
        self._map_row()
        self._maintenance_days_ago(31)
        work_id = self.coordinator.create_work(
            "測試工單", "R-001", "做出產物", [{"name": "out.txt"}], "")
        with store.tx(self.conn):
            self.conn.execute(
                "INSERT INTO tasks(id, work_id, issue_id, milestone_id, stage,"
                " assigned_session, assigned_role, status, created_at, updated_at)"
                " VALUES (?,?,NULL,NULL,?,?,?, 'open', ?, ?)",
                ("T-BUSY", work_id, workflow.BUILD, "ses_worker", "WORKER",
                 store.now(), store.now()))
        report = self.coordinator.tick()
        self.assertEqual(0, len(self._scan_tasks()),
                         "有工單在跑還派了維護")
        codes = [problem["code"] for problem in report.get("health", [])]
        self.assertIn(workflow.GAP_FEATURE_MAP_STALE, codes,
                      "延後沒有進健康警告")

    def test_human_skip_stops_dispatch(self):
        """**人宣告跳過維護 → 不再重派**（理由記 journal）。"""
        self._map_row()
        result = self.coordinator.skip_feature_map_maintenance("這輪不維護")
        self.assertTrue(result["ok"])
        self.coordinator.tick()
        self.assertEqual(0, len(self._scan_tasks()), "跳過了還派")
        ops = [row["op"] for row in self.conn.execute(
            "SELECT op FROM journal").fetchall()]
        self.assertIn("feature_map.skipped", ops)

    def test_tick_calls_the_maintenance_dispatchers(self):
        """**派工點在 tick 裡**（`_maybe_ask_post_close` 之後、`_flush_outbox` 之前）。"""
        text = inspect.getsource(engine.Coordinator.tick)
        self.assertIn("_maybe_dispatch_feature_map_maintenance(report)", text)
        self.assertIn("_dispatch_feature_map_wave2(report)", text)
        self.assertLess(text.index("_maybe_ask_post_close(report)"),
                        text.index("_maybe_dispatch_feature_map_maintenance(report)"))
        self.assertLess(text.index("_maybe_dispatch_feature_map_maintenance(report)"),
                        text.index("_flush_outbox(report)"))


class FeatureMapTwoWaveTest(FeatureMapHarness):
    """**兩波流程**（規格 §10.4c）：平行唯讀 → 串行實走。"""

    def test_each_map_row_gets_its_own_scan_task(self):
        """**地圖有幾列就派幾棒掃描**（多棒平行）。"""
        self._map_row("功能甲")
        self._map_row("功能乙")
        self._close_project()
        self.coordinator.tick()
        tasks = self._scan_tasks()
        self.assertEqual(2, len(tasks))
        self.assertEqual(1, len({task["feature_map_run"] for task in tasks}),
                         "同一輪的掃描棒沒有共用維護編號")
        ids = sorted(task["feature_map_id"] for task in tasks)
        self.assertEqual([1, 2], ids, "每一列地圖都要有一棒掃描")

    def test_empty_map_dispatches_one_inventory_scan(self):
        """**地圖為空 → 只派一棒盤點**（提示詞改成盤點清單）。"""
        self._close_project()
        self.coordinator.tick()
        tasks = self._scan_tasks()
        self.assertEqual(1, len(tasks))
        self.assertIsNone(tasks[0]["feature_map_id"])
        self.assertIn("盤點", self._dispatch_text(tasks[0]["id"]))

    def test_wave2_waits_for_all_scans(self):
        """**第一波沒交齊 → 不派第二波**；交齊了才派一棒維護。"""
        self._map_row("功能甲")
        self._map_row("功能乙")
        self._close_project()
        self.coordinator.tick()
        self.assertEqual(2, len(self._scan_tasks()))
        self.assertEqual(0, len(self._maintenance_tasks()))
        self._submit_scan(self._scan_tasks()[0])
        self.coordinator.tick()
        self.assertEqual(0, len(self._maintenance_tasks()),
                         "還沒交齊就派了維護棒")
        self._submit_scan(self._scan_tasks()[1])
        self.coordinator.tick()
        tasks = self._maintenance_tasks()
        self.assertEqual(1, len(tasks), "交齊了沒有派維護棒")
        self.assertEqual("PLANNER", tasks[0]["assigned_role"])

    def test_wave2_prompt_carries_scan_results(self):
        """**維護棒帶全部掃描結果**。"""
        self._map_row("功能甲")
        self._close_project()
        self.coordinator.tick()
        self._submit_scan(self._scan_tasks()[0], drift="changed",
                          detail="路徑換成設定頁")
        self.coordinator.tick()
        text = self._dispatch_text(self._maintenance_tasks()[0]["id"])
        self.assertIn("路徑換成設定頁", text)


class FeatureMapApplyTest(FeatureMapHarness):
    """**維護交件落表**（規格 §10.4b／10.4c）。"""

    def test_verified_row_updates_last_verified_at(self):
        """**證明五件齊全 → 通過，`last_verified_at` 更新**。"""
        row = self._map_row()
        task_id = self._open_maintenance_task()
        payload = self._maintenance_payload([self._verified_row(row["id"])])
        self.coordinator.apply_feature_map_maintenance(task_id, "ses_planner",
                                                       payload)
        got = self.conn.execute(
            "SELECT * FROM feature_map WHERE id = ?", (row["id"],)).fetchone()
        self.assertEqual("verified", got["status"])
        self.assertIsNotNone(got["last_verified_at"])
        self.assertIsNone(got["unreachable_reason"])

    def test_unreachable_reason_uses_the_fixed_format(self):
        """**落表的原因格式寫死**：「前置：……；已嘗試：……」。"""
        row = self._map_row()
        task_id = self._open_maintenance_task()
        item = self._verified_row(row["id"])
        item.update({"status": "unreachable", "proof": None,
                     "prerequisite": "缺管理員帳號",
                     "attempted_paths": ["後台 → 報表（停在權限不足）"]})
        self.coordinator.apply_feature_map_maintenance(
            task_id, "ses_planner", self._maintenance_payload([item]))
        got = self.conn.execute(
            "SELECT * FROM feature_map WHERE id = ?", (row["id"],)).fetchone()
        self.assertEqual("unreachable", got["status"])
        self.assertEqual("前置：缺管理員帳號；已嘗試：後台 → 報表（停在權限不足）",
                         got["unreachable_reason"])

    def test_verified_clears_the_old_reason(self):
        """**狀態改回 `verified` → 舊原因清掉**（留著會誤導）。"""
        row = self._map_row(status="blocked",
                            last_verified_at=None)
        with store.tx(self.conn):
            self.conn.execute(
                "UPDATE feature_map SET unreachable_reason = '前置：壞掉'"
                " WHERE id = ?", (row["id"],))
        task_id = self._open_maintenance_task()
        self.coordinator.apply_feature_map_maintenance(
            task_id, "ses_planner",
            self._maintenance_payload([self._verified_row(row["id"])]))
        got = self.conn.execute(
            "SELECT * FROM feature_map WHERE id = ?", (row["id"],)).fetchone()
        self.assertIsNone(got["unreachable_reason"])

    def test_one_bad_row_blocks_the_whole_batch(self):
        """**任一列不過守衛 → 整批退回，不准部分落表**。"""
        first = self._map_row("功能甲")
        second = self._map_row("功能乙")
        task_id = self._open_maintenance_task()
        good = self._verified_row(first["id"], "功能甲")
        bad = self._verified_row(second["id"], "功能乙")
        bad["proof"].pop("second_view")
        with self.assertRaises(workflow.GuardRejection) as ctx:
            self.coordinator.apply_feature_map_maintenance(
                task_id, "ses_planner",
                self._maintenance_payload([good, bad]))
        self.assertEqual(workflow.GAP_FEATURE_MAP_PROOF_INCOMPLETE,
                         ctx.exception.code)
        for row in (first, second):
            got = self.conn.execute(
                "SELECT status, last_verified_at FROM feature_map WHERE id = ?",
                (row["id"],)).fetchone()
            self.assertEqual("stale", got["status"], "有一列被部分套用了")
            self.assertIsNone(got["last_verified_at"])

    def test_modified_updates_several_rows_in_one_delivery(self):
        """**`modified`：多列更新一次交件完成**（至多一支變更）。"""
        first = self._map_row("功能甲")
        second = self._map_row("功能乙")
        task_id = self._open_maintenance_task()
        rows = [self._verified_row(first["id"], "功能甲"),
                self._verified_row(second["id"], "功能乙")]
        self.coordinator.apply_feature_map_maintenance(
            task_id, "ses_planner",
            self._maintenance_payload(rows, outcome="modified",
                                      changed_files=["docs/feature-map/map.md"],
                                      summary="兩列都漂移了"))
        for row in (first, second):
            got = self.conn.execute(
                "SELECT status FROM feature_map WHERE id = ?",
                (row["id"],)).fetchone()
            self.assertEqual("verified", got["status"])
        ops = [row["op"] for row in self.conn.execute(
            "SELECT op FROM journal").fetchall()]
        self.assertIn("feature_map.maintenance_done", ops)

    def test_blocked_outcome_keeps_the_reason(self):
        """**`blocked`：原因組裝成 `unreachable_reason`**。"""
        row = self._map_row()
        task_id = self._open_maintenance_task()
        item = self._verified_row(row["id"])
        item.update({"status": "blocked", "proof": None,
                     "prerequisite": "按匯出後沒有檔案下載"})
        self.coordinator.apply_feature_map_maintenance(
            task_id, "ses_planner",
            self._maintenance_payload([item], outcome="blocked",
                                      summary="建議開工單 W-001"))
        got = self.conn.execute(
            "SELECT status, unreachable_reason FROM feature_map WHERE id = ?",
            (row["id"],)).fetchone()
        self.assertEqual("blocked", got["status"])
        self.assertIn("按匯出後沒有檔案下載", got["unreachable_reason"])

    def test_maintenance_updates_last_maintenance_at(self):
        """**維護完成 → `feature_map_last_maintenance_at` 更新**。"""
        row = self._map_row()
        task_id = self._open_maintenance_task()
        self.coordinator.apply_feature_map_maintenance(
            task_id, "ses_planner",
            self._maintenance_payload([self._verified_row(row["id"])]))
        stamp = store.get_setting(self.conn,
                                  engine.SETTING_FM_LAST_MAINTENANCE_AT, "")
        self.assertTrue(stamp, "上次維護時間沒更新")

    def test_rejections_stop_at_three(self):
        """**退件滿 3 次 → 停派**（不再收第 4 次、也收掉那一棒）。"""
        row = self._map_row()
        task_id = self._open_maintenance_task()
        bad = self._verified_row(row["id"])
        bad["proof"].pop("second_view")
        payload = self._maintenance_payload([bad])
        for _ in range(3):
            with self.assertRaises(workflow.GuardRejection):
                self.coordinator.apply_feature_map_maintenance(
                    task_id, "ses_planner", payload)
        status = self.conn.execute(
            "SELECT status FROM tasks WHERE id = ?", (task_id,)).fetchone()["status"]
        self.assertEqual("cancelled", status, "退件 3 次還開著那一棒")
        problems = self.coordinator.health_check()
        codes = [problem["code"] for problem in problems]
        self.assertIn("feature_map.rejected", codes, "停派沒有進健康警告")


class FeatureMapScopeGuardTest(FeatureMapHarness):
    """**維護不准改產品**（規格 §10.4d 的守衛）。"""

    def _payload_with_files(self, changed_files):
        row = self._map_row()
        task_id = self._open_maintenance_task()
        return task_id, self._maintenance_payload(
            [self._verified_row(row["id"])], outcome="modified",
            changed_files=changed_files)

    def test_product_file_in_changed_files_is_rejected(self):
        """**改到產品程式 → 整批退件**，代碼要對。"""
        task_id, payload = self._payload_with_files(["src/app.py"])
        with self.assertRaises(workflow.GuardRejection) as ctx:
            self.coordinator.apply_feature_map_maintenance(task_id, "ses_planner",
                                                           payload)
        self.assertEqual(workflow.GAP_FEATURE_MAP_MAINTENANCE_EDITS_PRODUCT,
                         ctx.exception.code)

    def test_only_feature_map_docs_pass(self):
        """**只改 `docs/feature-map/` → 通過**。"""
        task_id, payload = self._payload_with_files(
            ["docs/feature-map/匯出月報表.md"])
        result = self.coordinator.apply_feature_map_maintenance(
            task_id, "ses_planner", payload)
        self.assertEqual("done", result["status"])

    def test_git_actual_change_outside_scope_is_rejected(self):
        """**交件清單乾淨，但版本庫裡實際改動含產品程式 → 還是要退件**。"""
        self._git_repo()
        task_id, payload = self._payload_with_files([])
        with store.tx(self.conn):
            store.set_setting(self.conn, engine.SETTING_FM_GIT_BASELINE, "[]")
        with open(self._product_file(), "w", encoding="utf-8") as handle:
            handle.write("print('改了產品')\n")
        with self.assertRaises(workflow.GuardRejection) as ctx:
            self.coordinator.apply_feature_map_maintenance(task_id, "ses_planner",
                                                           payload)
        self.assertEqual(workflow.GAP_FEATURE_MAP_MAINTENANCE_EDITS_PRODUCT,
                         ctx.exception.code)

    def test_non_repo_journals_the_approximation(self):
        """**不是版本庫 → 只用交件清單判定，並在 journal 註明是近似**。"""
        task_id, payload = self._payload_with_files(["docs/feature-map/x.md"])
        self.coordinator.apply_feature_map_maintenance(task_id, "ses_planner",
                                                       payload)
        rows = self.conn.execute(
            "SELECT detail FROM journal WHERE op = ?",
            ("feature_map.changed_files_approximate",)).fetchall()
        self.assertEqual(1, len(rows), "非版本庫沒有註明是近似")
        self.assertIn("非版本庫", rows[0]["detail"])

    # --- 版本庫的小工具 ---------------------------------------------

    def _git_repo(self):
        """**把暫存專案變成一個版本庫**（只動測試自己的暫存目錄）。"""
        os_makedirs = os.path.join(self.tmp, "src")
        if not os.path.isdir(os_makedirs):
            os.makedirs(os_makedirs)
        with open(self._product_file(), "w", encoding="utf-8") as handle:
            handle.write("print('原本的產品')\n")
        env = dict(os.environ, GIT_AUTHOR_NAME="test", GIT_AUTHOR_EMAIL="t@t",
                   GIT_COMMITTER_NAME="test", GIT_COMMITTER_EMAIL="t@t")
        for args in (["init"], ["add", "-A"], ["commit", "-m", "base"]):
            subprocess.run(["git", "-C", self.tmp] + args, check=False,
                           capture_output=True, env=env)

    def _product_file(self):
        return os.path.join(self.tmp, "src", "app.py")


class FeatureMapStaleTest(FeatureMapHarness):
    """**過期警告與看板**（規格 §10.4d）。"""

    def test_verified_row_61_days_old_becomes_stale(self):
        """**61 天沒驗 → 健康檢查報 `feature_map.stale`，狀態改 `stale`**。"""
        old = store.now(time.time() - 61 * 86400)
        row = self._map_row(status="verified", last_verified_at=old)
        problems = self.coordinator.health_check()
        codes = [problem["code"] for problem in problems]
        self.assertIn(workflow.GAP_FEATURE_MAP_STALE, codes)
        got = self.conn.execute(
            "SELECT status FROM feature_map WHERE id = ?",
            (row["id"],)).fetchone()
        self.assertEqual("stale", got["status"], "過期了還留著 verified")

    def test_59_days_old_is_not_reported(self):
        """**59 天不報**（門檻是 60 天）。"""
        recent = store.now(time.time() - 59 * 86400)
        row = self._map_row(status="verified", last_verified_at=recent)
        problems = self.coordinator.health_check()
        codes = [problem["code"] for problem in problems]
        self.assertNotIn(workflow.GAP_FEATURE_MAP_STALE, codes)
        got = self.conn.execute(
            "SELECT status FROM feature_map WHERE id = ?",
            (row["id"],)).fetchone()
        self.assertEqual("verified", got["status"])

    def test_already_stale_row_is_not_reported_again(self):
        """**已是 `stale` 的列不重複報過期**（不要把警告灌爆）。"""
        self._map_row(status="stale")
        problems = self.coordinator.health_check()
        codes = [problem["code"] for problem in problems]
        self.assertNotIn(workflow.GAP_FEATURE_MAP_STALE, codes)

    def test_dashboard_has_feature_map_section(self):
        """**看板資料含 `feature_map` 段，逐狀態列數要對**。"""
        self._map_row("功能甲", status="verified")
        self._map_row("功能乙", status="stale")
        self._map_row("功能丙", status="unreachable")
        state = dashboard.collect_state(self.conn)
        self.assertIn("feature_map", state)
        counts = state["feature_map"]["counts"]
        self.assertEqual(1, counts["verified"])
        self.assertEqual(1, counts["stale"])
        self.assertEqual(1, counts["unreachable"])
        self.assertEqual(0, counts["blocked"], "數量為零也要給")
        self.assertEqual(1, len(state["feature_map"]["stale"]))
        self.assertEqual(1, len(state["feature_map"]["unreachable"]))
        self.assertIn("last_maintenance_at", state["feature_map"])

    def test_dashboard_page_has_feature_map_block(self):
        """**看板頁面要有一個區塊呈現功能地圖**。"""
        self.assertIn('id="feature-map"', dashboard.PAGE_HTML)


class FeatureMapPromptTest(unittest.TestCase):
    """**兩波提示詞**（規格 §10.4e）：關鍵句一個都不能少。"""

    def test_scan_prompt_has_the_required_phrases(self):
        """**掃描波**：唯讀要求、drift 三值、交件格式、盤點指示。"""
        text = prompts.render_feature_map_prompt(
            "T-001", wave="scan",
            rows=[{"feature_map_id": 1, "feature": "匯出月報表",
                   "reach_path": "後台 → 報表", "operation": "按匯出",
                   "observable_end_state": "下載到檔案",
                   "side_effects": ["寫入 reports 表"]}])
        self.assertIn("不准改地圖", text)
        self.assertIn("不准改產品", text)
        self.assertIn("none", text)
        self.assertIn("changed", text)
        self.assertIn("broken", text)
        self.assertIn("drift", text)
        self.assertIn("fbflow_feature_map_scan_complete", text)

    def test_empty_map_scan_prompt_asks_for_inventory(self):
        """**地圖為空 → 提示詞要改成盤點**。"""
        text = prompts.render_feature_map_prompt("T-001", wave="scan", rows=[])
        self.assertIn("盤點", text)
        self.assertIn("changed", text)

    def test_maintenance_prompt_has_the_required_phrases(self):
        """**維護波**：證明標準五件、串行要求、三選一定義、不准改產品。"""
        text = prompts.render_feature_map_prompt(
            "T-002", wave="maintenance",
            rows=[{"feature_map_id": 1, "feature": "匯出月報表",
                   "reach_path": "後台 → 報表", "operation": "按匯出",
                   "observable_end_state": "下載到檔案",
                   "side_effects": ["寫入 reports 表"]}],
            scan_results=[{"feature_map_id": 1, "drift": "changed",
                           "detail": "路徑換成設定頁"}])
        for phrase in ("proof.entry", "proof.steps", "proof.action",
                       "proof.observed_end_state", "proof.side_effects_observed",
                       "second_view", "method", "readback", "matches",
                       "prerequisite", "attempted_paths"):
            self.assertIn(phrase, text, "提示詞少了 %s" % phrase)
        self.assertIn("一列走完才走下一列", text)
        for outcome in ("clean", "modified", "blocked"):
            self.assertIn(outcome, text)
        self.assertIn("一次維護至多一支變更", text)
        self.assertIn("不准修產品程式", text)
        self.assertIn("路徑換成設定頁", text)
        self.assertIn("fbflow_feature_map_complete", text)

    def test_both_prompts_fit_the_budget(self):
        """**兩波提示詞都在上限內**（上限是硬上限，不准自己放寬）。"""
        rows = [{"feature_map_id": index, "feature": "功能%s" % index,
                 "reach_path": "後台 → 報表", "operation": "按匯出",
                 "observable_end_state": "下載到檔案",
                 "side_effects": ["寫入 reports 表"]}
                for index in range(1, 9)]
        scans = [{"feature_map_id": index, "drift": "changed",
                  "detail": "路徑換成設定頁，結果少一欄"} for index in range(1, 9)]
        for text in (prompts.render_feature_map_prompt(
                "T-001", wave="scan", rows=rows[:1]),
                prompts.render_feature_map_prompt(
                    "T-002", wave="maintenance", rows=rows, scan_results=scans)):
            self.assertLess(len(text) + len(workflow.SESSION_IDLE_RULE),
                            workflow.PROMPT_LIMIT,
                            "提示詞 %d 字 → 超過上限 %d"
                            % (len(text), workflow.PROMPT_LIMIT))


if __name__ == "__main__":
    unittest.main()
