"""**10.9.12 給人看的決策文件格式**（2027-01-01 完整規劃 §10.9.12）。

**病根**：要人拍板的文件寫太長，人就不看；不看就亂拍。
所以**字數預算寫死**：預算＝決策筆數 × 300 ＋ 風險筆數 × 100，總上限 2000 字。
超支退件，逼提出者先刪到重點。

**本檔守五件事**（照 10.9.12 的測試案例逐條寫，不刪減）：

1. 一項決策一項風險 → 預算 **400 字**；實際字數在預算內通過；
   **超過 400 字被退**（`human_doc.over_budget`）並寫明超多少。
2. **十項決策 → 預算封頂 2000 字**；實際 **2001 字被退**；**恰好 2000 字通過**。
3. **圖表 3 個被退**（`human_doc.over_budget`）；**圖表 2 個通過**。
4. 需要人的條款**缺決策文件被退**（`human_doc.missing`）；
   模板**缺建議欄位被退並指名**。
5. 把長文塞進 `needs_user` 自由文字使總字數超支 → 被退；
   **不涉及人的條款不附決策文件通過**。

**契約（本檔假設實作者照這份實作）**：

- 缺口代碼字串：`human_doc.over_budget`、`human_doc.missing`
  → `workflow.py` 定義 `GAP_*` 常數 ＋ `workflow.GAP_HINTS` 有非空說明。
- **交件欄位**：條款物件加 `human_doc`，模板形狀寫死：
  - `ask`：字串，一句話；
  - `decisions`：陣列，至少 1 筆，每筆 `title`／`detail`／`recommendation`
    三鍵必填非空；
  - `risks`：陣列，可空，每筆 `title`／`detail` 必填非空；
  - `charts`：陣列，可空，每筆 `title`／`kind`，**最多 2 筆**。
- **字數**：Python 字串長度（Unicode 字元數，空白與標點都算）；
  `ask` ＋ 每筆決策三欄 ＋ 每筆風險兩欄 ＋ 條款 `needs_user` 自由文字；
  **圖表標題不計字數**。
- **預算**：`min(決策筆數 × 300 ＋ 風險筆數 × 100, 2000)`。
- **適用範圍**：新交的條款只要宣告需要人（`needs_user` 非空）
  或待人測（`execution_kind` 是待人測值）就必須附 `human_doc`；
  不涉及人的條款不要求，附了也照預算驗。
- **落點**：驗收設計守衛（與 `check.needs_user_with_test` 同一處）；
  條款落表時整份 JSON 存進 `checks.human_doc`。
"""
from __future__ import annotations

import json
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from fbf_engine import engine, workflow  # noqa: E402
from tests.test_fbf_engine import Harness  # noqa: E402

#: **守衛代碼**（斷言字串，不斷言 Python 常數名）。
GAP_OVER_BUDGET = "human_doc.over_budget"
GAP_MISSING = "human_doc.missing"

#: 預算公式（寫死）。
DECISION_BUDGET = 300
RISK_BUDGET = 100
BUDGET_CAP = 2000

#: 圖表上限（寫死）。
CHART_LIMIT = 2


# ------------------------------------------------------------ 字數與預算

def human_doc_chars(doc, needs_user=""):
    """**實際字數**（10.9.12 寫死）。

    ＝ `ask` ＋ 每筆決策的 `title`／`detail`／`recommendation`
    ＋ 每筆風險的 `title`／`detail` ＋ 條款 `needs_user` 自由文字。
    **圖表標題不計字數**；用 Python 字串長度（空白與標點都算）。
    """
    total = len(str(doc.get("ask") or ""))
    for item in doc.get("decisions") or []:
        for key in ("title", "detail", "recommendation"):
            total += len(str(item.get(key) or ""))
    for item in doc.get("risks") or []:
        for key in ("title", "detail"):
            total += len(str(item.get(key) or ""))
    total += len(str(needs_user or ""))
    return total


def human_doc_budget(doc):
    """**預算**（10.9.12 寫死）：決策 × 300 ＋ 風險 × 100，總上限 2000。"""
    decisions = len(doc.get("decisions") or [])
    risks = len(doc.get("risks") or [])
    return min(decisions * DECISION_BUDGET + risks * RISK_BUDGET, BUDGET_CAP)


def build_doc(decisions=1, risks=0, charts=0, total_chars=None):
    """做一份決策文件；`total_chars` 給的話**剛好**做成那麼多字。"""
    doc = {"ask": "請拍板要不要上線", "decisions": [], "risks": [], "charts": []}
    for index in range(decisions):
        doc["decisions"].append({
            "title": "決策%d" % (index + 1),
            "detail": "說明",
            "recommendation": "建議選甲",
        })
    for index in range(risks):
        doc["risks"].append({
            "title": "風險%d" % (index + 1),
            "detail": "會怎樣",
        })
    for index in range(charts):
        doc["charts"].append({
            "title": "圖表%d（標題不計字數）" % (index + 1),
            "kind": "bar",
        })
    if total_chars is not None:
        pad = total_chars - human_doc_chars(doc)
        if pad < 0:
            raise ValueError("底線字數已經超過目標：%d" % human_doc_chars(doc))
        doc["decisions"][0]["detail"] = (
            doc["decisions"][0]["detail"] + "字" * pad)
    return doc


