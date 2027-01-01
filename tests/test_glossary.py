"""**詞彙表（glossary）**（2026-12-31 完整規劃 §2.2）。

**這組測試守什麼**：訪談結論只沉在 `requirements.interview` 的 JSON 裡，
不沉成跨工單詞彙 → 同一個詞在不同工單被不同理解，引擎不知道。
§2.2a 的詞彙表就是那本**詞彙表**：術語、定義、別名、出處。

**這個檔守三件事**：
- **§2.2a 表形狀**：欄位齊不齊、預設值對不對、可空欄位是不是真的可空、
  **部分唯一索引**（只對 `status='active'` 生效）有沒有真的擋。
- **§2.2b 訪談交件帶術語**：新術語落表、同術語同定義只更新時間、
  同術語**不同定義整場退回**（不靜默覆蓋）。
- **§2.2c 詞彙修訂**：舊列標退場、新列生效、journal 留痕。
- **§2.2d 詞彙投遞**：拆單／設計／驗收設計三棒的提示詞帶得上術語。
"""
from __future__ import annotations

import json
import shutil
import sqlite3
import tempfile
import unittest

from fbf_engine import engine, mcp_server, prompts, store, workflow
from tests.test_fbf_engine import Harness
from tests.test_mcp_server import MCPHarness, PLANNER, THINKER

#: `glossary` 表的欄位（規格 §2.2a 逐字照抄）。
GLOSSARY_COLUMNS = (
    "id", "term", "definition", "aliases", "requirement_id", "project_code",
    "status", "created_at", "updated_at",
)

#: `glossary.status` 的合法值（規格 §2.2a：active 生效中／retired 退場）。
GLOSSARY_STATUSES = ("active", "retired")


def _columns(conn: sqlite3.Connection, table: str) -> set:
    return {row["name"] for row in conn.execute("PRAGMA table_info(%s)" % table)}


def _tables(conn: sqlite3.Connection) -> set:
    return {row["name"] for row in conn.execute(
        "SELECT name FROM sqlite_master WHERE type = 'table'")}


