"""**`rework_plan` 的缺口代碼**（2026-12-07）。

## 病根

「重工解法設計中」那一棒必交的欄位是 **`rework_plan`**，
但守衛判它缺時回的是 **`action.missing`**（「缺 action。」）。

**那一棒根本沒有 `action` 欄位**（`action` 是 adjudicate 那一棒的欄位）
→ 角色照訊息改，改不到點上。

live 實測（PRJ-M3MRFT，退件 id=17／`S-000048`）的訊息同時出現兩行：

```
  - 欄位 `rework_plan`：缺漏（沒有這個欄位，或值是空的）
  - action.missing｜缺 action。      ← 誤導：這一棒沒有 action
```

## 這個檔守

1. 缺 `rework_plan` → 缺口代碼是 `rework_plan.missing`。
2. **不再**出現 `action.missing`。
3. 退件訊息要講 `rework_plan` 與「這一跳沒有 action 欄位」。
4. **adjudicate 那一棒缺 action 仍然是 `action.missing`**（不能連帶改掉）。
"""
from __future__ import annotations

import json
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from fbf_engine import workflow  # noqa: E402
from tests.test_fbf_engine import HANDOFF, Harness  # noqa: E402


class TestReworkPlanGap(Harness):
    """缺 `rework_plan` 的退件要說對欄位名。"""

    def _to_rework_design(self):
        """走到「重工解法設計中」那一棒。"""
        self.make_work()
        self.coordinator.tick()
        self.submit(workflow.DESIGN, self.design_payload(), "ses_thinker")
        self.submit(workflow.ACCEPTANCE_DESIGN, self.acceptance_payload(), "ses_planner")
        self.submit(workflow.BUILD, self.build_payload(), "ses_worker")
        self.submit(workflow.VERIFY, self.verify_payload(), "ses_thinker")
        self.submit(workflow.ADJUDICATE,
                    {"action": "rework", "rework_reason": "做得不對",
                     "rework_type": workflow.REWORK_TYPE_BUILD, "handoff": HANDOFF},
                    "ses_planner")
        self.assertEqual(self.state(), workflow.REWORK_DESIGN)

    def _gaps_of(self, submission_id):
        row = self.conn.execute(
            "SELECT gaps FROM submissions WHERE id = ?",
            (submission_id,)).fetchone()
        return json.loads(row["gaps"] or "[]")

    def test_缺_rework_plan_的缺口代碼(self):
        self._to_rework_design()
        payload = self.rework_design_payload()
        payload.pop("rework_plan")
        _, report = self.submit(workflow.REWORK_DESIGN, payload, "ses_thinker")
        self.assertTrue(report["rejected"], report)
        gaps = self._gaps_of(report["rejected"][0])
        self.assertIn(workflow.GAP_REWORK_PLAN_MISSING, gaps)
        self.assertEqual(workflow.GAP_REWORK_PLAN_MISSING, "rework_plan.missing")

    def test_不再借用_action_missing(self):
        """那一棒沒有 action 欄位 → 不能回「缺 action」。"""
        self._to_rework_design()
        payload = self.rework_design_payload()
        payload.pop("rework_plan")
        _, report = self.submit(workflow.REWORK_DESIGN, payload, "ses_thinker")
        gaps = self._gaps_of(report["rejected"][0])
        self.assertNotIn(workflow.GAP_ACTION_MISSING, gaps)

    def test_退件訊息講_rework_plan_且說明沒有_action_欄位(self):
        self._to_rework_design()
        payload = self.rework_design_payload()
        payload.pop("rework_plan")
        self.submit(workflow.REWORK_DESIGN, payload, "ses_thinker")
        rows = self.conn.execute(
            "SELECT payload FROM outbox WHERE kind = 'dispatch' ORDER BY id DESC"
            " LIMIT 3").fetchall()
        messages = "\n".join(str(r["payload"] or "") for r in rows)
        self.assertIn("rework_plan", messages)
        self.assertIn("沒有 action 欄位", messages)
        self.assertNotIn("缺 action。", messages)

    def test_adjudicate_缺_action_仍然是_action_missing(self):
        """不能連帶改掉 adjudicate 那一棒的 action 缺口。"""
        self.make_work()
        self.coordinator.tick()
        self.submit(workflow.DESIGN, self.design_payload(), "ses_thinker")
        self.submit(workflow.ACCEPTANCE_DESIGN, self.acceptance_payload(), "ses_planner")
        self.submit(workflow.BUILD, self.build_payload(), "ses_worker")
        self.submit(workflow.VERIFY, self.verify_payload(), "ses_thinker")
        _, report = self.submit(workflow.ADJUDICATE,
                                {"action": "", "handoff": HANDOFF},
                                "ses_planner")
        self.assertTrue(report["rejected"], report)
        gaps = self._gaps_of(report["rejected"][0])
        self.assertIn(workflow.GAP_ACTION_MISSING, gaps)


if __name__ == "__main__":
    unittest.main()
