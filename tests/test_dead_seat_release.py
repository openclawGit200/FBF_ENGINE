"""**席位終端消失 → 自動釋放、改派**（2026-12-15 DEC-042）。

## 病根（live 實測 2026-12-15，W-034）

W3 的終端被關掉之後，`roles` 表還記著那個 handle → 席位變成**孤兒席位**：

1. 它名下那一棒 open task 讓派工閘門 `_seat_is_free` 認為它「忙」；
2. 歸屬鎖（DEC-032）看到「歸屬席位還在但忙」→ 判 `owner_busy` →
   那一棒**只等它、不派給別人**；
3. 兩條疊起來 = 那一棒**永遠沒有人做**，也沒有任何錯誤訊息。

實測：W-034 靜靜卡了 2 小時 43 分（08:31 派工 → 11:14 解套），
期間只有一筆 `health.problem`（code=stuck）。

`_rebind_by_title` 只救得回「宿主裡還有同標題 session」的情形；
**終端被整個關掉**時沒有候選 → 死 handle 永遠留在 roles 表裡。

## 這個檔守

1. handle 不在宿主清單、**且名下有 open task** → 自動釋放席位
   （作廢 open task、清掉沒送出的派工）→ 下一趟 tick 改派給還活著的席位。
2. **連續兩趟都不見**才釋放（一次不見是掃描瞬時不完整 → 誤傷）。
3. **閒置但缺席**的席位不動（它不擋任何流程，留著不動最保守）。
4. **不是終端 handle**（MCP session id）→ 不能拿「不在宿主清單裡」當死的證據。
5. 還活著的席位不受影響。

**這個檔不動 `platform` 的全域 stub**（會與其他測試檔互相干擾）：
直接呼叫 `Coordinator._release_dead_seats()`——那正是
`_enroll_host_sessions()` 每趟會呼叫的同一個函式。
"""
from __future__ import annotations

import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from fbf_engine import store, workflow  # noqa: E402
from tests.test_fbf_engine import Harness  # noqa: E402

DEAD_HANDLE = "term_dead_worker"
ALIVE_HANDLE = "ses_alive_worker"


class TestDeadSeatRelease(Harness):
    """終端消失的席位要自己讓位。"""

    # ------------------------------------------------------------ 工具

    def _seat(self, short_name="W1"):
        row = self.conn.execute(
            "SELECT session_id FROM roles WHERE short_name = ?",
            (short_name,)).fetchone()
        return row["session_id"] if row else None

    def _bind(self, short_name, session_id):
        with store.tx(self.conn):
            self.conn.execute(
                "UPDATE roles SET session_id = ? WHERE short_name = ?",
                (session_id, short_name))

    def _add_worker(self, short_name, session_id):
        with store.tx(self.conn):
            self.conn.execute(
                "INSERT INTO roles(role, short_name, session_id, agent, status,"
                " project_code, workdir, created_at)"
                " VALUES ('WORKER', ?, ?, 'opencode', 'active', '', '', ?)",
                (short_name, session_id, store.now()))

    def _to_build(self):
        """把工單推到 build（那一棒是 WORKER 的活）。"""
        self.make_work()
        self.coordinator.tick()
        self.submit(workflow.DESIGN, self.design_payload(), "ses_thinker")
        self.submit(workflow.ACCEPTANCE_DESIGN, self.acceptance_payload(),
                    "ses_planner")
        self.assertEqual(self.state(), workflow.BUILD)

    def _journal_ops(self, op):
        rows = self.conn.execute(
            "SELECT target_id, detail FROM journal WHERE op = ?", (op,)).fetchall()
        return [dict(r) for r in rows]

    def _scan(self, live_handles=()):
        """模擬一趟 tick 開頭的「掃宿主 → 釋放死席位」。

        `_enroll_host_sessions()` 每趟都會呼叫 `_release_dead_seats()`；
        這裡直接呼叫同一個函式（不動全域的 host 掃描 stub）。
        """
        return self.coordinator._release_dead_seats(set(live_handles))

    # ------------------------------------------------------------ 測試

    def test_死席位有名下那一棒就自動釋放(self):
        """W-034 的病根：席位死了卻還占著那一棒 → 引擎要自己讓位。"""
        self._bind("W1", DEAD_HANDLE)
        self._to_build()
        task = self.conn.execute(
            "SELECT id, status FROM tasks WHERE assigned_session = ?"
            " AND status = 'open'", (DEAD_HANDLE,)).fetchone()
        self.assertIsNotNone(task, "那一棒沒有派給死席位 → 測試前提不成立")

        self._scan()                     # 第一趟：只記錄
        self.assertEqual(self._seat("W1"), DEAD_HANDLE,
                         "只不見一次就釋放 → 誤傷風險太高")
        self.assertTrue(self._journal_ops("role.seat_missing"),
                        "第一次不見沒有留下紀錄")

        self._scan()                     # 第二趟：仍不見 → 釋放
        self.assertIsNone(self._seat("W1"), "死席位沒有被釋放")
        row = self.conn.execute(
            "SELECT status FROM tasks WHERE id = ?", (task["id"],)).fetchone()
        self.assertEqual(row["status"], "cancelled", "那一棒沒有被作廢")
        self.assertTrue(self._journal_ops("role.release.dead"),
                        "沒有留下釋放紀錄")

    def test_釋放後那一棒會改派給活著的席位(self):
        self._bind("W1", DEAD_HANDLE)
        self._add_worker("W2", ALIVE_HANDLE)
        self._to_build()
        self._scan()
        self._scan()                     # 釋放
        self.coordinator.tick()          # 改派
        row = self.conn.execute(
            "SELECT assigned_session FROM tasks WHERE work_id = 'W-001'"
            " AND stage = 'build' AND status = 'open'").fetchone()
        self.assertIsNotNone(row, "沒有改派新的那一棒")
        self.assertEqual(row["assigned_session"], ALIVE_HANDLE)

    def test_閒置但缺席的席位不動(self):
        """**最小範圍**：不擋流程的席位不要亂動（終端回來還能接）。"""
        self._bind("W1", DEAD_HANDLE)
        self._scan()
        self._scan()
        self.assertEqual(self._seat("W1"), DEAD_HANDLE,
                         "閒置缺席的席位被釋放了 → 範圍過大")

    def test_不是終端_handle_的席位不會被當成死的(self):
        """MCP session id 本來就不在宿主清單裡——不能因此被釋放。"""
        self._bind("W1", "ses_mcp_worker")
        self._to_build()
        self._scan()
        self._scan()
        self.assertEqual(self._seat("W1"), "ses_mcp_worker",
                         "MCP session id 被誤判成死席位")

    def test_還活著的席位不受影響(self):
        self._bind("W1", DEAD_HANDLE)
        self._to_build()
        self._scan([DEAD_HANDLE])
        self._scan([DEAD_HANDLE])
        self.assertEqual(self._seat("W1"), DEAD_HANDLE,
                         "還活著的席位被釋放了")


if __name__ == "__main__":
    unittest.main()
