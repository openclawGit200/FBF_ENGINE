"""**9.4 規則生長管線的登記與退場**（2027-01-01 完整規劃 §9.4）。

**病根**：靜態檢查規則也是會長大的東西——
長出來之後要**登記**（來歷、來源、錯誤訊息修法），
而且**會變成沒人用的規則**（程式改完了，禁令還在）→ 那時要能**退場**。

**本檔守六件事**：

1. **登記**（9.4 第 4 步）：把強制方式為靜態檢查的規則建進總帳 →
   `lint_rules` 也要有一列，帶**來源工單、來源候選、錯誤訊息修法**。
2. **觸發次數由引擎自己跑出來的違規清單累計**（不採信代理自報）。
3. **同一輪重複記錄不灌水**（冪等）：只加「比本輪先前紀錄多出來的部分」。
4. **連續 3 輪零觸發 → 退場候選**（進 `rule_candidates`，由規則審查棒判定、
   **人批准**後才動設定檔；引擎不自動刪規則）。
5. **其中一輪有觸發 → 不列退場候選**。
6. **輪次不足 3 輪 → 回空清單**（不准拿兩輪的資料下結論）。

**契約**：

- `workflow.record_lint_triggers(conn, project_code, violations)` → 累計觸發次數。
- `workflow.lint_trigger_counts(conn, project_code)` → 某一輪的觸發快照。
- `rule_pipeline.lint_rule_retirement_candidates(conn)` → 退場候選。
- `Coordinator.add_rule_enforcement(..., enforcer_kind="lint")` → 同時登記 `lint_rules`。
"""
from __future__ import annotations

import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from fbf_engine import project, rule_pipeline, store, workflow  # noqa: E402
from tests.test_fbf_engine import Harness  # noqa: E402

#: **退場門檻**（9.4 寫死）：連續 3 輪零觸發。
RETIREMENT_ROUNDS = 3

#: 一條靜態檢查規則代碼（ruff 的規則代碼形狀）。
RULE_CODE = "PERF401"


class LintRuleHarness(Harness):
    """共用沙盤：登記規則、記觸發、開輪次、看候選。"""

    def seed_lint_rule(self, rule_code=RULE_CODE, status="active",
                       trigger_count=0):
        """種一列 `lint_rules`（回傳規則編號）。"""
        now = store.now()
        with store.tx(self.conn):
            self.conn.execute(
                "INSERT INTO lint_rules(id, project_code, rule_code, tool,"
                " source_work_id, source_candidate_id, error_message_fix,"
                " trigger_count, status, created_at)"
                " VALUES (?,?,?,?,?,?,?,?,?,?)",
                (store.next_id(self.conn, "lint_rules", "LNT", 3),
                 project.current_code(self.conn), rule_code, "ruff", None, None,
                 "改用推導式", int(trigger_count), status, now))
            row = self.conn.execute(
                "SELECT id FROM lint_rules ORDER BY id DESC LIMIT 1").fetchone()
        return str(row["id"])

    def lint_row(self, rule_id):
        return self.conn.execute(
            "SELECT * FROM lint_rules WHERE id = ?", (rule_id,)).fetchone()

    def trigger(self, rule_code=RULE_CODE, count=1, project_code=""):
        """記一輪的違規（引擎跑出來的那種形狀）。"""
        code = project_code or project.current_code(self.conn)
        violations = [{"file": "a.py", "line": 1, "code": rule_code,
                       "message": "x"} for _ in range(count)]
        return workflow.record_lint_triggers(self.conn, code, violations)

    def new_round(self):
        """開一輪新的（`project_codes` 多一列）。"""
        return project.issue_code(self.conn, reason="測試：開新一輪")


class TestRegisterLintRule(LintRuleHarness):
    """**案例 1**：登記（9.4 第 4 步）。"""

    def test_靜態檢查規則也進登記表(self):
        """強制方式是靜態檢查 → `lint_rules` 有一列，帶來歷與修法。"""
        result = self.coordinator.add_rule_enforcement(
            "迴圈手動建清單", "PERF401", "type_lint", "lint", "PERF401",
            source_candidate_id=7, source_work_id="W-001",
            reason="測試：把這條規則登記進總帳")
        self.assertTrue(result.get("ok"), "建列失敗：%s" % result)
        row = self.conn.execute(
            "SELECT * FROM lint_rules WHERE rule_code = 'PERF401'").fetchone()
        self.assertIsNotNone(row, "靜態檢查規則沒進 `lint_rules` 登記表")
        self.assertEqual("W-001", row["source_work_id"], "來源工單要填")
        self.assertEqual(7, int(row["source_candidate_id"] or 0), "來源候選要填")
        self.assertTrue((row["error_message_fix"] or "").strip(),
                        "錯誤訊息修法必填")
        self.assertEqual("active", row["status"])

    def test_同一條規則重複登記不重複建列(self):
        """冪等：同一條 `rule_code` 只更新，不多開一列。"""
        for _ in range(2):
            self.coordinator.add_rule_enforcement(
                "迴圈手動建清單", "PERF401", "type_lint", "lint", "PERF401",
                reason="測試：重複登記")
        rows = self.conn.execute(
            "SELECT COUNT(*) AS n FROM lint_rules WHERE rule_code = 'PERF401'"
        ).fetchone()["n"]
        self.assertEqual(1, int(rows), "同一條規則被登記成兩列")


