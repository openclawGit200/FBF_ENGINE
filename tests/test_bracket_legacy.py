"""**10.9.3 可驗證單位括號**（2027-01-01 完整規劃 §10.9.3）。

**病根**：重構或換路徑時允許暫時壞掉，但必須**括號括起來**：
宣告暫時壞什麼、舊路徑有哪些、期限多久。
期限寫死 24 小時（逾時警告）；舊路徑沒清掉**不准結案**（不准新舊兩條路長期並存）。

**本檔的案例清單照 10.9.3 逐條寫（不刪減）**：

1. 交件宣告括號與舊路徑 → 期限被設為**約 24 小時後**、宣告清單存入施工結果；
   **第二次交件企圖改期限被忽略，期限不變**。
2. 期限已過且舊路徑未清完 → 巡檢問題清單含 `work.bracket_expired` 並指名路徑；清完後警告消失。
3. 舊路徑未清完裁決結案被退（`work.legacy_remains`）並列出未清路徑；清完後結案通過。
4. 申報已清但檔案還在被退（`work.legacy_remains`）；檔案已移走且附回收位置與批准引用 → 申報通過並落表。
5. 沒宣告括號的工單結案不受影響；宣告括號但舊路徑清單為空 → 結案不受舊路徑守衛影響。

**契約（本檔假設實作者照這份實作）**：

- 交件欄位（施工／重工施工交件頂層）：
  - `bracket` 物件 `{reason, legacy_paths}`（`reason` 一句話、`legacy_paths` 舊路徑陣列）。
  - `legacy_paths_deleted` 陣列，每筆 `{path, trash_location, approval_ref}`。
- `works.bracket_expires_at`：TEXT，**引擎寫入**＝現在＋24 小時；**只設第一次**，
  後續交件不准往後改；交件自填的 `bracket_expires_at` 一律忽略。
- `works.legacy_paths_deleted`：TEXT（JSON 陣列），每筆 `{path, trash_location, approval_ref}`。
- `works.build_result` 的 JSON 加鍵 `bracket_legacy_paths`（宣告的舊路徑陣列）。
- 守衛代碼：`work.legacy_remains`（清除申報與實際不符／結案時舊路徑沒清完）、
  `work.bracket_expired`（巡檢逾時警告，進 `health_check` 問題清單）。
"""
from __future__ import annotations

import json
import os
import sys
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from fbf_engine import store, workflow  # noqa: E402
from tests.test_fbf_engine import HANDOFF, Harness  # noqa: E402

#: **守衛代碼**（斷言字串，不斷言 Python 常數名）。
GAP_LEGACY_REMAINS = "work.legacy_remains"
GAP_BRACKET_EXPIRED = "work.bracket_expired"

#: 括號期限（寫死 24 小時）。
BRACKET_HOURS = 24

#: 拿來當「舊路徑」的檔案（放在專案根目錄底下）。
LEGACY_PATH = "app/legacy_old.txt"

#: 清除申報要附的兩個欄位。
TRASH_LOCATION = ".trash/app_legacy_old.txt"
APPROVAL_REF = "APPROVAL-2027-0001"
#: **10.9.10**：刪文件前要先立強制機制 → 附一個**已存在**的缺口代碼。
ENFORCEMENT_ID = "check.needs_user_with_test"


