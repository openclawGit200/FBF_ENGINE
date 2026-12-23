"""守門測試：**宿主終端通道的回執核對**（2026-12-04，live 實測的 bug）。

**這個 bug 讓整條流程靜靜卡住**：`verify_host` 把 `platform="host_terminal"`
重複傳進 `_ok`／`_fail` → `TypeError: got multiple values for keyword
argument 'platform'` → 引擎的 `except Exception` 把它吞成 `receipt.unverified`
→ **每一次回執核對都失敗**（THINKER 明明交了件）→ 重試到上限 →
工單停成 `awaiting_human / receipt_timeout` → **流程等人裁決，日誌只看得出
「unverified」，看不出是程式炸了**。

live 實測（`電商網站分析` PRJ-M3MRFT）：W-001 的 design 棒在 16:35 交件，
16:35～17:18 每 32 秒核一次、**一次都沒核過**，工單停在等人裁決。
修好後同一筆證據立刻 `verified: true`。

**不能壞的三件事**：
1. 宿主通道的回執核對**不得丟例外**（丟了就是靜靜卡住）。
2. 核對失敗時**要說得出原因**（例外內容要進 journal，不能只寫「查詢失敗」）。
3. `_ok`／`_fail` **多帶一次 platform 也不該炸掉整條路徑**。
"""
from __future__ import annotations

import os
import shutil
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from fbf_engine import engine, hostterm, receipts, store  # noqa: E402

TERM = "term_test_thinker"
TASK = "T-000002"


class HostReceiptTests(unittest.TestCase):
    """宿主通道的回執核對（`hostterm.verify_host`）。"""

    def setUp(self):
        self._real_session_id = hostterm._handle_agent_session_id
        self._real_read_agent = hostterm.read_agent
        self._real_read_screen = hostterm.read_screen
        self._real_verify_in_transcript = hostterm.verify_in_transcript
        self.addCleanup(self._restore)
        hostterm._handle_agent_session_id = lambda handle: "agent-session-1"
        hostterm.read_agent = lambda agent_session_id, limit=100, cli="": []
        hostterm.read_screen = lambda handle, cli="", timeout=30: ""
        hostterm.verify_in_transcript = lambda handle, task_id, cwd="": {}

    def _restore(self):
        hostterm._handle_agent_session_id = self._real_session_id
        hostterm.read_agent = self._real_read_agent
        hostterm.read_screen = self._real_read_screen
        hostterm.verify_in_transcript = self._real_verify_in_transcript

    def test_duplicate_platform_kwarg_must_not_raise(self):
        """`_ok`／`_fail` 多帶一次 `platform` 不得拋 TypeError。"""
        self.assertTrue(hostterm._ok(platform="host_terminal")["verified"])
        self.assertFalse(hostterm._fail("x", platform="host_terminal")["verified"])

    def test_verified_when_the_agent_replied_after_the_prompt(self):
        hostterm.read_agent = lambda agent_session_id, limit=100, cli="": [
            {"role": "user", "text": "【FBF ENGINE 派工】task_id: %s" % TASK},
            {"role": "assistant", "text": "我看到了，這一棒我來做。"},
        ]
        result = hostterm.verify_host(TERM, TASK)
        self.assertTrue(result["verified"], result)
        self.assertEqual(result["platform"], "host_terminal")

    def test_prompt_without_reply_is_unverified_not_an_exception(self):
        hostterm.read_agent = lambda agent_session_id, limit=100, cli="": [
            {"role": "user", "text": "【FBF ENGINE 派工】task_id: %s" % TASK},
        ]
        result = hostterm.verify_host(TERM, TASK)
        self.assertFalse(result["verified"])
        self.assertTrue(result.get("reason_detail"))

    def test_nothing_found_is_unverified_not_an_exception(self):
        result = hostterm.verify_host(TERM, TASK)
        self.assertFalse(result["verified"])
        self.assertTrue(result.get("reason_detail"))


