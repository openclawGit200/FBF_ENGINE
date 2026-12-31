"""**9.2b 專案層靜態檢查接線 ＋ 9.3 三個時機的閘門與豁免**。

依據：2026-12-31 完整規劃 §9.2b、§9.3、§9.1c；案例清單見 §14.6b。

這組測試守四件事：

1. **9.2b 語言對照表**：語言怎麼偵測、什麼時候有靜態檢查義務。
2. **9.2b 建基礎棒**：沒有設定檔的專案，第一棒必為建基礎棒；
   已有設定檔的專案不派建基礎棒，只把既有規則登記進 `lint_rules`。
3. **9.3 三個閘門**：施工交件前（缺結果／還有違規／豁免沒理由）、
   驗收時（引擎重跑與宣稱不符）、結案總清（全庫跑一次）。
4. **9.3 證據包 E20**：違規清單、豁免數、豁免濫用警告。

**測試替身**：回執核對器與平台呼叫都用假的（不碰真的 OpenCode）。
"""
from __future__ import annotations

import json
import os
import shutil
import tempfile
import unittest

from fbf_engine import (compact, engine, evidence_pack, hostact, platform,  # noqa: E402
                         project, prompts, receipts, store, workflow)

#: 交接檔八欄（每一棒都要附）。
HANDOFF = {"ROLE": "TESTER", "OPEN WORK": "none", "SUBAGENTS RUNNING": "none",
           "RULES AND NUMBERS IN FORCE": "none", "RECIPES": "none",
           "DECISIONS AND WHY": "none", "LESSONS": "none", "SPEND": "0"}


def fake_verifier(endpoint, session_id, message_id, task_id,
                  dispatched_at=None, submitted_at=None, binary="opencode"):
    """回執核對器的**測試替身**（只證明流程，不證明真實平台）。"""
    return {"verified": True, "reason": "", "platform": "test",
            "message_id": message_id, "session_id": session_id,
            "model_id": "test/model", "context_id": "ctx-" + str(message_id),
            "finish": "stop", "detail": {}}


#: **乾淨的靜態檢查結果**（閘門 1 通過用）。
LINT_CLEAN = {"tool": "ruff", "command": "ruff check --output-format=json .",
              "violations": 0}