class BracketHarness(Harness):
    """共用沙盤：走到施工棒、讀括號期限、看最近一次退件。"""

    # ------------------------------------------------------------ 工單

    def bracket_deadline(self):
        """`works.bracket_expires_at`（沒有就回 `None`）。"""
        row = self.conn.execute(
            "SELECT bracket_expires_at FROM works WHERE id = 'W-001'").fetchone()
        return row["bracket_expires_at"] if row else None

    def deadline_hours_left(self):
        """距離期限還有幾小時（期限是字串時間戳）。"""
        raw = self.bracket_deadline()
        if not raw:
            return None
        stamp = time.mktime(time.strptime(raw[:19], "%Y-%m-%dT%H:%M:%S"))
        return (stamp - time.time()) / 3600.0

    def build_result(self):
        row = self.conn.execute(
            "SELECT build_result FROM works WHERE id = 'W-001'").fetchone()
        return json.loads(row["build_result"] or "{}") if row else {}

    def deleted_paths(self):
        """`works.legacy_paths_deleted` 解析後的陣列。"""
        row = self.conn.execute(
            "SELECT legacy_paths_deleted FROM works WHERE id = 'W-001'").fetchone()
        return json.loads(row["legacy_paths_deleted"] or "[]") if row else []

    def gaps(self):
        row = self.conn.execute(
            "SELECT gaps FROM submissions ORDER BY id DESC LIMIT 1").fetchone()
        return json.loads(row["gaps"] or "[]") if row else []

    def rejection_text(self):
        """最近一筆退件的人可讀文字（原因 ＋ 逐欄位解說）。"""
        row = self.conn.execute(
            "SELECT reason, details FROM rejection_log ORDER BY id DESC LIMIT 1"
        ).fetchone()
        if row is None:
            return ""
        return "%s\n%s" % (row["reason"] or "", row["details"] or "")

    def bracket_problems(self):
        """巡檢問題清單裡 `work.bracket_expired` 那一筆。"""
        return [item for item in self.coordinator.health_check()
                if item.get("code") == GAP_BRACKET_EXPIRED]

    # ------------------------------------------------------------ 專案裡的檔案

    def make_legacy_file(self):
        """在專案根目錄底下造出那條「舊路徑」。"""
        path = os.path.join(self.tmp, LEGACY_PATH)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as handle:
            handle.write("# 舊路徑\n")
        return path

    def remove_legacy_file(self):
        path = os.path.join(self.tmp, LEGACY_PATH)
        if os.path.exists(path):
            os.remove(path)

    # ------------------------------------------------------------ 走位

    def to_build(self):
        """走到**施工棒**。"""
        self.make_work()
        self.coordinator.tick()
        self.submit(workflow.DESIGN, self.design_payload(), "ses_thinker")
        self.submit(workflow.ACCEPTANCE_DESIGN, self.acceptance_payload(),
                    "ses_planner")
        self.assertEqual(workflow.BUILD, self.state())

    def bracket_payload(self, reason="暫時壞掉舊的答覆路徑",
                        legacy_paths=(LEGACY_PATH,), **over):
        """**宣告括號**的施工交件。"""
        payload = self.build_payload()
        payload["bracket"] = {"reason": reason, "legacy_paths": list(legacy_paths)}
        payload.update(over)
        return payload

    def clearing_payload(self, path=LEGACY_PATH, **over):
        """**清除申報**的施工交件。

        **10.9.10：刪文件前先強制**——`LEGACY_PATH` 是 `.txt`（文件）→
        清除申報要附**強制機制編號**（這裡用一個已存在的缺口代碼）。
        """
        payload = self.build_payload()
        payload["legacy_paths_deleted"] = [{
            "path": path,
            "trash_location": TRASH_LOCATION,
            "approval_ref": APPROVAL_REF,
            "enforcement_id": ENFORCEMENT_ID,
        }]
        payload.update(over)
        return payload

    def back_to_build(self):
        """**回到施工棒**（不管現在停在哪一棒）。"""
        if self.state() == workflow.VERIFY:
            self.submit(workflow.VERIFY, self.verify_payload(), "ses_thinker")
        if self.state() == workflow.ADJUDICATE:
            self.submit(workflow.ADJUDICATE,
                        {"action": "review", "diagnosis": "acceptance",
                         "remedy": "revise", "handoff": HANDOFF}, "ses_planner")
        self.submit(workflow.ACCEPTANCE_DESIGN, self.acceptance_payload(),
                    "ses_planner")
        self.assertEqual(workflow.BUILD, self.state())

    def close_payload(self, **over):
        payload = {"action": "close", "close_reason": "驗收已通過",
                   "handoff": HANDOFF}
        payload.update(over)
        return payload


