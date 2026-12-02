"""**上下文收合提醒**（compact nudge）的守門測試。

使用者裁決（2026-11-25）：session 沒有工作可以做、而且離上一次 compact
已經超過半小時 → 引擎發提示詞叫它 /compact。

這個檔案守四件事：

1. **「沒有工作可以做」是看單據狀態**：等這個角色、還沒人做的單 → 不算閒置；
   有開著的 task → 不算閒置。
2. **不會打斷正在做事的 session**：閒置落定期（剛交完件、剛被派過單不算閒置）。
3. **不會一直叫**：距上一次 compact 未滿半小時 → 不叫；叫過之後也是半小時內不再叫。
4. **提醒走既有 outbox 通道**，用**獨立錨點**（帶真 task_id 會造成假回執）。

測試不碰真的宿主：用替身取代 compact 的偵測，離開正本與提示詞本身不變。
"""
from __future__ import annotations

import os
import re
import shutil
import sys
import tempfile
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from fbf_engine import compact, engine, platform, prompts, store, workflow  # noqa: E402

PLANNER = "ses_planner"
THINKER = "ses_thinker"
WORKER = "ses_worker"


class CompactHarness(unittest.TestCase):

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="fbf-compact-")
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        seed = store.connect(self.tmp)
        store.init_db(seed)
        with store.tx(seed):
            for role, short, sid in (("PLANNER", "P1", PLANNER),
                                     ("THINKER", "T1", THINKER),
                                     ("WORKER", "W1", WORKER)):
                seed.execute(
                    "INSERT INTO roles(role, short_name, session_id, agent, status,"
                    " project_code, workdir, created_at)"
                    " VALUES (?,?,?,?, 'active', '', '', ?)",
                    (role, short, sid, "opencode", store.now()))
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

        # compact 偵測：替身（不碰真的 transcript／API）
        self.detected = {"has_history": True, "last_compact": None}
        self._real_inspect = compact.inspect_session
        self.patch = mock.patch.object(
            compact, "inspect_session",
            side_effect=lambda *a, **k: dict(self.detected))
        self.patch.start()
        self.addCleanup(self.patch.stop)

    def _restore_scan(self):
        platform.hostterm.scan_sessions = self._real_scan

    # ------------------------------------------------------------ 工具

    def nudge(self):
        report = {"dispatched": [], "errors": []}
        self.coordinator._nudge_compact(report)
        return report

    def compact_rows(self, session_id):
        return self.conn.execute(
            "SELECT * FROM outbox WHERE kind = 'compact' AND recipient_session = ?"
            " ORDER BY id", (session_id,)).fetchall()

    def make_work(self, state=workflow.BACKLOG, requirement_id="R-001",
                  depends_on=None):
        work_id = self.coordinator.create_work("一張單", requirement_id, "內容", [],
                                               depends_on=depends_on)
        if state != workflow.BACKLOG:
            with store.tx(self.conn):
                self.conn.execute("UPDATE works SET state = ? WHERE id = ?",
                                  (state, work_id))
        return work_id

    def touch(self, session_id, when=None):
        """這個 session 最近有動作（journal 一筆）。"""
        with store.tx(self.conn):
            self.conn.execute(
                "INSERT INTO journal(ts, op, actor, session_id, target_id, detail)"
                " VALUES (?,?,?,?,?,?)",
                (when or store.now(), "test.touch", "human", session_id, "", "{}"))


