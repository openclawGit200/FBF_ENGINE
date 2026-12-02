"""**引擎版本落後的偵測與提醒**（2026-11-26）。

**問題**：session 的 MCP server 是**它啟動時那一版**的程式碼。
改了引擎之後，還活著的 session 仍是舊版 → **新增的 MCP 工具它看不到、
也用不了**。

實測：改了引擎，session 是前天開的 → `fbflow_report_post_close`
根本不存在 → 結案後的改善詢問提示詞送到了，PLANNER 卻回報不了。

**重連只能由人做**（實測過）：引擎可以把 `/mcp reconnect fbf-engine`
送進宿主終端，但那會走 bracketed paste → **斜線指令不會被當指令執行**
（PID 不變）。宿主 CLI 也沒有「重連 MCP」的子指令。
→ 引擎的責任是**把這件事講清楚**，讓 session 裡的 agent 轉告人。

這個檔守四件事：
- 認領席位時**記下當時的引擎版本**。
- 引擎升級後，**舊 session 會被判定為落後**。
- 派工提示詞**帶著提醒**（落後才帶，其他 session 不受影響）。
- `fbflow_status` **也帶著提醒**（每輪都會呼叫的工具，
  提示詞長度有 1,500 字上限，沒空間只靠提示詞）。
"""
from __future__ import annotations

import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from fbf_engine import engine, store, workflow  # noqa: E402
from tests.test_fbf_engine import Harness  # noqa: E402


class TestEngineVersionTracking(Harness):
    """**版本要靠「session 說話時」回報**——不是靠認領席位時記。"""

    def test_talking_records_the_engine_version(self):
        """**session 每次被呼叫都回報版本**——它報的是自己這份程式碼。"""
        self.coordinator.bind_role("PLANNER", "P1", "ses_planner",
                                    agent="claude-code")
        row = self.conn.execute(
            "SELECT engine_version FROM roles WHERE role = 'PLANNER'").fetchone()
        self.assertEqual(row["engine_version"], engine.ENGINE_VERSION,
                         "認領席位沒有記下當時的引擎版本")

    def test_a_session_that_reports_the_current_version_is_not_stale(self):
        """**報了當前版本 → 不落後**（它手上就是新的工具清單）。"""
        self.coordinator.bind_role("PLANNER", "P1", "ses_planner",
                                    agent="claude-code")
        status = self.coordinator.session_engine_status("ses_planner")
        self.assertFalse(status["stale"], "剛回報當前版本卻被判成落後")
        self.assertEqual(status["hint"], "", "不需要提醒卻有提醒")

    def test_an_older_session_is_stale(self):
        """**引擎升級後，舊 session 會被判成落後**。"""
        self.coordinator.bind_role("PLANNER", "P1", "ses_planner",
                                    agent="claude-code")
        # 模擬「引擎升級了，但 session 還是舊的」。
        with store.tx(self.conn):
            self.conn.execute(
                "UPDATE roles SET engine_version = '20261101a'"
                " WHERE session_id = 'ses_planner'")
        status = self.coordinator.session_engine_status("ses_planner")
        self.assertTrue(status["stale"], "舊 session 沒被判成落後")
        self.assertIn("/mcp reconnect fbf-engine", status["hint"],
                      "提醒沒有告訴人要重連")
        self.assertIn("20261101a", status["hint"], "提醒沒說舊版是哪一版")

    def test_an_unregistered_session_is_not_stale(self):
        """**還沒認領席位的 session 不算落後**——它可能根本沒連上。"""
        status = self.coordinator.session_engine_status("ses_nobody")
        self.assertFalse(status["stale"], "沒認領席位卻被判成落後")

    def test_reconnecting_clears_the_stale_flag(self):
        """**重連之後自己會好**——不需要人再介入。

        這是「記在說話時」而不是「記在認領時」的理由：
        重連不會重新認領席位 → 席位上留的還是舊版號 →
        引擎會**永遠**誤判它落後、一直催重連，而它早就重連完了。
        """
        self.coordinator.bind_role("PLANNER", "P1", "ses_planner",
                                    agent="claude-code")
        with store.tx(self.conn):
            self.conn.execute(
                "UPDATE roles SET engine_version = '20261101a'"
                " WHERE session_id = 'ses_planner'")
        self.assertTrue(
            self.coordinator.session_engine_status("ses_planner")["stale"],
            "舊 session 沒被判成落後")

        # 重連 → 新 server 第一次被呼叫 → 回報新版號。
        self.coordinator.note_session_engine_version("ses_planner")
        status = self.coordinator.session_engine_status("ses_planner")
        self.assertFalse(status["stale"],
                         "重連後還被判成落後 → 引擎會一直催人重連")
        self.assertEqual(status["hint"], "", "重連後還在催重連")


