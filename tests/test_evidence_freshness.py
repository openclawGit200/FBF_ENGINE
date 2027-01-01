"""**10.9.4 冪等操作與證據新鮮度**（2027-01-01 完整規劃 §10.9.4）。

**病根**：超過 7 天的證據不能拿來結案——免得驗的是上週的產物、交的是這週的東西。
→ 裁決結案時逐條必驗條款看**最新一輪驗收結果引用的證據**，
擷取時間（空值退回建立時間）距現在**嚴格大於** 7 天（7×24 小時）才退件。

**本檔的案例清單照 10.9.4 逐條寫（不刪減）**：

1. 證據擷取時間 7 天又 1 小時前 → 裁決結案被退（`evidence.stale`）並指名條款；
   **恰好 7 天結案通過**；新鮮證據結案通過。
2. 舊證據列 `captured_at` 為空 → 用建立時間判斷，過期同樣被退。
3. 交件自填 `captured_at` 被忽略，落表的是引擎時間。
4. 只重新登記證據、不重驗 → 結案仍被退；重新驗收一輪引用新證據後結案通過。
5. 待人測條款的舊證據不擋結案。

**契約（本檔假設實作者照這份實作）**：

- `evidence.captured_at`：TEXT，**引擎填**（`workflow.register_evidence` 登記成功時）；
  交件者自填的一律忽略。舊證據列此欄位為空 → 判斷時退回用 `created_at`。
- 守衛代碼：`evidence.stale`（裁決結案時，逐條必驗條款看最新一輪驗收結果引用的證據；
  嚴格大於 7 天才退件，**恰好 7 天不擋**；待人測條款不適用）。
- 時間門檻寫死 7×24 小時。
"""
from __future__ import annotations

import contextlib
import json
import os
import sys
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from fbf_engine import store, workflow  # noqa: E402
from tests.test_fbf_engine import HANDOFF, Harness, human_doc  # noqa: E402

#: **守衛代碼**（斷言字串，不斷言 Python 常數名）。
GAP_STALE = "evidence.stale"

#: 門檻寫死 7 天（7×24 小時）。
STALE_SECONDS = 7 * 24 * 3600

#: 一條待人測條款（待人測條款本來就不擋結案）。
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


class FreshnessHarness(Harness):
    """共用沙盤：走到裁決棒、找最新一輪結果引用的證據、凍結時鐘。"""

    # ------------------------------------------------------------ 時鐘

    @contextlib.contextmanager
    def frozen(self, epoch=None):
        """**凍結時鐘** → 門檻邊界（恰好 7 天）可以重現。

        引擎的時間來源是 `time.time()`／`store.now()` → 凍結 `time.time`
        就把「現在」固定住。
        """
        moment = int(epoch if epoch is not None else time.time())
        with mock.patch("time.time", return_value=moment):
            yield moment

    # ------------------------------------------------------------ 證據

    def evidence_rows(self):
        return [dict(row) for row in self.conn.execute(
            "SELECT * FROM evidence ORDER BY id").fetchall()]

    def result_evidence_id(self):
        """**最新一輪驗收結果引用的證據編號**（沒結果就回 `None`）。"""
        row = self.conn.execute(
            "SELECT evidence_id FROM results WHERE work_id = 'W-001'"
            " ORDER BY round DESC, check_id LIMIT 1").fetchone()
        return row["evidence_id"] if row else None

    def build_evidence_id(self):
        """施工階段登記的證據（不是驗收結果引用的那一筆）。"""
        result_id = self.result_evidence_id()
        for row in self.conn.execute(
                "SELECT id FROM evidence ORDER BY id").fetchall():
            if row["id"] != result_id:
                return row["id"]
        return None

    def set_captured_at(self, evidence_id, value):
        """直接改證據的擷取時間（時間不要真的等）。"""
        with store.tx(self.conn):
            self.conn.execute(
                "UPDATE evidence SET captured_at = ? WHERE id = ?",
                (value, evidence_id))

    def set_created_at(self, evidence_id, value):
        """直接改證據的建立時間（舊證據列 `captured_at` 為空時退回用這個）。"""
        with store.tx(self.conn):
            self.conn.execute(
                "UPDATE evidence SET created_at = ? WHERE id = ?",
                (value, evidence_id))

    def captured_at(self, evidence_id):
        row = self.conn.execute(
            "SELECT captured_at FROM evidence WHERE id = ?",
            (evidence_id,)).fetchone()
        return row["captured_at"] if row else None

    # ------------------------------------------------------------ 走位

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

    def to_adjudicate(self, manual_only=False):
        """走到**裁決棒**。"""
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

    def close_payload(self, **over):
        payload = {"action": "close", "close_reason": "驗收已通過",
                   "handoff": HANDOFF}
        payload.update(over)
        return payload

    def close(self):
        return self.submit(workflow.ADJUDICATE, self.close_payload(),
                            "ses_planner")

    def reverify(self):
        """**重新驗收一輪**（裁決 → 重新檢討 → 驗收方式設計 → 施工 → 驗收）。"""
        self.submit(workflow.ADJUDICATE,
                    {"action": "review", "diagnosis": "acceptance",
                     "remedy": "revise", "handoff": HANDOFF}, "ses_planner")
        self.submit(workflow.ACCEPTANCE_DESIGN, self.acceptance_payload(),
                    "ses_planner")
        self.submit(workflow.BUILD, self.build_payload(), "ses_worker")
        self.submit(workflow.VERIFY, self.verify_payload(), "ses_thinker")
        self.assertEqual(workflow.ADJUDICATE, self.state())


