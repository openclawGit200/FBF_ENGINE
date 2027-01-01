"""**清理與去重的回歸守門**（2026-12-04）。

這份測試在**改動之前**就寫好，兩件事各守一半：

1. **刪掉的東西真的刪了**——14 個零呼叫端函式不該再出現（避免刪一半、
   或有人把它加回來）。**改動前這一區應該是紅的**——紅才證明它真的在守。
2. **沒被刪到的東西行為一模一樣**——去重把兩份實作合成一份，
   最容易出的錯是「合併時順手改了行為」。**改動前這一區應該是綠的**——
   綠才證明它守的是既有行為，不是新行為。

去重的四組（提交、退件重派、回執結果形狀、OpenCode API 呼叫）
都把**合併前後的契約釘死**，包含兩邊刻意不同的部分
（例：工單的 journal 多記 `expected_version`、宿主通道的 `platform` 預設值）。
"""
from __future__ import annotations

import inspect
import json
import os
import re
import subprocess
import sys
import unittest
from collections import Counter

from tests import is_sidecar

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from fbf_engine import (coordinator as coordinator_module, dashboard, engine,  # noqa: E402
                        hostterm, mcp_server, ocserver, platform, project, prompts,
                        receipts, store, workflow)
from tests.test_fbf_engine import Harness  # noqa: E402

MODULES = {
    "coordinator": coordinator_module,
    "dashboard": dashboard,
    "engine": engine,
    "hostterm": hostterm,
    "mcp_server": mcp_server,
    "project": project,
    "prompts": prompts,
    "store": store,
    "workflow": workflow,
}


def _lookup(path: str):
    """`"engine.Coordinator.role_rows"` → 物件；不存在回 None。"""
    parts = path.split(".")
    obj = MODULES[parts[0]]
    for part in parts[1:]:
        obj = getattr(obj, part, None)
        if obj is None:
            return None
    return obj


# ---------------------------------------------------------------- 1. 刪除
class TestDeadCodeIsGone(unittest.TestCase):
    """這次清掉的 14 個零呼叫端函式——不該再出現在套件裡。

    每一個都已在全專案（`.py`／`.sh`／`.md`）確認過只有定義那一行，
    唯一的動態派發是 `_tool_` 開頭的 handler（不在這份名單裡）。
    """

    DELETED = (
        "coordinator.Resident.run_forever",
        "dashboard.serve",
        "hostterm.launch",
        "engine.Coordinator.role_rows",
        "engine.Coordinator.role_slot",
        "engine.Coordinator._clear_awaiting_flags",
        "engine.Coordinator._works_blocked_for_role",
        "mcp_server.MCPServer._registry_projects",
        "mcp_server.MCPServer._project_of_session",
        "project.unbind_session",
        "prompts.rotate_uuid",
        "store.relative_inside",
        "store.rows_to_dicts",
        "workflow.contract_table",
    )

    def test_the_fourteen_orphans_are_gone(self):
        still_there = [path for path in self.DELETED if _lookup(path) is not None]
        self.assertEqual(still_there, [],
                         "這些零呼叫端函式應該已經刪除：%s" % still_there)

    def test_the_list_is_complete(self):
        """名單自己也要對——少列一個就等於沒守到。"""
        self.assertEqual(len(self.DELETED), 14)
        self.assertEqual(len(set(self.DELETED)), 14, "名單有重複")


