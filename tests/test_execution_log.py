"""**只追加決策紀錄**（2026-12-31 完整規劃 10.6）。

這張表是**證據**，不是狀態正本：工單狀態仍以 `works` 表為準。
**只追加是硬規則**：寫錯了不准改、不准刪，補一列新的取代舊列，舊列留著。

本檔覆蓋規格 10.6f 的案例清單，逐項對照：

- **10.6a**：新表與兩觸發器建得起來；舊資料庫開啟不炸；直接用資料庫語句
  更新或刪除紀錄列被觸發器中止；程式碼搜尋斷言 `fbf_engine/` 全部檔案不含
  更新或刪除 `execution_log` 的語句；第一列寫入前自動補起始標記列且格式正確；
  同一輪不重複寫起始列；專案代碼變更後新標記加新起始列。
- **10.6b**：三種證據格式合法各一案例通過；格式錯誤、檔案不存在、行號超出、
  提交查不到各被退且代碼正確；非版本庫時 `commit:` 只驗格式且結果註明未驗證；
  岔路列缺證據或缺理由被退；取代不存在的列被退、跨輪取代被退、取代起始列被退、
  合法取代通過且舊列仍在；引擎自動記列各一案例。
- **10.6c**：對帳清單組裝逐類各一案例、編號順序固定；交件漏一項被退；
  `logged` 指不存在編號被退；`backfilled` 補列落表且階段與結果正確、
  證據解不開被退；`not_a_decision` 缺理由被退；對帳齊全才套用結案判定。
- **10.6d**：無審查列交結案被退；審查列形狀正確且「無需注意」通過；
  「無需注意」多一字被退；最新審查是需注意時交結案被退、補新通過審查後通過；
  審查者模型與目前模型相同被退；補工單動作不要求審查列。
- **10.6e**：結案判定提示詞含對帳清單與審查形狀；三棒提示詞含岔路記列固定句；
  紀錄超過 100 列時提示詞註明截斷。

全程用**暫存專案**，不碰任何真實專案資料。
"""
from __future__ import annotations

import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from fbf_engine import engine, prompts, project, store, workflow  # noqa: E402
from tests.test_fbf_engine import HANDOFF, Harness  # noqa: E402
from tests.test_mcp_server import PLANNER, MCPHarness  # noqa: E402


#: 套件根目錄（本檔的上一層）。
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _git(root: str, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", root, *args],
                          stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                          timeout=30)


class LogHarness(unittest.TestCase):
    """一個有正本的暫存專案（低階層的紀錄寫入用）。"""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="fbf-log-")
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.conn = store.connect(self.tmp)
        self.addCleanup(self.conn.close)
        store.init_db(self.conn)
        self._write("out.txt", "產物內容\n")
        self._write("notes.txt", "第一行\n第二行\n第三行\n")

    def _write(self, name: str, text: str) -> str:
        path = os.path.join(self.tmp, name)
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(text)
        return path

    def _rows(self):
        return self.conn.execute(
            "SELECT * FROM execution_log ORDER BY id").fetchall()

    def _decision_rows(self):
        """**不是起始標記的列**（起始標記是引擎自動補的，不算在內）。"""
        return self.conn.execute(
            "SELECT * FROM execution_log WHERE stage <> ? ORDER BY id",
            (workflow.LOG_STAGE_RUN_START,)).fetchall()

    def _append(self, **kwargs):
        payload = {"stage": "design", "decision": "選最快案", "reason": "成本最小"}
        payload.update(kwargs)
        return workflow.append_execution_log(self.conn, **payload)

    def _assert_rejected(self, code: str, **kwargs):
        """這一列必須被**整列拒寫**（而且回對缺口代碼）。"""
        before = len(self._decision_rows())
        with self.assertRaises(ValueError) as ctx:
            self._append(**kwargs)
        self.assertIn(code, str(ctx.exception))
        self.assertEqual(len(self._decision_rows()), before, "被拒的一列不准落表")


# ---------------------------------------------------------------- A. 10.6a

