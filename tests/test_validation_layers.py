"""**驗證邊界切三層**——層級是需求的一部分，不在切單時自決（2026-12-02 DEC-022）。

**為什麼要有這個機制**（live 實測，`PRJ-8BW3EJ`）：
W-010（3D 送件）的驗收條款寫「history 122.inputs.image 逐字一致」
——那是**鏈路層**的措辭（上游真的收件、下游真的執行），
但因為「不打 API 省時」用 mock 取證 → 實際只驗到「比對邏輯存在」；
而**鏈路層沒有任何工單負責** → 整單 8.5 小時、上線即壞。
**症狀是「驗收 PASS 但上線即壞」的責任真空。**

**使用者裁決（12-02）**：GRILL 訪談時把驗證邊界切三層問清楚
（邏輯／鏈路／產出），每層寫進 `success_criterion`；
拆單時逐條核對層級，**不明確就回頭 GRILL，不自己猜**。

**這份檔守的是「能限死就限死」**：
層級不是提示詞裡的一句提醒，而是**結構化欄位 ＋ 程式硬 gate**——
1. 需求草稿**必須**宣告層級；條款含鏈路字樣卻只宣告邏輯層 → **擋**。
2. 建工單**必須**宣告本單驗哪幾層，且不得超出需求宣告的層 → **擋**。
3. 需求宣告但本單不驗的層，**必須**指明歸屬哪張單 → **擋**（責任真空）。
4. 拆單結束前，需求宣告的每一層都要**真的有工單負責** → **擋**。
5. 每條 check **必須**標層級；鏈路層**不得**用 mock 取證 → **擋**。
6. **舊需求（升版前確認的）沒有層級 → 不擋**——升版不能擋掉既有流程。
"""
from __future__ import annotations

import json
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from fbf_engine import mcp_server, store, workflow  # noqa: E402
from tests.test_mcp_server import MCPHarness, PLANNER  # noqa: E402


