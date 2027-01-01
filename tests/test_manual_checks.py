"""**待人測（manual）驗收條款**（2026-12-24 DEC-053）。

**病根**：有些驗收**需要真實資源**才能做——真實收信匣、SMTP 帳號密碼、
第三方 API 金鑰。這類條款寫成必驗 check，在開發過程中根本跑不成
→ verify 報錯 → 整條工作流被逼停下來。

**使用者裁決 2026-12-24**：「這種測試可以在功能都完成後，由人來測試；
寫在開發過程中會導致工作流發生錯誤，也被逼停下來」。

**這個檔守四件事**：

1. **宣告要說清楚**：待人測條款必須寫 `manual_needs`（要備什麼真實資源）。
2. **不擋流程**：待人測條款不要求交結果、不計入總判 → 不會卡住施工與結案。
3. **不准假綠燈**：agent 自己交上來的 PASS 會被忽略（人根本還沒測）。
4. **人測有回路**：人測完用 `fbflow manual resolve` 記結果；
   failed → 總判 fail → 里程碑追溯攔下來。
"""
from __future__ import annotations

import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from fbf_engine import mcp_server, workflow  # noqa: E402
from tests.test_fbf_engine import HANDOFF, Harness, human_doc  # noqa: E402


def manual_check(check_id="AC-02", **over):
    """一條待人測條款（需要真實資源 → 開發流程不判定）。"""
    item = {
        "id": check_id,
        "requirement_id": "R-001",
        "method": "用真實信箱收一封信",
        "scope": "寄信模組",
        "threshold": "收到信",
        "evidence": "寄測試信（由人測時補截圖）",
        "required": True,
        "execution_kind": "manual",
        "manual_needs": "一個可收信的信箱（密碼走環境變數，不寫進正本）",
        "manual_how": "在後台按「寄測試信」，確認收件匣收到",
        # **要不要人給關鍵資料**（2026-12-25 DEC-058）：待人測條款本來就
        # 寫明了要人給什麼 → 這裡填空字串（＝已宣告過）。
        "needs_user": "",
        # **10.9.12：待人測條款也要附決策文件**（要人拍板 → 文件寫清楚）。
        "human_doc": human_doc(),
    }
    item.update(over)
    return item


class ManualHarness(Harness):
    """共用輔助：看**最近一筆提交**的缺口代碼。"""

    def last_gaps(self):
        row = self.conn.execute(
            "SELECT gaps FROM submissions ORDER BY id DESC LIMIT 1").fetchone()
        return (row["gaps"] or "") if row else ""


class TestManualDeclaration(ManualHarness):
    """第 1 件事：宣告要說清楚「需要什麼真實資源」。"""

    def _design(self):
        self.make_work()
        self.coordinator.tick()
        self.submit(workflow.DESIGN, self.design_payload(), "ses_thinker")

    def test_待人測條款沒寫manual_needs被擋(self):
        self._design()
        payload = self.acceptance_payload()
        payload["checks"] = [manual_check(manual_needs="")]
        self.submit(workflow.ACCEPTANCE_DESIGN, payload, "ses_planner")
        self.assertIn(workflow.GAP_CHECK_MANUAL_NEEDS_MISSING, self.last_gaps())

    def test_寫了manual_needs就收(self):
        self._design()
        payload = self.acceptance_payload()
        payload["checks"] = [manual_check()]
        self.submit(workflow.ACCEPTANCE_DESIGN, payload, "ses_planner")
        checks = workflow.current_checks(self.conn, "W-001")
        self.assertEqual(checks["AC-02"]["execution_kind"], "manual")
        self.assertIn("信箱", checks["AC-02"]["manual_needs"])
        self.assertIn("寄測試信", checks["AC-02"]["manual_how"])

    def test_未知種類還是照舊當test(self):
        """舊的填法不能因此壞掉——不认识的種類退回 test。"""
        self._design()
        payload = self.acceptance_payload()
        payload["checks"] = [manual_check(execution_kind="真人測")]
        self.submit(workflow.ACCEPTANCE_DESIGN, payload, "ses_planner")
        checks = workflow.current_checks(self.conn, "W-001")
        self.assertEqual(checks["AC-02"]["execution_kind"], "test")


