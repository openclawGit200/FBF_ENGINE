"""守門測試：**席位釋放請求**（2026-12-04，DEC-023）。

這個功能解決的是一個很具體的卡死：席位被別的 session 占著時，
`fbflow_register` 只會回 `ROLE-SLOT-TAKEN`，而唯一的出口是
「人剛好在螢幕前、去跑 `fbf.py role release`」。

**不能壞的五件事**：

1. **session 只能敲門，不能自己釋放**——工具本身不動席位。
2. **只有人的回覆才算同意**——agent 自己的回覆不算數。
3. **核准之後席位是請求人的**，而且**不會被自動認領搶回去**。
4. **席位綁在 MCP session id 上時，不得被換綁回終端 handle**
   （那是 2026-12-04 實測踩到的坑：席位被搶走，session 當場失效）。
5. **auto-enroll 不得把「用 session id 認身分」的終端綁進席位**
   （那個席位對它永遠沒用）。

全部用暫存專案，**不碰真的宿主終端**（`scan_sessions`／`rename`／`send`
都換成測試替身）。
"""
from __future__ import annotations

import os
import shutil
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from fbf_engine import engine, mcp_server, platform, receipts, store  # noqa: E402


class SeatReleaseHarness(unittest.TestCase):
    """一個暫存專案 ＋ 假的宿主通道。"""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="fbf-seat-")
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        seed = store.connect(self.tmp)
        store.init_db(seed)
        seed.close()

        self.coordinator = engine.Coordinator(self.tmp)
        self.addCleanup(self.coordinator.close)
        self.conn = self.coordinator.conn
        with store.tx(self.conn):
            store.set_setting(self.conn, "name", "測試專案")
            self.conn.execute(
                "INSERT INTO roles(role, short_name, session_id, agent, status,"
                " project_code, workdir, created_at)"
                " VALUES ('WORKER', 'W1', 'ses_old', 'opencode', 'active', '', '', ?)",
                (store.now(),))

        # **假的宿主通道**：不碰真的終端、真的 OpenCode。
        self.sent = []
        self._real_scan = platform.scan_host_sessions
        self._real_rename = platform.rename_host_session
        self._real_send_hostterm = platform.send_hostterm
        self._real_send_opencode = platform.send_opencode
        self._real_user_messages = platform.hostterm.user_messages
        self._real_session_messages = receipts.session_messages
        platform.scan_host_sessions = lambda cli="", timeout=20: []
        platform.rename_host_session = lambda handle, title, cli="": True
        platform.send_hostterm = lambda *a, **k: (
            self.sent.append(("host_terminal", a[1] if len(a) > 1 else "",
                              a[2] if len(a) > 2 else "")) or
            {"state": "delivered", "channel": "host_terminal"})
        platform.send_opencode = lambda *a, **k: (
            self.sent.append(("opencode_native", a[1] if len(a) > 1 else "",
                              a[2] if len(a) > 2 else "")) or
            {"state": "queued", "channel": "opencode_native"})
        platform.hostterm.user_messages = lambda handle, cwd="": []
        receipts.session_messages = lambda endpoint, session_id, binary="opencode": []
        self.addCleanup(self._restore)

        #: 通道裡「使用者輸入」的訊息（測試自己塞）
        self.user_messages = []
        #: 通道裡 agent 自己的回覆（**不算同意**）
        self.agent_messages = []

        def _user_messages(handle, cwd=""):
            return [{"text": t, "ts": ""} for t in self.user_messages]

        def _session_messages(endpoint, session_id, binary="opencode"):
            return ([{"type": "user", "text": t} for t in self.user_messages] +
                    [{"type": "assistant", "content": [{"type": "text", "text": t}]}
                     for t in self.agent_messages])

        platform.hostterm.user_messages = _user_messages
        receipts.session_messages = _session_messages

    def _restore(self):
        platform.scan_host_sessions = self._real_scan
        platform.rename_host_session = self._real_rename
        platform.send_hostterm = self._real_send_hostterm
        platform.send_opencode = self._real_send_opencode
        platform.hostterm.user_messages = self._real_user_messages
        receipts.session_messages = self._real_session_messages

    def _seat(self):
        row = self.conn.execute(
            "SELECT session_id FROM roles WHERE role = 'WORKER' AND short_name = 'W1'"
        ).fetchone()
        return row["session_id"] if row else None

    def _request(self, request_id="SR-001"):
        row = self.conn.execute(
            "SELECT * FROM seat_release_requests WHERE id = ?", (request_id,)
        ).fetchone()
        return dict(row) if row else None

    def _process(self):
        report = {}
        self.coordinator._process_seat_release_requests(report)
        return report


