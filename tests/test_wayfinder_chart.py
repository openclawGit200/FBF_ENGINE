"""**探路層：畫地圖棒與畢業迷霧棒**（2026-12-31 完整規劃 §3.5）。

**這組測試守什麼**：
- **§3.5a 畫地圖棒**：四條硬守衛（不准解決票／無迷霧不建地圖／依賴指向不存在的
  暫時編號／依賴成環／迷霧講得太鋒利）＋交件通過後地圖變 `walking`、
  迷霧與票真的落表。
- **§3.5b 前線派工**：前線第一張票要真的被派一棒；查資料票派思考者、
  訪談原型票派規劃者；手工準備票不派代理；同一張地圖同時最多一棒訪談或原型票。
- **§3.5c 畢業迷霧棒**：三個陣列合起來要涵蓋全部迷霧（漏一筆退件）；
  **連續 2 次畢業不出來 → 停派並列入狀態警告 `map_stalled`**。

**紅燈怎麼來的**：§3.5a 是引擎還沒有畫地圖交件 → 呼叫就炸；
§3.5b 是 tick 還不派票棒 → 查不到 task；§3.5c 是還沒有畢業交件與停派判斷。
"""
from __future__ import annotations

import os
import shutil
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from fbf_engine import engine, mcp_server, prompts, store, workflow  # noqa: E402
from tests.test_fbf_engine import Harness  # noqa: E402


#: 一場「宣告要建地圖」的訪談（`needs_map=true`）。
NEEDS_MAP_INTERVIEW = {
    "needs_map": True,
    "covers": ["R-001"],
    "rounds": [{
        "questions": [{
            "id": "Q1",
            "kind": "decision", "question_kind": "preference",
            "question": "這個需求要驗到哪一層？",
            "blocked_by": [],
            "recommendation": "邏輯層就好。",
            "answer": "對，邏輯層就好。",
        }],
        "open": [],
        "assumptions": [],
    }],
}


class WayfinderChartHarness(Harness):
    """共用輔助：需求、地圖、畫地圖棒。"""

    def _seed_requirement(self, requirement_id="R-001", confirmed=True):
        """**沿用 Harness 的需求**（已確認、沒有訪談紀錄）——這裡換成「要地圖」的訪談。"""
        super()._seed_requirement(requirement_id, confirmed)
        self._interview(requirement_id, NEEDS_MAP_INTERVIEW)

    # -- 查地圖相關的東西 --------------------------------------------

    def map_row(self, map_id="MAP-001"):
        return self.conn.execute(
            "SELECT * FROM maps WHERE id = ?", (map_id,)).fetchone()

    def chart_task(self, status="open"):
        return self.conn.execute(
            "SELECT * FROM tasks WHERE stage = ? AND status = ? ORDER BY id",
            (workflow.STAGE_CHART_MAP, status)).fetchone()

    def rechart_task(self, status="open"):
        return self.conn.execute(
            "SELECT * FROM tasks WHERE stage = ? AND status = ? ORDER BY id",
            (workflow.STAGE_RECHART, status)).fetchone()

    def ticket_tasks(self, status="open"):
        return self.conn.execute(
            "SELECT * FROM tasks WHERE stage = ? AND status = ? ORDER BY id",
            (engine.STAGE_TICKET, status)).fetchall()

    def fog_rows(self, map_id="MAP-001"):
        return self.conn.execute(
            "SELECT * FROM fog_items WHERE map_id = ? ORDER BY id",
            (map_id,)).fetchall()

    def ticket_rows(self, map_id="MAP-001"):
        return self.conn.execute(
            "SELECT * FROM decision_tickets WHERE map_id = ? ORDER BY id",
            (map_id,)).fetchall()

    def journal_ops(self, op):
        return self.conn.execute(
            "SELECT * FROM journal WHERE op = ? ORDER BY seq", (op,)).fetchall()

    def dispatch_text(self, task_id):
        row = self.conn.execute(
            "SELECT payload FROM outbox WHERE task_id = ? AND kind = 'dispatch'"
            " ORDER BY id DESC LIMIT 1", (task_id,)).fetchone()
        return str(row["payload"] or "") if row else ""

    # -- 走流程 ------------------------------------------------------

    def chart_a_map(self, chart=None):
        """**走一次畫地圖交件**（建地圖 → 派畫地圖棒 → 交件）。"""
        self.coordinator.tick()
        task = self.chart_task()
        self.assertIsNotNone(task, "沒有派畫地圖棒")
        payload = chart if chart is not None else self.default_chart()
        self.coordinator.complete_chart_map(task["id"], task["assigned_session"], payload)
        return task

    def default_chart(self):
        """**一張過得了守衛的地圖**。"""
        return {
            "destination": "走完要拿到一份可驗收的產物",
            "notes": "先查清楚再訪談",
            "fog": ["使用者回覆的時機還沒定下來",
                    "舊資料要不要搬還沒講清楚"],
            "tickets": [{
                "id": "T1", "type": "research", "title": "查舊流程怎麼收件",
                "question": "舊流程現在是怎麼收件的？", "blocked_by": [],
            }],
            "out_of_scope": [{"description": "支援舊資料搬遷",
                               "reason": "超出這趟地圖"}],
        }