class TestStaleSessionGetsTold(Harness):
    """**落後的 session 要被告知**——兩個管道都要有。"""

    def _make_stale(self):
        """把**所有**席位的引擎版本改成舊版。

        為什麼要全部：派工是依「這一棒要做什麼」選人，
        派給誰不固定——只改一個角色，可能那個角色這一棒沒被派到。
        """
        self.coordinator.bind_role("PLANNER", "P1", "ses_planner",
                                    agent="claude-code")
        with store.tx(self.conn):
            self.conn.execute("UPDATE roles SET engine_version = '20261101a'")

    def test_the_dispatch_prompt_carries_the_hint(self):
        """**派工提示詞帶著提醒**——收到派工的人最可能立刻看到。"""
        self._make_stale()
        self.make_work()
        self.coordinator.tick()
        row = self.conn.execute(
            "SELECT payload FROM outbox WHERE kind = 'dispatch' ORDER BY id LIMIT 1"
        ).fetchone()
        self.assertIsNotNone(row, "沒有派工")
        self.assertIn("/mcp reconnect fbf-engine", row["payload"],
                      "派工提示詞沒有提醒重連")

    def test_a_fresh_session_gets_no_hint(self):
        """**不落後就不加**——提示詞有 1,500 字上限，不能亂加。"""
        self.coordinator.bind_role("PLANNER", "P1", "ses_planner",
                                    agent="claude-code")
        self.make_work()
        self.coordinator.tick()
        row = self.conn.execute(
            "SELECT payload FROM outbox WHERE kind = 'dispatch' ORDER BY id LIMIT 1"
        ).fetchone()
        self.assertNotIn("/mcp reconnect", row["payload"],
                         "不落後卻帶了重連提醒")

    def test_the_status_tool_carries_the_hint(self):
        """**`fbflow_status` 也帶著提醒**——它是每輪都會呼叫的工具。

        只靠派工提示詞不夠：有些 session 是**被喚醒**的、不是被派工的，
        那時它不會看到派工提示詞。
        """
        from fbf_engine import mcp_server
        self._make_stale()
        server = mcp_server.MCPServer()
        result = server._tool_status(self.coordinator, "ses_planner", {})
        self.assertTrue(result.get("ok"), "status 失敗：%s" % result)
        data = result["data"]
        self.assertIn("engine", data, "status 沒帶 engine 資訊")
        self.assertTrue(data["engine"]["stale"], "status 沒說落後")
        self.assertIn("/mcp reconnect", data["engine"]["hint"])

    def test_the_prompt_stays_within_the_limit(self):
        """**加了提醒還是不能爆**——提示詞有字數硬上限。"""
        self._make_stale()
        self.make_work()
        self.coordinator.tick()
        row = self.conn.execute(
            "SELECT payload FROM outbox WHERE kind = 'dispatch' ORDER BY id LIMIT 1"
        ).fetchone()
        self.assertLess(len(row["payload"]), workflow.PROMPT_LIMIT,
                         "帶提醒後提示詞 %d 字 → 超過上限 %d"
                         % (len(row["payload"]), workflow.PROMPT_LIMIT))

    def test_the_hint_is_short_enough_to_afford(self):
        """**提醒本身要短**——它是每次派工都要多付的稅。

        提醒是「附註」性質：講清楚「版本落後、請人重連、你做不到自己重連」
        就夠了。寫得越長，被擠掉的正事越多。
        """
        self._make_stale()
        status = self.coordinator.session_engine_status("ses_planner")
        self.assertLessEqual(len(status["hint"]), 120,
                             "提醒 %d 字 → 太長" % len(status["hint"]))

    def test_calling_a_tool_records_the_running_version(self):
        """**工具呼叫時會回報版本**——這是唯一準確的訊號。

        實測（2026-11-26）：live 環境三個 session 的 `engine_version`
        全是空值 → 全被判成「不落後」→ **正好放過最舊、最需要提醒的那批**。
        改成「正在服務的 server 每次被呼叫都回報自己這份程式碼的版本」→
        舊 server 報舊版號 → 判落後 → 提醒；重連後報新版號 → 不再提醒。

        （端到端的版本守門在 `tests/test_mcp_server.py`——
        那裡有完整 MCP harness：專案、席位、host 綁定。）
        """
        self.coordinator.bind_role("PLANNER", "P1", "ses_planner",
                                    agent="claude-code")
        with store.tx(self.conn):
            self.conn.execute(
                "UPDATE roles SET engine_version = '20261101a'"
                " WHERE session_id = 'ses_planner'")
        self.coordinator.note_session_engine_version("ses_planner")
        row = self.conn.execute(
            "SELECT engine_version FROM roles WHERE session_id = 'ses_planner'"
        ).fetchone()
        self.assertEqual(row["engine_version"], engine.ENGINE_VERSION,
                         "回報後版本沒更新 → 舊 server 永遠被判成落後")


if __name__ == "__main__":
    unittest.main()
