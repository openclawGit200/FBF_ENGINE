"""**派工閘門：一張一張派，要接單的 session 閒置了才能派。**

**使用者裁決（2026-11-27）**：
「修改原來 MCP 派工的機制，一張一張派，要接單的 SESSION 狀態閒置了才能派。」
理由：「要不然一張三個小時的工單拆成六張，你一次派下去，SESSION 也是一次做完，
**拆單變成沒有意義**。」

**這份檔守三件事**：
- 同一個 session 手上**只有一張單**（不會一次被塞六張）。
- **閒置了才派**：席位上有開著的單、或宿主說它正在跑回合 → 不派。
- **延後不等於丟掉**：沒派出去的那張單還在 backlog，下一趟 tick 會派；
  而且 journal 留得下「為什麼沒派」（席位忙 ≠ 沒人接手）。

**閒置怎麼判**（`_seat_is_free`）：
1. **正本**：席位上沒有開著的 task。
2. **宿主**：宿主說這個 agent 正在跑（`working`）→ 忙；
   說它收工了（`done`）→ 閒置。
3. **查不到** → 不擋（沒有證據說它忙；擋了會卡死）。
"""
from __future__ import annotations

import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from fbf_engine import engine, platform, store, workflow  # noqa: E402
from tests.test_fbf_engine import HANDOFF, Harness  # noqa: E402


def host_session(handle, state):
    """假造的宿主終端狀態（`hostterm.scan_sessions` 回的那種欄位）。"""
    return {"handle": handle, "agent_identity": "claude", "state": state,
            "agent_session_id": "", "pane_title": "", "title": "",
            "worktree_path": "", "connected": True, "writable": True}


class DispatchIdleHarness(Harness):
    """可以控制「宿主說這個 session 忙不忙」的測試底座。"""

    def setUp(self):
        super().setUp()
        self._host_states = {}
        self._real_scan = platform.hostterm.scan_sessions
        platform.hostterm.scan_sessions = lambda cli="", timeout=20: [
            host_session(handle, state)
            for handle, state in self._host_states.items()]
        self.addCleanup(self._restore_scan)

    def _restore_scan(self):
        platform.hostterm.scan_sessions = self._real_scan

    def set_host_state(self, handle, state):
        self._host_states[handle] = state

    def open_tasks_of(self, session_id):
        rows = self.conn.execute(
            "SELECT * FROM tasks WHERE assigned_session = ? AND status = 'open'"
            " ORDER BY id", (session_id,)).fetchall()
        return rows


class TestOneTicketPerSession(DispatchIdleHarness):
    """**同一個 session 手上只有一張單。**"""

    def test_two_backlog_works_leave_only_one_open_task(self):
        """兩張單等同一個 session → 只有一張變成開著的 task。"""
        self.make_work()
        self.coordinator.create_work("第二張", "R-001", "內容", [])
        self.coordinator.tick()
        open_thinker = self.open_tasks_of("ses_thinker")
        self.assertEqual(len(open_thinker), 1,
                         "同一個 session 手上同時有 %d 張單" % len(open_thinker))

    def test_the_second_work_is_kept_not_dropped(self):
        """延後的那一張**不能丟**——它還在 backlog，下一趟 tick 會派。"""
        self.make_work()
        self.coordinator.create_work("第二張", "R-001", "內容", [])
        self.coordinator.tick()
        backlog = self.conn.execute(
            "SELECT COUNT(*) AS n FROM works WHERE state = ?",
            (workflow.BACKLOG,)).fetchone()["n"]
        self.assertEqual(backlog, 1, "延後的那一張不該被丟掉")

    def test_it_gets_dispatched_once_the_session_is_free(self):
        """**做完手上那張 → 下一張才派**（這就是「一張一張派」）。"""
        self.make_work()
        self.coordinator.create_work("第二張", "R-001", "內容", [])
        self.coordinator.tick()
        self.assertEqual(len(self.open_tasks_of("ses_thinker")), 1)
        # 手上那張做完 → 席位空出來
        self.submit(workflow.DESIGN, self.design_payload(), "ses_thinker")
        # 第二張這時才有 task（它要的是同一個角色 THINKER）
        second = self.conn.execute(
            "SELECT COUNT(*) AS n FROM tasks t JOIN works w ON w.id = t.work_id"
            " WHERE w.title = '第二張' AND t.status = 'open'").fetchone()["n"]
        self.assertEqual(second, 1, "席位空出來了卻沒有派下一張")


