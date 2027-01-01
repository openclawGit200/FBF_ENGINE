"""**10.9.11 錯誤模式庫反例**（2027-01-01 完整規劃 §10.9.11）。

**病根**：規則是從錯誤長出來的，但**規則也會誤擋**。
沒有反例的規則不知道自己會擋掉什麼；沒有信心的規則不知道自己有多確定；
**安全類的規則一旦誤擋，自動放行或自動放棄都是拿安全換省事**。

**本檔守五件事**（照 10.9.11 的測試案例逐條寫，不刪減）：

1. 判升級缺反例被退（`rule.counterexample_missing`）；缺信心被退；
   信心填 **1.5** 被退（不在 0 至 1）；反例與信心齊全通過並落表。
2. **判否決不附反例通過**（否決理由照既有規則必填）。
3. 安全類候選（`category='safety'`）**沒有人裁示**判升級被退
   （`rule.safety_needs_human`）；**人裁示後**判升級通過。
4. 安全類候選影子回放誤擋大於 0 → **停在驗證中**（`status='validating'`）
   並出現在**待人類清單**；**一般候選同情況退回候選狀態**
   （`status='candidate'`）。**安全類不自動退回、不自動放行。**
5. 聚合生成的候選**反例為空、信心為空、類別為一般**，不自動填值。

**契約（本檔假設實作者照這份實作）**：

- 缺口代碼字串：`rule.counterexample_missing`、`rule.safety_needs_human`
  → `workflow.py` 定義 `GAP_*` 常數 ＋ `workflow.GAP_HINTS` 有非空說明。
- **交件欄位**（規則審查交件逐筆判定）：`counterexample`（字串）、
  `confidence`（0 至 1 的小數）、`category`（`general`／`safety`）。
- **引擎入口**：`engine.Coordinator.apply_rule_review(task_id, expected_version,
  session_id, judgments)` → 回傳 `ok`／`code`／`gaps`／`message`。
  `judgments` 每筆以 `candidate_id` 指名候選。
- **落表**：引擎驗證後把三個欄位**寫回 `rule_candidates` 那一列**。
- **安全類的影子回放**：`rule_pipeline.shadow_replay(conn, guard_fn, stage=None)`
  過去的守衛函式可帶 `candidate_id` 屬性 → 誤擋大於 0 時，
  一般候選退回 `candidate`、安全類停在 `validating` 並進
  `workflow.pending_human_items(conn)`（5.3 的待人類清單）。
- **聚合**：`rule_pipeline.aggregate_rejections(conn, project_code)`
  自動產生的候選三個欄位是預設值（反例空、信心空、一般類）。
"""
from __future__ import annotations

import json
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from fbf_engine import project, store, workflow  # noqa: E402
from tests.test_fbf_engine import Harness  # noqa: E402

#: **守衛代碼**（斷言字串，不斷言 Python 常數名）。
GAP_COUNTEREXAMPLE_MISSING = "rule.counterexample_missing"
GAP_SAFETY_NEEDS_HUMAN = "rule.safety_needs_human"

#: 規則審查那一棒（8.2a 的階段名）。
RULE_REVIEW_STAGE = "rule_review"

#: 規則審查棒是派給規劃者的。
SESSION = "ses_planner"

#: 一個**已存在**的缺口代碼（當「強制機制已存在」的舉證用）。
EXISTING_GAP_CODE = "check.needs_user_with_test"