class TestRequirementLayers(MCPHarness):
    """GRILL 階段：需求必須宣告驗證層級，且措辭不能跟宣告打架。"""

    def setUp(self):
        super().setUp()
        self.register(PLANNER, "PLANNER", "P1")

    def _draft(self, criterion="產物存在且雜湊相符", layers=None):
        args = {"text": "做出可驗收的產物", "criterion": criterion,
                # 事前驗尸是另一條規則（DEC-031）→ 這裡只測層級，先給合法的。
                "premortem": [
                    {"cause": "死因一", "mitigation": "對策一"},
                    {"cause": "死因二", "mitigation": "對策二"},
                    {"cause": "死因三", "mitigation": "對策三"},
                ]}
        if layers is not None:
            args["validation_layers"] = layers
        return self.call("fbflow_requirement_draft", args)

    def test_layers_are_required(self):
        """**沒宣告層級 → 擋**——層級是需求的一部分，不是可選附註。"""
        result = self._draft(layers=None)
        self.assertFalse(result["ok"], "沒宣告驗證層級的需求不該被接受")
        self.assertEqual(result["code"], mcp_server.CODE_INPUT_INVALID)
        self.assertIn("層級", result["message"])

    def test_empty_layers_are_rejected(self):
        """**空清單等於沒宣告** → 擋。"""
        result = self._draft(layers=[])
        self.assertFalse(result["ok"])
        self.assertEqual(result["code"], mcp_server.CODE_INPUT_INVALID)

    def test_illegal_layer_is_rejected(self):
        """**非法值 → 擋**，並說清楚只有哪三層。"""
        result = self._draft(layers=["bogus"])
        self.assertFalse(result["ok"])
        self.assertIn("logic", result["message"])
        self.assertIn("chain", result["message"])

    def test_chain_wording_requires_chain_layer(self):
        """**這是 W-010 的裂縫**：條款是鏈路層卻只宣告邏輯層 → 擋。

        含「history 真的回 X」字樣的條款**一定**是鏈路層
        （上游真的收件、下游真的執行）→ 只宣告邏輯層等於宣告「沒人負責」。
        """
        result = self._draft(
            criterion="history 122.inputs.image 逐字一致", layers=["logic"])
        self.assertFalse(result["ok"], "鏈路字樣卻只宣告邏輯層 → 必須擋")
        self.assertIn("chain", result["message"])

    def test_chain_wording_with_chain_layer_passes(self):
        """宣告了 chain 就放行——層級寫對就該過。"""
        result = self._draft(
            criterion="history 122.inputs.image 逐字一致", layers=["logic", "chain"])
        self.assertTrue(result["ok"], result)
        row = self.conn.execute(
            "SELECT validation_layers FROM requirements WHERE id=?",
            (result["data"]["requirement"]["id"],)).fetchone()
        self.assertEqual(json.loads(row["validation_layers"]), ["logic", "chain"])

    def test_layers_are_frozen_after_confirmation(self):
        """**已確認需求的層級不可改**——紅線：層級屬於需求，不在切單時自決。"""
        result = self._draft(criterion="產物存在", layers=["logic"])
        self.assertTrue(result["ok"], result)
        req_id = result["data"]["requirement"]["id"]
        with store.tx(self.conn):
            self.conn.execute(
                "UPDATE requirements SET confirmed_at=? WHERE id=?",
                (store.now(), req_id))
        again = self.call("fbflow_requirement_draft", {
            "text": "做出可驗收的產物", "criterion": "改成別的",
            "validation_layers": ["chain"],
            "premortem": [
                {"cause": "死因一", "mitigation": "對策一"},
                {"cause": "死因二", "mitigation": "對策二"},
                {"cause": "死因三", "mitigation": "對策三"},
            ],
            "requirement_id": req_id, "expected_version": 1})
        self.assertFalse(again["ok"], "已確認需求的層級不可改")
        row = self.conn.execute(
            "SELECT validation_layers FROM requirements WHERE id=?", (req_id,)).fetchone()
        self.assertEqual(json.loads(row["validation_layers"]), ["logic"],
                         "層級必須維持確認時那一版")


