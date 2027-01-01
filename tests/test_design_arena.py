"""**競賽式選型（設計競賽）**（2026-12-31 完整規劃 §10.7）。

這個檔是 §10.7g 的驗收：**12 條案例一條都不刪**。

**紅燈怎麼來的**：競賽還沒施工——
`fbflow_arena_open`／`fbflow_arena_candidate_complete`／`fbflow_arena_judge_complete`
三個 MCP 工具、`Coordinator.open_design_arena`、兩個提示詞函式、
`arena_candidate_models`／`arena_judge_model` 兩個設定鍵都還不存在。

**這個檔假設的契約**（實作者照這份做就能讓它變綠）：

- 三個 MCP 工具：
  - `fbflow_arena_open(requirement_id, trigger_reason, scoring_criteria)`
  - `fbflow_arena_candidate_complete(task_id, candidate)`
  - `fbflow_arena_judge_complete(task_id, version, method, scores,
    requirement_unclear, grafted_items, synthesis)`
- 失敗外殼：`{"ok": false, "code", "message", "details"}`——
  **缺口代碼字串要出現在 `code` 或 `message` 裡**
  （本專案既有回法是 `message` 以 `<缺口代碼>：<說明>` 開頭）。
- `Coordinator.open_design_arena(requirement_id, trigger_reason, scoring_criteria)`：
  成功時回傳值要帶得到 arena id（或直接回傳 arena id 字串）；
  失敗時要嘛丟 `ValueError`（訊息以缺口代碼開頭）、要嘛回傳
  `{"ok": false, "code": "<缺口代碼>"}`——兩種都算過。
- `workflow.STAGE_ARENA_CANDIDATE == "arena_candidate"`、
  `workflow.STAGE_ARENA_JUDGE == "arena_judge"`。
- `prompts.render_arena_candidate_prompt(arena_id, candidate_index, project_root="")`
  與 `prompts.render_arena_judge_prompt(arena_id, project_root="")` → 回傳提示詞字串；
  `project_root` 是專案根（正本 `fbf_engine.db` 在那裡）。
- 設定鍵（`settings` 表）：`arena_candidate_models`＝JSON 陣列字串
  （恰好 3 個模型名）、`arena_judge_model`＝模型名字串。
- 競賽候選／評判派工紀錄：`tasks.stage` 為 `arena_candidate`／`arena_judge`、
  `dispatch_shape == "arena"`、`work_id`／`issue_id` 留空；
  派工對應哪一場、哪一名候選、哪個模型記在 journal 的 `arena.dispatch`。
"""
from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from fbf_engine import (engine, hostact, hostterm, mcp_server, platform,  # noqa: E402
                         prompts, receipts, store, workflow)

#: 階段常數的字面值（規格 §10.7d 寫死）。
STAGE_CANDIDATE = "arena_candidate"
STAGE_JUDGE = "arena_judge"

#: 三名候選的取向（規格 §10.7d：依序是這三個）。
ORIENTATIONS = ("最小改動", "結構最乾淨", "風險最低")

#: 設定鍵（§10.7d／§10.7e）。
SETTING_CANDIDATE_MODELS = "arena_candidate_models"
SETTING_JUDGE_MODEL = "arena_judge_model"

#: 候選模型（三個，评判模型必須跟三個都不一樣）。
CANDIDATE_MODELS = ["cand-model-a", "cand-model-b", "cand-model-c"]
JUDGE_MODEL = "judge-model-x"

#: **跨模組**的觸發理由（§10.7b 判準一成立）。
TRIGGER_CROSS = {
    "top_level_dirs": ["fbf_engine", "tests"],
    "irreversible_kind": "",
    "affected_paths": [],
    "detail": "這次選型同時動到引擎與測試兩邊",
}

#: **不可逆**的觸發理由（§10.7b 判準二成立；只有一個頂層目錄也成立）。
TRIGGER_IRREVERSIBLE = {
    "top_level_dirs": ["fbf_engine"],
    "irreversible_kind": "data_structure",
    "affected_paths": ["fbf_engine/store.py"],
    "detail": "資料表結構要改，錯了不好回滾",
}

#: **兩條判準都不成立**的觸發理由（§10.7g 案例 1）。
TRIGGER_NONE = {
    "top_level_dirs": ["fbf_engine"],
    "irreversible_kind": "",
    "affected_paths": [],
    "detail": "",
}

#: 合法的評分標準（3～5 筆、權重加總 100）。
CRITERIA = [
    {"name": "評分甲-吞吐", "weight": 40, "description": "跑一次要多久"},
    {"name": "評分乙-維護", "weight": 35, "description": "半年後好不好改"},
    {"name": "評分丙-穩定", "weight": 25, "description": "會不會壞"},
]

#: 權重加總不對的評分標準（§10.7g 案例 3）。
CRITERIA_BAD_SUM = [
    {"name": "評分甲-吞吐", "weight": 40, "description": "跑一次要多久"},
    {"name": "評分乙-維護", "weight": 35, "description": "半年後好不好改"},
    {"name": "評分丙-穩定", "weight": 20, "description": "會不會壞"},
]

#: 只有兩筆的評分標準（§10.7g 案例 3）。
CRITERIA_TWO = [
    {"name": "評分甲-吞吐", "weight": 50, "description": "跑一次要多久"},
    {"name": "評分乙-維護", "weight": 50, "description": "半年後好不好改"},
]

#: 分歧那一場的合成結論（**測試自帶的獨特字串**——訪談提示詞要帶它）。
DIVERGED_SYNTHESIS = "候選零與候選二對風險的取捨不同；需求哪裡不清楚還要問人"

#: 合法的一份訪談紀錄（形狀照既有契約）。
INTERVIEW = {
    "needs_map": False,
    "covers": ["R-001"],
    "rounds": [{
        "questions": [{"id": "Q1", "kind": "decision", "question_kind": "preference",
                       "question": "這場競賽的分歧點要問清楚什麼？",
                       "blocked_by": [], "recommendation": "問清楚需求邊界",
                       "answer": "問清楚需求邊界"}],
        "open": [], "assumptions": [],
    }],
}


