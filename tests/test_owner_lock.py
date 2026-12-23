"""**歸屬鎖：同一張單、同一棒，重派要回到原席位**（2026-12-14 DEC-032）。

**病根**：引擎的派工防線只有「席位閒不閒」（`_seat_is_free`），
沒有「這張單現在歸誰」這層 → 前一席做到一半被收掉（逾時），
引擎把同一張單**原封不動**派給另一席 → 另一席**從頭再做一遍**。

live 實測（2026-12-13～14）：W-030 一張單兩天內被 W1／W2 接力施工 6 次以上，
每次都留下被接受的交件。

**這份檔守四件事**：

1. **同棒重派回原席位**：逾時重派、退件重派都回到上一棒做的那個席位。
2. **原席位還在但忙 → 等它**，不派給別人（那正是重複開工的成因）。
3. **原席位已經不在 → 鎖失效**，照一般規則改派（人換了，不算重複開工）。
4. **安全閥**：同一張單連續被逾時收掉 3 次 → 不再自動重派，標待人裁決
   （沒有這個閥，歸屬鎖會讓壞掉的 session 一直吃自己派給自己的單）。

**跨棒不鎖**：正常流程推進（build → verify → adjudicate）本來就要換角色換人，
歸屬鎖只管「同一個 stage 的重派」。
"""
from __future__ import annotations

import os
import sys
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from fbf_engine import engine, hostact, store, workflow  # noqa: E402
from tests.test_fbf_engine import Harness  # noqa: E402


class OwnerLockHarness(Harness):
    """多給一個席位，讓「鎖生效」與「靠排序挑中」可以分辨。"""

    def setUp(self):
        super().setUp()
        # 第二個 WORKER 席位的 session id **字典序較小**：
        # 若沒有歸屬鎖，`_pick_free_session` 會挑中它 → 兩種情況結果不同，
        # 測試才真的在測歸屬鎖，而不是碰巧挑對人。
        self.add_seat("WORKER", "W2", "aaa_worker2")
        self.add_seat("THINKER", "T2", "aaa_thinker2")

    def add_seat(self, role, short_name, session_id):
        with store.tx(self.conn):
            self.conn.execute(
                "INSERT INTO roles(role, short_name, session_id, agent, status,"
                " project_code, workdir, created_at) VALUES (?,?,?,?, 'active','','',?)",
                (role, short_name, session_id, "opencode", store.now()))

    # ------------------------------------------------------------ 準備

    def make_building_work(self, owner="ses_worker", work_id="W-001"):
        """造一張**已經在施工中**的工單（stage=build），並給它一棒歷史 task。"""
        work_id = self.make_work(work_id)
        with store.tx(self.conn):
            self.conn.execute(
                "UPDATE works SET state = ?, assigned_session = ?, assigned_role = 'WORKER',"
                " awaiting_human = 0, awaiting_reason = NULL, version = version + 1,"
                " updated_at = ? WHERE id = ?",
                (workflow.BUILD, owner, store.now(), work_id))
            self.conn.execute(
                "INSERT INTO tasks(id, work_id, issue_id, stage, assigned_session,"
                " assigned_role, status, created_at, updated_at)"
                " VALUES ('T-900001', ?, NULL, ?, ?, 'WORKER', 'open', ?, ?)",
                (work_id, workflow.BUILD, owner, store.now(), store.now()))
        return work_id

    def cancel_open_task(self, work_id):
        with store.tx(self.conn):
            self.conn.execute(
                "UPDATE tasks SET status = 'cancelled', updated_at = ?"
                " WHERE work_id = ? AND status = 'open'", (store.now(), work_id))

    def open_task(self, work_id):
        return self.conn.execute(
            "SELECT * FROM tasks WHERE work_id = ? AND status = 'open'"
            " ORDER BY created_at DESC LIMIT 1", (work_id,)).fetchone()

    def journal_ops(self, prefix):
        return [r["op"] for r in self.conn.execute(
            "SELECT op FROM journal WHERE op LIKE ? ORDER BY seq", (prefix + "%",))]

    def task_of(self, task_id):
        return self.conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()

    # ------------------------------------------------------------ 動作

    def redispatch(self, work_id, stage=None):
        """**重派這一棒**（引擎內部同一條路徑：逾時重派／退件重派）。"""
        stage = stage or workflow.BUILD
        self.cancel_open_task(work_id)
        with store.tx(self.conn):
            return self.coordinator._create_task_for_state(
                work_id, stage, self.conn, bump=False, note="重派測試")


