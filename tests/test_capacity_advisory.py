"""**產能諮詢：席位閒著時，引擎要主動敲 PLANNER 的門、讓它去問人**（DEC-025）。

**為什麼要有這一題**（live 實測 2026-12-04 17:56）：

巡檢**早就報了**「席位 PLANNER、THINKER 閒著，但待做的單全都卡在前置工單
沒結案 → 產能白放」——但 **journal 是給事後查的，當下沒有人看見**。
結果：兩個席位各自閒了一個多小時，**沒有任何人問「要不要多開席位」**。

→ 光有「量測」不夠，**要有人去敲門**。

所以這一題驗的是**完整的一條鏈**：

1. 引擎偵測到「席位閒著 + 單子卡在前置依賴」→ **派一棒給 PLANNER**；
2. 那一棒的提示詞**要 PLANNER 去問人**、把四個選項擺出來；
3. PLANNER 用 `fbflow_report_capacity` **把人的答案帶回來**；
4. 引擎**照人的答案做事**（要加席位 → 真的建出空席位）。

**同時守住兩條紅線**：
- **session 拿不到開席位的權力**（只能回報，不能自己開門）——跟 DEC-023 同一形狀；
- **不要洗版**：人只該收到一個問題；回覆過的短期內不重問。
"""
from __future__ import annotations

import json
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from fbf_engine import engine, prompts, store  # noqa: E402
from tests.test_fbf_engine import Harness  # noqa: E402


class CapacityHarness(Harness):
    """做出「有席位閒著、待做的單全卡在前置」的現場。"""

    def _blocked_chain(self):
        """W-001 在施工（WORKER 忙）、W-002 等它 → THINKER 與 PLANNER 閒著。"""
        work_id = self.make_work()
        with store.tx(self.conn):
            self.conn.execute(
                "UPDATE works SET state = 'build', assigned_role = 'WORKER',"
                " assigned_session = 'ses_worker', updated_at = ? WHERE id = ?",
                (store.now(), work_id))
            down = self.coordinator.create_work(
                "下游單", "R-001", "內容", [], depends_on=[work_id])
        return work_id, down

    def _advisories(self, status=""):
        sql = "SELECT * FROM capacity_advisories"
        args = []
        if status:
            sql += " WHERE status = ?"
            args.append(status)
        return self.conn.execute(sql + " ORDER BY id", args).fetchall()

    def _capacity_task(self):
        return self.conn.execute(
            "SELECT * FROM tasks WHERE stage = ? AND status = 'open'",
            (engine.workflow.STAGE_CAPACITY,)).fetchone()

    def _outbox_payload(self, task_id):
        row = self.conn.execute(
            "SELECT payload FROM outbox WHERE task_id = ? ORDER BY id DESC LIMIT 1",
            (task_id,)).fetchone()
        return row["payload"] if row else ""