class TestExecutionLogTable(LogHarness):
    """**表、觸發器、起始標記**。"""

    def test_the_table_and_the_two_triggers_are_created(self):
        """**新表與兩個只追加觸發器建得起來。**"""
        names = {row["name"] for row in self.conn.execute(
            "SELECT name FROM sqlite_master"
            " WHERE type IN ('table','trigger','index')")}
        self.assertIn("execution_log", names)
        self.assertIn("execution_log_no_update", names)
        self.assertIn("execution_log_no_delete", names)
        self.assertIn("idx_execution_log_run", names)

    def test_an_old_database_opens_without_exploding(self):
        """**舊資料庫開啟不炸**（升級前的正本沒有這張表 → 開得起來、資料不丢）。"""
        with store.tx(self.conn):
            self.conn.execute("DROP TRIGGER IF EXISTS execution_log_no_update")
            self.conn.execute("DROP TRIGGER IF EXISTS execution_log_no_delete")
            self.conn.execute("DROP TABLE IF EXISTS execution_log")
            self.conn.execute(
                "INSERT INTO settings(key, value) VALUES ('legacy_key', 'legacy_value')")
        store.init_db(self.conn)          # ← 不准炸
        row = self.conn.execute(
            "SELECT value FROM settings WHERE key = 'legacy_key'").fetchone()
        self.assertEqual(row["value"], "legacy_value", "舊資料要留著")
        names = {row["name"] for row in self.conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table'")}
        self.assertIn("execution_log", names)

    def test_updating_or_deleting_a_row_is_aborted(self):
        """**直接用資料庫語句改／刪紀錄列 → 觸發器中止。**"""
        log_id = self._append(evidence_ref="artifact:out.txt")
        with self.assertRaises(sqlite3.IntegrityError):
            self.conn.execute("UPDATE execution_log SET decision = '偷偷改掉' "
                              "WHERE id = ?", (log_id,))
        with self.assertRaises(sqlite3.IntegrityError):
            self.conn.execute("DELETE FROM execution_log WHERE id = ?", (log_id,))
        row = self.conn.execute(
            "SELECT decision FROM execution_log WHERE id = ?", (log_id,)).fetchone()
        self.assertEqual(row["decision"], "選最快案", "舊列必須留著")

    def test_no_engine_code_updates_or_deletes_the_log(self):
        """**引擎層不留後門**：`fbf_engine/` 全部檔案不得有更新／刪除紀錄的語句。

        ⚠️ 抓的是 SQL 句形「`UPDATE execution_log`」與「`DELETE FROM execution_log`」——
        `store.py` 裡的 `CREATE TRIGGER ... BEFORE UPDATE ON execution_log`
        是**規格要求的觸發器本體**，不是後門 → 不算違規。
        """
        engine_dir = os.path.join(ROOT, "fbf_engine")
        offenders = []
        for name in sorted(os.listdir(engine_dir)):
            if not name.endswith(".py"):
                continue
            with open(os.path.join(engine_dir, name), encoding="utf-8") as fh:
                text = fh.read().lower()
            offenders.extend("%s：%s" % (name, pattern)
                             for pattern in ("update execution_log",
                                             "delete from execution_log")
                             if pattern in text)
        self.assertEqual(offenders, [], "引擎層不准有更新／刪除紀錄的語句")

    def test_the_first_row_auto_writes_the_start_marker(self):
        """**第一列寫入前自動補起始標記列**，而且格式要對。"""
        self._append(evidence_ref="artifact:out.txt")
        rows = self._rows()
        self.assertEqual(len(rows), 2)
        start = rows[0]
        self.assertEqual(start["stage"], workflow.LOG_STAGE_RUN_START)
        self.assertEqual(start["decision"], workflow.LOG_START_DECISION)
        self.assertIsNone(start["work_id"])
        self.assertIsNone(start["evidence_ref"])
        self.assertIsNone(start["outcome"])
        self.assertIsNone(start["supersedes_id"])
        self.assertTrue(start["reason"], "起始列要寫觸發原因")
        code = project.current_code(self.conn)
        marker = store.get_setting(self.conn, workflow.LOG_RUN_MARKER_KEY, "")
        self.assertTrue(marker.startswith(code + "@"),
                        "本輪標記格式要是「<專案代碼>@<起始時間>」：%s" % marker)
        self.assertEqual(start["run_marker"], marker, "每一列都要帶本輪標記")
        self.assertTrue(start["ts"], "ts 由引擎自己填")

    def test_the_start_marker_is_not_written_twice_in_one_run(self):
        """**同一輪不重複寫起始列。**"""
        self._append(evidence_ref="artifact:out.txt")
        self._append(decision="選別的案", evidence_ref="artifact:out.txt")
        count = self.conn.execute(
            "SELECT COUNT(*) AS n FROM execution_log WHERE stage = ?",
            (workflow.LOG_STAGE_RUN_START,)).fetchone()["n"]
        self.assertEqual(count, 1)

    def test_a_new_project_code_makes_a_new_marker_and_start_row(self):
        """**專案代碼變更 → 新標記 ＋ 新起始列**（舊輪的紀錄留在舊輪）。"""
        self._append(evidence_ref="artifact:out.txt")
        old_marker = store.get_setting(self.conn, workflow.LOG_RUN_MARKER_KEY, "")
        with store.tx(self.conn):
            project.issue_code(self.conn, "換一輪")
        self._append(decision="第二輪的決定", evidence_ref="artifact:out.txt")
        new_marker = store.get_setting(self.conn, workflow.LOG_RUN_MARKER_KEY, "")
        self.assertNotEqual(new_marker, old_marker)
        self.assertTrue(new_marker.startswith(project.current_code(self.conn) + "@"))
        starts = self.conn.execute(
            "SELECT run_marker, reason FROM execution_log WHERE stage = ? ORDER BY id",
            (workflow.LOG_STAGE_RUN_START,)).fetchall()
        self.assertEqual(len(starts), 2, "新一輪要有一列新的起始標記")
        self.assertEqual(starts[1]["reason"], workflow.LOG_START_REASON_NEW_CODE)
        self.assertEqual(starts[1]["run_marker"], new_marker)

    def test_a_lost_marker_is_written_back(self):
        """**標記不見了 → 補回起始列**（同一輪不重複寫）。"""
        self._append(evidence_ref="artifact:out.txt")
        with store.tx(self.conn):
            self.conn.execute("DELETE FROM settings WHERE key = ?",
                              (workflow.LOG_RUN_MARKER_KEY,))
        self._append(decision="第二列", evidence_ref="artifact:out.txt")
        again = store.get_setting(self.conn, workflow.LOG_RUN_MARKER_KEY, "")
        self.assertTrue(again)
        starts = self.conn.execute(
            "SELECT reason FROM execution_log WHERE stage = ? ORDER BY id",
            (workflow.LOG_STAGE_RUN_START,)).fetchall()
        self.assertEqual(len(starts), 2, "標記遺失要補一列起始標記")
        self.assertEqual(starts[-1]["reason"], workflow.LOG_START_REASON_MARKER_LOST)
        self.assertTrue(again.startswith(project.current_code(self.conn) + "@"))


# ---------------------------------------------------------------- B. 10.6b

class TestEvidenceFormats(LogHarness):
    """**證據指標只有三種格式**。"""

    def test_the_three_legal_formats_all_pass(self):
        """**三種證據格式合法各一案例通過。**"""
        git_root = tempfile.mkdtemp(prefix="fbf-git-")
        self.addCleanup(shutil.rmtree, git_root, ignore_errors=True)
        _git(git_root, "init", "-q")
        _git(git_root, "-c", "user.email=t@example.com", "-c", "user.name=t",
             "commit", "-q", "--allow-empty", "-m", "第一個提交")
        head = _git(git_root, "rev-parse", "HEAD").stdout.decode("utf-8").strip()
        self.assertTrue(head)

        # 1. commit:（版本庫 → 引擎實查）
        git_conn = store.connect(git_root)
        self.addCleanup(git_conn.close)
        store.init_db(git_conn)
        workflow.append_execution_log(git_conn, "design", "選最快案",
                                      reason="成本最小", evidence_ref="commit:%s" % head)
        row = git_conn.execute(
            "SELECT evidence_ref FROM execution_log WHERE stage = 'design'").fetchone()
        self.assertEqual(row["evidence_ref"], "commit:%s" % head)

        # 2. file:（相對路徑 ＋ 行號）
        self._append(decision="改 app/web/search.html", evidence_ref="file:notes.txt:2")
        # 3. artifact:（相對路徑、檔案大小大於零）
        self._append(decision="產出 out.txt", evidence_ref="artifact:out.txt")
        self.assertEqual(len(self._decision_rows()), 2)   # 兩列決定 ＋ 一列起始標記

    def test_a_free_text_evidence_is_rejected(self):
        """**格式錯誤 → 退**，而且代碼要對。"""
        self._assert_rejected(workflow.GAP_LOG_EVIDENCE_UNRESOLVABLE,
                              evidence_ref="我改好了")

    def test_a_missing_file_is_rejected(self):
        """**檔案不存在 → 退**。"""
        self._assert_rejected(workflow.GAP_LOG_EVIDENCE_UNRESOLVABLE,
                              evidence_ref="file:missing.txt:1")
        self._assert_rejected(workflow.GAP_LOG_EVIDENCE_UNRESOLVABLE,
                              evidence_ref="artifact:missing.txt")

    def test_a_line_number_out_of_range_is_rejected(self):
        """**行號超出檔案總行數 → 退**。"""
        self._assert_rejected(workflow.GAP_LOG_EVIDENCE_UNRESOLVABLE,
                              evidence_ref="file:notes.txt:99")

    def test_an_unknown_commit_is_rejected(self):
        """**提交查不到 → 退**（版本庫裡真的查一次）。"""
        git_root = tempfile.mkdtemp(prefix="fbf-git-")
        self.addCleanup(shutil.rmtree, git_root, ignore_errors=True)
        _git(git_root, "init", "-q")
        _git(git_root, "-c", "user.email=t@example.com", "-c", "user.name=t",
             "commit", "-q", "--allow-empty", "-m", "第一個提交")
        git_conn = store.connect(git_root)
        self.addCleanup(git_conn.close)
        store.init_db(git_conn)
        with self.assertRaises(ValueError) as ctx:
            workflow.append_execution_log(
                git_conn, "design", "選最快案", reason="成本最小",
                evidence_ref="commit:0123456789abcdef0123456789abcdef01234567")
        self.assertIn(workflow.GAP_LOG_EVIDENCE_UNRESOLVABLE, str(ctx.exception))

    def test_outside_a_repository_a_commit_is_only_format_checked(self):
        """**非版本庫 → `commit:` 只驗格式，而且要註明沒驗過。**"""
        self._append(evidence_ref="commit:0123456789abcdef0123456789abcdef01234567")
        row = self.conn.execute(
            "SELECT outcome FROM execution_log WHERE stage = 'design'").fetchone()
        self.assertIn("提交未驗證（非版本庫）", row["outcome"])

    def test_a_branch_row_without_evidence_or_reason_is_rejected(self):
        """**岔路列缺證據或缺理由 → 退。**"""
        self._assert_rejected(workflow.GAP_LOG_EVIDENCE_UNRESOLVABLE,
                              evidence_ref="")
        self._assert_rejected(workflow.GAP_LOG_EVIDENCE_UNRESOLVABLE,
                              reason="", evidence_ref="artifact:out.txt")


class TestSupersedeRules(LogHarness):
    """**取代語意**。"""

    def test_superseding_an_unknown_row_is_rejected(self):
        """**取代不存在的列 → 退**。"""
        self._assert_rejected(workflow.GAP_LOG_SUPERSEDE_UNKNOWN,
                              evidence_ref="artifact:out.txt", supersedes_id=9999)

    def test_superseding_another_round_is_rejected(self):
        """**跨輪取代 → 退**（舊輪的紀錄就留在舊輪）。"""
        self._append(evidence_ref="artifact:out.txt")
        old_id = self.conn.execute(
            "SELECT id FROM execution_log WHERE stage = 'design'").fetchone()["id"]
        with store.tx(self.conn):
            project.issue_code(self.conn, "換一輪")
        self._assert_rejected(workflow.GAP_LOG_SUPERSEDE_UNKNOWN,
                              evidence_ref="artifact:out.txt", supersedes_id=old_id)

    def test_superseding_the_start_marker_row_is_rejected(self):
        """**取代起始標記列 → 退**。"""
        start_id = self.conn.execute(
            "SELECT id FROM execution_log WHERE stage = ?",
            (workflow.LOG_STAGE_RUN_START,)).fetchone()
        if start_id is None:
            self._append(evidence_ref="artifact:out.txt")
            start_id = self.conn.execute(
                "SELECT id FROM execution_log WHERE stage = ?",
                (workflow.LOG_STAGE_RUN_START,)).fetchone()
        self._assert_rejected(workflow.GAP_LOG_SUPERSEDE_UNKNOWN,
                              evidence_ref="artifact:out.txt",
                              supersedes_id=int(start_id["id"]))

    def test_a_legal_supersede_keeps_the_old_row(self):
        """**合法取代通過，而且舊列仍在**（只追加，不刪）。"""
        old_id = self._append(evidence_ref="artifact:out.txt")
        new_id = self._append(decision="改選最佳案", evidence_ref="artifact:out.txt",
                              supersedes_id=old_id)
        rows = self._rows()
        self.assertEqual(len(rows), 3, "舊列不刪")
        self.assertEqual(int(rows[1]["id"]), old_id)
        self.assertEqual(int(rows[2]["supersedes_id"]), old_id)
        # **被取代的列對帳與審查不算數**。
        live = workflow.execution_log_rows(self.conn)
        self.assertNotIn(old_id, [int(r["id"]) for r in live])
        self.assertIn(new_id, [int(r["id"]) for r in live])


class TestEngineAutoLogging(Harness):
    """**引擎自動記列的時機**（規格 10.6b 五處）。

    **第五處（重規劃動作套用）已啟用**——第 4.2 節（重規劃棒）施工後
    依規格「現在要加」。
    """

    def _rows(self, stage=""):
        if stage:
            return self.conn.execute(
                "SELECT * FROM execution_log WHERE stage = ? ORDER BY id",
                (stage,)).fetchall()
        return self.conn.execute(
            "SELECT * FROM execution_log ORDER BY id").fetchall()

    def test_the_adjudicate_close_is_logged(self):
        """**裁決棒結案 → 自動記一列。**"""
        self.make_work()
        self.coordinator.tick()
        self.submit(workflow.DESIGN, self.design_payload(), "ses_thinker")
        self.submit(workflow.ACCEPTANCE_DESIGN, self.acceptance_payload(), "ses_planner")
        self.submit(workflow.BUILD, self.build_payload(), "ses_worker")
        self.submit(workflow.VERIFY, self.verify_payload(), "ses_thinker")
        self.submit(workflow.ADJUDICATE,
                    {"action": "close", "close_reason": "驗收都過了", "handoff": HANDOFF},
                    "ses_planner")
        rows = self._rows(workflow.ADJUDICATE)
        self.assertEqual(len(rows), 1, "裁決結案要自動記一列")
        self.assertEqual(rows[0]["work_id"], "W-001")
        self.assertTrue(rows[0]["reason"], "自動記的列要有理由")
        self.assertTrue(rows[0]["evidence_ref"], "自動記的列要有證據指標")

    def test_the_adjudicate_rework_is_logged(self):
        """**裁決棒退回重工 → 自動記一列。**"""
        self.make_work()
        self.coordinator.tick()
        self.submit(workflow.DESIGN, self.design_payload(), "ses_thinker")
        self.submit(workflow.ACCEPTANCE_DESIGN, self.acceptance_payload(), "ses_planner")
        self.submit(workflow.BUILD, self.build_payload(), "ses_worker")
        self.submit(workflow.VERIFY, self.verify_payload(), "ses_thinker")
        self.submit(workflow.ADJUDICATE,
                    {"action": "rework", "rework_reason": "驗收不過",
                     "rework_type": workflow.REWORK_TYPE_ACCEPTANCE,
                     "handoff": HANDOFF}, "ses_planner")
        rows = self._rows(workflow.ADJUDICATE)
        self.assertEqual(len(rows), 1, "退回重工也要自動記一列")
        self.assertIn("重工", rows[0]["decision"])

    def test_a_used_threshold_approval_is_logged(self):
        """**門檻修訂核准被使用 → 自動記一列。**"""
        self.make_work()
        self.coordinator.tick()
        self.submit(workflow.DESIGN, self.design_payload(), "ses_thinker")
        self.submit(workflow.ACCEPTANCE_DESIGN, self.acceptance_payload(), "ses_planner")
        self.submit(workflow.BUILD, self.build_payload(), "ses_worker")
        self.submit(workflow.VERIFY, self.verify_payload(), "ses_thinker")
        rework = {"action": "rework", "rework_reason": "驗收方式訂錯了",
                  "rework_type": workflow.REWORK_TYPE_ACCEPTANCE, "handoff": HANDOFF}
        for round_no in (1, 2):
            self.submit(workflow.ADJUDICATE, rework, "ses_planner")
            self._submit_rework_design("改驗收方式",
                                       contexts=("ctx-c%d" % round_no, "ctx-d%d" % round_no))
            self.submit(workflow.REWORK_BUILD, self.build_payload(), "ses_worker")
            self.submit(workflow.VERIFY, self.verify_payload(), "ses_thinker")
        self.submit(workflow.ADJUDICATE,
                    {"action": "review", "diagnosis": "acceptance", "remedy": "revise",
                     "handoff": HANDOFF}, "ses_planner")
        self.assertEqual(self.state("W-001"), workflow.ACCEPTANCE_DESIGN)
        result = self.coordinator.approve_threshold_revision(
            "W-001", ["AC-01"], "這條門檻在這台機器不可達")
        self.assertTrue(result["ok"], result)
        payload = self.acceptance_payload()
        payload["checks"][0]["threshold"] = "50%"
        _, report = self.submit(workflow.ACCEPTANCE_DESIGN, payload, "ses_planner")
        self.assertTrue(report["applied"], report)
        rows = self._rows(workflow.ACCEPTANCE_DESIGN)
        self.assertTrue(rows, "門檻修訂核准被使用要自動記一列")
        self.assertIn("門檻", rows[-1]["decision"])

    def test_a_superseded_work_is_logged(self):
        """**工單被取代 → 自動記一列。**"""
        self.make_work("W-001")
        self.make_work("W-002")
        # **要有一個拿得出來的證據指標**（提交／產物／檔案）——不然引擎
        # 按規格「不記列並在 journal 註明」，不會編造指標。
        path = os.path.join(self.tmp, "out.txt")
        with open(path, "w", encoding="utf-8") as fh:
            fh.write("產物\n")
        size, digest = store.file_fingerprint(path)
        with store.tx(self.conn):
            self.conn.execute(
                "UPDATE works SET build_result = ? WHERE id = 'W-001'",
                (json.dumps({"done": ["做了"], "outputs": [
                    {"path": "out.txt", "size": size, "sha256": digest}]},
                    ensure_ascii=False),))
        result = self.coordinator.supersede_work(
            "W-001", ["W-002"], "需求變了", session_id="ses_planner")
        self.assertTrue(result.get("ok", True), result)
        rows = self._rows()
        decisions = [row["decision"] for row in rows]
        self.assertTrue(any("取代" in text for text in decisions),
                        "工單被取代要自動記一列：%s" % decisions)

    def test_the_project_close_decision_is_logged(self):
        """**專案結案判定 → 自動記一列。**"""
        self.make_work()
        self.coordinator.tick()
        self.submit(workflow.DESIGN, self.design_payload(), "ses_thinker")
        self.submit(workflow.ACCEPTANCE_DESIGN, self.acceptance_payload(), "ses_planner")
        self.submit(workflow.BUILD, self.build_payload(), "ses_worker")
        self.submit(workflow.VERIFY, self.verify_payload(), "ses_thinker")
        self.submit(workflow.ADJUDICATE,
                    {"action": "close", "close_reason": "完成", "handoff": HANDOFF},
                    "ses_planner")
        self.coordinator.tick()
        task = self.conn.execute(
            "SELECT * FROM tasks WHERE stage = ? AND status = 'open'",
            (workflow.STAGE_PROJECT_REVIEW,)).fetchone()
        self.assertIsNotNone(task, "應該有派專案結案檢視")
        # **10.6c／10.6d 的結案前提**：跨模型審查列 ＋ 逐項對帳（引擎層擋）。
        self.seed_log_review()
        result = self.coordinator.apply_project_review(
            task["id"], 1, "ses_planner", workflow.PR_COMPLETE, "目標達成",
            log_reconciliation=self.log_reconciliation_payload())
        self.assertTrue(result["ok"], result)
        rows = self._rows(workflow.STAGE_PROJECT_REVIEW)
        self.assertTrue(rows, "專案結案判定要自動記一列")

    def test_the_replan_action_is_logged(self):
        """**重規劃動作套用 → 自動記一列**（規格 §10.6b 第五處）。

        第 4.2 節（重規劃棒）已施工 → 依規格「重規劃動作套用」這一處
        **現在要加**（先前依規格「未施工前先不加」而跳過）。

        **要有一個拿得出來的證據指標**（提交／產物／檔案）——不然引擎
        按規格「不記列並在 journal 註明」，不會編造指標。
        """
        path = os.path.join(self.tmp, "out.txt")
        with open(path, "w", encoding="utf-8") as fh:
            fh.write("產物\n")
        with store.tx(self.conn):
            task_id = store.next_id(self.conn, "tasks", "T", 6)
            self.conn.execute(
                store.SQL_TASK_INSERT_WORK_ONLY,
                (task_id, None, workflow.STAGE_REPLAN,
                 "ses_planner", "PLANNER", store.now(), store.now()))
        result = self.coordinator.complete_replan(
            task_id, "ses_planner", {
                "actions": [{"kind": "create", "title": "補一張工單",
                             "requirement_id": "R-001", "content": "做出來",
                             "expected_outputs": [{"path": "out.txt"}]}],
                "reason": "剛結案的內容顯示還缺一張"})
        self.assertEqual(1, result["action_count"])
        rows = self._rows(workflow.STAGE_REPLAN)
        self.assertTrue(rows, "重規劃動作套用要自動記一列")
        self.assertIn("重規劃", rows[-1]["decision"])
        self.assertTrue(rows[-1]["evidence_ref"], "紀錄列要帶證據指標")


# ---------------------------------------------------------------- C. 10.6c

class ReconciliationHarness(Harness):
    """**能派專案結案檢視的暫存專案**。"""

    def _closed_work(self):
        self.make_work()
        self.coordinator.tick()
        self.submit(workflow.DESIGN, self.design_payload(), "ses_thinker")
        self.submit(workflow.ACCEPTANCE_DESIGN, self.acceptance_payload(), "ses_planner")
        self.submit(workflow.BUILD, self.build_payload(), "ses_worker")
        self.submit(workflow.VERIFY, self.verify_payload(), "ses_thinker")
        self.submit(workflow.ADJUDICATE,
                    {"action": "close", "close_reason": "完成", "handoff": HANDOFF},
                    "ses_planner")
        self.coordinator.tick()

    def _review_task(self):
        row = self.conn.execute(
            "SELECT * FROM tasks WHERE stage = ? AND status = 'open'",
            (workflow.STAGE_PROJECT_REVIEW,)).fetchone()
        self.assertIsNotNone(row, "應該有派專案結案檢視")
        return row

    def _items(self):
        return engine.build_log_reconciliation(self.conn,
                                              project.current_code(self.conn))

    def _write_review_row(self, model="other-model", reason="無需注意",
                          outcome="pass"):
        return workflow.append_execution_log(
            self.conn, workflow.LOG_STAGE_REVIEW,
            "%s%s" % (workflow.LOG_REVIEW_DECISION_PREFIX, model),
            reason=reason, outcome=outcome)

    def _submit(self, reconciliation, action=workflow.PR_COMPLETE):
        task = self._review_task()
        return self.coordinator.apply_project_review(
            task["id"], 1, "ses_planner", action, "目標達成",
            log_reconciliation=reconciliation)


class TestReconciliationList(ReconciliationHarness):
    """**對帳清單的組裝**。"""

    def test_the_list_has_the_five_kinds_in_a_fixed_order(self):
        """**逐類各一案例 ＋ 編號順序固定（K1、K2……）。**"""
        self._closed_work()
        code = project.current_code(self.conn)
        now = store.now()
        # ① 被取代的工單
        self.make_work("W-002")
        with store.tx(self.conn):
            self.conn.execute(
                "UPDATE works SET superseded_by = '[\"W-003\"]',"
                " supersede_reason = '需求變了', updated_at = ? WHERE id = 'W-002'",
                (now,))
        # ② 裁決退回重工
        with store.tx(self.conn):
            self.conn.execute(
                "INSERT INTO handoffs(work_id, from_state, to_state, from_role, to_role,"
                " payload, created_at) VALUES ('W-001',?,?, 'PLANNER','THINKER','{}',?)",
                (workflow.ADJUDICATE, workflow.REWORK_DESIGN, now))
        # ③ 門檻修訂核准
        with store.tx(self.conn):
            self.conn.execute(
                "INSERT INTO threshold_approvals(id, work_id, check_id, reason,"
                " approved_by, created_at) VALUES ('TA-001','W-001','AC-01','不可達','human',?)",
                (now,))
        # ④ 退件缺口
        with store.tx(self.conn):
            self.conn.execute(
                "INSERT INTO rejection_log(target_kind, target_id, submission_id, stage,"
                " session_id, role, short_name, gaps, fields, reason, payload,"
                " target_snapshot, details, created_at)"
                " VALUES ('work','W-001','S-1',?,'ses_thinker','THINKER','T1',?,?,?,"
                "'{}','{}','[]',?)",
                (workflow.DESIGN, json_gaps(["solution.too_similar"]),
                 json_gaps(["solution.too_similar"]), "退件", now))
        # ⑤ 選案不是最佳案（acceptance_payload 選的是 fastest 那案）
        items = self._items()
        self.assertTrue(items, "對帳清單不能是空的")
        keys = [item["key"] for item in items]
        self.assertEqual(keys, ["K%d" % (i + 1) for i in range(len(items))],
                         "編號要依序 K1、K2……")
        titles = " ".join(item["title"] for item in items)
        self.assertIn("取代", titles)
        self.assertIn("退回重工", titles)
        self.assertIn("門檻修訂核准", titles)
        self.assertIn("退件缺口", titles)
        self.assertIn("選案不是最佳案", titles)
        # **順序固定**：五類的先後次序不變。
        order = [titles.index("取代"), titles.index("退回重工"),
                 titles.index("門檻修訂核准"), titles.index("退件缺口"),
                 titles.index("選案不是最佳案")]
        self.assertEqual(order, sorted(order), "五類的順序寫死，不能換")
        for item in items:
            self.assertIn("title", item)
            self.assertIn("detail", item)
            self.assertIsInstance(item["logged"], bool)
        self.assertTrue(code)

    def test_logged_is_an_approximation(self):
        """**`logged` 是近似判定**（用工單編號與決定關鍵字比對）。"""
        self._closed_work()
        # **這一項沒記過**（另一張單的重工，紀錄裡沒有它）。
        other_id = self.make_work()
        with store.tx(self.conn):
            self.conn.execute(
                "INSERT INTO handoffs(work_id, from_state, to_state, from_role, to_role,"
                " payload, created_at) VALUES (?,?,?, 'PLANNER','THINKER','{}',?)",
                (other_id, workflow.ADJUDICATE, workflow.REWORK_DESIGN, store.now()))
        items = self._items()
        self.assertTrue(items)
        missing = [item for item in items if other_id in item["title"]]
        self.assertTrue(missing, "對帳清單要有 %s 那一項" % other_id)
        self.assertFalse(missing[0]["logged"], "沒記過就不算已記")
        # **記了 W-001 的裁決 → 提到 W-001 的項目算已記**（近似判定）。
        self.assertTrue(any(item["logged"] for item in items
                            if "W-001" in item["title"]),
                        "記了 W-001 的決定 → 提到 W-001 的項目要算已記")


class TestReconciliationSubmission(ReconciliationHarness):
    """**結案交件的對帳欄位**。"""

    def test_missing_a_key_is_rejected(self):
        """**交件漏一項 → 整批退回**，而且代碼要對。"""
        self._closed_work()
        # **多一項**（這一輪有一次裁決退回重工）→ 漏掉它要被指名退回。
        with store.tx(self.conn):
            self.conn.execute(
                "INSERT INTO handoffs(work_id, from_state, to_state, from_role, to_role,"
                " payload, created_at) VALUES ('W-001',?,?, 'PLANNER','THINKER','{}',?)",
                (workflow.ADJUDICATE, workflow.REWORK_DESIGN, store.now()))
        items = self._items()
        self.assertGreaterEqual(len(items), 2, "要有兩項才能測「漏一項」")
        result = self._submit([{"key": items[0]["key"], "status": "not_a_decision",
                                "reason": "這一項不是岔路決定"}])
        self.assertFalse(result["ok"])
        self.assertEqual(result["code"], workflow.GAP_LOG_RECONCILIATION_INCOMPLETE)
        self.assertIn(items[-1]["key"], result["message"],
                      "退回訊息要指名漏哪一項")

    def test_logged_with_a_wrong_log_id_is_rejected(self):
        """**`logged` 指不存在的編號 → 退。**"""
        self._closed_work()
        items = self._items()
        result = self._submit([{"key": item["key"], "status": "logged",
                                "log_id": 9999} for item in items])
        self.assertFalse(result["ok"])
        self.assertEqual(result["code"], workflow.GAP_LOG_RECONCILIATION_INCOMPLETE)

    def test_not_a_decision_without_a_reason_is_rejected(self):
        """**`not_a_decision` 缺理由 → 退。**"""
        self._closed_work()
        items = self._items()
        result = self._submit([{"key": item["key"], "status": "not_a_decision"}
                               for item in items])
        self.assertFalse(result["ok"])
        self.assertEqual(result["code"], workflow.GAP_LOG_RECONCILIATION_INCOMPLETE)

    def test_backfilled_writes_the_row_with_the_fixed_shape(self):
        """**`backfilled` 補列落表，階段與結果都固定。**"""
        self._closed_work()
        items = self._items()
        payload = [{
            "key": item["key"], "status": "backfilled",
            "backfill": {
                "work_id": "W-001",
                "decision": "補記：這一輪的決定",
                "reason": "結案對帳補記（原決定時間 2026-12-31 10:00:00）",
                "evidence_ref": "artifact:out.txt",
            },
        } for item in items]
        self._write_review_row()
        result = self._submit(payload)
        self.assertTrue(result["ok"], result)
        rows = self.conn.execute(
            "SELECT stage, outcome, reason FROM execution_log"
            " WHERE stage = ? ORDER BY id", (workflow.LOG_STAGE_RECONCILIATION,)).fetchall()
        self.assertEqual(len(rows), len(items))
        for row in rows:
            self.assertEqual(row["stage"], workflow.LOG_STAGE_RECONCILIATION)
            self.assertEqual(row["outcome"], workflow.LOG_RECONCILIATION_OUTCOME)
            self.assertIn(workflow.LOG_RECONCILIATION_REASON_MARK, row["reason"])

    def test_backfilled_with_unresolvable_evidence_is_rejected(self):
        """**`backfilled` 證據解不開 → 退**（不准因為是補記就放寬）。"""
        self._closed_work()
        items = self._items()
        payload = [{
            "key": item["key"], "status": "backfilled",
            "backfill": {
                "work_id": "W-001",
                "decision": "補記：這一輪的決定",
                "reason": "結案對帳補記（原決定時間 2026-12-31 10:00:00）",
                "evidence_ref": "artifact:不存在的檔案.txt",
            },
        } for item in items]
        self._write_review_row()
        result = self._submit(payload)
        self.assertFalse(result["ok"])
        self.assertEqual(result["code"], workflow.GAP_LOG_RECONCILIATION_INCOMPLETE)
        count = self.conn.execute(
            "SELECT COUNT(*) AS n FROM execution_log WHERE stage = ?",
            (workflow.LOG_STAGE_RECONCILIATION,)).fetchone()["n"]
        self.assertEqual(count, 0, "驗不過就不准補記落表")

    def test_a_complete_reconciliation_lets_the_close_through(self):
        """**對帳齊全才套用結案判定**。"""
        self._closed_work()
        items = self._items()
        self._write_review_row()
        payload = [{"key": item["key"], "status": "not_a_decision",
                    "reason": "這一項不是岔路決定"} for item in items]
        result = self._submit(payload)
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["data"]["state"], workflow.PR_CLOSED)

    def test_closing_without_the_reconciliation_field_is_rejected(self):
        """**引擎層**：交件**缺 `log_reconciliation`** → 整批退回。

        規格 10.6c：「**不准跳過對帳先結案**」——
        守衛在**引擎層**生效，不只在 MCP 層（直接呼叫引擎 API 也擋）。
        """
        self._closed_work()
        self._write_review_row()
        result = self._submit(None)
        self.assertFalse(result["ok"])
        self.assertEqual(result["code"], workflow.GAP_LOG_RECONCILIATION_INCOMPLETE)
        self.assertEqual(store.get_setting(self.conn, "closed_at", ""),
                         "", "對帳不過卻把專案結了")


