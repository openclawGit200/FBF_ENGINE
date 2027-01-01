"""FBF ENGINE 的 MCP 介面層測試。

這裡測的是**契約**：回應外殼、欄位白名單、角色白名單、版本檢查、
**host 綁定身分**、多專案解析、以及同一組參數重送要冪等。

**沒有測真實 OpenCode**——真實 TUI／回執／多 session 接力必須標
`REAL_PASS` 或 `NOT_RUN`，不可用 mock 冒充（規格第 10 節）。
"""
from __future__ import annotations

import json
import os
import re
import shutil
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from fbf_engine import engine, mcp_server, paths, platform, prompts, store, workflow  # noqa: E402

PLANNER = "ses_planner"
THINKER = "ses_thinker"
WORKER = "ses_worker"


def fake_verifier(endpoint, session_id, message_id, task_id,
                  dispatched_at=None, submitted_at=None, binary="opencode"):
    return {"verified": True, "reason": "", "platform": "test",
            "message_id": message_id, "session_id": session_id,
            "model_id": "test/model", "context_id": "ctx-" + str(message_id),
            "finish": "stop", "detail": {}}


def fake_context_verifier(endpoint, context_id, parent_session_id, binary):
    return {"verified": True, "reason": "", "platform": "test",
            "context_id": context_id, "model_id": "test/model", "finish": "stop",
            "detail": {"via": "test"}}


class MCPHarness(unittest.TestCase):
    """一個暫存專案 ＋ 一個 MCP 伺服器。

    **專案是綁在 `FBF_PROJECT_ROOT` 的**（等同專案層 opencode.json 的設定），
    所以測試不會碰到全域註冊表。
    """

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="fbf-mcp-")
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self._old_root = os.environ.get(mcp_server.ENV_PROJECT_ROOT)
        self._old_token = os.environ.get(mcp_server.ENV_SESSION_TOKEN)
        os.environ[mcp_server.ENV_PROJECT_ROOT] = self.tmp

        self.server = mcp_server.MCPServer(resident=False)
        # 先把專案正本建好（**MCP 不會自動建立**——那是不該發生的副作用）
        seed = store.connect(self.tmp)
        store.init_db(seed)
        seed.close()
        self.coordinator = self.server.coordinator_for(self.tmp)
        self.coordinator.verifier = fake_verifier
        self.coordinator.context_verifier = fake_context_verifier
        self.addCleanup(self.server.close)
        self.addCleanup(self._restore_env)
        self.conn = self.coordinator.conn
        self.uuids = {}

        # host CLI 掃描要擋掉——`tick()` 的 auto-enroll 會把**真的**宿主 session
        # 填進測試專案的空席位，測試自己的 session 就認不到席位、
        # 派工也派到真的 session（實測踩過：整批測試紅在「task 不是派給你的」）。
        self._real_host_scan = platform.hostterm.scan_sessions
        platform.hostterm.scan_sessions = lambda cli="", timeout=20: []
        self.addCleanup(self._restore_platform)

        # 角色席位（人類先建，session 才認領）
        with store.tx(self.conn):
            for role, short in (("PLANNER", "P1"), ("THINKER", "T1"), ("WORKER", "W1")):
                self.conn.execute(
                    "INSERT INTO roles(role, short_name, session_id, agent, status,"
                    " project_code, workdir, created_at) VALUES (?,?,NULL,?, 'active', '', '', ?)",
                    (role, short, "opencode", store.now()))
            self.conn.execute(
                "INSERT INTO requirements(id, text, success_criterion, confirmed_at,"
                " created_at) VALUES ('R-001','做東西','做出來',?,?)",
                (store.now(), store.now()))

    def _restore_env(self):
        for key, value in ((mcp_server.ENV_PROJECT_ROOT, self._old_root),
                           (mcp_server.ENV_SESSION_TOKEN, self._old_token)):
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value

    def _restore_platform(self):
        platform.hostterm.scan_sessions = self._real_host_scan

    # ------------------------------------------------------------ 工具

    def call(self, name, args, session=PLANNER, token=None):
        """用 **host 綁定**（`_meta` session id）呼叫。

        寫入工具會自動帶上這個 session 在註冊時拿到的 UUID
        （規格：UUID 是附加校驗，登記了就必須帶）。
        """
        if name in ("fbflow_report_work", "fbflow_report_issue",
                    "fbflow_report_milestone"):
            args = dict(args)
            args.setdefault("session_uuid", self.uuids.get(session, ""))
        params = {"_meta": {mcp_server.META_SESSION_KEY: session}} if session else {}
        if token:
            os.environ[mcp_server.ENV_SESSION_TOKEN] = token
        else:
            os.environ.pop(mcp_server.ENV_SESSION_TOKEN, None)
        return self.server.call_tool(name, args, params)

    def register(self, session, role, short_name):
        result = self.call("fbflow_register",
                           {"role": role, "short_name": short_name}, session=session)
        if result.get("ok"):
            self.uuids[session] = result["data"]["session_uuid"]
        return result

    def bind_all(self):
        self.register(PLANNER, "PLANNER", "P1")
        self.register(THINKER, "THINKER", "T1")
        self.register(WORKER, "WORKER", "W1")

    def make_work(self):
        return self.coordinator.create_work(
            "測試工單", "R-001", "內容", [])