class LintHarness(unittest.TestCase):
    """一個可跑完整流程的**暫存專案**。"""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="fbf-lint-")
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.coordinator = engine.Coordinator(self.tmp, verifier=fake_verifier)
        self.addCleanup(self.coordinator.close)
        self.conn = self.coordinator.conn
        self._message_counter = 0
        self._stub_platform()
        self._seed_roles()
        self._seed_requirement()
        self._mark_engine_managed()

    def _mark_engine_managed(self):
        """**留一筆「引擎走過自己流程」的紀錄**（走過 GRILL／DECOMPOSE）。

        這不是建基礎棒的判準（判準只有「有語言、有工具、沒有設定檔」），
        只是讓這個暫存專案的樣子跟真的引擎專案一樣。
        """
        store.journal(self.conn, "decompose.dispatch", "T-000001",
                      detail={"requirements": ["R-001"]})

    # ------------------------------------------------------------ 平台替身

    def _stub_platform(self):
        """**測試絕不碰真的 OpenCode**（比照 `tests/test_fbf_engine.py`）。"""
        self._real_send = platform.send_to_session
        self._real_active = platform.active_sessions
        self._real_delivery = receipts.delivery_state
        self._real_scan = platform.hostterm.scan_sessions
        self._real_inspect = compact.inspect_session
        self._real_activity = hostact.session_activity
        platform.send_to_session = lambda *a, **k: {"state": "queued", "channel": "test"}
        platform.active_sessions = lambda *a, **k: []
        receipts.delivery_state = lambda *a, **k: receipts.DELIVERY_UNKNOWN
        platform.hostterm.scan_sessions = lambda cli="", timeout=20: []
        compact.inspect_session = lambda *a, **k: {"has_history": False,
                                                    "last_compact": None}
        hostact.session_activity = lambda *a, **k: {"state": hostact.STATE_IDLE,
                                                     "at": None, "source": "test"}
        self.addCleanup(self._restore_platform)

    def _restore_platform(self):
        platform.send_to_session = self._real_send
        platform.active_sessions = self._real_active
        receipts.delivery_state = self._real_delivery
        platform.hostterm.scan_sessions = self._real_scan
        compact.inspect_session = self._real_inspect
        hostact.session_activity = self._real_activity

    # ------------------------------------------------------------ 準備

    def _seed_roles(self):
        with store.tx(self.conn):
            for role, short, sid in (("PLANNER", "P1", "ses_planner"),
                                     ("THINKER", "T1", "ses_thinker"),
                                     ("WORKER", "W1", "ses_worker")):
                self.conn.execute(
                    "INSERT INTO roles(role, short_name, session_id, agent, status,"
                    " project_code, workdir, created_at) VALUES (?,?,?,?, 'active','','',?)",
                    (role, short, sid, "opencode", store.now()))

    def _seed_requirement(self, requirement_id="R-001"):
        with store.tx(self.conn):
            self.conn.execute(
                "INSERT INTO requirements(id, text, success_criterion, confirmed_at,"
                " premortem, created_at) VALUES (?,?,?,?,?,?)",
                (requirement_id, "做出可驗收的產物", "產物存在且雜湊相符",
                 store.now(),
                 '[{"cause": "死因一", "mitigation": "對策一"}]', store.now()))

    def write(self, relative, content):
        """在專案根目錄寫一個檔案（回傳絕對路徑）。"""
        path = os.path.join(self.tmp, relative)
        folder = os.path.dirname(path)
        if folder and not os.path.isdir(folder):
            os.makedirs(folder)
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(content)
        return path

    def write_python_config(self, select=("E9", "F")):
        """寫一份**最小可用**的 `pyproject.toml`（有靜態檢查義務）。"""
        lines = ["[tool.ruff]", "line-length = 120", "", "[tool.ruff.lint]",
                 "select = ["]
        lines.extend('    "%s",' % code for code in select)
        lines.append("]")
        return self.write("pyproject.toml", "\n".join(lines) + "\n")

    # ------------------------------------------------------------ 流程

    def make_work(self, work_id="W-001"):
        return self.coordinator.create_work("測試工單", "R-001", "把東西做出來",
                                            [{"name": "out.txt"}])

    def version(self, work_id="W-001"):
        row = self.conn.execute("SELECT version FROM works WHERE id = ?",
                                (work_id,)).fetchone()
        return int(row["version"]) if row else 0

    def state(self, work_id="W-001"):
        row = self.conn.execute("SELECT state FROM works WHERE id = ?",
                                (work_id,)).fetchone()
        return row["state"] if row else ""

    def open_task(self, work_id="W-001", stage=""):
        sql = "SELECT * FROM tasks WHERE work_id = ? AND status = 'open'"
        args = [work_id]
        if stage:
            sql += " AND stage = ?"
            args.append(stage)
        return self.conn.execute(sql + " ORDER BY created_at DESC LIMIT 1",
                                 args).fetchone()

    def open_task_by_stage(self, stage):
        return self.conn.execute(
            "SELECT * FROM tasks WHERE stage = ? AND status = 'open'"
            " ORDER BY created_at DESC LIMIT 1", (stage,)).fetchone()

    def submit(self, stage, payload, session_id, work_id="W-001"):
        """提交 → 跑一趟 tick。回傳 (提交結果, tick 報告)。"""
        self._message_counter += 1
        message_id = "msg-%04d" % self._message_counter
        task = self.open_task(work_id, stage)
        self.assertIsNotNone(task, "找不到 %s 階段的待辦" % stage)
        result = self.coordinator.submit_work(
            task["id"], work_id, self.version(work_id), session_id, stage,
            payload, message_id)
        report = self.coordinator.tick()
        return result, report

    def gaps_of(self, submission_id):
        row = self.conn.execute("SELECT status, gaps FROM submissions WHERE id = ?",
                                (submission_id,)).fetchone()
        return (row["status"], json.loads(row["gaps"] or "[]"))

    # ------------------------------------------------------------ payload

    def design_payload(self):
        return {
            "solutions": [
                {"priority": "fastest", "subagent_context_id": "ctx-a",
                 "approach": "做法甲：改 app.py", "cost": "低",
                 "change_scope": "小", "effort": "少", "risk": "低",
                 "verifiable_by": "跑測試", "reuses": "無"},
                {"priority": "best", "subagent_context_id": "ctx-b",
                 "approach": "做法乙：改 app.py 的另一處", "cost": "高",
                 "change_scope": "大", "effort": "多", "risk": "中",
                 "verifiable_by": "跑測試", "reuses": "無"},
            ],
            "design_note": "設計說明",
            "handoff": HANDOFF,
        }

    def acceptance_payload(self):
        return {
            "selection": {"solution_id": "ctx-a", "reason": "成本最小",
                          "rejected_because": ["成本較高"]},
            "checks": [
                {"id": "AC-01", "requirement_id": "R-001", "method": "跑測試",
                 "scope": "全部", "threshold": "100%", "evidence": "out.txt",
                 "required": True, "execution_kind": "test"},
            ],
            "handoff": HANDOFF,
        }

    def build_payload(self, **over):
        path = os.path.join(self.tmp, "out.txt")
        with open(path, "w", encoding="utf-8") as fh:
            fh.write("hello")
        size, digest = store.file_fingerprint(path)
        payload = {
            "outputs": [{"path": "out.txt", "size": size, "sha256": digest}],
            "done": ["做了"], "unfinished": [], "selfcheck": "跑過測試",
            "cases_ran": 3, "handoff": HANDOFF,
        }
        payload.update(over)
        return payload

    def verify_payload(self, **over):
        path = os.path.join(self.tmp, "out.txt")
        size, digest = store.file_fingerprint(path)
        payload = {
            "results": [{"id": "AC-01", "status": "PASS", "reason": "符合",
                         "evidence": {"path": "out.txt", "size": size,
                                      "sha256": digest}}],
            "cases_ran": 3,
            "handoff": HANDOFF,
        }
        payload.update(over)
        return payload

    def drive_to_build(self, work_id="W-001"):
        """**走到施工棒**（design → acceptance_design → build 的前一棒）。"""
        self.coordinator.tick()
        self.submit(workflow.DESIGN, self.design_payload(), "ses_thinker", work_id)
        self.submit(workflow.ACCEPTANCE_DESIGN, self.acceptance_payload(),
                    "ses_planner", work_id)
        return self.state(work_id)