# ---------------------------------------------------------------- D. 10.6d

class TestCrossModelReview(ReconciliationHarness):
    """**跨模型審查**。"""

    def test_closing_without_a_review_row_is_rejected(self):
        """**無審查列交結案 → 退**，而且代碼要對。"""
        self._closed_work()
        items = self._items()
        payload = [{"key": item["key"], "status": "not_a_decision",
                    "reason": "這一項不是岔路決定"} for item in items]
        result = self._submit(payload)
        self.assertFalse(result["ok"])
        self.assertEqual(result["code"], workflow.GAP_LOG_REVIEW_MISSING)

    def test_a_review_row_with_the_legal_no_attention_value_passes(self):
        """**審查列形狀正確且「無需注意」通過。**"""
        self._closed_work()
        log_id = self._write_review_row(reason=workflow.LOG_REVIEW_NO_ATTENTION,
                                        outcome=workflow.LOG_REVIEW_PASS)
        row = self.conn.execute(
            "SELECT stage, work_id, decision, reason, outcome FROM execution_log"
            " WHERE id = ?", (log_id,)).fetchone()
        self.assertEqual(row["stage"], workflow.LOG_STAGE_REVIEW)
        self.assertIsNone(row["work_id"])
        self.assertEqual(row["decision"],
                         "%sother-model" % workflow.LOG_REVIEW_DECISION_PREFIX)
        self.assertEqual(row["reason"], "無需注意")
        self.assertEqual(row["outcome"], "pass")

    def test_no_attention_with_one_more_character_is_rejected(self):
        """**「無需注意」多一個字 → 退**。"""
        problem = workflow.execution_log_review_problem(
            self.conn, "other-model", "無需注意（大致沒問題）", "pass")
        self.assertTrue(problem, "多一個字就不算合法的『無需注意』")

    def test_the_latest_review_must_be_a_pass(self):
        """**最新審查是需注意 → 交結案被退；補一列新的通過審查後就過。**"""
        self._closed_work()
        items = self._items()
        payload = [{"key": item["key"], "status": "not_a_decision",
                    "reason": "這一項不是岔路決定"} for item in items]
        self._write_review_row(reason="第二段寫得不夠清楚", outcome="attention")
        result = self._submit(payload)
        self.assertFalse(result["ok"])
        self.assertEqual(result["code"], workflow.GAP_LOG_REVIEW_MISSING)
        # **補一列新的 pass 審查列**（不准改舊的）→ 通過。
        self._write_review_row(reason=workflow.LOG_REVIEW_NO_ATTENTION,
                                outcome="pass")
        task = self._review_task()
        result = self.coordinator.apply_project_review(
            task["id"], 1, "ses_planner", workflow.PR_COMPLETE, "目標達成",
            log_reconciliation=payload)
        self.assertTrue(result["ok"], result)
        rows = self.conn.execute(
            "SELECT reason, outcome FROM execution_log WHERE stage = ? ORDER BY id",
            (workflow.LOG_STAGE_REVIEW,)).fetchall()
        self.assertEqual(len(rows), 2, "舊的審查列不刪、不改")

    def test_the_reviewer_model_must_not_be_the_current_model(self):
        """**審查者模型跟目前模型相同 → 退**。"""
        with store.tx(self.conn):
            store.set_setting(self.conn, workflow.LOG_CURRENT_MODEL_KEY, "same-model")
        problem = workflow.execution_log_review_problem(
            self.conn, "same-model", "無需注意", "pass")
        self.assertTrue(problem, "自己審自己不算跨模型審查")
        # **該鍵不存在時跳過這一判**（不要因為沒設定就擋住結案）。
        with store.tx(self.conn):
            self.conn.execute("DELETE FROM settings WHERE key = ?",
                              (workflow.LOG_CURRENT_MODEL_KEY,))
        self.assertEqual(
            workflow.execution_log_review_problem(
                self.conn, "same-model", "無需注意", "pass"), "")

    def test_adding_work_does_not_need_a_review_row(self):
        """**補工單動作不要求審查列**（不要擋住其他出路）。"""
        self._closed_work()
        task = self._review_task()
        result = self.coordinator.apply_project_review(
            task["id"], 1, "ses_planner", workflow.PR_ADD_WORK, "還缺一份",
            new_works=[{"title": "補做缺的部分", "requirement_id": "R-001",
                        "content": "把缺的補上",
                        "expected_outputs": [{"name": "x.txt"}]}])
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["data"]["state"], workflow.PR_REOPENED)


