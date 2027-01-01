"""**規則候選表與自動聚合**（2027-01-01 完整規劃 §8.1a／8.1b／8.1c）。

**病根**：復盤講完就散，踩過的坑不會變成不可違反的規則——
下一次同型錯誤還是照樣發生。§8.1 把它做成**候選表**：
錯誤重複出現 → 自動聚合成候選 → 交規則審查棒逐筆判定升級或否決。

**這個檔守 §14.6 的 8.1 五個案例**（照規格逐條寫，不刪減）：

1. 同代碼退件 3 次跨 2 單 → 生成候選（`source='rejection_agg'`）。
2. 未達門檻不生成（次數不足／只在同一張單）。
3. 重複聚合不重複建（只更新 `occurrences`／`work_count`／`last_seen`）。
4. 已否決候選不再生成（8.2a 的去重檢查要含 `rejected`）。
5. 復盤建議入候選（`source='improvement'`）；技能改善與新技能需求**不進**候選表。

**契約（本檔假設實作者照這份實作）**：

- 新模組 `fbf_engine/rule_pipeline.py`：
  - `aggregate_rejections(conn, project_code)` → 退件聚合。
  - `aggregate_instructions(conn, project_code)` → 經驗聚合。
- 表 `rule_candidates`（§8.1a 的欄位齊全，預設值固定）。
- 門檻寫死：**同一缺口代碼退件 ≥3 次且跨工單 ≥2**（3 與 2 不可調）。
- 陳述形狀寫死：退件＝「缺口代碼 X 重複退件，應檢查契約說明或守衛」；
  經驗＝「標籤 X 的經驗反覆出現，應考慮程式化」。
- 復盤建議入候選的觸發處：`engine.apply_post_close`（引擎改善建議落表的同時）。
- **不做**的事：聚合**不准**自己編反例或填信心（那是 10.9.11 的事）。
"""
from __future__ import annotations

import json
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from fbf_engine import project, store, workflow  # noqa: E402
from tests.test_fbf_engine import HANDOFF, Harness  # noqa: E402

#: `rule_pipeline` 是第三期（8.1b）才會建的模組 → 防護式匯入，
#: 讓每個案例各自紅（紅的原因＝功能未施工，不是測試寫錯）。
try:
    from fbf_engine import rule_pipeline  # noqa: E402
except ImportError:  # pragma: no cover - 第三期施工前都走這裡
    rule_pipeline = None


#: §8.1a 寫死的欄位（少一欄＝候選管線缺一環）。
REQUIRED_COLUMNS = (
    "id", "source", "statement", "evidence_refs", "occurrences", "work_count",
    "first_seen", "last_seen", "status", "reject_reason", "human_override",
    "strength_level", "weaker_reasons", "error_message_fix",
    "recurrence_after_doc", "created_at", "updated_at",
)

#: §8.1a 寫死的預設值（欄位有了但預設不對 → 靠預設吃飯的地方會壞）。
REQUIRED_DEFAULTS = {
    "status": "candidate",
    "human_override": "0",
    "occurrences": "0",
    "work_count": "0",
    "recurrence_after_doc": "0",
    "weaker_reasons": "{}",
    "evidence_refs": "[]",
}

#: 聚合用的缺口代碼（**用一個真的存在的**——聚合不該自己發明代碼）。
GAP_CODE = "check.needs_user_with_test"

#: 經驗聚合用的標籤。
WI_TAG = "pdf-crop"