class GlossarySchemaTest(unittest.TestCase):
    """`glossary`：欄位齊不齊、預設值對不對、可空欄位是不是真的可空。"""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="fbf-glossary-")
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        # **用協調器自己的連線**——同一個檔案開兩條連線會互相鎖。
        self.coordinator = engine.Coordinator(self.tmp)
        self.addCleanup(self.coordinator.close)
        self.conn = self.coordinator.conn

    def _insert_term(self, term: str, definition: str = "一句話定義", status=None):
        """落一列詞彙。`status` 不給就是用表預設值。"""
        with store.tx(self.conn):
            if status is None:
                self.conn.execute(
                    "INSERT INTO glossary(term, definition, created_at, updated_at)"
                    " VALUES (?, ?, ?, ?)",
                    (term, definition, store.now(), store.now()))
            else:
                self.conn.execute(
                    "INSERT INTO glossary(term, definition, status, created_at, updated_at)"
                    " VALUES (?, ?, ?, ?, ?)",
                    (term, definition, status, store.now(), store.now()))

    # --- 欄位與預設值 ---

    def test_glossary_table_has_all_columns(self):
        """詞彙表的欄位要齊（規格 §2.2a 逐字照抄）。"""
        columns = _columns(self.conn, "glossary")
        for column in GLOSSARY_COLUMNS:
            self.assertIn(column, columns, "glossary 表少了 %s 欄位" % column)

    def test_glossary_defaults(self):
        """不給的欄位要有預設值：status='active'、aliases='[]'。"""
        self._insert_term("決策紀錄")
        row = self.conn.execute(
            "SELECT * FROM glossary ORDER BY id DESC LIMIT 1").fetchone()
        self.assertEqual("active", row["status"])
        self.assertEqual("[]", row["aliases"])

    def test_glossary_status_value_domain(self):
        """`glossary.status` 的合法值域照規格（active／retired）。"""
        self.assertEqual(("active", "retired"), GLOSSARY_STATUSES)
        for index, status in enumerate(GLOSSARY_STATUSES):
            self._insert_term("術語-%d" % index, status=status)
            row = self.conn.execute(
                "SELECT status FROM glossary WHERE term = ?", ("術語-%d" % index,)).fetchone()
            self.assertEqual(status, row["status"])

    def test_glossary_optional_columns_are_nullable(self):
        """`requirement_id`／`project_code` 是可空的（可空 = NULL，不是空字串）。"""
        self._insert_term("可空術語")
        row = self.conn.execute(
            "SELECT requirement_id, project_code FROM glossary"
            " WHERE term = '可空術語'").fetchone()
        self.assertIsNone(row["requirement_id"])
        self.assertIsNone(row["project_code"])

    def test_glossary_keeps_source_and_project_code(self):
        """填了就要留得住：出處需求與專案代碼都要讀得回來。"""
        with store.tx(self.conn):
            self.conn.execute(
                "INSERT INTO requirements(id, text, success_criterion, created_at)"
                " VALUES ('R-001', '做東西', '做出來', ?)", (store.now(),))
            self.conn.execute(
                "INSERT INTO glossary(term, definition, requirement_id, project_code,"
                " created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?)",
                ("落地驗證", "要有證據", "R-001", "PRJ-000001",
                 store.now(), store.now()))
        row = self.conn.execute(
            "SELECT requirement_id, project_code FROM glossary"
            " WHERE term = '落地驗證'").fetchone()
        self.assertEqual("R-001", row["requirement_id"])
        self.assertEqual("PRJ-000001", row["project_code"])

    # --- 部分唯一索引（只對 status='active' 生效） ---

    def test_glossary_active_term_cannot_duplicate(self):
        """生效中的同一個術語**不可重複**——這是詞彙表的把關點。"""
        self._insert_term("重複術語")
        with self.assertRaises(sqlite3.IntegrityError):
            self._insert_term("重複術語")

    def test_glossary_retired_and_active_same_term_can_coexist(self):
        """**一筆 retired 加一筆 active 同 term 可以共存**（修訂的形狀）。"""
        self._insert_term("被改過的術語", definition="舊定義", status="retired")
        self._insert_term("被改過的術語", definition="新定義")
        rows = self.conn.execute(
            "SELECT definition, status FROM glossary WHERE term = '被改過的術語'"
            " ORDER BY id").fetchall()
        self.assertEqual(2, len(rows))
        self.assertEqual("舊定義", rows[0]["definition"])
        self.assertEqual("retired", rows[0]["status"])
        self.assertEqual("新定義", rows[1]["definition"])
        self.assertEqual("active", rows[1]["status"])

    def test_glossary_unique_index_only_covers_active(self):
        """**索引只對 `status='active'` 生效**：兩筆退場的同術語不打架。"""
        self._insert_term("兩筆退場", definition="退場一", status="retired")
        self._insert_term("兩筆退場", definition="退場二", status="retired")
        rows = self.conn.execute(
            "SELECT COUNT(*) AS n FROM glossary WHERE term = '兩筆退場'").fetchone()
        self.assertEqual(2, rows["n"])

    # --- 舊資料庫 ---

    def _legacy_db(self) -> str:
        """造一個「詞彙表之前」的資料庫：沒有 `glossary` 這張表。"""
        legacy = tempfile.mkdtemp(prefix="fbf-glossary-legacy-")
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
        conn.execute("DROP TABLE IF EXISTS glossary")
        conn.commit()
        conn.close()
        return legacy

    def test_legacy_db_opens_without_error(self):
        """舊資料庫開新版不炸（不拋例外就是過）。"""
        legacy = self._legacy_db()
        conn = store.connect(legacy)
        self.addCleanup(conn.close)
        store.init_db(conn)

    def test_legacy_upgrade_creates_glossary_table(self):
        """新表自動補齊（不是報錯、不是要人手動升級）。"""
        legacy = self._legacy_db()
        conn = store.connect(legacy)
        self.addCleanup(conn.close)
        store.init_db(conn)
        self.assertIn("glossary", _tables(conn))
        for column in GLOSSARY_COLUMNS:
            self.assertIn(column, _columns(conn, "glossary"),
                          "glossary.%s 沒有補回來" % column)

    def test_legacy_old_rows_are_readable(self):
        """**舊資料不被回頭清算**：舊需求讀得出來，且沒被回頭塞詞彙。"""
        legacy = self._legacy_db()
        conn = store.connect(legacy)
        self.addCleanup(conn.close)
        store.init_db(conn)
        row = conn.execute(
            "SELECT id, text FROM requirements WHERE id = 'R-900'").fetchone()
        self.assertIsNotNone(row, "舊需求不見了")
        self.assertEqual("舊需求", row["text"])
        count = conn.execute("SELECT COUNT(*) AS n FROM glossary").fetchone()["n"]
        self.assertEqual(0, count, "舊需求不該被回頭寫進詞彙表")