class TestOwnerLockKeepsTheSameSeat(OwnerLockHarness):
    """**同一棒重派 → 回到原席位。**"""

    def test_redispatch_goes_back_to_the_previous_worker(self):
        """原席位 W1 做到一半被收掉 → 重派**還是 W1**，不是另一席 W2。"""
        work_id = self.make_building_work(owner="ses_worker")
        task_id = self.redispatch(work_id)
        self.assertIsNotNone(task_id, "重派不該派不出去")
        self.assertEqual(self.task_of(task_id)["assigned_session"], "ses_worker",
                         "重派沒有回到原席位 → 換人重做（DEC-032 的病）")

    def test_the_other_worker_would_have_been_picked_without_the_lock(self):
        """**對照組**：沒有歸屬鎖時，另一席會被挑中 → 證明上面的斷言有效。"""
        work_id = self.make_building_work(owner="ses_worker")
        self.cancel_open_task(work_id)
        with store.tx(self.conn):
            task_id = self.coordinator._create_task_for_state(
                work_id, workflow.BUILD, self.conn, bump=False, note="")
        # 歸屬鎖生效 → 一定是原席位
        self.assertEqual(self.task_of(task_id)["assigned_session"], "ses_worker")
        # 而另一席（字典序較小、負載較輕）在沒有鎖時**會**被挑中
        candidates = self.coordinator._seat_candidates("WORKER")
        self.assertEqual(candidates[0]["session_id"], "aaa_worker2",
                         "對照組失效：另一席本來就會被挑中，這個測試證明不了歸屬鎖")

    def test_the_decision_is_written_to_journal(self):
        """**歸屬鎖的決定要留得下來**（journal 是唯一不被覆蓋的紀錄）。"""
        work_id = self.make_building_work(owner="ses_worker")
        self.redispatch(work_id)
        self.assertIn("dispatch.owner_kept", self.journal_ops("dispatch.owner"))


class TestOwnerLockWaitsInsteadOfDuplicating(OwnerLockHarness):
    """**原席位還在但忙 → 等它，不派給別人。**"""

    def test_it_does_not_dispatch_to_another_worker(self):
        work_id = self.make_building_work(owner="ses_worker")
        # 原席位手上還有別的開著單 → 它現在忙
        with store.tx(self.conn):
            self.conn.execute(
                "INSERT INTO tasks(id, work_id, issue_id, stage, assigned_session,"
                " assigned_role, status, created_at, updated_at)"
                " VALUES ('T-900002', NULL, NULL, ?, 'ses_worker', 'WORKER', 'open', ?, ?)",
                (workflow.BUILD, store.now(), store.now()))
        task_id = self.redispatch(work_id)
        self.assertIsNone(task_id, "原席位忙著就不該派出去")
        others = self.conn.execute(
            "SELECT COUNT(*) AS n FROM tasks WHERE assigned_session = 'aaa_worker2'"
        ).fetchone()["n"]
        self.assertEqual(others, 0, "派給了另一個席位 → 兩席接力重做")

    def test_the_lock_is_written_to_journal_only_once(self):
        """同一個 (單, 棒) 的鎖只記一次 → journal 不會被洗爆。"""
        work_id = self.make_building_work(owner="ses_worker")
        with store.tx(self.conn):
            self.conn.execute(
                "INSERT INTO tasks(id, work_id, issue_id, stage, assigned_session,"
                " assigned_role, status, created_at, updated_at)"
                " VALUES ('T-900002', NULL, NULL, ?, 'ses_worker', 'WORKER', 'open', ?, ?)",
                (workflow.BUILD, store.now(), store.now()))
        self.redispatch(work_id)
        self.redispatch(work_id)
        self.redispatch(work_id)
        locked = self.journal_ops("dispatch.owner_locked")
        self.assertEqual(len(locked), 1, "歸屬鎖的 journal 應該只記一次，卻記了 %d 次"
                         % len(locked))