class CandidateHarness(Harness):
    """共用沙盤：種退件／種經驗、跑聚合、查候選列。"""

    # ------------------------------------------------------------ 前置

    def require_pipeline(self):
        """**`rule_pipeline` 還沒建就停在這裡**（紅的原因＝功能未施工）。"""
        self.assertIsNotNone(rule_pipeline, "fbf_engine/rule_pipeline.py 還沒建立")
        self.assertTrue(hasattr(rule_pipeline, "aggregate_rejections"),
                        "rule_pipeline 還沒有 aggregate_rejections")
        self.assertTrue(hasattr(rule_pipeline, "aggregate_instructions"),
                        "rule_pipeline 還沒有 aggregate_instructions")

    def code(self):
        return project.current_code(self.conn)

    # ------------------------------------------------------------ 種子

    def seed_rejections(self, gap_code=GAP_CODE, times=3, work_count=2,
                        stage="acceptance_design"):
        """種同型退件（跨幾張工單）→ 給聚合函式吃。

        **回傳退件編號清單**（`rejection_log.id`）——聚合要把這些編號
        寫進 `evidence_refs`，測試才知道有沒有照抄。
        """
        work_ids = [self.make_work() for _ in range(work_count)]
        ids = []
        code = self.code()
        with store.tx(self.conn):
            for index in range(times):
                cursor = self.conn.execute(
                    "INSERT INTO rejection_log(target_kind, target_id, submission_id,"
                    " stage, session_id, role, short_name, gaps, fields, reason,"
                    " payload, target_snapshot, details, project_code, created_at)"
                    " VALUES ('work', ?, NULL, ?, 'ses_planner', 'PLANNER', 'P1',"
                    " ?, '[]', '測試用的同型退件', '{}', '{}', '[]', ?, ?)",
                    (work_ids[index % len(work_ids)], stage,
                     json.dumps([gap_code], ensure_ascii=False), code, store.now()))
                ids.append(int(cursor.lastrowid))
        return ids

    def seed_instructions(self, tag=WI_TAG, times=3):
        """種同標籤的經驗（`work_instructions`）。

        **每條掛在不同的工單上**——「同標籤條數 ≥3」與「跨工單 ≥3」
        兩種讀法都成立，實作者用哪一種組法都不會被這張測試漏掉。
        """
        count = 0
        for index in range(times):
            work_id = self.make_work()
            count += workflow.store_instructions(self.conn, work_id, [{
                "problem": "第 %d 次在 %s 上踩到同一個坑" % (index + 1, tag),
                "solution": "改用 %s 的批次介面處理" % tag,
                "tags": [tag],
            }])
        return count

    def seed_candidate(self, statement="缺口代碼 X 重複退件，應檢查契約說明或守衛",
                       occurrences=3, work_count=2, status="candidate",
                       source="rejection_agg"):
        """種一列 `rule_candidates`（回傳候選編號）。"""
        now = store.now()
        with store.tx(self.conn):
            self.conn.execute(
                "INSERT INTO rule_candidates(source, statement, evidence_refs,"
                " occurrences, work_count, first_seen, last_seen, status,"
                " human_override, strength_level, weaker_reasons, error_message_fix,"
                " recurrence_after_doc, created_at, updated_at)"
                " VALUES (?, ?, '[]', ?, ?, ?, ?, ?, 0, NULL, '{}', NULL, 0, ?, ?)",
                (source, statement, occurrences, work_count, now, now, status,
                 now, now))
            row = self.conn.execute(
                "SELECT id FROM rule_candidates ORDER BY id DESC LIMIT 1").fetchone()
        return int(row["id"])

    # ------------------------------------------------------------ 動作

    def aggregate_rejections(self):
        self.require_pipeline()
        rule_pipeline.aggregate_rejections(self.conn, self.code())

    def aggregate_instructions(self):
        self.require_pipeline()
        rule_pipeline.aggregate_instructions(self.conn, self.code())

    # ------------------------------------------------------------ 查詢

    def candidates(self, source=None):
        sql = "SELECT * FROM rule_candidates"
        args = []
        if source:
            sql += " WHERE source = ?"
            args.append(source)
        sql += " ORDER BY id"
        return self.conn.execute(sql, args).fetchall()

    def candidates_of_source(self, source):
        return self.candidates(source=source)

    def candidate_by_statement(self, statement):
        for row in self.candidates():
            if str(row["statement"] or "") == statement:
                return row
        return None

    def columns(self):
        rows = self.conn.execute("PRAGMA table_info(rule_candidates)").fetchall()
        return {str(row["name"]): row for row in rows}

    # ------------------------------------------------------------ 復盤流程

    def run_to_post_close(self):
        """走完整流程到**結案後的改善詢問**（回傳那一張詢問單）。

        這是 8.1c「復盤建議入候選」的入口：**引擎改善建議落表的同時**
        要在 `rule_candidates` 建一筆（技能改善與新技能需求不進）。
        """
        self.make_work()
        self.coordinator.tick()
        self.submit(workflow.DESIGN, self.design_payload(), "ses_thinker")
        self.submit(workflow.ACCEPTANCE_DESIGN, self.acceptance_payload(), "ses_planner")
        self.submit(workflow.BUILD, self.build_payload(), "ses_worker")
        self.submit(workflow.VERIFY, self.verify_payload(), "ses_thinker")
        self.submit(workflow.ADJUDICATE, {
            "action": "close", "close_reason": "做完了",
            "rework_reason": "", "rework_type": "", "diagnosis": "", "remedy": "",
            "handoff": HANDOFF,
        }, "ses_planner")
        self.coordinator.tick()
        review = self.conn.execute(
            "SELECT * FROM tasks WHERE stage = ? AND status = 'open'",
            (workflow.STAGE_PROJECT_REVIEW,)).fetchone()
        self.assertIsNotNone(review, "沒有派專案結案檢視")
        self.seed_log_review()
        result = self.coordinator.apply_project_review(
            review["id"], 1, "ses_planner", workflow.PR_COMPLETE, "達成",
            log_reconciliation=self.log_reconciliation_payload())
        self.assertTrue(result.get("ok"), "專案結案失敗：%s" % result)
        self.coordinator.tick()
        ask = self.conn.execute(
            "SELECT * FROM tasks WHERE stage = ? AND status = 'open'",
            (workflow.STAGE_POST_CLOSE,)).fetchone()
        self.assertIsNotNone(ask, "沒有發出改善詢問")
        return ask

    def answer_post_close(self, answers):
        """回答結案後的改善詢問（回傳引擎回報）。"""
        ask = self.run_to_post_close()
        version = self.conn.execute(
            "SELECT version FROM post_close_reviews WHERE id = ?",
            (project.post_close_id(self.conn),)).fetchone()["version"]
        return self.coordinator.apply_post_close(ask["id"], int(version),
                                                 "ses_planner", answers)