def fake_verifier(endpoint, session_id, message_id, task_id,
                  dispatched_at=None, submitted_at=None, binary="opencode"):
    """測試替身：假平台回執核對器（只證明流程，不證明平台）。"""
    return {"verified": True, "reason": "", "platform": "test",
            "message_id": message_id, "session_id": session_id,
            "model_id": "test/model", "context_id": "ctx-" + str(message_id),
            "finish": "stop", "detail": {}}


class ArenaHarness(unittest.TestCase):
    """一個暫存專案 ＋ 一台 MCP 伺服器 ＋ 三個角色各多組席位。"""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="fbf-design-arena-")
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self._old_root = os.environ.get(mcp_server.ENV_PROJECT_ROOT)
        os.environ[mcp_server.ENV_PROJECT_ROOT] = self.tmp
        self.addCleanup(self._restore_env)

        self.server = mcp_server.MCPServer(resident=False)
        seed = store.connect(self.tmp)
        store.init_db(seed)
        seed.close()
        self.coordinator = self.server.coordinator_for(self.tmp)
        self.coordinator.verifier = fake_verifier
        self.addCleanup(self.server.close)
        self.conn = self.coordinator.conn

        # **測試絕不碰真的 OpenCode**。
        self._real_send = platform.send_to_session
        self._real_active = platform.active_sessions
        self._real_presence = platform.presence_of
        self._real_delivery = receipts.delivery_state
        self._real_host_scan = platform.hostterm.scan_sessions
        self._real_activity = hostact.session_activity
        platform.send_to_session = lambda *a, **k: {"state": "queued", "channel": "test"}
        platform.active_sessions = lambda *a, **k: []
        platform.presence_of = lambda *a, **k: hostterm.UNKNOWN
        receipts.delivery_state = lambda *a, **k: receipts.DELIVERY_UNKNOWN
        platform.hostterm.scan_sessions = lambda cli="", timeout=20: []
        hostact.session_activity = lambda *a, **k: {"state": hostact.STATE_IDLE,
                                                    "at": None, "source": "test"}
        self.addCleanup(self._restore_platform)

        self._seed_roles()
        self._seed_requirements()
        self._seed_settings()

    # ------------------------------------------------------------ 準備

    def _restore_env(self):
        if self._old_root is None:
            os.environ.pop(mcp_server.ENV_PROJECT_ROOT, None)
        else:
            os.environ[mcp_server.ENV_PROJECT_ROOT] = self._old_root

    def _restore_platform(self):
        platform.send_to_session = self._real_send
        platform.active_sessions = self._real_active
        platform.presence_of = self._real_presence
        receipts.delivery_state = self._real_delivery
        platform.hostterm.scan_sessions = self._real_host_scan
        hostact.session_activity = self._real_activity

    def _seed_roles(self):
        """**每個角色多組席位**（§10.7d：三名候選要派給三個不同工作階段）。

        席位開得夠多 → 不管實作者挑哪個角色當候選席位，都湊得齊三個不同
        session ＋ 一個不同 session 給評判者。
        """
        plan = (("PLANNER", "P", 8), ("THINKER", "T", 6), ("WORKER", "W", 6))
        with store.tx(self.conn):
            for role, prefix, count in plan:
                for index in range(1, count + 1):
                    self.conn.execute(
                        "INSERT INTO roles(role, short_name, session_id, agent, status,"
                        " project_code, workdir, created_at) VALUES (?,?,?,?, 'active','','',?)",
                        (role, "%s%d" % (prefix, index),
                         "ses_%s_%d" % (role.lower(), index),
                         "opencode", store.now()))

    def _seed_requirements(self):
        """兩條已確認的需求（案例 2 要在兩條需求上各開一場）。"""
        with store.tx(self.conn):
            for rid in ("R-001", "R-002"):
                self.conn.execute(
                    "INSERT INTO requirements(id, text, success_criterion, confirmed_at,"
                    " premortem, created_at) VALUES (?,?,?,?,?,?)",
                    (rid, "做出可驗收的產物", "產物存在且雜湊相符",
                     store.now(),
                     json.dumps([{"cause": "死因一", "mitigation": "對策一"},
                                 {"cause": "死因二", "mitigation": "對策二"},
                                 {"cause": "死因三", "mitigation": "對策三"}],
                                ensure_ascii=False),
                     store.now()))

    def _seed_settings(self):
        """**設定只能由人寫**（§10.7d）——這裡是測試替人寫。"""
        with store.tx(self.conn):
            store.set_setting(self.conn, SETTING_CANDIDATE_MODELS,
                              json.dumps(CANDIDATE_MODELS))
            store.set_setting(self.conn, SETTING_JUDGE_MODEL, JUDGE_MODEL)

    def _set_setting(self, key, value):
        with store.tx(self.conn):
            store.set_setting(self.conn, key, value)

    def _drop_setting(self, key):
        with store.tx(self.conn):
            self.conn.execute("DELETE FROM settings WHERE key = ?", (key,))

    # ------------------------------------------------------------ 呼叫

    def arena_call(self, name, args, session):
        """呼叫一個競賽 MCP 工具（host 綁定身分）。"""
        args = dict(args)
        tool = next((t for t in mcp_server.TOOLS if t["name"] == name), None)
        if tool and "session_uuid" in tool.get("required", []) \
                and "session_uuid" in tool.get("allowed", set()):
            # 席位沒有登記 UUID → 引擎不要求帶；帶了也不會被驗（§prompts.check_uuid）。
            args.setdefault("session_uuid", "test-session-uuid")
        params = {"_meta": {mcp_server.META_SESSION_KEY: session}}
        return self.server.call_tool(name, args, params)

    @staticmethod
    def failure_text(result):
        """失敗外殼裡的缺口代碼字串（`code` ＋ `message` ＋ `details`）。"""
        parts = [str(result.get("code") or ""), str(result.get("message") or "")]
        try:
            parts.append(json.dumps(result.get("details") or {}, ensure_ascii=False))
        except (TypeError, ValueError):
            pass
        return " ".join(parts)

    def engine_open(self, requirement_id, trigger_reason, scoring_criteria):
        """呼叫引擎層的開場；回傳 (成功與否, 失敗訊息)。"""
        return self.engine_open_on(self.coordinator, requirement_id,
                                   trigger_reason, scoring_criteria)

    def engine_open_on(self, coordinator, requirement_id, trigger_reason,
                       scoring_criteria):
        """對**指定的協調器**呼叫引擎層的開場；回傳 (成功與否, 失敗訊息)。"""
        try:
            result = coordinator.open_design_arena(
                requirement_id, trigger_reason, scoring_criteria)
        except ValueError as exc:
            return False, str(exc)
        except Exception as exc:  # noqa: BLE001  # 理由：測試要看引擎怎麼回報失敗
            return False, str(exc)
        if isinstance(result, dict) and result.get("ok") is False:
            return False, self.failure_text(result)
        return True, ""

    # ------------------------------------------------------------ 讀正本

    def arena_rows(self, requirement_id=""):
        sql = "SELECT * FROM design_arena"
        args = []
        if requirement_id:
            sql += " WHERE requirement_id = ?"
            args.append(requirement_id)
        sql += " ORDER BY id"
        return self.conn.execute(sql, args).fetchall()

    def arena_row(self, requirement_id="R-001"):
        """這一場競賽（**沒有就當缺功能看待**——不要用 None 繼續往下走）。"""
        rows = self.arena_rows(requirement_id)
        self.assertTrue(rows, "這一場競賽還沒建列（%s）" % requirement_id)
        return rows[-1]

    def journal_rows(self, op):
        return self.conn.execute(
            "SELECT seq, op, target_id, detail FROM journal WHERE op = ? ORDER BY seq",
            (op,)).fetchall()

    def dispatch_records(self, arena_id):
        """journal `arena.dispatch` 裡屬於這場競賽的紀錄（detail 物件）。"""
        out = []
        for row in self.journal_rows("arena.dispatch"):
            try:
                detail = json.loads(row["detail"] or "{}")
            except (TypeError, ValueError):
                continue
            if not isinstance(detail, dict):
                continue
            if detail.get("arena_id") == arena_id:
                out.append(detail)
        return out

    def tasks_of(self, stage):
        return self.conn.execute(
            "SELECT * FROM tasks WHERE stage = ? ORDER BY created_at, id", (stage,)).fetchall()

    def candidate_tasks(self):
        return self.tasks_of(STAGE_CANDIDATE)

    def judge_tasks(self):
        return self.tasks_of(STAGE_JUDGE)

    def expect_candidates(self):
        """**三名候選都要在**——沒有就直接講清楚（不要讓索引錯誤講成別的事）。"""
        tasks = self.candidate_tasks()
        self.assertEqual(3, len(tasks),
                         "開場應該派三名候選（%s），現在只有 %s 列"
                         % (STAGE_CANDIDATE, len(tasks)))
        return tasks

    def expect_judge(self):
        """**評判棒要在**。"""
        tasks = self.judge_tasks()
        self.assertEqual(1, len(tasks),
                         "應該只有一列評判派工（%s），現在有 %s 列"
                         % (STAGE_JUDGE, len(tasks)))
        return tasks[0]

    def dispatch_payload(self, task_id):
        """派工提示詞（outbox 裡那一段）。"""
        row = self.conn.execute(
            "SELECT payload FROM outbox WHERE task_id = ? AND kind = 'dispatch'"
            " ORDER BY id DESC LIMIT 1", (task_id,)).fetchone()
        return row["payload"] if row else ""

    def arena_task_count(self):
        """**競賽自己的派工**有幾列（不含引擎其他流程的派工）。"""
        return int(self.conn.execute(
            "SELECT COUNT(*) AS n FROM tasks WHERE stage IN (?,?)",
            (STAGE_CANDIDATE, STAGE_JUDGE)).fetchone()["n"])

    # ------------------------------------------------------------ 流程

    def open_arena(self, requirement_id="R-001", trigger=None, criteria=None,
                   session="ses_planner_1"):
        """走 MCP 工具開場；回傳 (工具結果, arena id)。"""
        result = self.arena_call("fbflow_arena_open", {
            "requirement_id": requirement_id,
            "trigger_reason": trigger if trigger is not None else TRIGGER_CROSS,
            "scoring_criteria": criteria if criteria is not None else CRITERIA,
        }, session)
        arena_id = ""
        rows = self.arena_rows(requirement_id)
        if rows:
            arena_id = rows[-1]["id"]
        return result, arena_id

    def submit_candidate(self, task, index, extra=None):
        """交一名候選的件（`candidate` 物件形狀照 §10.7d）。"""
        candidate = {
            "version": "cand-v1",
            "method": "讀了 fbf_engine/engine.py 與既有測試，列出三個做法",
            "summary": "候選 %d 的一句話方案" % index,
            "design": "候選 %d 的方案全文：改 fbf_engine/engine.py 的派工處" % index,
            "tradeoffs": "候選 %d 犧牲了彈性（少一個設定開關）" % index,
            "risks": "候選 %d 最可能忘記改到呼叫端" % index,
        }
        if extra:
            candidate.update(extra)
        return self.arena_call("fbflow_arena_candidate_complete",
                               {"task_id": task["id"], "candidate": candidate},
                               task["assigned_session"])

    def submit_all_candidates(self, extra=None):
        """依序交齊三名候選（順帶回傳每個提交的結果）。"""
        results = []
        for index, task in enumerate(self.expect_candidates()):
            results.append(self.submit_candidate(task, index, extra))
            self.coordinator.tick()
        return results

    def submit_judge(self, task, scores, grafted=None, unclear=False, synthesis=None):
        """交評判的件（欄位形狀照 §10.7e）。"""
        args = {
            "task_id": task["id"],
            "version": "judge-v1",
            "method": "逐項對評分標準打分，並跑了既有測試",
            "scores": scores,
            "requirement_unclear": unclear,
            "grafted_items": grafted if grafted is not None else [
                {"from_candidate": 1, "item": "把候選一的錯誤處理搬過來",
                 "reason": "那套錯誤處理比主方案完整"}],
            "synthesis": synthesis or ("採用候選零為主，嫁接候選一的錯誤處理，"
                                        "捨棄候選二的額外抽象層"),
        }
        return self.arena_call("fbflow_arena_judge_complete", args,
                               task["assigned_session"])

    def complete_grill(self, task):
        """交訪談的件（既有引擎方法）。"""
        self.coordinator.complete_grill_notes(
            task["id"], task["assigned_session"], INTERVIEW)

    def grill_tasks(self):
        return self.conn.execute(
            "SELECT * FROM tasks WHERE stage = ? ORDER BY created_at, id",
            (workflow.STAGE_GRILL,)).fetchall()


