"""**重規劃棒**（2026-12-31 完整規劃 §4.2）。

**這組測試守什麼**：
- **§4.2a 派工**：結案滿 3 張（且還有待辦工單）才派；未滿 3 張不派；
  **里程碑完成不受節流限制**。
- **§4.2b 交件契約**：交空動作又沒理由 → 退件 `replan.no_reason`；
  **任一筆動作失敗整批退回**（不准部分套用——查資料庫確認沒有半套寫入）。

**紅燈怎麼來的**：§4.2 之前引擎沒有 `replan` 這一根棒 →
派不到 task、也沒有交件方法可呼叫。
"""
from __future__ import annotations

import os
import shutil
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from fbf_engine import mcp_server, store, workflow  # noqa: E402
from tests.test_fbf_engine import HANDOFF, Harness  # noqa: E402


class ReplanHarness(Harness):
    """共用輔助：開工單、把工單走完（結案）、把工單留在待辦。"""

    def make_work(self, title="測試工單", depends_on=None, milestone_id=""):
        return self.coordinator.create_work(
            title, "R-001", "把東西做出來", [{"name": "out.txt"}],
            milestone_id, depends_on=depends_on)

    def close_work(self, work_id):
        """**把一張工單走完五棒、結案**。"""
        self.coordinator.tick()
        self.submit(workflow.DESIGN, self.design_payload(), "ses_thinker",
                    work_id=work_id)
        self.submit(workflow.ACCEPTANCE_DESIGN, self.acceptance_payload(),
                    "ses_planner", work_id=work_id)
        self.submit(workflow.BUILD, self.build_payload(), "ses_worker",
                    work_id=work_id)
        self.submit(workflow.VERIFY, self.verify_payload(), "ses_thinker",
                    work_id=work_id)
        self.submit(workflow.ADJUDICATE,
                    {"action": "close", "close_reason": "完成", "handoff": HANDOFF},
                    "ses_planner", work_id=work_id)

    def hold_in_backlog(self, work_id):
        """**把一張工單留在待辦**（標待人處理 → 引擎不派它、也不占席位）。

        **為什麼需要**：一張沒有依賴的待辦工單，下一趟 tick 就會被派出去
        （離開待辦狀態）→ 「還有待辦工單」這個條件永遠不成立。
        真實世界裡「還沒輪到、還在等」的工單就是這樣停在待辦的。
        """
        with store.tx(self.conn):
            self.conn.execute(
                "UPDATE works SET awaiting_human = 1, awaiting_reason = 'test-hold'"
                " WHERE id = ?", (work_id,))

    def replan_task(self, status="open"):
        return self.conn.execute(
            "SELECT * FROM tasks WHERE stage = ? AND status = ? ORDER BY id",
            (workflow.STAGE_REPLAN, status)).fetchone()

    def dispatch_text(self, task_id):
        row = self.conn.execute(
            "SELECT payload FROM outbox WHERE task_id = ? AND kind = 'dispatch'"
            " ORDER BY id DESC LIMIT 1", (task_id,)).fetchone()
        return str(row["payload"] or "") if row else ""

    def journal_ops(self, op):
        return self.conn.execute(
            "SELECT * FROM journal WHERE op = ? ORDER BY seq", (op,)).fetchall()

    def work_count(self):
        return int(self.conn.execute(
            "SELECT COUNT(*) AS n FROM works").fetchone()["n"])

    def dispatch_replan_bar(self, closes=3):
        """**走到「重規劃棒被派出來」為止**（先留一張待辦工單，再結案幾張）。"""
        self.hold_in_backlog(self.make_work("還在等的工單"))
        for _ in range(closes):
            self.close_work(self.make_work("做掉的一張"))
        task = self.replan_task()
        self.assertIsNotNone(task, "應該派重規劃棒")
        return task


