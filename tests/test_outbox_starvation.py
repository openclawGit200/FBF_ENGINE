"""**派工佇列不能被終態死列餓死**（2026-12-01）。

**實測的 bug**（`客戶產品搜尋網站`／`PRJ-8BW3EJ`）：

`outbox` 的撿取條件是 `(next_attempt_at IS NULL OR next_attempt_at <= ?)`，
而 `next_attempt_at = NULL` 在 `failed` 這一欄有兩種意思：

- 「**還排著重試**」→ 應該在退避時間到時被撿起來重送；
- 「**終態**、再也不重試了」→ 遺留派工、收件人已死、重試到上限…都是這一種。

舊的撿取條件把 NULL 一律當成「現在就送」→ **終態的失敗每輪 tick 都被重新撿起**，
重新標一次就 `continue`。而撿取有 `ORDER BY id LIMIT 50` → 那些終態列的 id 小
→ **每一輪 tick 都把 50 個名額占滿** → id 更大的**活派工永遠輪不到**。

實測：56 筆終態死列 → W-009 的 design 派工（outbox 102）在佇列裡躺了
13 分鐘、THINKER 完全沒收到 → 專案整個停住，**而且沒有任何錯誤訊息**
（outbox 只看得到 `queued`，人只會看到「逾時重派」）。

**修法**：`failed` 只有「**排了重試時間**」才該被撿；
`next_attempt_at IS NULL` ＝終態 → 不再撿（重試路徑不受影響）。
"""
from __future__ import annotations

import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from fbf_engine import store  # noqa: E402
from tests.test_fbf_engine import Harness  # noqa: E402

#: 引擎自己寫的終態失敗原因（撿起來會被改成這一串）。
TERMINAL_ERROR = "task 已關閉，遺留派工"


class TestOutboxStarvation(Harness):

    def _flush(self):
        report = {"dispatched": [], "errors": [], "deferred": []}
        self.coordinator._flush_outbox(report)
        return report

    def _seed_dead_task(self):
        """一張**已經關掉**的 task（→ 它的派工是遺留派工，終態）。"""
        with store.tx(self.conn):
            self.conn.execute(
                "INSERT INTO tasks(id, work_id, stage, assigned_session, assigned_role,"
                " status, created_at, updated_at)"
                " VALUES ('T-DEAD','W-001','build','ses_worker','WORKER','done',?,?)",
                (store.now(), store.now()))

    def _seed_terminal_failures(self, count: int, last_error: str = TERMINAL_ERROR):
        """塞 `count` 筆**終態**的舊派工（`failed` ＋ `next_attempt_at = NULL`）。"""
        with store.tx(self.conn):
            for _ in range(count):
                self.conn.execute(
                    "INSERT INTO outbox(task_id, kind, recipient_session, recipient_role,"
                    " target_id, payload, status, attempts, created_at, updated_at,"
                    " next_attempt_at, last_error)"
                    " VALUES ('T-DEAD','dispatch','ses_worker','WORKER','W-001','old',"
                    "'failed',1,?,?,NULL,?)",
                    (store.now(), store.now(), last_error))

    def _seed_open_task(self):
        with store.tx(self.conn):
            self.conn.execute(
                "INSERT INTO tasks(id, work_id, stage, assigned_session, assigned_role,"
                " status, created_at, updated_at)"
                " VALUES ('T-LIVE','W-001','design','ses_thinker','THINKER','open',?,?)",
                (store.now(), store.now()))

    def _seed_live_dispatch(self, status: str = "queued", next_attempt_at=None):
        """一筆**該送**的派工（task 還開著）。"""
        with store.tx(self.conn):
            cur = self.conn.execute(
                "INSERT INTO outbox(task_id, kind, recipient_session, recipient_role,"
                " target_id, payload, status, attempts, created_at, updated_at,"
                " next_attempt_at, last_error)"
                " VALUES ('T-LIVE','dispatch','ses_thinker','THINKER','W-001','go',"
                "?,0,?,?,?,'等待送出')",
                (status, store.now(), store.now(), next_attempt_at))
            return int(cur.lastrowid)

    def _outbox(self, row_id: int):
        return self.conn.execute(
            "SELECT * FROM outbox WHERE id = ?", (row_id,)).fetchone()

    # ---------------------------------------------------------------- 測試

    def test_a_live_dispatch_is_not_starved_by_terminal_failures(self):
        """**終態死列不能把活派工餓死**（這是實測的那個 bug）。"""
        self.make_work()
        self._seed_dead_task()
        self._seed_open_task()
        # 56 筆終態死列的 id 比活派工小 → `ORDER BY id LIMIT 50` 會先把它們撿完。
        self._seed_terminal_failures(56)
        live_id = self._seed_live_dispatch()

        self._flush()

        row = self._outbox(live_id)
        self.assertNotEqual(
            row["status"], "queued",
            "活派工被終態死列餓死了（outbox %s 還是 queued、沒被送出）" % live_id)

    def test_terminal_failures_are_not_picked_up_again(self):
        """**終態的失敗不該被重新撿起**（重新撿只是白寫一次資料）。"""
        self.make_work()
        self._seed_dead_task()
        marker = "終態：收件人已死"
        self._seed_terminal_failures(3, last_error=marker)

        self._flush()

        for row in self.conn.execute(
                "SELECT last_error FROM outbox WHERE last_error = ? OR last_error = ?",
                (marker, TERMINAL_ERROR)).fetchall():
            self.assertEqual(row["last_error"], marker,
                             "終態的失敗被重新撿起並改寫了（→ 每輪 tick 都白做一次功）")

    def test_retryable_failures_are_still_retried(self):
        """**排了重試時間的失敗仍然要重送**（修法不能把重試路徑一起關掉）。"""
        self.make_work()
        self._seed_open_task()
        past = store.now(store.now_epoch() - 60)
        live_id = self._seed_live_dispatch(status="failed", next_attempt_at=past)

        self._flush()

        row = self._outbox(live_id)
        self.assertNotEqual(
            row["status"], "failed",
            "可重試的失敗沒有被重送（outbox %s 還是 failed）" % live_id)


if __name__ == "__main__":
    unittest.main()
