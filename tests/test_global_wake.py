"""**全域喚醒**（`/FBF_ENGINE_MCP`）的守門測試。

使用者要求（2026-12-15）：**所有 session 都沒在動、而且單子還沒結案** →
送出 `/FBF_ENGINE_MCP` 給所有 session，讓它們自己回來執行。

這個檔案守六件事：

1. **條件對**：未結案＋沒有開著的棒＋所有席位都閒置 → 才送。
2. **不打擾做事的人**：有人 busy／在等模型／剛有動作 → 不送。
3. **不洗版**：短時間內不重複送；總輪數用完就停（並留下 journal）。
4. **送出去的內容就是指令本身**（不能多一行說明 → 會變成普通文字）。
5. **宿主不認得這個指令就不送**（那是噪音，不是喚醒）。
6. **投遞走逐字輸入、不做回執核對**（斜線指令沒有回執 → 查不到就重送＝洗版）。

測試不碰真的宿主：用替身取代 presence 與活動判型。
"""
from __future__ import annotations

import os
import shutil
import sys
import tempfile
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from fbf_engine import (claude_command, engine, platform, store,  # noqa: E402
                        workflow)

SEATS = (("PLANNER", "P1", "ses_planner"),
         ("THINKER", "T1", "ses_thinker"),
         ("WORKER", "W1", "ses_worker"))


class GlobalWakeHarness(unittest.TestCase):

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="fbf-globalwake-")
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        seed = store.connect(self.tmp)
        store.init_db(seed)
        with store.tx(seed):
            for role, short, sid in SEATS:
                seed.execute(
                    "INSERT INTO roles(role, short_name, session_id, agent, status,"
                    " project_code, workdir, created_at)"
                    " VALUES (?,?,?,?, 'active', '', '', ?)",
                    (role, short, sid, "claude", store.now()))
            seed.execute(
                "INSERT INTO requirements(id, text, success_criterion, confirmed_at,"
                " created_at) VALUES ('R-001','做東西','做出來',?,?)",
                (store.now(), store.now()))
        seed.close()

        self.coordinator = engine.Coordinator(self.tmp)
        self.addCleanup(self.coordinator.close)
        self.conn = self.coordinator.conn

        # 宿主掃描：測試裡不要真的去敲宿主 CLI
        self._real_scan = platform.hostterm.scan_sessions
        platform.hostterm.scan_sessions = lambda cli="", timeout=20: []
        self.addCleanup(self._restore_scan)

        # 活動判型：預設「閒置」
        self.state = {"value": "idle"}
        self._patch = mock.patch.object(
            self.coordinator, "_host_activity",
            side_effect=lambda sid: {"state": self.state["value"], "at": None})
        self._patch.start()
        self.addCleanup(self._patch.stop)

        # 指令檔存在（否則引擎不會送）
        self._cmd = mock.patch.object(claude_command, "command_exists",
                                      return_value=True)
        self._cmd.start()
        self.addCleanup(self._cmd.stop)

    def _restore_scan(self):
        platform.hostterm.scan_sessions = self._real_scan

    # ------------------------------------------------------------ 工具

    def wake(self):
        report = {"dispatched": [], "errors": [], "deferred": []}
        self.coordinator._global_wake_all_sessions(report)
        return report

    def rows(self):
        return self.conn.execute(
            "SELECT * FROM outbox WHERE kind = 'global_wake' ORDER BY id").fetchall()

    def make_work(self, state=workflow.BACKLOG):
        work_id = self.coordinator.create_work("一張單", "R-001", "內容", [])
        if state != workflow.BACKLOG:
            with store.tx(self.conn):
                self.conn.execute("UPDATE works SET state = ? WHERE id = ?",
                                  (state, work_id))
        return work_id

    def touch(self, session_id, minutes_ago):
        """這個 session 的最後活動是多久以前（寫 journal）。"""
        when = store.now(time.time() - minutes_ago * 60)
        with store.tx(self.conn):
            self.conn.execute(
                "INSERT INTO journal(ts, op, actor, session_id, target_id, detail)"
                " VALUES (?,?,?,?,?,?)",
                (when, "test.touch", "human", session_id, "", "{}"))

    def quiet_all(self, minutes_ago=30):
        for _role, _short, sid in SEATS:
            self.touch(sid, minutes_ago)