class TestReplanDispatch(ReplanHarness):

    def test_three_closed_works_with_a_backlog_dispatch_the_replan_bar(self):
        """**結案滿 3 張且還有待辦 → 派重規劃棒**（規格 §4.2a）。"""
        task = self.dispatch_replan_bar(closes=3)
        self.assertEqual(workflow.STAGE_REPLAN, task["stage"])
        self.assertEqual("PLANNER", task["assigned_role"])
        self.assertEqual(1, len(self.journal_ops("replan.dispatch")))

    def test_fewer_than_three_closed_works_do_not_dispatch(self):
        """**未滿 3 張 → 不派**（規格 §4.2a 的節流）。"""
        self.hold_in_backlog(self.make_work("還在等的工單"))
        for _ in range(2):
            self.close_work(self.make_work("做掉的一張"))
        self.assertIsNone(self.replan_task(),
                          "只結案 2 張 → 不到節流門檻 → 不該派")

    def test_a_finished_milestone_dispatches_even_below_the_threshold(self):
        """**里程碑完成不受節流限制**（規格 §4.2a）：只結案 1 張也派。"""
        milestone_id = self.coordinator.create_milestone(
            1, "A", "第一段成果", ["R-001"])
        other_id = self.coordinator.create_milestone(
            2, "B", "第二段成果", ["R-001"])
        work_id = self.make_work("第一段的工單", milestone_id=milestone_id)
        self.hold_in_backlog(self.make_work("還在等的工單", milestone_id=other_id))
        self.close_work(work_id)
        self.coordinator.tick()
        review = self.conn.execute(
            "SELECT * FROM tasks WHERE stage = 'milestone_review' AND status = 'open'"
        ).fetchone()
        self.assertIsNotNone(review, "段底下的工單都結案了 → 應該派段末對照棒")
        result = self.coordinator.apply_milestone_review(
            review["id"], milestone_id, 1, review["assigned_session"],
            workflow.MS_CONTINUE, "達成")
        self.assertTrue(result["ok"], result)
        self.coordinator.tick()
        self.assertIsNotNone(self.replan_task(),
                             "里程碑完成 → 不受節流限制 → 應該派")

    def test_no_backlog_work_means_no_replan_bar(self):
        """**沒有待辦工單 → 不派**（沒東西可重排）。"""
        for _ in range(3):
            self.close_work(self.make_work("做掉的一張"))
        self.assertIsNone(self.replan_task(),
                          "所有工單都結案了 → 沒有待辦可重排 → 不該派")

    def test_the_prompt_carries_the_closed_summary_and_the_backlog(self):
        """**提示詞要帶剛結案摘要、待辦清單與前線**（規格 §4.2a）。"""
        task = self.dispatch_replan_bar(closes=3)
        text = self.dispatch_text(task["id"])
        self.assertIn("剛結案的工單", text)
        self.assertIn("待辦工單", text)
        self.assertIn("★前線", text)
        self.assertIn("可做動作", text)
        self.assertIn("一定要給 `reason`", text)  # 不調整要給理由
        self.assertIn("還在等的工單", text)

    def test_the_prompt_fits_the_budget(self):
        """**提示詞有硬上限**（`workflow.PROMPT_LIMIT`）——放不下就要精簡措辭。"""
        task = self.dispatch_replan_bar(closes=3)
        text = self.dispatch_text(task["id"])
        self.assertLess(len(text), workflow.PROMPT_LIMIT,
                        "重規劃棒 %d 字 → 超過上限 %d"
                        % (len(text), workflow.PROMPT_LIMIT))


class TestReplanSubmission(ReplanHarness):

    def test_empty_actions_without_a_reason_is_rejected(self):
        """**空動作又沒理由 → 退件 `replan.no_reason`**（規格 §4.2b）。"""
        task = self.dispatch_replan_bar()
        with self.assertRaises(workflow.GuardRejection) as ctx:
            self.coordinator.complete_replan(
                task["id"], task["assigned_session"], {"actions": [], "reason": ""})
        self.assertEqual(workflow.GAP_REPLAN_NO_REASON, ctx.exception.code)

    def test_empty_actions_with_a_reason_passes(self):
        """**空動作＋有理由 → 通過**（看過了、不調整也是裁決）。"""
        task = self.dispatch_replan_bar()
        result = self.coordinator.complete_replan(
            task["id"], task["assigned_session"],
            {"actions": [], "reason": "看完剛結案的內容，現有工單還合用"})
        self.assertEqual(0, result["action_count"])
        self.assertEqual(1, len(self.journal_ops("replan.done")))

    def test_a_failed_action_rolls_the_whole_batch_back(self):
        """**任一筆失敗整批退回**（規格 §4.2b）——不准部分套用。"""
        task = self.dispatch_replan_bar()
        before = self.work_count()
        with self.assertRaises(workflow.GuardRejection) as ctx:
            self.coordinator.complete_replan(task["id"], task["assigned_session"], {
                "actions": [
                    {"kind": "create", "title": "第一筆（會成功）",
                     "requirement_id": "R-001", "content": "做出來",
                     "expected_outputs": [{"name": "out.txt"}]},
                    {"kind": "create", "title": "第二筆（會失敗）",
                     "requirement_id": "R-999", "content": "做出來",
                     "expected_outputs": []},
                ]})
        self.assertEqual(workflow.GAP_REQUIREMENT_UNKNOWN, ctx.exception.code)
        self.assertIn("第 2 筆", ctx.exception.message,
                      "退件說明要指名第幾筆")
        self.assertIn("requirement.unknown", ctx.exception.message,
                      "退件說明要指名哪個缺口代碼")
        self.assertIn("整批退回", ctx.exception.message)
        self.assertEqual(before, self.work_count(),
                         "整批 rollback → 連第一筆都不該套用")
        self.assertEqual([], self.journal_ops("replan.done"))

    def test_a_cancel_action_cancels_the_work(self):
        """**`cancel` 動作＝純取消**（規格 §4.2b，語意見 §4.3a）。"""
        task = self.dispatch_replan_bar()
        target = self.make_work("不做了")
        result = self.coordinator.complete_replan(
            task["id"], task["assigned_session"], {
                "actions": [{"kind": "cancel", "work_id": target,
                             "reason": "需求改變了，這張單不用做"}]})
        self.assertEqual(1, result["action_count"])
        row = self.conn.execute(
            "SELECT superseded_by, supersede_reason FROM works WHERE id = ?",
            (target,)).fetchone()
        self.assertEqual("[]", row["superseded_by"])
        self.assertEqual("需求改變了，這張單不用做", row["supersede_reason"])

    def test_a_successful_batch_is_applied_and_journalled(self):
        """**整批通過 → 動作真的套用、`replan.done` 有紀錄**（規格 §4.2b）。"""
        task = self.dispatch_replan_bar()
        before = self.work_count()
        result = self.coordinator.complete_replan(
            task["id"], task["assigned_session"], {
                "actions": [
                    {"kind": "create", "title": "補一張工單",
                     "requirement_id": "R-001", "content": "做出來",
                     "expected_outputs": [{"name": "out.txt"}]},
                ]})
        self.assertEqual(1, result["action_count"])
        self.assertEqual(before + 1, self.work_count())
        rows = self.journal_ops("replan.done")
        self.assertEqual(1, len(rows))
        self.assertIn("補一張工單", str(rows[0]["detail"]))