class TestManualDoesNotBlockFlow(ManualHarness):
    """第 2 件事：待人測條款不擋流程。"""

    def _to_build(self, checks=None):
        """跑到**施工完成**（檔案 out.txt 才存在，驗收才有證據可用）。"""
        self.make_work()
        self.coordinator.tick()
        self.submit(workflow.DESIGN, self.design_payload(), "ses_thinker")
        payload = self.acceptance_payload()
        if checks is not None:
            payload["checks"] = checks
        self.submit(workflow.ACCEPTANCE_DESIGN, payload, "ses_planner")
        manual_only = all(c.get("execution_kind") == "manual" for c in payload["checks"])
        build = self.build_payload(
            cases_ran=0 if manual_only else 3,
            execution_kind="manual" if manual_only else "test")
        self.submit(workflow.BUILD, build, "ses_worker")
        return payload

    def test_verify不用替待人測條款交結果(self):
        """只交機器可驗的那條 → 待人測條款不該造成 `result.missing`。"""
        self._to_build(checks=[self.acceptance_payload()["checks"][0], manual_check()])
        verify = self.verify_payload()
        verify["results"] = [r for r in verify["results"] if r["id"] == "AC-01"]
        self.submit(workflow.VERIFY, verify, "ses_thinker")
        self.assertNotIn(workflow.GAP_RESULT_MISSING, self.last_gaps())

    def test_agent替待人測條款交PASS會被忽略(self):
        """**假綠燈的入口要封死**：人還沒測，agent 不能自己標通過。"""
        self._to_build(checks=[self.acceptance_payload()["checks"][0], manual_check()])
        verify = self.verify_payload()
        verify["results"].append({
            "id": "AC-02", "status": "PASS", "reason": "看起來可以",
            "evidence": {"path": "out.txt", "size": 5, "sha256": "x"}})
        self.submit(workflow.VERIFY, verify, "ses_thinker")
        results = workflow.results_for(self.conn, "W-001")
        self.assertNotIn("AC-02", results, "待人測條款不該有 agent 交的結果")
        # 痕跡要留下來（人要知道有 agent 想把它標掉）。
        row = self.conn.execute(
            "SELECT COUNT(*) AS n FROM journal WHERE op = 'check.manual_result_ignored'"
        ).fetchone()
        self.assertEqual(int(row["n"]), 1)

    def test_整張單都是待人測也能走完流程(self):
        """沒有任何可在開發流程中跑的判準時，**不該把流程卡死**。"""
        self._to_build(checks=[manual_check(check_id="AC-01")])
        # 施工：案例數 0（沒有東西可跑）→ 不該被 `cases_ran.zero` 擋。
        self.assertNotIn(workflow.GAP_CASES_ZERO, self.last_gaps())
        # 驗收：不交任何結果（那條是待人測）。
        verify = self.verify_payload()
        verify["results"] = []
        verify["cases_ran"] = 0
        self.submit(workflow.VERIFY, verify, "ses_thinker")
        self.assertNotIn(workflow.GAP_RESULT_MISSING, self.last_gaps())
        # 總判：required 的條款全是待人測 → 功能完成、驗收待人 → pass。
        self.assertEqual(workflow.compute_verdict(self.conn, "W-001"), "pass")

    def test_待人測不影響其他條款的判定(self):
        """機器可驗的那條 FAIL → 總判照樣 fail（待人測不蓋掉真的失敗）。"""
        self._to_build(checks=[self.acceptance_payload()["checks"][0], manual_check()])
        verify = self.verify_payload(status="FAIL")
        self.submit(workflow.VERIFY, verify, "ses_thinker")
        self.assertEqual(workflow.compute_verdict(self.conn, "W-001"), "fail")


class TestHumanResolvesManual(ManualHarness):
    """第 3、4 件事：人測有回路。"""

    def _with_manual(self):
        self.make_work()
        self.coordinator.tick()
        self.submit(workflow.DESIGN, self.design_payload(), "ses_thinker")
        payload = self.acceptance_payload()
        payload["checks"] = [manual_check(check_id="AC-01")]
        self.submit(workflow.ACCEPTANCE_DESIGN, payload, "ses_planner")
        return "AC-01"

    def test_待人測清單列得出來(self):
        check_id = self._with_manual()
        pending = workflow.pending_manual_checks(self.conn, "W-001")
        self.assertEqual([c["id"] for c in pending], [check_id])
        self.assertIn("信箱", pending[0]["needs"])
        project = workflow.project_manual_tests(self.conn)
        self.assertEqual([c["work_id"] for c in project], ["W-001"])

    def test_人測通過後從清單消失且算過(self):
        check_id = self._with_manual()
        result = workflow.resolve_manual_check(
            self.conn, "W-001", check_id, "passed", note="收到信了")
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["verdict"], "pass")
        self.assertEqual(workflow.pending_manual_checks(self.conn, "W-001"), [])
        self.assertEqual(workflow.project_manual_tests(self.conn), [])

    def test_人測不通過總判變fail(self):
        """人測失敗不是「已知的失敗」就算了——它要把流程攔下來。"""
        check_id = self._with_manual()
        result = workflow.resolve_manual_check(
            self.conn, "W-001", check_id, "failed", note="信沒到")
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["verdict"], "fail")

    def test_不能把普通條款當待人測記結果(self):
        self._with_manual()
        result = workflow.resolve_manual_check(self.conn, "W-001", "AC-404", "passed")
        self.assertFalse(result["ok"])

    def test_狀態不合法被擋(self):
        check_id = self._with_manual()
        result = workflow.resolve_manual_check(self.conn, "W-001", check_id, "unknown")
        self.assertFalse(result["ok"])