class TestCapacityAdvisoryDispatch(CapacityHarness):
    """**偵測 → 派棒給 PLANNER**。"""

    def test_idle_seats_with_blocked_works_dispatch_an_advisory(self):
        """**席位閒著 + 單子卡住 → 引擎要派一棒出去**（不是只寫 journal）。"""
        _pre, down = self._blocked_chain()
        self.coordinator.tick()
        advisories = self._advisories("pending")
        self.assertEqual(len(advisories), 1,
                         "引擎看到了產能白放，卻沒有去敲任何人的門")
        task = self._capacity_task()
        self.assertIsNotNone(task, "沒有派出產能諮詢那一棒")
        self.assertEqual(task["assigned_role"], "PLANNER",
                         "這棒要派給 PLANNER（它是拆單與排產能的角色）")
        self.assertEqual(task["assigned_session"], "ses_planner")

    def test_advisory_records_the_idle_roles_and_blocked_works(self):
        """**諮詢紀錄要寫清楚「誰閒著、哪些單卡住」**（人要看、要稽核）。"""
        _pre, down = self._blocked_chain()
        self.coordinator.tick()
        advisory = self._advisories("pending")[0]
        self.assertIn("THINKER", json.loads(advisory["idle_roles"]))
        self.assertIn("PLANNER", json.loads(advisory["idle_roles"]))
        self.assertIn(down, json.loads(advisory["blocked_works"]))
        self.assertTrue(advisory["question"].strip(), "諮詢要帶著一個問句")

    def test_the_prompt_asks_planner_to_ask_the_human(self):
        """**提示詞的要點：要 PLANNER 去問人，而且把選項擺出來。**"""
        self._blocked_chain()
        self.coordinator.tick()
        payload = self._outbox_payload(self._capacity_task()["id"])
        self.assertIn("請問人", payload)
        self.assertIn("fbflow_report_capacity", payload,
                      "提示詞要教它怎麼把答案帶回來")
        for option in ("add_seats", "keep_as_is",
                       "open_parallel_work", "relax_dependency"):
            self.assertIn(option, payload,
                          "四個決定都要在提示詞裡列出（人才能選）")

    def test_all_seats_busy_dispatches_nothing(self):
        """**三個席位都在做事 → 沒有產能白放 → 不該去問人。**"""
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
        self.coordinator.tick()
        self.assertEqual(self._advisories(), [],
                         "三個席位都有活幹 → 不該去騷擾人")

    def test_no_blocked_works_dispatches_nothing(self):
        """**沒有卡住的單 → 只是等新單，不是問題 → 不問人。**"""
        self.make_work()
        self.coordinator.tick()
        self.assertEqual(self._advisories(), [],
                         "沒有單卡住就沒有產能白放，不該去問人")

    def test_only_one_advisory_is_pending_at_a_time(self):
        """**同一時間只允許一張待回覆的諮詢**（人只該收到一個問題）。"""
        self._blocked_chain()
        self.coordinator.tick()
        self.coordinator.tick()
        self.coordinator.tick()
        self.assertEqual(len(self._advisories("pending")), 1,
                         "同一個問題被問了好幾次 → 變成騷擾")

    def test_advisory_is_not_reasked_during_the_cooldown(self):
        """**人回覆過 → 短期內不重問**（人說了不要就不要再吵）。"""
        self._blocked_chain()
        self.coordinator.tick()
        task = self._capacity_task()
        self.coordinator.report_capacity(task["id"], "ses_planner",
                                         "keep_as_is", "產能夠用，不用加")
        with store.tx(self.conn):
            self.conn.execute("UPDATE tasks SET status='cancelled' WHERE id=?",
                              (task["id"],))
        self.coordinator.tick()
        self.coordinator.tick()
        self.assertEqual(len(self._advisories("pending")), 0,
                         "冷卻期內又去問同一個問題")

    def test_advisory_is_written_to_the_journal(self):
        """**諮詢要寫進正本**（journal 是給事後查的）。"""
        self._blocked_chain()
        self.coordinator.tick()
        count = self.conn.execute(
            "SELECT COUNT(*) AS n FROM journal WHERE op = 'capacity.advisory'"
        ).fetchone()["n"]
        self.assertEqual(count, 1)

    def test_unanswered_advisory_expires_instead_of_being_stuck_forever(self):
        """**沒人回覆的諮詢要自己過期**（2026-12-04）。

        **為什麼**：有一張 pending 的諮詢，引擎就不會再問第二次 →
        這張沒人管的諮詢會**永久擋住**那個產能問題。
        而且諮詢棒是「敲門」，不會用 `fbflow_report_work` 交件 →
        在逾時回收那條路徑上它必然看起來像「不回應」→ **不能靠那條路徑收它**。
        """
        self._blocked_chain()
        self.coordinator.tick()
        advisory = self._advisories("pending")[0]
        task_id = advisory["task_id"]
        # **假造時間**：把諮詢的建立時間推到過期窗口之前。
        old = "2026-12-04T00:00:00"
        with store.tx(self.conn):
            self.conn.execute(
                "UPDATE capacity_advisories SET created_at=? WHERE id=?",
                (old, advisory["id"]))
            self.conn.execute("UPDATE tasks SET created_at=? WHERE id=?",
                              (old, task_id))
        self.coordinator.tick()
        self.assertEqual(self._advisories("expired")[0]["id"], advisory["id"],
                         "沒人回覆的諮詢沒有過期 → 它會永久擋住再問一次")
        row = self.conn.execute("SELECT status FROM tasks WHERE id=?",
                                 (task_id,)).fetchone()
        self.assertEqual(row["status"], "cancelled",
                         "過期的諮詢棒要收掉（它不會有人交件）")

    def test_expired_advisory_does_not_block_a_new_one(self):
        """**過期之後，引擎可以再問一次**（冷卻期過了的話）。"""
        self._blocked_chain()
        self.coordinator.tick()
        advisory = self._advisories("pending")[0]
        old = "2026-12-04T00:00:00"
        with store.tx(self.conn):
            self.conn.execute(
                "UPDATE capacity_advisories SET created_at=?, decided_at=? WHERE id=?",
                (old, old, advisory["id"]))
            self.conn.execute(
                "UPDATE tasks SET created_at=?, updated_at=? WHERE id=?",
                (old, old, advisory["task_id"]))
        self.coordinator.tick()
        self.coordinator.tick()
        self.assertGreaterEqual(len(self._advisories()), 2,
                                "諮詢過期之後，引擎沒有再問一次 → 問題永遠卡住")

    def test_capacity_task_is_not_stalled_expired_as_a_work_baton(self):
        """**諮詢棒不得被「逾時收掉重派」那條路徑收掉**。

        那一條路徑是給「角色要交的活」用的；諮詢棒不是活
        （它不會用 `fbflow_report_work` 交件）→ 在那條路徑上必然看起來像失聯。
        """
        self._blocked_chain()
        self.coordinator.tick()
        task = self._capacity_task()
        self.assertIsNotNone(task, "諮詢棒被逾時回收收掉了")
        self.assertEqual(task["status"], "open")


