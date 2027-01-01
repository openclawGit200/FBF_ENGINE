"""**10.9.1 前提攻擊**（2027-01-01 完整規劃 §10.9.1）。

**病根**：同一道閘門第二次失敗，通常不是寫法問題，是**前提錯了**
（假設的介面不存在、資料形狀不對、門檻不可達）。
繼續用同樣的前提第三次硬闖＝白做 → 引擎在第二次失敗時強制**先檢驗前提**。

**本檔的案例清單照 10.9.1 逐條寫（不刪減）**：

1. 第一次退件不觸發（`premise_check` 仍為空）；第二次退件觸發（待檢驗、`failure_count=2`、日誌有紀錄）。
2. 同一棒兩個不同代碼各退一次不觸發；不同棒同一代碼各退一次不觸發。
3. 待檢驗狀態下交件缺 `premise_check` 被退（`work.premise_unchecked`）；
   附了但 `evidence` 無具體錨點被退；三欄齊全且證據有錨點通過，狀態變已檢驗。
4. 結論填 `premise_wrong` → 交件通過且**自動開出一張問題單**；
   結論填 `premise_right_execution_wrong` → 不開問題單。
   （其他交件欄位照常驗證，不因為前提錯就整份退回。）
5. 已檢驗完成後，同一道閘門再失敗不重複觸發同一筆紀錄；
   新一輪失敗重新計數，計滿兩次才再觸發並覆寫為新的待檢驗紀錄。

**契約（本檔假設實作者照這份實作）**：

- `works.premise_check`：TEXT，JSON 物件，形狀寫死
  `{status, gate_stage, gap_code, failure_count, triggered_at, premise, evidence, verdict, checked_at}`；
  `status` 只能是 `pending`（待檢驗）／`done`（已檢驗）。
- 觸發判準：同一張工單、同一棒（階段）、同一缺口代碼，在 `rejection_log` 累計第 2 次時觸發；
  `journal` 記 `work.premise_check_triggered`。
- 守衛代碼：`work.premise_unchecked`（待檢驗時該棒交件必須附前提檢驗）。
- 交件頂層欄位：`premise_check` 物件，三鍵必填
  `premise`／`evidence`／`verdict`；`verdict` 只能是
  `premise_wrong`／`premise_right_execution_wrong`。
- 前提錯了 → 引擎自動開一張問題單（`issues` 表，`trigger_kind='needs_decision'`）。
"""
from __future__ import annotations

import json
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from fbf_engine import workflow  # noqa: E402
from tests.test_fbf_engine import HANDOFF, Harness  # noqa: E402

#: **守衛代碼**（斷言字串，不斷言 Python 常數名）。
GAP_PREMISE_UNCHECKED = "work.premise_unchecked"

#: **觸發時寫的日誌 op**。
JOURNAL_TRIGGERED = "work.premise_check_triggered"

#: 允許的兩個結論。
VERDICT_WRONG = "premise_wrong"
VERDICT_EXECUTION = "premise_right_execution_wrong"

#: 施工棒少填 `selfcheck` 的缺口代碼（拿來製造「同一道閘門第二次失敗」）。
GAP_SELFCHECK = "selfcheck.missing"

#: 少了交接檔的缺口代碼（設計棒與驗收方式設計棒都會出它 → 拿來測「不同棒」）。
GAP_HANDOFF = "handoff.missing"


