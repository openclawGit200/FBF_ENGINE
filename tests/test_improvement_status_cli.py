"""**7.4 三表狀態統一與看板呈現**（2026-12-31 完整規劃 7.4a、7.4b、7.4c）。

**這組測試守什麼**：`skill_improvements` 與 `new_skill_requests` 原本
**只有欄位、沒有推進入口**（兩張死巷表）——產出進了表就卡在那裡，
沒人知道修了沒。現況看板也只呈現引擎改善。

**三條規則**：

1. 三張表都有狀態指令，**狀態詞彙寫死**，非法值報錯不靜默接受。
2. 看板**三類都呈現**。
3. 歷輪查詢**相容舊編號**（既有舊列的 `review_id` 是詢問代碼格式）。
"""
import os
import shutil
import subprocess
import sys
import tempfile
import unittest

from fbf_engine import dashboard, store


class ImprovementStatusCli(unittest.TestCase):
    """狀態與修訂指令。"""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="fbf-impr-cli-")
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.conn = store.connect(self.tmp)
        store.init_db(self.conn)
        self.addCleanup(self.conn.close)
        self.cli = os.path.join(
            os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "fbf.py")
        with store.tx(self.conn):
            self.conn.execute(
                "INSERT INTO engine_improvements(review_id,target,suggestion,reason,"
                " status,created_at) VALUES('PRJ-A','引擎','改這樣','理由','open',?)",
                (store.now(),))
            self.conn.execute(
                "INSERT INTO skill_improvements(review_id,skill,target,suggestion,"
                " reason,status,created_at)"
                " VALUES('PRJ-A','SK','段','改那樣','理由','open',?)",
                (store.now(),))
            self.conn.execute(
                "INSERT INTO new_skill_requests(review_id,name,purpose,source,"
                " status,created_at)"
                " VALUES('PRJ-A','新技能','解決什麼','依據','open',?)",
                (store.now(),))

    def _run(self, *args):
        env = dict(os.environ, FBF_PROJECT_ROOT=self.tmp)
        return subprocess.run([sys.executable, self.cli] + list(args),
                              capture_output=True, text=True, env=env)

    def test_status_command_accepts_legal_values(self):
        """三張表的合法狀態都要能推進。"""
        cases = (("engine_improvements", "done"),
                 ("skill_improvements", "done"),
                 ("new_skill_requests", "built"))
        for table, status in cases:
            result = self._run("review", "suggestion-status", table, "1",
                               "--status", status)
            self.assertEqual(0, result.returncode,
                             "%s 推進失敗：%s" % (table, result.stderr))
            row = self.conn.execute(
                "SELECT status FROM %s WHERE id = 1" % table).fetchone()
            self.assertEqual(status, row["status"], table)

    def test_status_command_rejects_illegal_value(self):
        """**非法狀態值要報錯，不准靜默接受**。"""
        result = self._run("review", "suggestion-status",
                           "new_skill_requests", "1", "--status", "done")
        self.assertNotEqual(0, result.returncode,
                            "new_skill_requests 不該接受 done")
        row = self.conn.execute(
            "SELECT status FROM new_skill_requests WHERE id = 1").fetchone()
        self.assertEqual("open", row["status"], "非法狀態竟然寫進去了")

    def test_revise_command_keeps_same_id(self):
        """修訂完仍是同一筆 id（稽核上留得下「被修訂過」）。"""
        result = self._run("review", "suggestion-revise", "skill_improvements", "1",
                           "--suggestion", "改成這樣")
        self.assertEqual(0, result.returncode, result.stderr)
        row = self.conn.execute(
            "SELECT suggestion FROM skill_improvements WHERE id = 1").fetchone()
        self.assertEqual("改成這樣", row["suggestion"])

    def test_revise_requires_the_subject(self):
        """**主體欄位必填**——不給就不准改。"""
        result = self._run("review", "suggestion-revise", "engine_improvements", "1")
        self.assertNotEqual(0, result.returncode, "沒給 --suggestion 竟然改成功了")
        row = self.conn.execute(
            "SELECT suggestion FROM engine_improvements WHERE id = 1").fetchone()
        self.assertEqual("改這樣", row["suggestion"], "內容被改了")


class ImprovementDashboard(unittest.TestCase):
    """看板三類呈現 + 歷輪查詢相容舊編號。"""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="fbf-impr-dash-")
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.conn = store.connect(self.tmp)
        store.init_db(self.conn)
        self.addCleanup(self.conn.close)

    def test_dashboard_shows_all_three_kinds(self):
        """**三類都呈現**（技能改善與新技能需求原本沒人看得到）。"""
        with store.tx(self.conn):
            self.conn.execute(
                "INSERT INTO engine_improvements(review_id,target,suggestion,reason,"
                " status,created_at) VALUES('PRJ-A','引擎','改這樣','理由','open',?)",
                (store.now(),))
            self.conn.execute(
                "INSERT INTO skill_improvements(review_id,skill,target,suggestion,"
                " reason,status,created_at)"
                " VALUES('PRJ-A','SK','段','改那樣','理由','open',?)",
                (store.now(),))
            self.conn.execute(
                "INSERT INTO new_skill_requests(review_id,name,purpose,source,"
                " status,created_at)"
                " VALUES('PRJ-A','新技能','解決什麼','依據','open',?)",
                (store.now(),))
        state = dashboard.collect_state(self.conn)
        all_kinds = state["improvements_all"]
        for table in ("engine_improvements", "skill_improvements",
                      "new_skill_requests"):
            self.assertIn(table, all_kinds)
            self.assertEqual(1, len(all_kinds[table]["items"]), table)
            item = all_kinds[table]["items"][0]
            for key in ("id", "review_id", "target", "status", "created_at"):
                self.assertIn(key, item, table)

    def test_historical_query_keeps_old_review_id_format(self):
        """**舊編號格式的建議照樣查得到**（不要用 `review_id` 過濾掉）。"""
        with store.tx(self.conn):
            # 舊格式：結案後那棒當初用的是詢問代碼。
            self.conn.execute(
                "INSERT INTO engine_improvements(review_id,target,suggestion,reason,"
                " status,created_at) VALUES('PCR-ABC','引擎','舊的','理由','open',?)",
                (store.now(),))
            self.conn.execute(
                "INSERT INTO engine_improvements(review_id,target,suggestion,reason,"
                " status,created_at) VALUES('PRJ-B','引擎','新的','理由','open',?)",
                (store.now(),))
        state = dashboard.collect_state(self.conn)
        items = state["improvements_all"]["engine_improvements"]["items"]
        ids = {item["review_id"] for item in items}
        self.assertIn("PCR-ABC", ids, "舊編號格式的建議不見了")
        self.assertIn("PRJ-B", ids)


if __name__ == "__main__":
    unittest.main()