class ReceiptFailureIsVisibleTests(unittest.TestCase):
    """**核對失敗要說得出原因**——不然「程式壞了」跟「查不到」長得一樣。"""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="fbf-receipt-vis-")
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        seed = store.connect(self.tmp)
        store.init_db(seed)
        seed.close()
        self.coordinator = engine.Coordinator(self.tmp)
        self.addCleanup(self.coordinator.close)
        self.conn = self.coordinator.conn
        with store.tx(self.conn):
            self.conn.execute(
                "INSERT INTO roles(role, short_name, session_id, agent, status,"
                " project_code, workdir, created_at)"
                " VALUES ('THINKER', 'T1', ?, 'claude', 'active', '', '', ?)",
                (TERM, store.now()))
            self.conn.execute(
                "INSERT INTO requirements(id, text, success_criterion, confirmed_at,"
                " created_at) VALUES ('R-001', '做東西', '做出來', ?, ?)",
                (store.now(), store.now()))
            self.conn.execute(
                "INSERT INTO works(id, requirement_id, state, version, title,"
                " content, created_at, updated_at)"
                " VALUES ('W-001', 'R-001', 'design', 1, '測試單', '內容', ?, ?)",
                (store.now(), store.now()))
            self.conn.execute(
                "INSERT INTO tasks(id, work_id, stage, assigned_session,"
                " assigned_role, status, created_at, updated_at)"
                " VALUES ('T-000002', 'W-001', 'design', ?, 'THINKER', 'open', ?, ?)",
                (TERM, store.now(), store.now()))
            self.conn.execute(
                "INSERT INTO submissions(id, task_id, work_id, expected_version,"
                " session_id, stage, payload, message_id, status, created_at, updated_at)"
                " VALUES ('S-000001', 'T-000002', 'W-001', 2, ?, 'design', '{}',"
                " 'msg-abc123', 'pending', ?, ?)",
                (TERM, store.now(), store.now()))

    def _last_receipt_journal(self):
        rows = list(self.conn.execute(
            "SELECT detail FROM journal WHERE op = 'receipt.verify' ORDER BY seq DESC"))
        import json
        return json.loads(rows[0]["detail"]) if rows else {}

    def test_a_crashing_verifier_leaves_a_readable_reason(self):
        """verifier 丟例外 → journal 要寫得出是什麼例外。"""
        def boom(*args, **kwargs):
            raise TypeError("got multiple values for keyword argument 'platform'")

        self.coordinator.verifier = boom
        report = {"applied": [], "stale": [], "unverified": [], "expired": [],
                  "rejected": [], "dispatched": [], "deferred": [],
                  "deferred_dispatch": [], "milestones": [], "awaiting": [],
                  "project_reviews": [], "errors": []}
        submission = dict(self.conn.execute(
            "SELECT * FROM submissions WHERE id = 'S-000001'").fetchone())
        self.coordinator._process_submission(submission, report)

        detail = self._last_receipt_journal()
        self.assertFalse(detail.get("verified"))
        # **關鍵**：不能只有「查詢失敗」——要看得見例外本身。
        self.assertIn("TypeError", detail.get("reason_detail") or "")
        self.assertIn("platform", detail.get("reason_detail") or "")

    def test_the_host_channel_verifier_is_reachable_without_raising(self):
        """**走真的宿主通道**（不是注入的替身）也不得丟例外。"""
        self.coordinator.verifier = None
        submission = dict(self.conn.execute(
            "SELECT * FROM submissions WHERE id = 'S-000001'").fetchone())
        receipt = self.coordinator._verify_receipt(submission)
        self.assertIsNotNone(receipt)
        # 查不到證據是合理的（測試環境沒有真的終端），但**不得是例外**。
        self.assertIn(receipt.get("reason"), ("receipt.unverified", ""))


if __name__ == "__main__":
    unittest.main()