# ---------------------------------------------------------------- 身分

#: **事前驗尸**：三個死因＋對策（2026-12-12 DEC-031）。
PREMORTEM = [
    {"cause": "輸入資料根本不存在", "mitigation": "先做資料落地"},
    {"cause": "沒人會用這個流程", "mitigation": "先找一個真實用例"},
    {"cause": "做完也驗不出來", "mitigation": "補上可跑的驗收腳本"},
]


class TestIdentity(MCPHarness):

    def test_missing_host_session_blocks_write_tools(self):
        """沒有 host 綁定的 session id → 寫入工具關閉。"""
        result = self.call("fbflow_work_create",
                           {"title": "x", "requirement_id": "R-001", "content": "y"},
                           session=None)
        self.assertFalse(result["ok"])
        self.assertEqual(result["code"], mcp_server.CODE_SESSION_UNVERIFIED)

    def test_register_binds_host_session_and_issues_uuid(self):
        result = self.register(PLANNER, "PLANNER", "P1")
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["data"]["session_id"], PLANNER)
        self.assertTrue(result["data"]["session_uuid"])
        self.assertIn("PLANNER", result["data"]["prompt"])
        # UUID 明文不得落在資料庫
        row = self.conn.execute(
            "SELECT uuid_sha256 FROM roles WHERE session_id = ?", (PLANNER,)).fetchone()
        self.assertNotEqual(row["uuid_sha256"], result["data"]["session_uuid"])
        self.assertEqual(len(row["uuid_sha256"]), 64)

    def test_register_refuses_slot_taken_by_other_session(self):
        self.register(PLANNER, "PLANNER", "P1")
        result = self.register(THINKER, "PLANNER", "P1")
        self.assertFalse(result["ok"])
        self.assertEqual(result["code"], "ROLE-SLOT-TAKEN")

    def test_register_unknown_slot_rejected(self):
        result = self.register(PLANNER, "PLANNER", "NOPE")
        self.assertFalse(result["ok"])
        self.assertEqual(result["code"], "ROLE-SLOT-NOT-FOUND")

    def test_env_token_is_fallback_identity(self):
        """備援：環境變數 token 對到憑證表。"""
        os.makedirs(os.path.join(self.tmp, mcp_server.CREDENTIALS_DIR), exist_ok=True)
        with open(os.path.join(self.tmp, mcp_server.CREDENTIALS_DIR,
                               mcp_server.CREDENTIALS_FILE), "w", encoding="utf-8") as fh:
            json.dump({"sessions": {"tok-1": {"session_id": PLANNER, "role": "PLANNER"}}}, fh)
        result = self.call("fbflow_status", {}, session=None, token="tok-1")
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["data"]["session_id"], PLANNER)

    def test_uuid_mismatch_is_rejected(self):
        self.bind_all()
        work_id = self.make_work()
        self.coordinator.tick()
        task = self.conn.execute(
            "SELECT * FROM tasks WHERE work_id = ? AND status = 'open'", (work_id,)).fetchone()
        version = self.conn.execute(
            "SELECT version FROM works WHERE id = ?", (work_id,)).fetchone()["version"]
        result = self.call("fbflow_report_work", {
            "task_id": task["id"], "work_id": work_id, "expected_version": version,
            "stage": "design", "payload": {}, "message_id": "m1",
            "session_uuid": "wrong-uuid"}, session=THINKER)
        self.assertFalse(result["ok"])
        self.assertEqual(result["code"], mcp_server.CODE_SESSION_UNVERIFIED)

    def test_the_unverified_message_says_how_to_get_a_new_uuid(self):
        """**UUID 掉了要自己脫困**——錯誤訊息必須寫出重新認領這條路。

        實測 2026-12-01：session 被 `/clear` 清掉 UUID → 角色只會回報
        「我拿不到 UUID」→ 單子卡死 → 最後要人把 UUID 貼回去。
        **引擎手裡就有出路**（`fbflow_register` 會發新的 UUID）→ 訊息要寫。
        """
        self.bind_all()
        work_id = self.make_work()
        self.coordinator.tick()
        task = self.conn.execute(
            "SELECT * FROM tasks WHERE work_id = ? AND status = 'open'", (work_id,)).fetchone()
        version = self.conn.execute(
            "SELECT version FROM works WHERE id = ?", (work_id,)).fetchone()["version"]
        result = self.call("fbflow_report_work", {
            "task_id": task["id"], "work_id": work_id, "expected_version": version,
            "stage": "design", "payload": {}, "message_id": "m1",
            "session_uuid": ""}, session=THINKER)
        self.assertFalse(result["ok"])
        message = result.get("message") or ""
        self.assertIn("fbflow_register", message,
                      "錯誤訊息必須寫出重新認領（拿新 UUID）的下一步")
        self.assertIn("雜湊", message,
                      "要說明為什麼引擎給不回舊值（正本只存雜湊）")

    def test_reregistering_recovers_a_session_that_lost_its_uuid(self):
        """**重新認領 → 拿得到新 UUID → 立刻能交件**（死結的正式出口）。"""
        self.bind_all()
        work_id = self.make_work()
        self.coordinator.tick()
        task = self.conn.execute(
            "SELECT * FROM tasks WHERE work_id = ? AND status = 'open'", (work_id,)).fetchone()
        version = self.conn.execute(
            "SELECT version FROM works WHERE id = ?", (work_id,)).fetchone()["version"]
        args = {
            "task_id": task["id"], "work_id": work_id, "expected_version": version,
            "stage": "design", "payload": {}, "message_id": "m1",
            "session_uuid": ""}
        self.assertFalse(self.call("fbflow_report_work", args,
                                   session=THINKER)["ok"])
        # **同一個 session 重新認領**（不是別的 session 搶席位）
        again = self.call("fbflow_register",
                           {"role": "THINKER", "short_name": "T1"}, session=THINKER)
        self.assertTrue(again["ok"], again)
        new_uuid = again["data"]["session_uuid"]
        self.assertTrue(new_uuid)
        args["session_uuid"] = new_uuid
        self.assertTrue(self.call("fbflow_report_work", args,
                                   session=THINKER)["ok"])

    def test_no_uuid_registered_still_passes_host_binding(self):
        """沒有登記 UUID 的 session → host 綁定就足以放行。"""
        self.bind_all()
        with store.tx(self.conn):
            self.conn.execute("UPDATE roles SET uuid_sha256 = NULL WHERE session_id = ?",
                              (THINKER,))
        work_id = self.make_work()
        self.coordinator.tick()
        task = self.conn.execute(
            "SELECT * FROM tasks WHERE work_id = ? AND status = 'open'", (work_id,)).fetchone()
        version = self.conn.execute(
            "SELECT version FROM works WHERE id = ?", (work_id,)).fetchone()["version"]
        result = self.call("fbflow_report_work", {
            "task_id": task["id"], "work_id": work_id, "expected_version": version,
            "stage": "design", "payload": {}, "message_id": "m1",
            "session_uuid": ""}, session=THINKER)
        self.assertTrue(result["ok"], result)

    def test_registered_uuid_must_be_presented(self):
        """登記了 UUID 卻不帶 → 不放行。"""
        self.bind_all()
        work_id = self.make_work()
        self.coordinator.tick()
        task = self.conn.execute(
            "SELECT * FROM tasks WHERE work_id = ? AND status = 'open'", (work_id,)).fetchone()
        version = self.conn.execute(
            "SELECT version FROM works WHERE id = ?", (work_id,)).fetchone()["version"]
        result = self.call("fbflow_report_work", {
            "task_id": task["id"], "work_id": work_id, "expected_version": version,
            "stage": "design", "payload": {}, "message_id": "m1",
            "session_uuid": ""}, session=THINKER)
        self.assertFalse(result["ok"])
        self.assertEqual(result["code"], mcp_server.CODE_SESSION_UNVERIFIED)