class TestOwnerLockReleasesWhenTheSeatIsGone(OwnerLockHarness):
    """**原席位已經不在 → 鎖失效，照一般規則改派。**"""

    def test_it_dispatches_to_another_worker(self):
        work_id = self.make_building_work(owner="ses_worker")
        with store.tx(self.conn):
            self.conn.execute(
                "UPDATE roles SET status = 'inactive' WHERE session_id = 'ses_worker'")
        task_id = self.redispatch(work_id)
        self.assertIsNotNone(task_id, "原席位不在了應該改派別人，不是卡住")
        self.assertEqual(self.task_of(task_id)["assigned_session"], "aaa_worker2")

    def test_the_release_is_written_to_journal(self):
        work_id = self.make_building_work(owner="ses_worker")
        with store.tx(self.conn):
            self.conn.execute(
                "UPDATE roles SET status = 'inactive' WHERE session_id = 'ses_worker'")
        self.redispatch(work_id)
        self.assertIn("dispatch.owner_released", self.journal_ops("dispatch.owner"))


class TestOwnerLockDoesNotCrossStages(OwnerLockHarness):
    """**跨棒不鎖**：正常流程推進本來就要換角色換人。"""

    def test_a_new_stage_is_not_held_by_the_previous_stage_owner(self):
        """歷史那一棒是 `verify`（PLANNER 的活）→ 派 `build`（WORKER 的活）
        不能因為「這張單以前有人接過」就鎖住。"""
        work_id = self.make_building_work(owner="ses_worker")
        with store.tx(self.conn):
            self.conn.execute(
                "UPDATE tasks SET stage = ?, assigned_role = 'PLANNER'"
                " WHERE work_id = ?", (workflow.VERIFY, work_id))
        task_id = self.redispatch(work_id, stage=workflow.BUILD)
        self.assertIsNotNone(task_id, "跨棒不該被鎖住")
        self.assertEqual(self.task_of(task_id)["assigned_role"], "WORKER")
        self.assertNotIn("dispatch.owner_kept", self.journal_ops("dispatch.owner"))


class TestStalledSafetyValve(OwnerLockHarness):
    """**安全閥**：連續被逾時收掉達上限 → 標待人裁決，不再自動重派。"""

    def _age_task(self, work_id):
        """把這一棒弄得很舊 + 宿主說它閒置很久 → 觸發逾時收掉。"""
        with store.tx(self.conn):
            self.conn.execute(
                "UPDATE tasks SET created_at = '2026-12-01T00:00:00' WHERE work_id = ?"
                " AND status = 'open'", (work_id,))

    def test_after_three_stalls_the_work_waits_for_a_human(self):
        work_id = self.make_building_work(owner="ses_worker")
        report = {"errors": [], "dispatched": []}
        for _ in range(engine.STALLED_REDISPATCH_LIMIT):
            self._age_task(work_id)
            self._set_host_state(hostact.STATE_IDLE, at=time.time() - 7200)
            self.coordinator._expire_stalled_tasks(report)
        row = self.conn.execute(
            "SELECT awaiting_human, awaiting_reason FROM works WHERE id = ?",
            (work_id,)).fetchone()
        self.assertEqual(int(row["awaiting_human"]), 1,
                         "連續逾時 %d 次還在自動重派 → 單子會原地打轉"
                         % engine.STALLED_REDISPATCH_LIMIT)
        self.assertEqual(row["awaiting_reason"], "stalled_limit")

    def test_it_stops_dispatching_after_the_limit(self):
        """達上限之後**不再自動重派**（沒有開著的 task）。"""
        work_id = self.make_building_work(owner="ses_worker")
        report = {"errors": [], "dispatched": []}
        for _ in range(engine.STALLED_REDISPATCH_LIMIT):
            self._age_task(work_id)
            self._set_host_state(hostact.STATE_IDLE, at=time.time() - 7200)
            self.coordinator._expire_stalled_tasks(report)
        self.assertIsNone(self.open_task(work_id), "達上限後還在自動重派")

    def test_a_rejected_submission_also_counts_as_a_response(self):
        """被退件**也是回應**（它有在做事，只是做得不對）→ 不該算進「一直不交件」的計數。"""
        work_id = self.make_building_work(owner="ses_worker")
        self.coordinator._bump_stall_streak("work", work_id)
        with store.tx(self.conn):
            self.conn.execute(
                "INSERT INTO submissions(id, task_id, work_id, issue_id,"
                " expected_version, session_id, stage, payload, status, gaps,"
                " created_at, updated_at)"
                " VALUES ('S-900001','T-900001',?,NULL,1,'ses_worker','build','{}',"
                "'pending','[]',?,?)",
                (work_id, store.now(), store.now()))
        self.coordinator._mark_submission("S-900001", engine.SUB_REJECTED,
                                          ["work.missing"])
        self.assertEqual(self.coordinator._stall_streak("work", work_id), 0)

    def test_a_human_release_gives_a_fresh_chance(self):
        """人工放行 → 逾時連續計數歸零（放行完不會馬上又被同一個門檻絆住）。"""
        work_id = self.make_building_work(owner="ses_worker")
        self.coordinator._bump_stall_streak("work", work_id)
        with store.tx(self.conn):
            self.conn.execute(
                "UPDATE works SET awaiting_human = 1, awaiting_reason = 'stalled_limit'"
                " WHERE id = ?", (work_id,))
        result = self.coordinator.awaiting_resolve(work_id, "grant_more", "人看過了")
        self.assertTrue(result.get("ok"), "放行失敗：%s" % result)
        self.assertEqual(self.coordinator._stall_streak("work", work_id), 0)


