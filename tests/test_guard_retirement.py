"""**守衛退場候選**（完整規劃 8.5a）。

**守衛不是越多越好**：一個兩年沒再觸發的守衛是噪音，會讓真正的新錯誤被淹沒。
所以要有一條**退場**路徑——但**退場不是自動刪守衛**：
候選進 `rule_candidates`，由規則審查棒判定、人批准後才動程式。

**這個檔守三件事**（§14.6 的 8.5 案例）：
1. 連續 3 輪零觸發的缺口代碼 → 列為退場候選（`source='manual'`、`status='candidate'`）。
2. **輪次不足 3 輪 → 回空清單並註明輪次不足**（不准拿兩輪的資料下結論）。
3. 中間有觸發 → 不列入。

**為什麼是「連續 3 輪」而不是「3 輪內共 N 次」**（8.5a 寫死）：
守衛是**逐棒**的東西，某一代碼在某一輪大爆發、之後兩輪沒事，
不代表它可以退場；要**連續三輪都沒事**才進候選名單。
"""
from __future__ import annotations

import json
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from fbf_engine import store, workflow  # noqa: E402
from tests.test_fbf_engine import Harness  # noqa: E402

#: `rule_pipeline` 是第三期（8.1b）才會建的模組 → 防護式匯入，
#: 讓每個案例各自紅（紅的原因＝功能未施工），而不是整個檔在收集階段爆掉。
try:
    from fbf_engine import rule_pipeline  # noqa: E402
except ImportError:  # pragma: no cover - 第三期施工前都走這裡
    rule_pipeline = None


#: 兩支真實存在的缺口代碼（用引擎自己的，不要自己發明）——
#: `OLD_GAP` 假裝「以前常觸發、最近三輪沒事」；`RECENT_GAP` 假裝「最近還在觸發」。
OLD_GAP = workflow.GAP_LOG_SUPERSEDE_UNKNOWN
RECENT_GAP = workflow.GAP_ARENA_TRIGGER_NOT_MET


def _candidates(result):
    """退場候選清單（容忍回傳是 dict 或純清單）。"""
    if isinstance(result, dict):
        for key in ("candidates", "items", "list"):
            if key in result:
                value = result[key]
                return list(value or [])
        return []
    if isinstance(result, (list, tuple)):
        return list(result)
    return []


def _note(result):
    """退場候選的註記（輪次不足等）。"""
    if isinstance(result, dict):
        for key in ("note", "reason", "approximate_reason"):
            value = result.get(key)
            if value:
                return str(value)
    return ""


class GuardRetirementHarness(Harness):
    """共用輔助：造輪次、造退件紀錄。"""

    def seed_round(self, seq, code, gaps=()):
        """造一輪專案（`project_codes`）＋ 該輪的退件紀錄。

        `gaps` ＝這一輪觸發過的缺口代碼。
        """
        created = "2026-%02d-01T00:00:00" % (seq + 1)
        closed = "2026-%02d-28T23:59:59" % (seq + 1)
        with store.tx(self.conn):
            self.conn.execute(
                "INSERT INTO project_codes(code, seq, state, reason, created_at, closed_at)"
                " VALUES (?,?,?,?,?,?)",
                (code, seq, "closed", "測試用的第 %d 輪" % seq, created, closed))
            for index, gap in enumerate(gaps):
                self.conn.execute(
                    "INSERT INTO rejection_log(target_kind, target_id, submission_id, stage,"
                    " session_id, role, short_name, gaps, fields, reason, payload,"
                    " target_snapshot, details, created_at, project_code)"
                    " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    ("work", "W-%03d" % (index + 1), "S-%06d" % (index + 1),
                     workflow.BUILD, "ses_worker", "WORKER", "W1",
                     json.dumps([gap]), "[]", "測試用退件", "{}", "{}", "[]",
                     created, code))

    def seed_rounds(self):
        """五輪專案：**OLD_GAP** 在第 1、2 輪觸發，**RECENT_GAP** 在第 4、5 輪觸發。

        最近三輪＝第 5、4、3 輪 → `OLD_GAP` 連續三輪零觸發（退場候選）、
        `RECENT_GAP` 最近還在觸發（不是候選）。
        """
        self.seed_round(1, "PRJ-T00001", [OLD_GAP])
        self.seed_round(2, "PRJ-T00002", [OLD_GAP])
        self.seed_round(3, "PRJ-T00003")
        self.seed_round(4, "PRJ-T00004", [RECENT_GAP])
        self.seed_round(5, "PRJ-T00005", [RECENT_GAP])
        # 把「當前輪次」指到最後一輪 → 引擎不會自己再開一輪。
        with store.tx(self.conn):
            store.set_setting(self.conn, "project_code", "PRJ-T00005")

    def manual_candidates(self):
        """`rule_candidates` 裡 `source='manual'` 的列（人工／自動產生的候選）。"""
        return self.conn.execute(
            "SELECT id, source, statement, status, evidence_refs FROM rule_candidates"
            " WHERE source = 'manual' ORDER BY id").fetchall()