#: 一份**合法**的訪談紀錄（契約形狀）＋可選的詞彙。
GOOD_ROUNDS = [{
    "questions": [{"id": "Q1", "kind": "decision", "question_kind": "preference",
                   "question": "這個需求要驗到哪一層？", "blocked_by": [],
                   "recommendation": "邏輯層", "answer": "邏輯層就好"}],
    "open": [], "assumptions": [],
}]


def interview_with(glossary=None):
    """合法訪談紀錄；`glossary` 給了就帶上（2.2b 的頂層選填欄位）。"""
    interview = {"needs_map": False, "covers": ["R-001"], "rounds": GOOD_ROUNDS}
    if glossary is not None:
        interview["glossary"] = glossary
    return interview


class GlossarySubmissionTest(Harness):
    """**2.2b：訪談交件帶術語**——術語怎麼沉進詞彙表。"""

    def setUp(self):
        super().setUp()
        # **未確認且未訪談**的需求 → 引擎才會派訪談棒。
        with store.tx(self.conn):
            self.conn.execute(
                "UPDATE requirements SET confirmed_at = NULL, interview = ''"
                " WHERE id = 'R-001'")

    def _grill_task(self):
        self.coordinator.tick()
        return self.conn.execute(
            "SELECT * FROM tasks WHERE stage = ? AND status = 'open'",
            (workflow.STAGE_GRILL,)).fetchone()

    def _terms(self):
        return self.conn.execute(
            "SELECT term, definition, aliases, status, requirement_id, updated_at"
            " FROM glossary ORDER BY id").fetchall()

    def test_a_new_term_lands_in_the_glossary(self):
        """**新術語落表**——術語、定義、別名都留得住。"""
        task = self._grill_task()
        self.coordinator.complete_grill_notes(
            task["id"], task["assigned_session"],
            interview_with([{"term": "退件預算", "definition": "退件次數的上限",
                             "aliases": ["預算"]}]))
        rows = self._terms()
        self.assertEqual(1, len(rows))
        self.assertEqual("退件預算", rows[0]["term"])
        self.assertEqual("退件次數的上限", rows[0]["definition"])
        self.assertEqual(["預算"], json.loads(rows[0]["aliases"]))
        self.assertEqual("active", rows[0]["status"])

    def test_aliases_may_be_omitted(self):
        """`aliases` 可省略——視為空陣列（規格 §2.2b）。"""
        task = self._grill_task()
        self.coordinator.complete_grill_notes(
            task["id"], task["assigned_session"],
            interview_with([{"term": "沒別名的術語", "definition": "一句話"}]))
        rows = self._terms()
        self.assertEqual("[]", rows[0]["aliases"])

    def test_the_glossary_is_optional(self):
        """**沒帶術語也要能交件**（`glossary` 是選填欄位）。"""
        task = self._grill_task()
        self.coordinator.complete_grill_notes(
            task["id"], task["assigned_session"], interview_with())
        self.assertEqual([], self._terms())
        row = self.conn.execute(
            "SELECT status FROM tasks WHERE id = ?", (task["id"],)).fetchone()
        self.assertEqual("done", row["status"])

    def test_the_same_term_with_the_same_definition_only_touches_the_time(self):
        """**同術語同定義 → 不新增列**，只更新 `updated_at`。"""
        with store.tx(self.conn):
            self.conn.execute(
                "INSERT INTO glossary(term, definition, created_at, updated_at)"
                " VALUES (?,?,?,?)",
                ("術語", "原本的定義", "2000-01-01T00:00:00", "2000-01-01T00:00:00"))
        task = self._grill_task()
        self.coordinator.complete_grill_notes(
            task["id"], task["assigned_session"],
            interview_with([{"term": "術語", "definition": "原本的定義"}]))
        rows = self._terms()
        self.assertEqual(1, len(rows), "同定義不該新增一列")
        self.assertNotEqual("2000-01-01T00:00:00", rows[0]["updated_at"],
                            "同定義要把 updated_at 更新掉")

    def test_a_conflicting_definition_rejects_the_whole_submission(self):
        """**同術語不同定義 → 整場退回**——不靜默覆蓋、也不套用一半。"""
        with store.tx(self.conn):
            self.conn.execute(
                "INSERT INTO glossary(term, definition, created_at, updated_at)"
                " VALUES (?,?,?,?)",
                ("術語", "舊的定義", store.now(), store.now()))
        task = self._grill_task()
        with self.assertRaises(ValueError) as caught:
            self.coordinator.complete_grill_notes(
                task["id"], task["assigned_session"],
                interview_with([
                    {"term": "術語", "definition": "新的定義"},
                    {"term": "一起被退回的術語", "definition": "另一句話"}]))
        self.assertIn(workflow.GAP_GLOSSARY_DEFINITION_CONFLICT,
                      str(caught.exception))
        # **整場退回**：連同一場裡沒衝突的那筆都沒有落表。
        rows = self._terms()
        self.assertEqual(1, len(rows), "衝突時不該套用任何一筆")
        self.assertEqual("舊的定義", rows[0]["definition"], "舊定義不能被覆蓋")
        # 訪談紀錄也沒有寫進去（棒子還開著，等改完再交）。
        row = self.conn.execute(
            "SELECT interview FROM requirements WHERE id = 'R-001'").fetchone()
        self.assertEqual("", row["interview"] or "")
        row = self.conn.execute(
            "SELECT status FROM tasks WHERE id = ?", (task["id"],)).fetchone()
        self.assertEqual("open", row["status"], "退件的棒子不能被收掉")

    def test_the_conflict_is_recorded_as_a_rejection(self):
        """**退件要留痕**——缺口代碼進正本（人查得到發生過什麼）。"""
        with store.tx(self.conn):
            self.conn.execute(
                "INSERT INTO glossary(term, definition, created_at, updated_at)"
                " VALUES (?,?,?,?)",
                ("術語", "舊的定義", store.now(), store.now()))
        task = self._grill_task()
        with self.assertRaises(ValueError):
            self.coordinator.complete_grill_notes(
                task["id"], task["assigned_session"],
                interview_with([{"term": "術語", "definition": "新的定義"}]))
        rows = self.conn.execute(
            "SELECT gaps FROM decisions WHERE action = 'rejected'").fetchall()
        self.assertTrue(rows, "退件要記進 decisions")
        self.assertIn(workflow.GAP_GLOSSARY_DEFINITION_CONFLICT,
                      rows[-1]["gaps"])

    def test_the_conflict_gap_is_a_format_gap(self):
        """**一次填錯不該燒光「停等人」的退件預算**（比照 DEC-060）。"""
        self.assertEqual("format", workflow.gap_class(
            workflow.GAP_GLOSSARY_DEFINITION_CONFLICT))

    def test_the_conflict_gap_has_a_hint(self):
        """**光有代碼沒用**——要講清楚缺什麼、怎麼補。"""
        hint = workflow.GAP_HINTS[workflow.GAP_GLOSSARY_DEFINITION_CONFLICT]
        self.assertIn("fbflow_glossary_revise", hint)
        self.assertIn("確認", hint)