class TestGlobalWakeTrigger(GlobalWakeHarness):

    def test_sends_to_every_seat_when_all_quiet(self):
        self.make_work()
        self.quiet_all()
        report = self.wake()
        self.assertEqual(report["global_wake"]["state"], "sent")
        rows = self.rows()
        self.assertEqual(len(rows), len(SEATS))
        self.assertEqual([r["recipient_session"] for r in rows],
                         [s[2] for s in SEATS])
        # **payload 就是指令本身**（多一行說明 → 變成普通文字）
        for row in rows:
            self.assertEqual(row["payload"], "/FBF_ENGINE_MCP")
            self.assertTrue(row["task_id"].startswith("GW"))

    def test_no_wake_when_everything_closed(self):
        self.make_work(state="closed")
        self.quiet_all()
        report = self.wake()
        self.assertEqual(self.rows(), [])
        self.assertNotEqual(report.get("global_wake", {}).get("state"), "sent")

    def test_no_wake_when_a_task_is_open(self):
        """有棒開著 → 單棒喚醒機制負責 → 不插嘴。"""
        self.make_work()
        self.quiet_all()
        work_id = self.conn.execute(
            "SELECT id FROM works ORDER BY id LIMIT 1").fetchone()["id"]
        with store.tx(self.conn):
            self.conn.execute(
                "INSERT INTO tasks(id, work_id, stage, status, assigned_role,"
                " assigned_session, created_at, updated_at)"
                " VALUES ('T-001',?, 'plan', 'open', 'PLANNER', 'ses_planner',?,?)",
                (work_id, store.now(), store.now()))
        report = self.wake()
        self.assertEqual(self.rows(), [])
        self.assertNotEqual(report.get("global_wake", {}).get("state"), "sent")

    def test_no_wake_when_one_seat_is_alive(self):
        self.make_work()
        self.quiet_all()
        self.state["value"] = "waiting_model"
        report = self.wake()
        self.assertEqual(self.rows(), [])
        self.assertNotEqual(report.get("global_wake", {}).get("state"), "sent")

    def test_no_wake_when_one_seat_just_moved(self):
        self.make_work()
        self.quiet_all()
        self.touch("ses_worker", 1)          # 剛剛才有動作
        report = self.wake()
        self.assertEqual(self.rows(), [])

    def test_no_wake_without_baseline(self):
        """沒有任何活動基準 → 不知道它閒置多久 → 不猜、不喚醒。"""
        self.make_work()
        report = self.wake()
        self.assertEqual(self.rows(), [])

    def test_no_wake_when_everything_waits_for_human(self):
        """**等人裁決不是停擺**——session 動不了，喚醒只是噪音。"""
        self.make_work()
        with store.tx(self.conn):
            self.conn.execute("UPDATE works SET awaiting_human = 1, "
                               "awaiting_reason = 'decision_required'")
        self.quiet_all()
        report = self.wake()
        self.assertEqual(self.rows(), [])
        self.assertNotEqual(report.get("global_wake", {}).get("state"), "sent")

    def test_project_review_keeps_it_actionable(self):
        """工單都結案了，但**專案審查還在進行** → 還是沒結案 → 可以喚醒。"""
        self.make_work(state="closed")
        with store.tx(self.conn):
            self.conn.execute(
                "INSERT INTO project_reviews(id, state, version, review_count,"
                " reason, created_at, updated_at)"
                " VALUES ('PRJ-001','reviewing',1,0,'',?,?)",
                (store.now(), store.now()))
        self.quiet_all()
        report = self.wake()
        self.assertEqual(report["global_wake"]["state"], "sent")
        self.assertEqual(len(self.rows()), len(SEATS))

    def test_no_wake_when_project_review_waits_for_human(self):
        """專案審查也在等人 → 沒有 session 能做的事 → 不喚醒。"""
        self.make_work(state="closed")
        with store.tx(self.conn):
            self.conn.execute(
                "INSERT INTO project_reviews(id, state, version, review_count,"
                " reason, created_at, updated_at)"
                " VALUES ('PRJ-001','awaiting_human',1,0,'',?,?)",
                (store.now(), store.now()))
        self.quiet_all()
        report = self.wake()
        self.assertEqual(self.rows(), [])
        self.assertNotEqual(report.get("global_wake", {}).get("state"), "sent")


