"""**復用工具累積與加速量測**（完整規劃 8.8a／8.8b／8.8c）。

**原則寫死**：**先查復用，再決定新建；用過且驗收通過，才算已驗證工具；
變快要看數字。**

**這個檔守三組事**（§14.6c 的 8.8 案例）：
- **8.8a 登記**：結案交件可附 `reusable_tools` 陣列 → 引擎落表；
  `verified` **依該工單驗收結果自動填**（交件者自己填的不算數）；
  介面超過 200 字退件；同名重複登記退件；
  來源工單驗收未全過卻標已驗證 → 守衛 `tool.unverified_claim`。
- **8.8b 先查復用**：拆單提示詞要帶登記工具清單；
  工單引用工具結案後 `use_count` 加一、`last_used_at` 更新；
  引用不存在的工具編號，建單時退件 `tool.unknown`。
- **8.8c 同型三次抽樣板**：同型結案 3 張 → 抽樣板候選；2 張不抽；
  登記表已有同名工具就不抽。

外加 **E22／E23**（加速量測）：固定種子資料逐項斷言；樣本小於 3 標樣本不足。
"""
from __future__ import annotations

import json
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from fbf_engine import evidence_pack, project, store, workflow  # noqa: E402
from tests.test_fbf_engine import HANDOFF, Harness  # noqa: E402

#: `rule_pipeline` 是第三期（8.1b）才會建的模組 → 防護式匯入，
#: 讓每個案例各自紅（紅的原因＝功能未施工）。
try:
    from fbf_engine import rule_pipeline  # noqa: E402
except ImportError:  # pragma: no cover - 第三期施工前都走這裡
    rule_pipeline = None


#: 8.8a 寫死的上限：**介面一句話講清楚**——超過 200 字就退件
#: （介面講不清就沒人敢用）。
INTERFACE_LIMIT = 200

#: 工具名稱（測試固定種子資料用）。
TOOL_NAME = "PDF 裁切器"
TOOL_INTERFACE = "輸入 PDF 路徑，輸出 PNG 序列"
TOOL_LOCATION = "tools/pdf_crop.py"