class TestDeclareBracket(BracketHarness):
    """**案例 1**：宣告括號 → 期限與宣告清單；期限只設第一次。"""

    def test_宣告括號期限設為約二十四小時後且清單存入施工結果(self):
        """交件宣告括號 → 期限＝現在＋24 小時；宣告清單進 `build_result`。"""
        self.to_build()
        self.make_legacy_file()
        self.submit(workflow.BUILD, self.bracket_payload(), "ses_worker")
        self.assertEqual([], self.gaps(), "宣告括號不該被退")
        hours = self.deadline_hours_left()
        self.assertIsNotNone(hours, "宣告括號要設期限")
        self.assertGreater(hours, BRACKET_HOURS - 1.0)
        self.assertLessEqual(hours, BRACKET_HOURS + 0.05)
        self.assertEqual([LEGACY_PATH],
                         self.build_result().get("bracket_legacy_paths"),
                         "宣告的舊路徑清單要存進施工結果")

    def test_第二次交件企圖改期限被忽略(self):
        """同一張工單的期限只設第一次 → 後續交件改不動它。"""
        self.to_build()
        self.make_legacy_file()
        self.submit(workflow.BUILD, self.bracket_payload(), "ses_worker")
        first = self.bracket_deadline()
        self.assertIsNotNone(first)

        self.back_to_build()
        payload = self.bracket_payload()
        # **自填期限**：交件者不准自己延（10.8b 剝欄位的作法）。
        payload["bracket_expires_at"] = "2099-01-01T00:00:00"
        self.submit(workflow.BUILD, payload, "ses_worker")
        self.assertEqual([], self.gaps())
        self.assertEqual(first, self.bracket_deadline(),
                         "期限只設第一次 → 第二次交件改不動它")


class TestExpiryWarning(BracketHarness):
    """**案例 2**：逾時警告（巡檢問題清單）。"""

    def test_期限過期且未清完進巡檢問題清單清完後消失(self):
        """期限已過 → 問題清單含 `work.bracket_expired` 並指名路徑；清完就消失。"""
        self.to_build()
        self.make_legacy_file()
        self.submit(workflow.BUILD, self.bracket_payload(), "ses_worker")
        # **把期限拉到過去**（時間不要真的等）。
        with store.tx(self.conn):
            self.conn.execute(
                "UPDATE works SET bracket_expires_at = ? WHERE id = 'W-001'",
                (store.now(time.time() - 3600),))

        problems = self.bracket_problems()
        self.assertEqual(1, len(problems), "逾時且沒清完 → 要有一筆警告")
        self.assertIn(LEGACY_PATH, problems[0].get("message", ""),
                      "警告要指名還剩哪些舊路徑")
        self.assertIn("W-001", problems[0].get("message", ""),
                      "警告要指名工單編號")

        # 清完（檔案真的移走 ＋ 附回收位置與批准引用）→ 警告消失。
        self.back_to_build()
        self.remove_legacy_file()
        self.submit(workflow.BUILD, self.clearing_payload(), "ses_worker")
        self.assertEqual([], self.gaps())
        self.assertEqual([], self.bracket_problems(), "清完 → 警告消失")


class TestCloseGuard(BracketHarness):
    """**案例 3**：舊路徑沒清完不准結案。"""

    def test_舊路徑未清完結案被退清完後結案通過(self):
        """宣告了括號但沒清完 → 結案被退 `work.legacy_remains`。"""
        self.to_build()
        self.make_legacy_file()
        self.submit(workflow.BUILD, self.bracket_payload(), "ses_worker")
        self.submit(workflow.VERIFY, self.verify_payload(), "ses_thinker")
        self.submit(workflow.ADJUDICATE, self.close_payload(), "ses_planner")
        self.assertIn(GAP_LEGACY_REMAINS, self.gaps())
        self.assertNotEqual(workflow.CLOSED, self.state())
        self.assertIn(LEGACY_PATH, self.rejection_text(),
                      "退件要列出還沒清的路徑")

        # 清完 → 結案通過。
        self.back_to_build()
        self.remove_legacy_file()
        self.submit(workflow.BUILD, self.clearing_payload(), "ses_worker")
        self.submit(workflow.VERIFY, self.verify_payload(), "ses_thinker")
        self.submit(workflow.ADJUDICATE, self.close_payload(), "ses_planner")
        self.assertNotIn(GAP_LEGACY_REMAINS, self.gaps())
        self.assertEqual(workflow.CLOSED, self.state())