# ---------------------------------------------------------------- 案例 1

class TestTriggerGuard(ArenaHarness):
    """案例 1：觸發判準兩條都不成立 → 被退、不建列、不派工。"""

    def test_trigger_criteria_both_fail_is_rejected(self):
        """兩條都不成立 → 退回 `arena.trigger_not_met`。"""
        result, arena_id = self.open_arena(trigger=TRIGGER_NONE)
        self.assertFalse(result.get("ok"), result)
        self.assertIn("arena.trigger_not_met", self.failure_text(result))
        self.assertEqual("", arena_id, "不該建列")

    def test_rejected_open_creates_no_row_and_no_dispatch(self):
        """被退 → 資料庫無新列、無新派工、journal 無 `arena.opened`。"""
        before_rows = len(self.arena_rows())
        before_tasks = self.arena_task_count()
        result, _ = self.open_arena(trigger=TRIGGER_NONE)
        self.assertFalse(result.get("ok"), result)
        self.assertIn("arena.trigger_not_met", self.failure_text(result))
        self.coordinator.tick()
        self.assertEqual(before_rows, len(self.arena_rows()), "不該建列")
        self.assertEqual(before_tasks, self.arena_task_count(), "不該派工")
        self.assertEqual([], self.journal_rows("arena.opened"))