# ---------------------------------------------------------------- 2. 沒刪到別的
class TestNothingElseWasRemoved(unittest.TestCase):
    """刪除最容易出的錯是**刪到隔壁**。這裡釘住鄰居與對外契約。"""

    MUST_EXIST = (
        # 常駐協調器：HANDOFF 的外部入口走 for_project ＋ install_signal_handlers ＋ start
        "coordinator.Resident",
        "coordinator.Resident.for_project",
        "coordinator.Resident.start",
        "coordinator.Resident.stop",
        "coordinator.Resident._loop",
        "coordinator.install_signal_handlers",
        "coordinator.DEFAULT_INTERVAL_SECONDS",
        # 儀表板：CLI 走 DashboardServer，不是 serve()
        "dashboard.DashboardServer",
        "dashboard.DashboardServer.start",
        "dashboard.DashboardServer.stop",
        "dashboard.DashboardServer.url",
        "dashboard.DEFAULT_HOST",
        "dashboard.DEFAULT_PORT",
        # 宿主終端
        "hostterm.send",
        "hostterm.observe",
        "hostterm.verify_host",
        "hostterm.resolve_cli",
        "hostterm.scan_sessions",
        "hostterm._ok",
        "hostterm._fail",
        "hostterm.HostSendError",
        # 引擎
        "engine.Coordinator.submit_work",
        "engine.Coordinator.submit_issue",
        "engine.Coordinator.create_work",
        "engine.Coordinator.create_issue",
        "engine.Coordinator.tick",
        "engine.Coordinator._redispatch_after_rejection",
        "engine.Coordinator._redispatch_issue_after_rejection",
        "engine.Coordinator._create_task_for_state",
        "engine.Coordinator._create_task_for_issue_state",
        "engine.Coordinator._rejection_note",
        "engine.Coordinator._rejection_count",
        "engine.Coordinator._notify_awaiting_human",
        "engine.Coordinator._stash_pending_note",
        # MCP 介面層
        "mcp_server.MCPServer",
        "mcp_server.MCPServer.call_tool",
        "mcp_server.MCPServer._tool_register",
        "mcp_server.MCPServer._tool_read",
        "mcp_server.MCPServer._tool_report_work",
        "mcp_server.MCPServer._tool_work_create",
        "mcp_server.TOOLS",
        # 專案加入
        "project.bind_session",
        "project.session_root",
        "project.join_project",
        "project.DEFAULT_SEATS",
        # 提示詞
        "prompts.issue_uuid",
        "prompts.check_uuid",
        "prompts.hash_uuid",
        "prompts.render_session_prompt",
        "prompts.render_contract_markdown",
        # 正本
        "store.PathEscape",
        "store.resolve_inside",
        "store.set_setting",
        "store.get_setting",
        # 規則
        "workflow.stage_contract",
        "workflow.issue_stage_contract",
        "workflow.load_work",
        "workflow.load_issue",
        "workflow.WORK_STATES",
        "workflow.ISSUE_STATES",
        "workflow.GAP_HINTS",
    )

    def test_neighbours_and_public_api_still_exist(self):
        missing = [path for path in self.MUST_EXIST if _lookup(path) is None]
        self.assertEqual(missing, [], "刪除時誤刪了還在用的東西：%s" % missing)

    def test_the_contracts_still_have_their_size(self):
        """刪除不該動到任何契約的規模。"""
        self.assertEqual(len(workflow.WORK_STATES), 10)
        self.assertEqual(len(workflow.ISSUE_STATES), 6)
        # 116 個（2026-12-29 DEC-062 決策 2：新增 2 條——
        # `grill.cover_unknown`（`covers` 裡有不存在的需求）與
        # `grill.target_not_covered`（被派去訪談的那條沒被涵蓋）；
        # 2026-12-29 DEC-062：新增 6 條 GRILL ME 訪談的缺口——
        # `grill.interview_missing`／`grill.shape_invalid`／`grill.no_questions`／
        # `grill.question_unanswered`／`grill.open_questions`／
        # `grill.assumptions_unresolved`；
        # 2026-12-25：新增 `check.needs_user_with_test`與
        # `check.needs_user_undeclared`——需要「人給的關鍵資料」的條款不得排在
        # 開發階段；2026-12-24：新增 `check.manual_needs_missing`——待人測條款
        # 必須說明需要什麼真實資源；2026-12-15：新增 `solution.not_concrete`——
        # 解法要寫成可實作的指示；2026-12-07：新增 `rework_plan.missing`——
        # 「重工解法設計中」那一棒缺 rework_plan，舊版借用 `action.missing` →
        # 訊息講「缺 action」，但那一棒根本沒有 action 欄位）；
        # **2026-12-31 完整規劃第一期：新增 42 條**——
        # 復盤（`post_close.evidence_ref_missing`／`post_close.declined_undeclared`）、
        # 錯誤示例清除（`cleanup.*` 8 條）、工單取代與原地修改（`work.*` 6 條）、
        # 靜態檢查閘門（`lint.*` 4 條）、承重事實（`work.proof_*`／
        # `work.load_bearing_fact_missing` 4 條）、規則強制對照（`rule.*` 8 條）、
        # 形式驗證錨點（`verification.*` 5 條）、只追加決策紀錄（`log.*` 4 條）、
        # `work.kind_invalid`；
        # **2026-12-31 完整規劃第二期：新增 5 條**——
        # 訪談問題樹（`grill.block_unknown`／`grill.block_cycle`／
        # `grill.recommendation_missing`／`grill.fact_without_source` 4 條，
        # 2.1a／2.1b／2.1c）＋競賽形狀回傳（`dispatch.return_incomplete` 1 條，
        # 10.9.8）。
        # **2026-12-31 完整規劃第二期：再加 6 條**——
        # 探路層決策票（`ticket.research_without_grilling`／
        # `ticket.human_evidence_missing`／`ticket.answer_missing`／
        # `ticket.already_closed`／`ticket.already_claimed`／
        # `ticket.one_per_dispatch` 6 條，3.3b／3.3c）。
        # **2026-12-31 完整規劃第二期：再加 6 條**——
        # 探路層地圖棒（`map.chart_resolves_ticket`／`map.no_fog`／
        # `map.block_unknown`／`map.block_cycle`／`map.fog_too_sharp`／
        # `map.fog_unaccounted` 6 條，3.5a／3.5c）。
        # **2026-12-31 完整規劃第二期：再加 1 條**——
        # 重規劃棒（`replan.no_reason` 1 條，4.2b）。
        # **2025-12-31 完整規劃第二期：再加 6 條**——
        # 驗收與資料回流（`check.input_ticket_missing`／
        # `check.fixture_undeclared`／`check.fixture_source_missing`／
        # `check.chain_fixture_forbidden`／
        # `check.fixture_boundary_undeclared`／`ticket.input_path_invalid`
        # 6 條，5.1a／5.2a／5.2b／5.4a）。
        # **2026-12-31 完整規劃第二期：再加 11 條**——
        # 效能數字七問（`measurement.verdict_invalid`／
        # `measurement.workload_invalid`／`measurement.runs_too_few`／
        # `measurement.verdict_overclaimed`／
        # `measurement.bottleneck_missing`／`measurement.untuned_comparison`／
        # `measurement.errors_unchecked`／`measurement.workload_too_small`／
        # `measurement.within_noise`／`measurement.spread_missing`／
        # `measurement.over_physical_limit` 11 條，10.2b／10.2c）。
        # **2026-12-31 完整規劃第二期：再加 5 條**——
        # 功能地圖（`feature_map.proof_incomplete`／
        # `feature_map.unreachable_no_reason`／`feature_map.status_invalid`／
        # `feature_map.maintenance_edits_product` 4 條退件 ＋
        # `feature_map.stale` 1 條**健康警告**（非退件），10.4b／10.4c／10.4d）。
        # **2026-12-31 完整規劃 10.7：再加 7 條**——
        # 競賽式選型（`arena.trigger_not_met`／`arena.criteria_invalid`／
        # `arena.model_unconfigured`／`arena.judge_same_model`／
        # `arena.score_invalid`／`arena.graft_missing`／`arena.already_judged`）。
        # **2027-01-01 完整規劃第二期最後一批：再加 10 條**——
        # 10.8 卡住偵測（`work.stuck_no_side_effect` 1 條**健康警告**，非退件）；
        # 10.9.1 前提攻擊（`work.premise_unchecked`）；
        # 10.9.2 先手工做第一個再造工具（`tool.proof_missing`／`
        # tool.unverified_claim`／`tool.field_missing`／`tool.interface_too_long`／
        # `tool.duplicate_name` 5 條——後三條是 8.8a 落表路徑的形狀守衛）；
        # 10.9.3 可驗證單位括號（`work.legacy_remains`／`work.bracket_expired`）；
        # 10.9.4 證據新鮮度（`evidence.stale`）。
        # ＋ 2 條（2026-12-31 完整規劃 §10.4c／10.4b 的功能地圖補洞）：
        # `feature_map.rejected`（退件到上限、停派）與
        # `feature_map.scan_shape`（掃描交件形狀錯）。
        # ＋ 6 條（2027-01-01 完整規劃 §10.9.5／10.9.6／10.9.7／10.9.9）：
        # `dispatch.shared_file_multi_writer`（共享檔案多人寫）、
        # `verify.patch_changed`（驗收後產出被改）、
        # `verify.same_actor`（施工者與驗收者是同一人）、
        # `check.executor_added`（執行者自加驗收條款）、
        # `grill.experiment_asked_human`（實驗題拿去問人）、
        # `design_note.criteria_missing`（設計決策缺判準欄位）。
        # ＋ 6 條（2027-01-01 完整規劃 8.2a／8.7a 的規則審查棒：
        #   `rule.unjudged`／`rule.weaker_reason_missing`／
        #   `rule.error_message_no_fix`／`rule.strength_mismatch`／
        #   `rule.threshold_not_met`／`rule.doc_failed_twice`）
        # ＋ 1 條（2027-01-01 完整規劃 8.8b 的復用工具：
        #   `tool.unknown`——引用不存在的工具編號，建單時就退件）。
        # （`tool.unverified_claim` 已在 10.9.2 那一批裡，不重複計。）
        self.assertEqual(len(workflow.GAP_HINTS), 197)
        # 19 個（2026-12-04：新增 `fbflow_request_seat_release`——請人釋放席位；
        # 2026-12-29：新增 `fbflow_design_notes_complete`——PLANNER 交出
        # 「設計決策回報」清單，GRILL ME 之後、拆單之前新增的一關；
        # 2026-12-29 DEC-062：新增 `fbflow_grill_notes_complete`——
        # PLANNER 交出 GRILL ME 訪談紀錄，沒有交件需求就不能被確認）。
        # ＋ `fbflow_error_cleanup_report`（交錯誤清除紀錄；修錯誤的工單
        #    結案前必交；2026-12-31 完整規劃 7.5b）
        # ＋ `fbflow_error_cleanup_complete`（交結案總清結果；
        #    2026-12-31 完整規劃 7.5c）
        # ＋ `fbflow_work_update`（原地修改待辦工單；
        #    2026-12-31 完整規劃 4.5a）
        # ＋ `fbflow_verification_run`（重跑一條驗證檢查；
        #    2026-12-31 完整規劃 10.5c）
        # ＋ `fbflow_verification_revise`（修訂／退場一條驗證檢查；
        #    2026-12-31 完整規劃 10.5d）
        # ＋ `fbflow_execution_log_append`（記一列決策紀錄；
        #    2026-12-31 完整規劃 10.6b）
        # ＋ `fbflow_execution_log_review`（寫一列跨模型審查紀錄；
        #    2026-12-31 完整規劃 10.6d）
        # ＋ `fbflow_ticket_create`（開一張決策票；
        #    2026-12-31 完整規劃 3.3b）
        # ＋ `fbflow_ticket_claim`（領一張決策票；3.3b）
        # ＋ `fbflow_ticket_resolve`（解決一張決策票；3.3b）
        # ＋ `fbflow_ticket_close_oos`（超界關閉一張決策票；3.3b）
        # ＋ `fbflow_chart_map_complete`（交畫地圖結果；
        #    2026-12-31 完整規劃 3.5a）
        # ＋ `fbflow_rechart_complete`（交畢業迷霧結果；
        #    2026-12-31 完整規劃 3.5c）
        # ＋ `fbflow_map_abandon`（放棄地圖；
        #    2026-12-31 完整規劃 3.6b）
        # ＋ `fbflow_replan_complete`（交重規劃結果；
        #    2026-12-31 完整規劃 4.2a）
        # ＋ `fbflow_input_ticket_create`（開手工準備票；
        #    2025-12-31 完整規劃 5.1a／5.4a）
        # ＋ `fbflow_reverify_complete`（交補驗結果；
        #    2025-12-31 完整規劃 5.4c）
        # ＋ `fbflow_feature_map_scan_complete`（交功能地圖掃描結果；
        #    2026-12-31 完整規劃 10.4b）
        # ＋ `fbflow_feature_map_complete`（交功能地圖維護結果；
        #    2026-12-31 完整規劃 10.4b）
        # ＋ `fbflow_arena_open`（開一場設計競賽；2026-12-31 完整規劃 10.7b）
        # ＋ `fbflow_arena_candidate_complete`（交競賽候選方案；10.7d）
        # ＋ `fbflow_arena_judge_complete`（交競賽評判結論；10.7e）
        # ＋ `fbflow_feature_map_skip`（宣告跳過本輪功能地圖維護——§10.4c 人的出口）
        # ＋ `fbflow_rule_review_complete`（交規則審查的結果——逐筆候選判定；
        #    2027-01-01 完整規劃 8.2a）
        self.assertEqual(len(mcp_server.TOOLS), 45)

    def test_every_module_still_imports(self):
        """刪除造成的語法錯／孤兒名稱會在這裡爆出來。"""
        for name, module in sorted(MODULES.items()):
            self.assertTrue(inspect.ismodule(module), name)


