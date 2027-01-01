"""**資料投放偵測與補驗棒**（2025-12-31 完整規劃 §5.4a／§5.4b／§5.4c）。

**規格寫死的流程**：手工準備票開票時可以填 `input_path`（資料要放的相對路徑）
→ 人把資料放進去 → **引擎偵測到檔案就自動解決那張票** → 引用那張票的條款
要用真資料重驗一次（**補驗棒**）→ 結果寫回驗收紀錄（新一輪）；
不合格**不重開已結案的工單**，改開問題單給規劃者裁決。

**這個檔守五件事**（規格 §14.4 的 5.4 案例）：

1. **投放路徑含上層目錄（或絕對路徑）→ 開票退件** `ticket.input_path_invalid`。
2. **檔案出現 → 票自動解決並留痕**（`ticket.input_detected`）。
3. **空檔案不觸發**（還在寫呢 → 不算投放）。
4. **補驗結果寫回新輪次**（不是覆蓋舊結果）。
5. **補驗失敗 → 開問題單，而且不重開已結案的工單**。

全程用**暫存專案**，不碰任何真實專案資料。
"""
from __future__ import annotations

import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from fbf_engine import engine, mcp_server, store, workflow  # noqa: E402
from tests.test_fbf_engine import HANDOFF, Harness, human_doc  # noqa: E402
from tests.test_mcp_server import MCPHarness  # noqa: E402

#: 資料要放的相對路徑（**專案根內**）。
DATA_PATH = "data/sample.csv"


class DetectionHarness(Harness):
    """共用輔助：開手工準備票、放資料、跑完整流程。"""

    def make_ticket(self, input_path=DATA_PATH, ticket_type="task"):
        """開一張手工準備票（**需求沒地圖 → 引擎自動建一張**）。"""
        return engine.create_ticket(
            self.conn, "", ticket_type, "要人給的資料", "資料放哪裡？",
            session_id="ses_planner", input_path=input_path,
            requirement_id="R-001")

    def drop_data(self, rel=DATA_PATH, content="id,value\n1,ok\n"):
        """把資料放進專案根目錄（**投放**）。"""
        full = os.path.join(self.tmp, *rel.split("/"))
        os.makedirs(os.path.dirname(full), exist_ok=True)
        with open(full, "w", encoding="utf-8") as fh:
            fh.write(content)
        return full

    def ticket_row(self, ticket_id):
        return self.conn.execute(
            "SELECT * FROM decision_tickets WHERE id = ?",
            (ticket_id,)).fetchone()

    def journal_ops(self, op):
        return self.conn.execute(
            "SELECT * FROM journal WHERE op = ? ORDER BY seq", (op,)).fetchall()

    def manual_check(self, check_id="AC-01", ticket_id=""):
        """一條**要人給資料**的待人測條款（引用手工準備票）。"""
        return {
            "id": check_id,
            "requirement_id": "R-001",
            "method": "用投放的資料跑一次，比對結果與手算值一致",
            "scope": "投放的資料",
            "threshold": "結果一致",
            "evidence": "out.txt",
            "required": True,
            "execution_kind": "manual",
            "manual_needs": "一份可用的測試資料",
            "manual_how": "把資料放進去，跑一次，看結果",
            "needs_user": "這條需求要的那份資料",
            "input_ticket_id": ticket_id,
            # **10.9.12：要人給資料的條款 → 必須附決策文件**。
            "human_doc": human_doc(),
        }

    def test_check(self, check_id="AC-02"):
        """一條**自己造得出資料**的一般條款（正常驗收會跑它）。"""
        return {
            "id": check_id,
            "requirement_id": "R-001",
            "method": "跑本機暫存資料庫的查詢並比對結果",
            "scope": "本機暫存 SQLite",
            "threshold": "結果一致",
            "evidence": "out.txt",
            "required": True,
            "execution_kind": "test",
            "needs_user": "",
        }

    def close_work_with_ticket(self, ticket_id):
        """**走完一張單**（其中一條引用手工準備票）→ 結案。"""
        self.make_work()
        self.coordinator.tick()
        self.submit(workflow.DESIGN, self.design_payload(), "ses_thinker")
        payload = self.acceptance_payload()
        payload["checks"] = [self.manual_check(ticket_id=ticket_id),
                             self.test_check()]
        self.submit(workflow.ACCEPTANCE_DESIGN, payload, "ses_planner")
        self.submit(workflow.BUILD, self.build_payload(), "ses_worker")
        verify = self.verify_payload()
        verify["results"] = [{
            "id": "AC-02", "status": "PASS", "reason": "結果一致",
            "evidence": {"path": "out.txt",
                         "size": store.file_fingerprint(
                             os.path.join(self.tmp, "out.txt"))[0],
                         "sha256": store.file_fingerprint(
                             os.path.join(self.tmp, "out.txt"))[1]}}]
        self.submit(workflow.VERIFY, verify, "ses_thinker")
        self.submit(workflow.ADJUDICATE,
                    {"action": "close", "close_reason": "完成", "handoff": HANDOFF},
                    "ses_planner")

    def reverify_task(self):
        return self.conn.execute(
            "SELECT * FROM tasks WHERE stage = ? AND status = 'open'",
            (workflow.STAGE_REVERIFY,)).fetchone()

    def results_of(self, work_id="W-001"):
        return self.conn.execute(
            "SELECT * FROM results WHERE work_id = ? ORDER BY round, check_id",
            (work_id,)).fetchall()


