"""**引擎自己判死時要問人，而不是靜靜停住**（2026-12-01）。

**live 實測（17:00-17:04，`客戶產品搜尋網站`／`W-010`）**：

WORKER 的活其實做完了（mock harness 12/12 PASS、證據齊），但它把 payload
**序列化成字串**送出 → 工具層回 `INPUT-INVALID：payload 必須是物件`
→ 它誤判成「某些符號（×、…、—、／、§）會壞掉」→ 反覆用不同字元試探
→ 每次退件都燒掉一版、**退件上限（3 次）用光**
→ 引擎標 `submit_rejected`、**停止派工**。

然後：

- **journal 裡沒有任何一筆**（錯誤只寫進 tick 報告，會被下一輪覆蓋）
  → 停擺了一個多小時完全沒人知道。
- `health_check` 只在**超過 4 小時**才報「待人裁決」→ 當下看不見。
- 人裁決「再給一次機會」之後，**退件計數沒有重置** → 下一次退件立刻又停
  → **「再給一次機會」其實給了 0 次**。
- `receipt.message_reused`（**重放防護**，不是內容不合格）也被算進上限
  → 角色手滑重交一次就燒光預算。

這個檔案守四件事：

1. **停擺時寫 journal**，而且訊息裡直接給**可執行的放行指令**。
2. **`health_check` 立刻問人**（不用等 4 小時）。
3. **退件上限只算內容退件**，且**人裁決後重置**。
4. **工具層**：payload 送成字串 → 能解析就寬容收下，不能解析就給診斷訊息；
   往**已作廢的 task** 交件 → 明確說明（不要再用「message 被用過」含糊帶過）。
"""
from __future__ import annotations

import json
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from fbf_engine import engine, mcp_server, store, workflow  # noqa: E402
from tests.test_fbf_engine import Harness  # noqa: E402
from tests.test_mcp_server import MCPHarness, WORKER  # noqa: E402


class TestRejectionBudget(Harness):
    """**退件上限的計數**：只算內容退件，且人裁決後重置。"""

    def _reject(self, work_id, gaps, reason=None):
        """造一筆退件決策。"""
        detail = {"gap_details": [{"code": g, "field": g} for g in gaps]}
        if reason:
            detail = {"reason": reason}
        with store.tx(self.conn):
            store.record_decision(self.conn, "scan-test", "rejected",
                                  target_id=work_id, from_state="rework_build",
                                  gaps=list(gaps), detail=detail)

    def test_replay_rejection_does_not_consume_the_budget(self):
        """**`receipt.message_reused` 是重放防護，不是內容不合格** → 不計。"""
        work_id = self.make_work()
        # **內容類**缺口（門檻被放寬＝工作本身有問題）才會計進預算。
        # 2026-12-26 DEC-060：格式類缺口（表格沒填對）**不再**計進這個預算，
        # 它走自己的 `MAX_STAGE_FORMAT_ROUNDS`（見 tests/test_format_rejections.py）。
        self._reject(work_id, ["check.threshold_lowered"])
        self._reject(work_id, ["receipt.message_reused"],
                     reason="message msg-x 已被提交 S-000001 用過")
        self._reject(work_id, ["receipt.message_reused"],
                     reason="message msg-x 已被提交 S-000002 用過")
        count = self.coordinator._rejection_count("work", work_id, "rework_build")
        self.assertEqual(count, 1, "重放防護不該算進內容退件上限")

    def test_human_decision_resets_the_budget(self):
        """**人裁決「再給一次機會」→ 計數真的歸零**（否則等於給 0 次）。"""
        work_id = self.make_work()
        for _ in range(3):
            self._reject(work_id, ["check.threshold_lowered"])
        self.assertEqual(self.coordinator._rejection_count("work", work_id,
                                                           "rework_build"), 3)
        with store.tx(self.conn):
            store.record_decision(self.conn, "scan-human", "awaiting.revise",
                                  target_id=work_id, detail={"reason": "再給一次"})
        self.assertEqual(self.coordinator._rejection_count("work", work_id,
                                                           "rework_build"), 0,
                         "人已經放行了，計數還沒重置 → 下一次退件立刻又停")