class RuleReviewHarness(Harness):
    """共用沙盤：種候選、開規則審查棒、交審查交件、看候選列。"""

    # ------------------------------------------------------------ 候選

    def seed_candidate(self, statement="缺口代碼 X 重複退件，應檢查契約說明或守衛",
                       occurrences=3, work_count=2, category="general",
                       human_override=0, status="candidate", **over):
        """種一列 `rule_candidates`（回傳候選編號）。

        `occurrences=3`／`work_count=2` 是 8.2a 的升級門檻，
        預設就給到門檻 → 測本檔的守衛時不會被門檻擋。
        """
        now = store.now()
        with store.tx(self.conn):
            self.conn.execute(
                "INSERT INTO rule_candidates(source, statement, evidence_refs,"
                " occurrences, work_count, first_seen, last_seen, status,"
                " human_override, strength_level, weaker_reasons, error_message_fix,"
                " recurrence_after_doc, counterexample, confidence, category,"
                " created_at, updated_at)"
                " VALUES ('rejection_agg', ?, '[]', ?, ?, ?, ?, ?, ?, NULL, '{}',"
                " NULL, 0, ?, ?, ?, ?, ?)",
                (statement, occurrences, work_count, now, now, status,
                 int(human_override), over.get("counterexample", ""),
                 over.get("confidence"), category, now, now))
            row = self.conn.execute(
                "SELECT id FROM rule_candidates ORDER BY id DESC LIMIT 1").fetchone()
        return int(row["id"])

    def candidate_row(self, candidate_id):
        return self.conn.execute(
            "SELECT * FROM rule_candidates WHERE id = ?", (candidate_id,)).fetchone()

    def status_of(self, candidate_id):
        row = self.candidate_row(candidate_id)
        return row["status"] if row else ""

    # ------------------------------------------------------------ 審查交件

    def make_task(self, task_id="T-900"):
        """開一張規則審查棒（`stage='rule_review'`）。"""
        with store.tx(self.conn):
            self.conn.execute(
                "INSERT INTO tasks(id, work_id, issue_id, milestone_id,"
                " project_review_id, stage, assigned_session, assigned_role,"
                " status, created_at, updated_at)"
                " VALUES (?, NULL, NULL, NULL, NULL, ?, ?, 'PLANNER', 'open', ?, ?)",
                (task_id, RULE_REVIEW_STAGE, SESSION, store.now(), store.now()))
        return task_id

    def judgment(self, candidate_id, verdict="guard", **over):
        """**規則審查交件**的一筆判定。"""
        item = {
            "candidate_id": candidate_id,
            "verdict": verdict,
            "strength_level": "architecture",
            "weaker_reasons": {},
            "error_message_fix": "",
            "reject_reason": "",
            "counterexample": "",
            "confidence": None,
            "category": "general",
        }
        item.update(over)
        return item

    def review(self, judgments, task_id="T-900"):
        """交規則審查交件（引擎層入口）。"""
        self.make_task(task_id)
        method = getattr(self.coordinator, "apply_rule_review", None)
        self.assertIsNotNone(
            method, "引擎還沒有規則審查交件的方法（apply_rule_review）")
        return method(task_id, 1, SESSION, judgments)

    # ------------------------------------------------------------ 影子回放

    def seed_applied_submissions(self):
        """造出**過去放行過**的交件（影子回放要拿它回放）。

        走三棒（設計／驗收設計／施工）→ 交件表裡會有三筆 `status='applied'`。
        """
        self.make_work()
        self.coordinator.tick()
        self.submit(workflow.DESIGN, self.design_payload(), "ses_thinker")
        self.submit(workflow.ACCEPTANCE_DESIGN, self.acceptance_payload(),
                    "ses_planner")
        self.submit(workflow.BUILD, self.build_payload(), "ses_worker")
        return self.conn.execute(
            "SELECT COUNT(*) AS n FROM submissions WHERE status = 'applied'"
        ).fetchone()["n"]

    def replay(self, candidate_id):
        """跑一次影子回放（守衛函式帶 `candidate_id` → 指名是哪條候選）。"""
        from fbf_engine import rule_pipeline  # 8.3a 的模組（可能還沒施工）

        def guard(*args, **kwargs):
            """這條候選的守衛：回放時**每一筆都會被擋**（誤擋大於 0）。

            **簽名寫得寬**（`*args`）→ 不管實作者用
            `guard(conn, work, payload)` 還是別的等價形狀都拿得到；
            **回傳形狀比照 `workflow.py` 既有守衛**：`(gaps, data)`。
            """
            return ["test.false_positive"], {}

        guard.candidate_id = candidate_id
        return rule_pipeline.shadow_replay(self.conn, guard)

    # ------------------------------------------------------------ 觀察

    def pending_human_blob(self):
        """**待人類清單**（5.3）整份攤平成人可讀文字。"""
        return json.dumps(workflow.pending_human_items(self.conn),
                          ensure_ascii=False, default=str)


