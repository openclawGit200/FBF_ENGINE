"""**解法要具體到「照著做得下去」**（2026-12-15 DEC-041）。

## 病根（使用者裁決 2026-12-15）

原本的診斷是「工單不該夾帶架構選擇，讓 WORKER 自己呼叫 poteto-mode」。
使用者澄清真正的因果鏈是：

    工單切得不夠具體
      → THINKER 只能給**空泛的建議**
      → PLANNER 只能對著空泛的解法設計**空泛的驗收方式**
      → 架構沒有人定
      → WORKER 只好自己去決定架構。

所以要守的是**解法的具體度**，攔截點在**解法設計棒**。

## 這個檔守

1. 每一案的 `approach` 或 `change_scope` 至少要指認一個具體東西
   （檔案路徑／端點／欄位／可跑指令）→ 否則退件，缺口代碼 `solution.not_concrete`。
2. 退件訊息要講清楚**怎麼補**（列出可用的具體東西範例）。
3. 具體解法**照樣放行**——守衛只擋機械事實，不判方案優劣。
4. ISSUE 的解法是**同一條硬約束**（共用 `_collect_solutions()`）。
5. 提示詞與 spec 要寫出同一條規則（不然一定漂移）。
"""
from __future__ import annotations

import json
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from fbf_engine import prompts, workflow  # noqa: E402
from tests.test_fbf_engine import HANDOFF, Harness  # noqa: E402

#: 空泛解法的樣本（使用者描述的那種：拆得不夠具體 → 只能寫建議）
VAGUE = {
    "priority": "fastest", "subagent_context_id": "ctx-a",
    "approach": "用元件拼一拼，做一個搜尋頁面",
    "cost": "低", "change_scope": "小", "effort": "少",
    "risk": "低", "verifiable_by": "跑測試", "reuses": "無",
}
VAGUE2 = dict(VAGUE, priority="best", subagent_context_id="ctx-b",
              approach="照現況加一個篩選條件")


class TestConcreteSolutionGuard(Harness):
    """解法不具體 → 退件。"""

    def _gaps_of(self, submission_id):
        row = self.conn.execute(
            "SELECT gaps FROM submissions WHERE id = ?", (submission_id,)).fetchone()
        return json.loads(row["gaps"] or "[]")

    def _submit_vague(self):
        self.make_work()
        self.coordinator.tick()
        payload = self.design_payload()
        payload["solutions"] = [dict(VAGUE), dict(VAGUE2)]
        _, report = self.submit(workflow.DESIGN, payload, "ses_thinker")
        return report

    def test_空泛解法被擋(self):
        report = self._submit_vague()
        self.assertTrue(report["rejected"], report)
        gaps = self._gaps_of(report["rejected"][0])
        self.assertIn(workflow.GAP_SOLUTION_NOT_CONCRETE, gaps)
        self.assertEqual(workflow.GAP_SOLUTION_NOT_CONCRETE, "solution.not_concrete")

    def test_退件訊息要講怎麼補(self):
        self._submit_vague()
        rows = self.conn.execute(
            "SELECT payload FROM outbox WHERE kind = 'dispatch' ORDER BY id DESC"
            " LIMIT 5").fetchall()
        messages = "\n".join(str(r["payload"] or "") for r in rows)
        self.assertIn("可實作", messages)
        self.assertIn("app/web/search.html", messages)   # 舉例具體東西
        self.assertIn("pytest", messages)

    def test_具體解法照樣放行(self):
        """守衛只擋機械事實，不擋正常解法。"""
        self.make_work()
        self.coordinator.tick()
        _, report = self.submit(workflow.DESIGN, self.design_payload(), "ses_thinker")
        self.assertFalse(report["rejected"], report)
        self.assertEqual(self.state(), workflow.ACCEPTANCE_DESIGN)

    def test_錨點判準(self):
        """什麼算「具體」——錨點四種都認，空泛描述不認。"""
        self.assertTrue(workflow.has_concrete_anchor("改 app/web/search.html"))
        self.assertTrue(workflow.has_concrete_anchor("打 GET /api/v1/articles/search"))
        self.assertTrue(workflow.has_concrete_anchor("跑 pytest tests/test_x.py"))
        self.assertTrue(workflow.has_concrete_anchor("改 `app/web/search.js`"))
        self.assertFalse(workflow.has_concrete_anchor("用元件拼一拼，做一個搜尋頁面"))
        self.assertFalse(workflow.has_concrete_anchor("照現況加一個篩選條件"))
        self.assertFalse(workflow.has_concrete_anchor(""))

    def test_ISSUE_的解法是同一條硬約束(self):
        gaps = workflow.issue_solution_gaps(
            {"solutions": [dict(VAGUE), dict(VAGUE2)]})
        self.assertIn(workflow.GAP_SOLUTION_NOT_CONCRETE, gaps)
        gaps_ok = workflow.issue_solution_gaps(
            {"solutions": [dict(VAGUE, approach="改 app/web/search.html"),
                           dict(VAGUE2, approach="改 app/web/view.html")]})
        self.assertNotIn(workflow.GAP_SOLUTION_NOT_CONCRETE, gaps_ok)


class TestConcreteSolutionRuleIsWrittenDown(Harness):
    """**提示詞與 spec 必須寫出同一條規則**——不然一定漂移。"""

    def test_提示詞要叫解法寫成可實作指示(self):
        thinker = "\n".join(prompts.ROLE_RULES["THINKER"])
        self.assertIn("可實作", thinker)
        design = "\n".join(prompts.METHOD_NOTES[workflow.DESIGN])
        self.assertIn("具體", design)
        acceptance = "\n".join(prompts.METHOD_NOTES[workflow.ACCEPTANCE_DESIGN])
        self.assertIn("具體", acceptance)

    def test_spec_有這一節(self):
        spec_path = os.path.join(
            os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
            "spec", "FBF ENGINE工作流.md")
        with open(spec_path, encoding="utf-8") as fh:
            spec = fh.read()
        self.assertIn("解法要具體", spec)
        self.assertIn("solution.not_concrete", spec)


if __name__ == "__main__":
    unittest.main()