# ---------------------------------------------------------------- 案例 2

class TestTriggerAccepted(ArenaHarness):
    """案例 2：跨兩個頂層目錄、或不可逆種類 → 開場成功。"""

    def test_cross_module_trigger_opens_arena(self):
        """跨模組（兩個頂層目錄）→ 開場成功。"""
        result, arena_id = self.open_arena(requirement_id="R-001",
                                          trigger=TRIGGER_CROSS)
        self.assertTrue(result.get("ok"), result)
        self.assertTrue(arena_id, "要建一列競賽")
        row = self.arena_row("R-001")
        self.assertEqual("open", row["status"])
        self.assertEqual("R-001", row["requirement_id"])

    def test_cross_module_row_keeps_trigger_and_criteria(self):
        """建列要把（驗證過的）觸發理由與評分標準原樣落表。"""
        self.open_arena(requirement_id="R-001", trigger=TRIGGER_CROSS)
        row = self.arena_row("R-001")
        stored_trigger = json.loads(row["trigger_reason"])
        self.assertEqual(["fbf_engine", "tests"], stored_trigger["top_level_dirs"])
        # **原樣落表**（§10.7b）：`detail` 記的是呼叫端給的那句理由，
        # 不是引擎推導的觸發判準標籤（標籤在 journal 的 `arena.opened`）。
        self.assertEqual(TRIGGER_CROSS["detail"], stored_trigger["detail"])
        stored_criteria = json.loads(row["scoring_criteria"])
        self.assertEqual(3, len(stored_criteria))
        self.assertEqual(100, sum(int(c["weight"]) for c in stored_criteria))

    def test_irreversible_trigger_opens_arena_with_one_top_level_dir(self):
        """不可逆（種類＋路徑＋理由齊全）→ 單一目錄也開場成功。"""
        result, arena_id = self.open_arena(requirement_id="R-002",
                                          trigger=TRIGGER_IRREVERSIBLE)
        self.assertTrue(result.get("ok"), result)
        self.assertTrue(arena_id, "要建一列競賽")
        row = self.arena_row("R-002")
        self.assertEqual("open", row["status"])
        stored = json.loads(row["trigger_reason"])
        self.assertEqual("data_structure", stored["irreversible_kind"])
        self.assertEqual(["fbf_engine/store.py"], stored["affected_paths"])

    def test_opening_leaves_journal_trace(self):
        """開場成功 → journal 記 `arena.opened`（帶需求編號）。"""
        self.open_arena(requirement_id="R-001", trigger=TRIGGER_CROSS)
        rows = self.journal_rows("arena.opened")
        self.assertTrue(rows, "開場要留痕")
        detail = json.loads(rows[-1]["detail"] or "{}")
        self.assertIn("R-001", json.dumps(detail, ensure_ascii=False))


# ---------------------------------------------------------------- 案例 3

class TestCriteriaGuard(ArenaHarness):
    """案例 3：評分標準形狀不對 → 被退。"""

    def test_weights_not_summing_to_100_is_rejected(self):
        """權重加總不是 100 → 退回 `arena.criteria_invalid`。"""
        result, arena_id = self.open_arena(criteria=CRITERIA_BAD_SUM)
        self.assertFalse(result.get("ok"), result)
        self.assertIn("arena.criteria_invalid", self.failure_text(result))
        self.assertEqual("", arena_id, "不該建列")

    def test_only_two_criteria_is_rejected(self):
        """只有兩筆標準 → 退回 `arena.criteria_invalid`。"""
        result, arena_id = self.open_arena(criteria=CRITERIA_TWO)
        self.assertFalse(result.get("ok"), result)
        self.assertIn("arena.criteria_invalid", self.failure_text(result))
        self.assertEqual("", arena_id, "不該建列")

    def test_engine_open_also_reports_the_gap_code(self):
        """引擎層的開場也要把缺口代碼報出來（不是只丟一句話）。"""
        ok, message = self.engine_open("R-001", TRIGGER_CROSS, CRITERIA_BAD_SUM)
        self.assertFalse(ok, "權重加總不對要被退")
        self.assertIn("arena.criteria_invalid", message)


# ---------------------------------------------------------------- 案例 4