class TestWorkLayers(MCPHarness):
    """拆單階段：每張單要宣告驗哪幾層，其餘層要有歸屬。"""

    def setUp(self):
        super().setUp()
        self.register(PLANNER, "PLANNER", "P1")

    def _seed_layered_requirement(self, layers=("logic", "chain")):
        """**改寫 harness 已經 seed 的 R-001**（它本來沒有層級）。"""
        with store.tx(self.conn):
            self.conn.execute(
                "UPDATE requirements SET validation_layers=? WHERE id='R-001'",
                (json.dumps(list(layers)),))

    def _create(self, layers=None, ownership=None):
        args = {"title": "測試工單", "requirement_id": "R-001", "content": "做"}
        if layers is not None:
            args["validation_layers"] = layers
        if ownership is not None:
            args["layer_ownership"] = ownership
        return self.call("fbflow_work_create", args)

    def test_work_layers_are_required(self):
        """**建單沒宣告層級 → 擋**。"""
        self._seed_layered_requirement()
        result = self._create(layers=None)
        self.assertFalse(result["ok"])
        self.assertIn("層級", result["message"])

    def test_work_cannot_verify_more_than_requirement_declares(self):
        """**不能驗需求沒宣告的層**——那是切單時自創需求。"""
        self._seed_layered_requirement(layers=("logic",))
        result = self._create(layers=["logic", "chain"])
        self.assertFalse(result["ok"], "超出需求宣告的層 → 必須擋")
        self.assertIn("chain", result["message"])

    def test_uncovered_layer_is_rejected(self):
        """**沒有歸屬的層 → 擋**（責任真空）。

        需求宣告 logic＋chain，這張單只驗 logic，
        chain 沒有指明歸屬哪張單 → 沒有人負責鏈路 → 擋。
        """
        self._seed_layered_requirement(layers=("logic", "chain"))
        result = self._create(layers=["logic"])
        self.assertFalse(result["ok"], "chain 層沒有歸屬方 → 必須擋")
        self.assertIn("chain", result["message"])
        self.assertIn("歸屬", result["message"])

    def test_ownership_makes_it_valid(self):
        """**指明歸屬就放行**——這是正常流程。"""
        self._seed_layered_requirement(layers=("logic", "chain"))
        result = self._create(layers=["logic"], ownership={"chain": "W-009"})
        self.assertTrue(result["ok"], result)
        row = self.conn.execute(
            "SELECT validation_layers, layer_ownership FROM works WHERE id=?",
            (result["data"]["work_id"],)).fetchone()
        self.assertEqual(json.loads(row["validation_layers"]), ["logic"])
        self.assertEqual(json.loads(row["layer_ownership"]), {"chain": "W-009"})

    def test_ownership_cannot_point_at_undeclared_layer(self):
        """**歸屬只能指需求宣告過的層**——不能亂指。"""
        self._seed_layered_requirement(layers=("logic",))
        result = self._create(layers=["logic"], ownership={"output": "W-009"})
        self.assertFalse(result["ok"], "歸屬到需求沒宣告的層 → 必須擋")

    def test_legacy_requirement_is_not_blocked(self):
        """**舊需求（升版前確認的，沒有層級）不被擋**——升版不能擋掉既有流程。"""
        # harness 的 R-001 就是這種：確認了，但沒有宣告層級。
        row = self.conn.execute(
            "SELECT validation_layers FROM requirements WHERE id='R-001'").fetchone()
        self.assertEqual(json.loads(row["validation_layers"]), [])
        result = self._create(layers=None)
        self.assertTrue(result["ok"], "舊需求沒有層級 → 不該被新 gate 擋")
        row = self.conn.execute(
            "SELECT validation_layers FROM works WHERE id=?",
            (result["data"]["work_id"],)).fetchone()
        self.assertEqual(json.loads(row["validation_layers"]), [])


