"""**10.3 規則與強制機制對照表**（2026-12-31 完整規劃 10.3a／10.3b／10.3c）。

**原則**：每條已落地的規則必須登記它靠什麼強制執行；
同型錯誤第二次出現，結案必須附強制升級，不准再寫一條文件了事。

**七組案例**（照規劃 10.3 末段的清單，不刪減）：
1. **建列與關係**——候選升級落地同步建列、靜態檢查只存代碼、文件級可建列、人指令有理由。
2. **計數**——缺口代碼形狀、型態原文形狀、兩邊不相加、差一字就是不同類別。
3. **第二次升級**——逐條退件代碼與通過條件。
4. **棘輪**——缺基準數被退、基準只能降、調高被退。
5. **豁免**——到期日與批准人齊全、到期進狀態警告、人改回生效警告消失。
6. **退場**——理由與批准人齊全、列保留、兩表一致、不一致進狀態警告。
7. **遷移**——舊資料庫開啟新表自動建、舊資料讀得出來。
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from fbf_engine import (dashboard, engine, mcp_server, platform,  # noqa: E402
                        project, prompts, store, workflow)
from tests.test_fbf_engine import HANDOFF, Harness  # noqa: E402

CLI = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "fbf.py")

#: **同一種錯誤型態**（逐字沿用——守衛只查逐字相同）。
PATTERN = "用零延遲定時器修畫面閃爍"

#: **缺口代碼形狀**（含小數點）。
GAP_CODE = "cleanup.missing"


class RuleHarness(Harness):
    """把**修錯誤工單**走到裁決棒，然後交結案件。"""

    def _new_bugfix(self, title="修錯誤"):
        return self.coordinator.create_work(title, "R-001", "把東西做出來",
                                            [{"name": "out.txt"}],
                                            work_kind=workflow.WORK_KIND_BUGFIX)

    def _free_worker_seat(self):
        """把**結案總清棒**收掉——它占著施工者的席位（7.5c 的派工閘）。

        有修錯誤工單就會派總清棒；總清棒開著 → 這張單的施工棒派不出去。
        測試裡先宣告跳過本輪總清，再把開著的總清棒收掉。
        """
        self.coordinator.skip_error_cleanup("測試：讓修錯誤工單走完流程")
        with store.tx(self.conn):
            self.conn.execute(
                "UPDATE tasks SET status = 'cancelled', updated_at = ?"
                " WHERE stage = ? AND status = 'open'",
                (store.now(), workflow.STAGE_ERROR_CLEANUP))

    def _to_adjudicate(self, work_id):
        self.coordinator.tick()
        for stage, payload, session in (
                (workflow.DESIGN, self.design_payload(), "ses_thinker"),
                (workflow.ACCEPTANCE_DESIGN, self.acceptance_payload(), "ses_planner"),
                (workflow.BUILD, self.build_payload(), "ses_worker"),
                (workflow.VERIFY, self.verify_payload(), "ses_thinker")):
            self._free_worker_seat()
            self.submit(stage, payload, session, work_id=work_id)

    def _report_cleanup(self, work_id, pattern=None):
        """交清除紀錄（7.5b）——**修錯誤工單結案前必須有**。"""
        result = self.coordinator.report_error_cleanup(
            "ses_worker", work_id, pattern or PATTERN,
            ["setTimeout(0)"], "全庫", 2, 1, 1,
            [{"location": "a.py:1", "verdict": "clean", "reason": "同一個錯誤"},
             {"location": "b.py:2", "verdict": "keep", "reason": "刻意延遲"}],
            None, "workflow.py:guard")
        self.assertTrue(result.get("ok"), result)
        return result

    def _seed_prior(self, count=1, pattern=None):
        """前幾次同型錯誤：**已結案**的工單 ＋ 它們的清除紀錄。

        計數只算已結案的紀錄（未結案工單的宣稱不算數）→ 這裡必須是 closed。
        """
        for index in range(count):
            work_id = "W-9%02d" % index
            with store.tx(self.conn):
                self.conn.execute(
                    "INSERT INTO works(id,title,requirement_id,state,work_kind,"
                    " created_at,updated_at)"
                    " VALUES(?,'前一次','R-001','closed','bugfix',?,?)",
                    (work_id, store.now(), store.now()))
                self.conn.execute(
                    "INSERT INTO error_cleanups(work_id,project_code,pattern,"
                    " search_terms,search_scope,found_count,cleaned_count,"
                    " kept_count,judgments,rule_location,residual_count,created_at)"
                    " VALUES(?,?,?,?,?,1,1,0,'[]','workflow.py:guard',0,?)",
                    (work_id, project.current_code(self.conn),
                     pattern or PATTERN, json.dumps(["x"]), "全庫", store.now()))

    def _close(self, work_id, **over):
        payload = {"action": "close", "close_reason": "驗收已通過", "handoff": HANDOFF}
        payload.update(over)
        return self.submit(workflow.ADJUDICATE, payload, "ses_planner",
                            work_id=work_id)

    def _gaps(self):
        row = self.conn.execute(
            "SELECT gaps FROM submissions ORDER BY id DESC LIMIT 1").fetchone()
        return json.loads(row["gaps"] or "[]")

    def _details(self):
        row = self.conn.execute(
            "SELECT details FROM rejection_log ORDER BY id DESC LIMIT 1").fetchone()
        return json.loads(row["details"] or "[]")

    def _rules(self):
        return [dict(row) for row in self.conn.execute(
            "SELECT * FROM rule_enforcement ORDER BY id").fetchall()]


class TestBuildRows(unittest.TestCase):
    """**10.3a 建列與關係**。"""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="fbf-rule-build-")
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.coordinator = engine.Coordinator(self.tmp)
        self.addCleanup(self.coordinator.close)
        self.conn = self.coordinator.conn

    def _add(self, **over):
        payload = {
            "rule_text": "不准用零延遲定時器修畫面閃爍",
            "error_class": PATTERN,
            "strength_level": "doc",
            "enforcer_kind": "doc",
            "enforcer_ref": "docs/rules.md:定時器",
            "reason": "測試建列",
        }
        payload.update(over)
        return self.coordinator.add_rule_enforcement(
            payload["rule_text"], payload["error_class"], payload["strength_level"],
            payload["enforcer_kind"], payload["enforcer_ref"],
            source_candidate_id=payload.get("source_candidate_id"),
            ratchet=payload.get("ratchet", 0),
            baseline_count=payload.get("baseline_count"),
            reason=payload["reason"])

    def test_候選升級落地同步建列且來源編號正確(self):
        """走候選升級落地的 → **來源候選編號要對**（本表指回去，不複製證據）。"""
        result = self._add(source_candidate_id=7, strength_level="test",
                           enforcer_kind="test", enforcer_ref="tests/test_x.py:test_y")
        self.assertTrue(result.get("ok"), result)
        row = self.conn.execute(
            "SELECT source_candidate_id, strength_level, enforcer_kind, status"
            " FROM rule_enforcement WHERE id = ?",
            (result["data"]["rule_id"],)).fetchone()
        self.assertEqual(7, int(row["source_candidate_id"]))
        self.assertEqual("test", row["strength_level"])
        self.assertEqual("test", row["enforcer_kind"])
        self.assertEqual("active", row["status"])

    def test_靜態檢查規則建列只存代碼不複製觸發次數(self):
        """靜態檢查本體在 `lint_rules`；本表只存**規則代碼**，不複製觸發次數。"""
        with store.tx(self.conn):
            self.conn.execute(
                "INSERT INTO lint_rules(id,project_code,rule_code,tool,"
                " error_message_fix,trigger_count,status,created_at)"
                " VALUES('LNT-001',?, 'LNT-001','ruff','改成 asyncio',5,'active',?)",
                (project.current_code(self.conn), store.now()))
        result = self._add(error_class="lint.lnt001", strength_level="type_lint",
                           enforcer_kind="lint", enforcer_ref="LNT-001")
        self.assertTrue(result.get("ok"), result)
        row = self.conn.execute(
            "SELECT * FROM rule_enforcement WHERE id = ?",
            (result["data"]["rule_id"],)).fetchone()
        self.assertEqual("lint", row["enforcer_kind"])
        self.assertEqual("LNT-001", row["enforcer_ref"])
        # **不複製觸發次數**：本表沒有那個欄位，觸發次數仍在 `lint_rules`。
        self.assertNotIn("trigger_count", row.keys())
        lint = self.conn.execute(
            "SELECT trigger_count FROM lint_rules WHERE id = 'LNT-001'").fetchone()
        self.assertEqual(5, int(lint["trigger_count"]))

    def test_文件級規則可建列(self):
        """**文件級也建列**——總帳要看得見哪些規則只有文件在撐。"""
        result = self._add(strength_level="doc", enforcer_kind="doc")
        self.assertTrue(result.get("ok"), result)
        row = self.conn.execute(
            "SELECT strength_level FROM rule_enforcement WHERE id = ?",
            (result["data"]["rule_id"],)).fetchone()
        self.assertEqual("doc", row["strength_level"])

    def test_人指令建列日誌有理由(self):
        """人用指令建列 → **理由記日誌**（人改了總帳，要查得到為什麼）。"""
        proc = subprocess.run(
            [sys.executable, CLI, "rule", "add", "--project", self.tmp,
             "--rule-text", "不准用零延遲定時器", "--error-class", PATTERN,
             "--strength-level", "doc", "--enforcer-kind", "doc",
             "--enforcer-ref", "docs/rules.md:定時器",
             "--reason", "人工判斷這條要先記著"],
            capture_output=True, text=True, encoding="utf-8", errors="replace")
        self.assertEqual(0, proc.returncode,
                         "人指令建列失敗：%s\n%s" % (proc.stdout, proc.stderr))
        conn = store.connect(self.tmp)
        self.addCleanup(conn.close)
        row = conn.execute(
            "SELECT detail FROM journal WHERE op = 'rule_enforcement.add'"
            " ORDER BY seq DESC LIMIT 1").fetchone()
        self.assertIsNotNone(row, "建列沒有記日誌")
        self.assertIn("人工判斷這條要先記著", row["detail"])


class TestCounting(unittest.TestCase):
    """**10.3b 計數**：兩邊分開算、不相加、逐字相同才算同一類。"""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="fbf-rule-count-")
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.conn = store.connect(self.tmp)
        self.addCleanup(self.conn.close)
        store.init_db(self.conn)
        with store.tx(self.conn):
            self.conn.execute(
                "INSERT INTO requirements(id,text,success_criterion,created_at)"
                " VALUES('R-001','做東西','做出來',?)", (store.now(),))

    def _closed_work(self, work_id):
        with store.tx(self.conn):
            self.conn.execute(
                "INSERT INTO works(id,title,requirement_id,state,work_kind,"
                " created_at,updated_at)"
                " VALUES(?,'前一次','R-001','closed','bugfix',?,?)",
                (work_id, store.now(), store.now()))

    def _rejection(self, target_id, gaps):
        with store.tx(self.conn):
            self.conn.execute(
                "INSERT INTO rejection_log(target_kind,target_id,stage,gaps,reason,"
                " created_at) VALUES('work',?,?,?,'',?)",
                (target_id, "adjudicate", json.dumps(gaps), store.now()))

    def _cleanup(self, work_id, pattern):
        with store.tx(self.conn):
            self.conn.execute(
                "INSERT INTO error_cleanups(work_id,project_code,pattern,search_terms,"
                " search_scope,found_count,cleaned_count,kept_count,judgments,"
                " rule_location,residual_count,created_at)"
                " VALUES(?,?,?,?,?,1,1,0,'[]','workflow.py:guard',0,?)",
                (work_id, project.current_code(self.conn), pattern,
                 json.dumps(["x"]), "全庫", store.now()))

    def test_缺口代碼形狀查退件筆數正確(self):
        """缺口代碼形狀 → 查 `rejection_log` 的退件筆數。"""
        self._closed_work("W-001")
        self._rejection("W-001", [GAP_CODE, "action.missing"])
        self._rejection("W-001", [GAP_CODE])
        self._rejection("W-001", ["other.code"])
        self.assertEqual(2, workflow.count_error_class(self.conn, GAP_CODE))

    def test_型態原文形狀查清除紀錄筆數正確(self):
        """型態原文形狀 → 查 `error_cleanups` 中 `pattern` 逐字相同的筆數。"""
        self._closed_work("W-001")
        self._cleanup("W-001", PATTERN)
        self._cleanup("W-001", PATTERN)
        self._cleanup("W-001", "別的型態")
        self.assertEqual(2, workflow.count_error_class(self.conn, PATTERN))

    def test_兩邊不相加(self):
        """**兩邊不相加**——同名各一筆，計數就是一。"""
        self._closed_work("W-001")
        self._rejection("W-001", ["shared.name"])
        self._cleanup("W-001", "shared.name")
        self.assertEqual(1, workflow.count_error_class(self.conn, "shared.name"))

    def test_型態原文差一字視為不同類別(self):
        """**逐字相同才算同一類**——差一字就是不同類別。"""
        self._closed_work("W-001")
        self._cleanup("W-001", PATTERN)
        self._cleanup("W-001", PATTERN + "。")
        self.assertEqual(1, workflow.count_error_class(self.conn, PATTERN))
        self.assertEqual(1, workflow.count_error_class(self.conn, PATTERN + "。"))

    def test_未結案工單的宣稱不算數(self):
        """**只算已結案的紀錄**——未結案工單的宣稱不算數（防灌水觸發）。"""
        with store.tx(self.conn):
            self.conn.execute(
                "INSERT INTO works(id,title,requirement_id,state,work_kind,"
                " created_at,updated_at)"
                " VALUES('W-002','還在跑','R-001','build','bugfix',?,?)",
                (store.now(), store.now()))
        self._cleanup("W-002", PATTERN)
        self.assertEqual(0, workflow.count_error_class(self.conn, PATTERN))


class TestSecondOccurrence(RuleHarness):
    """**10.3b 第二次出現必須附強制升級**。"""

    def _upgrade(self, **over):
        payload = {
            "error_class": PATTERN,
            "rule_text": "不准用零延遲定時器修畫面閃爍",
            "strength_level": "test",
            "enforcer_kind": "test",
            "enforcer_ref": "tests/test_timer.py:test_no_zero_delay",
        }
        payload.update(over)
        return {"enforcement_upgrade": payload}

    def test_第一次出現結案不附升級通過(self):
        """第一次不受這條守衛擋——照 7.5b 走就好。"""
        work_id = self._new_bugfix()
        self._to_adjudicate(work_id)
        self._report_cleanup(work_id)
        _, report = self._close(work_id)
        self.assertTrue(report["applied"], report)
        self.assertEqual([], self._rules())

    def test_第二次無生效列未附升級被退且說明含次數(self):
        """第二次沒附升級 → `rule.second_occurrence_no_upgrade`，說明要寫第幾次。"""
        self._seed_prior(count=1)
        work_id = self._new_bugfix()
        self._to_adjudicate(work_id)
        self._report_cleanup(work_id)
        _, report = self._close(work_id)
        self.assertTrue(report["rejected"], report)
        self.assertIn(workflow.GAP_RULE_SECOND_OCCURRENCE_NO_UPGRADE, self._gaps())
        details = json.dumps(self._details(), ensure_ascii=False)
        self.assertIn("第 2 次", details, "說明要寫明同型錯誤第幾次出現")

    def test_第二次附文件級升級被退(self):
        """**文件級不算升級**——第二次出現還寫文件就退。"""
        self._seed_prior(count=1)
        work_id = self._new_bugfix()
        self._to_adjudicate(work_id)
        self._report_cleanup(work_id)
        _, report = self._close(work_id, **self._upgrade(strength_level="doc",
                                                        enforcer_kind="doc",
                                                        enforcer_ref="docs/rules.md:定時器"))
        self.assertTrue(report["rejected"], report)
        self.assertIn(workflow.GAP_RULE_ENFORCEMENT_MISSING, self._gaps())

    def test_附測試級升級通過並建列(self):
        """附測試級升級 → 通過，而且**引擎落表建列**（status='active'）。"""
        self._seed_prior(count=1)
        work_id = self._new_bugfix()
        self._to_adjudicate(work_id)
        self._report_cleanup(work_id)
        _, report = self._close(work_id, **self._upgrade())
        self.assertTrue(report["applied"], report)
        rules = self._rules()
        self.assertEqual(1, len(rules))
        self.assertEqual(PATTERN, rules[0]["error_class"])
        self.assertEqual("test", rules[0]["strength_level"])
        self.assertEqual("test", rules[0]["enforcer_kind"])
        self.assertEqual("active", rules[0]["status"])
        self.assertIsNone(rules[0]["source_candidate_id"])

    def test_已有測試級第三次附測試級被退(self):
        """既有最高是測試級 → 這次必須再強一級，附測試級退件。"""
        self._seed_prior(count=2)
        self._seed_rule(strength_level="test", enforcer_kind="test")
        work_id = self._new_bugfix()
        self._to_adjudicate(work_id)
        self._report_cleanup(work_id)
        _, report = self._close(work_id, **self._upgrade())
        self.assertTrue(report["rejected"], report)
        self.assertIn(workflow.GAP_RULE_ENFORCEMENT_MISSING, self._gaps())

    def test_已有測試級第三次附靜態檢查級通過(self):
        """既有最高是測試級 → 附**靜態檢查級**（更強一級）通過並建列。"""
        self._seed_prior(count=2)
        self._seed_rule(strength_level="test", enforcer_kind="test")
        work_id = self._new_bugfix()
        self._to_adjudicate(work_id)
        self._report_cleanup(work_id)
        _, report = self._close(work_id, **self._upgrade(
            strength_level="type_lint", enforcer_kind="lint",
            enforcer_ref="LNT-001"))
        self.assertTrue(report["applied"], report)
        levels = [rule["strength_level"] for rule in self._rules()]
        self.assertEqual(["test", "type_lint"], levels)

    def test_已有架構級註明已達最強通過(self):
        """既有已是**架構級** → 免附升級（引擎查證屬實才放行）。"""
        self._seed_prior(count=2)
        self._seed_rule(strength_level="architecture", enforcer_kind="architecture")
        work_id = self._new_bugfix()
        self._to_adjudicate(work_id)
        self._report_cleanup(work_id)
        _, report = self._close(work_id, enforcement_max_reached=True)
        self.assertTrue(report["applied"], report)

    def test_謊稱已達最強被退(self):
        """**謊稱已達最強** → 引擎查證不屬實就退件。"""
        self._seed_prior(count=2)
        self._seed_rule(strength_level="test", enforcer_kind="test")
        work_id = self._new_bugfix()
        self._to_adjudicate(work_id)
        self._report_cleanup(work_id)
        _, report = self._close(work_id, enforcement_max_reached=True)
        self.assertTrue(report["rejected"], report)
        self.assertIn(workflow.GAP_RULE_SECOND_OCCURRENCE_NO_UPGRADE, self._gaps())

    def test_升級欄位缺一被退並指名(self):
        """欄位缺一 → `rule.enforcement_missing`，且**指名缺哪欄**。"""
        self._seed_prior(count=1)
        work_id = self._new_bugfix()
        self._to_adjudicate(work_id)
        self._report_cleanup(work_id)
        upgrade = self._upgrade()
        upgrade["enforcement_upgrade"].pop("enforcer_ref")
        _, report = self._close(work_id, **upgrade)
        self.assertTrue(report["rejected"], report)
        self.assertIn(workflow.GAP_RULE_ENFORCEMENT_MISSING, self._gaps())
        details = json.dumps(self._details(), ensure_ascii=False)
        self.assertIn("enforcer_ref", details)

    def _seed_rule(self, strength_level="test", enforcer_kind="test"):
        """在總帳裡種一條生效列（同一個錯誤類別）。"""
        with store.tx(self.conn):
            self.conn.execute(
                "INSERT INTO rule_enforcement(rule_text,error_class,strength_level,"
                " enforcer_kind,enforcer_ref,ratchet,baseline_count,status,created_at)"
                " VALUES('既有規則',?,?,?,?,0,NULL,'active',?)",
                (PATTERN, strength_level, enforcer_kind, "tests/test_x.py:test_y",
                 store.now()))


class TestRatchet(unittest.TestCase):
    """**10.3c 棘輪模式**：基準只降不升。"""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="fbf-rule-ratchet-")
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.coordinator = engine.Coordinator(self.tmp)
        self.addCleanup(self.coordinator.close)
        self.conn = self.coordinator.conn
        with store.tx(self.conn):
            self.conn.execute(
                "INSERT INTO requirements(id,text,success_criterion,created_at)"
                " VALUES('R-001','做東西','做出來',?)", (store.now(),))

    def _add(self, **over):
        payload = {"rule_text": "存量很大的規則（棘輪）", "error_class": PATTERN,
                   "strength_level": "type_lint", "enforcer_kind": "lint",
                   "enforcer_ref": "LNT-001", "ratchet": 1, "baseline_count": 3,
                   "reason": "測試"}
        payload.update(over)
        return self.coordinator.add_rule_enforcement(
            payload["rule_text"], payload["error_class"], payload["strength_level"],
            payload["enforcer_kind"], payload["enforcer_ref"],
            ratchet=payload["ratchet"], baseline_count=payload["baseline_count"],
            reason=payload["reason"])

    def _row(self, rule_id):
        return dict(self.conn.execute(
            "SELECT * FROM rule_enforcement WHERE id = ?", (rule_id,)).fetchone())

    def test_棘輪列缺基準數建列被退(self):
        """棘輪開著卻沒給基準數 → `rule.ratchet_baseline_missing`。"""
        result = self._add(baseline_count=None)
        self.assertFalse(result.get("ok"))
        self.assertEqual(workflow.GAP_RULE_RATCHET_BASELINE_MISSING, result["code"])
        count = self.conn.execute(
            "SELECT COUNT(*) AS n FROM rule_enforcement").fetchone()["n"]
        self.assertEqual(0, count, "退件了卻還是落表了")

    def test_違規數等於基準放行(self):
        """違規數**等於**基準 → 放行（棘輪不要求一次清完存量）。"""
        result = self._add()
        self.assertTrue(result.get("ok"), result)
        row = self._row(result["data"]["rule_id"])
        verdict = workflow.check_ratchet(self.conn, row, violations=3)
        self.assertTrue(verdict["ok"], verdict)
        self.assertEqual(3, verdict["violations"])

    def test_大於基準被擋(self):
        """違規數**大於**基準 → 擋（新增了違規）。"""
        result = self._add()
        row = self._row(result["data"]["rule_id"])
        verdict = workflow.check_ratchet(self.conn, row, violations=4)
        self.assertFalse(verdict["ok"], verdict)
        self.assertEqual(4, verdict["violations"])
        self.assertEqual(3, verdict["baseline"])

    def test_小於基準放行且結案總清後基準自動下降(self):
        """違規數低於基準 → 放行，而且**結案總清後基準自動降**。"""
        result = self._add(baseline_count=5)
        rule_id = result["data"]["rule_id"]
        row = self._row(rule_id)
        self.assertTrue(workflow.check_ratchet(self.conn, row, violations=2)["ok"])
        # **結案總清**（7.5c）走完 → 存量清完 → 基準跟著降。
        with store.tx(self.conn):
            self.conn.execute(
                "INSERT INTO works(id,title,requirement_id,state,work_kind,"
                " project_code,created_at,updated_at)"
                " VALUES('W-001','修錯誤','R-001','closed','bugfix',?,?,?)",
                (project.current_code(self.conn), store.now(), store.now()))
            self.conn.execute(
                "INSERT INTO tasks(id,work_id,issue_id,milestone_id,project_review_id,"
                " stage,assigned_session,assigned_role,status,created_at,updated_at)"
                " VALUES('T-900',NULL,NULL,NULL,NULL,?,?,?,'open',?,?)",
                (workflow.STAGE_ERROR_CLEANUP, "ses_worker", "WORKER",
                 store.now(), store.now()))
        result = self.coordinator.apply_error_cleanup(
            "T-900", 1, "ses_worker",
            [{"work_id": "W-001", "pattern": PATTERN, "search_terms": ["x"],
              "search_scope": "全庫", "found_count": 1, "cleaned_count": 1,
              "kept_count": 0,
              "judgments": [{"location": "a.py:1", "verdict": "clean", "reason": "r"}],
              "rule_location": "workflow.py:g", "residual_count": 0}],
            {"patterns": 1})
        self.assertTrue(result.get("ok"), result)
        after = self._row(rule_id)
        self.assertLess(int(after["baseline_count"]), 5, "基準沒有自動下降")

    def test_申請調高基準被退(self):
        """**任何人或代理都不准把基準調高** → `rule.ratchet_baseline_raise`。"""
        result = self._add(baseline_count=3)
        rule_id = result["data"]["rule_id"]
        denied = self.coordinator.set_rule_baseline(rule_id, 9, reason="想調高")
        self.assertFalse(denied.get("ok"))
        self.assertEqual(workflow.GAP_RULE_RATCHET_BASELINE_RAISE, denied["code"])
        self.assertEqual(3, int(self._row(rule_id)["baseline_count"]))
        # 往下調可以。
        allowed = self.coordinator.set_rule_baseline(rule_id, 2, reason="清掉了")
        self.assertTrue(allowed.get("ok"), allowed)
        self.assertEqual(2, int(self._row(rule_id)["baseline_count"]))


class TestWaiver(unittest.TestCase):
    """**10.3c 豁免**：必須有到期日與批准人；到期要進狀態警告。"""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="fbf-rule-waiver-")
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.coordinator = engine.Coordinator(self.tmp)
        self.addCleanup(self.coordinator.close)
        self.conn = self.coordinator.conn
        result = self.coordinator.add_rule_enforcement(
            "存量很大的規則", PATTERN, "type_lint", "lint", "LNT-001",
            ratchet=1, baseline_count=3, reason="測試")
        self.assertTrue(result.get("ok"), result)
        self.rule_id = result["data"]["rule_id"]

    def _row(self):
        return dict(self.conn.execute(
            "SELECT * FROM rule_enforcement WHERE id = ?", (self.rule_id,)).fetchone())

    def test_豁免缺到期日被退(self):
        """豁免**沒有到期日** → `rule.waiver_no_expiry`（無限期豁免等於刪規則）。"""
        result = self.coordinator.set_rule_status(
            self.rule_id, "waived", waiver_expires_at="", approved_by="維護者")
        self.assertFalse(result.get("ok"))
        self.assertEqual(workflow.GAP_RULE_WAIVER_NO_EXPIRY, result["code"])
        self.assertEqual("active", self._row()["status"])

    def test_豁免缺批准人被退(self):
        """豁免**沒有批准人** → `rule.waiver_no_approver`。"""
        result = self.coordinator.set_rule_status(
            self.rule_id, "waived", waiver_expires_at="2026-12-31",
            approved_by="")
        self.assertFalse(result.get("ok"))
        self.assertEqual(workflow.GAP_RULE_WAIVER_NO_APPROVER, result["code"])

    def test_豁免齊全通過(self):
        """到期日與批准人齊全 → 通過。"""
        result = self.coordinator.set_rule_status(
            self.rule_id, "waived", waiver_expires_at="2026-12-31",
            approved_by="維護者", reason="存量太大，先豁免")
        self.assertTrue(result.get("ok"), result)
        row = self._row()
        self.assertEqual("waived", row["status"])
        self.assertEqual("2026-12-31", row["waiver_expires_at"])
        self.assertEqual("維護者", row["approved_by"])

    def test_到期後狀態警告含該列且狀態不被引擎自動改(self):
        """**到期了要看得見**——逐筆列規則、錯誤類別、到期日、批准人。

        **引擎不自動改狀態**（續豁免／恢復／退場由人決定）。
        """
        self.coordinator.set_rule_status(
            self.rule_id, "waived", waiver_expires_at="2020-01-01",
            approved_by="維護者", reason="存量太大，先豁免")
        warnings = workflow.rule_status_warnings(self.conn)
        expired = warnings["expired_waivers"]
        self.assertEqual(1, len(expired))
        self.assertEqual(PATTERN, expired[0]["error_class"])
        self.assertEqual("2020-01-01", expired[0]["waiver_expires_at"])
        self.assertEqual("維護者", expired[0]["approved_by"])
        self.assertEqual("存量很大的規則", expired[0]["rule_text"])
        # **引擎不自動改狀態**。
        self.assertEqual("waived", self._row()["status"])

    def test_人改回生效後警告消失(self):
        """人用指令改回生效 → **警告消失**（警告不清除直到人改狀態）。"""
        self.coordinator.set_rule_status(
            self.rule_id, "waived", waiver_expires_at="2020-01-01",
            approved_by="維護者", reason="存量太大，先豁免")
        self.assertTrue(workflow.rule_status_warnings(self.conn)["expired_waivers"])
        result = self.coordinator.set_rule_status(
            self.rule_id, "active", reason="到期了，改回生效")
        self.assertTrue(result.get("ok"), result)
        self.assertEqual([], workflow.rule_status_warnings(self.conn)["expired_waivers"])
        self.assertEqual("active", self._row()["status"])

    def test_狀態查詢含豁免到期警告(self):
        """**狀態查詢要逐筆列**（規則、錯誤類別、到期日、批准人）。"""
        self.coordinator.set_rule_status(
            self.rule_id, "waived", waiver_expires_at="2020-01-01",
            approved_by="維護者", reason="存量太大，先豁免")
        server = mcp_server.MCPServer.__new__(mcp_server.MCPServer)
        result = server._tool_status(self.coordinator, "ses_planner", {})
        data = result.get("data") or result
        expired = data["rule_warnings"]["expired_waivers"]
        self.assertEqual(1, len(expired))
        for field in ("rule_text", "error_class", "waiver_expires_at", "approved_by"):
            self.assertIn(field, expired[0], field)

    def test_看板呈現同一段警告(self):
        """**看板同段呈現**——人從看板就看得到豁免到期。"""
        self.coordinator.set_rule_status(
            self.rule_id, "waived", waiver_expires_at="2020-01-01",
            approved_by="維護者", reason="存量太大，先豁免")
        state = dashboard.collect_state(self.conn)
        expired = state["rule_warnings"]["expired_waivers"]
        self.assertEqual(1, len(expired))
        self.assertEqual(PATTERN, expired[0]["error_class"])


class TestRetire(unittest.TestCase):
    """**10.3c 退場**：理由與批准人齊全；列保留不刪。"""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="fbf-rule-retire-")
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.coordinator = engine.Coordinator(self.tmp)
        self.addCleanup(self.coordinator.close)
        self.conn = self.coordinator.conn
        with store.tx(self.conn):
            self.conn.execute(
                "INSERT INTO requirements(id,text,success_criterion,created_at)"
                " VALUES('R-001','做東西','做出來',?)", (store.now(),))
        result = self.coordinator.add_rule_enforcement(
            "不准用零延遲定時器", PATTERN, "test", "test",
            "tests/test_x.py:test_y", reason="測試")
        self.assertTrue(result.get("ok"), result)
        self.rule_id = result["data"]["rule_id"]

    def _row(self):
        return dict(self.conn.execute(
            "SELECT * FROM rule_enforcement WHERE id = ?", (self.rule_id,)).fetchone())

    def test_退場缺理由被退(self):
        """退場**沒有理由** → `rule.retire_reason_missing`。"""
        result = self.coordinator.set_rule_status(
            self.rule_id, "retired", approved_by="維護者", retire_reason="")
        self.assertFalse(result.get("ok"))
        self.assertEqual(workflow.GAP_RULE_RETIRE_REASON_MISSING, result["code"])
        self.assertEqual("active", self._row()["status"])

    def test_退場缺批准人被退(self):
        """退場**沒有批准人** → `rule.retire_no_approver`。"""
        result = self.coordinator.set_rule_status(
            self.rule_id, "retired", approved_by="", retire_reason="出錯入口拿掉了")
        self.assertFalse(result.get("ok"))
        self.assertEqual(workflow.GAP_RULE_RETIRE_NO_APPROVER, result["code"])

    def test_齊全後狀態與退場時間正確且列保留(self):
        """退場 → **狀態改 retired、填退場時間，列保留**（不准刪列）。"""
        result = self.coordinator.set_rule_status(
            self.rule_id, "retired", approved_by="維護者",
            retire_reason="出錯入口已從 API 拿掉")
        self.assertTrue(result.get("ok"), result)
        row = self._row()
        self.assertEqual("retired", row["status"])
        self.assertTrue(row["retired_at"], "退場時間沒填")
        self.assertEqual("出錯入口已從 API 拿掉", row["retire_reason"])
        self.assertEqual("維護者", row["approved_by"])

    def test_靜態檢查規則退場兩表狀態一致(self):
        """退場靜態檢查規則 → **`lint_rules` 同步標退場**（兩邊一致）。"""
        with store.tx(self.conn):
            self.conn.execute(
                "INSERT INTO lint_rules(id,project_code,rule_code,tool,"
                " error_message_fix,trigger_count,status,created_at)"
                " VALUES('LNT-002',?, 'LNT-002','ruff','改掉',3,'active',?)",
                (project.current_code(self.conn), store.now()))
        result = self.coordinator.add_rule_enforcement(
            "靜態檢查規則", "lint.lnt002", "type_lint", "lint", "LNT-002",
            reason="測試")
        self.assertTrue(result.get("ok"), result)
        rule_id = result["data"]["rule_id"]
        retired = self.coordinator.set_rule_status(
            rule_id, "retired", approved_by="維護者", retire_reason="檢查工具移除")
        self.assertTrue(retired.get("ok"), retired)
        lint = self.conn.execute(
            "SELECT status FROM lint_rules WHERE id = 'LNT-002'").fetchone()
        self.assertEqual("retired", lint["status"])
        self.assertEqual([], workflow.rule_status_warnings(self.conn)["retire_mismatch"])

    def test_兩表狀態不一致進狀態警告(self):
        """**兩邊狀態不一致** → 進狀態警告（引擎在狀態組裝時交叉檢查）。"""
        with store.tx(self.conn):
            self.conn.execute(
                "INSERT INTO lint_rules(id,project_code,rule_code,tool,"
                " error_message_fix,trigger_count,status,created_at)"
                " VALUES('LNT-003',?, 'LNT-003','ruff','改掉',3,'active',?)",
                (project.current_code(self.conn), store.now()))
        result = self.coordinator.add_rule_enforcement(
            "靜態檢查規則", "lint.lnt003", "type_lint", "lint", "LNT-003",
            reason="測試")
        rule_id = result["data"]["rule_id"]
        self.coordinator.set_rule_status(
            rule_id, "retired", approved_by="維護者", retire_reason="檢查工具移除")
        # **人直接把 lint_rules 改回來**（設定檔與總帳不一致）。
        with store.tx(self.conn):
            self.conn.execute(
                "UPDATE lint_rules SET status = 'active' WHERE id = 'LNT-003'")
        mismatch = workflow.rule_status_warnings(self.conn)["retire_mismatch"]
        self.assertEqual(1, len(mismatch))
        self.assertEqual("LNT-003", mismatch[0]["enforcer_ref"])
        self.assertEqual("retired", mismatch[0]["rule_status"])
        self.assertEqual("active", mismatch[0]["lint_status"])

    def test_退場後同類別再犯第二次觸發升級且已退場列不算數(self):
        """**已退場的列不算數**——退場後同類別再犯，第二次照樣要附升級。"""
        self.coordinator.set_rule_status(
            self.rule_id, "retired", approved_by="維護者",
            retire_reason="出錯入口已從 API 拿掉")
        with store.tx(self.conn):
            self.conn.execute(
                "INSERT INTO works(id,title,requirement_id,state,work_kind,"
                " created_at,updated_at)"
                " VALUES('W-900','前一次','R-001','closed','bugfix',?,?)",
                (store.now(), store.now()))
            self.conn.execute(
                "INSERT INTO works(id,title,requirement_id,state,work_kind,"
                " created_at,updated_at)"
                " VALUES('W-901','前兩次','R-001','closed','bugfix',?,?)",
                (store.now(), store.now()))
            for work_id in ("W-900", "W-901"):
                self.conn.execute(
                    "INSERT INTO error_cleanups(work_id,project_code,pattern,"
                    " search_terms,search_scope,found_count,cleaned_count,"
                    " kept_count,judgments,rule_location,residual_count,created_at)"
                    " VALUES(?,?,?,?,?,1,1,0,'[]','workflow.py:guard',0,?)",
                    (work_id, project.current_code(self.conn), PATTERN,
                     json.dumps(["x"]), "全庫", store.now()))
        # **同一個錯誤類別的生效列**（退場的那筆不算）。
        active = self.coordinator.add_rule_enforcement(
            "不准用零延遲定時器", PATTERN, "test", "test",
            "tests/test_x.py:test_y", reason="測試")
        self.assertTrue(active.get("ok"), active)
        with store.tx(self.conn):
            self.conn.execute(
                "UPDATE rule_enforcement SET status = 'retired' WHERE id = ?",
                (active["data"]["rule_id"],))
        gaps, _details, _accepted = workflow.enforcement_upgrade_problem(
            self.conn, {"id": "W-001"}, {}, [PATTERN])
        self.assertIn(workflow.GAP_RULE_SECOND_OCCURRENCE_NO_UPGRADE, gaps)


class TestPromptSegments(unittest.TestCase):
    """**10.3b 的提示詞**：裁決段 ＋ 規則審查段。"""

    def test_裁決段有強制升級的固定文字(self):
        """**裁決段**要講清楚：查次數、第二次起必附升級、型態逐字沿用。"""
        contract = workflow.stage_contract(workflow.ADJUDICATE)
        text = platform.build_dispatch_text(
            {"id": "T", "stage": workflow.ADJUDICATE},
            {"id": "W-001", "version": 2}, contract, "PLANNER", "",
            method_notes=prompts.method_note(workflow.ADJUDICATE))
        self.assertIn("enforcement_upgrade", text)
        self.assertIn("第二次起必附", text)
        self.assertIn("型態逐字沿用", text)
        # **字數有硬上限**（裁決棒 1,600 字）——加了句子就要算。
        self.assertLess(len(text) + len(workflow.SESSION_IDLE_RULE), 1600)

    def test_規則審查段要求對照總帳且明示取代或並存(self):
        """**規則審查段**：對照總帳、取代或並存要說明、不准靜默重複建列。"""
        text = " ".join(prompts.RULE_REVIEW_NOTES)
        self.assertIn("rule_enforcement", text)
        self.assertIn("取代", text)
        self.assertIn("並存", text)

    def test_裁決提示詞帶本專案既有型態清單(self):
        """**提示詞帶既有 `pattern` 清單**——型態要逐字沿用。"""
        tmp = tempfile.mkdtemp(prefix="fbf-rule-prompt-")
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        conn = store.connect(tmp)
        self.addCleanup(conn.close)
        store.init_db(conn)
        with store.tx(conn):
            conn.execute(
                "INSERT INTO error_cleanups(work_id,project_code,pattern,search_terms,"
                " search_scope,found_count,cleaned_count,kept_count,judgments,"
                " rule_location,residual_count,created_at)"
                " VALUES('W-001',?,?,?,?,1,1,0,'[]','workflow.py:guard',0,?)",
                (project.current_code(conn), PATTERN, json.dumps(["x"]), "全庫",
                 store.now()))
        text = prompts.render_error_patterns(conn)
        self.assertIn(PATTERN, text)
        self.assertIn("逐字沿用", text)

    def test_型態清單有上限且超過註明總數(self):
        """**最多 50 條；超過註明總數**（比照 8.8b 工具清單的列法）。"""
        tmp = tempfile.mkdtemp(prefix="fbf-rule-prompt2-")
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        conn = store.connect(tmp)
        self.addCleanup(conn.close)
        store.init_db(conn)
        with store.tx(conn):
            for index in range(60):
                conn.execute(
                    "INSERT INTO error_cleanups(work_id,project_code,pattern,"
                    " search_terms,search_scope,found_count,cleaned_count,kept_count,"
                    " judgments,rule_location,residual_count,created_at)"
                    " VALUES('W-001',?,?,?,?,1,1,0,'[]','workflow.py:guard',0,?)",
                    (project.current_code(conn), "型態 %02d" % index,
                     json.dumps(["x"]), "全庫", store.now()))
        text = prompts.render_error_patterns(conn)
        self.assertIn("共 60 條", text)
        self.assertLessEqual(text.count("\n- "), 51)


class TestMigration(unittest.TestCase):
    """**遷移**：舊資料庫開啟新表自動建、舊資料讀得出來。"""

    def test_舊資料庫開啟新表自動建且舊資料讀得出來(self):
        old = tempfile.mkdtemp(prefix="fbf-rule-old-")
        self.addCleanup(shutil.rmtree, old, ignore_errors=True)
        old_conn = store.connect(old)
        old_conn.executescript(store.SCHEMA)
        # **假裝這是 10.3a 之前的資料庫**（還沒有總帳這張表）。
        old_conn.execute("DROP TABLE rule_enforcement")
        old_conn.execute(
            "INSERT INTO requirements(id,text,success_criterion,created_at)"
            " VALUES('R-1','舊','做出來',?)", (store.now(),))
        old_conn.execute(
            "INSERT INTO works(id,title,requirement_id,state,created_at,updated_at)"
            " VALUES('W-1','舊','R-1','closed',?,?)",
            (store.now(), store.now()))
        old_conn.commit()
        old_conn.close()

        fresh = store.connect(old)
        self.addCleanup(fresh.close)
        store.init_db(fresh)
        tables = [row["name"] for row in fresh.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()]
        self.assertIn("rule_enforcement", tables, "新表沒有自動建")
        # **舊資料讀得出來**。
        row = fresh.execute("SELECT title FROM works WHERE id = 'W-1'").fetchone()
        self.assertEqual("舊", row["title"])
        # **新列的預設值**（舊資料不受新規則回頭清算）。
        with store.tx(fresh):
            fresh.execute(
                "INSERT INTO rule_enforcement(rule_text,error_class,strength_level,"
                " enforcer_kind,enforcer_ref,created_at)"
                " VALUES('規則','型態','doc','doc','docs/x.md:1',?)", (store.now(),))
        row = fresh.execute(
            "SELECT status, ratchet, baseline_count, source_candidate_id"
            " FROM rule_enforcement").fetchone()
        self.assertEqual("active", row["status"])
        self.assertEqual(0, int(row["ratchet"]))
        self.assertIsNone(row["baseline_count"])
        self.assertIsNone(row["source_candidate_id"])


if __name__ == "__main__":
    unittest.main()
