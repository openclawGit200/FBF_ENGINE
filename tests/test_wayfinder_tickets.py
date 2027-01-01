"""**探路層：決策票**（2026-12-31 完整規劃 §3.3a／§3.3b／§3.3c）。

**這組測試守什麼**：決策票跟工單分開，不塞進工單十狀態。
票是輕量的：開票、領票、解決或關閉；票與票之間靠「誰擋著誰」連起來。

- **§3.3a**：資料形狀——欄位齊不齊、預設值對不對、複合主鍵擋不擋重複、
  外鍵擋不擋幽靈票。
- **§3.3b／§3.3c**（下半段）：**行為**——型別語意守衛與一棒一票。

**紅燈怎麼來的**：§3.3a 是表還沒建 → 查欄位就炸；
§3.3b／§3.3c 是引擎還沒有決策票的操作函式 → 呼叫就炸。
"""
from __future__ import annotations

import os
import shutil
import sqlite3
import tempfile
import unittest

from fbf_engine import engine, mcp_server, store, workflow

#: 測試用的 session（host 綁定用）。
SESSION = "ses_planner"

#: `decision_tickets` 表的欄位（規格 §3.3a 逐字照抄）。
TICKET_COLUMNS = (
    "id", "map_id", "type", "title", "question", "status", "answer", "assets",
    "claimed_by", "human_evidence", "created_at", "updated_at", "resolved_at",
)

#: `decision_tickets.type` 的合法值（規格 §3.3a：research 查資料／prototype 原型／grilling 訪談／task 手工準備）。
TICKET_TYPES = ("research", "prototype", "grilling", "task")

#: `decision_tickets.status` 的合法值（規格 §3.3a：open／claimed 已領／resolved 已解決／closed_oos 超界關閉）。
TICKET_STATUSES = ("open", "claimed", "resolved", "closed_oos")

#: `ticket_blocks` 表的欄位（規格 §3.3a 逐字照抄）。
BLOCK_COLUMNS = ("ticket_id", "blocked_by")

#: 第二期新增的表（拿掉＝回到第二期之前的 schema）。
NEW_TABLES = ("maps", "fog_items", "decision_tickets", "ticket_blocks")


def _columns(conn: sqlite3.Connection, table: str) -> set:
    return {row["name"] for row in conn.execute("PRAGMA table_info(%s)" % table)}


def _tables(conn: sqlite3.Connection) -> set:
    return {row["name"] for row in conn.execute(
        "SELECT name FROM sqlite_master WHERE type = 'table'")}