class PremiseHarness(Harness):
    """共用沙盤：走到施工棒、讀工單的前提檢驗紀錄、看最近一次退件。"""

    # ------------------------------------------------------------ 工單

    def premise_record(self):
        """`works.premise_check` 解析後的物件（沒有就回 `None`）。"""
        row = self.conn.execute(
            "SELECT premise_check FROM works WHERE id = 'W-001'").fetchone()
        raw = row["premise_check"] if row else None
        if not raw:
            return None
        return json.loads(raw)

    def gaps(self):
        """最近一筆提交的缺口代碼。"""
        row = self.conn.execute(
            "SELECT gaps FROM submissions ORDER BY id DESC LIMIT 1").fetchone()
        return json.loads(row["gaps"] or "[]") if row else []

    def journal_count(self, op):
        row = self.conn.execute(
            "SELECT COUNT(*) AS n FROM journal WHERE op = ?", (op,)).fetchone()
        return int(row["n"])

    def issue_rows(self):
        return [dict(row) for row in self.conn.execute(
            "SELECT * FROM issues WHERE work_id = 'W-001'").fetchall()]

    # ------------------------------------------------------------ 走位

    def to_build(self):
        """走到**施工棒**（設計 → 驗收方式設計）。"""
        self.make_work()
        self.coordinator.tick()
        self.submit(workflow.DESIGN, self.design_payload(), "ses_thinker")
        self.submit(workflow.ACCEPTANCE_DESIGN, self.acceptance_payload(),
                    "ses_planner")
        self.assertEqual(workflow.BUILD, self.state())

    def bad_build_payload(self):
        """**少填自檢**的施工交件 → 只會被 `selfcheck.missing` 退。"""
        payload = self.build_payload()
        payload.pop("selfcheck")
        return payload

    def fail_build(self):
        """在施工棒退件一次。"""
        self.submit(workflow.BUILD, self.bad_build_payload(), "ses_worker")

    def premise_check_payload(self, verdict=VERDICT_WRONG,
                              evidence="在 `fbf_engine/engine.py` 裡找不到 "
                                       "_write_rejection_log 這個介面"):
        """**前提檢驗物件**（三鍵必填）。"""
        return {
            "premise": "原本假設 `fbf_engine/engine.py` 有 _write_rejection_log "
                       "這個函式可以用",
            "evidence": evidence,
            "verdict": verdict,
        }

    def complete_premise_check(self, verdict=VERDICT_WRONG):
        """附上前提檢驗的施工交件（通過 → 狀態變已檢驗）。"""
        payload = self.build_payload()
        payload["premise_check"] = self.premise_check_payload(verdict)
        self.submit(workflow.BUILD, payload, "ses_worker")

    def cycle_back_to_build(self):
        """**讓這張單回到施工棒**（裁決 → 重新檢討 → 驗收方式設計 → 施工）。

        為什麼需要：交件通過後工單就往下一棒走 → 同一道閘門要再失敗一次，
        得先讓它回到那一棒。
        """
        self.submit(workflow.VERIFY, self.verify_payload(), "ses_thinker")
        self.submit(workflow.ADJUDICATE,
                    {"action": "review", "diagnosis": "acceptance",
                     "remedy": "revise", "handoff": HANDOFF}, "ses_planner")
        self.submit(workflow.ACCEPTANCE_DESIGN, self.acceptance_payload(),
                    "ses_planner")
        self.assertEqual(workflow.BUILD, self.state())