# ---------------------------------------------------------------- 3. 提交
class TestSubmitContract(Harness):
    """`submit_work` 與 `submit_issue` 合併後，兩邊的契約都不能變。"""

    def _submission(self, submission_id):
        return self.conn.execute("SELECT * FROM submissions WHERE id = ?",
                                 (submission_id,)).fetchone()

    def _journal_detail(self, submission_id):
        row = self.conn.execute(
            "SELECT detail FROM journal WHERE op = 'submission.create'"
            " AND target_id = ?", (submission_id,)).fetchone()
        return json.loads(row["detail"]) if row else None

    def test_work_submission_is_idempotent_and_files_under_work(self):
        self.make_work()
        self.coordinator.tick()
        task = self.open_task(stage=workflow.DESIGN)
        version = self.version()
        payload = self.design_payload()
        first = self.coordinator.submit_work(task["id"], "W-001", version,
                                             "ses_thinker", workflow.DESIGN,
                                             payload, "m1")
        second = self.coordinator.submit_work(task["id"], "W-001", version,
                                              "ses_thinker", workflow.DESIGN,
                                              payload, "m1")
        self.assertFalse(first["idempotent"])
        self.assertTrue(second["idempotent"])
        self.assertEqual(first["submission_id"], second["submission_id"])
        self.assertEqual(first["status"], engine.SUB_PENDING)
        self.assertEqual(first["gaps"], [])

        row = self._submission(first["submission_id"])
        self.assertEqual(row["work_id"], "W-001")
        self.assertIsNone(row["issue_id"])
        self.assertEqual(row["task_id"], task["id"])
        self.assertEqual(row["stage"], workflow.DESIGN)
        self.assertEqual(row["message_id"], "m1")
        self.assertEqual(int(row["expected_version"]), version)
        self.assertEqual(json.loads(row["payload"]), payload)

        detail = self._journal_detail(first["submission_id"])
        self.assertIsNotNone(detail, "提交沒有留下 journal")
        self.assertEqual(detail["task_id"], task["id"])
        self.assertEqual(detail["stage"], workflow.DESIGN)
        self.assertEqual(detail["expected_version"], version)

    def test_issue_submission_is_idempotent_and_files_under_issue(self):
        work_id = self.make_work()
        self.detach_mother_work(work_id)
        issue_id = self.coordinator.create_issue(
            work_id, "ses_worker", "WORKER", "work_blocked",
            "卡住", "build", "試過三次", "停工", "怎麼辦")
        self.coordinator.tick()
        task = self.conn.execute(
            "SELECT * FROM tasks WHERE issue_id = ? AND status = 'open'"
            " ORDER BY id DESC LIMIT 1", (issue_id,)).fetchone()
        self.assertIsNotNone(task, "ISSUE 沒有派出去")
        version = int(self.conn.execute(
            "SELECT version FROM issues WHERE id = ?", (issue_id,)).fetchone()["version"])
        payload = {"solutions": [{"approach": "甲：改 app/web/search.html"}], "handoff": {}}

        first = self.coordinator.submit_issue(task["id"], issue_id, version,
                                              task["assigned_session"], task["stage"],
                                              payload, "mi-1")
        second = self.coordinator.submit_issue(task["id"], issue_id, version,
                                               task["assigned_session"], task["stage"],
                                               payload, "mi-1")
        self.assertFalse(first["idempotent"])
        self.assertTrue(second["idempotent"])
        self.assertEqual(first["submission_id"], second["submission_id"])

        row = self._submission(first["submission_id"])
        self.assertEqual(row["issue_id"], issue_id)
        self.assertIsNone(row["work_id"])
        self.assertEqual(row["task_id"], task["id"])

        detail = self._journal_detail(first["submission_id"])
        self.assertIsNotNone(detail, "ISSUE 提交沒有留下 journal")
        self.assertEqual(detail["task_id"], task["id"])
        self.assertEqual(detail["stage"], task["stage"])
        # **刻意不同的部分**：ISSUE 的 journal 不記 expected_version。
        self.assertNotIn("expected_version", detail)

    def test_stage_is_resolved_from_the_task_when_left_empty(self):
        self.make_work()
        self.coordinator.tick()
        task = self.open_task(stage=workflow.DESIGN)
        result = self.coordinator.submit_work(task["id"], "W-001", self.version(),
                                              "ses_thinker", "",
                                              self.design_payload(), "m1")
        row = self._submission(result["submission_id"])
        self.assertEqual(row["stage"], workflow.DESIGN)

    def test_unknown_task_without_stage_is_refused(self):
        self.make_work()
        with self.assertRaises(ValueError):
            self.coordinator.submit_work("T-999999", "W-001", 1, "ses_thinker",
                                         "", {}, "m1")