# ---------------------------------------------------------------- 專案解析

class TestProjectResolution(MCPHarness):

    def test_env_bound_project_wins(self):
        result = self.call("fbflow_status", {}, session=PLANNER)
        self.assertTrue(result["ok"], result)

    def test_unbound_project_is_refused(self):
        os.environ.pop(mcp_server.ENV_PROJECT_ROOT, None)
        result = self.call("fbflow_status", {}, session=PLANNER)
        self.assertFalse(result["ok"])
        self.assertEqual(result["code"], mcp_server.CODE_PROJECT_UNRESOLVED)

    def test_mcp_root_keeps_no_project_state(self):
        """**MCP 根目錄不記任何專案**——安裝狀態必須與專案無關。"""
        entries = [name for name in os.listdir(paths.mcp_root())
                   if name in ("projects.json", "registry.json")]
        self.assertEqual(entries, [],
                         "MCP 根目錄不該有專案註冊表：%s" % entries)
        self.assertFalse(hasattr(paths, "register_project"),
                         "paths 不該提供專案註冊入口")

    def test_session_cannot_point_at_arbitrary_path(self):
        """自報代碼解析不到 → 不准用路徑硬闖。"""
        os.environ.pop(mcp_server.ENV_PROJECT_ROOT, None)
        result = self.call("fbflow_status", {}, session=PLANNER)
        self.assertFalse(result["ok"])
        self.assertEqual(result["code"], mcp_server.CODE_PROJECT_UNRESOLVED)

    def test_not_initialized_message_names_the_real_db_file(self):
        """初始化失敗訊息要寫**實際的**正本檔名。"""
        empty = tempfile.mkdtemp(prefix="fbf-mcp-empty-")
        self.addCleanup(shutil.rmtree, empty, ignore_errors=True)
        os.environ[mcp_server.ENV_PROJECT_ROOT] = empty
        result = self.call("fbflow_status", {}, session=PLANNER)
        self.assertFalse(result["ok"])
        self.assertEqual(result["code"], mcp_server.CODE_PROJECT_NOT_INITIALIZED)
        # 訊息裡出現的資料庫檔名必須**只有**實際那個
        mentioned = re.findall(r"[\w.-]+\.db", result["message"])
        self.assertEqual(mentioned, [store.DB_FILENAME])


# ---------------------------------------------------------------- 輸入檢查