class TestTrigger(PremiseHarness):
    """**案例 1、2**：什麼時候觸發、什麼時候不觸發。"""

    def test_第一次退件不觸發第二次退件觸發(self):
        """同一棒同一代碼：第 1 次退件不觸發，第 2 次退件觸發待檢驗。"""
        self.to_build()
        self.fail_build()
        self.assertFalse(self.premise_record(),
                         "第一次退件不該觸發前提檢驗")
        self.assertEqual(0, self.journal_count(JOURNAL_TRIGGERED))
        self.assertEqual([GAP_SELFCHECK], self.gaps())

        self.fail_build()
        record = self.premise_record()
        self.assertIsNotNone(record, "第二次退件要觸發前提檢驗")
        self.assertEqual("pending", record["status"])
        self.assertEqual(2, record["failure_count"])
        self.assertEqual(workflow.BUILD, record["gate_stage"])
        self.assertEqual(GAP_SELFCHECK, record["gap_code"])
        self.assertTrue(record["triggered_at"], "要記下觸發時間")
        self.assertEqual(1, self.journal_count(JOURNAL_TRIGGERED),
                         "觸發要寫一筆日誌")

    def test_同一棒兩個不同代碼各退一次不觸發(self):
        """同一棒、不同缺口代碼 → 各算各的，不合併。"""
        self.to_build()
        self.fail_build()
        payload = self.build_payload()
        payload["outputs"] = []
        self.submit(workflow.BUILD, payload, "ses_worker")
        self.assertEqual(["outputs.missing"], self.gaps())
        self.assertFalse(self.premise_record(),
                         "兩個不同代碼各一次 → 不觸發")
        self.assertEqual(0, self.journal_count(JOURNAL_TRIGGERED))
        # **反面對照**：同一個代碼累滿兩次 → 這時才觸發（證明是「逐代碼」計數）。
        self.fail_build()
        record = self.premise_record()
        self.assertIsNotNone(record, "同一代碼第二次 → 該觸發了")
        self.assertEqual(GAP_SELFCHECK, record["gap_code"])

    def test_不同棒同一代碼各退一次不觸發(self):
        """不同棒、同一缺口代碼 → 各算各的，不合併。"""
        self.make_work()
        self.coordinator.tick()
        payload = self.design_payload()
        payload.pop("handoff")
        self.submit(workflow.DESIGN, payload, "ses_thinker")
        self.assertEqual([GAP_HANDOFF], self.gaps())
        self.submit(workflow.DESIGN, self.design_payload(), "ses_thinker")

        payload = self.acceptance_payload()
        payload.pop("handoff")
        self.submit(workflow.ACCEPTANCE_DESIGN, payload, "ses_planner")
        self.assertEqual([GAP_HANDOFF], self.gaps())

        self.assertFalse(self.premise_record(),
                         "不同棒同一代碼各一次 → 不觸發")
        self.assertEqual(0, self.journal_count(JOURNAL_TRIGGERED))
        # **反面對照**：同一棒同一代碼累滿兩次 → 這時才觸發（證明是「逐棒」計數）。
        # 同一個階段要能**連續退兩次**才有第二次 —— 被退件的交件不推進工單狀態，
        # 所以工單還停在 `acceptance_design`，可以直接再交一次壞的。
        again = self.acceptance_payload()
        again.pop("handoff")
        self.submit(workflow.ACCEPTANCE_DESIGN, again, "ses_planner")
        record = self.premise_record()
        self.assertIsNotNone(record, "同一棒同一代碼第二次 → 該觸發了")
        self.assertEqual(workflow.ACCEPTANCE_DESIGN, record["gate_stage"])


class TestGuard(PremiseHarness):
    """**案例 3**：待檢驗狀態下交件要附前提檢驗，否則退件。"""

    def _to_pending(self):
        self.to_build()
        self.fail_build()
        self.fail_build()
        record = self.premise_record()
        self.assertIsNotNone(record, "第二次退件要觸發前提檢驗")
        self.assertEqual("pending", record["status"])

    def test_待檢驗時缺前提檢驗被退(self):
        """缺 `premise_check` → 退件 `work.premise_unchecked`。"""
        self._to_pending()
        self.submit(workflow.BUILD, self.build_payload(), "ses_worker")
        self.assertIn(GAP_PREMISE_UNCHECKED, self.gaps())
        self.assertEqual(workflow.BUILD, self.state(),
                         "被退 → 工單留在原棒")

    def test_證據沒有具體錨點被退(self):
        """附了但 `evidence` 沒有具體錨點 → 退件 `work.premise_unchecked`。"""
        self._to_pending()
        payload = self.build_payload()
        payload["premise_check"] = self.premise_check_payload(
            evidence="我看過了，那個介面確實不存在")
        self.submit(workflow.BUILD, payload, "ses_worker")
        self.assertIn(GAP_PREMISE_UNCHECKED, self.gaps())
        self.assertEqual(workflow.BUILD, self.state())

    def test_三欄齊全且證據有錨點通過且狀態變已檢驗(self):
        """三欄齊全 + 證據有錨點 → 通過，狀態變已檢驗且有檢驗時間。"""
        self._to_pending()
        self.complete_premise_check()
        self.assertNotIn(GAP_PREMISE_UNCHECKED, self.gaps())
        self.assertEqual(workflow.VERIFY, self.state(), "通過 → 工單往下一棒走")
        record = self.premise_record()
        self.assertEqual("done", record["status"])
        self.assertTrue(record["checked_at"], "檢驗完成要記時間")
        self.assertEqual(VERDICT_WRONG, record["verdict"])


