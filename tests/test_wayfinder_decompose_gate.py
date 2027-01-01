"""**探路層：地圖清空才拆單**（2026-12-31 完整規劃 §3.6）。

**這組測試守什麼**：
- **§3.6a**：需求掛了地圖、地圖還沒 `cleared` → **不准派拆單**；
  前線空、迷霧空、沒有未結票 → **引擎自動清空**（`status='cleared'`）並派拆單；
  拆單提示詞要帶**已定決策全文**（不是編號）與確定不做清單。
- **§3.6b**：人可以**放棄地圖**（必填理由）→ 閘門解除，
  **已解決的票與決策紀錄保留、不刪除**。

**紅燈怎麼來的**：§3.6a 是引擎還沒有地圖閘門 → 拆單照樣被派；
§3.6b 是還沒有放棄地圖的方法 → 呼叫就炸。
"""
from __future__ import annotations

import json
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from fbf_engine import engine, store, workflow  # noqa: E402
from tests.test_fbf_engine import Harness  # noqa: E402


class DecomposeGateHarness(Harness):
    """共用輔助：地圖、需求、拆單棒。"""

    def _seed_requirement(self, requirement_id="R-001", confirmed=True):
        super()._seed_requirement(requirement_id, confirmed)
        # **直接報過設計決策回報**——這一組測試要盯的是「地圖閘門」，
        # 別讓「設計決策回報那一關」擋在前面（那一關是另一組測試的事）。
        with store.tx(self.conn):
            store.journal(self.conn, "design_notes.close", requirement_id,
                          actor="human",
                          detail={"requirements": [requirement_id],
                                  "notes": "（測試先種：已回報）"})

    # -- 造地圖狀態 --------------------------------------------------

    def make_map(self, map_id="MAP-001", status="walking", destination="走完要拿到什麼"):
        with store.tx(self.conn):
            self.conn.execute(
                "INSERT INTO maps(id, destination, status, created_at, updated_at)"
                " VALUES (?,?,?,?,?)",
                (map_id, destination, status, store.now(), store.now()))
        return map_id

    def attach_requirement(self, requirement_id="R-001", map_id="MAP-001"):
        with store.tx(self.conn):
            self.conn.execute(
                "UPDATE requirements SET map_id = ? WHERE id = ?",
                (map_id, requirement_id))

    def add_fog(self, map_id="MAP-001", description="使用者回覆的時機還沒定下來",
                status="fog", reason=""):
        with store.tx(self.conn):
            self.conn.execute(
                "INSERT INTO fog_items(map_id, description, status, reason,"
                " created_at, updated_at) VALUES (?,?,?,?,?,?)",
                (map_id, description, status, reason, store.now(), store.now()))

    def add_ticket(self, map_id="MAP-001", ticket_id="DT-001",
                   ticket_type="research", status="open", title="查舊流程",
                   question="舊流程怎麼收件？", answer=None):
        with store.tx(self.conn):
            self.conn.execute(
                "INSERT INTO decision_tickets(id, map_id, type, title, question,"
                " status, answer, assets, created_at, updated_at)"
                " VALUES (?,?,?,?,?,?,?, '[]', ?, ?)",
                (ticket_id, map_id, ticket_type, title, question, status, answer,
                 store.now(), store.now()))
        return ticket_id

    # -- 查狀態 ------------------------------------------------------

    def map_row(self, map_id="MAP-001"):
        return self.conn.execute(
            "SELECT * FROM maps WHERE id = ?", (map_id,)).fetchone()

    def decompose_task(self):
        return self.conn.execute(
            "SELECT * FROM tasks WHERE stage = ? AND status = 'open'",
            (workflow.STAGE_DECOMPOSE,)).fetchone()

    def dispatch_text(self, task_id):
        row = self.conn.execute(
            "SELECT payload FROM outbox WHERE task_id = ? AND kind = 'dispatch'"
            " ORDER BY id DESC LIMIT 1", (task_id,)).fetchone()
        return str(row["payload"] or "") if row else ""

    def journal_ops(self, op):
        return self.conn.execute(
            "SELECT * FROM journal WHERE op = ? ORDER BY seq", (op,)).fetchall()