# ---------------------------------------------------------------- 4. 回執結果形狀
class TestReceiptResultShape(unittest.TestCase):
    """兩個通道的 `_ok`／`_fail` 形狀相同，**預設 platform 不同**。"""

    KEYS = {"verified", "reason", "platform", "message_id", "session_id",
            "model_id", "context_id", "finish", "detail"}

    def test_host_terminal_defaults_to_its_own_platform(self):
        ok = hostterm._ok()
        self.assertTrue(ok["verified"])
        self.assertEqual(ok["reason"], "")
        self.assertEqual(ok["platform"], "host_terminal")
        self.assertEqual(set(ok), self.KEYS)
        self.assertEqual(ok["detail"], {})

        bad = hostterm._fail("receipt.unverified")
        self.assertFalse(bad["verified"])
        self.assertEqual(bad["reason"], "receipt.unverified")
        self.assertEqual(bad["platform"], "host_terminal")
        self.assertEqual(set(bad), self.KEYS)

    def test_opencode_channel_leaves_platform_empty_by_default(self):
        ok = receipts._ok()
        self.assertTrue(ok["verified"])
        self.assertEqual(ok["platform"], "")
        self.assertEqual(set(ok), self.KEYS)

        bad = receipts._fail("receipt.unverified")
        self.assertFalse(bad["verified"])
        self.assertEqual(bad["platform"], "")
        self.assertEqual(set(bad), self.KEYS)

    def test_kwargs_override_the_defaults(self):
        ok = hostterm._ok(message_id="m-1", session_id="ses_x",
                          detail={"via": "transcript"})
        self.assertEqual(ok["message_id"], "m-1")
        self.assertEqual(ok["session_id"], "ses_x")
        self.assertEqual(ok["detail"], {"via": "transcript"})
        self.assertEqual(ok["platform"], "host_terminal")

        bad = receipts._fail("receipt.query_failed", platform="opencode",
                             reason_detail="平台暫時查不到")
        self.assertEqual(bad["platform"], "opencode")
        self.assertEqual(bad["reason_detail"], "平台暫時查不到")
        self.assertFalse(bad["verified"])

    def test_the_real_callers_still_get_the_same_shape(self):
        """真的走一次：缺 handle → 宿主通道回未核對。"""
        result = hostterm.verify_host("", "")
        self.assertFalse(result["verified"])
        self.assertEqual(result["platform"], "host_terminal")
        self.assertEqual(result["reason"], hostterm.UNVERIFIED)

        unavailable = receipts.verify_unavailable(platform="opencode")
        self.assertFalse(unavailable["verified"])
        self.assertEqual(unavailable["platform"], "opencode")
        self.assertEqual(unavailable["reason"], receipts.UNVERIFIED)