class TestChartMapGuards(WayfinderChartHarness):
    """**§3.5a 的硬守衛**：照契約改一次就能過的那種。"""

    def test_畫地圖交件含已解決票被退(self):
        """**畫圖棒不准解決任何票**——票帶 `answer` → 退件。"""
        self.coordinator.tick()
        task = self.chart_task()
        chart = self.default_chart()
        chart["tickets"][0]["answer"] = "我順手查完了，答案是這樣"
        with self.assertRaises(workflow.GuardRejection) as ctx:
            self.coordinator.complete_chart_map(task["id"], task["assigned_session"], chart)
        self.assertEqual(workflow.GAP_MAP_CHART_RESOLVES_TICKET, ctx.exception.code)

    def test_畫地圖交件含已解決狀態的票被退(self):
        """票帶 `status='resolved'` → 一樣退件。"""
        self.coordinator.tick()
        task = self.chart_task()
        chart = self.default_chart()
        chart["tickets"][0]["status"] = "resolved"
        with self.assertRaises(workflow.GuardRejection) as ctx:
            self.coordinator.complete_chart_map(task["id"], task["assigned_session"], chart)
        self.assertEqual(workflow.GAP_MAP_CHART_RESOLVES_TICKET, ctx.exception.code)

    def test_無迷霧且票不超過三張被退(self):
        """**無迷霧不建地圖**——`fog` 空、票 1 張 → 退件（要求改走直接拆單）。"""
        self.coordinator.tick()
        task = self.chart_task()
        chart = self.default_chart()
        chart["fog"] = []
        with self.assertRaises(workflow.GuardRejection) as ctx:
            self.coordinator.complete_chart_map(task["id"], task["assigned_session"], chart)
        self.assertEqual(workflow.GAP_MAP_NO_FOG, ctx.exception.code)

    def test_無迷霧但票超過三張就放行(self):
        """**3 是寫死的門檻**——票超過 3 張就算沒有迷霧也准建地圖。"""
        self.coordinator.tick()
        task = self.chart_task()
        chart = self.default_chart()
        chart["fog"] = []
        chart["tickets"] = [
            {"id": "T%d" % index, "type": "research", "title": "第%d件" % index,
             "question": "第%d個問題是什麼？" % index, "blocked_by": []}
            for index in range(1, 5)
        ]
        self.coordinator.complete_chart_map(task["id"], task["assigned_session"], chart)
        self.assertEqual("walking", self.map_row()["status"])

    def test_依賴指向不存在的暫時編號被退(self):
        """`blocked_by` 指向同批不存在的編號 → 退件 `map.block_unknown`。"""
        self.coordinator.tick()
        task = self.chart_task()
        chart = self.default_chart()
        chart["tickets"][0]["blocked_by"] = ["T9"]
        with self.assertRaises(workflow.GuardRejection) as ctx:
            self.coordinator.complete_chart_map(task["id"], task["assigned_session"], chart)
        self.assertEqual(workflow.GAP_MAP_BLOCK_UNKNOWN, ctx.exception.code)

    def test_依賴成環被退(self):
        """票互相擋成環 → 退件 `map.block_cycle`。"""
        self.coordinator.tick()
        task = self.chart_task()
        chart = self.default_chart()
        chart["tickets"] = [
            {"id": "T1", "type": "research", "title": "甲", "question": "甲的問題是什麼",
             "blocked_by": ["T2"]},
            {"id": "T2", "type": "research", "title": "乙", "question": "乙的問題是什麼",
             "blocked_by": ["T1"]},
        ]
        with self.assertRaises(workflow.GuardRejection) as ctx:
            self.coordinator.complete_chart_map(task["id"], task["assigned_session"], chart)
        self.assertEqual(workflow.GAP_MAP_BLOCK_CYCLE, ctx.exception.code)

    def test_成環的退件訊息指名是哪幾張(self):
        """退件要**指名**成環的票（角色才改得對）。"""
        self.coordinator.tick()
        task = self.chart_task()
        chart = self.default_chart()
        chart["tickets"] = [
            {"id": "T1", "type": "research", "title": "甲", "question": "甲的問題是什麼",
             "blocked_by": ["T2"]},
            {"id": "T2", "type": "research", "title": "乙", "question": "乙的問題是什麼",
             "blocked_by": ["T1"]},
        ]
        with self.assertRaises(workflow.GuardRejection) as ctx:
            self.coordinator.complete_chart_map(task["id"], task["assigned_session"], chart)
        self.assertIn("甲", ctx.exception.message)
        self.assertIn("乙", ctx.exception.message)

    def test_迷霧描述含問號加選項字樣被退(self):
        """**問題講得鋒利的不准留迷霧**——含問號＋選項字樣 → 退件。"""
        self.coordinator.tick()
        task = self.chart_task()
        chart = self.default_chart()
        chart["fog"] = ["使用者要自己填資料，還是自動帶入？"]
        with self.assertRaises(workflow.GuardRejection) as ctx:
            self.coordinator.complete_chart_map(task["id"], task["assigned_session"], chart)
        self.assertEqual(workflow.GAP_MAP_FOG_TOO_SHARP, ctx.exception.code)

    def test_迷霧描述只有問號沒有選項字樣就放行(self):
        """**只有問號**還不夠——要**同時**有選項字樣才算太鋒利。"""
        self.coordinator.tick()
        task = self.chart_task()
        chart = self.default_chart()
        chart["fog"] = ["使用者回覆的時機還沒定下來？"]
        self.coordinator.complete_chart_map(task["id"], task["assigned_session"], chart)
        self.assertEqual("walking", self.map_row()["status"])

    def test_六個缺口代碼都有說明文字(self):
        """**每個缺口代碼都要有人看得懂的說明**（含缺哪一欄與可行下一步）。"""
        for code in (workflow.GAP_MAP_CHART_RESOLVES_TICKET,
                     workflow.GAP_MAP_NO_FOG,
                     workflow.GAP_MAP_BLOCK_UNKNOWN,
                     workflow.GAP_MAP_BLOCK_CYCLE,
                     workflow.GAP_MAP_FOG_TOO_SHARP,
                     workflow.GAP_MAP_FOG_UNACCOUNTED):
            self.assertIn(code, workflow.GAP_HINTS, "%s 沒有說明文字" % code)
            self.assertTrue(workflow.GAP_HINTS[code].strip())
            # **格式類**：形狀／資料寫錯 → 不燒「停等人」的退件預算。
            self.assertEqual("format", workflow.gap_class(code),
                             "%s 應該是格式類缺口" % code)