class TestReplanTools(unittest.TestCase):
    """**MCP 工具層**：`fbflow_replan_complete` 要真的能呼叫、缺口代碼原樣回來。"""

    PLANNER = "ses_mcp_planner"

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="fbf-replan-mcp-")
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self._old_root = os.environ.get(mcp_server.ENV_PROJECT_ROOT)
        os.environ[mcp_server.ENV_PROJECT_ROOT] = self.tmp
        self.addCleanup(self._restore_env)
        self.server = mcp_server.MCPServer(resident=False)
        self.addCleanup(self.server.close)
        seed = store.connect(self.tmp)
        store.init_db(seed)
        seed.close()
        self.coordinator = self.server.coordinator_for(self.tmp)
        self.conn = self.coordinator.conn
        with store.tx(self.conn):
            self.conn.execute(
                "INSERT INTO roles(role, short_name, session_id, agent, status,"
                " project_code, workdir, created_at)"
                " VALUES (?,?,NULL,'opencode','active','','',?)",
                ("PLANNER", "P1", store.now()))
            self.conn.execute(
                "INSERT INTO requirements(id, text, success_criterion, confirmed_at,"
                " premortem, created_at) VALUES (?,?,?,?,?,?)",
                ("R-001", "做出可驗收的產物", "產物存在且雜湊相符", store.now(),
                 "[]", store.now()))
        self.call("fbflow_register", {"role": "PLANNER", "short_name": "P1"},
                  self.PLANNER)
        self.task_id = self._make_replan_task()

    def _restore_env(self):
        if self._old_root is None:
            os.environ.pop(mcp_server.ENV_PROJECT_ROOT, None)
        else:
            os.environ[mcp_server.ENV_PROJECT_ROOT] = self._old_root

    def call(self, name, args, session):
        params = {"_meta": {mcp_server.META_SESSION_KEY: session}}
        return self.server.call_tool(name, args, params)

    def _make_replan_task(self):
        with store.tx(self.conn):
            task_id = store.next_id(self.conn, "tasks", "T", 6)
            self.conn.execute(
                store.SQL_TASK_INSERT_WORK_ONLY,
                (task_id, None, workflow.STAGE_REPLAN, self.PLANNER,
                 "PLANNER", store.now(), store.now()))
        return task_id

    def test_the_tool_is_in_the_tool_table(self):
        """**交件工具要在 `TOOLS` 裡**（`tools/list` 的來源）。"""
        names = [tool["name"] for tool in mcp_server.TOOLS]
        self.assertIn("fbflow_replan_complete", names)

    def test_empty_actions_without_a_reason_returns_the_gap_code(self):
        """**缺口代碼原樣回給角色**（角色才改得對）。"""
        result = self.call("fbflow_replan_complete",
                           {"task_id": self.task_id, "actions": [], "reason": ""},
                           self.PLANNER)
        self.assertFalse(result["ok"])
        self.assertEqual(workflow.GAP_REPLAN_NO_REASON, result["code"])

    def test_a_valid_submission_succeeds(self):
        """**守衛都過 → 工具回 ok**。"""
        result = self.call("fbflow_replan_complete",
                           {"task_id": self.task_id, "actions": [],
                            "reason": "看完剛結案的內容，現有工單還合用"},
                           self.PLANNER)
        self.assertTrue(result["ok"], result.get("message"))
        self.assertEqual(0, result["data"]["action_count"])

    def test_only_the_planner_may_submit(self):
        """**重規劃棒是規劃者的活**→ 工作者呼叫要被擋。"""
        result = self.call("fbflow_replan_complete",
                           {"task_id": self.task_id, "actions": [],
                            "reason": "我不管這件事"},
                           "ses_someone_else")
        self.assertFalse(result["ok"])


if __name__ == "__main__":
    unittest.main()