class TestBusySessionIsNotDispatchedTo(DispatchIdleHarness):
    """**閒置了才能派**——正在忙的 session 不接新單。"""

    def test_a_working_session_is_not_given_a_second_ticket(self):
        """宿主說它正在跑回合 → **一張都不派**（連第一張也不塞進它正在跑的那一回合）。"""
        self.set_host_state("ses_thinker", "working")
        self.make_work()
        self.coordinator.create_work("第二張", "R-001", "內容", [])
        self.coordinator.tick()
        self.assertEqual(len(self.open_tasks_of("ses_thinker")), 0,
                         "正在跑的 session 被塞了單 → 提示詞會插進它正在跑的那一回合")
        # 單沒有被丟掉：還在 backlog，等它閒置下來再派。
        backlog = self.conn.execute(
            "SELECT COUNT(*) AS n FROM works WHERE state = ?",
            (workflow.BACKLOG,)).fetchone()["n"]
        self.assertEqual(backlog, 2, "沒派的單不該被丟掉")

    def test_it_gets_dispatched_after_the_session_finishes(self):
        """它收工之後 → 馬上就派（不必等下一輪里程碑）。"""
        self.set_host_state("ses_thinker", "working")
        self.make_work()
        self.coordinator.tick()
        self.assertEqual(len(self.open_tasks_of("ses_thinker")), 0)
        self.set_host_state("ses_thinker", "done")
        self.coordinator.tick()
        self.assertEqual(len(self.open_tasks_of("ses_thinker")), 1,
                         "收工了卻沒有派工")

    def test_an_idle_session_does_get_the_next_ticket(self):
        """宿主說它收工了 → 照派。"""
        self.set_host_state("ses_thinker", "done")
        self.make_work()
        self.coordinator.create_work("第二張", "R-001", "內容", [])
        self.coordinator.tick()
        # 手上那張做完 → 收工 → 下一張才派
        self.submit(workflow.DESIGN, self.design_payload(), "ses_thinker")
        second = self.conn.execute(
            "SELECT COUNT(*) AS n FROM tasks t JOIN works w ON w.id = t.work_id"
            " WHERE w.title = '第二張' AND t.status = 'open'").fetchone()["n"]
        self.assertEqual(second, 1, "收工了卻沒有派下一張")

    def test_unknown_host_state_does_not_block(self):
        """**查不到就別擋**——擋了會卡死，而且沒有證據說它忙。"""
        self.set_host_state("ses_thinker", "")     # 宿主認不出來 → unknown
        self.make_work()
        self.coordinator.create_work("第二張", "R-001", "內容", [])
        self.coordinator.tick()
        # 至少第一張有派出去（席位不因為查不到就被判定為不能接單）
        self.assertTrue(self.open_tasks_of("ses_thinker"))


class TestDeferralIsVisible(DispatchIdleHarness):
    """**延後要看得見**，而且要跟「沒人接手」分開。"""

    def test_a_busy_seat_is_journalled_as_deferred_not_unassigned(self):
        """席位忙 → journal 記「延後」，**不是**「沒人接手」。"""
        self.make_work()
        self.coordinator.create_work("第二張", "R-001", "內容", [])
        report = self.coordinator.tick()
        deferred = report.get("deferred_dispatch") or []
        self.assertTrue(deferred, "延後了卻沒留下紀錄")
        rows = self.conn.execute(
            "SELECT * FROM journal WHERE op = 'dispatch.deferred'").fetchall()
        self.assertTrue(rows, "journal 沒有 dispatch.deferred")
        # **不能**誤報成「沒人接手」——那會叫不該叫的人去開 session。
        no_seat = self.conn.execute(
            "SELECT COUNT(*) AS n FROM journal WHERE op = 'dispatch.no_seat'").fetchone()["n"]
        self.assertEqual(no_seat, 0, "席位只是忙，卻被說成沒人接手")

    def test_deferral_does_not_raise_an_error(self):
        """席位忙**不是錯誤**——引擎只是晚一點派。"""
        self.make_work()
        self.coordinator.create_work("第二張", "R-001", "內容", [])
        report = self.coordinator.tick()
        self.assertNotIn("沒有可用席位", " ".join(report.get("errors") or []))