class TestCapacityDecision(CapacityHarness):
    """**PLANNER 回報人的答案 → 引擎照做**。"""

    def _ask_and_answer(self, decision, note=""):
        self._blocked_chain()
        self.coordinator.tick()
        task = self._capacity_task()
        return self.coordinator.report_capacity(task["id"], "ses_planner",
                                                 decision, note)

    def test_add_seats_creates_an_empty_seat(self):
        """**人說要加席位 → 引擎真的建出來**（而且是空的，沒綁任何 session）。"""
        result = self._ask_and_answer("add_seats", "WORKER ×1")
        self.assertEqual(result["created_seats"], ["WORKER/W2"])
        row = self.conn.execute(
            "SELECT session_id FROM roles WHERE role='WORKER' AND short_name='W2'"
        ).fetchone()
        self.assertIsNotNone(row, "沒有建出 W2 席位")
        self.assertIn(row["session_id"], (None, ""),
                      "新席位必須是空的：要有人認領才會開工")

    def test_add_seats_parses_role_and_count(self):
        """**note 裡的角色與數量要讀得出來**（人寫「WORKER ×2」就要開兩個）。"""
        result = self._ask_and_answer("add_seats", "加兩個 WORKER 席位")
        self.assertEqual(result["created_seats"], ["WORKER/W2", "WORKER/W3"])

    def test_add_seats_without_a_role_is_refused(self):
        """**說不清要加什麼 → 擋下並說清楚**（不要猜著開）。"""
        with self.assertRaises(ValueError):
            self._ask_and_answer("add_seats", "就多開一點")

    def test_a_refused_answer_does_not_consume_the_advisory(self):
        """**回覆被擋下時，這次諮詢機會要留著**（2026-12-04）。

        **為什麼**：諮詢是**一次性的機會**——回覆完就 answered，
        引擎要等冷卻期才會再問一次。
        如果先標成 answered 才發現 note 寫不清 → **人明明答了，引擎卻當成沒答**
        → 這個產能問題又被擱置 30 分鐘。
        """
        self._blocked_chain()
        self.coordinator.tick()
        task = self._capacity_task()
        with self.assertRaises(ValueError):
            self.coordinator.report_capacity(task["id"], "ses_planner",
                                             "add_seats", "就多開一點")
        self.assertEqual(len(self._advisories("pending")), 1,
                         "回覆被擋下，諮詢卻被消耗掉了 → 人答了等於沒答")
        # **問清楚再回一次就應該成**。
        result = self.coordinator.report_capacity(task["id"], "ses_planner",
                                                  "add_seats", "WORKER ×1")
        self.assertEqual(result["created_seats"], ["WORKER/W2"])

    def test_keep_as_is_creates_no_seat(self):
        """**人說照現況 → 什麼都不動**（這是最常見的答案）。"""
        result = self._ask_and_answer("keep_as_is", "產能夠用")
        self.assertEqual(result["created_seats"], [])
        count = self.conn.execute(
            "SELECT COUNT(*) AS n FROM roles WHERE short_name='W2'").fetchone()["n"]
        self.assertEqual(count, 0)

    def test_unknown_decision_is_refused(self):
        """**不在允許清單裡的決定 → 拒**（不要讓 session 自己解讀自由文字）。"""
        with self.assertRaises(ValueError):
            self._ask_and_answer("whatever", "隨便")

    def test_decision_closes_the_advisory_and_the_task(self):
        """**回覆完就收掉**（同一個問題不會被問第二次）。"""
        self._blocked_chain()
        self.coordinator.tick()
        task = self._capacity_task()
        self.coordinator.report_capacity(task["id"], "ses_planner",
                                         "keep_as_is", "不用加")
        advisory = self._advisories("answered")[0]
        self.assertEqual(advisory["decision"], "keep_as_is")
        self.assertIn("不用加", advisory["decision_note"],
                      "要留下人的原話（稽核用）")
        row = self.conn.execute("SELECT status FROM tasks WHERE id=?",
                                 (task["id"],)).fetchone()
        self.assertEqual(row["status"], "done")

    def test_decision_is_written_to_the_journal(self):
        """**決定要寫進正本**。"""
        self._ask_and_answer("keep_as_is", "不用加")
        count = self.conn.execute(
            "SELECT COUNT(*) AS n FROM journal WHERE op = 'capacity.decision'"
        ).fetchone()["n"]
        self.assertEqual(count, 1)

    def test_another_session_cannot_answer_someone_elses_advisory(self):
        """**別的 session 不能代答**（這一棒是派給 PLANNER 的）。"""
        self._blocked_chain()
        self.coordinator.tick()
        task = self._capacity_task()
        with self.assertRaises(ValueError):
            self.coordinator.report_capacity(task["id"], "ses_worker",
                                             "keep_as_is", "我替他決定")

    def test_answering_twice_is_refused(self):
        """**同一張諮詢不能回兩次**（第一次就定案了）。"""
        self._blocked_chain()
        self.coordinator.tick()
        task = self._capacity_task()
        self.coordinator.report_capacity(task["id"], "ses_planner",
                                         "keep_as_is", "不用加")
        with self.assertRaises(ValueError):
            self.coordinator.report_capacity(task["id"], "ses_planner",
                                             "add_seats", "WORKER ×1")


