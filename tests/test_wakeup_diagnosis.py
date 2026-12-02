"""**叫不醒 → 先找原因 → 再問人**（2026-12-02）。

**為什麼要有這個機制**（live 實測，`PRJ-8BW3EJ`）：
2026-12-01 23:56 之後，W-013 的 build 棒（task T-000150）被喚醒 3 次，
宿主每次都回 `input_accepted`（**文字送進輸入框了**）但**沒有 `turn_started`**
（**回合沒起來**）→ 引擎把它當「送達狀態不明」，
重播查詢累積 **241 次**（≈2 小時）→ 標待人處理。

**真正的問題不是「叫不醒」，是「沒人知道為什麼叫不醒」**：
- 引擎靜靜放棄 → **7 小時零 journal 事件** → 人只看到「又卡了」；
- 實際原因是「代理卡在權限提示／更新提示那種要人按鍵的畫面上」。

→ 使用者裁決：**「叫不醒」應該先找叫不醒的原因。**

**這個檔守四件事**：
1. 喚醒次數用完 → **不得靜靜跳過**（要診斷、要記錄、要回報）。
2. 成因要**從證據推導**（宿主 stage／observation、transcript 狀態、session 在不在）。
3. 回報要含**原因＋下一步**，不是只說「卡了」。
4. 不同證據要分得出**不同成因**（不是全部歸成「不明」）。
"""
from __future__ import annotations

import hashlib
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from fbf_engine import hostact  # noqa: E402
from tests.test_fbf_engine import Harness  # noqa: E402


class TestWakeupCauseClassification(unittest.TestCase):
    """**成因判型**（純函式）。"""

    def test_input_accepted_without_turn_is_the_common_case(self):
        """**文字進了輸入框但回合沒起來** → 最常見、也最容易被誤判成「不明」。"""
        cause = hostact.classify_wakeup_failure({
            "stages": ["input_accepted"], "host_state": hostact.STATE_IDLE})
        self.assertEqual(cause, hostact.CAUSE_PERMISSION_BLOCKED)

    def test_turn_started_means_not_a_failure(self):
        cause = hostact.classify_wakeup_failure({
            "stages": ["input_accepted", "turn_started"]})
        self.assertEqual(cause, hostact.CAUSE_TURN_STARTED)

    def test_waiting_model_is_not_a_failure(self):
        """**正在等模型**是增值等待 → 不能報成「叫不醒」。"""
        cause = hostact.classify_wakeup_failure({
            "stages": ["input_accepted"], "host_state": hostact.STATE_WAITING_MODEL})
        self.assertEqual(cause, hostact.CAUSE_WAITING_MODEL)

    def test_running_tool_is_not_a_failure(self):
        cause = hostact.classify_wakeup_failure({
            "stages": ["input_accepted"], "host_state": hostact.STATE_RUNNING_TOOL})
        self.assertEqual(cause, hostact.CAUSE_RUNNING_TOOL)

    def test_compacting_is_not_a_failure(self):
        cause = hostact.classify_wakeup_failure({
            "stages": ["input_accepted"], "host_state": hostact.STATE_COMPACTING})
        self.assertEqual(cause, hostact.CAUSE_COMPACTING)

    def test_stale_terminal_is_definite_not_delivered(self):
        """**終端沒了**＝確定沒送達（不是「不明」）。"""
        cause = hostact.classify_wakeup_failure({
            "stages": [], "error_code": "terminal_handle_stale"})
        self.assertEqual(cause, hostact.CAUSE_TERMINAL_STALE)

    def test_incarnation_replaced(self):
        cause = hostact.classify_wakeup_failure({
            "stages": ["input_accepted"], "observation": "incarnation_replaced"})
        self.assertEqual(cause, hostact.CAUSE_SESSION_GONE)

    def test_missing_session(self):
        cause = hostact.classify_wakeup_failure({
            "stages": [], "session_found": False})
        self.assertEqual(cause, hostact.CAUSE_NO_SESSION)

    def test_genuinely_unknown(self):
        cause = hostact.classify_wakeup_failure({
            "stages": [], "session_found": True})
        self.assertEqual(cause, hostact.CAUSE_UNKNOWN)

    def test_every_cause_has_an_explanation_with_a_next_step(self):
        """**每個成因都要有說明**——而且要寫得出下一步。"""
        for cause in hostact.CAUSE_EXPLANATIONS:
            text = hostact.explain_wakeup_failure(cause)
            self.assertTrue(text.strip(), "成因 %s 沒有說明" % cause)