# ---------------------------------------------------------------- 9.2b 語言對照表

class LanguageTable(unittest.TestCase):
    """**9.2b 的語言對照表寫死**——引擎不准自行選工具。"""

    def test_the_table_matches_the_spec(self):
        """三列照抄規格 §9.2b。"""
        table = workflow.LINT_LANGUAGE_TABLE
        self.assertEqual("ruff", table[workflow.LANG_PYTHON]["tool"])
        self.assertEqual("pyproject.toml",
                         table[workflow.LANG_PYTHON]["config_file"])
        self.assertEqual("eslint", table[workflow.LANG_TYPESCRIPT]["tool"])
        self.assertEqual("eslint.config.mjs",
                         table[workflow.LANG_TYPESCRIPT]["config_file"])
        self.assertEqual("none", table[workflow.LANG_OTHER]["tool"])
        self.assertEqual("", table[workflow.LANG_OTHER]["config_file"])

    def test_python_initial_rules_are_the_nine_groups(self):
        """Python 的初始規則＝9.1a 的九組代碼群。"""
        self.assertEqual(
            ["E9", "F", "B", "BLE", "S", "T20", "FIX", "TRY004", "PERF"],
            workflow.lint_initial_rules_of(workflow.LANG_PYTHON))

    def test_typescript_initial_rules(self):
        """TypeScript／JavaScript 的初始規則四條。"""
        self.assertEqual(
            ["no-console", "no-explicit-any", "no-unused-vars", "no-empty"],
            workflow.lint_initial_rules_of(workflow.LANG_TYPESCRIPT))

    def test_only_whitelisted_commands_are_defined(self):
        """**白名單指令**只有兩條；其他語言沒有指令。"""
        self.assertEqual(["ruff", "check", "--output-format=json", "."],
                         workflow.lint_check_command_of(workflow.LANG_PYTHON))
        self.assertEqual(["eslint", "--format", "json", "."],
                         workflow.lint_check_command_of(workflow.LANG_TYPESCRIPT))
        self.assertEqual([], workflow.lint_check_command_of(workflow.LANG_OTHER))


class ExistingRuleReading(unittest.TestCase):
    """**從既有設定檔讀出規則**（9.2b 的登記來源）。"""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="fbf-rules-")
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)

    def _write(self, relative, content):
        path = os.path.join(self.tmp, relative)
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(content)

    def test_python_select_is_read_group_by_group(self):
        """**Python：讀 `[tool.ruff.lint] select` 的代碼群**。"""
        self._write("pyproject.toml",
                    '[tool.ruff.lint]\nselect = [\n    "E9",  # 最低底線\n'
                    '    "F",\n]\n')
        rows = workflow.lint_existing_rules(self.tmp, workflow.LANG_PYTHON)
        self.assertEqual(["E9", "F"], [rule for rule, _ in rows])
        for _, fix in rows:
            self.assertTrue(fix, "修法必填")

    def test_eslint_rules_are_read(self):
        """**TypeScript／JavaScript：讀設定檔裡的規則名**。"""
        self._write("eslint.config.mjs", (
            "export default [\n  {\n    rules: {\n"
            '      "no-console": "error",\n'
            '      "no-unused-vars": "warn",\n'
            '      "@typescript-eslint/no-explicit-any": "error",\n'
            "    },\n  },\n];\n"))
        rows = workflow.lint_existing_rules(self.tmp, workflow.LANG_TYPESCRIPT)
        codes = [rule for rule, _ in rows]
        self.assertIn("no-console", codes)
        self.assertIn("no-unused-vars", codes)
        self.assertIn("@typescript-eslint/no-explicit-any", codes)

    def test_no_config_means_no_rules(self):
        """**沒有設定檔 → 不編規則**。"""
        self.assertEqual([], workflow.lint_existing_rules(
            self.tmp, workflow.LANG_PYTHON))

    def test_other_language_registers_a_none_row(self):
        """**其他語言 → 一列 `none` 並註明**。"""
        rows = workflow.lint_existing_rules(self.tmp, workflow.LANG_OTHER)
        self.assertEqual(1, len(rows))
        self.assertEqual("none", rows[0][0])
        self.assertIn("測試級", rows[0][1])