class TestCandidateTable(CandidateHarness):
    """**8.1a**：`rule_candidates` 表的欄位與預設值。"""

    def test_候選表欄位齊全(self):
        """§8.1a 寫死的欄位少一欄都不行。"""
        columns = self.columns()
        for name in REQUIRED_COLUMNS:
            self.assertIn(name, columns, "rule_candidates 少了欄位 %s" % name)

    def test_候選表預設值固定(self):
        """預設值寫死：狀態是候選、計數是 0、JSON 欄位是空容器。"""
        columns = self.columns()
        for name, expected in REQUIRED_DEFAULTS.items():
            self.assertIn(name, columns, "rule_candidates 少了欄位 %s" % name)
            actual = str(columns[name]["dflt_value"] or "")
            self.assertIn(expected, actual,
                          "欄位 %s 的預設值要是 %s（實際：%s）"
                          % (name, expected, actual or "（無）"))


class TestRejectionAggregation(CandidateHarness):
    """**8.1b**：退件聚合生成候選。"""

    def test_同代碼退件三次跨兩單生成候選(self):
        """同一缺口代碼退件 3 次、跨 2 張工單 → 生成候選。"""
        self.require_pipeline()
        rejection_ids = self.seed_rejections(times=3, work_count=2)
        self.aggregate_rejections()
        rows = self.candidates_of_source("rejection_agg")
        self.assertEqual(len(rows), 1, "應該剛好一筆候選（實際：%d 筆）" % len(rows))
        row = rows[0]
        self.assertIn(GAP_CODE, str(row["statement"] or ""),
                      "候選陳述要指名缺口代碼（實際：%s）" % row["statement"])
        self.assertIn("重複退件", str(row["statement"] or ""),
                      "候選陳述形狀固定（實際：%s）" % row["statement"])
        self.assertEqual(int(row["occurrences"] or 0), 3,
                         "出現次數要是 3（實際：%s）" % row["occurrences"])
        self.assertEqual(int(row["work_count"] or 0), 2,
                         "跨工單數要是 2（實際：%s）" % row["work_count"])
        self.assertEqual(str(row["status"] or ""), "candidate",
                         "新候選的狀態要是 candidate")
        self.assertTrue(str(row["first_seen"] or ""), "要有首次出現時間")
        self.assertTrue(str(row["last_seen"] or ""), "要有最近出現時間")
        # **證據要引用退件編號**。
        refs_raw = str(row["evidence_refs"] or "")
        refs = json.loads(refs_raw) if refs_raw.strip() else []
        self.assertTrue(refs, "證據引用要是退件編號清單（實際：%s）" % refs_raw)
        for rejection_id in rejection_ids:
            self.assertIn(str(rejection_id), refs_raw,
                          "證據要引用退件編號 %d（實際：%s）" % (rejection_id, refs_raw))

    def test_未達門檻不生成候選_次數不足(self):
        """只有 2 次退件 → 不生成（3 是寫死的門檻）。"""
        self.require_pipeline()
        self.seed_rejections(times=2, work_count=2)
        self.aggregate_rejections()
        self.assertEqual(self.candidates_of_source("rejection_agg"), [],
                         "次數不足不該生成候選")

    def test_未達門檻不生成候選_只在同一張單(self):
        """3 次退件但都在同一張工單 → 不生成（跨工單 ≥2 是寫死的門檻）。"""
        self.require_pipeline()
        self.seed_rejections(times=3, work_count=1)
        self.aggregate_rejections()
        self.assertEqual(self.candidates_of_source("rejection_agg"), [],
                         "只在同一張單不該生成候選")

    def test_重複聚合不重複建(self):
        """同一批退件再聚一次 → **不重建**，只更新計數。"""
        self.require_pipeline()
        self.seed_rejections(times=3, work_count=2)
        self.aggregate_rejections()
        self.aggregate_rejections()
        rows = self.candidates_of_source("rejection_agg")
        self.assertEqual(len(rows), 1, "重複聚合不准重建（實際：%d 筆）" % len(rows))
        self.assertGreaterEqual(int(rows[0]["occurrences"] or 0), 3,
                                "重複聚合要更新出現次數")
        self.assertGreaterEqual(int(rows[0]["work_count"] or 0), 2,
                                "重複聚合要更新跨工單數")

    def test_已否決候選不再生成(self):
        """已判否決的候選 → 聚合**不再生成同一條**（去重檢查要含 rejected）。"""
        self.require_pipeline()
        self.seed_rejections(times=3, work_count=2)
        self.aggregate_rejections()
        first = self.candidates_of_source("rejection_agg")
        self.assertEqual(len(first), 1, "先要有候選才測否決後的去重")
        with store.tx(self.conn):
            self.conn.execute("UPDATE rule_candidates SET status = 'rejected',"
                              " reject_reason = '單一事故' WHERE id = ?",
                              (int(first[0]["id"]),))
        self.aggregate_rejections()
        rows = self.candidates_of_source("rejection_agg")
        self.assertEqual(len(rows), 1,
                         "已否決的候選不准再生成一筆（實際：%d 筆）" % len(rows))
        self.assertEqual(str(rows[0]["status"] or ""), "rejected",
                         "已否決的候選不准被聚合改回候選狀態")

    def test_證據引用最多二十筆(self):
        """退件很多時，證據引用**最多 20 筆**（寫死的上限）。"""
        self.require_pipeline()
        self.seed_rejections(times=22, work_count=2)
        self.aggregate_rejections()
        rows = self.candidates_of_source("rejection_agg")
        self.assertEqual(len(rows), 1, "應該剛好一筆候選")
        refs_raw = str(rows[0]["evidence_refs"] or "")
        refs = json.loads(refs_raw) if refs_raw.strip() else []
        self.assertLessEqual(len(refs), 20,
                             "證據引用最多 20 筆（實際：%d 筆）" % len(refs))


