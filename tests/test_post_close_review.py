"""**結案後的改善詢問**（2026-11-26 使用者裁決）。

**為什麼要有**：一個專案跑完，最有價值的產出往往**不在工單裡**——
是「這次踩的坑」「這個專案 SKILL 哪裡寫得不好」
「這個工作型態值得變成一個新的 SKILL」。
沒有這一步，這些東西隨專案一起消失。

**裁決的三件事**：
1. **時機**：專案結案檢視判定 `complete`（雙向追溯通過）**之後**。
2. **由誰問**：**PLANNER 去問 USER**——引擎的通道只有 session，
   不能直接對人說話。引擎只負責「發問」與「收答案」。
3. **產出**：①MCP 改善意見 ②搭配 SKILL 的改善意見
   ③從這次工作分析出**新 SKILL**（**只記需求**，生成要用 Claude Code 的
   skill 建立工具，不是引擎的職責）。

這個檔守五件事：
- 專案**沒**結案 → 不問。
- 結案了 → **只問一次**（不反覆騷擾）。
- 提示詞要**教 PLANNER 去問 USER**，不是叫它自己去做。
- 三種產出各自進對的表。
- **USER 說不要的就不存**——不能為了交差硬塞。
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from fbf_engine import project, store, workflow  # noqa: E402
from tests.test_fbf_engine import HANDOFF, Harness  # noqa: E402


class TestPostCloseAsk(Harness):
    """**結案後要問，而且只問一次**。"""

    def _close_project(self):
        """把所有工單走完 → 專案結案檢視 → 判定 complete。"""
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
        # 專案結案檢視 → complete
        self.coordinator.tick()
        task = self.conn.execute(
            "SELECT * FROM tasks WHERE stage = ? AND status = 'open'",
            (workflow.STAGE_PROJECT_REVIEW,)).fetchone()
        self.assertIsNotNone(task, "沒有派專案結案檢視")
        # **10.6c／10.6d 的結案前提**：跨模型審查列 ＋ 逐項對帳。
        self.seed_log_review()
        result = self.coordinator.apply_project_review(
            task["id"], 1, "ses_planner", workflow.PR_COMPLETE, "達成",
            log_reconciliation=self.log_reconciliation_payload())
        self.assertTrue(result.get("ok"), "專案結案失敗：%s" % result)
        return result

    def test_no_ask_before_the_project_is_closed(self):
        """**還沒結案就不問**——問了也沒東西可改善。"""
        self.make_work()
        self.coordinator.tick()
        count = self.conn.execute(
            "SELECT COUNT(*) AS n FROM tasks WHERE stage = ?",
            (workflow.STAGE_POST_CLOSE,)).fetchone()["n"]
        self.assertEqual(count, 0, "專案還沒結案就問了")

    def test_no_ask_while_new_work_is_running(self):
        """**專案曾經結案、又開了新工單 → 現在不問**（2026-11-26 實測修正）。

        `project_reviews.state = closed` 是**上一次**結案的狀態，
        它不會因為後來開了新需求／新工單而改回去。
        只看 state 會在**專案還在進行時**就發出「結案後的改善詢問」——
        時序錯了（實測：專案昨天結案、今天又開兩張工單就踩到）。

        判斷「真的結束了」要看**當下**：所有工單都 closed。
        """
        # 先讓專案真的結案一次。
        self._close_project()
        self.coordinator.tick()
        asked = self.conn.execute(
            "SELECT COUNT(*) AS n FROM tasks WHERE stage = ?",
            (workflow.STAGE_POST_CLOSE,)).fetchone()["n"]
        self.assertEqual(asked, 1, "應該問過一次")
        # 清掉那筆已派出的詢問單，模擬「問完但專案又開了新工單」。
        with store.tx(self.conn):
            self.conn.execute("DELETE FROM tasks WHERE stage = ?",
                              (workflow.STAGE_POST_CLOSE,))
        # 專案又開了新工單（狀態不是 closed）。
        self.coordinator.create_work("後來開的", "R-001", "又要做",
                                     [{"name": "later.txt"}], "")
        self.coordinator.tick()
        again = self.conn.execute(
            "SELECT COUNT(*) AS n FROM tasks WHERE stage = ?",
            (workflow.STAGE_POST_CLOSE,)).fetchone()["n"]
        self.assertEqual(again, 0, "專案還有未完成的工單就又問了")

    def test_the_ask_happens_after_closing(self):
        self._close_project()
        self.coordinator.tick()
        row = self.conn.execute(
            "SELECT * FROM tasks WHERE stage = ? AND status = 'open'",
            (workflow.STAGE_POST_CLOSE,)).fetchone()
        self.assertIsNotNone(row, "結案後沒有發出改善詢問")
        self.assertEqual(row["assigned_role"], "PLANNER",
                         "改善詢問不該給 PLANNER 以外的角色")

    def test_it_asks_only_once(self):
        """**問一次就夠了**——反覆問是騷擾。"""
        self._close_project()
        for _ in range(5):
            self.coordinator.tick()
        count = self.conn.execute(
            "SELECT COUNT(*) AS n FROM tasks WHERE stage = ?",
            (workflow.STAGE_POST_CLOSE,)).fetchone()["n"]
        self.assertEqual(count, 1, "改善詢問被重複發出了 %d 次" % count)

    def test_the_prompt_tells_planner_to_ask_the_user(self):
        """**關鍵**：提示詞要叫 PLANNER 去**問 USER**，不是叫它自己去做。

        這是 USER 的決定，不是引擎能替人做的。
        """
        self._close_project()
        self.coordinator.tick()
        row = self.conn.execute(
            "SELECT payload FROM outbox WHERE kind = 'dispatch' ORDER BY id DESC LIMIT 1"
        ).fetchone()
        text = row["payload"]
        self.assertIn("問 USER", text, "提示詞沒說要問 USER")
        self.assertIn("MCP 改善意見", text, "提示詞沒提 MCP 改善意見")
        self.assertIn("SKILL 的改善意見", text, "提示詞沒提 SKILL 改善意見")
        self.assertIn("新的 SKILL", text, "提示詞沒提新 SKILL")

    def test_the_prompt_says_all_three_are_optional(self):
        """**三個都可以不要**——硬做就是為了交差。"""
        self._close_project()
        self.coordinator.tick()
        row = self.conn.execute(
            "SELECT payload FROM outbox WHERE kind = 'dispatch' ORDER BY id DESC LIMIT 1"
        ).fetchone()
        self.assertIn("都可以不要", row["payload"],
                      "提示詞沒講明三個選項都可以不要")


class TestPostCloseAnswers(Harness):
    """**USER 的答案要進對的表**。"""

    def _answer(self, answers):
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
        task = self.conn.execute(
            "SELECT * FROM tasks WHERE stage = ? AND status = 'open'",
            (workflow.STAGE_PROJECT_REVIEW,)).fetchone()
        self.seed_log_review()
        self.coordinator.apply_project_review(
            task["id"], 1, "ses_planner", workflow.PR_COMPLETE, "達成",
            log_reconciliation=self.log_reconciliation_payload())
        self.coordinator.tick()
        ask = self.conn.execute(
            "SELECT * FROM tasks WHERE stage = ? AND status = 'open'",
            (workflow.STAGE_POST_CLOSE,)).fetchone()
        self.assertIsNotNone(ask, "沒有發出改善詢問")
        version = self.conn.execute(
            "SELECT version FROM post_close_reviews WHERE id = ?",
            (project.post_close_id(self.conn),)).fetchone()["version"]
        return self.coordinator.apply_post_close(
            ask["id"], int(version), "ses_planner", answers)

    def test_mcp_improvements_go_to_their_table(self):
        result = self._answer({
            "mcp_improvements": [
                {"target": "派工提示詞", "suggestion": "把 WI 也帶上", "reason": "拆單時重複踩坑",
                 "evidence_refs": ["E1"]},
            ],
            "declined": ["skill_improvements", "new_skill"],
        })
        self.assertTrue(result.get("ok"), "回報失敗：%s" % result)
        rows = self.conn.execute(
            "SELECT suggestion FROM engine_improvements WHERE review_id = ?",
            (project.current_code(self.conn),)).fetchall()
        self.assertEqual(len(rows), 1, "MCP 改善意見沒進表")
        self.assertIn("WI", rows[0]["suggestion"])

    def test_skill_improvements_go_to_their_table(self):
        result = self._answer({
            "skill_improvements": [
                {"skill": "pdf-crop", "target": "批次處理段",
                 "suggestion": "加上每批 100 頁的說明", "reason": "第一張單跑到一半爆記憶體",
                 "evidence_refs": ["E1"]},
            ],
            "declined": ["mcp_improvements", "new_skill"],
        })
        self.assertTrue(result.get("ok"), "回報失敗：%s" % result)
        rows = self.conn.execute(
            "SELECT skill, suggestion FROM skill_improvements WHERE review_id = ?",
            (project.current_code(self.conn),)).fetchall()
        self.assertEqual(len(rows), 1, "SKILL 改善意見沒進表")
        self.assertEqual(rows[0]["skill"], "pdf-crop")

    def test_new_skill_is_only_a_request(self):
        """**新 SKILL 只記需求**——生成要用 Claude Code 的 skill 工具，不是引擎的事。"""
        result = self._answer({
            "new_skill": {"name": "pdf-batch-crop", "purpose": "批次裁切型錄",
                          "source": "W-008 的做法", "evidence_refs": ["E1"]},
            "declined": ["mcp_improvements", "skill_improvements"],
        })
        self.assertTrue(result.get("ok"), "回報失敗：%s" % result)
        rows = self.conn.execute(
            "SELECT name, purpose FROM new_skill_requests WHERE review_id = ?",
            (project.current_code(self.conn),)).fetchall()
        self.assertEqual(len(rows), 1, "新 SKILL 需求沒進表")
        self.assertEqual(rows[0]["name"], "pdf-batch-crop")

    def test_what_the_user_refused_is_not_stored(self):
        """**USER 說不要的就不要存**——不能為了交差硬塞。"""
        self._answer({
            "mcp_improvements": [
                {"target": "派工", "suggestion": "改這樣", "reason": "理由",
                 "evidence_refs": ["E1"]},
            ],
            # skill_improvements 與 new_skill 都宣告不要 → 不要有紀錄
            "declined": ["skill_improvements", "new_skill"],
        })
        skill_count = self.conn.execute(
            "SELECT COUNT(*) AS n FROM skill_improvements").fetchone()["n"]
        new_count = self.conn.execute(
            "SELECT COUNT(*) AS n FROM new_skill_requests").fetchone()["n"]
        self.assertEqual(skill_count, 0, "USER 沒要的 SKILL 意見卻被存了")
        self.assertEqual(new_count, 0, "USER 沒要的新 SKILL 卻被存了")

    def test_nothing_at_all_is_valid(self):
        """**全部不要**——合法，但必須**宣告不要**（7.3b：分得出「不要」與「沒問」）。"""
        result = self._answer({
            "declined": ["mcp_improvements", "skill_improvements", "new_skill"],
        })
        self.assertTrue(result.get("ok"), "回報失敗：%s" % result)
        self.assertEqual(result["data"]["answers"], [], "空答案卻記了東西")
        self.assertEqual(
            ["mcp_improvements", "new_skill", "skill_improvements"],
            sorted(result["data"]["declined"]), "沒記下使用者不要哪幾類")

    def test_unknown_keys_are_ignored(self):
        """**多送的不理會**——避免塞垃圾進表。"""
        result = self._answer({
            "亂加的": [{"suggestion": "不該被存"}],
            "declined": ["mcp_improvements", "skill_improvements", "new_skill"],
        })
        self.assertTrue(result.get("ok"), "回報失敗：%s" % result)
        total = self.conn.execute(
            "SELECT (SELECT COUNT(*) FROM engine_improvements)"
            " + (SELECT COUNT(*) FROM skill_improvements)"
            " + (SELECT COUNT(*) FROM new_skill_requests) AS n").fetchone()["n"]
        self.assertEqual(total, 0, "不認得的 key 還被存進去了")

    def test_the_ask_is_marked_answered(self):
        self._answer({
            "declined": ["mcp_improvements", "skill_improvements", "new_skill"],
        })
        row = self.conn.execute(
            "SELECT state FROM post_close_reviews WHERE id = ?",
            (project.post_close_id(self.conn),)).fetchone()
        self.assertEqual(row["state"], workflow.PCR_ANSWERED,
                         "回報後沒有標成已回答")


class TestPostCloseIsReadable(Harness):
    """**產出要看得見**——寫進表沒人看等於沒寫。"""

    def test_the_cli_can_read_the_post_close_review(self):
        cli = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                           "fbf.py")
        env = dict(os.environ, FBF_PROJECT_ROOT=self.tmp)
        out = subprocess.run([sys.executable, cli, "review", "post-close"],
                             capture_output=True, text=True, env=env, cwd=self.tmp)
        self.assertEqual(out.returncode, 0, out.stderr)
        data = json.loads(out.stdout)
        self.assertTrue(data["ok"])
        for key in ("post_close_review", "mcp_improvements",
                    "skill_improvements", "new_skill_requests"):
            self.assertIn(key, data, "CLI 少回 %s" % key)

    def test_the_mcp_tool_exists(self):
        """**工具要註冊**——沒有工具，PLANNER 回報不了。"""
        from fbf_engine import mcp_server
        names = [tool["name"] for tool in mcp_server.TOOLS]
        self.assertIn("fbflow_report_post_close", names,
                      "沒有 fbflow_report_post_close 工具")


if __name__ == "__main__":
    unittest.main()
