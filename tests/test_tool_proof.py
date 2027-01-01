"""**10.9.2 先手工做第一個再造工具**（2027-01-01 完整規劃 §10.9.2）。

**病根**：復用工具要先有一個**手工做完的實例**，再把做法抽成工具；
沒有實例就先寫通用工具，多半抽錯抽象。
→ 登記工具時要附**第一個實例**與**重跑結果**；**未證明不得標已驗證**。

**本檔的案例清單照 10.9.2 逐條寫（不刪減）**：

1. 標已驗證但缺 `proof_unit` 被退（`tool.proof_missing`）；只給實例、缺重跑結果被退。
2. 重跑結果 `exit_code` 非 0 被退；形狀缺鍵被退；實例指向 `tests/` 底下的檔案被退。
3. 實例與重跑結果齊全且結束碼為 0 → 標已驗證通過，兩欄位落表。
4. 不附證明 → 登記為未驗證通過；之後補齊證明 → 標已驗證通過。

**契約（本檔假設實作者照這份實作）**：

- 交件欄位：結案交件頂層 `reusable_tools` 陣列，每筆
  `{name, interface, location}` ＋ 選填 `verified`、`proof_unit`、`proof_rerun_result`。
- `reusable_tools.proof_unit`：TEXT（第一個手工實例：做了什麼、在哪裡，一句話加路徑）。
  **不指向工具自己的測試檔**（字串含 `tests/` 或檔名以 `test_` 開頭＝充數）。
- `reusable_tools.proof_rerun_result`：TEXT（JSON 字串），
  形狀寫死 `{command, exit_code, ran_at, output_digest}`，四鍵必填、`exit_code` 是整數。
- 守衛代碼：`tool.proof_missing`（標已驗證卻缺實例／缺重跑結果／實例是測試檔／
  重跑結果形狀不對／結束碼非 0）；**標未驗證不要求這兩個欄位**。
- `verified` 由引擎依驗收結果決定（8.8a）；本檔的「已驗證」情境一律搭配
  **驗收全過**的工單，「未驗證」情境搭配**驗收沒有自動結果**的工單
  （待人測條款 → 總判 pass 但驗收未全過）。
"""
from __future__ import annotations

import json
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from fbf_engine import workflow  # noqa: E402
from tests.test_fbf_engine import HANDOFF, Harness, human_doc  # noqa: E402

#: **守衛代碼**（斷言字串，不斷言 Python 常數名）。
GAP_PROOF_MISSING = "tool.proof_missing"

#: 第一個手工實例（**不得指向測試檔**）。
PROOF_UNIT = "第一個手工實例：手動跑過 `alpha_tool.run()` 一次，輸出與預期相符"

#: 重跑結果（四鍵必填）。
PROOF_RERUN = {
    "command": "python3.10 -m alpha_tool",
    "exit_code": 0,
    "ran_at": "2027-01-01T10:00:00",
    "output_digest": "sha256:0f1e2d",
}

#: 一條待人測條款（驗收沒有自動結果 → 驗收未全過）。
MANUAL_CHECK = {
    "id": "AC-01",
    "requirement_id": "R-001",
    "method": "用真實信箱收一封信",
    "scope": "寄信模組",
    "threshold": "收到信",
    "evidence": "寄測試信（由人測時補截圖）",
    "required": True,
    "execution_kind": "manual",
    "manual_needs": "一個可收信的信箱（密碼走環境變數）",
    "manual_how": "在後台按「寄測試信」，確認收件匣收到",
    "needs_user": "",
    # **10.9.12：待人測條款也要附決策文件**。
    "human_doc": human_doc(),
}