class WayfinderTicketSchemaTest(unittest.TestCase):
    """`decision_tickets` 與 `ticket_blocks`：欄位齊不齊、預設值對不對。"""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="fbf-wayfinder-tickets-")
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        # **用協調器自己的連線**——同一個檔案開兩條連線會互相鎖。
        self.coordinator = engine.Coordinator(self.tmp)
        self.addCleanup(self.coordinator.close)
        self.conn = self.coordinator.conn
        self._insert_map()

    def _insert_map(self, map_id="MAP-001"):
        with store.tx(self.conn):
            self.conn.execute(
                "INSERT INTO maps(id, destination, created_at, updated_at)"
                " VALUES (?, ?, ?, ?)",
                (map_id, "走完要拿到什麼", store.now(), store.now()))
        return map_id

    def _insert_ticket(self, ticket_id="DT-001", ticket_type="research", status=None,
                       map_id="MAP-001"):
        with store.tx(self.conn):
            if status is None:
                self.conn.execute(
                    "INSERT INTO decision_tickets(id, map_id, type, title, question,"
                    " created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (ticket_id, map_id, ticket_type, "給人看的標題", "要解決的問題",
                     store.now(), store.now()))
            else:
                self.conn.execute(
                    "INSERT INTO decision_tickets(id, map_id, type, title, question, status,"
                    " created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    (ticket_id, map_id, ticket_type, "給人看的標題", "要解決的問題", status,
                     store.now(), store.now()))
        return ticket_id

    # --- §3.3a decision_tickets ---

    def test_decision_tickets_table_has_all_columns(self):
        """決策票表的欄位要齊（規格 §3.3a 逐字照抄）。"""
        columns = _columns(self.conn, "decision_tickets")
        for column in TICKET_COLUMNS:
            self.assertIn(column, columns, "decision_tickets 表少了 %s 欄位" % column)

    def test_decision_tickets_defaults(self):
        """不給的欄位要有預設值：status='open'、assets='[]'。"""
        self._insert_ticket()
        row = self.conn.execute(
            "SELECT * FROM decision_tickets WHERE id = 'DT-001'").fetchone()
        self.assertEqual("open", row["status"])
        self.assertEqual("[]", row["assets"])
        # 還沒解決 → 答案、人的證據、領票席位、解決時間都還沒有。
        self.assertIsNone(row["answer"])
        self.assertIsNone(row["claimed_by"])
        self.assertIsNone(row["human_evidence"])
        self.assertIsNone(row["resolved_at"])

    def test_decision_tickets_type_value_domain(self):
        """票的型別值域照規格（research／prototype／grilling／task）。"""
        self.assertEqual(("research", "prototype", "grilling", "task"), TICKET_TYPES)
        for index, ticket_type in enumerate(TICKET_TYPES):
            ticket_id = "DT-1%02d" % index
            self._insert_ticket(ticket_id=ticket_id, ticket_type=ticket_type)
            row = self.conn.execute(
                "SELECT type FROM decision_tickets WHERE id = ?", (ticket_id,)).fetchone()
            self.assertEqual(ticket_type, row["type"])

    def test_decision_tickets_status_value_domain(self):
        """票的狀態值域照規格（open／claimed／resolved／closed_oos）。"""
        self.assertEqual(("open", "claimed", "resolved", "closed_oos"), TICKET_STATUSES)
        self.assertIn("open", TICKET_STATUSES)
        for index, status in enumerate(TICKET_STATUSES):
            ticket_id = "DT-2%02d" % index
            self._insert_ticket(ticket_id=ticket_id, status=status)
            row = self.conn.execute(
                "SELECT status FROM decision_tickets WHERE id = ?", (ticket_id,)).fetchone()
            self.assertEqual(status, row["status"])

    def test_decision_tickets_requires_existing_map(self):
        """票掛在地圖上 → 外鍵要真的擋（幽靈地圖不准開票）。"""
        with store.tx(self.conn):
            with self.assertRaises(sqlite3.IntegrityError):
                self.conn.execute(
                    "INSERT INTO decision_tickets(id, map_id, type, title, question,"
                    " created_at, updated_at) VALUES ('DT-404', 'MAP-404', 'research',"
                    " '幽靈票', '幽靈問題', ?, ?)", (store.now(), store.now()))

    def test_decision_tickets_map_id_is_required(self):
        """`map_id` 必填：票一定要有地圖可掛。"""
        with store.tx(self.conn):
            with self.assertRaises(sqlite3.IntegrityError):
                self.conn.execute(
                    "INSERT INTO decision_tickets(id, map_id, type, title, question,"
                    " created_at, updated_at) VALUES ('DT-405', NULL, 'research',"
                    " '沒地圖的票', '沒地圖的問題', ?, ?)", (store.now(), store.now()))

    def test_ticket_numbering_comes_from_counter(self):
        """決策票編號由 `counters` 產生，形狀是 DT-001。"""
        with store.tx(self.conn):
            first = store.next_id(self.conn, "ticket", "DT", 3)
            second = store.next_id(self.conn, "ticket", "DT", 3)
        self.assertEqual("DT-001", first)
        self.assertEqual("DT-002", second)

    # --- §3.3a ticket_blocks ---

    def test_ticket_blocks_table_has_all_columns(self):
        """阻擋關聯表的欄位要齊。"""
        columns = _columns(self.conn, "ticket_blocks")
        for column in BLOCK_COLUMNS:
            self.assertIn(column, columns, "ticket_blocks 表少了 %s 欄位" % column)

    def test_ticket_blocks_columns_are_required(self):
        """兩欄都必填——不知道誰擋誰就沒有意義。"""
        for row in self.conn.execute("PRAGMA table_info(ticket_blocks)"):
            self.assertEqual(1, row["notnull"],
                             "ticket_blocks.%s 必須是 NOT NULL" % row["name"])

    def test_ticket_blocks_composite_primary_key_rejects_duplicates(self):
        """同一組 (ticket_id, blocked_by) 不可重複插入。"""
        self._insert_ticket("DT-001")
        self._insert_ticket("DT-002")
        with store.tx(self.conn):
            self.conn.execute(
                "INSERT INTO ticket_blocks(ticket_id, blocked_by) VALUES ('DT-002', 'DT-001')")
            with self.assertRaises(sqlite3.IntegrityError):
                self.conn.execute(
                    "INSERT INTO ticket_blocks(ticket_id, blocked_by)"
                    " VALUES ('DT-002', 'DT-001')")
        rows = self.conn.execute("SELECT * FROM ticket_blocks").fetchall()
        self.assertEqual(1, len(rows))

    def test_ticket_blocks_requires_existing_tickets(self):
        """兩欄都指向真實的票——幽靈票不准擋人。"""
        self._insert_ticket("DT-001")
        with store.tx(self.conn):
            with self.assertRaises(sqlite3.IntegrityError):
                self.conn.execute(
                    "INSERT INTO ticket_blocks(ticket_id, blocked_by)"
                    " VALUES ('DT-404', 'DT-001')")

    # --- 舊資料庫 ---

    def _legacy_db(self) -> str:
        """造一個「第二期之前」的資料庫：沒有這四張表、需求沒有 map_id。"""
        legacy = tempfile.mkdtemp(prefix="fbf-wayfinder-tickets-legacy-")
        self.addCleanup(shutil.rmtree, legacy, ignore_errors=True)
        conn = store.connect(legacy)
        store.init_db(conn)
        with store.tx(conn):
            conn.execute(
                "INSERT INTO requirements(id, text, success_criterion, created_at)"
                " VALUES ('R-900', '舊需求', '舊的驗收標準', ?)", (store.now(),))
        for table in ("ticket_blocks", "decision_tickets", "fog_items", "maps"):
            conn.execute("DROP TABLE IF EXISTS %s" % table)
        conn.execute("ALTER TABLE requirements DROP COLUMN map_id")
        conn.commit()
        conn.close()
        return legacy

    def test_legacy_db_opens_without_error(self):
        """舊資料庫開新版不炸。"""
        legacy = self._legacy_db()
        conn = store.connect(legacy)
        self.addCleanup(conn.close)
        store.init_db(conn)

    def test_legacy_upgrade_creates_new_tables(self):
        """新表自動補齊。"""
        legacy = self._legacy_db()
        conn = store.connect(legacy)
        self.addCleanup(conn.close)
        store.init_db(conn)
        tables = _tables(conn)
        for table in NEW_TABLES:
            self.assertIn(table, tables, "%s 沒有補回來" % table)

    def test_legacy_old_rows_are_readable(self):
        """**舊資料不被回頭清算**：舊需求讀得出來。"""
        legacy = self._legacy_db()
        conn = store.connect(legacy)
        self.addCleanup(conn.close)
        store.init_db(conn)
        row = conn.execute(
            "SELECT id, text, map_id FROM requirements WHERE id = 'R-900'").fetchone()
        self.assertIsNotNone(row, "舊需求不見了")
        self.assertEqual("舊需求", row["text"])
        self.assertIsNone(row["map_id"])


