"""**專案結案了，引擎就不該再去找那個專案**（2026-12-25 使用者規則）。

## 這條規則要擋什麼

實測 5 次崩潰（`research/2026-12-25-disk-unmount-sigbus.md`）：
`fbf-engine` MCP server 的專案根指向**外接磁碟**上的專案；磁碟被系統強制卸載時，
SQLite 讀 WAL 索引踩到失效的 vnode → **SIGBUS**，行程整個爆掉。

所以引擎要三道閘：

1. **結案 → 不再服務它**（本檔主題）：專案結案 → 專案根留一份標記 →
   MCP 不再為它開協調器、設定檔裡的專案綁定解除。`reopen`／`join` → 標記清掉。
2. **磁碟不在 → 明確報錯**：正本路徑讀不到就回一句人話，不要走進失效的 vnode。
3. **交易前先問路徑**（`store.tx` 的守門）：已在服務的連線遇到磁碟掉落 → 明確報錯。

**為什麼標記要放在 DB 之外**：磁碟沒掛載時 DB 根本開不了——
「已結案」這件事必須在**不碰 DB** 的情況下也知道。

## 這個檔守的事

- 結案 → 標記寫下；`opencode.json` 與 `.mcp.json` 的 `FBF_PROJECT_ROOT` 拿掉，
  但**註冊本身留著**（引擎還能被叫起來，只是不再被指向那個專案）。
- 已結案的專案 → MCP 不給協調器，而且**講清楚原因**（不是「這不是專案」）。
- 正本不見了 → 交易拋 `StoreUnavailable`（一句人話），不是爆掉。
- `reopen` → 標記清掉、綁定寫回。
"""
from __future__ import annotations

import json
import os
import shutil
import tempfile
import unittest

from fbf_engine import engine, mcp_server, paths, project, project_state, store, workflow
from tests.test_fbf_engine import HANDOFF, Harness


class TestClosedMarker(unittest.TestCase):
    """結案標記的往返。"""

    def setUp(self) -> None:
        self.tmp = tempfile.mkdtemp(prefix="fbf-closed-")
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)

    def test_標記寫下來就讀得回來(self) -> None:
        path = project_state.write_marker(self.tmp, {
            "closed_at": "2026-12-25T10:00:00",
            "closed_by": "human",
            "project_code": "PRJ-001",
        })
        self.assertTrue(os.path.isfile(path))
        info = project_state.closed_info(self.tmp)
        self.assertIsNotNone(info)
        self.assertEqual(info["closed_at"], "2026-12-25T10:00:00")
        self.assertEqual(info["project_code"], "PRJ-001")
        self.assertTrue(project_state.is_closed(self.tmp))

    def test_沒有標記不算結案(self) -> None:
        self.assertIsNone(project_state.closed_info(self.tmp))
        self.assertFalse(project_state.is_closed(self.tmp))

    def test_清掉標記後就不算結案(self) -> None:
        project_state.write_marker(self.tmp, {"closed_at": "2026-12-25T10:00:00"})
        self.assertTrue(project_state.clear_marker(self.tmp))
        self.assertFalse(project_state.is_closed(self.tmp))
        self.assertFalse(project_state.clear_marker(self.tmp), "清第二次應該回 False")

    def test_說明文字帶著結案時間(self) -> None:
        project_state.write_marker(self.tmp, {
            "closed_at": "2026-12-25T10:00:00", "closed_by": "human",
            "project_code": "PRJ-001"})
        text = project_state.describe(self.tmp)
        self.assertIn("2026-12-25", text)
        self.assertIn("PRJ-001", text)


