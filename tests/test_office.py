"""**FBF 辦公室**：live 狀態 → 點陣小人畫面 的資料層（2026-12-15 DEC-043）。

這個檔守三件事：

1. **狀態收集正確**：席位忙碌/待機、整體進度、里程碑、待裁決清單、交件事件。
2. **頁面是對的那一份**：套皮版＝視覺定案（`design/pixel-office-concept.html`）
   ＋ 真實資料層；視覺幾何不動。
3. **唯讀**：`POST /api/office/decision` 必須明講「尚未開放」（501），
   不能假裝裁決成功——裁決權在人類控制面（CLI），不在網頁。
"""
from __future__ import annotations

import json
import os
import sys
import threading
import time
import unittest
import urllib.error
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from unittest import mock  # noqa: E402

from fbf_engine import hostterm, office, platform, store, workflow  # noqa: E402
from tests.test_fbf_engine import HANDOFF, Harness  # noqa: E402


class TestOfficeState(Harness):
    """狀態收集。"""

    def test_席位有那一棒就是_working_沒有就是_idle(self):
        self.make_work()
        self.coordinator.tick()
        self.submit(workflow.DESIGN, self.design_payload(), "ses_thinker")
        self.submit(workflow.ACCEPTANCE_DESIGN, self.acceptance_payload(),
                    "ses_planner")
        state = office.collect_office_state(self.conn)
        agents = {a["id"]: a for a in state["agents"]}
        self.assertIn("W1", agents)
        # W1 手上那棒是施工 → working
        self.assertEqual(agents["W1"]["state"], "working")
        self.assertEqual(agents["W1"]["work"]["id"], "W-001")
        self.assertEqual(agents["W1"]["work"]["stage"], workflow.BUILD)
        # 沒有那一棒的席位 → idle
        self.assertEqual(agents["T1"]["state"], "idle")
        self.assertEqual(agents["T1"]["work"], {})

    def test_產能諮詢棒不算_工作中(self):
        """**畫面不能說謊**：產能諮詢不是手上的單 → 不該畫成在敲鍵盤。

        實測（2026-12-15）：P1 名下只有一條 `capacity` 的 task，
        畫面卻顯示它在埋頭苦幹。
        """
        self.make_work()
        self.coordinator.tick()
        with store.tx(self.conn):
            self.conn.execute(
                "INSERT INTO tasks(id, work_id, issue_id, milestone_id, project_review_id,"
                " post_close_id, stage, assigned_session, assigned_role, status,"
                " created_at, updated_at)"
                " VALUES ('T-999999', NULL, NULL, NULL, NULL, NULL, 'capacity',"
                " 'ses_planner', 'PLANNER', 'open', ?, ?)",
                (store.now(), store.now()))
        state = office.collect_office_state(self.conn)
        agents = {a["id"]: a for a in state["agents"]}
        self.assertEqual(agents["P1"]["state"], "idle",
                         "只有產能諮詢棒卻被畫成在做事")
        self.assertEqual(agents["P1"]["advisory"], "產能諮詢")

    def test_席位有_ISSUE_那一棒不會讓整個頁面爆掉(self):
        """**ISSUE 沒有 `title` 欄位**——查錯欄位會讓整個 state API 爆掉。

        live 實測（2026-12-16）：IS-007 的棒一被派出去，
        `_work_title()` 就查 `issues.title` → `no such column: title`
        → **整個 `/api/office/state` 回錯誤 → 辦公室頁面整個空白**。
        """
        with store.tx(self.conn):
            self.conn.execute(
                "INSERT INTO issues(id, state, trigger_kind, problem, created_at,"
                " updated_at) VALUES ('IS-001', 'raised', 'work_blocked',"
                " '這一棒卡住了', ?, ?)",
                (store.now(), store.now()))
            self.conn.execute(
                "INSERT INTO tasks(id, work_id, issue_id, milestone_id,"
                " project_review_id, post_close_id, stage, assigned_session,"
                " assigned_role, status, created_at, updated_at)"
                " VALUES ('T-888888', NULL, 'IS-001', NULL, NULL, NULL, 'building',"
                " 'ses_worker', 'WORKER', 'open', ?, ?)",
                (store.now(), store.now()))
        state = office.collect_office_state(self.conn)   # **不該拋例外**
        agents = {a["id"]: a for a in state["agents"]}
        self.assertEqual(agents["W1"]["state"], "working")
        self.assertEqual(agents["W1"]["work"]["id"], "IS-001")
        self.assertEqual(agents["W1"]["work"]["title"], "這一棒卡住了")

    def test_有單在等原席位時_名牌說得出來(self):
        """**畫面不能說謊**：引擎在等原席位 → 名牌要寫出來（DEC-050）。

        live 實測（2026-12-16）：W-039 的 `rework_build` 在等 W1，
        而 W1 手上沒有開著的棒 → 舊版頁面看起來「沒有人在做事」＝看不出卡在哪。
        """
        self.make_work()
        with store.tx(self.conn):
            self.conn.execute(
                "UPDATE works SET state = 'rework_build' WHERE id = 'W-001'")
            self.conn.execute(
                "INSERT INTO tasks(id, work_id, issue_id, stage, assigned_session,"
                " assigned_role, status, created_at, updated_at)"
                " VALUES ('T-777001', 'W-001', NULL, 'build', 'ses_worker',"
                " 'WORKER', 'done', ?, ?)", (store.now(), store.now()))
        state = office.collect_office_state(self.conn)
        agents = {a["id"]: a for a in state["agents"]}
        self.assertTrue(agents["W1"]["waiting"], "W1 的名牌沒有寫出在等他的單")
        self.assertEqual(agents["W1"]["waiting"][0]["id"], "W-001")
        self.assertEqual(state["waiting"][0]["seat"], "W1")
        self.assertEqual(state["stats"]["waiting"], 1)

    def test_引擎停擺時_頁面要說得出來(self):
        """**引擎停擺不能只靠使用者自己看出來**（2026-12-17 live 實測）。

        live：03:53 全域喚醒三輪用完 → 引擎永久靜默 →
        頁面看起來「沒有人做事、也沒有人在等」＝一片乾淨，完全看不出卡住。
        → 引擎自己沒有在派工（沒棒開著、單子沒結案）時，
        狀態 API 要講出來。
        """
        self.make_work()
        with store.tx(self.conn):
            self.conn.execute("UPDATE works SET state = 'build' WHERE id = 'W-001'")
        state = office.collect_office_state(self.conn)
        self.assertTrue(state["stalled"], "引擎沒有在派工，頁面卻說沒事")
        self.assertIn("引擎沒有在派工", state["stalled"][0]["reason"])
        self.assertEqual(state["stats"]["stalled"], 1)

    def test_有人在做或有人在等時_不算引擎停擺(self):
        """**停擺跟「等」要分開講**（有棒開著 → 有人在做；待裁決 → 在等人）。"""
        self.make_work()
        with store.tx(self.conn):
            self.conn.execute("UPDATE works SET state = 'build' WHERE id = 'W-001'")
            self.conn.execute(
                "INSERT INTO tasks(id, work_id, issue_id, stage, assigned_session,"
                " assigned_role, status, created_at, updated_at)"
                " VALUES ('T-777002', 'W-001', NULL, 'build', 'ses_worker',"
                " 'WORKER', 'open', ?, ?)", (store.now(), store.now()))
        state = office.collect_office_state(self.conn)
        self.assertFalse(state["stalled"], "有人手上有棒 → 有人在做 → 不算停擺")

    def test_被取代的單不算停擺(self):
        """**被取代的單不算未結案** → 不該被判成「引擎停擺」。"""
        self.make_work()
        with store.tx(self.conn):
            self.conn.execute(
                "UPDATE works SET state = 'build', superseded_by = '[\"W-999\"]',"
                " supersede_reason = '測試' WHERE id = 'W-001'")
        state = office.collect_office_state(self.conn)
        self.assertFalse(state["stalled"], "被取代的單不算未結案")

    def test_背景工作未完時_名牌說得出原因(self):
        """**回合結束不等於閒著** → 名牌要說是「背景工作未完」，不是「待機」。

        live 實測（2026-12-16）：W1 的回合結束了，向量建置還在背景跑
        → 舊版頁面把它畫成待機＝說謊。
        """
        self.make_work()
        with store.tx(self.conn):
            self.conn.execute(
                "UPDATE roles SET session_id = 'term_test_w1'"
                " WHERE short_name = 'W1'")
        rows = [{"handle": "term_test_w1", "agent_identity": "claude",
                 "state": "done", "pane_title": "測試專案/WORKER/W1"}]
        office.clear_presence_cache()      # 忙碌判斷有 5 秒快取 → 先清掉
        with mock.patch.object(platform.hostterm, "scan_sessions",
                               return_value=rows), \
                mock.patch.object(hostterm, "tui_idle", return_value="busy"):
            state = office.collect_office_state(self.conn)
        agents = {a["id"]: a for a in state["agents"]}
        self.assertTrue(agents["W1"]["busy"], "背景工作未完卻畫成不忙")
        self.assertEqual(agents["W1"]["busyReason"], "背景工作未完")

    def test_原席位不在但還有同角色席位時_不是沒有可用席位(self):
        """**原席位關掉了 ≠ 沒有可用席位**——引擎會改派別人。

        live 實測（2026-12-16）：W-039 的原席位（W2）被釋放，
        但 W1 還活著 → 引擎會派給 W1 → 頁面不能說「沒有可用席位」＝說謊。
        """
        self.make_work()
        with store.tx(self.conn):
            self.conn.execute(
                "UPDATE works SET state = 'rework_build' WHERE id = 'W-001'")
            self.conn.execute(
                "INSERT INTO tasks(id, work_id, issue_id, stage, assigned_session,"
                " assigned_role, status, created_at, updated_at)"
                " VALUES ('T-777002', 'W-001', NULL, 'build', 'ses_gone',"
                " 'WORKER', 'done', ?, ?)", (store.now(), store.now()))
        state = office.collect_office_state(self.conn)
        item = state["waiting"][0]
        self.assertFalse(item["noSeat"], "還有 WORKER 席位卻說沒有可用席位")
        self.assertIn("等一個空閒的", item["reason"])

    def test_真的沒有可用席位的單也要看得見(self):
        """**那個角色一個席位都沒有** → 真的「沒有可用席位」，而且要看得見。"""
        self.make_work()
        with store.tx(self.conn):
            self.conn.execute(
                "UPDATE works SET state = 'rework_build' WHERE id = 'W-001'")
            self.conn.execute(
                "UPDATE roles SET session_id = NULL WHERE role = 'WORKER'")
        state = office.collect_office_state(self.conn)
        self.assertEqual(state["stats"]["waiting"], 1)
        self.assertTrue(state["waiting"][0]["noSeat"], "沒有可用席位的單沒被標出來")
        self.assertEqual(state["waiting"][0]["id"], "W-001")

    def test_席位帶角色中文名與配色(self):
        self.make_work()
        self.coordinator.tick()
        state = office.collect_office_state(self.conn)
        agents = {a["id"]: a for a in state["agents"]}
        self.assertEqual(agents["P1"]["roleName"], "規劃")
        self.assertEqual(agents["T1"]["roleName"], "思考")
        self.assertEqual(agents["W1"]["roleName"], "施工")
        self.assertTrue(agents["P1"]["hair"].startswith("#"))
        self.assertTrue(agents["W1"]["shirt"].startswith("#"))

    def test_進度是已結案比例(self):
        self.make_work()
        self.coordinator.tick()
        self.assertEqual(office.collect_office_state(self.conn)["progress"], 0)
        with store.tx(self.conn):
            self.conn.execute("UPDATE works SET state = 'closed'")
        self.assertEqual(office.collect_office_state(self.conn)["progress"], 100)

    def test_里程碑節點帶_done(self):
        state = office.collect_office_state(self.conn)
        self.assertEqual(state["milestones"], [])

    def test_待裁決清單來自_awaiting_human(self):
        self.make_work()
        self.coordinator.tick()
        with store.tx(self.conn):
            self.conn.execute(
                "UPDATE works SET awaiting_human = 1, awaiting_reason = 'stalled_limit'")
        pending = office.collect_office_state(self.conn)["pendingHuman"]
        self.assertEqual(len(pending), 1)
        self.assertEqual(pending[0]["id"], "W-001")
        self.assertEqual(pending[0]["reason"], "stalled_limit")
        self.assertEqual(pending[0]["kind"], "work")

    def test_待裁決帶白話原因(self):
        """**原因代碼要翻成白話**——`submit_rejected` 對人沒有意義。"""
        self.make_work()
        self.coordinator.tick()
        with store.tx(self.conn):
            self.conn.execute(
                "UPDATE works SET awaiting_human = 1, awaiting_reason = 'submit_rejected'")
        pending = office.collect_office_state(self.conn)["pendingHuman"]
        self.assertTrue(pending[0]["reasonText"])
        self.assertIn("退件", pending[0]["reasonText"])

    def test_待裁決帶三個可執行的裁決命令(self):
        """**人要能直接看到要跑哪條命令**（否則還得自己去查 help）。"""
        self.make_work()
        self.coordinator.tick()
        with store.tx(self.conn):
            self.conn.execute(
                "UPDATE works SET awaiting_human = 1, awaiting_reason = 'submit_rejected'")
        pending = office.collect_office_state(self.conn)["pendingHuman"]
        cmds = pending[0]["commands"]
        actions = [c["action"] for c in cmds]
        self.assertEqual(actions, ["revise", "grant_more", "abort"])
        for c in cmds:
            self.assertIn("W-001", c["cmd"])
            self.assertIn("--action %s" % c["action"], c["cmd"])
            self.assertIn("awaiting resolve", c["cmd"])

    def test_待裁決帶停滯原因鏈(self):
        """**為什麼停住**：退件紀錄＋門檻新舊差異＋驗收理由，全部來自正本。"""
        self.make_work()
        self.coordinator.tick()
        with store.tx(self.conn):
            self.conn.execute(
                "UPDATE works SET awaiting_human = 1, awaiting_reason = 'submit_rejected'")
            self.conn.execute(
                "INSERT INTO rejection_log(target_kind, target_id, submission_id, stage,"
                " session_id, role, short_name, gaps, fields, reason, payload,"
                " target_snapshot, details, created_at)"
                " VALUES ('work','W-001','S-1','rework_acceptance_design','ses_x','PLANNER','P1',"
                "'[\"check.threshold_lowered\"]','[]','門檻被降低了',"
                "'{}','{}',"
                "'[{\"code\":\"check.threshold_lowered\",\"field\":\"AC-04\","
                "\"problem\":\"舊門檻：≤ 2 → 新門檻：≤ 3\"}]',?)",
                (store.now(),))
        pending = office.collect_office_state(self.conn)["pendingHuman"]
        stall = pending[0]["stall"]
        self.assertTrue(stall["rejections"])
        gaps = stall["rejections"][0]["gaps"]
        self.assertEqual(gaps[0]["code"], "check.threshold_lowered")
        # 缺口代碼要翻成白話，不是只給代碼
        self.assertTrue(gaps[0]["text"])
        self.assertNotEqual(gaps[0]["text"], "check.threshold_lowered")
        # 門檻新舊差異要拆出來
        self.assertTrue(stall["thresholdDiff"])
        self.assertEqual(stall["thresholdDiff"][0]["check"], "AC-04")
        self.assertIn("≤ 2", stall["thresholdDiff"][0]["old"])
        self.assertIn("≤ 3", stall["thresholdDiff"][0]["new"])

    def test_交件事件會出現在_handoff(self):
        self.make_work()
        self.coordinator.tick()
        self.submit(workflow.DESIGN, self.design_payload(), "ses_thinker")
        handoff = office.collect_office_state(self.conn)["handoff"]
        self.assertTrue(handoff, "沒有交件事件")
        self.assertEqual(handoff[0]["from"], "T1")
        self.assertIn(handoff[0]["to"], ("P1", "W1", "board"))

    def test_專案代碼與名稱(self):
        state = office.collect_office_state(self.conn)
        self.assertIn("code", state["project"])
        self.assertIn("name", state["project"])