class TestStaleGuard(FreshnessHarness):
    """**案例 1**：證據超過七天 → 結案被退；恰好七天不擋。"""

    def test_證據超過七天結案被退並指名條款(self):
        """擷取時間 7 天又 1 小時前 → 退件 `evidence.stale`，指名哪條條款。"""
        self.to_adjudicate()
        evidence_id = self.result_evidence_id()
        self.assertIsNotNone(evidence_id)
        with self.frozen() as moment:
            self.set_captured_at(evidence_id,
                                 store.now(moment - STALE_SECONDS - 3600))
            self.close()
        self.assertIn(GAP_STALE, self.gaps())
        self.assertNotEqual(workflow.CLOSED, self.state())
        self.assertIn("AC-01", self.rejection_text(),
                      "退件要指名哪條條款的證據太舊")

    def test_恰好七天結案通過(self):
        """**恰好 7 天不擋**（門檻是嚴格大於才退件）。"""
        self.to_adjudicate()
        evidence_id = self.result_evidence_id()
        self.assertIsNotNone(self.captured_at(evidence_id),
                             "登記證據時引擎要填擷取時間")
        with self.frozen() as moment:
            self.set_captured_at(evidence_id, store.now(moment - STALE_SECONDS))
            self.close()
        self.assertNotIn(GAP_STALE, self.gaps())
        self.assertEqual(workflow.CLOSED, self.state())

    def test_新鮮證據結案通過(self):
        """新鮮證據 → 結案通過；而且擷取時間是引擎填的。"""
        self.to_adjudicate()
        evidence_id = self.result_evidence_id()
        self.assertIsNotNone(self.captured_at(evidence_id),
                             "登記證據時引擎要填擷取時間")
        self.close()
        self.assertNotIn(GAP_STALE, self.gaps())
        self.assertEqual(workflow.CLOSED, self.state())


class TestEmptyCapturedAt(FreshnessHarness):
    """**案例 2**：舊證據列 `captured_at` 為空 → 退回用建立時間判斷。"""

    def test_擷取時間為空用建立時間判斷過期同樣被退(self):
        """`captured_at` 空值 → 用 `created_at` 判斷，過期一樣被退。"""
        self.to_adjudicate()
        evidence_id = self.result_evidence_id()
        with self.frozen() as moment:
            self.set_captured_at(evidence_id, None)
            self.set_created_at(evidence_id,
                                store.now(moment - STALE_SECONDS - 3600))
            self.close()
        self.assertIn(GAP_STALE, self.gaps())
        self.assertNotEqual(workflow.CLOSED, self.state())


