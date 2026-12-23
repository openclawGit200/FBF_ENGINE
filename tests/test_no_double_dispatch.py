"""**同一張單不能同時有兩個 WORKER 在做**（2026-12-16 DEC-050）。

live 實測：W-039 的 `build` 棒在 W1 手上（交件了，但**向量建置還在背景跑**），
`rework_build` 棒因為「沒有同棒前例」→ 沒有主人 → 被派給 W2
→ **同一張單同時兩個 WORKER 在做**，而且 W2 沒有 build 的任何前因後果。

這個檔守兩件事：

1. **規則**：同一張單的**同一個角色**的下一棒 → 回到上一棒做的那個席位；
   它還在且忙 → **這張單等它**，不派給別人（DEC-032 從「同棒」擴到「同角色跨棒」）。
2. **判準**：宿主 `agent list` 的 `state` 只看**回合**；
   `terminal wait --for tui-idle` 才看得到**背景工作／子代理**
   → 引擎派工前要用它判「這個席位真的閒著嗎」。

測試不碰真的宿主：presence 與 tui-idle 都用替身。
"""
from __future__ import annotations

import os
import shutil
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from fbf_engine import engine, hostterm, platform, store, workflow  # noqa: E402
from tests.test_fbf_engine import Harness  # noqa: E402


class TestOwnerIsRoleScoped(Harness):
    """**歸屬鎖跨棒但不跨角色。**"""

    def _build_棒_on(self, session_id, role="WORKER"):
        """塞一棒已經交完的 build（人還在跑這張單的活）。"""
        with store.tx(self.conn):
            self.conn.execute(
                "INSERT INTO tasks(id, work_id, issue_id, stage, assigned_session,"
                " assigned_role, status, created_at, updated_at)"
                " VALUES ('T-900001', 'W-001', NULL, 'build', ?, ?, 'done', ?, ?)",
                (session_id, role, store.now(), store.now()))

    def test_下一棒回到同一個角色的原席位(self):
        """`rework_build`（WORKER）→ 回到做過 `build`（WORKER）的那個席位。"""
        self.make_work()
        self._build_棒_on("ses_worker")
        owner = self.coordinator._owner_session("work", "W-001", "rework_build")
        self.assertEqual(owner, "ses_worker",
                         "rework_build 沒認出做過 build 的那個席位")

    def test_不同角色各有各的主人(self):
        """驗收棒（THINKER）不該被 WORKER 的主人攔住。"""
        self.make_work()
        self._build_棒_on("ses_worker")
        owner = self.coordinator._owner_session("work", "W-001", "verify")
        self.assertNotEqual(owner, "ses_worker",
                            "驗收棒被施工席位的歸屬鎖住了")

    def test_沒有同角色前棒時退回同棒規則(self):
        """第一次由某個角色做 → 沒有主人 → 照一般規則挑人。"""
        self.make_work()
        self.coordinator.tick()
        owner = self.coordinator._owner_session("work", "W-001", "rework_build")
        self.assertEqual(owner, "", "沒有前棒卻認出了主人")


class TestTuiIdleGate(Harness):
    """**真的閒著嗎** —— 回合結束不等於閒著。"""

    def setUp(self):
        super().setUp()
        # 這一批測試用宿主 handle（term_…）當席位，才會走到 tui-idle 探針
        with store.tx(self.conn):
            self.conn.execute(
                "UPDATE roles SET session_id = 'term_test_worker' WHERE role = 'WORKER'")
        self._tui = {"value": hostterm.IDLE}
        self._patch = mock.patch.object(
            hostterm, "tui_idle",
            side_effect=lambda handle, **k: self._tui["value"])
        self._patch.start()
        self.addCleanup(self._patch.stop)
        self._real_scan = platform.hostterm.scan_sessions
        platform.hostterm.scan_sessions = lambda cli="", timeout=20: [
            {"handle": "term_test_worker", "agent_identity": "claude",
             "state": "done", "pane_title": "測試專案/WORKER/W1"}]
        self.addCleanup(self._restore_scan)

    def _restore_scan(self):
        platform.hostterm.scan_sessions = self._real_scan

    def test_回合結束但tui不閒時_不算空閒(self):
        """**這就是今天的坑**：回合結束（done）但背景工作還在跑。"""
        self.assertTrue(self.coordinator._seat_is_free("WORKER", "term_test_worker"))
        self._tui["value"] = hostterm.BUSY
        self.assertFalse(self.coordinator._seat_is_free("WORKER", "term_test_worker"),
                         "TUI 不閒卻被當成空閒")

    def test_非宿主session不問tui(self):
        """OpenCode 的 session 沒有 terminal handle → 不該去問。"""
        with mock.patch.object(hostterm, "tui_idle",
                               side_effect=AssertionError("不該問非宿主 session")):
            self.assertTrue(self.coordinator._seat_is_free("WORKER", "ses_worker"))


