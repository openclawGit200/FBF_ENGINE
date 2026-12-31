"""**待人測清單進狀態**（2025-12-31 完整規劃 §5.3）。

**現況的洞**（規劃 §5.3 的原話）：
> 待人測清單只在讀單張工單時帶出，或人自己跑指令查。
> 狀態查詢、看板、辦公室都沒有。

**這個檔守三件事**：
1. **狀態查詢含三類待人事項**（待人測條款／未解決的手工準備票／等人裁決事項），
   排序依開立時間由舊到新。
2. **數量為零時欄位存在且為空清單**（要能一眼看出「真的沒有」）。
3. **看板資料含待人區塊**。
"""
from __future__ import annotations

import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from fbf_engine import dashboard, store, workflow  # noqa: E402
from tests.test_fbf_engine import Harness  # noqa: E402


class PendingHumanHarness(Harness):
    """共用輔助：種待人測條款、手工準備票、等人裁決事項。"""

    def add_manual_check(self, work_id="W-001", check_id="AC-01",
                         needs="一個真的收信信箱", how="寄一封信看有沒有收到",
                         created_at="2026-01-01T00:00:00"):
        with store.tx(self.conn):
            self.conn.execute(
                "INSERT INTO checks(work_id, id, requirement_id, method, scope,"
                " threshold, evidence, required, execution_kind, layer,"
                " manual_needs, manual_how, created_at)"
                " VALUES (?,?, 'R-001', '人工看', 'scope', '門檻', 'e', 1, 'manual',"
                " 'logic', ?, ?, ?)",
                (work_id, check_id, needs, how, created_at))

    def add_input_ticket_table(self):
        """**手工準備票是第二期（3.3a／5.1a）才有的東西** → 這裡先做出來，
        測第一期的狀態查詢能不能在它存在時讀得到。"""
        with store.tx(self.conn):
            self.conn.execute(
                "CREATE TABLE IF NOT EXISTS decision_tickets("
                "id TEXT PRIMARY KEY, map_id TEXT NOT NULL, type TEXT NOT NULL,"
                " title TEXT NOT NULL, question TEXT NOT NULL,"
                " status TEXT NOT NULL DEFAULT 'open', answer TEXT,"
                " assets TEXT NOT NULL DEFAULT '[]', claimed_by TEXT,"
                " human_evidence TEXT, created_at TEXT NOT NULL,"
                " updated_at TEXT NOT NULL, resolved_at TEXT)")
            self.conn.execute(
                "ALTER TABLE checks ADD COLUMN input_ticket_id TEXT")

    def add_input_ticket(self, ticket_id="DT-001", status="open",
                          created_at="2026-01-01T00:00:00"):
        with store.tx(self.conn):
            self.conn.execute(
                "INSERT INTO decision_tickets(id, map_id, type, title, question,"
                " status, created_at, updated_at)"
                " VALUES (?, 'MAP-001', 'task', '要一組真實資料',"
                " '哪裡拿得到真實資料？', ?, ?, ?)",
                (ticket_id, status, created_at, created_at))

    def link_ticket(self, ticket_id="DT-001", work_id="W-001", check_id="AC-01"):
        with store.tx(self.conn):
            self.conn.execute(
                "UPDATE checks SET input_ticket_id = ? WHERE work_id = ? AND id = ?",
                (ticket_id, work_id, check_id))

    def await_human(self, work_id="W-001"):
        with store.tx(self.conn):
            self.conn.execute(
                "UPDATE works SET awaiting_human = 1, awaiting_reason = 'threshold'"
                " WHERE id = ?", (work_id,))


