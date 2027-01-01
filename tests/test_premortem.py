"""**事前驗尸（Pre-mortem）**——需求沒被倒推過死因，就不該被確認（2026-12-12 DEC-031）。

**使用者裁決（12-12）**：專案啟動、PLANNER 在 GRILL ME 問人類問題、釐清做法時，
先**毫不留情地倒推最致命的 3 個死因**，再跟人類討論出解決這些死因的方法。

**為什麼要程式擋（不靠提示詞概率）**：
專案既有做法（DEC-022 驗證層級）已經證明——只寫在提示詞裡的規則，
模型會跳過。所以這裡走同一條路：**結構化欄位 ＋ 硬 gate**。
1. 需求草稿**必須**帶 3 筆死因與對策 → 寫不滿就**擋**。
2. 需求**確認**時，正本裡必須真的有 3 筆死因與對策 → 否則**擋**。
3. **已確認的舊需求不受影響**——升版不能擋掉既有流程。

**數量固定 3**（使用者指定）：多於三個會失焦，少於三個就不是「毫不留情地倒推」。
"""
from __future__ import annotations

import json
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from fbf_engine import mcp_server, prompts, store, workflow  # noqa: E402
from tests.test_mcp_server import MCPHarness, PLANNER  # noqa: E402

#: 合法的事前驗尸：三個死因，每個都有對策。
GOOD = [
    {"cause": "輸入資料根本不存在", "mitigation": "先做資料落地再做本需求"},
    {"cause": "沒有人會用這個流程", "mitigation": "先找一個真實用例走一次"},
    {"cause": "做完也驗不出來", "mitigation": "補一個可重跑的驗收腳本"},
]
#: 合法訪談紀錄（2026-12-29 DEC-062）。
#:
#: 需求**沒有訪談紀錄就不能被確認** → 這個檔守的是「事前驗尸」那條 gate，
#: 所以它給的草稿要**先有訪談紀錄**，否則會被訪談那條 gate 先擋下來
#: （守的行為不變，只是把前置條件補齊）。
GOOD_INTERVIEW = {
    "needs_map": False,
    "covers": ["R-777"],
    "rounds": [{
        "questions": [{"id": "Q1", "kind": "decision", "question_kind": "preference",
                       "question": "這個需求要驗到哪一層？", "blocked_by": [],
                       "recommendation": "邏輯層", "answer": "邏輯層就好"}],
        "open": [], "assumptions": [],
    }],
}


class TestPremortemRules(unittest.TestCase):
    """**規則層**：數量、死因、對策。"""

    def test_three_causes_are_required(self):
        self.assertEqual(workflow.PREMORTEM_CAUSES, 3,
                         "事前驗尸的死因數量是使用者指定的：三個")

    def test_no_premortem_is_a_problem(self):
        self.assertIsNotNone(workflow.premortem_problem(None))
        self.assertIsNotNone(workflow.premortem_problem([]))

    def test_two_causes_are_not_enough(self):
        """**少於三個不是倒推**——擋。"""
        problem = workflow.premortem_problem(GOOD[:2])
        self.assertIsNotNone(problem)
        self.assertIn("3", problem)

    def test_four_causes_are_too_many(self):
        """**多於三個會失焦**——擋。"""
        problem = workflow.premortem_problem(GOOD + [
            {"cause": "死因四", "mitigation": "對策四"}])
        self.assertIsNotNone(problem)

    def test_a_cause_without_mitigation_is_rejected(self):
        """**有死因沒對策等於沒倒推**——擋。"""
        broken = [dict(item) for item in GOOD]
        broken[1]["mitigation"] = ""
        problem = workflow.premortem_problem(broken)
        self.assertIsNotNone(problem)
        self.assertIn("對策", problem)

    def test_a_blank_cause_is_rejected(self):
        broken = [dict(item) for item in GOOD]
        broken[0]["cause"] = "  "
        self.assertIsNotNone(workflow.premortem_problem(broken))

    def test_three_good_causes_pass(self):
        self.assertIsNone(workflow.premortem_problem(GOOD))

    def test_the_same_thing_can_be_written_two_ways(self):
        """**人機共用同一種講法**：`死因=對策`。"""
        items = workflow.normalize_premortem(["死因一=對策一", "死因二=對策二", "死因三=對策三"])
        self.assertEqual(len(items), 3)
        self.assertEqual(items[0]["cause"], "死因一")
        self.assertEqual(items[0]["mitigation"], "對策一")
        self.assertIsNone(workflow.premortem_problem(
            ["死因一=對策一", "死因二=對策二", "死因三=對策三"]))

    def test_broken_stored_json_is_a_problem(self):
        """**欄位壞掉就當沒做**——不能靠壞掉的資料繞過 gate。"""
        self.assertIsNotNone(workflow.premortem_stored_problem("{不是 JSON"))
        self.assertIsNone(workflow.premortem_stored_problem(
            json.dumps(GOOD, ensure_ascii=False)))


