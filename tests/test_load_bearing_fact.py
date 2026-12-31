"""**承重事實與確定性階梯**（2026-12-31 完整規劃 10.1）。

**這組測試守什麼**：高風險工單結案前要說清「它壓在哪一個事實上、
那個事實證明到什麼程度」。證明不到三級又不明說未證明 → 不准結案；
明說未證明的可以結案，但要進**待人類清單**掛著，**不准結案後就消失**。

**四組**（照規劃 10.1 末段的案例清單）：
1. **風險判定**——四類高風險怎麼判、標記怎麼取聯集、自報風險怎麼被忽略。
2. **守衛**——結案守衛逐條退件的代碼。
3. **待人清單**——第四類（未證明）掛在既有的 `pending_human` 段上。
4. **遷移**——舊資料庫開啟不炸、新欄位預設值正確。
"""
from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from fbf_engine import dashboard, mcp_server, store, workflow  # noqa: E402
from tests.test_fbf_engine import HANDOFF, Harness  # noqa: E402

#: **高風險的改動檔案**（跨兩個頂層目錄 → `cross_module`）。
HIGH_RISK_FILES = ["pkg_a/one.py", "pkg_b/two.py"]

#: **低風險的改動檔案**（單一頂層目錄 → 不標跨模組）。
LOW_RISK_FILES = ["pkg_a/one.py", "pkg_a/two.py"]


class TestRiskFlags(unittest.TestCase):
    """**10.1a：風險由引擎判定**（判定邏輯只准在 `compute_risk_flags` 一處）。"""

    def test_跨兩個頂層目錄標跨模組(self):
        flags = workflow.compute_risk_flags([], ["pkg_a/one.py", "pkg_b/two.py"])
        self.assertIn(workflow.RISK_CROSS_MODULE, flags)

    def test_單一目錄不標(self):
        flags = workflow.compute_risk_flags([], LOW_RISK_FILES)
        self.assertNotIn(workflow.RISK_CROSS_MODULE, flags)

    def test_根目錄檔案加目錄檔案標跨模組(self):
        """根目錄的檔案第一段記為 `.` → 與任一目錄並存即算跨。"""
        flags = workflow.compute_risk_flags([], ["top.py", "pkg_a/one.py"])
        self.assertIn(workflow.RISK_CROSS_MODULE, flags)

    def test_動_workflow_且符號含守衛函式標狀態機(self):
        flags = workflow.compute_risk_flags(
            [], ["fbf_engine/workflow.py"],
            {"fbf_engine/workflow.py": ["_guard_adjudicate"]})
        self.assertIn(workflow.RISK_STATE_MACHINE, flags)

    def test_動_workflow_未填符號保守標記(self):
        """**符號清單沒填 → 保守判定為命中**（寧可多標，不准漏標）。"""
        flags = workflow.compute_risk_flags([], ["fbf_engine/workflow.py"])
        self.assertIn(workflow.RISK_STATE_MACHINE, flags)

    def test_動_workflow_符號明示只改註解函式不標(self):
        flags = workflow.compute_risk_flags(
            [], ["fbf_engine/workflow.py"],
            {"fbf_engine/workflow.py": ["_format_note"]})
        self.assertNotIn(workflow.RISK_STATE_MACHINE, flags)

    def test_動_store_命中與不命中(self):
        hit = workflow.compute_risk_flags(
            [], ["fbf_engine/store.py"], {"fbf_engine/store.py": ["MIGRATIONS"]})
        self.assertIn(workflow.RISK_DATA_STRUCTURE, hit)
        miss = workflow.compute_risk_flags(
            [], ["fbf_engine/store.py"], {"fbf_engine/store.py": ["file_fingerprint"]})
        self.assertNotIn(workflow.RISK_DATA_STRUCTURE, miss)

    def test_動_mcp_server_命中與不命中(self):
        hit = workflow.compute_risk_flags(
            [], ["fbf_engine/mcp_server.py"],
            {"fbf_engine/mcp_server.py": ["_tool_status"]})
        self.assertIn(workflow.RISK_EXTERNAL_INTERFACE, hit)
        miss = workflow.compute_risk_flags(
            [], ["fbf_engine/mcp_server.py"],
            {"fbf_engine/mcp_server.py": ["_registry_projects"]})
        self.assertNotIn(workflow.RISK_EXTERNAL_INTERFACE, miss)

    def test_動_fbf_命中與不命中(self):
        hit = workflow.compute_risk_flags(
            [], ["fbf.py"], {"fbf.py": ["cmd_manual_resolve"]})
        self.assertIn(workflow.RISK_EXTERNAL_INTERFACE, hit)
        miss = workflow.compute_risk_flags([], ["fbf.py"], {"fbf.py": ["_out"]})
        self.assertNotIn(workflow.RISK_EXTERNAL_INTERFACE, miss)

    def test_預期產出與改動檔案合併計算(self):
        """**預期產出與實際改動檔案合併計算**跨模組。"""
        flags = workflow.compute_risk_flags([{"path": "pkg_a/out.txt"}],
                                           ["pkg_b/out.txt"])
        self.assertIn(workflow.RISK_CROSS_MODULE, flags)

    def test_判定邏輯只在一處(self):
        """**守衛與引擎都用同一份**——不另寫一份判準。"""
        self.assertEqual("cross_module", workflow.RISK_CROSS_MODULE)
        self.assertEqual("state_machine", workflow.RISK_STATE_MACHINE)
        self.assertEqual("data_structure", workflow.RISK_DATA_STRUCTURE)
        self.assertEqual("external_interface", workflow.RISK_EXTERNAL_INTERFACE)