class TestChartMapCompletion(WayfinderChartHarness):
    """**§3.5a 交件通過**：地圖開始行進，迷霧與票真的落表。"""

    def test_交件通過後地圖變walking(self):
        """地圖 `status` 改 `walking`、journal 記 `map.charted`。"""
        self.chart_a_map()
        self.assertEqual("walking", self.map_row()["status"])
        self.assertEqual(1, len(self.journal_ops("map.charted")))

    def test_迷霧落表(self):
        """交件裡的每一筆迷霧都要真的落表（`status='fog'`）。"""
        self.chart_a_map()
        rows = [row for row in self.fog_rows() if row["status"] == "fog"]
        self.assertEqual(2, len(rows))
        self.assertIn("使用者回覆的時機還沒定下來",
                      [row["description"] for row in rows])

    def test_票落表而且是前線票(self):
        """交件裡的票要真的落成決策票（`status='open'`）。"""
        self.chart_a_map()
        rows = self.ticket_rows()
        self.assertEqual(1, len(rows))
        self.assertEqual("open", rows[0]["status"])
        self.assertEqual("research", rows[0]["type"])

    def test_確定不做落表(self):
        """`out_of_scope` → 同一張地圖的「確定不做」。"""
        self.chart_a_map()
        rows = [row for row in self.fog_rows() if row["status"] == "out_of_scope"]
        self.assertEqual(1, len(rows))
        self.assertEqual("支援舊資料搬遷", rows[0]["description"])
        self.assertEqual("超出這趟地圖", rows[0]["reason"])

    def test_票的依賴關係落表(self):
        """`blocked_by` 指向同批的票 → `ticket_blocks` 真的有一列。"""
        self.coordinator.tick()
        task = self.chart_task()
        chart = self.default_chart()
        chart["tickets"] = [
            {"id": "T1", "type": "research", "title": "甲", "question": "甲的問題是什麼",
             "blocked_by": []},
            {"id": "T2", "type": "research", "title": "乙", "question": "乙的問題是什麼",
             "blocked_by": ["T1"]},
        ]
        self.coordinator.complete_chart_map(task["id"], task["assigned_session"], chart)
        rows = self.conn.execute(
            "SELECT * FROM ticket_blocks ORDER BY ticket_id, blocked_by").fetchall()
        self.assertEqual(1, len(rows))
        tickets = [row["id"] for row in self.ticket_rows()]
        self.assertEqual(tickets[1], rows[0]["ticket_id"])
        self.assertEqual(tickets[0], rows[0]["blocked_by"])

    def test_票可以擋住後面才開的那一張(self):
        """**沒有成環就准**——甲可以擋住後面才開的乙（依賴不分先後）。"""
        self.coordinator.tick()
        task = self.chart_task()
        chart = self.default_chart()
        chart["tickets"] = [
            {"id": "T1", "type": "research", "title": "甲", "question": "甲的問題是什麼",
             "blocked_by": ["T2"]},
            {"id": "T2", "type": "research", "title": "乙", "question": "乙的問題是什麼",
             "blocked_by": []},
        ]
        self.coordinator.complete_chart_map(task["id"], task["assigned_session"], chart)
        rows = self.conn.execute(
            "SELECT * FROM ticket_blocks ORDER BY ticket_id").fetchall()
        self.assertEqual(1, len(rows))
        tickets = [row["id"] for row in self.ticket_rows()]
        self.assertEqual(tickets[0], rows[0]["ticket_id"])
        self.assertEqual(tickets[1], rows[0]["blocked_by"])

    def test_需求掛在地圖上(self):
        """訪談說要地圖 → 需求掛上 `map_id`。"""
        self.coordinator.tick()
        row = self.conn.execute(
            "SELECT map_id FROM requirements WHERE id = 'R-001'").fetchone()
        self.assertEqual("MAP-001", row["map_id"])