class TestStaleReviewDoesNotBlockTheLane(DispatchIdleHarness):
    """**過期的結案審單不能佔死席位**（否則後面的棒永遠派不出去）。"""

    def test_a_new_work_cancels_the_open_project_review_task(self):
        """專案結案審派出去之後又開了新工單 → 那張審單的前提就不成立 → 收掉。"""
        self.make_work()
        self.coordinator.tick()
        # 走到結案 → 引擎派「專案結案檢視」給 PLANNER
        self.submit(workflow.DESIGN, self.design_payload(), "ses_thinker")
        self.submit(workflow.ACCEPTANCE_DESIGN, self.acceptance_payload(),
                    "ses_planner")
        self.submit(workflow.BUILD, self.build_payload(), "ses_worker")
        self.submit(workflow.VERIFY, self.verify_payload(), "ses_thinker")
        self.submit(workflow.ADJUDICATE, {
            "action": "close", "close_reason": "做完了",
            "rework_reason": "", "rework_type": "", "diagnosis": "", "remedy": "",
            "handoff": HANDOFF}, "ses_planner")
        review = self.conn.execute(
            "SELECT COUNT(*) AS n FROM tasks WHERE stage = ? AND status = 'open'",
            (workflow.STAGE_PROJECT_REVIEW,)).fetchone()["n"]
        self.assertEqual(review, 1, "應該已經派了專案結案檢視")

        # 又開了新工單 → 那張審單收掉，席位空出來
        self.coordinator.create_work("新工作", "R-001", "內容", [])
        left = self.conn.execute(
            "SELECT COUNT(*) AS n FROM tasks WHERE stage = ? AND status = 'open'",
            (workflow.STAGE_PROJECT_REVIEW,)).fetchone()["n"]
        self.assertEqual(left, 0,
                         "過期的結案審單還開著 → 它會佔住 PLANNER 的席位")

    def test_the_planner_lane_is_free_again(self):
        """收掉之後 → PLANNER 可以接下一張該它做的單。"""
        self.make_work()
        self.coordinator.tick()
        self.submit(workflow.DESIGN, self.design_payload(), "ses_thinker")
        self.submit(workflow.ACCEPTANCE_DESIGN, self.acceptance_payload(),
                    "ses_planner")
        self.submit(workflow.BUILD, self.build_payload(), "ses_worker")
        self.submit(workflow.VERIFY, self.verify_payload(), "ses_thinker")
        self.submit(workflow.ADJUDICATE, {
            "action": "close", "close_reason": "做完了",
            "rework_reason": "", "rework_type": "", "diagnosis": "", "remedy": "",
            "handoff": HANDOFF}, "ses_planner")
        self.coordinator.create_work("新工作", "R-001", "內容", [])
        self.coordinator.tick()
        # 新工作要 THINKER 做設計 → 席位空著才派得出去
        tasks = self.conn.execute(
            "SELECT COUNT(*) AS n FROM tasks t JOIN works w ON w.id = t.work_id"
            " WHERE w.title = '新工作' AND t.status = 'open'").fetchone()["n"]
        self.assertEqual(tasks, 1, "新工作沒有派出去（席位被過期的審單佔住？）")