class TestRiskFlagsOnWork(Harness):
    """**建單預判、交件實判、標記取聯集、自報風險被忽略**。"""

    def _two_top_dirs(self):
        """兩個不同頂層目錄的產物檔（讓建單預判就標到跨模組）。"""
        outputs = []
        for rel in ("out.txt", "pkg_a/out.txt", "pkg_b/out.txt"):
            full = os.path.join(self.tmp, rel)
            os.makedirs(os.path.dirname(full), exist_ok=True)
            with open(full, "w", encoding="utf-8") as fh:
                fh.write("x")
            size, digest = store.file_fingerprint(full)
            if rel != "out.txt":
                outputs.append({"path": rel, "size": size, "sha256": digest})
        return outputs

    def test_建單預判用預期產出算標記(self):
        work_id = self.coordinator.create_work(
            "跨模組", "R-001", "內容",
            [{"path": "pkg_a/out.txt"}, {"path": "pkg_b/out.txt"}])
        row = self.conn.execute("SELECT risk_flags FROM works WHERE id = ?",
                                (work_id,)).fetchone()
        flags = json.loads(row["risk_flags"] or "[]")
        self.assertIn(workflow.RISK_CROSS_MODULE, flags)

    def test_建單預判與交件實判取聯集(self):
        """**前次的標記不准被後一次洗掉**。"""
        outputs = self._two_top_dirs()
        work_id = self.coordinator.create_work(
            "跨模組", "R-001", "內容",
            [{"path": "pkg_a/out.txt"}, {"path": "pkg_b/out.txt"}])
        self.coordinator.tick()
        self.submit(workflow.DESIGN, self.design_payload(), "ses_thinker")
        self.submit(workflow.ACCEPTANCE_DESIGN, self.acceptance_payload(), "ses_planner")
        self.submit(workflow.BUILD, {
            "outputs": outputs, "done": ["做了"], "unfinished": [],
            "selfcheck": "跑過測試", "cases_ran": 3, "handoff": HANDOFF},
            "ses_worker")
        self.submit(workflow.VERIFY, self.verify_payload(), "ses_thinker")
        # 交件實判只標得到「改狀態機」——但建單預判的「跨模組」要留著。
        payload = {"action": "rework", "rework_reason": "做得不對",
                   "rework_type": workflow.REWORK_TYPE_BUILD,
                   "changed_files": ["fbf_engine/workflow.py"],
                   "changed_symbols": {"fbf_engine/workflow.py": ["_guard_adjudicate"]},
                   "handoff": HANDOFF}
        self.submit(workflow.ADJUDICATE, payload, "ses_planner", work_id=work_id)
        row = self.conn.execute("SELECT risk_flags FROM works WHERE id = ?",
                                (work_id,)).fetchone()
        flags = json.loads(row["risk_flags"] or "[]")
        self.assertIn(workflow.RISK_CROSS_MODULE, flags, "前次的標記被洗掉了")
        self.assertIn(workflow.RISK_STATE_MACHINE, flags, "這次的標記沒寫進去")

    def test_交件自報風險被忽略(self):
        """**自報風險等於讓被檢查的人決定要不要被檢查** → 一律以引擎計算為準。"""
        self.make_work()
        self.coordinator.tick()
        self.submit(workflow.DESIGN, self.design_payload(), "ses_thinker")
        self.submit(workflow.ACCEPTANCE_DESIGN, self.acceptance_payload(), "ses_planner")
        self.submit(workflow.BUILD, self.build_payload(), "ses_worker")
        self.submit(workflow.VERIFY, self.verify_payload(), "ses_thinker")
        payload = {"action": "close", "close_reason": "驗收已通過",
                   "risk_flags": [workflow.RISK_CROSS_MODULE],
                   "handoff": HANDOFF}
        _, report = self.submit(workflow.ADJUDICATE, payload, "ses_planner")
        self.assertTrue(report["applied"], report)
        row = self.conn.execute("SELECT risk_flags FROM works WHERE id = 'W-001'"
                                ).fetchone()
        flags = json.loads(row["risk_flags"] or "[]")
        self.assertNotIn(workflow.RISK_CROSS_MODULE, flags,
                         "交件者自報的風險被當成引擎判定")
        # **不退件，只在日誌記一筆**。
        journal = self.conn.execute(
            "SELECT detail FROM journal WHERE op = 'work.risk_ignored'"
            " AND target_id = 'W-001' ORDER BY seq DESC LIMIT 1").fetchone()
        self.assertIsNotNone(journal, "自報風險沒記日誌")