class TestInputValidation(MCPHarness):

    def test_unknown_field_rejected(self):
        result = self.call("fbflow_work_create", {
            "title": "x", "requirement_id": "R-001", "content": "y", "surprise": 1})
        self.assertFalse(result["ok"])
        self.assertEqual(result["code"], mcp_server.CODE_UNKNOWN_FIELD)

    def test_missing_required_rejected(self):
        result = self.call("fbflow_work_create", {"title": "x"})
        self.assertFalse(result["ok"])
        self.assertEqual(result["code"], mcp_server.CODE_CONTENT_MISSING)

    def test_wrong_type_rejected(self):
        result = self.call("fbflow_work_create", {
            "title": "x", "requirement_id": "R-001", "content": "y",
            "expected_outputs": "not-a-list"})
        self.assertFalse(result["ok"])
        self.assertEqual(result["code"], mcp_server.CODE_INPUT_INVALID)

    def test_enum_violation_rejected(self):
        result = self.call("fbflow_register",
                           {"role": "BOSS", "short_name": "B"})
        self.assertFalse(result["ok"])
        self.assertEqual(result["code"], mcp_server.CODE_INPUT_INVALID)

    def test_project_code_is_not_a_parameter(self):
        """註冊不需要專案代碼——專案是 host 綁定的。"""
        result = self.call("fbflow_register",
                           {"project_code": "PRJ-X", "role": "PLANNER",
                            "short_name": "P1"})
        self.assertFalse(result["ok"])
        self.assertEqual(result["code"], mcp_server.CODE_UNKNOWN_FIELD)

    def test_failure_does_not_touch_canonical_data(self):
        before = self.conn.execute("SELECT COUNT(*) AS n FROM works").fetchone()["n"]
        self.call("fbflow_work_create", {"title": "x"})
        after = self.conn.execute("SELECT COUNT(*) AS n FROM works").fetchone()["n"]
        self.assertEqual(before, after)


# ---------------------------------------------------------------- 角色白名單

class TestRoleGate(MCPHarness):

    def test_worker_cannot_create_work(self):
        self.bind_all()
        result = self.call("fbflow_work_create",
                           {"title": "x", "requirement_id": "R-001", "content": "y"},
                           session=WORKER)
        self.assertFalse(result["ok"])
        self.assertEqual(result["code"], mcp_server.CODE_ROLE_DENIED)

    def test_worker_cannot_create_milestone(self):
        self.bind_all()
        # 參數給齊（**含 requirement_ids**）——這個測試要驗的是**角色守門**，
        # 不是缺欄位；缺欄位會在更前面的輸入檢查就被擋掉。
        result = self.call("fbflow_milestone_create",
                           {"seq": 1, "name": "A", "outcome": "成果",
                            "requirement_ids": ["R-001"]}, session=THINKER)
        self.assertFalse(result["ok"])
        self.assertEqual(result["code"], mcp_server.CODE_ROLE_DENIED)

    def test_worker_can_create_issue(self):
        self.bind_all()
        work_id = self.make_work()
        result = self.call("fbflow_issue_create", {
            "work_id": work_id, "trigger_kind": "work_blocked", "problem": "卡住",
            "location": "build", "tried": "試過三次", "impact": "停工",
            "question": "怎麼辦", "completion_criteria": "能重跑一次就過"}, session=WORKER)
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["data"]["state"], workflow.ISSUE_RAISED)


# ---------------------------------------------------------------- 回報語意

class TestReport(MCPHarness):

    def _dispatched_task(self, work_id):
        self.coordinator.tick()
        return self.conn.execute(
            "SELECT * FROM tasks WHERE work_id = ? AND status = 'open'", (work_id,)).fetchone()

    def _version(self, work_id):
        return self.conn.execute(
            "SELECT version FROM works WHERE id = ?", (work_id,)).fetchone()["version"]

    def test_report_is_accepted_and_not_applied_immediately(self):
        self.bind_all()
        work_id = self.make_work()
        task = self._dispatched_task(work_id)
        result = self.call("fbflow_report_work", {
            "task_id": task["id"], "work_id": work_id,
            "expected_version": self._version(work_id),
            "stage": "design", "message_id": "m1",
            "payload": {"solutions": [], "design_note": "x", "handoff": {}}},
            session=THINKER)
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["data"]["status"], engine.SUB_PENDING)
        row = self.conn.execute("SELECT state FROM works WHERE id = ?", (work_id,)).fetchone()
        self.assertEqual(row["state"], workflow.DESIGN)

    def test_idempotent_resend_returns_same_submission(self):
        self.bind_all()
        work_id = self.make_work()
        task = self._dispatched_task(work_id)
        version = self._version(work_id)
        args = {"task_id": task["id"], "work_id": work_id, "expected_version": version,
                "stage": "design", "message_id": "m1",
                "payload": {"solutions": [], "design_note": "x", "handoff": {}}}
        first = self.call("fbflow_report_work", args, session=THINKER)
        second = self.call("fbflow_report_work", args, session=THINKER)
        self.assertEqual(first["data"]["submission_id"], second["data"]["submission_id"])
        self.assertTrue(second["data"]["idempotent"])

    def test_wrong_version_is_task_stale(self):
        self.bind_all()
        work_id = self.make_work()
        task = self._dispatched_task(work_id)
        result = self.call("fbflow_report_work", {
            "task_id": task["id"], "work_id": work_id, "expected_version": 999,
            "stage": "design", "message_id": "m1", "payload": {}}, session=THINKER)
        self.assertFalse(result["ok"])
        self.assertEqual(result["code"], mcp_server.CODE_TASK_STALE)

    def test_task_assigned_to_other_session_is_role_denied(self):
        self.bind_all()
        work_id = self.make_work()
        task = self._dispatched_task(work_id)
        result = self.call("fbflow_report_work", {
            "task_id": task["id"], "work_id": work_id,
            "expected_version": self._version(work_id),
            "stage": "design", "message_id": "m1", "payload": {}}, session=WORKER)
        self.assertFalse(result["ok"])
        self.assertEqual(result["code"], mcp_server.CODE_ROLE_DENIED)

    def test_report_to_unknown_task_is_task_stale(self):
        self.bind_all()
        result = self.call("fbflow_report_work", {
            "task_id": "T-999999", "work_id": "W-001", "expected_version": 1,
            "stage": "design", "message_id": "m1", "payload": {}}, session=THINKER)
        self.assertFalse(result["ok"])
        self.assertEqual(result["code"], mcp_server.CODE_TASK_STALE)