class TestModelGuard(ArenaHarness):
    """案例 4：模型設定 → `arena.judge_same_model`／`arena.model_unconfigured`。"""

    def test_judge_model_same_as_a_candidate_model_is_rejected(self):
        """評判模型跟其中一名候選同模型 → 退回 `arena.judge_same_model`。"""
        self._set_setting(SETTING_JUDGE_MODEL, "  CAND-MODEL-B  ")
        result, arena_id = self.open_arena()
        self.assertFalse(result.get("ok"), result)
        self.assertIn("arena.judge_same_model", self.failure_text(result))
        self.assertEqual("", arena_id, "不該建列")

    def test_missing_candidate_models_setting_is_rejected(self):
        """設定表缺候選模型 → 退回 `arena.model_unconfigured`。"""
        self._drop_setting(SETTING_CANDIDATE_MODELS)
        result, arena_id = self.open_arena()
        self.assertFalse(result.get("ok"), result)
        self.assertIn("arena.model_unconfigured", self.failure_text(result))
        self.assertEqual("", arena_id, "不該建列")

    def test_missing_judge_model_setting_is_rejected(self):
        """設定表缺評判模型 → 退回 `arena.model_unconfigured`。"""
        self._drop_setting(SETTING_JUDGE_MODEL)
        result, arena_id = self.open_arena()
        self.assertFalse(result.get("ok"), result)
        self.assertIn("arena.model_unconfigured", self.failure_text(result))
        self.assertEqual("", arena_id, "不該建列")


# ---------------------------------------------------------------- 案例 5

class TestCandidateDispatch(ArenaHarness):
    """案例 5：開場恰好派三名候選、取向依序正確、三個不同工作階段。"""

    def test_open_dispatches_exactly_three_candidates(self):
        """開場 → 恰好三列候選派工。"""
        self.open_arena()
        self.coordinator.tick()
        self.assertEqual(3, len(self.expect_candidates()))

    def test_candidates_go_to_three_different_sessions(self):
        """三名候選 → 三個不同的工作階段（不准同一個 session 連做兩份）。"""
        self.open_arena()
        self.coordinator.tick()
        sessions = [task["assigned_session"] for task in self.expect_candidates()]
        self.assertEqual(3, len(sessions))
        self.assertEqual(3, len(set(sessions)), "三名候選要派給三個不同工作階段")

    def test_candidate_tasks_are_arena_shaped_without_work(self):
        """候選派工紀錄：`stage=arena_candidate`、`dispatch_shape=arena`、不掛工單。"""
        self.open_arena()
        self.coordinator.tick()
        for task in self.expect_candidates():
            self.assertEqual(STAGE_CANDIDATE, task["stage"])
            self.assertEqual("arena", task["dispatch_shape"])
            self.assertIn(task["work_id"], (None, ""))
            self.assertIn(task["issue_id"], (None, ""))

    def test_dispatch_journal_records_arena_candidate_index_and_model(self):
        """journal `arena.dispatch` 記下 arena 編號、候選序號、模型。"""
        self.open_arena()
        self.coordinator.tick()
        arena_id = self.arena_row("R-001")["id"]
        records = self.dispatch_records(arena_id)
        self.assertEqual(3, len(records))
        indexes = sorted(int(r["candidate_index"]) for r in records)
        self.assertEqual([0, 1, 2], indexes)
        models = {r["model"] for r in records}
        self.assertTrue(models.issubset(set(CANDIDATE_MODELS)),
                        "派工紀錄的模型必須來自設定表")

    def test_candidate_orientations_are_in_order(self):
        """三名候選的取向依序是：最小改動、結構最乾淨、風險最低。"""
        self.open_arena()
        self.coordinator.tick()
        tasks = self.expect_candidates()
        for index, task in enumerate(tasks):
            payload = self.dispatch_payload(task["id"])
            self.assertTrue(payload, "候選 %d 要拿到提示詞" % index)
            self.assertIn(ORIENTATIONS[index], payload,
                          "候選 %d 的取向要是 %s" % (index, ORIENTATIONS[index]))

    def test_candidate_prompt_hides_scoring_criteria(self):
        """候選提示詞不准出現任何評分標準名稱。"""
        self.open_arena()
        self.coordinator.tick()
        arena_id = self.arena_row("R-001")["id"]
        for index in range(3):
            text = prompts.render_arena_candidate_prompt(arena_id, index,
                                                          project_root=self.tmp)
            self.assertTrue(text, "候選 %d 的提示詞不能是空的" % index)
            for criterion in CRITERIA:
                self.assertNotIn(criterion["name"], text,
                                 "候選提示詞不能洩漏評分標準名稱")

    def test_judge_prompt_contains_all_scoring_criteria(self):
        """評判提示詞要帶全部標準（名稱＋權重）。"""
        self.open_arena()
        self.coordinator.tick()
        self.submit_all_candidates()
        arena_id = self.arena_row("R-001")["id"]
        text = prompts.render_arena_judge_prompt(arena_id, project_root=self.tmp)
        self.assertTrue(text, "評判提示詞不能是空的")
        for criterion in CRITERIA:
            self.assertIn(criterion["name"], text,
                          "評判提示詞要帶全部評分標準")
            self.assertIn(str(criterion["weight"]), text,
                          "評判提示詞要帶評分標準的權重")

    def test_stage_constants_are_written_down(self):
        """階段常數的字面值寫死在 `workflow.py`。"""
        self.assertEqual("arena_candidate", workflow.STAGE_ARENA_CANDIDATE)
        self.assertEqual("arena_judge", workflow.STAGE_ARENA_JUDGE)


# ---------------------------------------------------------------- 案例 6