class TestOwnerLockForIssues(OwnerLockHarness):
    """**ISSUE 也一樣**：同一棒重派回原席位。"""

    def test_issue_redispatch_goes_back_to_the_previous_thinker(self):
        """先讓另一個 THINKER 席位有負載 → 第一次 designing 棒派給 `ses_thinker`；
        再把那個負載卸掉 → **沒有歸屬鎖的話**第二次會挑字典序較小的另一席，
        有鎖才會回到 `ses_thinker`。"""
        # 另一席（aaa_thinker2）先背一張未結案工單 → 負載較高 → 第一次不挑它
        other = self.make_work()
        with store.tx(self.conn):
            self.conn.execute(
                "UPDATE works SET assigned_session = 'aaa_thinker2' WHERE id = ?",
                (other,))
        issue_id = self._make_issue()
        first = self.coordinator._create_task_for_issue_state(
            issue_id, workflow.ISSUE_DESIGNING)
        self.assertIsNotNone(first)
        first_session = self.conn.execute(
            "SELECT assigned_session FROM tasks WHERE id = ?", (first,)).fetchone()
        self.assertEqual(first_session["assigned_session"], "ses_thinker",
                         "前提不成立：第一次沒有派給 ses_thinker")

        # 卸掉對方的負載 → 沒有歸屬鎖時第二次會挑它
        with store.tx(self.conn):
            self.conn.execute(
                "UPDATE works SET state = 'closed' WHERE id = ?", (other,))
        # 把 designing 那一棒收掉（模擬逾時）
        with store.tx(self.conn):
            self.conn.execute(
                "UPDATE tasks SET status = 'cancelled', updated_at = ?"
                " WHERE issue_id = ? AND stage = ?",
                (store.now(), issue_id, workflow.ISSUE_DESIGNING))
        task_id = self.coordinator._create_task_for_issue_state(
            issue_id, workflow.ISSUE_DESIGNING)
        self.assertIsNotNone(task_id)
        row = self.conn.execute(
            "SELECT assigned_session FROM tasks WHERE id = ?", (task_id,)).fetchone()
        self.assertEqual(row["assigned_session"], "ses_thinker",
                         "ISSUE 重派沒有回到原席位")

    def _make_issue(self):
        work_id = self.make_work()
        self.detach_mother_work(work_id)
        issue_id = self.coordinator.create_issue(
            work_id, "ses_worker", "WORKER", "work_blocked",
            "卡住", "build", "試過三次", "停工", "怎麼辦", "能重跑一次就過")
        return issue_id


if __name__ == "__main__":
    unittest.main()