class TestCapacityToolSurface(CapacityHarness):
    """**MCP 那一面**（PLANNER 拿得到工具、而且拿不到開席位的權力）。"""

    def test_tool_exists_and_is_planner_only(self):
        """**工具要存在、而且只開放給 PLANNER**（它是「回報」，不是「開門」）。"""
        from fbf_engine import mcp_server
        tool = next(t for t in mcp_server.TOOLS
                    if t["name"] == "fbflow_report_capacity")
        self.assertEqual(tool["for_roles"], ["PLANNER"])
        self.assertIn("decision", tool["required"])
        self.assertIn("note", tool["allowed"],
                      "要能帶上人的原話（稽核用）")

    def test_no_tool_can_open_a_seat_without_a_human_answer(self):
        """**session 手上沒有任何「直接開席位」的 MCP 工具**。"""
        from fbf_engine import mcp_server
        names = [t["name"] for t in mcp_server.TOOLS]
        for forbidden in ("fbflow_add_seat", "fbflow_open_seat",
                          "fbflow_create_seat", "fbflow_add_role"):
            self.assertNotIn(forbidden, names,
                             "session 拿得到開席位的權力 → 人就沒有決定權了")


class TestCapacityParsing(unittest.TestCase):
    """**從人的話裡讀出「哪個角色、幾個」**。"""

    def test_parses_common_shapes(self):
        cases = [("WORKER ×1", "WORKER", 1),
                 ("WORKER x2", "WORKER", 2),
                 ("加兩個 WORKER 席位", "WORKER", 2),
                 ("THINKER ×3", "THINKER", 3),
                 ("PLANNER", "PLANNER", 1)]
        for note, role, count in cases:
            got_role, got_count = engine._parse_seat_request(note)
            self.assertEqual((got_role, got_count), (role, count),
                             "讀錯了：%s" % note)

    def test_unreadable_returns_nothing(self):
        """**讀不出來 → 什麼都不猜**（寧可問清楚）。"""
        self.assertEqual(engine._parse_seat_request("多開一點"), ("", 0))
        self.assertEqual(engine._parse_seat_request(""), ("", 0))

    def test_a_work_id_in_the_note_is_not_mistaken_for_a_count(self):
        """**回覆裡夾帶的工單編號不是數量**（2026-12-04）。

        人的回覆常常夾帶別的資訊——例如「使用者說：加一個 WORKER，
        另外 W-001 那張也要看一下」→ **001 不是要加幾個**。
        """
        self.assertEqual(
            engine._parse_seat_request("使用者說：加一個 WORKER，另外 W-001 也要看"),
            ("WORKER", 1))
        self.assertEqual(
            engine._parse_seat_request("WORKER ×2，順便看 CA-003"),
            ("WORKER", 2))


if __name__ == "__main__":
    unittest.main()