class TestCandidateSubmission(ArenaHarness):
    """案例 6：候選交件（自填模型被忽略）、交齊兩名不派評判、交齊三名自動派。"""

    def test_self_reported_model_is_ignored(self):
        """交件者自填的 `model` 一律忽略 → 落表的是派工紀錄的模型。"""
        self.open_arena()
        self.coordinator.tick()
        self.submit_candidate(self.expect_candidates()[0], 0,
                              extra={"model": "SELF-REPORTED-MODEL"})
        self.coordinator.tick()
        arena_id = self.arena_row("R-001")["id"]
        candidates = json.loads(self.arena_row("R-001")["candidates"])
        stored = [c for c in candidates if int(c["candidate_index"]) == 0]
        self.assertEqual(1, len(stored), "候選 0 要落表")
        self.assertNotEqual("SELF-REPORTED-MODEL", stored[0]["model"],
                            "自填的模型不准被採用")
        dispatch_model = None
        for record in self.dispatch_records(arena_id):
            if int(record["candidate_index"]) == 0:
                dispatch_model = record["model"]
        self.assertIsNotNone(dispatch_model, "要有這名候選的派工紀錄")
        self.assertEqual(dispatch_model, stored[0]["model"],
                         "落表的模型必須是派工紀錄的模型")

    def test_self_reported_model_is_left_in_the_journal(self):
        """被忽略的自填模型要留痕（journal 看得到）。"""
        self.open_arena()
        self.coordinator.tick()
        self.submit_candidate(self.expect_candidates()[0], 0,
                              extra={"model": "SELF-REPORTED-MODEL"})
        self.coordinator.tick()
        found = False
        for row in self.conn.execute(
                "SELECT detail FROM journal ORDER BY seq").fetchall():
            if "SELF-REPORTED-MODEL" in (row["detail"] or ""):
                found = True
                break
        self.assertTrue(found, "被忽略的自填模型要在 journal 留痕")

    def test_two_candidates_do_not_dispatch_the_judge(self):
        """只交齊兩名 → 不派評判棒。"""
        self.open_arena()
        self.coordinator.tick()
        tasks = self.expect_candidates()
        self.submit_candidate(tasks[0], 0)
        self.coordinator.tick()
        self.submit_candidate(tasks[1], 1)
        self.coordinator.tick()
        self.assertEqual([], self.judge_tasks(), "還沒交齊三名，不准派評判")

    def test_three_candidates_automatically_dispatch_the_judge(self):
        """三名交齊 → 引擎自動派評判棒（不用再呼叫任何工具）。"""
        self.open_arena()
        self.coordinator.tick()
        self.submit_all_candidates()
        self.coordinator.tick()
        judge = self.expect_judge()
        self.assertEqual(STAGE_JUDGE, judge["stage"])
        self.assertEqual("arena", judge["dispatch_shape"])

    def test_judge_goes_to_a_session_no_candidate_used(self):
        """評判必須派給與三名候選都不同的工作階段。"""
        self.open_arena()
        self.coordinator.tick()
        self.submit_all_candidates()
        self.coordinator.tick()
        candidate_sessions = {t["assigned_session"] for t in self.expect_candidates()}
        judge = self.expect_judge()
        self.assertNotIn(judge["assigned_session"], candidate_sessions,
                         "評判不准跟候選同一個工作階段")

    def test_candidate_rows_keep_the_contract_fields(self):
        """候選落表的欄位照 §10.7d（`score` 先是空值）。"""
        self.open_arena()
        self.coordinator.tick()
        self.submit_candidate(self.expect_candidates()[0], 0)
        self.coordinator.tick()
        candidates = json.loads(self.arena_row("R-001")["candidates"])
        self.assertEqual(1, len(candidates))
        entry = candidates[0]
        for key in ("candidate_index", "model", "version", "method", "summary",
                    "design", "tradeoffs", "risks", "score"):
            self.assertIn(key, entry, "候選紀錄要有 %s" % key)
        self.assertIsNone(entry["score"], "評判前分數是空的")


# ---------------------------------------------------------------- 案例 7

class TestGraftGuard(ArenaHarness):
    """案例 7：嫁接守衛 → `arena.graft_missing`。"""

    def _open_with_judge_task(self):
        self.open_arena()
        self.coordinator.tick()
        self.submit_all_candidates()
        self.coordinator.tick()
        return self.expect_judge()

    def test_empty_graft_list_is_rejected(self):
        """嫁接項是空陣列 → 退回 `arena.graft_missing`，競賽維持 `open`。"""
        judge = self._open_with_judge_task()
        result = self.submit_judge(judge, {"0": 70, "1": 65, "2": 60}, grafted=[])
        self.assertFalse(result.get("ok"), result)
        self.assertIn("arena.graft_missing", self.failure_text(result))
        self.assertEqual("open", self.arena_row("R-001")["status"],
                         "被退的評判不能改動競賽狀態")

    def test_three_graft_items_are_rejected(self):
        """嫁接 3 筆 → 退回 `arena.graft_missing`。"""
        judge = self._open_with_judge_task()
        grafted = [{"from_candidate": i, "item": "嫁接項 %d" % i, "reason": "值得保留"}
                   for i in range(3)]
        result = self.submit_judge(judge, {"0": 70, "1": 65, "2": 60}, grafted=grafted)
        self.assertFalse(result.get("ok"), result)
        self.assertIn("arena.graft_missing", self.failure_text(result))
        self.assertEqual("open", self.arena_row("R-001")["status"])

    def test_one_graft_item_is_accepted(self):
        """嫁接 1 筆 → 合法通過（競賽進入終態）。"""
        judge = self._open_with_judge_task()
        result = self.submit_judge(judge, {"0": 70, "1": 65, "2": 60})
        self.assertTrue(result.get("ok"), result)
        self.assertIn(self.arena_row("R-001")["status"], ("judged", "returned_to_grill"))

    def test_rejected_judge_keeps_the_task_open_for_resubmission(self):
        """被退的評判棒可以重交（競賽維持進行中）。"""
        judge = self._open_with_judge_task()
        self.submit_judge(judge, {"0": 70, "1": 65, "2": 60}, grafted=[])
        row = self.conn.execute(
            "SELECT status FROM tasks WHERE id = ?", (judge["id"],)).fetchone()
        self.assertEqual("open", row["status"], "被退的評判棒要留著等重交")


# ---------------------------------------------------------------- 案例 8