class TestRequestOnlyRequests(SeatReleaseHarness):
    """**session 只能敲門，不能自己釋放。**"""

    def test_request_does_not_release_the_seat(self):
        result = self.coordinator.request_seat_release(
            "ses_asker", "WORKER", "W1", "我要接手這個席位")
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["request_id"], "SR-001")
        # **席位還在原來的 session 手上**——工具沒有動它。
        self.assertEqual(self._seat(), "ses_old")
        self.assertEqual(self._request()["status"], "pending")

    def test_request_needs_a_reason(self):
        result = self.coordinator.request_seat_release(
            "ses_asker", "WORKER", "W1", "")
        self.assertFalse(result["ok"])
        self.assertEqual(result["code"], "reason.missing")

    def test_free_seat_needs_no_request(self):
        with store.tx(self.conn):
            self.conn.execute(
                "UPDATE roles SET session_id = NULL WHERE short_name = 'W1'")
        result = self.coordinator.request_seat_release(
            "ses_asker", "WORKER", "W1", "我要接手")
        self.assertFalse(result["ok"])
        self.assertEqual(result["code"], "SEAT-FREE")
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) AS n FROM seat_release_requests").fetchone()["n"], 0)

    def test_own_seat_needs_no_request(self):
        result = self.coordinator.request_seat_release(
            "ses_old", "WORKER", "W1", "我要接手")
        self.assertFalse(result["ok"])
        self.assertEqual(result["code"], "SEAT-OWNED")

    def test_second_request_reuses_the_pending_one(self):
        first = self.coordinator.request_seat_release(
            "ses_asker", "WORKER", "W1", "我要接手")
        second = self.coordinator.request_seat_release(
            "ses_asker2", "WORKER", "W1", "我也要接手")
        self.assertEqual(second["request_id"], first["request_id"])
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) AS n FROM seat_release_requests").fetchone()["n"], 1)


class TestApproval(SeatReleaseHarness):
    """**問人 → 讀回覆 → 執行。**"""

    def test_the_question_is_asked_in_the_requesters_channel(self):
        self.coordinator.request_seat_release(
            "ses_asker", "WORKER", "W1", "我要接手這個席位")
        self._process()
        self.assertEqual(len(self.sent), 1)
        channel, target, text = self.sent[0]
        self.assertEqual(channel, "opencode_native")
        self.assertEqual(target, "ses_asker")
        self.assertIn("同意 SR-001", text)
        self.assertTrue(self._request()["asked_at"])
        # **問了不等於釋放**——還沒有人回覆。
        self.assertEqual(self._seat(), "ses_old")

    def test_user_approval_releases_and_reserves_the_seat(self):
        self.coordinator.request_seat_release(
            "ses_asker", "WORKER", "W1", "我要接手這個席位")
        self._process()                                   # 問
        self.user_messages = ["同意 SR-001"]
        self._process()                                   # 讀回覆 → 執行
        request = self._request()
        self.assertEqual(request["status"], "approved")
        self.assertEqual(request["reply_text"], "同意 SR-001")
        # **席位直接綁給請求人**（不留空位：空位下一拍就被自動認領搶走）。
        self.assertEqual(self._seat(), "ses_asker")

    def test_agent_reply_is_not_an_approval(self):
        self.coordinator.request_seat_release(
            "ses_asker", "WORKER", "W1", "我要接手這個席位")
        self._process()
        # **agent 自己的回覆**：它在 agent 訊息裡說「同意」→ 不算。
        self.agent_messages = ["同意 SR-001"]
        self._process()
        self.assertEqual(self._request()["status"], "pending")
        self.assertEqual(self._seat(), "ses_old")

    def test_a_message_that_only_mentions_the_id_is_not_an_approval(self):
        self.coordinator.request_seat_release(
            "ses_asker", "WORKER", "W1", "我要接手這個席位")
        self._process()
        # 不是開頭 → 不算（「同意 SR-001」必須是訊息的開頭）。
        self.user_messages = ["我看了一下，同意 SR-001 好像可以"]
        self._process()
        self.assertEqual(self._request()["status"], "pending")
        self.assertEqual(self._seat(), "ses_old")

    def test_denial_marks_the_request_denied_and_keeps_the_seat(self):
        self.coordinator.request_seat_release(
            "ses_asker", "WORKER", "W1", "我要接手這個席位")
        self._process()
        self.user_messages = ["拒絕 SR-001"]
        self._process()
        self.assertEqual(self._request()["status"], "denied")
        self.assertEqual(self._seat(), "ses_old")

    def test_the_approval_is_journalled(self):
        self.coordinator.request_seat_release(
            "ses_asker", "WORKER", "W1", "我要接手這個席位")
        self._process()
        self.user_messages = ["同意 SR-001"]
        self._process()
        ops = [r["op"] for r in self.conn.execute(
            "SELECT op FROM journal WHERE target_id LIKE 'SR-%' ORDER BY seq")]
        self.assertIn("seat.release.request", ops)
        self.assertIn("seat.release.ask", ops)
        self.assertIn("seat.release.approved", ops)