# ---------------------------------------------------------------- 讀取與狀態

class TestEngineVersionReporting(MCPHarness):
    """**引擎版本靠「session 說話時」回報**（2026-11-26）。

    **為什麼不是「認領席位時記」**（兩個實測踩到的坑）：
    1. **重連後不會更新**——重連不重新認領席位 → 席位上留的還是舊版號
       → 引擎會**永遠**誤判它落後、一直催重連，而它早就重連完了。
    2. **放過最該提醒的那批**——版本欄位是這一版才加的
       → 之前綁定的 session 記的是空值 → 判成「不落後」。

    → 改成由**正在服務的 MCP server 每次被呼叫時**回報自己這份程式碼的版本。
    """

    def test_calling_a_tool_records_the_running_version(self):
        """**工具呼叫 → 回報版本**（端到端）。"""
        self.bind_all()
        with store.tx(self.conn):
            self.conn.execute("UPDATE roles SET engine_version = '20261101a'")
        result = self.call("fbflow_status", {})
        self.assertTrue(result["ok"], result)
        row = self.conn.execute(
            "SELECT engine_version FROM roles WHERE session_id = ?",
            (PLANNER,)).fetchone()
        self.assertEqual(row["engine_version"], engine.ENGINE_VERSION,
                         "工具呼叫後沒有回報版本 → 舊 server 永遠被判成落後")

    def test_the_status_response_carries_the_engine_state(self):
        """**`fbflow_status` 帶著引擎狀態**——每輪都會呼叫的工具。"""
        self.bind_all()
        result = self.call("fbflow_status", {})
        self.assertTrue(result["ok"], result)
        self.assertIn("engine", result["data"], "status 沒帶 engine 資訊")
        self.assertEqual(result["data"]["engine"]["current_engine_version"],
                         engine.ENGINE_VERSION)
        self.assertFalse(result["data"]["engine"]["stale"],
                         "剛回報過當前版本卻被判成落後")

    def test_an_outdated_session_is_told_to_reconnect(self):
        """**落後的 session 拿到可行動的指示**——「請人重連」。"""
        self.bind_all()
        with store.tx(self.conn):
            self.conn.execute("UPDATE roles SET engine_version = '20261101a'")
        # **不要讓這次呼叫自己把版本補上**——那是新 server 的行為；
        # 這裡要模擬「舊 server 在說話」→ 它報的還是舊版。
        self.server.call_tool = self._server_without_version_reporting()
        result = self.call("fbflow_status", {})
        self.assertTrue(result["ok"], result)
        self.assertTrue(result["data"]["engine"]["stale"],
                        "舊 server 說話卻沒被判成落後")
        self.assertIn("/mcp reconnect", result["data"]["engine"]["hint"])

    def test_reporting_the_version_is_cheap(self):
        """**已經是同一版就不寫**——每個工具呼叫都會走這裡。

        每次都寫＝每個工具呼叫都開一次交易 → SQLite 寫入壓力，
        而且會跟其他寫入搶鎖。**只在不一樣時才寫**。
        """
        self.bind_all()
        self.call("fbflow_status", {})
        before = self.conn.execute(
            "SELECT engine_version FROM roles WHERE session_id = ?",
            (PLANNER,)).fetchone()["engine_version"]
        self.assertEqual(before, engine.ENGINE_VERSION)

        # **量實際的寫入次數**——用 SQLite 的總變更數（`total_changes`，唯讀）。
        before_changes = self.conn.total_changes
        self.call("fbflow_status", {})
        self.call("fbflow_status", {})
        self.assertEqual(self.conn.total_changes, before_changes,
                         "版本沒變卻還在寫 → 每個工具呼叫都多一次交易")

    def _server_without_version_reporting(self):
        """**假扮舊 server**：呼叫時不回報版本。"""
        original = self.server.call_tool

        def call_without_reporting(name, args, params=None):
            coordinator = self.coordinator
            note = coordinator.note_session_engine_version
            coordinator.note_session_engine_version = lambda session_id: None
            try:
                return original(name, args, params)
            finally:
                coordinator.note_session_engine_version = note
        return call_without_reporting