class ToolHarness(Harness):
    """共用沙盤：走到裁決棒、登記工具、看最近一次退件。"""

    def gaps(self):
        row = self.conn.execute(
            "SELECT gaps FROM submissions ORDER BY id DESC LIMIT 1").fetchone()
        return json.loads(row["gaps"] or "[]") if row else []

    def tool_row(self, name):
        row = self.conn.execute(
            "SELECT * FROM reusable_tools WHERE name = ?", (name,)).fetchone()
        return dict(row) if row else None

    def tool_names(self):
        return [row["name"] for row in self.conn.execute(
            "SELECT name FROM reusable_tools ORDER BY id").fetchall()]

    # ------------------------------------------------------------ 走位

    def to_adjudicate(self, manual_only=False):
        """走到**裁決棒**。

        `manual_only=True` → 驗收條款全是待人測（總判 pass，但驗收沒有自動結果）。
        """
        self.make_work()
        self.coordinator.tick()
        self.submit(workflow.DESIGN, self.design_payload(), "ses_thinker")
        payload = self.acceptance_payload()
        if manual_only:
            payload["checks"] = [MANUAL_CHECK]
            self.submit(workflow.ACCEPTANCE_DESIGN, payload, "ses_planner")
            self.submit(workflow.BUILD,
                        self.build_payload(cases_ran=0, execution_kind="manual"),
                        "ses_worker")
            self.submit(workflow.VERIFY,
                        self.verify_payload(results=[], cases_ran=0),
                        "ses_thinker")
        else:
            self.submit(workflow.ACCEPTANCE_DESIGN, payload, "ses_planner")
            self.submit(workflow.BUILD, self.build_payload(), "ses_worker")
            self.submit(workflow.VERIFY, self.verify_payload(), "ses_thinker")
        self.assertEqual(workflow.ADJUDICATE, self.state())

    def tool_entry(self, name="測試用工具甲", verified=1, **over):
        """**工具登記的一筆**（名稱／介面／位置 ＋ 選填的驗證欄位）。"""
        entry = {
            "name": name,
            "interface": "輸入一段文字，輸出整理好的清單；用法：呼叫 alpha_tool.run(text)",
            "location": "alpha_tool",
            "verified": verified,
        }
        entry.update(over)
        return entry

    def close_payload(self, tools, **over):
        payload = {"action": "close", "close_reason": "驗收已通過",
                   "handoff": HANDOFF, "reusable_tools": list(tools)}
        payload.update(over)
        return payload

    def close_with(self, tools):
        return self.submit(workflow.ADJUDICATE, self.close_payload(tools),
                            "ses_planner")


class TestMissingProof(ToolHarness):
    """**案例 1**：標已驗證卻沒附證明 → 退件。"""

    def test_標已驗證但缺實例被退(self):
        """標已驗證、缺 `proof_unit` → `tool.proof_missing`。"""
        self.to_adjudicate()
        entry = self.tool_entry()
        entry["proof_rerun_result"] = dict(PROOF_RERUN)
        self.close_with([entry])
        self.assertIn(GAP_PROOF_MISSING, self.gaps())
        self.assertNotEqual(workflow.CLOSED, self.state())
        self.assertEqual([], self.tool_names(), "被退 → 不該落表")

    def test_只給實例缺重跑結果被退(self):
        """有實例、缺 `proof_rerun_result` → `tool.proof_missing`。"""
        self.to_adjudicate()
        entry = self.tool_entry()
        entry["proof_unit"] = PROOF_UNIT
        self.close_with([entry])
        self.assertIn(GAP_PROOF_MISSING, self.gaps())
        self.assertNotEqual(workflow.CLOSED, self.state())


class TestBadProof(ToolHarness):
    """**案例 2**：證明形狀不對 → 退件。"""

    def test_重跑結果結束碼非零被退(self):
        """`exit_code` 不是 0 → `tool.proof_missing`。"""
        self.to_adjudicate()
        rerun = dict(PROOF_RERUN)
        rerun["exit_code"] = 1
        entry = self.tool_entry()
        entry["proof_unit"] = PROOF_UNIT
        entry["proof_rerun_result"] = rerun
        self.close_with([entry])
        self.assertIn(GAP_PROOF_MISSING, self.gaps())

    def test_重跑結果形狀缺鍵被退(self):
        """重跑結果缺鍵（四鍵必填）→ `tool.proof_missing`。"""
        self.to_adjudicate()
        rerun = dict(PROOF_RERUN)
        rerun.pop("output_digest")
        entry = self.tool_entry()
        entry["proof_unit"] = PROOF_UNIT
        entry["proof_rerun_result"] = rerun
        self.close_with([entry])
        self.assertIn(GAP_PROOF_MISSING, self.gaps())

    def test_實例指向測試檔被退(self):
        """實例指向 `tests/` 底下的檔案（＝充數）→ `tool.proof_missing`。"""
        self.to_adjudicate()
        entry = self.tool_entry()
        entry["proof_unit"] = "第一個手工實例在 `tests/test_alpha_tool.py` 裡"
        entry["proof_rerun_result"] = dict(PROOF_RERUN)
        self.close_with([entry])
        self.assertIn(GAP_PROOF_MISSING, self.gaps())
        self.assertNotEqual(workflow.CLOSED, self.state())