class TestGlobalWakeThrottle(GlobalWakeHarness):

    def test_not_twice_in_a_row(self):
        self.make_work()
        self.quiet_all()
        self.wake()
        before = len(self.rows())
        report = self.wake()
        self.assertEqual(len(self.rows()), before)
        self.assertNotEqual(report.get("global_wake", {}).get("state"), "sent")

    def test_rounds_exhausted_stops_and_leaves_journal(self):
        self.make_work()
        self.quiet_all()
        with store.tx(self.conn):
            self.conn.execute(
                "INSERT INTO counters(name, value) VALUES ('global_wake_rounds', ?)",
                (engine.GLOBAL_WAKE_MAX_ROUNDS,))
        report = self.wake()
        self.assertEqual(report["global_wake"]["state"], "exhausted")
        self.assertEqual(self.rows(), [])
        seen = self.conn.execute(
            "SELECT COUNT(*) AS n FROM journal WHERE op = 'global_wake.exhausted'"
        ).fetchone()["n"]
        self.assertEqual(int(seen), 1)
        # **只留痕一次**：再走一趟也不該再寫 journal（否則每 30 秒洗一次）。
        self.wake()
        seen = self.conn.execute(
            "SELECT COUNT(*) AS n FROM journal WHERE op = 'global_wake.exhausted'"
        ).fetchone()["n"]
        self.assertEqual(int(seen), 1)


class TestGlobalWakeCommand(GlobalWakeHarness):

    def test_not_sent_when_command_file_missing(self):
        """宿主不認得這個指令 → 送出去只是普通文字 → 不送。"""
        self.make_work()
        self.quiet_all()
        with mock.patch.object(claude_command, "command_exists", return_value=False):
            report = self.wake()
        self.assertEqual(report["global_wake"]["state"], "no-command")
        self.assertEqual(self.rows(), [])


class TestGlobalWakeDelivery(GlobalWakeHarness):

    def test_flush_sends_verbatim_and_skips_receipt_check(self):
        self.make_work()
        self.quiet_all()
        self.wake()
        sent = []

        def fake_send(root, row, text, notif_id="", endpoint="", **kwargs):
            sent.append({"text": text, "kwargs": kwargs})
            return {"state": "delivered", "channel": "host_terminal",
                    "request_id": "req-1"}

        with mock.patch.object(platform, "send_to_session", side_effect=fake_send), \
                mock.patch.object(platform, "active_sessions", return_value=[]):
            report = {"dispatched": [], "errors": [], "deferred": []}
            self.coordinator._flush_outbox(report)
        self.assertEqual(len(sent), len(SEATS))
        for item in sent:
            self.assertEqual(item["text"], "/FBF_ENGINE_MCP")
            # **逐字輸入**：斜線指令只有這樣才會被宿主當指令執行
            self.assertTrue(item["kwargs"].get("verbatim"))
        # 送出即送達 → 不會被回執核對拖成重送
        for row in self.rows():
            self.assertEqual(row["status"], "delivered")


if __name__ == "__main__":
    unittest.main()
