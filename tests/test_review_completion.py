"""**收尾三件事的守門測試**（2026-11-28）。

HANDOFF 頂上那兩節自認「尚未驗證」的三項，這裡把它們釘死——��
**規則寫在文件裡沒有用，測試才是會擋人的那個**。

1. **人類 CLI 草稿確認重送**——
   草稿有版本號，人確認時要**對上版本**；對不上就拒絕。
   （沒有這條，人確認到的是「他剛剛看過的舊版內容」。）
2. **結案摘要與回饋**——
   結案後的結果要讀得到；人的回饋**每輪可補一次**；
   退件／重派次數要一起進結案結果（不然復盤看不到「這一輪繞了幾圈」）。
3. **其他可讀取 WORKER 資料的通道**——
   THINKER 不只可能從 `fbflow_read(work)` 讀到 WORKER 的自檢；
   **status、派工提示詞、journal、交接檔**都要逐個通道掃過。
"""
from __future__ import annotations

import argparse
import contextlib
import io
import json
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from fbf_engine import mcp_server, store, workflow  # noqa: E402
from tests.test_fbf_engine import HANDOFF, Harness, write_interview_file  # noqa: E402

#: WORKER 交件裡的私密標記——**任何** session 可讀的通道都不該出現。
PRIVATE_MARKS = ("WORKER_PRIVATE_DONE", "WORKER_PRIVATE_UNFINISHED",
                 "WORKER_PRIVATE_SELFCHECK")


def run_cli(func, args) -> tuple:
    """跑一個 CLI 指令 → (離開碼, 輸出)。

    **成功印 stdout、失敗印 stderr**（`fbf._err`）→ 兩個都收，
    不然失敗的訊息會被吃掉、測試看起來像「沒有輸出」。
    """
    stdout, stderr = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
        code = func(args)
    text = stdout.getvalue().strip() or stderr.getvalue().strip()
    try:
        return code, json.loads(text)
    except ValueError:
        return code, text


class _MCPProject(Harness):
    """**MCP server 要知道正本在哪**——測試期間把 `FBF_PROJECT_ROOT` 指到暫存目錄。"""

    def setUp(self):
        super().setUp()
        self._old_root = os.environ.get(mcp_server.ENV_PROJECT_ROOT)
        os.environ[mcp_server.ENV_PROJECT_ROOT] = self.tmp
        self.addCleanup(self._restore_root)

    def _restore_root(self):
        if self._old_root is None:
            os.environ.pop(mcp_server.ENV_PROJECT_ROOT, None)
        else:
            os.environ[mcp_server.ENV_PROJECT_ROOT] = self._old_root


class TestHumanConfirmsTheDraftVersion(_MCPProject):
    """**人確認的是「他看過的那一版」**——版本對不上就拒絕。"""

    def _draft(self):
        """PLANNER 交一份需求草稿（回 draft_version）。"""
        srv = mcp_server.MCPServer()
        result = srv.call_tool(
            "fbflow_requirement_draft",
            {"text": "做出可驗收的產物", "criterion": "產物存在且雜湊相符",
             "validation_layers": ["logic"],
             "premortem": [
                 {"cause": "死因一", "mitigation": "對策一"},
                 {"cause": "死因二", "mitigation": "對策二"},
                 {"cause": "死因三", "mitigation": "對策三"},
             ]},
            {"_meta": {mcp_server.META_SESSION_KEY: "ses_planner"}})
        self.assertTrue(result.get("ok"), result)
        return result["data"]["requirement"]

    def _confirm(self, requirement_id, version):
        import fbf
        args = argparse.Namespace(project=self.tmp, id=requirement_id,
                                  version=version, text="", criterion="",
                                  confirmed_by="human", supersedes=[],
                                  # **訪談紀錄**（2026-12-29 DEC-062）：需求沒有
                                  # 訪談紀錄就不能被確認 → 這裡附一份合法的，
                                  # 讓這個檔守的還是「版本對不上就拒絕」。
                                  interview_file=write_interview_file(self.tmp))
        return run_cli(fbf.cmd_requirement_confirm, args)

    def test_confirming_a_stale_draft_version_is_refused(self):
        """**版本對不上就拒絕**——不讓人確認到舊版內容。"""
        draft = self._draft()
        code, payload = self._confirm(draft["id"], draft["draft_version"] + 1)
        self.assertNotEqual(code, 0, payload)
        self.assertIn("requirement.stale", json.dumps(payload, ensure_ascii=False))
        row = self.conn.execute(
            "SELECT confirmed_at FROM requirements WHERE id = ?",
            (draft["id"],)).fetchone()
        self.assertIsNone(row["confirmed_at"], "被拒絕的確認不該把需求標成已確認")

    def test_confirming_the_current_version_works_and_is_idempotent(self):
        draft = self._draft()
        code, payload = self._confirm(draft["id"], draft["draft_version"])
        self.assertEqual(code, 0, payload)
        row = self.conn.execute(
            "SELECT confirmed_at FROM requirements WHERE id = ?",
            (draft["id"],)).fetchone()
        self.assertTrue(row["confirmed_at"], "確認成功 → confirmed_at 要有值")
        # 再確認同一版 → 冪等（不報錯、不重複寫）
        code2, payload2 = self._confirm(draft["id"], draft["draft_version"])
        self.assertEqual(code2, 0, payload2)


