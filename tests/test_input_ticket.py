"""**驗收條款引用手工準備票**（2025-12-31 完整規劃 §5.1a）。

**病根**：`checks.needs_user` 是自由文字——寫了要人給什麼，但**沒有狀態、
沒有追蹤、給了沒人跑**。§5.1 把「需要人輸入」變成手工準備票
（`decision_tickets.type='task'`）：有狀態、會暴露、解決時記錄事實。

**這個檔守四件事**（規格 §14.4 的 5.1 案例）：

1. **要人資料的條款沒掛票 → 退件** `check.input_ticket_missing`。
2. **掛錯型別的票 → 退件**（票必須是 `type='task'` 的手工準備票）。
3. **一張票可以給多條條款用**（一次投放解多條）→ 照樣放行。
4. **需求沒掛地圖時，引擎自動建一張地圖再開票**（不要因為沒地圖就開不了票）。

**紅燈怎麼來的**：§5.1a 之前引擎沒有 `check.input_ticket_missing`，
`needs_user` 非空的條款不管有沒有票都照收 → 資料要來了沒人知道。
"""
from __future__ import annotations

import os
import shutil
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from fbf_engine import engine, mcp_server, store, workflow  # noqa: E402
from tests.test_fbf_engine import Harness, human_doc  # noqa: E402


def manual_check(check_id="AC-01", **over):
    """一條**要人給資料**的待人測條款（規格 §5.1a 的形狀）。"""
    item = {
        "id": check_id,
        "requirement_id": "R-001",
        "method": "用這條需求要的那份資料跑一次，比對結果與手算值一致",
        "scope": "使用者給的資料",
        "threshold": "結果一致",
        "evidence": "out.txt",
        "required": True,
        "execution_kind": "manual",
        "manual_needs": "一份可用的測試資料",
        "manual_how": "把資料放進去，跑一次，看結果",
        "needs_user": "這條需求要的那份資料",
        # **10.9.12：要人給資料的條款 → 必須附決策文件**。
        "human_doc": human_doc(),
    }
    item.update(over)
    return item


class InputTicketHarness(Harness):
    """共用輔助：開票、宣告驗收方式、看缺口代碼。"""

    def make_map(self, destination="測試地圖"):
        """手動開一張地圖（給「有地圖」的開票路徑用）。"""
        with store.tx(self.conn):
            self.conn.execute(
                "INSERT INTO maps(id, destination, status, created_at, updated_at)"
                " VALUES ('MAP-001', ?, 'walking', ?, ?)",
                (destination, store.now(), store.now()))
        return "MAP-001"

    def make_ticket(self, ticket_type="task", map_id="", requirement_id="",
                    input_path=""):
        """開一張票（`map_id`／`requirement_id` 二擇一）。"""
        return engine.create_ticket(
            self.conn, map_id, ticket_type, "要人給的資料", "資料放哪裡？",
            session_id="ses_planner", input_path=input_path,
            requirement_id=requirement_id)

    def design(self):
        self.make_work()
        self.coordinator.tick()
        self.submit(workflow.DESIGN, self.design_payload(), "ses_thinker")

    def declare(self, items):
        """宣告驗收方式 → 回缺口代碼字串。"""
        payload = self.acceptance_payload()
        payload["checks"] = items
        self.submit(workflow.ACCEPTANCE_DESIGN, payload, "ses_planner")
        row = self.conn.execute(
            "SELECT gaps FROM submissions ORDER BY id DESC LIMIT 1").fetchone()
        return (row["gaps"] or "") if row else ""


