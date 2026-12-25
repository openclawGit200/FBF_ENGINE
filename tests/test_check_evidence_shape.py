"""**check 的 `evidence` 欄位：形狀契約要跟引擎其他地方的指紋慣例一致**（2026-12-25 DEC-059）。

**病根（live 實例 W-013，2026-12-25 14:57 停擺）**：PLANNER 交的三條 check 每一格都填滿了，
`evidence` 交的是指紋物件 `{path, size, sha256}`——那正是引擎其他地方的標準形
（build 的 `outputs`、verify 的 `results[].evidence` 都是這個形狀）。

但守衛用 `_text()` 判「有沒有填」→ **物件不是字串 → 回空字串 → 被當成沒填**
→ `check.field_missing` → 連退 4 次 → 觸發退件上限（3 次）
→ 那一棒被收掉、工單標「待人裁決」→ **工作流停在待人裁決，人看到的是一張不動的單**。

**更糟的是退件理由沒指出是哪一格**：角色只收到「有 check 缺欄位」，
可它每一格都填滿了 → 只能瞎猜（live 實測：連改 4 次，最後把 `layer` 改掉了）。

**同一個物件，兩個守衛講法不一致**：通用表單檢查（`_is_empty`）對非空物件是放行的，
專屬守衛卻說缺欄位 → 角色無論怎麼改都過不了。

**這個檔守四件事**：
1. 指紋物件的 `evidence` 要收（字串也要收——兩種形狀都合法）。
2. 物件沒有 `path` → 擋（沒有指紋錨點，等於沒填）。
3. 退件理由要**指名**哪一條 check 的哪一欄（角色才知道要改哪裡）。
4. 同一個缺口代碼只報一次（不要三個一樣的代碼，看起來像壞掉三次）。
"""
from __future__ import annotations

import json
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from fbf_engine import platform, workflow  # noqa: E402
from tests.test_fbf_engine import Harness  # noqa: E402

#: 引擎其他地方的檔案指紋形狀（build 的 outputs、verify 的 results[].evidence）。
FINGERPRINT = {"path": "out.txt", "size": 5, "sha256": "a" * 64}


def check(check_id="AC-01", **over):
    item = {
        "id": check_id,
        "requirement_id": "R-001",
        "method": "跑測試",
        "scope": "全部",
        "threshold": "100%",
        "evidence": "out.txt",
        "required": True,
        "execution_kind": "test",
    }
    item.update(over)
    return item


class EvidenceShapeHarness(Harness):
    """共用輔助：走完 design → acceptance_design，看退件結果與退件理由。"""

    def setUp(self):
        super().setUp()
        self.sent = []

        def _capture(*args, **kwargs):
            text = kwargs.get("text", "")
            if not text and len(args) > 2:
                text = args[2]
            self.sent.append(text)
            return {"state": "queued", "channel": "test"}

        platform.send_to_session = _capture

    def design(self):
        self.make_work()
        self.coordinator.tick()
        self.submit(workflow.DESIGN, self.design_payload(), "ses_thinker")

    def declare(self, checks):
        payload = self.acceptance_payload()
        payload["checks"] = checks
        self.submit(workflow.ACCEPTANCE_DESIGN, payload, "ses_planner")
        return self.last_gaps()

    def last_gaps(self):
        row = self.conn.execute(
            "SELECT gaps FROM submissions ORDER BY id DESC LIMIT 1").fetchone()
        return (row["gaps"] or "") if row else ""

    def last_details(self):
        """退件的逐欄位解說（角色真正讀到的那份）。"""
        row = self.conn.execute(
            "SELECT details FROM rejection_log ORDER BY id DESC LIMIT 1").fetchone()
        return json.loads(row["details"] or "[]") if row else []


class TestEvidenceShape(EvidenceShapeHarness):
    """第 1、2 件事：`evidence` 的兩種形狀都合法，沒 path 才擋。"""

    def test_指紋物件的evidence要收(self):
        """**live 病根**：照引擎的指紋慣例交物件 → 不該被退。"""
        self.design()
        gaps = self.declare([check(evidence=dict(FINGERPRINT))])
        self.assertNotIn(workflow.GAP_CHECK_FIELD_MISSING, gaps)
        self.assertEqual(self.state(), workflow.BUILD)

    def test_字串的evidence也要收(self):
        """字串形狀本來就合法——不能因為修物件就弄壞字串。"""
        self.design()
        gaps = self.declare([check(evidence="out.txt 的雜湊")])
        self.assertNotIn(workflow.GAP_CHECK_FIELD_MISSING, gaps)
        self.assertEqual(self.state(), workflow.BUILD)

    def test_物件沒有path要擋(self):
        """沒有 `path` ＝沒有指紋錨點 ＝ 等於沒填 → 擋。"""
        self.design()
        gaps = self.declare([check(evidence={"size": 5, "sha256": "a" * 64})])
        self.assertIn(workflow.GAP_CHECK_FIELD_MISSING, gaps)

    def test_存進去的evidence不丟資訊(self):
        """物件形狀要**存得起來**（TEXT 欄存 JSON，不丟 path 與雜湊）。"""
        self.design()
        self.declare([check(evidence=dict(FINGERPRINT))])
        stored = workflow.current_checks(self.conn, "W-001")["AC-01"]["evidence"]
        self.assertIn("out.txt", stored)
        self.assertIn("sha256", stored)

    def test_同一個缺口代碼只報一次(self):
        """三條 check 各缺一格 → **一個**缺口代碼（不是三個一樣的）。"""
        self.design()
        gaps = self.declare([check("AC-01", evidence={"size": 1}),
                             check("AC-02", evidence={"size": 1}),
                             check("AC-03", evidence={"size": 1})])
        self.assertEqual(gaps.count(workflow.GAP_CHECK_FIELD_MISSING), 1)


class TestRejectionSaysWhichField(EvidenceShapeHarness):
    """第 3 件事：退件理由要指名「哪一條 check 的哪一欄」。"""

    def test_退件理由要指名evidence(self):
        """**live 病根之二**：角色每一格都填滿了，卻只被告知「缺欄位」→ 只能瞎猜。"""
        self.design()
        self.declare([check(evidence={"size": 5, "sha256": "a" * 64})])
        details = self.last_details()
        fields = [d.get("field") for d in details]
        self.assertIn("AC-01.evidence", fields)
        detail = [d for d in details if d.get("field") == "AC-01.evidence"][0]
        self.assertIn("path", detail.get("standard") or "")
        self.assertIn("形狀不對", detail.get("problem") or "")

    def test_退件理由要指名其他欄位(self):
        """同一個洞：其他字串欄位填了非字串，也要指名（不然角色一樣猜不到）。"""
        self.design()
        self.declare([check(scope=12345)])
        fields = [d.get("field") for d in self.last_details()]
        self.assertIn("AC-01.scope", fields)

    def test_兩個守衛對同一份契約講法一致(self):
        """**live 病根之三**：通用表單檢查與專屬守衛對同一個物件要講法一致。

        以前：指紋物件在通用檢查是「有填」、在專屬守衛是「缺欄位」→
        角色無論怎麼改都過不了。
        """
        self.design()
        payload = self.acceptance_payload()
        payload["checks"] = [check(evidence=dict(FINGERPRINT))]
        form_details = workflow.explain_form(workflow.ACCEPTANCE_DESIGN, payload)
        self.assertEqual([d for d in form_details
                          if d.get("field", "").endswith(".evidence")], [])
        self.declare(payload["checks"])
        self.assertNotIn(workflow.GAP_CHECK_FIELD_MISSING, self.last_gaps())


if __name__ == "__main__":
    unittest.main()