class ProofHarness(Harness):
    """共用輔助：把工單走到裁決棒，然後交結案件。"""

    def _to_adjudicate(self):
        self.make_work()
        self.coordinator.tick()
        self.submit(workflow.DESIGN, self.design_payload(), "ses_thinker")
        self.submit(workflow.ACCEPTANCE_DESIGN, self.acceptance_payload(), "ses_planner")
        self.submit(workflow.BUILD, self.build_payload(), "ses_worker")
        self.submit(workflow.VERIFY, self.verify_payload(), "ses_thinker")

    def _close(self, **over):
        payload = {"action": "close", "close_reason": "驗收已通過", "handoff": HANDOFF}
        payload.update(over)
        return self.submit(workflow.ADJUDICATE, payload, "ses_planner")

    def _gaps(self):
        row = self.conn.execute(
            "SELECT gaps FROM submissions ORDER BY id DESC LIMIT 1").fetchone()
        return json.loads(row["gaps"] or "[]")

    def _row(self, work_id="W-001"):
        return self.conn.execute("SELECT * FROM works WHERE id = ?",
                                 (work_id,)).fetchone()


class TestCloseGuards(ProofHarness):
    """**10.1b：結案守衛**（逐條退件，代碼寫死）。"""

    def test_高風險缺承重事實被退(self):
        self._to_adjudicate()
        _, report = self._close(changed_files=HIGH_RISK_FILES)
        self.assertTrue(report["rejected"], report)
        self.assertIn(workflow.GAP_WORK_LOAD_BEARING_FACT_MISSING, self._gaps())

    def test_高風險證明二級未標未證明被退(self):
        self._to_adjudicate()
        _, report = self._close(changed_files=HIGH_RISK_FILES,
                                load_bearing_fact="舊資料的欄位永遠非空",
                                proof_level=2,
                                proof_evidence=[{"kind": "file_line",
                                                 "ref": "fbf_engine/store.py:1"}])
        self.assertTrue(report["rejected"], report)
        gaps = self._gaps()
        self.assertIn(workflow.GAP_WORK_PROOF_LEVEL_LOW, gaps)
        self.assertNotIn(workflow.GAP_WORK_LOAD_BEARING_FACT_MISSING, gaps)

    def test_高風險證明三級附測試依據通過(self):
        self._to_adjudicate()
        _, report = self._close(changed_files=HIGH_RISK_FILES,
                                load_bearing_fact="舊資料的欄位永遠非空",
                                proof_level=3,
                                proof_evidence=[{"kind": "test_run",
                                                 "ref": "python3.10 -m pytest tests/ -q"}])
        self.assertTrue(report["applied"], report)
        self.assertEqual(workflow.CLOSED, self.state())

    def test_高風險證明二級標未證明附理由通過且進待人清單(self):
        self._to_adjudicate()
        _, report = self._close(changed_files=HIGH_RISK_FILES,
                                load_bearing_fact="舊資料的欄位永遠非空",
                                proof_level=2,
                                proof_evidence=[{"kind": "file_line",
                                                 "ref": "fbf_engine/store.py:1"}],
                                unproven=True,
                                unproven_reason="還沒有真實信箱，等使用者給帳號")
        self.assertTrue(report["applied"], report)
        self.assertEqual(workflow.CLOSED, self.state())
        row = self._row()
        self.assertEqual(1, int(row["unproven"]))
        items = workflow.pending_human_items(self.conn)["unproven"]
        self.assertEqual(["W-001"], [item["work_id"] for item in items])
        self.assertIn("等使用者給帳號", items[0]["unproven_reason"])

    def test_證明二級無依據被退(self):
        self._to_adjudicate()
        _, report = self._close(changed_files=HIGH_RISK_FILES,
                                load_bearing_fact="舊資料的欄位永遠非空",
                                proof_level=2, proof_evidence=[])
        self.assertTrue(report["rejected"], report)
        self.assertIn(workflow.GAP_WORK_PROOF_EVIDENCE_MISSING, self._gaps())

    def test_三級只附行號無測試紀錄被退(self):
        """**種類對不上等級** → 同一個代碼。"""
        self._to_adjudicate()
        _, report = self._close(changed_files=HIGH_RISK_FILES,
                                load_bearing_fact="舊資料的欄位永遠非空",
                                proof_level=3,
                                proof_evidence=[{"kind": "file_line",
                                                 "ref": "fbf_engine/store.py:1"}])
        self.assertTrue(report["rejected"], report)
        self.assertIn(workflow.GAP_WORK_PROOF_EVIDENCE_MISSING, self._gaps())

    def test_填五級被退(self):
        """**五級只能由人標記**（代理填一律退件）。"""
        self._to_adjudicate()
        _, report = self._close(changed_files=HIGH_RISK_FILES,
                                load_bearing_fact="舊資料的欄位永遠非空",
                                proof_level=5,
                                proof_evidence=[{"kind": "human", "ref": "人確認"}])
        self.assertTrue(report["rejected"], report)
        self.assertIn(workflow.GAP_WORK_PROOF_LEVEL_INVALID, self._gaps())

    def test_低風險缺承重事實通過(self):
        """**低風險不受前兩條守衛擋**。"""
        self._to_adjudicate()
        _, report = self._close(changed_files=LOW_RISK_FILES)
        self.assertTrue(report["applied"], report)
        self.assertEqual(workflow.CLOSED, self.state())

    def test_低風險填證明等級無依據被退(self):
        """**填了等級就要附依據**（不准填好看的數字）。"""
        self._to_adjudicate()
        _, report = self._close(changed_files=LOW_RISK_FILES, proof_level=2,
                                proof_evidence=[])
        self.assertTrue(report["rejected"], report)
        self.assertIn(workflow.GAP_WORK_PROOF_EVIDENCE_MISSING, self._gaps())

    def test_缺口代碼都有說明(self):
        """**缺口代碼三件套**（常數 ＋ 說明 ＋ 觸發處）。"""
        for code in (workflow.GAP_WORK_LOAD_BEARING_FACT_MISSING,
                     workflow.GAP_WORK_PROOF_LEVEL_LOW,
                     workflow.GAP_WORK_PROOF_EVIDENCE_MISSING,
                     workflow.GAP_WORK_PROOF_LEVEL_INVALID):
            self.assertIn(code, workflow.GAP_HINTS, code)
            self.assertTrue(workflow.GAP_HINTS[code].strip(), code)