class TestInstructionAggregation(CandidateHarness):
    """**8.1c**：經驗聚合生成候選。"""

    def test_同標籤經驗三條生成候選(self):
        """同標籤經驗 ≥3 條 → 生成候選（`source='wi_agg'`）。"""
        self.require_pipeline()
        self.seed_instructions(times=3)
        self.aggregate_instructions()
        rows = self.candidates_of_source("wi_agg")
        self.assertEqual(len(rows), 1, "應該剛好一筆候選（實際：%d 筆）" % len(rows))
        statement = str(rows[0]["statement"] or "")
        self.assertIn(WI_TAG, statement,
                      "候選陳述要指名標籤（實際：%s）" % statement)
        self.assertIn("程式化", statement,
                      "候選陳述形狀固定（實際：%s）" % statement)
        self.assertGreaterEqual(int(rows[0]["occurrences"] or 0), 3,
                                "出現次數至少 3（實際：%s）" % rows[0]["occurrences"])
        self.assertEqual(str(rows[0]["status"] or ""), "candidate",
                         "新候選的狀態要是 candidate")
        # **證據要引用經驗編號**（8.5b：升級時才知道要標哪幾條經驗退場）。
        refs_raw = str(rows[0]["evidence_refs"] or "")
        self.assertTrue(refs_raw.strip() and refs_raw.strip() != "[]",
                        "證據要引用經驗編號（實際：%s）" % refs_raw)

    def test_同標籤經驗兩條不生成候選(self):
        """同標籤經驗只有 2 條 → 不生成（3 是寫死的門檻）。"""
        self.require_pipeline()
        self.seed_instructions(times=2)
        self.aggregate_instructions()
        self.assertEqual(self.candidates_of_source("wi_agg"), [],
                         "次數不足不該生成候選")