class TestNudgeConditions(CompactHarness):

    def test_idle_session_gets_nudged(self):
        """沒有工作可做的 session → 收到收合提醒。"""
        report = self.nudge()
        sessions = [d["session"] for d in report["dispatched"]]
        self.assertIn(PLANNER, sessions, report)
        rows = self.compact_rows(PLANNER)
        self.assertEqual(len(rows), 1)
        self.assertIn("觸發 auto compact", rows[0]["payload"])
        # **不能再叫它執行斜線指令**（使用者裁決 2026-11-26）：
        # 貼上去的 `/compact` 不會被當指令執行，agent 也代辦不了。
        self.assertNotIn("/compact", rows[0]["payload"])

    def test_nudge_uses_anchor_not_real_task_id(self):
        """**帶真 task_id 會造成假回執** → 用獨立錨點。"""
        report = self.nudge()
        anchor = [d["anchor"] for d in report["dispatched"]
                  if d["session"] == PLANNER][0]
        self.assertTrue(anchor.startswith("CP"), anchor)
        rows = self.compact_rows(PLANNER)
        self.assertEqual(rows[0]["task_id"], anchor)
        # **不能出現真的 task 編號**（T-000001 這種）——會被回執核對
        # 當成「這一棒已交件」→ 假回執。（"RECEIPT-PENDING" 裡的 "T-" 不算。）
        self.assertIsNone(re.search(r"T-\d{6}", rows[0]["payload"]),
                          rows[0]["payload"])

    def test_session_with_open_task_is_not_nudged(self):
        """有開著的 task → 有工作，不叫。"""
        work_id = self.make_work()
        with store.tx(self.conn):
            self.conn.execute(
                "INSERT INTO tasks(id, work_id, issue_id, milestone_id, stage,"
                " assigned_session, assigned_role, status, created_at, updated_at)"
                " VALUES ('T-000001',?,NULL,NULL,?,?,?, 'open', ?, ?)",
                (work_id, workflow.DESIGN, THINKER, "THINKER",
                 store.now(), store.now()))
        report = self.nudge()
        self.assertNotIn(THINKER, [d["session"] for d in report["dispatched"]],
                         "正在做事的 session 不該被叫")
        self.assertEqual(self.compact_rows(THINKER), [])

    def test_work_waiting_for_this_role_counts_as_work(self):
        """**看單據狀態**：等這個角色、還沒人做的單 → 它等一下就有事做 → 不叫。"""
        self.make_work(state=workflow.DESIGN)   # design 等 THINKER
        report = self.nudge()
        sessions = [d["session"] for d in report["dispatched"]]
        self.assertNotIn(THINKER, sessions,
                         "有等 THINKER 的單還沒人做 → 它不算閒置")
        self.assertIn(PLANNER, sessions)

    def test_recently_active_session_is_not_nudged(self):
        """閒置落定期：剛有動作的 session 不叫（派單／交件剛過不算閒）。"""
        self.touch(PLANNER)
        report = self.nudge()
        sessions = [d["session"] for d in report["dispatched"]]
        self.assertNotIn(PLANNER, sessions,
                         "剛有動作的 session 不該被叫去 compact")

    def test_session_without_history_is_not_nudged(self):
        """沒有對話紀錄的 session 沒東西可收合。"""
        self.detected = {"has_history": False, "last_compact": None}
        report = self.nudge()
        self.assertEqual(report["dispatched"], [])

    def test_compact_less_than_half_hour_ago_is_not_nudged(self):
        """距上一次 compact 不到半小時 → 不叫。"""
        self.detected = {"has_history": True,
                         "last_compact": store.now(time.time() - 10 * 60)}
        report = self.nudge()
        self.assertEqual(report["dispatched"], [])

    def test_compact_more_than_half_hour_ago_is_nudged(self):
        """距上一次 compact 超過半小時 → 叫。"""
        self.detected = {"has_history": True,
                         "last_compact": store.now(time.time() - 40 * 60)}
        report = self.nudge()
        self.assertIn(PLANNER, [d["session"] for d in report["dispatched"]], report)

    def test_ledger_is_used_when_detection_finds_nothing(self):
        """偵測不到 → 用引擎自己記的「上次要求」時間當保守值。"""
        self.detected = {"has_history": True, "last_compact": None}
        with store.tx(self.conn):
            compact.record(self.conn, PLANNER, store.now(time.time() - 5 * 60),
                           "requested")
        report = self.nudge()
        self.assertNotIn(PLANNER, [d["session"] for d in report["dispatched"]])

    def test_not_nudged_twice_within_half_hour(self):
        """叫過之後半小時內不再叫（避免一直轟炸）。"""
        first = self.nudge()
        self.assertIn(PLANNER, [d["session"] for d in first["dispatched"]])
        second = self.nudge()
        self.assertNotIn(PLANNER, [d["session"] for d in second["dispatched"]],
                         "剛叫過就要再叫 → 會一直轟炸 session")

    def test_nudge_is_recorded_in_the_ledger(self):
        self.nudge()
        row = self.conn.execute(
            "SELECT * FROM session_compacts WHERE session_id = ?",
            (PLANNER,)).fetchone()
        self.assertIsNotNone(row)
        self.assertEqual(row["source"], "requested")