class ReusableToolsHarness(Harness):
    """共用輔助：走流程到結案、查工具表、查退件。"""

    # ------------------------------------------------------------ 流程

    def close_payload(self, reusable_tools=None, **over):
        payload = {
            "action": "close",
            "close_reason": "做完了",
            "rework_reason": "", "rework_type": "",
            "diagnosis": "", "remedy": "",
            "handoff": HANDOFF,
        }
        if reusable_tools is not None:
            payload["reusable_tools"] = reusable_tools
        payload.update(over)
        return payload

    def run_to_adjudicate(self, work_id="W-001", verify_status="PASS"):
        """走完整流程到**裁決棒**（驗收結果決定 `verified` 怎麼自動填）。"""
        self.make_work()
        self.coordinator.tick()
        self.submit(workflow.DESIGN, self.design_payload(), "ses_thinker",
                    work_id=work_id)
        self.submit(workflow.ACCEPTANCE_DESIGN, self.acceptance_payload(),
                    "ses_planner", work_id=work_id)
        self.submit(workflow.BUILD, self.build_payload(), "ses_worker",
                    work_id=work_id)
        self.submit(workflow.VERIFY, self.verify_payload(status=verify_status),
                    "ses_thinker", work_id=work_id)
        return self.open_task(work_id, workflow.ADJUDICATE)

    def submit_close(self, reusable_tools=None, work_id="W-001", **over):
        return self.submit(workflow.ADJUDICATE,
                           self.close_payload(reusable_tools, **over),
                           "ses_planner", work_id=work_id)

    # ------------------------------------------------------------ 查詢

    def last_submission(self):
        row = self.conn.execute(
            "SELECT id, status, gaps FROM submissions ORDER BY id DESC LIMIT 1"
        ).fetchone()
        if row is None:
            return "", []
        return str(row["status"] or ""), json.loads(row["gaps"] or "[]")

    def gaps(self):
        return self.last_submission()[1]

    def tools(self):
        return self.conn.execute(
            "SELECT * FROM reusable_tools ORDER BY id").fetchall()

    def tool_by_name(self, name):
        return self.conn.execute(
            "SELECT * FROM reusable_tools WHERE name = ?", (name,)).fetchone()

    def manual_candidates(self):
        return self.conn.execute(
            "SELECT id, source, statement, status, evidence_refs FROM rule_candidates"
            " WHERE source = 'manual' ORDER BY id").fetchall()

    # ------------------------------------------------------------ 種子資料

    def insert_tool(self, name=TOOL_NAME, interface=TOOL_INTERFACE,
                    location=TOOL_LOCATION, verified=0, use_count=0,
                    source_work_id="W-001", project_code="PRJ-TEST",
                    status="active", created_at=""):
        with store.tx(self.conn):
            cursor = self.conn.execute(
                "INSERT INTO reusable_tools(name, source_work_id, project_code,"
                " interface, location, verified, use_count, last_used_at, status,"
                " created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (name, source_work_id, project_code, interface, location,
                 int(verified), int(use_count), None, status,
                 created_at or store.now(), store.now()))
            return int(cursor.lastrowid)

    def seed_round(self, seq, code):
        """造一輪專案（`project_codes`）——E23 的退場候選要算「連續 3 輪」。"""
        created = "2026-%02d-01T00:00:00" % (seq + 1)
        closed = "2026-%02d-28T23:59:59" % (seq + 1)
        with store.tx(self.conn):
            self.conn.execute(
                "INSERT INTO project_codes(code, seq, state, reason, created_at, closed_at)"
                " VALUES (?,?,?,?,?,?)",
                (code, seq, "closed", "測試用的第 %d 輪" % seq, created, closed))

    def seed_closed_works(self, count, title="PDF 裁切功能處理", kind="feature"):
        """造 `count` 張**同型結案工單**（同種類 ＋ 標題前 10 字相同）。"""
        code = project.current_code(self.conn)
        with store.tx(self.conn):
            for index in range(count):
                work_id = "W-8%02d" % (index + 1)
                self.conn.execute(
                    "INSERT INTO works(id, title, requirement_id, state, version,"
                    " work_kind, project_code, created_at, updated_at)"
                    " VALUES (?,?,?,?,?,?,?,?,?)",
                    (work_id, title, "R-001", "closed", 1, kind, code,
                     "2026-12-01T10:00:00", "2026-12-01T10:00:00"))
        return code

    def seed_duration_works(self, count, title="PDF 裁切功能處理"):
        """造有派工時間與結案交件的工單（E22 的耗時量測要這兩頭）。"""
        code = project.current_code(self.conn)
        with store.tx(self.conn):
            for index in range(count):
                work_id = "W-7%02d" % (index + 1)
                task_id = "T-7%02d" % (index + 1)
                self.conn.execute(
                    "INSERT INTO works(id, title, requirement_id, state, version,"
                    " work_kind, project_code, created_at, updated_at)"
                    " VALUES (?,?,?,?,?,?,?,?,?)",
                    (work_id, title, "R-001", "closed", 1, "feature", code,
                     "2026-12-01T10:00:00", "2026-12-01T10:00:00"))
                self.conn.execute(
                    "INSERT INTO tasks(id, work_id, stage, status, created_at,"
                    " updated_at) VALUES (?,?,?,?,?,?)",
                    (task_id, work_id, workflow.BUILD, "done",
                     "2026-12-01T10:00:00", "2026-12-01T10:00:00"))
                self.conn.execute(
                    "INSERT INTO submissions(id, task_id, work_id, expected_version,"
                    " session_id, stage, payload, status, gaps, project_code,"
                    " created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                    ("S-7%02d" % (index + 1), task_id, work_id, 1, "ses_worker",
                     workflow.ADJUDICATE, "{}", "applied", "[]", code,
                     "2026-12-01T10:30:00", "2026-12-01T10:30:00"))
        return code

    def decompose_prompt(self):
        """驅動到**拆單棒**並取回它的派工提示詞。"""
        self.coordinator.tick()
        notes = self.conn.execute(
            "SELECT * FROM tasks WHERE stage = ? AND status = 'open'",
            (workflow.STAGE_DESIGN_NOTES,)).fetchone()
        if notes is None:
            return ""
        self.coordinator.complete_design_notes(notes["id"], notes["assigned_session"],
                                               "決策一：接上既有工具")
        self.coordinator.tick()
        task = self.conn.execute(
            "SELECT * FROM tasks WHERE stage = ? AND status = 'open'",
            (workflow.STAGE_DECOMPOSE,)).fetchone()
        if task is None:
            return ""
        row = self.conn.execute(
            "SELECT payload FROM outbox WHERE task_id = ? ORDER BY id DESC LIMIT 1",
            (task["id"],)).fetchone()
        return str(row["payload"] or "") if row else ""