class TestInputPathGuard(DetectionHarness):
    """**路徑安全**（規格 §5.4a）。"""

    def test_投放路徑含上層目錄被退(self):
        """`..` → 開票退件 `ticket.input_path_invalid`。"""
        with self.assertRaises(workflow.GuardRejection) as ctx:
            self.make_ticket(input_path="../outside.csv")
        self.assertEqual(workflow.GAP_TICKET_INPUT_PATH_INVALID,
                         ctx.exception.code)

    def test_投放路徑是絕對路徑被退(self):
        """絕對路徑 → 一樣退回（只接受專案根內的相對路徑）。"""
        with self.assertRaises(workflow.GuardRejection) as ctx:
            self.make_ticket(input_path="/etc/passwd")
        self.assertEqual(workflow.GAP_TICKET_INPUT_PATH_INVALID,
                         ctx.exception.code)

    def test_合法的相對路徑開得起來(self):
        """相對路徑 → 開票成功，而且路徑有記下來。"""
        result = self.make_ticket()
        row = self.ticket_row(result["ticket_id"])
        self.assertEqual(DATA_PATH, row["input_path"])
        self.assertEqual("task", row["type"])


class TestInputDetection(DetectionHarness):
    """**投放偵測**（規格 §5.4b）。"""

    def test_檔案出現自動解決票並留痕(self):
        """**檔案存在且大小大於 0 → 票自動解決**，journal 有紀錄。"""
        ticket = self.make_ticket()
        self.drop_data()
        self.coordinator.tick()
        row = self.ticket_row(ticket["ticket_id"])
        self.assertEqual("resolved", row["status"])
        self.assertIn("偵測到投放檔案", row["answer"])
        self.assertIn(DATA_PATH, row["answer"])
        self.assertTrue(row["resolved_at"], "resolved_at 要寫現在")
        ops = self.journal_ops("ticket.input_detected")
        self.assertEqual(1, len(ops), "journal 要記 ticket.input_detected")

    def test_空檔案不觸發(self):
        """**空檔案不算投放**（還在寫呢）→ 票還是開著的。"""
        ticket = self.make_ticket()
        self.drop_data(content="")
        self.coordinator.tick()
        row = self.ticket_row(ticket["ticket_id"])
        self.assertEqual("open", row["status"])
        self.assertEqual([], self.journal_ops("ticket.input_detected"))

    def test_檔案還沒放不觸發(self):
        """檔案還沒放 → 票還是開著的。"""
        ticket = self.make_ticket()
        self.coordinator.tick()
        row = self.ticket_row(ticket["ticket_id"])
        self.assertEqual("open", row["status"])

    def test_沒有投放路徑的票不觸發(self):
        """**沒填 `input_path` → 不啟用投放偵測**（靠人用解決工具登記）。"""
        ticket = engine.create_ticket(
            self.conn, "", "task", "要人給的資料", "資料放哪裡？",
            session_id="ses_planner", requirement_id="R-001")
        self.drop_data()
        self.coordinator.tick()
        row = self.ticket_row(ticket["ticket_id"])
        self.assertEqual("open", row["status"])