# ---------------------------------------------------------------- 5. OpenCode API
class _FakeSubprocess:
    """記錄 argv 與 kwargs，並照 `mode` 產生各種失敗。"""

    TimeoutExpired = subprocess.TimeoutExpired
    PIPE = subprocess.PIPE
    DEVNULL = subprocess.DEVNULL
    CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)

    def __init__(self, mode="ok", payload='{"data": []}'):
        self.mode = mode
        self.payload = payload
        self.calls = []
        self.kwargs = []

    def run(self, argv, **kwargs):
        self.calls.append(list(argv))
        self.kwargs.append(dict(kwargs))
        if self.mode == "timeout":
            raise subprocess.TimeoutExpired(list(argv), 1)
        if self.mode == "oserror":
            raise OSError("找不到命令")
        payload = self.payload
        if self.mode == "empty":
            payload = ""
        elif self.mode == "badjson":
            payload = "這不是 JSON"
        stdout = kwargs.get("stdout")
        wrote_to_file = hasattr(stdout, "write")
        if wrote_to_file:
            stdout.write(payload.encode("utf-8"))
        returncode = 1 if self.mode == "exit" else 0
        stderr = "boom" if self.mode == "exit" else ""
        out_text = "" if wrote_to_file else payload

        class _Result:
            pass

        result = _Result()
        result.returncode = returncode
        result.stdout = out_text
        result.stderr = stderr
        return result