class TestManualAfterFailedCheck(ManualHarness):
    """**必驗條款跑不成 → 改成待人測**（這是使用者描述的實際情境）。

    舊的 FAIL 紀錄是「跑不成」，不是「不過」→ 不能再拿來擋；
    但那條**還是要人測**，不能從待人測清單裡消失。
    """

    def test_跑不成改成待人測後不再卡住但仍待人測(self):
        self.make_work()
        self.coordinator.tick()
        self.submit(workflow.DESIGN, self.design_payload(), "ses_thinker")
        self.submit(workflow.ACCEPTANCE_DESIGN, self.acceptance_payload(),
                    "ses_planner")
        self.submit(workflow.BUILD, self.build_payload(), "ses_worker")
        self.submit(workflow.VERIFY, self.verify_payload(status="FAIL"), "ses_thinker")
        self.assertEqual(workflow.compute_verdict(self.conn, "W-001"), "fail")
        # 退回：驗收方式訂錯了 → 走重工支線。
        self.submit(workflow.ADJUDICATE, {
            "action": "rework", "rework_reason": "這條要真實憑据才跑得成",
            "rework_type": workflow.REWORK_TYPE_ACCEPTANCE, "handoff": HANDOFF},
            "ses_planner")
        self.submit(workflow.REWORK_DESIGN,
                    self.rework_design_payload(rework_plan="改成待人測"), "ses_thinker")
        payload = self.rework_acceptance_payload()
        payload["checks"] = [manual_check(check_id="AC-01")]
        self.submit(workflow.REWORK_ACCEPTANCE_DESIGN, payload, "ses_planner")
        # 舊的 FAIL 不再擋（它只是「跑不成」）。
        self.assertEqual(workflow.compute_verdict(self.conn, "W-001"), "pass")
        # 但它仍然要人測 → 還在待人測清單裡。
        pending = workflow.pending_manual_checks(self.conn, "W-001")
        self.assertEqual([c["id"] for c in pending], ["AC-01"])
        # 改動要有痕跡（人要知道誰改的、為什麼要人測）。
        row = self.conn.execute(
            "SELECT detail FROM journal WHERE op = 'check.to_manual'").fetchone()
        self.assertIsNotNone(row)
        self.assertIn("AC-01", row["detail"])

    def test_人測不通過還是會攔住(self):
        """改成待人測不是逃逸門：人測說不過 → 總判 fail。"""
        self.make_work()
        self.coordinator.tick()
        self.submit(workflow.DESIGN, self.design_payload(), "ses_thinker")
        payload = self.acceptance_payload()
        payload["checks"] = [manual_check(check_id="AC-01")]
        self.submit(workflow.ACCEPTANCE_DESIGN, payload, "ses_planner")
        result = workflow.resolve_manual_check(
            self.conn, "W-001", "AC-01", "failed", note="信沒到")
        self.assertEqual(result["verdict"], "fail")
        ok, reason = workflow.gate_satisfied(self.conn, "W-001")
        self.assertFalse(ok, reason)


class TestMcpReadExposesManualTests(ManualHarness):
    """MCP 的正本快照要帶出待人測清單（人與角色都看得見要測什麼）。"""

    def test_fbflow_read帶出manual_tests(self):
        self.make_work()
        self.coordinator.tick()
        self.submit(workflow.DESIGN, self.design_payload(), "ses_thinker")
        payload = self.acceptance_payload()
        payload["checks"] = [manual_check()]
        self.submit(workflow.ACCEPTANCE_DESIGN, payload, "ses_planner")
        server = mcp_server.MCPServer(project_root=self.tmp, resident=False)
        self.addCleanup(server.close)
        coordinator = server.coordinator_for(self.tmp)
        self.assertIsNotNone(coordinator)
        reply = server._tool_read(coordinator, "ses_planner",
                                  {"target_kind": "work", "target_id": "W-001"})
        self.assertTrue(reply.get("ok"), reply)
        data = reply.get("data") or {}
        manual = data.get("manual_tests") or []
        self.assertEqual([c["id"] for c in manual], ["AC-02"])
        self.assertIn("信箱", manual[0]["needs"])


if __name__ == "__main__":
    unittest.main()