class TestReverify(DetectionHarness):
    """**補驗棒**（規格 §5.4c）。"""

    def _prepare(self):
        """**準備到「票已解決、單已結案」** → 回票編號。"""
        ticket = self.make_ticket()
        self.close_work_with_ticket(ticket["ticket_id"])
        self.drop_data()
        self.coordinator.tick()
        return ticket

    def test_票解決了就派補驗棒(self):
        """**票解決 → 派補驗棒**（給思考者）。"""
        self._prepare()
        task = self.reverify_task()
        self.assertIsNotNone(task, "應該派補驗棒")
        self.assertEqual(workflow.STAGE_REVERIFY, task["stage"])
        self.assertEqual("THINKER", task["assigned_role"])

    def test_補驗結果寫回新輪次(self):
        """**結果寫回 `results` 表、輪次＝現有最大輪次加一**。"""
        self._prepare()
        task = self.reverify_task()
        result = self.coordinator.complete_reverify(
            task["id"], task["assigned_session"], {"results": [{
                "id": "AC-01", "status": "PASS", "reason": "用投放資料驗過了",
                "evidence": {"path": "out.txt",
                             "size": store.file_fingerprint(
                                 os.path.join(self.tmp, "out.txt"))[0],
                             "sha256": store.file_fingerprint(
                                 os.path.join(self.tmp, "out.txt"))[1]}}]})
        self.assertEqual(2, result["round"], "新結果要寫在第 2 輪")
        rows = self.results_of()
        by_check = {(row["check_id"], row["round"]): row["status"]
                    for row in rows}
        self.assertEqual("PASS", by_check.get(("AC-01", 2)))
        self.assertEqual("PASS", by_check.get(("AC-02", 1)),
                         "舊輪次的結果不准被蓋掉")

    def test_補驗失敗開問題單且不重開已結案工單(self):
        """**不合格 → 開問題單**；**已結案的工單不重開**（規格 §5.4c）。"""
        self._prepare()
        task = self.reverify_task()
        result = self.coordinator.complete_reverify(
            task["id"], task["assigned_session"], {"results": [{
                "id": "AC-01", "status": "FAIL", "reason": "投放資料跟預期不符",
                "evidence": {"path": "out.txt",
                             "size": store.file_fingerprint(
                                 os.path.join(self.tmp, "out.txt"))[0],
                             "sha256": store.file_fingerprint(
                                 os.path.join(self.tmp, "out.txt"))[1]}}]})
        self.assertTrue(result["issue_id"], "不合格要開問題單")
        issue = self.conn.execute(
            "SELECT * FROM issues WHERE id = ?",
            (result["issue_id"],)).fetchone()
        self.assertIsNotNone(issue)
        self.assertEqual("needs_decision", issue["trigger_kind"])
        self.assertIn("AC-01", issue["problem"])
        self.assertIn("out.txt", issue["problem"], "問題描述要寫證據在哪")
        # **不重開已結案的工單**。
        work = self.conn.execute(
            "SELECT state FROM works WHERE id = 'W-001'").fetchone()
        self.assertEqual(workflow.CLOSED, work["state"])

    def test_補驗交錯條款被退(self):
        """**結果要對得上這一棒要補驗的條款**——交錯條款 → 退件。"""
        self._prepare()
        task = self.reverify_task()
        with self.assertRaises(workflow.GuardRejection) as ctx:
            self.coordinator.complete_reverify(
                task["id"], task["assigned_session"], {"results": [{
                    "id": "AC-99", "status": "PASS", "reason": "不是這條",
                    "evidence": {"path": "out.txt",
                                 "size": store.file_fingerprint(
                                     os.path.join(self.tmp, "out.txt"))[0],
                                 "sha256": store.file_fingerprint(
                                     os.path.join(self.tmp, "out.txt"))[1]}}]})
        self.assertEqual(workflow.GAP_RESULT_MISSING, ctx.exception.code)

    def test_補驗提示詞帶著票與條款而且放得下(self):
        """**提示詞要帶票的事實紀錄、條款定義、原驗收結果**，且不爆上限。"""
        self._prepare()
        task = self.reverify_task()
        row = self.conn.execute(
            "SELECT payload FROM outbox WHERE task_id = ? AND kind = 'dispatch'"
            " ORDER BY id DESC LIMIT 1", (task["id"],)).fetchone()
        text = str(row["payload"] or "")
        self.assertIn(DATA_PATH, text)
        self.assertIn("AC-01", text)
        self.assertIn("原驗收結果", text, "提示詞要帶原驗收結果")
        self.assertIn("怎麼驗", text, "提示詞要帶條款定義")
        self.assertLess(len(text), workflow.PROMPT_LIMIT,
                        "補驗棒 %d 字 → 超過上限 %d"
                        % (len(text), workflow.PROMPT_LIMIT))