class TestUnbindConfigs(unittest.TestCase):
    """解除綁定：**只拿掉專案根，註冊留著**。"""

    def setUp(self) -> None:
        self.tmp = tempfile.mkdtemp(prefix="fbf-unbind-")
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)

    def _opencode_config(self) -> str:
        path = os.path.join(self.tmp, "opencode.json")
        paths.merge_server(path, project_root=self.tmp,
                           python_command="/opt/homebrew/bin/python3.10")
        return path

    def _claude_config(self) -> str:
        path = os.path.join(self.tmp, ".mcp.json")
        paths.merge_claude(path, project_root=self.tmp,
                           python_command="/opt/homebrew/bin/python3.10")
        return path

    def test_OpenCode設定的專案根被拿掉(self) -> None:
        path = self._opencode_config()
        paths.unbind_server(path)
        with open(path, encoding="utf-8") as fh:
            entry = json.load(fh)["mcp"]["servers"]["fbf-engine"]
        self.assertNotIn(paths.ENV_PROJECT_ROOT, entry["environment"])
        self.assertIn("PYTHONPATH", entry["environment"], "引擎的路徑不該被拿掉")

    def test_Claude設定的專案根被拿掉(self) -> None:
        path = self._claude_config()
        paths.unbind_claude(path)
        with open(path, encoding="utf-8") as fh:
            entry = json.load(fh)["mcpServers"]["fbf-engine"]
        self.assertNotIn(paths.ENV_PROJECT_ROOT, entry["env"])
        self.assertIn("PYTHONPATH", entry["env"])

    def test_註冊本身留著(self) -> None:
        """解除綁定不是刪掉 MCP——引擎還要被叫得起來（只是不再指向那個專案）。"""
        path = self._opencode_config()
        paths.unbind_server(path)
        with open(path, encoding="utf-8") as fh:
            servers = json.load(fh)["mcp"]["servers"]
        self.assertIn("fbf-engine", servers)
        self.assertEqual(servers["fbf-engine"]["command"][1:], ["-m", "fbf_engine.mcp_server"])

    def test_別的設定不動(self) -> None:
        """別人的 MCP 不能被順手改掉。"""
        path = self._opencode_config()
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
        data["mcp"]["servers"]["別的"] = {"type": "local", "command": ["x"]}
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(data, fh)
        paths.unbind_server(path)
        with open(path, encoding="utf-8") as fh:
            servers = json.load(fh)["mcp"]["servers"]
        self.assertIn("別的", servers)


class TestManagerRefusesClosedProject(unittest.TestCase):
    """MCP 端：**已結案的專案不服務**，而且講清楚原因。"""

    def setUp(self) -> None:
        self.tmp = tempfile.mkdtemp(prefix="fbf-mcp-closed-")
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        conn = store.connect(self.tmp)
        try:
            store.init_db(conn)
        finally:
            conn.close()
        self.manager = mcp_server.MCPServer(resident=False)

    def test_已結案的專案不給協調器(self) -> None:
        project_state.write_marker(self.tmp, {
            "closed_at": "2026-12-25T10:00:00", "closed_by": "human",
            "project_code": "PRJ-001"})
        self.assertIsNone(self.manager.coordinator_for(self.tmp))
        reason = self.manager._unavailable.get(self.tmp, "")
        self.assertIn("結案", reason, "要講清楚是「已結案」，不是「不是專案」")

    def test_沒有標記的專案照樣服務(self) -> None:
        """前提不能搞錯：正常專案不能被擋。"""
        self.assertIsNotNone(self.manager.coordinator_for(self.tmp))

    def test_磁碟不在時講清楚是磁碟(self) -> None:
        """目錄不見了 → 說「磁碟可能未掛載」，不要說「這不是專案」。"""
        missing = os.path.join(self.tmp, "磁碟不見了")
        self.assertIsNone(self.manager.coordinator_for(missing))
        reason = self.manager._unavailable.get(missing, "")
        self.assertIn("磁碟", reason)

    def test_沒有正本的目錄就是不是專案(self) -> None:
        """目錄在、但沒有正本 → 就是「這不是專案」（**不是**磁碟問題）。

        磁碟被卸載時**連目錄都不見**，那才是磁碟問題（上一個案例）。
        兩者要分清楚：分錯了會叫人去插磁碟，其實那個資料夾本來就沒有專案。
        """
        os.remove(store.db_path(self.tmp))
        self.assertIsNone(self.manager.coordinator_for(self.tmp))
        self.assertNotIn(self.tmp, self.manager._unavailable,
                         "沒有正本不該被說成『磁碟問題』")