class TestOpenCodeApiCall(unittest.TestCase):
    """兩個通道的 `_api` 都必須：帶 `--server`、各自拋自己的例外。"""

    def setUp(self):
        self._real_platform = platform.subprocess
        self._real_receipts = receipts.subprocess
        self._real_require = ocserver.require
        self.addCleanup(self._restore)

    def _restore(self):
        platform.subprocess = self._real_platform
        receipts.subprocess = self._real_receipts
        ocserver.require = self._real_require

    def _use(self, mode="ok", payload='{"data": []}'):
        fake = _FakeSubprocess(mode, payload)
        platform.subprocess = fake
        receipts.subprocess = fake
        ocserver.require = lambda explicit="": ("http://127.0.0.1:49374", "pw")
        return fake

    def test_both_channels_keep_their_module_level_name_and_signature(self):
        """既有測試會 monkeypatch 這兩個名字——名字與簽名不能變。"""
        self.assertTrue(callable(platform._api))
        self.assertTrue(callable(receipts._api))
        platform_params = list(inspect.signature(platform._api).parameters)
        receipts_params = list(inspect.signature(receipts._api).parameters)
        self.assertEqual(platform_params[:3], ["endpoint", "path", "binary"])
        self.assertEqual(receipts_params, ["endpoint", "path", "binary"])
        self.assertIn("timeout", platform_params)

    def test_both_channels_pass_server_flag_and_parse_json(self):
        fake = self._use(payload='{"data": [{"id": "ses_x"}]}')
        self.assertEqual(platform._api("", "/api/session/active"),
                         {"data": [{"id": "ses_x"}]})
        self.assertEqual(receipts._api("", "/api/session/active", "opencode"),
                         {"data": [{"id": "ses_x"}]})
        self.assertEqual(len(fake.calls), 2)
        for argv in fake.calls:
            self.assertIn("--server", argv, argv)
            self.assertIn("http://127.0.0.1:49374", argv)
            self.assertIn("api", argv)
            self.assertIn("GET", argv)
            self.assertIn("/api/session/active", argv)

    def test_each_channel_collects_output_its_own_way(self):
        """回執通道用暫存檔收大型 JSON；presence 通道用 capture_output。"""
        fake = self._use()
        platform._api("", "/api/session/active")
        receipts._api("", "/api/session/active", "opencode")
        presence_kwargs, receipt_kwargs = fake.kwargs
        self.assertTrue(presence_kwargs.get("capture_output"),
                        "presence 通道應該用 capture_output")
        self.assertFalse(hasattr(presence_kwargs.get("stdout"), "write"))
        self.assertTrue(hasattr(receipt_kwargs.get("stdout"), "write"),
                        "回執通道應該把 stdout 導到暫存檔")
        self.assertEqual(receipt_kwargs.get("stderr"), subprocess.PIPE)

    def test_missing_server_never_calls_the_cli(self):
        fake = self._use()
        def boom(explicit=""):
            raise ocserver.ServerMissing("沒有 server")
        ocserver.require = boom
        with self.assertRaises(platform.PresenceUnknown):
            platform._api("", "/api/session/active")
        with self.assertRaises(receipts.ReceiptUnavailable):
            receipts._api("", "/api/session/active", "opencode")
        self.assertEqual(fake.calls, [], "找不到 server 還去呼叫 CLI")

    def test_failures_raise_each_channels_own_exception(self):
        cases = (
            ("timeout", "逾時"),
            ("oserror", "查詢失敗"),
            ("exit", "退出碼"),
            ("empty", "回應為空"),
            ("badjson", "非合法 JSON"),
        )
        for mode, needle in cases:
            self._use(mode)
            with self.assertRaises(platform.PresenceUnknown) as presence:
                platform._api("", "/api/session/active")
            self.assertIn(needle, str(presence.exception), mode)
            with self.assertRaises(receipts.ReceiptUnavailable) as receipt:
                receipts._api("", "/api/session/active", "opencode")
            self.assertIn(needle, str(receipt.exception), mode)