class TestNoPointlessRepeats(CompactHarness):
    """**收合過之後就沒再做事 → 不要再問**（2026-11-27 使用者裁決）。

    實測：session 回「Not enough messages to compact」，而引擎每 30 分鐘
    又問一次——一天問了六次，只是噪音。
    """

    def _submit(self, session_id, when):
        """造一筆「這個 session 交過件」的紀錄。"""
        with store.tx(self.conn):
            self.conn.execute(
                "INSERT INTO submissions(id, task_id, work_id, issue_id,"
                " expected_version, session_id, stage, payload, message_id, status,"
                " gaps, created_at, updated_at)"
                " VALUES ('S-900001','T-900001',NULL,NULL,1,?, 'build','{}','msg-x',"
                " 'applied','[]',?,?)", (session_id, when, when))

    def test_nothing_new_since_the_last_compact_is_not_nudged_again(self):
        """交件早於上次收合 → 自那次之後它就沒再做事 → 不問。"""
        old = store.now(time.time() - 3 * 3600)
        self._submit(PLANNER, old)
        with store.tx(self.conn):
            compact.record(self.conn, PLANNER, store.now(time.time() - 40 * 60),
                           "requested")
        report = self.nudge()
        self.assertNotIn(PLANNER, [d["session"] for d in report["dispatched"]],
                         "收合之後沒再做事 → 再問一次只是噪音")
        self.assertEqual(self.compact_rows(PLANNER), [])

    def test_work_done_after_the_last_compact_is_nudged(self):
        """**又做了一張單 → 上下文又長了 → 該收。**"""
        with store.tx(self.conn):
            compact.record(self.conn, PLANNER, store.now(time.time() - 40 * 60),
                           "requested")
        self._submit(PLANNER, store.now(time.time() - 5 * 60))
        report = self.nudge()
        self.assertIn(PLANNER, [d["session"] for d in report["dispatched"]], report)

    def test_a_session_that_never_submitted_is_still_nudged(self):
        """**從沒交過件** → 可能在跟人閒聊（閒聊也會撐大上下文）→ 照原規則收。"""
        with store.tx(self.conn):
            compact.record(self.conn, PLANNER, store.now(time.time() - 40 * 60),
                           "requested")
        report = self.nudge()
        self.assertIn(PLANNER, [d["session"] for d in report["dispatched"]], report)


class TestCompactOnlyWhenIdleAndNothingPending(CompactHarness):
    """**只有「session 閒置」且「沒有任何待派給他的工作」才能收合**
    （2026-11-27 使用者裁決）。

    收合＝清掉對話。若手上還有工作、或還有單等著派給它，
    這時清掉＝**把正要做的東西弄丟**。
    """

    def test_a_work_waiting_to_be_dispatched_blocks_the_compact(self):
        """**有待派給他的單 → 不收合**（不是只有「手上已經有單」才擋）。"""
        self.make_work(state=workflow.DESIGN)      # design 等 THINKER
        report = self.nudge()
        self.assertNotIn(THINKER, [d["session"] for d in report["dispatched"]],
                         "還有單等著派給它 → 不能收合")
        self.assertEqual(self.compact_rows(THINKER), [])

    def test_an_open_task_blocks_the_compact(self):
        """手上已經有開著的單 → 不收合。"""
        work_id = self.make_work()
        with store.tx(self.conn):
            self.conn.execute(
                "INSERT INTO tasks(id, work_id, issue_id, milestone_id, stage,"
                " assigned_session, assigned_role, status, created_at, updated_at)"
                " VALUES ('T-000001',?,NULL,NULL,?,?,?, 'open', ?, ?)",
                (work_id, workflow.DESIGN, THINKER, "THINKER",
                 store.now(), store.now()))
        report = self.nudge()
        self.assertNotIn(THINKER, [d["session"] for d in report["dispatched"]])
        self.assertEqual(self.compact_rows(THINKER), [])

    def test_an_idle_session_with_nothing_pending_gets_compacted(self):
        """對照組：真的閒置、真的沒有待派的單 → 可以收。"""
        report = self.nudge()
        self.assertIn(PLANNER, [d["session"] for d in report["dispatched"]], report)
        self.assertEqual(len(self.compact_rows(PLANNER)), 1)