class TestTriggerCount(LintRuleHarness):
    """**案例 2、3**：觸發次數由引擎的違規清單累計，且同一輪不灌水。"""

    def test_觸發次數從違規清單累計(self):
        """引擎跑出來的違規 → `trigger_count` 增加。"""
        rule_id = self.seed_lint_rule()
        self.trigger(rule_code=RULE_CODE, count=2)
        self.assertEqual(2, int(self.lint_row(rule_id)["trigger_count"] or 0))

    def test_同一輪重複記錄不灌水(self):
        """同一輪再記一次 → 次數不變（只加差額）。"""
        rule_id = self.seed_lint_rule()
        self.trigger(rule_code=RULE_CODE, count=2)
        self.trigger(rule_code=RULE_CODE, count=2)
        self.assertEqual(2, int(self.lint_row(rule_id)["trigger_count"] or 0),
                         "同一輪重複記錄把觸發次數灌水了")

    def test_觸發快照能讀回來(self):
        """某一輪的觸發快照寫在設定表（不是只存在記憶體裡）。"""
        self.seed_lint_rule()
        self.trigger(rule_code=RULE_CODE, count=3)
        counts = workflow.lint_trigger_counts(
            self.conn, project.current_code(self.conn))
        self.assertEqual(3, int(counts.get(RULE_CODE) or 0))


class TestLintRuleRetirement(LintRuleHarness):
    """**案例 4、5、6**：退場候選。"""

    def test_連續三輪零觸發列為退場候選(self):
        """連續 3 輪沒有這條規則的違規 → 退場候選。"""
        self.seed_lint_rule()
        self.new_round()
        self.new_round()
        result = rule_pipeline.lint_rule_retirement_candidates(self.conn)
        codes = [item["rule_code"] for item in result.get("candidates") or []]
        self.assertIn(RULE_CODE, codes,
                      "連續 3 輪零觸發的規則要列為退場候選：%s" % result)
        # **退場候選進 `rule_candidates`**（由規則審查棒判定、人批准）。
        row = self.conn.execute(
            "SELECT source, status FROM rule_candidates"
            " WHERE statement LIKE ? ORDER BY id DESC LIMIT 1",
            ("%" + RULE_CODE + "%",)).fetchone()
        self.assertIsNotNone(row, "退場候選要進 `rule_candidates`")
        self.assertEqual("lint_rule", row["source"])
        self.assertEqual("candidate", row["status"])

    def test_其中一輪有觸發就不列退場候選(self):
        """中間那輪有觸發 → 不是「連續 3 輪零觸發」。"""
        self.seed_lint_rule()
        self.new_round()
        self.trigger(rule_code=RULE_CODE, count=1)
        self.new_round()
        result = rule_pipeline.lint_rule_retirement_candidates(self.conn)
        codes = [item["rule_code"] for item in result.get("candidates") or []]
        self.assertNotIn(RULE_CODE, codes,
                         "中間有觸發就不算連續零觸發：%s" % result)

    def test_輪次不足三輪回空清單(self):
        """只有兩輪 → 不下結論（回空清單並註明）。"""
        self.seed_lint_rule()
        self.new_round()
        result = rule_pipeline.lint_rule_retirement_candidates(self.conn)
        self.assertEqual([], result.get("candidates"))
        self.assertTrue(result.get("note"), "輪次不足要註明原因")

    def test_退場候選不自動刪規則(self):
        """**退場不是自動刪規則**——引擎只列候選，動設定檔要人批准。"""
        rule_id = self.seed_lint_rule()
        self.new_round()
        self.new_round()
        rule_pipeline.lint_rule_retirement_candidates(self.conn)
        row = self.lint_row(rule_id)
        self.assertEqual("active", row["status"], "引擎自動退場了")
        self.assertEqual(0, int(row["trigger_count"] or 0))


if __name__ == "__main__":
    unittest.main()