class TestChartMapPrompt(WayfinderChartHarness):
    """**提示詞**：要講清楚規則，且放得下。"""

    def test_畫地圖提示詞放得下(self):
        """**每一棒都要在字數預算內**（`workflow.PROMPT_LIMIT`）。"""
        text = prompts.render_chart_map_prompt("T-000001", "MAP-001", "走完要拿到什麼")
        self.assertLess(len(text), workflow.PROMPT_LIMIT,
                        "畫地圖棒 %d 字 → 超過上限 %d"
                        % (len(text), workflow.PROMPT_LIMIT))

    def test_畫地圖提示詞帶著目的地與規則(self):
        """目的地、迷霧判準、四型票、不准解決票、無迷霧不建地圖都要在。"""
        text = prompts.render_chart_map_prompt("T-000001", "MAP-001", "走完要拿到什麼")
        self.assertIn("走完要拿到什麼", text)
        self.assertIn("research", text)
        self.assertIn("prototype", text)
        self.assertIn("grilling", text)
        self.assertIn("task", text)
        self.assertIn("不准解決票", text)
        self.assertIn("無迷霧不建地圖", text)
        self.assertIn("fbflow_chart_map_complete", text)

    def test_畢業迷霧提示詞放得下(self):
        """畢業迷霧棒也要放得下。"""
        text = prompts.render_rechart_prompt(
            "T-000001", "MAP-001", "走完要拿到什麼",
            [{"id": 1, "description": "使用者回覆的時機還沒定下來"}])
        self.assertLess(len(text), workflow.PROMPT_LIMIT,
                        "畢業迷霧棒 %d 字 → 超過上限 %d"
                        % (len(text), workflow.PROMPT_LIMIT))

    def test_畢業迷霧提示詞逐筆列出迷霧(self):
        """**逐筆交代**——每一筆迷霧都要在提示詞裡看得見。"""
        text = prompts.render_rechart_prompt(
            "T-000001", "MAP-001", "走完要拿到什麼",
            [{"id": 1, "description": "使用者回覆的時機還沒定下來"},
             {"id": 2, "description": "舊資料要不要搬還沒講清楚"}])
        self.assertIn("使用者回覆的時機還沒定下來", text)
        self.assertIn("舊資料要不要搬還沒講清楚", text)
        self.assertIn("graduate", text)
        self.assertIn("still_fog", text)
        self.assertIn("fbflow_rechart_complete", text)