class TestStoreGuard(Harness):
    """**交易前先問路徑**：磁碟掉了要明確報錯，不是爆掉。"""

    def test_正本不見了_交易拋明確錯誤(self) -> None:
        """把正本移走（模擬磁碟被卸載）→ 交易拋 `StoreUnavailable`。

        沒有這道守門時，SQLite 會踩到失效的 vnode → SIGBUS → 行程爆掉
        （實測 5 次，見 research/2026-12-25-disk-unmount-sigbus.md）。
        """
        db = store.db_path(self.tmp)
        os.rename(db, db + ".搬走了")
        with self.assertRaises(store.StoreUnavailable) as caught:
            with store.tx(self.conn):
                self.conn.execute("SELECT 1")
        self.assertIn("磁碟", str(caught.exception))

    def test_正本還在_交易照跑(self) -> None:
        """前提不能搞錯：正常狀況不能被守門擋。"""
        with store.tx(self.conn):
            self.conn.execute("SELECT 1")


class TestReopenClearsMarker(Harness):
    """`reopen` → 標記清掉、綁定寫回 → 專案又可以被工作。"""

    def _close_the_project(self) -> None:
        """把這個專案代碼封存（= 已結案；`project.is_closed` 的判準）。"""
        code = project.current_code(self.conn)
        with store.tx(self.conn):
            project.close_code(self.conn, code, when=store.now())
        self.assertTrue(project.is_closed(self.conn), "前提：這個專案已結案")

    def test_reopen清掉結案標記(self) -> None:
        self._close_the_project()
        project_state.write_marker(self.tmp, {
            "closed_at": "2026-12-25T10:00:00", "closed_by": "human",
            "project_code": project.current_code(self.conn)})
        self.assertTrue(project_state.is_closed(self.tmp))
        result = engine.start_new_project(self.conn, reason="又開了新工單")
        self.assertTrue(result["reopened"], "開新專案失敗：%s" % result)
        self.assertFalse(project_state.is_closed(self.tmp),
                         "開新專案後還留著結案標記 → 引擎會拒絕服務這個專案")

    def test_還沒結案不動標記(self) -> None:
        """還沒結案的專案不該有標記，也不該被開新專案。"""
        result = engine.start_new_project(self.conn, reason="手動開新專案")
        self.assertFalse(result["reopened"])
        self.assertFalse(project_state.is_closed(self.tmp))