class TestReadAndStatus(MCPHarness):

    def test_read_returns_version_and_snapshot(self):
        self.bind_all()
        work_id = self.make_work()
        result = self.call("fbflow_read", {"target_kind": "work", "target_id": work_id})
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["data"]["version"], 1)
        self.assertEqual(result["data"]["state"], workflow.BACKLOG)

    def test_read_returns_the_stage_contract(self):
        """**取消工單檔案層後，契約的唯一來源就是 `fbflow_read`**（DEVIATIONS D34）。"""
        self.bind_all()
        work_id = self.make_work()
        self.coordinator.tick()
        result = self.call("fbflow_read", {"target_kind": "work", "target_id": work_id})
        self.assertTrue(result["ok"], result)
        contract = result["data"]["contract"]
        self.assertEqual(contract["stage"], workflow.DESIGN)
        for field in contract["required"]:
            self.assertIn(field, contract["required"])
        self.assertIn("solutions", contract["required"])
        # 沒有退件 → 空 dict（不是 None）
        self.assertEqual(result["data"]["last_rejection"], {})

    def test_read_returns_the_last_rejection(self):
        """退件原因要讓角色看得到（不然它會以為自己還沒交過）。"""
        self.bind_all()
        work_id = self.make_work()
        self.coordinator.tick()
        task = self.coordinator.conn.execute(
            "SELECT * FROM tasks WHERE work_id = ? AND status = 'open'",
            (work_id,)).fetchone()
        with store.tx(self.coordinator.conn):
            self.coordinator.conn.execute(
                "INSERT INTO submissions(id, task_id, work_id, issue_id, expected_version,"
                " session_id, stage, payload, message_id, status, gaps, created_at, updated_at)"
                " VALUES ('S-900001', ?, ?, NULL, 1, ?, 'design', '{}', 'msg-x', 'rejected',"
                " '[\"apply.rejected\"]', ?, ?)",
                (task["id"], work_id, task["assigned_session"], store.now(), store.now()))
        result = self.call("fbflow_read", {"target_kind": "work", "target_id": work_id})
        self.assertTrue(result["ok"], result)
        last = result["data"]["last_rejection"]
        self.assertEqual(last["submission_id"], "S-900001")
        self.assertEqual(last["gaps"], ["apply.rejected"])

    def test_read_missing_target(self):
        self.bind_all()
        result = self.call("fbflow_read", {"target_kind": "work", "target_id": "W-999"})
        self.assertFalse(result["ok"])
        self.assertEqual(result["code"], mcp_server.CODE_NOT_FOUND)

    def test_status_returns_own_tasks_only(self):
        self.bind_all()
        self.make_work()
        self.coordinator.tick()
        result = self.call("fbflow_status", {}, session=THINKER)
        self.assertTrue(result["ok"], result)
        sessions = {t["assigned_session"] for t in result["data"]["tasks"]}
        self.assertEqual(sessions, {THINKER})

    def test_status_does_not_leak_other_sessions(self):
        self.bind_all()
        self.make_work()
        self.coordinator.tick()
        result = self.call("fbflow_status", {}, session=WORKER)
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["data"]["tasks"], [])

    def test_thinker_cannot_read_cross_work_instructions(self):
        self.bind_all()
        first = self.make_work()
        second = self.coordinator.create_work("先前的單", "R-001", "內容", [])
        workflow.store_instructions(self.conn, second, [{
            "problem": "舊做法", "solution": "舊解法", "tags": ["R-001"]}])
        for target in (first, "all"):
            result = self.call("fbflow_read", {
                "target_kind": "instruction", "target_id": target}, session=THINKER)
            self.assertTrue(result["ok"], result)
            self.assertEqual(result["data"]["instructions"], [])
        allowed = self.call("fbflow_read", {
            "target_kind": "instruction", "target_id": "all"}, session=PLANNER)
        self.assertEqual(len(allowed["data"]["instructions"]), 1)


# ---------------------------------------------------------------- JSON-RPC