class GlossaryShapeTest(unittest.TestCase):
    """**2.2b 的形狀守衛**：`glossary` 那一欄寫錯就退件。"""

    def test_a_glossary_that_is_not_a_list_is_rejected(self):
        gaps, _ = workflow.check_interview(
            interview_with({"term": "術語", "definition": "一句話"}))
        self.assertIn(workflow.GAP_GRILL_SHAPE_INVALID, gaps)

    def test_a_term_without_a_definition_is_rejected(self):
        gaps, _ = workflow.check_interview(
            interview_with([{"term": "術語"}]))
        self.assertIn(workflow.GAP_GRILL_SHAPE_INVALID, gaps)

    def test_aliases_that_are_not_a_list_are_rejected(self):
        gaps, _ = workflow.check_interview(
            interview_with([{"term": "術語", "definition": "一句話",
                             "aliases": "別名"}]))
        self.assertIn(workflow.GAP_GRILL_SHAPE_INVALID, gaps)

    def test_a_valid_glossary_passes(self):
        gaps, _ = workflow.check_interview(
            interview_with([{"term": "術語", "definition": "一句話",
                             "aliases": ["別名"]}]))
        self.assertEqual(gaps, [])

    def test_the_contract_shows_the_glossary_field(self):
        """**契約正本**要寫出 `glossary`（角色才知道要交什麼）。"""
        self.assertIn("glossary", workflow.INTERVIEW_CONTRACT["standard"])
        self.assertIn("glossary", workflow.INTERVIEW_CONTRACT["example"])
        # 契約範例自己就要是**合法交件**——不然照抄範例還會被退。
        gaps, _ = workflow.check_interview(
            json.loads(workflow.INTERVIEW_EXAMPLE))
        self.assertEqual(gaps, [])


