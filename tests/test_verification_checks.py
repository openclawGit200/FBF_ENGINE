"""**10.5 形式驗證同步錨點**（2026-12-31 完整規劃 10.5a～10.5f）。

**原則**：把少數關鍵性質做成可重跑的檢查，並把檢查與它涵蓋的程式碼綁在一起——
程式改了，檢查自動變過期，過期的檢查不准再被引用當證據。

**範圍寫死：只做工單狀態機一處**（`works` 的狀態轉移與守衛）。

**本檔的案例清單照 10.5f 逐條寫**（不刪減）：

- **10.5a／10.5b**：新表建得起來、欄位齊全；舊資料庫開啟不炸；
  含兩個涵蓋檔案的專案自動種三列且狀態是 `stale`、不含的專案不種；
  重複 `tick` 不重複種；`covered_files` 出現白名單外檔案被退、代碼正確；
  三條檢查程式正常模式結束碼為零；三條能失敗示範模式結束碼非零且印出反例；
  故意把已結案轉移改壞（測試裡改常數）檢查程式抓得到。
- **10.5c**：改涵蓋函式的原始碼後 `refresh_verification_staleness` 把列標 `stale`
  並記日誌；改涵蓋檔案裡非涵蓋函式不標過期；刪掉涵蓋函式標過期；
  重跑通過後狀態回 `active`、雜湊與提交編號更新、`can_fail_demo` 四欄齊全；
  重跑失敗寫 `fail` 且維持 `stale`；白名單外的 `run_command` 拒絕執行；
  `retired` 列不被偵測復活。
- **10.5d**：引用 `active` 且通過的檢查交件通過；引用 `stale` 列被退、代碼正確；
  引用不存在編號被退；改涵蓋檔案沒引用被退；引用未示範能失敗的列被退且只回
  `verification.can_fail_missing`；改性質文字缺理由被退、缺批准被退、
  人批准後通過且批准鍵被刪、同一批准不能用第二次；性質改後狀態變 `stale`
  且示範清空；退場後引用被退、退場列不能改回 `active`。
- **10.5e**：三棒提示詞含驗證段落；無檢查列時段落不出現；其他棒次提示詞不含這一段。
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from fbf_engine import engine, mcp_server, store, workflow  # noqa: E402
from tests.test_fbf_engine import Harness  # noqa: E402

#: 引擎專案根目錄（測試要拿它當「被檢查的專案」的樣本）。
ENGINE_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

#: 人控制面的指令。
CLI = os.path.join(ENGINE_ROOT, "fbf.py")

#: **檢查程式**（10.5b 的指令形狀寫死）。
CHECK_SCRIPT = os.path.join(ENGINE_ROOT, "tools", "verify_work_state_machine.py")

#: 三條性質（10.5b 寫死）。
PROPERTIES = ("closed_terminal", "superseded_not_dispatchable", "one_open_task")

#: **提示詞裡驗證段落的標記**（10.5e）。
PROMPT_MARK = "## 驗證檢查"


def _run_check(*args: str, cwd: str = ENGINE_ROOT) -> subprocess.CompletedProcess:
    """**跑檢查程式**（用 `python3`——指令形狀寫死的那一個）。

    **跑的是 `cwd` 裡的那一份**——檢查程式匯入的是它自己所在專案的引擎碼，
    所以測「改壞專案裡的程式碼」時，跑的必須是專案裡那一份。
    """
    script = os.path.join(cwd, "tools", "verify_work_state_machine.py")
    return subprocess.run([sys.executable, script] + list(args),
                          cwd=cwd, capture_output=True, text=True, timeout=120)


class VerificationHarness(Harness):
    """**專案裡有引擎自己的程式碼**——這樣才會種下驗證檢查。

    **為什麼要複製一份**：`fbf_engine/workflow.py` 與 `fbf_engine/engine.py`
    要在**專案裡**（相對專案根目錄），雜湊與過期偵測才有意義；
    測試也要能「改壞受檢驗的程式碼」來驗證偵測確實會動。
    """

    def setUp(self):
        super().setUp()
        self._copy_engine_into_project()
        self.server = mcp_server.MCPServer(resident=False)
        self.addCleanup(self.server.close)

    def _copy_engine_into_project(self):
        shutil.copytree(os.path.join(ENGINE_ROOT, "fbf_engine"),
                        os.path.join(self.tmp, "fbf_engine"),
                        ignore=shutil.ignore_patterns("__pycache__"))
        os.makedirs(os.path.join(self.tmp, "tools"), exist_ok=True)
        shutil.copy(CHECK_SCRIPT,
                    os.path.join(self.tmp, "tools", "verify_work_state_machine.py"))
        # **把靜態檢查設定檔也複製進去**（2026-12-31 完整規劃 9.2b）：
        # 這個暫存專案裡有 `.py` 來源檔 → 它就是一個 Python 專案 →
        # 有了對應的設定檔就不必再派「建靜態檢查基礎」棒（既有設定檔不動它，
        # 只登記規則），而且**施工交件要報靜態檢查結果**（見 `build_payload`）。
        shutil.copy(os.path.join(ENGINE_ROOT, "pyproject.toml"),
                    os.path.join(self.tmp, "pyproject.toml"))

    def build_payload(self, **over):
        """**施工交件要附靜態檢查結果**（9.3 閘門 1：這個專案有對應設定檔 → 必填）。"""
        payload = super().build_payload(**over)
        payload.setdefault("lint_result", {
            "tool": "ruff", "command": "ruff check .", "violations": 0})
        return payload

    def verify_payload(self, **over):
        """**驗收交件也要附靜態檢查結果**（9.3 閘門 2：驗收者重跑同一指令）。"""
        payload = super().verify_payload(**over)
        payload.setdefault("lint_result", {
            "tool": "ruff", "command": "ruff check .", "violations": 0})
        return payload

    # ------------------------------------------------------------ 專案裡的檔案

    def _project_path(self, relative: str) -> str:
        return os.path.join(self.tmp, relative)

    def _patch_project_file(self, relative: str, old: str, new: str) -> None:
        """**改專案裡某個檔案的一行**（測試要能改壞受檢驗的程式碼）。"""
        path = self._project_path(relative)
        with open(path, "r", encoding="utf-8") as handle:
            text = handle.read()
        self.assertIn(old, text, "測試要改的字串不在 %s 裡" % relative)
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(text.replace(old, new, 1))

    def _delete_project_function(self, relative: str, name: str) -> None:
        """**把專案裡某個函式刪掉**（涵蓋函式不見了 → 雜湊對不上）。"""
        path = self._project_path(relative)
        with open(path, "r", encoding="utf-8") as handle:
            lines = handle.readlines()
        kept: list = []
        index = 0
        while index < len(lines):
            line = lines[index]
            if line.startswith("def %s(" % name):
                index += 1
                while index < len(lines) and not (
                        lines[index].startswith("def ")
                        or lines[index].startswith("class ")
                        or lines[index].startswith("#:")):
                    index += 1
                continue
            kept.append(line)
            index += 1
        with open(path, "w", encoding="utf-8") as handle:
            handle.writelines(kept)

    # ------------------------------------------------------------ 檢查列

    def _checks(self) -> list:
        return self.conn.execute(
            "SELECT * FROM verification_checks ORDER BY id").fetchall()

    def _check_ids(self) -> list:
        return [int(row["id"]) for row in self._checks()]

    def _activate_all(self) -> list:
        """**把三條檢查都跑過**（跑過才算通過 → 才可以被引用）。"""
        ids = self._check_ids()
        for check_id in ids:
            result = engine.run_verification_check(self.conn, self.tmp, check_id)
            self.assertTrue(result.get("ok"), "重跑失敗：%s" % result)
        return ids

    def _status(self, check_id: int) -> str:
        row = self.conn.execute(
            "SELECT status FROM verification_checks WHERE id = ?",
            (check_id,)).fetchone()
        return row["status"] if row else ""

    # ------------------------------------------------------------ 交件

    def _to_build(self) -> None:
        """**走到施工棒**（設計 → 驗收方式設計）。"""
        self.make_work()
        self.coordinator.tick()
        self.submit(workflow.DESIGN, self.design_payload(), "ses_thinker")
        self.submit(workflow.ACCEPTANCE_DESIGN, self.acceptance_payload(),
                    "ses_planner")

    def _build_payload_touching(self, path: str = "fbf_engine/workflow.py",
                                **over):
        """**施工交件裡宣告改動了受檢驗的檔案**。"""
        payload = self.build_payload()
        size, digest = store.file_fingerprint(self._project_path(path))
        payload["outputs"] = list(payload["outputs"]) + [
            {"path": path, "size": size, "sha256": digest}]
        payload.update(over)
        return payload

    def _latest_gaps(self) -> list:
        row = self.conn.execute(
            "SELECT gaps FROM submissions ORDER BY id DESC LIMIT 1").fetchone()
        return json.loads(row["gaps"] or "[]") if row else []

    def _dispatch_text(self, stage: str) -> str:
        """**某一棒收到的派工提示詞**。"""
        row = self.conn.execute(
            "SELECT o.payload FROM outbox o JOIN tasks t ON t.id = o.task_id"
            " WHERE t.stage = ? ORDER BY o.id DESC LIMIT 1", (stage,)).fetchone()
        return row["payload"] if row else ""


# ---------------------------------------------------------------- 10.5a

class TestTheTable(VerificationHarness):
    """**10.5a：驗證檢查表。**"""

    def test_the_table_has_every_column(self):
        """**欄位寫死，照抄不要增刪**——少一欄就讀不出來。"""
        columns = [row["name"] for row in self.conn.execute(
            "PRAGMA table_info(verification_checks)").fetchall()]
        for name in ("id", "property_text", "covered_files", "covered_hashes",
                     "scope_limit", "run_command", "synced_commit",
                     "can_fail_demo", "status", "last_run_at", "last_result"):
            self.assertIn(name, columns, "少了欄位：%s" % name)

    def test_the_status_index_exists(self):
        """**索引寫死**（查「有哪些還能引用」是常做的事）。"""
        indexes = [row["name"] for row in self.conn.execute(
            "PRAGMA index_list(verification_checks)").fetchall()]
        self.assertIn("idx_verification_checks_status", indexes)

    def test_an_old_database_opens_without_exploding(self):
        """**舊資料庫開得起來**——舊的專案不能因為多了這張表就爆。"""
        with store.tx(self.conn):
            self.conn.execute("DROP TABLE verification_checks")
        store.init_db(self.conn)
        columns = [row["name"] for row in self.conn.execute(
            "PRAGMA table_info(verification_checks)").fetchall()]
        self.assertIn("property_text", columns)


# ---------------------------------------------------------------- 10.5b

class TestSeeding(VerificationHarness):
    """**10.5b：種子與範圍。**"""

    def test_a_project_with_both_covered_files_gets_three_seeds(self):
        """**含兩個涵蓋檔案的專案 → 自動種三列，狀態是 `stale`。**"""
        self.coordinator.tick()
        rows = self._checks()
        self.assertEqual(len(rows), 3, "應該種三條性質")
        texts = [row["property_text"] for row in rows]
        self.assertEqual(texts, [
            "工單一旦結案，任何交件都不能再讓它轉移到其他狀態。",
            "已被取代的工單永遠不會被派工。",
            "同一張工單同時最多只有一棒開著。",
        ])
        for row in rows:
            self.assertEqual(row["status"], "stale", "種下不等於通過")
            self.assertIsNone(row["last_result"], "還沒跑過就不該有結果")
            self.assertEqual(row["scope_limit"], workflow.VERIFICATION_SCOPE_LIMIT)
            self.assertIn(row["run_command"], workflow.VERIFICATION_RUN_COMMANDS)

    def test_a_project_without_the_covered_files_gets_nothing(self):
        """**不含涵蓋檔案的專案不種**——不要在別人的專案塞引擎自己的檢查。"""
        shutil.rmtree(self._project_path("fbf_engine"))
        self.coordinator.tick()
        self.assertEqual(self._checks(), [])

    def test_repeated_ticks_do_not_seed_twice(self):
        """**重複 `tick` 不重複種**——已存在同性質文字的列就不種。"""
        self.coordinator.tick()
        self.coordinator.tick()
        self.coordinator.tick()
        self.assertEqual(len(self._checks()), 3)

    def test_covered_files_outside_the_whitelist_are_rejected(self):
        """**涵蓋範圍超出白名單 → 退件，代碼要對。**"""
        self.coordinator.tick()
        check_id = self._check_ids()[0]
        result = self.server._tool_verification_revise(
            self.coordinator, "ses_planner",
            {"check_id": check_id, "session_uuid": "",
             "covered_files": [{"path": "fbf_engine/store.py",
                                "functions": ["connect"]}]})
        self.assertFalse(result.get("ok"))
        self.assertEqual(result.get("code"),
                         workflow.GAP_VERIFICATION_SCOPE_EXCEEDED)

    def test_a_function_outside_the_whitelist_is_rejected(self):
        """**白名單外的函式也算超範圍**（同一個檔案裡的別的函式不行）。"""
        self.coordinator.tick()
        check_id = self._check_ids()[0]
        result = self.server._tool_verification_revise(
            self.coordinator, "ses_planner",
            {"check_id": check_id, "session_uuid": "",
             "covered_files": [{"path": "fbf_engine/workflow.py",
                                "functions": ["some_other_function"]}]})
        self.assertFalse(result.get("ok"))
        self.assertEqual(result.get("code"),
                         workflow.GAP_VERIFICATION_SCOPE_EXCEEDED)


class TestTheCheckProgram(VerificationHarness):
    """**10.5b：檢查程式。**"""

    def test_the_three_checks_pass(self):
        """**三條檢查程式正常模式結束碼為零。**"""
        for name in PROPERTIES:
            with self.subTest(check=name):
                result = _run_check("--check", name)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertIn("PASS", result.stdout)

    def test_the_three_can_fail_demos_fail_with_a_counterexample(self):
        """**能失敗示範：結束碼非零，而且要印出反例。**"""
        for name in PROPERTIES:
            with self.subTest(check=name):
                result = _run_check("--can-fail-demo", name)
                self.assertNotEqual(result.returncode, 0,
                                    "示範模式必須以非零結束")
                self.assertIn("COUNTEREXAMPLE", result.stdout)

    def test_a_broken_closed_transition_is_caught(self):
        """**故意把已結案的合法轉移改壞 → 檢查程式抓得到。**"""
        # **改專案裡的常數**（不是改引擎本體——測試要動的是「被檢查的那一份」）。
        self._patch_project_file(
            "fbf_engine/workflow.py",
            "    REWORK_BUILD: (VERIFY,),\n    CLOSED: (),",
            "    REWORK_BUILD: (VERIFY,),\n    CLOSED: (DESIGN,),")
        result = _run_check("--check", "closed_terminal", cwd=self.tmp)
        self.assertNotEqual(result.returncode, 0, "改壞了還說通過 → 檢查抓不到")
        self.assertIn("COUNTEREXAMPLE", result.stdout)

    def test_the_check_program_does_not_touch_any_file(self):
        """**示範模式只在記憶體裡弄壞**——不准改動任何檔案。"""
        def snapshot():
            found = {}
            for root, dirs, files in os.walk(self.tmp):
                dirs[:] = [d for d in dirs if d != "__pycache__"]
                for name in files:
                    path = os.path.join(root, name)
                    try:
                        found[path] = os.stat(path).st_mtime_ns
                    except OSError:
                        continue
            return found

        before = snapshot()
        _run_check("--can-fail-demo", "closed_terminal", cwd=self.tmp)
        self.assertEqual(before, snapshot(), "示範模式改到檔案了")


# ---------------------------------------------------------------- 10.5c

class TestStaleness(VerificationHarness):
    """**10.5c：同步偵測。**"""

    def test_changing_a_covered_function_marks_it_stale_and_journals(self):
        """**改了涵蓋函式的原始碼 → 標 `stale` 並記日誌。**"""
        self.coordinator.tick()
        check_id = self._check_ids()[0]
        self._activate_all()
        self.assertEqual(self._status(check_id), "active")

        self._patch_project_file(
            "fbf_engine/workflow.py",
            "    return to_state in targets",
            "    return to_state in targets  # 測試：改過了")

        changed = engine.refresh_verification_staleness(self.conn, self.tmp)
        self.assertIn(check_id, changed)
        self.assertEqual(self._status(check_id), "stale")
        row = self.conn.execute(
            "SELECT detail FROM journal WHERE op = 'verification.stale'"
            " AND target_id = ? ORDER BY seq DESC LIMIT 1",
            (str(check_id),)).fetchone()
        self.assertIsNotNone(row, "過期要記日誌")
        detail = json.loads(row["detail"])
        self.assertEqual(detail["check_id"], check_id)
        self.assertTrue(detail["changed_functions"],
                        "日誌要說明變了哪個函式")
        self.assertIn("fbf_engine/workflow.py:can_transition",
                      detail["changed_functions"])

    def test_changing_a_non_covered_function_does_not_mark_it_stale(self):
        """**改涵蓋檔案裡非涵蓋的函式 → 不標過期**（錨點要準）。"""
        self.coordinator.tick()
        check_id = self._check_ids()[0]
        self._activate_all()
        self._patch_project_file(
            "fbf_engine/workflow.py",
            '    return value.strip() if isinstance(value, str) else ""',
            '    return value.strip() if isinstance(value, str) else ""  # 測試')
        engine.refresh_verification_staleness(self.conn, self.tmp)
        self.assertEqual(self._status(check_id), "active",
                         "非涵蓋函式改了不該讓檢查過期")

    def test_deleting_a_covered_function_marks_it_stale(self):
        """**涵蓋函式不見了 → 標過期**（雜湊對不上）。"""
        self.coordinator.tick()
        check_id = self._check_ids()[0]
        self._activate_all()
        self._delete_project_function("fbf_engine/workflow.py", "can_transition")
        engine.refresh_verification_staleness(self.conn, self.tmp)
        self.assertEqual(self._status(check_id), "stale")

    def test_a_retired_check_is_not_revived(self):
        """**`retired` 的列不偵測、不復活。**"""
        self.coordinator.tick()
        check_id = self._check_ids()[0]
        self._activate_all()
        with store.tx(self.conn):
            self.conn.execute(
                "UPDATE verification_checks SET status = 'retired' WHERE id = ?",
                (check_id,))
        engine.refresh_verification_staleness(self.conn, self.tmp)
        self.assertEqual(self._status(check_id), "retired")

    def test_a_rerun_that_passes_activates_the_check(self):
        """**重跑通過 → 狀態回 `active`、雜湊更新、示範四欄齊全。**"""
        self.coordinator.tick()
        check_id = self._check_ids()[0]
        result = engine.run_verification_check(self.conn, self.tmp, check_id)
        self.assertTrue(result.get("ok"), result)
        row = self.conn.execute(
            "SELECT * FROM verification_checks WHERE id = ?",
            (check_id,)).fetchone()
        self.assertEqual(row["status"], "active")
        self.assertEqual(row["last_result"], "pass")
        self.assertTrue(row["last_run_at"], "重跑要記時間")
        self.assertIsInstance(row["synced_commit"], str)
        demo = json.loads(row["can_fail_demo"])
        for field in ("variant", "counterexample", "command", "observed_exit"):
            self.assertIn(field, demo, "示範缺欄：%s" % field)
        self.assertNotEqual(int(demo["observed_exit"]), 0, "示範結束碼必須非零")
        self.assertIn("--can-fail-demo", demo["command"])
        hashes = json.loads(row["covered_hashes"])
        self.assertIn("fbf_engine/workflow.py:can_transition", hashes)
        self.assertTrue(hashes["fbf_engine/workflow.py:can_transition"])

    def test_a_failing_rerun_writes_fail_and_keeps_it_stale(self):
        """**正常模式不過 → 寫 `fail`、維持 `stale`。**"""
        self.coordinator.tick()
        check_id = self._check_ids()[0]
        # **把受檢驗的程式碼改壞** → 檢查程式抓得到 → 正常模式結束碼非零。
        self._patch_project_file(
            "fbf_engine/workflow.py",
            "    REWORK_BUILD: (VERIFY,),\n    CLOSED: (),",
            "    REWORK_BUILD: (VERIFY,),\n    CLOSED: (DESIGN,),")
        result = engine.run_verification_check(self.conn, self.tmp, check_id)
        self.assertFalse(result.get("ok"))
        row = self.conn.execute(
            "SELECT * FROM verification_checks WHERE id = ?",
            (check_id,)).fetchone()
        self.assertEqual(row["last_result"], "fail")
        self.assertEqual(row["status"], "stale")

    def test_a_run_command_outside_the_whitelist_is_refused(self):
        """**白名單外的 `run_command` 拒絕執行**（不准用 shell 拼指令）。"""
        self.coordinator.tick()
        check_id = self._check_ids()[0]
        with store.tx(self.conn):
            self.conn.execute(
                "UPDATE verification_checks SET run_command = ? WHERE id = ?",
                ("rm -rf /", check_id))
        result = engine.run_verification_check(self.conn, self.tmp, check_id)
        self.assertFalse(result.get("ok"))
        self.assertEqual(result.get("code"), "verification.command_not_allowed")
        row = self.conn.execute(
            "SELECT * FROM verification_checks WHERE id = ?",
            (check_id,)).fetchone()
        self.assertEqual(row["last_result"], None, "拒絕執行不該算跑過")


# ---------------------------------------------------------------- 10.5d

class TestCitingChecks(VerificationHarness):
    """**10.5d：引用守衛。**"""

    def test_citing_an_active_passing_check_is_accepted(self):
        """**引用 `active` 且通過的檢查 → 交件通過。**"""
        self._to_build()
        ids = self._activate_all()
        payload = self._build_payload_touching(verification_refs=[ids[0]])
        self.submit(workflow.BUILD, payload, "ses_worker")
        self.assertEqual(self._latest_gaps(), [],
                         "引用了通過的檢查還被退 → 守衛太嚴")
        self.assertEqual(self.state(), workflow.VERIFY)

    def test_citing_a_stale_check_is_rejected(self):
        """**引用 `stale` 列 → 退件，代碼要對。**"""
        self._to_build()
        ids = self._activate_all()
        # **讓它變過期**（涵蓋的函式改了 → 雜湊對不上）。
        self._patch_project_file(
            "fbf_engine/workflow.py",
            "    return to_state in targets",
            "    return to_state in targets  # 測試：改過了")
        engine.refresh_verification_staleness(self.conn, self.tmp)
        self.assertEqual(self._status(ids[0]), "stale")
        payload = self._build_payload_touching(verification_refs=[ids[0]])
        self.submit(workflow.BUILD, payload, "ses_worker")
        self.assertIn(workflow.GAP_VERIFICATION_STALE_CITED, self._latest_gaps())

    def test_citing_a_missing_check_id_is_rejected(self):
        """**引用不存在的編號 → 退件。**"""
        self._to_build()
        payload = self._build_payload_touching(verification_refs=[9999])
        self.submit(workflow.BUILD, payload, "ses_worker")
        self.assertIn(workflow.GAP_VERIFICATION_STALE_CITED, self._latest_gaps())

    def test_changing_a_covered_file_without_citing_is_rejected(self):
        """**改了涵蓋檔案卻沒引用任何檢查 → 退件。**"""
        self._to_build()
        self._activate_all()
        self.submit(workflow.BUILD, self._build_payload_touching(), "ses_worker")
        self.assertIn(workflow.GAP_VERIFICATION_REF_MISSING, self._latest_gaps())

    def test_citing_a_check_without_a_can_fail_demo_is_rejected(self):
        """**引用還沒示範能失敗的列 → 退件，而且**只回**那一條。"""
        self._to_build()
        ids = self._check_ids()
        payload = self._build_payload_touching(verification_refs=[ids[0]])
        self.submit(workflow.BUILD, payload, "ses_worker")
        gaps = self._latest_gaps()
        self.assertIn(workflow.GAP_VERIFICATION_CAN_FAIL_MISSING, gaps)
        self.assertNotIn(workflow.GAP_VERIFICATION_STALE_CITED, gaps,
                         "兩條都中時只回能失敗示範那條")

    def test_a_retired_check_cannot_be_cited(self):
        """**退場後的列不准引用。**"""
        self._to_build()
        ids = self._activate_all()
        with store.tx(self.conn):
            self.conn.execute(
                "UPDATE verification_checks SET status = 'retired' WHERE id = ?",
                (ids[0],))
        payload = self._build_payload_touching(verification_refs=[ids[0]])
        self.submit(workflow.BUILD, payload, "ses_worker")
        self.assertIn(workflow.GAP_VERIFICATION_STALE_CITED, self._latest_gaps())


class TestRevisingProperties(VerificationHarness):
    """**10.5d：性質文字變更的批准流程。**"""

    def _revise(self, check_id: int, **args):
        payload = {"check_id": check_id, "session_uuid": ""}
        payload.update(args)
        return self.server._tool_verification_revise(
            self.coordinator, "ses_planner", payload)

    def test_changing_a_property_without_a_reason_is_rejected(self):
        """**改性質文字缺理由 → 退件。**"""
        self.coordinator.tick()
        check_id = self._check_ids()[0]
        result = self._revise(check_id, property_text="工單結案後還能再轉移。")
        self.assertFalse(result.get("ok"))
        self.assertEqual(result.get("code"),
                         workflow.GAP_VERIFICATION_PROPERTY_WEAKENED)

    def test_changing_a_property_without_approval_is_rejected(self):
        """**改性質文字缺人批准 → 退件。**"""
        self.coordinator.tick()
        check_id = self._check_ids()[0]
        result = self._revise(check_id, property_text="工單結案後還能再轉移。",
                              reason="想放寬")
        self.assertFalse(result.get("ok"))
        self.assertEqual(result.get("code"),
                         workflow.GAP_VERIFICATION_PROPERTY_WEAKENED)
        row = self.conn.execute(
            "SELECT property_text FROM verification_checks WHERE id = ?",
            (check_id,)).fetchone()
        self.assertNotEqual(row["property_text"], "工單結案後還能再轉移。")

    def test_a_human_approval_lets_it_through_and_the_key_is_deleted(self):
        """**人批准後通過，而且批准鍵用完就刪。**"""
        self.coordinator.tick()
        check_id = self._check_ids()[0]
        new_text = "工單結案後還能再轉移一次。"
        # **第一次提 → 退件（沒有批准）**，並記下代理提的是哪一句。
        rejected = self._revise(check_id, property_text=new_text, reason="想放寬")
        self.assertFalse(rejected.get("ok"))

        # **人批准**（走 CLI，跟門檻核准同一條路——代理拿不到）。
        proc = subprocess.run(
            [sys.executable, CLI, "verification", "approve-property",
             "--project", self.tmp, "--id", str(check_id),
             "--reason", "這條性質真的過不到，核准这一次"],
            capture_output=True, text=True, timeout=60)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)

        key = workflow.verification_approval_key(check_id, new_text)
        self.assertTrue(store.get_setting(self.conn, key),
                        "批准沒寫進 settings")

        # **再提一次 → 通過**。
        accepted = self._revise(check_id, property_text=new_text, reason="想放寬")
        self.assertTrue(accepted.get("ok"), accepted)
        row = self.conn.execute(
            "SELECT * FROM verification_checks WHERE id = ?",
            (check_id,)).fetchone()
        self.assertEqual(row["property_text"], new_text)
        self.assertEqual(row["status"], "stale", "改完性質要重跑")
        self.assertIsNone(row["can_fail_demo"], "改完性質示範要清空")
        self.assertEqual(store.get_setting(self.conn, key), "",
                         "批准鍵用完就要刪")

    def test_the_same_approval_cannot_be_used_twice(self):
        """**同一批准不能用第二次**（改一個字就要重新批准）。"""
        self.coordinator.tick()
        check_id = self._check_ids()[0]
        new_text = "工單結案後還能再轉移一次。"
        self._revise(check_id, property_text=new_text, reason="想放寬")
        proc = subprocess.run(
            [sys.executable, CLI, "verification", "approve-property",
             "--project", self.tmp, "--id", str(check_id),
             "--reason", "核准這一次"],
            capture_output=True, text=True, timeout=60)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertTrue(self._revise(check_id, property_text=new_text,
                                     reason="想放寬").get("ok"))
        # **把性質文字改回去**（模擬回到舊狀態）→ 同一個批准不能再用。
        with store.tx(self.conn):
            self.conn.execute(
                "UPDATE verification_checks SET property_text = ? WHERE id = ?",
                ("工單一旦結案，任何交件都不能再讓它轉移到其他狀態。", check_id))
        again = self._revise(check_id, property_text=new_text, reason="想放寬")
        self.assertFalse(again.get("ok"), "同一批准被用了第二次")
        self.assertEqual(again.get("code"),
                         workflow.GAP_VERIFICATION_PROPERTY_WEAKENED)

    def test_a_retired_check_cannot_be_brought_back(self):
        """**退場的列不准改回 `active`**（要恢復就種一列新的）。"""
        self.coordinator.tick()
        check_id = self._check_ids()[0]
        retired = self._revise(check_id, retire=True, reason="這條性質不再需要")
        self.assertTrue(retired.get("ok"), retired)
        self.assertEqual(self._status(check_id), "retired")
        # **不准改回來**。
        result = self._revise(check_id, property_text="換一句", reason="想改回來")
        self.assertFalse(result.get("ok"))
        self.assertEqual(result.get("code"), "verification.retired")
        # **也不准重跑把它變成 active**。
        rerun = engine.run_verification_check(self.conn, self.tmp, check_id)
        self.assertFalse(rerun.get("ok"))
        self.assertEqual(self._status(check_id), "retired")

    def test_retiring_needs_a_reason(self):
        """**退場要附理由**（放棄引用不等於放寬性質）。"""
        self.coordinator.tick()
        check_id = self._check_ids()[0]
        result = self._revise(check_id, retire=True)
        self.assertFalse(result.get("ok"))
        self.assertEqual(result.get("code"),
                         "verification.retire_reason_missing")
        self.assertEqual(self._status(check_id), "stale", "退場失敗不該改狀態")


# ---------------------------------------------------------------- 10.5e

class TestTheVerificationPrompt(VerificationHarness):
    """**10.5e：派工提示詞的驗證段落。**"""

    def test_the_three_stages_carry_the_section(self):
        """**施工、驗收、裁決三棒都帶驗證段落。**"""
        self._to_build()
        self.assertIn(PROMPT_MARK, self._dispatch_text(workflow.BUILD))
        self.submit(workflow.BUILD, self.build_payload(), "ses_worker")
        self.assertIn(PROMPT_MARK, self._dispatch_text(workflow.VERIFY))
        self.submit(workflow.VERIFY, self.verify_payload(), "ses_thinker")
        self.assertIn(PROMPT_MARK, self._dispatch_text(workflow.ADJUDICATE))

    def test_the_section_lists_the_properties(self):
        """**段落要逐列列出編號、性質、狀態、上次結果。**"""
        self._to_build()
        text = self._dispatch_text(workflow.BUILD)
        self.assertIn("工單一旦結案，任何交件都不能再讓它轉移到其他狀態。", text)
        self.assertIn("verification_refs", text)
        self.assertIn("fbflow_verification_run", text)
        self.assertIn("fbf.py verification approve-property", text)

    def test_other_stages_do_not_carry_the_section(self):
        """**其他棒次不插這一段**（範圍只到三棒）。"""
        self.make_work()
        self.coordinator.tick()
        self.assertNotIn(PROMPT_MARK, self._dispatch_text(workflow.DESIGN))

    def test_no_section_when_there_are_no_checks(self):
        """**沒有任何檢查列時整段不出現**（不要印空段落）。"""
        shutil.rmtree(self._project_path("fbf_engine"))
        self._to_build()
        self.assertNotIn(PROMPT_MARK, self._dispatch_text(workflow.BUILD))


if __name__ == "__main__":
    unittest.main()