class TestDivergence(ArenaHarness):
    """案例 8：分差與 `requirement_unclear` → 評判／退回訪談。"""

    def _open_with_judge_task(self):
        self.open_arena()
        self.coordinator.tick()
        self.submit_all_candidates()
        self.coordinator.tick()
        return self.expect_judge()

    def test_spread_of_39_is_judged(self):
        """分差 39 分且需求清楚 → 狀態 `judged`，分歧紀錄差值正確。"""
        judge = self._open_with_judge_task()
        result = self.submit_judge(judge, {"0": 93, "1": 67, "2": 54})
        self.assertTrue(result.get("ok"), result)
        row = self.arena_row("R-001")
        self.assertEqual("judged", row["status"])
        divergence = json.loads(row["divergence"])
        self.assertEqual(93, int(divergence["max_score"]))
        self.assertEqual(54, int(divergence["min_score"]))
        self.assertEqual(39, int(divergence["spread"]))
        self.assertFalse(divergence["requirement_unclear"])
        self.assertFalse(divergence["diverged"])

    def test_judged_arena_stores_scores_synthesis_and_journal(self):
        """評判完成 → 分數寫回候選、合成結論落表、journal 記 `arena.judged`。"""
        judge = self._open_with_judge_task()
        self.submit_judge(judge, {"0": 93, "1": 67, "2": 54})
        row = self.arena_row("R-001")
        candidates = json.loads(row["candidates"])
        scores = {int(c["candidate_index"]): c["score"] for c in candidates}
        self.assertEqual(93, int(scores[0]))
        self.assertEqual(54, int(scores[2]))
        self.assertTrue(row["synthesis"], "合成結論要落表")
        self.assertTrue(json.loads(row["grafted_items"]), "嫁接項要落表")
        self.assertTrue(self.journal_rows("arena.judged"), "要留痕")

    def test_spread_of_exactly_40_returns_to_grill(self):
        """分差恰好 40 分 → 狀態 `returned_to_grill`，並自動派訪談棒。"""
        judge = self._open_with_judge_task()
        result = self.submit_judge(judge, {"0": 93, "1": 67, "2": 53})
        self.assertTrue(result.get("ok"), result)
        self.assertEqual("returned_to_grill", self.arena_row("R-001")["status"])
        divergence = json.loads(self.arena_row("R-001")["divergence"])
        self.assertEqual(40, int(divergence["spread"]))
        self.assertTrue(divergence["diverged"])
        self.coordinator.tick()
        grills = self.grill_tasks()
        self.assertTrue(grills, "分歧要自動派訪談棒")
        self.assertTrue(self.journal_rows("arena.returned_to_grill"), "要留痕")

    def test_requirement_unclear_also_returns_to_grill(self):
        """分差小但 `requirement_unclear` 為真 → 一樣退回訪談。"""
        judge = self._open_with_judge_task()
        result = self.submit_judge(judge, {"0": 70, "1": 65, "2": 60}, unclear=True)
        self.assertTrue(result.get("ok"), result)
        self.assertEqual("returned_to_grill", self.arena_row("R-001")["status"])
        divergence = json.loads(self.arena_row("R-001")["divergence"])
        self.assertTrue(divergence["requirement_unclear"])
        self.assertTrue(divergence["diverged"])


# ---------------------------------------------------------------- 案例 9

class TestScoreGuard(ArenaHarness):
    """案例 9：分數形狀不對 → `arena.score_invalid`。"""

    def _open_with_judge_task(self):
        self.open_arena()
        self.coordinator.tick()
        self.submit_all_candidates()
        self.coordinator.tick()
        return self.expect_judge()

    def test_missing_score_key_is_rejected(self):
        """分數缺一鍵 → 退回 `arena.score_invalid`。"""
        judge = self._open_with_judge_task()
        result = self.submit_judge(judge, {"0": 70, "1": 65})
        self.assertFalse(result.get("ok"), result)
        self.assertIn("arena.score_invalid", self.failure_text(result))
        self.assertEqual("open", self.arena_row("R-001")["status"])

    def test_score_over_100_is_rejected(self):
        """分數超過 100 → 退回 `arena.score_invalid`。"""
        judge = self._open_with_judge_task()
        result = self.submit_judge(judge, {"0": 70, "1": 65, "2": 150})
        self.assertFalse(result.get("ok"), result)
        self.assertIn("arena.score_invalid", self.failure_text(result))
        self.assertEqual("open", self.arena_row("R-001")["status"])


# ---------------------------------------------------------------- 案例 10

class TestAlreadyJudged(ArenaHarness):
    """案例 10：已評判的需求不能再開；同一需求不能同時開兩場。"""

    def _judged_arena(self, requirement_id="R-001"):
        self.open_arena(requirement_id=requirement_id)
        self.coordinator.tick()
        self.submit_all_candidates()
        self.coordinator.tick()
        judge = self.expect_judge()
        result = self.submit_judge(judge, {"0": 70, "1": 65, "2": 60})
        self.assertTrue(result.get("ok"), result)
        self.assertEqual("judged", self.arena_row(requirement_id)["status"])

    def test_judged_requirement_cannot_open_again(self):
        """已評判的需求再開場 → 退回 `arena.already_judged`。"""
        self._judged_arena("R-001")
        before = len(self.arena_rows("R-001"))
        result, arena_id = self.open_arena(requirement_id="R-001")
        self.assertFalse(result.get("ok"), result)
        self.assertIn("arena.already_judged", self.failure_text(result))
        self.assertEqual(before, len(self.arena_rows("R-001")), "不該多建一列")

    def test_second_open_arena_for_same_requirement_is_blocked(self):
        """同一需求同時開第二場進行中的競賽 → 被擋。"""
        first, _ = self.open_arena(requirement_id="R-001")
        self.assertTrue(first.get("ok"), first)
        before = len(self.arena_rows("R-001"))
        result, _ = self.open_arena(requirement_id="R-001")
        self.assertFalse(result.get("ok"), result)
        self.assertEqual(before, len(self.arena_rows("R-001")),
                         "同一需求不准同時有兩場進行中的競賽")


# ---------------------------------------------------------------- 案例 11