class TestBlockedWorkDoesNotCountAsWork(CompactHarness):
    """**前置工單還沒結案 → 那張單現在誰都接不到**（2026-12-01 live 修正）。

    live 實測：THINKER 的 W-010～W-014 全部排在 W-009 之後，W-009 還在
    WORKER 手上 → 引擎判定「THINKER 有活要幹」→ 永遠不收合它 →
    上下文長到宿主視窗門檻 → 宿主自己收合 → 專屬 UUID 跟著不見 →
    該 session 永久失能。
    """

    def setUp(self):
        super().setUp()
        # 前置單：在施工中（WORKER 手上），還沒結案
        self.predecessor = self.make_work(state=workflow.BUILD)
        # 下游單：等 THINKER，但被前置卡住
        self.downstream = self.make_work(depends_on=[self.predecessor])

    def test_work_blocked_by_unmet_predecessor_does_not_block_the_compact(self):
        """**接不到的單不算「它等一下就有事做」** → 閒置 → 該收合。"""
        report = self.nudge()
        self.assertIn(THINKER, [d["session"] for d in report["dispatched"]], report)
        self.assertEqual(len(self.compact_rows(THINKER)), 1)

    def test_work_becomes_actionable_once_the_predecessor_closes(self):
        """**前置結案後 → 那張單真的接得到 → 又變成「有活要幹」** → 不收合。"""
        with store.tx(self.conn):
            self.conn.execute("UPDATE works SET state = ? WHERE id = ?",
                              (workflow.CLOSED, self.predecessor))
        report = self.nudge()
        self.assertNotIn(THINKER, [d["session"] for d in report["dispatched"]],
                         "前置已結案 → 這張單隨時會派給它 → 不能收合")
        self.assertEqual(self.compact_rows(THINKER), [])


class TestTickIntegration(CompactHarness):

    def test_tick_triggers_the_nudge(self):
        """整趟 tick 也會帶出收合提醒（常駐協調器靠這條）。"""
        report = self.coordinator.tick()
        notes = [d.get("note") for d in report.get("dispatched", [])]
        self.assertIn("compact", notes, report)

    def test_dispatched_session_is_not_nudged_in_the_same_tick(self):
        """這一趟才被派到單的 session，不會在這一趟被叫去 compact。"""
        work_id = self.make_work()
        self.coordinator.tick()
        # 派工後 THINKER 有一張開著的 task → 不該被收合提醒
        sessions = [d.get("session") for d in self.coordinator.tick()["dispatched"]
                    if d.get("note") == "compact"]
        self.assertNotIn(THINKER, sessions)
        self.assertEqual(self.compact_rows(THINKER), [])