class TestDeferredNoteSurvives(Harness):
    """**延後派工時，附帶的說明不能跟著消失。**"""

    def test_the_stored_note_is_carried_by_the_next_dispatch(self):
        """逾時重派被延後 → 補派那一棒要帶著「為什麼重派」的說明。"""
        self.make_work()
        self.coordinator.tick()
        self.coordinator._stash_pending_note("work", "W-001", "【逾時】這一棒沒交件")
        # 收掉手上的單 → 下一趟 tick 會重新派這一張
        with store.tx(self.conn):
            self.conn.execute(
                "UPDATE tasks SET status = 'cancelled', updated_at = ?"
                " WHERE work_id = 'W-001' AND status = 'open'", (store.now(),))
        self.coordinator.tick()
        row = self.conn.execute(
            "SELECT payload FROM outbox WHERE kind = 'dispatch' ORDER BY id DESC LIMIT 1"
        ).fetchone()
        self.assertIsNotNone(row, "沒有重新派工")
        self.assertIn("【逾時】", row["payload"],
                      "延後派工的說明沒有帶到補派的那一棒")

    def test_the_note_is_cleared_after_it_is_sent(self):
        """帶出去之後要清掉——否則下一棒會重複帶。"""
        self.make_work()
        self.coordinator.tick()
        self.coordinator._stash_pending_note("work", "W-001", "【逾時】這一棒沒交件")
        with store.tx(self.conn):
            self.conn.execute(
                "UPDATE tasks SET status = 'cancelled', updated_at = ?"
                " WHERE work_id = 'W-001' AND status = 'open'", (store.now(),))
        self.coordinator.tick()
        left = self.coordinator._peek_pending_note(self.conn, "work", "W-001")
        self.assertEqual(left, "", "說明送出去了卻還留在正本裡")


class TestSeatAgentComesFromTheHost(DispatchIdleHarness):
    """**席位是宿主終端 → agent 由宿主說了算**（2026-11-27）。

    實測：宿主終端裡的 Claude Code **自報成 `opencode`** →
    引擎拿錯的通道去查它的對話紀錄 → 收合紀錄讀不到 →
    每次都以為「沒收過」→ 每 30 分鐘重複問一次。
    """

    def _release(self, role):
        """把席位放出來（空席位才能被認領）。"""
        with store.tx(self.conn):
            self.conn.execute(
                "UPDATE roles SET session_id = NULL WHERE role = ?", (role,))

    def test_the_host_overrides_what_the_session_claims(self):
        self._release("THINKER")
        self.set_host_state("term_thinker", "done")
        result = self.coordinator.bind_role("THINKER", "T1", "term_thinker",
                                            agent="opencode")
        self.assertTrue(result["ok"], result)
        row = self.conn.execute(
            "SELECT agent FROM roles WHERE role = 'THINKER'").fetchone()
        self.assertEqual(row["agent"], "claude",
                         "宿主說是 claude → 席位就該記 claude")

    def test_a_non_host_session_keeps_its_own_agent(self):
        """不是宿主終端 → 沒有旁證 → 照 session 自報的。"""
        self._release("WORKER")
        result = self.coordinator.bind_role("WORKER", "W1", "ses_opencode",
                                            agent="opencode")
        self.assertTrue(result["ok"], result)
        row = self.conn.execute(
            "SELECT agent FROM roles WHERE role = 'WORKER'").fetchone()
        self.assertEqual(row["agent"], "opencode")

    def test_the_journal_says_where_the_agent_came_from(self):
        self._release("THINKER")
        self.set_host_state("term_thinker", "done")
        self.coordinator.bind_role("THINKER", "T1", "term_thinker",
                                   agent="opencode")
        row = self.conn.execute(
            "SELECT detail FROM journal WHERE op = 'role.bind' ORDER BY seq DESC"
            " LIMIT 1").fetchone()
        self.assertIn("host", row["detail"])


class TestPresenceHelper(Harness):

    def test_it_maps_the_host_state_to_busy_or_idle(self):
        from fbf_engine import hostterm
        self.assertEqual(
            hostterm.presence_of_handle([host_session("h1", "working")], "h1"),
            hostterm.BUSY)
        self.assertEqual(
            hostterm.presence_of_handle([host_session("h1", "done")], "h1"),
            hostterm.IDLE)
        self.assertEqual(
            hostterm.presence_of_handle([host_session("h1", "")], "h1"),
            hostterm.UNKNOWN)
        self.assertEqual(hostterm.presence_of_handle([], "h1"), hostterm.UNKNOWN)


if __name__ == "__main__":
    unittest.main()