# ------------------------------------------------------------ 條款

def human_clause(check_id="AC-01", **over):
    """一條**要人拍板**的條款（待人測 → 必須附決策文件）。"""
    item = {
        "id": check_id,
        "requirement_id": "R-001",
        "method": "跑測試",
        "scope": "全部",
        "threshold": "100%",
        "evidence": "out.txt",
        "required": True,
        "execution_kind": "manual",
        "manual_needs": "一個可收信的信箱",
        "manual_how": "寄一封信，確認收件匣收到",
        "needs_user": "",
        "input_ticket_id": "",
    }
    item.update(over)
    return item


def plain_clause(check_id="AC-01", **over):
    """一條**不涉及人**的條款（不要求決策文件）。"""
    item = {
        "id": check_id,
        "requirement_id": "R-001",
        "method": "跑測試",
        "scope": "全部",
        "threshold": "100%",
        "evidence": "out.txt",
        "required": True,
        "execution_kind": "test",
        "needs_user": "",
    }
    item.update(over)
    return item


class HumanDocHarness(Harness):
    """共用沙盤：走到驗收設計、宣告條款、看退件理由。"""

    def setUp(self):
        super().setUp()
        # **規格 5.1a**：要人給資料的條款要掛手工準備票 → fixture 補一張票。
        self.ticket_id = engine.create_ticket(
            self.conn, "", "task", "要人給的資料", "資料放哪裡？",
            session_id="ses_planner", requirement_id="R-001")["ticket_id"]
        self.make_work()
        self.coordinator.tick()
        self.submit(workflow.DESIGN, self.design_payload(), "ses_thinker")

    def declare(self, clauses):
        """在**驗收設計**那一棒交條款。"""
        payload = self.acceptance_payload()
        payload["checks"] = clauses
        _, report = self.submit(workflow.ACCEPTANCE_DESIGN, payload, "ses_planner")
        return report

    def last_gaps(self):
        """最近一筆被退的交件的缺口代碼。"""
        row = self.conn.execute(
            "SELECT gaps FROM submissions WHERE status = 'rejected'"
            " ORDER BY id DESC LIMIT 1").fetchone()
        return json.loads(row["gaps"] or "[]") if row else []

    def rejection_text(self):
        """退件紀錄裡的人可讀文字（理由 ＋ 逐欄位解說）。"""
        row = self.conn.execute(
            "SELECT reason, details FROM rejection_log ORDER BY id DESC LIMIT 1"
        ).fetchone()
        if row is None:
            return ""
        return "%s %s" % (row["reason"] or "", row["details"] or "")

    def stored_human_doc(self, check_id="AC-01"):
        """`checks.human_doc` 落表的那一欄。"""
        row = self.conn.execute(
            "SELECT human_doc FROM checks WHERE work_id = 'W-001' AND id = ?",
            (check_id,)).fetchone()
        return row["human_doc"] if row else None


class TestBudgetFormula(HumanDocHarness):
    """**案例 1**：一項決策一項風險 → 預算 400 字。"""

    def test_一項決策一項風險的預算是四百字(self):
        """預算公式：決策 × 300 ＋ 風險 × 100。"""
        self.assertEqual(400, human_doc_budget(build_doc(decisions=1, risks=1)))

    def test_字數在預算內通過(self):
        """實際字數剛好 400（等於預算不算超）→ 放行，並落表。"""
        doc = build_doc(decisions=1, risks=1, total_chars=400)
        report = self.declare([human_clause(human_doc=doc)])
        self.assertTrue(report["applied"], "剛好在預算內還被退：%s" % report)
        self.assertNotIn(GAP_OVER_BUDGET, self.last_gaps())
        self.assertTrue(self.stored_human_doc(),
                        "決策文件要存進 checks.human_doc")

    def test_超過四百字被退並寫明超多少(self):
        """實際字數 401 → 退件 `human_doc.over_budget`，且寫明字數。"""
        doc = build_doc(decisions=1, risks=1, total_chars=401)
        report = self.declare([human_clause(human_doc=doc)])
        self.assertTrue(report["rejected"], "超支還放行：%s" % report)
        self.assertIn(GAP_OVER_BUDGET, self.last_gaps())
        text = self.rejection_text()
        self.assertIn("400", text, "退件要寫明預算字數")
        self.assertIn("401", text, "退件要寫明實際字數")