class LanguageDetection(unittest.TestCase):
    """**語言偵測**（9.2b）。"""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="fbf-lang-")
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)

    def _write(self, relative, content="x = 1\n"):
        path = os.path.join(self.tmp, relative)
        folder = os.path.dirname(path)
        if folder and not os.path.isdir(folder):
            os.makedirs(folder)
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(content)

    def test_python_files_mean_python(self):
        self._write("app.py")
        self.assertEqual(workflow.LANG_PYTHON,
                         workflow.lint_language_of(self.tmp))

    def test_typescript_files_mean_typescript(self):
        self._write("app.ts")
        self._write("app.jsx")
        self.assertEqual(workflow.LANG_TYPESCRIPT,
                         workflow.lint_language_of(self.tmp))

    def test_the_most_files_win(self):
        self._write("app.py")
        self._write("b.ts")
        self._write("c.ts")
        self.assertEqual(workflow.LANG_TYPESCRIPT,
                         workflow.lint_language_of(self.tmp))

    def test_other_languages_are_not_counted(self):
        self._write("main.rs")
        self._write("main.go")
        self.assertEqual(workflow.LANG_OTHER,
                         workflow.lint_language_of(self.tmp))

    def test_no_source_file_means_other(self):
        """**沒有任何來源檔 → 其他語言**（不建工具、沒有義務）。"""
        self.assertEqual(workflow.LANG_OTHER,
                         workflow.lint_language_of(self.tmp))

    def test_hidden_and_vendor_directories_are_skipped(self):
        self._write("node_modules/pkg/index.js")
        self._write(".venv/lib/mod.py")
        self._write("__pycache__/x.pyc")
        self.assertEqual(workflow.LANG_OTHER,
                         workflow.lint_language_of(self.tmp))


class LintObligation(unittest.TestCase):
    """**有沒有靜態檢查義務**＝根目錄有沒有對應的設定檔。"""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="fbf-oblig-")
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        with open(os.path.join(self.tmp, "app.py"), "w", encoding="utf-8") as fh:
            fh.write("x = 1\n")

    def test_no_config_file_means_no_obligation(self):
        self.assertFalse(workflow.project_lint_obligation(self.tmp))

    def test_config_file_means_obligation(self):
        with open(os.path.join(self.tmp, "pyproject.toml"), "w",
                  encoding="utf-8") as fh:
            fh.write("[tool.ruff.lint]\nselect = [\"E9\"]\n")
        self.assertTrue(workflow.project_lint_obligation(self.tmp))

    def test_other_language_never_has_an_obligation(self):
        with open(os.path.join(self.tmp, "main.rs"), "w", encoding="utf-8") as fh:
            fh.write("fn main() {}\n")
        self.assertFalse(workflow.project_lint_obligation(self.tmp))


# ---------------------------------------------------------------- 9.2b 建基礎棒