class TestLayerCoverage(MCPHarness):
    """拆單結束前：需求宣告的每一層都要**真的有工單負責**。"""

    def setUp(self):
        super().setUp()
        self.register(PLANNER, "PLANNER", "P1")

    def _seed_layered_requirement(self, layers=("logic", "chain")):
        """**改寫 harness 已經 seed 的 R-001**（它本來沒有層級）。"""
        with store.tx(self.conn):
            self.conn.execute(
                "UPDATE requirements SET validation_layers=? WHERE id='R-001'",
                (json.dumps(list(layers)),))

    def _decompose_task(self):
        with store.tx(self.conn):
            task_id = store.next_id(self.conn, "tasks", "T", 6)
            self.conn.execute(
                "INSERT INTO tasks(id, work_id, issue_id, milestone_id, stage,"
                " assigned_session, assigned_role, status, created_at, updated_at)"
                " VALUES (?,NULL,NULL,NULL,?,?,'PLANNER','open',?,?)",
                (task_id, workflow.STAGE_DECOMPOSE, PLANNER, store.now(), store.now()))
        return task_id

    def test_uncovered_layer_blocks_decompose(self):
        """**鏈路層沒有任何工單負責 → 拆單不算完成**。"""
        self._seed_layered_requirement(layers=("logic", "chain"))
        self.call("fbflow_work_create", {
            "title": "只做邏輯層", "requirement_id": "R-001", "content": "做",
            "validation_layers": ["logic"], "layer_ownership": {"chain": "W-404"}})
        task_id = self._decompose_task()
        result = self.call("fbflow_decompose_complete", {"task_id": task_id})
        self.assertFalse(result["ok"], "歸屬指向不存在的工單 → 拆單不能放行")
        self.assertIn("W-404", result["message"])

    def test_ownership_must_point_at_a_work_that_verifies_that_layer(self):
        """**歸屬指向的工單必須真的有驗那一層**——指了不算。"""
        self._seed_layered_requirement(layers=("logic", "chain"))
        first = self.call("fbflow_work_create", {
            "title": "邏輯層", "requirement_id": "R-001", "content": "做",
            "validation_layers": ["logic"], "layer_ownership": {"chain": "W-002"}})
        self.assertTrue(first["ok"], first)
        task_id = self._decompose_task()
        result = self.call("fbflow_decompose_complete", {"task_id": task_id})
        self.assertFalse(result["ok"], "W-002 沒有宣告驗 chain 層 → 歸屬不成立")
        self.assertIn("chain", result["message"])

    def test_full_coverage_passes(self):
        """**每一層都有歸屬 → 放行**。"""
        self._seed_layered_requirement(layers=("logic", "chain"))
        first = self.call("fbflow_work_create", {
            "title": "邏輯層", "requirement_id": "R-001", "content": "做",
            "validation_layers": ["logic"], "layer_ownership": {"chain": "W-002"}})
        self.assertTrue(first["ok"], first)
        second = self.call("fbflow_work_create", {
            "title": "鏈路層", "requirement_id": "R-001", "content": "做",
            "validation_layers": ["chain"]})
        self.assertTrue(second["ok"], second)
        task_id = self._decompose_task()
        result = self.call("fbflow_decompose_complete", {"task_id": task_id})
        self.assertTrue(result["ok"], result)

    def test_ownership_cannot_borrow_another_requirements_work(self):
        self._seed_layered_requirement(layers=("logic", "chain"))
        with store.tx(self.conn):
            self.conn.execute(
                "INSERT INTO requirements(id,text,success_criterion,confirmed_at,"
                " validation_layers,created_at) VALUES('R-002','別的需求','chain',?,"
                " '[]',?)", (store.now(), store.now()))
            self.conn.execute(
                "UPDATE requirements SET validation_layers='[\"chain\"]' WHERE id='R-002'")
        other = self.call("fbflow_work_create", {
            "title": "其他需求的鏈路單", "requirement_id": "R-002", "content": "做",
            "validation_layers": ["chain"]})
        self.assertTrue(other["ok"], other)
        own = self.call("fbflow_work_create", {
            "title": "本需求只做邏輯", "requirement_id": "R-001", "content": "做",
            "validation_layers": ["logic"],
            "layer_ownership": {"chain": other["data"]["work_id"]}})
        self.assertTrue(own["ok"], own)
        result = self.call("fbflow_decompose_complete", {
            "task_id": self._decompose_task()})
        self.assertFalse(result["ok"])
        self.assertIn("同一需求", result["message"])

    def test_ownership_cannot_point_at_a_superseded_work(self):
        self._seed_layered_requirement(layers=("logic", "chain"))
        own = self.call("fbflow_work_create", {
            "title": "邏輯層", "requirement_id": "R-001", "content": "做",
            "validation_layers": ["logic"], "layer_ownership": {"chain": "W-002"}})
        self.assertTrue(own["ok"], own)
        owner = self.call("fbflow_work_create", {
            "title": "鏈路層", "requirement_id": "R-001", "content": "做",
            "validation_layers": ["chain"]})
        self.assertTrue(owner["ok"], owner)
        with store.tx(self.conn):
            self.conn.execute("UPDATE works SET superseded_by=? WHERE id=?",
                              (json.dumps([own["data"]["work_id"]]), owner["data"]["work_id"]))
        result = self.call("fbflow_decompose_complete", {
            "task_id": self._decompose_task()})
        self.assertFalse(result["ok"])
        self.assertIn("已被取代", result["message"])