class TestPendingHumanList(ProofHarness):
    """**10.1c：未證明進待人類清單**（第四類，掛在既有的 `pending_human` 段上）。"""

    def _close_unproven(self):
        self._to_adjudicate()
        self._close(changed_files=HIGH_RISK_FILES,
                    load_bearing_fact="舊資料的欄位永遠非空",
                    proof_level=2,
                    proof_evidence=[{"kind": "file_line",
                                     "ref": "fbf_engine/store.py:1"}],
                    unproven=True,
                    unproven_reason="還沒有真實信箱，等使用者給帳號")

    def test_狀態查詢含第四類且欄位齊全(self):
        self._close_unproven()
        server = mcp_server.MCPServer.__new__(mcp_server.MCPServer)
        result = server._tool_status(self.coordinator, "ses_planner", {})
        data = result.get("data") or result
        items = data["pending_human"]["unproven"]
        self.assertEqual(1, len(items))
        item = items[0]
        for field in ("work_id", "load_bearing_fact", "proof_level",
                      "unproven_reason", "closed_at"):
            self.assertIn(field, item, field)
        self.assertEqual("W-001", item["work_id"])
        self.assertEqual("舊資料的欄位永遠非空", item["load_bearing_fact"])
        self.assertEqual(2, item["proof_level"])
        self.assertIn("等使用者給帳號", item["unproven_reason"])
        self.assertTrue(item["closed_at"])

    def test_數量零時第四類為空清單(self):
        """**沒有也要看得見「沒有」**（欄位存在、值是空清單）。"""
        items = workflow.pending_human_items(self.conn)
        self.assertIn("unproven", items)
        self.assertEqual(items["unproven"], [])

    def test_人指令解除後清單消失(self):
        """**解除只能走人的指令**（`fbf.py work confirm-proof`）。"""
        import argparse
        import contextlib
        import io

        import fbf

        self._close_unproven()
        args = argparse.Namespace(project=self.tmp, id="W-001",
                                  method="人親手驗過真實信箱", reason="確認承重事實")
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = fbf.cmd_work_confirm_proof(args)
        self.assertEqual(0, code, out.getvalue())
        # 清單裡不再有它
        self.assertEqual([], workflow.pending_human_items(self.conn)["unproven"])
        row = self._row()
        self.assertEqual(0, int(row["unproven"]))
        self.assertEqual(5, int(row["proof_level"]))
        evidence = json.loads(row["proof_evidence"] or "[]")
        self.assertEqual("human", evidence[-1]["kind"])
        # 日誌有紀錄（含確認方式）
        journal = self.conn.execute(
            "SELECT detail FROM journal WHERE op = ? AND target_id = ?"
            " ORDER BY seq DESC LIMIT 1",
            (workflow.JOURNAL_UNPROVEN_RESOLVED, "W-001")).fetchone()
        self.assertIsNotNone(journal, "人指令沒記日誌")
        detail = json.loads(journal["detail"])
        self.assertIn("人親手驗過真實信箱", detail["method"])

    def test_看板資料含第四類(self):
        self._close_unproven()
        state = dashboard.collect_state(self.conn)
        items = state["pending_human"]["unproven"]
        self.assertEqual(1, len(items))
        self.assertEqual("W-001", items[0]["work_id"])

    def test_解除前待人清單不消失(self):
        """**不准結案後就消失**——掛著等人確認。"""
        self._close_unproven()
        items = workflow.pending_human_items(self.conn)["unproven"]
        self.assertEqual(["W-001"], [item["work_id"] for item in items])