class LintSetupStage(LintHarness):
    """**9.2b 的建基礎棒**。"""

    def test_without_config_the_first_build_is_deferred(self):
        """**沒有設定檔 → 先派一棒建基礎，並暫緩派施工單**。"""
        self.write("app.py", "x = 1\n")
        self.make_work()
        self.drive_to_build()
        setup = self.open_task_by_stage(workflow.STAGE_LINT_SETUP)
        self.assertIsNotNone(setup, "沒有派建基礎棒")
        self.assertEqual("WORKER", setup["assigned_role"])
        self.assertIsNone(self.open_task(stage=workflow.BUILD),
                          "施工單不該在基礎建好之前派出去")

    def test_the_setup_stage_is_task_only(self):
        """**task-only**：有 task、沒有 work。"""
        self.write("app.py", "x = 1\n")
        self.make_work()
        self.drive_to_build()
        setup = self.open_task_by_stage(workflow.STAGE_LINT_SETUP)
        self.assertIsNotNone(setup)
        self.assertIsNone(setup["work_id"])
        self.assertIsNone(setup["issue_id"])

    def test_the_setup_stage_is_not_dispatched_twice(self):
        """**不重複派**（不空轉）。"""
        self.write("app.py", "x = 1\n")
        self.make_work()
        self.drive_to_build()
        self.coordinator.tick()
        self.coordinator.tick()
        rows = self.conn.execute(
            "SELECT COUNT(*) AS n FROM tasks WHERE stage = ?",
            (workflow.STAGE_LINT_SETUP,)).fetchone()["n"]
        self.assertEqual(1, rows)

    def test_the_setup_stage_closes_when_the_config_appears(self):
        """**設定檔建好 → 這棒收掉，才派施工單**。"""
        self.write("app.py", "x = 1\n")
        self.make_work()
        self.drive_to_build()
        setup = self.open_task_by_stage(workflow.STAGE_LINT_SETUP)
        self.assertIsNotNone(setup)
        self.write_python_config()
        self.coordinator.tick()
        row = self.conn.execute("SELECT status FROM tasks WHERE id = ?",
                                (setup["id"],)).fetchone()
        self.assertEqual("done", row["status"])
        self.assertIsNotNone(self.open_task(stage=workflow.BUILD),
                             "基礎建好之後要派施工單")

    def test_a_project_with_config_gets_no_setup_stage(self):
        """**已有設定檔的專案不派建基礎棒**。"""
        self.write("app.py", "x = 1\n")
        self.write_python_config(select=("E9", "F"))
        self.make_work()
        self.drive_to_build()
        self.assertIsNone(self.open_task_by_stage(workflow.STAGE_LINT_SETUP))
        self.assertIsNotNone(self.open_task(stage=workflow.BUILD))

    def test_existing_rules_are_registered(self):
        """**既有設定檔的專案 → 只把既有規則登記進 `lint_rules`**。"""
        self.write("app.py", "x = 1\n")
        self.write_python_config(select=("E9", "F"))
        self.make_work()
        self.drive_to_build()
        rows = self.conn.execute(
            "SELECT rule_code, tool, error_message_fix, status, project_code"
            " FROM lint_rules ORDER BY rule_code").fetchall()
        self.assertEqual(["E9", "F"], [row["rule_code"] for row in rows])
        for row in rows:
            self.assertEqual("ruff", row["tool"])
            self.assertTrue(row["error_message_fix"], "修法必填")
            self.assertEqual("active", row["status"])
            self.assertEqual(project.current_code(self.conn), row["project_code"])

    def test_registration_is_idempotent(self):
        """**同一條規則重複登記不產生重複列**。"""
        self.write("app.py", "x = 1\n")
        self.write_python_config(select=("E9", "F"))
        self.make_work()
        self.drive_to_build()
        before = self.conn.execute(
            "SELECT COUNT(*) AS n FROM lint_rules").fetchone()["n"]
        self.coordinator._register_existing_lint_rules(workflow.LANG_PYTHON)
        self.coordinator._register_existing_lint_rules(workflow.LANG_PYTHON)
        after = self.conn.execute(
            "SELECT COUNT(*) AS n FROM lint_rules").fetchone()["n"]
        self.assertEqual(before, after)

    def test_other_language_registers_a_none_row(self):
        """**其他語言 → 登記表 `tool` 填 `none` 並註明**。"""
        self.write("main.rs", "fn main() {}\n")
        self.make_work()
        self.drive_to_build()
        rows = self.conn.execute(
            "SELECT rule_code, tool, error_message_fix FROM lint_rules").fetchall()
        self.assertEqual(1, len(rows))
        self.assertEqual("none", rows[0]["rule_code"])
        self.assertEqual("none", rows[0]["tool"])
        self.assertIn("測試級", rows[0]["error_message_fix"])

    def test_other_language_does_not_get_a_setup_stage(self):
        """**其他語言不建工具 → 不派建基礎棒**。"""
        self.write("main.rs", "fn main() {}\n")
        self.make_work()
        self.drive_to_build()
        self.assertIsNone(self.open_task_by_stage(workflow.STAGE_LINT_SETUP))
        self.assertIsNotNone(self.open_task(stage=workflow.BUILD))

    def test_a_python_project_without_a_config_gets_the_setup_stage(self):
        """**專案有 Python 來源檔、沒有對應設定檔 → 先派建基礎棒**（9.2b）。

        觸發寫死：**專案第一張施工工單派工前**，引擎檢查專案根目錄有沒有
        對應的設定檔；沒有就先派一棒建基礎，**建好才派施工單**。
        （不論這個專案是怎麼開的——觸發條件只有「有語言、有工具、沒有設定檔」。）
        """
        self.write("app.py", "x = 1\n")
        self.make_work()
        self.drive_to_build()
        self.assertIsNotNone(self.open_task_by_stage(workflow.STAGE_LINT_SETUP),
                             "沒有設定檔的 Python 專案，第一棒必須是建基礎棒")
        self.assertIsNone(self.open_task(stage=workflow.BUILD),
                           "基礎還沒建好，不准派施工單")


# ---------------------------------------------------------------- 9.3 閘門 1

class BuildLintGate(LintHarness):
    """**9.3 閘門 1：施工交件前**。"""

    def setUp(self):
        super().setUp()
        self.write("app.py", "x = 1\n")
        self.write_python_config()
        self.make_work()
        self.drive_to_build()
        self.assertIsNotNone(self.open_task(stage=workflow.BUILD))

    def test_missing_lint_result_is_rejected(self):
        """**沒填欄位 → 退件 `lint.result_missing`**。"""
        result, _ = self.submit(workflow.BUILD, self.build_payload(),
                                "ses_worker")
        status, gaps = self.gaps_of(result["submission_id"])
        self.assertEqual("rejected", status)
        self.assertIn(workflow.GAP_LINT_RESULT_MISSING, gaps)

    def test_violations_remain_is_rejected(self):
        """**違規數大於零 → 退件 `lint.violations_remain`**。"""
        result, _ = self.submit(workflow.BUILD, self.build_payload(
            lint_result={"tool": "ruff", "command": "ruff check .",
                         "violations": 3}), "ses_worker")
        status, gaps = self.gaps_of(result["submission_id"])
        self.assertEqual("rejected", status)
        self.assertIn(workflow.GAP_LINT_VIOLATIONS_REMAIN, gaps)

    def test_a_clean_result_passes(self):
        """**填了、零違規 → 放行**。"""
        result, _ = self.submit(workflow.BUILD, self.build_payload(
            lint_result=dict(LINT_CLEAN)), "ses_worker")
        status, gaps = self.gaps_of(result["submission_id"])
        self.assertEqual("applied", status, gaps)
        self.assertEqual(workflow.VERIFY, self.state())