class GlossaryReviseTest(Harness):
    """**2.2c：詞彙修訂工具**——舊定義退場、新定義生效。"""

    def _insert(self, term: str, definition: str, aliases=None):
        with store.tx(self.conn):
            self.conn.execute(
                "INSERT INTO glossary(term, definition, aliases, created_at, updated_at)"
                " VALUES (?,?,?,?,?)",
                (term, definition, json.dumps(aliases or [], ensure_ascii=False),
                 store.now(), store.now()))

    def _rows(self):
        return self.conn.execute(
            "SELECT id, term, definition, aliases, status FROM glossary"
            " ORDER BY id").fetchall()

    def test_revising_retires_the_old_row_and_activates_the_new_one(self):
        """**舊列標退場、新列生效**——歷史留著，新的這筆才是權威。"""
        self._insert("術語", "舊的定義")
        self.coordinator.revise_glossary_term("術語", "新的定義", "跟人確認過了")
        rows = self._rows()
        self.assertEqual(2, len(rows))
        self.assertEqual("retired", rows[0]["status"])
        self.assertEqual("舊的定義", rows[0]["definition"])
        self.assertEqual("active", rows[1]["status"])
        self.assertEqual("新的定義", rows[1]["definition"])

    def test_revising_leaves_a_trace_in_the_journal(self):
        """**journal 記一筆 `glossary.revise`**：舊定義、新定義、原因。"""
        self._insert("術語", "舊的定義")
        self.coordinator.revise_glossary_term("術語", "新的定義", "跟人確認過了")
        rows = self.conn.execute(
            "SELECT detail FROM journal WHERE op = 'glossary.revise'").fetchall()
        self.assertTrue(rows, "修訂要留痕")
        detail = json.loads(rows[-1]["detail"])
        self.assertEqual("舊的定義", detail["old_definition"])
        self.assertEqual("新的定義", detail["new_definition"])
        self.assertEqual("跟人確認過了", detail["reason"])

    def test_aliases_are_kept_when_omitted(self):
        """**`aliases` 省略 → 沿用舊的**（規格 §2.2c）。"""
        self._insert("術語", "舊的定義", aliases=["別名"])
        self.coordinator.revise_glossary_term("術語", "新的定義", "理由")
        rows = self._rows()
        self.assertEqual(["別名"], json.loads(rows[1]["aliases"]))

    def test_revising_an_unknown_term_is_refused(self):
        """**術語不存在 → 退回**（不要憑空造一個術語出來）。"""
        with self.assertRaises(ValueError):
            self.coordinator.revise_glossary_term("沒這個術語", "定義", "理由")
        self.assertEqual([], self._rows())

    def test_revising_without_a_reason_is_refused(self):
        """**修訂要寫理由**——理由會記進 journal（人要看得到為什麼改）。"""
        self._insert("術語", "舊的定義")
        with self.assertRaises(ValueError):
            self.coordinator.revise_glossary_term("術語", "新的定義", "")
        rows = self._rows()
        self.assertEqual(1, len(rows), "沒有理由就不准改")
        self.assertEqual("active", rows[0]["status"])