class TestAskingTheHuman(Harness):
    """**引擎自己停等人裁決 → 要問人**（journal ＋ health 立刻回報）。"""

    def test_health_check_reports_awaiting_decision_immediately(self):
        """**停下來等裁決的那一刻就報**（不用等 4 小時）。"""
        work_id = self.make_work()
        with store.tx(self.conn):
            self.conn.execute(
                "UPDATE works SET awaiting_human = 1, awaiting_reason = ?,"
                " updated_at = ? WHERE id = ?",
                ("submit_rejected", store.now(), work_id))
        problems = [p for p in self.coordinator.health_check()
                    if p["code"] == "awaiting_decision" and p["id"] == work_id]
        self.assertEqual(len(problems), 1,
                         "待人裁決的單沒有立刻回報 → 人要等 4 小時才看得到")
        self.assertIn("awaiting resolve", problems[0]["message"],
                      "訊息要直接寫出放行指令")

    def test_stopping_to_ask_leaves_a_journal_trace(self):
        """**停擺必須留下 journal**（tick 報告會被覆蓋，journal 不會）。"""
        work_id = self.make_work()
        with store.tx(self.conn):
            self.conn.execute(
                "UPDATE works SET state = 'rework_build', awaiting_human = 0,"
                " awaiting_reason = NULL, updated_at = ? WHERE id = ?",
                (store.now(), work_id))
            for _ in range(engine.MAX_STAGE_REJECTIONS + 1):
                store.record_decision(self.conn, "scan-test", "rejected",
                                      target_id=work_id, from_state="rework_build",
                                      gaps=["check.threshold_lowered"],
                                      detail={"gap_details": []})
        report = {"dispatched": [], "errors": [], "deferred": []}
        self.coordinator._redispatch_after_rejection(
            {"id": work_id, "state": "rework_build"}, None, ["check.threshold_lowered"],
            "scan-test", report)
        row = self.conn.execute(
            "SELECT * FROM works WHERE id = ?", (work_id,)).fetchone()
        self.assertEqual(int(row["awaiting_human"]), 1)
        entry = self.conn.execute(
            "SELECT detail FROM journal WHERE op = 'work.awaiting_human'"
            " AND target_id = ?", (work_id,)).fetchone()
        self.assertIsNotNone(entry, "停擺沒有留下 journal → 沒有人知道")
        detail = json.loads(entry["detail"])
        self.assertIn("awaiting resolve", detail["message"],
                      "journal 的訊息要寫出放行指令")