class TestMigration(unittest.TestCase):
    """**遷移**：舊資料庫開啟不炸、新欄位預設值正確。"""

    def test_舊資料庫開啟不炸且新欄位預設值正確(self):
        old = tempfile.mkdtemp(prefix="fbf-lbf-old-")
        self.addCleanup(shutil.rmtree, old, ignore_errors=True)
        old_conn = store.connect(old)
        old_conn.executescript(store.SCHEMA)
        old_conn.execute(
            "INSERT INTO requirements(id,text,success_criterion,created_at)"
            " VALUES('R-1','舊','做出來',?)", (store.now(),))
        old_conn.execute(
            "INSERT INTO works(id,title,requirement_id,state,created_at,updated_at)"
            " VALUES('W-1','舊','R-1','closed',?,?)",
            (store.now(), store.now()))
        old_conn.commit()
        old_conn.close()

        fresh = store.connect(old)
        self.addCleanup(fresh.close)
        store.init_db(fresh)
        row = fresh.execute(
            "SELECT load_bearing_fact, proof_level, proof_evidence, unproven,"
            " risk_flags FROM works WHERE id = 'W-1'").fetchone()
        self.assertIsNotNone(row, "舊資料庫開不起來")
        self.assertIsNone(row["load_bearing_fact"])
        self.assertIsNone(row["proof_level"])
        self.assertEqual("[]", row["proof_evidence"])
        self.assertEqual(0, int(row["unproven"]))
        self.assertEqual("[]", row["risk_flags"])

    def test_新工單預設值正確(self):
        """**新欄位有預設值**（舊工單不受新規則回頭清算）。"""
        import sqlite3

        conn = sqlite3.connect(":memory:")
        conn.row_factory = sqlite3.Row
        self.addCleanup(conn.close)
        store.init_db(conn)
        with store.tx(conn):
            conn.execute(
                "INSERT INTO requirements(id,text,success_criterion,confirmed_at,created_at)"
                " VALUES('R-1','舊','做出來',?,?)", (store.now(), store.now()))
            conn.execute(
                "INSERT INTO works(id,title,requirement_id,state,created_at,updated_at)"
                " VALUES('W-1','舊','R-1','backlog',?,?)",
                (store.now(), store.now()))
        row = conn.execute(
            "SELECT load_bearing_fact, proof_level, proof_evidence, unproven,"
            " risk_flags FROM works WHERE id = 'W-1'").fetchone()
        self.assertIsNone(row["load_bearing_fact"])
        self.assertIsNone(row["proof_level"])
        self.assertEqual("[]", row["proof_evidence"])
        self.assertEqual(0, int(row["unproven"]))
        self.assertEqual("[]", row["risk_flags"])


if __name__ == "__main__":
    unittest.main()