class TestFrontierDispatch(WayfinderChartHarness):
    """**§3.5b 前線派工**：前線第一張票要真的被派一棒。"""

    def _chart_with_tickets(self, tickets):
        self.coordinator.tick()
        task = self.chart_task()
        chart = self.default_chart()
        chart["tickets"] = tickets
        self.coordinator.complete_chart_map(task["id"], task["assigned_session"], chart)
        self.coordinator.tick()

    def test_前線非空就派一棒(self):
        """前線有票 → 派一棒處理**前線第一張票**。"""
        self._chart_with_tickets([
            {"id": "T1", "type": "research", "title": "查舊流程", "question": "舊流程怎麼收件",
             "blocked_by": []},
        ])
        tasks = self.ticket_tasks()
        self.assertEqual(1, len(tasks), "前線有票卻沒派棒")
        self.assertEqual("THINKER", tasks[0]["assigned_role"],
                         "查資料票要派給思考者")

    def test_訪談票派給規劃者(self):
        """訪談票 → 規劃者席位。"""
        self._chart_with_tickets([
            {"id": "T1", "type": "grilling", "title": "問使用者",
             "question": "要驗到哪一層？", "blocked_by": []},
        ])
        tasks = self.ticket_tasks()
        self.assertEqual(1, len(tasks))
        self.assertEqual("PLANNER", tasks[0]["assigned_role"])

    def test_提示詞帶著目的地本票問題與迷霧(self):
        """**派工提示詞組裝處在 engine.py**：帶目的地、本票問題、迷霧（只讀）。"""
        self._chart_with_tickets([
            {"id": "T1", "type": "grilling", "title": "問使用者",
             "question": "要驗到哪一層？", "blocked_by": []},
        ])
        text = self.dispatch_text(self.ticket_tasks()[0]["id"])
        self.assertIn("走完要拿到一份可驗收的產物", text)
        self.assertIn("要驗到哪一層？", text)
        self.assertIn("使用者回覆的時機還沒定下來", text)

    def test_要人參與的票明示不准代答(self):
        """訪談票 → 提示詞要明講**代理不准代答**。"""
        self._chart_with_tickets([
            {"id": "T1", "type": "grilling", "title": "問使用者",
             "question": "要驗到哪一層？", "blocked_by": []},
        ])
        text = self.dispatch_text(self.ticket_tasks()[0]["id"])
        self.assertIn("不准代答", text)
        self.assertIn("human_evidence", text)

    def test_手工準備票不派給任何代理(self):
        """**手工準備票不派給代理**——改列入狀態查詢的待人事項。"""
        self._chart_with_tickets([
            {"id": "T1", "type": "task", "title": "準備測試信箱",
             "question": "測試信箱在哪？", "blocked_by": []},
        ])
        self.assertEqual([], list(self.ticket_tasks()),
                         "手工準備票不該派給任何代理")
        pending = workflow.pending_human_items(self.conn)
        self.assertEqual(["DT-001"], [item["ticket_id"]
                                      for item in pending["input_tickets"]])

    def test_同一張地圖同時最多一棒訪談或原型票(self):
        """**節流**：同一張地圖同時最多一棒訪談或原型票在跑。"""
        self._chart_with_tickets([
            {"id": "T1", "type": "grilling", "title": "問使用者一",
             "question": "問題一？", "blocked_by": []},
            {"id": "T2", "type": "grilling", "title": "問使用者二",
             "question": "問題二？", "blocked_by": []},
        ])
        self.assertEqual(1, len(self.ticket_tasks()), "同時只准一棒訪談票")
        self.coordinator.tick()
        self.assertEqual(1, len(self.ticket_tasks()), "訪談票不准並行")