class TestDecomposeBlockedByMap(DecomposeGateHarness):
    """**§3.6a 地圖還沒清空 → 不派拆單**。"""

    def test_地圖未清空不派拆單(self):
        """地圖還是 `walking` → **拆單棒不准派**。

        這裡放一張**查資料票**（派給思考者）→ 規劃者席位是空的 →
        擋住拆單的**只有地圖閘門**。
        """
        self.make_map(status="walking")
        self.attach_requirement()
        self.add_fog()
        self.add_ticket(ticket_type="research", status="open")
        self.coordinator.tick()
        self.assertIsNone(self.decompose_task(),
                          "地圖還沒清空就不准派拆單")
        self.assertEqual("walking", self.map_row()["status"])
        planner_tasks = self.conn.execute(
            "SELECT COUNT(*) AS n FROM tasks WHERE assigned_role = 'PLANNER'"
            " AND status = 'open'").fetchone()["n"]
        self.assertEqual(0, planner_tasks,
                         "規劃者席位是空的 → 擋住拆單的只有地圖閘門")

    def test_地圖還在畫圖中也不派拆單(self):
        """`charting`（還沒畫圖）→ 一樣不派拆單。"""
        self.make_map(status="charting")
        self.attach_requirement()
        self.coordinator.tick()
        self.assertIsNone(self.decompose_task())

    def test_沒掛地圖的需求照現行流程(self):
        """**沒掛地圖的需求不受影響**——照樣派拆單。"""
        self.coordinator.tick()
        self.assertIsNotNone(self.decompose_task(),
                             "沒掛地圖的需求照現行流程派拆單")

    def test_地圖清空後下一趟就派拆單(self):
        """清空之後 → 拆單放行。"""
        self.make_map(status="walking")
        self.attach_requirement()
        self.add_fog()
        self.add_ticket(ticket_type="research", status="open")
        self.coordinator.tick()
        self.assertIsNone(self.decompose_task())
        # 把地圖清空（沒有迷霧、沒有未結票）→ 下一趟 tick 清空並派拆單。
        with store.tx(self.conn):
            self.conn.execute("UPDATE maps SET status = 'cleared' WHERE id = 'MAP-001'")
        self.coordinator.tick()
        self.assertIsNotNone(self.decompose_task(), "地圖清空 → 應該派拆單")


class TestMapAutoClear(DecomposeGateHarness):
    """**§3.6a 地圖自動清空**：三個條件全成立才清。"""

    def test_前線空迷霧空無未結票就自動清空(self):
        """**三者全成立 → `status='cleared'`**、journal 記 `map.cleared`。"""
        self.make_map(status="walking")
        self.attach_requirement()
        self.coordinator.tick()
        self.assertEqual("cleared", self.map_row()["status"])
        self.assertEqual(1, len(self.journal_ops("map.cleared")))

    def test_有迷霧就不清空(self):
        """還有迷霧 → 不清空。"""
        self.make_map(status="walking")
        self.attach_requirement()
        self.add_fog()
        self.coordinator.tick()
        self.assertEqual("walking", self.map_row()["status"])

    def test_有未結票就不清空(self):
        """還有 `open` 的票 → 不清空。"""
        self.make_map(status="walking")
        self.attach_requirement()
        self.add_ticket(status="open")
        self.coordinator.tick()
        self.assertEqual("walking", self.map_row()["status"])

    def test_有已領未結的票也不清空(self):
        """還有 `claimed` 的票 → 不清空（領了就算未結）。"""
        self.make_map(status="walking")
        self.attach_requirement()
        self.add_ticket(status="claimed")
        self.coordinator.tick()
        self.assertEqual("walking", self.map_row()["status"])

    def test_清空之後派拆單(self):
        """**地圖自動清空並派拆單**（同一趟 tick 裡發生）。"""
        self.make_map(status="walking")
        self.attach_requirement()
        self.coordinator.tick()
        self.assertIsNotNone(self.decompose_task(), "清空 → 派拆單")


class TestDecomposePromptCarriesDecisions(DecomposeGateHarness):
    """**§3.6a 拆單提示詞要帶已定決策全文**。"""

    def _decompose_prompt(self):
        self.make_map(status="walking")
        self.attach_requirement()
        self.add_ticket(ticket_id="DT-001", ticket_type="grilling", status="resolved",
                        title="用哪種驗收方式", question="這個需求要驗到哪一層？",
                        answer="邏輯層就好，產出層等我給你測試信箱再說。")
        self.add_fog(description="支援舊資料搬遷", status="out_of_scope",
                     reason="超出這趟地圖")
        self.coordinator.tick()
        task = self.decompose_task()
        self.assertIsNotNone(task, "地圖清空 → 應該派拆單")
        return self.dispatch_text(task["id"])

    def test_拆單提示詞含已定決策全文(self):
        """**決策全文帶入**——標題、問題、答案都要在（不是只有編號）。"""
        text = self._decompose_prompt()
        self.assertIn("用哪種驗收方式", text)
        self.assertIn("這個需求要驗到哪一層？", text)
        self.assertIn("邏輯層就好，產出層等我給你測試信箱再說。", text)

    def test_拆單提示詞含地圖目的地(self):
        """地圖目的地也要帶（規劃者要知道這趟旅程要去哪）。"""
        text = self._decompose_prompt()
        self.assertIn("走完要拿到什麼", text)

    def test_拆單提示詞含確定不做清單(self):
        """**確定不做清單**也要帶進拆單。"""
        text = self._decompose_prompt()
        self.assertIn("支援舊資料搬遷", text)
        self.assertIn("超出這趟地圖", text)

    def test_沒掛地圖時提示詞沒有地圖段落(self):
        """沒掛地圖 → 不塞地圖段落（既有行為不變）。"""
        self.coordinator.tick()
        task = self.decompose_task()
        self.assertIsNotNone(task)
        text = self.dispatch_text(task["id"])
        self.assertNotIn("已定決策（**決策全文**，不是編號）", text)