class NoObligationBuildGate(LintHarness):
    """**沒有靜態檢查義務的專案 → 三個閘門完全不擋**。"""

    def setUp(self):
        super().setUp()
        self.write("main.rs", "fn main() {}\n")
        self.make_work()
        self.drive_to_build()
        self.assertIsNotNone(self.open_task(stage=workflow.BUILD))

    def test_the_build_submission_is_not_blocked(self):
        """**沒有 `lint_result` 也不退件**（其他語言不建工具）。"""
        result, _ = self.submit(workflow.BUILD, self.build_payload(),
                                "ses_worker")
        status, gaps = self.gaps_of(result["submission_id"])
        self.assertEqual("applied", status, gaps)


# ---------------------------------------------------------------- 9.3 豁免

class WaiverGuard(LintHarness):
    """**9.3 的豁免機制**：豁免註解必須附理由。"""

    def setUp(self):
        super().setUp()
        self.write("app.py", "x = 1\n")
        self.write_python_config()
        self.make_work()
        self.drive_to_build()
        self.assertIsNotNone(self.open_task(stage=workflow.BUILD))

    def test_a_waiver_without_a_reason_is_rejected(self):
        """**豁免沒附理由 → 退件 `lint.waiver_no_reason`**。"""
        self.write("app.py", "import os  # noqa: F401\n")
        result, _ = self.submit(workflow.BUILD, self.build_payload(
            lint_result=dict(LINT_CLEAN), changed_files=["app.py"]), "ses_worker")
        status, gaps = self.gaps_of(result["submission_id"])
        self.assertEqual("rejected", status)
        self.assertIn(workflow.GAP_LINT_WAIVER_NO_REASON, gaps)

    def test_the_rejection_names_the_file_and_the_line(self):
        """**退件要指名哪個檔案哪一行**。"""
        self.write("app.py", "x = 1\nimport os  # noqa: F401\n")
        result, _ = self.submit(workflow.BUILD, self.build_payload(
            lint_result=dict(LINT_CLEAN), changed_files=["app.py"]), "ses_worker")
        self.assertEqual("rejected", self.gaps_of(result["submission_id"])[0])
        row = self.conn.execute(
            "SELECT details FROM rejection_log WHERE submission_id = ?"
            " ORDER BY id DESC LIMIT 1", (result["submission_id"],)).fetchone()
        detail = json.dumps(json.loads(row["details"] or "[]"), ensure_ascii=False)
        self.assertIn("app.py:2", detail)

    def test_a_waiver_with_a_reason_passes(self):
        """**附理由 → 放行**。"""
        self.write("app.py", "import os  # noqa: F401  # 理由：這個匯入是給別人用的\n")
        result, _ = self.submit(workflow.BUILD, self.build_payload(
            lint_result=dict(LINT_CLEAN), changed_files=["app.py"]), "ses_worker")
        status, gaps = self.gaps_of(result["submission_id"])
        self.assertEqual("applied", status, gaps)

    def test_files_without_waivers_are_not_touched(self):
        """**沒有豁免註解的檔案 → 不影響**。"""
        self.write("app.py", "x = 1\n")
        result, _ = self.submit(workflow.BUILD, self.build_payload(
            lint_result=dict(LINT_CLEAN), changed_files=["app.py"]), "ses_worker")
        self.assertEqual("applied", self.gaps_of(result["submission_id"])[0])


# ---------------------------------------------------------------- 9.3 閘門 2