class TestCounterexampleRequired(RuleReviewHarness):
    """**案例 1**：判升級要附反例與信心。"""

    def test_判升級缺反例被退(self):
        """判升級但沒寫反例 → 退件 `rule.counterexample_missing`。"""
        candidate_id = self.seed_candidate()
        result = self.review([self.judgment(candidate_id, confidence=0.8)])
        self.assertFalse(result.get("ok"), "缺反例還放行：%s" % result)
        self.assertEqual(GAP_COUNTEREXAMPLE_MISSING, result.get("code"),
                         "退件代碼要對：%s" % result)

    def test_判升級缺信心被退(self):
        """判升級但沒寫信心 → 退件 `rule.counterexample_missing`。"""
        candidate_id = self.seed_candidate()
        result = self.review([
            self.judgment(candidate_id, counterexample="會誤擋沒有舊路徑的專案")])
        self.assertFalse(result.get("ok"), "缺信心還放行：%s" % result)
        self.assertEqual(GAP_COUNTEREXAMPLE_MISSING, result.get("code"))

    def test_信心填一點五被退(self):
        """信心不在 0 至 1 → 退件 `rule.counterexample_missing`。"""
        candidate_id = self.seed_candidate()
        result = self.review([
            self.judgment(candidate_id,
                          counterexample="會誤擋沒有舊路徑的專案",
                          confidence=1.5)])
        self.assertFalse(result.get("ok"), "信心 1.5 還放行：%s" % result)
        self.assertEqual(GAP_COUNTEREXAMPLE_MISSING, result.get("code"))

    def test_反例與信心齊全通過並落表(self):
        """反例與信心都齊 → 通過，而且**寫回候選列**。"""
        candidate_id = self.seed_candidate()
        result = self.review([
            self.judgment(candidate_id,
                          counterexample="會誤擋沒有舊路徑的專案",
                          confidence=0.8)])
        self.assertTrue(result.get("ok"), "反例與信心齊全還被退：%s" % result)
        row = self.candidate_row(candidate_id)
        self.assertEqual("會誤擋沒有舊路徑的專案", row["counterexample"],
                         "反例要寫回候選列")
        self.assertIsNotNone(row["confidence"], "信心要寫回候選列")
        self.assertAlmostEqual(0.8, float(row["confidence"]), places=6)


class TestRejectNeedsNoCounterexample(RuleReviewHarness):
    """**案例 2**：判否決不要求反例與信心。"""

    def test_判否決不附反例通過(self):
        """判否決（附理由）→ 通過，不要求反例與信心。"""
        candidate_id = self.seed_candidate()
        result = self.review([
            self.judgment(candidate_id, verdict="reject",
                          reject_reason="單一事故，寫成規則會誤擋")])
        self.assertTrue(result.get("ok"), "判否決被退：%s" % result)
        self.assertEqual("rejected", self.status_of(candidate_id))

    def test_判否決沒寫理由被退(self):
        """否決理由照既有規則必填（不准用「不升級」帶過）。"""
        candidate_id = self.seed_candidate()
        result = self.review([
            self.judgment(candidate_id, verdict="reject", reject_reason="")])
        self.assertFalse(result.get("ok"), "否決沒寫理由還放行：%s" % result)


class TestSafetyNeedsHuman(RuleReviewHarness):
    """**案例 3**：安全類候選升級必須有人裁示。"""

    def test_安全類候選沒有人裁示判升級被退(self):
        """安全類候選判升級、沒有人裁示 → 退件 `rule.safety_needs_human`。"""
        candidate_id = self.seed_candidate(category="safety", human_override=0)
        result = self.review([
            self.judgment(candidate_id,
                          counterexample="會誤擋沒有舊路徑的專案",
                          confidence=0.95,
                          category="safety")])
        self.assertFalse(result.get("ok"), "安全類沒人裁示還放行：%s" % result)
        self.assertEqual(GAP_SAFETY_NEEDS_HUMAN, result.get("code"),
                         "退件代碼要對：%s" % result)

    def test_人裁示後判升級通過(self):
        """`human_override=1`（8.2b 的人裁示入口）→ 判升級通過。"""
        candidate_id = self.seed_candidate(category="safety", human_override=1)
        result = self.review([
            self.judgment(candidate_id,
                          counterexample="會誤擋沒有舊路徑的專案",
                          confidence=0.95,
                          category="safety")])
        self.assertTrue(result.get("ok"), "人裁示後還被退：%s" % result)