class WayfinderTicketGuardTest(unittest.TestCase):
    """**探路層：決策票的型別語意守衛**（2026-12-31 完整規劃 §3.3b／§3.3c）。

    守的是**語意**，不是資料形狀：
    - 查資料票要有**被它擋著的訪談票**（查完沒人用＝白查）；
    - 要人參與的票（訪談／原型）解決時要有**人的證據**（代理不准代答）；
    - 解決要**記下事實**（`answer`）；
    - 超界關閉要附理由，並在同一張地圖留下「確定不做」；
    - 終態的票不准再改狀態；已被領的票別人領不到；
    - **一棒一票**（查資料票例外，可並行）。
    """

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="fbf-wayfinder-guard-")
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        # **用協調器自己的連線**——同一個檔案開兩條連線會互相鎖。
        self.coordinator = engine.Coordinator(self.tmp)
        self.addCleanup(self.coordinator.close)
        self.conn = self.coordinator.conn
        self._insert_map()

    def _insert_map(self, map_id="MAP-001"):
        with store.tx(self.conn):
            self.conn.execute(
                "INSERT INTO maps(id, destination, created_at, updated_at)"
                " VALUES (?, ?, ?, ?)",
                (map_id, "走完要拿到什麼", store.now(), store.now()))
        return map_id

    def _insert_ticket(self, ticket_id, ticket_type, status="open",
                       title="給人看的標題"):
        with store.tx(self.conn):
            self.conn.execute(
                "INSERT INTO decision_tickets(id, map_id, type, title, question,"
                " status, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?)",
                (ticket_id, "MAP-001", ticket_type, title, "要解決的問題",
                 status, store.now(), store.now()))
        return ticket_id

    def _block(self, ticket_id, blocked_by):
        """`ticket_id` 這張票**被** `blocked_by` 那張擋著。"""
        with store.tx(self.conn):
            self.conn.execute(
                "INSERT INTO ticket_blocks(ticket_id, blocked_by) VALUES (?,?)",
                (ticket_id, blocked_by))

    def _status(self, ticket_id):
        row = self.conn.execute(
            "SELECT status FROM decision_tickets WHERE id = ?", (ticket_id,)).fetchone()
        return str(row["status"]) if row else ""

    # --- §3.3b 守衛 1：查資料票要有被擋的訪談票 ---

    def test_research_ticket_without_blocked_grilling_is_rejected(self):
        """查資料票**沒有任何訪談票被它擋著** → 退件（查完沒人用＝白查）。"""
        self._insert_ticket("DT-001", "research")
        with self.assertRaises(workflow.GuardRejection) as ctx:
            engine.resolve_ticket(self.conn, "DT-001", "查完了，資料在這裡")
        self.assertEqual(workflow.GAP_TICKET_RESEARCH_WITHOUT_GRILLING,
                         ctx.exception.code)

    def test_research_ticket_with_blocked_grilling_is_accepted(self):
        """有訪談票被它擋著 → 查資料票可以解。"""
        self._insert_ticket("DT-001", "research")
        self._insert_ticket("DT-002", "grilling")
        self._block("DT-002", "DT-001")
        result = engine.resolve_ticket(self.conn, "DT-001", "查完了，資料在這裡")
        self.assertEqual("resolved", result["status"])
        self.assertEqual("resolved", self._status("DT-001"))

    def test_research_blocked_by_non_grilling_is_rejected(self):
        """被擋的是**別的型別**（不是訪談票）→ 一樣退件。"""
        self._insert_ticket("DT-001", "research")
        self._insert_ticket("DT-002", "task")
        self._block("DT-002", "DT-001")
        with self.assertRaises(workflow.GuardRejection) as ctx:
            engine.resolve_ticket(self.conn, "DT-001", "查完了")
        self.assertEqual(workflow.GAP_TICKET_RESEARCH_WITHOUT_GRILLING,
                         ctx.exception.code)

    # --- §3.3b 守衛 2：要人參與的票要有人的證據 ---

    def test_grilling_ticket_without_human_evidence_is_rejected(self):
        """訪談票**沒有人的證據** → 退件（代理不准代答）。"""
        self._insert_ticket("DT-001", "grilling")
        with self.assertRaises(workflow.GuardRejection) as ctx:
            engine.resolve_ticket(self.conn, "DT-001", "使用者說這樣比較好")
        self.assertEqual(workflow.GAP_TICKET_HUMAN_EVIDENCE_MISSING,
                         ctx.exception.code)

    def test_prototype_ticket_without_human_evidence_is_rejected(self):
        """原型票也要人的證據（原型＝要人參與）。"""
        self._insert_ticket("DT-001", "prototype")
        with self.assertRaises(workflow.GuardRejection) as ctx:
            engine.resolve_ticket(self.conn, "DT-001", "原型做出來了")
        self.assertEqual(workflow.GAP_TICKET_HUMAN_EVIDENCE_MISSING,
                         ctx.exception.code)

    def test_grilling_ticket_with_human_evidence_is_accepted(self):
        """有人的原話 → 可以解。"""
        self._insert_ticket("DT-001", "grilling")
        result = engine.resolve_ticket(
            self.conn, "DT-001", "使用者說先做舊的流程",
            human_evidence="使用者原話：先做舊的流程")
        self.assertEqual("resolved", result["status"])

    # --- §3.3b 守衛 3：解決要記下事實 ---

    def test_task_ticket_without_answer_is_rejected(self):
        """手工準備票**沒記下事實** → 退件（資料放哪、幾列、權限開了沒）。"""
        self._insert_ticket("DT-001", "task")
        with self.assertRaises(workflow.GuardRejection) as ctx:
            engine.resolve_ticket(self.conn, "DT-001", "")
        self.assertEqual(workflow.GAP_TICKET_ANSWER_MISSING, ctx.exception.code)

    def test_every_type_needs_an_answer(self):
        """**所有型別** `resolved` 都適用「要記下事實」這條。"""
        self._insert_ticket("DT-001", "research")
        self._insert_ticket("DT-002", "grilling")
        self._block("DT-002", "DT-001")
        for ticket_id in ("DT-001", "DT-002"):
            with self.assertRaises(workflow.GuardRejection) as ctx:
                engine.resolve_ticket(self.conn, ticket_id, "")
            self.assertEqual(workflow.GAP_TICKET_ANSWER_MISSING, ctx.exception.code)

    # --- §3.3b 守衛 4：超界關閉 ---

    def test_close_oos_creates_out_of_scope_fog_item(self):
        """超界關閉 → **同一張地圖**多一筆「確定不做」的迷霧。"""
        self._insert_ticket("DT-001", "research", title="查舊系統的排程")
        result = engine.close_ticket_oos(self.conn, "DT-001", "這張地圖不管舊系統")
        self.assertEqual("closed_oos", result["status"])
        self.assertEqual("closed_oos", self._status("DT-001"))
        row = self.conn.execute(
            "SELECT * FROM fog_items WHERE map_id = 'MAP-001'").fetchone()
        self.assertIsNotNone(row, "超界關閉沒有產生迷霧")
        self.assertEqual("out_of_scope", row["status"])
        self.assertEqual("查舊系統的排程", row["description"])
        self.assertEqual("這張地圖不管舊系統", row["reason"])
        self.assertIsNone(row["graduated_to_ticket_id"])

    def test_close_oos_writes_reason_into_answer(self):
        """關閉理由寫進票的 `answer` 欄位。"""
        self._insert_ticket("DT-001", "research")
        engine.close_ticket_oos(self.conn, "DT-001", "超出這趟地圖")
        row = self.conn.execute(
            "SELECT answer FROM decision_tickets WHERE id = 'DT-001'").fetchone()
        self.assertEqual("超出這趟地圖", row["answer"])

    def test_closed_oos_ticket_is_not_a_settled_decision(self):
        """**超界關閉的票不進已定決策清單**（已定決策＝`resolved` 的票）。"""
        self._insert_ticket("DT-001", "research")
        engine.close_ticket_oos(self.conn, "DT-001", "超出這趟地圖")
        settled = self.conn.execute(
            "SELECT id FROM decision_tickets WHERE status = 'resolved'").fetchall()
        self.assertEqual([], [row["id"] for row in settled])

    def test_close_oos_without_reason_is_rejected(self):
        """超界關閉**必須附理由**。"""
        self._insert_ticket("DT-001", "research")
        with self.assertRaises(workflow.GuardRejection) as ctx:
            engine.close_ticket_oos(self.conn, "DT-001", "")
        self.assertEqual(workflow.GAP_TICKET_ANSWER_MISSING, ctx.exception.code)

    # --- §3.3b 守衛 5：終態的票不准再改狀態 ---

    def test_resolved_ticket_cannot_be_resolved_again(self):
        """已解決的票**再改狀態** → 退件。"""
        self._insert_ticket("DT-001", "grilling")
        engine.resolve_ticket(self.conn, "DT-001", "使用者這樣說",
                               human_evidence="使用者原話")
        with self.assertRaises(workflow.GuardRejection) as ctx:
            engine.resolve_ticket(self.conn, "DT-001", "再改一次",
                                   human_evidence="使用者原話")
        self.assertEqual(workflow.GAP_TICKET_ALREADY_CLOSED, ctx.exception.code)

    def test_resolved_ticket_cannot_be_closed_oos(self):
        """已解決的票**不准再超界關閉** → 退件。"""
        self._insert_ticket("DT-001", "grilling")
        engine.resolve_ticket(self.conn, "DT-001", "使用者這樣說",
                               human_evidence="使用者原話")
        with self.assertRaises(workflow.GuardRejection) as ctx:
            engine.close_ticket_oos(self.conn, "DT-001", "算了")
        self.assertEqual(workflow.GAP_TICKET_ALREADY_CLOSED, ctx.exception.code)

    def test_closed_ticket_cannot_be_claimed(self):
        """已關閉的票**不准再領** → 退件。"""
        self._insert_ticket("DT-001", "research")
        engine.close_ticket_oos(self.conn, "DT-001", "超出這趟地圖")
        with self.assertRaises(workflow.GuardRejection) as ctx:
            engine.claim_ticket(self.conn, "DT-001", "PLANNER/P1")
        self.assertEqual(workflow.GAP_TICKET_ALREADY_CLOSED, ctx.exception.code)

    # --- §3.3b 守衛 6：領票 ---

    def test_claimed_ticket_cannot_be_claimed_again(self):
        """已被領的票**別人再領** → 退件。"""
        self._insert_ticket("DT-001", "research")
        engine.claim_ticket(self.conn, "DT-001", "PLANNER/P1")
        with self.assertRaises(workflow.GuardRejection) as ctx:
            engine.claim_ticket(self.conn, "DT-001", "THINKER/T1")
        self.assertEqual(workflow.GAP_TICKET_ALREADY_CLAIMED, ctx.exception.code)

    def test_claim_records_the_seat(self):
        """領票要記錄是**誰**領的。"""
        self._insert_ticket("DT-001", "research")
        engine.claim_ticket(self.conn, "DT-001", "PLANNER/P1")
        row = self.conn.execute(
            "SELECT status, claimed_by FROM decision_tickets WHERE id = 'DT-001'"
        ).fetchone()
        self.assertEqual("claimed", row["status"])
        self.assertEqual("PLANNER/P1", row["claimed_by"])

    def test_ticket_with_unresolved_blocker_cannot_be_claimed(self):
        """**前置票還沒解決** → 領不走。"""
        self._insert_ticket("DT-001", "research")
        self._insert_ticket("DT-002", "grilling")
        self._block("DT-002", "DT-001")
        with self.assertRaises(workflow.GuardRejection) as ctx:
            engine.claim_ticket(self.conn, "DT-002", "PLANNER/P1")
        self.assertEqual(workflow.GAP_TICKET_ALREADY_CLAIMED, ctx.exception.code)

    def test_ticket_with_resolved_blocker_can_be_claimed(self):
        """前置票解決了 → 這張票領得走。"""
        self._insert_ticket("DT-001", "research")
        self._insert_ticket("DT-002", "grilling")
        self._block("DT-002", "DT-001")
        with store.tx(self.conn):
            self.conn.execute(
                "UPDATE decision_tickets SET status = 'resolved' WHERE id = 'DT-001'")
        result = engine.claim_ticket(self.conn, "DT-002", "PLANNER/P1")
        self.assertEqual("claimed", result["status"])

    # --- §3.3c 一棒一票 ---

    def test_one_dispatch_cannot_resolve_two_tickets(self):
        """**一棒解兩張非查資料票** → 第二張退件。"""
        self._insert_ticket("DT-001", "grilling")
        self._insert_ticket("DT-002", "task")
        engine.resolve_ticket(self.conn, "DT-001", "使用者這樣說",
                               human_evidence="使用者原話", task_id="T-001")
        with self.assertRaises(workflow.GuardRejection) as ctx:
            engine.resolve_ticket(self.conn, "DT-002", "資料在 /tmp/data.csv",
                                   task_id="T-001")
        self.assertEqual(workflow.GAP_TICKET_ONE_PER_DISPATCH, ctx.exception.code)

    def test_one_dispatch_can_resolve_two_research_tickets(self):
        """**查資料票例外**：同一棒解兩張查資料票 → 通過。"""
        self._insert_ticket("DT-001", "research")
        self._insert_ticket("DT-002", "research")
        self._insert_ticket("DT-003", "grilling")
        self._block("DT-003", "DT-001")
        self._block("DT-003", "DT-002")
        engine.resolve_ticket(self.conn, "DT-001", "查完了", task_id="T-001")
        result = engine.resolve_ticket(self.conn, "DT-002", "也查完了", task_id="T-001")
        self.assertEqual("resolved", result["status"])

    def test_other_dispatch_can_resolve_another_ticket(self):
        """**換一棒** → 可以再解一張。"""
        self._insert_ticket("DT-001", "grilling")
        self._insert_ticket("DT-002", "task")
        engine.resolve_ticket(self.conn, "DT-001", "使用者這樣說",
                               human_evidence="使用者原話", task_id="T-001")
        result = engine.resolve_ticket(self.conn, "DT-002", "資料在 /tmp/data.csv",
                                       task_id="T-002")
        self.assertEqual("resolved", result["status"])

    # --- 缺口代碼的形狀 ---

    def test_ticket_gaps_are_format_class(self):
        """這六個缺口**都是資料寫錯／狀態不對** → 格式類（不燒退件預算）。"""
        codes = (workflow.GAP_TICKET_RESEARCH_WITHOUT_GRILLING,
                 workflow.GAP_TICKET_HUMAN_EVIDENCE_MISSING,
                 workflow.GAP_TICKET_ANSWER_MISSING,
                 workflow.GAP_TICKET_ALREADY_CLOSED,
                 workflow.GAP_TICKET_ALREADY_CLAIMED,
                 workflow.GAP_TICKET_ONE_PER_DISPATCH)
        for code in codes:
            self.assertIn(code, workflow.FORMAT_GAPS,
                          "%s 應該是格式類缺口" % code)
            self.assertEqual("format", workflow.gap_class(code))

    def test_ticket_gaps_have_hints(self):
        """每個缺口代碼都要有**人看得懂的說明**（缺哪一項、怎麼補）。"""
        codes = (workflow.GAP_TICKET_RESEARCH_WITHOUT_GRILLING,
                 workflow.GAP_TICKET_HUMAN_EVIDENCE_MISSING,
                 workflow.GAP_TICKET_ANSWER_MISSING,
                 workflow.GAP_TICKET_ALREADY_CLOSED,
                 workflow.GAP_TICKET_ALREADY_CLAIMED,
                 workflow.GAP_TICKET_ONE_PER_DISPATCH)
        for code in codes:
            self.assertIn(code, workflow.GAP_HINTS, "%s 沒有說明" % code)
            self.assertTrue(workflow.GAP_HINTS[code].strip())