class TestInputTicketGuard(InputTicketHarness):
    """**守衛：條款與票的對得上**（規格 §5.1a 規則 1、3）。"""

    def test_要人資料的條款沒掛票被退(self):
        """**核心新規則**：`needs_user` 非空卻沒掛手工準備票 → 退件。"""
        self.design()
        gaps = self.declare([manual_check()])
        self.assertIn(workflow.GAP_CHECK_INPUT_TICKET_MISSING, gaps)

    def test_掛不存在的票被退(self):
        """票編號寫了但那張票不存在 → 一樣退回（缺票）。"""
        self.design()
        gaps = self.declare([manual_check(input_ticket_id="DT-999")])
        self.assertIn(workflow.GAP_CHECK_INPUT_TICKET_MISSING, gaps)

    def test_掛錯型別的票被退(self):
        """**票必須是手工準備票**（`type='task'`）——查資料票不行。"""
        self.design()
        self.make_map()
        ticket = self.make_ticket("research", map_id="MAP-001")
        gaps = self.declare([
            manual_check(input_ticket_id=ticket["ticket_id"])])
        self.assertIn(workflow.GAP_CHECK_INPUT_TICKET_MISSING, gaps)

    def test_一張票可以給多條條款用(self):
        """**一次投放解多條**（規格 §5.1a 規則 3）→ 照樣放行。"""
        self.design()
        self.make_map()
        ticket = self.make_ticket("task", map_id="MAP-001")
        gaps = self.declare([
            manual_check("AC-01", input_ticket_id=ticket["ticket_id"]),
            manual_check("AC-02", input_ticket_id=ticket["ticket_id"]),
        ])
        self.assertNotIn(workflow.GAP_CHECK_INPUT_TICKET_MISSING, gaps)
        checks = workflow.current_checks(self.conn, "W-001")
        self.assertEqual(checks["AC-01"]["input_ticket_id"], ticket["ticket_id"])
        self.assertEqual(checks["AC-02"]["input_ticket_id"], ticket["ticket_id"])

    def test_票的關聯真的寫進正本(self):
        """條款引用哪張票要留下來（事後查得到「等的是哪張票」）。"""
        self.design()
        self.make_map()
        ticket = self.make_ticket("task", map_id="MAP-001")
        self.declare([manual_check(input_ticket_id=ticket["ticket_id"])])
        row = self.conn.execute(
            "SELECT input_ticket_id FROM checks WHERE work_id = 'W-001'"
            " AND id = 'AC-01'").fetchone()
        self.assertEqual(ticket["ticket_id"], row["input_ticket_id"])


class TestMapForRequirement(InputTicketHarness):
    """**需求沒掛地圖 → 引擎自動建一張**（規格 §5.1a 開票方式）。"""

    def test_需求沒地圖時自動建地圖開票(self):
        """**不要因為沒地圖就開不了票**（規格 §5.1a）。"""
        before = self.conn.execute(
            "SELECT COUNT(*) AS n FROM maps").fetchone()["n"]
        result = self.make_ticket("task", requirement_id="R-001")
        after = self.conn.execute(
            "SELECT COUNT(*) AS n FROM maps").fetchone()["n"]
        self.assertEqual(before + 1, after, "應該自動建一張地圖")
        row = self.conn.execute(
            "SELECT * FROM maps WHERE id = ?", (result["map_id"],)).fetchone()
        self.assertIsNotNone(row, "地圖沒建起來")
        self.assertEqual("walking", row["status"])
        # **destination 用需求標題**。
        requirement = self.conn.execute(
            "SELECT text FROM requirements WHERE id = 'R-001'").fetchone()
        self.assertIn(requirement["text"][:10], row["destination"])
        # **需求掛上這張地圖**。
        linked = self.conn.execute(
            "SELECT map_id FROM requirements WHERE id = 'R-001'").fetchone()
        self.assertEqual(result["map_id"], linked["map_id"])

    def test_自動建的地圖只掛這張票(self):
        """「**只有這張票**的地圖」→ 這張地圖上只有這一張票。"""
        result = self.make_ticket("task", requirement_id="R-001")
        rows = self.conn.execute(
            "SELECT id FROM decision_tickets WHERE map_id = ?",
            (result["map_id"],)).fetchall()
        self.assertEqual(1, len(rows))
        self.assertEqual(result["ticket_id"], rows[0]["id"])

    def test_需求已經有地圖就用那張(self):
        """需求已經掛了地圖 → **不要另建一張**。"""
        self.make_map("原本的地圖")
        with store.tx(self.conn):
            self.conn.execute(
                "UPDATE requirements SET map_id = 'MAP-001' WHERE id = 'R-001'")
        before = self.conn.execute(
            "SELECT COUNT(*) AS n FROM maps").fetchone()["n"]
        result = self.make_ticket("task", requirement_id="R-001")
        after = self.conn.execute(
            "SELECT COUNT(*) AS n FROM maps").fetchone()["n"]
        self.assertEqual(before, after, "不該另建地圖")
        self.assertEqual("MAP-001", result["map_id"])