class TestClosureSummaryAndFeedback(Harness):
    """**結案後的結果讀得到、回饋可補一次、統計要一起進去**。"""

    def _close_project(self):
        self.make_work()
        self.coordinator.tick()
        self.submit(workflow.DESIGN, self.design_payload(), "ses_thinker")
        self.submit(workflow.ACCEPTANCE_DESIGN, self.acceptance_payload(), "ses_planner")
        self.submit(workflow.BUILD, self.build_payload(), "ses_worker")
        self.submit(workflow.VERIFY, self.verify_payload(), "ses_thinker")
        self.submit(workflow.ADJUDICATE,
                    {"action": "close", "close_reason": "完成", "handoff": HANDOFF},
                    "ses_planner")
        result = self.coordinator.project_close("human")
        self.assertTrue(result["ok"], result)
        return result

    def _summary(self, feedback=None):
        import fbf
        args = argparse.Namespace(project=self.tmp, id="", feedback=feedback)
        return run_cli(fbf.cmd_review_summary, args)

    def test_the_closure_summary_is_readable_and_carries_the_stats(self):
        """**結案結果讀得到**，而且帶著這一輪的退件／重派統計。"""
        self._close_project()
        code, payload = self._summary()
        self.assertEqual(code, 0, payload)
        review = payload["review"]
        self.assertEqual(review["state"], workflow.PR_CLOSED)
        stats = json.loads(review["closure_stats"] or "{}")
        self.assertIn("rejections", stats, "結案統計要有退件次數")
        self.assertIn("redispatches", stats, "結案統計要有重派次數")

    def test_feedback_can_be_added_once_per_round(self):
        """**每輪可補一次**——補完就鎖住（避免一直改寫歷史）。"""
        self._close_project()
        code, payload = self._summary("這輪很有收穫")
        self.assertEqual(code, 0, payload)
        self.assertEqual(payload["review"]["human_feedback"], "這輪很有收穫")
        # 再補一次 → 拒絕
        code2, payload2 = self._summary("想再改")
        self.assertNotEqual(code2, 0, payload2)
        self.assertIn("review.feedback_invalid",
                      json.dumps(payload2, ensure_ascii=False))
        row = self.conn.execute(
            "SELECT human_feedback FROM project_reviews WHERE id = ?",
            (payload["review"]["id"],)).fetchone()
        self.assertEqual(row["human_feedback"], "這輪很有收穫", "回饋不該被第二次改寫")