class TestPremortemInDraft(MCPHarness):
    """**草稿層**：沒倒推過死因 → 草稿存不進去。"""

    def setUp(self):
        super().setUp()
        self.register(PLANNER, "PLANNER", "P1")

    def _draft(self, premortem=None):
        args = {"text": "做出可驗收的產物", "criterion": "產物存在且雜湊相符",
                "validation_layers": ["logic"]}
        if premortem is not None:
            args["premortem"] = premortem
        return self.call("fbflow_requirement_draft", args)

    def test_draft_without_premortem_is_rejected(self):
        """**事前驗尸不是可選附註**——沒倒推就存不進去。"""
        result = self._draft()
        self.assertFalse(result["ok"], "沒做事前驗尸的草稿不該被接受")
        self.assertEqual(result["code"], mcp_server.CODE_INPUT_INVALID)
        self.assertIn("事前驗尸", result["message"])

    def test_draft_with_two_causes_is_rejected(self):
        result = self._draft(premortem=GOOD[:2])
        self.assertFalse(result["ok"])
        self.assertIn("3", result["message"])

    def test_draft_with_three_causes_is_accepted_and_stored(self):
        """**倒推過就存進正本**——之後確認時才查得到。"""
        result = self._draft(premortem=GOOD)
        self.assertTrue(result["ok"], result)
        req_id = result["data"]["requirement"]["id"]
        row = self.conn.execute(
            "SELECT premortem FROM requirements WHERE id=?", (req_id,)).fetchone()
        stored = json.loads(row["premortem"])
        self.assertEqual(len(stored), 3)
        self.assertEqual(stored[0]["cause"], GOOD[0]["cause"])
        self.assertEqual(stored[0]["mitigation"], GOOD[0]["mitigation"])

    def test_a_cause_without_mitigation_is_rejected(self):
        broken = [dict(item) for item in GOOD]
        broken[2]["mitigation"] = ""
        result = self._draft(premortem=broken)
        self.assertFalse(result["ok"])
        self.assertIn("對策", result["message"])


class TestPremortemBlocksConfirmation(unittest.TestCase):
    """**確認層**：需求沒倒推過死因 → 人類也不能確認它。"""

    def setUp(self):
        import shutil
        import tempfile

        import fbf

        self.fbf = fbf
        self.tmp = tempfile.mkdtemp(prefix="fbf-premortem-")
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self._old_root = os.environ.get(mcp_server.ENV_PROJECT_ROOT)
        os.environ[mcp_server.ENV_PROJECT_ROOT] = self.tmp
        self.addCleanup(self._restore_env)
        seed = store.connect(self.tmp)
        store.init_db(seed)
        seed.close()
        conn = store.connect(self.tmp)
        self.conn = conn
        self.addCleanup(conn.close)

    def _restore_env(self):
        if self._old_root is None:
            os.environ.pop(mcp_server.ENV_PROJECT_ROOT, None)
        else:
            os.environ[mcp_server.ENV_PROJECT_ROOT] = self._old_root

    def _seed_draft(self, premortem_json="[]"):
        """塞一條**尚未確認**的需求（草稿）。

        **訪談紀錄一併塞好**（2026-12-29 DEC-062）：需求沒有訪談紀錄
        就不能被確認 → 不補的話會被訪談那條 gate 先擋下來，
        這個檔要守的「事前驗尸」那條 gate 就測不到。
        """
        with store.tx(self.conn):
            self.conn.execute(
                "INSERT INTO requirements(id,text,success_criterion,confirmed_at,"
                " premortem,interview,created_at,draft_version)"
                " VALUES('R-777','做東西','做出來',NULL,?,?,?,1)",
                (premortem_json, json.dumps(GOOD_INTERVIEW, ensure_ascii=False),
                 store.now()))

    def _interview_file(self, name="interview.json", covers=None):
        """寫一份**合法**訪談紀錄檔 → 路徑（CLI `--interview-file` 用）。

        `covers`＝預設用草稿那條（`R-777`）；**建立並確認**的路徑要傳 `[]`
        （正要建立的那條需求還不存在 → 沒有別的需求可涵蓋）。
        """
        payload = dict(GOOD_INTERVIEW)
        if covers is not None:
            payload["covers"] = list(covers)
        path = os.path.join(self.tmp, name)
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, ensure_ascii=False)
        return path

    def _confirm(self, requirement_id, premortem=None):
        import argparse
        import contextlib
        import io

        args = argparse.Namespace(project=self.tmp, id=requirement_id, text="",
                                  criterion="", confirmed_by="human", supersedes=[],
                                  version=1, premortem=premortem or [])
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            code = self.fbf.cmd_requirement_confirm(args)
        return code, out.getvalue()

    def test_confirming_without_premortem_is_blocked(self):
        """**硬 gate**：沒做事前驗尸的需求不能被確認。"""
        self._seed_draft("[]")
        code, output = self._confirm("R-777")
        self.assertNotEqual(code, 0, output)
        self.assertIn("premortem", output.lower())
        row = self.conn.execute(
            "SELECT confirmed_at FROM requirements WHERE id='R-777'").fetchone()
        self.assertIsNone(row["confirmed_at"], "被擋的需求不該被標成已確認")

    def test_confirming_with_three_causes_passes(self):
        """**倒推過就放行**——這是正常流程。"""
        self._seed_draft(json.dumps(GOOD, ensure_ascii=False))
        code, output = self._confirm("R-777")
        self.assertEqual(code, 0, output)
        row = self.conn.execute(
            "SELECT confirmed_at FROM requirements WHERE id='R-777'").fetchone()
        self.assertIsNotNone(row["confirmed_at"])

    def test_a_legacy_confirmed_requirement_is_not_blocked(self):
        """**舊需求（升版前就確認了）不受影響**——升版不能擋掉既有流程。"""
        with store.tx(self.conn):
            self.conn.execute(
                "INSERT INTO requirements(id,text,success_criterion,confirmed_at,"
                " premortem,created_at,draft_version)"
                " VALUES('R-778','舊需求','做出來',?,'[]',?,1)",
                (store.now(), store.now()))
        code, output = self._confirm("R-778")
        self.assertEqual(code, 0, output)

    def test_create_and_confirm_without_premortem_is_blocked(self):
        """**建立並確認**也一樣要先過事前驗尸。"""
        import argparse
        import contextlib
        import io

        args = argparse.Namespace(project=self.tmp, id="", text="新需求",
                                  criterion="做出來", confirmed_by="human",
                                  supersedes=[], version=1, premortem=[],
                                  # **訪談紀錄先給**（2026-12-29 DEC-062）→
                                  # 擋下來的必須是「事前驗尸」，不是訪談。
                                  interview_file=self._interview_file("iv-create.json", covers=[]))
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            code = self.fbf.cmd_requirement_confirm(args)
        self.assertNotEqual(code, 0, out.getvalue())
        row = self.conn.execute(
            "SELECT COUNT(*) AS n FROM requirements WHERE text='新需求'").fetchone()
        self.assertEqual(row["n"], 0, "被擋的需求不該被建立")

    def test_create_and_confirm_with_premortem_passes(self):
        import argparse
        import contextlib
        import io

        args = argparse.Namespace(project=self.tmp, id="", text="新需求",
                                  criterion="做出來", confirmed_by="human",
                                  supersedes=[], version=1,
                                  premortem=["死因一=對策一", "死因二=對策二", "死因三=對策三"],
                                  interview_file=self._interview_file("iv-create.json", covers=[]))
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            code = self.fbf.cmd_requirement_confirm(args)
        self.assertEqual(code, 0, out.getvalue())
        row = self.conn.execute(
            "SELECT premortem, confirmed_at FROM requirements WHERE text='新需求'").fetchone()
        self.assertIsNotNone(row["confirmed_at"])
        self.assertEqual(len(json.loads(row["premortem"])), 3)

    def test_the_gate_reads_the_stored_field(self):
        """**gate 讀的是正本裡的那份**——不是呼叫端現填的參數。"""
        self.assertIsNone(workflow.premortem_stored_problem(json.dumps(GOOD)))
        self.assertIsNotNone(workflow.premortem_stored_problem("[]"))
        self.assertIsNotNone(workflow.premortem_stored_problem(""))


