"""**喚醒的時間：session 閒置 30 分鐘才提示下一步。**

**使用者裁決（2026-11-28）**：「SESSION 呆滯 提示下一步的時間 延長到30分鐘」。

「提示下一步」＝**喚醒**（不是收合）：喚醒的訊息會告訴角色
「現在輪到誰做、這張單、這一棒要交什麼」。

**這份檔守三件事**：

1. 閒置**未滿 30 分鐘**不喚醒；滿了才喚醒。
2. **喚醒門檻 < 逾時收掉重派門檻**。
   兩個機制**共用同一個計時基準**（`_activity_baseline`），而 `tick()` 裡
   喚醒排在收掉之前——門檻一樣會在**同一分鐘**一起發生：
   引擎一邊喊「現在輪到你了」，一邊把那棒收掉重派 → 角色同時收到
   **催促＋全新派工**兩則訊息，而且「喚醒」的存在意義（在放棄前先推一把）消失。
3. 喚醒的門檻到了，**不會**順手把那棒收掉（收掉是 60 分鐘的事）。
"""
from __future__ import annotations

import os
import sys
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from fbf_engine import engine, store, workflow  # noqa: E402
from tests.test_fbf_engine import Harness  # noqa: E402


class WakeupTimingHarness(Harness):
    """可以控制「這個 session 閒置了多久」的測試底座。"""

    def _idle_for(self, minutes):
        """把「這個 session 閒置了多久」設成 `minutes` 分鐘。

        計時基準（`engine._activity_baseline`）＝正本的最後活動時間與
        宿主的最後活動時間取較晚者。測試裡宿主的活動時間是 `None`
        → 基準就是 task／submission 的時間戳。
        """
        stamp = time.strftime("%Y-%m-%dT%H:%M:%S",
                              time.localtime(time.time() - minutes * 60))
        with store.tx(self.conn):
            self.conn.execute("UPDATE tasks SET created_at = ?, updated_at = ?",
                              (stamp, stamp))
            self.conn.execute("UPDATE submissions SET created_at = ?, updated_at = ?",
                              (stamp, stamp))
            # 清掉喚醒紀錄 → 不然「兩次喚醒至少隔 10 分鐘」會擋掉這一趟。
            self.conn.execute("DELETE FROM counters WHERE name LIKE 'wakeup%'")

    def _wakeups(self):
        return self.conn.execute(
            "SELECT * FROM outbox WHERE kind = 'wakeup' ORDER BY id").fetchall()

    def _open_task_ids(self):
        return [r["id"] for r in self.conn.execute(
            "SELECT id FROM tasks WHERE status = 'open' ORDER BY id").fetchall()]


class TestWakeupTiming(WakeupTimingHarness):

    def setUp(self):
        super().setUp()
        self.make_work()
        self.coordinator.tick()
        self.assertTrue(self.open_task(stage=workflow.DESIGN), "測試前提：有一棒開著")

    def test_no_wakeup_before_thirty_minutes(self):
        """**閒置未滿 30 分鐘不喚醒**——閒置中的 session 不要被太早吵到。"""
        self._idle_for(29)
        self.coordinator.tick()
        self.assertEqual(self._wakeups(), [], "閒置 29 分鐘就被喚醒了")

    def test_wakeup_after_thirty_minutes(self):
        """閒置滿 30 分鐘 → 提示下一步。"""
        self._idle_for(31)
        self.coordinator.tick()
        self.assertTrue(self._wakeups(), "閒置 31 分鐘卻沒有喚醒")

    def test_wakeup_threshold_is_below_the_stall_threshold(self):
        """**喚醒必須早於收掉重派**——否則「推一把」沒有意義。

        這是兩個機制之間的**不變條件**：改任何一個門檻都要守住它。
        """
        self.assertLess(engine.WAKE_UP_SECONDS, engine.ROLE_STALL_SECONDS,
                        "喚醒門檻（%d 秒）必須小於逾時收掉重派門檻（%d 秒）"
                        % (engine.WAKE_UP_SECONDS, engine.ROLE_STALL_SECONDS))

    def test_wakeup_does_not_cancel_the_task(self):
        """**喚醒只是推一把，不收掉那一棒**——收掉是 60 分鐘的事。

        兩件事若同時發生，角色會在同一分鐘收到「催促」＋「全新派工」兩則訊息。
        """
        self._idle_for(31)
        before = self._open_task_ids()
        self.coordinator.tick()
        self.assertTrue(self._wakeups(), "閒置 31 分鐘應該有喚醒")
        self.assertEqual(self._open_task_ids(), before,
                         "喚醒把那棒收掉了——應該留著讓角色回來做")

    def test_task_is_cancelled_after_the_stall_threshold(self):
        """閒置超過收掉門檻 → 引擎才放棄那一棒（重派）。"""
        self._idle_for(engine.ROLE_STALL_SECONDS // 60 + 1)
        before = self._open_task_ids()
        self.coordinator.tick()
        self.assertNotEqual(self._open_task_ids(), before,
                            "閒置超過 %d 分鐘還沒收掉那一棒"
                            % (engine.ROLE_STALL_SECONDS // 60))


if __name__ == "__main__":
    unittest.main()
