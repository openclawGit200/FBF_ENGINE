"""**規則審查棒**（2027-01-01 完整規劃 §8.2a／§8.2b／§8.4a／§8.5c／§8.7a）。

**病根**：錯誤重複出現 → 自動變成候選（§8.1）→ 但**候選不會自己升級**。
中間那一棒（誰判定、判到哪一級、要不要人裁示）沒有人負責，
候選就會永遠躺在表裡，規則永遠長不出來。

**這個檔守 §14.6 的 8.2／8.2 強度階梯／8.7 五組案例**（照規格逐條寫，不刪減）：

- **8.2**：漏判被退；未達門檻判守衛被退；人裁示後通過；判否決附理由落表；
  判技能同步建技能改善列。
- **8.2 強度階梯**：選測試級缺架構與靜態檢查兩級理由被退並指名；
  理由齊全通過；靜態檢查級錯誤訊息無修法字樣被退、含「改用」通過；
  判技能填測試級被退；文件重犯候選在審查清單排最前。
- **8.7**：文件重犯累計 2 次判技能被退、判守衛通過；超過 3 輪未投遞經驗漏判被退。

**契約（本檔假設實作者照這份實作）**：

- 階段：`workflow.STAGE_RULE_REVIEW == "rule_review"`；派給規劃者。
- 引擎入口：`engine.Coordinator.apply_rule_review(task_id, expected_version,
  session_id, judgments)` → 回傳 `ok`／`code`／`gaps`／`message`。
- `judgments` 每筆以 `candidate_id` 指名候選，欄位：
  `verdict`（`guard`／`skill`／`reject`）、`strength_level`
  （`architecture`／`type_lint`／`test`／`doc`）、`weaker_reasons`
  （JSON 物件，鍵是級別名）、`error_message_fix`、`reject_reason`、
  `counterexample`、`confidence`、`category`。
- 缺口代碼**照字串比對**（不拿 Python 常數名比）：
  `rule.unjudged`、`rule.weaker_reason_missing`、`rule.error_message_no_fix`、
  `rule.strength_mismatch`、`rule.threshold_not_met`、`rule.doc_failed_twice`。
- MCP 工具：`fbflow_rule_review_complete`（工具表裡要註冊）。
- 提示詞：`prompts.render_rule_review_prompt(...)`（簽章不綁死）。
- 人裁示（§8.2b）：`fbf.py` 的**人**用指令把 `human_override` 設 1，
  `journal` 記 `rule.human_override` 含理由——**只有人能跑，不做代理工具**。
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import fbf  # noqa: E402
from fbf_engine import mcp_server, project, prompts, store, workflow  # noqa: E402
from tests.test_fbf_engine import Harness  # noqa: E402


#: **守衛代碼**（斷言字串，不斷言 Python 常數名）。
GAP_UNJUDGED = "rule.unjudged"
GAP_WEAKER_REASON_MISSING = "rule.weaker_reason_missing"
GAP_ERROR_MESSAGE_NO_FIX = "rule.error_message_no_fix"
GAP_STRENGTH_MISMATCH = "rule.strength_mismatch"
GAP_THRESHOLD_NOT_MET = "rule.threshold_not_met"
GAP_DOC_FAILED_TWICE = "rule.doc_failed_twice"

#: 規則審查棒是派給規劃者的。
SESSION = "ses_planner"

#: 強度階梯：從強到弱（`architecture` 最強，`doc` 最弱）。
STRENGTH_ARCHITECTURE = "architecture"
STRENGTH_TYPE_LINT = "type_lint"
STRENGTH_TEST = "test"
STRENGTH_DOC = "doc"

#: 某一級之上（更強）的級別——選較弱的一級就要逐級寫明理由。
STRONGER_THAN = {
    STRENGTH_ARCHITECTURE: (),
    STRENGTH_TYPE_LINT: (STRENGTH_ARCHITECTURE,),
    STRENGTH_TEST: (STRENGTH_ARCHITECTURE, STRENGTH_TYPE_LINT),
    STRENGTH_DOC: (STRENGTH_ARCHITECTURE, STRENGTH_TYPE_LINT, STRENGTH_TEST),
}

#: 級別名在訊息裡可能長哪樣（缺口代碼要**指名缺哪一級**）。
LEVEL_ALIASES = {
    STRENGTH_ARCHITECTURE: ("architecture", "架構"),
    STRENGTH_TYPE_LINT: ("type_lint", "型別", "靜態檢查"),
    STRENGTH_TEST: ("test", "測試"),
    STRENGTH_DOC: ("doc", "文件"),
}

#: 修法動詞（型別／靜態檢查級的錯誤訊息要含其中之一）。
FIX_VERBS = ("改用", "改成", "不要用")

#: **今天就存在**的 `fbf.py` 子指令動詞——人裁示是**新**指令，
#: 不會是這些之一（認錯指令就會跑到別的指令去）。
EXISTING_CLI_VERBS = frozenset({
    "add", "waive", "retire", "reactivate", "baseline", "list", "approve",
    "approve-property", "confirm", "interview", "status", "tick", "summary",
    "improvements", "improvement-status", "improvement-revise",
    "suggestion-status", "suggestion-revise", "rejections", "post-close",
    "instructions", "close", "reopen", "codes", "release", "resolve", "skip",
})


class RuleReviewHarness(Harness):
    """共用沙盤：種候選、開規則審查棒、交審查交件、看候選列。"""

    # ------------------------------------------------------------ 候選

    def seed_candidate(self, statement="缺口代碼 X 重複退件，應檢查契約說明或守衛",
                       occurrences=3, work_count=2, status="candidate",
                       human_override=0, recurrence_after_doc=0,
                       evidence_refs=None, source="rejection_agg"):
        """種一列 `rule_candidates`（回傳候選編號）。

        預設 `occurrences=3`／`work_count=2`＝8.2a 的升級門檻，
        測門檻的案例另外覆寫。
        """
        now = store.now()
        refs = json.dumps(evidence_refs if evidence_refs is not None else ["E1", "E2"],
                          ensure_ascii=False)
        with store.tx(self.conn):
            self.conn.execute(
                "INSERT INTO rule_candidates(source, statement, evidence_refs,"
                " occurrences, work_count, first_seen, last_seen, status,"
                " reject_reason, human_override, strength_level, weaker_reasons,"
                " error_message_fix, recurrence_after_doc, counterexample,"
                " confidence, category, created_at, updated_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, NULL, ?, NULL, '{}', NULL, ?,"
                " '', NULL, 'general', ?, ?)",
                (source, statement, refs, occurrences, work_count, now, now,
                 status, int(human_override), int(recurrence_after_doc), now, now))
            row = self.conn.execute(
                "SELECT id FROM rule_candidates ORDER BY id DESC LIMIT 1").fetchone()
        return int(row["id"])

    def candidate_row(self, candidate_id):
        return self.conn.execute(
            "SELECT * FROM rule_candidates WHERE id = ?", (candidate_id,)).fetchone()

    def status_of(self, candidate_id):
        row = self.candidate_row(candidate_id)
        return str(row["status"] or "") if row else ""

    # ------------------------------------------------------------ 審查交件

    def make_task(self, task_id="T-900"):
        """開一張規則審查棒（`stage='rule_review'`，派給規劃者）。"""
        with store.tx(self.conn):
            self.conn.execute(
                "INSERT INTO tasks(id, work_id, issue_id, milestone_id,"
                " project_review_id, stage, assigned_session, assigned_role,"
                " status, created_at, updated_at)"
                " VALUES (?, NULL, NULL, NULL, NULL, 'rule_review', ?, 'PLANNER',"
                " 'open', ?, ?)",
                (task_id, SESSION, store.now(), store.now()))
        return task_id

    def judgment(self, candidate_id, verdict="guard", strength_level=STRENGTH_ARCHITECTURE,
                 weaker_reasons=None, error_message_fix="", reject_reason="",
                 counterexample="會誤擋沒有舊路徑的專案", confidence=0.8,
                 category="general", conflicts=None):
        """**規則審查交件**的一筆判定。"""
        item = {
            "candidate_id": candidate_id,
            "verdict": verdict,
            "strength_level": strength_level,
            "weaker_reasons": weaker_reasons if weaker_reasons is not None else {},
            "error_message_fix": error_message_fix,
            "reject_reason": reject_reason,
            "counterexample": counterexample,
            "confidence": confidence,
            "category": category,
        }
        if conflicts is not None:
            item["conflicts"] = conflicts
        return item

    def reasons_for(self, strength_level):
        """某級別之上每一級的理由（理由齊全＝通過強度階梯）。"""
        return {level: "這個層級在本專案做不到（測試用理由）"
                for level in STRONGER_THAN[strength_level]}

    def review(self, judgments, task_id="T-900"):
        """交規則審查交件（引擎層入口）。"""
        self.make_task(task_id)
        method = getattr(self.coordinator, "apply_rule_review", None)
        self.assertIsNotNone(
            method, "引擎還沒有規則審查交件的方法（apply_rule_review）")
        return method(task_id, 1, SESSION, judgments)

    # ------------------------------------------------------------ 觀察

    def gap_strings(self, result):
        """這個回應裡出現的**缺口代碼字串**（照字串找，不看常數名）。"""
        found = set()
        code = result.get("code")
        if isinstance(code, str) and code:
            found.add(code)
        gaps = result.get("gaps")
        if isinstance(gaps, list):
            found.update(str(g) for g in gaps)
        return found

    def message_blob(self, result):
        """回應裡的人可讀文字（訊息＋細節）——用來查「指名哪一級」。"""
        blob = str(result.get("message") or "")
        try:
            blob += "\n" + json.dumps(result.get("details"), ensure_ascii=False,
                                      default=str)
        except (TypeError, ValueError):
            pass
        return blob

    def assert_gap(self, result, code):
        """斷言這個回應帶著指定的缺口代碼。

        **先看 `code`／`gaps`；那裡沒有才看訊息文字**——
        退件訊息通常會把缺口代碼寫在開頭，但契約上該看的是欄位。
        """
        self.assertFalse(result.get("ok"), "退件結果不該是成功：%s" % result)
        found = self.gap_strings(result)
        if code in found:
            return
        self.assertIn(code, self.message_blob(result),
                      "退件要帶缺口代碼 %s（實際：%s）" % (code, result))

    def assert_names_level(self, result, level):
        """斷言退件**指名缺哪一級**（級別名或其中文說法皆可）。"""
        blob = self.message_blob(result)
        for alias in LEVEL_ALIASES[level]:
            if alias in blob:
                return
        self.fail("退件要指名缺哪一級（%s）：%s" % (level, blob or "（沒有文字）"))

    def render_rule_review_prompt(self):
        """取得規則審查提示詞（**簽章不綁死**）。

        實作者的簽章可能是 `(conn, project_code)`／`(conn)`／`(候選清單)`／
        `()` 之一 → 依序試，拿到第一份有候選清單的文字。
        """
        fn = getattr(prompts, "render_rule_review_prompt", None)
        self.assertIsNotNone(fn, "prompts 還沒有 render_rule_review_prompt")
        code = project.current_code(self.conn)
        rows = self.conn.execute(
            "SELECT * FROM rule_candidates WHERE status = 'candidate' ORDER BY id"
        ).fetchall()
        attempts = (
            (self.conn, code),
            (self.conn,),
            (self.conn, code, [dict(row) for row in rows]),
            (self.conn, [dict(row) for row in rows]),
            (),
        )
        texts = []
        for args in attempts:
            try:
                text = fn(*args)
            except TypeError:
                continue
            if isinstance(text, str) and text.strip():
                texts.append(text)
                if any(str(row["statement"] or "") in text for row in rows):
                    return text
        if texts:
            return texts[0]
        self.fail("render_rule_review_prompt 叫不出結果（試過 %d 種簽章）"
                  % len(attempts))


class TestReviewBatonContract(RuleReviewHarness):
    """**契約面**：階段、工具、提示詞、缺口代碼三件套。"""

    def test_規則審查階段已定義(self):
        """`workflow.STAGE_RULE_REVIEW` 要存在且值是 `rule_review`。"""
        self.assertEqual(getattr(workflow, "STAGE_RULE_REVIEW", None), "rule_review",
                         "workflow 還沒有 STAGE_RULE_REVIEW = 'rule_review'")

    def test_mcp工具已註冊(self):
        """交件工具要註冊在工具表裡——沒有工具，規劃者回報不了。"""
        names = [tool["name"] for tool in mcp_server.TOOLS]
        self.assertIn("fbflow_rule_review_complete", names,
                      "沒有 fbflow_rule_review_complete 工具")

    def test_缺口代碼有說明文字(self):
        """缺口代碼三件套：說明文字要齊（`GAP_HINTS` 有非空說明）。"""
        for code in (GAP_UNJUDGED, GAP_WEAKER_REASON_MISSING,
                     GAP_ERROR_MESSAGE_NO_FIX, GAP_STRENGTH_MISMATCH,
                     GAP_THRESHOLD_NOT_MET, GAP_DOC_FAILED_TWICE):
            self.assertIn(code, workflow.GAP_HINTS,
                          "要在 GAP_HINTS 加上說明文字：%s" % code)
            self.assertTrue((workflow.GAP_HINTS.get(code) or "").strip(),
                            "說明文字不能是空的：%s" % code)


class TestUnjudgedCandidate(RuleReviewHarness):
    """**8.2**：漏判任一筆候選被退。"""

    def test_漏判任一筆候選被退(self):
        """兩筆候選只判一筆 → 退件 `rule.unjudged`。"""
        first = self.seed_candidate(statement="缺口代碼 A 重複退件，應檢查契約說明或守衛")
        second = self.seed_candidate(statement="缺口代碼 B 重複退件，應檢查契約說明或守衛")
        result = self.review([self.judgment(first)])
        self.assert_gap(result, GAP_UNJUDGED)
        self.assertEqual(self.status_of(second), "candidate",
                         "漏判的候選不該被升級")

    def test_全部判完就通過(self):
        """逐筆判完 → 通過。"""
        first = self.seed_candidate(statement="缺口代碼 A 重複退件，應檢查契約說明或守衛")
        second = self.seed_candidate(statement="缺口代碼 B 重複退件，應檢查契約說明或守衛")
        result = self.review([self.judgment(first), self.judgment(second)])
        self.assertTrue(result.get("ok"), "逐筆判完還被退：%s" % result)


class TestThresholdGate(RuleReviewHarness):
    """**8.2**：升級門檻（3 次且跨 2 單，或人裁示）。"""

    def test_未達門檻判守衛被退(self):
        """出現次數不足 3 → 判守衛被退 `rule.threshold_not_met`。"""
        candidate_id = self.seed_candidate(occurrences=2, work_count=2)
        result = self.review([self.judgment(candidate_id)])
        self.assert_gap(result, GAP_THRESHOLD_NOT_MET)

    def test_跨工單不足被退(self):
        """只在同一張單 → 判守衛被退 `rule.threshold_not_met`。"""
        candidate_id = self.seed_candidate(occurrences=3, work_count=1)
        result = self.review([self.judgment(candidate_id)])
        self.assert_gap(result, GAP_THRESHOLD_NOT_MET)

    def test_達到門檻判守衛通過(self):
        """3 次且跨 2 單 → 判守衛通過。"""
        candidate_id = self.seed_candidate(occurrences=3, work_count=2)
        result = self.review([self.judgment(candidate_id)])
        self.assertTrue(result.get("ok"), "達到門檻還被退：%s" % result)

    def test_人裁示後通過(self):
        """`human_override=1` → 不受門檻限制（§8.2b 的人裁示）。"""
        candidate_id = self.seed_candidate(occurrences=1, work_count=1,
                                           human_override=1)
        result = self.review([self.judgment(candidate_id)])
        self.assertTrue(result.get("ok"), "人裁示後還被退：%s" % result)


class TestRejectVerdict(RuleReviewHarness):
    """**8.2**：判否決附理由落表。"""

    def test_判否決附理由落表(self):
        """判否決（附理由）→ 通過，理由寫進 `reject_reason`，狀態改 `rejected`。"""
        candidate_id = self.seed_candidate()
        result = self.review([self.judgment(candidate_id, verdict="reject",
                                            reject_reason="單一事故，寫成規則會誤擋")])
        self.assertTrue(result.get("ok"), "判否決被退：%s" % result)
        self.assertEqual(self.status_of(candidate_id), "rejected",
                         "判否決的候選狀態要改 rejected")
        row = self.candidate_row(candidate_id)
        self.assertIn("單一事故", str(row["reject_reason"] or ""),
                      "否決理由要寫進 reject_reason（實際：%s）" % row["reject_reason"])


class TestSkillRoute(RuleReviewHarness):
    """**8.4a**：判技能同步建技能改善列。"""

    def test_判技能同步建技能改善列(self):
        """判技能 → 狀態 `promoted_skill`，且 `skill_improvements` 建一筆。"""
        candidate_id = self.seed_candidate(
            statement="標籤 X 的經驗反覆出現，應考慮程式化",
            evidence_refs=["E7", "E8"])
        result = self.review([self.judgment(
            candidate_id, verdict="skill", strength_level=STRENGTH_DOC,
            weaker_reasons=self.reasons_for(STRENGTH_DOC))])
        self.assertTrue(result.get("ok"), "判技能被退：%s" % result)
        self.assertEqual(self.status_of(candidate_id), "promoted_skill",
                         "判技能的候選狀態要改 promoted_skill")
        rows = self.conn.execute(
            "SELECT * FROM skill_improvements ORDER BY id DESC LIMIT 1").fetchall()
        self.assertEqual(len(rows), 1, "判技能要建一筆技能改善")
        row = rows[0]
        self.assertEqual(str(row["suggestion"] or ""),
                         "標籤 X 的經驗反覆出現，應考慮程式化",
                         "技能改善的建議用候選陳述")
        self.assertEqual(str(row["status"] or ""), "open",
                         "技能改善的狀態要是 open（走既有技能改善管線）")
        refs = json.loads(str(row["evidence_refs"] or "[]"))
        self.assertEqual([str(x) for x in refs], ["E7", "E8"],
                         "技能改善的證據要照抄候選的引用（實際：%s）"
                         % row["evidence_refs"])


class TestStrengthLadder(RuleReviewHarness):
    """**8.2 強度階梯**：選較弱的一級要逐級寫明理由。"""

    def test_選測試級缺兩級理由被退並指名(self):
        """選測試級但沒寫架構與型別兩級理由 → 退件 `rule.weaker_reason_missing`。"""
        candidate_id = self.seed_candidate()
        result = self.review([self.judgment(candidate_id, strength_level=STRENGTH_TEST,
                                            weaker_reasons={})])
        self.assert_gap(result, GAP_WEAKER_REASON_MISSING)
        self.assert_names_level(result, STRENGTH_ARCHITECTURE)
        self.assert_names_level(result, STRENGTH_TYPE_LINT)

    def test_理由齊全通過(self):
        """兩級理由都寫了 → 通過。"""
        candidate_id = self.seed_candidate()
        result = self.review([self.judgment(
            candidate_id, strength_level=STRENGTH_TEST,
            weaker_reasons=self.reasons_for(STRENGTH_TEST))])
        self.assertTrue(result.get("ok"), "理由齊全還被退：%s" % result)

    def test_型別檢查級缺修法被退(self):
        """型別／靜態檢查級的錯誤訊息沒有修法字樣 → 退件 `rule.error_message_no_fix`。"""
        candidate_id = self.seed_candidate()
        result = self.review([self.judgment(
            candidate_id, strength_level=STRENGTH_TYPE_LINT,
            weaker_reasons=self.reasons_for(STRENGTH_TYPE_LINT),
            error_message_fix="這個值不合法")])
        self.assert_gap(result, GAP_ERROR_MESSAGE_NO_FIX)

    def test_型別檢查級含改用通過(self):
        """錯誤訊息寫明修法（含「改用」）→ 通過。"""
        candidate_id = self.seed_candidate()
        result = self.review([self.judgment(
            candidate_id, strength_level=STRENGTH_TYPE_LINT,
            weaker_reasons=self.reasons_for(STRENGTH_TYPE_LINT),
            error_message_fix="這裡要改用 pathlib.Path")])
        self.assertTrue(result.get("ok"), "有寫修法還被退：%s" % result)

    def test_判技能填測試級被退(self):
        """判技能但填測試級 → 退件 `rule.strength_mismatch`。"""
        candidate_id = self.seed_candidate()
        result = self.review([self.judgment(
            candidate_id, verdict="skill", strength_level=STRENGTH_TEST,
            weaker_reasons=self.reasons_for(STRENGTH_TEST))])
        self.assert_gap(result, GAP_STRENGTH_MISMATCH)

    def test_判技能填文件級通過(self):
        """判技能填文件級（判斷題本來就落在文件級）→ 通過。"""
        candidate_id = self.seed_candidate()
        result = self.review([self.judgment(
            candidate_id, verdict="skill", strength_level=STRENGTH_DOC,
            weaker_reasons=self.reasons_for(STRENGTH_DOC))])
        self.assertTrue(result.get("ok"), "判技能填文件級還被退：%s" % result)


class TestReviewOrdering(RuleReviewHarness):
    """**8.2 優先序**：文件重犯的候選排最前。"""

    def test_文件重犯候選在審查清單排最前(self):
        """`recurrence_after_doc > 0` 的候選 → 排在審查清單最前面。

        **對照組故意更會排**：另一筆的 `occurrences` 更大、陳述排在字典序後面
        → 只按 `occurrences` 排或只按陳述排序都不會得到這個順序。
        """
        recurring = self.seed_candidate(
            statement="AAA 缺口代碼重複退件，應檢查契約說明或守衛",
            occurrences=3, work_count=2, recurrence_after_doc=2)
        plain = self.seed_candidate(
            statement="ZZZ 缺口代碼重複退件，應檢查契約說明或守衛",
            occurrences=9, work_count=2, recurrence_after_doc=0)
        text = self.render_rule_review_prompt()
        recurring_text = str(self.candidate_row(recurring)["statement"] or "")
        plain_text = str(self.candidate_row(plain)["statement"] or "")
        self.assertIn(recurring_text, text, "審查清單要列出候選（實際：%s）" % text)
        self.assertIn(plain_text, text, "審查清單要列出候選（實際：%s）" % text)
        self.assertLess(text.index(recurring_text), text.index(plain_text),
                        "文件重犯的候選要排最前（實際：%s）" % text)


class TestDocRecurrence(RuleReviewHarness):
    """**8.7a**：筆記重犯升級（文件級失效兩次）。"""

    def test_文件重犯兩次判技能被退(self):
        """`recurrence_after_doc >= 2` → 判技能被退 `rule.doc_failed_twice`。"""
        candidate_id = self.seed_candidate(recurrence_after_doc=2)
        result = self.review([self.judgment(
            candidate_id, verdict="skill", strength_level=STRENGTH_DOC,
            weaker_reasons=self.reasons_for(STRENGTH_DOC))])
        self.assert_gap(result, GAP_DOC_FAILED_TWICE)

    def test_文件重犯兩次判守衛通過(self):
        """同一筆候選改判守衛 → 通過（往上走一級就准）。"""
        candidate_id = self.seed_candidate(recurrence_after_doc=2)
        result = self.review([self.judgment(candidate_id)])
        self.assertTrue(result.get("ok"), "文件重犯判守衛還被退：%s" % result)


class TestUndeliveredExperience(RuleReviewHarness):
    """**8.7a**：超過 3 輪未投遞的經驗也要逐筆判定。"""

    def test_超過三輪未投遞經驗漏判被退(self):
        """建立很久又沒投遞過的經驗 → 漏判要退件 `rule.unjudged`（指名經驗編號）。"""
        note_id = self.seed_stale_note()
        candidate_id = self.seed_candidate()
        result = self.review([self.judgment(candidate_id)])
        self.assert_gap(result, GAP_UNJUDGED)
        blob = self.message_blob(result)
        self.assertIn(str(note_id), blob,
                      "退件要指名經驗編號（實際：%s）" % blob)

    def seed_stale_note(self):
        """種一條「建立超過 3 輪、且本輪沒投遞過」的經驗（回傳經驗編號）。

        **時間不真的過去**：直接寫死日期字串，並在 `project_codes` 補三輪
        過去的輪次（那一輪之後到現在＝超過 3 輪）。
        """
        old = "2026-01-05T09:00:00"
        code = project.current_code(self.conn)
        with store.tx(self.conn):
            for seq in (1, 2, 3):
                self.conn.execute(
                    "INSERT OR IGNORE INTO project_codes(code, seq, state, reason,"
                    " created_at, closed_at) VALUES (?, ?, 'closed', '測試用的過去輪次',"
                    " ?, ?)",
                    ("PRJ-PAST%02d" % seq, seq, old, old))
            work_id = self.make_work()
            cursor = self.conn.execute(
                "INSERT INTO work_instructions(work_id, tags, problem, solution,"
                " created_at) VALUES (?, ?, ?, ?, ?)",
                (work_id, json.dumps(["stale-note"], ensure_ascii=False),
                 "很久以前踩過、之後沒人再遇到", "當時怎麼解的", old))
            note_id = int(cursor.lastrowid)
        self.assertTrue(code)
        return note_id


class TestHumanOverrideCommand(RuleReviewHarness):
    """**8.2b**：人裁示入口（`fbf.py` 的人用指令）。"""

    def test_人裁示指令設human_override並留日誌(self):
        """人跑的那條指令 → `human_override=1`，`journal` 記 `rule.human_override`。"""
        candidate_id = self.seed_candidate(occurrences=1, work_count=1)
        reason = "這條錯誤重複發生，人裁示要升級"
        argv = self.human_override_argv(candidate_id, reason)
        cli = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                           "fbf.py")
        env = dict(os.environ, FBF_PROJECT_ROOT=self.tmp)
        out = subprocess.run([sys.executable, cli] + argv,
                             capture_output=True, text=True, env=env, cwd=self.tmp)
        self.assertEqual(out.returncode, 0,
                         "人裁示指令跑不動：%s%s" % (out.stdout, out.stderr))
        row = self.candidate_row(candidate_id)
        self.assertEqual(int(row["human_override"] or 0), 1,
                         "人裁示要把 human_override 設 1（實際：%s）"
                         % row["human_override"])
        entries = self.conn.execute(
            "SELECT * FROM journal WHERE op = 'rule.human_override'").fetchall()
        self.assertTrue(entries, "人裁示要記 journal（op=rule.human_override）")
        blob = json.dumps([dict(entry) for entry in entries], ensure_ascii=False,
                          default=str)
        self.assertIn(reason, blob,
                      "人裁示的日誌要含理由（實際：%s）" % blob)

    def human_override_argv(self, candidate_id, reason):
        """找出「人裁示候選升級」那條指令並組出呼叫參數。

        **不綁死指令名**——在 `fbf.py` 的指令樹裡找名字或說明提到
        候選升級／override 的那一條，再依它自己的參數定義組 argv：
        候選編號給有「id／候選」味道的參數，理由給有「reason／理由」味道的參數，
        其他**必填**欄位給一個測試用的值。
        """
        found = self.find_human_override_command()
        self.assertIsNotNone(
            found, "fbf.py 還沒有人裁示候選升級的指令（只有人能跑的那種）")
        path, sub = found
        argv = ["--project", self.tmp] + list(path)
        for action in sub._actions:
            if isinstance(action, argparse._SubParsersAction):
                continue
            if not action.option_strings:
                # 位置參數：候選編號（或理由）。
                value = str(candidate_id) if self._looks_like_id(action) else reason
                argv.append(value)
                continue
            option = action.option_strings[0]
            if option in ("-h", "--help"):
                continue
            if self._looks_like_id(action):
                argv.extend([option, str(candidate_id)])
            elif self._looks_like_reason(action):
                argv.extend([option, reason])
            elif action.required:
                argv.extend([option, self._fallback_value(action)])
        return argv

    @staticmethod
    def _fallback_value(action):
        """必填但看不出是什麼的參數 → 給一個測試用的值。"""
        kind = getattr(action, "type", None)
        if kind is int:
            return "1"
        return "測試用的值"

    @staticmethod
    def _looks_like_id(action):
        text = "%s %s" % (action.dest or "", " ".join(action.option_strings))
        return "id" in text.lower() or "候選" in text or "candidate" in text.lower()

    @staticmethod
    def _looks_like_reason(action):
        text = "%s %s" % (action.dest or "", " ".join(action.option_strings))
        return "reason" in text.lower() or "理由" in text

    def find_human_override_command(self):
        """在 `fbf.py` 的指令樹裡找「人裁示候選升級」那條指令。

        回傳 `(指令路徑, 子指令的 parser)`；找不到回 `None`。

        **不綁死指令名**——但也不能亂認：
        - **先認「路徑裡」就提到候選／override／升級的那條**（最準）；
        - 路徑沒提到、只有說明文字提到，才當備援（而且要排除
          **今天就存在**的那些指令——人裁示是**新**指令，不會是舊的）。
        """
        parser = fbf.build_parser()
        commands = []

        def collect(sub, path):
            for action in sub._actions:
                if not isinstance(action, argparse._SubParsersAction):
                    continue
                for name, child in action.choices.items():
                    if any(isinstance(a, argparse._SubParsersAction)
                           for a in child._actions):
                        collect(child, path + [name])
                    else:
                        commands.append((path + [name], child))

        collect(parser, [])
        keywords = ("override", "候選", "candidate", "升級", "promote", "人裁")
        for path, sub in commands:
            if path[-1] in EXISTING_CLI_VERBS:
                continue
            text = " ".join(path).lower()
            if not any(word.lower() in text for word in keywords):
                continue
            if not any(self._looks_like_id(a) for a in sub._actions):
                continue
            return path, sub
        return None


class TestRuleReviewMcpTool(RuleReviewHarness):
    """**MCP 面**：交件工具的回應外殼要帶缺口代碼（§8.2a）。"""

    def test_工具帶缺口代碼回來(self):
        """漏判 → 工具回 `{"ok": false, "code": "rule.unjudged", ...}`。"""
        server = mcp_server.MCPServer(resident=False)
        self.addCleanup(server.close)
        old_root = os.environ.get(mcp_server.ENV_PROJECT_ROOT)
        os.environ[mcp_server.ENV_PROJECT_ROOT] = self.tmp
        self.addCleanup(self._restore_env, old_root)
        coordinator = server.coordinator_for(self.tmp)
        self.assertIsNotNone(coordinator, "MCP 伺服器連不上這個專案")

        tool = next((entry for entry in mcp_server.TOOLS
                     if entry["name"] == "fbflow_rule_review_complete"), None)
        self.assertIsNotNone(tool, "沒有 fbflow_rule_review_complete 工具")

        # **兩筆候選，只判第一筆** → 第二筆漏判 → 工具要退回缺口代碼。
        conn = coordinator.conn
        now = store.now()
        with store.tx(conn):
            ids = []
            for text in ("缺口代碼 MCP A 重複退件，應檢查契約說明或守衛",
                         "缺口代碼 MCP B 重複退件，應檢查契約說明或守衛"):
                cursor = conn.execute(
                    "INSERT INTO rule_candidates(source, statement, evidence_refs,"
                    " occurrences, work_count, first_seen, last_seen, status,"
                    " reject_reason, human_override, strength_level, weaker_reasons,"
                    " error_message_fix, recurrence_after_doc, counterexample,"
                    " confidence, category, created_at, updated_at)"
                    " VALUES ('rejection_agg', ?, '[\"E1\",\"E2\"]', 3, 2, ?, ?,"
                    " 'candidate', NULL, 0, NULL, '{}', NULL, 0, '', NULL,"
                    " 'general', ?, ?)",
                    (text, now, now, now, now))
                ids.append(int(cursor.lastrowid))
            conn.execute(
                "INSERT INTO tasks(id, work_id, issue_id, milestone_id,"
                " project_review_id, stage, assigned_session, assigned_role,"
                " status, created_at, updated_at)"
                " VALUES ('T-901', NULL, NULL, NULL, NULL, 'rule_review', ?,"
                " 'PLANNER', 'open', ?, ?)",
                (SESSION, now, now))

        args = self._tool_args(tool, conn, [self.judgment(
            ids[0], verdict="reject", reject_reason="單一事故，升成守衛會誤擋")])
        result = server.call_tool(
            "fbflow_rule_review_complete", args,
            {"_meta": {mcp_server.META_SESSION_KEY: SESSION}})
        self.assertFalse(result.get("ok"), "漏判的工具回應不該是成功：%s" % result)
        blob = json.dumps(result, ensure_ascii=False, default=str)
        self.assertIn(GAP_UNJUDGED, blob,
                      "工具回應要帶缺口代碼 %s（實際：%s）" % (GAP_UNJUDGED, blob))

    def _tool_args(self, tool, conn, judgments):
        """依**工具自己的 schema** 組參數——**不猜參數名**。

        - `task_id` → 審查棒編號；`expected_version` → 1；
          `session_uuid` → 現簽的 UUID；`project_code` → 目前專案碼；
        - 判定清單（陣列）→ 那一筆判定；
        - 其他**必填**欄位 → 一個不空的測試值。
        """
        properties = tool.get("inputSchema", {}).get("properties", {})
        required = set(tool.get("required", []))
        arrays = [name for name, spec in properties.items()
                  if spec.get("type") == "array"]
        self.assertTrue(arrays, "交件工具要能收判定清單（schema 裡要有陣列欄位）")
        judgment_key = next(
            (name for name in arrays
             if any(word in name.lower()
                    for word in ("judg", "verdict", "candidate", "review",
                                 "decision", "item"))),
            arrays[0])
        args = {}
        for name, spec in properties.items():
            kind = spec.get("type")
            if "task" in name:
                args[name] = "T-901"
            elif "version" in name:
                args[name] = 1
            elif "session_uuid" in name:
                args[name] = self._session_uuid(conn)
            elif "project_code" in name:
                args[name] = project.current_code(conn)
            elif kind == "array":
                args[name] = judgments if name == judgment_key else []
            elif name not in required:
                continue
            elif kind == "integer":
                args[name] = 1
            elif kind == "boolean":
                args[name] = False
            elif kind == "object":
                args[name] = {}
            else:
                args[name] = "規則審查交件"
        return args

    @staticmethod
    def _session_uuid(conn):
        """簽一組 UUID 給這個 session（寫工具通常要求帶 UUID）。"""
        with store.tx(conn):
            value = prompts.issue_uuid(conn, SESSION)
        return value

    @staticmethod
    def _restore_env(old_root):
        if old_root is None:
            os.environ.pop(mcp_server.ENV_PROJECT_ROOT, None)
        else:
            os.environ[mcp_server.ENV_PROJECT_ROOT] = old_root


if __name__ == "__main__":
    unittest.main()


class TestToolRetirementJudged(RuleReviewHarness):
    """**8.8a：復用工具退場候選也要逐筆判定**（2027-01-01 稽核補的缺漏）。

    規格原文：「連續 3 輪 `use_count` 沒增加且建立超過 3 輪，進證據包 E23
    退場候選清單，**規則審查棒逐筆判定保留或 `retired`，漏判退件
    `rule.unjudged`**。退場只改狀態，不刪列。」
    """

    def seed_tool(self, name="工具A", use_count=0, created_at=None):
        """種一列**建立很久、很久沒被用過**的復用工具（退場候選）。

        **退場判準要「建立超過 3 輪」** → 先確保有 4 輪（`project_codes`）。
        """
        from fbf_engine import project  # 開新一輪用
        rounds = self.conn.execute(
            "SELECT COUNT(*) AS n FROM project_codes").fetchone()["n"]
        for _ in range(max(0, 4 - int(rounds))):
            project.issue_code(self.conn, reason="測試：補輪次")
        created = created_at or "2000-01-01T00:00:00"
        with store.tx(self.conn):
            self.conn.execute(
                "INSERT INTO reusable_tools(name, source_work_id, project_code,"
                " interface, location, verified, use_count, last_used_at, status,"
                " created_at, updated_at)"
                " VALUES (?, 'W-001', 'PRJ-001', '一句話介面', 'a/b.py', 1, ?, NULL,"
                " 'active', ?, ?)",
                (name, int(use_count), created, created))
            row = self.conn.execute(
                "SELECT id FROM reusable_tools ORDER BY id DESC LIMIT 1").fetchone()
        return int(row["id"])

    def tool_status(self, tool_id):
        row = self.conn.execute(
            "SELECT status FROM reusable_tools WHERE id = ?", (tool_id,)).fetchone()
        return str(row["status"] or "") if row else ""

    def test_工具退場候選漏判被退(self):
        """漏判工具退場候選 → 退件 `rule.unjudged`（指名工具編號）。"""
        tool_id = self.seed_tool()
        result = self.review([])
        self.assertFalse(result.get("ok"), "漏判工具退場候選還放行：%s" % result)
        self.assertIn(workflow.GAP_RULE_UNJUDGED, self.gap_strings(result))
        self.assertIn(str(tool_id), str(result.get("message") or ""),
                      "退件要指名是哪個工具")

    def test_判退場就退場而且只改狀態(self):
        """判 `retire` → 狀態改 `retired`（那一列還在）。"""
        tool_id = self.seed_tool()
        result = self.review([{"tool_id": tool_id, "verdict": "retire"}])
        self.assertTrue(result.get("ok"), "判退場被退：%s" % result)
        self.assertEqual("retired", self.tool_status(tool_id))
        row = self.conn.execute(
            "SELECT id, name FROM reusable_tools WHERE id = ?", (tool_id,)).fetchone()
        self.assertIsNotNone(row, "退場只改狀態、不刪列")

    def test_判保留就留著(self):
        """判 `keep` → 狀態不變。"""
        tool_id = self.seed_tool()
        result = self.review([{"tool_id": tool_id, "verdict": "keep"}])
        self.assertTrue(result.get("ok"), "判保留被退：%s" % result)
        self.assertEqual("active", self.tool_status(tool_id))

    def test_工具判定欄位不合法被退(self):
        """判定不是 `keep`／`retire` → 退件（這筆不算判定）。"""
        tool_id = self.seed_tool()
        result = self.review([{"tool_id": tool_id, "verdict": "whatever"}])
        self.assertFalse(result.get("ok"), "判定不合法還放行：%s" % result)
        self.assertIn(workflow.GAP_RULE_UNJUDGED, self.gap_strings(result))