# ---------------------------------------------------------------- E. 10.6e

class TestExecutionLogTools(MCPHarness):
    """**兩個新工具**（10.6b 的 append／10.6d 的 review）。"""

    def setUp(self):
        super().setUp()
        self.bind_all()
        with open(os.path.join(self.tmp, "out.txt"), "w", encoding="utf-8") as fh:
            fh.write("產物\n")

    def _append(self, **args):
        payload = {"stage": "design", "decision": "選最快案", "reason": "成本最小",
                   "evidence_ref": "artifact:out.txt",
                   "session_uuid": self.uuids[PLANNER]}
        payload.update(args)
        return self.call("fbflow_execution_log_append", payload)

    def test_the_append_tool_writes_exactly_one_row(self):
        """**記一列 → 落一列**（`ts` 與 `run_marker` 引擎自己填）。"""
        result = self._append()
        self.assertTrue(result["ok"], result)
        self.assertTrue(result["data"]["log_id"])
        self.assertTrue(result["data"]["run_marker"])
        row = self.conn.execute(
            "SELECT ts, run_marker, stage, decision FROM execution_log"
            " WHERE stage = 'design'").fetchone()
        self.assertTrue(row["ts"])
        self.assertEqual(row["run_marker"], result["data"]["run_marker"])
        self.assertEqual(row["decision"], "選最快案")

    def test_the_append_tool_returns_the_gap_code(self):
        """**證據解不開 → 回缺口代碼**（不是一般錯誤）。"""
        result = self._append(evidence_ref="file:missing.txt:1")
        self.assertFalse(result["ok"])
        self.assertEqual(result["code"], workflow.GAP_LOG_EVIDENCE_UNRESOLVABLE)

    def test_the_review_tool_writes_a_review_row(self):
        """**審查列形狀照規格寫。**"""
        result = self.call("fbflow_execution_log_review", {
            "reviewer_model": "other-model", "reason": "無需注意", "outcome": "pass",
            "session_uuid": self.uuids[PLANNER]})
        self.assertTrue(result["ok"], result)
        row = self.conn.execute(
            "SELECT stage, work_id, decision, reason, outcome FROM execution_log"
            " WHERE stage = ?", (workflow.LOG_STAGE_REVIEW,)).fetchone()
        self.assertIsNotNone(row)
        self.assertIsNone(row["work_id"])
        self.assertEqual(row["decision"], "跨模型審查：other-model")
        self.assertEqual(row["reason"], "無需注意")
        self.assertEqual(row["outcome"], "pass")

    def test_the_review_tool_refuses_one_more_character(self):
        """**「無需注意」多一個字 → 退**。"""
        result = self.call("fbflow_execution_log_review", {
            "reviewer_model": "other-model", "reason": "無需注意（大致沒問題）",
            "outcome": "pass", "session_uuid": self.uuids[PLANNER]})
        self.assertFalse(result["ok"])
        self.assertEqual(result["code"], workflow.GAP_LOG_REVIEW_MISSING)

    def test_closing_without_a_reconciliation_is_refused_at_the_mcp_layer(self):
        """**結案不交對帳 → MCP 層就退**（不准跳過對帳先結案）。"""
        result = self.call("fbflow_report_project_review", {
            "task_id": "T-000001", "expected_version": 1, "action": "complete",
            "reason": "目標達成", "session_uuid": self.uuids[PLANNER]})
        self.assertFalse(result["ok"])
        self.assertEqual(result["code"], workflow.GAP_LOG_RECONCILIATION_INCOMPLETE)


