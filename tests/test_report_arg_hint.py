"""**交件參數放錯位置時，引擎要回「正確的值」**（2026-12-05 DEC-027）。

**病根（live 實測，PRJ-M3MRFT）**：
PLANNER 三次 `fbflow_report_work` 全被引擎回 `CONTENT-MISSING`「缺欄位：task_id」
——但它**有送 task_id**，只是塞在 `payload` 裡面
（`{expected_version, message_id, payload:{task_id, work_id, ...}, stage}`）。

**舊訊息為什麼救不了它**：
「缺欄位：task_id」只講**引擎缺什麼**，
不講**你那個 task_id 送到哪裡去了**、**這一棒該用什麼值**
→ 模型只能猜 → 連續退件 → 整張單停擺（live：W-006 卡在 adjudicate）。

**這題驗的是**：引擎仍然拒收（**不放寬契約**），
但錯誤訊息要把**正確值**給它——而且那個正確值必須是
**引擎實際派給它的那一棒提示詞裡的值**（照抄就對）。

順帶守住另一件事：**過期 ≠ 有人回覆過**（產能諮詢）。
"""
from __future__ import annotations

import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from fbf_engine import mcp_server, store, workflow  # noqa: E402
from tests.test_mcp_server import MCPHarness, PLANNER, THINKER  # noqa: E402


class ReportArgHintHarness(MCPHarness):
    """造一棒「已經派給 PLANNER 的工單」。"""

    def _dispatched_task(self):
        """做一張工單、派工出去，回 (task, work_id, version, message_id, session)。"""
        work_id = self.make_work()
        self.coordinator.tick()
        task = self.conn.execute(
            "SELECT * FROM tasks WHERE work_id = ? AND status = 'open'",
            (work_id,)).fetchone()
        self.assertIsNotNone(task, "沒有派工出去")
        version = self.conn.execute(
            "SELECT version FROM works WHERE id = ?", (work_id,)).fetchone()["version"]
        payload = self.conn.execute(
            "SELECT payload FROM outbox WHERE task_id = ? AND kind = 'dispatch'"
            " ORDER BY id DESC LIMIT 1", (task["id"],)).fetchone()["payload"]
        message_id = ""
        for line in payload.splitlines():
            if line.startswith("message_id:"):
                message_id = line.split(":", 1)[1].strip()
        return (task, work_id, version, message_id, task["assigned_session"])