class TestOfficeServer(Harness):
    """HTTP 端點。"""

    def setUp(self):
        super().setUp()
        # **辦公室會把位址登記到全域狀態檔**——測試不能寫到使用者家目錄，
        # 把登記檔指到暫存目錄（`office.ENV_OFFICE_REGISTRY`）。
        self._real_registry_env = os.environ.get(office.ENV_OFFICE_REGISTRY)
        os.environ[office.ENV_OFFICE_REGISTRY] = os.path.join(
            self.tmp, "office-registry.json")
        self.addCleanup(self._restore_registry_env)
        self.server = office.OfficeServer(self.tmp, port=0)
        self.port = self.server.start()
        self.addCleanup(self.server.stop)
        self.base = "http://127.0.0.1:%d" % self.port

    def _restore_registry_env(self):
        if self._real_registry_env is None:
            os.environ.pop(office.ENV_OFFICE_REGISTRY, None)
        else:
            os.environ[office.ENV_OFFICE_REGISTRY] = self._real_registry_env

    def test_辦公室頁面可開(self):
        with urllib.request.urlopen(self.base + "/office", timeout=5) as res:
            body = res.read().decode("utf-8")
        self.assertEqual(res.status, 200)
        self.assertIn("FBF 辦公室", body)
        self.assertIn("/api/office/state", body)

    def test_狀態_api(self):
        self.make_work()
        self.coordinator.tick()
        with urllib.request.urlopen(self.base + "/api/office/state", timeout=5) as res:
            data = json.loads(res.read().decode("utf-8"))
        self.assertTrue(data["ok"])
        self.assertIn("agents", data)
        self.assertIn("milestones", data)

    def test_產能諮詢會出現在狀態裡(self):
        """**產能諮詢也要看得見**（實測：它不在網頁上，使用者找不到地方回覆）。"""
        self.make_work()
        self.coordinator.tick()
        with store.tx(self.conn):
            self.conn.execute(
                "INSERT INTO capacity_advisories(id, task_id, idle_roles, blocked_works,"
                " question, status, decision, decision_note, decided_at, created_at,"
                " updated_at) VALUES ('CA-999','T-1','[\"WORKER\"]','[\"W-001\"]',"
                "'要不要多開席位？','pending',NULL,NULL,NULL,?,?)",
                (store.now(), store.now()))
        state = office.collect_office_state(self.conn)
        advisories = state["capacityAdvisories"]
        self.assertEqual(len(advisories), 1)
        self.assertEqual(advisories[0]["id"], "CA-999")
        self.assertEqual(advisories[0]["status"], "pending")
        self.assertEqual(advisories[0]["idle_roles"], ["WORKER"])

    def test_產能回覆端點會擋下不合法輸入(self):
        """寫入端點：缺 id／不合法 decision／沒理由 → 明確拒絕。"""
        for payload, code in (
                ({}, 400),
                ({"advisory_id": "CA-999", "decision": "nope", "note": "x"}, 400),
                ({"advisory_id": "CA-999", "decision": "keep_as_is", "note": ""}, 400)):
            req = urllib.request.Request(
                self.base + "/api/office/capacity/decision",
                data=json.dumps(payload).encode("utf-8"), method="POST")
            try:
                urllib.request.urlopen(req, timeout=5)
                self.fail("不該接受：%s" % payload)
            except urllib.error.HTTPError as exc:
                self.assertEqual(exc.code, code, payload)

    def test_工單裁決端點仍然未開放(self):
        """**工單裁決還是不開放**——回 501 明確講，不要假裝成功。

        （產能諮詢的回覆是另一條路：引擎本來就允許 session 回報，所以可開。）"""
        req = urllib.request.Request(self.base + "/api/office/decision", data=b"{}",
                                     method="POST")
        try:
            urllib.request.urlopen(req, timeout=5)
            self.fail("不該接受寫入")
        except urllib.error.HTTPError as exc:
            self.assertEqual(exc.code, 501)
            data = json.loads(exc.read().decode("utf-8"))
            self.assertFalse(data["ok"])
            self.assertEqual(data["error"], "office.decision.not_enabled")

    def test_問角色端點會把問題送到該工單的負責session(self):
        """**人要在框裡問「為什麼停住」**→ 問題要真的送到負責角色的終端。

        送出在**背景執行**（宿主 CLI 最多等 120 秒）→ HTTP 必須立刻回應。
        用假的 `send_to_session`（不碰真的終端）。
        """
        self.make_work()
        self.coordinator.tick()
        with store.tx(self.conn):
            self.conn.execute(
                "UPDATE works SET awaiting_human = 1, awaiting_reason = 'submit_rejected',"
                " assigned_session = 'ses_planner'")
        sent = {}

        def fake_send(root, row, text, **kwargs):
            sent["session"] = row.get("session_id")
            sent["text"] = text
            return {"state": "delivered", "detail": "ok"}

        original = office.platform.send_to_session
        office.platform.send_to_session = fake_send
        self.addCleanup(setattr, office.platform, "send_to_session", original)
        req = urllib.request.Request(
            self.base + "/api/office/ask",
            data=json.dumps({"target_id": "W-001",
                              "question": "為什麼停住？"}).encode("utf-8"),
            headers={"Content-Type": "application/json"}, method="POST")
        with urllib.request.urlopen(req, timeout=10) as res:
            data = json.loads(res.read().decode("utf-8"))
        # **HTTP 要立刻回**（不是等宿主）
        self.assertTrue(data["ok"])
        self.assertEqual(data["state"], "sending")
        # 背景執行緒送出後才會有結果
        for _ in range(50):
            if sent:
                break
            time.sleep(0.1)
        self.assertEqual(sent.get("session"), "ses_planner")
        self.assertIn("為什麼停住", sent.get("text", ""))
        # 訊息要說清楚「先解釋為什麼停住」→ 人才能裁決
        self.assertIn("說明為什麼停住", sent.get("text", ""))
        # 投遞結果要記下來，頁面下一次更新看得到
        for _ in range(50):
            status = office._ask_state("W-001")
            if status.get("state") not in ("sending", ""):
                break
            time.sleep(0.1)
        self.assertTrue(office._ask_state("W-001").get("ok"))

    def test_問角色端點會擋下不合法輸入(self):
        for payload, code in (
                ({}, 400),
                ({"target_id": "W-999", "question": "x"}, 404),
                ({"target_id": "W-001"}, 400)):
            req = urllib.request.Request(
                self.base + "/api/office/ask",
                data=json.dumps(payload).encode("utf-8"),
                headers={"Content-Type": "application/json"}, method="POST")
            try:
                urllib.request.urlopen(req, timeout=5)
                self.fail("不該接受：%s" % payload)
            except urllib.error.HTTPError as exc:
                self.assertEqual(exc.code, code, payload)


