"""**10.9.10 刪文件前先強制**（2027-01-01 完整規劃 §10.9.10）。

**病根**：文件裡的約定**不是**強制機制。代理會照著文件抄，
文件一刪，約定就跟著沒了，同型錯誤換個寫法就回來。
所以**刪文件之前，先確認約定已經變成守衛、靜態檢查規則或測試**。

**本檔守五件事**（照 10.9.10 的測試案例逐條寫，不刪減）：

1. 刪文件判定缺強制機制編號 → 退件 `cleanup.doc_delete_no_enforcement`
   並**指名是哪份文件**。
2. 附上**已存在的缺口代碼**通過；附上**不存在的代碼**被退；
   附上**存在的測試檔案路徑**通過；附上**不存在的測試路徑**被退。
3. **刪程式檔案**不適用本守衛（照既有清除規則處理）；
   **保留判定**不要求強制機制編號。
4. 舊路徑清除申報（10.9.3）刪的是文件且缺編號被退；附編號通過。
5. 附上 `lint_rules` 登記表裡的**規則編號**也要能通過。

**契約（本檔假設實作者照這份實作）**：

- 缺口代碼字串：`cleanup.doc_delete_no_enforcement`
  → `workflow.py` 定義 `GAP_*` 常數 ＋ `workflow.GAP_HINTS` 有非空說明。
- **交件欄位**：清除紀錄的**逐處判定**（`judgments` 每筆）加鍵
  `enforcement_id`（字串：缺口代碼／規則編號／測試檔案路徑三選一）。
- **文件判準**：路徑以 `.md` 或 `.txt` 結尾 → 就是刪文件
  （判定物件的「種類欄位標明是文件」是同一條判準的另一個入口）。
- **查得到判準**（任一成立就算有強制機制）：
  是 `workflow.py` 已定義的缺口代碼；是靜態檢查規則登記表（`lint_rules`）
  裡存在的規則編號；是專案根目錄內**存在的**測試檔案路徑。
- **落點**：7.5b 的清除紀錄守衛（`workflow.check_cleanup_record`）
  與 10.9.3 的舊路徑清除申報驗證；
  引擎層入口 `engine.Coordinator.report_error_cleanup(...)`
  回傳 `ok`／`code`／`gaps`／`message`／`details`。
"""
from __future__ import annotations

import json
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from fbf_engine import project, store, workflow  # noqa: E402
from tests.test_fbf_engine import Harness  # noqa: E402

#: **守衛代碼**（斷言字串，不斷言 Python 常數名）。
GAP_DOC_DELETE_NO_ENFORCEMENT = "cleanup.doc_delete_no_enforcement"

#: 拿來當「被刪的文件」的路徑（文件判準：`.md`／`.txt` 結尾）。
DOC_PATH = "docs/guide.md"

#: 拿來當「被刪的程式檔案」的路徑（**不適用**本守衛）。
CODE_PATH = "src/app.py"

#: 專案根目錄內**存在的**測試檔案（當強制機制編號用）。
TEST_GUARD_PATH = "tests/test_doc_guard.py"

#: 專案根目錄內**不存在**的測試檔案路徑。
MISSING_TEST_PATH = "tests/test_never_written.py"