class TestReusableToolRegistration(ReusableToolsHarness):
    """8.8a：**結案交件登記工具落表**，`verified` 依驗收結果自動填。"""

    def test_結案交件登記的工具落表(self):
        self.make_work()
        self.coordinator.tick()
        self.submit(workflow.DESIGN, self.design_payload(), "ses_thinker")
        self.submit(workflow.ACCEPTANCE_DESIGN, self.acceptance_payload(),
                    "ses_planner")
        self.submit(workflow.BUILD, self.build_payload(), "ses_worker")
        self.submit(workflow.VERIFY, self.verify_payload(), "ses_thinker")
        self.submit_close([{"name": TOOL_NAME, "interface": TOOL_INTERFACE,
                            "location": TOOL_LOCATION}])
        rows = self.tools()
        self.assertEqual(len(rows), 1, "登記的工具沒有落表")
        row = rows[0]
        self.assertEqual(row["name"], TOOL_NAME)
        self.assertEqual(row["interface"], TOOL_INTERFACE)
        self.assertEqual(row["location"], TOOL_LOCATION)
        self.assertEqual(row["source_work_id"], "W-001",
                         "要記住工具是從哪張工單來的")
        work_row = self.conn.execute(
            "SELECT project_code FROM works WHERE id = 'W-001'").fetchone()
        self.assertEqual(row["project_code"], work_row["project_code"],
                         "要記住工具是來自哪一輪專案（來源輪次）")
        self.assertEqual(row["status"], "active")
        self.assertEqual(int(row["use_count"] or 0), 0)

    def test_已驗證依驗收結果自動填(self):
        """驗收全過 → `verified=1`（**不是交件者填的**）。"""
        self.run_to_adjudicate()
        self.submit_close([{"name": TOOL_NAME, "interface": TOOL_INTERFACE,
                            "location": TOOL_LOCATION}])
        rows = self.tools()
        self.assertEqual(len(rows), 1, "登記的工具沒有落表")
        self.assertEqual(int(rows[0]["verified"] or 0), 1,
                         "驗收全過 → 已驗證要自動填 1")

    def test_交件者自己填的已驗證不算數(self):
        """交件者填 `verified=0` → 引擎照驗收結果填（不採信交件者）。"""
        self.run_to_adjudicate()
        self.submit_close([{"name": TOOL_NAME, "interface": TOOL_INTERFACE,
                            "location": TOOL_LOCATION, "verified": 0}])
        rows = self.tools()
        self.assertEqual(len(rows), 1, "登記的工具沒有落表")
        self.assertEqual(int(rows[0]["verified"] or 0), 1,
                         "交件者自己填的已驗證不算數——要依驗收結果自動填")

    def test_沒產出可復用工具就交空陣列(self):
        """**沒產出就交空陣列**——不准硬湊。"""
        self.run_to_adjudicate()
        self.submit_close([])
        self.assertEqual(self.tools(), [], "空陣列不該產生任何登記")


