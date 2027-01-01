"""**註解沉積警告**（2027-01-01 完整規劃 §8.6a）。

**為什麼要有這個檔**：
註解只留「為什麼」，不留「不要這樣寫」——
凡是禁令、警告、辯護的註解，都是**還沒變成規則的經驗**；
它們留在程式碼裡只會越積越多，卻沒有人因此少犯錯。
註解只增不減 → 程式碼靠註解過日子 → 這是警訊，不是進步。

**這個檔守四件事**：

1. **E21 註解沉積警告**：連續 2 輪註解總數上升、而永久規則數（E20）沒上升
   → E21 的註記要寫「註解沉積警告」。
2. **警告要進得了復盤逐項問**：E21 的註記會被帶進證據包摘要（`pack_summary`），
   進而進到結案後復盤的提示詞裡——**人看不到的警告等於沒有警告**。
3. **規則長出來了就不算沉積**：永久規則數上升 → 註解變多是因為規則變多了，
   那叫正常，不該警告。
4. **不准為了壓數字刪「為什麼」註解**：清除提示詞要寫明兩件事——
   **辯護註解要一併刪**（它是還沒變成規則的經驗）、
   **理由型註解不准刪**（它講的是為什麼，刪了就只剩禁令）。

**紅燈怎麼來的**：沒有警告機制 → 註解只增不減完全沒有人知道。
"""
from __future__ import annotations

import os
import shutil
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from fbf_engine import evidence_pack, prompts, store  # noqa: E402


def _item(pack, code):
    for item in pack["items"]:
        if item["id"] == code:
            return item
    raise AssertionError("證據包沒有 %s" % code)


class CommentHygieneTest(unittest.TestCase):
    """註解沉積：註解只增不減要被看見。"""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="fbf-comments-")
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.conn = store.connect(self.tmp)
        store.init_db(self.conn)
        self.addCleanup(self.conn.close)
        self.code = "PRJ-CUR003"

    # ------------------------------------------------------------ 鋪資料

    def _seed_round(self, code, seq, created_at, closed_at,
                    comment_before, comment_after):
        """鋪一輪：一條清除紀錄（帶清除前後的註解總數）。"""
        removed = max(int(comment_before) - int(comment_after), 0)
        with store.tx(self.conn):
            self.conn.execute(
                "INSERT INTO project_codes(code, seq, state, reason, created_at,"
                " closed_at) VALUES (?,?,'closed','測試輪次',?,?)",
                (code, seq, created_at, closed_at))
            self.conn.execute(
                "INSERT INTO error_cleanups(work_id,project_code,pattern,"
                " search_terms,search_scope,found_count,cleaned_count,kept_count,"
                " judgments,rule_location,comment_removed_count,comment_before,"
                " comment_after,residual_count,created_at)"
                " VALUES('W-001',?,'某種錯誤型態','[\"setTimeout\"]','全庫',"
                "3,2,1,'[]','workflow.py:1200',?,?,?,0,?)",
                (code, removed, comment_before, comment_after, created_at))

    def _seed_growing_comments(self):
        """三輪：註解總數 90 → 120 → 140（**連續 2 輪上升**）。"""
        self._seed_round("PRJ-OLD001", 1, "2026-12-01T00:00:00",
                         "2026-12-02T00:00:00", 100, 90)
        self._seed_round("PRJ-OLD002", 2, "2026-12-03T00:00:00",
                         "2026-12-04T00:00:00", 90, 120)
        self._seed_round(self.code, 3, "2026-12-05T00:00:00",
                         "2026-12-06T00:00:00", 120, 140)

    def _seed_flat_comments(self):
        """三輪：註解總數 90 → 90 → 90（**沒在上升**）。"""
        self._seed_round("PRJ-OLD001", 1, "2026-12-01T00:00:00",
                         "2026-12-02T00:00:00", 100, 90)
        self._seed_round("PRJ-OLD002", 2, "2026-12-03T00:00:00",
                         "2026-12-04T00:00:00", 90, 90)
        self._seed_round(self.code, 3, "2026-12-05T00:00:00",
                         "2026-12-06T00:00:00", 90, 90)

    def _seed_promoted_guard(self, created_at):
        """本輪有一條候選被升級成永久規則（→ 永久規則數上升）。"""
        with store.tx(self.conn):
            self.conn.execute(
                "INSERT INTO rule_candidates(source,statement,evidence_refs,"
                " occurrences,work_count,first_seen,last_seen,status,created_at,"
                " updated_at) VALUES('manual','測試用永久規則','[]',5,3,?,?,"
                "'promoted_guard',?,?)",
                (created_at, created_at, created_at, created_at))

    def _pack(self):
        return evidence_pack.build_evidence_pack(self.conn, self.code)

    # ------------------------------------------------------------ 守衛本體

    def test_e21_warns_when_comments_grow_for_two_rounds_in_a_row(self):
        """連續 2 輪註解總數上升、永久規則數沒上升 → E21 加「註解沉積警告」。"""
        self._seed_growing_comments()
        item = _item(self._pack(), "E21")
        self.assertIn("註解沉積警告", item["note"] or "",
                      "註解連續 2 輪上升、規則數沒長出來 → E21 要有沉積警告")

    def test_the_warning_reaches_the_review_prompt(self):
        """警告要進得了證據包摘要 → 進得了結案後復盤的逐項問。"""
        self._seed_growing_comments()
        summary = evidence_pack.pack_summary(self._pack())
        self.assertIn("註解沉積警告", summary,
                      "人看不到的警告等於沒有警告（摘要表要帶著它）")

    def test_no_warning_when_a_rule_was_promoted(self):
        """永久規則數有上升 → 註解變多是正常的，不該警告。"""
        self._seed_growing_comments()
        self._seed_promoted_guard("2026-12-05T12:00:00")
        item = _item(self._pack(), "E21")
        self.assertNotIn("註解沉積警告", item["note"] or "",
                         "規則長出來了就不算註解沉積")

    def test_no_warning_when_comments_are_not_growing(self):
        """註解總數沒上升 → 不警告。"""
        self._seed_flat_comments()
        item = _item(self._pack(), "E21")
        self.assertNotIn("註解沉積警告", item["note"] or "",
                         "註解沒在長大就沒有沉積問題")

    def test_the_cleanup_prompt_says_which_comments_may_go(self):
        """清除提示詞要講清楚：辯護註解一併刪、**理由型註解不准刪**。"""
        prompt = prompts.render_error_cleanup_prompt("T-000001", self.tmp)
        self.assertIn("註解只留", prompt,
                      "清除提示詞要寫明註解只留『為什麼』（§8.6a）")
        self.assertIn("不准為了壓數字", prompt,
                      "不准為了讓註解數字好看就刪掉講『為什麼』的註解（§8.6a）")


if __name__ == "__main__":
    unittest.main()
