"""**探路層：決策票的前線**（2026-12-31 完整規劃 §3.4a／§3.4b）。

**這組測試守什麼**：
- **前線定義寫死**：一張決策票在前線上，當且僅當 `status='open'`，
  且它在 `ticket_blocks` 裡的**全部前置票 `status='resolved'`**。
  （前置票超界關閉也算沒解決 → 被擋的票要由重畫地圖棒處理，見 §3.5。）
- **狀態查詢帶前線**（§3.4b）：`maps` 段列出每張**未清空**地圖的
  目的地、狀態、前線票數、迷霧數、已解決票數。

**紅燈怎麼來的**：引擎還沒有 `ticket_frontier` 這個函式 → 呼叫就炸；
狀態查詢還沒有 `maps` 段 → 那一欄不存在。
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
PKG = os.path.dirname(HERE)
sys.path.insert(0, PKG)

from fbf_engine import engine, mcp_server, store  # noqa: E402

CLI = os.path.join(PKG, "fbf.py")

#: 測試用的 session（host 綁定用）。
SESSION = "ses_planner"


class WayfinderFrontierTest(unittest.TestCase):
    """**前線計算**（§3.4a）。"""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="fbf-wayfinder-frontier-")
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        # **用協調器自己的連線**——同一個檔案開兩條連線會互相鎖。
        self.coordinator = engine.Coordinator(self.tmp)
        self.addCleanup(self.coordinator.close)
        self.conn = self.coordinator.conn
        self._insert_map()

    def _insert_map(self, map_id="MAP-001", status="walking"):
        with store.tx(self.conn):
            self.conn.execute(
                "INSERT INTO maps(id, destination, status, created_at, updated_at)"
                " VALUES (?, ?, ?, ?, ?)",
                (map_id, "走完要拿到什麼", status, store.now(), store.now()))
        return map_id

    def _insert_ticket(self, ticket_id, ticket_type="grilling", status="open",
                       created_at=None, title="給人看的標題"):
        stamp = created_at or store.now()
        with store.tx(self.conn):
            self.conn.execute(
                "INSERT INTO decision_tickets(id, map_id, type, title, question,"
                " status, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?)",
                (ticket_id, "MAP-001", ticket_type, title, "要解決的問題",
                 status, stamp, stamp))
        return ticket_id

    def _block(self, ticket_id, blocked_by):
        """`ticket_id` 這張票**被** `blocked_by` 那張擋著。"""
        with store.tx(self.conn):
            self.conn.execute(
                "INSERT INTO ticket_blocks(ticket_id, blocked_by) VALUES (?,?)",
                (ticket_id, blocked_by))

    def _ids(self, rows):
        return [row["id"] for row in rows]

    # --- §3.4a 前線 ---

    def test_ticket_with_unresolved_blocker_is_not_on_frontier(self):
        """**前置票還沒解決** → 這張票不在前線。"""
        self._insert_ticket("DT-001", "research")
        self._insert_ticket("DT-002", "grilling")
        self._block("DT-002", "DT-001")
        frontier = engine.ticket_frontier(self.conn, "MAP-001")
        self.assertEqual(["DT-001"], self._ids(frontier),
                         "被擋的票不該在前線")

    def test_ticket_enters_frontier_after_blocker_resolved(self):
        """**前置票解決了** → 這張票進前線。"""
        self._insert_ticket("DT-001", "research")
        self._insert_ticket("DT-002", "grilling")
        self._block("DT-002", "DT-001")
        self.assertEqual(["DT-001"], self._ids(engine.ticket_frontier(self.conn, "MAP-001")))
        with store.tx(self.conn):
            self.conn.execute(
                "UPDATE decision_tickets SET status = 'resolved' WHERE id = 'DT-001'")
        frontier = engine.ticket_frontier(self.conn, "MAP-001")
        # 前置票自己解決了 → **離開**前線（不是 `open` 了）；
        # 被它擋的那張票**進**前線。
        self.assertEqual(["DT-002"], self._ids(frontier))

    def test_ticket_with_closed_oos_blocker_is_not_on_frontier(self):
        """**前置票超界關閉**也算沒解決 → 這張票不在前線。"""
        self._insert_ticket("DT-001", "research", status="closed_oos")
        self._insert_ticket("DT-002", "grilling")
        self._block("DT-002", "DT-001")
        frontier = engine.ticket_frontier(self.conn, "MAP-001")
        self.assertEqual([], self._ids(frontier),
                         "前置票超界關閉 → 被擋的票不該在前線")

    def test_claimed_ticket_is_not_on_frontier(self):
        """**已被領走的票**不在前線（前線＝還沒人接手的票）。"""
        self._insert_ticket("DT-001", "grilling", status="claimed")
        self.assertEqual([], self._ids(engine.ticket_frontier(self.conn, "MAP-001")))

    def test_frontier_is_ordered_by_opened_time(self):
        """前線票**依開票時間由舊到新**。"""
        self._insert_ticket("DT-001", "grilling", created_at="2026-01-01T09:00:00")
        self._insert_ticket("DT-002", "grilling", created_at="2026-01-02T09:00:00")
        self._insert_ticket("DT-003", "grilling", created_at="2026-01-03T09:00:00")
        frontier = engine.ticket_frontier(self.conn, "MAP-001")
        self.assertEqual(["DT-001", "DT-002", "DT-003"], self._ids(frontier))

    def test_frontier_only_covers_its_own_map(self):
        """前線是**這張地圖**的票——別張地圖的票不算。"""
        self._insert_map("MAP-002")
        self._insert_ticket("DT-001", "grilling")
        with store.tx(self.conn):
            self.conn.execute(
                "INSERT INTO decision_tickets(id, map_id, type, title, question, status,"
                " created_at, updated_at) VALUES ('DT-002', 'MAP-002', 'grilling',"
                " '另一張地圖的票', '另一張地圖的問題', 'open', ?, ?)",
                (store.now(), store.now()))
        self.assertEqual(["DT-001"], self._ids(engine.ticket_frontier(self.conn, "MAP-001")))
        self.assertEqual(["DT-002"], self._ids(engine.ticket_frontier(self.conn, "MAP-002")))


class StatusMapsSectionTest(unittest.TestCase):
    """**狀態查詢帶前線**（§3.4b）：`maps` 段。

    **兩個入口都要帶**：MCP 的 `fbflow_status` 與 CLI 的 `engine status`。
    """

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="fbf-wayfinder-maps-status-")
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
        self._insert_map()

    def _restore_env(self):
        if self._old_root is None:
            os.environ.pop(mcp_server.ENV_PROJECT_ROOT, None)
        else:
            os.environ[mcp_server.ENV_PROJECT_ROOT] = self._old_root

    def _insert_map(self, map_id="MAP-001", status="walking"):
        with store.tx(self.conn):
            self.conn.execute(
                "INSERT INTO maps(id, destination, status, created_at, updated_at)"
                " VALUES (?, ?, ?, ?, ?)",
                (map_id, "走完要拿到什麼", status, store.now(), store.now()))
        return map_id

    def _insert_ticket(self, ticket_id, ticket_type="grilling", status="open",
                       map_id="MAP-001"):
        with store.tx(self.conn):
            self.conn.execute(
                "INSERT INTO decision_tickets(id, map_id, type, title, question,"
                " status, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?)",
                (ticket_id, map_id, ticket_type, "給人看的標題", "要解決的問題",
                 status, store.now(), store.now()))
        return ticket_id

    def _block(self, ticket_id, blocked_by):
        with store.tx(self.conn):
            self.conn.execute(
                "INSERT INTO ticket_blocks(ticket_id, blocked_by) VALUES (?,?)",
                (ticket_id, blocked_by))

    def _mcp_status(self):
        params = {"_meta": {mcp_server.META_SESSION_KEY: SESSION}}
        payload = self.server.call_tool("fbflow_status", {}, params)
        self.assertTrue(payload.get("ok"), "狀態查詢失敗：%s" % payload)
        return payload["data"]

    def _cli_status(self):
        proc = subprocess.run(
            [sys.executable, CLI, "engine", "status", "--project", self.tmp],
            capture_output=True, text=True, encoding="utf-8", errors="replace")
        self.assertEqual(0, proc.returncode,
                         "CLI 狀態查詢失敗：%s\n%s" % (proc.stdout, proc.stderr))
        return json.loads(proc.stdout)

    # --- §3.4b ---

    def test_mcp_status_has_maps_section(self):
        """MCP 狀態查詢**有 `maps` 段**。"""
        self.assertIn("maps", self._mcp_status())

    def test_mcp_status_maps_section_lists_map_details(self):
        """每張未清空地圖列目的地、狀態、前線票數、迷霧數、已解決票數。"""
        self._insert_ticket("DT-001", "grilling")
        self._insert_ticket("DT-002", "research", status="resolved")
        with store.tx(self.conn):
            self.conn.execute(
                "INSERT INTO fog_items(map_id, description, status, created_at,"
                " updated_at) VALUES ('MAP-001', '看不清楚的地方', 'fog', ?, ?)",
                (store.now(), store.now()))
        maps = self._mcp_status()["maps"]
        self.assertEqual(1, len(maps))
        entry = maps[0]
        self.assertEqual("MAP-001", entry["id"])
        self.assertEqual("走完要拿到什麼", entry["destination"])
        self.assertEqual("walking", entry["status"])
        self.assertEqual(1, entry["frontier_tickets"])
        self.assertEqual(1, entry["fog_items"])
        self.assertEqual(1, entry["resolved_tickets"])

    def test_mcp_status_maps_section_is_empty_when_all_cleared(self):
        """**地圖全清空時這段給空清單，不要省略欄位**。"""
        with store.tx(self.conn):
            self.conn.execute("UPDATE maps SET status = 'cleared'")
        payload = self._mcp_status()
        self.assertIn("maps", payload)
        self.assertEqual([], payload["maps"])

    def test_cli_status_has_maps_section(self):
        """CLI 狀態查詢**也要有 `maps` 段**（人看的入口不能少一段）。"""
        self._insert_ticket("DT-001", "grilling")
        payload = self._cli_status()
        self.assertIn("maps", payload)
        maps = payload["maps"]
        self.assertEqual(1, len(maps))
        self.assertEqual("MAP-001", maps[0]["id"])
        self.assertEqual(1, maps[0]["frontier_tickets"])
        self.assertEqual(0, maps[0]["fog_items"])
        self.assertEqual(0, maps[0]["resolved_tickets"])

    def test_cli_status_maps_section_is_empty_when_all_cleared(self):
        """CLI 也是：全清空 → **空清單**（欄位還在）。"""
        with store.tx(self.conn):
            self.conn.execute("UPDATE maps SET status = 'cleared'")
        payload = self._cli_status()
        self.assertIn("maps", payload)
        self.assertEqual([], payload["maps"])

    def test_maps_section_frontier_count_ignores_blocked_tickets(self):
        """**前線票數**只算**前線上**的票（被擋的不算）。"""
        self._insert_ticket("DT-001", "research")
        self._insert_ticket("DT-002", "grilling")
        self._block("DT-002", "DT-001")
        maps = self._mcp_status()["maps"]
        self.assertEqual(1, maps[0]["frontier_tickets"])


if __name__ == "__main__":
    unittest.main()