class TestReusableToolRejections(ReusableToolsHarness):
    """8.8a 的三個退件情況。"""

    def test_來源工單驗收未全過卻標已驗證被退(self):
        """守衛 `tool.unverified_claim`：驗收未全過卻標已驗證 → 退件。"""
        self.run_to_adjudicate(verify_status="FAIL")
        self.submit_close([{"name": TOOL_NAME, "interface": TOOL_INTERFACE,
                            "location": TOOL_LOCATION, "verified": 1}])
        status, gaps = self.last_submission()
        self.assertEqual(status, "rejected", "驗收未全過卻標已驗證要被退")
        self.assertIn("tool.unverified_claim", gaps,
                      "退件要帶缺口代碼 tool.unverified_claim（實際：%s）" % gaps)
        self.assertEqual(self.tools(), [], "被退的件不准留下登記")

    def test_介面超過兩百字被退(self):
        """介面超過 200 字退件（介面講不清就沒人敢用）。"""
        self.run_to_adjudicate()
        self.submit_close([{"name": TOOL_NAME,
                            "interface": "接" * (INTERFACE_LIMIT + 1),
                            "location": TOOL_LOCATION}])
        status, gaps = self.last_submission()
        self.assertEqual(status, "rejected", "介面超過 200 字要被退")
        self.assertTrue(gaps, "退件要帶缺口代碼（實際：%s）" % gaps)
        self.assertEqual(self.tools(), [], "被退的件不准留下登記")

    def test_同名重複登記被退(self):
        """同名重複登記退件（工具名稱全表唯一）。"""
        self.run_to_adjudicate()
        # **先種一筆同名工具**（當作之前那張工單登記過的）→ 這次再登記同名要退。
        self.insert_tool(name=TOOL_NAME, interface=TOOL_INTERFACE,
                         location=TOOL_LOCATION, source_work_id="W-001")
        self.submit_close([{"name": TOOL_NAME, "interface": TOOL_INTERFACE,
                            "location": TOOL_LOCATION}])
        status, gaps = self.last_submission()
        self.assertEqual(status, "rejected", "同名重複登記要被退")
        self.assertTrue(gaps, "退件要帶缺口代碼（實際：%s）" % gaps)
        self.assertEqual(len(self.tools()), 1, "同名不該產生第二筆")


class TestReuseBeforeRebuild(ReusableToolsHarness):
    """8.8b：**切單與設計先查復用**。"""

    def test_拆單提示詞含登記工具清單(self):
        """拆單棒要帶 `status='active'` 的工具清單（名稱／介面／位置／
        已驗證否／使用次數）。"""
        self._seed_requirement("R-002")
        work_id = self.coordinator.create_work("工具來源工單", "R-002",
                                               "做出可復用的工具",
                                               [{"name": "out.txt"}], "")
        self.insert_tool(name=TOOL_NAME, interface=TOOL_INTERFACE,
                         location=TOOL_LOCATION, verified=1, use_count=7,
                         source_work_id=work_id)
        text = self.decompose_prompt()
        self.assertTrue(text, "沒有派拆單棒（測試前提不對）")
        self.assertIn(TOOL_NAME, text, "拆單提示詞要帶工具名稱")
        self.assertIn(TOOL_INTERFACE, text, "拆單提示詞要帶工具介面")
        self.assertIn(TOOL_LOCATION, text, "拆單提示詞要帶工具位置")
        self.assertIn("驗證", text, "拆單提示詞要帶「已驗證否」")
        self.assertIn("7", text, "拆單提示詞要帶使用次數")

    def test_工單引用工具結案後使用次數加一(self):
        """工單結案 → 引擎對引用到的工具 `use_count` 加一、`last_used_at` 更新。"""
        # **第一張工單**：做出那個工具並結案（工具的來源工單）。
        self.run_to_adjudicate()
        self.submit_close()
        tool_id = self.insert_tool(name=TOOL_NAME, interface=TOOL_INTERFACE,
                                   location=TOOL_LOCATION, verified=1,
                                   source_work_id="W-001")
        row = self.tool_by_name(TOOL_NAME)
        before = int(row["use_count"] or 0)
        self.assertIsNone(row["last_used_at"], "還沒被引用過就不該有時間")

        # **第二張工單**：建單時就引用那個工具 → 結案後使用次數要加一。
        self.coordinator.create_work(title="引用工具的單", requirement_id="R-001",
                                     content="接上既有工具",
                                     expected_outputs=[{"name": "out2.txt"}],
                                     reused_tool_ids=[tool_id])
        self.coordinator.tick()
        self.submit(workflow.DESIGN, self.design_payload(), "ses_thinker",
                    work_id="W-002")
        self.submit(workflow.ACCEPTANCE_DESIGN, self.acceptance_payload(),
                    "ses_planner", work_id="W-002")
        self.submit(workflow.BUILD, self.build_payload(), "ses_worker",
                    work_id="W-002")
        self.submit(workflow.VERIFY, self.verify_payload(), "ses_thinker",
                    work_id="W-002")
        self.submit_close(work_id="W-002")

        after = self.tool_by_name(TOOL_NAME)
        self.assertEqual(int(after["use_count"] or 0), before + 1,
                         "工單結案後引用到的工具使用次數要加一")
        self.assertTrue(after["last_used_at"],
                        "被引用過就要更新最近使用時間")

    def test_引用不存在的工具編號建單被退(self):
        """引用不存在的工具編號 → 建單時退件 `tool.unknown`。"""
        with self.assertRaises(ValueError) as ctx:
            self.coordinator.create_work(title="引用不存在的工具", requirement_id="R-001",
                                         content="接上不存在的工具",
                                         expected_outputs=[{"name": "out.txt"}],
                                         reused_tool_ids=[9999])
        self.assertIn("tool.unknown", str(ctx.exception),
                      "要退件 tool.unknown（實際：%s）" % ctx.exception)