class VerifyLintGate(LintHarness):
    """**9.3 閘門 2：驗收時——引擎自己重跑並比對**。"""

    def setUp(self):
        super().setUp()
        self.write("app.py", "x = 1\n")
        self.write_python_config()
        self.make_work()
        self.drive_to_build()
        result, _ = self.submit(workflow.BUILD, self.build_payload(
            lint_result=dict(LINT_CLEAN)), "ses_worker")
        self.assertEqual("applied", self.gaps_of(result["submission_id"])[0])
        self.assertIsNotNone(self.open_task(stage=workflow.VERIFY))

    def _stub_rerun(self, count):
        """**把引擎的重跑換成假的**（這台機器的 ruff 不在 PATH）。"""
        self.coordinator._run_lint_check = lambda: {
            "count": count,
            "violations": [{"file": "app.py", "line": 1, "code": "F401",
                            "message": "假的"} for _ in range(count)],
            "tool": "ruff", "command": "ruff check --output-format=json ."}

    def test_a_mismatch_is_rejected(self):
        """**重跑與宣稱不符 → 退件 `lint.result_mismatch`**。"""
        self._stub_rerun(2)
        result, _ = self.submit(workflow.VERIFY, self.verify_payload(
            lint_result=dict(LINT_CLEAN)), "ses_thinker")
        status, gaps = self.gaps_of(result["submission_id"])
        self.assertEqual("rejected", status)
        self.assertIn(workflow.GAP_LINT_RESULT_MISMATCH, gaps)

    def test_matching_counts_pass(self):
        """**重跑與宣稱一致 → 放行**。"""
        self._stub_rerun(0)
        result, _ = self.submit(workflow.VERIFY, self.verify_payload(
            lint_result=dict(LINT_CLEAN)), "ses_thinker")
        status, gaps = self.gaps_of(result["submission_id"])
        self.assertEqual("applied", status, gaps)

    def test_a_missing_tool_does_not_block(self):
        """**指令不存在 → 不擋**（環境沒有這個工具，不是代理的錯）。"""
        self.coordinator._run_lint_check = lambda: None
        result, _ = self.submit(workflow.VERIFY, self.verify_payload(
            lint_result=dict(LINT_CLEAN)), "ses_thinker")
        status, gaps = self.gaps_of(result["submission_id"])
        self.assertEqual("applied", status, gaps)

    def test_a_missing_result_is_rejected(self):
        """**驗收交件沒帶 `lint_result` → 退件**。"""
        self._stub_rerun(0)
        result, _ = self.submit(workflow.VERIFY, self.verify_payload(),
                                "ses_thinker")
        status, gaps = self.gaps_of(result["submission_id"])
        self.assertEqual("rejected", status)
        self.assertIn(workflow.GAP_LINT_RESULT_MISSING, gaps)

    def test_remaining_violations_are_rejected(self):
        """**驗收時還有違規 → 退件**（跟施工交件同一條規則）。"""
        self._stub_rerun(2)
        result, _ = self.submit(workflow.VERIFY, self.verify_payload(
            lint_result={"tool": "ruff", "command": "ruff check .",
                         "violations": 2}), "ses_thinker")
        status, gaps = self.gaps_of(result["submission_id"])
        self.assertEqual("rejected", status)
        self.assertIn(workflow.GAP_LINT_VIOLATIONS_REMAIN, gaps)


# ---------------------------------------------------------------- 9.3 證據包 E20

class EvidencePackE20(unittest.TestCase):
    """**9.3 的 E20 擴充**：違規清單、豁免數、豁免濫用警告。"""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="fbf-e20-")
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.coordinator = engine.Coordinator(self.tmp)
        self.addCleanup(self.coordinator.close)
        self.conn = self.coordinator.conn
        self.code = project.current_code(self.conn)

    def _write_report(self, code, waiver_total, rules, violations=()):
        payload = {"waiver_total": waiver_total, "waiver_new": 0, "rules": rules,
                   "violations": list(violations), "violation_count": len(violations),
                   "waiver_items": [], "waiver_new_items": []}
        with store.tx(self.conn):
            store.set_setting(self.conn, "lint_report:%s" % code,
                              json.dumps(payload, ensure_ascii=False))

    def _e20(self):
        pack = evidence_pack.build_evidence_pack(self.conn, self.code)
        for item in pack["items"]:
            if item["id"] == "E20":
                return item
        self.fail("證據包沒有 E20")

    def test_e20_carries_the_violation_list(self):
        """**違規清單進 E20**。"""
        violations = [{"file": "app.py", "line": 3, "code": "F401",
                       "message": "未用匯入"}]
        self._write_report(self.code, 0, 3, violations)
        item = self._e20()
        self.assertEqual(violations, item["value"]["lint_violations"])
        self.assertEqual(1, item["value"]["lint_violation_count"])

    def test_e20_carries_the_waiver_counts(self):
        """**豁免數與本輪新增豁免數進 E20**。"""
        with store.tx(self.conn):
            store.set_setting(self.conn, "lint_report:%s" % self.code, json.dumps({
                "waiver_total": 5, "waiver_new": 2, "rules": 3,
                "violations": [], "violation_count": 0,
                "waiver_items": [], "waiver_new_items": []}, ensure_ascii=False))
        item = self._e20()
        self.assertEqual(5, item["value"]["waiver_total"])
        self.assertEqual(2, item["value"]["waiver_new"])

    def test_two_rounds_of_rising_waivers_raise_the_warning(self):
        """**豁免總數連續 2 輪上升且規則數未升 → 證據包有警告**。"""
        self._make_previous_round()
        self._write_report("PRJ-OLD01", 1, 2)
        self._write_report(self.code, 3, 2)
        item = self._e20()
        self.assertIn("豁免濫用警告", item["note"])

    def test_no_warning_when_the_rule_count_rose(self):
        """**規則數有長出來 → 不是拿豁免取代規則 → 不警告**。"""
        self._make_previous_round()
        self._write_report("PRJ-OLD01", 1, 2)
        self._write_report(self.code, 3, 4)
        item = self._e20()
        self.assertNotIn("豁免濫用警告", item["note"])

    def test_no_warning_when_waivers_did_not_rise(self):
        """**豁免沒有上升 → 不警告**。"""
        self._make_previous_round()
        self._write_report("PRJ-OLD01", 5, 2)
        self._write_report(self.code, 3, 2)
        item = self._e20()
        self.assertNotIn("豁免濫用警告", item["note"])

    def _make_previous_round(self):
        """**造一個上一輪**（seq 比這一輪小一）。"""
        with store.tx(self.conn):
            self.conn.execute(
                "UPDATE project_codes SET seq = 2 WHERE code = ?", (self.code,))
            self.conn.execute(
                "INSERT INTO project_codes(code, seq, state, reason, created_at)"
                " VALUES ('PRJ-OLD01', 1, 'closed', '上一輪', ?)", (store.now(),))