class TestGuardRetirementCandidates(GuardRetirementHarness):
    """8.5 案例一：**連續 3 輪零觸發 → 退場候選**。"""

    def test_連續三輪零觸發列為退場候選(self):
        self.assertIsNotNone(rule_pipeline, "rule_pipeline 還沒建立")
        self.seed_rounds()
        rule_pipeline.guard_retirement_candidates(self.conn)
        rows = self.manual_candidates()
        self.assertTrue(rows, "連續三輪零觸發的代碼要進 rule_candidates")
        statements = [str(row["statement"] or "") for row in rows]
        hit = [text for text in statements if OLD_GAP in text]
        self.assertTrue(hit, "沒有把 %s 列為退場候選（列了：%s）"
                        % (OLD_GAP, "、".join(statements)))
        for row in rows:
            self.assertEqual(row["source"], "manual",
                             "退場候選的來源是 manual（不是自動聚合）")
            self.assertEqual(row["status"], "candidate",
                             "退場候選的狀態是 candidate（還沒人判定）")
        # **陳述形狀**：缺口代碼 X 連續 3 輪零觸發，考慮降級或移除
        text = hit[0]
        self.assertTrue(text.startswith("缺口代碼 "),
                        "陳述要寫「缺口代碼 X …」（實際：%s）" % text)
        self.assertIn("連續 3 輪零觸發", text,
                      "陳述要說明連續 3 輪零觸發（實際：%s）" % text)
        self.assertIn("考慮降級或移除", text,
                      "陳述要說明考慮降級或移除（實際：%s）" % text)

    def test_最近還在觸發的代碼不列入(self):
        """**中間有觸發 → 不列入**（不准把還在用的守衛列成退場候選）。"""
        self.assertIsNotNone(rule_pipeline, "rule_pipeline 還沒建立")
        self.seed_rounds()
        rule_pipeline.guard_retirement_candidates(self.conn)
        statements = [str(row["statement"] or "") for row in self.manual_candidates()]
        for text in statements:
            self.assertNotIn(RECENT_GAP, text,
                             "%s 最近還在觸發，不該是退場候選" % RECENT_GAP)

    def test_回傳的候選清單跟落表一致(self):
        """回傳的清單要跟 `rule_candidates` 裡的列對得上。"""
        self.assertIsNotNone(rule_pipeline, "rule_pipeline 還沒建立")
        self.seed_rounds()
        result = rule_pipeline.guard_retirement_candidates(self.conn)
        candidates = _candidates(result)
        self.assertTrue(candidates, "要回傳退場候選清單")
        blob = json.dumps(candidates, ensure_ascii=False, default=str)
        self.assertIn(OLD_GAP, blob,
                      "回傳的候選清單要含 %s" % OLD_GAP)
        self.assertNotIn(RECENT_GAP, blob,
                         "回傳的候選清單不該含 %s" % RECENT_GAP)


class TestGuardRetirementNeedsThreeRounds(GuardRetirementHarness):
    """8.5 案例二：**輪次不足 3 輪 → 回空清單並註明輪次不足**。"""

    def test_輪次不足三轮回空清單(self):
        self.assertIsNotNone(rule_pipeline, "rule_pipeline 還沒建立")
        self.seed_round(1, "PRJ-T00001", [OLD_GAP])
        self.seed_round(2, "PRJ-T00002", [OLD_GAP])
        with store.tx(self.conn):
            store.set_setting(self.conn, "project_code", "PRJ-T00002")
        result = rule_pipeline.guard_retirement_candidates(self.conn)
        self.assertEqual(_candidates(result), [],
                         "輪次不足 3 輪 → 回空清單")
        self.assertEqual(self.manual_candidates(), [],
                         "輪次不足 3 輪 → 不准產生退場候選")

    def test_輪次不足要註明(self):
        """回空清單要**說明為什麼空**——不然人會以為是引擎壞了。"""
        self.assertIsNotNone(rule_pipeline, "rule_pipeline 還沒建立")
        self.seed_round(1, "PRJ-T00001", [OLD_GAP])
        with store.tx(self.conn):
            store.set_setting(self.conn, "project_code", "PRJ-T00001")
        result = rule_pipeline.guard_retirement_candidates(self.conn)
        note = _note(result)
        self.assertTrue(note, "輪次不足 3 輪要註明輪次不足")
        self.assertTrue("輪次不足" in note or "不足 3 輪" in note
                        or "不足三輪" in note,
                        "註記要說明輪次不足（實際：%s）" % note)


class TestGuardRetirementGapContract(unittest.TestCase):
    """**缺口代碼三件套**（§14.7 通用條款）：常數 ＋ 說明文字。"""

    def test_每個缺口代碼都有常數跟說明文字(self):
        missing = []
        for name, value in vars(workflow).items():
            if not name.startswith("GAP_") or not isinstance(value, str):
                continue
            if "." not in value:
                continue
            if not (workflow.GAP_HINTS.get(value) or "").strip():
                missing.append(value)
        self.assertEqual(missing, [], "有缺口代碼沒有說明文字")


if __name__ == "__main__":
    unittest.main()