# ---------------------------------------------------------------- 6. 退件重派
class TestRedispatchAfterRejection(Harness):
    """工單與 ISSUE 的退件重派：流程相同，**表、訊息與派工函式不同**。"""

    def _report(self):
        return {"dispatched": [], "errors": [], "deferred": []}

    def _fabricate_rejections(self, target_id, from_state, gap):
        with store.tx(self.conn):
            for _ in range(engine.MAX_STAGE_REJECTIONS + 1):
                store.record_decision(self.conn, "scan-test", "rejected",
                                      target_id=target_id, from_state=from_state,
                                      gaps=[gap], detail={"gap_details": []})

    def test_work_over_limit_asks_a_human_and_leaves_a_journal(self):
        work_id = self.make_work()
        with store.tx(self.conn):
            self.conn.execute(
                "UPDATE works SET state = 'rework_build', awaiting_human = 0,"
                " awaiting_reason = NULL, updated_at = ? WHERE id = ?",
                (store.now(), work_id))
        # **內容類**退件才會燒掉「停等人」的預算（2026-12-26 DEC-060：
        # 格式類退件——表格沒填對——不再計進這個預算）。
        self._fabricate_rejections(work_id, "rework_build", "check.threshold_lowered")
        report = self._report()

        self.coordinator._redispatch_after_rejection(
            {"id": work_id, "state": "rework_build"}, None, ["check.threshold_lowered"],
            "scan-test", report)

        row = self.conn.execute("SELECT * FROM works WHERE id = ?",
                                (work_id,)).fetchone()
        self.assertEqual(int(row["awaiting_human"]), 1)
        self.assertEqual(row["awaiting_reason"], "submit_rejected")
        entry = self.conn.execute(
            "SELECT detail FROM journal WHERE op = 'work.awaiting_human'"
            " AND target_id = ?", (work_id,)).fetchone()
        self.assertIsNotNone(entry, "工單停擺沒有留下 journal")
        self.assertIn("awaiting resolve", json.loads(entry["detail"])["message"])
        self.assertTrue(any("工單" in line and work_id in line
                            for line in report["errors"]), report["errors"])

    def test_issue_over_limit_asks_a_human_and_leaves_a_journal(self):
        work_id = self.make_work()
        self.detach_mother_work(work_id)
        issue_id = self.coordinator.create_issue(
            work_id, "ses_worker", "WORKER", "work_blocked",
            "卡住", "build", "試過三次", "停工", "怎麼辦")
        state = self.conn.execute("SELECT state FROM issues WHERE id = ?",
                                  (issue_id,)).fetchone()["state"]
        self._fabricate_rejections(issue_id, state, "issue.field_missing")
        report = self._report()

        self.coordinator._redispatch_issue_after_rejection(
            {"id": issue_id, "state": state}, None, ["issue.field_missing"],
            "scan-test", report)

        row = self.conn.execute("SELECT * FROM issues WHERE id = ?",
                                (issue_id,)).fetchone()
        self.assertEqual(int(row["awaiting_human"]), 1)
        self.assertEqual(row["awaiting_reason"], "submit_rejected")
        entry = self.conn.execute(
            "SELECT detail FROM journal WHERE op = 'issue.awaiting_human'"
            " AND target_id = ?", (issue_id,)).fetchone()
        self.assertIsNotNone(entry, "ISSUE 停擺沒有留下 journal")
        self.assertIn("awaiting resolve", json.loads(entry["detail"])["message"])
        self.assertTrue(any("ISSUE" in line and issue_id in line
                            for line in report["errors"]), report["errors"])

    def test_work_rejection_redispatches_with_the_reason(self):
        self.make_work()
        self.coordinator.tick()
        task = self.open_task(stage=workflow.DESIGN)
        payload = self.design_payload()
        del payload["design_note"]
        self.coordinator.submit_work(task["id"], "W-001", self.version(),
                                     "ses_thinker", workflow.DESIGN, payload, "m1")
        report = self.coordinator.tick()

        self.assertTrue(report["rejected"], report)
        nxt = self.open_task(stage=workflow.DESIGN)
        self.assertIsNotNone(nxt, "退件後沒有重新派工")
        self.assertNotEqual(nxt["id"], task["id"])
        self.assertEqual(self.conn.execute(
            "SELECT status FROM tasks WHERE id = ?", (task["id"],)).fetchone()["status"],
            "cancelled")
        sent = self.conn.execute(
            "SELECT payload FROM outbox WHERE task_id = ? ORDER BY id DESC LIMIT 1",
            (nxt["id"],)).fetchone()["payload"]
        self.assertIn("退件", sent)
        self.assertIn("design_note", sent)
        self.assertIn("handoff", sent)
        self.assertTrue(any(item.get("work") == "W-001"
                            for item in report["dispatched"]), report["dispatched"])

    def test_issue_rejection_redispatches_with_the_reason(self):
        work_id = self.make_work()
        self.detach_mother_work(work_id)
        issue_id = self.coordinator.create_issue(
            work_id, "ses_worker", "WORKER", "work_blocked",
            "卡住", "build", "試過三次", "停工", "怎麼辦")
        self.coordinator.tick()
        task = self.conn.execute(
            "SELECT * FROM tasks WHERE issue_id = ? AND status = 'open'"
            " ORDER BY id DESC LIMIT 1", (issue_id,)).fetchone()
        self.assertIsNotNone(task, "ISSUE 沒有派出去")
        version = int(self.conn.execute(
            "SELECT version FROM issues WHERE id = ?", (issue_id,)).fetchone()["version"])
        # 空 payload → 缺 solutions → 退件
        self.coordinator.submit_issue(task["id"], issue_id, version,
                                      task["assigned_session"], task["stage"],
                                      {}, "mi-1")
        report = self.coordinator.tick()

        self.assertTrue(report["rejected"], report)
        nxt = self.conn.execute(
            "SELECT * FROM tasks WHERE issue_id = ? AND status = 'open'"
            " ORDER BY id DESC LIMIT 1", (issue_id,)).fetchone()
        self.assertIsNotNone(nxt, "ISSUE 退件後沒有重新派工")
        self.assertNotEqual(nxt["id"], task["id"])
        self.assertEqual(self.conn.execute(
            "SELECT status FROM tasks WHERE id = ?", (task["id"],)).fetchone()["status"],
            "cancelled")
        sent = self.conn.execute(
            "SELECT payload FROM outbox WHERE task_id = ? ORDER BY id DESC LIMIT 1",
            (nxt["id"],)).fetchone()["payload"]
        self.assertIn("退件", sent)
        self.assertTrue(any(item.get("issue") == issue_id
                            for item in report["dispatched"]), report["dispatched"])


    def test_permanent_receipt_rejection_still_names_the_conflict(self):
        """**回執永久失敗那條路不是守衛退件**——它走 `_redispatch_rejected`
        （另一個方法），退件說明要帶出撞到哪一筆。

        去重時最容易踩的雷就是**取了一個已經存在的名字**——新的同名方法會
        悄悄蓋掉舊的，這條路就整個壞掉（實測：退件說明只剩通用提示，
        角色不知道要換哪個 message_id）。
        """
        self.make_work()
        self.coordinator.tick()
        self.submit(workflow.DESIGN, self.design_payload(), "ses_thinker",
                    message_id="msg-shared")
        self.submit(workflow.ACCEPTANCE_DESIGN, self.acceptance_payload(),
                    "ses_planner", message_id="msg-shared")
        row = self.conn.execute(
            "SELECT payload FROM outbox WHERE kind = 'dispatch'"
            " ORDER BY id DESC LIMIT 1").fetchone()
        text = row["payload"] or ""
        self.assertIn("msg-shared", text)
        self.assertIn("S-0000", text)

    def test_the_two_redispatch_entry_points_are_still_separate(self):
        """守衛退件與回執永久失敗是**兩個不同的入口**，名字不能互相覆蓋。"""
        self.assertTrue(callable(self.coordinator._redispatch_rejected))
        self.assertTrue(callable(self.coordinator._redispatch_stage_rejection))
        self.assertTrue(callable(self.coordinator._redispatch_after_rejection))
        self.assertTrue(callable(self.coordinator._redispatch_issue_after_rejection))
        # 簽名不同 → 一定是兩個方法，不是同一個被覆蓋
        self.assertEqual(
            list(inspect.signature(self.coordinator._redispatch_rejected).parameters),
            ["submission", "gaps", "scan_id", "report", "detail"])
        self.assertEqual(
            list(inspect.signature(
                self.coordinator._redispatch_stage_rejection).parameters)[:2],
            ["kind", "target"])