class TestReportArgHint(ReportArgHintHarness):
    """**參數放錯位置 → 錯誤訊息要給正確值**。"""

    def setUp(self):
        super().setUp()
        self.bind_all()

    def test_task_id_inside_payload_is_still_rejected(self):
        """**不放寬契約**：`task_id` 塞在 payload 裡面照樣退件（引擎不幫它提升）。"""
        task, work_id, version, message_id, session = self._dispatched_task()
        result = self.call("fbflow_report_work", {
            "expected_version": version,
            "payload": {"task_id": task["id"], "work_id": work_id},
            "message_id": message_id},
            session=session)
        self.assertFalse(result["ok"], "引擎把 payload 裡的 task_id 提升上來了")
        self.assertEqual(result["code"], mcp_server.CODE_CONTENT_MISSING)

    def test_missing_task_id_reports_the_correct_values(self):
        """**缺 task_id（塞在 payload 裡）→ 訊息要給正確值**。"""
        task, work_id, version, message_id, session = self._dispatched_task()
        result = self.call("fbflow_report_work", {
            "expected_version": version,
            "payload": {"task_id": task["id"], "work_id": work_id},
            "message_id": message_id},
            session=session)
        self.assertFalse(result["ok"])
        self.assertEqual(result["code"], mcp_server.CODE_CONTENT_MISSING)
        message = result["message"]
        # **它要知道自己的 task_id 送到哪裡去了**。
        self.assertIn("最上層參數", message,
                      "訊息沒有講『要放在最上層參數』→ 模型不知道要去哪裡改")
        # **它要知道這張單的正確值是什麼**。
        self.assertIn(task["id"], message,
                      "訊息沒有給正確的 task_id → 模型只能猜")
        self.assertIn(work_id, message, "訊息沒有給正確的 work_id")
        self.assertIn(message_id, message, "訊息沒有給正確的 message_id")

    def test_missing_message_id_reports_the_correct_value(self):
        """**message_id 漏了 → 也給正確值**（PLANNER 還會自己加尾巴）。"""
        task, work_id, version, message_id, session = self._dispatched_task()
        result = self.call("fbflow_report_work", {
            "task_id": task["id"], "work_id": work_id,
            "expected_version": version, "payload": {}},
            session=session)
        self.assertFalse(result["ok"])
        self.assertEqual(result["code"], mcp_server.CODE_CONTENT_MISSING)
        self.assertIn(message_id, result["message"])

    def test_correct_values_are_taken_from_the_dispatch_prompt(self):
        """**正確值必須是引擎實際派出去的那一棒的值**（不是猜的）。"""
        task, work_id, version, message_id, session = self._dispatched_task()
        result = self.call("fbflow_report_work", {
            "expected_version": version, "payload": {},
            "message_id": message_id},
            session=session)
        self.assertFalse(result["ok"])
        correct = result["details"]["correct"]
        self.assertEqual(correct["task_id"], task["id"])
        self.assertEqual(correct["work_id"], work_id)
        self.assertEqual(correct["message_id"], message_id)
        self.assertEqual(correct["expected_version"], str(version))

    def test_issue_report_also_gets_the_hint(self):
        """**ISSUE 的交件也一樣**（同一個病根）。

        **而且不得叫模型去補這個工具根本不接受的欄位**
        （`fbflow_report_issue` 沒有 `work_id`，有 `issue_id`）——
        叫錯欄位等於給它一個改不掉的退件理由。
        """
        work_id = self.make_work()
        issue_id = self.coordinator.create_issue(
            work_id, PLANNER, "PLANNER", "manual",
            "問題", "某處", "試過 A", "有影響", "該怎麼辦", "解決")
        # **直接造一棒 ISSUE 交件**（實務上 `handling` 那棒才是要交件的）。
        task_id = "T-900001"
        with store.tx(self.conn):
            self.conn.execute(
                "INSERT INTO tasks(id, work_id, issue_id, milestone_id, stage,"
                " assigned_session, assigned_role, status, created_at, updated_at)"
                " VALUES (?,NULL,?,NULL,'handling',?,'PLANNER','open',?,?)",
                (task_id, issue_id, PLANNER, store.now(), store.now()))
            self.conn.execute(
                "INSERT INTO outbox(task_id, kind, recipient_session,"
                " recipient_role, target_id, payload, status, attempts,"
                " created_at, updated_at)"
                " VALUES (?,'dispatch',?,'PLANNER',?,?,'queued',0,?,?)",
                (task_id, PLANNER, issue_id,
                 "【FBF ENGINE ISSUE 派工】\n"
                 "task_id: %s\nissue_id: %s\nexpected_version: 1\n"
                 "message_id: msg-issue-1\n" % (task_id, issue_id),
                 store.now(), store.now()))
        result = self.call("fbflow_report_issue", {
            "expected_version": 1, "payload": {}, "message_id": "msg-issue-1"},
            session=PLANNER)
        self.assertFalse(result["ok"])
        self.assertEqual(result["code"], mcp_server.CODE_CONTENT_MISSING)
        self.assertIn("最上層參數", result["message"])
        # **不得叫它去補 `work_id`**（這個工具沒有這個欄位）。
        self.assertNotIn("work_id", result["message"],
                         "叫模型去補這個工具根本不接受的欄位")
        self.assertIn(issue_id, result["message"],
                      "ISSUE 的正確 issue_id 沒有給出來")