class DocDeleteHarness(Harness):
    """共用沙盤：交清除紀錄（7.5b）、走施工棒（10.9.3）、看退件理由。"""

    # ------------------------------------------------------------ 檔案

    def make_file(self, relative):
        """在專案根目錄底下造出那個檔案。"""
        path = os.path.join(self.tmp, relative)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as handle:
            handle.write("# 測試用檔案\n")
        return path

    def remove_file(self, relative):
        path = os.path.join(self.tmp, relative)
        if os.path.exists(path):
            os.remove(path)

    # ------------------------------------------------------------ 清除紀錄

    def judgment(self, location, verdict="clean",
                 reason="這份是同一個錯誤的示例", **over):
        """**逐處判定**（7.5a 的形狀：`location`／`verdict`／`reason`）。

        判定物件的「路徑」放在 `location`；同時放一份 `path`，
        讓實作者不管讀哪個鍵都拿得到同一個路徑。
        """
        item = {
            "location": location,
            "path": location,
            "verdict": verdict,
            "reason": reason,
        }
        item.update(over)
        return item

    def report(self, judgments, **over):
        """**交清除紀錄**（7.5b 的引擎層入口）。"""
        found = len(judgments)
        cleaned = sum(1 for item in judgments
                      if str(item.get("verdict") or "") == "clean")
        kept = found - cleaned
        payload = {
            "pattern": "用零延遲定時器修畫面閃爍",
            "search_terms": ["setTimeout(0)"],
            "search_scope": "全庫",
            "found_count": found,
            "cleaned_count": cleaned,
            "kept_count": kept,
            "judgments": judgments,
            "rule_location": "workflow.py:guard",
            "residual_count": 0,
        }
        payload.update(over)
        return self.coordinator.report_error_cleanup(
            "ses_worker", self.work_id,
            payload["pattern"], payload["search_terms"], payload["search_scope"],
            payload["found_count"], payload["cleaned_count"], payload["kept_count"],
            payload["judgments"], payload.get("rule_candidate_id"),
            payload["rule_location"],
            payload.get("comment_removed_count", 0),
            payload.get("comment_before"), payload.get("comment_after"),
            payload.get("residual_count", 0))

    # ------------------------------------------------------------ 舊路徑（10.9.3）

    def legacy_entry(self, path, **over):
        """**舊路徑清除申報**的一筆（10.9.3 的形狀）。"""
        entry = {
            "path": path,
            "trash_location": ".trash/%s" % os.path.basename(path),
            "approval_ref": "APPROVAL-2027-0001",
        }
        entry.update(over)
        return entry

    # ------------------------------------------------------------ 走位

    def to_build(self):
        """走到**施工棒**（10.9.3 的清除申報是施工交件裡的一塊）。"""
        self.make_work()
        self.coordinator.tick()
        self.submit(workflow.DESIGN, self.design_payload(), "ses_thinker")
        self.submit(workflow.ACCEPTANCE_DESIGN, self.acceptance_payload(),
                    "ses_planner")
        self.assertEqual(workflow.BUILD, self.state())

    # ------------------------------------------------------------ 觀察

    def last_gaps(self):
        """最近一筆被退的交件的缺口代碼。"""
        row = self.conn.execute(
            "SELECT gaps FROM submissions WHERE status = 'rejected'"
            " ORDER BY id DESC LIMIT 1").fetchone()
        return json.loads(row["gaps"] or "[]") if row else []

    def result_blob(self, result):
        """退件結果的全部人可讀文字（訊息 ＋ 逐欄位解說 ＋ 原始結果）。"""
        return json.dumps(result, ensure_ascii=False, default=str)


class TestDocDeleteNeedsEnforcement(DocDeleteHarness):
    """**案例 1**：刪文件判定缺強制機制編號 → 退件並指名文件。"""

    def setUp(self):
        super().setUp()
        self.work_id = self.make_work()

    def test_刪文件判定缺強制機制編號被退並指名文件(self):
        """刪文件沒附強制機制編號 → 退件 `cleanup.doc_delete_no_enforcement`。"""
        result = self.report([self.judgment(DOC_PATH)])
        self.assertFalse(result.get("ok"), "缺強制機制編號還放行：%s" % result)
        self.assertEqual(GAP_DOC_DELETE_NO_ENFORCEMENT, result.get("code"),
                         "退件代碼要對：%s" % result)
        self.assertIn(GAP_DOC_DELETE_NO_ENFORCEMENT, result.get("gaps") or [])
        self.assertIn(DOC_PATH, self.result_blob(result),
                      "退件要指名是哪份文件缺強制機制")


class TestEnforcementIdKinds(DocDeleteHarness):
    """**案例 2／5**：強制機制編號三選一——缺口代碼／規則編號／測試路徑。"""

    def setUp(self):
        super().setUp()
        self.work_id = self.make_work()

    def test_附上已存在的缺口代碼通過(self):
        """`enforcement_id` 填一個 `workflow.py` 已定義的缺口代碼 → 放行。"""
        result = self.report([
            self.judgment(DOC_PATH, enforcement_id="check.needs_user_with_test")])
        self.assertTrue(result.get("ok"), "已存在的缺口代碼被退：%s" % result)

    def test_附上不存在的代碼被退(self):
        """`enforcement_id` 填一個查不到的代碼 → 照樣退件。"""
        result = self.report([
            self.judgment(DOC_PATH, enforcement_id="cleanup.not_a_real_code")])
        self.assertFalse(result.get("ok"), "查不到的代碼還放行：%s" % result)
        self.assertEqual(GAP_DOC_DELETE_NO_ENFORCEMENT, result.get("code"))

    def test_附上存在的測試檔案路徑通過(self):
        """`enforcement_id` 填專案根目錄裡**確實存在**的測試檔案 → 放行。"""
        self.make_file(TEST_GUARD_PATH)
        result = self.report([
            self.judgment(DOC_PATH, enforcement_id=TEST_GUARD_PATH)])
        self.assertTrue(result.get("ok"), "存在的測試路徑被退：%s" % result)

    def test_附上不存在的測試路徑被退(self):
        """`enforcement_id` 填一個不存在的測試路徑 → 退件。"""
        result = self.report([
            self.judgment(DOC_PATH, enforcement_id=MISSING_TEST_PATH)])
        self.assertFalse(result.get("ok"), "不存在的測試路徑還放行：%s" % result)
        self.assertEqual(GAP_DOC_DELETE_NO_ENFORCEMENT, result.get("code"))

    def test_附上靜態檢查規則編號通過(self):
        """`enforcement_id` 填 `lint_rules` 登記表裡的規則編號 → 放行。

        **登記表的列**：把 `id` 與 `rule_code` 填成同一個字串，
        這樣「用規則編號查」與「用登記表列編號查」都找得到同一條規則。
        """
        code = project.current_code(self.conn)
        with store.tx(self.conn):
            self.conn.execute(
                "INSERT INTO lint_rules(id, project_code, rule_code, tool,"
                " error_message_fix, status, created_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?)",
                ("E501", code, "E501", "ruff", "改用 splitlines 逐行處理",
                 "active", store.now()))
        result = self.report([
            self.judgment(DOC_PATH, enforcement_id="E501")])
        self.assertTrue(result.get("ok"), "登記表裡的規則編號被退：%s" % result)


