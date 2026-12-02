"""**延後派工時，資訊不能消失**（2026-11-30，補引擎缺口①）。

兩個實測出來的洞：

1. **退件重派時席位忙 → 退件理由跟著那一棒消失。**
   逾時重派那一路本來就會把說明存進正本（`_stash_pending_note`），
   **退件那一路漏了** → 席位一忙，角色下一次拿到的是一句沒頭沒尾的提示詞
   → 它交出同樣的東西再被退一次 → 白繞一圈。
   （live 實測 11-28：PLANNER 在這裡卡了 7 分鐘讀引擎原始碼。）

2. **健康巡檢把「在等前置工單」誤報成「停滯、可能 session 關了」。**
   前置沒結案 → 這張單本來就不該有提交 → 那不是停滯。
   （live 實測 11-30：W-008 停在 backlog 被誤報 45 分鐘，
   真相只是它等 W-007 結案 → 人會照著錯的方向去查。）
   順帶修掉「這一棒輪到 ?」——backlog 的單要說出真正的角色（THINKER）。
"""
from __future__ import annotations

import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from fbf_engine import store, workflow  # noqa: E402
from tests.test_fbf_engine import Harness  # noqa: E402

#: 假裝「很久以前」用的時間戳（健康巡檢的門檻是 45 分鐘）。
OLD = "2020-01-01T00:00:00"


class TestDeferredDispatchKeepsTheReason(Harness):

    def _occupy_thinker(self):
        """**把 THINKER 的席位佔住**（它手上多一張開著的單 → 忙）。"""
        with store.tx(self.conn):
            self.conn.execute(
                "INSERT INTO tasks(id, work_id, stage, assigned_session, assigned_role,"
                " status, created_at, updated_at)"
                " VALUES ('T-BUSY','W-001','design','ses_thinker','THINKER','open',?,?)",
                (store.now(), store.now()))

    def _free_thinker(self):
        with store.tx(self.conn):
            self.conn.execute(
                "UPDATE tasks SET status = 'cancelled' WHERE id = 'T-BUSY'")

    def _open_design_tasks(self):
        return self.conn.execute(
            "SELECT COUNT(*) AS n FROM tasks WHERE work_id = 'W-001'"
            " AND stage = 'design' AND status = 'open'").fetchone()["n"]

    def test_rejection_reason_survives_a_busy_seat(self):
        """**席位忙 → 退件理由不能跟著消失。**"""
        self.make_work()
        self.coordinator.tick()
        task = self.open_task(stage=workflow.DESIGN)
        self._occupy_thinker()
        payload = self.design_payload()
        del payload["design_note"]
        self.coordinator.submit_work(task["id"], "W-001", self.version(),
                                     "ses_thinker", workflow.DESIGN, payload, "m1")
        report = self.coordinator.tick()
        self.assertTrue(report["rejected"], report)
        # 席位忙 → 這一棒派不出去（只剩佔住席位的那張）
        self.assertEqual(self._open_design_tasks(), 1,
                         "席位忙時不該再派一棒")
        # **但理由要存起來**
        stashed = self.coordinator._peek_pending_note(self.conn, "work", "W-001")
        self.assertIn("design_note", stashed,
                      "退件理由必須存進正本，不能跟著派不出去的那一棒消失")

    def test_the_stashed_reason_is_carried_on_the_next_dispatch(self):
        """**席位空出來 → 補派那一棒要帶著理由。**"""
        self.make_work()
        self.coordinator.tick()
        task = self.open_task(stage=workflow.DESIGN)
        self._occupy_thinker()
        payload = self.design_payload()
        del payload["design_note"]
        self.coordinator.submit_work(task["id"], "W-001", self.version(),
                                     "ses_thinker", workflow.DESIGN, payload, "m1")
        self.coordinator.tick()
        # 席位空出來 → 下一趟 tick 補派
        self._free_thinker()
        self.coordinator.tick()
        nxt = self.conn.execute(
            "SELECT id FROM tasks WHERE work_id = 'W-001' AND stage = 'design'"
            " AND status = 'open' AND id <> 'T-BUSY' ORDER BY created_at DESC LIMIT 1"
        ).fetchone()
        self.assertIsNotNone(nxt, "席位空出來之後要補派")
        sent = self.conn.execute(
            "SELECT payload FROM outbox WHERE task_id = ? ORDER BY id DESC LIMIT 1",
            (nxt["id"],)).fetchone()["payload"]
        self.assertIn("退件", sent)
        self.assertIn("design_note", sent)


class TestHealthCheckTellsTheTruth(Harness):

    def _backdate(self, work_id):
        with store.tx(self.conn):
            self.conn.execute(
                "UPDATE works SET created_at = ?, updated_at = ? WHERE id = ?",
                (OLD, OLD, work_id))

    def test_a_work_waiting_for_its_predecessor_is_not_stuck(self):
        """**在等前置工單 → 不是停滯**（別把人引去查錯的方向）。"""
        self.make_work()                 # W-001（前置，還沒結案）
        self.make_work()                 # W-002（後置）
        with store.tx(self.conn):
            self.conn.execute(
                "UPDATE works SET depends_on = '[\"W-001\"]' WHERE id = 'W-002'")
        self._backdate("W-002")
        problems = self.coordinator.health_check()
        stuck = [p for p in problems if p["code"] == "stuck" and p["id"] == "W-002"]
        self.assertEqual(stuck, [],
                         "在等前置工單不該被報成停滯：%s" % stuck)

    def test_a_backlog_work_names_the_role_that_should_act(self):
        """**backlog 的單要說出真正的角色**（不是「?」）。"""
        self.make_work()
        self._backdate("W-001")
        problems = self.coordinator.health_check()
        stuck = [p for p in problems if p["code"] == "stuck" and p["id"] == "W-001"]
        self.assertEqual(len(stuck), 1, "沒有前置可等 → 應該被報成停滯")
        self.assertIn("THINKER", stuck[0]["message"],
                      "backlog 的下一棒是解法設計 → 輪到 THINKER")
        self.assertNotIn("輪到 ?", stuck[0]["message"])


if __name__ == "__main__":
    unittest.main()