class TestNoDoubleDispatch(Harness):
    """**原席位還在跑這張單的活時，不派給別人。**"""

    def setUp(self):
        super().setUp()
        with store.tx(self.conn):
            self.conn.execute(
                "UPDATE roles SET session_id = 'term_w1' WHERE role = 'WORKER' AND short_name = 'W1'")
            # **第二個 WORKER 席位**（Harness 只有 W1）→ 主人不在時才有別人可以接
            self.conn.execute(
                "INSERT INTO roles(role, short_name, session_id, agent, status,"
                " project_code, workdir, created_at)"
                " VALUES ('WORKER', 'W2', 'term_w2', 'claude', 'active', '', '', ?)",
                (store.now(),))
        self._busy = {"w1": True}
        self._patch = mock.patch.object(
            self.coordinator, "_seat_is_free",
            side_effect=lambda role, session_id: not (
                session_id == "term_w1" and self._busy["w1"]))
        self._patch.start()
        self.addCleanup(self._patch.stop)

    def _build_task_on_w1(self):
        """W-001 已經有一個 build 棒在 W1 手上（交了，但人還在跑）。"""
        self.make_work()
        with store.tx(self.conn):
            self.conn.execute(
                "INSERT INTO tasks(id, work_id, issue_id, stage, assigned_session,"
                " assigned_role, status, created_at, updated_at)"
                " VALUES ('T-900001', 'W-001', NULL, 'build', 'term_w1', 'WORKER',"
                " 'done', ?, ?)", (store.now(), store.now()))
            self.conn.execute(
                "UPDATE works SET state = 'rework_build' WHERE id = 'W-001'")

    def test_主人還忙時不派給另一個worker(self):
        """**今天這件事的正解**：主人還在跑 → 這張單等它，不是派給 W2。"""
        self._build_task_on_w1()
        report = {"dispatched": [], "errors": [], "deferred": []}
        self.coordinator._dispatch_pending(report)
        tasks = self.conn.execute(
            "SELECT assigned_session FROM tasks WHERE work_id = 'W-001'"
            " AND status = 'open'").fetchall()
        self.assertEqual(len(tasks), 0, "還是派出去給別的席位了")
        self.assertTrue(any(item.get("owner_locked")
                            for item in report.get("deferred_dispatch", [])),
                        "沒有留下「等原席位」的紀錄")

    def test_主人閒著時就派回給它(self):
        """主人空閒 → 回到它（保住前因後果），不給別人。"""
        self._build_task_on_w1()
        self._busy["w1"] = False
        report = {"dispatched": [], "errors": [], "deferred": []}
        self.coordinator._dispatch_pending(report)
        row = self.conn.execute(
            "SELECT assigned_session FROM tasks WHERE work_id = 'W-001'"
            " AND status = 'open' AND stage = 'rework_build'").fetchone()
        self.assertIsNotNone(row, "沒有派工")
        self.assertEqual(row["assigned_session"], "term_w1",
                         "rework_build 沒有回到原席位")

    def test_主人不在了就改派別人(self):
        """主人被釋放（人關掉了終端）→ 鎖失效 → 改派別人，不能卡死。"""
        self._build_task_on_w1()
        with store.tx(self.conn):
            self.conn.execute(
                "UPDATE roles SET session_id = NULL WHERE session_id = 'term_w1'")
        report = {"dispatched": [], "errors": [], "deferred": []}
        self.coordinator._dispatch_pending(report)
        row = self.conn.execute(
            "SELECT assigned_session FROM tasks WHERE work_id = 'W-001'"
            " AND status = 'open' AND stage = 'rework_build'").fetchone()
        self.assertIsNotNone(row, "主人不在就沒有派工 → 整張單卡住")
        self.assertNotEqual(row["assigned_session"], "term_w1")


if __name__ == "__main__":
    unittest.main()