class TestAbandonMap(DecomposeGateHarness):
    """**§3.6b 放棄地圖**：閘門解除、紀錄保留。"""

    def test_放棄地圖後拆單閘門解除(self):
        """放棄 → 需求的地圖關聯清空 → **拆單放行**。"""
        self.make_map(status="walking")
        self.attach_requirement()
        self.add_fog()
        self.coordinator.tick()
        self.assertIsNone(self.decompose_task())
        engine.abandon_map(self.conn, "MAP-001", "人決定不走這條路了")
        self.coordinator.tick()
        self.assertIsNotNone(self.decompose_task(), "放棄地圖 → 拆單閘門解除")

    def test_放棄地圖會清掉需求的地圖關聯(self):
        """需求 `map_id` 清空（拆單閘門認的是這個欄位）。"""
        self.make_map(status="walking")
        self.attach_requirement()
        engine.abandon_map(self.conn, "MAP-001", "走不下去")
        row = self.conn.execute(
            "SELECT map_id FROM requirements WHERE id = 'R-001'").fetchone()
        self.assertIsNone(row["map_id"])
        self.assertEqual("abandoned", self.map_row()["status"])

    def test_放棄地圖會記下理由(self):
        """journal 記 `map.abandoned`，含理由（人事後查得到）。"""
        self.make_map(status="walking")
        self.attach_requirement()
        engine.abandon_map(self.conn, "MAP-001", "走不下去")
        rows = self.journal_ops("map.abandoned")
        self.assertEqual(1, len(rows))
        detail = json.loads(rows[0]["detail"] or "{}")
        self.assertEqual("走不下去", detail.get("reason"))

    def test_放棄地圖必須附理由(self):
        """**理由必填**——沒有理由就不准放棄。"""
        self.make_map(status="walking")
        with self.assertRaises(ValueError):
            engine.abandon_map(self.conn, "MAP-001", "  ")

    def test_放棄地圖保留已解決的票(self):
        """**已解決的票與決策紀錄保留，不刪除**。"""
        self.make_map(status="walking")
        self.attach_requirement()
        self.add_ticket(ticket_id="DT-001", ticket_type="grilling", status="resolved",
                        title="用哪種驗收方式", question="要驗到哪一層？",
                        answer="邏輯層就好。")
        engine.abandon_map(self.conn, "MAP-001", "走不下去")
        row = self.conn.execute(
            "SELECT * FROM decision_tickets WHERE id = 'DT-001'").fetchone()
        self.assertIsNotNone(row, "已解決的票不該被刪掉")
        self.assertEqual("resolved", row["status"])
        self.assertEqual("邏輯層就好。", row["answer"])

    def test_放棄後不會又自動開一張地圖(self):
        """**放棄是人的裁決**——需求不會又被自動開一張地圖。"""
        self.make_map(status="walking")
        self.attach_requirement()
        self._interview("R-001", {
            "needs_map": True, "covers": ["R-001"],
            "rounds": [{"questions": [{"id": "Q1", "kind": "decision", "question_kind": "preference",
                                       "question": "驗到哪一層？", "blocked_by": [],
                                       "recommendation": "邏輯層",
                                       "answer": "邏輯層"}],
                        "open": [], "assumptions": []}]})
        engine.abandon_map(self.conn, "MAP-001", "走不下去")
        self.coordinator.tick()
        self.coordinator.tick()
        rows = self.conn.execute("SELECT * FROM maps ORDER BY id").fetchall()
        self.assertEqual(1, len(rows), "放棄後不該再自動開地圖")
        self.assertEqual("abandoned", rows[0]["status"])


if __name__ == "__main__":
    unittest.main()