class TestOfficePageMatchesTheConcept(Harness):
    """**套皮版必須是視覺定案那份**——視覺幾何不動，只換資料層。"""

    def test_視覺幾何與座標系來自定案版(self):
        page = office.PAGE_HTML
        self.assertIn("function iso(x,y,z)", page)
        self.assertIn("const UX=54, UY=34;", page)
        self.assertIn("const ROOM={x:7.6, y:7.6, z:3.1};", page)
        self.assertIn("drawPixelWorker", page)

    def test_模擬資料已被真實資料取代(self):
        page = office.PAGE_HTML
        # 隨機派工的模擬迴圈必須不見了
        self.assertNotIn("setInterval(()=>{ if(!paused&&Math.random()<.75)", page)
        self.assertNotIn("const AGENTS=[", page)
        # 真實資料來源
        self.assertIn("/api/office/state", page)
        self.assertIn("applyState", page)

    def test_待裁決有一級清單區塊(self):
        """**待裁決不能只畫在 canvas 右牆上**（實測：使用者說網頁上沒看到）。

        症狀：canvas 裡的看板是斜的、小的、要自己找；而旁邊的
        「需要人回覆」是 HTML 明列的 → 對比之下更找不到。
        解法：同一份資料再用 HTML 明列一份，放在畫布正上方。
        """
        page = office.PAGE_HTML
        self.assertIn('id="decideBox"', page)
        self.assertIn('id="decideList"', page)
        self.assertIn("renderPending", page)
        # 區塊必須在畫布之前（開頁就看到，不用往下捲）
        self.assertLess(page.index('id="decideBox"'), page.index('id="cv"'))
        # 分頁標題要帶數字 → 切到別的分頁也看得到有幾項等著
        self.assertIn("document.title=", page)

    def test_待裁決框在動畫左邊(self):
        """**框要放在動畫的左邊**（使用者指定的位置），且寬度是窄的對話框。"""
        page = office.PAGE_HTML
        self.assertIn('class="layout"', page)
        self.assertIn('class="side"', page)
        self.assertIn('class="main"', page)
        # 側欄在畫布之前 → 視覺上就是左邊
        self.assertLess(page.index('class="side"'), page.index('id="cv"'))
        # 窄框（使用者要求縮小一半：500 → 260）
        self.assertIn(".side{ position:absolute; left:0; top:0; width:min(260px,100%);",
                      page)
        # **辦公室要居於中央**：canvas 佔滿寬度並置中
        self.assertIn(".main{ width:100%; display:flex; justify-content:center; }", page)
        # 視窗太窄時對話框改回佔位（不疊在辦公室上）
        self.assertIn("@media (max-width: 1040px)", page)

    def test_框裡可以問負責角色(self):
        """**人必須先知道為什麼停住才能裁決** → 框裡要能直接問。"""
        page = office.PAGE_HTML
        self.assertIn("/api/office/ask", page)
        self.assertIn("sendAsk", page)
        self.assertIn("data-ask", page)
        # 也要顯示負責角色自己說的話（它最清楚發生了什麼事）
        self.assertIn("roleMessages", page)
        self.assertIn("msgsHtml", page)

    def test_看板要說得出要問誰(self):
        """看板徽章要寫「問 P1」而不是只有「待裁決」——看板上就要知道下一步找誰。"""
        page = office.PAGE_HTML
        self.assertIn("'問 '+pendingItems[i].seat", page)

    def test_一級清單有白話原因(self):
        page = office.PAGE_HTML
        self.assertIn("reasonText", page)

    def test_框裡只留問題_輸入框_與回覆(self):
        """**框是對話框，不是裁決面板**（使用者指示：下面裁決的部分拿掉）。

        框裡只留：要裁決的問題、可以打字的輸入框、負責角色的回覆。
        裁決命令改由點 canvas 右牆看板開的面板給（`openDecision`）。
        """
        page = office.PAGE_HTML
        self.assertIn("為什麼停住？", page)
        self.assertIn("data-ask", page)
        self.assertIn("msgsHtml", page)
        # 框裡不再有裁決命令（命令字串由 API 帶，頁面不該自己拼）
        self.assertNotIn("裁決（命令貼到終端機執行）", page)
        self.assertNotIn("data-copy", page)
        self.assertNotIn(".decide .cmds", page)
        # 但點 canvas 看板還是看得到命令
        self.assertIn("openDecision", page)
        self.assertIn("decisionCmd", page)

    def test_打字不會被重畫跳掉(self):
        """**實測「打兩個字就跳掉」**：頁面每 4 秒重畫清單 → 輸入框被換掉，
        焦點與已打的字都沒了。修法：草稿保留 + 還原焦點與游標。"""
        page = office.PAGE_HTML
        self.assertIn("pendingDrafts", page)
        self.assertIn("setSelectionRange", page)
        self.assertIn("document.activeElement", page)

    def test_小人本身要看得出在忙(self):
        """**使用者 2026-12-16：人一樣顯示忙碌狀態**。

        只有名牌寫字不夠 → 小人自己也要有「在忙」的視覺。
        但界線不能糊：**敲鍵盤＝手上真的有那一棒**；
        只是回合進行中／背景工作未完 → 不畫敲鍵盤，改用「轉圈圈＋肩線發亮」。
        """
        page = office.PAGE_HTML
        # 第三種狀態：busy（不是 idle 也不是 working）
        self.assertIn("w.state=a.state==='working'?'working':(a.busy?'busy':'idle')", page)
        self.assertIn("const busy=!working && w.state==='busy';", page)
        # 小人頭上的轉圈圈（畫在小人身上，不是只有名牌文字）
        self.assertIn("ctx.arc(hx,hy-16,10,", page)
        self.assertIn("ctx.strokeStyle='#38b6c9'", page)
        # 忙碌時往前靠，看得出人在忙
        self.assertIn("const lean=working?9:(busy?5:0);", page)
        # 但敲鍵盤只給真的有單的人（保持畫面不說謊）
        self.assertIn("const tapL=working?((tick>>1)%2)*1.6:0,", page)

    def test_回覆區不會被重畫拉回上面(self):
        """**實測「P1 的回答一直刷新，根本沒辦法捲下去看完」**。

        修法兩層：
        1. **內容沒變就不重畫 DOM**（指紋比對）→ 捲動位置與焦點自然不動；
        2. 真的重畫時**還原每個回覆區的捲動位置**（在底部就自動跟最新，
           不在底部就維持原位，不把人拉回去）。
        """
        page = office.PAGE_HTML
        self.assertIn("pendingSignature", page)
        self.assertIn("pendingSig", page)
        self.assertIn("atBottom", page)
        self.assertIn("scrollTop", page)
        self.assertIn("scrollHeight", page)


if __name__ == "__main__":
    unittest.main()