class TestTemplateCandidates(ReusableToolsHarness):
    """8.8c：**同型三次抽樣板**。"""

    def test_同型結案三張生成抽樣板候選(self):
        self.assertIsNotNone(rule_pipeline, "rule_pipeline 還沒建立")
        code = self.seed_closed_works(3)
        rule_pipeline.template_candidates(self.conn, code)
        statements = [str(row["statement"] or "") for row in self.manual_candidates()]
        hit = [text for text in statements if "已做 3 次" in text]
        self.assertTrue(hit,
                        "同型結案 3 張要生抽樣板候選（列了：%s）" % "、".join(statements))
        self.assertIn("考慮抽樣板工單或復用工具", hit[0],
                      "陳述形狀要寫「考慮抽樣板工單或復用工具」（實際：%s）" % hit[0])
        for row in self.manual_candidates():
            self.assertEqual(row["source"], "manual")
            self.assertEqual(row["status"], "candidate")
        # **證據要引用工單編號清單**。
        blob = " ".join(str(row["evidence_refs"] or "") for row in self.manual_candidates())
        for index in range(3):
            self.assertIn("W-80%d" % (index + 1), blob,
                          "證據要引用同型工單的編號")

    def test_同型結案兩張不生成(self):
        """**兩張不抽**（3 張是寫死的門檻）。"""
        self.assertIsNotNone(rule_pipeline, "rule_pipeline 還沒建立")
        code = self.seed_closed_works(2)
        rule_pipeline.template_candidates(self.conn, code)
        for row in self.manual_candidates():
            self.assertNotIn("已做 2 次", str(row["statement"] or ""),
                             "兩張不夠抽樣板")

    def test_已有同名工具不生成(self):
        """登記表已有同名工具 → 不再抽樣板（已經有工具了）。"""
        self.assertIsNotNone(rule_pipeline, "rule_pipeline 還沒建立")
        code = self.seed_closed_works(3)
        # **兩種可能的「同名」寫法都種**（標題關鍵詞／分組鍵）——
        # 實作者用哪一種組法都不會被這張測試漏掉。
        self.insert_tool(name="PDF 裁切功能處理", source_work_id="W-801")
        self.insert_tool(name="feature|PDF 裁切功能處理", source_work_id="W-801")
        rule_pipeline.template_candidates(self.conn, code)
        for row in self.manual_candidates():
            self.assertNotIn("已做 3 次", str(row["statement"] or ""),
                             "登記表已有同名工具 → 不該再抽樣板")