class TestValidProof(ToolHarness):
    """**案例 3**：實例與重跑結果齊全 → 標已驗證通過、兩欄位落表。"""

    def test_證明齊全標已驗證通過且兩欄位落表(self):
        """`exit_code` 為 0、四鍵齊全、實例不是測試檔 → 通過並落表。"""
        self.to_adjudicate()
        entry = self.tool_entry()
        entry["proof_unit"] = PROOF_UNIT
        entry["proof_rerun_result"] = dict(PROOF_RERUN)
        self.close_with([entry])
        self.assertNotIn(GAP_PROOF_MISSING, self.gaps())
        self.assertEqual(workflow.CLOSED, self.state())
        row = self.tool_row("測試用工具甲")
        self.assertIsNotNone(row, "工具要落表")
        self.assertEqual(PROOF_UNIT, row["proof_unit"])
        rerun = json.loads(row["proof_rerun_result"] or "{}")
        for key, value in PROOF_RERUN.items():
            self.assertEqual(value, rerun.get(key),
                             "重跑結果要四鍵齊全：%s" % key)
        self.assertEqual(1, int(row["verified"]), "驗收全過 → 標已驗證")


class TestUnverifiedThenVerified(ToolHarness):
    """**案例 4**：不附證明只能登記為未驗證；補齊證明才標已驗證。"""

    def test_不附證明登記為未驗證通過(self):
        """標未驗證 → 不要求實例與重跑結果，登記照常通過。"""
        self.to_adjudicate(manual_only=True)
        self.close_with([self.tool_entry(name="測試用工具甲", verified=0)])
        self.assertNotIn(GAP_PROOF_MISSING, self.gaps())
        self.assertEqual(workflow.CLOSED, self.state())
        row = self.tool_row("測試用工具甲")
        self.assertIsNotNone(row, "工具要落表")
        self.assertEqual(0, int(row["verified"]),
                         "沒附證明 → 只能登記為未驗證")

    def test_補齊證明後標已驗證通過(self):
        """附齊實例與重跑結果 → 標已驗證通過，兩欄位落表。"""
        self.to_adjudicate()
        entry = self.tool_entry(name="測試用工具乙")
        entry["proof_unit"] = PROOF_UNIT
        entry["proof_rerun_result"] = dict(PROOF_RERUN)
        self.close_with([entry])
        self.assertNotIn(GAP_PROOF_MISSING, self.gaps())
        self.assertEqual(workflow.CLOSED, self.state())
        row = self.tool_row("測試用工具乙")
        self.assertIsNotNone(row, "工具要落表")
        self.assertEqual(1, int(row["verified"]))
        self.assertEqual(PROOF_UNIT, row["proof_unit"])


class TestGapCodeContract(ToolHarness):
    """**缺口代碼三件套**（§10.9 前言）：常數 ＋ 說明文字 ＋ 觸發處回傳。"""

    def test_缺口代碼有定義常數跟說明文字(self):
        """新缺口代碼要齊三件套：`workflow.py` 定義常數、`GAP_HINTS` 加說明。"""
        names = [name for name, value in vars(workflow).items()
                 if name.startswith("GAP_") and value == GAP_PROOF_MISSING]
        self.assertTrue(names, "要在 workflow.py 定義 %s 的常數" % GAP_PROOF_MISSING)
        self.assertIn(GAP_PROOF_MISSING, workflow.GAP_HINTS,
                      "要在 GAP_HINTS 加上說明文字")
        self.assertTrue((workflow.GAP_HINTS.get(GAP_PROOF_MISSING) or "").strip(),
                        "說明文字不能是空的")


if __name__ == "__main__":
    unittest.main()