class TestSafetyShadowReplay(RuleReviewHarness):
    """**案例 4**：影子回放誤擋大於 0 —— 安全類不自動退回、不自動放行。"""

    def test_安全類候選誤擋大於零停在驗證中並進待人類清單(self):
        """安全類候選 → 停在 `validating`，而且要看得見（待人類清單）。"""
        candidate_id = self.seed_candidate(category="safety", status="validating")
        self.seed_applied_submissions()
        self.replay(candidate_id)
        self.assertEqual("validating", self.status_of(candidate_id),
                         "安全類不自動退回候選狀態")
        self.assertIn(str(candidate_id), self.pending_human_blob(),
                      "安全類候選要出現在待人類清單裡")

    def test_一般候選誤擋大於零退回候選狀態(self):
        """一般候選同情況 → 退回 `candidate`（照既有流程修守衛）。"""
        candidate_id = self.seed_candidate(category="general", status="validating")
        self.seed_applied_submissions()
        self.replay(candidate_id)
        self.assertEqual("candidate", self.status_of(candidate_id),
                         "一般候選誤擋要退回候選狀態修守衛")


class TestAggregateDoesNotInventCounterexample(RuleReviewHarness):
    """**案例 5**：聚合不自動編反例。"""

    def test_聚合生成的候選反例空信心空類別一般(self):
        """聚合自動產生的候選 → 反例空、信心空、類別一般。"""
        from fbf_engine import rule_pipeline  # 8.1b 的模組（可能還沒施工）

        code = project.current_code(self.conn)
        self.seed_rejections(EXISTING_GAP_CODE, times=3, work_count=2)
        rule_pipeline.aggregate_rejections(self.conn, code)
        row = self.conn.execute(
            "SELECT counterexample, confidence, category FROM rule_candidates"
            " ORDER BY id DESC LIMIT 1").fetchone()
        self.assertIsNotNone(row, "聚合沒有產生候選")
        self.assertEqual("", row["counterexample"], "聚合不准自己編反例")
        self.assertIsNone(row["confidence"], "聚合不准自己填信心")
        self.assertEqual("general", row["category"], "聚合產生的候選是一般類")

    def seed_rejections(self, gap_code, times=3, work_count=2):
        """種同型退件（跨幾張工單）→ 給聚合函式吃。

        **退件紀錄要帶 `project_code`**（2026-01-01 D94）：
        聚合是**依專案**收斂的（別人的退件不算這裡的規則），
        種子沒帶專案編號 → 聚合看不到任何一筆 → 測的是空資料。
        """
        work_ids = [self.make_work() for _ in range(work_count)]
        code = project.current_code(self.conn)
        with store.tx(self.conn):
            for index in range(times):
                self.conn.execute(
                    "INSERT INTO rejection_log(target_kind, target_id, submission_id,"
                    " stage, session_id, role, short_name, gaps, fields, reason,"
                    " payload, target_snapshot, details, project_code, created_at)"
                    " VALUES ('work', ?, NULL, 'acceptance_design', ?, 'PLANNER',"
                    " 'P1', ?, '[]', '測試用的同型退件', '{}', '{}', '[]', ?, ?)",
                    (work_ids[index % len(work_ids)], SESSION,
                     json.dumps([gap_code], ensure_ascii=False), code, store.now()))


class TestGapCodeContract(RuleReviewHarness):
    """**缺口代碼三件套**（§10.9 前言）：常數 ＋ 說明文字 ＋ 觸發處回傳。"""

    def test_缺口代碼有定義常數跟說明文字(self):
        """新缺口代碼要齊三件套：`workflow.py` 定義常數、`GAP_HINTS` 加說明。"""
        for code in (GAP_COUNTEREXAMPLE_MISSING, GAP_SAFETY_NEEDS_HUMAN):
            names = [name for name, value in vars(workflow).items()
                     if name.startswith("GAP_") and value == code]
            self.assertTrue(names, "要在 workflow.py 定義 %s 的常數" % code)
            self.assertIn(code, workflow.GAP_HINTS, "要在 GAP_HINTS 加上說明文字")
            self.assertTrue((workflow.GAP_HINTS.get(code) or "").strip(),
                            "說明文字不能是空的：%s" % code)


if __name__ == "__main__":
    unittest.main()