class TestEvidenceAccelerationItems(ReusableToolsHarness):
    """**E22／E23**（加速量測）：固定種子資料逐項斷言；樣本小於 3 標樣本不足。"""

    def _item(self, code, project_code):
        pack = evidence_pack.build_evidence_pack(self.conn, project_code)
        for item in pack["items"]:
            if item.get("id") == code:
                return item
        self.fail("證據包沒有 %s" % code)

    def test_E22_固定種子資料逐項斷言(self):
        code = self.seed_duration_works(3)
        item = self._item("E22", code)
        self.assertEqual(item["id"], "E22")
        self.assertTrue(item["title"])
        self.assertTrue(item["definition"])
        self.assertTrue(item["approximate"],
                        "E22 是近似值（耗時用時間差近似）")
        groups = item["value"]
        self.assertEqual(len(groups), 1, "同一組應該只有一個 group")
        group = groups[0]
        self.assertEqual(group["works"], 3, "組內工單數要對")
        self.assertEqual(len(group["rounds"]), 1)
        round_row = group["rounds"][0]
        self.assertEqual(round_row["project_code"], code)
        self.assertEqual(round_row["works"], 3)
        self.assertEqual(round_row["measured"], 3, "三張都要量得到耗時")
        self.assertEqual(round_row["avg_duration"], 1800.0,
                         "派工到結案 30 分鐘＝1800 秒")

    def test_E22_樣本小於三標樣本不足(self):
        code = self.seed_duration_works(2)
        item = self._item("E22", code)
        self.assertIn("樣本不足", str(item["note"]),
                      "樣本小於 3 要標樣本不足（實際：%s）" % item["note"])

    def test_E23_固定種子資料逐項斷言(self):
        code = self.seed_duration_works(3)
        self.insert_tool(name=TOOL_NAME, verified=1, use_count=2)
        self.insert_tool(name="未驗證的工具", verified=0)
        with store.tx(self.conn):
            self.conn.execute(
                "UPDATE works SET reused_tool_ids = ? WHERE id = ?",
                ("[1]", "W-701"))
        item = self._item("E23", code)
        self.assertEqual(item["id"], "E23")
        value = item["value"]
        self.assertEqual(value["total"], 2, "登記工具數要對")
        self.assertEqual(value["verified"], 1, "已驗證工具數要對")
        self.assertEqual(value["referenced"], 1, "引用工具的工單數要對")
        self.assertAlmostEqual(value["hit_rate"], 1.0 / 3.0, places=6,
                               msg="復用命中率＝引用工單數÷本輪工單數")

    def test_E23_樣本小於三標樣本不足(self):
        code = self.seed_duration_works(2)
        item = self._item("E23", code)
        self.assertIn("樣本不足", str(item["note"]),
                      "樣本小於 3 要標樣本不足（實際：%s）" % item["note"])

    def test_E23_退場候選清單(self):
        """8.8a：**連續 3 輪 `use_count` 沒增加且建立超過 3 輪** → 進 E23 退場候選。"""
        for seq in range(1, 6):
            self.seed_round(seq, "PRJ-T%05d" % seq)
        code = "PRJ-T00005"
        with store.tx(self.conn):
            store.set_setting(self.conn, "project_code", code)
        self.insert_tool(name="沒人用的工具", verified=1, use_count=0,
                         source_work_id="W-001", project_code="PRJ-T00001",
                         created_at="2026-01-01T00:00:00")
        item = self._item("E23", code)
        blob = json.dumps(item, ensure_ascii=False, default=str)
        self.assertIn("沒人用的工具", blob,
                      "連續 3 輪沒人用又建立超過 3 輪的工具要進 E23 退場候選清單")


class TestReusableToolGapContract(unittest.TestCase):
    """**缺口代碼三件套**（§14.7 通用條款）：常數 ＋ 說明文字。

    8.8 新增兩個缺口代碼：`tool.unverified_claim`（宣稱已驗證但驗收沒全過）、
    `tool.unknown`（引用不存在的工具編號）。
    **照值找常數**（不猜常數名）——規格只寫死了代碼字串。
    """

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

    def test_工具相關的缺口代碼齊三件套(self):
        for code in ("tool.unverified_claim", "tool.unknown"):
            names = [name for name, value in vars(workflow).items()
                     if name.startswith("GAP_") and value == code]
            self.assertTrue(names, "要在 workflow.py 定義 %s 的常數" % code)
            self.assertIn(code, workflow.GAP_HINTS,
                          "要在 GAP_HINTS 加上 %s 的說明文字" % code)
            self.assertTrue((workflow.GAP_HINTS.get(code) or "").strip(),
                            "%s 的說明文字不能是空的" % code)


if __name__ == "__main__":
    unittest.main()
