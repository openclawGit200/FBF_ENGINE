"""**格式類退件不該燒掉「停等人」的預算**（2026-12-26 DEC-060）。

**live 實例（W-014，2026-12-25 19:43 → 2026-12-26 07:48）**：
THINKER 交 verify 結果，每條 result 的 `evidence` 交成**物件清單**
（兩份證據檔的指紋）→ 守衛只認單一物件 → `result.evidence_missing`
→ 連退 4 次 → 退件上限（3 次）→ 標「待人裁決」→ 那一棒被收掉
→ **卡了 12 小時**，等人跑一條 CLI 指令才走得動。

**用戶裁決（2026-12-26）**：「MCP 退的件不計入退件計數」。

**這個檔守四件事**：
1. **格式類退件不計入**內容退件預算 → 連退幾次都不會停下來等人。
2. **內容類退件照舊計**（門檻被放寬、層級不歸屬…那些是工作有問題）。
3. **結果證據交成清單也要收**（引擎不能因為形狀不同就判人沒交證據）。
4. **格式退件真的到上限時**，停下來要**附上「錯在哪一欄、照什麼改」**。
"""
from __future__ import annotations

import json
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from fbf_engine import engine, workflow  # noqa: E402
from tests.test_fbf_engine import HANDOFF, Harness  # noqa: E402


class FormatRejectionHarness(Harness):
    """共用輔助：走到 verify 棒，並看工單是不是停下來等人。"""

    def _to_verify(self):
        self.make_work()
        self.coordinator.tick()
        self.submit(workflow.DESIGN, self.design_payload(), "ses_thinker")
        self.submit(workflow.ACCEPTANCE_DESIGN, self.acceptance_payload(), "ses_planner")
        self.submit(workflow.BUILD, self.build_payload(), "ses_worker")

    def awaiting(self):
        row = self.conn.execute(
            "SELECT awaiting_human, awaiting_reason FROM works WHERE id = 'W-001'"
        ).fetchone()
        return int(row["awaiting_human"] or 0), (row["awaiting_reason"] or "")

    def open_stage_task(self, stage):
        """**某一棒**有沒有開著的 task（基底類的 `open_task` 簽章不同，
        別覆寫它——覆寫會讓 `submit()` 找不到 task）。"""
        return self.conn.execute(
            "SELECT id FROM tasks WHERE work_id = 'W-001' AND stage = ?"
            " AND status = 'open'", (stage,)).fetchone()

    def last_details(self):
        row = self.conn.execute(
            "SELECT details FROM rejection_log ORDER BY id DESC LIMIT 1").fetchone()
        return json.loads(row["details"] or "[]") if row else []

    def reject_verify_with_missing_handoff(self):
        """交一包**格式不對**的 verify（沒有 handoff → `handoff.missing`）。"""
        payload = self.verify_payload()
        payload.pop("handoff")
        return self.submit(workflow.VERIFY, payload, "ses_thinker")


class TestFormatRejectionsDoNotStopTheFlow(FormatRejectionHarness):
    """第 1、2 件事：格式類不計預算；內容類照舊計。"""

    def test_格式退件不計入退件預算(self):
        """**live 病根**：連退 4 次格式類 → **不該**停下來等人。"""
        self._to_verify()
        for _ in range(4):
            self.reject_verify_with_missing_handoff()
        awaiting, reason = self.awaiting()
        self.assertEqual(awaiting, 0,
                         "格式類退件不該燒掉「停等人」的預算（reason=%s）" % reason)
        self.assertIsNotNone(self.open_stage_task(workflow.VERIFY),
                             "應該還有開著的 task 讓 THINKER 繼續交")

    def test_內容退件仍然計入(self):
        """**內容類**退件（總判 fail 卻說 close）→ 照舊 3 次上限 → 停等人。"""
        self._to_verify()
        # 驗收結果是 FAIL → 進 adjudicate；再說 close → 總判是 fail → 退件
        self.submit(workflow.VERIFY, self.verify_payload(status="FAIL"), "ses_thinker")
        for _ in range(4):
            payload = {"action": "close", "close_reason": "好了", "handoff": HANDOFF}
            self.submit(workflow.ADJUDICATE, payload, "ses_planner")
        awaiting, reason = self.awaiting()
        self.assertEqual(awaiting, 1, "內容類退件仍然要停下來等人")
        self.assertEqual(reason, "submit_rejected")

    def test_格式退件到上限要附上該怎麼改(self):
        """**第 4 件事**：真的到上限 → 停下來時**附上「錯在哪一欄、照什麼改」**。"""
        self._to_verify()
        report = None
        for _ in range(engine.MAX_STAGE_FORMAT_ROUNDS + 1):
            _, report = self.reject_verify_with_missing_handoff()
        awaiting, reason = self.awaiting()
        self.assertEqual(awaiting, 1)
        self.assertEqual(reason, "format_loop")
        errors = " ".join(report["errors"])
        self.assertIn("表格形狀", errors,
                      "停下來時要說清楚這是形狀問題、照什麼改：%s" % errors)


class TestResultEvidenceShape(FormatRejectionHarness):
    """第 3 件事：結果證據交成清單也要收（引擎不因形狀不同就判人沒交）。"""

    def test_結果證據交成清單也要收(self):
        """**live 病根**：THINKER 交的是清單 → 不該被判 `result.evidence_missing`。"""
        self._to_verify()
        payload = self.verify_payload()
        one = payload["results"][0]["evidence"]
        payload["results"][0]["evidence"] = [one]
        _, report = self.submit(workflow.VERIFY, payload, "ses_thinker")
        self.assertTrue(report["applied"], report)

    def test_結果證據形狀不對要指名(self):
        """清單裡**沒有 path** → 擋，但退件理由要**指名是哪一欄**。"""
        self._to_verify()
        payload = self.verify_payload()
        payload["results"][0]["evidence"] = [{"size": 1}]
        _, report = self.submit(workflow.VERIFY, payload, "ses_thinker")
        self.assertFalse(report["applied"], report)
        fields = [d.get("field") for d in self.last_details()]
        self.assertIn("AC-01.evidence", fields)

    def test_契約要寫出證據形狀(self):
        """**契約與守衛同源**——形狀要寫在契約裡，角色才不用猜。"""
        contract = workflow.stage_contract(workflow.VERIFY)
        note = contract["field_specs"]["results"]["note"]
        self.assertIn("sha256", note)


if __name__ == "__main__":
    unittest.main()