# ---------------------------------------------------------------- 7. 撞名守門
class TestNoShadowedDefinitions(unittest.TestCase):
    """**同名定義會互相覆蓋**——去重與刪除時最容易踩的雷。

    同一個類別裡後面的 `def` 會蓋掉前面的；模組層也是。
    這裡掃全部原始碼擋掉（`endpoint` 是 property getter/setter，合法的一對）。
    """

    #: 合法的一對（property 的 getter 與 setter）。
    ALLOWED = {"endpoint"}

    def _sources(self):
        pkg = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        paths = [os.path.join(pkg, "fbf.py")]
        engine_dir = os.path.join(pkg, "fbf_engine")
        for name in sorted(os.listdir(engine_dir)):
            # 跳過 AppleDouble 副作用檔（`._hostterm.py`）——副檔名跟原檔一樣，
            # 但內容是二進位資源分岔，解碼會爆掉（見 `tests.is_sidecar`）。
            if is_sidecar(name):
                continue
            if name.endswith(".py"):
                paths.append(os.path.join(engine_dir, name))
        return paths

    def test_no_module_level_function_is_defined_twice(self):
        offenders = {}
        for path in self._sources():
            with open(path, encoding="utf-8") as fh:
                src = fh.read()
            names = re.findall(r"^def (\w+)", src, re.M)
            dup = {n: c for n, c in Counter(names).items() if c > 1}
            if dup:
                offenders[os.path.basename(path)] = dup
        self.assertEqual(offenders, {}, "模組層有重複定義（後者會蓋掉前者）：%s" % offenders)

    def test_engine_class_has_no_duplicate_method_names(self):
        path = [p for p in self._sources() if p.endswith("engine.py")][0]
        with open(path, encoding="utf-8") as fh:
            src = fh.read()
        names = re.findall(r"^    def (\w+)", src, re.M)
        dup = {n: c for n, c in Counter(names).items()
               if c > 1 and n not in self.ALLOWED}
        self.assertEqual(dup, {}, "engine.py 有同名方法互相覆蓋：%s" % dup)


if __name__ == "__main__":
    unittest.main()