class TestAwaitingDecisionReleasesTheSeat(Harness):
    """**標待人裁決時就要收掉那一棒 → 席位不能被一張等裁決的單占住**（DEC-033）。

    **live 實測（2026-12-14 17:24～18:17）**：W-031 的 verify 棒退件達上限 →
    引擎標 `submit_rejected`、停止派工，**但那張 task 留著開著** →
    THINKER 席位看起來「手上還有單」→ 依「一張一張派」，
    W-030 的 verify 棒整整等了一小時派不出去。
    """

    def _build_task(self, work_id, session="ses_worker"):
        """造一張**施工中**的工單＋一棒開著的 task。"""
        with store.tx(self.conn):
            self.conn.execute(
                "UPDATE works SET state = 'build', assigned_session = ?,"
                " assigned_role = 'WORKER', awaiting_human = 0,"
                " awaiting_reason = NULL, updated_at = ? WHERE id = ?",
                (session, store.now(), work_id))
            self.conn.execute(
                "INSERT INTO tasks(id, work_id, issue_id, stage, assigned_session,"
                " assigned_role, status, created_at, updated_at)"
                " VALUES ('T-900001',?,NULL,'build',?,'WORKER','open',?,?)",
                (work_id, session, store.now(), store.now()))
        return "T-900001"

    def _reject_until_limit(self, work_id, task_id):
        """退件到上限，並走那條「標待人處理」的路徑。

        **內容類**退件（2026-12-26 DEC-060：格式類退件不計進這個預算，
        它走自己的 `MAX_STAGE_FORMAT_ROUNDS`）。
        """
        for _ in range(engine.MAX_STAGE_REJECTIONS + 1):
            with store.tx(self.conn):
                store.record_decision(self.conn, "scan-test", "rejected",
                                      target_id=work_id, from_state="build",
                                      gaps=["check.threshold_lowered"],
                                      detail={"gap_details": []})
        task = self.conn.execute(
            "SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
        report = {"dispatched": [], "errors": [], "deferred": []}
        self.coordinator._redispatch_after_rejection(
            {"id": work_id, "state": "build"}, task, ["check.threshold_lowered"],
            "scan-test", report)
        return report

    def test_the_task_is_closed_when_the_work_stops_for_a_decision(self):
        """**那一棒要收掉**（留著開著＝席位被占住）。"""
        work_id = self.make_work()
        task_id = self._build_task(work_id)
        self._reject_until_limit(work_id, task_id)
        row = self.conn.execute(
            "SELECT status FROM tasks WHERE id = ?", (task_id,)).fetchone()
        self.assertEqual(row["status"], "cancelled",
                         "等裁決的那一棒還開著 → 席位一直被占住")
        work = self.conn.execute(
            "SELECT awaiting_human, awaiting_reason FROM works WHERE id = ?",
            (work_id,)).fetchone()
        self.assertEqual(int(work["awaiting_human"]), 1)
        self.assertEqual(work["awaiting_reason"], "submit_rejected")

    def test_the_seat_is_free_again(self):
        """**席位要真的空出來**（其他同角色的單才派得出去）。"""
        work_id = self.make_work()
        task_id = self._build_task(work_id)
        self._reject_until_limit(work_id, task_id)
        self.assertTrue(self.coordinator._seat_is_free("WORKER", "ses_worker"),
                        "席位還被一張等裁決的單占著 → 其他單都派不出去")

    def test_a_decision_re_dispatches_the_same_stage(self):
        """**裁決之後要重派同一棒**（收掉 task 不等於丟掉工作）。"""
        work_id = self.make_work()
        task_id = self._build_task(work_id)
        self._reject_until_limit(work_id, task_id)
        result = self.coordinator.awaiting_resolve(work_id, "revise", "再給一次")
        self.assertTrue(result.get("ok"), "裁決失敗：%s" % result)
        report = {"dispatched": [], "errors": [], "deferred": []}
        self.coordinator._dispatch_pending(report)
        new = self.conn.execute(
            "SELECT * FROM tasks WHERE work_id = ? AND status = 'open'",
            (work_id,)).fetchone()
        self.assertIsNotNone(new, "裁決之後沒有重派同一棒 → 這張單不會再動")
        self.assertEqual(new["stage"], "build")

    def test_a_submission_after_the_limit_is_refused(self):
        """**達上限後角色再交 → 被拒**（上限要真的擋住，不是形同虛設）。

        從前標了「待人裁決」但 task 還開著、版本也沒動 → 角色一直能交、
        一直被套用 → 上限等於沒有。現在那一棒收掉了 → 交不回去。
        """
        work_id = self.make_work()
        task_id = self._build_task(work_id)
        self._reject_until_limit(work_id, task_id)
        version = self.conn.execute(
            "SELECT version FROM works WHERE id = ?", (work_id,)).fetchone()["version"]
        result = self.coordinator.submit_work(
            task_id, work_id, int(version), "ses_worker", "build",
            {"outputs": [{"path": "out.txt", "sha256": "0" * 64}],
             "done": ["做了"], "unfinished": [], "selfcheck": "x",
             "cases_ran": 1}, "msg-after-limit")
        self.assertFalse(result.get("ok"),
                         "達上限後還能提交 → 退件上限形同虛設")

    def test_the_release_leaves_a_journal_trace(self):
        """**收掉那一棒要留痕**（事後查得到是誰佔著席位）。"""
        work_id = self.make_work()
        task_id = self._build_task(work_id)
        self._reject_until_limit(work_id, task_id)
        entry = self.conn.execute(
            "SELECT detail FROM journal WHERE op = 'task.awaiting_decision'"
            " AND target_id = ?", (task_id,)).fetchone()
        self.assertIsNotNone(entry, "收掉 task 沒有留下 journal")


class TestPayloadShape(MCPHarness):
    """**payload 送成字串**（模型有時會把長 payload 序列化成字串）。"""

    def setUp(self):
        super().setUp()
        self.bind_all()
        self.work_id = self.make_work()

    def _open_task(self, session=WORKER, stage=workflow.BUILD):
        with store.tx(self.conn):
            cur = self.conn.execute(
                "INSERT INTO tasks(id, work_id, stage, assigned_session,"
                " assigned_role, status, created_at, updated_at)"
                " VALUES ('T-900001',?,?,?,?, 'open', ?, ?)",
                (self.work_id, stage, session, "WORKER", store.now(), store.now()))
        return "T-900001"

    def test_a_string_payload_that_parses_is_accepted(self):
        """**能解析成物件就照收**（寬容只在這裡，內容照樣完整驗證）。"""
        task_id = self._open_task()
        payload = json.dumps({"done": ["做了"], "unfinished": [],
                              "selfcheck": "x", "cases_ran": 1},
                             ensure_ascii=False)
        result = self.call("fbflow_report_work", {
            "task_id": task_id, "work_id": self.work_id, "expected_version": 1,
            "payload": payload, "message_id": "msg-str-1"}, session=WORKER)
        self.assertTrue(result["ok"], result)

    def test_a_string_payload_that_is_broken_gives_a_diagnostic_message(self):
        """**解析不了 → 講清楚是什麼問題、怎麼修**（不要再讓人猜符號）。"""
        task_id = self._open_task()
        result = self.call("fbflow_report_work", {
            "task_id": task_id, "work_id": self.work_id, "expected_version": 1,
            "payload": '{"done": ["做了"], "unfinished":', "message_id": "msg-str-2"},
            session=WORKER)
        self.assertFalse(result["ok"])
        self.assertEqual(result["code"], mcp_server.CODE_INPUT_INVALID)
        self.assertIn("JSON 物件", result["message"])
        self.assertIn("json.dumps", result["message"],
                      "訊息要說明怎麼修（直接送物件、不要先 dumps 成字串）")

    def test_reporting_against_a_cancelled_task_is_refused_clearly(self):
        """**往已作廢的 task 交件 → 明確說明**（不要含糊成「message 被用過」）。"""
        task_id = self._open_task()
        with store.tx(self.conn):
            self.conn.execute(
                "UPDATE tasks SET status = 'cancelled' WHERE id = ?", (task_id,))
        result = self.call("fbflow_report_work", {
            "task_id": task_id, "work_id": self.work_id, "expected_version": 1,
            "payload": {"done": ["x"], "unfinished": [], "selfcheck": "s",
                        "cases_ran": 0},
            "message_id": "msg-cancelled"}, session=WORKER)
        self.assertFalse(result["ok"])
        self.assertEqual(result["code"], mcp_server.CODE_TASK_STALE)
        self.assertIn("作廢", result["message"])
        self.assertIn("最新派工提示詞", result["message"])


class TestLeanVisibility(Harness):
    """**Lean 的兩件事要看得見**：隊列（席位閒著但單都卡住）與批量（單太大）。

    live 實測 2026-12-01：`客戶產品搜尋網站` 一天下來只有一張單在進行，
    PLANNER 忙碌 15%／THINKER 22%／WORKER 49% → 兩個席位幾乎整天閒著，
    而**引擎完全看不出這件事**（它只會報「有單沒人接」）。
    """

    def _seed_roles(self):
        """三個席位都有人綁定。"""
        super()._seed_roles()

    def _blocked_chain(self):
        """W-001 在施工、W-002 等它（被前置卡住）。"""
        work_id = self.make_work()
        with store.tx(self.conn):
            self.conn.execute(
                "UPDATE works SET state = 'build', assigned_role = 'WORKER',"
                " updated_at = ? WHERE id = ?", (store.now(), work_id))
            down = self.coordinator.create_work(
                "下游單", "R-001", "內容", [], depends_on=[work_id])
        return work_id, down

    def test_idle_seats_with_everything_blocked_are_reported(self):
        """**席位閒著、單都卡在前置 → 問人**（要嘛拆單、要嘛放寬 depends_on）。"""
        _pre, down = self._blocked_chain()
        problems = [p for p in self.coordinator.health_check()
                    if p["code"] == "seat_blocked_by_dependencies"]
        self.assertEqual(len(problems), 1, "整個專案卡成一條線，引擎卻不說")
        self.assertIn(down, problems[0]["blocked_works"])
        self.assertIn("並行", problems[0]["message"],
                      "訊息要講清楚可行的下一步（拆單並行／放寬 depends_on）")

    def test_all_seats_busy_is_not_reported(self):
        """**三個席位都在做事 → 不是問題**（沒有產能白放）。"""
        work_id, _down = self._blocked_chain()
        with store.tx(self.conn):
            for index, (role, sid, stage) in enumerate((
                    ("WORKER", "ses_worker", "build"),
                    ("THINKER", "ses_thinker", "design"),
                    ("PLANNER", "ses_planner", "acceptance_design"))):
                self.conn.execute(
                    "INSERT INTO tasks(id, work_id, stage, assigned_session,"
                    " assigned_role, status, created_at, updated_at)"
                    " VALUES (?,?,?,?,?, 'open', ?, ?)",
                    ("T-00000%d" % (index + 1), work_id, stage, sid, role,
                     store.now(), store.now()))
        problems = [p for p in self.coordinator.health_check()
                    if p["code"] == "seat_blocked_by_dependencies"]
        self.assertEqual(problems, [], "三個席位都有活幹 → 沒有產能白放")

    def test_idle_seats_are_reported_even_when_one_seat_is_busy(self):
        """**一個席位在做事、另外兩個閒著 → 仍然要問**（整體產能還是浪費）。"""
        work_id, _down = self._blocked_chain()
        with store.tx(self.conn):
            self.conn.execute(
                "INSERT INTO tasks(id, work_id, stage, assigned_session, assigned_role,"
                " status, created_at, updated_at)"
                " VALUES ('T-000001',?,'build','ses_worker','WORKER','open',?,?)",
                (work_id, store.now(), store.now()))
        problems = [p for p in self.coordinator.health_check()
                    if p["code"] == "seat_blocked_by_dependencies"]
        self.assertEqual(len(problems), 1)
        self.assertNotIn("WORKER", problems[0]["idle_roles"])

    def test_an_oversized_work_is_reported(self):
        """**單太大 → 回報**（spec 原則 30 分鐘；Lean 的小批量）。"""
        work_id = self.make_work()
        with store.tx(self.conn):
            self.conn.execute(
                "UPDATE works SET state = 'build', assigned_role = 'WORKER' WHERE id = ?",
                (work_id,))
            old = store.now(store.now_epoch() - 100 * 60)
            self.conn.execute(
                "INSERT INTO tasks(id, work_id, stage, assigned_session, assigned_role,"
                " status, created_at, updated_at)"
                " VALUES ('T-000001',?,'build','ses_worker','WORKER','done',?,?)",
                (work_id, old, store.now()))
        problems = [p for p in self.coordinator.health_check()
                    if p["code"] == "work_too_big" and p["id"] == work_id]
        self.assertEqual(len(problems), 1, "施工 100 分鐘的單沒有被回報")
        self.assertIn("拆小", problems[0]["message"])

    def test_a_small_work_is_not_reported(self):
        """對照組：20 分鐘做完 → 不是問題。"""
        work_id = self.make_work()
        with store.tx(self.conn):
            self.conn.execute(
                "UPDATE works SET state = 'build', assigned_role = 'WORKER' WHERE id = ?",
                (work_id,))
            old = store.now(store.now_epoch() - 20 * 60)
            self.conn.execute(
                "INSERT INTO tasks(id, work_id, stage, assigned_session, assigned_role,"
                " status, created_at, updated_at)"
                " VALUES ('T-000001',?,'build','ses_worker','WORKER','done',?,?)",
                (work_id, old, store.now()))
        problems = [p for p in self.coordinator.health_check()
                    if p["code"] == "work_too_big" and p["id"] == work_id]
        self.assertEqual(problems, [])


if __name__ == "__main__":
    unittest.main()
