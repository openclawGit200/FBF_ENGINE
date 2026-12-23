"""**修訂引擎改善建議的內容**（2026-12-07）。

## 為什麼要有這個入口

`engine_improvements` 進表之後**只能標狀態**（`review improvement-status`），
**不能改內容**。查證後發現某筆建議的「依據」與正本不符時，
原本只有兩條路：(a) 手寫 SQL 改正本（**禁止**）、(b) 整筆作廢另開一筆。
兩條都會讓這張表留下錯誤紀錄。

→ 新增 `review improvement-revise`：改完**仍是同一筆 id、同一筆 review**。

## 這個檔守

1. `--suggestion` 必填（這是建議的主體，沒給就不准改）。
2. 沒給的欄位**保持原值**（target／reason／status）。
3. 找不到 id → 報 `improvement.missing`，不改任何東西。
4. 回報要帶「改前／改後」，稽核上留得下有改過。
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from fbf_engine import store  # noqa: E402
from tests.test_fbf_engine import Harness  # noqa: E402

CLI = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "fbf.py")


class TestImprovementRevise(Harness):
    """修訂改善建議的內容。"""

    def _seed(self):
        with store.tx(self.conn):
            cur = self.conn.execute(
                "INSERT INTO engine_improvements(review_id, target, suggestion, reason,"
                " status, created_at) VALUES (?,?,?,?, 'open', ?)",
                ("PRJ-TEST", "某個守衛", "舊的建議內容", "舊的依據", store.now()))
        return int(cur.lastrowid)

    def _revise(self, improvement_id, *extra):
        proc = subprocess.run(
            [sys.executable, CLI, "review", "improvement-revise",
             str(improvement_id)] + list(extra) + ["--project", self.tmp],
            capture_output=True, text=True)
        try:
            payload = json.loads(proc.stdout)
        except ValueError:
            # **錯誤訊息走 stderr**（`_err`），成功走 stdout。
            try:
                payload = json.loads(proc.stderr)
            except ValueError:
                self.fail("CLI 沒有輸出 JSON：%s / %s" % (proc.stdout, proc.stderr))
        return payload

    def _row(self, improvement_id):
        row = self.conn.execute(
            "SELECT * FROM engine_improvements WHERE id = ?",
            (improvement_id,)).fetchone()
        return dict(row)

    def test_修訂後內容更新且其他欄位保持原值(self):
        improvement_id = self._seed()
        out = self._revise(improvement_id, "--suggestion", "新的建議內容")
        self.assertTrue(out.get("ok"), out)
        row = self._row(improvement_id)
        self.assertEqual(row["suggestion"], "新的建議內容")
        self.assertEqual(row["target"], "某個守衛")
        self.assertEqual(row["reason"], "舊的依據")
        self.assertEqual(row["status"], "open")

    def test_回報帶改前與改後(self):
        improvement_id = self._seed()
        out = self._revise(improvement_id, "--suggestion", "新的建議內容")
        self.assertEqual(out["before"]["suggestion"], "舊的建議內容")
        self.assertEqual(out["after"]["suggestion"], "新的建議內容")

    def test_沒給_suggestion_就不准改(self):
        improvement_id = self._seed()
        proc = subprocess.run(
            [sys.executable, CLI, "review", "improvement-revise",
             str(improvement_id), "--project", self.tmp],
            capture_output=True, text=True)
        payload = json.loads(proc.stderr or proc.stdout)
        self.assertFalse(payload.get("ok"))
        self.assertEqual(payload.get("code"), "usage")
        # 內容完全沒動
        self.assertEqual(self._row(improvement_id)["suggestion"], "舊的建議內容")

    def test_找不到_id_報錯且不改東西(self):
        out = self._revise(999999, "--suggestion", "不該寫進去")
        self.assertFalse(out.get("ok"))
        self.assertEqual(out.get("code"), "improvement.missing")

    def test_可以同時改_target_reason_與_status(self):
        improvement_id = self._seed()
        out = self._revise(improvement_id, "--suggestion", "新的建議內容",
                           "--target", "新的針對處", "--reason", "新的依據",
                           "--status", "rejected")
        self.assertTrue(out.get("ok"), out)
        row = self._row(improvement_id)
        self.assertEqual(row["target"], "新的針對處")
        self.assertEqual(row["reason"], "新的依據")
        self.assertEqual(row["status"], "rejected")


if __name__ == "__main__":
    unittest.main()