class TestSeatIsNotStolen(SeatReleaseHarness):
    """**席位綁在 MCP session id 上時，不准被搶回去。**"""

    def test_rebind_by_title_leaves_mcp_session_seats_alone(self):
        with store.tx(self.conn):
            self.conn.execute(
                "UPDATE roles SET session_id = 'ses_holder' WHERE short_name = 'W1'")
        sessions = [{"handle": "term_a", "pane_title": "測試專案/WORKER/W1",
                     "worktree_path": self.tmp, "agent_identity": "claude"}]
        self.coordinator._rebind_by_title(sessions, {"term_a"})
        # **席位還是那個 session 的**——沒被換綁回終端 handle。
        self.assertEqual(self._seat(), "ses_holder")

    def test_rebind_by_title_still_repairs_dead_handles(self):
        with store.tx(self.conn):
            self.conn.execute(
                "UPDATE roles SET session_id = 'term_dead' WHERE short_name = 'W1'")
        sessions = [{"handle": "term_a", "pane_title": "測試專案/WORKER/W1",
                     "worktree_path": self.tmp, "agent_identity": "claude"}]
        self.coordinator._rebind_by_title(sessions, {"term_a"})
        # 死掉的 handle → 換綁到活著的終端（這是這段程式碼原本的用途）。
        self.assertEqual(self._seat(), "term_a")

    def test_auto_enroll_skips_terminals_that_identify_by_session_id(self):
        platform.scan_host_sessions = lambda cli="", timeout=20: [
            {"handle": "term_oc", "pane_title": "OC | 某個 session",
             "worktree_path": self.tmp, "agent_identity": "opencode"},
        ]
        with store.tx(self.conn):
            self.conn.execute(
                "UPDATE roles SET session_id = NULL WHERE short_name = 'W1'")
        self.coordinator._enroll_host_sessions()
        # **OpenCode 終端不參與自動認領**——席位留給它自己呼叫 fbflow_register。
        self.assertEqual(self._seat(), None)

    def test_auto_enroll_still_binds_claude_terminals(self):
        platform.scan_host_sessions = lambda cli="", timeout=20: [
            {"handle": "term_cc", "pane_title": "測試專案/WORKER/W1",
             "worktree_path": self.tmp, "agent_identity": "claude"},
        ]
        with store.tx(self.conn):
            self.conn.execute(
                "UPDATE roles SET session_id = NULL WHERE short_name = 'W1'")
        self.coordinator._enroll_host_sessions()
        self.assertEqual(self._seat(), "term_cc")


class TestToolSurface(SeatReleaseHarness):
    """**MCP 工具只提請求。**"""

    def setUp(self):
        super().setUp()
        self._old_root = os.environ.get(mcp_server.ENV_PROJECT_ROOT)
        os.environ[mcp_server.ENV_PROJECT_ROOT] = self.tmp
        self.addCleanup(self._restore_env)
        self.server = mcp_server.MCPServer(resident=False)
        self.addCleanup(self.server.close)

    def _restore_env(self):
        if self._old_root is None:
            os.environ.pop(mcp_server.ENV_PROJECT_ROOT, None)
        else:
            os.environ[mcp_server.ENV_PROJECT_ROOT] = self._old_root

    def test_tool_creates_a_request_and_leaves_the_seat_alone(self):
        params = {"_meta": {mcp_server.META_SESSION_KEY: "ses_asker"}}
        result = self.server.call_tool(
            "fbflow_request_seat_release",
            {"role": "WORKER", "short_name": "W1", "reason": "我要接手這個席位"},
            params)
        self.assertTrue(result.get("ok"), result)
        self.assertEqual(result["data"]["request_id"], "SR-001")
        # **席位沒被動**。
        self.assertEqual(self._seat(), "ses_old")

    def test_tool_is_not_a_human_command(self):
        """這個工具**不是**把 `role release` 搬到 MCP 面上——它只建立請求。"""
        names = {t["name"] for t in mcp_server.TOOLS}
        self.assertIn("fbflow_request_seat_release", names)
        for forbidden in ("fbflow_role_release", "fbflow_session_revoke",
                          "fbflow_role_add", "fbflow_engine_tick"):
            self.assertNotIn(forbidden, names)


if __name__ == "__main__":
    unittest.main()