class GlossaryReviseToolTest(MCPHarness):
    """**2.2c 的 MCP 工具**：`fbflow_glossary_revise`。"""

    def test_the_tool_is_registered_for_the_planner(self):
        """**只有規劃者角色可呼叫**（比照其他工具的角色檢查）。"""
        tool = next(t for t in mcp_server.TOOLS
                    if t["name"] == "fbflow_glossary_revise")
        self.assertEqual(["PLANNER"], tool["for_roles"])
        self.assertIn("term", tool["required"])
        self.assertIn("definition", tool["required"])
        self.assertIn("reason", tool["required"])

    def test_a_thinker_is_denied(self):
        self.bind_all()
        result = self.call("fbflow_glossary_revise",
                           {"term": "術語", "definition": "定義", "reason": "理由"},
                           session=THINKER)
        self.assertFalse(result["ok"])
        self.assertEqual(result["code"], mcp_server.CODE_ROLE_DENIED)

    def test_the_planner_can_revise_a_term(self):
        self.bind_all()
        with store.tx(self.conn):
            self.conn.execute(
                "INSERT INTO glossary(term, definition, created_at, updated_at)"
                " VALUES (?,?,?,?)",
                ("術語", "舊的定義", store.now(), store.now()))
        result = self.call("fbflow_glossary_revise",
                           {"term": "術語", "definition": "新的定義",
                            "reason": "跟人確認過了"}, session=PLANNER)
        self.assertTrue(result["ok"], result)
        rows = self.conn.execute(
            "SELECT status, definition FROM glossary ORDER BY id").fetchall()
        self.assertEqual("retired", rows[0]["status"])
        self.assertEqual("active", rows[1]["status"])
        self.assertEqual("新的定義", rows[1]["definition"])