class TestRechartCompletion(WayfinderChartHarness):
    """**§3.5c 畢業迷霧棒**：三個陣列要涵蓋全部迷霧。"""

    def _chart_only_fog(self, fog):
        self.coordinator.tick()
        task = self.chart_task()
        chart = self.default_chart()
        chart["fog"] = fog
        chart["tickets"] = []
        self.coordinator.complete_chart_map(task["id"], task["assigned_session"], chart)
        self.coordinator.tick()
        return self.rechart_task()

    def test_前線空迷霧非空就派畢業迷霧棒(self):
        """前線空、迷霧非空 → 派畢業迷霧棒。"""
        task = self._chart_only_fog(["使用者回覆的時機還沒定下來",
                                      "舊資料要不要搬還沒講清楚"])
        self.assertIsNotNone(task, "迷霧還在卻沒派畢業迷霧棒")

    def test_畢業交件漏一筆迷霧被退(self):
        """**三個陣列合起來要涵蓋全部迷霧**——漏一筆退件 `map.fog_unaccounted`。。"""
        task = self._chart_only_fog(["使用者回覆的時機還沒定下來",
                                      "舊資料要不要搬還沒講清楚"])
        payload = {
            "graduate": [{"fog_id": 1, "type": "research", "title": "查時機",
                          "question": "回覆時機有哪幾種？"}],
            "out_of_scope": [],
            "still_fog": [],
        }
        with self.assertRaises(workflow.GuardRejection) as ctx:
            self.coordinator.complete_rechart(task["id"], task["assigned_session"], payload)
        self.assertEqual(workflow.GAP_MAP_FOG_UNACCOUNTED, ctx.exception.code)

    def test_畢業交件涵蓋全部迷霧就收(self):
        """三個去向都寫了 → 收掉，journal 記 `map.recharted`。"""
        task = self._chart_only_fog(["使用者回覆的時機還沒定下來",
                                      "舊資料要不要搬還沒講清楚"])
        payload = {
            "graduate": [{"fog_id": 1, "type": "research", "title": "查時機",
                          "question": "回覆時機有哪幾種？"}],
            "out_of_scope": [{"fog_id": 2, "reason": "超出這趟地圖"}],
            "still_fog": [],
        }
        result = self.coordinator.complete_rechart(task["id"], task["assigned_session"], payload)
        self.assertEqual(0, result["fog_after"])
        self.assertEqual(1, len(self.journal_ops("map.recharted")))
        rows = {row["id"]: row["status"] for row in self.fog_rows()}
        self.assertEqual("graduated", rows[1])
        self.assertEqual("out_of_scope", rows[2])

    def test_仍迷霧要寫理由(self):
        """**still_fog 要寫一句為什麼**——理由會留在迷霧上。"""
        task = self._chart_only_fog(["使用者回覆的時機還沒定下來"])
        payload = {"still_fog": [{"fog_id": 1, "reason": "還不知道誰會回"}]}
        self.coordinator.complete_rechart(task["id"], task["assigned_session"], payload)
        row = self.fog_rows()[0]
        self.assertEqual("fog", row["status"])
        self.assertEqual("還不知道誰會回", row["reason"])

    def test_連續兩次畢業不出來就停派並列入狀態警告(self):
        """**連續 2 次**畢業不出來 → 停派、列入狀態警告 `map_stalled`。"""
        task = self._chart_only_fog(["使用者回覆的時機還沒定下來"])
        payload = {"still_fog": [{"fog_id": 1, "reason": "還不知道誰會回"}]}
        # 第一次畢業：還是有迷霧、前線還是空 → 算「畢業不出來」。
        self.coordinator.complete_rechart(task["id"], task["assigned_session"], payload)
        self.coordinator.tick()
        second = self.rechart_task()
        self.assertIsNotNone(second, "第一次畢業不出來 → 還要再派一次")
        # 第二次畢業：連續兩次 → 停派。
        self.coordinator.complete_rechart(second["id"], second["assigned_session"], payload)
        self.coordinator.tick()
        self.assertIsNone(self.rechart_task(), "連續 2 次畢業不出來 → 應該停派")
        self.assertEqual(1, len(self.journal_ops("map.stalled")))
        status = engine.maps_status(self.conn)
        self.assertEqual("map_stalled", status[0].get("warning"))
        self.assertTrue(status[0].get("stalled"))

    def test_停派時地圖還在原地(self):
        """停派**不等於放棄**——地圖與票都還在（人可以裁決或放棄）。"""
        task = self._chart_only_fog(["使用者回覆的時機還沒定下來"])
        payload = {"still_fog": [{"fog_id": 1, "reason": "還不知道誰會回"}]}
        self.coordinator.complete_rechart(task["id"], task["assigned_session"], payload)
        self.coordinator.tick()
        second = self.rechart_task()
        self.coordinator.complete_rechart(second["id"], second["assigned_session"], payload)
        self.assertEqual("walking", self.map_row()["status"])