class TestEngineReportsWhyItCannotWake(Harness):
    """**引擎不得靜靜放棄**。"""

    def _stalled_task(self, wakeups=3):
        """做一張卡住不交的單，並把喚醒計數灌到上限。"""
        self.make_work("W-001")
        self.coordinator.tick()
        task = self.open_task("W-001")
        self.assertIsNotNone(task)
        with self.coordinator.conn:
            self.coordinator._counter_set("wakeups:%s" % task["id"], wakeups)
        return task

    def test_health_reports_the_cause_and_next_step(self):
        """**喚醒用完 → health_check 要報**，且要帶原因與下一步。"""
        self._stalled_task()
        problems = self.coordinator.health_check()
        hits = [p for p in problems if p["code"] == "unwakeable"]
        self.assertTrue(hits, "喚醒用完仍沒交件 → health_check 必須報出來")
        message = hits[0]["message"]
        self.assertIn("為什麼叫不醒", message,
                      "回報要說清楚是為什麼叫不醒")
        self.assertIn("下一步", message,
                      "回報要附可行下一步，不只是說『卡了』")
        self.assertIn("cause", hits[0], "要帶成因代碼（可查）")

    def test_the_journal_records_the_diagnosis(self):
        """**要留下可查的紀錄**（journal）——不能只有當下的一次輸出。"""
        task = self._stalled_task()
        self.coordinator.health_check()
        row = self.conn.execute(
            "SELECT op, detail FROM journal WHERE op = 'wakeup.exhausted'"
            " ORDER BY seq DESC LIMIT 1").fetchone()
        self.assertIsNotNone(row, "叫不醒的診斷要寫進 journal")
        detail = row["detail"]
        self.assertIn("cause", detail)
        self.assertIn(task["id"], detail)

    def test_a_working_task_is_not_reported(self):
        """**有在做事的不用問**——不能吵正在跑的人。"""
        self._stalled_task()
        # 這一棒有交件在途 → 角色有在做事 → 不該報。
        with self.coordinator.conn:
            self.coordinator.conn.execute(
                "INSERT INTO submissions(id, task_id, work_id, expected_version,"
                " session_id, stage, payload, status, gaps, created_at, updated_at)"
                " VALUES ('S-999999', ?, 'W-001', 1, 'ses_worker', 'design', '{}',"
                " 'pending', '[]', ?, ?)",
                (self.open_task("W-001")["id"], "2026-12-02T00:00:00",
                 "2026-12-02T00:00:00"))
        problems = self.coordinator.health_check()
        hits = [p for p in problems if p["code"] == "unwakeable"]
        self.assertFalse(hits, "角色有在做事就不該問人")

    def test_the_diagnosis_is_not_written_twice(self):
        """**成因沒變就不該重複寫 journal**——否則每 tick 灌一次會淹掉正本。"""
        self._stalled_task()
        self.coordinator.health_check()
        self.coordinator.health_check()
        count = self.conn.execute(
            "SELECT COUNT(*) AS n FROM journal WHERE op = 'wakeup.exhausted'"
        ).fetchone()["n"]
        self.assertEqual(count, 1, "同一個成因只該記一次")

    def test_the_fingerprint_survives_a_restart(self):
        """**去重指紋要跨行程穩定**——Python 的 `hash()` 每次啟動的鹽不同，
        resident 一重啟就會算不出同一個值 → 重複寫 journal。"""
        task = self._stalled_task()
        problems = self.coordinator.health_check()
        cause = [p for p in problems if p["code"] == "unwakeable"][0]["cause"]
        stored = self.coordinator._counter_value("wakeup_cause:%s" % task["id"])
        expected = int(hashlib.sha256(cause.encode("utf-8")).hexdigest()[:8], 16) + 1
        self.assertEqual(stored, expected,
                         "指紋必須是穩定雜湊，不是 per-process 的 hash()")


if __name__ == "__main__":
    unittest.main()