class TestVerdictAndIssue(PremiseHarness):
    """**案例 4**：結論是「前提錯了」→ 引擎自動開問題單。"""

    def _to_pending(self):
        self.to_build()
        self.fail_build()
        self.fail_build()

    def test_結論前提錯了自動開問題單(self):
        """`premise_wrong` → 交件通過，**而且開一張問題單**給規劃者。"""
        self._to_pending()
        self.complete_premise_check(verdict=VERDICT_WRONG)
        self.assertNotIn(GAP_PREMISE_UNCHECKED, self.gaps())
        self.assertEqual(workflow.VERIFY, self.state())
        rows = self.issue_rows()
        self.assertEqual(1, len(rows), "前提錯了要自動開一張問題單")
        self.assertEqual("needs_decision", rows[0]["trigger_kind"])

    def test_結論前提對做法錯不開問題單(self):
        """`premise_right_execution_wrong` → 交件通過，**不開問題單**。"""
        self._to_pending()
        self.complete_premise_check(verdict=VERDICT_EXECUTION)
        self.assertNotIn(GAP_PREMISE_UNCHECKED, self.gaps())
        self.assertEqual(workflow.VERIFY, self.state())
        record = self.premise_record()
        self.assertEqual("done", record["status"])
        self.assertEqual(VERDICT_EXECUTION, record["verdict"])
        self.assertEqual([], self.issue_rows(),
                         "前提對、做法錯 → 不用開問題單")

    def test_前提錯了不會把整份交件退回(self):
        """**其他欄位照常驗證**：前提錯了不是整份退回的理由。"""
        self._to_pending()
        self.complete_premise_check(verdict=VERDICT_WRONG)
        self.assertNotIn(GAP_PREMISE_UNCHECKED, self.gaps())
        row = self.conn.execute(
            "SELECT build_result FROM works WHERE id = 'W-001'").fetchone()
        result = json.loads(row["build_result"] or "{}")
        self.assertTrue(result.get("outputs"), "施工結果照樣落表")
        self.assertEqual("done", self.premise_record()["status"],
                         "前提檢驗照樣記成已檢驗")


class TestRecount(PremiseHarness):
    """**案例 5**：已檢驗完成後，同一道閘門再失敗要**重新計數**。"""

    def test_已檢驗完成後同一道閘門再失敗要重新計數(self):
        """第一次再失敗不觸發；第二次再失敗才重新觸發並覆寫成新的待檢驗紀錄。"""
        self.to_build()
        self.fail_build()
        self.fail_build()
        record = self.premise_record()
        self.assertIsNotNone(record, "第二次退件要觸發前提檢驗")
        self.assertEqual("pending", record["status"])
        self.complete_premise_check()
        self.assertEqual("done", self.premise_record()["status"])

        # 回到施工棒 → 同一道閘門（`selfcheck.missing`）再失敗。
        self.cycle_back_to_build()
        self.fail_build()
        self.assertEqual("done", self.premise_record()["status"],
                         "已檢驗完成後再失敗一次 → 不重複觸發同一筆紀錄")
        self.assertEqual(1, self.journal_count(JOURNAL_TRIGGERED))

        self.fail_build()
        record = self.premise_record()
        self.assertEqual("pending", record["status"],
                         "新一輪失敗計滿兩次 → 再觸發")
        self.assertEqual(2, record["failure_count"])
        self.assertEqual(workflow.BUILD, record["gate_stage"])
        self.assertEqual(GAP_SELFCHECK, record["gap_code"])
        self.assertEqual(2, self.journal_count(JOURNAL_TRIGGERED))


class TestGapCodeContract(PremiseHarness):
    """**缺口代碼三件套**（§10.9 前言）：常數 ＋ 說明文字 ＋ 觸發處回傳。"""

    def test_缺口代碼有定義常數跟說明文字(self):
        """新缺口代碼要齊三件套：`workflow.py` 定義常數、`GAP_HINTS` 加說明。"""
        names = [name for name, value in vars(workflow).items()
                 if name.startswith("GAP_") and value == GAP_PREMISE_UNCHECKED]
        self.assertTrue(names, "要在 workflow.py 定義 %s 的常數" % GAP_PREMISE_UNCHECKED)
        self.assertIn(GAP_PREMISE_UNCHECKED, workflow.GAP_HINTS,
                      "要在 GAP_HINTS 加上說明文字")
        self.assertTrue((workflow.GAP_HINTS.get(GAP_PREMISE_UNCHECKED) or "").strip(),
                        "說明文字不能是空的")


if __name__ == "__main__":
    unittest.main()
