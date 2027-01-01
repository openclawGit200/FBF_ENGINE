"""**需要「人給的關鍵資料」的檢驗，不該排在開發階段**（2026-12-25 DEC-058）。

**病根（live 實例 W-010）**：驗收方案裡有一條 check 宣告成 `execution_kind=test`
（引擎在開發流程要真的跑），但它的 scope／method 寫著
「測試 SMTP 端點與測試資料**由使用者提供**」「執行前提：使用者已提供測試 SMTP 端點」。
→ 那條 check 在開發流程裡**永遠跑不成** → 工作流在**沒有任何錯誤**的情況下
停下來等人給資料（live 上=W-010 卡在 rework_acceptance_design）。

**使用者裁決（2026-12-25）**：「這種測試可以在功能全部完成，給到我做測試時由我測試，
避免安排在開發階段中，避免工作流在沒有錯誤的情況下停下來。」

**已有的部分**：`execution_kind=manual`（待人測）從 2026-12-24（DEC-053）就在，
但**沒有任何東西逼 agent 用它**——於是 agent 把要人給資源的條款照樣宣告成 `test`。

**這個檔守三件事**：

1. **必答**：`needs_user`（這條需不需要人給關鍵資料）是每條 check 的必答欄位。
2. **矛盾就擋**：宣告成 `test`（開發流程要跑）卻填了需要人給的資源 → 擋，
   要它改成 `manual`（進待人測清單，開發流程不判定）。
3. **線索要追**：method／scope 提到要人給的資源卻**沒明說** → 擋，
   要它講清楚（引擎不猜）。
"""
from __future__ import annotations

import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from fbf_engine import engine, workflow  # noqa: E402
from tests.test_fbf_engine import Harness, human_doc  # noqa: E402


def check(check_id="AC-01", **over):
    """一條一般 check（自己造得出測試資料 → `needs_user` 空字串）。"""
    item = {
        "id": check_id,
        "requirement_id": "R-001",
        "method": "跑本機暫存資料庫的查詢，比對結果與手算值一致",
        "scope": "本機暫存 SQLite",
        "threshold": "結果一致",
        "evidence": "查詢輸出",
        "required": True,
        "execution_kind": "test",
        "layer": "logic",
        "needs_user": "",
    }
    item.update(over)
    return item


class NeedsUserHarness(Harness):
    """共用輔助：看**最近一筆提交**的缺口代碼。"""

    def setUp(self):
        super().setUp()
        # **規格 5.1a（2025-12-31 完整規劃）**：要人給資料的條款
        # 必須掛一張**手工準備票**（`type='task'`）→ 缺票就退件
        # `check.input_ticket_missing`。
        # → 這裡的 fixture 補一張票（**斷言一句沒改**）。
        self.ticket_id = self._make_input_ticket()

    def _make_input_ticket(self):
        """開一張手工準備票（需求沒地圖 → 引擎自動建一張）。"""
        return engine.create_ticket(
            self.conn, "", "task", "要人給的資料", "資料放哪裡？",
            session_id="ses_planner",
            requirement_id="R-001")["ticket_id"]

    def last_gaps(self):
        row = self.conn.execute(
            "SELECT gaps FROM submissions ORDER BY id DESC LIMIT 1").fetchone()
        return (row["gaps"] or "") if row else ""

    def design(self):
        self.make_work()
        self.coordinator.tick()
        self.submit(workflow.DESIGN, self.design_payload(), "ses_thinker")

    def declare(self, items):
        payload = self.acceptance_payload()
        # **規格 5.1a**：要人給資料的條款要掛手工準備票 → fixture 補上票編號。
        for item in items:
            if str(item.get("needs_user") or "").strip() \
                    and not item.get("input_ticket_id"):
                item["input_ticket_id"] = self.ticket_id
        payload["checks"] = items
        self.submit(workflow.ACCEPTANCE_DESIGN, payload, "ses_planner")
        return self.last_gaps()