class TestWorkerDataDoesNotLeak(_MCPProject):
    """**THINKER 不該讀到 WORKER 的自檢**——逐個通道掃過。

    `fbflow_read(work)` 那一道有測試了；這個檔把**其他通道**也釘住：
    status、派工提示詞、journal、交接檔。
    """

    def _worker_submits(self):
        self.make_work()
        self.coordinator.tick()
        self.submit(workflow.DESIGN, self.design_payload(), "ses_thinker")
        self.submit(workflow.ACCEPTANCE_DESIGN, self.acceptance_payload(), "ses_planner")
        payload = self.build_payload()
        payload["done"] = [PRIVATE_MARKS[0]]
        payload["unfinished"] = [PRIVATE_MARKS[1]]
        payload["selfcheck"] = PRIVATE_MARKS[2]
        self.submit(workflow.BUILD, payload, "ses_worker")
        rows = self.conn.execute(
            "SELECT status FROM submissions WHERE stage = ?",
            (workflow.BUILD,)).fetchall()
        self.assertEqual([r["status"] for r in rows], ["applied"],
                         "WORKER 這棒要交得掉（否則下面測的是空資料）")

    def _assert_clean(self, label, blob):
        for mark in PRIVATE_MARKS:
            self.assertNotIn(mark, blob,
                             "%s 洩漏了 WORKER 的私密交件內容（%s）" % (label, mark))

    def test_no_channel_leaks_worker_private_content_to_thinker(self):
        self._worker_submits()
        srv = mcp_server.MCPServer()

        def call(name, args, session):
            return json.dumps(
                srv.call_tool(name, args,
                              {"_meta": {mcp_server.META_SESSION_KEY: session}}),
                ensure_ascii=False)

        self._assert_clean("fbflow_read(work)",
                           call("fbflow_read",
                                {"target_kind": "work", "target_id": "W-001"},
                                "ses_thinker"))
        self._assert_clean("fbflow_status", call("fbflow_status", {}, "ses_thinker"))
        row = self.conn.execute(
            "SELECT payload FROM outbox WHERE kind = 'dispatch' ORDER BY id DESC LIMIT 1"
        ).fetchone()
        if row is not None:
            self._assert_clean("派工提示詞", row["payload"])
        self._assert_clean("journal", json.dumps(
            [dict(r) for r in self.conn.execute("SELECT op, detail FROM journal")],
            ensure_ascii=False))
        self._assert_clean("交接檔", json.dumps(
            [dict(r) for r in self.conn.execute("SELECT payload FROM handoffs")],
            ensure_ascii=False))

    def test_planner_may_still_read_the_worker_result(self):
        """**PLANNER 要看得到**——驗收本來就要對照施工結果。"""
        self._worker_submits()
        srv = mcp_server.MCPServer()
        result = srv.call_tool(
            "fbflow_read", {"target_kind": "work", "target_id": "W-001"},
            {"_meta": {mcp_server.META_SESSION_KEY: "ses_planner"}})
        blob = json.dumps(result, ensure_ascii=False)
        self.assertIn(PRIVATE_MARKS[2], blob,
                      "PLANNER 讀不到 WORKER 的自檢 → 驗收無從對照")


class TestSpecStatesTheRules(unittest.TestCase):
    """**規則要寫在 spec 裡**——spec 是唯一正本，沒寫就會被下次改掉。

    2026-11-28 實測：這批規則（草稿版本、拆單提交、兩案分類、角色隔離、
    結案統計）在引擎裡都實作了，**spec 裡一條都沒有**——
    下次有人照 spec 改，就會把它們改回去。
    """

    def _spec(self) -> str:
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        with open(os.path.join(root, "spec", "FBF ENGINE工作流.md"),
                  encoding="utf-8") as fh:
            return fh.read()

    def test_the_spec_states_every_new_rule(self):
        text = self._spec()
        for marker, why in (
            ("requirement confirm --version", "人確認需求要對版本"),
            ("fbflow_decompose_complete", "拆單棒要 PLANNER 明確提交"),
            ("每一條已確認需求都有工單", "引擎核對工單覆蓋"),
            ("fastest", "兩案要有 fastest／best 分類"),
            ("best", "兩案要有 fastest／best 分類"),
            ("build_result", "THINKER 讀不到 WORKER 的自檢"),
            ("退件次數", "結案統計"),
            ("重派次數", "結案統計"),
        ):
            self.assertIn(marker, text, "spec 沒寫「%s」（%s）" % (why, marker))

    def test_the_spec_states_the_threshold_approval_rule(self):
        """**門檻核准的路徑要寫在 spec**（2026-11-30，補引擎缺口②）。

        spec 是唯一正本：這條規則只寫在程式碼裡的話，
        下次有人照 spec 改，就會把它改回去 → 單子又會僵住。
        """
        text = self._spec()
        for marker, why in (
            ("threshold approve", "人核准門檻修訂的命令"),
            ("用掉就失效", "一次核准只對一次修訂有效"),
            ("只有人走這條路", "角色不能自己核准自己要的放寬"),
        ):
            self.assertIn(marker, text, "spec 沒寫「%s」（%s）" % (why, marker))

    def test_the_spec_states_the_deferred_dispatch_rule(self):
        """**延後派工時資訊不能遺失**（2026-11-30，補引擎缺口①）。"""
        text = self._spec()
        for marker, why in (
            ("存進正本", "延後派工的說明要存起來"),
            ("在等前置工單", "巡檢不得把等待誤報成停滯"),
        ):
            self.assertIn(marker, text, "spec 沒寫「%s」（%s）" % (why, marker))


if __name__ == "__main__":
    unittest.main()