class TestReverifyTool(unittest.TestCase):
    """**MCP 工具面**：`fbflow_reverify_complete`（規格 §5.4c）。

    補驗結果要交得回來——**代理是用這個工具交的**，所以工具面也要真的能走。
    """

    def setUp(self):
        self.harness = MCPHarness("runTest")
        self.harness.setUp()
        self.addCleanup(self.harness.doCleanups)
        self.conn = self.harness.conn
        self.coordinator = self.harness.coordinator
        self.tmp = self.harness.tmp
        self.harness.bind_all()

    def _task(self, work_id, stage):
        return self.conn.execute(
            "SELECT * FROM tasks WHERE work_id = ? AND stage = ? AND status = 'open'",
            (work_id, stage)).fetchone()

    def _version(self, work_id):
        row = self.conn.execute(
            "SELECT version FROM works WHERE id = ?", (work_id,)).fetchone()
        return int(row["version"])

    def _submit(self, work_id, stage, payload, session):
        task = self._task(work_id, stage)
        self.assertIsNotNone(task, "找不到 %s 階段的待辦" % stage)
        result = self.coordinator.submit_work(
            task["id"], work_id, self._version(work_id), session, stage,
            payload, "msg-%s" % stage)
        self.coordinator.tick()
        return result

    def test_the_tool_is_registered_with_its_schema(self):
        """**工具要註冊**，參數白名單與必填欄位要寫死。"""
        tool = next((item for item in mcp_server.TOOLS
                     if item["name"] == "fbflow_reverify_complete"), None)
        self.assertIsNotNone(tool, "少了 fbflow_reverify_complete")
        self.assertEqual({"task_id", "results"}, set(tool["allowed"]))
        self.assertEqual({"task_id", "results"}, set(tool["required"]))

    def test_the_tool_writes_the_result_back(self):
        """**走工具交補驗結果** → 結果寫回驗收紀錄（新一輪）。"""
        ticket = engine.create_ticket(
            self.conn, "", "task", "要人給的資料", "資料放哪裡？",
            session_id="ses_planner", input_path=DATA_PATH,
            requirement_id="R-001")
        work_id = self.coordinator.create_work(
            "測試工單", "R-001", "內容", [{"path": "out.txt"}])
        self.coordinator.tick()
        self._submit(work_id, workflow.DESIGN, {
            "solutions": [
                {"priority": "fastest", "subagent_context_id": "ctx-a",
                 "approach": "改 app/web/a.html 做出來",
                 "cost": "低", "change_scope": "小", "effort": "少", "risk": "低",
                 "verifiable_by": "跑測試", "reuses": "無"},
                {"priority": "best", "subagent_context_id": "ctx-b",
                 "approach": "改 app/web/b.html 做出來",
                 "cost": "高", "change_scope": "大", "effort": "多", "risk": "中",
                 "verifiable_by": "跑測試", "reuses": "無"}],
            "design_note": "設計說明", "handoff": HANDOFF}, "ses_thinker")
        self._submit(work_id, workflow.ACCEPTANCE_DESIGN, {
            "selection": {"solution_id": "ctx-a", "reason": "成本最小",
                          "rejected_because": ["成本較高"]},
            "checks": [{
                "id": "AC-01", "requirement_id": "R-001",
                "method": "用投放的資料跑一次，比對結果與手算值一致",
                "scope": "投放的資料", "threshold": "結果一致",
                "evidence": "out.txt", "required": True,
                "execution_kind": "manual", "manual_needs": "一份測試資料",
                "manual_how": "放資料、跑一次、看結果",
                "needs_user": "這條需求要的那份資料",
                "input_ticket_id": ticket["ticket_id"],
                # **10.9.12：要人給資料的條款 → 必須附決策文件**。
                "human_doc": human_doc()}],
            "handoff": HANDOFF}, "ses_planner")
        # **把資料放進去 → 票自動解決 → 派補驗棒**。
        full = os.path.join(self.tmp, *DATA_PATH.split("/"))
        os.makedirs(os.path.dirname(full), exist_ok=True)
        with open(full, "w", encoding="utf-8") as fh:
            fh.write("id,value\n1,ok\n")
        # **先把這張單走完（施工 → 驗收 → 結案）**——補驗是給「已結案或
        # 驗收已完成」的單用的。
        out = os.path.join(self.tmp, "out.txt")
        with open(out, "w", encoding="utf-8") as fh:
            fh.write("產物\n")
        size, digest = store.file_fingerprint(out)
        self._submit(work_id, workflow.BUILD, {
            "outputs": [{"path": "out.txt", "size": size, "sha256": digest}],
            "done": ["做了"], "unfinished": [], "selfcheck": "跑過測試",
            "cases_ran": 0, "handoff": HANDOFF}, "ses_worker")
        self._submit(work_id, workflow.VERIFY, {
            "results": [], "cases_ran": 0, "handoff": HANDOFF}, "ses_thinker")
        self._submit(work_id, workflow.ADJUDICATE, {
            "action": "close", "close_reason": "完成", "handoff": HANDOFF},
            "ses_planner")
        self.coordinator.tick()
        task = self.conn.execute(
            "SELECT * FROM tasks WHERE stage = ? AND status = 'open'",
            (workflow.STAGE_REVERIFY,)).fetchone()
        self.assertIsNotNone(task, "應該派補驗棒")
        result = self.harness.call("fbflow_reverify_complete", {
            "task_id": task["id"], "results": [{
                "id": "AC-01", "status": "PASS", "reason": "用投放資料驗過了",
                "evidence": {"path": "out.txt", "size": size,
                             "sha256": digest}}]},
            session="ses_thinker")
        self.assertTrue(result.get("ok"), "交件失敗：%s" % result)
        self.assertEqual(1, result["data"]["round"],
                         "補驗結果寫在第 1 輪（原工單沒有驗收結果）")


if __name__ == "__main__":
    unittest.main()