class TestPendingHumanItems(PendingHumanHarness):
    """**狀態查詢含三類待人事項**。"""

    def test_三類都在(self):
        """**待人測條款／手工準備票／等人裁決**——三類都要在。"""
        self.make_work()
        self.add_manual_check()
        self.add_input_ticket_table()
        self.add_input_ticket()
        self.link_ticket()
        self.await_human()
        items = workflow.pending_human_items(self.conn)
        self.assertEqual(len(items["manual_checks"]), 1)
        self.assertEqual(len(items["input_tickets"]), 1)
        self.assertEqual(len(items["awaiting"]), 1)

    def test_待人測條款的欄位齊全(self):
        """**工單編號、條款編號、要備什麼、怎麼測、票的編號與狀態**。"""
        self.make_work()
        self.add_manual_check()
        self.add_input_ticket_table()
        self.add_input_ticket()
        self.link_ticket()
        item = workflow.pending_human_items(self.conn)["manual_checks"][0]
        self.assertEqual(item["work_id"], "W-001")
        self.assertEqual(item["check_id"], "AC-01")
        self.assertEqual(item["manual_needs"], "一個真的收信信箱")
        self.assertEqual(item["manual_how"], "寄一封信看有沒有收到")
        self.assertEqual(item["input_ticket_id"], "DT-001")
        self.assertEqual(item["input_ticket_status"], "open")

    def test_手工準備票的欄位齊全(self):
        """**票編號、標題、問題、開票時間、被幾條條款引用**。"""
        self.make_work()
        self.add_manual_check()
        self.add_input_ticket_table()
        self.add_input_ticket()
        self.link_ticket()
        ticket = workflow.pending_human_items(self.conn)["input_tickets"][0]
        self.assertEqual(ticket["ticket_id"], "DT-001")
        self.assertEqual(ticket["title"], "要一組真實資料")
        self.assertEqual(ticket["question"], "哪裡拿得到真實資料？")
        self.assertEqual(ticket["opened_at"], "2026-01-01T00:00:00")
        self.assertEqual(ticket["referenced_by"], 1)

    def test_已解決的票不列(self):
        """**已解決的票不再是待人事項**。"""
        self.add_input_ticket_table()
        self.add_input_ticket(status="resolved")
        self.assertEqual(workflow.pending_human_items(self.conn)["input_tickets"], [])

    def test_排序依開立時間由舊到新(self):
        """**由舊到新**——最早開的排最前面。"""
        self.make_work()
        self.add_manual_check(check_id="AC-02", created_at="2026-01-01T00:00:00")
        self.add_manual_check(check_id="AC-01", created_at="2026-02-01T00:00:00")
        items = workflow.pending_human_items(self.conn)["manual_checks"]
        self.assertEqual([i["check_id"] for i in items], ["AC-02", "AC-01"])

    def test_數量零時欄位存在且為空清單(self):
        """**沒有待人事項也要看得見「沒有」**（欄位存在、值是空清單）。"""
        items = workflow.pending_human_items(self.conn)
        self.assertIn("manual_checks", items)
        self.assertIn("input_tickets", items)
        self.assertIn("awaiting", items)
        self.assertEqual(items["manual_checks"], [])
        self.assertEqual(items["input_tickets"], [])
        self.assertEqual(items["awaiting"], [])

    def test_沒有手工準備票的資料庫也不會爆(self):
        """**第二期還沒做**（表還沒建、欄位還沒加）→ 空清單，不報錯。"""
        self.make_work()
        self.add_manual_check()
        items = workflow.pending_human_items(self.conn)
        self.assertEqual(items["input_tickets"], [])
        self.assertEqual(len(items["manual_checks"]), 1)
        self.assertEqual(items["manual_checks"][0]["input_ticket_id"], "")


class TestPendingHumanSurfaces(PendingHumanHarness):
    """**三個地方都要看得到**（MCP 狀態、CLI 狀態、看板）。"""

    def test_mcp狀態含待人事項(self):
        from fbf_engine import mcp_server
        self.make_work()
        self.add_manual_check()
        server = mcp_server.MCPServer.__new__(mcp_server.MCPServer)
        result = server._tool_status(self.coordinator, "ses_planner", {})
        data = result.get("data") or result
        self.assertIn("pending_human", data)
        self.assertEqual(len(data["pending_human"]["manual_checks"]), 1)

    def test_看板資料含待人區塊(self):
        self.make_work()
        self.add_manual_check()
        state = dashboard.collect_state(self.conn)
        self.assertIn("pending_human", state)
        self.assertEqual(len(state["pending_human"]["manual_checks"]), 1)

    def test_看板頁面有待人事項區塊(self):
        """**看板要呈現**（不是只有資料裡有）。"""
        self.assertIn("pending-human", dashboard.PAGE_HTML)
        self.assertIn("待人事項", dashboard.PAGE_HTML)


if __name__ == "__main__":
    unittest.main()