class TestCapacityExpiredIsNotAnswered(unittest.TestCase):
    """**過期 ≠ 有人回覆過**（產能諮詢的兩種訊息要分開）。

    live 實測（2026-12-04 23:55）：PLANNER 用 `fbflow_report_capacity`
    回報人的答案（keep_as_is），引擎卻回「這張產能諮詢已經有人回覆過了」
    ——但**根本沒有人回覆過**，那張 advisory 是 `expired`（兩小時沒人理）。
    → PLANNER 因此誤判「這筆結掉了」，**人的決定沒有留下任何紀錄**。
    """

    def test_expired_advisory_says_expired_not_answered(self):
        from tests.test_capacity_advisory import CapacityHarness

        class H(CapacityHarness):
            pass

        harness = H("run")
        harness.setUp()
        try:
            harness._blocked_chain()
            harness.coordinator.tick()
            advisory = harness._advisories("pending")[0]
            task_id = advisory["task_id"]
            old = "2026-12-04T00:00:00"
            with store.tx(harness.conn):
                harness.conn.execute(
                    "UPDATE capacity_advisories SET created_at=? WHERE id=?",
                    (old, advisory["id"]))
                harness.conn.execute(
                    "UPDATE tasks SET created_at=?, updated_at=? WHERE id=?",
                    (old, old, task_id))
            harness.coordinator.tick()
            self.assertEqual(harness._advisories("expired")[0]["id"],
                             advisory["id"])
            with self.assertRaises(ValueError) as caught:
                harness.coordinator.report_capacity(task_id, "ses_planner",
                                                    "keep_as_is")
            message = str(caught.exception)
            self.assertIn("過期", message,
                          "過期的單子被說成『有人回覆過』了")
            self.assertNotIn("有人回覆過了", message,
                             "過期不該講成『有人回覆過』")
        finally:
            harness.tearDown()

    def test_answered_advisory_says_answered(self):
        """**真的有人回覆過 → 就該這樣講**（兩種訊息確實分開）。"""
        from tests.test_capacity_advisory import CapacityHarness

        class H(CapacityHarness):
            pass

        harness = H("run")
        harness.setUp()
        try:
            harness._blocked_chain()
            harness.coordinator.tick()
            task_id = harness._capacity_task()["id"]
            harness.coordinator.report_capacity(task_id, "ses_planner",
                                                "keep_as_is")
            with self.assertRaises(ValueError) as caught:
                harness.coordinator.report_capacity(task_id, "ses_planner",
                                                    "keep_as_is")
            message = str(caught.exception)
            self.assertIn("有人回覆過", message)
            self.assertNotIn("過期", message)
        finally:
            harness.tearDown()


class TestStuckFloorUsesLatestTimestamp(unittest.TestCase):
    """**巡檢的「停滯起算點」要取最新值**（不是最舊值）。

    live 實測（PRJ-M3MRFT）：W-006 在 21:59 交過件（last_sub）、
    07:51 才被重新派棒（updated_at）→ 舊版 `or` 取的是**第一個非空**
    ＝**最舊**的那個 → 報「停在 adjudicate 已 **597 分鐘**沒有任何提交」，
    真相是那一棒**才剛派出去 4 分鐘**。
    """

    def test_floor_is_the_latest_of_last_sub_and_updated_at(self):
        from tests.test_fbf_engine import Harness

        class H(Harness):
            pass

        harness = H("run")
        harness.setUp()
        try:
            work_id = harness.make_work()
            harness.coordinator.tick()
            # 假造：很久以前交過件，最近才被重新派棒。
            with store.tx(harness.conn):
                harness.conn.execute(
                    "INSERT INTO submissions(id, task_id, work_id, expected_version,"
                    " session_id, stage, payload, message_id, status, gaps,"
                    " created_at, updated_at)"
                    " VALUES ('S-999999', (SELECT id FROM tasks WHERE work_id=?"
                    " ORDER BY id DESC LIMIT 1), ?, 1, 'ses_worker', 'design',"
                    " '{}', 'msg-old', 'applied', '[]', ?, ?)",
                    (work_id, work_id, "2026-11-01T00:00:00",
                     "2026-11-01T00:00:00"))
                harness.conn.execute(
                    "UPDATE works SET updated_at = ? WHERE id = ?",
                    (store.now(), work_id))
            problems = [p for p in harness.coordinator.health_check()
                        if p["code"] == "stuck" and p["id"] == work_id]
            self.assertEqual(problems, [],
                             "剛被重新派出去的單被報成『停滯很久』")
        finally:
            harness.tearDown()