class TestEngineFillsCapturedAt(FreshnessHarness):
    """**案例 3**：交件自填的擷取時間要被忽略。"""

    def test_交件自填擷取時間被忽略落表的是引擎時間(self):
        """交件填了舊的 `captured_at` → 引擎忽略它，落表的是引擎時間。"""
        self.make_work()
        self.coordinator.tick()
        self.submit(workflow.DESIGN, self.design_payload(), "ses_thinker")
        self.submit(workflow.ACCEPTANCE_DESIGN, self.acceptance_payload(),
                    "ses_planner")
        self.submit(workflow.BUILD, self.build_payload(), "ses_worker")
        payload = self.verify_payload()
        payload["results"][0]["evidence"]["captured_at"] = "2000-01-01T00:00:00"
        self.submit(workflow.VERIFY, payload, "ses_thinker")
        evidence_id = self.result_evidence_id()
        self.assertIsNotNone(evidence_id)
        captured = self.captured_at(evidence_id)
        self.assertIsNotNone(captured, "引擎要填擷取時間")
        self.assertNotEqual("2000-01-01T00:00:00", captured,
                            "交件自填的擷取時間要被忽略")
        stamp = time.mktime(time.strptime(captured[:19], "%Y-%m-%dT%H:%M:%S"))
        self.assertLess(abs(stamp - time.time()), 600,
                        "落表的應該是引擎當下的時間")


class TestRefreshNeedsReverify(FreshnessHarness):
    """**案例 4**：刷新鮮度必須真的重驗。"""

    def test_只重新登記證據不重驗結案仍被退(self):
        """只重新登記證據 → 結果引用的還是舊證據 → 結案照樣被退。"""
        self.to_adjudicate()
        evidence_id = self.result_evidence_id()
        with self.frozen() as moment:
            self.set_captured_at(evidence_id,
                                 store.now(moment - STALE_SECONDS - 3600))
            self.close()
        self.assertIn(GAP_STALE, self.gaps())

        # **只重新登記證據**（不重驗）。
        item = self.build_payload()["outputs"][0]
        rows, gaps = workflow.register_evidence(self.conn, self.tmp, [item])
        self.assertEqual([], gaps)
        self.assertEqual(1, len(rows))
        self.close()
        self.assertIn(GAP_STALE, self.gaps(),
                      "沒有新的驗收結果 → 結案照樣被退")

    def test_重新驗收一輪引用新證據後結案通過(self):
        """重新驗收一輪（結果改指新證據）→ 結案通過。"""
        self.to_adjudicate()
        evidence_id = self.result_evidence_id()
        with self.frozen() as moment:
            self.set_captured_at(evidence_id,
                                 store.now(moment - STALE_SECONDS - 3600))
            self.close()
        self.assertIn(GAP_STALE, self.gaps())

        self.reverify()
        fresh_id = self.result_evidence_id()
        self.assertNotEqual(evidence_id, fresh_id,
                            "重驗一輪 → 結果要改指新的證據")
        self.close()
        self.assertNotIn(GAP_STALE, self.gaps())
        self.assertEqual(workflow.CLOSED, self.state())


class TestManualDoesNotBlock(FreshnessHarness):
    """**案例 5**：待人測條款的舊證據不擋結案。"""

    def test_待人測條款的舊證據不擋結案(self):
        """待人測條款本來就不擋結案 → 舊證據也不擋。"""
        self.to_adjudicate(manual_only=True)
        evidence_id = self.build_evidence_id()
        self.assertIsNotNone(evidence_id)
        self.assertIsNotNone(self.captured_at(evidence_id),
                             "登記證據時引擎要填擷取時間")
        with self.frozen() as moment:
            self.set_captured_at(evidence_id,
                                 store.now(moment - STALE_SECONDS - 3600))
            self.close()
        self.assertNotIn(GAP_STALE, self.gaps())
        self.assertEqual(workflow.CLOSED, self.state())


class TestGapCodeContract(FreshnessHarness):
    """**缺口代碼三件套**（§10.9 前言）：常數 ＋ 說明文字 ＋ 觸發處回傳。"""

    def test_缺口代碼有定義常數跟說明文字(self):
        """新缺口代碼要齊三件套：`workflow.py` 定義常數、`GAP_HINTS` 加說明。"""
        names = [name for name, value in vars(workflow).items()
                 if name.startswith("GAP_") and value == GAP_STALE]
        self.assertTrue(names, "要在 workflow.py 定義 %s 的常數" % GAP_STALE)
        self.assertIn(GAP_STALE, workflow.GAP_HINTS, "要在 GAP_HINTS 加上說明文字")
        self.assertTrue((workflow.GAP_HINTS.get(GAP_STALE) or "").strip(),
                        "說明文字不能是空的")


if __name__ == "__main__":
    unittest.main()