# ---------------------------------------------------------------- E. 10.6e

class TestPrompts(ReconciliationHarness):
    """**提示詞**。"""

    def test_the_close_prompt_carries_the_reconciliation_and_the_review_shape(self):
        """**結案判定提示詞含對帳清單與審查形狀。**"""
        self._closed_work()
        task = self._review_task()
        text = self.conn.execute(
            "SELECT payload FROM outbox WHERE task_id = ?",
            (task["id"],)).fetchone()["payload"]
        self.assertIn("log_reconciliation", text)
        self.assertIn("K1", text, "對帳清單要逐項帶進提示詞")
        self.assertIn("無需注意", text, "要寫明『無需注意』這個合法值")
        self.assertIn("跨模型審查", text, "要寫明審查列的形狀")
        self.assertIn("只追加", text, "要提醒只追加")

    def test_the_three_stages_carry_the_fixed_sentence(self):
        """**三棒提示詞含岔路記列固定句**（逐字照抄規格）。"""
        self.make_work()
        self.coordinator.tick()
        self.submit(workflow.DESIGN, self.design_payload(), "ses_thinker")
        self.submit(workflow.ACCEPTANCE_DESIGN, self.acceptance_payload(), "ses_planner")
        self.submit(workflow.BUILD, self.build_payload(), "ses_worker")
        self.submit(workflow.VERIFY, self.verify_payload(), "ses_thinker")
        self.submit(workflow.ADJUDICATE,
                    {"action": "close", "close_reason": "完成", "handoff": HANDOFF},
                    "ses_planner")
        for stage in (workflow.DESIGN, workflow.BUILD, workflow.ADJUDICATE):
            with self.subTest(stage=stage):
                rows = self.conn.execute(
                    "SELECT o.payload FROM outbox o JOIN tasks t ON t.id = o.task_id"
                    " WHERE t.stage = ? ORDER BY o.id", (stage,)).fetchall()
                self.assertTrue(rows, "%s 棒沒有派工提示詞" % stage)
                self.assertIn(prompts.LOG_DECISION_REMINDER, rows[-1]["payload"],
                              "%s 棒沒有帶岔路記列固定句" % stage)
        # **固定句逐字照抄規格**。
        self.assertEqual(
            prompts.LOG_DECISION_REMINDER,
            "遇到岔路決定（選案、改範圍、放棄某條路）時，先用 "
            "`fbflow_execution_log_append` 記一列：決定、理由、證據指標；"
            "證據指標只能用 `commit:`、`file:路徑:行號`、`artifact:路徑` 三種格式。")

    def test_more_than_a_hundred_rows_is_truncated_with_a_note(self):
        """**紀錄超過 100 列時提示詞要註明截斷**（不准靜默截斷）。"""
        self._closed_work()
        for index in range(105):
            workflow.append_execution_log(
                self.conn, workflow.ADJUDICATE, "第 %d 個決定" % index,
                reason="測試用", evidence_ref="artifact:out.txt")
        rows = workflow.execution_log_rows(self.conn)
        text = prompts.render_execution_log_prompt([], rows)
        self.assertIn("截斷", text)
        self.assertIn("共 %d 列" % len(rows), text)
        self.assertNotIn("第 0 個決定", text, "只帶最近 100 列")


def json_gaps(codes):
    return json.dumps(codes, ensure_ascii=False)


if __name__ == "__main__":
    unittest.main()