class TestImprovementBecomesCandidate(CandidateHarness):
    """**8.1c**：復盤建議入候選。"""

    def test_引擎改善建議入候選(self):
        """結案後的引擎改善建議 → `rule_candidates` 建一筆（`source='improvement'`）。"""
        suggestion = "派工提示詞要帶上本輪的經驗提醒"
        result = self.answer_post_close({
            "mcp_improvements": [
                {"target": "派工提示詞", "suggestion": suggestion,
                 "reason": "拆單時重複踩坑", "evidence_refs": ["E1"]},
            ],
            "declined": ["skill_improvements", "new_skill"],
        })
        self.assertTrue(result.get("ok"), "回報失敗：%s" % result)
        rows = self.candidates_of_source("improvement")
        self.assertEqual(len(rows), 1,
                         "引擎改善建議要進候選表（實際：%d 筆）" % len(rows))
        row = rows[0]
        self.assertEqual(str(row["statement"] or ""), suggestion,
                         "候選陳述用建議內容")
        refs_raw = str(row["evidence_refs"] or "")
        self.assertIn("E1", refs_raw, "證據要照抄建議的引用（實際：%s）" % refs_raw)
        self.assertEqual(str(row["status"] or ""), "candidate",
                         "新候選的狀態要是 candidate")

    def test_技能改善與新技能需求不進候選表(self):
        """技能改善與新技能需求**走技能路線**，不進候選表（8.4）。"""
        result = self.answer_post_close({
            "skill_improvements": [
                {"skill": "pdf-crop", "target": "批次處理段",
                 "suggestion": "加上每批 100 頁的說明", "reason": "記憶體爆掉",
                 "evidence_refs": ["E1"]},
            ],
            "declined": ["mcp_improvements", "new_skill"],
        })
        self.assertTrue(result.get("ok"), "回報失敗：%s" % result)
        self.assertEqual(self.candidates_of_source("improvement"), [],
                         "技能改善不該進候選表")


if __name__ == "__main__":
    unittest.main()