class TestClearingClaim(BracketHarness):
    """**案例 4**：清除申報要對得上實際檔案。"""

    def test_申報已清但檔案還在被退(self):
        """申報已清、檔案還在 → 退件 `work.legacy_remains`。"""
        self.to_build()
        self.make_legacy_file()
        self.submit(workflow.BUILD, self.clearing_payload(), "ses_worker")
        self.assertIn(GAP_LEGACY_REMAINS, self.gaps())
        self.assertIn(LEGACY_PATH, self.rejection_text(),
                      "退件要指名哪條路徑還在")
        self.assertEqual([], self.deleted_paths(), "沒通過就不該落表")

    def test_檔案已移走且附回收位置與批准引用申報通過並落表(self):
        """檔案確實不見了 ＋ 回收位置與批准引用齊全 → 申報通過並落表。"""
        self.to_build()
        self.make_legacy_file()
        self.remove_legacy_file()
        self.submit(workflow.BUILD, self.clearing_payload(), "ses_worker")
        self.assertEqual([], self.gaps())
        records = self.deleted_paths()
        self.assertEqual(1, len(records))
        self.assertEqual(LEGACY_PATH, records[0].get("path"))
        self.assertEqual(TRASH_LOCATION, records[0].get("trash_location"))
        self.assertEqual(APPROVAL_REF, records[0].get("approval_ref"))


class TestNoBracket(BracketHarness):
    """**案例 5**：沒宣告括號的工單不受影響。"""

    def test_沒宣告括號的工單結案不受影響(self):
        self.to_build()
        self.submit(workflow.BUILD, self.build_payload(), "ses_worker")
        self.submit(workflow.VERIFY, self.verify_payload(), "ses_thinker")
        self.submit(workflow.ADJUDICATE, self.close_payload(), "ses_planner")
        self.assertNotIn(GAP_LEGACY_REMAINS, self.gaps())
        self.assertEqual(workflow.CLOSED, self.state())

    def test_宣告括號但舊路徑清單為空結案不受舊路徑守衛影響(self):
        """宣告了括號、但沒有舊路徑要清 → 舊路徑守衛不擋結案。"""
        self.to_build()
        self.submit(workflow.BUILD,
                    self.bracket_payload(reason="暫時壞掉回覆流程",
                                         legacy_paths=()),
                    "ses_worker")
        self.assertIsNotNone(self.bracket_deadline(),
                             "宣告了括號就要設期限（即使舊路徑清單是空的）")
        self.submit(workflow.VERIFY, self.verify_payload(), "ses_thinker")
        self.submit(workflow.ADJUDICATE, self.close_payload(), "ses_planner")
        self.assertNotIn(GAP_LEGACY_REMAINS, self.gaps())
        self.assertEqual(workflow.CLOSED, self.state())


class TestGapCodeContract(BracketHarness):
    """**缺口代碼三件套**（§10.9 前言）：常數 ＋ 說明文字 ＋ 觸發處回傳。"""

    def test_缺口代碼有定義常數跟說明文字(self):
        """新缺口代碼要齊三件套：`workflow.py` 定義常數、`GAP_HINTS` 加說明。"""
        for code in (GAP_LEGACY_REMAINS, GAP_BRACKET_EXPIRED):
            names = [name for name, value in vars(workflow).items()
                     if name.startswith("GAP_") and value == code]
            self.assertTrue(names, "要在 workflow.py 定義 %s 的常數" % code)
            self.assertIn(code, workflow.GAP_HINTS, "要在 GAP_HINTS 加上說明文字")
            self.assertTrue((workflow.GAP_HINTS.get(code) or "").strip(),
                            "說明文字不能是空的")


if __name__ == "__main__":
    unittest.main()