class TestJSONRPC(MCPHarness):

    def test_role_lookup_database_error_keeps_stdio_alive(self):
        import io
        import sqlite3
        from unittest.mock import patch

        requests = [
            {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
             "params": {"name": "fbflow_status",
                        "_meta": {mcp_server.META_SESSION_KEY: PLANNER}}},
            {"jsonrpc": "2.0", "id": 2, "method": "ping"},
        ]
        stdin = io.StringIO("\n".join(map(json.dumps, requests)))
        stdout = io.StringIO()
        with patch.object(self.server, "_role_of",
                          side_effect=sqlite3.DatabaseError("file is not a database")):
            self.server.serve(stdin, stdout)
        failure, ping = map(json.loads, stdout.getvalue().splitlines())
        self.assertTrue(failure["result"]["isError"])
        payload = json.loads(failure["result"]["content"][0]["text"])
        # 正本損毀 → 明確的可行動作碼，不是 INTERNAL
        self.assertEqual(payload["code"], mcp_server.CODE_PROJECT_CORRUPTED)
        self.assertEqual(ping, {"jsonrpc": "2.0", "id": 2, "result": {}})

    def test_transient_database_error_is_not_reported_as_corruption(self):
        """暫時性 DB 錯誤（locked）不是「正本損毀」——不要誤導人去還原備份。"""
        import io
        import sqlite3
        from unittest.mock import patch

        requests = [{"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                     "params": {"name": "fbflow_status",
                                "_meta": {mcp_server.META_SESSION_KEY: PLANNER}}}]
        stdout = io.StringIO()
        with patch.object(self.server, "_role_of",
                          side_effect=sqlite3.OperationalError("database is locked")):
            self.server.serve(io.StringIO(json.dumps(requests[0])), stdout)
        payload = json.loads(json.loads(stdout.getvalue().splitlines()[0])
                             ["result"]["content"][0]["text"])
        self.assertEqual(payload["code"], mcp_server.CODE_INTERNAL)
        self.assertNotIn(mcp_server.CODE_PROJECT_CORRUPTED, payload["code"])

    def test_initialize_returns_generic_instructions(self):
        """`initialize` 沒有 session 上下文 → 回通用說明，私有提示詞由註冊給。"""
        response = self.server.handle({"jsonrpc": "2.0", "id": 1, "method": "initialize"})
        self.assertIn("result", response)
        self.assertEqual(response["result"]["serverInfo"]["name"], mcp_server.SERVER_NAME)
        self.assertIn("fbflow_register", response["result"]["instructions"])

    def test_initialize_instructions_match_register_contract(self):
        """握手指示不能叫 session 帶「工具會擋掉」的欄位。

        專案由 host 綁定 → `fbflow_register` 不收 project_code，
        指示也不該叫 session 帶它（照指示做會被 INPUT-UNKNOWN-FIELD 擋下）。
        """
        response = self.server.handle({"jsonrpc": "2.0", "id": 6, "method": "initialize"})
        instructions = response["result"]["instructions"]
        register = next(t for t in mcp_server.TOOLS if t["name"] == "fbflow_register")
        self.assertNotIn("project_code", instructions)
        self.assertNotIn("project_code", register["allowed"])
        for field in register["required"]:
            self.assertIn(field, instructions)

    def test_tools_list_matches_table(self):
        response = self.server.handle({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
        names = [t["name"] for t in response["result"]["tools"]]
        self.assertEqual(names, [t["name"] for t in mcp_server.TOOLS])
        for tool in response["result"]["tools"]:
            self.assertIn("inputSchema", tool)

    def test_tools_call_wraps_envelope(self):
        self.bind_all()
        response = self.server.handle({
            "jsonrpc": "2.0", "id": 3, "method": "tools/call",
            "params": {"name": "fbflow_status", "arguments": {},
                       "_meta": {mcp_server.META_SESSION_KEY: PLANNER}}})
        payload = json.loads(response["result"]["content"][0]["text"])
        self.assertTrue(payload["ok"])
        self.assertFalse(response["result"]["isError"])

    def test_tools_call_failure_sets_is_error(self):
        self.bind_all()
        response = self.server.handle({
            "jsonrpc": "2.0", "id": 4, "method": "tools/call",
            "params": {"name": "fbflow_work_create",
                       "arguments": {"title": "x", "requirement_id": "R-001",
                                     "content": "y"},
                       "_meta": {mcp_server.META_SESSION_KEY: WORKER}}})
        payload = json.loads(response["result"]["content"][0]["text"])
        self.assertFalse(payload["ok"])
        self.assertTrue(response["result"]["isError"])

    def test_unknown_method_returns_jsonrpc_error(self):
        response = self.server.handle({"jsonrpc": "2.0", "id": 5, "method": "nope"})
        self.assertEqual(response["error"]["code"], -32601)

    def test_notification_returns_nothing(self):
        response = self.server.handle({"jsonrpc": "2.0", "method": "notifications/initialized"})
        self.assertIsNone(response)


# ---------------------------------------------------------------- 人類命令不外露

class TestPlannerGetsRequirements(MCPHarness):
    """回歸：PLANNER 必須能從工具取得已確認需求 id。

    實測踩過：PLANNER 拿不到 requirement_id，回頭問人類「標題要什麼」，
    整個工單生成卡死。所以 status 必須回已確認需求、read 必須能吃
    target_kind=requirement，decompose 提示詞也要把 id 直接寫進去。
    """

    def test_status_lists_confirmed_requirements(self):
        result = self.call("fbflow_status", {})
        self.assertTrue(result.get("ok"), result)
        reqs = result["data"]["confirmed_requirements"]
        self.assertEqual([r["id"] for r in reqs], ["R-001"])
        self.assertIn("做東西", reqs[0]["text"])

    def test_status_hides_unconfirmed_requirements(self):
        with store.tx(self.conn):
            self.conn.execute(
                "INSERT INTO requirements(id, text, success_criterion, confirmed_at,"
                " created_at) VALUES ('R-999','未確認','x',NULL,?)", (store.now(),))
        result = self.call("fbflow_status", {})
        ids = [r["id"] for r in result["data"]["confirmed_requirements"]]
        self.assertEqual(ids, ["R-001"], "未確認需求不得出現在清單")

    def test_read_accepts_requirement_target(self):
        result = self.call("fbflow_read",
                           {"target_kind": "requirement", "target_id": "R-001"})
        self.assertTrue(result.get("ok"), result)
        self.assertEqual(result["data"]["kind"], "requirement")
        self.assertTrue(result["data"]["confirmed"])

    def test_read_unknown_requirement_returns_not_found(self):
        result = self.call("fbflow_read",
                           {"target_kind": "requirement", "target_id": "R-404"})
        self.assertFalse(result.get("ok"))
        self.assertEqual(result["code"], mcp_server.CODE_NOT_FOUND)

    def test_thinker_cannot_read_worker_selfcheck(self):
        self.bind_all()
        created = self.call("fbflow_work_create", {"title": "測試", "requirement_id": "R-001",
                            "content": "驗收"}, session=PLANNER)
        self.assertTrue(created.get("ok"), created)
        work_id = created["data"]["work_id"]
        marker = "WORKER_PRIVATE_SELFCHECK"
        self.conn.execute("UPDATE works SET build_result=? WHERE id=?",
                          (json.dumps({"selfcheck": marker, "outputs": [{"path": "out.txt"}]}), work_id))
        args = {"target_kind": "work", "target_id": work_id}
        thinker = self.call("fbflow_read", args, session=THINKER)
        planner = self.call("fbflow_read", args, session=PLANNER)
        self.assertTrue(thinker.get("ok"), thinker)
        self.assertNotIn(marker, json.dumps(thinker))
        self.assertIn("out.txt", json.dumps(thinker))
        self.assertIn(marker, json.dumps(planner))

    def test_requirement_draft_rejects_stale_updates(self):
        registered = self.register(PLANNER, "PLANNER", "P1")
        self.assertTrue(registered.get("ok"), registered)
        initial = self.call("fbflow_requirement_draft",
                             {"text": "草稿", "criterion": "可核對",
                              "validation_layers": ["logic"],
                              "premortem": PREMORTEM}, session=PLANNER)
        self.assertTrue(initial.get("ok"), initial)
        draft = initial["data"]["requirement"]
        self.assertIsNone(draft["confirmed_at"])
        update = {"requirement_id": draft["id"], "expected_version": 1,
                  "text": "已修訂", "criterion": "可核對",
                  "validation_layers": ["logic"], "premortem": PREMORTEM}
        second = self.call("fbflow_requirement_draft", update, session=PLANNER)
        self.assertTrue(second.get("ok"), second)
        self.assertEqual(second["data"]["requirement"]["draft_version"], 2)
        self.assertFalse(self.call("fbflow_requirement_draft", update, session=PLANNER).get("ok"))

    def test_decompose_prompt_embeds_requirement_id(self):
        prompt = prompts.render_decompose_prompt("T-000001", self.tmp)
        self.assertIn("R-001", prompt)
        self.assertIn("不准回頭問人類", prompt)
        self.assertIn("fbflow_work_create", prompt)


class TestHumanCommandsNotExposed(MCPHarness):

    def test_human_commands_are_not_mcp_tools(self):
        names = {t["name"] for t in mcp_server.TOOLS}
        for forbidden in ("fbflow_init", "fbflow_requirement_confirm", "fbflow_project_close",
                          "fbflow_awaiting_list", "fbflow_awaiting_resolve",
                          "fbflow_engine_tick"):
            self.assertNotIn(forbidden, names)

    def test_tool_count(self):
        # 19 個：10 個既有工具 ＋ `fbflow_project_join`（新專案加入引擎的入口）
        # ＋ `fbflow_work_supersede`（需求變了 → 開新工單、舊單標成已取代）
        # ＋ `fbflow_report_post_close`（結案後問要不要產生改善意見或新 SKILL）
        # ＋ `fbflow_requirement_draft`（需求草稿；人確認指定版本一次）
        # ＋ `fbflow_decompose_complete`（PLANNER 明確提交拆單完成；引擎核對工單覆蓋）
        # ＋ `fbflow_design_notes_complete`（PLANNER 交出「設計決策回報」清單；
        #    2026-12-29 使用者指示新增的一關：GRILL ME 之後、拆單之前）
        # ＋ `fbflow_grill_notes_complete`（PLANNER 交出 GRILL ME 訪談紀錄；
        #    2026-12-29 DEC-062：訪談沒有交件 → 需求不准被確認）
        # ＋ `fbflow_request_seat_release`（席位被占住 → **請人**釋放；2026-12-04 DEC-023）。
        #    它**不是**把 `role release` 搬到 MCP 面上：只建立請求，
        #    真正的釋放要等**人**回覆同意（見 `tests/test_seat_release_request.py`）。
        # ＋ `fbflow_report_capacity`（產能白放 → **請人**裁決要不要多開席位；
        #    2026-12-04 DEC-025）。它**不是**把開席位的權力搬到 MCP 面上：
        #    只是回報人的決定，真正的開席位由引擎在**收到人的同意之後**才做
        #    （見 `tests/test_capacity_advisory.py`）。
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

    def test_capacity_report_is_not_a_direct_seat_opening_tool(self):
        """**產能諮詢的回報 ≠ 開席位的權力**（2026-12-04 DEC-025）。

        跟 `fbflow_request_seat_release` 同一條紅線：
        「人類命令不掛在 session 可見的 MCP 工具上」。
        這個工具只能**回報人的決定**，不能自己開門。
        """
        names = {t["name"] for t in mcp_server.TOOLS}
        for forbidden in ("fbflow_add_seat", "fbflow_open_seat",
                          "fbflow_create_seat", "fbflow_add_role",
                          "fbflow_role_add"):
            self.assertNotIn(forbidden, names,
                             "session 拿得到開席位的權力 → 人就沒有決定權了")


if __name__ == "__main__":
    unittest.main()