class TestInputTicketTool(unittest.TestCase):
    """**MCP 工具面**：`fbflow_input_ticket_create`（規格 §5.1a／§5.4a）。

    守的是**介面契約**：工具註冊了、參數過得去、守衛退件時
    **缺口代碼原樣回來**（角色才知道要補哪一欄）。
    """

    SESSION = "ses_planner"

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="fbf-input-ticket-tool-")
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self._old_root = os.environ.get(mcp_server.ENV_PROJECT_ROOT)
        os.environ[mcp_server.ENV_PROJECT_ROOT] = self.tmp
        self.addCleanup(self._restore_env)
        self.server = mcp_server.MCPServer(resident=False)
        self.addCleanup(self.server.close)
        seed = store.connect(self.tmp)
        store.init_db(seed)
        seed.close()
        self.coordinator = self.server.coordinator_for(self.tmp)
        self.conn = self.coordinator.conn
        with store.tx(self.conn):
            self.conn.execute(
                "INSERT INTO roles(role, short_name, session_id, agent, status,"
                " project_code, workdir, created_at)"
                " VALUES (?,?,NULL,'opencode','active','','',?)",
                ("PLANNER", "P1", store.now()))
            self.conn.execute(
                "INSERT INTO requirements(id, text, success_criterion, confirmed_at,"
                " premortem, created_at) VALUES (?,?,?,?,?,?)",
                ("R-001", "做出可驗收的產物", "產物存在且雜湊相符", store.now(),
                 "[]", store.now()))
        self._call("fbflow_register", {"role": "PLANNER", "short_name": "P1"})

    def _restore_env(self):
        if self._old_root is None:
            os.environ.pop(mcp_server.ENV_PROJECT_ROOT, None)
        else:
            os.environ[mcp_server.ENV_PROJECT_ROOT] = self._old_root

    def _call(self, name, args, session=SESSION):
        params = {"_meta": {mcp_server.META_SESSION_KEY: session}}
        return self.server.call_tool(name, args, params)

    def test_the_tool_is_registered_with_its_schema(self):
        """**工具要註冊**，參數白名單與必填欄位要寫死。"""
        tool = next((item for item in mcp_server.TOOLS
                     if item["name"] == "fbflow_input_ticket_create"), None)
        self.assertIsNotNone(tool, "少了 fbflow_input_ticket_create")
        self.assertEqual({"requirement_id", "title", "question", "input_path"},
                         set(tool["allowed"]))
        self.assertEqual({"requirement_id", "title", "question"},
                         set(tool["required"]))

    def test_the_tool_opens_a_ticket_on_an_auto_created_map(self):
        """**需求沒地圖 → 引擎自動建一張**，票掛在那張地圖上。"""
        result = self._call("fbflow_input_ticket_create", {
            "requirement_id": "R-001", "title": "要人給的資料",
            "question": "資料放哪裡？"})
        self.assertTrue(result.get("ok"), "開票失敗：%s" % result)
        ticket_id = result["data"]["ticket_id"]
        row = self.conn.execute(
            "SELECT * FROM decision_tickets WHERE id = ?",
            (ticket_id,)).fetchone()
        self.assertEqual("task", row["type"])
        linked = self.conn.execute(
            "SELECT map_id FROM requirements WHERE id = 'R-001'").fetchone()
        self.assertEqual(row["map_id"], linked["map_id"])

    def test_the_tool_rejects_a_bad_input_path_with_the_gap_code(self):
        """**投放路徑不合法 → 缺口代碼原樣回來**。"""
        result = self._call("fbflow_input_ticket_create", {
            "requirement_id": "R-001", "title": "要人給的資料",
            "question": "資料放哪裡？", "input_path": "../outside.csv"})
        self.assertFalse(result.get("ok"), "不合法路徑不該過")
        self.assertEqual(workflow.GAP_TICKET_INPUT_PATH_INVALID,
                         result["code"])


if __name__ == "__main__":
    unittest.main()