# ---------------------------------------------------------------- 9.3 閘門 3

class ClosureLintGate(LintHarness):
    """**9.3 閘門 3：結案總清時全庫跑一次**。"""

    def setUp(self):
        super().setUp()
        self.write("app.py", "x = 1\n")
        self.write_python_config()
        self.coordinator._run_lint_check = lambda: {
            "count": 2,
            "violations": [{"file": "app.py", "line": 1, "code": "F401",
                            "message": "未用匯入"},
                           {"file": "app.py", "line": 2, "code": "F841",
                            "message": "未用變數"}],
            "tool": "ruff", "command": "ruff check --output-format=json ."}

    def test_the_full_check_result_is_stored(self):
        """**全庫跑一次 → 結果落進設定**（證據包 E20 讀它）。"""
        report = self.coordinator._refresh_lint_report()
        self.assertEqual(2, report["violation_count"])
        stored = self.coordinator._lint_report_of(project.current_code(self.conn))
        self.assertEqual(2, stored["violation_count"])
        self.assertEqual(2, len(stored["violations"]))

    def test_the_evidence_pack_shows_the_violations(self):
        """**違規清單進證據包 E20**。"""
        self.coordinator._refresh_lint_report()
        pack = evidence_pack.build_evidence_pack(
            self.conn, project.current_code(self.conn))
        e20 = [item for item in pack["items"] if item["id"] == "E20"][0]
        self.assertEqual(2, e20["value"]["lint_violation_count"])

    def test_violations_block_the_review_stage(self):
        """**有違規 → 不准進復盤棒**。"""
        self.coordinator._refresh_lint_report()
        self.assertGreater(self.coordinator._lint_blocking_violations(), 0)

    def test_a_clean_project_does_not_block(self):
        """**沒有違規 → 放行**。"""
        self.coordinator._run_lint_check = lambda: {
            "count": 0, "violations": [], "tool": "ruff",
            "command": "ruff check --output-format=json ."}
        self.coordinator._refresh_lint_report()
        self.assertEqual(0, self.coordinator._lint_blocking_violations())

    def test_the_waiver_recheck_lists_the_new_waivers(self):
        """**豁免過期複查：結案總清時逐筆列出本輪新增豁免**。"""
        self.write("app.py", "import os  # noqa: F401  # 理由：測試用\n")
        report = self.coordinator._refresh_lint_report()
        self.assertEqual(1, report["waiver_total"])
        text = prompts.render_error_cleanup_prompt(
            "T-000001", self.tmp, [], [], report["waiver_new_items"])
        self.assertIn("app.py:1", text)
        self.assertIn("本輪新增的豁免", text)


# ---------------------------------------------------------------- 9.1c 提示詞

class BuildPromptReminder(LintHarness):
    """**9.1c：施工棒加那一句**。"""

    def test_the_build_prompt_carries_the_sentence(self):
        """**施工棒的派工提示詞含 9.1c 那一句**。"""
        self.write("app.py", "x = 1\n")
        self.write_python_config()
        self.make_work()
        self.drive_to_build()
        row = self.conn.execute(
            "SELECT payload FROM outbox WHERE kind = 'dispatch'"
            " ORDER BY id DESC LIMIT 1").fetchone()
        self.assertIsNotNone(row)
        self.assertIn(prompts.LINT_RULE_REMINDER, row["payload"])

    def test_the_sentence_is_only_on_the_build_stage(self):
        """**其他棒不加這一句**。"""
        self.write("app.py", "x = 1\n")
        self.write_python_config()
        self.make_work()
        self.coordinator.tick()
        row = self.conn.execute(
            "SELECT payload FROM outbox WHERE kind = 'dispatch'"
            " ORDER BY id DESC LIMIT 1").fetchone()
        self.assertIsNotNone(row)
        self.assertNotIn(prompts.LINT_RULE_REMINDER, row["payload"])


if __name__ == "__main__":
    unittest.main()