class TestGuardDoesNotApplyToCodeOrKeep(DocDeleteHarness):
    """**案例 3**：刪程式檔案不適用本守衛；保留判定不要求編號。"""

    def setUp(self):
        super().setUp()
        self.work_id = self.make_work()

    def test_刪程式檔案不附編號照既有清除規則處理(self):
        """刪的是程式檔案 → 本守衛**不觸發**（照 7.5 的既有規則放行）。"""
        result = self.report([self.judgment(CODE_PATH)])
        self.assertTrue(result.get("ok"), "刪程式檔案被這條守衛擋：%s" % result)
        count = self.conn.execute(
            "SELECT COUNT(*) AS n FROM error_cleanups").fetchone()["n"]
        self.assertEqual(1, count, "通過就要照既有規則落表")

    def test_保留判定不附編號通過(self):
        """判定**保留**的文件 → 不要求強制機制編號。"""
        result = self.report([
            self.judgment(DOC_PATH, verdict="keep",
                          reason="這份是使用者手冊，刻意保留")])
        self.assertTrue(result.get("ok"), "保留判定被這條守衛擋：%s" % result)


class TestLegacyPathClearing(DocDeleteHarness):
    """**案例 4**：舊路徑清除申報（10.9.3）刪的是文件 → 同一個守衛。"""

    def test_舊路徑清除申報刪的是文件且缺編號被退(self):
        """10.9.3 的舊路徑清除申報，刪的是文件且沒附編號 → 退件。"""
        self.to_build()
        self.make_file(DOC_PATH)
        self.remove_file(DOC_PATH)
        payload = self.build_payload()
        payload["legacy_paths_deleted"] = [self.legacy_entry(DOC_PATH)]
        _, report = self.submit(workflow.BUILD, payload, "ses_worker")
        self.assertTrue(report["rejected"], "刪文件沒附編號還放行：%s" % report)
        self.assertIn(GAP_DOC_DELETE_NO_ENFORCEMENT, self.last_gaps())

    def test_舊路徑清除申報附上編號通過(self):
        """同一份申報附上強制機制編號 → 通過。"""
        self.to_build()
        self.make_file(TEST_GUARD_PATH)
        self.make_file(DOC_PATH)
        self.remove_file(DOC_PATH)
        payload = self.build_payload()
        payload["legacy_paths_deleted"] = [
            self.legacy_entry(DOC_PATH, enforcement_id=TEST_GUARD_PATH)]
        _, report = self.submit(workflow.BUILD, payload, "ses_worker")
        self.assertTrue(report["applied"], "附上編號還被退：%s" % report)
        self.assertNotIn(GAP_DOC_DELETE_NO_ENFORCEMENT, self.last_gaps())


class TestGapCodeContract(DocDeleteHarness):
    """**缺口代碼三件套**（§10.9 前言）：常數 ＋ 說明文字 ＋ 觸發處回傳。"""

    def test_缺口代碼有定義常數跟說明文字(self):
        """新缺口代碼要齊三件套：`workflow.py` 定義常數、`GAP_HINTS` 加說明。"""
        names = [name for name, value in vars(workflow).items()
                 if name.startswith("GAP_")
                 and value == GAP_DOC_DELETE_NO_ENFORCEMENT]
        self.assertTrue(names,
                        "要在 workflow.py 定義 %s 的常數" % GAP_DOC_DELETE_NO_ENFORCEMENT)
        self.assertIn(GAP_DOC_DELETE_NO_ENFORCEMENT, workflow.GAP_HINTS,
                      "要在 GAP_HINTS 加上說明文字")
        self.assertTrue(
            (workflow.GAP_HINTS.get(GAP_DOC_DELETE_NO_ENFORCEMENT) or "").strip(),
            "說明文字不能是空的")


if __name__ == "__main__":
    unittest.main()