class TestNeedsUserDeclaration(NeedsUserHarness):
    """第 1 件事：`needs_user` 必答——矛盾就擋。"""

    def test_宣告要人給資源卻宣告成test被擋(self):
        """**核心新規則**：說了要人給資源，就不能宣告成開發流程要跑的條款。"""
        self.design()
        gaps = self.declare([check(
            method="真實寄信到使用者提供的信箱，確認收到",
            scope="真實 SMTP 端點",
            needs_user="使用者提供的測試 SMTP 端點與測試資料")])
        self.assertIn(workflow.GAP_CHECK_NEEDS_USER_WITH_TEST, gaps)

    def test_改成manual就收(self):
        """改成待人測 → 放行，而且進待人測清單（開發流程不判定）。"""
        self.design()
        gaps = self.declare([check(
            method="真實寄信到使用者提供的信箱，確認收到",
            scope="真實 SMTP 端點",
            execution_kind="manual",
            needs_user="使用者提供的測試 SMTP 端點與測試資料",
            manual_needs="一個可收信的信箱／SMTP 端點",
            manual_how="寄一封信，確認收件匣收到",
            human_doc=human_doc())])
        self.assertNotIn(workflow.GAP_CHECK_NEEDS_USER_WITH_TEST, gaps)
        checks = workflow.current_checks(self.conn, "W-001")
        self.assertEqual(checks["AC-01"]["execution_kind"], "manual")
        pending = workflow.pending_manual_checks(self.conn, "W-001")
        self.assertTrue(pending, "沒有進待人測清單")

    def test_自己造得出資料的照舊放行(self):
        """前提不能搞錯：正常的 check 不能被擋。"""
        self.design()
        gaps = self.declare([check()])
        self.assertNotIn(workflow.GAP_CHECK_NEEDS_USER_WITH_TEST, gaps)
        self.assertNotIn(workflow.GAP_CHECK_NEEDS_USER_UNDECLARED, gaps)

    def test_線索提到使用者提供卻沒明說被擋(self):
        """**引擎不猜**：看起來要人給資源，就得明說需不需要。"""
        self.design()
        gaps = self.declare([check(
            method="真實執行：SMTP 端點與測試資料由使用者提供",
            scope="後端寄送路徑",
            needs_user=None)])
        self.assertIn(workflow.GAP_CHECK_NEEDS_USER_UNDECLARED, gaps)

    def test_填了空字串就算明說不需要(self):
        """agent 判斷自己造得出資料（本地 mock／暫存 DB）→ 填空字串就放行。"""
        self.design()
        gaps = self.declare([check(
            method="真實執行：SMTP 端點由使用者提供（本輪改用本機 mock）",
            scope="後端寄送路徑",
            needs_user="")])
        self.assertNotIn(workflow.GAP_CHECK_NEEDS_USER_UNDECLARED, gaps)

    def test_待人測條款不用再說一次(self):
        """待人測本來就寫明了要人給什麼（`manual_needs`）→ 不重複問。"""
        self.design()
        gaps = self.declare([check(
            method="真實寄信到使用者提供的信箱",
            execution_kind="manual",
            manual_needs="一個可收信的信箱",
            manual_how="寄信並確認收到",
            needs_user=None)])
        self.assertNotIn(workflow.GAP_CHECK_NEEDS_USER_UNDECLARED, gaps)

    def test_普通句子的使用者不會被誤判(self):
        """「使用者不會誤以為系統故障」這種句子不該命中（不比對單字）。"""
        self.design()
        gaps = self.declare([check(
            method="啟動引擎、觸發情境、GET 監控頁 events 清單，"
                   "assert 事件的 reason 可讀，使用者不會誤以為系統故障",
            scope="監控頁 events",
            needs_user=None)])
        self.assertNotIn(workflow.GAP_CHECK_NEEDS_USER_UNDECLARED, gaps)

    def test_宣告會把needs_user存進正本(self):
        """宣告的答案要留下來（之後有人回頭看，知道當初判斷過什麼）。"""
        self.design()
        self.declare([check(needs_user="")])
        checks = workflow.current_checks(self.conn, "W-001")
        self.assertEqual(checks["AC-01"]["needs_user"], "")

    def test_待人測條款缺manual_how也被擋(self):
        """人怎麼測也要寫——人拿到清單要知道備好什麼之後做哪幾步。"""
        self.design()
        gaps = self.declare([check(
            execution_kind="manual",
            manual_needs="一個可收信的信箱",
            manual_how="")])
        self.assertIn(workflow.GAP_CHECK_MANUAL_NEEDS_MISSING, gaps)


if __name__ == "__main__":
    unittest.main()