class TestGrillAfterDivergence(ArenaHarness):
    """案例 11：退回訪談 → 訪談提示詞帶分歧紀錄與分數；訪談完成不重派。"""

    def _returned_arena(self):
        self.open_arena()
        self.coordinator.tick()
        self.submit_all_candidates()
        self.coordinator.tick()
        judge = self.expect_judge()
        result = self.submit_judge(judge, {"0": 93, "1": 67, "2": 53},
                                   synthesis=DIVERGED_SYNTHESIS)
        self.assertTrue(result.get("ok"), result)
        self.coordinator.tick()
        grills = self.grill_tasks()
        self.assertTrue(grills, "分歧要派訪談棒")
        return grills[-1]

    def test_grill_prompt_contains_divergence_and_candidate_scores(self):
        """訪談提示詞要帶這場競賽的分歧紀錄與候選分數。"""
        grill = self._returned_arena()
        payload = self.dispatch_payload(grill["id"])
        self.assertTrue(payload, "訪談棒要拿到提示詞")
        self.assertIn("93", payload, "訪談提示詞要帶候選分數")
        self.assertIn("53", payload, "訪談提示詞要帶候選分數")
        self.assertIn("40", payload, "訪談提示詞要帶分差（分歧紀錄）")

    def test_grill_prompt_contains_candidate_summaries_and_synthesis(self):
        """訪談提示詞要帶三名候選的摘要與合成結論。"""
        grill = self._returned_arena()
        payload = self.dispatch_payload(grill["id"])
        self.assertIn("候選 0 的一句話方案", payload)
        self.assertIn("候選 1 的一句話方案", payload)
        self.assertIn("候選 2 的一句話方案", payload)
        self.assertIn("分歧出在", payload, "訪談提示詞要帶合成結論")

    def test_completed_grill_is_not_dispatched_again_for_the_same_arena(self):
        """訪談完成後不再重派同一場的分歧訪談。"""
        grill = self._returned_arena()
        before = {t["id"] for t in self.grill_tasks()}
        self.complete_grill(grill)
        self.coordinator.tick()
        self.coordinator.tick()
        after = {t["id"] for t in self.grill_tasks()}
        self.assertEqual(before, after, "同一場的分歧訪談不准再派一次")
        open_grills = [t for t in self.grill_tasks() if t["status"] == "open"]
        self.assertEqual([], open_grills, "訪談完成後不准還有開著的訪談棒")

    def test_grill_done_is_recorded_in_the_journal(self):
        """訪談完成 → journal 記 `arena.grill_done`（綁競賽編號）。"""
        grill = self._returned_arena()
        arena_id = self.arena_row("R-001")["id"]
        self.complete_grill(grill)
        rows = self.journal_rows("arena.grill_done")
        self.assertTrue(rows, "訪談完成要綁競賽編號留痕")
        self.assertIn(arena_id, json.dumps(
            json.loads(rows[-1]["detail"] or "{}"), ensure_ascii=False))

    def test_divergence_grill_is_dispatched_for_that_requirement(self):
        """這場訪談是為那條需求派的（journal 要綁得到需求編號）。"""
        self._returned_arena()
        rows = self.conn.execute(
            "SELECT op, detail FROM journal WHERE op LIKE 'grill.%'"
            " OR op LIKE 'arena.%' ORDER BY seq").fetchall()
        hits = [row["op"] for row in rows if "R-001" in (row["detail"] or "")]
        self.assertTrue(hits, "分歧訪談要在 journal 綁得到它那一條需求")

    def test_arena_grill_writes_the_interview_record_without_touching_confirmed(self):
        """分歧訪談交件 → 訪談紀錄要寫進這條需求（§10.7e 的例外），但不動確認時間。"""
        grill = self._returned_arena()
        before = self.conn.execute(
            "SELECT confirmed_at FROM requirements WHERE id = 'R-001'").fetchone()
        self.complete_grill(grill)
        row = self.conn.execute(
            "SELECT interview, confirmed_at FROM requirements WHERE id = 'R-001'").fetchone()
        self.assertTrue((row["interview"] or "").strip(),
                        "分歧訪談的紀錄要寫進需求（否則會一直被重派）")
        self.assertEqual(before["confirmed_at"], row["confirmed_at"],
                         "訪談不准改需求的確認時間")


# ---------------------------------------------------------------- 案例 12

class TestLegacyDatabase(ArenaHarness):
    """案例 12：舊資料庫開新版不炸，新表存在，舊需求讀得出來。"""

    def test_legacy_db_opens_and_keeps_old_requirements(self):
        """把 `design_arena` 表拿掉（＝競賽施工前的舊庫）→ 重開不炸、舊需求還在、
        新版的競賽功能也跑得起來。"""
        with store.tx(self.conn):
            self.conn.execute("DROP TABLE IF EXISTS design_arena")
        self.coordinator.close()

        reopened = engine.Coordinator(self.tmp)
        self.addCleanup(reopened.close)
        tables = {row["name"] for row in reopened.conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()}
        self.assertIn("design_arena", tables, "新表要補回來")
        row = reopened.conn.execute(
            "SELECT text FROM requirements WHERE id = 'R-001'").fetchone()
        self.assertIsNotNone(row, "舊需求要讀得出來")
        self.assertEqual("做出可驗收的產物", row["text"])

        # 舊庫開新版 → 新功能也要能在舊資料上跑（不是只把表補回來）。
        ok, message = self.engine_open_on(reopened, "R-001", TRIGGER_CROSS, CRITERIA)
        self.assertTrue(ok, "舊庫開新版要能開競賽：%s" % message)
        arena = reopened.conn.execute(
            "SELECT requirement_id, status FROM design_arena"
            " WHERE requirement_id = 'R-001'").fetchone()
        self.assertIsNotNone(arena, "舊庫開新版要能建列")
        self.assertEqual("open", arena["status"])


# ---------------------------------------------------------------- 案例 12（續）

class TestArenaContractSurface(ArenaHarness):
    """競賽的公開介面：工具表裡要真的註冊了那三個工具。"""

    def test_three_arena_tools_are_registered(self):
        """三個競賽工具都要在 `mcp_server.TOOLS` 裡（代理才看得到）。"""
        names = {tool["name"] for tool in mcp_server.TOOLS}
        for name in ("fbflow_arena_open", "fbflow_arena_candidate_complete",
                     "fbflow_arena_judge_complete"):
            self.assertIn(name, names, "少了 %s" % name)

if __name__ == "__main__":
    unittest.main()