class TestChartMapTools(unittest.TestCase):
    """**MCP 工具層**：三個新工具要真的能呼叫，缺口代碼要**原樣回來**。"""

    PLANNER = "ses_mcp_planner"
    WORKER = "ses_mcp_worker"

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="fbf-wayfinder-mcp-")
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
            for role, short in (("PLANNER", "P1"), ("WORKER", "W1")):
                self.conn.execute(
                    "INSERT INTO roles(role, short_name, session_id, agent, status,"
                    " project_code, workdir, created_at)"
                    " VALUES (?,?,NULL,'opencode','active','','',?)",
                    (role, short, store.now()))
        self.call("fbflow_register", {"role": "PLANNER", "short_name": "P1"},
                  self.PLANNER)
        self.call("fbflow_register", {"role": "WORKER", "short_name": "W1"},
                  self.WORKER)
        self.map_id = self._make_map()
        self.task_id = self._make_chart_task()

    def _restore_env(self):
        if self._old_root is None:
            os.environ.pop(mcp_server.ENV_PROJECT_ROOT, None)
        else:
            os.environ[mcp_server.ENV_PROJECT_ROOT] = self._old_root

    def call(self, name, args, session):
        params = {"_meta": {mcp_server.META_SESSION_KEY: session}}
        return self.server.call_tool(name, args, params)

    def _make_map(self):
        with store.tx(self.conn):
            map_id = store.next_id(self.conn, "map", "MAP", 3)
            self.conn.execute(
                "INSERT INTO maps(id, destination, status, created_at, updated_at)"
                " VALUES (?,?,?,?,?)",
                (map_id, "走完要拿到什麼", "charting", store.now(), store.now()))
        return map_id

    def _make_chart_task(self):
        with store.tx(self.conn):
            task_id = store.next_id(self.conn, "tasks", "T", 6)
            self.conn.execute(
                store.SQL_TASK_INSERT_WORK_ONLY,
                (task_id, None, workflow.STAGE_CHART_MAP, self.PLANNER,
                 "PLANNER", store.now(), store.now()))
            store.journal(self.conn, "map.chart.dispatch", task_id,
                          detail={"map_id": self.map_id, "task_id": task_id})
        return task_id

    def _chart(self, **overrides):
        chart = {
            "destination": "走完要拿到什麼",
            "notes": "",
            "fog": ["使用者回覆的時機還沒定下來"],
            "tickets": [{"id": "T1", "type": "research", "title": "查舊流程",
                         "question": "舊流程怎麼收件？", "blocked_by": []}],
            "out_of_scope": [],
        }
        chart.update(overrides)
        return chart

    def test_交件工具在工具表裡(self):
        """三個新工具都要在 `TOOLS` 裡（`tools/list` 的來源）。"""
        names = [tool["name"] for tool in mcp_server.TOOLS]
        for name in ("fbflow_chart_map_complete", "fbflow_rechart_complete",
                     "fbflow_map_abandon"):
            self.assertIn(name, names)

    def test_守衛退件的缺口代碼原樣回來(self):
        """**缺口代碼原樣回給角色**（角色才改得對）。"""
        result = self.call("fbflow_chart_map_complete",
                           {"task_id": self.task_id,
                            "chart": self._chart(tickets=[{
                                "id": "T1", "type": "research", "title": "查舊流程",
                                "question": "舊流程怎麼收件？", "blocked_by": [],
                                "answer": "我順手查完了"}])},
                           self.PLANNER)
        self.assertFalse(result["ok"])
        self.assertEqual(workflow.GAP_MAP_CHART_RESOLVES_TICKET, result["code"])

    def test_交件通過工具回成功(self):
        """守衛都過 → 工具回 ok，地圖變 `walking`。"""
        result = self.call("fbflow_chart_map_complete",
                           {"task_id": self.task_id, "chart": self._chart()},
                           self.PLANNER)
        self.assertTrue(result["ok"], result.get("message"))
        row = self.conn.execute(
            "SELECT status FROM maps WHERE id = ?", (self.map_id,)).fetchone()
        self.assertEqual("walking", row["status"])

    def test_放棄地圖只能規劃者呼叫(self):
        """**只有人透過規劃者轉達才能放棄**→ 工作者呼叫要被擋。"""
        result = self.call("fbflow_map_abandon",
                           {"map_id": self.map_id, "reason": "走不下去"},
                           self.WORKER)
        self.assertFalse(result["ok"])
        self.assertEqual(mcp_server.CODE_ROLE_DENIED, result["code"])

    def test_放棄地圖要理由(self):
        """**理由必填**——沒有理由就退件。"""
        result = self.call("fbflow_map_abandon",
                           {"map_id": self.map_id, "reason": "  "},
                           self.PLANNER)
        self.assertFalse(result["ok"])

    def test_放棄地圖會解除閘門(self):
        """放棄 → 地圖 `abandoned`、需求的地圖關聯清空。"""
        result = self.call("fbflow_map_abandon",
                           {"map_id": self.map_id, "reason": "人決定不走這條路"},
                           self.PLANNER)
        self.assertTrue(result["ok"], result.get("message"))
        row = self.conn.execute(
            "SELECT status FROM maps WHERE id = ?", (self.map_id,)).fetchone()
        self.assertEqual("abandoned", row["status"])


if __name__ == "__main__":
    unittest.main()