class TestCheckLayerGuard(unittest.TestCase):
    """驗收方式設計：每條 check 要標層級，鏈路層不得用 mock 取證。"""

    def test_every_cause_has_an_explanation(self):
        """**每種層級問題都要說清楚**——回報要能直接照著改。"""
        problem = workflow.check_layer_problem("", ["chain"], "真打")
        self.assertIsNotNone(problem)
        self.assertEqual(problem[0], workflow.GAP_CHECK_LAYER_MISSING)
        self.assertIn("層級", problem[1])

    def test_chain_layer_with_mock_is_rejected(self):
        """**這是 W-010 的裂縫**：鏈路層用 mock 取證 → 擋。

        mock 只能驗「比對程式碼存在」，驗不了鏈路。
        """
        problem = workflow.check_layer_problem(
            "chain", ["chain"], "用 mock 比對 history 欄位")
        self.assertIsNotNone(problem)
        self.assertEqual(problem[0], workflow.GAP_CHECK_CHAIN_MOCKED)

    def test_chain_layer_with_real_call_is_fine(self):
        """鏈路層真打 → 沒問題。"""
        self.assertIsNone(workflow.check_layer_problem(
            "chain", ["chain"], "真打 API 後查 history 有這筆"))

    def test_layer_outside_work_declaration_is_rejected(self):
        """**驗了不歸屬的層 → 擋**。"""
        problem = workflow.check_layer_problem("output", ["chain"], "人工看圖")
        self.assertIsNotNone(problem)
        self.assertEqual(problem[0], workflow.GAP_CHECK_LAYER_NOT_IN_WORK)

    def test_illegal_layer_value_is_rejected(self):
        problem = workflow.check_layer_problem("bogus", ["logic"], "跑測試")
        self.assertIsNotNone(problem)
        self.assertEqual(problem[0], workflow.GAP_LAYER_INVALID)

    def test_mock_markers_are_recognised(self):
        """**mock 的各種說法都要認得出來**——不能只擋一個字。"""
        for method in ("用 mock 驗", "monkeypatch 掉", "fake 回應",
                       "stub 掉上游", "改寫回傳值"):
            problem = workflow.check_layer_problem("chain", ["chain"], method)
            self.assertIsNotNone(problem, method)
            self.assertEqual(problem[0], workflow.GAP_CHECK_CHAIN_MOCKED, method)


class TestSpecAndCodeAgree(unittest.TestCase):
    """**spec 與程式必須一致**（規則只有一份定義，不一致就是 bug）。"""

    def _spec(self):
        path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                            "spec", "FBF ENGINE工作流.md")
        with open(path, encoding="utf-8") as handle:
            return handle.read()

    def test_spec_declares_the_three_layers(self):
        spec = self._spec()
        self.assertIn("GRILL 時必須把驗證邊界切三層問清楚", spec)
        for layer in ("邏輯", "鏈路", "產出"):
            self.assertIn(layer, spec)

    def test_spec_says_layers_belong_to_requirements(self):
        """**spec 明說「層級是需求的一部分」**——這是程式 gate 的依據。"""
        spec = self._spec()
        self.assertIn("層級是需求的一部分", spec)

    def test_spec_says_ask_again_instead_of_guessing(self):
        """**spec 明說「不要自己猜」**——拆單時層級不明就回頭 GRILL。"""
        spec = self._spec()
        self.assertIn("不要自己猜", spec)

    def test_code_and_spec_agree_on_layers(self):
        """**程式與 spec 用同一組層級**——不一致就是 bug。

        spec 用中文層名、程式用英文字 → 兩邊要對得上。
        """
        self.assertEqual(workflow.VALIDATION_LAYERS, ("logic", "chain", "output"))
        spec = self._spec()
        for layer in workflow.VALIDATION_LAYERS:
            label = workflow.LAYER_LABELS[layer]
            self.assertIn("**%s**" % label, spec,
                          "spec 與程式對層級的說法不一致：%s（%s）" % (label, layer))


if __name__ == "__main__":
    unittest.main()