class TestBudgetCap(HumanDocHarness):
    """**案例 2**：十項決策 → 預算封頂 2000 字。"""

    def test_十項決策的預算封頂兩千字(self):
        """決策 × 300 會超過 2000 → 取兩者較小值。"""
        self.assertEqual(2000, human_doc_budget(build_doc(decisions=10, risks=0)))

    def test_實際兩千零一字被退(self):
        """實際 2001 字 → 退件 `human_doc.over_budget`。"""
        doc = build_doc(decisions=10, risks=0, total_chars=2001)
        report = self.declare([human_clause(human_doc=doc)])
        self.assertTrue(report["rejected"], "2001 字還放行：%s" % report)
        self.assertIn(GAP_OVER_BUDGET, self.last_gaps())

    def test_恰好兩千字通過(self):
        """實際 2000 字（等於預算）→ 放行。"""
        doc = build_doc(decisions=10, risks=0, total_chars=2000)
        report = self.declare([human_clause(human_doc=doc)])
        self.assertTrue(report["applied"], "恰好 2000 字還被退：%s" % report)


class TestChartLimit(HumanDocHarness):
    """**案例 3**：圖表至多 2 個。"""

    def test_圖表三個被退(self):
        """圖表 3 個 → 退件 `human_doc.over_budget`。"""
        doc = build_doc(decisions=1, risks=0, charts=3)
        report = self.declare([human_clause(human_doc=doc)])
        self.assertTrue(report["rejected"], "三個圖表還放行：%s" % report)
        self.assertIn(GAP_OVER_BUDGET, self.last_gaps())
        text = self.rejection_text()
        self.assertTrue("圖" in text or "chart" in text.lower(),
                        "退件要說明圖表幾個：%s" % text)

    def test_圖表兩個通過(self):
        """圖表 2 個 → 放行（圖表標題不計字數）。"""
        doc = build_doc(decisions=1, risks=0, charts=2)
        report = self.declare([human_clause(human_doc=doc)])
        self.assertTrue(report["applied"], "兩個圖表還被退：%s" % report)


class TestMissingHumanDoc(HumanDocHarness):
    """**案例 4**：需要人的條款必須附決策文件。"""

    def test_需要人的條款缺決策文件被退(self):
        """待人測條款沒附 `human_doc` → 退件 `human_doc.missing`。"""
        report = self.declare([human_clause()])
        self.assertTrue(report["rejected"], "缺決策文件還放行：%s" % report)
        self.assertIn(GAP_MISSING, self.last_gaps())

    def test_模板缺建議欄位被退並指名(self):
        """決策少了 `recommendation` → 退件並**指名缺哪個鍵**。"""
        doc = build_doc(decisions=1, risks=0)
        del doc["decisions"][0]["recommendation"]
        report = self.declare([human_clause(human_doc=doc)])
        self.assertTrue(report["rejected"], "模板缺欄位還放行：%s" % report)
        self.assertIn(GAP_MISSING, self.last_gaps())
        self.assertIn("recommendation", self.rejection_text(),
                      "退件要指名缺哪個鍵")


class TestNoEscapeThroughNeedsUser(HumanDocHarness):
    """**案例 5**：不准把長文塞進自由文字繞過預算。"""

    def test_把長文塞進需要人說明欄位被退(self):
        """`needs_user` 的字數算進預算 → 塞長文一樣超支。"""
        long_text = "長" * 500
        doc = build_doc(decisions=1, risks=0)
        clause = human_clause(human_doc=doc, needs_user=long_text,
                              input_ticket_id=self.ticket_id)
        report = self.declare([clause])
        self.assertTrue(report["rejected"], "塞自由文字還放行：%s" % report)
        self.assertIn(GAP_OVER_BUDGET, self.last_gaps())

    def test_不涉及人的條款不附決策文件通過(self):
        """不涉及人的條款 → 不要求決策文件。"""
        report = self.declare([plain_clause()])
        self.assertTrue(report["applied"], "不涉及人的條款被擋：%s" % report)
        self.assertNotIn(GAP_MISSING, self.last_gaps())


class TestGapCodeContract(HumanDocHarness):
    """**缺口代碼三件套**（§10.9 前言）：常數 ＋ 說明文字 ＋ 觸發處回傳。"""

    def test_缺口代碼有定義常數跟說明文字(self):
        """新缺口代碼要齊三件套：`workflow.py` 定義常數、`GAP_HINTS` 加說明。"""
        for code in (GAP_OVER_BUDGET, GAP_MISSING):
            names = [name for name, value in vars(workflow).items()
                     if name.startswith("GAP_") and value == code]
            self.assertTrue(names, "要在 workflow.py 定義 %s 的常數" % code)
            self.assertIn(code, workflow.GAP_HINTS, "要在 GAP_HINTS 加上說明文字")
            self.assertTrue((workflow.GAP_HINTS.get(code) or "").strip(),
                            "說明文字不能是空的：%s" % code)


if __name__ == "__main__":
    unittest.main()