class TestCompactModes(CompactHarness):
    """收合方式：**只剩 `compact`**（壓縮成摘要）。

    **`reset`（`/clear`）已拿掉**（2026-12-01 使用者裁決）：它會清空整段對話，
    把 session 的**專屬 UUID 一起清掉** → 該 session 之後每次寫入都被
    `G-SESSION-UNVERIFIED` 擋掉 → **手上的單永遠交不出去**。

    **不提供「開新 session」**：新 session 會用預設值重新開始，
    使用者配給那個 session 的模型與設定會不見（使用者裁決 2026-11-25）。
    """

    def set_mode(self, mode):
        with store.tx(self.conn):
            compact.set_mode(self.conn, mode)

    def set_agent(self, role, agent):
        with store.tx(self.conn):
            self.conn.execute("UPDATE roles SET agent = ? WHERE role = ?",
                              (agent, role))

    def test_default_mode_is_compact(self):
        """**唯一模式是 compact**（2026-12-01：拿掉 reset／`/clear`）。"""
        self.assertEqual(compact.mode_of(self.conn), "compact")
        self.assertEqual(list(compact.MODES), ["compact"])

    def test_legacy_reset_setting_falls_back_to_compact(self):
        """**舊正本存的 `reset` 要自動落到 compact**（不必手動改資料）。"""
        with store.tx(self.conn):
            self.conn.execute(
                "INSERT INTO settings(key, value) VALUES (?,?)"
                " ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (compact.MODE_SETTING, "reset"))
        self.assertEqual(compact.mode_of(self.conn), "compact")
        # **設定介面也要拒絕 reset**（不能又把它設回去）。
        with self.assertRaises(ValueError):
            compact.set_mode(self.conn, "reset")

    def test_set_mode_is_persisted(self):
        self.set_mode("compact")
        self.assertEqual(compact.mode_of(self.conn), "compact")

    def test_unknown_mode_is_refused(self):
        with self.assertRaises(ValueError):
            compact.set_mode(self.conn, "nope")

    def test_compact_mode_asks_the_session_to_clean_up(self):
        """compact → 也走「觸發 auto compact」，措辭是壓成摘要。"""
        self.set_mode("compact")
        self.set_agent("PLANNER", "claude")
        self.nudge()
        rows = self.compact_rows(PLANNER)
        self.assertEqual(len(rows), 1)
        self.assertTrue(rows[0]["payload"].startswith(
            compact.AUTO_COMPACT_REQUEST), rows[0]["payload"])
        # **不能再叫它執行斜線指令**：`/compact` 只有人能在宿主輸入框鍵入。
        self.assertNotIn("/clear", rows[0]["payload"])
        self.assertIn("fbflow_register", rows[0]["payload"],
                      "真的拿不到席位時要有重新認領的路")
        # **不能嚇唬人**：席位綁在終端上，收合不會改掉它——
        # 提示詞不能說「UUID 跟著對話一起沒了」（那是不實的）。
        self.assertNotIn("UUID 隨著對話一起沒了", rows[0]["payload"])
        self.assertIn("不會", rows[0]["payload"])

    def test_compact_does_not_release_the_seat(self):
        """收合不能釋放席位——釋放就會變成「換 session」。"""
        self.set_mode("compact")
        self.set_agent("PLANNER", "claude")
        self.nudge()
        row = self.conn.execute(
            "SELECT session_id, status FROM roles WHERE role = 'PLANNER'").fetchone()
        self.assertEqual(row["session_id"], PLANNER)
        self.assertEqual(row["status"], "active")

    def test_compacting_clears_the_uuid_the_engine_is_about_to_destroy(self):
        """**引擎要收合 → 引擎就該負責它弄丟的那個秘密。**

        專屬 UUID 只存在於對話裡（正本只存雜湊）→ 收合可能把它摘要掉
        → 這個 session 之後每次寫入都被 `G-SESSION-UNVERIFIED` 擋
        → 它手上的單永遠交不出去。
        """
        self.set_mode("compact")
        self.set_agent("PLANNER", "claude")
        with store.tx(self.conn):
            self.conn.execute(
                "UPDATE roles SET uuid_sha256 = ? WHERE role = 'PLANNER'",
                ("a" * 64,))
        self.nudge()
        row = self.conn.execute(
            "SELECT uuid_sha256 FROM roles WHERE role = 'PLANNER'").fetchone()
        self.assertIsNone(row["uuid_sha256"],
                          "引擎自己把對話收合掉，就不該再要求它交出 UUID")

    def test_a_compacted_session_can_still_write(self):
        """**收合之後那個 session 還能交件**（host 綁定就足以放行）。"""
        self.set_mode("compact")
        self.set_agent("PLANNER", "claude")
        with store.tx(self.conn):
            self.conn.execute(
                "UPDATE roles SET uuid_sha256 = ? WHERE role = 'PLANNER'",
                ("a" * 64,))
        self.nudge()
        self.assertTrue(prompts.check_uuid(self.conn, PLANNER, "whatever"),
                        "UUID 登記清掉後不該再擋寫入")

    def test_agent_without_clear_still_gets_the_trigger(self):
        """這個 agent 沒有斜線指令 → 一樣是請它自己觸發 auto compact。"""
        self.set_mode("compact")
        self.set_agent("PLANNER", "opencode")
        self.nudge()
        rows = self.compact_rows(PLANNER)
        self.assertTrue(rows[0]["payload"].startswith(
            compact.AUTO_COMPACT_REQUEST), rows[0]["payload"])
        self.assertNotIn("/compact", rows[0]["payload"])
        # **不能因為它沒有斜線指令就叫它做另一件事**。
        self.assertIn("摘要", rows[0]["payload"])



class TestHostHandleCompact(CompactHarness):
    """**宿主終端（`term_…`）→ 送斜線指令本身，且走逐字輸入**。

    實機查證（2026-11-26）：宿主 CLI 的 `terminal send` 帶 `--enter` 會走
    bracketed paste → `/compact`、`/clear` **不會被當指令執行**；
    不帶 `--enter` 則是**逐字寫進 PTY** → 補一個 Enter 就是「人在打字」
    → 宿主真的會執行那條斜線指令。
    """

    HOST = "term_212faef7-6c7d-4515-bd99-ab5eb39453bb"

    def setUp(self):
        super().setUp()
        with store.tx(self.conn):
            self.conn.execute("UPDATE roles SET session_id = ? WHERE role = 'PLANNER'",
                              (self.HOST,))
            self.conn.execute("UPDATE roles SET agent = 'claude' WHERE role = 'PLANNER'")
        self.sent = []
        self._real_send = platform.hostterm.send
        platform.hostterm.send = lambda handle, text, cli="", wait_submit=30, \
            timeout=120, verbatim=False: self.sent.append(
                (handle, text, verbatim)) or {"state": "submitted",
                                              "channel": "host_terminal"}
        self.addCleanup(self._restore_send)

    def _restore_send(self):
        platform.hostterm.send = self._real_send

    def test_payload_is_the_command_itself(self):
        """payload **只有指令**——斜線指令必須在訊息開頭、單獨一行。"""
        self.nudge()
        self.coordinator._flush_outbox({"dispatched": [], "errors": []})
        self.assertTrue(self.sent, "應該有送出")
        handle, text, verbatim = self.sent[0]
        self.assertEqual(handle, self.HOST)
        # **只會是 `/compact`**：`/clear` 已拿掉（2026-12-01 使用者裁決）。
        self.assertEqual(text, "/compact")
        self.assertEqual(text.strip(), text, "不能有多餘空白或說明文字")
        self.assertNotIn("\n", text)

    def test_sent_verbatim(self):
        """**逐字輸入**——不帶 --enter 才會被當指令執行。"""
        self.nudge()
        self.coordinator._flush_outbox({"dispatched": [], "errors": []})
        self.assertTrue(self.sent)
        self.assertTrue(self.sent[0][2], "收合必須走逐字輸入")


class TestCompactModule(unittest.TestCase):

    def test_to_epoch_reads_engine_and_host_formats(self):
        self.assertIsNotNone(compact.to_epoch("2026-11-25T08:58:26"))
        self.assertIsNotNone(compact.to_epoch("2026-11-25T08:58:26.516Z"))
        self.assertIsNone(compact.to_epoch(""))

    def test_newest_picks_the_latest(self):
        latest = compact.newest("2026-11-25T08:00:00", "2026-11-25T09:00:00")
        self.assertIsNotNone(latest)
        self.assertIsNone(compact.newest(None, ""))

    def test_prompt_starts_with_the_auto_compact_trigger(self):
        """**第一行就是觸發句**（使用者裁決 2026-11-26）。

        斜線指令（`/compact`、`/clear`）**不會**被引擎送出去：
        宿主通道是「一次貼上」，斜線指令不會被當指令執行，
        agent 也代辦不了（只會回一句「我做不到」→ 上下文完全沒收）。
        """
        text = compact.prompt_text("compact", "PLANNER", 30, "CP123")
        self.assertTrue(text.startswith(compact.AUTO_COMPACT_REQUEST), text)
        self.assertIn("auto compact", text)
        self.assertNotIn("/compact", text)
        self.assertNotIn("/clear", text)
        self.assertIn("CP123", text)
        self.assertNotIn("task_id", text)

    def test_both_modes_use_the_same_trigger(self):
        """只有 compact 一種模式 → 觸發句固定是「請 session 自己觸發 auto compact」。"""
        text = compact.prompt_text("compact", "PLANNER", 30, "CP123")
        self.assertIn(compact.AUTO_COMPACT_REQUEST, text)
        self.assertNotIn("/compact", text)
        self.assertNotIn("/clear", text)

    def test_prompt_tells_the_role_how_to_get_a_new_uuid(self):
        """**UUID 掉了要自己脫困**——提示詞要寫出重新認領這條路。

        2026-12-01 實測：角色被 `/clear` 清掉 UUID 後只會回報「我拿不到 UUID」
        → 單子卡死 → 要人把 UUID 貼回去。
        """
        text = compact.prompt_text("compact", "PLANNER", 30, "CP123")
        self.assertIn("fbflow_register", text)
        self.assertIn("PLANNER", text)

    def test_command_for_per_agent(self):
        self.assertEqual(compact.command_for("claude", "compact")[0], "/compact")
        # **沒有開新 session 這種模式**（會用掉 session 的模型設定）
        self.assertNotIn("new", compact.MODES)
        # **`/clear` 不再是任何 agent 的收合指令**（2026-12-01 使用者裁決）。
        for agent in compact.AGENT_COMMANDS:
            commands = compact.AGENT_COMMANDS[agent]
            self.assertNotIn("reset", commands, agent)
            self.assertNotIn("/clear", commands.values(), agent)


class TestCompactCLI(unittest.TestCase):
    """CLI 守門：`fbf.py compact mode/status` 要能在真的專案目錄跑。

    守的是「命令列那條路跟模組那條路一致」——
    模組測試綠了，但 CLI 還在查一張已經拿掉的表，整條路就整個壞掉。
    """

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="fbf-compact-cli-")
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        conn = store.connect(self.tmp)
        store.init_db(conn)
        conn.close()
        self.fbf = os.path.join(
            os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "fbf.py")

    def run_cli(self, *args):
        import json
        import subprocess
        proc = subprocess.run(
            [sys.executable, self.fbf, "--project", self.tmp] + list(args),
            capture_output=True, text=True)
        return proc.returncode, proc.stdout, proc.stderr

    def test_compact_status_works(self):
        code, out, err = self.run_cli("compact", "status")
        self.assertEqual(code, 0, err or out)
        import json
        payload = json.loads(out)
        self.assertTrue(payload["ok"], payload)
        self.assertEqual(payload["mode"], "compact")
        self.assertIn("claude", payload["commands"])
        self.assertNotIn("retired_sessions", payload)

    def test_compact_mode_switches_to_compact(self):
        code, out, err = self.run_cli("compact", "mode", "--mode", "compact")
        self.assertEqual(code, 0, err or out)
        import json
        self.assertEqual(json.loads(out)["mode"], "compact")
        code, out, err = self.run_cli("compact", "status")
        self.assertEqual(code, 0, err or out)
        import json
        self.assertEqual(json.loads(out)["mode"], "compact")


if __name__ == "__main__":
    unittest.main()