class TestPromptAndSpec(unittest.TestCase):
    """**規則只有一份**——提示詞、程式、spec 必須講同一件事。"""

    def _spec(self):
        path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                            "spec", "FBF ENGINE工作流.md")
        with open(path, encoding="utf-8") as handle:
            return handle.read()

    def test_the_grill_prompt_carries_the_premortem_step(self):
        """**派工提示詞必須帶這一步**——PLANNER 才知道要做。"""
        prompt = prompts.render_grill_prompt("T-000001", "")
        self.assertIn("事前驗尸", prompt)
        self.assertIn("死因", prompt)
        self.assertIn("premortem", prompt)

    def test_the_premortem_step_comes_before_the_questions(self):
        """**先倒推、再問人**——順序是規則的一部分。"""
        prompt = prompts.render_grill_prompt("T-000001", "")
        self.assertLess(prompt.index("事前驗尸"), prompt.index("釐清歧義"),
                        "事前驗尸必須排在釐清歧義之前")

    def test_the_method_notes_mention_it(self):
        """**方法註記也要有**——它是被送進 session 的規則摘要。"""
        notes = " ".join(prompts.METHOD_NOTES[workflow.STAGE_GRILL])
        self.assertIn("事前驗尸", notes)
        self.assertIn("死因", notes)

    def test_the_spec_declares_the_rule(self):
        """**spec 是規則正本**——沒有它，程式就是孤兒。"""
        spec = self._spec()
        self.assertIn("事前驗尸", spec)
        self.assertIn("死因", spec)
        self.assertIn("premortem", spec)

    def test_the_spec_says_the_count_is_three(self):
        spec = self._spec()
        self.assertIn("3 個死因", spec)

    def test_the_spec_says_it_is_a_hard_gate(self):
        """**spec 明說是硬 gate**——這是程式擋它的依據。"""
        spec = self._spec()
        self.assertIn("硬 gate", spec)


if __name__ == "__main__":
    unittest.main()