class WayfinderTicketToolTest(unittest.TestCase):
    """**MCP 工具面**（2026-12-31 完整規劃 §3.3b）：四個決策票工具。

    這裡守的是**介面契約**：工具註冊了、參數過得去、守衛退件時
    **缺口代碼原樣回給角色**（角色才知道要補哪一欄）。
    """

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="fbf-wayfinder-ticket-tool-")
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self._old_root = os.environ.get(mcp_server.ENV_PROJECT_ROOT)
        os.environ[mcp_server.ENV_PROJECT_ROOT] = self.tmp
        self.addCleanup(self._restore_env)
        self.server = mcp_server.MCPServer(resident=False)
        self.addCleanup(self.server.close)
        # **先建好正本**——MCP 不會自動建立專案（不該有那種副作用）。
        seed = store.connect(self.tmp)
        store.init_db(seed)
        seed.close()
        self.conn = self.server.coordinator_for(self.tmp).conn
        # **席位**（人類先建，session 才認領）——領票要記錄是誰領的。
        with store.tx(self.conn):
            self.conn.execute(
                "INSERT INTO roles(role, short_name, session_id, agent, status,"
                " project_code, workdir, created_at)"
                " VALUES ('PLANNER', 'P1', NULL, 'opencode', 'active', '', '', ?)",
                (store.now(),))
            self.conn.execute(
                "INSERT INTO maps(id, destination, created_at, updated_at)"
                " VALUES ('MAP-001', '走完要拿到什麼', ?, ?)",
                (store.now(), store.now()))
        self._call("fbflow_register",
                   {"role": "PLANNER", "short_name": "P1"})

    def _restore_env(self):
        if self._old_root is None:
            os.environ.pop(mcp_server.ENV_PROJECT_ROOT, None)
        else:
            os.environ[mcp_server.ENV_PROJECT_ROOT] = self._old_root

    def _call(self, name, args, session=SESSION):
        params = {"_meta": {mcp_server.META_SESSION_KEY: session}}
        return self.server.call_tool(name, args, params)

    # -- 註冊形狀 --

    def test_four_ticket_tools_are_registered(self):
        """四個決策票工具**都要註冊**（角色看得見才用得到）。"""
        names = {tool["name"] for tool in mcp_server.TOOLS}
        for name in ("fbflow_ticket_create", "fbflow_ticket_claim",
                     "fbflow_ticket_resolve", "fbflow_ticket_close_oos"):
            self.assertIn(name, names, "少了 %s" % name)

    def test_ticket_tools_have_parameter_schemas(self):
        """每個工具都要有**參數白名單與必填欄位**（形狀比照既有工具）。"""
        by_name = {tool["name"]: tool for tool in mcp_server.TOOLS}
        expectations = {
            "fbflow_ticket_create": ({"map_id", "type", "title", "question",
                                      "assets", "blocked_by"},
                                     {"map_id", "type", "title", "question"}),
            "fbflow_ticket_claim": ({"ticket_id"}, {"ticket_id"}),
            "fbflow_ticket_resolve": ({"ticket_id", "answer", "human_evidence",
                                       "task_id"}, {"ticket_id", "answer"}),
            "fbflow_ticket_close_oos": ({"ticket_id", "reason"},
                                        {"ticket_id", "reason"}),
        }
        for name, (allowed, required) in expectations.items():
            tool = by_name[name]
            self.assertEqual(allowed, set(tool["allowed"]), "%s 的參數白名單不對" % name)
            self.assertEqual(required, set(tool["required"]),
                             "%s 的必填欄位不對" % name)
            self.assertIn("inputSchema", tool)

    # -- 行為 --

    def test_create_claim_resolve_through_tools(self):
        """開票 → 領票 → 解決（**守衛過才過**）。"""
        created = self._call("fbflow_ticket_create", {
            "map_id": "MAP-001", "type": "grilling", "title": "使用者要什麼",
            "question": "使用者要哪一種流程？"})
        self.assertTrue(created.get("ok"), "開票失敗：%s" % created)
        ticket_id = created["data"]["ticket_id"]
        self.assertTrue(ticket_id.startswith("DT-"))

        claimed = self._call("fbflow_ticket_claim", {"ticket_id": ticket_id})
        self.assertTrue(claimed.get("ok"), "領票失敗：%s" % claimed)
        self.assertEqual("PLANNER/P1", claimed["data"]["claimed_by"])

        # **沒有人的證據** → 退件，缺口代碼原樣回來。
        rejected = self._call("fbflow_ticket_resolve", {
            "ticket_id": ticket_id, "answer": "使用者這樣說"})
        self.assertFalse(rejected.get("ok"), "沒有人的證據不該過")
        self.assertEqual(workflow.GAP_TICKET_HUMAN_EVIDENCE_MISSING,
                         rejected["code"])

        resolved = self._call("fbflow_ticket_resolve", {
            "ticket_id": ticket_id, "answer": "使用者要舊的那種流程",
            "human_evidence": "使用者原話：舊的那種流程就可以"})
        self.assertTrue(resolved.get("ok"), "解決失敗：%s" % resolved)
        self.assertEqual("resolved", resolved["data"]["status"])

    def test_claim_twice_returns_gap_code(self):
        """已被領的票再領 → **退件**（缺口代碼 `ticket.already_claimed`）。"""
        created = self._call("fbflow_ticket_create", {
            "map_id": "MAP-001", "type": "task", "title": "要人給資料",
            "question": "匯出資料放哪裡？"})
        ticket_id = created["data"]["ticket_id"]
        self.assertTrue(self._call("fbflow_ticket_claim",
                                   {"ticket_id": ticket_id}).get("ok"))
        again = self._call("fbflow_ticket_claim", {"ticket_id": ticket_id})
        self.assertFalse(again.get("ok"))
        self.assertEqual(workflow.GAP_TICKET_ALREADY_CLAIMED, again["code"])

    def test_close_oos_through_tool_creates_fog_item(self):
        """超界關閉（走工具）→ 地圖上多一筆「確定不做」。"""
        created = self._call("fbflow_ticket_create", {
            "map_id": "MAP-001", "type": "research", "title": "查舊系統排程",
            "question": "舊系統怎麼排程？"})
        ticket_id = created["data"]["ticket_id"]
        closed = self._call("fbflow_ticket_close_oos", {
            "ticket_id": ticket_id, "reason": "這張地圖不管舊系統"})
        self.assertTrue(closed.get("ok"), "超界關閉失敗：%s" % closed)
        self.assertEqual("closed_oos", closed["data"]["status"])
        row = self.conn.execute(
            "SELECT status, description, reason FROM fog_items"
            " WHERE map_id = 'MAP-001'").fetchone()
        self.assertIsNotNone(row, "超界關閉沒有產生迷霧")
        self.assertEqual("out_of_scope", row["status"])
        self.assertEqual("查舊系統排程", row["description"])
        self.assertEqual("這張地圖不管舊系統", row["reason"])

    def test_resolve_unknown_ticket_is_not_found(self):
        """不存在的票 → `NOT-FOUND`（不是「內容不合格」）。"""
        payload = self._call("fbflow_ticket_resolve",
                             {"ticket_id": "DT-404", "answer": "x"})
        self.assertFalse(payload.get("ok"))
        self.assertEqual(mcp_server.CODE_NOT_FOUND, payload["code"])


if __name__ == "__main__":
    unittest.main()