class GlossaryDeliveryTest(Harness):
    """**2.2d：詞彙投遞**——拆單／設計／驗收設計三棒帶得上術語。"""

    def _insert(self, term: str, definition: str):
        with store.tx(self.conn):
            self.conn.execute(
                "INSERT INTO glossary(term, definition, created_at, updated_at)"
                " VALUES (?,?,?,?)", (term, definition, store.now(), store.now()))

    def _last_dispatch(self):
        row = self.conn.execute(
            "SELECT payload FROM outbox WHERE kind = 'dispatch'"
            " ORDER BY id DESC LIMIT 1").fetchone()
        return str(row["payload"] or "") if row else ""

    def test_the_glossary_section_lists_term_and_definition(self):
        """**每行「術語：定義」**——照規格的排版。"""
        self._insert("退件預算", "退件次數的上限")
        section = prompts.render_glossary_terms(self.conn)
        self.assertIn("退件預算：退件次數的上限", section)

    def test_the_glossary_section_says_the_table_wins(self):
        """**權威句**（規格逐字）：意思以此表為準、不要自行換義。"""
        self._insert("術語", "一句話")
        section = prompts.render_glossary_terms(self.conn)
        self.assertIn("意思以此表為準", section)
        self.assertIn("先走詞彙修訂", section)
        self.assertIn("不要自行換義", section)

    def test_no_terms_means_no_section(self):
        """**沒有術語 → 整段不出現**（不要印空段落）。"""
        self.assertEqual("", prompts.render_glossary_terms(self.conn))

    def test_more_than_fifty_terms_lists_fifty_and_notes_the_total(self):
        """**超過 50 條只列最近更新的 50 條**，並註明總數。"""
        for index in range(60):
            self._insert("術語%02d" % index, "定義%02d" % index)
        section = prompts.render_glossary_terms(self.conn)
        listed = [line for line in section.splitlines()
                  if line.startswith("術語")]
        self.assertEqual(50, len(listed), "最多列 50 條（規格寫死）")
        self.assertIn("60", section, "要註明總數")
        # **最近更新的優先**（最後落表的在最前面）。
        self.assertTrue(section.splitlines()[1].startswith("術語59"),
                        "要列最近更新的那 50 條")

    def test_the_decompose_prompt_carries_the_terms(self):
        """**拆單棒**帶得上術語（工單內容用術語時意思以此表為準）。"""
        self._insert("退件預算", "退件次數的上限")
        text = prompts.render_decompose_prompt(
            "T-000001", "", glossary=prompts.render_glossary_terms(self.conn))
        self.assertIn("退件預算：退件次數的上限", text)

    def test_the_design_prompt_carries_the_terms(self):
        """**設計棒**（解法設計）的派工提示詞帶得上術語。"""
        self._insert("退件預算", "退件次數的上限")
        self.make_work()
        self.coordinator.tick()
        text = self._last_dispatch()
        self.assertIn("退件預算：退件次數的上限", text)

    def test_the_acceptance_design_prompt_carries_the_terms(self):
        """**驗收設計棒**的派工提示詞帶得上術語。"""
        self._insert("退件預算", "退件次數的上限")
        self.make_work()
        self.coordinator.tick()
        self.submit(workflow.DESIGN, self.design_payload(), "ses_thinker")
        text = self._last_dispatch()
        self.assertIn("退件預算：退件次數的上限", text)

    def test_the_prompt_stays_within_the_budget(self):
        """**術語段不能把提示詞撐爆**（上限是 `workflow.PROMPT_LIMIT`）。"""
        for index in range(50):
            self._insert("術語%02d" % index, "定義%02d" % index)
        self.make_work()
        self.coordinator.tick()
        text = self._last_dispatch()
        self.assertLess(len(text), workflow.PROMPT_LIMIT,
                        "派工提示詞 %d 字 → 超過上限 %d"
                        % (len(text), workflow.PROMPT_LIMIT))

    def test_the_prompt_stays_within_the_budget_in_the_worst_case(self):
        """**最壞情境**（50 條術語＋超長 WI＋引擎版本提醒）也要放得下。

        這是 `tests/test_prompt_budget.py` 的同一個最壞情境，
        **多帶了術語段**——術語段不准把提示詞擠出上限。
        """
        from fbf_engine import platform
        for index in range(50):
            self._insert("術語%02d" % index, "定義%02d" % index)
        section = prompts.render_glossary_terms(self.conn)
        long_hint = ("⚠ 引擎已升版（席位 20261101a → 現在 20261126c）："
                     "MCP 工具清單可能是舊的，請人執行 "
                     "`/mcp reconnect fbf-engine`（你無法自己重連）。")
        long_wis = [{"problem": "我" * 400, "solution": "解" * 400}
                    for _ in range(3)]
        for stage in (workflow.DESIGN, workflow.ACCEPTANCE_DESIGN):
            with self.subTest(stage=stage):
                contract = workflow.stage_contract(stage)
                text = platform.build_dispatch_text(
                    {"id": "T-000001", "stage": stage},
                    {"id": "W-001", "version": 2}, contract,
                    contract.get("role", ""), section,
                    method_notes=prompts.method_note(stage),
                    instructions=long_wis, engine_hint=long_hint)
                full = text + "\n\n" + workflow.SESSION_IDLE_RULE
                self.assertLess(len(full), workflow.PROMPT_LIMIT,
                                "%s 棒最壞情境 %d 字 → 超過上限 %d"
                                % (stage, len(full), workflow.PROMPT_LIMIT))


if __name__ == "__main__":
    unittest.main()