class TestHandoffRejectionNamesMissingFields(unittest.TestCase):
    """**交接檔缺欄時，退件訊息要講「缺哪幾欄」**（2026-12-05）。

    **病根（live 實測，PRJ-M3MRFT）**：PLANNER 連續三筆 `fbflow_report_work`
    都被退件，缺口代碼都是 `handoff.missing`——但它**每次都交了三年的 handoff**，
    只是**每次都少 `SUBAGENTS RUNNING` 一欄**。

    **舊訊息為什麼救不了它**：`explain_form()` 只在 handoff **整份沒交**時
    才產生細節；交了一半 → 守衛照樣判 `handoff.missing`，
    但**細節是空的** → 角色只看到一句「缺 handoff（交接檔八欄）」，
    **不知道缺的是哪一欄** → 補了三輪都補不到那一欄 → 整張單停擺。

    → 現在細節要**把缺的那幾欄名字講出來**。
    """

    def _handoff(self, **overrides):
        base = {field: "none" for field in workflow.HANDOFF_FIELDS}
        base.update(overrides)
        return base

    def test_missing_handoff_field_is_named_in_the_detail(self):
        payload = {"action": "close", "close_reason": "完成",
                   "handoff": self._handoff()}
        del payload["handoff"]["SUBAGENTS RUNNING"]
        details = workflow.explain_form(workflow.ADJUDICATE, payload)
        handoff_items = [d for d in details
                         if d.get("code") == workflow.GAP_HANDOFF_MISSING]
        self.assertEqual(len(handoff_items), 1,
                         "沒有產生 handoff 的退件細節 → 角色不知道缺哪一欄")
        problem = handoff_items[0]["problem"]
        self.assertIn("SUBAGENTS RUNNING", problem,
                      "退件細節沒有指名缺哪一欄 → 角色改不對")
        self.assertIn("none", problem,
                      "退件細節要說明『沒有內容的欄位寫 none 也算有』")

    def test_all_eight_fields_present_has_no_handoff_detail(self):
        payload = {"action": "close", "close_reason": "完成",
                   "handoff": self._handoff()}
        details = workflow.explain_form(workflow.ADJUDICATE, payload)
        self.assertEqual([d for d in details
                          if d.get("code") == workflow.GAP_HANDOFF_MISSING], [],
                         "八欄都齊了卻還被說缺 handoff")

    def test_whole_handoff_missing_still_says_so(self):
        payload = {"action": "close", "close_reason": "完成"}
        details = workflow.explain_form(workflow.ADJUDICATE, payload)
        handoff_items = [d for d in details
                         if d.get("code") == workflow.GAP_HANDOFF_MISSING]
        self.assertEqual(len(handoff_items), 1)
        self.assertIn("沒有交接檔", handoff_items[0]["problem"])

    def test_partial_handoff_is_still_rejected_by_the_guard(self):
        """**不放寬守衛**：缺一欄照樣退件（這題只改訊息，不改判定）。"""
        from tests.test_fbf_engine import Harness

        class H(Harness):
            pass

        harness = H("run")
        harness.setUp()
        try:
            payload = {"action": "close", "close_reason": "完成",
                       "handoff": self._handoff()}
            del payload["handoff"]["SUBAGENTS RUNNING"]
            gaps, _data = workflow.check_stage(
                harness.conn,
                {"id": "W-001", "state": workflow.ADJUDICATE, "version": 1},
                workflow.ADJUDICATE, payload)
            self.assertIn(workflow.GAP_HANDOFF_MISSING, gaps,
                          "缺一欄的交接檔竟然通過守衛了")
        finally:
            harness.tearDown()



if __name__ == "__main__":
    unittest.main()