class TestCloseWritesMarker(Harness):
    """**結案 → 寫標記＋解除綁定**（兩條結案路徑都要有）。

    結案有兩條路徑：
    - `fbf.py project close`（CLI，走雙向追溯檢查）
    - `fbflow_report_project_review` 的 `complete`（MCP，常見的那條）

    兩條都要留下標記、都要解除綁定——**不然 MCP 結的案，MCP 還是會被指向它**。
    """

    def _write_bound_configs(self) -> None:
        paths.merge_server(os.path.join(self.tmp, "opencode.json"),
                           project_root=self.tmp,
                           python_command="/opt/homebrew/bin/python3.10")
        paths.merge_claude(os.path.join(self.tmp, ".mcp.json"),
                           project_root=self.tmp,
                           python_command="/opt/homebrew/bin/python3.10")

    def _close_via_review(self) -> None:
        """走完整流程 → 結案檢視 → `complete`（MCP 的那條路）。"""
        self.make_work()
        self.coordinator.tick()
        self.submit(workflow.DESIGN, self.design_payload(), "ses_thinker")
        self.submit(workflow.ACCEPTANCE_DESIGN, self.acceptance_payload(), "ses_planner")
        self.submit(workflow.BUILD, self.build_payload(), "ses_worker")
        self.submit(workflow.VERIFY, self.verify_payload(), "ses_thinker")
        self.submit(workflow.ADJUDICATE, {
            "action": "close", "close_reason": "做完了",
            "rework_reason": "", "rework_type": "", "diagnosis": "", "remedy": "",
            "handoff": HANDOFF,
        }, "ses_planner")
        self.coordinator.tick()
        task = self.conn.execute(
            "SELECT * FROM tasks WHERE stage = ? AND status = 'open'",
            (workflow.STAGE_PROJECT_REVIEW,)).fetchone()
        self.assertIsNotNone(task, "沒有派專案結案檢視")
        # **10.6c／10.6d 的結案前提**：跨模型審查列 ＋ 逐項對帳。
        self.seed_log_review()
        result = self.coordinator.apply_project_review(
            task["id"], 1, "ses_planner", workflow.PR_COMPLETE, "達成",
            log_reconciliation=self.log_reconciliation_payload())
        self.assertTrue(result.get("ok"), "專案結案失敗：%s" % result)

    def test_結案會寫下標記(self) -> None:
        self._close_via_review()
        self.assertTrue(project_state.is_closed(self.tmp),
                        "結案了卻沒有標記 → 引擎還是會去找這個專案")
        info = project_state.closed_info(self.tmp)
        self.assertTrue(info["closed_at"])
        self.assertIn("PLANNER", info["closed_by"])

    def test_結案會解除專案綁定(self) -> None:
        """設定檔不再帶 `FBF_PROJECT_ROOT` → 沒有 harness 再被指向它。"""
        self._write_bound_configs()
        self._close_via_review()
        for name, container, env_key in (("opencode.json", ("mcp", "servers"), "environment"),
                                         (".mcp.json", ("mcpServers",), "env")):
            path = os.path.join(self.tmp, name)
            with open(path, encoding="utf-8") as fh:
                data = json.load(fh)
            node = data
            for key in container:
                node = node[key]
            self.assertNotIn(paths.ENV_PROJECT_ROOT, node["fbf-engine"][env_key],
                             "%s 還綁著這個已結案的專案" % name)

    def test_結案後MCP不服務這個專案(self) -> None:
        self._close_via_review()
        manager = mcp_server.MCPServer(resident=False)
        self.assertIsNone(manager.coordinator_for(self.tmp))
        self.assertIn("結案", manager._unavailable.get(self.tmp, ""))


class TestCliCloseReopenCycle(Harness):
    """**CLI 的結案 → reopen 循環**（2026-12-25 補的洞）。

    以前 CLI 的 `fbf.py project close` 只標了 `project_reviews.state`，
    **沒有封存專案代碼** → `project.is_closed` 說「還沒結案」→
    `project reopen` 回「這個專案還沒結案，不用開新的」→
    **CLI 結的案永遠開不了新**（MCP 結的案卻可以，因為那條路有封存）。
    """

    def _close_the_work_only(self) -> None:
        """把唯一那張工單走完並結案（**但不**標專案結案）。"""
        self.make_work()
        self.coordinator.tick()
        self.submit(workflow.DESIGN, self.design_payload(), "ses_thinker")
        self.submit(workflow.ACCEPTANCE_DESIGN, self.acceptance_payload(), "ses_planner")
        self.submit(workflow.BUILD, self.build_payload(), "ses_worker")
        self.submit(workflow.VERIFY, self.verify_payload(), "ses_thinker")
        self.submit(workflow.ADJUDICATE, {
            "action": "close", "close_reason": "做完了",
            "rework_reason": "", "rework_type": "", "diagnosis": "", "remedy": "",
            "handoff": HANDOFF,
        }, "ses_planner")
        self.coordinator.tick()

    def test_結案後專案代碼要封存(self) -> None:
        self._close_the_work_only()
        result = self.coordinator.project_close("human")
        self.assertTrue(result.get("ok"), "結案失敗：%s" % result)
        self.assertTrue(project.is_closed(self.conn),
                        "CLI 結案沒有封存專案代碼 → reopen 會說『還沒結案』")

    def test_結案後可以reopen(self) -> None:
        self._close_the_work_only()
        result = self.coordinator.project_close("human")
        self.assertTrue(result.get("ok"), "結案失敗：%s" % result)
        reopened = engine.start_new_project(self.conn, reason="手動開新專案")
        self.assertTrue(reopened["reopened"],
                        "reopen 失敗：%s" % reopened)
        self.assertFalse(project_state.is_closed(self.tmp),
                         "reopen 後還留著結案標記")


if __name__ == "__main__":
    unittest.main()
